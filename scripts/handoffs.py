"""The hand-offs around a change of the plugin version. Not part of the running plugin: it is started with Hermes' own Python.

    hermes --run-module pm._venv_entry <folder of this file> <this file> record|hold|check <Hermes folder>

record  with Hermes stopped, before this version starts for the first time: list every hand-off of an older version, and
        what was put aside when somebody went back to one. Such a version stored no results, so this one does not touch
        them. Repeating it adds what is new and keeps every result that is already entered
hold    with Hermes stopped, before an older version is put back: first put the full text of everything that is still open
        aside, because such a version forgets or drops it. Then park every open hand-off without a timer, and check.
        Such a version closes a card although nothing was saved, so nothing may be left that can start one
check   with Hermes stopped: only read, and fail if an older version could take over a hand-off, or lose a text

Exit code 0 means safe. Anything else, including a crash, means: do not go on, do not start Hermes.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from central_brain import old_handoffs  # noqa: E402

KEYS = old_handoffs.KEYS
REASON = 'Held: Central Brain goes back to an older version'
# A worker can outlive the run it was started for. Older process IDs may belong to something else by now.
RECENT = 24 * 60 * 60


class NotSafe(Exception):
    """Why going on could lose a hand-off."""


def boards(home):
    """Those in use. No older version starts anything on an archived one."""
    used, _ = old_handoffs.boards(home)
    if not used[0].is_file():
        raise NotSafe(f'no Kanban board in {home}')
    return used


def rows(path, sql, *values):
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
            return db.execute(sql, values).fetchall()
    except sqlite3.Error as error:
        raise NotSafe(f'cannot read {path}: {error}') from None


def name_unread(home, boards):
    """A missing archive stops nobody: no version starts anything there. But it is not an empty one either."""
    if boards:
        print(f'NOT COMPLETE: archived board missing or not readable: {", ".join(old_handoffs.name(board, home) for board in boards)}. '
              'Nobody can tell which hand-offs it has. Once it is back, stop Hermes and repeat "record"')


def loose(board):
    """Open hand-offs that something other than a person can start."""
    return rows(board, 'SELECT id, status, scheduled_until FROM tasks WHERE idempotency_key LIKE ? '
                       "AND status NOT IN ('done', 'archived') AND NOT (status = 'scheduled' AND scheduled_until IS NULL) "
                       'ORDER BY created_at, id', KEYS)


def outboxes(home):
    found = (folder / 'central-brain-outbox.sqlite3' for folder in (home, *old_handoffs.entries(home / 'profiles')))
    return [path for path in found if old_handoffs.there(path)]


def require_stopped(home):
    from gateway.status import is_gateway_runtime_lock_active
    from hermes_cli.kanban_db_dispatch import _worker_alive

    running = [str(folder) for folder in (home, *(folder for folder in old_handoffs.entries(home / 'profiles') if folder.is_dir()))
               if is_gateway_runtime_lock_active(folder / 'gateway.lock')]
    if running:
        raise NotSafe('a Hermes gateway is still running for ' + ', '.join(running))
    alive = {card for board in boards(home) for card, pid, started in rows(
        board, 'SELECT t.id, r.worker_pid, r.worker_started_at FROM task_runs r JOIN tasks t ON t.id = r.task_id '
               "WHERE r.worker_pid IS NOT NULL AND (r.profile = 'brain' OR t.assignee = 'brain' OR t.idempotency_key LIKE ?) "
               'AND (r.ended_at IS NULL OR r.ended_at > ?)', KEYS, time.time() - RECENT) if _worker_alive(pid, started)}
    if alive:
        raise NotSafe('a brain worker is still running, wait until it has finished: ' + ', '.join(sorted(alive)))


def findings(text):
    """How many findings a card has, None if nobody can tell any more."""
    try:
        rows = json.loads(text[text.index('{'):])['findings']
        return len(rows) if isinstance(rows, list) and rows else None
    except (AttributeError, LookupError, TypeError, ValueError, RecursionError):
        return None


def _gone(key):
    """A hand-off that an outbox or the ledger knows, but no board."""
    return '', 'Paket ' + key[-8:], key, 'deleted', None


def _load(path, load, missing):
    try:
        return load(path) if old_handoffs.there(path) else missing
    except ValueError:
        raise NotSafe(f'{path} is damaged, move it away and repeat') from None


def _brain(home):
    brain = home / 'profiles' / 'brain'
    if not old_handoffs.there(brain):
        raise NotSafe(f'the profile that keeps the results is missing: {brain}')
    return brain


def _settled(home):
    """The keys of all packages with a result for each finding."""
    from central_brain import delivery

    book = delivery.Ledger(home / 'profiles' / 'brain')
    try:
        return book.settled()
    except (delivery.ObservationError, OSError, sqlite3.Error) as error:
        raise NotSafe(f'cannot read {book.path}: {error}. Move it away and repeat, then everything counts as open') from None


def put_aside(home):
    """Before anything is changed: the full text of every open finding, in a file that no older version knows.

    The card is no proof of it, somebody may have shortened it. What an earlier call has put aside stays there: the older
    version may have dropped it since.
    """
    from central_brain import watch

    path, ended = _brain(home) / old_handoffs.ASIDE, _settled(home)
    kept, listed = _load(path, old_handoffs.load_aside, {}), _load(path.with_name(old_handoffs.NAME), old_handoffs.load, [])
    for outbox in outboxes(home):  # Names the one that cannot be read.
        rows(outbox, 'SELECT count(payload) FROM packages')
    open_ = watch.open_findings()
    done = ended | {card['key'] for card in listed} | {package['key'] for package in open_}
    old_handoffs.save_aside(path, [package for key, package in kept.items() if key not in done] + open_)
    for package in open_:
        if package['karte_weicht_ab']:
            print(f'{package["karte"]}: this card says something else than what was handed over, the full text is in {path}')


def _results(book, key, text):
    """What the ledger has of each finding, None if it is open. Only for the original text: a card may have fewer by now."""
    from central_brain import delivery

    return [row and ({'result': 'left_out', 'note': f'declined: {row["reason"]}'} if row['result'] == 'declined'
                     else {'result': row['result'], 'page_id': row['page_id']})
            for row in (book.outcome(key, digest) for digest in delivery._digests(key, text))]


def record(home):
    require_stopped(home)
    from central_brain import delivery

    brain = _brain(home)
    path = brain / old_handoffs.NAME
    listed, aside = _load(path, old_handoffs.load, []), _load(brain / old_handoffs.ASIDE, old_handoffs.load_aside, {})
    kept, queued, gone = set(), set(), {}
    for outbox in outboxes(home):
        texts = dict(rows(outbox, 'SELECT key, payload FROM packages'))
        gone |= {key: _gone(key) for key in texts if texts[key] is None}
        kept |= texts.keys() - gone.keys()
        noted = rows(outbox, "SELECT 1 FROM sqlite_master WHERE name = 'handed_over'")
        queued |= texts.keys() - gone.keys() - ({key for key, in rows(outbox, 'SELECT key FROM handed_over')} if noted else set())
    used, archived = old_handoffs.boards(home)
    found, unread = old_handoffs.look(used + archived)
    if stop := [str(board) for board in unread if board in used]:
        raise NotSafe('cannot read ' + ', '.join(stop))
    cards = [card[:5] for card in found]
    present, book = {card[2] for card in cards}, delivery.Ledger(brain)
    if queued & present:
        raise NotSafe('a card was created, but its outbox has not noted that yet. Start the installed version once more, with Auto-Observe '
                      'switched on, stop it and repeat')
    gone |= {key: _gone(key) for key in (book.known() | aside.keys()) - kept}
    if unread:  # The card of such a key may be there, and with it its text. Until then it is reported as not listed.
        gone = {key: row for key, row in gone.items() if key in aside}
    known = {card['key'] for card in listed}  # Not by board: archiving one moves its cards.
    ours = kept | book.settled()
    for card in cards + [gone[key] for key in sorted(gone.keys() - present)]:
        if card[2] not in known | ours:
            text, results = card[4], [None] * (findings(card[4]) or 1)
            if card[2] in aside:  # Never the text of the card, if there is a better one.
                text = aside[card[2]]['paket']
                results = _results(book, card[2], text)
                known.add(card[2])  # Once, also if its board was gone for a while and there is a second card on another one.
            listed.append(dict(zip(old_handoffs.RECORDED, (*card[:4], text))) | {'results': results})
    old_handoffs.save(path, listed)
    print(f'Recorded: {len(listed)} hand-off(s) of an older version, {sum(map(old_handoffs.without_result, listed))} finding(s) '
          f'without a result, {sum(findings(card["text"]) is None for card in listed)} card(s) unreadable. {path}')
    name_unread(home, unread)


def check(home):
    require_stopped(home)
    # An outbox keeps the text until everything is saved. An older version takes that for a package without a card. It would
    # find the card there is, in whichever state, and leave it alone. Only without any card it would create one, and start it.
    cards = {key for board in boards(home) for key, in rows(board, 'SELECT idempotency_key FROM tasks WHERE idempotency_key LIKE ?', KEYS)}
    path, ended = _brain(home) / old_handoffs.ASIDE, _settled(home)
    aside = _load(path, old_handoffs.load_aside, {})
    for outbox in outboxes(home):
        texts = dict(rows(outbox, 'SELECT key, payload FROM packages WHERE payload IS NOT NULL'))
        lost = [key for key in texts if key not in ended and not (key in aside and aside[key]['paket'].endswith(texts[key]))]
        if lost:
            raise NotSafe(f'{len(lost)} package(s) in {outbox} are not in {path} with their full text, repeat "hold"')
        missing = texts.keys() - cards
        if missing:
            raise NotSafe(f'{len(missing)} package(s) in {outbox} have no card, an older version would create one or, with Auto-Observe '
                          'switched off, drop the text. Switch it on, run "hermes central-brain resend" and repeat')
    left = [f'{card} ({status}{", timed" if until else ""})' for board in boards(home) for card, status, until in loose(board)]
    if left:
        raise NotSafe('an older version could take over: ' + ', '.join(left))
    held = sum(rows(board, "SELECT count(*) FROM tasks WHERE idempotency_key LIKE ? AND status = 'scheduled'", KEYS)[0][0]
               for board in boards(home))
    print(f'Safe: Hermes is stopped, {held} hand-off(s) held, none can start by itself.')
    print(f'{sum(len(package["befunde"]) for package in aside.values())} finding(s) without a result, their full text is in {path}')
    name_unread(home, old_handoffs.look(old_handoffs.boards(home)[1])[1])


def hold(home):
    require_stopped(home)
    put_aside(home)
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import _dispatch_tick_lock, connect

    for board in boards(home):
        cards = loose(board)
        if not cards:
            continue
        with _dispatch_tick_lock(board) as mine:
            if not mine:
                raise NotSafe(f'another dispatcher is using {board}')
            with closing(connect(board)) as db:
                for card, status, until in cards:
                    # Hermes does not change the timer of a card that is already parked, so that one is unparked first.
                    if status == 'scheduled':
                        kanban_db.unblock_task(db, card)
                    kanban_db.schedule_task(db, card, reason=REASON)
                    print(f'{card}: was {status}{", timed" if until else ""}')
    check(home)


def main(arguments):
    commands = {'record': record, 'hold': hold, 'check': check}
    if len(arguments) != 2 or arguments[0] not in commands:
        raise SystemExit(__doc__)
    home = Path(arguments[1]).resolve()
    # The given folder decides, not the profile or the card of the shell this was started from.
    for name in [name for name in os.environ if name.startswith('HERMES_KANBAN_')]:
        del os.environ[name]
    os.environ['HERMES_HOME'] = str(home)
    try:
        commands[arguments[0]](home)
    except NotSafe as reason:
        raise SystemExit(f'NOT SAFE: {reason}') from None


if __name__ == '__main__':
    main(sys.argv[1:])
