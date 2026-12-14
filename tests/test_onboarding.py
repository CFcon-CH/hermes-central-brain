import unittest
from email.message import Message
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlencode

from central_brain.onboarding import Client, SetupError, get_json, verify

CLOUD = 'ba01b007-16ad-40c2-8962-345678901234'
SITE = 'https://sample.atlassian.net'
ROOT = f'https://api.atlassian.com/ex/confluence/{CLOUD}/wiki'
SPACE = {'id': '123', 'key': 'OBS', 'name': 'Observations', 'status': 'current', 'homepageId': '400'}


class Onboarding(unittest.TestCase):
    def setUp(self):
        self.responses = {
            SITE + '/_edge/tenant_info': {'cloudId': CLOUD},
            ROOT + '/rest/api/user/current': {'accountId': 'fake-user', 'type': 'known'},
            ROOT + '/api/v2/spaces?keys=OBS&status=current&limit=100': {'results': [SPACE]},
            ROOT + '/api/v2/spaces?status=current&limit=100': {'results': [SPACE]},
            ROOT + '/api/v2/spaces/123': SPACE,
            ROOT + '/api/v2/spaces/123/pages?limit=1&status=current': {'results': []},
            ROOT + '/api/v2/pages/456': {'id': '456', 'spaceId': '123', 'status': 'current', 'title': 'Operations'},
            ROOT + '/api/v2/spaces/123/operations': {'operations': [{'operation': 'create', 'targetType': 'page'}]},
        }
        self.transport = Mock(side_effect=lambda url, auth: self.responses[url])

    def check(self, **overrides):
        return verify(self.transport, **({'site': SITE, 'selector': 'OBS', 'by_name': False,
            'reader': ('reader@example.invalid', 'synthetic-read'), 'nodes': {'Operations': '456'}} | overrides))

    def test_setup_binds_ids_without_sending_auth_to_site(self):
        result = self.check()
        self.assertEqual((result.cloud_id, result.space_id, result.nodes, result.reader_account_id),
                         (CLOUD, '123', {'Operations': '456'}, 'fake-user'))
        self.transport.assert_any_call(SITE + '/_edge/tenant_info', None)
        self.assertTrue(all(call.args[0].startswith(ROOT) for call in self.transport.call_args_list if call.args[1]))
        self.assertIsNone(result.publisher_account_id)

    def test_name_paginates_and_refuses_ambiguity(self):
        path = '/wiki/api/v2/spaces?cursor=test123'
        self.responses[ROOT + '/api/v2/spaces?status=current&limit=100'] = {'results': [], '_links': {'next': path}}
        self.responses[ROOT + '/api/v2/spaces?cursor=test123&status=current&limit=100'] = {'results': [SPACE]}
        self.assertEqual(self.check(selector='observations', by_name=True).space_id, '123')
        self.responses[ROOT + '/api/v2/spaces?cursor=test123&status=current&limit=100']['results'].append(SPACE | {'id': '124'})
        with self.assertRaisesRegex(SetupError, 'ambiguous'):
            self.check(selector='observations', by_name=True)

    def test_missing_and_invalid_identity(self):
        self.responses[ROOT + '/rest/api/user/current'] = {'type': 'anonymous'}
        with self.assertRaisesRegex(SetupError, 'identity'):
            self.check()

    def test_space_id_lookup_must_match_selection(self):
        self.responses[ROOT + '/api/v2/spaces/123'] = SPACE | {'id': '124'}
        with self.assertRaisesRegex(SetupError, 'space binding'):
            self.check()

    def test_node_must_be_current_page_in_same_space(self):
        self.responses[ROOT + '/api/v2/pages/456']['spaceId'] = '321'
        with self.assertRaisesRegex(SetupError, 'current page in the selected space'):
            self.check()

    def test_nodes_use_kherep_names_and_publisher_needs_one(self):
        for nodes, message in (({'Development': '456'}, 'Kherep node names'), ([], 'Kherep node names'),
                               ({}, 'at least one mapped space node')):
            with self.subTest(nodes=nodes), self.assertRaisesRegex(SetupError, message):
                self.check(nodes=nodes, publisher=('publisher@example.invalid', 'synthetic-write'))
        self.transport.assert_not_called()

    def test_publisher_separately_probed_without_mutation(self):
        result = self.check(publisher=('publisher@example.invalid', 'synthetic-write'))
        self.assertEqual(result.publisher_account_id, 'fake-user')
        self.transport.assert_any_call(ROOT + '/api/v2/spaces/123/operations', ('publisher@example.invalid', 'synthetic-write'))
        self.responses[ROOT + '/api/v2/spaces/123/operations'] = {'operations': []}
        with self.assertRaisesRegex(SetupError, 'create page'):
            self.check(publisher=('publisher@example.invalid', 'synthetic-write'))

    def test_foreign_pagination_is_rejected(self):
        self.responses[ROOT + '/api/v2/spaces?status=current&limit=100'] = {
            'results': [], '_links': {'next': 'https://other.invalid/wiki/api/v2/spaces?cursor=x'}}
        with self.assertRaisesRegex(SetupError, 'pagination'):
            self.check(selector='observations', by_name=True)
        self.assertEqual(self.transport.call_count, 3)

    def test_rejects_wrong_site_and_cloud_id(self):
        with self.assertRaisesRegex(SetupError, 'site'):
            self.check(site='https://sample.atlassian.net.other.invalid')
        self.transport.assert_not_called()
        self.responses[SITE + '/_edge/tenant_info'] = {'cloudId': 'broken'}
        with self.assertRaisesRegex(SetupError, 'cloud ID'):
            self.check()

    def test_read_denial_is_not_an_empty_space(self):
        def fail(url, auth):
            if '/pages?' in url:
                raise SetupError('HTTP 403')
            return self.responses[url]
        self.transport.side_effect = fail
        with self.assertRaisesRegex(SetupError, '403'):
            self.check()

    def test_credentials_are_invalid_before_any_transport(self):
        with self.assertRaisesRegex(SetupError, 'credential'):
            self.check(reader=('foo@example.invalid', ''))
        self.transport.assert_not_called()

    def test_paths_cannot_escape_verified_tenant(self):
        client = Client(self.transport, CLOUD, ('reader@example.invalid', 'synthetic-read'))
        with self.assertRaisesRegex(SetupError, 'path'):
            client.get('/api/v2/../outside')
        self.transport.assert_not_called()

    def test_cql_probe_contains_space_filter_and_validates_results(self):
        url = ROOT + '/rest/api/search?' + urlencode({'cql': 'type = page AND space = "OBS"', 'limit': 1})
        self.responses[url] = {'results': []}
        self.check(probe_cql=True)
        self.transport.assert_any_call(url, ('reader@example.invalid', 'synthetic-read'))
        self.responses[url] = {'results': 'bad payload'}
        with self.assertRaisesRegex(SetupError, 'response list'):
            self.check(probe_cql=True)

    def test_transport_sanitizes_errors_and_never_follows_redirects(self):
        with patch('central_brain.transport.build_opener') as opener:
            for status in (302, 401, 403, 429):
                with self.subTest(status=status):
                    opener.return_value.open.side_effect = HTTPError(
                        SITE, status, 'remote-secret', {}, BytesIO(b'remote-secret'))
                    with self.assertRaisesRegex(SetupError, f'HTTP {status}') as error:
                        get_json(SITE + '/_edge/tenant_info', None)
                    self.assertNotIn('remote-secret', str(error.exception))
                    handler = opener.call_args.args[0]
                    self.assertIsNone(handler.redirect_request(None, None, status, '', {}, 'https://other.invalid'))
            opener.return_value.open.side_effect = TimeoutError('remote-secret')
            with self.assertRaisesRegex(SetupError, 'timed out'):
                get_json(SITE + '/_edge/tenant_info', None)

    def test_transport_exposes_space_cursor_from_link_header(self):
        with patch('central_brain.transport.build_opener') as opener:
            response = BytesIO(b'{"results": []}')
            response.status = 200
            response.headers = Message()
            response.headers['Link'] = '</wiki/api/v2/spaces?cursor=abc>; rel="next"'
            opener.return_value.open.return_value = response
            self.assertEqual(get_json(ROOT + '/api/v2/spaces', None)['_links']['next'],
                             '/wiki/api/v2/spaces?cursor=abc')
