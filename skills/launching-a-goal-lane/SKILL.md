---
name: launching-a-goal-lane
description: "Start a new lane (any CLI) inside an active goal locked to a living goal file: write and validate the goal file, generate the /goal condition, launch with fleet launch, confirm the goal is active. Triggers on: start a lane, launch a peer, new session for this work, spin up a worker, start it in a goal, goal file for a lane, fleet launch, launch codex lane, launch opencode lane, hand this to a new session."
---

# launching-a-goal-lane

Local add-on: if `fleet skills local launching-a-goal-lane` prints text, follow it as part of this skill; where it conflicts with this file, the add-on wins. Fleet lanes get it from a hook, so run it only when no "Local add-on for the launching-a-goal-lane skill" text is already in context.

ROUTE owns launching: other roles ask it (`fleet launch` is refused for any `FLEET_ROLE` other than route). Default role is `worker`; pick one with `--role route|decide|watch|learn|worker`.

Every lane starts inside a goal whose condition points at a living goal JSON. The goal file is the state; the condition just binds the session to it.

## Do this
1. **Write the goal file.** `fleet-goal new <dir>/<lane>.goal.json --goal "<what must be true at the end>" --report-to ROUTE`. Then edit it: real `phases[]` (id + title), `gates{}` (one key per checkable milestone), `mustNot[]`, and a concrete `nextAction`. A handoff `.md` can sit next to it, but the JSON is the state.
2. **Validate.** `fleet-goal check <goal.json>` must print `OK` as its first line. Fix any `FAIL <path>: <why>` first.
3. **Generate the condition.** `fleet-goal condition <goal.json> --report-to ROUTE --turns 150 > <dir>/<lane>.cond.txt`. It starts with `/goal `, stays under 4000 characters, names the goal file, says the file wins, requires the `fleet-goal check` OK line after the last edit and a `GATE <id> PASS` line per gates key after it (as text, in the check command's output or in a later echo), has a `GOAL HALT: <reason>` exit and a turn bound.
4. **Launch.** `fleet launch [--cli <claude|codex|opencode|kiro|agy>] [--needs browser,monitor] [--model M] [--effort E] [--dir D] <lane> goal <dir>/<lane>.cond.txt`. Leave out `--cli` to use the box's default (`roles.toml` `[cli] worker`, else `[cli] desks`, then Claude; `fleet roles get cli worker` prints it). A lane that drives the browser through cdp-toolkit passes `--needs browser`: it keeps the selected CLI, and the launch is refused when that CLI has no cdp-toolkit configured. A lane that uses the Monitor tool passes `--needs monitor`: that runs on Claude Code only, so a new lane gets claude, and another `--cli` is refused. Use `--split-right-of <name>` to put it beside another pane. `fleet launch --dry-run ...` prints the window script, the first prompt and the tmux command without starting anything.
5. **Confirm.** The launcher prints one line `OK <name> cli=<cli> mode=goal pane=<id> session=<id> goal=active`. If it prints `FAIL <reason>`, read the reason: a missing trust prompt acceptance (`install/<cli>.sh --trust <dir>`), a live duplicate name, or a condition that fails the lint. `fleet ls` shows liveness.

## Gotchas
- The condition must start with `/goal ` (commands are only recognized at the start of the prompt).
- A lane's name matches `^[A-Za-z0-9._-]+$` and must not belong to a live pane.
- Do not launch from inside a directory the CLI has not trusted: `/goal` needs a trusted workspace.
- A plain-prompt launch (`fleet launch <name> prompt <text|file>`) is only for a successor started with `resume`; new lanes use a goal.
- **One lane per independent item (issue #152).** A worker goal whose statement names two or more issue or PR refs (`#N`, `owner/repo#N`, an issue or PR URL) is refused (`FAIL bundle: ...`, dry runs too) unless you pass `--bundle-reason "<shared files or fixed order>"` or the goal has `bundleReason` (`fleet-goal new ... --bundle-reason R`). Split an item rated above 5 into sub-lanes: `fleet-goal new ... --complexity N --parent <ref>` per part. Context refs ("after #139") count too, so keep them out of the goal statement and put them in a phase or `mustNot`.
- **Name the call that authorized the lane (issue #854).** Pass `--decision Qn` to `fleet-goal new` (or name the `Qn` in the goal or `--parent`, or pass `fleet launch --decision Qn`). The launcher records it as the lane's `decisionIds`; `fleet ls` shows `decisions=Qn` and `fleet lane-decisions lanes Qn` lists the lanes a call started.
- The decisions desk (DECIDE) never gets a `/goal`: `fleet desks up` starts it in desk mode.
- **Claude worker lanes do not get `Workflow`, `ScheduleWakeup` or `ReportFindings`** (about 6k tokens of tool schemas at lane start that a worker rarely uses). If the goal permits a workflow, put `"keepTools": ["Workflow"]` in the goal file (`fleet-goal check` validates it; allowed entries `Workflow`, `ScheduleWakeup`, `ReportFindings`, `Artifact`, `all`); `fleet launch` reads it from the goal JSON the condition names. A code-review lane that reports with `ReportFindings`, or a `/loop` lane, keeps those the same way, or launch with `--keep-tools <list>`. The roster records `keepTools`, so `fleet reopen` keeps the same set, and a lane launched before this block reopens with every tool. Other roles and other CLIs are unchanged. **No Claude lane or desk gets the Artifact tool by default** (about 8k tokens, #976): for a lane that publishes artifacts add `"Artifact"` to `keepTools` (`all` does not cover it); `fleet artifact-tool status` shows the box's setting. Check with `fleet launch --dry-run ...`: the `--disallowed-tools=` list is in the printed script.
- A launched worker is parked by ROUTE when its goal is achieved, or stopped for more than 10 minutes (an unread message younger than 1 hour blocks it). Standing roles are parked only by their roles.toml `idle_park` (ROUTE and DECIDE never), and a goal-less worker lives only by ROUTE's decision, so every worker gets a goal. A parked lane comes back with `fleet reopen NAME` (same session id), or by a message to it.
- Lanes report status to ROUTE and send questions to DECIDE, so put both names in the goal file (`reportTo`) and the nextAction.
