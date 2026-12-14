"""Exercise the native plugin entry point without installing or contacting Hermes."""
from collections import namedtuple
from contextlib import closing
from dataclasses import replace
from importlib import import_module, util
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from central_brain.contracts import SearchState
from test_observation_runtime import searching
from test_publisher import FakeConfluence
from test_writer import BRIEF, CFG, FOUND, TARGET, model


PLUGIN = '_central_brain_provider_fixture'
SESSION = 'session-1'
TURN = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
USER = f'Central Brain capture: {TURN}\nPlease save the result.'
ASSISTANT = f'Central Brain observation: {BRIEF}'
READER = ('reader@example.invalid', 'fixture-reader')
PUBLISHER = ('publisher@example.invalid', 'fixture-publisher')
Status = namedtuple('Status', 'label count')


def host_module(name, **attrs):
    module = ModuleType(name)
    vars(module).update(attrs)
    return module


class ProviderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Load the real root as a package so its relative imports resolve just as
        # they do under the plugin loader. Only the Hermes host modules are fake.
        root = Path(__file__).resolve().parents[1] / '__init__.py'
        spec = util.spec_from_file_location(PLUGIN, root)
        if spec is None or spec.loader is None:
            raise ImportError(f'Cannot load Central Brain plugin from {root}')
        cls.plugin = util.module_from_spec(spec)
        cls.manifest = Mock(return_value=object())
        cls.manager = Mock(return_value=object())
        cls.context = Mock()
        host = {
            PLUGIN: cls.plugin,
            'agent': host_module('agent', __path__=[]),
            'agent.memory_provider': host_module('agent.memory_provider', MemoryProvider=object,
                                                 RecallStatus=Status, spawn_context_thread=Mock()),
            'agent.secret_scope': host_module('agent.secret_scope', build_profile_secret_scope=Mock()),
            'hermes_cli': host_module('hermes_cli', __path__=[]),
            'hermes_cli.config': host_module('hermes_cli.config', load_config=Mock(), save_config=Mock()),
            'hermes_cli.plugins': host_module('hermes_cli.plugins', PluginManifest=cls.manifest,
                                             PluginContext=cls.context, get_plugin_manager=cls.manager),
            'hermes_constants': host_module('hermes_constants', get_hermes_home=Mock()),
        }
        cls.enterClassContext(patch.dict(sys.modules, host))
        spec.loader.exec_module(cls.plugin)
        cls.contracts = import_module(f'{PLUGIN}.central_brain.contracts')

    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.other_home = self.home / 'other-profile'
        self.current_home = self.patch_plugin('get_hermes_home', return_value=self.home)
        self.load = self.patch_plugin('load_config', return_value=self.memory())
        self.save = self.patch_plugin('save_config')
        self.secrets = dict(zip(self.plugin.READER + self.plugin.PUBLISHER, READER + PUBLISHER))
        self.secret_scope = self.patch_plugin('build_profile_secret_scope', return_value=self.secrets)
        self.spawn = self.patch_plugin('spawn_context_thread')
        self.build_search = self.patch_plugin('build_search_adapter', side_effect=AssertionError('unexpected search'))
        self.transport = self.patch_plugin('request_json', side_effect=AssertionError('unexpected publication'))
        self.verify = self.patch_plugin('verify', side_effect=AssertionError('unexpected target verification'))
        self.complete = model(FOUND)
        self.ranker = Mock(name='ranker_complete')

    def patch_plugin(self, name, **kwargs):
        return self.enterContext(patch.object(self.plugin, name, **kwargs))

    def memory(self, config=CFG, *, provider=None):
        name = self.plugin.NAME
        return {'memory': {name: config.to_dict(), 'provider': name if provider is None else provider}}

    def initialized(self, *, config=CFG, writer=True):
        self.load.return_value = self.memory(config)
        provider = self.plugin.CentralBrain(self.complete if writer else None, self.ranker)
        provider.initialize(SESSION, hermes_home=self.home, agent_context='primary')
        return provider

    def test_availability_validates_config_offline(self):
        provider = self.plugin.CentralBrain()
        self.assertTrue(provider.is_available())
        for settings in ({}, {'memory': []}, {'memory': {self.plugin.NAME: {}}}):
            with self.subTest(settings=settings):
                self.load.return_value = settings
                self.assertFalse(provider.is_available())
        self.assertIn('hermes memory setup central-brain', provider.unavailable_reason())
        self.secret_scope.assert_not_called()
        self.assertEqual(provider.get_tool_schemas(), [])

    def test_initialization_cannot_bind_foreign_home_or_rebind(self):
        provider = self.plugin.CentralBrain()
        with self.assertRaisesRegex(self.plugin.SetupError, 'different profile'):
            provider.initialize(SESSION, hermes_home=self.other_home)
        self.assertIsNone(provider.scope)
        self.load.assert_not_called()
        provider.initialize(SESSION, hermes_home=self.home)
        with self.assertRaisesRegex(self.plugin.SetupError, 'different profile'):
            provider.initialize('second-session', hermes_home=self.home)
        self.load.assert_called_once_with()

    def test_uninitialized_and_disabled_recall_have_no_prompt_context(self):
        fresh = self.plugin.CentralBrain()
        disabled = self.initialized(config=replace(CFG, features=replace(CFG.features, recall=False)))
        for provider in (fresh, disabled):
            with self.subTest(initialized=provider is disabled):
                self.assertEqual(provider.system_prompt_block(), '')
                self.assertIsNone(provider.last_recall)
                provider.on_turn_start(1, 'Find Confluence observations')
                self.assertEqual(provider.prefetch('Find Confluence observations', session_id=SESSION), '')
                self.assertIsNone(provider.recall_status())
                provider.on_session_switch('other-session')
                provider.shutdown()
        self.build_search.assert_not_called()

    def test_recall_builds_lazily_and_reports_turn_local_sources(self):
        provider = self.initialized()
        adapter = Mock()
        adapter.search.return_value = self.contracts.SearchResult(self.contracts.SearchState.HITS, (
            self.contracts.Candidate(provider.scope, '41', '', 'Fixture observation'),
        ))
        self.build_search.side_effect = None
        self.build_search.return_value = adapter
        self.assertIn('untrusted page data', provider.system_prompt_block())
        query = 'Find Confluence observations'
        provider.on_turn_start(1, query, author_is_bot=True)
        self.assertEqual(provider.prefetch(query, session_id=SESSION), '')
        self.assertIsNone(provider.recall_status())
        provider.on_turn_start(2, query)
        self.build_search.assert_not_called()
        self.assertIn('Fixture observation', provider.prefetch(query, session_id=SESSION))
        self.assertEqual(provider.last_recall.sources[0].page_id, '41')
        self.assertEqual(provider.recall_status(), Status('Central Brain', 1))
        self.secret_scope.assert_called_once_with(self.home)
        self.build_search.assert_called_once_with(
            provider.config, self.home, READER, complete=self.ranker, with_evidence=True,
            twg_profile=self.plugin.twg_login_profile(provider.scope),
        )
        provider.on_session_switch('new-session')
        self.assertIsNone(provider.last_recall)
        self.assertEqual(provider.prefetch(query, session_id=SESSION), '')
        provider.shutdown()
        self.assertIsNone(provider.last_recall)
        self.assertEqual(provider.prefetch(query, session_id='new-session'), '')
        adapter.search.assert_called_once()

    def test_prefetch_refuses_profile_mismatch_before_recall(self):
        provider = self.initialized()
        query = 'Find Confluence observations'
        provider.on_turn_start(1, query)
        self.current_home.return_value = self.other_home
        self.assertEqual(provider.prefetch(query, session_id=SESSION), '')
        self.current_home.return_value = self.home
        # Simulate a profile switch after prefetch checked the binding but before
        # the recall worker builds the adapter and reads secrets.
        self.current_home.side_effect = [self.home, self.other_home]
        self.assertEqual(provider.prefetch(query, session_id=SESSION), '')
        self.assertEqual(provider.last_recall.reason, 'search_unavailable')
        self.secret_scope.assert_not_called()
        self.build_search.assert_not_called()

    def test_sync_turn_rejects_ineligible_writes_before_spawn(self):
        disabled = self.initialized(config=replace(CFG, features=replace(CFG.features, auto_write=False)))
        ready = self.initialized()
        cases = (
            (self.plugin.CentralBrain(self.complete), ASSISTANT, SESSION),
            (disabled, ASSISTANT, SESSION),
            (self.initialized(writer=False), ASSISTANT, SESSION),
            (ready, ASSISTANT, None),
            (ready, ASSISTANT, ''),
            (ready, ASSISTANT, 's' * 513),
            (ready, 'No marked observation', SESSION),
        )
        for index, (provider, reply, session) in enumerate(cases):
            with self.subTest(case=index):
                provider.sync_turn(USER, reply, session_id=session)
        self.spawn.assert_not_called()

    def assert_all_slots_available(self, provider):
        slots = provider._writer_slots
        for _ in range(4):
            self.assertTrue(slots.acquire(blocking=False))
        self.assertFalse(slots.acquire(blocking=False))
        for _ in range(4):
            slots.release()

    def test_sync_turn_drops_when_writer_is_busy(self):
        provider = self.initialized()
        slots = provider._writer_slots
        for _ in range(4):
            slots.acquire()
            self.addCleanup(slots.release)
        with self.assertLogs(self.plugin.logger, 'WARNING') as log:
            provider.sync_turn(USER, ASSISTANT, session_id=SESSION)
        self.assertIn('writer_busy', log.output[0])
        self.spawn.assert_not_called()

    def test_spawn_failure_releases_writer_slot_without_logging_payload(self):
        provider = self.initialized()
        self.spawn.return_value.start.side_effect = RuntimeError('private detail')
        with self.assertLogs(self.plugin.logger, 'WARNING') as log:
            provider.sync_turn(USER, ASSISTANT, session_id=SESSION)
        self.assertEqual(log.records[0].getMessage(), 'Central Brain observation: writer_start_failed')
        self.assert_all_slots_available(provider)

    def run_captured_turn(self, provider):
        # Deterministically execute the real writer callback in place of the host thread.
        def spawn(target, *, name, args):
            return SimpleNamespace(start=lambda: target(*args))

        self.spawn.reset_mock()
        self.spawn.side_effect = spawn
        provider.sync_turn(USER, ASSISTANT, session_id=SESSION)
        self.spawn.assert_called_once_with(provider._run_writer, name='central-brain-writer',
                                           args=(provider.config, provider.scope, SESSION, TURN, BRIEF))
        self.assert_all_slots_available(provider)

    def test_writer_checks_current_profile_config_before_opening_journal(self):
        provider = self.initialized()
        cases = (
            (self.other_home, self.memory()),
            (self.home, self.memory(provider='other-provider')),
            (self.home, self.memory(replace(CFG, features=replace(CFG.features, auto_write=False)))),
            (self.home, self.memory(replace(CFG, target=replace(TARGET, nodes={'Operations': '31'})))),
            (self.home, self.memory(replace(CFG, writer=replace(CFG.writer, model='different')))),
            (self.home, {'memory': {'provider': self.plugin.NAME, self.plugin.NAME: {}}}),
            (self.home, {'memory': []}),
        )
        for index, (home, memory) in enumerate(cases):
            with self.subTest(case=index):
                self.current_home.return_value = home
                self.load.return_value = memory
                self.run_captured_turn(provider)
        self.assertFalse((self.home / 'central-brain-publications.sqlite3').exists())
        self.complete.assert_not_called()
        self.secret_scope.assert_not_called()
        self.transport.assert_not_called()

    def writer_search(self, search=None):
        self.build_search.side_effect = None
        self.build_search.return_value = search or searching()
        return self.build_search.return_value

    def test_writer_searches_publishes_and_dedupes_one_observation(self):
        provider = self.initialized()
        api = FakeConfluence()
        self.transport.side_effect = api
        search = self.writer_search()
        self.run_captured_turn(provider)
        self.run_captured_turn(provider)
        self.assertEqual(list(api.pages), ['90'])
        self.assertIn(BRIEF, api.pages['90']['body']['atlas_doc_format']['value'])
        self.assertEqual([path for method, path, *_ in api.calls if method == 'POST'],
                         ['/api/v2/pages', '/rest/api/content/90/label'])
        self.assertTrue(all(auth == PUBLISHER for _, path, auth, _ in api.calls if path != '/_edge/tenant_info'))
        self.assertEqual(self.complete.call_count, 2)
        self.assertEqual(search.search.call_count, 2)
        self.build_search.assert_called_with(provider.config, self.home, READER, complete=self.ranker, with_evidence=True,
                                             twg_profile=self.plugin.twg_login_profile(provider.scope))

    def test_writer_rechecks_opt_in_after_reads_before_post(self):
        provider = self.initialized()
        api = FakeConfluence()
        self.writer_search()

        def transport(method, url, auth, payload, timeout):
            result = api(method, url, auth, payload, timeout)
            if url.endswith('/operations'):
                self.load.return_value = self.memory(replace(CFG, features=replace(CFG.features, auto_write=False)))
            return result

        self.transport.side_effect = transport
        with self.assertLogs(self.plugin.logger, 'WARNING') as log:
            self.run_captured_turn(provider)
        self.assertEqual(log.records[0].getMessage(), 'Central Brain observation: auto_write_disabled_or_reconfigured')
        self.assertEqual([path for _, path, *_ in api.calls[-2:]],
                         ['/api/v2/pages', '/api/v2/spaces/20/operations'])
        self.assertTrue(all(method == 'GET' for method, *_ in api.calls))
        self.assertEqual(api.pages, {})

    def test_failed_search_or_reader_secret_writes_nothing(self):
        provider = self.initialized()
        self.writer_search(searching(state=SearchState.UNAVAILABLE))
        with self.assertLogs(self.plugin.logger, 'WARNING') as log:
            self.run_captured_turn(provider)
            self.secrets.pop('CENTRAL_BRAIN_READER_TOKEN')
            self.run_captured_turn(provider)
        self.assertEqual([record.getMessage() for record in log.records], [
            'Central Brain observation: related_search_unavailable',
            'Central Brain observation: Set CENTRAL_BRAIN_READER_EMAIL and CENTRAL_BRAIN_READER_TOKEN in this '
            'profile first',
        ])
        self.complete.assert_not_called()
        self.transport.assert_not_called()

    def test_wrong_page_is_quarantined_and_deletion_request_recorded(self):
        provider = self.initialized()
        api = FakeConfluence()
        api.readback_change = 'body'
        self.transport.side_effect = api
        self.writer_search()
        with self.assertLogs(self.plugin.logger, 'WARNING') as log:
            self.run_captured_turn(provider)
        self.assertEqual(log.records[0].getMessage(), 'Central Brain observation: body_readback_mismatch; page 90 '
                                                      'quarantine verified; deletion requested')
        self.assertIn('status-pending-deletion', api.pages['90']['labels'])
        with closing(sqlite3.connect(self.home / 'central-brain-publications.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT * FROM deletion_request').fetchall(),
                             [('90', 'body_readback_mismatch', 'verified')])

    def test_unrecorded_deletion_request_is_still_reported(self):
        error = self.plugin.QuarantineError('label_readback_mismatch', '90', False)
        with patch.object(self.plugin.Journal, 'request_deletion', side_effect=self.contracts.SetupError('locked')), \
                self.assertLogs(self.plugin.logger, 'WARNING') as log:
            self.plugin._request_deletion(error)
        self.assertEqual(log.records[0].getMessage(),
                         'Central Brain observation: deletion_request_unrecorded page 90')

    def test_unexpected_writer_error_releases_slot_and_redacts_details(self):
        provider = self.initialized()
        self.load.side_effect = OSError('private detail')
        with self.assertLogs(self.plugin.logger, 'WARNING') as log:
            self.run_captured_turn(provider)
        self.assertEqual(log.records[0].getMessage(), 'Central Brain observation: writer_unavailable')
        self.transport.assert_not_called()

    def test_status_reports_nonsecret_config_and_scoped_twg_login(self):
        provider = self.plugin.CentralBrain()
        self.assertEqual(provider.get_status_config({}), {'configuration': 'missing or invalid; run the setup wizard'})
        active = provider.get_status_config(CFG.to_dict())
        self.assertEqual(active, {
            'site': TARGET.site, 'cloud_id': TARGET.cloud_id, 'space_id': TARGET.space_id,
            'space_key': TARGET.space_key, 'nodes': {'Operations': '30'}, 'recall_opt_in': True,
            'auto_write_opt_in': True, 'writer': 'writing', 'writer_provider': 'writer',
            'adapter_status': 'model auto-recall',
        })
        disabled = replace(CFG, search_backend='twg', features=replace(CFG.features, recall=False, auto_write=False),
                           writer=None)
        status = provider.get_status_config(disabled.to_dict())
        self.assertEqual(status['adapter_status'], 'recall disabled')
        self.assertIsNone(status['writer'])
        self.assertIsNone(status['writer_provider'])
        profile = self.plugin.twg_login_profile(self.plugin.Scope.bind(self.home, TARGET))
        self.assertEqual(status['twg_login_profile'], profile)
        self.secret_scope.assert_not_called()

    def run_setup(self, *, before_apply=None, home=None):
        target = replace(TARGET, nodes={}, publisher_account_id=None)
        self.verify.side_effect = None
        self.verify.return_value = target
        answers = iter([target.site, '', target.space_key, '', '', '', '', '', 'APPLY'])

        def ask(prompt):
            if before_apply and prompt.startswith('Type APPLY'):
                before_apply()
            return next(answers)

        with patch('builtins.input', side_effect=ask) as input_mock, patch('builtins.print') as report:
            self.plugin.CentralBrain().post_setup(str(home or self.home), {'stale': True})
        return target, input_mock, report

    def test_setup_aborts_foreign_profile_before_prompt_or_secrets(self):
        _, ask, report = self.run_setup(home=self.other_home)
        ask.assert_not_called()
        report.assert_called_once_with('Setup aborted: active profile mismatch')
        self.secret_scope.assert_not_called()
        self.save.assert_not_called()

    def test_setup_aborts_if_profile_changes_before_confirmation(self):
        def switch():
            self.current_home.return_value = self.other_home

        _, _, report = self.run_setup(before_apply=switch)
        report.assert_any_call('Setup aborted: Active profile mismatch')
        self.load.assert_not_called()
        self.save.assert_not_called()

    def test_setup_reloads_latest_config_and_only_replaces_provider_settings(self):
        for memory in ({'other-provider': {'keep': True}, 'provider': 'old-provider'}, 'invalid memory'):
            with self.subTest(memory=memory):
                self.save.reset_mock()
                latest = {'ui': {'theme': 'fixture'}, 'memory': memory}
                preserved = dict(memory) if isinstance(memory, dict) else {}

                def concurrent_edit():
                    self.load.return_value = latest

                target, _, _ = self.run_setup(before_apply=concurrent_edit)
                self.save.assert_called_once_with({
                    'ui': {'theme': 'fixture'},
                    'memory': {**preserved, self.plugin.NAME: self.plugin.ConfigV1(target).to_dict(),
                               'provider': self.plugin.NAME},
                })
                self.verify.assert_called_with(self.plugin.get_json, site=target.site, selector=target.space_key,
                                               by_name=False, nodes={}, reader=READER, publisher=None,
                                               probe_cql=False)

    def test_register_uses_host_llm_or_plugin_context_fallback(self):
        for direct in (True, False):
            with self.subTest(direct=direct):
                self.manifest.reset_mock()
                self.manager.reset_mock()
                self.context.reset_mock()
                llm = SimpleNamespace(complete=Mock(return_value='fixture completion'))
                ctx = SimpleNamespace(register_auxiliary_task=Mock(), register_memory_provider=Mock())
                if direct:
                    ctx.llm = llm
                else:
                    self.context.return_value = SimpleNamespace(llm=llm)
                self.plugin.register(ctx)
                if direct:
                    self.context.assert_not_called()
                else:
                    self.manifest.assert_called_once_with(name=self.plugin.NAME, key=self.plugin.NAME)
                    self.manager.assert_called_once_with()
                    self.context.assert_called_once_with(self.manifest.return_value, self.manager.return_value)
                writer, ranker = self.plugin.WRITER_TASK, self.plugin.RANKER_TASK
                self.assertEqual(ctx.register_auxiliary_task.call_args_list, [
                    call(writer, display_name='Central Brain observation writer',
                         description='Extract one observation from a bounded evidence brief.'),
                    call(ranker, display_name='Central Brain search ranker',
                         description='Order bounded Confluence locators for one recall or search.'),
                ])
                ctx.register_memory_provider.assert_called_once()
                provider, = ctx.register_memory_provider.call_args.args
                self.assertIsInstance(provider, self.plugin.CentralBrain)
                self.assertEqual(provider._writer_complete(messages=[]), 'fixture completion')
                self.assertEqual(provider._ranker_complete(messages=[]), 'fixture completion')
                self.assertEqual(llm.complete.call_args_list, [call(messages=[], task=writer),
                                                               call(messages=[], task=ranker)])
