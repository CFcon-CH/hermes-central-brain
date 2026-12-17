"""Bounded, process-local Central Brain activity metadata."""

from collections import OrderedDict, deque
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import sys
from threading import Lock
from types import ModuleType

from .contracts import RecallState
from .onboarding import numeric_id


LIMIT = 10
_CAPACITY = 128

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


def _history(key):
    history = _registry.bindings.get(key)
    if history is None:
        history = _registry.bindings[key] = {kind: deque(maxlen=LIMIT) for kind in ('recalls', 'writes')}
    _registry.bindings.move_to_end(key)
    if len(_registry.bindings) > _CAPACITY:
        _registry.bindings.popitem(last=False)
    return history


def attach(key):
    with _registry.lock:
        _history(key)


def snapshot(key=None):
    with _registry.lock:
        history = _registry.bindings.get(key)
        if history is None:
            return {'status': 'unavailable'}
        return {'status': 'available', **{name: deepcopy(list(rows)) for name, rows in history.items()}}


def _record(key, kind, fields):
    time = datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    with _registry.lock:
        _history(key)[kind].appendleft({'time': time, **fields})


def recall(key, site, result):
    if result.state == RecallState.DISABLED:
        return
    hits = [{'id': hit.page_id, 'title': hit.title, 'url': page_url(site, hit.page_id)}
            for hit in result.sources]
    _record(key, 'recalls', {'status': result.state.value, 'count': len(hits), 'hits': hits})


def write(key, site, source, result, reason, page_id=None):
    fields = {'source': source, 'result': result, 'reason': reason}
    if page_id is not None:
        fields.update(page_id=page_id, url=page_url(site, page_id))
    _record(key, 'writes', fields)
