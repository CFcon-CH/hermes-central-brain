import json
import sqlite3
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from central_brain.contracts import SearchResult, SearchState
from test_writer import BRIEF, CFG, FOUND, RELATED, SCOPE, TURN, deadline, model
from test_publisher import FINDING, FakeConfluence

CAPTURE = 'Central Brain capture: 671a62e4-9c44-4c10-b8a3-d2397f36dc64'
REPLY = 'Unrelated other data\nCentral Brain observation: ' + BRIEF


def searching(*hits, state=None):
    result = SearchResult(state or (SearchState.HITS if hits else SearchState.VERIFIED_EMPTY), hits,
                          reason='timeout' if state == SearchState.UNAVAILABLE else None)
    return Mock(search=Mock(return_value=result))


class ObservationRuntimeTests(unittest.TestCase):
    def run_observation(self, complete, publish, *, search=None, is_current=lambda: True, turn=TURN):
        from central_brain.observation_runtime import run_observation
        return run_observation(CFG, SCOPE, turn, complete, publish, search=search or searching(),
                               is_current=is_current, deadline=deadline())

    def test_runtime_requires_primary_human_admission_and_transmits_only_brief(self):
        from central_brain.observation_runtime import capture
        for author, context, user in (({'is_bot': True}, 'primary', CAPTURE), (None, 'subagent', CAPTURE),
                                      (None, 'primary', 'regular turn'), (None, 'cron', CAPTURE)):
            self.assertIsNone(capture(context, user, REPLY, author))
        self.assertEqual(capture('primary', CAPTURE + '\nOther private text', REPLY, None),
                         (CAPTURE.split()[-1], BRIEF))

    def test_zero_findings_skips_publisher_factory(self):
        publish, search = Mock(), searching()
        self.assertIsNone(self.run_observation(model({'findings': []}), publish, search=search))
        publish.assert_not_called()
        search.search.assert_called_once_with(SCOPE, BRIEF, limit=3, deadline=search.search.call_args.kwargs['deadline'])

    def test_search_runs_before_writing_and_failure_is_unknown_not_empty(self):
        from central_brain.observation_writer import ObservationError
        complete = model({'findings': []})
        with self.assertRaisesRegex(ObservationError, '^related_search_unavailable$'):
            self.run_observation(complete, Mock(), search=searching(state=SearchState.UNAVAILABLE))
        with self.assertRaisesRegex(ObservationError, '^privacy_skip$'):
            self.run_observation(complete, Mock(), search=searching(),
                                 turn=replace(TURN, sanitized_brief='Mail person@example.invalid now.'))
        complete.assert_not_called()
        self.run_observation(complete, Mock(), search=searching(RELATED))
        sent = json.loads(complete.call_args.kwargs['messages'][-1]['content'])
        self.assertEqual(sent['related_pages'], [{'id': '41', 'title': RELATED.title}])

    def test_revoked_opt_in_stops_before_publish(self):
        from central_brain.observation_writer import ObservationError
        publish = Mock()
        with self.assertRaises(ObservationError):
            self.run_observation(model(FOUND), publish, is_current=Mock(side_effect=[True, False]))
        publish.assert_not_called()

    def test_replay_and_later_turn_reuse_the_same_verified_page(self):
        from central_brain.observation_publisher import ObservationPublisher
        api = FakeConfluence()
        complete = model({'findings': [{'quote': BRIEF, 'node': 'Operations', 'related_page_ids': ['41']}]})
        publisher = ObservationPublisher(CFG, SCOPE, ('pub@example.invalid', 'fixture-pub'), 'fixture-read', api)

        def run(turn):
            return self.run_observation(complete, lambda: publisher, search=searching(RELATED), turn=turn)

        first = run(TURN)
        self.assertFalse(first.duplicate)
        self.assertIn('pageId=41', api.pages[first.page_id]['body']['atlas_doc_format']['value'])
        for turn in (TURN, replace(TURN, turn_id='bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb')):
            receipt = run(turn)
            self.assertEqual((receipt.page_id, receipt.duplicate), (first.page_id, True))
        self.assertEqual(len(api.pages), 1)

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

    def test_ledger_records_one_deletion_request_per_page(self):
        from central_brain.observation_runtime import Journal
        with TemporaryDirectory(dir=Path.cwd()) as tmp:
            journal = Journal(Path(tmp))
            self.assertTrue(journal.request_deletion('90', 'body_readback_mismatch', True, deadline()))
            self.assertFalse(journal.request_deletion('90', 'label_readback_mismatch', False, deadline()))
            self.assertTrue(journal.request_deletion('91', 'label_readback_mismatch', False, deadline()))
            with closing(sqlite3.connect(Path(tmp) / 'central-brain-publications.sqlite3')) as db:
                rows = db.execute('SELECT * FROM deletion_request ORDER BY page_id').fetchall()
            self.assertEqual(rows, [('90', 'body_readback_mismatch', 'verified'),
                                    ('91', 'label_readback_mismatch', 'failed')])
