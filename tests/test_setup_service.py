from copy import deepcopy
from dataclasses import replace
import unittest

from unittest.mock import Mock, patch

from central_brain.onboarding import SetupError
from central_brain.transport import ConnectionNeedsAttention
import test_setup_v2 as fixtures
from confluence_fixture import FixtureReader, reply, user


class SetupApplyTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.SetupV2Tests()
        fixture.setUp()
        self.calls = []
        self.snapshot = {'memory': {'provider': 'previous'}, 'other': {'untouched': True}}
        self.revision = 'original'
        self.saved = []
        self.clock = 0
        self.client = FixtureReader(lambda op, args, request_id: {
            'GET_CURRENT_USER': user(), 'GET_SPACE_BY_ID': reply(fixture.space), 'CQL_SEARCH': reply(fixture.search),
        }[op.split('__')[-1]], alias='example')
        self.draft = {'space_id': '1', 'space_key': 'KB', 'recall': False, 'auto_write': False}

    def service(self):
        from central_brain.setup_service import Setup
        return Setup(lambda: self.revision, self.persist, clock=lambda: self.clock)

    def persist(self, revision, config, operation):
        if revision != self.revision:
            return 'rejected'
        self.saved.append(operation)
        self.snapshot = deepcopy(self.snapshot)
        self.snapshot['memory'] = {'provider': 'central-brain', 'central-brain': config.to_dict()}
        self.revision = 'applied'
        return 'saved'

    def test_apply_only_after_check_and_explicit_confirmation(self):
        service = self.service()
        checked = service.verify('profile-a', 'caller-a', self.client, self.client.identity(), self.draft, 'original')
        self.assertEqual(self.snapshot['memory']['provider'], 'previous')
        self.assertEqual(service.apply('profile-a', 'caller-a', checked.id, 'operation', False), 'rejected')
        self.assertEqual(service.apply('profile-a', 'caller-a', checked.id, 'operation', True), 'saved')
        self.assertEqual(service.apply('profile-a', 'caller-a', checked.id, 'operation', True), 'saved')
        self.assertEqual(self.saved, ['operation'])
        self.assertEqual(service.result('profile-a', 'caller-a', 'operation'), 'saved')
        self.revision = 'reprovisioned'
        self.assertEqual(service.result('profile-a', 'caller-a', 'operation'), 'unknown')
        service.revision = Mock(side_effect=OSError)
        self.assertEqual(service.result('profile-a', 'caller-a', 'operation'), 'unknown')

    def test_config_readback_error_after_persist_does_not_report_saved(self):
        service = self.service()
        checked = service.verify('profile', 'caller', self.client, self.client.identity(), self.draft, 'original')
        service.revision = Mock(side_effect=['original', OSError])
        self.assertEqual(service.apply('profile', 'caller', checked.id, 'operation', True), 'unknown')
        self.assertEqual(self.saved, ['operation'])

    def test_verification_does_not_cross_caller_or_profile(self):
        service = self.service()
        checked = service.verify('profile-a', 'caller-a', self.client, self.client.identity(), self.draft, 'original')
        self.assertEqual(service.apply('profile-b', 'caller-a', checked.id, 'operation', True), 'rejected')
        self.assertEqual(service.apply('profile-a', 'caller-b', checked.id, 'operation', True), 'rejected')
        self.assertEqual(self.saved, [])

    def test_expired_check_is_not_applied(self):
        service = self.service()
        checked = service.verify('profile-a', 'caller-a', self.client, self.client.identity(), self.draft, 'original')
        self.clock = 600
        self.assertEqual(service.apply('profile-a', 'caller-a', checked.id, 'operation', True), 'rejected')
        self.assertEqual(self.saved, [])

    def test_settings_revision_change_invalidates_current_check(self):
        service = self.service()
        binding = self.client.identity()
        checked = service.verify('profile', 'caller', self.client, binding, self.draft, 'original')
        self.revision = 'changed'
        with self.assertRaisesRegex(SetupError, 'Settings changed'):
            service.verify('profile', 'other', self.client, binding, self.draft, 'original')
        self.assertEqual(service.apply('profile', 'caller', checked.id, 'operation', True), 'rejected')
        self.assertEqual(self.saved, [])

    def test_apply_refuses_changed_or_failed_identity(self):
        binding = self.client.identity()
        for outcome in (replace(binding, account_id='changed'), ConnectionNeedsAttention('unavailable')):
            with self.subTest(outcome=outcome):
                service = self.service()
                checked = service.verify('profile', 'caller', self.client, binding, self.draft, 'original')
                with patch.object(self.client, 'identity', side_effect=[outcome]):
                    self.assertEqual(service.apply('profile', 'caller', checked.id, 'operation', True), 'rejected')
        self.assertEqual(self.saved, [])

    def test_uncertain_persistence_is_reconciled_without_retry(self):
        with patch.object(self, 'persist', side_effect=OSError) as persist:
            service = self.service()
            checked = service.verify('profile', 'caller', self.client, self.client.identity(), self.draft, 'original')
            self.assertEqual(service.apply('profile', 'caller', checked.id, 'operation', True), 'unknown')
            self.assertEqual(service.result('profile', 'caller', 'operation'), 'unknown')
            self.assertEqual(service.apply('profile', 'caller', checked.id, 'operation', True), 'unknown')
            persist.assert_called_once()

    def test_check_and_reconciliation_registries_are_bounded(self):
        binding = self.client.identity()
        service = self.service()
        checks = [service.verify('profile', str(i), self.client, binding, self.draft, 'original') for i in range(129)]
        self.assertEqual(service.apply('profile', '0', checks[0].id, 'evicted', True), 'rejected')
        for i, checked in enumerate(checks[1:], 1):
            self.assertEqual(service.apply('profile', str(i), checked.id, 'operation', True),
                             'saved' if i == 1 else 'rejected')
        final = service.verify('profile', 'latest', self.client, binding, self.draft, 'applied')
        self.assertEqual(service.apply('profile', 'latest', final.id, 'operation', True), 'saved')
        self.assertEqual(service.result('profile', '1', 'operation'), 'unknown')
