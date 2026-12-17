from pathlib import Path
from contextlib import closing
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from central_brain import auto_observe as auto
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

    def post(self, ask, reply='Unmarked private codename Velvet Umbrella.'):
        auto.post_turn(ask, session_id='session', user_message=SUBSTANTIAL,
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

    def test_opt_out_discards_pending_candidate(self):
        self.turn.sync('session', SUBSTANTIAL, candidate())
        self.enabled = False
        self.turn.flush(self.create)
        self.enabled = True
        self.turn.flush(self.create)
        self.create.assert_not_called()

    def test_opt_out_with_no_queue_does_not_create_a_file(self):
        self.enabled = False
        self.turn.flush(self.create)
        self.assertFalse(self.turn.outbox.path.exists())

    def test_explicit_opt_out_without_outbox_does_not_create_one(self):
        auto.Outbox(self.home).discard_pending()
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

    def test_pending_expiry_is_reported_without_a_card(self):
        with patch.object(auto, 'time', SimpleNamespace(time=lambda: 100)):
            self.turn.sync('crashed-session', SUBSTANTIAL, candidate())
        with patch.object(auto, 'time', SimpleNamespace(time=lambda: 101 + auto.TTL)):
            self.turn.flush(self.create)
            self.turn.flush(self.create)
        self.create.assert_not_called()
        self.record.assert_called_once_with('auto_observe', 'failed', 'expired')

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
        self.assertEqual(creator.call_args.kwargs, {'title': auto.TITLE, 'body': 'approved body', 'assignee': 'brain',
                                                   'workspace_kind': 'scratch', 'idempotency_key': 'key'})
        creator.assert_called_once()
