"""Fail-closed search regressions with local HTTP, ranker, and TWG fixtures."""
import http.client
import json
import os
import subprocess
import sys
import unittest
from contextvars import ContextVar
from dataclasses import replace
from email.message import Message
from io import BytesIO
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import urlsplit
from unittest.mock import Mock, patch

from central_brain import search, search_model, search_twg, transport
from central_brain.contracts import ConfigV1, Scope, SearchResult, SearchState
from central_brain.onboarding import SetupError
from test_search_model import AUTH, CQL, PAGES, RANKER, TARGET, Fixture, excerpt, page
from test_search_twg import FAKE_TWG, hit, payload


HOME = Path('test-profile')
SCOPE = Scope.bind(HOME, TARGET)
MODEL_CONFIG = ConfigV1(TARGET, ranker=RANKER)


class HttpResponse(BytesIO):
    def __init__(self, body, status, content_type, links):
        super().__init__(body)
        self.status = status
        self.headers = Message()
        self.headers['Content-Type'] = content_type
        for link in links:
            self.headers['Link'] = link


class HttpSearchTests(unittest.TestCase):
    url = 'https://example.invalid/search'

    def response(self, body=b'{"results":[]}', *, status=200, content_type='application/json', links=(), auth=None):
        response = HttpResponse(body, status, content_type, links)
        opener = Mock()
        opener.open.return_value = response
        with patch.object(transport, 'build_opener', return_value=opener) as factory:
            data = search.get_search_json(self.url, auth, 1.25)
        self.assertIsInstance(factory.call_args.args[0], transport.NoRedirect)
        self.assertTrue(response.closed)
        request = opener.open.call_args.args[0]
        self.assertEqual((request.full_url, request.get_method()), (self.url, 'GET'))
        self.assertEqual(request.get_header('Accept'), 'application/json')
        self.assertEqual(opener.open.call_args.kwargs, {'timeout': 1.25})
        return data, request


    def test_anonymous_response_does_not_send_authorization(self):
        data, request = self.response(content_type='application/json; charset=utf-8')
        self.assertEqual(data, {'results': []})
        self.assertIsNone(request.get_header('Authorization'))

    def test_authenticated_response_preserves_matching_pagination_metadata(self):
        data, request = self.response(
            b'{"_links":{"next":"/next?cursor=a","self":"/search"}}',
            links=('</prev>; rel="prev"', '</next?cursor=a>; rel="next"'),
            auth=('a', 'b'),
        )
        self.assertEqual(data['_links'], {'next': '/next?cursor=a', 'self': '/search'})
        self.assertEqual(request.get_header('Authorization'), 'Basic YTpi')

    def test_link_header_supplies_next_when_body_has_none(self):
        data, _ = self.response(links=('</next?cursor=a>; rel=next',))
        self.assertEqual(data['_links'], {'next': '/next?cursor=a'})

    def test_invalid_http_representations_cannot_prove_empty(self):
        for kwargs, reason in (
            ({'status': 204}, 'Unexpected search content type or status'),
            ({'content_type': 'text/html'}, 'Unexpected search content type or status'),
            ({'body': b'{"_links":{"next":"/body"}}', 'links': ('</header>; rel=next',)},
             'Conflicting pagination metadata'),
            ({'links': ('</same>; rel=next', '</same>; rel=next')}, 'Conflicting pagination metadata'),
        ):
            with self.subTest(reason=reason, case=tuple(kwargs)):
                with self.assertRaisesRegex(SetupError, f'^{reason}$'):
                    self.response(**kwargs)

    def test_oversized_body_is_rejected_before_parsing(self):
        with patch.object(search, 'strict_json') as parse, self.assertRaises(transport.ResponseTooLarge):
            self.response(b' ' * 2_000_001)
        parse.assert_not_called()

    def test_non_json_numeric_constants_are_rejected(self):
        for constant in (b'NaN', b'Infinity', b'-Infinity'):
            with self.subTest(constant=constant):
                with self.assertRaisesRegex(ValueError, '^Non-JSON numeric constant$'):
                    self.response(b'{"size":' + constant + b'}')


class BoundSearchTests(unittest.TestCase):
    def build(self, transport, **kwargs):
        return search.build_search_adapter(MODEL_CONFIG, HOME, AUTH, transport=transport, **kwargs)

    def invoke(self, adapter, *, query='deploy', limit=5, deadline=None):
        return adapter.search(SCOPE, query, limit=limit,
                              deadline=monotonic() + 5 if deadline is None else deadline)

    def test_invalid_requests_stop_before_any_io(self):
        fixture, rank = Fixture(), Mock()
        adapter = self.build(fixture, rank=rank)
        for args in (dict(query=1), dict(query=' '), dict(query='a\nb'), dict(query='x' * 1001),
                     dict(limit=True), dict(limit=101), dict(deadline='tomorrow')):
            with self.subTest(args=args):
                self.assertEqual(self.invoke(adapter, **args),
                                 SearchResult(SearchState.UNAVAILABLE, reason='invalid_search_request'))
        self.assertEqual(fixture.calls, [])
        rank.assert_not_called()

    def test_malformed_pagination_cannot_prove_empty(self):
        for link in (42, 'x\n', 'x' * 8193, 'https://other.invalid' + PAGES + '?cursor=a',
                     PAGES + '?cursor=a#f', PAGES + '?cursor=', PAGES + '?cursor=a&cursor=b'):
            with self.subTest(link=str(link)[:100]):
                fixture = Fixture({PAGES: {'results': [page(1)], '_links': {'next': link}}})
                self.assertEqual(self.invoke(self.build(fixture)).reason, 'confluence_invalid_response')
                self.assertEqual([path for path, _ in fixture.calls].count(PAGES), 1)
                self.assertNotIn(CQL, [path for path, _ in fixture.calls])

    def test_transport_failures_return_fixed_diagnostics(self):
        for error, reason in ((URLError(TimeoutError('private')), 'timeout'),
                              (URLError('private'), 'confluence_transport_error'),
                              (http.client.BadStatusLine('private'), 'confluence_transport_error'),
                              (RuntimeError('private'), 'search_unavailable')):
            with self.subTest(error=type(error), reason=reason):
                fixture = Fixture({PAGES: error})
                self.assertEqual(self.invoke(self.build(fixture)), SearchResult(SearchState.UNAVAILABLE, reason=reason))
                self.assertEqual(fixture.calls[-1][0], PAGES)

    def test_identity_mismatch_stops_before_inventory(self):
        for path, response, expected_calls in (
            ('/_edge/tenant_info', {'cloudId': 'foreign'}, ['/_edge/tenant_info']),
            ('/rest/api/user/current', {'type': 'known', 'accountId': 'foreign'},
             ['/_edge/tenant_info', '/rest/api/user/current']),
        ):
            with self.subTest(path=path):
                seen = []
                fixture = Fixture()

                def transport(url, auth, timeout):
                    seen.append(urlsplit(url).path.split('/wiki')[-1])
                    return response if seen[-1] == path else fixture(url, auth, timeout)

                self.assertEqual(self.invoke(self.build(transport)).reason, 'confluence_binding_mismatch')
                self.assertEqual(seen, expected_calls)

    def test_blank_or_non_string_title_is_not_a_candidate(self):
        for title in ('  ', None):
            with self.subTest(title=title):
                rank = Mock()
                adapter = self.build(Fixture({PAGES: {'results': [page(1, title)]}}), rank=rank)
                self.assertEqual(self.invoke(adapter).reason, 'confluence_invalid_response')
                rank.assert_not_called()

    def test_foreign_scope_cannot_trigger_label_readback(self):
        fixture = Fixture()
        reader = search.Reader(TARGET, SCOPE, AUTH, fixture, monotonic() + 5)
        candidate = reader.candidate(page(1))
        with self.assertRaisesRegex(search.SearchFailure, '^confluence_binding_mismatch$'):
            reader.evidence(replace(candidate, scope=replace(SCOPE, space_id='43')))
        self.assertFalse(any(path.endswith('/labels') for path, _ in fixture.calls))

    def test_invalid_label_collection_invalidates_selected_hits(self):
        label = {'name': 'evidence-confirmed', 'prefix': 'global'}
        for rows in ([label] * 51, [dict(label, prefix=None)]):
            with self.subTest(count=len(rows)):
                fixture = Fixture({PAGES: {'results': [page(1)]}, '/api/v2/pages/1/labels': {'results': rows}})
                result = self.invoke(self.build(fixture, rank=Mock(return_value='{"selections":[1]}'),
                                                with_evidence=True))
                self.assertEqual(result, SearchResult(SearchState.UNAVAILABLE, reason='confluence_invalid_response'))

    def test_thread_start_failure_does_not_leave_binding_busy(self):
        fixture = Fixture()
        adapter = self.build(fixture)
        with patch.object(search.threading, 'Thread', side_effect=RuntimeError('thread unavailable')):
            self.assertEqual(self.invoke(adapter).reason, 'search_unavailable')
        self.assertEqual(fixture.calls, [])
        self.assertEqual(self.invoke(adapter).state, SearchState.VERIFIED_EMPTY)

    def test_default_ranker_uses_calling_profile_context(self):
        profile = ContextVar('test_profile')
        constants = SimpleNamespace(get_hermes_home=profile.get)
        fixture = Fixture({PAGES: {'results': [page(1)]}})
        with patch.dict(sys.modules, {'hermes_constants': constants}), patch.object(
                search_model, 'hermes_rank', return_value='{"selections":[1]}') as rank:
            adapter = self.build(fixture)
            token = profile.set(HOME / 'foreign')
            try:
                self.assertEqual(self.invoke(adapter).reason, 'scope_mismatch')
                rank.assert_not_called()
                profile.set(HOME)
                result = self.invoke(adapter)
            finally:
                profile.reset(token)
        self.assertEqual([item.page_id for item in result.hits], ['1'])
        rank.assert_called_once()
        self.assertEqual(rank.call_args.args[0], RANKER)


class ModelSearchEdgeTests(unittest.TestCase):
    def search(self, fixture, *, query='deploy', answer='{"selections":[1]}', config=MODEL_CONFIG):
        rank = Mock(side_effect=answer) if isinstance(answer, Exception) else Mock(return_value=answer)
        adapter = search.build_search_adapter(config, HOME, AUTH, transport=fixture, rank=rank)
        result = adapter.search(SCOPE, query, limit=5, deadline=monotonic() + 5)
        return result, rank

    def test_bm25_ignores_missing_query_terms(self):
        fixture = Fixture({PAGES: {'results': [page(1, 'Other guide'), page(2)]}})
        result, _ = self.search(fixture, query='deploy nonexistent')
        self.assertEqual([item.page_id for item in result.hits], ['2'])

    def test_invalid_inventory_stops_before_ranker(self):
        for data in ({'results': [page(1)], 'size': True}, {'results': [page(1)], 'size': 0},
                     {'results': [page(1, parent='1')]}, {'results': [page(1), page(1, 'Changed')]},
                     {'results': [page(1), page(1, parent='2')]}):
            with self.subTest(data=data):
                fixture = Fixture({PAGES: data})
                result, rank = self.search(fixture)
                self.assertEqual(result.reason, 'confluence_invalid_response')
                self.assertEqual(fixture.calls[-1][0], PAGES)
                rank.assert_not_called()

    def test_inventory_batch_limit_does_not_treat_unproven_leaves_as_candidates(self):
        routes = {(PAGES, str(i) if i else ''): {'results': [page(i + 1)], 'size': 1,
                                                  '_links': {'next': f'{PAGES}?cursor={i + 1}'}}
                  for i in range(search_model.PAGE_BATCHES)}
        fixture = Fixture(routes)
        result, rank = self.search(fixture)
        self.assertEqual(result, SearchResult(SearchState.UNAVAILABLE, reason='incomplete_search'))
        self.assertEqual([path for path, _ in fixture.calls].count(PAGES), search_model.PAGE_BATCHES)
        self.assertEqual(fixture.calls[-1][0], CQL)
        rank.assert_not_called()

    def test_cql_query_without_usable_terms_is_rejected_before_cql(self):
        for query in ('---', 'a' * 65):
            with self.subTest(query=query):
                fixture = Fixture()
                result, rank = self.search(fixture, query=query)
                self.assertEqual(result.reason, 'invalid_search_request')
                self.assertEqual(fixture.calls[-1][0], PAGES)
                rank.assert_not_called()

    def test_invalid_cql_content_never_reaches_hydration_or_ranker(self):
        for row in (excerpt(1, None), dict(excerpt(1), content={'id': '1', 'type': 'blog', 'status': 'current'}),
                    dict(excerpt(1), content={'id': '1', 'type': 'page', 'status': 'draft'})):
            with self.subTest(row=row):
                fixture = Fixture({CQL: {'results': [row]}})
                result, rank = self.search(fixture)
                self.assertEqual(result.reason, 'confluence_invalid_response')
                self.assertEqual(fixture.calls[-1][0], CQL)
                rank.assert_not_called()

    def test_cql_excerpt_cap_can_be_crossed_mid_batch(self):
        cap = search_model.EXCERPT_CAP
        routes = {CQL: {'results': [excerpt(i) for i in range(1, cap)],
                        '_links': {'next': f'{CQL}?cursor=more'}},
                  (CQL, 'more'): {'results': [excerpt(cap), excerpt(cap + 1)]}}
        routes.update({f'/api/v2/pages/{i}': page(i) for i in range(1, cap + 2)})
        fixture = Fixture(routes)
        result, rank = self.search(fixture, answer=f'{{"selections":["{cap}"]}}')
        self.assertEqual([item.page_id for item in result.hits], [str(cap)])
        self.assertTrue(result.truncated)
        self.assertNotIn(f'/api/v2/pages/{cap + 1}', [path for path, _ in fixture.calls])
        rank.assert_called_once()

    def test_ranker_answer_size_type_and_duplicate_ids_are_validated(self):
        fixture = Fixture({PAGES: {'results': [page(1), page(2)]}})
        for answer in (b'{"selections":[1]}', '{"selections":[1]}' + ' ' * 4096, '{"selections":[1,"1"]}'):
            with self.subTest(answer=str(answer)[:40]):
                result, rank = self.search(fixture, answer=answer)
                self.assertEqual(result.reason, 'ranker_invalid_response')
                rank.assert_called_once()

    def test_missing_ranker_fails_before_fetching_inventory(self):
        fixture = Fixture()
        result, rank = self.search(fixture, config=ConfigV1(TARGET))
        self.assertEqual(result.reason, 'ranker_not_configured')
        self.assertEqual(len(fixture.calls), 3)  # Binding checks only.
        rank.assert_not_called()

    def test_ranker_explicit_failure_survives_without_retry(self):
        result, rank = self.search(Fixture({PAGES: {'results': [page(1)]}}),
                                   answer=search.SearchFailure('ranker_forbidden'))
        self.assertEqual(result, SearchResult(SearchState.UNAVAILABLE, reason='ranker_forbidden'))
        rank.assert_called_once()

    def test_hermes_rank_requires_exactly_one_completion_choice(self):
        choice = SimpleNamespace(finish_reason='stop', message=SimpleNamespace(content='{"selections":[]}'))
        create = Mock()
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        resolver = SimpleNamespace(_normalize_aux_provider=lambda provider: provider,
                                   resolve_provider_client=lambda provider, model: (client, model))
        auth = SimpleNamespace(PROVIDER_REGISTRY={})
        target = replace(RANKER, provider='openrouter')
        with patch.dict(sys.modules, {'agent.auxiliary_client': resolver, 'hermes_cli.auth': auth}):
            for choices in ([], [choice, choice]):
                with self.subTest(count=len(choices)):
                    create.reset_mock()
                    create.return_value = SimpleNamespace(choices=choices)
                    with self.assertRaisesRegex(search.SearchFailure, '^ranker_invalid_response$'):
                        search_model.hermes_rank(target, [], monotonic() + 5)
                    create.assert_called_once()


class TwgEdgeTests(unittest.TestCase):
    def invoke(self, responses, fixture=None, *, path=FAKE_TWG):
        runner = Mock(side_effect=responses)
        fixture = Fixture() if fixture is None else fixture
        adapter = search.build_search_adapter(ConfigV1(TARGET, search_backend='twg'), HOME, AUTH,
                                              transport=fixture, twg_run=runner, twg_find=lambda _: path)
        return adapter.search(SCOPE, 'deploy', limit=5, deadline=monotonic() + 5), runner

    def test_malformed_success_and_gap_metadata_are_rejected(self):
        for data in ([], dict(payload(), ok=False), dict(payload(), error='private'),
                     dict(payload(), data=payload()), {'data': []}, payload(warnings='private')):
            with self.subTest(data=data):
                fixture = Fixture()
                result, runner = self.invoke([search_twg.CommandResult(0, raw, b'') for raw in (
                    b'1.4.5', b'{"data":{"accountId":"fixture"}}', json.dumps(data).encode())], fixture)
                self.assertEqual(result, SearchResult(SearchState.UNAVAILABLE, reason='twg_invalid_response'))
                self.assertEqual(runner.call_count, 3)
                self.assertEqual(len(fixture.calls), 3)  # No page hydration.

    def test_oversized_injected_output_is_rejected_before_next_command(self):
        cap = search_twg.MAX_OUTPUT
        result, runner = self.invoke([search_twg.CommandResult(0, b'1.4.5', b'x' * (cap - 4))])
        self.assertEqual(result.reason, 'twg_output_limit')
        runner.assert_called_once()

    def test_invalid_profile_is_rejected_before_launch(self):
        runner, finder = Mock(), Mock()
        for profile in ('', '-flag', 'two words', 'p' * 65, None):
            with self.subTest(profile=profile):
                with self.assertRaisesRegex(ValueError, '^Invalid TWG login profile name$'):
                    search_twg.TwgSearch(run=runner, find=finder, profile=profile)
        runner.assert_not_called()
        finder.assert_not_called()

    def test_windows_batch_launcher_is_rejected_before_command_invocation(self):
        # Simulate the platform without changing the process-wide os.name.
        with patch.object(search_twg, 'os', SimpleNamespace(name='nt', path=os.path)):
            result, runner = self.invoke([], path='twg.cmd')
        self.assertEqual(result.reason, 'twg_unsupported_launcher')
        runner.assert_not_called()

    def test_viewpage_url_accepts_canonical_single_numeric_id(self):
        item = dict(hit(3), id=3, spaceId=42, cloudId=TARGET.cloud_id,
                    url=TARGET.site + '/wiki/pages/viewpage.action?pageId=3')
        self.assertEqual(search_twg.page_id(item, TARGET), '3')

    def test_locator_rejects_malformed_urls_and_conflicting_identity(self):
        view = TARGET.site + '/wiki/pages/viewpage.action'
        for item, reason in (
            (dict(hit(3), type='blog'), 'twg_scope_mismatch'),
            (dict(hit(3), url=None), 'twg_invalid_response'),
            (dict(hit(3), url=TARGET.site + '/wiki\\pages/3'), 'twg_invalid_response'),
            (dict(hit(3), url=view + '?pageId=3&pageId=4'), 'twg_invalid_response'),
            (dict(hit(3), url=view + '?pageId=03'), 'twg_invalid_response'),
            (dict(hit(3), id=4), 'twg_scope_mismatch'),
            (hit(3, cloudId='foreign'), 'twg_scope_mismatch'),
            (hit(3, spaceId=True), 'twg_scope_mismatch'),
        ):
            with self.subTest(item=item):
                with self.assertRaisesRegex(search.SearchFailure, f'^{reason}$'):
                    search_twg.page_id(item, TARGET)

    def test_command_launch_oserror_is_sanitized(self):
        with patch.object(search_twg.subprocess, 'Popen', side_effect=OSError('private path')):
            with self.assertRaisesRegex(search.SearchFailure, '^twg_launch_failed$'):
                search_twg.run_command([FAKE_TWG], monotonic() + 5)

    def test_command_pipe_error_discards_partial_output_and_kills_child(self):
        class BrokenPipe(BytesIO):
            def read(self, size=-1):
                raise OSError('private pipe')

        process = Mock(stdout=BrokenPipe(), stderr=BytesIO(b'partial output'))
        process.poll.return_value = None
        with patch.object(search_twg.subprocess, 'Popen', return_value=process):
            with self.assertRaisesRegex(search.SearchFailure, '^twg_pipe_error$'):
                search_twg.run_command([FAKE_TWG], monotonic() + 5)
        process.kill.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=0.2)

    def test_command_wait_timeout_survives_cleanup_wait_timeout(self):
        process = Mock(stdout=BytesIO(b'completed pipe'), stderr=BytesIO())
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired([FAKE_TWG], 5),
                                    subprocess.TimeoutExpired([FAKE_TWG], 0.2)]
        with patch.object(search_twg.subprocess, 'Popen', return_value=process):
            with self.assertRaisesRegex(search.SearchFailure, '^timeout$'):
                search_twg.run_command([FAKE_TWG], monotonic() + 5)
        process.kill.assert_called_once_with()
        self.assertGreater(process.wait.call_args_list[0].kwargs['timeout'], 0)
        self.assertEqual(process.wait.call_args_list[1].kwargs, {'timeout': 0.2})
