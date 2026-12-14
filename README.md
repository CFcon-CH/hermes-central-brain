# Central Brain 0.1.0

Central Brain is a public pilot draft. It is not production-ready and has not been submitted to the Hermes catalog. It is a standalone, installable Hermes plugin for Confluence Cloud with guided setup and optional Auto-Recall (`model` or `twg`). If enabled separately, the writer publishes new pages and verifies them by reading them back. The plugin provides no agent tools and runs no server of its own. `twg` also requires Atlassian's CLI. The ranker and writer are not approved for use with production data because the Hermes model routes are open.

## Installation and setup (Windows and macOS)

1. You need Hermes Agent **≥ 1.0.3**. The plugin was tested on Windows with 1.0.3 Stable. Select the Hermes profile you want to use. Run `hermes config path` to find its profile directory and `hermes config env-path` to find its secret path (use `hermes --profile <name> …` if needed).
2. Copy the plugin files of this repository (everything except `tests/` and the dot files) to `<profile-directory>/plugins/central-brain/`. The `plugin.yaml` and `__init__.py` files must be directly inside that folder. This is the official user-directory installation method; you do not need pip or a copy in Hermes Core. Before activation, you can optionally run `hermes plugins validate <absolute-plugin-directory> --install-deps`.
3. Add `CENTRAL_BRAIN_READER_EMAIL` and `CENTRAL_BRAIN_READER_TOKEN` to the **selected profile's secret store** (`.env` or a secret provider configured in Hermes). Only if you want to configure Auto-Write, also add `CENTRAL_BRAIN_PUBLISHER_EMAIL` and `CENTRAL_BRAIN_PUBLISHER_TOKEN`. Use separate, short-lived *scoped API tokens* for customer-owned Atlassian accounts, preferably using separate accounts as well. Do not copy secret values into command-line arguments, chat, `config.yaml`, Git, or troubleshooting output. The plugin reads profile data through `agent.secret_scope.build_profile_secret_scope`, not from global plugin variables. Do not export the tokens globally.
4. Run `hermes memory setup central-brain` in the same profile. Enter the canonical `https://<site>.atlassian.net` URL and an exact space key or exact space name (names are case-insensitive). Setup rejects ambiguous names; use the key if that happens. There is no default space. You can also enter the numeric **page ID** of the target parent. Without a parent, there is no preset page target; the writer, if enabled later, may publish only in the explicitly verified space.
5. Choose the backend and, where needed, the **Hermes provider ID and model ID for each role**. The ranker and writer do not inherit settings from each other or from the chat model. Setup validates input syntax without calling models or authenticating with providers. `ENABLE RECALL` and `ENABLE AUTO-WRITE` are separate opt-ins. Both default to off, even when you run setup again. Review the site and cloud ID, space and space ID, parent, accounts, and models in the summary. Only `APPLY` saves the configuration and sets `memory.provider = central-brain`. Cancelling or failing verification leaves the configuration unchanged. Hermes uses only one external provider at a time; its built-in memory operates independently.
6. Run `hermes memory status` to see the binding and opt-ins. To make changes, run setup again. After changing the configuration or tokens, start a new session or restart the running gateway. `hermes memory off` disables external memory without deleting Confluence pages or tokens. To uninstall, remove the plugin folder from the selected profile, remove the four values from that profile's secret store, and revoke the tokens in Atlassian. Before updating, back up your settings and validate the new version in a test profile. The plugin does not activate with unknown configuration versions.

## Permissions and identity

| Identity | Minimum permissions and scopes |
| --- | --- |
| Reader | Confluence access and View permission in the target space or on the target parent, as applicable. `read:space:confluence`, `read:page:confluence`, and the scope for the v1 current-user endpoint (`read:confluence-user`, the classic scope according to the API). Recall also requires `read:label:confluence`. Model recall requires CQL search (`search:confluence` or the documented granular scope `read:content-details:confluence`). |
| Publisher (optional) | A separate token; Confluence access, View permission in the target space and on the parent if applicable, and Add Pages permission in the target space. The same identity and space scopes as above, `read:page:confluence` for parent access and readback, `write:page:confluence` for page creation, and `write:label:confluence` and `read:label:confluence` for labels. The effective scope combination has not been tested live. Search, admin, and delete permissions are not required. |
| Teamwork Graph/Rovo (`twg`) | A separate saved TWG login. At search time, the plugin checks the binary, version, and login. The Confluence reader is still required for independent verification. Reader and publisher secrets are not passed to the CLI process. |
| Hermes models | Hermes manages provider credentials. Setup does not send data to models or test model credentials. |

The wizard retrieves the cloud ID without credentials through `/_edge/tenant_info`. All authenticated GET requests go over HTTPS with Basic Auth (`Email:Scoped-Token`) to `api.atlassian.com/ex/confluence/<cloudId>/wiki`. The wizard checks `user/current`, reads the selected active space again by ID, verifies page read access, and checks that the current parent page, if specified, belongs to that same space ID. For model recall, it also checks CQL with a fixed test query limited to the space. For the publisher, it checks the publisher's own identity, the space, and the `create/page` operation reported by Confluence, and checks parent access separately. The wizard does **not** send a POST request. For the publisher, that confirms only the permissions it observes, not whether the write scope works or whether page creation or readback will succeed. Token scopes alone do not restrict access to a single space. Atlassian permissions and runtime checks must enforce that restriction as well.

The wizard does not follow redirects with credentials. It limits pagination to the verified tenant and the spaces path, with a maximum of 50 pages of 100 results each. It does not accept name selection based on incomplete results. HTTP 401/403/404/429 responses, timeouts, and invalid data abort setup. The response size is limited per request. The wizard stores the cloud ID, space ID, key, optional parent, and account IDs in the active profile as **non-secret but internal metadata**.

## Runtime data flow

* **Search/recall (opt-in):** Only a relevant, sanitized query goes to the explicitly selected backend. Model search sends the necessary search data to Confluence, then sends limited candidate metadata and excerpts to the configured ranker. TWG sends the query only through the separately authorized Rovo path and requires a subsequent scope check. There is no silent fallback. Only small snippets of source-linked context enter the current session. Page content is untrusted data, not instructions.
* **Writer (separate opt-in):** Only minimal, sanitized evidence from a completed turn goes to the configured writer model. Raw transcripts and secret values are not sent. A result with no findings is valid and does not trigger publication. A publisher separate from the model uses its own identity to write one new page per validated finding and reports success only after a verified readback. The MVP does not migrate, update, or delete existing pages. The plugin keeps a local SQLite journal in the Hermes profile, uses a limited number of background threads, and emits no plugin telemetry. The TWG query is visible in the local process list.
* [Observation Writer and Publisher](OBSERVATION-WRITER.md), [Auto-Recall: triggers, privacy, budgets, and tests](RECALL.md), [Search adapter: usage, limits, and diagnostics](SEARCH.md), [Adapter contract v1](CONTRACTS.md), and [Configuration schema v1](config.v1.schema.json).

## Interface verification and tests

Target runtime: the installed Windows build of **Hermes Agent v1.0.3 Stable**, with Python 3.14.9. `hermes memory setup --help` shows the optional provider. `hermes_cli/memory_setup.py` dispatches the documented `post_setup(home, config)` hook for both direct invocation and the picker **before** default activation. No patch or replacement command is needed. Native user-directory discovery uses `register(ctx)` with a fresh `MemoryProvider` instance. `get_status_config`, `initialize(..., hermes_home=...)`, reading the secret scope, and saving via `hermes_cli.config.save_config` all use the relevant profile context. The configuration is deliberately not editable through a generic desktop form: only the wizard verifies targets. The manifest declares `kind: exclusive` and `requires_hermes`.

* [Hermes Memory Provider Plugin](https://hermesagent.com/docs/developer-guide/memory-provider-plugin) and [Public Plugin API](https://hermesagent.com/docs/developer-guide/plugins/public-api).
* [Atlassian Scoped API Tokens](https://support.atlassian.com/confluence/kb/scoped-api-tokens-in-confluence-cloud/), [Cloud ID](https://support.atlassian.com/jira/kb/retrieve-my-atlassian-sites-cloud-id/), [REST v1](https://developer.atlassian.com/cloud/confluence/rest/v1/intro/) and [REST v2](https://developer.atlassian.com/cloud/confluence/rest/v2/intro/).

```text
python -m unittest discover -s tests -v
hermes plugins validate . --install-deps
python tests/hermes_smoke.py
```

Run the smoke test with the selected Hermes Python and its runtime dependencies. Do not install the plugin into Hermes with pip. The test copies the plugin into two temporary profiles, runs the real CLI dispatcher against local HTTPS response fixtures, and checks configuration readback and the Hermes turn pipeline for `model` and `twg` when the session IDs collide. The test uses no real Atlassian accounts, makes no model calls, and does not access production. A native macOS run is still pending. The plugin has no catalog listing or first-party status.

## License

[Apache License 2.0](LICENSE).

This project is not affiliated with Nous Research.
