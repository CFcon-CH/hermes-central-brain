"""Shared Confluence operation allowlists, binding, and safe diagnostics."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import ClassVar

_SITE = re.compile(r'https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.atlassian\.net')
_READS = frozenset({'GET_CURRENT_USER', 'GET_SPACES', 'GET_SPACE_BY_ID', 'CQL_SEARCH',
                    'GET_PAGE_BY_ID', 'GET_PAGES_BY_TITLE', 'GET_LABELS_FOR_PAGE'})
_WRITES = frozenset({'CREATE_PAGE', 'UPDATE_PAGE', 'ADD_CONTENT_LABEL'})
BRAIN_IDENTITY = 'ATL_broker'
IDENTITIES = ('codex', 'claude', 'localai', BRAIN_IDENTITY)
_ACCOUNT = re.compile(r'[a-zA-Z0-9:_-]{1,256}')
_CLOUD = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}')


class ConnectorError(ValueError):
    """Safe diagnostic only; never include a connector response or request payload."""


class ConnectionNeedsAttention(ConnectorError):
    """The chosen connection needs attention before publishing."""


class LabelConflict(ConnectorError):
    """The connector reported a conflict adding a label."""


def validate_account(account):
    if not isinstance(account, str) or not _ACCOUNT.fullmatch(account):
        raise ConnectionNeedsAttention('connection_identity_unverified')


def validate_site(site):
    if not isinstance(site, str) or not _SITE.fullmatch(site):
        raise ConnectionNeedsAttention('connection_site_unverified')


def validate_cloud(cloud):
    if not isinstance(cloud, str) or not _CLOUD.fullmatch(cloud):
        raise ConnectionNeedsAttention('connection_binding_mismatch')


@dataclass(frozen=True)
class ServiceBinding:
    transport: ClassVar[str] = 'service_account'
    identity: str
    account_id: str
    site: str
    cloud_id: str

    def __post_init__(self):
        if self.identity not in IDENTITIES:
            raise ConnectionNeedsAttention('service_account_unprovisioned')
        validate_account(self.account_id)
        validate_site(self.site)
        validate_cloud(self.cloud_id)
