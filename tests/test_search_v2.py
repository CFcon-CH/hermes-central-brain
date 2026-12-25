import json
import time
import unittest
from concurrent.futures import Future
from dataclasses import replace
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_publisher_v2 as publisher_fixtures
from confluence_fixture import SITE, FixtureReader, reply

from central_brain import activity
from central_brain.contracts import Candidate
from central_brain.observation_writer import ObservationError
from central_brain.onboarding import SetupError
from central_brain.recall import TurnRecall
from central_brain.search import BoundedCalls, BoundSearch, SearchFailure, strict_json
from central_brain.search_model import gated_rank, selections, snippet, text_filter
from central_brain.search_v2 import ConnectorSearch, expanded_labels

LONG_QUERY = 'analyse current build packaging parser validation workflow verify distinct targets today tomorrow later'

class SearchV2Tests(unittest.TestCase):
    def fixture(self):
        fixture = publisher_fixtures.PublisherV2Tests()
        fixture.setUp()
        fixture.publish()
        self.calls = []
        return fixture

    def query(self, fixture, *, ranker_answer='{"selections":[1]}', query='durable observation', overrides=None,
              for_write=False):
        def rank(_target, messages, _deadline):
            self.calls.append(json.loads(messages[-1]['content']))
            if isinstance(ranker_answer, Exception):
                raise ranker_answer
            return ranker_answer

        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(fixture.dispatch, alias='example'), rank,
                                  for_write=for_write)
        kwargs = {'scope': fixture.scope, 'query': query, 'limit': 3, 'deadline': time.monotonic() + 5}
        return adapter.search(**(kwargs | (overrides or {})))

    def test_writer_rates_managed_pages_even_when_space_wide_search_is_incomplete(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch
        long_query = 'Analyse whether the current build packaging parser validation workflow can verify distinct targets today'

        def read(name, args, request_id):
            if name.endswith('CQL_SEARCH') and ' AND label = "cb-managed"' not in args['cql']:
                rows = [{'content': fixture.known | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}}}]
                return reply({'results': rows, 'size': 1, 'start': 0, 'totalSize': 50,
                              '_links': fixture.origin | {'next': '/next'}})
            if name.endswith('CQL_SEARCH'):
                self.assertNotIn('text ~', args['cql'])
            return dispatch(name, args, request_id)

        fixture.dispatch = read
        self.assertEqual(self.query(fixture, query=long_query, ranker_answer='{"selections":[]}').reason,
                         'incomplete_search')
        ranked = self.query(fixture, query=long_query, ranker_answer='{"selections":[]}', for_write=True)
        self.assertEqual(ranked.state.value, 'verified_empty')
        self.assertEqual(self.calls[-1]['candidates'][0]['id'], '12')

    def test_brain_related_rejects_truncated_query_terms(self):
        fixture = self.fixture()
        rank = Mock()
        search = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(fixture.dispatch, alias='example'), rank)
        with self.assertRaisesRegex(SearchFailure, '^incomplete_search$'):
            search.brain_related(LONG_QUERY, time.monotonic() + 5, 3)
        rank.assert_not_called()

    def test_writer_can_create_first_page_after_verified_empty_inventory(self):
        from test_writer import CFG, TURN, model

        from central_brain.observation_runtime import run_observation

        destination = publisher_fixtures.PublisherV2Tests()
        destination.setUp()
        config = replace(destination.config, writer=CFG.writer)

        def dispatch(name, args, request_id):
            if name.endswith('CQL_SEARCH') and ' AND label = "type-observation"' in args['cql']:
                start = int(args.get('cursor', '0'))
                rows = [{'content': {'id': str(i), 'type': 'page', 'status': 'current',
                                     'space': {'id': '1', 'key': 'KB'}}}
                        for i in range(100 + start, 100 + min(start + 25, 501))]
                links = {'next': f'/rest/api/search?cursor={start + 25}'} if start + 25 < 501 else {}
                return reply({'results': rows, 'size': len(rows), 'start': 0, 'totalSize': 501,
                              '_links': destination.origin | links})
            return destination.dispatch(name, args, request_id)

        client = publisher_fixtures.FakePublisherClient(dispatch, alias='example')
        rank = Mock()
        search = ConnectorSearch(config, destination.scope, client, rank, for_write=True)
        publisher = publisher_fixtures.Publisher(config, destination.scope, client, reserve=lambda *_: True)
        brief = destination.finding.observation
        evidence = replace(TURN, scope=destination.scope, sanitized_brief=brief)
        complete = model({'findings': [{'quote': brief, 'node': 'Operations'}]})

        receipt = run_observation(config, destination.scope, evidence, complete, lambda: publisher,
                                  search=search, is_current=lambda: True, deadline=time.monotonic() + 30)

        rank.assert_not_called()
        complete.assert_called_once()
        self.assertFalse(receipt.duplicate)
        self.assertEqual([op for op, _ in destination.calls].count('CREATE_PAGE'), 1)
        searches = [args['cql'] for op, args in destination.calls if op == 'CQL_SEARCH']
        self.assertIn(' AND label = "cb-managed"', searches[0])
        self.assertTrue(any(' AND title = ' in cql for cql in searches[1:]))

    def test_writer_refuses_inconsistent_empty_inventory(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch

        def read(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                return reply({'results': [], 'size': 0, 'start': 0, 'totalSize': 1, '_links': fixture.origin})
            return dispatch(name, args, request_id)

        fixture.dispatch = read
        self.assertEqual(self.query(fixture, for_write=True).reason, 'incomplete_search')
        self.assertFalse(self.calls)

    def test_writer_refuses_stale_space_index_marker(self):
        fixture = self.fixture()
        labels = {('my', 'cb-managed'), ('global', 'type-observation')}
        with patch('central_brain.search_v2.Destination.labels', return_value=labels):
            result = self.query(fixture, for_write=True)
        self.assertEqual(result.reason, 'incomplete_search')
        self.assertFalse(self.calls)

    def test_writer_refuses_unverified_pool(self):
        for case in ('unmanaged', 'wrong_parent', 'withdrawn'):
            with self.subTest(case=case):
                fixture = self.fixture()
                if case == 'unmanaged':
                    fixture.known['body']['storage']['value'] = '<p>Unmanaged title</p>'
                elif case == 'wrong_parent':
                    fixture.known['parentId'] = '10'
                else:
                    fixture.labels.add('cb-state-2-outdated')
                self.assertEqual(self.query(fixture, for_write=True).reason, 'incomplete_search')
                self.assertFalse(self.calls)

    def test_writer_keeps_top_three_in_ranker_order(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch

        def read(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                rows = [{'content': fixture.known | {'id': str(i), 'type': 'page', 'space': {'id': '1', 'key': 'KB'}}}
                        for i in range(12, 16)]
                return reply({'results': rows, 'size': len(rows), 'start': 0, 'totalSize': len(rows),
                              '_links': fixture.origin})
            if name.endswith('GET_PAGE_BY_ID'):
                return reply(fixture.known | {'id': args['id']})
            return dispatch(name, args, request_id)

        fixture.dispatch = read
        answer = '{"selections":[4,2,1,3]}'
        result = self.query(fixture, for_write=True, ranker_answer=answer)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([hit.page_id for hit in result.hits], ['15', '13', '12'])
        self.assertFalse(result.truncated)

        invalid = self.query(fixture, for_write=True, ranker_answer='{"selections":[4,2,1,99]}')
        self.assertEqual(invalid.reason, 'ranker_invalid_response')
        self.assertTrue(self.query(fixture, ranker_answer=answer).truncated)

    def test_writer_refuses_partial_pool_before_ranking(self):
        fixture = self.fixture()
        # Even with a verified hit, a skipped candidate must not reach the writer.
        candidate = Candidate(fixture.scope, '12', SITE + '/wiki/pages/viewpage.action?pageId=12', 'Verified')
        with patch.object(ConnectorSearch, '_candidates', return_value=([candidate], True)):
            self.assertEqual(self.query(fixture, for_write=True).reason, 'incomplete_search')
        self.assertFalse(self.calls)

    def test_writer_ranker_miss_does_not_skip_exact_duplicate_check(self):
        self.assert_exact_duplicate_without_related_hits(legacy=False)

    def test_unmarked_legacy_page_still_blocks_exact_duplicate(self):
        self.assert_exact_duplicate_without_related_hits(legacy=True)

    def assert_exact_duplicate_without_related_hits(self, *, legacy):
        from central_brain.observation_runtime import run_observation
        from test_writer import TURN, CFG, model

        fixture = self.fixture()
        if legacy:
            fixture.labels.remove('cb-managed')
        config = replace(fixture.config, writer=CFG.writer)
        client = publisher_fixtures.FakePublisherClient(fixture.dispatch, alias='example')
        rank = Mock(return_value='{"selections":[]}')
        search = ConnectorSearch(config, fixture.scope, client, rank, for_write=True)
        publisher = publisher_fixtures.Publisher(config, fixture.scope, client, reserve=lambda *_: True)
        brief = fixture.finding.observation
        evidence = replace(TURN, scope=fixture.scope, sanitized_brief=brief)
        receipt = run_observation(config, fixture.scope, evidence, model({'findings': [{'quote': brief, 'node': 'Operations'}]}),
                                  lambda: publisher, search=search, is_current=lambda: True, deadline=time.monotonic() + 30)
        self.assertTrue(receipt.duplicate)
        self.assertEqual(rank.call_count, int(not legacy))
        self.assertEqual([op for op, _ in fixture.calls].count('CREATE_PAGE'), 1)

    def paginated_writer(self, continuation, *, total=26, second_id='66'):
        from central_brain.observation_runtime import run_observation
        from test_writer import TURN, CFG, model

        indexed = self.fixture()
        assert indexed.known is not None
        indexed.known['id'] = '66'
        destination = publisher_fixtures.PublisherV2Tests()
        destination.setUp()
        cursors = []

        def dispatch(name, args, request_id):
            inventory = name.endswith('CQL_SEARCH') and ' AND label = "cb-managed"' in args['cql']
            if inventory:
                cursor = args.get('cursor')
                cursors.append(cursor)
                self.assertEqual(args['limit'], 100)
                self.assertEqual(args.get('start', 0), 0)
                if cursor is None:
                    rows = [{'content': indexed.known | {'id': str(i), 'type': 'page',
                                                        'space': {'id': '1', 'key': 'KB'}}} for i in range(41, 66)]
                    return reply({'results': rows, 'size': 25, 'start': 0, 'totalSize': total,
                                  '_links': indexed.origin | {'next': '/wiki/rest/api/search?cursor=page-two'}})
                self.assertEqual(cursor, 'page-two')
                row = {'content': indexed.known | {'id': second_id, 'type': 'page',
                                                   'space': {'id': '1', 'key': 'KB'}}}
                return reply({'results': [row], 'size': 1, 'start': 0, 'totalSize': total,
                              '_links': indexed.origin} | continuation)
            if name.endswith('GET_PAGE_BY_ID') and 41 <= int(args['id']) <= 66:
                return reply(indexed.known | {'id': args['id']})
            if name.endswith('GET_LABELS_FOR_PAGE') and 41 <= int(args['id']) <= 66:
                labels = [{'name': 'cb-managed', 'prefix': 'global'}]
                if args['id'] != '66':
                    labels.append({'name': 'cb-state-2-outdated', 'prefix': 'global'})
                return reply({'results': labels, '_links': indexed.origin})
            return destination.dispatch(name, args, request_id)

        config = replace(destination.config, writer=CFG.writer)
        client = publisher_fixtures.FakePublisherClient(dispatch, alias='example')
        rank = Mock(return_value='{"selections":[]}')
        search = ConnectorSearch(config, destination.scope, client, rank, for_write=True)
        publisher = publisher_fixtures.Publisher(config, destination.scope, client, reserve=lambda *_: True)
        brief = 'The `fixture` runner verifies correct package assembly.'
        evidence = replace(TURN, scope=destination.scope, sanitized_brief=brief)
        complete = model({'findings': [{'quote': brief, 'node': 'Operations'}]})
        def run():
            return run_observation(config, destination.scope, evidence, complete, lambda: publisher, search=search,
                                   is_current=lambda: True, deadline=time.monotonic() + 30)

        return run, destination, brief, cursors, rank, complete

    def test_writer_can_create_after_complete_paginated_search_and_title_check(self):
        run, destination, brief, cursors, rank, _ = self.paginated_writer({})
        receipt = run()
        self.assertEqual(cursors, [None, 'page-two'])
        rank.assert_called_once()
        request = json.loads(rank.call_args.args[1][-1]['content'])
        self.assertEqual([row['id'] for row in request['candidates']], ['66'])
        self.assertFalse(receipt.duplicate)
        self.assertNotEqual(receipt.page_id, '66')
        self.assertEqual([op for op, _ in destination.calls].count('CREATE_PAGE'), 1)
        self.assertEqual(publisher_fixtures.managed_content(destination.known)[1], 'Finding: ' + brief)

    def test_writer_refuses_unverifiable_continuation_without_mutation(self):
        next_link = {'_links': {'base': SITE + '/wiki', 'next': '/wiki/rest/api/search?cursor=page-three'}}
        for overrides in ({'totalSize': 27}, {'size': 2}, {'results': [], 'size': 0},
                          {'totalSize': 25, 'results': [], 'size': 0},
                          {'totalSize': 27} | next_link,
                          {'totalSize': 27, '_links': next_link['_links'] | {'next': '/wrong?cursor=page-three'}}):
            with self.subTest(overrides=overrides):
                run, destination, _, cursors, rank, complete = self.paginated_writer(overrides)
                with self.assertRaisesRegex(ObservationError, 'related_search_unavailable: incomplete_search'):
                    run()
                self.assertEqual(cursors, [None, 'page-two'])
                rank.assert_not_called()
                complete.assert_not_called()
                self.assertTrue(all(op.startswith(('GET_', 'CQL_')) for op, _ in destination.calls))

    def test_writer_refuses_repeated_cursor_or_exhausted_page_budget(self):
        for limit, reason, requests in ((500, 'incomplete_search', [None, 'page-two']), (26, 'inventory_limit_reached', [None])):
            with self.subTest(reason=reason):
                run, destination, _, cursors, rank, complete = self.paginated_writer({
                    '_links': {'base': SITE + '/wiki', 'next': '/wiki/rest/api/search?cursor=page-two'},
                }, total=27)
                with (patch('central_brain.search_v2.WRITE_INVENTORY_LIMIT', limit),
                      self.assertRaisesRegex(ObservationError, 'related_search_unavailable: ' + reason)):
                    run()
                self.assertEqual(cursors, requests)
                rank.assert_not_called()
                complete.assert_not_called()
                self.assertTrue(all(op.startswith(('GET_', 'CQL_')) for op, _ in destination.calls))

    def test_writer_refuses_duplicate_id_across_pages_without_mutation(self):
        run, destination, _, cursors, rank, complete = self.paginated_writer({}, second_id='41')
        with self.assertRaisesRegex(ObservationError, 'related_search_unavailable: confluence_invalid_response'):
            run()
        self.assertEqual(cursors, [None, 'page-two'])
        rank.assert_not_called()
        complete.assert_not_called()
        self.assertTrue(all(op.startswith(('GET_', 'CQL_')) for op, _ in destination.calls))

    def test_automatic_search_returns_verified_hits_while_ranker_is_stuck(self):
        fixture = self.fixture()
        entered, release, done = Event(), Event(), Event()

        def rank(*_):
            entered.set()
            try:
                release.wait(5)
                return '{"selections":[]}'
            finally:
                done.set()

        ranker = Mock(side_effect=rank)
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(fixture.dispatch, alias='example'),
                                  ranker, automatic=True)
        try:
            deadline = time.monotonic() + 2
            result = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=deadline)
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic(), deadline)
            self.assertEqual([hit.page_id for hit in result.hits], ['12'])
            self.assertEqual((result.ranking, result.ranking_reason), ('lexical', 'ranker_timeout_or_busy'))
            next_turn = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=time.monotonic() + 2)
            self.assertEqual(next_turn, result)
            ranker.assert_called_once()
        finally:
            release.set()
            self.assertTrue(done.wait(2))

    def test_cold_ranker_cannot_consume_the_remaining_recall_budget(self):
        fixture = self.fixture()
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(fixture.dispatch, alias='example'),
                                  Mock(), automatic=True)

        def timeout(deadline, operation, query, limit, model_deadline, candidates, incomplete):
            self.assertEqual(model_deadline, deadline)
            self.assertLessEqual(deadline - time.monotonic(), 2.5)
            raise TimeoutError

        with patch.object(adapter._ranks, 'call', side_effect=timeout):
            result = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=time.monotonic() + 7)
        self.assertEqual([hit.page_id for hit in result.hits], ['12'])
        self.assertEqual(result.ranking_reason, 'ranker_timeout_or_busy')

    def test_automatic_short_budget_uses_lexical_order_and_caps_connector_calls(self):
        fixture = self.fixture()
        fixture.calls.clear()
        dispatch = fixture.dispatch
        ids = ('13', '14', '15', '16', '17')

        def read(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                self.assertEqual(args['limit'], 4)
                self.assertNotIn('content.body.storage', args['expand'])
                rows = [{'content': fixture.known | {'id': page_id, 'type': 'page', 'space': {'id': '1', 'key': 'KB'}}}
                        for page_id in ids[:args['limit']]]
                return reply({'results': rows, 'start': 0, 'size': 4, 'totalSize': 5,
                              '_links': fixture.origin | {'next': '/next'}})
            if name.endswith('GET_PAGE_BY_ID'):
                titles = {'13': 'Unrelated', '14': 'Durable observation', '15': 'Durable note', '16': 'Observation'}
                return reply(fixture.known | {'id': args['id'], 'title': titles[args['id']]})
            return dispatch(name, args, request_id)

        rank = Mock()
        connector = Mock(side_effect=read)
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(connector, alias='example'), rank,
                                  automatic=True)
        result = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=time.monotonic() + 1)
        self.assertEqual([hit.page_id for hit in result.hits], ['14', '15', '16'])
        self.assertEqual((result.ranking, result.ranking_reason), ('lexical', 'budget'))
        self.assertTrue(result.truncated)
        self.assertEqual(connector.call_count, 10)
        rank.assert_not_called()

    def test_automatic_search_keeps_verified_hits_but_omits_late_or_partially_labeled_pages(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch
        release, done = Event(), Event()

        def read(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                rows = [{'content': fixture.known | {'id': page_id, 'type': 'page', 'space': {'id': '1', 'key': 'KB'}}}
                        for page_id in ('13', '14', '12')]
                return reply({'results': rows, 'start': 0, 'size': 3, 'totalSize': 3, '_links': fixture.origin})
            if name.endswith('GET_PAGE_BY_ID') and args['id'] == '13':
                try:
                    release.wait(5)
                finally:
                    done.set()
            if name.endswith('GET_PAGE_BY_ID'):
                return reply(fixture.known | {'id': args['id']})
            if name.endswith('GET_LABELS_FOR_PAGE') and args['id'] == '14':
                self.assertNotIn('cursor', args)
                return reply({'results': [{'prefix': 'global', 'name': 'evidence-assumed'}],
                              '_links': fixture.origin | {'next': '/api/v2/pages/14/labels?cursor=next'}})
            return dispatch(name, args, request_id)

        rank = Mock()
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(read, alias='example'), rank,
                                  automatic=True)
        try:
            with patch('central_brain.search_v2.RECALL_READ_SECONDS', .3):
                result = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=time.monotonic() + 1)
            self.assertEqual([hit.page_id for hit in result.hits], ['12'])
            self.assertTrue(result.truncated)
            rank.assert_not_called()
        finally:
            release.set()
            self.assertTrue(done.wait(2))

    def test_automatic_ranker_failure_is_diagnostic_even_without_a_title_match(self):
        fixture = self.fixture()
        rank = Mock(side_effect=SearchFailure('ranker_unavailable'))
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(fixture.dispatch, alias='example'), rank,
                                  automatic=True)
        result = adapter.search(fixture.scope, 'unrelated', limit=3, deadline=time.monotonic() + 5)
        self.assertEqual(result.reason, 'incomplete_search')
        self.assertFalse(result.hits)
        self.assertEqual((result.ranking, result.ranking_reason), ('lexical', 'ranker_unavailable'))
        rank.assert_called_once()

    def test_automatic_ranker_start_failure_returns_lexical_hits(self):
        fixture = self.fixture()
        rank = Mock()
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(fixture.dispatch, alias='example'), rank,
                                  automatic=True)
        with patch.object(adapter._ranks, 'call', side_effect=RuntimeError):
            result = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=time.monotonic() + 5)
        self.assertEqual([hit.page_id for hit in result.hits], ['12'])
        self.assertEqual((result.ranking, result.ranking_reason), ('lexical', 'ranker_unavailable'))
        rank.assert_not_called()

    def test_automatic_ranker_can_select_no_hits_without_lexical_fallback(self):
        fixture = self.fixture()
        rank = Mock(return_value='{"selections":[]}')
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(fixture.dispatch, alias='example'), rank,
                                  automatic=True)
        result = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=time.monotonic() + 5)
        self.assertEqual(result.state.value, 'verified_empty')
        self.assertEqual((result.ranking, result.ranking_reason), ('model', None))
        rank.assert_called_once()

    def test_automatic_empty_model_selection_distinguishes_truncation_from_failed_reads(self):
        fixture = self.fixture()
        for query, more, failed_read, expected in (
            ('unrelated', True, None, 'no_match'),
            (LONG_QUERY, False, None, 'no_match'),
            ('unrelated', False, None, 'verified_empty'),
            ('unrelated', True, 'GET_PAGE_BY_ID', 'unavailable'),
            ('unrelated', False, 'GET_LABELS_FOR_PAGE', 'unavailable'),
        ):
            with self.subTest(query=query, more=more, failed_read=failed_read):
                def read(name, args, request_id, more=more, failed_read=failed_read):
                    if name.endswith('CQL_SEARCH'):
                        ids = ('12',) if failed_read is None else ('12', '13')
                        rows = [{'content': fixture.known | {'id': page_id, 'type': 'page',
                                                             'space': {'id': '1', 'key': 'KB'}}} for page_id in ids]
                        return reply({'results': rows, 'start': 0, 'size': len(rows),
                                      'totalSize': len(rows) + int(more),
                                      '_links': fixture.origin | ({'next': '/next'} if more else {})})
                    if args.get('id') == '13':
                        if name.endswith(failed_read):
                            raise TimeoutError
                        if name.endswith('GET_PAGE_BY_ID'):
                            return reply(fixture.known | {'id': '13'})
                    return fixture.dispatch(name, args, request_id)

                rank = Mock(return_value='{"selections":[]}')
                adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(read, alias='example'), rank,
                                          automatic=True)
                with TemporaryDirectory() as home:
                    recall = TurnRecall(fixture.scope, 'session', lambda adapter=adapter: adapter,
                                        enabled=True, primary=True,
                                        report=lambda result: activity.recall(home, home, SITE, result))
                    recall.start(query)
                    result = recall.prefetch(query, 'session')
                    rank.assert_called_once()
                    self.assertEqual((result.state.value, result.context, result.sources), (expected, '', ()))
                    self.assertEqual((result.reason, result.ranking, result.ranking_reason),
                                     ('search_unavailable' if expected == 'unavailable' else None, 'model', None))
                    saved = activity.read_mirror(home, home)
                    row, = saved['recalls']
                    self.assertEqual((row['status'], row['count'], row['hits']), (expected, 0, []))
                    with patch.object(activity._registry, 'bindings', activity.OrderedDict()):
                        activity.attach(home, home)
                        self.assertEqual(activity.snapshot(home), saved)

    def test_automatic_space_read_timeout_never_starts_cql(self):
        fixture = self.fixture()
        release, done = Event(), Event()

        def read(name, args, request_id):
            try:
                release.wait(5)
                return fixture.dispatch(name, args, request_id)
            finally:
                done.set()

        connector = Mock(side_effect=read)
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(connector, alias='example'), Mock(),
                                  automatic=True)
        try:
            with patch('central_brain.search_v2.RECALL_READ_SECONDS', .2):
                result = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=time.monotonic() + 2)
            self.assertEqual(result.reason, 'timeout')
            connector.assert_called_once()
            self.assertTrue(connector.call_args.args[0].endswith('GET_SPACE_BY_ID'))
            self.assertFalse(done.is_set())
        finally:
            release.set()
            self.assertTrue(done.wait(2))

    def test_automatic_search_verifies_ready_body_while_first_deferred_body_stalls(self):
        fixture = self.fixture()
        release, done = Event(), Event()
        labels_hint = {'start': 0, 'size': 1, 'results': [{'prefix': 'global', 'name': 'outdated'}]}

        def read(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                rows = [{'content': {'id': page_id, 'type': 'page', 'status': 'current', 'space': {'id': '1', 'key': 'KB'},
                                     'metadata': {'labels': labels_hint}}} for page_id in ('13', '12')]
                return reply({'results': rows, 'start': 0, 'size': 2, 'totalSize': 2, '_links': fixture.origin})
            if name.endswith('GET_PAGE_BY_ID') and args['id'] == '13':
                try:
                    release.wait(5)
                    return reply(fixture.known | {'id': '13'})
                finally:
                    done.set()
            return fixture.dispatch(name, args, request_id)

        connector, rank = Mock(side_effect=read), Mock()
        adapter = ConnectorSearch(fixture.config, fixture.scope, FixtureReader(connector, alias='example'), rank,
                                  automatic=True)
        try:
            result = adapter.search(fixture.scope, 'durable observation', limit=3, deadline=time.monotonic() + 1)
            self.assertFalse(done.is_set())
            self.assertEqual([hit.page_id for hit in result.hits], ['12'])
            self.assertTrue(result.truncated)
            self.assertEqual(connector.call_count, 5)
            label_reads = [call.args[1]['id'] for call in connector.call_args_list
                           if call.args[0].endswith('GET_LABELS_FOR_PAGE')]
            self.assertEqual(label_reads, ['12'])
            rank.assert_not_called()
        finally:
            release.set()
            self.assertTrue(done.wait(2))

    def test_bounded_calls_refuses_expired_starts_and_discards_late_values(self):
        calls = BoundedCalls(1)
        operation = Mock(return_value='value')
        with self.assertRaises(TimeoutError):
            calls.call(time.monotonic() - 1, operation)
        for clock in ([0, 2, 2], [0, 0, 0, 2]):
            with (patch('central_brain.search.monotonic', side_effect=clock),
                  patch('central_brain.search.threading.Thread') as thread, self.assertRaises(TimeoutError)):
                thread.return_value.start.side_effect = (lambda: thread.call_args.kwargs['target'](
                    *thread.call_args.kwargs['args']))
                calls.call(1, operation)
        operation.assert_called_once()
        with (patch('central_brain.search.threading.Thread', side_effect=RuntimeError),
              self.assertRaises(RuntimeError)):
            calls.call(time.monotonic() + 1, operation)
        self.assertEqual(calls.call(time.monotonic() + 1, operation), 'value')

    def test_bounded_calls_releases_slot_on_worker_exit(self):
        calls = BoundedCalls(1)
        with self.assertRaises(TimeoutError):
            calls.call(time.monotonic() + .2, Mock(side_effect=SystemExit))
        self.assertEqual(calls.call(time.monotonic() + 1, lambda: 'next'), 'next')

    def test_queued_candidate_reads_do_not_start_after_the_phase_deadline(self):
        fixture = self.fixture()
        adapter = ConnectorSearch(fixture.config, fixture.scope, Mock(), Mock())
        destination = Mock()
        deadline = time.monotonic() - 1
        with self.assertRaises(TimeoutError):
            adapter._candidates(destination, [{'content': {'id': '12'}}], deadline)
        destination.page.assert_not_called()
        destination.labels.assert_not_called()

    def test_outdated_content_is_hidden_before_ranking_even_without_label(self):
        fixture = self.fixture()
        storage = fixture.known['body']['storage']
        storage['value'] = storage['value'].replace('Evidence state: assumed', 'Evidence state: outdated')
        fixture.calls.clear()
        result = self.query(fixture)
        self.assertEqual(result.state.value, 'verified_empty')
        self.assertNotIn('GET_LABELS_FOR_PAGE', [op for op, _ in fixture.calls])
        self.assertEqual(self.calls, [])

    def test_stale_expanded_body_cannot_hide_a_partial_withdrawal(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch
        stale = fixture.known | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}}

        def stale_index(name, args, request_id):
            if name.endswith('ADD_CONTENT_LABEL'):
                return '{"error":{"code":"UPSTREAM_ERROR"}}'
            if name.endswith('CQL_SEARCH') and 'storage' in args['expand']:
                return reply({'results': [{'content': stale}], 'start': 0, 'size': 1, 'totalSize': 1,
                              '_links': fixture.origin})
            return dispatch(name, args, request_id)

        fixture.dispatch = stale_index
        with self.assertRaisesRegex(ObservationError, 'publication_unconfirmed'):
            fixture.publish(replace(fixture.finding, outdated=True))
        self.assertIn('cb-state-1-assumed', fixture.labels)
        self.assertEqual(self.query(fixture).state.value, 'verified_empty')
        self.assertEqual(self.calls, [])

    def test_stale_withdrawal_hint_does_not_hide_authoritatively_reconfirmed_page(self):
        fixture = self.fixture()
        fixture.publish(replace(fixture.finding, outdated=True))
        stale = fixture.known | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}}
        fixture.publish(replace(fixture.finding, reconfirmed=True))
        dispatch = fixture.dispatch

        def stale_index(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                return reply({'results': [{'content': stale}], 'start': 0, 'size': 1, 'totalSize': 1,
                              '_links': fixture.origin})
            return dispatch(name, args, request_id)

        fixture.dispatch = stale_index
        fixture.calls.clear()
        self.assertEqual(self.query(fixture).state.value, 'hits')
        self.assertIn('GET_LABELS_FOR_PAGE', [op for op, _ in fixture.calls])

    def test_oversized_and_malformed_global_state_hide_page_before_ranking(self):
        for label in ('cb-state-1000000000-assumed', 'cb-state-01-outdated', 'cb-state-3-unknown'):
            with self.subTest(label=label):
                fixture = self.fixture()
                fixture.labels.add(label)
                self.assertEqual(self.query(fixture).state.value, 'verified_empty')
        self.assertEqual(self.calls, [])

    def test_highest_number_controls_visibility_before_ranking(self):
        fixture = self.fixture()
        fixture.publish(replace(fixture.finding, outdated=True))
        fixture.publish(replace(fixture.finding, reconfirmed=True))
        fixture.labels.add('outdated')  # Legacy withdrawal is older than any numbered state.
        result = self.query(fixture)
        self.assertEqual([hit.page_id for hit in result.hits], ['12'])
        self.assertEqual(result.hits[0].evidence_label, 'evidence-assumed')
        fixture.labels.add('cb-state-10-outdated')
        self.assertEqual(self.query(fixture).state.value, 'verified_empty')
        self.assertEqual(len(self.calls), 1)

    def test_outdated_label_hides_confirmations_without_proof_of_order(self):
        for state in ('assumed', 'confirmed', 'reconfirmed'):
            with self.subTest(state=state):
                fixture = self.fixture()
                storage = fixture.known['body']['storage']
                storage['value'] = storage['value'].replace('Evidence state: assumed', f'Evidence state: {state}')
                fixture.labels.remove('cb-state-1-assumed')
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

    def test_stale_label_expansion_cannot_expose_withdrawal(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch
        stale_labels = [{'prefix': 'global', 'name': label} for label in fixture.labels]
        fixture.labels.add('cb-state-2-outdated')
        limit = 50

        def expanded(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                self.assertEqual(args['expand'], 'content.space,content.metadata.labels,content.body.storage')
                content = fixture.known | {'type': 'page', 'space': {'id': '1', 'key': 'KB'},
                                           'metadata': {'labels': {'results': stale_labels, 'start': 0,
                                                                   'size': len(stale_labels), 'limit': limit}}}
                return reply({'results': [{'content': content}], 'start': 0, 'size': 1, 'totalSize': 1,
                              '_links': {'base': SITE}})
            return dispatch(name, args, request_id)

        fixture.dispatch = expanded
        for limit in (50, len(stale_labels)):
            with self.subTest(limit=limit):
                fixture.calls.clear()
                self.assertEqual(self.query(fixture).state.value, 'verified_empty')
                self.assertIn('GET_LABELS_FOR_PAGE', [op for op, _ in fixture.calls])
        self.assertEqual(self.calls, [])

    def test_cloud_expanded_labels_with_next(self):
        for size, total, complete in ((8, {}, True), (200, {}, False),
                                      (8, {'totalSize': 8}, True), (8, {'totalSize': 9}, False),
                                      (8, {'totalSize': 7}, False)):
            with self.subTest(size=size, total=total):
                rows = [{'prefix': 'global', 'name': f'fixture-{i}'} for i in range(size)]
                labels = {'start': 0, 'limit': 200, 'size': size, 'results': rows, **total,
                          '_links': {'next': '/rest/api/content/42/label?next=true&limit=200&start=200'}}
                expected = {('global', row['name']) for row in rows} if complete else None
                self.assertEqual(expanded_labels({'metadata': {'labels': labels}}), expected)

    def test_complete_expansion_rejects_non_object_links(self):
        label = {'prefix': 'global', 'name': 'fixture'}
        data = {'results': [label], 'start': 0, 'size': 1}
        self.assertEqual(expanded_labels({'metadata': {'labels': data}}), {('global', 'fixture')})
        with self.assertRaisesRegex(SetupError, 'Invalid Confluence response object'):
            expanded_labels({'metadata': {'labels': data | {'_links': None}}})

    def test_full_expansion_without_next_or_total_is_not_complete(self):
        label = {'prefix': 'global', 'name': 'cb-state-1-assumed'}
        data = {'results': [label], 'start': 0, 'size': 1, 'limit': 1}
        self.assertIsNone(expanded_labels({'metadata': {'labels': data}}))

    def test_foreign_state_prefixes_do_not_change_global_evidence(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch

        def foreign_labels(name, args, request_id):
            if name.endswith('GET_LABELS_FOR_PAGE'):
                rows = [{'prefix': 'global', 'name': 'cb-state-1-assumed'},
                        {'prefix': 'personal', 'name': 'cb-state-1000000000-outdated'},
                        {'prefix': 'team', 'name': 'cb-state-not-a-number-outdated'}]
                return reply({'results': rows, '_links': fixture.origin})
            return dispatch(name, args, request_id)

        fixture.dispatch = foreign_labels
        self.assertEqual(self.query(fixture).state.value, 'hits')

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

    def test_incomplete_expansions_hydrate_in_parallel_and_preserve_search_order(self):
        fixture = self.fixture()
        dispatch = fixture.dispatch
        first_wave = Barrier(4)
        lock = Lock()
        reads = []
        ids = ('14', '12', '13')

        def read(name, args, request_id):
            op = name.split('__')[-1]
            if op == 'CQL_SEARCH':
                rows = [{'content': {'id': page_id, 'status': 'current', 'type': 'page',
                                     'space': {'id': '1', 'key': 'KB'}, 'metadata': {'labels': {
                                         'results': [], 'size': 0, 'start': 0, '_links': {'next': '/more'}}}}}
                        for page_id in ids]
                return reply({'results': rows, 'start': 0, 'size': 3, 'totalSize': 3, '_links': {'base': SITE}})
            if op in ('GET_PAGE_BY_ID', 'GET_LABELS_FOR_PAGE'):
                with lock:
                    reads.append(op)
                    first = len(reads) <= 4
                if first:
                    first_wave.wait(4)
                if op == 'GET_PAGE_BY_ID':
                    assert fixture.known is not None
                    return reply(fixture.known | {'id': args['id']})
            return dispatch(name, args, request_id)

        fixture.dispatch = read
        result = self.query(fixture, ranker_answer='{"selections":[1,2,3]}')
        self.assertEqual([candidate.page_id for candidate in result.hits], list(ids))
        self.assertCountEqual(reads, ['GET_PAGE_BY_ID', 'GET_LABELS_FOR_PAGE'] * 3)

    def test_deferred_label_reads_fill_pool_and_skip_currently_withdrawn_body(self):
        fixture = self.fixture()
        adapter = ConnectorSearch(fixture.config, fixture.scope, Mock(), Mock())
        labels_hint = {'start': 0, 'size': 1, 'limit': 50,
                       'results': [{'prefix': 'global', 'name': 'cb-state-1-outdated'}]}
        ids = ('15', '13', '16', '12', '14')
        rows = [{'content': {'id': page_id, 'metadata': {'labels': labels_hint}}} for page_id in ids]
        hidden = {'storage': dict(fixture.known['body']['storage'])}
        hidden['storage']['value'] = hidden['storage']['value'].replace('Evidence state: assumed', 'Evidence state: outdated')
        wave = Barrier(4)
        reads = []
        lock = Lock()

        def page(page_id):
            return fixture.known | {'body': hidden} if page_id == '13' else fixture.known

        def labels(page_id):
            self.assertNotEqual(page_id, '13')
            with lock:
                reads.append(page_id)
            wave.wait(timeout=2)
            return {('global', 'cb-state-1-outdated')} if page_id == '16' else set()

        candidates, skipped = adapter._candidates(SimpleNamespace(page=page, labels=labels), rows, time.monotonic() + 3)
        self.assertFalse(skipped)
        self.assertCountEqual(reads, ('15', '16', '12', '14'))
        self.assertEqual([candidate.page_id for candidate in candidates], ['15', '12', '14'])

    def test_missing_storage_body_after_hydration_is_not_ranked(self):
        fixture = self.fixture()
        assert fixture.known is not None
        fixture.known.pop('body')
        self.assertEqual(self.query(fixture).reason, 'confluence_invalid_response')
        self.assertEqual(self.calls, [])

    def test_candidate_pool_cancels_pending_reads_on_error_or_deadline(self):
        fixture = self.fixture()
        adapter = ConnectorSearch(fixture.config, fixture.scope, Mock(), Mock())
        destination = Mock()
        rows = [{'content': {'id': '12'}}, {'content': {'id': '13'}}]
        for first_error, expected in ((SetupError('fixture'), SetupError), (None, TimeoutError)):
            with self.subTest(first_error=first_error):
                first, queued = Future(), Future()
                if first_error is not None:
                    first.set_exception(first_error)
                pool = Mock()
                pool.__enter__ = Mock(return_value=pool)
                pool.__exit__ = Mock(return_value=False)
                pool.submit.side_effect = [first, queued, queued, queued]
                pool.shutdown.side_effect = lambda **kw: queued.cancel() if kw.get('cancel_futures') else None
                with patch('central_brain.search_v2.ThreadPoolExecutor', return_value=pool):
                    with self.assertRaises(expected):
                        adapter._candidates(destination, rows, time.monotonic() + .1)
                self.assertTrue(queued.cancelled())

    def test_partial_reconfirmation_and_equal_number_collision_are_hidden(self):
        fixture = self.fixture()
        fixture.publish(replace(fixture.finding, outdated=True))
        dispatch = fixture.dispatch

        def fail_label_write(name, args, request_id):
            if name.endswith('ADD_CONTENT_LABEL'):
                return '{"error":{"code":"UPSTREAM_ERROR"}}'
            return dispatch(name, args, request_id)

        reconfirmation = replace(fixture.finding, reconfirmed=True)
        fixture.dispatch = fail_label_write
        with self.assertRaisesRegex(ValueError, 'publication_unconfirmed'):
            fixture.publish(reconfirmation)
        self.assertEqual(self.query(fixture).state.value, 'verified_empty')
        self.assertEqual(self.calls, [])

        fixture.dispatch = dispatch
        fixture.calls.clear()
        self.assertTrue(fixture.publish(reconfirmation).duplicate)
        self.assertNotIn('UPDATE_PAGE', [op for op, _ in fixture.calls])
        self.assertEqual(self.query(fixture).state.value, 'hits')
        fixture.labels.add('cb-state-3-outdated')
        self.assertEqual(self.query(fixture).state.value, 'verified_empty')
        self.assertEqual(len(self.calls), 1)

    def test_replaying_historical_reconfirmation_cannot_undo_new_body_withdrawal(self):
        for outcome in ('complete', 'body_only', 'legacy'):
            with self.subTest(outcome=outcome):
                fixture = self.fixture()
                fixture.publish(replace(fixture.finding, outdated=True))
                dispatch = fixture.dispatch

                def fail_labels(name, args, request_id):
                    if name.endswith('ADD_CONTENT_LABEL'):
                        return '{"error":{"code":"UPSTREAM_ERROR"}}'
                    return dispatch(name, args, request_id)

                reconfirmation = replace(fixture.finding, reconfirmed=True)
                if outcome == 'body_only':
                    fixture.dispatch = fail_labels
                    with self.assertRaisesRegex(ObservationError, 'publication_unconfirmed'):
                        fixture.publish(reconfirmation, key='b' * 64)
                    fixture.dispatch = dispatch
                else:
                    fixture.publish(reconfirmation, key='b' * 64)
                if outcome == 'legacy':
                    fixture.remove_reconfirmation_key('b' * 64)
                fixture.publish(replace(fixture.finding, outdated=True), key='c' * 64)
                fixture.calls.clear()
                with self.assertRaisesRegex(ObservationError, 'publication_labels_unconfirmed'):
                    fixture.publish(reconfirmation, key='b' * 64)
                self.assertFalse({'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in fixture.calls})
                self.assertEqual(self.query(fixture).state.value, 'verified_empty')
                self.assertEqual(self.calls, [])

    def test_numbered_state_overrides_legacy_labels_on_non_managed_page(self):
        fixture = self.fixture()
        assert fixture.known is not None
        fixture.known['body']['storage']['value'] = '<p>Ordinary page</p>'
        fixture.labels.update({'outdated', 'cb-state-2-confirmed'})
        hit, = self.query(fixture).hits
        self.assertEqual(hit.evidence_label, 'evidence-confirmed')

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
