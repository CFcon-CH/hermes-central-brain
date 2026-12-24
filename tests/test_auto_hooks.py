from pathlib import Path
from contextlib import closing, contextmanager
import contextvars
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from central_brain import auto_observe as auto, delivery
from central_brain.contracts import ConfigV2
from central_brain.onboarding import SetupError
from test_auto_observe import SUBSTANTIAL, FINDING, candidate
from test_host_integration import module
from test_writer import CFG


class CollectionTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enabled = True
        self.record, self.create = Mock(), Mock()
        self.board = self.home / 'board.db'
        self.turn = auto.Collection(self.home, 'binding', lambda: self.enabled, self.record, board=lambda: self.board)
        profiles = module('hermes_cli.profiles', current_profile_name=lambda: 'default',
                          get_profile_dir=lambda name: self.home if name == 'default' else self.home / 'profiles' / name)
        self.enterContext(patch.dict(sys.modules, {'hermes_cli': module('hermes_cli'), 'hermes_cli.profiles': profiles,
                                                   'hermes_constants': module('hermes_constants', get_hermes_home=lambda: self.home)}))

    def post(self, ask, reply='Unmarked private codename Velvet Umbrella.'):
        return auto.post_turn(ask, session_id='session', user_message=SUBSTANTIAL,
                              assistant_response=reply, side_question_token='lease')

    def test_same_agent_nudge_once_and_boundary_hands_over_only_brief(self):
        ask = Mock(return_value=candidate())
        self.turn.start('session', False)
        self.post(ask)
        self.post(ask)
        ask.assert_called_once()
        self.create.assert_not_called()
        self.turn.flush(self.create)
        self.turn.flush(self.create)
        self.create.assert_called_once()
        body = self.create.call_args.args[1]
        self.assertIn(FINDING, body)
        self.assertNotIn('Velvet Umbrella', body)
        self.assertNotIn(b'Velvet Umbrella', auto.Outbox(self.home).path.read_bytes())
        self.record.assert_called_once_with('auto_observe', 'handed_over', 'kanban_created')

    def test_opt_out_discards_pending_candidate_even_without_a_brain_profile(self):
        self.turn.sync('session', SUBSTANTIAL, candidate())
        self.enabled = False
        self.turn.flush(self.create)
        self.assertEqual(self.turn.outbox.unsaved(), [])
        self.enabled = True
        self.turn.flush(self.create)
        self.create.assert_not_called()

    def test_package_withdrawn_right_before_a_crash_gets_no_card_after_opting_in_again(self):
        (self.home / 'profiles' / 'brain').mkdir(parents=True)
        self.turn.sync('opted-out', SUBSTANTIAL, candidate())
        with patch.object(auto.Outbox, 'forget', side_effect=OSError('crash')), self.assertRaises(OSError):
            delivery.withdraw(self.turn.outbox)
        self.assertEqual(len(self.turn.outbox.unsaved()), 1, 'The result is stored, the text is still there')
        self.turn.flush(self.create)
        self.create.assert_not_called()
        self.assertEqual(self.turn.outbox.unsaved(), [])

    def test_opt_out_with_no_queue_does_not_create_a_file(self):
        self.enabled = False
        self.turn.flush(self.create)
        self.assertFalse(self.turn.outbox.path.exists())

    def test_explicit_opt_out_without_outbox_does_not_create_one(self):
        delivery.withdraw(auto.Outbox(self.home))
        self.assertFalse(auto.Outbox(self.home).path.exists())

    def test_unreadable_state_defers_without_discarding_pending_candidate(self):
        self.turn.sync('session', SUBSTANTIAL, candidate())
        self.enabled = None
        self.turn.flush(self.create)
        self.create.assert_not_called()
        self.record.assert_called_once_with('auto_observe', 'failed', 'handoff_deferred')
        self.enabled = True
        self.turn.flush(self.create)
        self.create.assert_called_once()

    def test_deferred_boundary_ignores_acknowledged_and_other_scope_rows(self):
        self.turn.sync('done', SUBSTANTIAL, candidate())
        self.turn.flush(self.create)
        self.enabled = None
        self.turn.flush(self.create)
        self.enabled = True
        original = self.board
        self.board = self.home / 'other.db'
        self.turn.sync('other', SUBSTANTIAL, candidate())
        self.board = original
        self.enabled = None
        self.turn.flush(self.create)
        self.create.assert_called_once()
        self.record.assert_called_once_with('auto_observe', 'handed_over', 'kanban_created')

    def test_package_of_a_crashed_session_is_handed_over_however_late(self):
        with patch.object(auto.time, 'time', return_value=100):
            self.turn.sync('crashed-session', SUBSTANTIAL, candidate())
        with patch.object(auto.time, 'time', return_value=10**9):
            self.create.side_effect = OSError('no board')
            self.turn.flush(self.create)
            self.create.side_effect = None
            self.turn.sync('new', SUBSTANTIAL, candidate())
            self.turn.flush(self.create)
        self.assertEqual(len({call.args[0] for call in self.create.call_args_list}), 2)
        self.assertEqual([call.args for call in self.record.call_args_list], [
            ('auto_observe', 'failed', 'handoff_unavailable'), ('auto_observe', 'handed_over', 'kanban_created')])

    def test_admission_holds_config_lock_only_for_enqueue_and_never_for_delivery(self):
        calls = []

        @contextmanager
        def guard():
            calls.append('enter')
            try:
                yield
            finally:
                calls.append('exit')

        self.turn.guard = guard
        self.turn.board = Mock(side_effect=lambda: self.board if len(calls) % 2 == 0 else self.fail('board under lock'))
        self.turn.sync('skipped', SUBSTANTIAL, 'No brief')
        self.assertEqual(calls, [])
        self.turn.sync('pending', SUBSTANTIAL, candidate())
        self.assertEqual(calls, ['enter', 'exit'])
        self.turn.flush(self.create)
        self.create.assert_called_once()
        self.assertEqual(calls, ['enter', 'exit'])

    def test_opt_out_during_enqueue_lock_acquisition_vetoes_queue_write(self):
        @contextmanager
        def guard():
            self.enabled = False
            yield

        self.turn.guard = guard
        self.turn.sync('pending', SUBSTANTIAL, candidate())
        self.record.assert_not_called()
        self.assertFalse(self.turn.outbox.path.exists())

    def test_failed_recovery_thread_launch_releases_drain_slot(self):
        self.turn.sync('pending', SUBSTANTIAL, candidate())
        spawn = Mock()
        spawn.return_value.start.side_effect = RuntimeError('private spawn context')
        with self.assertLogs(auto.__name__, 'WARNING') as logs:
            self.turn.flush(self.create, spawn=spawn)
        self.assertEqual(logs.records[0].getMessage(), 'flush_failed')
        self.create.assert_not_called()
        self.turn.flush(self.create)
        self.create.assert_called_once()

    def test_opt_out_between_packages_stops_delivery(self):
        self.turn.sync('first', SUBSTANTIAL, candidate())
        self.turn.sync('second', SUBSTANTIAL, candidate())
        self.create.side_effect = lambda *_: setattr(self, 'enabled', False)
        self.turn.flush(self.create)
        self.create.assert_called_once()
        self.assertTrue(self.turn.outbox.queued(self.turn._scope(self.board)))

    def test_purged_snapshot_is_not_delivered_after_reenable(self):
        self.turn.sync('first', SUBSTANTIAL, candidate())
        self.turn.sync('second', SUBSTANTIAL, candidate())
        self.create.side_effect = lambda *_: delivery.withdraw(self.turn.outbox)
        self.turn.flush(self.create)
        self.create.assert_called_once()

    def test_pending_candidate_cannot_move_to_a_different_board(self):
        self.turn.sync('crashed-session', SUBSTANTIAL, candidate())
        original, self.board = self.board, self.home / 'other.db'
        self.turn.flush(self.create)
        self.create.assert_not_called()
        self.board = original
        self.turn.flush(self.create)
        self.create.assert_called_once()

    def test_bot_context_never_nudges(self):
        ask = Mock()
        self.turn.start('session', True)
        self.post(ask)
        ask.assert_not_called()
        self.assertFalse(auto.Outbox(self.home).path.exists())

    def test_excluded_provider_cannot_clear_primary_turn_with_same_session(self):
        self.turn.start('session', False)
        child = auto.Collection(self.home, 'child', lambda: True, Mock())
        child.start('session', True)
        ask = Mock(return_value=candidate())
        self.post(ask)
        self.turn.sync('session', SUBSTANTIAL, 'No marker')
        ask.assert_called_once()
        self.record.assert_not_called()

    def test_interleaved_primary_sessions_keep_separate_turns(self):
        self.turn.start('session', False)
        other = auto.Collection(self.home, 'other', lambda: True, Mock())
        other.start('different', False)
        self.post(None, candidate())
        self.assertTrue(self.turn.outbox.queued(self.turn._scope(self.board)))

    def test_auto_observe_setting_defaults_on_and_is_strict(self):
        config = CFG.to_dict()
        self.assertTrue(ConfigV2.from_dict(config).features.auto_observe)
        config['features']['auto_observe'] = False
        self.assertFalse(ConfigV2.from_dict(config).features.auto_observe)
        config['features']['auto_observe'] = 'false'
        with self.assertRaises(SetupError):
            ConfigV2.from_dict(config)

    def test_missing_lease_wrong_session_and_explicit_opt_out_do_not_nudge(self):
        ask = Mock()
        self.turn.start('different', False)
        self.post(ask)
        self.turn.start('session', False)
        self.post(ask, '[obs: none - private detail not for the outbox]')
        self.record.assert_called_once_with('auto_observe', 'skipped', 'no_finding')
        self.turn.start('session', False)
        auto.post_turn(ask, session_id='session', user_message=SUBSTANTIAL, assistant_response='No marker')
        ask.assert_not_called()
        self.record.assert_called_with('auto_observe', 'skipped', 'brief_missing')
        self.assertFalse(self.turn.outbox.path.exists())

    def test_failed_nudge_cannot_repeat_or_store_plain_answer(self):
        for ask in (Mock(side_effect=RuntimeError('synthetic')), Mock(return_value='Unmarked private codename'), None):
            self.turn.start('session', False)
            self.post(ask)
            self.post(ask)
            self.turn.sync('session', SUBSTANTIAL, 'No final brief')
            if ask is not None:
                ask.assert_called_once()
        self.assertEqual(self.record.call_count, 3)
        self.assertFalse(self.turn.outbox.path.exists())

    def test_opt_out_after_nudge_vetoes_admission_and_completed_sync(self):
        def ask(*_):
            self.enabled = False
            return candidate()
        self.turn.start('session', False)
        self.post(ask)
        self.post(Mock())
        self.turn.sync('session', SUBSTANTIAL, candidate())
        self.record.assert_not_called()
        self.assertFalse(self.turn.outbox.path.exists())

    def test_outbox_errors_and_duplicate_have_safe_activity_codes(self):
        self.turn.sync('session', SUBSTANTIAL, candidate())
        self.turn.sync('session', SUBSTANTIAL, candidate())
        self.record.assert_called_with('auto_observe', 'skipped', 'duplicate_or_queue_full')
        with patch.object(self.turn.outbox, 'enqueue', side_effect=OSError('synthetic')):
            self.turn.sync('session', SUBSTANTIAL, candidate())
        self.record.assert_called_with('auto_observe', 'skipped', 'outbox_unavailable')
        self.create.side_effect = OSError('synthetic')
        self.turn.flush(self.create)
        self.record.assert_called_with('auto_observe', 'failed', 'handoff_unavailable')
        self.create.side_effect = None
        self.turn.flush(self.create)
        self.record.assert_called_with('auto_observe', 'handed_over', 'kanban_created')

    def test_unexpected_errors_are_contained_at_collection_boundaries(self):
        self.turn.start('session', False)
        self.record.side_effect = RuntimeError('private activity payload')
        for hook, invoke in (
            ('post_turn', lambda: self.post(None)),
            ('sync', lambda: self.turn.sync('other', SUBSTANTIAL, 'No brief')),
        ):
            with self.subTest(hook=hook), self.assertLogs(auto.__name__, 'WARNING') as logs:
                self.assertIsNone(invoke())
            self.assertEqual(logs.records[0].getMessage(), hook + '_failed')

        self.turn.sync('pending', SUBSTANTIAL, candidate())
        self.create.side_effect = OSError('private board path')
        with self.assertLogs(auto.__name__, 'WARNING') as logs:
            self.assertIsNone(self.turn.flush(self.create))
        self.assertEqual(logs.records[0].getMessage(), 'flush_failed')
        self.assertTrue(self.turn.outbox.queued(self.turn._scope(self.board)))

        with patch.object(auto._turn_state, 'turn', Mock()) as context:
            context.get.return_value = {}
            context.set.side_effect = RuntimeError('private session')
            with self.assertLogs(auto.__name__, 'WARNING') as logs:
                self.assertIsNone(self.turn.start('session', False))
        self.assertEqual(logs.records[0].getMessage(), 'start_failed')


    def test_unset_turn_context_reads_as_empty_and_default_stays_immutable(self):
        def fresh_context():
            self.assertIsNone(auto._turn_state.turn.get())
            ask = Mock(return_value=candidate())
            self.assertIsNone(self.post(ask))
            ask.assert_not_called()
            self.turn.sync('session', SUBSTANTIAL, candidate())
            self.assertTrue(self.turn.outbox.queued(self.turn._scope(self.board)))
            self.turn.start('session', False)
            self.assertEqual(list(auto._turn_state.turn.get()), [id(self.turn)])

        contextvars.Context().run(fresh_context)
        self.assertIsNone(contextvars.Context().run(auto._turn_state.turn.get))


class BoardGuardTest(unittest.TestCase):
    def test_profile_and_card_lineage(self):
        profile = Mock(return_value='brain')
        path = Path(self.enterContext(TemporaryDirectory())) / 'fixture.db'
        task = Mock()
        kanban = module('hermes_cli.kanban_db', get_task=task)
        with patch.dict(sys.modules, {
            'hermes_cli': module('hermes_cli', kanban_db=kanban),
            'hermes_cli.profiles': module('hermes_cli.profiles', current_profile_name=profile),
            'hermes_cli.kanban_db_connect': module('hermes_cli.kanban_db_connect', connect=lambda: sqlite3.connect(path)),
        }), patch.dict('os.environ', {'HERMES_KANBAN_TASK': ''}):
            self.assertFalse(auto.collect_here())
            profile.return_value = 'source'
            self.assertTrue(auto.collect_here())
            with patch.dict('os.environ', {'HERMES_KANBAN_TASK': 't_fixture'}):
                for assignee, title, key, expected in (
                    ('brain', 'unrelated', None, False), ('other', auto.TITLE, None, False),
                    ('other', 'other', auto.KEY_PREFIX + 'x', False), ('other', 'other', None, True),
                ):
                    task.return_value = SimpleNamespace(assignee=assignee, title=title, idempotency_key=key)
                    self.assertEqual(auto.collect_here(), expected)
                task.return_value = None
                self.assertIsNone(auto.collect_here())
                task.side_effect = OSError('fixture')
                self.assertIsNone(auto.collect_here())

    def test_native_adapter_reuses_even_archived_transaction_row(self):
        path = Path(self.enterContext(TemporaryDirectory())) / 'fixture.db'
        def connect(board):
            return sqlite3.connect(board)
        with closing(connect(path)) as db:
            db.execute('CREATE TABLE tasks (id TEXT, idempotency_key TEXT, created_at INT)')

        def create(db, **kwargs):
            db.execute('INSERT INTO tasks VALUES (?, ?, ?)', ('t_fixture', kwargs['idempotency_key'], 1))
            return 't_fixture'

        creator = Mock(side_effect=create)
        kb = module('hermes_cli.kanban_db', create_task=creator, write_txn=lambda db: db)
        with patch.dict(sys.modules, {'hermes_cli': module('hermes_cli', kanban_db=kb),
                                      'hermes_cli.kanban_db_connect': module('hermes_cli.kanban_db_connect', connect=connect)}):
            self.assertEqual(auto.create_card('key', 'approved body', board=path), 't_fixture')
            self.assertEqual(auto.create_card('key', 'approved body', board=path), 't_fixture')
            with self.assertRaisesRegex(auto.ObservationError, 'veto'):
                auto.create_card('other', 'approved body', board=path,
                                 before_create=Mock(side_effect=auto.ObservationError('veto')))
        self.assertEqual(creator.call_args.kwargs, {'title': auto.TITLE, 'body': 'approved body', 'assignee': 'brain',
                                                   'workspace_kind': 'scratch', 'idempotency_key': 'key'})
        creator.assert_called_once()
