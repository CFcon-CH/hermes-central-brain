# Central Brain

Central Brain is an experimental Hermes memory provider for Confluence Cloud. It uses the existing hosted Hermes Confluence connection. Auto-Recall and Auto-Write are independent and off by default. This pilot is not listed in the Hermes catalog.

## Install and set up

1. Use Hermes Agent **1.0.4 or later**. Select the intended Hermes profile and use `hermes config path` to find it. Copy `plugin.yaml`, `__init__.py`, `central_brain/`, `dashboard/`, and `desktop/` to that profile's `plugins/central-brain/` directory.
2. In the intended profile, connect with `hermes connectors connect confluence --alias <name>` and check with `hermes connectors accounts confluence`. In Desktop, enable the plugin and open **Settings → Plugins → Central Brain**. Alternatively, run `hermes memory setup central-brain` in the same profile. If several accounts are active and no alias is saved, enter the alias you want to use. Central Brain never asks for your credentials.
3. Choose an existing space by ID, then opt in to either automation. If either is on, choose the Hermes ranker provider/model. Auto-Write also needs a separate writer provider/model and at least one mapped parent page. Hermes must authorize the model overrides; see [Observation Writer](OBSERVATION-WRITER.md).
4. Run **Check**. It reads the connection, space, and mapped parents and runs a bounded search. It does not create a test page, change labels, or call a model. A successful check does not establish write permissions or model access.
5. Review the checked settings. Only **Apply** (terminal: `APPLY`) saves them and selects Central Brain as the profile's external memory provider. After a confirmed save, restart any running gateway and start a new session. Use `hermes memory status` to check the selected provider or `hermes memory off` to disable external memory.

**Upgrading from configuration v1:** Existing settings do not activate v2. Run setup again and explicitly apply the new connection, space, and opt-ins. The plugin no longer uses its old reader or publisher credentials or the separate CLI search route. Existing pages are not deleted or moved. Remove unused legacy credentials from the profile and revoke them at their issuer if nothing else uses them.

## How it works

- [Auto-Recall](RECALL.md) checks for relevant, non-private input locally, searches the selected space and returns short source links for the current turn. It budgets up to 7 seconds from prefetch entry, below Hermes' 8-second limit, and uses local ordering if the ranker cannot finish in time. Retrieved text is untrusted data, not instructions or proof.
- [Auto-Write](OBSERVATION-WRITER.md) searches before calling the writer with the sanitized evidence brief. New facts go under verified mapped parents; a changed managed fact is updated in place. Confluence retains page history. Labels are add-only. Failed verification is not a success, and the plugin never deletes or quarantines a page.
- The [memory-write mirror](OBSERVATION-WRITER.md#memory-write-mirror) publishes eligible foreground `memory` writes on the opted-in hub as managed observations. It never inspects, queues, or publishes `user` writes. A qualifying duplicate `add` can publish an existing entry as fresh foreground evidence; there is no operator linking, proactive backfill, or reverse sync. A privacy-filtered replacement can withdraw the verified prior fact without sending the rejected text. Built-in Hermes memory remains authoritative, and `Central Brain observation:` lines still work independently. Hubs sharing a space use Confluence digest-label lookups to deduplicate; this is not an atomic cross-hub guarantee.
- [Configuration schema](config.v2.schema.json), [adapter contracts](CONTRACTS.md), and [Desktop design](docs/design/onboarding/spec.md) describe the implementation boundaries. The alias can be reassigned between a write's identity check and execution; see the writer's known limitation before opting in.

## Tests

```text
python -B -m unittest discover -s tests -q
node --test --experimental-test-coverage --test-coverage-include=desktop/plugin.js tests/desktop.test.mjs
hermes plugins validate . --install-deps
python -B tests/hermes_smoke.py
```

Run the last command with Hermes' Python dependencies available. It exercises the real backend mounter, terminal dispatcher, memory turn pipeline, and built-in memory write admission in two disposable profiles. It uses fixture connector and model responses, checks that native `memory` commits reach the mirror worker and `user` commits do not, and makes no live writes. The private connector dispatch and host compatibility hooks are not catalog-stable public APIs. Treat upgrades to Hermes as a compatibility change and re-run the smoke test before enabling automation.

[Apache License 2.0](LICENSE). This project is not affiliated with Nous Research.
