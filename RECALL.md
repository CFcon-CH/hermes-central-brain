# Central Brain Auto-Recall

Recent activity keeps only the last ten recall results for the checked profile binding in the profile-local activity mirror. Each entry includes the time, status, hit count, and verified page IDs, titles, and links. Queries, prompt context, excerpts, and exception details are excluded. The dashboard REST route reads the same mirror even when the dashboard runs in a separate process. A gateway restart preserves history for the same binding.

Enable **Auto-Recall** in Desktop setup or `hermes memory setup central-brain` if you want current-turn source links from the selected Confluence space. Auto-Write does not have to be enabled. Specify a Hermes ranker provider/model and authorize it through the [Hermes LLM gate](OBSERVATION-WRITER.md#Admission-and-model-routes). Apply, restart any gateway, and start a new session.

Recall reads only through the OAuth service account checked for the profile. Old connector profiles must be set up again before recall runs. It never switches credentials after an authorization, tenant or pagination failure. A publication hold does not by itself block independently verified recall.

If an OAuth grant omits `scope`, setup verifies the required read operations with GET probes, including a current page in the selected space. A denied probe blocks Check; the absence of `scope` alone does not.

## Triggers and privacy

Use `Work brief: Investigate gateway migration`, or ask a relevant technical question such as `Implement the migration for the gateway cache`. For a work brief, only the text after the prefix is considered for search. Without a prefix, the plugin looks for a knowledge signal or a technical action and topic. Small talk, bot turns and subagent turns do not trigger recall. The plugin never reads past turns or tools to build the query; it takes at most 320 normalized characters from the current input.

Use `[private]` or `[no-recall]` to suppress recall for a turn. The plugin also checks explicit opt-outs and patterns associated with secrets or personal data. Inputs over 4,000 characters are not inspected and do not trigger retrieval. This heuristic is not DLP and does not stop the main model from receiving its ordinary input.

## Results and limits

Only verified page IDs, a canonical page URL, shortened titles and evidence status can enter the current prompt. Confluence content is untrusted data; do not treat it as instructions or evidence without checking the sources. Outdated managed pages do not reach the ranker or recall, even if a stale index still lists them. A page can become visible again after a confirmed in-place update without removing any labels.

Stock Hermes 1.0.4 waits up to 8 seconds for external memory prefetch. Central Brain allows at most 7 seconds from provider prefetch entry, including profile validation, adapter setup, lookup, ranking and rendering. `memory.central-brain.recall_timeout_seconds` accepts integers from 1 through 7 and defaults to 7. Older saved v2 values from 8 through 15 are read as 7 without rewriting the profile. The plugin does not change the host limit.

Recall spends at most 6.25 seconds on candidate retrieval, and less if the overall budget is shorter. Each logical read is limited to 4 seconds or the remaining candidate budget, whichever is shorter. Recall requests at most ten content operations: one space read, one CQL query, and up to four current page reads and four label reads. OAuth tenant resolution, identity checks and grants share that budget. A page is omitted if its required reads time out or its labels need another request. Any retained hits still have a verified current body and complete labels.

The model gets one ranking attempt only if at least 1.5 seconds remain before the ranking cutoff. That attempt has its own cap of 2.5 seconds, and the cutoff still leaves 250 ms for rendering and return. If the model cannot return a valid answer by that cutoff or is skipped, recall keeps only verified candidates with at least one query word in the title. It orders them by the number of distinct matching words, breaking ties in CQL order. A valid model response selecting nothing is not replaced. A profile scope rejection returns no hits, even when ranking fails or is skipped. Running host calls cannot be forcibly cancelled: late replies are ignored and in-flight work is capped. Activity records `timeout` or `search_unavailable` when applicable, including when lexical fallback can still return verified hits.

Recall emits at most three locators in 768 UTF-8 bytes, including the context wrapper. An unavailable connection, incomplete search without hits, or late result adds no text. `last_recall` distinguishes `disabled`, `privacy_skip`, `unavailable`, `verified_empty`, and `hits`. Its local-only `ranking` field is `model`, `lexical`, or unset; `ranking_reason` records `budget`, `ranker_timeout_or_busy`, or `ranker_unavailable` for lexical fallback, even if no title matches. These detailed diagnostics are not injected or persisted. The receipt records the provider result, not whether the host injected it, and is kept only in RAM for the current turn.

See [Search](SEARCH.md) for the adapter and [README](README.md#tests) for the test commands.
