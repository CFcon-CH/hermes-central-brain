# Central Brain observation writer

Auto-Write is off by default. Enable it for the intended Hermes profile, map at least one existing parent, and choose a ranker and writer provider/model. Check is read-only; use Apply to save the verified setup.

## Admission and model routes

An opted-in primary turn can publish automatically without a prompt or nonce for each turn. The main assistant emits at most one short `Central Brain observation: ` line when there is a durable, shareable fact. For ordinary observations the plugin takes only that line. For an explicit lifecycle directive it checks the latest non-steer user row against the original input and derives an opaque turn ID from Hermes' durable `message_uid`. Mid-turn `/steer` rows are not lifecycle inputs. If the originating row or its UID cannot be verified, the directive does not publish; the plugin does not search older rows for matching text. It does not send the transcript, raw message UID, other reply text or tool output to the writer. Irrelevant, private, bot and non-primary turns are excluded, and the brief must be 20–500 printable characters and pass the local privacy filter. The filter is not a general DLP system. Leave Auto-Write off for work that requires stronger isolation.

The plugin searches the bound space before compiling writer input. The writer receives only the sanitized brief, mapped node names, and the IDs and titles of up to three verified related pages. An unavailable search stops publication; an empty complete search is a different result. The writer must quote the brief exactly and use only mapped nodes and returned related IDs. `replace_page_id`, if present, must name a related page representing the same fact. `{ "findings": [] }` is valid and does not write. See the [response schema](observation.provisional.schema.json).

The two roles go through Hermes' LLM gate, using `central_brain_ranker` and `central_brain_observation_writer`. Configure narrow `plugins.entries.central-brain.llm` allowlists for the selected models. For example, with two synthetic model IDs on the same provider:

```text
hermes config set plugins.entries.central-brain.llm.allow_provider_override true
hermes config set plugins.entries.central-brain.llm.allow_model_override true
hermes config set plugins.entries.central-brain.llm.allowed_providers '["openrouter"]'
hermes config set plugins.entries.central-brain.llm.allowed_models '["vendor/ranker-model", "vendor/writer-model"]'
```

The plugin rejects a response reported from a different route. Hermes itself can fall back internally depending on the runtime/provider; response verification does not prevent an internal fallback from seeing the request. Do not enable automation when that behavior is unacceptable for the data.

## Memory-write mirror

Eligible built-in Hermes memory writes become managed observation pages in the bound space through `MemoryProvider.on_memory_write`. The hub's built-in memory remains authoritative; the mirror is not a copy of the memory file, and there is no operator linking, snapshot, reload, proactive backfill, reverse sync, or second connector. `sync_turn` and its `Central Brain observation:` line keep working independently, including the explicit lifecycle directives. See the [design](docs/design/memory-mirror.md) for the pinned Hermes contract.

Admission constraints:

- Anything except `target == "memory"` is rejected before text inspection. Writes targeting `user` are never queued, hashed, logged, or published.
- Mirroring requires an initialized, bound provider with `auto_write` on and a writer route, and is enabled only on the hub profile by deployment; primary context alone does not identify a hub.
- A mirrored write requires primary `agent_context`, a non-bot turn recorded at `on_turn_start`, and foreground provenance: `write_origin == "assistant_tool"`, `execution_context == "foreground"`, and a valid `session_id` matching the active session. Turn eligibility is cleared on session switch or shutdown; missing or conflicting signals, including background review, skip the write.
- The mirror records relayed Hermes memory provenance, not a measured result or a Hermes reply, using the validated session and an opaque source UUID derived from origin, session, optional tool call ID, action, and entry fingerprints. Raw metadata, transcript, and `old_text` are never forwarded to a model.

Full entries are checked locally with `safe_brief` (20–500 printable characters, privacy filter, no truncation) before any external I/O. For an accepted add or replacement, only the new `content` is sent to the writer as evidence. The bound space is searched first; an unavailable search is not an empty one. Writer output is validated the same way as for ordinary observations: exact quote, mapped nodes only, related IDs only from up to three verified candidates. Empty findings mean no write. The [connection guard](#connection-guard-and-known-race) applies to all mutations.

Page decisions per operation:

| Operation | Behavior |
| --- | --- |
| Add | Hermes v1.0.4 emits the same successful callback for a new append and a duplicate add, including in committed batches. A qualifying duplicate add counts as foreground confirmation and may publish a fact without a prior claim, subject to normal admission and deduplication. If no shared digest match exists, use deterministic title lookup and managed-page checks before create. Bind the verified ID after readback. |
| Replace | Resolve the full `metadata.previous_content` through the journal, then directly verify the managed page, mapped parent, and exact prior finding; include it within the candidate limit even if search missed it. Pin `replace_page_id` to that verified related ID, rejecting conflicting model choices or placement, and update the same ID and title at the next version. Never fall back to create. If a supplied replacement fails `safe_brief`, withdraw only the verified prior fact without sending the rejected text to a model or connector. An absent replacement payload does not trigger withdrawal. |
| Remove | Use `metadata.previous_content`, not the possibly empty `content`. Verify the same binding and prior finding, send the existing publisher a withdrawn finding for that page only, mark the body outdated, then append `cb-state-<n>-outdated` with the next global sequence. Preserve history; never delete. Repair a missing label only against the matching withdrawal revision. |

A missing previous entry, unknown binding, ambiguous match, or changed revision stops the mutation. A substring is not identity. An add or replace cannot reconfirm a withdrawn or superseded fact. When a replacement points back to a locally withdrawn or superseded digest, it withdraws only the verified prior binding rather than reviving the historical fact.

Ordering and replay: a bounded FIFO with one context-preserving background drain per provider runs under the existing writer semaphore. Enqueue never waits, and no database, model, or network work happens on the callback thread. Writer deadlines are respected, slots are released on failure, and only safe status codes are reported on overflow or failure. A missed notification cannot roll back Hermes. The profile SQLite journal holds a unique claim per site, space, and exact brief digest, shared with ordinary observation lines, claimed atomically before mutation; it retains page ID, revision, and state, not text, and keeps superseded and withdrawn keys so stale deliveries cannot recreate pages. Replays, including concurrent line capture, reuse the verified result or stop. Pending writes are reconciled by authoritative readback; an uncertain create is never repeated and a second withdrawal number is never allocated. Explicit reconfirmation event keys stay separate.

### Recovering a stuck local claim

A pending body write is eligible for label repair only if the verified revision, author, managed body, original mapped parent/node and stable title still match. Older pending body claims without placement proof cannot be repaired automatically. No reconciliation sends another body update for the original event.

If a body never landed or a later Confluence edit invalidated the claim, an operator can abandon it locally. Stop all Hermes writers for the affected profile and back up its `central-brain-publications.sqlite3`. Verify the exact site, numeric space ID, digest, and current page/history in Confluence before abandoning; a local clear neither repairs nor reverses a remote change. Use the full lowercase digest from the `cb-digest-…` label or compute SHA-256 locally from the exact UTF-8 sanitized brief (no trailing newline). Do not paste the brief into the command or share the journal.

From the plugin checkout, inspect the selected claim and then repeat the command with the exact reported `event` to abandon it:

```sh
python -m central_brain.claim_repair --profile "$PROFILE" --site "$SITE" --space "$SPACE_ID" "$DIGEST"
python -m central_brain.claim_repair --profile "$PROFILE" --site "$SITE" --space "$SPACE_ID" "$DIGEST" --clear-event "$EVENT"
```

For a pending replacement, select the **incoming** digest. The tool removes the paired `replacing` claim only if it still belongs to that event; it does not remove historical `superseded` or `withdrawn` claims. It records the abandoned event so redelivery cannot mutate or retry it. It does not clear create reservations or a connection hold. If the connection is held, follow the normal Check and Apply procedure after resolving the cause. A fresh capture still has to pass normal publication and reconciliation checks.

### Two hubs sharing a space

Confluence is the shared authority. Managed publications, including ordinary observation lines, use a global `cb-digest-<sha256>` label for the exact brief. Before creating, query for the label with space-bound CQL, then read back each matching page and its labels before reusing it. Query again after create and readback. The lowest numeric ID among verified active matches wins; other active matches receive a numbered withdrawal, never deletion. A bound replace or remove checks the prior digest and ignores a competitor only when its managed body and latest global state both prove withdrawal. An active or unproven competitor blocks the mutation with `ambiguous_fact`. A safe replacement separately checks the incoming digest: an active or unproven match is ambiguous, and an all-withdrawn result cannot be republished. A stale label on a changed finding is not identity, and an incomplete query blocks publication.

Indexing and the create/label calls are not atomic. Both hubs can finish before either sees the other's label; later reconciliation can deduplicate matches once they are visible. A CQL miss never authorizes repeating an uncertain create.

## Publication

- The publisher verifies the canonical site, current space ID and key, mapped parent's title path, and each related page. The mapped parent is not the homepage. It searches for a deterministic title before creating anything. Multiple or conflicting matches stop the write. The same managed fact is a duplicate, not another page.
- New pages use `CREATE_PAGE` with the numeric parent ID. Changes to an identified managed page use `UPDATE_PAGE` with the existing page ID/title and the next version; the old content stays in Confluence history. After a failed update, writing pauses. Reconciliation after a fresh Check and Apply uses readback, not another update over a possibly committed revision. Legacy/unmanaged content is not replaced automatically. The page is read back to confirm scope, parent and managed content.
- `ADD_CONTENT_LABEL` adds only missing labels and never removes one. Label application is a separate call; failure or uncertain readback yields no success receipt. A timed-out create is not retried for the same reserved key. There are no quarantine pages, moves to quarantine, deletion requests, or deletes.
- Lifecycle labels use `cb-state-<n>-assumed`, `cb-state-<n>-confirmed`, or `cb-state-<n>-outdated`. Read the complete global label history immediately before the guarded label write and use the highest number plus one (starting at 1, up to 999,999,999). Preserve every earlier label, including plain `outdated`, which counts as withdrawal at number 0. Malformed or oversized labels in the reserved global `cb-state-` namespace hide the page and block publication; foreign label namespaces do not participate. A replay of the already-published state adds no new number. An OAuth label request that returns a conflict pauses the generation rather than issuing a second write. After Check and Apply, reconciliation verifies the page revision and re-reads labels before deciding whether repair is needed. Label allocation is not an atomic Confluence compare-and-set; conflicting states at the same highest number are hidden.
- `Central Brain evidence withdrawn: <fact>` marks the existing body outdated and records the opaque event key and intended page revision before adding the next `outdated` state label. An absent result, access failure, or failed lookup is never evidence of withdrawal. If the label write fails, the body still blocks recall and ordinary updates cannot undo the withdrawal. Redelivery can repair the missing label without rewriting the body, but only after proving the event's revision and author. A same-source legacy body without the matching binding cannot prove that revision and pauses the generation.
- `Central Brain evidence reconfirmed: <fact>` binds the opaque publication key, the observed withdrawal number and the intended page revision in the managed body before appending the next `confirmed` label. Only that same event on that same revision may repair a missing label against the same withdrawal. If the matching confirmation is already present, retry does not allocate again. Different turns may reconfirm unchanged fact text.
- Before binding a fresh event, read the page's older Confluence revisions under the publication deadline. A previous binding can never be reused against a later withdrawal, even if the old label write failed or the newer withdrawal changed only the body. For older bodies without a key, a matching source session/turn blocks replay rather than attempting repair. On upgrade, a matching reconfirmation from the old text-based identity also blocks rebinding, even if it stored a key: the old record cannot distinguish a new occurrence from redelivery. In that case, issue the directive in a new session. An unavailable, mismatched or unreadable revision stops the write. No operator label removal is needed or expected. Reconfirmation restores visibility, not revision evidence that the fact was independently verified. Neither directive creates a new fact.

## Service-account guard

The observation writer and memory mirror share the OAuth service-account publisher. The legacy Hermes connector is read-only; neither path can publish through it, even if an old profile still has its Auto-Write flag enabled.

If a grant omits `scope`, Check tests read access and shows `service_account_write_scopes_unverified`. It does not send a test mutation. A real mutation denied with HTTP 403 on such a grant, or with an explicit insufficient-scope response, triggers `service_account_scope_missing:write` and the same persisted write hold. Correct provisioning, then run a fresh Check and Apply.

Immediately before **every** create, update, and label addition, the publisher independently resolves the canonical site to its pinned cloud and checks the current user with the very token it will send for that mutation. It checks the current opt-in and suspension again before dispatch. A rejected mutation is not retried automatically.

Every mutation uses one write hold from dispatch through independent readback. The readback rechecks the pinned tenant and account, then proves the page author for a create or the author of the exact submitted revision for an update. The page creator can be another account when updating. A label addition needs a positive integer revision before dispatch; readback must prove the same valid managed revision and the resulting global labels. A label-only write does not claim body authorship. Any failed dispatch or incomplete proof, including an unusable create response, stops Auto-Write for that setup generation and leaves the claim intact. Ordinary pre-write conflicts do not latch the hold; failed identity or authorization checks still do. Before repairing labels on a pending mirror body write or keyed lifecycle directive, the same write hold covers proof of the managed finding, destination and placement, event marker, exact revision, and pinned author. Only a fresh Check and explicit Apply resume writing; independently verified recall can continue.

The profile journal stores opaque create reservations, a random local instance ID and the writing-suspension marker, not brief text or credentials. It also binds each unfinished fact claim to the checked service identity, account and tenant. A different binding cannot resume the claim or repair its labels (`publication_claim_binding_mismatch`), and a legacy unfinished claim without binding proof is not adopted. Completed facts still deduplicate across bindings. OAuth behavior is verified offline; deployment must run the live setup Check before enabling automation.
