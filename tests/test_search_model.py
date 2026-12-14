import json
import unittest
from pathlib import Path
from threading import Event
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from central_brain.contracts import ConfigV1, ModelTarget, Scope, SearchState
from central_brain.onboarding import VerifiedTarget

TARGET = VerifiedTarget('https://fixture.atlassian.net', 'a0000000-0000-4000-8000-000000000001',
                        '42', 'BRAIN', {}, 'reader', None)
RANKER = ModelTarget('rank-provider', 'rank-model')
AUTH = ('reader@example.invalid', 'test-only')
PAGES = '/api/v2/spaces/42/pages'
CQL = '/rest/api/search'


def page(i, title='Deploy Guide', parent=None, space='42'):
    return dict(id=str(i), title=title, parentId=parent, spaceId=space, status='current')


def excerpt(i, text='body'):
    return {'content': {'id': str(i), 'type': 'page', 'status': 'current'}, 'excerpt': text}


class Fixture:
    def __init__(self, routes=()):
        self.routes = dict(routes)
        self.calls = []

    def __call__(self, url, auth, timeout):
        parsed = urlsplit(url)
        path = parsed.path.split('/wiki')[-1]
        params = parse_qs(parsed.query)
        self.calls.append((path, params))
        if path == '/_edge/tenant_info':
            assert parsed.netloc == 'fixture.atlassian.net' and auth is None
            return {'cloudId': TARGET.cloud_id}
        assert parsed.netloc == 'api.atlassian.com' and '/ex/confluence/' + TARGET.cloud_id in parsed.path
        assert auth == AUTH and timeout > 0
        if path == '/rest/api/user/current':
            return {'type': 'known', 'accountId': 'reader'}
        if path == '/api/v2/spaces/42':
            return {'id': '42', 'key': 'BRAIN', 'status': 'current'}
        value = self.routes.get((path, params.get('cursor', [''])[0]), self.routes.get(path, {'results': []}))
        if isinstance(value, Exception):
            raise value
        return value


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.home = Path('test-profile')
        self.scope = Scope.bind(self.home, TARGET)
        self.config = ConfigV1(TARGET, ranker=RANKER, writer=ModelTarget('writer-provider', 'writer-model'))
        self.rank_calls = []

    def run_search(self, fixture, output='{"selections":[1]}', **kwargs):
        from central_brain.search import build_search_adapter

        def rank(target, messages, deadline):
            self.rank_calls.append((target, messages))
            assert deadline > monotonic()
            if isinstance(output, Exception):
                raise output
            return output

        adapter = build_search_adapter(self.config, self.home, kwargs.pop('auth', AUTH),
                                       transport=fixture, rank=rank, with_evidence=kwargs.pop('with_evidence', False))
        return adapter.search(kwargs.pop('scope', self.scope), kwargs.pop('query', 'deploy'),
                              limit=kwargs.pop('limit', 4), deadline=kwargs.pop('deadline', monotonic() + 5))

    def test_pool_uses_leaf_bm25_plus_cql_and_keeps_verified_metadata(self):
        fixture = Fixture({PAGES: {'results': [page(1), page(2, parent='1'), page(8, 'Other')]},
                           CQL: {'results': [excerpt(2, '<b>quote</b>'), excerpt(3)]},
                           '/api/v2/pages/3': page(3, 'Body match')})
        result = self.run_search(fixture, '{"selections":["3",1]}')
        self.assertEqual(result.state, SearchState.HITS)
        self.assertEqual([x.page_id for x in result.hits], ['3', '2'])
        self.assertEqual(result.hits[1].excerpt, 'quote')
        self.assertEqual(result.hits[0].url, TARGET.site + '/wiki/pages/viewpage.action?pageId=3')
        target, messages = self.rank_calls[0]
        self.assertEqual(target, RANKER)
        payload = json.loads(messages[1]['content'])
        self.assertEqual([x['id'] for x in payload['candidates']], ['2', '3'])
        self.assertNotIn(self.scope.profile_home, messages[1]['content'])
        self.assertIn('space = "BRAIN"', next(q['cql'][0] for p, q in fixture.calls if p == CQL))

    def test_labels_are_read_only_for_selected_locators_and_never_inferred(self):
        readback = '/api/v2/pages/1/labels'
        confirmed = {'name': 'evidence-confirmed', 'prefix': 'global'}
        assumed = {'name': 'evidence-assumed', 'prefix': 'global'}
        cases = [({'results': [{'name': f'evidence-{value}', 'prefix': 'global'}]}, f'evidence-{value}')
                 for value in ('confirmed', 'assumed', 'refuted', 'superseded')]
        cases += [
            ({'results': [{'name': 'evidence-relayed', 'prefix': 'global'}]}, None),
            ({'results': [confirmed, assumed]}, None),
            ({'results': [dict(confirmed, prefix='personal')]}, None),
            ({'results': [confirmed], '_links': {'next': readback + '?cursor=opaque'}}, None),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                fixture = Fixture({PAGES: {'results': [page(1), page(2)]}, readback: payload})
                result = self.run_search(fixture, with_evidence=True)
                self.assertEqual(result.state, SearchState.HITS)
                self.assertEqual(result.hits[0].evidence_label, expected)
                self.assertEqual([path for path, _ in fixture.calls if path.endswith('/labels')], [readback])

    def test_quarantined_pages_are_never_recalled_or_linked(self):
        pending = {'results': [{'name': 'evidence-assumed', 'prefix': 'global'},
                               {'name': 'status-pending-deletion', 'prefix': 'global'}]}
        fixture = Fixture({PAGES: {'results': [page(1), page(2)]}, '/api/v2/pages/1/labels': pending})
        self.assertEqual(self.run_search(fixture, with_evidence=True).state, SearchState.VERIFIED_EMPTY)

    def test_label_readback_denial_is_unavailable_not_verified_empty(self):
        fixture = Fixture({PAGES: {'results': [page(1)]}, '/api/v2/pages/1/labels':
                           HTTPError('https://example.invalid', 403, 'fixture', {}, None)})
        result = self.run_search(fixture, with_evidence=True)
        self.assertEqual(result.state, SearchState.UNAVAILABLE)
        self.assertEqual(result.reason, 'confluence_forbidden')

    def test_verified_empty_never_calls_ranker_without_candidates(self):
        result = self.run_search(Fixture())
        self.assertEqual(result.state, SearchState.VERIFIED_EMPTY)
        self.assertEqual(self.rank_calls, [])

    def test_ranker_rejects_unknown_duplicate_non_integer_and_non_json_selections(self):
        fixture = Fixture({PAGES: {'results': [page(2)]}})
        for invalid in ['{"selections":["999"]}', '{"selections":[1,"2"]}', '{"selections":[true]}',
                        '{"selections":[1.0]}', '{"selections":[0]}', '{"selections":["1"]}',
                        '{"selections":[],"selections":[1]}', '```json\n{"selections":[]}\n```',
                        '{"selections":[1],"reason":"extra"}']:
            with self.subTest(invalid=invalid):
                self.assertEqual(self.run_search(fixture, invalid).reason, 'ranker_invalid_response')

    def test_ranker_can_reject_all_on_complete_pool(self):
        result = self.run_search(Fixture({PAGES: {'results': [page(2)]}}), '{"selections":[]}')
        self.assertEqual(result.state, SearchState.VERIFIED_EMPTY)

    def test_http_failures_and_invalid_response_never_become_empty(self):
        for value, reason in [(HTTPError('secret', 401, '', {}, None), 'confluence_auth_required'),
                              (HTTPError('secret', 403, '', {}, None), 'confluence_forbidden'),
                              (HTTPError('secret', 429, '', {}, None), 'confluence_rate_limited'),
                              (TimeoutError('secret'), 'timeout'),
                              ({'results': None}, 'confluence_invalid_response')]:
            with self.subTest(reason=reason):
                result = self.run_search(Fixture({CQL: value}))
                self.assertEqual((result.state, result.reason), (SearchState.UNAVAILABLE, reason))
        self.assertEqual(self.rank_calls, [])

    def test_wrong_scope_expired_and_missing_auth_do_no_io(self):
        fixture = Fixture()
        for kwargs in (dict(scope=Scope(TARGET.cloud_id, '43', self.scope.profile_home)),
                       dict(deadline=monotonic() - 1), dict(auth=None)):
            self.assertEqual(self.run_search(fixture, **kwargs).state, SearchState.UNAVAILABLE)
        self.assertEqual(fixture.calls, [])

    def test_cursor_rebuilt_keeps_scope_filters_and_detects_cycles(self):
        link = {'next': '/wiki/api/v2/spaces/42/pages?cursor=abc&status=draft&limit=999'}
        fixture = Fixture({PAGES: {'results': [page(2)], '_links': link},
                           (PAGES, 'abc'): {'results': [page(3, parent='2')]}})
        result = self.run_search(fixture)
        self.assertEqual(result.hits[0].page_id, '3')
        self.assertIn((PAGES, {'cursor': ['abc'], 'limit': ['100'], 'status': ['current']}), fixture.calls)
        fixture.routes[(PAGES, 'abc')]['_links'] = link
        self.assertEqual(self.run_search(fixture).state, SearchState.UNAVAILABLE)

    def test_pool_caps_and_empty_from_incomplete_pool(self):
        fixture = Fixture({PAGES: {'results': [page(i) for i in range(1, 46)]},
                           CQL: {'results': [excerpt(i) for i in range(1, 26)],
                                 '_links': {'next': '/wiki/rest/api/search?cursor=more'}}})
        result = self.run_search(fixture)
        self.assertTrue(result.truncated)
        self.assertEqual(len(json.loads(self.rank_calls[-1][1][1]['content'])['candidates']), 40)
        result = self.run_search(fixture, '{"selections":[]}')
        self.assertEqual((result.state, result.reason), (SearchState.UNAVAILABLE, 'incomplete_search'))

    def test_foreign_page_in_either_model_source_is_not_a_candidate(self):
        fixture = Fixture({CQL: {'results': [excerpt(3)]}, '/api/v2/pages/3': page(3, space='43')})
        self.assertEqual(self.run_search(fixture).state, SearchState.UNAVAILABLE)
        self.assertEqual(self.rank_calls, [])

    def test_ranker_timeout_and_errors_never_retry_on_writer(self):
        fixture = Fixture({PAGES: {'results': [page(2)]}})
        for error, reason in [(TimeoutError(), 'timeout'), (RuntimeError('secret'), 'ranker_unavailable')]:
            self.assertEqual(self.run_search(fixture, error).reason, reason)
        self.assertEqual([call[0] for call in self.rank_calls], [RANKER, RANKER])

    def test_deadline_is_hard_even_if_transport_ignores_its_timeout(self):
        from central_brain.search import build_search_adapter

        entered, release = Event(), Event()

        def transport(*_):
            entered.set()
            release.wait(5)
            return {'cloudId': TARGET.cloud_id}

        adapter = build_search_adapter(self.config, self.home, AUTH, transport=transport)
        try:
            start = monotonic()
            result = adapter.search(self.scope, 'deploy', limit=3, deadline=start + 0.12)
            self.assertTrue(entered.is_set())
            self.assertEqual(result.reason, 'timeout')
            self.assertLess(monotonic() - start, 1)
            self.assertEqual(adapter.search(self.scope, 'deploy', limit=3,
                                            deadline=start + 2).reason, 'search_busy')
        finally:
            release.set()

    def test_cql_cursor_rebuilds_filter_and_keeps_first_excerpt(self):
        fixture = Fixture({PAGES: {'results': [page(2), page(3)]},
                           CQL: {'results': [excerpt(2, 'first')],
                                 '_links': {'next': '/wiki/rest/api/search?cursor=more&cql=foreign'}},
                           (CQL, 'more'): {'results': [excerpt(2, 'second'), excerpt(3)]}})
        result = self.run_search(fixture, '{"selections":["2","3"]}')
        queries = [params for path, params in fixture.calls if path == CQL]
        self.assertEqual(queries[0]['cql'], queries[1]['cql'])
        self.assertEqual(queries[1]['cursor'], ['more'])
        self.assertEqual([p.excerpt for p in result.hits], ['first', 'body'])
