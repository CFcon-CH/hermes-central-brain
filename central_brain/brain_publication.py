"""Publish selected card findings using only the checked brain-profile binding."""
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5

from . import activity, auto_observe, delivery
from .contracts import Finding, Scope
from .observation_runtime import Journal
from .observation_writer import MAX_CANDIDATES, ObservationError, revisions
from .onboarding import NODES, SetupError
from .profile_setup import configured, profile_client
from .publisher_v2 import Publisher
from .search import SearchFailure
from .search_v2 import ConnectorSearch, WRITE_INVENTORY_WARN
from .service_transport import client_budget
from .transport import BRAIN_IDENTITY, ConnectionNeedsAttention, ConnectorError

TOOL = 'central_brain_publish'
_logger = logging.getLogger(__name__)
# Reasons in the content only. "Could not verify it" is none: a finding is stored as assumed, and a worker without
# read tools would refuse everything with it.
DECLINED = ('not_durable', 'out_of_scope')
SCHEMA = {
    'name': TOOL,
    'description': ('Publish one selected finding from the current Central Brain card. Omit topic for an immutable '
                    'observation. For a wiki merge supply the stable lowercase topic slug, using only words in '
                    'the selected finding. Choose before the first call: a finding is stored on exactly one page, and '
                    'once a write may have been sent, every later call completes that first choice. '
                    'The module itself verifies the card, the destination, existing pages and duplicates, and resolves '
                    'any replacement. You need no Confluence read tools for it, and an unverified or relayed finding is '
                    'stored as assumed, so neither is a reason to leave one out. '
                    'Every finding needs a result before the card can close: publish it with a node, or decline it '
                    'when its content is not durable or out of scope. A draft in a comment is no result. '
                    'A card with a declined finding ends with kanban_block, so that a person sees it. '
                    'After a failed result, do not retry more than once in this run; '
                    'close the card and the module parks it and tries again later.'),
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['index'],
                   'properties': {'index': {'type': 'integer', 'minimum': 0, 'maximum': auto_observe.MAX_LINES - 1},
                                  'node': {'type': 'string', 'enum': list(NODES)},
                                  'topic': {'type': 'string', 'maxLength': 64},
                                  'decline': {'type': 'string', 'enum': list(DECLINED)}}},
}
_CODE = re.compile(r'[a-z][a-z0-9_]{2,63}(?::[a-z0-9:_-]{1,80})?')
# The model can correct these in the same run, so they are not failed deliveries.
_WRONG_ARGUMENTS = ('invalid_brain_selection', 'invalid_wiki_topic', 'decline_after_publish')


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
    return node, topic, text


def _publish(home, config, generation, task, args, alive):
    target = config.target
    if not config.write_enabled or target.binding.identity != BRAIN_IDENTITY:
        raise ObservationError('brain_binding_required')
    node, topic, text = _selection(args, auto_observe.task_findings(task, target), target)
    digest, book = delivery.finding_digest(auto_observe.destination_key(target), text), delivery.Ledger(home)
    # The identity of a publication belongs to the finding. A repeated call may not move it to another page.
    topic = book.choice(digest, topic)
    scope = Scope.bind(home, target)
    journal = Journal(home)
    deadline = time.monotonic() + 65

    def bound():
        return alive() and configured() == (config, generation)

    def current():
        return bound() and not journal.suspended(generation)

    if not bound() or not journal.recoverable(generation):
        raise ObservationError('brain_publication_paused')
    client = profile_client(target.binding, is_current=current,
                            suspend=lambda: journal.suspend(generation, client.hold_reason))
    with client_budget(client, deadline):
        _prove_binding(client, target.binding, journal, generation)
        search = ConnectorSearch(config, scope, client, None, for_write=True)
        related = search.brain_related(text, deadline - 20, MAX_CANDIDATES if topic is None else 0)
        if search.inventory_total >= WRITE_INVENTORY_WARN:
            _logger.warning('Central Brain publication: inventory_near_limit')
        # The same on every card and machine, so the page can be found by its text before it has any label.
        marker = str(uuid5(NAMESPACE_URL, 'central-brain:finding:' + digest))
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        finding = Finding(text, 'assumed', node, 'brain-auto-observe', marker, stamp, 'brain', revisions(text), related)
        key = auto_observe._hash((auto_observe.destination_key(target), 'wiki' if topic else 'observation', topic or text))
        # The title was read directly just before, so an expired reservation cannot hide a landed create.
        publisher = Publisher(config, scope, client, reserve=journal.reserve_again, reserved_reason='publication_in_progress',
                              before_write=lambda: book.commit_to(task.id, digest, topic))
        return publisher.publish_brain(scope, finding, key, deadline, topic=topic, holding=search.holding)


def _prove_binding(client, expected, journal, generation):
    """A fresh tenant and account proof, required before any write and before a recoverable hold is lifted."""
    try:
        matches = client.identity() == expected
    except ConnectionNeedsAttention as error:
        if str(error) != 'connection_binding_mismatch':
            raise
        matches = False
    if not matches:
        journal.suspend(generation, 'connection_binding_mismatch')
        raise ConnectionNeedsAttention('connection_binding_mismatch')
    if not journal.release(generation):
        raise ObservationError('brain_publication_paused')


def failure_code(error):
    """A stable code for logs, status and the model. Never the exception text of an unknown error."""
    if isinstance(error, TimeoutError):
        return 'timeout'
    if isinstance(error, (SetupError, SearchFailure, ConnectorError)):
        code = str(error)
        return code if _CODE.fullmatch(code) else 'confluence_response_invalid'
    return 'profile_io_error' if isinstance(error, OSError) else 'unexpected_error'


def _setup():
    try:
        return configured()
    except SetupError as error:
        code = str(error)
        raise ObservationError(code if _CODE.fullmatch(code) else 'setup_required') from None


def _selected(task, args):
    """The ledger key of the chosen finding, or None when the call does not name one."""
    index = args.get('index')
    digests = delivery.package_digests(task)
    return digests[index] if type(index) is int and 0 <= index < len(digests) else None


@auto_observe.best_effort('publication_activity_failed')
def _record(home, result, reason, page_id=None):
    config, generation = configured()
    key = activity.binding_key(Scope.bind(home, config.target), config.target, generation)
    activity.write(home, key, config.target.site, 'auto_observe', result, reason, page_id)


@auto_observe.best_effort('delivery_ledger_failed')
def _record_failure(home, card, digest, reason):
    if digest is not None and reason not in _WRONG_ARGUMENTS:
        delivery.Ledger(home).fail(card, digest, reason, delivery.worker_run())


def _decline(home, card, digest, args):
    if digest is None or args.keys() != {'index', 'decline'} or args['decline'] not in DECLINED:
        raise ObservationError('invalid_brain_selection')
    if not delivery.Ledger(home).decline(card, digest):
        raise ObservationError('decline_after_publish')
    reason = 'declined_' + args['decline']
    _record(home, 'skipped', reason)
    return json.dumps({'result': 'declined', 'reason': reason})


def handle(args, **_kwargs):
    from hermes_constants import get_hermes_home

    if not worker_context():
        return json.dumps({'result': 'rejected', 'reason': 'brain_card_required'})
    home, task, digest = get_hermes_home().resolve(), None, None
    try:
        task = auto_observe.current_task()
        if not _owns(task):
            raise ObservationError('brain_claim_required')
        digest = _selected(task, args)
        if 'decline' in args:
            return _decline(home, task.id, digest, args)
        config, generation = _setup()
        receipt = _publish(home, config, generation, task, args,
                           lambda: worker_context() and get_hermes_home().resolve() == home
                           and _same_card(task))
        # Before the model hears of success: without this row the card cannot close.
        delivery.Ledger(home).confirm(task.id, digest, receipt.page_id, seen=receipt.duplicate)
    except Exception as error:
        # Never return the exception payload, card contents or connection details to a model.
        reason = failure_code(error)
        _logger.warning('Central Brain publication failed: %s (%s)', reason, type(error).__name__)
        _record_failure(home, task and task.id, digest, reason)
        _record(home, 'failed', reason)
        return json.dumps({'result': 'failed', 'reason': reason})
    result, reason = ('skipped', 'already_published') if receipt.duplicate else ('written', 'published')
    _record(home, result, reason, receipt.page_id)
    return json.dumps({'result': result, 'reason': reason, 'page_id': receipt.page_id})
