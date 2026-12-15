"""Offline service-account transport tests; all values are synthetic."""
import codecs
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

from central_brain.service_account import Credentials, Session, parse_credentials
from central_brain.service_transport import ServiceConfluence
from central_brain.profile_setup import service_accounts
from central_brain.setup_service import Setup
from central_brain.setup_v2 import check, draft_config
from central_brain.transport import Binding, Confluence, ConnectionNeedsAttention, ServiceBinding
from test_service_wire import OAuthFixture


class GrantTest(unittest.TestCase):
    def test_legacy_transport_cannot_dispatch_mutations(self):
        binding = Binding(None, 'fixture', 'https://fixture.atlassian.net')
        client = Confluence(lambda *args: self.fail('connector was called'))
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^service_account_required$'):
            client.write(binding, 'CREATE_PAGE', {})

    def test_service_binding_keeps_site_and_cloud_separate(self):
        binding = ServiceBinding('codex', 'fixture', 'https://fixture.atlassian.net', 'cloud-fixture')
        self.assertEqual(binding.transport, 'service_account')
        with self.assertRaisesRegex(ConnectionNeedsAttention, 'connection_binding_mismatch'):
            ServiceBinding('codex', 'fixture', binding.site, '..')

    def test_parser_preserves_colons_and_accepts_either_order(self):
        raw = codecs.BOM_UTF8 + b'\n Key Secret : value:with:colons\n\nAnything: fixture\n'
        credentials = parse_credentials(raw)
        self.assertEqual(credentials, Credentials('fixture', 'value:with:colons'))
        self.assertNotIn('value:with:colons', repr(credentials))

    def test_parser_rejects_ambiguous_or_incomplete_entries(self):
        for raw in (b'k:x\nk:y', b'secret:x\nSECRET:y', b'x:y\nsecret:', b':y\nsecret:x',
                    b'x:y\nsecret:v\nextra:line', b'no delimiter\nsecret:x', b'\xff'):
            with self.subTest(raw=raw), self.assertRaisesRegex(ConnectionNeedsAttention, '^credentials_invalid$'):
                parse_credentials(raw)

    def test_grant_form_cache_and_expiry(self):
        clock = [100]
        calls = []

        def request(method, url, *, headers, body, deadline):
            calls.append((method, url, headers, parse_qs(body.decode()), deadline))
            return {'access_token': 'fixture', 'token_type': 'Bearer', 'expires_in': 60, 'scope': 'fixture:scope'}

        session = Session(lambda: Credentials('client', 'value'), lambda: 0, request, clock=lambda: clock[0])
        first = session.token(300)
        clock[0] += 40
        self.assertIs(first, session.token(300))
        clock[0] += 20
        self.assertIsNot(first, session.token(300))
        self.assertEqual(len(calls), 2)
        method, url, headers, form, deadline = calls[0]
        self.assertEqual((method, url, deadline), ('POST', 'https://auth.atlassian.com/oauth/token', 300))
        self.assertEqual(headers['Content-Type'], 'application/x-www-form-urlencoded')
        self.assertNotIn('Authorization', headers)
        self.assertEqual(form, {'grant_type': ['client_credentials'], 'client_id': ['client'],
                                'client_secret': ['value'], 'audience': ['api.atlassian.com']})
        self.assertEqual(first.scopes, {'fixture:scope'})


class ServiceReadsTest(unittest.TestCase):
    def test_invalid_private_maps_and_unconfigured_profile(self):
        for values in (None, {'unknown': {}}, {'claude': {'account_id': 'fixture'}},
                       {identity: {'credentials_file': 'fixture', 'account_id': identity}
                        for identity in ('codex', 'claude')}):
            with (patch('central_brain.profile_setup.memory_config', return_value={'service_accounts': values}),
                  self.assertRaisesRegex(ConnectionNeedsAttention, '^credentials_invalid$')):
                service_accounts()

    def test_provisioning_refuses_a_shared_account(self):
        values = {name: {'credentials_file': name, 'account_id': 'fixture'} for name in ('codex', 'claude')}
        with patch('central_brain.profile_setup.memory_config', return_value={'service_accounts': values}):
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^credentials_invalid$'):
                service_accounts()

    def test_identity_pins_cloud_and_reads_only_the_gateway(self):
        site = 'https://fixture.atlassian.net'
        seen = []

        def request(method, url, *, headers, body, deadline):
            seen.append((method, url, headers.get('Authorization')))
            if url.endswith('/_edge/tenant_info'):
                return {'cloudId': 'fixture-cloud'}
            if url.endswith('/user/current'):
                return {'type': 'known', 'accountId': 'fixture'}
            return {'results': []}

        session = Session(lambda: Credentials('fixture', 'value'), lambda: 0,
                          lambda *args, **kwargs: {'access_token': 'fixture', 'token_type': 'bearer',
                                                  'expires_in': 60, 'scope': 'read:space:confluence '
                                                                            'read:content-details:confluence'})
        client = ServiceConfluence('codex', 'fixture', site, session, request=request)
        binding = client.identity()
        self.assertEqual(binding.cloud_id, 'fixture-cloud')
        data = client.read('GET_SPACES', {'status': 'current'}, site=site)
        self.assertEqual(data['_links']['base'], site)
        self.assertEqual(seen[0], ('GET', site + '/_edge/tenant_info', None))
        url = 'https://api.atlassian.com/ex/confluence/fixture-cloud/wiki/api/v2/spaces?status=current'
        self.assertEqual(seen[-1], ('GET', url, 'Bearer fixture'))


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.oauth = OAuthFixture()
        self.client = self.oauth.client
        request = self.oauth.request
        self.node: dict[str, object] = {'id': '9', 'spaceId': '4', 'status': 'current', 'title': 'Operations'}
        self.probes = []
        self.stamp = 0
        self.client.credential_revision = lambda: self.stamp
        self.draft = {'space_id': '4', 'space_key': 'FIXTURE', 'auto_write': False, 'recall': False}

        def reads(method, url, **kwargs):
            self.probes.append((method, url))
            if self.oauth.failure.get(url):
                return request(method, url, **kwargs)
            if url.endswith('/spaces/4'):
                return {'id': '4', 'key': 'FIXTURE', 'status': 'current', 'name': 'Fixture', 'homepageId': '2'}
            if '/search?' in url:
                return {'results': [], 'size': 0, 'totalSize': 0, 'start': 0}
            if '/pages/9?' in url:
                return self.node
            if '/pages/2?' in url:
                return self.node | {'id': '2'}
            if url.endswith('/labels?limit=1'):
                return {'results': []}
            return request(method, url, **kwargs)

        self.client._request = reads

    def test_check_reports_missing_author_and_skipped_nodes_without_mutation(self):
        states = {}
        self.assertFalse(check(self.client, self.draft, progress=states.__setitem__).write_enabled)
        self.assertEqual(states['nodes'], 'skipped')
        write = self.draft | {'auto_write': True, 'ranker': {'provider': 'fixture', 'model': 'fixture'},
                              'writer': {'provider': 'fixture', 'model': 'fixture'}, 'nodes': {'Operations': '9'}}
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^service_account_author_unverifiable$'):
            check(self.client, write, progress=states.__setitem__)
        self.assertEqual(states['Operations'], 'failed')
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^service_account_required$'):
            draft_config(Binding(None, self.oauth.account, self.oauth.site), write)
        self.assertFalse(any(method != 'GET' and not url.endswith('/oauth/token') for method, url, _ in self.oauth.calls))

    def test_check_probes_unadvertised_read_scopes_and_notices_only_for_writes(self):
        self.oauth.omit_scope = True
        model = {'provider': 'fixture', 'model': 'fixture'}
        recall = self.draft | {'recall': True, 'ranker': model}
        states = {}
        self.assertFalse(check(self.client, recall, progress=states.__setitem__).write_enabled)
        notice = 'service_account_write_scopes_unverified'
        self.assertNotIn(notice, states)
        self.assertTrue(any('/pages/2?' in url for _, url in self.probes))
        self.assertFalse(any('/labels?' in url for _, url in self.probes))
        self.node.update(authorId=self.oauth.account, version={'authorId': self.oauth.account})
        write = recall | {'auto_write': True, 'writer': model, 'nodes': {'Operations': '9'}}
        persist = Mock(return_value='saved')
        setup = Setup(lambda: 'revision', persist)
        verified = setup.verify('profile', 'caller', self.client, self.oauth.binding, write, 'revision', states.__setitem__)
        self.assertEqual(states[notice], 'notice')
        self.assertEqual(setup.apply('profile', 'caller', verified.id, 'fixture', True), 'saved')
        self.assertTrue(any(url.endswith('/labels?limit=1') for _, url in self.probes))
        self.assertFalse(any(method != 'GET' and not url.endswith('/oauth/token') for method, url in self.probes))
        for part, scope in (('/user/current', 'content-details'), ('/search?', 'content-details'),
                            ('/spaces/4', 'space'), ('/pages/9?', 'page'), ('/labels?', 'label')):
            with self.subTest(scope=part):
                url = next(url for _, url in self.probes if part in url)
                self.oauth.failure[url] = [403]
                with self.assertRaisesRegex(ConnectionNeedsAttention, f'^service_account_scope_missing:read:{scope}:confluence$'):
                    check(self.client, write)

    def test_stale_apply_after_edit_or_credential_rotation_requires_new_check(self):
        persist = Mock(return_value='saved')
        setup = Setup(lambda: 'revision', persist)
        first = setup.verify('profile', 'caller', self.client, self.oauth.binding, self.draft, 'revision')
        self.assertEqual(setup.apply('profile', 'caller', first.id, 'one', True, matches=lambda _: False), 'rejected')
        second = setup.verify('profile', 'caller', self.client, self.oauth.binding, self.draft, 'revision')
        self.stamp += 1
        self.assertEqual(setup.apply('profile', 'caller', second.id, 'two', True), 'rejected')
        persist.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'Settings changed'):
            setup.verify('profile', 'caller', self.client, self.oauth.binding, self.draft, 'revision',
                         progress=lambda *_: setattr(self, 'stamp', self.stamp + 1))
        fresh = setup.verify('profile', 'caller', self.client, self.oauth.binding, self.draft, 'revision')
        self.assertEqual(setup.apply('profile', 'caller', fresh.id, 'three', True), 'saved')
