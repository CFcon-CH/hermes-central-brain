"""Exercise atomic writes and bounded recovery of the profile activity mirror."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from central_brain import activity


class ActivityMirrorTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.key = uuid4().hex
        self.path = self.home / 'central-brain' / 'activity.json'

    def test_replace_publishes_complete_json_and_failed_replace_preserves_previous_history(self):
        activity.attach(self.home, self.key)
        before = self.path.read_bytes()
        replace = Path.replace

        def inspect(temp, target):
            self.assertEqual(target, self.path)
            self.assertEqual(temp.parent, target.parent)
            self.assertEqual(target.read_bytes(), before)
            self.assertEqual(json.loads(temp.read_bytes())['writes'], activity_rows)
            raise PermissionError('fixture error')

        activity_rows = [{'time': '2026-12-16T00:00:00Z', 'source': 'mirror', 'result': 'skipped', 'reason': 'privacy_skip'}]
        with (patch.object(Path, 'replace', autospec=True, side_effect=inspect),
              patch.object(activity, '_timestamp', return_value=activity_rows[0]['time']),
              self.assertLogs(level='WARNING') as logged):
            activity.write(self.home, self.key, 'https://example.com', 'mirror', 'skipped', 'privacy_skip')
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertNotIn('fixture error', str(logged.output))
        with patch.object(Path, 'replace', autospec=True, side_effect=replace) as replaced:
            activity.attach(self.home, self.key)
        replaced.assert_called_once()
        self.assertEqual(json.loads(self.path.read_bytes())['writes'], activity_rows)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_reattach_restores_matching_history_and_preserves_the_limit(self):
        activity.attach(self.home, self.key)
        for _ in range(activity.LIMIT + 1):
            activity.write(self.home, self.key, 'https://example.com', 'mirror', 'skipped', 'privacy_skip')
        saved = activity.snapshot(self.key)
        self.assertEqual(len(saved['writes']), activity.LIMIT)
        with patch.object(activity._registry, 'bindings', activity.OrderedDict()):
            activity.attach(self.home, self.key)
            self.assertEqual(activity.snapshot(self.key), saved)
            activity.attach(self.home, 'different-binding')
            self.assertEqual(activity.read_mirror(self.home, 'different-binding'),
                             {'status': 'available', 'recalls': [], 'writes': []})
