"""Native Hermes setup, recall, writer, memory mirror, and API in two disposable homes."""
import asyncio
from base64 import b64decode
import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4
from urllib.request import OpenerDirector, Request

from service_fixture import service_fixture

PACKAGE = Path(__file__).resolve().parents[1]
PROFILE_TIMEOUT = 60
SESSION = 'colliding-session-id'
QUERY = 'Work brief: Investigate gateway migration'
BRIEF = 'The parser accepts an empty list without a fallback.'
ALIAS = 'fixture-alias'
_CONNECT = socket.socket.connect
_OPEN = OpenerDirector.open
SCOPES = ('read:content-details:confluence', 'read:space:confluence', 'read:page:confluence',
          'write:page:confluence', 'read:label:confluence', 'write:label:confluence')


def loopback_connect(sock, address):
    # asyncio uses a loopback socket pair on Windows; no external sockets are allowed.
    if not isinstance(address, tuple) or not ip_address(address[0]).is_loopback:
        raise AssertionError('No external network in smoke')
    return _CONNECT(sock, address)


class FixtureHttpError(Exception):
    pass


def oauth_fixture(fixture, *, omit_scope):
    wire = service_fixture(fixture.dispatch, None if omit_scope else SCOPES, FixtureHttpError,
                           alias=ALIAS, account='fixture-account')
    grants = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def respond(self):
            hostname, _, path = self.path[1:].partition('/')
            body = self.rfile.read(int(self.headers.get('Content-Length', 0))) or None
            if hostname == 'auth.atlassian.com':
                grants.append(True)
            if path.endswith('/api/v2/labels?limit=1'):
                assert self.command == 'GET' and hostname == 'api.atlassian.com'
                assert self.headers.get('Authorization') == 'Bearer fixture'
                data = {'results': []}
            else:
                data = wire(self.command, f'https://{hostname}/{path}', headers=self.headers, body=body, deadline=None)

            raw = json.dumps(data).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = respond

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def open_local(opener, request, *args, **kwargs):
        if isinstance(request, Request) and request.host in ('auth.atlassian.com', 'api.atlassian.com', fixture.site[8:]):
            request = Request(f'http://127.0.0.1:{server.server_port}/{request.host}{request.selector}',
                              data=request.data, headers=dict(request.header_items()), method=request.get_method())
        return _OPEN(opener, request, *args, **kwargs)

    return server, thread, open_local, grants


class Fixture:
    def __init__(self, index):
        self.site = f'https://fixture{index}.atlassian.net'
        self.space = {'id': str(100 + index), 'key': f'OBS{index}', 'status': 'current', 'name': 'Fixture',
                      'homepageId': '9', '_links': {'base': self.site}}
        self.node = {'id': '42', 'status': 'current', 'title': 'Operations', 'spaceId': self.space['id']}
        self.page = self.node | {'id': '43', 'title': 'Gateway migration',
                                 'body': {'storage': {'value': '<p>A fixture page</p>'}}}
        self.mode = 'hits'
        self.tools = []
    def dispatch(self, name, arguments, request_id):
        tool = name.split('__')[-1]
        assert arguments['connector_alias'] == ALIAS
        self.tools.append(tool)
        match tool:
            case 'GET_CURRENT_USER':
                data = {'type': 'known', 'accountId': 'fixture-account', 'displayName': 'Fixture Service'}
            case 'GET_SPACES':
                data = {'results': [self.space]}
            case 'GET_SPACE_BY_ID':
                assert arguments['id'] == self.space['id']
                data = self.space
            case 'CQL_SEARCH':
                assert 'space = "' + self.space['key'] + '"' in arguments['cql']
                rows = [{'content': self.page | {'type': 'page', 'space': self.space}}] if self.mode == 'hits' else []
                if 'label = "type-observation"' in arguments['cql']:
                    rows = []
                data = {'results': rows, 'size': len(rows), 'totalSize': len(rows), 'start': 0}
            case 'GET_PAGE_BY_ID':
                data = {'9': self.node | {'id': '9', 'title': 'Homepage'}, '42': self.node,
                        '43': self.page}[arguments['id']]
            case 'GET_LABELS_FOR_PAGE':
                labels = [{'name': 'evidence-assumed', 'prefix': 'global'}]
                if arguments['id'] == self.page['id']:
                    labels.append({'name': 'cb-managed', 'prefix': 'global'})
                data = {'results': labels}
            case _:
                raise AssertionError('Unexpected connector operation')
        return json.dumps({'account': ALIAS, 'response': {'successful': True,
                           'data': data | {'_links': {'base': self.site}}}})


def desktop(home, fixture, *, service_setup=False, history_status='unavailable'):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli.web_server_dashboard import _mount_one_plugin_api, _plugin_api_mount_lock

    app = FastAPI()
    app.state.auth_required = True

    @app.middleware('http')
    async def fixture_admission(request, onward):
        owner = request.headers.get('X-Fixture-Owner')
        if owner in ('allowed', 'other'):
            request.state.session = SimpleNamespace(user_id=owner, provider='fixture', issuer='fixture', org_id='')
        return await onward(request)

    directory = home / 'plugins' / 'central-brain' / 'dashboard'
    plugin = {'source': 'user', 'name': 'central-brain', '_dir': str(directory), '_api_file': 'plugin_api.py'}
    with _plugin_api_mount_lock:
        assert _mount_one_plugin_api(app, plugin, {'central-brain'}, set())
    prefix = '/api/plugins/central-brain/setup'
    with TestClient(app) as client:
        assert client.get(prefix + '/status').status_code == 401
        assert client.get(prefix + '/overview').status_code == 401
        assert client.get(prefix + '/activity').status_code == 401
        assert client.get(prefix + '/header').status_code == 401
        selection = {'transport': 'service_account', 'identity': 'codex', 'site': fixture.site}
        legacy = {'transport': 'connector'}
        client.headers['X-Fixture-Owner'] = 'allowed'
        header = client.get(prefix + '/header')
        assert header.status_code == 200 and header.headers['cache-control'] == 'no-store'
        assert header.headers['content-type'] == 'application/json'
        pixels = b64decode(header.json()['webp'], validate=True)
        assert pixels[:4] == b'RIFF' and pixels[8:12] == b'WEBP'
        assert pixels == (directory / 'central-brain-banner.webp').read_bytes()
        response = client.get(prefix + '/overview')
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        overview = response.json()
        response = client.get(prefix + '/activity')
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        activity = response.json()
        assert activity['history']['status'] == history_status
        if service_setup:
            assert overview['connection'] == 'connected', overview.get('reason')
            assert overview['account'] == {'name': 'Fixture Service', 'type': 'Service account'}
            assert overview['site'] == fixture.site and overview['space']['key'] == fixture.space['key']
            assert overview['features'] == {'recall': True, 'auto_write': True, 'memory_mirror_opt_in': True,
                                           'auto_observe': True}
            assert overview['auto_write_block_reason'] is None
            assert overview['managed_pages'] == {'total': 1} and overview['observations'] == {'total': 0}
            assert activity['connection'] == 'connected' and activity['observations']['total'] == 0
            return activity
        assert overview == {'configured': False}
        assert activity['connection'] == 'unconfigured'
        status = client.get(prefix + '/status')
        assert status.status_code == 200 and status.headers['cache-control'] == 'no-store'
        assert status.json()['connection'] == 'service_selection'
        assert status.json()['identity_input'] == 'codex'
        failure = client.post(prefix + '/status', json=legacy).json()
        assert failure['reason'] == 'invalid_connection_transport' and 'draft' not in failure
        assert client.post(prefix + '/status', json=selection, headers={'X-Fixture-Owner': ''}).status_code == 401
        status = client.post(prefix + '/status', json=selection)
        assert status.status_code == 200 and status.headers['cache-control'] == 'no-store'
        initial = status.json()
        assert initial['connection'] == 'connected' and initial['account_name'] == 'Fixture Service', initial
        assert 'account_id' not in initial
        slug = initial['draft']
        assert not client.get(prefix + '/spaces', params={'draft': slug}, headers={'X-Fixture-Owner': 'other'}).json()['ok']
        choice, = client.get(prefix + '/spaces', params={'draft': slug}).json()['spaces']
        assert choice['id'] == fixture.space['id']
        draft = {'space_id': choice['id'], 'space_key': choice['key'], 'recall': False, 'auto_write': False}
        result = client.post(prefix + '/check', json={'draft': slug, 'revision': initial['revision'], 'values': draft}).json()
        assert result['ok'] and 'binding' not in result['summary']['target'], result
        operation = uuid4().hex
        payload = {'draft': slug, 'verification': result['verification'], 'operation': operation, 'consent': False, 'values': draft}
        assert client.post(prefix + '/apply', json=payload).json()['result'] == 'rejected'
        assert client.post(prefix + '/apply', json=payload | {'consent': True}).json()['result'] == 'saved'
        assert client.get(prefix + '/result', params={'draft': slug, 'operation': operation}).json()['result'] == 'saved'
        assert client.get(prefix + '/status').json()['identity_input'] == 'codex'


def fixture_credential_reason(plugin, path):
    # Use the same validator from the disposable plugin copy, never print native errors.
    with patch.object(sys, 'path', [str(plugin), *sys.path]):
        from central_brain.credential_file import CredentialFile, _CredentialFileError

    try:
        CredentialFile(path).read()
    except _CredentialFileError as error:
        return error._reason
    return 'file_passed'


def setup_cli(fixture, plugin, credential, *, omit_scope):
    from hermes_cli.main import main

    answers = ['codex', fixture.site, '1', 'yes', 'yes', 'fixture', 'ranking', 'fixture', 'writing',
               '', '', '', '', '', '42', 'CHECK', 'APPLY']
    with (patch('builtins.input', side_effect=answers), redirect_stdout(StringIO()) as transcript,
          patch.object(sys, 'argv', ['hermes', 'memory', 'setup', 'central-brain'])):
        try:
            main()
        except SystemExit as exc:
            assert exc.code in (0, None), exc.code
    output = transcript.getvalue()
    if 'Saved.' not in output:
        failure = re.search(r'^Connection needs attention \(([a-z_]+(?::[a-z:-]+)?)\)\.', output, re.MULTILINE)
        reason = failure[1] if failure else 'no_connection_reason'
        if reason == 'credentials_invalid':
            reason += ':' + fixture_credential_reason(plugin, credential)
        raise AssertionError(f'Native OAuth setup did not save ({reason})')
    assert ('service_account_write_scopes_unverified: notice' in output) == omit_scope


def native_memory_mirror(agent, provider):
    from agent.background_review import build_memory_write_metadata
    from agent.inline_tool_executors import InlineToolContext, resolve_invoke_tool_executor
    from hermes_constants import get_hermes_home
    from tools.memory_tool import MemoryStore

    # Start at Hermes' dispatcher, not at the provider callback. Only replace
    # publication: Hermes' store, provenance, and Central Brain admission are real.
    agent._memory_store = MemoryStore()
    agent._parent_session_id = None
    agent.platform = 'cli'
    agent._build_memory_write_metadata = lambda **kw: build_memory_write_metadata(agent, **kw)
    execute = resolve_invoke_tool_executor(agent, 'memory')
    assert execute is not None, 'Hermes did not resolve the built-in memory executor'
    plugin = sys.modules[type(provider).__module__]
    threads = []
    spawn = plugin.spawn_context_thread

    def capture_thread(*args, **kwargs):
        thread = spawn(*args, **kwargs)
        threads.append(thread)
        return thread

    with (patch.object(plugin, '_observe') as observe,
          patch.object(plugin, 'spawn_context_thread', side_effect=capture_thread)):
        for target, filename, fact in (
            ('user', 'USER.md', 'The fixture uses blue markers in generated diagrams.'),
            ('memory', 'MEMORY.md', BRIEF),
        ):
            context = InlineToolContext('fixture-task', tool_call_id=f'fixture-{target}')
            result = json.loads(execute(agent, {'action': 'add', 'target': target, 'content': fact}, context))
            assert result.get('success') is True and not result.get('staged'), result
            persisted = get_hermes_home() / 'memories' / filename
            assert persisted.read_text(encoding='utf-8').strip() == fact, persisted
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive(), 'Memory mirror worker did not finish'
        assert observe.call_count == 1, 'Expected exactly one mirror delivery, for memory only'
        event = observe.call_args.kwargs['mirror']
        assert (event.session_id, event.brief, event.previous, event.withdraw) == (SESSION, BRIEF, None, False), event


def native_hooks(fixture, binding):
    from agent.memory_manager import MemoryManager
    from agent.message_metadata import stamp_message_uid
    from agent.prompt_builder import steer_user_row
    from agent.turn_context import _memory_turn_start_and_prefetch
    from hermes_cli.config import load_config, save_config
    from plugins.memory import load_memory_provider
    from run_agent import AIAgent

    config = load_config()
    assert config['memory']['central-brain']['features'] == {'recall': True, 'auto_write': True}
    config.setdefault('plugins', {}).setdefault('entries', {})['central-brain'] = {
        'granted_capabilities': ['llm.side_question'], 'llm': {
        'allow_provider_override': True, 'allowed_providers': ['fixture'],
        'allow_model_override': True, 'allowed_models': ['ranking', 'writing'],
    }}
    config['plugins']['enabled'] = ['central-brain']
    save_config(config)
    history = asyncio.run(read_authority_history(binding))
    assert history == {'status': 'available', 'recalls': [], 'writes': []}, history
    provider = load_memory_provider('central-brain')
    assert provider is not None and provider.is_available()
    manager = MemoryManager()
    manager.add_provider(provider)
    manager.initialize_all(SESSION, agent_context='primary')
    agent = SimpleNamespace(_memory_manager=manager, _user_turn_count=1, session_id=SESSION,
                            _emit_status=lambda message: None)
    done = Event()
    model_calls = []
    captured_turn_ids = []
    real_writer = provider._run_writer
    response = 'Evidence reviewed.'

    def observed(*args):
        captured_turn_ids.append(args[3])
        try:
            real_writer(*args)
        finally:
            done.set()

    def llm(**kwargs):
        model_calls.append(kwargs['model'])
        kwargs['route_info'].update(provider=kwargs['provider'], model=kwargs['model'])
        content = '{"selections":[1]}' if kwargs['model'] == 'ranking' else '{"findings":[]}'
        return SimpleNamespace(model=kwargs['model'], choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    def sync_completed(directive, messages):
        done.clear()
        AIAgent._sync_external_memory_for_turn(cast(AIAgent, agent), original_user_message=directive,
                                              final_response=response, interrupted=False, messages=messages)
        assert done.wait(5), 'Hermes did not dispatch the steered lifecycle directive'

    with (patch('agent.auxiliary_client.call_llm', side_effect=llm),
          patch.object(provider, '_run_writer', side_effect=observed),
          patch.object(manager, 'queue_prefetch_all')):
        block = _memory_turn_start_and_prefetch(agent, QUERY, None, '')
        assert fixture.site in block and provider.recall_status().count == 1, provider.last_recall
        native_memory_mirror(agent, provider)
        fixture.page['parentId'] = fixture.node['id']
        fixture.page['body']['storage']['value'] = (
            '<p>Central Brain observation v2</p><p>Finding: Gateway migration finished.</p>'
            '<p>Evidence state: assumed</p><p>Origin: Fixture</p><p>Source: Fixture</p><p>Timestamp: Fixture</p>')
        manager.sync_all(QUERY, 'Central Brain observation: ' + BRIEF, session_id=SESSION)
        assert done.wait(5), 'Hermes did not dispatch the writer hook'
        fixture.mode = 'empty'  # Lifecycle directives use the existing related-page path.
        transcript = []
        for verb in ('withdrawn', 'reconfirmed', 'reconfirmed'):
            directive = f'Central Brain evidence {verb}: ' + BRIEF
            row = {'role': 'user', 'content': directive}
            stamp_message_uid(row)
            steer = steer_user_row('Please keep the response brief.')
            stamp_message_uid(steer)
            transcript += [row, {'role': 'assistant', 'content': None, 'tool_calls': []},
                           {'role': 'tool', 'content': 'Done.'}, steer, {'role': 'assistant', 'content': response}]
            sync_completed(directive, list(transcript))
        sync_completed(directive, [dict(row) for row in transcript])
    _, withdrawal, first, second, redelivery = captured_turn_ids
    assert withdrawal not in (first, second)
    assert first != second and second == redelivery
    assert model_calls == ['ranking', 'ranking'] + ['writing'] * 5, model_calls
    assert not ({'CREATE_PAGE', 'UPDATE_PAGE', 'ADD_CONTENT_LABEL'} & set(fixture.tools))
    native_auto_observe(manager, provider)
    asyncio.run(authority_history(fixture, binding))
    with patch.object(provider._collection, 'record'):  # The dashboard counts the entries of this profile later.
        native_interjection(provider)
    manager.shutdown_all()


def native_auto_observe(manager, provider):
    from contextlib import closing
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.lifecycle import invoke_hook
    from hermes_cli.plugins import resolve_pre_tool_block
    from hermes_cli.profiles import get_profile_dir
    from hermes_constants import get_hermes_home
    from tools.registry import registry

    get_profile_dir('brain').mkdir(parents=True)  # Hand-offs are noted in its ledger.
    db = get_hermes_home() / 'auto-observe-fixture.db'
    finding = 'Verification gave the same result in both runs.'
    with patch.dict(os.environ, {'HERMES_KANBAN_DB': str(db)}), patch(
            'agent.side_question_lease.redeem_side_question', return_value=f'[obs]\nmeasured: {finding}\n[/obs]') as ask:
        manager.on_turn_start(2, QUERY)
        assert '[obs]' in provider.system_prompt_block()
        for _ in range(2):
            invoke_hook('post_llm_call', session_id=SESSION, user_message=QUERY,
                        assistant_response='Unmarked private codename Velvet Umbrella.', side_question_token='fixture-lease')
        assert ask.call_count == 1, 'Expected one leased same-agent nudge'
        manager.on_session_switch('fixture-next-session')
        assert manager.on_pre_compress([]) == ''
        manager.on_session_end([])
        manager.on_session_switch(SESSION)
        with closing(connect(db)) as board:
            card, = board.execute('SELECT id, assignee, status, model_override, provider_override, body FROM tasks')
            assert tuple(card)[1:5] == ('brain', 'ready', None, None)
            assert finding in card['body'] and 'Velvet Umbrella' not in card['body']
            claim = kanban_db.claim_task(board, card['id'], expect_assignee='brain')
            assert claim is not None
        assert b'Velvet Umbrella' not in provider._collection.outbox.path.read_bytes()
        print(f'Native selected provider and post-turn hook: {card["id"]}, brain, ready, no overrides; '
              'one card delivered after session switch')
        with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain', 'HERMES_KANBAN_TASK': claim.id,
                                     'HERMES_KANBAN_RUN_ID': str(claim.current_run_id),
                                     'HERMES_KANBAN_CLAIM_LOCK': claim.claim_lock}):
            result = registry.dispatch('central_brain_publish', {'index': 0, 'node': 'Operations'})
            assert isinstance(result, str), result
            assert json.loads(result) == {'result': 'failed', 'reason': 'brain_binding_required'}, result
            assert not provider._collect_enabled(), 'The native brain claim must not be collected again'
            # The hook as Hermes registered it for the selected memory provider, not a direct call.
            refusal = resolve_pre_tool_block('kanban_complete', {'summary': 'done'}) or ''
            assert 'geparkt' in refusal and 'brain_binding_required' in refusal, refusal
        with closing(connect(db)) as board:
            assert kanban_db.get_task(board, claim.id).status == 'scheduled', 'An unconfirmed card must stay open'
        native_board_run(manager, db)


def native_interjection(provider):
    """What a person writes during a turn, in the rows Hermes itself makes of it, delivered by its own dispatcher."""
    from agent import message_metadata
    from agent.conversation_loop import _apply_active_turn_redirect
    from agent.prompt_builder import steer_user_row
    from hermes_cli.lifecycle import invoke_hook

    def queued():
        return len(provider._collection.outbox.unsaved())

    before, rows = queued(), []
    for number, (kind, text, kept) in enumerate((('steer', 'Bitte nichts davon speichern.', 0), ('redirect', 'Bitte nichts davon speichern.', 0),
                                                 ('steer', 'Please keep the response brief.', 1), ('redirect', 'Please keep the response brief.', 1))):
        agent = SimpleNamespace(_strip_think_blocks=lambda shown: shown, _current_streamed_assistant_text='Half a rep')
        # The order of the host: the token of the turn, if this version has one, the first message, both hooks, then the rows. The
        # chat goes on, so the opt-outs of the first two turns are still there in the last two.
        getattr(message_metadata, 'begin_turn_token', lambda _agent: None)(agent)
        message_metadata.append_message(rows, {'role': 'user', 'content': QUERY})
        message_metadata.stamp_message_uid(rows[-1])  # As agent/turn_context.py does with the first message only.
        invoke_hook('pre_llm_call', session_id=SESSION, user_message=QUERY, conversation_history=list(rows), is_first_turn=not number,
                    model='fixture', platform='cli')
        provider._collection.start(SESSION, False, user=QUERY)
        for row in ({'role': 'assistant', 'content': None, 'tool_calls': []}, {'role': 'tool', 'content': 'Done.'}):
            message_metadata.append_message(rows, row)
        if kind == 'steer':
            rows.append(steer_user_row(text))
        else:
            _apply_active_turn_redirect(cast(Any, agent), rows, text)
        invoke_hook('post_llm_call', session_id=SESSION, user_message=QUERY, conversation_history=rows, side_question_token=None,
                    assistant_response=f'Done.\n\n[obs]\nmeasured: The fixture run number{number} finished without a warning.\n[/obs]')
        before += kept
        assert queued() == before, (kind, text, queued(), before)
        if not kept:
            assert provider._collection.record.call_args.args[-1] == 'user_opt_out', 'The host has shown where the turn begins'
    print('Native interjections: an opt-out by steer or redirect keeps the finding out of the outbox, an ordinary one does not')


def native_board_run(manager, db):
    """A default-profile worker turn with the dispatcher author exactly as Hermes writes it."""
    from contextlib import closing
    from agent.turn_context import _memory_turn_start_and_prefetch
    from gateway.session_kanban import KANBAN_TURN_AUTHOR
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.lifecycle import invoke_hook

    with closing(connect(db)) as board:
        card = kanban_db.create_task(board, title='Fixture', body='Check the fixture.', assignee='default')
    finding = 'The fixture run finished without a warning.'
    session = 'fixture-board-run'
    agent = SimpleNamespace(_memory_manager=manager, _user_turn_count=1, model='fixture', session_id=session,
                            _emit_status=lambda _text: None)
    with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'default', 'HERMES_KANBAN_TASK': card}):
        manager.on_session_switch(session)
        _memory_turn_start_and_prefetch(agent, f'work kanban task {card}', KANBAN_TURN_AUTHOR, '')
        invoke_hook('post_llm_call', session_id=session, user_message=f'work kanban task {card}',
                    assistant_response=f'Done.\n\n[obs]\nmeasured: {finding}\n[/obs]', side_question_token=None)
        manager.on_session_end([])
    with closing(connect(db)) as board:
        cards = [row for row in board.execute("SELECT id, body FROM tasks WHERE assignee='brain'") if finding in row['body']]
    assert len(cards) == 1, 'A default-profile board run must reach the brain'
    print(f'Native board run of the default profile: {cards[0]["id"]} handed to brain')


async def read_authority_history(binding):
    from gateway.session_controls import AuthorityConnection
    from hermes_constants import get_hermes_home

    authority = SimpleNamespace(profile_id='fixture', instance_id='fixture', home=get_hermes_home(), events={})
    owner = AuthorityConnection(authority, object(), {'user_id': 'fixture-owner'})
    reader = AuthorityConnection(authority, object(), {'user_id': 'fixture-reader', 'capabilities': ['session:read']})
    request = {'id': 1, 'method': 'plugin.central-brain.activity', 'params': {'binding': binding}}
    denied = await reader.dispatch(request)
    assert denied['error']['data']['reason'] == 'permission_denied'
    response = await owner.dispatch(request)
    assert 'result' in response, response
    return response['result']


async def authority_history(fixture, binding):
    history = await read_authority_history(binding)
    assert_recorded_history(fixture, history)


def assert_recorded_history(fixture, history):
    recall, = history['recalls']
    assert recall['status'] == 'hits' and recall['count'] == 1
    assert recall['hits'] == [{'id': '43', 'title': 'Gateway migration',
                               'url': fixture.site + '/wiki/pages/viewpage.action?pageId=43'}]
    board_run, failed, handed_over = history['writes'][:3]
    assert len(history['writes']) == 10 and handed_over['result'] == board_run['result'] == 'handed_over'
    assert (failed['result'], failed['reason']) == ('failed', 'brain_binding_required'), failed
    assert not any(value in json.dumps(history) for value in (QUERY, BRIEF, SESSION))


def child(index, *, dashboard_only=False):
    from hermes_constants import get_hermes_home

    home = Path(os.environ['HERMES_HOME']).resolve()
    assert home.name == f'profile-{index}' and home.parent.name.startswith('.hermes-smoke-')
    assert home.parent.parent == PACKAGE and (home / 'plugins' / 'central-brain').is_dir()
    assert get_hermes_home().resolve() == home, 'Hermes resolved a different profile home'
    fixture = Fixture(index)
    binding_file = home / 'fixture-history-binding'

    from hermes_cli.config import load_config, save_config
    if not dashboard_only:
        config = load_config()
        credential = Path(os.environ.pop('FIXTURE_CREDENTIAL_FILE'))
        config.setdefault('memory', {})['service_accounts'] = {
            'codex': {'credentials_file': str(credential), 'account_id': 'fixture-account'}}
        config['memory']['central_brain_mirror_opt_in'] = True
        save_config(config)
    omit_scope = index == 2
    server, thread, opener, grants = oauth_fixture(fixture, omit_scope=omit_scope)
    try:
        with (patch('socket.socket.connect', new=loopback_connect),
              patch.object(OpenerDirector, 'open', opener)):
            if dashboard_only:
                dashboard_activity = desktop(home, fixture, service_setup=True, history_status='available')
                assert dashboard_activity['history_binding'] == binding_file.read_text(encoding='utf-8')
                assert_recorded_history(fixture, dashboard_activity['history'])
                assert dashboard_activity['observations'] == {'total': 0, 'newest': None, 'pages': []}
                print('Separate dashboard process: inventory, recall and write history available via REST')
                return
            desktop(home, fixture)
            setup_cli(fixture, home / 'plugins' / 'central-brain', credential, omit_scope=omit_scope)
            activity = desktop(home, fixture, service_setup=True, history_status='available')
            assert activity['history'] == {'status': 'available', 'recalls': [], 'writes': [],
                                           'no_activity_since_setup': True}
            native_hooks(fixture, activity['history_binding'])
            fixture.mode = 'hits'
            desktop(home, fixture, service_setup=True, history_status='available')
            assert grants
            if index == 1:
                binding_file.write_text(activity['history_binding'], encoding='utf-8')
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    print('Disposable profile: service-account Desktop and terminal setup, authenticated overview, native recall, writer and mirror passed')


def provision_fixture(directory):
    file = directory.resolve() / uuid4().hex
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(f'fixture: {uuid4().hex}\nsecret: {uuid4().hex}\n')
    if os.name == 'nt':
        raw = subprocess.check_output(['whoami', '/user', '/fo', 'csv', '/nh'], text=True)
        sid = next(csv.reader(raw.strip().splitlines()))[1]
        subprocess.run(['icacls', str(file), '/inheritance:r', '/grant:r', f'*{sid}:(R)', '*S-1-5-32-544:(F)',
                        '*S-1-5-18:(F)'], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return file


def run_child(index, env, cwd, *, dashboard_only=False):
    args = [sys.executable, str(Path(__file__).resolve()), str(index)]
    label = f'Profile {index}'
    if dashboard_only:
        args.append('--dashboard-only')
        label = 'Separate dashboard'
    started = monotonic()
    subprocess.run(args, check=True, env=env, cwd=cwd, timeout=PROFILE_TIMEOUT)
    print(f'{label} finished in {monotonic() - started:.2f}s (budget: {PROFILE_TIMEOUT}s)', flush=True)


def main():
    with (TemporaryDirectory(prefix='.hermes-smoke-', dir=PACKAGE) as temp,
          TemporaryDirectory(prefix='central-brain-fixture-', dir=os.environ.get('RUNNER_TEMP')) as provisioning,
          ThreadPoolExecutor(2) as pool):
        futures = []
        for index in (1, 2):
            home = Path(temp) / f'profile-{index}'
            shutil.copytree(PACKAGE, home / 'plugins' / 'central-brain',
                            ignore=shutil.ignore_patterns('tests', 'docs', '.*', '__pycache__', 'coverage.xml'))
            env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC')
                   if key in os.environ}
            env.update(HERMES_HOME=str(home), HOME=str(home), USERPROFILE=str(home), HERMES_DISABLE_LAZY_INSTALLS='1',
                       APPDATA=str(home), LOCALAPPDATA=str(home), PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1',
                       TEMP=temp, TMP=temp,
                       FIXTURE_CREDENTIAL_FILE=str(provision_fixture(Path(provisioning))))
            futures.append(pool.submit(run_child, index, env, temp))
            if index == 1:
                dashboard_env = {key: value for key, value in env.items() if key != 'FIXTURE_CREDENTIAL_FILE'}
        for future in futures:
            future.result()
        # Reuse profile 1's saved setup, not its process or its time budget.
        run_child(1, dashboard_env, temp, dashboard_only=True)
        # The same step, so the helper for the way back and the reminder are covered on every system this runs on.
        for probe in ('hermes_rollback_probe.py', 'hermes_reminder_probe.py'):
            subprocess.run([sys.executable, '-B', str(PACKAGE / 'tests' / probe)], check=True,
                           env=dashboard_env, cwd=temp, timeout=3 * PROFILE_TIMEOUT)


if __name__ == '__main__':
    if len(sys.argv) > 1:
        child(int(sys.argv[1]), dashboard_only=sys.argv[2:] == ['--dashboard-only'])
    else:
        main()
