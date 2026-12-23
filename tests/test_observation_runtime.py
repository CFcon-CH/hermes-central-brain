import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from central_brain.contracts import SearchResult, SearchState
from test_writer import BRIEF, CFG, FOUND, RELATED, SCOPE, TURN, deadline, model



def searching(*hits, state=None):
    result = SearchResult(state or (SearchState.HITS if hits else SearchState.VERIFIED_EMPTY), hits,
                          reason='timeout' if state == SearchState.UNAVAILABLE else None)
    return Mock(search=Mock(return_value=result))


class ObservationRuntimeTests(unittest.TestCase):
    def test_unpersisted_hold_stops_other_workers_only_in_the_failed_generation(self):
        from central_brain.observation_runtime import Journal
        from central_brain.observation_writer import ObservationError
        with TemporaryDirectory(dir=Path.cwd()) as directory:
            first, peer = Journal(Path(directory)), Journal(Path(directory))
            with (patch.object(first, 'transaction', side_effect=ObservationError('publication_journal_unavailable')),
                  self.assertRaises(ObservationError)):
                first.suspend('old')
            self.assertTrue(peer.suspended('old'))
            self.assertFalse(peer.suspended('new'))
            first.suspend('old')
            self.assertTrue(peer.suspended('old'))

    def run_observation(self, complete, publish, *, search=None, is_current=lambda: True, turn=TURN):
        from central_brain.observation_runtime import run_observation
        return run_observation(CFG, SCOPE, turn, complete, publish, search=search or searching(),
                               is_current=is_current, deadline=deadline())


    def test_zero_findings_skips_publisher_factory(self):
        publish, search = Mock(), searching()
        self.assertIsNone(self.run_observation(model({'findings': []}), publish, search=search))
        publish.assert_not_called()
        search.search.assert_called_once_with(SCOPE, BRIEF, limit=3, deadline=search.search.call_args.kwargs['deadline'])

    def test_search_runs_before_writing_and_failure_is_unknown_not_empty(self):
        from central_brain.observation_writer import ObservationError
        complete = model({'findings': []})
        for reason, diagnostic in ((None, 'related_search_unavailable'), ('timeout', 'related_search_unavailable: timeout')):
            search = Mock(search=Mock(return_value=SearchResult(SearchState.UNAVAILABLE, reason=reason)))
            publisher = Mock()
            with self.subTest(reason=reason), self.assertRaisesRegex(ObservationError, f'^{diagnostic}$'):
                self.run_observation(complete, publisher, search=search)
            publisher.assert_not_called()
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
        from central_brain.observation_runtime import run_observation
        from central_brain.publisher_v2 import Publisher
        from test_publisher_v2 import FakePublisherClient, PublisherV2Tests
        api = PublisherV2Tests()
        api.setUp()
        config = replace(api.config, writer=CFG.writer)
        publisher = Publisher(config, api.scope, FakePublisherClient(api.dispatch, alias='example'), reserve=lambda *args: True)
        for replay in (False, True):
            receipt = run_observation(config, api.scope, replace(TURN, scope=api.scope), model(FOUND),
                                      lambda: publisher, search=searching(), is_current=lambda: True, deadline=deadline())
            self.assertEqual((receipt.page_id, receipt.duplicate), ('12', replay))

    def test_replay_keys_separate_instances_and_turns(self):
        from central_brain.observation_runtime import ObservationWriter, publication_key
        finding, = ObservationWriter(CFG, SCOPE, model(FOUND)).extract(TURN, deadline=deadline())
        brief = finding.observation
        key = publication_key(TURN, brief)
        self.assertEqual(key, publication_key(TURN, brief))
        self.assertNotEqual(key, publication_key(replace(TURN, instance_id='other-instance'), brief))
        self.assertNotEqual(key, publication_key(replace(TURN, turn_id='other-turn'), brief))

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

    def test_failed_current_check_never_searches(self):
        from central_brain.observation_writer import ObservationError
        search = searching()
        with self.assertRaises(ObservationError):
            self.run_observation(model(FOUND), Mock(), search=search, is_current=lambda: False)
        search.search.assert_not_called()

    def test_explicit_evidence_events_admit_only_safe_briefs(self):
        from central_brain.observation_runtime import automatic_capture
        for verb, action in (('withdrawn', 'withdrawn'), ('reconfirmed', 'reconfirmed')):
            with self.subTest(verb=verb):
                prefix = f'Central Brain evidence {verb}: '
                message = prefix + BRIEF
                row = {'role': 'user', 'content': message, 'message_uid': uuid4().hex}
                captured = automatic_capture('primary', 'session', message, None, {'is_bot': False}, messages=[row])
                self.assertIsNotNone(captured)
                self.assertEqual(captured[1:3], (BRIEF, action))
                private = prefix + 'user@example.invalid'
                self.assertIsNone(automatic_capture('primary', 'session', private, None, None,
                                                    messages=[row | {'content': private}]))

    def test_lifecycle_admission_requires_identity_of_the_originating_user_row(self):
        from central_brain.observation_runtime import automatic_capture
        directive = 'Central Brain evidence reconfirmed: ' + BRIEF
        row = {'role': 'user', 'content': directive, 'message_uid': uuid4().hex}
        steer = row | {'display_kind': 'steer', 'message_uid': uuid4().hex}
        unrelated = row | {'content': 'An unrelated user turn.'}
        for messages in (None, [None], [row | {'message_uid': None}], [row | {'message_uid': 'a' * 31}],
                         [row, unrelated], [row, row | {'message_uid': None}], [steer], [row, unrelated, steer]):
            with self.subTest(messages=messages):
                self.assertIsNone(automatic_capture('primary', 'session', directive, 'Completed.', None, messages=messages))

    def test_invalid_journal_is_not_silently_reset(self):
        from central_brain.observation_runtime import Journal
        from central_brain.observation_writer import ObservationError
        with TemporaryDirectory(dir=Path.cwd()) as tmp:
            home = Path(tmp)
            path = home / 'central-brain-publications.sqlite3'
            path.write_bytes(b'invalid sqlite data')
            journal = Journal(home)
            for action in (lambda: journal.reserve('c' * 64, deadline()), lambda: journal.suspended('generation')):
                with self.assertRaisesRegex(ObservationError, 'publication_journal_unavailable'):
                    action()
            self.assertEqual(path.read_bytes(), b'invalid sqlite data')
