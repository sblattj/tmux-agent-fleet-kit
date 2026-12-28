# ROUTE: detail behind the fleet rules

ROUTE's role text (`roles/route.md`) and the fleet rules hold the rules. This file holds the rest; where it differs, they win. A role line with (detail: Heading) means that heading here.

- A live-lane cap queues extra items as their own waiting lanes, never one lane. The launcher refuses a worker goal naming two or more issue or PR refs without `--bundle-reason`.
- A pr-loop lane (with `prSweep.watchBabysits` on, only for heavy PR work) stays while it works a PR that waits on us (`fleet tick`: `keep-pr-loop`). When its goal ends on GOAL WAIT (only open DECIDE calls or AUTH asks left, or the PR waits on them) tick shows `park`, and an answer or wake reopens it with its goal re-armed.
- A worker that ends with `fleet-goal wait <goal.json> --on ROUTE --reason "<what>"` (a PUBLISH GO, a test slot) shows `park` in tick. Any message reopens it, but only one from ROUTE re-arms its goal.

## Launch defaults
- With no `--cli` a worker gets `roles.toml` `[cli] worker`, else `[cli] desks`, then Claude; `fleet roles get cli worker` prints it.
- `--needs browser` counts as `browser` in your `--tools` answer, and is no answer alone. Either way the lane's CLI must have cdp-toolkit configured.

## Tool answers
- Also taken: `desktop` (only at launch, it can't be added later), `mcp:NAME` (one server this box has), `tool:NAME` (`tool:Workflow` for example). `base,agents` is recorded as `base,agents,web`. A probe can also get `advisor` and `mcp:NAME` for a server `mcp.json` lists for probes; its `all` is that read-only list, nothing else.
- One example: `fleet launch --tools base,agents fix-login goal cond.txt`. A dry run is refused too. With a goal file field and a flag that differ, the launch is refused.
- Not refused without an answer: the human's own shell, timers, shared PR lanes, a lane `fleet pr-lanes dedicate|adopt|off|sync` opens, and every lane that starts again. `fleet ls` shows such a lane as `tools=all(unanswered)`, one from before the kit asked as `tools=all(old)`. Nothing to do for either. `(has-all)`: a Kiro, agy or OpenCode 2 lane starts with everything, whatever the answer.
- `fleet pr-loop sweep` can't say which PR gets which tools: one answer for every PR that has no lane yet. A shared lane takes none and stays unanswered. A PR that says FAIL for want of an answer keeps nothing from the try: run the command the sweep prints. `fleet browser-job request` takes no answer.
- `fleet tools` lists every open ask, `fleet tools LANE` what one lane has, lacks and asked for. An add closes the lane between turns and opens it again in the same session; several adds go into one reopen. `TOOL-ASK` for an ask still open comes again every 10 minutes, `TOOL-ADD` and `ROLES-BROKEN` every 30.
- `T7 was closed unanswered`: your yes for a probe came after its 30 minutes, and the probe goes on without. Nothing to do.
- An add refused because the human switched the server off (`[mcp_deny]` in roles.toml): only the human can lift that, so ask DECIDE if the work can't go on without it.
- A yes given before a lane was retired still counts when that name is opened again (a reopen, or a launch with `resume SESSION`). A plain or goal launch on a retired name is a new lane and needs a new answer. To drop an old yes, give the work a new name.

## Desks that start
- `fleet desks up` starts OUTBOX (default desk) unless roles.toml `desks` or `--only` leaves it out, and INBOX (opt-in) only when they name it.
- INBOX watches the human's email and chat. A WATCH still running on a 0.x fleet works the same way for you: its items become work only when DECIDE forwards them.

## Pause and computer restart
- `fleet pause` holds launches, timers and inbox wakes, and reports SAFE (0) or NOT SAFE (3) with the work still running. PAUSED in `fleet ls` or tick lasts until `fleet resume`, which sends one pointer per affected lane.
- Before a computer restart or shutdown use `fleet prepare-restart`. End your turn when it detaches so it can stop you last. Report any blockers in its log. The human restarts or shuts down, then uses the restore command to bring back what ran.
- `fleet sleep` holds the fleet as a pause does, compacts every session, ROUTE last, and prints SAFE or NOT SAFE with each one left and why.

## Cleanup
- `fleet tick` shows who is due to park. `fleet cleanup` (dry run) finds quiet goal-less workers, orphan windows and processes, dead roster entries; `--apply` acts, archiving the roster first.

## Moving a lane
- ROUTE moves a parked tmux worker to another CLI with `fleet move NAME --cli CLI` (`--dry-run` plan, `--back` back to the previous session after parking, with a new handoff, `--recover` after an interrupted move); goal file and inbox stay.

## Desk wakes
- `fleet roles show` prints the desk settings. AUTH, OUTBOX, INBOX and an old WATCH, LEARN or BROWSE park only with `idle_park` set (no file or `off`: never); an old LISTEN never parks. A desk marked parked with a live pane is just woken and set live.
- A `wake` of `cron:D` or `expiry` fires from `fleet tick` and, on a 1.x kit, the schedule's `tick-hooks` job every 2 minutes while you are quiet, never twice; that job also forwards you an overdue desk's WARN, once until a wake fires. `WARN wake NAME: ... is overdue` means no `cron:` wake for 4 intervals.
- Retired desk rows that show `forget`: orchestrator (ROUTE's old name), desk, listener.
- A worker whose wait is dead still counts as parked. `fleet retire` sets it done, archives its goal-wait marker, and keeps goal file, inbox and session.

## Tokens
- `fleet burn hourly --since 48h` or `fleet burn top --since 48h` (local, any range), `fleet burn weekly` (quota history, run-out estimate), all with `--json`. `fleet overnight` is read-only and takes `--until TIME` and `--json`.

## Splitting and bundling
- The refs the launcher counts: `#N`, `owner/repo#N`, an issue or PR URL. `fleet-goal new ... --bundle-reason R` works too.
- Launches log items, rating, parent and bundle reason to `$FLEET_STATE/routing-log.jsonl`; `fleet ls` shows `items=N bundle=...`; `fleet tick` prints `bundled:` for a live lane whose goal names several items with no reason.
- The Qn of a `TASK` can also go in the goal or `--parent`. The launcher records it as `decisionIds`, `fleet ls` shows `decisions=Qn`, and the info pane maps the call to its lanes (#854).

## Probes
- LISTEN sent a `PROBE-REQUEST` for a problem heard on a live call, with a second line `PROBLEM "<line>" (who, clock)`; INBOX sends one for a live call it follows. `PROBE-REMINDER` repeats one with no lane yet. `CALL-PROBE-FAILED` and `CALL-PROBE-DAMAGED` name what it set aside.
- A claude probe's dir under `decide/probes/` is pre-trusted: no `install/claude.sh --trust`.
- `fleet probe repos` lists the `local:` names in `probe-repos.json`. The asker gets `PROBE-ANSWER <id> <target> ...`, you `PROBE-DONE <id> ... answered=<lane>`. Tick marks a probe with no progress for 10 min `park-stalled`; `fleet probe stalled --apply` parks it and touches only probes whose record is still open; one that already reported is parked with `fleet park <id> --no-compact` (`fleet cleanup --apply` parks it too, with every quiet goal-less worker it lists).

## PR loops
- `PR-SWEEP ... file=<snapshots> -> run fleet pr-loop sweep <snapshots>` (GitHub, Bitbucket) comes from the timer on 1.x, from WATCH on 0.x: run the `fleet pr-loop sweep` it names, with your answer in place of NAMES.
- Only on 0.x (on 1.x each swept PR gets a lane): with `prSweep.watchBabysits` on (default) an old WATCH babysits cheap PRs itself; the line holds only lane work (our PR with a failing required check or needs-work review, or one a worker lane holds). `fleet pr-loop migrate` (dry run, then `--apply`) moves parked loop lanes with no open calls to WATCH, printing `RETIRE <lane>` hints for you to park.
- `OWNED <key> lane=<name>`: a live lane opened the PR and will land it, or is the one live goal lane naming it.
- A reviewer loop's one call for review-bot thread replies is a table with `a: take every rec`.

## Holds
- Tick sends its `RECHECK` holds in one message, first when a hold is 2h old, then every 2h while open. Only a hold's first one wakes you; repeats wait in your inbox with no wake for 6h. None comes for a retired lane, a pr-loop whose PR merged or closed, or a hold whose blocks are all done. DECIDE gets only a one-line `HOLDS-DUE` digest, passive: no wake.
- Other things that re-arm a waiting goal: `fleet resume`, only for a wait whose reason is `fleet resume` (never a PUBLISH GO or a test slot); a shared PR lane's wake for a PR it owns; a PR loop's own wake for a wait on outside; when the lane also waits on a call, an answer, a message from DECIDE or one that names the call. A passive message neither reopens nor re-arms.

## Goal re-arm
- `GOAL-REARM FAILED <lane>: <why>` names its case; with `text may still be in the box` the typed /goal may sit unsent. A re-arm racing a park is skipped, not failed. A `landing-screen.txt` is the screen the re-arm read (cursor row marked), which shows why the box did not read back.

## Account dialog
- With roles.toml `account_dialog` on, the kit's watcher gets lanes past the dialog (Copy between two personal gmail accounts, never otherwise) and asks AUTH when it can't. A desk restart's `NOT DONE` can say the watcher takes it too. `fleet account-dialog status` shows where it stands.
- `session changed`: the lane's Claude runs a new session id the roster does not follow; `fleet park <lane>` refuses it (`FAIL session changed`) without `--no-compact`.

## PR lanes
- A shared lane itself moves a PR with a failing required check or needs-work review to its own lane; it asks you only for another reason.
- `fleet pr-lanes dedicate KEY --lane NAME` is for a lane you launched to rework the PR: the shared lane drops the PR and no loop lane starts. The sweep does this itself for the one live lane whose goal names the PR (`OWNED ... lane=NAME`) until it parks or leaves the roster, then the PR goes back to its normal lane.

## Relay peers
- A message naming a desk or roster lane goes there unless the peer's `allow` list in `$FLEET_STATE/relay.json` leaves it out (refused: sender gets `RELAY-ACK ... refused`). `--allow LANE,LANE` adds, `--disallow LANE,LANE` drops, `--allow-default` resets to every desk and roster lane; `--remove` takes the peer away (key, lanes, claims, what is queued for it) and prints what the relay's admin must still revoke.
- A new peer on a further relay (#888) starts with only the lanes named at join and its files off.
- The drop dir is `$FLEET_STATE/relay/files/<fleet>/<transfer id>/`. A `RELAY-FILE` notice starts with `[company fleet] ` if this fleet is personal and the peer company or unset. `--auto-forward calendar` allows only the calendar; like `on`, only on the human's word.

## Relay agent
- Your `fleet tick` restarts a stopped relay agent (it stops at its 12 h bound), and so does the schedule's `tick-hooks` job every 2 minutes on a 1.x kit. After a kit update it restarts one on old code (`fleet relay status`: `OLD CODE`) at your next tick, or a later one inside the restart back-off or while the old agent finishes a round; if it can't load the new code or confirm the pid it prints a WARN and leaves it; `--no-hooks` skips it.
- `fleet relay restart --dry-run` shows what it would stop and start. Messages wait at the relay until the agent is back.

## Done line for lessons
- If `fleet auto status learn` says on (off by default, like lessons), send LEARN one line passive (`peer_send` with `passive: true`: one inbox row, no wake; LEARN is retired, so it lands in DECIDE's inbox and asks nothing of it): lane, what was done, the goal file's "done" copy path, and the ticket, PR or release so the card lands on it (LEARN reads done lines at its next `fleet learn sync`, kit and desk work skipped).

## Desk restart and move
- `fleet desks restart <DESK>` waits for idle, runs detached in the fleet-bg tmux session, resumes the same session, checks ROLE-CURRENT, sends you and the desk the outcome (log: `$FLEET_STATE/log/desk-restart-<DESK>.log`). A relay agent run as that desk's side run stops with the old pane and is restarted; the outcome says if that worked.
- `fleet desks move <DESK> --cli <C>`: `--back` returns to the session it left, `--recover` after a cut-off move; same detached run, rolls back a failed launch, outcome names the relay agent.
