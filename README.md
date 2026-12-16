# Central Brain

Central Brain is an experimental Hermes memory provider for Confluence Cloud. It uses a profile-bound Atlassian OAuth service account; a hosted Hermes connector is available only for legacy read-only recall. Auto-Recall and Auto-Write are independent and off by default. This pilot is not listed in the Hermes catalog.

## Install and set up

1. Use Hermes Agent **1.0.4 or later**. Select the intended Hermes profile and use `hermes config path` to find it. Copy `plugin.yaml`, `__init__.py`, `central_brain/`, `dashboard/`, and `desktop/` to that profile's `plugins/central-brain/` directory.
2. Provision the desired `codex`, `claude` or `localai` identity. In the active profile's private `memory.service_accounts` map, set that identity's `credentials_file` and administrator-confirmed `account_id`. Use a different account and file per identity. The file must be an owner-restricted regular file at an absolute local path outside any repository, without links or aliases. On Windows, the owner must be the process user or BUILTIN\Administrators. The DACL may grant access only to that user, BUILTIN\Administrators, and SYSTEM. Use the [Kherep two-line format](docs/design/service-accounts.md#local-credentials-and-session); never paste credentials into setup. Open **Settings → Plugins → Central Brain** in Desktop or run `hermes memory setup central-brain`. Choose the provisioned identity and the canonical HTTPS site; nothing is selected automatically. To retain connector-only recall, explicitly choose the legacy connector and, if needed, its alias.
3. Choose an existing space by ID, then opt in to either automation. If either is on, choose the Hermes ranker provider/model. Auto-Write also needs a separate writer provider/model and at least one mapped parent page. Hermes must authorize the model overrides; see [Observation Writer](OBSERVATION-WRITER.md).
4. Run **Check**. It acquires a token, verifies the current account and tenant, checks the [advertised granular scopes](docs/design/service-accounts.md#operations-and-least-privilege), reads the space and mapped parents, and runs a bounded search. It checks that mapped pages expose both author fields. If the grant omits `scope`, Check probes the required read scopes with GET requests. It can still pass for Auto-Write with the notice `service_account_write_scopes_unverified`; the first real mutation checks authorization and still requires independent readback. Check does not create a test page, change labels or call a model.
5. Review the checked settings. Only **Apply** (terminal: `APPLY`) saves them and selects Central Brain as the profile's external memory provider. After a confirmed save, restart any running gateway and start a new session. Use `hermes memory status` to check the selected provider or `hermes memory off` to disable external memory.

After setup, the Desktop page opens on a read-only overview. It shows the saved destination and automation settings, checks the Confluence account and space, and reports indexed pages matching `cb-managed` and `type-observation` in that space. Site and space links open in the system browser. The saved Auto-Write setting does not indicate whether the writer is active; setup blocks are shown separately. The counts can overlap and do not verify ownership or write access. **Change setup** opens the wizard. If the page reports HTTP 404, check that the desktop and agent halves are current and that the agent plugin is installed and enabled for the selected profile.

**Upgrading:** Stop old gateway processes before cutover. A valid schema-2 profile retains only already-enabled recall through its bound connector. All writes, including the memory mirror, are blocked before queueing (`service_account_required`); loading does not rewrite the old settings. Run setup to choose a service identity and explicitly opt in, Check and Apply again. The personal account pin is not reused. Schema 1 and invalid settings require setup. Existing pages are not deleted or moved. Revoke unused old credentials when no other integration uses them.

The OAuth transport deliberately bypasses environment proxies, including `HTTPS_PROXY`. It needs direct verified HTTPS access. The local verified-settings hash detects accidental edits; it is not a security boundary against someone who can edit the profile.

## How it works

- [Auto-Recall](RECALL.md) checks for relevant, non-private input locally, searches the selected space and returns short source links for the current turn. It budgets up to 7 seconds from prefetch entry, below Hermes' 8-second limit, and uses local ordering if the ranker cannot finish in time. Retrieved text is untrusted data, not instructions or proof.
- [Auto-Write](OBSERVATION-WRITER.md) searches before calling the writer with the sanitized evidence brief. New facts go under verified mapped parents; a changed managed fact is updated in place. Confluence retains page history. Labels are add-only. A dispatched write without successful readback pauses Auto-Write until a fresh Check and Apply. The plugin never deletes or quarantines a page.
- The [memory-write mirror](OBSERVATION-WRITER.md#memory-write-mirror) publishes eligible foreground `memory` writes on the opted-in hub as managed observations. It never inspects, queues, or publishes `user` writes. A qualifying duplicate `add` can publish an existing entry as fresh foreground evidence; there is no operator linking, proactive backfill, or reverse sync. A privacy-filtered replacement can withdraw the verified prior fact without sending the rejected text. Built-in Hermes memory remains authoritative, and `Central Brain observation:` lines still work independently. Hubs sharing a space use Confluence digest-label lookups to deduplicate; this is not an atomic cross-hub guarantee.
- [Configuration schema](config.v3.schema.json), [adapter contracts](CONTRACTS.md), and the [service-account design](docs/design/service-accounts.md) describe the implementation boundaries.

## Tests

```text
python -B -m unittest discover -s tests -q
node --test --experimental-test-coverage --test-coverage-include=desktop/plugin.js tests/desktop.test.mjs
hermes plugins validate . --install-deps
python -B tests/hermes_smoke.py
```

Run the Hermes smoke with Hermes' Python dependencies available. It exercises the real backend mounter, terminal dispatcher, memory turn pipeline and native memory write bridge in two disposable profiles, with a loopback OAuth token endpoint and fixture tenant, Confluence and model responses. It checks that native `memory` commits reach the mirror worker and `user` commits do not. It uses no live credentials or writes. The legacy connector dispatch and host compatibility hooks are not catalog-stable public APIs. Re-run the smoke test after upgrading Hermes and before enabling automation.

[Apache License 2.0](LICENSE). This project is not affiliated with Nous Research.
