"""Offline regression tests for fail-closed observation and recall paths."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from central_brain.contracts import FeatureFlags, RecallState, SearchResult, SearchState
from central_brain.observation_publisher import ObservationPublisher, RequestFailure, request_json
from central_brain.observation_runtime import Journal, capture, run_observation
from central_brain.observation_writer import (DIRTY_BINDING, ObservationError, ObservationWriter, marked_brief,
                                              valid_finding)
from central_brain.recall import MAX_INPUT_CHARS, MAX_QUERY_CHARS, TurnRecall
from test_observation_runtime import CAPTURE, REPLY
from test_observation_runtime import searching
from test_publisher import FINDING, KEY, FakeConfluence
from test_recall import QUERY, SCOPE as RECALL_SCOPE, Search
from test_writer import BRIEF, CFG, RELATED, SCOPE, SHA, TARGET, TURN, deadline, model


URL = 'https://fixture.atlassian.net/wiki/api/v2/pages'
AUTH = ('pub@example.invalid', 'fixture-pub')


class PublisherTransportTests(unittest.TestCase):
    def setUp(self):
        opener = patch('central_brain.transport.build_opener')
        self.open = opener.start().return_value.open
        self.addCleanup(opener.stop)

    def response(self, body, *links):
        response = self.open.return_value.__enter__.return_value
        response.headers = Message()
        for link in links:
            response.headers['Link'] = link
        response.read.return_value = body
        return response

    def test_serializes_authenticated_write_and_surfaces_next_link(self):
        response = self.response(b'{"results": []}', '<first>; rel="prev"', '<later>; rel="next"')
        payload = {'title': 'Résumé'}
        self.assertEqual(request_json('POST', URL, AUTH, payload, 30),
                         {'results': [], '_pagination_header': True})
        request = self.open.call_args.args[0]
        self.assertEqual(request.full_url, URL)
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(request.get_header('Authorization'), 'Basic cHViQGV4YW1wbGUuaW52YWxpZDpmaXh0dXJlLXB1Yg==')
        self.assertEqual(request.get_header('Content-type'), 'application/json')
        self.assertEqual(json.loads(request.data), payload)
        self.assertEqual(self.open.call_args.kwargs, {'timeout': 8})
        response.read.assert_called_once_with(1_000_001)

    def test_get_without_credentials_preserves_unpaginated_and_nonobject_results(self):
        for body, link, expected in ((b'{}', '<older>; rel="prev"', {}),
                                     (b'[]', '<later>; rel="next"', [])):
            with self.subTest(body=body):
                self.response(body, link)
                self.assertEqual(request_json('GET', URL, None, None, 2), expected)
                request = self.open.call_args.args[0]
                self.assertEqual(request.header_items(), [('Accept', 'application/json')])
                self.assertIsNone(request.data)
                self.assertEqual(self.open.call_args.kwargs, {'timeout': 2})

    def test_rejects_oversized_response_before_parsing(self):
        body = b'{}' + b' ' * 999_998
        self.response(body)
        self.assertEqual(request_json('GET', URL, None, None, 2), {})
        self.response(body + b' ')
        with patch('central_brain.observation_publisher.json.loads') as parse:
            with self.assertRaises(RequestFailure):
                request_json('GET', URL, None, None, 2)
        parse.assert_not_called()

    def test_no_content_answer_is_an_empty_object(self):
        response = self.response(b'')
        response.status = 204
        self.assertEqual(request_json('DELETE', URL, AUTH, None, 2), {})

    def test_malformed_response_reports_invalid_json(self):
        self.response(b'{')
        with self.assertRaisesRegex(RequestFailure, '^confluence_invalid_json$') as raised:
            request_json('GET', URL, None, None, 2)
        self.assertIsNone(raised.exception.status)

    def test_maps_http_and_connection_failures_without_leaking_details(self):
        stream = MagicMock()
        for error, code, status in ((HTTPError(URL, 429, 'internal detail', Message(), stream),
                                     'confluence_http_429', 429),
                                    (URLError('internal detail'), 'confluence_unavailable', None)):
            with self.subTest(code=code):
                self.open.side_effect = error
                with self.assertRaises(RequestFailure) as raised:
                    request_json('GET', URL, None, None, 2)
                self.assertEqual(str(raised.exception), code)
                self.assertEqual(raised.exception.status, status)
        stream.close.assert_called_once_with()


class PublisherSafetyTests(unittest.TestCase):
    def publish(self, transport, *, auth=AUTH, reader='fixture-reader', finding=FINDING, key=KEY, reserve=None):
        publisher = ObservationPublisher(CFG, SCOPE, auth, reader, transport, reserve=reserve)
        return publisher.publish(SCOPE, finding, idempotency_key=key, deadline=deadline())

    def test_invalid_publication_inputs_never_touch_transport(self):
        api = Mock()
        for kwargs, code in (
            ({'auth': None}, 'publisher_credentials_missing'),
            ({'reader': ''}, 'publisher_credentials_missing'),
            ({'auth': ('not-an-email', 'fixture-pub')}, 'publisher_credentials_invalid'),
            ({'auth': (5, 'fixture-pub')}, 'publisher_credentials_invalid'),
            ({'key': 'A' * 64}, 'invalid_idempotency_key'),
            ({'key': None}, 'invalid_idempotency_key'),
            ({'finding': replace(FINDING, observation='Contact person@example.invalid about the parser.')},
             'invalid_finding'),
            ({'finding': replace(FINDING, related_page_ids=('41', '41'))}, 'invalid_finding'),
            ({'finding': replace(FINDING, evidence='measured')}, 'invalid_finding'),
            ({'finding': replace(FINDING, node='Kherep')}, 'invalid_finding'),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ObservationError, f'^{code}$'):
                self.publish(api, **kwargs)
        api.assert_not_called()

    def test_finding_validation_closes_every_metadata_field(self):
        nodes = TARGET.nodes
        self.assertTrue(valid_finding(FINDING, nodes))
        bound = f'fixture-repo@{SHA}'
        self.assertTrue(valid_finding(replace(FINDING, evidence='confirmed', revisions=(bound,)), nodes))
        self.assertTrue(valid_finding(replace(FINDING, revisions=(bound, DIRTY_BINDING)), nodes))
        for changes in ({'evidence': 'confirmed'}, {'evidence': 'refuted'},
                        {'evidence': 'confirmed', 'revisions': (DIRTY_BINDING,)},
                        {'revisions': (bound + ' (no exact binding: dirty tree)',)},
                        {'revisions': [bound]}, {'revisions': (bound, bound)}, {'revisions': ('fixture-repo@abc',)},
                        {'revisions': (5,)}, {'node': None}, {'session_id': 'Upper-Case'}, {'session_id': None},
                        {'turn_id': 'turn-1'}, {'observed_at': '2026-01-02 03:04:05'}, {'observed_at': None},
                        {'writer': ''}, {'writer': 'x' * 401}, {'writer': 'line\nbreak'}, {'writer': None}):
            with self.subTest(changes=changes):
                self.assertFalse(valid_finding(replace(FINDING, **changes), nodes))
        self.assertFalse(valid_finding(object(), nodes))

    def test_incomplete_or_ambiguous_lookup_never_creates(self):
        title = 'The parser accepts an empty list without a fallback'
        match = {'id': '90', 'spaceId': TARGET.space_id, 'title': title}
        for lookup, code in (
            ({'results': [], '_pagination_header': True}, 'incomplete_readback'),
            ({'results': [], '_links': {'next': '/next'}}, 'incomplete_readback'),
            ({'results': [match, dict(match, id='91')]}, 'publication_lookup_mismatch'),
            ({'results': [dict(match, title='Different title')]}, 'publication_lookup_mismatch'),
            ({'results': [dict(match, spaceId='99')]}, 'publication_lookup_mismatch'),
            ({'results': 'invalid'}, 'confluence_binding_or_readback_invalid'),
        ):
            with self.subTest(lookup=lookup):
                api = FakeConfluence()

                def transport(method, url, auth, payload, timeout):
                    if method == 'GET' and urlsplit(url).path.endswith('/api/v2/pages'):
                        return lookup
                    return api(method, url, auth, payload, timeout)

                with self.assertRaisesRegex(ObservationError, f'^{code}$'):
                    self.publish(transport)
                self.assertFalse(any(method == 'POST' for method, *_ in api.calls))

    def test_duplicate_requires_readable_current_page_in_space(self):
        api = FakeConfluence()
        self.publish(api)
        for change, code in (({'status': 'archived'}, 'page_readback_mismatch'),
                             ({'body': {}}, 'confluence_binding_or_readback_invalid'),
                             ({'body': {'atlas_doc_format': {'value': None}}}, 'body_readback_mismatch')):
            with self.subTest(change=change):
                original = dict(api.pages['90'])
                api.pages['90'].update(change)
                with self.assertRaisesRegex(ObservationError, f'^{code}$'):
                    self.publish(api)
                api.pages['90'] = original

    def test_receipt_is_withheld_when_final_tenant_binding_changes(self):
        api = FakeConfluence()
        tenant_reads = []

        def transport(method, url, auth, payload, timeout):
            result = api(method, url, auth, payload, timeout)
            if url.endswith('/_edge/tenant_info'):
                tenant_reads.append(auth)
                if len(tenant_reads) == 2:
                    return {'cloudId': 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'}
            return result

        with self.assertRaisesRegex(ObservationError, '^site_mismatch$'):
            self.publish(transport)
        self.assertEqual(tenant_reads, [None, None])
        self.assertEqual(list(api.pages), ['90'])
        self.assertEqual([path for method, path, *_ in api.calls if method == 'POST'],
                         ['/api/v2/pages', '/rest/api/content/90/label'])

    def test_malformed_create_answer_is_unknown(self):
        api = FakeConfluence()

        def transport(method, url, auth, payload, timeout):
            result = api(method, url, auth, payload, timeout)
            return {'id': 'not-a-number'} if method == 'POST' else result

        with self.assertRaisesRegex(ObservationError, '^publication_unknown$'):
            self.publish(transport)

    def test_unexpected_readback_shape_is_quarantined(self):
        from central_brain.observation_publisher import QuarantineError
        api = FakeConfluence()

        def transport(method, url, auth, payload, timeout):
            result = api(method, url, auth, payload, timeout)
            if method == 'GET' and urlsplit(url).path.endswith('/pages/90'):
                return dict(result, body={'atlas_doc_format': {'value': '{'}})
            return result

        with self.assertRaises(QuarantineError) as raised:
            self.publish(transport)
        self.assertEqual((raised.exception.code, raised.exception.verified), ('page_readback_invalid', True))


class ObservationAdmissionTests(unittest.TestCase):
    def test_capture_rejects_noncanonical_nonce_and_handles_crlf(self):
        for nonce in ('invalid', '00000000-0000-0000-0000-000000000000', CAPTURE.split()[-1].upper()):
            with self.subTest(nonce=nonce):
                self.assertIsNone(capture('primary', 'Central Brain capture: ' + nonce, REPLY, None))
        self.assertEqual(capture('primary', CAPTURE + '\r\nOther text', REPLY, {}), (CAPTURE.split()[-1], BRIEF))

    def test_initial_consent_or_config_failure_stops_before_search_or_model(self):
        for config, current in ((replace(CFG, features=FeatureFlags()), True), (CFG, False)):
            with self.subTest(current=current):
                complete, factory, search = Mock(), Mock(), searching()
                with self.assertRaisesRegex(ObservationError, '^auto_write_disabled_or_reconfigured$'):
                    run_observation(config, SCOPE, TURN, complete, factory, search=search,
                                    is_current=lambda: current, deadline=deadline())
                complete.assert_not_called()
                factory.assert_not_called()
                search.search.assert_not_called()

    def test_invalid_journal_database_fails_closed_without_replacing_data(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp)
            database = profile / 'central-brain-publications.sqlite3'
            original = b'not a database' * 100
            database.write_bytes(original)
            with self.assertRaisesRegex(ObservationError, '^publication_journal_unavailable$'):
                Journal(profile).reserve(KEY, deadline())
            self.assertEqual(database.read_bytes(), original)


class WriterSafetyTests(unittest.TestCase):
    def test_wrong_binding_or_invalid_input_does_not_call_model(self):
        complete = Mock()
        with self.assertRaisesRegex(ObservationError, '^scope_mismatch$'):
            ObservationWriter(CFG, replace(SCOPE, space_id='99'), complete)
        for config, evidence, cutoff, code in (
            (CFG, replace(TURN, measured=1), deadline(), 'invalid_evidence'),
            (CFG, replace(TURN, related_pages=(RELATED, RELATED)), deadline(), 'invalid_evidence'),
            (CFG, replace(TURN, related_pages=[RELATED]), deadline(), 'invalid_evidence'),
            (CFG, replace(TURN, related_pages=(replace(RELATED, title='Line\nbreak'),)), deadline(), 'invalid_evidence'),
            (CFG, replace(TURN, related_pages=(replace(RELATED, scope=replace(SCOPE, space_id='9')),)), deadline(),
             'invalid_evidence'),
            (CFG, replace(TURN, related_pages=('41',)), deadline(), 'invalid_evidence'),
            (CFG, replace(TURN, captured_at='yesterday'), deadline(), 'invalid_evidence'),
            (CFG, replace(TURN, captured_at=None), deadline(), 'invalid_evidence'),
            (CFG, replace(TURN, session_id='Session With Spaces'), deadline(), 'session_label_unavailable'),
            (CFG, replace(TURN, session_id=None), deadline(), 'session_label_unavailable'),
            (replace(CFG, writer=None, features=FeatureFlags()), TURN, deadline(), 'writer_not_configured'),
            (replace(CFG, search_backend='twg', features=FeatureFlags(), target=replace(TARGET, nodes={})), TURN,
             deadline(), 'writer_not_configured'),
            (CFG, TURN, 0, 'deadline_exceeded'),
            (CFG, TURN, float('inf'), 'deadline_exceeded'),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(ObservationError, f'^{code}$'):
                ObservationWriter(config, SCOPE, complete).extract(evidence, deadline=cutoff)
        complete.assert_not_called()

    def test_rejects_nontext_and_oversized_assistant_replies(self):
        self.assertIsNone(marked_brief(None))
        self.assertIsNone(marked_brief(REPLY + '\n' + 'x' * 32_769))

    def test_provider_failure_surfaces_only_stable_error_code(self):
        complete = Mock(side_effect=RuntimeError('private model detail'))
        with self.assertRaisesRegex(ObservationError, '^writer_model_unavailable$') as raised:
            ObservationWriter(CFG, SCOPE, complete).extract(TURN, deadline=deadline())
        self.assertTrue(raised.exception.__suppress_context__)
        complete.assert_called_once()

    def test_rejects_unusable_ambiguous_or_malformed_model_output(self):
        for output in (None, ' ' * 4097, '{', '{"findings": [], "findings": []}',
                       '{"findings": [{"quote": "bad", "quote": "replacement"}]}'):
            with self.subTest(output=str(output)[:80]):
                complete = model({'findings': []})
                complete.return_value.text = output
                with self.assertRaisesRegex(ObservationError, '^invalid_model_schema$'):
                    ObservationWriter(CFG, SCOPE, complete).extract(TURN, deadline=deadline())


class RecallBoundaryTests(unittest.TestCase):
    session = 'fixture-session'

    def setUp(self):
        self.search = Search(RECALL_SCOPE)

    def make_recall(self, build=None, **kwargs):
        return TurnRecall(RECALL_SCOPE, self.session, build or (lambda: self.search),
                          enabled=True, primary=True, **kwargs)

    def turn(self, recall, query=QUERY):
        recall.start(query)
        return recall.prefetch(query, self.session)

    def test_input_size_and_type_rejections_do_not_build_adapter(self):
        build = Mock()
        recall = self.make_recall(build)
        for query in (None, QUERY + 'x' * MAX_INPUT_CHARS):
            with self.subTest(is_text=isinstance(query, str)):
                self.assertEqual(self.turn(recall, query).reason, 'private_input')
        build.assert_not_called()

    def test_query_is_truncated_at_word_boundary_or_hard_limit(self):
        recall = self.make_recall()
        first_word = 'x' * (MAX_QUERY_CHARS - 10)
        for query, expected in ((first_word + ' ' + 'y' * 100, first_word),
                                ('z' * (MAX_QUERY_CHARS + 30), 'z' * MAX_QUERY_CHARS)):
            with self.subTest(expected_length=len(expected)):
                self.assertEqual(self.turn(recall, 'Work brief: ' + query).state, RecallState.HITS)
                self.assertEqual(self.search.calls[-1][1], expected)

    def test_duplicate_locators_do_not_displace_a_distinct_source(self):
        hit, = self.search.result.hits
        self.search.result = SearchResult(SearchState.HITS, (hit, replace(hit, title='Duplicate'),
                                                           replace(hit, page_id='43')))
        result = self.turn(self.make_recall(site=TARGET.site))
        self.assertEqual([(source.page_id, source.title) for source in result.sources],
                         [('42', hit.title), ('43', hit.title)])
        self.assertEqual([row['url'] for row in json.loads(result.context.splitlines()[1])],
                         [TARGET.site + '/wiki/pages/viewpage.action?pageId=' + page for page in ('42', '43')])

    def test_no_context_is_exposed_when_even_minimal_locator_exceeds_budget(self):
        result = self.turn(self.make_recall(token_budget=1))
        self.assertEqual((result.state, result.reason), (RecallState.UNAVAILABLE, 'context_budget'))
        self.assertEqual((result.sources, result.context), ((), ''))

    def test_session_switch_inside_adapter_cannot_clear_outer_turn(self):
        original = self.search.search
        recall = self.make_recall()

        def search(*args, **kwargs):
            recall.switch('nested-session')
            return original(*args, **kwargs)

        self.search.search = search
        result = self.turn(recall)
        self.assertEqual(result.state, RecallState.HITS)
        self.assertEqual(recall.prefetch(QUERY, self.session), result)
        self.assertEqual(recall.prefetch(QUERY, 'nested-session').reason, 'no_turn')

    def test_same_turn_prefetch_does_not_wait_or_dispatch_again(self):
        original = self.search.search
        entered, release = Event(), Event()
        recall = self.make_recall(timeout=10)

        def search(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('fixture was not released')
            return original(*args, **kwargs)

        self.search.search = search
        recall.start(QUERY)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(recall.prefetch, QUERY, self.session)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(recall.prefetch(QUERY, self.session).reason, 'in_flight')
                self.assertIsNone(recall.last)
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5).state, RecallState.HITS)
        self.assertEqual(len(self.search.calls), 1)

    def test_adapter_exception_does_not_leak_and_worker_accepts_next_turn(self):
        build = Mock(side_effect=[RuntimeError('private fixture detail'), self.search])
        recall = self.make_recall(build)
        failed = self.turn(recall)
        self.assertEqual((failed.state, failed.reason, failed.context),
                         (RecallState.UNAVAILABLE, 'search_unavailable', ''))
        self.assertEqual(recall.prefetch(QUERY, self.session), failed)
        build.assert_called_once_with()
        self.assertEqual(self.turn(recall).state, RecallState.HITS)

    def test_thread_start_failure_releases_worker_for_next_turn(self):
        build = Mock(return_value=self.search)
        recall = self.make_recall(build)
        with patch('central_brain.recall.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError('cannot start thread')
            self.assertEqual(self.turn(recall).reason, 'search_unavailable')
        build.assert_not_called()
        self.assertEqual(self.turn(recall).state, RecallState.HITS)

    def test_worker_with_elapsed_deadline_does_not_build_adapter(self):
        build = Mock()
        recall = self.make_recall(build)
        with patch('central_brain.recall.monotonic', return_value=10):
            result = recall._search(QUERY, deadline=10)
        self.assertEqual((result.state, result.reason), (RecallState.UNAVAILABLE, 'timeout'))
        build.assert_not_called()
