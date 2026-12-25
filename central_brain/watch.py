"""What still waits for Confluence, what of it is overdue, and how a person sends it again.

Nothing here is remembered. The status, ``check`` and ``resend`` ask ``delivery.packages`` anew each time, like the gate and
the publication do. The boards only add where a card is and why it does not go on. So no card, message or mark can be left
behind that says something else.
"""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
import logging
from pathlib import Path
import time
from typing import NamedTuple

from . import activity, auto_observe, delivery, old_handoffs
from .contracts import Scope
from .onboarding import SetupError
from .profile_setup import config_edit_lock, configured, memory_config, observing

LEFT_OUT_UNKNOWN = 'unbekannt, die letzten Einträge sind nicht lesbar'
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


def open_findings():
    """All that waits, for ``old_handoffs.save_aside``: with the full text, and whether its card still says the same."""
    view, packages = _look(), []
    late = {package.key: reason for package, reason in _overdue(view)}
    for package in _waiting(view.packages):
        card, texts = view.cards.get(package.key), dict(zip(package.digests, _texts(package.body)))
        findings = []
        for digest, state in package.waiting.items():
            reasons = [EXPLAIN.get(code, code) for code in dict.fromkeys((state['failure'], late.get(package.key))) if code]
            if package.key in view.held:
                reasons.append('angehalten, Auto-Observe ist aus')
            findings.append({'befund': texts.get(digest, package.body), 'grund': '; '.join(reasons) or 'wartet noch auf den nächsten Versuch',
                             'seit': _iso(package.since)})
        packages.append({'key': package.key, 'profil': _profile(package.home), 'karte': card and card.id,
                         'karte_weicht_ab': card is not None and card.body != package.body, 'befunde': findings, 'paket': package.body})
    return packages


def _texts(body):
    try:
        return [text for _, text in auto_observe.read_body(body)[1]]
    except auto_observe.ObservationError:
        return []


def _profile(home):
    return home.name if home.parent.name == 'profiles' else 'default'


def _overdue(view):
    """``(package, reason)`` of what nobody should wait for any longer."""
    limit = longest_wait()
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
        elif parked or abs(time.time() - package.since) > limit:  # A date in the future: the clock was set back since.
            reason = max(states, key=lambda state: state['failed_at'] or 0)['failure'] or (NOT_PROCESSED if card else NO_CARD)
        else:
            continue
        yield package, reason


def _rows(view):
    return [{'card': _name(package.key, view.cards), 'findings': len(package.waiting), 'reason': reason, 'since': _iso(package.since)}
            for package, reason in _overdue(view)]


def _held(view):
    """One line about what is on hold, None if nothing is."""
    held = [package for package in _waiting(view.packages) if package.key in view.held and view.brain]
    if not held:
        return None
    count = sum(len(package.waiting) for package in held)
    profiles = {_profile(package.home) for package in held}
    since = datetime.fromtimestamp(held[0].since).strftime('%d.%m.%Y')
    return (f'{count} angehalten, Auto-Observe ist aus (Profil {", ".join(sorted(profiles))}, seit {since}). '
            'Beim Wiedereinschalten werden sie gesendet.')


def _old(view):
    """One line about the hand-offs of an older version, None once all of them have a result.

    It also speaks up if the list, a board or the brain profile cannot, because then nobody can tell whether there are more.
    """
    try:
        listed = old_handoffs.load(delivery.old_list())
        aside = old_handoffs.load_aside(delivery.old_list().with_name(old_handoffs.ASIDE))
    except FileNotFoundError:
        lines = ['Liste fehlt' if view.brain else 'Profil brain fehlt']
    except (OSError, ValueError):
        lines = ['Liste beschädigt oder nicht lesbar']
    else:
        # The balance: a hand-off is one of ours, which waits or is settled, or it is in the list. Any other one is missing.
        # Asked after the look: whatever is newer than it belongs to a package that is there by now.
        ours = delivery.packages().keys() | delivery.ledger().settled()
        unlisted = len((view.keys | aside.keys()) - {card['key'] for card in listed} - ours)
        count = sum(old_handoffs.without_result(card) for card in listed if card['key'] not in ours)
        lines = [f'{count} ohne Ergebnis'] * (count > 0) + [f'{unlisted} Karte(n) fehlen in der Liste'] * (unlisted > 0)
    names = ', '.join(dict.fromkeys(view.unread.values()))
    return '; '.join([', '.join(lines)] * bool(lines) + [f'Board fehlt oder ist nicht lesbar: {names}'] * bool(names)) or None


@auto_observe.best_effort('left_out_unavailable', LEFT_OUT_UNKNOWN)
def _left_out(target):
    """One line about the replies of this profile that were left out in doubt, as far back as its activity goes, None without any."""
    from hermes_constants import get_hermes_home

    home, (_, generation) = get_hermes_home().resolve(), configured()
    history = activity.read_mirror(home, activity.binding_key(Scope.bind(home, target), target, generation))
    if history.get('reason') == 'activity_mirror_unreadable':
        return LEFT_OUT_UNKNOWN
    writes = history.get('writes', ())  # None yet for another connection.
    count = sum(row['reason'] == auto_observe.OPT_OUT_UNCLEAR for row in writes)
    return (f'{count} der letzten {len(writes)} Einträge: unklar, zu welcher Antwort ein "nicht speichern" gehört. '
            'Aus diesen Antworten wurde nichts übernommen.') if count else None


def check():
    """The reminder for the owner's chat, empty if nothing is overdue or on hold. It comes back with every run until that is so."""
    view = _look()
    rows, held, old, lines = _rows(view), _held(view), _old(view), []
    if rows:
        reasons, count = defaultdict(list), sum(row['findings'] for row in rows)
        for row in rows:
            reasons[EXPLAIN.get(row['reason'], 'Grund ' + row['reason'][:60])].append(row['card'])
        lines = [f'Central Brain: {count} Beobachtung{" ist" if count == 1 else "en sind"} überfällig und noch nicht gespeichert.',
                 *[f'- {reason}: {", ".join(names[:10])}' + (f' und {len(names) - 10} weitere' if names[10:] else '')
                   for reason, names in reasons.items()],
                 'Zuerst die Ursache beheben, dann alles erneut senden: hermes central-brain resend']
    return '\n'.join(lines + (['Central Brain: ' + held] if held else []) + (['Altbestand: ' + old] if old else []))


def _hand_over_again(package):
    """The way every package takes, once more. It makes a card or not: while Auto-Observe is off the package stays on hold."""
    outbox, board = auto_observe.Outbox(package.home), Path(package.board or auto_observe.board_path())
    outbox.ask_again(package.key, package.board)
    board = board if board.exists() else auto_observe.board_path()
    place = partial(outbox.place, board=board, guard=partial(config_edit_lock, package.home, timeout=1.0), allowed=partial(observing, package.home))
    try:
        outbox.flush(None, place, board, key=package.key)
    except (auto_observe.ObservationError, TimeoutError):
        pass  # It is off, or somebody is just switching it.


def _start(package, card):
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    with closing(connect(Path(card.board))) as db:
        with kanban_db.write_txn(db):  # Somebody may have changed the card. The outbox has the original.
            db.execute('UPDATE tasks SET body=? WHERE id=? AND body IS NOT ?', (package.body, card.id, package.body))
            db.execute("UPDATE tasks SET status='scheduled', completed_at=NULL WHERE id=? AND status IN ('done', 'archived', 'triage')", (card.id,))
        kanban_db.unblock_task(db, card.id)  # Hermes decides: behind an unfinished parent the card still has to wait.


def resend():
    """By hand only: everything that waits gets all its attempts back and starts now. Returns ``(cards, packages left alone)``.

    It makes no card itself. What has none is handed over again like a new package, then every card is put right and started.
    """
    before, book, blocked = _look(), delivery.ledger(), set()
    for package in _waiting(before.packages):
        # A board that is there but cannot be read may still have the card. Without the brain profile nobody could work on one.
        if not before.brain or package.board in before.unread and old_handoffs.there(Path(package.board)):
            blocked.add(package.key)
            continue
        book.release(package.key)
        if package.key not in before.cards:
            _hand_over_again(package)
    view, sent, left = _look(), [], []
    for package in _waiting(view.packages):
        card = view.cards.get(package.key)
        if card and package.key in before.packages.keys() - blocked:
            _start(package, card)
            sent.append(card.id)
        elif package.key in before.packages:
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
                'left_out': None, 'old': None}


def _status(target):
    view, book = _look(), delivery.ledger()
    (saved, failure), overdue = book.latest(), _rows(view)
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
            'held': _held(view), 'left_out': _left_out(target), 'old': _old(view)}
