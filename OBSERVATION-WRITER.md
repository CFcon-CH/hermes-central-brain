# Central Brain observation writer

Auto-Write is off by default. Enable it for the intended Hermes profile, map at least one existing parent, and choose a ranker and writer provider/model. Check is read-only; use Apply to save the verified setup.

## Admission and model routes

An opted-in primary turn can publish automatically without a prompt or nonce for each turn. The main assistant emits at most one short `Central Brain observation: ` line when there is a durable, shareable fact. The plugin takes only that line, not the rest of the reply, the transcript, or tool output. Irrelevant, private, bot and non-primary turns are excluded, and the brief must be 20–500 printable characters and pass the local privacy filter. The filter is not a general DLP system. Leave Auto-Write off for work that requires stronger isolation.

The plugin searches the bound space before compiling writer input. The writer receives only the sanitized brief, mapped node names, and the IDs and titles of up to three verified related pages. An unavailable search stops publication; an empty complete search is a different result. The writer must quote the brief exactly and use only mapped nodes and returned related IDs. `replace_page_id`, if present, must name a related page representing the same fact. `{ "findings": [] }` is valid and does not write. See the [response schema](observation.provisional.schema.json).

The two roles go through Hermes' LLM gate, using `central_brain_ranker` and `central_brain_observation_writer`. Configure narrow `plugins.entries.central-brain.llm` allowlists for the selected models. For example, with two synthetic model IDs on the same provider:

```text
hermes config set plugins.entries.central-brain.llm.allow_provider_override true
hermes config set plugins.entries.central-brain.llm.allow_model_override true
hermes config set plugins.entries.central-brain.llm.allowed_providers '["openrouter"]'
hermes config set plugins.entries.central-brain.llm.allowed_models '["vendor/ranker-model", "vendor/writer-model"]'
```

The plugin rejects a response reported from a different route. Hermes itself can fall back internally depending on the runtime/provider; response verification does not prevent an internal fallback from seeing the request. Do not enable automation when that behavior is unacceptable for the data.

## Publication

- The publisher verifies the canonical site, current space ID and key, mapped parent's title path, and each related page. The mapped parent is not the homepage. It searches for a deterministic title before creating anything. Multiple or conflicting matches stop the write. The same managed fact is a duplicate, not another page.
- New pages use `CREATE_PAGE` with the numeric parent ID. Changes to an identified managed page use `UPDATE_PAGE` with the existing page ID/title and the next version; the old content stays in Confluence history. After a failed update, read back to reconcile; do not blindly retry over another author's version. Legacy/unmanaged content is not replaced automatically. The page is read back to confirm scope, parent and managed content.
- `ADD_CONTENT_LABEL` adds only missing labels and never removes one. Label application is a separate call; failure or uncertain readback yields no success receipt. A timed-out create is not retried for the same reserved key. There are no quarantine pages, moves to quarantine, deletion requests, or deletes.
- Lifecycle labels use `cb-state-<n>-assumed`, `cb-state-<n>-confirmed`, or `cb-state-<n>-outdated`. Read the complete global label history immediately before the guarded label write and use the highest number plus one (starting at 1, up to 999,999,999). Preserve every earlier label, including plain `outdated`, which counts as withdrawal at number 0. Malformed or oversized labels in the reserved global `cb-state-` namespace hide the page and block publication; foreign label namespaces do not participate. A replay of the already-published state adds no new number. On an explicit label collision, verify the page revision and re-read labels; retry once only if the colliding number is now present and the transition is still allowed. A second conflict, sequence exhaustion on allocation, unknown outcome, or inconsistent readback yields no receipt. Label allocation is not an atomic Confluence compare-and-set; conflicting states at the same highest number are hidden.
- `Central Brain evidence withdrawn: <fact>` marks the existing body outdated before adding the next `outdated` state label. An absent result, access failure, or failed lookup is never evidence of withdrawal. If the label write fails, the body still blocks recall and ordinary updates cannot undo the withdrawal. A retry can repair the missing label without rewriting the body.
- `Central Brain evidence reconfirmed: <fact>` binds the opaque publication key, the observed withdrawal number and the intended page revision in the managed body before appending the next `confirmed` label. Only that same event on that same revision may repair a missing label against the same withdrawal. If the matching confirmation is already present, retry does not allocate again. Different turns may reconfirm unchanged fact text.
- Before binding a fresh event, read the page's older Confluence revisions under the publication deadline. A previous binding can never be reused against a later withdrawal, even if the old label write failed or the newer withdrawal changed only the body. For older bodies without a key, a matching source session/turn blocks replay rather than attempting repair. An unavailable, mismatched or unreadable revision stops the write. No operator label removal is needed or expected. Reconfirmation restores visibility, not revision evidence that the fact was independently verified. Neither directive creates a new fact.

## Connection guard and known race

Central Brain invokes the hosted connector off-turn via Hermes' `dispatch_connector_call`. This bypasses the normal Hermes tool-call hooks and policy middleware, not the hosted gateway's own authorization. Do not rely on local tool-call hooks or middleware to enforce a publication policy for this plugin. When upgrading from the token-based setup, remove old `CENTRAL_BRAIN_*` token entries from the Hermes profile's `.env`; v2 uses the Hermes-managed Confluence connection instead.

Central Brain binds the setup-selected connection alias (or the active account if unnamed) and stores the expected Confluence account ID and canonical HTTPS site identity. Immediately before **every** create, update, and label addition, the plugin repeats the connector's current-user and site check and rechecks its local opt-in. A failed identity check, unknown alias, or changed identity prevents that write and suspends background writing for the current setup. Re-check and explicitly apply setup to resume. Reads independently verify that the selected space ID belongs to the bound site.

**The check and write are not atomic.** Hermes resolves the alias or active account again during execution. A reconnect or reassignment between these calls can still change the destination. In particular, a successful check is not an execution-time credential-generation precondition. Avoid changing the connection while Auto-Write is enabled; disable it before replacing or reassigning the connection. This limitation also applies to the default active-account selector.

The profile journal stores opaque create reservations, a random local instance ID and the writing-suspension marker, not brief text or credentials. Connector writes have been exercised with fixtures; live probing was read-only.
