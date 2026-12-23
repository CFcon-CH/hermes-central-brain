"""Versioned, add-only publication through the bound Hermes connection."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from functools import partial
import re
import sys
from html import escape, unescape
from pathlib import Path

from .contracts import PublicationReceipt, Scope
from .memory_mirror import brief_digest
from .observation_writer import (OBSERVATION_LABEL, ObservationError, observation_labels, observation_title,
                                 remaining, safe_candidate, valid_finding)
from .onboarding import SetupError, cql_string, numeric_id, obj
from .service_transport import ServiceConfluence, client_budget
from .setup_v2 import Destination
from .transport import ConnectionNeedsAttention, ConnectorError, LabelConflict

OUTDATED = 'outdated'
EVIDENCE_STATE_PREFIX = 'Evidence state: '
OUTDATED_LINE = EVIDENCE_STATE_PREFIX + OUTDATED
MARKER = 'Central Brain observation v2'
MANAGED_LABEL = 'cb-managed'
WIKI_LABEL = 'type-wiki'
WIKI_FACT = 'Wiki finding: '
WIKI_TITLE = 'Central Brain wiki: '
WIKI_TOPIC = re.compile(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*')
STATES = ('assumed', 'confirmed', 'reconfirmed', OUTDATED)
STATE_PREFIX = 'cb-state-'
MAX_STATE_NUMBER = 999_999_999
AUTHOR_UNVERIFIED = 'publication_author_unverified'
RECONFIRMATION = 'Reconfirmed withdrawal sequence: '
MIRROR_WITHDRAWAL = 'Mirror withdrawal sequence: '
TERMINAL_WITHDRAWAL = 'Terminal withdrawal event: '
_STATE_LABEL = re.compile(STATE_PREFIX + r'([1-9][0-9]{0,8})-(assumed|confirmed|outdated)')
_WITHDRAWAL = re.compile(
    RECONFIRMATION + r'(0|[1-9][0-9]{0,8}) for event ([0-9a-f]{64}) at version ([1-9][0-9]{0,18})'
)
_TERMINAL_WITHDRAWAL = re.compile(TERMINAL_WITHDRAWAL + r'([0-9a-f]{64}) at version ([1-9][0-9]{0,18})')
_MIRROR_WITHDRAWAL = re.compile(MIRROR_WITHDRAWAL + r'([1-9][0-9]{0,8}) at version ([1-9][0-9]{0,18})')


def latest_state(labels):
    """Return the highest number and its state (None on ambiguity or no state)."""
    number = 0
    states = {OUTDATED} if OUTDATED in labels else set()
    for label in labels:
        if not label.startswith(STATE_PREFIX):
            continue
        match = _STATE_LABEL.fullmatch(label)
        if match is None:
            return MAX_STATE_NUMBER + 1, None  # Reserved namespace with an unprovable sequence.
        index = int(match[1])
        if index > number:
            number, states = index, set()
        if index == number:
            states.add(match[2])
    return number, next(iter(states)) if len(states) == 1 else None


def global_labels(labels):
    return {name for prefix, name in labels if prefix == 'global'}


def numbered_state(state):
    return 'confirmed' if state == 'reconfirmed' else state


def runtime_label():
    return 'runtime-hermes-mac' if sys.platform == 'darwin' else 'runtime-hermes-win'


def managed_content(page):
    storage = obj(obj(page.get('body')).get('storage')).get('value')
    if not isinstance(storage, str) or len(storage) > 8192 or '<!' in storage:
        return None
    # Accept only the flat generated paragraph format, not arbitrary or user-edited markup.
    offset = 0
    lines = []
    for block in re.finditer(r'<p(?: [^<>]+)?>([^<]*)</p>', storage):
        if storage[offset:block.start()].strip():
            return None
        lines.append(unescape(block[1]).strip())
        offset = block.end()
    if storage[offset:].strip():
        return None
    if len(lines) >= 6 and lines[0] == MARKER and lines[1].startswith('Finding: '):
        state = lines[2].removeprefix(EVIDENCE_STATE_PREFIX)
        if state in STATES:
            return tuple(lines)
    return None


def is_wiki_title(title):
    return title.startswith(WIKI_TITLE) and WIKI_TOPIC.fullmatch(title[len(WIKI_TITLE):]) is not None


def managed_facts(content):
    """Every finding a managed page holds: its own, and on a wiki page those it had before."""
    return (content[1].removeprefix('Finding: '),
            *(line[len(WIKI_FACT):] for line in content[6:] if line.startswith(WIKI_FACT)))


def content_lines(finding, state, page_id=None, *, memory=False, duplicate_cleanup=False):
    links = tuple('Related page ID: ' + item for item in finding.related_page_ids if item != page_id)
    origin = 'a Hermes memory write' if memory else 'a Hermes reply'
    provenance = 'Origin: relayed from ' + origin + ', extracted by ' + finding.writer
    if duplicate_cleanup:
        provenance = 'Origin: Central Brain duplicate reconciliation'
    elif memory and finding.outdated:
        provenance = 'Origin: relayed from a Hermes memory write; withdrawn by Central Brain'
    return (MARKER, 'Finding: ' + finding.observation, EVIDENCE_STATE_PREFIX + state,
            provenance,
            source_line(finding.session_id, finding.turn_id),
            'Timestamp: ' + finding.observed_at,
            *('Revision: ' + value for value in finding.revisions), *links)


def source_line(session_id, turn_id):
    return f'Source: Hermes session {session_id}, turn {turn_id}'


def storage(lines):
    value = ''.join('<p>' + escape(line).replace('`', '&#96;') + '</p>' for line in lines)
    return {'representation': 'storage', 'value': value}


def page_version(page):
    version = obj(page.get('version')).get('number')
    if type(version) is not int or version < 1:
        raise ObservationError('invalid_page_version')
    return version


@contextmanager
def publication_errors(*, enabled=True):
    if not enabled:
        yield
        return
    try:
        yield
    except (ObservationError, ConnectionNeedsAttention):
        raise
    except (ConnectorError, SetupError, TypeError, KeyError, RecursionError):
        raise ObservationError('publication_unconfirmed') from None


class Publisher:
    def __init__(self, config, scope, client, *, reserve, legacy_turn_id=None,
                 reserved_reason='publication_reconciliation_required', before_write=lambda: None):
        self.config, self.scope, self.client, self.reserve = config, scope, client, reserve
        self.before_write = before_write
        self.reserved_reason = reserved_reason
        self.legacy_turn_id = legacy_turn_id

    def publish(self, scope, finding, *, idempotency_key, deadline):
        publication = self.prepare(scope, finding, idempotency_key, deadline)
        with publication_errors(), client_budget(self.client, deadline):
            return publication.run()

    def publish_brain(self, scope, finding, key, deadline, *, topic, holding=()):
        """``holding`` names managed pages whose verified content already has this finding."""
        if finding.replace_page_id is not None or finding.outdated or finding.reconfirmed:
            raise ObservationError('invalid_brain_publication')
        if topic is not None and (len(topic) > 64 or not WIKI_TOPIC.fullmatch(topic)):
            raise ObservationError('invalid_wiki_topic')
        publication = self.prepare(scope, finding, key, deadline)
        with client_budget(self.client, deadline):  # The caller reports the actual reason code.
            return publication.run_brain(topic, holding)

    def prepare(self, scope, finding, idempotency_key, deadline):
        target = self.config.target
        if not self.config.features.auto_write or scope != self.scope or scope != Scope.bind(Path(scope.profile_home), target):
            raise ObservationError('publication_disabled_or_wrong_scope')
        if not valid_finding(finding, target.nodes) or not re.fullmatch('[0-9a-f]{64}', idempotency_key):
            raise ObservationError('invalid_publication')
        if finding.replace_page_id is not None and finding.replace_page_id not in finding.related_page_ids:
            raise ObservationError('invalid_replacement_target')
        return _Publication(self, finding, idempotency_key, deadline)

    def page_url(self, page_id):
        return f'{self.config.target.site}/wiki/pages/viewpage.action?pageId={page_id}'

    def receipt(self, page_id, key, duplicate):
        return PublicationReceipt(self.scope, page_id, self.page_url(page_id), key, duplicate)

    def verify_pending(self, verify):
        """Run the complete verifier for a previously attempted body mutation."""
        with self.client.proof() if isinstance(self.client, ServiceConfluence) else nullcontext():
            return verify()

    def proof_error(self, reason):
        error = ConnectionNeedsAttention if isinstance(self.client, ServiceConfluence) else ObservationError
        return error(reason)

    def authored_page(self, destination, page_id, number, *, created=False):
        if not isinstance(self.client, ServiceConfluence):
            return destination.page(page_id)
        try:
            page = destination.page(page_id)
            author = page.get('authorId') if created else obj(page.get('version')).get('authorId')
            if author == self.config.target.binding.account_id and page_version(page) == number:
                return page
        except ConnectionNeedsAttention:
            raise
        except (ValueError, TimeoutError):
            pass
        raise ConnectionNeedsAttention(AUTHOR_UNVERIFIED)


class _Publication:
    def __init__(self, owner, finding, key, deadline):
        self.owner, self.finding, self.key, self.deadline = owner, finding, key, deadline
        self.target = owner.config.target
        self.parent = self.target.nodes[finding.node]
        self.title = observation_title(finding.observation)
        self.legacy_source = (source_line(finding.session_id, owner.legacy_turn_id)
                              if owner.legacy_turn_id is not None else None)
        self.state = OUTDATED if finding.outdated else 'reconfirmed' if finding.reconfirmed else finding.evidence
        self.observed_state_number = 0
        self.reconfirmation_version: int | None = None
        self.update_version: int | None = None

    def write(self, operation, verify, **args):
        remaining(self.deadline)
        self.owner.before_write()
        client = self.owner.client
        if isinstance(client, ServiceConfluence):
            return client.write(self.target.binding, operation, args, verify=verify)
        return verify(client.write(self.target.binding, operation, args))

    def match(self, destination):
        rows, more = destination.search(' AND title = ' + cql_string(self.title), limit=2)
        ids = [numeric_id(row['content']['id']) for row in rows]
        if more or len(ids) > 1:
            raise ObservationError('ambiguous_fact')
        explicit = self.finding.replace_page_id
        if explicit is not None and ids and ids[0] != explicit:
            raise ObservationError('ambiguous_fact')
        return explicit or (ids[0] if ids else None)

    def run(self):
        remaining(self.deadline)
        destination = Destination(self.owner.client, self.target, publication=True)
        destination.node(self.finding.node, self.parent)
        page_id = self.match(destination)
        for related in self.finding.related_page_ids:
            destination.page(related)
        return self.commit(destination, page_id)

    def run_brain(self, topic, holding=()):
        remaining(self.deadline)
        destination = Destination(self.owner.client, self.target, publication=True)
        destination.node(self.finding.node, self.parent)
        own = self.title
        if topic is not None:
            self.title = WIKI_TITLE + topic
        # Not the search index: a retry must see a page whose create reply was lost a moment ago.
        titled = destination.titled(self.title)
        if len(titled) > 1:
            raise ObservationError('ambiguous_fact')
        receipt = self._already_there(destination, titled, holding, () if topic is None else destination.titled(own))
        if receipt is not None:
            return receipt
        for related in self.finding.related_page_ids:
            destination.page(related)
        labels = self._kind_labels(self.title)
        if not titled:
            return self.commit(destination, None, extra_labels=labels)
        page_id, = titled
        page, previous, names = self._managed(destination, page_id)
        if not self._current(page, previous, names):
            raise ObservationError('not_a_current_managed_topic')
        if topic is None:
            raise ObservationError('title_conflict')
        if numeric_id(page.get('parentId')) != self.parent:
            raise ObservationError('not_a_current_managed_topic')
        facts = managed_facts(previous)
        if len(facts) >= 8 or not all(safe_candidate(fact) for fact in facts):
            raise ObservationError('wiki_merge_unavailable')
        self.finding = replace(self.finding, replace_page_id=page_id)
        return self.commit(destination, page_id, expected=page, extra_labels=labels,
                           body_suffix=tuple(WIKI_FACT + fact for fact in facts))

    def _already_there(self, destination, *candidates):
        """Finish or confirm the one page that has this finding, whichever kind or topic an earlier attempt chose.

        That attempt may have run on another machine, or its reply was lost before the page got a label. So besides
        both possible titles and the verified inventory, the digest label and the marker in the page text are searched.
        """
        for page_id in dict.fromkeys(page_id for group in candidates for page_id in group):
            if (receipt := self._confirm(destination, page_id)) is not None:
                return receipt
        rows, more = destination.search(
            f' AND (label = {cql_string(self._digest_label())} OR text ~ {cql_string(self.finding.turn_id)})', limit=2)
        ids = [numeric_id(row['content']['id']) for row in rows]
        if more or len(ids) > 1:
            raise ObservationError('ambiguous_fact')
        if not ids:
            return None
        receipt = self._confirm(destination, ids[0])
        if receipt is None:
            raise ObservationError('not_a_current_managed_topic')
        return receipt

    def _confirm(self, destination, page_id):
        page, content, names = self._managed(destination, page_id)
        if content is None or self.finding.observation not in managed_facts(content):
            return None
        # A retry may name another node than the attempt that created the page; any mapped parent is ours.
        if self._mapped(page) and self._unfinished_create(page, content, names):
            self.add_labels(destination, page_id, page, extra_labels=self._kind_labels(page['title']))
            return self.owner.receipt(page_id, self.key, False)
        if not self._current(page, content, names):
            raise ObservationError('not_a_current_managed_topic')
        self._same_revision(destination, page_id, page)
        return self.owner.receipt(page_id, self.key, True)

    def _digest_label(self):
        return 'cb-digest-' + brief_digest(self.finding.observation)

    def _kind_labels(self, title):
        return (WIKI_LABEL,) if is_wiki_title(title) else (self._digest_label(),)

    @staticmethod
    def _managed(destination, page_id):
        page = destination.page(page_id)
        return page, managed_content(page), global_labels(destination.labels(page_id))

    def _mapped(self, page):
        return numeric_id(page.get('parentId')) in self.target.nodes.values()

    def _current(self, page, content, names):
        kind = WIKI_LABEL if is_wiki_title(page['title']) else OBSERVATION_LABEL
        return (content is not None and content[2] != OUTDATED_LINE and self._mapped(page)
                and {MANAGED_LABEL, kind} <= names and latest_state(names)[1] in ('confirmed', 'assumed'))

    def _unfinished_create(self, page, content, names):
        """Our own first revision with exactly this finding, whose label step never happened."""
        account = self.target.binding.account_id
        return (MANAGED_LABEL not in names and latest_state(names) == (0, None)
                and content[1] == 'Finding: ' + self.finding.observation and content[2] == EVIDENCE_STATE_PREFIX + self.state
                and page_version(page) == 1 and page.get('authorId') == account
                and obj(page.get('version')).get('authorId') == account)

    def commit(self, destination, page_id, *, memory=False, expected=None, sequence=None, extra_labels=(),
               duplicate_cleanup=False, body_suffix=()):
        if page_id is None and self.state in (OUTDATED, 'reconfirmed'):
            raise ObservationError('evidence_change_has_no_existing_fact')
        lines = content_lines(self.finding, self.state, page_id, memory=memory, duplicate_cleanup=duplicate_cleanup)
        lines += body_suffix
        if body_suffix and len(storage(lines)['value']) > 8192:
            raise ObservationError('wiki_merge_unavailable')
        if sequence is not None:
            lines = (*lines[:6], withdrawal_marker(sequence, page_version(expected) + 1), *lines[6:])
        duplicate = False
        if page_id is None:
            if not self.owner.reserve(self.key, self.deadline):
                raise ObservationError(self.owner.reserved_reason)

            def verify_create(response):
                locator = numeric_id(response.get('id'))
                return locator, self._verified_page(destination, locator, lines, created=True)

            page_id, page = self.write('CREATE_PAGE', verify_create, title=self.title, spaceId=self.target.space_id,
                                       parentId=self.parent, body={'storage': storage(lines)})
        else:
            duplicate, page = self._update(destination, page_id, lines, expected=expected, sequence=sequence)
        self.add_labels(destination, page_id, page, extra_labels=extra_labels, sequence=sequence)
        return self.owner.receipt(page_id, self.key, duplicate)

    def _verified_page(self, destination, page_id, lines, *, created=False, duplicate=False, expected=None):
        number = 1 if created else self.update_version
        page = (destination.page(page_id) if number is None
                else self.owner.authored_page(destination, page_id, number, created=created))
        if numeric_id(page.get('parentId')) != self.parent or page.get('title') != self.title:
            raise ObservationError('publication_readback_mismatch')
        if self.reconfirmation_version is not None and page_version(page) != self.reconfirmation_version:
            raise ObservationError('publication_labels_unconfirmed' if duplicate else 'publication_readback_mismatch')
        if managed_content(page) != lines:
            raise ObservationError('publication_readback_mismatch')
        if expected is not None and page_version(page) != page_version(expected) + (not duplicate):
            raise ObservationError('publication_readback_mismatch')
        return page

    def _duplicate_page(self, destination, page_id, lines, expected):
        verify = partial(self._verified_page, destination, page_id, lines, duplicate=True, expected=expected)
        return True, verify() if self.update_version is None else self.owner.verify_pending(verify)

    def _update(self, destination, page_id, lines, *, expected=None, sequence=None):
        page = destination.page(page_id)
        if expected is not None and not matching_revision(page, expected):
            raise ObservationError('publication_readback_mismatch')
        previous = managed_content(page)
        if previous is None or numeric_id(page.get('parentId')) != self.parent:
            raise ObservationError('not_a_managed_fact_in_mapped_parent')
        number, state = latest_state(global_labels(destination.labels(page_id)))
        if sequence is not None and (number + 1 != sequence or state == OUTDATED):
            raise ObservationError('publication_state_sequence_unavailable')
        self._check_sequence(number, advance=state != numbered_state(self.state))
        withdrawn = state == OUTDATED or previous[2] == OUTDATED_LINE or (number > 0 and state is None)
        if withdrawn and self.state not in (OUTDATED, 'reconfirmed'):
            raise ObservationError('reconfirmation_requires_current_evidence')
        self.title = page['title']  # Preserve the stable title, page ID, and existing links to the page.
        if self.state != 'reconfirmed' and previous[:3] == lines[:3]:
            if self.state == OUTDATED and sequence is None:
                self._bind_withdrawal_replay(previous, lines[4])
            return self._duplicate_page(destination, page_id, previous, expected)
        if self.finding.replace_page_id is None and previous[1] != lines[1]:
            raise ObservationError('title_conflict')
        binding = self._event_binding(previous, lines[4]) if self.state == 'reconfirmed' else None
        if binding is not None:
            self.observed_state_number, self.reconfirmation_version = binding
            self.update_version = self.reconfirmation_version
            return self._duplicate_page(destination, page_id, previous, expected)
        version = page_version(page)
        if self.state == 'reconfirmed':
            if state != OUTDATED:
                raise ObservationError('reconfirmation_requires_outdated_label')
            self._require_new_event(destination, page_id, version, lines[4])
            self.observed_state_number = number
            self.reconfirmation_version = version + 1
            marker = f'{RECONFIRMATION}{number} for event {self.key} at version {self.reconfirmation_version}'
            lines = (*lines[:6], marker, *lines[6:])
        elif self.state == OUTDATED and sequence is None:
            marker = f'{TERMINAL_WITHDRAWAL}{self.key} at version {version + 1}'
            lines = (*lines[:6], marker, *lines[6:])
        self.update_version = version + 1
        verify = partial(self._verified_page, destination, page_id, lines, expected=expected)
        try:
            page = self.write('UPDATE_PAGE', lambda _: verify(), id=page_id, title=self.title,
                              spaceId=self.target.space_id, body=storage(lines), version={'number': version + 1})
        except ConnectionNeedsAttention:
            raise
        except ConnectorError:
            # Re-read without retrying the write. Never overwrite a concurrent different update.
            if managed_content(destination.page(page_id)) != lines:
                raise ObservationError('update_reconciliation_required') from None
            page = verify()
        return False, page

    def _bind_withdrawal_replay(self, content, source):
        marker = _TERMINAL_WITHDRAWAL.fullmatch(''.join(content[6:7]))
        if marker is not None and marker[1] == self.key:
            self.update_version = int(marker[2])
        elif content[4] in (source, self.legacy_source) and isinstance(self.owner.client, ServiceConfluence):
            # A same-source body without the matching binding cannot prove this event's revision.
            self.owner.client.pause(AUTHOR_UNVERIFIED)

    def _event_binding(self, content, source):
        if content[2] != 'Evidence state: reconfirmed':
            return None
        if content[4] == self.legacy_source:
            # The pre-UID writer collapsed all identical directives in a session. A new
            # key cannot prove this is a different occurrence, even with a keyed old body.
            raise ObservationError('publication_labels_unconfirmed')
        marker = _WITHDRAWAL.fullmatch(''.join(content[6:7]))
        if marker is not None:
            return (int(marker[1]), int(marker[3])) if marker[2] == self.key else None
        if content[4] == source:
            # Pre-key revisions never prove that this same turn can repair a label.
            raise ObservationError('publication_labels_unconfirmed')
        return None

    def _require_new_event(self, destination, page_id, version, source):
        # The managed body can change again even when a label write failed. Confluence's
        # version history retains the first binding without growing every new body.
        for number in range(version - 1, 0, -1):
            remaining(self.deadline)
            before = managed_content(destination.page(page_id, version=number))
            if before is None or self._event_binding(before, source) is not None:
                raise ObservationError('publication_labels_unconfirmed')

    @staticmethod
    def _check_sequence(number, *, advance):
        if number + advance > MAX_STATE_NUMBER:
            raise ObservationError('publication_state_sequence_unavailable')

    def _check_reconfirmation(self, number, state):
        observed = self.observed_state_number
        if (number, state) not in ((observed, OUTDATED), (observed + 1, 'confirmed')):
            raise ObservationError('publication_labels_unconfirmed')

    def add_labels(self, destination, page_id, page, *, extra_labels=(), sequence=None):
        desired = set(observation_labels(self.finding)) | {MANAGED_LABEL, runtime_label(), *extra_labels}
        if WIKI_LABEL in desired:
            desired.discard(OBSERVATION_LABEL)
        state = numbered_state(self.state)
        collided = None
        while True:
            remaining(self.deadline)
            before = destination.labels(page_id)
            names = global_labels(before)
            number, current = latest_state(names)
            if collided is not None and number < collided:
                raise ObservationError('publication_label_conflict')
            hidden = current == OUTDATED or (number > 0 and current is None)
            if self.state == 'reconfirmed':
                self._check_reconfirmation(number, current)
            elif hidden and state != OUTDATED:
                raise ObservationError('publication_labels_unconfirmed')
            advance = number == 0 or current != state or (collided is not None and self.state != 'reconfirmed')
            self._check_sequence(number, advance=advance)
            expected = number + advance
            if sequence is not None and expected != sequence:
                raise ObservationError('publication_state_sequence_unavailable')
            missing = desired - names
            if advance:
                missing.add(f'cb-state-{expected}-{state}')
            if not missing:
                self._same_revision(destination, page_id, page)
                return
            page_version(page)
            try:
                self.write('ADD_CONTENT_LABEL', lambda _: self._verify_labels(
                    destination, page_id, page, before, missing, (expected, state)), id=page_id,
                           labels=[{'prefix': 'global', 'name': name} for name in sorted(missing)])
            except LabelConflict:
                if collided is not None or not advance:
                    raise ObservationError('publication_label_conflict') from None
                self._same_revision(destination, page_id, page)
                collided = expected
                continue
            return

    def _verify_labels(self, destination, page_id, page, before, missing, state):
        after = destination.labels(page_id)
        if not before | {('global', name) for name in missing} <= after:
            raise self.owner.proof_error('publication_labels_unconfirmed')
        self._same_revision(destination, page_id, page, proof=True)
        if latest_state(global_labels(after)) != state:
            raise self.owner.proof_error('publication_labels_unconfirmed')
        return after

    def _same_revision(self, destination, page_id, page, *, proof=False):
        current = destination.page(page_id)
        if proof:
            page_version(current)  # Equality alone accepts booleans or floats as integer revisions.
        if not matching_revision(current, page):
            if proof:
                raise self.owner.proof_error('publication_readback_mismatch')
            raise ObservationError('publication_readback_mismatch')


def matching_revision(current, expected):
    return all(current.get(key) == expected.get(key) for key in ('version', 'body', 'parentId', 'title'))


def withdrawal_marker(sequence, version):
    return f'{MIRROR_WITHDRAWAL}{sequence} at version {version}'


def withdrawal_revision(content, sequence):
    marker = _MIRROR_WITHDRAWAL.fullmatch(''.join(content[6:7]))
    return int(marker[2]) if marker is not None and int(marker[1]) == sequence else None
