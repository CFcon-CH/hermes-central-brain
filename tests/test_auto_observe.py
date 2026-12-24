from tempfile import TemporaryDirectory
from pathlib import Path
import sqlite3
from contextlib import closing
import unittest
from unittest.mock import patch

from central_brain import auto_observe


SUBSTANTIAL = 'What did the repeated verification of the reference implementation establish? Unmarked private codename Velvet Umbrella.'
FINDING = 'Repeated verification gave the same result.'


def candidate(text=FINDING):
    return f'[obs]\nmeasured: {text}\n[/obs]'


class AutoObserveTest(unittest.TestCase):
    def test_only_explicit_final_brief_leaves_transient_turn(self):
        for user, reply, reason, findings in (
            (SUBSTANTIAL, f'Answer mentions Velvet Umbrella.\n\n{candidate()}', None, (('measured', FINDING),)),
            (SUBSTANTIAL, 'Answer mentions Velvet Umbrella.', 'brief_missing', ()),
            (SUBSTANTIAL, None, 'brief_missing', ()),
            (SUBSTANTIAL, 'x' * 32769, 'brief_missing', ()),
            (SUBSTANTIAL, '[obs: none - no durable fact]', 'no_finding', ()),
            (SUBSTANTIAL, candidate('The password is now available.'), 'privacy_skip', ()),
            (SUBSTANTIAL, candidate('Never search the release documentation.'), 'privacy_skip', ()),
            (SUBSTANTIAL, candidate('The local file lives at /var/log/example.'), 'privacy_skip', ()),
            (SUBSTANTIAL, candidate('A tiny item.'), 'privacy_skip', ()),
            (FINDING, candidate(), 'privacy_skip', ()),
            (SUBSTANTIAL, candidate() + '\n' + candidate(), 'brief_invalid', ()),
            (SUBSTANTIAL, candidate() + '\nordinary trailing prose', 'brief_invalid', ()),
            (SUBSTANTIAL, '[obs: yes]\nmeasured: ' + FINDING + '\n[/obs]', 'brief_invalid', ()),
            (SUBSTANTIAL, '[obs]\nmeasured: ' + FINDING + '\n[/obs extra]', 'brief_invalid', ()),
            (SUBSTANTIAL, '[obs]\n[/obs]', 'brief_invalid', ()),
            (SUBSTANTIAL, '[obs]\nother: ' + FINDING + '\n[/obs]', 'brief_invalid', ()),
            ('Thanks!', candidate(), 'trivial_turn', ()),
            ('Thank you so much for all your help today.', candidate(), 'trivial_turn', ()),
            ('/synthetic commands must never produce a durable observation', candidate(), 'trivial_turn', ()),
            ('Review the database performance after migration.', candidate(), None, (('measured', FINDING),)),
            ('The password: synthetic.', candidate(), 'privacy_skip', ()),
            ('Please review the migration but do not save these results.', candidate(), 'user_opt_out', ()),
            (None, candidate(), 'privacy_skip', ()),
        ):
            with self.subTest(reason=reason, reply=str(reply)[:60]):
                self.assertEqual(auto_observe.admit(user, reply), (reason, findings))

    def test_token_echoes_are_dropped_without_discarding_independent_findings(self):
        original = 'Compiler cache invalidation restored predictable builds.'
        echo = 'Predictable builds restored by compiler cache invalidation.'
        other = 'The separate audit measured zero retries.'
        mixed = candidate(echo).replace('[/obs]', f'relayed: {other}\n[/obs]')
        self.assertEqual(auto_observe.admit(original, candidate(echo)), ('echo_skip', ()))
        self.assertEqual(auto_observe.admit(SUBSTANTIAL, mixed, (original,)), (None, (('relayed', other),)))
        self.assertEqual(auto_observe.admit(SUBSTANTIAL, candidate(echo)), (None, (('measured', echo),)))

    def test_rejects_unadmitted_text_at_persistence_boundary(self):
        with TemporaryDirectory() as root:
            outbox = auto_observe.Outbox(Path(root))
            self.assertFalse(outbox.enqueue('binding', 'session', ()))
            self.assertFalse(outbox.enqueue('binding', 'session', (('unknown', FINDING),)))
            self.assertFalse(outbox.enqueue('binding', 'session', (('relayed', 'The password is available.'),)))
            self.assertFalse(outbox.path.exists())

    def test_acknowledged_rows_do_not_starve_pending_capacity(self):
        with TemporaryDirectory() as root, patch.object(auto_observe, 'MAX_PENDING', 1):
            outbox = auto_observe.Outbox(Path(root))
            first = (('measured', FINDING),)
            later = (('relayed', 'The later verification had independent results.'),)
            self.assertTrue(outbox.enqueue('scope', 'session', first))
            self.assertFalse(outbox.enqueue('scope', 'session', later))
            self.assertEqual(len(outbox.unsaved()), 1, 'The new one is refused, the accepted one stays')
            self.assertEqual(outbox.flush('scope', {}.setdefault, 'board'), 1)
            self.assertTrue(outbox.enqueue('scope', 'session', later))

    def test_retry_after_external_commit_does_not_recreate_package(self):
        with TemporaryDirectory() as root:
            outbox = auto_observe.Outbox(Path(root))
            _, findings = auto_observe.admit(SUBSTANTIAL, candidate())
            self.assertTrue(outbox.enqueue('scope-a', 'session-a', findings))
            self.assertFalse(outbox.enqueue('scope-a', 'session-a', findings))
            cards = {}

            def create_then_disconnect(key, body):
                cards.setdefault(key, body)
                raise OSError('synthetic failure after commit')

            with self.assertRaises(OSError):
                outbox.flush('scope-a', create_then_disconnect, 'board')
            self.assertEqual(outbox.flush('scope-b', cards.setdefault, 'board'), 0)
            self.assertEqual(auto_observe.Outbox(Path(root)).flush('scope-a', cards.setdefault, 'board'), 1)
            self.assertEqual(outbox.flush('scope-a', cards.setdefault, 'board'), 0)
            self.assertFalse(outbox.enqueue('scope-a', 'session-a', findings))
            self.assertEqual(len(cards), 1)
            body = next(iter(cards.values()))
            self.assertIn(FINDING, body)
            self.assertNotIn('Velvet Umbrella', body)
            self.assertNotIn(b'Velvet Umbrella', outbox.path.read_bytes())

    def test_unscoped_preview_rows_are_not_routed_by_a_session_and_nothing_goes_with_age(self):
        with TemporaryDirectory() as root:
            outbox = auto_observe.Outbox(Path(root))
            with closing(sqlite3.connect(outbox.path)) as db, db:
                db.execute('CREATE TABLE packages (key TEXT PRIMARY KEY, session TEXT NOT NULL, created REAL NOT NULL, payload TEXT)')
                db.execute('INSERT INTO packages VALUES (?, ?, ?, ?)', ('old', 'session-digest', 100, '{}'))
            with patch.object(auto_observe.time, 'time', return_value=101):
                self.assertTrue(outbox.enqueue('scope', 'session', (('measured', FINDING),)))
                self.assertEqual(outbox.flush('scope', {}.setdefault, 'board'), 1)
            with closing(sqlite3.connect(outbox.path)) as db:
                self.assertEqual(db.execute('SELECT payload FROM packages WHERE key=?', ('old',)).fetchone(), ('{}',))
            with patch.object(auto_observe.time, 'time', return_value=10**9):
                self.assertEqual(outbox.flush('scope', {}.setdefault, 'board'), 0)
                self.assertTrue(outbox.enqueue('scope', 'session', (('measured', 'Another finding, many years later.'),)))
            self.assertEqual([(key == 'old', board) for key, _, _, board, _ in outbox.unsaved()], [(True, None), (False, 'board'), (False, None)])
