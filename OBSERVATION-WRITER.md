# Observation Writer: provisional contract

The writer files Kherep observations in an existing Kherep brain space. It supports the Kherep label axes, a fixed body template, a search before writing, duplicate detection across turns, verified readback, and quarantine of a wrong page. The schema is still provisional, and compatibility with existing production Confluence data has not been confirmed live.

## Opt-in and capture

1. Explicitly enable Auto-Write in the wizard for your own Hermes profile and map at least one space node. Setup remains read-only. No writer starts without opt-in, and the opt-in is invalid unless a writer provider and model, a publisher identity, and at least one node are configured. With the `model` search backend, a ranker is also required.
2. The writer and the ranker call models only through the Hermes plugin LLM facade (`ctx.llm.complete`), under the auxiliary tasks `central_brain_observation_writer` and `central_brain_ranker` that the plugin registers. Each call names the provider and model configured for its role, so `plugins.entries.central-brain.llm` must allow exactly those overrides. Restrict the allowlists to the configured values. This example allows a writer `vendor/writer-model` and a ranker `vendor/ranker-model`, both on `openrouter`:

   ```text
   hermes config set plugins.entries.central-brain.llm.allow_provider_override true
   hermes config set plugins.entries.central-brain.llm.allow_model_override true
   hermes config set plugins.entries.central-brain.llm.allowed_providers '["openrouter"]'
   hermes config set plugins.entries.central-brain.llm.allowed_models '["vendor/writer-model", "vendor/ranker-model"]'
   ```

   Then start a new session in that profile. The writer uses `memory.central-brain.writer`, never `ranker`, the chat model, or inherited slot configuration. Use a canonical model ID that the provider reports back in the result. The plugin does not initiate a fallback of its own and rejects any reply whose reported route differs from the configuration (`writer_route_mismatch`, `ranker_route_mismatch`). A refusal by the trust gate is reported as `writer_model_unavailable` or `ranker_not_authorized`. The host LLM call may still attempt a fallback **internally**, depending on the provider, host version, and type of failure; this interface does not guarantee a route without fallback. Do not configure additional fallback routes for the two task slots, and do not enable Auto-Write if the host routing boundaries are not acceptable for the briefs.
3. For the provisional privacy gate, the first line of the human message in a completed primary turn must be `Central Brain capture: <new UUID>`. Put the actual request after that line. The user can ask for a single **shareable** summary in the final reply that starts with `Central Brain observation: `. The writer extracts nothing unless both markers are present. It also extracts nothing from bot, cron, or subagent turns, or when there is more than one marked line. Keep the same UUID when replaying the same turn; use a new UUID for another turn. There is no automatic transcript fallback.

   The marked line must be 20 to 500 printable characters. The privacy check rejects known sensitive patterns (URLs, email addresses, paths, key words such as token or password, long digit runs, and long opaque strings) instead of masking them for transmission. Git revisions are allowed only as a `<name>@<sha>` binding such as `example-repo@0123456789abcdef0123456789abcdef01234567`, optionally with `-dirty`; each name segment of a binding is still checked. A bare 40 character SHA names no repository and is rejected as an opaque string. The check is **not** a substitute for DLP. Mark only evidence that is explicitly shareable. The hook starts at most four concurrent writers per provider instance and does not queue a turn at capacity (`writer_busy`). Hermes 1.0.3 does not pass `ctx.llm` through to the memory collector; a small compatibility path creates the host's own `PluginContext` facade with the same plugin identity and trust gate, without patching the core or accessing model keys.

## Search before writing

Before the writer model runs, the plugin searches the bound space with the reader identity and the configured search backend, using the marked line as the query. A failed or incomplete search is `related_search_unavailable`: it is unknown, never an empty answer, and nothing is written. Pages labelled `status-pending-deletion` are not offered. The writer model receives only the marked line, the mapped node names, and the IDs and titles of up to three verified related pages. It does not receive user text, the rest of the reply, tool data, the transcript, the profile path, or session or turn IDs. The model is told to return no finding when a related page already records the same observation.

## Schema and labels

* [Provisional JSON Schema](observation.provisional.schema.json): exactly one field, `findings`, which is either empty or holds one object with the full verbatim `quote`, one `node` from the mapped names, and optional `related_page_ids` taken from the supplied related pages. The local validator rejects unknown or duplicate fields, paraphrased excerpts, unmapped nodes (`placement_unresolved`), and invented IDs (`ungrounded_finding`). `{"findings": []}` is a valid success that sends no Confluence write.
* The model never chooses labels, evidence, title, or body. The publisher sets these Kherep labels:

  | Axis | Label |
  | --- | --- |
  | Type | `type-observation` |
  | Evidence | `evidence-assumed`, or `evidence-confirmed` only for a trusted measurement whose revisions are all bound exactly and cleanly as `<name>@<sha>` |
  | Status author | `status-author-model` |
  | Session | `session-<Hermes session ID>`; a session ID that is not a valid label (lowercase letters, digits, `.`, `_`, `-`, at most 80 characters) stops the write with `session_label_unavailable` |
  | Runtime | `runtime-hermes-win` or `runtime-hermes-mac`, computed at write time: `KHEREP_PROFILE=win` or `mac` wins, otherwise Darwin is `mac` and every other platform is `win` |

  A completed Hermes turn alone is relayed evidence, so the hook always writes `evidence-assumed`. A writer never sets `evidence-refuted` or `evidence-superseded`; those values are only read during recall.
* The page title is the first sentence of the observation, cut at a word boundary to at most 120 characters, without trailing punctuation. The ADF body has one paragraph per line, in this order:

  ```text
  Finding: <observation>
  Origin: relayed from a Hermes assistant reply, extracted by writer model <writer model>; evidence status assigned by the Central Brain plugin
  Source: Hermes session <session ID>, turn <turn ID>
  Timestamp: <UTC capture time, YYYY-MM-DDTHH:MM:SSZ>
  Revision: <name>@<sha>                       (one per clean binding in the observation)
  Revision: no exact binding: dirty tree       (once, if any binding is -dirty; never the raw value)
  Related: page <ID>                            (linked, one per related page)
  Related: none; the search before writing found no matching page.
  ```

## Publication, duplicates, and quarantine

* The publisher checks Auto-Write, the exact profile, tenant, and space binding, the actual publisher account ID and separate token, the mapped node and every related page, and the reported permission to create pages. A mapped node must not be the space home page, and its title path must spell the node name: `Operations` is a page titled `Operations`, `Development/General` a page titled `General` whose parent is titled `Development` (trimmed, case-insensitive, as Kherep resolves its nodes). Setup checks the same for every mapped node. It only compares the reader token for equality locally and never sends it in the publication path. It does not use CQL or Rovo.
* Before creating, the publisher looks up the deterministic title in the space. If a current page with that title holds the same `Finding:` paragraph and `type-observation`, the result is a receipt with `duplicate=True` and no new page, whichever turn or runtime wrote it first. A page with that title but other content is `title_conflict`; a matching page in quarantine is `duplicate_pending_deletion`.
* The publisher creates the page with ADF via v2 `POST /pages`, always with `parentId` set to the mapped node, never at the space root. A 4xx answer means no page was created. A lost or malformed answer is `publication_unknown`: the page ID is unknown, so there is no retry and no search recovery. An answered create is never discarded because the deadline passed. Confluence v2 does not accept labels in the create call, so the publisher adds them via v1 `POST /content/{id}/label` right after checking the new page's ID, space, parent, title, author, and body, and then reads back the exact label set.
* Time budget: search, the writer model, and the create share 30 seconds. Labelling with readback and quarantine each have a fixed budget of their own (12 seconds each) that starts when the phase starts. The publisher refuses to create (`publication_budget_exhausted`) unless the caller's deadline still holds both budgets after the create, so a slow search or model cannot leave a new page unlabelled. A refusal after the journal reservation leaves that key reserved, and nothing was sent.
* If any readback check fails for a page created in this run, the page is quarantined, never deleted or updated: the publisher removes `evidence-confirmed` if present, adds `status-pending-deletion`, and reads both back. The plugin logs `<code>; page <ID> quarantine verified|failed; deletion requested` and records the request in the `deletion_request` table of the profile journal. Only an operator decides on deletion. Recall and the search before writing skip quarantined pages.
* The profile's `central-brain-publications.sqlite3` stores the random instance ID, opaque create keys, and deletion requests (page ID, stable code, quarantine state). It stores no briefs or credentials. The create key binds the tenant, space, instance, session, turn, and finding. An atomic SQLite intent prevents another create when the same key is replayed (`publication_reconciliation_required`). Do not reset the database to retry an uncertain attempt. Set up gateway instances as separate profiles and do not clone the SQLite file as part of a profile template.

## Known deviations from the Kherep rules

* **Labels after create (B1 gap 15).** The page and its labels are not written in one call. Creating through v1 `POST /content` with `metadata.labels` was not adopted: it is the legacy path that v2 `POST /pages` replaces, its granular scopes differ from the documented publisher scopes (`write:page:confluence`), and whether it applies the labels atomically under a scoped token could not be verified without a live test space. Between the create and the label call the page exists without labels; the reserved labelling and quarantine budgets bound that window, a duplicate lookup treats an unlabelled page as `title_conflict`, and a failed labelling quarantines the page.
* **No English check.** Kherep requires titles, bodies, and labels in English. The plugin does not check the language of the marked line; the user is responsible for writing it in English.
* **No stitch step after writing.** The search before writing and the title lookup prevent duplicates, but the plugin does not link the new page into related pages or update them afterwards.
* **App findings stay on the shelf.** Kherep files a finding about one app one level below `Development/Forge Apps` or `Development/DC Apps`, under the app's own page, read from the shelf's children at write time. The plugin files it on the mapped shelf itself.
* **Runtime label not yet in the Kherep schema.** `runtime-hermes-win` and `runtime-hermes-mac` follow the `runtime-<runtime>-<win | mac>` pattern, but the Kherep runtime schema lists only `claude-code` and `codex` so far.
* **The Finding paragraph is verbatim.** The Revision lines never carry a dirty binding's raw value, but the `Finding:` paragraph and the title repeat the marked line exactly, including any `<name>@<sha>-dirty` token in it.

**Catalog gate:** `hermes plugins validate --install-deps` passes but reports private imports (`PluginManifest`, `get_plugin_manager`) for the Hermes 1.0.3 `ctx.llm` bridge. Before submitting to the catalog, the integration needs a publicly supported memory collector path for `ctx.llm` or a maintainer decision. The smoke test checks the native memory loader and the plugin LLM gate in-process; it does not establish that the writer works in production under host isolation.

API references: [Hermes Plugin LLM Access](https://hermes-agent.nousresearch.com/docs/developer-guide/plugin-llm-access), [Confluence Cloud v2 Page](https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-page/), [v2 Label](https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-label/), [v1 Content Labels](https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-content-labels/). Before live use, verify the site, label and page formats, specific permissions, and any tenant normalization in an isolated test space. Verification for this task was local only, using mocks.
