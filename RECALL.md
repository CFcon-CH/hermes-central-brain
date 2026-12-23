# Central Brain Auto-Recall

Recent activity keeps only the last ten recall results for the checked profile binding in the profile-local activity mirror. Each entry includes the time, status, hit count, and verified page IDs, titles, and links. Queries, prompt context, excerpts, and exception details are excluded. The dashboard REST route reads the same mirror even when the dashboard runs in a separate process. A gateway restart preserves history for the same binding.

Enable **Auto-Recall** in Desktop setup or `hermes memory setup central-brain` if you want current-turn source links from the selected Confluence space. Auto-Write does not have to be enabled. Specify a Hermes ranker provider/model and authorize it through the [Hermes LLM gate](OBSERVATION-WRITER.md#Admission-and-model-routes). Apply, restart any gateway, and start a new session.

Recall reads only through the OAuth service account checked for the profile. Old connector profiles must be set up again before recall runs. It never switches credentials after an authorization, tenant or pagination failure. A publication hold does not by itself block independently verified recall.

If an OAuth grant omits `scope`, setup verifies the required read operations with GET probes, including a current page in the selected space. A denied probe blocks Check; the absence of `scope` alone does not.

## Triggers and privacy

Auto-Recall searches on each eligible primary user turn, even for a short question like `warum leap?`. A `Work brief:` prefix limits the query to the text after it. The plugin uses only the current input: it normalizes it, removes common German and English function words, and keeps up to 320 characters of content terms in their original order. This does not change write admission or write queries.

Use `[private]` or `[no-recall]` to suppress recall for a turn. The plugin also checks explicit opt-outs and patterns associated with secrets or personal data. Inputs over 4,000 characters are not inspected and do not trigger retrieval. This heuristic is not DLP and does not stop the main model from receiving its ordinary input.

Privacy checks run before any other input checks. Eligible turns that consist only of a fixed set of acknowledgements (such as `ja`, `ok`, `thanks` or `alles klar`), or have no content terms, are recorded as `skipped` (`trivial`). Slash commands are `skipped` (`slash_command`), and runtime envelopes and `Central Brain capture: ` inputs are `skipped` (`runtime`). Privacy retains its own status, `privacy_skip` (`private_input`). The chip tooltip and Recent recalls show the skip reason, not the input. Bot turns, non-primary turns, disabled recall, missing or superseded turns, and recursive calls do not consume history.

## Results and limits

Only verified page IDs, a canonical page URL, shortened titles and evidence status can enter the current prompt. Confluence content is untrusted data; do not treat it as instructions or evidence without checking the sources. Outdated managed pages do not reach the ranker or recall, even if a stale index still lists them. A page can become visible again after a confirmed in-place update without removing any labels.

Stock Hermes 1.0.4 waits up to 8 seconds for external memory prefetch. Central Brain allows at most 7 seconds from provider prefetch entry, including profile validation, adapter setup, lookup, ranking and rendering. `memory.central-brain.recall_timeout_seconds` accepts integers from 1 through 7 and defaults to 7. Older saved v2 values from 8 through 15 are read as 7 without rewriting the profile. The plugin does not change the host limit.

Recall spends at most 6.25 seconds on candidate retrieval, and less if the overall budget is shorter. Each logical read is limited to 4 seconds or the remaining candidate budget, whichever is shorter. Recall requests at most ten content operations: one space read, one CQL query, and up to four current page reads and four label reads. OAuth tenant resolution, identity checks and grants share that budget. A page is omitted if its required reads time out or its labels need another request. Any retained hits still have a verified current body and complete labels.

The model gets one ranking attempt only if at least 1.5 seconds remain before the ranking cutoff. That attempt has its own cap of 2.5 seconds, and the cutoff still leaves 250 ms for rendering and return. If the model cannot return a valid answer by that cutoff or is skipped, recall keeps only verified candidates with at least one query word in the title. It orders them by the number of distinct matching words, breaking ties in CQL order. A valid model response selecting nothing is not replaced. A profile scope rejection returns no hits, even when ranking fails or is skipped. Running host calls cannot be forcibly cancelled: late replies are ignored and in-flight work is capped. Activity records `timeout` or `search_unavailable` when applicable, including when lexical fallback can still return verified hits.

Recall emits at most three locators in 768 UTF-8 bytes, including the context wrapper. Results without hits add no text. `last_recall` distinguishes `disabled`, `skipped`, `privacy_skip`, `unavailable`, `verified_empty`, `no_match`, and `hits`. `no_match` means the model selected nothing from a pool limited only by the CQL result or term cap; it does not establish that the whole space was searched. If a required candidate read did not finish, or ranking failed and no title matched, the result remains `unavailable`.

The activity mirror keeps `no_match` across restarts. The chip tooltip and Recent recalls display it as “no matching pages” and show the reason recorded for `unavailable`, for example “unavailable (timeout)”. For an automatic write skipped with `brief_missing`, the activity view says “nothing saved (no findings in reply)” without changing the stored reason code. Other known reason codes are shown in words as well.

The turn receipt's local-only `ranking` field is `model`, `lexical`, or unset; `ranking_reason` records `budget`, `ranker_timeout_or_busy`, or `ranker_unavailable` for lexical fallback, even if no title matches. These detailed diagnostics are not injected or persisted. The receipt records the provider result, not whether the host injected it, and is kept only in RAM for the current turn.

See [Search](SEARCH.md) for the adapter and [README](README.md#tests) for the test commands.
