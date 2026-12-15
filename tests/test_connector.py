import json
import unittest

from central_brain import transport

SITE = 'https://example.atlassian.net'


def reply(data, *, alias='example'):
    return json.dumps({'account': alias, 'response': {'successful': True, 'data': data}})


def user(account='account-1', site=SITE):
    return reply({'type': 'known', 'accountId': account, '_links': {'base': site + '/wiki'}})


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.responses = iter(())
        self.binding = transport.Binding('example', 'account-1', SITE)
        self.client = transport.Confluence(self.dispatch, alias='example')

    def dispatch(self, name, args, request_id):
        self.calls.append((name.removeprefix('connectors__confluence__'), args, request_id))
        return next(self.responses)

    def test_identity_uses_account_and_canonical_site_from_connector(self):
        self.responses = iter([user()])
        self.assertEqual(self.client.identity(), self.binding)
        self.assertEqual(self.calls[0][:2], ('GET_CURRENT_USER', {'connector_alias': 'example'}))

    def test_every_mutation_is_refused_without_dispatch(self):
        for name in ('CREATE_PAGE', 'UPDATE_PAGE', 'ADD_CONTENT_LABEL'):
            with self.assertRaisesRegex(transport.ConnectionNeedsAttention, 'service_account_required'):
                self.client.write(self.binding, name, {})
        self.assertEqual(self.calls, [])

    def test_reads_reject_response_from_a_different_site(self):
        self.responses = iter([reply({'_links': {'base': 'https://other.atlassian.net/wiki'}})])
        with self.assertRaises(transport.ConnectionNeedsAttention):
            self.client.read('GET_SPACE_BY_ID', {'id': '1'}, site=SITE)

    def test_hermes_connection_errors_need_attention(self):
        for code, reason in (('ALIAS_REQUIRED', 'ALIAS_REQUIRED'), ('CONNECTION_EXPIRED', 'connection_needs_attention')):
            with self.subTest(code=code):
                self.responses = iter([json.dumps({'error': {'code': code}})])
                with self.assertRaisesRegex(transport.ConnectionNeedsAttention, f'^{reason}$'):
                    self.client.identity()

    def test_invalid_binding_fields_are_rejected(self):
        for fields, code in (
            (('bad alias', 'account-1', SITE), 'invalid_connection_alias'),
            ((None, '', SITE), 'connection_identity_unverified'),
            ((None, 'account-1', 'invalid'), 'connection_site_unverified'),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(transport.ConnectionNeedsAttention, code):
                transport.Binding(*fields)
        with self.assertRaisesRegex(transport.ConnectionNeedsAttention, '^service_account_unprovisioned$'):
            transport.ServiceBinding('unknown', 'fixture', SITE, 'fixture-cloud')

    def test_malformed_and_unsuccessful_envelopes_are_not_reads(self):
        for raw, code in (
            (None, 'connector_response_unavailable'),
            (reply([]), 'connector_response_unavailable'),
            ('{"error":"not available"}', 'connector_call_failed'),
            ('{"response":{"successful":false}}', 'connector_call_failed'),
            (reply({}, alias='other'), 'connection_alias_mismatch'),
            (reply({}), 'connection_site_unverified'),
            (reply({'_links': {'base': 'invalid'}}), 'connection_site_unverified'),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(transport.ConnectorError, code):
                self.responses = iter([raw])
                self.client.read('GET_SPACES', {}, site=SITE)

    def test_identity_rejects_unknown_user(self):
        self.responses = iter([reply({'type': 'anonymous'})])
        with self.assertRaisesRegex(transport.ConnectionNeedsAttention, 'connection_identity_unverified'):
            self.client.identity()

    def test_operation_and_selector_allowlist_precedes_transport(self):
        with self.assertRaisesRegex(transport.ConnectorError, 'unknown_connector_read'):
            self.client.read('CREATE_PAGE', {})
        with self.assertRaisesRegex(transport.ConnectorError, 'service_account_required'):
            self.client.write(self.binding, 'GET_SPACES', {})
        with self.assertRaisesRegex(transport.ConnectorError, 'connector_alias_override'):
            self.client.read('GET_SPACES', {'connector_alias': 'other'})
        self.assertEqual(self.calls, [])


    def test_default_dispatch_delegates_to_hermes_off_turn(self):
        import sys
        from types import ModuleType
        from unittest.mock import Mock, patch

        connectors = ModuleType('tools.connectors')
        dispatch = Mock(return_value=user())
        vars(connectors)['dispatch_connector_call'] = dispatch
        with patch.dict(sys.modules, {'tools.connectors': connectors}):
            self.assertEqual(transport.Confluence().identity(), transport.Binding(None, 'account-1', SITE))
        name, args, request_id = dispatch.call_args.args
        self.assertEqual((name, args), ('connectors__confluence__GET_CURRENT_USER', {}))
        self.assertTrue(request_id)
