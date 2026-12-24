"""What still waits for Confluence, what of it is overdue, and how a person sends it again.

Nothing here is remembered. The status, ``check`` and ``resend`` ask ``delivery.packages`` anew each time, like the gate and
the publication do. The boards only add where a card is and why it does not go on. So no card, message or mark can be left
behind that says something else.
"""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import logging
from pathlib import Path
import time
from typing import NamedTuple

from . import activity, auto_observe, delivery, old_handoffs
from .onboarding import SetupError
from .profile_setup import configured, memory_config

OVERDUE_HOURS = 'central_brain_overdue_hours'  # Below ``memory`` in the profile's config.yaml.
LONGEST_WAIT = 6 * 3600  # Unless the owner sets another number of hours.
DECLINED_SHOWN = 30 * 24 * 3600
CLOSED = ('done', 'archived')
CARD_CLOSED, CARD_GONE, CARD_CHANGED = 'card_closed', 'card_gone', 'card_changed'
NO_CARD, NOT_PROCESSED = 'no_card', 'not_processed'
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
    CARD_CHANGED: 'Text der Karte geändert',
    NO_CARD: 'noch keine Karte, Einrichtung des Profils prüfen',
    NOT_PROCESSED: 'die Karte wird nicht bearbeitet',
}
_logger = logging.getLogger(__name__)


class _Card(NamedTuple):
    board: str
    key: str
    body: str
    id: str
    status: str
    until: int | None


def _look():
    """All packages, and the hand-off card of each key on the boards in use."""
    from hermes_cli.kanban_db_connect import connect

    packages, cards = delivery.packages(), {}
    for board in {str(auto_observe.board_path()), *filter(None, [package.board for package in packages.values()])}:
        if not Path(board).exists():  # Opening it would bring a removed board back.
            continue
        with closing(connect(Path(board))) as db:
            for row in db.execute('SELECT idempotency_key, body, id, status, scheduled_until FROM tasks WHERE idempotency_key LIKE ? '
                                  'ORDER BY created_at, id', (auto_observe.KEY_PREFIX + '%',)):
                cards.setdefault(row[0], _Card(board, *row))
    return packages, cards


def _waiting(packages):
    return sorted((package for package in packages.values() if package.waiting), key=lambda package: package.since)


def _name(key, cards):
    return cards[key].id if key in cards else 'Paket ' + key[-8:]


def longest_wait():
    """How long a finding may wait before it is overdue, whatever the cause."""
    try:
        hours = memory_config().get(OVERDUE_HOURS)
    except (SetupError, OSError):
        hours = None
    return hours * 3600 if type(hours) in (int, float) and hours > 0 else LONGEST_WAIT


def _overdue(packages, cards):
    """What nobody should wait for any longer, and why."""
    limit, rows = longest_wait(), []
    for package in _waiting(packages):
        card, states = cards.get(package.key), package.waiting.values()
        parked = any(state['due'] is None for state in states) or card is not None and (  # Nothing will start it again.
            card.status in ('blocked', 'triage') or (card.status == 'scheduled' and card.until is None))
        if card is None and package.board:
            reason = CARD_GONE
        elif card is not None and card.status in CLOSED:
            reason = CARD_CLOSED
        elif card is not None and card.body != package.body:
            reason = CARD_CHANGED
        elif parked or time.time() - package.since > limit:
            reason = max(states, key=lambda state: state['failed_at'] or 0)['failure'] or (NOT_PROCESSED if card else NO_CARD)
        else:
            continue
        rows.append({'card': _name(package.key, cards), 'findings': len(states), 'reason': reason, 'since': _iso(package.since)})
    return rows


def _old(cards):
    """One line about the hand-offs of an older version, None once all of them have a result. It also speaks up if their list cannot."""
    try:
        listed = old_handoffs.load(delivery.old_list())
    except FileNotFoundError:
        return 'Liste fehlt'
    except (OSError, ValueError):
        return 'Liste beschädigt oder nicht lesbar'
    # Asked after the boards were read: a card that is newer than this look belongs to a package that is there by now.
    unlisted = len(cards.keys() - {card['key'] for card in listed} - delivery.packages().keys() - delivery.ledger().settled())
    count = sum(map(old_handoffs.without_result, listed))
    return ', '.join([f'{count} ohne Ergebnis'] * (count > 0) + [f'{unlisted} Karte(n) fehlen in der Liste'] * (unlisted > 0)) or None


def check():
    """The reminder for the owner's chat, empty if nothing is overdue. It comes back with every run until that is so."""
    packages, cards = _look()
    rows, old, lines = _overdue(packages, cards), _old(cards), []
    if rows:
        reasons, count = defaultdict(list), sum(row['findings'] for row in rows)
        for row in rows:
            reasons[EXPLAIN.get(row['reason'], 'Grund ' + row['reason'][:60])].append(row['card'])
        lines = [f'Central Brain: {count} Beobachtung{" ist" if count == 1 else "en sind"} überfällig und noch nicht gespeichert.',
                 *[f'- {reason}: {", ".join(names[:10])}' + (f' und {len(names) - 10} weitere' if names[10:] else '')
                   for reason, names in reasons.items()],
                 'Zuerst die Ursache beheben, dann alles erneut senden: hermes central-brain resend']
    return '\n'.join(lines + (['Altbestand: ' + old] if old else []))


def _may_hand_over(package):
    """Without a card so far, a package still needs the opt-in of its own profile, as in a session."""
    from hermes_constants import get_hermes_home

    try:
        return package.home.resolve() == get_hermes_home().resolve() and configured()[0].features.auto_observe is True
    except (SetupError, OSError):
        return False


def _send(package, card):
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    board = Path(card.board if card else package.board or auto_observe.board_path())
    if card is None:
        board = board if board.exists() else auto_observe.board_path()
        name = auto_observe.create_card(package.key, package.body, board=board)
        auto_observe.Outbox(package.home).handed_over(package.key, board)
    else:
        name = card.id
    with closing(connect(board)) as db:
        with kanban_db.write_txn(db):  # Somebody may have changed the card. The outbox has the original.
            db.execute('UPDATE tasks SET body=? WHERE id=? AND body IS NOT ?', (package.body, name, package.body))
            db.execute("UPDATE tasks SET status='scheduled', completed_at=NULL WHERE id=? AND status IN ('done', 'archived', 'triage')", (name,))
        kanban_db.unblock_task(db, name)  # Hermes decides: behind an unfinished parent the card still has to wait.
    return name


def resend():
    """By hand only: everything that waits gets all its attempts back and starts now. Returns ``(cards, packages left alone)``."""
    (packages, cards), book, sent, left = _look(), delivery.ledger(), [], []
    for package in _waiting(packages):
        if package.key in cards or package.board or _may_hand_over(package):
            book.release(package.key)
            sent.append(_send(package, cards.get(package.key)))
        else:
            left.append(_name(package.key, cards))
    return sent, left


def _iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def status(target):
    """What the user may rely on: the last verified save, the last failure, what waits, what is overdue, what was declined."""
    try:
        return _status(target)
    except Exception:
        _logger.warning('Central Brain watch: status_unavailable')
        return {'state': 'unknown', 'waiting': None, 'last_success': None, 'last_failure': None, 'overdue': [], 'declined': [], 'old': None}


def _status(target):
    (packages, cards), book = _look(), delivery.ledger()
    (saved, failure), overdue = book.latest(), _overdue(packages, cards)
    states = [state for package in packages.values() for state in package.waiting.values()]
    # A save from before the last failure does not prove that saving works again.
    proven = saved is not None and (failure is None or saved['at'] >= failure['failed_at'])
    failing = overdue or any(state['failed_at'] for state in states)
    return {'state': 'failing' if failing else 'waiting' if states else 'ok' if proven else 'unproven', 'waiting': len(states),
            'last_success': saved and {'time': _iso(saved['at']), 'page_id': saved['page_id'],
                                       'url': activity.page_url(target.site, saved['page_id'])},
            'last_failure': failure and {'time': _iso(failure['failed_at']), 'reason': failure['failure']},
            'overdue': overdue,
            'declined': [{'card': _name(row['key'], cards), 'reason': 'declined_' + row['reason'], 'time': _iso(row['at'])}
                         for row in book.declined(time.time() - DECLINED_SHOWN)],
            'old': _old(cards)}
