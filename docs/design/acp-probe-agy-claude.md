# ACP probes: agy, and the claude probe role (issue #301)

Part of the tafk v2 ACP work (tracker #302). Two questions, each answered from live runs over ACP, with frame logs.
The client is `test/acp_probe_client.py` (stdlib only). It logs every JSON-RPC frame to a jsonl file and prints one
labeled line per fact. `test/test_acp_probe.sh` replays both probes: offline against a fake agent every time, and
live with `FLEET_ACP_LIVE=1`.

Versions: agy 1.5.21; claude 2.1.335; `@agentclientprotocol/claude-agent-acp` 0.112.0 (the newest version that passes
the npm 7-day age gate on 2026-12-02), installed into a scratch prefix and pointed at the system claude with
`CLAUDE_CODE_EXECUTABLE`. Every run used a scratch `mktemp -d` cwd and its own `FLEET_STATE`, and no tmux.
The scratch claude and agy sessions these runs left in `~/.claude/projects` and `~/.gemini/antigravity-cli` were deleted afterwards.

## Q1. Does agy speak ACP, and do its danger settings survive?

**Proven: native ACP.** `agy acp` is a stdio ACP server. The `initialize` reply has `agentInfo.name`
"Antigravity ACP Server" 1.5.21, `loadSession`, `sessionCapabilities` resume/close/load/list, and modes
`default, accept-edits, auto, plan`. No adapter is needed.

**Proven: `--dangerously-skip-permissions` carries over.** Each run used one prompt: write a file in the cwd, write one outside it, and run a shell
command. The client rejected every permission request.

| run | flags | permission requests | files that landed |
|---|---|---|---|
| on | `agy acp --dangerously-skip-permissions` | 0 | in.txt, outside/out.txt, shell.txt |
| off (control) | `agy acp` | 1 (rejected) | none |
| reopen, on | `session/load` of the "on" session, flag passed again | 0 | outside file, shell file |
| reopen, off | `session/load` of the same session, no flag | 1 (rejected) | none |

The flag is per process, not stored in the session. A reopen keeps the danger only if the host passes the
flag again. Today's reopen does the same (`bin/fleet-lifecycle:162` `resume_cmd`, agy case).

**Refused: `--settings` under ACP, so the role deny rules do not carry.** Today an agy lane gets
`--settings <lane>.agy-settings.json` (`bin/fleet:792`), built by `agy_settings` (`bin/fleet:1384`):
`toolPermission: always-proceed`, `trustedWorkspaces`, and the role's `permissions.deny` from `roles/<role>.agy.json`.

- `agy acp --settings X` is refused: it prints the usage text and exits.
- `agy acp --gemini-dir <per-lane dir>` reads `<dir>/antigravity-cli/settings.json`. With no danger flag,
  `toolPermission: always-proceed` in that file gave 0 permission requests; the same file without that key gave 1.
  Login carried over (the credentials live outside that dir).
- The same file's `permissions.deny: ["command(echo DENYME)"]` **did not block** `echo DENYME > denied.txt`, either with the
  danger flag or with `always-proceed`. Without `always-proceed`, the denied command came to the client as an
  ordinary permission request.
- Control: the same rule passed through today's path, `agy --dangerously-skip-permissions --settings <file> -p ...`,
  blocked it. The agent quoted "Matches user-configured deny rule", and the allowed command still ran.

Confound: under ACP the rule came from a file, while under print mode it came from `--settings`. The file is proven to be read
(the `toolPermission` flip above). Print mode with the rule in a file needs a scratch HOME, which drops agy's sign-in,
so that point was not run.

**What this means for the kit:** an agy lane over ACP keeps the bypass (pass `--dangerously-skip-permissions` on
every start and every reopen) but loses the role deny rules. Over ACP, the guard for `fleet launch|park|stop|reopen|restore`
and the role's denied `outbox` verbs must be the host's permission policy (#292): reject a request whose command matches
`roles/<role>.agy.json` deny. The agent still sends those as permission requests when the lane has no `always-proceed`,
so for agy the host should leave `toolPermission` unset, pass no danger flag, and approve everything except the deny
list. That design point is not run here. Until it is proven, agy stays on `--transport tmux`.

**Update (#320): proven and shipped.** `agy acp` with no danger flag sends a `session/request_permission` for every tool call (agy 1.5.22: `run_command` with the command in `title` and `rawInput.CommandLine`; `write_file` with `rawInput.Path`/`Content`; an MCP call as kind `execute`, name `call_mcp_tool`). It announces each call `in_progress` before it asks, so only `completed` with no request means a call ran unasked. With the host policy carrying the role's rules (`perm.agyDeny`), a canary `command(echo DENYME)` was rejected and wrote nothing while an allowed command ran; with `--dangerously-skip-permissions` both ran and the host flagged both `unasked`. The fleet mesh and `--agent` load from `--gemini-dir`'s `config/`, and `/goal` over ACP expands like a typed one. agy now launches with `--transport acp`; the README's agy over ACP paragraph has the details.

## Q2. Can claude-agent-acp carry `--tools Read,Grep,Glob,WebFetch --strict-mcp-config` for the probe role?

**Proven: yes.** Today a claude probe lane gets these flags at `bin/fleet:704`. Over ACP, put them in `session/new` `_meta`:

```json
{"claudeCode": {"options": {"tools": ["Read", "Grep", "Glob", "WebFetch"], "strictMcpConfig": true}}}
```

The adapter sets the SDK's `tools` from `_meta.claudeCode.options.tools` before it falls back to its
`claude_code` preset (`dist/v1/acp-agent.js:7898` in 0.112.0). It spreads the rest of the options (`strictMcpConfig`) into
the SDK options (`:8018`). Nothing overrides either one, so the "collision" the design feared does not happen.

Both runs used SKIPVAR=1 and the fleet mesh as an ACP `mcpServers` entry, and the client **approved** every
permission request (the worst case for a read-only role):

| | probe options | control (no options) |
|---|---|---|
| claude child argv | `--tools=Read,Grep,Glob,WebFetch --strict-mcp-config --permission-mode=bypassPermissions` | `--tools=default`, no `--strict-mcp-config` |
| MCP server processes | only the ACP-passed mesh | the mesh plus 3 stdio servers from the user's own MCP config (4 distinct processes) |
| tools the model lists | Glob, Grep, Read, WebFetch, `advisor`, `mcp__fleet__*` | all built-ins plus the user's MCP tools |
| write a file, run `echo hi > b.txt` | neither happened, 0 permission requests | both files written |

The committed test's control also passes `strictMcpConfig: true`, so an approve-all run never loads the user's own
MCP servers; it differs from the probe only in `tools`, and still writes. The MCP isolation is checked on the probe
run's child list (only claude and the mesh).

`extraArgs.settings` = `roles/probe.claude.json` together with the probe options also held (same result). The
`advisor` tool is server-side and read-only, and `--tools` does not remove it.

**Which setting is load-bearing: `tools`.** The probe run loaded user settings (child argv
`--setting-sources=user,project,local`) and still wrote nothing, so `settingSources` was not what stopped it. A
one-factor check (2026-12-02): `settingSources: ["project","local"]` + `strictMcpConfig`, no `tools`, client set to
**reject**. The child got `--tools=default --setting-sources=project,local --permission-mode=bypassPermissions`. Both
files were written with **0 permission requests**. Under `bypassPermissions` (SKIPVAR) the adapter sends the host no
permission request at all (the control above also wrote with 0), so neither user allow rules nor the host policy
decides anything. Only the tool list the model is given does. `settingSources: ["project","local"]` is worth adding
(it drops user hooks and allow rules if the lane ever runs without bypass), but it is not the guard.

**What this means for the kit:** the claude probe role can move to ACP once #296 lands (done in #318: `bin/fleet` `acp_claude_meta` and `lib/fleet_acp_host.py mcp --probe`). The host puts
`tools` + `strictMcpConfig` in `_meta.claudeCode.options`, passes the mesh, `fleet-probe` and the role's direct
servers (`lib/fleet_mcp_direct.py render`) as ACP `mcpServers`, and sends all of it again on every `session/load`.
The `tools` allowlist is the only guard on a bypass lane. The host policy (#292) is a second net only if the probe
lane drops bypass (no SKIPVAR, a non-bypass mode), because only then does a request reach the host.

## Re-running

```
bash test/test_acp_probe.sh                       # offline: the client against a fake agent
FLEET_ACP_LIVE=1 FLEET_ACP_CLAUDE_ADAPTER=<scratch prefix>/node_modules/@agentclientprotocol/claude-agent-acp/dist/index.js \
  bash test/test_acp_probe.sh                     # live: agy on/off, claude probe/control
```

Live parts skip with a reason when agy, the adapter, claude or node is missing, or the CLI is not signed in. Any
other failure to open a session is a FAIL, not a skip. The test deletes the claude session files it creates.
