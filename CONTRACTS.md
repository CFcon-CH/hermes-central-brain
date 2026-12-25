# Central Brain configuration and adapters

`ConfigV2.from_dict` validates `memory.central-brain` against runtime invariants. The [schema 3 contract](config.v3.schema.json) accepts only `service_account` bindings. Schema 2 and schema 3 connector settings report `legacy_connector_removed` without dispatching or saving. Choose a service account and explicitly Check and Apply. A settings change invalidates a pending Check.

`recall_timeout_seconds` is optional, defaults to 7, and accepts an integer from 1 through 7, below stock Hermes' 8-second external prefetch limit. When loading an existing v2 profile, previously valid values from 8 through 15 are interpreted as 7 without a configuration write. The absolute budget starts at provider prefetch entry.

## Binding and isolation

`ConnectorTarget` holds the tagged connection binding, numeric space ID, key and mapped parents. Service bindings pin identity, expected account, canonical HTTPS site and cloud. Credential files are provisioned separately in the active profile and never exported by the wizard. `Scope.bind(profile_home, target)` identifies the site, space and canonical profile. These are checked before serving an adapter result. The setup backend uses Hermes' authenticated profile scope and a short-lived server-owned Check record; clients cannot supply a verified result or a profile path.

## Search and recall

`search(scope, query, *, limit, deadline) → SearchResult`. The adapter returns `hits`, `verified_empty`, or `unavailable`. An unavailable result is not proof of emptiness. Only site/space-verified, currently visible page IDs reach the model ranker; it can select only supplied IDs or positions. `RecallResult` also represents `disabled` and `privacy_skip`; only a current-turn `hits` result can contribute prompt context. The deadline is absolute on the local monotonic clock.

Automatic recall records ranking order and fallback reason as turn-local diagnostics, separate from result status and prompt context. The activity mirror may also persist the coarse reason `timeout` or `search_unavailable` without ranking details or error text. Lexical fallback uses verified titles with at least one matching query word; failure to find such a match cannot prove the search empty. Profile scope rejection cannot be downgraded to a lexical result.

## Auto-Observe

`features.auto_observe` is an optional strict boolean, default `true`. The authenticated profile-scoped Desktop endpoint `POST /setup/auto-observe` accepts exactly `{"enabled": false}` or `{"enabled": true}` and reports whether persistence was confirmed. It cannot change a checked write binding or grant model consent.

`admit(user, reply, source_titles=(), interjections=(), doubtful=())` returns either a fixed skip reason or validated provenance and brief pairs. It can compare a finding against the original input, what the user wrote while the turn was running, and same-turn recall titles in memory; it does not receive other history or tool output. An opt-out or private material in an interjection blocks the turn like one in the original input. `doubtful` holds interjections of this turn or an earlier one, if nobody can tell which: an opt-out there blocks as well, with the reason `opt_out_unclear`. Outbox delivery is scoped to the profile, checked destination/account binding, and resolved Kanban database. Session identity is hashed into the package key for deduplication, not used to restrict recovery. An eligible provider can retry at initialization, turn start, compression or session end. A stale provider cannot deliver; a fresh provider on the same binding and board can retry across setup generations. Non-primary, brain, and known hand-off contexts neither change the queue nor record activity. A deferred boundary records `failed` / `handoff_deferred` only if pending rows exist for its scope. Nothing leaves the outbox because of its age or number: only a stored result for every finding ends a package, and only `publish` and `decline` store one. `{"enabled": false}` holds what has no card yet: it stays in the outbox, is not sent, and is reported as on hold. `{"enabled": true}` hands it over again. Preview rows without a verifiable delivery scope wait like any other package, but no session routes them to a guessed board; a person can send them.

The card payload carries only `version`, an opaque `destination` hash, and `findings`. Kanban checks the package key inside the board transaction before creating a `brain` card. No card model or provider override is set.

`central_brain_publish` accepts a finding index and a mapped node, with an optional topic slug for wiki merge, or an index and a `decline` reason. The tool re-reads the running card, checks profile and destination scope, and revalidates the admitted text before opening the checked `ATL_broker` connection. Neither page IDs nor replacement bodies are accepted from the model. An observation is immutable on this route; wiki merges resolve the verified `replace_page_id` locally and preserve existing facts. Activity events use `skipped`, `handed_over`, `written`, or `failed` and do not include package contents.

## Writer and publisher

`extract(TurnEvidence, *, deadline) → tuple[Finding, ...]`. Provide a sanitized brief, configured node names and verified related locators, never a transcript. The model may select a mapped node and related IDs. A replacement ID must come from the related IDs and identify the same fact. Only local code sets evidence and labels or chooses the actual destination.

Writer inventory is scoped by the reserved global `cb-managed` publisher label, not `type-observation`. Only a completely read empty marked inventory can skip ranking as verified empty; an incomplete inventory stops automatic publication. The label is not placement, ownership or lifecycle proof. Recall and exact pre-create duplicate checks do not depend on this marker.

`publish(scope, finding, *, idempotency_key, deadline) → PublicationReceipt`. Publication requires a verified mapped parent, bound site/space, matching pre-write connection check and current Auto-Write consent. Same-fact updates reuse the existing page and supply the next version; new pages have the mapped numeric parent. Add and verify missing labels without removing other labels. Never delete or quarantine content. Never return a receipt for an uncertain readback. See [Observation Writer](OBSERVATION-WRITER.md) for the non-atomic connection check limitation.
