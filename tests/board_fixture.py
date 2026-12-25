"""Kanban and profile substitute for the brain worker; tests/hermes_kanban_probe.py runs the native board."""
from contextlib import closing, contextmanager, nullcontext, redirect_stdout
from datetime import datetime
from functools import partial
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from central_brain import auto_observe as auto, brain_publication as brain, delivery, watch
from cloud_fixture import Cloud, NODE
from test_host_integration import module

COLUMNS = ('id', 'title', 'body', 'assignee', 'status', 'created_by', 'created_at', 'completed_at', 'idempotency_key',
           'model_override', 'provider_override', 'current_run_id', 'claim_lock', 'scheduled_until', 'block_kind')
handoffs = importlib.util.module_from_spec(spec := importlib.util.spec_from_file_location(
    'handoffs', Path(__file__).resolve().parents[1] / 'scripts' / 'handoffs.py'))
spec.loader.exec_module(handoffs)
FINDINGS = ('Repeated verification gave the same result.', 'The nightly export finishes within two minutes.',
            'Release builds stay reproducible across both machines.')


class Killed(BaseException):
    """The worker process is gone. No handler of the plugin catches this."""


class Board:
    """The handful of kanban_db calls the plugin makes, on a real SQLite file."""

    def __init__(self, path):
        self.path, self.created = path, 0
        self.create()
        self.runs = 0

    def create(self):
        with closing(self.connect()) as db, db:
            db.execute(f'CREATE TABLE tasks ({", ".join(COLUMNS)})')
            db.execute('CREATE TABLE task_events (task_id, kind, payload, created_at)')

    def connect(self, db_path=None, *, board=None):
        db = sqlite3.connect(db_path or self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def write_txn(self, db, allow_nested=False):
        if db.in_transaction:
            assert allow_nested
            yield db
            return
        db.execute('BEGIN IMMEDIATE')
        try:
            yield db
        except BaseException:
            db.rollback()
            raise
        db.commit()

    def get_task(self, db, task_id):
        row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        return None if row is None else SimpleNamespace(**dict(row))

    def create_task(self, db, *, title, body, assignee, workspace_kind, idempotency_key, initial_status='running',
                    created_by=None):
        with self.write_txn(db, allow_nested=True):
            known = idempotency_key and db.execute("SELECT id FROM tasks WHERE idempotency_key=? AND status != 'archived'",
                                                   (idempotency_key,)).fetchone()
            if known:
                return known[0]
            self.created += 1  # Like on the native board, the ID of a deleted card never comes back.
            number = self.created
            status = 'blocked' if initial_status == 'blocked' else 'ready'
            db.execute('INSERT INTO tasks (id, title, body, assignee, status, created_by, created_at, idempotency_key) '
                       'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                       (f't_{number}', title, body, assignee, status, created_by, int(time.time()), idempotency_key))
        return f't_{number}'

    def _move(self, db, task_id, sources, *, run=None, **values):
        marks = ','.join('?' * len(sources))
        sql = f'UPDATE tasks SET {", ".join(name + "=?" for name in values)} WHERE id=? AND status IN ({marks})'
        params = [*values.values(), task_id, *sources]
        if run is not None:
            sql, params = sql + ' AND current_run_id=?', [*params, run]
        with self.write_txn(db):
            return db.execute(sql, params).rowcount == 1

    def schedule_task(self, db, task_id, *, reason=None, expected_run_id=None, until=None):
        deadline = None if until is None else int(datetime.fromisoformat(until).timestamp())
        moved = self._move(db, task_id, ('todo', 'ready', 'running', 'blocked'), run=expected_run_id, status='scheduled',
                           current_run_id=None, claim_lock=None, scheduled_until=deadline)
        if moved:
            self.event(db, task_id, 'scheduled', reason)
        return moved

    def unblock_task(self, db, task_id):
        return self._move(db, task_id, ('blocked', 'scheduled'), status='ready', scheduled_until=None)

    def block_task(self, db, task_id, *, reason=None, kind=None, expected_run_id=None):
        # Like Hermes: an already blocked card is classified once, never re-typed.
        with self.write_txn(db):
            row = db.execute('SELECT status, block_kind FROM tasks WHERE id=?', (task_id,)).fetchone()
            if row is None or row['status'] not in ('ready', 'running', 'blocked') or row['status'] == 'blocked' and (
                    kind is None or row['block_kind'] is not None):
                return False
            db.execute("UPDATE tasks SET status='blocked', block_kind=? WHERE id=? AND (? IS NULL OR current_run_id=?)",
                       (kind, task_id, expected_run_id, expected_run_id))
            self.event(db, task_id, 'blocked', reason)
        return True

    def complete_task(self, db, task_id, *, summary=None, expected_run_id=None):
        moved = self._move(db, task_id, ('running', 'ready', 'blocked', 'review'), run=expected_run_id, status='done',
                           completed_at=int(time.time()), current_run_id=None, claim_lock=None, block_kind=None)
        if moved:
            self.event(db, task_id, 'completed', summary)
        return moved

    def event(self, db, task_id, kind, reason):
        with self.write_txn(db, allow_nested=True):
            db.execute('INSERT INTO task_events VALUES (?, ?, ?, ?)', (task_id, kind, json.dumps({'reason': reason}), int(time.time())))

    # Test helpers below; the plugin never calls these.
    def delete(self, task_id):
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM tasks WHERE id=?', (task_id,))

    def all(self, sql, *params):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(sql, params)]

    def task(self, task_id):
        with closing(self.connect()) as db:
            return self.get_task(db, task_id)

    def claim(self, task_id):
        self.runs += 1
        with closing(self.connect()) as db:
            assert self._move(db, task_id, ('ready',), status='running', current_run_id=self.runs, claim_lock=f'lock-{self.runs}')
        return {'HERMES_KANBAN_TASK': task_id, 'HERMES_KANBAN_RUN_ID': str(self.runs),
                'HERMES_KANBAN_CLAIM_LOCK': f'lock-{self.runs}'}

    def tick(self):
        """The dispatcher's timer: wake every park whose deadline has passed."""
        with closing(self.connect()) as db, self.write_txn(db):
            return db.execute("UPDATE tasks SET status='ready', scheduled_until=NULL WHERE status='scheduled' "
                              'AND scheduled_until <= ?', (time.time(),)).rowcount


class BrainCase(unittest.TestCase):
    """One machine: a brain profile, its board and the cloud substitute behind the real transport."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / 'profiles' / 'brain'
        self.home.mkdir(parents=True)
        self.profile = 'brain'
        self.cloud = Cloud()
        self.board = Board(self.root / 'kanban.db')
        self.generation = 'fixture-generation'
        self.now = float(int(time.time()))
        self.enterContext(patch.object(time, 'time', side_effect=lambda: self.now))
        self.enterContext(patch.object(delivery, '_asked', set()))  # A real run has a process of its own.
        kanban = module('hermes_cli.kanban_db', **{name: getattr(self.board, name) for name in (
            'write_txn', 'get_task', 'create_task', 'schedule_task', 'unblock_task')},
                        kanban_db_path=lambda: self.board.path, kanban_home=lambda: self.root)
        self.enterContext(patch.dict(sys.modules, {
            'hermes_constants': module('hermes_constants', get_hermes_home=lambda: self.home if self.profile == 'brain' else self.root),
            'hermes_cli': module('hermes_cli', kanban_db=kanban), 'hermes_cli.kanban_db': kanban,
            'hermes_cli.kanban_db_connect': module('hermes_cli.kanban_db_connect', connect=self.board.connect,
                                                   _dispatch_tick_lock=lambda board: nullcontext(True)),
            'hermes_cli.profiles': module('hermes_cli.profiles', current_profile_name=lambda: self.profile,
                                          get_profile_dir=lambda name: self.root if name == 'default' else self.root / 'profiles' / name),
        }))
        self.enterContext(patch.dict(os.environ, {name: '' for name in (
            'HERMES_KANBAN_TASK', 'HERMES_KANBAN_RUN_ID', 'HERMES_KANBAN_CLAIM_LOCK')}))
        self.memory, self.off, self.recorded = {}, set(), []  # ``off``: the profile folders with Auto-Observe switched off.
        self.enterContext(patch.object(watch, 'memory_config', side_effect=lambda: self.memory))
        self.enterContext(patch.object(watch, 'observing', side_effect=lambda home: home not in self.off))
        self.enterContext(patch.object(watch, 'config_edit_lock', side_effect=lambda home, *, timeout: self.settings_lock(home)))
        for user in (brain, watch):
            self.enterContext(patch.object(user, 'configured', side_effect=lambda: (self.cloud.config, self.generation)))
        self.enterContext(patch.object(brain, 'profile_client', side_effect=lambda binding, *, is_current, suspend:
                                       self.cloud.client(is_current=is_current, suspend=suspend)))
        self.record_old()

    def settings_lock(self, home):
        """The lock behind which Auto-Observe is switched. test_real_hermes_lock.py takes the one of a real Hermes."""
        return nullcontext()

    def record_old(self):
        """The step of the installation that lists what an older version left. hermes_rollback_probe.py runs it with a real Hermes."""
        with patch.object(handoffs, 'require_stopped'), redirect_stdout(io.StringIO()) as shown:
            handoffs.record(self.root)
        return shown.getvalue()

    def go_back(self, command=handoffs.hold):
        """scripts/handoffs.py before an older version comes back. hermes_rollback_probe.py runs it with a real Hermes."""
        with patch.object(handoffs, 'require_stopped'), redirect_stdout(io.StringIO()) as shown:
            command(self.root)
        self.assertIn('Safe: Hermes is stopped', shown.getvalue())
        return shown.getvalue()

    def older_version_runs(self, *, off):
        """With Auto-Observe on it hands over what has a text, or finds the card, and forgets the text. Else it drops the row."""
        with self.outbox.transaction() as db:
            db.execute('DELETE FROM packages WHERE payload IS NOT NULL' if off else 'UPDATE packages SET payload=NULL')

    @property
    def outbox(self):
        """The default profile's."""
        return auto.Outbox(self.root)

    def on(self, path, step, *args, **kwargs):
        """The same step on another board."""
        before, self.board.path = self.board.path, path
        try:
            return step(*args, **kwargs)
        finally:
            self.board.path = before

    def side_board(self, name='second'):
        path = self.root / 'kanban' / 'boards' / name / 'kanban.db'
        self.note(path, archived=False)
        self.on(path, self.board.create)
        return path

    @staticmethod
    def note(path, *, archived):
        """What Hermes writes beside the file of a board."""
        path.parent.mkdir(parents=True, exist_ok=True)
        (path.parent / 'board.json').write_text(json.dumps({'slug': path.parent.name, 'archived': archived}), encoding='utf-8')

    def archive(self, path):
        """As Hermes does it: the folder moves, and a note stays behind."""
        target = path.parent.parent / '_archived' / (path.parent.name + '-1')
        target.parent.mkdir(exist_ok=True)
        path.parent.rename(target)
        self.note(path, archived=True)
        return target / path.name

    def queue(self, *texts, session='a'):
        """A finished turn of the default profile."""
        self.assertTrue(self.outbox.enqueue('scope', session, [('measured', text) for text in texts or FINDINGS[:1]],
                                            auto.destination_key(self.cloud.target)))

    def hand_over(self):
        cards = []
        self.outbox.flush('scope', lambda key, body: cards.append(auto.create_card(key, body)), self.board.path)
        return cards

    def boundary(self, board=None):
        """The end of a session of the default profile, with the collection of the plugin: it lets go, hands over or holds."""
        board = board or self.board.path
        collection = auto.Collection(self.root, 'fixture', lambda: self.root not in self.off, lambda *entry: self.recorded.append(entry),
                                     board=lambda: board, guard=partial(self.settings_lock, self.root))
        with patch.object(collection, '_scope', return_value='scope'), patch.object(self, 'profile', 'default'):
            auto.Collection._flush.__wrapped__(collection, None)  # Without the guard that hides an unexpected error from Hermes.

    def card(self, *texts, key='a'):
        """A package that has just reached the board."""
        self.queue(*texts, session=key)
        card, = self.hand_over()
        return card

    def old_card(self, *texts, key='a'):
        """As an older version leaves it: its outbox forgets the text with the hand-over."""
        card = self.card(*texts, key=key)
        with self.outbox.transaction() as db:
            for forget in ('UPDATE packages SET payload=NULL', 'DELETE FROM handed_over'):
                db.execute(forget + ' WHERE key=?', (self.board.task(card).idempotency_key,))
        return card

    def edited(self, card, change):
        """The text of a card after somebody has changed its list of findings. It is still a valid package."""
        body = self.board.task(card).body
        start = body.index('{')
        payload = json.loads(body[start:])
        change(payload['findings'])
        return body[:start] + json.dumps(payload, separators=(',', ':'))

    def worker(self, task_id, *steps):
        """One claimed run: each step is a tool call; returns what the model would see."""
        environment = self.board.claim(task_id)
        with patch.dict(os.environ, environment):
            return [step() for step in steps]

    def publish(self, index=0, **args):
        return json.loads(brain.handle({'index': index, 'node': NODE} | args))

    def decline(self, index=0, reason='not_durable'):
        return json.loads(brain.handle({'index': index, 'decline': reason}))

    def kill(self, card, step, kind, moment, skip=0):
        """One run that dies at a request. The board still shows it as running."""
        request, seen = self.cloud.request, []

        def killing(method, url, **kwargs):
            hit = self.cloud._route(method, url.split('?')[0].split('.net', 1)[-1].split('.com', 1)[-1])[0] == kind
            seen.extend([kind] if hit else [])
            armed = hit and len(seen) == skip + 1
            if armed and moment == 'before':
                raise Killed
            reply = request(method, url, **kwargs)
            if armed:
                raise Killed
            return reply

        with patch.object(self.cloud, 'request', killing), patch.dict(os.environ, self.board.claim(card)):
            try:
                step()
            except Killed:
                pass
        self.assertEqual(self.board.task(card).status, 'running')
        return len(seen) > skip

    def reclaim(self, card):
        """The dispatcher gives the card of a dead worker to a new run."""
        db = self.board.connect()
        self.addCleanup(db.close)
        self.assertTrue(self.board._move(db, card, ('running',), status='ready'))
        self.now += 1000

    def close(self, tool='kanban_complete', **args):
        """A closing board tool behind the plugin's pre_tool_call hook, as Hermes dispatches it."""
        directive = delivery.gate(tool_name=tool, args=args)
        if directive is not None:
            self.assertEqual(directive['action'], 'block')
            return directive['message']
        with closing(self.board.connect()) as db:
            run = int(os.environ['HERMES_KANBAN_RUN_ID'])
            move = {'kanban_complete': partial_complete, 'kanban_block': partial_block}[tool]
            assert move(self.board, db, args.get('task_id') or os.environ['HERMES_KANBAN_TASK'], run)
        return 'closed'

    def run_card(self, task_id, count=1):
        return self.worker(task_id, *[lambda index=index: self.publish(index) for index in range(count)], self.close)


def partial_complete(board, db, task_id, run):
    return board.complete_task(db, task_id, summary='done', expected_run_id=run)


def partial_block(board, db, task_id, run):
    return board.block_task(db, task_id, reason='blocked by worker', kind='needs_input', expected_run_id=run)
