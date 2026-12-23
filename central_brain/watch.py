"""Is anything stuck between the hand-off and Confluence? One status for the user, one message per disruption.

All bookkeeping about messages lives on the board, on the incident card itself. Every session and every brain
worker on this machine therefore sees the same state, also after a restart.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import time

from . import activity, auto_observe, delivery
from .observation_writer import ObservationError
from .onboarding import SetupError
from .profile_setup import memory_config

KEY_PREFIX = 'central-brain:incident:v1:'
OWNER_CHAT = 'central_brain_incident_chat'  # Below ``memory`` in the profile's config.yaml.
AUTHOR = 'central-brain'
TITLE = 'Central Brain: Beobachtungen werden nicht gespeichert'
REPORT_AFTER = 3  # Failed attempts, about 20 minutes after the first one.
OVERDUE = 6 * 3600  # A card nobody finished, although no publication failed.
GRACE = 300  # Another process may still be sending the message for a card this young.
REVIEW_INTERVAL = 600
IDLE_PROOF = 1800
CARD_BLOCKED, NOT_PROCESSED, CLOSED_EARLY = 'card_blocked', 'not_processed', 'closed_without_proof'
# Short, because the board notifier cuts a reason at 160 characters.
EXPLAIN = {
    'incomplete_search': 'Confluence liefert die Seitenliste unvollständig',
    'inventory_limit_reached': 'mehr als 500 verwaltete Seiten',
    'token_unavailable': 'die Anmeldung bei Confluence scheitert',
    'connection_needs_attention': 'die Anmeldung bei Confluence scheitert',
    'connection_binding_mismatch': 'Konto oder Site passt nicht zur Einrichtung',
    'brain_publication_paused': 'angehalten, im Profil brain Check und Apply nötig',
    'brain_binding_required': 'im Profil brain ist kein ATL_broker eingerichtet',
    'read_unavailable': 'Confluence antwortet nicht',
    'timeout': 'Confluence antwortet zu langsam',
    'publication_reconciliation_required': 'Confluence bestätigt das Schreiben nicht',
    'publication_readback_mismatch': 'Confluence bestätigt das Schreiben nicht',
    delivery.NOT_ATTEMPTED: 'der brain-Lauf sendet das Paket nicht ab',
    CARD_BLOCKED: 'der brain-Lauf ist blockiert oder abgebrochen',
    NOT_PROCESSED: 'die Übergabekarten werden nicht bearbeitet',
    CLOSED_EARLY: 'Übergabekarten wurden ohne Nachweis geschlossen',
}
_CARD = re.compile(r'\bt_[0-9a-f]+\b')
_logger = logging.getLogger(__name__)
_next_review = 0.0
_idle_since = {}


@dataclass(frozen=True)
class Package:
    """One hand-off card that still holds unconfirmed findings, with what the ledger knows about them."""
    card: str
    status: str
    created_at: float
    until: float | None
    waiting: int
    attempts: int
    failure: str | None
    failed_at: float | None

    def trouble(self, now):
        if self.status == 'done':
            return CLOSED_EARLY
        if self.attempts >= REPORT_AFTER:
            return self.failure
        if self.status in ('blocked', 'triage'):
            return CARD_BLOCKED if self.waiting else None  # Only declined findings left: the card itself asks a person.
        # A card in todo waits behind another card. Somebody decided that, so it is waiting and not stuck.
        if (self.status != 'todo' and (self.status != 'scheduled' or self.until is None)
                and now - self.created_at > OVERDUE):
            return NOT_PROCESSED
        return None


def _again(card):
    """The key of the one new card for an early closed one."""
    return auto_observe.KEY_PREFIX + auto_observe._hash(('again', card))


def _reissued(db, card):
    return db.execute('SELECT 1 FROM tasks WHERE idempotency_key=?', (_again(card),)).fetchone() is not None


def _packages(db, kanban_db, cards, since):
    """Every open card, and cards that were closed around the gate since the ledger began, for example from the command line."""
    found = []
    for card, closed in db.execute(
            "SELECT id, status IN ('done', 'archived') AS closed FROM tasks WHERE idempotency_key LIKE ? "
            "AND (status NOT IN ('done', 'archived') OR completed_at >= ?) ORDER BY closed, created_at, id",
            (auto_observe.KEY_PREFIX + '%', float('inf') if since is None else since)).fetchall():
        task, rows = kanban_db.get_task(db, card), cards.get(card, {})
        try:
            digests = set(delivery.package_digests(task))
        except ObservationError:
            digests = set() if closed else {card}  # Unreadable, so nothing on it can be confirmed.
        waiting = {digest for digest in digests if rows.get(digest, {}).get('state') not in delivery.SETTLED}
        if closed and (not waiting or _reissued(db, card)):
            continue
        open_rows = [rows[digest] for digest in waiting if digest in rows]
        failed = max((row for row in open_rows if row['failed_at']), key=lambda row: row['failed_at'], default=None)
        found.append(Package(
            card, 'done' if closed else task.status, task.created_at, task.scheduled_until,
            len(waiting),
            max((row['attempts'] for row in open_rows), default=0),
            failed and failed['failure'], failed and failed['failed_at']))
    return found


@dataclass(frozen=True)
class Incident:
    card: str
    status: str
    announced: bool
    created_at: float
    covers: frozenset


def _incidents(db, kanban_db):
    """Newest first, closed ones included: they prove what was already reported."""
    found = []
    for (card,) in db.execute('SELECT id FROM tasks WHERE idempotency_key LIKE ? ORDER BY created_at DESC, rowid DESC',
                              (KEY_PREFIX + '%',)).fetchall():
        task = kanban_db.get_task(db, card)
        texts = [task.body or '', *(row.body for row in kanban_db.list_comments(db, card) if row.author == AUTHOR)]
        found.append(Incident(card, task.status, task.block_kind is not None, task.created_at,
                              frozenset(_CARD.findall(' '.join(texts)))))
    return found


def _saved_since(saved, moment):
    return saved is not None and saved[0] >= moment + 1  # The board keeps whole seconds.


def explain(code):
    return EXPLAIN.get(code, 'Grund ' + code[:60])


def message(code, waiting):
    noun = 'Beobachtung wartet' if waiting == 1 else 'Beobachtungen warten'
    return f'Central Brain speichert nicht: {explain(code)}. {waiting} {noun}, nichts ist verloren.'


def _body(code, cards):
    return (f'Beobachtungen aus Hermes-Sitzungen kommen seit mehreren Versuchen nicht im Central Brain an.\n\n'
            f'Grund: {explain(code)} (`{code}`)\nBetroffene Übergabekarten: {", ".join(cards)}\n\n'
            'Die Pakete bleiben auf ihren Karten und werden mit wachsenden Abständen erneut gesendet. Für dieselbe Störung '
            'kommt keine weitere Meldung. Diese Karte schliesst sich von selbst, sobald alle betroffenen Pakete gespeichert sind.\n\n'
            'Prüfen: `hermes -p brain memory status` und das Log des Profils brain (Zeilen mit "Central Brain").\n'
            'Ein geparktes Paket sofort erneut senden: `hermes kanban unblock <Übergabekarte>`.')


def _stuck(packages, now):
    """Cards worth a message. An old card alone proves nothing: the machine may have slept until a minute ago.

    So an untouched card counts only after this process watched it stay untouched. The monotonic clock stands
    still during sleep, and a process that lives shorter leaves the message to a longer one.
    """
    troubles = {package.card: reason for package in packages if (reason := package.trouble(now))}
    idle = {card for card, reason in troubles.items() if reason == NOT_PROCESSED}
    for card in set(_idle_since) - idle:
        _idle_since.pop(card, None)
    seen = time.monotonic()
    return {card: reason for card, reason in troubles.items()
            if card not in idle or seen - _idle_since.setdefault(card, seen) >= IDLE_PROOF}


def _reissue(db, kanban_db, book, card):
    """Put the findings of an early closed card on a new one, once, together with what is known about them.

    The ledger commits while the board's transaction is still open. So nobody can see or start the new card before its
    state is stored. A crash in between leaves no new card, and the next review starts over.
    """
    with kanban_db.write_txn(db):
        task = kanban_db.get_task(db, card)
        if task.created_by != AUTHOR and not _reissued(db, card):  # A new card that is closed early too is reported.
            book.inherit(card, kanban_db.create_task(
                db, title=task.title, body=task.body, assignee=task.assignee, created_by=AUTHOR,
                workspace_kind='scratch', idempotency_key=_again(card)))


def _cover(db, kanban_db, incidents, fresh, saved):
    """Attach newly stuck cards to the running disruption, or open a new incident. Returns a new card's ID."""
    cards = sorted(fresh)
    if incidents and not _saved_since(saved, incidents[0].created_at):
        kanban_db.add_comment(db, incidents[0].card, AUTHOR, 'Auch betroffen: ' + ', '.join(cards))
        return None
    # A card is covered by one incident only, so its ID makes the key unique and a repeated attempt harmless.
    return kanban_db.create_task(db, title=TITLE, body=_body(fresh[cards[0]], cards), assignee='default', created_by=AUTHOR,
                                 workspace_kind='scratch', idempotency_key=KEY_PREFIX + cards[0], initial_status='blocked')


def _owner_chat():
    """The one chat the owner released for this message, or None. Subscriptions of other cards prove no permission."""
    try:
        chat = memory_config().get(OWNER_CHAT)
    except (SetupError, OSError):
        return None
    if not isinstance(chat, dict) or not {'platform', 'chat_id'} <= chat.keys() <= {'platform', 'chat_id', 'thread_id'}:
        return None
    chat = {name: str(value) if type(value) is int else value for name, value in chat.items()}
    return chat if all(isinstance(value, str) and value and value.isprintable() for value in chat.values()) else None


def _announce(db, kanban_db, card, code, waiting):
    """Turn the silent blocked card into the one message. Without a released chat it stays a blocked card on the board."""
    from hermes_cli import kanban_db_notify as notify

    chat = _owner_chat()
    if chat is None:
        return False
    notify.add_notify_sub(db, task_id=card, notifier_profile=auto_observe.KANBAN_PROFILE, **chat)
    return kanban_db.block_task(db, card, reason=message(code, waiting), kind='needs_input')


def _close(db, kanban_db, card):
    from hermes_cli import kanban_db_notify as notify

    for row in notify.list_notify_subs(db, card):  # The recovery itself is no second message.
        notify.remove_notify_sub(db, task_id=card, platform=row['platform'], chat_id=row['chat_id'],
                                 thread_id=row.get('thread_id'))
    kanban_db.complete_task(db, card, summary='Alle betroffenen Beobachtungen sind gespeichert.')


@auto_observe.best_effort('review_failed')
def review():
    """Report what is newly stuck, close what recovered, and give exhausted packages another attempt."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    if not kanban_db.kanban_db_path().exists():
        return
    book, now = delivery.ledger(), time.time()
    cards, saved, since = book.cards(), book.last_saved(), book.started_at()
    with closing(connect()) as db:
        packages = _packages(db, kanban_db, cards, since)
        if early := [package.card for package in packages if package.status == 'done']:
            for card in early:
                _reissue(db, kanban_db, book, card)
            packages = _packages(db, kanban_db, book.cards(), since)
        if not packages:
            _idle_since.clear()
            if all(incident.status != 'blocked' for incident in _incidents(db, kanban_db)):
                return
        with kanban_db.write_txn(db):
            incidents = _incidents(db, kanban_db)
            covered = frozenset().union(*(incident.covers for incident in incidents))
            stuck = _stuck(packages, now)
            fresh = {card: reason for card, reason in stuck.items() if card not in covered}
            opened = _cover(db, kanban_db, incidents, fresh, saved) if fresh else None
        waiting = sum(package.waiting for package in packages)
        if opened is not None and not _announce(db, kanban_db, opened, fresh[min(fresh)], waiting):
            _logger.warning('Central Brain watch: incident_without_owner_chat')
        still_open = {package.card for package in packages if package.waiting}
        for incident in incidents:
            if incident.status != 'blocked' or now - incident.created_at <= GRACE:
                continue
            affected = incident.covers & still_open
            if not affected:
                _close(db, kanban_db, incident.card)
            elif not incident.announced:  # Its creator died before the message was out, or no chat was released yet.
                _announce(db, kanban_db, incident.card, next((stuck[card] for card in sorted(affected) if card in stuck),
                                                             NOT_PROCESSED), waiting)
        for package in packages:
            # Twice at most. A worker that dies before it can park has used up the first one.
            if (package.status == 'scheduled' and package.until is None and package.failed_at is not None
                    and package.attempts - len(delivery.RETRY_DELAYS) in (1, 2) and _saved_since(saved, package.failed_at)):
                kanban_db.unblock_task(db, package.card)


def review_due():
    """At most one review per interval and process."""
    global _next_review
    now = time.monotonic()
    if now < _next_review:
        return False
    _next_review = now + REVIEW_INTERVAL
    return True


def _iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def status(home, target):
    """What the user may rely on: the last verified save, the last failure, and how many findings still wait."""
    try:
        return _status(home, target)
    except Exception:
        _logger.warning('Central Brain watch: status_unavailable')
        return {'state': 'unknown', 'waiting': None, 'last_success': None, 'last_failure': None}


def _status(home, target):
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    book, packages = delivery.ledger(), []
    cards = book.cards()
    if kanban_db.kanban_db_path().exists():
        with closing(connect()) as db:
            packages = _packages(db, kanban_db, cards, book.started_at())
    waiting = sum(package.waiting for package in packages) + auto_observe.Outbox(Path(home)).pending_findings()
    saved = book.last_saved()
    failure = max((row for rows in cards.values() for row in rows.values() if row['failed_at']),
                  key=lambda row: row['failed_at'], default=None)
    now = time.time()
    failing = any(package.attempts or package.trouble(now) for package in packages)
    # A save from before the last failure does not prove that saving works again.
    proven = saved is not None and (failure is None or saved[0] >= failure['failed_at'])
    return {'state': 'failing' if failing else 'waiting' if waiting else 'ok' if proven else 'unproven', 'waiting': waiting,
            'last_success': saved and {'time': _iso(saved[0]), 'page_id': saved[1],
                                       'url': activity.page_url(target.site, saved[1])},
            'last_failure': failure and {'time': _iso(failure['failed_at']), 'reason': failure['failure']}}
