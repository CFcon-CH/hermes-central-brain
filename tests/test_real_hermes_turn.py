"""To which reply does an opt-out belong? With the rows that the Hermes Agent that is installed writes itself.

Runs only where Hermes Agent is importable, like test_real_hermes_lock.py. Hermes 1.0.8 and later give each turn a token, earlier
ones do not. There the message that starts the turn is known by its ID, which Hermes shows to the ``pre_llm_call`` hook.
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ASK = 'Please report whether the synthetic cache fixture held after restart.'
REPLY = '[obs]\nmeasured: The synthetic queue retained pending item {} after restart.\n[/obs]'
OPT_OUT, CALM = 'Bitte nichts davon speichern.', 'Please keep the response brief.'
MINUTE, DAY = 60, 24 * 3600


class RealHermesTurnTest(unittest.TestCase):
    def setUp(self):
        try:
            from agent import conversation_loop, message_metadata, prompt_builder, turn_context
            from agent.memory_manager import _redact_for_provider
            from session_rules import turns
        except ImportError as error:
            self.skipTest(f'Hermes Agent is not importable here: {error}')
        self.loop, self.metadata, self.prompt, self.context, self.rules = conversation_loop, message_metadata, prompt_builder, turn_context, turns
        self.handed_over = _redact_for_provider  # Copies without secrets, as a memory provider gets them.
        from central_brain import auto_observe

        self.auto = auto_observe
        self.now = 1900000000
        self.enterContext(patch.object(message_metadata, 'wall_time', lambda: self.now))
        self.enterContext(patch('time.time', lambda: self.now))
        self.enterContext(patch('hermes_cli.lifecycle.invoke_hook', self.hook))
        self.hook_runs = True
        self.rows, self.told, self.number = [], [], 0
        self.chat = auto_observe.Collection(Path(self.enterContext(TemporaryDirectory())), 'fixture', lambda: True,
                                            lambda *entry: self.told.append(entry[2]), board=lambda: 'board')

    def hook(self, name, *, session_id, conversation_history, **_more):
        self.assertEqual(name, 'pre_llm_call')
        return [self.auto.pre_turn(session_id=session_id, conversation_history=conversation_history)] if self.hook_runs else []

    def turn(self, *said, finished=True, hook='sync', jump=0):
        """One turn in the order of the host: a new token, the message, both hooks at its start, and what is said meanwhile.

        ``jump``: by how much somebody sets the clock right after the start.
        """
        self.number += 1
        self.now += MINUTE
        session, user = f'session {self.number}', ASK
        agent = SimpleNamespace(session_id=session, model='fixture', _strip_think_blocks=lambda text: text, _current_streamed_assistant_text='Half a reply.')
        if hasattr(self.metadata, 'begin_turn_token'):
            self.metadata.begin_turn_token(agent)
        text = f'[Fri 2026-12-25 15:00] {ASK}\n\n[Note: a notice of the host.]'
        row, _ = self.context._stage_turn_user_message(agent, text, None, None, None, None, None)
        self.metadata.append_message(self.rows, row)
        self.context._collect_pre_llm_call_context(agent, effective_task_id='task', turn_id='turn', original_user_message=ASK,
                                                   messages=self.rows, conversation_history=self.rows[:-1])
        self.chat.start(session, False, user=ASK)
        self.rules.repair_message_sequence(None, self.rows)  # As before each request.
        self.now += jump
        for kind, text in said:
            self.now += 1
            self.metadata.append_message(self.rows, {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': f'call{self.now}', 'type': 'function', 'function': {'name': 'fixture', 'arguments': '{}'}}]})
            self.metadata.append_message(self.rows, {'role': 'tool', 'content': 'Done.', 'tool_call_id': f'call{self.now}'})
            if kind == 'steer':
                row = self.prompt.steer_user_row(text)
                self.rows.append(self.metadata.tag_turn_row(row) if hasattr(self.metadata, 'tag_turn_row') else row)
            else:
                self.loop._apply_active_turn_redirect(agent, self.rows, text)
                user += f'\n\nUser correction during the turn: {text}'
        self.told.clear()
        if not finished:
            return None
        reply = REPLY.format(self.number)
        self.metadata.append_message(self.rows, {'role': 'assistant', 'content': reply})
        if hook == 'sync':
            self.chat.sync(session, user, reply, self.handed_over(list(self.rows)))
        else:
            self.auto.post_turn(None, session_id=session, user_message=user, assistant_response=reply, conversation_history=list(self.rows))
        return self.told + ['accepted'] * (f'pending item {self.number} ' in str(self.chat.outbox.unsaved()))

    def test_opt_out_belongs_to_the_one_reply_during_which_it_was_said(self):
        for hook in ('sync', 'post_turn'):
            with self.subTest(hook=hook):
                self.assertEqual(self.turn(('steer', OPT_OUT), hook=hook), ['user_opt_out'])
                self.assertEqual(self.turn(('redirect', CALM), hook=hook), ['accepted'], 'It was said about the reply before')
                self.assertEqual(self.turn(('steer', OPT_OUT), ('redirect', CALM), hook=hook), ['user_opt_out'], 'Its own one survives')
                self.assertEqual(self.turn(('steer', CALM), hook=hook), ['accepted'])
                self.assertEqual(self.turn(('redirect', OPT_OUT), hook=hook), ['user_opt_out'])
                self.turn(('steer', CALM), ('redirect', OPT_OUT), finished=False)
                self.assertEqual(self.turn(('redirect', CALM), hook=hook), ['accepted'], 'The reply before was broken off for good')

    def test_clock_that_is_set_during_the_reply_changes_nothing(self):
        """From the review: once it was set back, the search for the beginning of the reply ended before the opt-out."""
        for hook in ('sync', 'post_turn'):
            for jump in (0, -30, -400 * DAY, 30, 400 * DAY):
                for kind in ('steer', 'redirect'):
                    with self.subTest(hook=hook, jump=jump, kind=kind):
                        self.assertEqual(self.turn((kind, OPT_OUT), hook=hook, jump=jump), ['user_opt_out'])
                        self.assertEqual(self.turn(('redirect', CALM), hook=hook), ['accepted'], 'It was said about the reply before')
                        self.assertEqual(self.turn((kind, CALM), hook=hook, jump=jump), ['accepted'])

    def test_message_that_hermes_joins_with_an_unanswered_one_still_starts_the_reply(self):
        self.assertEqual(self.turn(('steer', OPT_OUT)), ['user_opt_out'])
        self.turn(finished=False)
        rows = len(self.rows)
        self.assertEqual(self.turn(('steer', CALM)), ['accepted'])
        self.assertEqual(len(self.rows), rows + 4, 'Hermes joined both messages')
        self.turn(finished=False)
        self.assertEqual(self.turn(('steer', OPT_OUT)), ['user_opt_out'])

    def test_chat_loaded_from_the_store_has_no_tokens_any_more(self):
        self.assertEqual(self.turn(('steer', OPT_OUT)), ['user_opt_out'])
        for row in self.rows:
            row.pop('_turn_token', None)
            row.setdefault('timestamp', self.rows[0]['timestamp'])  # The store gives every row a time.
        self.assertEqual(self.turn(('redirect', CALM)), ['accepted'])
        self.assertEqual(self.turn(('redirect', OPT_OUT)), ['user_opt_out'])

    def test_in_doubt_nothing_is_taken_from_the_reply_and_the_next_clear_one_counts_again(self):
        """Without a token and without the hook nobody can tell where the reply begins."""
        with_token = hasattr(self.metadata, 'begin_turn_token')
        for hook in ('sync', 'post_turn'):
            with self.subTest(hook=hook):
                self.assertEqual(self.turn(('steer', OPT_OUT), hook=hook), ['user_opt_out'])
                self.hook_runs = False
                self.assertEqual(self.turn(('steer', CALM), hook=hook), ['accepted'] if with_token else ['opt_out_unclear'])
                self.assertEqual(self.turn(('steer', OPT_OUT), hook=hook), ['user_opt_out'] if with_token else ['opt_out_unclear'])
                self.hook_runs = True
                self.assertEqual(self.turn(('steer', CALM), hook=hook), ['accepted'])


if __name__ == '__main__':
    unittest.main()
