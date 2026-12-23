"""Authenticated, profile-aware backend for the Central Brain Settings page."""

from base64 import b64encode
from collections import OrderedDict
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import partial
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
activity_store = import_module('.activity', _package)
watch = import_module('.watch', _package)
search_v2 = import_module('.search_v2', _package)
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
# Cap outstanding overview calls across concurrent requests.
_overview_calls = search.BoundedCalls(4)
_overview_read_seconds = 8
_overview_count_seconds = 60
_overview_count_capacity = 128
_overview_counts = OrderedDict()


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
        configured = profile.configured()
    except contracts.SetupError:
        return False
    return _journal_paused(*configured)


def _journal_paused(config, generation):
    try:
        return config.features.auto_write and runtime.Journal(get_hermes_home()).suspended(generation)
    except contracts.SetupError:
        return True


def _write_block(config, setup_error=None):
    if config is None or not config.features.auto_write:
        return None
    return setup_error


@router.get('/status')
def status(owner: Owner):
    try:
        choices = list(profile.service_accounts())
    except transport.ConnectorError as error:
        return _status_failure(str(error), _writing_paused())
    saved, _ = profile.setup_defaults()
    reason, site = profile.retired_site()
    return {'connection': 'service_selection', 'identities': choices, 'nodes': contracts.NODES,
            'identity_input': profile.default_identity(choices, saved),
            'site_input': site if saved is None else saved.target.site, 'writing_paused': _writing_paused(),
            'reason': reason}


def _overview_probe(deadline, operation, client=None):
    def read():
        budget = client.budget(deadline) if isinstance(client, ServiceConfluence) else nullcontext()
        with budget:
            return operation()

    return _overview_calls.call(deadline, read)


def _overview_reason(error):
    if isinstance(error, TimeoutError):
        return 'confluence_timeout'
    if isinstance(error, (transport.ConnectorError, contracts.SetupError)):
        return str(error)
    if isinstance(error, OSError):
        return 'connection_profile_io_error'
    return 'confluence_response_invalid'


def _overview_count(destination, label):
    # The default CQL search excludes non-current content. Destination adds the page type and space.
    condition = ''
    if label is not None:
        condition = f' AND label = "{label}"'
    _, total, _ = destination.search_page(condition, limit=1, start=0)
    return total


def _cached_count(key, read):
    return _cached_overview(key, lambda: {'total': read()}, _overview_reason)


def _cached_overview(key, read, reason):
    with _lock:
        cached = _overview_counts.get(key)
        if cached is not None and monotonic() < cached[0]:
            return cached[1]
    try:
        value = read()
    except Exception as error:
        return {'reason': reason(error)}
    with _lock:
        _overview_counts[key] = (monotonic() + _overview_count_seconds, value)
        _overview_counts.move_to_end(key)
        if len(_overview_counts) > _overview_count_capacity:
            _overview_counts.popitem(last=False)
    return value


@router.get('/overview')
def overview(owner: Owner):
    deadline = monotonic() + _overview_read_seconds
    result = {}
    try:
        return _read_overview(owner, deadline, result)
    except Exception as error:
        return result | {'connection': 'error', 'reason': _overview_reason(error)}


@router.get('/header')
def header(owner: Owner):
    # Desktop's scoped REST API transports JSON, not a binary response.
    artwork = Path(__file__).with_name('central-brain-banner.webp')
    return {'webp': b64encode(artwork.read_bytes()).decode('ascii')}


def _activity_reason(error):
    if isinstance(error, transport.ConnectorError):
        return 'confluence_unavailable'
    if isinstance(error, contracts.SetupError):
        return 'confluence_response_invalid'
    return _overview_reason(error)


def _activity_time(text):
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError('Missing time zone')
    return parsed.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _observation_pages(destination):
    rows, total, _ = destination.search_page(' AND label = "type-observation" ORDER BY lastmodified DESC',
                                             limit=activity_store.LIMIT, start=0,
                                             expand='content.space,content.history,content.metadata.labels')
    if len(rows) != min(total, activity_store.LIMIT):
        raise ValueError('Incomplete observation results')
    pages = []
    seen = set()
    for row in rows:
        content = row['content']
        page_id = contracts.numeric_id(content['id'])
        if page_id in seen:
            raise ValueError('Duplicate observation ID')
        seen.add(page_id)
        labels = search_v2.expanded_labels(content)
        title = ' '.join(content['title'][:255].split())
        if labels is None or not title:
            raise ValueError('Incomplete observation metadata')
        pages.append({'id': page_id, 'title': title, 'created': _activity_time(content['history']['createdDate']),
                      'modified': _activity_time(row['lastModified']),
                      'url': activity_store.page_url(destination.target.site, page_id),
                      'managed': ('global', 'cb-managed') in labels})
    return {'total': total, 'newest': pages[0]['modified'] if pages else None, 'pages': pages}


@router.get('/activity')
def activity(owner: Owner):
    deadline = monotonic() + _overview_read_seconds
    result = {'connection': 'unconfigured', 'history': {'status': 'unavailable'},
              'managed_pages': {'reason': 'connection_not_verified'}, 'observations': {'reason': 'connection_not_verified'}}
    try:
        try:
            config, generation = profile.configured()
        except contracts.SetupError:
            saved, _ = profile.setup_defaults()
            if saved is None:
                return result
            raise
        target = config.target
        scope = models.Scope.bind(get_hermes_home(), target)
        # Local and first: the user must see waiting findings even while Confluence is unreachable.
        result['delivery'] = watch.status(scope.profile_home, target)
        probe, destination = _overview_destination(target, deadline)
        key = activity_store.binding_key(scope, target, generation)
        managed = _cached_overview((key, owner, 'activity_managed'),
                                   partial(probe, lambda: {'total': _overview_count(destination, 'cb-managed')}),
                                   _activity_reason)
        observations = _cached_overview((key, owner, 'activity_observations'),
                                        partial(probe, partial(_observation_pages, destination)), _activity_reason)
        return {'connection': 'connected', 'delivery': result['delivery'], 'managed_pages': managed, 'observations': observations,
                'history_binding': key, 'history': activity_store.read_mirror(scope.profile_home, key)}
    except Exception as error:
        return result | {'connection': 'error', 'reason': _activity_reason(error)}


def _overview_destination(target, deadline, account=None):
    expected = target.binding
    client = _overview_probe(deadline, partial(profile.profile_client, expected))
    probe = partial(_overview_probe, deadline, client=client)
    binding, name = probe(client.account_info)
    if binding != expected:
        raise transport.ConnectionNeedsAttention('connection_binding_mismatch')
    if account is not None:
        account['account']['name'] = _account_name(name, binding)
        account['verified_identity'] = binding.identity
    return probe, probe(partial(setup.Destination, client, target))


def _read_overview(owner, deadline, result):
    try:
        config, generation = profile.configured()
    except contracts.SetupError as error:
        saved, _ = profile.setup_defaults()
        if saved is None:
            return {'configured': False}
        result.update(_overview_summary(saved, setup_error=str(error)))
        raise

    result.update(_overview_summary(config))
    result['writing_paused'] = _journal_paused(config, generation)
    target = config.target
    result['delivery'] = watch.status(get_hermes_home(), target)
    expected = target.binding
    probe, destination = _overview_destination(target, deadline, result)
    result['space']['name'] = destination.space_info['name']
    # Live identity and space checks always precede cache access.
    scope = (get_hermes_home().resolve(), owner, generation, expected, target.space_id, target.space_key)
    for field, label in [('managed_pages', 'cb-managed'), ('observations', 'type-observation'), ('space_pages', None)]:
        result[field] = _cached_count((*scope, label), partial(probe, partial(_overview_count, destination, label)))
    return result | {'connection': 'connected'}


def _overview_summary(config, *, setup_error=None):
    target = config.target
    data = config.to_dict()
    return {'configured': True, 'site': target.site, 'account': {'name': '', 'type': 'Service account'},
            'space': {'name': '', 'key': target.space_key, 'url': target.site + '/wiki/spaces/' + target.space_key},
            'features': {'recall': config.features.recall, 'auto_write': config.features.auto_write,
                         'auto_observe': config.features.auto_observe,
                         'memory_mirror_opt_in': profile.memory_mirror_opt_in()},
            'auto_write_block_reason': _write_block(config, setup_error), 'writing_paused': False,
            'ranker': data.get('ranker'), 'writer': data.get('writer'),
            'managed_pages': {'reason': 'connection_not_verified'}, 'observations': {'reason': 'connection_not_verified'},
            'space_pages': {'reason': 'connection_not_verified'}}


@router.post('/auto-observe')
def auto_observe_setting(payload: dict, owner: Owner):
    if payload.keys() != {'enabled'} or type(payload['enabled']) is not bool:
        return {'result': 'rejected', 'reason': 'invalid_auto_observe_setting'}
    try:
        return {'result': 'saved', 'enabled': profile.set_auto_observe(payload['enabled'])}
    except (contracts.SetupError, OSError):
        return {'result': 'unknown', 'reason': 'auto_observe_save_unconfirmed'}


@router.post('/status')
def select_account(payload: dict, owner: Owner):
    mode = payload.get('transport')
    if mode == 'service_account' and payload.keys() == {'transport', 'identity', 'site'}:
        return _status(owner, identity=payload['identity'], site=payload['site'])
    return _status_failure('invalid_connection_transport', _writing_paused())


def _status_failure(reason, paused):
    profile.report_connection_failure(reason)
    return {'connection': 'unavailable', 'reason': reason, 'nodes': contracts.NODES, 'writing_paused': paused}


def _account_name(name, binding):
    name = name.strip() if isinstance(name, str) else ''
    return '' if name == binding.account_id else name[:255]


def _status(owner, **selection):
    paused = _writing_paused()
    try:
        revision = profile.revision()
        client = profile.profile_client(**selection)
        binding, name = client.account_info()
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
            'nodes': contracts.NODES, 'writing_paused': paused, 'defaults': defaults,
            'account_name': _account_name(name, binding)}


@router.get('/spaces')
def spaces(draft: str, owner: Owner):
    try:
        _, client, binding = _draft(draft, owner)
    except ValueError:
        return _error('connection', 'Connection changed. Verify the service account again.')
    try:
        return {'ok': True, 'spaces': setup.discover_spaces(client, binding)}
    except transport.ConnectionNeedsAttention:
        return _error('connection', 'Connection needs attention. Verify the service account again.')
    except (OSError, ValueError):
        return _error('space', 'Could not list all current spaces. Retry or check the connection.')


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
