import html
import json
from pathlib import Path
import time
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from central_brain.contracts import ConfigV2, ConnectorTarget, FeatureFlags, Finding, ModelTarget, Scope
from central_brain.observation_writer import ObservationError
from central_brain.publisher_v2 import MARKER, Publisher, managed_content
from central_brain.setup_v2 import Destination
from central_brain.transport import ConnectorError, ConnectionNeedsAttention, LabelConflict, ServiceBinding
from confluence_fixture import FixtureReader, SITE, reply, user


class FakePublisherClient(FixtureReader):
    """Mutation seam for managed-content algorithm tests only."""

    def write(self, expected, operation, args):
        if self.identity() != expected:
            raise ConnectionNeedsAttention('connection_needs_attention')
        raw = self.dispatch(operation, args | {'connector_alias': self.alias}, 'fixture')
        try:
            data = json.loads(raw)
        except ValueError:
            raise ConnectorError('publication_unconfirmed') from None
        response = data.get('response', {})
        error = data.get('error', {})
        if data.get('account', self.alias) != self.alias:
            raise ConnectionNeedsAttention('connection_alias_mismatch')
        if response.get('successful') is True:
            return response['data']
        if (response.get('statusCode') == 409 or error.get('code') in ('CONFLICT', 'LABEL_ALREADY_EXISTS')) and operation == 'ADD_CONTENT_LABEL':
            raise LabelConflict('publication_label_conflict')
        raise ConnectorError('publication_unconfirmed')


class PublisherV2Tests(unittest.TestCase):
    def setUp(self):
        self.origin = {'base': SITE + '/wiki'}
        self.binding = ServiceBinding('codex', 'account-1', SITE, 'fixture-cloud')
        self.config = ConfigV2(ConnectorTarget(self.binding, '1', 'KB', {'Operations': '11'}),
                               FeatureFlags(False, True), ModelTarget('rank', 'one'), ModelTarget('write', 'two'))
        self.scope = Scope.bind(Path.cwd(), self.config.target)
        self.calls = []
        self.known: dict | None = None
        self.history = {}
        self.labels = {'operator-added'}
        self.finding = Finding('A durable observation for this test.', 'assumed', 'Operations', 'session',
                               '00000000-0000-4000-8000-000000000001', '2026-01-01T00:00:00Z', 'write/two')

    def dispatch(self, name, args, request_id):
        op = name.split('__')[-1]
        self.calls.append((op, args))
        if op == 'GET_CURRENT_USER':
            return user()
        if op == 'GET_SPACE_BY_ID':
            return reply({'id': '1', 'key': 'KB', 'status': 'current', 'homepageId': '10', 'name': 'Knowledge',
                          '_links': self.origin})
        if op == 'GET_PAGE_BY_ID':
            if args['id'] == '11':
                return reply({'id': '11', 'spaceId': '1', 'status': 'current', 'title': 'Operations', '_links': self.origin})
            if 'version' in args:
                return reply(self.history[args['version']] | {'status': 'historical'})
            return reply(self.known)
        if op == 'GET_PAGES_BY_TITLE':
            found = self.known is not None and self.known['title'].casefold() == args['title'].casefold()
            return reply({'results': [self.known] if found else [], '_links': self.origin})
        if op == 'CQL_SEARCH':
            rows = [] if self.known is None else [{'content': self.known | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}}}]
            if ' AND label = ' in args['cql'] and args['cql'].rsplit('"', 2)[1] not in self.labels:
                rows = []
            if ' OR text ~ ' in args['cql'] and rows:
                label, text = args['cql'].split('"')[-4::2]
                if label not in self.labels and text not in self.known['body']['storage']['value']:
                    rows = []
            return reply({'results': rows, 'size': len(rows), 'start': 0, 'totalSize': len(rows), '_links': self.origin})
        if op in ('CREATE_PAGE', 'UPDATE_PAGE'):
            if op == 'UPDATE_PAGE':
                assert self.known is not None
                self.history[self.known['version']['number']] = deepcopy(self.known)
            body = args['body']['storage'] if op == 'CREATE_PAGE' else args['body']
            self.known = {'id': '12', 'spaceId': '1', 'parentId': '11', 'status': 'current', 'title': args['title'],
                          'body': {'storage': body}, 'version': args.get('version', {'number': 1}), '_links': self.origin}
            return reply({'id': '12'})
        if op == 'GET_LABELS_FOR_PAGE':
            return reply({'results': [{'prefix': 'global', 'name': name} for name in self.labels], '_links': self.origin})
        if op == 'ADD_CONTENT_LABEL':
            self.labels.update(item['name'] for item in args['labels'])
            return reply({'results': []})
        raise AssertionError(op)

    def publish(self, finding=None, *, reserve=lambda *_: True, scope=None, key='a' * 64):
        publisher = Publisher(self.config, self.scope, FakePublisherClient(self.dispatch, alias='example'), reserve=reserve)
        return publisher.publish(scope or self.scope, finding or self.finding, idempotency_key=key,
                                 deadline=time.monotonic() + 60)

    def test_new_page_uses_mapped_parent_then_adds_only_missing_labels(self):
        self.assertEqual(self.publish().page_id, '12')
        self.assertIn('operator-added', self.labels)
        self.assertIn('type-observation', self.labels)
        self.assertIn('cb-managed', self.labels)
        self.assertIn('cb-state-1-assumed', self.labels)
        create = next(args for name, args in self.calls if name == 'CREATE_PAGE')
        self.assertEqual(create['parentId'], '11')
        self.assertEqual(create['spaceId'], '1')
        self.assertTrue(self.publish().duplicate)
        self.assertEqual([name for name, _ in self.calls].count('CREATE_PAGE'), 1)

    def test_duplicate_does_not_claim_authorship_or_accept_a_changed_revision(self):
        self.publish()
        client = FakePublisherClient(self.dispatch, alias='example')
        publisher = Publisher(self.config, self.scope, client, reserve=lambda *_: True)
        prepared = publisher.prepare(self.scope, self.finding, 'a' * 64, time.monotonic() + 5)
        destination = Destination(client, self.config.target)
        expected = deepcopy(self.known)
        assert expected is not None
        drift = expected | {'version': {'number': 2}}
        with (patch.object(destination, 'page', side_effect=[expected, drift]),
              self.assertRaisesRegex(ObservationError, '^publication_readback_mismatch$')):
            prepared.commit(destination, '12', expected=expected)

    def test_inline_code_and_html_entities_round_trip_without_creating_markup(self):
        brief = 'The `parser` handles Tom & Jerry\'s "fixture" input.'
        self.publish(replace(self.finding, observation=brief))
        create = next(args for name, args in self.calls if name == 'CREATE_PAGE')
        self.assertIn(html.escape(brief).replace('`', '&#96;'), create['body']['storage']['value'])
        self.assertEqual(managed_content(self.known)[1], 'Finding: ' + brief)

    def test_replacement_updates_managed_page_in_place_with_next_version(self):
        from dataclasses import replace
        self.publish()
        self.labels.remove('cb-managed')
        change = replace(self.finding, observation='The corrected durable observation for this test.',
                         related_page_ids=('12',), replace_page_id='12')
        self.assertEqual(self.publish(change).page_id, '12')
        update = next(args for name, args in self.calls if name == 'UPDATE_PAGE')
        self.assertEqual(update['version']['number'], 2)
        self.assertIn(html.escape(change.observation), update['body']['value'])
        self.assertIn('cb-managed', self.labels)
        self.assertIn('cb-state-1-assumed', self.labels)

    def test_unmanaged_page_cannot_be_replaced(self):
        from dataclasses import replace
        self.publish()
        self.known['body']['storage']['value'] = '<p>Unmanaged user content</p>'
        change = replace(self.finding, replace_page_id='12', related_page_ids=('12',))
        with self.assertRaises(ObservationError):
            self.publish(change)
        self.assertNotIn('UPDATE_PAGE', [op for op, _ in self.calls])

    def test_withdrawal_and_reconfirmation_do_not_remove_existing_label(self):
        from dataclasses import replace
        self.publish()
        self.assertEqual(self.publish(replace(self.finding, outdated=True)).page_id, '12')
        self.assertIn('cb-state-2-outdated', self.labels)
        self.assertIn('Evidence state: outdated', self.known['body']['storage']['value'])
        with self.assertRaisesRegex(ObservationError, 'reconfirmation_requires_current_evidence'):
            self.publish()
        self.assertEqual(self.publish(replace(self.finding, reconfirmed=True)).page_id, '12')
        self.assertIn('cb-state-2-outdated', self.labels)
        self.assertIn('cb-state-3-confirmed', self.labels)
        self.assertTrue(self.publish(replace(self.finding, reconfirmed=True)).duplicate)
        self.assertNotIn('cb-state-4-confirmed', self.labels)
        self.assertIn('Evidence state: reconfirmed', self.known['body']['storage']['value'])
        self.assertNotIn('DELETE_PAGE', [op for op, _ in self.calls])

    def test_changed_identity_between_create_and_labels_holds_writes(self):
        original = self.dispatch

        def switched(name, args, request_id):
            if name.endswith('GET_CURRENT_USER') and self.known is not None:
                self.calls.append(('GET_CURRENT_USER', args))
                return user('other-account')
            return original(name, args, request_id)

        self.dispatch = switched
        with self.assertRaisesRegex(ConnectionNeedsAttention, 'connection_needs_attention'):
            self.publish()
        self.assertIsNotNone(self.known)
        self.assertNotIn('ADD_CONTENT_LABEL', [op for op, _ in self.calls])

    def test_conflicting_update_rereads_without_another_write(self):
        from dataclasses import replace
        original = self.dispatch
        self.publish()

        def conflict(name, args, request_id):
            if name.endswith('UPDATE_PAGE'):
                self.calls.append(('UPDATE_PAGE', args))
                return json.dumps({'error': {'code': 'CONFLICT'}})
            return original(name, args, request_id)

        self.dispatch = conflict
        change = replace(self.finding, observation='A corrected durable observation for this test.',
                         related_page_ids=('12',), replace_page_id='12')
        with self.assertRaisesRegex(ObservationError, 'update_reconciliation_required'):
            self.publish(change)
        operations = [op for op, _ in self.calls]
        self.assertEqual(operations.count('UPDATE_PAGE'), 1)
        self.assertEqual(operations[-1], 'GET_PAGE_BY_ID')

    def test_refused_update_propagates_connection_error_without_reconciliation(self):
        self.publish()
        self.calls.clear()
        original = self.dispatch

        def switched(name, args, request_id):
            if name.endswith('GET_CURRENT_USER'):
                self.calls.append(('GET_CURRENT_USER', args))
                return user('other-account')
            return original(name, args, request_id)

        self.dispatch = switched
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^connection_needs_attention$'):
            self.publish(replace(self.finding, outdated=True))
        operations = [op for op, _ in self.calls]
        self.assertNotIn('UPDATE_PAGE', operations)
        self.assertEqual(operations[-1], 'GET_CURRENT_USER')

    def test_withdrawal_survives_label_failure_and_retry_repairs_only_the_label(self):
        self.publish()
        dispatch = self.dispatch
        withdrawal = replace(self.finding, outdated=True)

        def fail_labels(name, args, request_id):
            if name.endswith('ADD_CONTENT_LABEL'):
                return '{"error":{"code":"UPSTREAM_ERROR"}}'
            return dispatch(name, args, request_id)

        self.dispatch = fail_labels
        with self.assertRaisesRegex(ObservationError, '^publication_unconfirmed$'):
            self.publish(withdrawal)
        assert self.known is not None
        withdrawn = self.known.copy()
        content = managed_content(withdrawn)
        assert content is not None
        self.assertEqual(content[2], 'Evidence state: outdated')
        self.assertNotIn('outdated', self.labels)

        self.dispatch = dispatch
        self.calls.clear()
        with self.assertRaisesRegex(ObservationError, '^reconfirmation_requires_current_evidence$'):
            self.publish(replace(self.finding, evidence='confirmed', revisions=('demo@' + 'a' * 40,)))
        self.assertNotIn('UPDATE_PAGE', [op for op, _ in self.calls])
        self.assertEqual(self.known, withdrawn)

        self.assertTrue(self.publish(withdrawal).duplicate)
        self.assertIn('cb-state-2-outdated', self.labels)
        self.assertEqual(self.known, withdrawn)
        operations = [op for op, _ in self.calls]
        self.assertNotIn('UPDATE_PAGE', operations)
        self.assertEqual(operations.count('ADD_CONTENT_LABEL'), 1)

    def test_reconfirmation_must_follow_an_existing_outdated_label(self):
        self.publish()
        with self.assertRaisesRegex(ObservationError, 'reconfirmation_requires_outdated_label'):
            self.publish(replace(self.finding, reconfirmed=True))
        self.assertNotIn('UPDATE_PAGE', [op for op, _ in self.calls])

    def test_numbered_label_conflict_retries_once_from_fresh_history(self):
        for outcome in ('retry_succeeded', 'retry_conflicted', 'no_sequence_advance', 'body_changed'):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.publish()
                dispatch = self.dispatch
                attempted = []

                def collide(name, args, request_id):
                    if name.endswith('ADD_CONTENT_LABEL'):
                        attempted.append(args['labels'][0]['name'])
                        if len(attempted) == 1:
                            if outcome != 'no_sequence_advance':
                                self.labels.add('cb-state-2-outdated')
                            if outcome == 'body_changed':
                                assert self.known is not None
                                self.known['version'] = {'number': 3}
                            return json.dumps({'response': {'successful': False, 'statusCode': 409}})
                        if outcome == 'retry_conflicted':
                            return json.dumps({'error': {'code': 'LABEL_ALREADY_EXISTS'}})
                    return dispatch(name, args, request_id)

                self.dispatch = collide
                withdrawal = replace(self.finding, outdated=True)
                if outcome == 'retry_succeeded':
                    self.publish(withdrawal)
                    self.assertTrue({'cb-state-1-assumed', 'cb-state-2-outdated', 'cb-state-3-outdated'} <= self.labels)
                else:
                    diagnostic = 'publication_readback_mismatch' if outcome == 'body_changed' else 'publication_label_conflict'
                    with self.assertRaisesRegex(ObservationError, diagnostic):
                        self.publish(withdrawal)
                count = 1 if outcome in ('no_sequence_advance', 'body_changed') else 2
                self.assertEqual(attempted, ['cb-state-2-outdated', 'cb-state-3-outdated'][:count])
                del self.dispatch

    def test_legacy_withdrawal_gets_number_one_on_explicit_reconfirmation(self):
        self.publish()
        self.labels.remove('cb-state-1-assumed')
        self.labels.add('outdated')
        with self.assertRaisesRegex(ObservationError, 'reconfirmation_requires_current_evidence'):
            self.publish()
        self.publish(replace(self.finding, reconfirmed=True))
        self.assertTrue({'outdated', 'cb-state-1-confirmed'} <= self.labels)

    def test_successful_label_write_requires_latest_state_readback(self):
        self.publish()
        dispatch = self.dispatch

        def superseded(name, args, request_id):
            result = dispatch(name, args, request_id)
            if name.endswith('ADD_CONTENT_LABEL'):
                self.labels.add('cb-state-3-confirmed')
            return result

        self.dispatch = superseded
        with self.assertRaisesRegex(ObservationError, 'publication_labels_unconfirmed'):
            self.publish(replace(self.finding, outdated=True))

    def test_reconfirmation_does_not_overtake_a_new_withdrawal_during_body_write(self):
        self.publish()
        self.publish(replace(self.finding, outdated=True))
        dispatch = self.dispatch

        def withdrawn_again(name, args, request_id):
            result = dispatch(name, args, request_id)
            if name.endswith('UPDATE_PAGE'):
                self.labels.add('cb-state-3-outdated')
            return result

        self.dispatch = withdrawn_again
        with self.assertRaisesRegex(ObservationError, 'publication_labels_unconfirmed'):
            self.publish(replace(self.finding, reconfirmed=True))
        self.dispatch = dispatch
        self.assert_reconfirmation_refused_without_mutation()
        self.assertNotIn('cb-state-4-confirmed', self.labels)

    def test_fresh_event_can_reconfirm_identical_text_after_label_only_withdrawal(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.setUp()
                self.publish()
                self.publish(replace(self.finding, outdated=True))
                reconfirmation = replace(self.finding, reconfirmed=True)
                self.publish(reconfirmation, key='b' * 64)
                if legacy:
                    self.remove_reconfirmation_key('b' * 64)
                self.labels.add('cb-state-4-outdated')
                fresh = replace(reconfirmation, turn_id='00000000-0000-4000-8000-000000000002')
                self.assertFalse(self.publish(fresh, key='c' * 64).duplicate)
                self.assertIn('cb-state-5-confirmed', self.labels)

    def remove_reconfirmation_key(self, key):
        assert self.known is not None
        revision = self.known['version']['number']
        body = self.known['body']['storage']
        old = body['value']
        body['value'] = old.replace(f' for event {key} at version {revision}', '')
        self.assertNotEqual(body['value'], old)

    def test_reconfirmation_cannot_repair_a_reinstated_old_body_at_a_new_version(self):
        self.publish()
        self.publish(replace(self.finding, outdated=True))
        reconfirmation = replace(self.finding, reconfirmed=True)
        self.publish(reconfirmation, key='b' * 64)
        assert self.known is not None
        self.known['version'] = {'number': 4}
        self.calls.clear()
        with self.assertRaisesRegex(ObservationError, 'publication_labels_unconfirmed'):
            self.publish(reconfirmation, key='b' * 64)
        self.assertFalse({'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in self.calls})

    def test_reconfirmation_fails_closed_when_historical_body_or_version_is_unproven(self):
        self.publish()
        self.publish(replace(self.finding, outdated=True))
        historical = self.history[1]
        for update, diagnostic in (
            ({'version': {'number': 9}}, 'publication_unconfirmed'),
            ({'version': {'number': True}}, 'publication_unconfirmed'),
            ({'body': {'storage': {'value': '<p>Unmanaged</p>'}}}, 'publication_labels_unconfirmed'),
        ):
            with self.subTest(update=update):
                self.history[1] = historical | update
                self.calls.clear()
                with self.assertRaisesRegex(ObservationError, f'^{diagnostic}$'):
                    self.publish(replace(self.finding, reconfirmed=True))
                self.assertFalse({'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in self.calls})

    def test_reconfirmation_requires_readback_at_its_bound_revision(self):
        self.publish()
        self.publish(replace(self.finding, outdated=True))
        dispatch = self.dispatch

        def superseded(name, args, request_id):
            result = dispatch(name, args, request_id)
            if name.endswith('UPDATE_PAGE'):
                assert self.known is not None
                self.known['version'] = {'number': args['version']['number'] + 1}
            return result

        self.dispatch = superseded
        self.calls.clear()
        with self.assertRaisesRegex(ObservationError, 'publication_readback_mismatch'):
            self.publish(replace(self.finding, reconfirmed=True))
        self.assertNotIn('ADD_CONTENT_LABEL', [op for op, _ in self.calls])

    def test_ordinary_confirmation_does_not_overtake_withdrawal_during_body_write(self):
        self.publish()
        dispatch = self.dispatch

        def withdrawn(name, args, request_id):
            result = dispatch(name, args, request_id)
            if name.endswith('UPDATE_PAGE'):
                self.labels.add('cb-state-2-outdated')
            return result

        self.dispatch = withdrawn
        self.calls.clear()
        with self.assertRaisesRegex(ObservationError, 'publication_labels_unconfirmed'):
            self.publish(replace(self.finding, evidence='confirmed', revisions=('demo@' + 'a' * 40,)))
        self.assertNotIn('ADD_CONTENT_LABEL', [op for op, _ in self.calls])

    def test_exhausted_number_blocks_new_transition_before_body_write(self):
        self.publish()
        self.labels.add('cb-state-999999999-assumed')
        self.assertTrue(self.publish().duplicate)
        self.calls.clear()
        with self.assertRaisesRegex(ObservationError, 'publication_state_sequence_unavailable'):
            self.publish(replace(self.finding, outdated=True))
        self.assertFalse({'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in self.calls})

    def test_unbound_legacy_reconfirmation_does_not_repair_missing_label(self):
        self.publish()
        self.publish(replace(self.finding, outdated=True))
        assert self.known is not None
        body = self.known['body']['storage']
        body['value'] = body['value'].replace('Evidence state: outdated', 'Evidence state: reconfirmed')
        self.assert_reconfirmation_refused_without_mutation()

    def assert_reconfirmation_refused_without_mutation(self):
        self.calls.clear()
        with self.assertRaisesRegex(ObservationError, 'publication_labels_unconfirmed'):
            self.publish(replace(self.finding, reconfirmed=True))
        self.assertFalse({'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in self.calls})

    def test_reconfirmation_conflict_with_matching_commit_does_not_allocate_again(self):
        self.publish()
        self.publish(replace(self.finding, outdated=True))
        dispatch = self.dispatch
        attempts = []

        def already_committed(name, args, request_id):
            result = dispatch(name, args, request_id)
            if name.endswith('ADD_CONTENT_LABEL'):
                attempts.append(args['labels'])
                return '{"error":{"code":"LABEL_ALREADY_EXISTS"}}'
            return result

        self.dispatch = already_committed
        self.publish(replace(self.finding, reconfirmed=True))
        self.assertEqual(len(attempts), 1)
        self.assertIn('cb-state-3-confirmed', self.labels)
        self.assertNotIn('cb-state-4-confirmed', self.labels)

    def test_vendor_create_failure_is_reported_as_unconfirmed(self):
        original = self.dispatch

        def fail(name, args, request_id):
            if name.endswith('CREATE_PAGE'):
                return '{"error":{"code":"CONFLICT"}}'
            return original(name, args, request_id)

        self.dispatch = fail
        with self.assertRaisesRegex(ObservationError, '^publication_unconfirmed$'):
            self.publish()
        self.assertIsNone(self.known)

    def test_publication_admission_rejects_invalid_requests_before_io(self):
        for changes, error in (
            ({'scope': replace(self.scope, space_id='2')}, 'publication_disabled_or_wrong_scope'),
            ({'key': 'invalid'}, 'invalid_publication'),
            ({'finding': replace(self.finding, replace_page_id='12')}, 'invalid_replacement_target'),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ObservationError, error):
                self.publish(**changes)
        self.assertEqual(self.calls, [])

    def test_no_page_is_created_for_withdrawal_or_unresolved_reservation(self):
        with self.assertRaisesRegex(ObservationError, 'evidence_change_has_no_existing_fact'):
            self.publish(replace(self.finding, outdated=True))
        with self.assertRaisesRegex(ObservationError, 'publication_reconciliation_required'):
            self.publish(reserve=lambda *_: False)
        self.assertNotIn('CREATE_PAGE', [op for op, _ in self.calls])

    def test_ambiguous_title_or_explicit_replacement_does_not_mutate(self):
        self.publish()
        dispatch = self.dispatch

        def duplicate(name, args, request_id):
            if name.endswith('CQL_SEARCH'):
                assert self.known is not None
                row = self.known | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}}
                return reply({'results': [{'content': row}, {'content': row | {'id': '13'}}], 'size': 2,
                              'start': 0, 'totalSize': 2, '_links': self.origin})
            return dispatch(name, args, request_id)

        self.calls.clear()
        self.dispatch = duplicate
        with self.assertRaisesRegex(ObservationError, 'ambiguous_fact'):
            self.publish()
        self.dispatch = dispatch
        with self.assertRaisesRegex(ObservationError, 'ambiguous_fact'):
            self.publish(replace(self.finding, related_page_ids=('13',), replace_page_id='13'))
        self.assertFalse({'CREATE_PAGE', 'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in self.calls})

    def test_title_conflict_and_invalid_version_do_not_update(self):
        self.publish()
        self.calls.clear()
        assert self.known is not None
        self.known['body']['storage']['value'] = self.known['body']['storage']['value'].replace(
            self.finding.observation, 'Different existing fact.')
        with self.assertRaisesRegex(ObservationError, 'title_conflict'):
            self.publish()
        self.known['version'] = {'number': 0}
        with self.assertRaisesRegex(ObservationError, 'invalid_page_version'):
            self.publish(replace(self.finding, related_page_ids=('12',), replace_page_id='12'))
        self.assertNotIn('UPDATE_PAGE', [op for op, _ in self.calls])

    def test_ambiguous_update_with_matching_readback_succeeds_without_retry(self):
        self.publish()
        dispatch = self.dispatch

        def lost_response(name, args, request_id):
            result = dispatch(name, args, request_id)
            return 'invalid JSON' if name.endswith('UPDATE_PAGE') else result

        self.dispatch = lost_response
        change = replace(self.finding, observation='A replacement observation for this test.',
                         related_page_ids=('12',), replace_page_id='12')
        self.assertEqual(self.publish(change).page_id, '12')
        self.assertEqual([op for op, _ in self.calls].count('UPDATE_PAGE'), 1)

    def test_create_readback_and_labels_must_be_confirmed(self):
        dispatch = self.dispatch

        for alteration, error in (({'parentId': '99'}, 'publication_readback_mismatch'),
                                  ({'body': {'storage': {'value': '<p>Other</p>'}}}, 'publication_readback_mismatch'),
                                  ({}, 'publication_labels_unconfirmed')):
            def mismatch(name, args, request_id, changes=alteration):
                if name.endswith('ADD_CONTENT_LABEL'):
                    return reply({'results': []})
                result = dispatch(name, args, request_id)
                if name.endswith('CREATE_PAGE'):
                    assert self.known is not None
                    self.known.update(changes)
                return result

            with self.subTest(alteration=alteration), self.assertRaisesRegex(ObservationError, error):
                self.known = None
                self.dispatch = mismatch
                self.publish()

    def test_managed_body_rejects_foreign_markup_and_invalid_state(self):
        template = '<p>' + MARKER + '</p><p>Finding: example</p><p>Evidence state: unknown</p>' + '<p>extra</p>' * 3
        for value in (False, '<div>before</div><p>Fact</p>', '<p>Fact</p><div>after</div>', template):
            with self.subTest(value=value):
                self.assertIsNone(managed_content({'body': {'storage': {'value': value}}}))

    def test_runtime_label_uses_the_platform_at_publication_time(self):
        for platform, expected in (('darwin', 'runtime-hermes-mac'), ('win32', 'runtime-hermes-win')):
            with self.subTest(platform=platform), patch('central_brain.publisher_v2.sys.platform', platform):
                self.publish()
                self.assertIn(expected, self.labels)
