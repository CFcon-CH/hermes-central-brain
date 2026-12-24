"""Delivery proof for brain packages: what was handed over, what became of it, and who may try again.

The hand-off card stays the only copy of a package. The ledger beside the brain profile's journal holds card IDs,
opaque digests, fixed reason codes, wiki topics, page IDs and times, never finding text. A finding waits until the
ledger has a result for it. What the board says about its card is never a result.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import logging
import os
import sqlite3
import time
from uuid import uuid4

from . import auto_observe
from .observation_runtime import RESERVATION_SECONDS, Journal
from .observation_writer import ObservationError

BRAIN = 'brain'
# Wait after the nth attempt without a result. After the last one the card is parked until a person sends it again.
RETRY_DELAYS = (5 * 60, 15 * 60, 3600, 4 * 3600, 12 * 3600, 24 * 3600, 24 * 3600)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
NOT_ATTEMPTED = 'not_attempted'
CLOSING_TOOLS = ('kanban_complete', 'kanban_request_review', 'kanban_block', 'kanban_schedule')
FINISHING_TOOLS = CLOSING_TOOLS[:2]
_WAITS = 'NOT EXISTS (SELECT 1 FROM results WHERE results.card=findings.card AND results.digest=findings.digest)'
_asked = set()  # Runs of this process that were asked for their missing findings.
_logger = logging.getLogger(__name__)


def finding_digest(destination, text):
    """The same finding for the same space is one publication, on whichever card it arrives."""
    return auto_observe._hash((destination, 'finding', text))


def package_digests(task):
    destination, findings = auto_observe.package(task)
    return [finding_digest(destination, text) for _, text in findings]


class Ledger(Journal):
    """``findings``: what was handed over on which card, its attempts and its disruption. ``results``: what became of
    it, written once and never changed. ``choices``: as what this machine publishes a finding, on whichever card.
    """

    def __init__(self, home):
        self._path = home / 'central-brain-delivery.sqlite3'

    @contextmanager
    def _open(self):
        with self.transaction() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS findings (card TEXT NOT NULL, digest TEXT NOT NULL, since REAL NOT NULL, board TEXT NOT NULL, '
                       'attempts INTEGER NOT NULL DEFAULT 0, attempt TEXT, expires REAL NOT NULL DEFAULT 0, run TEXT, '
                       'failure TEXT, failed_at REAL, incident TEXT, PRIMARY KEY (card, digest))')
            db.execute('CREATE TABLE IF NOT EXISTS results (card TEXT NOT NULL, digest TEXT NOT NULL, result TEXT NOT NULL, '
                       "page_id TEXT, at REAL NOT NULL, PRIMARY KEY (card, digest), CHECK ((result = 'declined') = (page_id IS NULL)))")
            # A row exists from the moment a write may have been sent. An empty topic means an observation page.
            db.execute('CREATE TABLE IF NOT EXISTS choices (digest TEXT PRIMARY KEY NOT NULL, topic TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS incidents (id TEXT PRIMARY KEY NOT NULL, board TEXT NOT NULL, opened REAL NOT NULL, '
                       'reported REAL, closed REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS checks (slot INTEGER PRIMARY KEY, at REAL NOT NULL)')
            yield db

    def _rows(self, sql, *params):
        """Without a write lock, so a ledger that takes no more writes still shows what waits."""
        if not self.path.exists():
            return []
        with self.transaction() as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='findings'").fetchone() is None:
                return []
            return [dict(row) for row in db.execute(sql, params)]

    def _write(self, sql, *rows):
        with self._open() as db:
            db.executemany(sql, rows)

    # --- One finding on one card ---

    def register(self, card, digests, since, board=None):
        """From here on every finding of this card waits for a result, whatever happens to the card."""
        board = str(auto_observe.board_path(board))
        self._write('INSERT OR IGNORE INTO findings (card, digest, since, board) VALUES (?, ?, ?, ?)',
                    *[(card, digest, since, board) for digest in digests])

    def card(self, card):
        """``{digest: row}`` with the result, if there is one."""
        return {row['digest']: row for row in self._rows(
            'SELECT * FROM findings LEFT JOIN results USING (card, digest) WHERE card=?', card)}

    def waiting(self, incident=None):
        return self._rows(f'SELECT * FROM findings WHERE {_WAITS} AND (? IS NULL OR incident=?)', incident, incident)

    def begin(self, card, digest, run):
        """The one gate for every attempt: admit it, count it and give it an ID before anything is sent.

        It is also the note that a write may have begun. From here on only a verified result settles the finding,
        even if this process dies now.
        """
        now, attempt = time.time(), uuid4().hex
        with self._open() as db:
            if db.execute('SELECT 1 FROM findings WHERE digest=? AND expires>?', (digest, now)).fetchone():
                raise ObservationError('publication_in_progress')
            if not db.execute('UPDATE findings SET attempts=attempts + 1, attempt=?, expires=?, run=? '
                              f'WHERE card=? AND digest=? AND attempts<? AND {_WAITS}',
                              (attempt, now + RESERVATION_SECONDS, run, card, digest, MAX_ATTEMPTS)).rowcount:
                raise ObservationError('publication_parked')
        return attempt

    def fail(self, attempt, reason):
        """Changes nothing once the attempt has expired: another one may be running by now."""
        now = time.time()
        self._write('UPDATE findings SET expires=0, failure=?, failed_at=? WHERE attempt=? AND expires>?', (reason, now, attempt, now))

    def confirm(self, card, digest, attempt, page_id, *, seen):
        """A page counts whenever it is confirmed, also after the attempt has expired.

        ``seen``: the page already had the finding. That is a save only if this machine had sent it and never heard back.
        """
        with self._open() as db:
            saved = not seen or (db.execute('SELECT 1 FROM choices WHERE digest=?', (digest,)).fetchone() and not db.execute(
                "SELECT 1 FROM results WHERE digest=? AND result='written'", (digest,)).fetchone())
            db.execute('INSERT INTO results VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING',
                       (card, digest, 'written' if saved else 'already_published', page_id, time.time()))
            db.execute('UPDATE findings SET expires=0 WHERE attempt=?', (attempt,))

    def decline(self, card, digest):
        """False once a publish was attempted: a write may have been sent, and that must not end as a refusal."""
        with self._open() as db:
            db.execute("INSERT OR IGNORE INTO results (card, digest, result, at) SELECT card, digest, 'declined', ? FROM findings "
                       'WHERE card=? AND digest=? AND attempt IS NULL', (time.time(), card, digest))
            return db.execute("SELECT 1 FROM results WHERE card=? AND digest=? AND result='declined'", (card, digest)).fetchone() is not None

    def nothing_sent(self, card, digests, run):
        """The run was asked and still sent nothing. That counts too, or the retries would never end."""
        now = time.time()
        self._write('UPDATE findings SET attempts=attempts + 1, run=?, failure=?, failed_at=? '
                    'WHERE card=? AND digest=? AND expires<=? AND attempts<?',
                    *[(run, NOT_ATTEMPTED, now, card, digest, now, MAX_ATTEMPTS) for digest in digests])

    def release(self, card):
        """A person sends the card again: all its attempts are free once more."""
        self._write('UPDATE findings SET attempts=0 WHERE card=?', (card,))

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
                raise ObservationError('publication_in_progress')  # This attempt had expired, and another run chose.

    # --- Disruptions and the status ---

    def assess(self, stuck, board):
        """End every disruption with nothing left to wait for, then give each newly stuck card one, in one transaction.

        So a finding can never join a disruption that is just being ended. Returns all that this board has to show.
        """
        now = time.time()
        with self._open() as db:
            db.execute('UPDATE incidents SET closed=? WHERE closed IS NULL AND NOT EXISTS '
                       f'(SELECT 1 FROM findings WHERE incident=incidents.id AND {_WAITS})', (now,))
            new = [card for card in sorted(stuck) if db.execute(
                f'SELECT 1 FROM findings WHERE card=? AND incident IS NULL AND {_WAITS}', (card,)).fetchone()]
            if new:
                # Once something was saved in between, it is another disruption with a message of its own.
                row = db.execute('SELECT id FROM incidents WHERE board=? AND closed IS NULL AND opened >= '
                                 "(SELECT COALESCE(MAX(at), 0) FROM results WHERE result='written') ORDER BY opened DESC", (board,)).fetchone()
                incident = row[0] if row else uuid4().hex[:8]
                db.execute('INSERT OR IGNORE INTO incidents (id, board, opened) VALUES (?, ?, ?)', (incident, board, now))
                db.executemany(f'UPDATE findings SET incident=? WHERE card=? AND incident IS NULL AND {_WAITS}',
                               [(incident, card) for card in new])
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('SELECT * FROM incidents WHERE board=? ORDER BY opened', (board,))]

    def reported(self, incident):
        self._write('UPDATE incidents SET reported=? WHERE id=?', (time.time(), incident))

    def ended(self, incident):
        self._write('DELETE FROM incidents WHERE id=? AND closed IS NOT NULL', (incident,))

    def checked(self):
        self._write('INSERT OR REPLACE INTO checks VALUES (1, ?)', (time.time(),))

    def latest(self):
        """The newest verified save, the newest failure and the last complete check, each None if there was none."""
        return [next(iter(self._rows(sql)), None) for sql in (
            "SELECT at, page_id FROM results WHERE result='written' ORDER BY at DESC LIMIT 1",
            'SELECT failed_at, failure FROM findings WHERE failed_at IS NOT NULL ORDER BY failed_at DESC LIMIT 1',
            'SELECT at FROM checks')]


def ledger():
    """The brain profile's ledger. Every profile on this machine hands over to it and checks it."""
    from hermes_cli.profiles import current_profile_name, get_profile_dir
    from hermes_constants import get_hermes_home

    return Ledger(get_hermes_home() if current_profile_name() == BRAIN else get_profile_dir(BRAIN))


def register(task, since=None, board=None):
    """``since``: when the outbox accepted the package, if that is known."""
    try:
        digests = package_digests(task)
    except ObservationError:
        digests = [task.id]  # Nothing on an unreadable card can be confirmed, so it waits as a whole.
    ledger().register(task.id, digests, since or task.created_at, board)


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
    if worker:
        book.register(task.id, digests, task.created_at)
    rows = book.card(task.id)
    waiting = [digest for digest in digests if digest not in rows or rows[digest]['result'] is None]
    if not waiting:
        declined = [digest for digest in digests if rows[digest]['result'] == 'declined']
        if not declined or not worker or tool_name not in FINISHING_TOOLS:
            return None
        return (f'Abgelehnt und damit nicht gespeichert: {_indexes(digests, declined)}. So eine Karte gilt nicht als erledigt. '
                'Schliesse sie mit kanban_block (kind needs_input) und nenne je Ablehnung den Grund, damit ein Mensch entscheidet.')
    if not worker:
        # A block or a park keeps the card open, so only finishing it from outside is refused.
        return (f'{len(waiting)} von {len(digests)} Befunden dieser Central-Brain-Karte haben kein bestätigtes Ergebnis. '
                'Die Karte bleibt offen und wird automatisch erneut gesendet.') if tool_name in FINISHING_TOOLS else None
    silent = [digest for digest in waiting if rows[digest]['run'] != run and rows[digest]['attempts'] < MAX_ATTEMPTS]
    if silent and (task.id, run) not in _asked:
        _asked.add((task.id, run))
        begun = any(rows[digest]['attempt'] for digest in silent)
        return (f'Noch kein Ergebnis für {_indexes(digests, silent)}. Rufe dafür jetzt central_brain_publish auf. Ziel, vorhandene Seiten und '
                'Dubletten prüft das Modul selbst, eigene Lesewerkzeuge brauchst du nicht. Unbelegtes speichert es als Annahme. '
                + ('Ein früherer Versuch ist noch ungeklärt. ' if begun
                   else 'Nur was nicht dauerhaft gilt oder nicht in den Space gehört, lehnst du dort mit decline ab. ')
                + 'Danach schliesst du die Karte.')
    if silent:
        book.nothing_sent(task.id, silent, run)
        rows = book.card(task.id)
    refusal = _park(task, len(digests), [rows[digest] for digest in waiting])
    from . import watch

    watch.review()
    return refusal


def _park(task, total, waiting):
    """Give the claim back and let the board's own timer start the next attempt."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    attempts = max(row['attempts'] for row in waiting)
    reason = max(waiting, key=lambda row: row['failed_at'] or 0)['failure'] or 'publication_in_progress'
    until = None if attempts >= MAX_ATTEMPTS else int(time.time() + RETRY_DELAYS[attempts - 1])
    when = ('Kein weiterer automatischer Termin' if until is None
            else 'Nächster Versuch ' + datetime.fromtimestamp(until).strftime('%d.%m., %H:%M Uhr'))
    text = (f'Central Brain: {len(waiting)} von {total} Befunden noch nicht gespeichert (Grund: {reason}, '
            f'Versuch {attempts}). {when}. Das Paket bleibt auf dieser Karte erhalten.')
    with closing(connect()) as db:
        parked = kanban_db.schedule_task(
            db, task.id, reason=text, expected_run_id=task.current_run_id,
            until=None if until is None else datetime.fromtimestamp(until, timezone.utc).isoformat())
    if not parked:
        raise ObservationError('park_refused')
    return text + ' Die Karte ist geparkt. Ruf keine weiteren Werkzeuge auf und beende deinen Zug.'
