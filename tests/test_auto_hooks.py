from pathlib import Path
from contextlib import closing, contextmanager
import contextvars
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

OPT_OUT = 'Bitte nichts davon speichern.'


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

    def test_switched_off_keeps_the_pending_candidate_and_hands_it_over_once_it_is_on_again(self):
        self.turn.sync('session', SUBSTANTIAL, candidate())
        self.enabled = False
        for _ in range(2):
            self.turn.flush(self.create)
        self.turn.sync('while off', SUBSTANTIAL, candidate())
        self.create.assert_not_called()
        self.record.assert_not_called()
        (_, _, body, _, _), = self.turn.outbox.unsaved()
        self.enabled = True
        for _ in range(2):
            self.turn.flush(self.create)
        self.create.assert_called_once()
        self.assertEqual(self.create.call_args.args[1], body)

    def begin(self, session, uid='this'):
        """As Hermes does it: the hook sees the first message of the turn, then the provider is told."""
        auto.pre_turn(session_id=session, conversation_history=[{'role': 'user', 'content': SUBSTANTIAL, 'message_uid': uid}])
        self.turn.start(session, False, user=SUBSTANTIAL)

    def rows(self, *said, start=SUBSTANTIAL, uid='this', **mark):
        """A turn as Hermes hands it over: what a person writes meanwhile is a row of its own, behind a tool result or a broken-off reply."""
        yield {'role': 'user', 'content': start, 'message_uid': uid} | mark
        for kind, text in said:
            yield {'role': 'assistant', 'content': None, 'tool_calls': []} | mark
            yield {'role': 'tool', 'content': 'Done, but do not save.'} | mark
            yield {'role': 'user', 'content': text} | {
                'steer': {'content': f'[OUT-OF-BAND USER MESSAGE - fixture]\n{text}\n[/OUT-OF-BAND USER MESSAGE]', 'display_kind': 'steer'},
                'redirect': {'api_content': f'{auto._REDIRECT}\nbroken off\n\n{text}'}, 'notice': {}}[kind] | mark
        yield {'role': 'assistant', 'content': candidate()} | mark

    def replied(self, hook, session, messages, *, user=SUBSTANTIAL):
        """The end of a reply, through either hook. Returns the reasons that were recorded."""
        self.record.reset_mock()
        if hook == 'post_turn':
            auto.post_turn(None, session_id=session, user_message=user, assistant_response=candidate(), conversation_history=messages)
        else:
            self.turn.sync(session, user, candidate(), messages)
        return [call.args[2] for call in self.record.call_args_list]

    def test_opt_out_during_the_turn_keeps_the_finding_out_of_the_outbox(self):
        """Only the first message of a turn was looked at."""
        calm = 'Please keep it brief.'
        for name, said, before, expected in (
                ('steer', [('steer', OPT_OUT), ('steer', calm)], [], 'user_opt_out'), ('redirect', [('redirect', OPT_OUT)], [], 'user_opt_out'),
                ('nothing special', [('steer', calm), ('redirect', calm)], [], None),
                ('said in an earlier turn', [('steer', calm)], [*self.rows(('steer', OPT_OUT), start='An earlier message.', uid='earlier')], None),
                ('behind a notice that only contains the first message', [('steer', OPT_OUT), ('notice', f'Go on: {SUBSTANTIAL} Go on.')], [],
                 'user_opt_out')):
            for hook in ('post_turn', 'sync'):
                with self.subTest(name=name, hook=hook):
                    self.begin(name + hook)
                    self.assertEqual(self.replied(hook, name + hook, before + list(self.rows(*said))), [expected] * bool(expected))
        self.assertEqual(len(self.turn.outbox.unsaved()), 4)

    def test_opt_out_belongs_to_the_one_reply_during_which_it_was_said(self):
        """From the review: after a harmless interruption the one from an earlier turn blocked the reply, and nobody was told."""
        calm, start = 'Please keep the response brief.', 1900000000
        stored, ahead = {'timestamp': start - 100}, {'_turn_token': 'earlier', 'timestamp': start + 100}  # The clock was ahead then.
        # The rows of the earlier turn, whether those of this one have a token, whether the hook ran, and by how much the clock is set meanwhile.
        for version, earlier, token, hooked, jump in ((*version, jump) for version in (
                ('1.1', ahead, True, True), ('1.1 without the hook', ahead, True, False), ('1.1 resumed from the store', stored, True, True),
                ('1.1 resumed without the hook', stored, True, False), ('1.0', stored, False, True),
                ('1.0, the clock was ahead', {'timestamp': start + 100}, False, True))
                                                      for jump in (0, -30, -10**8, 30, 10**8)):
            for name, before, now, expected in (
                    ('steer before, interrupted now', [('steer', OPT_OUT)], [('redirect', calm)], None),
                    ('interrupted before, steer now', [('redirect', OPT_OUT)], [('steer', calm)], None),
                    ('said before the interruption of this reply', [], [('steer', OPT_OUT), ('redirect', calm)], 'user_opt_out'),
                    ('said with the interruption of this reply', [('steer', calm)], [('redirect', OPT_OUT)], 'user_opt_out'),
                    ('both', [('steer', OPT_OUT)], [('redirect', OPT_OUT)], 'user_opt_out')):
                for hook in ('post_turn', 'sync'):
                    with self.subTest(version=version, jump=jump, name=name, hook=hook):
                        session = f'{version} {jump} {name} {hook}'
                        host = {'agent': module('agent'), 'agent.message_metadata': module('agent.message_metadata', current_turn_token=lambda: 'this')}
                        with patch.dict(sys.modules, host if token else {}), patch.object(auto.time, 'time', return_value=start):
                            self.begin(session, 'this' if hooked else None)
                        # The first message as the gateway stores it: with the time and a note around it, sent before the turn began.
                        opening = f'[Fri 2026-12-25 15:00] {SUBSTANTIAL}\n\n[Note: a notice of the host.]'
                        this = {'timestamp': start + jump + 1} | ({'_turn_token': 'this'} if token else {})
                        first, *others = self.rows(*now, start=opening, **this)
                        messages = [*self.rows(*before, uid='earlier', **earlier), first | {'timestamp': start - 1}, *others]
                        # Hermes adds each interruption to what the hooks get as the user's message.
                        user = SUBSTANTIAL + ''.join(f'\n\nUser correction during the turn: {text}' for kind, text in now if kind == 'redirect')
                        self.assertEqual(self.replied(hook, session, messages, user=user), [expected] * bool(expected))

    def test_in_doubt_nothing_is_taken_from_the_reply_and_the_reason_says_so(self):
        """Without a token somebody has to know where the turn begins. The next turn that is known counts again."""
        before, calm = list(self.rows(('steer', OPT_OUT), uid='earlier')), [('steer', 'Please keep it brief.')]
        summary = {'role': 'user', 'content': 'A summary of the chat so far.'}
        for hook in ('post_turn', 'sync'):
            for name, begin, messages in (
                    ('the hook did not run', lambda: self.turn.start('session', False, user=SUBSTANTIAL), before + list(self.rows(*calm))),
                    ('the message has no ID', lambda: self.begin('session', None), before + list(self.rows(*calm, uid=None))),
                    ('the message is gone', lambda: self.begin('session'), [*before, summary, *list(self.rows(*calm))[1:]]),
                    ('what the hook saw was no message', lambda: (auto.pre_turn(session_id='session', conversation_history=[
                        {'role': 'assistant', 'message_uid': 'this'}]), self.turn.start('session', False, user=SUBSTANTIAL)), before + list(self.rows(*calm)))):
                with self.subTest(name=name, hook=hook):
                    begin()
                    self.assertEqual(self.replied(hook, 'session', messages), ['opt_out_unclear'])
                    self.assertFalse(self.turn.outbox.path.exists())
        self.assertEqual(self.replied('sync', 'a reply whose start nobody saw', before), ['opt_out_unclear'])
        self.begin('next')
        self.assertEqual(self.replied('sync', 'next', before + list(self.rows(*calm))), [])
        self.assertEqual(len(self.turn.outbox.unsaved()), 1)

    def test_row_that_says_nothing_about_its_turn_counts(self):
        """Hermes gives tokens, but this row has none and no time either, and the first message is not known."""
        host = {'agent': module('agent'), 'agent.message_metadata': module('agent.message_metadata', current_turn_token=lambda: 'this')}
        with patch.dict(sys.modules, host):
            self.turn.start('session', False, user=SUBSTANTIAL)
        self.assertEqual(self.replied('sync', 'session', list(self.rows(('steer', OPT_OUT)))), ['user_opt_out'])

    def test_first_message_that_hermes_joined_with_an_unanswered_one_is_found(self):
        """The joined row keeps the ID of the earlier message."""
        before = list(self.rows(('steer', OPT_OUT), uid='before'))
        for said, expected in (('Please keep it brief.', []), (OPT_OUT, ['user_opt_out'])):
            with self.subTest(said=said):
                self.begin(said)
                joined = self.rows(('steer', said), start='Not answered.\n\n' + SUBSTANTIAL, uid='earlier', _absorbed_message_uids=['this'])
                self.assertEqual(self.replied('sync', said, before + list(joined)), expected)

    def test_first_message_of_a_session_that_never_starts_here_is_let_go(self):
        for number in range(3 * auto.MAX_SESSIONS):
            auto.pre_turn(session_id=f'cron {number}', conversation_history=[{'role': 'user', 'message_uid': 'this'}])
        self.assertLessEqual(len(auto._turn_state.first), auto.MAX_SESSIONS)
        self.begin('session')
        self.assertEqual(self.replied('sync', 'session', list(self.rows(('steer', OPT_OUT)))), ['user_opt_out'])
        self.assertNotIn('session', auto._turn_state.first, 'It must not count for the next turn')
        self.begin('skipped')
        auto.pre_turn(session_id='skipped', conversation_history=[{'role': 'user', 'message_uid': 'this'}])
        self.turn.start('skipped', True)
        self.assertNotIn('skipped', auto._turn_state.first)

    def test_opt_out_survives_the_compression_that_gives_the_session_another_name(self):
        self.begin('session')
        self.turn.overhear(list(self.rows(('steer', OPT_OUT))))
        summary = [{'role': 'user', 'content': 'A summary of the turn so far.'}]
        self.assertEqual(self.replied('post_turn', 'its next part', summary), [])
        self.assertEqual(self.replied('sync', 'its next part', summary), ['user_opt_out'])
        self.assertFalse(self.turn.outbox.path.exists())

    def test_titles_of_the_pages_shown_in_this_turn_are_found_after_an_interruption(self):
        """Else a finding that only repeats one of them would count as an observation."""
        self.turn.source_titles = lambda _session, user: (FINDING,) if user == SUBSTANTIAL else ()
        for hook in ('post_turn', 'sync'):
            with self.subTest(hook=hook):
                self.turn.start(hook, False, user=SUBSTANTIAL)
                user = SUBSTANTIAL + '\n\nUser correction during the turn: Please keep it brief.'
                self.assertEqual(self.replied(hook, hook, list(self.rows(('redirect', 'Please keep it brief.'))), user=user), ['echo_skip'])

    def test_opt_out_during_the_turn_survives_the_compression_of_the_transcript(self):
        ask = Mock(return_value=candidate())
        self.begin('session')
        self.turn.overhear(list(self.rows(('steer', OPT_OUT))))
        self.turn.overhear([{'role': 'user', 'content': 'A summary of the turn so far.'}])
        auto.post_turn(ask, session_id='session', user_message=SUBSTANTIAL, assistant_response='No marker', side_question_token='lease',
                       conversation_history=[{'role': 'user', 'content': 'A summary of the turn so far.'}])
        self.record.assert_called_once_with('auto_observe', 'skipped', 'user_opt_out')
        ask.assert_not_called()
        self.assertFalse(self.turn.outbox.path.exists())
        self.turn.start('session', False, user=SUBSTANTIAL)
        self.post(None, candidate())
        self.assertEqual(len(self.turn.outbox.unsaved()), 1, 'It was said about that turn, not about the next one')

    def test_answer_to_the_nudge_that_repeats_what_was_said_during_the_turn_is_no_finding(self):
        said = 'By the way, the synthetic index keeps its order after a restart, please go on.'
        for finding, expected in (('The synthetic index keeps its order after a restart.', 'echo_skip'),
                                  ('The synthetic index keeps its order after a restart', 'privacy_skip'), (FINDING, None)):
            with self.subTest(finding=finding):
                self.record.reset_mock()
                self.turn.start('session', False, user=SUBSTANTIAL)
                auto.post_turn(Mock(return_value=f'[obs]\nmeasured: {finding}\n[/obs]'), session_id='session', user_message=SUBSTANTIAL,
                               assistant_response='No marker', side_question_token='lease', conversation_history=list(self.rows(('steer', said))))
                self.assertEqual([call.args[2] for call in self.record.call_args_list], [expected] * bool(expected))
        self.assertEqual(len(self.turn.outbox.unsaved()), 1)

    def test_opt_out_with_no_queue_does_not_create_a_file(self):
        self.enabled = False
        self.turn.flush(self.create)
        self.assertFalse(self.turn.outbox.path.exists())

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

    def test_config_lock_is_held_for_each_enqueue_and_for_each_card_and_never_for_the_board_lookup(self):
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
        self.create.side_effect = lambda *_: self.assertEqual(calls, ['enter', 'exit', 'enter'])
        self.turn.flush(self.create)
        self.create.assert_called_once()
        self.assertEqual(calls, ['enter', 'exit'] * 2)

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

    def test_package_that_somebody_else_handed_over_meanwhile_is_not_delivered_again(self):
        self.turn.sync('first', SUBSTANTIAL, candidate())
        self.turn.sync('second', SUBSTANTIAL, candidate())
        self.create.side_effect = lambda *_: [self.turn.outbox.handed_over(key, self.board) for key, *_ in self.turn.outbox.unsaved()]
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
                                 permit=Mock(side_effect=auto.ObservationError('veto')))
        self.assertEqual(creator.call_args.kwargs, {'title': auto.TITLE, 'body': 'approved body', 'assignee': 'brain',
                                                   'workspace_kind': 'scratch', 'idempotency_key': 'key'})
        creator.assert_called_once()
