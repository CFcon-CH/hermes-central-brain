"""Delivery proof for brain packages: which finding is confirmed, which failed, and when it is tried again.

The hand-off card stays the only copy of a package. The ledger beside the brain profile's journal holds
card IDs, opaque digests, fixed reason codes, wiki topics, page IDs and times, never finding text.
"""
from contextlib import closing, contextmanager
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
    """Two separate records. ``deliveries``: what became of each finding on each card. ``publications``: where this
    machine published a finding, and as what. No card can change another card's result, and seeing an old page again
    is no new save.
    """

    def __init__(self, home):
        self._path = home / 'central-brain-delivery.sqlite3'

    @staticmethod
    def _prepare(db):
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS deliveries (card TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, '
                   'attempts INTEGER NOT NULL DEFAULT 0, run TEXT, asked TEXT, failure TEXT, failed_at REAL, '
                   'PRIMARY KEY (card, digest))')
        # A row exists from the moment a write may have been sent. An empty topic means an observation page.
        db.execute('CREATE TABLE IF NOT EXISTS publications (digest TEXT PRIMARY KEY NOT NULL, topic TEXT, '
                   'page_id TEXT, saved_at REAL)')
        # Cards closed before this moment belong to a version that kept no proof.
        db.execute('CREATE TABLE IF NOT EXISTS ledger_start (at REAL NOT NULL)')
        db.execute('INSERT INTO ledger_start SELECT ? WHERE NOT EXISTS (SELECT 1 FROM ledger_start)', (time.time(),))

    @contextmanager
    def _open(self):
        with self.transaction() as db:
            self._prepare(db)
            yield db

    # --- What happened on one card ---

    def fail(self, card, digest, reason, run):
        """A publish call failed. Several calls in one worker run count as one attempt."""
        with self._open() as db:
            db.execute("INSERT INTO deliveries (card, digest, state, attempts, run, failure, failed_at) VALUES (?, ?, 'failed', 1, ?, ?, ?) "
                       "ON CONFLICT DO UPDATE SET state='failed', attempts=attempts + (run IS NOT excluded.run), "
                       'run=excluded.run, failure=excluded.failure, failed_at=excluded.failed_at',
                       (card, digest, run, reason, time.time()))

    def ask(self, card, digests, run):
        with self._open() as db:
            db.executemany("INSERT INTO deliveries (card, digest, state, asked) VALUES (?, ?, 'asked', ?) "
                           'ON CONFLICT DO UPDATE SET asked=excluded.asked', [(card, digest, run) for digest in digests])

    def ignored(self, card, digests, run):
        """The run was asked and still sent nothing: an attempt as well, or the retries would never end."""
        with self._open() as db:
            db.executemany('UPDATE deliveries SET attempts=attempts + 1, run=?, failure=?, failed_at=? WHERE card=? AND digest=?',
                           [(run, NOT_ATTEMPTED, time.time(), card, digest) for digest in digests])

    def decline(self, card, digest):
        """False once a write for this card may have been sent or has failed: that must not end as a refusal."""
        with self._open() as db:
            return db.execute("INSERT INTO deliveries (card, digest, state) VALUES (?, ?, 'declined') "
                              "ON CONFLICT DO UPDATE SET state='declined', attempts=0 WHERE state IN ('asked', 'declined')",
                              (card, digest)).rowcount == 1

    def confirm(self, card, digest, page_id, *, seen):
        """``seen``: the page already had the finding. That is a save only if this machine had sent it before."""
        with self._open() as db:
            db.execute("INSERT INTO deliveries (card, digest, state) VALUES (?, ?, 'confirmed') "
                       "ON CONFLICT DO UPDATE SET state='confirmed', attempts=0, run=NULL", (card, digest))
            db.execute('UPDATE publications SET page_id=?, saved_at=CASE WHEN ? THEN COALESCE(saved_at, ?) ELSE ? END '
                       'WHERE digest=?', (page_id, seen, time.time(), time.time(), digest))

    def inherit(self, card, successor):
        """A new card for an early closed one starts with what is known, so a begun write stays begun there as well."""
        with self._open() as db:
            db.execute("INSERT OR IGNORE INTO deliveries (card, digest, state) SELECT ?, digest, state FROM deliveries "
                       "WHERE card=? AND state != 'asked'", (successor, card))

    def cards(self):
        """``{card: {digest: row}}``"""
        found = {}
        if self.path.exists():
            names = ('card', 'digest', 'state', 'attempts', 'run', 'asked', 'failure', 'failed_at')
            with self._open() as db:
                for row in db.execute(f'SELECT {", ".join(names)} FROM deliveries'):
                    found.setdefault(row[0], {})[row[1]] = dict(zip(names, row))
        return found

    # --- Where a finding was published ---

    def choice(self, digest, topic):
        """The topic of an earlier write that may have been sent, otherwise the given one."""
        with self._open() as db:
            row = db.execute('SELECT topic FROM publications WHERE digest=?', (digest,)).fetchone()
            return topic if row is None else row[0]

    def commit_to(self, card, digest, topic):
        """Immediately before a write is sent: fix the kind and topic of the finding, and note the write on its card.

        The process can die before it hears of the result. The card then still says that a write may have been sent,
        and only a verified result settles that.
        """
        with self._open() as db:
            db.execute('INSERT OR IGNORE INTO publications (digest, topic) VALUES (?, ?)', (digest, topic))
            if db.execute('SELECT topic FROM publications WHERE digest=?', (digest,)).fetchone()[0] != topic:
                raise ObservationError('publication_in_progress')  # Another run chose first, a moment ago.
            db.execute("INSERT INTO deliveries (card, digest, state) VALUES (?, ?, 'sending') "
                       "ON CONFLICT DO UPDATE SET state='sending'", (card, digest))

    def last_saved(self):
        """``(time, page_id)`` of the newest verified save, or None."""
        if not self.path.exists():
            return None
        with self._open() as db:
            return db.execute('SELECT saved_at, page_id FROM publications WHERE saved_at IS NOT NULL '
                              'ORDER BY saved_at DESC LIMIT 1').fetchone()

    def start(self):
        with self._open() as db:
            return db.execute('SELECT at FROM ledger_start').fetchone()[0]

    def started_at(self):
        return self.start() if self.path.exists() else None


def ledger():
    """The brain profile's ledger. Other profiles read it for status and closing checks, and to reissue a card."""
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


def _indexes(digests, chosen):
    return ', '.join(f'index {digests.index(digest)}' for digest in chosen)


def _refusal(task, tool_name, worker):
    digests = list(dict.fromkeys(package_digests(task)))
    book, run = ledger(), worker_run()
    rows = book.cards().get(task.id, {})
    unsettled = [digest for digest in digests if rows.get(digest, {}).get('state') not in SETTLED]
    if not unsettled:
        declined = [digest for digest in digests if rows[digest]['state'] == 'declined']
        if not declined or not worker or tool_name not in FINISHING_TOOLS:
            return None
        return (f'Abgelehnt und damit nicht gespeichert: {_indexes(digests, declined)}. So eine Karte gilt nicht als erledigt. '
                'Schliesse sie mit kanban_block (kind needs_input) und nenne je Ablehnung den Grund, damit ein Mensch entscheidet.')
    if not worker:
        # A block or a park keeps the card open, so only finishing it from outside is refused.
        return (f'{len(unsettled)} von {len(digests)} Befunden dieser Central-Brain-Karte haben kein bestätigtes Ergebnis. '
                'Die Karte bleibt offen und wird automatisch erneut gesendet.') if tool_name in FINISHING_TOOLS else None
    silent = [digest for digest in unsettled if digest not in rows or rows[digest]['run'] != run]
    if any(digest not in rows or rows[digest]['asked'] != run for digest in silent):
        book.ask(task.id, silent, run)
        begun = any(rows.get(digest, {}).get('state') in ('sending', 'failed') for digest in silent)
        return (f'Noch kein Ergebnis für {_indexes(digests, silent)}. Rufe dafür jetzt central_brain_publish auf. Ziel, vorhandene Seiten und '
                'Dubletten prüft das Modul selbst, eigene Lesewerkzeuge brauchst du nicht. Unbelegtes speichert es als Annahme. '
                + ('Ein früherer Versuch ist noch ungeklärt. ' if begun
                   else 'Nur was nicht dauerhaft gilt oder nicht in den Space gehört, lehnst du dort mit decline ab. ')
                + 'Danach schliesst du die Karte.')
    if silent:
        book.ignored(task.id, silent, run)
        rows = book.cards()[task.id]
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
