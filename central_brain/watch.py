"""What still waits for Confluence, what of it is overdue, and how a person sends it again.

Nothing here is remembered. The status, ``check`` and ``resend`` compute the same answer from the same question each time
(``_waiting``): the packages in the outboxes and on the boards, minus every finding with an outcome in the ledger. So no
card, message or mark can be left behind that says something else.
"""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time

from . import activity, auto_observe, delivery
from .observation_writer import ObservationError
from .onboarding import SetupError
from .profile_setup import configured, memory_config

OVERDUE_HOURS = 'central_brain_overdue_hours'  # Below ``memory`` in the profile's config.yaml.
LONGEST_WAIT = 6 * 3600  # Unless the owner sets another number of hours.
DECLINED_SHOWN = 30 * 24 * 3600
CLOSED = ('done', 'archived')
CARD_CLOSED, CARD_GONE, NO_CARD, NOT_PROCESSED = 'card_closed', 'card_gone', 'no_card', 'not_processed'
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
    CARD_CLOSED: 'Karte geschlossen, aber kein gespeichertes Ergebnis',
    CARD_GONE: 'Karte gelöscht',
    NO_CARD: 'noch keine Karte, Einrichtung des Profils prüfen',
    NOT_PROCESSED: 'die Karte wird nicht bearbeitet',
}
_logger = logging.getLogger(__name__)


@dataclass
class _Package:
    key: str
    since: float
    body: str
    board: str | None  # Where it was handed over to, None before that.
    home: Path | None = None  # The profile whose outbox still has the text.
    card: str | None = None
    status: str | None = None
    until: int | None = None

    @property
    def name(self):
        return self.card or 'Paket ' + self.key[-8:]


def _cards(board):
    from hermes_cli.kanban_db_connect import connect

    if not Path(board).exists():  # Opening it would bring a removed board back.
        return []
    with closing(connect(Path(board))) as db:
        return db.execute('SELECT idempotency_key, created_at, body, id, status, scheduled_until FROM tasks WHERE idempotency_key LIKE ? '
                          'ORDER BY created_at, id', (auto_observe.KEY_PREFIX + '%',)).fetchall()


def _packages():
    """Every package that is still in an outbox or on a board, in whichever state its card is.

    The outbox has it from the first moment on, and keeps it if its card is closed, changed or deleted. The board has those
    of an older version, whose outbox forgot them with the hand-over.
    """
    from hermes_cli.profiles import get_profile_dir

    root, found = get_profile_dir('default'), {}
    for home in (root, *sorted((root / 'profiles').glob('*'))):
        for key, since, body, board, _ in auto_observe.Outbox(home).unsaved():
            found[key] = _Package(key, since, body, board, home)
    for board in {str(auto_observe.board_path()), *filter(None, [package.board for package in found.values()])}:
        for key, since, body, card, status, until in _cards(board):
            package = found.setdefault(key, _Package(key, since, body, board))
            if package.card is None:
                package.board, package.card, package.status, package.until = board, card, status, until
    return found


def _waiting():
    """The one question: which findings have no outcome? Returns ``[(package, states of its waiting findings)]``."""
    book, packages, digests, states = delivery.ledger(), _packages(), {}, defaultdict(list)
    for key, package in packages.items():
        try:
            digests[key] = delivery.body_digests(package.body)
        except ObservationError:
            if package.status not in CLOSED and not book.settled(key):
                digests[key] = [key]  # Somebody changed the only copy. It cannot be confirmed, so it waits as a whole.
    for (key, _), state in book.waiting(digests).items():
        states[key].append(state)
    return [(packages[key], states[key]) for key in sorted(states, key=lambda key: packages[key].since)]


def longest_wait():
    """How long a finding may wait before it is overdue, whatever the cause."""
    try:
        hours = memory_config().get(OVERDUE_HOURS)
    except (SetupError, OSError):
        hours = None
    return hours * 3600 if type(hours) in (int, float) and hours > 0 else LONGEST_WAIT


def _overdue(waiting):
    """What nobody should wait for any longer, and why."""
    limit, rows = longest_wait(), []
    for package, states in waiting:
        failure = max(states, key=lambda state: state['failed_at'] or 0)['failure']
        parked = (package.status in ('blocked', 'triage') or (package.status == 'scheduled' and package.until is None)
                  or any(state['due'] is None for state in states))  # Nothing will start it again.
        if package.status in CLOSED:
            reason = CARD_CLOSED
        elif package.board and package.card is None:
            reason = CARD_GONE
        elif parked or time.time() - package.since > limit:
            reason = failure or (NOT_PROCESSED if package.card else NO_CARD)
        else:
            continue
        rows.append({'card': package.name, 'findings': len(states), 'reason': reason, 'since': _iso(package.since)})
    return rows


def check():
    """The reminder for the owner's chat, empty if nothing is overdue. It comes back with every run until that is so."""
    rows = _overdue(_waiting())
    if not rows:
        return ''
    cards = defaultdict(list)
    for row in rows:
        cards[EXPLAIN.get(row['reason'], 'Grund ' + row['reason'][:60])].append(row['card'])
    lines = [f'- {reason}: {", ".join(names[:10])}' + (f' und {len(names) - 10} weitere' if names[10:] else '')
             for reason, names in cards.items()]
    return '\n'.join([f'Central Brain: {sum(row["findings"] for row in rows)} Beobachtungen sind überfällig und noch nicht gespeichert.',
                      *lines, 'Zuerst die Ursache beheben, dann alles erneut senden: hermes central-brain resend'])


def _may_hand_over(package):
    """Without a card so far, a package still needs the opt-in of its own profile, as in a session."""
    from hermes_constants import get_hermes_home

    try:
        return package.home.resolve() == get_hermes_home().resolve() and configured()[0].features.auto_observe is True
    except (SetupError, OSError):
        return False


def _send(package):
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    board, card = Path(package.board or auto_observe.board_path()), package.card
    if card is None:
        board = board if board.exists() else auto_observe.board_path()
        card = auto_observe.create_card(package.key, package.body, board=board)
        auto_observe.Outbox(package.home).handed_over(package.key, board)
    with closing(connect(board)) as db:
        with kanban_db.write_txn(db):
            if package.home:  # Somebody may have changed the card. The outbox has the original.
                db.execute('UPDATE tasks SET body=? WHERE id=? AND body IS NOT ?', (package.body, card, package.body))
            # Only Hermes' dashboard can reopen a closed card. The event tells the board why it is back.
            if db.execute("UPDATE tasks SET status='ready', completed_at=NULL WHERE id=? AND status IN ('done', 'archived', 'triage')",
                          (card,)).rowcount:
                db.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'status', ?, ?)",
                           (card, json.dumps({'status': 'ready'}), int(time.time())))
        kanban_db.unblock_task(db, card)
    return card


def resend():
    """By hand only: everything that waits gets all its attempts back and starts now. Returns ``(cards, packages left alone)``."""
    book, sent, left = delivery.ledger(), [], []
    for package, _ in _waiting():
        if package.board or _may_hand_over(package):
            book.release(package.key)
            sent.append(_send(package))
        else:
            left.append(package.name)
    return sent, left


def _iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def status(target):
    """What the user may rely on: the last verified save, the last failure, what waits, what is overdue, what was declined."""
    try:
        return _status(target)
    except Exception:
        _logger.warning('Central Brain watch: status_unavailable')
        return {'state': 'unknown', 'waiting': None, 'last_success': None, 'last_failure': None, 'overdue': [], 'declined': []}


def _status(target):
    waiting, book = _waiting(), delivery.ledger()
    (saved, failure), overdue = book.latest(), _overdue(waiting)
    states = [state for _, findings in waiting for state in findings]
    # A save from before the last failure does not prove that saving works again.
    proven = saved is not None and (failure is None or saved['at'] >= failure['failed_at'])
    failing = overdue or any(state['failed_at'] for state in states)
    declined = book.declined(time.time() - DECLINED_SHOWN)
    cards = {key: package.name for key, package in _packages().items()} if declined else {}
    return {'state': 'failing' if failing else 'waiting' if waiting else 'ok' if proven else 'unproven', 'waiting': len(states),
            'last_success': saved and {'time': _iso(saved['at']), 'page_id': saved['page_id'],
                                       'url': activity.page_url(target.site, saved['page_id'])},
            'last_failure': failure and {'time': _iso(failure['failed_at']), 'reason': failure['failure']},
            'overdue': overdue,
            'declined': [{'card': cards.get(row['key'], 'Paket ' + row['key'][-8:]), 'reason': 'declined_' + row['reason'],
                          'time': _iso(row['at'])} for row in declined]}
