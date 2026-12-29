# Roles

One set of files per role: the seven desks `route`, `decide`, `watch`, `learn`, `listen` (docs/design/four-desks.md), `auth`
(docs/design/auth-desk.md), `browse` (docs/design/browse-desk.md), `outbox` (docs/design/outbox-desk.md; a default desk since #230)
and `worker`. `route` has the orchestrator's old deny list; `decide`, `watch`, `learn`, `listen`, `auth`, `browse` and `outbox`
have the desk's (`listen` is like `watch`: no write or edit tools). The old names
`orchestrator`, `desk` and `listener` have no files: they were removed once the pre-rename sessions retired, and
`fleet launch` refuses them in every mode, resume included (docs/design/four-desks.md section 5.3).
`probe` is a reserved name with no files until phase 4.

- `<role>.md`: role context. Claude gets it via `--append-system-prompt-file`; the Codex profile embeds it as
  `developer_instructions`.
- `<role>.guard.json`: the Claude role fences (`{"deny": [...]}`, Claude rule syntax), enforced by the deny-only PreToolUse hook `lib/fleet_role_guard.py`. They are not permission rules because any deny/ask rule on Bash, Edit or Read turns off Claude's dangerous-rm waiver, and a bypass lane then stops on the rm safety prompt (issue #88). A standalone, quoted heredoc to `cat`, `tee` or `fleet send NAME -` counts as literal text, as does `fleet send NAME "$(cat <<'EOF' ...)"` with the body and terminator on their own lines. The hook still checks other heredoc bodies as shell commands against the role’s deny rules, including when a pipeline or later command could execute the body (#432).
- `<role>.claude.json`: Claude `--settings` file, `permissions.deny` only `AskUserQuestion` plus the guard hook (allow rules do nothing in bypass mode). The five desks also set a short skills listing in `env`; decide, outbox and inbox deny `Agent` and `Task` and turn the advisor off (#920). `[keep_tools]` in roles.toml brings any of it back for one desk.
- `<role>.codex.toml`: Codex profile body (`developer_instructions` plus `[mcp_servers.fleet] enabled_tools`), and
  for every role but probe the role guard as a codex PreToolUse hook (issue #672, table below).
  Generated from the `.md`; `test/test_roles.sh` checks they match.
- `<role>.opencode.json`: OpenCode agent object, merged by `install/opencode.sh` into `agent.fleet-<role>`.
- `<role>.kiro.json`: Kiro V3 agent (`permissions.rules` deny sets), written by `install/kiro.sh` to `$KIRO_HOME/agents/fleet-<role>.json` with `name` set and `prompt` replaced by the inline text of `<role>.md` (Kiro rejects absolute `file://` prompts and silently falls back to the default agent, dropping the deny rules). Known hole: a deny on `fleet park*` splits `&&` chains but does not look inside `sh -c "..."`, so a Kiro role is guidance plus a guardrail, not a hard fence.
- `<role>.agy.json`: Antigravity CLI (`agy`) `--settings` fragment, `permissions.deny` only (`command(...)` and `write_file(*)` rules). `fleet launch --cli agy` merges it into a per-lane settings file with `toolPermission` always-proceed and the lane dir trusted (role keys win). PROVEN on agy 1.5.13: a `command(fleet stop)` deny blocked `fleet stop nothing` under `--dangerously-skip-permissions`. UNVERIFIED: whether `write_file(*)` also stops edit tools and artifacts, and whether `sh -c` wrappers are caught.
- `<role>.agy.md`: agy agent frontmatter (`name: fleet-<role>`, `description`, `mainAgent: true`, `inheritMcp: true`, `tools`; route, decide, watch, learn, listen, browse and outbox list no write or edit tools). `install/agy.sh` writes it plus the body of `<role>.md` to `$FLEET_AGY_HOME/config/agents/fleet-<role>.md`; lanes start with `--agent fleet-<role>`.

Note: the OpenCode v1 agent schema (`description`, `mode`, `prompt`, `tools`, `permission.bash` globs, plus `question`,
`plan_enter` and `plan_exit` denies) is PROVEN on OpenCode 1.18.25 (`test/test_opencode_noblock.sh`,
`test/test_probe_opencode_tools.sh`): every role denies `question`, `plan_enter` and `plan_exit`; non-`probe` roles deny
`opencode upgrade*`; and every role other than `auth` (and `probe`, which denies all `bash`) denies interactive
`opencode auth|providers|console login|logout|switch` and `opencode mcp auth*` while keeping `opencode mcp auth list|ls`
allowed. `install/opencode.sh` rewrites `prompt` `{file:...}` to the installed absolute path.

Every role denies AskUserQuestion at launch (`--disallowed-tools`). Claude worker lanes also deny Workflow, ScheduleWakeup and ReportFindings, except tools named in the goal's `keepTools` or `--keep-tools`. The five Claude desks (route, decide, auth, outbox, inbox) deny Workflow and ScheduleWakeup (DECIDE also ListAgents), except tools roles.toml `[keep_tools]` names (#920). Every Claude lane and desk starts without the Artifact tool unless `fleet artifact-tool on` or the lane asks for it (#976). Only route, or an unset `FLEET_ROLE`
(the human's own shell), may launch, park, stop, reopen or restore lanes.
The guard, kiro, opencode and agy files also fence the `fleet outbox` verbs that approve, send or record a message to
a person, and their `tafk` twins (issues #163 and #503). DECIDE may `preview`, `cards` (#835), `approve` and `mark-sent` but not `send`.
OUTBOX may only `send`. Every other role is denied all five. This is the second layer: `lib/fleet_outbox.py` checks the
live calling desk for each of them. Other `fleet outbox` verbs (`add`, `ll`, `show`, `status`) stay open, since lanes
hand drafts over with `fleet outbox add` (issue #163). `ll --json` from a lane prints a redacted view: no other lane's
text and no send or approval fields (issue #777). `show`, `merge`, `copy` and plain `ll` follow the same rule (issue #999). `text ID` prints one draft in full to the human only and refuses every
role (issue #997). Codex profiles run the same guard as a hook (issue #672, below);
codex also gets `codex-outbox-deny.rules` (issue #175): `install/codex.sh` writes it to `$CODEX_HOME/rules/fleet-outbox.rules`
with `host_executable()` lines for the kit's `bin/fleet` and `bin/tafk`, and codex execpolicy forbids `send`.
Codex loads rules per `CODEX_HOME`, not per profile, and a forbidden match beats any allow, so the rule fences every codex
session, OUTBOX included. It leaves `preview`, `approve` and `mark-sent` alone, since a Codex DECIDE needs them: there the
live desk check is the only layer. PROVEN on codex-cli 0.174.0 under `--dangerously-bypass-approvals-and-sandbox` with a stub model (issue #672): codex
runs each command as `zsh -lc '<script>'` and matches execpolicy only when the script parses into plain words, so a
lone command, `x; y`, `x && y` and a quoted literal are refused, but one `$` expansion anywhere in the script (`x && echo
$HOME`) turns matching off and the whole script runs. A nested `bash -lc '...'` and an `env ...` prefix are not caught
either. So the rule is a guardrail; the role guard hook and the CLI check cover those, the CLI check by failing closed
(an empty `FLEET_ROLE` with codex's `CODEX_THREAD_ID` or `CODEX_SESSION_ID` set is refused, not read as the human's
shell).

OUTBOX on Codex (issue #671). Codex rules can't fence a nested shell, so a Codex OUTBOX doesn't get the bypass flag:
the launcher starts it in codex's own sandbox (`lib/fleet_outbox_sandbox.py`): workspace-write with
`$FLEET_STATE/outbox-desk/<name>` as the only writable dir (`/tmp` and `$TMPDIR` excluded), no network, approvals never
asked, every MCP server but fleet turned off, and every codex feature that acts outside the shell (apps, browser use,
computer use, plugins, in-app automation, multi-agent and the like) turned off. The send and every state write move
out of the model: OUTBOX runs `fleet outbox VERB` through the fleet MCP server's `outbox` tool, kit code outside the
sandbox that runs only OUTBOX's verbs, for `FLEET_ROLE=outbox` only (no other lane's server lists it), with the same
live desk and approval checks as a shell. Codex hands the fleet server only `FLEET_NAME`, `FLEET_ROLE`, `FLEET_DECIDE`
and its configured `FLEET_STATE`, so the tool reads `outbox.json` from the default config dir; a box that keeps it under
another `FLEET_CONFIG_DIR` gets a refused send, not a wrong one. Before the lane starts, `fleet_outbox_sandbox.py selftest` must see a write to the outbox state and to the codex
config refused (plain and through a nested shell), a local connect refused, no risky feature or other MCP server on, and
both controls work; a failure stops the launch (`<name>.sandbox-selftest.txt` in the lane's log dir). Over ACP the host
runs codex unsandboxed, so a Codex OUTBOX there is still refused (`--transport tmux`).
`test/test_outbox_codex_sandbox.sh` is the bypass test: from a pane the roster gives to OUTBOX, under codex's sandbox
with the launcher's args, the sender CLI, curl, a nested `bash -lc`, the shell's own send verb, an orphaned child, a
forged approval row and an edit to `outbox.json` all fail and nothing reaches the stub chat; then the `outbox` tool
sends the approved draft once and refuses a second send. Codex is the only CLI that runs this test. Claude OUTBOX keeps
its own layers (deny lists, the guard hook, the live desk check). OpenCode, Kiro and Antigravity start with no OS
sandbox around their shell, so they wouldn't pass it. Known gaps: reads stay open (the sandbox fences writes and the
network, not what OUTBOX can see), and seatbelt doesn't fence Apple Events, so `osascript` can still drive a Mac app
that sends (Messages, for one). Claude OUTBOX has the same gap: neither its deny lists nor its guard name `osascript`. A real `codex exec` session started with the same args (a stub model provider, no tokens) showed the same fence: a
write outside the workspace, through a nested shell, from an orphaned child or to `/tmp` and a local connect were all
refused, and each one went through with the bypass flag. Linux codex (landlock) is not proven yet; there the test prints SKIP where
`codex sandbox` is missing.

- `codex-outbox-deny.rules`: the codex execpolicy rules above (Starlark `prefix_rule`, with `match`/`not_match` examples
  codex checks at load).

## What each CLI enforces: Claude and Codex (issue #672)

Codex 0.174 runs Claude-shaped PreToolUse hooks from the profile layer, so each `roles/<role>.codex.toml` but probe's
ends with one hook (matcher `Bash|apply_patch`, `onFailure = "block"`) that runs the same `lib/fleet_role_guard.py hook
<role>` the Claude lane runs. `install/codex.sh` fills `@FLEET_ROOT@` with the kit path (a path with a quote, backslash
or newline is refused); the ACP fallback fills it from the kit it runs from. An unfilled or broken hook fails closed. The
tmux launch passes `--dangerously-bypass-hook-trust`, since codex skips an untrusted hook (fails open). The guard reads
codex's `apply_patch` as Edit and Write, looks inside `bash|sh|zsh [-l] -c '...'` and `eval` (3 levels), and skips
`timeout`, `nice`, `xargs`, `sudo`, `stdbuf` and `caffeinate` to the program they run. Three every-lane guards are
built into the guard, for every role on both CLIs: a bare `tmux kill-server` or `kill-session` (no `-L`/`-S`, and not
`env -u TMUX TMUX_TMPDIR=<own dir>`), a recursive delete on a bare `$VAR` path (write `"${VAR:?}"`): `rm -r`, a deleting
`find`, one piped to `xargs rm -r`, or deleting everything after a `cd` to one; inside its own loop a variable over literal words is fine, unless something else there could change it (its name without the `$` in anything but a plain program's words, a `read "$1"`, an `eval`). In a heredoc it never is: write `${VAR:?}` there. The third is an interactive sign-in outside AUTH (`gh auth login|refresh`, `glab auth login`, `az login`, `aws sso login`, `aws configure sso`,
`gcloud auth login`, `codex login`; `gh auth login --with-token`, `glab auth login --stdin` and `codex login status`
stay open). The first two also run in the Claude plugin's own Bash hook (`lib/fleet_rm_dialog_gate.py`) wherever
`FLEET_NAME` is set, so a Claude session that a lane or its helper starts is checked without the lane's `--settings`.
A `codex exec` or `opencode run` that a lane or its helper starts gets the same two from `lib/pr-shim`, and an OpenCode
v1 lane from the plugin in its config (`lib/fleet_lane_guard_opencode.js`); all of them ask `fleet_role_guard.py hook lane`.
In a Claude lane's own session the role guard runs the plugin's Bash check itself, so a command starts one program, not two (#1183).
`test/fixtures/lane_guard_cases.json` is the one list of refused and allowed commands both are tested with.
`test/test_codex_role_hooks.py` checks the profiles, the guard and a live codex run against a stub server.

| Rule | Roles | Claude | Codex | Gap, and why |
|---|---|---|---|---|
| ask-the-user tools | all | `--disallowed-tools` | `request_user_input` off in the launch args | none |
| Edit, Write, NotebookEdit | all but worker | guard hook | guard hook; `apply_patch` checked as Edit and Write | a shell write (`cat > f`, `sed -i`): the shell is open on both |
| `fleet\|tafk launch/park/stop/reopen/restore` | all but route | guard hook | guard hook | below |
| `git commit`, `git push` | desks, route | guard hook | guard hook | below |
| `fleet\|tafk outbox preview/approve/mark-sent/send` | per the list above | guard hook, CLI desk check | guard hook, CLI desk check; `send` also execpolicy | execpolicy alone: off after one `$` |
| INBOX `outbox stage`, `whosaid drafts send/stage` | inbox | guard hook | guard hook | below |
| bare tmux kill | all | PATH tmux guard, guard hook | guard hook only: `zsh -lc` rebuilds PATH, so the PATH guard is not first | `-L`/`-S` naming the fleet's own socket (the PATH guard checks that, the hook can't know the socket) |
| `rm -r` on a bare `$VAR` path | all | Claude's own rm prompt, guard hook | guard hook | below |
| sign-ins outside AUTH | all but auth | BROWSER guard, guard hook | BROWSER guard, guard hook | a CLI not on the list |
| probe: no shell, no edits | probe | `permissions.deny` | `[features] shell_tool = false`; no hook | none |
| bypass flag | all | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox`, kept: the sandbox blocks the fleet state dir and 127.0.0.1, which every lane needs | none |
| hook trust and failure | all | n/a | `--dangerously-bypass-hook-trust` (tmux), `onFailure = "block"` | ACP: not proven that codex-acp trusts hooks from its session config |

Gaps on both CLIs, since each is a check on the text of a call: a script built at run time (`eval "$x"`, `bash -c
"$x"`, `python3 -c 'os.system(...)'`), a command run by `find -exec`, `trap` or a file the lane wrote and then runs,
a program called through a variable or a built path, nesting deeper than 3 shells, and codex `write_stdin` into an
exec session already open (it sends no PreToolUse). The CLI desk checks in `lib/fleet_outbox.py` and the lifecycle
role check in `bin/fleet` still refuse those for the outbox and lifecycle verbs.

## Note for the `watch` role (WATCH desk; replaces `listener`)

A watcher that reads a chat web app (for example Teams in the browser) through CDP should expect its tab to "hop":
the app reopens itself as a new tab and closes the old one, often within 1 to 10 seconds of opening. A target id
grabbed right after `new_page` can be gone a moment later. So a watcher should:

- wait about 10 seconds after opening the app before it reads anything;
- then re-find its tab with `list_pages` (by URL or title), not by the id it opened;
- keep and reuse one tab per lane, and re-find it the same way whenever a call reports the target missing.

## Note for the `listen` role (LISTEN desk, #208)

LISTEN took the live-call duty from `watch`: the live-call Monitor, the live-nudge watcher target, `fleet probe hear`,
`fleet listen` and problem probes, and since #230 the call source (`lib/listen_sources/call.py`) and the scheduled
probes too, each on LISTEN's own auto switch. LISTEN is never parked and sends every line to DECIDE intake. `watch`
keeps feeds only, and never messages ROUTE. The same
CDP tab-hop advice as for `watch` applies to a `listen` session that reads a chat web app. The `SessionStart` hook
that arms the live-call watch is now `listen.claude.json`, not `watch.claude.json`.

## Note for the `inbox` role (INBOX desk, #345)

INBOX is opt-in: no kit default starts it; a roles.toml `desks` line or `fleet desks up --only INBOX` does. It runs
`fleet inbox poll` on the kit's `cron:15m` wake (a roles.toml `[wake]` entry beats it; the cost-mode preset never
turns it into `event`, since a poll needs a timer), reads email and chat read-only (chat from a local cache sync, never
the chat app), and sends DECIDE only `TASK-CANDIDATE`, `FYI` and ask lines. It reads only what the human accepted
(`fleet inbox sources`, #402); `accept` and `drop` refuse every `FLEET_ROLE`. Its files start from `watch`'s and add
denies for `fleet outbox stage` and the chat stager's `drafts send` and `drafts stage`, on top of `watch`'s
outbox verbs above: a reply is a draft handed to OUTBOX with `fleet outbox add`. PRs, tickets and feeds stay
`watch`'s. Idle-parkable like `watch` (roles.toml `idle_park`, 10m under the cost-mode preset, so it parks between its 15m wakes, #789); not a night desk.
