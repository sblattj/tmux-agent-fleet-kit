# When an unsent draft needs a fresh look (`fleet outbox refresh`, issue #557)

A draft in OUTBOX can go stale while it waits: the PR it talks about gets a new push, CI goes red, a review thread
opens, a ticket moves, a DECIDE call it mentions gets answered, or a draft it depends on is sent or dropped. The 4-hour
reminder (`fleet tick`) only says a draft is old. The refresh engine says a draft is *wrong*, and only then asks its
owner to look again.

It works in two stages:

1. **The cheap ref check** (this engine, no model call). Each claim in a draft names what it cites. The engine reads
   each cited thing with a short command (`gh pr view`, a GraphQL query, a ledger read) and keeps a fingerprint (a hash of
   the output). Nothing moved: nothing happens.
2. **The full re-check** (the dispatcher, `lib/fleet_outbox_dispatch.py`). Something moved: the draft's owner lane is
   asked to look again (OUTBOX if that lane is gone). An approved or staged draft is never rewritten, only marked stale.

S-T: a fingerprint is a short hash of "what the PR looked like last time". If the hash is the same, nobody needs to
spend a model call re-reading the draft.

## Claims

A lane that adds a draft can tell the engine what the draft rests on:

```sh
fleet outbox refresh claims ID --file claims.json      # or --file - for stdin
fleet outbox refresh claims ID --show                  # a lane: its own drafts only (#999)
```

`claims.json` is a list:

```json
[
  {"id": "c1", "text": "PR 12 is green and ready",   "cites": [{"kind": "pr-ci", "ref": "owner/repo#12"}]},
  {"id": "c2", "text": "the fix is in abc1234",       "cites": [{"kind": "commit", "ref": "owner/repo@abc1234"}]},
  {"id": "c3", "text": "send after the intro note",   "cites": [{"kind": "draft", "ref": "intro-note"}]},
  {"id": "c4", "text": "the team agreed on Tuesday"}
]
```

Kinds and refs:

| kind | ref | how it is read | default TTL |
|---|---|---|---|
| `pr-head` | `owner/repo#N` | `gh pr view`: head sha and state | 30m |
| `pr-ci` | `owner/repo#N` | `gh pr view`: every check's name and result | 30m |
| `pr-state` | `owner/repo#N` | `gh pr view`: state, merged time, draft flag | 30m |
| `pr-threads` | `owner/repo#N` | GraphQL: each review thread resolved or not, comment count | 1h |
| `ticket` | any id | a checker you set (none by default: the ref is unknown, see below) | 4h |
| `decision` | a DECIDE call id | its status and revision, every pass | none (read every pass) |
| `draft` | another draft id | its ledger state (and what it merged into), every pass | none (read every pass) |
| `commit` | `owner/repo@sha` | never: a commit can't change | none |
| `pr-merged` | `owner/repo#N` | never: a merge can't be undone | none |

Setting claims takes the first fingerprints at once (the baseline, every cite read, whatever `maxRefs` says, within 4 x
`passSeconds`; a cite left over gets its baseline at the first pass). Setting them again keeps the fingerprints of cites
that are still there, and the draft's override; a kept cite that moved since its old fingerprint is reported to the owner
like any move. A ref never starts with `-` (it goes into a checker's argv).

Claims for a draft that was merged into another go to the draft it merged into, beside that draft's own claims, with
their ids prefixed by the old id (`d2.c1`). Setting them again for the same old id replaces only those.

A claim with no cite is **unsourced**. Nothing can say when it went wrong, so it gets the shortest TTL and, when that
runs out, the owner is asked to look again (`expired-no-source`). Unanswered, that backs off on its own count (the same
`backoff` settings), also when an unknown ref next to it keeps the draft's timer at the plain TTL, so it never nags every
30 minutes forever. The owner's re-check restarts that wait; new text starts its backoff over. An unsourced expiry asks
for a look but doesn't void an approval: it never stops a send on its own (a moved ref does).

## TTL: when the timer looks again

- A claim's TTL is the shortest TTL among its cites. An unsourced claim gets `unsourced` (default: the shortest TTL
  in the table).
- A **draft's TTL is the shortest claim TTL**. A draft whose claims are all fixed facts or local refs has no timer.
- `fleet outbox refresh plan` names the claim and cite that set it: `TTL 30m from claim c1 cite pr-ci owner/repo#12 (pr-ci TTL)`.

The timer is the backstop. Events come first.

## Backoff

After `after` checks in a row with nothing moved, each wait is multiplied by `factor`, up to `cap` (never below the
plain TTL). With the defaults (3, 2, 24h) a 30-minute draft waits 30m, 30m, 30m, 1h, 2h, 4h ... 24h.

- A real move starts over at the plain TTL.
- The owner's `fleet outbox recheck ID` (nothing changed) restarts the timer from that moment but keeps the backoff.
- New text for the draft (a new version) starts the backoff over: the old claims were set for older text, and `plan`
  says so.
- A ref that can't be read (gh signed out, a timeout, no checker) is **unknown**. It never counts as moved and never
  counts as unchanged, so it can't push a draft into backoff. It is tried again after the plain TTL.

## Events

```sh
fleet outbox refresh event KIND REF [--no-check] [--json]
```

| event | marks cites of kind |
|---|---|
| `pr-push` | pr-head, pr-ci, pr-threads, pr-state |
| `pr-merge` | pr-head, pr-state, pr-ci |
| `ticket` | ticket |
| `decision-answered` | decision |
| `draft-sent`, `draft-dropped` | draft |

Every draft that cites REF with one of those kinds is checked at once (not just put in front of the queue); other
drafts wait for their timer. `--no-check` only marks them, for the next pass. An event on a ref nobody can read (a
ticket with no checker) is itself the news: the draft goes to the full re-check with reason `event`, and its `now` is the
event's time, so a second event after the owner answered the first is news again.

Local refs need no event: a dependency draft that was sent or dropped, or a DECIDE call that was answered, is seen on the
next pass because those are read every pass.

The PR poller (`fleet pr-poller`, for the PRs it follows) sends `pr-push` when it sees a new head and `pr-merge` when
it sees the merge. It appends one JSON line `{event, ref, at}` to `$FLEET_STATE/outbox/refresh-events.jsonl` (only when
the box has an outbox), before it saves its own checkpoint. The next pass renames the file, marks the events in
`refresh.json`, and removes the file only after that save; a pass stopped before then leaves the file for the next one.
A pass reads at most the last 1000 lines and says how many older ones it dropped (the timer covers them). A PR the poller doesn't follow needs a hook of your
own (CI, a webhook relay) that calls `fleet outbox refresh event`; the gh timer covers the rest.

## Running it

- `fleet tick` runs it (inside `fleet outbox tick`). It skips a pass while another one runs, and prints
  `REFRESH ID needs a full re-check (N moved)` for each draft it hands on.
- `fleet outbox refresh check [ID...] [--force] [--json]` runs one pass now. `--force` reads every cite, timer or not.
- At most `maxRefs` external refs and `passSeconds` (default 30) of checker time go into one pass (`fleet tick` gives
  the whole outbox tick 60 s); the rest are `deferred` to the next pass, which reads them first. Drafts are taken most
  overdue first. A ref two claims cite is read once and both claims move. Each read gets `timeout` or the time left,
  whichever is less; a checker that runs out, or a pass that is stopped, takes the checker's whole process group with it
  (a wrapper's real `gh` too).
- The pass saves after each draft, so a pass killed part way keeps what it read and queued, and the next pass goes on
  from there.
- Every pass hands its moved drafts to the dispatcher (an empty list when nothing moved). A draft handed on is not handed
  on again for the same move. If the dispatcher fails, fails on that row, or skips it because the draft is being sent,
  the row is kept and handed on next pass. A newer move on a draft whose row is still queued is merged into that row.
  A queued row for a draft that was sent or dropped meanwhile is let go.
- Drafts that are sent, dropped or gone leave the refresh state. A draft merged into another moves its claims to that
  draft.

## Before the send card (#739)

A draft to a person is written after the steps it cites have landed, and read again against them before the human sees
its send card. The timer alone leaves a gap: a draft can reach the card between two passes, or before a cite it rests
on exists at all. So `fleet outbox preview ID --card` first runs one forced pass for that draft (`refresh check ID
--force`, with every one of its refs read in the pass, not the tick's `maxRefs`), and with `send.recheck_before_card`
at `block` (the default) it prints `HOLD ID: <why>` lines, then a `HOLD ID: no send card ...` summary last, gives out
no number and exits 3 when:

- a cite moved since the draft was written (the move goes to the dispatcher as on any pass: the owner is asked to look
  again and a verified or staged draft turns stale, so its next card is refused until the owner answered and it was
  verified again);
- a cite can't be read: its checker exits nonzero, as it should when the cited comment, status or reply doesn't exist
  yet, or no checker reads its kind;
- the pass could not run (another refresh held the lock for 5 s), could not check the draft (a bad override), or ran out
  of `passSeconds` before its last ref (`not read in time`);
- a move from an earlier pass was not handed to the owner yet (the dispatcher failed and the row is still queued).

An unsourced claim's expiry never holds the card. A draft with no claims has nothing to read and is never held, so the
lane that adds a draft sets its claims (`fleet outbox refresh claims ID --file claims.json`) with a cite for every PR
head, review thread and ticket status the text rests on. A draft whose delivery is unclear still gets its card.

`send.recheck_before_card` in `outbox.json`: `block` (default), `warn` (the card is shown and each reason goes to stderr
as `WARN ID: <why>`; a real move still makes a ready draft stale through the dispatcher, so its card is refused like
any stale draft's), or `off` (no pass, the card as before). Any other value is refused when the config loads.

Cost: the card now waits for the pass, up to 5 s for the lock plus `passSeconds` of checker time plus the dispatch of
the whole queue (which can message and reopen other drafts' owners, as a tick does). The info pane gives the card 30 s;
a card stopped part way keeps what the pass saved. A desk whose shell can't reach the git host (a sandbox with no
network) reads every external cite as unreadable and holds every cited draft: set `warn` or `off` there.

## Dry run: `fleet outbox refresh plan`

```
d1 (drafted): next check in 25m
  TTL 30m from claim c1 cite pr-head owner/repo#12 (pr-head TTL)
  read every pass: draft intro-note
intro-note: untracked (no claims; the 4h reminder covers it)
```

Each line says why: the TTL source, backoff (`backed off to 1h after 4 unchanged checks (cap 86400s)`), unknown refs, refs read every pass,
pending events (`due now: event pr-push owner/repo#12`), claims set for older text, and an override. `--json` gives
the same per draft: `ttl`, `effectiveTtl`, `claim`, `cite`, `unchanged`, `nextAt`, `next`, `why`, plus `untracked`.
`plan` reads nothing outside the box and changes nothing (on a box with no claims it doesn't even create the lock file).

## Settings

Defaults live in `$FLEET_STATE/outbox/refresh-defaults.json` (no file: the built-in defaults). Every key is optional
and laid over the built-ins; an unknown key or kind is refused, named in `plan`, and the built-ins are used until it
is fixed. A full example: [`outbox-refresh.example.json`](outbox-refresh.example.json).

- `ttl`: kind -> seconds, or `null` for no timer.
- `unsourced`: seconds for a claim with no cite (`null`: the shortest TTL).
- `backoff`: `after`, `factor`, `cap`.
- `timeout` (one checker), `maxRefs` (external reads per pass), `passSeconds` (checker time per pass).
- `checkers`: kind -> argv, or `null`. `{ref}`, `{repo}`, `{owner}`, `{name}`, `{number}` are filled in from the ref.
  The output (stdout) is the fingerprint; a nonzero exit or a timeout makes the ref unknown. A checker runs with no
  shell.

Per draft:

```sh
fleet outbox refresh override ID --ttl 600            # this draft looks again every 10m, whatever its claims say
fleet outbox refresh override ID --cap 7200           # its backoff stops at 2h
fleet outbox refresh override ID --json-file f.json   # any of the keys above, for this draft only
fleet outbox refresh override ID --clear
```

## State

`$FLEET_STATE/outbox/refresh.json` (written under `outbox/.refresh.lock`, never while the ledger lock is held):
`{version, drafts: {ID: {claims, fp, unchanged, lastCheck, next, unknown, events, marker, override, setFor, setAt,
lastRecheck, noSource: {at, count}}}, queue}`. Fingerprints are hashes; no draft text is stored here.

The dispatcher reports back through `fleet_outbox_refresh.rechecked(ID, how)`, called inside the ledger lock: it waits
at most 2 seconds for the refresh lock, never takes the ledger lock and never raises. `how` `updated` (new text) starts
the backoff over; anything else only restarts the timer.
