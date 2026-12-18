"""Queue an Auto-Observe package under the config lock of the Hermes Agent that is installed.

Runs only where Hermes Agent is importable (a local install, for example with its Python and
PYTHONPATH set to the agent payload). Elsewhere it is skipped with the import error as reason.
"""
from contextlib import ExitStack
from functools import partial
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FINDINGS = (('measured', 'Repeated verification gave the same result.'),)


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

        outbox = Outbox(self.home, None)
        return outbox.enqueue('scope', 'session', FINDINGS, guard=partial(config_edit_lock, timeout=1.0))

    def test_enqueue_takes_the_host_config_lock(self):
        self.assertIs(self.enqueue(), True)

    def test_enqueue_reenters_a_config_lock_the_host_already_holds(self):
        from hermes_cli.config import _CONFIG_LOCK, _path_write_lock, get_config_path

        self.assertEqual(get_config_path(), self.home / 'config.yaml')
        # Without the host's reentrancy holder this nested acquisition times out.
        with _CONFIG_LOCK, _path_write_lock(get_config_path(), 'config'):
            self.assertIs(self.enqueue(), True)


if __name__ == '__main__':
    unittest.main()
