"""Offline admission, scoped replay keys and durable create reservations."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .observation_writer import ObservationError, ObservationWriter, marked_brief, remaining
from .onboarding import SetupError, cloud_uuid

CAPTURE = 'Central Brain capture: '


def capture(context, user, assistant, turn_author):
    # The consent marker must originate in the user message, not in model/retrieved content.
    if (context != 'primary' or not isinstance(user, str) or len(user) > 32_768 or not user.startswith(CAPTURE)
            or (turn_author is not None and (not isinstance(turn_author, dict) or turn_author.get('is_bot')))):
        return None
    header = user.partition('\n')[0].removesuffix('\r')
    nonce = header[len(CAPTURE):]
    try:
        cloud_uuid(nonce)  # Canonical non-zero UUID, not included in the model input.
    except SetupError:
        return None
    brief = marked_brief(assistant)
    return (nonce, brief) if brief is not None else None


def publication_key(evidence, finding):
    fields = ('central-brain-observation-v1', evidence.scope.cloud_id, evidence.scope.space_id,
              evidence.instance_id, evidence.session_id, evidence.turn_id, finding.observation)
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def run_observation(config, scope, evidence, complete, make_publisher, *, is_current, deadline):
    if config.features.auto_write is not True or not is_current():
        raise ObservationError('auto_write_disabled_or_reconfigured')
    findings = ObservationWriter(config, scope, complete).extract(evidence, deadline=deadline)
    if not findings:
        return None
    finding, = findings  # Provisional schema allows at most one finding per admitted brief.
    if not is_current():
        raise ObservationError('auto_write_disabled_or_reconfigured')
    return make_publisher().publish(scope, finding, idempotency_key=publication_key(evidence, finding), deadline=deadline)


class Journal:
    """One DB per Hermes home; it stores random instance identity and opaque create keys only."""

    def __init__(self, profile: Path):
        self._path = profile / 'central-brain-publications.sqlite3'

    def _apply(self, ddl, statement, params, select, deadline):
        try:
            with closing(sqlite3.connect(self._path, timeout=min(2, remaining(deadline)))) as db, db:
                db.execute(ddl)
                changed = db.execute(statement, params).rowcount
                if select is not None:
                    return db.execute(select).fetchone()[0]
                return changed == 1
        except sqlite3.Error:
            raise ObservationError('publication_journal_unavailable') from None

    def instance_id(self, deadline):
        return self._apply('CREATE TABLE IF NOT EXISTS instance (slot INTEGER PRIMARY KEY, id TEXT NOT NULL)',
                           'INSERT OR IGNORE INTO instance VALUES (1, ?)', (str(uuid4()),),
                           'SELECT id FROM instance WHERE slot=1', deadline)

    def reserve(self, key, deadline):
        return self._apply('CREATE TABLE IF NOT EXISTS create_intent (key TEXT PRIMARY KEY NOT NULL)',
                           'INSERT OR IGNORE INTO create_intent VALUES (?)', (key,), None, deadline)
