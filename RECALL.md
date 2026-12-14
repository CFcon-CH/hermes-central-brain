# Central Brain Auto-Recall

Enable **Auto-Recall** in Desktop setup or `hermes memory setup central-brain` if you want current-turn source links from the selected Confluence space. Auto-Write does not have to be enabled. Specify a Hermes ranker provider/model and authorize it through the [Hermes LLM gate](OBSERVATION-WRITER.md#Admission-and-model-routes). Apply, restart any gateway, and start a new session.

## Triggers and privacy

Use `Work brief: Investigate gateway migration`, or ask a relevant technical question such as `Implement the migration for the gateway cache`. For a work brief, only the text after the prefix is considered for search. Without a prefix, the plugin looks for a knowledge signal or a technical action and topic. Small talk, bot turns and subagent turns do not trigger recall. The plugin never reads past turns or tools to build the query; it takes at most 320 normalized characters from the current input.

Use `[private]` or `[no-recall]` to suppress recall for a turn. The plugin also checks explicit opt-outs and patterns associated with secrets or personal data. Inputs over 4,000 characters are not inspected and do not trigger retrieval. This heuristic is not DLP and does not stop the main model from receiving its ordinary input.

## Results and limits

Only verified page IDs, a canonical page URL, shortened titles and evidence status can enter the current prompt. Confluence content is untrusted data; do not treat it as instructions or evidence without checking the sources. Outdated managed pages do not reach the ranker or recall, even if a stale index still lists them. A page can become visible again after a confirmed in-place update without removing any labels.

Central Brain defaults to a 15-second wall-clock budget for setup of the recall adapter, lookup, ranking, and rendering. `memory.central-brain.recall_timeout_seconds` can lower the budget to an integer from 1 through 15; existing v2 configurations without the field use 15. Stock Hermes 1.0.4 waits up to 8 seconds for external providers. The shorter limit governs same-turn injection, not provider execution: when the host stops waiting, recall may continue to the provider's own deadline. The plugin does not change the host's policy.

Recall emits at most three locators in 768 UTF-8 bytes, including the context wrapper. An unavailable connector, incomplete search without hits, or late result adds no text. `last_recall` distinguishes `disabled`, `privacy_skip`, `unavailable`, `verified_empty`, and `hits`. It records the provider result, not whether the host injected it: a lookup that completes after the host's wait can record `hits` for the still-current turn even though no sources were injected. Only the current turn's result is kept in RAM; no global or persistent query cache is used.

See [Search](SEARCH.md) for the adapter and [README](README.md#tests) for the test commands.
