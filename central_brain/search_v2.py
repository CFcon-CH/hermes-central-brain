"""Bound connector search; hidden observations do not reach the ranker."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from .contracts import Candidate, EVIDENCE_LABELS
from .onboarding import SetupError, numeric_id, obj, records
from .publisher_v2 import MARKER, OUTDATED, global_labels, latest_state, managed_content, numbered_state
from .search import BoundSearch, SearchFailure, remaining
from .search_model import ModelSearch, snippet, text_filter
from .setup_v2 import Destination, label_pairs
from .transport import ConnectionNeedsAttention

POOL_LIMIT = 6
READ_WORKERS = 4
EXPAND = 'content.space,content.metadata.labels,content.body.storage'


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
    remaining(deadline)
    return read(page_id)


def _storage_value(page):
    return obj(obj(page.get('body', {})).get('storage', {})).get('value')


class ConnectorSearch(BoundSearch):
    def __init__(self, config, scope, client, rank):
        super().__init__(config, scope)
        self.client = client
        self.ranker = ModelSearch(config.ranker, rank)

    def _search(self, query, limit, deadline):
        if self.ranker.target is None:
            raise SearchFailure('ranker_not_configured')
        condition, query_cut = text_filter(query)
        try:
            destination = Destination(self.client, self._target)
            remaining(deadline)
            rows, more = destination.search(condition, limit=POOL_LIMIT, expand=EXPAND)
            candidates = self._candidates(destination, rows, deadline)
        except ConnectionNeedsAttention:
            raise SearchFailure('connection_needs_attention') from None
        remaining(deadline)
        return self.ranker.rank_candidates(query, limit, deadline, candidates, query_cut or more)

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

            hydrated = []
            for page_id, row, page_read, label_read in pending:
                page = page_read.result(timeout=remaining(deadline))
                if not isinstance(_storage_value(page), str):
                    raise SetupError('Search page storage body is unavailable')
                if label_read is None:
                    if not current_evidence(page, set(), managed_content(page))[0]:
                        continue  # Current storage alone excludes this page, even after reconfirmation labels.
                    label_read = fetch(destination.labels, page_id)
                hydrated.append((page_id, row, page, label_read))

            # Enqueue all eligible deferred reads before joining label futures, in CQL order.
            result = []
            for page_id, row, page, label_read in hydrated:
                labels = label_read.result(timeout=remaining(deadline))
                candidate = self._candidate(page_id, page, global_labels(labels), row)
                if candidate is not None:
                    result.append(candidate)
        except TimeoutError:
            raise SearchFailure('timeout') from None
        finally:
            # Cancel queued calls immediately; drain running reads under BoundSearch's busy guard.
            pool.shutdown(cancel_futures=True)
        return result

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
