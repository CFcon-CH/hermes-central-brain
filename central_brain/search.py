"""Validation, deadline and Hermes model routing shared by connector search."""
import json
import threading
from concurrent.futures import Future
from contextvars import copy_context
from math import isfinite
from time import monotonic

from .contracts import SearchResult, SearchState, Scope

INCOMPLETE_SEARCH = 'incomplete_search'


class SearchFailure(Exception):
    """Stable search diagnostic, never remote content."""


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


def unavailable(code):
    return SearchResult(SearchState.UNAVAILABLE, reason=code)


def finish(hits, *, limit, incomplete=False):
    if hits:
        return SearchResult(SearchState.HITS, tuple(hits[:limit]), truncated=incomplete or len(hits) > limit)
    if incomplete:
        return unavailable(INCOMPLETE_SEARCH)
    return SearchResult(SearchState.VERIFIED_EMPTY)


class BoundedCalls:
    """Bound waits and outstanding calls when the host has no cancellation contract."""

    def __init__(self, capacity):
        self._slots = threading.BoundedSemaphore(capacity)

    def call(self, deadline, operation, *args, **kwargs):
        if monotonic() >= deadline or not self._slots.acquire(blocking=False):
            raise TimeoutError
        reply = Future()

        def work():
            try:
                try:
                    if monotonic() >= deadline:
                        raise TimeoutError
                    value = operation(*args, **kwargs)
                finally:
                    self._slots.release()
            except Exception as error:
                reply.set_exception(error)
            else:
                reply.set_result(value)

        try:
            threading.Thread(target=copy_context().run, args=(work,), daemon=True).start()
        except RuntimeError:
            self._slots.release()
            raise
        value = reply.result(timeout=max(0, deadline - monotonic()))
        if monotonic() >= deadline:
            raise TimeoutError
        return value


class BoundSearch:
    def __init__(self, config, scope):
        self._scope = scope
        self._target = config.target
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
        try:
            thread = threading.Thread(target=copy_context().run,
                                      args=(self._work, query.strip(), limit, deadline, result), daemon=True)
            thread.start()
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
        except (ValueError, RecursionError):
            value = unavailable('confluence_invalid_response')
        except Exception:
            value = unavailable('search_unavailable')
        finally:
            self._running.release()
        result.set_result(value)

    def _search(self, query, limit, deadline):
        raise NotImplementedError


def require_profile_scope(bound_target, bound_scope: Scope):
    from hermes_constants import get_hermes_home

    if Scope.bind(get_hermes_home(), bound_target) != bound_scope:
        raise SearchFailure('scope_mismatch')


def profile_rank(bound_target, bound_scope: Scope, complete, target, messages, deadline):
    from .search_model import gated_rank

    require_profile_scope(bound_target, bound_scope)
    return gated_rank(complete, target, messages, deadline)
