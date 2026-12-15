# Central Brain v2 configuration and adapters

`ConfigV2.from_dict` validates `memory.central-brain` against runtime invariants. The [configuration schema](config.v2.schema.json) describes the stored data. Version 1 is not converted in place: the previous identity and opt-ins are not trusted for a new connection. Setup verifies and explicitly replaces them. An unrelated settings change invalidates a pending Check.

`recall_timeout_seconds` is optional, defaults to 7, and accepts an integer from 1 through 7, below stock Hermes' 8-second external prefetch limit. When loading an existing v2 profile, previously valid values from 8 through 15 are interpreted as 7 without a configuration write. The absolute budget starts at provider prefetch entry.

## Binding and isolation

`ConnectorTarget` holds the alias (or active account selector), expected account ID, canonical HTTPS site identity, numeric space ID, key and mapped parents. No credentials belong here. `Scope.bind(profile_home, target)` identifies the site, space and canonical profile. These are checked before serving an adapter result. Never disclose the local profile path to Confluence or a model. The setup backend uses Hermes' authenticated profile scope and a short-lived server-owned Check record; clients cannot supply a verified result or a profile path.

## Search and recall

`search(scope, query, *, limit, deadline) → SearchResult`. The adapter returns `hits`, `verified_empty`, or `unavailable`. An unavailable result is not proof of emptiness. Only site/space-verified, currently visible page IDs reach the model ranker; it can select only supplied IDs or positions. `RecallResult` also represents `disabled` and `privacy_skip`; only a current-turn `hits` result can contribute prompt context. The deadline is absolute on the local monotonic clock.

Automatic recall records ranking order and fallback reason as turn-local diagnostics, separate from result status and prompt context. Lexical fallback uses verified titles with at least one matching query word; failure to find such a match cannot prove the search empty. Profile scope rejection cannot be downgraded to a lexical result.

## Writer and publisher

`extract(TurnEvidence, *, deadline) → tuple[Finding, ...]`. Provide a sanitized brief, configured node names and verified related locators, never a transcript. The model may select a mapped node and related IDs. A replacement ID must come from the related IDs and identify the same fact. Only local code sets evidence and labels or chooses the actual destination.

`publish(scope, finding, *, idempotency_key, deadline) → PublicationReceipt`. Publication requires a verified mapped parent, bound site/space, matching pre-write connection check and current Auto-Write consent. Same-fact updates reuse the existing page and supply the next version; new pages have the mapped numeric parent. Add and verify missing labels without removing other labels. Never delete or quarantine content. Never return a receipt for an uncertain readback. See [Observation Writer](OBSERVATION-WRITER.md) for the non-atomic connection check limitation.
