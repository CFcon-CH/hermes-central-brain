# Central Brain connector search

`ConnectorSearch(config, scope, client, rank)` searches the selected space through the hosted Confluence connection. The plugin pins one search path; there is no direct HTTP, alternate credential, or search backend fallback. The connector and ranker can be replaced with fixtures in tests.

1. Validate the query, limit, scope and deadline before connector I/O. Re-read the space by its numeric ID through the bound alias or active connection. Compare the site, space key, and current-space status as well as the ID.
2. Run one bounded CQL request for current pages in the bound space, using at most 12 deduplicated, quote-escaped terms. Check the site and space for each returned locator and re-read the page and its labels. Results outside the scope or anything missing required metadata fail closed.
3. Filter before ranking. An `outdated` label always hides the page on this connector: label reads do not identify when the current application occurred, so an earlier body reconfirmation is not proof. A managed body marked outdated also hides the page even if the label is missing. Managed pages never use indexed excerpts; other pages use only short plain-text excerpts and unambiguous evidence metadata.
4. The configured Hermes ranker receives only a bounded list of candidate IDs, titles, optional excerpts, and the query. It must return a JSON `selections` array containing distinct supplied IDs or 1-based positions. The model cannot control evidence state or publication. Only validated locators reach recall or the writer.

`hits` contains verified candidates. `verified_empty` requires enough successful search coverage to check that there were no hits. A partial or invalid result with no usable hits is `unavailable`, not empty. Verified hits can be returned with `truncated` when the bounded query cut off further results. Diagnostics must not contain raw connector errors or queries.

The caller's absolute monotonic deadline controls the result. If the connector blocks beyond it, a worker may continue only until its outstanding host call returns; late results do not enter the turn. The [Auto-Recall](RECALL.md) deadline is shorter than the background writer budget. See [Observation Writer](OBSERVATION-WRITER.md) for Hermes model-route limitations.
