# Fleet UI API, version 1

The contract between the hub (`fleet ui serve`, `lib/fleet_ui.py`) and the fleet UI client (`ui/`). The client is the
web app served at `/app/`. The Tauri shell is a window pointed at that page, and a plain browser works too.

Refs #124. Spec and layout: [fleet-ui-spec.md](fleet-ui-spec.md). The TypeScript mirror of every shape below is
`ui/src/api/types.ts`. The example responses in `test/fixtures/ui/api/*.json` are part of the contract. Backend tests
check their output against them with `test/ui_shape.py`, and the client's mock mode serves them as they are.

## Transport and guards

- Base: `http://127.0.0.1:<port>`. Loopback bind only. Remote use stays `fleet app tunnel` (ssh -L).
- Every `/api/v1/*` request needs the hub token in the `X-Fleet-Token` header. GET also accepts `?t=`, POST does not.
  The Host check and the Origin check (a POST with an `Origin` other than `http://<Host>` is refused) are the hub's
  existing ones in `lib/fleet_ui.py` (`make_handler`). A missing or wrong token gets `403 {"error":"forbidden"}`.
- `/app/` serves `ui/dist/index.html` with the token injected as `<meta name="fleet-token" content="...">`. The
  index needs the token (`?t=`). Static files under `/app/assets/` are build output with no data in them, so they
  are served without a token, with the Host check still applied.
- Every JSON body is UTF-8. Errors are `{"error": "<code>", "detail": "<human sentence>"}` with a 4xx or 5xx status.
  `501 {"error":"not_implemented"}` marks an endpoint whose module is still a scaffold stub.
- Every GET that returns `rev` also sends `ETag: "<rev>"`. A request with a matching `If-None-Match` gets `304`
  with no body. The client polls each endpoint (lanes and calls every 1.5 s, auth every 1 s, the open tab's
  transcript every 1 s, the open tab's screen every 0.5 s in raw mode). There are no websockets and no SSE in v1.
- The hub runs as the human. Every write is something the human could type themselves. The UI never launches,
  parks or stops a lane, and never writes `decisions.jsonl`, `decisions-log.jsonl` or the auth log (Q339, Q341).

## Version handshake

### `GET /api/v1/health`

```json
{"ok": true, "api": 1, "hub": "fleet-ui", "kit": "0.29.0", "features": ["lanes", "transcript", "screen", "input", "keys", "calls", "answer", "auth", "tell"]}
```

`features` lists the endpoints whose module is implemented (not a stub). The client shows "hub too old" when `api`
is not 1, and hides any control whose feature is missing. `input-images` is not an endpoint: it says `/input` takes
pictures.

## Lanes and desks

### `GET /api/v1/lanes`

```json
{
  "rev": "9f2c...",
  "desks": {"auth": "AUTH", "route": "ROUTE", "decide": "DECIDE", "watch": "WATCH", "browse": "BROWSE", "learn": "LEARN"},
  "retired": [],
  "lanes": [
    {"name": "ROUTE", "role": "route", "cli": "claude", "status": "live", "activity": "idle", "unread": 0,
     "pane": "%3", "view": "chat", "sessionId": "1111...", "laneId": "5b63...", "dir": "~/code/kit",
     "at": "2026-11-30T20:00:00Z", "lastAt": "2026-11-30T20:14:02Z"}
  ]
}
```

- `desks` maps each desk slot to the roster name filling it, or `null`. A slot is filled by the roster entry with
  that `role`, preferring `status: "live"`, then the newest `at` (the live roster has two entries with role `decide`).
- `retired` lists the slots of the desks this fleet no longer has: `watch`, `learn`, `listen`, `browse`, each when
  `desks-off.json` records it as retired or, on a 1.x kit, when the roster has no row for it. All four while that file
  can't be read. A retired desk keeps its roster row, so its slot in `desks` can still hold a name. A hub before
  #984 does not send the field; read that as none.
- `lanes` holds every desk entry plus every live worker, in roster `at` order. Parked and gone workers are left out.
- `status`: `live` (roster says live and the pane exists in tmux), `parked`, or `gone` (roster says live, but the pane
  is missing).
- `activity`: `waiting` when an open call's `from` is this lane. Otherwise `working` when the pane shows the CLI's
  busy line (Claude Code: its spinner row, or `esc to interrupt` in its footer). Otherwise `idle`, or `unknown` when there is no readable pane.
- `unread`: lines in `inbox/<name>.jsonl` past `inbox/<name>.cursor` (`fleet_mesh.read_cursor`).
- `view`: `chat` for `cli: "claude"`, `terminal` for everything else (codex and opencode lanes start terminal-only,
  Q336).
- `laneId` (#992) stays the same when a lane is parked and reopened, and differs for a new lane under an old name, or
  `null`. The client keeps half-typed text by it; a hub before #992 does not send it, and then the name is used.
- `dir` is shown with the home directory replaced by `~`.
- `lastAt`: the newest timestamp in the lane's transcript, or `null`.

## Transcript (chat view)

### `GET /api/v1/lanes/<name>/transcript?after=<cursor>&limit=<n>`

```json
{
  "lane": "ROUTE", "sessionId": "1111...", "source": "claude", "cursor": "1111...:48213", "reset": false,
  "messages": [
    {"id": "u1", "at": "2026-11-30T20:00:01Z", "role": "user", "kind": "text", "text": "status?"},
    {"id": "a1", "at": "2026-11-30T20:00:03Z", "role": "assistant", "kind": "thinking", "text": "..."},
    {"id": "toolu_1", "at": "2026-11-30T20:00:04Z", "role": "assistant", "kind": "tool",
     "tool": {"name": "Edit", "summary": "lib/x.py", "input": {"file_path": "lib/x.py"}, "status": "ok",
              "result": "The file has been updated.", "diffs": [{"path": "lib/x.py", "old": "a\n", "new": "b\n"}]}},
    {"id": "a2", "at": "2026-11-30T20:00:09Z", "role": "assistant", "kind": "text", "text": "Done."}
  ],
  "patches": [{"id": "toolu_0", "status": "error", "result": "exit 1"}]
}
```

- Source file: the Claude transcript `<projects>/*/<sessionId>.jsonl`, where `<projects>` is
  `$FLEET_UI_CLAUDE_PROJECTS`, else `~/.claude/projects`. Find it by globbing on the session id; never derive the
  project slug from `dir`. When the roster's session file is missing, use the newest `.jsonl` in any project dir whose
  `agent-name` or `custom-title` record equals the lane name. With no transcript at all: `200` with `source: null`,
  `messages: []`.
- `cursor` is `<sessionId>:<byte offset>` just past the last whole line read. With no `after`, the response holds the
  last `limit` messages (default 200, max 1000). With `after`, it holds the messages after that offset. When `after`
  names another session, or an offset past the end of the file, the response sets `reset: true` and the client
  replaces its list.
- Records kept: `type: "user"` and `type: "assistant"` with `isSidechain` false. Everything else (attachment,
  api-request, mode, file-history-snapshot, ...) is skipped.
- One message per content block. `id` is the block's `tool_use` id for tools, else `<record uuid>` plus `:<block index>`
  when a record has more than one block. `kind`: `text`, `thinking`, `tool`, or `notice` (a user text that no
  person wrote: the fleet mesh's typed pointer such as `[fleet] message from ...`, a hook or system reminder, a slash
  command and its output, the summary after a compaction, another session's message). It follows the record's own marks
  (`isMeta`, `isCompactSummary`, `origin`); the first words decide only when there is no mark. A record with
  `origin.kind: "human"` is `text` whatever it contains, except the mesh's pointer and a slash command's echo. A typed
  `! command` comes as `! command`, without its `<bash-input>` tag.
- A `tool_result` never becomes its own message. It sets `status` (`ok`, or `error` when `is_error`) and `result` on
  its `tool_use`. When the `tool_use` is in an earlier page, the result goes in `patches` instead. A tool with no result
  yet has `status: "running"`.
- `result` and every `text` are capped at 16 KB, with `truncated: true` set on the message or tool when cut.
  `tool.input` keeps string values up to 2 KB each. `tool.summary` is one line: the file path, the command, the
  pattern, or the description.
- `diffs`: `Edit` gives `[{path, old: old_string, new: new_string}]`. `MultiEdit` gives one per edit. `Write` gives
  `[{path, old: null, new: content}]`. Other tools give `[]`. The client computes the line diff.

## Raw terminal

### `GET /api/v1/lanes/<name>/screen?lines=<n>`

```json
{"lane": "ROUTE", "pane": "%3", "rev": "c0ff", "cols": 120, "rows": 40, "cursor": {"x": 2, "y": 39},
 "text": "\u001b[1m...ANSI...\u001b[0m\n...", "at": "2026-11-30T20:14:05Z"}
```

`tmux capture-pane -p -e -J -t <pane> -S -<n>` (default 200 lines, max 2000) plus `display -p` for the size and the
cursor. A pane in fullscreen (every Claude lane by default) has no scrollback, so `text` is the visible screen. A missing pane gives `404 {"error":"no_pane"}`.

## Input (typed into the pane as the human)

### `POST /api/v1/lanes/<name>/input` with body `{"text": "...", "submit": true}`

- `200 {"ok": true, "detail": "typed"}`
- `409 {"error": "busy", "detail": "..."}` when nothing was sent: the pane's input box holds text, another write holds
  the pane lock, a person's key landed at the same moment, or the box did not take the text. `detail` is plain words
  to show the person. The text is never queued and never typed over the human's keys, so keep it.
- `409 {"error": "unsure", "detail": "..."}` when Enter was pressed on a Claude or Codex pane and the box did not react in time:
  the text may or may not have been sent, so look at the lane before sending it again.
- `404 {"error": "no_lane"}`, `404 {"error": "no_pane"}`, `422 {"error": "not_live"}`, `400 {"error": "empty"}`.
- `403 {"error": "decide_typing_off"}` for DECIDE's pane, from this route and from `/keys`, unless typing into it is switched on:
  nothing is typed, and `detail` says where to type instead. See "Typing into DECIDE" below.

How: take `fleet_mesh._PaneLock(pane)`. Refuse when the box at the cursor is not empty (`fleet_mesh._box`). Deliver
with a bracketed paste for Claude and Codex panes and `send-keys -l` otherwise. Press Enter only after the box reads exactly
the text (whitespace squashed), and only when `submit` is true. This path is the human's own input, so it is not
subject to `FLEET_NO_TYPE_ROLES`.

A Claude or Codex pane gets the text in pieces of at most 300 characters and 3 lines, smaller in a low pane (issues #998
and #1001, `lib/fleet_claude_box.py`). Codex shows over 1,000 characters at once as `[Pasted Content N chars]`.
Claude Code shows a bigger paste (over 800 characters, or 4 or more lines) as `[Pasted text #N]` and gives the model
that text inside a `<pasted_content>` tag, so it would not arrive as typed. After every piece the box must hold the text
so far and nothing else; blank lines, wrapped rows and a box that scrolls are read too. After Enter the box must let go
of the text. A send that fails takes its own text out again and leaves a person's keys: 4 to 9 s in most cases,
up to 14 s for the limit. When it can't tell the two apart, or the person goes on typing meanwhile, it deletes nothing
more, and `detail` says that part of the text may still be there. In a pane of about 14 rows that is more common.
A key that lands in the last moment before Enter (under 10 ms when measured) can't be seen yet and goes out at the end of the text. Control characters are dropped, blank lines around the text
too, and a tab becomes 4 spaces, as Claude Code makes it. A long text takes a moment: about 0.4 s for 1,200 characters and 5 s for the limit, 32,768. A client needs no shorter timeout.

#### Pictures (#1018)

`{"text": "...", "submit": true, "images": [{"data": "<base64>"}]}` sends pictures with the text, or with `"text": ""`
alone. A body without `images` means what it always did. `/health` lists `input-images`; an older hub drops `images`
without a word, so a client takes no picture until it has seen that feature.

- PNG, JPEG, GIF or WebP, told from the bytes: a name or type from the client is not read. Up to 5 pictures, 10 MB each,
  20 MB together. This route's body may be 28 MB; every other one keeps its limit.
- `400 {"error": "not_image"}`, `"too_large"` or `"too_many"`, and `"bad_body"` for `images` in another shape.
  `413 {"error": "too_large"}` for a bigger body.
- `422 {"error": "no_images"}` for a lane that is not on Claude or Codex. `fleet send NAME --image FILE` works there.
- `500 {"error": "not_stored"}` when the picture could not be saved. The 409s above are the same.

How: the hub writes each picture to `$FLEET_STATE/images/` (folder 0700, files 0600, names made by the hub) and pastes the
path into the box, one at a time, before the text. Claude Code and Codex turn a pasted path into `[Image #N]` and
give the model the picture itself. The hub waits up to 10 s for each `[Image #N]`, and a path that stays a path is taken
back out and not sent. When nothing was sent the files are deleted again; the others stay 7 days, since a lane may open one later
(`lib/fleet_images.py`).

Measured on Claude Code 2.1.353 and Codex 0.177.4. Kiro and agy were not measured: they get the
text by `send-keys -l` in one go, and the box is read at most 9 rows up and to the first blank row. OpenCode 1.19.0 was:
its empty box is not recognised yet, so `/input` answers 409 `busy` there and types nothing.

### `POST /api/v1/lanes/<name>/keys` with body `{"keys": ["Enter", "C-c", {"literal": "y"}]}`

Raw-terminal keystrokes, sent as they are with no box check. Allowed names: `Enter Escape Tab BSpace Up Down Left
Right PageUp PageDown Home End C-c C-d C-l C-u C-r Space`. A literal is at most 512 characters. Anything else gets
`400 {"error":"bad_key"}`. The response is `{"ok": true}`.

### Typing into DECIDE

Off by default. The page answers calls (`/calls/<id>/answer`, `/answers`); `/input` and `/keys` type nothing into DECIDE's
pane and say so with `403 decide_typing_off`. The human switches it with `fleet ui decide-typing on|off`, in a normal
terminal outside the fleet; `fleet ui decide-typing status` shows it, and so does `decideTyping` in `GET /calls`. The hub reads
the setting (`ui-decide-typing.json` in the state folder) at each request, so nothing restarts. Only `{"on": true}` is on: a
missing or damaged setting is off. No route changes it, and DECIDE gets one line when it changes.

- DECIDE's pane is told by role, by name and by its launch script, and by a tmux window whose panes get the same keys. When
  that can't be told, it counts as DECIDE's.
- On, `/input` with `"submit": true` types into DECIDE. The rest still belongs in DECIDE's own terminal and is a
  `403 decide_terminal_only`: anything through `/keys`, text without Enter, `send NUMBER` however it is spelled, a last
  line that is only the word `send`, a line that starts with `!`, tabs and control characters.
- When typing stops before Enter and the text could not be taken back, the `detail` says that part of it may still be in
  the box.
- What the page types into DECIDE, answers too, is noted first in `ui-decide-typed.jsonl` (mode 0600; when that fails an answer still goes in, and anything else is `500 not_recorded`, with nothing
  typed), and a second line says when it is over. When text may be left in the box, an answer's included, DECIDE asks for the next
  `send NUMBER` once more, and until 2 minutes after the first line when the second is missing.
- Typing into another lane works as before, on or off.

## Calls (DECIDE)

### `GET /api/v1/calls`

```json
{"rev": "77ab", "decide": "DECIDE", "decideTyping": false, "calls": [
  {"id": "Q342", "num": "342", "from": "DECIDE", "at": "2026-12-01T03:31:22Z", "question": "fleet UI plan Q7, cross-platform.",
   "summary": "Use one UI codebase on every platform?",
   "options": [{"letter": "a", "text": "build on that split", "rec": true, "downside": null},
               {"letter": "b", "text": "Tauri calls tmux directly", "rec": false, "downside": null}],
   "openedAt": "2026-12-01T03:31:22Z", "refreshedAt": null, "ageText": "asked 3h ago, not refreshed", "stale": false,
   "ttl": "24h", "dueAt": "2026-12-02T03:31:22Z", "subject": null, "sourceTag": null,
   "version": "64542408d9c16b9c0d8baaf6c5d37ebd", "policy": null, "tabled": null, "notRechecked": [], "refusedAnswer": null,
   "callLabel": {"kind": "seen", "label": "SEEN BEFORE", "short": "SEEN BEFORE 2x",
                 "line": "same question (shown 2 times, not answered yet)"},
   "allow": ["pick", "edit", "own", "snooze", "refuse"], "topic": "docs",
   "facts": {"now": null, "alone": null, "send": false, "posts": [], "unchecked": [], "lanes": ["demo-api"],
             "askerRec": "a", "deskRec": null, "deskWhy": null, "joinedWith": []}}],
 "snoozed": 1, "snoozedCalls": [
  {"id": "Q344", "question": "Ship the docs page now?", "summary": null, "from": "demo-docs", "topic": "docs",
   "kind": "time", "until": "2026-12-02T14:00:00Z", "back": "back Wed 2026-12-02 09:00 EST", "token": "5f0c...",
   "canReturn": true, "tabled": {"reason": "Wait for the review", "note": "", "next": "Read the new numbers", "files": [],
     "notes": [{"at": "2026-12-01T12:00:00Z", "by": "DECIDE", "text": "The second option got cheaper"}]}}],
 "snoozePresets": ["3h", "tomorrow 9am", "2d", "mon 9am"], "notify": true, "retries": [
  {"id": "Q340", "question": "Keep the old name?", "verbatim": "340a", "relayedTo": ["demo-api"], "badge": "failed"}]}
```

`impact` on an option (#947): one sentence on what picking it does, or null.
`summary` (#996): the asker's one plain sentence, up to 90 characters; null when the call has none.
Issue #140: `openedAt`, `refreshedAt` (null until the asker refreshes), `ageText` (`asked 3h ago, not refreshed`, or
`STALE: asked 5h ago, not refreshed, ttl 2h` past the TTL), `stale`, `ttl` (2h external, 24h local, or the asker's),
`dueAt`, and `subject` (`acme/widget#12 @ abc1234 (open)`, the PR an irreversible pick re-checks, else null).
`sourceTag` (Q385): where the call came from, `from probe`, `from listen`, `from watch`, `from human` or `from <lane>`
(`fleet_mesh.source_tag`); null for rows without a `source` and when the source is the asker itself.
`policy` (#552): the PR action policy row that prefilled the rec, `{row, action, letter, rule, askerRec, note?, body?}`
(`letter` null when no option offers the action); null when no row fit or the call has no PR facts. It only moved the
rec; nothing posts until the human picks.
`version` (#989): the same value `fleet decisions pick --version` checks. Send it back with the answer, so a click on a
card that changed since it was drawn is refused. An older hub sends none.
`callLabel` (#1052): what the human already did with the call, `{kind, label, short, line}` in the shared words of
`lib/fleet_call_labels.py`. `kind` is `back`, `changed`, `seen`, `follow-up`, `unknown` or `new`; `short` is for a list
with one line per call; `line` says why and may be null. Null when the label can't be made. Draw it as text, before the
call. The app draws none for `seen` and `unknown` (#1078). Reading this route counts no showing: post `/decide/api/shown` for a call that was on screen in a visible tab.

`facts` (#1078): what the side list says about the call, by the desk's own rules, so the page guesses nothing. `now` is
why it needs an answer now, in words, or null. `alone` is why it can't go in a batch, or null; `POST /answers` checks the
same rule. `send`: only `send NUMBER` in DECIDE answers it. `posts` are the letters that act outside the fleet.
`unchecked` are claims nobody checked. `lanes` are the lanes whose goal file says this call blocks unfinished work.
`askerRec` is the asker's pick, and `deskRec` is DECIDE's where it differs (else null), with `deskWhy`. `joinedWith` are
the calls one answer closes with it. An older hub sends no `facts`.

`tabled` (#1078), on a call that came back and on a row of `snoozedCalls`: what people wrote while it was away, `{reason,
note, next, files, notes: [{at, by, text}]}`. A missing part is empty. Null when nobody wrote anything (a plain snooze) and on a
call that was never tabled. An older hub sends none.

`notRechecked` and `refusedAnswer` (#1073), on an open call: the askers that are parked and did not recheck a call that is
out of date, and the last answer refused because the call was out of date (`{answer, at}`, null when there is none or the
call was refreshed since). An older hub sends neither.

The open rows of `decisions.jsonl` (`status: "open"`), oldest first. `options` comes from the stored `options`, or
from the question text when it is empty (`fleet_decisions.split_inline`, then `fleet_mesh.parse_option`). In that
case `question` is the stem. `rec` is a flag and never a position (#59).

For the card buttons (#985): `allow` is what the human may do with the call now, as on the older page (only `snooze` on a
call with conflicting versions, `snooze` and `refuse` once its facts changed). `snoozed` counts the hidden calls, which
are not in `calls`; `snoozedCalls` lists them. `notify` is `decisions-ui.json`'s setting. `retries` lists answered calls whose relay is `failed` or
`queued`, newest first. An older hub sends none of these, and neither does one that can't read the store they come
from; the client then hides the buttons.

`snoozedCalls` (#1069): every call that is hidden until later, soonest first, always as many as `snoozed`: a snooze, `later`
and `fleet table call` alike. `kind` is `time`, `event` (it waits on something else; `until` is null) or `unknown` (its
return time can't be read). `back` says when in words, in the hub's own time zone. `token` names the snooze: send it back
with a bring-back, so a call that was snoozed anew since is left alone. `canReturn` is false for a row that can't be
brought back here. A snoozed outbox draft is not a call and is not in here: `/outbox` counts those. `snoozePresets` are
return times to offer, in the desk's words. `topic` (#859) is what a call is about. An older hub sends none of the three.

The buttons post to the older page's own routes, on the same origin with the same `X-Fleet-Token`, Host and Origin
checks, so both pages leave the same state. Errors are `{"error": "<sentence>"}` with 400, 404 or 409.

| Route | Body | Answer |
|---|---|---|
| `POST /decide/api/snooze`; `when` is what `snooze N` takes in DECIDE (`3h`, `mon 9am`, `17:30`), one it can't read or that is past is a 400 and snoozes nothing | `{"id": "Q342", "when": "1d"}` | `{"ok", "id", "snoozedUntil", "text"}`; `text` says the time back in the hub's time zone |
| the same for a topic (#1069); only the calls in `ids` | `{"topic": "docs", "ids": ["Q342", "Q343"], "when": "1d"}` | `{"ok", "topic", "snoozed", "skipped": [{"id", "why"}], "snoozedUntil", "text"}`; `ok` is false when none was snoozed |
| `POST /decide/api/unsnooze` (#1069): back to the open calls now, never answered | `{"id": "Q344", "token": "5f0c..."}` | `{"ok", "id", "text"}`; 409 when it was answered, moved or is back already |
| `POST /decide/api/shown`, calls that were on screen (#1052) | `{"calls": [{"id": "Q342", "version": "6454..."}]}` | `{"ok", "counted"}`; a call closed or changed since is not counted |
| `POST /decide/api/retry` | `{"id": "Q340"}` | `{"ok", "id", "delivery", "status"}` |
| `POST /decide/api/refresh`; `GET` reads the last one | `{}` | `{"at", "request", "rows", "ungrounded", "errors"}` |
| `POST /decide/api/refresh/choose` | `{"id": "Q342", "choice": "B"}` | `{"ok", "id", "choice"}` |
| `POST /decide/api/refresh/confirm`, only after choosing B | `{"id": "Q342"}` | the recorded answer |

### `POST /api/v1/calls/<id>/answer` with body `{"letter": "a"}` or `{"text": "free form"}`, plus `"version"`

This types the answer into the pane of the `decide` desk, as `/input` does with `submit: true`, whether typing into DECIDE
is on or not. A letter types `<num><letter>` (`342a`). Text types `<id>: <text>` (`Q342: free form`), with line breaks as spaces. The response is `/input`'s, plus
`{"typed": "<what was typed>"}`. This route never writes the decisions log; DECIDE records the answer as it does for any
answer the human types (Q339). `404 {"error":"no_call"}` when the id is not open. `400 {"error":"bad_letter"}` when the
letter is not one of the call's options.

Only an answer goes this way. `400 {"error":"bad_text"}` for own words with a character that can't be typed (a control
character, a text direction mark) or with the word send and a number after it, however it is spelled (`lib/fleet_ui_words.py`);
they are refused as they are, never reworded. `409 {"error":"send_call"}` for a call that sends a draft.

`version` (#989) is the one on the card the human clicked. `409 {"error":"stale_version"}` when the call changed or was
closed since; nothing is typed, and the client reloads the calls. The check and the typing run under the store's lock, so
the call cannot change between them. Without `version` only the id and the letter are checked, as before; `400
{"error":"bad_body"}` when it is not a string or is empty. `/health` lists `answer-version` when the hub checks it.

A version that has an answer already, from this route or from `/answers`, is a `409 {"error":"already_answered"}` and
nothing is typed (#1078). An answer that failed before anything was typed leaves the call free.

### `POST /api/v1/answers`: an answer that can be undone (#1078)

Feature `answers`. The answer waits 10 seconds in the hub, in `ui-answers.json` in the state folder, and then the hub types it as
the route above does. The page can be closed meanwhile, and a hub that restarts carries on. A hub without the feature
answers at once and has no undo.

```json
{"key": "<one per click>", "items": [{"id": "Q342", "letter": "a", "version": "6454...", "sawStale": false}]}
```

One item, with `letter` or `text`, or up to 60 items as a batch that is typed as one line (`342a 343b`). `key` makes a
repeat of the same click one answer. `sawStale: true` says the page showed the call as out of date. The answer is
`{"entry": {...}}`:

```json
{"id": "9f2c...", "state": "waiting", "typed": "342a", "leavesIn": 10, "at": 1700000000, "stateAt": 1700000000, "ago": 0,
 "reason": null, "unrecorded": false,
 "items": [{"id": "Q342", "letter": "a", "text": null, "says": "build on that split", "summary": "...",
            "version": "6454...", "recorded": null}]}
```

| `state` | What it means |
|---|---|
| `waiting` | in the hub; `leavesIn` seconds to go; undo stops it |
| `undone` | stopped, nothing was typed |
| `sending` | being typed now |
| `typed` | in DECIDE's chat, not recorded yet; `unrecorded` is true after two minutes of that |
| `recorded` | DECIDE closed the call; `recorded` on the item is what it wrote down |
| `not-sent` | nothing was sent and nothing is left in DECIDE's box; `reason` says why. The hub never tries again by itself |
| `unsure` | it may have arrived; `reason` says so. Never typed again by itself |
| `settled` | the human looked, and the call can be answered again |

At the end of the wait the hub looks at the call again. One that closed, was snoozed, changed, went out of date, was
joined with another call or became urgent meanwhile is `not-sent`, and so is one whose stored line is not what its items say, and so is an answer whose hub was off for more than an hour.

Refused with nothing booked: `400 bad_body`, `bad_letter`, `empty`, `too_long`, `bad_text` (as above); `404 no_call`; `409 key_used` (the same key for another answer); `409 stale_version`, `already_answered`,
`send_call`, `out_of_date` (without `sawStale`), `facts_changed`, and `not_in_a_batch`, whose `detail` names each call and
why. A batch takes only the recommended letter of calls whose `facts.alone` is null. `500 ledger_failed` when the hub
can't save the answer, `500 ledger_unreadable` when it can't read its list; it types nothing then.

| Route | Answer |
|---|---|
| `GET /api/v1/answers` | `{"wait": 10, "entries": [...]}`, newest first; finished ones stay a day or longer, until the next answer is booked |
| `POST /api/v1/answers/<id>/undo` | `{"ok", "undone", "state"}`; `undone` is true only for an answer that was stopped, false for one that left or ended otherwise |
| `POST /api/v1/answers/<id>/settle` | `{"entry"}`: the human's word that an `unsure` or `unrecorded` answer did not arrive, or that a `not-sent` one was read; else `409 not_settled` |

## DECIDE chat

### `GET /api/v1/decide/chat?after=<cursor>&before=<cursor>&limit=<n>`

The `decide` desk's chat as cards, feature `decide-chat` (#988). The cards are those of `fleet decisions chat --json`,
from the same code (`lib/fleet_decide_chat.py`). The whole example is `test/fixtures/ui/api/decide-chat.json`.

```json
{"decide": "DECIDE", "sessionId": "00000000-...", "source": "claude", "working": false,
 "cursor": "<opaque>", "older": null, "reset": false, "rev": "fa6e", "asOf": "2026-12-01T16:20:00Z",
 "cards": [
  {"id": "u1", "type": "text", "at": "2026-11-30T19:00:00Z", "role": "user", "text": "what is open?"},
  {"id": "a1/1", "type": "table", "at": "...", "columns": ["size", "run time"], "align": [null, "right"],
   "rows": [["256 MB", "4m 10s"]]},
  {"id": "a1/2", "type": "chart", "at": "...", "kind": "bar", "title": "tokens per lane", "unit": "tokens",
   "bars": [{"label": "demo-api", "value": 41000}]},
  {"id": "Q901", "type": "call", "call": "Q901", "at": "...", "status": "open", "live": true, "version": "6454...",
   "answer": null, "answeredAt": null, "question": "Ship the docs page now?",
   "options": [{"letter": "a", "text": "yes, today", "rec": true, "downside": null,
                "pick": "fleet decisions pick Q901 a", "typed": "901a"}]}],
 "patches": []}
```

- First load: no cursor. The response holds the newest `limit` cards' worth of chat (default 60, max 500), and only
  that end of the file is read. A page holds whole messages, so it can be a little longer than `limit`.
- Then poll once a second with `after=<cursor>` and `If-None-Match`. `cards` holds what was added. Merge by `id`: a
  call opened in the last 30 seconds can come twice, so replace a card you already have and append the rest. Nothing
  new is a `304`. Cursors are opaque: send back the last one received.
- Older words: `before=<older>`. Put its `cards` in front and keep its `older` for the next page; null means the start
  of this session. A `before` page has `cursor: null` and no patches, so keep the polling cursor.
- `patches` holds call cards, whole, whose call changed since the cursor. Replace the card with the same `id`; ignore a
  patch for a card not loaded.
- `reset: true`: replace the whole list. It is set when the desk has a new session, the file was cut or replaced, or
  the client was more than 16 MB behind. Chat from before a new session is not served. A compaction stays in the same
  session: the cursor still holds, and the summary it writes is not a card.
- A last line still being written waits for its newline, then arrives whole.
- A call card has the fields of `GET /calls` (above), plus `call`, `status`, `live`, `version`, `answer` and
  `answeredAt`, and without `allow`: take that from `GET /calls` by id. `live` is true while the call is open. `version` is the one `fleet decisions pick --version` checks,
  null once the call is closed; send it with an answer so a changed call is refused.
- `working` is true while the desk's pane shows its CLI in a turn, false when it does not, and null when there is no
  pane to read. The pane is read at most about once a second, however many clients poll.
- With no desk, no transcript, or a desk whose CLI is not Claude Code: `200`, `source: null` and no cards.
- `rev` leaves `asOf` out. `asOf` is when the hub read all this.
- Notices the fleet typed, tool calls and thinking are not cards. Words the human typed while the desk was mid-turn are.

## Sign-in banner (AUTH)

### `GET /api/v1/auth`

```json
{"rev": "a1", "banner": {"id": "A40", "match": "54", "for": "ROUTE", "what": "gh device login", "at": "2026-12-01T03:17:00Z"},
 "openAsks": 1, "signin": {"id": "A40", "for": "ROUTE", "what": "gh device login", "at": "2026-12-01T03:16:10Z"}}
```

- `banner` is the newest `number-shown` row in `auth/auth-log.jsonl` when its sign-in is still in progress: there is
  no later `ended` or `slot-broken` row for the same id, and it is younger than `FLEET_UI_BANNER_SEC` (default 300). Otherwise it is
  `null`. The client draws it big over every tab until it turns `null`.
- `signin` is the sign-in in progress (`started` with no later `ended` or `slot-broken`), or `null`. `openAsks` counts open asks
  (`fleet_auth.open_asks`).

## Tell ROUTE

### `POST /api/v1/tell` with body `{"lane": "fleet-ui-lead", "text": "..."}`

This sends ROUTE a mesh message from the human: `fleet_mesh.deliver("human", <route desk name>, "[ui, about <lane>]
<text>")`. The inbox line is written first and the wake follows, the same as `fleet send`. The response is
`{"ok": true, "detail": "<deliver's detail>"}`. `lane` may be null for a general note. The UI has no other way to
change a lane (Q341).

## Panels (burn, drafts, recent decisions, relay)

Five read-only GETs behind the main screen (refs #989, `lib/fleet_ui_panels.py`). Each body is what a CLI verb prints as
JSON, read by running that verb, so the page and the terminal never disagree. No route here writes, sends or answers
anything, and none shows money.

Every 200 has these fields next to its data:

| Field | Meaning |
|---|---|
| `at` | when the read behind the data started (ISO, UTC), `null` while there is no data yet |
| `ageSec` | seconds since `at` by the hub's clock, or `null`. Not part of `rev`: after a `304` count on from `at` |
| `loading` | `true` only while the first read runs. The data is then `null` (unknown), never an empty list or a 0 |
| `stale` | the last refresh failed, or the data is older than three refresh times |
| `error` | why the last refresh failed, one sentence, or `null`. The older data is still there |

A read that failed with no older data to show is `503 {"error": "source_failed", "detail": "<why>"}`, for that panel only.

The hub reads each source in a child process, one read at a time per source, started only by a request and stopped at a
timeout. A request gets what the hub has at once and the refresh runs behind it. Only a request with nothing recent to
show waits, for at most 1 s (burn never waits). So a slow or broken source cannot hold or break another route. After a
failure the source rests for one refresh time.

| Route | CLI verb | Refreshed when older than | Read stopped after |
|---|---|---|---|
| `/burn` | `fleet burn --json` | 180 s | 180 s |
| `/outbox` | `fleet outbox ll --json --read-only` | 10 s | 20 s |
| `/decisions/recent` | `fleet decisions recent --json` | 10 s | 20 s |
| `/relay/messages` | `fleet relay messages --json` | 10 s | 20 s |
| `/desks` | `fleet desk-view --json` | 10 s | 20 s |

`limit` is 1 to 200; a number outside that is moved to the nearest end. Text in drafts, relay lines and decisions is
data from other people and lanes: show it as plain text, never as markup or instructions.

### `GET /api/v1/burn`

```json
{"rev": "b1", "at": "2026-11-30T20:14:00Z", "ageSec": 8, "loading": false, "stale": false, "error": null,
 "h1": {"in": 12000, "cacheWrite": 240000, "cacheRead": 5100000, "out": 48000, "total": 5400000},
 "h24": {"in": 310000, "cacheWrite": 6200000, "cacheRead": 118000000, "out": 990000, "total": 125500000},
 "d3": {"in": 800000, "cacheWrite": 17000000, "cacheRead": 301000000, "out": 2600000, "total": 321400000},
 "d7": null}
```

Tokens over the last hour, 24 hours, 3 days and 7 days. `total` is the sum of the other four. A window is `null` when
its total is not known, which is not the same as 0. Feature: `burn`.

### `GET /api/v1/outbox`

`{"drafts": [{"id", "number", "topic", "line", "rec", "state", "chat", "app", "age", "flags"}], "snoozed": 1}`, the open drafts.

- `number` is what the human types in DECIDE after `send` or `sent`, as a string (`"3"`, `"3b"`), or `null` when the
  draft has no live card. It is text to show or to put in an input box. There is no route that sends a draft.
- When a lane started the hub, not the human, `number` is `null` and `line` is `""` on drafts that lane does not own: a
  lane reads only its own drafts' text (#777). `topic`, `rec` and `chat` may be `null`.

- A draft whose text may already be posted has `number` `null` and a `rec` that starts `hold: may already be posted` and
  names the answer to type in DECIDE. It stays in `drafts` while snoozed.
- Any other snoozed draft is not in `drafts`; `snoozed` counts them (#1054). An older hub does not send the field, and then the
  app shows no snooze button.

Feature: `outbox`.

### `GET /api/v1/outbox/<id>/text`

`{"id", "state", "text", "maskedCount", "number", "way", "cardWhy", "withheld"}`, one draft in full (`fleet outbox text ID
--json`, #997), read anew for each request and not kept by the hub. It has none of the fields in the table above.

- `text` is the whole draft with credentials masked; `maskedCount` says how many.
- `number` and `way` (`send`, or `copy` when the person sends it by hand) belong to the live card, and only when that
  card shows exactly this text. Else both are `null` and `cardWhy` says why.
- `withheld` is `null`, or `{"code", "why"}` with every other field but `id` `null`: `caller` (a hub that a lane started
  may not read it), `unknown`, `changed` or `unreadable`.

Reading a draft never counts as showing its card, and nothing here sends. Feature: `outbox-text`.

### `POST /api/v1/outbox/<id>/snooze`

`{"when": "1d"}` puts one draft away until that time (`fleet outbox snooze ID [WHEN]`, #1054); the times are those of a call's
snooze, and without `when` it is one day. Answers `{"ok": true, "id", "snoozedUntil"}`. It sends and approves nothing: an
approval nobody used is void, and the draft needs a new card and a new `send N` when it is back. A refusal (being sent, unknown
id, a time that can't be read) is `409 refused` with the reason in `detail`; a
failure or a timeout is `503 source_failed`, and then the draft may be snoozed all the same: read `/outbox` again. Feature:
`outbox-snooze`.

### `GET /api/v1/decisions/recent?limit=<n>`

`{"decisions": [{"id", "at", "date", "pick", "kind", "question", "answer", "asker", "summary", "options"}]}`, newest first, 20
by default. `summary` and `options` (#996) are as on a call, the options as they were when it was answered.
An answer that is saved damaged has `pick` and `kind` `"damaged"`, an empty `answer`, and `damaged`: what can't be read. One
with no readable date comes last, also past the limit.
Feature: `decisions-recent`.

### `GET /api/v1/relay/messages?limit=<n>`

`{"messages": [{"id", "at", "dir", "peer", "relay", "from_lane", "to_lane", "status", "line", "detail"}]}`, in and out over
every relay, newest first, 50 by default. `detail` is what the delivery said, such as why a message was refused, or `null`. `from_lane` and `to_lane` are `null` when the relay did not record them. Feature: `relay-messages`.

### `GET /api/v1/desks`

`{"desks": [{"name", "state", "activity", "healthy", "reason", "task", "nextAction", "live", "unread", "unreadAge",
"cli", "model", "done", "openCalls"}]}`, every standing desk of this fleet, healthy or not. The desks that should be up
and are not come first.

- `state` is `live`, `parked`, `stopped`, `stuck`, `off` or `unknown`. `activity` is `working`, `idle`, `waiting`,
  `starting` or `unknown` while `state` is `live`, else `null`.
- `healthy` is `null` when it can't be told. A desk that is off or parked on purpose is healthy. `reason` is always set
  when `healthy` is `false`.

Feature: `desks`.

## Auto switch (WATCH and LEARN automation, issue #142)

### `GET /api/v1/auto`

```json
{"rev": "b2", "desks": [
  {"desk": "watch", "on": false, "since": "2026-12-01T14:02:00Z", "until": "2026-12-01T16:02:00Z", "by": "ui", "why": null,
   "text": "auto: off (since 14:02, back on at 16:02)"},
  {"desk": "learn", "on": false, "since": null, "until": null, "by": null, "why": null, "default": "lessons are off",
   "text": "auto: off (lessons are off)"}]}
```

Each entry is `fleet_auto.state(desk)`: the switch behind `fleet auto on|off|status`, kept in `$FLEET_STATE/auto.json`.
No file means WATCH is on and LEARN follows the lessons switch, off by default; `default` says why, and is only there then. `text` is the line the page shows; its clock times are in the hub's local time zone.
`since`, `until`, `by` and `why` are `null` unless an off was set. A past `until` reads as the default.

### `POST /api/v1/auto` with body `{"desk": "watch", "on": false, "for": "2h"}`

`desk` is `watch`, `learn` or `all`. `on` is a boolean. `for` is optional, only with `"on": false`, and is a duration
(`30m`, `2h`, `1d`) after which automation turns itself back on. The response is `{"desks": [...]}` with the new state of
each desk the call named. The flip is recorded by `"ui"` and appended to the decisions log, as `fleet auto` does. It
takes the same token, Host and Origin checks as every POST. `400 {"error":"bad_body"}` for an unknown desk, a
non-boolean `on`, a bad `for`, or `for` with `"on": true`. Listed in `/health` features as `auto`.

The standalone WATCH and LEARN pages answer the same shapes on their own origin at `GET`/`POST /api/auto` (through the
hub, under `/watch/` and `/learn/`). There `desk` is fixed to the page's own desk: leave it out, and a body naming the
other desk is a 400 `{"error": "<reason>"}`. The response lists that one desk.
