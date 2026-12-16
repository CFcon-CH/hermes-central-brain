# Hermes Market readiness: Central Brain

**Decision: hold submission.** The banner, README, and [catalog entry draft](catalog-entry.yaml) are prepared in this repository. The current plugin is a manual-install pilot, not a listed or approved plugin. Passing `hermes plugins validate` is necessary, not the same as passing catalog admission.

Policy source: [Hermes Plugin Catalog README at the pinned Hermes revision](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/plugin-catalog/README.md). Its contents matched the upstream `main` README when checked. Recheck the policy and schema before any future submission.

## Admission checks

| Rules | Current assessment |
| --- | --- |
| 1–5: gate, exact pins, updates and submitter | No submission made. Only a repository owner/major contributor (or an upstream maintainer via a curated sweep) should submit an exact pin for human review. No self-updater identified. Subsequent pins require another reviewed PR. |
| 6: exact capabilities | `register()` registers a memory provider and auxiliary LLM tasks. `prefetch`, `sync_turn`, and `on_memory_write` are memory provider methods, not `register_hook` capabilities; the Desktop route is not an agent tool. There are no registered tools, plugin hooks or middleware, or declared `requires_env` variables. The isolated `plugins validate --json` probe agreed; empty `requires_env` does **not** mean the plugin needs no credentials. |
| 7–8: scan and Desktop SDK | The local validator reported `safe` and passed the Desktop surface check. Rerun on the exact release pin and review any cautions; do not add maintainer-only scan exceptions to the draft. |
| 9: public Hermes surfaces | The validator found no core rebinding, but warned about private imports. Treat these as a separate readiness issue, not as public compatibility established by a green validator. See below. |
| 10: dependencies | No plugin Python dependencies are declared. Repeat catalog validation with `--install-deps` on the release candidate. |
| 11: credential handling | **Blocker.** The sole remaining transport directly reads a credential file and manages the service-account token grant itself. See below. |
| 12: approvals and unattended runs | No approval bypass or automated shell execution identified. The wizard is explicit; Auto-Write is an independent opt-in, not a per-turn prompt. Short-lived, non-TTY sessions are not dependable for mirror completion. Recheck both unattended and interactive paths after changing credentials or host seams. |
| 13: disclosure | The [README disclosure](../README.md#privacy-and-data-flow) describes the current behavior. Before submission, update it for the final credential/host paths and repeat the material disclosures in the PR description. |
| 14: compatibility and version | `>=1.0.4` matches the manifest and the [CI-pinned Hermes 1.0.4 source](../.github/workflows/central-brain-ci.yml), not proof that every later version works. Draft `version: "0.3.0"` mirrors the current manifest. Windows/macOS reflect the CI matrix; no broader platform claim. |
| 15–20: package eligibility | This is an independent memory provider, not a skin or bundled-plugin fork. No executable payload, password-manager backend, infringing-media purpose, or token promotion identified in the candidate. Confirm the provider/catalog name and packaging again at the chosen release pin. |

## Rule 11: move credentials behind Hermes

The profile maps each identity to `memory.service_accounts.<identity>.credentials_file` and an expected `account_id`. [Profile setup](../central_brain/profile_setup.py) resolves that binding; the [credential reader](../central_brain/credential_file.py) opens the file; the [service account client](../central_brain/service_account.py) exchanges the credentials for a bearer via `client_credentials`, caches it in memory, and reacquires it as needed. Permissions, no secret entry in the wizard, and no token on disk reduce exposure but do not exempt direct credential-file reads or plugin-managed OAuth. An empty `requires_env` list is accurate now; changing the declaration alone would not fix this.

- For secrets that Hermes permits a plugin to consume directly, declare them via `requires_env` or secret-bearing `config_schema` and resolve them through `agent.secret_scope.get_secret` in the active agent context. Do not read `.env`, `auth.json`, credential files, vendor stores or raw environment variables to get around that scope. This alone does not make a plugin-managed OAuth exchange compliant.
- For OAuth, the policy calls for a declared `oauth:` client and `credentialed_provider_request`, with HTTPS endpoints and approved API hosts; Hermes must own token handling. The pinned [Hermes OAuth implementation](https://github.com/NousResearch/hermes-agent/blob/3158e0779add50282a6fa69e16e4eb2a26a9a623/hermes_cli/plugin_oauth.py) implements authorization-code and refresh-token flows, not the noninteractive Atlassian service-account `client_credentials` grant used here. Do not present a browser/user grant as the same service identity. If the flow is still unsupported, request a public Hermes-managed grant/request seam or omit that auth path from the catalog build; do not keep the file reader as a fallback.
- A migration should require explicit re-provisioning through Hermes and a fresh **Check → Apply**. Preserve profile isolation, pinned account and tenant, least privilege, and same-credential guard/readback across each mutation. If a supported request helper cannot guarantee those properties, do not ship Auto-Write through it. Re-test credential rotation/revocation, denied access, cross-profile isolation, and ambiguous writes; update capability declarations and disclosures to match the release. This describes a future catalog credential migration, not the removal of the hosted connector. The removed connector is not a fallback.

## Rule 9: replace or remove private integrations

The hosted connector and its private availability, management and dispatch imports are gone. The validator still flags the independent `PluginManifest`/`get_plugin_manager` fallback for `ctx.llm`, profile config locks, and the dashboard `_require_token` helper. Move those parts of [registration](../__init__.py), [profile setup](../central_brain/profile_setup.py), and the [dashboard API](../dashboard/plugin_api.py) to documented equivalents, or omit unsupported paths from the catalog build. Ask for the public seam where none exists. Re-run selected-provider activation, profile/config safety and Desktop route authorization through the actual runtime; a registration probe alone is not enough.

## Rule 13: carry disclosure into release review

The README records the Atlassian HTTPS destinations, credential and other out-of-plugin reads, profile settings and local SQLite journal, bounded background work, and the absence of automatic shell commands or telemetry. It distinguishes three disclosures that must carry forward:

- Auto-Write can send search terms derived from an admitted brief to Confluence before writer proposal checks and even if no page is published.
- Both ranker and writer use the Hermes plugin LLM interface. Hermes may send their inputs to a fallback route before Central Brain can reject a mismatched response.
- Confluence retains finding text and source/lifecycle metadata, including Hermes session and turn identifiers and, where present, writer model provenance, timestamps, revision references, and related page IDs. Withdrawal excludes the page from Central Brain recall without revoking Confluence permissions, removing text or identifiers from the current page, or deleting earlier revisions or existing labels.

After the credential and host changes, revise these disclosures to describe the exact pinned release, and restate the material data flows and permissions in the future PR. Documentation makes this pilot transparent; it does not waive rule 11.

## Release checklist (not executed)

1. Close the blockers, confirm the intended supported platforms and Hermes floor, and retest an isolated install and setup on the actual release candidate.
2. Replace both `<release-commit-sha>` placeholders with the same full lowercase 40-hex SHA. Verify the repository, docs, pinned README and pinned raw GitHub banner are publicly reachable and that the image still measures 1200×600. Do not pin a branch or a tag. Recheck the draft capabilities against both the manifest and the native validator at that SHA.
3. Only with separate authorization, have an eligible submitter open a PR against the upstream catalog. A reviewed and merged entry creates the Market listing; the banner in this repository is not a banner for locally installed plugins.
