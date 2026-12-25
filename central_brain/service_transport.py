"""Allowlisted Confluence REST operations over a profile's Atlassian session."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json
from threading import Lock
from time import monotonic
from typing import NoReturn
from urllib.parse import urlencode, urlsplit

from .onboarding import cursor_link, numeric_id
from .service_account import WireError, https_request
from .transport import (ConnectionNeedsAttention, ConnectorError, ServiceBinding,
                        _READS, _WRITES, validate_account, validate_cloud, validate_site)

API_ORIGIN = 'https://api.atlassian.com'
DETAILS = 'read:content-details:confluence'
SPACE = 'read:space:confluence'
PAGE = 'read:page:confluence'
LABEL = 'read:label:confluence'
SCOPES = {'GET_CURRENT_USER': (DETAILS,), 'CQL_SEARCH': (DETAILS,), 'GET_SPACES': (SPACE,),
          'GET_SPACE_BY_ID': (SPACE,), 'GET_PAGE_BY_ID': (PAGE,), 'GET_PAGES_BY_TITLE': (PAGE,),
          'GET_LABELS_FOR_PAGE': (PAGE,),
          'CREATE_PAGE': ('write:page:confluence',), 'UPDATE_PAGE': ('write:page:confluence',),
          'ADD_CONTENT_LABEL': (LABEL, 'write:label:confluence')}
RECALL_SCOPES = (DETAILS, SPACE, PAGE)
PUBLISH_SCOPES = (*RECALL_SCOPES, *SCOPES['CREATE_PAGE'], *SCOPES['ADD_CONTENT_LABEL'])
_BINDING_MISMATCH = 'connection_binding_mismatch'
_NEEDS_ATTENTION = 'connection_needs_attention'
_V2 = '/wiki/api/v2'
_V1 = '/wiki/rest/api'


def _scopes(token, required):
    if token.scopes is None:
        return False
    for scope in required:
        if scope not in token.scopes:
            raise ConnectionNeedsAttention('service_account_scope_missing:' + scope)
    return True


def _read_route(operation, args):
    if operation == 'GET_CURRENT_USER':
        return _V1 + '/user/current', {}
    if operation == 'GET_SPACES':
        return _V2 + '/spaces', {k: args[k] for k in ('status', 'limit', 'cursor') if k in args}
    if operation == 'CQL_SEARCH':
        if args.get('start', 0) != 0:
            raise ConnectorError('read_unavailable')
        return _V1 + '/search', {k: args[k] for k in ('cql', 'expand', 'limit', 'cursor') if k in args}
    if operation == 'GET_PAGES_BY_TITLE':
        return _V2 + '/pages', {'space-id': numeric_id(args.get('space_id')), 'title': args['title'],
                                'status': 'current', 'limit': 2}
    page_id = numeric_id(args.get('id'))
    if operation == 'GET_SPACE_BY_ID':
        return _V2 + '/spaces/' + page_id, {}
    path = _V2 + '/pages/' + page_id
    if operation == 'GET_LABELS_FOR_PAGE':
        return path + '/labels', {k: args[k] for k in ('limit', 'cursor') if k in args}
    query = {'body-format': 'storage', 'include-version': 'true', 'status': 'current'}
    if args.get('labels'):
        query['include-labels'] = 'true'
    if 'version' in args:
        query.update(status='historical', version=args['version'])
    return path, query


def _write_route(operation, args):
    pages = _V2 + '/pages'
    if operation == 'ADD_CONTENT_LABEL':
        return 'POST', _V1 + '/content/' + numeric_id(args.get('id')) + '/label', args['labels']
    common = {key: args[key] for key in ('spaceId', 'title')} | {'status': 'current'}
    if operation == 'CREATE_PAGE':
        return 'POST', pages, common | {'parentId': args['parentId'], 'body': args['body']['storage']}
    page_id = numeric_id(args.get('id'))
    return 'PUT', pages + '/' + page_id, common | {'id': page_id, 'body': args['body'], 'version': args['version']}


def _params(link, base, site, path):
    try:
        origin, link_path, value = cursor_link(link)
        prefix = urlsplit(base).path
        valid_paths = (path, path.removeprefix('/wiki'), prefix + path)
        if (origin not in ('', API_ORIGIN, site) or link_path not in valid_paths
                or (origin == API_ORIGIN and link_path != prefix + path)
                or (origin == site and link_path != path)):
            raise ValueError
        return urlencode({'cursor': value})
    except ValueError:
        raise ConnectorError('read_unavailable') from None


def _normalize(data, base, site, cloud, path):
    if not isinstance(data, dict):
        raise ConnectorError('read_unavailable')
    links = data.get('_links', {})
    if not isinstance(links, dict):
        raise ConnectorError('read_unavailable')
    for obj in (data, links):
        if obj.get('cloudId', cloud) != cloud or obj.get('site', site) != site:
            raise ConnectionNeedsAttention(_BINDING_MISMATCH)
    declared = links.get('base')
    if declared is not None and (not isinstance(declared, str)
                                 or declared.removesuffix('/').removesuffix('/wiki') not in (site, base)):
        raise ConnectionNeedsAttention(_BINDING_MISMATCH)
    # A canonical site is established by the unauthenticated tenant resolution and
    # the HTTPS gateway request, not by a caller-supplied override or CQL row.
    normalized = {'base': site}
    cursors = {_params(link, base, site, path) for link in (links.get('next'), data.pop('_next_header', None)) if link is not None}
    if len(cursors) > 1:
        raise ConnectorError('read_unavailable')
    if cursors:
        normalized['next'] = path + '?' + cursors.pop()
    return data | {'_links': normalized}


class ServiceConfluence:
    def __init__(self, identity, account, site, session, *, cloud=None, request=https_request,
                 is_current=None, suspend=None, is_provisioned=lambda: True, credential_revision=lambda: None):
        validate_site(site)
        validate_account(account)
        self._identity, self._account, self._site = identity, account, site
        self._cloud = cloud
        self._session, self._request = session, request
        self.credential_revision = credential_revision
        self._deadline = ContextVar('service_account_deadline', default=None)
        self._batch = ContextVar('service_account_read_batch', default=None)
        self._is_provisioned, self._is_current, self._suspend = is_provisioned, is_current, suspend
        self._hold = False
        self.hold_reason = None  # Set before ``suspend`` runs, so its owner can record why.
        self._mutations = Lock()

    @contextmanager
    def budget(self, deadline):
        marker = self._deadline.set(deadline)
        try:
            yield
        finally:
            self._deadline.reset(marker)

    @contextmanager
    def verified_reads(self):
        """Prove tenant and account once per token for a batch of reads, and again before it may be used.

        A token always belongs to one account, and every read names the pinned cloud in its URL. So a
        check between two reads with the same token adds nothing to the opening and the closing check.
        Mutations never use this: ``_guard`` proves both immediately before each write.
        """
        marker = self._batch.set({})
        try:
            binding = self.identity()
            yield
        finally:
            self._batch.reset(marker)
        if self.identity() != binding:
            raise ConnectionNeedsAttention(_BINDING_MISMATCH)

    def _until(self):
        deadline = self._deadline.get()
        return monotonic() + 25 if deadline is None else deadline

    def _tenant(self, deadline):
        try:
            data = self._request('GET', self._site + '/_edge/tenant_info', headers={}, body=None, deadline=deadline)
        except WireError:
            raise ConnectionNeedsAttention(_NEEDS_ATTENTION) from None
        cloud = data.get('cloudId') if isinstance(data, dict) else None
        validate_cloud(cloud)
        if data.get('site', self._site) != self._site or (self._cloud is not None and self._cloud != cloud):
            raise ConnectionNeedsAttention(_BINDING_MISMATCH)
        return cloud

    def _gateway(self, method, path, *, cloud, token, deadline, params=None, body=None, dispatched=None):
        base = API_ORIGIN + '/ex/confluence/' + cloud
        url = base + path + ('?' + urlencode(params) if params else '')
        headers = {'Authorization': 'Bearer ' + token.value}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        payload = None if body is None else json.dumps(body).encode()
        if dispatched is not None:
            dispatched()
        reply = self._request(method, url, headers=headers, body=payload, deadline=deadline)
        if method == 'POST' and isinstance(reply, list) and path.endswith('/label'):
            return {'results': reply}
        create = method == 'POST' and path == _V2 + '/pages'
        try:
            result = _normalize(reply, base, self._site, cloud, path)
            if create:
                numeric_id(result.get('id'))
            return result
        except ConnectionNeedsAttention:
            raise
        except ValueError:
            if create:
                raise ConnectionNeedsAttention('publication_author_unverified') from None
            raise

    def _get(self, path, scope, cloud, token, deadline, *, params=None):
        advertised = _scopes(token, (scope,))
        try:
            return self._gateway('GET', path, cloud=cloud, token=token, deadline=deadline, params=params)
        except WireError as error:
            if not advertised and error.status == 403:
                raise ConnectionNeedsAttention('service_account_scope_missing:' + scope) from None
            raise

    def _account_at(self, cloud, token, deadline):
        user = self._get(_V1 + '/user/current', DETAILS, cloud, token, deadline)
        if user.get('type') != 'known' or user.get('accountId') != self._account:
            raise ConnectionNeedsAttention(_BINDING_MISMATCH)
        return ServiceBinding(self._identity, self._account, self._site, cloud), user.get('displayName')

    def _read_authenticated(self, deadline, operation, *, retry=True):
        if not self._is_provisioned():
            raise ConnectionNeedsAttention('service_account_unprovisioned')
        batch = self._batch.get()
        token = None if batch is None else self._session.token(deadline)
        proof = None if batch is None else batch.get(token)
        if proof is None:
            cloud = self._tenant(deadline)
            token = self._session.token(deadline)
        try:
            if proof is None:
                proof = self._account_at(cloud, token, deadline)
                if batch is not None:
                    batch[token] = proof
            binding, name = proof
            response = operation(binding, token, name)
            if not self._is_provisioned():
                raise ConnectionNeedsAttention(_BINDING_MISMATCH)
            self._cloud = binding.cloud_id
            return response
        except WireError as error:
            if error.status == 401:
                self._session.reject(token, deadline)
                if retry:
                    return self._read_authenticated(deadline, operation, retry=False)
            if error.status in (401, 403):
                raise ConnectionNeedsAttention(_NEEDS_ATTENTION) from None
            raise ConnectorError('read_unavailable') from None

    def identity(self):
        return self.account_info()[0]

    def account_info(self):
        return self._read_authenticated(self._until(), lambda binding, _token, name: (binding, name))

    def check_scopes(self, auto_write):
        return self._read_authenticated(self._until(), lambda _binding, token, _name: _scopes(
            token, PUBLISH_SCOPES if auto_write else RECALL_SCOPES))

    def check_label_scope(self):
        deadline = self._until()
        self._read_authenticated(deadline, lambda binding, token, _name: self._get(
            _V2 + '/labels', LABEL, binding.cloud_id, token, deadline, params={'limit': 1}))

    def read(self, operation, args, *, site=None):
        return self._read(operation, args, site, retry=True)

    def _read(self, operation, args, site, *, retry):
        if operation not in _READS or (site is not None and site != self._site):
            raise ConnectorError('read_unavailable')
        deadline = self._until()
        path, params = _read_route(operation, args)
        if operation == 'GET_CURRENT_USER':
            binding = self._read_authenticated(deadline, lambda binding, _token, _name: binding, retry=retry)
            return {'type': 'known', 'accountId': binding.account_id, '_links': {'base': binding.site}}

        def read_bound(binding, token, _name):
            scope, = SCOPES[operation]
            return self._get(path, scope, binding.cloud_id, token, deadline, params=params)

        data = self._read_authenticated(deadline, read_bound, retry=retry)
        if operation == 'CQL_SEARCH' and 'cursor' not in args:
            return {'start': 0} | data  # The initial search offset is known even when Cloud omits it.
        return data

    def publication_read(self, operation, args, *, site):
        try:
            return self._read(operation, args, site, retry=False)
        except ConnectionNeedsAttention as error:
            self.pause(str(error))

    @contextmanager
    def proof(self, *, pending=True):
        """Latch any failed proof of a dispatched or previously attempted mutation."""
        def mark_dispatched():
            nonlocal pending
            self._require_current()
            pending = True

        try:
            yield mark_dispatched
        except BaseException as error:
            if pending:
                reason = str(error) if isinstance(error, ConnectionNeedsAttention) else 'publication_reconciliation_required'
                self._latch(reason)
                if isinstance(error, Exception):
                    raise ConnectionNeedsAttention(reason) from None
            raise

    def write(self, expected, operation, args, *, verify):
        if operation not in _WRITES:
            raise ConnectorError('unknown_service_account_write')
        deadline = self._until()
        if not self._mutations.acquire(timeout=max(0, deadline - monotonic())):
            raise ConnectorError('publication_reconciliation_required')
        try:
            self._require_current()
            method, path, body = _write_route(operation, args)
            with self.proof(pending=False) as dispatched:
                result = verify(self._mutate(operation, method, path, body, deadline, expected, dispatched))
                if result is None:
                    raise ConnectionNeedsAttention('publication_reconciliation_required')
                self._require_current()
                return result
        finally:
            self._mutations.release()

    def _require_current(self):
        if self._hold:
            raise ConnectionNeedsAttention(_NEEDS_ATTENTION)
        if self._is_current is None or not self._is_current():
            raise ConnectionNeedsAttention('auto_write_disabled_or_reconfigured')

    def _guard(self, expected, deadline, *, retry=True):
        try:
            cloud = self._tenant(deadline)
            token = self._session.token(deadline)
            _scopes(token, PUBLISH_SCOPES)
            binding, _ = self._account_at(cloud, token, deadline)
            if binding == expected and self._is_provisioned():
                return cloud, token
        except WireError as error:
            if error.status == 401:
                self._session.reject(token, deadline)
                if retry:
                    return self._guard(expected, deadline, retry=False)
        except ConnectorError:
            pass
        self.pause(_NEEDS_ATTENTION)

    def _mutate(self, operation, method, path, body, deadline, expected, dispatched):
        for _ in range(2):
            cloud, token = self._guard(expected, deadline)

            def dispatch(cloud=cloud, token=token):
                return self._gateway(method, path, deadline=deadline, body=body, cloud=cloud, token=token,
                                     dispatched=dispatched)

            try:
                response = self._session.use_if_current(token, deadline, dispatch)
            except WireError as error:
                self._mutation_error(operation, token, deadline, error)
            if response is not None:
                return response
        return self.pause(_NEEDS_ATTENTION)

    def _mutation_error(self, operation, token, deadline, error) -> NoReturn:
        status = error.status
        if error.scope_denied or (status == 403 and token.scopes is None):
            raise ConnectionNeedsAttention('service_account_scope_missing:write') from None
        if status in (401, 403):
            if status == 401:
                self._session.reject(token, deadline)
            raise ConnectionNeedsAttention(_NEEDS_ATTENTION) from None
        if operation == 'CREATE_PAGE' and 200 <= status < 300:
            # The create was acknowledged, but its page cannot be located for readback.
            raise ConnectionNeedsAttention('publication_author_unverified') from None
        if operation == 'ADD_CONTENT_LABEL' and status == 409:
            raise ConnectionNeedsAttention('publication_label_conflict') from None
        raise ConnectionNeedsAttention('publication_reconciliation_required') from None

    def _latch(self, reason):
        if not self._hold:
            self._hold = True
            self.hold_reason = reason
            # The callback is bound to the originating profile and generation, even
            # if the provider shut down or the operator has since applied another setup.
            if self._suspend is not None:
                self._suspend()

    def pause(self, reason) -> NoReturn:
        if self._is_current is not None and self._is_current():
            self._latch(reason)
        raise ConnectionNeedsAttention(reason) from None


def client_budget(client, deadline):
    return client.budget(deadline) if isinstance(client, ServiceConfluence) else nullcontext()


def verified_reads(client):
    return client.verified_reads() if isinstance(client, ServiceConfluence) else nullcontext()
