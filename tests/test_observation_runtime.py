import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from test_writer import BRIEF, CFG, SCOPE, TURN, deadline, model
from test_publisher import FINDING, FakeConfluence

CAPTURE = 'Central Brain capture: 671a62e4-9c44-4c10-b8a3-d2397f36dc64'
REPLY = 'Unrelated other data\nCentral Brain observation: ' + BRIEF


class ObservationRuntimeTests(unittest.TestCase):
    def test_runtime_requires_primary_human_admission_and_transmits_only_brief(self):
        from central_brain.observation_runtime import capture
        for author, context, user in (({'is_bot': True}, 'primary', CAPTURE), (None, 'subagent', CAPTURE),
                                      (None, 'primary', 'regular turn'), (None, 'cron', CAPTURE)):
            self.assertIsNone(capture(context, user, REPLY, author))
        self.assertEqual(capture('primary', CAPTURE + '\nOther private text', REPLY, None),
                         (CAPTURE.split()[-1], BRIEF))

    def test_zero_findings_skips_publisher_factory(self):
        from central_brain.observation_runtime import run_observation
        publish = Mock()
        self.assertIsNone(run_observation(CFG, SCOPE, TURN, model({'findings': []}), publish,
                                         is_current=lambda: True, deadline=deadline()))
        publish.assert_not_called()

    def test_revoked_opt_in_stops_before_publish(self):
        from central_brain.observation_runtime import run_observation
        from central_brain.observation_writer import ObservationError
        publish = Mock()
        with self.assertRaises(ObservationError):
            run_observation(CFG, SCOPE, TURN, model({'findings': [{'quote': BRIEF}]}), publish,
                            is_current=Mock(side_effect=[True, False]), deadline=deadline())
        publish.assert_not_called()

    def test_writer_to_publisher_replay_uses_same_verified_page(self):
        from central_brain.observation_runtime import run_observation
        from central_brain.observation_publisher import ObservationPublisher
        api = FakeConfluence()
        complete = model({'findings': [{'quote': BRIEF}]})
        publisher = ObservationPublisher(CFG, SCOPE, ('pub@example.invalid', 'fixture-pub'), 'fixture-read', api)

        def run(turn):
            return run_observation(CFG, SCOPE, turn, complete, lambda: publisher,
                                   is_current=lambda: True, deadline=deadline())

        first = run(TURN)
        self.assertIsNotNone(first)
        replay = run(TURN)
        self.assertEqual(replay, first)
        self.assertEqual(len(api.pages), 1)
        self.assertNotEqual(first.page_id, run(replace(TURN, turn_id='another')).page_id)
        self.assertEqual(len(api.pages), 2)

    def test_replay_keys_separate_instances_and_turns(self):
        from central_brain.observation_runtime import publication_key
        key = publication_key(TURN, FINDING)
        self.assertEqual(key, publication_key(TURN, FINDING))
        self.assertNotEqual(key, publication_key(replace(TURN, instance_id='other-instance'), FINDING))
        self.assertNotEqual(key, publication_key(replace(TURN, turn_id='other-turn'), FINDING))

    def test_ledger_reserves_at_most_once_across_workers_and_recovers_instance(self):
        from central_brain.observation_runtime import Journal
        with TemporaryDirectory(dir=Path.cwd()) as tmp:
            p = Path(tmp)
            first, second = Journal(p), Journal(p)
            key = 'c' * 64
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda journal: journal.reserve(key, deadline()), (first, second)))
            self.assertEqual(sorted(results), [False, True])
            self.assertEqual(first.instance_id(deadline()), second.instance_id(deadline()))
            self.assertFalse(Journal(p).reserve(key, deadline()))
