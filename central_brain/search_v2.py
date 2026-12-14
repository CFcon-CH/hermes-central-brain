"""Bound connector search; hidden observations do not reach the ranker."""

from .contracts import Candidate, EVIDENCE_LABELS
from .onboarding import SetupError, numeric_id
from .publisher_v2 import MARKER, OUTDATED, managed_content
from .search import BoundSearch, SearchFailure, remaining
from .search_model import ModelSearch, snippet, text_filter
from .setup_v2 import Destination
from .transport import ConnectionNeedsAttention

POOL_LIMIT = 6


def current_evidence(page, labels):
    # The connector does not identify the current label application. A body
    # reconfirmation cannot prove that it came after this instance of the label.
    if OUTDATED in labels:
        return False, None
    content = managed_content(page)
    if content is not None:
        state = content[2].removeprefix('Evidence state: ')
        if state == OUTDATED:
            return False, None
        return True, 'evidence-' + ('assumed' if state == 'reconfirmed' else state)
    # Hide previously quarantined v1 notes; never perform quarantine or deletion.
    if 'status-pending-deletion' in labels or MARKER in str(page.get('body')):
        return False, None
    evidence = labels & EVIDENCE_LABELS
    return True, next(iter(evidence)) if len(evidence) == 1 else None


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
            rows, more = destination.search(condition, limit=POOL_LIMIT)
            candidates = self._candidates(destination, rows, deadline)
        except ConnectionNeedsAttention:
            raise SearchFailure('connection_needs_attention') from None
        remaining(deadline)
        return self.ranker.rank_candidates(query, limit, deadline, candidates, query_cut or more)

    def _candidates(self, destination, rows, deadline):
        pool = {}
        seen = set()
        for row in rows:
            remaining(deadline)
            page_id = numeric_id(row['content']['id'])
            if page_id in seen:
                raise SetupError('CQL returned duplicate page IDs')
            seen.add(page_id)
            page = destination.page(page_id)
            remaining(deadline)
            labels = {name for prefix, name in destination.labels(page_id) if prefix == 'global'}
            visible, evidence = current_evidence(page, labels)
            if not visible:
                continue
            title = page.get('title')
            if not isinstance(title, str) or not title.strip():
                raise SetupError('Invalid page title')
            url = f'{self._target.site}/wiki/pages/viewpage.action?pageId={page_id}'
            # The index may lag updates, so do not send indexed excerpts from managed pages.
            excerpt = None if managed_content(page) is not None else snippet(row.get('excerpt', ''))
            pool[page_id] = Candidate(self._scope, page_id, url, ' '.join(title.split())[:200], evidence, excerpt)
        return list(pool.values())
