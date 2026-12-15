"""Bound connector search; hidden observations do not reach the ranker."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from time import monotonic

from .contracts import Candidate, EVIDENCE_LABELS
from .onboarding import SetupError, numeric_id, obj, records
from .publisher_v2 import MARKER, OUTDATED, global_labels, latest_state, managed_content, numbered_state
from .search import BoundedCalls, BoundSearch, SearchFailure, finish, remaining
from .search_model import ModelSearch, snippet, text_filter, words
from .setup_v2 import Destination, label_pairs
from .transport import ConnectionNeedsAttention

POOL_LIMIT = 6
READ_WORKERS = 4
RECALL_POOL_LIMIT = 4
RECALL_READ_SECONDS = 4.0
RECALL_CANDIDATE_SECONDS = 6.25
RECALL_RANK_MIN_SECONDS = 1.5
RECALL_RENDER_RESERVE = 0.25
EXPAND = 'content.space,content.metadata.labels,content.body.storage'
RECALL_EXPAND = 'content.space,content.metadata.labels'


def current_evidence(page, labels, content):
    number, label_state = latest_state(labels)
    if label_state == OUTDATED or (number and label_state is None):
        return False, None
    if content is not None:
        state = content[2].removeprefix('Evidence state: ')
        if state == OUTDATED or (number and label_state != numbered_state(state)):
            return False, None
        return True, 'evidence-' + ('assumed' if state == 'reconfirmed' else state)
    # Hide previously quarantined v1 notes; never perform quarantine or deletion.
    if 'status-pending-deletion' in labels or MARKER in str(page.get('body')):
        return False, None
    if label_state is not None:
        return True, 'evidence-' + label_state
    evidence = labels & EVIDENCE_LABELS
    return True, next(iter(evidence)) if len(evidence) == 1 else None


def expanded_labels(page):
    data = obj(page.get('metadata', {})).get('labels')
    if data is None:
        return None
    rows = records(obj(data))
    limit = data.get('limit')
    if (data.get('start') != 0 or data.get('size') != len(rows)
            or (limit is not None and (type(limit) is not int or len(rows) >= limit))
            or data.get('totalSize', len(rows)) != len(rows) or obj(data.get('_links', {})).get('next') is not None):
        return None  # Never treat a partial expansion as the full state history.
    return label_pairs(rows)


def _read_before(deadline, read, page_id):
    if monotonic() >= deadline:
        raise TimeoutError
    return read(page_id)


def _storage_value(page):
    return obj(obj(page.get('body', {})).get('storage', {})).get('value')


class RecallReads:
    def __init__(self, client, calls, deadline):
        self.client, self.calls, self.deadline = client, calls, deadline

    def read(self, operation, args, *, site):
        # One label request per candidate; do not trust a partial label history.
        if 'cursor' in args:
            raise TimeoutError
        return self.calls.call(min(self.deadline, monotonic() + RECALL_READ_SECONDS),
                               self.client.read, operation, args, site=site)


def _lexical(query, candidates):
    terms = set(words(query))
    # Stable ties retain the term-filtered CQL order. Use only verified titles.
    return sorted(candidates, key=lambda hit: -len(terms.intersection(words(hit.title))))


class ConnectorSearch(BoundSearch):
    def __init__(self, config, scope, client, rank, *, automatic=False):
        super().__init__(config, scope)
        self.client = client
        self.ranker = ModelSearch(config.ranker, rank)
        self.automatic = automatic
        self._reads = BoundedCalls(READ_WORKERS)
        self._ranks = BoundedCalls(1)

    def _search(self, query, limit, deadline):
        if self.ranker.target is None:
            raise SearchFailure('ranker_not_configured')
        condition, query_cut = text_filter(query)
        rank_deadline = deadline - RECALL_RENDER_RESERVE
        read_deadline = min(rank_deadline, monotonic() + RECALL_CANDIDATE_SECONDS) if self.automatic else deadline
        client = RecallReads(self.client, self._reads, read_deadline) if self.automatic else self.client
        try:
            destination = Destination(client, self._target)
            remaining(read_deadline)
            pool_limit = RECALL_POOL_LIMIT if self.automatic else POOL_LIMIT
            expand = RECALL_EXPAND if self.automatic else EXPAND
            rows, more = destination.search(condition, limit=pool_limit, expand=expand)
            candidates, skipped = self._candidates(destination, rows, read_deadline)
        except ConnectionNeedsAttention:
            raise SearchFailure('connection_needs_attention') from None
        except TimeoutError:
            raise SearchFailure('timeout') from None
        remaining(deadline)
        incomplete = query_cut or more or skipped
        if self.automatic:
            return self._recall_rank(query, limit, rank_deadline, candidates, incomplete)
        return self.ranker.rank_candidates(query, limit, deadline, candidates, incomplete)

    def _recall_rank(self, query, limit, deadline, candidates, incomplete):
        if not candidates:
            return finish((), limit=limit, incomplete=incomplete)
        if deadline - monotonic() >= RECALL_RANK_MIN_SECONDS:
            try:
                return self._ranks.call(deadline, self.ranker.rank_candidates,
                                        query, limit, deadline, candidates, incomplete)
            except (SearchFailure, TimeoutError, RuntimeError):
                # The host ranker may outlive its timeout; do not wait for cleanup or retry.
                pass
        return finish(_lexical(query, candidates), limit=limit, incomplete=incomplete)

    def _read_result(self, future, deadline):
        try:
            return future.result(timeout=max(0, deadline - monotonic()))
        except TimeoutError:
            if not self.automatic:
                raise
            return None

    def _candidates(self, destination, rows, deadline):
        pages = {}
        for row in rows:
            page = row['content']
            page_id = numeric_id(page['id'])
            if page_id in pages:
                raise SetupError('CQL returned duplicate page IDs')
            pages[page_id] = row

        pool = ThreadPoolExecutor(max_workers=READ_WORKERS)
        try:
            def fetch(read, page_id):
                return pool.submit(copy_context().run, _read_before, deadline, read, page_id)

            pending = []
            for page_id, row in pages.items():
                page = row['content']
                # CQL may lag body updates and label-only writes independently. Use its
                # state only to defer label I/O, never to admit or reject a candidate.
                hints = global_labels(expanded_labels(page) or ())
                indexed_content = managed_content(page) if isinstance(_storage_value(page), str) else None
                maybe_hidden = not current_evidence(page, hints, indexed_content)[0]
                page_read = fetch(destination.page, page_id)
                label_read = None if maybe_hidden else fetch(destination.labels, page_id)
                pending.append((page_id, row, page_read, label_read))

            hydrated, skipped = self._hydrate(destination, pending, fetch, deadline)
            result = []
            for page_id, row, page, label_read in hydrated:
                labels = self._read_result(label_read, deadline)
                if labels is None:
                    skipped = True
                    continue
                candidate = self._candidate(page_id, page, global_labels(labels), row)
                if candidate is not None:
                    result.append(candidate)
        finally:
            # For recall, running waiters are themselves bounded by the candidate deadline.
            pool.shutdown(cancel_futures=True)
        return result, skipped

    def _hydrate(self, destination, pending, fetch, deadline):
        # Enqueue all eligible deferred reads before joining label futures, in CQL order.
        hydrated, skipped = [], False
        for page_id, row, page_read, label_read in pending:
            page = self._read_result(page_read, deadline)
            if page is None:
                skipped = True
                continue
            if not isinstance(_storage_value(page), str):
                raise SetupError('Search page storage body is unavailable')
            if label_read is None:
                if not current_evidence(page, set(), managed_content(page))[0]:
                    continue  # Current body alone excludes this page.
                label_read = fetch(destination.labels, page_id)
            hydrated.append((page_id, row, page, label_read))
        return hydrated, skipped

    def _candidate(self, page_id, page, labels, row):
        content = managed_content(page)
        visible, evidence = current_evidence(page, labels, content)
        if not visible:
            return None
        title = page.get('title')
        if not isinstance(title, str) or not title.strip():
            raise SetupError('Invalid page title')
        url = f'{self._target.site}/wiki/pages/viewpage.action?pageId={page_id}'
        # The index may lag updates, so do not send indexed excerpts from managed pages.
        excerpt = None if content is not None else snippet(row.get('excerpt', ''))
        return Candidate(self._scope, page_id, url, ' '.join(title.split())[:200], evidence, excerpt)
