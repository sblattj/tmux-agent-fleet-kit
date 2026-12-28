---
name: fleet-rules-detail
description: "The why, rare cases and settings behind the fleet operating rules. Triggers on: retired desk, desk layout, wake channel, rm dialog, tmux decoy socket."
---

# fleet-rules-detail

Local add-on: if `fleet skills local fleet-rules-detail` prints text, follow it as part of this skill; where it conflicts with this file, the add-on wins. Fleet lanes get it from a hook, so run it only when no "Local add-on for the fleet-rules-detail skill" text is already in context.

The fleet operating rules every lane loads at start (`rules/AGENTS.fleet.md`) are the rules. This skill only adds detail; where the two differ, the rules win. Any CLI can print it: `fleet skills show fleet-rules-detail` for this file, `fleet skills show fleet-rules-detail route.md` for one desk's file.

| You want | Read |
|---|---|
| retired desks, standing desks and their settings, launch flags, asking in plain text, wake channels per CLI, why a shell command stalls a lane, the tmux decoy | this file |
| ROUTE: launch defaults, pause and computer restart, cleanup, moving a lane, desk wakes and restarts, tokens, bundling, probes, pr-loops and PR lanes, holds and goal re-arm, relay peers and agent | `route.md` |
| AUTH: sign-in order, browser guard, surprise MFA prompts, git host tokens and deploy keys, `claude-login`, the account dialog | `auth.md` |
| OUTBOX: where a send is typed, what turns sending on, joined drafts, staging in Teams, waking a hidden tab, Jira steps, refresh asks | `outbox.md` |
| INBOX: live calls (also while INBOX is off), calendar conflicts, other fleets, probes, wakes | `inbox.md` |
| worker: outside holds, how a Codex lane is re-armed, waking a hidden tab | `worker.md` |

## Retired desks
- WATCH, LEARN, LISTEN and BROWSE are retired in 1.0. PRs went to pr-loop worker lanes (PR lanes on: the timer's `fleet pr-loop find-new` sends DECIDE a `PR-SWEEP` line, DECIDE forwards it, ROUTE runs the sweep); live calls to INBOX (DECIDE while INBOX is off); lessons of answered calls to DECIDE; browser work to worker lanes (`--needs browser`, `fleet browser-job request`).
- Until `fleet update` moves a fleet off 0.x, an old desk still running keeps its 0.x job.
- On 1.x no desk babysits PRs: each swept PR gets a lane (PR lanes on: its shared or own PR lane). Only while an old WATCH runs (fleet still on 0.x) does `prSweep.watchBabysits` leave cheap PRs to it; a pr-loop lane then starts only for heavy work (a failing required check or a needs-work review on the human's own PR).

## Standing desks
- ROUTE, DECIDE, AUTH, OUTBOX and INBOX follow the box's `roles.toml`: ROUTE and DECIDE never park; others follow `idle_park` (no file or `off`: never); each Claude desk follows `model` (no file: Opus); desk CLI is `[cli] desks` (default Claude). `fleet roles show` lists model and effort defaults.
- `fleet desks up` starts them, DECIDE included (never with a `/goal`): window `deskA` (AUTH top left over ROUTE, DECIDE the right column), `deskB` (INBOX), `deskC` (OUTBOX). The `desks` list may omit any desk but ROUTE and DECIDE.

## Asking in plain text
- Asking DECIDE in plain text instead of `decision_open`: put the questions in one numbered "your calls" list.

## Launching on a goal
- Write a living goal file (`fleet-goal new <goal.json> --goal "<text>" --report-to ROUTE`), edit it, validate it (`fleet-goal check <goal.json>`), build the condition (`fleet-goal condition <goal.json> > cond.txt`), and launch with `fleet launch --tools <names> [--cli <claude|codex|opencode|kiro|agy>] <name> goal cond.txt`. Only ROUTE launches. The `launching-a-goal-lane` skill (`fleet:launching-a-goal-lane` in Claude Code) has every step.
- No `--cli`: a worker gets `roles.toml` `[cli] worker` (else `[cli] desks`, then Claude). Add `--needs browser` to drive the browser (checks cdp-toolkit on that CLI), `--needs monitor` for the Claude-only Monitor tool.

## Messaging, per CLI
- **Claude Code lanes** get `peer_send` / `peer_inbox` / `peer_list` with every launch. To a live Claude lane, `peer_send` (and `decision_open` / `decision_answer`) writes the inbox line without typing into its pane, so that lane needs the `SendMessage` wake the result names (`notify_when_idle: true` when you need the outcome). A plain `SendMessage` to a Claude lane also works and is copied to its mesh inbox as `(native copy)`.
- **Codex and OpenCode lanes** use fleet-mesh MCP tools: `peer_list` (who is alive), `peer_send {to, text}`, `peer_inbox` (unread, advances the cursor), `decision_open {question, summary, options?}` (a call on DECIDE's list).
- **Mixed fleets:** Claude reaches a Codex, OpenCode or Kiro peer with `peer_send` (`SendMessage` only reaches Claude).

## Why a shell command stalls a lane
- Bypass mode skips Claude's "can't be sure it read this command the way the shell will" and dangerous-rm prompts only while `CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS` holds. Any Bash, Edit or Read deny or ask rule in any settings scope (even a project's `Read(./.env)` deny), `blockReadsOutsideWorkingDirectories`, or a PermissionRequest or ask-answering PreToolUse hook turns it off (the launcher warns).
- The plugin's rm-dialog gate denies most such commands with a rewrite. `fleet tick` names a lane stuck on such a dialog (lanes keep Claude's two-minute auto-block). When ROUTE declines one, your turn is interrupted with an `APPROVAL-DECLINED` line.

## The tmux guard and the decoy socket
- The kit's tmux guard on lane PATHs logs every refused kill to `$FLEET_STATE/tmux-guard.jsonl`.
- On a `tmux -L fleet` fleet a lane's `$TMUX` is a decoy (full-path, `env -i` or `/bin/sh -l` tmux reaches nothing); an older fleet on the default socket has none, and there a bare `env -u TMUX` kill is fatal too.
