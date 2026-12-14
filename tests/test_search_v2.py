import json
import time
import unittest
from dataclasses import replace
from threading import Event
from unittest.mock import Mock, patch

from central_brain.contracts import Candidate
from central_brain.search import BoundSearch, SearchFailure, strict_json
from central_brain.search_model import selections, gated_rank, snippet, text_filter
from central_brain.search_v2 import ConnectorSearch
from central_brain.transport import Confluence
from test_connector import reply, SITE
import test_publisher_v2 as publisher_fixtures


class SearchV2Tests(unittest.TestCase):
    def fixture(self):
        fixture = publisher_fixtures.PublisherV2Tests()
        fixture.setUp()
        fixture.publish()
        self.calls = []
        return fixture

    def query(self, fixture, *, ranker_answer='{"selections":[1]}', query='durable observation', overrides=None):
        def rank(_target, messages, _deadline):
            self.calls.append(json.loads(messages[-1]['content']))
            if isinstance(ranker_answer, Exception):
                raise ranker_answer
            return ranker_answer

        adapter = ConnectorSearch(fixture.config, fixture.scope, Confluence(fixture.dispatch, alias='example'), rank)
        kwargs = {'scope': fixture.scope, 'query': query, 'limit': 3, 'deadline': time.monotonic() + 5}
        return adapter.search(**(kwargs | (overrides or {})))

    def test_outdated_content_is_hidden_before_ranking_even_without_label(self):
        fixture = self.fixture()
        storage = fixture.known['body']['storage']
        storage['value'] = storage['value'].replace('Evidence state: assumed', 'Evidence state: outdated')
        result = self.query(fixture)
        self.assertEqual(result.state.value, 'verified_empty')
        self.assertEqual(self.calls, [])

    def test_reapplied_outdated_label_hides_explicitly_reconfirmed_page(self):
        fixture = self.fixture()
        fixture.publish(replace(fixture.finding, outdated=True))
        fixture.publish(replace(fixture.finding, reconfirmed=True))
        self.assertIn('outdated', fixture.labels)
        self.assertEqual(self.query(fixture).state.value, 'verified_empty')
        self.assertEqual(self.calls, [])
        fixture.labels.remove('outdated')  # An operator clears the withdrawal label.
        result = self.query(fixture)
        self.assertEqual([hit.page_id for hit in result.hits], ['12'])
        self.assertEqual(result.hits[0].evidence_label, 'evidence-assumed')
        fixture.labels.add('outdated')  # The connector cannot distinguish this application from the original.
        self.assertEqual(self.query(fixture).state.value, 'verified_empty')
        self.assertEqual(len(self.calls), 1)

    def test_outdated_label_hides_confirmations_without_proof_of_order(self):
        for state in ('assumed', 'confirmed', 'reconfirmed'):
            with self.subTest(state=state):
                fixture = self.fixture()
                storage = fixture.known['body']['storage']
                storage['value'] = storage['value'].replace('Evidence state: assumed', f'Evidence state: {state}')
                fixture.labels.add('outdated')
                self.assertEqual(self.query(fixture).state.value, 'verified_empty')
                self.assertEqual(self.calls, [])

    def test_ordinary_page_excerpt_is_sanitized_and_legacy_hidden_page_is_not_ranked(self):
        fixture = self.fixture()
        fixture.known['body']['storage']['value'] = '<p>Ordinary &amp; safe</p>'
        fixture.labels = {'evidence-assumed'}
        dispatch = fixture.dispatch

        def excerpt(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                row = {'content': fixture.known | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}},
                       'excerpt': '<b>Example</b> &amp; details'}
                return reply({'results': [row], 'start': 0, 'size': 1, 'totalSize': 1, '_links': {'base': SITE}})
            return dispatch(name, args, request_id)

        fixture.dispatch = excerpt
        result = self.query(fixture)
        self.assertEqual(result.hits[0].excerpt, 'Example & details')
        self.assertEqual(result.hits[0].evidence_label, 'evidence-assumed')
        fixture.labels.add('status-pending-deletion')
        self.assertEqual(self.query(fixture).state.value, 'verified_empty')
        self.assertEqual(len(self.calls), 1)

    def test_search_errors_are_not_empty_results(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch
        for search_payload, expected in (
            ({'_links': {'base': 'https://other.atlassian.net'}}, 'connection_needs_attention'),
            ({'results': None}, 'confluence_invalid_response'),
        ):
            def broken(name, args, request_id, payload=search_payload):
                if name.endswith('CQL_SEARCH'):
                    return reply({'_links': {'base': SITE}} | payload)
                return dispatch(name, args, request_id)

            with self.subTest(expected=expected):
                fixture.dispatch = broken
                self.assertEqual(self.query(fixture).reason, expected)
        self.assertEqual(self.calls, [])

    def test_search_rejects_empty_title_and_duplicate_results(self):
        fixture = self.fixture()
        fixture.known['title'] = ''
        self.assertEqual(self.query(fixture).reason, 'confluence_invalid_response')
        fixture.known['title'] = 'Known'
        dispatch = fixture.dispatch

        def duplicated(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                row = {'content': fixture.known | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}}}
                return reply({'results': [row, row], 'start': 0, 'size': 2, 'totalSize': 2, '_links': {'base': SITE}})
            return dispatch(name, args, request_id)

        fixture.dispatch = duplicated
        self.assertEqual(self.query(fixture).reason, 'confluence_invalid_response')
        self.assertEqual(self.calls, [])

    def test_search_validates_scope_query_deadline_and_model_before_io(self):
        fixture = self.fixture()
        fixture.calls.clear()
        for kwargs, expected in (
            ({'scope': replace(fixture.scope, space_id='2')}, 'scope_mismatch'),
            ({'limit': True}, 'invalid_search_request'),
            ({'deadline': -1}, 'timeout'),
            ({'query': '!!'}, 'invalid_search_request'),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(self.query(fixture, overrides=kwargs).reason, expected)
        fixture.config = replace(fixture.config, features=type(fixture.config.features)(), ranker=None, writer=None,
                                 target=replace(fixture.config.target, nodes={}))
        self.assertEqual(self.query(fixture).reason, 'ranker_not_configured')
        self.assertEqual(fixture.calls, [])

    def test_ranker_failure_is_classified_and_never_retried(self):
        fixture = self.fixture()
        class RateLimitError(RuntimeError):
            status_code = 429

        limited = RateLimitError('fixture failure')
        for error, code in ((limited, 'ranker_rate_limited'), (PermissionError(), 'ranker_not_authorized'),
                            (TimeoutError(), 'timeout'), (RuntimeError(), 'ranker_unavailable'),
                            (SearchFailure('ranker_route_mismatch'), 'ranker_route_mismatch')):
            with self.subTest(code=code):
                self.calls.clear()
                self.assertEqual(self.query(fixture, ranker_answer=error).reason, code)
                self.assertEqual(len(self.calls), 1)

    def test_incomplete_query_cannot_return_verified_empty(self):
        fixture = self.fixture()
        self.assertEqual(self.query(fixture, query='durable ' + 'x' * 65, ranker_answer='{"selections":[]}').reason,
                         'incomplete_search')

    def test_model_accepts_only_unique_supplied_ids(self):
        fixture = self.fixture()
        pool = [Candidate(fixture.scope, '12', '', 'Fixture')]
        self.assertEqual(selections('{"selections":["12"]}', pool), pool)
        for raw in (None, '{}', '{"selections":0}', '{"selections":["99"]}', '{"selections":[1,"12"]}'):
            with self.subTest(raw=raw), self.assertRaisesRegex(SearchFailure, 'ranker_invalid_response'):
                selections(raw, pool)
        with self.assertRaisesRegex(SearchFailure, 'ranker_invalid_response'):
            selections('{"selections":[1,"12"]}', pool + [replace(pool[0], page_id='13')])
        for raw in ('{"a": 1, "a": 2}', '{"a": NaN}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                strict_json(raw)
        with self.assertRaisesRegex(ValueError, 'Invalid search excerpt'):
            snippet(None)
        self.assertTrue(text_filter(' '.join(f'word{i}' for i in range(13)))[1])

    def test_model_route_mismatch_is_rejected(self):
        fixture = self.fixture()
        model = fixture.config.ranker
        complete = Mock(return_value=Mock(provider='wrong', model=model.model))
        with self.assertRaisesRegex(SearchFailure, 'ranker_route_mismatch'):
            gated_rank(complete, model, [], time.monotonic() + 5)

    def test_bound_search_releases_worker_and_classifies_start_failure(self):
        fixture = self.fixture()
        adapter = BoundSearch(fixture.config, fixture.scope)
        args = {'limit': 1, 'deadline': time.monotonic() + 5}
        with patch('central_brain.search.threading.Thread', side_effect=RuntimeError):
            self.assertEqual(adapter.search(fixture.scope, 'abc', **args).reason, 'search_unavailable')
        self.assertEqual(adapter.search(fixture.scope, 'abc', **args).reason, 'search_unavailable')

    def test_running_worker_cannot_be_replaced_when_caller_times_out(self):
        fixture = self.fixture()
        entered, release, finished = Event(), Event(), Event()

        def slow(*_):
            entered.set()
            try:
                release.wait(5)
                raise SearchFailure('timeout')
            finally:
                finished.set()

        adapter = BoundSearch(fixture.config, fixture.scope)
        try:
            with patch.object(adapter, '_search', side_effect=slow):
                self.assertEqual(adapter.search(fixture.scope, 'abc', limit=1, deadline=time.monotonic() + .2).reason,
                                 'timeout')
                self.assertTrue(entered.is_set())
                self.assertEqual(adapter.search(fixture.scope, 'abc', limit=1, deadline=time.monotonic() + 5).reason,
                                 'search_busy')
        finally:
            release.set()
        self.assertTrue(finished.wait(5))
