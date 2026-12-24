# Fleet UI: user guide

The Fleet UI opens on one screen with three columns: what waits on you and your sessions, the chat with DECIDE, and
tokens, drafts, decisions and the wire to other fleets. One click or key further it shows every desk and lane as a chat
or a raw terminal, and over any screen the sign-in number in big type when AUTH shows one. It is a client of the hub (`fleet ui serve`), so it works as the desktop app or in any browser.

Refs #124. Spec and layout: [fleet-ui-spec.md](fleet-ui-spec.md). API: [api-v1.md](api-v1.md). App releases:
[release.md](release.md).

## Start it

```bash
fleet ui              # start the hub if it is not answering, then open the built app, else <hub>/app/ in the browser
fleet ui open         # the same, spelled out
fleet ui --browser    # skip the app: open <hub>/app/?t=<token> in the default browser
fleet ui page         # fetch the page of this version, ready built (installers and fleet update do it for you)
fleet ui build        # bun install + bun run build in ui/, then the Tauri app
fleet ui url          # the hub URL (token included) while the hub answers, else exit 3
```

- `fleet ui` runs only as the human. Inside a lane (any `FLEET_ROLE` set) it is refused with exit 4, because one
  token opens every tab, DECIDE's answers included.
- The hub starts detached and logs to `$FLEET_STATE/ui-serve.log`. It binds loopback only, on port 7343 unless
  `--port` or `$FLEET_STATE/app.json` `{"ports": {"ui": N}}` says otherwise.
- The page comes ready built with each kit release, so you don't need bun to open Fleet UI (#1021). When it is missing
  or old, `fleet ui` and the app look for the ready page of this version first, for half a minute at most, then build it
  with bun, then say how to install bun. With no network an old page still opens. `FLEET_UI_PAGES=off` fetches nothing.
- `fleet ui build` needs [bun](https://bun.sh), and Rust for the Tauri step. It looks for bun on `PATH`, then in
  `$BUN_INSTALL/bin`, `~/.bun/bin` and `~/.local/bin`, so the app finds it when opened from the Dock too (#1020). The web client lands in
  `ui/dist` (the hub serves it at `/app/`). The app lands outside the repo in `~/.cache/fleet-ui/target`
  (`CARGO_TARGET_DIR` overrides it). Without a build, `/app/` answers 503 with "run `fleet ui build`".
- `fleet update` brings the page of the new version. When it can't (no network, or you changed `ui/`), it prints the
  command (`fleet ui build --client`); `fleet ui` and the app from 0.3.0 on also do it before they open an old page.
  A failure keeps the old page. A hub that was already running keeps its old code until you restart it: stop it
  (Ctrl-C where it runs, or `kill $(lsof -tiTCP:7343 -sTCP:LISTEN)`), then `fleet ui`.
- Only the browser client, from this source: `fleet ui build --client --from-source`, then `fleet ui --browser`.
- Prebuilt apps for macOS, Windows and Linux come from the `ui-v*` GitHub Releases (unsigned, see
  [release.md](release.md)). The app finds or starts the hub on the machine running tmux.

## The main screen

| Column | Panels, each with its CLI command |
|---|---|
| Left | **Decisions**: the open calls first, each in two lines at most with its recommended answer, which one click picks. The answered ones fold into one line with their count. **Desks**: one row per desk, always in the same order, with its unread messages; one with a problem gives the whole reason in its row. With many calls or lanes, each list scrolls inside itself, so all three stay on screen. **Lanes**: one row per lane, a long name cut in the middle; a click opens its chat or terminal. **Call tools**, closed at the foot: Refresh all, Results, Notify and Retry. Its line says so when an answer was not delivered. |
| Centre | The chat with DECIDE: your words, its text, tables and bar charts, and an answer card per call. The box below types into DECIDE. Enter sends, Shift+Enter adds a line. |
| Right | **Tokens** used, **Drafts** by topic, each in two lines at most, with the number to type after `send` in front (`5`, or `5b` once its text changed; one without a number can't be sent yet, and says why on hover; a `copy` one says where to paste it, and you type `sent 5` after), and the **Wire**: messages with other fleets. |

- **Hover** a call or a draft to see all of it in the middle column, with a short version and its options just above the
  box. Move away and the chat is back. **Click** it, or press Enter on it, and it stays until you close it (the Close
  button or Escape) or open another; now its options are buttons. The box is never covered, and what you typed stays in
  it. The box goes to DECIDE as you typed it; "Answer Q12 in my own words" puts the call's number in front.
- The short version is the asker's own summary (`decision_open` `summary`). Without one it is the sentence of the call
  that asks something. For a draft it is the topic and the first line.
- An answer carries the version of the call you saw. If the call changed in the meantime, nothing is typed and the new
  call is shown.
- Nothing on this screen sends a draft. A click on one only puts `send N` in the box, for you to read and press Enter on.
- **Desks** at the top left, or Cmd/Ctrl+2, shows AUTH, ROUTE and DECIDE with their terminals. Cmd/Ctrl+1 comes back.
- The side columns get narrower down to a 1000 px window. Under 1000 px both share one column beside the chat. Under 640 px a call or
  draft you keep open takes the whole window; Close brings the lists back.
- An older hub has no chat route: the centre then shows DECIDE's plain chat, and a panel it can't fill says so.

## The tabs

The tab bar is on every screen but the main one.

| Tab | Shows |
|---|---|
| **HOME** (Cmd/Ctrl+1, the default) | The main screen, above. |
| **CMD** (Cmd/Ctrl+2) | AUTH, short, top left over ROUTE. DECIDE is the full right column, with the call cards above its chat. |
| **MTR** (only while the fleet runs WATCH or BROWSE) | WATCH and BROWSE side by side. |
| **LRN** (only while the fleet runs LEARN) | LEARN, full size. |
| one tab per live worker lane | The lane's chat or terminal, the composer, and the "tell ROUTE" box. |

- Cmd/Ctrl+1..9 picks a tab by its place in the bar. 1.0 retired WATCH, BROWSE and LEARN, so on a 1.x fleet the lanes
  start at 3. A fleet that still runs them keeps MTR and LRN, and its lanes start at 5.
- Each lane tab has a status dot: green pulsing = working, grey = idle, amber = waiting on you (it asked an open
  call), dim outline = parked or gone. A blue pill shows the lane's unread inbox count.
- Parked workers have no tab. A worker whose pane is gone keeps its tab, with a dim dot, until the roster drops it.
- Each pane header shows the name, role, CLI and activity.

## Chat view and the raw toggle

Every pane has a **Chat / Terminal** toggle in its header.

- **Chat** is built from the lane's Claude transcript. Tool calls and thinking collapse into "Work" groups with one
  line per tool; click a row to see the command, the output or the diff (+/- counts show in the row). A failed tool
  is marked red, a running one spins. The view follows the bottom; scroll up and a "jump to latest" chip brings it
  back.
- **Terminal** is the tmux pane itself, drawn with xterm.js and refreshed twice a second while it is on screen.
  Keys you press go to the pane (Enter, Escape, Tab, arrows, Ctrl+C and the other allowed keys, plus plain text).
- Codex and OpenCode lanes open in Terminal, because they have no Claude transcript. Claude lanes open in Chat.

## Typing into a lane

The composer under a lane's chat types into its tmux pane, as you would. Enter sends, Shift+Enter adds a new line.

- The text is typed only when the lane's input box is empty. If you (or a mesh wake) already have text in that box,
  the UI says the lane is busy, keeps your text, and types nothing.
- Enter is pressed only after the box reads back exactly your text. Long messages and blank lines are fine: up to 32,768
  characters arrive as one message, as you typed them.
- A message that was not sent stays in the composer, and the line above it says why. Your text is taken back out of the
  lane's own input box, so you can send again. If the line says part of it may still be there, clear that box first.
- Paste a picture and it shows small above the box, with a button to remove it. This works in the box to DECIDE and in
  every lane's box. Send it with text or alone, up to 5 at once (PNG, JPEG, GIF or WebP, 10 MB each). A message that was
  not sent keeps its pictures too. It works for Claude and Codex lanes; for another lane the line says so, and
  `fleet send LANE --image FILE` in a terminal hands it over as a file to open. An unsent picture is gone after a reload.

## Call cards (DECIDE)

On the CMD tab every open call shows as a card above DECIDE's chat, oldest first, with one button per option. The
recommended option says **(rec)**; that comes from the call's own rec flag, never from its position.

- A click types the short answer into DECIDE's pane, for example `901a`, and shows what it typed.
- The free-form box under the options types `Q901: <your text>` instead.
- DECIDE then records the answer the same way as when you type it in the pane. The UI never writes the decisions log.
- **Snooze 1d**, after the box, hides the call for a day, as `snooze 901` does in DECIDE's queue. A call that does not
  allow snoozing has no button.
- **Snooze until...**, beside it, hides the call until a time you pick: a few ready ones, or a box that takes the words
  `snooze 901 ...` takes in DECIDE (`3h`, `2d`, `mon 9am`, `17:30`). The page says the time back, in the time zone of the
  machine the hub runs on. A time it can't read, or one that is past, is said under the box and snoozes nothing. When
  other open calls have the same topic, a tick box snoozes them with it; only the calls you see go.
- With many open calls the cards scroll inside their own box, so DECIDE's chat keeps at least half the column.

A row of small buttons sits above the cards, and stays when no call is open:

- **Refresh all** sends ROUTE a message to have every live lane re-sync, then looks for answers given elsewhere and
  lists them. For each, **Keep A** leaves the call open; **Use B**, then **Confirm B**, records the found answer.
  **Results** shows the last list again.
- **Notify** asks the browser to allow a desktop notification per new call; a click on one opens the call. The desktop
  app sends its own, so there the button only says so.
- **N to retry** shows only when an answer did not reach its lane. It lists those answers, each with **Retry**.
- **+N snoozed** counts the calls that are hidden for now, and a click lists them (#1069): the question, who asked and
  when each comes back, soonest first. Calls put on the table with `later` or `fleet table call` are among them, also
  those that wait on something else than a time. **Bring back** puts a call among the open ones again; it answers
  nothing. A call that was answered or came back meanwhile keeps its row until you close the list, and the row says so.

An open draft on the main screen has **Snooze 1d** too (#1054). It puts the draft away for a day and sends nothing; the
Drafts list counts the snoozed ones, apart from the calls: a draft is not a call, and bringing one back makes a new card. Afterwards the draft needs a new card and a new `send N`.

These are the buttons of the older decisions page, on the same hub routes. That page stays at `/decide/`; there the count
stands beside the **Open** heading.

## Tell ROUTE

Each lane tab has a "tell ROUTE" box. It sends ROUTE a mesh message from you, `[ui, about <lane>] <text>`, the same
as `fleet send ROUTE ...`. Use it to ask for a park, a relaunch or a change of scope.

## The sign-in banner

While AUTH shows a sign-in number to match, a full-width banner with the number in big type covers every tab, with
the lane it is for and what the sign-in is. It goes away when the sign-in ends, or after `FLEET_UI_BANNER_SEC`
seconds (default 300).

## What the UI will never do

- It never launches, parks, stops or reopens a lane (Q341). Those stay ROUTE's; ask through "tell ROUTE".
- It never records your answer itself (Q339): a pick or free-form answer is typed into DECIDE's pane, and DECIDE
  records it. It never writes the auth log. Snooze, Retry, and Confirm B after a Refresh all do change the decisions
  store, through the same hub code as the older decisions page.
- It never types over text already in a lane's input box, and never queues text for later.
- It never listens beyond loopback. Remote use is `fleet app tunnel` (ssh -L).

The UI also checks the hub every 10 seconds (`/api/v1/health`). A hub that speaks another API version gets a "Hub
too old" bar; update the kit and restart `fleet ui`. A control whose feature the hub does not list is hidden: no
composer without `input`, no tell-ROUTE box without `tell`, no call cards without `answer`, no Chat/Terminal toggle
without `transcript` or `screen`, and a read-only terminal without `keys`.

Every write the UI makes is something you could do yourself: text into a pane, allowed keys into a pane, a message to
ROUTE, or `fleet decisions snooze`, `refresh` and `retry`.

## Troubleshooting

| You see | Do |
|---|---|
| The page still has the old look after an update | `fleet ui build --client`, then reload it |
| `/app/` says the client is not built | `fleet ui build --client` (the page only), or `fleet ui build` (the page and the app) |
| "The fleet page could not be built." | With "bun was not found": run the install line it shows, then open Fleet UI again. Anything else: run `fleet ui build --client` in a terminal and read its last lines |
| Windows: "Set up WSL to run the fleet." or "The fleet kit is not set up in WSL." | Follow the steps it shows; how the app finds the fleet in WSL, and why Windows is still unproven: [windows.md](windows.md) |
| `FAIL role <role> can't open the fleet UI` (exit 4) | You ran it inside a lane. Run it in your own shell. |
| "Hub too old", or a control is missing | The hub is older than the app. Update the kit (`fleet update`) and restart `fleet ui`. |
| The hub will not start | Read `$FLEET_STATE/ui-serve.log`. Another process may hold port 7343: pick one with `fleet ui serve --port N`. |
| "Not sent. ... input box is not empty" | Its input box holds text. Clear it in the pane, or switch to Terminal and type there. |

## Tests

```bash
python3 -m unittest test.test_ui_e2e -v        # contract shapes, /app/ assets, answer, input and tell on the fixture
FLEET_UI_E2E_BROWSER=/path/to/chromium FLEET_UI_E2E_SHOTS=/tmp/fleet-ui-shots \
  python3 -m unittest test.test_ui_e2e -v      # plus screenshots and the DECIDE layout check in a headless browser
cd ui && bun test && bun run build             # the client
```

The browser tier is local only and skipped when `FLEET_UI_E2E_BROWSER` is unset (CI). It starts its own headless
instance with a temp profile and a free debugging port, and stops it when the test ends. Point it at a Chromium-family
binary you do not browse with, such as a Playwright `chrome-headless-shell`. Every test runs on the fixture state and
the stub tmux, never on the live fleet.
