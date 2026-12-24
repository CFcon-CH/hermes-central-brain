"""Verify scripts/handoffs.py with the native Hermes board, dispatcher and gateway lock in a disposable home."""
import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from central_brain import auto_observe, old_handoffs  # noqa: E402

GATEWAY = '''
import sys
from gateway.status import acquire_gateway_runtime_lock
print(acquire_gateway_runtime_lock(), flush=True)
sys.stdin.read()
'''


class Rehearsal:
    def __init__(self, home):
        from hermes_cli import kanban_db, kanban_db_dispatch
        from hermes_cli.kanban_db_connect import connect

        self.home, self.board = home, home / 'kanban.db'
        self.kanban, self.dispatcher, self.connect = kanban_db, kanban_db_dispatch, connect
        self.number = 0
        for profile in ('brain', 'default'):
            (home / 'profiles' / profile).mkdir(parents=True)
            (home / 'profiles' / profile / 'config.yaml').write_text('{}\n', encoding='utf-8')

    def tool(self, command, home=None):
        done = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts' / 'handoffs.py'), command, str(home or self.home)],
                              capture_output=True, text=True, encoding='utf-8', timeout=120, check=False)
        assert 'Traceback' not in done.stderr, done.stderr
        return done.returncode, done.stdout + done.stderr

    def refused(self, command, reason):
        before = self.states()
        code, output = self.tool(command)
        assert code == 1 and output.startswith('NOT SAFE: ') and reason in output, (code, output)
        assert self.states() == before, 'A refused command must not change any card'

    def call(self, function, *args, **kwargs):
        with closing(self.connect(self.board)) as db:
            return function(db, *args, **kwargs)

    def card(self, body='synthetic'):
        self.number += 1
        return auto_observe.create_card(f'{auto_observe.KEY_PREFIX}{self.number:064x}', body, board=self.board)

    def ordinary(self):
        return self.call(self.kanban.create_task, title='Ordinary', assignee='default', workspace_kind='scratch')

    def running(self, pid):
        card = self.card()
        assert self.call(self.kanban.claim_task, card, expect_assignee='brain') is not None
        self.call(self.dispatcher._set_worker_pid, card, pid)
        return card

    def timed(self):
        card = self.card()
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        assert self.call(self.kanban.schedule_task, card, reason='retry', until=until.isoformat())
        return card

    def states(self):
        with closing(self.connect(self.board)) as db:
            return {row['id']: (row['status'], row['scheduled_until'])
                    for row in db.execute('SELECT id, status, scheduled_until FROM tasks')}

    def started_by_an_older_version(self, parent):
        """What a dispatcher starts in the next month, once the parent is done as well."""
        started = []
        self.call(self.kanban.complete_task, parent, summary='fixture')
        for day in range(1, 31):
            with patch.object(time, 'time', return_value=time.time() + day * 86400):
                self.call(self.dispatcher.dispatch_once, spawn_fn=lambda task, *_, **__: started.append(task.id), max_spawn=50)
        return set(started)


def handoffs(rehearsal, worker):
    """One hand-off in every state the runbook has to cover."""
    parent = rehearsal.ordinary()
    behind_parent = rehearsal.card()
    rehearsal.call(rehearsal.kanban.link_tasks, parent, behind_parent)
    blocked = rehearsal.card()
    assert rehearsal.call(rehearsal.kanban.block_task, blocked, reason='fixture', kind='needs_input')
    cards = {'ready': rehearsal.card(), 'todo': behind_parent, 'timed': rehearsal.timed(), 'blocked': blocked,
             'running': rehearsal.running(worker.pid)}
    assert {name: rehearsal.states()[card][0] for name, card in cards.items()} == {
        'ready': 'ready', 'todo': 'todo', 'timed': 'scheduled', 'blocked': 'blocked', 'running': 'running'}
    return parent, cards


def sleeper():
    return subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)


def finish(process):
    process.stdin.close()
    process.wait(timeout=30)


def verify(home):
    rehearsal = Rehearsal(home)
    code, output = rehearsal.tool('check', home / 'elsewhere')
    assert code == 1 and 'no Kanban board' in output, output

    # Control: without holding, the dispatcher starts the waiting, the timed and the abandoned card.
    worker = sleeper()
    parent, cards = handoffs(rehearsal, worker)
    finish(worker)
    started = rehearsal.started_by_an_older_version(parent)
    assert {cards['ready'], cards['todo'], cards['timed'], cards['running']} <= started, (cards, started)
    with closing(rehearsal.connect(rehearsal.board)) as db, rehearsal.kanban.write_txn(db):
        db.execute("UPDATE tasks SET status='archived', claim_lock=NULL, worker_pid=NULL")

    worker = sleeper()
    parent, cards = handoffs(rehearsal, worker)
    done = rehearsal.card()
    assert rehearsal.call(rehearsal.kanban.complete_task, done, summary='fixture')
    gateway = subprocess.Popen([sys.executable, '-c', GATEWAY], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert gateway.stdout.readline().strip() == 'True'
    for command in ('record', 'hold', 'check'):
        rehearsal.refused(command, 'gateway is still running')
    finish(gateway)
    for command in ('record', 'hold', 'check'):
        rehearsal.refused(command, f'still running, wait until it has finished: {cards["running"]}')
    finish(worker)
    rehearsal.refused('check', f'{cards["timed"]} (scheduled, timed)')

    outbox = auto_observe.Outbox(home)
    assert outbox.enqueue('fixture', 'session', (('measured', 'A package without a card stops the rollback.'),))
    code, output = rehearsal.tool('hold')
    assert code == 1 and '1 package(s)' in output, output
    assert outbox.flush('fixture', lambda key, body: auto_observe.create_card(key, body, board=rehearsal.board), rehearsal.board) == 1
    rehearsal.refused('check', '(ready)')

    code, output = rehearsal.tool('hold')
    assert code == 0 and '6 hand-off(s) held' in output, output
    states = rehearsal.states()
    assert all(states[card] == ('scheduled', None) for card in cards.values()), states
    assert states[done][0] == 'done' and states[parent][0] == 'ready', 'Only open hand-offs may change'
    assert rehearsal.tool('hold')[0] == rehearsal.tool('check')[0] == 0 and rehearsal.states() == states
    assert rehearsal.started_by_an_older_version(parent) == set()

    (key, *_), = outbox.unsaved()  # Its text is still there, and that was no reason to refuse.
    handed_over = rehearsal.call(lambda db: db.execute('SELECT id FROM tasks WHERE idempotency_key=?', (key,)).fetchone()[0])
    assert rehearsal.call(rehearsal.kanban.delete_task, handed_over)
    rehearsal.refused('check', '1 package(s)')
    outbox.forget(key)

    late = rehearsal.card()
    rehearsal.refused('check', f'{late} (ready)')
    assert rehearsal.call(rehearsal.kanban.unblock_task, cards['timed'])
    assert rehearsal.states()[cards['timed']][0] == 'ready', 'A person can release a held hand-off again'
    print('Native board: every open hand-off held without a timer, nothing started in the following 30 days; '
          'refused while a gateway or worker runs or a package has no card')


def verify_list(home):
    """What an older version left is recorded once, with every state of a card, and repeating it keeps the results."""
    rehearsal = Rehearsal(home)
    body = auto_observe._CARD_INSTRUCTION + json.dumps({'version': 1, 'destination': 'fixture', 'findings': [
        ['measured', 'The older version has handed this over.'], ['relayed', 'It has handed over a second finding as well.']]})
    readable, unreadable = rehearsal.card(body), rehearsal.card()
    assert rehearsal.call(rehearsal.kanban.complete_task, readable, summary='fixture')
    before, path = rehearsal.states(), home / 'profiles' / 'brain' / old_handoffs.NAME
    outbox = auto_observe.Outbox(home)
    assert outbox.enqueue('fixture', 'session', (('measured', 'This package waits in the outbox and is no old one.'),))
    for _ in range(2):
        code, output = rehearsal.tool('record')
        assert code == 0 and 'Recorded: 2 hand-off(s) of an older version, 3 finding(s) without a result, 1 card(s) unreadable' in output, output
        listed = old_handoffs.load(path)
        cards = {card['card']: card for card in listed}  # Cards of the same second come in the order of their random IDs.
        assert len(listed) == 2 and {name: (card['status'], card['results']) for name, card in cards.items()} == {
            readable: ('done', [None, None]), unreadable: ('ready', [None])}, listed
        assert cards[readable]['text'] == body and rehearsal.states() == before, 'Only read, apart from the list itself'
    cards[readable]['results'][0] = {'result': 'already_published', 'page_id': '12'}
    old_handoffs.save(path, listed)
    late = rehearsal.card(body)
    code, output = rehearsal.tool('record')
    assert code == 0 and '3 hand-off(s)' in output and '4 finding(s) without a result' in output, output
    assert [card['card'] for card in old_handoffs.load(path)] == [*(card['card'] for card in listed), late]
    verify_boards(rehearsal, path, body)
    path.write_text('damaged', encoding='utf-8')
    rehearsal.refused('record', 'damaged')
    print('Native board: hand-offs of an older version recorded, results kept, own packages left out, board untouched')


def home_of(path):
    """The Hermes folder of a list in the brain profile."""
    return path.parents[2]


def verify_boards(rehearsal, path, body):
    """Recording and the later look see the same boards: another one, an archived one, and one whose file is gone."""
    from hermes_cli import kanban_db, kanban_db_boards

    from central_brain import watch

    def old():
        with patch.object(watch, 'configured', side_effect=watch.SetupError('fixture')):
            return watch._old(watch._look())

    listed = old_handoffs.load(path)
    assert old() == '4 ohne Ergebnis', old()
    for number, archive in enumerate((False, True), 1):
        kanban_db_boards.create_board(f'side-{number}')
        board = kanban_db.kanban_db_path(f'side-{number}')
        assert old() == f'{3 + number} ohne Ergebnis', 'An empty board changes nothing'
        with closing(rehearsal.connect(board)) as db:
            card = kanban_db.create_task(db, title=auto_observe.TITLE, body='unreadable', assignee='brain', workspace_kind='scratch',
                                         idempotency_key=f'{auto_observe.KEY_PREFIX}{number:0>63}f')
            assert kanban_db.complete_task(db, card, summary='fixture')
        if archive:
            board = Path(kanban_db_boards.remove_board(f'side-{number}')['new_path']) / 'kanban.db'
        assert old() == f'{3 + number} ohne Ergebnis, 1 Karte(n) fehlen in der Liste', old()
        code, output = rehearsal.tool('record')
        assert code == 0 and f'{3 + number} hand-off(s)' in output, output
        newest = old_handoffs.load(path)[-1]
        assert (newest['card'], newest['status'], Path(newest['board'])) == (card, 'done', board) and old() == f'{4 + number} ohne Ergebnis', (newest, old())
    kept = board.with_name('elsewhere.db')
    for suffix in ('', '-wal', '-shm'):
        side = Path(f"{kanban_db.kanban_db_path('side-1')}{suffix}")
        if side.exists():
            side.rename(side.with_name('elsewhere' + suffix))
    assert old() == '6 ohne Ergebnis; Board fehlt oder ist nicht lesbar: side-1', old()
    assert not kanban_db.kanban_db_path('side-1').exists() and not kept.exists(), 'Looking brings no board back'
    rehearsal.refused('record', 'cannot read')
    for suffix in ('', '-wal', '-shm'):
        side = kanban_db.kanban_db_path('side-1').with_name('elsewhere' + suffix)
        if side.exists():
            side.rename(Path(f"{kanban_db.kanban_db_path('side-1')}{suffix}"))
    for place, name in ((board, board.parent.name), (board.parent, 'side-2')):  # The file of the archived one, then its whole folder.
        away = place.rename(home_of(path) / 'elsewhere')
        assert old() == f'6 ohne Ergebnis; Board fehlt oder ist nicht lesbar: {name}', old()
        code, output = rehearsal.tool('record')
        assert code == 0 and '5 hand-off(s)' in output and f'NOT COMPLETE: archived board missing or not readable: {name}.' in output, output
        away.rename(place)
    assert rehearsal.tool('hold')[0] == 1, 'The package without a card still stops the way back'
    assert old() == '6 ohne Ergebnis' and [card for card in old_handoffs.load(path)[:3]] == listed, 'Every earlier entry is kept'
    print('Native boards: a late hand-off on another and on an archived board is noticed and recorded, a missing board or archive is named')


def main():
    with TemporaryDirectory(prefix='cb-rollback-probe-') as directory:
        for key in tuple(os.environ):
            if key.startswith(('HERMES_KANBAN_', 'HERMES_GATEWAY_', 'HERMES_DELEGATED_', 'HERMES_PROFILE')):
                del os.environ[key]
        for part in (verify, verify_list):
            home = Path(directory).resolve() / part.__name__
            os.environ.update(HERMES_HOME=str(home), HERMES_REAL_HOME=str(home))
            part(home)


if __name__ == '__main__':
    main()
