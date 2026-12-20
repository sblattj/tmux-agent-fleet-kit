# Fleet UI: spec, layout and build plan

Umbrella issue: #124. API contract: [api-v1.md](api-v1.md).

## What the human asked for (settled calls)

| Call | Answer |
|---|---|
| Q336 rendering | A rich chat view built from each lane's transcript (messages, collapsible tool calls, diffs). Input goes into the lane's tmux pane. Each tab has a raw-terminal toggle. Codex and OpenCode lanes start terminal-only. |
| Q337 layout | Since #989 the first tab is HOME, the three-column main screen ([README.md](README.md)), and CMD is second. Before: About 3 fixed tabs. **CMD** = ROUTE and DECIDE side by side, the default tab 0. **MTR** = WATCH and BROWSE. **LRN** = LEARN, full screen. MTR and LRN show only while the fleet still runs their desks, which 1.0 retired (#984). Lane tabs follow: large, clickable, each with a status dot and an unread count. |
| Q338 AUTH | CMD has a short AUTH pane top left over ROUTE, with DECIDE as the full right column (today's deskA). A big sign-in-number banner shows over any tab. |
| Q339 calls | Open DECIDE calls render as cards with one button per option, (rec) marked. A click types the short answer (`339a`) into DECIDE's pane. A text box takes free-form answers. Never write the decisions log directly. |
| Q340 home | A `ui/` folder in the kit, opened with `fleet ui`, built with bun + Tauri 2. Public repo rules apply: issue first, no AI trailers, `test/test_privacy.sh` green. |
| Q341 controls | The UI never launches, parks or stops lanes. Each lane tab has a "tell ROUTE" box. |
| Q342 platform | The server is the existing hub, `fleet ui serve`. It runs next to tmux (Mac, Linux, WSL2). The Tauri app is a thin client on any OS, in `ui/src-tauri` (it replaced `app/desk-ui`). A browser client comes free. |
| Q343 repo | One repo, the kit. The app has its own release line on `ui-v*` tags, with CI builds for Mac, Windows and Linux. The hub stays in the kit's `v0.x` releases. |

## Architecture

```
 tmux panes, roster.json, inbox/, decisions.jsonl, auth/auth-log.jsonl, ~/.claude/projects/*/<sid>.jsonl
                     |  (read; pane writes only via /input, /keys, /answer)
   lib/fleet_ui.py hub (python3 stdlib, loopback, one token)  --  existing desk tabs /decide/ /learn/ /watch/ /route/
        |-- /api/v1/*  -> lib/fleet_ui_api.py router -> fleet_ui_{lanes,transcript,input,calls,authbanner}.py
        |-- /app/      -> ui/dist (the built web client, token injected into index.html)
                     |
   ui/  web client (bun, Vite, React, TypeScript)   <- a browser, or
   ui/src-tauri  Tauri 2 shell: finds or starts the hub (`fleet ui url --json` / `fleet ui serve`), opens a window on <hub>/app/?t=<token>
```

Why the window navigates to the hub page instead of bundling the client into Tauri: the hub refuses cross-origin
POSTs, a `tauri://` page cannot reach it without loosening that rule, and the same page then works in any browser,
over `fleet app tunnel`, and on Windows against a hub in WSL2.

### `fleet ui` stays compatible

- `fleet ui serve [...]` and `fleet ui url [...]` are unchanged, as are the `fleet decisions|learn|watch serve`
  aliases.
- Bare `fleet ui` (it printed help and exited 2 before) now opens the UI. It starts the hub when it is not answering,
  then opens the built app when there is one, else opens `<hub>/app/` in the default browser. `fleet ui open` is the
  same verb, spelled out. `fleet ui build` runs `bun install` and `bun run build` in `ui/`, then the Tauri build. The
  Cargo target dir stays outside the repo (`~/.cache/fleet-ui/target`), because the privacy lint scans the whole
  tree.
- `fleet app ...` keeps working through the migration. The `tauri` lane moves `app/desk-ui` into `ui/src-tauri`,
  keeps every `fleet app` verb working, and points `fleet app build|open` at the new app.

## Directory layout

```
lib/fleet_ui.py              hub (lead): /api/v1 and /app/ mounts, bare `fleet ui` / open / build
lib/fleet_ui_api.py          router (lead): (method, path) -> module function, ETag/304, JSON errors, features list
lib/fleet_ui_lanes.py        GET /lanes                                    lane: api-lanes
lib/fleet_ui_transcript.py   GET /lanes/<n>/transcript                     lane: api-transcript
lib/fleet_ui_input.py        GET /screen, POST /input, /keys, /tell        lane: api-input
lib/fleet_ui_calls.py        GET /calls, POST /calls/<id>/answer           lane: api-calls-auth
lib/fleet_ui_authbanner.py   GET /auth                                     lane: api-calls-auth
test/ui_harness.py           (lead) temp FLEET_STATE copy of the fixture, stub tmux on PATH, hub start/stop, token client
test/ui_shape.py             (lead) assert_shape(actual, example): keys and JSON types, recursively
test/fixtures/ui/state/      fixture fleet state dir (roster, inbox, decisions, auth log); see "Test harness"
test/fixtures/ui/claude-projects/<slug>/<sid>.jsonl   synthetic Claude transcripts
test/fixtures/ui/api/*.json  contract example responses (one per GET endpoint)
test/stubs/tmux-ui/tmux      stub tmux: reads panes from $FLEET_UI_TMUX_FIXTURE, logs writes to $FLEET_UI_TMUX_LOG
ui/package.json bun.lock tsconfig.json vite.config.ts index.html
ui/src/main.tsx App.tsx      (lead) mount, tab state, polling wiring
ui/src/api/                  (lead) types.ts (contract mirror), client.ts (token, fetch, ETag, poll), mock.ts (fixture-backed)
ui/src/shell/                TabBar, Cmd/Mtr/Lrn layouts, LaneTab, StatusDot, AuthBanner, Pane frame      lane: fe-shell
ui/src/chat/                 ChatView, MessageRow, ToolCall (collapsible, grouped), DiffView, Markdown    lane: fe-chat
ui/src/compose/              Composer (to /input), TellRoute (to /tell)                                 lane: fe-compose
ui/src/calls/                CallCards (to /answer)                                                     lane: fe-compose
ui/src/terminal/             TerminalView (xterm.js on /screen, keys to /keys), RawToggle               lane: fe-term
ui/src/styles/tokens.css     (lead) colours, sizes, fonts; owners add their own *.css next to their components
ui/src-tauri/                Tauri 2 shell                                                              lane: tauri
.github/workflows/ui-release.yml  ui-v* builds (macOS, Windows, Linux) and the GitHub Release            lane: ui-release
ui/VERSION                   the app's version (ui-v* line), separate from the kit's VERSION            lane: ui-release
docs/ui/                     (lead) spec and contract; user docs by lane: ui-e2e
```

Each placeholder component in the scaffold has its final props (below). An owner replaces the inside of their own
files and keeps the exported name and props. A props change goes through the lead.

```ts
// ui/src/chat/ChatView.tsx
export function ChatView(p: { lane: string; api: Api }): JSX.Element
// ui/src/terminal/TerminalView.tsx
export function TerminalView(p: { lane: string; api: Api; active: boolean }): JSX.Element
// ui/src/compose/Composer.tsx
export function Composer(p: { lane: string; api: Api; disabled?: boolean }): JSX.Element
// ui/src/compose/TellRoute.tsx
export function TellRoute(p: { lane: string | null; api: Api }): JSX.Element
// ui/src/calls/CallCards.tsx
export function CallCards(p: { calls: Call[]; api: Api; tools?: CallTools }): JSX.Element
// ui/src/shell/AuthBanner.tsx
export function AuthBanner(p: { auth: AuthState | null }): JSX.Element | null
// ui/src/shell/TabBar.tsx
export function TabBar(p: { tabs: TabSpec[]; active: string; onPick: (id: string) => void }): JSX.Element
// ui/src/shell/Workspace.tsx  (the body for the active tab: CMD, MTR, LRN or one lane)
export function Workspace(p: { tab: TabSpec; lanes: LanesState; calls: Call[]; api: Api }): JSX.Element
```

## Look and behaviour

T3 Code patterns used as reference only (no code or assets copied):
- One timeline per lane. Consecutive tool calls and thinking collapse into a single "work" group showing a one-line
  row per tool. A click expands the row to show the command, the output or the diff. Thinking shows a one-line
  preview.
- The timeline follows the bottom while the lane works. Scrolling up releases it, and a "jump to latest" chip
  brings it back.
- Diffs show inline in the tool row (unified, with +/- counts in the collapsed row). The full view is a click away.
- Composer at the bottom. Enter sends, Shift+Enter adds a new line. After a failed send a line above the
  box says in plain words that it was not sent and why, and the text stays in the box.
- Status dots: green pulsing = working, grey = idle, amber = waiting on you, dim outline = parked or gone. The unread
  count is a pill on the tab.
- Tabs: at least 44 px tall, large type, a keyboard shortcut per tab (Cmd/Ctrl+1..9), the CMD/MTR/LRN tabs (MTR and LRN
  only while the fleet runs their desks, #984) first
  and visually set apart.
- Each pane has a header (name, role, CLI, activity) and a chat/terminal toggle. CMD's AUTH pane is short (about a
  quarter of the height). DECIDE's column shows the call cards above DECIDE's own chat.
- The AUTH banner is a full-width bar over everything, with the number at about 96 px, the lane it is for and what
  the sign-in is.

## Test harness (builders never touch live state)

- Run tests with `python3 -m unittest test.test_ui_<x> -v` from the kit root, and `cd ui && bun test`.
- `test/ui_harness.py` gives each test a temp copy of `test/fixtures/ui/state/` as `FLEET_STATE`, points
  `FLEET_UI_CLAUDE_PROJECTS` at a temp copy of `test/fixtures/ui/claude-projects/`, puts `test/stubs/tmux-ui` first on
  `PATH`, and drops every `FLEET_*`, `TMUX*` and `CLAUDE_CODE_*` variable (the hub refuses any `FLEET_ROLE`, so
  builder lanes, which run as workers, can still run it). `Hub()` starts `lib/fleet_ui.py serve --port 0` on that env
  and gives `get(path)` and `post(path, body)` with the token. It polls until `ui.url` holds a whole URL (port and
  token), bounded at 90 s, so a hub started under heavy parallel load is waited for, not misread; the hub writes that
  file atomically (temp file, then rename). A test that needs a built client sets `FLEET_UI_DIST` to a fake build in
  its own temp dir, never the checkout's shared `ui/dist`.
- The stub tmux answers `capture-pane` and `display-message` from `$FLEET_UI_TMUX_FIXTURE` (a JSON map of pane id to
  screen lines, size and cursor). It records `send-keys`, `set-buffer` and `paste-buffer` to `$FLEET_UI_TMUX_LOG`
  (JSON lines), and applies pasted or literal text to the pane's input row, so the box checks see it. `list-panes -a`
  lists the fixture's panes.
- Fixtures are synthetic: no home paths, no real names, no em dash (`test/test_privacy.sh` scans the whole tree).
  `node_modules/`, `ui/dist/` and Cargo `target/` are gitignored. The privacy lint skips directories with those
  three names (the scaffold adds `--exclude-dir` for each), and the Cargo target dir lives outside the repo anyway.
- Never point a test at `~/.local/state/fleet` or `~/.claude/projects`. A live smoke check is for the lead only, at
  integration, and is read-only (`GET` endpoints only).

## Build lanes

Every lane: branch from `main` once the scaffold is on it. Work in a worktree
`~/.wt/tmux-agent-fleet-kit/<lane>` on branch `feature/fleet-ui-<lane>`. Reference `refs #124` in commits, with no
AI trailers (core.hooksPath on). Edit only the files you own. Push your branch. Do not merge; the lead lands branches
in wave order. The gate is `test/test_privacy.sh` plus your own tests, green. The ownership table above is binding.

The lane list with acceptance tests is in the split message to ROUTE. It is also kept in `docs/ui/lanes.md`.
