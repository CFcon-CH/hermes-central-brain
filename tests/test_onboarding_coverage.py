import unittest
from dataclasses import replace
from email.message import Message
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from central_brain.contracts import ConfigV1, FeatureFlags, ModelTarget, SearchResult, SearchState
from central_brain.onboarding import Client, SetupError, VerifiedTarget, get_json, select_space, verify
from central_brain.wizard import run_setup

SITE = 'https://sample.atlassian.net'
CLOUD = 'ba01b007-16ad-40c2-8962-345678901234'
ROOT = f'https://api.atlassian.com/ex/confluence/{CLOUD}/wiki'
READER = ('r@example.invalid', 'read-fixture')
PUBLISHER = ('p@example.invalid', 'publish-fixture')
TARGET = VerifiedTarget(SITE, CLOUD, '123', 'OBS', {}, 'reader-fixture', None)
SPACE = {'id': '123', 'key': 'OBS', 'name': 'Observations', 'status': 'current', 'homepageId': '400'}
LIST_ALL = ROOT + '/api/v2/spaces?status=current&limit=100'
LIST_ONE = ROOT + '/api/v2/spaces?keys=OBS&status=current&limit=100'


class FixtureResponse(BytesIO):
    status = 200

    def __init__(self, body, *links):
        super().__init__(body)
        self.headers = Message()
        for link in links:
            self.headers['Link'] = link


class TransportCoverage(unittest.TestCase):
    @patch('central_brain.transport.build_opener')
    def test_authenticated_non_space_get_ignores_pagination_headers(self, opener):
        url = ROOT + '/rest/api/user/current'
        opener.return_value.open.return_value = FixtureResponse(
            b'{"accountId":"reader-fixture"}', '<https://elsewhere.invalid/>; rel="next"')

        self.assertEqual(get_json(url, READER), {'accountId': 'reader-fixture'})
        args, kwargs = opener.return_value.open.call_args
        (request,) = args
        self.assertEqual(kwargs, {'timeout': 10})
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_method(), 'GET')
        self.assertIsNone(request.data)
        self.assertEqual(dict(request.header_items()), {
            'Accept': 'application/json',
            'Authorization': 'Basic ckBleGFtcGxlLmludmFsaWQ6cmVhZC1maXh0dXJl',
        })

    @patch('central_brain.transport.build_opener')
    def test_space_transport_ignores_links_without_next_relation(self, opener):
        opener.return_value.open.return_value = FixtureResponse(
            b'{"results":[],"_links":{"next":"/api/v2/spaces?cursor=body"}}',
            '</api/v2/spaces?cursor=old>; rel="prev"')
        self.assertEqual(get_json(ROOT + '/api/v2/spaces', None), {
            'results': [], '_links': {'next': '/api/v2/spaces?cursor=body'},
        })

    @patch('central_brain.transport.build_opener')
    def test_space_transport_rejects_multiple_next_headers(self, opener):
        opener.return_value.open.return_value = FixtureResponse(
            b'{"results":[]}', '</api/v2/spaces?cursor=one>; rel=next',
            '</api/v2/spaces?cursor=two>; rel="next"')
        with self.assertRaisesRegex(SetupError, 'Ambiguous space pagination header'):
            get_json(ROOT + '/api/v2/spaces', READER)

    @patch('central_brain.transport.build_opener')
    def test_transport_rejects_invalid_response_bodies(self, opener):
        for body, message in (
            (b' ' * 2_000_001, 'exceeded size limit'),
            (b'{unparseable-fixture', 'Invalid JSON from Confluence'),
            (b'\xff', 'Invalid JSON from Confluence'),
            (b'[]', 'Invalid Confluence response object'),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(SetupError, message) as error:
                opener.return_value.open.return_value = FixtureResponse(body)
                get_json(SITE + '/_edge/tenant_info', None)
            self.assertNotIn('unparseable-fixture', str(error.exception))


class VerificationCoverage(unittest.TestCase):
    def setUp(self):
        self.responses: dict[str, dict] = {
            SITE + '/_edge/tenant_info': {'cloudId': CLOUD},
            ROOT + '/rest/api/user/current': {'accountId': TARGET.reader_account_id, 'type': 'known'},
            LIST_ALL: {'results': [SPACE]},
            LIST_ONE: {'results': [SPACE]},
            ROOT + '/api/v2/spaces/123': SPACE,
            ROOT + '/api/v2/spaces/123/pages?limit=1&status=current': {'results': [{'spaceId': 123}]},
            ROOT + '/api/v2/spaces/123/operations': {'operations': [
                {'operation': 'create', 'targetType': 'blogpost'},
                {'operation': 'create', 'targetType': 'page'},
            ]},
        }
        self.transport = Mock(side_effect=self.fixture_transport)

    def fixture_transport(self, url, auth):
        if url == ROOT + '/rest/api/user/current' and auth == PUBLISHER:
            return {'accountId': 'publisher-fixture', 'type': 'known'}
        return self.responses[url]

    def check(self, **overrides):
        params = dict(site=SITE, selector='OBS', by_name=False, reader=READER)
        return verify(self.transport, **(params | overrides))

    def test_invalid_input_is_rejected_before_any_request(self):
        for overrides, message in (
            ({'site': None}, 'site URL is required'),
            ({'publisher': (PUBLISHER[0], READER[1])}, 'separate API tokens'),
            ({'nodes': {'Operations': True}}, 'Invalid space or page ID'),
            ({'nodes': {'Operations': '0001'}}, 'Invalid space or page ID'),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(SetupError, message):
                self.check(**overrides)
        self.transport.assert_not_called()

    def test_tenant_lookup_requires_a_canonical_nonzero_cloud_uuid(self):
        for cloud_id in (None, CLOUD.upper(), '00000000-0000-0000-0000-000000000000'):
            with self.subTest(cloud_id=cloud_id):
                self.transport.reset_mock()
                self.responses[SITE + '/_edge/tenant_info'] = {'cloudId': cloud_id}
                with self.assertRaisesRegex(SetupError, 'Invalid Confluence cloud ID'):
                    self.check()
                self.transport.assert_called_once_with(SITE + '/_edge/tenant_info', None)

    def test_invalid_selector_is_rejected_before_listing_spaces(self):
        client = Client(self.transport, CLOUD, READER)
        for selector in ('   ', 'X' * 256, 'OBS\n'):
            with self.subTest(selector=selector), self.assertRaisesRegex(SetupError, 'explicit space key or name'):
                select_space(client, SITE, selector, by_name=False)
        self.transport.assert_not_called()

    def test_nonmatching_spaces_are_skipped_and_identical_matches_are_deduplicated(self):
        self.responses[LIST_ONE] = {'results': [SPACE | {'id': '321', 'key': 'OTHER'}, SPACE, dict(SPACE)]}
        self.assertEqual(self.check(), TARGET)

    def test_matching_space_id_with_conflicting_data_is_rejected(self):
        self.responses[LIST_ONE] = {'results': [SPACE, SPACE | {'name': 'Renamed'}]}
        with self.assertRaisesRegex(SetupError, 'Inconsistent space listing'):
            self.check()
        self.transport.assert_called_with(LIST_ONE, READER)

    def test_space_lookup_rejects_missing_labels_and_missing_matches(self):
        for records, message in (
            ([{'id': '123'}], 'Invalid space list entry'),
            ([SPACE | {'key': 'OTHER'}], 'No accessible space matches the selector'),
        ):
            with self.subTest(records=records), self.assertRaisesRegex(SetupError, message):
                self.responses[LIST_ONE] = {'results': records}
                self.check()

    def test_malformed_pagination_links_are_never_requested(self):
        for link in (123, 'https://[bad-ip/wiki/api/v2/spaces?cursor=x',
                     '/wiki/api/v2/spaces?cursor=x&cursor=y', '/api/v2/spaces?cursor=x#fragment'):
            with self.subTest(link=link):
                self.transport.reset_mock()
                self.responses[LIST_ALL] = {'results': [], '_links': {'next': link}}
                with self.assertRaisesRegex(SetupError, 'Invalid space pagination link'):
                    self.check(selector=SPACE['name'], by_name=True)
                self.assertEqual([call.args[0] for call in self.transport.call_args_list], [
                    SITE + '/_edge/tenant_info', ROOT + '/rest/api/user/current', LIST_ALL,
                ])

    def test_repeated_cursor_is_not_fetched_twice(self):
        data = {'results': [SPACE], '_links': {'next': SITE + '/wiki/api/v2/spaces?cursor=next'}}
        self.responses[LIST_ALL] = data
        second_page = ROOT + '/api/v2/spaces?cursor=next&status=current&limit=100'
        self.responses[second_page] = data
        with self.assertRaisesRegex(SetupError, 'pagination repeated a cursor'):
            self.check(selector=SPACE['name'], by_name=True)
        self.assertEqual([call.args[0] for call in self.transport.call_args_list[2:]], [LIST_ALL, second_page])

    def test_space_pagination_is_capped_even_when_each_cursor_is_new(self):
        pages = [LIST_ALL] + [ROOT + f'/api/v2/spaces?cursor={i}&status=current&limit=100'
                              for i in range(1, 50)]
        for next_page, url in enumerate(pages, 1):
            self.responses[url] = {'results': [], '_links': {'next': f'/api/v2/spaces?cursor={next_page}'}}
        with self.assertRaisesRegex(SetupError, 'Space pagination limit exceeded'):
            self.check(selector=SPACE['name'], by_name=True)
        self.assertEqual([call.args[0] for call in self.transport.call_args_list[2:]], pages)

    def test_name_selection_rejects_invalid_key_before_space_lookup(self):
        self.responses[LIST_ALL] = {'results': [SPACE | {'key': ''}]}
        with self.assertRaisesRegex(SetupError, 'Invalid space key'):
            self.check(selector=SPACE['name'], by_name=True)
        self.transport.assert_called_with(LIST_ALL, READER)

    def test_name_selection_is_rechecked_at_space_lookup(self):
        self.responses[ROOT + '/api/v2/spaces/123'] = SPACE | {'name': 'Renamed'}
        with self.assertRaisesRegex(SetupError, 'name changed during setup'):
            self.check(selector=SPACE['name'], by_name=True)
        self.transport.assert_called_with(ROOT + '/api/v2/spaces/123', READER)

    def test_name_selection_escapes_space_key_in_cql(self):
        key = 'OBS"\\OPS'
        space = SPACE | {'key': key}
        self.responses[LIST_ALL] = {'results': [space]}
        self.responses[ROOT + '/api/v2/spaces/123'] = space
        probe = ROOT + '/rest/api/search?' + urlencode({'cql': r'type = page AND space = "OBS\"\\OPS"', 'limit': 1})
        self.responses[probe] = {'results': []}
        self.assertEqual(self.check(selector=' observations ', by_name=True, probe_cql=True),
                         replace(TARGET, space_key=key))
        self.transport.assert_called_with(probe, READER)

    def test_foreign_space_pages_do_not_establish_access(self):
        url = ROOT + '/api/v2/spaces/123/pages?limit=1&status=current'
        self.responses[url] = {'results': [{'spaceId': '321'}]}
        with self.assertRaisesRegex(SetupError, 'Page listing returned a foreign space'):
            self.check()
        self.transport.assert_called_with(url, READER)

    def node_pages(self):
        for pid, title, parent in (('456', ' operations ', '400'), ('457', 'General', '458'),
                                   ('458', 'Development', '400')):
            self.responses[ROOT + '/api/v2/pages/' + pid] = {'id': pid, 'spaceId': '123', 'status': 'current',
                                                             'title': title, 'parentId': parent}
        return {'Operations': '456', 'Development/General': '457'}

    def test_publisher_checks_space_permission_and_every_mapped_node(self):
        nodes = self.node_pages()
        self.assertEqual(self.check(publisher=PUBLISHER, nodes=nodes),
                         replace(TARGET, nodes={'Development/General': '457', 'Operations': '456'},
                                 publisher_account_id='publisher-fixture'))
        self.assertEqual([call.args[0].removeprefix(ROOT) for call in self.transport.call_args_list
                          if call.args[1] == PUBLISHER], [
            '/rest/api/user/current', '/api/v2/spaces/123',
            '/api/v2/spaces/123/pages?limit=1&status=current', '/api/v2/spaces/123/operations',
            '/api/v2/pages/457', '/api/v2/pages/458', '/api/v2/pages/456',
        ])

    def test_node_is_never_the_home_page_and_its_title_path_spells_its_name(self):
        space_url = ROOT + '/api/v2/spaces/123'
        for path, changes, mapping, message in (
            (space_url, {}, {'Operations': '400'}, 'must not be the space home page'),
            (space_url, {'homepageId': None}, None, 'Invalid space or page ID'),
            ('457', {'title': 'Generic'}, None, 'title does not match its node name'),
            ('457', {'title': None}, None, 'title does not match its node name'),
            ('458', {'title': 'Operations'}, None, 'title does not match its node name'),
            ('457', {'parentId': None}, None, 'Invalid space or page ID'),
            (space_url, {}, {'Kherep': '456'}, 'title does not match its node name'),
        ):
            self.responses[space_url] = dict(SPACE)
            nodes = self.node_pages()
            self.responses[path if path == space_url else ROOT + '/api/v2/pages/' + path].update(changes)
            with self.subTest(message=message, changes=changes), self.assertRaisesRegex(SetupError, message):
                self.check(nodes=mapping or nodes)


class WizardCoverage(unittest.TestCase):
    def setUp(self):
        self.verify = Mock(return_value=TARGET)
        self.persist = Mock()
        self.reports = []
        self.secrets = dict(zip(('CENTRAL_BRAIN_READER_EMAIL', 'CENTRAL_BRAIN_READER_TOKEN'), READER))

    def setup_with(self, answers):
        return run_setup(ask=Mock(side_effect=answers), report=self.reports.append,
                         read_secret=self.secrets.get, verify_target=self.verify, persist=self.persist)

    def test_policy_errors_abort_before_verification_or_persistence(self):
        for answers, message in (
            ([SITE, 'id'], 'Choose key or name'),
            ([SITE, '', 'OBS', 'wrong', '', '', '', ''], 'Choose model or twg as the search backend'),
            ([SITE, '', 'OBS', '', 'ENABLE RECALL', '', '', ''], 'Model search requires an explicit ranker'),
            ([SITE, '', 'OBS', 'twg', '', '', '', 'ENABLE AUTO-WRITE', *[''] * 6],
             'Auto-Write requires an explicit writer model and at least one mapped space node'),
            ([SITE, '', 'OBS', 'twg', '', '', 'writer', 'writing', 'ENABLE AUTO-WRITE', *[''] * 6],
             'Auto-Write requires an explicit writer model and at least one mapped space node'),
        ):
            with self.subTest(message=message):
                self.assertFalse(self.setup_with(answers))
                self.assertEqual(self.reports[-1], 'Setup aborted: ' + message)
        self.verify.assert_not_called()
        self.persist.assert_not_called()

    def test_cancelled_prompt_never_verifies_or_saves(self):
        for interrupt in (EOFError, KeyboardInterrupt):
            with self.subTest(interrupt=interrupt):
                self.assertFalse(self.setup_with([SITE, interrupt()]))
                self.assertEqual(self.reports[-1], 'Setup cancelled; no configuration saved.')
        self.verify.assert_not_called()
        self.persist.assert_not_called()

    def test_model_recall_requests_cql_probe_and_saves_explicit_ranker(self):
        self.assertTrue(self.setup_with([SITE, ' NAME ', 'Observations', ' MODEL ', 'ENABLE RECALL',
                                         'openai', 'fixture-ranker', '', '', 'APPLY']))
        self.verify.assert_called_once_with(site=SITE, selector='Observations', by_name=True, nodes={},
                                            reader=READER, publisher=None, probe_cql=True)
        self.persist.assert_called_once_with(ConfigV1(self.verify.return_value, 'model', FeatureFlags(recall=True),
                                                      ModelTarget('openai', 'fixture-ranker')))

    def test_profile_io_failure_is_reported_without_exception_details(self):
        self.persist.side_effect = OSError('private profile path')
        self.assertFalse(self.setup_with([SITE, '', 'OBS', '', '', '', '', '', 'APPLY']))
        self.persist.assert_called_once_with(ConfigV1(TARGET))
        self.assertEqual(self.reports[-1], 'Setup aborted: profile I/O failed')
        self.assertNotIn('private profile path', '\n'.join(self.reports))


class ContractCoverage(unittest.TestCase):
    def test_model_targets_reject_implicit_providers_and_raw_urls(self):
        for provider, model in (('Auto', 'ranker'), ('DEFAULT', 'ranker'), ('openai', 'https://model.invalid')):
            with self.subTest(provider=provider, model=model), self.assertRaisesRegex(SetupError, 'Explicit Hermes'):
                ModelTarget(provider, model)

    def test_configuration_rejects_noncanonical_or_unusable_bindings(self):
        for fields, message in (
            ({'site': SITE + '/wiki'}, 'Non-canonical target binding'),
            ({'space_id': 123}, 'Non-canonical target binding'),
            ({'nodes': {'Operations': 456}}, 'Non-canonical node binding'),
            ({'nodes': {'Elsewhere': '456'}}, 'Kherep node names'),
            ({'space_key': 'OBS\n'}, 'Invalid space key'),
            ({'publisher_account_id': 'bad account'}, 'Invalid Atlassian account ID'),
        ):
            with self.subTest(fields=fields), self.assertRaisesRegex(SetupError, message):
                ConfigV1(replace(TARGET, **fields))
        with self.assertRaisesRegex(SetupError, 'Choose model or twg'):
            ConfigV1(TARGET, search_backend='unknown')

    def test_deserialization_rejects_malformed_configuration(self):
        valid = ConfigV1(TARGET).to_dict()
        for data, message in (
            (valid | {'unrecognized': True}, 'Invalid Central Brain configuration fields'),
            ({k: v for k, v in valid.items() if k != 'features'}, 'Invalid Central Brain configuration fields'),
            (valid | {'features': {'recall': False}}, 'Both Central Brain feature flags must be specified'),
            (valid | {'features': []}, 'Both Central Brain feature flags must be specified'),
            (valid | {'target': []}, 'Invalid Central Brain configuration values'),
            (valid | {'ranker': {'provider': 'openai'}}, 'Invalid Central Brain configuration values'),
        ):
            with self.subTest(data=data), self.assertRaisesRegex(SetupError, message):
                ConfigV1.from_dict(data)

    def test_truncated_search_cannot_claim_verified_empty(self):
        with self.assertRaisesRegex(ValueError, 'Incomplete search cannot establish verified empty'):
            SearchResult(SearchState.VERIFIED_EMPTY, truncated=True)
        self.assertTrue(SearchResult(SearchState.UNAVAILABLE, truncated=True).truncated)
