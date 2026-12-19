"""Central Brain v2 settings and scoped adapter contracts."""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, Protocol

from .onboarding import SetupError, node_map, numeric_id
from .transport import ConnectorError, ServiceBinding

CONFIG_VERSION = 3
LEGACY_CONNECTOR_REMOVED = 'legacy_connector_removed'
ADAPTER_VERSION = 1
RECALL_TIMEOUT_SECONDS = 7  # Stock Hermes allows 8 seconds for external prefetch.
# Kherep evidence axis: every value is readable; an observation run writes only confirmed or assumed.
EVIDENCE_LABELS = frozenset({'evidence-confirmed', 'evidence-assumed', 'evidence-refuted', 'evidence-superseded'})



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
    auto_observe: bool = True

    def __post_init__(self):
        if type(self.recall) is not bool or type(self.auto_write) is not bool:
            raise SetupError('Recall and Auto-Write require boolean flags')
        if type(self.auto_observe) is not bool:
            raise SetupError('Auto-Observe requires a boolean flag')


@dataclass(frozen=True)
class ConnectorTarget:
    binding: ServiceBinding
    space_id: str
    space_key: str
    nodes: dict[str, str]

    def __post_init__(self):
        if self.space_id != numeric_id(self.space_id) or self.nodes != node_map(self.nodes):
            raise SetupError('Non-canonical Central Brain destination')
        if not isinstance(self.space_key, str) or not re.fullmatch(r'~?[a-zA-Z0-9_-]{1,128}', self.space_key):
            raise SetupError('Invalid space key')

    @property
    def site(self):
        return self.binding.site


@dataclass(frozen=True)
class ConfigV2:
    target: ConnectorTarget
    features: FeatureFlags
    ranker: ModelTarget | None = None
    writer: ModelTarget | None = None
    recall_timeout_seconds: int = RECALL_TIMEOUT_SECONDS
    schema_version: int = CONFIG_VERSION

    @property
    def write_enabled(self):
        return self.features.auto_write

    def __post_init__(self):
        if type(self.recall_timeout_seconds) is not int or not 1 <= self.recall_timeout_seconds <= RECALL_TIMEOUT_SECONDS:
            raise SetupError(f'Central Brain recall timeout must be an integer from 1 to {RECALL_TIMEOUT_SECONDS} seconds')
        if bool(self.ranker) != (self.features.recall or self.features.auto_write):
            raise SetupError('An explicit ranker is required when automation is enabled')
        if bool(self.writer) != self.features.auto_write or bool(self.target.nodes) != self.features.auto_write:
            raise SetupError('Auto-Write requires an explicit writer and mapped nodes')

    def to_dict(self):
        data = asdict(self)
        if self.features.auto_observe:
            del data['features']['auto_observe']
        data['target']['binding']['transport'] = self.target.binding.transport
        return {key: value for key, value in data.items() if value is not None}

    @classmethod
    def from_dict(cls, data):
        try:
            version = data['schema_version']
            if legacy_connector(data):
                raise SetupError(LEGACY_CONNECTOR_REMOVED)
            if type(version) is not int or version != CONFIG_VERSION:
                raise SetupError('Run Central Brain setup to replace legacy settings')
            if set(data) - {'schema_version', 'target', 'features', 'ranker', 'writer', 'recall_timeout_seconds'}:
                raise SetupError('Invalid Central Brain configuration fields')
            target = dict(data['target'])
            raw_binding = target.pop('binding')
            if not isinstance(raw_binding, dict):
                raise SetupError('Invalid connection transport')
            binding_fields = raw_binding.copy()
            if binding_fields.pop('transport') != ServiceBinding.transport:
                raise SetupError('Invalid connection transport')
            binding = ServiceBinding(**binding_fields)
            target.setdefault('nodes', {})
            flags = data['features']
            if flags.keys() - {'auto_observe'} != {'recall', 'auto_write'}:
                raise SetupError('Both Central Brain feature flags must be specified')
            ranker = data.get('ranker')
            writer = data.get('writer')
            return cls(ConnectorTarget(binding=binding, **target), FeatureFlags(**flags),
                       None if ranker is None else ModelTarget(**ranker),
                       None if writer is None else ModelTarget(**writer),
                       recall_timeout_seconds=data.get('recall_timeout_seconds', RECALL_TIMEOUT_SECONDS),
                       schema_version=version)
        except (TypeError, KeyError, AttributeError, ConnectorError):
            raise SetupError('Invalid Central Brain configuration; run setup') from None


def legacy_connector(data):
    if not isinstance(data, dict):
        return False
    version = data.get('schema_version')
    if type(version) is int and version == 2:
        return True
    target = data.get('target')
    binding = target.get('binding') if isinstance(target, dict) else None
    return type(version) is int and version == CONFIG_VERSION and isinstance(binding, dict) and binding.get('transport') == 'connector'


@dataclass(frozen=True)
class Scope:
    site_id: str
    space_id: str
    profile_home: str   # Local-only; do not serialize to Confluence or model requests.

    @classmethod
    def bind(cls, home: Path, target: ConnectorTarget) -> Scope:
        return cls(target.site, target.space_id, os.path.normcase(str(home.resolve())))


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
    NO_MATCH = 'no_match'
    UNAVAILABLE = 'unavailable'


@dataclass(frozen=True)
class SearchResult:
    state: SearchState
    hits: tuple[Candidate, ...] = ()
    reason: str | None = None   # stable safe code, not remote payloads, queries or secrets
    truncated: bool = False
    ranking: str | None = None
    ranking_reason: str | None = None  # stable local fallback code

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
    NO_MATCH = 'no_match'
    UNAVAILABLE = 'unavailable'
    PRIVACY_SKIP = 'privacy_skip'
    SKIPPED = 'skipped'
    DISABLED = 'disabled'


@dataclass(frozen=True)
class RecallResult:
    state: RecallState
    sources: tuple[Candidate, ...] = ()
    context: str = ''
    reason: str | None = None
    ranking: str | None = None
    ranking_reason: str | None = None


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
    disposition: Literal['observed', 'withdrawn', 'reconfirmed'] = 'observed'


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
    replace_page_id: str | None = None
    outdated: bool = False
    reconfirmed: bool = False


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
