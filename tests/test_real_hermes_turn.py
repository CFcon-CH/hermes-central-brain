"""To which reply does an opt-out belong? With the rows that the Hermes Agent that is installed writes itself.

Runs only where Hermes Agent is importable, like test_real_hermes_lock.py. Hermes 1.1 gives each turn a token, 1.0 does not.
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ASK = 'Please report whether the synthetic cache fixture held after restart.'
REPLY = '[obs]\nmeasured: The synthetic queue retained pending item {} after restart.\n[/obs]'
OPT_OUT, CALM = 'Bitte nichts davon speichern.', 'Please keep the response brief.'


class RealHermesTurnTest(unittest.TestCase):
    def setUp(self):
        try:
            from agent import conversation_loop, message_metadata, prompt_builder
        except ImportError as error:
            self.skipTest(f'Hermes Agent is not importable here: {error}')
        self.loop, self.metadata, self.prompt = conversation_loop, message_metadata, prompt_builder
        from central_brain import auto_observe

        self.auto = auto_observe
        self.agent = SimpleNamespace(_strip_think_blocks=lambda text: text, _current_streamed_assistant_text='Half a reply.')
        self.rows, self.told, self.number = [], [], 0
        self.chat = auto_observe.Collection(Path(self.enterContext(TemporaryDirectory())), 'fixture', lambda: True,
                                            lambda *entry: self.told.append(entry[2]), board=lambda: 'board')

    def turn(self, *said, finished=True, hook='sync'):
        """One turn in the order of the host: a new token, the hook at its start, the message, and what is said meanwhile."""
        self.number += 1
        session, user = f'session {self.number}', ASK
        if hasattr(self.metadata, 'begin_turn_token'):
            self.metadata.begin_turn_token(self.agent)
        self.chat.start(session, False, user=ASK)
        self.metadata.append_message(self.rows, {'role': 'user', 'content': f'[Fri 2026-12-25 15:00] {ASK}\n\n[Note: a notice of the host.]'})
        for kind, text in said:
            self.metadata.append_message(self.rows, {'role': 'tool', 'content': 'Done.', 'tool_call_id': 'call'})
            if kind == 'steer':
                row = self.prompt.steer_user_row(text)
                self.rows.append(self.metadata.tag_turn_row(row) if hasattr(self.metadata, 'tag_turn_row') else row)
            else:
                self.loop._apply_active_turn_redirect(self.agent, self.rows, text)
                user += f'\n\nUser correction during the turn: {text}'
        self.told.clear()
        if not finished:
            return None
        reply = REPLY.format(self.number)
        self.metadata.append_message(self.rows, {'role': 'assistant', 'content': reply})
        if hook == 'sync':
            self.chat.sync(session, user, reply, list(self.rows))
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

    def test_chat_loaded_from_the_store_has_no_tokens_any_more(self):
        self.assertEqual(self.turn(('steer', OPT_OUT)), ['user_opt_out'])
        for row in self.rows:
            row.pop('_turn_token', None)
            row.setdefault('timestamp', self.rows[0]['timestamp'])  # The store gives every row a time.
        self.assertEqual(self.turn(('redirect', CALM)), ['accepted'])
        self.assertEqual(self.turn(('redirect', OPT_OUT)), ['user_opt_out'])


if __name__ == '__main__':
    unittest.main()
