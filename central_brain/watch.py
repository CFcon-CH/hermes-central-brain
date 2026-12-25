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
from .profile_setup import memory_config, observing

OVERDUE_HOURS = 'central_brain_overdue_hours'  # Below ``memory`` in the profile's config.yaml.
LONGEST_WAIT = 6 * 3600  # Unless the owner sets another number of hours.
DECLINED_SHOWN = 30 * 24 * 3600
CLOSED = ('done', 'archived')
CARD_CLOSED, CARD_GONE, CARD_CHANGED = 'card_closed', 'card_gone', 'card_changed'
NO_CARD, NOT_PROCESSED, BOARD_UNREAD, BRAIN_GONE = 'no_card', 'not_processed', 'board_unread', 'brain_gone'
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
    BOARD_UNREAD: 'das Board fehlt oder ist nicht lesbar',
    BRAIN_GONE: 'das Profil brain fehlt, ob etwas davon gespeichert ist, lässt sich gerade nicht sagen',
}
_logger = logging.getLogger(__name__)


class _View(NamedTuple):
    packages: dict
    cards: dict  # The hand-off card of each key, on a board in use.
    keys: set  # Every hand-off there is a trace of: a key in any outbox or in the ledger, or a card on any board.
    unread: dict  # The boards that are gone or cannot be read, with their names.
    brain: bool  # Whether the profile that keeps the results is there. Without it nobody can tell what is saved.
    held: set  # The packages that never got a card and get none now, because their profile has Auto-Observe switched off.


def _look():
    from hermes_cli.kanban_db import kanban_home

    packages, cards, keys, home = delivery.packages(), {}, delivery.traces(), kanban_home().resolve()
    used, archived = old_handoffs.boards(home)
    own = [Path(package.board) for package in packages.values() if package.board and package.waiting]
    found, unread = old_handoffs.look(dict.fromkeys([*used, *own, *archived]))
    for card in found:
        if Path(card.board) not in archived:  # Nothing starts a card there, so for its package it is gone.
            cards.setdefault(card.key, card)
    off = {home for home in {package.home for package in packages.values()} if observing(home) is False}
    held = {key for key, package in packages.items() if package.home in off and not package.board and key not in cards}
    return _View(packages, cards, keys | {card.key for card in found}, {str(board): old_handoffs.name(board, home) for board in unread},
                 old_handoffs.there(delivery.old_list().parent), held)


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


def _overdue(view):
    """What nobody should wait for any longer, and why."""
    limit, rows = longest_wait(), []
    for package in _waiting(view.packages):
        card, states = view.cards.get(package.key), package.waiting.values()
        parked = any(state['due'] is None for state in states) or card is not None and (  # Nothing will start it again.
            card.status in ('blocked', 'triage') or (card.status == 'scheduled' and card.until is None))
        if not view.brain:
            reason = BRAIN_GONE
        elif package.key in view.held:
            continue  # On purpose, however long. It has a line of its own.
        elif card is None and package.board:
            reason = BOARD_UNREAD if package.board in view.unread else CARD_GONE
        elif card is not None and card.status in CLOSED:
            reason = CARD_CLOSED
        elif card is not None and card.body != package.body:
            reason = CARD_CHANGED
        elif parked or time.time() - package.since > limit:
            reason = max(states, key=lambda state: state['failed_at'] or 0)['failure'] or (NOT_PROCESSED if card else NO_CARD)
        else:
            continue
        rows.append({'card': _name(package.key, view.cards), 'findings': len(states), 'reason': reason, 'since': _iso(package.since)})
    return rows


def _held(view):
    """One line about what is on hold, None if nothing is."""
    held = [package for package in _waiting(view.packages) if package.key in view.held and view.brain]
    if not held:
        return None
    count = sum(len(package.waiting) for package in held)
    profiles = {package.home.name if package.home.parent.name == 'profiles' else 'default' for package in held}
    since = datetime.fromtimestamp(held[0].since).strftime('%d.%m.%Y')
    return (f'{count} angehalten, Auto-Observe ist aus (Profil {", ".join(sorted(profiles))}, seit {since}). '
            'Beim Wiedereinschalten werden sie gesendet.')


def _old(view):
    """One line about the hand-offs of an older version, None once all of them have a result.

    It also speaks up if the list, a board or the brain profile cannot, because then nobody can tell whether there are more.
    """
    try:
        listed = old_handoffs.load(delivery.old_list())
    except FileNotFoundError:
        lines = ['Liste fehlt' if view.brain else 'Profil brain fehlt']
    except (OSError, ValueError):
        lines = ['Liste beschädigt oder nicht lesbar']
    else:
        # The balance: a hand-off is one of ours, which waits or is settled, or it is in the list. Any other one is missing.
        # Asked after the look: whatever is newer than it belongs to a package that is there by now.
        ours = delivery.packages().keys() | delivery.ledger().settled()
        unlisted = len(view.keys - {card['key'] for card in listed} - ours)
        count = sum(old_handoffs.without_result(card) for card in listed if card['key'] not in ours)
        lines = [f'{count} ohne Ergebnis'] * (count > 0) + [f'{unlisted} Karte(n) fehlen in der Liste'] * (unlisted > 0)
    names = ', '.join(dict.fromkeys(view.unread.values()))
    return '; '.join([', '.join(lines)] * bool(lines) + [f'Board fehlt oder ist nicht lesbar: {names}'] * bool(names)) or None


def check():
    """The reminder for the owner's chat, empty if nothing is overdue or on hold. It comes back with every run until that is so."""
    view = _look()
    rows, held, old, lines = _overdue(view), _held(view), _old(view), []
    if rows:
        reasons, count = defaultdict(list), sum(row['findings'] for row in rows)
        for row in rows:
            reasons[EXPLAIN.get(row['reason'], 'Grund ' + row['reason'][:60])].append(row['card'])
        lines = [f'Central Brain: {count} Beobachtung{" ist" if count == 1 else "en sind"} überfällig und noch nicht gespeichert.',
                 *[f'- {reason}: {", ".join(names[:10])}' + (f' und {len(names) - 10} weitere' if names[10:] else '')
                   for reason, names in reasons.items()],
                 'Zuerst die Ursache beheben, dann alles erneut senden: hermes central-brain resend']
    return '\n'.join(lines + (['Central Brain: ' + held] if held else []) + (['Altbestand: ' + old] if old else []))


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
    view, book, sent, left = _look(), delivery.ledger(), [], []
    for package in _waiting(view.packages):
        # A board that is there but cannot be read may still have the card. Without the brain profile nobody could work on one.
        blocked = not view.brain or package.board in view.unread and old_handoffs.there(Path(package.board))
        # A new card needs Auto-Observe to be on in the profile of the package, as in a session.
        if not blocked and (package.key in view.cards or observing(package.home)):
            book.release(package.key)
            sent.append(_send(package, view.cards.get(package.key)))
        else:
            left.append(_name(package.key, view.cards))
    return sent, left


def _iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def status(target):
    """What the user may rely on: the last verified save, the last failure, what waits, what is overdue, what was declined."""
    try:
        return _status(target)
    except Exception:
        _logger.warning('Central Brain watch: status_unavailable')
        return {'state': 'unknown', 'waiting': None, 'last_success': None, 'last_failure': None, 'overdue': [], 'declined': [], 'held': None,
                'old': None}


def _status(target):
    view, book = _look(), delivery.ledger()
    (saved, failure), overdue = book.latest(), _overdue(view)
    states = [state for package in view.packages.values() for state in package.waiting.values()]
    # A save from before the last failure does not prove that saving works again.
    proven = saved is not None and (failure is None or saved['at'] >= failure['failed_at'])
    failing = overdue or any(state['failed_at'] for state in states)
    state = ('unknown' if not view.brain else 'failing' if failing else 'unknown' if view.unread
             else 'waiting' if states else 'ok' if proven else 'unproven')
    return {'state': state, 'waiting': len(states),
            'last_success': saved and {'time': _iso(saved['at']), 'page_id': saved['page_id'],
                                       'url': activity.page_url(target.site, saved['page_id'])},
            'last_failure': failure and {'time': _iso(failure['failed_at']), 'reason': failure['failure']},
            'overdue': overdue,
            'declined': [{'card': _name(row['key'], view.cards), 'reason': 'declined_' + row['reason'], 'time': _iso(row['at'])}
                         for row in book.declined(time.time() - DECLINED_SHOWN)],
            'held': _held(view), 'old': _old(view)}
