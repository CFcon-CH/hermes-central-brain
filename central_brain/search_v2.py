"""Bound connector search; hidden observations do not reach the ranker."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from time import monotonic

from .contracts import Candidate, EVIDENCE_LABELS, SearchResult, SearchState
from .onboarding import SetupError, cql_string, numeric_id, obj, records
from .publisher_v2 import MANAGED_LABEL, MARKER, OUTDATED, global_labels, latest_state, managed_content, numbered_state
from .search import INCOMPLETE_SEARCH, BoundedCalls, BoundSearch, SearchFailure, finish, remaining
from .search_model import ModelSearch, snippet, text_filter, words
from .setup_v2 import Destination, cursor, label_pairs
from .service_transport import client_budget
from .transport import ConnectionNeedsAttention

POOL_LIMIT = 6
WRITE_PAGE_SIZE = 25
WRITE_PAGE_LIMIT = 20
READ_WORKERS = 4
RECALL_POOL_LIMIT = 4
RECALL_READ_SECONDS = 4.0
RECALL_CANDIDATE_SECONDS = 6.25
RECALL_RANK_MIN_SECONDS = 1.5
RECALL_RANK_MAX_SECONDS = 2.5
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


def _validate_expanded_label_links(data) -> None:
    """Validate the links object without following a spurious Cloud next link."""
    obj(data.get('_links', {}))


def expanded_labels(page):
    data = obj(page.get('metadata', {})).get('labels')
    if data is None:
        return None
    rows = records(obj(data))
    limit = data.get('limit')
    if (data.get('start') != 0 or data.get('size') != len(rows)
            or (limit is not None and (type(limit) is not int or len(rows) >= limit))
            or data.get('totalSize', len(rows)) != len(rows)):
        return None  # Never treat a partial expansion as the full state history.
    _validate_expanded_label_links(data)
    return label_pairs(rows)


def _read_before(deadline, read, *args):
    if monotonic() >= deadline:
        raise TimeoutError
    return read(*args)


def _storage_value(page):
    return obj(obj(page.get('body', {})).get('storage', {})).get('value')


def _write_inventory(destination, deadline):
    # Do not text-filter duplicate candidates or follow URLs from Confluence.
    condition = ' AND label = ' + cql_string(MANAGED_LABEL)
    rows, seen = [], set()
    after = expected_total = None
    for _ in range(WRITE_PAGE_LIMIT):
        remaining(deadline)
        try:
            page, total, next_link = destination.search_page(condition, limit=WRITE_PAGE_SIZE,
                                                            start=len(rows), after=after)
            after = cursor(next_link, destination.target.site, '/rest/api/search')
        except SetupError:
            raise SearchFailure(INCOMPLETE_SEARCH) from None
        if expected_total is not None and total != expected_total:
            break
        rows.extend(page)
        if after is None:
            return rows
        if after in seen:
            break
        seen.add(after)
        expected_total = total
    raise SearchFailure(INCOMPLETE_SEARCH)


class RecallReads:
    def __init__(self, client, calls, deadline):
        self.client, self.calls, self.deadline = client, calls, deadline

    def read(self, operation, args, *, site):
        # One label request per candidate; do not trust a partial label history.
        if 'cursor' in args:
            raise TimeoutError
        deadline = min(self.deadline, monotonic() + RECALL_READ_SECONDS)
        with client_budget(self.client, deadline):
            return self.calls.call(deadline, self.client.read, operation, args, site=site)


def _lexical(query, candidates):
    terms = set(words(query))
    # Stable ties retain CQL order. Require overlap with the verified title.
    scored = [(len(terms.intersection(words(hit.title))), hit) for hit in candidates]
    return [hit for score, hit in sorted(scored, key=lambda item: item[0], reverse=True) if score]


class ConnectorSearch(BoundSearch):
    def __init__(self, config, scope, client, rank, *, automatic=False, check_scope=None, for_write=False):
        super().__init__(config, scope)
        self.client = client
        self.ranker = ModelSearch(config.ranker, rank)
        self.automatic = automatic
        self.for_write = for_write
        self._check_scope = check_scope
        self._reads = BoundedCalls(READ_WORKERS)
        self._ranks = BoundedCalls(1)

    def brain_related(self, brief, deadline, limit):
        candidates, truncated, skipped = self._pool(brief, deadline)
        if truncated or skipped:
            raise SearchFailure(INCOMPLETE_SEARCH)
        return tuple(hit.page_id for hit in _lexical(brief, candidates)[:limit])

    def _search(self, query, limit, deadline):
        if self.ranker.target is None:
            raise SearchFailure('ranker_not_configured')
        rank_deadline = deadline - RECALL_RENDER_RESERVE
        read_deadline = min(rank_deadline, monotonic() + RECALL_CANDIDATE_SECONDS) if self.automatic else deadline
        candidates, truncated, skipped = self._pool(query, read_deadline)
        remaining(deadline)
        if self.automatic:
            outcome = self._recall_rank(query, limit, rank_deadline, candidates, truncated, skipped)
            if self._check_scope is not None:
                self._check_scope()
            return outcome
        incomplete = truncated or skipped
        if self.for_write and incomplete:
            raise SearchFailure(INCOMPLETE_SEARCH)
        return self.ranker.rank_candidates(query, limit, deadline, candidates, incomplete,
                                           cap_selections=self.for_write)

    def _pool(self, query, deadline):
        condition, query_cut = ('', False) if self.for_write else text_filter(query)
        client = RecallReads(self.client, self._reads, deadline) if self.automatic else self.client
        try:
            with client_budget(self.client, deadline):
                destination = Destination(client, self._target)
                remaining(deadline)
                if self.for_write:
                    rows, more = _write_inventory(destination, deadline), False
                else:
                    pool_limit = RECALL_POOL_LIMIT if self.automatic else POOL_LIMIT
                    expand = RECALL_EXPAND if self.automatic else EXPAND
                    rows, more = destination.search(condition, limit=pool_limit, expand=expand)
                candidates, skipped = self._candidates(destination, rows, deadline)
        except ConnectionNeedsAttention:
            raise SearchFailure('connection_needs_attention') from None
        except TimeoutError:
            raise SearchFailure('timeout') from None
        if self.for_write and rows and not candidates:
            raise SearchFailure(INCOMPLETE_SEARCH)
        return candidates, query_cut or more, skipped

    def _recall_rank(self, query, limit, deadline, candidates, truncated, skipped):
        incomplete = truncated or skipped
        if not candidates:
            return finish((), limit=limit, incomplete=incomplete)
        deadline = min(deadline, monotonic() + RECALL_RANK_MAX_SECONDS)
        reason = 'budget'
        if deadline - monotonic() >= RECALL_RANK_MIN_SECONDS:
            try:
                ranked = self._ranks.call(deadline, self.ranker.rank_candidates,
                                          query, limit, deadline, candidates, incomplete)
            except SearchFailure as error:
                if str(error) == 'scope_mismatch':
                    raise
                reason = {'timeout': 'ranker_timeout_or_busy'}.get(str(error), 'ranker_unavailable')
            except TimeoutError:
                # The host ranker may outlive its timeout; do not wait for cleanup or retry.
                reason = 'ranker_timeout_or_busy'
            except RuntimeError:
                reason = 'ranker_unavailable'
            else:
                # With a valid empty selection and no missed reads, only the pool bound prevented verified_empty.
                if ranked.reason == INCOMPLETE_SEARCH and not skipped:
                    return SearchResult(SearchState.NO_MATCH, truncated=True, ranking='model')
                return replace(ranked, ranking='model')
        hits = _lexical(query, candidates)
        # A title-only miss cannot establish irrelevance when CQL also matches other fields.
        result = finish(hits, limit=limit, incomplete=incomplete or not hits)
        return replace(result, ranking='lexical', ranking_reason=reason)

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
            def fetch(read, *args):
                return pool.submit(copy_context().run, _read_before, deadline, read, *args)

            pending = []
            for page_id, row in pages.items():
                page = row['content']
                # CQL may lag body updates and label-only writes independently. Use its
                # state only to defer label I/O, never to admit or reject a candidate.
                hints = global_labels(expanded_labels(page) or ())
                indexed_content = managed_content(page) if isinstance(_storage_value(page), str) else None
                maybe_hidden = not current_evidence(page, hints, indexed_content)[0]
                page_read = fetch(self._hydrate_page, destination, fetch, page_id, maybe_hidden)
                label_read = None if maybe_hidden else fetch(destination.labels, page_id)
                pending.append((page_id, row, page_read, label_read))

            return self._collect(pending, deadline)
        finally:
            # For recall, running waiters are themselves bounded by the candidate deadline.
            pool.shutdown(cancel_futures=True)

    def _collect(self, pending, deadline):
        # Completion order only drives dispatch; collect in original CQL order.
        result, skipped = [], False
        for page_id, row, page_read, eager_labels in pending:
            hydrated = self._read_result(page_read, deadline)
            if hydrated is None:
                skipped = True
                continue
            page, deferred_labels = hydrated
            label_read = eager_labels or deferred_labels
            if label_read is None:
                continue  # Current body alone excluded this page.
            labels = self._read_result(label_read, deadline)
            if labels is None:
                skipped = True
                continue
            names = global_labels(labels)
            if self.for_write and MANAGED_LABEL not in names:
                raise SearchFailure(INCOMPLETE_SEARCH)  # Indexed membership was not confirmed.
            candidate = self._candidate(page_id, page, names, row)
            if candidate is not None:
                result.append(candidate)
        return result, skipped

    @staticmethod
    def _hydrate_page(destination, fetch, page_id, defer_labels):
        page = destination.page(page_id)
        if not isinstance(_storage_value(page), str):
            raise SetupError('Search page storage body is unavailable')
        # Queue verification as soon as this body is ready, without joining it on the worker.
        labels = None
        if defer_labels and current_evidence(page, set(), managed_content(page))[0]:
            labels = fetch(destination.labels, page_id)
        return page, labels

    def _candidate(self, page_id, page, labels, row):
        content = managed_content(page)
        if self.for_write and (content is None or numeric_id(page.get('parentId')) not in self._target.nodes.values()):
            return None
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
