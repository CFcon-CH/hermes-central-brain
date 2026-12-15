"""Allowlisted Hermes Confluence operations and a per-write connection guard."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

ALIAS_REQUIRED = 'ALIAS_REQUIRED'
_SITE = re.compile(r'https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.atlassian\.net')
_READS = frozenset({'GET_CURRENT_USER', 'GET_SPACES', 'GET_SPACE_BY_ID', 'CQL_SEARCH',
                    'GET_PAGE_BY_ID', 'GET_LABELS_FOR_PAGE'})
_WRITES = frozenset({'CREATE_PAGE', 'UPDATE_PAGE', 'ADD_CONTENT_LABEL'})


class ConnectorError(ValueError):
    """Safe diagnostic only; never include a connector response or request payload."""


class ConnectionNeedsAttention(ConnectorError):
    """The chosen connection needs attention before publishing."""


class LabelConflict(ConnectorError):
    """The connector reported a conflict adding a label."""


class Dispatch(Protocol):
    def __call__(self, name: str, arguments: dict, request_id: str, /) -> str: ...


def hermes_dispatch(name: str, arguments: dict, request_id: str) -> str:
    # Private Hermes seam; verified off-turn in the plugin hook and dashboard backend.
    from tools.connectors import dispatch_connector_call
    return dispatch_connector_call(name, arguments, request_id)


def response_site(data: dict) -> str:
    try:
        base = data['_links']['base'].removesuffix('/').removesuffix('/wiki')
    except (AttributeError, KeyError, TypeError):
        raise ConnectionNeedsAttention('connection_site_unverified') from None
    if not _SITE.fullmatch(base):
        raise ConnectionNeedsAttention('connection_site_unverified')
    return base


@dataclass(frozen=True)
class Binding:
    alias: str | None
    account_id: str
    site: str

    def __post_init__(self):
        if self.alias is not None and (not isinstance(self.alias, str) or
                                       not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', self.alias)):
            raise ConnectionNeedsAttention('invalid_connection_alias')
        if not isinstance(self.account_id, str) or not re.fullmatch(r'[a-zA-Z0-9:_-]{1,256}', self.account_id):
            raise ConnectionNeedsAttention('connection_identity_unverified')
        if not isinstance(self.site, str) or not _SITE.fullmatch(self.site):
            raise ConnectionNeedsAttention('connection_site_unverified')


class Confluence:
    def __init__(self, dispatch: Dispatch = hermes_dispatch, *, alias=None, suspend=None, is_current=None):
        self.dispatch = dispatch
        self.alias = alias
        self.suspend = suspend
        self.is_current = is_current
        self.suspended = False

    def _call(self, operation: str, args: dict) -> dict:
        if 'connector_alias' in args:
            raise ConnectorError('connector_alias_override')
        params = args if self.alias is None else args | {'connector_alias': self.alias}
        try:
            raw = self.dispatch('connectors__confluence__' + operation, params, str(uuid4()))
            if not isinstance(raw, str) or len(raw) > 2_000_000:
                raise ValueError
            wire = json.loads(raw)
            if 'error' in wire:
                code = wire['error'].get('code') if isinstance(wire['error'], dict) else None
                if code in (ALIAS_REQUIRED, 'ALIAS_UNKNOWN', 'CONNECTION_REQUIRED', 'CONNECTION_EXPIRED'):
                    raise ConnectionNeedsAttention(ALIAS_REQUIRED if code == ALIAS_REQUIRED else 'connection_needs_attention')
                if operation == 'ADD_CONTENT_LABEL' and code in ('CONFLICT', 'LABEL_ALREADY_EXISTS'):
                    raise LabelConflict('publication_label_conflict')
                raise ConnectorError('connector_call_failed')
            response = wire['response']
            if response['successful'] is not True:
                if operation == 'ADD_CONTENT_LABEL' and response.get('statusCode') == 409:
                    raise LabelConflict('publication_label_conflict')
                raise ConnectorError('connector_call_failed')
            if self.alias is not None and wire.get('account') != self.alias:
                raise ConnectionNeedsAttention('connection_alias_mismatch')
            data = response['data']
            if not isinstance(data, dict):
                raise ValueError
            return data
        except ConnectorError:
            raise
        except Exception:
            raise ConnectorError('connector_response_unavailable') from None

    def read(self, operation: str, args: dict, *, site: str | None = None) -> dict:
        if operation not in _READS:
            raise ConnectorError('unknown_connector_read')
        data = self._call(operation, args)
        if site is not None and response_site(data) != site:
            raise ConnectionNeedsAttention('connection_site_mismatch')
        return data

    def identity(self) -> Binding:
        data = self.read('GET_CURRENT_USER', {})
        account = data.get('accountId')
        if data.get('type') != 'known' or not isinstance(account, str):
            raise ConnectionNeedsAttention('connection_identity_unverified')
        return Binding(self.alias, account, response_site(data))

    def write(self, expected: Binding, operation: str, args: dict) -> dict:
        if operation not in _WRITES:
            raise ConnectorError('unknown_connector_write')
        if self.suspended:
            raise ConnectionNeedsAttention('connection_needs_attention')
        try:
            if self.identity() != expected:
                raise ConnectionNeedsAttention('connection_binding_mismatch')
        except ConnectorError:
            self._hold()
            raise ConnectionNeedsAttention('connection_needs_attention') from None
        if self.is_current is not None and not self.is_current():
            raise ConnectorError('auto_write_disabled_or_reconfigured')
        # Selector resolution is not atomic with the identity probe; documented in the setup spec.
        try:
            return self._call(operation, args)
        except ConnectionNeedsAttention:
            self._hold()
            raise

    def _hold(self):
        self.suspended = True
        if self.suspend is not None:
            self.suspend()
