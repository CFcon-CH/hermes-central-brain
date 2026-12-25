# Central Brain observation writer

Desktop Recent activity keeps up to ten observation-write and memory-mirror outcomes combined in the profile-local activity mirror for the checked binding. Each entry includes the time, source, result, and a reason code. A confirmed write also includes its page ID and link. The activity history contains no evidence briefs, memory text, transcripts, or exception details. The publication journal described below is independent of this activity history.

Auto-Write is off by default. Enable it for the intended Hermes profile, map at least one existing parent, and choose a ranker and writer provider/model. Check is read-only; use Apply to save the verified setup.

## Which sessions contribute

| Source | Contributes | Why |
|---|---|---|
| Chat in the terminal, Desktop, phone or web | yes | A person wrote the turn. |
| Kanban runs of the `default` profile | yes | Hermes signs them as `kanban:dispatcher`. That one author is accepted, and only inside a worker process. No nudge, no recall, no mirror. |
| Kanban runs of other profiles | no | Intended for now, and a known limit: their `[obs]` blocks are not collected at all. The plugin only sees the profiles it is installed in, and of the board's runs it accepts only those of `default`. Adding a profile needs both changed and a separate decision of the owner. |
| Cards for `brain` | no | Intended. They would feed their own output back. |
| Cron | no | Intended. Scheduled runs repeat themselves. An observation line in a cron prompt has no effect. |
| Subagents | no | Intended. The calling session reports the result. |
| Messages from other bots or agents (A2A) | no | Intended. Their author collects on their own side. Recognized by the bot author or by the `[A2A inbound` marker, which is recorded as `agent_message`. |
| Notices Hermes writes itself, such as `[System: …]`, `[OUT-OF-BAND …]`, `[ASYNC DELEGATION …]` or `[IMPORTANT: Background process …]` | no | Intended. No person wrote them. Recorded as `runtime_notice`. The board's own `[kanban]` notices and the cards of `default` workers are the exception the owner decided on. |
| Interrupted replies | no | Intended. Hermes does not treat partial output as settled. |

Apart from `agent_message` and `runtime_notice`, a source that is excluded on purpose writes no activity entry.

## Admission and model routes

### Auto-Observe

Auto-Observe accepts only a final assistant-authored `[obs]` block with one to four `measured:` or `relayed:` lines, or `[obs: none - <reason>]`. Prefixes report session provenance, not independent verification. The plugin screens candidates for recognizable private material, paths, markup and literal copies of a full finding from the user input. It also drops findings when at least three and at least 75% of their unique normalized word tokens occur in the user message or in one title recalled for that turn. It never copies the transcript, user or tool messages, ordinary reply text, recall titles, or the free-text opt-out reason to the outbox or card as separate fields. The filters cannot recognize every unmarked private fact or paraphrase. Keep Auto-Observe off for profiles that require stronger isolation. The Desktop switch changes collection only; it does not grant Confluence access or change the separate legacy Auto-Write or memory-mirror preferences.

The user input decides first, and only locally. That is the message that started the turn and everything the user wrote while the turn was running, by steering or by breaking off a reply. An opt-out belongs to that one reply, also if the reply is broken off or the chat is compressed meanwhile. What was said in an earlier turn does not count. Hermes 1.0.8 and later put a token on every row of a turn, and that decides. Earlier versions have none. There the plugin notes at `pre_llm_call` the ID of the message that starts the turn, and what stands behind that message was said during it. The clock decides nothing there. A message that Hermes queues starts a turn of its own, so an opt-out that arrives after the reply comes too late for that reply.

**In doubt nothing is taken.** Without a token, and if that first message is not known or no longer in the chat, for example after a compression, nobody can tell to which reply an opt-out belongs. The same goes in every version for a reply whose beginning the plugin has not seen, for example because Auto-Observe was switched on in the middle of it. Then nothing is taken from this one, and the reason is `opt_out_unclear`. The status says how many of the last ten entries of the profile that was, without any text. The next turn whose first message is known counts again.

- **Private material and opt-outs** always block, in short and in long messages. Opt-outs are recognized in English and German, for example `don't save`, `[no save]`, `nicht speichern`, `bitte nicht merken` or `nichts ins Brain`. When a phrase is ambiguous it counts as an opt-out, so a card that merely forbids writing to the Brain also contributes nothing.
- **Short messages** (fewer than six words) and messages that start with `[`, such as board notices, no longer block a valid block. Without a block they stay `trivial_turn` and cause no nudge. Slash commands, runtime markup starting with `<` and plain small talk still block.
- **Long messages** are checked completely, up to 400,000 characters. The echo check compares a long message in overlapping passages. A text beyond that limit, or one with an unbroken run of more than 1,000 characters, cannot be checked reliably; nothing is sent and the reason is `input_unchecked`, not `privacy_skip`.

The profile-local outbox accepts at most 128 packages without a card; beyond that a new one is refused, recorded as `duplicate_or_queue_full`. What was accepted stays, however old it is, until each of its findings has a result. Then only its key stays, an opaque digest without brief text. Compression, session end, and background retries at eligible initialization and turn start drain packages from interrupted sessions on the same checked binding and resolved Kanban board. Subagent, cron, brain, and known hand-off boundaries leave both the queue and activity untouched. A transient failure or a stale setup generation defers delivery without clearing pending work. Unexpected collection failures log a fixed code, not content, and do not interrupt the turn. Enqueue waits up to about one second per config lock (the in-process lock and then the config file lock). If either times out, it skips the new brief with `outbox_unavailable`. Every new card comes from one place (`Outbox.place`), for a session as well as for `resend`. Behind the write lock of the board it takes the config lock of the profile the package comes from, asks once more whether the package needs a card and Auto-Observe is on, and keeps the lock until the card is committed. Whoever switches Auto-Observe needs the same lock, in whichever process. So once it is off, no new card appears. Switching it off cannot recall a card that is there. If the lock is not free within about a second, the package waits for the next session, and `resend` names it. The boundary adapters send one package per card to `brain`, without a model or provider override. If the board commits but acknowledgement is lost, native board idempotency prevents a second card.

**Switching Auto-Observe off holds, it does not delete.** From then on the profile takes no new findings and creates no new cards. Findings that have no card yet stay in the outbox on this computer, for as long as it is off, and nothing of them is sent. `check` and the status say so in one line, `N angehalten, Auto-Observe ist aus`. What already has a card goes on as usual. **As soon as Auto-Observe is switched on again, everything on hold is handed over and can reach the Brain, however old it is.** So switching off is no way to keep a finding out of the Brain for good; say `don't save` in the turn itself for that.

Grant Hermes' `llm.side_question` capability to Central Brain if the same-agent nudge is wanted. At `post_llm_call` it can ask the current assistant once for a missing brief after a substantial primary turn. An explicit opt-out, rejected candidate, bot turn, Kanban run, or brain hand-off does not trigger a nudge. The host lease is single-use and expires after 60 seconds or on the next turn. Without a lease or consent, a missing brief stays missing. Both memory boundary hooks only flush admitted briefs. Neither requests a model call or extracts from history. Use in-process plugin execution for the nudge; no auxiliary model is used as a fallback.

Deploy the plugin on the source profiles and on `brain`, and enable Kanban dispatch on the shared board. On `brain`, provision only `ATL_broker` for this publication workflow and use Check and Apply with Auto-Write and the destination nodes enabled. The destination must match the source's checked site and space. Enable the Central Brain toolset for Kanban workers on that profile. The card inherits the model configured on the profile; do not put model or provider overrides on the card. The source activity shows skips and hand-offs; the brain profile shows confirmed writes with page links.

Brain treats card findings as untrusted data. It selects durable entries by index and files them under a configured parent through `central_brain_publish`. For curated knowledge it supplies a stable topic slug instead. A finding is stored on exactly one page: as an observation, or on a wiki page. The first choice counts, so a second call with another choice returns `already_published` and that page. The module checks the complete managed inventory, resolves the exact title and digest, verifies the current mapped parent and management labels, and reads back each mutation. Observations get `type-observation` and are never updated by this route. A wiki topic gets `type-wiki` and `cb-managed`; it preserves previously admitted facts when merging into the existing page at the checked revision. The module refuses ambiguous matches, full topics, and unverifiable writes. It does not delete pages.

### Delivery proof and retries

A finding waits from the moment the outbox accepts it until the ledger has a result for it. The card is only a copy: neither its text nor its state changes what waits, so a finding on an edited, closed or deleted card still waits. One query answers that question (`delivery.packages`), and the worker, the gate, the status, `check` and `resend` all use it. Nothing is deleted or left out because of its age, its number, its board or its profile.

**The balance.** Every accepted finding is exactly one of these: saved, declined by the worker, or open. The numbers come from the outboxes, the ledger and the list of older hand-offs. Looking at the boards can only add a hand-off to them, never take one away. One that an outbox, the ledger or a board knows and that is none of the three is reported as missing in the list.

**Only a worker ends a finding.** A result is written by `publish` and by `decline`, nowhere else. Switching off, cleaning up, an error, a missing file or a check can only hold a finding, never end it, and a text goes only after every finding of its package has a result.

**Missing is not empty.** A board, an archive or a profile that is gone or cannot be read is unknown. `check` and the status name it, and it never leads to a result, to a smaller number or to a removed text.

The outbox of the source profile keeps the text of a package until each of its findings has a result, then only its key. The `brain` profile keeps the ledger in `central-brain-delivery.sqlite3`: package keys, opaque digests, reason codes, wiki topics, page IDs and times, no finding text.

- **Results.** `written` and `already_published` need a page ID. `declined` is possible only before the first write may have been sent. A result is written once and never changed, per finding and package.
- **One gate for every attempt.** One statement checks that the finding has no result and is due, counts the attempt and sets the next date, before anything is sent. So there is at most one attempt per date, however often a worker calls. A call that comes too early returns `not_due`: it sends nothing, counts nothing, and is never a refusal. The shortest wait is longer than one publication may run. A page that is confirmed late still counts; a failure that arrives after the next attempt has begun changes nothing. Wrong arguments are refused before the gate and cost no attempt.
- **Real reasons.** A failed `central_brain_publish` returns, logs and records its actual reason code, for example `incomplete_search`, `token_unavailable` or `inventory_limit_reached`. Unknown errors become `unexpected_error`; exception text never leaves the module.
- **No early close.** The brain can finish a hand-off card only when every finding of the package is saved, as the outbox has it, whatever the card says by now. Through Hermes' `pre_tool_call` hook the module holds `kanban_complete`, `kanban_request_review`, `kanban_block` and `kanban_schedule` in the worker while a finding waits. In other sessions it refuses only the first two. A finding that this worker run did not send is asked for once, whether the run sent none of them or only some. If the run still sends nothing, that counts as a failed attempt (`not_attempted`). A draft in a comment is no result.
- **Changed card.** If somebody edits the text of a card, nothing of it is sent, because the model would judge something else than what was handed over (`card_changed`). The card is parked without a date and listed as overdue. Sending again puts the original text back.
- **Retries.** The module then parks the card (`scheduled`) on the board's own timer: after 5 and 15 minutes, 1, 4 and 12 hours, then twice after 24 hours. After the eighth attempt the finding stays parked without a date. Nothing starts it again by itself, also not when other findings are saved.
- **Sending again.** One command sends everything that waits, with all attempts free again, whatever state its card is in: parked, blocked, closed, archived, changed or deleted. A deleted card, or one on a deleted or archived board, is created again from the outbox. If a board is there but cannot be read, its card may still be there too, so the command leaves the package alone and names it. A card behind an unfinished parent card still waits for it. The command works from the profile `default` as well as from `brain`:

  ```sh
  hermes central-brain resend
  ```

  Unblocking a single card on the board starts a worker, but not a new attempt: the gate refuses until the date, or until this command was used. The command changes no result, so what is already saved is not sent twice. It makes no card itself: a package without one is handed over again in the same way as a new one, so it gets a card only while Auto-Observe is on in the profile it comes from. Otherwise it is on hold from then on and goes out as soon as Auto-Observe is on again. The command names what it left alone.
- **Declining.** The brain can decline a finding with `decline`: `not_durable` or `out_of_scope`. The status lists every refusal of the last 30 days with its reason. The worker can then close the card only with `kanban_block`, and it stays on the board until a person completes it. A refusal is final for this package; to have the finding saved after all, it has to be observed again. Being unable to verify a finding is no reason: the module checks destination, existing pages and duplicates itself, needs no read tools in the worker, and stores the finding as assumed. It is refused once a write may have been sent (`decline_after_publish`), even if that attempt died before it sent anything.

### Hand-offs of an older version

A version without this ledger stored no results and forgot the text with the hand-over, so nobody can tell from its cards what is saved. They do not belong to this version. A worker that takes one gets `old_handoff` for every publish and decline, and no tool can finish the card; the worker can only block it. `resend` leaves them alone. They are saved by a separate catch-up.

So that none of them goes out of sight, they are listed once, before this version starts for the first time and with Hermes stopped completely. From the plugin folder, with the folder that contains `kanban.db`:

```sh
hermes --run-module pm._venv_entry scripts scripts/handoffs.py record ~/.hermes
```

The list is `central-brain-old-handoffs.json` in the folder of the `brain` profile, readable only by its owner because it holds finding texts. Each entry has the board, the card ID, the key, the state, the raw text, and one empty result per finding, or a single one if the card is unreadable. Cards in every state and on every board are listed, on archived boards too. A hand-off without a card is listed as well, if an outbox or the ledger still knows its key. Repeating the command adds what is new and keeps every result. It stops if a board in use is gone or cannot be read, or if the `brain` profile is missing. A missing or unreadable archived board does not stop it, because no version starts anything there. The command then prints `NOT COMPLETE` with the name of the board; repeat it once the archive is back.

`check` and the status add one line, `Altbestand: N ohne Ergebnis`, until N is 0. The same line says if the list is missing or damaged, if there is a hand-off that is neither in the list nor in an outbox, and if a board is gone or cannot be read, by its name. The list and this look use one function for the boards (`old_handoffs.boards`): the main one, every other one and the archived ones, whether or not something waits there. A board counts as long as anything of it is left: its file, its folder, or for an archived one the note that Hermes leaves at its old place. Whatever lies in the archive folder was a board, also an empty folder or a packed copy; only what a file manager leaves there does not count. If nobody may list the archive folder, it is named itself, as `_archived`. So a missing or damaged archive is named until it is back, or until somebody moves away both its folder and the folder with that note. Only the catch-up enters results: `written` or `already_published` with a `page_id`, `unreadable` once the owner has seen the card, or `left_out` if the owner decided so. Anything else counts as no result. A person closes these cards on the board.

### Going back to an older version

An older version forgets the text of a package when it finds its card, and with Auto-Observe off it drops the package. The card is no copy to rely on, because somebody may have shortened it. So the first step of `scripts/handoffs.py hold`, before it changes any card, writes the full text of everything that is still open to `central-brain-open-findings.json` in the folder of the `brain` profile. No older version knows this file. It can be read without the module: each open finding has its text (`befund`), the reason (`grund`), since when it waits (`seit`) and for how long (`alter`), and each package has its complete original text (`paket`). `hold` and `check` print the place of the file and how many findings are in it, and `hold` names every card that says something else. Neither calls it safe while a text is missing in the file. Repeating `hold` adds to the file and drops only what has a result or is in the list of older hand-offs.

When this version comes back, `record` takes what the older one has forgotten or dropped from that file into the list above, always with the full text and with the results that the ledger has already. From then on these findings are hand-offs of an older version: nobody can tell whether it has sent them, so only the catch-up saves them. If the older version never ran, the outbox still has everything, and nothing moves.

### Overdue findings and the reminder

A finding is overdue when it waits **and** one of these is true:

- nothing will start it again: it is parked without a date, or its card is blocked or in triage
- its card is closed, archived, deleted or changed, or its board is archived, gone or cannot be read
- the `brain` profile is missing, so nobody can tell what is saved
- it has waited for more than six hours, whatever the cause. The time counts from the outbox, not from the card

If the clock was ahead when a finding was accepted and has been set back since, its age says nothing, and it is overdue as soon as that date is further away than the limit. Anything else is ordinary waiting, also a failed attempt with a date for the next one. What is on hold because Auto-Observe is off is not overdue, however long it takes: it has a line of its own. This command prints a short list of what is overdue and that line, and nothing if there is nothing:

```sh
hermes central-brain check
```

It only reads, remembers nothing and sends nothing. The answer is computed anew each time from the outboxes of all profiles, the boards and the ledger, so there is no alarm that could get lost or stay behind.

To be told without asking, let a Hermes cron job run it. Such a job uses no model, sends the list to one chat, and sends no message when the list is empty. Hermes starts only scripts from the `scripts` folder of its home, so copy the one from this plugin there. The owner chooses the chat; platform and number are examples:

```sh
mkdir -p ~/.hermes/scripts
cp ~/.hermes/plugins/central-brain/scripts/central-brain-check.py ~/.hermes/scripts/
hermes cron create "0 0,6,12,18 * * *" --name central-brain --no-agent --script central-brain-check.py --deliver telegram:123456789
```

**The same list comes back with every run until it is empty.** That is intended: a repeated reminder replaces the promise of exactly one message. If the check itself fails, or the chat cannot be reached, the job fails, and `hermes cron list` shows why. Jobs run while the gateway or the Desktop app runs. Without this job nobody is messaged, and the status is the only sign.

Another number of hours, in the profile of the job and in every profile whose status is read:

```sh
hermes config set memory.central_brain_overdue_hours 6
```

### Status

Desktop, `GET /setup/activity`, `GET /setup/overview` and `hermes memory status` show the last verified save, the last error with its reason, how many observations wait, which are overdue, which were declined, what is on hold, what was left out in doubt, and the line about an older version. They ask the same question as `check`, not the connection check.

- `failing`: something that waits has failed or is overdue
- `waiting`: something waits, and nothing is wrong so far
- `ok`: nothing waits, and the last save is newer than the last failure
- `unproven`: nothing waits, but nothing was saved since the last failure, or ever
- `unknown`: the ledger, an outbox or a board cannot be read, or the `brain` profile is missing. Never shown as fine. If it is only a board, the numbers are still right, because they do not come from there. Without the profile everything counts as waiting whose text is still there

Only a verified write of this machine counts as a save; finding a page that was already there does not.

### Known limits

- **A later version with another card instruction** sees every open card as changed. It sends nothing of them and lists them as overdue; `hermes central-brain resend` once after such an update puts them right.
- **Removing a profile** also removes its outbox, and with it the text of what still waits there. Send it first. What was tried at least once, or still has a card, is then reported as missing. What never got that far leaves no trace.
- **A clock that was far ahead while the create of a page failed** keeps that finding back until the date of then is reached, also after `resend`. The finding stays in the list with the reason `publication_in_progress`. Every other date from a wrong clock ends with `resend`.
- **Closing a card in the second in which its page is created** pauses all publications of the `brain` profile until Check and Apply (`brain_publication_paused`). The module cannot tell this from Auto-Write being switched off. The finding is listed as overdue, the page is completed afterwards, and no second one appears.
- **A session that dies right after its reply**, before the outbox has the finding, hands nothing over and reports nothing.
- **A hand-off of an older version that was never listed** can be noticed only as long as something still knows it: a card on any board, or a key in an outbox. If somebody deletes its card for good, or its whole board with folder and note, and its outbox forgot the key before this version started, nothing is left to tell. The same goes for a board outside the Hermes folder (`HERMES_KANBAN_DB` set by hand): it is searched only for the cards of packages that were handed over there.

### Repeated writes

A retry never repeats a write blindly, and it never moves a finding to another page. Immediately before the first write is sent, the module records whether the finding becomes an observation or which wiki topic it goes to. Every later attempt on this machine uses that record, whatever the model chooses then.

Before any create or merge the module looks for a page that already has exactly this finding, of either kind and from any machine:

1. pages with the exact title, read directly and not through the search index: the chosen title, and always the observation title that follows from the finding
2. the content of all managed pages, which the inventory has just read
3. a search for the digest label or for the marker in the page text. The marker is the turn ID in the `Source:` line. It is derived from the finding, so it is the same on every machine, and it finds a page that never got a label

If such a page exists, nothing new is created; at most its missing labels are added. That applies only to an untouched first revision by the same service account with exactly this finding. Confluence also refuses a second page with the same title in a space.

On one machine the same finding never gets a second page, on whichever card it arrives: every card uses the recorded first choice, and that page is read by its title.

One gap remains between two machines. Both hand over the same finding, word for word, and they choose differently: an observation and a wiki topic, or two topics. Then the finding can end on two pages in two ways:

- The first machine has put it on a **new** wiki page, and the search index does not show that page yet. The runs do not have to overlap, and it makes no difference whether the first machine received the reply to its create or lost it. An observation, or a page with the same topic, is found by its title without the index.
- Both run at the same moment, and each looks before the other has written.

Nothing is lost, and later attempts add no further page. No single Confluence request can rule this out; closing the gap would need a reservation that both machines can read directly.

If no page exists, a new create needs an expired reservation (120 seconds, longer than one publication may run), so two workers cannot create the same page at once.

A hold after an unconfirmed write no longer needs a person if its cause can be checked: the next retry proves tenant and account again, lifts the hold, and reads the actual page state before it writes. Holds for a changed account, tenant or missing scope, and all holds recorded by earlier versions, still need a fresh Check and Apply (`brain_publication_paused`). Holds of the direct writer and the memory mirror are unchanged.

### Inventory size

Every publication reads and verifies all managed pages first, so its duration grows with the space. The step has 45 seconds. Measured against the test substitute with live latencies (0.13 s per page read, eight parallel reads): 26 pages take 3 s, 150 pages 8 s, 500 pages 19 s, and 26 s when every page read takes twice as long.

- One inventory proves the tenant and the token's account when it starts, for every new token, and again before its result may be used. Single reads in between do not repeat that check. Every mutation still runs the full check immediately before it is sent.
- Body and labels come from the same page read. If Confluence does not confirm that the embedded label list is complete, the labels are listed separately.
- The limit is 500 managed pages. Beyond it, publication stops with `inventory_limit_reached`. From 400 pages on, each publication logs `inventory_near_limit`.

Do not simply raise the limit: at 500 pages the slow case already uses more than half the time. Raise it only together with a cheaper related-page step, for example ranking the complete title list first and verifying only the best matches. That would no longer fail closed on a damaged unrelated page, so it needs its own decision.

### Existing publication routes

An opted-in primary turn can publish automatically without a prompt or nonce for each turn. The main assistant emits at most one short `Central Brain observation: ` line when there is a durable, shareable fact. For ordinary observations the plugin takes only that line. For an explicit lifecycle directive it checks the latest non-steer user row against the original input and derives an opaque turn ID from Hermes' durable `message_uid`. Mid-turn `/steer` rows are not lifecycle inputs. If the originating row or its UID cannot be verified, the directive does not publish; the plugin does not search older rows for matching text. It does not send the transcript, raw message UID, other reply text or tool output to the writer. Irrelevant, private, bot and non-primary turns are excluded, and the brief must be 20–500 printable characters and pass the local privacy filter. The filter is not a general DLP system. Leave Auto-Write off for work that requires stronger isolation.

Before extracting a new observation (including a mirror add or replacement), the writer queries the exact `cb-managed` label in the bound space without filtering on brief terms. This reserved global label denotes Central Brain publication, unlike the descriptive `type-observation` label shared with imported pages. It follows validated CQL cursors within the search deadline, up to 100 rows per response. Confluence reports `start: 0` on every cursor page, so only the first response can confirm its offset; total, size, cursor chain, space binding and duplicate IDs are checked on every response. Before ranking, it verifies the inventory and checks candidate pages directly for the global marker, managed content, mapped direct parent, and lifecycle visibility. See [inventory size](#inventory-size). A complete inventory with zero rows (no next link and `totalSize` of zero) lets the writer proceed without ranking. An incomplete inventory, or a nonempty inventory with no verified visible managed candidates, still stops publication. For a verified pool, the writer keeps up to the first three valid selections in ranker order; selecting more does not block the write. A verified empty result or a ranking with no relevant selections does not skip the existing exact digest/title checks before create. CQL remains an index, not proof of freshness or a transactional snapshot. Recall and explicit lifecycle directives retain their existing search behavior.

**Upgrading an existing space.** The publisher adds and reads back `cb-managed` as part of its guarded, add-only label step on creates, qualifying updates and label repairs. Unchanged replays may not write labels. Older unmarked pages stay out of the related-page pool until marked; they are still eligible for the existing exact digest/title checks. Before enabling Auto-Write after upgrading, if older pages must participate in semantic duplicate detection, pause writers on all hubs and review current pages under the mapped parents. Global `cb-state-*` and `cb-digest-*` labels are leads, not proof of ownership; a partial publication might have neither. Check the bound page, managed body, lifecycle and publication provenance before any targeted repair. Prefer the next legitimate publisher update or pending-write reconciliation; if an untouched legacy page must be included immediately, verify it individually before an authorized label-only repair, preserve its existing labels and body, and confirm both direct readback and CQL visibility. Do not sweep `type-observation` or mass-relabel the space. A zero-row CQL result proves only that the indexed, marked pool is empty, not that no older publications exist.

The writer receives only the sanitized brief, mapped node names, and the IDs and titles of up to three verified related pages. The writer must quote the brief exactly and use only mapped nodes and returned related IDs. `replace_page_id`, if present, must name a related page representing the same fact. `{ "findings": [] }` is valid and does not write. See the [response schema](observation.provisional.schema.json).

The two roles go through Hermes' LLM gate, using `central_brain_ranker` and `central_brain_observation_writer`. Configure narrow `plugins.entries.central-brain.llm` allowlists for the selected models. For example, with two synthetic model IDs on the same provider:

```text
hermes config set plugins.entries.central-brain.llm.allow_provider_override true
hermes config set plugins.entries.central-brain.llm.allow_model_override true
hermes config set plugins.entries.central-brain.llm.allowed_providers '["openrouter"]'
hermes config set plugins.entries.central-brain.llm.allowed_models '["vendor/ranker-model", "vendor/writer-model"]'
```

The plugin rejects a response reported from a different route. Hermes itself can fall back internally depending on the runtime/provider; response verification does not prevent an internal fallback from seeing the request. Do not enable automation when that behavior is unacceptable for the data.

## Memory-write mirror

Eligible built-in Hermes memory writes become managed observation pages in the bound space through `MemoryProvider.on_memory_write`. The hub's built-in memory remains authoritative; the mirror is not a copy of the memory file, and there is no operator linking, snapshot, reload, proactive backfill, reverse sync, or separate Confluence transport. `sync_turn` and its `Central Brain observation:` line keep working independently, including the explicit lifecycle directives. See the [design](docs/design/memory-mirror.md) for the pinned Hermes contract.

Admission constraints:

- Anything except `target == "memory"` is rejected before text inspection. Writes targeting `user` are never queued, hashed, logged, or published.
- Mirroring requires an initialized, bound provider with `auto_write` on and a writer route. On the hub profile only, set `memory.central_brain_mirror_opt_in` to the boolean `true` in the profile's `config.yaml` (`hermes --profile <hub> config set memory.central_brain_mirror_opt_in true`), then restart its agent processes. Missing, false, and non-boolean values leave mirroring off. The worker rechecks this flag before publication. The Desktop badge reflects saved settings, not connection or writer readiness. Auto-Write and primary context alone do not opt a profile in.
- A mirrored write requires primary `agent_context`, a non-bot turn recorded at `on_turn_start`, and foreground provenance: `write_origin == "assistant_tool"`, `execution_context == "foreground"`, and a valid `session_id` matching the active session. Turn eligibility is cleared on session switch or shutdown; missing or conflicting signals, including background review, skip the write.
- The mirror records relayed Hermes memory provenance, not a measured result or a Hermes reply, using the validated session and an opaque source UUID derived from origin, session, optional tool call ID, action, and entry fingerprints. Raw metadata, transcript, and `old_text` are never forwarded to a model.

Full entries are checked locally with `safe_brief` (20–500 printable characters, privacy filter, no truncation) before any external I/O. Single backticks around simple identifiers such as `parser` are ignored only when scanning the brief for private material; the identifier and all surrounding text still pass the same checks. The exact admitted brief is retained for model quotes, digests and page readback, and written as escaped text, not as code markup. For an accepted add or replacement, only the new `content` is sent to the writer as evidence. Writer output is validated the same way as for ordinary observations. The [connection guard](#connection-guard-and-known-race) applies to all mutations.

The 25-character privacy rule checks the whole normalized word, including internal dots. A sentence-ending dot outside backticks is punctuation, but a trailing dot inside backticks is part of the identifier and disqualifies it from the exemption. The only exemption is an identifier of at most 80 characters with at least two segments of two or more ASCII lowercase letters (`a-z`) separated by single `_`, `.` or `-` characters. Digits, uppercase letters, `+`, `/` and `=` are not allowed in the exemption. A `ghp_` or `sk-` prefix at the start of the word or after a dot still blocks it, as does a run of at least 25 lowercase hex digits, contiguous or grouped by single `_`, `.` or `-` separators on segment boundaries. All other privacy checks still apply.

Privacy keywords match even next to underscores or other non-alphanumeric characters, including inside identifiers such as `db_password` or `openai_api_key`. The filter matches singular and plural forms of privacy keywords, including `passphrase`, `credential`, and `pwd`; `redacted` is matched as written. A sentence such as "The password policy applies here." stays blocked. Long lowercase hyphenated values without a context keyword, such as internal host names, are admitted when they meet the exemption and pass the other privacy checks.

Page decisions per operation:

| Operation | Behavior |
| --- | --- |
| Add | Hermes v1.0.4 emits the same successful callback for a new append and a duplicate add, including in committed batches. A qualifying duplicate add counts as foreground confirmation and may publish a fact without a prior claim, subject to normal admission and deduplication. If no shared digest match exists, use deterministic title lookup and managed-page checks before create. Bind the verified ID after readback. |
| Replace (bound) | Resolve the full `metadata.previous_content` through the journal, then directly verify the managed page, mapped parent, and exact prior finding; include it within the candidate limit even if search missed it. Pin `replace_page_id` to that verified related ID, rejecting conflicting model choices or placement, and update the same ID and title at the next version. Never fall back to create for an existing binding. If a supplied replacement fails `safe_brief`, withdraw only the verified prior fact without sending the rejected text to a model or Confluence. An absent replacement payload does not trigger withdrawal. |
| Remove | Use `metadata.previous_content`, not the possibly empty `content`. Verify the same binding and prior finding, send the existing publisher a withdrawn finding for that page only, mark the body outdated, then append `cb-state-<n>-outdated` with the next global sequence. Preserve history; never delete. Repair a missing label only against the matching withdrawal revision. |

A replacement with missing, blank, or non-string `metadata.previous_content` is skipped because its prior binding is unknown. If a supplied previous entry fails `safe_brief` or has no journal binding, the replacement follows the Add path with only the new text. The previous text is not sent to a model or Confluence, no prior page is pinned or withdrawn, and a filtered previous entry is never hashed. If the new text fails `safe_brief`, nothing is published.

An ambiguous match or changed revision stops the mutation, as does a missing or unknown binding on Remove. A substring is not identity. An add or replace cannot reconfirm a withdrawn or superseded fact. When a replacement points back to a locally withdrawn or superseded digest, it withdraws only the verified prior binding, if any, rather than reviving the historical fact.

Ordering and replay: a bounded FIFO with one context-preserving background drain per provider runs under the existing writer semaphore. Enqueue never waits, and no database, model, or network work happens on the callback thread. Writer deadlines are respected, slots are released on failure, and only safe status codes are reported on overflow or failure. A missed notification cannot roll back Hermes. The profile SQLite journal holds a unique claim per site, space, and exact brief digest, shared with ordinary observation lines, claimed atomically before mutation; it retains page ID, revision, and state, not text, and keeps superseded and withdrawn keys so stale deliveries cannot recreate pages. Replays, including concurrent line capture, reuse the verified result or stop. Pending writes are reconciled by authoritative readback; an uncertain create is never repeated and a second withdrawal number is never allocated. Explicit reconfirmation event keys stay separate.

### Recovering a stuck local claim

A pending body write is eligible for label repair only if the verified revision, author, managed body, original mapped parent/node and stable title still match. Older pending body claims without placement proof cannot be repaired automatically. No reconciliation sends another body update for the original event.

If a body never landed or a later Confluence edit invalidated the claim, an operator can abandon it locally. Stop all Hermes writers for the affected profile and back up its `central-brain-publications.sqlite3`. Verify the exact site, numeric space ID, digest, and current page/history in Confluence before abandoning; a local clear neither repairs nor reverses a remote change. Use the full lowercase digest from the `cb-digest-…` label or compute SHA-256 locally from the exact UTF-8 sanitized brief (no trailing newline). Do not paste the brief into the command or share the journal.

From the plugin checkout, inspect the selected claim and then repeat the command with the exact reported `event` to abandon it:

```sh
python -m central_brain.claim_repair --profile "$PROFILE" --site "$SITE" --space "$SPACE_ID" "$DIGEST"
python -m central_brain.claim_repair --profile "$PROFILE" --site "$SITE" --space "$SPACE_ID" "$DIGEST" --clear-event "$EVENT"
```

For a pending replacement, select the **incoming** digest. The tool removes the paired `replacing` claim only if it still belongs to that event; it does not remove historical `superseded` or `withdrawn` claims. It records the abandoned event so redelivery cannot mutate or retry it. It does not clear create reservations or a connection hold. If the connection is held, follow the normal Check and Apply procedure after resolving the cause. A fresh capture still has to pass normal publication and reconciliation checks.

### Two hubs sharing a space

Confluence is the shared authority. Managed publications, including ordinary observation lines, use a global `cb-digest-<sha256>` label for the exact brief. Before creating, query for the label with space-bound CQL, then read back each matching page and its labels before reusing it. Query again after create and readback. The lowest numeric ID among verified active matches wins; other active matches receive a numbered withdrawal, never deletion. A bound replace or remove checks the prior digest and ignores a competitor only when its managed body and latest global state both prove withdrawal. An active or unproven competitor blocks the mutation with `ambiguous_fact`. A safe replacement separately checks the incoming digest: an active or unproven match is ambiguous, and an all-withdrawn result cannot be republished. A stale label on a changed finding is not identity, and an incomplete query blocks publication.

Indexing and the create/label calls are not atomic. Both hubs can finish before either sees the other's label; later reconciliation can deduplicate matches once they are visible. A CQL miss never authorizes repeating an uncertain create.

## Publication

- The publisher verifies the canonical site, current space ID and key, mapped parent's title path, and each related page. The mapped parent is not the homepage. It searches for a deterministic title before creating anything. Multiple or conflicting matches stop the write. The same managed fact is a duplicate, not another page.
- New pages use `CREATE_PAGE` with the numeric parent ID. Changes to an identified managed page use `UPDATE_PAGE` with the existing page ID/title and the next version; the old content stays in Confluence history. After a failed update, writing pauses. Reconciliation after a fresh Check and Apply uses readback, not another update over a possibly committed revision. Legacy/unmanaged content is not replaced automatically. The page is read back to confirm scope, parent and managed content.
- `ADD_CONTENT_LABEL` adds only missing labels and never removes one. Label application is a separate call; failure or uncertain readback yields no success receipt. A timed-out create is not retried for the same reserved key. There are no quarantine pages, moves to quarantine, deletion requests, or deletes.
- Lifecycle labels use `cb-state-<n>-assumed`, `cb-state-<n>-confirmed`, or `cb-state-<n>-outdated`. Read the complete global label history immediately before the guarded label write and use the highest number plus one (starting at 1, up to 999,999,999). Preserve every earlier label, including plain `outdated`, which counts as withdrawal at number 0. Malformed or oversized labels in the reserved global `cb-state-` namespace hide the page and block publication; foreign label namespaces do not participate. A replay of the already-published state adds no new number. An OAuth label request that returns a conflict pauses the generation rather than issuing a second write. After Check and Apply, reconciliation verifies the page revision and re-reads labels before deciding whether repair is needed. Label allocation is not an atomic Confluence compare-and-set; conflicting states at the same highest number are hidden.
- `Central Brain evidence withdrawn: <fact>` marks the existing body outdated and records the opaque event key and intended page revision before adding the next `outdated` state label. An absent result, access failure, or failed lookup is never evidence of withdrawal. If the label write fails, the body still blocks recall and ordinary updates cannot undo the withdrawal. Redelivery can repair the missing label without rewriting the body, but only after proving the event's revision and author. A same-source legacy body without the matching binding cannot prove that revision and pauses the generation.
- `Central Brain evidence reconfirmed: <fact>` binds the opaque publication key, the observed withdrawal number and the intended page revision in the managed body before appending the next `confirmed` label. Only that same event on that same revision may repair a missing label against the same withdrawal. If the matching confirmation is already present, retry does not allocate again. Different turns may reconfirm unchanged fact text.
- Before binding a fresh event, read the page's older Confluence revisions under the publication deadline. A previous binding can never be reused against a later withdrawal, even if the old label write failed or the newer withdrawal changed only the body. For older bodies without a key, a matching source session/turn blocks replay rather than attempting repair. On upgrade, a matching reconfirmation from the old text-based identity also blocks rebinding, even if it stored a key: the old record cannot distinguish a new occurrence from redelivery. In that case, issue the directive in a new session. An unavailable, mismatched or unreadable revision stops the write. No operator label removal is needed or expected. Reconfirmation restores visibility, not revision evidence that the fact was independently verified. Neither directive creates a new fact.

## Service-account guard

The observation writer and memory mirror share the OAuth service-account publisher. Old connector profiles are inactive, even if their Auto-Write flag is set. No writes are queued until a service account has been checked and explicitly applied with Auto-Write enabled.

If a grant omits `scope`, Check tests read access and shows `service_account_write_scopes_unverified`. It does not send a test mutation. A real mutation denied with HTTP 403 on such a grant, or with an explicit insufficient-scope response, triggers `service_account_scope_missing:write` and the same persisted write hold. Correct provisioning, then run a fresh Check and Apply.

Immediately before **every** create, update, and label addition, the publisher independently resolves the canonical site to its pinned cloud and checks the current user with the very token it will send for that mutation. It checks the current opt-in and suspension again before dispatch. A rejected mutation is not retried automatically.

Every mutation uses one write hold from dispatch through independent readback. The readback rechecks the pinned tenant and account, then proves the page author for a create or the author of the exact submitted revision for an update. The page creator can be another account when updating. A label addition needs a positive integer revision before dispatch; readback must prove the same valid managed revision and the resulting global labels. A label-only write does not claim body authorship. Any failed dispatch or incomplete proof, including an unusable create response, stops Auto-Write for that setup generation and leaves the claim intact. Ordinary pre-write conflicts do not latch the hold; failed identity or authorization checks still do. Before repairing labels on a pending mirror body write or keyed lifecycle directive, the same write hold covers proof of the managed finding, destination and placement, event marker, exact revision, and pinned author. Only a fresh Check and explicit Apply resume writing, except for the [recoverable holds of brain packages](#repeated-writes); independently verified recall can continue.

The profile journal stores opaque create reservations, a random local instance ID and the writing-suspension marker, not brief text or credentials. It also binds each unfinished fact claim to the checked service identity, account and tenant. A different binding cannot resume the claim or repair its labels (`publication_claim_binding_mismatch`), and a legacy unfinished claim without binding proof is not adopted. Completed facts still deduplicate across bindings. OAuth behavior is verified offline; deployment must run the live setup Check before enabling automation.

## Going back to a version without delivery proof

Such a version closes a card although nothing was saved. Before it runs again, every open hand-off has to be held, including those with a timer, those that wait for a parent card and those whose worker is gone. Stop Hermes completely, then run with the folder that contains `kanban.db`:

```sh
hermes --run-module pm._venv_entry scripts scripts/handoffs.py hold ~/.hermes
```

`hold` parks them without a timer and then checks the result. It changes nothing while a gateway or a `brain` worker is running. After the plugin files are replaced, `check` instead of `hold` repeats the check without changing anything. Start Hermes only if the last exit code was 0. It also fails if an outbox still holds a package without a card, because it was never handed over or its card was deleted: run `hermes central-brain resend` with the current version, and repeat. Remove the cron job of the reminder as well, since such a version does not know its command: `hermes cron remove <job id>`, with the ID from `hermes cron list`.

The list of older hand-offs stays where it is; such a version does not read it. Before this version is installed again, repeat `record`: it adds what the older one has handed over meanwhile. To release the held hand-offs of this version afterwards: `hermes central-brain resend`.
