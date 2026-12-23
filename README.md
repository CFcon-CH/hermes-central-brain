# Central Brain

**Auto-Observe is on by default for configured profiles.** Substantial primary turns can contribute a sanitized assistant-authored brief. Central Brain hands admitted briefs to the `brain` profile through Kanban. It drains queued briefs on the same binding and board at eligible compression or session end, and retries in the background at provider initialization and eligible turn start. It does not hand over transcripts or tool output. Disable collection in the Central Brain Desktop settings. See [Auto-Observe setup and privacy limits](OBSERVATION-WRITER.md#auto-observe).

![Central Brain: shared memory for agents on Confluence](assets/banner.png)

Central Brain lets Hermes agents recall and share durable work findings in a Confluence Cloud space you choose. It connects through a profile-bound Atlassian service account. **Auto-Recall and Auto-Write are independent and off by default.** This is a manually installed pilot, not a Hermes Market listing.

- **Auto-Recall** searches the selected space on primary user turns and adds a few verified source links when found. It skips private inputs, simple acknowledgements, and commands. It does not treat page content as instructions. [How recall works](RECALL.md)
- **Auto-Write** publishes eligible, validated findings under mapped parent pages. It creates or updates managed pages and reads them back before reporting success. It does not delete pages. [How publication works](OBSERVATION-WRITER.md)
- **Memory mirror** can also publish eligible foreground writes to Hermes' built-in `memory` target from an opted-in hub profile. It never mirrors the `user` target, does not backfill existing entries, and does not sync Confluence edits back into Hermes. [Mirror behavior and limits](OBSERVATION-WRITER.md#memory-write-mirror)

## Prerequisites

- **Hermes Agent 1.0.4** is the tested baseline. The manifest requires `>=1.0.4`; rerun the smoke test after upgrading because the pilot uses some internal Hermes interfaces. The repository CI matrix targets Windows and macOS. Hermes Desktop is optional for terminal-only use.
- A canonical Confluence Cloud site such as `https://example.atlassian.net`, an existing space, and an administrator-provisioned Atlassian OAuth service account. Use the [least-privilege scopes and space permissions](docs/design/service-accounts.md#operations-and-least-privilege) for the features you enable. Auto-Write also needs at least one existing parent page to map.
- Direct verified HTTPS access to the Atlassian endpoints below. For automation, choose a Hermes ranker provider/model; Auto-Write also needs a separately configured writer route.

## Install and set up

1. Select the intended Hermes profile. Use `hermes config path` to locate its configuration, then copy the package files (`plugin.yaml`, `__init__.py`, `central_brain/`, `dashboard/`, and `desktop/`) into that profile's `plugins/central-brain/` directory. Enable Central Brain for the intended profile in Hermes' plugin settings. The Desktop plugin starts switched on. Auto-Recall and Auto-Write still start off.
2. In the profile's private `memory.service_accounts` map, provision the desired `codex`, `claude`, or `localai` identity, or `ATL_broker` for the `brain` publisher, with `credentials_file` and the administrator-confirmed `account_id`. These are service identity labels, not model selections. Use a distinct account and file per identity. Follow the [credential format and OS permission requirements](docs/design/service-accounts.md#local-credentials-and-session). Never paste credentials into the wizard or put them in a repository.
3. Open **Settings → Plugins → Central Brain**, or run `hermes memory setup central-brain` in an interactive terminal. Use the preselected identity or pick a provisioned one, enter the canonical site, and select **Use service account**. Desktop automatically lists the current spaces the account can view. Filter by name or key; a saved space is preselected if it still matches. Then choose the automation, model routes, and parent-page mapping.
4. Run **Check**. This verifies the current account, tenant, space, and any mapped pages, and runs a bounded search. It does not create a test page, change labels, or call a model. If the token grant omits its scopes, the wizard probes read access and may show `service_account_write_scopes_unverified`; a successful Check does not prove that a future write will be allowed.
5. Review the settings and choose **Apply** (type `APPLY` in the terminal). This saves the checked setup and selects Central Brain as the profile's external memory provider. Restart any running gateway for that profile and start a fresh session. With Auto-Recall on, try `Work brief: Investigate gateway migration` in a space that contains relevant pages; a matching turn can include links, but a miss is not a setup failure.

## Configuration

| Setting | What it controls |
| --- | --- |
| Profile and destination | One checked identity and canonical site, one existing space, and named parent mappings for Auto-Write. There is no automatic switch to another identity. |
| `memory.central-brain.features.recall`, `memory.central-brain.features.auto_write` | Independent opt-ins. Use **Change setup → Check → Apply** to change the destination, model routes, or automation. |
| `memory.central-brain.recall_timeout_seconds` | `1`–`7` seconds, default `7`, within Hermes' own prefetch limit. |
| `plugins.entries.central-brain.llm` | Hermes' authorization for provider/model overrides. Set narrow allowlists following the [model-gate example](OBSERVATION-WRITER.md#admission-and-model-routes). |

Use `hermes memory status` to check the selected provider and `hermes memory off` to disable external memory. Schema 2 and schema 3 connector settings report `legacy_connector_removed`. They cannot run recall, Auto-Write, or the memory mirror. Provision a service account, then run setup, Check and explicitly Apply. Reading the old settings does not rewrite them. Older or invalid settings require setup. Existing pages are not moved or deleted. See the [configuration schema](config.v3.schema.json) and [adapter contracts](CONTRACTS.md).

## Desktop overview

A configured profile opens on a read-only overview with saved destination and automation settings, account and space checks, and three indexed counts for the configured space:

- **Pages written by Central Brain** counts pages with the `cb-managed` label, which marks pages published by the plugin since it was set up.
- **Observation pages** counts pages with the `type-observation` label, including older pages that may have been created by earlier tools.
- **All pages in space** counts current pages visible to the configured Confluence account, regardless of label. This total does not imply write permission.

The counts may overlap and should not be added together. A saved Auto-Write switch is not proof that the writer is active; setup blocks and publication holds are shown separately. Site and space links open in the system browser. Select **Change setup** to reopen the wizard.

The **Brain** chip on the right side of the Hermes Desktop status bar shows a green dot when the Confluence connection and both page counts are verified and no observation failed to save. A red dot means that the connection is unavailable or that saving fails. An amber dot means that a page count or the saving status is unknown, or that nothing was saved yet since this version was installed. Hover for the last saved observation, the last save error with its reason, the number of observations waiting to be saved, the page counts, and the latest recall and activity. **Connected** alone means that reading works; if saving fails, the label says so. **Last activity** includes skips and hand-offs and does not prove that anything was saved. Select **Brain** to open Central Brain Settings. **Recent activity** shows up to ten recalls, ten observation-write or memory-mirror outcomes, and the ten most recently modified `type-observation` pages in the bound space. Times appear in the Desktop window's local time, and page links open in the system browser. The **by Central Brain** badge identifies pages with the `cb-managed` label. The chip and Settings share a 60-second refresh that pauses while the Desktop window is hidden. When observation metadata is incomplete or the read fails, the count and newest modification are unknown.

Recall and write history keeps only metadata: timestamps, result or reason codes, recall hit counts and page references, and links to confirmed writes. It contains no transcripts, queries, evidence briefs, page bodies, or exception details. Restarting the gateway preserves the history for the same binding.

Desktop reads inventory and activity history through the dashboard REST route. Observation metadata comes from Confluence and is cached in memory for 60 seconds. The provider updates `<hermes_home>/central-brain/activity.json` on attach and after each recorded recall or write. This profile-local mirror contains a binding hash, a UTC update timestamp, and the two bounded activity lists. The dashboard only returns history for the checked binding, and a missing mirror means no activity has been recorded since setup. If the route reports history as unavailable, Desktop can fall back to the authenticated `plugin.central-brain.activity` gateway RPC. Desktop never merges the two histories.

![Central Brain overview with example data](docs/media/desktop-overview.png)

![Connection step of the Central Brain setup wizard with example data](docs/media/desktop-setup.png)

## Privacy and data flow

- **Atlassian network access.** The service-account transport sends the OAuth client ID and secret to `auth.atlassian.com` for a short-lived bearer token. It checks tenant identity at the configured `*.atlassian.net` site without authorization and sends the bearer only to `api.atlassian.com` for Confluence operations. Reads can include search terms, page bodies, versions, and labels; authorized writes send managed observations and labels. When Auto-Write searches for related pages, it sends terms derived from the admitted brief to Confluence **before** the writer proposes a finding or the plugin checks it. Those terms can reach Atlassian even if nothing is published. The transport requires TLS and ignores environment proxies, including `HTTPS_PROXY`. There is no plugin telemetry or usage reporting.
- **Files and background work.** This pilot reads the provisioned `memory.service_accounts.<identity>.credentials_file` directly from disk, outside the plugin tree. The client credentials remain in that owner-restricted file; the plugin keeps tokens in process memory, not in the wizard, journal, or a token file. It reads profile settings and, for explicit publication lifecycle directives, checks the originating user row and message identifier in Hermes' session data. It saves checked settings to the profile and keeps a local SQLite publication journal with opaque keys/digests, binding and page/revision state, not observation text or credentials. Recall and publication can use bounded background threads in the current Hermes process; the plugin does not launch shell commands. The documented claim-repair command is an operator action, not a background job.
- **Ranker (`central_brain_ranker`).** During eligible recall, the configured Hermes model can receive a filtered current-turn query and bounded candidate page IDs, titles, and excerpts. Auto-Write can also use this ranker with an admitted brief and verified related candidates. Recall can fall back to local title ordering when the ranker is unavailable or late; the plugin does not switch Atlassian identities. Only short verified source locators enter the current assistant prompt.
- **Writer (`central_brain_observation_writer`).** With Auto-Write enabled, the configured Hermes model can receive a short, sanitized evidence brief from an eligible completed turn or foreground memory write, the mapped node names, and IDs and titles of up to three verified related pages. It does not get the full transcript, tool output, raw message ID, or the previous memory entry. It proposes findings; the plugin checks each proposal before publication.
- **Hermes model fallback.** The ranker and writer both use the same Hermes plugin LLM interface. Hermes can send either request to a fallback model or provider. Central Brain checks the route reported in the response; rejecting a mismatch does not prevent the fallback from having already received the input. Review the data policies for both the selected and fallback routes before enabling either feature.
- **What persists in Confluence.** A managed page can contain admitted finding text and source/lifecycle metadata, including Hermes session and turn identifiers and, where present, writer model provenance, timestamps, Git revision references, and related Confluence page IDs. People with access to the space or page can see this material. Updates preserve Confluence revision history. `cb-managed` marks plugin publication; reserved `cb-*` labels include `cb-digest-*` for exact-match deduplication and `cb-state-*` for lifecycle state. Labels are add-only. `type-observation` is descriptive and also matches imported pages. Withdrawal marks the page outdated and excludes it from Central Brain recall. It does not change Confluence permissions. The finding text and source identifiers remain on the current page, and earlier revisions and existing labels are not deleted.

Use `[private]` or `[no-recall]` to suppress recall for a turn. Local filters are not a data-loss prevention system and do not stop the main Hermes model from receiving its normal input. Leave automation off when the workspace or provider cannot receive this material.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| **HTTP 404 on the Desktop page** | The active Hermes Desktop agent does not have a current, enabled Central Brain plugin. Open the agent list, select the agent that uses Central Brain, then press Refresh. If the error persists, check that the package is current, installed, and enabled for that agent. |
| **Memory saved locally, but no mirrored page after `--oneshot` or a non-TTY run** | A short-lived CLI process can exit before the background mirror finishes; a successful local `memory` write is not a Confluence receipt. Use an interactive session or long-running gateway for mirroring. Inspect the destination and safe status before trying again; a write may already have landed. |
| **Recall returns nothing** | Check the active profile, Auto-Recall, the space and the query. A privacy skip, empty search, and unavailable search differ; see the [recall diagnostics](RECALL.md#results-and-limits). An expired or denied connection does not trigger a fallback to another credential. |
| **Auto-Write is on but paused** | Check the service-account binding, scopes, parent mapping, and model allowlists. Resolve any failed readback or ambiguous write before running a fresh **Check → Apply**. Never assume an unconfirmed mutation did not happen. See [writer recovery](OBSERVATION-WRITER.md#recovering-a-stuck-local-claim). |

## Tests

```sh
python -B -m unittest discover -s tests -q
python -m coverage run -m unittest discover -s tests -q
python -m coverage report
node --test --experimental-test-coverage --test-coverage-include=desktop/plugin.js tests/desktop.test.mjs
```

As in [Central Brain CI](.github/workflows/central-brain-ci.yml), stage a clean checkout as `central-brain` next to `.hermes-ci-source` (the pinned Hermes source with its locked Python dependencies). From their parent directory, run the following in a POSIX shell. The first command uses a fresh, disposable Hermes home just for validation.

```sh
validation_home=$(python -c 'import tempfile; print(tempfile.mkdtemp())') &&
  HERMES_HOME="$validation_home" uv run --project .hermes-ci-source --no-sync hermes plugins validate central-brain --install-deps --json
uv run --project .hermes-ci-source --no-sync python -B central-brain/tests/hermes_smoke.py
```

The smoke test uses isolated profiles, loopback OAuth and Confluence fixtures, and stubbed model responses; it does not contact a live tenant or prove production grant permissions.

[Apache License 2.0](LICENSE). Central Brain is not affiliated with Nous Research.
