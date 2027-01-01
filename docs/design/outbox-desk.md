# OUTBOX: the desk for messages to people (issue #151)

## Problem

Drafts of chat messages lived in three places: DECIDE's calls, the chat app's compose boxes and whatever tool kept the
draft text. Nobody owned the whole list, so a staged message could sit in a compose box for days, two lanes could each
stage a reply in the same chat, and a "send it" could reach the wrong text after an edit. A send requires the human’s explicit command for the numbered preview shown in DECIDE.

## Shape

- **OUTBOX is a standing desk**, role `outbox`, with DECIDE's lifecycle: no `/goal`, never parked by default
  (`idle_park` can opt it in like AUTH or BROWSE), reopened by `fleet reopen OUTBOX`, restored by `fleet restore`.
- **It is a default desk (issue #230; it was opt-in under #151).** `fleet desks up` starts it with the others; a box
  whose `roles.toml` `desks` list leaves it out, or an `--only` that does, still leaves it down. When it runs it sits under DECIDE in `deskA` (40% of the right column), and deskA is tidied to
  `AUTH over ROUTE | DECIDE over OUTBOX`.
  Note (#208): since #208 it sits in `deskC` instead, as the whole right column (LISTEN over BROWSE | OUTBOX), and the kit default `desks` list is the seven desks without it.
- **One list, one state per message** (`fleet outbox ll`): `drafted`, `verified`, `staged`, `sent` (with the chat's
  message id), `dropped`, `stale` (new text after staging). Flags on top: `dup-chat` (two open drafts in one chat:
  the same app and thread id, or the same label when a thread id is missing; the preview names them in `sameChat`),
  `orphan-compose` (text in a compose box no draft owns, a row `compose:<chat>`), `changed-since-staged`,
  `replied-since-staged`. A lane reads the list with `fleet outbox ll --json` (#777): per draft the full id, state,
  app, recipient chat, topic, owner, created, updated, staged and sent times, message id, age, flags and `mine`, and
  `line` and the full `text` only on drafts the lane owns (owner read from the roster lane above the caller, never
  `FLEET_NAME`). It takes no lock and writes nothing. DECIDE, OUTBOX and the human get the whole ledger rows.
  `show`, the plain `ll` table, `merge`, `copy`, `refresh claims --show` and a refused `verify` follow the same rule (#999):
  a lane gets no text of another lane's draft from any of them.
  The human reads one draft in full with `fleet outbox text ID [--json]` (#997), which the Fleet UI can call: the text,
  masked as on the card, and the number and version of the live card when a typed send would mean exactly that text.
  It is refused to every lane and desk, takes no lock and writes nothing: reading a draft never shows its card.
  Every row also carries `rec` (#952), one line on what comes next (`ready: the human's send 7 in DECIDE`,
  `hold: not verified yet`), derived from the `fleet outbox status` entry and the flags; the table shows it as REC.
  In the human's view each row carries `number` too (#989): the label to type after `send` (`3`, `3b`), or `null` with
  no live card. `--read-only` is for a program that polls, such as the fleet UI hub: no lock, and no cleanup of old
  snapshots. Who sees which text stays the same.
- **Lanes hand drafts to OUTBOX, not DECIDE**: `fleet outbox add ID --chat C --topic T --text-file F`.
  The add tells OUTBOX itself (#1104): one inbox line and one wake per new or changed draft (text, chat, thread, app,
  files, mentions, or a text that joins another draft), none for the same draft saved again or a refused add. The line
  names the draft and the lane, never the text, person or chat, and it is no approval. Questions about a draft's
  wording or recipient stay DECIDE calls.
- **One open draft per chat.** A second `add` for a chat that already holds an open draft prints
  `ASK chat C already holds open draft OLD ...` and exits 3 without touching anything; the caller asks and reruns with
  `--join OLD` (OLD is dropped into the new one) or `--separate` (both kept, flagged `dup-chat`). A draft the chat app
  owns can't be joined from here: change its text in the app, or use `--separate`. An unclear
  delivery in the same chat also produces an ASK. Reconcile it or keep the new draft separate.
- **Reconcile** (`fleet outbox sync`) runs the adapter's `reconcile` then `list` command and maps the result onto the
  ledger: sent messages get their message id, compose boxes no draft owns become orphan rows, and replies since staging
  are flagged. A message already sent never goes back.
- **Auto-refresh dispatch (#557, lib/fleet_outbox_dispatch.py).** When the refresh engine
  (docs/outbox-refresh.md) finds that a ref a draft cites moved, `dispatch` reopens the draft's owner lane with a
  re-check message, or hands it to OUTBOX when that lane is gone; the kit never starts a lane for it. A refresh never
  rewrites a draft: a verified or staged one turns `stale` with its approval void, and only `verify` after the owner's
  answer plus a new card and approval can send it. The owner answers with new text (`add`), `recheck` (nothing
  changed) or `drop-ask` (one DECIDE call to drop it, not a send call). `sync` keeps a refresh-stale draft stale even
  when the chat app still lists it staged. A claim with no source whose time ran out asks the owner but voids
  nothing: `verify` waits for the answer, an approval already given stands, and the send goes ahead. The log keeps ids, counts and hashes, never the refs or text; the ledger keeps the moved refs, never the text.

## The send gate

1. Drafts for automatic delivery need an explicit app, destination and full body. Use
   `fleet outbox add ID --app APP --chat DESTINATION --text-file FILE` and repeat `--attachment FILE` for
   attachments. `add` and `merge` strip trailing whitespace and newlines from the text, inner newlines kept, so a file
   written with `printf "%s\n"` never sends a final blank line (#870). A text of only whitespace is refused at add ("the text is empty"), never stored as an empty body. Attachments must be regular files. Use `--clear-attachments` to remove the attachment list. On a merged draft, a clear through its own id
   removes the files of every text joined to it; a clear through a joined id removes only that text's files.
2. DECIDE runs `fleet outbox preview ID --card` for a verified or staged draft and shows the printed plain-text card. It
   has the number, whether the draft will be sent or copied by hand, the body, app, destination, thread if available, attachment names and any mentions. Each mask covers one
   whitespace-free credential value and gives its kind and length, such as `[masked password, 11 characters]`.
   A stored text that still ends in whitespace (a draft added before #870) gets a `WARNING: the text ends in N
   whitespace characters (\n...)` line, since the body shown hides it; the Messages sender trims it before the press.
   `maskedCount` gives the number of values replaced. When it is positive, DECIDE also shows `maskNotice`,
   which includes the exact local command `fleet outbox show ID --body --version VERSION`. The command prints
   the full body for that version. After a send attempt, including while delivery is unclear, it verifies the
   available body against the spent approval.
   A pipe receives the exact UTF-8 bytes. On a terminal, the command escapes control characters while preserving
   line breaks. The approval journal records the mask count. The masker leaves ambiguous text and the portion beyond its 16,384-character scan limit visible.
   Changed or expired previews get a new version under the same number, with the next letter: a draft keeps the
   number it was first shown with (#950), and its cards read 3, then 3b, 3c, up to 3z, then 3z2. The card's label
   is what the human types (`send 3b`, `sent 3b`), and the `Send card:` receipt starts with it, so the words typed
   for one version never approve another, whichever version DECIDE passes; the old version is refused as replaced.
   Reopening an unchanged current preview keeps its number and version. `outbox/preview-sequence` stores the highest reserved number alongside the
   approvals journal, so loss of the draft ledger cannot reuse a number.
3. DECIDE records the exact local human command with
   `fleet outbox approve ID --version VERSION --words 'send NUMBER'`. Exit 4 means the draft, or whether it is sent or
   copied, changed since the card: nothing is recorded and a new card is needed. Approving the same version again
   before it is sent records nothing new and wakes OUTBOX again. A draft that is copied by hand can't be approved.
   One line of only `send 3 send 4` (#896) names each draft too: the same command takes `--send-card NUMBER ID VERSION`
   once per number in place of ID and `--version`, checks every draft under one lock, and records one approval per draft
   or none at all. Each approval keeps its own words (`send 3`), card and reply check, and the line it came from as
   `typedLine`. `send 3 4`, `send all` and any other word on the line approve nothing. Two drafts for the same chat get
   a `NOTE`: the first one to land is a new message there, so the reply check stops the other until it has a new card.
   With `send.require_typed_turn` a turn counts for one send, so each `send NUMBER` is typed by itself.
   `--turn TURN_ID` is optional unless `send.require_typed_turn` is true. The turn reference points to a
   record in `$FLEET_STATE/outbox/decide-turns.jsonl` containing `id`, `at` (UTC ISO 8601), exact `text` and
   `human: true`. It must be from the displayed preview onward and is single-use. When `send.require_typed_turn` is true, approvals require a valid journal and matching record. Nothing in the kit writes that journal, so leave the setting false unless a program of your own records each turn the human types in DECIDE and DECIDE passes its `id` with `--turn`.
4. `approve` writes OUTBOX one inbox line, which only wakes it. OUTBOX reads `fleet outbox status` and runs
   `fleet outbox send ID` for what is `approved`; the result goes to DECIDE as one line. Each verb checks the live roster, process ancestry and, where applicable,
   the tmux pane and its launch script. Any rostered desk PID must start within its registration window, including
   in a pane.
5. Sending requires literal JSON `send.enabled: true` and `send.snapshot: true`, and an adapter command that
   receives `{approval_file}`. The receipt binds the current number and version to the body, app, destination,
   thread, attachment names and bytes, and adapter configuration. The preview can be approved for two hours, and
   the approval can be dispatched for two hours from approval, using the system clock. Invalid adapter timeout settings
   are refused before the approval is spent. A drop voids the approval permanently.
   So does a takeover of a dead DECIDE desk (`fleet desks adopt DECIDE`, #895): it voids every card and unused approval
   before the new desk is registered, and a send already under way hands no approval on when it fails.
   A confirmed adapter receipt records delivery. For a draft copied by hand or with unclear
   delivery the human types `sent NUMBER` or `not sent NUMBER` in DECIDE. For a copied draft DECIDE records `sent` with
   `fleet outbox mark-sent ID --version VERSION`, and `not sent` leaves it open. For an unclear delivery it records
   either answer with `fleet outbox answer ID sent|not-sent --attempt ATTEMPT`. The human's own shell may run
   `mark-sent` too; every other caller is refused, OUTBOX included. So since OUTBOX can't run `mark-sent`, a
   sent result is recorded in one of three places (#590): `fleet outbox send` records it itself when the adapter
   confirms delivery (`sentBy: outbox`) and tells DECIDE; DECIDE records the human's `sent NUMBER` or
   `not sent NUMBER` for a copied or unclear draft; and `fleet outbox sync` marks what it sees sent in the chat app.
   An approved draft the human sends by hand before OUTBOX does (#607) is recorded the same two ways, never by a
   second send: `sent NUMBER` for the approved card's number runs `mark-sent ID --version VERSION` (the bare
   `sent` never picks an approved draft, since no card asked about it), and sync's chat check below settles it from
   the human's own post. Either way the draft is `sent`, so OUTBOX's `send` of it is refused. A send already under
   way shows as sending or unclear, not approved, and goes through the unclear answer as before.
   Issue #619: `sent NUMBER` alone is not proof. A human who means `send 18` and types `sent 18` on a copy-only
   card must not close a draft nothing posted. So `mark-sent` from DECIDE first looks in the chat for exactly one post
   of the human's own with the draft's text (`adapter.posted`) and records it on that (`sentProof: chat`). For a Jira
   draft it reads the issue instead (#979): one comment by the human's own account, not older than the draft, with the
   same words and links. It only reads. Nobody else's comment, an older one, two that match, one another draft already
   has or a failed read settles anything. With no
   such post it records nothing, saves an open question on the draft (`sentAsk`, 30 minutes, for that card's
   version) and prints `ASK sent N: is this message in the chat now?` (after a copy of this text: `confirm you pasted
   and sent it yourself`), exit 3. N is the card's whole label (`3b`). Only `confirm sent N`
   (`mark-sent ID --version V --confirmed`) records it then (`sentProof: confirmed`). While the question is open
   OUTBOX's `send` refuses the draft; `send N` (an approval) or `not sent N` withdraws it. This covers every card
   that is not an unclear delivery: copy-only, copied, approved, expired, and one whose `send N` was refused or
   never typed. The human's own shell still records directly (`sentProof: human`).
   `fleet outbox mark-unsent ID --reason R` undoes a send recorded on a person's word (`sentBy` decide or human),
   run by DECIDE on `not sent N` or by the human's own shell; every other caller is refused, and so is a send
   OUTBOX or sync recorded from a receipt or a post. The draft goes back to the state it had (`sentPrior`; for an
   older record, verified or staged when its text is still the verified one, else drafted), the undo is kept on the
   draft (`unsent`) and logged (`unsent`), and its card, `send N` and `add` with the same id work again. An approval
   given before the undo is void (a new send revision), so OUTBOX sends nothing until a new card and a new `send N`.
   The last word counts: when the kit itself had pressed Send, the undo settles that press as not sent at once (journal
   and hold record), and the tick never applies the older `sent` again. The text stays watched for 30 days: each card
   with the same text for the same place says `You said on TIME that ID was not sent. If it did arrive, this sends the
   same text a second time.`, and a card or approval that doesn't say it yet is refused once (`told_on_card`),
   and so is one that says it about a draft he called sent since. Only
   his words count for that, never a chat lookup. The ledger keeps the word too (`saidNotSent`: text, place and card), so
   when `holds.json` can't be written, the text stays held until `not sent N` is typed again, also after
   an edit, a join or a drop. The reply to an answer that couldn't be recorded in full says so.
   A `saidNotSent` that can't be read stops every send and says why.
   The sender gets the approval row's own fields, so right before the press the row is hashed again and must match the
   fingerprint the human approved (`row_as_approved`). A row that doesn't match voids the approval and asks for a new card.
   Sync does not flip an undone draft back to sent from the whosaid list. Whosaid's copy, closed when the send was
   recorded, stays closed (whosaid has no reopen), so while whosaid lists it sent (`whosaidClosed`) the card is a
   copy card: copy it, paste it, type `sent N`. When that close never happened the card stays a send card.
   With the whosaid format a draft whose text lives in whosaid is in two stores, so each of these records also
   closes it in whosaid (`adapter.close`, default `whosaid drafts mark-sent ID`, plus `--message MID` when the
   message id is known; #608). Left open there, whosaid's `always_merge` would fold the next draft for the same chat
   into the sent one. The close only records: a failure is logged and printed, and nothing sends or retries it.
   OUTBOX never takes a send, drop or edit typed in its own pane (#590). A typed send gets one line pointing to
   the card in DECIDE and runs nothing. A typed drop becomes a DECIDE call with
   `fleet outbox drop-ask ID --pane --reason TEXT` (only OUTBOX may pass `--pane`), DECIDE records the human's
   answer and relays it, and OUTBOX runs `fleet outbox drop` only on the human's `a` there. An edit goes to
   the draft's owner lane. After a guard deny OUTBOX stops and tells DECIDE in one line.
   A whosaid list row can resolve an unclear attempt only when it includes a valid message ID,
   no other draft has that ID in the ledger or the same adapter list, and the draft ID has no
   collision between Fleet and whosaid. A shared ID leaves unclear drafts unclear in either row
   order and preserves any draft already recorded as sent.
   Whosaid also lists unconfirmed presses as sent without an ID.

The private receipt contains `id`, `hash`, `bodyHash`, `words`, `by`, `decision_id`, `at`, `approval`,
`number`, `version`, `app`, `destination`, `threadId`, `body_file`, optional whosaid `adapterHash` and
`mentions`, and an `attachments` array with filenames, hashes and snapshot paths. The adapter must use this
snapshot and finish processing it before returning. Confirmation requires exit 0 and a single receipt on
stdout with no diagnostics on stderr. A generic JSON receipt includes the message ID in `messageId`,
`message_id` or `mid` and at least one explicit success field. Accepted success fields are `status`, `state`
or `result` with `sent`, `delivered`, `success` or `succeeded`, and `ok`, `sent` or `delivered` with JSON
`true`. All supplied fields must agree. A bare ID or ID-only object, unknown fields, duplicate keys, extra
output and error-shaped IDs leave delivery unclear.

### The reply check (#890)

An approved draft must not go out over a reply the human hadn't seen. The kit checks this itself, so no desk can skip it:

1. `preview ID --card` reads the chat and puts what it saw on the card: `Chat read at 10:41: newest message 2026-01-05 10:38,
   by Pat`, or `by the human (their own message, not the other person's)` when the newest one is the human's (#949): a
   human quoting the other person's ask is not that person asking again. The name is shown on the card only; the draft
   keeps only message ids, hashes, times and whose they are, never text or names. A card whose chat couldn't be
   read says `Chat NOT READ: why` and can't be approved.
2. `send ID` reads the chat again as its last step before it spends the approval, and compares. Any change stops it: nothing
   is sent, the approval is used up, the command prints `STOPPED`, and DECIDE gets one line with how many messages came and
   when. The draft needs a new card and a new `send N`. Nothing retries it.

**What counts as a change.** On the safe side: a new message from anyone, an edit, a message that is gone (unsent or
deleted), and the human's own message typed elsewhere, since it may have answered already. Messages adds tapbacks. A chat
that can't be read, is cut short, is too old, is older than the card's own read or is another chat counts too. The newest 50
messages of the last 30 days are compared one by one. Behind those, the number of messages and one hash over the list are
compared, so a message that came in late with an old date stops the send too.

**A quiet chat.** `whosaid teams live` answers the same empty list for a chat with nothing in 30 days and for a chat it
doesn't hold, so an empty list proves nothing. When a card finds nothing, it looks once more without the 30 days, only to
find the newest message whosaid holds. The card and the send then read from just before that message, and never from
later than 30 days ago. A message dated
from then on counts like any other, and an edit or removal of that newest message does too; older history that Teams
loads later doesn't. A chat with no message at all stays refused, and so does a read that fails or times out.

**Which sends are checked.**

| App | How the kit sends | Read again before the send |
|---|---|---|
| Teams, or Messages through your own `send.command` | the adapter | yes, with `replies.APP`; without that setting nothing can be approved or sent |
| Messages, built in | the Messages app | yes, from the Mac's own Messages database, every service (iMessage, SMS, RCS) of that address or group |
| Jira, `jira.sender` `rest` | one POST | yes, the issue's comments through the same API |
| Jira, `jira.sender` `mcp` or a command | OUTBOX's MCP tool, or your command | only with `replies.jira` (each message's `text` also lets `sent N` and `jira-posted` read the comment, #979, #980); else no, and the card says `Chat not read` and that nothing checks for a new reply |
| Email with `--account` and `--to`, email in `send.builtin` (#1003) | OUTBOX, through Gmail, once | the kit doesn't read the mailbox; the card says so |
| Any other email, Slack, anything else | the human copies and sends | no: the kit sends nothing, and the human sees the chat when they paste |

**A first message to a new number** (#1228). Only for a thread that is a full number with `+` and country code, and only when
this Mac's Messages has no chat with it. The card says so and has nothing to read; what the check does instead is look that
there still is no chat, for the card, at the approval, before the send and right before the press. What counts as a chat:

| On this Mac the number is | A send to it is |
|---|---|
| in no chat, or only in a group | a first message |
| only known by an email address of the same person | a first message (the kit doesn't read contacts) |
| in an SMS or RCS chat only | the usual send, into that chat |
| in a chat whose messages were all deleted | the usual send, into that chat; not sent when Messages itself no longer knows the chat |
| in a chat under a shorter form (no country code) | refused; use that chat's id as the thread |
| in several chats | refused, as before |

| What goes wrong | What happens |
|---|---|
| the number is somebody else's | nothing can tell; the card shows the full number |
| no iMessage account, or Messages can't find the number | not sent, and proven so |
| the number has no iMessage | Messages makes a row with an error: unclear, and the error is named. The kit never sends it as SMS |
| osascript fails or hangs at the press | the row decides; no row is unclear |
| the chat or the row comes late | 20 seconds of waiting, then unclear |
| two rows, two chats, or an SMS or RCS row | unclear; an SMS or RCS row is named |
| a chat turns up after the card | not sent; a new card into that chat |
| another first message to the number runs or is unclear | no send until it is settled, and no approval on a new card |

Unclear is never tried again and never called sent. Sending by SMS when there is no iMessage is left out: it would be a second
send after one that may have arrived, so it would need its own card.

**The setting.** `replies.APP` in `outbox.json` has `command`, an argv list with `{thread}` and optionally `{since}` (UTC
ISO time). For Teams through whosaid, add this line at the top level:

```json
"replies": {"teams": {"command": ["whosaid", "teams", "live", "--chat", "{thread}", "--since", "{since}", "--limit", "200", "--json"], "format": "whosaid", "status": ["whosaid", "teams", "cache-status", "--json"]}}
```

Off macOS whosaid's default cache (the Teams desktop app's) isn't there, and the outbox runs the argv with no shell, so put
`"env", "WHOSAID_TEAMS_CACHE=<Chrome profile>/Default/IndexedDB"` in front of both argv lists, naming the profile where
Teams web is signed in. `fleet doctor` prints the line with it filled in: `WHOSAID_TEAMS_CACHE` when set, else the stock
Chrome or Chromium profile whose IndexedDB holds a Teams web store, else stock Chrome's (#905).

`format` is `fleet` (the default) or `whosaid`. With `fleet` the command prints one JSON object: `{"chat": THREAD, "as_of":
UTC-TIME, "messages": [{"id", "at", "own", ...}]}`, with every message since `{since}`, or at least the newest 50. `as_of` is
the time up to which the list is complete. Every time names its zone (`Z` or `+02:00`): one without counts as not read. Every other field of a message only goes into its hash, so add the text and the
edit time. `whosaid` also needs `status`, whose `written_at` says how fresh whosaid's copy of Teams is; it is asked before the
messages, so a newer copy never vouches for an older list. `max_age` (seconds,
default 120, for whosaid 600, at most 3600) is how old a read may be. `fleet doctor` names the line when it is missing,
and runs each `status` command once and names one that fails (#904).
**Jira through the kit's own reader.** With `jira.sender` `mcp` or a command the kit has no read of the issue of its own.
`fleet outbox jira-replies ISSUE [SINCE]` (`lib/fleet_jira_replies.py`) is one: it makes the rest sender's GETs (`/myself`, then
the issue's comments newest first, paged, every one since `SINCE` and at least the newest 50) and prints the `fleet` format,
each message with `id`, `at` (UTC), `own` (the token's own account), `text` (ADF on Cloud, wiki markup on Server), `author`
and `updated`. Set

```json
"replies": {"jira": {"command": ["fleet", "outbox", "jira-replies", "{thread}", "{since}"]}}
```

and give the `jira` block an `auth` (`type` basic with `user`, or bearer; `token` a `keychain:` or `cmd:` reference AUTH
fills), which the read needs whatever `jira.sender` says. A card shown before the line was added read no chat, so it
can't be approved; show a new one. It never writes; an error exits 3 with a fixed reason on stderr (a token that doesn't resolve or a
401 names `fleet auth ask`). A scoped Cloud API token answers only on the Atlassian API gateway,
`https://api.atlassian.com/ex/jira/<cloud id>`, an address with a path that `jira.api` (an origin) can't hold: put
`"--api", "<that address>"` in front of `"{thread}"`. The reader uses it for its reads only; `jira.api` stays the site the
card names. With `jira.gateway` set (below) the reader uses that and needs no `--api`. The token goes to that address, so
the reader takes only `jira.api`, `jira.gateway` or the `--api` written in `replies.jira.command`, and a gateway only when
`GET <jira.api>/_edge/tenant_info` (no token) names its cloud id. `fleet outbox read-check --app jira --thread KEY` tries
it.

`fleet outbox read-check --app teams --thread ID` proves one chat can be read: it sends, stages and records nothing and
prints counts and times only.

**A chat that doesn't exist yet (#948).** Teams makes a group chat, and its thread id, only when its first message is
posted. A draft for one names its members instead of a thread: `fleet outbox add ID --app teams --chat "Ann and Bo"
--member ann@example.com --member bo@example.com` (each member but the human, by the id the chat lists; no `--thread`).
The members are part of what `send N` approves: they are in the fingerprint and the send receipt, so other members need a
new card. Before the card the kit looks for a chat with exactly those members (case aside; a chat with one more or one
fewer is another chat):

1. In its own ledger: a chat an earlier draft to them made (`createdChat`). A send to them that is still delivery-unclear
   may have made one, so until it is settled the card can't be approved.
2. With `replies.teams.find`, an argv list with `{members_file}` (a JSON list of the members). It prints `{"as_of":
   UTC-TIME, "chats": [{"thread": ID, "members": [...]}]}`, each chat's members without the human.

One match: the draft is bound to that thread (`chatFound`) and read like any chat. None: the card says `New chat with Ann
and Bo; nothing to read yet` and lists `Members:`, and the human's `send N` approves it like any card. Two or more matches,
a lookup that fails or is older than `max_age`, or no `find` command: `Chat NOT READ` and nothing can be approved. The send
looks again as its last step; a chat with exactly them that turned up since the card stops it like a new reply, since its
messages were never read, and the new card reads that chat. Otherwise the one adapter send makes the chat after the
approval is spent, so a crash leaves delivery-unclear and never a second chat. The receipt `send.command` prints then also
names the new chat as `threadId` (or `thread_id`); one without it is delivery-unclear. The kit records it as the draft's
`threadId` and `createdChat`, so later drafts to them go to that chat. With `adapter.format` `whosaid`, whosaid 1.77.0 or later makes the chat (whosaid#315): on `send N` OUTBOX
stages the draft with `drafts stage-file`, whose stage file names `members` and no `threadId`, so whosaid opens New
message to exactly them (it stops with `reason: "chat_exists"`, before the compose box, when Teams shows a chat they
already have: the send stops, the approval still counts, and a fresh card reads that chat). Then `drafts send
--snapshot` presses Send once and names the chat it made as the receipt's `thread_id`. The kit takes that receipt only
with a real thread id (never a `19:preview-` one) and the whole approval echo: a null `threadId` and exactly the
approved members (the receipt always carries `mentions`, so whosaid echoes the binding). Anything else is
delivery-unclear and never sent again. `replies.teams.find` is `["whosaid", "teams", "find", "--members-file",
"{members_file}", "--json"]`, and `fleet doctor install` asks for whosaid 1.77.0 when it is set. The example configs
leave it out, so they keep working with whosaid 1.68.0; add it to send new-chat drafts. Names with runs of
spaces are refused at `add`, since whosaid reads them as one space. Without whosaid's stager and `drafts send` the card
says how to set them.

**What is still open.** A reply that lands between the end of the second read and the press isn't seen. The approval is spent
at most 10 seconds after the read (a slower run refuses), then the adapter needs its own time to press. whosaid reads its
copy of Teams, so a reply can also be up to `max_age` old and not there yet. whosaid leaves out reactions and replies that
are only a card or a file. With Jira over MCP, OUTBOX posts some time after the check. The same person writing from another
address is another chat, and isn't seen. A human who pressed Send in the app has sent it: the check can't take that back.

**Crashes and two sends at once.** The stop is one journal row written before the ledger, so a run that dies in between
still ends with the approval used up, and `fleet outbox tick` sends DECIDE a line that was lost. Two sends of one draft can
both read the chat; the spend under the lock lets one through.

### Draft numbers in OUTBOX's messages (#891)

A number belongs to one card. It stops being current when the draft's text, chat, attachments, mentions or way out change,
when the card is 2 hours old, and when its approval is used, voided or stopped. `fleet outbox tell ID` writes DECIDE the
ready line with the number of that moment, or says there is no current card. `peer_send`, `fleet send` and every text field of
`decision_open`, `decision_revise` and `decision_refresh` from OUTBOX are refused when they name a number that isn't current,
or the current number of another draft than the one they name; the refusal gives the right one. An old `send N` approves
nothing, and its refusal names the current number. A side run's message to its own OUTBOX isn't checked.

### The send receipt (`{approval_file}`)

`fleet outbox send` writes the receipt at send time, not at approve, into a private `outbox/send-XXXXXXXX/`
directory (mode 700) with `approval.json`, `body` and `attachment-N` copies, and deletes the directory when the
command returns. It exists only while the command runs: read it then, never later. By the time the command
starts, the draft's state is already `delivery-unclear`, its `sendSnapshot` is set and its `approval` is spent.
A command that waits for `staged`, or looks for the 0.x `outbox/approvals/<approval>.json` file written at
approve, refuses every send (issue #593).

`approval.json` is one JSON object with these keys:

| key | what it holds |
|---|---|
| `approval` | the approval id the human's `send NUMBER` made |
| `id`, `revision` | the draft id and the draft's send revision |
| `hash` | what the send must match: for `format: whosaid` whosaid's opaque `adapterHash`, else the body's SHA-256 (= `bodyHash`) |
| `bodyHash`, `body_file` | the SHA-256 of the body and the path of its snapshot copy; send exactly these bytes |
| `app`, `destination`, `threadId` | where it goes: the app, the chat's name and the exact thread id |
| `attachments` | `[{name, hash, path}]`: the original file name, the SHA-256 of its bytes and the snapshot copy |
| `adapterHash`, `mentions` | whosaid drafts only |
| `email` | an email through Gmail only (#1003): `{account, to, cc, replyThread, replyMessage}`, with the subject in `subject` |
| `chatId`, `tab`, `subject` | the chat or mailbox the card was bound to; for `outlook` the kit's own staged tab id and the approved subject (the draft's topic), which the sender must find in that tab's compose box |
| `number`, `label`, `version`, `fingerprint` | the card the human saw: `send N` names its `label` (`3`, `3b`), the number with the version letter (#950) |
| `words`, `by`, `decision_id`, `at`, `turn` | the human's typed words (`send N`), `human`, the DECIDE call, when, and the typed turn when `send.require_typed_turn` is on |
| `used`, `maskedCount` | always `false` in the receipt; how many values the card masked |

A custom send command (`format: fleet`) must refuse, exit non-zero and send nothing when:

- the receipt can't be read, isn't one JSON object, or its `id` isn't the `{id}` it was given;
- `words` isn't exactly `send <number>`, or `by`, `decision_id` or `approval` is empty;
- the SHA-256 of `body_file` isn't `bodyHash`, or (for `format: fleet`) `hash` isn't `bodyHash`;
- any attachment's bytes don't hash to its `hash`, or the set of names differs from what it would attach;
- `app` isn't one it sends, or `threadId` or `destination` doesn't name the chat it would open;
- the app's compose box doesn't hold exactly this draft right before the press.

On success it prints one receipt on stdout and exits 0: a generic receipt with a message id and a success field
(above), or the native whosaid receipt (below). Exit `send.unconfirmed_exit` when the press may have happened but
wasn't confirmed, and `send.not_delivered_exit` only when it knows nothing went out.

### Sending Teams through whosaid

whosaid v1.64.0 or later reads this receipt with `whosaid drafts send ID --approval-file FILE`, and only with
`WHOSAID_DRAFTS_SEND=1` in its environment, which is why both examples put `env WHOSAID_DRAFTS_SEND=1` in front
of the command. That is safe to ship because `send.enabled` stays `false` until you turn it on.

Both examples set `send.not_delivered_exit` to `[1, 2]`. In whosaid 1.66.0, `drafts send` exits 1 (a refusal) or 2
(a usage error) only before it presses Send (after the press every error is exit 3), and its last stdout line then
says `ok` false, `sent` false and `result` `"not_sent"`. So a clean refusal, like a compose box that doesn't hold the staged draft, is recorded as
not sent, nothing typed and keeps the approval for one retry: fix the cause and OUTBOX sends it again with no new card. If
that retry is refused too, the approval is spent and the draft needs a new card. An `outbox.json` with no list (unset
or `[]`, from before these examples) gets the same through the receipt alone: `result` `"not_sent"` and an `exit`
equal to the real exit code (#630). The send output, the DECIDE message and the `not-sent` log row's `reason` say why:
the receipt's `error`, else the stderr tail, masked and cut as a failed send's stderr is. A refusal the same staged
text gets every time (whosaid's "contains unexpected elements or formatting", "formatting differs from the staged
draft", "text colors differ") keeps no retry: fixing it changes the draft, which needs a new card anyway (#766).

When a send fails in a way that spends the approval, the error and the `send-failed` row in the outbox log carry
the adapter's exit code and the end of its stderr, on one line and at most 200 characters. Stdout is never shown,
and any run of 8 or more characters, or an @mention, that also occurs in the message is replaced by `[message text]`, and a run of 32 or more key-like characters
(a token) by `[redacted]`.

- `docs/outbox.example.json` (`format: whosaid`): drafts written and staged in whosaid, synced into the ledger.
  A Teams draft added here with `fleet outbox add --thread` goes out with it too (#629): on `send NUMBER` OUTBOX
  first checks the approval for the card shown, then runs `whosaid drafts stage-file` (the program `adapter.show`
  runs) to put that exact text in the chat's compose box, then sends it once with `send.command` plus `--snapshot`,
  whose compose-box checks must match the receipt. A failed stage presses nothing and spends nothing, so the same
  `send NUMBER` still counts. The draft never enters whosaid's store, so nothing closes it there.
- A Teams channel (#1047). `fleet outbox add ID --app teams --channel-id 19:...@thread.tacv2 --team T --channel C
  --chat "T > C"` with `--new-post`, or `--reply-to ROOT-ID` (the root post's message id) for a reply in that thread.
  The ledger row, the approval, the stage file and the receipt carry `threadId: null` and `channelTarget: {kind:
  channel-post|channel-reply, team, channel, channelId, rootId}` (`rootId` on a reply only), so a change of any part
  needs a new card, and a post never becomes a reply. It goes by `send NUMBER` only when all of this holds, else by
  copy, and the card says which one failed:
  1. the send goes through whosaid's own `drafts stage-file` and `drafts send`, as in this example;
  2. `whosaid drafts targets --json` (contract 1) lists that kind;
  3. `whosaid teams channel-newest` can read the channel, or for a reply the one thread. This reads what Teams has
     cached, so the card says "nothing newer in Teams' cache as of" a time.

  The send reads it again: a new message stops it, as in a chat. For a new post any message in the channel counts,
  replies in its threads included; for a reply only that thread. The send counts as sent only when the result names
  the approved `channelTarget` and echoes the whole approval; anything else is delivery-unclear and never pressed again.
- `docs/outbox.whosaid-ledger.example.json` (`format: fleet`): drafts added with `fleet outbox add --thread`.
  `adapter.stage` gets `{stage_file}`, a JSON file `{id, app, destination, threadId, body_file, bodyHash,
  attachments: [original paths], mentions}` that exists only while the stage command runs; `whosaid drafts
  stage-file` puts the draft in the chat's compose box and never sends. Send refuses such a draft, before the
  approval is spent, until this exact text is staged. `whosaid drafts send ID --snapshot` then presses send for
  the receipt alone. If a retry after a not-delivered send (`send.not_delivered_exit`) is refused with
  that stage message, stage the draft again: the refusal spends nothing, and the kept approval still counts for its one retry. This path needs whosaid v1.65.0 or later (`drafts stage-file` and `send --snapshot` first shipped there).

Which tab (#711). A Teams chat can be open in several browser tabs at once, and one of them may be the human's, with
their own text in the compose box. OUTBOX stages and sends only in a tab an agent opened: one with a cdp-toolkit origin
record (`$CDP_ARTIFACT_DIR/origin-chrome-<targetId>.json`). `fleet outbox stage ID --tab TARGET` names it; without
`--tab` the kit lists the Teams pages at `FLEET_CDP_URL` and uses the one agent tab, refusing (naming the ids) when
there are none of those but a human's, or several. The ledger row keeps the tab as `stagedTab`. `--replace` aims at
that tab and, for a draft added here, works from any state, so an edited draft clears its older text out of the box.
`send NUMBER` adds `--tab` for that tab, and first runs the same `drafts send` with `--dry-run`: a read-back of the
compose box against the approved hash and the tab, before the approval is spent. A wrong tab or a box that changed is
refused with the approval unspent; stage it again there and the same `send NUMBER` still counts. A stage done by hand
(`whosaid drafts stage-file FILE --tab TARGET`) reaches staged with `fleet outbox mark-staged ID --tab TARGET --sha
SHA`, which runs the same read-back first. A text that starts with an @mention (#731) names the person with
`fleet outbox add ID ... --mention "Full Name"` (repeat, in order): the stage file passes it to the stager, which picks it
from the chat's @ list; the card shows it, send N approves it, and the read-back checks the box holds that mention and the
text, so a box with the wrong person, or none, is refused before the approval is spent. A `stage-file` stage into an agent
tab is confirmed by that read-back too, with sending on. Before OUTBOX presses Send by hand, `fleet outbox hand-begin ID --tab T`
makes a send's checks, compares the box with the card and spends the approval; `hand-cancel` takes back a press that was not
made. After the press, `fleet outbox hand-sent ID`
spends that approval and records delivery-unclear (so the card says unclear, never expired), then looks at the chat once;
only a matching post records it sent, and a miss never reopens it. With `--readback-file F` (#949), OUTBOX's own read
of the post after the press records it sent when it says what the approved text says (as `jira-posted` checks a Jira
comment), so a verified hand send needs no `sent N` from the human; a readback that differs takes the unclear path. An open
`sent N` question doesn't stop the record: it is closed with it, so `not sent N` can't bring the spent approval back. When
the report is refused, it says the message is already posted and must not be sent again; while the approval still counts it
also opens that question, so OUTBOX's `send` waits for the human or for a later report that is recorded. A `sent N` opens it
before the chat is read, not after. Once OUTBOX read a post back with other words, a later look that misses the approved
text never settles the draft as not sent; the human answers. The look passes the mentions to `drafts arrived`,
and to `drafts posted` when `whosaid --version` says 1.70.0 or later (#736), so the Teams cache settles a mention post
without the open chat; an older whosaid keeps posted's argv and the open chat settles it. OUTBOX never records a send on its bare word: only on a readback of the post that matches the approved text, or the chat's own proof. With no Teams page in the browser (the Teams desktop app) none of this runs
and the stager picks its window as before.
App first (#843). That tab rule used to win every stage once an agent had a tab open, so one chat whose app box held
text moved every later stage of every chat to the browser. Now a `stage-file` stage with no `--tab` goes to the Teams
desktop app first (`whosaid drafts stage-file FILE --app-only`, whosaid 1.73.0 or later; `teams.stageTarget` in
outbox.json is `app` by default, `agent-tab` keeps the tab rule). whosaid answers with a reason when it can't: that
chat's app box holds text (`box_not_empty`), the app is down (`no_app`), or the box is not the kit's earlier stage
(`box_not_ours`); the stage then falls back to the agent tab and says why, and `fleet outbox stage ID --in-app` refuses
instead. The row records `stagedSurface` (app or tab), `stagedTab` (for the app, its own page id, which whosaid resolves
to the app's port) and, after a fallback, `stagedWhy`; `send NUMBER` reads that page back and presses there, so a draft
staged in the app is sent from the app. `--replace` of an app stage passes `--replace-if-box` with the kit's kept copy
of that earlier stage, and whosaid compares and clears in one stager run: a box that is anything else is never cleared,
and the stage falls back to the tab. A `stage-file` stage with no tab never carries a bare `--replace`. `fleet outbox
switches` and `fleet outbox show ID` name where the next stage goes and why.
When the browser lists Teams pages but none is an agent's (#752), a stage opens the kit's own agent tab on that Teams site through cdp-toolkit `new_page` and stages there, so an OUTBOX with no browser tool is not stuck; it is refused, naming why, when the tab can't be opened, and a send never opens one.

### Turning Teams sending on

Every Teams draft goes out one of two ways, and `fleet outbox switches` says which and why:

- **Copy** (the default): DECIDE shows the draft, the human runs `fleet outbox copy ID` (rich text on the
  clipboard), pastes it in Teams, presses send, and types `sent NUMBER` in DECIDE. Nothing in the fleet presses
  send. A draft whose `--thread` is a Teams channel (`@thread.tacv2`) always goes this way, whatever the settings
  below say, and so does a Teams thread that is no chat (#1047): the first card says so and why, and `send N` is never
  offered. So does a channel draft whosaid can't send yet (see "A Teams channel" below). An old `@thread.skype` id can
  be a chat or a channel: the kit asks `whosaid teams target-kind`, and treats it as a chat when that whosaid has no
  such command. If the human already
  posted it by hand, `sent N` and then `confirm sent N` record it, with or without `fleet outbox copy`;
  `fleet outbox hand-sent` can't, since there is no `send N` to spend.
  A chat draft stays on copy while any of these is true, and `switches` names the first one:
  1. `send.apps` doesn't list `teams` (it does by default);
  2. `switches.teams` isn't `true`;
  3. `send.enabled` isn't `true`;
  4. the adapter isn't ready: `send.snapshot` isn't `true`, `send.command` has no `{approval_file}`, or a
     `format: whosaid` config has no way to read the draft (`adapter.show`, which defaults to
     `whosaid drafts show ID --json`);
  5. with `format: whosaid`, the draft isn't in whosaid and OUTBOX can't stage it there: it isn't a Teams draft
     with a thread, `adapter.show` isn't whosaid's `drafts show`, or `send.command` isn't whosaid's `drafts send`.
- **Send**: DECIDE shows the draft as a numbered card, the human types `send NUMBER` for that card, and OUTBOX
  sends that exact version once. A letter, a "yes" or a message from a lane never approves a send. While the card's
  chat couldn't be read, `ll`, `status`, `tell` and the info pane say it needs a new card, never `send N` (#1047).

Use whosaid 1.68.0 or later: both examples ship `adapter.posted` (`whosaid drafts posted`, first in 1.66.0) and
`adapter.arrived` (`whosaid drafts arrived`, first in 1.68.0), and
on an older whosaid every `fleet outbox sync` prints a WARN for it until you remove it or upgrade. `fleet doctor install`
and `fleet outbox switches` read `whosaid --version` once and name the version your `outbox.json` needs: 1.64.0 for
`drafts send --approval-file`, 1.65.0 for `drafts stage-file` or `send --snapshot`, 1.66.0 for `adapter.posted`,
1.68.0 for `adapter.arrived`
(doctor: a `stale` whosaid item; switches: a `whosaid   not ready` line). No whosaid on PATH is never a finding.

To go from copy to send:

1. Pick the example for where your drafts live: `docs/outbox.example.json` for drafts in whosaid,
   `docs/outbox.whosaid-ledger.example.json` for drafts added with `fleet outbox add --thread`. Copy it to
   `outbox.json` (`$FLEET_OUTBOX_CONFIG`, else `${FLEET_CONFIG_DIR:-~/.config/fleet}/outbox.json`).
2. Set `send.enabled` and `switches.teams` to `true`.
3. Run `fleet outbox switches` and check teams says `send`; if it says `copy`, its reason names what is missing.
4. Show the card again in DECIDE (`fleet outbox preview ID --card`), since a card shown while the draft was on copy
   is a copy card, then type `send NUMBER` for the new card.

`whosaid drafts send ... --dry-run` runs every check on a receipt without pressing. To go back to copy, set
`switches.teams` to `false`; drafts already approved for a send then need a new card.

### Snoozing a draft (issue #1054)

`fleet outbox snooze ID [WHEN]`, or `snooze draft N [WHEN]` in DECIDE, puts a draft away as #859 does for a call.
Verbs and fields: [INTERFACES.md](../../INTERFACES.md). The reasons:

- **A field, not a state.** The row keeps `drafted`, `verified`, `staged` or `stale` and gets `snooze`. Every list compares its time
  with the clock, so a draft is back on time without a tick. The tick only writes the one line.
- **It can't race a send.** It takes the ledger lock under which a send spends its approval. Either the send spent it first and
  the snooze is refused, or the snooze voided it first and the send finds nothing to spend.
- **Nothing old counts after it.** The approval is void, the card is gone and the draft has a new revision, so a `send N` typed for
  the old card is refused. The card's number is not given to another draft.
- **The line first, then the field.** The inbox id of the line is the snooze's own, so a tick that dies in between does not write
  the line twice.
- **The chat is read on return** with the reply check (#890), from what the card saw, or from the start of the snooze when there was no
  card. The line has counts and times only. When the chat can't be read, the line says so and the draft is back all the same. The new card
  and the send read the chat again.

### Approving in the info pane (issue #683)

The human can approve a send from the info pane's view 3 (outbox) as well as from DECIDE. It is the same approval,
the same record and the same one-time send, and nothing else can approve for them.

- `enter` on a draft runs `fleet outbox preview ID --card --from-info-pane` and shows that card (number, version, the
  whole text) over the list. An unchanged card keeps its number and version for two hours, so it is the card DECIDE
  shows too. `esc` closes it. Long lines wrap to the pane's width at spaces, links kept whole where they fit; `w`
  switches to lines cut at the pane's edge and back, and j/k and the `a-b/n` counter count wrapped rows (#708).
- On an open card, `:` opens a prompt. The human types `send N`, `sent N`, `confirm sent N` or `not sent N`, then
  Enter. Nothing is prefilled. Words for another number, or with no card open, are refused in the pane and nothing
  runs. There is no batch.
- `send N` runs `fleet outbox approve ID --version V --words 'send N' --turn T --from-info-pane`: DECIDE's command,
  so DECIDE's row (`words`, `by: "human"`, `version`, `fingerprint`, `number`, ...), plus `frontend: "info-pane"`
  and the turn. OUTBOX gets the same inbox line and sends that version once. Exit 4 (the draft changed) opens the new
  card with "the draft changed; nothing was approved". With `send.enabled` off the card is a copy card and `send N`
  approves nothing.
- `sent N` runs `mark-sent` the way DECIDE does: with no matching post it asks (exit 3, nothing recorded) and only
  `confirm sent N` records it, with `sentBy: "info-pane"`.

The proof that the human typed it is checked inside `preview`, `approve`, `mark-sent` and `mark-unsent` themselves
when `--from-info-pane` is given (`lib/fleet_info_pane_send.py`), so a caller can't skip it by not using the pane:

1. **The caller.** The nearest ancestor that isn't a shell, `env` or `fleet` itself is this kit's own
   `lib/fleet_burn_pane.py`, and the only hops between it and the tmux pane process are of those kinds too. Its stdin is that
   pane's tty. No ancestor is a live lane or was started with a non-empty `FLEET_ROLE`. The pane is the one a desk
   window names in `@fleet-desk-burn-pane`. `fleet desks up` starts the pane with `FLEET_ROLE`, `FLEET_NAME` and
   `FLEET_SIDE` empty, so a server started by a lane passes neither its role nor its name down to it (#757).
2. **No keys from a tmux command.** The pane installs global hooks at the kit's array index 683 (the human's own
   hooks keep theirs): `after-send-keys`, `after-paste-buffer` and `after-pipe-pane` each add 1 to the target pane's
   `@fleet-keys-in`. The pane reads that count only while no key is waiting, and keeps the value from when `:` opened
   the prompt. `approve` refuses when the count moved since then, when a hook is missing, or when a session, window or
   pane hook of the same name hides the global one. Commands a hook runs fire no hooks, and one command line can put
   keys in and then set the count back, so the pane's mark also holds a server-wide tamper mark (`@fleet-keys-tamper`)
   and the `prefix` and `prefix2` keys. `after-set-hook[683]` adds `h` to the tamper mark on every `set-hook`;
   `after-set-option[683]` adds `h` when the option set is `prefix`, `prefix2` or a hook name, and `o` when it is one
   of the kit's own `@fleet-keys-*` options. Options the fleet sets all the time (`@fleet_unread`, the desk options)
   leave it alone. `approve` refuses when the mark moved, when the tamper mark holds an `o` (reopening the info pane
   clears it), when a prefix key is one that types text (a letter, a digit, `:`, Space or an Enter: `send-prefix` would
   type it into the prompt), and when a hook on any scope that isn't the kit's runs a command that can put keys in
   (`send-keys`, `send-prefix`, `paste-buffer`, `pipe-pane`, `source-file` or an alias) or names `@fleet-keys-`. With
   such a hook on the server the pane holds no mark at all, so `:` opens no prompt.
3. **A person's terminal.** At the Enter, an attached client that isn't in control mode has the pane as its current
   pane and was active within `FLEET_INFO_PANE_ACTIVE_SECS` (default 3) of the typing. No lane, tmux pane or
   `FLEET_ROLE` is in that client's own ancestry, so a lane's `tmux attach` doesn't count.
4. **The turn.** The pane writes one row to `outbox/decide-turns.jsonl` per Enter (`id`, `at`, `text` exactly as
   typed, `human: true`, `frontend: "info-pane"`, `pane`, `keysMark`, `typedAt`), and the verb needs that row: the same
   pane, the same words, at most 120 seconds old.

Proved with tmux 3.4 (the CI Linux version) and 3.6 (the macOS CI version), in throwaway VMs: `send-keys`,
`send-keys -K -c CLIENT`, `paste-buffer` and `pipe-pane -I` all bump the count, and typing in an attached client's
terminal doesn't. tmux 3.4 delivers no `send-keys -K` keys to the pane at all. The first build counted keys only, and
three probes got past it: `send-keys` then a `set-option` of the count on one command line, `send-keys` run from a
hook, and an Enter from `send-prefix` (tmux has no `after-send-prefix` hook). Each now has a test that recorded an
approval before the tamper mark and records none after it (`test/test_info_pane_send.py`, tests 11 to 13).

| Attack | Stopped by |
|---|---|
| `tmux send-keys -t INFO ':send 3' Enter` | 2: the count moved |
| `send-keys -K -c CLIENT` (keys as if from the human's client) | 2: it is still `send-keys`, and the hook fires |
| `load-buffer` + `paste-buffer`, `pipe-pane -I` | 2 |
| The human types `send 3` and a command adds Enter, or a command types the words and the human presses Enter | 2: the count moved between `:` and Enter |
| A hook of the same name set on the pane, window or session to hide the global one | 2: a hidden hook is refused |
| `send-keys ... \; set-option -p @fleet-keys-in OLD` on one command line | 2: the tamper mark gets an `o` |
| A `set-hook` whose command runs `send-keys` (commands in a hook fire no hooks), then a command that fires it | 2: the `set-hook` moves the tamper mark; a hook already there is refused by the scan, and the pane holds no mark |
| `set -g prefix Enter` then `send-prefix` after the human typed the words | 2: the prefix is in the mark, and a prefix that types text is refused |
| A lane runs `fleet info-pane` in its own shell, or runs `approve --from-info-pane` itself | 1: a lane in the ancestry, or the parent isn't the info pane |
| A lane opens its own pane running the info pane | 1: it isn't the pane `@fleet-desk-burn-pane` names; if the lane re-points that too, 3 |
| A wrapper above the pane feeds it keys through a pipe | 1: its stdin isn't the pane's tty, or a hop that isn't a shell |
| A lane runs `tmux attach` on a pty it owns and types there | 3: the client's ancestry has a lane |
| A lane reads the screen (`capture-pane`) and types what it saw | 2: there is no on-screen code to steal |
| A replayed approval | one approval per version, spent before the adapter runs; a changed draft gets a new version and exit 4 |

**Limit, the same as DECIDE's path today** ("an accident guard, not a sandbox"): a process of the same user that
writes `approvals.jsonl` directly, or removes the hooks, injects keys and puts back both the hooks and the count
between two checks, isn't caught. Nor is `set-window-option` (`setw`), which fires no hook on tmux 3.4 or 3.6: a
process that sets a window hook or the prefix through it, injects keys and sets it back, all after the prompt opened,
gets past check 2. That is a deliberate attack on the kit's own state, the same as editing the ledger; checks 1, 3 and
4 still stand. The human's call on this floor (decision Q989) was to keep it, close the probed one-liners, and
show every catch loudly (below).

**The red alert and the send animation (Q989).** Every refusal of keys a person didn't type (the mark moved, a
foreign hook that can type, the kit's key options set, a client that is no person's terminal, a turn the pane never
recorded) and of a `--from-info-pane` caller that is not the pane appends one row to `outbox/info-pane-alerts.jsonl`
(`lib/fleet_info_pane_send.py` `alert()`). The pane also writes one when it sees the mark go bad, or its key count
move, while nobody is typing a send. Each new row puts a red banner over the pane's top line, and paints its bottom
line red, for 6 seconds, whatever view shows; it names one of six fixed reasons, never the refusal's own text (that
can quote a foreign hook's command or the typed words). DECIDE gets one line from `INFO`, at most one per reason in
60 seconds: the fixed reason and the draft id, nothing from the draft. A typed `send N` that records its approval
fills the pane with a generic ASCII envelope for about a second (no text, recipient or id), then the view comes
back. Both are drawn in the pane's own frame, with no tmux call. With `NO_COLOR` they are plain text (the banner is
marked `!! ... !!`); the `motion` piece is the reduced-motion switch (`info_pieces_off = ["motion"]`): the envelope
stands still and the banner doesn't blink. A lane can write a false alert row: that shows a banner and tells DECIDE,
and approves nothing.
A `mark-sent` turn isn't checked for reuse; check 1 still needs the info pane as its parent.

### Moving from 0.x

0.x had no `send.snapshot`, no `switches`, wrote the approval file at approve and left the draft `staged` while the
command ran. `fleet update` names each missing key and an unported send script in a `migration: NOTICE` line and
leaves `outbox.json` alone; until it is fixed, 1.x copies every draft by hand.

The native whosaid receipts from v1.60.0 and commit `c83748133` identify the approved draft, chat, thread,
content hash and approval. They report zero exit, `ok: true`, `result: "sent"`, and `sent: true` after confirming
that the compose box emptied and the sent message appeared. Both versions emit `mid: null`; from whosaid 1.66.0
`mid` names the posted copy when exactly one new copy is the last message, and fleet records it as the message ID
(an error-looking or non-string `mid` leaves the draft `delivery-unclear`). The newer
receipt also echoes the approved app, destination, thread, body hash, mentions and attachment digests. Fleet
verifies the echoed fields against the spent approval and records a successful native send with no message ID.
It takes this receipt under either format, so `whosaid drafts send --snapshot` for a ledger-only draft
(`format: fleet`) records `sent`, not `delivery-unclear`.

When whosaid 1.66.0 finds two or more new copies after its one press, it exits 3 with `result: "unconfirmed"`,
`ok: false`, `sent: true`, `mid: null` and `error: "posted N copies"`. The message went out, so with that receipt
bound to the approval (as above) fleet records `sent` with `flag: "posted N copies"` and `copiesPosted: N`, prints
a WARN and tells DECIDE to delete the extra copies. It never sends the draft again. Any other exit-3 receipt
leaves the draft `delivery-unclear`.

OUTBOX durably spends the approval and sets the state to `delivery-unclear` before releasing the ledger lock and
starting the adapter. Failures, process termination and configured unconfirmed exits leave that state visible in
`ll` and `show`. `fleet tick` checks the chat once, then asks DECIDE one question, `sent` or `not sent`; it never
sends again by itself. After `not sent` the same draft needs a new card and a new send.

### Was it sent? (`adapter.posted`, issue #595)

`fleet outbox sync` also asks, read only, whether the human's own post in the chat already settles a draft. With
`adapter.posted` set (whosaid 1.66.0: `whosaid drafts posted --thread {thread} --since {since} --body-file
{body_file} --json`) it looks at two kinds of Teams draft added here with a thread: a `delivery-unclear` draft, from
the time of the spent approval, a verified or staged draft copied by hand (`copy`), from the copy time while the
text is still the copied one, and (#607) a verified or staged draft with a live approval OUTBOX hasn't sent yet, from
the time of that approval, since the human may have sent it by hand. For an approved draft whose text lives in
whosaid (the `whosaid` format, `source: adapter`), the check reads whosaid's text through `adapter.show`. Every
draft's check gets a private copy of the text, deleted when the check ends. Under the lock the draft must still hold
that same unused approval with no send in progress; an approval spent, voided or replaced while the chat was read changes nothing,
and the send path settles it. A draft settles as `sent` (`sentBy: sync`, the post's id as `messageId`) only when
the command exits 0 with `match.count` 1, and the one matched post is the signed-in user's (`mine: true`),
`matches: true`, at or after that time, with a message id that is a real id. A near-miss, someone else's identical
post, an older post, two copies, an error or output that doesn't parse changes nothing. An id that two drafts
match, or that another draft already holds, settles neither and prints a WARN. The check never stages, types or
sends, and the post text is never written to the ledger or the log. It runs without `adapter.list` too.

**`adapter.arrived` and the tick (issue #634).** `adapter.arrived` (whosaid 1.68.0: `whosaid drafts arrived --thread
{thread} --since {since} --body-file {body_file} --json`) reads the chat as rendered on the Teams page that is already
open, read only, and prints the same JSON as `drafts posted`. The check runs `adapter.posted` first and
`adapter.arrived` when posted is missing, fails or finds nothing; posted's own "none" is never proof, since the
desktop cache can lag. `fleet tick` runs the check by itself, each draft at most every 5 minutes, for a
`delivery-unclear` draft (from any send attempt, also one whose text lives in whosaid) and for a draft copied by hand;
`fleet outbox sync` runs it for every kind above. What it records:

| answer | unclear send | copied by hand |
|---|---|---|
| exit 0, one matching post (rules above) | `sent`, `sentBy: sync`, the post's id as `messageId`; no question | the same |
| arrived exit 1: the chat is open back to the send, no post is the text, no near miss, and the draft has no mentions | not sent (`notSent[].by: chat`): it needs a new card and a new send | nothing changes |
| exit 3, a near miss, or exit 1 for a draft with mentions | asked at once ("the chat was checked and doesn't confirm it") | nothing changes |
| arrived exit 4, an error, output that doesn't parse | asked after the 30 minute grace ("the chat couldn't be checked") | nothing changes |

A record never sends: a `sent` closes the draft, and a not sent spends the approval like the human's `not sent`, and
DECIDE gets one line saying so, since the human typed `send N` for it. The tick applies typed answers before it looks,
so a look never throws an answer away; it starts no look after 10 seconds (the rest wait for the next tick), and a tick
between two looks goes by the last one, so "can't tell" still waits out the grace. A whosaid-held draft is read with
the `show` verb, since whosaid holds an unconfirmed send as `sent`. DECIDE's `sent N` uses the same check but never
records not sent.
A drop is refused while delivery is in progress. OUTBOX cleans up an interrupted snapshot on a subsequent send or
inspection once its adapter has released the lease. Preview, approve and send read adapter data and attachments outside the
ledger lock and then recheck the ledger version under the lock.

A damaged approval record blocks approval and sending for its draft. If its draft ID cannot be read, it blocks
all drafts. The error names the file and line. Run `fleet outbox repair-approvals` to discard damaged records and
void affected pending approvals. It keeps complete spend records and marks affected open drafts for delivery
reconciliation.

Before each change of `ledger.json`, `approvals.jsonl` or `holds.json` the old file is copied to `backups/`. `fleet outbox
backups` lists the copies; `fleet outbox restore COPY` shows what one would bring back (`--apply` is off in
this version). How the copies work is in lib/fleet_outbox_backup.py.

### Did it land? (`adapter.delivered`, issue #778)

whosaid's send exits 0 once Teams took the press, which isn't proof the message is in the chat. So after a confirmed
Teams send OUTBOX asks whosaid to read it back: `whosaid drafts delivered --thread {thread} --since {since} --body-file
{body_file} --wait 60`, plus `--mid M` when the send receipt named a message id and `--mention NAME` per mention. It
reads the Teams app cache, then, read only, an open Teams page, and waits up to `--wait` seconds. Its last stdout line
is the verdict `{verified, message_id, server_time, source: app|browser|null, reason, ...}`; exit 0 verified, 3
unconfirmed, 2 usage. `since` is the send's start less 30 seconds, `body_file` a private copy of the exact text that
was sent (`$FLEET_STATE/outbox/delivered/ID.md`, mode 600), kept so a later check compares the same words.

Which check runs: `adapter.delivered` when set (an argv with `{id}`, or with `{thread}`, `{since}` and `{body_file}`;
`false` turns it off), else, for a whosaid `drafts send` command, the same whosaid's `drafts delivered` as above. Any
other sender gets no check, and the Jira paths keep their own read-back (#724).

| what the check says | the ledger | DECIDE |
|---|---|---|
| exit 0, `verified: true`, a real message id, a server time, source `app` or `browser` | `sent`, flag `sent-verified`, `delivery {verified: true, message_id, server_time, source}`, the id as `messageId` if the receipt had none | the result line says verified via SOURCE |
| exit 3 with a reason (`not_found`, `several`, `no_id`, `mid_mismatch`, `cannot_tell`), or exit 2 with reason `usage` | `sent`, flag `sent-unverified`, `delivery {verified: false, reason}` | one call: landed or not landed |
| no verdict and exit 2, or no such program (an older whosaid without the verb) | the same, reason `no_check` | the same |
| anything else: no verdict, or one that contradicts its exit code or lacks a field | the same, reason `check_failed` | the same |
| the send stopped before the check gave a verdict (found by the tick about seven minutes later) | the same, reason `interrupted` | the same |

The draft stays `sent` in every row: the press happened, and nothing is sent again by itself. The call's marker is
`[outbox-delivery ID SINCE]`, so it is opened once; a call that couldn't be opened is opened by the next tick. The
human's `landed` records `delivery {verified: true, source: human}`. `not landed` settles the spent approval as not
sent and reopens the draft the way a `not sent` answer does (a new send revision, no card), so the old `send N` can't
send it and a new card and `send N` can. The tick applies a pick made in DECIDE; `fleet outbox delivery-answer ID
landed|not-landed` records it from DECIDE or the human's shell, and is refused for anyone else and for a send that
isn't unverified.

`fleet outbox check-delivery ID [--json]` and the fleet-mesh MCP tool `outbox_verify {id}` run the check again for a
draft OUTBOX sent with a check. A verified read upgrades an unverified record and tells DECIDE to close the open call
as overtaken; nothing downgrades a verified record (a later miss is logged as `delivery-recheck`). Log events:
`delivery-verified`, `delivery-unverified`, `delivery-recheck`, `delivery-landed`, `delivery-not-landed`.

## Privacy

Bodies stay in `$FLEET_STATE/outbox/bodies/<id>.md` (mode 600, dir 700). The ledger,
`log.jsonl` and `approvals.jsonl` hold ids, chats, topics, states, hashes, message ids and the human's approval words,
never message text; the adapter's error output is not logged either, because it may quote the body.

## Adapter

`outbox.json` (`$FLEET_OUTBOX_CONFIG`, else `${FLEET_CONFIG_DIR:-~/.config/fleet}/outbox.json`):

```json
{"adapter": {"format": "fleet" | "whosaid", "list": [argv], "show": [argv, "{id}"], "stage": [argv, "{id}", "{stage_file}"],
             "replace": [argv, "{id}"], "reconcile": [argv],
             "posted": [argv, "{thread}", "{since}", "{body_file}"], "arrived": [argv, "{thread}", "{since}", "{body_file}"]},
 "send": {"enabled": false, "snapshot": true, "command": [argv, "{id}", "{approval}", "{approval_file}"],
          "apps": ["teams"], "not_delivered_exit": []},
 "replies": {"teams": {"command": [argv, "{thread}", "{since}"], "format": "fleet" | "whosaid", "status": [argv], "max_age": 120}},
 "switches": {"teams": false, "messages": false, "jira": false}, "copy": {"command": [argv, "{body_file}"]},
 "jira": {"api": "https://jira.example.com", "auth": {"type": "basic", "user": "me@example.com", "token": "keychain:NAME"}}}
```

A send needs the app's switch, `send.enabled` and the app in `send.apps` or `send.builtin`. Without all three the draft is copied by hand.

### Jira comments (#709)

With `"jira"` in `send.builtin`, `switches.jira` and `send.enabled` on, a draft added with `--app jira --thread ABC-12` (or `--app jira --chat
jira:ABC-12` and no thread, #978) goes out as one comment on issue ABC-12, on the human's own `send N` for its card, like a Teams or Messages draft. Off by default.

- **Host per fleet.** `jira.api` is the origin (no path): https, or plain http to this machine only. The card binds
  `<api>/browse/<KEY>` and says `Goes to: Jira issue KEY on HOST`; another host needs a new card.
- **Gateway for scoped tokens.** A scoped Cloud API token answers only on the Atlassian API gateway
  (`https://api.atlassian.com/ex/jira/<cloud id>`), never on the site, so the site's own address gets a 401. Set
  `jira.gateway` to exactly that base (the same path on this machine works too, for tests): every request of the sender
  (the post, its read-back, the reply check, `sent N`'s read) goes there with the path prefix, while `jira.api` stays the
  site the card names. The card binds the gateway too (`via`), so setting or changing it needs a new card. With no
  `jira.gateway` nothing changes.
- **The gateway is the card's site.** The gateway's address holds a cloud id, not a site name, so the sender first asks the
  site itself: `<jira.api>/_edge/tenant_info`, Atlassian's documented lookup, with no token. Only when that id is the
  gateway's is the token resolved. Another id, or no answer, sends nothing: the draft goes by copy and the card says why.
  The check runs at the card, at the approval, at `send N` and in the sender, and every read with the token has it too.
- **Dry run.** `fleet outbox jira-check ID [--probe] [--json]` runs the sender's own settings, refusal and mention checks
  on one draft and prints the endpoint, the card's address, the gateway and the mention nodes it would post, and
  `would-post` or `would-refuse` with the reason (exit 0 or 3). It posts nothing and prints no draft text. A lane checks
  its own drafts only, like the other reads. Only `--probe`, which only OUTBOX may run, resolves the token, for one
  read-only GET of `/rest/api/2/myself` through the same base (`ok`, or the reason code).
- **Token from AUTH.** `jira.auth.token` is a `keychain:` or `cmd:` reference, which AUTH fills; `env:` is refused, so the
  token is never in an environment. `lib/fleet_jira_send.py` resolves it in its own process from the reference's stdout and
  puts it only in the Authorization header (`basic` with `user`, for Jira Cloud's API tokens; `bearer` for a personal access
  token). When it doesn't resolve, or Jira answers 401, nothing was sent and OUTBOX files one `fleet auth ask`.
- **One issue.** The key comes from the thread, else from a To that is exactly `jira:KEY`; a label that only mentions a key
  names no issue. When the two name different issues, nothing is written and no card is shown: the refusal names both.
- **Once.** One `POST /rest/api/2/issue/KEY/comment`, no redirect, no proxy, no retry, guarded per snapshot like the
  Messages sender. Nothing written yet, or a complete 4xx: not sent, with a fixed reason, and the approval keeps its one
  retry as for Teams. Written and no comment id back (timeout, reset, 3xx, 5xx): delivery unclear, never retried, and
  DECIDE asks whether it arrived.
- **Format.** The Markdown of the draft becomes Jira wiki markup: links stay links, bold, italic, code, fences, lists,
  headings and quotes carry over, and every other markup character is escaped, so the comment can't mention or link
  anything the approved text didn't.
- **Other senders (#724).** `jira.sender` is `"rest"` (above, the default), `"mcp"` or `{"command": [...], "readback":
  [...]}`. The sender is part of the settings the card binds, so changing it voids every approval. A python process can't
  call an MCP tool, so with `"mcp"` the post is split in three: `send` checks the snapshot and writes one post ticket
  (the approved text and its hash), leaving the draft unclear; OUTBOX gets the text once from `jira-body`, posts it with the
  Atlassian MCP add-comment tool with no comment id (so it can only add), and `jira-posted` records it sent, or sent and flagged
  `sent-unverified` when the read-back doesn't prove the same words and links. With a `replies.jira` command that prints each
  comment's `text`, the kit reads the comment back itself; without one, the desk reads it with the MCP and passes the file. A failed MCP call is
  recorded with `--no-comment` and DECIDE asks whether it arrived; nothing is posted twice. The command form runs a command
  of the box's own with only the snapshot path and issue key as arguments, then its read-back command, with the same
  verdicts. The MCP path needs a Claude OUTBOX with the Atlassian MCP; a Codex OUTBOX loads no MCP but fleet, so use the
  command form there. The live MCP round trip is not covered by the kit's tests, which stand in for the desk.
- **What a read-back may look like (#980).** Markdown, wiki markup, plain text, HTML, ADF, or the REST comment around one. The
  words and the links have to be the same, in order. Only markup a Jira round trip changes is set aside: a bare link written
  twice (`[url|url]`, `|smart-link`) or shown as a card, list numbers and a fence's language dropped, HTML tags and entities,
  an issue key made a link to itself. Plain text that leaves out a labelled link's address is unverified and says so, since the
  link can't be checked; JSON or HTML that can't be parsed says that, not that the text differs.
  Add-only is enforced, not just asked: OUTBOX's role guard runs on the Atlassian comment tool and denies `addOrEditJiraIssueComment` whenever its input names a comment id, at any depth. The read-back goes to `jira-posted` through a file or stdin, never in the command text. Caveats: the live MCP round trip is unproven until the first real send (the tests stand in for the desk, and the comment id and read-back are what the desk reports); a Codex OUTBOX loads no Atlassian MCP and is not allowed the two new verbs, so it uses the command form; and only OUTBOX may run `jira-body` and `jira-posted` (the send-role check refuses every other desk; the other roles' guard files don't list them).

### Email in Outlook on the web (#944)

With `"outlook"` in `send.builtin`, `switches.outlook` and `send.enabled` on, a draft added with
`--app outlook --thread pat@example.com,lee@example.com --topic "Subject"` is an email. Off by default: with the switch or
the builtin off, `stage` opens nothing and the way out is a copy.

- **The card.** It names the recipients (`Thread:`), the subject (`Subject:`) and `Goes to: an email to N people`. The
  subject, the recipients, the configured host and the staged tab are all part of what `send N` approves, so changing any
  of them needs a new card. Other apps' fingerprints don't carry a subject, so their approvals are unchanged.
- **Stage, in the kit's own tab.** `fleet outbox stage ID` opens a new compose box in the human's everyday CDP browser
  through cdp-toolkit (`new_page`, not focused, labelled `outbox-ID`), and refuses a tab without cdp-toolkit's origin
  record. It waits for the box, types the body into it, then reads the box back: the recipients (the addresses in the To
  well; display names never count), the subject and the body must all match the draft, or the stage is refused and the
  ledger stays verified. A new box that isn't empty (a signature) is refused before anything is typed. `--replace` closes
  the earlier agent tab and stages in a new one, so a box someone may be typing in is never cleared.
- **Send.** On the human's own `send N`, OUTBOX runs `lib/fleet_outlook_web.py` with the spent approval's snapshot. It
  checks the receipt like the Messages sender, checks the staged tab is still an agent's on the configured host, reads the
  box back and compares it again, then presses Send once and waits for the compose box to close. Anything wrong before the
  press is "not sent" with a fixed reason and the approval keeps its retry. A box that stays open, or an error after the
  press, is delivery-unclear and DECIDE asks.
- **What the kit can see.** It never reads the mailbox. A closed compose box is recorded as sent and flagged
  `sent-unverified`, and the card says the reply check is unchecked. No attachments.
- **Privacy.** Every browser call goes through `fleet_browse.private_cdp_json` (MCP over stdio): no address, subject or
  text is in any argv, and the sender's output carries only fixed reason codes.
- **Settings.** `outlook.host` is the Outlook on the web origin (`https://outlook.office.com`, the default;
  `outlook.office365.com`, `outlook.cloud.microsoft` or `outlook.live.com`; plain http only on loopback, for tests).
  `outlook.compose_path` (default `/mail/deeplink/compose`) and `outlook.selectors` (`to`, `subject`, `body`, `send`,
  each a CSS selector) override the defaults if Outlook's page changes.

### Email through Gmail (#1003)

The kit can send an email through the human's own Gmail account: at most one request to send per `send N`, and `sent` only once
that same email is found in Sent. Off by default. A draft for it names everything the email will carry:

    fleet outbox add ID --app email --account me@example.com --to pat@example.com --to lee@example.com \
      --cc kim@example.com --chat "pat@example.com, lee@example.com" --topic "Subject" --text-file F

A reply also gets `--reply-thread` (the Gmail API's thread id) and `--reply-message` (the Message-ID of the email it
answers). Its subject must be the thread's own (`Re: ...`), or Gmail puts it in another thread and the send ends unclear.

- **What a draft can hold.** Plain addresses only: no display names, no letters outside ASCII, none twice, at most 50. The
  subject is one line with no hidden characters. The text is plain text. `--bcc`, attachments, mentions and `--join` are
  refused by `add`, before there is a card. Giving any address option again replaces the whole address part. `--chat` must
  be the To addresses. An `--app email` draft without `--account` and `--to` is text to copy, as it always was.
- **The card.** `From`, `To`, `Cc`, `Reply`, `Subject` and the text, all in full, the same in DECIDE and the info pane.
  Each is part of what `send N` approves, together with the account in outbox.json, so a change of any needs a new card.
- **Off.** Unless `email` is in `send.builtin`, `switches.email` is true and `send.enabled` is true, nothing starts, no
  token is read, and copying works as before. `fleet decisions queue input` refuses `send N` for such a card, says why and
  names `fleet outbox copy ID`; nothing is recorded. `switches.email` alone, or `email` in `send.apps`, does nothing.
- **Send.** OUTBOX runs `lib/fleet_gmail_send.py` with the spent approval's snapshot. It checks the approval and
  outbox.json again, and asks Gmail whose mailbox the token opens: another account than the card's sends nothing. Then it
  posts the email once. It follows no redirect, uses no proxy from the environment and always checks the certificate.
- **Proof.** It looks up that one message, by the id Gmail answered with, or by its own Message-ID when the answer was
  lost. `sent` needs the Sent label and the same account, To, Cc, subject and thread, and no Bcc. It lists and searches no
  other mail, and never guesses by subject or time.
- **Not sent or unclear.** "Not sent" only when no byte of the request had left, or Gmail refused it with a complete error
  answer (400, 401, 403, 404, 429). Everything else that isn't found in Sent is delivery-unclear: a lost or odd answer, a
  timeout, a redirect, a 5xx. The kit never sends it again by itself; DECIDE asks. An approval asks Gmail to send once:
  after a refusal the draft needs a new card. The one retry other apps have counts here only when Gmail was never asked,
  for example because the token didn't resolve.
- **Expired sign-in.** A token that doesn't resolve or that Gmail refuses sends nothing and asks AUTH.
- **Privacy.** Addresses, subject, text and token are never in the sender's argv, the outbox log or an error (whoever runs
  `fleet outbox add` gives it the addresses as options), and no answer of Gmail's is
  shown. The token is read from its command's stdout and stays in the sender's memory.

To turn it on, in outbox.json:

    "send": {"enabled": true, "builtin": ["email"], ...},
    "switches": {"email": true, ...},
    "email": {"account": "me@example.com", "auth": {"token": "cmd:/path/to/print-gmail-access-token"}}

`email.auth.token` is a `cmd:` or `keychain:` reference; the command prints a short-lived OAuth access token on its first
line. The narrowest scopes are `gmail.send` and `gmail.metadata`. With these the token can send any email as that account
and read the headers and labels of all its mail, never a text. Google refuses the search by Message-ID to `gmail.metadata`,
so a send whose answer was lost then stays unclear; `gmail.readonly` in its place settles those
too, unless Gmail gave the email another Message-ID, but it can read all mail.

`stage ID` on a draft that is already staged runs nothing and exits 1 ("already staged"). `stage ID --replace` runs
`adapter.replace` to put it back in its chat (whosaid format default: `adapter.stage` plus `--replace`; `replace` needs
`stage`); on a draft that isn't staged `--replace` runs the plain stage command. With the whosaid format a stage counts
only when whosaid prints `ID: staged in ...`; its `ID: skip, why` line, or no line, is exit 1 with the state left alone.

`format: fleet` reads `{"messages": [{id, chat, topic, state, sha, line, messageId, replied}], "compose": [{chat, sha,
line}]}`; `format: whosaid` reads `whosaid drafts list --json` (`to` is the chat, `content_hash`/`staged_hash`, a
`sent_message.mid`). `adapter.show` (default with this format: `whosaid drafts show ID --json`) reads the latest verified or
staged text, attachment paths, mentions, destination and opaque content hash. A missing thread must be set in
whosaid before preview. When both apps have the same ID, sync still tracks whosaid's current state and flags.
For automated preview, approval or send, use a whosaid ID that the local ledger does not already own. The live
whosaid draft must be staged before dispatch. The send receipt distinguishes its opaque hash from the body SHA-256.
The example whosaid configurations ship with `send.enabled: false` and every switch off; see "Sending Teams
through whosaid" for turning one on. A send adapter needs to consume the receipt snapshot or enforce equality of its
payload and routing under its own lock. Without an outbox config, fleet uses the local
ledger and leaves sending off.

## Tests

`test/test_outbox_role_trust.sh` runs real commands from rostered desk and worker processes and from detached
shells. It also exercises tmux pane identity, misleading environment variables and failure to resolve ancestry.
`test/test_outbox.sh` and its parts (`test/test_outbox_send.sh`, `_regress`, `_review`, `_desks`) use a fake snapshot adapter
to cover preview masking, edit invalidation, disabled configuration, concurrent execution, restart, replay and
ambiguous results. Fake adapters write local files only.

The caller check constrains ordinary fleet command use. The same OS user can modify trusted local state and
configuration, including the roster and executable adapters. Keep these files private.
