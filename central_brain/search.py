"""Bound, fail-closed search entry point and Confluence read transport."""
from __future__ import annotations

import http.client
import json
import threading
from concurrent.futures import Future
from contextvars import copy_context
from dataclasses import replace
from functools import partial
from math import isfinite
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from .contracts import EVIDENCE_LABELS, QUARANTINE_LABEL, Candidate, ConfigV1, Scope, SearchAdapterV1, SearchResult, SearchState
from .onboarding import Client, Credentials, SetupError, current_user, numeric_id, obj, records, verify_space
from .transport import exchange


class SearchFailure(Exception):
    """Carries a fixed diagnostic code; never use remote text as the code."""


def remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if not isfinite(seconds) or seconds <= 0:
        raise SearchFailure('timeout')
    return seconds


def strict_json(data: str | bytes):
    def object_pairs(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError('Duplicate JSON key')
        return fields

    def invalid_constant(_):
        raise ValueError('Non-JSON numeric constant')

    return json.loads(data, object_pairs_hook=object_pairs, parse_constant=invalid_constant)


def get_search_json(url, auth, timeout):
    reply = exchange('GET', url, auth, timeout=timeout, limit=2_000_000)
    # An HTTP success with an unexpected representation cannot prove emptiness.
    if reply.status != 200 or reply.content_type != 'application/json':
        raise SetupError('Unexpected search content type or status')
    data = obj(strict_json(reply.body))
    next_links = reply.next_links
    if next_links:
        reported = obj(data.get('_links', {})).get('next')
        if len(next_links) != 1 or (reported is not None and reported != next_links[0]):
            raise SetupError('Conflicting pagination metadata')
        data['_links'] = obj(data.get('_links', {})) | {'next': next_links[0]}
    return data


def cursor(data, path, root, site):
    """Accept only an opaque cursor; never follow or copy query fields from a link."""
    link = obj(data.get('_links', {})).get('next')
    if link is None:
        return None
    if not isinstance(link, str) or len(link) > 8192 or not link.isprintable():
        raise SetupError('Invalid pagination link')
    parsed = urlsplit(link)
    absolute_path = f'{parsed.scheme}://{parsed.netloc}{parsed.path}'
    relative = not parsed.scheme and not parsed.netloc and parsed.path in (path, '/wiki' + path)
    values = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32).get('cursor', [])
    if ((relative or absolute_path in (root + path, site + '/wiki' + path)) and not parsed.fragment
            and len(values) == 1 and values[0].isprintable() and 0 < len(values[0]) <= 4096):
        return values[0]
    raise SetupError('Invalid pagination cursor')


def finish(hits, *, limit, incomplete=False):
    if hits:
        return SearchResult(SearchState.HITS, tuple(hits[:limit]), truncated=incomplete or len(hits) > limit)
    if incomplete:
        return SearchResult(SearchState.UNAVAILABLE, reason='incomplete_search')
    return SearchResult(SearchState.VERIFIED_EMPTY)


_HTTP_FAILURES = {401: 'confluence_auth_required', 403: 'confluence_forbidden', 429: 'confluence_rate_limited'}


def bounded_fetch(transport, url, credentials, deadline):
    """Call the read transport within the deadline and map failures to fixed codes."""
    try:
        data = obj(transport(url, credentials, min(10.0, remaining(deadline))))
    except HTTPError as error:
        error.close()
        raise SearchFailure(_HTTP_FAILURES.get(error.code, 'confluence_http_error')) from None
    except URLError as error:
        raise SearchFailure('timeout' if isinstance(error.reason, TimeoutError)
                            else 'confluence_transport_error') from None
    except TimeoutError:
        raise SearchFailure('timeout') from None
    except (OSError, http.client.HTTPException):
        raise SearchFailure('confluence_transport_error') from None
    remaining(deadline)
    return data


class Reader:
    def __init__(self, target, scope, auth, transport, deadline):
        self.target = target
        self.scope = scope

        def fetch(url, credentials):
            return bounded_fetch(transport, url, credentials, deadline)

        try:
            if not isinstance(auth, tuple) or len(auth) != 2 or not all(isinstance(x, str) for x in auth):
                raise SetupError('Missing reader credentials')
            self.client = Client(fetch, target.cloud_id, auth)
        except SetupError:
            raise SearchFailure('confluence_auth_required') from None

        if (fetch(target.site + '/_edge/tenant_info', None).get('cloudId') != target.cloud_id
                or current_user(self.client) != target.reader_account_id):
            raise SearchFailure('confluence_binding_mismatch')
        verify_space(self.client, target.space_id, target.space_key)

    def candidate(self, page, expected=None):
        pid = numeric_id(page.get('id'))
        if (expected is not None and pid != expected or numeric_id(page.get('spaceId')) != self.scope.space_id
                or page.get('status') != 'current'):
            raise SearchFailure('confluence_binding_mismatch')
        title = page.get('title')
        if not isinstance(title, str) or not title.strip():
            raise SetupError('Invalid page title')
        return Candidate(self.scope, pid, self.target.site + '/wiki/pages/viewpage.action?pageId=' + pid,
                         ' '.join(title.split())[:200])

    def page(self, page_id):
        return self.candidate(self.client.get('/api/v2/pages/' + numeric_id(page_id)), expected=page_id)

    def evidence(self, candidate):
        if candidate.scope != self.scope:
            raise SearchFailure('confluence_binding_mismatch')
        path = f'/api/v2/pages/{numeric_id(candidate.page_id)}/labels'
        data = self.client.get(path, limit=50)
        rows = records(data)
        if len(rows) > 50 or any(not isinstance(row.get(key), str) for row in rows for key in ('name', 'prefix')):
            raise SetupError('Invalid page label collection')
        labels = {row['name'] for row in rows if row['prefix'] == 'global'}
        if QUARANTINE_LABEL in labels:
            return None  # Quarantined pages await a deletion decision and are never recalled or linked.
        evidence = labels & EVIDENCE_LABELS
        next_page = self.cursor(data, path)
        # Do not infer provenance if labels are ambiguous or the collection is incomplete.
        name = next(iter(evidence)) if len(evidence) == 1 and next_page is None else None
        return replace(candidate, evidence_label=name)

    def cursor(self, data, path):
        return cursor(data, path, self.client.root, self.target.site)


def unavailable(code):
    return SearchResult(SearchState.UNAVAILABLE, reason=code)


class BoundSearch:
    def __init__(self, config, home, auth, transport, backend, with_evidence):
        self._scope = Scope.bind(home, config.target)
        self._target = config.target
        self._auth = auth
        self._transport = transport
        self._backend = backend
        self._with_evidence = with_evidence
        self._running = threading.Lock()

    def _rejection(self, scope, query, limit, deadline):
        if scope != self._scope:
            return 'scope_mismatch'
        if (not isinstance(query, str) or not 0 < len(query) <= 1000 or not query.strip()
                or not query.isprintable() or type(limit) is not int or not 1 <= limit <= 100
                or type(deadline) not in (int, float)):
            return 'invalid_search_request'
        try:
            remaining(deadline)
        except (OverflowError, SearchFailure):
            return 'timeout'
        return None

    def search(self, scope, query, *, limit, deadline):
        code = self._rejection(scope, query, limit, deadline)
        if code is not None:
            return unavailable(code)
        deadline = min(deadline, monotonic() + 30.0)
        if not self._running.acquire(blocking=False):
            return unavailable('search_busy')
        result = Future()
        # Keep the Hermes profile context. If a socket/provider overruns its own
        # timeout the caller still returns on time; one worker per binding can linger.
        try:
            threading.Thread(target=copy_context().run, args=(self._work, query.strip(), limit, deadline, result),
                             daemon=True).start()
        except RuntimeError:
            self._running.release()
            return unavailable('search_unavailable')
        try:
            return result.result(timeout=remaining(deadline))
        except (TimeoutError, SearchFailure):
            return unavailable('timeout')

    def _work(self, query, limit, deadline, result):
        try:
            value = self._search(query, limit, deadline)
        except SearchFailure as error:
            value = unavailable(str(error))
        except (ValueError, UnicodeError, RecursionError):
            value = unavailable('confluence_invalid_response')
        except Exception:
            value = unavailable('search_unavailable')
        finally:
            self._running.release()
        result.set_result(value)

    def _search(self, query, limit, deadline):
        reader = Reader(self._target, self._scope, self._auth, self._transport, deadline)
        value = self._backend(reader, query, limit, deadline)
        if self._with_evidence and value.state == SearchState.HITS:
            hits = [labelled for labelled in map(reader.evidence, value.hits) if labelled is not None]
            value = finish(hits, limit=limit, incomplete=value.truncated)
        remaining(deadline)
        return value


def profile_rank(bound_target, bound_scope: Scope, complete, target, messages, deadline):
    """Rank only for the bound Hermes profile and only through the plugin LLM gate."""
    from hermes_constants import get_hermes_home

    from .search_model import gated_rank

    if Scope.bind(get_hermes_home(), bound_target) != bound_scope:
        raise SearchFailure('scope_mismatch')
    return gated_rank(complete, target, messages, deadline)


def build_search_adapter(config: ConfigV1, profile_home: Path, reader_auth: Credentials | None, *,
                         transport=get_search_json, complete=None, rank=None, twg_run=None, twg_find=None,
                         twg_profile='default', with_evidence=False) -> SearchAdapterV1:
    """Build the selected backend once; no cross-backend recovery path.

    complete is the host plugin LLM call bound to the registered ranker task. Without it
    the model backend reports ranker_unavailable; rank replaces the whole ranker in tests.
    """
    from .search_model import ModelSearch
    from .search_twg import TwgSearch

    def twg():
        overrides = {k: v for k, v in {'run': twg_run, 'find': twg_find}.items() if v is not None}
        return TwgSearch(profile=twg_profile, **overrides)

    if rank is None and complete is not None:
        rank = partial(profile_rank, config.target, Scope.bind(profile_home, config.target), complete)
    factories = {'model': lambda: ModelSearch(config.ranker, rank), 'twg': twg}
    return BoundSearch(config, profile_home, reader_auth, transport, factories[config.search_backend](), with_evidence)
