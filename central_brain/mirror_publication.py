"""Coordinate exact-brief claims around the existing guarded observation publisher."""
from dataclasses import asdict, replace
from functools import partial
import json
from uuid import NAMESPACE_URL, uuid5

from .contracts import Candidate, Finding
from .fact_journal import Claim
from .memory_mirror import brief_digest
from .observation_writer import MAX_CANDIDATES, ObservationError, observation_title, remaining, revisions, safe_brief
from .onboarding import cql_string, numeric_id, valid_uuid
from .publisher_v2 import (EVIDENCE_STATE_PREFIX, OUTDATED, OUTDATED_LINE, global_labels, latest_state,
                           managed_content, matching_revision, numbered_state, page_version, withdrawal_marker,
                           withdrawal_revision)
from .setup_v2 import Destination


def _placement_digest(node, parent, title):
    return brief_digest(json.dumps((node, parent, title)))


class TrackedPublication:
    def __init__(self, publisher, journal, evidence, mirror, deadline):
        self.publisher, self.journal, self.evidence = publisher, journal, evidence
        self.mirror, self.deadline = mirror, deadline
        self.brief = evidence.sanitized_brief
        self.digest = brief_digest(self.brief)
        self.label = 'cb-digest-' + self.digest
        self.target = publisher.config.target
        self.binding_digest = brief_digest(json.dumps(asdict(self.target.binding), sort_keys=True))
        self.destination = Destination(publisher.client, self.target, publication=True)
        self.claim = journal.lookup(self.digest, deadline)
        self.prior = None
        self.previous_digest = None

    def abandoned(self):
        return self.journal.abandoned(self.evidence.turn_id, self.deadline)

    def _page(self, page_id, brief=None, version=None, *, mismatch='memory_binding_mismatch'):
        remaining(self.deadline)
        page, body, node = self._page_entry(self.destination.page(page_id), brief, version, mismatch=mismatch)
        return page, body, node, global_labels(self.destination.labels(page_id))

    def _page_entry(self, page, brief, version, *, mismatch='memory_binding_mismatch'):
        body = managed_content(page)
        parent = numeric_id(page.get('parentId'))
        nodes = [node for node, value in self.target.nodes.items() if value == parent]
        if (body is None or brief is not None and body[1] != 'Finding: ' + brief or len(nodes) != 1
                or version is not None and page_version(page) != version):
            raise ObservationError(mismatch)
        node, = nodes
        self.destination.node(node, parent)
        return page, body, node

    @staticmethod
    def _active(body, labels):
        number, state = latest_state(labels)
        body_state = body[2].removeprefix(EVIDENCE_STATE_PREFIX)
        return body_state != OUTDATED and (state == numbered_state(body_state)
                                           or (number, state) == (0, None))

    def prior_page(self):
        if self.mirror is None or self.mirror.previous is None:
            return None
        previous = self.mirror.previous
        previous_digest = brief_digest(previous)
        self.prior = self.journal.lookup(previous_digest, self.deadline)
        if self.prior is None:
            if self.mirror.action == 'remove':
                raise ObservationError('memory_binding_missing')
            return None
        self.previous_digest = previous_digest
        if self.prior.state != 'active':
            raise ObservationError('memory_binding_changed')
        page, body, node, labels = self._page(self.prior.page_id, previous, self.prior.version)
        if not self._active(body, labels) or 'cb-digest-' + self.previous_digest not in labels:
            raise ObservationError('memory_binding_changed')
        return page, body, node, labels

    def candidates(self, hits, prior):
        if prior is None:
            return hits
        page_id = numeric_id(prior[0]['id'])
        pinned = Candidate(self.evidence.scope, page_id, self.publisher.page_url(page_id), 'Previously mirrored observation')
        return (pinned, *(hit for hit in hits if hit.page_id != page_id))[:MAX_CANDIDATES]

    def _ids(self, condition, limit):
        remaining(self.deadline)
        rows, more = self.destination.search(condition, limit=limit)
        ids = {numeric_id(row['content']['id']) for row in rows}
        if more or len(ids) != len(rows):
            raise ObservationError('ambiguous_fact')
        return ids

    def _shared(self, brief, also=(), *, mismatch='memory_binding_mismatch'):
        label = 'cb-digest-' + brief_digest(brief)
        ids = self._ids(' AND label = ' + cql_string(label), 25)
        matches = {}
        for page_id in sorted(ids | set(also), key=int):
            entry = self._page(page_id, brief, mismatch=mismatch)
            if label not in entry[3]:
                raise ObservationError(mismatch)
            matches[page_id] = entry
        return matches

    @staticmethod
    def _require_withdrawn(matches, except_id=None):
        # An inactive match can also be inconsistent; require positive proof of withdrawal.
        for page_id, (_, body, _, labels) in matches.items():
            if page_id != except_id and (body[2] != OUTDATED_LINE or latest_state(labels)[1] != OUTDATED):
                raise ObservationError('ambiguous_fact')


    def _finding(self, node, *, outdated=False, page_id=None, turn=None):
        evidence = self.evidence
        refs = (page_id,) if page_id is not None else ()
        model = self.publisher.config.writer
        return Finding(self.brief, 'assumed', node, evidence.session_id, turn or evidence.turn_id,
                       evidence.captured_at, f'{model.provider}/{model.model}', revisions(self.brief), refs, page_id,
                       outdated=outdated)

    def _winner(self, matches, key):
        # Dict insertion order is numeric page-ID order, not CQL order.
        winner = next((page_id for page_id, (_, body, _, labels) in matches.items()
                       if self._active(body, labels)), None)
        if winner is None:
            raise ObservationError('reconfirmation_requires_current_evidence')
        for page_id, (page, body, node, labels) in matches.items():
            if page_id == winner:
                continue
            number, state = latest_state(labels)
            turn = str(uuid5(NAMESPACE_URL, f'central-brain:duplicate:{self.digest}:{winner}:{page_id}'))
            finding = self._finding(node, outdated=True, page_id=page_id, turn=turn)
            publication = self.publisher.prepare(self.evidence.scope, finding, key, self.deadline)
            if body[2] == OUTDATED_LINE:
                if state == OUTDATED:
                    continue
                if not self._matches_pending(body, turn, None, None):
                    raise ObservationError('publication_labels_unconfirmed')
                verify = partial(self._verify_cleanup, page_id, page, node, withdrawal_revision(body, number + 1))
                verified = self.publisher.verify_pending(verify)
                publication.add_labels(self.destination, page_id, verified, extra_labels=(self.label,),
                                       sequence=number + 1)
            elif self._active(body, labels):
                publication.commit(self.destination, page_id, expected=page, duplicate_cleanup=True,
                                   sequence=number + 1, extra_labels=(self.label,))
            else:
                raise ObservationError('memory_binding_changed')
        return winner, page_version(matches[winner][0])

    def _verify_cleanup(self, page_id, expected, node, revision):
        page = self.publisher.authored_page(self.destination, page_id, revision)
        if not matching_revision(page, expected):
            raise ObservationError('publication_readback_mismatch')
        self.destination.node(node, numeric_id(page.get('parentId')))
        return page

    @staticmethod
    def _matches_pending(body, event, sequence, version):
        return body[4].endswith(' turn ' + event) and (sequence is None or
                body[6:7] == (withdrawal_marker(sequence, version),))

    def _created_page(self, claim):
        ids = self._ids(' AND title = ' + cql_string(observation_title(self.brief)), 25)
        matches = []
        for page_id in ids:
            remaining(self.deadline)
            page = self.destination.page(page_id)
            body = managed_content(page)
            if body is not None and self._matches_pending(body, claim.event, None, None):
                matches.append(page_id)
        if len(matches) != 1:
            raise ObservationError('publication_reconciliation_required')
        return matches[0]

    def _replay_entry(self, claim, outdated, label_only):
        page_id = claim.page_id or self._created_page(claim)
        remaining(self.deadline)
        page = (self.destination.page(page_id) if label_only else self.publisher.authored_page(
            self.destination, page_id, claim.version, created=claim.page_id is None))
        page, body, node = self._page_entry(page, self.brief, claim.version)
        if (claim.placement_digest != _placement_digest(node, numeric_id(page.get('parentId')), page.get('title'))
                or not self._matches_pending(body, claim.event, claim.sequence, claim.version)
                or (body[2] == OUTDATED_LINE) != outdated):
            raise ObservationError('publication_reconciliation_required')
        return page_id, page, node

    def replay(self, key):
        claim = self.claim
        if claim.state == 'active':
            page, body, _, labels = self._page(claim.page_id, self.brief, claim.version)
            if self._active(body, labels) and self.label in labels:
                return self.publisher.receipt(numeric_id(page['id']), key, True)
            return None
        if (claim.state in ('superseded', 'withdrawn') and self.mirror is not None
                and not self.mirror.withdraw and self.mirror.previous is not None):
            return self._withdraw_prior(key)
        if claim.state not in ('adopting', 'creating', 'updating', 'replacing-to', 'withdrawing'):
            return None
        if claim.binding_digest != self.binding_digest:
            raise ObservationError('publication_claim_binding_mismatch')
        if claim.state == 'adopting':
            shared = self._shared(self.brief, (claim.page_id,) if claim.page_id is not None else ())
            if not shared:
                raise ObservationError('publication_reconciliation_required')
            page_id, version = self._winner(shared, key)
            self.journal.finish(self.digest, claim, page_id, version, 'active', self.deadline)
            return self.publisher.receipt(page_id, key, True)

        outdated = claim.state == 'withdrawing'
        # An existing title with no body change needs only label reconciliation.
        label_only = claim.state == 'creating' and claim.page_id is not None
        verify = partial(self._replay_entry, claim, outdated, label_only)
        page_id, page, node = verify() if label_only else self.publisher.verify_pending(verify)

        finding = self._finding(node, outdated=outdated, page_id=page_id, turn=claim.event)
        publication = self.publisher.prepare(self.evidence.scope, finding, key, self.deadline)
        publication.add_labels(self.destination, page_id, page, extra_labels=(self.label,), sequence=claim.sequence)
        version = page_version(page)
        if claim.state in ('creating', 'updating'):
            claim = self.journal.verified_create(self.digest, claim, page_id, version, self.deadline)
            page_id, version = self._winner(self._shared(self.brief, (page_id,)), key)
        self.journal.finish(self.digest, claim, page_id, version, 'withdrawn' if outdated else 'active', self.deadline)
        return self.publisher.receipt(page_id, key, True)

    def _withdraw_prior(self, key):
        # A historical target must not be revived implicitly. Withdraw the last live
        # binding with this replacement's event, just as for a filtered replacement.
        previous = self.mirror.previous
        withdrawal = TrackedPublication(self.publisher, self.journal,
                                         replace(self.evidence, sanitized_brief=previous),
                                         replace(self.mirror, brief=previous, withdraw=True), self.deadline)
        claim = withdrawal.claim
        if claim is not None and claim.state in ('withdrawn', 'withdrawing'):
            if claim.event != self.evidence.turn_id:
                raise ObservationError('memory_binding_changed')
            return withdrawal.replay(key)
        return withdrawal.publish(None, key, withdrawal.prior_page())

    def publish(self, finding, key, prior=None):
        if finding is None and prior is None:
            return None  # A withdrawal requires a verified prior binding.
        page = None
        page_id = None
        sequence = None
        pending_state = 'creating'
        if prior is not None:
            page, _, node, labels = prior
            page_id = numeric_id(page['id'])
            if self.mirror.withdraw:
                finding = self._finding(node, outdated=True, page_id=page_id)
                pending_state = 'withdrawing'
                sequence = latest_state(labels)[0] + 1
            else:
                if finding.node != node or finding.replace_page_id not in (None, page_id):
                    raise ObservationError('conflicting_memory_replacement')
                refs = tuple(sorted({*finding.related_page_ids, page_id}))
                finding = replace(finding, replace_page_id=page_id, related_page_ids=refs)
                pending_state = 'replacing-to'
        elif self.mirror is not None and finding.replace_page_id is not None:
            raise ObservationError('conflicting_memory_replacement')

        publication = self.publisher.prepare(self.evidence.scope, finding, key, self.deadline)
        for related in finding.related_page_ids:
            self.destination.page(related)
        self.destination.node(finding.node, publication.parent)
        shared = {}
        if prior is not None:
            previous_matches = self._shared(self.mirror.previous, mismatch='ambiguous_fact')
            self._require_withdrawn(previous_matches, except_id=page_id)
            if not self.mirror.withdraw and (incoming := self._shared(self.brief, mismatch='ambiguous_fact')):
                self._require_withdrawn(incoming)
                raise ObservationError('reconfirmation_requires_current_evidence')
        elif shared := self._shared(self.brief):
            pending_state = 'adopting'
        else:
            page_id = publication.match(self.destination)
            if page_id is not None:
                page, body, node, labels = self._page(page_id)
                if node != finding.node:
                    raise ObservationError('placement_unresolved')
                if not self._active(body, labels):
                    raise ObservationError('reconfirmation_requires_current_evidence')
                old = body[1].removeprefix('Finding: ')
                if old != self.brief:
                    if finding.replace_page_id is None or not safe_brief(old):
                        raise ObservationError('title_conflict')
                    pending_state = 'replacing-to'
                    self.previous_digest = brief_digest(old)
                    self.prior = self.journal.lookup(self.previous_digest, self.deadline)
                    if self.prior is not None and (self.prior.state, self.prior.page_id, self.prior.version) != (
                            'active', page_id, page_version(page)):
                        raise ObservationError('memory_binding_changed')

        event = self.evidence.turn_id
        pending_version = 1
        if page is not None:
            body = managed_content(page)
            changed = body[1:3] != ('Finding: ' + self.brief, EVIDENCE_STATE_PREFIX + publication.state)
            pending_version = page_version(page) + changed
            if not changed:
                event = valid_uuid(body[4].rpartition(' turn ')[2])
            elif pending_state == 'creating':
                pending_state = 'updating'  # A title match can still require a body change.
        old_digest = self.previous_digest if self.prior is not None and not finding.outdated else None
        title = publication.title if page is None else page['title']
        placement = _placement_digest(finding.node, publication.parent, title)
        pending = Claim(pending_state, page_id, pending_version, event, sequence, old_digest,
                        self.binding_digest, placement)
        previous = (self.previous_digest, self.prior) if self.prior is not None else None
        if not self.journal.begin(self.digest, pending, self.deadline, previous=previous):
            raise ObservationError('publication_claim_changed')
        if shared:
            page_id, version = self._winner(shared, key)
            receipt = self.publisher.receipt(page_id, key, True)
        else:
            receipt = publication.commit(self.destination, page_id, memory=self.mirror is not None, expected=page,
                                         sequence=sequence, extra_labels=(self.label,))
            page_id = receipt.page_id
            if pending_state in ('creating', 'updating'):
                pending = self.journal.verified_create(self.digest, pending, page_id, pending_version, self.deadline)
                page_id, version = self._winner(self._shared(self.brief, (page_id,)), key)
                if page_id != receipt.page_id:
                    receipt = self.publisher.receipt(page_id, key, True)
            else:
                version = pending_version
        state = 'withdrawn' if finding.outdated else 'active'
        self.journal.finish(self.digest, pending, page_id, version, state, self.deadline)
        return receipt