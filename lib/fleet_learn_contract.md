# fleet learn contract (phase 3)

The LEARN ledger's on-disk layout, row schemas, `snapshot()` shape and the Python API other lanes call.
Source: docs/design/four-desks.md 4.1 to 4.5. Owner: the phase 3 lane (`lib/fleet_learn*.py`, `bin/fleet-learn`).
Python 3.9+ stdlib only. Everything lives under `$FLEET_STATE/learn/`; no other module writes there directly.
Other lanes call the API below (import `fleet_learn` from `lib/`) or the CLI; they never append to these files.

## Files (4.5)

```
$FLEET_STATE/learn/
  ledger.jsonl    append-only rows (below); a later row with the same lid supersedes the earlier one
  cards.jsonl     quiz cards with schedule, rewritten atomically; lines that are not JSON objects are kept as they are
  reviews.jsonl   append-only review results: the record
  proof.json      derived cache per lid; rebuildable from reviews.jsonl + ledger + cards (rebuild_proof())
  manual.jsonl    append-only record of the human's manual card requests {at, skey, stack: manual|auto|dropped, row};
                  kept by rebuild (Q78), which re-marks the rows the sources bring back and re-adds the others
  drops.jsonl     append-only tombstones of `drop` {at, skey, lid, reason}, never the quote; kept by rebuild, which
                  drops again every row the sources bring back under a tombstoned skey (a drop survives a rebuild)
  adds.jsonl      append-only record of auto rows added by hand {at, skey, row} (`fleet learn add` without --manual,
                  DECIDE's learn this, a row moved from the manual stack to auto; a confirm appends the confirmed
                  version); kept by rebuild, which re-adds each row the sources did not bring back (same skey, or a
                  type:ref sync just derived) unless a newer drops.jsonl tombstone wins (issue #235).
                  `fleet learn keep-adds [--dry-run]` backfills it from a ledger made before the fix
  sourced.jsonl   append-only record of every event LEARN turned into a row through its own source poll {at, eid,
                  event}; kept by rebuild, which feeds the events the full poll did not return back through
                  add_learn_item, after fleet_learn_sources.recheck: a source no longer configured or a WATCH drop
                  filter that now matches keeps it out. A feed serves a bounded window (the github events API: 300
                  events) and a full poll starts from empty cursors, so without it a rebuild lost them (issue #243)
  edits.jsonl     append-only record of curate (what, why, partOf, title), bump (priority, priorityUntil) and hand confirm
                  (confirmedBy, by) {at, skey, op, ...}; kept by rebuild, which re-applies them oldest first to the
                  live row with that skey after the drops, so the latest wins and a dropped row stays as it is
                  (issue #243). keep-adds backfills it and sourced.jsonl too
  ids.jsonl       append-only id registry {kind: lid|cid, key, id, at} (key = the row's skey or the card's ckey; a
                  line with no key, `fleet learn ids --reserve`, only raises the high-water mark). A new row or card
                  takes the oldest id registered for its key that nothing current uses, else max(every id ever
                  issued) + 1, so a number is never reused. Kept by rebuild, which first seeds it from the old ledger
                  and cards: every surviving row keeps its lid and card its cid (issue #252)
  zoom.jsonl      append-only subject map and replaced rows (#394) {at, op: subject|subject-remove, name, match, about}
                  and {at, op: replace|replace-undo, skey, with}; keyed by skey, the latest record wins, kept by
                  rebuild. Read and written by lib/fleet_learn_zoom.py only
  outcomes.jsonl  append-only results of the optional learn.json outcomeSummary command {key, members, answer, cited,
                  dropped, at} (key = the work item's key, members = a hash of its rows' skeys, cited = the skeys of
                  the rows whose quotes back the kept lines, dropped = lines no member quote backs); kept by rebuild,
                  so a summary is asked for once per item and member set (issue #303)
  cursors.json    sync cursors {"watch-events": <lines read>, "goals": {lane: "achieved"}}; decisions-log.jsonl is
                  re-read whole each sync (small; idempotent by source ref, so the latest answer per id wins)
  learn.json      optional config {"scheduler": "fsrs"|"fixed" (default fsrs), "cardFormats": [...], "firstDueHours": 24, "learn": {"minScore": 1}, "fsrs": {...},
                  "cardLevel": "outcome"|"detail"|"both" (default outcome, #303), "outcomeSummary": {"run": CMD, ...},
                  "newPerDay": 5 (new auto rows taught per local day, #394)}
  turns.jsonl     prompts LEARN's Claude session received (#275), from the roles/learn.claude.json UserPromptSubmit hook
                  (lib/fleet_learn_turns.py): {"at", "session", "text", "human": bool, "why"}
  export/         default target of export(): one markdown file per topic
  .lock           flock for id allocation and rewrites
```

Every write resolves (realpath) inside `learn/`; a path that escapes, for example a symlinked `ledger.jsonl`, is
refused with `Refused`. `export(to=DIR)` is the one exception: the human may export anywhere; under
`FLEET_ROLE=learn` the target must also sit inside `learn/`.

## Ledger row (4.1)

```json
{"lid": "L42", "at": "2026-11-20T11:00:00Z", "kind": "decision",
 "origin": "fleet", "status": "confirmed",
 "title": "Retries cap at 3 with jittered backoff",
 "what": "Upload retries stop after 3 tries, 1 s to 8 s jittered.",
 "why": "A fourth try never succeeded in the logs; the cap keeps the queue short.",
 "source": {"type": "decisions-log", "ref": "Q12", "path": "$FLEET_STATE/decisions-log.jsonl", "line": 7},
 "quote": "a: cap at 3, jittered",
 "links": [{"type": "pr", "ref": "acme/widget#7", "eid": "github:acme/widget:7:merged"}],
 "tags": ["widget", "reliability"], "topic": "widget", "supersedes": null,
 "by": "sync", "confirmedBy": null}
```

| field | rule |
|---|---|
| `lid` | `L<n>`, allocated by the API under `.lock`; callers never choose it |
| `kind` | `decision`, `change`, `closed`, `doc`, `done` (a lane's goal-file `done[]` line; the old kind `lesson` is refused, Q694) |
| `origin` | `fleet` or `outside`; required, never inferred |
| `status` | `confirmed`, `heard`, `superseded`, `dropped`. `heard` = unconfirmed (a `decided-on-call` row); it becomes `confirmed` only through `confirm()` with a source other than its own, or a sync where a desk answer quotes it |
| `source` | object, `type` and `ref` required. Types in use: `decisions-log`, `watch`, `goal`, `route-done`, `decide-learn-this`, `manual`. Rows from `decisions-log`, `goal` and `route-done` with no `title` pass `recordable()` in `add`: fleet plumbing (lane lifecycle, desk or kit setup, routing, launch or park, tooling) and answerless lines (bare option letters, step names) are not added. Whether a ledger row is taught is `teachable()` (below). `learn: teach` / `learn: skip` in the line, or `"learn"` in the lane's goal file, overrides |
| `quote` | required, non-empty, verbatim from the source. Every grade is computed against it |
| `topic` | grouping key (same PR, call or lane share one); defaults to the first tag, else the source ref |
| `supersedes` | lid of the row this one replaces (a newer answer to the same call), or null |
| `by` | who wrote it: `sync`, `manual`, `decide`, `watch`, `route` |
| `confirmedBy` | `{source, quote}` when a heard row was confirmed |
| `stack` | `auto` (sync, sources, rebuild, a plain `add`) or `manual` (a card the human asked for: `add --manual`, `stack --manual`). Missing = `auto`. Confirmed manual rows are always taught |
| `teach` | the pick (#396): `decide`, `own`, `pay`, `explain` or `yes` = taught, `no` = history, `lane` = the lane's goal file says `"learn": "teach"` (set by sync). Missing = the rule decides. Set by `add --teach` (kept in adds.jsonl) and `curate --teach` (edits.jsonl) |
| `stackAt` | manual rows only: when the human asked for it (the request time that orders the manual stack) |
| `priority` | integer serve priority inside the row's stack (`add --priority N`, `bump`). Missing = 0; stored only when non-zero |
| `priorityUntil` | optional ISO-8601 UTC time; at or after it the row serves as priority 0 again |
| `bumpedAt` | when the last `bump` wrote this row version (a bump keeps the row's `at` and `by`) |

## Two stacks (manual ahead of auto)

Lessons (`lessons()`, a bare `lesson`, a bare `session`) and `due()` serve in this order: every manual row first,
grouped by topic, the topic with the newest `stackAt` first (the batch just asked for goes on top, an unshift), rows
in lid order inside it; then auto rows that share a topic or a work subject with a manual row (the topic signal);
then every other auto row, oldest first (lessons) or oldest due first (due). A topic with rows on both stacks is
listed once per stack, so the manual batch is taught on its own. Moving a row to manual again re-stamps `stackAt`.

Priority (issue #106) sorts inside each stack, ahead of the order above: a higher effective priority (`priority_of()`:
`priority`, or 0 once `priorityUntil` has passed) serves first, so a bumped auto row moves ahead of other auto rows but
never ahead of a manual row. With every priority 0 the order is exactly the one above. `bump()` writes a new version of
the row to the ledger (a history row, like confirm and drop), never an edit of `cards.jsonl`; like `curate`, a rebuild
keeps it through `edits.jsonl` (issue #243).

Focus (issue #106): `due()`, the quiz and `export()` take `topic`, `tags`, `lids` and `cids`: AND across kinds, OR
within one (tags match case-insensitively; a cid selects its row for export). `include_not_due` (due and quiz) also
serves focused cards that are not due yet; the review still schedules them, and teach-first still holds.

Manual cards guide auto ones. `examples()` (`fleet learn examples`) lists the manual stack as few-shot examples
(prompt and quote), newest request first, for LEARN to title new auto rows the way the human asks. learn.json
`"autoPrompt": {"run": CMD, "timeoutSec": 10, "max": 10, "examples": 12, "maxTokens": 120}` (off by default, and off
while the manual stack is empty) runs CMD once per new untitled auto row, outside the lock, killed at `timeoutSec`:
stdin `{"row": {kind, quote, topic, what, why}, "examples": [...], "maxTokens": N}`, stdout one question. The first
line that ends in `?`, is 12 to 160 characters and names neither the source ref nor the lane becomes the card's
prompt (kept as `genPrompt` on the card); anything else leaves the template prompt. A human `--title` always wins.

## Card (4.3), `cards.jsonl`

```json
{"cid": "C88", "lid": "L42", "format": "recall|short|choice|source|explain|apply",
 "prompt": "...", "answer": "...", "options": ["...", "..."],
 "grounding": {"quote": "a: cap at 3, jittered", "source": "Q12"},
 "sched": {"due": "2026-11-23T09:00:00Z", "reps": 1, "lapses": 0, "lastReview": "2026-11-22T09:00:00Z",
           "fixedStep": 1,
           "state": "review", "step": null, "stability": 2.4, "difficulty": 5.1}}
```

Cards also carry `stack` (`auto`|`manual`, copied from the row and refreshed in place, cid and schedule kept) and,
when an autoPrompt command wrote the question, `genPrompt`.

`sched` keys. Shared: `due`, `reps`, `lapses`, `lastReview` (ISO or null). Phase 3 fixed intervals own
`fixedStep` (index into 1/3/7/21 d). FSRS (phase 5) owns `state` (`learning|review|relearning`), `step` (its
learning step), `stability`, `difficulty`. Each scheduler leaves the other's keys untouched.

Outcome cards (#303): one card of format `outcome` per finished work item, made by `make_cards` whatever
`cardFormats` says. Taught auto rows join into items: a worker lane (route-done, goal and decisions-log
rows; a desk or the human is never an item; a route-done ref `lane@time` keys by the lane), a PR or issue
(`owner/repo#N` watch itemRef), a release (`owner/repo@vX.Y.Z`), a doc path, else the row alone. A row naming a full
`owner/repo#N` joins that item, a release naming `#N` joins its repo's `#N`, and a version exactly one lane names
joins that lane. An item is finished once it has a `done`, `closed`, `change` or `doc` row; one with only decisions
gets no card yet. Card: `prompt` "What did "<title>" deliver?" (the newest finishing row's title that is not a
question, else the item's ref, doc path or lane), `answer` the lead row's short fact (a lane's goal done line first,
then a release, doc, ROUTE note, PR or issue event) plus "Decided: " and the newest decision (#253 pick), `lid` the
lead row, `lids` every member, `keys` every item key the item holds, `skey` "outcome:<key>", `summary` rows|command,
`grounding.rows` the cited rows. The cid stays through rebuilds and merges (registry under any key alias; a review
resolves through `keys`), and a retired outcome card is revived for its item. Dropping or superseding a member
retires the card until the next make_cards refreshes it. An outcome card is self-rated like recall, due once every
cited row was seen (plus `firstDueHours`), in focus when any member is, and one pass counts toward every member's
proof. learn.json `cardLevel`: `outcome` (default) serves outcome cards and the manual stack, `detail` the row
cards, `both` everything. Row cards are never retired by this: they keep their cids, schedules and reviews, so
`detail` brings back the old deck as it was. Optional `outcomeSummary` {"run": CMD, "timeoutSec": 20, "max": 10,
"maxTokens": 200, "allowRewording": false} runs CMD (bounded, outside the lock) for items with no kept summary:
stdin {"item", "rows": [{"id": "R1", "kind", "quote"}], "maxTokens"}, stdout up to 2 lines "R<n>: sentence" (with
allowRewording "R<n>: sentence | quote: X"), each kept only when ground() backs it with row R<n>'s quote; the rest are
dropped and counted (`dropped` on the card).

Switching schedulers (fixed -> FSRS): no bulk migration. A card whose `sched` has no `stability` is treated by
the FSRS scheduler as a new card on its next review (first rating seeds stability and difficulty); its current
`due` stands until then. `reps`, `lapses` and `lastReview` carry over and may inform the seed. Switching back
ignores the FSRS keys and resumes from `fixedStep`.

Formats `explain` and `apply` (phase 5) share the card shape: `answer` is the rubric text from the row's `what`
(explain) or `why` (apply), `grounding.quote` is still the row quote. `make_cards(formats=[...])` or learn.json
`cardFormats` turns them on. `review()` refuses them without a `grade` (under FLEET_ROLE=learn the grade defaults to
LEARN's, `gradedBy: "learn"`).
Default formats (#275): `recall`, `short`, `choice`; `source` is opt-in through `cardFormats`, and live cards in a
format no longer configured are retired. Formats passed to `make_cards(formats=...)` add to the configured ones.
`short` (#275) is made only for a row with a curated `answer` (`curate --answer`, 1 to 80 characters, inside the
quote); it passes when the typed answer holds at least 60% of that answer's content words (`gradedBy: "keywords"`).
A recall card's answer is the curated `answer`, else the quote's first clause (120 characters at most).
First due (#275): a card never rated is due no sooner than `firstDueHours` (default 24) after its row was first seen.
Phase 3 formats: `recall` (self-rated, fixed intervals 1 d / 3 d / 7 d / 21 d), `choice` (1 of 4; distractors are
other ledger rows' text, never invented; fewer than 3 other rows means no choice card), `source` (the answer must
be a verbatim substring of the row's quote or source text). A card whose answer is not grounded in its quote is not
made. Cards for `heard` rows are never made as decided facts; `superseded` and `dropped` rows retire their cards.

## Review (`reviews.jsonl`)

```json
{"cid": "C88", "lid": "L42", "at": "...", "format": "recall", "answer": "...", "grade": "pass|fail",
 "rating": "again|hard|good|easy|null", "gradedBy": "self|exact|verbatim", "latencyMs": 4200, "quoteChecked": true}
```

Generative vs checkable: `recall`, `explain`, `apply` are generative; `choice`, `source`, `short` are checkable.
A review or seen row LEARN records (#275) also keeps `humanWords` and `turnAt`, the logged human turn that backs it. A pass
counts by its `grade` alone; `gradedBy` (`self|exact|verbatim|command`) is recorded, never consulted by the proof
rules. So a self-graded explain back pass (the no-grader fallback, source shown) counts as a generative pass, the
same as a self-rated recall. A `command` grader must already return `grade: fail` when a core item is missing or
any item is wrong; `review()` takes that grade as given.

## proof.json (4.4)

`{"<lid>": {"learned": bool, "firstSeen": iso, "passes": [{"at", "format", "kind": "generative|checkable"}],
"lapsedAt": iso|null, "due": iso|null}}`. Learned = a generative pass (recall good/easy) AND a checkable pass
(choice correct or source verbatim) AND the latest pass at least 24 h after firstSeen AND no lapse since the last
pass. `rebuild_proof()` recomputes it from `reviews.jsonl`; the cached file must equal the rebuild.

## Python API (`lib/fleet_learn.py`)

All functions take an optional `now=` (a `datetime`, UTC) so tests inject the clock. Errors raise `Refused`.

```python
add_item(*, kind, origin, quote, source, title="", what="", why="", status="confirmed",
         links=None, tags=None, topic=None, by="manual", keep=False) -> dict   # the new ledger row;
#                       keep=True records an auto row in adds.jsonl (the CLI add and DECIDE set it; sync never does)
# DECIDE "learn this":  add_item(kind="decision", origin="fleet", quote=<human's verbatim words>,
#                                source={"type": "decide-learn-this", "ref": "Q12"}, by="decide")
# WATCH LEARN-ITEM:     add_learn_item(event, res=None) -> dict | None     (event = a watch/events.jsonl row; origin
#                       outside; dedupes on event eid; quote = event's quote field; returns None for a dupe; a bare
#                       git event, git_event_noise(): create/delete of a branch or tag, or a push with no commit
#                       message, returns None and is counted in res["skipped"] under git-create, git-delete or
#                       git-bare-push (issue #282))
# ROUTE "done" copy:    add_item(kind="done", origin="fleet", quote=<done line>, source={"type": "route-done",
#                                "ref": <lane>}, by="route", keep=True)   (kept by rebuild() through adds.jsonl)
# Sources (Q702):       sync() also polls sources.json (else watch.json) through WATCH's adapter registry and adds
#                       each event with add_learn_item(event, by="source"); whosaid call decisions are heard.
#                       Each new one is recorded in sourced.jsonl, so a rebuild keeps it after the feed drops it
#                       A call line (whosaid or decided-on-call) is kept only when it names a subject and a choice;
#                       filler ("So let's do this.") and personal, health or family talk are skipped by a fixed
#                       label, never logged as text (lib/fleet_call_lines.py)
# Teach first:          mark_seen(lids, via) (human only) starts the 24 h clock; due() lists only seen rows' cards
#                       (LEARN may call mark_seen(lids, human_words=...) with the human's typed words, #275)
# Rebuild (Q703 b):      rebuild() regenerates ledger, cards, entities, proof, cursors from the sources; keeps only
#                       reviews.jsonl, seen.jsonl, manual.jsonl, drops.jsonl, adds.jsonl, sourced.jsonl,
#                       edits.jsonl, zoom.jsonl and ids.jsonl (rows and cards keep their ids, #252); reviews and seen
#                       re-attach by source key (skey) and card key (ckey),
#                       sourced.jsonl replays the polled events the feeds no longer serve, adds.jsonl re-adds the
#                       hand-added auto rows, drops.jsonl drops the returning rows again, edits.jsonl re-applies
#                       curate, bump and hand confirm
#                       -> also {ids: {seeded, kept, moved, new, gone, cardsKept, cardsMoved}}
# reattach_review(cid, at, key=None, unrecoverable=False, reason="") -> [rows]   a review written before source
#                       keys gets its row's skey/ckey (lidWas/cidWas kept), or is marked unrecoverable (lid None);
#                       reviews.jsonl is copied to reviews.jsonl.pre-reattach-<stamp> first (LEARN or human, #252)
# reserve_ids(ids) / ids_summary()   raise the id high-water mark past ids an older ledger issued; registry counts
# keep_adds(dry_run=False) -> {kept, written, lids, sourced: {kept, written}, edits: {kept, written}}
#                       backfill adds.jsonl, sourced.jsonl and edits.jsonl from the ledger; idempotent
confirm(lid, *, source, quote, by="manual") -> dict   # heard -> confirmed; kept by rebuild (adds.jsonl or edits.jsonl)
supersede(lid, *, quote, source, by="sync") -> dict   # new row, old one status superseded
drop(lid, *, reason) -> dict     # every drop writes a drops.jsonl tombstone, so a rebuild does not bring the row back
teachable(row) -> ("teach"|"skip", reason)   # #396, derived, never stored: heard = skip; then the manual stack, the
#                       `teach` pick, decide-learn-this and learn: teach|skip in the line; then fleet plumbing and
#                       answerless lines = skip; then fleet_learn_taught.verdict(), whose default is skip
is_taught(row) -> bool          # confirmed and teachable; taught_rows(rows=None) -> the rows lessons, cards, digest and
#                       the counts use. learn.json {"teach": {"subjects": [...]}} adds subjects
waiting() -> list               # live heard rows, outside lessons, cards and counts until confirm()
sort_rows(apply=False) -> {applied, taught, history, waiting, reasons, leave: [lid], join: [lid]}
#                       apply (LEARN or the human) runs make_cards(); no row is dropped, a retired card keeps its
#                       schedule and is un-retired when its row is taught again
set_stack(lids, stack, now=None) -> list   # auto|manual, a new row version per changed lid + a manual.jsonl record;
                                # LEARN or the human. add_item(..., stack="manual") makes a manual row directly
stack_of(row) -> "auto"|"manual"
serve_order(rows=None, now=None) -> key fn  # the two-stack sort key lessons and due() use; priority first in a stack
bump(lid, priority, until=None, now=None) -> dict   # LEARN or the human; a new row version with priority/priorityUntil;
#                       kept by rebuild (edits.jsonl), like curate(lid, what=None, why=None, part_of=None, title=None, teach=None)
#                       (title: the card prompt, whitespace-folded, never empty; the quote, skey and lid stay, #253)
# decision_title(question, lane=None) -> str   a decisions-log row's title from the call's first paragraph (#253):
#                       a generic "?" sentence led by its subject sentence, a "label:" kept, else the subject asked
#                       about; <= TITLE_MAX chars, never the lane's name, "" only for an empty question
# picked_option(did, verbatim, calls) -> "a: text"|""   the option a letter answer picked (stored options, else the
#                       question's inline "(a, rec) ..." ones); recall_answer(r, calls) appends it to a recall card's
#                       answer as "  [picked a: text]"; the row's quote is never changed (#253)
priority_of(row, now=None) -> int   # the effective priority (0 after priorityUntil)
examples(topic=None, max_n=20) -> list   # [{lid, topic, kind, prompt, quote}] from the manual stack
items(*, origin=None, status=None, include_retired=False) -> list   # latest row per lid
item(lid) -> dict
sync(now=None) -> dict          # decisions-log.jsonl (absent log = no-op), watch/events.jsonl LEARN-ITEMs,
                                # achieved lanes' goal files; returns {"added": [...], "confirmed": [...], ...}
make_cards(now=None, formats=None) -> list   # new cards for rows without them; formats default to learn.json
                                # "cardFormats", else recall/short/choice (#275). explain (answer = row what) and apply
                                # (answer = row why) are made only when asked for and only if the row has that field
                                # then one outcome card per finished work item (#303, any formats)
card_level() -> "outcome"|"detail"|"both"   # learn.json cardLevel (#303); served(card) says if due() serves it
work_items(rows) -> list        # [{key, keys, rows}] the work items of these rows (#303 joins)
item_key(row) -> str            # lane:|note:|item:|doc:|row: key of one row before joins
outcome_items(now=None) -> list # [{key, keys, lids, finished, cid, prompt, answer}] (`fleet learn outcomes --all --json`)
reviews(lid=None) -> list       # reviews.jsonl rows, oldest first (score history for the phase 7 page)
due(now=None, topic=None, tags=None, lids=None, cids=None, include_not_due=False) -> list   # cards due (focused)
review(cid, answer, rating=None, now=None, grade=None, gradedBy=None, detail=None, latencyMs=None, human_words=None) -> dict
                                # under FLEET_ROLE=learn, human_words must sit in a recent human turn (turns.jsonl,
                                # 2 h, one turn per review of a card) or it raises NotHuman (exit 4); #275
                                # grades, appends reviews.jsonl, updates sched + proof. The TUI and the phase 7
                                # page both call this, so a page answer and a TUI answer end in the same state.
                                # grade/gradedBy/detail: for externally graded formats (phase 5 explain/apply
                                # graders pass grade="pass|fail", gradedBy="command|self", detail={covered,missing,wrong})
scheduler() -> fn               # what review() calls, resolved before the review row is appended. Default fsrs
                                # (4.3: FSRS replaces fixed intervals): fleet_fsrs.schedule after fleet_fsrs.configured().
                                # learn.json {"scheduler": "fixed"} opts out to 1/3/7/21 d. fleet_fsrs missing, a bad
                                # fsrs section or an unknown name raises Refused; never a silent fallback
use_scheduler(fn)               # fn(sched: dict, rating: str, now: datetime) -> sched dict; pins it for this process
                                # (tests); use_scheduler(None) goes back to learn.json
rebuild_proof() -> dict
snapshot(now=None) -> dict      # below; read-only, for the phase 7 page and status lines
export(to=None, topic=None, tags=None, lids=None, cids=None) -> list[str]
```

## snapshot() shape

```json
{"at": "...", "dir": "$FLEET_STATE/learn",
 "byStack": {"manual": {"items": 18, "learned": 0, "due": 4}, "auto": {"items": 120, "learned": 9, "due": 3}},
 "byOrigin": {"fleet":   {"items": 15, "confirmed": 40, "history": 25, "heard": 3, "learned": 12, "due": 2},
              "outside": {"items": 20, "confirmed": 90, "history": 70, "heard": 0, "learned": 4, "due": 5}},
 "topics": [{"topic": "widget", "origin": "fleet", "items": 3, "learned": 2, "pct": 67}],
 "due": [{"cid": "C88", "lid": "L42", "format": "recall", "prompt": "...", "origin": "fleet"}],
 "heard": [{"lid": "L7", "quote": "...", "source": {...}}],
 "recent": [{"cid": "C88", "at": "...", "grade": "pass"}]}
```

Origins are never blended: no top-level total. `items`, `byStack` and `topics` count taught rows only (#396);
`history` = confirmed rows that are not taught, `heard` = rows waiting for a confirm.

## CLI (`bin/fleet-learn`, `fleet learn` once the lander adds the dispatch line)

`add` (`--manual`, `--teach`), `waiting`, `sort` (`--apply`), `stack`, `examples`, `list`, `show`, `confirm`, `drop`, `sync`, `due`, `quiz`, `review`, `proof`, `snapshot`, `export`, `brief`, `subject`, `replace`, and
`serve` (dispatched to `lib/fleet_learn_serve.py` main(argv) before argparse; phase 7). `fleet-learn -h` is the
reference. `FLEET_LEARN_NOW=<ISO UTC>` pins the clock for every verb.
