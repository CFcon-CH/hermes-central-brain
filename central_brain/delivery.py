"""Delivery proof for brain packages: what became of every finding, and when it may be tried again.

``packages`` is the one answer to what waits: whatever an outbox has accepted, minus the outcomes in the ledger. What a card
says or in which state it is never counts, neither as a finding nor as an outcome. The ledger beside the brain profile's
journal holds package keys, opaque digests, fixed reason codes, wiki topics, page IDs and times, never finding text.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
from typing import NamedTuple

from . import auto_observe, old_handoffs
from .observation_runtime import Journal
from .observation_writer import ObservationError

BRAIN = 'brain'
# Wait after the nth attempt without an outcome. After the last one the finding is parked until a person sends it again.
# The shortest is longer than one publication may run, so a due finding has no attempt of its own under way.
RETRY_DELAYS = (5 * 60, 15 * 60, 3600, 4 * 3600, 12 * 3600, 24 * 3600, 24 * 3600)
NOT_ATTEMPTED = 'not_attempted'
CLOSING_TOOLS = ('kanban_complete', 'kanban_request_review', 'kanban_block', 'kanban_schedule')
FINISHING_TOOLS = CLOSING_TOOLS[:2]
EXPLAIN = {  # For the model, where a reason code alone would only make it try again.
    'old_handoff': 'Alte Übergabe, läuft über das Nachholen. Hier wird sie nicht gesendet und nicht abgeschlossen. '
                   'Schliesse sie mit kanban_block (kind needs_input) und diesem Grund.',
    'card_changed': 'Der Text dieser Karte wurde nach der Übergabe geändert, deshalb wird nichts davon gesendet. '
                    'Schliesse sie ab wie sonst, das Modul hält sie dann an.'}
_UNTRIED = {'number': 0, 'due': 0, 'sent': 0, 'failure': None, 'failed_at': None, 'result': None, 'page_id': None}
_asked = set()  # Runs of this process that were asked for their missing findings.
_logger = logging.getLogger(__name__)


def finding_digest(destination, text):
    """The same finding for the same space is one publication, in whichever package it arrives."""
    return auto_observe._hash((destination, 'finding', text))


class Package(NamedTuple):
    key: str
    since: float
    body: str  # As accepted. The card is only a copy of it.
    board: str | None  # Where it was handed over to, None before that.
    home: Path  # The profile whose outbox has it.
    digests: list  # One per finding, in the order of the card.
    waiting: dict  # The state of every finding without an outcome, by digest.


def _digests(key, body):
    try:
        destination, findings = auto_observe.read_body(body)
    except ObservationError:
        return [key]  # This version does not take the text any more, so nothing of it can be sent. It waits as a whole.
    return [finding_digest(destination, text) for _, text in findings]


def _homes():
    """Every profile's folder on this machine. Each may have an outbox."""
    from hermes_cli.profiles import get_profile_dir

    root = get_profile_dir('default')
    return root, *old_handoffs.entries(root / 'profiles')


def packages():
    """Every package an outbox on this machine still has, by key. Nothing else belongs to this module.

    The outbox has a package from the first moment until all its findings have an outcome, whatever becomes of its card.
    """
    rows = [(key, since, body, board, home, _digests(key, body)) for home in _homes()
            for key, since, body, board, _ in auto_observe.Outbox(home).unsaved()]
    waiting = ledger().waiting({key: digests for key, *_, digests in rows})
    return {row[0]: Package(*row, waiting[row[0]]) for row in rows}


def traces():
    """The keys that are known without a text: settled ones, what an older version has handed over, and what lost its outbox."""
    return {key for home in _homes() for key in auto_observe.Outbox(home).forgotten()} | ledger().known()


def accepted(task):
    """The package a worker may work on: its card must still say what was accepted, or the model judged something else."""
    if not is_handoff(task):
        raise ObservationError('brain_card_required')
    package = packages().get(task.idempotency_key)
    if package is None:
        raise ObservationError('already_settled' if task.idempotency_key in ledger().settled() else 'old_handoff')
    if task.body != package.body:
        raise ObservationError('card_changed')
    auto_observe.package(task)
    return package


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
            # ``size``: how many findings the package has. Its text is gone once all of them have an outcome.
            db.execute('CREATE TABLE IF NOT EXISTS outcomes (key TEXT NOT NULL, digest TEXT NOT NULL, size INTEGER NOT NULL, '
                       'result TEXT NOT NULL, page_id TEXT, reason TEXT, at REAL NOT NULL, PRIMARY KEY (key, digest), '
                       "CHECK ((result = 'declined') = (page_id IS NULL)))")
            # A row exists from the moment a write may have been sent. An empty topic means an observation page.
            db.execute('CREATE TABLE IF NOT EXISTS choices (digest TEXT PRIMARY KEY NOT NULL, topic TEXT)')
            yield db

    def _rows(self, sql, *params):
        """Without a write lock, so a ledger that takes no more notes still shows what waits."""
        if not old_handoffs.there(self.path):
            return []
        with self.transaction() as db:
            db.row_factory = sqlite3.Row
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='attempts'").fetchone() is None:
                return []
            return [dict(row) for row in db.execute(sql, params)]

    def waiting(self, digests):
        """``{key: {digest: state}}`` of ``{key: digests}``, without the findings that have an outcome."""
        states = {key: {digest: dict(_UNTRIED) for digest in names} for key, names in digests.items()}
        for row in self._rows('SELECT * FROM attempts'):
            if row['digest'] in states.get(row['key'], ()):
                states[row['key']][row['digest']].update(row)
        for row in self._rows('SELECT key, digest FROM outcomes'):
            states.get(row['key'], {}).pop(row['digest'], None)
        return states

    def outcome(self, key, digest):
        return next(iter(self._rows('SELECT * FROM outcomes WHERE key=? AND digest=?', key, digest)), None)

    def known(self):
        """The keys of all packages that were ever tried or have an outcome."""
        return {row['key'] for row in self._rows('SELECT key FROM attempts UNION SELECT key FROM outcomes')}

    def settled(self):
        """The keys of all packages with an outcome for each finding. The outbox may have forgotten these."""
        return {row['key'] for row in self._rows('SELECT key FROM outcomes GROUP BY key HAVING count(*) >= max(size)')}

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

    @staticmethod
    def _end(db, key, digest, size, result, page_id=None, reason=None):
        """The only place that ends a finding. An outcome that is there stays as it is."""
        db.execute('INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING',
                   (key, digest, size, result, page_id, reason, time.time()))

    def confirm(self, key, digest, size, page_id, *, seen):
        """A page counts whenever it is confirmed, however late.

        ``seen``: the page already had the finding. That is a save only if this machine had sent it and never heard back.
        """
        with self._open() as db:
            saved = not seen or (db.execute('SELECT 1 FROM choices WHERE digest=?', (digest,)).fetchone() and not db.execute(
                "SELECT 1 FROM outcomes WHERE digest=? AND result='written'", (digest,)).fetchone())
            self._end(db, key, digest, size, 'written' if saved else 'already_published', page_id)

    def decline(self, key, digest, size, reason):
        """False once a write may have been sent: that must not end as a refusal."""
        with self._open() as db:
            if not db.execute('SELECT 1 FROM attempts WHERE key=? AND digest=? AND sent UNION ALL SELECT 1 FROM choices WHERE digest=?',
                              (key, digest, digest)).fetchone():
                self._end(db, key, digest, size, 'declined', reason=reason)
        return (self.outcome(key, digest) or {}).get('result') == 'declined'

    def withdraw(self, key, digests):
        """The owner does not want this package any more. False if a finding still waits, because this package may have sent it."""
        with self._open() as db:
            for digest in digests:
                db.execute("INSERT INTO outcomes SELECT ?, ?, ?, 'declined', NULL, 'opted_out', ? WHERE NOT EXISTS "
                           '(SELECT 1 FROM attempts WHERE key=? AND digest=? AND sent) ON CONFLICT DO NOTHING',
                           (key, digest, len(digests), time.time(), key, digest))
        return not self.waiting({key: digests})[key]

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

    def declined(self, since, key=None):
        return self._rows("SELECT * FROM outcomes WHERE result='declined' AND at >= ? AND key=ifnull(?, key) ORDER BY at DESC", since, key)


def ledger():
    """The brain profile's ledger. Every profile on this machine hands over to it and reads it."""
    from hermes_cli.profiles import current_profile_name, get_profile_dir
    from hermes_constants import get_hermes_home

    return Ledger(get_hermes_home() if current_profile_name() == BRAIN else get_profile_dir(BRAIN))


def old_list():
    return ledger().path.with_name(old_handoffs.NAME)


@auto_observe.best_effort('forget_failed')
def forget_saved():
    """The outboxes let go of the text of every package that is completely settled."""
    for package in packages().values():
        if not package.waiting:
            auto_observe.Outbox(package.home).forget(package.key)


def withdraw(outbox, before=float('inf')):
    """Auto-Observe was switched off. That is the result of every package without a card, and its text goes at once."""
    book = ledger()
    for key, since, body, board, _ in outbox.unsaved():
        # Without a brain profile there is no place for a result. Nothing can be saved on such a machine either.
        if board is None and since < before and (not old_handoffs.there(book.path.parent) or book.withdraw(key, set(_digests(key, body)))):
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

    worker = handoff = card == own and worker_context()
    try:
        task = _load(card, args.get('board'))
        handoff = is_handoff(task)
        message = _refusal(task, tool_name, worker) if handoff else None
    except Exception:
        # Never let an unreadable board stop unrelated board work in another profile.
        _logger.warning('Central Brain delivery: gate_unavailable')
        if not handoff or tool_name not in FINISHING_TOOLS:
            return None
        message = ('Der Zustellnachweis dieser Karte ist gerade nicht lesbar oder die Karte liess sich nicht parken. Schliesse sie nicht '
                   'mit kanban_complete ab, sondern melde das mit kanban_block.')
    return None if message is None else {'action': 'block', 'message': message}


def _named(digests, chosen):
    return ', '.join(f'index {digests.index(digest)}' for digest in dict.fromkeys(digests) if digest in chosen)


def _refusal(task, tool_name, worker):
    key, book, finishing = task.idempotency_key, ledger(), tool_name in FINISHING_TOOLS
    package = packages().get(key)
    if package is None and key not in book.settled():
        return EXPLAIN['old_handoff'] if finishing else None  # Whatever the list says: only a person closes it, on the board.
    if package is None or not package.waiting:
        declined = book.declined(0, key)
        if not declined or not worker or not finishing:
            return None
        names = _named(package.digests, {row['digest'] for row in declined}) if package else f'{len(declined)} Befund(e)'
        return (f'Abgelehnt und damit nicht gespeichert: {names}. So eine Karte gilt nicht als erledigt. '
                'Schliesse sie mit kanban_block (kind needs_input) und nenne je Ablehnung den Grund, damit ein Mensch entscheidet.')
    if not worker:
        # A block or a park keeps the card open, so only finishing it from outside is refused.
        return (f'{len(package.waiting)} von {len(set(package.digests))} Befunden dieser Central-Brain-Karte haben kein bestätigtes Ergebnis. '
                'Die Karte bleibt offen und wird automatisch erneut gesendet.') if finishing else None
    if task.body != package.body:
        return _park(task, package, 'card_changed')  # No date: only a person can put the text back, by sending it again.
    now, run = time.time(), (task.id, os.environ.get('HERMES_KANBAN_RUN_ID'))
    silent = [digest for digest, state in package.waiting.items() if state['due'] is not None and state['due'] <= now]
    if silent and run not in _asked:
        _asked.add(run)
        begun = any(package.waiting[digest]['sent'] for digest in silent)
        return (f'Noch kein Ergebnis für {_named(package.digests, silent)}. Rufe dafür jetzt central_brain_publish auf. Ziel, vorhandene Seiten und '
                'Dubletten prüft das Modul selbst, eigene Lesewerkzeuge brauchst du nicht. Unbelegtes speichert es als Annahme. '
                + ('Ein früherer Versuch ist noch ungeklärt. ' if begun
                   else 'Nur was nicht dauerhaft gilt oder nicht in den Space gehört, lehnst du dort mit decline ab. ')
                + 'Danach schliesst du die Karte.')
    for digest in silent:  # Asked and still nothing sent. That counts too, or the retries would never end.
        book.fail(key, digest, book.begin(key, digest, sent=False), NOT_ATTEMPTED)
    return _park(task, package._replace(waiting=book.waiting({key: package.digests})[key]))


def _park(task, package, reason=None):
    """Give the claim back and let the board's own timer start the next attempt, once everything on the card is due."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    waiting = package.waiting.values()
    until = None if reason else max((int(state['due']) + 1 for state in waiting if state['due'] is not None), default=None)
    reason = reason or max(waiting, key=lambda state: state['failed_at'] or 0)['failure'] or 'publication_in_progress'
    when = ('Kein weiterer automatischer Termin' if until is None
            else 'Nächster Versuch ' + datetime.fromtimestamp(until).strftime('%d.%m., %H:%M Uhr'))
    text = (f'Central Brain: {len(waiting)} von {len(set(package.digests))} Befunden noch nicht gespeichert (Grund: {reason}, '
            f'Versuch {max(state["number"] for state in waiting)}). {when}. Das Paket bleibt in der Outbox erhalten.')
    with closing(connect()) as db:
        parked = kanban_db.schedule_task(
            db, task.id, reason=text, expected_run_id=task.current_run_id,
            until=None if until is None else datetime.fromtimestamp(until, timezone.utc).isoformat())
    if not parked:
        raise ObservationError('park_refused')
    return text + ' Die Karte ist geparkt. Ruf keine weiteren Werkzeuge auf und beende deinen Zug.'
