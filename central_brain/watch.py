"""Is anything stuck between the hand-off and Confluence? One status for the user, one card per disruption.

A disruption is computed, never remembered from an event. Every check reads from the ledger what still waits, and from
the board whether anything will still be done about it. The ledger decides which disruption a finding belongs to and when
that is over. The board only shows it, so whatever a check leaves undone when it dies, the next one completes.
"""
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time

from . import activity, auto_observe, delivery
from .observation_writer import ObservationError
from .onboarding import SetupError
from .profile_setup import memory_config

KEY_PREFIX = 'central-brain:incident:v1:'
OWNER_CHAT = 'central_brain_incident_chat'  # Both below ``memory`` in the profile's config.yaml.
OWNER_HOURS = 'central_brain_incident_hours'
AUTHOR = 'central-brain'
TITLE = 'Central Brain: Beobachtungen werden nicht gespeichert'
LONGEST_WAIT = 6 * 3600  # Unless the owner sets another number of hours.
REVIEW_INTERVAL = 600
CLOSED = ('done', 'archived')
# Two disruptions the ledger cannot hold: it takes no notes itself, or a package never got from a profile's outbox to a card.
LEDGER, OUTBOX = 'ledger', 'outbox-'
CARD_CLOSED, CARD_GONE, NO_CARD, NOT_PROCESSED, UNDERWAY = 'card_closed', 'card_gone', 'no_card', 'not_processed', 'underway'
LEDGER_UNAVAILABLE = 'publication_journal_unavailable'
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
    LEDGER_UNAVAILABLE: 'der Zustellnachweis lässt sich nicht schreiben',
    CARD_CLOSED: 'Karte geschlossen, bevor gespeichert war',
    CARD_GONE: 'Karte gelöscht',
    NO_CARD: 'noch keine Karte, Einrichtung des Profils prüfen',
    NOT_PROCESSED: 'die Karte wird nicht bearbeitet',
    UNDERWAY: 'wird erneut gesendet',
}
_logger = logging.getLogger(__name__)
_next_review = 0.0


def _setting(name):
    try:
        return memory_config().get(name)
    except (SetupError, OSError):
        return None


def longest_wait():
    """How long a finding may wait before that is a disruption, whatever the cause."""
    hours = _setting(OWNER_HOURS)
    return hours * 3600 if type(hours) in (int, float) and hours > 0 else LONGEST_WAIT


def _states(db, cards):
    marks = ','.join('?' * len(cards))
    return {card: (status, until) for card, status, until in db.execute(
        f'SELECT id, status, scheduled_until FROM tasks WHERE id IN ({marks})', tuple(cards))}


def _trouble(row, states, limit):
    """Why this finding is stuck. None while it only waits for its turn."""
    status, until = states.get(row['card'], (None, None))
    if status is None:
        return CARD_GONE
    if status in CLOSED:
        return CARD_CLOSED
    parked = status in ('blocked', 'triage') or (status == 'scheduled' and until is None)  # Nothing will start it again.
    return (row['failure'] or NOT_PROCESSED) if parked or time.time() - row['since'] > limit else None


def _troubles(db, rows):
    """``{card: reason or None}``, the newest failure last."""
    states, limit = _states(db, {row['card'] for row in rows}), longest_wait()
    return {row['card']: _trouble(row, states, limit) for row in sorted(rows, key=lambda row: row['failed_at'] or 0)}


def explain(code):
    return EXPLAIN.get(code, 'Grund ' + code[:60])


def message(incident, cards):
    noun = 'Übergabekarte ist' if len(cards) == 1 else 'Übergabekarten sind'
    reason = next(filter(None, reversed(cards.values())), UNDERWAY)
    return f'Störung {incident}: {len(cards)} {noun} nicht im Central Brain gespeichert. Grund: {explain(reason)}.'


def _body(cards):
    lines = '\n'.join(f'- {card}: {explain(reason or UNDERWAY)} (`{reason or UNDERWAY}`)' for card, reason in sorted(cards.items()))
    return ('Die Beobachtungen auf diesen Übergabekarten sind noch nicht im Central Brain gespeichert:\n\n' + lines + '\n\n'
            'Zuerst die Ursache beheben, dann alles Wartende mit einem Befehl erneut senden: `hermes central-brain resend`. '
            'Er gilt auch für geschlossene Karten. Von selbst wird nur gesendet, was noch einen Termin hat. Eine gelöschte '
            'Karte lässt sich nicht mehr senden, ihr Text ist weg.\n\n'
            'Prüfen: `hermes -p brain memory status` und das Log des Profils brain (Zeilen mit "Central Brain").\n\n'
            'Diese Karte schliesst sich, sobald alles davon gespeichert ist. Wird sie vorher geschlossen, kommt sie wieder.')


def _incident_card(db, incident):
    return db.execute('SELECT id, status, body FROM tasks WHERE idempotency_key=? ORDER BY created_at, id',
                      (KEY_PREFIX + incident,)).fetchone()


def _reopen(db, card, status, kind, payload):
    """Only Hermes' dashboard can do this. The event tells the board and its reader why the card is back."""
    db.execute('UPDATE tasks SET status=?, completed_at=NULL WHERE id=?', (status, card))
    db.execute('INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)',
               (card, kind, json.dumps(payload), int(time.time())))


def _show(db, kanban_db, incident, body):
    """Create, update or bring back the one card of a disruption."""
    known = _incident_card(db, incident)
    if known is None:
        return kanban_db.create_task(db, title=TITLE, body=body, assignee='default', created_by=AUTHOR, workspace_kind='scratch',
                                     idempotency_key=KEY_PREFIX + incident, initial_status='blocked')
    card, status, shown = known
    if status in CLOSED:
        # Without a new event of this kind the board would start a card that somebody had unblocked before.
        _reopen(db, card, 'blocked', 'blocked', {'reason': f'Störung {incident} besteht weiter.'})
    if shown != body:
        db.execute('UPDATE tasks SET body=? WHERE id=?', (body, card))
    return card


def _owner_chat():
    """The one chat the owner released for this message, or None. Subscriptions of other cards prove no permission."""
    chat = _setting(OWNER_CHAT)
    if not isinstance(chat, dict) or not {'platform', 'chat_id'} <= chat.keys() <= {'platform', 'chat_id', 'thread_id'}:
        return None
    chat = {name: str(value) if type(value) is int else value for name, value in chat.items()}
    return chat if all(isinstance(value, str) and value and value.isprintable() for value in chat.values()) else None


def _told(db, card, incident):
    return any(f'Störung {incident}: ' in ((json.loads(payload) or {}).get('reason') or '') for payload, in db.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='blocked' AND payload IS NOT NULL", (card,)))


def _report(db, kanban_db, incident, affected, *, reported=False):
    """The card first, then the message. True once it was sent. Without a released chat the blocked card is the only sign."""
    from hermes_cli import kanban_db_notify as notify

    with kanban_db.write_txn(db):
        cards = affected()  # Under the board's lock: another check may have ended this disruption a moment ago.
        if not cards:
            return False
        card = _show(db, kanban_db, incident, _body(cards))
    chat = None if reported else _owner_chat()
    if chat is None:
        return False
    notify.add_notify_sub(db, task_id=card, notifier_profile=auto_observe.KANBAN_PROFILE, **chat)
    text = message(incident, cards)
    # The board types a blocked card once. Repeated after a crash, this changes nothing and sends nothing.
    if not kanban_db.block_task(db, card, reason=text, kind='needs_input') and not _told(db, card, incident):
        with kanban_db.write_txn(db):  # Somebody else had blocked or moved the card before the message was possible.
            _reopen(db, card, 'blocked', 'blocked', {'reason': text, 'kind': 'needs_input'})
    return True


def _end(db, kanban_db, incident):
    """True once the card of a finished disruption is closed. That is no second message."""
    from hermes_cli import kanban_db_notify as notify

    known = _incident_card(db, incident)
    if known is None or known[1] in CLOSED:
        return True
    for row in notify.list_notify_subs(db, known[0]):
        notify.remove_notify_sub(db, task_id=known[0], platform=row['platform'], chat_id=row['chat_id'], thread_id=row.get('thread_id'))
    return kanban_db.complete_task(db, known[0], summary='Behoben. Was noch wartet, wird eigens gemeldet.' if incident.startswith((LEDGER, OUTBOX))
                                   else 'Zu jeder dieser Beobachtungen liegt ein Ergebnis vor.')


def _open_handoffs(db):
    """In the form of ledger rows, for the case that the ledger cannot be read."""
    return [{'card': card, 'since': since, 'failure': LEDGER_UNAVAILABLE, 'failed_at': None} for card, since in db.execute(
        "SELECT id, created_at FROM tasks WHERE idempotency_key LIKE ? AND status NOT IN ('done', 'archived')",
        (auto_observe.KEY_PREFIX + '%',)).fetchall()]


def _stuck(db, rows):
    return [card for card, reason in _troubles(db, rows).items() if reason]


def _register(db, kanban_db, book, handoffs):
    """Cards that a version without this ledger handed over wait as well."""
    for row in handoffs:
        if not book.card(row['card']):
            delivery.register(kanban_db.get_task(db, row['card']))


def _unsent(home):
    """This profile's packages that have waited too long for a card."""
    return {'Paket ' + key[-8:]: NO_CARD for key in auto_observe.Outbox(Path(home)).pending(time.time() - longest_wait())}


@auto_observe.best_effort('review_failed')
def review():
    """One check: find what is stuck, show and report it, end what is over. Sending again is up to the board's timer."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.profiles import current_profile_name
    from hermes_constants import get_hermes_home

    if not kanban_db.kanban_db_path().exists():
        return
    book, board, stuck, complete = delivery.ledger(), str(auto_observe.board_path()), [], True
    queue, unsent = f'{OUTBOX}{current_profile_name()}', _unsent(get_hermes_home())
    with closing(connect()) as db:
        handoffs = _open_handoffs(db)
        if not handoffs and not unsent and not book.path.exists():
            return  # Nothing was ever handed over here.
        try:
            _register(db, kanban_db, book, handoffs)
            # Each board looks after its own cards, and any of them after those of a board that is gone.
            stuck = _stuck(db, [row for row in book.waiting() if row['board'] == board or not Path(row['board']).exists()])
            incidents = book.assess(stuck, board)
        except ObservationError:
            # Without the ledger no attempt can begin, so nothing is saved. The board and the chat may still work.
            cards = dict.fromkeys(stuck or _stuck(db, handoffs), LEDGER_UNAVAILABLE)
            _report(db, kanban_db, LEDGER, lambda: cards)
            raise
        for incident in [*incidents, {'id': LEDGER, 'closed': True}, {'id': queue, 'closed': not unsent, 'reported': None}]:
            try:
                if not incident['closed']:
                    if _report(db, kanban_db, incident['id'], lambda key=incident['id']:
                               unsent if key == queue else _troubles(db, book.waiting(key)), reported=incident['reported']):
                        book.reported(incident['id'])
                elif _end(db, kanban_db, incident['id']):
                    book.ended(incident['id'])
            except Exception:  # One disruption that cannot be shown must not hide the others.
                _logger.warning('Central Brain watch: incident_not_shown')
                complete = False
    if complete:
        book.checked()


def resend():
    """By hand only: everything that waits gets all its attempts back and starts now. Returns the ``(sent, gone)`` cards."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect

    book, sent = delivery.ledger(), []
    with closing(connect()) as db:
        _register(db, kanban_db, book, _open_handoffs(db))
    waiting = book.waiting()
    for board in {Path(row['board']) for row in waiting if Path(row['board']).exists()}:
        with closing(connect(board)) as db:
            for card in _states(db, {row['card'] for row in waiting}):
                book.release(card)
                if not kanban_db.unblock_task(db, card):
                    with kanban_db.write_txn(db):
                        if _states(db, {card})[card][0] in (*CLOSED, 'triage'):
                            _reopen(db, card, 'ready', 'status', {'status': 'ready'})
                sent.append(card)
    return sorted(sent), sorted({row['card'] for row in waiting}.difference(sent))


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
    """What the user may rely on: the last verified save, the last failure, what still waits, and the last complete check."""
    try:
        return _status(home, target)
    except Exception:
        _logger.warning('Central Brain watch: status_unavailable')
        return {'state': 'unknown', 'waiting': None, 'last_success': None, 'last_failure': None, 'last_check': None}


def _status(home, target):
    book = delivery.ledger()
    rows, (saved, failure, check) = book.waiting(), book.latest()
    waiting = len(rows) + auto_observe.Outbox(Path(home)).pending_findings()
    overdue = time.time() - longest_wait()
    failing = any(row['failed_at'] or row['incident'] or row['since'] < overdue for row in rows) or _unsent(home)
    # A save from before the last failure does not prove that saving works again.
    proven = saved is not None and (failure is None or saved['at'] >= failure['failed_at'])
    return {'state': 'failing' if failing else 'waiting' if waiting else 'ok' if proven else 'unproven', 'waiting': waiting,
            'last_success': saved and {'time': _iso(saved['at']), 'page_id': saved['page_id'],
                                       'url': activity.page_url(target.site, saved['page_id'])},
            'last_failure': failure and {'time': _iso(failure['failed_at']), 'reason': failure['failure']},
            # Later than the longest wait, something may be stuck without anybody having been told.
            'last_check': check and {'time': _iso(check['at']), 'late': time.time() - check['at'] > longest_wait()}}
