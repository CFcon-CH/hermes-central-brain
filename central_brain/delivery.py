"""Delivery proof for brain packages: what became of every finding, and when it may be tried again.

The ledger beside the brain profile's journal holds package keys, opaque digests, fixed reason codes, wiki topics, page IDs
and times, never finding text. A finding waits until the ledger has an outcome for it. What the board says about its card
is never an outcome.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import os
import sqlite3
import time

from . import auto_observe
from .observation_runtime import Journal
from .observation_writer import ObservationError

BRAIN = 'brain'
# Wait after the nth attempt without an outcome. After the last one the finding is parked until a person sends it again.
# The shortest is longer than one publication may run, so a due finding has no attempt of its own under way.
RETRY_DELAYS = (5 * 60, 15 * 60, 3600, 4 * 3600, 12 * 3600, 24 * 3600, 24 * 3600)
NOT_ATTEMPTED = 'not_attempted'
CLOSING_TOOLS = ('kanban_complete', 'kanban_request_review', 'kanban_block', 'kanban_schedule')
FINISHING_TOOLS = CLOSING_TOOLS[:2]
_UNTRIED = {'number': 0, 'due': 0, 'sent': 0, 'failure': None, 'failed_at': None, 'result': None, 'page_id': None}
_asked = set()  # Runs of this process that were asked for their missing findings.
_logger = logging.getLogger(__name__)


def finding_digest(destination, text):
    """The same finding for the same space is one publication, in whichever package it arrives."""
    return auto_observe._hash((destination, 'finding', text))


def _digests(content):
    destination, findings = content
    return [finding_digest(destination, text) for _, text in findings]


def package_digests(task):
    return _digests(auto_observe.package(task))


def body_digests(body):
    return _digests(auto_observe.read_body(body))


class Ledger(Journal):
    """``attempts``: how often a finding of a package was tried, and when it is due again. ``outcomes``: what became of it,
    written once and never changed. ``choices``: as what this machine publishes a finding, in whichever package.
    """

    def __init__(self, home):
        self._path = home / 'central-brain-delivery.sqlite3'

    @contextmanager
    def _open(self):
        with self.transaction() as db:
            db.execute('BEGIN IMMEDIATE')
            # No date after an attempt means parked. ``sent``: this package may have written, so it cannot be declined.
            db.execute('CREATE TABLE IF NOT EXISTS attempts (key TEXT NOT NULL, digest TEXT NOT NULL, number INTEGER NOT NULL, due REAL, '
                       'sent INTEGER NOT NULL, failure TEXT, failed_at REAL, PRIMARY KEY (key, digest))')
            # ``size``: how many findings the package has, for the case that its text cannot be read any more.
            db.execute('CREATE TABLE IF NOT EXISTS outcomes (key TEXT NOT NULL, digest TEXT NOT NULL, size INTEGER NOT NULL, '
                       'result TEXT NOT NULL, page_id TEXT, reason TEXT, at REAL NOT NULL, PRIMARY KEY (key, digest), '
                       "CHECK ((result = 'declined') = (page_id IS NULL)))")
            # A row exists from the moment a write may have been sent. An empty topic means an observation page.
            db.execute('CREATE TABLE IF NOT EXISTS choices (digest TEXT PRIMARY KEY NOT NULL, topic TEXT)')
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='publications'").fetchone():  # Its name in a preview version.
                db.execute('INSERT OR IGNORE INTO choices SELECT digest, topic FROM publications')
            yield db

    def _rows(self, sql, *params):
        """Without a write lock, so a ledger that takes no more notes still shows what waits."""
        if not self.path.exists():
            return []
        with self.transaction() as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='attempts'").fetchone() is None:
                return []
            return [dict(row) for row in db.execute(sql, params)]

    def waiting(self, digests):
        """The one answer to what waits: ``{(key, digest): state}`` of ``{key: digests}`` without the findings that have an outcome."""
        states = {(key, digest): dict(_UNTRIED) for key, names in digests.items() for digest in names}
        for row in self._rows('SELECT * FROM attempts'):
            if (row['key'], row['digest']) in states:
                states[row['key'], row['digest']].update(row)
        for row in self._rows('SELECT key, digest FROM outcomes'):
            states.pop((row['key'], row['digest']), None)
        return states

    def outcome(self, key, digest):
        return next(iter(self._rows('SELECT * FROM outcomes WHERE key=? AND digest=?', key, digest)), None)

    def settled(self, key):
        """Whether the whole package has outcomes, without knowing its text."""
        return any(row['done'] for row in self._rows('SELECT count(*) >= max(size) AS done FROM outcomes WHERE key=?', key))

    def begin(self, key, digest, *, sent=True):
        """The one gate for every attempt. If the finding is due, count it and set its next date, all in one statement.

        Returns the number of the attempt, or None if there is nothing to do now. Once a write may be sent, only a verified
        page settles the finding, even if this process dies.
        """
        with self._open() as db:
            row = db.execute(
                'INSERT INTO attempts (key, digest, number, due, sent) SELECT :key, :digest, 1, :now + :first, :sent '
                'WHERE NOT EXISTS (SELECT 1 FROM outcomes WHERE key=:key AND digest=:digest) '
                "ON CONFLICT DO UPDATE SET number=number + 1, due=:now + json_extract(:delays, '$[' || number || ']'), "
                'sent=max(sent, excluded.sent) WHERE due <= :now RETURNING number',
                {'key': key, 'digest': digest, 'now': time.time(), 'first': RETRY_DELAYS[0], 'delays': json.dumps(RETRY_DELAYS),
                 'sent': sent}).fetchone()
        return row and row[0]

    def fail(self, key, digest, number, reason):
        """Changes nothing once another attempt has begun."""
        with self._open() as db:
            db.execute('UPDATE attempts SET failure=?, failed_at=? WHERE key=? AND digest=? AND number=?',
                       (reason, time.time(), key, digest, number))

    def confirm(self, key, digest, size, page_id, *, seen):
        """A page counts whenever it is confirmed, however late.

        ``seen``: the page already had the finding. That is a save only if this machine had sent it and never heard back.
        """
        with self._open() as db:
            saved = not seen or (db.execute('SELECT 1 FROM choices WHERE digest=?', (digest,)).fetchone() and not db.execute(
                "SELECT 1 FROM outcomes WHERE digest=? AND result='written'", (digest,)).fetchone())
            db.execute('INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, NULL, ?) ON CONFLICT DO NOTHING',
                       (key, digest, size, 'written' if saved else 'already_published', page_id, time.time()))

    def decline(self, key, digest, size, reason):
        """False once a write may have been sent: that must not end as a refusal."""
        with self._open() as db:
            db.execute("INSERT OR IGNORE INTO outcomes SELECT ?, ?, ?, 'declined', NULL, ?, ? "
                       'WHERE NOT EXISTS (SELECT 1 FROM attempts WHERE key=? AND digest=? AND sent) '
                       'AND NOT EXISTS (SELECT 1 FROM choices WHERE digest=?)', (key, digest, size, reason, time.time(), key, digest, digest))
        return (self.outcome(key, digest) or {}).get('result') == 'declined'

    def release(self, key):
        """A person sends the package again: all its attempts are free once more, the first one now."""
        with self._open() as db:
            db.execute('UPDATE attempts SET number=0, due=0 WHERE key=?', (key,))

    # --- As what a finding is published ---

    def choice(self, digest, topic):
        """The topic of an earlier write that may have been sent, otherwise the given one."""
        rows = self._rows('SELECT topic FROM choices WHERE digest=?', digest)
        return rows[0]['topic'] if rows else topic

    def choose(self, digest, topic):
        """Immediately before a write is sent: fix the kind and topic of the finding for every later attempt."""
        with self._open() as db:
            db.execute('INSERT OR IGNORE INTO choices VALUES (?, ?)', (digest, topic))
            if db.execute('SELECT topic FROM choices WHERE digest=?', (digest,)).fetchone()[0] != topic:
                raise ObservationError('publication_in_progress')  # Another package with the same finding chose first.

    # --- For the status ---

    def latest(self):
        """The newest verified save and the newest failure, each None if there was none."""
        return [next(iter(self._rows(sql)), None) for sql in (
            "SELECT at, page_id FROM outcomes WHERE result='written' ORDER BY at DESC LIMIT 1",
            'SELECT failed_at, failure FROM attempts WHERE failed_at IS NOT NULL ORDER BY failed_at DESC LIMIT 1')]

    def declined(self, since):
        return self._rows("SELECT key, reason, at FROM outcomes WHERE result='declined' AND at >= ? ORDER BY at DESC", since)


def ledger():
    """The brain profile's ledger. Every profile on this machine hands over to it and reads it."""
    from hermes_cli.profiles import current_profile_name, get_profile_dir
    from hermes_constants import get_hermes_home

    return Ledger(get_hermes_home() if current_profile_name() == BRAIN else get_profile_dir(BRAIN))


@auto_observe.best_effort('forget_failed')
def forget_saved(outbox):
    """The outbox lets go of the text of every package that is completely settled."""
    packages = {key: body_digests(body) for key, _, body, board, _ in outbox.unsaved() if board}
    needed = {key for key, _ in ledger().waiting(packages)} if packages else ()
    for key in packages.keys() - needed:
        outbox.forget(key)


def is_handoff(task):
    return task is not None and (task.idempotency_key or '').startswith(auto_observe.KEY_PREFIX)


def _load(card, board):
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    with closing(connect(board=board) if board else connect()) as db:
        return kanban_db.get_task(db, card)


def gate(tool_name='', args=None, **_ids):
    """``pre_tool_call``: a hand-off card cannot be closed while one of its findings has no verified result."""
    if tool_name not in CLOSING_TOOLS:
        return None
    args = args if isinstance(args, dict) else {}
    own = os.environ.get('HERMES_KANBAN_TASK')
    card = args.get('task_id') or own
    if not card:
        return None
    from .brain_publication import worker_context

    worker = card == own and worker_context()
    try:
        task = _load(card, args.get('board'))
        message = _refusal(task, tool_name, worker) if is_handoff(task) else None
    except Exception:
        # Never let an unreadable board or ledger stop unrelated board work in another profile.
        _logger.warning('Central Brain delivery: gate_unavailable')
        if not worker or tool_name not in FINISHING_TOOLS:
            return None
        message = ('Der Zustellnachweis dieser Karte ist gerade nicht lesbar oder die Karte liess sich nicht parken. Schliesse sie nicht '
                   'mit kanban_complete ab, sondern melde das mit kanban_block.')
    return None if message is None else {'action': 'block', 'message': message}


def _indexes(digests, chosen):
    return ', '.join(f'index {digests.index(digest)}' for digest in chosen)


def _refusal(task, tool_name, worker):
    key, digests = task.idempotency_key, list(dict.fromkeys(package_digests(task)))
    book = ledger()
    waiting = book.waiting({key: digests})
    if not waiting:
        declined = [digest for digest in digests if book.outcome(key, digest)['result'] == 'declined']
        if not declined or not worker or tool_name not in FINISHING_TOOLS:
            return None
        return (f'Abgelehnt und damit nicht gespeichert: {_indexes(digests, declined)}. So eine Karte gilt nicht als erledigt. '
                'Schliesse sie mit kanban_block (kind needs_input) und nenne je Ablehnung den Grund, damit ein Mensch entscheidet.')
    if not worker:
        # A block or a park keeps the card open, so only finishing it from outside is refused.
        return (f'{len(waiting)} von {len(digests)} Befunden dieser Central-Brain-Karte haben kein bestätigtes Ergebnis. '
                'Die Karte bleibt offen und wird automatisch erneut gesendet.') if tool_name in FINISHING_TOOLS else None
    now, run = time.time(), (task.id, os.environ.get('HERMES_KANBAN_RUN_ID'))
    silent = [digest for (_, digest), state in waiting.items() if state['due'] is not None and state['due'] <= now]
    if silent and run not in _asked:
        _asked.add(run)
        begun = any(waiting[key, digest]['sent'] for digest in silent)
        return (f'Noch kein Ergebnis für {_indexes(digests, silent)}. Rufe dafür jetzt central_brain_publish auf. Ziel, vorhandene Seiten und '
                'Dubletten prüft das Modul selbst, eigene Lesewerkzeuge brauchst du nicht. Unbelegtes speichert es als Annahme. '
                + ('Ein früherer Versuch ist noch ungeklärt. ' if begun
                   else 'Nur was nicht dauerhaft gilt oder nicht in den Space gehört, lehnst du dort mit decline ab. ')
                + 'Danach schliesst du die Karte.')
    for digest in silent:  # Asked and still nothing sent. That counts too, or the retries would never end.
        book.fail(key, digest, book.begin(key, digest, sent=False), NOT_ATTEMPTED)
    return _park(task, len(digests), list(book.waiting({key: digests}).values()))


def _park(task, total, waiting):
    """Give the claim back and let the board's own timer start the next attempt, once everything on the card is due."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    until = max((int(state['due']) + 1 for state in waiting if state['due'] is not None), default=None)
    reason = max(waiting, key=lambda state: state['failed_at'] or 0)['failure'] or 'publication_in_progress'
    when = ('Kein weiterer automatischer Termin' if until is None
            else 'Nächster Versuch ' + datetime.fromtimestamp(until).strftime('%d.%m., %H:%M Uhr'))
    text = (f'Central Brain: {len(waiting)} von {total} Befunden noch nicht gespeichert (Grund: {reason}, '
            f'Versuch {max(state["number"] for state in waiting)}). {when}. Das Paket bleibt auf dieser Karte erhalten.')
    with closing(connect()) as db:
        parked = kanban_db.schedule_task(
            db, task.id, reason=text, expected_run_id=task.current_run_id,
            until=None if until is None else datetime.fromtimestamp(until, timezone.utc).isoformat())
    if not parked:
        raise ObservationError('park_refused')
    return text + ' Die Karte ist geparkt. Ruf keine weiteren Werkzeuge auf und beende deinen Zug.'
