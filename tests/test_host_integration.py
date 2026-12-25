"""Exercise plugin host seams with disposable config and offline connector responses."""
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext, redirect_stdout
from contextvars import ContextVar
from dataclasses import replace
from importlib.util import module_from_spec, spec_from_file_location
import json
from io import StringIO
from pathlib import Path
import sqlite3
import sys
from threading import Lock, RLock
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
import unittest
from time import monotonic
from unittest.mock import Mock, patch
from uuid import NAMESPACE_URL, uuid4, uuid5

from confluence_fixture import FixtureReader, reply, user
from test_writer import BRIEF, CFG as WRITER_CFG, FOUND, model
from central_brain.transport import ServiceBinding
from service_fixture import service_fixture

ROOT = Path(__file__).resolve().parents[1]
SPACE = {'id': '20', 'key': 'TEST', 'name': 'Knowledge', 'status': 'current', 'homepageId': '1'}
DRAFT = {'space_id': '20', 'space_key': 'TEST', 'recall': False, 'auto_write': False}
SERVICE = ServiceBinding('codex', WRITER_CFG.target.binding.account_id, WRITER_CFG.target.site, 'fixture-cloud')
CFG = replace(WRITER_CFG, target=replace(WRITER_CFG.target, binding=SERVICE))
SELECTION = {'transport': 'service_account', 'identity': 'codex', 'site': SERVICE.site}
OWNER = ('owner', None, None, None, None)
FOREGROUND_MEMORY = {'session_id': 'session', 'write_origin': 'assistant_tool', 'execution_context': 'foreground'}


class ConfigBackendUnavailable(SystemExit):
    pass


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
        self.dispatch = Mock(side_effect=self.connector)
        self.context = Mock()
        self.enterContext(patch.dict(sys.modules, {
            'agent': module('agent', __path__=[]),
            'agent.memory_provider': module('agent.memory_provider', MemoryProvider=object, RecallStatus=lambda *a: a,
                                            spawn_context_thread=self.spawn),
            'fastapi': module('fastapi', APIRouter=Router, Depends=lambda fn: fn, Request=object, Response=object),
            'hermes_constants': module('hermes_constants', get_hermes_home=self.home_call),
            'hermes_cli': module('hermes_cli', __path__=[]),
            'hermes_cli.kanban_db': module('hermes_cli.kanban_db', kanban_db_path=lambda: self.home / 'board.db',
                                           kanban_home=lambda: self.home),
            'hermes_cli.config_backend': module('hermes_cli.config_backend', ConfigBackendUnavailable=ConfigBackendUnavailable,
                                                _WRITE_LOCK_HOLDERS={}, _WRITE_LOCK_GUARD=Lock()),
            'hermes_cli.kanban_db_connect': module('hermes_cli.kanban_db_connect', connect=Mock(side_effect=OSError('no board'))),
            'hermes_cli.profiles': module('hermes_cli.profiles', current_profile_name=lambda: 'default',
                                          get_profile_dir=lambda name: self.home / 'profiles' / name),
            'hermes_cli.auth': module('hermes_cli.auth', _file_lock=Mock(return_value=nullcontext())),
            'hermes_cli.auth_store_paths': module('hermes_cli.auth_store_paths', store_lock_path=lambda path, **_: path.with_suffix('.lock'),
                                                  _resolved_key=lambda path: str(path.resolve())),
            'hermes_cli.config': module('hermes_cli.config', _CONFIG_LOCK=RLock(), _path_write_lock=lambda *_: nullcontext(),
                                        load_config=self.load_config, save_config=self.save_config, get_config_path=lambda: self.path,
                                        read_user_config_raw=lambda path: json.loads(path.read_text(encoding='utf-8'))),
            'hermes_cli.web_server': module('hermes_cli.web_server', _require_token=self.require_token),
            'hermes_cli.plugins': module('hermes_cli.plugins', PluginManifest=Mock(), PluginContext=self.context,
                                         get_plugin_manager=Mock()),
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

    def test_desktop_header_serves_packaged_artwork_without_reading_profile_settings(self):
        response = self.dashboard().router.routes['/setup/header'](OWNER)
        artwork = b64decode(response['webp'], validate=True)
        self.assertEqual(artwork, (ROOT / 'dashboard/central-brain-banner.webp').read_bytes())
        self.assertEqual(artwork[:4], b'RIFF')
        self.assertEqual(artwork[8:12], b'WEBP')
        self.assertLess(len(artwork), (ROOT / 'assets/banner.png').stat().st_size)
        self.load_config.assert_not_called()
        self.dispatch.assert_not_called()

    def test_activity_reports_missing_producer_and_verified_empty_observation_inventory(self):
        self.seed()
        api = self.dashboard()
        result = api.router.routes['/setup/activity'](OWNER)
        self.assertEqual(result['connection'], 'connected')
        self.assertEqual(result['history'], {'status': 'available', 'recalls': [], 'writes': [],
                                             'no_activity_since_setup': True})
        self.assertEqual(result['managed_pages'], {'total': 0})
        self.assertEqual(result['delivery'], {'state': 'unknown', 'waiting': 0, 'last_success': None, 'last_failure': None, 'overdue': [],
                                              'declined': [], 'held': None, 'left_out': None,
                                              'old': 'Profil brain fehlt; Board fehlt oder ist nicht lesbar: default'})
        self.assertEqual(result['observations'], {'total': 0, 'newest': None, 'pages': []})
        self.save_config.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [self.path])

    def test_activity_uses_ordered_bounded_cql_and_caches_metadata_for_sixty_seconds(self):
        self.seed()
        api = self.dashboard()
        base, reads = monotonic(), []
        clock = [base]

        def read(name, params, request_id):
            if name.endswith('__CQL_SEARCH') and 'type-observation' in params['cql']:
                reads.append(params)
                modified = '2026-12-16T12:30:00Z'
                labels = [{'name': name, 'prefix': 'global'} for name in
                          ['cb-managed', *(f'fixture-{i}' for i in range(7))]]
                content = {'id': '42', 'type': 'page', 'status': 'current', 'space': SPACE,
                           'title': 'Offline observation', 'history': {'createdDate': '2026-12-15T12:30:00Z'},
                           'metadata': {'labels': {'results': labels, 'start': 0, 'size': 8, 'limit': 200,
                                                   '_links': {'next': '/rest/api/content/42/label?next=true&limit=200&start=200'}}}}
                return reply({'totalSize': 1, 'results': [{'content': content, 'lastModified': modified,
                                                          'excerpt': 'Unretained fixture text'}],
                              'size': 1, 'start': 0, '_links': {'base': CFG.target.site}})
            return self.connector(name, params, request_id)

        self.dispatch.side_effect = read
        with patch.object(api, 'monotonic', side_effect=lambda: clock[0]):
            for offset in (0, 59, 60):
                clock[0] = base + offset
                result = api.router.routes['/setup/activity'](OWNER)['observations']
                self.assertEqual(result, {'total': 1, 'newest': '2026-12-16T12:30:00Z', 'pages': [{
                    'id': '42', 'title': 'Offline observation', 'created': '2026-12-15T12:30:00Z',
                    'modified': '2026-12-16T12:30:00Z', 'managed': True,
                    'url': CFG.target.site + '/wiki/pages/viewpage.action?pageId=42'}]})
        self.assertEqual(len(reads), 2)
        for params in reads:
            self.assertEqual(params['cql'], 'type = page AND space = "TEST" AND label = "type-observation" ORDER BY lastmodified DESC')
            self.assertEqual(params['limit'], '10')
            self.assertNotIn('body', params['expand'])

    def test_activity_never_reports_zero_for_a_partial_inventory_or_unchecked_binding(self):
        self.seed()
        api = self.dashboard()
        with patch.object(api.setup.Destination, 'search_page', return_value=([], 1, '/page?cursor=fixture')):
            result = api.router.routes['/setup/activity'](OWNER)
        self.assertEqual(result['observations'], {'reason': 'confluence_response_invalid'})
        with patch.object(api.profile, 'profile_client', side_effect=OSError('fixture-private detail')):
            result = api.router.routes['/setup/activity'](OWNER)
        self.assertEqual(result['connection'], 'error')
        self.assertEqual(result['reason'], 'connection_profile_io_error')
        self.assertEqual(result['history'], {'status': 'unavailable'})
        self.assertNotIn('fixture-private', str(result))

    def test_activity_rejects_duplicate_observation_ids(self):
        self.seed()
        endpoint = self.dashboard().router.routes['/setup/activity']
        timestamp = '2026-12-16T12:30:00Z'
        page = {'id': '42', 'type': 'page', 'status': 'current', 'space': SPACE,
                'title': 'Offline observation', 'history': {'createdDate': timestamp},
                'metadata': {'labels': {'start': 0, 'size': 0, 'results': []}}}

        def read(name, params, request_id):
            if name.endswith('__CQL_SEARCH') and 'type-observation' in params['cql']:
                rows = [{'content': page, 'lastModified': timestamp},
                        {'content': page | {'title': 'Duplicate row'}, 'lastModified': timestamp}]
                return reply({'results': rows, 'size': 2, 'totalSize': 2, 'start': 0,
                              '_links': {'base': CFG.target.site}})
            return self.connector(name, params, request_id)

        self.dispatch.side_effect = read
        result = endpoint(OWNER)
        self.assertEqual(result['connection'], 'connected')
        self.assertEqual(result['managed_pages'], {'total': 0})
        self.assertEqual(result['observations'], {'reason': 'confluence_response_invalid'})

    def test_activity_handles_unconfigured_saved_and_denied_connections(self):
        api = self.dashboard()
        endpoint = api.router.routes['/setup/activity']
        self.assertEqual(endpoint(OWNER)['connection'], 'unconfigured')
        self.seed()
        with patch.object(api.profile, 'profile_client', side_effect=api.transport.ConnectorError('fixture private')):
            result = endpoint(OWNER)
        self.assertEqual((result['connection'], result['reason']), ('error', 'confluence_unavailable'))
        settings = self.read_config()
        del settings['memory']['central_brain_verified_settings']
        self.save_config(settings)
        result = endpoint(OWNER)
        self.assertEqual((result['connection'], result['reason']), ('error', 'confluence_response_invalid'))
        self.dispatch.assert_not_called()

    def test_activity_omits_partial_observation_metadata(self):
        self.seed()
        api = self.dashboard()
        page = {'id': '3', 'title': 'Synthetic page', 'history': {'createdDate': '2026-12-16T00:00:00Z'},
                'metadata': {'labels': {'start': 0, 'size': 0, 'results': []}}}
        valid_time = '2026-12-16T01:00:00Z'
        for invalid, timestamp in ((page | {'metadata': {}}, valid_time), (page | {'title': ' '}, valid_time),
                                   (page, '2026-12-16T01:00:00')):
            with (self.subTest(invalid=invalid, timestamp=timestamp),
                  patch.object(api.setup.Destination, 'search_page', side_effect=[([], 0, None), (
                      [{'content': invalid, 'lastModified': timestamp}], 1, None)])):
                result = api.router.routes['/setup/activity'](OWNER)
                self.assertEqual(result['observations'], {'reason': 'confluence_response_invalid'})
                api._overview_counts.clear()

    def test_activity_rpc_returns_fresh_empty_history_without_attaching_a_producer(self):
        self.seed()
        plugin, api = self.plugin(), self.dashboard()
        endpoint = api.router.routes['/setup/activity']
        dashboard = endpoint(OWNER)
        empty = {'status': 'available', 'recalls': [], 'writes': [], 'no_activity_since_setup': True}
        self.assertEqual(dashboard['history'], empty)
        plugin.register(self.context)
        _, handler = self.context.register_rpc.call_args.args
        params = {'binding': dashboard['history_binding']}

        self.dispatch.reset_mock()
        history = handler(params, session_id=None)
        self.assertEqual(history, {'status': 'available', 'recalls': [], 'writes': []})
        history['recalls'].append({'status': 'fixture'})
        history['writes'].append({'result': 'fixture'})
        self.assertEqual(handler(params, session_id=None), {'status': 'available', 'recalls': [], 'writes': []})
        self.dispatch.assert_not_called()
        self.save_config.assert_not_called()
        self.assertEqual(endpoint(OWNER)['history'], empty)

    def test_activity_rpc_requires_the_current_verified_binding_before_a_producer_attaches(self):
        self.seed()
        plugin, api = self.plugin(), self.dashboard()
        endpoint = api.router.routes['/setup/activity']
        old_params = {'binding': endpoint(OWNER)['history_binding']}
        plugin.register(self.context)
        _, handler = self.context.register_rpc.call_args.args
        unavailable = {'status': 'unavailable'}

        for params in ({}, {'binding': 'different-binding'}):
            with self.subTest(params=params):
                self.assertEqual(handler(params, session_id=None), unavailable)

        self.seed(central_brain_setup_generation='b' * 32)
        self.assertEqual(handler(old_params, session_id=None), unavailable)
        current_params = {'binding': endpoint(OWNER)['history_binding']}
        settings = self.read_config()
        del settings['memory']['central_brain_verified_settings']
        self.save_config(settings)
        self.assertEqual(handler(current_params, session_id=None), unavailable)

    def test_activity_history_is_mirrored_between_loader_namespaces_and_only_matching_rpc_binding(self):
        self.seed()
        plugin, api = self.plugin(), self.dashboard()
        endpoint = api.router.routes['/setup/activity']
        brain = plugin.CentralBrain()
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        mirror = self.home / 'central-brain' / 'activity.json'
        self.assertTrue(mirror.is_file())
        self.assertEqual(endpoint(OWNER)['history'], {'status': 'available', 'recalls': [], 'writes': []})
        for i in range(11):
            brain.on_turn_start(i, '[no-recall] private fixture query')
            brain.prefetch('[no-recall] private fixture query', session_id='session')
        result = endpoint(OWNER)
        payload = json.loads(mirror.read_text(encoding='utf-8'))
        self.assertEqual(payload, {'binding': result['history_binding'], 'updated_at': payload['updated_at'],
                                   'recalls': result['history']['recalls'], 'writes': []})
        self.assertRegex(payload['updated_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(len(result['history']['recalls']), 10)
        item = result['history']['recalls'][0]
        self.assertEqual(item, {'time': item['time'], 'status': 'privacy_skip', 'reason': 'private_input',
                                'count': 0, 'hits': []})
        self.assertNotIn('private fixture', str(result))
        plugin.register(self.context)
        method, handler = self.context.register_rpc.call_args.args
        self.assertEqual(method, 'activity')
        self.assertEqual(handler({'binding': result['history_binding']}, session_id=None), result['history'])
        self.assertEqual(handler({'binding': 'another binding'}, session_id=None), {'status': 'unavailable'})
        with patch.object(plugin, 'configured', side_effect=OSError('fixture private')):
            self.assertEqual(handler({'binding': result['history_binding']}, session_id=None), {'status': 'unavailable'})
        self.seed(central_brain_setup_generation='b' * 32)
        self.assertEqual(endpoint(OWNER)['history'], {'status': 'unavailable', 'reason': 'activity_binding_mismatch'})
        self.assertEqual(handler({'binding': result['history_binding']}, session_id=None), {'status': 'unavailable'})

    def test_activity_reports_corrupt_or_unreadable_mirror_without_exposing_details(self):
        self.seed()
        endpoint = self.dashboard().router.routes['/setup/activity']
        key = endpoint(OWNER)['history_binding']
        mirror = self.home / 'central-brain' / 'activity.json'
        mirror.parent.mkdir()
        expected = {'status': 'unavailable', 'reason': 'activity_mirror_unreadable'}
        valid = {'binding': key, 'updated_at': '2026-12-16T00:00:00Z', 'recalls': [], 'writes': []}
        recall = {'time': valid['updated_at'], 'status': 'hits', 'count': 1, 'hits': [None]}
        write = {'time': valid['updated_at'], 'source': 'mirror', 'result': 'written', 'reason': 'published'}
        invalid = ({'binding': None}, {'updated_at': None}, {'recalls': [None]}, {'recalls': [recall]},
                   {'writes': [None]}, {'writes': {}}, {'writes': [write] * 11},
                   {'writes': [write | {'page_id': '42'}]}, {'writes': [write | {'url': 'https://example.com'}]})
        for payload in (b'{', b'\xff', b'[]', b'{}', *(json.dumps(valid | fields).encode() for fields in invalid)):
            with self.subTest(payload=payload):
                mirror.write_bytes(payload)
                self.assertEqual(endpoint(OWNER)['history'], expected)
        mirror.unlink()
        mirror.mkdir()
        self.assertEqual(endpoint(OWNER)['history'], expected)

    def test_activity_history_records_skips_but_not_bot_turns(self):
        self.seed()
        plugin, api = self.plugin(), self.dashboard()
        endpoint = api.router.routes['/setup/activity']
        brain = plugin.CentralBrain()
        brain.initialize('session', hermes_home=self.home, agent_context='primary')

        query = 'warum leap?'
        brain.on_turn_start(1, query)
        brain.prefetch(query, session_id='session')
        history = endpoint(OWNER)['history']
        self.assertEqual([row['status'] for row in history['recalls']], ['verified_empty'])

        self.dispatch.reset_mock()
        message = 'Danke!'
        brain.on_turn_start(2, message)
        self.assertEqual(brain.prefetch(message, session_id='session'), '')
        self.assertEqual((brain.last_recall.state.value, brain.last_recall.reason), ('skipped', 'trivial'))
        brain.on_turn_start(3, '[private] bot fixture', author_is_bot=True)
        self.assertEqual(brain.prefetch('[private] bot fixture', session_id='session'), '')
        self.dispatch.assert_not_called()
        skip, previous = endpoint(OWNER)['history']['recalls']
        self.assertEqual(skip, {'time': skip['time'], 'status': 'skipped', 'reason': 'trivial', 'count': 0, 'hits': []})
        self.assertEqual(previous, history['recalls'][0])

    def test_activity_keeps_canonical_recall_locators_and_isolates_other_profiles(self):
        self.seed()
        plugin, api = self.plugin(), self.dashboard()
        contracts = sys.modules[plugin.__package__ + '.central_brain.contracts']

        def search(scope, query, *, limit, deadline):
            hit = contracts.Candidate(scope, '42', 'https://example.com/untrusted', 'Synthetic page',
                                      excerpt='Synthetic excerpt')
            return contracts.SearchResult(contracts.SearchState.HITS, (hit,))

        with patch.object(plugin, '_search_adapter', return_value=SimpleNamespace(search=search)):
            brain = plugin.CentralBrain()
            brain.initialize('session', hermes_home=self.home, agent_context='primary')
            message = 'Work brief: investigate parser migration'
            brain.on_turn_start(1, message)
            first = brain.prefetch(message, session_id='session')
            self.assertEqual(brain.prefetch(message, session_id='session'), first)
        result = api.router.routes['/setup/activity'](OWNER)
        recall, = result['history']['recalls']
        self.assertEqual(recall['hits'], [{'id': '42', 'title': 'Synthetic page',
                                           'url': CFG.target.site + '/wiki/pages/viewpage.action?pageId=42'}])
        for fragment in ('Synthetic excerpt', 'untrusted', message):
            self.assertNotIn(fragment, str(result))
        second = self.home / 'other-fixture-profile'
        second.mkdir()
        previous = self.read_config()
        with patch.object(plugin.activity, '_CAPACITY', 1), patch.object(self.home_call, 'return_value', second):
            self.seed()
            replacement = plugin.CentralBrain()
            replacement.initialize('session', hermes_home=second, agent_context='primary')
            self.assertEqual(api.router.routes['/setup/activity'](OWNER)['history']['recalls'], [])
        self.home_call.return_value = self.home
        self.save_config(previous)
        restored = api.router.routes['/setup/activity'](OWNER)
        self.assertEqual(restored, result)

    def test_collection_checks_same_turn_recall_titles_in_both_capture_paths(self):
        from test_auto_observe import candidate

        self.seed()
        plugin = self.plugin()
        contracts = sys.modules[plugin.__package__ + '.central_brain.contracts']

        def search(scope, *_args, **_kwargs):
            hit = contracts.Candidate(scope, '42', '', 'Compiler cache invalidation restored predictable builds')
            return contracts.SearchResult(contracts.SearchState.HITS, (hit,))

        with patch.object(plugin, '_search_adapter', return_value=SimpleNamespace(search=search)):
            brain = plugin.CentralBrain()
            brain.initialize('session', hermes_home=self.home, agent_context='primary')
            message = 'Work brief: investigate parser migration'
            echo = candidate('Predictable builds restored by compiler cache invalidation.')
            for number in (1, 2):
                brain.on_turn_start(number, message)
                self.assertTrue(brain.prefetch(message, session_id='session'))
                if number == 1:
                    plugin.auto_observe.post_turn(None, session_id='session', user_message=message, assistant_response=echo)
                else:
                    brain.sync_turn(message, echo, session_id='session')
            self.assertFalse(brain._collection.outbox.path.exists())
            self.assertEqual([row['reason'] for row in plugin.activity.snapshot(brain._activity_key)['writes']],
                             ['echo_skip', 'echo_skip'])
            brain.sync_turn('Review the audit results after migration.', echo, session_id='session')
            self.assertTrue(brain._collection.outbox.path.exists())

    def test_activity_records_actual_mirror_receipts_and_safe_writer_failures(self):
        fixture, brain = self.lifecycle_fixture()
        self.dispatch.side_effect = fixture.dispatch
        brain.on_turn_start(1, 'Offline fixture turn')
        brain.on_memory_write('add', 'memory', BRIEF, metadata=FOREGROUND_MEMORY)
        self.spawn.call_args.args[0]()
        plugin = sys.modules[type(brain).__module__]
        self.spawn.reset_mock()
        brain.sync_turn('Work brief: investigate parser migration', 'Central Brain observation: ' + BRIEF,
                        session_id='session')
        work = self.spawn.call_args
        with patch.object(plugin, '_observe', side_effect=RuntimeError('private fixture exception')):
            work.args[0](*work.kwargs['args'])
        api = self.dashboard()
        result = api.router.routes['/setup/activity'](OWNER)
        failure, skipped, written = result['history']['writes']
        self.assertEqual((skipped['source'], skipped['reason']), ('auto_observe', 'brief_missing'))
        self.assertEqual(failure, {'time': failure['time'], 'source': 'observation', 'result': 'failed',
                                   'reason': 'writer_unavailable'})
        self.assertEqual(written, {'time': written['time'], 'source': 'mirror', 'result': 'written',
                                   'reason': 'published', 'page_id': fixture.known['id'],
                                   'url': 'https://example.atlassian.net/wiki/pages/viewpage.action?pageId=' + fixture.known['id']})
        for fragment in (BRIEF, 'private fixture exception', 'session'):
            self.assertNotIn(fragment, str(result))

    def test_activity_bounds_skipped_and_failed_write_outcomes(self):
        plugin, brain = self.foreground_writer()
        for _ in range(4):
            self.assertTrue(brain._writer_slots.acquire(blocking=False))
        for _ in range(11):
            with self.assertLogs(plugin.logger, 'WARNING'):
                brain.on_memory_write('add', 'memory', BRIEF, metadata=FOREGROUND_MEMORY)
        brain._writer_slots.release()
        self.spawn.return_value.start.side_effect = RuntimeError('synthetic launch error')
        with self.assertLogs(plugin.logger, 'WARNING'):
            brain.sync_turn('Work brief: investigate parser migration', 'Central Brain observation: ' + BRIEF,
                            session_id='session')
        api = self.dashboard()
        history = api.router.routes['/setup/activity'](OWNER)['history']
        self.assertEqual(len(history['writes']), 10)
        self.assertEqual([(entry['source'], entry['result'], entry['reason']) for entry in history['writes']],
                         [('observation', 'failed', 'writer_start_failed'), ('auto_observe', 'skipped', 'brief_missing')]
                         + [('mirror', 'skipped', 'writer_busy')] * 8)
        self.assertNotIn(BRIEF, str(history))

    def test_auto_observe_toggle_preserves_setup_confirmation_and_queued_briefs(self):
        from test_auto_observe import FINDING
        self.seed()
        previous = self.read_config()['memory']
        api = self.dashboard()
        outbox = self.plugin().auto_observe.Outbox(self.home)
        self.assertTrue(outbox.enqueue('binding', 'session', (('relayed', FINDING),)))
        setting = api.router.routes['/setup/auto-observe']
        for bad in ({}, {'enabled': 'false'}):
            self.assertEqual(setting(bad, OWNER)['result'], 'rejected')
        self.assertEqual(setting({'enabled': False}, OWNER), {'result': 'saved', 'enabled': False})
        after = self.read_config()['memory']
        for key in ('central_brain_verified_settings', 'central_brain_setup_generation', 'service_accounts'):
            self.assertEqual(previous[key], after[key])
        with patch.object(sys.modules['hermes_cli.profiles'], 'get_profile_dir',
                          lambda name: self.home if name == 'default' else self.home / 'profiles' / name):
            (self.home / 'profiles' / 'brain').mkdir(parents=True)
            shown = api.router.routes['/setup/activity'](OWNER)['delivery']
            self.assertRegex(shown['held'], r'^1 angehalten, Auto-Observe ist aus \(Profil default, seit ')
            self.assertEqual((shown['waiting'], shown['declined'], len(outbox.unsaved())), (1, [], 1))
            self.assertEqual(setting({'enabled': True}, OWNER), {'result': 'saved', 'enabled': True})
            self.assertIsNone(api.router.routes['/setup/activity'](OWNER)['delivery']['held'])
        self.assertEqual(outbox.flush('binding', {}.setdefault, 'board'), 1, 'It is still there')
        with patch.object(self.save_config, 'side_effect', lambda _: None):
            self.assertEqual(setting({'enabled': False}, OWNER)['result'], 'unknown')

    def test_setting_of_any_profile_is_only_read_and_nothing_is_guessed(self):
        self.seed()
        observing = self.dashboard().profile.observing
        other = self.home / 'profiles' / 'other'
        other.mkdir(parents=True)
        config = other / 'config.yaml'
        settings = self.read_config()
        self.assertEqual((observing(self.home), observing(other), list(other.iterdir())), (True, None, []))
        for value, expected in ((True, True), (False, False), ('false', None)):
            settings['memory']['central-brain']['features']['auto_observe'] = value
            config.write_text(json.dumps(settings), encoding='utf-8')
            self.assertIs(observing(other), expected)
        settings['memory']['central-brain']['features']['auto_observe'] = False
        settings['memory']['provider'] = 'another'
        for text in (json.dumps(settings), '{}', '[]', '{damaged'):
            config.write_text(text, encoding='utf-8')
            self.assertIsNone(observing(other))
        with patch.object(sys.modules['hermes_cli.config'], 'read_user_config_raw', side_effect=ConfigBackendUnavailable('fixture')):
            self.assertIsNone(observing(self.home))

    def test_opt_out_during_a_turn_reaches_the_filter_through_every_hook(self):
        from test_auto_observe import SUBSTANTIAL, candidate
        self.seed()
        plugin = self.plugin()
        steer = {'role': 'user', 'display_kind': 'steer', 'content': 'Bitte nichts davon speichern.'}
        messages = [{'role': 'user', 'content': SUBSTANTIAL, 'message_uid': 'first'}, steer]
        with patch.object(plugin.auto_observe, 'create_card'):
            brain = plugin.CentralBrain()
            brain.initialize('session', hermes_home=self.home, agent_context='primary')
            for name in ('post_llm_call', 'sync_turn', 'compressed'):
                with self.subTest(name=name):
                    plugin.auto_observe.pre_turn(session_id='session', conversation_history=messages[:1])
                    brain.on_turn_start(1, SUBSTANTIAL)
                    if name == 'compressed':
                        brain.on_pre_compress(messages)
                    if name == 'post_llm_call':
                        plugin.auto_observe.post_turn(None, session_id='session', user_message=SUBSTANTIAL, assistant_response=candidate(),
                                                      conversation_history=messages)
                    else:
                        brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session', messages=messages[:1] if name == 'compressed' else messages)
                    self.assertEqual(plugin.activity.snapshot(brain._activity_key)['writes'][0]['reason'], 'user_opt_out')
            stored = self.read_config()['memory']['central-brain']

            def left_out():
                """In the Desktop and in the terminal."""
                return (self.dashboard().router.routes['/setup/activity'](OWNER)['delivery']['left_out'], brain.get_status_config(stored)['left_out'])

            self.assertEqual(left_out(), (None, 'nothing'), 'What the user said about this reply is no doubt')
            again = {'role': 'user', 'content': SUBSTANTIAL, 'message_uid': 'second'}
            for count in (1, 2):  # The hook did not run, so nobody can tell to which reply it belongs.
                brain.on_turn_start(2, SUBSTANTIAL)
                brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session', messages=[*messages, again])
                line = f'{count} der letzten {3 + count} Einträge: unklar, zu welcher Antwort ein "nicht speichern" gehört. '
                self.assertEqual(left_out(), (line + 'Aus diesen Antworten wurde nichts übernommen.',) * 2)
            self.assertFalse(brain._collection.outbox.path.exists())
            plugin.auto_observe.pre_turn(session_id='session', conversation_history=[*messages, again])
            brain.on_turn_start(3, SUBSTANTIAL)
            brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session', messages=[*messages, again])
            self.assertEqual(len(brain._collection.outbox.unsaved()), 1, 'It was said about the turn before')
            (self.home / 'central-brain' / 'activity.json').write_text('{', encoding='utf-8')
            self.assertEqual(left_out(), ('unbekannt, die letzten Einträge sind nicht lesbar',) * 2, 'Unreadable is not zero')

    def contended_enqueue(self, lock_name, *, release_early):
        from test_auto_observe import SUBSTANTIAL, candidate

        self.seed()
        plugin = self.plugin()
        brain = plugin.CentralBrain()
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        config = sys.modules['hermes_cli.config']
        file_lock = Lock()
        native_lock = sys.modules['hermes_cli.auth']._file_lock

        @contextmanager
        def timed_file_lock(_path, _holder, timeout, message):
            if not file_lock.acquire(timeout=timeout):
                raise TimeoutError(message)
            try:
                yield
            finally:
                file_lock.release()

        native_lock.side_effect = timed_file_lock
        lock = config._CONFIG_LOCK if lock_name == 'process' else file_lock
        with ThreadPoolExecutor(max_workers=1) as pool:
            with lock:
                started = monotonic()
                turn = pool.submit(brain.sync_turn, SUBSTANTIAL, candidate(), session_id='session')
                if release_early:
                    with self.assertRaises(TimeoutError):
                        turn.result(timeout=0.15)
                else:
                    turn.result(timeout=1.75)
                    self.assertGreaterEqual(monotonic() - started, 0.95)
            turn.result(timeout=1.75)

        if not release_early and lock_name == 'process':
            native_lock.assert_not_called()
        else:
            native_lock.assert_called_once()
        outbox = brain._collection.outbox
        self.assertEqual(outbox.path.exists(), release_early)
        if release_early:
            self.assertTrue(outbox.queued(brain._collection._scope(self.home / 'board.db')))
        return plugin.activity.snapshot(brain._activity_key)['writes']

    def test_bounded_config_lock_shares_the_host_write_lock_holder(self):
        from central_brain.profile_setup import config_edit_lock

        native_lock = sys.modules['hermes_cli.auth']._file_lock
        holders = sys.modules['hermes_cli.config_backend']._WRITE_LOCK_HOLDERS
        with config_edit_lock(timeout=0.5):
            pass
        lock_path = self.path.with_suffix('.lock')
        holder = holders[str(lock_path.resolve())]
        native_lock.assert_called_once_with(lock_path, holder, 0.5, 'config_lock_busy')
        with config_edit_lock(timeout=0.5):
            pass
        self.assertIs(native_lock.call_args.args[1], holder)

    def test_bounded_config_lock_takes_the_file_lock_without_host_holders(self):
        from central_brain.profile_setup import config_edit_lock

        native_lock = sys.modules['hermes_cli.auth']._file_lock
        with (patch.dict(sys.modules, {'hermes_cli.config_backend': module('hermes_cli.config_backend')}),
              config_edit_lock(timeout=0.5)):
            pass
        path, holder, timeout, message = native_lock.call_args.args
        self.assertEqual((path, timeout, message), (self.path.with_suffix('.lock'), 0.5, 'config_lock_busy'))
        self.assertEqual(getattr(holder, 'depth', 0), 0)
        self.assertFalse(sys.modules['hermes_cli.config_backend']._WRITE_LOCK_HOLDERS)

    def test_collection_queues_when_contended_config_process_lock_is_released_in_time(self):
        self.assertEqual(self.contended_enqueue('process', release_early=True), [])

    def test_collection_queues_when_contended_config_file_lock_is_released_in_time(self):
        self.assertEqual(self.contended_enqueue('file', release_early=True), [])

    def test_collection_skips_when_contended_config_process_lock_outlasts_timeout(self):
        write, = self.contended_enqueue('process', release_early=False)
        self.assertEqual((write['result'], write['reason']), ('skipped', 'outbox_unavailable'))

    def test_collection_skips_when_contended_config_file_lock_outlasts_timeout(self):
        write, = self.contended_enqueue('file', release_early=False)
        self.assertEqual((write['result'], write['reason']), ('skipped', 'outbox_unavailable'))

    def test_collection_binding_and_both_boundary_callbacks(self):
        from test_auto_observe import SUBSTANTIAL, candidate
        plugin = self.plugin()
        brain = plugin.CentralBrain()
        brain.on_pre_compress([])
        self.seed()
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        self.assertIn('[obs]', brain.system_prompt_block())
        brain.on_turn_start(1, SUBSTANTIAL, author_is_bot=True)
        brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session', turn_author={'is_bot': True})
        self.assertFalse(brain._collection.outbox.path.exists())
        with patch.object(brain._collection, 'flush') as flush:
            brain.on_pre_compress([])
            brain.on_session_end([])
            self.assertEqual([call.args for call in flush.call_args_list], [(), ()])
        self.home_call.return_value = self.home / 'different'
        self.assertFalse(brain._collect_enabled())
        with patch.object(brain._collection, 'flush') as flush:
            brain.on_session_end([])
            flush.assert_not_called()
        self.home_call.return_value = self.home
        with patch.object(plugin, 'configured', side_effect=plugin.SetupError('fixture')) as read:
            self.assertFalse(brain._collect_enabled())
            read.assert_called_once_with()
        with patch.object(plugin, 'configured', return_value=(brain.config, 'older-generation')):
            self.assertFalse(brain._collect_enabled())
        changed = replace(brain.config, target=replace(brain.config.target, space_id='21'))
        with patch.object(plugin, 'configured', return_value=(changed, brain._generation)):
            self.assertFalse(brain._collect_enabled())

    def test_board_dispatcher_turns_are_collected_in_the_default_profile_only(self):
        from test_auto_observe import candidate
        card = SimpleNamespace(assignee='default', title='Fixture', idempotency_key=None)
        handoff = SimpleNamespace(assignee='default', title='Fixture', idempotency_key='central-brain:obs:x')
        kanban = {'id': 'kanban:dispatcher', 'name': 'Kanban dispatcher', 'is_bot': True}
        self.seed()
        plugin = self.plugin()
        handoff.idempotency_key = plugin.auto_observe.KEY_PREFIX + 'x'
        prompt = 'work kanban task t_fixture'
        for name, author, profile, env, task, expected in (
            ('default worker', kanban, 'default', 't_fixture', card, True),
            ('other profile', kanban, 'claude-engineering', 't_fixture', card, False),
            ('hand-off card', kanban, 'default', 't_fixture', handoff, False),
            ('claimed id outside a worker', kanban, 'default', '', card, False),
            ('another bot in a worker', {'id': 'bot:peer', 'name': 'Peer', 'is_bot': True}, 'default', 't_fixture', card, False),
            ('bot without id', {'is_bot': True}, 'default', 't_fixture', card, False),
            ('person', {'id': 'someone', 'name': 'Someone', 'is_bot': False}, 'claude-engineering', '', card, True),
        ):
            for hook in ('post_turn', 'sync_turn'):
                with (self.subTest(name=name, hook=hook),
                      patch.dict('os.environ', {'HERMES_KANBAN_TASK': env}),
                      patch.object(sys.modules['hermes_cli.profiles'], 'current_profile_name', return_value=profile),
                      patch.object(plugin.auto_observe, 'current_task', return_value=task),
                      # Run background drains inline: one still running would leave the session-end flush to the next start.
                      patch.object(plugin, 'spawn_context_thread', side_effect=lambda target, *, name: SimpleNamespace(start=target)),
                      patch.object(plugin.auto_observe, 'create_card') as create):
                    brain = plugin.CentralBrain()
                    session = f'{name} {hook}'
                    brain.initialize(session, hermes_home=self.home, agent_context='primary')
                    brain.on_turn_start(1, prompt, author_id=author.get('id'), author_is_bot=author['is_bot'])
                    if hook == 'post_turn':
                        plugin.auto_observe.post_turn(None, session_id=session, user_message=prompt,
                                                      assistant_response=candidate())
                    else:
                        brain.sync_turn(prompt, candidate(), session_id=session, turn_author=author)
                    brain.on_session_end([])
                    self.assertEqual(create.call_count, int(expected))

    def test_status_text_does_not_call_an_unproven_or_failing_connection_working(self):
        self.seed()
        plugin = self.plugin()
        stored = self.read_config()['memory']['central-brain']
        failure = {'time': '2026-12-22T00:00:00Z', 'reason': 'incomplete_search'}
        for state, text in (('ok', 'working'), ('unproven', 'not proven yet'), ('unknown', 'status unavailable'),
                            ('failing', 'failing, some observations are not saved yet')):
            stuck = [{'card': card, 'findings': 1, 'reason': 'card_closed', 'since': failure['time']} for card in ('t_1', 't_2')
                     if state == 'failing']
            refused = [{'card': 't_3', 'reason': 'declined_not_durable', 'time': failure['time']}] if state == 'failing' else []
            with self.subTest(state=state), patch.object(plugin.watch, 'status', return_value={
                    'state': state, 'waiting': 3, 'last_success': None, 'last_failure': failure, 'overdue': stuck, 'declined': refused,
                    'held': '2 angehalten' if state == 'failing' else None, 'left_out': None,
                    'old': '4 ohne Ergebnis' if state == 'failing' else None}):
                shown = plugin.CentralBrain().get_status_config(stored)
                self.assertEqual((shown['overdue'], shown['declined']), ('t_1 (card_closed), t_2 (card_closed)', 't_3 (declined_not_durable)')
                                 if state == 'failing' else ('none known', 'none known'))
                self.assertEqual((shown['old_handoffs'], shown['on_hold']),
                                 ('4 ohne Ergebnis', '2 angehalten') if state == 'failing' else ('none open', 'nothing'))
                self.assertEqual((shown['saving'], shown['observations_waiting'], shown['last_saved'], shown['last_save_error']),
                                 (text, 3, 'nothing recorded yet', '2026-12-22T00:00:00Z (incomplete_search)'))

    def test_board_dispatcher_turn_causes_no_extra_model_call_recall_or_mirror(self):
        self.seed()
        plugin = self.plugin()
        ask = Mock(return_value='[obs: none - fixture]')
        with (patch.dict('os.environ', {'HERMES_KANBAN_TASK': 't_fixture'}),
              patch.object(sys.modules['hermes_cli.profiles'], 'current_profile_name', return_value='default'),
              patch.object(plugin.auto_observe, 'current_task', return_value=SimpleNamespace(
                  assignee='default', title='Fixture', idempotency_key=None))):
            brain = plugin.CentralBrain()
            brain.initialize('session', hermes_home=self.home, agent_context='primary')
            with patch.object(brain._recall, 'start') as recall:
                brain.on_turn_start(1, 'Please check the card and report.', author_id='kanban:dispatcher', author_is_bot=True)
            recall.assert_called_once_with('Please check the card and report.', bot=True)
            self.assertFalse(brain._mirror_turn)
            plugin.auto_observe.post_turn(ask, session_id='session', user_message='Please check the card and report.',
                                          assistant_response='Done.', side_question_token='lease')
            ask.assert_not_called()

    def test_pending_outbox_retries_at_initialize_and_next_eligible_turn(self):
        from test_auto_observe import SUBSTANTIAL, candidate

        def run_inline(target, *, name):
            return SimpleNamespace(start=target)

        self.seed()
        plugin = self.plugin()
        with patch.object(plugin, 'spawn_context_thread', side_effect=run_inline), \
                patch.object(plugin.auto_observe, 'create_card', side_effect=OSError('board busy')) as create:
            original = plugin.CentralBrain()
            original.initialize('original', hermes_home=self.home, agent_context='primary')
            original.sync_turn(SUBSTANTIAL, candidate(), session_id='original')
            resumed = plugin.CentralBrain()
            resumed.initialize('new', hermes_home=self.home, agent_context='primary')
            create.assert_called_once()
            key = create.call_args.args[0]

            create.side_effect = None
            resumed.on_turn_start(1, SUBSTANTIAL, author_is_bot=True)
            create.assert_called_once()
            resumed.on_turn_start(2, SUBSTANTIAL)
            self.assertEqual(create.call_count, 2)
            self.assertEqual(create.call_args.args[0], key)
            resumed.on_turn_start(3, SUBSTANTIAL)
            self.assertEqual(create.call_count, 2)

    def test_collection_recovers_after_board_read_failure(self):
        from test_auto_observe import SUBSTANTIAL, candidate
        self.seed()
        plugin = self.plugin()
        brain = plugin.CentralBrain()
        with patch.dict('os.environ', {'HERMES_KANBAN_TASK': 't_fixture'}), \
                patch.object(plugin.auto_observe, 'current_task', return_value=SimpleNamespace(
                    assignee='source', title='Fixture', idempotency_key=None)) as task, \
                patch.object(plugin.auto_observe, 'create_card') as create:
            brain.initialize('session', hermes_home=self.home, agent_context='primary')
            brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session')
            task.side_effect = sqlite3.OperationalError('database is locked')
            brain.on_pre_compress([])
            create.assert_not_called()
            self.assertEqual(plugin.activity.snapshot(brain._activity_key)['writes'][0]['reason'], 'handoff_deferred')
            task.side_effect = None
            brain.on_session_end([])
            create.assert_called_once()
            self.assertEqual(create.call_args.kwargs['board'], self.home / 'board.db')

    def test_collection_rechecks_consent_after_native_board_lock(self):
        from test_auto_observe import SUBSTANTIAL, candidate

        self.seed()
        plugin = self.plugin()
        brain = plugin.CentralBrain()
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session')
        ready = Mock()

        def after_board_lock(key, body, *, board, permit):
            current = self.read_config()
            current['memory']['central-brain']['features']['auto_observe'] = False
            self.save_config(current)
            with permit():
                ready(key, body)

        with patch.object(plugin.auto_observe, 'create_card', side_effect=after_board_lock) as adapter:
            brain.on_session_end([])
        adapter.assert_called_once()
        ready.assert_not_called()
        self.assertTrue(brain._collection.outbox.queued(brain._collection._scope(self.home / 'board.db')))

    def test_auto_observe_profile_and_config_errors_do_not_interrupt_user_hooks(self):
        from test_auto_observe import SUBSTANTIAL, candidate

        self.seed()
        plugin = self.plugin()
        brain = plugin.CentralBrain()
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session')
        for owner, name in ((sys.modules['hermes_cli.profiles'], 'current_profile_name'),
                            (plugin, 'configured')):
            with self.subTest(failure=name), patch.object(owner, name, side_effect=RuntimeError('private payload')):
                with self.assertLogs(level='WARNING') as logs:
                    self.assertNotIn('[obs]', brain.system_prompt_block())
                    brain.on_turn_start(1, SUBSTANTIAL)
                    brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session')
                    self.assertEqual(brain.on_pre_compress([]), '')
                    self.assertIsNone(brain.on_session_end([]))
                self.assertNotIn('private payload', str(logs.output))
        with patch.object(plugin, 'get_hermes_home', side_effect=RuntimeError('private home')):
            with self.assertLogs(plugin.auto_observe.__name__, 'WARNING') as logs:
                self.assertEqual(brain.on_pre_compress([]), '')
            self.assertNotIn('private home', str(logs.output))

    def test_ineligible_boundaries_do_not_touch_pending_briefs_or_activity(self):
        from test_auto_observe import SUBSTANTIAL, candidate
        self.seed()
        plugin = self.plugin()
        primary = plugin.CentralBrain()
        with patch.dict('os.environ', {'HERMES_KANBAN_TASK': ''}), \
                patch('hermes_cli.profiles.current_profile_name', return_value='source') as profile, \
                patch.object(plugin.auto_observe, 'current_task') as task, \
                patch.object(plugin.auto_observe, 'create_card') as create:
            primary.initialize('source', hermes_home=self.home, agent_context='primary')
            primary.sync_turn(SUBSTANTIAL, candidate(), session_id='source')
            primary.on_pre_compress([])
            primary.sync_turn(SUBSTANTIAL, candidate(), session_id='next')
            last = plugin.activity.snapshot(primary._activity_key)['writes']
            self.assertEqual(last[0]['reason'], 'kanban_created')
            config = self.read_config()
            config['memory']['central-brain']['features']['auto_observe'] = False
            self.save_config(config)
            for context in ('subagent', 'cron'):
                with self.subTest(context=context):
                    other = plugin.CentralBrain()
                    other.initialize(context, hermes_home=self.home, agent_context=context)
                    other.on_pre_compress([])
                    self.assertEqual(plugin.activity.snapshot(primary._activity_key)['writes'], last)
            profile.return_value = 'brain'
            primary.on_session_end([])
            profile.return_value = 'source'
            task.return_value = SimpleNamespace(assignee='other', title=plugin.auto_observe.TITLE, idempotency_key=None)
            with patch.dict('os.environ', {'HERMES_KANBAN_TASK': 't_handoff'}):
                primary.on_pre_compress([])
            self.assertEqual(plugin.activity.snapshot(primary._activity_key)['writes'], last)
            create.assert_called_once()
            config['memory']['central-brain']['features']['auto_observe'] = True
            self.save_config(config)
            primary.on_session_end([])
            self.assertEqual(create.call_count, 2)

    def test_new_generation_drains_same_binding_abandoned_session(self):
        from test_auto_observe import SUBSTANTIAL, candidate
        self.seed()
        plugin = self.plugin()
        previous = plugin.CentralBrain()
        with patch.dict('os.environ', {'HERMES_KANBAN_TASK': ''}), \
                patch.object(plugin.auto_observe, 'create_card') as create:
            previous.initialize('abandoned', hermes_home=self.home, agent_context='primary')
            previous.sync_turn(SUBSTANTIAL, candidate(), session_id='abandoned')
            self.seed(central_brain_setup_generation='b' * 32)
            fresh = plugin.CentralBrain()
            # Let the stale provider observe the queue before the fresh worker runs.
            fresh.initialize('next-session', hermes_home=self.home, agent_context='primary')
            drain = self.spawn.call_args.args[0]
            previous.on_session_end([])
            create.assert_not_called()
            mirror = plugin.activity.read_mirror(self.home, fresh._activity_key)
            self.assertEqual(mirror['writes'][0]['reason'], 'handoff_deferred')
            fresh.on_pre_compress([])
            create.assert_not_called()
            drain()
            fresh.on_session_end([])
            create.assert_called_once()
            self.assertEqual(plugin.activity.snapshot(fresh._activity_key)['writes'][0]['reason'], 'kanban_created')

    def test_neither_an_unreadable_config_nor_switching_off_drops_a_pending_brief(self):
        from test_auto_observe import SUBSTANTIAL, candidate
        self.seed()
        plugin = self.plugin()
        brain = plugin.CentralBrain()
        with patch.dict('os.environ', {'HERMES_KANBAN_TASK': ''}), \
                patch.object(plugin.auto_observe, 'create_card') as create:
            brain.initialize('session', hermes_home=self.home, agent_context='primary')
            brain.sync_turn(SUBSTANTIAL, candidate(), session_id='session')
            with patch('hermes_cli.config.load_config', side_effect=ConfigBackendUnavailable('fixture')):
                brain.on_pre_compress([])
            mirror = plugin.activity.read_mirror(self.home, brain._activity_key)
            self.assertEqual(mirror['writes'][0]['reason'], 'handoff_deferred')
            with closing(sqlite3.connect(brain._collection.outbox.path)) as db:
                self.assertEqual(db.execute('SELECT count(payload) FROM packages').fetchone(), (1,))
            config = self.read_config()
            config['memory']['central-brain']['features']['auto_observe'] = False
            self.save_config(config)
            brain.on_session_end([])
            with closing(sqlite3.connect(brain._collection.outbox.path)) as db:
                self.assertEqual(db.execute('SELECT count(payload) FROM packages').fetchone(), (1,))
            create.assert_not_called()
            config['memory']['central-brain']['features']['auto_observe'] = True
            self.save_config(config)
            brain.on_session_end([])
            create.assert_called_once()

    def test_overview_is_read_only_and_counts_labeled_pages_and_the_whole_space(self):
        self.seed()
        api = self.dashboard()

        def read(name, params, request_id):
            if name.endswith('__GET_CURRENT_USER'):
                data = json.loads(user(CFG.target.binding.account_id, CFG.target.site))['response']['data']
                return reply(data | {'displayName': 'Fixture Reader'}, alias=params.get('connector_alias'))
            if name.endswith('__CQL_SEARCH'):
                self.assertEqual(params['limit'], '1')
                totals = {'type = page AND space = "TEST" AND label = "cb-managed"': 15,
                          'type = page AND space = "TEST" AND label = "type-observation"': 0,
                          'type = page AND space = "TEST"': 9001}
                total = totals[params['cql']]
                rows = [{'content': {'id': '42', 'space': SPACE, 'type': 'page', 'status': 'current'}}] if total else []
                links = {'base': CFG.target.site}
                if total:
                    links['next'] = '/rest/api/search?cursor=fixture'
                return reply({'totalSize': total, 'results': rows, 'size': len(rows),
                              'start': 0, '_links': links}, alias=params.get('connector_alias'))
            return self.connector(name, params, request_id)

        self.dispatch.side_effect = read
        result = api.router.routes['/setup/overview'](OWNER)
        self.assertEqual(result['connection'], 'connected')
        self.assertEqual(result['account'], {'name': 'Fixture Reader', 'type': 'Service account'})
        self.assertTrue(result['features']['auto_write'])
        self.assertIsNone(result['auto_write_block_reason'])
        self.assertEqual(result['space'], {'name': SPACE['name'], 'key': SPACE['key'],
                                           'url': CFG.target.site + '/wiki/spaces/TEST'})
        self.assertEqual((result['managed_pages'], result['observations']), ({'total': 15}, {'total': 0}))
        self.assertEqual(result['space_pages'], {'total': 9001})
        self.assertNotIn('account_id', json.dumps(result))
        self.save_config.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [self.path])

    def test_retired_connector_requires_new_setup_without_altering_the_profile(self):
        for version in (2, 3):
            with self.subTest(version=version):
                values = CFG.to_dict()
                values['schema_version'] = version
                values['target']['binding'] = {'alias': 'fixture', 'account_id': 'publisher', 'site': SERVICE.site}
                if version == 3:
                    values['target']['binding']['transport'] = 'connector'
                self.save_config({'memory': {'provider': 'central-brain', 'central-brain': values,
                                             'central_brain_setup_generation': 'a' * 32}})
                before = self.path.read_bytes()
                api = self.dashboard()
                self.assertEqual(api.status(OWNER)['reason'], 'legacy_connector_removed')
                with self.assertRaisesRegex(ValueError, '^legacy_connector_removed$'):
                    api.profile.configured()
                self.assertEqual(api.select_account({'transport': 'connector'}, OWNER)['reason'],
                                 'invalid_connection_transport')
                self.assertEqual(self.path.read_bytes(), before)
                self.dispatch.assert_not_called()

    def test_retired_connector_with_bad_site_can_restart_terminal_setup(self):
        self.seed()
        settings = self.read_config()
        settings['memory']['central-brain']['target']['binding'] = {'transport': 'connector', 'site': 'bad-site'}
        self.save_config(settings)
        api = self.dashboard()
        self.assertEqual(api.status(OWNER)['site_input'], '')
        plugin = self.plugin()
        before = self.path.read_bytes()
        answers = ['', SERVICE.site, '1', 'no', 'no', 'CHECK', 'cancel']
        with patch('builtins.input', side_effect=answers), redirect_stdout(StringIO()) as report:
            plugin.CentralBrain().post_setup(str(self.home), {})
        self.assertIn('The legacy connector was removed. Choose a provisioned service account.', report.getvalue())
        self.assertEqual(self.path.read_bytes(), before)

    def test_status_uses_saved_identity_and_exposes_only_verified_display_name(self):
        self.seed()
        settings = self.read_config()
        original = self.dispatch.side_effect
        settings['memory']['service_accounts']['claude'] = {'account_id': 'other', 'credentials_file': 'other-file'}
        self.save_config(settings)
        api = self.dashboard()
        status = api.status(OWNER)
        self.assertEqual(status['identities'], ['codex', 'claude'])
        self.assertEqual(status['identity_input'], 'codex')
        for display_name, expected in [(' Fixture Account ', 'Fixture Account'), (' publisher ', ''), (None, '')]:
            def wire(op, params, request_id):
                if op.endswith('__GET_CURRENT_USER'):
                    return reply({'type': 'known', 'accountId': SERVICE.account_id, 'displayName': display_name})
                return original(op, params, request_id)
            self.dispatch.side_effect = wire
            status = api.select_account(SELECTION, OWNER)
            self.assertEqual(status['account_name'], expected)
            self.assertNotIn(SERVICE.account_id, json.dumps(status))
        self.save_config({'memory': {'service_accounts': settings['memory']['service_accounts']}})
        self.assertEqual(api.status(OWNER)['identity_input'], '')

    def test_dashboard_retries_a_failed_space_listing_without_saving(self):
        self.seed()
        api = self.dashboard()
        token = api.select_account(SELECTION, OWNER)['draft']
        with patch.object(api.setup, 'discover_spaces', side_effect=OSError('private detail')):
            error = api.spaces(token, OWNER)
        self.assertEqual(error['stage'], 'space')
        self.assertNotIn('private detail', error['message'])
        self.assertEqual(api.spaces(token, OWNER)['spaces'][0]['name'], SPACE['name'])
        self.save_config.assert_not_called()

    def test_overview_shows_auto_write_off_without_a_block_warning(self):
        read_only = replace(CFG, features=replace(CFG.features, recall=True, auto_write=False),
                            target=replace(CFG.target, nodes={}), writer=None)
        self.seed(**{'central-brain': read_only.to_dict()})
        result = self.dashboard().overview(OWNER)
        self.assertEqual(result['connection'], 'connected')
        self.assertFalse(result['features']['auto_write'])
        self.assertIsNone(result['auto_write_block_reason'])

    def test_mirror_opt_in_is_read_from_saved_profile_and_gates_callback(self):
        read_only = replace(CFG, features=replace(CFG.features, auto_write=False),
                            writer=None, target=replace(CFG.target, nodes={}))
        for config, opt_in, expected in ((CFG, {}, False), (CFG, {'central_brain_mirror_opt_in': False}, False),
                                         (CFG, {'central_brain_mirror_opt_in': 'true'}, False),
                                         (CFG, {'central_brain_mirror_opt_in': True}, True),
                                         (read_only, {'central_brain_mirror_opt_in': True}, True)):
            with self.subTest(auto_write=config.write_enabled, opt_in=opt_in):
                self.seed(**{'central-brain': config.to_dict(), **opt_in})
                result = self.dashboard().overview(OWNER)
                self.assertIs(result['features'].get('memory_mirror_opt_in'), expected)
                brain = self.plugin().CentralBrain(writer_complete=model(FOUND))
                brain.initialize('session', hermes_home=self.home, agent_context='primary')
                brain.on_turn_start(1, 'Synthetic fixture turn')
                self.spawn.reset_mock()
                brain.on_memory_write('add', 'memory', BRIEF, metadata=FOREGROUND_MEMORY)
                self.assertEqual(self.spawn.call_count, int(expected and config.write_enabled))
                brain.shutdown()

    def test_mirror_revoked_after_enqueue_never_contacts_confluence(self):
        self.seed(central_brain_mirror_opt_in=True)
        brain = self.plugin().CentralBrain(writer_complete=model(FOUND))
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        brain.on_turn_start(1, 'Synthetic fixture turn')
        brain.on_memory_write('add', 'memory', BRIEF, metadata=FOREGROUND_MEMORY)
        self.spawn.assert_called_once()
        self.seed(central_brain_mirror_opt_in=False)
        self.spawn.call_args.args[0]()
        self.dispatch.assert_not_called()

    def test_memory_mirror_opt_in_fails_closed_without_readable_profile_memory(self):
        opt_in = self.dashboard().profile.memory_mirror_opt_in
        self.assertFalse(opt_in())
        self.load_config.side_effect = OSError('fixture')
        self.assertFalse(opt_in())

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
                self.assertEqual(result['features'], {'recall': CFG.features.recall, 'auto_write': True,
                                                      'auto_observe': True, 'memory_mirror_opt_in': False})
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
        self.seed()
        binding = CFG.target.binding
        alias = 'fixture'
        for account, reason in [('different-fixture-account', 'connection_binding_mismatch'),
                                (CFG.target.binding.account_id, 'Confluence space binding mismatch')]:
            def read(name, params, _request_id):
                if name.endswith('__GET_CURRENT_USER'):
                    return reply({'type': 'known', 'accountId': account, 'displayName': 'Fixture',
                                  '_links': {'base': CFG.target.site}}, alias=alias)
                self.assertTrue(name.endswith('__GET_SPACE_BY_ID'), name)
                return reply(SPACE | {'key': 'OTHER', '_links': {'base': CFG.target.site}}, alias=alias)

            self.dispatch.side_effect = read
            with self.subTest(reason=reason):
                result = api.overview(OWNER)
                self.assertEqual(result['reason'], reason)
                self.assertEqual(result['space_pages'], {'reason': 'connection_not_verified'})

    def test_overview_checks_the_reported_binding_before_using_the_account_name(self):
        self.seed()
        api = self.dashboard()
        binding = api.profile.configured()[0].target.binding
        with patch.object(api.ServiceConfluence, 'account_info', return_value=(replace(binding, cloud_id='other'), 'Other')):
            result = api.overview(OWNER)
        self.assertEqual(result['reason'], 'connection_binding_mismatch')
        self.assertEqual(result['account']['name'], '')
        self.assertNotIn('verified_identity', result)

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
        self.seed()
        api = self.dashboard()
        clock = [100.0]

        def read(name, params, request_id):
            if name.endswith('__GET_CURRENT_USER'):
                binding = CFG.target.binding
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
             patch.object(api.ServiceConfluence, 'budget', return_value=nullcontext()), \
             patch.object(api, '_overview_count_capacity', 6):
            self.assertEqual(reads().count('CQL_SEARCH'), 3)
            clock[0] += 59
            self.assertEqual(reads(), ['GET_CURRENT_USER', 'GET_CURRENT_USER', 'GET_SPACE_BY_ID'])
            self.assertEqual(reads(api.DraftOwner('interactive', 'fixture', user_id='other')).count('CQL_SEARCH'), 3)
            clock[0] += 1
            self.assertEqual(reads().count('CQL_SEARCH'), 3)
            self.seed(central_brain_setup_generation='b' * 32)
            self.assertEqual(reads().count('CQL_SEARCH'), 3)

    def service_wire(self, profile, *, alias='fixture', account=SERVICE.account_id):
        contract = sys.modules[profile.__package__ + '.service_transport']
        self.enterContext(patch.object(profile, 'https_request', service_fixture(self.dispatch, contract.PUBLISH_SCOPES,
                                                                                 contract.WireError, alias=alias, account=account)))
        self.enterContext(patch.object(profile.CredentialFile, 'stat', return_value=0))
        self.enterContext(patch.object(profile.CredentialFile, 'read', return_value=SimpleNamespace(client='fixture', secret='fixture')))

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
        legacy = CFG.to_dict() | {'schema_version': 2}
        self.save_config({'memory': {'provider': 'central-brain', 'central-brain': legacy}})
        plugin = self.plugin()
        provider = plugin.CentralBrain(writer_complete=Mock())
        self.assertFalse(provider.is_available())
        with self.assertRaisesRegex(ValueError, '^legacy_connector_removed$'):
            provider.initialize('session', hermes_home=self.home, agent_context='primary')
        provider.on_turn_start(1, 'Work brief: investigate parser migration')
        provider.on_memory_write('add', 'memory', BRIEF, {'session_id': 'session', 'write_origin': 'assistant_tool',
                                                         'execution_context': 'foreground'})
        provider.sync_turn('Work brief: investigate parser migration', 'Central Brain observation: ' + BRIEF,
                           session_id='session')
        self.spawn.assert_not_called()
        self.dispatch.assert_not_called()
        self.assertEqual(provider.get_status_config(legacy)['connection'], 'legacy_connector_removed')
        self.assertEqual(self.dashboard().status(OWNER)['reason'], 'legacy_connector_removed')
        provider.on_turn_start(2, 'Work brief: investigate parser migration')
        self.assertEqual(provider.prefetch('Work brief: investigate parser migration', session_id='session'), '')
        self.dispatch.assert_not_called()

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
        legacy = replace(CFG, writer=None, features=replace(CFG.features, auto_write=False),
                         target=replace(CFG.target, nodes={}))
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

    def test_terminal_can_keep_saved_service_site_and_rejects_an_unprovisioned_identity(self):
        plugin = self.plugin()
        self.seed()
        for answers, reason in ((['unsupported', ''], 'service_account_unprovisioned'),
                                (['', '', '', 'no', 'no', 'CHECK', 'APPLY'], 'Saved.')):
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
            ctx = SimpleNamespace(register_auxiliary_task=Mock(), register_memory_provider=Mock(),
                                  register_hook=Mock(), register_tool=Mock())
            if direct:
                vars(ctx)['llm'] = llm
            plugin.register(ctx)
            provider, = ctx.register_memory_provider.call_args.args
            self.assertIsInstance(provider, plugin.CentralBrain)
            self.assertEqual(provider._writer_complete(messages=[]), 'text')
            self.assertEqual(llm.complete.call_args.kwargs['task'], plugin.WRITER_TASK)
            self.assertEqual(ctx.register_auxiliary_task.call_count, 2)
            declared, = [line for line in (ROOT / 'plugin.yaml').read_text(encoding='utf-8').splitlines() if line.startswith('provides_hooks:')]
            self.assertEqual(declared, f'provides_hooks: [{", ".join(call.args[0] for call in ctx.register_hook.call_args_list)}]')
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
        for error, level, diagnostic, result, reason in (
            (sys.modules[package + 'search'].SearchFailure('timeout'), 'WARNING', 'writer_unavailable: timeout',
             'failed', 'related_search_unavailable'),
            (sys.modules[package + 'observation_writer'].ObservationError('privacy_skip'), 'INFO', 'privacy_skip',
             'skipped', 'privacy_skip'),
        ):
            with (self.subTest(diagnostic=diagnostic), patch.object(plugin, '_observe', side_effect=error),
                  self.assertLogs(plugin.logger, level) as logs):
                brain = plugin.CentralBrain()
                brain.initialize('fixture-session', hermes_home=self.home, agent_context='primary')
                brain._writer_slots.acquire()
                brain._run_writer(brain.config, brain.scope, 'fixture-session', None, BRIEF, 'observed', None)
            record, = logs.records
            self.assertEqual((record.levelname, record.getMessage(), record.exc_info),
                             (level, 'Central Brain observation: ' + diagnostic, None))
            write = plugin.activity.snapshot(brain._activity_key)['writes'][0]
            self.assertEqual((write['source'], write['result'], write['reason']), ('observation', result, reason))

    def test_memory_mirror_reports_incomplete_managed_search_before_ranking(self):
        self.seed(central_brain_mirror_opt_in=True)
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
            prior = 'The fixture value is sk-' + 'Ab3' * 12 + '.'
            brain.on_memory_write('replace', 'memory', brief,
                                  metadata=FOREGROUND_MEMORY | {'previous_content': prior})
            brain.sync_turn('Work brief: investigate parser migration', 'Central Brain observation: ' + brief,
                            session_id='session')
        self.assertEqual([(record.levelname, record.getMessage()) for record in logs.records], [
            ('INFO', 'Central Brain memory mirror: privacy_skip'), ('INFO', 'Central Brain memory mirror: privacy_skip'),
            ('INFO', 'Central Brain observation: privacy_skip'),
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
        self.seed(central_brain_mirror_opt_in=True, **{'central-brain': enabled.to_dict(), 'service_accounts': entries})
        plugin = self.plugin()
        self.service_wire(sys.modules[plugin.__package__ + '.central_brain.profile_setup'],
                          alias='example', account=api.binding.account_id)
        self.enterContext(patch.object(plugin, '_search_adapter', return_value=searching()))
        brain = plugin.CentralBrain(writer_complete=model(FOUND))
        brain.initialize('session', hermes_home=self.home, agent_context='primary')
        return api, brain

    def test_memory_callback_only_admits_primary_foreground_memory_in_active_non_bot_turn(self):
        self.seed(central_brain_mirror_opt_in=True)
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
        self.seed(central_brain_mirror_opt_in=True)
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
        self.seed(central_brain_mirror_opt_in=True)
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
        self.assertEqual({args['connector_alias'] for args in mutations}, {'example'})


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
        answers = ['codex', SERVICE.site, '1', 'yes', 'yes', 'ranker', 'ranking', 'writer', 'writing',
                   '', '', '', '', '', '30', 'CHECK', 'APPLY']
        with patch('builtins.input', side_effect=answers), redirect_stdout(StringIO()) as report:
            brain.post_setup(str(self.home), {})
        self.assertIn('Saved.', report.getvalue())
        self.assertEqual(plugin.configured()[0].target.nodes, {'Operations': '30'})
        self.assertFalse(any('__CREATE_PAGE' in call.args[0] for call in self.dispatch.call_args_list))

    def test_terminal_stops_before_apply_when_check_or_consent_is_missing(self):
        from central_brain.profile_setup import profile_client, revision
        from central_brain.setup_service import Setup
        from central_brain.wizard_v2 import terminal_setup

        self.seed()
        self.service_wire(sys.modules[profile_client.__module__])

        for answers, message in ((['codex', SERVICE.site, '1', '', '', 'cancel'], 'Setup cancelled'),
                                 (['codex', SERVICE.site, '1', '', '', 'CHECK', 'cancel'], 'Setup cancelled'),
                                 (['codex', SERVICE.site, '1', 'maybe'], 'Setup could not verify'),
                                 (['codex', SERVICE.site, '99'], 'Setup could not verify'),
                                 (EOFError, 'Setup cancelled')):
            with self.subTest(answers=answers):
                persist, say = Mock(), Mock()
                terminal_setup(Setup(revision, persist), profile_client, str(self.home),
                               ask=Mock(side_effect=answers), say=say)
                self.assertIn(message, say.call_args.args[0])
                persist.assert_not_called()

    def test_terminal_reports_disconnected_empty_rejected_and_uncertain_results(self):
        from central_brain.profile_setup import profile_client, revision
        from central_brain.setup_service import Setup
        from central_brain.wizard_v2 import terminal_setup

        self.seed()
        self.service_wire(sys.modules[profile_client.__module__])

        for outcome, expected in (('rejected', 'Not saved.'), ('unknown', 'Save could not be confirmed.')):
            say = Mock()
            terminal_setup(Setup(revision, Mock(return_value=outcome)), profile_client, str(self.home),
                           ask=Mock(side_effect=['codex', SERVICE.site, '1', 'yes', 'no', 'ranker', 'ranking', 'CHECK', 'APPLY']), say=say)
            self.assertIn(expected, say.call_args.args[0])
        original = self.dispatch.side_effect
        self.dispatch.side_effect = lambda name, *args: reply({'results': [], '_links': {'base': 'https://fixture.atlassian.net'}},
                                                               alias='fixture') if name.endswith('GET_SPACES') else original(name, *args)
        say = Mock()
        terminal_setup(Setup(revision, Mock()), profile_client, str(self.home), ask=Mock(side_effect=['codex', SERVICE.site]), say=say)
        self.assertIn('Setup could not verify', say.call_args.args[0])
        self.save_config({})
        with self.assertLogs(level='WARNING'):
            terminal_setup(Setup(revision, Mock()), profile_client, str(self.home), ask=Mock(side_effect=['codex', SERVICE.site]), say=say)
        self.assertIn('Connection needs attention (service_account_unprovisioned)', say.call_args.args[0])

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
        self.seed()
        snapshot = api.select_account(SELECTION, native)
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
            result = api.select_account(SELECTION, OWNER)
        self.assertEqual(result['connection'], 'unavailable')
        self.assertEqual(result['reason'], 'connection_profile_io_error')
        self.assertNotIn('synthetic private detail', str([result, logs.output]))
        self.assertTrue(result['writing_paused'])
        (self.home / 'central-brain-publications.sqlite3').write_bytes(b'invalid database')
        self.assertTrue(api.status(OWNER)['writing_paused'])
        with patch.object(api, 'monotonic', return_value=0) as clock:
            first = api.select_account(SELECTION, OWNER)['draft']
            for _ in range(128):
                recent = api.select_account(SELECTION, OWNER)['draft']
            self.assertEqual(api.spaces(first, OWNER)['stage'], 'connection')
            clock.return_value = 3601
            self.assertEqual(api.spaces(recent, OWNER)['stage'], 'connection')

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
        client = FixtureReader(dispatch, alias='example')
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
