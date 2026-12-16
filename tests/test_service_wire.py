"""Offline OAuth wire and guard fault injection; no network targets are used."""
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from central_brain.contracts import ConnectorTarget
from central_brain.search_v2 import _write_inventory
from central_brain.service_account import Credentials, Session, TOKEN_ENDPOINT, WireError, https_request
from central_brain.service_transport import PUBLISH_SCOPES, ServiceConfluence
from central_brain.setup_v2 import Destination, discover_spaces
from central_brain.transport import ConnectionNeedsAttention, ConnectorError, ServiceBinding

SITE = 'https://fixture.atlassian.net'
ACCOUNT = 'fixture-account'
CLOUD = 'fixture-cloud'
LABEL = {'id': '9', 'labels': [{'prefix': 'global', 'name': 'fixture'}]}


class Response(BytesIO):
    def __init__(self, data, links=(), *, status=200):
        super().__init__(data)
        self.status = status
        self.headers = Message()
        for link in links:
            self.headers['Link'] = link


class WireTests(TestCase):
    def test_wire_recognizes_only_the_standard_insufficient_scope_marker(self):
        for challenge, expected in ((None, False), ('Bearer realm="fixture"', False),
                                    ('Basic error="insufficient_scope"', False),
                                    ('Bearer realm="fixture, error=insufficient_scope"', False),
                                    ('Bearer error="insufficient_scope", scope="fixture"', True)):
            headers = Message()
            if challenge is not None:
                headers['WWW-Authenticate'] = challenge
            reply = HTTPError(TOKEN_ENDPOINT, 401, 'fixture', headers, BytesIO())
            with (patch('central_brain.service_account.build_opener') as opener,
                  self.assertRaisesRegex(WireError, '^http_unavailable$') as caught):
                opener.return_value.open.side_effect = reply
                https_request('GET', TOKEN_ENDPOINT, headers={}, body=None, deadline=monotonic() + 1)
            self.assertIs(caught.exception.scope_denied, expected)

    def test_link_header_parses_only_next_relation_parameters(self):
        target = '/wiki/api/v2/spaces?cursor=one,two'
        cases = (
            (f'</prev>; rel=prev, <{target}> ; title="next, page; revised"; ReL = NeXt', target),
            (f'<{target}>; rel="NeXt"; title="a \\"quote\\""', target),
            (f'<{target}>; title="page; rel=next"', None),
            ('not-a-link; rel=next, <>; rel=next, <nested<target>>; rel=next', None),
            (f'<{target}>, </last>; rel=next-page', None),
        )
        for link, expected in cases:
            with self.subTest(link=link), patch('central_brain.service_account.build_opener') as opener:
                opener.return_value.open.return_value = Response(b'{}', [link])
                data = https_request('GET', TOKEN_ENDPOINT, headers={}, body=None, deadline=monotonic() + 1)
                self.assertEqual(data, {} if expected is None else {'_next_header': expected})

    def test_https_bounds_response_and_closes_errors(self):
        expect = {'_next_header': '/wiki/api/v2/spaces?cursor=next'}
        valid = '<' + expect['_next_header'] + '>; rel="next"'
        cases = [(Response(b'{}', [valid]), expect), (Response(b'[]'), []),
                 (Response(b'null'), None), (Response(b'[', [valid]), None), (Response(b'', status=204), None),
                 (Response(b'[]', [valid]), None), (Response(b'{}', [valid, valid]), None),
                 (Response(b'{}', [valid + ', ' + valid]), None),
                 (Response(b' ' * 2_000_001), None), (OSError('private'), None),
                 (HTTPError(TOKEN_ENDPOINT, 302, 'private', None, BytesIO()), None)]
        for result, expected in cases:
            transport = Mock()
            if isinstance(result, Exception):
                transport.open.side_effect = result
            else:
                transport.open.return_value = result
            send = lambda: https_request('GET', TOKEN_ENDPOINT, headers={}, body=None, deadline=monotonic() + 1)
            with patch('central_brain.service_account.build_opener', return_value=transport) as build:
                if expected is None:
                    with self.assertRaisesRegex(WireError, '^http_unavailable$') as error:
                        send()
                    expected_status = result.getcode() if isinstance(result, HTTPError) else getattr(result, 'status', 0)
                    self.assertEqual(error.exception.status, expected_status)
                else:
                    self.assertEqual(send(), expected)
                proxy, redirect = build.call_args.args
                self.assertEqual(proxy.proxies, {})
                self.assertIsNone(redirect.redirect_request(None, None, 302, '', {}, SITE))
        with self.assertRaises(WireError):
            https_request('GET', TOKEN_ENDPOINT, headers={}, body=None, deadline=0)
        with self.assertRaises(WireError):
            https_request('GET', 'http://fixture.invalid', headers={}, body=None, deadline=monotonic() + 1)
        for data in (b'{}', b''):
            with (patch('central_brain.service_account.build_opener') as opener,
                  patch('central_brain.service_account.monotonic', side_effect=(0, 2)), self.assertRaises(WireError)):
                opener.return_value.open.return_value = Response(data)
                https_request('GET', TOKEN_ENDPOINT, headers={}, body=None, deadline=1)


class OAuthFixture:
    def __init__(self):
        self.site, self.cloud, self.account = SITE, CLOUD, ACCOUNT
        self.binding = ServiceBinding('codex', ACCOUNT, SITE, CLOUD)
        self.stamp, self.clock, self.grants = 0, 0, 0
        self.scope: str | None = ' '.join(PUBLISH_SCOPES)
        self.omit_scope = False
        self.expiry: int | float | None = 60
        self.calls = []
        self.response = self.replace = self.last = None
        self.failure = {}
        self.current = self.provisioned = True
        self.holds = []
        self.session = Session(lambda: Credentials('fixture', 'fixture'), lambda: self.stamp, self.request,
                               clock=lambda: self.clock)
        self.client = ServiceConfluence('codex', ACCOUNT, SITE, self.session, cloud=CLOUD, request=self.request,
                                       is_current=lambda: self.current, is_provisioned=lambda: self.provisioned,
                                       suspend=lambda: self.holds.append(True))

    def request(self, method, url, *, headers, body, deadline):
        self.calls.append((method, url, headers.get('Authorization')))
        if self.failure.get(url):
            fault = self.failure[url].pop(0)
            raise fault if isinstance(fault, WireError) else WireError(fault)
        if url == TOKEN_ENDPOINT:
            self.grants += 1
            return {'access_token': f'fixture-{self.grants}', 'expires_in': self.expiry,
                    'token_type': 'Bearer'} | ({} if self.omit_scope else {'scope': self.scope})
        if url.endswith('/_edge/tenant_info'):
            return {'cloudId': self.cloud, 'site': self.site}
        if url.endswith('/user/current'):
            if self.replace is not None:
                self.replace()
            return {'type': 'known', 'accountId': self.account}
        self.last = url
        return self.response if self.response is not None else {}

    def guard_url(self):
        return 'https://api.atlassian.com/ex/confluence/' + CLOUD + '/wiki/rest/api/user/current'

    def mutate(self, verify=lambda response: response):
        return self.client.write(self.binding, 'ADD_CONTENT_LABEL', LABEL, verify=verify)


class TransportTests(TestCase):
    def test_one_token_refresh_per_overlapping_request_and_rotation(self):
        fixture = OAuthFixture()
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(len(set(pool.map(fixture.session.token, [10] * 20))), 1)
        self.assertEqual(fixture.grants, 1)
        first = fixture.session.token(10)
        fixture.stamp += 1
        self.assertIsNot(first, fixture.session.token(10))
        fixture.session.reject(first, 10)
        self.assertEqual(fixture.grants, 2)

    def test_token_validation_and_expiry_fail_closed(self):
        for data in ([], {}, {'access_token': 'unsafe token', 'token_type': 'bearer'},
                     {'access_token': 'fixture', 'token_type': 'other'},
                     {'access_token': 'fixture', 'token_type': 'bearer'}):
            session = Session(lambda: Credentials('fixture', 'fixture'), lambda: 0, Mock(return_value=data))
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^token_unavailable$'):
                session.token(monotonic() + 1)
        for ttl in (None, float('inf'), float('nan'), 0, True):
            fixture = OAuthFixture()
            fixture.expiry = ttl
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^token_unavailable$'):
                fixture.session.token(10)
        for status in (400, 500):
            fixture = OAuthFixture()
            fixture.failure[TOKEN_ENDPOINT] = [status]
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^token_unavailable$'):
                fixture.session.token(10)
        session = Session(lambda: Credentials('fixture', 'fixture'), Mock(side_effect=[0, 1]), OAuthFixture().request)
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^credentials_invalid$'):
            session.token(monotonic() + 1)
        fixture = OAuthFixture()
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^token_unavailable$'):
            fixture.session.token(0)
        fixture.session._lock.acquire()
        try:
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^token_unavailable$'):
                fixture.session.token(0)
        finally:
            fixture.session._lock.release()

    def test_read_retry_rechecks_tenant_and_current_account_once(self):
        for statuses, reason in (([401], None), ([401, 401], 'connection_needs_attention'),
                                 ([403], 'connection_needs_attention'), ([500], 'read_unavailable')):
            with self.subTest(statuses=statuses):
                fixture = OAuthFixture()
                fixture.failure[fixture.guard_url()] = statuses[:]
                if reason is None:
                    self.assertEqual(fixture.client.identity(), fixture.binding)
                    self.assertEqual(fixture.grants, 2)
                else:
                    with self.assertRaisesRegex(ConnectorError, f'^{reason}$'):
                        fixture.client.identity()

    def test_mutation_restarts_guard_on_token_replacement(self):
        fixture = OAuthFixture()
        def rotate():
            fixture.stamp += 1
            fixture.replace = None
        fixture.replace = rotate
        fixture.response = []
        self.assertEqual(fixture.mutate(), {'results': []})
        identities = [auth for _, url, auth in fixture.calls if url.endswith('/user/current')]
        self.assertEqual(identities, ['Bearer fixture-1', 'Bearer fixture-2'])
        self.assertEqual(fixture.calls[-1][2], identities[-1])
        fixture.replace = lambda: setattr(fixture, 'stamp', fixture.stamp + 1)
        before = sum(method == 'POST' and url != TOKEN_ENDPOINT for method, url, _ in fixture.calls)
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^connection_needs_attention$'):
            fixture.mutate()
        self.assertEqual(sum(method == 'POST' and url != TOKEN_ENDPOINT for method, url, _ in fixture.calls), before)
        self.assertEqual(fixture.holds, [True])

    def test_each_label_guard_pins_both_tenant_and_account_and_latches(self):
        for field in ('cloud', 'account', 'site'):
            fixture = OAuthFixture()
            fixture.mutate()
            setattr(fixture, field, 'drift')
            with self.assertRaisesRegex(ConnectionNeedsAttention, 'connection_needs_attention'):
                fixture.mutate()
            snapshot = list(fixture.calls)
            with self.assertRaisesRegex(ConnectionNeedsAttention, 'connection_needs_attention'):
                fixture.mutate()
            self.assertEqual(fixture.calls, snapshot)
            self.assertEqual(fixture.holds, [True])

    def test_guard_restarts_after_one_rejected_current_user_read(self):
        for statuses in ([401], [401, 401], [403]):
            fixture = OAuthFixture()
            fixture.failure[fixture.guard_url()] = list(statuses)
            if len(statuses) == 1 and statuses[0] == 401:
                fixture.mutate()
                self.assertEqual(fixture.grants, 2)
            else:
                with self.assertRaisesRegex(ConnectionNeedsAttention, '^connection_needs_attention$'):
                    fixture.mutate()
                self.assertIsNone(fixture.last)
        fixture = OAuthFixture()
        fixture.provisioned = False
        with self.assertRaises(ConnectionNeedsAttention):
            fixture.mutate()
        self.assertIsNone(fixture.last)
        fixture = OAuthFixture()
        fixture.failure[SITE + '/_edge/tenant_info'] = [503]
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^connection_needs_attention$'):
            fixture.client.identity()

    def test_reconfiguration_after_probe_prevents_dispatch_without_old_hold(self):
        fixture = OAuthFixture()
        fixture.replace = lambda: setattr(fixture, 'current', False)
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^auto_write_disabled_or_reconfigured$'):
            fixture.mutate()
        self.assertFalse(fixture.holds)
        self.assertIsNone(fixture.last)
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$'):
            fixture.client.pause('publication_author_unverified')
        self.assertFalse(fixture.holds)

    def test_successful_create_with_unusable_response_holds_without_retry(self):
        for response in ([], {'_links': []}, {'id': 'invalid'}, WireError(204)):
            with self.subTest(response=response):
                fixture = OAuthFixture()
                path = fixture.guard_url().split('/wiki/', 1)[0] + '/wiki/api/v2/pages'
                if isinstance(response, WireError):
                    fixture.failure[path] = [response.status]
                else:
                    fixture.response = response
                args = {'title': 'Fixture', 'spaceId': '1', 'parentId': '2', 'body': {'storage': {}}}
                with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$'):
                    fixture.client.write(fixture.binding, 'CREATE_PAGE', args, verify=self.fail)
                self.assertEqual(fixture.holds, [True])
                self.assertEqual([url for method, url, _ in fixture.calls if method == 'POST' and url != TOKEN_ENDPOINT],
                                 [path])

    def test_no_mutation_replay_for_auth_failures_conflict_or_uncertainty(self):
        for status, reason in ((401, 'connection_needs_attention'), (403, 'connection_needs_attention'),
                               (409, 'publication_label_conflict'), (500, 'publication_reconciliation_required')):
            fixture = OAuthFixture()
            fixture.mutate()
            fixture.failure[fixture.last] = [status]
            count = len(fixture.calls)
            with self.assertRaisesRegex(ConnectionNeedsAttention, reason):
                fixture.mutate()
            self.assertEqual([url for method, url, _ in fixture.calls[count:] if method == 'POST'], [fixture.last])
            self.assertEqual(fixture.holds, [True])

    def test_missing_proof_latches_but_recall_stays_independent(self):
        fixture = OAuthFixture()
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_reconciliation_required$'):
            fixture.mutate(lambda _: None)
        self.assertEqual(fixture.holds, [True])
        fixture.failure[fixture.guard_url()] = [403]
        with self.assertRaises(ConnectionNeedsAttention):
            fixture.client.read('GET_SPACES', {})
        self.assertEqual(fixture.client.identity(), fixture.binding)
        self.assertEqual(fixture.holds, [True])
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^connection_needs_attention$'):
            fixture.mutate()

    def test_unadvertised_write_scope_denial_latches_without_readback_or_retry(self):
        self._assert_write_scope_hold(403, omit_scope=True)

    def test_explicit_scope_denial_latches_even_on_non_403_status(self):
        self._assert_write_scope_hold(WireError(401, scope_denied=True), omit_scope=False)

    def _assert_write_scope_hold(self, fault, *, omit_scope):
        fixture = OAuthFixture()
        fixture.omit_scope = omit_scope
        path = fixture.guard_url().split('/wiki/', 1)[0] + '/wiki/rest/api/content/' + LABEL['id'] + '/label'
        fixture.failure[path] = [fault]
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^service_account_scope_missing:write$'):
            fixture.mutate(self.fail)
        self.assertEqual(fixture.holds, [True])
        self.assertEqual([url for method, url, _ in fixture.calls if method == 'POST' and url != TOKEN_ENDPOINT], [path])
        snapshot = fixture.calls[:]
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^connection_needs_attention$'):
            fixture.mutate(self.fail)
        self.assertEqual(fixture.calls, snapshot)
        self.assertEqual(fixture.client.identity(), fixture.binding)

    def test_proof_from_a_superseded_generation_cannot_suspend_its_replacement(self):
        fixture = OAuthFixture()

        def supersede(response):
            fixture.current = False
            return response

        with self.assertRaisesRegex(ConnectionNeedsAttention, '^auto_write_disabled_or_reconfigured$'):
            fixture.mutate(supersede)
        self.assertEqual(fixture.holds, [True])  # Only the original generation's callback ran.
        replacement = OAuthFixture()
        self.assertFalse(replacement.holds)
        replacement.mutate()

    def test_interrupt_after_dispatch_latches_and_preserves_the_interrupt(self):
        fixture = OAuthFixture()
        with self.assertRaises(KeyboardInterrupt):
            fixture.mutate(Mock(side_effect=KeyboardInterrupt))
        self.assertEqual(fixture.holds, [True])

    def test_client_without_a_persistent_sink_still_latches_in_process(self):
        fixture = OAuthFixture()
        client = ServiceConfluence('codex', ACCOUNT, SITE, fixture.session, cloud=CLOUD, request=fixture.request,
                                   is_current=lambda: True)
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_reconciliation_required$'):
            client.write(fixture.binding, 'ADD_CONTENT_LABEL', LABEL, verify=lambda _: None)
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^connection_needs_attention$'):
            client.write(fixture.binding, 'ADD_CONTENT_LABEL', LABEL, verify=self.fail)

    def test_invalid_pre_dispatch_arguments_leave_writes_enabled(self):
        fixture = OAuthFixture()
        with self.assertRaises(ValueError):
            fixture.client.write(fixture.binding, 'ADD_CONTENT_LABEL', {}, verify=self.fail)
        self.assertFalse(fixture.calls)
        self.assertFalse(fixture.holds)
        self.assertEqual(fixture.mutate()['_links']['base'], SITE)

    def test_refuses_requests_outside_allowlist_or_after_provisioning_change(self):
        fixture = OAuthFixture()
        for operation, args, site in (('UPDATE_PAGE', {}, None), ('CQL_SEARCH', {'start': 3}, None),
                                      ('GET_SPACES', {}, 'https://other.atlassian.net')):
            with self.assertRaisesRegex(ConnectorError, 'read_unavailable'):
                fixture.client.read(operation, args, site=site)
        with self.assertRaisesRegex(ConnectorError, 'unknown_service_account_write'):
            fixture.client.write(fixture.binding, 'GET_SPACES', {}, verify=self.fail)
        self.assertFalse(fixture.calls)
        fixture.provisioned = False
        with self.assertRaisesRegex(ConnectionNeedsAttention, 'service_account_unprovisioned'):
            fixture.client.identity()
        fixture.provisioned = True
        fixture.replace = lambda: setattr(fixture, 'provisioned', False)
        with self.assertRaisesRegex(ConnectionNeedsAttention, 'connection_binding_mismatch'):
            fixture.client.identity()
        fixture.client._mutations.acquire()
        try:
            with fixture.client.budget(0), self.assertRaisesRegex(ConnectorError, 'publication_reconciliation_required'):
                fixture.mutate()
        finally:
            fixture.client._mutations.release()

    def test_check_scope_names_come_only_from_the_allowlist(self):
        fixture = OAuthFixture()
        fixture.scope = 'read:content-details:confluence read:space:confluence read:page:confluence private'
        fixture.client.check_scopes(False)
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^service_account_scope_missing:write:page:confluence$'):
            fixture.client.check_scopes(True)
        self.assertEqual(fixture.client.read('GET_CURRENT_USER', {})['accountId'], ACCOUNT)
        fixture.scope = 'private'
        fixture.stamp += 1
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^service_account_scope_missing:read:content-details:confluence$'):
            fixture.client.identity()

    def test_present_but_empty_scope_is_not_an_unadvertised_grant(self):
        for scope in ('', None):
            fixture = OAuthFixture()
            fixture.scope = scope
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^service_account_scope_missing:read:content-details:confluence$'):
                fixture.client.identity()

    def test_rebuilds_pagination_at_bound_gateway(self):
        fixture = OAuthFixture()
        row = {'id': '7', 'key': 'FIXTURE', 'status': 'current', 'name': 'Fixture'}
        continuation = '/wiki/api/v2/spaces?cursor=a%2Bb&status=archived'
        base = 'https://api.atlassian.com/ex/confluence/' + CLOUD
        fixture.response = {'results': [row], '_links': {'base': base + '/wiki', 'next': base + continuation},
                            '_next_header': SITE + continuation}
        original = fixture.client._request
        def wire(method, url, **kwargs):
            if 'cursor=' in url:
                self.assertIn('status=current', url)
                self.assertIn('cursor=a%2Bb', url)
                fixture.response = {'results': []}
            return original(method, url, **kwargs)
        fixture.client._request = wire
        self.assertEqual(discover_spaces(fixture.client, fixture.binding), [{'id': '7', 'key': 'FIXTURE', 'name': 'Fixture'}])
        path = '/wiki/api/v2/spaces'
        for link in (False, path + '?cursor=', path + '?cursor=a&cursor=b', path + '#fragment',
                     'https://untrusted.invalid' + continuation, base + '/other' + continuation,
                     'https://api.atlassian.com' + continuation, SITE + '/api/v2/spaces?cursor=next', path + '?unknown=x'):
            fixture.response = {'_links': {'next': link}}
            with self.assertRaisesRegex(ConnectorError, '^read_unavailable$'):
                fixture.client.read('GET_SPACES', {})
        for response, reason in (([], 'read_unavailable'), ({'_links': []}, 'read_unavailable'),
                                 ({'_links': {'next': continuation}, '_next_header': path + '?cursor=other'}, 'read_unavailable'),
                                 ({'_links': {'base': False}}, 'connection_binding_mismatch'),
                                 ({'_links': {'base': 'https://other.atlassian.net'}}, 'connection_binding_mismatch'),
                                 ({'cloudId': 'drift'}, 'connection_binding_mismatch')):
            fixture.response = response
            with self.assertRaisesRegex(ConnectorError, reason):
                fixture.client.read('GET_SPACES', {})

    def test_writer_cql_rebuilds_cursor_request_without_trusting_link_parameters(self):
        fixture = OAuthFixture()
        base = 'https://api.atlassian.com/ex/confluence/' + CLOUD
        path = '/wiki/rest/api/search'
        space = {'id': '7', 'key': 'FIXTURE', 'status': 'current', 'name': 'Fixture'}
        row = {'type': 'page', 'status': 'current', 'space': space}
        query = {'cql': ['type = page AND space = "FIXTURE" AND label = "type-observation"'],
                 'limit': ['25'], 'expand': ['content.space']}
        searches = []

        def wire(method, url, **kwargs):
            if url == base + '/wiki/api/v2/spaces/7':
                return space
            if url.startswith(base + path + '?'):
                self.assertEqual(method, 'GET')
                params = parse_qs(urlsplit(url).query)
                searches.append(params)
                if len(searches) == 1:
                    return {'results': [{'content': row | {'id': '42'}}], 'size': 1, 'totalSize': 2,
                            '_links': {'next': base + path + '?cursor=a%2Bb&limit=1&cql=wrong&start=66'}}
                return {'results': [{'content': row | {'id': '43'}}], 'size': 1, 'totalSize': 2}
            return fixture.request(method, url, **kwargs)

        fixture.client._request = wire
        destination = Destination(fixture.client, ConnectorTarget(fixture.binding, '7', 'FIXTURE', {}))
        rows = _write_inventory(destination, monotonic() + 5)
        self.assertEqual([item['content']['id'] for item in rows], ['42', '43'])
        self.assertEqual(searches, [query, query | {'cursor': ['a+b']}])
