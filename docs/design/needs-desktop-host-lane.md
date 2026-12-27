# `--needs desktop`: computer use on the human's own Mac (issue #935)

Status: spec and build plan only. Nothing here is built, installed, granted or turned on. It replaces the disposable
VM plan (`docs/design/needs-desktop-vm-lane.md` on branch `docs/needs-desktop-vm-lane`, f9f011a2), which stays
unmerged as the rejected alternative.

S-T (simple translation): "computer use" is the model looking at screenshots and sending clicks and keystrokes.
"TCC" is macOS's privacy gatekeeper (System Settings > Privacy & Security), the list of apps allowed to see the
screen (Screen Recording) or click and type (Accessibility).

## Why the host, not a VM

The human's words when the VM plan was turned down: most of the work is an agent using the actual Mac, a sandbox
browser gets caught by bot detection and can't sign in to anything, and the point is to work side by side and watch
what the agent does, watching more at first and less once trust is built. So the lane runs on the real Mac, in the
real signed-in apps, and the safety comes from the rules below instead of a VM boundary.

Limit found 2026-12-27: computer use can look at a browser but not click or type in it [D1][D3]. So this lane covers
signed-in desktop apps. Signed-in websites, which were a large part of the reason above, need the existing browser lane.

## The four rules

1. **One terminal app holds the only grants.** A dedicated terminal app (Terminal.app, below) is the only app with
   Screen Recording and Accessibility. The human grants both by hand in System Settings; the kit never runs
   `tccutil`, never writes a TCC database, never opens the grant panes for him. The fleet's usual terminal stays
   ungranted, so lanes in it cannot use computer use.
2. **A DECIDE call before every consequential action, at every trust level.** Send, submit, buy or pay, delete,
   install, change a setting, grant a permission, and any click on an element the gate cannot name. Sign-ins never
   happen in the desktop lane; they go to AUTH (`fleet auth ask`), and the lane waits.
3. **One desktop lane at a time.** Computer use already holds one lock per machine [D1]; the kit refuses a second
   `--needs desktop` launch, under a lock, before it starts anything.
4. **Yield to the human, and `fleet stop` halts it.** When the human types or moves the mouse, the lane's turn is
   stopped at once (hidden apps come back) and it does not act again until the input has been quiet for the trust
   level's quiet time. `fleet stop` ends it from outside, even when its fleet pane is gone.

Trust levels relax how much the human is expected to watch and which harmless actions need a call; they never relax
rule 2.

**Rule 1 does not hold on the target Mac yet.** The spike's pre-check (2026-12-19, again 2026-12-27) found that the
fleet's usual terminal already holds both permissions, and the human chose to leave it on for the spike. Until it is
switched off, lanes in that terminal have the same reach, the Terminal.app switches protect little, and turning
computer use on allows it in all projects [D1]. The grant guide needs a step for it, and `fleet desktop check` should
report the usual terminal's state, not only Terminal.app's.

## What exists today (traced at 83cb81cd)

1. `bin/fleet:1141` (cmd_launch) collects `--needs` values into a comma list.
2. `bin/fleet:1202` (cmd_launch) loops over them; `browser` and `monitor` are accepted and anything else dies at
   `:1206` (`unknown --needs X (browser, monitor)`).
3. `bin/fleet:1260` and `:1284`: `monitor` picks Claude for an implicit CLI and refuses an explicit non-Claude one.
   `desktop` follows the same rule.
4. `bin/fleet:2141` runs `browser_preflight` for `browser`; `desktop` gets its own preflight.
5. `bin/fleet:2471` writes `needs` onto the roster row (`roster_merge`).
6. `lib/fleet_move.py:177` refuses to move a lane with `needs` off Claude; `:229` passes `--needs` again.
7. Settings come from the role: `bin/fleet:1809` and `:1845` build the lane settings from `roles/<role>.claude.json`.
   Role files already carry PreToolUse hooks (`roles/route.claude.json`), but behind
   `[ -z "${FLEET_MESH:-}" ] || exec ...`, which exits 0 with no decision when `FLEET_MESH` is unset. The desktop gate
   must not copy that guard.
8. Probe lanes already run with a cut-down tool list: `--tools Read,Grep,Glob,WebFetch --strict-mcp-config
   --mcp-config <file>` (`bin/fleet:1871`). The desktop lane uses the same mechanism.
9. Every lane pane lives on one fleet tmux socket (`SOCKET`, `bin/fleet:343`; `tm()`, `:398`).
10. `cmd_stop` (`bin/fleet:3476`) dies early when the pane is gone, belongs to something else or is unknown, before
    any side effect; then it kills the pane's process tree (`stop_lane_pane`, `:3451`). `cmd_park`
    (`bin/fleet-lifecycle:2590`) and `cmd_cleanup` (`bin/fleet-lifecycle:3366`) also end lanes.
11. The kit's tmux guard is a PATH shim, `lib/pr-shim/tmux`, plus `lib/fleet_role_guard.py`; it refuses kill
    commands only, and a tmux called by full path is not covered.

Dependency, not part of this build: `cmd_reopen` (`bin/fleet-lifecycle:3098`) re-passes `--keep-tools` but not
`--needs`. Lane `kit-reopen-keeps-needs-q731` owns that fix. Until it lands, B1 refuses a reopen of a desktop lane.

## Facts this design rests on

Read 2026-12-18 from the Claude Code docs [D1][D2] and checked on the target Mac (macOS 27.2.1, Claude Code 2.1.353):

- Computer use is a built-in MCP server, `computer-use`, off by default, turned on in `/mcp`. It needs macOS 14+, an
  interactive session (no `-p`), and a Pro, Max or Ultra plan (public beta on Team and Enterprise) [D1].
- It needs Accessibility and Screen Recording for "your terminal app". On macOS 27.3+ the Accessibility step goes
  through "System & App Protection Override" and "Override System Protections", "which lets your terminal app control
  your whole Mac"; on 27.0 to 27.2 the pane is "Device Control and Data Access" [D1]. The target Mac is on 27.2.1.
- "Only one session at a time can use your computer." The lock is taken at the first action and released when the
  session exits [D1].
- Per-app approval: "Allow for this session" or "Deny" [D1].
- Two modes (docs re-read 2026-12-27) [D1]. **Background**: on macOS 15+ with Claude Code 2.1.340+, "you can keep
  using your Mac while Claude works in the background". **Full control**: the fallback, and what it asks for when it
  needs the whole screen; other visible apps are hidden and come back when the turn ends. The terminal window is left
  out of screenshots. `Esc` in the terminal stops the turn; `Ctrl+C` if it keeps going. So side by side can mean both
  working at once in background mode, and means taking turns in full control. Yield (rule 4) stays for both. Which
  mode a desktop lane gets is recorded with spike question 3.
- Control is capped by app type and can't be changed: browsers and trading platforms are view only, terminals and IDEs
  click only, most other apps full [D1][D3]. **So a desktop lane can't click or type in a browser through computer use.**
  Web work in the human's signed-in browser stays with a `--needs browser` lane.
- PreToolUse hooks fire on MCP tools, matched by a regex such as `mcp__computer-use__.*`; a hook can allow, deny, ask
  or defer, and exit code 2 blocks the call [D2].
- **A PreToolUse hook that times out (600 s default) or exits with a code other than 0 or 2 does not block the call,
  unless the hook sets `"onFailure": "block"`** [D2]. So the gate never waits on a person inside the hook.
- Tool names found in the 2.1.353 binary: `mcp__computer-use__` + `screenshot`, `zoom`, `left_click`, `type`, `key`,
  `request_access`, `computer_batch`, `app_click`, `app_type`, `app_key`. The list may be partial, so the gate denies
  any name it does not know.
- TCC responsibility: macOS charges a process's grants to its "responsible" app, inherited through fork and exec. On
  the target Mac, `responsibility_get_pid_responsible_for_pid` on the fleet's tmux server (parent pid 1, daemonized)
  and on a lane's shell both return the app that started that server. So a tmux server started from Terminal.app
  charges every process in it to Terminal.app. That includes any shell, script or MCP server the lane could start,
  which is why the lane gets no shell (below).
- Human input can be read with no grant: `ioreg -c IOHIDSystem` (`HIDIdleTime`) and
  `CGEventSourceSecondsSinceLastEventType` both returned the idle time from a lane with no Input Monitoring.
  Whether the agent's own synthetic clicks reset them is unmeasured (spike question 4).

## Shape

```
fleet tmux server (usual terminal, no grants)        desk tmux server  tmux -L fleet-desk
---------------------------------------------        (started from Terminal.app, holds both grants)
lane pane: tmux -L fleet-desk attach -t =<lane>  ---> session <lane>: claude, hands only
   wakes, send-keys  ------------------------------->   tools: Read + fleet MCP + computer-use, nothing else
                                                        PreToolUse (all tools) -> lib/fleet_desktop_gate.py
fleet stop / park / cleanup / tick --> desktop teardown (roster-keyed, runs even with no pane)
fleet_desktop_watch.py: idle poller, dead-man on the fleet pane --> Esc into <lane>, yield flag
gate --> decision_open path (the gate writes the call, not the model) --> DECIDE --> approval row
```

- **Dedicated terminal: Terminal.app.** It ships with macOS (`/System/Applications/Utilities/Terminal.app`), so
  nothing is installed. The fleet's usual terminal is never granted.
- **Own tmux server.** The fleet's tmux server is charged to the usual terminal, so the desktop lane cannot live in
  it. The launcher runs `open -a Terminal <kit script>`; the script exports the lane's env (`FLEET_MESH`,
  `FLEET_STATE`, the lane name) and starts `tmux -L fleet-desk new-session -d -s <lane>` running the lane's launch
  command. That server, and `claude` in it, are charged to Terminal.app.
- **The fleet pane is a client.** The lane's pane in the fleet layout runs `tmux -L fleet-desk attach -t =<lane>`, so
  the human watches it in the fleet window, and wakes and `send-keys` reach the lane through the client. Whether the
  mesh's pane-state and capture code accepts an attach client in place of `claude` is checked in B2's tests; whether
  computer use hides the fleet's terminal during a turn is spike question 3 (if it does, the human watches the
  Terminal.app window instead).
- **Hands only.** The desktop lane runs with `--tools Read --strict-mcp-config --mcp-config <file>` naming only the
  fleet MCP server and `computer-use` (the probe mechanism, item 8). No Bash, no Edit or Write, no other MCP server,
  so nothing in the lane can call `osascript`, `screencapture` or CGEvent outside the gate, and nothing in it can
  write the gate's files or its own trust level. Shell or file work the task needs goes to a partner worker lane
  through ROUTE. The gate hook covers every tool (matcher `.*`) and denies anything that is not Read, a fleet tool or
  a known computer-use tool, as a second wall. Whether `--strict-mcp-config` still allows the built-in
  `computer-use` server is spike question 2.
- **Pinned at launch.** Trust level and `desktop.apps` are read from the goal file once, at launch, and written to
  `$FLEET_STATE/desktop/<lane>/launch.json`. The gate reads only that file. A change needs a relaunch, which goes
  through ROUTE.

## Residual risk: Terminal.app's grants are per app, not per lane

Granting Terminal.app means any process charged to Terminal.app has whole-Mac control. Another lane, or any process
of the same macOS user, can run `open -a Terminal <script>` (or `osascript` telling Terminal to run a command) and
get a process charged to Terminal.app, outside every gate. A same-user guard cannot close this: a PATH shim for
`open` and `osascript` stops a careless call, not a determined one, and a full-path call skips it (as with tmux,
item 11). The ways to shrink it:

- The human turns Terminal.app's two switches on only while a desktop lane runs, and off after. The grant row stays in
  the list, so turning it back on is two clicks. `fleet desktop check` and the launcher's preflight report whether
  the switches are on, by asking the lane's `claude`, never by reading the TCC database.
- The same hole exists through the desk tmux socket (`tmux -L fleet-desk new-window <cmd>`) and through anything the
  desktop `claude` loads from the user's own files, such as a hook in the user settings: the B2a branch passes no
  `--setting-sources`, so user settings load. The two shims cover neither; B7 below does what it can. Both close when the switches go
  off; teardown also ends the desk server.
- Best-effort shims for `open -a Terminal` and `osascript ... Terminal` in other lanes' PATH, which log and refuse.
- Same user, same files: a partner worker lane with a shell could also write `approvals/` or `launch.json`. The
  gate's cross-check against the decisions log (Action gate) raises the bar, but the decisions log is the same
  user's file too. The shims above, and the switches being off between sessions, are what limit this.
- A separate macOS user would contain it, but that user would not have the human's signed-in apps, which is the
  whole reason for a host lane.

Decided 2026-12-27 (decisions-desk call 1, answer a): the first two. The human flips the switches per session, the kit
checks and reports their state, and the shims are best effort. The separate user is turned down.

## Action gate (rule 2)

`lib/fleet_desktop_gate.py`, a PreToolUse hook with matcher `.*`, in a settings overlay
`roles/desktop.need.claude.json` that the launcher merges onto the lane's role settings when `--needs desktop` is set
(so the worker role's own guards stay). The hook command runs the kit's absolute path, set at launch, with no
`FLEET_MESH` guard, and sets `"onFailure": "block"`; preflight refuses a Claude Code version that predates
`onFailure`. Every decision is immediate, in this order:

1. Not Read, a fleet MCP tool or a known computer-use tool: deny.
2. Yield flag on, or the watcher's heartbeat older than 2 s: deny every computer-use tool but `screenshot`.
3. `request_access`: allow only for an app in the pinned `desktop.apps`; deny any other app, and terminals, Finder
   and System Settings always.
4. `screenshot` and `zoom`: allow.
5. `computer_batch`: unpacked; an inner action it cannot parse or does not know denies the batch; at levels 0 and 1
   any inner action that changes something denies the batch ("one action per call"); at levels 2 and 3 each inner
   action is judged by steps 6 and 7 and the batch is allowed only if all of them would be.
6. Name the target. The gate runs under Terminal.app's grants too (it is a child of the lane's `claude`), so it reads
   the Accessibility tree: for a click, the element at the point (`AXUIElementCopyElementAtPosition`), for a key or
   typed text, the focused element; it records the app, role, title and label. An action is **consequential** when:
   the element's title or label matches the rule-2 word list (Send, Submit, Post, Reply, Buy, Pay, Order, Checkout,
   Delete, Remove, Trash, Erase, Install, Allow, Grant, Sign in, Log in, Confirm, Save in settings panes, and more in
   `lib/fleet_desktop_words.txt`); the key is Return, Enter, Cmd+Return, Space on a button, or a Cmd shortcut; the
   typed text holds a newline; the app is System Settings, a terminal, Finder or a password field; **the gate
   cannot name the element** (no AX result); or the element is a button, link, menu item, checkbox or toolbar item
   whose title is empty or not on the short safe list (`lib/fleet_desktop_safe.txt`: Cancel, Close, Back and a few
   more). So an icon-only Send, a localized label or an unlisted word such as Archive or Transfer still asks.
7. Look up an approval for this exact action (tool name plus a hash of its input plus the named target) in
   `$FLEET_STATE/desktop/<lane>/approvals/`. If an unused, unexpired approval exists, claim it with an atomic rename
   (so one approval allows one call), then allow. If there is none, open or refresh the call and deny. The deny
   reason tells the model to wait for the fleet's answer line and then retry the same action.

Which actions need a call at each level:

| Level | Needs a DECIDE call | Watching expected | Quiet time after human input |
|---|---|---|---|
| 0 watched | every action that changes anything | yes, the whole run | 30 s |
| 1 guided | consequential, plus every typed string and every click outside `desktop.apps` | at the start of each task | 20 s |
| 2 trusted | consequential | spot checks | 10 s |
| 3 relaxed | consequential | not required | 5 s |

The gate, not the model, opens the call (through the same code path as the fleet-mesh `decision_open` tool, `lib/fleet_mesh.py`, as the lane): the question names
the app, the element's role and title, the action, and the typed text in full (the human must see what will be sent),
with a fresh screenshot the gate takes (`screencapture`, under the same grant) attached. Repeats of the same action
reuse the open call. When the human's own typed yes is recorded (the answer's `via` is the desk UI, not a lane's or DECIDE's own
`decision_answer`; `answer_fence`, `lib/fleet_mesh.py:7832`, allows both), the answer path writes the approval file
the gate looks up (B4). The file carries the call id, and the gate checks that id against the decisions log as a
human-typed yes for the same action hash before it allows. An
approval is single-use and expires after 10 minutes.

## Yield (rule 4)

`lib/fleet_desktop_watch.py` runs beside the lane (started by the launch script, ended by the teardown). Every
250 ms it reads the HID idle time (no grant needed) and writes a heartbeat.

- Human input: set the yield flag, send `Esc` to the lane's pane on `-L fleet-desk` (this ends the turn, which also
  stops a `computer_batch` that is part way through, and brings the hidden apps back [D1]), log it, and tell the lane
  in its inbox.
- Quiet for the level's quiet time: clear the flag and send the lane "resume" through the mesh.
- The agent's own input: the gate records a timestamp for each allowed action that changes something (not for
  screenshots); input in the 300 ms after such an action is the agent's own. Spike question 4 measures whether
  synthetic events reset the idle counters at all; if they do not, the window goes.
- Dead-man: if the lane's fleet pane is gone or the fleet tmux server is down, the watcher runs the teardown.
- A dead watcher is a stale heartbeat, and step 3 of the gate denies.

## Kill paths

A desktop teardown, `desktop_teardown <lane>`, keyed on the roster's `needs` and the `fleet-desk` session, not on the
pane: kill session `=<lane>` on `-L fleet-desk` (named socket), wait for the lane's `claude` pid to exit (bounded,
then SIGKILL by pid), stop the watcher, release the one-lane lock. The session exit releases the computer-use lock
[D1]. It runs:

1. First in `cmd_stop`, before the pane-state checks that can die, so `fleet stop` halts a desktop lane whose fleet
   pane is gone.
2. In `cmd_park`, before it closes the pane.
3. In `fleet cleanup` and `fleet tick`, for any `fleet-desk` session with no live roster row.
4. From the watcher's dead-man.

The human also has `Esc` or `Ctrl+C` in either window [D1], and turning off Terminal.app's switches stops every
session for good. A reopen starts a fresh session (the lock and the app approvals are per session).

## What gets logged

`$FLEET_STATE/desktop/<lane>/actions.jsonl`, one row per gate decision: time, tool name, input hash, the named
target (app, role, title), the inner actions of a batch, decision, reason, trust level, DECIDE call id. Typed text is
hashed in the log (it may be private); it appears in full only in the DECIDE call the human reads. Plus
`yields.jsonl` (start, end, quiet time) and `launch.json`. `fleet desktop history [<lane>]` prints per-lane counts:
actions, calls, yes and no answers, denials, yields, and the share of consequential actions the human said yes to
unchanged, which is the evidence for raising a level.

## Open question: a small app of our own instead of Terminal.app

Asked 2026-12-27: could our own app hold the two permissions, so other lanes can't borrow them through Terminal and the
human doesn't flip switches each time? Answered from docs and read-only checks; nothing was built or granted.

**Short answer: partly. An app that only wraps the `claude` CLI closes the Terminal route but not borrowing as a whole,
so the switches should still go off. An app that does the clicking itself, with no CLI under it, is the shape that
could leave them on, and it replaces Claude Code's built-in computer use.**

| | Terminal.app (today's design) | App 1: wraps `claude` | App 2: does the clicks itself |
|---|---|---|---|
| What runs under the grants | tmux, `claude`, its hooks and MCP servers | `claude`, its hooks and MCP servers | the app's own code only |
| `open -a Terminal`, `osascript` to Terminal | open while the switches are on | closed: Terminal.app has no grant | closed |
| Desk tmux socket (`tmux -L fleet-desk new-window`) | open while on: any same-user process can start one | closed only if the app holds the terminal itself, no tmux | closed |
| Swapping what `claude` loads (user settings with a hook, the MCP file, the binary) | open while on | flags close the settings hook; the binary and the files we pass in stay open | does not reach the grants |
| Another process asking the app to act | not applicable | not applicable | can ask, but meets the app's own limits |
| Built-in computer use, its app prompts and background mode | kept | kept if Claude Code accepts the app as its host (unverified) | lost, rebuilt by us |
| Leave the switches on all the time | no | no | possible, if the limits below hold |

- **Grants reach child processes.** Apple's engineers say a helper tool spawned by an app is charged to the app, and that
  the rule is undocumented and can change [D4]; the responsible-app check under "Facts" shows the same on this Mac. That is what makes App 1 work, and why App 1 is still borrowable: the
  grant covers whatever its child runs.
- **App 2** offers a short list of actions as MCP tools (under its own server name; `computer-use` is reserved) through a small client, so only the desktop lane's config names
  them. It must enforce the rules inside itself: the allowed apps, one session at a time, yield, and a DECIDE approval
  for each consequential action. Checking the caller's signature over XPC is possible [D5] but proves which program
  is calling, not which lane or why. Same-user approval files can also be forged, so the session start needs the human's
  click in the app's own window. The gate (B3) and watcher (B5) logic would move into the app.
- **Signing matters.** macOS remembers a grant by the app's code signature. An ad hoc signature is tied to one exact
  build, so each rebuild loses the grant; a certificate keeps it [D6]. The target Mac has no signing identity today
  (`security find-identity -v -p codesigning`: 0), so the human would have to create one. It has `swiftc` but no Xcode.
- **macOS 27.3** moves apps like this from Accessibility to System & App Protection Override [D7], so the grant step
  changes again after that update.

Unverified: whether Claude Code's computer use accepts a custom app as its host; whether a self-signed certificate keeps
a grant on macOS 27 (one third-party project says so, Apple does not); how often macOS asks again for Screen Recording
for such an app; whether 27.3 treats a non-notarized app differently (nothing found). The table's borrowing rows are
reasoned from how the grants attach, not tested.

## Grant guide (the human runs every step)

`docs/desktop-lane.md` (B6):

1. Open Terminal.app once.
2. System Settings > Privacy & Security > Screen Recording: add Terminal.app.
3. Accessibility: on 27.0 to 27.2, the "Device Control and Data Access" pane; on 27.3+, "System & App Protection
   Override", then "Override System Protections", for Terminal.app [D1].
4. In the desktop lane's first session, enable `computer-use` in `/mcp` (no setting key exists for it [D1]).
5. Turn both switches off after each desktop session, and on again before the next (call 1, answer a).

## Preflight (`--needs desktop`)

Under a lock (`$FLEET_STATE/desktop/.lock`, `mkdir`), refuse before starting anything when: the CLI is not Claude;
another desktop lane is live (roster `needs` has `desktop`, or a `fleet-desk` session exists); the transport is not
tmux; the goal file has no `desktop.apps`; the launch is a reopen (until `kit-reopen-keeps-needs-q731` lands); the
Claude Code version predates `onFailure`; or the host is not macOS 14+.

## Tests

Run in CI, no real mouse and no grants. Each uses its own `mktemp -d`, tmux socket names, `FLEET_STATE` and lane
names. A fake AX source and a fake idle source come in through env overrides.

1. `--needs desktop` is accepted; usage and the `unknown --needs` message list it.
2. No `--cli`: Claude; an explicit non-Claude CLI is refused.
3. Each preflight refusal (seven cases), and two launches at once: one wins the lock, one is refused, before any
   `open` or tmux call (stub `open` logs argv).
4. Launch runs `open -a Terminal <script>`; the script exports `FLEET_MESH`; the pane runs `tmux -L <desk socket>
   attach -t =<lane>`; the claude command has `--tools Read --strict-mcp-config` and an MCP file with only fleet and
   computer-use; the settings carry the desktop overlay and the worker role's own hooks.
5. Mesh: a wake and a pane capture reach a lane whose pane is an attach client.
6. Gate, table-driven over levels 0 to 3: Bash, Edit, an unknown MCP tool and an unknown computer-use name deny;
   `request_access` in and out of `desktop.apps`; screenshot allows; a click on a Send button, Return, Space on a
   button, a newline in typed text, a click on an element with no AX result each deny with a call opened; a matching
   approval allows once and a second use denies; two claims at once allow only one; an expired approval denies; a
   batch with an unknown inner action denies; a batch with a consequential action denies.
7. Gate: yield flag on and a stale heartbeat each deny all but screenshot; a gate that raises denies (`onFailure`).
8. Gate: the opened call names the app, element and full typed text and attaches a screenshot (stub
   `screencapture`); a repeat reuses it; the log row hashes typed text.
9. DECIDE answer path: a yes writes one approval file; a no writes none.
10. Watcher: fake idle to 0 sets the flag and sends `Esc` to a stub pane; quiet time clears it; input inside the
    window after an allowed action is ignored, after a screenshot it is not; pane gone runs the teardown.
11. Teardown: `fleet stop` with the fleet pane gone still kills the desk session, then the pid; park, cleanup and
    tick each call it; a hung pid is killed within the bound.
12. `fleet move` refuses a desktop lane off Claude.
13. `test/test_privacy.sh`.

Watched by the human, on the real Mac, after the build call, one at a time: S1 (below); M2, a level 0 run in a
TextEdit document (every change calls, yield on mouse move, resume); M3, `fleet stop` mid-action (apps restored,
a second session can take the lock).

## Spike S1 (first, watched, before B3 to B5)

After the human grants Terminal.app:

1. Does a `claude` in a `tmux -L fleet-desk` server started by `open -a Terminal` get computer use with only
   Terminal.app granted? Fallback: `claude` runs straight in a Terminal.app window with no tmux, the fleet pane tails
   its log, and wakes go through the mesh only (B2 changes; the rest stands).
2. With `--tools Read --strict-mcp-config` and an MCP file naming the fleet server, is `computer-use` still
   available? Do PreToolUse hooks fire on its tools in a bypass-mode lane, does deny stop the action, and does
   `onFailure: block` hold? Fallback: none on the host; the build stops and the human is told.
3. Which apps does computer use hide when the session's terminal is attached from another terminal app?
4. Do the agent's own clicks reset `HIDIdleTime`?
5. Can the gate, as a hook child, read the AX element at a point and take a screenshot? Fallback: every action that
   changes anything is consequential (level 0 rules at every level).
6. The real tool list (`/mcp`), and whether the per-app prompt still shows in bypass mode.
7. Does `Esc` stop a `computer_batch` part way through? Fallback: a batch with any action that changes something is
   denied at every level, not only at levels 0 and 1.

## Build split

Every sub-lane is complexity 5 or less, has its own tests and refs #935. B1, B2 and B6 can start before the spike
(B2's tmux shape is confirmed or swapped by spike question 1); B3 to B5 wait for S1. The kit's tmux guard tests
skip on a developer Mac (CHANGELOG.md:515), so B2b and B6 run their guard and shim tests in CI as well.

| Id | Work | Files | Tests | Complexity | Needs |
|---|---|---|---|---|---|
| S1 | Watched spike; writes the seven answers into this doc | this doc | S1 | 3 | human grants, watching |
| B1 | `--needs desktop` parse, Claude-only rule, preflight with lock, roster field, refuse reopen, `fleet desktop check` | `bin/fleet` (cmd_launch, new `cmd_desktop`), `bin/fleet-lifecycle` (cmd_reopen refusal), `bin/fleet-goal` (`desktop` keys) | 1, 2, 3, 12 | 4 | none |
| B2a | Launch: `open -a Terminal` script, desk tmux server, client pane, hands-only tool list and MCP file, settings overlay merge | `bin/fleet` (cmd_launch), new `lib/fleet_desktop_launch.sh`, new `roles/desktop.need.claude.json` | 4, 5 | 5 | B1 |
| B2b | Teardown in stop, park, cleanup, tick | `bin/fleet` (cmd_stop), `bin/fleet-lifecycle` (cmd_park, cmd_cleanup, cmd_tick), `lib/fleet_desktop_launch.sh` | 11 | 4 | B2a |
| B3 | Gate: tool allow list, `request_access`, batches, AX naming, word list, approvals with atomic claim, call opening, logs | new `lib/fleet_desktop_gate.py`, new `lib/fleet_desktop_words.txt` | 6, 8 | 5 | S1 answers 2, 5, 6 |
| B4 | DECIDE answer writes the approval file; `fleet desktop history` | `lib/fleet_mesh.py` (answer path), new `lib/fleet_desktop_history.py`, `bin/fleet` (cmd_desktop) | 9 | 4 | B3 |
| B5 | Watcher: idle poll, heartbeat and yield-flag files, Esc and resume, own-input window, dead-man; gate step 3 | new `lib/fleet_desktop_watch.py`, `lib/fleet_desktop_gate.py` (step 3 only) | 7, 10 | 4 | S1 answer 4, B2b, B3 |
| B6 | Grant guide, lane brief (hands only, wait on denies, partner lane for shell work), README section; shims that refuse `open -a Terminal` and `osascript` to Terminal in other lanes (call 1, answer a) | new `docs/desktop-lane.md`, `README.md`, `lib/pr-shim/` | 13, shim refusal | 3 | none (call 1 answered: a) |
| B7 (proposed) | Close the two gaps the shims miss: load no user or project settings in the desktop lane (`--setting-sources`, with the overlay still applied), and have the tmux shim refuse any non-kit command on the `fleet-desk` socket (best effort, a full-path tmux skips it); `fleet desktop check` and the grant guide cover the usual terminal's grants | `lib/fleet_desktop_launch.sh`, `lib/pr-shim/tmux`, `bin/fleet` (cmd_desktop), `docs/desktop-lane.md` | launch argv, shim refusal, check output | 4 | B2a, B6 |

B3 owns the heartbeat and yield-flag file format (it reads them) and B5 writes them to that format, so B5 follows
B3. After B1 to B6: M2 and M3 watched, then a release.

## Rejected alternatives

- Disposable macOS VM (branch `docs/needs-desktop-vm-lane`, f9f011a2): no real signed-in apps, bot detection blocks
  sign-ins, and the human cannot work beside it.
- Granting the fleet's usual terminal: every lane would get whole-Mac control.
- A gate hook that waits until DECIDE answers: a timed-out PreToolUse hook lets the call through [D2].
- Trust levels that skip DECIDE for consequential actions: the requirement is a call before every one.
- Letting the model write the DECIDE call: the human would approve the model's description, not the action.
- Giving the desktop lane a shell: every process in it holds Terminal.app's grants, outside the gate.

## Sources (read 2026-12-18)

- D1 Claude Code docs, computer use: code.claude.com/docs/en/computer-use (no date on page)
- D2 Claude Code docs, hooks (PreToolUse, matchers, timeouts, exit codes, `onFailure`): code.claude.com/docs/en/hooks
  (no date on page)
- D3 Claude Code docs, desktop app, "App permissions": code.claude.com/docs/en/desktop (no date on page; read 2026-12-27)
- D4 Apple DTS forum post on responsible code: developer.apple.com/forums/thread/756510 (June 2024; read once, a second read
  to confirm the wording failed)
- D5 Apple docs, `NSXPCConnection.setCodeSigningRequirement(_:)` (no date on page)
- D6 Apple TN3127, Inside Code Signing: Requirements (revised 2024-04-02)
- D7 Apple Support, 148830 (2026-12-14), and Apple developer news, 2026-11-16
- Local checks on the target Mac: `sw_vers` (27.2.1), `claude --version` (2.1.353), tool names from the binary's
  strings, `responsibility_get_pid_responsible_for_pid` through ctypes, `ioreg -c IOHIDSystem` and
  `CGEventSourceSecondsSinceLastEventType`.
