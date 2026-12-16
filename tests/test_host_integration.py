"""Exercise plugin host seams with disposable config and offline connector responses."""
from contextlib import closing, nullcontext, redirect_stdout
from contextvars import ContextVar
from dataclasses import replace
from importlib.util import module_from_spec, spec_from_file_location
import json
from io import StringIO
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from time import monotonic
from unittest.mock import Mock, patch
from uuid import NAMESPACE_URL, uuid4, uuid5

from test_connector import reply, user
from test_writer import BRIEF, CFG as WRITER_CFG, FOUND, model
from central_brain.transport import Binding, ServiceBinding
from service_fixture import service_fixture

ROOT = Path(__file__).resolve().parents[1]
SPACE = {'id': '20', 'key': 'TEST', 'name': 'Knowledge', 'status': 'current', 'homepageId': '1'}
DRAFT = {'space_id': '20', 'space_key': 'TEST', 'recall': False, 'auto_write': False}
LEGACY = {'transport': 'connector'}
LEGACY_CFG = replace(WRITER_CFG, schema_version=2)
SERVICE = ServiceBinding('codex', WRITER_CFG.target.binding.account_id, WRITER_CFG.target.site, 'fixture-cloud')
CFG = replace(WRITER_CFG, target=replace(WRITER_CFG.target, binding=SERVICE))
OWNER = ('owner', None, None, None, None)
FOREGROUND_MEMORY = {'session_id': 'session', 'write_origin': 'assistant_tool', 'execution_context': 'foreground'}
ACCOUNTS = [{'status': 'active', 'active': True, 'alias': 'fixture'},
            {'status': 'active', 'active': False, 'alias': 'second-fixture'}]


def module(name, **members):
    result = ModuleType(name)
    vars(result).update(members)
    return result


def load(name, path):
    spec = spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    result = module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result


class Router:
    """Unit fixture for route registration; hermes_smoke.py tests the native ASGI mount."""
    def __init__(self, *, prefix):
        self.prefix = prefix
        self.routes = {}

    def route(self, path):
        def register(handler):
            self.routes[self.prefix + path] = handler
            return handler
        return register

    get = post = route


class HostTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        self.path = self.home / 'config.yaml'
        self.load_config = Mock(side_effect=self.read_config)
        self.save_config = Mock(side_effect=lambda settings: self.path.write_text(json.dumps(settings), encoding='utf-8'))
        self.home_call = Mock(return_value=self.home)
        self.spawn = Mock()
        self.require_token = Mock()
        self.status = Mock(return_value=json.dumps({'connectors': [self.row()]}))
        self.dispatch = Mock(side_effect=self.connector)
        self.context = Mock()
        self.enterContext(patch.dict(sys.modules, {
            'agent': module('agent', __path__=[]),
            'agent.memory_provider': module('agent.memory_provider', MemoryProvider=object, RecallStatus=lambda *a: a,
                                            spawn_context_thread=self.spawn),
            'fastapi': module('fastapi', APIRouter=Router, Depends=lambda fn: fn, Request=object, Response=object),
            'hermes_constants': module('hermes_constants', get_hermes_home=self.home_call),
            'hermes_cli': module('hermes_cli', __path__=[]),
            'hermes_cli.config': module('hermes_cli.config', _CONFIG_LOCK=nullcontext(), _path_write_lock=lambda *_: nullcontext(),
                                        load_config=self.load_config, save_config=self.save_config, get_config_path=lambda: self.path),
            'hermes_cli.web_server': module('hermes_cli.web_server', _require_token=self.require_token),
            'hermes_cli.plugins': module('hermes_cli.plugins', PluginManifest=Mock(), PluginContext=self.context,
                                         get_plugin_manager=Mock()),
            'tools': module('tools', __path__=[]),
            'tools.connectors': module('tools.connectors', connectors_available=Mock(), dispatch_connector_call=self.dispatch),
            'tools.connectors.tool': module('tools.connectors.tool', manage_connections=self.status),
        }))

    def read_config(self):
        return json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {}

    def seed(self, **memory):
        from central_brain.profile_setup import VERIFIED, stored_config, write_confirmation
        values = {'provider': 'central-brain', 'central-brain': CFG.to_dict(),
                  'service_accounts': {'codex': {'credentials_file': 'fixture', 'account_id': SERVICE.account_id}},
                  'central_brain_setup_generation': 'a' * 32, **memory}
        values[VERIFIED] = write_confirmation(values, stored_config(values['central-brain']))
        self.save_config({'memory': values, 'preserve': True})
        self.save_config.reset_mock()

    @staticmethod
    def row(**changes):
        return {'connector': 'confluence', 'connected': True, 'enabled': True,
                'accounts': ACCOUNTS[:1], **changes}

    @staticmethod
    def connector(name, params, _request_id):
        op = name.split('__')[-1]
        payload = {
            'GET_CURRENT_USER': {'type': 'known', 'accountId': 'publisher'},
            'GET_SPACE_BY_ID': SPACE,
            'GET_SPACES': {'results': [SPACE]},
            'CQL_SEARCH': {'results': [], 'size': 0, 'start': 0, 'totalSize': 0},
            'GET_PAGE_BY_ID': {'id': '30', 'spaceId': '20', 'status': 'current', 'title': 'Operations'},
        }[op]
        return reply(payload | {'_links': {'base': 'https://fixture.atlassian.net'}}, alias=params.get('connector_alias'))

    def plugin(self):
        plugin = load('_test_brain_plugin', ROOT / '__init__.py')
        self.service_wire(sys.modules[plugin.__package__ + '.central_brain.profile_setup'])
        return plugin

    def dashboard(self):
        api = load('_test_brain_dashboard', ROOT / 'dashboard/plugin_api.py')
        self.service_wire(api.profile)
        return api

    def test_overview_is_read_only_and_counts_labeled_pages_and_the_whole_space(self):
        self.seed(**{'central-brain': LEGACY_CFG.to_dict()})
        api = self.dashboard()

        def read(name, params, request_id):
            if name.endswith('__GET_CURRENT_USER'):
                data = json.loads(user(LEGACY_CFG.target.binding.account_id, LEGACY_CFG.target.site))['response']['data']
                return reply(data | {'displayName': 'Fixture Reader'}, alias=params.get('connector_alias'))
            if name.endswith('__CQL_SEARCH'):
                self.assertEqual(params['limit'], 1)
                totals = {'type = page AND space = "TEST" AND label = "cb-managed"': 15,
                          'type = page AND space = "TEST" AND label = "type-observation"': 0,
                          'type = page AND space = "TEST"': 9001}
                total = totals[params['cql']]
                rows = [{'content': {'id': '42', 'space': SPACE, 'type': 'page', 'status': 'current'}}] if total else []
                links = {'base': LEGACY_CFG.target.site}
                if total:
                    links['next'] = '/rest/api/search?cursor=fixture'
                return reply({'totalSize': total, 'results': rows, 'size': len(rows),
                              'start': 0, '_links': links}, alias=params.get('connector_alias'))
            return self.connector(name, params, request_id)

        self.dispatch.side_effect = read
        result = api.router.routes['/setup/overview'](OWNER)
        self.assertEqual(result['connection'], 'connected')
        self.assertEqual(result['account'], {'name': 'Fixture Reader', 'type': 'Legacy connector'})
        self.assertTrue(result['features']['auto_write'])
        self.assertEqual(result['auto_write_block_reason'], 'service_account_required')
        self.assertEqual(result['space'], {'name': SPACE['name'], 'key': SPACE['key'],
                                           'url': LEGACY_CFG.target.site + '/wiki/spaces/TEST'})
        self.assertEqual((result['managed_pages'], result['observations']), ({'total': 15}, {'total': 0}))
        self.assertEqual(result['space_pages'], {'total': 9001})
        self.assertNotIn('account_id', json.dumps(result))
        self.save_config.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [self.path])

    def test_overview_shows_auto_write_off_without_a_block_warning(self):
        read_only = replace(LEGACY_CFG, features=replace(LEGACY_CFG.features, recall=True, auto_write=False),
                            target=replace(LEGACY_CFG.target, nodes={}), writer=None)
        self.seed(**{'central-brain': read_only.to_dict()})
        result = self.dashboard().overview(OWNER)
        self.assertEqual(result['connection'], 'connected')
        self.assertFalse(result['features']['auto_write'])
        self.assertIsNone(result['auto_write_block_reason'])

    def test_overview_shows_partial_counts_for_service_accounts(self):
        self.seed()
        api = self.dashboard()
        for bad_total in (None, True, -1):
            def read(name, params, request_id):
                if name.endswith('__CQL_SEARCH') and 'label = "cb-managed"' not in params['cql']:
                    return reply({'totalSize': bad_total, 'results': [], 'size': 0, '_links': {'base': CFG.target.site}})
                return self.connector(name, params, request_id)

            self.dispatch.side_effect = read
            with self.subTest(total=bad_total):
                result = api.overview(OWNER)
                self.assertEqual(result['connection'], 'connected')
                self.assertEqual(result['account'], {'name': '', 'type': 'Service account'})
                self.assertEqual(result['features'], {'recall': CFG.features.recall, 'auto_write': True})
                self.assertIsNone(result['auto_write_block_reason'])
                self.assertEqual(result['writer'], CFG.to_dict()['writer'])
                self.assertEqual(result['managed_pages'], {'total': 0})
                self.assertEqual(result['observations'], {'reason': 'Incomplete or inconsistent CQL results'})
                self.assertEqual(result['space_pages'], {'reason': 'Incomplete or inconsistent CQL results'})
        self.save_config.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [self.path])

    def test_overview_does_not_probe_unconfigured_or_unchecked_settings(self):
        api = self.dashboard()
        self.assertEqual(api.overview(OWNER), {'configured': False})
        self.seed()
        settings = self.read_config()
        del settings['memory']['central_brain_verified_settings']
        self.save_config(settings)
        result = api.overview(OWNER)
        self.assertTrue(result['configured'])
        self.assertEqual(result['reason'], 'service_account_check_required')
        self.assertTrue(result['features']['auto_write'])
        self.assertEqual(result['auto_write_block_reason'], 'service_account_check_required')
        self.assertEqual(result['space_pages'], {'reason': 'connection_not_verified'})
        self.dispatch.assert_not_called()

    def test_overview_refuses_mismatched_identity_and_space(self):
        api = self.dashboard()
        self.seed(**{'central-brain': LEGACY_CFG.to_dict()})
        binding = LEGACY_CFG.target.binding
        assert isinstance(binding, Binding)
        alias = binding.alias
        for account, reason in [('different-fixture-account', 'connection_binding_mismatch'),
                                (LEGACY_CFG.target.binding.account_id, 'Confluence space binding mismatch')]:
            def read(name, params, _request_id):
                if name.endswith('__GET_CURRENT_USER'):
                    return reply({'type': 'known', 'accountId': account, 'displayName': 'Fixture',
                                  '_links': {'base': LEGACY_CFG.target.site}}, alias=alias)
                self.assertTrue(name.endswith('__GET_SPACE_BY_ID'), name)
                return reply(SPACE | {'key': 'OTHER', '_links': {'base': LEGACY_CFG.target.site}}, alias=alias)

            self.dispatch.side_effect = read
            with self.subTest(reason=reason):
                result = api.overview(OWNER)
                self.assertEqual(result['reason'], reason)
                self.assertEqual(result['space_pages'], {'reason': 'connection_not_verified'})

    def test_overview_handles_unavailable_client_and_failed_probes(self):
        self.seed()
        api = self.dashboard()
        for error, reason in [(api.transport.ConnectorError('credentials_invalid'), 'credentials_invalid'),
                              (OSError('private path'), 'connection_profile_io_error')]:
            with self.subTest(reason=reason), patch.object(api.profile, 'profile_client', side_effect=error):
                self.assertEqual(api.overview(OWNER)['reason'], reason)
        for error, reason in [(TimeoutError(), 'confluence_timeout'),
                              (api.transport.ConnectorError('read_unavailable'), 'read_unavailable'),
                              (OSError('private path'), 'connection_profile_io_error'),
                              (ValueError('private remote text'), 'confluence_response_invalid')]:
            with self.subTest(reason=reason), patch.object(api._overview_calls, 'call', side_effect=error):
                self.assertEqual(api.overview(OWNER)['reason'], reason)
        self.dispatch.assert_not_called()

    def test_overview_reports_profile_and_probe_exceptions_without_private_details(self):
        self.seed()
        api = self.dashboard()
        for method, error, reason in [
            ('configured', OSError('private path'), 'connection_profile_io_error'),
            ('profile_client', TypeError('private detail'), 'confluence_response_invalid'),
            ('profile_client', KeyError('private key'), 'confluence_response_invalid'),
        ]:
            with self.subTest(method=method, error=type(error)), patch.object(api.profile, method, side_effect=error):
                result = api.overview(OWNER)
                self.assertEqual((result['connection'], result['reason']), ('error', reason))
                self.assertNotIn('private', str(result))
        with patch.object(api.ServiceConfluence, 'account_info', return_value=None):
            result = api.overview(OWNER)
        self.assertEqual(result['reason'], 'confluence_response_invalid')
        self.assertTrue(result['configured'])

    def test_overview_reads_the_current_generation_hold_even_when_disconnected(self):
        self.seed()
        api = self.dashboard()
        with patch.object(api.profile, 'profile_client', side_effect=api.transport.ConnectorError('read_unavailable')):
            self.assertFalse(api.overview(OWNER)['writing_paused'])
            api.runtime.Journal(self.home).suspend('a' * 32)
            result = api.overview(OWNER)
        self.assertTrue(result['writing_paused'])
        self.assertEqual(result['connection'], 'error')
        self.assertTrue(result['features']['auto_write'])

    def test_overview_passes_one_eight_second_deadline_to_all_service_reads(self):
        self.seed()
        api = self.dashboard()
        clock = [100.0]
        deadlines = []

        def run(deadline, operation):
            deadlines.append(deadline)
            clock[0] += 1
            return operation()

        with patch.object(api, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(api._overview_calls, 'call', side_effect=run), \
             patch.object(api.ServiceConfluence, 'budget', autospec=True, return_value=nullcontext()) as budget:
            self.assertEqual(api.overview(OWNER)['connection'], 'connected')
        self.assertTrue(deadlines)
        self.assertEqual(set(deadlines), {108.0})
        self.assertEqual([call.args[1] for call in budget.call_args_list], [108.0] * 5)

    def test_overview_skips_a_count_after_deadline_and_retries_it_on_refresh(self):
        self.seed()
        api = self.dashboard()
        clock = [100.0]
        conditions = []
        count = api.setup.Destination.search_page

        def search(destination, condition, **kwargs):
            conditions.append(condition)
            total = count(destination, condition, **kwargs)
            if len(conditions) == 1:
                clock[0] = 108.0
            return total

        with patch.object(api, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(api.search, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(api.ServiceConfluence, 'budget', return_value=nullcontext()), \
             patch.object(api.setup.Destination, 'search_page', search):
            result = api.overview(OWNER)
            self.assertEqual(result['connection'], 'connected')
            for field in ('managed_pages', 'observations', 'space_pages'):
                self.assertEqual(result[field], {'reason': 'confluence_timeout'})
            self.assertEqual(conditions, [' AND label = "cb-managed"'])
            result = api.overview(OWNER)
        self.assertEqual(result['observations'], {'total': 0})
        self.assertEqual(result['managed_pages'], {'total': 0})
        self.assertEqual(result['space_pages'], {'total': 0})
        self.assertEqual(conditions[1:], [' AND label = "cb-managed"', ' AND label = "type-observation"', ''])

    def test_overview_caches_successful_counts_by_generation_until_sixty_seconds(self):
        self.seed(**{'central-brain': LEGACY_CFG.to_dict()})
        api = self.dashboard()
        clock = [100.0]

        def read(name, params, request_id):
            if name.endswith('__GET_CURRENT_USER'):
                binding = LEGACY_CFG.target.binding
                return reply({'type': 'known', 'accountId': binding.account_id, '_links': {'base': binding.site}},
                             alias=params.get('connector_alias'))
            return self.connector(name, params, request_id)

        self.dispatch.side_effect = read

        def reads(owner=OWNER):
            self.dispatch.reset_mock()
            result = api.overview(owner)
            self.assertEqual(result['connection'], 'connected', result.get('reason'))
            self.assertEqual(result['observations'], {'total': 0})
            self.assertEqual(result['space_pages'], {'total': 0})
            return [call.args[0].split('__')[-1] for call in self.dispatch.call_args_list]

        with patch.object(api, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(api.search, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(api, '_overview_count_capacity', 6):
            self.assertEqual(reads().count('CQL_SEARCH'), 3)
            clock[0] += 59
            self.assertEqual(reads(), ['GET_CURRENT_USER', 'GET_SPACE_BY_ID'])
            self.assertEqual(reads(api.DraftOwner('interactive', 'fixture', user_id='other')).count('CQL_SEARCH'), 3)
            clock[0] += 1
            self.assertEqual(reads().count('CQL_SEARCH'), 3)
            self.seed(**{'central-brain': LEGACY_CFG.to_dict(), 'central_brain_setup_generation': 'b' * 32})
            self.assertEqual(reads().count('CQL_SEARCH'), 3)

    def service_wire(self, profile, *, alias='fixture', account=SERVICE.account_id):
        contract = sys.modules[profile.__package__ + '.service_transport']
        self.enterContext(patch.object(profile, 'https_request', service_fixture(self.dispatch, contract.PUBLISH_SCOPES,
                                                                                 contract.WireError, alias=alias, account=account)))
        self.enterContext(patch.object(profile.CredentialFile, 'stat', return_value=0))
        self.enterContext(patch.object(profile.CredentialFile, 'read', return_value=SimpleNamespace(client='fixture', secret='fixture')))

    def test_profile_status_distinguishes_missing_and_indeterminate_connection(self):
        from central_brain.profile_setup import active_client
        from central_brain.transport import ConnectionNeedsAttention

        missing_accounts = self.row()
        del missing_accounts['accounts']
        for rows, code in (([], 'connection_missing'), ([self.row(connected=False)], 'connection_missing'),
                           ([missing_accounts], 'connection_accounts_unavailable'),
                           ([self.row(accounts={})], 'connection_status_invalid'),
                           ([self.row(enabled=False)], 'connection_disabled'),
                           ([self.row(enabled=None)], 'connection_status_invalid'),
                           ([self.row(connected=False, connectionStatus='pending')], 'account_pending'),
                           ([self.row(accounts=[{'status': 'pending', 'active': False}])], 'account_pending'),
                           ([self.row(accounts=[{'status': 'expired'}])], 'connection_missing')):
            with self.subTest(code=code), self.assertRaisesRegex(ConnectionNeedsAttention, code):
                self.status.return_value = json.dumps({'connectors': rows})
                active_client()
        self.status.return_value = json.dumps({'connectors': [self.row(accounts=[])]})
        self.assertIsNone(active_client().alias)

    def test_multiple_authorized_accounts_require_a_selection_without_saved_binding(self):
        api = self.dashboard()
        self.status.return_value = json.dumps({'connectors': [self.row(accounts=ACCOUNTS)]})
        with self.assertLogs(level='WARNING') as logs:
            result = api.select_account(LEGACY, OWNER)
        self.assertEqual(result['connection'], 'selection_required')
        self.assertEqual(result['reason'], 'ALIAS_REQUIRED')
        self.assertNotIn('draft', result)
        self.assertIn('ALIAS_REQUIRED', logs.output[0])
        self.assertNotIn('fixture', str(logs.output + [result]))
        self.dispatch.assert_not_called()

    def test_dashboard_status_uses_saved_alias_even_when_it_is_not_hermes_default(self):
        api = self.dashboard()
        self.seed(**{'central-brain': LEGACY_CFG.to_dict()})
        for default_flag in (False, True):
            with self.subTest(default_flag=default_flag):
                accounts = [ACCOUNTS[0] | {'active': default_flag}, ACCOUNTS[1] | {'active': True}]
                self.status.return_value = json.dumps({'connectors': [self.row(accounts=accounts)]})
                self.assertEqual(api.select_account(LEGACY, OWNER)['connection'], 'connected')
                self.assertEqual(self.dispatch.call_args.args[1], {'connector_alias': 'fixture'})

    def test_explicit_desktop_selection_does_not_save_or_route_an_unknown_alias(self):
        api = self.dashboard()
        self.status.return_value = json.dumps({'connectors': [self.row(accounts=ACCOUNTS)]})
        for payload in ({'alias': None}, {'alias': ' '}, {'alias': 'not-an-active-fixture'}):
            with self.subTest(payload=payload), self.assertLogs(level='WARNING') as logs:
                self.assertEqual(api.select_account(LEGACY | payload, OWNER)['reason'], 'connection_alias_not_active')
            self.assertNotIn('not-an-active-fixture', str(logs.output))
        self.dispatch.assert_not_called()
        result = api.select_account(LEGACY | {'alias': ' second-fixture '}, OWNER)
        self.assertEqual(result['connection'], 'connected')
        self.assertNotIn('alias', result)
        self.assertEqual(self.dispatch.call_args.args[1], {'connector_alias': 'second-fixture'})
        self.save_config.assert_not_called()

    def test_host_unavailable_and_exception_have_distinct_safe_reasons(self):
        from tools.connectors import connectors_available

        from central_brain.profile_setup import active_client
        from central_brain.transport import ConnectionNeedsAttention

        connectors_available.return_value = False
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^hosted_connectors_unavailable$'):
            active_client()
        self.status.assert_not_called()
        connectors_available.return_value = True
        self.status.side_effect = RuntimeError('synthetic private detail')
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^connection_status_lookup_failed$'):
            active_client()

    def test_pending_and_retired_accounts_do_not_count_as_active(self):
        from central_brain.profile_setup import active_client

        accounts = ACCOUNTS[:1] + [{'status': 'pending', 'active': True, 'alias': 'pending-fixture'},
                                   ACCOUNTS[1] | {'retired': True}]
        self.status.return_value = json.dumps({'connectors': [self.row(accounts=accounts)]})
        self.assertEqual(active_client().alias, 'fixture')

    def test_dashboard_and_terminal_hide_host_error_details(self):
        from central_brain.profile_setup import profile_client
        from central_brain.setup_service import Setup
        from central_brain.wizard_v2 import terminal_setup

        self.status.return_value = json.dumps({'error': 'synthetic private host detail'})
        api = self.dashboard()
        say = Mock()
        with self.assertLogs(level='WARNING') as logs:
            result = api.select_account(LEGACY, OWNER)
            terminal_setup(Setup(lambda: 'missing', Mock()), profile_client, str(self.home), ask=lambda _: 'connector', say=say)
        self.assertEqual(result['connection'], 'unavailable')
        self.assertEqual(result['reason'], 'connector_gateway_status_error')
        self.assertIn(result['reason'], say.call_args.args[0])
        self.assertIn('legacy read-only', say.call_args.args[0])
        self.assertIn('hermes connectors accounts confluence', say.call_args.args[0])
        self.assertEqual(len(logs.output), 2)
        self.assertNotIn('synthetic private host detail', str([result, say.call_args, logs.output]))

    def test_terminal_selects_an_alias_and_binds_it_only_on_apply(self):
        plugin = self.plugin()
        self.status.return_value = json.dumps({'connectors': [self.row(accounts=ACCOUNTS)]})
        answers = ['connector', 'second-fixture', '20', 'no', 'CHECK', 'APPLY']
        with (patch('builtins.input', side_effect=answers) as ask, redirect_stdout(StringIO()) as report,
              self.assertLogs(level='WARNING') as logs):
            plugin.CentralBrain().post_setup(str(self.home), {})
        self.assertIn('ALIAS_REQUIRED', report.getvalue())
        self.assertIn('ALIAS_REQUIRED', logs.output[0])
        self.assertIn('alias', ask.call_args_list[1].args[0])
        self.assertEqual(plugin.configured()[0].target.binding.alias, 'second-fixture')
        self.assertTrue(all(call.args[1]['connector_alias'] == 'second-fixture' for call in self.dispatch.call_args_list))

    def test_profile_persistence_checks_revision_and_reads_back(self):
        from central_brain.profile_setup import configured, persist, revision

        self.assertEqual(revision(), 'missing')
        self.path.write_text('{"memory":null,"preserve":true}', encoding='utf-8')
        self.assertEqual(persist('stale', CFG, 'one'), 'rejected')
        self.save_config.assert_not_called()
        self.assertEqual(persist(revision(), CFG, 'one'), 'saved')
        active, generation = configured()
        self.assertEqual(active, CFG)
        self.assertTrue(self.read_config()['preserve'])
        self.save_config.side_effect = None
        self.assertEqual(persist(revision(), CFG, 'two'), 'unknown')
        self.assertEqual(configured()[1], generation)

    def test_legacy_profiles_never_queue_mirror_or_observation_writes(self):
        self.seed(**{'central-brain': LEGACY_CFG.to_dict()})
        plugin = self.plugin()
        provider = plugin.CentralBrain(writer_complete=Mock())
        provider.initialize('session', hermes_home=self.home, agent_context='primary')
        provider.on_turn_start(1, 'Work brief: investigate parser migration')
        provider.on_memory_write('add', 'memory', BRIEF, {'session_id': 'session', 'write_origin': 'assistant_tool',
                                                         'execution_context': 'foreground'})
        provider.sync_turn('Work brief: investigate parser migration', 'Central Brain observation: ' + BRIEF,
                           session_id='session')
        self.spawn.assert_not_called()
        self.dispatch.assert_not_called()
        self.assertEqual(provider.get_status_config(LEGACY_CFG.to_dict())['connection'], 'service_account_required')
        self.assertEqual(self.dashboard().status(OWNER)['reason'], 'service_account_required')
        provider.on_turn_start(2, 'Work brief: investigate parser migration')
        self.assertEqual(provider.prefetch('Work brief: investigate parser migration', session_id='session'), '')
        self.assertEqual(provider.last_recall.state.value, 'verified_empty')

    def test_service_setup_refuses_changed_pins_and_unchecked_config(self):
        api = self.dashboard()
        self.seed()
        original = self.read_config()
        selection = {'transport': 'service_account', 'identity': 'codex', 'site': SERVICE.site}
        self.assertEqual(api.status(OWNER)['site_input'], SERVICE.site)
        self.assertEqual(api.select_account({'transport': 'mixed'}, OWNER)['reason'], 'invalid_connection_transport')
        self.assertEqual(api.select_account(selection | {'identity': 'unprovisioned'}, OWNER)['reason'],
                         'service_account_unprovisioned')
        for identity in ('codex', 'claude', 'localai'):
            original['memory']['service_accounts'] = {identity: {'credentials_file': 'fixture', 'account_id': SERVICE.account_id}}
            self.save_config(original)
            self.assertEqual(api.select_account(selection | {'identity': identity}, OWNER)['connection'], 'connected')
        original['memory']['service_accounts'] = {'codex': {'credentials_file': 'fixture', 'account_id': 'changed'}}
        self.save_config(original)
        self.assertEqual(api.select_account(selection, OWNER)['reason'], 'connection_binding_mismatch')
        with self.assertRaisesRegex(ValueError, '^service_account_check_required$'):
            api.profile.configured()
        with self.assertRaisesRegex(ValueError, '^credentials_invalid$'):
            api.profile.write_confirmation({'service_accounts': {1: object()}}, CFG)
        original['memory']['service_accounts'] = 'invalid'
        self.save_config(original)
        self.assertEqual(api.status(OWNER)['reason'], 'credentials_invalid')
        self.save_config({})
        self.assertEqual(api.status(OWNER)['identities'], [])
        initial = {'service_accounts': {'codex': {'credentials_file': 'fixture', 'account_id': SERVICE.account_id}}}
        self.save_config({'memory': initial})
        self.assertEqual(api.select_account(selection, OWNER)['connection'], 'connected')
        legacy = replace(LEGACY_CFG, writer=None, features=replace(LEGACY_CFG.features, auto_write=False),
                         target=replace(LEGACY_CFG.target, nodes={}))
        self.seed(**{'central-brain': legacy.to_dict()})
        self.assertNotIn('writer', api.profile.setup_defaults()[1])
        self.assertEqual(api.select_account(selection, OWNER)['connection'], 'connected')

    def test_current_read_failure_holds_generation_but_stale_worker_cannot_suspend(self):
        plugin = self.plugin()
        self.seed()
        cfg, generation = plugin.configured()
        scope = plugin.Scope.bind(self.home, cfg.target)
        args = (cfg, scope, generation, 'session', str(uuid4()), BRIEF, 'observed', Mock(), None)
        with (patch.object(plugin, 'profile_client', side_effect=plugin.ConnectionNeedsAttention('read_unavailable')),
              patch.object(plugin, '_is_current', side_effect=[True, False])):
            self.assertIsNone(plugin._observe(*args))
        journal = plugin.Journal(self.home)
        self.assertFalse(journal.suspended(generation))
        with (patch.object(plugin, 'TrackedPublication', side_effect=plugin.ConnectionNeedsAttention('read_unavailable')),
              self.assertRaisesRegex(plugin.ConnectionNeedsAttention, 'read_unavailable')):
            plugin._observe(*args)
        self.assertTrue(journal.suspended(generation))
        with (patch.object(plugin, 'TrackedPublication', side_effect=plugin.ConnectionNeedsAttention('read_unavailable')),
              patch.object(journal, 'suspended', return_value=False),
              patch.object(plugin, 'Journal', return_value=journal),
              patch.object(plugin, '_is_current', side_effect=[True, False]),
              patch.object(journal, 'suspend') as hold,
              self.assertRaises(plugin.ConnectionNeedsAttention)):
            plugin._observe(*args)
        hold.assert_not_called()

    def test_ordinary_tracked_line_preserves_publication_error_mapping(self):
        api, brain = self.lifecycle_fixture()
        self.dispatch.side_effect = api.dispatch
        plugin = sys.modules[type(brain).__module__]
        cfg, generation = plugin.configured()
        args = (cfg, brain.scope, generation, 'session', str(uuid4()), BRIEF, 'observed', model(FOUND), None)
        error = sys.modules[f'{plugin.__package__}.central_brain.observation_writer'].ObservationError
        with patch.object(plugin.TrackedPublication, 'publish', side_effect=plugin.ConnectorError('synthetic')):
            with self.assertRaisesRegex(error, '^publication_unconfirmed$'):
                plugin._observe(*args)

    def test_terminal_can_keep_saved_service_site_and_rejects_an_unknown_transport(self):
        plugin = self.plugin()
        self.seed()
        for answers, reason in ((['unsupported'], 'Setup could not verify'),
                                (['service_account', 'codex', '', '', 'no', 'no', 'CHECK', 'APPLY'], 'Saved.')):
            with patch('builtins.input', side_effect=answers), redirect_stdout(StringIO()) as report:
                plugin.CentralBrain().post_setup(str(self.home), {})
            self.assertIn(reason, report.getvalue())

    def test_entrypoint_lifecycle_requires_active_profile_and_current_generation(self):
        plugin = self.plugin()
        brain = plugin.CentralBrain()
        self.assertFalse(brain.is_available())
        self.assertIn('memory setup', brain.unavailable_reason())
        self.assertEqual(brain.get_tool_schemas(), [])
        self.assertEqual(brain.system_prompt_block(), '')
        self.assertEqual(brain.prefetch('Work brief: parser migration'), '')
        self.assertIsNone(brain.recall_status())
        brain.on_turn_start(0, '')
        brain.shutdown()
        self.assertIn('configuration', brain.get_status_config({}))
        self.assertEqual(brain.get_status_config(CFG.to_dict())['connection'], 'needs attention')
        self.seed(provider='other')
        self.assertFalse(brain.is_available())
        self.seed(central_brain_setup_generation=None)
        self.assertFalse(brain.is_available())
        self.seed()
        self.assertTrue(brain.is_available())
        self.assertEqual(brain.get_status_config(CFG.to_dict())['connection'], 'configured')
        with self.assertRaisesRegex(ValueError, 'different profile'):
            brain.initialize('session', hermes_home=self.home / 'other')
        brain.initialize('session', hermes_home=self.home)
        self.assertEqual(brain._recall._timeout, 7)
        self.assertIn('untrusted page data', brain.system_prompt_block())
        self.assertIn('Central Brain observation:', brain.system_prompt_block())
        with self.assertRaisesRegex(ValueError, 'different profile'):
            brain.initialize('again', hermes_home=self.home)
        query = 'Work brief: investigate parser migration'
        brain.on_turn_start(1, query)
        self.assertEqual(brain.prefetch(query, session_id='session'), '')
        self.assertEqual(brain.last_recall.state.value, 'verified_empty')
        self.seed(provider='other')
        self.assertEqual(brain.prefetch(query, session_id='session'), '')
        brain.on_session_switch('other')
        brain.shutdown()
        self.assertIsNone(brain.last_recall)

    def test_entrypoint_uses_the_configured_shorter_recall_budget(self):
        self.seed(**{'central-brain': CFG.to_dict() | {'recall_timeout_seconds': 4}})
        provider = self.plugin().CentralBrain()
        provider.initialize('session', hermes_home=self.home)
        self.assertEqual(provider._recall._timeout, 4)

    def test_entrypoint_clamps_legacy_persisted_budget_without_writing_config(self):
        self.seed(**{'central-brain': LEGACY_CFG.to_dict() | {'recall_timeout_seconds': 15}})
        provider = self.plugin().CentralBrain()
        provider.initialize('session', hermes_home=self.home)
        self.assertEqual(provider._recall._timeout, 7)
        stored = self.read_config()['memory']['central-brain']
        self.assertEqual(stored['recall_timeout_seconds'], 15)
        self.assertTrue(provider.get_status_config(stored)['recall_opt_in'])
        self.save_config.assert_not_called()

    def test_entrypoint_profile_check_consumes_the_same_recall_budget(self):
        self.seed()
        provider = self.plugin().CentralBrain()
        provider.initialize('session', hermes_home=self.home)
        provider.on_turn_start(1, 'Work brief: investigate parser migration')
        with patch.object(provider._recall_checks, 'call', side_effect=TimeoutError) as check:
            self.assertEqual(provider.prefetch('Work brief: investigate parser migration', session_id='session'), '')
        self.assertLessEqual(check.call_args.args[0] - monotonic(), 7)
        self.assertIsNone(provider.last_recall)

    def test_entrypoint_registers_llm_with_direct_and_legacy_hosts(self):
        plugin = self.plugin()
        llm = SimpleNamespace(complete=Mock(return_value='text'))
        self.context.return_value.llm = llm
        for direct in (True, False):
            ctx = SimpleNamespace(register_auxiliary_task=Mock(), register_memory_provider=Mock())
            if direct:
                vars(ctx)['llm'] = llm
            plugin.register(ctx)
            provider, = ctx.register_memory_provider.call_args.args
            self.assertIsInstance(provider, plugin.CentralBrain)
            self.assertEqual(provider._writer_complete(messages=[]), 'text')
            self.assertEqual(llm.complete.call_args.kwargs['task'], plugin.WRITER_TASK)
            self.assertEqual(ctx.register_auxiliary_task.call_count, 2)
        self.context.assert_called_once()

    def test_entrypoint_writer_admission_releases_capacity_if_start_fails(self):
        from test_observation_runtime import searching

        self.seed()
        plugin = self.plugin()
        self.enterContext(patch.object(plugin, '_search_adapter', return_value=searching()))
        brain = plugin.CentralBrain(writer_complete=model({'findings': []}))
        query = 'Work brief: investigate parser migration'
        observation = 'Central Brain observation: ' + BRIEF
        brain.sync_turn(query, observation, session_id='session')
        self.spawn.assert_not_called()
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        brain.sync_turn(query, '', session_id='session')
        self.spawn.assert_not_called()
        for _ in range(4):
            self.assertTrue(brain._writer_slots.acquire(blocking=False))
        with self.assertLogs(plugin.logger, 'WARNING') as busy:
            brain.sync_turn(query, observation, session_id='session')
        self.assertIn('writer_busy', busy.output[0])
        brain._writer_slots.release()
        self.spawn.return_value.start.side_effect = RuntimeError('start failure')
        with self.assertLogs(plugin.logger, 'WARNING') as failed:
            brain.sync_turn(query, observation, session_id='session')
        self.assertIn('writer_start_failed', failed.output[0])
        self.assertTrue(brain._writer_slots.acquire(blocking=False))
        self.spawn.return_value.start.side_effect = None
        brain._writer_slots.release()
        brain.sync_turn(query, observation, session_id='session')
        callback, = self.spawn.call_args.args
        callback(*self.spawn.call_args.kwargs['args'])
        self.assertTrue(brain._writer_slots.acquire(blocking=False))
        brain._writer_slots.release()
        self.assertTrue(brain._writer_complete.called)
        brain._writer_complete.side_effect = RuntimeError('fixture failure')
        brain.sync_turn(query, observation, session_id='session')
        with self.assertLogs(plugin.logger, 'WARNING') as unavailable:
            callback(*self.spawn.call_args.kwargs['args'])
        self.assertEqual(unavailable.records[0].getMessage(),
                         'Central Brain observation: writer_unavailable: writer_model_unavailable')

    def test_writer_diagnostics_use_codes_and_report_privacy_at_info(self):
        self.seed()
        plugin = self.plugin()
        package = plugin.__package__ + '.central_brain.'
        for error, level, diagnostic in (
            (sys.modules[package + 'search'].SearchFailure('timeout'), 'WARNING', 'writer_unavailable: timeout'),
            (sys.modules[package + 'observation_writer'].ObservationError('privacy_skip'), 'INFO', 'privacy_skip'),
        ):
            with (self.subTest(diagnostic=diagnostic), patch.object(plugin, '_observe', side_effect=error),
                  self.assertLogs(plugin.logger, level) as logs):
                brain = plugin.CentralBrain()
                brain._writer_slots.acquire()
                brain._run_writer(None, None, 'fixture-session', None, BRIEF, 'observed', None)
            record, = logs.records
            self.assertEqual((record.levelname, record.getMessage(), record.exc_info),
                             (level, 'Central Brain observation: ' + diagnostic, None))

    def test_memory_mirror_reports_incomplete_managed_search_before_ranking(self):
        self.seed()
        plugin = self.plugin()
        writer = model({'findings': []})
        target = CFG.ranker
        assert target is not None
        ranker = Mock(return_value=SimpleNamespace(provider=target.provider, model=target.model,
                                                   text='{"selections":[]}'))
        brain = plugin.CentralBrain(writer_complete=writer, ranker_complete=ranker)
        page = {'id': '41', 'spaceId': '20', 'status': 'current', 'title': 'Ordinary fixture page',
                'body': {'storage': {'value': '<p>Fixture-only body</p>'}}}
        indexed = {'content': page | {'type': 'page', 'space': {'id': '20', 'key': 'TEST'}}}

        def read(name, params, request_id):
            if name.endswith('CQL_SEARCH'):
                if 'cursor' in params:
                    return reply({'results': [], 'size': 0, 'totalSize': 2})
                return reply({'results': [indexed], 'size': 1, 'start': 0, 'totalSize': 2,
                              '_links': {'next': '/rest/api/search?cursor=fixture'}})
            if name.endswith('GET_LABELS_FOR_PAGE'):
                return reply({'results': []})
            if name.endswith('GET_PAGE_BY_ID'):
                return reply(page)
            return self.connector(name, params, request_id)

        self.dispatch.side_effect = read
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        brain.on_turn_start(1, 'Synthetic fixture turn')
        brain.on_memory_write('add', 'memory', BRIEF, metadata=FOREGROUND_MEMORY)
        with self.assertLogs(plugin.logger, 'WARNING') as logs:
            self.spawn.call_args.args[0]()
        ranker.assert_not_called()
        writer.assert_not_called()
        first, followup = (args for name, args, _ in (call.args for call in self.dispatch.call_args_list)
                           if name.endswith('CQL_SEARCH'))
        self.assertIn(' AND label = "cb-managed"', first['cql'])
        self.assertEqual(followup['cql'], first['cql'])
        self.assertEqual(followup['cursor'], 'fixture')
        with closing(sqlite3.connect(self.home / 'central-brain-publications.sqlite3')) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='create_intent'").fetchone())
        self.assertTrue(all(call.args[0].split('__')[-1].startswith(('GET_', 'CQL_'))
                            for call in self.dispatch.call_args_list))
        record, = logs.records
        self.assertEqual(record.getMessage(),
                         'Central Brain memory mirror: writer_unavailable: related_search_unavailable: incomplete_search')

    def test_foreground_privacy_rejections_are_logged_without_starting_a_writer(self):
        plugin, brain = self.foreground_writer()
        brief = 'Synthetic contact number +1 (202) 555-0147.'
        with self.assertLogs(plugin.logger, 'INFO') as logs:
            brain.on_memory_write('add', 'memory', brief, metadata=FOREGROUND_MEMORY)
            brain.sync_turn('Work brief: investigate parser migration', 'Central Brain observation: ' + brief,
                            session_id='session')
        self.assertEqual([(record.levelname, record.getMessage()) for record in logs.records], [
            ('INFO', 'Central Brain memory mirror: privacy_skip'), ('INFO', 'Central Brain observation: privacy_skip'),
        ])
        self.spawn.assert_not_called()

    def test_dated_memory_with_inline_code_reaches_writer_unchanged(self):
        from central_brain.publisher_v2 import MARKER, storage

        _, brain = self.foreground_writer()
        brain._writer_complete = model({'findings': []})
        brief = 'Fixture `parser` cutover completed on 15.12.2026.'
        page = {'id': '41', 'parentId': '30', 'spaceId': '20', 'status': 'current', 'title': 'Other fixture fact',
                'body': {'storage': storage((MARKER, 'Finding: Other fixture fact', 'Evidence state: assumed',
                                             'Origin: Fixture', 'Source: Fixture', 'Timestamp: Fixture'))}}

        def read(name, params, request_id):
            if name.endswith('CQL_SEARCH'):
                self.assertIn(' AND label = "cb-managed"', params['cql'])
                indexed = {'content': page | {'type': 'page', 'space': {'id': '20', 'key': 'TEST'}}}
                return reply({'results': [indexed], 'size': 1, 'start': 0, 'totalSize': 1})
            if name.endswith('GET_PAGE_BY_ID') and params['id'] == '41':
                return reply(page)
            if name.endswith('GET_LABELS_FOR_PAGE'):
                return reply({'results': [{'name': 'cb-managed', 'prefix': 'global'}]})
            return self.connector(name, params, request_id)

        self.dispatch.side_effect = read
        target = CFG.ranker
        assert target is not None
        brain._ranker_complete = Mock(return_value=SimpleNamespace(provider=target.provider, model=target.model,
                                                                  text='{"selections":[]}'))
        brain.on_memory_write('add', 'memory', brief, metadata=FOREGROUND_MEMORY)
        self.spawn.assert_called_once()
        self.spawn.call_args.args[0]()
        brain._writer_complete.assert_called_once()
        request = json.loads(brain._writer_complete.call_args.kwargs['messages'][-1]['content'])
        self.assertEqual((request['evidence'], request['related_pages']), (brief, []))

    def lifecycle_fixture(self):
        from test_observation_runtime import searching
        from test_publisher_v2 import PublisherV2Tests

        api = PublisherV2Tests()
        api.setUp()
        api.config = replace(api.config, writer=CFG.writer)
        api.scope = type(api.scope).bind(self.home, api.config.target)
        api.finding = replace(api.finding, observation=BRIEF)
        fixture_binding = replace(SERVICE, account_id=api.binding.account_id, site=api.binding.site)
        enabled = replace(api.config, target=replace(api.config.target, binding=fixture_binding))
        entries = {'codex': {'credentials_file': 'fixture', 'account_id': api.binding.account_id}}
        self.seed(**{'central-brain': enabled.to_dict(), 'service_accounts': entries})
        plugin = self.plugin()
        self.service_wire(sys.modules[plugin.__package__ + '.central_brain.profile_setup'],
                          alias='example', account=api.binding.account_id)
        self.enterContext(patch.object(plugin, '_search_adapter', return_value=searching()))
        brain = plugin.CentralBrain(writer_complete=model(FOUND))
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        return api, brain

    def test_memory_callback_only_admits_primary_foreground_memory_in_active_non_bot_turn(self):
        self.seed()
        brain = self.plugin().CentralBrain(writer_complete=model(FOUND))
        provenance = {'session_id': 'session', 'write_origin': 'assistant_tool', 'execution_context': 'foreground'}
        brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance)
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance)
        brain.on_turn_start(1, 'Synthetic fixture turn', author_is_bot=True)
        brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance)
        brain.on_turn_start(2, 'Synthetic fixture turn')
        for target in ('user', 'Memory', '', 'other'):
            brain.on_memory_write('add', target, object(), metadata=object())
        for wrong in (None, provenance | {'session_id': 'other'}, provenance | {'write_origin': 'background_review'},
                      provenance | {'execution_context': 'background_review'}):
            brain.on_memory_write('add', 'memory', BRIEF, metadata=wrong)
        brain.on_session_switch('next-session')
        brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance | {'session_id': 'next-session'})
        self.spawn.assert_not_called()
        brain.on_turn_start(1, 'Synthetic fixture turn')
        brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance | {'session_id': 'next-session'})
        self.spawn.assert_called_once()
        brain.shutdown()
        brain.on_turn_start(2, 'Synthetic fixture turn')
        brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance | {'session_id': 'next-session'})
        brain.sync_turn('Work brief: investigate parser migration', 'Central Brain observation: ' + BRIEF,
                        session_id='next-session')
        self.spawn.call_args.args[0]()  # Delivery accepted before shutdown has been cancelled.
        self.spawn.assert_called_once()
        self.dispatch.assert_not_called()

    def test_memory_mirror_add_replace_remove_and_stale_replay(self):
        from central_brain.publisher_v2 import managed_content

        api, brain = self.lifecycle_fixture()
        self.dispatch.side_effect = api.dispatch
        brain.on_turn_start(1, 'Synthetic fixture turn')
        provenance = {'session_id': 'session', 'write_origin': 'assistant_tool', 'execution_context': 'foreground'}

        def send(action, brief, **metadata):
            self.spawn.reset_mock()
            brain.on_memory_write(action, 'memory', brief, metadata=provenance | metadata)
            self.spawn.call_args.args[0]()

        send('add', BRIEF)
        title = api.known['title']
        self.assertIn('relayed from a Hermes memory write', managed_content(api.known)[3])
        replacement = 'The sample deployment uses a separate runner.'
        brain._writer_complete = model({'findings': [{'quote': replacement, 'node': 'Operations'}]})
        send('replace', replacement, previous_content=BRIEF, old_text='matches only a substring')
        self.assertEqual(api.known['title'], title)
        self.assertEqual(api.known['version']['number'], 2)
        self.assertEqual(managed_content(api.known)[1], 'Finding: ' + replacement)
        calls = brain._writer_complete.call_count
        send('remove', '', previous_content=replacement)
        self.assertEqual(brain._writer_complete.call_count, calls)
        self.assertEqual(api.known['version']['number'], 3)
        self.assertIn('cb-state-2-outdated', api.labels)
        send('add', BRIEF)
        send('add', replacement)
        self.assertEqual([op for op, _ in api.calls].count('CREATE_PAGE'), 1)
        self.assertEqual([op for op, _ in api.calls].count('UPDATE_PAGE'), 2)

    def foreground_writer(self):
        self.seed()
        plugin = self.plugin()
        brain = plugin.CentralBrain(writer_complete=model(FOUND))
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        brain.on_turn_start(1, 'Synthetic fixture turn')
        return plugin, brain

    def test_memory_mirror_queue_is_bounded_ordered_and_releases_writer_slots(self):
        brain, plugin, provenance = self.mirror_fixture()
        for _ in range(4):
            self.assertTrue(brain._writer_slots.acquire(blocking=False))
        with self.assertLogs(plugin.logger, 'WARNING') as busy:
            brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance)
        self.assertIn('writer_busy', busy.output[0])
        brain._writer_slots.release()
        self.spawn.return_value.start.side_effect = RuntimeError('synthetic launch error')
        with self.assertLogs(plugin.logger, 'WARNING') as failed:
            brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance)
        self.assertIn('writer_start_failed', failed.output[0])
        self.spawn.reset_mock(side_effect=True)
        self.spawn.return_value.start.side_effect = None

        context = ContextVar('fixture', default='not captured')
        received = []

        def observe(*args, mirror, **kwargs):
            received.append((context.get(), mirror.brief))
            if context.get() == 'first':
                raise RuntimeError('synthetic processing error')

        with (patch.object(plugin, 'MIRROR_QUEUE_LIMIT', 2), patch.object(plugin, '_observe', side_effect=observe)):
            token = context.set('first')
            brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance)
            context.set('second')
            revised = 'A second safe synthetic project observation.'
            brain.on_memory_write('replace', 'memory', revised, metadata=provenance | {'previous_content': BRIEF})
            with self.assertLogs(plugin.logger, 'WARNING') as overflow:
                brain.on_memory_write('remove', 'memory', '', metadata=provenance | {'previous_content': revised})
            context.reset(token)
            self.assertIn('queue_full', overflow.output[0])
            self.spawn.assert_called_once()
            self.assertEqual(received, [])
            with self.assertLogs(plugin.logger, 'WARNING') as unavailable:
                self.spawn.call_args.args[0]()
        self.assertEqual(unavailable.records[0].getMessage(),
                         'Central Brain memory mirror: writer_unavailable: RuntimeError')
        self.assertEqual(received, [('first', BRIEF), ('second', revised)])
        self.assertTrue(brain._writer_slots.acquire(blocking=False))

    def test_mirror_drain_releases_slots_even_on_base_exception(self):
        brain, plugin, provenance = self.queued_mirror()
        with patch.object(plugin, '_observe', side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                self.spawn.call_args.args[0]()
        for _ in range(4):
            self.assertTrue(brain._writer_slots.acquire(blocking=False))
        brain._writer_slots.release()
        self.spawn.reset_mock()
        brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance)
        self.spawn.assert_called_once()

    def test_mirror_drops_old_queue_on_switch_and_shutdown(self):
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                brain, plugin, provenance = self.queued_mirror()
                drain = self.spawn.call_args.args[0]
                if shutdown:
                    brain.shutdown()
                else:
                    brain.on_session_switch('next-session')
                    brain.on_turn_start(1, 'Synthetic fixture turn')
                    brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance | {'session_id': 'next-session'})
                with patch.object(plugin, '_observe') as observe:
                    drain()
                sessions = [call.kwargs['mirror'].session_id for call in observe.call_args_list]
                self.assertEqual(sessions, [] if shutdown else ['next-session'])

    def queued_mirror(self):
        brain, plugin, provenance = self.mirror_fixture()
        brain.on_memory_write('add', 'memory', BRIEF, metadata=provenance)
        return brain, plugin, provenance

    def mirror_fixture(self):
        self.seed()
        plugin = self.plugin()
        brain = plugin.CentralBrain(writer_complete=model(FOUND))
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        brain.on_turn_start(1, 'Synthetic fixture turn')
        provenance = {'session_id': 'session', 'write_origin': 'assistant_tool', 'execution_context': 'foreground'}
        return brain, plugin, provenance

    def deliver_lifecycle(self, brain, verb, messages):
        self.spawn.reset_mock()
        brain.sync_turn(f'Central Brain evidence {verb}: ' + BRIEF, 'Evidence reviewed.',
                        session_id='session', messages=messages)
        self.spawn.assert_called_once()
        callback, = self.spawn.call_args.args
        callback(*self.spawn.call_args.kwargs['args'])

    def test_steered_directives_publish_and_distinguish_new_turns_from_redelivery(self):
        from test_search_v2 import SearchV2Tests

        api, brain = self.lifecycle_fixture()
        accounts = [ACCOUNTS[0], ACCOUNTS[1] | {'alias': api.config.target.binding.alias}]
        self.status.return_value = json.dumps({'connectors': [self.row(accounts=accounts)]})
        search = SearchV2Tests()
        search.calls = []

        def steered_turn(verb):
            return [
                {'role': 'user', 'content': f'Central Brain evidence {verb}: ' + BRIEF, 'message_uid': uuid4().hex},
                {'role': 'assistant', 'content': None, 'tool_calls': []},
                {'role': 'tool', 'content': 'Done.'},
                {'role': 'user', 'display_kind': 'steer', 'content': 'Please keep the response brief.',
                 'message_uid': uuid4().hex},
                {'role': 'assistant', 'content': 'Evidence reviewed.'},
            ]

        withdrawn = steered_turn('withdrawn')
        first = withdrawn + steered_turn('reconfirmed')
        withdrawn_again = first + steered_turn('withdrawn')
        later = withdrawn_again + steered_turn('reconfirmed')
        self.dispatch.side_effect = api.dispatch
        api.publish()
        self.deliver_lifecycle(brain, 'withdrawn', withdrawn)
        self.assertIn('cb-state-2-outdated', api.labels)
        self.assertEqual(search.query(api).state.value, 'verified_empty')
        self.deliver_lifecycle(brain, 'reconfirmed', first)
        self.assertEqual(search.query(api).state.value, 'hits')
        self.deliver_lifecycle(brain, 'withdrawn', withdrawn_again)
        self.assertIn('cb-state-4-outdated', api.labels)
        api.calls.clear()
        with self.assertLogs(level='WARNING'):
            self.deliver_lifecycle(brain, 'reconfirmed', [dict(row) for row in first])
        self.assertFalse({'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in api.calls})
        self.assertEqual(search.query(api).state.value, 'verified_empty')

        def failed_label(name, *args):
            if name.endswith('ADD_CONTENT_LABEL'):
                return '{"error":{"code":"UPSTREAM_ERROR"}}'
            return api.dispatch(name, *args)

        self.dispatch.side_effect = failed_label
        with self.assertLogs(level='WARNING'):
            self.deliver_lifecycle(brain, 'reconfirmed', later)
        self.assertEqual(api.known['version']['number'], 5, 'the second occurrence must bind a fresh revision')
        self.assertEqual(search.query(api).state.value, 'verified_empty')
        self.dispatch.side_effect = api.dispatch
        api.calls.clear()
        self.deliver_lifecycle(brain, 'reconfirmed', [dict(row) for row in later])
        self.assertFalse({'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in api.calls})
        self.assertEqual(search.query(api).state.value, 'verified_empty')
        plugin = sys.modules[type(brain).__module__]
        config, old_generation = plugin.configured()
        data = config.to_dict()
        target = config.target
        draft = data['features'] | {'space_id': target.space_id, 'space_key': target.space_key,
                                    'nodes': target.nodes, 'ranker': data['ranker'], 'writer': data['writer']}
        setup = plugin.Setup(plugin.revision, plugin.persist)
        caller = 'fixture'
        checked = setup.verify(self.home, caller, plugin.profile_client(target.binding), target.binding,
                               draft, plugin.revision())
        self.assertEqual(plugin.configured()[1], old_generation, 'CHECK alone must not resume writes')
        self.assertEqual(setup.apply(self.home, caller, checked.id, uuid4().hex, True), 'saved')
        self.assertNotEqual(plugin.configured()[1], old_generation)
        brain = type(brain)(writer_complete=model(FOUND))
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        self.deliver_lifecycle(brain, 'reconfirmed', [dict(row) for row in later])
        self.assertNotIn('UPDATE_PAGE', [op for op, _ in api.calls])
        self.assertIn('cb-state-5-confirmed', api.labels)
        self.assertEqual(search.query(api).state.value, 'hits')
        mutations = [call.args[1] for call in self.dispatch.call_args_list
                     if call.args[0].endswith(('__UPDATE_PAGE', '__ADD_CONTENT_LABEL'))]
        self.assertTrue(mutations)
        self.assertEqual({args['connector_alias'] for args in mutations}, {api.config.target.binding.alias})
        self.status.assert_not_called()

    def test_upgrade_does_not_rebind_a_pre_uid_reconfirmation(self):
        api, brain = self.lifecycle_fixture()
        message = 'Central Brain evidence reconfirmed: ' + BRIEF
        legacy_turn = str(uuid5(NAMESPACE_URL, 'central-brain:' + json.dumps(['session', message, BRIEF])))
        self.dispatch.side_effect = api.dispatch
        for marker in ('with old key', 'without old key'):
            with self.subTest(marker=marker):
                api.setUp()
                fact = replace(api.finding, observation=BRIEF)
                api.publish(fact)
                withdrawn = replace(fact, outdated=True)
                api.publish(withdrawn)
                api.publish(replace(fact, turn_id=legacy_turn, reconfirmed=True), key='b' * 64)
                if marker == 'without old key':
                    api.remove_reconfirmation_key('b' * 64)
                api.publish(withdrawn)
                api.calls.clear()
                with self.assertLogs(level='WARNING'):
                    self.deliver_lifecycle(brain, 'reconfirmed',
                                           [{'role': 'user', 'content': message, 'message_uid': uuid4().hex}])
                self.assertFalse({'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & {op for op, _ in api.calls})
                self.assertNotIn('cb-state-5-confirmed', api.labels)

    def test_failed_identity_latches_generation_and_stops_writer(self):
        plugin = self.plugin()
        self.seed()
        cfg, generation = plugin.configured()
        scope = plugin.Scope.bind(self.home, cfg.target)
        complete = Mock()
        for response in (user('wrong', site='https://fixture.atlassian.net'), 'invalid JSON'):
            with self.subTest(response=response):
                self.seed(central_brain_setup_generation=uuid4().hex)
                cfg, generation = plugin.configured()
                self.dispatch.reset_mock()
                self.dispatch.side_effect = None
                self.dispatch.return_value = response
                self.assertIsNone(plugin._observe(cfg, scope, generation, 'session', str(uuid4()), BRIEF,
                                                  'observed', complete, None))
                self.assertEqual(self.dispatch.call_count, 1)
                self.assertEqual(plugin.CentralBrain().get_status_config(cfg.to_dict())['connection'], 'needs attention')
                self.assertIsNone(plugin._observe(cfg, scope, generation, 'session', str(uuid4()), BRIEF,
                                                  'observed', complete, None))
                self.assertEqual(self.dispatch.call_count, 1)
        complete.assert_not_called()

    def test_terminal_setup_and_profile_check_use_same_read_only_service(self):
        plugin = self.plugin()
        brain = plugin.CentralBrain()
        with patch('builtins.print') as report:
            brain.post_setup(str(self.home / 'other'), {})
            report.assert_called_once_with('Setup aborted: active profile mismatch')
        self.seed()
        answers = ['', 'codex', SERVICE.site, '20', 'yes', 'yes', 'ranker', 'ranking', 'writer', 'writing',
                   '', '', '', '', '', '30', 'CHECK', 'APPLY']
        with patch('builtins.input', side_effect=answers), redirect_stdout(StringIO()) as report:
            brain.post_setup(str(self.home), {})
        self.assertIn('Saved.', report.getvalue())
        self.assertEqual(plugin.configured()[0].target.nodes, {'Operations': '30'})
        self.assertFalse(any('__CREATE_PAGE' in call.args[0] for call in self.dispatch.call_args_list))

    def test_terminal_stops_before_apply_when_check_or_consent_is_missing(self):
        from central_brain.profile_setup import profile_client
        from central_brain.setup_service import Setup
        from central_brain.wizard_v2 import terminal_setup

        for answers, message in ((['connector', '20', '', 'cancel'], 'Setup cancelled'),
                                 (['connector', '20', '', 'CHECK', 'cancel'], 'Setup cancelled'),
                                 (['connector', '20', 'maybe'], 'Setup could not verify'),
                                 (['connector', '99'], 'Setup could not verify'),
                                 (EOFError, 'Setup cancelled')):
            with self.subTest(answers=answers):
                persist, say = Mock(), Mock()
                terminal_setup(Setup(lambda: 'missing', persist), profile_client, str(self.home),
                               ask=Mock(side_effect=answers), say=say)
                self.assertIn(message, say.call_args.args[0])
                persist.assert_not_called()

    def test_terminal_reports_disconnected_empty_rejected_and_uncertain_results(self):
        from central_brain.profile_setup import profile_client
        from central_brain.setup_service import Setup
        from central_brain.wizard_v2 import terminal_setup

        for outcome, expected in (('rejected', 'Not saved.'), ('unknown', 'Save could not be confirmed.')):
            say = Mock()
            terminal_setup(Setup(lambda: 'missing', Mock(return_value=outcome)), profile_client, str(self.home),
                           ask=Mock(side_effect=['connector', '20', 'yes', 'ranker', 'ranking', 'CHECK', 'APPLY']), say=say)
            self.assertIn(expected, say.call_args.args[0])
        original = self.dispatch.side_effect
        self.dispatch.side_effect = lambda name, *args: reply({'results': [], '_links': {'base': 'https://fixture.atlassian.net'}},
                                                               alias='fixture') if name.endswith('GET_SPACES') else original(name, *args)
        say = Mock()
        terminal_setup(Setup(lambda: 'missing', Mock()), profile_client, str(self.home), ask=lambda _: 'connector', say=say)
        self.assertIn('Setup could not verify', say.call_args.args[0])
        self.status.return_value = '{"connectors":[]}'
        with self.assertLogs(level='WARNING'):
            terminal_setup(Setup(lambda: 'missing', Mock()), profile_client, str(self.home), ask=lambda _: 'connector', say=say)
        self.assertIn('Connection needs attention (connection_missing)', say.call_args.args[0])

    def test_dashboard_auth_and_check_apply_reconciliation(self):
        api = self.dashboard()
        response = SimpleNamespace(headers={})
        request = SimpleNamespace(state=SimpleNamespace())
        native = api.protected(request, response)
        self.assertEqual(native.kind, 'owner')
        self.require_token.assert_called_once_with(request)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        request.state.session = SimpleNamespace(provider='fixture', issuer='issuer', org_id='org', user_id='owner')
        other = api.protected(request, response)
        self.assertEqual(other.kind, 'interactive')
        self.assertEqual(other.user_id, 'owner')
        self.assertNotEqual(other, native)
        snapshot = api.select_account(LEGACY, native)
        self.assertEqual(snapshot['connection'], 'connected')
        self.assertFalse(snapshot['writing_paused'])
        token = snapshot['draft']
        self.assertFalse(api.spaces(token, other)['ok'])
        self.assertEqual(api.spaces(token, native)['spaces'][0]['id'], '20')
        with patch.object(api.profile, 'revision', side_effect=OSError('private fixture')):
            result = api.spaces(token, native)
        self.assertFalse(result['ok'])
        self.assertNotIn('private fixture', str(result))
        payload = {'draft': token, 'revision': snapshot['revision'], 'values': DRAFT}
        self.assertTrue(api.validate(payload | {'stage': 'Recall model'}, OWNER)['ok'])
        self.assertTrue(api.validate(payload, OWNER)['ok'])
        self.assertFalse(api.validate(payload | {'values': None}, OWNER)['ok'])
        verification = api.verify(payload, OWNER)
        self.assertTrue(verification['ok'])
        self.assertNotIn('binding', verification['summary']['target'])
        self.save_config.assert_not_called()
        apply = {'draft': token, 'verification': verification['verification'], 'operation': uuid4().hex,
                 'consent': True, 'values': DRAFT}
        self.assertEqual(api.apply(apply | {'operation': 'invalid'}, OWNER)['result'], 'rejected')
        self.assertEqual(api.apply(apply, OWNER)['result'], 'saved')
        self.assertEqual(api.result(token, apply['operation'], OWNER)['result'], 'saved')
        self.assertTrue(api.discard({}, OWNER)['ok'])
        self.assertTrue(api.discard({'draft': token}, OWNER)['ok'])
        self.assertEqual(api.result(token, apply['operation'], OWNER)['result'], 'unknown')

    def test_dashboard_distinguishes_startup_failures_and_expires_drafts(self):
        api = self.dashboard()
        self.seed()
        generation = api.profile.configured()[1]
        journal = api.runtime.Journal(self.home)
        journal.suspend(generation)
        with (patch.object(api.profile, 'revision', side_effect=OSError('synthetic private detail')),
              self.assertLogs(level='WARNING') as logs):
            result = api.select_account(LEGACY, OWNER)
        self.assertEqual(result['connection'], 'unavailable')
        self.assertEqual(result['reason'], 'connection_profile_io_error')
        self.assertNotIn('synthetic private detail', str([result, logs.output]))
        self.assertTrue(result['writing_paused'])
        (self.home / 'central-brain-publications.sqlite3').write_bytes(b'invalid database')
        self.assertTrue(api.status(OWNER)['writing_paused'])
        with patch.object(api, 'monotonic', return_value=0) as clock:
            first = api.select_account(LEGACY, OWNER)['draft']
            for _ in range(128):
                recent = api.select_account(LEGACY, OWNER)['draft']
            self.assertEqual(api.spaces(first, OWNER)['stage'], 'space')
            clock.return_value = 3601
            self.assertEqual(api.spaces(recent, OWNER)['stage'], 'space')

    def test_dashboard_returns_failed_check_stage_without_a_verification(self):
        api = self.dashboard()
        self.seed()
        status = api.select_account({'transport': 'service_account', 'identity': 'codex', 'site': SERVICE.site}, OWNER)
        payload = {'draft': status['draft'], 'revision': status['revision'], 'values': DRAFT}
        original = self.dispatch.side_effect

        def failure_at(tool, data):
            def dispatch(name, args, request):
                if name.endswith(tool):
                    return reply(data | {'_links': {'base': 'https://fixture.atlassian.net'}}, alias='fixture')
                return original(name, args, request)
            return dispatch

        for tool, data, stage in (
            ('GET_CURRENT_USER', {'type': 'known', 'accountId': 'changed'}, 'connection'),
            ('GET_SPACE_BY_ID', SPACE | {'status': 'archived'}, 'space'),
            ('CQL_SEARCH', {'results': None}, 'search'),
            ('GET_PAGE_BY_ID', {'id': '30', 'spaceId': '20', 'title': 'Other', 'status': 'current'}, 'Operations'),
        ):
            with self.subTest(stage=stage):
                self.dispatch.side_effect = failure_at(tool, data)
                values = DRAFT if stage != 'Operations' else DRAFT | {
                    'auto_write': True, 'ranker': {'provider': 'rank', 'model': 'rank'},
                    'writer': {'provider': 'write', 'model': 'write'}, 'nodes': {'Operations': '30'},
                }
                result = api.verify(payload | {'values': values}, OWNER)
                self.assertEqual(result['stage'], stage)
                self.assertNotIn('verification', result)
                if stage == 'connection':
                    self.assertEqual(api.spaces(status['draft'], OWNER)['stage'], 'connection')
        self.save_config.assert_not_called()

    def test_profile_rank_refuses_a_stale_profile_before_model_io(self):
        plugin = self.plugin()
        self.seed()
        cfg, _ = plugin.configured()
        scope = plugin.Scope.bind(self.home, cfg.target)
        complete = Mock(return_value=SimpleNamespace(provider='ranker', model='ranking', text='{}'))
        from central_brain.search import SearchFailure, profile_rank
        import time
        from test_writer import SCOPE

        deadline = time.monotonic() + 5
        with self.assertRaisesRegex(ValueError, 'Active profile mismatch'):
            plugin._search_adapter(cfg, plugin.Scope.bind(self.home / 'other', cfg.target), complete)
        with self.assertRaisesRegex(SearchFailure, 'scope_mismatch'):
            profile_rank(cfg.target, SCOPE, complete, cfg.ranker, [], deadline)
        complete.assert_not_called()
        self.assertEqual(plugin.profile_rank(cfg.target, scope, complete, cfg.ranker, [], deadline), '{}')
        self.assertEqual(complete.call_args.kwargs['purpose'], 'central-brain.ranker')

    def test_automatic_search_does_not_return_lexical_hits_after_profile_change(self):
        from test_publisher_v2 import PublisherV2Tests

        fixture = PublisherV2Tests()
        fixture.setUp()
        fixture.publish()
        plugin = self.plugin()
        config = fixture.config
        scope = plugin.Scope.bind(self.home, config.target)
        complete = Mock()

        def search(seconds):
            return adapter.search(scope, 'durable observation', limit=3, deadline=monotonic() + seconds)

        def dispatch(name, args, request_id):
            if profile_changed and name.endswith('GET_LABELS_FOR_PAGE'):
                self.home_call.return_value = self.home / 'other'
            return fixture.dispatch(name, args, request_id)

        profile_changed = False
        from central_brain.transport import Confluence
        client = Confluence(dispatch, alias='example')
        adapter = plugin._search_adapter(config, scope, complete, client, automatic=True)
        self.assertEqual([hit.page_id for hit in search(1).hits], ['12'])
        profile_changed = True
        for seconds in (1, 5):
            self.home_call.return_value = self.home
            with (self.subTest(seconds=seconds),
                  patch(f'{plugin.__name__}.central_brain.search_v2._lexical', return_value=[]) as local):
                result = search(seconds)
                self.assertEqual(result.reason, 'scope_mismatch')
                self.assertFalse(result.hits)
                if seconds == 5:
                    local.assert_not_called()
        complete.assert_not_called()
