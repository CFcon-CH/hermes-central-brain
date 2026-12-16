"""Authenticated, profile-aware backend for the Central Brain Settings page."""

from contextlib import nullcontext
from importlib import import_module
import json
from pathlib import Path
import sys
from threading import Lock
from time import monotonic
from types import ModuleType
from typing import Annotated, NamedTuple
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request, Response

from hermes_constants import get_hermes_home

# Hermes loads the dashboard as a standalone module. Scope sibling imports to this plugin copy.
_package = f'{__name__}._core'
_namespace = ModuleType(_package)
_namespace.__path__ = [str(Path(__file__).resolve().parents[1] / 'central_brain')]
sys.modules[_package] = _namespace
profile = import_module('.profile_setup', _package)
checks = import_module('.setup_service', _package)
setup = import_module('.setup_v2', _package)
contracts = import_module('.onboarding', _package)
models = import_module('.contracts', _package)
transport = import_module('.transport', _package)
runtime = import_module('.observation_runtime', _package)
search = import_module('.search', _package)
ServiceConfluence = import_module('.service_transport', _package).ServiceConfluence


class DraftOwner(NamedTuple):
    kind: str
    provider: str | None = None
    issuer: str | None = None
    org_id: str | None = None
    user_id: str | None = None


def protected(request: Request, response: Response) -> DraftOwner:
    # Import after route mounting: importing the server while its mount lock is held deadlocks.
    from hermes_cli.web_server import _require_token
    _require_token(request)
    response.headers['Cache-Control'] = 'no-store'
    session = getattr(request.state, 'session', None)
    if session is not None:
        return DraftOwner('interactive', session.provider, session.issuer, session.org_id, session.user_id)
    # A native/loopback admission is same-owner. The random draft capability
    # further separates windows under that owner. Hosted IPC carries admission only.
    return DraftOwner('owner')


Owner = Annotated[DraftOwner, Depends(protected)]
router = APIRouter(prefix='/setup')
service = checks.Setup(profile.revision, profile.persist)
_lock = Lock()
_drafts = {}
# Four sequential read probes at most; cap outstanding calls even when a legacy
# connector cannot cancel an in-flight request.
_overview_calls = search.BoundedCalls(4)
_overview_read_seconds = 2


def _key(token, owner):
    return (str(get_hermes_home().resolve()), (owner, token))


def _validate_uuid(token):
    if not isinstance(token, str) or len(token) != 32 or UUID(token).hex != token:
        raise ValueError
    return token


def _draft(token, owner, *, reconcile=False):
    key = _key(_validate_uuid(token), owner)
    try:
        revision = None if reconcile else profile.revision()
    except OSError:
        raise ValueError('connection_profile_io_error') from None
    with _lock:
        row = _drafts.get(key)
        if row is None or row[2] <= monotonic() or (not reconcile and row[3] != revision):
            _drafts.pop(key, None)
            raise ValueError
        _drafts[key] = (row[0], row[1], monotonic() + 3600, row[3])
        return key, row[0], row[1]


def _error(stage, message):
    return {'ok': False, 'stage': stage, 'message': message}


def _writing_paused():
    try:
        config, generation = profile.configured()
    except contracts.SetupError:
        return False
    try:
        return config.features.auto_write and runtime.Journal(get_hermes_home()).suspended(generation)
    except contracts.SetupError:
        return True


@router.get('/status')
def status(owner: Owner):
    try:
        choices = list(profile.service_accounts())
    except transport.ConnectorError as error:
        return _status_failure(str(error), _writing_paused())
    saved, _ = profile.setup_defaults()
    return {'connection': 'service_selection', 'identities': choices, 'nodes': contracts.NODES,
            'site_input': '' if saved is None else saved.target.site, 'writing_paused': _writing_paused(),
            'reason': 'service_account_required' if saved is not None and saved.features.auto_write
            and not saved.write_enabled else None}


def _overview_probe(client, operation):
    deadline = monotonic() + _overview_read_seconds

    def read():
        budget = client.budget(deadline) if isinstance(client, ServiceConfluence) else nullcontext()
        with budget:
            return operation()

    try:
        return _overview_calls.call(deadline, read), None
    except TimeoutError:
        return None, 'confluence_timeout'
    except transport.ConnectorError as error:
        return None, str(error)
    except OSError:
        return None, 'connection_profile_io_error'
    except ValueError as error:
        return None, str(error) if isinstance(error, contracts.SetupError) else 'confluence_response_invalid'


def _overview_count(destination, label):
    _, total, _ = destination.search_page(f' AND label = "{label}"', limit=1, start=0)
    return total


@router.get('/overview')
def overview(owner: Owner):
    try:
        config, _ = profile.configured()
    except contracts.SetupError as error:
        saved, _ = profile.setup_defaults()
        if saved is None:
            return {'configured': False}
        reason = str(error)
        return _overview_summary(saved, setup_error=reason) | {'connection': 'error', 'reason': reason}

    result = _overview_summary(config)
    target = config.target
    expected = target.binding
    try:
        client = profile.profile_client(expected)
    except transport.ConnectorError as error:
        return result | {'connection': 'error', 'reason': str(error)}
    except OSError:
        return result | {'connection': 'error', 'reason': 'connection_profile_io_error'}

    account, reason = _overview_probe(client, client.account_info)
    if reason is not None:
        return result | {'connection': 'error', 'reason': reason}
    binding, name = account
    if binding != expected:
        return result | {'connection': 'error', 'reason': 'connection_binding_mismatch'}
    if isinstance(name, str):
        result['account']['name'] = name.strip()[:255]

    destination, reason = _overview_probe(client, lambda: setup.Destination(client, target))
    if reason is not None:
        return result | {'connection': 'error', 'reason': reason}
    result['space']['name'] = destination.space['name'].strip()
    for field, label in [('managed_pages', 'cb-managed'), ('observations', 'type-observation')]:
        total, reason = _overview_probe(client, lambda: _overview_count(destination, label))
        result[field] = {'total': total} if reason is None else {'reason': reason}
    return result | {'connection': 'connected'}


def _overview_summary(config, *, setup_error=None):
    target = config.target
    data = config.to_dict()
    account_type = {'service_account': 'Service account', 'connector': 'Legacy connector'}[target.binding.transport]
    write_block = None
    if config.features.auto_write:
        write_block = setup_error if config.write_enabled else 'service_account_required'
    return {'configured': True, 'site': target.site, 'account': {'name': '', 'type': account_type},
            'space': {'name': '', 'key': target.space_key, 'url': target.site + '/wiki/spaces/' + target.space_key},
            'features': {'recall': config.features.recall, 'auto_write': config.features.auto_write},
            'auto_write_block_reason': write_block,
            'ranker': data.get('ranker'), 'writer': data.get('writer'),
            'managed_pages': {'reason': 'connection_not_verified'}, 'observations': {'reason': 'connection_not_verified'}}


@router.post('/status')
def select_account(payload: dict, owner: Owner):
    mode = payload.get('transport')
    if mode == 'connector' and payload.keys() <= {'transport', 'alias'}:
        alias = payload.get('alias')
        if 'alias' in payload and (not isinstance(alias, str) or not alias.strip()):
            return _status_failure(profile.ALIAS_NOT_ACTIVE, _writing_paused())
        return _status(owner, legacy=True, alias=alias.strip() if alias else None)
    if mode == 'service_account' and payload.keys() == {'transport', 'identity', 'site'}:
        return _status(owner, identity=payload['identity'], site=payload['site'])
    return _status_failure('invalid_connection_transport', _writing_paused())


def _status_failure(reason, paused):
    profile.report_connection_failure(reason)
    state = {profile.CONNECTION_MISSING: 'disconnected', transport.ALIAS_REQUIRED: 'selection_required',
             profile.ALIAS_NOT_ACTIVE: 'selection_required'}.get(reason, 'unavailable')
    return {'connection': state, 'reason': reason, 'nodes': contracts.NODES, 'writing_paused': paused}


def _status(owner, **selection):
    paused = _writing_paused()
    try:
        revision = profile.revision()
        client = profile.profile_client(**selection)
        binding = client.identity()
    except transport.ConnectorError as error:
        return _status_failure(str(error), paused)
    except OSError:
        return _status_failure('connection_profile_io_error', paused)
    token = uuid4().hex
    with _lock:
        if len(_drafts) >= 128:
            _drafts.pop(next(iter(_drafts)))
        _drafts[_key(token, owner)] = (client, binding, monotonic() + 3600, revision)
    saved, defaults = profile.setup_defaults()
    if saved is None or saved.target.site != binding.site:
        defaults = {}
    return {'connection': 'connected', 'draft': token, 'revision': revision,
            'nodes': contracts.NODES, 'writing_paused': paused, 'transport': binding.transport, 'defaults': defaults}


@router.get('/spaces')
def spaces(draft: str, owner: Owner):
    try:
        _, client, binding = _draft(draft, owner)
        return {'ok': True, 'spaces': setup.discover_spaces(client, binding)}
    except transport.ConnectionNeedsAttention:
        return _error('connection', 'Connection changed. Refresh in the Connection step.')
    except ValueError:
        return _error('space', 'Could not list all current spaces. Refresh or retry.')


@router.post('/validate')
def validate(payload: dict, owner: Owner):
    try:
        key, _, binding = _draft(payload.get('draft'), owner)
        service.discard(*key)
        values = contracts.obj(payload.get('values'))
        if payload.get('stage') == 'Recall model':
            setup.model_targets(values, models.FeatureFlags(values.get('recall'), values.get('auto_write')))
        else:
            setup.draft_config(binding, values)
        return {'ok': True}
    except ValueError:
        return _error('draft', 'Complete the destination, model targets, and mapped parents before continuing.')


@router.post('/check')
def verify(payload: dict, owner: Owner):
    progress = {}
    try:
        key, client, binding = _draft(payload.get('draft'), owner)
        checked = service.verify(*key, client, binding, payload.get('values'), payload.get('revision'),
                                 progress=progress.__setitem__)
        config = checked.config
        summary = config.to_dict()
        del summary['target']['binding']
        return {'ok': True, 'verification': checked.id, 'summary': summary, 'stages': progress}
    except transport.ConnectionNeedsAttention as error:
        failure = _error('connection', 'Connection needs attention. Refresh and check again.') | {'reason': str(error)}
    except (OSError, ValueError):
        stage = next((name for name, outcome in progress.items() if outcome == 'failed'), None)
        if stage is None:
            stage = 'search' if 'space' in progress else 'space'
        failure = _error(stage, 'Read-only check failed. Correct the selection or retry.')
    return failure | {'stages': progress}


@router.post('/apply')
def apply(payload: dict, owner: Owner):
    try:
        key, _, _ = _draft(payload.get('draft'), owner)
        operation = _validate_uuid(payload.get('operation'))
        verification = _validate_uuid(payload.get('verification'))
    except ValueError:
        return {'result': 'rejected'}
    values = json.dumps(payload.get('values'), sort_keys=True)
    return {'result': service.apply(*key, verification, operation, payload.get('consent'),
                                   matches=lambda checked: json.dumps(checked, sort_keys=True) == values)}


@router.get('/result')
def result(draft: str, operation: str, owner: Owner):
    try:
        key, _, _ = _draft(draft, owner, reconcile=True)
        return {'result': service.result(*key, _validate_uuid(operation))}
    except ValueError:
        return {'result': 'unknown'}


@router.post('/discard')
def discard(payload: dict, owner: Owner):
    key = _key(payload.get('draft'), owner) if isinstance(payload.get('draft'), str) else None
    if key is not None:
        with _lock:
            _drafts.pop(key, None)
        service.discard(*key)
    return {'ok': True}
