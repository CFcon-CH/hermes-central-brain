import unittest

from central_brain import contracts, onboarding
from central_brain.setup_v2 import Destination, check, discover_spaces, draft_config, listing
from central_brain.transport import Binding, Confluence, ConnectionNeedsAttention, ServiceBinding
from test_connector import reply, user, SITE


class SetupV2Tests(unittest.TestCase):
    def check(self, responses, **changes):
        self.calls = []
        responses = iter(responses)

        def dispatch(name, args, request_id):
            self.calls.append(name.split('__')[-1])
            return next(responses)

        client = Confluence(dispatch, alias='example')
        if changes.get('auto_write'):
            original = client.identity

            def identity():
                bound = original()
                return ServiceBinding('codex', bound.account_id, bound.site, 'fixture-cloud')

            client.identity = identity
        return check(client, {
            'space_id': '1', 'space_key': 'KB', 'recall': False, 'auto_write': False, **changes,
        })

    def setUp(self):
        self.space = {'id': '1', 'key': 'KB', 'status': 'current', 'homepageId': '10',
                      'name': 'Knowledge', '_links': {'base': SITE}}
        self.search = {'results': [], 'size': 0, 'limit': 1, 'start': 0, 'totalSize': 0, '_links': {'base': SITE}}

    def test_checked_empty_space_produces_v3_without_a_model_or_mutation(self):
        config = self.check([user(), reply(self.space), reply(self.search)])
        self.assertEqual(config.target.binding, Binding('example', 'account-1', SITE))
        self.assertEqual(config.to_dict()['schema_version'], 3)
        self.assertEqual(contracts.ConfigV2.from_dict(config.to_dict()), config)
        self.assertEqual(self.calls, ['GET_CURRENT_USER', 'GET_SPACE_BY_ID', 'CQL_SEARCH'])

    def test_legacy_config_fails_closed(self):
        with self.assertRaises(onboarding.SetupError):
            contracts.ConfigV2.from_dict({'schema_version': 1})

    def test_wrong_tenant_stops_at_space_stage(self):
        foreign = self.space | {'_links': {'base': 'https://other.atlassian.net'}}
        with self.assertRaises(ValueError):
            self.check([user(), reply(foreign)])
        self.assertEqual(self.calls, ['GET_CURRENT_USER', 'GET_SPACE_BY_ID'])

    def test_invalid_node_ancestry_aborts_read_only_check(self):
        page = {'id': '11', 'spaceId': '1', 'status': 'current', 'title': 'General', 'parentId': '12',
                'authorId': 'fixture', 'version': {'authorId': 'fixture'}, '_links': {'base': SITE}}
        invalid = page | {'id': '12', 'title': 'Operations'}
        with self.assertRaises(onboarding.SetupError):
            self.check([user(), reply(self.space), reply(self.search), reply(page), reply(invalid)],
                       auto_write=True, ranker={'provider': 'rank', 'model': 'one'},
                       writer={'provider': 'write', 'model': 'two'}, nodes={'Development/General': '11'})
        self.assertEqual(self.calls[-2:], ['GET_PAGE_BY_ID', 'GET_PAGE_BY_ID'])

    def test_valid_mapping_reports_success_without_mutations(self):
        page = {'id': '11', 'spaceId': '1', 'status': 'current', 'title': 'Operations', 'authorId': 'fixture',
                'version': {'authorId': 'fixture'}, '_links': {'base': SITE}}
        result = self.check([user(), reply(self.space), reply(self.search), reply(page)],
                            auto_write=True, ranker={'provider': 'rank', 'model': 'one'},
                            writer={'provider': 'write', 'model': 'two'}, nodes={'Operations': '11'})
        self.assertEqual(result.target.nodes, {'Operations': '11'})
        self.assertEqual(self.calls, ['GET_CURRENT_USER', 'GET_SPACE_BY_ID', 'CQL_SEARCH', 'GET_PAGE_BY_ID'])

    def test_invalid_draft_fields(self):
        base = {'space_id': '1', 'space_key': 'KB', 'recall': False, 'auto_write': False}
        binding = ServiceBinding('codex', 'account-1', SITE, 'fixture-cloud')
        for changes, code in (
            ({'extra': True}, 'Invalid|invalid'),
            ({'space_key': '  '}, 'Invalid Confluence text field'),
            ({'space_id': 1}, 'Select a space'),
            ({'recall': True}, 'Enter both provider and model'),
            ({'auto_write': True, 'nodes': {'Operations': 11}}, 'Invalid space node mapping'),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(onboarding.SetupError, code):
                draft_config(binding, base | changes)

    def test_read_only_check_rejects_changed_expected_binding(self):
        client = Confluence(lambda *args: user('changed'), alias='example')
        with self.assertRaisesRegex(ConnectionNeedsAttention, 'connection_binding_mismatch'):
            check(client, {}, expected=Binding('example', 'account-1', SITE))

    def test_space_discovery_follows_only_valid_cursors_and_sorts(self):
        path = '/api/v2/spaces'
        requests = []

        def dispatch(name, args, request_id):
            if name.endswith('GET_CURRENT_USER'):
                return user()
            requests.append(args)
            if 'cursor' not in args:
                return reply({'results': [self.space], '_links': {
                    'base': SITE, 'next': SITE + '/wiki' + path + '?cursor=next&status=archived'}})
            return reply({'results': [self.space | {'id': '2', 'name': 'Archive'}], '_links': {'base': SITE}})

        client = Confluence(dispatch, alias='example')
        options = discover_spaces(client, client.identity())
        self.assertEqual([row['id'] for row in options], ['2', '1'])
        self.assertEqual(requests[1], {'status': 'current', 'limit': 100, 'cursor': 'next', 'connector_alias': 'example'})

    def test_space_discovery_does_not_accept_changed_identity_or_duplicate_space(self):
        client = Confluence(lambda name, *_: user() if name.endswith('GET_CURRENT_USER') else
                            reply({'results': [self.space, self.space], '_links': {'base': SITE}}), alias='example')
        with self.assertRaisesRegex(ConnectionNeedsAttention, 'connection_binding_mismatch'):
            discover_spaces(client, Binding('example', 'changed', SITE))
        with self.assertRaisesRegex(onboarding.SetupError, 'Inconsistent space listing'):
            discover_spaces(client, client.identity())

    def test_pagination_never_accepts_untrusted_or_incomplete_listing(self):
        path = '/api/v2/spaces'
        for next_link, rows, code in (
            (False, [{}], 'Invalid pagination cursor'),
            ('https://example.invalid' + path + '?cursor=next', [{}], 'Invalid pagination cursor'),
            (path + '?cursor=next', [], 'Inconsistent Confluence pagination'),
            (path + '?cursor=next', [{}], 'Inconsistent Confluence pagination'),
            (None, [{}] * 101, 'Inconsistent Confluence pagination'),
        ):
            with self.subTest(next_link=next_link, rows=len(rows)), self.assertRaisesRegex(onboarding.SetupError, code):
                response = {'results': rows, '_links': {'next': next_link}}
                list(listing(lambda *_, data=response, **__: data, 'GET_SPACES', path, SITE))

        def endless(operation, *, limit, cursor='0'):
            return {'results': [{}], '_links': {'next': f'{path}?cursor={int(cursor) + 1}'}}

        with self.assertRaisesRegex(onboarding.SetupError, 'pagination limit exceeded'):
            list(listing(endless, 'GET_SPACES', path, SITE))

    def test_destination_rejects_wrong_space_and_archived_space(self):
        for changes, error in (({'key': 'OTHER'}, 'space binding mismatch'),
                               ({'status': 'archived'}, 'space is not current')):
            with self.subTest(changes=changes), self.assertRaisesRegex(onboarding.SetupError, error):
                self.check([user(), reply(self.space | changes)])

    def test_destination_rejects_foreign_pages_and_cyclic_parents(self):
        target = contracts.ConnectorTarget(Binding('example', 'account-1', SITE), '1', 'KB', {})
        page = {'id': '11', 'spaceId': '1', 'status': 'current', 'title': 'General', 'parentId': '11',
                '_links': {'base': SITE}}
        responses = iter([reply(self.space), reply(page | {'spaceId': '2'}), reply(page)])
        destination = Destination(Confluence(lambda *_: next(responses), alias='example'), target)
        with self.assertRaisesRegex(onboarding.SetupError, 'not a current page'):
            destination.page('11')
        with self.assertRaisesRegex(onboarding.SetupError, 'cyclic ancestry'):
            destination.node('Development/General', '11')

    def test_cql_rejects_impossible_counts_and_foreign_results(self):
        row = {'content': {'id': '11', 'space': {'id': '2', 'key': 'KB'}, 'type': 'page', 'status': 'current'}}
        for data, error in (({'totalSize': 1}, 'inconsistent CQL'),
                            ({'totalSize': 1, 'size': 1, 'results': [row]}, 'outside the bound current space')):
            with self.subTest(data=data), self.assertRaisesRegex(onboarding.SetupError, error):
                self.check([user(), reply(self.space), reply(self.search | data)])
