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
is not 1, and hides any control whose feature is missing.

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
  busy line (Claude Code: `esc to interrupt`). Otherwise `idle`, or `unknown` when there is no readable pane.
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
  when a record has more than one block. `kind`: `text`, `thinking`, `tool`, or `notice` (a user text that the fleet
  mesh typed, such as `[fleet] message from ...`, or a hook or system reminder).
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
cursor. A missing pane gives `404 {"error":"no_pane"}`.

## Input (typed into the pane as the human)

### `POST /api/v1/lanes/<name>/input` with body `{"text": "...", "submit": true}`

- `200 {"ok": true, "detail": "typed"}`
- `409 {"error": "busy", "detail": "..."}` when nothing was sent: the pane's input box holds text, another write holds
  the pane lock, a person's key landed at the same moment, or the box did not take the text. `detail` is plain words
  to show the person. The text is never queued and never typed over the human's keys, so keep it.
- `409 {"error": "unsure", "detail": "..."}` when Enter was pressed on a Claude pane and the box did not react in time:
  the text may or may not have been sent, so look at the lane before sending it again.
- `404 {"error": "no_lane"}`, `404 {"error": "no_pane"}`, `422 {"error": "not_live"}`, `400 {"error": "empty"}`.

How: take `fleet_mesh._PaneLock(pane)`. Refuse when the box at the cursor is not empty (`fleet_mesh._box`). Deliver
with a bracketed paste for Claude panes and `send-keys -l` otherwise. Press Enter only after the box reads exactly
the text (whitespace squashed), and only when `submit` is true. This path is the human's own input, so it is not
subject to `FLEET_NO_TYPE_ROLES`: it may type into DECIDE's pane (Q339).

A Claude pane gets the text in pieces of at most 300 characters and 3 lines (issue #998, `lib/fleet_claude_box.py`).
Claude Code shows a bigger paste (over 800 characters, or 4 or more lines) as `[Pasted text #N]` and gives the model
that text inside a `<pasted_content>` tag, so it would not arrive as typed. After every piece the box must hold the text
so far and nothing else; blank lines, wrapped rows and a box that scrolls are read too. After Enter the box must let go
of the text. A send that fails takes its own text out again and leaves a person's keys: 4 to 9 s in most cases,
up to 14 s for the limit. When it can't tell the two apart, or the person goes on typing meanwhile, it deletes nothing
more, and `detail` says that part of the text may still be there. Control characters are dropped, blank lines around the text
too, and a tab becomes 4 spaces, as Claude Code makes it. A long text takes a moment: about 0.4 s for 1,200 characters and 5 s for the limit, 32,768. A client needs no shorter timeout.

### `POST /api/v1/lanes/<name>/keys` with body `{"keys": ["Enter", "C-c", {"literal": "y"}]}`

Raw-terminal keystrokes, sent as they are with no box check. Allowed names: `Enter Escape Tab BSpace Up Down Left
Right PageUp PageDown Home End C-c C-d C-l C-u C-r Space`. A literal is at most 512 characters. Anything else gets
`400 {"error":"bad_key"}`. The response is `{"ok": true}`.

## Calls (DECIDE)

### `GET /api/v1/calls`

```json
{"rev": "77ab", "decide": "DECIDE", "calls": [
  {"id": "Q342", "num": "342", "from": "DECIDE", "at": "2026-12-01T03:31:22Z", "question": "fleet UI plan Q7, cross-platform.",
   "summary": "Use one UI codebase on every platform?",
   "options": [{"letter": "a", "text": "build on that split", "rec": true, "downside": null},
               {"letter": "b", "text": "Tauri calls tmux directly", "rec": false, "downside": null}],
   "openedAt": "2026-12-01T03:31:22Z", "refreshedAt": null, "ageText": "asked 3h ago, not refreshed", "stale": false,
   "ttl": "24h", "dueAt": "2026-12-02T03:31:22Z", "subject": null, "sourceTag": null, "policy": null,
   "allow": ["pick", "edit", "own", "snooze", "refuse"]}],
 "snoozed": 1, "notify": true, "retries": [
  {"id": "Q340", "question": "Keep the old name?", "verbatim": "340a", "relayedTo": ["demo-api"], "badge": "failed"}]}
```

`summary` (#996): the asker's one plain sentence, up to 90 characters; null when the call has none.
Issue #140: `openedAt`, `refreshedAt` (null until the asker refreshes), `ageText` (`asked 3h ago, not refreshed`, or
`STALE: asked 5h ago, not refreshed, ttl 2h` past the TTL), `stale`, `ttl` (2h external, 24h local, or the asker's),
`dueAt`, and `subject` (`acme/widget#12 @ abc1234 (open)`, the PR an irreversible pick re-checks, else null).
`sourceTag` (Q385): where the call came from, `from probe`, `from listen`, `from watch`, `from human` or `from <lane>`
(`fleet_mesh.source_tag`); null for rows without a `source` and when the source is the asker itself.
`policy` (#552): the PR action policy row that prefilled the rec, `{row, action, letter, rule, askerRec, note?, body?}`
(`letter` null when no option offers the action); null when no row fit or the call has no PR facts. It only moved the
rec; nothing posts until the human picks.

The open rows of `decisions.jsonl` (`status: "open"`), oldest first. `options` comes from the stored `options`, or
from the question text when it is empty (`fleet_decisions.split_inline`, then `fleet_mesh.parse_option`). In that
case `question` is the stem. `rec` is a flag and never a position (#59).

For the card buttons (#985): `allow` is what the human may do with the call now, as on the older page (only `snooze` on a
call with conflicting versions, `snooze` and `refuse` once its facts changed). `snoozed` counts the hidden calls, which
are not in `calls`. `notify` is `decisions-ui.json`'s setting. `retries` lists answered calls whose relay is `failed` or
`queued`, newest first. An older hub sends none of these, and neither does one that can't read the store they come
from; the client then hides the buttons.

The buttons post to the older page's own routes, on the same origin with the same `X-Fleet-Token`, Host and Origin
checks, so both pages leave the same state. Errors are `{"error": "<sentence>"}` with 400, 404 or 409.

| Route | Body | Answer |
|---|---|---|
| `POST /decide/api/snooze` | `{"id": "Q342", "when": "1d"}` | `{"ok", "id", "snoozedUntil"}` |
| `POST /decide/api/retry` | `{"id": "Q340"}` | `{"ok", "id", "delivery", "status"}` |
| `POST /decide/api/refresh`; `GET` reads the last one | `{}` | `{"at", "request", "rows", "ungrounded", "errors"}` |
| `POST /decide/api/refresh/choose` | `{"id": "Q342", "choice": "B"}` | `{"ok", "id", "choice"}` |
| `POST /decide/api/refresh/confirm`, only after choosing B | `{"id": "Q342"}` | the recorded answer |

### `POST /api/v1/calls/<id>/answer` with body `{"letter": "a"}` or `{"text": "free form"}`

This types the answer into the pane of the `decide` desk, through the same path as `/input` with `submit: true`. A
letter types `<num><letter>` (`342a`). Text types `<id>: <text>` (`Q342: free form`), with line breaks as spaces. The response is `/input`'s, plus
`{"typed": "<what was typed>"}`. This route never writes the decisions log; DECIDE records the answer as it does for any
answer the human types (Q339). `404 {"error":"no_call"}` when the id is not open. `400 {"error":"bad_letter"}` when the
letter is not one of the call's options.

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
