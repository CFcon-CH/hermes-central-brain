# Mirror hub memory writes into Central Brain

The hub's built-in memory remains authoritative. Mirror eligible project facts as managed observation pages, not as a copy of the memory file. No backfill, reverse sync or second connector. Keep `sync_turn` and its `Central Brain observation:` line working independently, including the existing explicit lifecycle directives.

## Admission

Hermes v1.0.4 [MemoryProvider](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/agent/memory_provider.py#L233-L241) defines `on_memory_write(self, action: str, target: str, content: str, metadata: Optional[dict[str, Any]] = None) -> None`. The [manager](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/agent/memory_manager.py#L798-L888) redacts before dispatch and passes `metadata` by keyword to this signature. It expands committed, non-staged batches in order. A patch arrives as `replace` with the entire edited entry.

- Reject anything except `target == "memory"` before inspecting text. Never queue, hash, log or publish `user`. Require an initialized, bound provider with `auto_write` on and a writer route. Require boolean `memory.central_brain_mirror_opt_in: true` in the hub profile; primary context alone does not identify a hub. Snapshot opt-in on provider initialization to keep the callback free of config I/O, then recheck it on the worker through the publication guard.
- Require primary `agent_context`, a non-bot turn recorded at `on_turn_start`, and [foreground provenance](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/agent/background_review.py#L831-L846): `write_origin == "assistant_tool"`, `execution_context == "foreground"`, valid `session_id` matching the active session. Clear turn eligibility on session switch/shutdown. Skip missing or conflicting signals, including background review.
- Record relayed Hermes memory provenance, not a measured result or a Hermes reply. Use the validated session and an opaque source UUID derived from origin, session, optional tool call ID, action and entry fingerprints. Never forward raw metadata, transcript or `old_text` to a model.

## One writer, three operations

Apply `safe_brief` locally to each required full entry (20–500 printable characters, privacy filter, no truncation). Reject before external I/O. For add and replace, pass only new `content` as the brief through `_observe` → `run_observation` → `ObservationWriter` → `Publisher`. Search the bound space first; unavailable is not empty. Validate writer JSON: exact quote, mapped node only, related IDs only from up to three verified candidates. Empty findings mean no write.

| Operation | Page decision |
| --- | --- |
| Add | Use normal deterministic title lookup and managed-page checks. Bind the verified page ID to the entry after readback. |
| Replace | Resolve the full `metadata.previous_content` through the journal. Directly verify the managed page, mapped parent and exact prior finding; include it within the candidate limit even if search missed it. Pin `replace_page_id` to that verified related ID, rejecting conflicting model choices or placement. Update the same ID and title at the next version. Never fall back to create. If a supplied replacement fails `safe_brief`, withdraw the bound prior fact instead and never send the rejected text to a model or connector. An absent post-patch payload is not a replacement. |
| Remove | Use `metadata.previous_content`, not the possibly empty `content`. Verify the same binding and prior finding. Send the existing publisher a withdrawn finding for that page only. Mark the body outdated, then append `cb-state-<n>-outdated` using the next global sequence. Preserve history; never delete. Repair a missing label only against the matching withdrawal revision. |

Missing previous entry, unknown binding, ambiguous match or changed revision stops the mutation. A substring is not identity. Neither add nor replace can reconfirm withdrawn evidence.

Reuse the [connection guard](../../OBSERVATION-WRITER.md#connection-guard-and-known-race): check the bound alias, account and canonical site before processing and before each mutation; recheck scope, setup generation and Auto-Write. Failed identity checks or mismatch pause writing until setup is verified and applied again. Confirm page and labels by readback before reporting success.

## Ordering and replay

Use a bounded FIFO with one context-preserving background drain per provider under the existing writer semaphore. Enqueue without waiting; never do database, model or network work on the callback thread. Respect writer deadlines, release slots on failure and report only safe status codes on overflow or failure. A missed notification cannot roll back Hermes.

Extend the profile SQLite journal with a unique claim per site, space and exact brief digest, shared with ordinary observation lines. The current session/turn publication key alone cannot deduplicate across turns. Claim atomically before mutation; retain page ID, revision and state, not text. Serialize transitions on the bound fact, claiming the new digest before replacement. Retain superseded and withdrawn keys so stale deliveries cannot recreate pages. Replays, including concurrent line capture, reuse the verified result or stop. Reconcile pending writes by authoritative readback; never repeat an uncertain create or allocate a second withdrawal number. Keep explicit reconfirmation event keys separate.

## Existing entries and shared-space coordination (v1)

There is no operator linking, snapshot, reload or proactive backfill. Hermes v1.0.4 emits indistinguishable successful callbacks for an actual append and a duplicate add, including in committed batches. A qualifying duplicate `add` is an eligible confirmation in the foreground turn; it may publish a fact without a prior claim, subject to normal admission and deduplication. A removed or superseded fact is not reconfirmed by this callback.

Confluence is the shared authority for two hubs targeting one space. The managed publication path uses an opaque `cb-digest-<sha256>` global label for the exact brief (also for normal observation lines, which share the claim). Query the label by space-bound CQL before create; verify matches by direct page and label read before reuse. After create and readback, query again. The lowest numeric page ID among verified active exact matches wins; mark the other active matches outdated using a numbered withdrawal, never deletion. A bound replacement or withdrawal ignores another match only when its managed body and latest global state both prove withdrawal. Several active matches or an unproven competitor stop a bound mutation with `ambiguous_fact`. A stale label pointing at a changed finding is not identity; an incomplete query or an all-withdrawn result does not authorize publication or reconfirmation.

CQL indexing and creation plus label append are not atomic. Concurrent hubs can each finish before seeing the other's label. The two lookups narrow but cannot close that window; matching pages that are visible to a subsequent reconciliation can be deduplicated. An uncertain create is never repeated on the strength of a CQL miss.
