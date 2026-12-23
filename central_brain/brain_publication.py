"""Publish selected card findings using only the checked brain-profile binding."""
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from functools import partial
from uuid import NAMESPACE_URL, uuid5

from . import activity, auto_observe
from .contracts import Finding, Scope
from .observation_runtime import Journal
from .observation_writer import MAX_CANDIDATES, ObservationError, revisions
from .onboarding import NODES
from .profile_setup import configured, profile_client
from .publisher_v2 import Publisher
from .search_v2 import ConnectorSearch, WRITE_INVENTORY_WARN
from .service_transport import client_budget
from .transport import BRAIN_IDENTITY, ConnectionNeedsAttention

TOOL = 'central_brain_publish'
_logger = logging.getLogger(__name__)
SCHEMA = {
    'name': TOOL,
    'description': ('Publish one selected finding from the current Central Brain card. Omit topic for an immutable '
                    'observation. For a wiki merge supply the stable lowercase topic slug, using only words in '
                    'the selected finding. The module verifies the destination and resolves any replacement.'),
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['index', 'node'],
                   'properties': {'index': {'type': 'integer', 'minimum': 0, 'maximum': auto_observe.MAX_LINES - 1},
                                  'node': {'type': 'string', 'enum': list(NODES)},
                                  'topic': {'type': 'string', 'maxLength': 64}}},
}


def worker_context():
    from hermes_cli.profiles import current_profile_name

    return current_profile_name() == 'brain' and bool(os.environ.get('HERMES_KANBAN_TASK'))


def _owns(task):
    return (task is not None and task.current_run_id is not None and bool(task.claim_lock)
            and str(task.current_run_id) == os.environ.get('HERMES_KANBAN_RUN_ID')
            and task.claim_lock == os.environ.get('HERMES_KANBAN_CLAIM_LOCK'))


def _same_card(original):
    now = auto_observe.current_task()
    keys = ('status', 'body', 'title', 'assignee', 'idempotency_key', 'model_override', 'provider_override')
    return _owns(now) and all(getattr(now, key) == getattr(original, key) for key in keys)


def _selection(args, findings, target):
    index, node, topic = args.get('index'), args.get('node'), args.get('topic')
    if (args.keys() - {'index', 'node', 'topic'} or type(index) is not int or not 0 <= index < len(findings)
            or not isinstance(node, str) or node not in target.nodes):
        raise ObservationError('invalid_brain_selection')
    _, text = findings[index]
    if topic is not None and (not isinstance(topic, str) or len(topic) > 64
                              or not set(topic.split('-')) <= set(re.findall('[a-z0-9]+', text.lower()))):
        raise ObservationError('invalid_wiki_topic')
    return index, node, topic, text


def _publish(home, config, generation, task, args, alive):
    target = config.target
    if not config.write_enabled or target.binding.identity != BRAIN_IDENTITY:
        raise ObservationError('brain_binding_required')
    index, node, topic, text = _selection(args, auto_observe.task_findings(task, target), target)
    scope = Scope.bind(home, target)
    journal = Journal(home)
    deadline = time.monotonic() + 65

    def current():
        return alive() and configured() == (config, generation) and not journal.suspended(generation)

    if not current():
        raise ObservationError('brain_publication_paused')
    client = profile_client(target.binding, is_current=current, suspend=partial(journal.suspend, generation))
    with client_budget(client, deadline):
        if client.identity() != target.binding:
            journal.suspend(generation)
            raise ConnectionNeedsAttention('connection_binding_mismatch')
        search = ConnectorSearch(config, scope, client, None, for_write=True)
        related = search.brain_related(text, deadline - 20, MAX_CANDIDATES if topic is None else 0)
        if search.inventory_total >= WRITE_INVENTORY_WARN:
            _logger.warning('Central Brain publication: inventory_near_limit')
        turn = str(uuid5(NAMESPACE_URL, f'{task.idempotency_key}:{index}'))
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        finding = Finding(text, 'assumed', node, 'brain-auto-observe', turn, stamp, 'brain', revisions(text), related)
        key = auto_observe._hash((auto_observe.destination_key(target), 'wiki' if topic else 'observation', topic or text))
        return Publisher(config, scope, client, reserve=journal.reserve).publish_brain(scope, finding, key,
                                                                                       deadline, topic=topic)


@auto_observe.best_effort('publication_activity_failed')
def _record_receipt(home, target, generation, receipt, result, reason):
    key = activity.binding_key(receipt.scope, target, generation)
    activity.write(home, key, target.site, 'auto_observe', result, reason, receipt.page_id)


def handle(args, **_kwargs):
    from hermes_constants import get_hermes_home

    if not worker_context():
        return json.dumps({'result': 'rejected', 'reason': 'brain_card_required'})
    try:
        home = get_hermes_home().resolve()
        config, generation = configured()
        task = auto_observe.current_task()
        if not _owns(task):
            raise ObservationError('brain_claim_required')
        receipt = _publish(home, config, generation, task, args,
                           lambda: worker_context() and get_hermes_home().resolve() == home
                           and _same_card(task))
    except Exception:
        # Never return the exception payload, card contents or connection details to a model.
        return json.dumps({'result': 'failed', 'reason': 'publication_unconfirmed'})
    result, reason = ('skipped', 'already_published') if receipt.duplicate else ('written', 'published')
    _record_receipt(home, config.target, generation, receipt, result, reason)
    return json.dumps({'result': result, 'reason': reason, 'page_id': receipt.page_id})
