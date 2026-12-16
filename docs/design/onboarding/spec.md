# Central Brain · Desktop setup v2

Historical design for issue #3, not a shipped interface. The images show the retired hosted-connector prototype. Use the [current setup guide](../../../README.md) and [service-account design](../service-accounts.md) for behavior. Central Brain never asks for credentials. The [first screen](01-connected-light.png) reports connection status; only [Check](06-verified-light.png) establishes read access. Only [Apply](07-review-light.png) saves settings. All examples are synthetic.

## Placement and navigation

Register Central Brain with `ctx.registerSettingsPage` in the unified desktop plugin. Settings > Plugins owns the rail and breadcrumb. Use SDK rows, switches, selects, inputs, status text and buttons with inherited skin and focus styles. The mockups show a 780 px content column at 1120 × 860. At narrow widths stack controls, wrap values, use “Step n of m · title” and keep the footer reachable by scrolling. Announce progress and errors, associate messages with fields, focus the new heading or first invalid field and respect reduced motion. A checkmark means step complete, not saved.

Both plugin halves must be enabled. If the desktop surface is unavailable, offer `hermes memory setup central-brain` for the same profile. Both clients use one Python service for discovery, validation, verification and persistence. Neither can bypass a missing connection. Before building, verify read-only connector dispatch outside an agent turn in both the desktop backend and a background hook. Stop if either cannot perform a space-scoped search. These screens do not assert that support has been verified.

## Flow and validation

1. **Connection.** Use the saved alias, or the sole active hosted Confluence account if no alias is saved. If several are active and no alias is saved, show `ALIAS_REQUIRED` and ask the user to enter an alias. Pending and retired accounts are not selectable. Only Connected enables Continue. To connect, use `hermes connectors connect confluence --alias <name>`; to check accounts, use `hermes connectors accounts confluence`. Offer Refresh and show safe reason codes without account details. If the binding changes or disappears later, return here, clear the target and mappings, and invalidate the check.
2. **Space.** Load accessible current spaces through that connection. Display a searchable list, no default; distinguish duplicate titles with a stable space ID. Keep the selected ID and connection binding, never infer a match from title alone. Handle loading, empty, failure and retry separately. Reject incomplete or inconsistent pagination. A change of space clears all mappings. A missing or changed selection at Check requires reselection.
3. **Automation.** Both switches start off on every setup, including reconfiguration. Preserve deliberate choices on Back. Auto-Recall adds short source-linked context on relevant primary turns. Auto-Write independently searches for related facts and sends a sanitized brief and limited context to the authorized writer. Once applied, enabled actions run automatically in the background without a prompt per turn. Both off is valid. Disabling writing clears the draft writer and mappings; after Continue omit Nodes and renumber Check and Review. Do not change live settings while editing.
4. **Recall model.** Use connector search with model ranking, not a second sign-in or a silent transport fallback. Require an explicit ranking provider and model if either switch is on, including writing alone. Require a separate writer target when writing is on. With both off show neither input pair and clear unused targets. Trim both fields; reject incomplete pairs. Provider must fully match `[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}` excluding `auto` and `default` ignoring case. Model must fully match `[a-zA-Z0-9][a-zA-Z0-9_.:/@-]{0,255}` without `://`. Hermes must authorize model overrides at runtime.
5. **Nodes.** For Auto-Write, map at least one destination from the shared ordered node list. Expand additional rows with Show more nodes. Omit blanks, reject unknown destinations and keep trimmed IDs as strings matching `[1-9][0-9]{0,31}`. Check each current parent and its ancestry against the expected node hierarchy (trimmed case-insensitive titles), selected space and non-homepage requirement. Highlight the failing row, expanding it if necessary. Never fall back to the space root.
6. **Check.** Run a read-only probe through the bound connection. Revalidate the draft, confirm connection and current space identity, perform a bounded space-scoped CQL search, then read mapped parents if applicable. A well-formed empty search can pass. Never invoke a model, create a test page or mutate labels. Fail closed on missing access, timeouts, throttling, invalid or incomplete results. Stop at the first failure, mark remaining rows Not run and block Review. Return to the responsible field for corrections; for transient failures respect retry delays and rerun from the beginning. Show safe messages, never upstream bodies. Success proves neither write permissions nor model access.
7. **Review / Apply.** Show only the checked snapshot: connection status, unambiguous space, both switches, provider/model pairs and mapped parents, with None for absent values. Explain the limits of Check. Only explicit Apply (terminal: `APPLY`) selects Central Brain as external memory and saves this profile’s v2 settings. No default Enter submission. Lock navigation while applying. A rejection preserves previous settings and requires a new check. An unknown result requires status reconciliation, not another save. Only confirmed success shows Saved; restart any running gateway and start a new session. Done exits.

## Draft and backend contract

Use authenticated, profile-aware `ctx.rest` requests to the plugin’s `plugin_api.py` backend. Proposed operations below are relative to the plugin namespace. Bind state to backend, caller, profile and connection generation; return only allowlisted fields with no caching. Never accept a client-supplied profile path or verified result.

| Operation | Result and constraints |
|---|---|
| `GET /setup/status` | Connection state; return a profile-scoped draft and revision when connected, otherwise an anonymous reason code. No automatic enablement. |
| `POST /setup/status` | Same contract with an explicitly supplied alias in the request body. Selects a connection for this draft only; does not save. |
| `GET /setup/spaces` | Bounded, paged space choices for this binding only. |
| `POST /setup/validate` | Normalize step inputs or return field errors. No save. |
| `POST /setup/check` | Validate complete draft and revision; return stage results and, on success only, a short-lived verification ID and summary. |
| `POST /setup/apply` | Require explicit consent, verification ID, unchanged revision and binding, and an operation ID. Commit configuration and provider selection atomically or refuse. |
| `GET /setup/result` | Reconcile the same operation ID without repeating the commit. Remain unconfirmed if unknown. |
| `POST /setup/discard` | Invalidate the draft and verification without touching saved settings. |

Keep one request in flight. Ignore late responses after navigation. Back preserves compatible inputs; any edit invalidates verification. Cancel with edits offers Keep editing or Discard draft. Clear drafts on exit or profile/backend switch. Expire verification after ten idle minutes and consume it on commit. Never silently activate legacy settings or switch destinations on connection loss; suspend affected background actions and expose the connection recovery step.

## Brain page lifecycle

### Approved connection-binding revision

Bind the alias selected by Hermes setup (or active-account routing when no alias is available), along with the expected Confluence account ID and canonical HTTPS site identity from the connector. Before each create, update or label addition, repeat the connector's current-user/site check. If it fails, the alias is unknown or the binding differs, do not write: suspend background writing and surface Connection as needing attention. Reads independently verify the numeric space ID belongs to the bound site.

**Known limitation:** Hermes does not accept an execution-time credential-generation precondition. The connector may resolve an alias or the active account again between the identity check and a write. A reconnect between these calls can therefore change the account/site despite the successful preflight. Avoid changing the connection with Auto-Write enabled.

- **New fact:** search within the chosen space before creating a page under a verified mapped parent. Do not duplicate a matching fact. An ambiguous match or unavailable parent stops the write.
- **Changed fact:** update the existing page in place, preserving its ID and links. Confluence history retains the previous version. Re-read and reconcile on a version conflict rather than overwriting a concurrent change. No quarantine pages, moves to quarantine or deletes.
- **Add-only lifecycle history.** Use lowercase global labels `cb-state-<n>-assumed`, `cb-state-<n>-confirmed`, and `cb-state-<n>-outdated`. Initialize at 1; for each transition read the complete label history just before the guarded write and append at the highest number plus one, never beyond nine digits. Retain older labels forever; plain `outdated` is withdrawal at number 0. Malformed or oversized labels in the reserved global namespace hide the page and stop publication. On a reported label conflict, verify the page revision, re-read, and retry at most once if the attempted number exists and the transition is still valid. The connector does not atomically reserve a number; a highest-number tie between different states is hidden.
- **Withdrawal and reconfirmation.** Update the managed body first. The greatest numbered state controls visibility; an outdated body or inconsistent body and numbered state also blocks recall, so a partial write cannot expose a withdrawn page. Explicit reconfirmation records the opaque publication key, observed withdrawal number and intended page revision before appending the next `confirmed` state. A retry may repair only the missing label of the same event and revision against the same withdrawal. Before binding a different event, inspect authoritative Confluence versions of that page; if an event already appears in history, a later withdrawal supersedes it even when only the body changed or its original label was never added. Treat a matching source turn on a pre-key reconfirmation or unverifiable history as unconfirmed. A different turn may reconfirm unchanged fact text. A failed lookup alone is not evidence of withdrawal.
- **Directive identity.** Derive the lifecycle event's turn ID from the originating user row's durable message UID, not from the directive or reply text. Ignore typed mid-turn `/steer` rows and validate only the latest remaining user row against the original input; if the row does not match or has no valid UID, skip the directive rather than searching older text. Redelivery of the same snapshot keeps the ID; a separately submitted identical directive gets a different ID. A matching legacy text-based reconfirmation in the page history makes the same-session event ambiguous, even when the old revision has a key; require a fresh directive in a new session rather than rebinding it.
- **Filter before ranking or injection.** Internal identity lookup still finds hidden pages for reconciliation. These rules apply to Central Brain only, not Confluence search. Storage and complete label expansions are scheduling hints, not freshness proof. Read current storage and full label history with bounded parallelism; skip a deferred label read only when current storage already excludes the page. The Central Brain wall-clock budget starts at provider prefetch entry and defaults to 7 seconds, below stock Hermes' 8-second external prefetch limit. Recall uses a bounded candidate phase and can return verified, query-matching titles in local lexical order when ranking is skipped or misses its cutoff. Profile scope rejection still produces no locators.

## Screen index

The main example enables both switches. The recall-only branch illustrates the shorter flow. Each row links to static design mockups, not live data.

| Step | State | Mockups |
|---|---|---|
| Connection | loading | [Light](01-loading-light.png) · [Dark](01-loading-dark.png) |
| Connection | disconnected | [Light](01-disconnected-light.png) · [Dark](01-disconnected-dark.png) |
| Connection | unavailable | [Light](01-unavailable-light.png) · [Dark](01-unavailable-dark.png) |
| Connection | connected | [Light](01-connected-light.png) · [Dark](01-connected-dark.png) |
| Space | loading | [Light](02-loading-light.png) · [Dark](02-loading-dark.png) |
| Space | empty | [Light](02-empty-light.png) · [Dark](02-empty-dark.png) |
| Space | failed | [Light](02-failed-light.png) · [Dark](02-failed-dark.png) |
| Space | choose | [Light](02-choose-light.png) · [Dark](02-choose-dark.png) |
| Space | space | [Light](02-space-light.png) · [Dark](02-space-dark.png) |
| Automation | off | [Light](03-off-light.png) · [Dark](03-off-dark.png) |
| Recall model | off | [Light](04-off-light.png) · [Dark](04-off-dark.png) |
| Automation | recall | [Light](03-recall-light.png) · [Dark](03-recall-dark.png) |
| Recall model | recall | [Light](04-recall-light.png) · [Dark](04-recall-dark.png) |
| Automation | writing | [Light](03-writing-light.png) · [Dark](03-writing-dark.png) |
| Recall model | writing | [Light](04-writing-light.png) · [Dark](04-writing-dark.png) |
| Automation | both | [Light](03-both-light.png) · [Dark](03-both-dark.png) |
| Recall model | both | [Light](04-both-light.png) · [Dark](04-both-dark.png) |
| Recall model | invalid | [Light](04-invalid-light.png) · [Dark](04-invalid-dark.png) |
| Nodes | nodes | [Light](05-nodes-light.png) · [Dark](05-nodes-dark.png) |
| Nodes | missing | [Light](05-missing-light.png) · [Dark](05-missing-dark.png) |
| Nodes | invalid | [Light](05-invalid-light.png) · [Dark](05-invalid-dark.png) |
| Check | ready | [Light](06-ready-light.png) · [Dark](06-ready-dark.png) |
| Check | checking | [Light](06-checking-light.png) · [Dark](06-checking-dark.png) |
| Check | failed | [Light](06-failed-light.png) · [Dark](06-failed-dark.png) |
| Check | node failed | [Light](06-node-failed-light.png) · [Dark](06-node-failed-dark.png) |
| Check | verified | [Light](06-verified-light.png) · [Dark](06-verified-dark.png) |
| Check | stale | [Light](06-stale-light.png) · [Dark](06-stale-dark.png) |
| Check | no nodes | [Light](06-no-nodes-light.png) · [Dark](06-no-nodes-dark.png) |
| Review | recall | [Light](07-recall-light.png) · [Dark](07-recall-dark.png) |
| Review | review | [Light](07-review-light.png) · [Dark](07-review-dark.png) |
| Review | applying | [Light](07-applying-light.png) · [Dark](07-applying-dark.png) |
| Review | rejected | [Light](07-rejected-light.png) · [Dark](07-rejected-dark.png) |
| Review | unknown | [Light](07-unknown-light.png) · [Dark](07-unknown-dark.png) |
| Review | saved | [Light](07-saved-light.png) · [Dark](07-saved-dark.png) |
| Review | discard | [Light](07-discard-light.png) · [Dark](07-discard-dark.png) |
