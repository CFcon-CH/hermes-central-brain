"""Queue an Auto-Observe package and create its card under the config lock of the Hermes Agent that is installed.

Runs only where Hermes Agent is importable (a local install, for example with its Python and
PYTHONPATH set to the agent payload). Elsewhere it is skipped with the import error as reason.
"""
from contextlib import ExitStack, closing
from functools import partial
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FINDINGS = (('measured', 'Repeated verification gave the same result.'),)
# Another process that wants to change the settings of the same profile. It says when it asks and when it was allowed to.
OTHER = '''
from pathlib import Path
import sys
from central_brain.profile_setup import config_edit_lock
print('asks', flush=True)
with config_edit_lock(Path(sys.argv[1])):
    print('allowed', flush=True)
    sys.stdin.readline()
'''


class RealHermesConfigLockTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, {'HERMES_HOME': str(home)}))
        try:
            from hermes_cli import config, config_backend  # noqa: F401
        except ImportError as error:
            self.skipTest(f'Hermes Agent is not importable here: {error}')
        self.home = home
        (home / 'config.yaml').write_text('memory: {}\n', encoding='utf-8')

    def enqueue(self):
        from central_brain.auto_observe import Outbox
        from central_brain.profile_setup import config_edit_lock

        outbox = Outbox(self.home)
        return outbox.enqueue('scope', 'session', FINDINGS, guard=partial(config_edit_lock, timeout=1.0))

    def test_enqueue_takes_the_host_config_lock(self):
        self.assertIs(self.enqueue(), True)

    def test_enqueue_reenters_a_config_lock_the_host_already_holds(self):
        from hermes_cli import config_backend
        from hermes_cli.config import _CONFIG_LOCK, _path_write_lock, get_config_path

        if not hasattr(config_backend, '_WRITE_LOCK_HOLDERS'):
            self.skipTest('Hermes 1.0 keeps its holders elsewhere. There a nested lock times out, which nothing in the module needs')
        self.assertEqual(get_config_path(), self.home / 'config.yaml')
        # Without the host's reentrancy holder this nested acquisition times out.
        with _CONFIG_LOCK, _path_write_lock(get_config_path(), 'config'):
            self.assertIs(self.enqueue(), True)

    def other(self):
        process = subprocess.Popen([sys.executable, '-B', '-c', OTHER, str(self.home)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                   env=os.environ | {'PYTHONPATH': os.pathsep.join(sys.path)})
        self.addCleanup(process.communicate, '\n', timeout=30)
        self.assertEqual(process.stdout.readline(), 'asks\n')
        return process

    def cards(self):
        from hermes_cli.kanban_db_connect import connect

        with closing(connect(self.home / 'kanban.db')) as db:
            return db.execute('SELECT count(*) FROM tasks').fetchone()[0]

    def test_other_process_changes_the_settings_only_after_the_commit_of_the_card(self):
        from central_brain.auto_observe import Outbox
        from central_brain.profile_setup import config_edit_lock
        from hermes_cli import kanban_db

        self.assertIs(self.enqueue(), True)
        outbox, create, said = Outbox(self.home), kanban_db.create_task, []
        (key, _, body, _, _), = outbox.unsaved()

        def meanwhile(db, **kwargs):
            listener.start()
            listener.join(3)
            self.assertEqual(said, [], 'It has to wait')
            return create(db, **kwargs)

        listener = Thread(target=lambda: said.append((self.other().stdout.readline(), self.cards())))

        with patch.object(kanban_db, 'create_task', meanwhile):
            outbox.place(key, body, self.home / 'kanban.db', guard=partial(config_edit_lock, self.home, timeout=1.0), allowed=lambda: True)
        listener.join(30)
        self.assertEqual(said, [('allowed\n', 1)])

    def test_no_card_while_another_process_changes_the_settings(self):
        from central_brain.auto_observe import Outbox
        from central_brain.profile_setup import config_edit_lock

        self.assertIs(self.enqueue(), True)
        outbox = Outbox(self.home)
        (key, _, body, _, _), = outbox.unsaved()
        self.assertEqual(self.other().stdout.readline(), 'allowed\n')
        with self.assertRaises(TimeoutError):
            outbox.place(key, body, self.home / 'kanban.db', guard=partial(config_edit_lock, self.home, timeout=1.0), allowed=lambda: True)
        self.assertEqual((self.cards(), len(outbox.unsaved())), (0, 1))


if __name__ == '__main__':
    unittest.main()
