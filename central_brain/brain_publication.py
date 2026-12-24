"""Publish selected card findings using only the checked brain-profile binding."""
from contextlib import suppress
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
                    'A result with a message says what to do instead. '
                    'After a failed or not_due result, do not repeat the same call in this run; '
                    'close the card and the module parks it and tries again later.'),
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['index'],
                   'properties': {'index': {'type': 'integer', 'minimum': 0, 'maximum': auto_observe.MAX_LINES - 1},
                                  'node': {'type': 'string', 'enum': list(NODES)},
                                  'topic': {'type': 'string', 'maxLength': 64},
                                  'decline': {'type': 'string', 'enum': list(DECLINED)}}},
}
_CODE = re.compile(r'[a-z][a-z0-9_]{2,63}(?::[a-z0-9:_-]{1,80})?')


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


def _selection(args, text):
    """What the model can correct in the same run. Checked before the attempt begins, so it costs none."""
    node, topic = args.get('node'), args.get('topic')
    if args.keys() - {'index', 'node', 'topic'} or node not in NODES:
        raise ObservationError('invalid_brain_selection')
    if topic is not None and (not isinstance(topic, str) or len(topic) > 64
                              or not set(topic.split('-')) <= set(re.findall('[a-z0-9]+', text.lower()))):
        raise ObservationError('invalid_wiki_topic')
    return node, topic


def _publish(home, book, config, generation, task, digest, text, node, topic, alive):
    target = config.target
    if not config.write_enabled or target.binding.identity != BRAIN_IDENTITY:
        raise ObservationError('brain_binding_required')
    auto_observe.task_findings(task, target)
    if node not in target.nodes:
        raise ObservationError('invalid_brain_selection')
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
                              before_write=lambda: book.choose(digest, topic))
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


@auto_observe.best_effort('publication_activity_failed')
def _record(home, result, reason, page_id=None):
    config, generation = configured()
    key = activity.binding_key(Scope.bind(home, config.target), config.target, generation)
    activity.write(home, key, config.target.site, 'auto_observe', result, reason, page_id)


def _decline(home, book, key, digest, size, args):
    if args.keys() != {'index', 'decline'} or args['decline'] not in DECLINED:
        raise ObservationError('invalid_brain_selection')
    if not book.decline(key, digest, size, args['decline']):
        raise ObservationError('decline_after_publish')
    reason = 'declined_' + args['decline']
    _record(home, 'skipped', reason)
    return json.dumps({'result': 'declined', 'reason': reason})


def handle(args, **_kwargs):
    from hermes_constants import get_hermes_home

    if not worker_context():
        return json.dumps({'result': 'rejected', 'reason': 'brain_card_required'})
    home, number = get_hermes_home().resolve(), None
    try:
        task = auto_observe.current_task()
        if not _owns(task):
            raise ObservationError('brain_claim_required')
        package, index, book = delivery.accepted(task), args.get('index'), delivery.Ledger(home)
        if type(index) is not int or not 0 <= index < len(package.digests):
            raise ObservationError('invalid_brain_selection')
        key, digest, size = package.key, package.digests[index], len(set(package.digests))
        if 'decline' in args:
            return _decline(home, book, key, digest, size, args)
        _, text = auto_observe.read_body(package.body)[1][index]
        node, topic = _selection(args, text)
        known = book.outcome(key, digest)
        if known and known['result'] == 'declined':
            raise ObservationError('already_declined')
        page_id, duplicate = known and known['page_id'], True
        if page_id is None:
            number = book.begin(key, digest)
            if number is None:  # Neither a failure nor a refusal: nothing was sent, and the finding keeps waiting for its date.
                return json.dumps({'result': 'not_due', 'reason': 'publication_not_due'})
            config, generation = _setup()
            receipt = _publish(home, book, config, generation, task, digest, text, node, topic,
                               lambda: worker_context() and get_hermes_home().resolve() == home and _same_card(task))
            page_id, duplicate = receipt.page_id, receipt.duplicate
            # Before the model hears of success: without this result the card cannot close.
            book.confirm(key, digest, size, page_id, seen=duplicate)
    except Exception as error:
        # Never return the exception payload, card contents or connection details to a model.
        reason = failure_code(error)
        _logger.warning('Central Brain publication failed: %s (%s)', reason, type(error).__name__)
        if number is not None:
            with suppress(ObservationError):  # The attempt itself is noted already, and so is the next date.
                book.fail(key, digest, number, reason)
        _record(home, 'failed', reason)
        hint = {'message': delivery.EXPLAIN[reason]} if reason in delivery.EXPLAIN else {}
        return json.dumps({'result': 'failed', 'reason': reason} | hint, ensure_ascii=False)
    result, reason = ('skipped', 'already_published') if duplicate else ('written', 'published')
    _record(home, result, reason, page_id)
    return json.dumps({'result': result, 'reason': reason, 'page_id': page_id})
