"""Central Brain public configuration and adapter contracts, version 1."""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, Protocol

from .onboarding import SetupError, VerifiedTarget, cloud_uuid, node_map, numeric_id, site_origin

CONFIG_VERSION = 1
ADAPTER_VERSION = 1
# Kherep evidence axis: every value is readable; an observation run writes only confirmed or assumed.
EVIDENCE_LABELS = frozenset({'evidence-confirmed', 'evidence-assumed', 'evidence-refuted', 'evidence-superseded'})
QUARANTINE_LABEL = 'status-pending-deletion'


@dataclass(frozen=True)
class ModelTarget:
    provider: str
    model: str

    def __post_init__(self):
        if (not isinstance(self.provider, str) or not isinstance(self.model, str) or
                not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', self.provider) or
                not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.:/@-]{0,255}', self.model) or
                '://' in self.model or self.provider.casefold() in ('auto', 'default')):
            raise SetupError('Explicit Hermes provider and model IDs are required (no URL or auto)')


@dataclass(frozen=True)
class FeatureFlags:
    recall: bool = False
    auto_write: bool = False

    def __post_init__(self):
        if type(self.recall) is not bool or type(self.auto_write) is not bool:
            raise SetupError('Recall and Auto-Write require boolean flags')


def _check_target(target: VerifiedTarget) -> None:
    if target.site != site_origin(target.site) or target.space_id != numeric_id(target.space_id):
        raise SetupError('Non-canonical target binding')
    cloud_uuid(target.cloud_id)
    if target.nodes != node_map(target.nodes):
        raise SetupError('Non-canonical node binding')
    if (not isinstance(target.space_key, str) or not 0 < len(target.space_key) <= 255 or
            not target.space_key.isprintable()):
        raise SetupError('Invalid space key')
    accounts = [target.reader_account_id]
    if target.publisher_account_id is not None:
        accounts.append(target.publisher_account_id)
    if any(not isinstance(a, str) or not re.fullmatch(r'[a-zA-Z0-9:_-]{1,256}', a) for a in accounts):
        raise SetupError('Invalid Atlassian account ID')


@dataclass(frozen=True)
class ConfigV1:
    target: VerifiedTarget
    search_backend: Literal['model', 'twg'] = 'model'
    features: FeatureFlags = FeatureFlags()
    ranker: ModelTarget | None = None
    writer: ModelTarget | None = None

    def __post_init__(self):
        _check_target(self.target)
        if self.search_backend not in ('model', 'twg'):
            raise SetupError('Choose model or twg as the search backend')
        searching = self.features.recall or self.features.auto_write  # Auto-Write searches before writing.
        if searching and self.search_backend == 'model' and self.ranker is None:
            raise SetupError('Model search requires an explicit ranker')
        if not self.features.auto_write:
            return
        if self.target.publisher_account_id is None:
            raise SetupError('Auto-Write requires a verified publisher')
        if self.writer is None:
            raise SetupError('Auto-Write requires an explicit writer model')
        if not self.target.nodes:
            raise SetupError('Auto-Write requires at least one mapped space node')

    def to_dict(self) -> dict:
        data = {key: value for key, value in asdict(self).items() if value is not None}
        data['target'] = {key: value for key, value in data['target'].items() if value is not None}
        return {'schema_version': CONFIG_VERSION, **data}

    @classmethod
    def from_dict(cls, data: dict) -> ConfigV1:
        if not isinstance(data, dict) or type(data.get('schema_version')) is not int or data['schema_version'] != CONFIG_VERSION:
            raise SetupError('Unsupported Central Brain configuration version')
        required = {'schema_version', 'target', 'search_backend', 'features'}
        if not required <= data.keys() <= required | {'ranker', 'writer'}:
            raise SetupError('Invalid Central Brain configuration fields')
        try:
            flags = data['features']
            if not isinstance(flags, dict) or flags.keys() != {'recall', 'auto_write'}:
                raise SetupError('Both Central Brain feature flags must be specified')
            return cls(
                target=VerifiedTarget(**({'nodes': {}, 'publisher_account_id': None} | data['target'])),
                search_backend=data['search_backend'],
                features=FeatureFlags(**flags),
                ranker=None if data.get('ranker') is None else ModelTarget(**data['ranker']),
                writer=None if data.get('writer') is None else ModelTarget(**data['writer']),
            )
        except (TypeError, AttributeError):
            raise SetupError('Invalid Central Brain configuration values') from None


@dataclass(frozen=True)
class Scope:
    cloud_id: str
    space_id: str
    profile_home: str   # Local-only; do not serialize to Confluence or model requests.

    @classmethod
    def bind(cls, home: Path, target: VerifiedTarget) -> Scope:
        return cls(cloud_uuid(target.cloud_id), numeric_id(target.space_id), os.path.normcase(str(home.resolve())))


@dataclass(frozen=True)
class Candidate:
    scope: Scope
    page_id: str
    url: str
    title: str
    evidence_label: str | None = None
    excerpt: str | None = None


class SearchState(str, Enum):
    HITS = 'hits'
    VERIFIED_EMPTY = 'verified_empty'
    UNAVAILABLE = 'unavailable'


@dataclass(frozen=True)
class SearchResult:
    state: SearchState
    hits: tuple[Candidate, ...] = ()
    reason: str | None = None   # stable safe code, not remote payloads, queries or secrets
    truncated: bool = False

    def __post_init__(self):
        if not isinstance(self.state, SearchState) or (self.state == SearchState.HITS) != bool(self.hits):
            raise ValueError('Only hits may carry a non-empty result list')
        if self.state == SearchState.VERIFIED_EMPTY and self.truncated:
            raise ValueError('Incomplete search cannot establish verified empty')


class SearchAdapterV1(Protocol):
    def search(self, scope: Scope, query: str, *, limit: int, deadline: float) -> SearchResult: ...


class RecallState(str, Enum):
    HITS = 'hits'
    VERIFIED_EMPTY = 'verified_empty'
    UNAVAILABLE = 'unavailable'
    PRIVACY_SKIP = 'privacy_skip'
    DISABLED = 'disabled'


@dataclass(frozen=True)
class RecallResult:
    state: RecallState
    sources: tuple[Candidate, ...] = ()
    context: str = ''
    reason: str | None = None


class RecallAdapterV1(Protocol):
    def recall(self, scope: Scope, session_id: str, query: str, *, token_budget: int,
               deadline: float) -> RecallResult:
        ...


@dataclass(frozen=True)
class TurnEvidence:
    scope: Scope
    instance_id: str
    session_id: str
    turn_id: str
    sanitized_brief: str
    captured_at: str  # UTC timestamp fixed when the turn was admitted.
    measured: bool = False  # Only a trusted local collector may attest direct measurement.
    related_pages: tuple[Candidate, ...] = ()  # Search-before-write locators and titles, never placement.


@dataclass(frozen=True)
class Finding:
    """Writer handoff. The publisher derives title, labels and body; see OBSERVATION-WRITER.md."""
    observation: str
    evidence: Literal['confirmed', 'assumed']
    node: str  # A configured space node; the publisher files the page under its mapped page ID.
    session_id: str
    turn_id: str
    observed_at: str
    writer: str  # Hermes provider/model that extracted the finding.
    revisions: tuple[str, ...] = ()
    related_page_ids: tuple[str, ...] = ()


class WriterAdapterV1(Protocol):
    def extract(self, evidence: TurnEvidence, *, deadline: float) -> tuple[Finding, ...]: ...


@dataclass(frozen=True)
class PublicationReceipt:
    scope: Scope
    page_id: str
    url: str
    idempotency_key: str
    duplicate: bool = False  # True when an existing page already records the same finding.


class PublisherAdapterV1(Protocol):
    def publish(self, scope: Scope, finding: Finding, *, idempotency_key: str,
                deadline: float) -> PublicationReceipt:
        ...
