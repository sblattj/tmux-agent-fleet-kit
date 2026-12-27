# `--needs desktop`: a small app of our own that uses the Mac for one lane (issue #935)

Status: spec and build plan. Of the app only part A1 is built (`hands/`), and its watched test W1 has not been run; no
certificate was made and no permission changed. Of the
earlier design only B1 is on `main` (see "What happens to the code already written"). Rewritten 2026-12-27 after the
human chose (decisions desk, Q1621 b): "Build our own app that does the clicking itself, and give its tools only to the
desktop lane". It replaces the Terminal.app design (1a0ea5c0 and before) and the VM plan (branch
`docs/needs-desktop-vm-lane`).

S-T (simple translation): macOS keeps a list of apps that may see the screen (Screen Recording) and click or type
(Accessibility). This plan puts one tiny app of ours on that list. The agent asks the app to click; the app asks the
human, then clicks. The agent itself never gets the permission.

## The rules

1. **Only our app's own compiled code runs under the two permissions.** No shell, script, plugin or `claude` under it.
   The human grants both by hand; the kit never runs `tccutil` or reads or writes the TCC database.
2. **The human says yes before every action that changes something.** The first version asks for every click, key and
   typed text, not only for send, buy and delete. Sign-ins go to AUTH; the app refuses password fields.
3. **One desktop lane at a time.** The kit refuses a second launch, and the app accepts one session.
4. **The human's hands win.** Any real mouse or keyboard input stops the app mid-action, and `fleet stop` ends the
   session.

## Shape

```
desktop lane (normal fleet pane)            Fleet Hands.app (opened by the human, holds both permissions)
  claude                                      start window: "Lane X wants to use: TextEdit"  [Start]
   +- hands client (stdio MCP, Python)  --->  one Unix socket, one live session
      no permissions, no rules in it          gate -> ask window [Allow] [Not now] [Stop] -> wait for quiet -> act
```

- **The app**: Swift, one menu bar app, built with `swiftc` and `codesign` (the target Mac has the Command Line Tools
  and no Xcode). Fixed name, bundle id and path (`~/Applications/Fleet Hands.app`). Working name.
- **The client**: `lib/fleet_hands_mcp.py`, a plain stdio MCP server that passes calls to the socket. It is a child of
  the lane's `claude`, so it has no permission of its own from us.
- **The human opens the app** and quits it when done. The client never starts it. Started from Finder, Spotlight or
  `open`, an app is its own responsible process; started as a child of a terminal it would be charged to that
  terminal [S1].
- The app takes no option, environment variable or settings file that changes a rule. The lists of refused apps are
  compiled in.

**Tools, four**: `screenshot` (the front window of an allowed app, plus the app, window title and focused element),
`click`, `type`, `key`. Click points are in the coordinates of the last screenshot. `key` takes a short compiled-in list
(Return, Tab, Esc, arrows, Page Up and Down, Delete, and Cmd with A, C, V, X, Z or S), so no system-wide shortcut such
as Cmd+Space gets out of the allowed app.

### Session

The client connects when the lane first calls a tool. The app shows its start window with the lane name, the app list
and the calling process id. **The session is that one open connection**: Start binds it, and when it closes the session
is over. No token, no approval file. While a session is live a second connection is refused; a new one needs a new Start.
The client's name and app list are claims, which is why the human sees them before Start. During a session the menu bar
says which lane is watching which apps.

### Gate, in the app, in this order

1. No live session, or stopped: refuse.
2. The target app is not in the session's list: refuse. Always refused, whatever the list says: our own app, System
   Settings, terminals, password managers, Keychain Access.
3. A secure text field: refuse and say "sign-ins go to AUTH".
4. Name the target through Accessibility: app, window, role, title. No name: the window says so and shows a crop of the
   screen around the point.
5. `click`, `type`, `key`: show the ask window with the target, the action and the whole text to be typed. It floats and
   does not take the keyboard. One Allow is one action; unanswered for 60 s is a no. `screenshot` does not ask.
6. After Allow: wait for 1 s with no human input, bring the target window forward, check that the same element is still
   there, act. Element changed, or no quiet second within 20 s: refuse, and the lane asks again.

One call at a time: a second call during an ask is refused. Ask plus quiet stays under 90 s, because Claude Code moves an
MCP call that runs past two minutes to the background and keeps working [S4]; a late Allow would then act after the agent
has moved on. If the lane cancels the call, the client tells the app and the ask closes.

### Yield

Before each action, and between typed characters, the app reads
`CGEventSourceSecondsSinceLastEventType` for the hardware state. Fresh human input stops the action at once and the tool
answers how far it got ("typed 12 of 40 characters"). No watcher process, heartbeat or Esc. W1 measures whether the
app's own events count as input there; if they do, the fallback is an event tap that skips events carrying our own mark
(`kCGEventSourceUserData`), which may need a further permission (not settled from Apple's docs).

### Stop

`fleet stop` is the stop: it ends the pane's whole process tree (`stop_procs` and `reap_procs`, `lib/fleet_procs.sh`),
the client dies, the connection closes, and the app drops the open ask and stops typing. No desktop teardown code. Three
limits:

- The client must watch its stdin while a call is pending and exit when it closes; otherwise it can outlive `claude`.
- Park is a slow exit, not a stop: it can wait on `/compact` or refuse while something runs in the background.
- `fleet stop` refuses a lane whose pane is already gone. The client is normally gone by then too.

The quickest stop is the human's: Stop in the ask window or the menu, or quitting the app.

### Log

The app writes one line per call to `actions.jsonl` in its own Application Support folder: time, lane, tool, target,
answer, result. Typed text is logged by length only. The socket sits in the same folder, mode 0600.

## Who can use the app, and what stays open

What stops others:

- **Another lane**: the client is named only in the desktop lane's own launch MCP file. Not in the plugin, the gateway
  or the user's config.
- **Another user on the Mac**: the socket's file mode.
- **A script or program of the same user**: it can connect when no session is live, but gets a start window and nothing
  else until the human clicks Start, then an ask per click, key or text.
- **Loading code into the app**: `open --env` can hand any app an environment variable, so the app is signed with the
  hardened runtime and no entitlements. That turns on library validation, which should refuse a foreign library. A1
  tests it. (macOS should also ignore `DYLD_` variables for such an app; the same test covers both.)

What stays open, plainly:

- **Any program that itself holds Accessibility can skip our app or click for the human.** On the target Mac the fleet's
  usual terminal was found holding both permissions, so every lane started from it already has that reach. Until those
  are off, this app protects careful lanes from mistakes; it does not contain a bad one. This is choice 2 below.
- **The signing key.** If `codesign` was given "Always Allow" on the key, any program of the same user can sign a
  changed app that macOS takes for ours. Choose "Allow" each time instead.
- **The lane name is a claim.** A program that connects just when the human expects a lane could get the Start click. It
  then sees screenshots of the allowed apps without asking again; clicks, keys and text still ask.
- **The socket can be swapped.** A program of the same user could replace it, sit between lane and app, and read or fake
  screenshots. Clicks, keys and text still ask, in the app's own words.
- **Something could draw over the ask window.** Drawing a window needs no permission, so a program could hide the real
  text under its own. Reasoned, not tested.
- **Same user, same files.** Something could edit the client or the app's source before a build. The client has no
  rules in it; the source is read in review, and the human builds from a merged commit.
- The text on screen can mislead the agent. The ask window shows what macOS says the target is, not what the agent says.

## Use an existing one, or build?

**Build, and borrow the idea of a small app that holds the permissions behind a socket.** Read only on 2026-12-27; none
was run. Three things decide it: do the permissions stay with an app of ours, can the ask and the yield sit in that same
process, and does it build without Xcode?

| Project | What it is | Why not |
|---|---|---|
| `openclaw/Peekaboo` (MIT, Swift, active, one main author) | closest: a host app holds the permissions, clients connect over a socket, embeddable | checks callers by Apple Team ID, which a self-made certificate does not have (its bypass is documented for debug builds only); about 27 MB of Swift with an agent and a shell tool to trust; its CI uses Xcode; no per-action human yes seen in the docs read |
| `trycua/cua`, cua-driver (MIT, Rust, very active) | background clicking, made to be embedded; its standard mode is "promptless" and leaves most asking to the host app | the host app still has to be ours, with a large Rust driver under the permissions; we would write the ask, yield and session anyway |
| `vercel-labs/agent-desktop` (Apache-2.0, Rust, active) | 57 commands over MCP | the permissions go to whatever launches it; no human ask seen in its README |
| `TheGuyWithoutH/mac-computer-use` (MIT, one Swift file, small) | same kind of tools, builds with the Command Line Tools | same permission problem; useful to read for finding the element at a point and typing Unicode |
| `mediar-ai/mcp-server-macos-use` | Swift MCP server | no license reported |

The clicking itself is a small set of Apple calls. The part we need most, ask and yield in the process that holds the
permissions, is the part none of them showed.

## The certificate, and what the human does once

Why: macOS ties a permission to the app's signature. An ad hoc build counts as a new app every time [S2]; builds signed
with the same certificate and bundle id should count as one app.

1. Keychain Access > Certificate Assistant > Create a Certificate: name `Fleet Hands Signing`, type Self-Signed Root,
   certificate type Code Signing, Create.
2. Run the build script. When macOS asks about the key, enter the password and choose **Allow**, not Always Allow.
3. Open the app and turn on its two switches in System Settings > Privacy & Security: Screen Recording, and
   Accessibility (called "Device Control and Data Access" on macOS 27.0 to 27.2 [S5]).

**On a new build**: step 2 only; the switches should stay on. Kit updates that do not touch the app need nothing. A new
or expired certificate means step 3 again, and the default lifetime may be a year (not checked). macOS may also ask again
about Screen Recording from time to time, whatever we do.

Unverified until W1: that the switches survive a rebuild with a self-made certificate on macOS 27 (one third-party
project, skhd.zig, says so; two Apple forum threads, 857997 and 721745, could not be read), and that no extra trust step
is needed for `codesign` to accept it. On macOS 27.3 the Accessibility switch becomes "System & App Protection
Override" [S3]; nothing found says how it treats an app that is not notarized, so repeat W1 after that update.

## Two choices for the human

1. **Where the yes happens.** The goal says a DECIDE call. This spec proposes the app's own window for the first
   version: the human is sitting there watching, it is less code, and no file can forge it. A DECIDE answer reaches the
   app through files that any program of the same user can write. The DECIDE route comes later, for runs nobody watches
   (A6).
2. **The usual terminal's two permissions.** Off, or every lane in it can still see the screen and click without our
   app. Known cost: recording a window with `screencapture` from a lane stops working. The calls that put the front app
   back after browser work (`raise_app`, `lib/fleet_cdp_wake.py`, through System Events) may be affected; not tested.
   If the answer is "off", a desktop launch refuses while the launching terminal still holds either one. If it is "leave
   them on", the launch only warns, and "What stays open" holds in full.

## Trust levels

The goal wants watching to relax over time. Only level 0 is built first; the kit refuses a higher `desktop.trust` until
A7. Send, buy, delete and anything the app cannot name ask at every level.

| Level | Asks | Where | Quiet time | Human |
|---|---|---|---|---|
| 0 | every action that changes something | app window | 1 s | watches all of it |
| 1 | consequential actions and all typed text | app window | 20 s | watches the start |
| 2 | consequential actions | DECIDE | 10 s | looks in now and then |
| 3 | consequential actions | DECIDE | 5 s | need not watch |

Consequential: send, submit, post, buy, pay, delete, install, allow, confirm; Return, Space on a button and Cmd
shortcuts; a line break in typed text; any element with no name or one not on a short safe list (Cancel, Close, Back).
The human raises a level by looking at the log. Quiet time is short at level 0 because each action follows a fresh Allow;
from level 1 some actions come with no ask, so the app waits longer before it takes the mouse.

## Left out of the first version

DECIDE approvals and trust levels 1 to 3; word lists; `scroll` (it can move sliders, so it would have to ask; Page Down
does for now) and a separate "what is frontmost" tool (`screenshot` says it); drag, zoom, batches and app launching;
clicking in the background while the human works in another app; more than one session; notarization, an installer and
auto-update; a settings window; a hands-only tool list for the lane (its shell has no permission to borrow, once choice
2 is "off").

Browsers: the old "view only" limit belonged to Claude's built-in computer use and is gone. The app could click in a
signed-in browser if `desktop.apps` names it. First runs stay out of the browser; most web work stays with the browser
lane.

## What happens to the code already written

| Part | State | Now |
|---|---|---|
| B1 `d5397ba7` (merged in `1278d313`) | on `main` | **Stays**: `--needs desktop`, the launch lock, one lane at a time, `desktop.apps`, the roster field, no reopen, macOS 14+. **Goes** (A5): the minimum Claude version (it was for a hook setting), the look at `tmux -L fleet-desk`, the Terminal.app line in `fleet desktop check`, and the old wording in `bin/fleet`, `bin/fleet-goal`, `bin/fleet-lifecycle` and the README |
| B2a `5d0b9571` (branch) | not merged | **Do not merge.** The Terminal.app launch, desk tmux server, attach client, settings overlay and hands-only flags go. A5 may reuse parts of its test; its MCP file names only the fleet server, which a normal lane already has |
| B2b `d87fde3b` (branch) | not merged | **Do not merge.** The teardown and sweep go; ending the lane closes the connection |
| B3 gate, B5 watcher | not built | Replaced by the gate and yield in the app (A3, A4) |
| B4 DECIDE answer path | not built | Becomes A6 |
| B6, B7 | not built | The shims for `open`, `osascript` and tmux, and the settings-source work, go. What is left is a short guide, in A5 |
| Spike S1 | not run | Dropped. Its questions on the app's own clicks and idle time, and naming an element at a point, move to W1 |
| Q1305 a (switch Terminal.app on per session, shims) | answered | No longer needed. Terminal.app's two switches can stay off for good |

`main` accepts `--needs desktop` today with nothing behind it. A5 gives it the tools; until then no such lane should be
launched.

## Build split

Each part is 5 or less, has its own tests and refs #935. The order is a line: each needs the one before.

| Id | Work | Files | Tests | Size |
|---|---|---|---|---|
| A1 | The app with no socket: build and signing script, menu bar app, a window that shows both permissions, and one test button aimed at TextEdit (below) | new `hands/*.swift`, `hands/build.sh` | 1, 2 | 3 |
| **W1** | **First watched test** (below) | results into this doc | | 2 |
| A2 | Socket, session and start window, `screenshot`, the Python client | `hands/`, new `lib/fleet_hands_mcp.py` | 3, 4 | 4 |
| A3 | `click`, with the gate, ask window and log | `hands/`, `lib/fleet_hands_mcp.py` | 5 | 5 |
| A4 | `type`, `key` and the yield | `hands/`, `lib/fleet_hands_mcp.py` | 6 | 4 |
| **W2** | **Watched run in TextEdit** (below) | results into this doc | | 2 |
| A5 | Kit side: the desktop lane's MCP file adds the client with its lane and apps; the launch and `fleet desktop check` look at the launching terminal's two permissions (refuse or warn, by choice 2); refuse trust above 0; drop the B1 leftovers; short guide | `bin/fleet`, `bin/fleet-goal`, `bin/fleet-lifecycle`, `test/test_needs_desktop.sh`, new `docs/desktop-lane.md`, `README.md`, `INTERFACES.md` | 7, 8 | 4 |
| A6 (later) | DECIDE approvals: the client opens the call from the text the app wrote; the app checks the recorded answer for that exact action, once | `hands/`, `lib/fleet_hands_mcp.py`, `lib/fleet_mesh.py` | own | 5 |
| A7 (later) | Trust levels 1 to 3 and the consequential list | `hands/`, `bin/fleet` | own | 4 |

A release follows A5. A6 and A7 wait for some watched use and a go-ahead.

### W1, right after A1

The test button counts down 5 s with hands off, then, in an open TextEdit document: takes a picture of its window, names
the element at the window's center, clicks there, types one letter, and prints the idle time before and after the click
and the letter. The human makes the certificate, builds, opens the app from Finder, then:

1. **Control first**: with the switches off, press it. No picture, no name, no click, no letter. If something works
   anyway, the later passes prove nothing: stop and find out why.
2. Switches on: the picture shows TextEdit only, the element is named, the letter is there.
3. Did the click or the letter reset the idle time? This picks the yield method.
4. Change one line, build again: `codesign -d -r -` prints the same requirement for both builds, and the button still
   works without touching the switches.

If 4 fails, stop and report: every new build would then need the switches again.

### W2, after A4

The client is run by hand for a TextEdit document: Start; a click, some text and a key, each allowed; one "Not now"; the
mouse moved during typing (stops, with the right count); a System Settings click (refused); the client killed during
typing (stops, session over).

### Tests that need no permissions

macOS runners run the Swift ones; elsewhere they skip and say so. The gate takes its element source, idle clock and
event sender as inputs, and a separate test binary runs it with fakes on a socket in a temp folder. The real app has no
test mode.

1. The app builds with the Command Line Tools alone; an ad hoc signed copy carries the hardened runtime and no
   entitlements.
2. Started with `DYLD_INSERT_LIBRARIES` naming a test library, the app does not load it. Where macOS says System Integrity
   Protection is off this is skipped, so run it on a Mac that has it on before each new build of the app.
3. Session: nothing works before Start; a second connection is refused; closing the first ends the session; the next one
   needs a new Start.
4. Client against a fake socket (every OS): its tools, app not open, refused, connection lost, a cancel passed on; it
   exits when its stdin closes, also while a call is pending.
5. Gate, table-driven: each refusal in the order above; Allow works once; a changed element refuses; no answer is a no;
   a second call during an ask is refused; a cancelled ask can't be allowed.
6. Typing: input stops it with the right count; a dropped connection does too; a key not on the list is refused; typed
   text is never in the log.
7. Launch: the client is in the desktop lane's MCP file and in no other lane's; trust 1 is refused; a terminal that holds
   a permission (faked) refuses or warns; the kept B1 refusals still hold.
8. `fleet stop` and park end the client process; `test/test_privacy.sh`.

## Rejected

- **Terminal.app holds the permissions and runs `claude`** (the earlier design): everything that can start a program in
  Terminal.app gets them too, and the human has to flip switches for every run.
- **An app that wraps `claude`**: the permissions reach every child process, so swapping what `claude` loads is enough.
- **Giving the fleet's usual terminal the permissions**: every lane gets the whole Mac.
- **A disposable VM**: no signed-in apps, and no working side by side.

## Sources (read by 2026-12-27)

- S1 `trycua/cua`, `EMBEDDING.md` (how macOS picks the responsible app; `open` makes an app its own); Apple DTS forum
  thread 756510 (June 2024) on helper tools charged to the app that spawned them
- S2 Apple TN3127, Inside Code Signing: Requirements (revised 2024-04-02)
- S3 Apple Support 148830 (2026-12-14)
- S4 Claude Code docs, MCP: code.claude.com/docs/en/mcp (no date on page)
- S5 Claude Code docs, computer use: code.claude.com/docs/en/computer-use (no date on page)
- `man open` (`--env`), `man codesign` (`runtime`: library validation), CoreGraphics headers in the macOS SDK
  (`CGEventTypes.h`, `CGEventSource.h`)
- The repositories in the table above, and skhd.zig's code signing page, read on GitHub
- The usual terminal's permissions: the S1 spike lane's pre-checks, 2026-12-19 and 2026-12-27, and again 2026-12-27 from
  a lane's shell: `AXIsProcessTrusted` and `CGPreflightScreenCaptureAccess` both true (they read, they do not prompt)
