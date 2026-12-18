"""Bounded Central Brain activity metadata and its profile-local mirror."""

from collections import OrderedDict, deque
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from threading import Lock
from types import ModuleType

from .contracts import RecallState
from .onboarding import numeric_id


LIMIT = 10
_CAPACITY = 128
_KINDS = ('recalls', 'writes')
_RECALL_SKIPS = ('trivial', 'slash_command', 'runtime', 'private_input')
_RECALL_REASONS = ('timeout', 'search_unavailable', *_RECALL_SKIPS)
_logger = logging.getLogger(__name__)

# Hermes imports the provider and dashboard under different module names. Explicitly
# share this state within one interpreter. A separate process has its own registry.
_registry = ModuleType('_hermes_central_brain_activity_v1')
_registry.lock = Lock()
_registry.bindings = OrderedDict()
_registry = sys.modules.setdefault(_registry.__name__, _registry)


def binding_key(scope, target, generation):
    binding = target.binding
    parts = (scope.profile_home, target.site, target.space_id, target.space_key, binding.identity,
             binding.account_id, binding.cloud_id, generation)
    return sha256(json.dumps(parts).encode()).hexdigest()


def page_url(site, page_id):
    return f'{site}/wiki/pages/viewpage.action?pageId={numeric_id(page_id)}'


def _mirror_path(home):
    return Path(home) / 'central-brain' / 'activity.json'


def _timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _bounded_rows(rows):
    if not isinstance(rows, list) or len(rows) > LIMIT:
        raise ValueError('invalid activity rows')
    return rows


def _read_recall(row):
    match row:
        case {'time': str(time), 'status': str(status), 'count': int(count), 'hits': list(hits)}:
            fields = {'time': time, 'status': status, 'count': count, 'hits': [_read_hit(hit) for hit in hits]}
            if row.get('reason') in _RECALL_REASONS:
                fields['reason'] = row['reason']
            return fields
    raise ValueError('invalid activity recall')


def _read_hit(hit):
    match hit:
        case {'id': str(page_id), 'title': str(title), 'url': str(url)}:
            return {'id': page_id, 'title': title, 'url': url}
    raise ValueError('invalid activity hit')


def _read_write(row):
    match row:
        case {'time': str(time), 'source': str(source), 'result': str(result), 'reason': str(reason), **extra}:
            fields = {'time': time, 'source': source, 'result': result, 'reason': reason}
        case _:
            raise ValueError('invalid activity write')
    if 'page_id' in extra or 'url' in extra:
        match extra:
            case {'page_id': str(page_id), 'url': str(url)}:
                fields.update(page_id=page_id, url=url)
            case _:
                raise ValueError('invalid activity write locator')
    return fields


def read_mirror(home, key):
    try:
        data = json.loads(_mirror_path(home).read_text(encoding='utf-8'))
        if not isinstance(data['binding'], str) or not isinstance(data['updated_at'], str):
            raise ValueError('invalid activity mirror metadata')
        if data['binding'] != key:
            return {'status': 'unavailable', 'reason': 'activity_binding_mismatch'}
        recalls = [_read_recall(row) for row in _bounded_rows(data['recalls'])]
        writes = [_read_write(row) for row in _bounded_rows(data['writes'])]
    except FileNotFoundError:
        return {'status': 'available', 'recalls': [], 'writes': [], 'no_activity_since_setup': True}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {'status': 'unavailable', 'reason': 'activity_mirror_unreadable'}
    return {'status': 'available', 'recalls': recalls, 'writes': writes}


def _rows(history):
    return {kind: list(rows) for kind, rows in history.items()}


def _persist(home, key, history):
    path = _mirror_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stream = NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                json.dump({'binding': key, 'updated_at': _timestamp(), **_rows(history)}, stream, separators=(',', ':'))
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    except OSError:
        _logger.warning('Central Brain activity: mirror_write_failed')


def _history(home, key):
    history = _registry.bindings.get(key)
    if history is None:
        saved = read_mirror(home, key)
        history = _registry.bindings[key] = {kind: deque(saved.get(kind, ()), maxlen=LIMIT) for kind in _KINDS}
    _registry.bindings.move_to_end(key)
    if len(_registry.bindings) > _CAPACITY:
        _registry.bindings.popitem(last=False)
    return history


def attach(home, key):
    with _registry.lock:
        _persist(home, key, _history(home, key))


def snapshot(key=None):
    with _registry.lock:
        history = _registry.bindings.get(key)
        if history is None:
            return {'status': 'unavailable'}
        return {'status': 'available', **deepcopy(_rows(history))}


def _record(home, key, kind, fields):
    with _registry.lock:
        history = _history(home, key)
        history[kind].appendleft({'time': _timestamp(), **fields})
        _persist(home, key, history)


def recall(home, key, site, result):
    if result.state == RecallState.DISABLED or result.reason == 'recursive':
        return
    hits = [{'id': hit.page_id, 'title': hit.title, 'url': page_url(site, hit.page_id)}
            for hit in result.sources]
    fields = {'status': result.state.value, 'count': len(hits), 'hits': hits}
    if result.reason in _RECALL_SKIPS:
        fields['reason'] = result.reason
    elif result.reason == 'timeout' or result.ranking_reason == 'ranker_timeout_or_busy':
        fields['reason'] = 'timeout'
    elif result.state == RecallState.UNAVAILABLE or result.ranking_reason == 'ranker_unavailable':
        fields['reason'] = 'search_unavailable'
    _record(home, key, 'recalls', fields)


def write(home, key, site, source, result, reason, page_id=None):
    fields = {'source': source, 'result': result, 'reason': reason}
    if page_id is not None:
        fields.update(page_id=page_id, url=page_url(site, page_id))
    _record(home, key, 'writes', fields)
