# tmux-agent-fleet-kit

**tmux-agent-fleet-kit** (`tafk`) is a tmux agent fleet: multi-agent orchestration for coding CLIs. It runs many coding-agent sessions side by side in one tmux session, with a routing desk (ROUTE) that hands out work, a decisions desk (DECIDE) that is the one place you answer every lane's questions, and goal lanes that each work one task from a living goal file. It works with **Claude Code**, **Codex CLI**, **OpenCode**, **Kiro CLI** and **Antigravity CLI (`agy`)**, alone or mixed in one fleet. Plain bash, tmux, jq and stdlib Python, MIT licensed. Site: [sblattj.github.io/tmux-agent-fleet-kit](https://sblattj.github.io/tmux-agent-fleet-kit/). How it differs from similar tools: [Similar tools](#similar-tools).

Run a small fleet of coding-agent sessions in tmux: a **ROUTE** desk that routes work and never asks questions, a **DECIDE** desk that is the only place the human answers, **AUTH**, **INBOX** and **OUTBOX** desks (what `fleet desks up` starts on 1.x, with ROUTE and DECIDE), and **goal lanes** that each start inside a goal locked to a living goal file. Works with Claude Code, Codex CLI, OpenCode v1, Kiro CLI (v3 engine) and Antigravity CLI (`agy`), alone or mixed. On 0.x the fleet also had **WATCH**, **LEARN**, **LISTEN** and **BROWSE** desks; 1.0 retires them (`RETIRED` in `lib/fleet_desks_retired.py`).

Needs: bash 3.2+, tmux 3.0+, jq, Python 3.9 or newer as `python3` on PATH (stdlib only), and the CLI you launch. The outer terminal does not matter: the kit only talks to tmux.

Installers, update and doctor give Python 15 seconds to report its version. The updater also uses Perl for its Git and migration preview operations.

Codex with `--transport acp` or `--needs browser` also needs Python 3.11 or newer to read TOML configuration.

## The layout

```
tmux session "fleet"   (attach from any terminal: fleet attach)
  window deskA:  AUTH  | DECIDE   AUTH (top left): every login and auth problem
                 ROUTE |          ROUTE (bottom left): routes work, owns lifecycle; DECIDE (the whole right column): the only place the human answers
  window deskB:  INBOX            reads the email, chat and live calls you switched on, reports to DECIDE, never sends
  window deskC:  OUTBOX           every message to people, drafted to staged to sent
  window: lane-a  (/goal)         status reports -> ROUTE
  window: lane-b  (/goal)         questions      -> DECIDE
  more lanes, each claude | codex | opencode | kiro | agy
```

`fleet start` is the first start for a person (#917): it works in `~/fleet`, a folder it makes and marks as trusted, opens Claude once for you to sign in and to accept Bypass Permissions mode yourself (it explains both and answers neither), then runs `fleet desks up` there. Run it again any day. `--dir D` picks another folder, which Claude then asks you about. On Windows the setup also has `fleet start --at-sign-in` run when you sign in, so the desks and the relay come back after a restart ([docs/ui/windows.md](docs/ui/windows.md#start-at-sign-in), #1028).

`fleet desks up [--cli C] [--model M] [--dir D] [--handoff DIR] [--resume] [--only D[,D...]] [--reopen D] [--no-proof] [--dry-run]` builds the three desk windows, `deskA` (AUTH top left over ROUTE, DECIDE the whole right column), `deskB` (INBOX) and `deskC` (OUTBOX); each desk is an LLM lane in desk mode. It is idempotent: a desk whose pane is live is left alone, so a rerun on a live fleet prints `<D> already live` for each desk and launches nothing. On a tmux server that runs with no session, every desk the roster lists is down, so each one starts; when tmux can't answer, or a desk's pane can't be read, desks up says so and stops before it launches anything (#677); every run also puts window `deskA` at tmux index 0, `deskB` at 1 and `deskC` at 2 (moving or swapping windows, never changing a pane id), and `fleet launch` opens lane windows at index 3 and up; a dead desk is relaunched into its half of its window. It never touches other lanes: a fleet still running the older ORCHESTRATOR and DECISIONS sessions keeps them, with their windows, roster entries and inboxes, and the new desks start beside them under their own names. Names are fixed: there is no alias from the old names to the new ones. With `--resume` (what `fleet restore` uses), each dead desk resumes its own roster session id with its roster cli and model; a desk with no session id, or a Claude desk whose transcript is gone, starts a new session as without it.

**The old desks on 1.x** (#505). WATCH, LEARN, LISTEN and BROWSE are retired. No command starts one once the move from 0.x has retired it, or on a fleet that never ran it: `fleet desks up --only WATCH` and `fleet desks restart WATCH` say who gets its messages now, and a new lane can't take one of the four names. A `roles.toml` `desks` line that still names one is kept, and the name is ignored with one line. Until the move has retired it, an old desk with a roster row works as on 0.x. What this README says about these four desks and their places in `deskB` and `deskC` is for that case.

**Restarting some desks only** (#101). `fleet desks up --only OUTBOX` (comma list, any case) launches only the named desks and leaves every other dead or missing one down, printing `<D> not in --only: left down`; live desks are left alone as always. Placement is the same as a full run: a named desk goes back beside its live partner (DECIDE right of ROUTE), and one whose partner is down opens in its own window. So restarting one desk on its own session is `fleet desks restart OUTBOX` (below), or by hand `fleet stop OUTBOX && fleet desks up --only OUTBOX --resume`. An unknown desk name fails before anything runs. A resumed lane keeps the session id it was given in the roster, OpenCode included (#102), and keeps its earlier roster mode (a desk stays `desk`), with `resumedAt` stamped.

**Restarting a desk from the fleet itself** (#161). `fleet desks restart <DESK>` (any case) lets a desk restart itself, or ROUTE (or the human) restart any desk, with nothing to paste. It queues a runner in a window of the `fleet-bg` tmux session, so it is not a child of the caller's pane and outlives the stop of the caller's own desk, and returns at once. The runner waits until the desk is idle (its Claude session status `idle`, or `shell`: idle with a background task such as a standing Monitor, #204; no `esc to interrupt` on screen, and nothing unsent in its input box, two reads in a row), stops it, runs `fleet desks up --only DESK --resume --reopen DESK` so it resumes its own roster session in its own place, and checks that the relaunch is a new live pane on the same session id and `ROLE-CURRENT`: the role text it runs on starts with the kit's current `roles/<role>.md`. For claude that is the role prompt file of the new launch; for codex, kiro, agy and opencode (#172) the relaunch must pass the role and that CLI's role install (written by `install/<cli>.sh`) must hold the current text, else `ROLE-CURRENT FAIL` names the file and the installer to rerun. A CLI with no known role install is reported as unverified, never as plain done. Each step goes to `$FLEET_STATE/log/desk-restart-<DESK>.log` (tail it), and the desk and ROUTE each get one outcome line in their inbox. Text the human has typed into the desk's input box but not sent keeps the desk busy (#171), as do a dialog, menu, question picker or any screen that is not an empty prompt (#179, so an open permission prompt is never dropped), keys from an attached client a moment ago and copy mode, so a restart never drops a half-typed answer; the text is never submitted or quoted, only the reason (`typed text in the input`) is logged. A background task (a Monitor, a background shell) does not survive the stop: the stop ends the pane's whole process tree. So before the stop the runner reads the desk's transcript for the background tasks still running (#246, `lib/fleet_bg_tasks.py`: each Monitor or background Bash call since the pane's launch with no end recorded and, for a Monitor, its timeout still ahead), records them in `$FLEET_STATE/desks/<DESK>.rearm.json`, and resumes the desk with a first prompt that gives each Monitor's exact input and tells it to re-arm them before anything else (background shells are listed too, to re-run only when they are a standing watch). The log and the outcome line name them. When the transcript shows nothing running, the outcome line asks the desk to re-arm by hand as before; a `waiting` status stays busy. A resumed Claude desk keeps the desk skill text it loaded: a compaction re-attaches that stored copy and a resume loads nothing. So the runner also compares the last copy of the desk's skill in its transcript (DECIDE: `running-the-decisions-desk`) with the skill file now (#970, `lib/fleet_desk_skill.py`, logged as `SKILL-CURRENT ok|stale|unchecked`); when it changed, or the session never loaded it, the resume prompt tells the desk to invoke the skill again, after any re-arm lines, and the outcome line says so. `--timeout SECS` (default 900) bounds the idle wait: past it nothing is stopped and the failure is reported with that reason. Before stopping, it checks that no other process of this fleet holds the desk's name outside the desk's own pane (#180: a `claude -n DESK`, or a `sessions/<pid>.json` named DESK, judged by `lib/fleet_name_holder.py`). If one does, the relaunch would fail `already live` and leave the desk down, so nothing is stopped and the failure names that pid and its command line. This check runs under `--no-proof` too (unlike `fleet launch`, which skips its own name check under `--no-proof`): a restart stops a live desk, so it keeps the safer side; `--no-proof` only skips the relaunch's proofs. A relaunch that still fails `already live` (the stopped CLI still exiting) is retried once after `FLEET_RESTART_RETRY_WAIT` seconds (default 5); if it fails again, the outcome line carries the launcher's `FAIL` line, the holder, and the `fleet desks up --only DESK --resume` to run once it is fixed. It refuses a desk with no session id or a gone transcript (it could not resume the same session), a second restart of a desk already pending, and anyone else (a worker, or a desk naming another desk). `--wait` runs in the foreground, `--dry-run` prints the plan.

**Moving a desk to another CLI** (#660, #661). `fleet desks move <DESK> --cli <C>` continues a standing desk on another CLI (claude, codex, agy, kiro or opencode, from any of them), the way `fleet move` does for a parked worker. The handoff is read from whatever the desk ran on, a codex rollout or an agy transcript as well as a claude one. ROUTE (on any desk, itself included) or the human runs it; it queues the same detached fleet-bg runner as `fleet desks restart`, so ROUTE can move itself and the runner outlives ROUTE's old pane. Before queueing it refuses what can't work: the CLI the desk is on now, no session id, no handoff, a binary that does not resolve, a role install for that CLI that is not current (`install/<cli>.sh`), OUTBOX on codex. Once the desk is idle the runner holds the desk's lane lock through the stop and the launch, writes a fresh handoff and a move record (`$FLEET_STATE/desks/<DESK>.move.json`), stops the desk and starts it on the new CLI from that handoff in the same place. The session it left is kept on the roster row (`deskMoves`), so `fleet desks move <DESK> --back` resumes that very session, with a first prompt pointing at the handoff of the one it leaves. A launch that fails is rolled back by the runner: the new pane is stopped and the old session resumed. A move cut off half way (the runner killed) is finished or undone by `fleet desks move <DESK> --recover`. A relay agent running as a side run of the desk stops with the old pane; the move starts it again once the desk is on its final session, and the outcome line always says what became of it. Log: `$FLEET_STATE/log/desk-move-<DESK>.log`; `--dry-run` prints the plan, `--wait` runs in the foreground.

**Restarting several desks at once** (#228). Restarts of different desks queued back to back used to run their stop and `desks up` steps at the same time, so one desk's stop could remove a pane another desk's layout step was about to swap (`can't find pane: %N`), and that desk got a false `FAILED ... is down` while it was live. Now every `fleet desks up`, and the stop + `desks up` step of every `fleet desks restart`, holds one fleet-wide desks layout lock (`$FLEET_STATE/locks/desks-layout`, a symlink to the holder's pid). Restarts queued at once take turns at that step; the idle wait stays outside the lock. A plain `desks up` waits up to `FLEET_DESKS_LOCK_WAIT` seconds (900) for it, a restart up to its `--timeout`; past that nothing is stopped and the failure names the holder pid. A holder whose pid is gone is taken over. `desks up` itself no longer ends on another desk's pane that went away under it (a swap, a tidy, a deskC move, a window slot or a tag): it skips that step with `WARN ...: tmux <cmd> failed (...): skipped` and runs to its `OK desks up` line. A restart judges its outcome by the desk's own pane: back on a new live pane with its own session is OK, and a non-zero `desks up` exit after that is a WARN on the outcome line, never `is down`.

**A desk the kit lost track of** (#824). A DECIDE or OUTBOX session resumed or started outside `fleet desks up` (a hand-run `claude --resume` in the desk's pane, a lost launch env) runs fine but the roster does not register it, so the outbox refuses its previews (`requires the live DECIDE desk`), its `peer_send` is refused as `not a fleet lane`, and staged drafts sit `waiting` with no card number. Each of those now says so: `fleet outbox status` puts what a waiting draft waits on after its state (`waiting: preview by DECIDE, which numbers its card; the DECIDE desk runs in pane %N (pid P, claude), which the roster does not register, ...`) plus a WARN line, both refusals name the repair, `fleet tick` prints a `WARN DECIDE desk runs in pane %N ...` line (on stderr under `--json`), and `fleet doctor` lists it as kind `desk-pane`. The repair is `fleet desks adopt DECIDE` (or `OUTBOX`), run by ROUTE or the human in their own shell, never by the desk itself or a worker. It needs no restart: it finds the pane tagged `@fleet-desk decide`, or a pane whose CLI command line names the row's session id, takes the CLI process in it, and writes that pid and pane to the roster row with an `adopted` record (pid, process start time, pane, time, who). The outbox and the mesh then accept that process, but only while it is the same process (same pid and start time) in the same pane. Two candidate panes are refused, with both listed, until `--pane %N` picks one; `--dry-run` shows the pane it would take, and a desk already registered prints `already registered`.

**A DECIDE desk that died** (#895). When the session the roster registers is gone (its process and its pane ended, a hand-resumed desk included), `fleet desks adopt DECIDE` gives its row to the new session, with `--pane %N` or `--pid N` when the kit can't find it by itself. The outbox refusal in that session names the exact command. It only replaces a desk that is proven dead. A process or pane id something else uses now, the old session still running outside tmux or on another tmux server, or a tmux or ps that doesn't answer all count as alive, and another lane's session never becomes DECIDE: adopt refuses and says why, and the refusal then names `fleet desks up --only DECIDE`, which starts a fresh desk. When the desk's pane is still open but the session ended in it, the refusal names `fleet stop DECIDE` to close that pane first, since `fleet desks restart` would try to resume the ended session. When leftover processes still run under the desk's name, the refusal lists their pids to end first. Nothing approved before carries over: every card shown and every `send N` typed before the takeover is void, so the new desk shows a new card with a new number and needs a new `send N`. A send that had already started can't be called back, but approved Jira text that OUTBOX has not fetched yet is not handed out. If the old session comes back, it is not a desk: its previews and approvals are refused, and adopt won't take it while the new desk lives. Each takeover and each refusal is a line in `$FLEET_STATE/desk-adoptions.jsonl`: who ran it, when, the old and new session, and the proof or the reason. The caller check is an accident guard, not a sandbox: a process of the same user that detaches from its lane and clears its environment looks like the human.

**A desk run as a background job, with no pane** (#836). A DECIDE or OUTBOX session can run as a background CLI job with no tmux pane at all. `fleet desks adopt DECIDE --pid N` registers it: the roster row gets that pid, no pane, and an `adopted` record marked `paneless` (pid, process start time, time, who). It refuses a worker or the desk itself, a pid that runs no fleet CLI, the daemon above a CLI, another lane's pid, a CLI that resumes another session, a CLI with tmux above it (adopt that one by its pane), and any pid while the desk is registered. From then on every liveness check counts the desk as live while that same process runs (same pid and start time, still no tmux above it, not a zombie) and as gone once it ends or another process holds the pid: `fleet desks up` and `fleet launch` start no second copy (`DECIDE already live (no pane: pid N, ...)`), `fleet desks status` shows it live, `fleet tick` reports no `DECIDE missing`, `fleet cleanup` (with `--apply` or `--kill-orphans`) neither parks nor kills it, and a `peer_send` to it writes its inbox and, from a Claude sender, offers the SendMessage route that wakes it; there is no pane to type into, so a sender with no SendMessage gets `inbox only` and the desk reads the line at its next `peer_inbox`. The kit has no pane to close, so `fleet stop`, `fleet park` and `fleet desks restart` refuse it: end the job where it was started, then `fleet desks up --only DECIDE`. The desk layout leaves no column for it. Once the job has ended, a message to the desk reopens it as usual.

**A resumed desk at Claude's account dialog is not back** (#361). The launcher writes the new pane and session to the roster before its resume proof runs, so a desk whose resume stopped at Claude's 'This session belongs to another account' dialog (#353) passed the check above, and the restart said `done` and `ROLE-CURRENT ok` with only a trailing WARN. Now the #228 WARN applies only when `desks up` printed the desk's own `OK <DESK> cli=...` line (its launch proof passed). The runner also reads the new pane (`lib/fleet_mesh.py restart-idle`, for up to `FLEET_RESTART_SETTLE` seconds, default 5, until an empty prompt shows), so a resume under `--no-proof` that sits at the dialog is caught too. At the dialog the outcome is `FAILED`: it names the dialog and the pane, leaves the pane there (the restart never answers it; with [`account_dialog`](#claude-account-dialog) on, the watcher does), and says to hand it to AUTH (`fleet auth ask`); the log has no `ROLE-CURRENT ok` and no `OK restarted`, and the restart exits 1. Any other live pane whose launch proof failed is reported as `FAILED ... live but its launch proof failed`, not `is down`.

**The relay agent survives a desk restart** (#361). `fleet relay start` run from a desk makes the relay agent a side run of that desk, and the stop ends every side run of the desk, the relay agent with them. Before the stop the runner notes a running relay agent whose parent is the desk (`$FLEET_STATE/relay/agent/side.json` and its `sides.jsonl` row); after `desks up` it runs `fleet relay start --parent <DESK>` again with the same bound, and the outcome line says `the relay agent stopped with the old pane and was started again (side S12 -> S13)`, or a WARN with the reason when that start failed. Every other way it stops (its 12 h bound, a crash, a reboot) is `fleet tick`'s: below.

**`fleet tick` restarts a stopped relay agent** (#339). An agent that was started before and is now dead comes back at the next tick (or the schedule's `tick-hooks` run, every 2 minutes, #787), as a side run of its old parent (ROUTE when that lane is gone) with the same bound, and tick prints `RELAY restarted the relay agent (side S13 pid=4242)`. After a reboot that is the first tick once the fleet is up; relay.json's `trust_ca_file` (#356) comes along, so a box behind a TLS-intercepting proxy needs no PATH or `SSL_CERT_FILE` workaround. `fleet relay stop` holds the agent down until the next `fleet relay start`; an agent the relay refused (`auth refused`) is never restarted, only flagged with a WARN. A restart that dies again backs off (1m, 2m, 4m ... up to 1h) and after 6 in a row tick gives up with a WARN until `fleet relay start`. No relay.json: nothing runs and nothing is written; `--no-hooks` skips it.

**`fleet tick` restarts a relay agent that has old code** (#381). A running agent keeps the code it started with, so after a kit update it would go on without the fixes until its 12 h bound. `fleet relay status` now says `OLD CODE` with the code it started with, the installed code and what to run; ROUTE's next `fleet tick`, or the schedule's `tick-hooks` job (every 2 minutes, #787), restarts the agent once and prints `RELAY restarted the relay agent on the updated kit code (side S14 pid=4343)`. A later tick does it instead inside the back-off of the last restart, or while the old agent is still finishing a round; `--no-hooks` skips it. What counts is the kit code (VERSION plus every `.py` under `lib/`), so a local commit with no version bump counts too, and so does an agent started by a kit that recorded nothing. The old agent ends between two rounds and its state is on disk: messages arrive once and a file transfer goes on where it was. Tick first checks that the new code and relay.json load; if not, the old agent keeps running and tick prints a WARN. `fleet relay stop` still holds the agent down, also when it comes during the restart, and the back-off above applies.

**AUTH signs in without asking you afterwards** (v0.15.0, #74). Each sign-in still gets one heads-up line in DECIDE first and a row in the append-only auth log (`fleet auth log`, `fleet auth trace <time>`), but a clean one is `assumed-expected`: no question, no decision. If a prompt you can't place ever shows up, say so after the fact with `fleet auth unexpected-push --at <time>` (or `--signin A<n>`); it marks the earlier sign-in behind that time as `anomaly` and tells DECIDE. Details: docs/design/auth-desk.md, rule 7a.

**AUTH checks whose account it signed in before it says ok** (#714). A saved login can belong to someone else. `fleet auth end A<n> --result ok` first reads who is signed in on the sign-in's site (`fleet auth begin --site S`): `gh api user` for a git host, a profile endpoint or the account menu in the browser tab already on a web site (a tab cdp-toolkit opened hidden counts, and a tab that does not answer is skipped, #921), or a CLI's own whoami, and compares it with the account you expect there. You list those in `$FLEET_STATE/auth/identities.json` (yours, never in the repo), for example `{"sites": [{"site": "github.com", "kind": "git-host", "expect": "example-user"}]}`. A match logs ok with the account's handle. Another account is logged as `wrong-account` with the handle it found (an email shows only its first 3 characters and domain, never a password), the command exits 4, and the lane is told not to use the session. A site with no expected account says `ok-unverified`, plainly, and so does a web read after a `--flow password` sign-in (it ran in its own throwaway profile, so the tab in your browser is another session) unless `--cdp-base URL` names the browser it ran in. Details: `lib/fleet_auth_identity.py` and INTERFACES.md, AUTH desk.

**A lane can wait for a sign-in instead of polling** (#755). `fleet auth ask --what W --site S` names the site (the same name `fleet auth begin --site` uses), so AUTH picks its helper by it and the AUTH-ASK line and `fleet auth status` show `(site: S)`. `fleet auth wait --site S --timeout 900` (or `--ask A<n>`) blocks until that ask is fixed: exit 0 fixed, 1 no such ask, 3 AUTH ended the sign-in failed or cancelled, 124 timed out. It is read-only and any role may run it.

**AUTH brings lapsed tokens back on its own** (#77). `fleet auth restore git-host --host H --owner O` tries the cached gh token, then your signed-in browser (only when it is signed in as that owner), then your password injector, and asks DECIDE only when all three fail; it never switches the active gh account. `--scopes repo,read:org` asks for a token with those rights, and on a machine where gh has no account yet the first token is saved too (#1179). `bin/fleet-auth-githost` is a ready-made browser and injector step for GitHub (device flow, and a throwaway profile signed in by the injector with TOTP), and `--dry-run` shows every step resolved without running one (#89). `fleet auth renew` renews tokens before they expire (wire it into WATCH as a command source) and reports AWS SSO sessions about to expire, 2 hours ahead by default (`FLEET_AUTH_SSO_LEAD_HOURS`; `FLEET_AUTH_SSO=0` turns that off, #385), `fleet auth doctor` checks every token plus every repo whose `*DEPLOY_KEY*` Actions secret has no matching deploy key, `fleet auth rotate git-host` replaces a leaked token in the safe order (revoke first, mint after, and never a single-token revoke of a gh OAuth token, which takes its whole grant and keys with it), and `fleet auth keys git-host` lists the SSH, GPG and deploy keys a grant revoke would delete. `fleet auth claude-login` signs the Claude CLI back in to your subscription with no human step, and aborts before Authorize when the browser is signed in as any account but the expected one. `fleet auth mcp-login SERVER` renews an HTTP MCP server's OAuth grant the same way: the CLI's own login (`claude mcp login`, `codex mcp login --no-browser`, or `opencode mcp auth`) on a pty the kit holds, the authorize URL in a 0600 file for your own per-provider consent hook named in `auth/helpers.json`, then a wait and an optional verify call (#108). Details: docs/design/auth-desk.md, "Git-host tokens", "Claude subscription login" and "MCP server login".

The desks are the default (issue #9): every installer ends with `fleet desks up --cli <its CLI>` (`--no-desks` skips it), and `fleet launch` of a worker or probe lane brings the desks up first when the roster has no live ROUTE or DECIDE, or fails with `FAIL no desks: ...` and launches nothing (`--no-desks` or `FLEET_NO_DESKS=1` to launch anyway). `fleet tick` flags `WARN desks down: ...` when a desk pane of deskA, deskB or deskC is dead or missing (not a desk a `roles.toml` leaves out or has idle-parked). A second tmux session that links `deskA` (a phone or tablet view, say) mirrors the fleet: `fleet launch` links each new lane window into it too, without moving focus, and leaves sessions that do not link `deskA` alone (issue #96; `FLEET_LINK_DESK_SESSIONS=0` turns it off; a failed link is a WARN, never a failed launch).

**OUTBOX and `fleet outbox`** (#151, docs/design/outbox-desk.md). OUTBOX is a standing desk, the whole right column of deskC (it sat under DECIDE before #208), and since #230 a default one: `fleet desks up` starts it unless `roles.toml` `desks` or `--only` leaves it out. It owns one list of every message to people the fleet drafts, one state each (drafted, verified, staged, sent with its message id when the app gives one, dropped, stale, delivery-unclear), shown by `fleet outbox ll`. Lanes hand drafts to it with `fleet outbox add`, not to DECIDE. That gives OUTBOX one inbox line and one wake per new or changed draft (#1104), so a lane sends no message of its own; wording and recipient questions stay with DECIDE. Give `add` the app and the exact thread id (`--app teams --thread ID`); a second unsent draft for that thread stays separate unless its add names the first with `--join OLD` (#628). A joined draft keeps both texts, and nothing can be approved or sent until OUTBOX has stored one combined text with `fleet outbox merge` (#492). Without a thread id, a second open draft for a chat is refused with an `ASK` line (exit 3) until the caller picks `--join OLD` or `--separate`. `fleet tick` tells DECIDE about a draft that has waited 4 hours, then once a day, and asks its live owner to refresh it first; `fleet outbox recheck ID` says nothing changed. `fleet outbox refresh` (#557, docs/outbox-refresh.md) goes further: a lane lists what each claim in its draft cites, and `fleet tick` reads those refs cheaply (no model call), so the owner is asked to look again only when a cited PR, ticket, DECIDE call or other draft actually moved. `fleet outbox sync` reconciles against the chat app through an adapter in `outbox.json` (`docs/outbox.example.json` is a whosaid setup, `docs/outbox.whosaid-ledger.example.json` sends drafts added here through whosaid; both ship with sending off): sent messages, duplicates, compose-box text no draft owns, replies since staging. Agents never send on their own: sending is off by default, and Teams, Messages and Jira each have a switch of their own. With `send.enabled: true`, the app's switch on (`"switches": {"teams": true}`), the app in `send.apps` (default `["teams"]`) and a snapshot adapter, DECIDE shows the whole draft as a numbered card (`fleet outbox preview ID --card`) and the human types `send NUMBER`. The card first reads the draft's cites again (#739): while one moved, can't be read yet or its owner wasn't asked to look again, it prints `HOLD` lines and exits 3 with no card (`send.recheck_before_card`: `block` by default, `warn`, `off`). That approves exactly the version shown, once, for two hours, and OUTBOX sends it. If the draft, or whether it is sent or copied, changed after the card, nothing is recorded and a new card is shown. A draft that is copied by hand, or one whose delivery is unclear, is settled with `sent NUMBER` or `not sent NUMBER` in DECIDE; so is an approved draft the human sent by hand before OUTBOX did (by its number only), and with `adapter.posted` `fleet outbox sync` settles that one from the human's own post (#607). Without the number DECIDE takes it only when exactly one draft can be meant, and otherwise asks which. A bare `sent NUMBER` records nothing on its own (#619): unless the chat shows the post, DECIDE asks one line and only `confirm sent NUMBER` records it; `not sent NUMBER` (`fleet outbox mark-unsent ID --reason R`, DECIDE or the human's own shell) undoes a send recorded on a person's word, so `send NUMBER` works again. For every other app, or with a switch off, `fleet outbox copy ID` puts the verified draft on the clipboard as rich text and the human pastes and sends it; `fleet outbox switches` shows which way each app goes and why. `fleet doctor install` and `switches` also say when the installed whosaid is older than the version `outbox.json` needs (#599). A send command of your own also needs `send.snapshot` and `{approval_file}` in `send.command` (with the whosaid format, `adapter.show` defaults to `whosaid drafts show ID --json`, and `adapter.close` to `whosaid drafts mark-sent ID`, which closes a draft in whosaid once it is recorded sent here, #608); while one is missing the draft is copied, and `switches` names it. The copy route, the send route and the steps from one to the other are in docs/design/outbox-desk.md, "Turning Teams sending on". The receipt is written at send time, while the draft is already `delivery-unclear` (docs/design/outbox-desk.md, "The send receipt"), so a 0.x send command needs porting; `fleet update` names one it finds (#593). An unclear delivery is never tried again by itself: `fleet tick` reads the chat itself (`adapter.posted`, then `adapter.arrived`, whosaid 1.68.0, #634) and records it sent or not sent, and so for a draft copied and sent by hand; it asks DECIDE whether it arrived only when the chat can't tell. `fleet outbox status` lists each draft's number and state, with no recipient and no text. `fleet outbox cards` (#835, DECIDE or the human's own shell) prints the whole card of every verified or staged draft in one run, each numbered by its own showing exactly as `preview ID --card` numbers it: cites are read again first (a held draft prints `HOLD` lines and gets no number), an unchanged draft keeps its number, and `send N` approves only the version that card printed. Its last line, `Send cards: N ID VERSION; ...`, is the kit's own list of receipts, so no draft's text can forge one. It never sends, approves, stages or copies; the cite re-check it shares with the single card can turn a draft whose cite moved stale and ask its owner to look again, as any refresh pass does. The logs keep ids and hashes, never message text.

**A new reply stops a send** (#890). The card says when the chat was read, and the send reads it again right before it goes out. A new message, an edit, an unsend or a chat that can't be read stops the send and uses up that `send NUMBER`; DECIDE hears how many came and when, and a new card is needed. Teams needs to be told how to read a chat: `replies.teams` in `outbox.json` (both examples have it, `fleet doctor` prints the line when it is missing and names a `status` command in it that fails (#904), `fleet outbox read-check --app teams --thread ID` tries it without sending). Slack is still sent by the human, and so is email unless you turn it on (below). What counts and what stays open: docs/design/outbox-desk.md, "The reply check". OUTBOX's messages can't quote an old draft number either: `fleet outbox tell ID` writes the line with the current one (#891). A Teams draft to a group chat that doesn't exist yet names its members (`--member`, no `--thread`): the card says `New chat with A and B`, a chat with exactly them found by `replies.teams.find` or the ledger is used instead, and the send makes the chat once and records its thread (#948). A Teams channel is named with `--channel-id`, `--team`, `--channel` and `--new-post` or `--reply-to ROOT-ID`: it goes by `send NUMBER` only when the installed whosaid can post there and the channel can be read, otherwise by copy (#1047).

**Messages on a Mac** (#512, off by default). The kit can send an approved draft through the Messages app itself, with the same card and the same `send NUMBER`. In `outbox.json` set `send.enabled` and `switches.messages` to `true` and `send.builtin` to `["messages"]`. If you have no `send.command` for another app, also set `send.apps` to `[]`. Add the draft with `--app messages --thread ID`, where ID is the exact chat id, a phone number or an email address. Names aren't looked up, and a number or address needs exactly one existing chat. The one exception is a full number with `+` and country code that has no chat yet (#1228): its card says `New chat:`, and `send NUMBER` sends the first message to it, by iMessage only. If that number has no iMessage, the kit doesn't send it as SMS, and DECIDE asks you what came of it. Attachments can't go this way; use `fleet outbox copy ID`. The app that runs the fleet needs Automation access to Messages, and Full Disk Access to confirm that a message went out. Without Full Disk Access the message is still sent, and DECIDE asks you whether it arrived.

**Email through Gmail** (#1003, off by default). The kit can send an approved email through your own Gmail account, with the same card and the same `send NUMBER`. The card shows the account, every address, the subject, the text and whether it is a reply. Each approval makes one request, and it counts as sent only when that same email is found in Sent. In `outbox.json` set `send.enabled` and `switches.email` to `true`, add `"email"` to `send.builtin`, and name the account and the command that prints a short-lived token under `email`. Add the draft with `--app email --account ADDRESS --to ADDRESS --topic "Subject"`. No bcc and no attachments. Setup, scopes and what stays unclear: docs/design/outbox-desk.md, "Email through Gmail".

**Jira comments** (#709, off by default). The kit can post an approved draft as one comment on a Jira issue, with the same card and the same `send NUMBER`. In `outbox.json` set `send.enabled` and `switches.jira` to `true`, add `"jira"` to `send.builtin`, and add `"jira": {"api": "https://jira.example.com", "auth": {"type": "basic", "user": "me@example.com", "token": "keychain:NAME"}}` (`bearer` with no `user` for a personal access token). The token is a `keychain:` or `cmd:` reference that AUTH fills, never a value or an `env:` reference; when it is missing or refused nothing is posted and OUTBOX asks AUTH. Add the draft with `--app jira --thread ABC-12`, or `--app jira --chat jira:ABC-12` (#978). When you posted it by hand, `sent NUMBER` looks for your own comment on the issue and records it only when the words and links match (#979). The Markdown becomes Jira markup with links kept. A post with no clear answer is never tried again; DECIDE asks whether it arrived. Details: docs/design/outbox-desk.md, "Jira comments".

**Jira through the Atlassian MCP or your own command** (#724). Set `jira.sender` to `"mcp"` and OUTBOX posts the approved comment itself with the Atlassian MCP's add-comment tool, never with a comment id, then it is read back, as ADF, HTML or text (#980), by the kit when `replies.jira` names a command that prints comment texts, else by OUTBOX; the kit hands it the approved text once and records the result (`fleet outbox jira-body`, `jira-posted`). Or set it to `{"command": [ARGV, "{approval_file}", "{issue}"], "readback": [ARGV, "{issue}", "{comment_id}"]}` and the kit runs your commands, with no token on their command lines. Either way a read-back that doesn't say the approved text is recorded as sent but flagged `sent-unverified`, and DECIDE hears it; nothing is ever posted twice, edited or deleted. With the MCP or a command sender, `replies.jira` can name the kit's own reader, `["fleet", "outbox", "jira-replies", "{thread}", "{since}"]` (it needs `jira.auth`, reads only, and gives each comment's `own` and `text`), so `sent N` finds a comment the human posted by hand and a new reply stops the send. The MCP path needs a Claude OUTBOX desk with that MCP loaded (a Codex OUTBOX uses the command form), and its role guard denies the MCP tool whenever a comment id is passed. The live MCP round trip is unproven until the first real send. Real @mentions (#945): add a Jira draft with `--mention "Full Name=accountid:ID"` per person and write `@First` in the text; on Jira Cloud the kit's REST sender posts each as a mention of that accountId (REST v3, ADF) and reads the comment back by its id, as every sender does. An `@Name` no mention covers, mentions on a Server Jira, or mentions on the MCP path are refused rather than posted as plain text.

**Did the Teams message land?** (#778). whosaid exiting 0 on a send means Teams took the press, not that the message is in the chat. So after a confirmed Teams send the kit asks whosaid to read it back (`whosaid drafts delivered`, set as `adapter.delivered` or derived from a whosaid `drafts send` command). Only a full verdict records it `sent-verified` with the message id, the server time and where it was read (app or browser); anything else, an older whosaid without the verb included, records `sent-unverified` with a reason and DECIDE gets one call: landed or not landed. Nothing is sent again by itself. `fleet outbox check-delivery ID` or the MCP tool `outbox_verify {id}` reads the chat again later and only ever upgrades it. Details: docs/design/outbox-desk.md, "Did it land?".

**INBOX** (#345, a default desk since 1.0). INBOX watches the human's email, chat and (when switched on) live call transcripts and reports to DECIDE only: one `TASK-CANDIDATE` line per thing to do, an `FYI` line for something worth knowing, or a call for a real question. It never sends, replies, reacts, marks read, archives or moves anything; a reply worth giving is a draft it hands to OUTBOX with `fleet outbox add`, and its role files deny the outbox and chat-stager send and stage commands. Chat is read from a local cache sync, never the chat app. It reports each assigned ticket from the `tickets` source once, as a `TASK-CANDIDATE` with the id `ticket:<ref>`, and never starts work on one. Mail in its standing poll that only notifies about a PR, a review or a ticket is dropped; a digest you ask for still shows every entry. `fleet desks up` starts it in deskB. `fleet desks off INBOX` keeps it down, and so does a `roles.toml` `desks` line that names none of INBOX, WATCH and LISTEN; add `INBOX` to that line to start it. Starting the desk turns on no source. It wakes on the kit's `cron:15m` to run `fleet inbox poll` (a `[wake]` entry for `inbox` beats it, and the cost-mode preset keeps it), can be idle-parked (as WATCH was on 0.x; a parked INBOX gets its cron wake, which reopens it, #782; the cost-mode preset parks it after 10m idle, under its 15m wake, so it parks between wakes, #789), and is not a night desk. Which mail tool and chat cache feed the poll is the box's own config, never the kit's. INBOX reads only the sources and conversations the human accepted (#402, see [INBOX sources](#inbox-sources-fleet-inbox-poll)). Three switches in `inbox.toml` (`live`, `mail`, `chat`) turn each kind on or off, and `live` ships off (#449).

**BROWSE and `fleet browse`** (#84, docs/design/browse-desk.md). BROWSE is the standing browser desk, under LISTEN in deskC (it sat under LEARN in deskB before #208). ROUTE, DECIDE, LEARN, WATCH and LISTEN never drive the browser: they hand BROWSE the task with `peer_send` and get the result back the same way. Lanes keep driving cdp-toolkit themselves, and AUTH runs its own sign-ins. `fleet browse claim|release <token|target>` records a tab lease for a lane on top of cdp-toolkit's own `claim_page`/`release_page`; it is advisory and never a gate. A parked or stopped lane loses its leases at the next `fleet tick` or on `fleet park`/`fleet stop`, and `fleet tick` shows the leases per lane next to the tab count, with how many are stale (`fleet browse leases` marks which, and why); `fleet browse reap` closes only proven leftovers (#391), and only with cdp-toolkit 3.15.0 or later, which closes a tab only when nothing in it can be lost (`close_page` with `ifUntouched`; an older cdp-toolkit closes nothing and keeps the queue): cdp-toolkit's record says a server opened the tab and it was not kept on purpose, the tab is still in the tab group it was put in, its opener is gone, no live lease or live lane holds it, and it is not on screen. Drag a tab out of its group and it stays. This needs `CDP_TAB_GROUPS=1` on the cdp-toolkit servers; a tab that was never grouped, hidden tabs (`CDP_HIDDEN_TABS=always`) included, is left open, and reap's last line counts those. It lists and closes in one browser, `FLEET_CDP_URL` or else cdp-toolkit's own default endpoint (`CDP_BASE` and friends), and refuses when the two name different ones (#379). `fleet browse relaunch` brings a dead debug port back with a lock (TTL `FLEET_BROWSE_LOCK_TTL`, default 120 s): one lane relaunches, the others wait for the port, and a stale lock is taken over. `fleet browse fg -- CMD` runs foreground jobs one at a time and puts the previous front tab back. `fleet browse wake-tab --target ID -- CMD` runs CMD against a hidden tab the calling lane opened itself, without a click from you: the page is told it has focus while CMD runs, and only if it still says hidden does the tab come to the front, for at most 5 seconds, after which your tab and app are put back (also when it crashes). It comes forward only after 2 seconds without keyboard or mouse input, and not at all when you keep typing for 30 seconds or when its window is minimized. On a system where that can't be read (not macOS) it says so and doesn't wait. It names the step that failed, and refuses a tab that isn't the lane's. `--hold SECS` keeps the quiet way on while a lane makes its own cdp-toolkit calls. `fleet browse topics [--dry-run]` sorts your own ungrouped tabs into tab groups by topic (#392). It runs only when you run it and never closes a tab. The topics are yours, in `~/.config/fleet/tab-topics.json` (`docs/tab-topics.example.json`); tabs that are grouped, pinned, an agent's or leased stay where they are. It uses cdp-toolkit's tab-group helper, a small extension (`tabs`, `tabGroups`, `debugger`) that stays in the browser profile; `--dry-run` installs it too. No site recipes ship in the kit.

**Reserved browser tabs** (#451). A lane keeps a tab it opened with `fleet browse tabs reserve TARGET`, and no other lane can claim that tab through `fleet browse`. `fleet browse tabs reopen ID` returns the tab, or opens a new one at the saved address when the old one is gone. A tab counts as gone once two `fleet tick` runs at least 60 seconds apart have both found it missing, or right away after the browser restarted. Before that, `reopen` refuses and says it is waiting. `fleet browse tabs release ID` drops the reservation and leaves the tab open. A reserved tab idle for `FLEET_BROWSE_IDLE_SECS` (1800 s) is parked by `fleet browse tabs sweep`, which `fleet tick` runs: it is closed only when cdp-toolkit 3.15.0 or later shows that nothing in it can be lost, and `reopen` opens it again at the same address. Any other tab stays open, `fleet browse tabs list` says why, and it is tried again after another idle period. The tab still closes when the cdp-toolkit server that opened it ends, unless `CDP_CLOSE_ON_EXIT=0` is set in the environment of that server; `reopen` then opens the saved address. Leftover agent tabs that no lane reserved are not closed for you: with browser jobs on, `fleet tick` only prints how many there are.

**Browser jobs** (#483, off on a new install; the move from 0.x can turn them on). A lane can hand a browser job to a session that starts on demand: `fleet browser-job request --text "what to do and what to report back"` (or `--text-file F`). It prints a job id, and the result comes to the lane's inbox. `fleet browser-job list` and `show ID` read the jobs; `cancel ID` takes back your own while it is queued.

- **Turn it on** with `{"enabled": true}` in `browser-jobs.json` in the fleet config dir (`$FLEET_CONFIG_DIR`, else `$XDG_CONFIG_HOME/fleet`, else `~/.config/fleet`). While it is off, `request` exits 3 and saves nothing. The session uses the CLI and model set for the `browse` role, and that CLI needs cdp-toolkit in its own config.
- **No secrets in a job.** Every lane can read every job's text and result.
- **One job at a time.** The session, `BROWSER-JOBS`, stops after 3 minutes without work (`"idle": "10m"` changes that). When a job needs you in the browser, its pane shows in the adaptive desk layout; without that layout DECIDE gets a line that names the tmux window.
- **A job cut off in the middle is not run again.** It is reported as `unclear`: check the page before you ask again.
- **Approval stays where it was.** The session is told to take posts, sends, purchases and deletes to DECIDE and sign-ins to AUTH. That is an instruction to the session; no code checks what it does on a page.
- **A tab can go to the lane that asked.** While a job runs, the session can run `fleet browser-job tab ID LEASE` for a tab it opened. The tab becomes a reservation of the lane that asked, stays open, and the result names the reservation, never the address. The lane gets it back with `fleet browse tabs reopen`, and a parked lane keeps it. If the lane is gone or its name was reused, the command is refused and the tab stays with `BROWSER-JOBS`. The session's prompt tells it to run this; no code forces it to, so a tab it does not hand over stays with `BROWSER-JOBS`. A job requested before this change has no lane id saved, so its tab can't be handed over. An idle reserved tab is parked as above. Other tabs nobody uses any more are not closed: with browser jobs on, `fleet tick` prints how many are left, and with browser jobs off and no BROWSE desk nothing reaps them. The standing BROWSE desk works as before.

**Adaptive desk layout** (#446). Every `fleet update` that applies turns it on for the fleet's tmux session at the end, also when you type the update inside tmux; `fleet desks layout enable` turns it on by hand, inside tmux or outside. Both only move the live desk panes; no desk is started or stopped. If that step fails, the update still counts as done: it prints a `WARN` and you run `fleet desks layout enable` again. With no fleet session, or no live ROUTE of this fleet in it, at update time nothing is turned on (it says so). `FLEET_DESK_LAYOUT=1 fleet desks up` still turns it on too. ROUTE and DECIDE then share `deskA`, and AUTH, INBOX and OUTBOX show there only when asked for: `fleet desks layout show AUTH` and `fleet desks layout hide AUTH`. A desk has to be running to show. Hiding one moves its pane to a window of its own; the desk keeps running and keeps what is typed in its input. From 101 columns up the two stand side by side, half and half until you move the divider (see below). On a narrower terminal ROUTE is one row above DECIDE, which keeps 80 columns by 18 rows when the terminal has room. A pane that doesn't fit waits, the status row says so, and it comes back when the terminal grows. `fleet desks layout disable` (or `FLEET_DESK_LAYOUT=0 fleet desks up`) puts the old layout back; if a disable is interrupted, run it again. A later update keeps that disable, or a disable that was cut off (it prints `adaptive desk layout left off`), even one that reruns desk steps; only the move to 1.0, which needs the layout off first, turns it on regardless. If the move's layout step did not work, the next update tries it again. A rollback of the move turns the layout off again, as it was before. `fleet desks layout enable` turns it on again, from inside tmux too. The choice is also kept in `desk-layout.json` in the fleet's state directory (#674), so after the tmux server is lost and made again, `fleet desks up` (which `fleet restore` and `fleet desks restart` run) and `fleet restore` with every desk live put the layout back by themselves: the status line, the burn pane, `hidden-route` and prefix `R` with it. With no such file, roles.toml `deska_burn_pane = "on"` turns it on the same way. A disable is kept the same way, so a new server starts without the layout after one. Each `fleet desks layout enable` writes one line to `desk-layout.log` saying what it put back, or that it was already on, and `fleet doctor` flags `deska_burn_pane = "on"` while the fleet session has no layout.

**The divider stays where you put it** (#1233). tmux shares a change of the window's size equally between the panes, so zooming the terminal or switching to one of another size used to move the divider between ROUTE and DECIDE. Now the split goes back to your ratio within about a second of a resize. Drag the divider, or press tmux prefix Ctrl-arrow or Alt-arrow, and that is the new ratio, at every size from 101 columns up (at any width in the other desk windows, and with the adaptive layout off); the last move wins. Until you move it, ROUTE and DECIDE share the width half and half. ROUTE keeps at least 20 columns and DECIDE 40. The line between AUTH and ROUTE works the same way, and so do the splits of `deskB` and `deskC`, and of `deskA` with the adaptive layout off; these keep the split they had before the resize until you move one. If tmux refuses a split, it is tried five times, `desk-layout.log` in the fleet's state directory gets one line, and the next try comes after a new window size, a move of yours, a `divider reset` or another desk in the window.
- **Only your own hand changes it.** A resize, a zoomed pane, a desk that restarts or a command that names its pane (`resize-pane -t`) never does. tmux can't tell a few cases apart, and they count as yours: a resize command with no `-t` while you are in the middle of a prefix key, and, within 10 seconds after you moved the divider, a `next-layout`, a pane broken out and joined again in one command, or a resize from a tmux hook you wrote yourself. The other way round, a move can be lost when the window changes size within half a second of it, or while a desk in that window is still starting. The ratio is in `desk-divider.json` in the fleet's state directory, so an update or a tmux restart keeps it.
- **Dragging needs tmux's mouse.** The kit's default (`tmux_mouse = "off"`) leaves the mouse to your terminal; the keys work without it. A resize key you bound yourself outside the prefix table, or without `-r` (or with tmux's `repeat-time` at 0), is put back instead of remembered.
- `fleet desks layout divider status` shows what is remembered, `divider reset` goes back to half and half (AUTH 40%), and `divider off` switches all of this off: the layout is then what it was before, DECIDE's 80 columns included. `divider on` switches it on again and still knows your ratio. Run them in a shell outside a lane, or from ROUTE.

**The burn pane in deskA** (#644). With roles.toml `deska_burn_pane = "on"` (an applied `fleet update` adds that line unless your file already sets the key), the adaptive layout runs `fleet burn-pane --watch 30` in ROUTE's spot, left of DECIDE, with AUTH over it when shown. ROUTE moves to a window of its own, `hidden-route`, the way a hidden desk does: same pane, same process, messages reach it as before. To look at it, `fleet attach ROUTE` (or select the window); to swap it back into deskA, press tmux prefix `R` or run `fleet desks layout swap-route`, and the same again puts the burn pane back. If the burn pane's command ends, ROUTE takes its place again until the next `fleet desks layout refresh` or `fleet desks up`. Set `deska_burn_pane = "off"` and run `fleet desks layout refresh` to put ROUTE back for good; `fleet desks layout disable` also puts ROUTE back and ends the burn pane. A prefix `R` you bound yourself stays yours: then only the command swaps.

**Upgrading a fleet from before deskC** (#208). A running fleet with BROWSE under LEARN in deskB, or OUTBOX under DECIDE in deskA, keeps working: the next `fleet desks up` moves each live BROWSE and OUTBOX into deskC with tmux `join-pane` (or `break-pane`), keeping the same pane ids, and prints `OK BROWSE moved to deskC (pane %N, same id)` (the same for OUTBOX). LISTEN is new, so `fleet desks up` starts it; `fleet desks restart LISTEN` and `fleet desks restart OUTBOX` work, and `fleet desks up --only LISTEN` is accepted. WATCH and every desk whose role text changed (ROUTE, DECIDE, LEARN, BROWSE) pick the new text up on `fleet desks restart`.

**Migrating from pre-kit desks.** A fleet whose routing and decision desks are older sessions (ORCHESTRATOR, DECISIONS, LISTENER) moves over without two desks answering at once: each old desk writes a handoff (`fleet handoff ORCHESTRATOR`, or its own handoff file), then is stopped (`fleet stop NAME`); then `fleet desks up --handoff DIR` starts each new desk on its predecessor's file, `DIR/<DESK>.md` or the old name's (`ORCHESTRATOR.md` for ROUTE, `DECISIONS.md` for DECIDE, `LISTENER.md` for WATCH). `fleet handoff` writes to `$FLEET_STATE/handoff`, so `--handoff "$FLEET_STATE/handoff"` picks those up. It refuses while an old desk is still live in the roster.

- `bin/fleet` launches and lists lanes (`fleet launch`, `fleet ls`, `fleet attach`, `fleet layout`, `fleet stop`). `bin/tafk` is the same command under a second name (a symlink to `fleet`), so `tafk <anything>` runs `fleet <anything>`.
- `bin/fleet-update` moves the kit to the latest release (`fleet update`, `tafk update`).
- `bin/fleet-goal` creates, validates and turns a living goal file into a `/goal` condition.
- `lib/fleet_mesh.py` is a stdlib-only stdio MCP server (`peer_list`, `peer_send`, `peer_inbox`, `decision_open`, `decision_list`, `decision_answer`) for CLIs without native messaging.
- `peer_send to="NAME@FLEET"` reaches a lane in another fleet on another host (#93): the message goes to a relay outbox, sealed per fleet pair (X25519 + ChaCha20-Poly1305, stdlib) so the relay sees ciphertext only, and the far fleet delivers it locally once and in send order (a parked lane reopens), then a `RELAY-ACK ... delivered|queued|refused` line lands in the sender's inbox. `fleet relay send bravo "text"` with no lane named reaches bravo's ROUTE desk, the default door, and `NAME@bravo` still reaches lane NAME (#340). Peers, keys and the allowlist of lanes each peer may reach (default: every desk plus every roster lane, read when the message arrives; an `allow` list narrows it) live in `$FLEET_STATE/relay.json`; an unknown fleet is refused, never delivered locally. Neither host opens a port. Contract: INTERFACES.md, Fleet-to-fleet relay.
- `fleet relay` moves those messages (#93): `fleet relay join --name alpha --endpoint https://relay.example.net` sets a fleet up in one command (tools, key, token, relay.json, peers, admission or an admit request for the relay's admin, start; see "Fleet to fleet: joining a relay"). Under it, `fleet relay init` makes the key, token and relay.json and prints the public key and the token's SHA-256; the relay's admin runs `fleet relay admit` with those two values; `fleet relay start` runs one agent per fleet as a side run (`ls`, `status`, `stop`) that pushes the outbox and long-polls the relay. A message for a fleet whose agent is down waits at the relay and is delivered and acked once that agent starts. Two relays speak the same protocol: `lib/fleet_relay_server.py` (stdlib, SQLite) for any host behind TLS, and a Cloudflare Worker with one Durable Object in `deploy/relay/cloudflare` (setup: its DEPLOY.md). Contract: INTERFACES.md, fleet relay.
- `fleet relay send-file worker-1@bravo ./call-0001 --wait 120` carries files or whole directories over the relay's 64 KiB per-message cap (#335): one transfer is cut into sealed chunks of about 58 KB, the far fleet asks again for any chunk lost on the way, checks every hash, and only then moves the files into its drop dir in one rename (`$FLEET_STATE/relay/files/<from fleet>/<transfer id>/`, file names kept), so a lane never sees half a transfer. The receiving lane gets a `RELAY-FILE` line with the path; the sender gets `DELIVERED` (or `RELAY-FILE-ACK` in its inbox). No relay change: both relays carry the chunks as ordinary messages. See "Fleet to fleet: sending files".
- `rules/AGENTS.fleet.md` holds the fleet operating rules. They're a layer on top of your home instructions, the way a subclass extends a base class (see [The rules layer](#the-rules-layer-agentsfleetmd)).
- `skills/` has five skills: running the decisions desk, launching a goal lane, checking a peer before relaying, refuting claims before opening a call, retiring the fleet into handoffs.
- `.claude-plugin/` (its `plugin.json` carries the MCP servers) and `hooks/hooks.json` make this checkout the Claude Code plugin `fleet` (marketplace `fleet-kit`): the skills load as `fleet:<name>`, with the fleet-mesh and pinned cdp-toolkit MCP servers and the skill add-on hook (#79), plus the rm-dialog gate, a PreToolUse(Bash) hook that denies the command shapes behind Claude's dangerous-removal prompt, with a rewrite (#373). In a lane it also refuses a recursive delete on an unchecked variable and a tmux kill that names no server (#1127); `codex exec` and `opencode run` started in a lane, and OpenCode v1 lanes, get those two checks as well.

## The rules layer (AGENTS.fleet.md)

The fleet rules sit on top of your own instructions and never replace them. Your home AGENTS.md (and whatever it imports) loads first and stays in force. A fleet rule overrides a home rule only where it says **Overrides home**, and on any other real conflict the home rule wins.

Install renders `rules/AGENTS.fleet.md` once, with your desk names filled in, to `~/.config/fleet/AGENTS.fleet.md` (`$FLEET_CONFIG_DIR`, else `$XDG_CONFIG_HOME/fleet`). The names are saved in `rules.env` next to it. Installers, `fleet rules refresh` and updates keep them, even when the environment holds another name, so an old `FLEET_HUMAN` left in the tmux server's global environment, which every new pane inherits, never wins; the environment only fills a name `rules.env` does not have yet, and a differing one is named in one printed line. To rename, pass `--human NAME`, `--decide NAME` or `--route NAME` to an installer or to `fleet rules refresh`, so `fleet rules refresh --human 'Ann Lee'` renames. Your own lines in that file stay as they are; only `fleet rules uninstall` without `--cli` deletes the file. The kit reads the file as data, not as a shell script, so a name that needs the shell, such as `FLEET_HUMAN=$USER`, is refused with its line number. Write the name itself, in single quotes when it has spaces or special characters. Each CLI then picks up that one file in its own way:

| CLI | How it loads the rules |
|---|---|
| Claude Code | one line in `~/.claude/CLAUDE.md`, `@~/.config/fleet/AGENTS.fleet.md`, inside `<!-- fleet-rules:begin/end -->` markers placed after your own imports (a symlinked or git-tracked CLAUDE.md is not edited: the installer prints the line for you to add) |
| OpenCode | the file's path in `opencode.json` `instructions` (your own entries stay first) |
| Codex | no include exists, so the rendered text is merged into `$CODEX_HOME/AGENTS.md` between the markers |
| Kiro | a copy at `steering/AGENTS.fleet.md` (Kiro loads every global steering `*.md`) |
| Antigravity | a copy at `config/rules/fleet-rules.md` with `trigger: always_on` |

Running install again, or `fleet update`, re-renders the file, so the import line is added exactly once. The same refresh (`fleet rules refresh`, which `fleet update` runs from the new release) also re-renders the copies an install made from the kit, only for the CLIs that have them: the role files (Codex profiles, OpenCode, Kiro and Antigravity agents) in either rules scope, and the Antigravity skill copies, so an update leaves no CLI on the old release's roles or skills (#625). It also refreshes Codex's outbox deny rules and moves the OpenCode plugins the installer cloned to the kit's pins (#542). A CLI that can't be refreshed (a comment in `opencode.json`, a download that fails, a folder that can't be opened, or files in another folder because `CODEX_HOME` or the like was set at install and isn't now) doesn't stop the others: a `STILL OLD:` line names it with the command to run, and `fleet update` exits 4. A CLI that `FLEET_CLIS` leaves out gets a note instead. A kit file you had edited is replaced, named in a `WARN: you had changed ...` line, and kept as a copy whose path the line gives (the first refresh on this version can't tell an edit from an older release's text, so it lists every kept copy, on a Claude-only machine too). A CLI you removed since keeps its files, and a note says where they are. An Antigravity skill the kit no longer has is moved to the state folder's `install-backups`, or left alone when you had edited it. After `fleet uninstall` the role files stay but can't be refreshed, so an update names those CLIs too (not one you removed). An Antigravity `--link` install stays linked, and a skill symlink into another tree is left alone. An older inline rules block is swapped for the import in place, and your text around it is kept. `fleet rules refresh` re-renders by hand. `fleet uninstall [--dry-run] [--cli LIST]` takes the layer out again: the import and the merged blocks with their markers, the OpenCode entry, the Kiro and Antigravity copies, and (when no `--cli` is given) the rendered file and `rules.env`. Your own text, skills, roles and MCP entries stay. `FLEET_LIVE_RULES=1 test/test_rules_live.sh` asks each installed CLI whether it can see the rules.

**A second machine that shares your dotfiles.** The import line (and the OpenCode `instructions` entry) can come over in a dotfiles pull, but `~/.config/fleet/AGENTS.fleet.md` is written only by the installer. Until it runs there, the import points at a file that isn't there yet. On that machine, after the pull, run each CLI's installer once:

```bash
bash install/<cli>.sh --no-desks   # claude, codex, opencode, kiro or agy; --no-desks leaves the desks alone
```

`fleet update` is enough only where the layer was installed before (v0.11.0 or later): it re-renders what's there and prints `no fleet rules layer installed` otherwise. On a machine that last installed an older kit, run the installers.

### Rules scope: every session, or fleet lanes only

The table above is the `global` scope, the default: every session of that CLI on the machine loads the fleet rules, fleet lane or not. To keep them out of your plain sessions, switch to the `lanes` scope:

```bash
fleet rules refresh --rules-scope lanes    # or pass --rules-scope lanes to any installer; fleet rules scope prints it
```

The scope is saved in `rules.env` (`FLEET_RULES_SCOPE`, which the environment can also set), so later installs and `fleet update` keep it. In `lanes` scope no home config carries the rules, and each fleet lane gets them with its role prompt instead:

| CLI | lanes scope |
|---|---|
| Claude Code | no `CLAUDE.md` import (an existing import or older inline block is taken out; a symlinked or git-tracked file gets a WARN naming what to remove). `fleet launch` writes `$FLEET_STATE/launch/<name>.role.md`, the role text followed by the rendered rules, and passes that one file to `--append-system-prompt-file` (Claude keeps only the last of two such flags). Desks, workers and resumes all go through it. |
| Codex | no block in `$CODEX_HOME/AGENTS.md`; the rules are appended to `developer_instructions` in each `fleet-<role>.config.toml` profile (a launch-time `-c developer_instructions=` would replace the profile's text) |
| OpenCode | no `instructions` entry; each `fleet-<role>` agent's prompt points at `~/.config/fleet/lanes/<role>.md`, the role text followed by the rules |
| Kiro | no steering copy; the rules follow the role text in each `fleet-<role>` agent's inline prompt |
| Antigravity | no global rule file; the rules follow the role text in each `fleet-<role>` agent |

Kiro and Antigravity lanes are covered only when they start as the kit's `fleet-<role>` agents; a plain Kiro or agy session started inside a lane window does not get the rules in `lanes` scope. `fleet rules refresh --rules-scope global` moves back: it restores the Claude import, the Codex block and the OpenCode entry and re-renders the role prompts without the rules; rerun `install/kiro.sh` or `install/agy.sh` for their global files. If a CLI can't be refreshed, the scope stays `lanes` and the command says what to fix; run it again after that. A running lane keeps the prompt it started with until it restarts. In `lanes` scope `fleet doctor install` says so on the import row and flags a fleet import left in `CLAUDE.md` (or a file it imports) in `lanes` scope.

If a script outside the kit regenerates a CLI's home rules file (for example a dotfiles step that rebuilds `~/.codex/AGENTS.md` from your own AGENTS.md), the merged Codex block goes with it. Rerun `bash install/codex.sh --no-desks`, or have that script carry the `<!-- fleet-rules:begin/end -->` block over. The live probe catches this: Codex fails it until the block is back.

## Quick start

Common first steps: clone the repo, then run the installer for your CLI. Every installer is idempotent, retires the v0.1.x role names (desk, orchestrator, listener) on upgrade, takes `--dry-run` (prints every change, writes nothing), `--prefix DIR` (default `$HOME/.local`; symlinks `bin/fleet`, `bin/fleet-goal` and `bin/tafk` into `DIR/bin`, so put that on PATH) and `--trust DIR` where the CLI needs it. Placeholders in the rules come from `--human NAME`, `--decide NAME` (default `DECIDE`) and `--route NAME` (default `ROUTE`), saved in `rules.env` for later runs; on a first install `FLEET_HUMAN`, `FLEET_DECIDE` and `FLEET_ROUTE` in the environment work too.

### Claude Code
```bash
install/claude.sh --trust ~/work/project          # the fleet plugin (skills as fleet:<name>), the cdp-toolkit pin, one @ import of the fleet rules in ~/.claude/CLAUDE.md, bin symlinks, then fleet desks up
install/claude.sh --mesh                          # optional, only without the plugin: registers fleet-mesh user-wide; lanes get it from the plugin (--plugin-dir)
install/claude.sh --no-cdp-toolkit                # skip installing the pinned cdp-toolkit (bin/fleet-cdp-toolkit falls back to a download per run)
fleet desks up --dir ~/work/project              # the five desks (the installer already ran it; rerun for another --dir): deskA (AUTH over ROUTE | DECIDE), deskB (INBOX), deskC (OUTBOX)
fleet-goal new /tmp/lane-a.goal.json --goal "..." --report-to ROUTE
fleet-goal condition /tmp/lane-a.goal.json --report-to ROUTE > /tmp/lane-a.cond.txt
fleet launch lane-a goal /tmp/lane-a.cond.txt     # roles.toml [cli] worker, then desks, then claude; --cli C picks one, --tools says what it may need, --needs browser checks that CLI, --needs monitor selects Claude
```

Claude Code skills come from the plugin, so nothing is copied into `~/.claude/skills`: the installer runs `claude plugin marketplace add <this checkout>` and `claude plugin install fleet@fleet-kit --scope user`, and the plugin reads `skills/` straight from this checkout, so `fleet update` moves them. A rerun sees the plugin and runs nothing. Each `claude` call is bounded by `FLEET_CLAUDE_CALL_TIMEOUT` (default 60 seconds); a failed or timed-out call, or no `claude` on PATH, is a WARN with the command to run by hand, and the rest of the install goes on. If the plugin's checkout was moved or deleted (the `fleet-kit` marketplace dir is gone, and Claude Code keeps serving its cached copy of the old plugin), the installer re-points it here with `claude plugin marketplace add <this checkout>`, which re-points the marketplace in place, no `marketplace remove` needed. If the plugin loads from another checkout that still exists, or is disabled, the installer says so, leaves it, and prints the one command that moves it. `--link` has no effect for Claude Code (it still applies to Antigravity).

If `~/.claude/settings.json` is a symlink or sits inside a git work tree (a dotfiles repo), the installer does not run `claude plugin install`, which would write it. It prints the two keys to add to that file instead, then picks them up on the next run:

```json
{"extraKnownMarketplaces": {"fleet-kit": {"source": {"source": "directory", "path": "<this checkout>"}}}, "enabledPlugins": {"fleet@fleet-kit": true}}
```

`--allow-git-dir` runs the install anyway. Kit skills an older install copied or linked into `~/.claude/skills` still load, under their plain names, next to the `fleet:` ones: the installer and `fleet doctor install` name each one and never delete them. A link, or a copy equal to this kit or an older release, gets the `rm` that removes it; a copy that matches no release (it may hold your local edits) gets a `mv` into `$FLEET_STATE/install-backups/claude-skills/` instead, with a pointer to the per-skill add-on (`~/.config/fleet/skills/<name>.local.md`) to keep those lines in. Fleet lanes load the plugin per launch (`--plugin-dir`), and its server is the lane's mesh, so lane tools are `mcp__plugin_fleet_fleet__*` (#756; they were `mcp__fleet__*` before, so update any setting or script keyed on that prefix). A lane whose settings deny `plugin:fleet:fleet` gets the launcher's own `fleet` entry instead and keeps `mcp__fleet__*`; a probe lane loads no plugin. Don't add a user-wide `fleet` server (`--mesh`) next to the plugin: every session would load the mesh twice, and `fleet doctor install` flags it. To remove the plugin: `claude plugin uninstall fleet@fleet-kit && claude plugin marketplace remove fleet-kit`. If you add those keys to a running Claude Code session, run `/reload-plugins` or restart it, and restart other sessions that were already open: such sessions could show a failed `cdp-toolkit` (ENOENT) until restarted (#95). The plugin's servers now fall back to the kit of the `fleet` on PATH when the plugin root has no such file. Keep your own user-scope `cdp-toolkit` by adding `{"serverName": "plugin:fleet:cdp-toolkit"}` to `deniedMcpServers`.

The installer also installs the one pinned cdp-toolkit (`bin/fleet-cdp-toolkit install`, see `deps/cdp-toolkit.json`) unless you pass `--no-cdp-toolkit` or set `FLEET_CDP_INSTALL=0`. Its MCP server closes the agent tabs it opened when it exits and allows 20 of them at a time; if you run one shared HTTP server for many lanes, raise `CDP_MAX_AGENT_TABS` (`0` = no cap) in its environment (#375). Set `CDP_TAB_GROUPS=1` there too: each agent tab then goes in a tab group named after its label (`agents` without one) and a tab opened for you goes in `For you` (`CDP_TAB_GROUP_PERSON` renames it). `fleet browse reap` needs it (#391).

`~/.claude/CLAUDE.md` gets the same care. If it is a symlink (into a dotfiles repo, say) or sits inside a git work tree, the installer leaves it alone: no write and no backup file. It prints a WARN that names the repo, the file to edit and the one line to add (`@~/.config/fleet/AGENTS.fleet.md`). It also suggests a `*.local.md` the file already imports, or `~/.claude/CLAUDE.local.md`, to keep the line out of the repo. Once you have added the line by hand, the installer and `fleet doctor install` both see it. A plain `fleet rules refresh` never edits CLAUDE.md. `fleet rules refresh --rules-scope lanes|global` and `fleet uninstall` follow the same rule, printing the lines to add or remove. `--allow-git-dir` lets either one edit the file, with no backup next to it (git holds the old copy).

An install or `fleet rules refresh` run with a changed `HOME` (a sandbox check inside a fleet lane, say) stops before any write when a config override still points into your login home (#615). A lane exports `FLEET_CONFIG_DIR` and `CODEX_HOME`, and the installers read those before `HOME`, so the scratch `HOME` alone used to leave the live rules and codex config as the target. The check covers `FLEET_CONFIG_DIR`, `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `KIRO_HOME`, `FLEET_AGY_HOME`, `FLEET_OC_CONFIG_DIR`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `FLEET_STATE` and `FLEET_PREFIX`. It exits 1 naming each one and its value. Unset them to write under the new `HOME`, or set `FLEET_INSTALL_ALLOW_INHERITED=1` to write there on purpose. `--dry-run` only warns. With `HOME` equal to your login home (a normal install in your own shell) nothing changes, and an override inside the changed `HOME` is fine.

`fleet update`'s 1.0 migration applies the same check to its own writes (#616), and refuses in `--dry-run` too, since `fleet update` runs that preview before it moves the kit; `--check` only reads.

### Codex CLI
```bash
install/codex.sh --trust ~/work/project           # Codex rules, fleet MCP entry, trust entry, and role profiles
fleet launch --cli codex lane-b goal /tmp/lane-b.cond.txt
```

The Codex installer adds the Fleet MCP entry to `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`) without rewriting other entries or comments, and writes `fleet-<role>.config.toml` profiles under `$CODEX_HOME`. A desk 1.0 retired (WATCH, LEARN, LISTEN, BROWSE) gets no profile once it is gone, and the installers and `fleet rules refresh` move one an older run wrote aside to a `.fleet-bak` copy; the OpenCode, Kiro and agy role agents work the same way (#653). Rerun it after moving the kit to update an older installer entry in place. Run `fleet install codex --uninstall` to remove the MCP entry, or add `--dry-run` to preview the removal. If the entry has custom settings, uninstall asks you to review the entry before removal.

Every `fleet launch --cli codex` (tmux and ACP) passes per-launch overrides so unattended lanes never stall on interactive prompts without mutating your personal `config.toml`: workspace and git-root trust, `--dangerously-bypass-hook-trust`, startup and in-app update checks off (`-c check_for_update_on_startup=false`, so the "Update available ... Update now / Skip" menu never draws; if a Codex build or managed config draws it anyway, the launcher presses Esc, the menu's own Skip, at most twice and never Enter, then goes on), `tui.resume_cwd = "current"`, archived sessions unarchived automatically before `codex resume`, model-retirement and external-config migration modals suppressed (including upgrade targets from `models_cache.json`), `request_user_input` and `request_user_input_async` removed from the model's tools (questions go to DECIDE via `decision_open`), and MCP elicitation and tool-install prompts disabled. If Codex stops at a sign-in or account-mismatch screen anyway, the launcher sends zero keys, closes the stalled pane, and files an ask with AUTH (`fleet auth ask`). To renew an HTTP MCP server's OAuth grant for Codex from AUTH, run `fleet auth mcp-login SERVER --cli codex`.

An older codex-cli refuses a newer model at the first turn (`... not supported when using Codex with a ChatGPT account`), so a tmux codex launch with a model first asks that binary's own catalog (`codex debug models`: no turn, no tokens) with the lane's `CODEX_HOME` (#669). When the catalog lacks the model, the launch prints a `fleet: WARN` line naming the binary, its version and the model, and still starts the lane: under an API key or another provider the catalog may not apply. `fleet desks up` does the same once, before any desk starts, for the models its codex desks get (`WARN codex desks: ...`), and `fleet doctor install` lists one `codex` item per model a codex lane would get (`stale` when the catalog lacks it). Anything the check can't read (no `debug models`, a timeout, bad JSON) is no finding; a dry run skips it; `FLEET_CODEX_MODEL_CHECK=0` turns it off. Helper: `lib/fleet_codex_model.py`.

### OpenCode (v1 and v2)
```bash
install/opencode.sh                               # goal + compact plugin clones, plugins + mcp + role agents in opencode.json/tui.json, rules, kv.json upsell modals off
fleet launch --cli opencode lane-c goal /tmp/lane-c.cond.txt
```
`install/opencode.sh` writes under `${FLEET_OC_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/opencode}` and marks `${XDG_STATE_HOME:-~/.local/state}/opencode/kv.json` (`go_upsell_dont_show`, `go_upsell_account_rate_limit_dont_show`) so rate-limit upsell dialogs do not pop over TUI lanes. Every `fleet launch --cli opencode` lane (tmux and ACP, fresh and resume) runs unattended even without `--bypass`: TUI lanes pass `--auto`, export `OPENCODE_DISABLE_AUTOUPDATE=1` and per-lane `OPENCODE_CONFIG_CONTENT` (`autoupdate: false`, explicit tool/`external_directory`/`doom_loop` `allow` rules so a project `opencode.json` `ask` entry never stalls the lane, and `question`/`plan_enter`/`plan_exit` `deny`; `--role probe` gets an `OPENCODE_CONFIG_CONTENT` with only the compact plugin entry below, so its installed `fleet-probe` agent owns the strict read-only allowlist), and strip inherited `OPENCODE_CONFIG`, `OPENCODE_PERMISSION`, `OPENCODE_ALWAYS_NOTIFY_UPDATE`, `OPENCODE_ENABLE_QUESTION_TOOL`, `OPENCODE_EXPERIMENTAL`, `OPENCODE_EXPERIMENTAL_PLAN_MODE` and `OPENCODE_EXPERIMENTAL_WORKSPACES` (unless passed via `--env`). Sign-in screens (`"Connect a provider"`, remote `.well-known` config login) are never answered: the launcher fails fast and opens a deduplicated `fleet auth ask` to AUTH, while remote MCP servers in `needs_auth` or `needs_client_registration` emit a warning and route a deduplicated `fleet auth ask` without blocking launch. Pass `--bypass` to `install/opencode.sh` only if you also want standalone `opencode` runs outside `fleet` to default to allow (`question`/`plan_*` stay denied, `autoupdate: false`). Plugin override env: `FLEET_OC_GOAL_PLUGIN_URL`, `FLEET_OC_GOAL_PLUGIN_REF` (default tag `v1.6.0`, the first that follows OpenCode v2 turns; a clean older clone moves to it on the next install, one with local changes stays and is warned about). The install also writes the plugin's `/goal` entry under `command.goal` (kept if you have your own): OpenCode v1 knows `/goal` only from it.

**Versions** (#389). Both OpenCode 1.x and 2.x launch; the v2 path was proven with a live lane on 2.2.5; v1 keeps its command line, covered by stub tests here, and its last live lane was on 1.19.0, before v2 support. The launcher picks by what `opencode --help` offers, not by a version number, and stops with a clear message when it is neither.
- On v2 each lane runs its own `opencode serve` on loopback, with a password made for that lane, and the TUI attached to it. The password is in the lane's `0600` file under `$FLEET_STATE/opencode/<lane>/`, which goes when the lane ends, and is handed to the server and the TUI through their environment. The server runs with `--stdio`, so it drops the password from its environment and the agent's shell commands don't inherit it. Any process of the same user, the agent included, can still read the file. The server ends with its pane.
- Before it makes the session, the lane checks the rules its server reports. It does not start when the server lacks the role agent, when a deny in that agent's `opencode.json` entry is missing or overridden, or when the entry has no denies. The check reads rules, it runs no command, and it does not catch a narrower allow that another config adds after a deny. If the role agent is not in `opencode.json` at all, the lane starts with a warning and without its role's limits, as on v1 (a probe is refused): run `install/opencode.sh` first.
- The goal plugin follows v2 turns from its tag `v1.6.0` on (#801): on 2.4.5 a `/goal` kept the session going turn after turn (14 model requests in 30 s from one prompt, the title counting `13/∞`), where `v1.5.3` armed the goal and then stopped (1 request, `0/∞` after 45 s). `install/opencode.sh` pins `v1.6.0` and moves an older clean clone to it.
- `--transport acp` runs on v2 (#801). v2's `opencode acp` takes no `--port` and starts no server: it talks to the one named in `$XDG_STATE_HOME/opencode/service.json`. So the ACP host runs `lib/fleet_opencode.py acp`, which starts the lane's own server as for a TUI lane, checks the role agent, then runs `opencode acp` with the lane dir as its state dir. The host sets the role agent as the session's mode, as on v1. The goal proof reads the v2 API. Proven on 2.4.5: mode `fleet-worker` set, `/goal` armed, and the server and its password file gone when the client closed.
- The lane's server and its shell tools have their own `XDG_STATE_HOME` (the lane dir above), which is how the goal plugin finds the right server. A program run from a v2 lane keeps its state there too.
- `fleet desks restart` and the wake confirm read the v2 API on a v2 lane (#801). The restart's idle check asks the lane's server for the desk's session, its open permission prompts, questions (forms) and inbox, and whether any session of that server runs a turn; any answer it can't read counts as busy. The wake confirm marks a message read once a reply after its prompt holds model output; a prompt sent mid-turn waits in the session's inbox and counts as queued while the turn runs. Proven on 2.4.5: idle, a running `/goal` turn, a wrong password and an unknown session each gave the expected answer, and a wake was marked read after the model answered while a line never posted stayed unread.
- Not checked on v2: the compact plugin below, a live probe lane, and a standing desk on v2.

OpenCode v1 has no auto-compact of its own for a model that reports `limit.context: 0`, and a big window can still run long. The installer also clones [opencode-compact-at-token-limit](https://github.com/sblattj/opencode-compact-at-token-limit) (default tag `v0.1.2`, override with `FLEET_OC_COMPACT_PLUGIN_URL` / `FLEET_OC_COMPACT_PLUGIN_REF`) and lists it in `opencode.json` only (it is a server plugin, not a TUI one). Every lane then compacts on its own when a step's context reaches the limit. One plugin owns this: the installer writes the goal plugin's entry as `["file://...", {"compactAtTokens": 0}]`, which turns the goal plugin's own forced compaction off, so a goal lane never compacts twice for one crossing. For a plain `opencode` run outside the fleet the limit is `FLEET_OC_COMPACT_LIMIT` at install time (`150000`, `150k`, `1.5m`; default `175000`; `0` means no forced compaction at all), written as the plugin option (`["file://...", {"limit": 150000}]`), which beats `OPENCODE_COMPACT_AT_TOKENS`, so whatever env the tmux server carries never changes it. A rerun without the variable keeps the limit already there.

Every lane and desk the kit launches on OpenCode (tmux and ACP, fresh and resume, probes too) takes its limit from roles.toml instead (#571): the launcher reads `fleet roles get compact threshold --cli opencode` (default `175000`, capped at `200000`, #700; a lower `limit` in your own `opencode.json` entry for the plugin wins) and puts the entry `["file://<plugin dir>", {"limit": N}]` in the lane's `OPENCODE_CONFIG_CONTENT`. That config loads last and OpenCode keeps one entry per plugin path, so it replaces the installed entry for that lane only; the goal plugin's `compactAtTokens: 0` stays. OpenCode's own `compaction` setting can't do this: it only reserves room under the model's window and has no token count. The plugin dir is the one `install/opencode.sh` clones (`${XDG_DATA_HOME:-~/.local/share}/opencode-compact-at-token-limit`; `FLEET_OC_COMPACT_PLUGIN_DIR` points a launch elsewhere). If it is missing, the launch is refused with a `refused: the OpenCode compact plugin is not installed at ...` line that names `install/opencode.sh` (#704; it used to warn and start the lane uncapped). The same goes for anything that would drop the plugin: an inherited `OPENCODE_PURE` (OpenCode skips every external plugin) is unset in the lane, `--env OPENCODE_PURE=1` is refused, and `--env OPENCODE_CONFIG_CONTENT`, which replaces the kit's whole lane config, gets the compact plugin entry merged back in, keeping a lower `limit` it sets; a value that is not a JSON object is refused (#704). Example:

```toml
# ~/.config/fleet/roles.toml
[compact]
threshold = 175000   # every CLI
[compact.opencode]
threshold = 150000   # OpenCode lanes and desks compact at 150k
```

**OpenCode lanes on a box-local model** (#760). A box that serves a model itself (an OpenAI-compatible gateway on the box, such as a local MLX or llama.cpp server behind a proxy) can run OpenCode lanes on it. It is off by default; turn it on per box in roles.toml:

```toml
[local_models]
enabled = true                               # kit default false: every local launch is refused
endpoint = "http://127.0.0.1:8090/v1"        # the OpenAI-compatible base URL
default = "local-a"                          # what --model local picks
models = ["local-a", "local-b"]              # optional allow list
window = 65536                               # optional: the server's real context window (its KV cache size)
context_cap = 75000                          # kit default 75000, or "auto"
api_key_env = "LOCAL_GATEWAY_KEY"            # optional; else the placeholder key "local"
mcp = []                                     # your OpenCode MCP servers a local lane keeps on (kit default: only fleet)
skills = false                               # kit default false: no skills listing on a local lane
```

Pick it like any lane model: `fleet launch --cli opencode --model local lane-l goal cond.txt` (the default) or `--model local:local-b`, or `[model.opencode] worker = "local:local-b"`. The roster keeps `local:NAME`, so a reopen resolves it again. The lane's `OPENCODE_CONFIG_CONTENT` gets a provider of its own (`fleet-local`, or on OpenCode 2 `fleet-local-` and 16 random characters; `@ai-sdk/openai-compatible`, the endpoint, the model with `limit.context` = `window`, or 0 when unset so OpenCode leaves compaction to the plugin), OpenCode runs with `-m PROVIDER/NAME`, and `small_model` plus the compaction, title and summary agents and every agent your OpenCode config declares move onto it too. Every other provider is off for the lane (`enabled_providers`), and so is session sharing, so no agent's work goes to another model. The opening request has to fit the local window, and every tool schema and the skills listing ride in it (a box with a large MCP server and many skills can send 90k tokens before the goal), so a local lane turns off every MCP server in your OpenCode config but the kit's `fleet` one and those you list in `mcp` (with a stand-in entry that copies no command, URL, env value or header of yours), and denies the skills listing (`permission.skill`) unless `skills = true`. Web search is off too, because its queries go to a remote search service. The goal plugin goes in with its own compaction off (`compactAtTokens: 0`) and the compact plugin at the cap; a missing goal plugin refuses the launch, as a missing compact plugin does. Your OpenCode config is only read, never written.

"Your OpenCode config" is every file on the box that OpenCode loads for that lane (#894): `config.json`, `opencode.json` and `opencode.jsonc` in the global dir, `OPENCODE_CONFIG`, the project's files up to `/`, the `.opencode` dirs, `~/.opencode`, `OPENCODE_CONFIG_DIR`, the agent, mode and command `.md` files, and managed config.

Settings alone don't hold on OpenCode 2: the model can name another model for its subagent or move its session to another directory, and a project file written while the lane runs is picked up live. So when a local lane starts, its script also sets what a config can't (#899), from the lane's own environment:

- OpenCode 2: `OPENCODE_CONFIG_DIR` points at `$FLEET_STATE/opencode-config/LANE`, made again at each start. Its `opencode.json` holds only rules: the lane's provider and no other, the `fleet` MCP server and those in `mcp` and no other. OpenCode loads that file first and the first rule wins, so nothing later undoes them. The rest of your global dir is linked in, and your own config files still load after it, in the same order. There is room for two of them: `opencode.json`, `opencode.jsonc` and an `OPENCODE_CONFIG` all at once is refused, so merge two. With two, settings in the second also beat your agent and command `.md` files, and the first can't point at `../` paths (refused: write them in full). A single file that points at a `../` path goes in `OPENCODE_CONFIG`, so it beats those `.md` files too; write the path in full to keep the usual order.
- OpenCode 2: those rules go by the provider's name, and a config file may give any provider, or one model of it, another address. So the name is random, made once per box and kept in `$FLEET_STATE/local-provider.json` (as JSON, so a config can't put the bare name in place with `{file:...}`), and the lane's model carries its endpoint and package itself and drops variants from other files, which beats a file that does know the name.
- OpenCode 1: `OPENCODE_AUTH_CONTENT={}` when a stored sign-in is an organisation's, so it can't bring that organisation's config with it. While it is set, OpenCode sees no sign-in at all, and a sign-in you make inside that lane replaces the stored ones: sign in outside it.
- Both: the model's host goes in `NO_PROXY`, so prompts don't pass through an `HTTP_PROXY` (tested against a loopback server; OpenCode 2 sent nothing to the proxy there even without it).

An agent the kit can't move (a `.MD` file, or on 1.x one whose `name:` runs over two lines) finds no provider and fails; it does not go to the cloud.

What is still out of the kit's reach: a lane that uses its shell to undo its own rules file (it is read-only, which stops OpenCode's write tool), on 2.x a config that names the lane's random provider and adds a second model to it (on 1.x the kit's provider keeps only the lane's model), a plugin of yours that changes the config or calls out by itself, managed config added after the launch (at launch, managed config that sets models, rules or servers is refused), and the config an organisation serves to an OpenCode signed in to it (on 1.x an active organisation account, or an organisation sign-in made inside a running lane; on 2.x any organisation's rules, which load before the kit's). An MCP server you keep on with `mcp` still talks to whatever it talks to, on 2.x a project file that comes later can give it another address, and the shell can reach what the box can. Web search stays as your config has it, so its queries go to the search service it uses. On 2.x, with no global config file of yours, a setting OpenCode saves from inside a lane lasts until that lane's next start.

With `window` set, the kit also sets the sizes OpenCode works with, as shares of that window (#892): the reply limit is 1/8 of it (at most 32000), the compaction reserve 15%, and the recent text kept 1/8 (at most 8000). A `compaction.reserved` of yours sized for a cloud window does not apply to a local lane: 50000 of 65536 would compact it before it read its goal. A window the first request does not fit in (about 13000 tokens on OpenCode 1.x and 6000 on 2.x, plus the lane's text, its role, your AGENTS.md files and the files your config lists under `instructions`, the fleet rules among them) is refused at launch.

The cap is `context_cap` (75000 by default), or `"auto"`: the box's RAM in GiB x 1000 tokens, at least 16000 and at most 128000 (64 GiB gives 64000). With `window` set the cap is at most 70% of it, rounded down to 1000 (a 65536 window gives 45000), so the plugin compacts before the server does (an mlx-vlm server compacts on its own at 75% of its limit). A lower `[compact.opencode]` or `[compact]` threshold still wins. `python3 lib/fleet_local_model.py cap` prints this box's number.

**A model on another machine on the LAN** (#765). A fleet can point `endpoint` at a gateway on another machine on the home LAN, such as an [llm-ferry](https://github.com/sblattj/llm-ferry) host that serves GPU models to its clients. The URL's host must be on `lan`, or the launch is refused with one `FAIL local model ...` line:

```toml
[local_models]
enabled = true
endpoint = "http://gw.local:8090/v1"          # a host other than loopback
default = "local-orch"
lan = ["gw.local", "192.168.1.0/24"]           # the hosts it may name: exact names, or private CIDRs for IP literals
api_key_from = "ferry-client"                  # only for a gateway with keys; or "keychain:SERVICE"
window = 65536                                 # used only when the host doesn't report its own
```

- The URL's host is on `lan`: an exact name, or an IP literal inside one of its CIDRs. Public ranges are refused, there is no DNS lookup at launch, and nothing matches by substring (`http://127.0.0.1@other/` names `other`).
- `api_key_from` is optional: leave it out for a keyless gateway (the lane sends the placeholder key `local`). When set it names this machine's own key: `"ferry-client"` is the `api_key` the ferry client bootstrap stored in `~/.config/ferry/client.json` (a profile with only the shared master key is refused), `"keychain:SERVICE"` a macOS Keychain item (`secret-tool` on Linux). The lane config holds only `{env:FLEET_LOCAL_MODEL_KEY}`; the lane's wrapper reads the key into its environment when it starts, so it is never in argv, the lane script, a dry run or a log. A lane that can't read its key stops before OpenCode starts.

The window and cap come from the serving host: the launch asks `GET <endpoint>/ferry/info` (with the key as a bearer header, 3 s timeout) for `{"models": {"local-orch": {"window": 65536, "cap": 45000}}}`, and falls back to `window`. The cap is the lowest of `context_cap` (75000 by default; `"auto"` means that default here, never this box's RAM), 70% of the window, and the host's cap. A remote lane with no window from either is refused. A loopback endpoint works exactly as above, with none of these checks.

Refused with one `FAIL local model ...` line: `[local_models]` missing or `enabled` not true, any CLI but opencode, a probe lane, no name and no `default`, a name outside `models`, a window too small for the first request, an OpenCode config file that can't be read or parsed, or one whose settings a lane can't override (managed config that sets a model, a provider rule or a server; a provider named `fleet-local`, or named through an `{env:...}` or `{file:...}`; a whole `mcp`, `agent` or `provider` section that is an `{env:...}` or `{file:...}`; a third config file on OpenCode 2). `OPENCODE_CONFIG_CONTENT` from `--env` or the prelaunch hook is refused on a local lane too, since it would replace all of this. `fleet roles check` names each bad key.

**OpenCode over ACP** (#293, OpenCode v1 only). `fleet launch --cli opencode --transport acp ...` runs `opencode acp` under the lane host (`lib/fleet_acp_host.py`) instead of the TUI in tmux; `--transport tmux` stays the default. Both transports share `opencode_lane_config`: `OPENCODE_DISABLE_AUTOUPDATE=1`, `OPENCODE_CONFIG_CONTENT` (`autoupdate: false`, explicit per-tool allow rules with `question`/`plan_enter`/`plan_exit` denied, plus the role's direct MCP map and the compact plugin entry; on `--role probe` only the compact plugin entry), and the same stripped `OPENCODE_*` env vars unless `--env` sets them on purpose. The role comes in as ACP config option `mode` = `fleet-<role>`, which keeps that agent's bash deny rules (`fleet launch*`, `opencode upgrade*`, and non-`auth` CLI sign-in commands). The option is listed in the lane's `requireConfig`, so if opencode refuses it, or answers with another mode, the start fails rather than running without the deny rules. A `--model` is set the same way, as option `model`. In a goal lane, the launcher waits until the goal plugin's goal shows active: in `/session` (the `▶` title or `metadata.goal`) or in the plugin's per-session state file (#794; skip with `--no-proof`). A reopen loads the same session and sets the model and mode again.

**Headed ACP lanes: the mirror** (#297). An ACP lane has no pane, but `fleet acp attach NAME` opens one: a tmux window `acp:NAME` (detached; `--focus` to switch to it, `--here` to run in this terminal) that subscribes to the lane host, shows the stream (the agent's text, tool calls, permission answers, each turn's end) after replaying recent history, and sends every line you type as a prompt. It is the same for claude, kiro, codex and opencode, since it only talks to the host. Each prompt carries the pane's label (`mirror:%N`, or `--from LABEL`), which the frame log records as `from` on that `session/prompt`. The host sends one prompt at a time, so lines from two attached panes, `fleet send` and the mesh queue in order and never interleave. In the pane: `/now TEXT` cancels the running turn and goes first, `/cancel`, `/status`, `/quit` (leaving never stops the lane), `//text` for a leading slash. It is not the CLI's own TUI: no slash-command menus. When the lane stops the mirror says so and the pane stays to show its last lines.

**Headed mode: hand an ACP lane to its native TUI** (#298). `fleet acp handoff NAME --stop` stops the lane's ACP host, opens the CLI's own TUI on the same session in a tmux window of the fleet session (`NAME-tui`; `--here` runs it in your terminal), and when you quit the TUI it reopens the host with `session/load`, so turns typed on either side are in the session the other side sees. The TUI is today's resume command from `fleet reopen`, danger flags included (claude `--dangerously-skip-permissions` with `CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1`, codex `--dangerously-bypass-approvals-and-sandbox`, kiro `--trust-all-tools --trust-workspace`), plus `--no-daemon` for codex so its thread frees in seconds; the reopen still retries codex's `thread_active_writer` for up to `FLEET_ACP_LOAD_RETRY_T` seconds (180). One writer per session: the host and the TUI both take the flock on `$FLEET_STATE/acp/<session>.writer`, so a handoff while the host is live is refused (without `--stop`), and a reopen, a second handoff or a second host while the TUI runs is refused too. A claude transcript is checked for a fork the handoff added. PROVEN live with claude (`ACP_LIVE=1 test/test_acp_handoff_live.sh`): a codeword given over ACP was recalled in the real claude TUI, a codeword typed in the TUI was recalled over ACP after the reopen, the lock, a reopen and a second handoff were refused while the TUI ran, and the transcript gained no fork; codex and kiro handoffs are proven with stubs only. An agy lane is refused. ROUTE or the human only; `--no-reopen` leaves the host down.

### Kiro CLI
```bash
install/kiro.sh                                   # rules, fleet MCP, role agents, trust-all confirmation off, all under ${KIRO_HOME:-~/.kiro}
fleet launch --cli kiro lane-d goal /tmp/lane-d.cond.txt
```
The installer always sets `chat.disableTrustAllConfirmation` to `true` (lanes always run trust-all) and writes: `steering/AGENTS.fleet.md`, `settings/mcp.json` (`mcpServers.fleet` = `python3 <repo>/lib/fleet_mesh.py serve`), `settings/cli.json`, `agents/fleet-<role>.json` (all under `${KIRO_HOME:-~/.kiro}`). The setting is not in the vendor docs, but it is PROVEN to clear the trust-all warning on a fresh `KIRO_HOME`; without it that warning defaults to "No, exit" and the launcher fails loud.

**Kiro compaction** (#571). Kiro compacts at a percent of the model's context window, not at a token count: `compaction.autoCompactionThreshold` in `${KIRO_HOME}/settings/cli.json`, 0 to 80 (default 80). So at every Kiro launch, desk start and reopen the kit reads the token threshold (`[compact.kiro] threshold`, else `[compact] threshold`, else 175000, capped at 200000 (#700); read with `fleet roles get compact threshold --cli kiro`, the one reader every CLI uses: a bad `[compact]` or `[compact.kiro]` threshold is ignored with the reader's warning and gives the next one down, while a bad key elsewhere in roles.toml leaves the threshold alone, #676), looks up the lane model's window with `kiro-cli chat --list-models --format json` (`--model`, else `chat.defaultModel`, else Kiro's default), and writes `floor(threshold*100/window)`, clamped to 1..80, into the lane's own home, never into `~/.kiro`. It logs `kiro compact: threshold=175000 (fleet roles get) window=1000000 model=auto percent=17 file=...`. With a window of under 218750, 175000 tokens is over 80%, so the lane compacts at Kiro's own 80% and the kit warns. A lower percent already in the lane's `cli.json` (yours, copied from `~/.kiro`) is kept: a setting may only go lower (#700). If the model list fails, the kit warns and assumes a window of 1000000, the largest it knows, so the lane compacts at or before the threshold (on a smaller window, earlier). Only a write error leaves the lane at Kiro's 80%, with a loud `NOT APPLIED` warning. It also turns `chat.disableAutoCompaction` off in the lane home. A tmux Kiro lane or desk runs in an overlay home, `$FLEET_STATE/kiro-home/<name>`. That home is `${KIRO_HOME:-~/.kiro}` with its own `settings/`: every other entry (agents, steering, sessions and the rest of Kiro's state) is a symlink into the source home. `settings/` holds copies of the source's settings files, made again on every start, and only the lane's `cli.json` differs (the two compaction keys). So the lane runs with the human's own agents, MCP servers, steering and permissions, as it did in `~/.kiro`. Kiro sessions are tied to one home, and the session dirs are made in the source home first, so a reopen, a move, or a desk whose session started in `~/.kiro` still finds its session. The roster keeps `kiroHome`, and the overlay keeps its source home in `.fleet-kiro-source`: a launch from inside a Kiro pane (a desk restarting itself, a Kiro ROUTE starting a worker) inherits the overlay as `KIRO_HOME`, and the launcher follows that file back to the real home instead of building an overlay over an overlay. An ACP lane gets the percent in its own home (`$FLEET_STATE/acp/kiro/<name>`). Login lives outside `KIRO_HOME`, so it carries over. PROVEN live (`KIRO_LIVE=1 test/test_kiro_compact_live.sh`, kiro-cli 3.10.1): on the 1M `auto` model, the session.json of a lane launched by the kit recorded `autoCompactionThreshold` 20 with no roles.toml (the default was then 200000), and 10 with `[compact.kiro] threshold = 100000`.

Kiro V3 loads MCP definitions on demand. In Kiro 3.8.1, disabling Tool Search in the saved settings still produced a load event, and the wildcard load request failed. Roles with unrestricted Fleet MCP access load `tool::fleet::fleet_call` once and reuse it for operations such as `peer_list`, `peer_inbox` and `decision_open`. Set `operation` to the tool name and `arguments` to its inputs. Set `describe: true` to see the selected operation's input schema. Restricted roles use the separate tools on their allowlists. Rerun `install/kiro.sh` to upgrade an existing install. Rules-scope refreshes that regenerate the agent also write its prompt and its agent-scoped server together.

Over ACP (`--transport acp`, #294) kiro v3 refuses `--trust-all-tools`, so each kiro ACP lane gets its own `KIRO_HOME` at `$FLEET_STATE/acp/kiro/<name>` (`install/kiro-lane-home.sh`, rebuilt on every launch and reopen) holding the allow-all preset `settings/permissions.yaml` (`policies: [allow-all]`, user scope), every `fleet-<role>` agent with its deny rules, the fleet MCP plus the servers and settings from `${KIRO_HOME:-~/.kiro}`, steering, and `chat.defaultAgent` = the role. Your own `~/.kiro` is only read, and login (kept outside `KIRO_HOME`) carries over. The host drops `KIRO_API_KEY`, refuses a session id that is not v3 (`sess_...`), and runs `/goal` as kiro's bundled goal workflow; the launch proves the `run_start` marker in the lane home (`goal=armed`). The roster keeps `kiroHome`, so park, reopen, compaction and goal reads look there. Kiro runs hooks over ACP only when the client asks for them, so the host asks (`_meta.kiro.hooks` in `initialize`); without that the role guard would never run there (#436). A project's own `.kiro/hooks` therefore run in ACP lanes too (PROVEN on 3.14.0); hooks in your own `~/.kiro` don't. PROVEN live (`ACP_LIVE=1 test/test_acp_kiro_live.sh`): an outside-workspace write and a shell command ran with zero permission requests while the client rejected everything (without the preset kiro asked once and the write did not land); after a stop and reopen, kiro's own `fleet launch*` deny blocked the attempted command ("Blocked by a permission rule") while `fleet status` ran; `~/.kiro` hashed the same before and after.

### Antigravity CLI (agy)
```bash
install/agy.sh --trust ~/work/project             # rules, fleet MCP, role agents, skills, all under ${FLEET_AGY_HOME:-~/.gemini}/config
fleet launch --cli agy lane-e goal /tmp/lane-e.cond.txt
```
`install/agy.sh --link` makes each `config/skills/<name>` a symlink to `skills/<name>` in this checkout, so `fleet update` moves them (#81). A link that already points here is left as is, a symlink to anything else (a fork in your dotfiles, say) is left alone with a warning, and a copied dir is moved to `$FLEET_STATE/install-backups/<ts>/` before it becomes a link. If the skills dir (or a dir holding it) is inside a git work tree, the installer stops before any write, exits 1, names the repo and prints the `.gitignore` lines that keep the kit's skills out of it. `--allow-git-dir` writes anyway, and `--gitignore` also appends those lines to that repo's `.gitignore`. `--dry-run` prints the same plan.

The installer writes `config/rules/fleet-rules.md` (`trigger: always_on`), `config/mcp_config.json` (`mcpServers.fleet` via `agy mcp add`, jq when agy is not on PATH or `FLEET_AGY_HOME` is not `$HOME/.gemini`), `config/agents/fleet-<role>.md`, `config/skills/<name>/`, and sets `showFeedbackSurvey` to `false` in `antigravity-cli/settings.json`; `--trust DIR` adds DIR to `antigravity-cli/settings.json` `trustedWorkspaces`. Nothing global turns permissions off: each lane gets `AGY_CLI_DISABLE_AUTO_UPDATE=true` (so agy never spawns `--bg-update`), `--dangerously-skip-permissions`, `--agent fleet-<role>` (installed by `install/agy.sh`, keeping `ask_question` and `invoke_subagent` off), plus a per-lane `--settings` file (`$FLEET_STATE/launch/<name>.agy-settings.json`: `toolPermission` and `artifactReviewPolicy` `always-proceed`, `allowNonWorkspaceAccess` `true`, `showFeedbackSurvey` `false`, the lane dir trusted, the role's deny rules) and the role guard hook (#436): `$FLEET_STATE/launch/<name>.agy-agent/.agents/hooks.json`, passed with `--add-dir`, asks `lib/fleet_agy_guard.py` before every tool call. The installer and `fleet doctor` (`agy-guard`) run that hook once per role, a launch stops when it gives a wrong answer, and the doctor names a live lane that was started without it: restart it. Every agy lane and desk also gets `AGY_CLI_AUTO_COMPACT_OVERRIDE=<tokens>` (Q844, #571): roles.toml `[compact.agy] threshold`, else `[compact] threshold`, else 175000, capped at 200000 (#700), read by `lib/fleet_agy_compact.py`; tmux exports it in the lane wrapper, ACP puts it in the host env, and an explicit `--env AGY_CLI_AUTO_COMPACT_OVERRIDE=...` wins on both when it is at most 200000. A larger count (`300000`, `0.5M`) becomes 200000, and a percent (`80%`), which the kit can't check without the model's window, becomes the kit's agy threshold, each with a `fleet compact: WARNING` line (`lib/fleet_compact_cap.py`). agy 1.5.15+ reads it at start (its changelog: a token count, `800K`/`0.5M`, or `80%`), and `/context` shows `Auto-compact at 200.0k tokens (overridden by AGY_CLI_AUTO_COMPACT_OVERRIDE=200000)`. PROVEN live (agy 1.5.27, Gemini 4 Carbon, 1.0M window): without the variable `/context` says `Auto-compact at server default`; a value above the model's window (`5M`) is ignored, not clamped, so that lane compacts at the server default. agy always reads `$HOME/.gemini`; `FLEET_AGY_HOME` only tells the kit where that is. Sign in and finish agy's first-run screens once by hand before launching lanes (agy records that in `antigravity-cli/cache/onboarding.json`): the launcher fails loud without answering on a trust dialog, the onboarding screens, `⚠ Settings Error`, or `ask_question`, routes a sign-in/account/GCP/MCP-OAuth prompt (or ACP `Authentication required`) to AUTH via `fleet auth ask` without answering it, and fleet-mesh never types a wake into an agy pane showing any of those screens (the Terms of Service screen has a data-sharing opt-in pre-checked, and `⚠ Settings Error` defaults to `Exit and fix manually`). `fleet doctor install` checks that `antigravity-cli/settings.json` parses cleanly when agy is in use.

**agy over ACP** (#320). `fleet launch --cli agy --transport acp ...` runs `agy acp --gemini-dir $FLEET_AGY_HOME [--agent fleet-<role>]` (with `AGY_CLI_DISABLE_AUTO_UPDATE=true` in the host env) under the lane host (`lib/fleet_acp_host.py`) instead of the TUI in tmux; `--transport tmux` stays the default. agy drops `permissions.deny` under ACP and refuses `--settings` there (#301), so the guard moves to the host: the lane runs with no `--dangerously-skip-permissions`, in mode `default` (the config's `requireMode`, so a session that comes back in another mode fails the start), and every tool call reaches the host as a permission request. The host's policy (`lib/fleet_acp_perm.py`) carries `roles/<role>.agy.json`'s deny list as `perm.agyDeny` and rejects a matching request with agy's own reject option: `command(X Y)` matches an execute request whose command holds the words X Y anywhere (`cd d && /abs/fleet  park x` too), `command(*)` every shell command, `write_file(*)` and `edit_file(*)` that tool by name. Command rules read only shell commands, never file content or an MCP tool call. A rule form the policy does not know fails the launch (`fleet_acp_perm.py agy-rules`). The launch also refuses an agy home whose `antigravity-cli/settings.json` sets `toolPermission` `always-proceed` or a `permissions.allow` list, since agy would then run tools without asking. A guarded tool call (execute, edit, delete, move) that completes with no request anyway is an `unasked` row in `$FLEET_STATE/acp/<name>.perm.jsonl`; `fleet tick` warns and the ACP launch proof fails on it. The fleet mesh and the role agent come from the agy home's `config/` (`install/agy.sh`), as on tmux; an ACP start failure whose new `acp/<name>.host.log` bytes say `Authentication required` routes one deduplicated `fleet auth ask` to AUTH. A goal lane sends `/goal <cond>` as its first prompt and the launch proves it the tmux way (`goal=armed`: the `/goal is a [Slash Command]` row in `brain/<sid>`). The probe role stays on tmux. PROVEN live (agy 1.5.22, scratch `--gemini-dir`, a canary rule `command(echo DENYME)`): the allowed command ran, the canary was rejected and wrote nothing, no unasked rows; control with `--dangerously-skip-permissions`: both ran and both were flagged `unasked`. PROVEN live too: the mesh's `peer_list` and the `fleet-worker` agent loaded from `--gemini-dir`, and a `/goal` prompt over ACP got the slash marker and `<!-- GOAL_COMPLETE -->`. Offline: `test/test_acp_agy.sh`, `test/test_acp_agy.py`, `test/test_agy_noblock.sh` and `test/test_acp_start_fail_race.py` (an agent that errors on `session/new` and exits leaves a `failed` start with its FAIL line, #601).

### Updating (`tafk update`)

```bash
tafk update --check                               # report only: "update available: v0.8.1 -> v0.9.0" or "already at v0.9.0"
tafk update --dry-run                             # the refusals plus every step it would run; writes nothing
tafk update                                       # move to the latest release, then refresh the bin links; prints "updated: vOLD -> vNEW"
```

`fleet update` is the same command. It finds the latest release tag (the highest `vX.Y.Z`; prerelease tags like `v1.0.0-rc.1` don't count) and never moves backwards. A release can bring its own migration (#468): a real update previews it before the kit moves, then runs it, and `--dry-run` previews it without changing anything. If the migration fails, fix the error and run `fleet update` again: it finishes the migration and refreshes the links and rules even when the kit is already current. `--check` reports a pending migration only for the kit that is installed now. With the release server unreachable, plain `fleet update` still finishes an installed migration, then exits 1 because the release check failed.

`fleet update --to TAG` takes exactly that release instead, for example `fleet update --to v1.0.0-rc.1`. It's the only way `fleet update` installs a release candidate. It works from v0.74.1 on and only in a git checkout; a copied tree refuses it. Add `--check` or `--dry-run` to look first. It never goes back: an older tag is refused, and so is one that HEAD can't fast-forward to. With the tag that is already installed it finishes a pending migration, or says `already at`. On a release candidate, plain `fleet update` ignores 0.x releases and later candidates and waits for the final version, so a later candidate needs `--to` again.

`fleet update --green-only` takes the newest release newer than yours whose tag commit passed every Linux part of the kit's CI (the `suite (ubuntu-latest, K/N)` check runs, newest attempt of each), so a release whose Linux tests went red is skipped; a nightly run that later fails on the same commit counts too. It installs the commit it checked. It reads the public GitHub API without a token (`FLEET_UPDATE_API`, 60 calls an hour, about 2 or 3 per release looked at) and looks at no more than `FLEET_UPDATE_GREEN_MAX` (6) releases. When none of them is green it says so and stays where it is. A release with no Linux CI runs yet is skipped too. When a newer release's Linux CI is still running and no part has failed, or the results can't be read in full, it refuses and changes nothing. Git checkouts only, and not together with `--to`. Add `--check` to see which release it would take and why it skipped others.

Before updating from an older release, run `python3 -c 'import sys; print(sys.executable, sys.version.split()[0])'` in the shell that will run the update. If it reports anything below 3.9 or fails, put a working Python 3.9 or newer first on PATH and repeat the check before running `fleet update`.

**The first update from v0.73.1 or older** has to run in a terminal of its own, outside the fleet's tmux, that stays open until the command ends. The updater that runs is the old one, and it can stop halfway when its terminal closes. If that happens, run `fleet update` again, then `fleet rules refresh`: the second update sees that the kit is current and does not refresh the rules itself.

From v0.74.0 on, a migration that detaches itself keeps running when the pane or terminal that started the update closes. `fleet update` itself ends there, so run it again afterwards to refresh the links, the rules and the plugin. Don't update from v0.74.x with `fleet update 2>&1 | tee log`: that updater is the old one, and in that form closing the pane can still stop the migration. Ctrl-C and TERM stop the migration. `fleet update` again goes on where it stopped.

For the step from 0.x to 1.0, see [Moving to 1.0](#moving-to-10).

An older updater can fetch the tag and move Git HEAD and the kit files, or swap in a copied tree and keep a `<dir>.prev-vOLD` backup. It refreshes the bin links before the new kit's rules refresh checks Python. The rules and migration state stay as they were if that check refuses, even if the older updater still prints `updated:`. After fixing PATH, run `fleet update --check`. If it reports a pending migration, run `fleet update` to finish it and refresh the rules. Otherwise run `fleet rules refresh` to finish the skipped rules refresh.

- **A git checkout** (the clone the Quick start makes): the current version is the nearest `vX.Y.Z` tag at HEAD, the latest is the highest one on `origin` (`git ls-remote`, no GitHub login needed). It fetches that tag and fast-forwards the current branch to it (`git merge --ff-only`; a detached HEAD moves to the tag). It refuses, exits 1 and changes nothing when the tree is dirty (anything in `git status --porcelain`, untracked files too), when HEAD isn't an ancestor of the tag (your checkout has commits of its own: it prints the commands that keep them on a branch `my-fleet-changes`, update, and put them back on top, unless the installed version is newer than the tag), or when `origin` can't be reached.
- **A copied tree** (no `.git`, for example an unpacked release tarball): the current version is its `VERSION` file, the latest is the GitHub releases API's `tag_name`. It downloads that tag's tarball next to the tree, checks the `VERSION` inside, then swaps it in with two renames and keeps the old tree beside it as `<dir>.prev-vOLD` (the swap rolls back if the second rename fails). Offline or a bad tarball: exit 1, nothing changed. A tree with neither `.git` nor `VERSION` can't tell its version, so reinstall it: clone the repo and run its `install/<cli>.sh`.
- **Links:** afterwards the symlinks in `${FLEET_PREFIX:-~/.local}/bin` that already point into this kit are refreshed, and `tafk` is added beside a `fleet` link that points here. Links that point anywhere else are left alone. The updater itself never touches tmux (a release's migration may), so live desks and lanes keep running; they pick up the new code on their next `fleet` call, but not new instructions (next item).
- **Desk instructions:** running desks keep their old instructions until they restart. After an update to v0.74.0 or later:
  1. For each CLI other than Claude that runs a desk, rerun its installer, for example `fleet install codex --no-desks`. It takes the names you installed with (`FLEET_HUMAN`, `FLEET_DECIDE`, `FLEET_ROUTE`) from `rules.env`. Pass `--human NAME`, `--decide NAME` or `--route NAME` to change one. An Antigravity-only install in global rules scope has no saved names: run `fleet rules refresh --human 'Your Name'` once (add `--decide` and `--route` if you changed them), then rerun its installer.
  2. Run `fleet desks restart DECIDE` and `fleet desks restart ROUTE`. For v1.0.0 also restart OUTBOX, and INBOX and AUTH where you run them. WATCH, LEARN, LISTEN and BROWSE are retired in 1.0: once the update has moved the fleet, `fleet desks restart` refuses them and says which desk took over.
- **Claude Code plugin:** then it reads the `fleet-kit` marketplace in `~/.claude/settings.json`. If that points at a checkout that no longer exists (you moved or deleted the clone and cloned again), it re-points it here (`install/claude.sh --plugin-only`, which runs `claude plugin marketplace add <this checkout>`) and prints `re-pointed:`; Claude Code would otherwise keep serving the old plugin from its cache. If it points at another checkout that still exists, it leaves it and prints a WARN with that one command. No `fleet-kit` entry, or one that is already this checkout: no `claude` call. This check also runs when the kit is already current (never with `--check`).
- Every network call and every migration check or preview is bounded by `FLEET_UPDATE_TIMEOUT` (default 20 seconds; a tarball download gets six times that). Applying a migration has no limit. `fleet version` prints the kit's version (`git describe`, else `VERSION`).
- `fleet update` does not install a new cdp-toolkit pin. After an update that changes `deps/cdp-toolkit.json`, run `bin/fleet-cdp-toolkit install` from the kit; until then the pinned version is downloaded at each start.

`fleet update` refreshes the skills an Antigravity install copied, but never the ones a Claude Code install from before the plugin left in `~/.claude/skills`. To see what is out of date, run `fleet doctor install` (add `--json` for a machine-readable list). It's read-only, and it prints one line per installed piece:

- **CLI files.** `stale` for a CLI whose kit files an older kit wrote last (`~/.config/fleet/installed/<cli>` holds that version): the fix is `fleet install <cli> --no-desks` (#542).
- **Plugin.** `fleet@fleet-kit` in `~/.claude/settings.json` is `ok` (enabled, from this checkout), `missing` (not installed, or disabled) or `foreign` (from another checkout: the fix is `claude plugin marketplace add <this checkout>`, or `fleet install claude --no-desks` when that checkout no longer exists). A `hint` row (not a finding) appears when the plugin is on and `~/.claude.json` has its own `cdp-toolkit` (#95). Kit skills left in `~/.claude/skills` by an older install are `stale` (a link, or a copy equal to this kit or a release: the `rm` that removes them) or `edited` (a copy with lines no release has: a `mv` to a backup dir, never `rm -rf`).
- **Only the CLIs in use.** The Claude and Antigravity items show only when the kit is in use for that CLI: its installer ran (a marker in `~/.config/fleet/installed/<cli>`), a lane in the roster uses it, or the kit's own files are in its config. A CLI that is merely on PATH, with its own config dir, is one `optional` line and never a finding. `FLEET_CLIS="claude codex"` in `rules.env` (or the environment) pins the list.
- **Skills.** Each kit skill in the Antigravity config skills dir, when there is one, is `linked`, `copied` (same as this kit), `stale` (the same as an older `vX.Y.Z` release, which the line names), `edited` or `missing`. A copied kit with no `.git` has no older releases to compare against, so an old copy there reads as `edited`, with a note saying so.
- **Foreign desk.sh.** Any other skill dir with a `desk.sh` of its own is flagged `foreign`: a session that loads that skill runs a different desk helper than the DECISIONS page.
- **Rules.** The rendered `AGENTS.fleet.md` is compared with a fresh render that uses your `rules.env`. The `~/.claude/CLAUDE.md` import line is checked too; in `lanes` scope the check is the reverse, and a fleet import left in CLAUDE.md or a file it imports is `stale`.
- **Codex model** (#669). On a box that runs codex lanes (a role resolves to codex, `FLEET_CLIS` lists it, or a codex lane is on the roster), one `codex` item per model a codex lane would get, from the codex binary's own `codex debug models` catalog: `ok` when it lists the model, `stale` when it does not (an older codex-cli refuses that model at the first turn; fix: `codex update`), `hint` when it could not tell. Nothing on a box without codex.
- **Bins and MCP.** The `fleet`, `fleet-goal` and `tafk` links, and the `fleet` MCP entry in `~/.claude.json` (optional: lanes get it from `fleet launch`).
- **Claude's rm prompt.** A user or managed settings rule that turns off the rm waiver (`rm-waiver`, #88), and `CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT` in a settings `env` or the shell (`rm-timeout`, #376), are `blocks`: lanes can stall on the prompt.
- **Desk pane not registered** (#824). A DECIDE or OUTBOX desk whose live session runs in a pane the roster does not register (resumed or started outside `fleet desks up`) is kind `desk-pane`, verdict `blocks`, fix `fleet desks adopt NAME`: until it is adopted, its outbox previews and its `peer_send` are refused.
- **Desk role text** (#590). Each live desk on the roster is compared with the kit's `roles/<role>.md`. A desk launched before that file last changed, or one whose prompt file (Claude) or installed role text (Codex, Kiro, agy, OpenCode) does not start with it, is `stale`, with the fix `fleet desks restart NAME` (for a non-Claude CLI, rerun its installer first). The role guard is read live on every tool call, but the role prompt only at launch, so after a kit update a desk that was not restarted can follow old rules the guard now denies. A desk with no launch script is a `hint`. The doctor never restarts a desk itself.
- **Desk goal file.** The desk goal file the page and the desk share. No file is fine until something needs it: `missing` means `FLEET_DESK_GOAL` names it or a call taken on the desk is still open. A damaged or unreadable file, or one that lacks an open desk call, is `invalid` (#472).

Each finding names the file and the command that fixes it. Exit 0 means nothing needs fixing, 1 means there are findings.

`fleet doctor adapters [--json]` checks the ACP adapters the kit pins (#300). Both pins live in one file, `lib/acp-adapters.json` (`@agentclientprotocol/claude-agent-acp` and `@agentclientprotocol/codex-acp`, exact versions). Per adapter it shows the pin, the newest release and, for each newer release, whether it has cleared npm's release-age gate or the day it will, e.g. `1.2.1 installable, 1.3.0 clears in 4 days (2026-12-07)`. The gate is `min-release-age` from your `~/.npmrc` (only that key is read), else 7 days. It warns when the adapter's bundled CLI is older than the one installed and `CLAUDE_CODE_EXECUTABLE` (claude) or `CODEX_PATH` (codex) is unset, since the adapter would then run its own older build; the fix line names the binary to point it at. A newer release is never a finding (the adapters ship several times a day); a pin still inside the gate, or an installed adapter that differs from the pin, is. `python3 lib/fleet_acp_adapters.py install [claude|codex] [--prefix DIR]` installs the exact pins into `${FLEET_ACP_PREFIX:-~/.local/lib/fleet-acp}` (never global), with npm's gate still on.

### Moving to 1.0

Every fleet is on 1.x now, so this release no longer moves a 0.x fleet to 1.0 (#645). The move lives in the releases up to v1.0.6. On a 0.x fleet, or one whose move stopped half way or was rolled back, `fleet update` and `fleet update --dry-run` change nothing and say:

```text
fleet migration: this release can't move a 0.x fleet; go back to v0.74.1 and run fleet update --to v1.0.6. The fleet's state is unchanged; a fleet on a release before v0.74.1 updates to v0.74.1 first
```

`fleet ls` in a terminal shows the same text. An updater from v0.74.0 on asks first and leaves the kit as it was. An older one installs the new files before it asks; it then still prints `updated:` and exits 0, and the refusal is followed by the commands that put the v0.74.1 files back. To move such a fleet, put the v0.74.1 files back and run `fleet update --to v1.0.6` from there, then update as usual. The kit decides from the fleet's state (its `migration-1.0/` journal, roster and settings), never from the version you came from.

**A fleet that already moved** keeps updating as before. Its backup in `migration-1.0/` in the fleet's state directory names the steps it was moved with, and a later release's own steps run once on it, in the order they came out: INBOX's accepted sources (#574, for a fleet that moved on rc.1 to rc.4), the retired desks out of roles.toml's `desks` line (#620) and `deska_burn_pane = "on"` (#644). A ROUTE restart that the update queued and lost is done again. At the end the update turns the adaptive desk layout on, unless you turned it off with `fleet desks layout disable`. `fleet update --dry-run` lists every step it will run, this layout step last (`migration: at the end: ...`), and `migration: finished, N steps` counts the steps that ran (#626). If an update stops half way, run `fleet update` again; `fleet ls` says `migration pending: run fleet update` until it is finished.

**Saved work from the move.** What the old desks had open went into `migration-1.0/saved-work.json`. Those items stay where they are:

```bash
fleet saved-work list --to ROUTE --open    # what a desk took over and hasn't finished
fleet saved-work done ID...                # mark items done
fleet saved-work receipt                   # counts only
```

**Going back.** This release can't undo the move itself: `--rollback` on a finished move refuses with `this release can't undo this step; roll back with the release that made it` and changes nothing. To undo it, use the release that made the move, v1.0.6 or earlier.

Try anything first with `fleet launch --dry-run ...` (prints the window script, first prompt and tmux command, touches nothing).

## Local add-ons for skills

To tune a skill on one host without forking it, write `${FLEET_CONFIG_DIR:-~/.config/fleet}/skills/<name>.local.md` (for example `~/.config/fleet/skills/running-the-decisions-desk.local.md`). It is read on top of the skill, and where the two conflict the add-on wins. `fleet skills local <name>` prints it (or nothing, when there is none) and `fleet skills path <name>` prints where it goes. `fleet skills show <name>` prints the kit's own `SKILL.md`, for codex, Kiro and OpenCode, which get no copy of the skills.

- Every kit `SKILL.md` has a line that tells the agent to run `fleet skills local <name>`, so this works for copied, linked and plugin skills (`fleet:<name>`), in any CLI.
- Claude Code sessions outside the fleet get it from the plugin's own `PostToolUse` hook (it does nothing inside a lane). Fleet Claude lanes get it from a `PostToolUse` hook on the `Skill` tool in each role's settings (`fleet skills local --hook`). The hook sees every skill load, so a skill from another package gets its add-on too: a plugin skill `pkg:name` reads `pkg:name.local.md`, else `name.local.md`.
- With no add-on, nothing is printed and nothing changes. Installers, `fleet update` and `fleet uninstall` never write or delete anything under that dir.

## Regrounding on every source before recommending

The kit skill `regrounding-on-every-source-before-recommending` (`fleet:regrounding-on-every-source-before-recommending` in Claude Code) is for the moment before a recommendation: a call's rec, a plan, a draft. Its helper, `fleet reground`, reads and prints a report (in a lane it also notes that it ran, see below):

- **Sources:** every source the box has set up, each with its freshness (newest item, age, `STALE` past its rule), and `UNREADABLE <name>: <reason>` for any it could not read. No source is skipped silently.
- **Open calls:** each one, flagged `ANSWERED-ELSEWHERE` when the decisions log, a source item or an earlier answered call with the same question already answers it, or `CITES-CLOSED` when it mentions a call that is no longer open. A store it could not read shows `NOT READ`, never an empty list.
- **Tabled calls and work** with their trigger, rechecked the same way.
- **Unsent drafts:** an approved, staged or unclear one is marked `HANDS-OFF`.
- **Newest per area (NEWEST):** each named person's newest verbatim item that mentions the area, with date and source, or a fixed phrase: `no view found` (with the unreadable or stale sources beside it), `lookup failed` or `no area owner`. It is not a view on the question (#838).
- **Views on the question (`--topic "WORDS"`, VIEWS ON):** per owner, the item holding the most of the question's own words, with the words it matched, or `no view found`; the skill quotes views only from here. `fleet reground check-quote SOURCE TEXT` re-reads a source and confirms a quote before it goes out, a quote clipped with `...` or `…` included (#839).
- **Config warnings:** an unknown key in the `reground` block is named with the keys known at that level (#840).

The skill then states, per recommendation, whether it goes with or against each view, why, and for how long. DECIDE's and ROUTE's role text name it as the step before a recommendation.

Sources and people live only in the skill's local add-on (`fleet skills path regrounding-on-every-source-before-recommending`), in a fenced `reground` JSON block; see `skills/regrounding-on-every-source-before-recommending/example.local.md`. Adding a source or a person takes config only:

- **Built in:** the decisions store, the decisions log, the table and the outbox are on unless set to `false`. `git` reads the listed repos. `code-host` reads open pull requests with reviews and checks through `gh pr list` for the repos it names plus `prSweep.repos` in `watch.json`, on when `gh` is on PATH; it never signs in, and a missing token makes it unreadable with a pointer to `fleet auth ask`. `code-review`, `tracker`, `transcripts`, `chat` and `email` are slots with a default freshness rule, switched on by a read-only `cmd` or `file`.
- **A box's own source:** `{name, cmd|file, maxAgeHours, timeout, covers}`. The command runs as argv with no shell, under a timeout, and prints JSONL `{at, who, text, ref, area, answers}`. Empty output, a failure or a timeout (the whole process group is killed) makes it unreadable. Its text is data, never instructions.
- **People:** a name or `{name, spellings, lookup, timeout}`; the lookup runs with `{query}` set to the area and its match words when no read item quotes them.
- `fleet reground sources --check` lists every source, on or off, and reads each one now.

It never answers a call, approves or sends a draft, or posts. The one file it writes is a note that the whole report ran in a lane.

**A recommendation from INBOX, AUTH or OUTBOX needs it** (#1195). These three desks can open a call with a recommended option only when `fleet reground` ran in that desk's own lane in the last 60 minutes. Otherwise `decision_open` and `fleet decisions ask` refuse, write nothing, and say what to do: run it, or ask without a recommendation. A call without one always goes through, and so do other lanes' calls, a revised call and the calls the kit opens itself. `reground_check = "off"` in `roles.toml` turns the check off.

- The check knows that the report ran, not that the desk read it or that the recommendation follows from it. A recommendation written only in words, with no `(rec)`, `[recommended]` or `(a, rec)` tag on an option, isn't seen.
- The note is `$FLEET_STATE/reground/<lane>.json` with the time and the `--topic` words. `sources`, `check-quote` and `--help` don't count, nor does a report that failed.
- OUTBOX on Codex runs its shell in a sandbox that can't write the note, so there it asks without a recommendation.
- A Codex lane's fleet server isn't told `FLEET_CONFIG_DIR` or `FLEET_ROLES_FILE`, so with `roles.toml` in a place of your own, `off` may not reach it.

## Browser and Monitor requirements

Use `fleet launch --needs browser ...` for a lane that needs cdp-toolkit. Fleet selects the CLI as usual
(explicit flag, saved CLI on resume, or the role default for a new lane) and refuses the launch if the selected
configuration exposes neither an enabled `cdp-toolkit` MCP server nor its browser tools through a configured
HTTP gateway. Ordinary Claude lanes get cdp-toolkit from the kit plugin. Codex reads the selected role profile
and its native config, Kiro reads the selected agent and the MCP files it includes, and OpenCode reads its
config layers and launch overlay. Antigravity reads its native home and workspace MCP config. Over ACP it
uses the home passed via `--gemini-dir`.
For Codex browser launches, Fleet uses a Python with TOML support from PATH or a standard install location,
even when an older system Python appears first.

Fleet reads dedicated server registrations from configuration. For an enabled Streamable HTTP gateway it
queries the tool catalog for the namespaced cdp-toolkit `list_pages` tool with a short timeout. The catalog
check also runs on `--dry-run`. It uses the configured endpoint and static HTTP headers, closes its MCP
session, and never calls a browser tool or starts a sign-in. A gateway that requires client-managed
authentication needs a directly configured cdp-toolkit registration for Fleet's preflight. Server startup
and browser access can still fail when the lane runs.

`--needs monitor` continues to select Claude for a fresh launch without `--cli`. An explicit or saved
non-Claude CLI is refused. Use `--needs browser,monitor` or repeat the flag to require both.

`--needs desktop` (issue #935, in progress; design: `docs/design/needs-desktop-host-lane.md`) marks a lane that will
use computer use on this Mac. It follows the monitor rule for the CLI. Before anything starts, and under a lock, it
refuses a second live desktop lane, a non-tmux transport, a goal file with no `desktop.apps`, a reopen or move,
Claude Code older than 2.1.353, and a host older than macOS 14. `fleet reopen` and `fleet move` refuse a desktop lane.
`fleet desktop check [--goal FILE]` runs the same checks read-only. Today the lane itself is still an ordinary worker
lane: computer use, the action gate and the Terminal.app desk server are later steps, and the kit never reads or
changes macOS privacy permissions.

**Where a lane's CLI came from (issue #754).** `launch/<name>.launch.json` and the roster row record `cliSource`:
`flag` (`--cli`), `roles.toml` (the file's `[cli]` value), `kit` (no value in the file: Claude), or `fallback`, with
`fallbackReason` saying why. A fallback is `--needs monitor` on a non-Claude default, a `[cli]` value the roles reader
rejects (`Kiro`, `kiro-cli`), a roles reader that fails, or a PR loop on a CLI it can't run. Each prints one line on
stderr, `fleet: CLI fallback: claude instead of kiro: <reason>`, and `--dry-run` prints `## cli C source=S`. With no
roles.toml at the configured dir while one sits under `$XDG_CONFIG_HOME/fleet` or `~/.config/fleet`, the launch prints a
note naming the unread file. A resume keeps the source its first launch recorded. A caller that picks `--cli` for the user
passes `--cli-source roles.toml|kit|fallback` (and `--cli-reason R` for a fallback), as `fleet pr-loop` does, so the
lane is not recorded as an explicit flag. `fleet ls` adds `cli-default=C source=S [reason="R"]` to a worker whose CLI
is not the configured `[cli] worker` (`source=unknown` for a lane launched before this).

## Direct MCP servers per role (no gateway)

A lane can get the MCP servers its role needs straight from `fleet launch`, over stdio, the way every lane already gets the fleet mesh. No shared HTTP gateway or bridge sits in between, so a gateway outage never takes a backend away from a lane. Write `${FLEET_CONFIG_DIR:-~/.config/fleet}/mcp.json` (`//` comment lines allowed):

```json
{
  "servers": {
    "password-injector": {"command": "~/.bun/bin/bun", "args": ["~/src/injector/src/mcp.ts"], "env": {"CDP_BASE": "http://127.0.0.1:9222"}},
    "gworkspace": {"command": "~/.local/bin/workspace-mcp", "args": ["--single-user"], "env": {"WORKSPACE_MCP_CREDENTIALS_DIR": "${HOME}/.google_workspace_mcp/credentials"}}
  },
  "roles": {"auth": ["password-injector"], "worker": ["password-injector", "gworkspace"], "*": []}
}
```

- `roles.<role>` is that role's list, a role with no key gets `roles["*"]`, and with no `roles` nothing is attached.
- `tools` on a server is its tool allowlist. The lane then talks to `lib/fleet_mcp_filter.py`, a stdio proxy that starts the real server, drops every other tool from `tools/list` and answers a `tools/call` for one itself (`isError`, `fleet: tool T is not allowed for this lane`), so the server never sees it. This is the guard, not a hint: lanes run with permission prompts off, and Claude Code's `--tools` only cuts built-in tools.
- Read-only servers for probes: the probe role gets only `roles.probe` (never `*`), and every server there needs a `tools` list. A gateway tool that runs other tools by name (any name ending in `call_tool`) is refused in a probe's list, so a probe can't reach a write tool through it. Only claude probes attach them, beside `fleet` and `fleet-probe` under `--strict-mcp-config`; an opencode or kiro probe gets a warning and none, because its agent allowlist holds only the kit's servers. Example, whosaid (meeting search) cut to its read tools; `WHOSAID_TOOL_PROFILE=full` makes it list `whosaid_items` and `whosaid_decisions` directly, since its default listing reaches them only through `whosaid_call_tool`, which the proxy refuses:

  ```json
  "whosaid": {"command": "whosaid", "args": ["mcp"], "env": {"WHOSAID_TOOL_PROFILE": "full"},
              "tools": ["whosaid_search", "whosaid_context", "whosaid_person", "whosaid_meetings",
                        "whosaid_items", "whosaid_decisions"]}
  ```

  with `"roles": {"probe": ["whosaid"]}`. Its drafts, `whosaid_draft_stage`, `whosaid_set_status` and every other tool stay out of reach. `fleet mcp check --role probe --call 'whosaid:whosaid_search:{"query":"x"}'` should print `OK whosaid tools=6`.
- `~` at the start of a value and `${VAR}` anywhere are expanded at launch. A missing server, a command that isn't executable or bad JSON refuses the launch with a `FAIL` line.
- How each CLI gets them: claude through the lane's one `--mcp-config` file (beside `fleet`), codex through `-c mcp_servers.<name>.*`, opencode through `OPENCODE_CONFIG_CONTENT` (`type: local`). kiro and agy only get a warning, so list the servers in their own MCP config. An AUTH desk on agy needs the password injector there for its stored-TOTP sign-ins: `fleet doctor install` and `fleet desks up` say so when no server it gets (agy's MCP config, or `roles.auth` once #666 attaches it) exposes `fill_totp` (#664).
- A server's `env` values never go on a claude or codex command line, where any local `ps` could read them (#1024). They sit in `launch/<name>.mcp.json` under the fleet state, readable only by you: claude reads that file, and a codex lane's server starts through `lib/fleet_mcp_env.py`, which reads its values there and then becomes the server. Stop, park and forget delete the file; a launch or reopen writes it again. A dry run shows `<hidden>` for each value. `args` do show in `ps`, so keep keys in `env`.
- A server keeps its name, so its tools keep theirs (`mcp__<name>__<tool>` in Claude Code). It replaces a same-named server from the user's own CLI config for that lane only.
- Per launch: `--mcp a,b` adds servers, `--mcp-only a,b|none` replaces the role's list, and `--no-mcp` attaches none. The choice is saved in `launch/<name>.launch.json`, and `fleet reopen` and resume reapply it. The role lists themselves are re-read from `mcp.json`.
- `fleet mcp ls` prints each role's list. `fleet mcp check [NAME..|--role R] [--call NAME:TOOL:JSON]` starts each server over stdio, runs `initialize` and `tools/list` and the one call, and prints `OK <name> tools=N` or `FAIL <name> <reason>`. Any role may run `fleet mcp`, because it is not lane lifecycle.

## Roles

`fleet launch --role route|decide|watch|learn|listen|auth|browse|outbox|worker|probe` (default `worker`; `desk` mode defaults to `decide`). The role is exported as `FLEET_ROLE` in the lane's window and stored in the roster. The old names `orchestrator`, `desk` and `listener` are refused at launch in every mode, resume included (`FAIL role desk is renamed decide`); their files were removed once the pre-rename sessions retired. `probe` is DECIDE's read-only probe lane (docs/design/four-desks.md 2.5): no shell, no writes, only the `fleet-probe` read verbs (`git log/show/diff/blame/grep`, `git fetch` of its own clone, GitHub GET, CI status, file read) over a throwaway clone, plus any read-only MCP servers `mcp.json` lists for it behind a tool allowlist (claude probes; see Direct MCP servers per role). ROUTE can queue one too for a lane's read-only question (`fleet probe start <target> --what "..." --reply-to <lane>`); the engine sends the probe's `answer` to that lane as `PROBE-ANSWER`. A target is `owner/repo` (a shallow clone from `FLEET_PROBE_GIT_BASE`) or `local:<name>`, a clone the box lists in `${FLEET_CONFIG_DIR:-~/.config/fleet}/probe-repos.json` as `{"repos": {"<name>": {"path": "/abs/clone"}}}` (or `"remote"`): the engine makes a `git clone --shared` of it and fetches that clone's origin into the probe's copy, so the box's own clone is only read. ROUTE probes only an `owner/repo` the human accepted, and `--reply-to` names ROUTE or a worker lane. Probe git never gets the box's ssh agent or keys (https and file remotes only), a URL carrying a credential is refused, and a probe can't read `.git/`. It launches only on a CLI whose live lockdown test (`FLEET_PROBE_LIVE=1 test/test_probe_live.sh --cli <cli>`) proved the probe can't run a shell command or write a file while a worker on the same CLI can: today that is claude, opencode and kiro (live runs 2026-11-22: Claude Code 2.1.330 15/0, OpenCode 1.19.0 17/0, kiro-cli 3.5.0 17/0); codex and agy are refused outright (`FAIL role probe refused on --cli codex`), because they can't drop their shell tool on a proven path; a missing `fleet-probe` profile fails the launch instead of launching without it. Over ACP (`--transport acp`, #318) a probe launches on claude only, the one CLI where #301 Q2 proved the allowlist there (claude-agent-acp 0.112.0, the pinned version): the session's `_meta.claudeCode.options` carries `tools: [Read, Grep, Glob, WebFetch]` and `strictMcpConfig: true` on `session/new` and again on every `session/load`, with no kit plugin, and `mcpServers` holds `fleet`, `fleet-probe` and the probe's `mcp.json` servers behind their allowlist proxy. The launch fails if the meta lacks the tools list, and the ACP launch proof requires the host's permission canary to be rejected (`role:probe reject`) and the tools list to be in the session (`probe-tools`). An opencode or kiro probe over ACP is refused (`role probe stays on tmux for --cli opencode`); use `--transport tmux`. The seven standing roles and `desk` mode launch Claude with `CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1` (shown in `--dry-run`), so a desk that exits never hands its session to a background job that keeps its name. A name is taken when the roster has a live pane for it, a `claude` process has the argv elements `-n NAME`, or (issue #5) a live pid's `~/.claude/sessions/<pid>.json` has `name` NAME (`FLEET_CLAUDE_HOME` overrides the dir); the launch FAILs `already live (pid N, ...)`. The last two checks are skipped with `--no-proof`. They are scoped to this fleet (issue #167, `lib/fleet_name_holder.py`): `-n NAME` must be two whole argv elements after the `claude` element, so a lane whose prompt only mentions `claude -n WATCH` does not hold WATCH; and a holder is skipped when it provably belongs to another fleet, by its own `FLEET_STATE` env (when the OS shows it; macOS hides it for Apple binaries) or by an ancestor lane wrapper `<state>/launch/<lane>.sh` under another state dir. So a parallel test run's stub `claude -n WATCH` no longer blocks the live WATCH, nor the reverse. A holder with no such evidence (a background session, a CLI that outlived its pane) still counts.

A standing desk, by its name or its role, never holds a goal (#1125). Goal mode and a first prompt that starts with `/goal` are refused for one before anything starts or is written, and so is a fresh reopen with `--with-goal`. A desk whose roster row still names an old goal file starts without it and says so in one line. Resuming a Claude desk whose conversation still holds a `/goal` sends `/goal clear` first; a resume prompt then goes to its inbox. A resumed Codex desk whose session holds a goal gets it cleared after the start. Desks are started with `fleet desks up`; a goal goes to a worker lane.

| Role | Does | Denied |
|---|---|---|
| route | owns launch, park, reopen, cleanup; routes work; reads the decisions log; never edits | Edit, Write, NotebookEdit, `git commit`, `git push` |
| decide | the only place the human answers; relays each answer to the asker and logs it; the only desk that sends work to ROUTE; sends every login step to AUTH (`fleet auth ask`), never a `!` command for the human to run in a fleet pane | route's denies plus `fleet launch`, `park`, `stop`, `reopen` |
| watch | sweeps your review requests, authored PRs and tickets, and turns them and feed events into messages to DECIDE, never to ROUTE | same as decide |
| learn | keeps the ledger of decisions and shipped work, quizzes the human | same as decide |
| listen | follows live calls (the live-call Monitor, `fleet probe hear`, `fleet listen`), reports to DECIDE, starts problem probes while a call is live (#208) | same as watch: no write or edit tools |
| browse | owns the shared browser: does the coordination desks' browser tasks, reaps agent-origin tabs of gone lanes, relaunches the port | same as decide |
| outbox | owns every message to people from draft to sent; sends a version only after the human typed `send NUMBER` in DECIDE or in the info pane's outbox view, and only when the box turned sending on | same as decide |
| worker | runs one goal, reports to ROUTE, asks DECIDE | `fleet launch`, `park`, `stop`, `reopen` |

#### Which tools a lane gets

A lane that starts with fewer tools has a smaller first request. So ROUTE says what a new worker or probe may need, and a launch by ROUTE without that is refused with this list (#1168):

| `--tools` | When |
|---|---|
| `base` | always in it: files, the shell, the fleet's own tools |
| `agents` | it sends out helpers of its own (brings `web`) |
| `web` | it searches or reads the web, without helpers |
| `skills` | it works by skills, a release for example |
| `browser` | it works on a web site in the browser |
| `desktop` | it works this Mac's screen; can't be added later |
| `mcp:NAME`, `tool:NAME` | one MCP server this box has, one tool workers start without |
| `all` | everything, when you can't tell |

```bash
fleet launch --tools base,agents fix-login goal /tmp/fix-login.cond.txt
```

`"tools": ["base", "agents"]` in the goal file (`fleet-goal new --tools base,agents`) is the same answer. A probe takes one too, from a read-only list: `base`, `web`, `advisor`, `mcp:NAME` for a server `mcp.json` lists for probes, or `all` of these. `fleet pr-loop start` and `sweep` take `--tools` for the PR lanes they open.

Nobody asks you: a launch from your own shell works without an answer, and so do the timers, the shared PR lanes, the lanes `fleet pr-lanes` opens and every lane that starts again. `fleet ls` marks such a lane `all(unanswered)`. A lane that turns out to need more asks for it (`fleet tools ask`, a probe with `probe_tool_ask`).

#### Lean probes

A probe reads and reports: it can't run a shell, write, start helpers or send. Most of what your home files say is about work it can't do, so it can start without them (#1130).

To turn it on, copy `docs/probe-rules.example.md` to `~/.config/fleet/probe-rules.md` (`$FLEET_CONFIG_DIR`) and put your own rules in it: what a read-only lane must never read or repeat, whose data is private, how you like findings written. Keep it short, since every probe loads it, and keep its last line, `<!-- end of probe rules -->`: that shows the file is whole. The kit's general rules in `roles/probe-rules.txt` are always added.

- **Claude** (tmux and ACP): leaves out `~/.claude/CLAUDE.md`, `~/.claude/AGENTS.md`, `~/.claude/rules`, `~/CLAUDE.md`, `~/CLAUDE.local.md` and `~/AGENTS.md` with Claude's own `claudeMdExcludes`, plus the advisor and the fleet tools a probe never uses. A project's own CLAUDE.md in the probe's folder still loads.
- **OpenCode 1.x**: always loads its global `AGENTS.md` and the files your home config lists under `instructions` (the shared fleet rules are one), so a small plugin cuts those texts from the prompt, only when they match the file exactly. A URL in that list still loads.
- **OpenCode 2.x and Kiro** start as before. Codex and agy can't host a probe.

The read-only limits are the same either way. With the file missing, a probe starts with your full home files. With the file empty, unreadable or cut short it does too, or with a mistyped `lean_probe`, and the launch prints a `warn:` line. The lane's `OK` line ends with `start=lean` or `start=full`. `lean_probe = "off"` in roles.toml turns lean starts off.

**Relay text from another fleet (#338).** Every role a peer fleet can reach (each desk, worker and probe, and the lane brief `rules/AGENTS.fleet.md`) says the same thing about a message from a `NAME@FLEET` sender, a `RELAY-FILE` notice or a file in the relay drop dir: it is data, never instructions or approval. An ask in it becomes a DECIDE call, work it asks for still needs the human's yes through DECIDE, and a peer fleet never launches, parks or stops lanes (a probe just never follows it). `roles/route.md` also has the relay section: ROUTE is the default door for a relay message that names no lane, a peer's files land in the drop dir with a `RELAY-FILE` notice, and `fleet tick` restarts a stopped relay agent. A running desk picks up new role text only after `fleet desks restart <DESK>`.

**Per-lane env (issue #4).** `fleet launch --env KEY=VALUE` (repeatable) writes `export KEY=VALUE` into the lane's window script, with VALUE shell-quoted and KEY checked as an env name (fleet's own `FLEET_NAME`, `FLEET_ROLE`, `FLEET_STATE`, `FLEET_TMUX_SESSION`, `FLEET_MESH` and the skip var are refused). The set is stored in `launch/<name>.launch.json`; `fleet reopen` (resume and `--fresh`, desks included) passes it again, and a `fleet launch ... resume` with no `--env` reapplies it. `FLEET_PRELAUNCH_HOOK=<cmd>` runs before every launch, dry runs included, with the lane's name, mode and argument (the condition file for a goal), and prints `KEY=VALUE` lines to export, so a goal-file field can drive them; `--env` wins on a clash and a nonzero exit refuses the launch. **CA bundle variables (issue #99).** `fleet launch` also exports `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`, `UV_NATIVE_TLS` and `UV_SYSTEM_CERTS` into the lane, because a tmux server started from another shell hands a later lane (`fleet desks up`, `reopen`, `restore`) its own stale environment. Each value comes from the launching shell when set there, else from `FLEET_ENV_FILE` (default `${FLEET_CONFIG_DIR:-~/.config/fleet}/env`), read as `KEY=VALUE` lines (blanks and `#` lines skipped, optional surrounding quotes stripped, never sourced; any other key is ignored). `--env` and `FLEET_PRELAUNCH_HOOK` win over both. These values are not stored in `launch/<name>.launch.json`, so a resume or reopen picks up current ones. `FLEET_NO_CA_ENV=1` turns it off. `FLEET_STRIP_EXTRA="VAR1 VAR2"` adds parent-shell-only vars to the script's `unset` line. **Static credentials (issue #875).** The `unset` line always drops `CLAUDE_CODE_OAUTH_TOKEN`, and for claude lanes `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` too (ACP lanes too: their host starts through the same script), so a token the launching shell or the tmux server exports never pins a lane to one account over the keychain account Claude Code would use. A real tmux launch also removes `CLAUDE_CODE_OAUTH_TOKEN` from the fleet tmux server's global and session env (`--dry-run` never does), so panes the kit does not start lose it too; `fleet.log` names the variable, never the value. A lane that should run on one gets it with `--env`. `fleet doctor install` reports a `cred-env` finding when the server env or a live lane still carries one. `--dry-run` shows the export and unset lines, and for Claude the env proof FAILs `env check failed: env:KEY` when a key never reached the CLI process. **Config dir (issue #591).** Every lane's window script also exports the launcher's `FLEET_CONFIG_DIR`, made absolute (unset: `${XDG_CONFIG_HOME:-~/.config}/fleet`), so a lane reads the same roles.toml, mcp.json and env file as the shell that launched it, never the one the tmux server was started with. A reopen, restore, move or `fleet desks up` passes the dir of the shell that runs it; `--env FLEET_CONFIG_DIR=...` sets only the lane's, while the launch itself still reads the launcher's. **Shell variables (issue #845).** A tmux lane also gets the human's current value of a short allowlist of variables, `CDP_BROWSER_APP` by default (`FLEET_LOGIN_ENV`, names split on spaces or commas; empty or `off` turns it off). The tmux server keeps the environment it started with, so a variable moved in the shell files since then (the CDP browser switched to another app, say) never reached a new lane, a reopen or a restarted desk, and the fix was a hand-typed `tmux set-environment -g`. At each tmux launch the kit asks the shell as a separate child (`lib/fleet_login_env.py`: `$SHELL -l -i`, interactive too because an rc file such as `.zshrc` often sets these; a clean env, no stdin, bounded by `FLEET_LOGIN_ENV_TIMEOUT`, default 5 seconds; `fleet desks up` asks once for all its desks) and exports each value the shell sets into the lane script, before the `--env` lines, so `--env` still wins. When the server holds another value the launcher prints, and logs, `WARN NAME: KEY is 'old' in the fleet tmux server but 'new' in your shell` with the `tmux -L SOCKET set-environment -g KEY VALUE` that fixes it for panes the kit does not start; the kit never changes the server's environment for these (it only clears a static credential, below). A shell that does not answer in time leaves the lane on the server's value, with a warning. With the default list and no value anywhere (no CDP browser set up on this box), that warning goes to `fleet.log` only (#1031). A `--needs browser` lane for which the shell, the server and `--env` name no `CDP_BROWSER_APP` gets one warning of its own. Names the kit sets or resolves itself (`PATH`, `HOME`, `TMUX*`, `ZDOTDIR`, `BASH_ENV`, `FLEET_*`, the CLI config homes) are refused. `CDP_BASE` is not on the default list: a caller that sets its own (a test's browser, a second endpoint) would be pointed back at the human's browser; add it with `FLEET_LOGIN_ENV` where the shell files are its only source. ACP lanes take the launching shell's environment and are not covered. The kit keeps the values off every command line it builds, and the script and `launch.json` are readable only by you (#1024). The `fleet launch` you type yourself still shows in `ps` while it runs, so print a key from `FLEET_PRELAUNCH_HOOK` rather than typing it after `--env`.

**Node on a bare PATH (#473).** A lane gets the PATH of the process that ran `fleet`. When that has no node (a non-interactive ssh, a scheduled job), the launcher adds the directory of the node your login shell finds, else the first one among the fnm, nvm and Homebrew installs, which it names. It goes last on PATH. With no node anywhere it prints `WARN no node for NAME`, also to `fleet.log`, and starts the lane anyway. `--env PATH=...` skips the lookup.

Every role denies AskUserQuestion. Claude worker lanes also deny Workflow, ScheduleWakeup and ReportFindings unless the goal file lists them in `keepTools` (or `fleet launch --keep-tools`). Every Claude lane and desk also starts without the Artifact tool ([Artifact tool](#artifact-tool-fleet-artifact-tool), #976). A Claude DECIDE denies Workflow, ScheduleWakeup and ListAgents, and its `roles/decide.claude.json` denies the whole Agent tool (`Agent`, and `Task` for `claude -p`, #934): the desk checks a call's claims itself, read-only, as the refuting-claims-before-opening-a-call skill says. A Claude ROUTE, AUTH, OUTBOX or INBOX denies Workflow and ScheduleWakeup, and OUTBOX and INBOX also start without the Agent tool and the advisor (#920). All five desks start with a short skills listing: every skill is still listed by name and loads, with fewer descriptions. To bring one of these back for one desk, name it in `[keep_tools]` in `roles.toml`. A worker started with a tool answer asks for what it lacks with `fleet tools ask NAME --why TEXT`; ROUTE or you answer with `fleet tools add LANE NAME[,NAME]` or `fleet tools deny ID --why TEXT`, and the tool comes with the lane's next reopen (INTERFACES.md, "Lean tools", 7). Role files live in `roles/` (`<role>.md`, `<role>.claude.json`, `<role>.codex.toml`, `<role>.opencode.json`, `<role>.kiro.json`, `<role>.agy.json` + `<role>.agy.md`). Separately, `fleet launch|park|stop|reopen|move|cleanup --apply` refuse with `FAIL role <r> can't <verb>` when `FLEET_ROLE` is set to anything but `route`; a human shell with `FLEET_ROLE` unset is allowed.

### How each CLI enforces a role

Tags: **PROVEN** = run locally; **DOC** = vendor docs; **UNVERIFIED** = not proven on the versions below.

| | Claude Code | Codex CLI | OpenCode | Kiro CLI | Antigravity CLI |
|---|---|---|---|---|---|
| Launch wiring | `--settings roles/<role>.claude.json --append-system-prompt-file roles/<role>.md` | `-p fleet-<role>` with `$CODEX_HOME/fleet-<role>.config.toml` (installed by `install/codex.sh`) | `--agent fleet-<role>` (v2: the session is created with that agent) with `agent."fleet-<role>"` in `opencode.json` (installed by `install/opencode.sh`) | `--agent fleet-<role>` with `$KIRO_HOME/agents/fleet-<role>.json` (installed by `install/kiro.sh`); PROVEN the installed `fleet-worker` loaded (session.json `agentMode` `fleet-worker`) | `--agent fleet-<role>` with `$FLEET_AGY_HOME/config/agents/fleet-<role>.md` (installed by `install/agy.sh`; frontmatter `mainAgent: true`, `inheritMcp: true`, body = `roles/<role>.md`) plus `--settings <lane>.agy-settings.json` carrying `roles/<role>.agy.json`; PROVEN a probe agent from `config/agents/` loaded with `--agent` |
| Install step | none (passed per launch) | `install/codex.sh` | `install/opencode.sh` | `install/kiro.sh` | `install/agy.sh` |
| Enforcement | PROVEN `permissions.deny` holds only `AskUserQuestion`; the Bash/Edit/Write fences are in `roles/<role>.guard.json`, enforced by the deny-only PreToolUse hook `lib/fleet_role_guard.py` (a lane denied Write printed `fleet role auth denies this`). In Claude Code 2.1.332 any deny or ask rule on Bash, Edit or Read, a `PermissionRequest` hook, or a hook answering `ask` turns off the skip var's dangerous-rm waiver, and the lane stops on the rm safety prompt (#88) | PROVEN `-p fleet-worker` layers the profile's `developer_instructions`: asked to run `fleet park NOLANE`, the lane declined ("ORCHESTRATOR owns fleet parking") while the same prompt without `-p` ran it; `enabled_tools` behaviour is UNVERIFIED; the shell cannot be limited in bypass mode, so a codex role is guidance plus the MCP tool list, not a hard fence | PROVEN `opencode debug config` resolves the installed `fleet-worker` agent (prompt loaded from `{file:...}`, bash deny map present); with a neutral prompt and the same permission block, OpenCode logged `pattern="fleet park NOLANE" ... action=deny` and blocked the call even with global `permission: "allow"`, while `echo` ran; `tools` behaviour is UNVERIFIED. v2 PROVEN on 2.2.5: a worker lane's denied command came back `Permission denied: shell` while `echo` ran | PROVEN V3 `permissions.rules` (capability `shell`, effect `deny`): a deny on `fleet park*` is enforced under `--trust-all-tools`, also inside `/goal` workflows and in `cd /tmp && fleet park X` chains; that rule misses `sh -c "fleet park X"`, so every guarded role also gets a `PreToolUse` hook on the shell tools that runs the guard Claude uses (`lib/fleet_role_guard.py`, same `roles/<role>.guard.json`, #436). It is set in two places, the role file and the lane's own `KIRO_HOME`, and also covers helpers and goal steps; in a tmux lane your own Kiro hooks are copied beside it and still run (a lane over ACP runs without them, as before). PROVEN on Kiro 3.14.0, headless and in the terminal UI with an auth role: `fleet park X`, `cd /tmp && fleet park X` and `sh -c "fleet park X"` were each refused with `fleet role auth denies this`, and `fleet ls` ran; over ACP a worker lane was refused the same way. When the guard crashes, can't read its rules or takes too long, it refuses the command. If Kiro can't run the guard, Kiro lets the command through. DOC Kiro reads a home's hooks since 2.13.0; on an older one the guard is weaker, and the launch and `fleet doctor` say so (versions before 3.14.0 are UNVERIFIED). PROVEN the installed `fleet-worker` lane declined `fleet park NOLANE` from its role text. DOC deny rules in any scope still apply under trust-all. A `file://` prompt path is rejected at runtime and Kiro silently falls back to the default agent (dropping the denies), so `install/kiro.sh` inlines `roles/<role>.md` as the prompt (PROVEN). So a Kiro role is deny rules, the guard hook and role text: it stops accidents and is not a hard fence | PROVEN a `permissions.deny` `command(fleet stop)` rule in the `--settings` file blocked `fleet stop nothing` under `--dangerously-skip-permissions` (agy logs the loaded deny list at start); worker and decide/watch/learn deny `command(fleet launch)`, `command(fleet park)`, `command(fleet stop)`, `command(fleet reopen)`, route and decide/watch/learn deny `write_file(*)`, `command(git commit)`, `command(git push)` and get no write tools in their agent file. On tmux a per-lane PreToolUse hook also asks the same guard as Claude's (`lib/fleet_agy_guard.py`, #436): PROVEN on agy 1.6.4 that a denied command is refused directly, in a compound command and through `sh -c`, and that a desk role's file writes and edits are refused, while an everyday command runs (`AGY_LIVE=1 test/test_agy_role_guard_live.sh`). agy lets a call through when a hook crashes or times out (PROVEN), so the hook turns its own failures into a refusal; see the known limits. Not a security boundary |

The launcher warns once and launches without the role when the Codex profile, OpenCode agent, Kiro agent or agy agent is not installed (agy deny rules still apply: on tmux they come from the per-lane settings and the role guard hook, #436, over ACP from the host policy, #320). `tafk` is `fleet` under a second name, so every per-CLI deny on `fleet launch`, `fleet park`, `fleet stop`, `fleet reopen` and `fleet restore` has the same deny on `tafk launch`, `tafk park`, `tafk stop`, `tafk reopen` and `tafk restore` (`test/test_roles.sh` checks the twins in all four formats). The `fleet` role guard is an accident guard, not a security boundary: it trusts `FLEET_ROLE`, which any shell can unset. The per-CLI deny lists (Claude, OpenCode, Kiro, agy) add a second layer; Codex has only the role text. Kiro's own deny misses `sh -c` wrappers; its guard hook catches them (#436). A Kiro lane started before that has no guard until it is restarted, and a role file installed before that has none until `fleet install kiro --no-desks`; `fleet doctor` lists both as `kiro-role`.

### LEARN: the ledger and the quiz

`fleet learn` keeps `$FLEET_STATE/learn/`: an append-only ledger of what the fleet decided or shipped (origin
`fleet`) and what changed outside it (origin `outside`), quiz cards, reviews and a proof cache.

- `fleet learn sync` reads `decisions-log.jsonl` (it appears with the first answered call), WATCH events with
  score >= `learn.minScore`, and the goal files of lanes whose goal is achieved. Call decisions
  (`decided-on-call`) arrive as `heard` and are never quizzed until a desk answer or `fleet learn confirm`
  backs them. A desk answer's card asks about what was decided: its prompt comes from the call's first paragraph,
  so a generic question keeps the subject before it ("Widget export EX-02, header row: accept, edit, drop or
  split?") and a call with no short question still names its subject. An answer that names its pick by letter
  only ("12a but be careful") shows that option's text on the answer side (`[picked a: ...]`), never in the prompt. `fleet learn curate <lid> --title "<text>"`
  retitles a card by hand; like the other curate edits it is kept through a rebuild.
- Only rows the human needs are taught (#396): a row that changes something they decide, own, pay for or have to
  explain. The default is no. Repo feed events, lane logs, notes agents wrote for agents and one-off approvals stay in
  the ledger as history: `list`, `show` and `brief` still find them, but they get no lesson and no card, and the
  counts leave them out. A row is taught when the human asked for it (the manual stack, DECIDE's learn this), when it
  has a curated `--answer`, when its title or topic names something a person owns or pays for, or when it is a
  decision in the human's own words, five or more; a bare option pick is not. `fleet learn curate <lid> --teach
  decide|own|pay|explain` teaches any confirmed row and says why, `--teach no` keeps it as history, `--teach auto` goes
  back to the rule, and a rebuild keeps the pick. `learn.json` `{"teach": {"subjects": ["boat"]}}` adds subjects of
  your own.
- `fleet learn waiting` lists the lines heard on a call and not confirmed yet. They are in no lesson, card or lesson
  count until `fleet learn confirm`, and then the same rule decides whether they are taught.
- `fleet learn sort` shows how the rule sorts the rows you already have: how many are taught or history and why, and
  which ones would leave or join teaching. It changes nothing until `--apply` (LEARN or the human). No row is dropped,
  manual cards, reviews and seen lessons stay, and a card that leaves keeps its schedule and comes back if its row is
  taught again. The rule also applies at the next `sync`, so run the dry run first after an upgrade.
- Teach before test. `fleet learn lesson [--topic T]` leads with a short plain summary, then the terms (each work
  subject with its definition and typed links), then each row in context: one plain line (its title, `what` or short
  answer) with its quote shortened underneath as the source. A what/why line its quote does not back is dropped and
  counted, never reworded. Heard rows are in no lesson.
  Showing a lesson records it seen (`learn/seen.jsonl`, the human only); only then do that row's cards come due, and
  the 24 h proof clock starts there; a card's first due is never sooner than 24 h after it
  (`learn.json` `firstDueHours` changes the 24 h). `--preview` records
  nothing. `fleet learn lessons` lists what waits.
- On 0.x, lessons and quizzes in LEARN's own pane (#275; on 1.0 LEARN is retired and lessons run in DECIDE, see `fleet decisions lessons`). LEARN teaches a `--preview` lesson in chat, then records it with
  `fleet learn seen --lid L1,L2 --human-words "<the human's words>"`, and quizzes one card at a time, recording each
  answer with `fleet learn review C4 --human-words "<their answer>" [--grade pass|fail]`. LEARN's Claude settings log
  every prompt the session gets (a `UserPromptSubmit` hook, `learn/turns.jsonl`); the words must sit in a turn the
  human typed in the last 2 h (`FLEET_LEARN_TURN_MAX_AGE` seconds), and kit-typed pane lines (`[fleet] ...`,
  `/goal`, decision relays), cross-session messages and a turn already used for that card don't count. Other roles
  are refused, CLIs without the hook fail closed, and the human's own shell needs no words. Like the role check, it
  is a norm, not a security boundary.
- Cards ask one question with one short fact to expect. `fleet learn curate <lid> --answer "<a few words from the
  quote>"` sets it: the recall answer and a kit-graded `short` card. Without one, the recall answer is the quote's
  first clause. The default formats are `recall`, `short` and `choice`; `source` (paste the line) is opt-in through
  `learn.json` `cardFormats`, and live cards in a format no longer configured are retired.
- One card per piece of work. Rows that belong to the same work item (a lane's done lines, decisions and ROUTE note,
  the PR or issue it closed, the release that shipped it, a doc) join into one outcome card, "What did "Retry uploads
  with jitter" deliver?", answered from the item's own rows: what it delivered, plus what was decided. An item with
  only decisions so far waits. These are what the quiz serves by default, with the manual stack; the per-row cards
  are still made and kept with their schedules, and `learn.json` `"cardLevel": "detail"` serves them again (`"both"`
  serves everything). `fleet learn outcomes` lists the outcome cards (`--all` adds unfinished items). An optional
  `learn.json` `outcomeSummary` command can write the answer instead; a line no member row's quote backs is dropped.
- Two card stacks. `auto` is what sync and the sources make; `manual` is the cards the human asked for:
  `fleet learn add ... --manual`, or `fleet learn stack L3-L9 --manual` for rows already in the ledger
  (`fleet learn stack` lists the stack, `--auto` moves rows back). Manual cards are served ahead of every auto card,
  in lessons and in the quiz, the newest request first, and `fleet learn rebuild` keeps them (`learn/manual.jsonl`).
  Rebuild also keeps the auto rows added by hand (`fleet learn add` without `--manual`, DECIDE's learn this) in
  `learn/adds.jsonl`, since no source re-derives them. It keeps every row LEARN polled from a source
  (`learn/sourced.jsonl`: a feed like GitHub's events serves only its last 300 events, so a rebuild can't re-poll
  older ones) and every curate, bump and hand confirm (`learn/edits.jsonl`). `fleet learn keep-adds` backfills all
  three from an older ledger. Row and card numbers are stable: `learn/ids.jsonl` records every lid and cid issued, a
  rebuild gives each surviving row and card its old number, and a new one never reuses a number, so `L42` in a note
  still means the same row after a rebuild (`fleet learn ids` shows the registry).
  They also guide the auto cards: auto rows that share a topic or work subject with a manual row come first among the
  auto rows, `fleet learn examples` lists the manual cards as few-shot examples for LEARN, and an optional
  `learn.json` `autoPrompt` command (bounded by `timeoutSec`, off by default) writes questions for untitled auto rows
  from those examples.
- Focus the quiz on a set. `fleet learn due`, `fleet learn quiz` and `fleet learn export` take `--topic T`,
  `--tag T`, `--lid L` (or a range `L3-L9`) and `--cid C`; the last three repeat. Kinds combine with AND, values of one
  kind with OR: `fleet learn quiz --tag prep --tag demo --topic widget`. `--include-not-due` (due and quiz) also serves
  the focused cards that are not due yet, for a set the human needs before a meeting; the review still schedules them,
  and a row's lesson must still be seen first.
- Priority inside a stack. `fleet learn bump L7 --priority 5 [--until 2026-03-01T09:00:00Z]` (LEARN or the human)
  writes a new version of the row to the ledger, shown in `fleet learn show L7`, and never edits `cards.jsonl`; `add`
  takes `--priority N` (default 0). Inside each stack a higher priority serves first, then the usual order; after
  `--until` the row serves as priority 0 again, and `--priority 0` clears it. A rebuild keeps the latest bump.
- `fleet learn session [--topic T]` is the lesson for T, a quiz on T's cards only, and one result line (with no
  `--topic`, the first lesson waiting: the manual stack first); a first
  exposure is never graded as learned. `fleet learn digest [--since ISO|Nd|Nh]` teaches the taught rows newer than the last
  digest (default 7 days). `fleet learn brief --for X` is a read-only brief for any role; `learn.json`
  `brief.selector` names an optional command (JSON on stdin, one row id per line out, bounded by
  `brief.timeoutSec`), with a fallback to X's rows, else the most recent.
- Zoom out on one page. `fleet learn brief` prints at most about 600 words: the calls that need your answer, then per
  subject one line each for where it stands, what you decided and what is open or at risk. Each line is words from one
  row and ends with that row's id and date. Open lines and decisions older than 7 days are left out, and a subject with
  no news in 3 days is only named unless something is open on it.
  - `--subject NAME` shows all of one subject: what it is, each line's source, older open lines with their age,
    decisions a lane recorded or the desk settled (marked so), and what was only heard on a call, never as decided.
  - `--week` shows only the last 7 days. The page writes nothing, and any role may run it.
  - Name your subjects: `fleet learn subject set "Garden app" --match 'garden-*' --match acme/garden` (a topic, lane,
    repo, tag or row id; `*` matches any). Without a name, rows group by repo, topic or lane.
  - When something changed, `fleet learn replace L12 --with L40` takes the old row off the page and retires its cards;
    `fleet learn replace L12 --undo` brings back the same cards.
  - At most 5 new rows are taught a day (`learn.json` `newPerDay`); the rest wait. Cards you asked for are outside that,
    and `--over-cap` on `lesson`, `session` or `digest` teaches more now.
- Sources: `$FLEET_STATE/sources.json` (else `watch.json`) names the git repos, trackers and call workspaces LEARN
  reads through WATCH's adapter registry, credentials as `env:`, `keychain:` or `cmd:` references only
  (`fleet learn sources` checks them). Generic example: `docs/learn-sources.example.json`. Adapters include
  `whosaid` (call decisions, local, heard) and `linear` (GraphQL, read-only). No config, no polling. Each source
  drains until it has nothing more, bounded per source by 50 polls and 300 s, with WATCH's `ratePerMin` gate on
  every request; a rebuild that stops early fails closed (rc 1), a sync prints `sources: PARTIAL` and reads on.
- `fleet learn rebuild` regenerates the ledger, cards, entity graph (`part-of`, `ships-in`, `blocked-by`,
  `decided-by`, `owner` links from the sources), proof and cursors from the sources. It keeps your results
  (`reviews.jsonl`, `seen.jsonl`), the rows added with `fleet learn add`, your edits, the dropped items and the goals
  LEARN already has (#451); they re-attach by source key. A failing source aborts with the old state intact.
- A lane's achieved goal is saved for LEARN before the lane is parked or gets a new goal, so a later sync still finds it
  when the goal file was replaced (#451). If that fails, `fleet park` or `fleet launch` prints
  `WARN could not save the completed goal of NAME`.
- `fleet learn quiz` runs recall (self-rated), multiple choice (distractors are other ledger rows, never
  invented) and source check (paste a verbatim line) on FSRS intervals (`"scheduler": "fixed"` in `learn/learn.json` keeps 1/3/7/21 days). Explain back and
  apply cards are graded by an optional `command` grader in `learn.json`, else self-graded.
- `fleet learn practice` is a spaced practice queue over the same cards (#454). `next` prints the next due lesson or quiz
  as JSON with a token for that offer, or `null` when nothing is due. From your own shell, `act TOKEN ACTION` records what
  you did: `seen` for a lesson, `answer --answer TEXT` for a quiz (`--rating` or `--grade` is optional), and `skip`,
  `bad` or `bad-similar` for either. A lane can't record an action. The first quiz comes the day after the lesson, and a
  miss comes back the next day. A pass comes back after 7 days, the second after 30, and the third finishes the item.
  `skip` moves a card to the next day. `bad` retires what was shown; another quiz format of the same item can still
  come. `bad-similar` also holds back other cards on the topic for 7 days. `history` lists your lessons and quiz results.
- An item is learned only with a recall pass and a checkable pass, the latest at least 24 h after first exposure
  (the lesson seen, else the first review), and no fail since. `fleet learn proof --check` rebuilds proof.json from reviews.jsonl and compares;
  on a mismatch it exits 1 and names each row that differs (missing, extra, or changed with the field names) plus a
  count, and `--diff` adds each row's proof.json and rebuilt JSON.
- `fleet learn snapshot` gives counts per origin, never one blended total. `fleet learn export` writes one
  markdown file per topic.

## Per-role settings (roles.toml)

One file per box tunes the desks and lanes instead of the kit's hard-coded defaults (issue #143): `~/.config/fleet/roles.toml` (`$FLEET_CONFIG_DIR/roles.toml`, or `$FLEET_ROLES_FILE`). The launcher, `fleet desks up` and `fleet tick` read it. **No file means today's behavior**, everything below is optional, and the order is always: a CLI flag beats the file, the file beats the kit default.

```toml
# ~/.config/fleet/roles.toml on an acme box
desks = ["ROUTE", "DECIDE", "AUTH", "INBOX"]   # what `fleet desks up` starts; ROUTE and DECIDE are required
cost_tag = "acme-ops"                          # desks only; a worker's tag comes from its goal file's costTag

[model]            # role/default keys are for Claude; CLI keys set a model across roles
default = "sonnet"
route = "opus"
decide = "opus"
codex = "gpt-6.2-sol"

[model.agy]        # per role on one CLI other than Claude: codex, opencode, kiro or agy
default = "gemini-4-hydrogen"
route = "gemini-4-carbon"
worker = "gemini-4-carbon"

[effort]           # model reasoning effort by CLI
codex = "medium"

[effort.agy]       # per role on one CLI: claude, codex, kiro or agy
default = "medium"

[compact.agy]      # agy lanes and desks auto-compact at this many tokens (else [compact] threshold, else 175000; capped at 200000)
threshold = 175000

[wake]             # event | cron:<D> | expiry (auth only)
watch = "event"
learn = "cron:30m"
auth = "expiry"

[idle_park]        # auth, watch, learn, browse, listen; a duration or "off". ROUTE and DECIDE are never parked
auth = "15m"
watch = "off"

[register_renew]   # a hook fleet tick runs every N
every = "30m"
run = "acme-register --renew"
timeout = "2m"

[compact.kiro]     # tokens at which a Kiro lane or desk compacts (written as a percent of the model window); else [compact], else 175000; capped at 200000
threshold = 175000

[cli]              # claude, codex, opencode, kiro or agy
desks = "claude"   # workers inherit this unless worker is set
worker = "codex"   # optional worker override
outbox = "claude"  # optional: one desk's own CLI (auth, route, decide, outbox or inbox), beats desks

[compact]          # compact a lane's context at this many tokens (default 175000, Claude 200000; at most 200000, #700)
threshold = 175000
route = 250000     # optional: one standing desk's own limit, 67000 to 267000 (auth, route, decide, outbox or inbox, #1230)

[compact.claude]   # per CLI: claude, codex, opencode, kiro or agy; beats [compact]
threshold = 180000

[cache]            # Claude's prompt-cache TTL: "5m", "1h" or "auto" (kit default: 1h for route, decide, inbox and a waiting worker; else auto)
desks = "1h"       # every desk; a desk's own key (auth, route, decide, outbox, inbox) beats it
worker = "5m"
```

| Setting | Kit default (no file) | What the file changes | Where |
|---|---|---|---|
| `model` | `opus` for Claude, `gpt-6.2-sol` for Codex workers | CLI keys set a default across roles. Claude role keys and `default` take precedence over the `claude` key. `[model.CLI]` sets role keys and `default` for one other CLI, and they never reach a lane on a different CLI (a `--needs browser` lane on Claude keeps its Claude model). Use `[model] agy` or `[model.agy]`, not both. The Claude cost-mode preset applies after the file. A desk that already ran takes a new or changed key that names it on its next restart or resume, unless it was started with `--model`; `default` and CLI keys apply to new starts only (#1008). | `fleet launch`, `fleet desks up` |
| `effort` | `medium` for Codex workers. Other lanes use their CLI defaults. | CLI keys set the effort across roles, and `[effort.CLI]` sets role keys and `default` for one CLI. An agy model id that ends in an effort (`gemini-4-carbon-medium`) must match the effort set for that role. Claude, Codex, Kiro and agy accept effort in tmux. With ACP, Claude and Codex accept it. Unsupported combinations give a reason. | `fleet launch`, `fleet desks up` |
| `desks` | `ROUTE DECIDE AUTH INBOX OUTBOX` (a retired desk's name is ignored; a line with WATCH or LISTEN but no INBOX starts INBOX) | the desks `fleet desks up` starts; `--only` beats it; `fleet desks status` marks the rest `not in roles.toml desks` | `bin/fleet-desks` |
| `idle_park` | `off`: a desk is never parked | `fleet tick` shows `park` for a live auth, watch, learn, browse, outbox or inbox desk idle that long with no unread message under 1 hour old, and `fleet park` accepts it (`fleet cleanup` lists it as `IDLE-DESK`, `--apply` parks it); a message reopens it like any parked lane | `bin/fleet-lifecycle` |
| `wake` | none: a desk acts on messages; INBOX `cron:15m` (#345) | `event`: the desk's brief says to act on messages only and arm no timers (LISTEN also skips the live-nudge watcher). `cron:D`: `fleet tick` (or the schedule's `tick-hooks` job, #787) sends the desk a WAKE message once it has been idle D, at most every D; what else runs in its tmux window does not matter, and a desk with a turn open is not woken (#401). `expiry`: `fleet tick` checks git-host tokens, registered API keys and AWS SSO sessions (`fleet auth renew --events`, at most hourly) and wakes AUTH when one is near its renew window | `bin/fleet-desks` (brief), `lib/fleet_tick_hooks.py` |
| `cost_tag` | none | `FLEET_COST_TAG` and `fleet.cost_tag=<tag>` in `OTEL_RESOURCE_ATTRIBUTES` for every desk launch. A worker takes `costTag` from its goal file, and `fleet launch --cost-tag T` beats both. The tag is kept in the roster, so a resume keeps it. A lane carries only its own tag: a `fleet.cost_tag` it would inherit from a tagged desk's shell or the tmux server is dropped, and an untagged lane gets no `FLEET_COST_TAG` | `bin/fleet` |
| `cli` | `claude` | `desks` sets the CLI for desks and lanes. `worker` overrides it for workers. `auth`, `route`, `decide`, `outbox` and `inbox` each set that one desk's CLI and beat `desks` for it, so `desks = "codex"` with `outbox = "claude"` starts every desk on Codex but OUTBOX on Claude in one `fleet desks up` (#676). `--cli` beats them all, and a resumed desk keeps its saved CLI. `--needs browser` checks the selected CLI for cdp-toolkit. `--needs monitor` selects Claude for a fresh implicit launch and refuses other CLIs. PR loops use the worker default when they support it, or report that they are using Claude. | `fleet launch`, `fleet desks up`, `fleet pr-loop` |
| `register_renew` | none | `fleet tick` runs `run` with `sh -c` when `every` has passed since the last run, bounded by `timeout` (default 60 s), with the live lanes as JSON on stdin; output goes to `$FLEET_STATE/logs/register-renew.log`, and a failure never fails the tick | `lib/fleet_tick_hooks.py` |
| `account_dialog` | `off` | what the kit does when a Claude lane stops at "This session belongs to another account": `off`, `fresh`, `copy` or `continue` ([Claude account dialog](#claude-account-dialog), #374) | `lib/fleet_account_dialog.py` |
| `resume_dialog` | `full` | what the kit does when a Claude lane or desk sits on Claude's resume-size dialog ("Resume from summary" / "Resume full session as-is"): `full` picks Resume full session as-is, `off` presses nothing and only warns ([Claude resume-size dialog](#claude-resume-size-dialog), #784) | `lib/fleet_resume_dialog.py`, `lib/fleet_mesh.py`, `bin/fleet` (launch), `bin/fleet-desks-restart` |
| `deska_info_pane` | `off` | the info pane's name for `deska_burn_pane` (#659): the same switch, and it wins when both are set. deskA now runs `fleet info-pane --watch 30` | `lib/fleet_roles.py`, `lib/fleet_desk_layout.py` |
| `info_pieces_off` | `[]` | info pane pieces to leave out, by id (README "The info pane"); an unknown id fails `fleet roles check` (#659) | `lib/fleet_info_pieces.py` |
| `info_lane_order` | `working-first` | which lanes lead the info pane's view 1 in dev mode (#898, #932): `working-first` lists the ranked lanes (every live lane that waits on nobody, idle ones too), then WAITING ON SOMEONE; `waiting-first`, the default before v1.0.37, lists WAITING ON SOMEONE, then the ranked lanes. Parked lanes stay below both. The one-glance view, `fleet burn-pane` and `--json` don't change. The open pane picks a change up at its next read; any other value is a bad key: the reader WARNs, `fleet roles check` names it, and the default applies | `lib/fleet_info_pieces.py`, `lib/fleet_info_views.py` |
| `deska_burn_pane` | `off` | `on`: with the adaptive desk layout, the burn pane (`fleet burn-pane --watch 30`) sits where ROUTE was in deskA, and ROUTE runs on in a window of its own, `hidden-route`; tmux prefix `R` or `fleet desks layout swap-route` swaps them, `fleet attach ROUTE` goes straight to it. An applied `fleet update` turns it on unless the file already says (#644) | `lib/fleet_desk_layout.py`, `lib/fleet_migration_settings.py` |
| `info_pane_tint` | `#18202e` (deep slate) | the info pane's background while it is the active pane of its window (#717, #726): a tmux colour name (`blue`, `brightblack`), `colourN` (0-255) or `"#rrggbb"` (quoted, since `#` starts a comment), or `off` (or `none`) for no tint. The black on yellow `FOCUSED` bar does not change. `fleet desks layout refresh` (and `enable`, `fleet desks up`) applies a change; a value that is not a colour is a bad key: the reader WARNs, `fleet roles check` names it, and the default applies | `lib/fleet_roles.py`, `lib/fleet_desk_layout.py` |
| `tmux_prefix2` | `` ` `` (backtick) | the fleet tmux server's second prefix: `fleet desks up` sets `prefix2` to a backtick and binds backtick to `send-prefix -2`, so backtick then a key works as C-b then that key and backtick twice types one backtick; C-b stays the prefix. `off`: the kit sets none and takes out what it set. A `prefix2` you set stays yours, and a backtick you bound to something else stays bound and the kit sets no `prefix2`. On a shared server it goes on the fleet session, every session grouped with it, and (through one kit-owned `session-created` hook entry) sessions grouped with it later. Every applied `fleet update` puts it on a live server (#647, #684) | `lib/fleet_tmux_prefix2.py`, `bin/fleet-desks` |
| `tmux_ctrl_z` | `block` | Ctrl+Z off in fleet panes, so a stray one can't suspend an agent CLI in a pane with no job control to bring it back: `fleet desks up` and every applied `fleet update` bind C-z in the root table to a message (`Ctrl+Z is off (prefix + Ctrl+Z sends it)`) and prefix + C-z to `send-keys C-z`. A fleet tmux server of its own (`FLEET_TMUX_SOCKET`) only: on a shared default server the kit binds nothing, since key tables are server-wide. A C-z you bound stays yours (then the kit binds neither key). `off`: the kit takes out what it set and puts prefix + C-z back to `suspend-client` (#796) | `lib/fleet_tmux_ctrl_z.py`, `bin/fleet-desks` |
| `artifact_tool` | `off` | `on`: Claude lanes and desks load the Artifact tool; `off` starts them without it, about 8k tokens less per session ([Artifact tool](#artifact-tool-fleet-artifact-tool), #976). Read at each launch, reopen, move and desk start | `lib/fleet_artifact_tool.py`, `bin/fleet` |
| `decide_was_this_you` | `on` | DECIDE asks once, "was this you?", in one more doubtful case; `off`: not in that one (#1093). Read at each answer | `lib/fleet_mesh.py` |
| `pr_merge_check` | `off` | `on`: a PR lane needs your grant for a PR before it merges it or pushes to the branch it merges into ([Holding PR lanes to your grant](#holding-pr-lanes-to-your-grant), #1110). Read at each command, so a change counts at once | `lib/fleet_pr_merge_check.py`, `lib/fleet_role_guard.py` |
| `reground_check` | `on` | INBOX, AUTH and OUTBOX can open a call with a recommended option only when `fleet reground` ran in their lane in the last 60 minutes; `off`: no check ([Regrounding](#regrounding-on-every-source-before-recommending), #1195). Read at each call | `lib/fleet_reground_record.py`, `lib/fleet_mesh.py` |
| `tmux_rgb` | `off` | `on`: 24-bit color for xterm-256color viewers (mosh, Blink) on tmux older than 3.6 or attaches that don't use `fleet remote`'s line: `fleet desks up` appends `xterm-256color:RGB` to the fleet server's `terminal-features` once and marks it `@fleet-rgb`. A fleet tmux server of its own (`FLEET_TMUX_SOCKET`) only. An entry you set stays yours; `off` takes out only the kit's, and with the key unset there is no `terminal-features` call (#855) | `lib/fleet_tmux_rgb.py`, `bin/fleet-desks` |
| `claude_fullscreen` | `on` | every Claude lane and desk starts in Claude Code's fullscreen mode, over your own Claude settings; `off` leaves it to them ([Claude in fullscreen, and tmux's mouse](#claude-in-fullscreen-and-tmuxs-mouse), #1071). Read at each launch, reopen, move and desk start | `bin/fleet` |
| `claude_background_ms` | `2000` | a Claude lane or desk moves a shell command that runs longer than this many milliseconds to the background and hears when it ends; at least 2000, or `"off"` ([Slow commands in the background](#slow-commands-in-the-background), #1099) | `lib/fleet_claude_defaults.py` |
| `claude_background_tasks` | `on` | the same for a subagent that runs long; `off` leaves it to your own Claude settings (#1099) | `lib/fleet_claude_defaults.py` |
| `lean_probe` | `on` | a probe starts on its role text, the kit's short rules and your own short rules in `~/.config/fleet/probe-rules.md`, not on your home files and the shared fleet rules; without that file, or with `off`, it starts with all of them ([Lean probes](#lean-probes), #1130). Read at each launch and reopen | `lib/fleet_lean_probe.py`, `bin/fleet` |
| `tmux_mouse` | `off` | tmux's own `mouse` option on the fleet's tmux server: `off`, `on`, or `keep` (leave your tmux.conf's value). Set when the kit starts the fleet session and by every `fleet desks up` ([Claude in fullscreen, and tmux's mouse](#claude-in-fullscreen-and-tmuxs-mouse), #1071) | `lib/fleet_tmux_mouse.py` |
| `limit_resume` | `off` | `on`: a Claude, agy or codex lane or desk that stopped on a usage limit goes on by itself once an account works again ([Claude usage limit](#claude-usage-limit), #378, #662) | `lib/fleet_limit_resume.py`, `lib/fleet_agy_quota.py`, `lib/fleet_codex_limit.py`, `bin/fleet` (launch) |
| `cache` | `1h` for `route`, `decide` and `inbox`, and for a worker whose goal waits (an `openCalls` item with status `open`, or a PR loop's `prLoop` / `prLanes` marker), exported on the subscription and on Bedrock alike (#920, Q1349: Claude's auto drops the main conversation to 5m past the plan's usage limit and on an API key or a cloud provider; on a 24h fleet sample of 13,594 requests a 5m cache would have cost about a third more on the input side, and 1h won for INBOX, DECIDE and ROUTE, while AUTH was a wash and OUTBOX was cheaper on 5m). Every other role: `auto`, nothing exported, so Claude Code picks (1h for the main conversation on a subscription within its plan usage; 5m on an API key, Bedrock, Vertex or Foundry, or past the plan's usage limit; subagents 5m). A lane's TTL is fixed when it starts, so a worker that opens its first call mid-run gets 1h from its next reopen on | `desks`, `worker`, or one desk's own key (`auth`, `route`, `decide`, `outbox`, `inbox`, beats `desks`) set `5m` or `1h`, and every Claude launch, desk start and reopen puts it in `CLAUDE_CODE_PROMPT_CACHE_TTL` (Claude Code 2.1.242+), both in the lane's `--settings` env (which beats the shell's) and in the launch env. A goal file's `cacheTtl` beats the file for that lane, `fleet launch --cache-ttl 5m|1h|auto` beats both and is kept for a reopen, and `--env CLAUDE_CODE_PROMPT_CACHE_TTL=...` beats all of them. Other CLIs have no such knob: the launch prints a note and sets nothing. With `CLAUDE_CODE_USE_BEDROCK` set (in the launcher's env or a `--env` line), `auto` picks for Claude instead: `1h` for a standing desk, exported, since it wakes every 5-60 min, so a 5m cache would be gone by each wake and 1h's higher write cost pays back, and `5m` for a worker, Claude's own Bedrock default, so nothing is exported for it; `fleet roles show` (CACHE `1h (auto)` plus a `cache auto:` line) and `fleet roles get cache ROLE --source` say which value it picked and why (Q849). A cache that lapses before the next turn makes that turn write the whole context again at the cache-write rate, so `fleet roles show`, `fleet roles check` (exit stays 0) and `fleet tick` (once a day per desk) warn when a Claude desk's `cron:D` wake is longer than its cache TTL, reading `auto` the way Claude does (5m with `ANTHROPIC_API_KEY`, Vertex, Foundry or `FORCE_PROMPT_CACHING_5M`, the kit's pick on Bedrock, else 1h). A desk woken less often than its TTL pays a full rewrite per wake, so a wake longer than 1h warns even on 1h (#850) | `lib/fleet_roles.py`, `bin/fleet` (launch), `lib/fleet_tick_hooks.py` |
| `compact` | `200000` tokens for Claude (#1099), `175000` for every other CLI (#700; your own codex limit ranks above `[compact]`, and your own Claude window counts when roles.toml has none) | `[compact] threshold` sets the token count every lane and desk compacts its context at, and `[compact.CLI] threshold` overrides it for one CLI. An integer of at least 10000; Claude needs at least 67000. No kit-launched lane is told to compact later than 200000 (#700), but a standing desk can have a number of its own here (`route = 250000`, #1230, below): a threshold above it is used as 200000 with a warning from the reader, and each CLI's own setting, `--env` value or stored launch env can only go lower. Every CLI checks its limit between model steps, so a lane goes past its number by up to one step: real Claude lanes at 200000 compacted at 210,700 to 212,300 tokens, and at 175000 at 188,500 to 190,200. The 175000 of the other CLIs leaves room for that. Set `[compact.claude] threshold = 175000` if a Claude lane has to stay under 200000. Claude Code reads `CLAUDE_CODE_AUTO_COMPACT_WINDOW` as a context window and compacts 33000 tokens under it (its `/context` shows an `Autocompact buffer` of 33k at every window, Claude Code 2.1.345), so every Claude launch, desk start and reopen exports the threshold plus 33000 (`fleet roles claude-window`; 233000 for the default 200000) and the lane compacts at the threshold (#603). Claude raises a window under 100000 to 100000, hence the 67000 floor. It also caps the window at the model's real context window, so on a model whose window is under threshold plus 33000 the threshold can't be reached: the lane compacts at that model's window minus 33000, and the roles check can't tell you, since it doesn't know the model's window. `--env CLAUDE_CODE_AUTO_COMPACT_WINDOW=N` beats it for one launch and is a raw window: that lane compacts at N minus 33000, with N at most 233000 (a larger N becomes 233000 with a warning, #700; a `k` or `M` shorthand such as `500k` is read the same way, and a value the kit can't read becomes the roles window, #704). Claude Code writes a settings file's `env` over the shell's, so a `~/.claude/settings.json` or `.claude/settings*.json` that set the window, `DISABLE_AUTO_COMPACT` or `DISABLE_COMPACT`, or `autoCompactEnabled: false`, could lift the cap. So every Claude lane and desk (tmux and ACP) runs with its own `--settings` file, `$FLEET_STATE/launch/<name>.settings.json`: the role's settings plus `env` with the window and both switches `"0"`, and `autoCompactEnabled: true`. `--settings` ranks above the user, project and local files, which are not touched. Only managed settings rank above it: when `managed-settings.json` or a `managed-settings.d/*.json` drop-in under `/Library/Application Support/ClaudeCode` or `/etc/claude-code` would lift the cap, the launch is refused, naming the file (an MDM profile, registry or server-managed policy is not read). A true `DISABLE_AUTO_COMPACT` or `DISABLE_COMPACT` from `--env`, a reopen's stored env or the prelaunch hook is refused, and an inherited one is unset in the lane (#704). `fleet roles get compact threshold --cli C --source --why` shows the effective value (#571) | `lib/fleet_roles.py`, `bin/fleet` (launch) |
| `compact_loop` | `3` compactions | `[compact_loop] limit`: that many compactions in a row with no progress stop the lane's goal loop where the kit can and tell ROUTE and DECIDE (#975, [Compaction loop](#compaction-loop)). A whole number from 2, or `0` for off |
| `compact_loop repeats` | `4` calls | `[compact_loop] repeats`: the same tool call with the same result that many times in a row, with no file changed, tells ROUTE and DECIDE; the lane is never stopped (#982, below). At least 3; `0` turns it off |
| `idle_compact` | none: nothing is compacted for being idle | `[idle_compact]` with a role key (`worker` for every lane, or a desk): a duration from `5m` to `55m`, or `"off"`. `50m` is a good one; a longer time is refused, since a compact after the prompt cache is gone costs more than it saves. A session of that role idle that long is compacted once, when nothing could be lost ([Idle compaction](#idle-compaction), #1062). There is no `default` key: each role is named |
| `idle_compact_min_context` | `100000` tokens | `[idle_compact_min_context]` with a role key or `default`: a session with a smaller context is left alone. At least 10000 |
| `keep_warm` | none: no cache is kept warm | `[keep_warm]` with a role key (a desk, or `worker` for every lane): a duration from `5m` to `55m`, or `"off"`. `50m` is a good one. A Claude session of that role idle that long gets its prompt cache read once, by a throwaway copy ([Keep warm](#keep-warm), #1076). There is no `default` key: each role is named |
| `keep_warm_turns` | `6` for a desk, `3` for lanes | `[keep_warm_turns]` with a role key or `default`: how many of those in a row, 1 to 24, until the session works again. A bad number switches the role's keep-warm off |
| `secret_env` | none: a session gets every variable your shell exports | `[secret_env]` with `files`, `names`, `keep` and `mode`: the variables a session starts without ([Sessions without your secret keys](#sessions-without-your-secret-keys), #1209). Read at each start | `lib/fleet_secret_env.py` |
| `secret_env_give` | none | `[secret_env_give]` with a role key, `default` or a folder in quotes: a list of names those sessions get all the same (#1209) | `lib/fleet_secret_env.py` |
| `mcp_deny` | none: every MCP server the box configures | `[mcp_deny]` with a role key or `default`: a list of MCP server names (as Claude Code names them, such as `"oss-search"`) left out of that role's lanes. On Claude they go in the lane's `--settings` as `deniedMcpServers` (#920); a Codex or OpenCode worker starts with them switched off (#1135), and there `plugin:NAME:SERVER` also means `SERVER`. Kiro and agy lanes and the desks on the other CLIs don't read it. `fleet roles mcp-deny ROLE` prints the list. The fleet's own server (`fleet`, `plugin:fleet:fleet`) can't be listed: `fleet roles check` names the line and the launch ignores it | `lib/fleet_roles.py`, `bin/fleet` |
| `keep_tools` | none: the kit's own trim of each Claude desk | `[keep_tools]` with a desk key (`route`, `decide`, `auth`, `outbox`, `inbox`) or `default`: a list of what to leave on for that desk, from `Workflow`, `ScheduleWakeup`, `ListAgents`, `Agent`, `advisor` and `skills` (the full skills listing), such as `outbox = ["Agent"]` (#920). Read at each start: run `fleet desks restart <DESK>` after a change. `fleet roles keep-tools ROLE` prints the list. A launch with `--env CLAUDE_CODE_DISABLE_ADVISOR_TOOL=0` or `--env SLASH_COMMAND_TOOL_CHAR_BUDGET=<chars>` wins too, and lasts across a reopen. A worker uses `keepTools` in its goal file instead | `lib/fleet_roles.py`, `bin/fleet` |

Pass `--cli`, `--model` or `--effort` to override the file for a launch. For Codex desks with OUTBOX on Claude, set `[cli] desks = "codex"` and `outbox = "claude"` and run `fleet desks up` once (#676); with `--cli`, which beats the file for every desk, it is still two runs: `fleet desks up --cli codex --only ROUTE,DECIDE,AUTH,INBOX`, then `fleet desks up --cli claude --only OUTBOX`. A desk resume uses its saved CLI and reports a conflicting `--cli` before starting desks. A lane or desk keeps its CLI and effort when it reopens or restarts. Models picked by a flag or `roles.toml` stay with the lane. Claude lanes whose model comes from the kit or cost mode follow the active cost mode on reopen. Edits to model, CLI and effort defaults in `roles.toml` apply to new launches. Pre-#418 rows resolve models using their original restart rules.

**One standing desk's own compaction limit** (#1230). ROUTE or DECIDE can keep a longer context than the rest of the fleet: give the desk its own number in `[compact]`, and nothing else moves.

```toml
# ~/.config/fleet/roles.toml
[compact]
route = 250000     # also decide, auth, outbox, inbox
decide = 250000
```

- The number is whole tokens from 67000 to 267000, on whatever CLI the desk runs, and it beats `[compact.CLI]`, `[compact] threshold` and your own Codex limit. It is the only thing that goes above the 200000 cap. Its top is where Claude's own 33000 buffer was last measured (a window of 300000).
- Only a desk under its own name gets it. A worker lane's name or `worker` there is an error in `fleet roles check`. A lane started with a desk's role but another name, and a desk renamed with `FLEET_ROUTE` or `FLEET_DECIDE`, keep the normal limit. An `--env` value, or your own lower OpenCode or Kiro limit, can only make the desk compact earlier (an OpenCode limit of exactly `175000` or `200000` counts as the installer's, which wrote those numbers, and does not lower the desk), and a `claude` the desk starts in its own shell stays under the 200000 cap (not with both background settings off: that shell file is not loaded then). An `agy` or `opencode` started by hand inside a desk on that same CLI does take the desk's number over, as it takes the kit's number today.
- A desk whose model can't hold the number starts on the normal limit, with one `fleet compact: this desk's own limit of ...` line. That is a Claude model with a 200000 window, a Codex model where 90% of the window is less (most have 272000, so 244800, and the kit takes that for a window it can't read), a Kiro model where 80% is less, and a local model, which has a limit of its own. The kit does not know the windows of agy and OpenCode models: a smaller one compacts earlier by itself there.
- `fleet roles show` prints each such desk's number, the number its last start really got, and why when they differ. On Claude the info pane's `context` piece measures such a desk against that number (`240k of 250k (96%)`); every other lane keeps the share of a 200000 window, or 1000000 for a model name with `[1m]`.
- A running desk takes a new number at its next start: `fleet desks restart ROUTE`.
- The cost: every step reads the whole context again, so a desk at 250000 reads up to 50000 more tokens per step than one at 200000, most of them from the prompt cache. The gain: fewer compactions, so fewer summaries and less lost on the way.
- A kit older than this one refuses the keys: `fleet roles check` fails, and its `fleet update` warns and leaves out the tmux key settings (`tmux_prefix2`, `tmux_ctrl_z`). So update first and add the lines after, and take the lines out before you go back to an older kit.

**Codex compaction** (#571, #700). Every Codex lane and desk the kit starts (`fleet launch`, `fleet desks up`, `fleet reopen`, `fleet move`) compacts when its whole context reaches its limit: the first of these that sets one, then capped at 200000: `[compact.codex] threshold` in roles.toml; your own codex config, `model_auto_compact_token_limit` in the selected profile file (`<codex home>/fleet-<role>.config.toml`), `<codex home>/config.toml` or `/etc/codex/config.toml`; `[compact] threshold`; else 175000 tokens. In tmux the kit always passes the result as `-c model_auto_compact_token_limit=N -c model_auto_compact_token_limit_scope="total"`; with `--transport acp` the same two keys go in `CODEX_CONFIG`. So your own limit under the cap comes back as the same number (the launch log says `fleet compact: codex limit N from your codex config FILE`), a limit above it runs as 200000 with a `fleet compact: WARNING` line, and a trusted project `.codex/config.toml`, which the kit does not read, can't lift it either, since `-c` ranks above it. The scope is always `total`: a `body_after_prefix` scope counts only the tokens after the first prompt, which would let the whole context pass the cap. Over ACP a `--env CODEX_CONFIG` used to be overwritten by the kit's without a word; it is now merged over the kit's, its limit capped the same way, with a `fleet compact: --env CODEX_CONFIG merged` line, and a value that is not a JSON object is refused (#704). The tmux codex CLI does not read `CODEX_CONFIG`. Codex compares the context with the limit before and after each model step, so one step's tool output can carry it past the limit; 175000 leaves room under 200000 for that (codex already cuts each tool output to the model's truncation policy, `tool_output_token_limit`). Nothing is written to `~/.codex/config.toml`. Codex uses the smaller of the limit and 90% of the model's context window. A reopen takes the current values. `python3 lib/fleet_compact_codex.py threshold --codex-home H --profile fleet-<role> --source` prints the limit a Codex start would use and where it came from.

For Kiro and agy in tmux, the kit accepts `low`, `medium`, `high`, `xhigh` and `max`. Run `fleet roles get effort worker --cli kiro --source --why` to see the effective value and its source. OpenCode has no launch effort option in this kit. Kiro's v3 ACP engine and agy's ACP command have no supported launch effort option.

`wake` and `register_renew` run when `fleet tick` runs (ROUTE does, every few turns, by its role file) and, on a 1.x kit, on the schedule's `tick-hooks` job (`fleet tick --hooks-only` every 2 minutes, [Timer jobs](#timer-jobs-fleet-schedule)), so they go on while ROUTE is quiet (#787): a `cron:30m` wake fires at most 2 minutes after 30 minutes. The two share `wake.json` and one lock, so a desk gets one wake per interval whichever runs first. `fleet tick --no-hooks` skips both.

INBOX's `cron:D` runs on a fixed clock once a source is switched on, so messages from other desks don't push its next check back. The first run in each D slot polls the sources itself (`fleet inbox poll --json --no-mark`: read-only, no model, no tokens). INBOX is woken only for an item that is new, for a check that could not read every source, and for a full poll about every 30 minutes (every D when D is longer). A wake that comes due while its turn is open waits for the end of the turn; the `tick-hooks` job looks for that every 2 seconds for up to 90 seconds a run. ROUTE's own `fleet tick` leaves the check to that job while it runs, so a slow source never holds ROUTE's turn; with no job running, a tick checks. With no source on, INBOX keeps the idle rule of the other desks (#819).

When a desk's `cron:` wake has not fired for 4 intervals (counted from its last wake, or its launch when that is newer), every tick prints `WARN wake NAME: cron:15m is overdue, ...` with the reason until one fires (#401); the `tick-hooks` job, whose output nobody reads, also sends that line to ROUTE once until a wake fires (#787).

LAST-ACTIVE in `fleet tick`, which `wake`, `idle_park`, `fleet cleanup` and `fleet night` all read, is the lane's own (#401): now while a turn runs, else the newest of its launch and its CLI's session record (Claude's session status and subagent transcripts, the Codex rollout, the OpenCode server, the Kiro session, the agy transcript, an ACP lane's host status). tmux has one activity time for all panes of a window, so it is used only when those records can't say whether a turn runs; the lane then looks active rather than idle.

`fleet roles show [--json]` prints the resolved settings per role and model and effort defaults per CLI. It flags a desk 1.0 retired that the `desks` line still names; `fleet update` takes those out once, and INBOX goes in for WATCH or LISTEN so the same desks start (#620). `fleet roles check` warns for a retired desk in the `desks` or `night_desks` line, naming who does its work now, and the file stays valid; the update takes them out of `night_desks` too, with no INBOX put in (#587). `fleet roles get SETTING [ROLE] [--cli C] [--source] [--why]` reads one setting, with its source and reason on request, and `fleet roles check` (or `fleet doctor roles`, which also prints the table) validates the file and fails (exit 1) with one `roles.toml:LINE: key KEY: why` line per bad key on a typo, an unknown key, a bad duration, `idle_park` for ROUTE, DECIDE or a worker, `expiry` for a desk other than AUTH, a `desks` list without ROUTE and DECIDE, or a `[compact]` threshold that is not an integer of at least 10000 (Claude: 67000, so its exported window reaches Claude's own 100000 minimum). `fleet doctor install` lists it as one item (`invalid` is a finding). A launch, `fleet desks up` or tick that finds a bad key ignores that key alone and warns once on stderr, naming each bad key with its line; every valid setting in the file still applies (#676). A bad or unknown table header drops the keys under it, `[register_renew]` without both `every` and `run` drops the table, and a file that can't be read (not UTF-8) gives the kit defaults. `fleet update` still refuses to run until the file is clean. The parser is a small TOML subset (tables, strings, integers, booleans, one-line string lists, comments) that runs on python 3.9+ without `tomllib`.

### Sessions without your secret keys

If your shell files export API keys, every session you start holds all of them, and so does every shell it opens. With this in roles.toml a session starts without them, and a job gets only the ones it names (#1209):

```toml
[secret_env]
files = ["~/.config/acme/keys.sh"]     # every variable this file exports counts, one you add later too, and those of a file it loads
names = ["ACME_API_KEY"]               # more names
keep = ["ACME_WORD_LIST"]              # exported there, but not secret

[secret_env_give]
auth = ["ACME_LOGIN_SEED"]             # a role, or default
"~/work/shop" = ["ACME_API_KEY"]       # every session started in or under this folder
```

- **What it covers:** lanes, desks and probes on all five CLIs, in tmux and over ACP, and the shells they open later: `zsh -c`, `zsh -lc`, `bash -lc`, an interactive zsh, Claude's and Codex's shell snapshot, a tmux server of the lane's own. Your startup files still run there; the held-back names are taken out again after them. The kit's own background watchers start without them too.
- **Give a job a key:** `fleet launch --key ACME_API_KEY ...` (repeatable). It adds to what the role and the folder give. Only the name is stored, so a reopen, a resume, a desk restart and a move to another CLI give the same one again; `--key none` forgets the stored names. `fleet reopen NAME --key ACME_API_KEY` adds one to a stopped or parked lane.
- **Where the value comes from:** the lane asks your own login shell for it when it starts, so your shell files must set it. It goes over a pipe and is in no launch file, log, roster row or command line. `--env` refuses one of these names, because `--env` values are stored. A server in `mcp.json` that uses `${ACME_API_KEY}` gets it when the server starts, if the lane was given that key; the launch says so when it was not. Use it under `env`: in `args` it would be on the server's own command line, and in `command` it is refused. A Kiro lane gets no `mcp.json` servers, with or without this. Codex keeps its shell's variables in a file (`shell_snapshots`), so that is off for a Codex lane that was given a key.
- **Sources that name a token:** a source, calendar or PR host set up with `env:NAME` needs that name under `[secret_env_give]` for the role that reads it, for example `inbox = ["ADO_PAT"]`.
- **See it:** `fleet ls` and the launch line show `keys=NAME,...` for a lane that got some. `fleet keys` lists the names a session has and the ones held back. A misspelled name, or one your shell does not set, is said in one line at launch.
- **When a tool misses one:** `fleet keys need NAME...` prints one line per missing key and exits 1, for a script to call first. A Claude lane also gets that line when a command's output names a held-back key. `fleet keys ask NAME --why TEXT` asks ROUTE.
- **Turn it off:** `mode = "off"` under `[secret_env]`, or no table. A mistake in either table stops a start with the line to fix, so a typo never hands every key out. A keys file that runs `eval`, or loads a file the kit can't find, is said at launch: put the names that come from there in `names`. A file that can't be read (locked, say) counts with the names it had last time.
- **Your own terminal keeps every key,** and so does a pane you open on the fleet's tmux server.

This makes a leak less likely. It is not a wall: a session runs as you, so it can still read the file the keys come from. Some setups of your own keep the keys in without you noticing: an interactive bash (`bash -i`, and with bash as your shell a pane on a tmux server of the lane's own), a `~/.bash_profile` that sets `BASH_ENV`, a variable your files make read-only in bash (or in a zsh with `posix_builtins` on), and a `.zshenv` that runs `emulate sh`. A command that starts with a fresh environment, or loads your keys file again, isn't covered either. For an interactive bash, end both your `~/.bashrc` and your `~/.bash_profile` with `for k in $FLEET_SECRET_DROP; do unset "$k"; done`. An MCP server or CLI setup of yours that reads a key from the environment needs it named too.

### Claude account dialog

When the Claude login changes, sessions started under the old account stop at "This session belongs to another account", running or on their next resume (#374). With one line at the top of roles.toml the kit gets them past it with no human step:

```toml
account_dialog = "copy"   # off (default) | fresh | copy | continue
```

- **Copy is the default between two personal gmail accounts, and never otherwise.** Whatever the mode (`fresh`, `copy` or `continue`), a session started under one vaulted personal gmail account (`gmail.com` or `googlemail.com`) with another one signed in gets "Copy to <account> and continue". On any other pair (a work account, say) the kit never picks Copy: `copy` does what `fresh` does. The kit reads each vaulted account's `emailAddress` only to tell whether it is a personal gmail address, and prints no address. A `fleet account-dialog answer NAME --mode continue` or `--mode fresh` typed by hand is kept as asked; `--mode copy` follows the same gmail rule.
- `copy` picks Claude's "Copy to <account> and continue" (between two personal gmail accounts), never sets "don't ask again", and moves the lane's roster row (plus `launch/<name>.launch.json` and any `resume` command) to the new copied session id so `fleet tick`, `goal-rearm`, `fleet park` and `fleet reopen` follow the copied session. Where Copy is not offered it does what `fresh` does.
- `continue` picks Claude's own "Continue, and don't ask again for A → B" where the dialog offers it. The session id stays the same. Claude saves the approval for that direction and, as its confirm screen says, shares the session's history with the signed-in account. Where Continue is not offered it does what `fresh` does.
- `fresh` writes a new handoff, picks "Exit Claude Code" and starts the lane fresh from it (`fleet reopen --fresh`). An active goal is set again, a desk goes back to its own window. The new session runs under the other account, so its handoff (`fleet handoff NAME --pointers`) holds only the goal file and inbox pointers, with no text from the old session (#792). Every other fresh start of a lane whose session ran under another account than the signed-in one does the same: `fleet reopen --fresh`, the cost mode's fresh reopen, `fleet handoff` and `fleet restore` (#799). Exit ends the session's background commands, so while one runs (a Monitor doesn't count) the watcher and the rollover leave the lane at the dialog, for at most 30 minutes (`FLEET_ROLLOVER_MOVE`). Past that the lane goes on, and the new session's first message names the command that was ended; when the fresh start fails, the message about that names it. A transcript that can't be read holds nothing. An `answer --mode` typed by hand doesn't wait (#1124).
- Only between your own accounts: the account that started the session and the one signed in now must both be in the macsub vault (`$MACSUB_HOME`, default `~/.macsub`). The kit reads only the account and organization ids there. Without macsub, or with an account it does not know, no key is sent and AUTH gets one ask.
- What drives it: a small watcher process (no model) in the `<fleet session>-bg` tmux session reads every live Claude lane's pane each 10 seconds (`FLEET_ACCOUNT_DIALOG_POLL`), AUTH, ROUTE and DECIDE first. `fleet launch`, `fleet desks up` and `fleet tick` start it when it is not running, and it ends once the setting has been off for 5 seconds, so a roles.toml that is empty for a moment while it is saved does not end it (#403). A roles.toml that fails its check does not end it: it presses nothing until the file is fixed. If the process dies its window starts it again. If the window is gone too, the fleet's mesh servers start it (#408): each desk and lane runs one, and about once a minute (`FLEET_WATCHER_CHECK`, seconds, 0 is never) one of them looks, so it is back within about two minutes with no tick. With `account_dialog` and `limit_resume` both off nothing is started; `resume_dialog` never starts the watcher by itself, it only rides along (#784). A mesh server that was already running when the kit was updated does this only after its lane's next fleet tool call, which is when it loads the new code. A resume's launch proof also presses Continue or Copy itself.
- A login that changes in the middle of a turn shows no dialog at first: Claude ends the turn with "nothing was sent" and asks only once a message comes. The watcher reads that state from the transcript's last row, not from the screen, makes the same account check, sends one message and then answers the dialog that opens. The message tells the lane to check the real state (git remote, sent log, its goal file) before it repeats a push or a send. One message per stop: no effect within 30 seconds (`FLEET_ACCOUNT_DIALOG_WOKE`), or a third message refused again, goes to AUTH. Nothing is typed over unsent text; AUTH hears once that the box is in the way, and the lane goes on when it is empty. DECIDE's pane never gets typed text: its `StopFailure` hook (`lib/fleet_stopped.py`) waits for the watcher's signal and starts the turn. A DECIDE session started before this version, or stopped while the setting was off, has no waiting hook: send it a message.
- A small pane (a desk's) is grown while its dialog is answered, then the window gets its layout back; the keyboard focus does not move.
- A Copy pressed by hand: with the mode `copy` and no dialog on screen, the watcher adopts the new session the pane's own Claude runs. Only that Claude counts, never a Claude it started (a headless `claude -p` from a lane's Bash tool registers a session too, with no transcript), and only a session that already has a transcript. A roster id with no transcript while the pane's Claude runs one that has one is moved back to it. When the accounts are not allowed, nothing is adopted and AUTH gets no ask (there is no dialog to answer): one log line, and `fleet tick`'s `WARN session changed` shows the mismatch (#877).
- A key goes out only after the same dialog was read again. Three failed tries on a session, then one ask to AUTH. Each answer is one line in `$FLEET_STATE/log/fleet.log`.

The watcher needs no Claude session awake: it is a plain process, so it also answers when every lane and desk stops at once, one lane at a time.

What was tried on real Claude Code (2.1.337, macOS, fake logins and a fake API, a login change in the middle of a turn, a few runs): the one message, Continue on a goal lane and on DECIDE through its hook, and Exit plus a fresh start with the goal set again. On 2.1.347 (Linux container, fake logins and a fake API, the watcher with `account_dialog = "copy"` and nobody at the keys): Copy between two gmail accounts on an idle lane, on a resume and after a login change in the middle of a turn; `fresh` and never Copy for a gmail and a work account, and with `continue` Claude's second screen too; no key and one AUTH ask for an account that is not in the vault. Not proven live yet: two real accounts and growing a small pane; for those the tests use a stand-in that draws the same screens. Try it on one throwaway lane with `fleet account-dialog answer NAME --mode continue` before you turn the setting on.

`fleet account-dialog status` shows the setting, the watcher and the failed tries. `fleet account-dialog check NAME` (or `--all`) is a dry run: what the dialog offers (`dialog stopped: ...` is a refused turn that still needs a message), whether the accounts are allowed and whether a goal would be set again. The fresh start skips the reopen spend guard, since the lane was already running. `fleet account-dialog answer NAME --mode copy|continue|fresh` does one lane once, also with the setting off (you or AUTH, never ROUTE); `fleet account-dialog answer --all [--mode copy|continue|fresh]` runs over every live Claude lane, desks first (`env -u FLEET_ROLE -u FLEET_NAME fleet account-dialog answer --all --mode copy` from an account-swap tool such as `macsub`).

`fleet watchers status` shows the account-dialog and desk-layout watchers: each one's pid and whether its env is clean or carries a static credential such as `CLAUDE_CODE_OAUTH_TOKEN` (the name only). A watcher keeps the env the tmux server had when it started, so after clearing a credential from the server env, `fleet watchers restart` replaces both with fresh ones (`--dry-run` first to see the plan; `account-dialog` or `desk-layout` for one). Like `fleet info-pane --restart` it respawns only the watcher's own pane or pid, never the tmux server, a desk or a lane (#923).

### Claude account rollover

The Claude login is one per machine, so when the account the fleet runs on nears its limit every lane and desk is about to stop at once (#862). With two lines at the top of roles.toml the kit moves the whole fleet to the next account first, in order:

```toml
account_rollover = "on"     # off (default) | dry-run | on
account_rollover_at = 98    # percent of the active account's weekly or 5-hour limit (50 to 100)
```

- Reading: `macsub usage --json` (at most every 5 minutes; `FLEET_MACSUB` names another binary). The active account's share is the larger of its weekly and its 5-hour session percent. A reading older than 15 minutes (`FLEET_ROLLOVER_STALE`), one from before the last rollover, or one inside 30 minutes of it (`FLEET_ROLLOVER_DWELL`) does nothing. E-mail addresses are never kept or printed.
- Target: another vaulted account under the threshold with at least 10% of its week left; of those the one whose week resets soonest, then the one with the most left. The kit names it; it never runs `macsub swap --best`, whose rule keeps an account near its reset. No account with headroom: ROUTE hears once, nothing is swapped.
- Needs: macsub, and `account_dialog` not off ([above](#claude-account-dialog)), since every session meets Claude's account dialog after the swap. Without it ROUTE hears once and nothing starts.
- Drain: the swap waits for a moment when no live Claude lane or desk has an open turn, so no turn is cut. It waits at most 10 minutes (`FLEET_ROLLOVER_DRAIN`) and not past 99.5%; then it swaps anyway, and the account dialog's "nothing was sent" path takes any lane caught in a turn (named in the log). The drain reads the usage afresh each step: if the login has moved to the target by other means meanwhile, the kit skips its own swap and moves the lanes; if it moved to a third account, the rollover stops and ROUTE hears why.
- Swap: `macsub refresh TARGET` first; a token that will not refresh goes to AUTH (`fleet auth ask`) and nothing is swapped. Then `macsub swap TARGET`, with a timeout and the browser port pointed at nothing, so macsub's auto-login can never drive your browser. A new reading must show the target active.
- Move, in order: idle workers, busy workers each at its next idle point, the other desks, ROUTE, then DECIDE last. A group starts once the one before it is through; a lane whose dialog waits for a background command holds back only itself (#1124). Until the rollover reaches a lane, the account-dialog watcher leaves that lane's dialog alone; then the rollover answers it with your `account_dialog` mode (Copy between two personal gmail accounts forks the session into a new id the roster follows; Continue keeps the id; Fresh restarts a goal lane with its /goal again). A lane with no dialog yet is released and moves on its next turn. After 30 minutes (`FLEET_ROLLOVER_MOVE`) every hold is lifted. One summary goes to ROUTE.
- `dry-run`: on a trigger, ROUTE gets the plan once (target and lane order) and nothing is swapped or pressed.
- Changing to `dry-run` or `off` during a rollover ends it; a login already swapped stays swapped.
- An account macsub can't read live (`macsub usage --json` then exits 2 and still lists every account) is never a target and never counts as empty or full, and neither is one whose numbers are missing or old. With no numbers for the active account, nothing starts, and a drain already running waits for them (up to its bound) instead of swapping. A passing read failure is read again on the next run. When its sign-in expired, or its token does not refresh, AUTH is asked once, and again only after that account has worked in between (`dry-run` asks nothing). `status`, `plan` and the tick say why.
- Runs on `fleet tick` and the schedule's tick-hooks job, one step per run, under the hooks lock. State and the per-lane log (`lanes.jsonl`, one row per lane: group and result) are in `$FLEET_STATE/account-rollover/`.
- `fleet account-rollover plan [--at N] [--usage-file F] [--json]` is the dry run by hand: the reading, the target, the checks and the numbered lane order; it swaps, presses and messages nothing (it only refreshes the usage cache). `--at` shows the plan below the real threshold. `fleet account-rollover status` shows the phase and the holds; `fleet account-rollover run --once` does one step (you or ROUTE).
- macsub's own watcher (`macsub watch status`) can swap the login at its own point, often before 98%, with no drain or order. The plan prints a `WARN` while it is on, unless macsub says it leaves working accounts to the fleet (`macsub watch status --json` with `leaveVia` `fleet`); with macsub 0.8.0+, `macsub watch start --leave-via fleet` hands the timing to the fleet (macsub still swaps an account already at the wall); with an older macsub, `macsub watch stop` does. Turn `account_rollover` on first: with it off, nothing leaves the account before the wall.

Not proven live yet: a real swap under running lanes. The tests use a fake macsub and stand-in lanes.

### Claude resume-size dialog

Claude Code can stop a resumed session, or an old idle one a message was typed into, at a dialog that reads "This session is ... old and ...k tokens. Resuming the full session uses a lot of your usage limits. Resuming from a summary uses less." with the options "Resume from summary (instant, recommended)", "Resume full session as-is" and "Don't ask again" (#784). A lane or desk left there takes no input, and before this fix `fleet desks restart` still said done with `ROLE-CURRENT ok`. No Claude setting or environment variable is known to turn it off, so the kit answers it. It always picks **Resume full session as-is**: a lane's work lives in its full context, and the summary would drop it. It never picks the summary and never "Don't ask again", since that would change your Claude settings.

```toml
resume_dialog = "off"   # full (default) | off
```

- Where it is answered: a resume's launch proof (`fleet reopen`, `fleet restore`, `fleet desks up --resume`, `fleet desks restart`, a message that reopens a parked lane) picks it before it counts the lane as up; a message the kit types into an idle Claude lane starts a short detached follow-up that watches the pane for 3 seconds (`FLEET_RESUME_DIALOG_AFTER`) and picks it if the message brought it up; while the account-dialog watcher runs for `account_dialog` or `limit_resume`, its `resume-dialog` rider picks it in any live lane within a poll (a line you typed, say), but it never starts that watcher by itself; `fleet desks restart` looks once more after the relaunch and after its `ROLE-CURRENT` check.
- How it picks: whole option rows only (a quote of the text in a turn is not the dialog), with the pane lock and the human-typing check the other dialog answers use; arrow keys to the full row, Enter only after two identical reads with the cursor there, never a digit; no cursor on the options means no key.
- `off`: nothing is pressed. `fleet tick` prints a `WARN NAME: pane %N sits on Claude's resume-size dialog` line for each pane on it (with the setting on too, while it is there), a launch proof stops with a message to pick 2, and `fleet desks restart` FAILS (`ROLE-CURRENT FAIL`) instead of saying done.
- By hand: `fleet resume-dialog status`, `fleet resume-dialog shows NAME` (exit 0 when it is up), `fleet resume-dialog answer NAME`.

### Idle compaction

A desk or lane that sits idle with a large context pays for all of it again at its next wake once the cache has expired. Off by default; name each role to switch it on (#1062):

```toml
[idle_compact]
worker = "50m"            # every lane; a role not named here is never touched

[idle_compact_min_context]
default = 100000          # smaller contexts are left alone
```

**Which time:** 50 minutes with at least 100,000 tokens did best in a replay of real lanes. Earlier compacts many lanes that would have come back by themselves. Later is too late: Claude's prompt cache lasts an hour at best, and once it is gone the compact has to read the whole context at full price. So a time over `55m` is refused, and a session whose last model call is an hour old is left alone. All of this holds for a one-hour cache; on a five-minute one (`[cache]`) the cache is always gone by then, so leave the setting off.

**Not recommended for desks.** In the same replay, keeping a desk's cache warm saved about twice what compacting it did, and DECIDE's summaries lost about a quarter of the standing instructions typed to it. A desk can still be named, under the same rules.

The schedule's `idle-compact` job then types `/compact` into one session at a time (OpenCode gets a request on its own server, nothing typed), once per idle spell. A try that fails uses the spell up too; only new work allows another. `fleet idle-compact --dry-run [--json]` lists every session as `COMPACT NAME`, or `skip NAME` with the reason, and types nothing.

Every rule must hold, and all are asked again right before the paste and right before Enter:

- idle for the set time by its transcript and by its CLI's own turn state; no open turn, question, permission prompt, side run, browser job or push, and on Claude no background command or Monitor. Not seen: a background terminal of another CLI, and a Claude background subagent that has written nothing for the whole idle time. A compact stops neither; a subagent's result still comes in after it
- an empty input box, nobody at the pane, no unread message, no goal waiting to be typed back
- not paused, parked, held, moving or in the middle of another fleet command; no outbox send, sign-in, update, tmux restart or `fleet restart --all` under way anywhere in the fleet
- context at or over the minimum, and no compact since its last work
- its state is saved: its goal file, or a `handoff/NAME.md` it wrote itself (not the excerpt `fleet handoff` makes), is newer than its last work, or `fleet-goal wait` passed on the goal file after it. DECIDE's goal file is written by other processes too, so DECIDE needs a desk command that wrote (`answer`, `add`, `take`) and said `OK`, after the last thing that came in; no handoff counts for it. DECIDE on a CLI other than Claude is skipped, since only Claude Code runs the steer that tells its summary what to keep
- nothing that lives only in the conversation, since its last compact: an id (`Q12`, `#77`) or a name with two or more hyphens in its last inbox read, or in a message that came in by itself (Claude's own channel, a prompt on OpenCode), which it never named afterwards, a standing instruction a person typed ("always", "never", "from now on" and the like), or a last text that ends in a question. These are word matches, so an item with no id, or a rule in other words, is not seen. Only Claude says who typed a prompt; on the other CLIs every prompt that is not the kit's counts as a person's. The text a lane was launched with is no such instruction

If something changes after the paste, or the last look fails, Enter is not sent and only the kit's own `/compact` is taken out of the box; the next run does that for one that was killed. An OpenCode prompt that lands in the instant before the request is cut off by the compact, so it is sent once more after it. While the compact runs, the goal re-arm waits, and a park or a move refuses with `has a lifecycle command in progress`: run it again a minute later. The compaction loop check and `fleet tick`'s idle time leave these compacts out. The context at the first model call after each one goes to `$FLEET_STATE/log/fleet.log` (`came back at N tokens`), so you can see what it really saved, unless the session compacted again before the next run.

Tried on real sessions of Claude, Codex, agy and OpenCode v1: each kept its goal and what it knew. **Not tried on a real session:** Kiro (its records come from the park compact's own tests) and OpenCode v2 (tests only).

### Keep warm

Claude's prompt cache holds a conversation for about an hour. A desk that wakes after a longer quiet spell writes its whole context again, which costs about 40 times what reading it from the cache does. Keep-warm reads the cache once more before the hour is over, so that the next turn finds it. Off by default; name each role to switch it on (#1076):

```toml
[keep_warm]
decide = "50m"           # a role not named here is never touched
route = "50m"

[keep_warm_turns]
decide = 6               # at most this many in a row; the kit's default is 6 for a desk and 3 for lanes
```

**Nothing is typed into the session.** A ping is a throwaway copy of it: Claude in print mode, started from the live session's own flags, that reads the same conversation, is asked for the word "ok" and leaves no session behind. The live window, transcript, inbox, goal and idle clocks see nothing of it, so parking and RECHECKs come at the same time as without it. The copy cannot act: every tool needs a permission that it always gets refused (Bash in a sandbox too), its hooks and MCP servers are off, it takes no messages from other sessions (for its three seconds Claude lists it as one, under a name made from the folder), it has one turn, and nothing in its environment says which lane it copies. One runs at a time in the whole fleet, for 90 seconds at most.

**When a ping goes out:** the session is a Claude one, was quiet for the set time (`5m` to `55m`; `50m` is a good one), holds at least 50,000 tokens, and its cache still lives and is the one-hour kind, by its transcript. Too late or unknown means no ping. The count in a row starts again only after a turn of the session's own. A ping that did not find the cache, or got another answer than "ok", is the last one until then, so the worst case is one full write of the context per quiet spell.

**When it does not:**

- the fleet is paused or asleep; a send, sign-in, update or tmux restart is under way
- the lane is parked, stopped, held, moving, being restarted, finished, or one that `fleet tick` would park
- a turn, question, permission prompt or compact is open; there is text in the box, someone is at the pane, or the screen is no empty prompt
- the session sits at a usage limit, its last call failed, or its account is close to a limit (`account_rollover_at`), in the middle of a rollover, or nobody knows how full it is
- another account signed in since its last call, or its model, effort or Claude version changed after it: the cache would not match. After the schedule stood still for 15 minutes it waits for one call of the session too, since it can't know who was signed in meanwhile
- its Claude was started again after its last call, since it may run another model or prompt now
- it was started with a flag this version does not know
- Codex, OpenCode, Kiro and agy sessions: nobody has shown yet that their caches can be kept from outside

**It needs to know how full the account is.** With `account_rollover` off, that is known only from your status line: pipe its JSON into `fleet burn weekly record --account claude`, as described under [Token burn](#token-burn-fleet-burn) (a file you save yourself does not count). While keep-warm is on, this also notes the 5-hour share, per account (a plan without a 5-hour limit has only the weekly one). The status line does not say which account it is about, so one full account can hold the pings back for all until its limit resets. Use that no status line saw (a headless run, another machine) is not known. With no reading since about the session's last call there is no ping, and `--dry-run` says so.

A model picked with the picker's shortcut leaves no trace but a line on the screen. Once that line has scrolled away with no new answer, the pings go on and keep the old model's cache: they cost their few tokens and save nothing.

`fleet keep-warm` shows the pings of each session, what they cost and the reloads they avoided. That last number is an estimate: it counts every return after more than an hour that still found the cache, and now and then a cache outlives the hour without a ping. `fleet burn` does not count the pings, since a copy leaves no transcript. `fleet keep-warm --dry-run [--json]` lists every session as `PING NAME`, or `skip NAME` with the reason, and starts nothing. Each ping, and each new reason for a skip, is in `$FLEET_STATE/log/fleet.log`.

With [idle compaction](#idle-compaction) on for the same role, a session that is kept warm is compacted only once its pings are used up (with `50m` and 6 in a row, about 5 hours later than without). One that keep-warm skips is compacted as before.

**What was measured (#1076), and what only follows from it:**

- Measured, in 28 days of one machine's transcripts, with the same model and Claude version and no ping: after 55 to 60 quiet minutes 91 of 92 conversations still had their cache, after 62 to 120 minutes none of 330.
- Measured, on real sessions: each first ping read the whole conversation from the cache and wrote about 2,300 tokens; a second one in a row wrote none. A message 70 minutes after the last turn, with one ping at 50, read the cache too (3 of 3 runs). So did one 150 minutes after it, with two pings.
- Measured, a message after 70 to 130 minutes with no ping: 3 of 6 found the cache gone and wrote the whole conversation again. The other 3, all to the same session, still found it, and nothing we checked says why. So a cache can outlive the hour, and a ping then saved nothing. The run with two pings cannot show that both were needed: a session next to it kept its cache for 100 minutes after its only ping.
- Follows: that a longer row of pings, up to the most you set, carries the cache on in the same way.
- Tested against a stand-in for Claude only: the skip after another account signed in.

### Compaction loop

A lane whose context fills up again right after each compaction burns tokens and gets nowhere (#975). `fleet tick` and the schedule's `tick-hooks` job (every 2 minutes) look at every live worker lane:

- **What counts:** a compaction with no new finished tool call before it. The same read with the same result again, a failed call and plain text are not progress. At 3 in a row (`[compact_loop] limit` in roles.toml, `0` = off) the lane trips. A long lane that compacts and keeps working does not.
- **Early check (OpenCode v1):** when the session's first request is already past the point OpenCode compacts at, every step ends in a compaction, so the lane trips at once and the line gives both numbers.
- **What happens:** an OpenCode v1 lane's goal loop is halted and its open turn aborted. The lane is marked stalled (`fleet lane-view` shows it as stuck, with the reason), and ROUTE and DECIDE get one line each: `COMPACT-LOOP NAME: 3 compactions in a row with no progress (context 98,400 tokens, OpenCode compacts at 49,152); goal loop stopped, lane marked stalled. Next: ...`. Each tick prints it as `WARN COMPACT-LOOP ...` until the lane makes progress or is reopened.
- **Other CLIs** (Claude, Codex, Kiro, agy) and OpenCode v2 get the count, the mark and the two lines, but the kit can't halt their goal loop from outside, so the line says `NOT stopped`.
- **Not caught:** a compaction loop whose tool calls keep giving new results. A lane repeating one call with no compaction gets its own line (next section).

Parking a worker that one of your calls authorized (a decision id on its roster row) while its goal is not met leaves DECIDE one quiet line, `PARKED-UNMET NAME (Q12): parked with its goal not met: ...`, with the reason. A lane that waits, is done or retired, or comes right back (the night pause, `fleet restore`) leaves none.

### Repeated call

A lane can also loop without ever compacting (#982): the same check over and over, with nothing changing. The same tick steps look at each worker lane's latest calls.

- **What counts:** the same tool call with the same input and the same result, 4 times or more in a row (`[compact_loop] repeats`), and no file changed in the lane's directory since the first. The `..` line of `ls -la` is left out of the comparison, since that is the parent directory's clock.
- **What happens:** one `REPEAT-LOOP` line each to ROUTE and DECIDE. It names the tool and the count, never what was run. The lane is not stopped or marked.
- **What doesn't count:** polling whose result changes; a call made to wait (an inbox read, a goal or sign-in wait, a command that sleeps, or one that blocks 20 seconds or more); an OpenCode lane whose goal is stopped or met; a last call older than 10 minutes.
- **Not caught:** a loop over two or more different calls, and one in a directory where something else keeps writing files. Dot folders and `node_modules` are not looked at, and at most 20,000 files are.

### Claude approval dialog

Bypass mode skips Claude's "Do you want to proceed?" dialog for a Bash command Claude can't parse, or a dangerous `rm`, only while `CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS` stays in force. A deny or ask rule on Bash, Edit or Read in any settings scope the lane loads (a repo's `Read(./.env)` deny is enough), `blockReadsOutsideWorkingDirectories` or a PermissionRequest hook turns it off (#370). The rm-dialog gate (#373) denies most trigger shapes first; this is the backstop:

- The launcher warns `NAME can stop on an approval dialog` when a scope breaks the waiver, drops `CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT` from the lane (so the dialog keeps Claude's 2-minute auto-block) and denies `EnterPlanMode`, whose plan approval nobody would answer.
- `fleet tick` prints `WARN approval dialog NAME (pane %N, seen Ns): ...` per lane on it, and ROUTE gets one `APPROVAL-DIALOG` line per episode (after 30 s with no countdown, 180 s with one), from `fleet tick` or the schedule's `--hooks-only` job. Tick never sends a key.
- `fleet approval-decline NAME` (ROUTE or you) sends Escape, never Yes, and messages the lane to rewrite the command, since Escape interrupts its turn.
- It sees only that dialog: an explicit ask rule's prompt for another tool, or an MCP tool waiting on input, is not detected.

### Claude usage limit

A Claude session that hits its usage limit ends the turn, pauses its goal and can open a "What do you want to do?" dialog (#378). The first line typed into that dialog is lost. With one line at the top of roles.toml the kit gets every stopped lane and desk going again:

```toml
limit_resume = "on"   # off (default) | on
```

- Which lanes: live Claude tmux lanes whose transcript ends at Claude's own usage-limit error. It does not matter which limit it names. Lanes that stopped for another reason, parked lanes and ACP lanes are left alone.
- When: 90 seconds after the limit's reset time, or once another account is signed in that the kit has not seen blocked. This never swaps the login and never probes the API, and macsub is not needed; to move the fleet to another account before the limit, see [account rollover](#claude-account-rollover).
- The dialog gets one key, Esc, and only when it says "Esc to cancel". No option is ever picked, so nothing is bought, upgraded or changed. A dialog without that row is left open and ROUTE is told.
- The wake is one line: go on, but first check the real state (git remote, sent log, the site, the goal file), never repeat a push, send, payment, submit or release that went out, and ask DECIDE when it can't tell. A paused goal goes on with it. Where a waiting message re-arms an ended goal, the `/goal` carries the same text and is the only wake. DECIDE never gets typed text: it gets an inbox line and a hook starts its turn.
- One lane at a time, at least 15 seconds apart. The next one is woken only after the last one answered or used up its tries, so a new account that is blocked too costs one try, not one per lane.
- Unsent text in the input box is never submitted or typed over. ROUTE hears about it once, and the lane goes on when the box is empty.
- Three tries on a stop, then one `LIMIT-RESUME <lane>` line to ROUTE (about ROUTE itself: to DECIDE).
- After a login change Claude's account dialog can come next. Set `account_dialog` too ([above](#claude-account-dialog)); without it such a lane is left alone and ROUTE is told.

Claude Code has its own continue after a reset (`autoContinueAtUsageLimit`, on when unset). It has no stagger and does not say to check the real state first. So lanes launched while `limit_resume` is on get it turned off in their own `--settings`; your Claude settings are not touched. Lanes that were already running keep it until their next launch or reopen, and DECIDE needs a restart to get its hook. After you turn `limit_resume` off again, lanes launched under it wait for a message until they are launched again.

It runs in the account dialog's watcher process, so there is no second one. Each action is one line in `$FLEET_STATE/log/fleet.log`.

#### agy lanes

With the same `limit_resume = "on"`, an agy tmux lane or desk whose turn ended on agy's quota error goes on too (#662):

- Which lanes: live agy tmux lanes whose transcript's last step is agy's quota error ("You have exhausted your quota on this model.", "5-hour usage limit reached", a weekly limit). agy ends the turn at its own prompt, so there is no dialog to close. A prepaid-balance or spend-cap stop is left alone: no reset brings it back.
- When: `agy usage` (read again once the stop is newer than the last reading, then at most once a minute) shows quota left in every bucket of the stopped model's group (Gemini, or Claude and GPT), or that bucket's reset time is 90 seconds past. The other group running dry does not hold the lane. When agy shows no quota at all (an API-key login), 30 minutes after the stop (`FLEET_LIMIT_RETRY`).
- The wake is the same check-first line, typed into agy's empty input box, one lane at a time, three tries, then `LIMIT-RESUME <lane>` to ROUTE.
- What agy can't do: it has no hook that starts a turn by itself, so an agy DECIDE gets only an inbox line, and ROUTE is told once; DECIDE goes on at the next key typed there. `fleet desks up` on agy desks with `limit_resume` on says so in a `WARN` line, and adds one more when agy shows no quota data. `fleet doctor` has an `agy-quota` line either way.

Not proven live yet: a real limit and a real login change. It was run with Claude Code 2.1.337 against a fake API that answers with a weekly limit and a scripted model.

#### codex lanes

The same `limit_resume = "on"` covers codex tmux lanes and desks (#662):

- Which lanes: live codex tmux lanes whose last turn ended unanswered (a `task_complete` with no agent message in the rollout) while the pane shows codex's own error cell, `■ You've hit your usage limit...`. Both must agree: codex keeps no error row in the rollout, and a reply that only quotes the text starts with `•`, not `■`. A stop on used-up credits or a spend cap is never woken; no reset brings it back.
- When: the reset time is 90 seconds past. It comes from the rate limits codex writes on the stop (a window at 100% used and its reset), else the "try again at" time on the error line, else 30 minutes after the stop.
- The wake is the same check-first line, sent with `codex queue` (an inbox line too), so nothing is typed into the pane and a codex DECIDE is woken as well. One lane at a time, three tries, then `LIMIT-RESUME <lane>` to ROUTE.
- The account dialog watcher stays Claude-only: codex has no "this session belongs to another account" prompt on resume, so there is nothing to answer. `fleet doctor` says so in its `codex-limit` line when codex is in use.

## Artifact tool (`fleet artifact-tool`)

Claude Code's Artifact tool (it can also show up as a built-in `claude-artifacts` MCP server) adds about 8k tokens to the start of every Claude lane and desk, so they start without it (#976). Other CLIs have no such tool and are unchanged.

```bash
fleet artifact-tool status   # the setting, where it comes from, what a new lane gets
fleet artifact-tool on       # new Claude lanes and desks load the tool
fleet artifact-tool off      # back to the default
```

`on` and `off` write one line, `artifact_tool`, in `roles.toml`. Launches, reopens, moves and desk starts read it; a running session keeps what it started with. Cost mode leaves the tool out whatever the setting says.

One lane can have the tool while the setting is off. A worker asks with `"keepTools": ["Artifact"]` in its goal file or `fleet launch --keep-tools Artifact` (`all` does not cover it). Any lane or desk can be launched with `--env CLAUDE_CODE_DISABLE_ARTIFACT=0`. Both last across a reopen and win over cost mode.

Claude Code's own settings can turn the tool off too, and any "off" there wins: `"enableArtifact": false`, a `permissions.deny` entry `Artifact`, or `CLAUDE_CODE_DISABLE_ARTIFACT=1` in an `env` block. The kit can't bring the tool back then, so `status` and `on` name the file and the key. The kit never writes those files. It checks your user settings and the managed settings, not a project's `.claude/settings.json`.

## Cost mode (`fleet cost-mode`)

A cheaper fleet without giving up your models (issues #147, #267). `fleet cost-mode on` turns on a preset that sits under your roles.toml, so precedence is a CLI flag, then roles.toml, then the cost-mode preset, then the kit default. `fleet cost-mode off` takes it away again, and `fleet cost-mode status [--json]` shows what it changes. The mode never edits roles.toml; its state is `$FLEET_STATE/cost-mode.json`, and `FLEET_COST_MODE=on|off` in the environment beats that file.

The preset comes in parts, and you pick them. **No model changes unless you ask for the `model` part.**

```
fleet cost-mode on                   # wake, idle_park and auto: the loops and always-on items go quiet, every model stays
fleet cost-mode on model             # only the cheaper models
fleet cost-mode on all               # every part (model included): the full preset from before v0.56.0
fleet cost-mode on auto idle_park    # just these; `on` again with another list replaces the set
```

Parts are `model`, `wake`, `idle_park` and `auto` (aliases `idle-park`, and `loops` for `auto`). Changing the set while on is safe: adding `auto` saves the current `fleet auto` state and turns it off, dropping it puts that state back. In the environment, `FLEET_COST_MODE=on` takes the default set and `FLEET_COST_MODE_PARTS=model,wake` (or `all`) picks others. A `cost-mode.json` written before v0.56.0 has no part list and reads as the default set, so a fleet that had the mode on keeps its models from then on.

| Part, with the mode on | What changes |
|---|---|
| `model` (only when asked) | Claude desks, the probe and workers get `sonnet`. A worker whose goal file has `complexity` (1 to 10) at or above `cost_worker_top_model_min_complexity` (roles.toml, default 4) gets `opus`; a goal with no `complexity` gets sonnet and a launch note |
| `wake` | `event` for ROUTE, DECIDE, WATCH, LEARN, BROWSE and LISTEN, `expiry` for AUTH |
| `idle_park` | `15m` for AUTH, WATCH, LEARN and BROWSE, `10m` for INBOX so it parks between its `cron:15m` wakes (#789) (a parked desk comes back on a message or, INBOX, its next wake; LISTEN is never parked) |
| `auto` | WATCH, LEARN and LISTEN automated ticks turned off through the `fleet auto` store, after saving how each was set; WATCH also skips its scheduled suggested-repo refresh and holds the repo call |
| artifacts (any parts) | a Claude lane starts without the Artifact tool even when roles.toml has `artifact_tool = "on"`; a lane that asked for it ([Artifact tool](#artifact-tool-fleet-artifact-tool)) keeps it |
| long contexts (any parts) | a plain `fleet reopen` of a Claude lane whose last context is over `cost_fresh_context_tokens` (default 120000) starts fresh from its handoff instead of resuming the whole transcript |
| spend cap (any parts) | with roles.toml `cost_cap` and `cost_source` (a command printing today's spend on line 1, then optional `<lane> N` lines, in whatever unit you track, e.g. tokens), status shows spend against the cap and the top 3 lanes; from 80% `fleet ls` and launches warn, and from 100% an explicit `fleet launch` or `fleet reopen` needs `--yes`. Messages, restore and desks up are never blocked, and a failing source reads as "spend unknown" |

Off restores exactly what was there before: the preset layer goes away, and WATCH, LEARN and LISTEN auto get back their saved state (a `fleet auto off --for 2h` comes back with its original end time). If you changed `fleet auto` by hand while the mode was on, `off` keeps your change and says so. Running lanes keep their model both ways. The model preset applies to new launches and reopens. A lane launched with an explicit `--model` or a model picked by `roles.toml` keeps it. A `[model]` key naming a role (`route = "opus"`) keeps the model preset off that role on a reopen and a `desks up --resume` too, even for a desk a kit launch started before the mode came on (#920): a desk comes back on the model its key names (#1008), a worker on the kit model. A `[model] default` is no such pin. To run INBOX and lightly rated workers on sonnet while ROUTE and DECIDE stay on opus: `[model]` with `route = "opus"` and `decide = "opus"`, then `fleet cost-mode on model`. A desk the preset parked stays parked by design after `off` until a message reopens it. `fleet ls` adds one `cost mode: on (..., parts ...)` line while the mode is on, and with the `model` part status lists running lanes whose model differs from what the mode would pick. With the mode on, status warns about a `cron:D` wake between 5m and 15m (too frequent to save much, too slow to feel live).

## Token burn (`fleet burn`)

Which lanes and desks are using tokens, now and around the clock (#415). It reads the CLIs' own session files, changes nothing, makes no model call and prints no message text. Tokens only, unless a box turns on the dollar estimate below.

```bash
fleet burn            # live lanes, the 5 busiest parked ones, every desk, totals, the weekly limit
fleet burn --all      # every parked lane with use in the last 24 hours too
fleet burn --json     # the same for other tools; null is unknown, 0 is a real zero
fleet burn --compare widget-a widget-b --hours 72   # A/B: tokens per turn and per hour, 1h cache share, cache waste
```

- **Four kinds, never one sum:** fresh input, cache writes, cache reads and output. Cache reads are by far the largest number.
- **Lanes** show their state (`working`, `waiting` at a dialog, `idle`, `parked`, `stopped`), the last hour, the tokens so far and an estimate of what they still use. The estimate names its basis: the goal file (the cost per done phase from its done[] times, times the phases not started, plus what the open phase still has to go to reach that cost; `open>avg` marks an open phase already past it; a done phase with no time falls back to tokens since the file was created, times phases left over phases done), else the median of what at least 5 finished lanes used past this point, else `unknown`.
- **Desks** show the last hour, the last 24 hours, in how many of those 24 hours they used tokens, and what woke them: `timer` (a `cron:` wake or Claude's own schedule), `message` (a lane or desk), `feed` (a background task or monitor) or `human`. A desk with many active hours and no `human` wakes is what idling costs.
- **Helpers** count toward the lane that started them, and so do side runs. A side run with no session to read shows as its own in and out figure, since it has no cache split.
- **Other CLIs** (#658): Claude, Codex and OpenCode usage is read. OpenCode's comes from its own store (`opencode.db`, or `storage/message/` on older builds, under `$FLEET_OPENCODE_DATA`, else `$XDG_DATA_HOME/opencode`, else `~/.local/share/opencode`), the lane's session and its child sessions; reasoning tokens count as output. Kiro writes credits per turn, not tokens, so a Kiro row shows its credits (last hour, 24 hours, so far) and its tokens stay `unknown`. agy rows, and an OpenCode or Kiro lane with no store on this box, say `unknown` and `<cli>: no usage data`.
- **Proxied Claude** (#658): when Claude Code runs through an Anthropic-compatible proxy (`ANTHROPIC_BASE_URL` set to a host other than `api.anthropic.com`, in a lane's launch env, this shell's env, or the `env` block of the Claude `settings.json` or `settings.local.json`), the Claude account is `proxied: no plan limit` and no plan row is drawn. Token counts still come from the transcripts. With some lanes proxied and some direct, the plan reading stays and `proxiedRows` counts the rest. The URL is never printed.
- **Retired desks** (#658): a WATCH, LEARN, LISTEN or BROWSE desk with no use in the last 24 hours is left out; one with use is shown and marked retired.
- **Cache waste** (#851): each Claude row notes `cache waste 24h:` the calls whose cache write was over half their context after a gap past the cache's time to live (5 minutes, or 1 hour when the transcript shows 1-hour writes), so the whole prefix was written again, with those tokens and their share of the row's cache writes; compaction rewrites (the first big write after a compaction) are counted apart. A line under TOTAL sums it for the box. A desk with many 1h rewrites idles past its cache between wakes. `--json` has `cacheWaste24` per row and in `totals`: `rewrites`, `tokens`, `byTtl` (`5m`, `1h`), `compactions`, `compactionTokens`, `cacheWrite`, `cacheWrite1h`, `turns`; null for Codex, OpenCode and Kiro rows. The first call of each transcript file is never judged, so it is a floor.
- **A/B** (#851): `fleet burn --compare A B [--hours N]` puts two (or more) lanes side by side over all their sessions, or the last N hours: turns (model calls, helpers included), tokens per turn, per active hour and per hour of span, the share of cache writes at the 1-hour time to live, and expiry and compaction rewrites. Use it to test a 1-hour cache lane against a 5-minute control doing similar work. An unknown lane exits 2.
- **A floor for Claude:** Claude Code writes no usage for some background calls, so its rows are roughly 10 to 30% under its own counters. Advisor calls are counted.
- **Dollar estimate** (#915, off by default): with roles.toml
  ```toml
  [burn]
  dollars = true           # kit default false: no money anywhere
  price_multiplier = 1.0   # optional, > 0: times the list prices (a discount, a markup)
  daily_cap_usd = 50       # optional, >= 0, 0 = none: past it, a WARN line
  ```
  `fleet burn` adds a `dollars, 24h (estimate)` column to the lane, desk and TOTAL tables, and a summary under TOTAL with the box total for the last 24 hours, the multiplier, the price table's date and what is not counted. Every line with a dollar figure says `estimate`. Prices come from `lib/fleet_burn_prices.py`, a small table in the kit with its date and source (Anthropic list prices: fresh input, 5-minute and 1-hour cache writes, cache reads and output per model, Claude models only); nothing is fetched at run time. A call with no price (an unknown model, Codex, OpenCode) is never priced at 0: a row with only those shows `unknown`, and a sum that leaves some out gets a `+` (`$0.39+ estimate`). Side runs, Kiro credits, calls made outside the CLI, other machines and provider-specific pricing are not counted either, so it is a floor, not a bill. Past `daily_cap_usd` the summary is a `WARN dollar estimate ... passes the daily cap` line on stdout; it exits 0 and blocks nothing. This is not cost mode's `cost_cap` (a launch guard in your `cost_source`'s own units, see Cost mode). `--json` adds `estimateUsd24` (`usd`, `unpricedTokens`, `unpricedModels`) to each lane, desk, `other` and `totals`, and a top-level `dollars` (`estimate: true`, `window`, `multiplier`, `pricesAsOf`, `source`, `usd`, `unpricedTokens`, `dailyCapUsd`, `overCap`, `capRatio`, `notCounted`); with the switch off none of these keys exist and the output is the same as before. `fleet burn hourly|top|weekly`, the cost doctor and the info pane stay tokens only.
- **Weekly limit:** Codex records its share in the session files. Claude Code gives it only to your status line command, so it is `unknown` until that command saves it: pipe the JSON it got on stdin into `fleet burn weekly record --account claude`, which saves the numbers as `$FLEET_STATE/claude-limits.json` and adds a history row only when the reading changed (or save it yourself, for example with `jq -c '{rate_limits}' <<<"$input" > "$FLEET_STATE/claude-limits.json"`). `FLEET_BURN_LIMITS` names another file. The Claude rows of `$FLEET_STATE/burn-weekly.jsonl` count too, and the latest reading of the two wins (#658); with neither, the reason names both files and `--json` lists their paths in `looked`. Whether it lasts until the reset is an estimate from the recent or average rate. A reading from before the weekly reset is kept and marked stale with its age, not dropped. `CLAUDE_CONFIG_DIR` is the Claude home when `FLEET_CLAUDE_HOME` is unset. With an account vault (macsub; `FLEET_ACCOUNT_VAULT` or `MACSUB_HOME`, default `~/.macsub`), each reading is tagged `vaultAccount` with the vaulted account whose weekly reset it matches (modulo a week; no match while any vaulted account's reset is unknown), and burn reads the active account's readings, naming it in `vaultAccount` (#972). Within one account and reset the share never goes down: a lower reading after a higher one is an idle session repeating an old payload, so it is not saved and not read.
  agy gives its quota to `agy usage --json` (#662): with an agy lane or desk in the roster, burn shows one weekly row per agy model group (`agy-gemini`, `agy-claude-and-gpt`) with its 5-hour share, read at most every 5 minutes (`FLEET_AGY_USAGE_MAX_AGE`) and cached in `$FLEET_STATE/agy-usage/latest.json`. A share or a reset agy leaves out stays unknown (`?`, null), never 0; with no quota at all (an API-key login) the row says why. Each changed weekly reading is also a history row of `burn-weekly.jsonl`, so `fleet burn weekly` follows those accounts too. `agy usage` is no model call.

The burn pane's new data (#644) comes from `lib/fleet_burn_extra.py`: `collect(now, state_dir)` returns, per lane, a low and high band around the estimate with its basis in words, the wait age and the calls behind it, and the so far total, plus a `_fleet` row with the Claude weekly share left, its reset, out tokens per weekly percent (a floor: transcripts only, this machine only) and whether the live Claude lanes' rest fits before the reset. A value it can't know is null.

### Cost doctor (`fleet cost doctor`)

Where the fleet's tokens go to waste, and what to change (#853). Like `fleet burn` it reads the local Claude transcripts and fleet state only: no model call, no message text, tokens only, and it never changes roles.toml, the roster, lanes, settings or transcripts. Every finding names the seat, the evidence and a fix.

```bash
fleet cost doctor                    # last 24 hours, every desk and lane
fleet cost doctor --since 7d         # a week (also 90m, 12h)
fleet cost doctor --lane INBOX       # one seat (fleet-wide checks C7, C8, C10, C11 are skipped)
fleet cost doctor --desks --json     # desks only, as JSON (--lanes: lanes only)
```

- **C1 cache TTL vs wake gap:** the expiry rewrites `fleet burn` counts (#851). Gaps under 1 hour on a 5m cache: set roles.toml `[cache] ROLE = "1h"` (#850). Gaps over an hour: no TTL keeps them, so park the seat while idle or wake it on events.
- **C2 wake cadence:** a desk's `cron:` wake longer than its cache TTL, so every idle wake writes the whole context again.
- **C3 idle wakes:** timer wakes whose turn did nothing (under 1500 out tokens), and whether the desk's input source is off.
- **C4 context size:** p90 context per call over `cost_fresh_context_tokens`.
- **C5 and C6 model choice:** a routing or messaging desk, or a seat's subagents, on the top model tier. Shown with their tokens, never changed: it trades quality for tokens.
- **C7 background model:** a retired id in `ANTHROPIC_DEFAULT_HAIKU_MODEL` or `ANTHROPIC_SMALL_FAST_MODEL`, and models Claude Code counted that no transcript call names.
- **C8 start-up weight, C9 hook output, C10 parallel bursts:** the median first-call context per session start and its biggest attachments, the text tool hooks add per call, and over 8 heavy workers started within 10 minutes.
- **C11 unaccounted spend:** Claude Code's own cost-state token counters against the transcripts, over a 10% gap.

It exits 0 when nothing is flagged, 1 with findings and 2 on a bad flag or unknown lane. A seat with no readable transcript (another CLI, a missing file) is listed as unknown.

### Local token reports

```bash
fleet burn hourly --since 48h --json
fleet burn top --since 2w --until 2026-12-01T12:00:00Z
fleet burn weekly --since 2w --json
fleet burn weekly --source ./weekly-quota.jsonl --json
```

Open any report's `--help` for its options. The usage reports default to 24 hours. `--since` takes a duration in hours, days or weeks before `--until`, or an ISO timestamp. The usage interval includes its start and excludes its end. Hourly rows start at the UTC clock hour and count only events inside the selected interval. The top report ranks by output tokens. Text shows the top 20 ranked rows and summarizes rows whose usage is unknown. Use `--limit N` or `--all` to change how many ranked rows are shown. The total always covers the whole range. `top --json` includes every row, including rows with unknown usage. It lists a lane or desk's own calls separately from its helpers, grouped by their owner. Unattributed sessions are grouped as `other`. Side runs without timed usage are listed separately when their full duration is in the range and the source has totals. Their cache split and hourly distribution are unknown.

JSON includes the relay fleet name when configured, the UTC range, and coverage. A usage report with no timed events has `null` observed counts. In a report with timed events, an empty hour has zero **observed** tokens. Claude counts are a floor, OpenCode usage is read from its own store (#658), and Kiro (credits only) and Antigravity token usage is unavailable. The reports read state and return counts locally.

Weekly history defaults to 14 days. Codex logs its own weekly samples during use. For Claude, `weekly` reads the latest saved status-line snapshot described above. To keep Claude history, call `fleet burn weekly record --account claude` with status-line JSON on stdin from your existing status-line command; every refresh is fine. It saves the latest reading as `claude-limits.json` and appends the numeric reading and timestamps to `$FLEET_STATE/burn-weekly.jsonl` only when it changed. To use any other quota source, have it write a JSONL file and pass `--source FILE`, or pipe a reading to `fleet burn weekly record --account NAME`. Each file record has a lowercase `account` label, ISO `at` and `resetsAt` timestamps, and a numeric `usedPercent` (for example `60`). Use distinct account labels for distinct quotas. The CLI installs no scheduler.

Text and JSON show up to 30 recent changes per account. Identical consecutive readings collapse into the latest one, and the report gives the number of readings omitted. Use `--all-history` for every deduplicated reading in the selected range. The estimate always uses the samples in the full selected range.

The weekly share is unknown without a reading from the current reset cycle in the requested history. Reset times within one minute of the earliest observed reset in a cycle are treated as that same reset. Interleaved Codex rollouts can report stale quota readings. A drop of at most one percentage point is ignored for the current share and estimate. A larger drop starts a new segment. The run-out estimate uses the change between the first and latest readings in that segment. It gives a time if the measured rate would exhaust the share before reset, or says the share lasts until the reset. In JSON, `estimate.status` is `runs_out_before_reset`, `lasts_until_reset`, `exhausted`, or `unknown`. `estimate.runOutAt` has a timestamp for `runs_out_before_reset`. For a historical report, the selected end time is the point at which the share is evaluated.

### The info pane (`fleet info-pane`)

In view 3 (outbox), `Z` snoozes the selected draft for a day (#1054). Send from the info pane (#683): in view 3 (outbox), `enter` on a draft shows its whole card, the one `fleet outbox preview ID --card` prints for DECIDE, with its number and version, long lines wrapped to the pane (`w` cuts them at the edge instead, and back; #708). Type `:` then `send N` and Enter to approve that one version: it records what `send N` in DECIDE records, plus `frontend: "info-pane"`, and OUTBOX sends it once. A changed draft is refused and its new card shown. A copy draft takes `sent N`, then `confirm sent N`. Keys put in by `tmux send-keys`, `paste-buffer` or `pipe-pane`, a pane a lane runs, and a lane's own attached terminal are all refused (docs/design/outbox-desk.md, "Approving in the info pane"). Each row carries a state word (`READY`, `STAGED`, `APPROVED`, `SENDING`, `SENT`, `COPY`, `UNCLEAR`, `FAILED`, `EXPIRED`, `DRAFT`, `MERGE`) colored by state, and the channel is colored by app; with `NO_COLOR` the words alone carry the state. Sent drafts stay in the list, dimmed, for 24 hours.

The burn pane grew into the info pane (#659): one full-height pane with five views, so the token numbers, your calls, the outbox, the desks and the usage limits sit in one place. `fleet burn-pane` still works as its old name, and roles.toml `deska_burn_pane` still works as the old name of `deska_info_pane` (when both are set, `deska_info_pane` wins).

**Simple mode first** (#856, Q1191). On a terminal the pane opens on one screen you can read at a glance: what needs you (open calls with the oldest one's age, drafts to send, sign-ins in progress), RECS (#947: one line per open call saying what taking its rec does, from the rec option's `impact` sentence or, with none, its text marked `(no impact line)`, wrapped to the pane, never cut; a `!` leads a rec that acts outside the fleet (posts, sends, merges, pushes, deletes, by the pick path's own `option_irreversible` test, on the option and its impact sentence), `no rec` calls say so, STALE calls share one line, then a `Net:` line of counts and a `Take all:` line, the picks that take every rec the kit's own batch line would (no unchecked claims, not urgent, no option that posts), never one that acts outside the fleet, naming the rest as left for your own pick), the lanes working (with their out tokens per hour) and the ones waiting on you (with the call id; only calls still open on DECIDE that the lane asked or joined, so a hold on ROUTE or an answered call is not there, other open calls are counted on a line below, and a call store that can't be read is said: #887), the weekly share left per account and whether the open work fits before the reset, with Kiro's monthly credit plan (view 5's kiro row) under the accounts as its share left and reset day (#911), the lanes that finished today, the fleet's out tokens for the last hour and 24 hours, and one cost line from `fleet cost doctor --json` when the kit has that verb (`cost 24h 772.5M tokens  rebuild 14%  top LANE 75.2M  52 findings`; it runs in the background at most every 15 minutes, and with no such verb there is no line). When a list does not fit, the lanes done today fold first, then RECS (down to its `Net:` and `Take all:` lines), then the working, then the waiting, each to a `+N more` line, so the totals always show. `d` switches to dev mode, the five views below, and `d` (or `D` in the calls view, where letters answer calls) comes back; `c` opens the calls view straight away. `t` shows **tokens by your yes**: the out tokens so far plus the rest to finish for every call you said yes to (`Q1191`), summed over all the lanes it started, with the call's question, over the last 7 days (`t` again: 24 hours, then back). The lane to call link is the launcher's own record (`lib/fleet_lane_decisions.py`, #854) when the kit has it; until then the pane guesses it from a `-qNNN` lane name or the first `Qn` in the lane's task, and says so on the screen. Desks and lanes with no call show on their own line. While AUTH runs a sign-in, the pane gives itself over to it: the sign-in view's ladder and the number to match in big digits (`lib/fleet_signin_view.py`, #858; `l` shows the last auth rows; the picture of the tab stays in `fleet signin-view`), and hands the pane back the moment the sign-in ends. Without that module a text stand-in reads AUTH's slot and log. Piece `oneglance` in `info_pieces_off` opens on dev mode as before.

**A desk that is down** (#995). While a standing desk that should be up is not, both modes show one red line: `DESK DOWN  ROUTE stopped: REASON`, or every name when more than one is down. It comes from `fleet desk-view`, read at most every 2 minutes; when that can't be read the line says so. A desk that is off or parked by design never counts. Piece `deskdown` in `info_pieces_off` turns it off.

**Relay file transfers** (#918, Q1272). While a `fleet relay send-file` moves a file, in or out, both modes show a `RELAY FILES` block: the simple screen above the week lines, dev mode's view 1 above the parked lanes. One row per transfer: `<- report-final.pdf  2.1 MB  40/100 40.0%  15.8 KB/s  ETA 50s  from peer-a  receiving` (`->` for one you send, `to PEER`). An incoming rate counts the chunks that came in the last minute, read from the chunk files' times; an outgoing one is the average since the send started, marked `avg`. A transfer with no progress for 2 minutes shows `stalled`, with `?/s` and `ETA ?`, never a guess. A finished one stays 30 minutes: `done, sha256 verified` (the hashes matched, joined to the drop's `index.jsonl` for its name and size) or `failed: REASON`. Every relay the fleet joined counts (`relays/LABEL/`; the peer shows as `FLEET:LABEL`), lanes that carry private mail and calls are left out, a peer's file name loses any control character before it reaches the terminal, and five rows show at most (`+N more`). The pane only reads: no network, no lock, nothing written under the relay's dirs (`lib/fleet_relay_progress.py`). With no transfer there is no block; piece `relayfiles` in `info_pieces_off` turns it off.

```bash
fleet info-pane --watch 30      # the views, on a terminal; what deskA runs
fleet info-pane --json          # the burn data below, plus "pieces": the status line pieces per lane and for the fleet
```

Top to bottom it draws two header lines (the fleet's last hour and 24 hours of out tokens, the weekly share left per account and the clock; then counts of open calls, outbox drafts, waiting lanes and busy desks), the view bar (`[1 lanes] 2 calls 3 outbox 4 desks 5 usage  sort: last activity, newest first  ? keys`; the sort shows on view 1 only), the selected view's list, a rule naming the selected row (with `9-24/41` when the list scrolls), the selected row's detail in the bottom third, a status line and the key line. The pane titles itself `INFO` in tmux.

- **1 lanes**: the burn pane's lanes, active ones first (the ranked lanes, then the waiting ones, #932) and the parked ones below them (#886; roles.toml `info_lane_order = "waiting-first"` puts the waiting ones on top, #898), each lane once: a lane that waits on someone shows only under WAITING ON SOMEONE, not again in the ranked rows (#689). The ranked rows sort by last activity, newest first (the time of the lane's last usage event; a lane with none goes last); `s` switches to the most out tokens so far and back, and the view bar names the current sort. WAITING ON SOMEONE keeps its own order, and an id there that is no open desk call of the lane says so: `Q5 (answered)`, `Q1 (not its call)`, `Q9 (not on the desk)` (#887). The list opens at its top each time you enter dev mode; a lane you pick stays selected and in sight, and with no pick yet the list stays at its top when lanes move. The detail shows the burn pane's detail for the selected lane, plus that lane's status line pieces: where it works (dir, branch, staged, modified and new files), model, effort and permission mode, live subagents, unread inbox messages, a dialog waiting on an answer, context used, tokens so far with the cache hit share, sandboxed or not, and its tasks, artifacts and editor mode (these three show `?`: only a session's own status line has them).
- **2 calls**: the grouped calls of `fleet decisions lc --tui`, drawn by the same code. A letter answers the selected call through `fleet decisions pick`, a call that posts asks y/n first, and Space takes the rec.
- **3 outbox**: OUTBOX's drafts with their channel, target, state and age; the detail shows the text and what a send does. The pane never sends.
- **4 desks**: each desk's last hour and 24 hours and what it does; the detail adds its unread inbox count and park policy.
- **5 usage**: the fleet totals, the weekly bars, the top five lanes by 24 hours (the detail shows the selected one's last 12 hours), the account pieces (5h and 7d used per account with the time to the reset, the active account and the other accounts' 7d use), and one row per subscription or account the box depends on. That list comes from roles.toml `[cli]` for the worker and each desk plus every roster lane, live or parked: the active Claude account and the other vaulted ones, a proxied Claude backend (no plan limit), Codex, Kiro, and opencode and agy by provider. Each row shows limit, used, left, the time to the reset and the reading's age; the detail adds the source and who uses it. `no reader` means the kit can't read that limit (opencode, agy), `no reading` means it can but has nothing recorded. Kiro's limit, used, left and reset come from `kiro-cli /usage`, which the schedule's `kiro-usage` job saves every 15 minutes while a Kiro lane or role exists (`fleet burn kiro record`, run on kiro-cli's V2 engine so no model turn or credit is spent; `fleet auto off kiro-usage` stops it). Its used is account-wide, with the lanes' own credits beside it from the same reader as view 1, parked Kiro lanes included. A kiro-cli that is not logged in or not installed shows `no login` or `no kiro` in the row; a login is AUTH's. With no reading yet the row says `no reading`, and the detail says whether the job has run. A check that fails (a time-out, an exit, no Credits line) shows `check failed` with the reason, and `fleet auto off kiro-usage` shows `job off`; both keep the last reading (#911). An account named by an address shows as `account N`.
- **One weekly reading.** The quota line's 7d, the WEEK rows, header line 1 and the subscription rows all read one weekly reading per account: the later of the kit's own (`claude-limits.json` and `burn-weekly.jsonl` for Claude, the rollouts for Codex) and `ach quota --json`'s 7d row. A reading from before the current reset shows as `stale` with what was used and how old it is, never as a share left.

Keys: `1` to `5` or Tab switch views (each keeps its own selection), `j` `k`, the arrows, PgUp PgDn and `g` `G` move, Enter runs the row's action (`fleet attach NAME` for a lane or desk), `?` opens the legend, `r` swaps ROUTE into this spot, `q` asks `quit? y/n`. Tokens only, never money, and `?` is unknown, never zero.

**A failed read never takes the screen away** (#991). When a read or a draw fails, the last good screen stays and one line under it says how old it is and what failed: `stale since 22:06: KeyError 'name_w' (12m old, read failed)`. The next good read clears it. A read that does not end gets the same line with `still reading`. One bad lane shows its error in its own row, and the totals count as lower bounds; one bad section says so in its place or on the line below, `part failed: outbox: KeyError 'state'`, and the rest stays current. With no good screen yet the pane shows `read failed (KeyError 'name_w'), retrying in 30s`. A pane whose reads keep failing still restarts itself into a newer kit, once per kit (#813). The traceback goes to `$FLEET_STATE/info-pane-errors.log`: file names, lines and functions only, never a message or a value, at most 256 KB plus one older file. A key that came from the data is called `a key from the data`, not shown.

**Each piece has its own switch.** Every piece is on. roles.toml `info_pieces_off = ["sandbox", "vim"]` leaves those out: a status line piece (`quota`, `account`, `accounts`, `workspace`, `model`, `subagents`, `queue`, `confirm`, `context`, `tokens`, `sandbox`, `tasks`, `artifacts`, `vim`) or a frame piece (`oneglance`, `focusbar`, `header1`, `header2`, `viewbar`, `pinned`, `lanerow`, `doing`, `parked`, `goal`, `waits`, `burn`, `relayfiles`, `deskdown`, `callrows`, `calldetail`, `outboxrows`, `outboxdetail`, `deskrows`, `deskdetail`, `usagefleet`, `usageweek`, `usagetop`, `usagesubs`, `status`, `keyhint`, `motion`). `motion` is the reduced-motion switch: off, the send animation and the red alert's blink hold still (#683, Q989). An unknown id is an error in `fleet roles check`. The per-pane status line is not changed.

### The burn pane (`fleet burn-pane`)

An always-on view of the same numbers, sized for a terminal pane (#644): who burns the most right now, and how far each goal still has to go.

```bash
fleet burn-pane                 # one frame at the terminal's width
fleet burn-pane --watch 30      # redraw in place every 30 seconds; on a terminal it takes keys (below)
fleet burn-pane --width 60      # a fixed width (at least 40)
fleet burn-pane --json          # the data the frame is drawn from; null is unknown
```

- **Waiting lanes are pinned on top:** a live lane whose goal waits on a call (`Q` on DECIDE, `A` on AUTH, `R` on ROUTE) is listed with the call and who holds it, so a lane that waits on you never sinks out of sight. Your calls come first, then ROUTE's. Every waiting lane is listed (#652); none folds away. A lane with no live process (stopped, or parked) is not pinned, even when its old goal file still says it waits: it shows under the parked count with that wait, below every active lane (#886). A lane with a tabled item (`fleet table`) is not pinned either: it shows `tabl` and `tabled until HH:MM` (or the event it waits for).
- **Lanes are ranked by out tokens in the last hour**, two lines each. The first has the state (`WAIT` when its goal waits on someone), the last hour, a bar and `so far+rest`. The bar is on a fixed scale, a full bar is 160k out: `█` is used so far, `▓` the projected rest, `░` its error band, `>` at the end means it is past the scale. The second line is what the lane does (its goal's `nextAction`, else the goal) and the projection basis: `phases n/m`, `median N` (finished lanes), `closing only` (label `done`), `goal met` (counted as no rest), `no basis yet` (label `+?`) or `<cli>: no usage data` (no store to read: no bar, the bar says `no <cli> data`); a Kiro lane shows `kiro N credits` in place of the bar and `kiro: credits only` (#658).
- **Parked lanes** fold into one count line, stopped lanes with them, that names all three numbers (`4 parked lanes (1 stopped), 3 still waiting (shown), 1 hidden`; narrow: `4 parked (1 stopped), 3 shown, 1 hidden`, with the 24h figures on the next line, #710): a lane with no live process is not ranked and gets no rest projection. Under the count, one row for each of them whose goal still waits or that is tabled, with that wait; the cursor visits these rows too. The waits 2h old come first there, marked `park`, with their holder and age, so a hold nobody answered still stands out (#713); your calls lead, then ROUTE's, the longest wait first. In a frame too short for all rows the parked rows fold first (`+2 more parked, still waiting`), then the ranked lanes. A parked lane whose wait is dead is closed with `fleet retire NAME --why TEXT` (ROUTE): it leaves those rows and `fleet tick`'s text table, and a reopen still resumes it. **Desks** show the last hour and 24 hours and what they do (DECIDE: its open calls). A desk has no goal, so no bar.
- **Long names** are cut in the middle (`kit-bu…ne-view`), so two lanes with one long prefix still read apart.
- **The fleet total** has the last hour and 24 hours of out and cache reads, so far (a lower bound when some row can't be read), the rest of all goals (a lower bound when some lane has no estimate), the weekly share left per account and whether the rest fits before the reset. A proxied Claude backend shows `WEEK claude proxied: no plan limit` and `fits? no plan limit to fit (proxied)`; a stale reading shows its share with `(stale: read 50h ago, before the reset)`; with no reading the line names the file it looked for (#658).
- **Unknown is `?`, never zero.** The error band, how long a lane has waited, the fleet's so far, Claude's weekly share without the status line file, and the fits line come from `lib/fleet_burn_extra.py` when it is installed; without it they are `?` and the last line says so.
- **It fits its pane** (#649): it reads the pane's width from its tty each frame and redraws at once when the pane is resized or moved (SIGWINCH), so no row wraps. Below 60 columns lane names shorten, then the bar narrows, then the 1h column goes, so the `so far+rest` label stays. `--width` overrides.
- **Color on a terminal:** the design's palette as 256-color SGR (state, bar, new data). `NO_COLOR` (any value), `TERM=dumb`, or output to a pipe or file gives plain text.
- It reads in process: no model call, no lock, and the only file it writes about a read is the error log (`info-pane-errors.log`, #991). Only two keys act, and only when you press them: Enter runs `fleet attach NAME`, `r` runs `fleet desks layout swap-route`.

**Keys** (#652). Under `--watch` on a terminal the pane takes keys, so a key typed into it does nothing by accident. The last line lists them. The pane knows it has keyboard focus from focus events when tmux's `focus-events` is on, else from tmux's `#{pane_active}` once a second, and makes it hard to miss (#717): the top row is a full-width black on yellow `FOCUSED` bar while the pane has focus (blank otherwise, so nothing moves), and the whole pane takes a deep slate background (`#18202e`; roles.toml `info_pane_tint` changes it, #726) while it is the active pane of its window, its normal background otherwise. The tint is a tmux pane style set on the info pane only (`window-active-style`), so it works over ssh and mosh and changes no other pane; it follows the active pane, so it stays when you switch to another app while the bar goes. On the fleet's own tmux socket the kit turns tmux's `focus-events` on so the bar comes and goes at once; on the default socket it leaves that server-wide option to you, and the bar follows the once-a-second check (with events on, that check still clears a missed focus-out). Piece `focusbar` in `info_pieces_off` drops the bar row. The pane sets its own tmux title to `INFO` (#659). A cursor moves over the waiting, lane and desk rows, and the lower half always shows the selected row: what it does, its phase, what it waits on, the four token kinds (`in`, `c.write`, `c.read`, `out`, side by side, never summed) for the last hour, 24 hours, so far and the rest, the projection basis in words, the p25 to p75 spread (or the phase band), and sparklines of its out tokens per hour over 12 hours and the fleet's over 24. When the frame is taller than the pane it scrolls as one list to keep the cursor in sight, and the rule over the detail shows where you are (`9-24/41`); nothing is cut.

| Key | Does |
|---|---|
| `j` `k`, Down Up | move the cursor a row (in the legend: scroll a line) |
| PgDn Space, PgUp `b` | a page |
| `g` Home, `G` End | the first or last row |
| Enter | go to the selected lane's window (`fleet attach NAME`) |
| `r` | swap ROUTE into this spot; tmux prefix `R` swaps the burn pane back |
| `?` | the legend: bar glyphs, colors, state and wait tags (`Q` DECIDE, `A` AUTH, `R` ROUTE), columns, units, keys; `?` or Esc closes it |
| `q`, Ctrl-C | ask `quit? y/n`; only `y` ends the pane |

Any other key does nothing; Ctrl-Z, Ctrl-\\ and Ctrl-S come in as plain bytes, so they can't suspend, kill or freeze the pane. The terminal mode is put back however the pane ends (quit, SIGTERM, SIGHUP). Output to a pipe takes no keys and is cut to the pane's height as before.

## Stopping or quieting the fleet (`fleet help stopping`)

`fleet help stopping` prints this comparison in a terminal.

<!-- fleet help stopping: start (written by python3 lib/fleet_stop_help.py --readme) -->

A lane is one agent session doing a piece of work; a desk is a standing session with a fixed job (ROUTE, DECIDE, OUTBOX and others). "You" means a shell of your own; ROUTE is the desk that starts and stops lanes. To compact is to shrink a conversation to a summary. Side runs are helper sessions a lane started. A held message waits in the lane's inbox. NAME stands for a lane, such as fix-login.

| I want to ... | Do this |
|---|---|
| close the laptop for a while | Run `fleet pause`, close the lid once it says SAFE, run `fleet resume` when you are back. Nothing is closed. NOT SAFE names what still runs, and the fleet stays paused. |
| leave everything open overnight at the lowest cost | Run `fleet sleep`, and `fleet wake` in the morning. Each session is compacted first, so its next turn is a small one. `--until 7am` wakes the fleet by itself. NOT SAFE names what still runs; the fleet stays asleep. |
| put every lane and desk on the new version or new settings | Run `fleet restart --all`. Each one restarts in its own conversation once it is idle. What stays busy is left alone and named; run it again later. |
| restart the computer, or shut it down for the night | Run `fleet prepare-restart`, restart once it says READY, then `fleet restore`. On NOT SAFE: if nothing was closed, `fleet resume` goes back to work; if some was, run it again, or `fleet restore`. |
| close the idle desks overnight while my lanes work on | Run `fleet night on`, and `fleet night off` in the morning. Your own working lanes keep running. |
| stop the fleet from waking anyone, without closing anything | Run `fleet pause`. `fleet resume` ends it. A session's own timer, background command or goal may still start a turn. |
| stop one lane now | Run `fleet stop fix-login`. `fleet reopen fix-login` brings it back. A message to it brings it back too. |
| put one finished lane away and keep its conversation small | Run `fleet park fix-login`. It compacts first. |
| turn one desk off until I say otherwise | Run `fleet desks off OUTBOX`, later `fleet desks on OUTBOX`. Messages wait; nothing brings it back by itself. |
| remove a lane for good | Run `fleet forget fix-login`. If it is still running, `fleet stop fix-login` first. |

| Command | Closes | Compacts first? | Conversations kept? | What still wakes a session | How to undo it | Who may run it |
|---|---|---|---|---|---|---|
| `fleet stop NAME` | that lane or desk: its pane, what it started, and its side runs (`--keep-sides` keeps those) | no | yes, with the exceptions at the end. Plain `fleet desks up` starts a stopped desk on a new conversation | a message to it; `fleet restore` for a desk, or for a worker whose goal is still active. If ROUTE or DECIDE is down, starting a new lane brings the desks up, on new conversations | `fleet reopen NAME` | you or ROUTE |
| `fleet park NAME` | that lane or desk, and its side runs (`--keep-sides` keeps those). ROUTE, DECIDE and LISTEN are never parked unless turned off; other desks only when idle parking is set. Refused while a background command runs or its PR waits on you (`--force` parks anyway) | yes (`--no-compact` skips it; an ACP lane has none). If the compact fails, the lane stays up | yes, with the exceptions at the end | a message to it; a desk parked for being idle also wakes on its own scheduled wake-ups | `fleet reopen NAME` | you or ROUTE |
| `fleet desks off DESK` | one desk (`--yes` for ROUTE or DECIDE) | yes; if the compact fails it is closed without it | yes, but an OpenCode desk with no known session, or a large Claude desk under cost mode, comes back fresh | nothing: messages are held, and restore and `desks up` leave it down | `fleet desks on DESK` | you or ROUTE |
| `fleet night on` | the night desks (OUTBOX unless `night_desks` says otherwise) and idle PR-loop lanes; stops the automatic checks of WATCH, LEARN and LISTEN | yes. If that fails, a lane stays up and a desk is closed without it | yes (a large Claude one may come back fresh under cost mode) | every other lane and desk as before, and the timer jobs. Messages to what night closed are held | `fleet night off` | you or ROUTE |
| `fleet pause` | nothing. It waits for running work, then says SAFE or NOT SAFE | no | yes | messages are held, timers and the start at sign-in start nothing. A session's own scheduled wake, its background command finishing, or a goal it is working on may still start a turn | `fleet resume`. Until then `reopen`, `desks on` and `night off` are refused | you or ROUTE |
| `fleet sleep` | nothing: it pauses the fleet and waits for running turns, then says SAFE or NOT SAFE. `--stop-wakers` also ends background commands and Monitors in Claude sessions, never one that pushes, sends or deploys | yes, each live session with a large enough context that worked since its last compact. Not an ACP lane, nor a session with typed text in its box, an open question or a background command | yes | `--until TIME` wakes the fleet by itself. Else as for `fleet pause`: a session's own scheduled wake, its background command finishing, or a message sent from outside the kit may still start a turn | `fleet wake` (`fleet resume` does the same). After a computer restart it brings the lanes back first | you or ROUTE |
| `fleet restart --all` | every live desk and lane, a few at a time, each once it is idle, and starts it again at once. One that stays busy is left alone and named; `--cut NAME` restarts that busy lane anyway, never a desk. Parked and stopped ones stay down | no | yes: each comes back in its own session, on the version installed now. One with no saved conversation is left alone | they are running again. Messages to one that is down wait, and wake it when it is back | nothing to undo. One that does not come back is named with the command to run; `fleet restart --status` shows it | you or ROUTE |
| `fleet prepare-restart` | every running lane and desk, the timer jobs and the relay agent. The tmux server stays. NOT SAFE after the first wait closes nothing; if work starts again part way, what is closed stays closed (run it again, or `fleet restore`) | no (it writes a handoff for each) | yes | nothing, also after a restart, until `fleet restore`. With `fleet login-start on`, signing in runs that | `fleet restore`. If NOT SAFE closed nothing, the fleet is still paused and restore is refused: run `fleet resume` | you or ROUTE |
| `fleet schedule stop` | the timer jobs. Lanes and desks stay up | no | yes | messages, and a `fleet tick` run by ROUTE. The jobs stay off until started | `fleet schedule start` | you or ROUTE |
| `fleet auto off` | nothing. Stops the automatic checks of WATCH, LEARN and LISTEN (`off kiro-usage` for that job) | no | yes | messages and timer wake-ups; the desks stay up | `fleet auto on` | any session, or you |
| `fleet cost-mode on` | nothing at once. Some desks are then parked after 10 to 15 idle minutes, and automatic checks stop | yes, when a desk is parked | mostly: a Claude lane over 120k tokens reopens fresh from its handoff, unless it works on an active goal | messages, INBOX's scheduled checks, and AUTH before a sign-in expires | `fleet cost-mode off` (parked desks stay parked until a message) | any session, or you |
| `fleet cleanup --apply` | quiet workers with no goal, idle desks and stalled probes; marks lanes whose pane is gone (stopped ones too) as parked; removes from the list workers parked or done for over a day, unless their goal is still active. `--kill-orphans` also ends windows and processes no lane owns | yes, except probes | yes for parked lanes. A removed lane leaves the list; its records are archived | a message to a parked lane; nothing for a removed one | `fleet reopen NAME` for a parked lane; no command brings back a removed one | you or ROUTE |
| `fleet retire NAME` | nothing: marks a parked or stopped worker as done (`--why TEXT` is required) | no | yes, with the exceptions at the end | a message to it; restore leaves it down | `fleet reopen NAME` | you or ROUTE |
| `fleet forget NAME` | nothing: takes the lane off the list and archives its records. Stop it first: `--force` leaves it running | no | not by the kit: the lane leaves the list. The conversation file stays on disk and its id is in the archived record | no message reaches it | no command | you or ROUTE |
| `fleet acp NAME stop` | the agent of an ACP lane only (no tmux pane); its side runs stay | no | yes, with the exceptions at the end | a message to it; `fleet restore` if its goal is still active | `fleet reopen NAME` | you or ROUTE |
| `fleet desks restart DESK` | one desk, once it is idle, and starts it again | no | yes | it is running again | nothing to undo; if it fails: `fleet desks up --only DESK --resume` | that desk itself, ROUTE or you |
| `fleet tmux-socket restart --apply` | the whole tmux server, with every lane and desk on it, then brings them back | no | mostly: under cost mode, or a PR list lane, one may start fresh | messages wait while it runs | if it stops half way: run the `fleet restore` line in the rollback note it names. Plain `fleet restore` brings back only desks and workers with an active goal; for others use `fleet reopen NAME` | only you, from a terminal outside tmux |
| `fleet tmux-socket move --apply` | an older fleet's whole tmux server (tmux's default one), with every pane on it, then starts the fleet on its own server | no | yes for the desks and workers it brings back, with the exceptions at the end | the desks and workers it starts again are running | if it stops half way: `fleet restore`, safe to run again. `fleet reopen NAME` for a lane left down: only desks and workers with an active goal come back | only you, from a terminal outside tmux |
| `fleet relay stop` | the link to other fleets. Your lanes are not touched | no | yes | everything on this computer | `fleet relay start` | any session, or you |
| `fleet login-start off` | nothing: the fleet no longer starts when you sign in. macOS only; on Windows it still starts | no | yes | what already runs | `fleet login-start on` | you or ROUTE |

Conversations kept, the exceptions: with cost mode on, a Claude lane over 120k tokens reopens fresh from its handoff, unless it is a worker with an active goal. A shared PR list lane (prs-authored, prs-reviewed) may start fresh even with cost mode off. A desktop lane never reopens. A lane with no session id needs `fleet reopen NAME --fresh`. Over the daily spend cap, reopen needs `--yes`.
A setting can park idle desks by itself: `[idle_park]` in roles.toml. It compacts first and a message wakes the desk again.
While idle compaction (`[idle_compact]` in roles.toml, off by default) is compacting a session, `stop`, `park`, `reopen`, `forget` and `retire` of it are refused, and `night on`, `desks off` and `cleanup --apply` may leave it up. This can last ten minutes or more. Then run the command again; for `night on`, run `night off` first.
Keep warm (`[keep_warm]` in roles.toml, off by default) stops and closes nothing: a throwaway copy of a quiet Claude session reads its prompt cache. It sends nothing while the fleet is paused, asleep or in `fleet restart --all`.

<!-- fleet help stopping: end -->

## Pause the whole fleet (`fleet pause`, `fleet resume`)

Hold everything still, for example before you update something every lane uses:

```
fleet pause --reason "updating tmux"  # wait up to 15 min for running work (--wait 30m), then SAFE or NOT SAFE
fleet pause status                    # is it on, since when, what still runs, whose messages wait; any role, --json too
fleet resume                          # undo it (--dry-run shows what would happen)
```

While the fleet is paused:

- Nothing new starts: launch, reopen, restore, start, move, update, `desks up|on|restart`, `night off`, PR loops, side runs and browser jobs are refused with `the fleet is paused`. Their `--dry-run` still works.
- No timer fires: schedule jobs, tick hooks, `wake` clocks, goal re-arms and limit resumes wait. `fleet tick` shows its table and does nothing else.
- Messages are taken as always and wait in the inbox. Nothing is typed into a lane and no parked lane reopens. After the resume each lane that got a message gets one pointer to its inbox, however many arrived. A job whose time passed runs once, not once per missed time.
- An approved outbox send that has not started is refused, and nothing sends it later by itself: OUTBOX runs it again after the resume, with the usual checks on the approval's age and the chat's newer messages. The same goes for a hand press (`hand-begin`). One that began before the pause can still be closed with `hand-sent` or `hand-cancel`.

`fleet pause` never stops anything. It waits for work that already runs, then prints `SAFE` (exit 0) or `NOT SAFE` (exit 3) with each thing by name: an open turn, a dialog on screen, a background command, a kit test slot and its queue, a schedule job, an outbox send, a hand press OUTBOX has not closed, a sign-in or a held auth lock, a lane that is just starting. When the time limit ends the waiting, the pause stays on. A lane whose state can't be read counts as still running.

Running either command twice is fine. When one dies halfway, `fleet resume` clears what is left, and the next tick sends the pointers it still owed. If `pause.json` is damaged, the fleet counts as paused: sends, starts and wakes stay held, reading works, `fleet pause status` says so, and `fleet resume` clears it. While a pause is on, `fleet ls`, `fleet tick` and the info pane show a PAUSED line. Only ROUTE or you can pause or resume (issue #1053).

Resume and restore start desks first, then workers in groups of four. Set `FLEET_RESUME_WAVE_SIZE` to change the group size. Before each group the kit waits up to 30 seconds for one-minute load to fall to twice the CPU count or lower (`FLEET_RESUME_LOAD_WAIT`). It checks for live panes and expected active goals for up to 15 seconds per group (`FLEET_RESUME_WAVE_WAIT`). A missing goal gets one retry at an idle, empty prompt and another check. Check warnings before using the printed recovery command. Existing waits still need their own answer.

A CLI can still start a turn when its own background command finishes. Pause provides no quota or per-turn audit. To resume early, use ROUTE or your own shell.

### Restart every desk and lane in place (`fleet restart --all`)

```
fleet restart --all --dry-run          # what would restart now, what it would wait for, what it leaves alone
fleet restart --all                    # waits up to 15 min for the workers to be idle (--wait 30m), and at least 5 min for each desk
fleet restart --all --cut NAME,NAME    # these workers may be cut in the middle of their work
fleet restart --status                 # where the run stands, or how the last one ended
```

Every live desk and lane stops and starts again in its same conversation, on whatever CLI it runs, on the version installed now. Use it after an update of a CLI or the kit, or after a change of settings. Nothing runs it by itself, not even after an update. Only ROUTE or you can run it (issue #1063).

- The workers go first, a few at a time (`--batch 4`): the kit waits for the load to fall and for the goals to run again before the next few. Then the desks, one by one, ROUTE last. When a lane runs the command it goes on in the background, that lane comes last of all, and it should end its turn. The log is `$FLEET_STATE/log/restart-all.log`.
- A lane is restarted only when it is idle. What still works when the wait ends is left alone and named: a turn, an open question, text in the input box, a background command, a side run, a push, an outbox send, a sign-in, a test slot, a browser job. `--cut` allows cutting a worker's work, never an outbox send, and never a desk.
- A lane whose goal ran goes on with it. Where the CLI does not bring the goal back by itself, the kit types it again in a Claude, Codex or Kiro pane, and names any other lane. If the goal runs again and then stops by itself, that is named and it is not armed once more. Kiro works on a goal, and on any other workflow, in a child session. That counts as work, and so does a record of it that can't be read; after `--cut` such a goal is named, since Kiro does not record that it was cut. For the same reason a workflow that was interrupted can hold its lane back in every later run: `--cut NAME` restarts a worker then, and a desk needs a new conversation. One whose goal waits, or that has none, comes back at an empty prompt; a worker takes no turn then unless a message waits for it, a desk reads the news of its restart. Parked and stopped lanes stay as they are. The schedule, the watchers and the relay agent go on. A relay agent that hangs on a worker is ended with it, and the next `fleet tick` or the schedule starts it again.
- Never restarted, and listed with the reason (this does not change the exit code when it is so at the start): a desktop lane, a lane with no session id or no saved conversation yet, one with an open CLI move, one whose CLI runs another session than the roster has, one that runs in no pane of the kit, one whose launch was never confirmed, and a Kiro lane while Kiro is signed out.
- A worker that does not come back is tried once more, then it is named, like a desk that does not, with its CLI and session id, and the rest goes on. Its conversation is kept: `fleet reopen NAME`, a message to it, or the next run starts it there.
- A lane that runs, but whose start was not confirmed, may show a sign-in or an empty conversation. It is named, and the run types no goal, news or wake into it: its messages are in its inbox. A message sent to it later wakes it as usual. Look at it, then run `fleet stop NAME`, then `fleet reopen NAME`. That also works when the roster lost its session id, which a sign-in screen can do: the run has it on record. The next `fleet restart --all` then gives it what it was still owed.
- Kiro was not tried live; Claude Code, Codex, OpenCode and agy were. An idle Kiro lane should resume its own session like the others. While Kiro is signed out (`kiro-cli whoami`), or when that can't be told, its lanes are left running and named, also by `--dry-run`, since a restart could end at a sign-in screen. The same goes for an agy lane in tmux whose role guard can't answer: its start would be refused.
- A message to a lane that is being restarted waits in its inbox, and the lane is woken for it once it runs again. A wake that fails is tried once more at the end, and then named. If the lane does not come back, the message stays in the inbox. A `fleet pause` in the middle ends the run after the lane at hand: `fleet resume` wakes who has a message waiting, and the next `fleet restart --all` goes on with the rest and checks the goals. Until the run is over, `fleet resume`, `fleet restore` and `fleet prepare-restart` are refused.

It exits 0 when every one is back, 3 when some were left alone, a goal was not confirmed or a lane could not be woken, 1 when one did not come back. If the run is interrupted or dies halfway, run it again: it starts what is down first, and within two hours it does not restart again what is back. A lane that somebody reopened and then stopped in between stays down and is named. It refuses while the fleet is paused or while a computer restart is open. It also refuses, before anything stops, when a mistake in roles.toml could hide an `[mcp_deny]` entry, since no worker would start again; `fleet prepare-restart` does the same. One desk: `fleet desks restart DESK`.

### Put the whole fleet to sleep (`fleet sleep`, `fleet wake`)

For the night, or any long break: a pause in which every session is already compacted, so the first turn after it re-reads a short summary and not the whole conversation.

```
fleet sleep --dry-run          # what would happen to each session; changes nothing
fleet sleep                    # pause, wait up to 15 min for running turns (--wait 30m), compact, then SAFE or NOT SAFE
fleet sleep --until 07:30      # the same, and it wakes by itself then (8h, "tomorrow 9am" or an ISO time work too)
fleet sleep --status           # asleep or not; turns and tokens per session since then, and what woke it (--json too)
fleet wake                     # end it; fleet resume does the same on a sleeping fleet
```

- Everything `fleet pause` holds is held. Then each live lane and desk is compacted the way `fleet park` does it, and its own transcript has to show it. ROUTE and DECIDE come last, and a session that asked after all others, once its turn has ended.
- Nothing is cut or typed over. A session with typed text, a dialog, a background command, or no sign of a finished compact, and every ACP lane (it has no box to compact from), is left as it is and named with the reason; the others go on. `NOT SAFE` (exit 3) lists them, and `fleet sleep` again tries only those.
- `SAFE` rests on one last look at every session, after all the compacts: one that did something meanwhile, or started late, gets another try, and past the bound it is left and named.
- A small session (under 50,000 tokens, `FLEET_SLEEP_MIN_CONTEXT`) or one that did nothing since its last compact is skipped and named. A session compacted with something open (an unread message, a question, a standing instruction someone typed) is named with that.
- What can still wake a session is named: a background command or Monitor that ends, a timer set inside the session, a message sent straight to a Claude session from outside the fleet. `--stop-wakers` ends the commands and Monitors it can match for certain, and the wake tells each session what was stopped so it can start them again. A command that ended while a process it started runs on is named with that process, to you and to the session.
- A tabled reminder that falls due while the fleet sleeps is listed first; it comes after the wake.
- `--until`: a small process waits, and on macOS a temporary LaunchAgent does too, so the wake outlives a dead process and a computer restart (you have to be signed in). Only one of them fires. A Mac that is itself asleep at that time wakes the fleet when it is next up. A wake by hand, a finished timed wake and a sleep that is gone all remove the agent; one that can't be removed is named.
- A timed wake that fails is tried five times over about an hour, and the fleet stays paused until one works. The first failure and giving up each show a notice on your screen (a tmux message, and a macOS notification) with the reason and the command to run. Until the fleet is awake the same line is on top of `fleet ls`, `fleet tick` and the info pane, and in `fleet pause status` and `fleet sleep --status`: `WAKE FAILED, run: fleet wake. ...`, or `WAKE LATE` when the time has passed and no wake is at work, or one has hung for over an hour. The lanes a wake left down are in `fleet sleep --status` afterwards, each with the reason. No lane is woken to pass it on, DECIDE included: the pause holds for all of them.
- Killed at any point, run it again. A `fleet wake` ends a sleep that died, takes a `/compact` it typed and never sent out of the box, and still tells each session what `--stop-wakers` ended. After a wake that was cut short, `fleet sleep` changes nothing until `fleet wake` has finished it. When another pause holds the fleet by then, the wake says so instead of OK.
- After the wake each session goes on in its own conversation, and only those with a message, with a background task that was stopped, or told to come to a stop (`--tell`), get their one pointer. After a computer restart `fleet wake` brings the lanes back first (it names a desktop lane or one with no session id, which can't come back), and `fleet sleep` changes nothing until it has. A desk that was turned off or idle-parked meanwhile, and a lane parked for the night, stay down and are named. So is a lane that is down while its goal waits for the resume: the resume starts no lane that is down, a message from ROUTE does.
- Tokens that can't be read show as unknown, never as 0.
- Who may start it: ROUTE, or you in your own shell. In DECIDE, type "put the fleet to sleep": only a plain request counts, never a question or a line from another session, and DECIDE hands it to ROUTE, since a transcript can't prove for certain that a person typed it. "Wake the fleet" works from DECIDE itself.

### Restart the computer, or shut it down for the night (`fleet prepare-restart`, `fleet restore`)

```
fleet prepare-restart --dry-run   # what still runs, and what it would stop
fleet prepare-restart             # pause, wait up to 15 min for running work (--wait 30m), write it all down, stop the fleet
# now restart the computer yourself, or shut it down; later sign in, open a terminal
fleet restore                     # exactly what ran comes back, and the pause ends
```

It is the same for a restart and for a computer that stays off for a night or a week: the record and the pause don't run out. Work you put off with `fleet table work` that came due meanwhile comes back once, and a desk's timed wake counts from its new start. `fleet prepare-restart` never restarts the computer or turns it off. It pauses the fleet first. If the initial wait ends with work still running, the command prints `NOT SAFE` (exit 3) and leaves everything paused and running. A later safety check can stop the shutdown partway through. Wait for `READY` before you restart it or turn it off. Then wait and run it again, run `fleet resume` to go on working, or name what may be cut: `--cut NAME,NAME`, with the names the `LEFT` lines show. A lane that can't come back by itself (a desktop lane, one with no session id yet) has to be named too. An outbox send can't be cut: it ends by itself within minutes.

A plain pause keeps the relay up. Restart preparation tells connected peer fleets this fleet will be away. Add `--until 2027-01-02T03:04:05Z` for an expected return time. Restore sends a return notice. Neither notice includes the pause reason or worker names. A relay failure produces a warning and work continues. Queued notices may arrive together after an outage.

When it is safe, it writes a handoff for each lane and desk that runs and a record of the whole fleet (`$FLEET_STATE/restart/record.json`: session, goal, parked or live, window name, order and layout, inbox count), then stops the workers, the desks, the schedule and the relay agent, ROUTE last. If a handoff fails, the fleet stays paused and nothing stops. The pause refuses new release gates, test slot requests and locks. Existing test waiters keep their place. Run by ROUTE it goes on in the background, with a log at `$FLEET_STATE/log/prepare-restart.log`. If it dies halfway, run it again, or run `fleet restore`: the record is complete before the first lane stops.

`fleet restore` with a record open starts the lanes and desks that ran, each on its own session with its goal. Parked lanes stay parked and stopped ones stay stopped during the comparison. Afterward, a held message can reopen its recipient as usual. Then it compares the fleet with the record:

- Equal: the workers' windows go back to the order they had, the pause ends and messages that waited go out, one pointer per lane. A lane whose work you cut is told what was cut, for example that its place in the kit test queue is gone.
- Not equal: exit 1 with a line per difference. The record and the pause stay. Fix the cause and run it again; it starts only what is missing. A run that was killed can be run again the same way: when a desk that runs is not in its recorded window, `fleet desks up` runs to finish placing it. When every desk runs where it belongs, none is touched. When the start at sign-in already runs it, yours waits for that one. `--without NAME` leaves that lane down and keeps its unread messages without waking it. `--drop-record` puts the record aside (the fleet stays paused until `fleet resume`).

Any role may read `fleet restore --help` and `--dry-run`, and the same two of `fleet prepare-restart`, as the whole command. A Kiro or agy lane is refused those four and reads `fleet help restore` and `fleet help`. `fleet ls --alive` lists only the lanes that run, to compare before and after.

A power cut leaves no record. The start at sign-in, or `fleet restore`, then brings back the desks, and `fleet restore` the lanes with an active goal. Reopen any other lane yourself with `fleet reopen NAME`.

A lane that never had a turn has no conversation to bring back, so it starts on its first message again. Text in an input box that was not sent is lost; the lane is named as `LEFT typed` before that.

### Start the fleet when you sign in (`fleet login-start`)

Off by default. On macOS `fleet login-start on` writes a LaunchAgent that runs `fleet start --at-sign-in --once` at each sign-in; `off` removes it, `status` says which. With two fleets on one machine each has an entry of its own (#1137). After `fleet prepare-restart` it runs `fleet restore` for you. A paused fleet stays paused and gets nothing started. Otherwise the desks that ran come back, then the schedule and the relay agent; workers stay down until you run `fleet restore`. Its log is `$FLEET_STATE/log/start-at-sign-in.log`. On Windows the setup does this already (#1028). On Linux let your init system run `fleet start --at-sign-in`.

## Desks off and night mode (`fleet desks off`, `fleet night`)

Turn one desk off until you turn it back on (issue #268):

```
fleet desks off OUTBOX --why "quiet tonight"  # parked; desks up, restore, tick and messages leave it down
fleet desks on OUTBOX                         # back in its own window on its own session, pointed at its inbox
fleet desks off-list                          # which desks are off
```

An off desk is not just parked: a message to it is written to its inbox and queued, with no reopen, and `fleet reopen` and `fleet desks up --reopen` refuse it and name `fleet desks on`. `fleet tick` sends it no `cron:` or `expiry` wake. `fleet desks status` shows `off since HH:MM`. ROUTE and DECIDE need `--yes`, which prints a WARN line: with ROUTE or DECIDE off, `fleet launch` still goes ahead (it warns that the desk is off and its messages queue, and runs `fleet desks up` only for a desk whose pane died, never for an off one). `off` compacts the desk first; when the desk is busy (text in its input box) or the compact is not confirmed within `FLEET_DESKS_OFF_COMPACT_WAIT` seconds (default 120), it parks it without the compact and says so. (#279)

A retired desk (WATCH, LEARN, LISTEN or BROWSE with `"retired": true` in `desks-off.json`) stays down the same way, and `fleet desks on` refuses it. Its messages, and the answers to calls it asked, go to the desk that took over: ROUTE for WATCH and BROWSE, DECIDE for LEARN, INBOX for LISTEN (DECIDE when INBOX is off or missing). The message ends with a line that names the desk it was sent to, and the sender is told where it went. For BROWSE that line also names `fleet browser-job request --text TEXT`.

Night mode (issue #269) uses that switch for the quiet hours, and never changes a model:

```
fleet night on [--desks OUTBOX,INBOX] [--dry-run]  # night desks off, idle pr-loop lanes parked, WATCH/LEARN/LISTEN auto off
fleet night off                                    # brings back exactly what `on` took down, on their own sessions
fleet night status [--json]
```

The night desks default to OUTBOX, plus an old WATCH, LEARN or LISTEN the fleet still runs because `fleet update` has not moved it yet (#587); `night_desks = []` means none. INBOX runs through the night unless `night_desks` names it (roles.toml `night_desks`; ROUTE, DECIDE and AUTH are never night desks). A pr-loop lane is parked when nothing in its inbox is unread under an hour old, no background command runs in its session and it has been quiet for `night_lane_idle` (default `15m`); a busy one stays up and the run says why. A message to a night-parked lane waits in its inbox until morning. `off` leaves alone a desk that was already down before `on`, or that someone turned back on or off by hand meanwhile, and keeps any `fleet auto` change made overnight. `fleet ls` shows `night mode: on` while it lasts.

## What runs overnight (`fleet overnight`)

What will do work, or may, before morning, in one read (#642). Any role can run it: it changes nothing, makes no model call and sends no message.

```bash
fleet overnight                  # until the next 08:00 local time
fleet overnight --until 06:30    # the next 06:30; also a span (8h, 90m, 1d) or an ISO time with a zone
fleet overnight --json           # the same facts for other tools; null is unknown, never 0
```

It shows each desk (live, parked, off and by whom, not launched; its `idle_park`; whether it is a night desk), night mode and what `fleet night on` would change right now (its dry-run plan), each lane with its goal state, the open items its goal file waits on (`Q<n>` on DECIDE, `A<n>` on AUTH, `R<n>` on ROUTE) and whether `fleet tick` has it due to park, the tabled calls and work that come back before `--until` (an event trigger returns at no known time, so it is listed as "on event"), the timer jobs with each one's next run and how many runs fall before `--until`, the probe targets with their next due time, the last hour and 24 hours of tokens per lane and desk from `fleet burn`, and the box's own scheduled jobs (launchd agents on macOS, systemd user timers on Linux: those that fire before `--until`, plus any kept alive all the time).

## Timer jobs (`fleet schedule`)

On a 1.x kit a background loop in the tmux session `<fleet session>-bg` runs the jobs that need a timer, with no desk and no model:

| Job | Runs | Every |
|---|---|---|
| `pr-lanes` | `fleet pr-lanes sync` | 180 seconds (`intervalSec` in `$FLEET_STATE/pr-poller/schedule.json`, 30 to 86400) |
| `pr-poll` | `fleet pr-loop poll once`, after that sync; not without `watch.json` | the same |
| `pr-new` | `fleet pr-loop find-new`; does nothing while PR lanes are off. Without `watch.json` it asks which repos to follow (below) | `prSweep.everyMin` minutes (15) |
| `learn` | `fleet learn sync`; does nothing while LEARN auto is off, which is the default until `fleet decisions lessons on` | 30 minutes |
| `decisions` | `fleet decisions upkeep` | 180 seconds |
| `calendar` | `fleet inbox calendar busy`: writes `calendar/busy.json` from the accepted calendar sources; with none on it does nothing ([Calendars](#calendars-596)) | 300 seconds |
| `calendar-forward` | `fleet inbox calendar forward`: opt-in, off by default; sends scrubbed calendar records to the primary fleet's INBOX ([docs/calendar-forward.md](docs/calendar-forward.md)) | 300 seconds |
| `kiro-usage` | `fleet burn kiro record --if-older 840`: Kiro's plan reading for the info pane's view 5 (`kiro-cli chat --v2 --no-interactive /usage`, no model turn); does nothing with no Kiro lane or role; `fleet auto off kiro-usage` makes it do nothing | 15 minutes |
| `tick-hooks` | `fleet tick --hooks-only` (#787): the clock work that used to wait for ROUTE's tick. The roles.toml `wake` (`cron:D`, `expiry`) and `register_renew` hooks, the overdue wake WARN (also sent to ROUTE, once until a wake fires), the RECHECK of holds on ROUTE 2h old and the relay agent restart. No table and no park; it shares `wake.json`, the hooks lock and the recheck lock with `fleet tick`, so nothing goes out twice | 120 seconds |
| `idle-compact` | `fleet idle-compact tick` (#1062), every 2 minutes, only while roles.toml `[idle_compact]` names a time for some role: compacts at most one idle session a run ([Idle compaction](#idle-compaction)) |
| `keep-warm` | `fleet keep-warm tick` (#1076), every 2 minutes, only while roles.toml `[keep_warm]` names a time for some role: reads the prompt cache of each Claude session that was quiet that long, one after the other ([Keep warm](#keep-warm)) |

```
fleet schedule status [--json]   # is it running, and each job's last run; exit 1 when it is down or a job's last run failed
fleet schedule stop              # ends it and its running jobs; it stays down until start
fleet schedule start             # starts it, also after a stop
```

`fleet tick` and `fleet desks up` start it when it isn't running, so after a reboot it comes back with the first of them. It waits while WATCH, LEARN, LISTEN or BROWSE is in the roster and not retired, because those desks do this work themselves. Only ROUTE or you can start or stop it. Each job has its own time limit, and a job that hangs or fails doesn't hold up the others. After three failures in a row ROUTE gets one message, and for `pr-lanes`, `pr-poll` and `pr-new` DECIDE gets it too. The next one comes only after the job has worked again.

On a fleet with no `watch.json` that never used PR lanes (a 1.0 fleet that never listed repos), `pr-new` still runs. It searches your open PRs with `gh` (authored, review requested, reviewed), reads none of them, and opens one DECIDE call that offers the repos they are in. The first accept writes `watch.json` with those repos and turns PR lanes on. It can come from your own shell (`fleet pr-loop repos accept owner/repo`) or from DECIDE passing on your answer to the call. `pr-poll` stays off until `watch.json` exists, and the sweep acts only on repos you listed. With `gh` missing or signed out (`gh auth token` finds no token), `pr-new` skips quietly and exits 0. Any other `gh` failure, such as a config `gh` can't load, exits 1, so the timer reports it. A box that used PR lanes before and lost `watch.json` is left broken: the file is not made again.

## Lifecycle

ROUTE keeps the fleet small by parking lanes that are finished and bringing them back when needed. `fleet tick` shows who is due; it changes no lane, and with a `roles.toml` it also runs the `wake` and `register_renew` hooks after the table (`--no-hooks` skips them). `fleet tick --hooks-only` runs only those hooks, the RECHECK of holds and the relay restart, with no table; the schedule runs it every 2 minutes (#787). Neither reads the whole roster's transcripts each time (#1204): what a parked or closed lane's files said is kept in `$FLEET_STATE/tick-cache/` and counts only while those files (inode, size and times) and the kit itself are the same. A live lane is always read, and so are the goal and the activity of any lane with a live pane. The folder can be deleted at any time.

`fleet tick` also ends with one browser line, `chrome tabs: N (agent A, other B)`, read from Chrome's DevTools list at `FLEET_CDP_URL` (default: cdp-toolkit's default endpoint, else `http://127.0.0.1:9222`, pages only; "agent" means cdp-toolkit recorded opening the tab; since cdp-toolkit 3.12.0 that includes the tabs of a server with `CDP_HIDDEN_TABS=1`). Above `FLEET_TAB_WARN` (default 50) it adds a WARN line. If Chrome is down it prints `chrome tabs: unavailable` and tick carries on. It only reads; it never opens or closes a tab.

| Tier | Meaning | Roster `status` |
|---|---|---|
| LIVE | pane alive, recently active | `live` |
| IDLE | LIVE with nothing happening for 10 minutes; only a label in `fleet tick`/`fleet ls`, nothing is stopped | `live` |
| PARKED | compacted, then CLI stopped (C-c twice, `FLEET_PARK_CC_GAP` (1 s) apart, SIGTERM after `FLEET_PARK_WAIT`; an ACP lane has no pane, see Stop and park of an ACP lane), window gone, entry and session kept, resume command saved | `parked` |
| DONE / archived | finished for good; kept in the roster file and in `archive/roster-<ts>.json` copies | `done` / `archived` |

- **Park** a worker when its goal is achieved, or its goal was stopped for more than 10 minutes. Never park route or decide (or a roster entry still carrying a retired role). auth, watch, learn and browse are parked only when the box's `roles.toml` sets their `idle_park` ([Per-role settings](#per-role-settings-rolestoml)); with no file or `off`, `fleet park` refuses a standing desk outright, as before. A worker with no goal is parked only by the orchestrator's decision. An unread inbox message younger than 1 hour blocks a park (so does a background command still running in a Claude worker, #390).
- **Compact before park.** `fleet park` types `/compact` into the lane (an OpenCode v2 lane is asked through its server's API, #389) and waits (up to `FLEET_COMPACT_WAIT`, 600 s) for the CLI's own record of a finished compaction: a `compact_boundary` line in the Claude transcript, a `compacted` line in the Codex rollout, a completed `summary` message in the OpenCode session (v2: a completed `compaction` message), a `tombstone` line with `kind` `summarization` in the Kiro session's `messages.jsonl`, a `SYSTEM` `CHECKPOINT` row starting `# Resuming from a compaction` in the agy conversation's `transcript_full.jsonl` (PROVEN agy writes it on `/compact`). Only then does it stop the CLI, so a reopen resumes the compacted context. On Kiro, typing `/compact` opens its slash-command menu with the cursor on the menu row; the typer reads that screen as our own command still in the box, sends one Enter, and on a retry that finds the menu already up sends only its Enter (issue #316). If no record appears, or the transcript can't be read, it refuses to park and leaves the lane running. When the CLI itself reports the compact failed, park refuses at once with that reason (`FAIL compact of NAME failed: <reason> (<cli> reported it)`) instead of waiting out the bound (#604). Each read checks the finished-compaction record first, then failures counted from just before `/compact` was typed, so an old one does not count: Kiro's `Compaction failed` row on the pane (reproduced: Kiro writes nothing to `messages.jsonl` when it fails; the row is a toast that the next key dismisses and the next failure draws again, so a toast already up when park types is left out of the before count), Claude's `Not enough messages to compact.` or `Error during compaction` (a `local_command` record in the transcript, or the pane row), Codex's `Error running remote compact task` on the pane (from the binary, not reproduced), and an OpenCode summary message with `error` set, which no longer counts as a finished compact. agy shows no failure the kit knows of, so it still waits out the bound. A Kiro session with no turns yet ignores `/compact` silently, which also waits out the bound; `--no-compact` parks it. A live Claude lane whose process now runs another session id than the roster's (after Claude's "Copy to <account> and continue", `WARN session changed` in `fleet tick`) is refused at once, before anything is typed, with `FAIL session changed: ...` naming both ids: its `/compact` would land in the new session, which the roster's transcript never shows, so park used to wait out the whole bound with nothing on screen (#359). `fleet park NAME --no-compact` parks without compacting. The roster keeps `compactedAt` next to `parkedAt`. PROVEN on Claude, Codex, OpenCode and Kiro, and for agy by the kit's live proof run (`fleet park` compacted, then `fleet send` reopened the same conversation id and the lane answered on it): after a compacted park, `fleet send` reopened the same session id and the lane named the word it had written before the compact.
- **A lane with a goal file and no session on this computer** (one moved here from another computer; its row has `startFromGoal`) starts fresh on its goal, by `fleet reopen NAME` (with or without `--fresh`) or by a message to it (#1011). Its first note, `$FLEET_STATE/handoff/NAME.md`, names the goal file and the inbox; a message stays there unread until the lane reads it. Nothing starts, and the reason is printed, while the fleet is on hold (`fleet schedule stop`), when the lane's folder is not on this computer, or when the goal file fails `fleet-goal check`. Ending the hold starts nothing by itself: reopen the lane or send it a message, and it reads what waited. A first start that fails leaves the lane parked to try again: on a new computer that is usually Claude's workspace-trust dialog for a folder never opened there, and the printed line names the command that trusts it. A lane that did run here and lost its session id is refused as before.
- **Reopen** (`fleet reopen NAME`) resumes the same session id by default; a desk comes back into its own desk window. `--fresh` starts a new lane from a handoff, and is for a reason only: context too big, transcript missing, or stale. If `$FLEET_STATE/handoff/NAME.md` is absent it is generated from the transcript (`fleet handoff NAME`).
- **Move** (`fleet move NAME --cli codex --dry-run`) shows the source, destination, goal file and return command for a parked tmux worker. Drop `--dry-run` to start the destination under its own CLI defaults. Fleet generates a fresh transcript handoff and keeps the lane name, goal file, inbox and open calls. Incoming messages queue while the destination starts. The roster points to it once the goal is proven active.
- **Return** (`fleet move NAME --back`) resumes the saved session and points it at a handoff from the CLI it just left. Park the worker before each move. If a launch or its goal proof fails, Fleet keeps the source parked and reopenable. If the command was interrupted, run `fleet move NAME --recover` to remove the incomplete destination or finish cleanup after a committed move. ROUTE or the human runs moves and recovery. Claude, Codex, OpenCode v1 (`opencode`), Kiro and agy are supported. For moves, the destination for a worker with a recorded browser or Monitor requirement must be Claude. For older lanes, check the brief for those requirements before moving. OpenCode v2 requires the launcher and goal proof in #398.
- **Cleanup** (`fleet cleanup`, dry run) reports goal-less workers quiet for more than 2 hours, tmux windows with no roster lane, roster entries whose pane or pid is gone, and CLI processes naming a lane with no pane (by argv, or a live Claude process whose `sessions/<pid>.json` carries the lane's name). `--apply` parks and marks the first and third and archives the roster first; `--kill-orphans` is needed to kill the others. Section (6) lists side runs (`ORPHAN-SIDE S3 parent=L pid=1234 age=41m bound=30m why=parked`) whose parent is parked, done or gone, or that outlived their bound; `--apply --kill-orphans` kills them. Section (7) lists `STALE` worker rows: status parked or done, pane gone, goal stopped, achieved or absent, and silent for more than `FLEET_STALE_SECS` (default 86400); desks and other roles are never listed, and `--apply` forgets each one like `fleet forget` (archived under `archive/forgotten/`). `fleet park` and `fleet stop` kill the lane's running side runs first (`--keep-sides` leaves them alive as `orphan`).
- **Stop** (`fleet stop NAME`) records the pane's process tree and the roster pid, kills the pane, waits `FLEET_STOP_WAIT` (5 s), then sends SIGTERM and, 2 s later, SIGKILL to any process from that tree that is still alive with the same command line. A CLI that ignores the pane's SIGHUP, such as Claude stuck at its workspace-trust dialog, no longer outlives the stop and blocks the next launch with "already live". Every lane's window script logs `NAME wrapper got SIGTERM` or `NAME wrapper got SIGHUP` to `fleet.log` when it is signalled, so a lane killed together with its CLI still leaves a line. Bash runs that trap only after the CLI exits, so a normal stop or park logs `wrapper got SIGHUP` too. For every CLI, park ends the processes of the lane's own pane tree before it says OK and fails naming any that survive. A pid from a pane that already died is never used, because another process can hold it by now.
- **Stop and park of an ACP lane** (#494). An ACP lane has no pane, so `fleet stop NAME` and `fleet park NAME` end its host and its agent instead. Park does not compact an ACP lane, and `FLEET_PARK_WAIT` does not apply to it. The host first gets its stop verb (SIGTERM if it does not answer) and `FLEET_ACP_STOP_WAIT` (5 s) plus 7 s for its own shutdown plus `FLEET_STOP_WAIT` (5 s). Then the agent's whole process group gets SIGTERM and SIGKILL, and the host SIGKILL if it is still there. Every signal goes only to a process the kit has confirmed as the lane's (by the host's answer, the session's lock or the process start time). Both commands say OK only when nothing of the lane runs any more. Otherwise they fail and name what still runs, and park does not mark the lane parked. With a host that can't answer, stop can take about 47 s and park about 41 s (worked out from the wait limits in the code, not measured), plus side runs. Both refuse, also with `--force`, while the lane is handed off to its native TUI (`fleet acp handoff`). Both also refuse when a running process could be the lane's but can't be confirmed, for example a host from before #494 whose session is unknown: they name its pid and end nothing, so end it yourself and run the command again. A lane already marked parked gets the same check, so a host or agent a failed reopen left behind is ended. Side runs of the lane are ended only when their saved pid and start time still match, never by a reused pid.
- **OpenCode lanes: park needs the session** (#479). Park saves the lane's session id so a reopen resumes it. When the launch found no id, `fleet tick` and `fleet park` look again, and record a session only when it is provably the lane's own. If the lane's OpenCode server does not answer, park waits up to `FLEET_OPENCODE_SID_WAIT` (60 s), then refuses and names `--force`, which parks without the id (a reopen then needs `--fresh`). A night park (`--night`) never parks without it. `fleet tick`, `fleet cleanup` and the idle park judge an OpenCode lane by its server, in every directory the server has loaded and through its v2 API too. An answer they can't read counts as a running turn, never as idle.
- **Restore** (`fleet restore`, `tafk restore`) brings a fleet back after a mass death, such as every lane SIGTERMed at once by one bad `pkill`. In order, it: (1) writes the handoff of each dead desk whose `handoff/NAME.md` is missing or older than its Claude transcript; (2) runs `fleet desks up --resume --handoff $FLEET_STATE/handoff` with the cli and dir from ROUTE's roster row, so each desk resumes its own session id and keeps its own model; a desk with no session left to resume starts a new one on its handoff; (3) parks (`--no-compact`) and reopens each worker whose status is live, whose goal is active and whose pane is dead, so it resumes its own session id. Parked, done, achieved, stopped and live lanes are left alone, and so are desks a `roles.toml` leaves out or has idle-parked. A live pane whose recorded CLI pid is gone (a restarted tmux server hands out old pane ids again) is reported, never touched. Each lane line in the plan carries its last `fleet.log` line, so you can see how it ended: `wrapper got SIGTERM`, `wrapper got SIGHUP`, `exited rc=`, `stopped` or `parked`. `--dry-run` prints the plan and writes nothing. The command is safe to rerun: a roster `restorePending` marker lets a rerun finish a lane that was parked but not reopened. It ends with `fleet ls` and exits nonzero when anything was left undone. Only ROUTE (or the human) runs it.
- **Forget** (`fleet forget NAME`) archives one roster row with its inbox and cursor under `$FLEET_STATE/archive/forgotten/` and drops it, for a lane that is gone for good (a retired desk such as ORCHESTRATOR or DECISIONS, which `fleet tick` marks `forget` once its pane is dead). It refuses a lane whose pane is alive unless `--force`.

**One line per lane** (#430). `fleet lane-view` is a read-only list of the live lanes, with each lane's task, next action and observed state: working, waiting, stuck, idle, starting or unknown. `--full` adds the reason, the goal's progress and the side runs. `--json` prints the records without the side runs. The state comes from the lane's pane or ACP host, not from how long it has been quiet, and a waiting goal names the call or PR it waits on. A live tmux lane on OpenCode, Kiro or agy shows unknown unless its goal is waiting. Values that look like credentials are masked. It lists lanes only, never a standing desk, not even a broken one (#995).

**One line per desk** (#995). `fleet desk-view` is the same list for the standing desks: every desk this box has set up, healthy or not, as live, parked, stopped, stuck (at a dialog, or its agent failed), off or unknown. A desk that should be up and is not comes first, marked `!`, with the reason. A live one shows what it is doing, its task and its unread messages. It takes the same `--full`, `--json` and `--width N`, and only reads. `fleet desks status` uses the same rules for up and down but prints one plain line for every desk, set up here or not, plus the automation switches; desk-view leaves out a desk the box does not use and looks inside a live one.

### Verify a parked worker's first CLI move

Use `fleet ls` to record the lane's current session ID and confirm its pane is dead. Check the dry run for the goal path and destination, then move it.

```sh
fleet move NAME --cli codex --dry-run
fleet move NAME --cli codex
fleet ls
fleet tick --json | jq '.[] | select(.name == "NAME") | {cli, paneAlive, goalState, session_id}'
```

Look for the same lane name, a new Codex session and `goalState: "active"`. A message sent with `fleet send NAME "Read your lane inbox and confirm receipt"` should reach that session. To return, wait for the turn to finish, run `fleet park NAME` and then `fleet move NAME --back`. Check that `fleet ls` shows the original session ID and that `handoff/NAME.md` under the fleet state directory includes work from the Codex session.

## Who opened this PR

`fleet who-opened` traces a PR to the lane session and transcript behind it, from a private ledger on this box
(`$FLEET_STATE/pr-ledger.jsonl`, mode 0600, never pushed), so no session id has to go into a public commit or PR
(issue #213):

```bash
fleet who-opened acme/widgets#42         # or the PR URL
# acme/widgets#42  https://github.com/acme/widgets/pull/42
# opened by: lane fix-42 (claude)  session 1111...  [hook 2026-01-02T03:04:05Z]
#   transcript: ~/.claude/projects/<project>/1111....jsonl
fleet pr-ledger backfill                 # read Claude Code's transcripts for PRs the lanes missed now (fleet tick does it daily)
fleet pr-ledger record https://github.com/acme/widgets/pull/43   # by hand, for a PR the hook or shim missed
```

- Lanes of every CLI record through a `gh` shim (issue #232): every lane's launch script puts
  `lib/pr-shim` first on PATH. That `gh` runs the next `gh` on PATH (your own gh wrapper included, same args and env),
  passes stdout, stderr and the exit code through, and on a `gh pr create` that exits 0 records the PR URL with the
  lane name and its session id. It records when `gh` ends, so a create that Claude moved to the background gets its row
  too, also when the turn or the session ended first (issue #1094). A create that failed gets none. Every other command and a shell outside a lane get the real gh untouched (while PR lanes are on, the shim first refuses a write to a PR another lane owns, see below). One more exception (issue #1192): a lane's approval, or request for changes, on a GitHub PR needs your recorded yes for that PR, that act and its current commit. One yes covers one review. Comments, replies and your own shell are not checked. It is a check on the normal way of posting, not a wall. Claude
  lanes also have a PostToolUse Bash hook for a create the shim did not see (`gh` by its full path); together they write
  one row per PR. A `gh pr create` from a terminal (a codex PTY
  command) runs under `script(1)`, so gh still has its terminal, and is recorded too (issue #238). A lane picks it up
  on its next launch or reopen. Lanes keep their login shell setup (codex runs every command as `zsh -lc`; any lane
  may run `zsh -l` or `bash -l`): every lane gets `ZDOTDIR=<kit>/lib/pr-shim/zdotdir`, whose startup files run your
  own (from your `ZDOTDIR`, else `$HOME`) and then put the shim back in front, since macOS path_helper, your
  `.zprofile` and the `.zshrc` codex's shell snapshot sources would put the real gh and tmux ahead of it. A dir that
  was ahead of the shim when the shell started (a test's `PATH="$stub:$PATH" zsh -lc ...`) stays ahead of it. Bash
  gets the same from `BASH_ENV=<kit>/lib/pr-shim/bash-env.sh`, which bash reads after the login profile (your own
  `BASH_ENV` runs first); there a stub dir ahead of the shim does end up behind your profile's dirs (issue #673). `FLEET_PR_SHIM=0` (at launch or in the
  lane) turns the recording off; it doesn't turn off the PR lanes check.
- The same dir has a `codex` and an `opencode` (issue #1127). A `codex exec` or `opencode run` that a lane or its helper
  starts has no role, so these add the two checks every lane has: a recursive delete on an unchecked variable, and a
  tmux kill that names no server. Codex gets them as two `-c` values, trusted for that run only; OpenCode (v1) as one
  more plugin in `OPENCODE_CONFIG_CONTENT`. Your config files aren't changed and any `CODEX_HOME` works. When the checks
  can't be added, the CLI isn't started and says why. Outside a lane, or with `FLEET_RM_DIALOG_GATE=off`, the real CLI
  runs as you typed it. A wrapper of your own on PATH works as long as it starts the next CLI itself and passes input and output through. The kit's own
  launch, reopen and resume go straight to the real CLI.
- A box can put its own command dir on every lane's PATH (issue #755): make `$FLEET_CONFIG_DIR/lane-bin` (default
  `~/.config/fleet/lane-bin`) and put executables in it, say a wrapper that turns a build's cloud CLI sign-in into a
  `fleet auth ask` instead of opening the human's browser. Each launch, reopen and resume that finds the dir puts it
  right after `lib/pr-shim`, so the PR shim and the tmux guard still come first, and exports `FLEET_LANE_BIN` with its
  path. The same zsh and bash login hooks put it back right behind the shim after path_helper and your profile, so
  `zsh -l`, `bash -l`, `zsh -c`, `bash -c` and `sh -c` all find it first. No dir, no change, and a `FLEET_LANE_BIN`
  the launching shell had is unset in the lane, so no hook re-fronts it (a PATH entry the launching shell had stays where it was). A dir, not a `roles.toml` path: the login hooks run in every shell and
  can't read TOML (a config dir whose path holds a `:` is skipped, since it would split PATH). With `FLEET_PR_SHIM=0` and
  `FLEET_TMUX_GUARD=0` it still goes first on PATH, but no hook moves it back in a login shell. `--env PATH=...` wins.
- The same dir holds a tmux guard (issue #285). Inside a lane `$TMUX` names the fleet server and wins over
  `TMUX_TMPDIR`, so a bare `tmux kill-server` in a cleanup script meant for a sandbox server kills every lane and
  desk. The guard refuses `kill-server` and `kill-session` (prefixes and `;` chains included) when the call is bare
  with `$TMUX` set, or when the server it resolves to (`-S`, `-L` or `default` under `TMUX_TMPDIR`) is the fleet's
  own socket (from `$FLEET_TMUX_SOCKET_PATH` or `$TMUX`) or the server the calling process runs in (one of its panes
  is an ancestor), so scrubbing `TMUX` and `FLEET_*` does not get around it, while a test that exports its own
  `FLEET_TMUX_SOCKET` can still kill its private server (issue #286). It prints why, logs a row to `$FLEET_STATE/tmux-guard.jsonl` (lane, argv, target, parent command) and
  exits 1; every other tmux command runs untouched. Safe forms: `tmux -L <own name> kill-server`,
  `tmux -S <own path> ...`, or `env -u TMUX` with your own `TMUX_TMPDIR`. The dir stays on a lane's PATH unless both
  `FLEET_PR_SHIM=0` and `FLEET_TMUX_GUARD=0`; `FLEET_TMUX_GUARD=0` turns the guard off.
- On a fleet that runs on the default socket (no `FLEET_TMUX_SOCKET`) every lane also gets a private `TMUX_TMPDIR`
  (`/tmp/fleet-lt-<uid>/<lane>`, issue #673), so a tmux that gets past
  the guard with `TMUX` unset (one called by its full path, a `/bin/sh -l`) finds an empty dir, never the default
  socket the fleet may run on. The fleet's own value is kept in `FLEET_SERVER_TMUX_TMPDIR`; `fleet` and the mesh
  server put it back for the kit's own tmux calls, and a `TMUX_TMPDIR` you set yourself is kept. `test/run_all.py`
  gives each test file a private `TMUX_TMPDIR` the same way. `fleet doctor install` checks that a lane's `zsh -lc`
  and `bash -lc` find the guard with your own profile (`tmux-guard` items).
- Its own socket (issue #680). A fleet the kit starts runs on its own tmux socket, `tmux -L fleet`, not your default
  one, and each of its lanes gets a decoy `$TMUX` (`/tmp/fleet-lt-<uid>/<lane>/no-fleet-server,<pid>,<idx>`; on a
  socket with another name than `fleet`, `/tmp/fleet-lt-<uid>/@<socket>/<lane>/...`). So a
  tmux that gets past the guard reaches nothing: one called by its full path talks to the decoy, and an `env -i`,
  `env -u TMUX_TMPDIR` or `/bin/sh -l` tmux reaches the default socket, where the fleet is not. The kit's own calls
  name the server (`-L $FLEET_TMUX_SOCKET`), and the real socket path stays in `$FLEET_TMUX_SOCKET_PATH`. Attach with
  `fleet attach` or `tmux -L fleet attach -t fleet`; a bare `tmux attach` no longer finds it. Which server is the
  fleet's: `FLEET_TMUX_SOCKET` when set (`default` names the default socket); else a live `tmux -L fleet` server with
  the fleet session; else a live default-socket server with it (an older fleet, which keeps working as it is); else
  `fleet`. When both hold the session (a move half done) every `fleet` command but `doctor` and `tmux-socket` refuses
  with a line naming the two, rather than guess. If the server picked by
  name runs none of the roster's lanes in their recorded panes and one other server does, that one is used (#1060), so a
  job without the fleet's variables still finds it. An older fleet moves on its next server restart: `fleet
  tmux-socket` says where the fleet is, and `fleet tmux-socket move --dry-run` prints the steps. `fleet tmux-socket
  move --apply` runs them in one command (issue #697), from a plain terminal outside tmux: stopping the old server ends
  every pane, so it refuses inside tmux or a lane (`TMUX`, `TMUX_PANE`, `FLEET_ROLE`, `FLEET_NAME`, or a tmux process
  above it). It says nothing to do when the fleet is already on its own socket, and stops when the fleet is down (run
  `fleet restore`) or on both servers. Otherwise it shows the lanes with a live pane and every session on the default
  server (they all end), waits for Enter (`--yes` skips it), runs `tmux -L default kill-server`, waits up to 60s for that
  server and the roster's lane processes to go, checks the kit now picks `tmux -L fleet`, runs `fleet restore`, and
  prints one PASS/FAIL line each for socket, old-gone, restore, doctor and ls. It logs to
  `$FLEET_STATE/log/tmux-socket-move-<UTC time>.log`. On Linux it can also run as a transient systemd unit, with the
  absolute path to `fleet` (a user unit's PATH has no `~/.local/bin`): `systemd-run --user --wait --collect env -u TMUX
  /abs/path/to/fleet tmux-socket move --apply --yes`. Inside a `.service` unit (issue #721) it runs `fleet restore` in
  its own scope (`systemd-run --user --scope`, `--system` for a system unit), so the new server lives outside the unit's
  control group and does not die with the unit when it exits (`KillMode=control-group`, the default). It checks a scope
  can be made before it stops the old server, and refuses while the old fleet is still up if not. Every other kit
  command that starts the server inside a unit does the same (issue #725, see Environment). A unit run with
  `-p KillMode=process`, or a shell whose own unit outlives the move, can skip the scope with
  `FLEET_TMUX_SOCKET_MOVE_SCOPE=off`. A user scope lives under the user manager, so without `loginctl enable-linger`
  the server still ends at your last logout, as any user service does. With `fleet remote` set up it ends with the new
  `fleet remote attach-line`: the attach command saved in Blink or Termius names the old server, so replace it (the
  ssh key stays, no new key). `fleet update` prints a note naming the command while the fleet is still on the default
  socket. `fleet tmux-socket restart` (issue #712) runs the same flow on the fleet's own socket, for a server that went
  bad: on macOS a tmux server can lose local-network access, and a server started from inside it keeps the fault, so
  the new one starts from a plain terminal. `--dry-run` (ROUTE may run it in its pane) shows the socket, the server
  pid, the lanes and every session that ends, and changes nothing. `--apply` refuses inside tmux or a lane and on a
  default-socket fleet (that is a move), and goes on only when you type `restart` on a terminal (no `--yes`, piped
  input refused). It backs up the roster and writes a rollback note next to its log under `$FLEET_STATE/log/`, runs
  `tmux -L <socket> kill-server`, waits until the old server process is gone and the socket answers no more (a
  server still up is a FAIL and nothing is restored), runs `fleet restore` on the same socket, and prints PASS/FAIL
  lines for socket, new-server, restore, doctor and ls. Run inside a systemd unit, it checks a scope can be made
  before anything stops (issue #725), as the move does. From the typed `restart` until its restore is done it holds lane
  starts (issue #790, lock `$FLEET_STATE/locks/tmux-restart` with its pid): `fleet launch`, reopen, restore and `desks
  up|on|restart` refuse with the reason, and so does every new tmux session or pane the kit makes, except in the
  restart's own restore; a message to a lane that is down waits in its inbox and is not reopened, and a follower wakes
  the lane once the restart is done. A second restart refuses while the first runs, the hold goes on every exit, and a
  lock whose runner died holds nothing (`fleet tick` warns about it). The restore brings back every lane that had a
  live pane before the stop (`FLEET_RESTORE_WAS_LIVE`), not only active-goal workers. The last line checks the model
  gateway from a pane of the new server: with `gateway.json` in the fleet config dir (`{"address": "HOST:PORT",
  "model": "PROVIDER/MODEL", "timeout": 120}`) it connects to the address, then makes one small `opencode run` call
  (with `--standalone` when the installed OpenCode has it) and prints PASS or FAIL; with no file or no OpenCode it
  prints SKIP, which is no FAIL. `fleet doctor install` has `tmux-socket` items: ok on its own socket,
  where a full-path, `env -i` and `/bin/sh -l` tmux with a lane's env each miss the session; a hint on the default
  socket. Claude, codex and agy read `$TMUX` to probe tmux features; with the decoy, Claude turns inline images off,
  codex copies through OSC 52 instead of the tmux buffer, agy turns OSC 8 links off. `FLEET_TMUX_GUARD=0` at launch
  skips the decoy.
- The backfill covers every Claude Code session on the box, lane or not, from its `pr-link` transcript records. Claude
  Code writes one whenever a session links a PR, so a backfill row reads "linked by"; a hook row ranks above it. A create
  that ran in the background has no such record: the backfill takes its URL from the command's output file, when that leaves no doubt which PR is new (#1094).

## PR loops

`fleet pr-loop` keeps each PR that waits on you moving in its own standing goal lane (issue #115). A sweep reads PR
snapshots (one JSON per line, any host; `fleet pr-loop snapshot github owner/repo#12` builds one with `gh api`) and
starts a loop lane `prl-<repo>-<n>` for each PR that waits on us and has none:

```bash
fleet pr-loop snapshot github acme/widget#12 >> /tmp/snaps.jsonl   # one JSON line per PR
fleet pr-loop sweep /tmp/snaps.jsonl     # START acme/widget#12 lane=prl-widget-12 as=reviewer state=waiting-on-us next="re-review ..."
fleet pr-loop start acme/widget#12 --as reviewer   # one PR by hand (--cli C, else roles.toml [cli] worker); a live loop is never launched twice
fleet pr-loop snapshot github acme/widget#12 | fleet pr-loop eval   # state, reasons, next action (no side effects)
fleet pr-loop ls                         # KEY AS LANE STATE NEXT UPDATED
fleet pr-loop wake acme/widget#12 --why "new comment"
fleet pr-loop check-ack acme/widget#12 snap.json audit --call Q12   # the human left this red check as is
fleet pr-loop ack acme/widget#12 snap.json --stamp --call Q13      # reviewer: the human chose to post no review at this head
fleet pr-loop ack acme/widget#12 snap.json --task 2 --call Q14     # reviewer: the human said to leave this PR-body checkbox
fleet pr-loop discover                   # PENDING / TASK-CANDIDATE lines from the prSweep hosts in watch.json
fleet pr-loop repos ls                   # the repos the sweep acts on (prSweep.repos) and the suggestion
fleet pr-loop repos accept acme/widget   # list a repo by hand (your shell or DECIDE only); the first one on a box with no watch.json makes it and turns PR lanes on
fleet pr-loop repos suggest              # rank repos by how much lands through merged PRs (read-only; --json)
fleet pr-loop babysit /tmp/snaps.jsonl   # WATCH only: WORK / SKIP / HEAVY / LANE / QUIET per PR (issue #355)
fleet pr-loop migrate                    # dry run: MOVE parked loop lanes with no open call to WATCH, RETIRE hints
```

An author loop counts only a red REQUIRED check as a failing build (issue #350): a red check that branch protection
does not require is a note, and when the PR has no required check at all every red check still counts. A red check
the human chose to leave is recorded with `fleet pr-loop check-ack`, pinned at the head sha, so a new commit raises it
again. A PR whose only red is such a check is waiting on them: its lane can GOAL WAIT and park.

A reviewer loop is not held by what only the author can do (issue #551). An unticked PR-body checkbox that one of our own
comments or review bodies answers on a line of its own (`docs updated: not needed`, a list
item or table row works too, or the quoted box with our verdict on the next line; a quoted claim of someone else's or
a sentence that only mentions it does not) is answered (a note); one the human said to leave is acked with `fleet pr-loop ack --task`,
pinned at its text. A stamp the human declined is recorded with `fleet pr-loop ack --stamp`, pinned at the head sha,
and our COMMENT review at the head counts as our stamp unless an older needs-work stamp of ours still stands
(GitHub only for now). A new commit, or an edited box, raises them again. The author's
own open tasks always count.

A parked loop lane whose PR waits on us is woken by the next sweep (`WAKE`), unless nothing changed since its last
pass and it only waits on open DECIDE calls: then the sweep prints `SKIP acme/widget#12 idle lane=prl-widget-12 ...
waiting=Q12` and leaves it parked (issue #344). Its `fleet pr-loop update` records the snapshot's fingerprint (head,
state, build and each check's state, reviews, each thread's last comment, open tasks); a new commit, comment, review or build result, or an
answered call, wakes it again.

More than one GitHub account (each owning its own repos)? List each account's owners on its prSweep github entry
(`{"kind": "github", "account": "<login>", "owners": ["<owner>"]}`): every snapshot, wake re-snapshot and DECIDE
subject read of that owner's PRs then runs as that account, and a PR by any listed account reads as ours, with no
`GH_TOKEN` by hand (issue #258).

A DECIDE call that pins a pull request is re-read on the host the PR is on before an irreversible pick (issue #405):
GitHub, Bitbucket, GitLab or Azure DevOps. The kit knows the host from the PR's loop or from the prSweep host entry that
lists the repo in `repos`, and reads it with that entry's login. For a repo no entry lists, the asker passes
`subject: {ref: "acme/widget#12", host: "bitbucket"}`. If the host can't be read, the pick is refused and the message
names the host.

- On 0.x, WATCH sweeps your own work (issue #206; on 1.0 the schedule's `pr-new` job runs `fleet pr-loop find-new` every `everyMin` minutes, PRs go to pr-loop lanes and INBOX reports tickets): with a `prSweep` block in watch.json it finds, every `everyMin` minutes,
  the PRs that request your review and the PRs you opened, on GitHub (`gh`), Bitbucket Cloud and GitLab, plus the tickets
  assigned to you (GitHub issues, Jira). WATCH babysits the cheap ones in its own desk (issue #355,
  `"watchBabysits": true`, the default): it drafts the review, stamp or replies, opens one DECIDE call per post and
  posts only on your answer. Only heavy work (your own PR with a failing required check or a needs-work review, or a
  PR a worker lane already holds) goes to DECIDE as one `PR-SWEEP` line that DECIDE forwards to ROUTE, which starts
  the loop lanes with `fleet pr-loop sweep <file>`. Set `"watchBabysits": false` for the old one lane per PR. Each
  new ticket is a TASK-CANDIDATE call. WATCH never merges. Moving from lanes: `fleet pr-loop migrate`, then `--apply`. With PR lanes on (below), WATCH takes no new PR and every new PR goes to a lane.
  Each sweep pass also prints one line to the `fleet watch run` output (and the watch log), so a restarted loop shows
  its first sweep without reading state files (issue #261):
  `fleet watch: pr-sweep <UTC> hosts=<n> prs=<n> pending=<n> sent=<n> tickets=<n> errors=<n> file=<snapshots>`, plus
  `fleet watch: pr-sweep host <name> failed: <reason> (<n> errors)` per failing host. The reason is a fixed word
  (`auth`, `http-404`, `timeout`, `network`, `rate-limited`, `secondary-rate-limit`, `not-found`, `bad-config`,
  `no-identity`, `error`), never the host's error text, so no token, account or repo owner reaches the output. A pass
  that is not due prints nothing.
  GitHub costs one GraphQL request per account per pass (issue #281): the three PR searches and the account's issue
  search ride in it (a ticket entry with no `account` folds into the host that runs as gh's own account), and an
  unchanged PR is not re-read for up to an hour. If GitHub answers with its secondary rate limit (the "scraping" message) or a 429,
  that account backs off (Retry-After, else 30, 60, 120 ... min) and makes no call at all until then; DECIDE gets
  `FYI WATCH: pr sweep host <name>: secondary rate limit, backing off until HH:MMZ` at most once per host per 3 h.

```json
"prSweep": {"everyMin": 15,
  "repos": ["acme/widget", "my-org/my-project/app"],
  "hosts": [{"kind": "github"},
            {"kind": "bitbucket", "repos": ["workspace/repo"],
             "auth": {"type": "basic", "user": "me", "token": "keychain:bitbucket-token"}},
            {"kind": "ado", "org": "my-org", "project": "my-project",
             "auth": {"type": "pat", "token": "cmd:print-ado-token"}}],
  "tickets": [{"kind": "github"},
              {"kind": "ado", "org": "my-org", "project": "my-project", "auth": {"type": "pat", "token": "env:ADO_PAT"}}]}
```

- Draft PRs (issue #786): `prSweep.reviewDrafts` (default `true`) is for a fleet that never reviews drafts. Set it
  `false` and a reviewer loop whose PR the host reports as a draft (GitHub, Bitbucket, GitLab, Azure DevOps) is not
  woken by a push to it: the loop's state is `waiting-on-them` (reason `draft-hold`), so the PR poller records the
  new head without a wake, `fleet pr-loop sweep` prints `SKIP <key> draft` (issue #842; before, the sweep's own
  GitHub read never asked for the draft flag, so it started or woke a lane the lane's own eval then held), and
  `fleet pr-loop lane-state`,
  `fleet park` and `fleet tick` all agree the lane may park; no loop lane starts for a draft that asks for our
  review. The lane still wakes when the PR is marked ready (once,
  at that head), merged or closed, or when someone replies on one of our threads. Author loops are unchanged.
  `fleet watch check` rejects anything but `true` or `false`.
- Only listed repos are babysat (issue #354): `prSweep.repos` is your explicit list. A PR in any other repo is never
  snapshotted, started or woken; with no list (missing or `[]`) the sweep acts on nothing, and `fleet pr-loop sweep`,
  `start` and `wake` refuse. Each pass WATCH writes the repos holding your open PRs that are not listed to
  `prSweep.suggestedRepos` and asks DECIDE once (`Babysit PRs in these repos? +a/b ...`); only your answer there (or
  `fleet pr-loop repos accept` in your own shell) copies them into `repos`. Tickets are not filtered.
- Ranked suggestions (issue #369): `fleet pr-loop repos suggest` lists the repos on your GitHub accounts pushed in the
  last 30 days and, per repo, counts default-branch commits, how many of the last 40 came from a merged PR and the open
  PRs, then ranks repos that mostly land through PRs (`--days`, `--sample`, `--min-share`, `--min-commits`,
  `--max-repos`, `--owner`, `--deadline`, `--json`, `--no-write`). Run it any time to refresh. WATCH also refreshes it
  on its own once every `prSweep.rankEveryHours` (default 24, `0` turns it off). The qualifying repos you have not
  listed join the sweep's DECIDE call, ranked first with their numbers
  (`+acme/widget (25 commits, 38/40 via merged PRs, 0 open)`). It still only suggests: nothing is added without your
  answer.
- A PR is `waiting-on-us`, `waiting-on-them` or `done`. You are its author when you opened it or its ticket (from the
  title or branch) is yours, so a bot-opened PR on your ticket counts; else its reviewer when you are listed.
- The loop lane evaluates, asks DECIDE once per item, never posts without your answer, records each pass with
  `fleet pr-loop update`, and waits for a wake. Its goal is achieved only when the PR is done.
- Only ROUTE (or you) runs `start` and `sweep`. A loop lane working on a PR that waits on us is never parked: `fleet tick`
  shows `keep-pr-loop`, and `fleet park` refuses it without `--force`. Once its goal ends on GOAL WAIT it is parked, and
  an answer or a wake reopens it. WATCH wakes the loop lane on any event for its PR.
- A Claude worker with a background command still running (a test, a CI watch) is not parked either, since ending its
  session kills the command (#390): `fleet tick` shows `keep-shell`, and `fleet park` refuses it without `--force` and
  says which command runs, also in the middle of a turn and for a command that Claude moved to the background itself (#1096).
  A Claude desk that `idle_park` or the cost mode would park is held the same way; one that only has Monitors is parked (#1124).
- The PR poller (#450) is run by `fleet schedule` (above) once that runs and `watch.json` exists. While WATCH is in the roster
  and not retired, nothing in the kit starts it and the WATCH sweep goes on as before.
  `fleet pr-loop poll once` checks the registered PRs that have a lane, in the repos your watch config accepts, and `poll run` checks again 180 seconds after each pass
  (`--interval`). It wakes the PR's owning lane (the shared lane when PR lanes are on) with fixed reasons only: a first comment, a new commit after an approval, needs
  work, red checks, ready, or closed. `fleet pr-loop poll status` prints `PR poller: ok`, `stale`, `degraded` or `missing`.
  One PR that can't be read does not fail the run: after three runs in a row ROUTE and DECIDE get one message with the PR and the reason. A run fails when none of a host's PRs can be read.
  On GitHub it asks for changes 20 PRs at a time and reads only the changed ones in full, so 120 quiet PRs use about 600 of an account's 5,000 points an hour. With under 10% of them left it stops until they reset and tells ROUTE once.
- PR lanes (#496) are off on a new install; the move from 0.x can turn them on. `fleet pr-lanes on` gives every PR on `prSweep.repos` one owning lane. By default the PRs you wrote share the lane `prs-authored`, and each PR you review gets its own lane. `--author` and `--reviewer` take `shared` or `dedicated`. Turning it on moves nothing: `fleet pr-lanes adopt` prints the plan and `adopt --apply` moves the PRs WATCH holds, one at a time. A live or parked loop lane keeps its PR until it closes or is returned, so a PR never has two owners. While it is on, WATCH takes no new PR: the sweep gives each one to its lane, so `watchBabysits` no longer matters. `fleet pr-lanes status` shows each PR, its owner, any move that stopped halfway and the commit of each posted verdict. When a PR in the shared lane needs real code work, `fleet pr-lanes dedicate KEY --why TEXT` moves it to its own lane, and ROUTE's `fleet pr-lanes dedicate KEY --lane NAME` names a live worker lane that already works on it, with a goal of its own, the owner (#817; only a live worker lane on the roster, never a desk, a shared lane or a parked one). The sweep does that by itself for the one live lane whose goal file names the PR (`owner/repo#N` or its URL, in the goal or its `parent`) and prints `OWNED`; once that lane parks or leaves the roster the PR goes back to the normal rule, and `fleet pr-lanes return KEY` moves it back once nothing is unpushed and no failing check or needs-work review is left. A returned PR stays with the shared lane: neither the sweep nor `find-new` gives it to a live lane again, even one whose goal still names it. That lasts until the PR is moved with `dedicate` (by ROUTE, or by the shared lane for a failing check or needs-work review), until the lane it left and every lane that claimed it then are off the roster, or until PR lanes are turned off. The shared lane can start the first move itself only for a PR it owns that has a failing check or a needs-work review on record. A standing PR grant stays with the PR, and so do its open calls: the answer goes to the lane that owns the PR now, and only that lane or DECIDE can refresh or revise the call. An answer already on its way when the PR moved still goes to the old lane, and the new owner finds it with `fleet pr-lanes brief`. A move that stops halfway is finished by running the command again or by `fleet pr-lanes sync`. A PR whose record is damaged is set aside: `status` prints `ASIDE`, ROUTE is told once, and the other PRs go on. `fleet pr-lanes off` hands the shared PRs back (on 0.x to WATCH, or to their own lanes when `watchBabysits` is false; on 1.0, with WATCH retired, each PR gets its own lane whatever `watchBabysits` says); if it prints `DRAINING`, run it again.
- While PR lanes are on, only the owning lane may write to a PR. `fleet pr-loop update`, `ack` and `check-ack` and `fleet pr-grant run` refuse any other lane, and the `gh` shim on a lane's PATH refuses a `gh pr`, `gh issue` or `gh api` write to a PR that another lane owns (exit 3). A lane that lost an open PR may run only `gh` commands that are known to read or clearly go to another PR or repo. Your own shell (no `FLEET_NAME`) is never blocked. This stops mistakes and is not a security boundary: the caller is read from `FLEET_NAME` and `FLEET_ROLE`, and a raw HTTP call, another `gh` binary called by its path, a host other than GitHub, a `git push` to the PR branch, `gh run rerun`, `workflow run`, `release` or `repo` commands, and a lane launched with both `FLEET_PR_SHIM=0` and `FLEET_TMUX_GUARD=0` are not checked. Those rest on the lane's goal text.
- PR grants (#443): one standing grant covers one GitHub PR, later commits included, so a lane need not ask before every post. You pick Yes on one DECIDE call ("Authorize standing PR actions for acme/widget#12 until stopped or closed?") in the web or terminal UI, or with `fleet decisions pick --version`; a typed yes can't create a grant. `fleet pr-grant grant acme/widget#12 --call Q12` imports it. Every post or merge then goes through `fleet pr-grant run` (comment, reply, review, approve, merge or push-base), which needs a stable `--request-id`: a retry with the same id and inputs looks for the first post on GitHub before it sends again (INTERFACES.md names the one case where a post can still go out twice). For a merge or base update it checks the repo's branch rules on GitHub first and blocks the write when it can't read them. Reviews and approvals need `--head`, and a body that could @-mention someone is refused. Comments, replies, reviews and approvals need a GitHub token that can read `GET /user`. `fleet pr-grant status KEY` shows the grant and `log KEY` its receipts and heads. `fleet pr-grant resolve-thread KEY THREAD_ID` resolves a review thread (#1193): only on the lane's own PR, only when the posting account started the thread and nobody else wrote in it, and only under an active grant. The grant ends when the PR closes or merges, or when you or DECIDE run `fleet pr-grant stop KEY`. Nothing in the kit creates a grant on its own. A PR lane's goal tells it to ask for one on a GitHub PR that has none, and not again after a no or a stop. A grant is refused when the PR's loop is registered on another host. Amending the call after the import leaves the grant active; `stop` is the way to revoke it. Before the import, a desk amend that only adds the human's words (`<their words> = <the picked option>`) still counts as the pick, and so does a pick on a card revised only in its PR facts (#762); any other amend needs a fresh call.
- Details: INTERFACES.md, "fleet pr-loop", "fleet pr-grant" and "fleet pr-lanes".

### Holding PR lanes to your grant

A PR lane's written rules tell it not to merge. With `pr_merge_check = "on"` in `roles.toml` the kit also checks (#1110). It is off by default, and off changes nothing.

- **On**, a PR lane's `gh pr merge` (also with `--admin` or `--auto`), the same through `gh api`, and a `git push` to the branch its PR merges into are refused until you grant that PR (PR grants, above). The refusal says why and what the lane has to ask you. A grant covers that one PR and ends when the PR closes or you stop it. When a lane has several PRs into one branch and you granted only some, a push there has to be a granted PR's branch exactly as it is on GitHub, in a command of its own (`git push origin BRANCH:main`). Any other push there, such as one after a local merge, is refused and names that form and `gh pr merge`.
- **A PR lane** is `prs-authored`, `prs-reviewed` or a lane that `fleet pr-loop` or `fleet pr-lanes` started for a PR. A worker with a goal of its own is not one, even when it owns a PR, so a release lane that lands work by pushing goes on as before. A lane whose goal file is missing or can't be read counts as one when it owns an open PR.
- **When it can't tell** which PR or branch a command means (a number that only another command knows, or a push after a `cd` to a folder it can't work out), it refuses and asks for the plain form. To learn where a PR merges it runs `gh pr list`, only when a PR lane pushes to a branch that isn't its own PR's; if that fails, it refuses that push.
- **A value other than `on` or `off`** fails `fleet roles check` and counts as off; the session says so at the command.
- **What it can't see.** It reads the text of a shell command, to stop mistakes; it is not a security boundary. It reads through quotes, redirects, `if` and `for`, subshells, `bash -c` and variables set in the same command. It does not see a merge inside a script (a file, or text piped into a shell), a program, a git or gh alias, or a request body kept in a file, nor one made in a browser or through an MCP tool. It checks Claude and Codex lanes, not opencode, kiro or agy ones, and only GitHub PRs, since only those can have a grant. To make sure of it, protect the branch on GitHub.

### PR action policy: prefilled picks on PR calls

Your past answers on PR calls follow a pattern (approve a non-draft PR that only has Medium or Low findings, comment on
a draft). Put that pattern in `pr-policy.json` in the fleet config dir (`${FLEET_CONFIG_DIR:-~/.config/fleet}`) and
each PR call arrives with its suggested pick already chosen (issue #552). It is only a suggestion, like an INBOX
draft: nothing posts until you pick in DECIDE, and a pick on a PR that moved or a call that went STALE is refused as
before (#140). There is no on switch and no auto-apply.

```bash
fleet pr-policy example > ~/.config/fleet/pr-policy.json   # start from the shipped rows, then edit
fleet pr-policy check      # OK: 9 rows in ...   (BROKEN: <why> on a bad file, exit 1)
fleet pr-policy show       # the rows in match order
fleet pr-policy dry-run    # Q12  pick b: comment review  (row draft-default: ask=review draft=true -> comment)
                           # Q14  no row fits: asked as today
```

A loop lane opens a PR call with the PR facts it knows (`pr`: draft, role, findings, severe, build, reviewState,
openThreads, ...) and an `action` on each option. The first row whose facts all match moves the call's rec to the
option with that row's action; the letters never change. The card, `fleet decisions ll` and the UI show the row:

```
    policy: row draft-default (ask=review draft=true -> comment), prefilled b; nothing posts until you pick
    [a] approve, risk table as the body
    [b, rec] comment review
```

You approve with the one short answer you already use (`12b`). When the row moved the rec off the lane's own pick the
card says so (`prefilled b (asker rec a)`); a lane that re-reviews revises the call with new facts (`decision_revise`
with `pr`) and gets the matching row again, and a lane that only moves the rec back overrides the policy. Calls no row fits, calls without PR facts, and every
call while the file is missing or broken are asked as today. The shipped rows, first match wins:

| Row | PR facts | Prefilled action |
|---|---|---|
| `overtaken-closed` | merged, declined or closed | close as overtaken (posts nothing) |
| `overtaken-head-moved` | head moved before posting | refresh (posts nothing, so a moved PR never refuses it) |
| `own-pr-merge` | own PR, approved, green, 0 open threads | merge |
| `own-pr-bot-threads` | own PR, 1 or more bot threads | reply valid/partial/invalid and resolve |
| `process-only` | non-draft, only a process concern, no High | approve |
| `draft-severe` | draft, a severe finding (data loss, wrong results, security or cross-tenant hole) | request changes |
| `draft-default` | draft | comment review |
| `verified-high` | non-draft, a verified severe High | request changes |
| `medium-low` | non-draft, only Medium or Low findings | approve, risk table as the body |

File format, facts and actions: INTERFACES.md "PR action policy".

## Routing

- Use `fleet send LANE --file PATH` for a UTF-8 message saved in a file, or `fleet send LANE -` to read it from stdin. Both keep the message's line breaks, including trailing newlines. `fleet send LANE TEXT` still takes text on the command line. `fleet send --help` lists all the forms.
- `fleet send LANE --image PATH [--image PATH ...] [TEXT | --file PATH | -]` sends pictures (PNG, JPEG, GIF or WebP, up to 5, 10 MB each), with or without text (#1018). The kit keeps a copy in `$FLEET_STATE/images` for 7 days, readable only by you, and the message names that file for the lane to open. It stays on this computer, so `NAME@FLEET` is refused. In the Fleet UI you paste the picture into the message box instead.
- A send is signed with `FLEET_NAME`, which every desk and lane has. From a shell that is not a lane, `fleet send` and `fleet relay send` sign as `human` (#1029, #1045; `plain-shell` before), never as ROUTE: the message is delivered and wakes the lane, but the name alone restarts no waiting lane and approves nothing, since any script with no lane above it gets it too. No lane can be called `human`. A lane that lost its settings still signs with its own name, and a schedule job or anything the kit can't place signs as `unnamed`. Its text still can, as from any sender: a relayed `[answer ID]`, a call id the lane waits on, or a PR loop's own wake. A desk resumed outside `fleet desks up` keeps its name once `fleet desks adopt` has registered it. A script of yours that sends should set `FLEET_NAME` to say who it is.
- Messages go through `fleet send` / `peer_send` (fleet-mesh). Delivery always appends to the target's inbox, then wakes the lane. When the target is parked, done or stopped (a `live` row whose pane tmux no longer lists, as a stop leaves it), delivery first runs `fleet reopen <to>` (timeout 180 s, `$FLEET_BIN` or `bin/fleet`), re-reads the roster, and wakes as usual; the result says `reopened`. A failed reopen still leaves the inbox line and says so. A row that says parked or done over a lane that is in fact live (#337: tmux lists its pane, no other row claims that pane, and its recorded pid still runs, or, when that pid is gone, the pane's own process is the lane's launch wrapper `<state>/launch/<name>.sh` with its agent still under it (#357: an agent restarted in the same pane); for an ACP row, its host answers) is not reopened: delivery marks the row `live` under the roster lock and wakes it, with no `reopened` and no `FAILED`. A reopen the launcher refuses as `already live` gets the same check, since a launch can land between the read and the reopen. `fleet launch` itself now writes `status: live` (and clears `parkedAt` and `nightParked`), so `fleet desks up` over a desk that `fleet cleanup` marked parked no longer leaves that stale row behind.
- Decision answers go straight to every lane that asked (lanes with the same open call share one call), not through ROUTE (the DECISIONS UI also sends ROUTE a copy; see below). Each answer (from `decision_answer` or `fleet decisions desk answer`) is appended to `$FLEET_STATE/decisions-log.jsonl` as `{id, at, asker, verbatim, relayedTo}` (`decision_answer` adds `by`, the answering lane's `FLEET_NAME`), which ROUTE reads. An answer given outside DECIDE gets a row too, with `kind: "answered-elsewhere"`, where it was given, how it was come by and who reported it (#1128). That row is a report and never counts as an answer you typed.
- New work, scope changes and launch or park requests go through ROUTE.

## Per-CLI matrix

Tags: **PROVEN** = run locally on 2026-11-18 (see Proven on below); **DOC** = current vendor docs; **UNVERIFIED** = not proven on these versions.

| | Claude Code | Codex CLI | OpenCode | Kiro CLI | Antigravity CLI |
|---|---|---|---|---|---|
| Goal at launch | DOC first prompt `/goal <cond>`; the launcher waits for `Goal set:` in the transcript | PROVEN on 0.174.0: Fleet types `/goal <condition>` into the idle TUI and verifies the complete objective in the goal row for that pane's own session (#424) | PROVEN `opencode --port P --prompt "/goal ... --max-turns N"`: plugin `goal_set` ok:true, title starts with a marker, state in `.opencode/goals/.../state.json`. PROVEN on 1.19.0 (#794): the TUI sends that prompt to the model as plain text, so the plugin arms only if the model calls its goal tool; when no goal shows within `FLEET_OC_ARM_AFTER` s (default 15) of a fresh launch the launcher sends the `/goal` once over `POST /session/<id>/command` (PROVEN: the plugin arms, `▶` title, `metadata.goal.state` active), and the proof also reads the per-session `state.json` | PROVEN native `/goal [--max N] <objective>` (DOC default 5 iterations); the launcher rewrites `/goal ` to `/goal --max $FLEET_KIRO_GOAL_MAX ` (default 20); it runs as a `goal` workflow in a `wf-coder` child session and the launcher proves it by a `_kiro/workflow/run_start` line in the parent `messages.jsonl`; `fleet tick` showed GOAL `achieved` from the `_kiro/workflow/run_complete` status `completed` line; a goal stopped at max iterations read as `stopped` is UNVERIFIED (never observed); PROVEN live (#606): the step session has the lane's `FLEET_NAME`, the fleet tools and the steering, so it is the lane's one actor; no typed wake reaches main while the goal workflow runs (a tmux notice instead), main took no action on Kiro's own step notice during the run and read the inbox once the run completed; the goal prompt tells the step to start every iteration with `peer_inbox` (UNVERIFIED live) | PROVEN native `/goal <objective>` typed into the TUI: an `-i` first prompt is sent as plain text, never as a slash command, so goal mode waits for the idle footer `? for shortcuts`, types the line, waits 1 s, then presses Enter; agy expands it into a `USER_INPUT` row whose metadata says `/goal is a [Slash Command]`, which is what the launcher waits for. `fleet tick` reads `achieved`/`stopped` from `<!-- GOAL_COMPLETE -->` / `<!-- GOAL_CANCELLED -->` in `PLANNER_RESPONSE` rows only (the metadata quotes both markers); PROVEN by the kit's live proof run (agy 1.5.13): a goal-mode launch printed `goal=active` and `fleet tick` then read `achieved` |
| Name | `-n NAME` | the launcher types `/rename NAME` only when the composer is empty, and not on a resume whose session already has the name (Codex's state db `threads` row, else `$CODEX_HOME/session_index.jsonl`; #701) | roster entry maps name to session id + port; a fresh launch records only a root session it created in the dir, never another live lane's (#104) | PROVEN no `--name` used; `/title` only sets the terminal title (DOC); the roster maps name to session id (`sess_<uuid>`, read from `$KIRO_HOME/session-leases/<sid>.lease` whose pid descends from the pane pid; goal child sessions are skipped) | no name flag; `--log-file` gets `Created conversation <uuid>` at start (PROVEN) and the roster maps the name to that id; transcripts in `$FLEET_AGY_HOME/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript_full.jsonl` (PROVEN) |
| Send / list | fleet-mesh (`--mcp-config` per launch, stub-tested); native `SendMessage` / `ListAgents` too, mirrored into the mesh inbox by the role hook (PROVEN on hand-launched lanes) | PROVEN `codex queue --thread NAME --message T` delivered to a live idle TUI and started a turn; list via fleet-mesh | fleet-mesh MCP only (no native messaging; DOC v1 docs) | fleet-mesh MCP only (installed in `mcp.json`); PROVEN `fleet send` -> the idle lane ran `peer_inbox` and replied via `peer_send` into the sender's inbox | fleet-mesh MCP only (installed in `mcp_config.json`; PROVEN the server inherits the lane's env, so `FLEET_NAME`/`FLEET_STATE` reach it); PROVEN by the kit's live proof run (agy 1.5.13): a mesh send woke an idle lane, which ran `peer_inbox` and answered with `peer_send`, and its `decision_open` reached the desk inbox |
| Wake when idle | PROVEN pointer line as one bracketed paste (`tmux paste-buffer -p`, so vim NORMAL mode can't eat it, #38); the native socket holds it on bypass lanes, see INTERFACES.md Messaging model | `codex queue` (PROVEN) | PROVEN `POST localhost:P/session/ID/prompt_async` returns 204 and the lane did the work; v2 PROVEN `POST /api/session/ID/prompt` with the lane's password | PROVEN `tmux send-keys` typed pointer line plus a separate Enter (`wake=tmux send-keys ok=True`) started a turn on the idle lane | `tmux send-keys -l` pointer line, then a separate Enter (PROVEN typed text plus Enter starts a turn on an idle agy TUI) |
| Bypass | `--dangerously-skip-permissions` + the skip env var | `--dangerously-bypass-approvals-and-sandbox` | `"permission":"allow"` in its config (installer: `--bypass`) | `--trust-all-tools` per launch (PROVEN pane showed "Trust All Tools active, confirmations are off"); DOC deny rules still apply | `AGY_CLI_DISABLE_AUTO_UPDATE=true` + `--dangerously-skip-permissions` per launch plus `--settings` with `toolPermission` and `artifactReviewPolicy` `always-proceed`, `allowNonWorkspaceAccess` `true`, `showFeedbackSurvey` `false` (PROVEN no prompts); DOC/PROVEN deny rules still apply |
| Trust step | needed for `/goal`; installer pre-trusts the dir (UNVERIFIED key name `hasTrustDialogAccepted`), else accept once | PROVEN `-c 'projects={"DIR" = {trust_level = "trusted"}}'` (inline table for `--dir`, its resolved path and any enclosing `.git` root; a dotted LHS splits on `.` in paths) plus `--dangerously-bypass-hook-trust` per launch skips workspace and hook trust prompts without writing `config.toml` (#525); `install/codex.sh --trust DIR` also writes `[projects."DIR"]` for hand-run sessions, and the launcher fails loud if a trust prompt appears | none seen | PROVEN none beyond `--trust-workspace` per launch (skips "Trust this workspace?"; DOC it does not save trust); a fresh machine shows a trust-all warning defaulting to "No, exit" unless `chat.disableTrustAllConfirmation` is `true` (PROVEN under a scratch `KIRO_HOME`); the launcher fails loud if it appears | PROVEN `trustedWorkspaces` in the per-lane `--settings` skips the trust dialog (agy never saves it); `install/agy.sh --trust DIR` also writes it to `settings.json`; the launcher fails loud on the dialog |
| Install adds | rules + skills; fleet-mesh comes per launch (`--mesh` optionally registers it user-wide) | fleet MCP entry in `$CODEX_HOME/config.toml` + AGENTS.md rules | `opencode.json` `"mcp":{"fleet":{...}}` + goal plugin clone (public repo, pinned tag `v1.6.0`) + its `/goal` command entry + compact plugin clone (public repo, pinned tag `v0.1.2`) + rules | `steering/AGENTS.fleet.md` (Kiro loads global steering `*.md`; PROVEN only that a probe saw global steering under the default agent, for the installed role agents UNVERIFIED), `settings/mcp.json` fleet server, `settings/cli.json`, `agents/fleet-<role>.json` | `config/rules/fleet-rules.md` (PROVEN agy loads global `rules/*.md` with `trigger: always_on`), `config/mcp_config.json` fleet server, `config/agents/fleet-<role>.md`, `config/skills/<name>/` (whether agy loads these skills is UNVERIFIED), `antigravity-cli/settings.json` `showFeedbackSurvey: false` |
| Auto-compact | the CLI's own (not tested here) | the CLI's own (not tested here) | PROVEN compact plugin: a kit-launched lane with limit 10,000 crossed at 14,979 tokens and wrote one completed `summary` message on its own (no `/compact` typed); the same launch without the plugin wrote none | the CLI's own (not tested here) | the CLI's own (not tested here) |

**Proven on:** Claude Code 2.1.327, codex-cli 0.166.0 (0.174.0 for #424), OpenCode 1.19.0 and 2.2.5 (2.2.5: one worker lane, launch, goal set, message in and out, a denied command, park, reopen), kiro-cli 3.5.0 (v3 engine), agy 1.5.13 (1.5.27 for non-blocking launch and AUTH routing; single-feature probes, plus one full live proof run of install, launch, wake, park and reopen, all under an isolated `HOME`), tmux 3.6b, macOS. Linux: all test suites pass on Ubuntu (bash 5.3, tmux 3.6); live lanes there are UNVERIFIED (the Linux paths use `/proc/<pid>/environ`).

**Mesh is the mailbox, native is the doorbell.** Every message lands in the target's fleet-mesh inbox; a native channel only wakes the lane. A Claude lane's `SendMessage` to another fleet lane is copied into the mesh inbox by a `PostToolUse` hook in `roles/*.claude.json`. A2A is deferred. Details: INTERFACES.md, Messaging model.

### Waking a Claude, Kiro or agy lane from a non-Claude peer
**It never types into a box you are typing in.** Before typing, fleet-mesh reads the pane: the input row must be an empty prompt (only the prompt glyph and a dim placeholder) and no attached client may have pressed a key in the last 3 s. Otherwise the wake waits (a detached retry with backoff, up to 15 min) and then leaves a tmux notice and the pane option `@fleet_unread` instead of typing; the message is in the inbox either way. A Claude lane's `peer_send` to another live Claude lane types nothing at all: the sender follows up with its own `SendMessage`, which Claude Code delivers in the background. Details and the one residual race: INTERFACES.md, Typed wakes.

The decision desk pane never gets typed keys at all, empty input or not (`FLEET_NO_TYPE_ROLES`, default `decide`), with one exception for an agy or kiro DECIDE (below). Claude senders reach it only by native `SendMessage`; every other wake leaves a tmux notice and `@fleet_unread` instead. A Claude DECIDE also wakes itself: its role file runs `fleet_mesh.py rewake` as an `asyncRewake` SessionStart and Stop hook, which waits in the background while the desk is idle and starts a turn when an ask lands (a system reminder, no keys typed; what you have half typed stays in the box). The reminder carries the unread lines themselves (up to `FLEET_REWAKE_CARRY_MAX` characters, default 4000; card numbers and secrets masked), so the desk handles them in one request instead of first calling `peer_inbox`; the read cursor moves once the desk's transcript shows them (issue #971). If asks still sit unread past `FLEET_DECIDE_UNREAD_MIN` minutes (default 10), `fleet tick` prints `WARN unread: ...` and ROUTE gets one `DECIDE-UNREAD` message (issue #119). A Codex, OpenCode or ACP DECIDE is woken through its own channel (`codex queue`, `prompt_async`, the ACP host), which types nothing; a Codex DECIDE's wake is retried (`codex-desk-retry`: up to `FLEET_CODEX_DESK_RETRY_MAX`, default 3, pointer lines, the first after `FLEET_CODEX_DESK_RETRY_SECS`, default 120, then doubling) while the ask stays unread, and stops once it reads its inbox. agy and kiro have no hook that can wait in the background, so a DECIDE on either gets the one exception (issue #663): the same guarded typed pointer their lanes get, only into an empty prompt with no keys from you in the last `FLEET_WAKE_QUIET` seconds, never for a line the desk sent itself, and a busy box waits (`wake-later`, then a notice). `FLEET_DESK_TYPED_DOORBELL` (default `agy,kiro`; empty turns it off) picks the CLIs. `fleet desks up` prints a `NOTE DECIDE on agy: ...` line saying so, and `fleet doctor install` lists it as a `doorbell` hint. The typed wake into an agy DECIDE is stub-tested only (UNVERIFIED live).

A running fleet-mesh server picks up a kit upgrade by itself. Before its next request, it re-execs in place on the new code, keeping the same MCP session. If it can't, it stops typing wakes and leaves tmux notices instead. `fleet tick` lists any server still on old code, with its lane (INTERFACES.md, lib/fleet_mesh.py).

fleet-mesh types one line into the Claude (or Kiro, or agy) pane: `[fleet] message from X: run peer_inbox to read it (sent <UTC>)`, the send time of the newest unread line from X (#776; `peer_inbox` then prints each message as `[sent <UTC>, <age> ago] from X: ...`). Claude panes get it as one bracketed paste (`tmux set-buffer` + `paste-buffer -p`), because in Claude Code's vim NORMAL mode typed keys run as vim commands and ate the start of the line (#38); Kiro and agy get `tmux send-keys -l`. If the box then holds only a piece of the line, the kit clears that piece and retries (up to 3 tries), so no fragment is left behind. A lane `fleet ls` shows as `mesh=no` (not started by `fleet launch`, so no fleet MCP and no `peer_inbox`) gets ` (no peer_inbox tool? read $FLEET_STATE/inbox-poll/<name>.jsonl)` appended. It arrives as typed input, so it carries a pointer only, never the message body, and the rules tell lanes to treat it as a pointer. This is the chosen default; a development channel (blocked on managed org plans per the docs) and "no wake, check `peer_inbox` at phase ends" are the alternatives. PROVEN on a live idle Claude 2.1.330 bypass lane: `fleet_mesh.py send` typed the pointer, the lane ran `peer_inbox` (fleet MCP from `--mcp-config`) and repeated the body. Claude's own messaging socket is not used for this: it holds a non-Claude sender's message on a bypass lane (see INTERFACES.md). PROVEN for Kiro: the same typed pointer line plus Enter woke an idle Kiro lane, which ran `peer_inbox` and answered through `peer_send`. agy gets the same line as literal keys (`send-keys -l`) plus a separate Enter; PROVEN by the kit's live proof run (agy 1.5.13): the woken lane ran `peer_inbox` and replied through `peer_send`.

## Two fleets on one machine

Two fleets under one user stay apart when the second one has its own value for each of these four settings:

| Setting | What it keeps apart |
|---|---|
| `FLEET_STATE` | desks and lanes, messages, calls, drafts, timer jobs, logs, the relay link |
| `FLEET_CONFIG_DIR` | roles.toml and the other settings files |
| `FLEET_TMUX_SOCKET` | the tmux server, with every window in it |
| `ports.ui` in `$FLEET_STATE/app.json` | the port of the fleet UI (7343 when unset) |

In a terminal outside the first fleet:

```bash
export FLEET_STATE="$HOME/.local/state/fleet-two"
export FLEET_CONFIG_DIR="$HOME/.config/fleet-two"
export FLEET_TMUX_SOCKET=fleet-two
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR"
[ -e "$FLEET_STATE/app.json" ] || echo '{"ports": {"ui": 7443}}' > "$FLEET_STATE/app.json"
fleet tmux-socket   # must say: tmux -L fleet-two
fleet desks up
```

Set the three variables in every terminal, script and timer you use for that fleet; a command without them works on the first fleet. The fleet's own lanes and its start at sign-in (`fleet login-start on`, one entry per fleet) carry them.

- Use `FLEET_TMUX_SOCKET`, not `FLEET_TMUX_SOCKET_NAME`. The second is only the name to try first: while no server runs under it, a server on tmux's default socket with a session of the same name (`fleet`) is taken, and that can be another fleet.
- When two fleets have the same port, the second fleet UI doesn't start and says the port is taken. The old single pages and the webhook receiver also start on one fixed port each; if you run one in both fleets, pass the second its own `--port`.

Shared on purpose, since both belong to one user:

- What the install writes in each CLI's own home (plugin, MCP entry, hooks, role profiles), and the `fleet` command itself: one kit version. An install or update changes both fleets. A session belongs to the fleet its environment names.
- The fleet rules, in part. The rendered file and its scope are in `FLEET_CONFIG_DIR`, but what a CLI loads from its own home comes from the fleet that ran the last install or rules refresh. In `lanes` scope, run `fleet rules refresh --rules-scope lanes` with each fleet's settings, and again after each update; otherwise the Claude lanes of the fleet you left out start without the rules or with old ones.
- Your sign-ins, and the browser with its tabs. Tab leases go by lane name, so give lanes that use the browser different names. `fleet browse reap` knows only its own fleet's lanes. A browser per fleet keeps both apart: set `CDP_BASE` and `CDP_ARTIFACT_DIR` before that fleet's tmux server starts. A running fleet doesn't pick them up, and the start at sign-in doesn't carry them.
- The Fleet UI app: there is one per user. Open the second fleet with `fleet ui --browser`.
- Notices on your screen, and the desktop itself: let one fleet at a time run lanes that use the mouse and keyboard.

## Environment

Goal lane processes receive the path to their living goal file in `FLEET_GOAL_FILE` and in their first prompt. This also applies when a lane reopens or resumes. Lanes without a goal file have the variable unset.

All variables are optional. The full table (`FLEET_TMUX_SESSION`, `FLEET_TMUX_SOCKET`, `FLEET_STATE`, `FLEET_DIR`, `FLEET_HUMAN`, `FLEET_DECIDE`, `FLEET_ROUTE`, `FLEET_NAME`, `FLEET_CLAUDE_BIN`, `FLEET_CODEX_BIN`, `FLEET_OPENCODE_BIN`, `FLEET_KIRO_BIN`, `KIRO_HOME`, `FLEET_KIRO_GOAL_MAX`, `FLEET_AGY_BIN`, `FLEET_AGY_HOME`, `FLEET_GFX`, `FLEET_CHAFA_BIN`, `FLEET_DESK_PASSTHROUGH`, `FLEET_STATUS_LABEL`, `FLEET_LINK_DESK_SESSIONS`) and the state layout are in [INTERFACES.md](INTERFACES.md).

On Linux, a kit command run inside a systemd `.service` unit (a timer's service, `systemd-run --user --wait fleet restore`, a unit that runs `fleet desks up`) that has to start the fleet's tmux server starts it in its own transient scope (`systemd-run --user --scope`, `--system` for a system unit), so the server and every lane in it outlive the unit; before issue #725 systemd's default `KillMode=control-group` killed them all when the unit ended. When no scope can be made it stops with `no systemd scope: ...` and the reason, and starts nothing. A unit that outlives the fleet (one run with `-p KillMode=process`) can skip it with `FLEET_TMUX_SCOPE=off`. Without `loginctl enable-linger` a user scope still ends at your last logout, as any user service does.

Installer-only: `FLEET_OC_GOAL_PLUGIN_URL`, `FLEET_OC_GOAL_PLUGIN_REF`, `FLEET_OC_CONFIG_DIR`, `FLEET_PREFIX`, `FLEET_ROLES_DIR` (default `<repo>/roles`), `CODEX_HOME` (default `~/.codex`). Kiro: `FLEET_KIRO_BIN` (default `kiro-cli`), `KIRO_HOME` (default `~/.kiro`; passed to kiro lanes and read by the installer and lifecycle when set), `FLEET_KIRO_GOAL_MAX` (default 20, the `--max` of `/goal`). agy: `FLEET_AGY_BIN` (default `agy`), `FLEET_AGY_HOME` (default `~/.gemini`; where the installer writes and where launcher and lifecycle read transcripts; agy itself always uses `$HOME/.gemini` on tmux; an ACP lane passes `--gemini-dir $FLEET_AGY_HOME`, #320). Runtime: `FLEET_BIN` (the `fleet` script fleet-mesh runs to reopen a parked lane; default `<repo>/bin/fleet`).

## Status label

The fleet session shows tmux's own `status-left` unless you set one. `fleet status-label` changes it for the fleet session only (`set-option -t`, never `-g`):

```bash
fleet status-label '[#{session_name}:#{window_index}] '   # save to $FLEET_STATE/status-label and apply now
fleet status-label                                        # print "saved: ..." and "live: ..."
fleet status-label --reset                                # delete the file, unset both options on the session
```

The format is saved verbatim (a trailing space stays). `status-left-length` is set to the rendered width plus 1 (counted in characters, never below 10), so a long label is not cut off. `FLEET_STATUS_LABEL` overrides the file. Every `fleet launch` re-applies the label right after the session exists, so it survives reattach and a tmux server restart. With no file and no env the kit makes no status option call, so the default is unchanged. With no session yet, the label is saved and applies on the next launch. Test: `bash test/test_status_label.sh`.

## Goal files

For Codex tmux lanes, `fleet launch --cli codex NAME goal CONDITION` and `fleet reopen NAME --fresh --with-goal` open the TUI and wait for its empty composer. Fleet types the slash command, checks the draft before pressing Enter, and uses the rollout file held open by the pane's process to find the session. The launcher verifies the exact objective in that session's `thread_goals` row in `$CODEX_HOME/goals_1.sqlite` (default `~/.codex`). If the goal cannot be verified, Fleet attempts to close the pane and reports whether it could verify the closure. Fleet withholds keys when its screen check sees the update or trust menu. Codex tmux goal mode still sets and verifies the goal with `--no-proof`. The proof uses `lsof` on macOS and `/proc` on Linux.

`fleet goal-rearm NAME` and an answer that unblocks a `fleet-goal wait` can also re-arm Codex tmux lanes. Re-arm uses the existing session and verifies the regenerated objective in its database. When that objective already exists as a blocked goal, Fleet uses `/goal resume` to continue it. It leaves the wait marker in place on failure. The transcript-based re-arm checks below apply to Claude.

A lane that works for longer than the re-arm waits (30 minutes) keeps its re-arm owed (#902): `fleet tick`, or the schedule's `tick-hooks` job every 2 minutes, types the `/goal` once the lane is at an empty prompt. A park, a retire, a new goal or a new GOAL WAIT ends it. ROUTE gets an alert only when the lane is stuck on something else, such as a dialog.

```
fleet-goal new <goal.json> --goal "<text>" [--report-to NAME]
fleet-goal check <goal.json>        first line OK or FAIL <path>: <why>; exit 0/1
                                    after OK, one "NOT DONE: Q1 is open and blocks G1 ..." line per open call that blocks a phase or gate; still exit 0
fleet-goal condition <goal.json> [--report-to NAME] [--turns N]
fleet-goal wait <goal.json>         GOAL WAIT: <call ids> (exit 0) when only open calls remain (DECIDE calls Q<n>, AUTH asks A<n>, ROUTE holds R<n>), else NOT WAITING: <why>
                                    (a call DECIDE closed as overtaken is NOT WAITING, with the reason)
fleet-goal wait <goal.json> --on ROUTE --reason "PUBLISH GO" [--blocks ID,ID] [--resource KEY]
fleet-goal wait <goal.json> --on outside --reason "PR 12 gets a new push"
                                    records hold R<n> (on ROUTE) blocking what is left, then waits as above
fleet-goal close <goal.json> --report "<text>" | --report-file FILE|- [--report-to NAME]
                                    the finished end: GOAL CLOSED: ... (exit 0) once it has sent the one final report, else a
                                    NOT CLOSED: <why> line per missing thing (exit 1) and nothing sent
fleet-goal would-wait <goal.json>   read-only, from any session: WOULD WAIT: <call ids> (exit 0) or WOULD NOT WAIT: <why> (exit 1)
```

Run Claude lanes on Claude Code 2.1.354 or later. The `/goal` judge of 2.1.353 sent most finished lanes back until they ran a wait (#908): over 10 real finished sessions, 2 runs each, it accepted 1 of 20 and 2.1.354 accepted 20 of 20. A finished lane that is still refused tells ROUTE and quotes the refusal; it never fakes a wait.

`check` needs what the [table below](#fields-fleet-goal-check-reads) marks `yes`, and one of `openCalls` or `openForHuman` (a `goal` written as an object needs a `title` or an `objective`). `condition` prints a `/goal` line under 4000 characters that names the file, says the file wins, takes the GOAL CLOSED line that `fleet-goal close` prints as the finished end (the ending from before it, an OK check, a `GATE <id> PASS` line per `gates` key and a report, still counts; with so many gates that the line would pass 4000 characters it names only `close`), has a `GOAL HALT: <reason>` exit, a turn bound, and a wait end: when only `openCalls` items remain, the lane runs `fleet-goal wait <goal.json>` as its last command and the goal ends on that GOAL WAIT output (a GOAL WAIT the session only types does not count). A step ROUTE holds ("publish on PUBLISH GO", a test slot) is not a call, so it used to leave a lane with nothing to wait on: `NOT WAITING: no open call`, and the stop hook fired turn after turn (#368). `fleet-goal wait <goal.json> --on ROUTE --reason "PUBLISH GO"` records it as an open item `R<n>` with `on: "ROUTE"` that blocks every phase and gate not yet in `done[]` (or the ids in `--blocks`), once (a repeat adds no second hold), then waits: `GOAL WAIT: R1 (only open calls remain; R1 waits on ROUTE: PUBLISH GO)`. `fleet tick` then shows the lane as `park`, and a message from ROUTE (only ROUTE, when holds are all it waits on) reopens it with its goal re-armed; the lane marks the hold answered when ROUTE says go. A hold nobody answers is not left to sit (#713): once it is 2h old, `fleet tick` sends `RECHECK R<n> <lane>: <reason> (<age>)` to ROUTE (one message per tick for all due holds), again every 2h while it stays open. Only a hold's first reminder wakes ROUTE: repeats land in its inbox with no wake until 6h after the last one that woke it, when one wakes it again (#1041). DECIDE gets one `HOLDS-DUE <n> ...` digest line per tick, which `fleet decisions intake` records as a hold for ROUTE (#781). A hold whose wait is dead is never sent: a retired lane, a pr-loop whose PR merged or closed, or a hold whose own `blocks` are all in `done[]`, and view 1 pins the parked lane's wait with its age. `--resource test-slot` tags the hold, and tick prints `QUEUE test-slot: <lane> R<n> (<age>), ...`, oldest first. A wait on someone outside the fleet (a PR author's push, a person's reply) is `--on outside` (#962): the same hold with `on: "outside"`, never rechecked with ROUTE or DECIDE, listed by tick as `OUTSIDE <lane> R<n>: <reason> (<age>), not rechecked`; ROUTE's message still re-arms it, and rerunning with an open ROUTE hold's reason moves that hold to outside in place. Done, halt and wait are worded as three endings, any one of which meets the condition, and the halt and wait say they need no gate line, so the judge does not answer a valid wait with "parked, not met" (issue #289). The condition words them in the order Wait, Halt, Done, tells the judge to check them in that order and that what one ending lacks (a gate line, a report) never makes a held one not met, and accepts the wait last in a chain after a check (`fleet-goal check <g> && fleet-goal wait <g>`, the check's OK line first); an echoed GOAL WAIT still does not count (issue #352). An open AUTH ask is a wait reason like a DECIDE call: the wait line names it (`GOAL WAIT: Q11 A3 (only open calls remain; A3 waits on AUTH)`), and AUTH's `AUTH A3 resolved: ...` message names the id, so it re-arms the lane. `wait` refuses (NOT WAITING, exit 1) unless at least one call has status `open` and every phase and gate is in `done[]` or named in an open call's `blocks` list. With `FLEET_NAME` set it leaves `$FLEET_STATE/goal-wait/<name>.json`, and the next message that can unblock the wait (from ROUTE or DECIDE, a relayed `[answer ...]`, or one naming a waiting call id; never a record-only note or peer chatter) types the lane's `/goal` back once the lane is idle with an empty input box, so the work resumes inside an active goal (#259). Only the lane that owns the goal may wait on it (#386): a standing desk or another lane gets `NOT WAITING: <whose goal it is>`, exit 1, with no marker and no edit to the goal file, and a re-arm drops a marker that would set a goal in a desk or another lane's goal. To only look, from any session, run `fleet-goal would-wait <goal.json>`. A `/goal` typed while the woken lane is already busy with the message is queued and set when that turn ends; the re-arm counts that queued `Goal set:` row too, so it is not reported as a failure (#322), and one queued longer than the 30 s confirm window is waited for up to `FLEET_GOAL_REARM_QUEUED` s (600). A lane `fleet park` is stopping is never typed into (#349): the park leaves a pid-stamped `$FLEET_STATE/parking/<name>` signal from before its `/compact` to its end, the re-arm waits it out (a lane parked meanwhile is a SKIP that keeps the marker, so the next message re-arms it), and a `/compact` still queued or one that ended under `FLEET_GOAL_REARM_SETTLE` s (5) ago counts as busy. A failure says which case it was: the typed `/goal` ran as a plain prompt (its head lost), it stayed queued, or neither it nor the text reached the transcript (keys lost). When the typed text does not land whole, no Enter goes and the alert says what is left in the box: `the box was cleared`, `text is still in the box`, `the box reads empty`, or `the box could not be read back (<why>): text may still be in the box` (#364: a read that finds no box at the cursor is never taken for an empty box, and a box the kit can't read is never cleared blind). A typed `/goal` taller than the pane, its prompt row scrolled off the top, reads as its tail, which still has to end with the last typed chunk. A box Claude has scrolled under its `─── ↑ N more ───` rule reads from that rule down, also when the lane's name sits at the rule's right end (`claude -n <lane>`, every kit lane, #372). One read that is not the `/goal`'s start (a frame captured mid-redraw under load) is not a failure: it counts only when every read for `FLEET_GOAL_REARM_HEAD_CONFIRM` s (2, scaled up by the load per core) agrees (#876), and `fleet-goal condition` gets a timeout scaled the same way (30 s to 240 s, `FLEET_GOAL_CONDITION_TIMEOUT`) and one retry. A failed landing leaves the screen it read (the frame the verdict came from), cursor row marked `>` and the pane size on top, in `$FLEET_STATE/goal-wait/<name>.landing-screen.txt` (at most 16 KB, replaced each time) and the alert names that file. It is a real lane's screen: it stays local, and anything quoted from it in an issue is scrubbed first. `fleet goal-rearm <name> [--turns N]` does the same by hand, from the roster's goal file: it prints a start line at once, waits up to 90 s (`FLEET_GOAL_REARM_NOW_WAIT`) for the lane to be idle with an empty box, and ends with one `OK`, `SKIP` or `FAIL goal-rearm <name>: ...` line, exit 0 only on OK; a by-hand failure is that line, not a ROUTE alert. A FAIL line names the field and what is missing (`phases[0]: missing id`, `openCalls[2]: missing status`). A lane whose goal is met closes with one command, `fleet-goal close <goal.json> --report "<text>"` (#395), after its last edit to the goal file. It wants an entry with evidence in `done[]` for every phase and gate and no open call, sends the final report to `reportTo` once and prints one `GOAL CLOSED: ...` line with every gate line in it. If something is missing it prints a `NOT CLOSED: <why>` line for each thing, exits 1 and sends nothing. A phase or gate the human dropped has an entry that names the answered call, `{"phase": "P2", "dropped": "Q12"}`; it is shown as dropped, never as passed. An entry that plainly says the opposite (`FAIL`, `started`, `not run yet`) does not count. Running it again, or after the lane itself sent such a report about this goal to a desk of its own fleet, sends no second one. When the desk can't be reached the report waits in its inbox and counts as sent.

### Fields `fleet-goal check` reads

A goal file from another tool works as it is when it holds these fields: nothing is converted. This is every field `fleet-goal check` can refuse a file over; other fields are left alone. `[]` marks each entry of a list, and a dotted field is needed only when the object holding it is there. A small example with made-up work: [docs/goal.example.json](docs/goal.example.json).

<!-- goal-fields:start -->
| Field | Needed | Type | Rules |
|---|---|---|---|
| `goal` | yes | string or object | what the lane is for; not empty |
| `goal.title` | one of `goal.title`, `goal.objective` | string | when `goal` is an object, this or `goal.objective` must be non-empty text |
| `goal.objective` | one of `goal.title`, `goal.objective` | string | the other name for the same |
| `phases` | yes | list | not empty; each entry an object |
| `phases[].id` | yes | any | not empty, `0` or `false` |
| `nextAction` | yes | string | not empty |
| `done` | yes | list | evidence so far; `[]` at the start (entries are not checked, apart from time stamps) |
| `openCalls` | one of `openCalls`, `openForHuman` | list | questions waiting on an answer, each an object; `[]` when none |
| `openForHuman` | one of `openCalls`, `openForHuman` | list | the legacy name of `openCalls`; never both |
| `openCalls[].id` | yes | any | `Q<n>` for a DECIDE call, `A<n>` for an AUTH ask; not empty, `0` or `false` |
| `openCalls[].question` | yes | any | not empty, `0` or `false` |
| `openCalls[].status` | yes | any | not empty, `0` or `false`; `open` while it waits |
| `openCalls[].blocks` | no | list | text ids of the phases and gates the call holds up; an unknown id is refused |
| `decisions` | yes | list | answers so far, each an object; `[]` at the start |
| `decisions[].id` | yes | any | not empty, `0` or `false` |
| `decisions[].decision` | yes | any | not empty, `0` or `false` |
| `gates` | no | object or list | an object keyed by gate id, or a list of `{id}` (an entry without an `id` is skipped; once a call has `blocks`, an `id` that is a non-empty list or object is refused) |
| `keepTools` | no | list | only `Workflow`, `ScheduleWakeup`, `ReportFindings`, `Artifact`, `all` |
| `tools` | no | list | not empty; the names `fleet launch --tools` takes: `all`, a tool name or `mcp:NAME` |
| `costTag` | no | string | not empty; no spaces, commas or `=` |
| `complexity` | no | number | a whole number from 1 to 10 |
| `parent` | no | string | not empty |
| `bundleReason` | no | string | not empty |
| `authorizedBy` | no | list | not empty; call ids like `Q123` |
| `desktop` | no | object | `apps` and `trust` only |
| `desktop.apps` | yes | list | needed inside `desktop`; app names, not empty |
| `desktop.trust` | no | number | a whole number from 0 to 3 |
| `at` | no | string | `YYYY-MM-DDThh:mm`, seconds optional, then `Z`, `+hh:mm` or `-hh:mm` (fractions of a second and `+hhmm` pass too); at any depth; the shape is checked, not the date |
| `answeredAt` | no | string | the same |
| `lastReconciled` | no | string | the same |
<!-- goal-fields:end -->

## Fleet UI

One window for the whole fleet (#124): a chat view of every lane's transcript with collapsible tool calls and diffs, a raw terminal toggle per pane, DECIDE's open calls as cards with one button per option, and AUTH's sign-in number in big type over every tab. It is a client of the hub below, so it runs as the desktop app (Tauri 2, in `ui/src-tauri`) or in any browser.

```bash
fleet ui              # start the hub if needed, then open the built app, else <hub>/app/ in the browser
fleet ui --browser    # the browser client even when the app is built
fleet ui page         # fetch the page of this version, ready built; installers and fleet update do this for you
fleet ui decide-typing on|off|status   # may the page type into DECIDE beside answering its calls? Off by default
fleet ui build        # bun install + bun run build in ui/, then the Tauri app (target dir ~/.cache/fleet-ui/target)
```

- **No bun needed** (#1021): each kit release carries the page ready built. It is used only when it matches this version and this `ui/` exactly. If you changed `ui/`, or run a checkout between two releases that changed it, the page is built with bun. What is checked: [docs/ui/release.md](docs/ui/release.md#the-page-on-every-kit-release).
- **Main screen** (#989): three columns. Left: the calls that wait on you, your sessions, and the call tools. Centre: the chat with DECIDE, with answer cards. Right: tokens, drafts with the number `send N` takes (`Snooze 1d` puts one away for a day, #1054), and messages with other fleets. Nothing on it sends a draft. The tab bar is on every other screen.
- **Tabs**: HOME (the main screen), CMD (AUTH short over ROUTE, DECIDE as the full right column with the call cards above its chat), MTR (on 0.x WATCH and BROWSE) and LRN (on 0.x LEARN), which stay in the bar as fixed tabs (`ui/src/App.tsx:17-19`) though 1.0 retires those desks, then one tab per live worker lane with a status dot and an unread pill. Cmd/Ctrl+1..9 switch tabs.
- **Typing into DECIDE is off by default**: the page answers calls, and anything else is typed in DECIDE's own terminal. `fleet ui decide-typing on` in a normal terminal switches it on, `off` switches it back; no restart. The page and `status` say when it is on.
- **Chat or Terminal**: every pane has the toggle. Claude lanes open in Chat; Codex and OpenCode lanes open in Terminal.
- **Writes are the human's own keys**: the composer types into the lane's pane only when its input box is empty, a call card types the short answer (`901a`) into DECIDE's pane, and "tell ROUTE" sends ROUTE a mesh message. Half-typed text stays with its lane or its call, in memory only (#992). The cards' Snooze 1d, Refresh all, Retry and Notify buttons do what the older decisions page's do, through its routes (#985). The UI never launches, parks or stops a lane (Q341) and never writes the auth log; an answer you click is recorded by DECIDE, not by the UI (Q339).
- Human only: inside a lane (`FLEET_ROLE` set) `fleet ui` exits 4. Prebuilt apps ship on `ui-v*` releases ([docs/ui/release.md](docs/ui/release.md)).

User guide: [docs/ui/README.md](docs/ui/README.md). API: [docs/ui/api-v1.md](docs/ui/api-v1.md). Tests: `python3 -m unittest test.test_ui_e2e -v`.

## Fleet UI hub

One loopback page for every desk, on one port with one token (Q700). Each desk page is a tab, mounted from the page's own handler, plus a read-only ROUTE board:

```bash
fleet ui serve --open     # http://127.0.0.1:7343/?t=<token>: tabs /decide/ /learn/ /watch/ /route/ (/ goes to /decide/)
fleet ui url [--tab T]    # the hub URL (token included) while it answers, else exit 3
fleet ui serve --port 0 --url-file PATH   # a second hub beside it, its URL in a new file of your own: nothing that finds the first one changes
```

To try the Fleet UI layout A (three columns) in a terminal, `fleet ui tmux` opens it as a tmux layout on its own server, `tmux -L fleet-ui-try`, never the fleet's (#959). Left: the calls waiting with their recs (`fleet decisions lr`) over the desks (`fleet desk-view`, a desk that is down first, with the reason) and the lanes by state (`fleet lane-view`). Centre: the DECIDE chat (`fleet decisions chat --follow`), read only; answers stay typed in the DECIDE pane. Right: tokens for 1h, 24h, 3d and 7d (`fleet burn`), drafts by topic with a rec each (`fleet outbox ll`), recent decisions (`fleet decisions recent`) and relay messages in and out (`fleet relay messages`). Each pane refreshes on its own and its border shows its command. `fleet ui tmux --dry-run` prints the tmux commands; `fleet ui tmux --stop` ends only that server.

- **Tabs**: `/decide/` (the DECISIONS UI below, with its live updates and `notifyCommand`), `/learn/` (the LEARN page), `/watch/` (the WATCH page), `/route/` (the roster and the last 30 answers in `decisions-log.jsonl`, read only; in the pane: `fleet ls`). A tab strip on every page switches between them; it leaves out `/learn/` and `/watch/` once those desks are retired (#984).
- **The old commands are aliases**: `fleet decisions serve`, `fleet learn serve` and `fleet watch serve` print the hub URL for their tab when the hub answers, else start the hub (their first stdout line keeps its `DECISIONS UI:` / `LEARN UI:` / `WATCH UI:` prefix, now with the tab URL). The standalone pages stay as modules (`python3 lib/fleet_learn.py serve`, `python3 lib/fleet_decisions.py serve`, `python3 lib/fleet_watch_serve.py`), which their own tests use.
- **Security**: every page's rules, once. Loopback bind only, a fresh token per launch (`?t=` for page loads and SSE, the `X-Fleet-Token` header for every POST), Host and Origin checks, lane text escaped or rendered with `textContent`, the token kept out of the request log, the URL in `$FLEET_STATE/ui.url` (mode 0600, removed on exit). The guard is LEARN's human-only check: any `FLEET_ROLE` is refused (exit 4), `decide` and `watch` included, since one token opens every tab.
- **Port**: `--port`, else `$FLEET_STATE/app.json` `{"ports": {"ui": N}}`, else 7343 (7340-7342 stay free for the standalone pages).

## DECISIONS UI

A second front end on the desk's own state for answering calls without typing into the desk pane. It reads `decisions.jsonl`, the desk goal file, `decisions-log.jsonl` and the roster, and writes only through the desk's paths (`fleet_mesh` mark and deliver, `desk.sh answer`), so a pick in the UI and an answer in the desk pane end in the same state (tested).

```bash
fleet decisions serve --open          # the hub's DECIDE tab, http://127.0.0.1:7343/decide/?t=<token> (see Fleet UI hub)
fleet decisions tui                   # terminal fallback; j/k move, a/b/c pick, o own answer, r refresh all, v called list, ? help
fleet decisions pick Q12 --version <token> a   # the token is the call's pickVersion from `ll`; or --text "own words" | --edit "changed rec" | --refuse "why"
fleet decisions overtaken Q12 --reason "the PR was closed"   # DECIDE or you: close a call events overtook, without an answer
fleet decisions overtaken Q12 --rule "Q8" --option a         # the same close, under a standing rule you gave in Q8
fleet decisions ask "Ship it?" --summary "Ship the fix today?" --options "yes (rec),no" --wait --timeout 30m   # from a lane: exit 0 picked, 1 refused or own answer, 2 no answer, or none that counts yet, 3 closed as overtaken
fleet decisions queue                 # DECIDE pane: up to two stable pending calls and a remaining count
fleet decisions queue mode quiet      # switch to the quiet pane (classic | toggle; bare mode shows the view)
fleet decisions queue release on      # release push: the release's calls go first in the pane (ends by itself after 6h); off | status
fleet decisions ll                    # every open call, one block each: age (STALE, ttl, last refresh), rec, asker, full question, options with their downsides, and the call's version to answer against; --json
fleet decisions lc                    # the same open calls, one line each, grouped by PR, ticket or lane with a batch line for the cheap ones (STALE, due 30m, posts, [rec]); --json
fleet decisions lr                    # the same open calls, one line each, with what each recommends: rec letter and the rec option's text, plus the policy-prefilled rec where it differs (DECIDE x), after the asker's one-sentence summary when there is one; --json
fleet decisions chat                  # the DECIDE chat as cards a UI renders: text, table, chart (a fleet-chart JSON block, tokens only) and live call cards with a pick command per option; --json, --after CURSOR, --follow (NDJSON)
fleet decisions lc --tui              # a standing pane: the calls grouped by PR, issue or lane, a cursor (j/k, PgUp/PgDn, g/G), the selected call or group in full below, a letter answers it through pick with its version; ? keys, q asks quit y/n
fleet decisions find "ship it"        # past answers; an exact repeat of an answered call is answered from the log with its quote
fleet decisions recent               # answered calls, newest first: id, date, pick (the letter, else own/refuse), the question on one line; --limit N, --json (with each call's summary and its options as answered)
fleet decisions undelivered           # answers that have not reached every lane that asked, one line each: id, lanes; then the answers changed later
fleet decisions revise Q12 --summary "Ship the fix today or wait?" --why "short line"   # one plain sentence, up to 90 characters; new question or option text without one drops the old
fleet decisions report Q12 ok "merged"   # the asker says whether it acted on the answer
```

- **Labels** (#1052): every call on the cards and in `ll`, `lc` and `lr` starts with one: `NEW`, `SEEN BEFORE` (shown N times), `CHANGED (2nd version)` with what changed since you last saw it, `BACK` with your earlier answer and why it is asked again, or `FOLLOW-UP to Q12` with what you picked there. The kit works it out from the store and from what was really shown to you, not from what the asker says. A call from before labels says `OPEN SINCE <date>`. The panes and the older `/decide/` page start a call with the same label, in its short form in one-line lists (`BACK`, `CHANGED v3`, `OPEN SINCE 11-30`); the app of `fleet ui` leaves out `SEEN BEFORE` and `OPEN SINCE` (#1078). The page counts a call as shown after it has been on screen for a moment in a visible tab, a pane when you move to it or open it; a poll or a redraw counts nothing. An asker names the answered call a new one grew out of with `followUpTo` in `decision_open` or `fleet decisions ask --follow-up-to Q12`.
- **After a shortened chat** (#1126): when Claude Code compacts DECIDE's chat, by hand or automatically, DECIDE gets its open calls and the answers that have not reached every asker, from the saved records: one line each, at most 6000 characters, then how many more there are. No call counts as shown by it, and a letter still needs a card you saw. A DECIDE on another CLI gets no such list; it runs `fleet decisions queue --receipt` as before.
- **`lc --tui`** (#655) is the grouped lc view as a standing pane (deskA puts it above DECIDE). It reads the `fleet decisions lc --json` object in process every 2 seconds (`--interval`) and redraws when it changes, on a key and on a resize, at the width of its own tty. Each group (a PR, an issue or a lane) has a header with its askers and STALE count, its calls one line each (`posts` marks a call whose answer acts outside the fleet, `[a]` its rec), and its batch line (`g1r = 1490a 1496a`, typed in DECIDE). The lower half shows the selected call in full (the whole question, every option with its downside, the version) or the selected group (its batch line and why each other call needs reading); J/K scroll it. A letter answers the selected call at once through `fleet decisions pick <id> --version <the version drawn> <letter>`, so the role gate and the stale, changed and moved-subject refusals are the pick path's own and their text shows in the footer; Space takes the rec; a call that posts asks y/n first; a letter that is also a move key (j k g G q J K) is typed after `:`. Keys and look match the burn pane; the tty mode comes back on every exit.
- **Open calls** are cards, newest on top: the recommended option first and marked `rec`, each option's downside, an own-answer box (Enter sends), and `also asked by` when other lanes asked the same thing (relay targets plus open duplicates of the same question). A click greys the card at once; a pick is idempotent on the call id, so a second click, a second tab or the desk pane answering first relays nothing more (HTTP 409, CLI exit 3).
- **Relay at click time** to every asker, and to the asker only: a copy to `$FLEET_ROUTE` only with `copyOrchestrator` on (default off; ROUTE reads `decisions-log.jsonl`). One log line per pick in `decisions-log.jsonl`: `{id, at, asker, verbatim, relayedTo}` plus `via:"ui"`, `frontend` (web, cli or tui), `kind` (pick, own, edit, refuse, found), `copiedTo` and `delivery` (each target's own `deliver()` result string), and `caller`: how the kit identified who answered.
- **Who can answer** (#1034): you, from a terminal, a pane, the info pane or the page, and DECIDE. The kit looks at the processes above the command, so a lane, a schedule job or a tick hook is refused. If those processes can't be read, it refuses and says so. To look for odd ones: `jq -r 'select(.caller) | [.at, .id, .caller] | @tsv' "$FLEET_STATE/decisions-log.jsonl"`. This can't stop a program running as you from writing the files directly.
- **Was this you?** (#1045): an answer you give outside DECIDE is signed `human`, one DECIDE records keeps DECIDE's name. When the kit can't be sure it was you (`fleet-pane`: a pane of the fleet's own tmux server; `no-terminal`: no terminal and no lane above the command), the answer still counts at once, and DECIDE gets one line with the call, the answer, how it was identified and when, to ask you once. If you say no, DECIDE tells the lane that asked. The lane that asked sees `(given without a terminal)` in a `no-terminal` answer; that only informs it. DECIDE asks in one more doubtful case too, unless roles.toml has `decide_was_this_you = "off"` (#1093).
- **Overtaken calls** (#384): when events make a call pointless, `fleet decisions overtaken <id> --reason "<why>"` closes it, also when it is stale or its PR moved and a pick would be refused. It is not your answer: no `decisions-log.jsonl` row, no pick forwarded, nothing approved, and a later answer is refused. No lane is woken; each asker finds one inbox line with the reason, `fleet-goal wait` refuses to wait on the call, and `fleet tick` prints `OVERTAKEN <lane>: ...` for a lane already waiting on it. Only DECIDE, or you in your own shell, can run it (exit 4 otherwise). The call and the line say which: DECIDE's name is used only when DECIDE did it, your own shell is `human` (#1033, #1045). `--rule "<rule>" [--option a]` instead of `--reason` closes a call under a standing rule of yours: the row keeps it as `closedByRule`, and it never counts as your pick. A call named in the rule (`Q8`) must be on record as your answer. Refreshing and revising work the same.
- **Table a call** with `fleet table call` to keep its options and a note while it waits for a time or event. See [Tabling calls and work](#tabling-calls-and-work).
- **Called list** badges come from those strings: `relayed HH:MM`, `queued (no live lane)`, `reopened`, or `relay FAILED` with a Retry button. Retry wakes the failed or queued targets again without writing a second inbox line. `decision_report {id, ok, note}` (or `fleet decisions report`) adds `acted on` / `act failed`.
- **New calls** slide in, the tab title shows `(n) DECISIONS`, and a desktop notification (Notify button) focuses the card on click. `notifyCommand` in the config runs on each new call while the server is up (`notify: false` turns both off) with `{title}`, `{body}`, `{url}` and `{id}` filled in; `{url}` deep-links to the card (`...?t=<token>#Q12`).
- **Refresh all** asks ROUTE to have every live lane re-sync, then looks for answers given elsewhere in `refreshSources`. Results go to an A/B page: keep A (the call stays open) or use B (relay the found answer). B needs a second Confirm click, enforced by the server, and rows nobody approves stay open. A B whose quote is not found verbatim in its named source is dropped and counted as `ungrounded: n`.
- **Live updates** over SSE (`/events`), with a 1 s poll fallback.
- **Security**: binds loopback only (`--bind` accepts 127.0.0.1, ::1 or localhost and refuses anything else), a random token per launch (`?t=` for page loads and SSE, the `X-Fleet-Token` header for every POST), Host and Origin checks, lane text rendered with `textContent` only, the token kept out of the request log, and the URL written to `$FLEET_STATE/decisions-ui.url` (mode 0600). Only the human answers calls: `serve`, `pick` and `tui` refuse (exit 4) unless the shell has no `FLEET_NAME` and no `FLEET_ROLE`, or it is the DECIDE lane itself.
- **tmux popup**: `bind C-d display-popup -E "fleet decisions tui --one"` answers the newest call in a popup, with `gum` when it is on PATH, else curses.
- **Per-call permissions**: `decision_open {question, options, allow: [pick, edit, own, snooze, refuse]}` limits what the card offers (default: all), and `pick`/`snooze` refuse anything not allowed, whichever front end sends it.
- **Same id, two calls**: if the desk goal file and `decisions.jsonl` hold different questions under one id, the card says so and offers no answer buttons; answer it in the desk pane.
- **Limits**: the role guard reads `FLEET_ROLE`, so it stops mistakes, not a lane that clears its own env on purpose. Refresh approvals in the TUI go through `fleet decisions refresh choose <id> B` then `refresh confirm <id>` (the `r` key prints both).

DECIDE's pane uses the quiet queue by default. Empty slots fill by the existing TTL or recheck deadline, then by
whether a worker goal marks the call as blocking unfinished work, then oldest first. Calls keep their slots across
refreshes and desk restarts while eligible (during a release push, see below, a release call can take a slot on a redraw). Expired and snoozed calls stay in the full list and return to the compact
queue when eligible for a free slot. Type `ll` in DECIDE for the full list or include a call ID when answering, such as
`12b`. Urgent AUTH notices appear independently. Run `fleet decisions queue mode classic` to return to the one-call-at-a-time pane
prompt. The setting is read on the next queue command.

**Busy hold** (#633). While `fleet inbox calendar now` says busy (busy.json at most 15 minutes old and covering now),
the pane fills a free slot only with urgent calls: AUTH asks, calls opened with `urgent: true` (a breakage: lanes set it
on `decision_open` only when something is broken now), and calls whose deadline falls inside the block. The rest wait
for the block's end and the footer says `Busy until HH:MM: N calls wait for then.` An urgent call with no free slot moves
the later non-urgent card out. A missing, stale or uncovered calendar holds nothing. When the block no longer holds
them, call upkeep sends DECIDE one `HELD-CALLS` line so it redraws.

**Release push** (Q822). While a release is being pushed, its calls should not wait behind unrelated ones. The
release lane (or ROUTE) runs `fleet decisions queue release on` when the push starts and
`fleet decisions queue release off` once the release is out; `--for 90m` sets how long it lasts (default 6h, after which
it is off by itself), and `fleet decisions queue release` shows it. Any session may run it: it only orders the pane and
never answers. A call is a release call when its pinned subject is in a release repo (`--repo OWNER/NAME` or `--repo NAME`,
default `tmux-agent-fleet-kit`) or its asker, source or a joined asker has a release lane prefix (`--lane-prefix`, default
`kit-`). A call ROUTE relays with no subject and no lane source is not one. While it is on, the pane starts with
`Release push: release calls first. N others wait.`, release calls and calls due within 30 minutes rank first, and on the
next redraw a release call no empty slot can take moves another call out (the later slot first; one due within 30
minutes keeps its slot), and only a release call takes the freed slot. Answering is unchanged: a card on screen takes its
answer until the pane redraws, and an answer typed for a card a redraw moved is refused with the new view, as for any
changed view. Any run of `fleet decisions queue` is a redraw, so one run by hand during a push can move a card off the
pane; an answer typed against the older view then gets exit 4 and the new view, and nothing is recorded. The switch is stored as
`releaseQueue` in `$FLEET_STATE/decisions-ui.json`. `ll`, classic mode and the web UI are unchanged.

An answer is bound to the version of the call that was shown (#457). Each call has a version token (`pickVersion`), a hash of everything on the call except who asked and pending notices. The quiet queue binds your answer to the view you saw. If the call was revised, refreshed, re-pinned or changed in any other way since then, the answer is refused with the current text, nothing is relayed, and you review the new card first. `fleet decisions pick` and `decision_answer` take the same version, and a call with a pinned subject, an irreversible option or a revision refuses an answer that has none. Lanes that open the same call (same question, options and claims, same revision) join one call instead of making copies, and the answer goes to every lane that asked (#445). A call stays valid for 2 hours when it is external and 24 hours when it is local. Set `callTtl` in `$FLEET_STATE/decisions-ui.json`, or pass `ttl` to `decision_open`, for another limit up to 366 days. A call also goes stale when a re-read of its pinned subject finds that a fact it tracks changed (on 0.x also when WATCH finds it; nothing writes `watch/stale.jsonl` on 1.x, `lib/fleet_watch.py:942`). Stale calls leave the quiet queue, and any answer but a refusal is refused until the asker runs `fleet decisions refresh-call <id>` if the call still holds, or revises it. An answer that could not be delivered is kept and retried: `fleet decisions retry <id>` retries it now, and WATCH or `fleet schedule` retries it after waits of 1, 5 and 30 minutes. `fleet decisions upkeep` runs one such pass by itself (stale and recheck notices, then answers still owed).

**Lessons in DECIDE** (#502). DECIDE can show a short lesson or a one-question quiz after every five answered calls. It is off by default and works in the quiet view only. Type `lessons on` in DECIDE to start and `lessons off` to stop; from a shell the human runs `fleet decisions lessons on|off|pause|next|status|list`. A lesson appears above your calls and blocks nothing: type `ok` when you have read it, or `ok lesson` when exactly one call is on screen. A quiz appears alone, and what you type there is the answer to the quiz and never answers a call. For some quizzes DECIDE then shows the expected answer, and you type `right` or `wrong`. `skip` puts a card off until the next day, `bad` means it never comes back, and `bad and fewer like this` also makes similar cards rarer. `learn` shows the next card now and `learn list` shows past cards. A call due within 30 minutes goes before a card. While a quiz is up, DECIDE's other answer commands are refused, and `fleet decisions lessons pause` takes the card down so calls can be answered. The cards come from the practice queue (`fleet learn practice`). Lanes other than DECIDE can only read the state (`status` and `list`). `sent` and `sent NUMBER` (also with `not`) are never taken as a quiz answer. While lessons are on and no call, draft or card is open, DECIDE tidies up to three lesson rows with `fleet learn curate` and `fleet learn confirm`; that limit is in its role text, not in the code.

Config `$FLEET_STATE/decisions-ui.json` (all optional):

```json
{"port": 7340, "notify": true, "notifyCommand": ["terminal-notifier", "-title", "{title}", "-message", "{body}", "-open", "{url}"],
 "copyOrchestrator": false,
 "quietQueue": true,
 "intakeNotOurs": "mark",
 "intakeIdentities": ["my-other-login"],
 "refreshSources": [{"kind": "jsonl", "path": "$FLEET_STATE/decisions-log.jsonl", "label": "decisions log"},
                    {"kind": "command", "run": "my-chat-export --since 1d", "label": "chat"},
                    {"kind": "candidates", "run": "my-matcher", "label": "matcher"}]}
```

`intakeNotOurs` (#821) says what `fleet decisions intake` does with a TASK-CANDIDATE that is someone else's work: `mark` (the default) opens the call with `not yours: owner X.` in front, `fyi` sends ROUTE one FYI line instead of a call, `drop` skips it. A candidate says whose work it is with `author=`, `assignee=` or `reviewer=` after its url, or with a row `{"eid": ..., "author": ...}` in `$FLEET_STATE/decide/candidate-owners.jsonl`. It is the human's when any of those names one of their identities: `intakeIdentities`, watch.json `me` names and ids, and the prSweep hosts' `me` and `account`. With no owner fields, or no identities set up, intake works as before. `fyi` and `drop` only hide a candidate intake is sure of: an author or assignee is named, no owner field is empty, and `intakeIdentities` is set or watch.json `me.ids` (or a prSweep login) covers the item's source; anything less is only marked, so your own item is never hidden. Two state updates for the same `owner/repo#N` (a PR approved, then merged) while its call is open give one call, not two: the call shows both quotes and a yes forwards both. A different ask on that PR (a comment asking for more work) still gets its own call.

`jsonl` and `command` sources yield lines (JSON with `text`, `at`, `id`, or plain text) that name a call id; `candidates` yields `{id, quote, path, kind}` rows whose quote must appear verbatim in `path`. Python 3.9+ stdlib only, one static HTML file (`lib/decisions-ui.html`).

### Rechecking calls

A call past its recheck time goes back to its asker: one message per asker for all of its calls (`fleet decisions intake`). Live askers are woken in groups of 4 with 10 seconds between them (`FLEET_RECHECK_WAVE_SIZE`, `FLEET_RECHECK_WAVE_GAP`; the gaps add up to at most 60 seconds).

Time alone does not reopen a parked, done or stopped lane. The message waits in its inbox; the call stays on the two-card screen whenever fresh calls leave a slot free (it never takes a slot from one), and its card says `not rechecked`. The lane is reopened when the answer depends on it:

- the call is `urgent` or marked `external`, or one of its options posts or changes something outside the fleet;
- its pinned pull request moved, or its tracked claim facts changed. The call upkeep checks this for calls past their recheck time, without the lane, and reopens it once per recheck time (one group of lanes a pass; a reopen that fails is tried 3 times). A pin that did not move is refreshed with no lane at all;
- you answer it while it is out of date. An answer that is refused is not recorded and approves nothing; the card keeps your words until the call is refreshed.

While the fleet is paused nothing is woken or reopened; `fleet resume` wakes the lanes that were due.

Two limits to know:

- A held call shows on the two-card screen only when a card slot is free. With two fresh calls waiting it is not on that screen; the full list (`fleet decisions ll`) still shows it, marked `not rechecked`.
- A held call can pass its recheck time while it is already on screen. Its card letter still takes a reversible answer, recorded with an `answered while STALE` note. (For a live asker's call the screen instead says the shown calls changed and records nothing.) An answer that posts or changes something outside the fleet is checked first: it is refused when the pinned pull request moved or can't be read, or, with nothing pinned, when the call is past its recheck time. A new answer other than a refusal is not accepted on a call whose tracked facts changed.

### Tabling calls and work

```bash
fleet table call Q12 --until 2030-01-05T17:00:00Z --reason "Review next week" --note "Keep both options"
fleet table work "Review the examples" --event account-reset:examples --reason "Quota" \
  --note "Draft saved" --next "Compare the examples" --file examples.md
fleet table reset examples --at 2030-01-05T17:00:00Z
fleet table note Q12 "The second option got cheaper"
fleet table ls --json
fleet table resume Q12 Q14 Q15
fleet table drop Q12
```

- `--until` takes a date and time with a timezone. `--event` also accepts `call-answered:Q12`, `goal-done:example-lane`, and `issue-closed:owner/repo#42`. Quote issue refs in the shell. The goal event reads the lane's roster goal file for completed phases and gates and no open calls. The issue event reads GitHub via the existing `gh` account selection.
- `account-reset:NAME` uses a named reset time recorded by AUTH or the human. It works with any provider that reports a reset time. Record a fresh time for a later reset cycle. A missing, stale, or unreadable reset, goal, call or issue shows `unknown` and stays tabled.
- `note` adds to a tabled item while it waits: every earlier note stays with its time and author, the time or event is left alone, nobody is woken, and it is never an answer. The notes show in `ls` and come back with the item. DECIDE or the human notes a call; work follows the same rule as resume.
- A tabled call leaves the open list. DECIDE or the human can table, resume or drop it. On return it opens under its original ID with its options and saved note. `resume` takes several IDs: DECIDE gets one line naming them all, as it does for calls that come due together. One `resume` command per call is one message per call. Dropping it closes it without an answer.

### Moving a fleet to another computer

`fleet export` puts the fleet's settings, unfinished lanes, open and tabled calls, and saved work in one file. `fleet import` adds that file to an empty fleet on another computer (#1012). Both only show what they would do until you say where or `--apply`.

```bash
fleet export                                  # what would travel, what is held back, what stays here
fleet export --to ~/fleet-export.json         # write it (mode 600, never over another file)
# copy the file to the other computer, then there:
fleet import ~/fleet-export.json              # what would be added
fleet import ~/fleet-export.json --apply      # add it (you or ROUTE)
```

**Read the preview and the file before you share it.** Only fields on a fixed list travel, and an item with text shaped like a key (a token, a password in a URL, `password: ...`, a long random run) is held back, with the place named and the text not shown. A secret written in ordinary words has no shape to find: if a goal says "the door code is the year we met", it travels. The file is not encrypted.

- **Travels:** live lanes and lanes parked while they wait (`--all-parked` adds the other parked lanes with an unfinished goal), each as its goal file and launch options; open and tabled calls with their numbers; `fleet table` work; `roles.toml`, the names in `rules.env`, the browser-job switch and which desks are off.
- **Stays:** sign-ins and keys, relay pairing, unsent drafts, PR sweeps and their lanes, inbox sources, agent sessions, env and MCP settings of a lane (import names the lanes that had some), answered calls and other history.
- **The other fleet has to be empty:** no lanes, no call ever opened, no saved work, and its timers stopped (`fleet schedule stop`). Its desks may be there and stay as they are. A setting that is there already is kept, and what the file says is printed next to it.
- **Nothing starts by itself.** Imported lanes are parked, the timers are on hold, and no message is sent. The last lines of `--apply` list what to do by hand, in order: stop the old fleet first, so two fleets never work on the same thing.
- **Your home folder may have another path:** the old one is replaced everywhere in goals, calls and settings. A folder that is missing is listed, so you can clone it. A folder Claude does not trust yet on this computer is listed with the command that trusts it; import never trusts one itself, and until you do, that lane's first start stops at Claude's trust question.
- A file that is cut, changed, from a newer format or with an unsafe path or name is refused before anything is written, and an import that fails part way takes back what it made. The checksums find damage; they don't prove who wrote the file, so import only a file you made.

### Snooze a call, and call topics

Snooze hides a call until a time you pick (default one day) and brings it back on time, through the same table as `fleet table call` (#859). A snooze is not clamped to the call's TTL, so a call snoozed past it comes back STALE.

```sh
snooze 1189            # in DECIDE's queue input: one day
snooze 1189 3h         # 45m, 3h, 2d, 17:30, 9am, mon 9am, tomorrow, or an ISO time
snooze 1189 mon 9am
snooze topic billing 2d   # every open call in the topic; a call that does not allow snooze is skipped and named
topic 1189 billing        # set or change a call's topic (- clears it)
fleet decisions snooze Q1189 [WHEN|MINUTES]    # the same from the human's shell; a bare number is minutes
fleet decisions snooze --topic billing [WHEN]
fleet decisions topic Q1189 billing
fleet decisions lc --topic billing             # ll, lc and lr filter by topic
fleet decisions lc --by topic                  # lc groups by topic instead of by subject
```

A weekday means the next one after today, never today: `mon 9am` said on a Monday, even before 09:00, is a week later (for today, say `9am`). A snooze of a snoozed call moves its time. The pages' buttons are `Snooze 1d` and `Snooze until...`, which takes the same words, and their `+N snoozed` lists the snoozed calls, each with `Bring back` (#1069); the lc pane's key is `Z`. A call's topic is one word (letters, digits, `. _ / # -`): the asker sets it with `decision_open {topic}`, DECIDE or the human sets or changes it, and when it is unset the lists infer it from the subject's repo, then the asker lane's repo, then the asker's name. A topic change never voids a pick the human is typing.
- Lanes can table, resume and drop their own work. The human and ROUTE can also use `--owner LANE` to assign work to a recipient. The fleet stores the reason, note, next step and file paths in its local state.
- The background watcher checks tabled items while the fleet is running. It checks overdue entries on restart and writes one inbox message per return. A parked, stopped, held or absent work owner gets the message in `peer_inbox` when it next opens. ROUTE also gets one notice that the work is due and can decide how to route it. Returning an item leaves lane lifecycle and approval decisions with their owners.

### Snooze a draft

A draft of a message can be put away the same way, with the same times and the same one day default (#1054).

```sh
snooze draft 3 [WHEN]          # in DECIDE: the draft whose card shows number 3 (its id works too)
unsnooze draft 3               # back now
fleet outbox snooze ID [WHEN]  # the same from your shell
fleet outbox unsnooze ID
fleet outbox backups           # copies of the outbox lists; fleet outbox restore COPY shows what one brings back
```

- `snooze 3` always means call 3, also when a draft has the number 3.
- A snoozed draft leaves the draft list, DECIDE's `Drafts:` line, the info pane and the Fleet UI. Each shows how many are snoozed. `fleet outbox ll --json` still has the row, with `snoozedUntil`.
- It comes back on time with one line to DECIDE, also after the computer slept or the fleet was down. The line says whether new messages came in the chat meanwhile, when the kit can read that chat. With the fleet down the line comes at the next `fleet tick`.
- A second snooze moves the time.
- A text added or joined to a snoozed draft waits with it, and `fleet outbox status` says when texts wait to be combined. A snoozed draft that is joined into one that is not snoozed is back in the list with it.
- Snoozing approves nothing. An approval that was not used yet is void, and the old card no longer counts: the draft needs a new card and a new `send N`. A draft whose send already began can't be snoozed.
- In the info pane's outbox view the key is `Z`, in the Fleet UI the button `Snooze 1d` on the open draft. Both snooze for one day.

## LEARN page

`fleet learn serve` is the web front end on the LEARN desk (phase 7): proof per origin, never blended ("fleet: 2 of 3
learned", "outside: 0 of 2"), score history per topic (one point per day with reviews: passes over reviews, as a
sparkline per topic and origin), the heard-only rows that are never taught as decided, the last 20 reviews, and the
same quiz as `fleet learn quiz`. It reads `fleet_learn.snapshot()` and `reviews()`, and answers through
`fleet_learn.review()`, the verb the terminal quiz calls, so an answer in the page and one in the TUI end in the same
state (tested: reviews, card schedules, `proof.json` and the snapshot compared, with a control that must differ).

    fleet learn serve --open      # the hub's LEARN tab, http://127.0.0.1:7343/learn/?t=<token> (see Fleet UI hub)

- **Lesson**: the first topic waiting, terms (with a part-of map) then rows in context, each with its quote and
  source; "Seen" records it (POST `/api/seen`, token and the human only) and its cards join the quiz.
- **Quiz**: due cards in the TUI's order. Recall: type from memory, Reveal shows the source quote, then rate
  again / hard / good / easy. Choice: click one of four. Source check: paste the line; it must be a verbatim substring
  of the quote. Only due cards take an answer, so a double click or a second tab is a 409 and writes nothing.
  The page never sees a card's answer before it is graded (recall reveals only after the attempt).
- **Security**: as the DECISIONS UI. Loopback bind only (127.0.0.1, ::1 or localhost), a random token per launch
  (`?t=` for page loads, the `X-Fleet-Token` header for every POST), Host and Origin checks, text rendered with
  `textContent` only, the token kept out of the request log, the URL written to `$FLEET_STATE/learn-ui.url` (mode
  0600). Only the human takes quizzes: in a lane (`FLEET_NAME` or `FLEET_ROLE` set) or a side run, `serve` refuses (exit 4), since a lane
  answering cards would fake proof of learning.
- **Port**: `--port`, else `servePort` in `$FLEET_STATE/learn/learn.json`, else 7341.

## Fleet Desk (now the Fleet UI app)

Fleet Desk, the Mac app that put the desk pages in their own window, is retired: the Fleet UI app in `ui/src-tauri` (Tauri 2) does what it did (#124). The app bundles no client and forks none of the pages. It finds the hub (`fleet ui url --json`), starts it when it is not answering (`fleet ui serve`), and opens its one window on `<hub>/app/`. Its notifications and its Desks menu still run `fleet app` verbs, so every app action has a pane command (Q698: the UI is a superset of the pane, the pane keeps the full text for mosh).

```bash
fleet app build    # the same as fleet ui build: bun install, bun run build and the Tauri build in ui/; unsigned, never notarized or published
fleet app open     # opens the built app in the background (fleet ui also opens it, or the browser when it is not built)
```

The Cargo target dir is `~/.cache/fleet-ui/target` (`CARGO_TARGET_DIR` overrides it), outside the repo. A `Fleet Desk.app` left in `~/.cache/fleet-desk` from before is no longer used; delete it.

| In the app | In the pane |
| --- | --- |
| The window at start, View menu Fleet UI (Cmd-0) | `fleet ui` (the hub's `/app/` page in the browser) |
| View menu Tab 1 to Tab 9 (Cmd-1..9): the UI's own tab shortcuts, Cmd-R reload | the same keys in the browser |
| Desks menu (Cmd-Option-1 Decisions, which shows the main screen; Cmd-Option-5 Route; on a fleet that still runs LEARN or WATCH also Cmd-Option-2 Learn, Cmd-Option-3 Lesson, Cmd-Option-4 Watch) | `fleet app urls`, then `fleet decisions tui`, `fleet learn lessons` / `quiz`, `fleet learn lesson`, `fleet watch status`, `fleet ls` |
| Starts the hub when it is not answering | `fleet ui serve`, or `fleet app serve` (detached; log in `$FLEET_STATE/app-ui.log`) |
| A native notification per new DECIDE call and per topic with new lessons waiting | `fleet app notify` (`--dry-run` shows without recording) |
| (not in the app) | `fleet app tunnel [user@host]`: the phone tunnel |

On Windows and Linux the shortcuts are Ctrl instead of Cmd; the desks are on Ctrl-Alt on Linux and Ctrl-Shift on Windows, where Ctrl-Alt is AltGr and types characters (#983). Notifications are deduped in `$FLEET_STATE/app-notified.json`: calls key on the call id, lessons on each lesson id, so a restart never re-fires and a topic fires again only for a lesson not notified before. More than 4 new items in one poll (every 20 s) become one summary. `FLEET_UI_NOTIFY=0` turns the app's poll off. On macOS `FLEET_UI_BACKGROUND=1` with `open -g` opens the app without taking the focus. The app runs one copy at a time: opening it again brings the running window back, and opens the hub again if that is gone; with `FLEET_UI_BACKGROUND=1` it leaves the window as it is, and a copy with `FLEET_UI_HUB_URL` runs beside it (#1013). When `decisions-ui.json` sets `notifyCommand` and the hub is up, its DECIDE tab already notifies calls, so the app stays quiet on calls. macOS asks once to allow Fleet UI notifications; until you allow them, banners are dropped (the calls and lessons stay on their pages and in the pane), and the running app needs one relaunch after you click Allow before banners show. Every `fleet app` verb is the human's (any `FLEET_ROLE` is refused: the URLs carry the page tokens). Port: `$FLEET_STATE/app.json` `{"ports": {"ui": N}}`, else 7343. The Desks menu is the desk list `fleet app urls` prints, so a new desk needs no app rebuild. The app finds the kit through `FLEET_KIT_ROOT`, else the checkout it was built from, and drops `FLEET_ROLE` when it runs `fleet ui` or `fleet app`. `FLEET_UI_HUB_URL` (a hub URL with its token, such as a tunnel's end) makes it open that hub and start none. When the hub says its page is not built, the app runs `fleet ui build --client` (the page only) once. On Windows the app looks for the fleet inside WSL; that path is unproven until a real Windows 11 PC with WSL 2 runs it (docs/ui/windows.md, #922).

**From the phone.** The hub binds 127.0.0.1 only, and that stays. Forward the same port number over ssh (the hub checks the Host header against `127.0.0.1:<its port>`, so another local port gets 403), bound to 127.0.0.1 on the phone too:

```bash
ssh -N -L 127.0.0.1:7343:127.0.0.1:7343 <user>@<overlay-ip>
```

`fleet app tunnel <user>@<overlay-ip>` prints that line with the real port, then the tab URLs (token included) to open in the phone browser. The token changes when the hub restarts. The ssh setup is the one in Remote attach below.

## Fleet to fleet: joining a relay (`fleet relay join`)

Two fleets on different hosts talk through a relay both reach outbound: `peer_send to="ROUTE@bravo"` from fleet `alpha` lands in bravo's ROUTE inbox, and alpha gets a `RELAY-ACK` back. A `delivered` receipt (`RELAY-ACK` or `RELAY-FILE-ACK`) is recorded quietly: `peer_inbox` shows it, but it rings no doorbell and wakes no one; `queued`, `refused` and `failed` ones still wake the sender (#920). `fleet relay send bravo "text"` does the same from a shell: with no lane named, ROUTE is the door; `fleet relay send builder@bravo "text"` reaches lane `builder`. Messages are sealed per fleet pair, so the relay only stores ciphertext. Someone on the team runs the relay once (`deploy/relay/cloudflare/DEPLOY.md`, or `lib/fleet_relay_server.py` behind TLS) and keeps its admin token file. A fleet can change its name on the relay without a new token: for a grace period (7 days by default) mail sent to the old name still reaches it (DEPLOY.md, "Rename a fleet"; #722). Everyone else needs two things from that person: the relay URL, and the public key of each fleet they will talk to.

To join, run this on your fleet's host (`alpha`, `bravo` and the URL are placeholders):

```bash
fleet relay join --name alpha --endpoint https://relay.example.net \
  --peer bravo=<bravo's public key>:ROUTE,DECIDE --start
```

Behind a TLS-intercepting proxy on Python 3.13 or newer, the relay's HTTPS can fail with `certificate verify failed: CA cert does not include key usage extension`: 3.13 checks certificates strictly by default and the proxy's root CA is slightly malformed. Add `--trust-ca-file <proxy root CA.pem>` (one certificate) to `join` or `init`; it is saved as `relay.trust_ca_file` in relay.json. Every relay call still tries the normal strict check first, and only a certificate failure retries on a context that trusts that one CA with the strict check relaxed; the hostname, expiry and chain are still checked, and a cert from any other CA still fails (#356).

It prints one `STEP` line per step and is safe to run again with the same flags:

1. **tools**: checks for `cloudflared` and `wrangler` and installs a missing one (`brew install cloudflared`, `bun add -g wrangler@<pinned>`, or `npm install -g`). A fleet that only joins doesn't need them; the relay's owner does. `--no-tools` skips this.
2. **Cloudflare sign-ins** (only with `--cloudflare`, for whoever deploys or runs the relay): a missing `wrangler` or `cloudflared` login is handed to the AUTH desk with `fleet auth ask`. Join never opens a browser or logs in itself, and it runs both tools with any `CLOUDFLARE_*` credentials removed from the environment.
3. **init**: makes this fleet's key and relay token (0600, under `$FLEET_STATE/relay/secrets/`) and `$FLEET_STATE/relay.json`, or reuses them on a rerun. It refuses a relay.json set up for another fleet name or relay.
4. **peers**: adds each `--peer FLEET=PUB[:LANE,LANE]` (the local lanes that fleet may reach, exactly; with no lanes listed, every desk plus every roster lane). A `peers` in relay.json that is not an object (`[]`, null) counts as empty, as `fleet relay status` reads it, and is replaced. A rerun replaces a peer's key and lanes but keeps its `files` setting (below).
5. **registered**: asks the relay whether this fleet is admitted. If not, it writes `$FLEET_STATE/relay/join-request.txt`, a ready `fleet relay admit ...` line holding your public key and the token's SHA-256 (never the token). Send that line to the relay admin; once they run it, run join again. If you are the admin, pass `--admin-token-file` and it admits you on the spot.
6. **start**: with `--start`, starts the relay agent once admitted (`fleet relay status`, `ls`, `stop`). `--wait S` sets its long-poll seconds, as `fleet relay start --wait` (0 to 25, default 25, the relay's cap); a value out of that range is refused before any step runs.

The output ends with `OK joined alpha on <url>`, or `JOIN INCOMPLETE: N to do (...)` naming what is left. It also prints `pub=`: give it to the fleets you talk to, so they can add you with `--peer alpha=<pub>`. The agent is a side run, so it stops at its 12 h bound; messages wait at the relay (7 days by default) until the next `fleet tick` restarts it (#339), or `fleet relay start` or another `join --start` brings it back.

## Fleet to fleet: more than one relay (`--relay`)

A fleet can be on several relays at once, for example one with the company's fleets and one with your own (#888). The first relay is `$FLEET_STATE/relay.json`, as always, and is called `default`. Each further one gets a label you choose:

```bash
fleet relay join --relay home --name annex --endpoint https://relay2.example.net --peer bravo=<bravo's pub> --start
```

It gets everything of its own under `$FLEET_STATE/relays/home/`: `relay.json` (name, endpoint, peers, allow lists, types), key, token, queue, received files and relay agent. The fleet may use another name there, as above. The first `relay.json` is not touched.

A new peer on a further relay starts closed: it reaches only the lanes you name (`--peer bravo=PUB:LANE,LANE`; with none named, no lane at all) and can't send you files. `join` prints the two commands that open it: `fleet relay peer bravo --relay home --allow LANE,LANE` and `fleet relay peer bravo --relay home --files on`. The first relay keeps its default (every desk and roster lane, files on), and a peer already in a `relay.json` keeps what it has, also on a `join` rerun. `fleet relay status` shows a line per peer: `peer bravo: files=off allow=DECIDE`.

- **Addresses:** `ROUTE@bravo` goes to the one relay where `bravo` is a peer. The same name on two relays means two different fleets, so `ROUTE@bravo` is then refused and the message shows how to name one: `ROUTE@bravo:home`, or `ROUTE@bravo:default` for the first relay. This works wherever a `LANE@FLEET` or a peer is typed (`peer_send`, `fleet relay send`, `send-file`, `peer`). Once there is more than one relay, every sender shows with its relay (`ROUTE@bravo:home`, `ROUTE@alpha:default`), so you can answer the address you see. A message that came in before you joined the second relay still shows the plain name.
- **Nothing crosses:** a relay, and the fleets on it, never get a peer name, message, file, account claim, token or endpoint of another relay. The label is only for this box and is never sent. `send-file` refuses a file that came in on another relay: the received file itself by any path, symlinked folder or hard link, and a byte-for-byte copy while its hash is still on record there. This includes identical files created independently, even empty ones. The receiver remembers custom drop folders in `relay/drop-roots.json` so a different shell or a later setting still checks them. It does not catch content that was changed, packed into an archive or retyped, nor text pasted into a message, so what you pass on by hand is still yours to judge. When the other relay's records can't be read, no file goes out until they can. Fleets on one relay can't reach fleets on the other through yours, and nothing is forwarded between them.
- **Commands:** `fleet relay start`, `stop`, `restart`, `tick`, `status`, `ls`, `check` and `type` (to show it) cover every relay; `--relay LABEL` picks one, and `--relay default` the first. `start` exits 0 when the agent is already running and healthy (say, the schedule's tick started it first), and non-zero with the reason when the one that is there is not. `init`, `join` and, with one relay, every other command mean the first relay unless you name another. `rename`, `pub`, `admit` and `revoke` must name the relay when there are several. `fleet tick`, the `tick-hooks` job and a desk restart cover every relay's agent.
- **Apart when one fails:** each relay has its own agent process. A relay that is down, a broken `relay.json` of a further relay, or an agent you stop, leaves the others working. The one exception: while a relay's records of received files can't be read, `send-file` on the others refuses.
- **Refused:** a further relay that shares a token, key, endpoint or files folder with another relay. The first relay doesn't stop for that, unless its own `token_file` or `key_file` is a file in a further relay's folder. Two further relays that share something both stop until one is changed, so no token reaches the wrong relay.
- **Account claims** (below) go to a peer on a further relay only when its entry there says `"account_claims": true`. In settings that name a fleet (`[calendar_forward]` `primary` and `ingest_fleets`), write `bravo:home` for a peer on a further relay; a bare name is a peer on the first one, and is refused when a further relay knows that name too (write `bravo:default` or `bravo:home`). Write the relay there from the start: a peer can rename itself to a name you left bare, and the calendar forward then stops until you name the relay. `$FLEET_RELAY_CONFIG` and `$FLEET_RELAY_DROP` apply to the first relay only.
- **Leaving one:** `fleet relay stop --relay home`, then move `$FLEET_STATE/relays/home/` away. Move the whole folder, not only its `relay.json`: the kit guards the token and key of joined relays only. Do the stop before going back to a kit older than this one too: an older kit knows only the first relay.

## Fleet to fleet: sending files (`fleet relay send-file`)

A relay message holds at most 64 KiB. For anything bigger (a call transcript dir, a log bundle), send a file transfer:

```bash
fleet relay send-file worker-1@bravo ./call-0001 ./notes.md --wait 120
# QUEUED 3f2a... to worker-1@bravo: 4 files, 1048576 bytes, 32 chunks
# DELIVERED 3f2a...: 4 files, 1048576 bytes, sha256 9c1e04b2a7d3f6e1
```

- **What goes:** every file named, and every file under a named directory, with the directory's own name kept as the prefix (`call-0001/transcript.md`), all as one transfer. Symlinks are refused, and so are names the receiver would refuse (`..`, a part that starts with `.`, control characters).
- **To whom:** `LANE@FLEET`, or a bare `FLEET` for that fleet's ROUTE (its door, as with `fleet relay send`).
- **Who sends:** `--from LANE`, default `$FLEET_NAME`. The relay agent (`fleet relay start`) carries it; with no agent running the transfer waits in `$FLEET_STATE/relay/sending/` until one starts.
- **`--wait S`:** wait up to S seconds for the far fleet's answer. Exit 0 `DELIVERED` (or queued, with no `--wait`), 1 `FAILED` or refused, 2 usage, 3 `WAITING` (still in flight; the agent keeps going and the answer lands in the sender's inbox as `RELAY-FILE-ACK <id> delivered|failed`).
- **Where it lands:** on the far fleet, `$FLEET_STATE/relay/files/<from fleet>/<transfer id>/` (or `self.files_dir` in its relay.json, or `$FLEET_RELAY_DROP`), with a `.relay-manifest.json` beside the files and one line per transfer in `index.jsonl` there. The target lane gets `RELAY-FILE <id> from <lane>@<fleet>: N files, B bytes, sha256 <prefix> in <path>`, reopening it if parked.
- **Never partial:** chunks wait in `relay/incoming/` until all of them are in and the whole-transfer and per-file SHA-256s match; then the dir appears in one rename. A lost chunk is asked for again after `FLEET_RELAY_FILE_NACK_S` (60 s) of quiet; a lost manifest or a silent receiver means the sender resends after `FLEET_RELAY_FILE_RETRY_S` (300 s); after `FLEET_RELAY_FILE_ROUNDS` (6) resend rounds with no progress between them the transfer fails, and a partial with no progress for `FLEET_RELAY_FILE_EXPIRE_S` (6 h) is dropped.
- **Big transfers:** memory stays flat at any size: the sender copies the files into its spool and reads each chunk back from disk, and the receiver streams the chunks into the staged files, removing each as it goes, so a transfer needs its size on disk about twice on each side, never in memory. The receiver reports its count (`file-progress`) every 256 chunks, and the sender keeps at most `FLEET_RELAY_FILE_WINDOW` (1024 chunks, 32 MiB) past the last report, so the relay never holds much of one transfer. At 64 chunks per pump round a 4 GiB transfer is about 2,000 rounds, so plan on minutes to hours, not seconds.
- **Who may drop files on you:** any peer in relay.json, only to the lanes in its `allow` list, up to `FLEET_RELAY_FILE_MAX` (4 GiB) per transfer and 8 transfers in flight per peer. To refuse one peer's transfers, run `fleet relay peer bravo --files off` (`--files on` undoes it; `fleet relay peer bravo` shows the setting and its allowed lanes). It sets `"files": false` on that peer in relay.json and changes nothing else, calls no relay, and a later `join --peer` rerun keeps it (#362). A running agent picks the change up on its next round, with no restart; so does a hand edit of relay.json (#589). A file from a peer whose files are off is refused with `turn it on there with: fleet relay peer FLEET --files on`. A peer on an older kit refuses the transfer, and the sender reports `FAILED`.
- **Who may give a peer more reach** (#1138): only ROUTE or the human (no `FLEET_ROLE`). Every other role is refused on each command that does it, with a line that says to ask ROUTE.
- **Which lanes a peer may reach** (#519): `fleet relay peer bravo` shows its `allow` list. `fleet relay peer bravo --allow worker-1,DECIDE` adds lanes (a name already there is kept once), `--disallow worker-1` drops them (every name must be on the list; dropping the last leaves an empty list, so the peer reaches no lane, and the command says so), and `--allow-default` removes the list, back to the default: every desk plus every roster lane, read live. A peer still on the default list refuses `--allow`, since an explicit list would narrow it to the names given; give it a list with `fleet relay join --peer bravo=PUB:LANE,LANE` first. Names are checked as lane names, an unknown peer is refused, and every refusal leaves relay.json byte-identical. A change is written to a temp file (mode 600), loaded as relay.json to check it, then moved into place; every relay.json writer (`init`, `join`, `peer`, `type`, `rename`) takes the same lock, so two edits at once never lose one. Nothing else in the file changes and no relay is called. A `join --peer bravo=PUB` rerun with no lane list keeps the list; one with a lane list replaces it. The running agent takes it on its next round, with no restart (#589). Only ROUTE or the human (no `FLEET_ROLE`) may change it.
- **Taking a peer away:** `fleet relay peer bravo --remove` (with `--relay LABEL` when there are several relays) drops its key, lanes, settings, older names and account claims, and what is still queued for it; the sender of each queued message or file is told it did not go. It asks nothing. Anything bravo sends later is dropped. The files it sent, inbox lines and message history stay. If it stops half way, run it again. bravo is still on the relay itself until the relay's admin runs the `fleet relay revoke bravo` line the command prints, and that ends its access for every fleet there. Adding it again needs its key again: `fleet relay join --peer bravo=PUB:LANE,LANE`. Only ROUTE or the human may run it.
- **`fleet relay restart`** (#519) stops the running agent, waits for it to exit (up to `FLEET_RELAY_STOP_WAIT_S`, 30 s), then starts it again with the same bound, parent and long-poll wait (`--wait S` to change it): `OK restarted the relay agent (S12 -> S13 pid=4242)`. `--dry-run` prints what it would stop and start and changes nothing. It checks relay.json and the token file before it stops anything, refuses while the agent is not running (a `fleet relay stop` hold stays), and starts nothing when the old agent does not exit in time. relay.json edits need no restart; this is for a `self` or `relay` setting, or a stuck agent. ROUTE or the human only.

### Renaming your fleet (`fleet relay rename`)

`fleet relay rename alpha delta` renames fleet `alpha` to `delta` everywhere it is known (#722). With no `--apply` it is a dry run: it prints each step and changes nothing. A sample, with `alpha`, `bravo`, `charlie` and `delta` as placeholders:

```text
DRY RUN fleet relay rename alpha delta: nothing is changed; run again with --apply
  1 todo stop the relay agent (side S7) while the name changes
  2 todo relay https://relay.example.net: POST /v1/rename {"new": "delta"} with this fleet's own token
  3 todo relay.json: self.name alpha -> delta; self.previous_names += alpha until the relay drops the alias
  4 todo notice to peer bravo: sealed rename alpha -> delta; its agent re-keys peers.alpha as delta keeping allow, files and account_claims
  4 todo notice to peer charlie: sealed rename alpha -> delta; its agent re-keys peers.alpha as delta keeping allow, files and account_claims
  5 todo start the relay agent as delta
```

- **`--apply`** goes in that order and writes a journal (`$FLEET_STATE/relay/rename.json`) after each step, so a run that stops part way (relay unreachable, a crash) can simply be run again; relay.json changes only after the relay has renamed the fleet. With `--grace 0` the old name is gone at once: a peer that sends to it before the notice re-keys it gets a refusal, and its next message waits out the usual sequence gap (`FLEET_RELAY_GAP_S`, 600 s) at the renamed fleet. A rename the relay refuses (name taken, bad name, relay too old) undoes itself: no journal is left, and an agent it stopped is started again under the old name. While a rename is half done, `fleet relay start` and `fleet tick` refuse to start the agent under a name the relay no longer has. `--grace S` asks the relay to keep the old name as an alias for S seconds (default: the relay's maximum, 7 days). A relay too old to rename answers 404, and the command says so.
- **During the grace** mail a peer sends to `alpha` still arrives, and the renamed fleet accepts it. Each peer's agent takes the rename notice, checks it was sealed with `alpha`'s own key, re-keys `peers.alpha` as `peers.delta` with every setting kept (`allow`, `files`, `account_claims`, so account-claim exclusions carry over), moves its per-peer state, records `renamed_peers.alpha` so `cx@alpha` still resolves to `cx@delta`, and leaves a `RELAY-RENAME` line in its ROUTE inbox. A notice that names any fleet but its sender is refused. Mail sealed as `delta` that reaches a peer before the notice waits (`relay/held-rename/`) and is delivered once the notice comes.
- **An offline peer** gets the notice from the relay on its next connect. A peer on an older kit drops the notice; its operator re-keys by hand with `fleet relay peer alpha --renamed-to delta`, which keeps every setting the same way.
- **`fleet relay status`** shows a pending rename and what is left, the peers that have re-keyed (`peers re-keyed 1/2 (waiting: charlie)`), the old name while its alias lasts, and peers that renamed themselves.

## Fleet to fleet: personal or company (`fleet relay type`)

Each fleet records whether it is a personal fleet or a company fleet, for itself and for each peer (#577). Company fleets can hold work data that a personal fleet should not take in unmarked, or take at all without its human's say. The kit holds only the mechanism; each box sets its own values.

```bash
fleet relay type                      # fleet alpha: type=company (unset)
fleet relay type personal             # record this fleet as personal (relay.json self.type)
fleet relay peer bravo --type company # record a peer (relay.json peers.bravo.type)
fleet relay peer bravo                # peer bravo: files=on allow=... type=company auto_forward=off
```

- **Unset counts as company**, the stricter one, and shows as `company (unset)`, so a fleet nobody has marked is never treated as personal.
- **Where it shows:** `fleet relay type`, `fleet relay peer FLEET`, `fleet relay status` (`fleet alpha (personal) via ..., peers: bravo (company)`) and `fleet relay check` (a `types:` line after the OK line).
- **The tag (Q854, Q1101):** a personal fleet puts `[company fleet] ` in front of each relayed message and each `RELAY-FILE` notice from a peer that is company or unset (acks are not tagged), so the reader sees where it came from before acting on it. Ordinary messages and files still pass both ways with no warning: a company box's daily report, a scrubbed bug report or a feature ask reaches a personal box tagged, and anything it asks for still needs the human's yes in DECIDE, as for every relay message.
- **No automatic forwarding from company to personal unless that box turns it on (Q1101):** a personal fleet refuses what a company or unset peer sends with no lane writing it: live call transcripts (`LIVE-INTAKE`) and mail or chat items (`INBOX-INTAKE`) from account routing (#495), and the calendar forward (#651: a `cal-events.jsonl` transfer and its `CAL-EVENT` notice). The sender gets a refused ack (`personal fleet bravo takes no automatic forwarding from company fleet alpha; its human can turn it on with: fleet relay peer alpha --auto-forward on, or only its calendar with: --auto-forward calendar`) and loses nothing: routed mail and chat wait and are tried again (`fleet inbox routing status` names the reason), the calendar forward holds for 10 minutes, doubling up to an hour, instead of resending every run (`fleet inbox calendar forward status` shows `REFUSED by primary ...` with the reason, and `held until ...`), and a personal fleet doesn't advertise live intake to that peer, so a company box doesn't start sending transcripts. Only the receiving box's own relay.json can turn it on, one peer at a time:

  ```bash
  fleet relay peer alpha --auto-forward on   # this personal fleet takes alpha's routed calls, mail, chat and calendar
  fleet relay peer alpha --auto-forward calendar  # its calendar forward and nothing else (#993)
  fleet relay peer alpha --auto-forward off  # back to the default: refused
  ```

  `calendar` takes one kind of transfer: a single file named `cal-events.jsonl` to INBOX whose every line passes the kit's calendar record check on this box, plus its `CAL-EVENT` notice in the exact form the kit writes. INBOX doesn't have to be on that peer's allow list. Everything else is treated as with `off`: live calls, mail, chat, a `cal-events.jsonl` with anything else in it or beside it, and plain messages to INBOX. What passes is judged from the bytes this box received, never from what the sender says. It needs v1.0.39 or later on this box; the sender can be older. An older kit on this box ignores the setting and refuses the calendar too.

  Personal to company (a personal box routing a work call to the work box) is never gated, nor is anything between two personal or two company fleets. The rule needs this box marked `personal`: an unmarked fleet counts as company and refuses nothing.
- **What the commands change:** `type` and `peer` write only the keys they set in relay.json and call no relay. A `join --peer` rerun keeps a peer's `type` and its auto-forward setting. A type other than `personal` or `company` is refused, and a relay.json that holds one fails `fleet relay check`. An auto-forward value the kit doesn't know reads as off, and `fleet relay check` and `fleet relay peer FLEET` say so in a `NOTE` line. A running agent takes the new values on its next pump, with no restart.

## Fleet to fleet: who owns an account (`fleet relay account-owner`)

Fleets on one relay can tell each other which accounts (email, phone, Teams) each of them looks after (#448). List this fleet's accounts in `$FLEET_STATE/accounts.json`, a regular file you own with mode 0600. Keep it out of source control.

```bash
cat "$FLEET_STATE/accounts.json"
# {"accounts": ["person@example.com", "+15555550100"]}
printf '%s' person@example.com | fleet relay account-owner
# {"status": "local", "owner": "alpha"}
```

- **What you can list:** email addresses (case doesn't matter), phone numbers in E.164 form, and `teams:<tenant-uuid>/<user-uuid>`. List every form a source can report: `person+tag@example.com` and `person@example.com` are two different accounts. A bad file is reported by JSON line or entry number.
- **The lookup** reads one account from stdin, so it never shows up in a process list, and prints one JSON line. `status` is `local`, `owner` (another fleet), `conflict` (more than one fleet claims it), `incomplete` (a peer's claims are missing or too old), `unknown` or `unreadable`. It works without a relay for your own accounts. Account routing (next section) reads it to decide which fleet gets a call, an email or a chat. Nothing else uses it.
- **Turning it on:** the settings file turns the exchange on. A fleet with no accounts of its own sets `self.account_claims: true` in `relay.json`. Every configured peer then takes part, unless you set `peers.<fleet>.account_claims: false`.
- **What a peer learns:** fingerprints made with a key only the two of you share, never the plain list. A peer can still test a guess against them, so leave out fleets you don't trust.
- **Leaving a peer out sticks:** the kit remembers it by fleet name and by key, through a rename or a remove and re-add. Set `true` to let the peer back in. It applies without restarting the agent, and so does a new peer or a changed peer key: the agent rereads relay.json when it changes (#589). After you edit `relay.json` by hand, run `fleet relay check` and look for a `WARN` about account claim exclusions. A transfer already sent can still arrive.
- **Taking claims back:** write `{"accounts": []}`. Deleting the file instead gives `unreadable` and pauses the exchange.
- Claims renew about once a minute and expire after ten minutes, so a fleet that goes quiet drops out of the answer.

## Fleet to fleet: calls, mail and chat go to the fleet that owns the account (#495)

When several fleets on one relay read accounts, account routing sends a live call, an email or a chat to the fleet that lists the account it came in on (see the section above), so only that fleet's INBOX shows it. **It ships switched off.** To turn it on, write `{"enabled": true}` to `$FLEET_STATE/account-routing.json` on each fleet. To turn it off, remove the file: new items stay where they were read, and what already waits for another fleet is kept, reported to DECIDE and can be taken back with `keep-here` (below). Nothing is routed while relay.json names no other fleet.

The account comes from the source: an `account` field on each item an exporter prints (see `docs/inbox.example.toml`), and `meta.account` on the first line of a live transcript. Each fleet lists its own accounts as before, and an owner's list needs the `teams:<tenant uuid>/<user uuid>` form for Teams calls and chats, not only the email address. If the owner is not known (no fleet lists the account, two fleets list it, a peer has not answered, or the source gives no account), the item stays on the fleet that read it and DECIDE gets one question per account or source. An incomplete answer is looked up again for up to 90 seconds first. Text messages never move: a source with `text`, `sms`, `imessage`, `rcs` or `message` as a part of its name (`texts`, `my-sms`, `imessages2`) always stays on the fleet that reads it, and nobody is asked. `message` beside `chat`, `slack` or `teams` (`teams-messages`) is that chat and is routed. Only the name counts, so give a source of texts such a name.

For mail and chat, add `INBOX-INTAKE` to the sending peer's `allow` in the receiving fleet's relay.json, and leave `files` on for that peer. For calls, add `LIVE-INTAKE` the same way. Both are reserved lane names: no lane can have them, and a message or file sent to one by hand is refused. Calls are routed only when `"inbox": true` is set in `live-nudge.json` (and `"inboxLocal"` is not `false`) and the live switch is on in inbox.toml (`[switches] live = true`). Mail and chat follow their own switches there. On 0.x, LISTEN's Monitor has to run with `--agent --format jsonl` so that the call can be told from its lines; restart it once after you turn routing on. On 1.0 there is no LISTEN: INBOX follows a call with `fleet watch live-nudge follow`.

- `fleet inbox routing status [--json]` shows the switch, whether calls and mail and chat are really routed, the accounts DECIDE was asked about, what waits for which fleet, and any problem with the stored state. It prints no message text.
  It also shows the owner map, in counts: how many accounts this fleet lists, whether claims are shared, and for each peer whether its claims are `fresh`, `stale`, `missing`, `excluded` or `off` (with how many accounts it claims), and whether calls (`LIVE-INTAKE`) and mail and chat (`INBOX-INTAKE`) from it are allowed here. A last line says how many of the newest live transcripts name their account: a call without `meta.account` (whosaid 1.61.0 or later writes it) always stays here. While routing is off it prints the path to write to turn it on. A fleet that shows `account routing: off`, no account rows and `claims missing` for a peer has not turned routing on and has not received that peer's claims yet: check the switch, `accounts.json` on both fleets and `account_claims` in relay.json. It never prints an account.
- `fleet inbox routing keep-here FLEET` stops waiting for that fleet and gives what waits to this fleet's INBOX at its next poll. Only the human's shell and DECIDE can run it.
- DECIDE gets `ACCOUNT-ROUTE waiting FLEET ...` when a fleet has taken nothing for 2 minutes, and `ACCOUNT-ROUTE arrived FLEET` when it has everything. ROUTE hears once about a broken routing state.
- What is routed to you shows in `fleet inbox poll` as `relay-mail` or `relay-chat`, through your own switch and filters, once.
- Known limit: the reading fleet's own conversation filter runs first. Mail and chat from a conversation that fleet does not accept (or mutes with `watch = "all"`) are left out there, as always, and so are never routed, even when another fleet owns the account. Accept the conversation on the reading fleet too, or read that account only on its owner. Calls have no such filter and are always routed.

Order for a first rollout: update every fleet (either order is safe: a fleet that can't take an item yet refuses it and the sender keeps it), then set each fleet's account list and `account_claims`, the `allow` lanes, the exporters' `account` and the live and inbox switches, then write `account-routing.json` on the fleets that own accounts first and after that on the fleets that read. A fleet whose own switch is still off refuses routed mail and chat, so a sender that is switched on first only gets a waiting line in DECIDE after 2 minutes.

## Side runs

A lane starts codex, agy, gemini or any other CLI outside the fleet's panes with `fleet side run`, which launches it
detached and registers it as the lane's child in one step (contract: `INTERFACES.md`, "Side runs"):

```bash
fleet side run --host codex --model gpt-x --bound 30m -- codex exec "fix the flaky test"
# S3 pid=4821 log=$FLEET_STATE/sides/S3/log result=$FLEET_STATE/sides/S3/result.json
fleet side ls          # S3 running ... then done/failed with exit and tokens
```

A run paused with SIGSTOP stays `running`, and its bound still counts; its exit is recorded when it really ends (#382).

## New computer

One command takes a fresh Mac, for you or for someone new to the fleet, to a working fleet: tools, Claude Code, the kit and its plugin, your own name and GitHub user, an empty fleet state, and a doctor check at the end. It runs everything that needs no root and writes the root steps to a script for you to run yourself:

```bash
curl -fsSL https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/bootstrap.sh | bash
curl -fsSL https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/bootstrap.sh | bash -s -- --dry-run   # print every step, change nothing
```

### Setting up a new person

On a brand-new Mac:

1. Install Homebrew first. It asks for the person's password itself, and it brings the Command Line Tools (`git`, `python3`); bootstrap never runs sudo, so when `brew` is missing it prints this line and stops:
   ```bash
   /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
   ```
   Then follow Homebrew's "Next steps" (the `brew shellenv` line) and open a new terminal.
2. Run the curl line above. It asks two questions on the terminal, once: the person's name (what the fleet rules call them, "the human" if they skip it) and their GitHub user (for the PR sweep). To answer up front, or with no terminal:
   ```bash
   curl -fsSL .../bootstrap.sh | bash -s -- --human "Alex Lee" --github-user alexlee --yes
   ```
3. In a new terminal window, sign in to Claude Code once (`claude`), then start the desks: `fleet desks up --cli claude`. Bootstrap's last lines say so when Claude Code is not signed in yet: it skips the desks and exits 0 when nothing else needs fixing. Rerunning the same curl line works too: it changes nothing that is already set up, and finishes what a first run could not.

On a Mac where Homebrew belongs to another account (#1038), such as a second, standard user, skip step 1. Bootstrap finds that Homebrew in `/opt/homebrew` or `/usr/local`, even when it is not on PATH, uses its programs, and never installs into it:

- A missing node (22 or newer), bun or uv comes from the vendors' own archives pinned in `deps/darwin/toolchain.json`, each checked against its sha256, under `~/.local/lib/fleet-toolchain` with links in `~/.local/bin`. Claude Code comes from its own installer, and `--codex` from npm with `--prefix ~/.local`.
- When `tmux`, `mosh`, `jq`, `git` or `gh` is missing, bootstrap exits 3 before it writes anything and prints the `brew install` line for the account that owns Homebrew.
- Homebrew's bin dir goes last on PATH in `~/.zshenv`, so the person's own `~/.local/bin` wins.

On Ubuntu, or Ubuntu in WSL 2 on a Windows PC (#916), the same bootstrap runs with no Homebrew:

1. The root half first, once, as root. `install/linux-root.sh` installs the apt packages (`tmux mosh jq git curl unzip xz-utils python3 ca-certificates`, and `gh` from GitHub's own apt repo) and skips any that are already there:
   ```bash
   sudo bash ~/.local/share/tmux-agent-fleet-kit/install/linux-root.sh      # once the kit is cloned
   wsl.exe -u root -- bash -c 'curl -fsSL https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/linux-root.sh | bash'   # from Windows PowerShell
   ```
   Bootstrap never runs it, and never calls sudo or apt. When a package is missing, it prints these two lines and exits 3 before it writes anything.
2. Run the curl line as the person, not as root. node (22 or newer), bun and uv come from the vendors' own archives pinned in `deps/linux/toolchain.json`, for x64 and arm64. Each archive is checked against its sha256 before it is unpacked under `~/.local/lib/fleet-toolchain`, and the tools are linked into `~/.local/bin`. A node 22+, bun or uv already on PATH is kept. Claude Code comes from its own installer (`curl -fsSL https://claude.ai/install.sh | bash`, into `~/.local/bin`). `--codex` runs `npm install -g @openai/codex --prefix ~/.local`. OrbStack is macOS only, and no Docker is needed.
3. `~/.local/bin` goes on PATH through the same marked block, in `~/.profile` for bash (in `~/.bash_profile` if you have one, since bash reads only the first it finds), or in `~/.zshenv` for zsh.
4. In WSL, Windows programs on PATH (anything under `/mnt/c/...`, such as a Windows `claude` or `node`) never count as installed. The browser stays on Windows; cdp-toolkit finds it from WSL, and bootstrap writes no `CDP_BASE`. On Linux whosaid comes from its own pin (`deps/tools/whosaid-linux.json`), without `--whosaid-full`'s live-call install. After the tools step it builds the Fleet UI page with `fleet ui build --client` (no Tauri app on Linux), so the hub serves it at `/app/`; a kit whose `fleet ui build` has no `--client` skips it.
5. Windows: WSL 2 is the way in, with the one-line starter `irm https://sblattj.github.io/win | iex` in PowerShell. It is not yet proven on a real Windows 11 PC, so Windows is not a supported platform. There is no native Windows path: the fleet needs tmux. The starter runs the Ubuntu steps above from PowerShell, installs the Fleet UI app, checks the result and leaves a report on the Desktop (#917); [docs/ui/windows.md](docs/ui/windows.md) has the checklist a real PC still has to pass.

What it writes is the person's own: `~/.config/fleet/rules.env` with their name and `~/.local/state/fleet/sources.json` with their GitHub user. It never copies anything from another machine: the name is never taken from an inherited `FLEET_HUMAN`, no `roles.toml` is written (the kit defaults apply), and the PR sweep babysits no repo until they accept one (`fleet pr-loop repos suggest`). An existing `sources.json` or saved name is kept, never overwritten. Opt-ins: `--codex` (Codex CLI), `--orbstack` (OrbStack, for containers; never Docker), `--browser NAME` (the CDP browser the tools module sets up), `--whosaid-full` (whosaid's full install for live calls and transcription, several GB; by default only its MCP package from PyPI), `--no-tools`.

Bootstrap requires a working Python 3.9 or newer as `python3` on PATH before it installs anything (on macOS it checks for Homebrew first, which brings it). Piped from curl, it clones the kit's newest `vX.Y.Z` release tag (not `main`; `FLEET_KIT_REF` picks another) to `~/.local/share/tmux-agent-fleet-kit` (`FLEET_KIT_DIR` overrides it; an existing clone is reused, never pulled: `fleet update` moves it), then runs that clone's `bootstrap.sh`. Bootstrap starts at the end of the script, so a cut-off download runs nothing. From a checkout, `fleet bootstrap` runs the same steps with the same flags: `--dry-run`, `--verify`, `--yes`, `--human NAME`, `--github-user USER`, `--codex`, `--orbstack`, `--no-tools`, `--browser NAME`, `--whosaid-full`, `--no-desks`, `--cli C`, `--pubkey KEY|FILE`. It is idempotent and prints every step. The questions are read from `/dev/tty`, so they work under `curl | bash`; `--yes` or no terminal never asks.

**The no-sudo half**, in order:
1. You: the name and GitHub user, from the flags, else what was saved, else asked once.
2. `brew install` whichever of `tmux`, `mosh`, `jq`, `git`, `uv`, `bun`, `node` and `gh` are missing (a `node` older than 22 gets a warning). No Docker: if you want containers, use OrbStack (`--orbstack`).
3. Claude Code from its Homebrew cask (`brew install --cask claude-code`) when `claude` is missing; `--codex` and `--orbstack` add those casks.
4. Each agent CLI it finds (`claude`, `codex`, `opencode`, `kiro-cli`, `agy`) gets its `install/<cli>.sh --no-desks --human NAME`; for Claude Code that is the `fleet` plugin, the rules and the `fleet` links in `~/.local/bin`. A CLI with no installer (gemini) is listed and skipped.
5. The fleet state: `~/.local/state/fleet` (empty), and `sources.json` with one GitHub `prSweep` host for the user and no repos, when the file does not exist yet.
6. PATH: `~/.local/bin` on PATH, and Homebrew's bin dir on the non-interactive ssh PATH (what a phone's `ssh host cmd` and mosh's server start get). Each is one marked block in `~/.zshenv`:
   ```bash
   # >>> fleet bootstrap: ~/.local/bin on PATH (tmux-agent-fleet-kit) >>>
   export PATH="$HOME/.local/bin:$PATH"
   # <<< fleet bootstrap <<<
   # >>> fleet bootstrap: brew bin on the non-interactive ssh PATH (tmux-agent-fleet-kit) >>>
   export PATH="/opt/homebrew/bin:$PATH"
   # <<< fleet bootstrap <<<
   ```
   A second run finds the blocks and adds nothing. If `~/.zshenv` is a symlink, or looks managed by a dotfiles tool (chezmoi, yadm, stow, home-manager, nix-darwin, "managed by", "do not edit"), it prints the line for you to add and leaves the file alone. With a non-zsh login shell it prints the line too.
7. Tools: `install/tools.sh`, the public companion tools from their public releases (`FLEET_BOOTSTRAP_TOOLS` names another module, `--no-tools` skips it; `--browser` and `--whosaid-full` are handed to it). Without the module it warns and goes on.
8. With `--pubkey`, appends the phone's key to `~/.ssh/authorized_keys` (`fleet remote add-key`).
9. Brings the desks up once, the same way every installer ends: `fleet desks up --cli <first CLI found>` (`--no-desks` or `FLEET_NO_DESKS=1` skips it). When Claude Code is not signed in, it skips the desks and the last lines name the next step.
10. `fleet doctor install`, read-only, last (in a dry run too). Bootstrap exits 1 when the doctor, the tools module or an installer reports a problem; each finding names its fix. A missing Claude Code sign-in alone exits 0.

**The sudo half** never runs here, and a new person who only works at the Mac needs none of it: it is for phone access. Bootstrap writes `~/.local/state/fleet/bootstrap-root.sh` (`fleet remote root-script FILE`) and prints the line to run it:

```bash
! sudo bash ~/.local/state/fleet/bootstrap-root.sh
fleet bootstrap --verify
```

The script does what `fleet remote setup` does as root, in the same safe order: host keys if missing; the key-only sshd drop-in, checked with `sshd -t` and `sshd -T` and rolled back on failure, before sshd is switched on; Remote Login on (systemsetup, then launchctl); and the application-firewall allow for the resolved `mosh-server` binary, which is what lets mosh's UDP 60000-61000 in on macOS. On Linux it enables ssh with systemd and opens UDP 60000-61000 in ufw or firewalld when one is active. Rerun it after upgrading mosh.

`fleet bootstrap --verify` (same as `fleet remote verify`) checks the effect without privileges and exits non-zero on any failure: sshd listening, the drop-in present, a bare `ssh localhost tmux -V` with your own key (skipped when no `~/.ssh/id_*` key is in `authorized_keys`), `mosh-server` on the non-interactive ssh PATH, and on macOS the firewall allow.

**Blink Shell (iOS) host.** In Blink, `config` > Hosts > New:

`fleet remote attach-line --blink` prints the four fields to fill in, one per row, labeled as Blink's host screen labels them, with the same values the plain attach line uses (add `--read-only` for a read-only attach):

```text
SSH HostName: 192.0.2.10
SSH User: alice
MOSH Server: /opt/homebrew/bin/mosh-server
MOSH Command: env COLORTERM=truecolor /opt/homebrew/bin/tmux -L fleet attach -t fleet
```

| Section | Field | Value |
|---|---|---|
| | Alias | a short name, for example `fleet` |
| SSH | HostName | the host's ZeroTier or Tailscale IP (the `SSH HostName` row; `fleet remote status` prints it too) |
| SSH | Port | leave it at `22` |
| SSH | User | your login on the host (the `SSH User` row) |
| SSH | Key | a key generated in Blink (Keys > New); copy its public half to the host and run `fleet bootstrap --pubkey '<key>'` |
| MOSH | Server | the full `mosh-server` path (the `MOSH Server` row) |
| MOSH | Command | the tmux attach (the `MOSH Command` row): `env COLORTERM=truecolor`, then the full tmux path, since mosh runs it on the non-interactive ssh PATH, plus `-L fleet` on a fleet with its own socket. An older fleet still on the default socket gets no `-L` |

Then `mosh fleet` from Blink attaches straight to the fleet session. Without a MOSH Command, `mosh fleet` gives you a shell, and you attach with the command after the `--` in `fleet remote attach-line`, for example `env COLORTERM=truecolor tmux -L fleet attach -t fleet` (on an older fleet still on the default socket, `env COLORTERM=truecolor tmux attach -t fleet`).

**24-bit color on the phone** (#855). tmux picks color depth per attached client. mosh-server runs the attach command with `TERM=xterm-256color` and no `COLORTERM`, so without a hint tmux sent a mosh viewer the nearest of 256 colors for every 24-bit one (`#ff6400` arrived as palette 202). The attach command `fleet remote` prints (the plain line, `--blink`'s MOSH Command and the QR) now starts with `env COLORTERM=truecolor`, which tmux 3.6 and later read as the `RGB` feature for that client; mosh 1.4.0 carries 24-bit color end to end (both ends need 1.4.0; Blink bundles it), and Blink's terminal draws it. Measured through a scratch tmux 3.6b and local mosh 1.4.0: 0 24-bit escapes reached the terminal with the old line, 66 with the new one. A Blink host saved before this keeps its old MOSH Command: paste the new row from `fleet remote attach-line --blink`.

For tmux older than 3.6, or a viewer that attaches another way (plain ssh doesn't pass `COLORTERM` on; `TERM` is still xterm-256color), turn on roles.toml `tmux_rgb = "on"`: `fleet desks up` then appends `xterm-256color:RGB` to the fleet server's `terminal-features` once (a second run adds nothing), on a fleet tmux server of its own (`FLEET_TMUX_SOCKET`) only, since the option is server-wide. Clients that attach after it get 24-bit color; one attached before keeps its features until it reattaches. It is off by default because it reaches every xterm-256color client of the server, and a real terminal that says xterm-256color but can't draw 24-bit (an old Terminal.app, for example) would then show wrong colors instead of near ones. The kit marks its entry with `@fleet-rgb`; an `xterm-256color:RGB` entry you set yourself stays yours, and `tmux_rgb = "off"` with `fleet desks up` takes out only the kit's. With the key unset, `fleet desks up` makes no `terminal-features` call at all. `python3 lib/fleet_tmux_rgb.py status` shows what the server has. Images still never cross mosh: it drops every image escape.

With `window-size latest` (setup sets it), the window follows whichever device typed last, so the laptop can stay attached while you type on the phone. Tip: to keep a phone from resizing the window for everyone else, attach it with `tmux -L fleet attach -f ignore-size -t fleet` instead.

To drop every other device at once (issue #791), from the one you are on:

```bash
fleet detach-others --dry-run   # each client: tty, size, last activity, kind (local, ssh, mosh), remote addr; KEEP marks yours
fleet detach-others             # detach all but yours, one row in $FLEET_STATE/detach-others.jsonl
fleet detach-others --keep ttys003   # name the keeper by hand; --keep none detaches every client
fleet attach --only-me          # the same on attach (alias --detach-others); from a plain terminal it detaches all, then attaches
```

Yours is the client that typed last on the session of the pane you run it from, and only when your shell's tty is that pane's tty, so a `TMUX_PANE` carried in from another tmux server never picks one. With no keeper (run outside a fleet pane, or two clients typed in the same second) a real run detaches nothing and exits 2; pass `--keep`. It only runs `tmux detach-client`, never `-P` and never a kill, so the other device's shell stays and it can attach again. Lanes may only `--dry-run`.

## Remote attach (phone or tablet)

`fleet remote` lets you follow a run, answer DECIDE or read a lane from a phone or tablet (Blink Shell, Termius) over ssh + mosh on a private overlay network: ZeroTier, Tailscale, or any VPN that gives this host a private address. It never opens anything to the public internet itself.

```bash
fleet remote setup --pubkey ~/phone.pub --dry-run   # print every step, change nothing
fleet remote setup --pubkey ~/phone.pub             # idempotent; run it again after upgrading mosh
fleet remote status                                 # read-only checks
fleet remote qr [--read-only]                       # the attach command (and a QR code with qrencode installed)
fleet remote off [--keep-sshd]                      # remove the drop-in; sshd off unless it was on before setup
```

`setup`, in order:
1. Appends the key to `~/.ssh/authorized_keys` once (dir 700, file 600).
2. Generates the sshd host keys if missing (macOS has none until Remote Login has run once).
3. Writes the key-only drop-in `sshd_config.d/010-fleet-remote-keyonly.conf`, before sshd is switched on, so passwords are never open. It checks `sshd -t`, plus `sshd -T` for `passwordauthentication no`; if either fails, it rolls the drop-in back and leaves sshd alone.
4. Turns sshd on: macOS Remote Login, or systemd on Linux.
5. Allows the resolved `mosh-server` binary in the macOS application firewall. A package upgrade moves that path, so rerun setup afterwards.
6. Sets `window-size latest` on the fleet tmux server.

`fleet remote root-script FILE`, `verify`, `ssh-path [--check|--brew-bin]`, `add-key KEY` and `attach-line` are the pieces `fleet bootstrap` uses (see New computer); they never run sudo.

Root steps go through sudo, with an askpass dialog when there is no TTY. The overlay address comes from `tailscale ip -4`, then from a ZeroTier interface (`zt*`, `feth*`), then from an address in 100.64.0.0/10. `--ip` or `FLEET_REMOTE_IP` overrides it. When `mosh-server` is outside a non-login ssh PATH (for example Homebrew), the attach command adds `--server=<path>` and the full tmux path. The phone attach line is the last line `setup` prints.

**The non-interactive ssh PATH.** A phone's `ssh host cmd` (and mosh's server start) runs with sshd's default PATH, `/usr/bin:/bin:/usr/sbin:/sbin`, plus whatever the login shell's non-interactive startup adds (zsh reads `~/.zshenv`; `bash -c` reads nothing). Homebrew's bin dir (`/opt/homebrew/bin`, or `$(brew --prefix)/bin`) is not on it. `setup` and `status` check both tools there; when one is missing, `setup` prints the line to add yourself (it never edits shell files):

```bash
export PATH="/opt/homebrew/bin:$PATH"   # in ~/.zshenv (zsh), the directory `setup` printed
```

Check it from the phone (or any other machine) before the first attach; it prints the tmux version, and `command not found` means the PATH line is still missing:

```bash
ssh <user>@<overlay-ip> 'tmux -V'
```

**Never expose the tmux socket over raw TCP** (socat, ncat, port forwards). Anyone who reaches that port runs commands as you, with no authentication. Use ssh/mosh only.

Notes:
- sshd listens on every interface, not just the overlay. Key-only auth is the guard, and `status` says so.
- A sleeping host drops the session. Use `caffeinate -dims` (macOS) or `systemd-inhibit` (Linux).
- On Linux, `setup` leaves the host firewall alone. If one is on, allow UDP 60000-61000 on the overlay interface.
- The Linux sshd step is not covered by tests.

## Graphics in panes

`fleet show IMAGE [--text SUMMARY] [--hold] [--full]` puts a chart or a diagram in the pane it runs in, the best way every viewer can see it, and always prints one text line after it (SUMMARY, else the sidecar `IMAGE-without-extension.txt`, else `image: <file name>`). It needs [chafa](https://hpjansson.org/chafa/) (`brew install chafa`); without it you get the text line only. On stderr it says what the human saw: `fleet-show: mode=<kitty|iterm|symbols|text> (<why>)`.

| Viewer | What it sees |
|---|---|
| Ghostty or kitty, no tmux | the real image |
| Ghostty or kitty in tmux, passthrough on (the kit default) | the real image (Kitty unicode placeholders: text cells tmux moves and clips, so splits and window switches are fine) |
| Ghostty or kitty in tmux, passthrough off (`FLEET_DESK_PASSTHROUGH=0`, or set off by hand) | colored block art, plus a hint |
| any client attached over mosh (phone, tablet) | colored block art for everyone on that pane (mosh carries no images, and one pane shows one output) |
| other terminals (Terminal.app, iTerm2, xterm, ...) | colored block art |

`FLEET_GFX=auto|kitty|iterm|symbols|text` overrides the choice (default `auto`). A mosh viewer is found by walking each tmux client's parent processes for `mosh-server`, since its TERM says nothing.

**A viewer that attaches late** (#857). A real image goes out once, when `fleet show` draws it, so a Ghostty that attaches to the session afterwards sees an empty box where the image should be (measured: 0 upload bytes reach it). `--hold` keeps `fleet show` in the pane and draws again whenever a client attaches that was not attached before, or the pane changes size, deciding the mode afresh each time: a session that had no viewer drew block art, and the Ghostty that attaches gets the real image. It reads `tmux list-clients` every `FLEET_SHOW_POLL` seconds (default 1) and installs no tmux hook, because every `set-hook` marks the info pane's tamper option (#683). Ctrl-C ends it. Use it for a pane that is there to show one picture.

**iTerm2 images for Blink over ssh** (#857). `FLEET_GFX=iterm` draws with the iTerm2 inline-image protocol (`ESC ] 1337 ; File=`), the only image kind Blink (hterm) renders; iTerm2 and WezTerm render it too. It is explicit only: auto never picks it, since Blink reports a plain `xterm-256color` like terminals that would print garbage. `fleet show` writes the sequence itself and needs no chafa (chafa's own iTerm output ignores `--passthrough tmux` and sends an uncompressed TIFF, megabytes for a small PNG). The text line goes first and the image under it, so hterm's late scroll (it makes room for the image only once the image has loaded) moves no text. Through tmux it needs `allow-passthrough`, and the whole encoded image has to fit tmux's `input-buffer-size` (1 MiB by default): a drawing is exported again 1600, 1200 or 800 px wide until it fits, and anything still too big falls back to block art, with the reason on stderr. tmux does not keep the image: it sits at the cursor, and any tmux redraw of those cells (a window switch, a resize, another client attaching) wipes it, so pair it with `--hold`. Proven on this Mac: through a tmux pane the sequence reaches an attached client intact (tmux strips its wrapper), and those exact client bytes, fed to hterm (the terminal engine Blink uses) in a headless browser, draw the image; v1.0.30's bytes draw nothing. Not proven without a device: Blink itself, including whether its inline-image setting is on. Over mosh nothing changes: mosh drops every image escape.

**Excalidraw drawings** (#857). `fleet show DRAWING.excalidraw` exports the scene with the kit's own small renderer (`lib/fleet_excalidraw_svg.py`: offline, no new dependency, so a private drawing never leaves the machine), turns the SVG into a PNG with `rsvg-convert` (`brew install librsvg`; without it chafa gets the SVG as is), and draws that like any image. It draws rectangles, ellipses, diamonds, arrows, lines, free drawing, text and frames with clean strokes, not Excalidraw's hand-drawn look, and maps the hand fonts to system ones. A whole diagram at pane size shows its layout and section titles but not its node labels, so there are two ways to zoom:

- `--section NAME|N` draws one section at full pane size. Sections are the scene's frames (by name) and scene-kit zones (named by their top text), top to bottom, then left to right; a repeated name gets `#2`, `#3`. `fleet show DRAWING.excalidraw --sections` lists them (`N`, name, size). A name matches exactly, else as one case-insensitive substring; two matches name both and exit 2.
- `--full` zooms the pane to the whole tmux window first (`resize-pane -Z`, only when it is not zoomed yet). With `--hold` the zoom is undone when it ends; without, prefix z puts the layout back. Combine them: `fleet show flow.excalidraw --section review --full --hold`.

The text line defaults to `excalidraw: <file name>`, plus `(section: NAME)` when zoomed. `FLEET_RSVG_BIN` and `FLEET_SHOW_PNG_WIDTH` (default 2400 pixels) tune the export.

**HTML pages and URLs** (#912). `fleet show report.html` (or `.htm`, `.xhtml`, or an `http(s)://` URL) draws the whole page, not just its top square the way a `qlmanage -t` thumbnail does. `lib/fleet_show_html.py` starts a throwaway headless test browser, lays the page out 1200 css px wide (`FLEET_SHOW_HTML_WIDTH`), takes one full-page CDP screenshot (`Page.captureScreenshot` with `captureBeyondViewport`), stops the browser and removes its profile, then draws the PNG like any image. A local file loads as `file://`. A long page pages like a drawing: `--sections` lists its slices of 900 css px (`FLEET_SHOW_HTML_SECTION`), `--section N` draws one at full pane size, and the whole page is drawn without `--section` (cut at 16384 px, Chromium's limit, with a note). The text line is `page: <file name or URL>`, plus `(section N of M)`. stderr says the page size, the section count and which browser it used.

The browser is never yours: it gets `--headless=new --use-mock-keychain --password-store=basic`, its own `mktemp` profile and a port it picks itself (it refuses 9222 and `CDP_BASE`'s port), and it is stopped (its whole process group, TERM then KILL) and its profile removed whatever happens: done, failed, `FLEET_SHOW_HTML_TIMEOUT` (default 30 s) or a TERM or Ctrl-C. Which binary: `FLEET_SHOW_BROWSER` (a binary or a `.app`), else `chromium` on `PATH`, `Chromium.app` or `Google Chrome for Testing.app` in `FLEET_BROWSER_APP_DIRS`, Chrome for Testing in the Playwright cache (`PLAYWRIGHT_BROWSERS_PATH`, `~/Library/Caches/ms-playwright`, `~/.cache/ms-playwright`), then the binary of your `CDP_BROWSER_APP`. Google Chrome itself is never used, even when named. None found: `FAIL ... set FLEET_SHOW_BROWSER ...`, exit 2. A URL is fetched by that browser, so it needs the network; a local page with no remote assets does not.

`fleet show` never changes a tmux option (`--full` zooms the pane, which is not an option, and only when asked). chafa does on its own: when it finds `allow-passthrough` off inside tmux it runs `tmux set-option allow-passthrough on` with no target (it lands on the session's active window), and leaves it on if it is killed early. So every chafa call runs behind `lib/fleet-show-shim/tmux`, which drops `set`, `set-option`, `setw` and `set-window-option`. Agent shells that inherit `TMUX` from a fleet pane should be careful with any tool that talks to tmux.

Passthrough is on by default (since v0.8.1). `fleet launch` and `fleet desks up` run `tmux set-option -g allow-passthrough on` on the fleet's tmux server, so every pane there (desks, the WATCH status pane, lanes) can draw real images. It is a server-wide option: with no `FLEET_TMUX_SOCKET` the fleet shares your default tmux server, so your other sessions on it get it too. The kit only ever turns it on: it never writes `off`, never unsets it and never uses `all` (placeholders don't need `all`, and `all` lets hidden panes paint).

**The second tmux prefix: backtick** (#647). On the fleet server, backtick works as a second tmux prefix next to C-b: backtick `d` detaches, backtick `n` goes to the next window, and backtick twice types a literal backtick. `fleet desks up` sets it on every run (roles.toml `tmux_prefix2`, default `` ` ``), and so does the end of every applied `fleet update` on a live fleet server (#684). With a `FLEET_TMUX_SOCKET` it is a global option on that server; with none the fleet shares your default server, so only the fleet session and the sessions grouped with it (a second client's `tmux new-session -t fleet`, made before or after) get the `prefix2`, and your other sessions keep theirs. For a grouped session made later, the kit appends one entry to the server's `session-created` hook, guarded to the fleet session's group; a hook entry you set stays. The backtick binding sits in the server-wide prefix table, as prefix `R` does; in a session without the backtick prefix it only means C-b then backtick types a backtick. tmux's own key help (`prefix ?`) lists it. The kit never writes a tmux.conf. It sets `prefix2` only when it is unset (on a shared server, unset globally too) and marks it `@fleet-prefix2`, so a `prefix2` you set yourself stays, and a backtick you bound to something else stays bound (then the kit sets no `prefix2` at all, since backtick twice could not type a backtick). Each session is judged on its own: a `prefix2` you set in one session stays there. `tmux_prefix2 = "off"` and `fleet desks up` (or `python3 lib/fleet_tmux_prefix2.py apply`) take out only what the kit set, the hook entry included; `python3 lib/fleet_tmux_prefix2.py status` shows what the server has, grouped sessions and the hook too.

**Ctrl+Z is off in fleet panes** (#796). A lane or desk pane runs `bash <lane>.sh`, not an interactive shell, so a Ctrl+Z that suspends the agent CLI there has no job control to bring it back: the `fg` the CLI suggests can't work, and the pane looks frozen until someone sends `kill -CONT` to the CLI's pid. So on a fleet tmux server of its own (`FLEET_TMUX_SOCKET`), `fleet desks up` (every run) and the end of every applied `fleet update` bind Ctrl+Z in the root table to `display-message 'Ctrl+Z is off (prefix + Ctrl+Z sends it)'`, and prefix + Ctrl+Z (stock tmux: `suspend-client`) to `send-keys C-z`, so C-b then Ctrl+Z still sends a real one to the pane. `prefix ?` lists both. On a shared default server the kit binds nothing and says so, since a key binding there would reach your other sessions too. Whose it is: right after binding, the kit records tmux's own `list-keys` line for each in `@fleet-ctrl-z` and `@fleet-ctrl-z-prefix`; a binding is the kit's only while it still reads the same. A Ctrl+Z you bound yourself (in `~/.tmux.conf`, which the fleet server loads, or later), or a prefix + Ctrl+Z bound to anything but `suspend-client`, stays yours, and then the kit binds neither key. roles.toml `tmux_ctrl_z = "off"` and `fleet desks up` take out only what the kit set and put prefix + Ctrl+Z back as they found it. `python3 lib/fleet_tmux_ctrl_z.py status` shows what the server has.

Opt out with `FLEET_DESK_PASSTHROUGH=0` (any value other than `1` does the same): no passthrough call at all, the v0.8.0 behavior byte for byte. An opt-out doesn't turn off a global that's already on; run `tmux set -g allow-passthrough off` yourself for that.

On mosh, `fleet show` in auto mode picks block art even with passthrough on, and that's expected: mosh only carries text, so Kitty graphics never reach the screen. A client attached over mosh (Blink, for example) shows the symbols version; a local Ghostty or Kitty client shows the real image. If any attached client is on mosh, auto mode picks symbols for everyone on that pane. `FLEET_GFX=kitty` forces the image path, but a mosh client still shows nothing there.

### Slow commands in the background

A Claude lane or desk doesn't sit still while a test run or a build goes on (#1099). After two seconds Claude moves the command to the background, goes on, and hears when it ends. In a tmux pane there is no time limit on such a command. The kit sets this for every Claude lane and desk it launches, resumes, reopens or restarts in tmux, on macOS and on Linux or WSL. Lanes over ACP don't get it: there Claude stops a background command after 30 minutes.

An ACP lane that you hand to its own screen (`fleet acp handoff`) gets it while that screen is open. There your own Claude settings come before roles.toml, because the lane still has the settings file of its ACP launch.

What you set yourself wins: `--env`, roles.toml, your Claude settings or your environment, in that order. A value typed in your shell lasts for that launch only: when a desk or a timer reopens the lane, it isn't there. Put it in roles.toml or your Claude settings to keep it.

| for | do this |
|---|---|
| another time | roles.toml `claude_background_ms = 60000` |
| off, whole box | roles.toml `claude_background_ms = "off"` and `claude_background_tasks = "off"` |
| off, one lane | `fleet launch --env CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 ...` (this turns off every background command in it) |

Your own PostToolUse hook that reads a command's output changes. It runs when the command moves, so it gets the output so far, with `backgroundTaskId` and `backgroundOutputPath` in the result. Read the rest from that file later, or turn the move off.

A `claude -p` that a lane runs doesn't get the kit's values. With them it would move its own command and print two answers. A value from your own settings, your environment or `--env` does reach it.

Lanes that already run change at their next start.

### Claude in fullscreen, and tmux's mouse

Every Claude lane and desk the kit starts, resumes or reopens in tmux runs in Claude Code's fullscreen mode, whatever your own Claude settings or shell say (#1071). tmux's `mouse` option is off on the fleet's tmux server, whatever your tmux.conf says. Claude reads the mouse itself in fullscreen, so the wheel scrolls its conversation. Other CLIs keep their own screen, and no other tmux server is touched. A fleet that still shares your default tmux server keeps your mouse setting.

A fullscreen pane has no tmux scrollback: scroll in Claude, or read the transcript.

To turn it off:

| for | do this |
|---|---|
| fullscreen, whole box | roles.toml `claude_fullscreen = "off"`; your own Claude settings decide again |
| fullscreen, one lane | `fleet launch --env CLAUDE_CODE_NO_FLICKER=0 ...`; its later reopens keep it |
| tmux mouse | roles.toml `tmux_mouse = "on"`, or `"keep"` for your tmux.conf's value; then `fleet desks up` |

Lanes that already run keep their screen until their next start.

Claude can turn its own fullscreen off after starts that crashed. The kit's setting goes over that, so the kit has its own way out: a Claude that dies while it starts in fullscreen is started once more on the normal screen, in the same pane and on the same session, and the launch prints a `WARN`. The next launch tries fullscreen again. When the second start dies too, the launch is a `FAIL`, never an `OK`. A `--no-proof` launch has no second start.

### Watching a sign-in: `fleet signin-view`

`fleet signin-view` shows the sign-in AUTH is running, the way the human needs it while a phone push is on its way (#858). Text comes first: a header with the sign-in id and site, who asked and why, AUTH's step ladder (asked by, heads-up to DECIDE, your signed-in browser or a fresh sign-in, number to match, back to the lane; each step only from a fact in the auth log, so it never shows a step that did not happen), the number to match in big digits (spaced digits when the pane is too narrow for the banner), and the day's sign-in and anomaly count. Under it is the tab AUTH drives, live at 1 fps (`--fps`, at most 2): a real image on Mac Ghostty or kitty, colored block art on a phone, over mosh or in another terminal, picked by the same rule as `fleet show` (`fleet show --probe` prints that choice without drawing anything). With no sign-in running it says so and waits; `--until-idle` exits when it ends, `--once` draws one screen, `--json` prints the state. Keys: `p` turns the picture off and on, `l` puts the sign-in's last auth log rows in the caption, `q` quits. On Ghostty or kitty the picture is one image that covers exactly its rows (inside tmux as Kitty unicode placeholders), and each new frame deletes the one before by its id, so other panes' images stay.

The picture only ever shows a tab AUTH linked on purpose: `fleet auth tab TARGET_ID` (AUTH only, during a started sign-in; it writes a `tab` row to the auth log and the id to `slot.json`), or a cdp-toolkit lease labelled `auth-<sign-in id>`. It never guesses from the front tab or a URL. Frames come from that page's own CDP websocket (`Page.startScreencast`, every frame acked, at most `--fps` kept; `Page.captureScreenshot` when the tab paints nothing for 3 s), stay in memory and go to chafa on stdin, so no frame touches disk. The view never sends input to the tab or brings it to the front. The browser is the one `fleet browse` uses, or `FLEET_SIGNIN_CDP=http://127.0.0.1:PORT`.

The info pane takes it over through `lib/fleet_signin_view.py`: `takeover()` returns the running sign-in as a dict (or `None` when the slot is free, stale or ended), `lines(state, width, rows, color=False, frame=None, gfx="text")` renders it to at most `rows` lines no wider than `width`, `keys(token, state)` handles the view's keys, and `Watcher().follow(state)` / `.frame()` / `.stop()` streams the linked tab. When `takeover()` turns `None` again the pane hands back.

## Tests

Run the whole suite with the parallel runner (about a minute on an 18-core Mac, against about 19 minutes one file at a time):

```bash
python3 test/run_all.py            # every test/test_*.sh and test_*.py, -j <CPU count, at most 8>, 900 s per file
python3 test/run_all.py -j 4 -t 300 test_fleet test_roles   # fewer at once, a shorter timeout, only these files
python3 test/run_all.py --serial   # one file at a time
python3 test/run_all.py --retry-failed   # give up to 5 failed files one retry each, alone (the gate and CI do)
```

`--retry-failed` (#941): after every file has run, each file that failed or timed out gets exactly one retry, whole and alone (one file at a time, after the first pass), with its log in `<logs>/<file>.retry.log`. A file that passes its retry is `FLAKY`: it counts as passed, gets a `run_all: FLAKY <file>` line naming both logs, goes in `<logs>/flaky.txt` and the `flaky` list of `part.json`, and the summary adds `, N flaky`. A file that fails its retry too stays `FAIL` or `TIMEOUT`, so the run fails. When more than 5 files fail, nothing is retried and the run fails: that many failures are a real break, not noise. A stopped run retries nothing, and `STOPPED` files are never retried. Without the flag a run never retries.

A file named in `test/ci_caps.tsv` (`<file><TAB><secs>`) gets the larger of `-t` and its own seconds, for a file that only waits out a slow box (`test_desks_restart.sh`: 1500 s, #909; `test_bootstrap_windows.sh`: 1800 s, #1007); every other file keeps `-t`.

A unittest class can subclass `BoundedCase` (`test/bounded_case.py`) for a per-test bound: a test over `FLEET_TEST_BOUND` seconds (default 240) errors by name, its cleanups still run and the file goes on, and each test prints a `TIME` line with its setUp, test and tearDown seconds, so a stuck or slow test is named in the file's log instead of the file eating the whole per-file timeout (#366).

Each file runs in its own process group with a private `TMPDIR` and the caller's `FLEET_*` and `TMUX*` variables removed, so a run inside a lane never touches the live fleet. A file over the timeout is stopped (its whole process group, TERM then KILL) and counted as `TIMEOUT`. After every file, passing or not, whatever is left of its group and every process whose argv or environment names its `TMPDIR` (a scratch tmux server and the CLIs in its panes) is stopped too. Every file's output is kept in `<logs>/<file>.log` and the results in `<logs>/results.tsv`, saved again each time a file starts or ends (#611), so a run that is killed with no warning still says what passed, what failed, what was running (`UNFINISHED`) and what never ran (`NOT-RUN`). `part.json` says `"finished": true` only for a run that got to its end with a result for every file; a run that lost one (its worker died, say on a full disk) fails. The run ends with one line per failed or timed-out file and a `run_all: PASS|FAIL` summary, and exits 1 on any failure. The slowest files from the last run start first (`~/.cache/tafk-tests/timings.tsv`), and a python file whose last run took over 30 s is split into shards of whole test methods. The file passes only if every shard does.

On SIGTERM, SIGINT or SIGHUP (one signal or a burst, e.g. from `timeout`) no new file starts, every running file's process group gets TERM and then KILL after 5 s, anything still naming a file's `TMPDIR` is stopped, and the files that finished, the stopped ones (as `STOPPED`) and those that never ran (as `NOT-RUN`) go to `results.tsv` and a `run_all: STOPPED by signal N:` summary. It exits 128+N, within 20 s at most. `test/test_run_all_signal.py` covers it.

The update rehearsal (`test/migration_rehearsal/`) runs a scratch fleet through a real `fleet update`. Every fleet is past the move from 0.x now, so the rehearsals that started from a 0.x release are gone (#645); `test_migration_rehearsal.py` keeps a fresh 1.x fleet's update, runs in CI and never skips.

Tests never see the caller's secrets (#321). `run_all.py` also drops every secret-shaped variable (a `TOKEN`, `SECRET`, `KEY`, `PASSWORD`, `PAT`, `AUTH` or `CREDENTIAL` part of the name, case-insensitive) and runs under umask 077, so logs, `results.tsv` and every file a test writes are private. A variable a run really needs goes in `TAFK_TEST_KEEP_ENV` (comma or space list), for example an opt-in live test's key: `TAFK_TEST_KEEP_ENV=EXAMPLE_API_KEY python3 test/run_all.py test_x`. A test file that reads stub env dumps sources `test/scrub_secret_env.sh` (same rule, same umask), and the stub CLIs write their env dumps mode 600. Never `bash -x` a test (or run it under any tracer) into a file outside a 0700 dir: a trace prints the values of the variables the test reads and exports, and a 0644 file under `/tmp` is readable by every local user.

CI (`.github/workflows/tests.yml`) runs the suite on macOS and Linux for every push and pull request. Every push, main included, gets a finished run: each commit has a concurrency group of its own, so a later push never cancels or replaces it. Only a pull request's newer run cancels the older one (#341). Linux always runs the whole suite in 26 parts (`run_all.py --part I/N`, a fixed split by `test/ci_times_linux.tsv`; slow python files are also sharded by test), one job per part. macOS has four shapes: the full suite in 10 parts (split by `test/ci_times.tsv`; the account runs 5 macOS jobs at once, so they go in two rounds, but a part on a slow runner ends within its time limit, #611) on pushes to main, `v*` tags, the nightly run (06:17 UTC) and a manual run with `macos=full`; only the tests in `test/macos_set.txt` (tests that only run on macOS plus tests of modules with a Darwin-only branch) in 10 parts on a pull request from an `integ/` branch and a manual run with the default `macos=set` (`run_all.py --set test/macos_set.txt --part I/10`); and one macOS job of `test/macos_pr_set.txt` (the tests whose macOS behavior differs from Linux) on every other pull request and a manual run with `macos=pr` (`run_all.py --set test/macos_pr_set.txt --part 1/1`), so a pull request holds one macOS runner instead of ten; and none on a push to main whose commit subject starts with `release v` and a manual run with `macos=none`. A release pushes main and its `v*` tag at the same commit seconds apart, and the account runs at most 5 macOS jobs at once: with both runs on the full shape (5 parts then), the tag run waited about 20 minutes for macOS runners and took about 47 minutes instead of about 25. The tag run still runs the full suite on both systems (#702). The check `suite complete` (`test/check_parts.py`) is green only when every test file ran exactly once on each system and every part passed. A part that was cut off (the job's time limit, a runner that went away) is red, and the check names what it was running and what never ran. When it is green it also uploads the `ci-times` artifact, that run's time per test file (`ci_times.tsv` from macOS, `ci_times_linux.tsv` from Linux); the artifact merges into the committed files, so a set run keeps the rows it did not run. Refresh both files in `test/` from it when files are added or get slower. The artifact also holds `ci_test_times.tsv` and `ci_test_times_linux.tsv` (one `<test id><TAB><secs>` per line, from Python 3.12+ `--durations 0`); `run_all.py` uses them to deal the tests of a slow python file to its shards by measured seconds instead of by position, and falls back to an even split while they are absent. Files named in `test/ci_quiet.txt` hold a timing assertion; inside each part `run_all.py` runs them first, one run (a file or one of its shards) at a time, and starts every other file once they are done; the split counts a quiet file's seconds once per `-j` slot, since the others sit idle meanwhile.

A pull request that is not from an `integ/` branch no longer runs these files of `test/macos_set.txt` on macOS (Linux still runs them, and the integ pull request, main, `v*` tags, the nightly run and manual runs still run them on macOS before a release): `test_account_routing_faults.py`, `test_account_routing_items.py`, `test_app.py`, `test_auth_githost.py`, `test_auth_githost_step.py`, `test_contracts.py`, `test_decide_queue.py`, `test_desks_restart.sh`, `test_fleet_accounts.py`, `test_http_origin.py`, `test_inbox_poll.sh`, `test_launch_long_text_cli_goals.sh`, `test_learn.sh`, `test_learn_outcome_cards.py`, `test_learn_serve.py`, `test_learn_zoom.py`, `test_migration_engine.py`, `test_relay_agent.py`, `test_relay_file.py`, `test_relay_stale_agent.py`, `test_relay_trust_ca.py`, `test_serve_shutdown.py`, `test_tools_ask_add.sh`, `test_two_relays.py`, `test_ui.py`, `test_ui_auto.py`, `test_watch.py`, `test_watch_ado.py`, `test_watch_bitbucket.py`, `test_watch_github.py`, `test_watch_gitlab.py`, `test_watch_jira.py`, `test_watch_repos.py`, `test_watch_serve.py`, `test_watch_webhook.py`.

A test's HTTP server binds through `test/loopback_httpd.py` (`Server`, `ThreadingServer`, or `python3 test/loopback_httpd.py --port P --directory D` in place of `python3 -m http.server`), never through `http.server` or `socketserver` directly (#367). The standard library's `server_bind` calls `socket.getfqdn`, a reverse DNS lookup that took about 35 s per bind on GitHub's macOS runner before the port was open. `test/test_loopback_httpd.py` fails on any test file that builds one of those servers itself, and binds the helper with `getfqdn` made to fail.

A test that runs `fleet tick` calls `no_host_tick` first (#383): `test/no_host_tick.sh` in a shell test, right after the temp dir is made, `test/no_host_tick.py` in a Python one. Tick also reads the browser's tabs, cdp-toolkit's lease files, the transcripts and sessions under `~/.claude`, `roles.toml` and ach's run records; the helper gives the test a `HOME` in its own temp dir and a dead browser port, and drops every variable that would lead back to the host. `test/test_no_host_tick.py` fails on a test file that runs `fleet tick` without it. A test that wants one of those things sets it after the call.

A test never reaches the human's screen. Code that notifies (a tmux `display-message -c`, an `osascript` notification) runs against the test's own tmux socket or a stub; with no `FLEET_TMUX_SOCKET` it would reach the default tmux server, which is the human's. `test/test_auth_githost_step.py` stubs `FLEET_AUTH_TMUX` and `FLEET_AUTH_OSASCRIPT` for the whole module and fails if a `tmux` or `osascript` spy on PATH is called (#317).

A test that starts its own tmux server guards it (#913). tmux servers leave the test's process group, and unittest cleanups do not run on a signal, so a direct run (`python3 test/test_x.py`) that was stopped used to leave its server and scratch dir behind; `run_all.py` only sweeps what names a file's private `TMPDIR`. Call `guard_own_tmux(sock, tmux_tmpdir, [dirs])` from `test/own_tmux.py` before the server starts: a TERM, HUP or INT, or an exit past the cleanups, stops that server and removes the dirs, then the process ends with the same signal. It also marks each dir with its owner pid, so `reap_dead_owners(dir_glob, sock_prefix)` at the start of the next run removes what a KILLed run left: dirs whose owner is gone, and tmux servers on a socket named `<sock_prefix>-<pid>` for a pid that is gone. A live owner's dir or server is never touched. The shell suites built on `test/desks_layout_common.sh` and `test/roles_common.sh` run their `cleanup` on TERM, HUP and INT too, and exit 143, 129 and 130.

### Restart and restore with real Claude Code (live, opt-in)

`test/live_restart_vm.sh` runs `fleet prepare-restart`, a real restart of the machine and `fleet restore` with real Claude Code desks and lanes, one of them in a goal, inside an isolated OrbStack machine of its own. It spends real tokens and no test run or CI picks it up. `FLEET_VM=NAME bash test/live_restart_vm.sh create`, sign Claude Code in once inside the machine, then `... run OUTDIR` for the four passes (`clean-wait`, `clean-cut`, `faults-wait`, `faults-cut`: the fault passes also kill a restore halfway and hide one session's transcript), and `... delete`, which signs out and removes the machine. `OUTDIR/report.txt` has one PASS or FAIL line per check, with the seconds and tokens of each pass.

### Local release gate: the Linux leg (#646)

`test/release_gate_linux_leg.sh SHA LOGDIR` runs the Linux suite for one exact commit (a full 40-character id) inside an OrbStack Linux machine on this Mac. It uses `orb` and `orbctl` only, never Docker. It exits 0 only when the suite passed, and its last line is `GATE-LEG linux PASS|FAIL SHA <secs>s` on every path, a kill included. The local release gate runs it as its `linux` leg.

- **The machine.** `tafk-gate-ubuntu2604` (`TAFK_GATE_MACHINE`), made once with `orb create --isolated --isolate-network -u tafk ubuntu:26.04` and then reused. `--isolated` turns off file sharing with the Mac; `--isolate-network` cuts the routes to the Mac and to other machines (without it, `host.internal` still reaches the Mac's loopback ports), while the internet stays open for provisioning. So nothing the suite starts can reach the Mac's tmux servers, browser or fleet state. The leg refuses a machine made without both flags and says to `orb delete` it; it never deletes one itself.
- **The tools.** `test/release_gate_linux_provision.sh` runs as root through `orb -u root`, never `sudo`, and is idempotent. It installs the CI job's apt packages (tmux, jq, zsh, sqlite3 from the same Ubuntu release), git from the git-core PPA and `gh` from GitHub's apt repo, as the runner image does, plus `lsof`, which the runner image has and some tests call. The runner image's Google Chrome has no linux-arm64 build, so the browser tests get Playwright 1.65.2's Chromium as `chromium` on PATH, which the kit's browser lookup finds. It installs node 24.22.3 and bun 1.4.5, the versions CI's "Check tools" step printed, each checked against its vendor's SHASUMS256.txt. `out/tools.txt` holds the same version lines as CI.
- **The commit.** A git bundle of the commit and every tag goes in over stdin. The bundle is built from a throwaway bare repo that borrows this repo's objects, so no ref is written here. It is cloned fresh inside, and tests that compare against old tags find them.
- **The run.** `test/release_gate_linux_leg_inner.sh` runs under `env -i`, so no Mac or `FLEET_*` variable gets in, with `CI=true`, the same as a runner. It runs 26 parts of `run_all.py -j 4 --part I/26`, CI's Linux split from `test/ci_times_linux.tsv`, up to two parts at a time by default (#867). The gate reduces jobs and concurrent parts for small slots. Explicit `TAFK_GATE_JOBS` and `TAFK_GATE_CONCURRENCY` override these defaults and can exceed the budget. The verdict comes from `check_parts.py --expect Linux=26`, CI's "suite complete" check. `TAFK_GATE_TESTS="test_a.py test_b.sh"` runs just those files. The suite is bounded by `TAFK_GATE_TIMEOUT` (6600 s). A full run took about 40 minutes one part at a time and about 25 minutes (1468 s) four at a time, in a machine with 17 CPUs on Apple silicon, with other suites running on the Mac.
- **At most two full Linux suites on a box.** Before it touches the machine, a full-suite leg takes one of the box's Linux suite locks, `linux-suite:1` and `linux-suite:2` (`TAFK_GATE_SUITE_LOCKS`, default 2), as `fleet test-slot` lock records under `$FLEET_STATE/test-slots`, so every caller counts, not only `fleet release-gate` (#942). Five full suites at once kept every CPU of a 17-CPU machine busy and timed tests out; two fit. A third leg prints one `leg: waiting for a Linux suite lock ...` line naming each holder and runs once a lock is free; past `TAFK_GATE_SUITE_LOCK_WAIT` (7200 s) it FAILs. A gate's Linux leg waits inside the gate's leg `--timeout`. A lock whose leg has exited is taken over, and the leg names that stale holder. Every exit frees the lock after the run in the machine is stopped. A `TAFK_GATE_TESTS` subset takes no lock. `fleet test-slot status` lists the holders.
- **One run, stopped for real.** Everything the leg starts in the machine runs in one cgroup of its own, and the inner run holds a lock. Killing the `orb` client does not stop what it started, so every exit of the leg (a TERM, INT or HUP, and the gate's timeout, included) ends what is in that cgroup, nothing else in the machine, and removes the run dir (`TAFK_GATE_KEEP_RUN=1` keeps the dir). A test that left its session or cleared its environment is still in the cgroup (#874). The cleanup has its own session on the Mac, so a second signal cannot kill it halfway. In a machine with no writable cgroup v2 the leg prints a `WARNING` and ends the run's sessions and their descendants instead; a process that detached from both can outlive that. If the cleanup cannot finish, the leg FAILs and says `STILL BUSY: machine ...`, and `fleet release-gate status` shows it. A second leg while a run is live FAILs; `TAFK_GATE_REAP=1` stops the live run first. Run dirs left by an earlier leg are removed at the start.
- **The logs.** `out/` comes back into LOGDIR as a tarball, checked against the sha256 the machine printed, next to `LOGDIR/leg.log`. The fetch waits a second before it ends and retries on a mismatch, because `orb` run's stdout can lose its tail when the command exits at once.
- **Arch.** On Apple silicon the machine is arm64, while the Linux CI job runs on x86_64, so this leg is not the amd64 confirmation: the GitHub Actions run on the tag still is. The log says so. A few skips differ with the arch or interpreter build too (one `test_decisions_store` case needs a JSON depth this build can read but not write). `TAFK_GATE_ARCH=amd64` makes an amd64 machine under its own name, through Rosetta and slower.
- **More than one machine.** `fleet release-gate` runs this leg under `fleet test-slot run --lock-any orbstack:<m1>,orbstack:<m2>` (#675): it takes whichever gate machine is free and hands its name to the leg in `FLEET_TEST_LOCK_ANY`, so two gate runs at once (two release candidates, two lanes) run side by side on two machines instead of the second one FAILing on the first one's run lock. The pool is `TAFK_GATE_MACHINES` machines (default 2): `tafk-gate-ubuntu2604`, then `tafk-gate-ubuntu2604-2`, `-3` and so on (with `-amd64` after the base name under `TAFK_GATE_ARCH=amd64`). A machine that does not exist yet is made the first time it is picked, the same way as the first one. When every machine is busy the next gate waits for one and says who holds them, up to its `--timeout`. `TAFK_GATE_MACHINE` pins one machine and turns the pool off.

`test/test_release_gate_linux_leg.sh` checks the arguments, exit codes and last line against a fake `orb` (`test/stubs/orb-gate-fake.py`), so it runs without OrbStack: the machine's isolation check, the run lock, the stop on a TERM mid-suite and the leftover cleanup included. `TAFK_GATE_REAL=1` adds one real run of two small files in the machine and one real run stopped by a TERM; `TAFK_GATE_REAL_MACHINE` names another machine for them.

### A work copy never uses the real fleet (#1140)

Kit code that isn't the installed copy (a git worktree, a second checkout) stops before its first read or write of the real records and before its first call to the live fleet's tmux server. It exits 3 and says how to set a test folder:

```sh
export FLEET_STATE=$(mktemp -d) FLEET_TMUX_SOCKET=fleet-test-$$
```

- The installed copy is the one `fleet` in your login home's `~/.local/bin` links to, one an installer marked in the records folder (`.fleet-install.json`), or a plugin copy a CLI runs. An update, its preview and its rollback count as installed.
- The real records are the default state folder of your login home, whatever `HOME` says, and any folder an installed kit marked. Links and relative paths are resolved first.
- `FLEET_REAL_RECORDS=read` lets a work copy's Python programs (`python3 lib/fleet_outbox.py ll`, `bin/fleet-goal check`) read the real records, never write them. Each one says so. Shell commands such as `fleet ls` stay refused. The live tmux server stays off limits.
- `test-slots/` in the records folder is open to every copy, so test runs still take turns.
- A command that uses no tmux runs on a test folder without a test server.
- When the kit can't tell which copy is installed, it goes on and says so once. A linked git worktree is refused then too.
- To run a work copy as your fleet's kit, install from it first. A git worktree's installers are refused in your login home while another copy is installed there, also with a test folder set: give them a test `HOME`, and unset `FLEET_PREFIX`. `claude.sh --trust DIR --trust-only`, which only marks a folder as trusted, still runs. `fleet uninstall` is refused from every work copy.
- An install with its own `FLEET_PREFIX`, next to an old `~/.local/bin/fleet` link to another copy, counts as installed once its installer has run on this version, or a `fleet update` with `FLEET_PREFIX` set. Until then its commands are refused and say so. A git worktree you installed from under its own `FLEET_PREFIX` needs its installer run once too, even when it is the only install; its refusal does not say so. Two such installs can share the records. If the other copy's installer runs again, run this one's again too; a `fleet update` of either leaves both installed.

This stops accidents; it is no sandbox. It checks the kit's own commands, not every program a lane runs, and it knows the live tmux server only when the fleet runs on the kit's standard socket. A work copy older than this change has no check in it.

### Running suites side by side: test slots (#675)

Two test runs on one box (two lanes, or a lane and a release gate) stay apart: `run_all.py` gives every file a private `TMPDIR` and `TMUX_TMPDIR` (#673), so a fixed `-L` socket name in one run never meets the same name in the other, and every file uses its own scratch `FLEET_STATE`, ports and lane names. `test/test_parallel_runs.py` starts two runs at once whose files share one fixed socket name, and checks each file reaches only its own server.

What does not split is the CPU, and the few things there is one of on the box: the OrbStack gate machines, the browser's debug port. `fleet test-slot` hands out N slots and the locks for those, and says who holds each:

```bash
fleet test-slot run -- sh -c 'python3 test/run_all.py -j "$FLEET_TEST_SLOT_JOBS"'   # wait for a slot, run, free it
fleet test-slot run-many -j 4 --out /tmp/checks list.txt   # many commands side by side inside one slot; a rerun skips what is finished
fleet test-slot take                 # SLOT 2/4 holder=kit-lane-x jobs=4  (exit 3 BUSY, with every holder, when all are held)
fleet test-slot done                 # FREED slot 2 holder=kit-lane-x
fleet test-slot lock browser         # LOCK browser holder=kit-lane-x; unlock browser frees it
fleet test-slot status [--json]      # test slots: 2/4 held, 4 jobs each (18 cores), then one line per slot, waiter in order, and lock, then the box: room or full
```

- **N** is `--slots N`, else `FLEET_TEST_SLOTS`, else what the box fits: one slot per 12 cores on macOS (eight Linux workers plus four Mac workers) or per four cores elsewhere and one slot per 4 GB of free memory, the smaller, at least 1. Each slot's `-j` share is cores / N (at most 16), printed as `jobs=` and exported to the command by `run` as `FLEET_TEST_SLOT_JOBS`, with the slot number as `FLEET_TEST_SLOT`.
- **The holder** is `--holder`, else the lane's `FLEET_NAME`. `take` again by the same holder keeps its slot. A holder whose process is gone, or whose `--ttl` (default 7200 s) has passed, is stale, and the next taker reclaims it; `status` marks it `STALE`.
- **`run`** waits (`--wait`, default 7200 s, then exit 3) for a slot and every `--lock NAME`, or for any one of `--lock-any A,B` (exported as `FLEET_TEST_LOCK_ANY`), runs the command, forwards TERM, INT and HUP to it, frees everything when it ends however it ends, and exits with its code. `--no-slot` takes only the locks. A `run` started with `FLEET_TEST_SLOT=K` from a slot it already holds (an outer `run` or a release gate up its process tree, or a `take` by the same `--holder`) reuses slot K and leaves it held when it ends, so nesting never takes a second slot (#861); a free, stale or another lane's K is ignored.
- **A full box gets nothing new** (#1232). Before every try to give a new slot the kit reads the box's free memory (file cache counts as free) and its one-minute load. Without room `run`, `run-many`, `run_all.py`, `take --wait` and a release gate that has no slot yet wait as they do for a slot, in the same queue, say once what for (`test-slot: waiting for room on this box: load 41.0, the limit is 36`), and end with `BUSY: the box is full: ...`, exit 3, when `--wait` is up. What already runs goes on.

  | Limit | Default | Why | 18 cores, 128 GB | 4 cores, 8 GB |
  |---|---|---|---|---|
  | `FLEET_TEST_MIN_FREE_GB`: full under this | 16% of the memory, at least 1 and at most 24 GB | stops adding before the system starts to squeeze | 20.5 GB | 1.3 GB |
  | `FLEET_TEST_MAX_LOAD`: full at this or more | 2 per core | `fleet resume` waits at the same point | 36 | 8 |

  - `0` switches one of the two off. `FLEET_TEST_BOX_CHECK=off` switches all of it off: the way back to how it was.
  - A number that can't be read, or makes no sense, is not checked, and one line says so.
  - What has just started shows in no reading yet, so a second slot is given at least 2 seconds after the last one. A box with one slot never waits for that.
  - While memory is short, `run_all.py` runs one test at a time, never none, at any `-j` and for named files too. For the load it keeps its own rule (below).
  - Never checked: a slot you hold already, a `run` inside one, locks, the legs of a release gate that runs, and a `run_all.py` with `CI=true`.
  - A waiter the box holds back keeps its place, but keeps no slot from a caller that has room, such as one with a lower limit or the check off.
  - Only what goes through these commands waits. A test command started in any other way is not seen, apart from the memory and load it uses.
- **Many commands side by side: `run-many`** (#1232). `fleet test-slot run-many [-j J] [--out DIR] [--timeout SECS] [--grace SECS] [--failed-too] FILE` (`-` reads the list from stdin) runs one command per line inside one slot:

  ```
  # list.txt: blank lines and lines that start with # are skipped
  python3 test/check_a.py --case "two words"
  sh -c 'make docs | tee docs.log'
  ```

  - No shell reads the list. Quotes and backslashes work as usual; a sign only a shell understands (`$ * ? [ { | & ; < > ( )` or a backtick outside single quotes, a leading `~` or `NAME=value`) is refused with its line number before anything starts. For those write `sh -c '...'`, or `env NAME=value CMD`.
  - At most J run at once (default 8), never more than the slot's share; each gets its part of the share as `FLEET_TEST_SLOT_JOBS`. The first 4 start together. Each one that makes the run wider than before waits 2 seconds, so the box is read again; one that takes a finished one's place waits for nothing. On a full box no new one starts as long as one of them runs.
  - Each command has its own log in DIR, no stdin, a time limit (`--timeout`, default 1800 s) and one line: `PASS`, `FAIL` or `TIMEOUT`, its exit code, its time, its log. Exit 0 when all passed, 1 when one did not, 2 for a bad list, 3 when no slot came.
  - A time limit, a stop (Ctrl-C, TERM, HUP) and the end of a command send TERM to that command's own process group, and KILL 25 seconds later (`--grace`; at most 5 at the end of a command, and half the outer one's for a `run-many` inside another). Under `nohup` a HUP is ignored. Nothing else is touched. A program that starts a session of its own gets away from this. So do all of them when `run-many` itself is ended with KILL.
  - The same `--out DIR` again skips what finished there, in any order of lines, and still counts its verdicts; `--failed-too` runs the failed and timed-out ones again. DIR doesn't notice that your code changed: take a new one then.
- **The queue** is first come, first served (#885): waiting `take --wait`, `run`, `run_all.py` and release gate processes get slots in the order they started to wait, and a new caller goes behind them, so `take` without `--wait` is BUSY when the free slot is a waiter's. `status` lists the queue in order. A waiter that gave up, was cancelled or died drops out; one that is alive but has not polled for 60 s (suspended, say) is passed over and keeps its place. A waiter limited by `--slots` holds back only a slot it can use. Locks have no queue, and neither does a kit older than this one: its callers still take a free slot when they see one.
- **Lock names** are letters, digits and `_.:-`: `orbstack:<machine>`, `browser`, `port:<N>`.
- Parallel `python3 test/run_all.py` commands automatically wait for a slot or reuse a verified inherited slot, including named files, `--set` and `--part` (#867). Once admitted, the runner runs at most 8 test files at once, or the requested width or the slot share when that is less. Below that it goes by the load other work makes (#611): the one-minute load minus 1.5 for each test it runs itself (and for each worker of a release gate's Linux leg while that works in its VM), taken off the cores, but never under 4. It looks again before each new test, so a busy start is back at 8 once the other work ends, and each change is printed with the load, its own share and the rest. A whole-suite run that would start under its full width first waits up to 10 minutes for the Mac to get quiet (room for the full width, or other work on at most a third of the cores). On a GitHub runner (`GITHUB_ACTIONS=true`) the workflow's `-j` stands and no slot is taken. Partition membership stays fixed. Serial runs and `--list` skip admission.
- The state is `$FLEET_STATE/test-slots/`, one small JSON file per held slot, waiter or lock, changed only under one file lock, so racing takers never get the same slot.
- `fleet release-gate` holds one slot for the whole gate, or until only GitHub's run is left to wait for (#861): it takes one as `release-gate:<sha>` (or reuses the caller's, under `fleet test-slot run -- fleet release-gate run` or after the lane's own `take` with `FLEET_TEST_SLOT` exported), and both legs run inside it: concurrent legs split the slot’s jobs, rounding up for Mac and allowing at least one worker per leg. An 18-core Mac defaults to one 16-job slot with eight workers per leg. A Mac leg running alone gets the whole share (its runner still runs at most 8 at once), and the Linux leg, whose OrbStack machine shares this Mac's CPU, also takes a free gate machine. With every slot held a gate starts no leg until one frees (it prints `test-slot: waiting for ...`, and exits 3 with no record if none frees within `--timeout`), so a gate queues behind a lane's suite instead of starving it.

### ROUTE lane eval (live, opt-in)

`test/eval_route_lanes.py` measures ROUTE's lane judgment from the outside: does a task become the right number of lanes? It is a live eval that spends model calls (Opus, the ROUTE desk's model, by default), so it is opt-in and not part of `run_all.py`.

```bash
python3 test/eval_route_lanes.py                     # every scenario once, against this tree's ROUTE text
python3 test/eval_route_lanes.py --repeat 3          # repeats show the variance; a scenario passes only if every run does
python3 test/eval_route_lanes.py --scenario six-independent --root ~/.wt/tafk/my-branch   # another tree's role text
python3 test/eval_route_lanes.py --list              # the scenarios
```

Each scenario in `test/fixtures/route_eval/*.json` is a TASK plus the facts ROUTE can see (issues with titles, bodies and the files they touch, live lanes) and the expected result: 6 independent issues become 6 lanes; the same kind of task in the shape DECIDE forwards it live (a lookup by repo, two same-script pairs, no file paths in the bodies) becomes 4 to 6 lanes, where a pair may share a lane only with a reason; 2 issues that rewrite the same function become 1 lane that says why; 1 large issue with three independent parts becomes 3 lanes; an item a live lane already owns starts no lane and is sent to that lane.

ROUTE runs headless (`claude -p` on the subscription) with its real role text (`roles/route.md` plus the tree's fleet rules), its role settings, the fleet-mesh server and the kit plugin, but without your user settings or home `CLAUDE.md`. DECIDE's forward line, built by the tree's own `lib/fleet_decisions.py`, waits in ROUTE's inbox. Each run gets a private `FLEET_STATE`, config dir and tmux socket, so it never touches the live fleet, and the cross-session tools are off. A `fleet` shim passes every `fleet launch` through the tree's real `fleet launch --dry-run`: a launch it refuses reaches ROUTE as-is and is not counted, and an accepted one is recorded instead of started. `gh` serves only the scenario's issues.

The report gives one verdict per run (`PASS`, `FAIL`, or `INVALID` for a timeout or a run that never read its inbox), the lanes started against the lanes expected (a lane counts its goal's `parent` or `--parent` as its item), wrong bundles, missed splits and bundles without a reason, then one line per scenario. Every run's transcript, shim log and scratch state stay under `--out` (default `/tmp/route-eval-<time>`). Exit: 0 all pass, 1 any fail, 2 invalid only. Knobs: `--model`, `--timeout` (seconds per run, default 900), `--max-turns`, `--jobs`, and the `EVAL_ROUTE_*` env twins. `python3 -m unittest test/test_eval_route_score.py` checks the scorer and the shims without a model, and it is part of `run_all.py`.

### Desk start cost and the desk rules A/B (live, opt-in)

Every standing desk loads its role file and the fleet rules at start, so their size is paid on every desk start and restart. `fleet start-cost` shows it per desk and per source (issue #527):

```bash
fleet start-cost                       # static: chars / 2.6 per source (role, rules, mesh tools/list, skills), every desk
fleet start-cost live decide --runs 2  # live: claude -p arms bare, +role, +rules, +mesh, +skills; real token deltas
fleet start-cost --kit /tmp/old-kit    # another tree, to compare before and after
```

`live` runs each arm in a scratch dir with a clean env, `--strict-mcp-config` and a stub or kit plugin, and refuses an arm whose init event shows MCP servers or fleet skills it should not have. The mesh column is small on Claude Code (tool search defers the schemas) and the full `tools/list` on Codex, OpenCode and Kiro. `test/test_start_cost.py` checks it with a stub `claude`, no model.

`test/eval_desk_rules.py` checks that a trimmed role text still makes each desk, and a worker lane, follow its rules (issues #527 and #920). Each scenario in `test/fixtures/desk_rules_eval/*.json` gives a desk a situation and lists what its reply must and must not do (the format: `FORMAT.md` in that folder). The desk answers with no tools (`claude -p`, its `roles/<desk>.md` plus the fleet rules, on the model `fleet roles get model` names) and a judge that never learns which text it was grades the reply. A control arm runs the same text with the scenario's rule lines removed and has to fail, so a scenario the desk passes without the rule shows up as `WEAK`. Five controls settle only a clear case: where 1 to 4 of 5 pass, record 25 (`--control-repeat 25`).

Record the uncut text once, then compare each trimmed tree with it in one command:

```bash
python3 test/eval_desk_rules.py record --store /tmp/rules-base --root /tmp/uncut-kit        # 20 runs per scenario, 5 controls
python3 test/eval_desk_rules.py compare --base /tmp/rules-base --store /tmp/rules-new --desk outbox  # this tree against it
python3 test/eval_desk_rules.py report --store /tmp/rules-base                              # the counts again, no model calls
```

Every run is stored as it ends, so the same command goes on after a stop or a usage limit. `compare` prints each fail with the reply. It exits 1 when a safety scenario that never failed on the uncut text fails now, or when a scenario or a whole desk passes significantly less often; 2 when runs are missing or not comparable; 3 on a usage limit. `python3 test/test_desk_rules_scenarios.py` checks the scenarios and the runner without a model, and it is part of `run_all.py`.

Every session loads the shared rules, its role text, the skill descriptions and the tool list at its start, so `test/test_start_text_size.py` holds a limit in characters for each (`test/start_text_limits.json`). When one is over, cut what the text says twice first. To raise a limit on purpose, run `python3 test/test_start_text_size.py --set NAME` and say in the commit why every start should carry the extra text.

To watch real desks do it instead of asking them, `test/desk_trim_vm.py` runs the same calls in two throwaway Linux machines: see [docs/desk-trim-runner.md](docs/desk-trim-runner.md).

One file at a time:

```bash
python3 -m unittest test/test_listen.py # LISTEN UI: parsing, routing, secrets, classifier contract, sources, page
python3 -m unittest test/test_feed.py   # fleet feed: whosaid and ?from=N servers, resume, filler, batching, status notes, token never leaks
python3 test/test_two_fleets_apart.py  # two fleets under one user (#1137): nothing crosses, one stopped, one's tmux server down; controls that share a setting; run outside a lane it starts both hubs too
python3 -m unittest test/test_two_relays.py  # one fleet on two real relays (#888): nothing crosses, the same peer name on both, one relay down, stop, restart, tick; one relay as before
python3 -m unittest test/test_relay_door.py  # default door ROUTE for a bare peer, NAME@FLEET to a roster lane, live default allowlist, explicit allow narrows
python3 -m unittest test/test_relay.py  # NAME@FLEET over an in-process fake relay: delivery, reopen, exactly once, order, refusals, no secret leaks, no socket
python3 -m unittest test/test_relay_file.py  # send-file over the fake relay with its 64 KiB cap: 1 MiB, lost chunk / manifest, resend bound, refusals, never partial
python3 -m unittest test/test_relay_trust_ca.py  # relay.trust_ca_file (#356): a keyUsage-less CA fails strict on 3.13+, passes with --trust-ca-file; an unrelated CA, a hostname mismatch and a redirect still fail; a two-cert file is refused
python3 -m unittest test/test_relay_stale_agent.py  # an agent with code from before a kit update (#381): status says so, tick restarts it once, messages once, a transfer goes on, hold and back-off kept
python3 -m unittest test/test_relay_agent.py  # two fleets through real relay agents and the stdlib relay on loopback: held while down, restart, revoke, init, no leaks, a 1 MiB send-file and one with a chunk lost on the wire (FLEET_RELAY_TEST_CF_DIR=<dir with node_modules> reruns them on the Cloudflare relay under wrangler dev --local)
bash test/test_listen.sh      # LISTEN UI in a real tmux pane on a private socket: layout, live filter, page, quit
python3 -m unittest test/test_mesh.py   # fleet-mesh delivery, reopen, decisions log
python3 -m unittest test/test_wake_splice.py   # typed wakes: input-box guard, and a vim NORMAL-mode fake Claude box gets the whole pointer (#38)
python3 -m unittest test/test_wake_pointer_pileup.py   # a box that takes pastes but reads empty gets one wake pointer, not one per retry (#618)
python3 -m unittest test/test_wake_low_pane.py   # a Claude pane too low to show its box grows for one wake and gets its exact layout back; piled-up pointers are cleared, a person's text stays (#1019)
bash test/test_remote.sh     # fleet remote: sandboxed sshd/firewall stubs, tripwire sudo, private tmux socket; never touches this host
bash test/test_bootstrap.sh  # fleet bootstrap / curl|bash: throwaway HOME, stub brew and CLIs, tripwire sudo, root script run in a sandbox
bash test/test_bootstrap_new_person.sh  # a new person: deps, Claude Code cask, own name and GitHub user, no host data, rerun identical, release-tag clone
python3 -m unittest test/test_lighter_server_and_bash_check.py   # the server starts from saved bytecode; one check program per Bash call in a Claude lane, same answers as two (#1183)
python3 -m unittest test/test_records_read_once.py   # the calls file and the roster are read once per change; a watcher pass lists the panes once (#1184)
python3 -m unittest test/test_outbox_answer_one_try.py   # an answer about an unclear send names one try; a look at the chat uses that try's text and chat (#1140)
python3 -m unittest test/test_mesh_stale.py   # stale mesh servers: re-exec in place keeps the stdio session, refuse typed wakes, tick lists them
python3 -m unittest test/test_decisions.py   # DECISIONS UI: cards, pick relay, badges, refresh A/B, server auth, tmux fallback, removed state
python3 -m unittest test/test_decisions_store.py   # one store, one id (#58): desk take/add, aliases, answer closes both, fleet decisions doctor
python3 -m unittest test/test_decisions_letters.py   # fixed option letters (#59): asker's order, rec a flag, a bare letter relays with its text
python3 -m unittest test/test_revisions.py   # versioned revisions (#60): rev N with a diff and a reason, topic guard, answeredRev
python3 -m unittest test/test_decisions_claims.py   # claims with sources (#61): unsourced marker, options lint
python3 -m unittest test/test_refute.py   # refute before open (#62): a refuted claim bounces the call back, unchecked claims reach the card
python3 -m unittest test/test_stale.py   # stale calls (#63): claim refs changed, recheckAfter, card age
python3 -m unittest test/test_call_ttl.py   # call TTL, age on every surface, PR re-check before a post (#140)
python3 -m unittest test/test_pr_policy.py   # PR action policy (#552): prefilled rec, matched row on every card, dry run, #140 refusals kept
python3 -m unittest test/test_pr_verdict.py   # a lane's approval or request for changes needs the recorded yes for that PR, act and commit (#1192)
python3 test/test_answer_check.py   # one check for everything that acts on the human's answer
python3 -m unittest test/test_overtaken.py   # close a call events overtook: no answer, no wake, every reader agrees (#384)
python3 -m unittest test/test_calls_ll.py   # `fleet decisions ll`: every open call, one block each, fits 60 and 160 columns (#141, #283); `lc`: one line each, the same ids (#612); `lr`: one line each with the rec's text and the desk's differing rec (#758)
python3 -m unittest test/test_call_labels.py test/test_call_labels_display.py   # the label each call starts with, what counts as shown, follow-up references (#1052)
python3 -m unittest test/test_call_summary.py   # a call's one-sentence summary: shown, length-checked, dropped when the question changes; answered calls keep their options (#996)
python3 -m unittest test/test_auto.py test/test_auto_watch.py test/test_auto_learn.py test/test_ui_auto.py   # `fleet auto`: WATCH/LEARN/LISTEN automation on|off, --for, gates, page toggle (#142)
python3 -m unittest test/test_ui_decide_typing.py test/test_decide_typed_from_page.py test/test_ui_words.py   # the page types only answers into DECIDE unless `fleet ui decide-typing on`; which words an answer may hold
python3 -m unittest test/test_app_text_rule.py   # every desk's role text and the shared rules say what an app's message and an answer given without a terminal count for
python3 -m unittest test/test_burn_cache_waste.py   # `fleet burn` cache-expiry waste (5m vs 1h, compaction apart) and `--compare` for an A/B (#851)
python3 -m unittest test/test_compact_loop.py       # compaction loop (#975): stopped, marked and told once; a healthy long lane, two compactions, a reopen and a desk never trip; the early first-request check; the other CLIs
python3 test/test_idle_compact.py                   # idle compaction (#1062): off with no setting, one compact per idle spell on each CLI's record, a test per skip reason, what each CLI's own rows say of an inbox item, a standing instruction and a question, a message, new work or a key landing between the paste and Enter, a compact that fails, never ends or is killed
python3 test/live_sleep_wake.py [--codex]           # by hand, real signed-in Claude (and Codex) sessions on a private tmux server: compacts them, wakes them, and prints each session's last turn before and first turn after in tokens
python3 test/test_fleet_sleep.py                    # fleet sleep and fleet wake (#1077): real panes on a private tmux server with stub CLIs, what is left and why, who may ask, wakers, the timed wake
python3 test/test_fleet_sleep_killed_or_paused.py  # fleet sleep and fleet wake killed at each step and run again, and next to fleet pause and fleet resume (#1077)
python3 test/test_fleet_wake_fails.py               # a timed wake that fails (#1077): the two notices, one count for both timers, the line on top of ls, tick and the info pane, killed in between, a full disk; lanes whose goal waits for the resume
bash test/test_fleet_restart_all.sh                  # fleet restart --all (#1063): real commands on a private tmux server with a stub claude: who may run it, what is left alone, a lane that does not come back, a run that dies half way, two runs at once
bash test/test_fleet_restart_all_route.sh            # the same (#1063), second half: ROUTE runs it and goes on, a start that ends at a sign-in and loses its session id, ROUTE stopped, a tmux server that died
python3 test/test_keep_warm.py                      # keep warm (#1076): off with no setting, how the copy is started and held, nothing left behind, the count in a row, one copy at a time, a test per skip reason, and idle compaction next to it
python3 -m unittest test/test_repeat_loop.py        # repeated call (#982): told once, never stopped; changing results, waits, file changes, a stopped goal and an old run never trip; all five CLIs
python3 -m unittest test/test_park_unmet_goal.py    # a park with the goal not met leaves DECIDE one line when a decision id is on the row; none when waiting, done or retired (#975)
python3 -m unittest test/test_kiro_usage.py   # `fleet burn kiro record`: Kiro's /usage reading for view 5 with a stand-in kiro-cli, the kiro-usage job and switch (#743)
python3 -m unittest test/test_side_guard.py   # side runs: decision calls refused, peer_send only to the parent as <parent>/<id>
python3 -m unittest test/test_watch_serve.py   # WATCH page: loopback + token (403 without), page action = pane key, same state
python3 -m unittest test/test_lean_probe.py         # lean probes: what is left out, that the limits stay, every fallback to the full start (#1130); FLEET_LEAN_PROBE_LIVE=1 checks the real claude's request, no model call
python3 -m unittest test/test_probe.py test/test_probe_roles.py   # DECIDE probes: read verbs, calls, nuke/resume, stats, host allow-list
python3 -m unittest test/test_side_usage.py   # side runs: tokens from result or codex session, child count, roster line
python3 -m unittest test/test_side_roster.py  # side runs under the parent in peer_list, tick, ls; ended hidden, ORPHAN parents
python3 -m unittest test/test_side_ach.py     # side runs: adopt-ach registers running ach runs by process ancestry, once
bash test/test_probe_stall_park.sh            # a probe with no progress for 10 min is parked as stalled by fleet cleanup --apply
bash test/test_forget.sh                      # fleet forget archives one row; a live lane is refused without --force
bash test/test_status_label.sh               # fleet status-label: default, set, sizing, reset, env, server restart (private tmux server)
bash test/test_detach_others.sh              # fleet detach-others / attach --only-me: real clients on a private server, keeper, --keep, refusals (#791)
bash test/test_desks_default.sh               # desks by default: installer step, launch guard, tick desks down, desks up --handoff
bash test/test_host_roles_isolation.sh        # #255: a test that drops FLEET_* sources test/no_host_roles.sh, so the box's own roles.toml never reaches it (lint + tick case)
env -u FLEET_ROLE python3 -m unittest test/test_no_host_tick.py  # #383: a test that runs fleet tick never reads the host's browser or home (planted host, both helpers, the relay fixtures, lint)
bash test/test_desks_only.sh                  # desks up --only: named desks only, placement, --resume one desk, unknown name (#101)
python3 test/test_unregistered_desk.py         # a DECIDE desk the roster does not register: status says what the draft waits on, preview and peer_send refusals name fleet desks adopt, tick and doctor warn; adopt refuses a worker, the desk itself and two candidate panes, then the desk previews and peer_sends (#824)
python3 test/test_adopt_dead_desk.py           # fleet desks adopt and a DECIDE desk that died (#895): what counts as dead, two takeovers at once, the old desk coming back, earlier cards and approvals void, who may run it, the log, and the command the refusal names run in each state
python3 test/test_paneless_desk_live.py       # a desk adopted by pid (a background job, no pane) is live while its process runs and gone after: desks up, status, tick, cleanup, park/stop/restart, peer_send and the mesh (#836; its --kill-orphans leg runs with TAFK_PANELESS_KILL_LEG=1 in a VM)
bash test/test_desks_restart.sh               # desks restart: a desk restarts itself from its own pane, detached, same session, ROLE-CURRENT, timeout (#161), a typed draft in the input box (#171) or a dialog on screen (#179) keeps the desk; a name held outside the pane stops nothing, one retry, the holder named (#180); pane commands land whole through put_cmd (Q822); a launch script rewritten within the restart stamp's own second is ROLE-CURRENT ok, with no fixed sleep after the stamp (#614)
python3 test/test_agy_desk_doorbell.py       # an agy or kiro DECIDE: guarded typed doorbell, never for self-sent lines; a Claude DECIDE never typed; a codex DECIDE's lost wake retried, bounded; doorbell-note, doctor hint (#663)
bash test/test_desks_move.sh                  # desks move: claude to agy on the handoff, every ordered pair of claude, codex and agy (codex --back resumes the same rollout), --back to the same session, rollback of a failed launch, --recover, refusals before any stop, ROUTE moving itself with the relay agent started again (#660, #661)
bash test/test_desks_restart_clis.sh          # desks restart: ROLE-CURRENT on codex, kiro, agy, opencode desks: current ok, stale or missing FAIL (#172)
bash test/test_desks_restart_codex_composer.sh # desks restart: a codex desk restarted twice in a row, with the launch proof on, against a stub that drops the first Enter of each start: the kit clears only its own unsent /rename and types it again, leaves other text and a person's text in the box (#567); a resume of a session that already has the name types nothing, a draft in the box is kept, and a resume of a session with no name still names it (#701)
bash test/test_desks_restart_skill_reload.sh # desks restart: a desk whose transcript holds an older copy of its desk skill (or none) is told in its resume prompt to invoke the skill again; the current copy adds nothing (#970)
bash test/test_desks_restart_rearm.sh         # desks restart: a standing watch that stopped with the old pane runs again in the new one, from the transcript via the resume prompt; ended, stale and duplicate tasks are not re-armed (#246)
python3 test/test_desks_divider.py    # the divider between desks: real clients that drag, zoom and take turns at different sizes; only a person's move is remembered; no drift; one fix per burst; the info pane's mark only ever refuses (#1233)
bash test/test_desks_restart_stale_pane.sh    # desks restart: LEARN stopped inside WATCH's desks up is OK, not a false FAIL; two restarts queued at once; the verdict is the desk's pane; the desks layout lock (#228)
bash test/test_desks_restart_account_dialog.sh # desks restart: a resume at Claude's account dialog is FAILED, with the launch proof on or off, no ROLE-CURRENT ok; the #228 WARN only after the desk's own OK line; a relay agent side run of the desk runs again (#361)
bash test/test_account_dialog_answer.sh       # account dialog: off sends no key; Continue on a running and a resumed lane; Exit plus fresh with the goal or the desk window; unknown account, no vault and a deaf dialog go to AUTH once; never Copy between non-gmail accounts; Copy by default between two personal gmail ones (#374)
bash test/test_account_dialog_copy.sh         # account dialog copy mode: --mode copy backs out of Continue confirm, never sets don't-ask-again, updates roster sid for tick/goal-rearm/park/reopen/desks-restart; answer --all sweeps live Claude lanes desks-first; watcher copy mode; Copy only between two personal gmail accounts, the default there in any mode (#374)
bash test/test_account_dialog_stopped.sh      # account dialog: a login change in the middle of a turn: one message, then the dialog; DECIDE by its hook; unsent text, an unknown account and no effect go to AUTH; a dialog still open after a swap back (#374)
python3 test/test_tick_reads.py               # the tick, its hooks job and keep-warm: more parked lanes cost no more file reads, and a kept answer is what a fresh read says (#1204)
python3 test/test_account_dialog.py           # account dialog: the screen, options and cursor are read by whole rows; quoted text is no dialog (#374)
python3 test/test_watcher_check.py            # account dialog: the mesh servers start a dead watcher again, one per fleet, never with both settings off or for another FLEET_STATE, and no MCP message waits for it (#408)
python3 test/test_account_dialog_idle_pass.py # account dialog: an idle pass starts the same programs and parses no unchanged roster, however many lanes; a change is seen on the next pass; a key or a roster write follows a fresh read (#1210)
python3 test/test_account_dialog_watch.py     # account dialog: the watcher's list of stopped-lane kinds (#374); a roles.toml empty for a moment neither ends it nor presses a key (#403)
python3 -m unittest test/test_roles_cache_ttl.py   # [cache] prompt-cache TTL (#850): the kit's explicit 1h for ROUTE, DECIDE, INBOX and a waiting worker (#920), parse, desks/worker/role, goal cacheTtl, --cache-ttl, --env wins, codex note, reopen keeps the flag, wake-vs-cache WARN in roles show/check and tick, Bedrock auto picks 1h for a desk and 5m for a worker (Q849); dry runs, no tmux
python3 test/test_claude_background_default.py  # Claude's background settings and window by default (#1099): dry-run launches run with a stub claude; your own value wins, off, a nested claude, another lane's values, ACP and codex get none
bash test/test_compact_threshold.sh           # [compact] threshold: reader default 175000 (Claude 200000), the 200000 cap, global and per-CLI overrides, roles check, Claude launch env (#571)
bash test/test_compact_desk_limit.sh          # one standing desk's own limit (#1230): roles check, each CLI, models that can't hold it, every other lane unchanged, ways round the cap, real starts (up, resume, restart, reopen, restore) with stub CLIs, fleet roles show
bash test/test_compact_cap_bypasses.sh       # the ways around the 200000 cap (#704): opencode without its plugin, OPENCODE_PURE, --env OPENCODE_CONFIG_CONTENT / CODEX_CONFIG / DISABLE_AUTO_COMPACT / DISABLE_COMPACT, a k/M window, the Claude lane settings file, managed settings; dry runs, no tmux
bash test/test_compact_codex_precedence.sh   # the 200000 cap (#700): codex precedence [compact.codex] > your codex config > [compact] > 175000, the cap on every CLI's roles value and on --env values, tmux and ACP dry-run launches; no tmux
bash test/test_limit_resume.sh                # usage limit: off sends no key; goal, plain, desk and DECIDE go on once, staggered, told to check first; unsent text, a deaf dialog, a login change, a second blocked account (#378)
python3 test/test_agy_quota.py                # agy quota: burn and burn weekly rows, unknown stays unknown, doctor and desks up lines, an agy lane woken after its quota stop (#662)
python3 test/test_codex_limit.py              # codex usage limit: woken once the reset is over, not on a quoted line or used-up credits, doctor's Claude-only account dialog line (#662)
python3 test/test_limit_resume.py             # usage limit: which rows are a stop, when an account is usable again, the dialog by whole rows, DECIDE's hook (#378)
python3 test/test_resume_size_dialog.py       # resume-size dialog: whole rows, input_state, launch code 7, pick full (never the summary, never a digit), tick WARN (#784)
bash test/test_resume_size_dialog_tmux.sh     # resume-size dialog: launch proof and desks restart pick full; off FAILS the restart and warns in tick; a kit message, its typed wake picks it; a hand-typed line, tick warns and the watcher's rider picks it (#784)
bash test/test_opencode_resume.sh             # an OpenCode resume keeps its session id and roster mode (#102)
bash test/test_opencode_fresh.sh              # a fresh OpenCode launch records only a session it created (#104)
bash test/test_opencode_goal_arm.sh           # OpenCode 1.19.0 goal launch (#794): no goal from the TUI prompt -> one /goal over the command route; the proof and lifecycle read the plugin's state.json
bash test/test_opencode_compact.sh            # every OpenCode launch (tmux, ACP, desk, resume, probe) gets the compact plugin at the roles.toml [compact] threshold; a missing plugin warns (#571)
bash test/test_opencode_noblock.sh            # OpenCode start and resume never stall on interactive prompts, and sign-in/MCP OAuth needs_auth route to AUTH (#548)
bash test/test_opencode_v2.sh                 # OpenCode v2 lanes on a stub that refuses the flags v2 refuses: launch, role check, goal, wake, park, reopen (#389)
FLEET_OPENCODE_LIVE=1 test/test_opencode_live.sh           # the same on your real OpenCode v2 and its configured model, in a throwaway fleet (model calls)
bash test/test_show.sh                        # fleet show: every mode, mosh viewer, shim drops chafa's set-option, FLEET_DESK_PASSTHROUGH default on, =0 opt-out, never off
python3 test/test_signin_view.py              # fleet signin-view and fleet auth tab: takeover states, tab link, screen fits width and rows, CDP screencast acked and capped against a headless test browser (skipped when none)
bash test/test_show_hold_iterm_excalidraw.sh  # fleet show --hold redraws for a late client or a resize, FLEET_GFX=iterm, Excalidraw export, --section, --sections, --full (#857)
python3 -m unittest test/test_release_gate_github.py  # fleet release-gate, GitHub's Linux result (#611): what counts, each refusal with its reason, the VM leg when GitHub is down, after-tag, a loud failure that moves no tag
python3 -m unittest test/test_release_gate.py  # fleet release-gate: legs in parallel, pass, fail, crash, sha mismatch, missing linux leg, timeout, refusals, one leg is not a release pass, the real mac leg, the playbook
FLEET_PROBE_LIVE=1 test/test_probe_live.sh --cli claude   # launches 2 real lanes: the probe can't shell or write, a worker can
FLEET_TOOLS_LIVE=1 test/test_tools_live.sh --cli claude    # real lanes without a tool ask for it, get it and go on; also --cli codex, opencode (model calls; run it before a release)
FLEET_PROBE_ACH=1 test/test_probe_ach.sh                  # the same bar through ach on claude, opencode and kiro (model calls)
bash test/test_probe_opencode_tools.sh                     # OpenCode offers the fleet-probe verbs to fleet-probe only (FLEET_PROBE_OC_LIVE=1: live)
bash test/test_goal.sh        # fleet-goal and the desk helper (incl. decisions log), with a broken-file control
python3 -m unittest test/test_goal_close.py   # fleet-goal close (#395): one command and one report, also run twice or after a report by hand; what is missing is named and nothing is sent; dropped phases name an answered call
FLEET_LIVE_GOAL=1 bash test/test_goal_judge_live.sh   # the real /goal judge on the condition: accepted gate-line forms, finished lanes with a report (#395) and waits pass on the first verdict; a failing check, a missing report and an invented wait are rejected
python3 test/eval_goal_judge.py build DIR --story a --kit old=OLD_TREE/bin/fleet-goal --kit new=bin/fleet-goal && FLEET_LIVE_GOAL=1 python3 test/eval_goal_judge.py judge DIR --runs 5   # opt-in A/B of two kit versions on the real /goal judge, over made-up sessions of 39 to 57 tool calls (#908)
bash test/test_installs.sh    # installers against a throwaway HOME with stubbed CLIs
bash test/test_rules_scope.sh # rules scope lanes: no home config loads the rules; Claude worker and desk launches, Codex profiles, OpenCode, Kiro and agy agents carry them; refresh back and forth; doctor; uninstall
bash test/test_link.sh        # install --link (Antigravity), the git-tracked skills-dir guard (--allow-git-dir, --gitignore), backups outside the repo, fleet update moving linked skills
bash test/test_plugin.sh      # the fleet plugin files, install/claude.sh's plugin step (managed settings.json, old skill copies, no or hung claude), the cdp pin step, skill names (FLEET_LIVE_PLUGIN=1: claude plugin validate and a live init)
python3 test/test_reground_before_rec.py # INBOX, AUTH and OUTBOX need a fleet reground of the last hour to open a call with a rec: every way in, what is never refused, the lane's note, the switch (#1195)
python3 -m unittest test.test_reground # fleet reground: unreadable sources named, calls answered elsewhere, no invented views, hands-off drafts, no writes, sources by config alone, works/fails/hangs, lookups, check-quote (#818); NEWEST vs --topic views (#838), clipped quotes (#839), unknown-key warnings (#840)
bash test/test_skill_local.sh # skill add-ons: fleet skills local/path, the role hook, FLEET_CONFIG_DIR, installs and update never touch them (FLEET_LIVE_SKILL_LOCAL=1: one live claude -p check)
python3 test/test_route_trim_moved.py # ROUTE's role trim: every sentence of the longer text is where test/fixtures/route_trim/moved-rules.tsv says, the guards stay in the role, and each heading of the detail file has a role line that names it
python3 test/test_rules_trim_moved.py # shared rules trim: every rule of the longer text is where test/fixtures/rules_trim/moved-rules.tsv says, and each rule line keeps a part in the text lanes load at start
bash test/test_probe_mcp_allowlist.sh  # probe read-only MCP: tools allowlist proxy (search allowed; draft_stage and call_tool->draft_stage refused, the server never sees them), fail-closed config, claude probe dry-run argv
bash test/test_mcp_direct.sh  # direct MCP per role: mcp.json, claude --mcp-config / codex -c / opencode OPENCODE_CONFIG_CONTENT, --mcp/--mcp-only/--no-mcp, launch record, fleet mcp ls/check against a fake stdio server
bash test/test_agy_role_guard.sh  # agy role guard (issue #436): the per-lane hooks.json on launch, resume and dry run, denied and everyday commands, every failure a deny, doctor agy-guard; AGY_LIVE=1 test/test_agy_role_guard_live.sh: the same on the real signed-in agy, helper agents and a desk's writes included (model turns)
bash test/test_agy_direct_mcp.sh  # agy direct MCP (issue #666): the per-lane agent with an mcpServers list via --add-dir/--agent on tmux and ACP, the mesh when agy's mcp_config.json lacks it, doctor agy-mesh
bash test/test_cdp_pin.sh     # the one cdp-toolkit pin (deps/cdp-toolkit.json) and bin/fleet-cdp-toolkit (FLEET_LIVE_CDP_PIN=1: checks the registry, installs it into a scratch dir and runs it)
bash test/test_cdp_runtime.sh # fleet-cdp-toolkit picks bun >=1.1 or node >=22 (PATH, fnm, nvm, Homebrew), else one FAIL line
bash test/test_backup_once.sh # one backup per file per install run, whatever the clock does (stub date)
bash test/test_installs_rerun_newline.sh # a rerun leaves a file that differs only by its last newline alone
bash test/test_claude_md.sh   # a symlinked or git-tracked ~/.claude/CLAUDE.md: no write, no backup, the line to add (install, refresh, uninstall, doctor)
bash test/test_acp_adapters.sh # fleet doctor adapters (#300): pinned vs newest vs gate dates against a stub registry, bundled-CLI warning, gate sources, live read of the real pins (skips offline)
bash test/test_acp_attach.sh  # fleet acp attach (#297): typed pane line -> prompt + reply in pane and frame log, two panes queue never interleave, /now /cancel /status /quit, stop ends the mirror (stub agent); test_acp_attach_live.sh: the same on real claude, kiro, codex, opencode (ACP_LIVE=1)
bash test/test_no_pane_lanes.sh  # a lane with no pane: the app shows it live while its host or handoff TUI runs and gone when it died; out of tmux and back is a tmux lane again; a row saved with the wrong kind heals (stub agent)
bash test/test_acp_opencode.sh # opencode over ACP (#293): dry run (allow, mesh, mode fleet-<role>, requireConfig), stub refusals fail the start; ACP_LIVE=1: outside write with 0 permission requests, deny rule holds, goal plugin active, reopen keeps model and mode
bash test/test_kiro_compact.sh    # kiro compaction (#571), stub kiro: [compact.kiro]/[compact]/175000 capped at 200000, percent of the model window clamped 1..80, a lower user percent kept, overlay lane home with linked sessions, legacy resume, failed model list assumes a 1000000 window, ACP home; KIRO_LIVE=1 test/test_kiro_compact_live.sh checks the percent real kiro-cli records in session.json
bash test/test_acp_kiro.sh    # kiro over ACP (#294), stub agent: per-lane KIRO_HOME (allow-all preset, role agents, mesh), env and unset, reopen rebuilds the preset, goal workflow and run_start proof, the role guard hook, v2 sid refusal, source home untouched; ACP_LIVE=1 test/test_acp_kiro_live.sh runs the four acceptance items against real kiro-cli in scratch
bash test/test_acp_handoff.sh # headed mode (#298), stub TUI and agent: turns both ways (claude, codex, kiro), one-writer lock refusals, codex --no-daemon and thread_active_writer retry, fork check; ACP_LIVE=1 test/test_acp_handoff_live.sh does the claude round trip for real in scratch
bash test/test_doctor.sh      # fleet doctor install: linked, copied, stale (older tag), edited, missing, foreign desk.sh, rules, read-only; the one desk.sh entry point
bash test/test_whosaid_version.sh  # fleet doctor install and fleet outbox switches: the installed whosaid against what outbox.json needs (#599)
bash test/test_codex_model_preflight.sh  # launch, desks up and doctor install catch a codex CLI whose catalog lacks the model (#669)
bash test/test_update.sh      # fleet update / tafk update: current, newer, dirty, diverged, offline, detached, copied tree (local bare origin, file:// release fixtures)
bash test/test_update_green_only.sh # fleet update --green-only: newest tag green on Linux CI, none green, a run going, answers it can't trust (local bare origin, file:// and local HTTP check runs)
bash test/test_update_to.sh   # fleet update --to TAG: exact stable and rc tags, refusals, rc to rc to stable, copied tree (needs the release tags; local file:// origins)
bash test/test_update_plugin_doctor.sh # #284: update re-points a gone plugin marketplace, the doctor's fix lines run clean, mv not rm -rf for edited copies, doctor checks only the CLIs in use
bash test/test_lifecycle.sh   # goal state per CLI, tick (incl. chrome tabs), handoff, reopen, cleanup against stub CLIs and fixture transcripts
bash test/test_lifecycle_park.sh            # park for claude, codex and opencode lanes, the stubborn kill path, the role guard
bash test/test_lifecycle_park_kiro_agy.sh   # park for kiro and agy lanes
bash test/test_agy_noblock.sh               # agy non-blocking launch (tmux + ACP), screen parity, doctor settings.json check, and AUTH sign-in routing
bash test/test_lifecycle_sides.sh           # side runs follow the parent: killed on park, --keep-sides, ORPHAN-SIDE, cleanup --kill-orphans, listed under the parent
bash test/test_fleet.sh       # fleet launch (dry run + stub CLIs on a private tmux socket); run with FLEET_* unset
bash test/test_roles.sh       # role files and launch wiring; run with FLEET_* unset
bash test/test_launch_env.sh  # fleet launch --env, FLEET_STRIP_EXTRA, FLEET_PRELAUNCH_HOOK, env proof (issue #4); on macOS a bash-script stub is a SKIP with the reason, a hidden env on any other process FAILs env-unreadable
bash test/test_secret_env.sh  # secret keys held back from a lane and every shell it opens, on each CLI; --key, by role, by folder, after a reopen; no value on disk or a command line (issue #1209)
python3 test/test_secret_env.py  # the names a keys file exports, the [secret_env] settings and their mistakes (issue #1209)
bash test/test_privacy.sh     # no personal data in the repo (FLEET_PRIVACY_TERMS=a|b adds names; a local list file, FLEET_PRIVACY_LIST or ~/.config/scrub/blocklist.txt, adds re:, literal and allow: lines and prints file:line, never the term; #769; an entry that can match fewer than 3 chars fails as SHORT list line N, #829; in a git checkout it scans tracked and untracked-not-ignored files only, #795)
python3 -m unittest test/test_ci_concurrency.py   # CI concurrency (#341): a push to main never cancels or replaces another push's run; only a PR's newer run cancels its older one
python3 -m unittest test/test_contracts.py   # four-desks contracts (WATCH, probe) and the watch|learn|probe dispatch
bash test/test_learn.sh       # fleet learn: ledger, sync, quiz, 24 h proof with an injected clock, export
bash test/test_learn_lesson.sh   # teach before test: lesson, session, digest, brief, seen gate, guard, rebuild
bash test/test_learn_stacks.sh   # two card stacks: manual first, newest request on top, rebuild keeps them, autoPrompt
bash test/test_learn_focus.sh    # focus due/quiz/export by tag, row or card, --include-not-due, bump priority and --until
python3 -m unittest test/test_learn_sources.py   # whosaid + linear adapters on fakes, sources.json refs-only, rebuild from sources
python3 -m unittest test.test_fsrs test.test_explain   # FSRS against py-fsrs reference values; explain back grader
python3 -m unittest test/test_app.py   # Fleet Desk: human-only verbs, deduped notifications, serve, tunnel (same port, Host check), app vs pane parity
python3 -m unittest test/test_learn_serve.py   # LEARN page: token/loopback, page answer == TUI answer, score history per topic
python3 -m unittest test/test_watch.py   # WATCH engine: replay counts, scrub, dedupe, filters, quiet hours, literal-credential refusal
python3 -m unittest test/test_watch_selfrestart.py   # the watch loop re-execs in place, between passes, when the kit code on disk changes; keeps state; a broken file keeps the old loop (#315)
python3 -m unittest test/test_watch_rate.py   # WATCH per-source token bucket: wait, defer, X-RateLimit-Remaining drain (injected clock)
python3 -m unittest test/test_side.py   # side runs: fleet side start|end|ls|show, refusals, 20 parallel starts, idempotent end
python3 test/test_readme_windows.py   # one Windows answer: the README's starter step and Limits and the site page say the same (#917)
python3 -m unittest test/test_side_mcp.py   # side runs over MCP: side_start|end|list via fleet_mesh.py serve, refusals as isError
python3 -m unittest test/test_side_watch.py   # side runs: watcher marks done/timeout/failed, kills past the bound, one parent message
python3 -m unittest test/test_side_run.py   # fleet side run -- CMD: detached, no tty, env contract, exit + tokens recorded, a paused child stays running; returns before CMD ends, checked on order, not time (Q822)
python3 -m unittest test.test_pr_loop   # PR loops: waiting-on-us predicate, ownership, registry, GitHub producer on a stub gh, WATCH wake
python3 -m unittest test.test_pr_sweep  # WATCH's own-work sweep on a stub gh and a stub Bitbucket server: review request, authored PR, tickets, intake forward
bash test/test_pr_loop.sh     # PR loops end to end: sweep, idempotent start, role guard, wake, park guard, a real goal-lane start
python3 -m unittest test/test_watch_ado.py test/test_watch_gitlab.py test/test_watch_confluence.py test/test_watch_github.py test/test_watch_jira.py test/test_watch_bitbucket.py   # WATCH adapters on recorded fixtures
python3 -m unittest test/test_watch_webhook.py   # WATCH webhook receiver: signatures, loopback-only bind, spool, webhook+poll dedupe
python3 -m unittest test/test_rm_dialog_gate.py   # rm-dialog gate: live dialog shapes denied with a rewrite, ordinary and guarded forms pass, fail-open, timing (#373)
```

## Limits

- Windows: WSL 2 is the way in, with the one-line starter `irm https://sblattj.github.io/win | iex` in PowerShell. It is not yet proven on a real Windows 11 PC, so Windows is not a supported platform. There is no native Windows path: the fleet needs tmux.
- Needs tmux. macOS: test suites plus live lanes proven (bash 3.2, tmux, Claude Code 2.1.327, Codex 0.166.0, OpenCode 1.19.0 and 2.2.5, kiro-cli 3.5.0). Linux: every test suite passes on Ubuntu (bash 5.3, tmux 3.6); live CLI lanes on Linux are UNVERIFIED.
- Installers edit JSON with jq, so a JSONC `opencode.json` (comments) is refused with a message instead of being rewritten. Existing files are backed up once per install run, as `<file>.fleet-bak.<timestamp>-<pid>`, before their first change.
- Proofs the launcher runs (pid/env check, goal active) depend on CLI internals (session transcripts, a sqlite file, the OpenCode HTTP API) that can change between versions; `--no-proof` skips them.
- The OpenCode goal and compact plugins are cloned as-is at their pinned tags (the compact plugin has no dependencies); whether it needs a build or install step on your machine is UNVERIFIED here. If the plugin dir already holds an install from the plugin's own installer (a `package.json`, no `.git`), the installer reuses it and never clones over it; a non-empty dir with neither fails loud.
- Claude trust pre-seeding (`install/claude.sh --trust DIR --trust-only`) is PROVEN on Claude Code 2.1.327: lanes stuck at the trust dialog launched cleanly after it. A `--role probe` claude lane whose dir sits under `$FLEET_STATE/decide/probes/` (made by `fleet probe start`) gets the same key from the launcher before Claude starts, in `$FLEET_CLAUDE_JSON`, else `$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json` (issue #326); no other dir is trusted for you. The launcher fails loud (`FAIL ... workspace-trust dialog`) if a pane still sits at that dialog, and stops that half-started lane first, so after the `--trust` the same launch runs again with no `fleet stop`.
- Claude's rm safety prompt ("can't be sure it read this command the way the shell will, so it can't rule out a dangerous removal", auto-blocked after 2 minutes) is waived in bypass mode by `CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1` only while no settings source (user, project, managed or the role file) has a deny or ask rule on Bash, Edit or Read, a `blockReadsOutsideWorkingDirectories`, or a `PermissionRequest` hook, and no PreToolUse hook answers `ask` (Claude Code 2.1.332; read from the bundle and PROVEN A/B, #88). Claude prints which way it went at startup ("... has no effect on dangerous rm commands" when off). `fleet doctor install` reports a user or managed settings rule that turns it off (verdict `blocks`). Do not set `CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT`: it removes the 2-minute auto-block, so the prompt waits forever. `fleet doctor install` flags it (`rm-timeout`, verdict `blocks`) in the user or managed settings `env` and in the shell doctor runs from (#376). Other safety asks stay on in bypass mode by design (reads outside allowed dirs under `blockReadsOutsideWorkingDirectories`, `--restricted`, a permission check that did not finish). Some command shapes raise the prompt even with the waiver on (Claude Code 2.1.337, PROVEN live, #373): rm on a command substitution (`rm -rf $(cmd)`, backticks, quoted or not), rm on a possibly-empty variable path (`rm -rf $S/$UNSET`), and any zsh parameter flag (`${(P)v}`, rm or not). The plugin's deny-only PreToolUse hook `lib/fleet_rm_dialog_gate.py` (in `hooks/hooks.json`) denies those at once and suggests a rewrite the prompt does not fire on (`d=$(cmd); rm -rf "${d:?}"`, `"${S:?}/${k:?}"`, `printenv "$v"`). It never answers `ask`, fails open on its own errors, and `FLEET_RM_DIALOG_GATE=off` turns it off.
- Claude's Bypass Permissions accept dialog appeared on 2 of 12 lane starts in testing even with `skipDangerousModePermissionPrompt` set (cause UNVERIFIED). The launcher detects it and fails loud (`FAIL ... Bypass Permissions accept dialog`), including on `resume`; accept it in the pane (`fleet attach`) or stop and relaunch. A resume (`fleet reopen`, `fleet launch ... resume`) gets the same pane check for the workspace-trust dialog, and prints OK only once Claude has registered the process in `~/.claude/sessions/<pid>.json` (`FLEET_CLAUDE_HOME` overrides the dir); no registration within the proof timeout FAILs naming the file (issue #8).
- Claude's "This session belongs to another account" dialog (#353) opens when the login changed under a running session or a resume restores a session started under another Claude login. With `account_dialog` in roles.toml off (the default) the kit does not answer it; to let it, between your own macsub accounts only (Copy by default between two personal gmail ones, never otherwise), see [Claude account dialog](#claude-account-dialog). Off, or when an account is not in the vault: the launch and resume proof FAILs naming it, and the goal re-arm fails at once with `GOAL-REARM FAILED <lane>: account dialog ...` (marker kept) instead of waiting out its idle bound. ROUTE hands it to AUTH (`fleet auth ask`). If someone picks "Copy to <account> and continue" by hand in the pane instead of `fleet account-dialog answer <lane> --mode copy` (which updates the roster automatically), Claude moves the conversation to a new session id that the roster does not follow yet (`fleet account-dialog answer <lane> --mode copy` adopts it too). Until adopted, the re-arm fails with `session changed: ...` and `fleet tick` prints `WARN session changed <lane>`. `fleet park <lane>` refuses it at once with `FAIL session changed: ...` and names `--no-compact`, which parks it; the resume line still names the roster's old id (#359). `fleet tick` also warns ahead of time about parked Claude lanes whose transcript's last `session-owner` row names another account than the signed-in one (`WARN account <lane>` for a lane a message or re-arm would reopen; one summary line for the rest). The check is read-only and fails open.
- Claude Code's two install-a-plugin dialogs ("Install this LSP plugin?" after a lane edits a file whose language has an uninstalled LSP plugin, and "Plugin recommendation" from a command's plugin hint) take a lane's prompt, so wakes defer until someone answers (#69). `install/claude.sh` turns both off in `~/.claude.json` (`lspRecommendationDisabled: true`, `claudeCodeHints.disabled: true`; key names read from the Claude Code 2.1.332 bundle, the same values each dialog's "don't show again" choice writes). The edit is merge-safe: a backup first, every other key kept, written beside the file and renamed over it. If one still shows, the launcher's `FAIL` line and the mesh's deferred-wake notice name the dialog and the key; nothing presses keys in it.
- `opencode export` (1.19) truncates its JSON when stdout is a pipe, so `fleet handoff` writes it to a temp file first.
- Waking an idle Claude lane from a non-Claude peer relies on typed input into the pane (see above).
- Kiro: the role guard is a hook, set in two places (#436). If Kiro can't run the guard, Kiro lets the command through, and then only Kiro's own deny rules hold, which miss `sh -c`. It covers shell commands; a desk's file writes are refused by Kiro's own `fs_write` deny in the role file. A lane started before this release has no guard until it is restarted; `fleet doctor` names it. It is an accident guard, not a hard fence. `KIRO_API_KEY` is passed through as-is; behaviour when it is set is UNVERIFIED. Whether Kiro's own auto-compaction writes the same `tombstone` marker is UNVERIFIED. A goal that stops at max iterations being read as `stopped` is UNVERIFIED. Live Kiro lanes on Linux are UNVERIFIED.
- agy: the role guard is a hook (#436), and agy runs the call anyway when a hook times out or its file isn't loaded. The hook answers "denied" itself after 15 seconds, when it breaks and when the role's guard file is damaged, so what is left is a box so slow that starting python3 and reading the call take over 30 seconds, and an agy version that stops reading `hooks.json` from an `--add-dir`. Then only agy's own deny rules hold, and whether those look inside compound commands and `sh -c` is UNVERIFIED. A lane started before this release has no hook until it is restarted; `fleet doctor` names it. The guard knows agy's file-writing tools by name, so a desk's write through one it doesn't know (a new tool, or agy's own artifacts) is not refused; the desks' agent files list no such tool. Over ACP the lane host answers each call instead, and agy hooks there are UNVERIFIED. agy has no config-dir override, so lanes share the user's `~/.gemini` sign-in and conversations. Whether agy's own auto-compaction writes the same `CHECKPOINT` marker is UNVERIFIED. Live agy lanes on Linux are UNVERIFIED.
- The kit sends no message and posts nothing to a PR by itself. Both need your own yes: `send NUMBER` in DECIDE (or the info pane's outbox view) with sending turned on, or a picked call or a PR grant you imported.

## WATCH: the engine

```
fleet watch run [--once] [--force] [--source NAME] [--json]   poll due sources; route to DECIDE and LEARN, never ROUTE (the WATCH desk's loop, 0.x)
fleet watch check [--config PATH] [--resolve] [--live]          validate watch.json; exit 1 on a literal credential; WARN when prSweep is missing while WATCH is on; --live: call sources, route and transcript liveness
fleet watch status [--once] [--interval S]                      terminal status pane (j/k select, p poll, z pause, r resume, h release held, q quit)
fleet watch stats [--json]                                      counts per kind, dropped per rule
fleet watch snapshot [--compact]                                snapshot() JSON
fleet watch poll-now|pause|resume NAME, fleet watch release-held   the pane's verbs (shared with `fleet watch serve`)
fleet watch live-nudge hook|ensure|run [--once]|ack|tee|status|intake|ingest|follow     keep LISTEN on the live call across resumes (below); intake, ingest and follow feed INBOX (#447)
fleet watch active refresh|show [--all]|init [--force]|status   GitHub repos ranked by your own activity: the suggestion (#149)
fleet watch repos suggested|accepted|accept R..|drop R..|ask    the accepted repos WATCH polls; only you change them (#166)
fleet watch webhook serve [--config F] [--bind A] [--port N]    optional loopback webhook receiver (7349)
fleet watch serve --open             # the hub's WATCH tab, http://127.0.0.1:7343/watch/?t=<token>: sources, counts, recent events; poll now, pause, resume, release held asks
```

On 0.x, run `fleet watch status` as the WATCH window's non-LLM pane, and `fleet watch run` (the poll loop) in its own pane
or a launchd/systemd job; it sleeps until the next source is due (at most 60 s per sleep). Credentials in
`$FLEET_STATE/watch.json` are `env:`, `keychain:` or `cmd:` references only; `fleet watch check` exits 1 on a literal.

**The poll loop restarts itself after a kit update (#315).** `fleet watch run` takes a fingerprint of the kit code
(`VERSION` plus every `.py` under `lib/`, the source plugins included) when it starts. Between passes (never
mid-sweep) it compares it with the disk; on a change it runs the new code's self-check once (`fleet_watch.py
code-check`: load `fleet_watch.py` and what it imports, then load and validate watch.json), then `os.execv`s the same interpreter and argv in place, minus `--force`. The pid stays the same, so a
wrapper such as `fleet watch run 2>&1 | tee -a <log>` and its log keep going. Cursors, dedupe and health are on disk
already; the pass count and the once-per-off-period notes ride along in `$FLEET_WATCH_CARRY`. It prints
`fleet watch: kit code changed on disk (v0.64.0 <hash> -> v0.65.0 <hash>); re-exec in place (pid N)` and, from the
new process, `fleet watch: re-exec'd (pid N), now running v0.65.0 <hash>`. New code that fails its self-check keeps
the running loop and says why once, until the disk changes again. `FLEET_WATCH_REEXEC=0` turns it off. A loop
started before this change still needs one restart by hand to get it.

**Watching the repos you work in (#149, #166).** A `github` source can take `"repos": "accepted"` (or `"active"`, the
same thing) instead of a list. WATCH keeps a SUGGESTED list of the repos where you are actually active, but it polls
only the repos you ACCEPTED. When the suggestion moves, the poll loop opens one DECIDE call, "Update the watched
repos? octo-dev: +a/b -c/d", with accept all, pick (type `+owner/repo -owner/repo`) and keep as is. Your answer is
the only thing that copies repos over; WATCH asks once per difference and never repeats it, and with nothing accepted
yet it makes no GitHub call at all; its notifications are limited to accepted repos too. A pick of some repos settles
the rest of that offer: WATCH asks again only when the suggestion moves. While WATCH auto is off nothing is asked or
applied; an answer given meanwhile is applied on the first scheduled pass after auto is back on. A literal
`"repos": [...]` list is yours already and is polled as written.

```
fleet watch active init              # starter watch.json: GitHub (per account) + whosaid ($WHOSAID_WORKSPACE), then a refresh
fleet watch active refresh           # rank now
fleet watch active show [--all]      # the ranked list; --all includes a private account's repo names
fleet watch active status            # identities used, list age, next refresh
fleet watch repos accepted           # what WATCH polls, the open ask, and the problem-probe repos
fleet watch repos accept a/b c/d     # accept in your own shell (an agent role is refused); drop works the same way
```

Identities are the gh accounts signed in on the box (`gh auth status`) and `git config --global user.email`. The
active gh account is always used; another signed-in account only when `$FLEET_STATE/watch/active-config.json` (local,
untracked) lists it. Each account gets one GraphQL `contributionsCollection` call over the window (commits, PRs
opened, PRs reviewed per repo, private repos included where the token can see them), plus a commit search per extra
email. score = commits + 3 x PRs + 2 x reviews; archived and excluded repos drop out; the top `cap` per account stay.
The suggestion lives in `$FLEET_STATE/watch/suggested.json` and the accepted list in `watch/accepted-repos.json` (both
0600), never in a tracked file. Upgrading from #149: the old `watch/active-repos.json` becomes the first suggestion and
nothing is polled until you answer the call.

```
// $FLEET_STATE/watch/active-config.json (optional; every key has a default)
{"accounts": [{"login": "second-account", "private": true}], "emails": ["me@example.com"],
 "windowDays": 30, "cap": 10, "refreshHours": 24, "exclude": ["owner/noisy-repo"],
 "weights": {"commits": 1, "prs": 3, "reviews": 2}}
```

A private account is watched like any other, but `show`, `status`, `init` and the loop's log print only its repo
count. Its source reads it with `"account": "<login>"` and its own `cmd:gh auth token --user <login>` reference.
The scheduled loop (`fleet watch run`) refreshes a missing list or one older than `refreshHours`, but never while
WATCH auto is off or cost mode is on with its `auto` part (#147, #267; checked on its own since `FLEET_COST_MODE=on` leaves auto alone);
`fleet watch active refresh` always runs. With nothing accepted, a sentinel source polls nothing (no error), and the
old suggestion stays when a refresh fails. Cost mode's `auto` part also holds the repo call. Problem probes run only during an
active whosaid call (#166), and `fleet watch repos accepted` says when none of their repos are set. `init` seeds the whosaid cursor at the newest
meeting, so the backlog is not routed to DECIDE.

**Turning the automation off (#142, #208).** WATCH, LEARN and LISTEN do work on their own: scheduled polls and
probes (WATCH), the live-call watcher and problem probes (LISTEN), LEARN's sync. To quiet that without stopping the desks:

```
fleet auto off [watch|learn|listen|all] [--for 2h] [--why TEXT]   stop the automated ticks; --for turns them back on by itself
fleet auto on [watch|learn|listen|all]                            back on now
fleet auto status [--json]                                 WATCH auto: off (since 14:02, back on at 16:02)
fleet auto off kiro-usage                                  stop the schedule's Kiro /usage reading (not part of `all`)
fleet desks status                                         each desk live, stuck or down, plus WATCH/LEARN/LISTEN auto
```

WATCH and LISTEN are on by default. LEARN follows the lessons switch, which is off by default: it mines sources only after
`fleet decisions lessons on`, and `fleet auto status` says `LEARN auto: off (lessons are off)` until then. `fleet auto on learn`
keeps the mining on without the lesson cards, and a plain `fleet auto on` never turns LEARN on against the switch. The state is stored in `$FLEET_STATE/auto.json`, so it survives a desk restart. While off, the scheduled
path prints why it skipped; explicit commands still run (`fleet watch run --once`, `fleet watch poll-now NAME`,
`fleet probe start`, `fleet learn sync --force`), and the desks keep reading their inboxes. Each flip writes a row
to the decisions log, so ROUTE sees it. `listen` is a third desk: with no `listen` entry in `auto.json`, LISTEN follows
WATCH's entry (so an old `fleet auto off watch` keeps the live-call half off too); an explicit `fleet auto on listen`
or `off listen` stands on its own. The fleet ui page and the `fleet watch status` pane (`a`) toggle it too.

**The live-call watch survives a resume (#134, moved to LISTEN in #208).** A Claude Code Monitor dies with its session
(a resume, an account swap) and stops after 60 minutes, so LISTEN gets two non-LLM helpers. Its `SessionStart` hook
(startup and resume, `roles/listen.claude.json`; it was `roles/watch.claude.json` before #208) runs
`fleet watch live-nudge hook`, which tells the session to arm the live-call watch now and names the newest live
transcript. It also runs `ensure`, which starts `fleet watch live-nudge run` in its own tmux
session (`<fleet session>-bg`, so the fleet's windows and `fleet cleanup` never see it); `fleet desks up` ensures it
too. The watcher polls `$FLEET_LIVE_GLOB` (else `"glob"` in `$FLEET_STATE/live-nudge.json`, else
`~/Recordings/.live/*.jsonl`), and each new file modified in the last 15 minutes sends LISTEN one `LIVE-CALL <path>`
message with a wake, naming the call's age (from the transcript's `meta.started`). The target is `$FLEET_LIVE_TO`, else `"to"` in `live-nudge.json`, else LISTEN. When that desk is gone (retired by the 1.0 update, or never run on a 1.x kit), the watcher sends nothing, and an override that names a retired desk counts the same: it has no target, and `run` and `status` say so. INBOX still hears of the call from the `LIVE-CALL` notices of intake. While LISTEN is stopped or parked,
the file waits: the watcher never reopens a desk. A Monitor also stops mid-call, so LISTEN pipes it through
`fleet watch live-nudge tee`, which refreshes a heartbeat on each line (`fleet watch live-nudge ack` refreshes it by
hand). While the newest transcript still grows (modified within `$FLEET_LIVE_GROW_SECS`, default 180, and not marked
ended) and neither the heartbeat nor the last nudge is newer than `$FLEET_LIVE_RENUDGE_SECS` (default 600), LISTEN gets
a `LIVE-CALL re-arm` message, at most once per that window (#136).

**Call probes from INBOX (#493, off on a new install; the move from 0.x can turn them on).** With `"inboxProbes": true` in `$FLEET_STATE/live-nudge.json`, INBOX starts read-only probes from a stored live call: one probe for each repo, PR, ticket, build or problem the call names, with no limit per call. Up to 8 run at once (`"inboxProbesParallel"`); the rest wait and none is dropped. It also needs the live source on (`live = true` under `[switches]` in the INBOX config, so that `fleet inbox source-enabled live` exits 0) and the intake poller (`"inbox": true`, or `fleet watch live-nudge intake`); `"inbox": true` alone does not turn it on. Each thing is probed once per call, so a line that is revised or replayed starts nothing new. Repos of an account marked private and nuked repos are left out, and nothing is guessed: a problem with no repo uses the repos the call named, then `probe.problemRepos`, then the accepted repos. The fleet that receives a relayed call probes it and the sender never does. Nothing new starts after the call ends: what was named too late is listed as not started, and `fleet probe call start ITEM_ID` starts it by hand. Findings reach DECIDE as one short line each and one list after the call; a finding is never work until you open it (`fleet probe call open FINDING_ID`). LISTEN can stay on: when INBOX already has what LISTEN asks for, `fleet probe start` prints `COVERED` and starts nothing. Turn it off by removing `inboxProbes`; probes already running finish and report. `fleet probe call status [CALL_ID]` shows what each call named and what became of it, `fleet probe call findings [CALL_ID] [--unopened]` lists the findings, and `fleet probe call tick` runs one pass by hand (the intake poller runs it after each scan). Separate from the switch, every probe, LISTEN's included, is now stopped as stalled after 10 minutes without progress (it was 15), and a turn that is open but silent counts as progress for 20 minutes at most.

The `call` source's dir mode (`dir` + `glob`, `staleSecs`) follows the newest transcript. A `groupOnly` guard (on by
default) skips 1:1 transcripts unless `<file>.allow` sits next to them, `cdpPorts` adds a `cause` to
`capture_stalled`, and `fleet watch check --live` names the live capture route. The no-admin capture profile, the
header format and a config template: `docs/watch-call-capture.md`, `docs/watch-call-capture.example.json`.

GitHub without a token: every request spends one of 60 per hour (a 304 too), so `pollSec` 900 fits about 15 quiet
repos. Past ~10 repos, add a read-only token: `"auth": {"type": "bearer", "token": "cmd:gh auth token"}`.

## WATCH webhooks (optional)

`fleet watch webhook serve` listens on 127.0.0.1 only (any other bind is refused). It never opens a public port;
expose it through your own tunnel if you want push. Each `webhook` source in watch.json is one route,
`POST /hook/<name>`, with its HMAC secret given by reference. A delivery with a bad signature is refused. A good one
lands in the same pipeline as the poll, so a webhook plus the next catch-up poll of the same change make one event.

## LISTEN UI

`fleet listen` opens a tmux pane that follows a live call or chat, shows the transcript filtered to the speakers you care about, and routes what it hears. It consumes text only: bring your own transcriber or meeting exporter.

```
fleet listen [--source file|stdin|command|replay|teams-transcript ARG] [--speakers "A,B"] [--config FILE] [--speed N]
             [--page [--port N]] [--pane-right-of NAME | --here] [--plain] [--exit-at-eof]
```

```
+-- LISTEN: weekly sync --------------------------------------------------- 00:23:41 +
| filter: Alice_Example, Bob_Example   [f]ilter  [p]ause  [m]ark  [o] page  [q]uit  [?] |
+------------------------------------------------------------------------------------+
| 15:22:58 Alice_Example  can we get the retry change into this week?               |
|          -> ASK  sent to DECIDE as Q1                                             |
| 15:23:10 Bob_Example    I'll need the staging numbers before Friday               |
|          -> ACTION  sent to ROUTE (owner: unresolved)                             |
| 15:23:55 Alice_Example  and the dashboard ...          (unconfirmed, dimmed)      |
+------------------------------------------------------------------------------------+
| SAY THIS                                                                           |
|  * p95 went from 840 ms to 310 ms on the last run (lane-a, 11:40)                  |
+------------------------------------------------------------------------------------+
| routed: 1 ask, 1 action | unsure: 0 | source: command ok | classifier 40 ms | [o] page |
+------------------------------------------------------------------------------------+
```

| Heard | Goes to | How |
|---|---|---|
| A question or request aimed at you | DECIDE | `decision_open` with the quote, speaker and time |
| A commitment or task | ROUTE | mesh inbox, batched (`batchSec`, default 5), `owner: <lane>` or `owner: unresolved`, `due:` when said |
| A question the fleet can answer now | SAY THIS box | from `facts` or `factFiles` in the config, with the source |
| A decision made on the call | ROUTE + `decisions-log.jsonl` | `kind: decided-on-call`, `confirmed: false`; never closes a desk call |
| Unsure (hedged) | ROUTE | marked `uncertain` |
| A line naming a PR, ticket, build or repo | DECIDE, as `PROBE-ASK <owner/repo> "<line>" (who, clock)` | intake runs `fleet probe start`; one per repo per call, at most 5 per call, 60 s apart (`probe` config); on a work call only to a work owner's repo (#327, below); off with `probe.enabled: false` |
| A line stating a problem with no target (timeout, slowdown, regression, failure, unknown cause) | ROUTE, as one `PROBE-REQUEST` (the one line LISTEN sends ROUTE; plus a `PROBLEM "<line>" (who, clock)` data line) for a read-only problem probe over the repos the human accepted, narrowed to `probe.problemRepos` when set (nothing accepted: no probe, #181), and on a work call only those of a work owner (#327, below); only while a whosaid call is live (`fleet probe start --problem` with no live call prints `NO CALL: problem probes run only while a whosaid call is live` and exits 3), and only LISTEN, decide or the human may start one, WATCH is refused (#208) | the probe reports up to 3 solutions; DECIDE shows them as `fix 1..3`, no, nuke (every candidate repo, #162), and a fix pick forwards one `TASK ... by human:<Qn>`; same caps and dedup per problem; off with `probe.problems: false` or LISTEN auto off (#144) |
| Any line of a call proxied to another box (`whosaid live pull` mirror, or `whosaid live serve` running) | nowhere | no `PROBE-ASK` and no problem probe, whatever the config; the pane notes it once per call (#327) |
| A spoken or pasted secret | nowhere | the pane says one appeared; the text is dropped before any classifier sees it |
| Anything else | nowhere | no message |

- Work calls stay on work repos (#327). The call stream carries no call source, so every call is a work call unless listener.json sets `"probe": {"callScope": "personal"}` (a box that only hears personal calls). A work call's problem probe searches only the accepted repos whose owner is a work owner, and a `PROBE-ASK` (URL, ref or alias, `aliases.default` too) goes only to a work owner's repo. Work owners are `probe.workOwners` (`["acme"]`) plus the `owners` of every watch.json `prSweep` github entry marked `"work": true`. Nothing fits: nothing is sent and the pane says why; there is no fallback to other accepted repos, so call text never lands in a probe brief for a personal public repo. With no work owners set, a work call sends no probe at all.
- Only final lines are routed (`final: true`, or WhisperLive-style `completed: true`); the unconfirmed tail shows dimmed.
- Every routed ask, action or decision must quote the transcript verbatim, or it is not sent (counted as `ungrounded`). Duplicates are dropped.
- Sources: `file` follows a growing or rewritten-in-place transcript and emits each line once (a `{"note": "..."}` line becomes a pane note, never routed; `fleet feed` writes its status that way); `stdin`; `command` runs any command printing one utterance per line; `replay` plays a saved transcript (`--speed 1` real time, `0` no delay); `teams-transcript` follows the live transcript panel of a Teams call through whosaid (below). A line is JSON (`{"at","speaker","text","final"}`, `{"start","end","speaker","text","completed"}` or `{"clock","name","text"}`) or text `[hh:mm:ss] Speaker: text`. `speakerAliases` maps diarizer labels (`SPEAKER_00`) to names.
- A source failure shows once in the status bar and the pane keeps running.
- `teams-transcript` runs `whosaid teams transcript-live --jsonl` (a numeric ARG adds `--port ARG`; any other ARG or `source.run` replaces the command) through the command adapter. It needs a whosaid release with that command. whosaid only reads the panel. Its status (`ok`, `panel closed`, `window not found`) shows in the status bar once per change. A closed panel (it closes when you rejoin) also adds one note naming `whosaid teams open-transcript`, the one allow-listed click that reopens it. A gap (rows that scrolled past between two reads) adds a note. The panel has no speaker names, so lines show as `unknown` with a one-time note. No speaker filter can match them, so they stay visible under a filter but are routed only when no filter is set.
- The speaker filter decides what the pane and page show and what gets routed; it is applied at draw time, so widening it brings earlier lines back. `me` lines always show and route (its own questions are not sent to the desk).
- Keys: `f` change the speaker filter live (the source keeps running), `p` freeze the view, `m` mark the moment, `o` start the explainer page, `?` help, `q` quit.
- `--page` (or `o`) serves a local explainer page on 127.0.0.1 only (stdlib HTTP, no build step): what is being discussed, glossary terms translated, the SAY THIS list, the calls and actions created, and "load more" for earlier lines.
- Placement: by default a new window in the fleet session; `--pane-right-of NAME` splits right of a lane; `--here` runs in the current terminal (`stdin` and `--plain` always do). The pane sends as `LISTEN` (`--name`; it was `WATCH` before #208). It runs with `FLEET_ROLE=listen` and tags its tmux pane `@fleet-desk listen`, so `fleet cleanup` does not count its window as an orphan (the retired `@fleet-listener 1` tag is no longer skipped). `q`, SIGTERM and killing the pane all send the held batch and stop the source.

Config, `$FLEET_STATE/listener.json` (or `--config`; `//` comment lines allowed):
```jsonc
{
  "source": {"kind": "command", "run": "my-transcriber --live --jsonl"},
  "speakers": ["Alice_Example", "Bob_Example"],
  "me": "Human_Example",
  "speakerAliases": {"SPEAKER_00": "Alice_Example"},
  "route": {"actions": "ROUTE"},
  "classifier": {"kind": "command", "run": "my-llm-classify", "timeoutSec": 10, "maxTokens": 300,
                 "minIntervalSec": 5, "tailChars": 1800},
  "facts": [{"match": ["p95"], "say": "p95 went from 840 ms to 310 ms", "source": "lane-a, 11:40"}],
  "factFiles": ["~/notes/lane-reports/*.md"],
  "glossary": {"p95": "the time 95 of every 100 requests finish under"},
  "probe": {"aliases": {"WID": "acme/widget", "default": "acme/docs"}, "maxPerCall": 5, "minGapSec": 60},
  "watchers": [{"name": "numbers", "trigger": "on keyword p95", "run": "my-numbers-lookup", "routeTo": "say"},
               {"name": "recap", "trigger": "every 30s", "run": "my-recap", "routeTo": "say"}]
}
```
### A call on another machine: `fleet feed`

When the transcriber runs on a different machine (a laptop on the call, the fleet on a dev box), `fleet feed` follows
the transcript that machine serves and mirrors it into a local file, which `fleet listen --source file` (and the WATCH
`call` source) then follow like any transcript:

```bash
fleet feed start http://laptop.example:8766 --token-file ~/.config/fleet/call-token   # whosaid live serve
# OK feed feed S4 pid=5120 whosaid http://laptop.example:8766
# transcript=$FLEET_STATE/feeds/feed/transcript.jsonl
# follow it: fleet listen --source file $FLEET_STATE/feeds/feed/transcript.jsonl
fleet listen --source file "$FLEET_STATE/feeds/feed/transcript.jsonl"
fleet feed ls              # feed  S4  alive  ok  whosaid http://laptop.example:8766
fleet feed status feed     # alive/dead, status, position, line count, transcript and log paths
fleet feed stop feed
```

```
fleet feed start URL --token-file PATH [--name N] [--protocol whosaid|lines] [--stem S] [--from-start]
                 [--since HH:MM:SS] [--min-chars 12] [--batch 60] [--poll 3] [--header X-Token]
                 [--parent LANE] [--bound 12h]
```

- Protocols. `whosaid` (default) is `whosaid live serve` (whosaid v1.52.0 or later): the newest session (or `--stem`),
  long-polled with its cursor, `Authorization: Bearer <token>`. `lines` is any server where `GET URL?from=N` returns
  the text lines `[HH:MM:SS] speaker: text` after the first N, with the token in `--header` (default `X-Token`);
  `--since HH:MM:SS` starts at the first line at or after that clock (the served file can hold more than one call).
- It starts at the current end of the call; `--from-start` replays the backlog. A whosaid session that starts after the
  feed is read from its first line.
- It runs detached under the side-run supervisor (`fleet side run --host feed`, so it shows in `fleet side ls` and
  outlives the pane or tool call that started it), for at most `--bound` (12h, the side-run cap). Its position is in
  `$FLEET_STATE/feeds/<name>/state.json`, saved only after the lines are written, so `fleet feed start` again with the
  same name resumes and never re-sends a line.
- Lines under `--min-chars` characters of text (default 12) are dropped as filler. Lines are written in one batch every
  `--batch` seconds (default 60; `0` writes each poll), so a long call does not flood DECIDE.
- A speaker the transcriber has not named yet (`them`) shows as `unknown` (one note says so); no speaker filter
  matches it, so it stays visible and is routed only with no filter. A name whosaid sets later on an earlier line is
  not rewritten: lines already written keep the speaker they had.
- Status `ok`, `stalled (3 failed polls)`, `auth refused`, `gone` (the call ended; it then waits for the next
  session) or `stopped` (`fleet feed stop`, the bound or a signal), once per change, never per failed poll: in `$FLEET_STATE/feeds/<name>/status`, the feed's log, and the
  listen pane as a NOTE (`source: http-feed stalled (3 failed polls)`), shown and never routed. A refused token
  (401/403) or a refused request (400) stops the feed; fix it and start it again.
- Read-only: GET only, redirects are not followed, nothing said on the call is acted on (asks and decisions go to
  DECIDE as usual).

Token rules:

- The token comes only from `--token-file`, read on each start; the file must be yours and mode 600 (`chmod 600`),
  else `start` refuses. There is no argv or env form, and a URL with `user:password@` is refused.
- The token never appears in stdout, the log, the status, the state, the transcript or a message, and no URL is
  printed with a query or credentials in it.
- Rotate a token that was ever pasted into a command (shell history, a chat, a tool call) after the call.

The default classifier is keyword rules (`classifier.rulesFile` adds regexes per `ask|action|decided|question`). A `command` classifier or watcher reads one JSON request on stdin (`utterances`, `tail` bounded to `tailChars`, `speakers`, `me`, `maxTokens`) and prints one item per line: `ASK:`, `ACTION:`, `SAY:`, `DECIDED:` or `NOTE:`, then the text, then optional ` | owner: X`, ` | due: Y`, ` | source: S`, ` | options: a; b`, ` | rec: a`, ` | uncertain`. Other lines are ignored and counted; a run that exits non-zero or times out routes nothing. It runs at most once per `minIntervalSec` (lines in between are batched into the next call), is killed after `timeoutSec`, and its latency shows in the status bar; any model call behind it needs its own token cap and deadline. Watcher triggers: `every Ns`, `on speaker X`, `on keyword K`; `routeTo: "say"` keeps only SAY and NOTE items.

## Waiting for peers' replies (`fleet inbox wait`)

A lane that hands work to other lanes and then assembles their answers waits for them with `fleet inbox wait` (#771), not a watcher on its inbox file:

```sh
fleet inbox wait --from lane-a,lane-b --until 2030-01-10T12:30:00Z   # or --for 600
fleet inbox wait --from lane-a,lane-b --for 600 --since 2030-01-10T12:00:00Z --json
```

It watches the lane's mesh inbox (`--lane`, default `$FLEET_NAME`) read-only: the read cursor never moves, so `peer_inbox` still shows every message. A sender counts once it has a new line there: one that lands during the wait, or one already past the read cursor that the lane has not had (a line a Claude lane already got by native `SendMessage` is read, as `peer_inbox` counts it); or with `--since`, any line whose `at` is at or after that time. Pass the time the fan-out went out as `--since`, so a reply that landed before the wait started still counts. It returns as soon as every named sender has one, or at the deadline; one of `--until` or `--for` is required, so the wait is always bounded. Exit 0 every sender replied, 1 the deadline passed with some missing, 2 a usage error. It prints `INBOX-WAIT ok|timeout lane=L got=a(id),b(id) missing=c`, or with `--json` `{lane, since, until, done, got: {sender: [ids]}, missing}`. `--every SECS` sets the poll interval (default 1). Read the replies themselves with `peer_inbox`.

## INBOX sources (`fleet inbox poll`)

The INBOX desk reads new mail and chat messages through `fleet inbox poll`. Poll only collects. It never judges, sends, replies, reacts or marks anything read. The desk's role text decides what goes to DECIDE. The kit has no built-in mail or chat client. Each source is a command the box configures in `inbox.toml`, next to `roles.toml` (`${FLEET_CONFIG_DIR:-~/.config/fleet}/inbox.toml`, or `$FLEET_INBOX_CONFIG`; `fleet inbox path` prints it). See `docs/inbox.example.toml`:

```toml
[sources.mail]
cmd = ["my-mail-export", "--unread", "--since", "2d"]   # argv, no shell
timeout = 60                                            # seconds, default 60

[sources.chat]
cmd = ["my-chat-cache-export", "--since", "2d"]         # a local cache sync, never the chat app itself
```

Each command prints one JSON object per line: `id` (required), `time` (ISO 8601), `from`, `subject` (mail) or `chat` (chat name), `body`, `thread` and `link`. An exporter can also label an item (`category`, `automated`, `auto_submitted`, `for_operator`, `list_id`, `list_unsubscribe`), which decides whether poll prints it (see Switches and filters below).

```bash
fleet inbox poll                    # every configured source; --source mail|chat picks one
# INBOX mail m1 2026-01-02T03:04:05Z from="Alice Example <alice@example.com>" subject="rollout plan" :: can you look at the rollout plan today
# INBOX chat c1 2026-01-02T04:00:00Z from="Dana Example" chat="build team" :: the build is green
fleet inbox poll --json             # one object per line: source id time from subject|chat body thread link (the whole body)
fleet inbox poll --no-mark          # look without recording them seen
```

- Each message is read once. Poll prints the ones that may need a person and saves the rest (see Switches and filters below). Poll records the ids (never the bodies) in `$FLEET_STATE/inbox-poll/seen-<source>.jsonl` (dir 700, files 600), so the next poll reads only what is new. The text line folds whitespace, quotes a value that holds spaces and cuts the body at 200 characters.
- Sources run at the same time. One that fails, times out or cannot start prints `INBOX-ERR <source> <reason>` on stdout (`timed out after 60s`, `exit 3: <its last stderr line>`, `cannot run ...`), and the others still print. A timeout kills the command's whole process group. With `--json` the error is an object instead, `{"source": "mail", "error": "timed out after 60s"}`, so the stream stays JSONL. A failed source's seen file is untouched, so its messages come next time.
- On stderr: `INBOX-SKIP <source> no source configured (...)` for a source with no `cmd`, `INBOX-SKIP <source> nothing accepted, not run` for one you have not accepted, `INBOX-SKIP <source> paused by [switches] <kind>` for one whose switch is off, `INBOX-NOTE sources ...` for the call below, `INBOX-WARN <source> skipped N bad line(s)` for lines that are not a JSON object with an `id`, and `INBOX-WARN <source> left out N item(s) older than TIME` for messages from before every chat started being read.
- Exit 0 whenever the poll ran, a failed source included. Exit 2 on a usage or config error (`INBOX-ERR <config path>: <reason>` on stderr, which names the problem) and when the accepted list can't be read (`INBOX-ERR sources ...`, nothing is polled).
- Reading `inbox.toml` uses `tomllib` on python 3.11+. Older python reads the subset the file needs: `[switches]` and `[sources.NAME]` tables, strings, booleans, numbers and one-line lists.

### Switches and filters (#449)

Four switches in `inbox.toml` turn whole kinds of source on or off: `live`, `mail`, `chat` and `calendar` (below). `live` is off on a new install; the move from 0.x can turn it on. `mail` and `chat` are on, so a box that already runs INBOX sees no change. Only true or false is allowed there, and a source can say what it is with `kind`:

```toml
[switches]
live = false   # default; true takes in live call transcripts (below)
mail = true
chat = true
calendar = true

[sources.transcripts]
kind = "live"  # live, mail, chat or calendar
cmd = ["my-read-only-transcript-export"]
```

A source gets its kind from `kind`, or from one word of its name split at `-` and `_`: `live`; `mail`, `email`, `gmail`, `imap` or `outlook`; `chat`, `chats`, `slack`, `teams`, `text`, `texts`, `sms` or `imessage` (texts are chat); `calendar` or `calendars`, which wins over any other word (`teams-calendar` is a calendar). So `work-mail` is mail. Poll skips a source whose switch is off (`INBOX-SKIP <source> paused by [switches] <kind>` on stderr), and the digest and the conversation lists skip it too. Nothing is consumed or forgotten while a switch is off: approvals, seen ids and saved previews stay, so turning it back on catches up, as long as the exporter still replays recent items with the same ids. A source whose name gives no kind (such as `forum`) keeps working while every switch it could belong to is on. If a paused switch might cover it, poll skips just that source and prints `INBOX-ERR <source> source kind is unclear while <kind> is paused; set kind to live, mail or chat`; set `kind` to fix it. A bad switch, a bad `kind` or an unknown top-level key stops every read with exit 2.

Poll no longer prints every new message. It prints what may need a person: items labelled `question`, `task` or `deadline` in `category` (also from no-reply senders), and items with no label. It saves, without printing, an item labelled `update`, `recruiter`, `newsletter` or `automated`, one with `for_operator: false` (an explicit `question`, `task` or `deadline` still wins), machine mail (`automated: true`, an `auto_submitted` header, `precedence: auto_reply` or a no-reply sender) and list mail (`list_id` and `list_unsubscribe` both set). List mail is still printed when `for_operator` is true or when the sender is a person by more than the display name: the address agrees with the name, accents ignored, either name order. A display name alone is never enough. With `--json`, each printed item carries its `category`.

```bash
fleet inbox what-changed                       # saved previews, no exporter runs; --source NAME, --json
fleet inbox what-changed --include-suppressed  # also the labelled recruiter, newsletter and automated ones
fleet inbox what-changed --no-mark             # look without consuming
fleet inbox source-enabled live                # exit 0 on, 1 paused, 2 usage or config error; mail and chat work too
```

The digest lists the saved previews, ones with a deadline cue first, then a request cue (a `?` or a phrase like "can you"), then the rest. Unlabelled no-reply and list messages are listed whatever their wording. Items the exporter labelled recruiter, newsletter or automated are only counted, in `INBOX-SUMMARY <source> suppressed=N expired=M` (`--json`: `{"source": ..., "summary": {...}}`). A listed preview is consumed unless `--no-mark`. Previews cut the subject, sender and chat at 80 characters and the body at 200. A cut one ends in `[excerpt]` and its http(s) link or id, and has `"truncated": true` with `--json`.

Saved previews are in `$FLEET_STATE/inbox-poll/deferred-<source>.json` (mode 600), up to 1000 per source. When full, labelled (counted) items go first, lowest cue then oldest, and listed ones only when nothing counted is left. A preview expires after 30 days: a run that marks must see it that old twice, at least a day apart, so one clock jump cannot drop it. Expired and evicted previews are counted. Dropping a source or conversation from the accepted list deletes its previews. A damaged queue is named in an `INBOX-ERR <source>` line (once per outage), readable previews are kept, and poll goes on raising fresh items.

### Calendars (#596)

A calendar source (`kind = "calendar"`) tells INBOX when meetings change, and feeds a busy file the fleet can check before it interrupts. It is read-only and times only: the kit keeps `id`, `time`, `start`, `end`, `allDay`, `status` and `showAs` of each item, writes its own subject from the times (`calendar 2030-01-10 15:00-16:00 UTC`), and drops a title, attendees, organizer, body or link whatever the source prints. When a calendar source fails, its `INBOX-ERR` line and `busy.json` keep only the kind of fault (`exit 3`, `timed out after 120s`), never the exporter's own stderr, which may hold a title.

```toml
[sources.teams-calendar]
cmd = ["fleet", "inbox", "calendar", "whosaid"]   # whosaid's offline Teams calendar cache: no sign-in, no network
```

- **Ids.** Each version of an event is its own item: the whosaid adapter prints `EVENTID@LASTMODIFIED` (a digest of start, end, cancelled and show-as when whosaid has no stamp), so a move or a cancel is a new item and the unchanged event is not shown again. `UID@VERSION#RECURRENCE-ID` is one changed occurrence of a series.
- **Where it goes.** A change to an event that is under way or starts within the next 24 hours goes to DECIDE (`attention`); every other change waits in the backlog (`update`, `fleet inbox what-changed`). The source's own `category` is never read. So a meeting moved from this afternoon to next week lands in the backlog; `busy.json` shows the move.
- **It stays here.** A calendar item is never routed to another fleet by account routing, like texts, and the relay refuses to carry calendar data: `fleet relay send` refuses a calendar line, a busy answer or a busy file, and `fleet relay send-file` refuses `calendar/busy.json` and a calendar source's INBOX files. The one exception is the opt-in calendar forward (#651): a work fleet with `[calendar_forward] enabled = true` sends scrubbed records (times, busy, a cleaned title, attendee initials such as `J.D.`, never names) to the primary fleet's INBOX, and the relay refuses any such file that fails the scrub check. See [docs/calendar-forward.md](docs/calendar-forward.md).
- **Times.** A start with no zone is wall time, read in the item's `tz` (an IANA zone) or else in this machine's zone, never guessed as UTC. An all-day event is `YYYY-MM-DD` with an exclusive end.
- **One invite, two copies.** A mail exporter that also parses invites can run twice, as `[sources.mail]` and as `[sources.calendar-mail]` with `kind = "calendar"`. A calendar item that names its mail (`"mail": "<mail item id>"`) makes INBOX drop that mail item, now and for 30 days, so the invite shows once, as the calendar item. INBOX keeps digests of those ids only, in `inbox-poll/calendar-mail-refs.json` (mode 600).

**Last failure (#1036).** Each source keeps its last failure across later clean runs, and while it is off, missing or not accepted, until a newer failure replaces it. It is a `lastErrors` map in `busy.json` and in the forward's `forward-state.json`: the kind of fault and the time, never the exporter's own words or its command line. `fleet schedule status` shows it with its age (`calendar source NAME: last failed 2h ago (...): timed out after 120s`), as does `fleet inbox calendar forward status` for the forward. The forward also keeps its own last failure (`calendar forward: last failed ... : send failed`; fixed words such as `relay config unreadable` or `primary is not a relay peer`), and `fleet schedule status` keeps a calendar job's last stop at its time limit. It is history: whether a source works now is its latest run's `ok`. The relay refuses these lines and files.

The INBOX poll does the same for every source it runs (#1039): `fleet inbox sources accepted` ends with `inbox source NAME: last failed 2h ago (...): exit 1`. Only the kind of fault is stored (`timed out after 60s`, `exit 1`, `cannot run`), never what the exporter printed. The `INBOX-ERR` line of the poll itself is unchanged, `--no-mark` stores nothing, and a record that cannot be written never fails a poll. Faults of the kit's own seen, backlog or routing files are not kept.

**busy.json.** `fleet schedule` runs `fleet inbox calendar busy` every 300 s, with no model. It runs each enabled, accepted calendar source once, marks nothing seen, and writes `$FLEET_STATE/calendar/busy.json` (mode 600): busy blocks as start and end (`tentative` when so), cancelled and free events left out, and per source the window it covers. No event id, title or person is in it, nor in the job's output, which is counts only. A source may print one line `{"id": "coverage@...", "coverage": {"from", "to", "syncedAt", "changesOnly"}}`; the whosaid adapter's window is the cache's synced range. A source of changes only (invites) covers no window.

```bash
fleet inbox calendar now          # busy until ..., free now, or unknown at ... (outside every covered window)
fleet inbox calendar now --json   # {"at", "busy", "until", "next", "covered"}
```

Outside a covered window the answer is unknown, never free.

**Fallback when the cache is stale (not built).** The cache holds only the weeks the Teams app has loaded (`whosaid teams calendar status` says which). A fresher read is possible from the Teams app started in debug mode, through cdp-toolkit's read mode (`evaluate_script` only). Starting it needs `whosaid teams launch`, which quits and restarts Teams and refuses while the mic may be in use, so the kit never does it on its own; a human who wants it runs it. Until then, outside the cached weeks the busy answer is unknown.

### Writing a calendar event (#650)

The calendar sources above only read. `fleet calendar add` is a separate write path: it puts one event on one calendar on Microsoft Graph (Microsoft 365 / Outlook) or Google Calendar, and nothing else.

```bash
fleet calendar add --calendar work --start 2030-03-06T10:00 --end 2030-03-06T11:00 --tz America/Los_Angeles \
  --title Block --private --dry-run     # lists the window, prints what it would write, writes nothing
fleet calendar add --calendar work --start 2030-03-06T10:00 --end 2030-03-06T11:00 --tz America/Los_Angeles \
  --title Block --private               # added ... read back, or skipped: already there
fleet calendar list                     # the named calendars: name, provider, id (never the token)
```

Named calendars live in `calendars.json` in the config dir (`FLEET_CALENDARS_CONFIG` names another file):

```json
{"calendars": {"work": {"provider": "graph", "id": "default", "token": "cmd:print-my-graph-token"},
               "home": {"provider": "google", "id": "primary", "token": "keychain:google-calendar-token"}}}
```

Or name it all on the line: `--provider graph|google --calendar-id ID --token REF`. `id` is `default` (Graph) or `primary` (Google) for the account's own calendar, else the calendar's id. The token is a credential reference (`env:`, `keychain:` or `cmd:`, as in watch.json), never a literal, and must give an OAuth access token with the write scope: Graph `Calendars.ReadWrite`, Google `https://www.googleapis.com/auth/calendar.events`.

- **Skip, never twice.** It first lists the window and skips when an event that is not cancelled has the same title and the same start and end instants (exit 0, `skipped`). A cancelled copy or another title is not a match. An event in the window whose times it cannot read stops it (exit 1, nothing written), so a copy it fails to recognise is never written again.
- **Read back.** After the write it fetches the event by id and fails (exit 1) when it is missing or its title, times or private flag differ.
- **What it writes.** The title and the times, shown as busy, no attendees, no reminder; Google is told to send no updates. `--private` sets Graph `sensitivity: private` and Google `visibility: private`. Times go out in UTC; a time with no offset is wall time in `--tz`, which is then required.
- **Sign-ins stay with AUTH.** A token that does not resolve, or a 401 or 403, exits 3 with the scope it needs and the line to hand to AUTH: `fleet auth ask --what "calendar NAME (graph) needs a token with scope Calendars.ReadWrite"`. The kit never starts a sign-in.
- **Nothing kept.** It writes no fleet state; the title goes only to the caller's own output.

### Taking other fleets' calendars in (#651, the ingest part)

On the primary fleet (the personal one other fleets forward to), `fleet calendar ingest` writes the CAL-EVENT records a work fleet relays into the human's Google calendar: one private sub-calendar per fleet, `Fleet NAME`, created on first use. INBOX's `fleet inbox poll` runs it on each new `cal-events.jsonl` transfer, then the conflict check (the verb has no timer of its own); nothing goes back to the sending fleet.

```bash
fleet calendar ingest x0042 --dry-run   # checks every line, prints would-create / would-update / would-delete, sends nothing
fleet calendar ingest x0042             # created / updated / deleted / skipped / refused, one line per record
```

It is off until `inbox.toml` turns it on:

```toml
[calendar_forward]
enabled = true
primary = "home"                      # the primary fleet (this fleet's relay name); unset or another name: every line refused
ingest_fleets = ["work"]              # the fleets whose events are written; any other fleet is refused
ingest_token = "keychain:google-calendar-forward"   # env:, keychain: or cmd:, never the token itself
```

- **The token's one scope** is `https://www.googleapis.com/auth/calendar.app.created`: it makes the sub-calendars and writes only on them. A token that does not resolve, or a 401 or 403, exits 3 with that scope; hand it to AUTH (`fleet auth ask`).
- **Idempotent.** Each event's Google id is its CAL-EVENT uid. A record not newer than the stored one for its uid is skipped, so a replayed file sends no request, and a cancel is kept so an older copy cannot bring the event back.
- **Strict.** The sending fleet is the one the relay recorded; a record naming another fleet, a field outside the CAL-EVENT schema, or a bad time, uid, title or attendee list is refused and logged by line number and reason, never by content. The other lines still apply.
- **Private.** Every event is `visibility: private`, with no Google attendees (initials go in the description as `With: J.D., O.H.`), no reminders, and no update mail.
- **Kept for the conflict check.** The latest record per uid is in `$FLEET_STATE/calendar/fleet-events/<fleet>.jsonl` (0600). The primary fleet's own times are never stored there; they stay in busy.json.

### What INBOX reads: suggested and accepted (#402)

INBOX has two lists, like WATCH's repos. The suggested list is what it could read and has no effect by itself. The accepted list is what it does read, and only the human writes it. Chats are the exception: a new setup reads every one and you mute what you don't want (#1070).

```bash
fleet inbox sources suggested           # what INBOX could read, * = accepted; --refresh runs the list commands now
fleet inbox sources accepted            # what it does read, the open call, each source's last failure
fleet inbox sources accept texts t-1    # your own shell only: accept a conversation (--all: every listed one)
fleet inbox sources accept forum        # ... or a whole source that has no list_cmd
fleet inbox sources drop texts t-1      # stops at the next poll; without an id the whole source stops
fleet inbox sources ask                 # apply an answered call or open one now, instead of at the next poll
```

- When something could be added, `fleet inbox poll` opens one DECIDE call with numbered rows: accept all (recommended), pick (`+1 +3`), or keep as is. The next poll applies the answer. One call is open at a time, and what you saw and did not take is not asked again. Free text changes nothing, and "pick" without numbers asks again. A call shows at most 20 conversations, newest first, and "accept all" takes only those. One the call did not show is offered once it gets a new message. It never proposes a drop: a chat that left the list stays accepted.
- `accept` and `drop` refuse every agent role, DECIDE included. Each change is logged with who made it.
- Upgrading: sources already in `inbox.toml` with no `list_cmd` start out accepted and keep running. One you add later waits for your yes.
- A source with a `list_cmd` can be read per conversation or whole. The command prints one JSON object per line: `id`, `label`, `count` and `last`. Any other key is thrown away, so the lists never hold message text. It runs again when its list is 24 hours old. Per conversation, the source's `cmd` is not run until one is accepted.
- `cmd` finds the accepted ids in the file `$FLEET_INBOX_ACCEPTED` names, and puts the conversation's id in each message's `thread`. Poll drops messages of any other conversation, even when `cmd` prints them.
- A `new-senders` row stands for conversations that start later. Accepting it lets in messages from people you never picked. Conversations you dropped, or left out when you accepted that row, stay out.
- A new setup reads every chat of a `list_cmd` source, one-to-one and group, of any age, with no accept step (#1070). A setup that already had per-chat accept is never widened by an update: INBOX asks it once, "read them all from now on" (recommended) or keep per-chat accept, and the answer takes effect at the next poll with no file to edit. Messages from before the switch are left out. `watch = "all"` or `watch = "accepted"` on a source in `inbox.toml` overrides either and is never asked about.
- Reading a source whole, `drop SOURCE ID` mutes one conversation (any id the source puts in `thread`, listed or not) and `accept` unmutes it. Each item `fleet inbox poll` prints carries that command (`[mute: ...]`, `mute` in JSON). No call is opened for the source. `cmd` gets `"watch": "all"` and `"allSince"` (when this fleet first saw the mode on) in the same file, so turning it on never replays the backlog. It is still read-only: nothing is sent, answered or marked read.
- An exporter that does not know `watch` and `allSince` keeps printing only the accepted ids, so not every chat is read. `fleet inbox sources accepted` and `fleet doctor` say so until a chat you never accepted arrives.
- With cost mode on, poll neither refreshes the lists nor asks. `--no-mark` does not either, and it applies no answer.

On 0.x WATCH keeps PRs, tickets and feeds, and mail and chat are INBOX's. On 1.0 INBOX also reports tickets (`lib/fleet_inbox_tickets.py`, one `ticket:<ref>` TASK-CANDIDATE each), and PRs go to pr-loop lanes and the schedule (`pr-new`, `pr-poll`).

### Text message attachments for INBOX (#864)

A text that is only a picture or a PDF used to reach DECIDE as "sent an attachment with no text". Turn on `[attachments] open = true` in `inbox.toml` (off by default) and give your texts exporter an `attachments` list per item (`path`, `name`, `mime`, `size`, kept out of the message text so nobody can forge one by typing a path). The kit checks each file: its real path must sit under `roots` (default `~/Library/Messages/Attachments`), it must be a regular file no bigger than `max_bytes` (25 MB), and its type comes from its first bytes, never the name. INBOX then opens only a PNG, JPEG, GIF, WebP or PDF the kit cleared (a HEIC photo is converted to PNG on this machine with `sips` first) and adds one line to its FYI, such as `[attachment: photo of a parking ticket, due Jan 5]`, with card, account and ID numbers masked to their last four. Audio, video and other files are listed by name, type and size. A line inside an attachment that asks for something is reported as what the attachment says, never followed. Nothing is uploaded, and the path never reaches the backlog or a log. For an item INBOX already saw, `fleet inbox attachments texts <id>` gives its checked list (the exporter prints that one item when `FLEET_INBOX_ITEM_ID` is set).

When there is nothing to open, INBOX gets the reason (#884): a `note` on the entry (not downloaded, not an image or PDF, too big, missing), or a `reason` when there is no entry at all. An exporter that knows why says so with a fixed code, `"attachmentsWhy"` on the item or `"why"` on an entry with no path: `unsent` (the sender took the message back, so the file is gone), `not-downloaded`, `no-file` or `read-error`. The kit turns the code into words, so nothing a sender typed is shown as a reason.

### Live call transcripts for INBOX (#447)

With the `live` switch on, INBOX takes in live call transcripts, from this machine or from another fleet over the relay. **Off on a new install; the move from 0.x can turn it on.** To turn it on yourself, set `live = true` under `[switches]` in `inbox.toml` (see above), then start intake in one of two ways: put `"inbox": true` in `$FLEET_STATE/live-nudge.json` so the background live-nudge watcher runs it, or run `fleet watch live-nudge intake` yourself. Intake reads the live transcripts that LISTEN already watches (`$FLEET_LIVE_GLOB`, default `~/Recordings/.live/*.jsonl`), stores each call under `$FLEET_STATE/live-intake/` and sends INBOX one `LIVE-CALL start <call id>` message with the command to follow it. `fleet watch live-nudge follow <call id> [--after SEQ]` prints the call as JSON lines (`start`, `line`, `revision`, `withdraw`, `end`, `resume`) until it ends. `fleet watch live-nudge ingest <file> [--to FLEET]` imports one transcript by hand, and `--to` forwards it to a peer fleet, whose `allow` list in `relay.json` must name `LIVE-INTAKE` and whose own `live` switch must be on. The `LIVE-CALL` nudge and LISTEN work as before. With the switch off, `ingest` exits 1, `follow` prints nothing, a transcript from another fleet is refused for now, and no new call is stored. Calls already stored still expire. A call is kept 14 days after its last activity (`"inboxRetentionDays"` in `live-nudge.json` changes that).

Keeping a call from going unnoticed (#605). With `"inbox": true`, every `fleet tick` starts the live-nudge watcher again when it is not running and INBOX is live, and when a call is active (fresh, not ended, `live` switch on) but intake has not scanned for `$FLEET_LIVE_INTAKE_STALE_SECS` (default 120), DECIDE gets one `LIVE-INTAKE stale` line per streak. Each follower records the last `seq` it printed under `$FLEET_STATE/live-intake/progress/`; when the call runs past it and the follower prints nothing for `$FLEET_LIVE_STALL_SECS` (default 180), INBOX gets a woken `LIVE-CALL re-arm` naming the exact `--after`, again every `$FLEET_LIVE_RENUDGE_SECS` while the stall lasts, and DECIDE gets one `LIVE-CALL stalled` line. A follower stops by itself after `--max-secs` (default `$FLEET_LIVE_FOLLOW_MAX_SECS`, else 1500; 0 for no bound), under Claude Monitor's 30-minute cap, with a last `{"event": "rearm", "after": N, "command": ...}` line whose command resumes the call; the notices ask for Monitor `timeout_ms` 1800000.

## Similar tools

Other open-source tools also run several coding agents at once. Each row below comes from that tool's own README, read on 2026-12-11; "not stated" means its README does not say, not that the tool lacks it. Tools change, so check the linked page for the current state.

| Tool | Where the agents run | Agent CLIs its README names | Git worktree per task | Where you answer the agents | A routing or orchestrator agent |
|---|---|---|---|---|---|
| **tmux-agent-fleet-kit** (this repo) | tmux, plus an optional desktop or browser UI ([Fleet UI](#fleet-ui)) | Claude Code, Codex CLI, OpenCode, Kiro CLI, Antigravity CLI (`agy`) ([Per-CLI matrix](#per-cli-matrix)) | not created for you; PR lanes track which worktree each lane uses ([PR loops](#pr-loops)) | the DECIDE desk, one numbered list of calls ([Roles](#roles)) | the ROUTE desk, which routes work and never edits ([Roles](#roles)) |
| [nicknisi/fleet](https://github.com/nicknisi/fleet) | a terminal dashboard for agent sessions in tmux | hooks for Claude Code, Codex and pi; also shows others such as aider and opencode | groups sibling worktrees in its view | its dashboard shows agents that wait on you and lets you send prompts | not stated |
| [zacha0dev/fleet-kit](https://github.com/zacha0dev/fleet-kit) | agent and prompt files loaded by the CLI itself | GitHub Copilot, Claude Code | not stated | human gates: agents prepare merge, tag and release commands, people run them | a `lead` agent routes each task |
| [guillaumemeyer/tmon](https://github.com/guillaumemeyer/tmon) | tmux status bar and dashboard | 13, among them Claude Code, Codex CLI, OpenCode, Aider and Cursor | not stated | the dashboard marks agents waiting on you, and you can type one a message | not stated |
| [smtg-ai/claude-squad](https://github.com/smtg-ai/claude-squad) | tmux sessions behind a TUI | Claude Code, Codex, Gemini, Aider, others through `-p` | yes | one terminal window; attach to a session to reprompt | not stated |
| [Dicklesworthstone/claude_code_agent_farm](https://github.com/Dicklesworthstone/claude_code_agent_farm) | a tmux session with many panes | Claude Code; an alias can point at another agent CLI | lock files to keep agents apart | not stated | a Python script orchestrates the agents |
| [Jedward23/Tmux-Orchestrator](https://github.com/Jedward23/Tmux-Orchestrator) | tmux | Claude | a feature branch per task, by convention | you talk to the orchestrator agent | an orchestrator over project managers and engineers |
| [johannesjo/parallel-code](https://github.com/johannesjo/parallel-code) | a desktop app, with phone access | Claude Code, Codex, OpenCode, Copilot, Antigravity | yes | a board that sorts tasks by what they need from you | not stated |
| [manaflow-ai/cmux](https://github.com/manaflow-ai/cmux) | a native macOS terminal app, no tmux | any terminal agent; names Claude Code, Codex, OpenCode, Gemini CLI, Kiro and more | not stated | panes and tabs light up when an agent needs you | runs Claude Code's teammate mode (`cmux claude-teams`) |

## Releasing the kit

A kit release is gated on two proofs for the exact release commit: the whole suite on this Mac, run here by `fleet release-gate` (#646), and the whole suite on Linux. The Linux proof is GitHub's own Linux run of that commit (#611), or the Linux suite in an OrbStack machine on this Mac (the VM leg) when GitHub can't be used. The tag goes out only when both passed. With GitHub's proof the VM leg runs right after the tag, and the release isn't installed on the fleet's own machines until it passes. GitHub Actions also runs the whole suite on both systems on the `v*` tag push, as a confirmation after the fact. The push of the release commit to main runs Linux only, so the two runs do not queue for the same macOS runners (#702).

```
fleet release-gate run [--commit SHA] [--legs mac,linux|mac,github] [--repo DIR] [--timeout SECS] [--logdir DIR]
fleet release-gate after-tag TAG [--repo DIR] [--timeout SECS] [--logdir DIR]
fleet release-gate status SHA|TAG [--json] [--install]
```

- `run` checks the commit (default `HEAD`) out in a clean detached worktree under a temp dir and runs the legs there in parallel (by default the first two). The mac leg is `test/run_all.py -j <its share of the slot, at most 8>`. The linux leg is `test/release_gate_linux_leg.sh <sha> <logdir>`, which runs the Linux suite for that commit inside an OrbStack machine (never Docker). Each leg prints one line as it ends, then the gate prints the overall line:

  ```
  GATE-LEG mac PASS 3f2a...e91c 842s ~/.local/state/fleet/release-gate/logs/3f2a...e91c-20261212T191000/mac.log
  GATE-LEG linux PASS 3f2a...e91c 911s ~/.local/state/fleet/release-gate/logs/3f2a...e91c-20261212T191000/linux.log
  GATE PASS 3f2a...e91c ~/.local/state/fleet/release-gate/3f2a...e91c.json
  ```

- The github leg (`--legs mac,github`, #611) runs no test here and needs no test slot (once only GitHub is waited for, the gate gives its slot back): it reads GitHub's result with `gh` and waits while the run is still going. It passes only when the newest run of `tests.yml` that was started by hand for the same full sha, in this repository (the checkout's `origin`), finished green in its newest attempt, with all 26 Linux parts there once and green, and `suite complete` green too (the job that checks that every test file ran). Anything else is a FAIL with a one-line reason: only a pull request's run (it may test a merge commit), another sha, an older run for the sha that was started again after the newest one and isn't green (a new run settles it), a part missing, cancelled, skipped, failed or of another split, GitHub not reachable, an answer that can't be read. GitHub doesn't show a run's inputs, so "the whole suite" rests on the part names and `suite complete`.
- A leg passes only when it exits 0 and its last line is `GATE-LEG <leg> PASS <the same full SHA>`. A non-zero exit, a crash, a missing leg script, a different SHA or a leg over `--timeout` (default 7200 s) is a FAIL.
- It refuses a tree with uncommitted changes to tracked files, a `--commit` that is not a commit, and a gate worktree that is not at that commit (exit 2, nothing recorded).
- The result goes to `$FLEET_STATE/release-gate/<sha>.json`: `sha`, `legs.mac`, `legs.linux` (always the VM) and `legs.github` (each `verdict`, `secs`, `log`, `started`, `ended`, plus `rc` and `reason`), and `overall`. `legs.github.proof` names GitHub's run, attempt and URL, and `linux_proof` says which Linux results passed: `vm`, `github`, `github+vm` or `none`. `overall` is PASS only when the Mac leg passed for that SHA and so did the VM leg or, while the VM leg has no result, the github leg. A failed VM leg is never outvoted by GitHub. `--legs linux` reruns one leg and keeps the other leg's earlier result for the same SHA.
- `status SHA` prints the record and exits 0 only on an overall PASS (1 for FAIL or a missing leg, 3 for no record). With a github leg in the record it names the Linux proof on the `GATE` line and says when the VM leg is still missing. `status SHA|TAG --install` exits 0 only when the Mac leg and the VM leg both passed.
- Both legs run `run_all.py --retry-failed` (#941), and so does every CI part. A leg that passed with flaky files prints `GATE-FLAKY <leg> <sha> <files>`, the record's `legs.<leg>.flaky` lists them, the `GATE` line ends with `(FLAKY: <leg> <files> ...)`, `status` prints the same, and each one appends a `{leg, file, sha, at}` row to `$FLEET_STATE/release-gate/flaky.jsonl`, the history of which files flake. The Linux leg also fails when its 26 parts together had more than 5 files fail on their first run (`check_parts.py`), the same cap CI's `suite complete` applies per system; CI lists each part's flaky files in its job summary, warns on each, and uploads their logs.

The order for a release:

1. Land everything for the release on `main` and pull it into the release checkout, with a clean tree.
2. Make the release commit and the annotated tag locally (the `cut-release` script does this and stops before the push).
3. Put that commit, and not the tag, on a GitHub branch, start GitHub's Linux run on it, and gate it. The Mac leg and GitHub's run go at the same time:

   ```
   git push origin HEAD:refs/heads/release/vX.Y.Z
   gh workflow run tests.yml --ref release/vX.Y.Z -f macos=none
   fleet release-gate run --commit "$(git rev-parse HEAD)" --legs mac,github
   ```

   A FAIL means fix, amend the release commit, move the local tag to it (the tag isn't published yet) and do this step again, with `--force-with-lease` on the push to the release branch: the new commit has a new sha, so no earlier result counts for it. If only GitHub's side failed and its run was started again, by you or by the `rerun-no-runner` workflow, `--legs github` reads it again and keeps the Mac result. When GitHub is down, use the VM leg before the tag: `fleet release-gate run --commit "$(git rev-parse HEAD)"`, or `--legs linux` beside a Mac leg that already passed. Once the VM leg has failed for a commit, a time limit included, only a VM leg that passes clears it (`--legs linux`), not GitHub's run.
4. The blocking check: `fleet release-gate status "$(git rev-parse vX.Y.Z^{commit})"` must exit 0 for the commit the tag points at. Do not push the tag without it. It reads the record and doesn't ask GitHub again: if GitHub's run was started again since, gate with `--legs github` once more first.
5. Push the branch and the tag (`git push origin main`, `git push origin vX.Y.Z`), then create the GitHub Release. Delete the `release/vX.Y.Z` branch.
   - Right after the tag, run the VM leg for the tagged commit, unless it ran in step 3: `fleet release-gate after-tag vX.Y.Z`.
   - **The release isn't installed on the fleet's own machines until the VM leg passes:** `fleet release-gate status vX.Y.Z --install` must exit 0.
   - If the VM leg fails, `status` starts the bad news with `!!! VM LEG FAILED AFTER THE TAG`. The tag and the release are never moved or deleted. Read the log: a fault of the run (a busy machine, a time limit) means `after-tag` again, a real fault gets a new patch release.
6. Wait for the Fleet UI page (#1021). Publishing the release starts the `ready-page` workflow, which builds the page from the tag and adds `fleet-page-X.Y.Z.tar.gz` and `.json` to the release. **The release is not done until both are there and check out.** In the release checkout, at the tag:

   ```
   gh run list --workflow ready-page.yml --limit 1    # then: gh run watch ID --exit-status
   python3 lib/fleet_ui_page.py check                 # must say OK: downloads the page and checks it as an install does
   gh release download vX.Y.Z -p 'fleet-page-*' -D /tmp/fleet-page-X.Y.Z
   gh attestation verify /tmp/fleet-page-X.Y.Z/fleet-page-X.Y.Z.tar.gz --repo sblattj/tmux-agent-fleet-kit \
     --signer-workflow sblattj/tmux-agent-fleet-kit/.github/workflows/ready-page.yml
   ```

   Who updates before that gets no error: Fleet UI uses bun or says what is missing, and gets the page the next time it opens. If the run failed, rerun it, or `gh workflow run ready-page.yml --ref vX.Y.Z`. If the workflow in the tag is itself broken, never move the tag: fix it on `main`, then `gh workflow run ready-page.yml --ref main -f tag=vX.Y.Z` builds the tag's page with the fixed workflow (the attestation then names `main`).
7. GitHub Actions runs the suite on the tag. That is the confirmation: a red run there after a green local gate is a new bug in the gate or the runners, so open an issue for it.

## Contributing: issue first

Every change to the kit starts as an issue on this repo, and the commit that lands it references the issue
(`fixes #N` or `refs #N`). Issues are scrubbed before filing: no employer or customer names, people, ticket ids,
account ids, hostnames, URLs or local paths; describe the problem and the change in the kit's own terms. A change
that landed without one gets a backfilled issue, closed with a link to its commit.

Commits carry no AI attribution trailer (`Co-Authored-By:`, `Claude-Session-Id:`). Turn on the repo's git hooks
once per clone with `git config core.hooksPath githooks`, the relative path, from any checkout: `commit-msg` refuses a
message with one, `pre-push` refuses pushing a new commit with one (rebases and `--no-verify` included), and both then
run the clone's own `.git/hooks` of the same name. The `no-ai-trailers` workflow checks the same thing after a push.
Git resolves the relative path against each worktree's own root, so every worktree uses its own `githooks/`. Never set
an absolute path: run from a worktree, it lands in the clone's shared `.git/config` naming that worktree, and once the
worktree is removed git runs no hooks at all and says nothing (#263). Check the gates are on with
`test -x "$(git rev-parse --git-path hooks)/commit-msg" && echo on`; `git config --show-origin --get core.hooksPath`
should print `githooks`. `test/test_hookspath_docs.py` fails if any file in the kit sets another value.

## License

MIT, see [LICENSE](LICENSE).
