# Confluence transport for service accounts

**Decision:** Only a profile-bound Atlassian service account may publish. The Hermes Confluence aliases currently resolve to the same personal account. An alias, model name or active browser session therefore cannot establish which runtime authored a change.

Keep the operation boundary in `central_brain/transport.py` (`identity`, `read`, guarded `write`). Use one profile-aware client factory for terminal and dashboard setup, recall and background work. Keep the writer, managed content, matching, reservations, version checks, evidence labels, conflict repair and deduplication unchanged. A memory mirror uses the same guarded publisher, never a separate HTTP path. This design does not add mirror hooks to the base revision or change local memory success on remote failure.

## Profile and migration

Use a tagged `target.binding` in schema 3. Keep the existing destination, feature, model and timeout fields. Reject ambiguous, mixed or unknown bindings before dispatch.

| Binding | Required local settings | Allowed operations |
| --- | --- | --- |
| `service_account` | `identity` (exactly `codex`, `claude` or `localai`), `account_id`, `site`, `cloud_id` | Setup and recall reads; publication reads and mutations only with explicit Auto-Write |
| `connector` | Existing `alias` (possibly unnamed), `account_id`, `site` | Explicit legacy read-only setup and recall; reject Auto-Write |

Use `transport` as the tag. New setup starts with service account and no identity selected. Store the credential path **only** in the active profile's local configuration, in a private `service_accounts` map keyed by identity. Each provisioned entry contains `credentials_file` and the administrator-confirmed expected `account_id`. Keep the map separate from the checked target, wizard payloads, exports, journal and model context. Require distinct accounts and files for distinct identities; do not derive a path from a name or search other profiles. Reject an unprovisioned choice. Never learn the expected account from the first successful login.

- Parse valid schema 2 settings under their original rules. Retain their bound connector for already-enabled recall only. Inhibit all writes **before** queueing or dispatch, even if the old flag is true; show `service_account_required`. Do not rewrite settings on load. Older or invalid settings require setup.
- On migration, offer the existing site, space, nodes and model choices as draft inputs. Never copy the personal account pin into the service binding. Require identity selection, fresh CHECK and explicit APPLY with a new opt-in. Saving connector-only recall instead clears write-only settings. Stop old gateway processes before cutover and restart on the new configuration; a new policy cannot constrain an old binary.
- One transport per checked setup. No runtime fallback in either direction, including on expiry, denied access or partial reads. Enforce read-only at the connector's mutation boundary too. Invalidate cached sessions, drafts, results and queued work on profile, binding or provisioning changes. Do not transfer outstanding writes to another identity. Preserve existing fact and event keys.

## Local credentials and session

Follow `CFcon-CH/kherep` at `4809922e107e0ba534d1047ffde01ae749f71120`, under `modules/atl-jira-brokers`: `atlassian-credentials.mts` for two colon-delimited values, `confluence-session.mts` for the session and tenant lookup, and `atl-jira.mts` for the grant. Do not import its environment selection, optional identity check, diagnostic control requests or provider error text.

1. Provision one owner-restricted local regular file per runtime identity, outside all repositories. Require an absolute local path; reject links, network paths and repository targets. Read bounded UTF-8 text, allowing a BOM and blank lines. Match Kherep's parser exactly: require two nonblank lines, split each at the first colon, strip a leading BOM from the key and trim key and value. Both must be nonempty. Exactly one key must contain `secret` (case-insensitive); its value is the client secret. The other value is the client ID, regardless of the other key's spelling or order. Preserve further colons in values. Reject extra lines, missing delimiters or ambiguous roles. An operator may point the local profile at an existing Kherep-format file without copying or renaming it. Never consult Kherep environment variables, even as defaults. An identity without a configured file stays unavailable. Never ask for the secret in setup.
2. Exchange via `POST https://auth.atlassian.com/oauth/token` with `grant_type=client_credentials`, `client_id`, `client_secret` and, as in Kherep, `audience=api.atlassian.com` in the request body. Use the documented form encoding. Require a successful response and a nonempty bearer access token.[1] Outside the provisioned file the secret exists only in process memory during exchange; release references immediately. No copies, disk cache, browser storage or refresh token.
3. Cache only in memory per profile, identity, target and configuration generation. Serialize refresh within that session. Require positive finite `expires_in`; reject missing or unusable expiry with `token_unavailable`. Use monotonic request start plus the lifetime minus a safety margin. Re-read the file and repeat the grant on refresh. Invalidate on rotation, reconfiguration, shutdown or 401. Permit one fresh exchange for a rejected read within its deadline; restart the entire guard if its token changes. Never automatically replay a mutation.
4. Validate the canonical HTTPS Atlassian site using the existing strict origin rule. Resolve `GET /_edge/tenant_info` there **without authorization**. Validate `cloudId` as a single safe path segment. Send bearer credentials exclusively to `https://api.atlassian.com/ex/confluence/<cloudId>/...`.[1] Require TLS verification, no redirects, fixed operation paths, encoded parameters, bounded responses and existing deadlines. `ProxyHandler({})` deliberately ignores environment proxies, including `HTTPS_PROXY`. Never follow arbitrary response URLs. Validate pagination against the operation and tenant, extract only the expected continuation parameters and rebuild the request. Reject contradictory site or cloud evidence. Normalize a verified gateway base to the canonical site for existing readers; never manufacture proof by echoing a configured site.

On Windows the file must be owned by the process user or BUILTIN\Administrators. The DACL must be present and may grant access only to the process user, BUILTIN\Administrators, or SYSTEM, even for inherited entries. Other path, file, and handle checks still apply.

## CHECK and APPLY

Both wizards select the profile's provisioned identity and intended site, then discover spaces under that identity. Keep paths, credentials and account/cloud pins server-side. CHECK repeats tenant resolution and `GET /wiki/rest/api/user/current`, requires a known user with the provisioned `accountId`, checks any existing pins for that target, and reads the selected space by ID and key. Run the bounded CQL probe and verify each mapped current page, title and ancestry in the selected space. With no nodes, report that node checks were skipped. CHECK does not publish or prove write permission.

If the grant omits `scope`, use the existing CHECK reads to probe the read scopes. Read the space homepage if no parent is mapped. For Auto-Write, also probe `read:label:confluence` with `GET /wiki/api/v2/labels?limit=1`; discard the result.[4] A 403 on an unadvertised read reports `service_account_scope_missing:<scope>` for the requested operation. Successful Auto-Write CHECK reports `service_account_write_scopes_unverified`; the first real mutation proves authorization for that operation, not for other operations. On an unadvertised grant, a mutation's 403, or an explicit insufficient-scope response, trips the existing hold with `service_account_scope_missing:write`. No mutation is acknowledged without readback. A present but empty or malformed `scope` is not an omitted field.

Bind the verified snapshot to the profile, draft revision, provisioning generation, identity, account, canonical site, resolved cloud, destination and feature settings. Any edit or changed binding invalidates it. Preserve the existing expiry and single-use rules. Only explicit APPLY can commit an unchanged verified snapshot and start a new generation. Never silently repin on drift; require an intentional target change or corrected provisioning and a fresh check.

The local verified-settings hash guards against accidental edits, not an actor who can rewrite the profile. The trust boundary includes the local OS account and profile storage.

## Operations and least privilege

These are the granular scopes listed by Atlassian for the exact routes, not an inference from scope names. Paths below follow the cloud prefix. Select scopes when provisioning the credential; also restrict the account's actual space and page permissions.[1][2][7]

| Operation | Route | Required granular scopes |
| --- | --- | --- |
| Current account | `GET /wiki/rest/api/user/current` | `read:content-details:confluence` [5] |
| Discover and check space | `GET /wiki/api/v2/spaces` and `GET /wiki/api/v2/spaces/{id}` | `read:space:confluence` [3] |
| CQL search | `GET /wiki/rest/api/search` | `read:content-details:confluence` [6] |
| Current or historical page, storage body and version | `GET /wiki/api/v2/pages/{id}` | `read:page:confluence` [2] |
| Page labels, all pages of results | `GET /wiki/api/v2/pages/{id}/labels` | `read:page:confluence` [4] |
| Create and update | `POST /wiki/api/v2/pages` and `PUT /wiki/api/v2/pages/{id}` | `write:page:confluence` [2] |
| Add content labels | `POST /wiki/rest/api/content/{id}/label` | `read:label:confluence` **and** `write:label:confluence` [7] |

**Recall including CHECK:** `read:content-details:confluence`, `read:space:confluence`, `read:page:confluence`. **Publishing even without recall:** all three reads plus `write:page:confluence`, `read:label:confluence`, `write:label:confluence`. The page-label GET is not the global label listing; the additive POST itself needs both label scopes.[4][7]

The classic alternatives for current user and CQL are `read:confluence-user` and `search:confluence`, respectively, not additional granular requirements.[5][6] No delete, admin, Jira or offline grants. This is a documentation check, not a live tenant authorization test.

Translate operation arguments to native REST shapes, including storage representation, current status and exact version selectors. Preserve `Destination` checks for CQL content/space expansion, pagination consistency, page identity and historical revision. Indexed results are not proof of current body or labels. Incomplete or unverifiable reads mean unavailable, never verified empty.

## Every mutation has its own guard

1. Check the active generation, opt-in and journal suspension. Resolve the pinned site to its cloud again, uncached. Require exact site and `cloudId` agreement. With the token intended for this mutation, fetch current user afresh from that cloud and compare `accountId` with both the checked binding and the selected profile entry. Never substitute a client ID, display name or cached CHECK result.
2. Recheck current generation, opt-in and suspension immediately before dispatch. Use the **same** token and cloud for this single create, update or label addition. Repeat for every subsequent mutation, including label repair. A disabled or superseded generation cannot publish or suspend its replacement.
3. Verify authorship on a fresh independent page GET, not the mutation response. For creation require the new page's `authorId` to match the pinned account. For update require the exact submitted revision and its `version.authorId` to match; the page creator may be another runtime.[2] Keep existing destination, parent, title, body and version checks. When resuming a body mutation, prove the managed finding, destination and placement, event marker, exact revision and pinned author within the same hold boundary, before labels or success. A duplicate with no body write is not a claim of new authorship. Require a positive integer revision before a label-only dispatch; afterwards, prove the same valid managed revision and the resulting global labels. Page authorship does not attest who added a label. Re-read and repair a dispatched label conflict only after a fresh CHECK and APPLY, without repeating a proven body write.
4. One transport boundary covers each mutation from dispatch through successful readback. Any exception or unproven result in that interval, including a conflict response, stops publication immediately. Failed identity/tenant guards and lost write-side authorization also stop publication; ordinary conflicts detected before dispatch do not latch a hold. Set the in-process hold and persist `Journal.suspend(generation)` for the originating generation; show Connection needs attention. No further labels, success receipt or blind retry. A remote change may already exist: retain reconciliation state, do not undo it. Only fresh CHECK plus explicit APPLY resumes writing, not a restart, token renewal or successful recall. Independently verified recall may continue.

## Diagnostics and acceptance

Expose only fixed anonymous reason codes such as `credentials_invalid`, `token_unavailable`, `connection_needs_attention`, `connection_binding_mismatch`, `publication_author_unverified`, `publication_label_conflict`, `publication_reconciliation_required` and `read_unavailable`. Map failures at the boundary, suppress exception chains and HTTP tracing. Never log or include in diagnostics any path, credential, token, header, identifier, site, URL, query, content, raw exception or remote response. Keep operational page links in authorized results separate from diagnostics.

Verify offline with a disposable profile and fake grant, tenant and REST endpoints. Cover each identity, strict parsing, expiry and concurrent refresh, cross-profile isolation, legacy write refusal, stale APPLY, changed account or cloud between body and label, token replacement during guard, persistent pause and explicit recovery. Test a peer-created page updated by the selected account, wrong or missing revision author, uncertain outcomes, duplicate and label-only repair, and recall isolation. Assert zero connector writes and no sensitive values in captured diagnostics, including failure paths.

## Open questions

- Does the target Atlassian organization offer the full granular scope set above for each service-account credential?
- Do the target service accounts return a known current user and the expected page and revision `authorId` fields through the OAuth gateway?

These are deployment checks, not reasons to relax the guard or switch accounts. No live credentials or tenant calls are needed for the offline implementation.

## Sources

[1] https://support.atlassian.com/user-management/docs/create-oauth-2-0-credential-for-service-accounts
[2] https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-page
[3] https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-space
[4] https://developer.atlassian.com/cloud/confluence/rest/v2/api-group-label
[5] https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-users
[6] https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-search
[7] https://developer.atlassian.com/cloud/confluence/rest/v1/api-group-content-labels
