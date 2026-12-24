"""Hold every open Central Brain hand-off before an older plugin version is put back.

Versions without delivery proof close a card although nothing was saved. So before such a version runs again, no
hand-off may be left that a dispatcher, a timer or a finished parent card can start. Not part of the running plugin:
it is started with Hermes' own Python, whichever plugin version is installed.

    hermes --run-module pm._venv_entry <folder of this file> <this file> idle|hold|check <Hermes folder>

idle   no worker of the brain profile is running (before the plugin files are replaced)
hold   with Hermes stopped: park every open hand-off without a timer, then check
check  with Hermes stopped: only read, and fail if an older version could take over a hand-off

Exit code 0 means safe. Anything else, including a crash, means: do not go on, do not start Hermes.
"""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import time

KEYS = 'central-brain:auto-observe:v1:%'
REASON = 'Held: Central Brain goes back to an older version'
# A worker can outlive the run it was started for. Older process IDs may belong to something else by now.
RECENT = 24 * 60 * 60


class NotSafe(Exception):
    """Why going on could lose a hand-off."""


def boards(home):
    main = home / 'kanban.db'
    if not main.is_file():
        raise NotSafe(f'no Kanban board in {home}')
    return [main, *sorted((home / 'kanban' / 'boards').glob('*/kanban.db'))]


def rows(path, sql, *values):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=10)) as db:
        return db.execute(sql, values).fetchall()


def loose(board):
    """Open hand-offs that something other than a person can start."""
    return rows(board, 'SELECT id, status, scheduled_until FROM tasks WHERE idempotency_key LIKE ? '
                       "AND status NOT IN ('done', 'archived') AND NOT (status = 'scheduled' AND scheduled_until IS NULL) "
                       'ORDER BY created_at, id', KEYS)


def require_idle(home):
    from hermes_cli.kanban_db_dispatch import _worker_alive

    alive = {card for board in boards(home) for card, pid, started in rows(
        board, 'SELECT t.id, r.worker_pid, r.worker_started_at FROM task_runs r JOIN tasks t ON t.id = r.task_id '
               "WHERE r.worker_pid IS NOT NULL AND (r.profile = 'brain' OR t.assignee = 'brain' OR t.idempotency_key LIKE ?) "
               'AND (r.ended_at IS NULL OR r.ended_at > ?)', KEYS, time.time() - RECENT) if _worker_alive(pid, started)}
    if alive:
        raise NotSafe('a brain worker is still running, wait until it has finished: ' + ', '.join(sorted(alive)))


def require_stopped(home):
    from gateway.status import is_gateway_runtime_lock_active

    running = [str(lock.parent) for lock in (home / 'gateway.lock', *sorted((home / 'profiles').glob('*/gateway.lock')))
               if is_gateway_runtime_lock_active(lock)]
    if running:
        raise NotSafe('a Hermes gateway is still running for ' + ', '.join(running))
    require_idle(home)


def check(home):
    require_stopped(home)
    # An outbox keeps the text until everything is saved. An older version takes that for a package without a card. It would
    # find the card there is, in whichever state, and leave it alone. Only without any card it would create one, and start it.
    cards = {key for board in boards(home) for key in rows(board, 'SELECT idempotency_key FROM tasks WHERE idempotency_key LIKE ?', KEYS)}
    for outbox in (home / 'central-brain-outbox.sqlite3', *sorted((home / 'profiles').glob('*/central-brain-outbox.sqlite3'))):
        if outbox.is_file():
            missing = set(rows(outbox, 'SELECT key FROM packages WHERE payload IS NOT NULL AND scope IS NOT NULL')) - cards
            if missing:
                raise NotSafe(f'{len(missing)} package(s) in {outbox} have no card, an older version would create one')
    left = [f'{card} ({status}{", timed" if until else ""})' for board in boards(home) for card, status, until in loose(board)]
    if left:
        raise NotSafe('an older version could take over: ' + ', '.join(left))
    held = sum(rows(board, "SELECT count(*) FROM tasks WHERE idempotency_key LIKE ? AND status = 'scheduled'", KEYS)[0][0]
               for board in boards(home))
    print(f'Safe: Hermes is stopped, {held} hand-off(s) held, none can start by itself.')


def hold(home):
    require_stopped(home)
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
    commands = {'idle': require_idle, 'hold': hold, 'check': check}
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
