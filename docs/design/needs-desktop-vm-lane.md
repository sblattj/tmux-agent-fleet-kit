# `--needs desktop`: computer use inside a disposable macOS VM (issue #935)

Status: not built, by decision (2026-12-19). The owner declined the VM lane: the work that needs a GUI needs a real
Mac with real sign-ins (a sandboxed browser or desktop trips bot detection and can't log in), and the point is to work
side by side with the agent and watch it, more at first while trust builds. Computer use, if it comes, runs on the
owner's own Mac, watched, and gets its own issue and spec. This page stays as the record of what a VM lane would
take and why it was set aside; the reopen gap under "What exists today" is still real on its own.

S-T: "computer use" is the model looking at screenshots and sending clicks and keystrokes. "TCC" is macOS's privacy
gatekeeper (System Settings > Privacy & Security), the list where an app must be allowed to see the screen (Screen
Recording) or click and type (Accessibility).

## Why

Lanes reach GUIs only through cdp-toolkit, which drives web pages in the CDP browser. Some work needs a native Mac
app (an installer, a desktop client, a simulator). Claude Code ships a built-in `computer-use` MCP server for that
[S1], but on the host it needs Screen Recording and Accessibility granted to the terminal app, and on macOS 27.3+
Accessibility goes through "Override System Protections", which "lets your terminal app control your whole Mac" [S1].
Every lane runs in that terminal, so one grant hands whole-Mac control to all of them, and the per-app "Allow for this
session" prompt [S1] lands in a pane nobody watches.

So: the lane that needs a desktop gets one of its own, a throwaway macOS VM. TCC grants exist only in the guest, and
the host grants nothing.

## Goals and non-goals

Goals:

- `--needs desktop` on the launcher gives one Claude Code lane computer use inside a fresh macOS guest.
- No host TCC grant, no host credential and no host home directory in the guest.
- Each consequential action passes the decisions desk (DECIDE) first.
- ROUTE's stop halts the guest from the host, whatever the guest is doing.
- Disposable: every launch starts from the same golden image; a stop deletes the clone.

Non-goals:

- Linux apps (a later `--needs desktop-linux` could use a container and the API computer-use tool [S6]).
- Driving host apps. That stays out, by design.
- Any change to `--needs browser` or `--needs monitor`.

## What exists today (traced at 83cb81cd)

`--needs` is a launch-time check plus one roster field:

1. `bin/fleet:1141` (cmd_launch) collects `--needs` values into a comma list.
2. `bin/fleet:1202` (cmd_launch) splits it; `case` accepts `browser` and `monitor` and dies on anything else
   (`unknown --needs X (browser, monitor)`).
3. `bin/fleet:1260` and `bin/fleet:1284`: `monitor` picks Claude for an implicit CLI and refuses an explicit non-Claude CLI.
4. `bin/fleet:1323`, `:1901`, `:1911`, `:1931`: `browser` picks the config homes the non-Claude CLIs read.
5. `bin/fleet:2141` calls `browser_preflight` (`bin/fleet:1032`): probes are refused (`:1034`), Claude returns at
   once (`:1035`), others run `lib/fleet_browser_need.py`.
6. `bin/fleet:2470` (cmd_launch) writes `needs` onto the roster row (`roster_merge`).
7. `lib/fleet_move.py:177` (plan) refuses to move a lane with `needs` off Claude; `:229` passes `--needs` again on
   the relaunch.

Gap found while tracing: `cmd_reopen` in `bin/fleet-lifecycle` builds the relaunch flags (`--cli`, `--model`,
`--role`, `--dir`, `--transport`, `--keep-tools`, `--env`) and passes no `--needs`; grep finds no reader of the
roster's `needs` on that path. Today that only skips a preflight. For `desktop` it would reopen a lane with no VM, so
the build must forward `--needs` on reopen (and add a test for it, since browser has the same hole).

## Shape

```
host                                              guest (macOS VM, clone of a golden image)
----                                              -----------------------------------------
tmux pane  --ssh-->  tmux session "lane" --> claude (interactive, computer-use on)
   |                                               |   TCC: Screen Recording + Accessibility
fleet stop --tart stop/delete--> VM                 |        granted only here
DECIDE  <--mesh bridge (narrow, per lane)--  fleet MCP tools (peer_send, decision_open)
in/ (read-only mount) -------------------> /Volumes/My Shared Files/in
out/ <-- copied at stop (tart exec / scp) <-- ~/out
```

The pane on the host runs `ssh` into the guest and attaches to a tmux session there, in which `claude` runs
interactively with `computer-use` on. Computer use is interactive-only (no `-p`) [S1], so a guest `claude -p` per job
cannot work; the guest needs a live session. The host pane is a plain terminal into the guest: no computer use and
no TCC on the host side.

Other shapes considered:

- A host lane runs a kit-owned loop on the API computer-use tool [S6] and pulls screenshots over VNC. It needs no
  Claude Code sign-in in the guest, but it is a new agent loop the kit would own, and it is billed as API tokens
  rather than the subscription. Keep as the fallback if open question Q2 fails.
- A host lane hands jobs to the guest session with `ssh ... tmux send-keys`. Same guest as the main shape, but two
  sessions per job and twice the context. No.

## VM image and lifecycle

Tooling: tart [S2], a CLI over Apple's Virtualization framework. As of 2026-12-18 it lives at `openai/tart`, release
2.43.0 (2026-12-10), under FSL-1.1-ALv2 (gh api, repo LICENSE). Its 2023 license note says use on personal computers
is royalty-free [S3]. Alternatives: lume (trycua) [S7] wraps the same framework for agent use; UTM is GUI-first.
OrbStack runs Linux machines only [S8], so it is out for macOS guests.

- Golden image: built once from a tart base image (`macos-*-base`), then a kit setup script inside the guest
  installs Claude Code, turns on `computer-use` for the guest project, enables Remote Login and seals the image. The
  image carries no credential.
- Launch: `tart clone <golden> fleet-desk-<lane>`, then `tart run --no-graphics --net-softnet
  --dir=in:<lane-in>:ro fleet-desk-<lane>` in the background, wait (bounded poll) for `tart ip`, then ssh.
- No snapshot verb exists in tart (its commands are clone, run, stop, suspend, exec, ip, delete and registry verbs,
  per `Sources/tart/Commands/`); "reset" is clone-per-launch plus delete-on-stop.
- Park: `tart suspend` keeps the guest's state for a reopen. Whether a suspended guest keeps its sign-in and its
  computer-use lock cleanly is part of the spike.
- Stop: `tart stop`, copy `out/`, `tart delete`. The roster row records the VM name so `fleet cleanup` can find
  orphan VMs (`tart list` names starting `fleet-desk-` with no live row).
- Concurrency: at most two macOS guests per Mac. Apple's license allows two extra macOS instances per Mac, and the
  Virtualization framework refuses a third [S4] (developer forum, secondary). The kit refuses a third
  `--needs desktop` launch before calling tart, with a clear message. One lane per VM, since computer use holds one
  lock per machine [S1].
- Keychain: since macOS 15 the Virtualization framework needs an unlocked login keychain on the host to start a VM
  [S2 faq]. Lanes start from a logged-in GUI session, so this should hold; a headless host would not.

## How the lane reaches the fleet

The mailbox lives in `$FLEET_STATE` on the host. The guest must not mount it (it holds every lane's inbox and the
decisions log). Instead the launcher starts a per-lane bridge on the host: a small process that serves only the fleet
MCP tools this lane may call (`peer_send` to ROUTE and DECIDE, `peer_inbox` for its own inbox, `decision_open`,
`peer_list`), bound to a socket that `ssh -R` forwards into the guest. The guest's MCP config points the `fleet`
server at that forwarded socket. The bridge stamps every message `from` the lane's name, whatever the guest sends.

The goal file is copied into `in/` read-only; the guest writes goal updates to `out/goal.json`, and the bridge
offers one `goal_write` tool that validates with `fleet-goal check` before replacing the host copy.

## TCC grants, guest only

The guest needs Screen Recording and Accessibility for the process that runs `claude` [S1]. Tart's image templates
already write grants into the guest's user TCC database for `sshd-keygen-wrapper`, `osascript`, python and the tart
guest agent (`scripts/update-tcc-database.sh`, macOS-image-templates, commit 2026-12-15) [S5]. If a `claude` started
over ssh inherits the `sshd-keygen-wrapper` grant, the golden image needs nothing more; if not, the setup script adds
a row for the binary that macOS treats as responsible (open question Q1).

The host is never touched: the kit never runs `tccutil`, never writes a host TCC database, never enables
`computer-use` in a host lane's config. A test asserts the launcher writes the computer-use setting only to the
guest config path.

## Approval through DECIDE

Computer use's own gate is one prompt per app per session ("Allow for this session" or "Deny") [S1]. That is too
coarse and it shows in the guest's terminal. The fleet wants a DECIDE call before each consequential action: sending
a message, submitting a form, deleting files, paying, installing, changing settings.

Plan: a guest-side PreToolUse hook on the computer-use tools. For each action the hook sends the bridge the action
and a downscaled screenshot path; the bridge opens a DECIDE call (`decision_open`, with the screenshot attached) and
blocks the hook until the answer, with a timeout that denies. Pure reads (screenshot, scroll, mouse move) pass
without a call; clicks and keystrokes are classified by a short rule list (key Return in a compose box, click on a
button labelled Send/Delete/Buy/Install/Allow) and anything unclassified asks. App approval prompts are answered by
the hook too: the allowed apps are named in the lane's goal file, everything else is Deny.

Whether PreToolUse hooks fire for the built-in computer-use server's tools, and under which tool names, is
unverified (open question Q3). If they do not, the build falls back to the API-loop shape, where the kit's own loop
owns every action.

## Kill switch

From the host, never dependent on the guest:

1. ROUTE's `fleet stop <lane>` runs the lane's teardown: kill the ssh pane, `tart stop`, copy `out/`, `tart delete`.
2. `tart stop` reaches the hypervisor; a hung or hostile guest cannot refuse it. A second teardown step kills the
   `tart run` process by pid if `tart stop` has not returned within a bound.
3. The bridge closes on teardown, so a guest that somehow keeps running can no longer reach the fleet.

Inside the guest, `Esc` stops the current turn [S1]; that is for a human watching over VNC, not the fleet's switch.

## Data in and out

- In: one per-lane `in/` directory, mounted read-only with tart's `--dir=name:path:ro` [S2]. The launcher copies the
  goal file and any inputs the goal names. No host home, no repo checkout, no `$FLEET_STATE`, no secrets file.
- Out: the guest writes to `~/out`; teardown copies it to the host lane's `out/` with `tart exec` or scp. Nothing is
  mounted read-write.
- Network: `--net-softnet` [S2], so the guest cannot reach the host's services or the LAN; the default NAT network lets
  a guest reach the host [S2 faq]. The guest keeps internet access (it needs the Claude API). Whether softnet needs a
  privileged helper installed on the host is open question Q5.
- Clipboard: the tart guest agent shares the clipboard between host and guest [S9]. The golden image keeps the agent
  for `tart exec` only if clipboard sharing can be turned off; otherwise it drops the agent and uses ssh alone.
- Screenshots go to Anthropic as part of the lane's model traffic, as with any computer-use session [S1].
- Sign-in: the guest's Claude Code must be signed in. AUTH owns that. The sign-in is per clone, so it dies with the
  VM. A rotatable, long-lived Claude Code token piped in at launch would avoid an interactive sign-in each time;
  whether computer use accepts it is open question Q2.

## Cost

Tokens:

- Claude Code downscales each screenshot, for example 3456×2234 to about 1372×887 [S1]. Anthropic's API doc puts a
  screenshot at about 1,000 to 1,800 input tokens [S6]; that figure is for the API tool and is an estimate here, the
  CLI's number is unmeasured.
- A 50-action task is then on the order of 50k to 90k input tokens of screenshots, plus the lane's usual context
  (cached on repeat turns). Each DECIDE call adds one screenshot to the desk's read.
- Building the golden image and the setup script: one lane session, no screenshots.

Disk and memory:

- The base image template sets a 50 GB disk (`disk_size_gb = 50`, base.pkr.hcl) [S5]. Space actually used, the
  pull size and the per-clone growth (copy-on-write on APFS) are unmeasured; the spike measures them with `du`.
- Two guests at most. Memory per guest is a launch setting (`tart set --memory`); 8 GiB is a reasonable start.

## Tests

No test boots a real VM. All of these use a stub `tart` on PATH that logs its argv and fakes `ip`, `list` and `stop`,
in the usual per-test `mktemp -d`, own tmux socket and own `FLEET_STATE`:

1. `--needs desktop` is accepted; the usage line and the `unknown --needs` message list it.
2. `--needs desktop` with an explicit non-Claude CLI is refused; with no `--cli` it picks Claude (like `monitor`).
3. A launch with no `tart` on PATH is refused with a message naming the missing tool.
4. A third concurrent desktop launch is refused before any tart call (stub `tart list` shows two running).
5. Launch calls `clone` then `run --no-graphics --net-softnet --dir=in:...:ro`; never a read-write `--dir`.
6. `fleet stop` calls `stop`, copies `out/`, then `delete`, in that order; a stub `stop` that hangs is killed by pid
   within the bound.
7. `fleet reopen` passes `--needs` again (covers the browser gap too).
8. `fleet move` refuses a desktop lane off Claude (existing rule, new value).
9. `fleet cleanup` lists a `fleet-desk-*` VM with no live row as an orphan.
10. The launcher writes `computer-use` settings only under the guest config path, never the host's.
11. The bridge rejects a `peer_send` to anyone but ROUTE or DECIDE and rewrites `from` to the lane name.
12. `test/test_privacy.sh`.

A manual smoke test (one real VM, a known native app, one DECIDE-approved click) runs only after the build call.

## Open questions (the spike answers 1 to 3 before any build)

- Q1. TCC client: when `claude` starts over ssh (or `tart exec`), which process does macOS hold responsible for
  Screen Recording and Accessibility? Does the image's `sshd-keygen-wrapper` grant cover it on macOS 27, given 27
  moved the user TCC database (the template script handles that move)?
- Q2. Sign-in: does computer use work with a piped, long-lived token, or only with an interactive claude.ai sign-in?
  Either way AUTH does it, once per clone.
- Q3. Per-action approval: do PreToolUse hooks fire for the built-in computer-use tools, under which names, and can a
  hook answer the per-app prompt? If not, the API-loop shape replaces the built-in server.
- Q4. Plan: computer use needs Pro, Max or Ultra, or a Team/Enterprise org with it turned on [S1]. Confirm the account
  the guest signs in with has it.
- Q5. Softnet: does it need a privileged helper on the host? If so, the install step is a script the human runs.
- Q6. Suspend on park: does a resumed guest keep its sign-in and release the computer-use lock cleanly?
- Q7. Image size and clone growth, measured.

## Sources (read 2026-12-18)

- S1 Claude Code docs, computer use (CLI): code.claude.com/docs/en/computer-use (no date on page)
- S2 tart README and docs/faq.md, github.com/openai/tart (repo pushed 2026-12-10)
- S3 tart blog, "Changing Tart license" (2023-02-11), in the same repo
- S4 Apple developer forums thread 845455, "macOS 27 EULA: written agreement to run more than 2 VMs per machine?"
- S5 github.com/cirruslabs/macos-image-templates, scripts/update-tcc-database.sh and templates/base.pkr.hcl
  (commit 2026-12-15)
- S6 Claude API docs, computer use tool (no date on page)
- S7 github.com/trycua/lume README
- S8 OrbStack docs, docs.orbstack.dev/machines
- S9 tart blog, "Tart Guest Agent" (2025-06-01)
