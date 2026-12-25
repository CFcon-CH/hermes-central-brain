"""Offline admission, search before writing, scoped replay keys and durable create reservations."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
import time
from typing import ClassVar
from uuid import NAMESPACE_URL, uuid4, uuid5

from .contracts import SearchState

from .observation_writer import (MAX_CANDIDATES, ObservationError, ObservationWriter, marked_brief, remaining,
                                 safe_brief)
from .publisher_v2 import publication_errors
from .recall_input import normalize_input, write_input_skip

POST_CREATE_RESERVE = 20.0
# A brain retry may lift these holds itself, after it proved tenant and account again: every retry reads the
# actual page state before it writes. Any other hold keeps waiting for a fresh Check and Apply.
RECOVERABLE_HOLDS = frozenset({
    'publication_reconciliation_required', 'publication_author_unverified', 'publication_readback_mismatch',
    'publication_labels_unconfirmed', 'publication_label_conflict', 'connection_needs_attention', 'token_unavailable'})
# Longer than one publication may run, so an expired reservation has no live writer behind it.
RESERVATION_SECONDS = 120


def automatic_capture(context, session_id, user, assistant, turn_author, *, messages=None, on_privacy_skip=None):
    if context != 'primary' or (turn_author is not None and
                                (not isinstance(turn_author, dict) or turn_author.get('is_bot'))):
        return None
    normalized = normalize_input(user)
    disposition, brief = 'observed', None
    for prefix, action in (('Central Brain evidence withdrawn: ', 'withdrawn'),
                           ('Central Brain evidence reconfirmed: ', 'reconfirmed')):
        if normalized is not None and normalized.startswith(prefix):
            candidate = normalized[len(prefix):]
            if write_input_skip(normalized) is None and safe_brief(candidate, on_privacy_skip=on_privacy_skip):
                disposition, brief = action, candidate
            break
    else:
        if write_input_skip(normalized) is None:
            brief = marked_brief(assistant, on_privacy_skip=on_privacy_skip)
    if brief is None:
        return None
    legacy = str(uuid5(NAMESPACE_URL, 'central-brain:' + json.dumps([session_id, user, brief], ensure_ascii=True)))
    if disposition == 'observed':
        return legacy, brief, disposition, None
    uid = _directive_uid(messages, normalized)
    if uid is None:
        return None  # A text hash cannot distinguish redelivery from a new directive.
    nonce = uuid5(NAMESPACE_URL, 'central-brain:message:' + json.dumps([session_id, uid], ensure_ascii=True))
    return str(nonce), brief, disposition, legacy


def _directive_uid(messages, normalized):
    # Hermes passes mid-turn steers as typed user rows, separate from the originating input.
    # Check only the latest non-steer user row; matching older text could bind a previous turn.
    if not isinstance(messages, list):
        return None
    row = next((row for row in reversed(messages) if isinstance(row, dict)
                and row.get('role') == 'user' and row.get('display_kind') != 'steer'), {})
    uid = row.get('message_uid')
    if normalize_input(row.get('content')) == normalized and isinstance(uid, str) and re.fullmatch('[0-9a-f]{32}', uid):
        return uid
    return None

def publication_key(evidence, brief):
    fields = ('central-brain-observation-v2', evidence.scope.site_id, evidence.scope.space_id,
              evidence.instance_id, evidence.session_id, evidence.turn_id, brief)
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def related_pages(search, scope, brief, deadline):
    """Search the bound space before writing. A failed search is UNKNOWN, never an empty answer."""
    if not safe_brief(brief):
        raise ObservationError('privacy_skip')
    result = search.search(scope, brief, limit=MAX_CANDIDATES, deadline=deadline)
    if result.state == SearchState.UNAVAILABLE:
        code = 'related_search_unavailable'
        raise ObservationError(f'{code}: {result.reason}' if result.reason else code)
    return result.hits


def run_observation(config, scope, evidence, complete, make_publisher, *, search, is_current, deadline, tracked=None):
    """Reserve publication time after search and extraction."""
    if config.features.auto_write is not True or not is_current():
        raise ObservationError('auto_write_disabled_or_reconfigured')
    work = deadline - POST_CREATE_RESERVE
    prior = None
    if tracked is not None:
        if tracked.abandoned():
            return None
        mirror = tracked.mirror
        withdraw = mirror is not None and mirror.withdraw
        key = publication_key(evidence, evidence.sanitized_brief)
        if tracked.claim is not None and not (withdraw and tracked.claim.state == 'active'):
            with publication_errors(enabled=mirror is None):
                return tracked.replay(key)
        prior = tracked.prior_page()
        if withdraw:
            return tracked.publish(None, key, prior)
    hits = related_pages(search, scope, evidence.sanitized_brief, work)
    evidence = replace(evidence, related_pages=hits if tracked is None else tracked.candidates(hits, prior))
    findings = ObservationWriter(config, scope, complete).extract(evidence, deadline=work)
    if not findings:
        return None
    finding, = findings  # Provisional schema allows at most one finding per admitted brief.
    if not is_current():
        raise ObservationError('auto_write_disabled_or_reconfigured')
    key = publication_key(evidence, finding.observation)
    if tracked is not None:
        with publication_errors(enabled=tracked.mirror is None):
            return tracked.publish(finding, key, prior)
    return make_publisher().publish(scope, finding, idempotency_key=key, deadline=deadline)


class Journal:
    """One DB per Hermes home; stores instance identity and publication state, not evidence text."""

    _pending_holds: ClassVar[set[tuple[Path, str]]] = set()
    _hold_lock = Lock()

    def __init__(self, profile: Path):
        self._path = profile / 'central-brain-publications.sqlite3'

    @property
    def path(self):
        return self._path

    @contextmanager
    def transaction(self, deadline=None):
        try:
            timeout = 2 if deadline is None else min(2, remaining(deadline))
            with closing(sqlite3.connect(self._path, timeout=timeout)) as db, db:
                yield db
        except sqlite3.Error:
            raise ObservationError('publication_journal_unavailable') from None

    def _apply(self, ddl, statement, params, select, deadline):
        with self.transaction(deadline) as db:
            db.execute(ddl)
            changed = db.execute(statement, params).rowcount
            if select is not None:
                return db.execute(select).fetchone()[0]
            return changed == 1

    def instance_id(self, deadline):
        return self._apply('CREATE TABLE IF NOT EXISTS instance (slot INTEGER PRIMARY KEY, id TEXT NOT NULL)',
                           'INSERT OR IGNORE INTO instance VALUES (1, ?)', (str(uuid4()),),
                           'SELECT id FROM instance WHERE slot=1', deadline)

    def reserve(self, key, deadline):
        return self._apply('CREATE TABLE IF NOT EXISTS create_intent (key TEXT PRIMARY KEY NOT NULL)',
                           'INSERT OR IGNORE INTO create_intent VALUES (?)', (key,), None, deadline)

    def reserve_again(self, key, deadline):
        """Reserve one create for its longest possible duration, for callers that proved the page absent."""
        now = time.time()
        return self._apply('CREATE TABLE IF NOT EXISTS create_lease (key TEXT PRIMARY KEY NOT NULL, at REAL NOT NULL)',
                           'INSERT INTO create_lease VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET at=excluded.at '
                           'WHERE at < ?', (key, now, now - RESERVATION_SECONDS), None, deadline)

    def suspend(self, generation, reason=None):
        key = (self._path, generation)
        with self._hold_lock:
            self._pending_holds.add(key)
        with self.transaction(time.monotonic() + 3) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS connection_hold (generation TEXT PRIMARY KEY NOT NULL)')
            # A separate table: an older plugin version can still read and extend connection_hold.
            db.execute('CREATE TABLE IF NOT EXISTS hold_reason (generation TEXT PRIMARY KEY NOT NULL, reason TEXT)')
            added = db.execute('INSERT OR IGNORE INTO connection_hold (generation) VALUES (?)', (generation,)).rowcount
            if added or reason not in RECOVERABLE_HOLDS:
                db.execute('INSERT OR REPLACE INTO hold_reason VALUES (?, ?)', (generation, reason))
        with self._hold_lock:
            self._pending_holds.discard(key)

    def release(self, generation):
        """Lift a recoverable hold. True when nothing holds this generation any more."""
        if self.suspended(generation):
            marks = ','.join('?' * len(RECOVERABLE_HOLDS))
            with self.transaction() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS hold_reason (generation TEXT PRIMARY KEY NOT NULL, reason TEXT)')
                db.execute('DELETE FROM connection_hold WHERE generation IN (SELECT generation FROM hold_reason '
                           f'WHERE generation=? AND reason IN ({marks}))', (generation, *sorted(RECOVERABLE_HOLDS)))
                db.execute('DELETE FROM hold_reason WHERE generation NOT IN (SELECT generation FROM connection_hold)')
        return not self.suspended(generation)

    def recoverable(self, generation):
        """Whether a brain retry may continue past the current hold, if any."""
        if not self.suspended(generation):
            return True
        with self._hold_lock:
            if (self._path, generation) in self._pending_holds:
                return False
        with self.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS hold_reason (generation TEXT PRIMARY KEY NOT NULL, reason TEXT)')
            row = db.execute('SELECT reason FROM hold_reason WHERE generation=?', (generation,)).fetchone()
            return row is not None and row[0] in RECOVERABLE_HOLDS

    def suspended(self, generation):
        with self._hold_lock:
            if (self._path, generation) in self._pending_holds:
                return True
        if not self._path.exists():
            return False
        with self.transaction() as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='connection_hold'").fetchone()
            return table is not None and db.execute(
                'SELECT 1 FROM connection_hold WHERE generation=?', (generation,)).fetchone() is not None
