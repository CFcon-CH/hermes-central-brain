import unittest
from unittest.mock import Mock

from central_brain.onboarding import SetupError, VerifiedTarget
from central_brain.wizard import run_setup

TARGET = VerifiedTarget('https://sample.atlassian.net', 'ba01b007-16ad-40c2-8962-345678901234',
                        '123', 'OBS', {}, 'fake-reader', None)


class Wizard(unittest.TestCase):
    def setUp(self):
        self.values = {'CENTRAL_BRAIN_READER_EMAIL': 'reader@example.invalid',
                       'CENTRAL_BRAIN_READER_TOKEN': 'synthetic-read'}
        self.verify = Mock(return_value=TARGET)
        self.persist = Mock()
        self.report = Mock()

    def run_wizard(self, answers):
        return run_setup(ask=Mock(side_effect=answers), report=self.report, read_secret=self.values.get,
                         verify_target=self.verify, persist=self.persist)

    def test_default_setup_does_not_enable_network_features(self):
        self.assertTrue(self.run_wizard([TARGET.site, '', 'OBS', '', '', '', '', '', 'APPLY']))
        config = self.persist.call_args.args[0]
        self.assertFalse(config.features.recall)
        self.assertFalse(config.features.auto_write)
        self.assertIsNone(self.verify.call_args.kwargs['publisher'])
        self.assertNotIn('synthetic-read', repr(self.report.call_args_list))

    def test_setup_failure_does_not_save_anything(self):
        self.verify.side_effect = SetupError('Confluence HTTP 403')
        self.assertFalse(self.run_wizard([TARGET.site, '', 'OBS', '', '', '', '', '']))
        self.persist.assert_not_called()
        self.report.assert_any_call('Setup aborted: Confluence HTTP 403')

    def test_no_confirmation_keeps_previous_configuration(self):
        self.assertFalse(self.run_wizard([TARGET.site, '', 'OBS', '', '', '', '', '', 'NO']))
        self.persist.assert_not_called()

    def test_writer_requires_separate_secret_and_explicit_confirmation(self):
        args = [TARGET.site, '', 'OBS', 'twg', '', '', 'anthropic', 'writer', 'ENABLE AUTO-WRITE',
                '', '', '', '', '', ' 456 ']
        self.assertFalse(self.run_wizard(args))
        self.verify.assert_not_called()
        self.persist.assert_not_called()
        self.values.update(CENTRAL_BRAIN_PUBLISHER_EMAIL='publisher@example.invalid',
                           CENTRAL_BRAIN_PUBLISHER_TOKEN='synthetic-write')
        self.verify.return_value = VerifiedTarget(**(TARGET.__dict__ | {'publisher_account_id': 'fake-writer',
                                                                         'nodes': {'Operations': '456'}}))
        self.assertTrue(self.run_wizard(args + ['APPLY']))
        self.assertTrue(self.persist.call_args.args[0].features.auto_write)
        self.assertEqual(self.verify.call_args.kwargs['nodes'], {'Operations': '456'})
        self.report.assert_any_call('Space nodes: Operations (456)')
