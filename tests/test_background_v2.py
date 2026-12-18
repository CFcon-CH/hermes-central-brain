from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from central_brain import observation_runtime


class BackgroundV2Tests(unittest.TestCase):
    def test_latched_connection_is_visible_to_a_separate_worker_until_setup_rotates_generation(self):
        with TemporaryDirectory() as folder:
            home = Path(folder)
            first = observation_runtime.Journal(home)
            second = observation_runtime.Journal(home)
            self.assertFalse(second.suspended('generation-a'))
            first.suspend('generation-a')
            self.assertTrue(second.suspended('generation-a'))
            self.assertFalse(second.suspended('generation-b'))

    def test_automatic_capture_uses_sanitized_marker_without_user_nonce(self):
        user = 'Verify the service deployment.'
        reply = 'Central Brain observation: A deployment uses the dedicated service process.'
        valid = observation_runtime.automatic_capture('primary', 'session', user, reply, None)
        self.assertIsNotNone(valid)
        self.assertEqual(valid, observation_runtime.automatic_capture('primary', 'session', user, reply, None))
        self.assertIsNone(observation_runtime.automatic_capture('primary', 'session', '[private] ' + user, reply, None))
        self.assertIsNone(observation_runtime.automatic_capture('primary', 'session', user, reply, {'is_bot': True}))
        self.assertIsNone(observation_runtime.automatic_capture('primary', 'session', 'warum leap?', reply, None))
