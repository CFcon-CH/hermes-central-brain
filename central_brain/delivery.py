"""Delivery proof for brain packages: which finding is confirmed, which failed, and when it is tried again.

The hand-off card stays the only copy of a package. The ledger beside the brain profile's journal holds
opaque digests, fixed reason codes, page IDs and times, never finding text.
"""
from contextlib import closing
from datetime import datetime, timezone
import logging
import os
import time

from . import auto_observe
from .observation_runtime import Journal
from .observation_writer import ObservationError

BRAIN = 'brain'
# Wait after the nth failed attempt. After the last one the card waits without a timer.
RETRY_DELAYS = (5 * 60, 15 * 60, 3600, 4 * 3600, 12 * 3600, 24 * 3600, 24 * 3600)
SETTLED = ('confirmed', 'declined')
NOT_ATTEMPTED = 'not_attempted'
CLOSING_TOOLS = ('kanban_complete', 'kanban_request_review', 'kanban_block', 'kanban_schedule')
FINISHING_TOOLS = CLOSING_TOOLS[:2]
_logger = logging.getLogger(__name__)


def finding_digest(destination, text):
    """The same finding for the same space is one delivery, on whichever card it arrives."""
    return auto_observe._hash((destination, 'finding', text))


def package_digests(task):
    destination, findings = auto_observe.package(task)
    return [finding_digest(destination, text) for _, text in findings]


class Ledger(Journal):
    def __init__(self, home):
        self._path = home / 'central-brain-delivery.sqlite3'

    @staticmethod
    def _prepare(db):
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS findings (digest TEXT PRIMARY KEY NOT NULL, state TEXT NOT NULL, '
                   'attempts INTEGER NOT NULL DEFAULT 0, run TEXT, page_id TEXT, settled_at REAL, '
                   'failure TEXT, failed_at REAL)')
        # Cards closed before this moment belong to a version that kept no proof.
        db.execute('CREATE TABLE IF NOT EXISTS ledger_start (at REAL NOT NULL)')
        db.execute('INSERT INTO ledger_start SELECT ? WHERE NOT EXISTS (SELECT 1 FROM ledger_start)', (time.time(),))

    def _write(self, statement, rows):
        with self.transaction() as db:
            self._prepare(db)
            db.executemany(statement, rows)

    def fail(self, digests, reason, run):
        """Count one attempt per finding and worker run; a settled finding stays settled."""
        self._write("INSERT INTO findings (digest, state, attempts, run, failure, failed_at) VALUES (?, 'failed', 1, ?, ?, ?) "
                    "ON CONFLICT(digest) DO UPDATE SET state='failed', attempts=attempts + (run IS NOT excluded.run), "
                    "run=excluded.run, failure=excluded.failure, failed_at=excluded.failed_at "
                    "WHERE state NOT IN ('confirmed', 'declined')",
                    [(digest, run, reason, time.time()) for digest in digests])

    def settle(self, digest, state, *, page_id=None):
        self._write('INSERT INTO findings (digest, state, page_id, settled_at) VALUES (?, ?, ?, ?) '
                    'ON CONFLICT(digest) DO UPDATE SET state=excluded.state, attempts=0, run=NULL, '
                    'page_id=excluded.page_id, settled_at=excluded.settled_at', [(digest, state, page_id, time.time())])

    def ask(self, digests):
        self._write("INSERT OR IGNORE INTO findings (digest, state) VALUES (?, 'asked')", [(digest,) for digest in digests])

    def start(self):
        with self.transaction() as db:
            self._prepare(db)
            return db.execute('SELECT at FROM ledger_start').fetchone()[0]

    def started_at(self):
        return self.start() if self.path.exists() else None

    def rows(self):
        if not self.path.exists():
            return {}
        with self.transaction() as db:
            self._prepare(db)
            names = ('digest', 'state', 'attempts', 'page_id', 'settled_at', 'failure', 'failed_at')
            return {row[0]: dict(zip(names, row)) for row in db.execute(f'SELECT {", ".join(names)} FROM findings')}


def ledger():
    """The brain profile's ledger. Only its workers write; other profiles read it for status and closing checks."""
    from hermes_cli.profiles import current_profile_name, get_profile_dir
    from hermes_constants import get_hermes_home

    return Ledger(get_hermes_home() if current_profile_name() == BRAIN else get_profile_dir(BRAIN))


def is_handoff(task):
    return task is not None and (task.idempotency_key or '').startswith(auto_observe.KEY_PREFIX)


def _load(card, board):
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    with closing(connect(board=board) if board else connect()) as db:
        return kanban_db.get_task(db, card)


def worker_run():
    return os.environ.get('HERMES_KANBAN_RUN_ID') or None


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


def _refusal(task, tool_name, worker):
    digests = list(dict.fromkeys(package_digests(task)))
    book = ledger()
    rows = book.rows()
    unsettled = [digest for digest in digests if rows.get(digest, {}).get('state') not in SETTLED]
    if not unsettled:
        return None
    if not worker:
        # A block or a park keeps the card open, so only finishing it from outside is refused.
        return (f'{len(unsettled)} von {len(digests)} Befunden dieser Central-Brain-Karte haben kein bestätigtes Ergebnis. '
                'Die Karte bleibt offen und wird automatisch erneut gesendet.') if tool_name in FINISHING_TOOLS else None
    untried = [digest for digest in unsettled if digest not in rows]
    if untried:
        book.ask(untried)
        indexes = ', '.join(f'index {digests.index(digest)}' for digest in untried)
        return (f'Noch kein Ergebnis für {indexes}. Rufe dafür jetzt central_brain_publish auf oder lehne den Befund dort '
                'mit decline ab. Danach schliesst du die Karte.')
    ignored = [digest for digest in unsettled if rows[digest]['state'] == 'asked']
    if ignored:
        book.fail(ignored, NOT_ATTEMPTED, worker_run())
        rows = book.rows()
    refusal = _park(task, len(digests), [rows[digest] for digest in unsettled])
    from . import watch

    watch.review()
    return refusal


def _park(task, total, failed):
    """Give the claim back and let the board's own timer start the next attempt."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    attempts = max(row['attempts'] for row in failed)
    reason = max(failed, key=lambda row: row['failed_at'])['failure']
    until = None if attempts > len(RETRY_DELAYS) else int(time.time() + RETRY_DELAYS[attempts - 1])
    when = ('Kein weiterer automatischer Termin' if until is None
            else 'Nächster Versuch ' + datetime.fromtimestamp(until).strftime('%d.%m., %H:%M Uhr'))
    text = (f'Central Brain: {len(failed)} von {total} Befunden noch nicht gespeichert (Grund: {reason}, '
            f'Versuch {attempts}). {when}. Das Paket bleibt auf dieser Karte erhalten.')
    with closing(connect()) as db:
        parked = kanban_db.schedule_task(
            db, task.id, reason=text, expected_run_id=task.current_run_id,
            until=None if until is None else datetime.fromtimestamp(until, timezone.utc).isoformat())
    if not parked:
        raise ObservationError('park_refused')
    return text + ' Die Karte ist geparkt. Ruf keine weiteren Werkzeuge auf und beende deinen Zug.'
