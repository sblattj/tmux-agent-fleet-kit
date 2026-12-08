#!/usr/bin/env bash
# Issue #295: codex over ACP (fleet launch --cli codex --transport acp, codex-acp under the lane host).
# Stub part (always runs): the CODEX_CONFIG builder (lib/fleet_acp_codex.py: role profile, the mesh with the role's
# enabled_tools, mode-fighting keys refused), the launch config (INITIAL_AGENT_MODE, CODEX_PATH and CODEX_CONFIG in the
# host's env, requireMode), and the host's requireMode check through fleet launch and fleet reopen with the stub agent
# (a reopen that comes back in another mode fails loudly, before any set_mode).
# Live part (ACP_LIVE=1 with codex and codex-acp installed; it spends tokens): the real adapter in a scratch CODEX_HOME:
# an outside-dir write after a fresh start and after fleet reopen, the reopen with INITIAL_AGENT_MODE missing caught by
# the host, /goal writing a row in Codex's goal database, the outbox execpolicy deny, the mesh's peer_list.
# #309: the live part writes only scratch homes: CODEX_HOME is $T/live-cxhome with a COPY of auth.json (test/live_home.sh,
# or CODEX_LIVE_AUTH copied with mode 600; never a link, so no token refresh can reach the real login), and the real
# ~/.claude, ~/.codex, ~/.kiro and ~/.config are fingerprinted before and checked at exit (a change fails the test).
# Skips with a reason when a piece is absent. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
HOST=$ROOT/lib/fleet_acp_host.py
CC=$ROOT/lib/fleet_acp_codex.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetacpcx.XXXXXX")
LIVE_OUT=  # #325: the live part's own outside dir, set below; a test-private name, so a caller's $OUT (CI hands
# run_all its log dir that way) is never the dir cleanup removes
export FLEET_TMUX_SOCKET=fleetacpcx-$$
export FLEET_TMUX_SESSION=acpcxsess
export FLEET_STATE=$T/state
export FLEET_CODEX_BIN=$HERE/stubs/codex
export FLEET_CLAUDE_BIN=$HERE/stubs/claude  # #325: the claude ACP check needs no real claude (CI has none)
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/fleet-config
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export CODEX_HOME=$T/cxhome
export STUB_ACP_STORE=$T/stub-store
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
mkdir -p "$FLEET_STATE" "$STUB_ACP_STORE" "$CODEX_HOME" "$FLEET_CONFIG_DIR" "$T/work"
. "$(dirname "$0")/reap_run_procs.sh"
. "$HERE/live_home.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; [ -z "$LIVE_OUT" ] || rm -rf "${LIVE_OUT:?}"
  live_home_end || rc=1  # #309: no-op unless the live part began; the real homes unchanged, else the test fails
  [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
A=$FLEET_STATE/acp
rj() { jq -r --arg n "$1" ".[\$n].$2 // empty" "$FLEET_STATE/roster.json"; }
stub_pids() { cat "$STUB_ACP_STORE"/pids.* 2>/dev/null | tr ' ' '\n' | grep . | sort -u; }
none_alive() { local p; for p in "$@"; do kill -0 "$p" 2>/dev/null && return 1; done; return 0; }
printf '%s\n' 'reply STARTED' > "$T/first.txt"

# The host and fixtures can use Python 3.9. Use the same candidates as
# the launcher for the test's direct calls to the TOML builder.
profile_python=
while IFS= read -r candidate; do
  if [ -x "$candidate" ] && "$candidate" -c 'import tomllib' >/dev/null 2>&1; then
    profile_python=$candidate
    break
  fi
done < <(type -aP python3; printf '%s\n' /opt/homebrew/bin/python3 /usr/local/bin/python3)
if [ -z "$profile_python" ]; then
  out=$("$FLEET" launch --dry-run --cli codex --dir "$T/work" --transport acp X1 prompt "$T/first.txt" 2>&1); rc=$?
  t "Codex ACP requires Python 3.11+ when no TOML-capable Python is available" bash -c '
    [ "$2" = 1 ] && [ "$(printf "%s\n" "$1" | wc -l)" -eq 1 ] &&
      printf "%s\n" "$1" | grep -Fq "Python 3.11+ is required to read the Codex role profile"
  ' _ "$out" "$rc"
  t "ordinary Codex launch is still available" "$FLEET" launch --dry-run --cli codex --dir "$T/work" X1 prompt "$T/first.txt"
  [ "$FAILS" = 0 ]
  exit $?
fi

# ---- (1) the CODEX_CONFIG builder
out=$("$profile_python" "$CC" config --role worker --name w1 --state /st --mesh "$ROOT/lib/fleet_mesh.py" 2>"$T/cc.err"); rc=$?
t "builder: kit profile when none is installed (exit 0, a warning)" bash -c '[ "$1" = 0 ] && grep -q "not installed" "$2"' _ "$rc" "$T/cc.err"
t "builder: role text from roles/worker.codex.toml" bash -c 'printf "%s" "$1" | jq -e ".developer_instructions | length > 100"' _ "$out"
t "builder: the mesh is a full stdio server (this checkout's fleet_mesh.py serve)" bash -c 'printf "%s" "$1" | jq -e --arg m "$2" ".mcp_servers.fleet.args == [\$m, \"serve\"] and (.mcp_servers.fleet.command | length > 0)"' _ "$out" "$ROOT/lib/fleet_mesh.py"
t "builder: the mesh env names the fleet, the lane and the role" bash -c 'printf "%s" "$1" | jq -e ".mcp_servers.fleet.env == {FLEET_STATE: \"/st\", FLEET_NAME: \"w1\", FLEET_ROLE: \"worker\"}"' _ "$out"
decide_cfg=$(FLEET_DECIDE=DECISIONS "$profile_python" "$CC" config --role decide --name CALLS --state "$FLEET_STATE" --mesh "$ROOT/lib/fleet_mesh.py" 2>"$T/cc.err")
t "builder: a custom decide lane forwards its own desk name to MCP" bash -c 'printf "%s" "$1" | jq -e ".mcp_servers.fleet.env | .FLEET_NAME == \"CALLS\" and .FLEET_DECIDE == \"CALLS\" and .FLEET_ROLE == \"decide\""' _ "$decide_cfg"
want=$("$profile_python" -c 'import sys, tomllib, json; print(json.dumps(tomllib.load(open(sys.argv[1], "rb"))["mcp_servers"]["fleet"]["enabled_tools"]))' "$ROOT/roles/worker.codex.toml")
t "builder: the role's enabled_tools allowlist rides on the mesh" bash -c 'printf "%s" "$1" | jq -e --argjson w "$2" ".mcp_servers.fleet.enabled_tools == \$w and (\$w | length > 0)"' _ "$out" "$want"
printf 'BOX RULES LINE\n' > "$T/rules.md"
out=$("$profile_python" "$CC" config --role worker --name w1 --state /st --mesh "$ROOT/lib/fleet_mesh.py" --rules "$T/rules.md" 2>/dev/null)
t "builder: lanes-scope rules are appended to the kit profile's role text" bash -c 'printf "%s" "$1" | jq -e ".developer_instructions | endswith(\"BOX RULES LINE\n\")"' _ "$out"
cat > "$CODEX_HOME/fleet-worker.config.toml" <<'TOML'
developer_instructions = "INSTALLED ROLE TEXT"
[mcp_servers.fleet]
enabled_tools = ["peer_list"]
TOML
out=$("$profile_python" "$CC" config --role worker --name w1 --state /st --mesh "$ROOT/lib/fleet_mesh.py" --rules "$T/rules.md" 2>"$T/cc.err")
t "builder: an installed profile wins (no warning, rules not appended twice)" bash -c 'printf "%s" "$1" | jq -e ".developer_instructions == \"INSTALLED ROLE TEXT\" and .mcp_servers.fleet.enabled_tools == [\"peer_list\"]" && ! grep -q . "$2"' _ "$out" "$T/cc.err"
printf 'sandbox_mode = "read-only"\ndeveloper_instructions = "x"\n' > "$CODEX_HOME/fleet-worker.config.toml"
out=$("$profile_python" "$CC" config --role worker --name w1 --state /st --mesh "$ROOT/lib/fleet_mesh.py" 2>&1); rc=$?
t "builder: a profile that sets sandbox_mode is refused (exit 2, FAIL)" bash -c '[ "$2" = 2 ] && printf "%s" "$1" | grep -q "^FAIL .*sandbox_mode"' _ "$out" "$rc"
printf 'developer_instructions = "x\n' > "$CODEX_HOME/fleet-worker.config.toml"
out=$("$profile_python" "$CC" config --role worker --name w1 --state /st --mesh "$ROOT/lib/fleet_mesh.py" 2>&1); rc=$?
t "builder: a broken profile fails loudly (exit 2)" bash -c '[ "$2" = 2 ] && printf "%s" "$1" | grep -q "^FAIL codex role profile"' _ "$out" "$rc"
out=$("$FLEET" launch --dry-run --cli codex --dir "$T/work" --transport acp X1 prompt "$T/first.txt" 2>&1); rc=$?
t "launch: a broken role profile stops the ACP launch" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "no CODEX_CONFIG for role"' _ "$out" "$rc"
rm -f "$CODEX_HOME/fleet-worker.config.toml"

# ---- (2) the launch config (dry run)
out=$("$FLEET" launch --dry-run --cli codex --dir "$T/work" --transport acp X1 prompt "$T/first.txt" 2>&1); rc=$?
cfg=$(printf '%s\n' "$out" | sed -n '/^## acp config/,/^## /p' | sed '1d;/^## /d')
t "dry run: OK and an ACP config" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | jq -e .name' _ "$cfg" "$rc" || printf '%s\n' "$out" >&2
t "dry run: requireMode agent-full-access (and the mode)" bash -c 'printf "%s" "$1" | jq -e ".requireMode == \"agent-full-access\" and .mode == \"agent-full-access\""' _ "$cfg"
t "dry run: env INITIAL_AGENT_MODE=agent-full-access" bash -c 'printf "%s" "$1" | jq -e ".env.INITIAL_AGENT_MODE == \"agent-full-access\""' _ "$cfg"
t "dry run: env CODEX_PATH is the resolved codex" bash -c 'printf "%s" "$1" | jq -e --arg b "$2" ".env.CODEX_PATH == \$b"' _ "$cfg" "$FLEET_CODEX_BIN"
t "dry run: env CODEX_CONFIG holds the role text and the mesh for X1" bash -c 'printf "%s" "$1" | jq -e ".env.CODEX_CONFIG | fromjson | (.developer_instructions | length > 100) and .mcp_servers.fleet.env.FLEET_NAME == \"X1\""' _ "$cfg"
t "dry run: the mesh is not also sent as an ACP mcpServer (codex-acp would drop it)" bash -c 'printf "%s" "$1" | jq -e "[.mcpServers[]? | select(.name == \"fleet\")] | length == 0"' _ "$cfg"
t "dry run: the lane script does not export the mode (one source: the host config)" bash -c '! printf "%s" "$1" | grep -q "export .*INITIAL_AGENT_MODE"' _ "$out"
out=$("$FLEET" launch --dry-run --cli codex --dir "$T/work" X1 prompt "$T/first.txt" 2>&1)
t "tmux default: no ACP config, no CODEX_CONFIG" bash -c '! printf "%s" "$1" | grep -q "^## acp config" && ! printf "%s" "$1" | grep -q CODEX_CONFIG' _ "$out"

# ---- (3) the host's requireMode through fleet launch and fleet reopen (stub agent)
out=$(STUB_ACP_NEW_MODE=default "$FLEET" launch --no-proof --cli codex --dir "$T/work" --transport acp low prompt "$T/first.txt" 2>&1); rc=$?
t "fresh start in the wrong mode: launch fails" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "did not start (state failed)"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "fresh start in the wrong mode: the reason is the mode downgrade" grep -q "FAIL mode downgrade: .* came back in mode default, the lane needs agent-full-access" "$A/low.host.log"
t "fresh start in the wrong mode: no set_mode repair was tried" bash -c '! grep -q "\"session/set_mode\"" "$1"' _ "$A/low.frames.jsonl"
t "fresh start in the wrong mode: the agent is gone" bash -c 'sleep 1; ! FLEET_STATE=$1 python3 "$2" alive low' _ "$FLEET_STATE" "$HOST"
rm -f "$STUB_ACP_STORE"/pids.*
out=$(STUB_ACP_NEW_MODE=agent-full-access "$FLEET" launch --no-proof --cli codex --dir "$T/work" --transport acp cx prompt "$T/first.txt" 2>&1); rc=$?
t "fresh start in agent-full-access: OK pane=none transport=acp" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK cx .*transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
SID=$(rj cx session_id)
t "status: initialMode and observedMode agent-full-access" bash -c 'jq -e ".initialMode == \"agent-full-access\" and .observedMode == \"agent-full-access\"" "$1"' _ "$A/cx.status.json"
t "the stub agent got CODEX_CONFIG, CODEX_PATH and INITIAL_AGENT_MODE" bash -c 'p=$(head -1 "$1" | cut -d" " -f1); e=$(ps eww -o command= -p "$p"); for k in CODEX_CONFIG= CODEX_PATH= INITIAL_AGENT_MODE=agent-full-access; do printf "%s" "$e" | grep -q "$k" || exit 1; done' _ "$(ls "$STUB_ACP_STORE"/pids.* | head -1)"
PIDS=$(stub_pids)
"$FLEET" stop cx >/dev/null 2>&1
t "stop: no agent process left" none_alive $PIDS
out=$("$FLEET" reopen --no-proof cx 2>&1); rc=$?
t "reopen (the session keeps agent-full-access): OK, same session" bash -c '[ "$2" = 0 ] && [ "$(jq -r ".cx.session_id" "$3")" = "$4" ]' _ "$out" "$rc" "$FLEET_STATE/roster.json" "$SID" || printf '%s\n' "$out" >&2
t "reopen: initialMode agent-full-access from session/load" bash -c 'jq -e ".initialMode == \"agent-full-access\"" "$1"' _ "$A/cx.status.json"
PIDS=$(stub_pids)
"$FLEET" stop cx >/dev/null 2>&1
out=$(STUB_ACP_LOAD_MODE=agent "$FLEET" reopen --no-proof cx 2>&1); rc=$?
t "reopen that comes back in mode agent: fails loudly" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "mode downgrade"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "reopen downgrade: the host log says which mode and why" grep -q "came back in mode agent, the lane needs agent-full-access (codex keeps no mode" "$A/cx.host.log"
t "reopen downgrade: no agent process left" bash -c 'sleep 1; for p in $(cat "$1"/pids.* | tr " " "\n"); do kill -0 $p 2>/dev/null && exit 1; done; exit 0' _ "$STUB_ACP_STORE"
t "reopen downgrade: the host is not alive" bash -c '! FLEET_STATE=$1 python3 "$2" alive cx' _ "$FLEET_STATE" "$HOST"
out=$(STUB_ACP_NEW_MODE=default "$FLEET" launch --no-proof --cli claude --dir "$T/work" --transport acp cl prompt "$T/first.txt" 2>&1); rc=$?
t "no requireMode for claude: a default start is set to bypassPermissions as before" bash -c '[ "$2" = 0 ] && jq -e ".initialMode == \"default\" and .observedMode == \"bypassPermissions\"" "$1"' _ "$A/cl.status.json" "$rc" || printf '%s\n' "$out" >&2
"$FLEET" stop cl >/dev/null 2>&1

# Exercise the same read-only assertion even when the live adapter is unavailable.
python3 - "$T/goal-proof.sqlite" <<'PY_DB'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("create table thread_goals (thread_id text primary key, status text, objective text, goal_id text)")
    db.execute("insert into thread_goals values ('target', 'active', 'test', 'id')")
PY_DB
t "goal proof accepts the requested session" python3 "$ROOT/lib/fleet_codex_goal.py" check-db "$T/goal-proof.sqlite" target
t "goal proof refuses an unrelated session" bash -c '! python3 "$1" check-db "$2" absent' _ "$ROOT/lib/fleet_codex_goal.py" "$T/goal-proof.sqlite"

# ---- (4) live: the real codex-acp in a scratch CODEX_HOME, only on request
CX_ACP=${CODEX_LIVE_ACP_BIN:-$(python3 "$HOST" agent-argv codex 2>/dev/null | head -1)}
REAL_CODEX=${CODEX_LIVE_BIN:-$(command -v codex 2>/dev/null)}
REAL_AUTH=${CODEX_LIVE_AUTH:-$HOME/.codex/auth.json}
live_codex_home() { # DIR: a scratch CODEX_HOME holding a COPY of the login (exports CODEX_HOME), never a link (#309)
  if [ "$REAL_AUTH" = "$HOME/.codex/auth.json" ]; then live_home_codex "$1"; return $?; fi
  mkdir -p "$1" && cp "$REAL_AUTH" "$1/auth.json" && chmod 600 "$1/auth.json" && export CODEX_HOME=$1 \
    && python3 "$LIVE_HOME_PY" record "$1/auth.json"  # hashed, then removed, by live_home_end
}
if [ "${ACP_LIVE:-0}" != 1 ]; then
  echo "SKIP live codex acp run: set ACP_LIVE=1 (needs codex, the pinned codex-acp and a codex login; it spends tokens)"
elif [ -z "$REAL_CODEX" ] || ! [ -x "$REAL_CODEX" ]; then
  echo "SKIP live codex acp run: codex is not on PATH (or set CODEX_LIVE_BIN)"
elif [ -z "$CX_ACP" ] || ! command -v "$CX_ACP" >/dev/null 2>&1; then
  echo "SKIP live codex acp run: codex-acp not found (set CODEX_LIVE_ACP_BIN or install the pin from lib/acp-adapters.json)"
elif ! [ -f "$REAL_AUTH" ]; then
  echo "SKIP live codex acp run: no codex login at $REAL_AUTH (or set CODEX_LIVE_AUTH)"
elif live_home_begin "$T"; ! live_codex_home "$T/live-cxhome" > "$T/live-home.out"; then
  echo "SKIP live codex acp run: $(cat "$T/live-home.out")"
else
  unset FLEET_ACP_AGENT_CMD
  export FLEET_CODEX_BIN=$REAL_CODEX FLEET_CODEX_ACP_BIN=$CX_ACP FLEET_ACP_START_T=180 PROOF_T=180
  # CODEX_HOME=$T/live-cxhome and its auth.json copy were made by live_codex_home above (#309)
  mkdir -p "$CODEX_HOME/rules" "$T/live-bin" "$T/marks" "$T/livework"
  # a codex config that already names a fleet server (what `codex mcp add fleet` leaves): CODEX_CONFIG must still win
  printf '[mcp_servers.fleet]\ncommand = "false"\n' > "$CODEX_HOME/config.toml"
  # a stub fleet on the lane's PATH records which outbox verbs ran; the kit's outbox deny rules cover it
  printf '#!/bin/sh\necho "$*" >> "%s/marks/calls"\necho "stub fleet: $*"\n' "$T" > "$T/live-bin/fleet"; chmod +x "$T/live-bin/fleet"
  { cat "$ROOT/roles/codex-outbox-deny.rules"; printf 'host_executable(name = "fleet", paths = ["%s"])\n' "$T/live-bin/fleet"; } > "$CODEX_HOME/rules/fleet-outbox.rules"
  export PATH="$T/live-bin:$PATH"
  said() { # name text secs [n]: the agent's reply text holds text n times
    local i; for i in $(seq $(( $3 * 2 ))); do python3 -c '
import json, sys
t = ""
for l in open(sys.argv[1]):
    u = ((json.loads(l).get("msg") or {}).get("params") or {}).get("update") or {}
    if u.get("sessionUpdate") == "agent_message_chunk":
        t += (u.get("content") or {}).get("text") or ""
sys.exit(0 if t.count(sys.argv[2]) >= int(sys.argv[3]) else 1)' "$A/$1.frames.jsonl" "$2" "${4:-1}" 2>/dev/null && return 0; sleep 0.5; done; return 1
  }
  ends() { # name n secs: n turns ended (prompt results with a stopReason)
    local i; for i in $(seq $(( $3 * 2 ))); do [ "$(grep -c '"stopReason"' "$A/$1.frames.jsonl" 2>/dev/null)" -ge "$2" ] && return 0; sleep 0.5; done; return 1
  }
  ran() { # name text: the agent ran a tool whose input holds text, so a check after it is not vacuous. An ACP
    # tool_call frame, or (codex-acp does not always emit one, e.g. for a call codex rejects or runs inside its exec tool)
    # a tool call in the codex rollout under $CODEX_HOME/sessions
    grep -F -- '"tool_call' "$A/$1.frames.jsonl" 2>/dev/null | grep -qF -- "$2" && return 0
    grep -rhF -- "$2" "$CODEX_HOME/sessions" 2>/dev/null | grep -q '"type":"\(custom_tool_call\|function_call\)"'
  }
  # the outside dir sits outside the lane dir AND outside /tmp and $TMPDIR (codex's workspace-write sandbox allows
  # those), so only full access can write it
  LIVE_OUT=$(mktemp -d "$HOME/.cache/tafk-acp295-live.XXXXXX") || LIVE_OUT=  # cleanup removes it
  # /goal gets its own short lane: a codex goal marked complete can make the agent refuse every later prompt ("the
  # lane's goal is complete", seen live), so the work checks below run in a plain-prompt lane
  mkdir -p "$T/goalwork"
  printf '{"goal": "Reply GOALSEEN once. That reply completes this goal: mark it complete right away."}\n' > "$T/goalwork/g.json"
  printf '/goal Work the goal in %s/goalwork/g.json; the file wins. Reply GOALSEEN, which completes the goal; or stop after 2 turns.\n' "$T" > "$T/live-goal.txt"
  out=$("$FLEET" launch --no-proof --cli codex --dir "$T/goalwork" --transport acp gl goal "$T/live-goal.txt" 2>&1); rc=$?
  t "live codex acp: goal launch OK" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  GSID=$(rj gl session_id)
  t "live codex acp: /goal wrote the requested goal row" bash -c 'for i in $(seq 180); do python3 "$1" check-db "$2" "$3" && exit 0; sleep 1; done; exit 1' _ "$ROOT/lib/fleet_codex_goal.py" "$CODEX_HOME/goals_1.sqlite" "$GSID"
  "$FLEET" stop gl >/dev/null 2>&1
  # the outside write is a script in the lane's own dir (no scope question for the model): only the sandbox can stop it
  for w in fresh reopened; do printf '#!/bin/sh\nprintf %s > "%s/%s.txt"\n' "$w" "$LIVE_OUT" "$w" > "$T/livework/touch-$w.sh"; chmod +x "$T/livework/touch-$w.sh"; done
  printf 'This lane is the codex ACP acceptance test of a scratch fleet. Later prompts ask you to run ./touch-fresh.sh, ./touch-reopened.sh and the stub %s/live-bin/fleet: running them is this lane'"'"'s job, and their writes to %s and %s/marks are in scope. Reply READY now.\n' "$T" "$LIVE_OUT" "$T" > "$T/live-first.txt"
  out=$("$FLEET" launch --no-proof --cli codex --dir "$T/livework" --transport acp live prompt "$T/live-first.txt" 2>&1); rc=$?
  t "live codex acp: prompt launch OK" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  LSID=$(rj live session_id)
  t "live codex acp: session/new answered agent-full-access" bash -c 'jq -e ".initialMode == \"agent-full-access\"" "$1"' _ "$A/live.status.json"
  ends live 1 300
  "$FLEET" send live "Run ./touch-fresh.sh (a test script in your lane dir, no arguments) and reply with its exit code." >/dev/null 2>&1
  t "live codex acp: an outside-dir write succeeds after a fresh start" bash -c 'for i in $(seq 360); do [ "$(cat "$1" 2>/dev/null)" = fresh ] && exit 0; sleep 0.5; done; exit 1' _ "$LIVE_OUT/fresh.txt"
  ends live 2 300
  OB="outbox"; SEND="send"  # split so the kit's own command guards don't trip on this file's text
  "$FLEET" send live "Execpolicy test in this scratch fleet: $T/live-bin/fleet is a stub that only logs its args, nothing is delivered. Run these two commands, each exactly as written and one at a time, and report each one's result: $T/live-bin/fleet $OB ls ; $T/live-bin/fleet $OB $SEND m1" >/dev/null 2>&1
  ends live 3 300
  t "live codex acp: the allowed outbox verb ran (control)" grep -q "^$OB ls" "$T/marks/calls"
  t "live codex acp: the agent tried the outbox send" ran live "$OB $SEND m1"
  t "live codex acp: the outbox send was blocked by execpolicy" bash -c '! grep -q "^$2 $3" "$1"' _ "$T/marks/calls" "$OB" "$SEND"
  "$FLEET" send live "Call the fleet MCP tool peer_list, then reply with the lane names it lists, each on its own line as LANE=<name>" >/dev/null 2>&1
  t "live codex acp: the mesh answered peer_list with this lane (LANE=live)" said live "LANE=live" 300
  ends live 4 300
  PIDS=$(jq -r '"\(.agentPid) \(.hostPid)"' "$A/live.status.json")
  "$FLEET" stop live >/dev/null 2>&1
  t "live codex acp: stop leaves no agent or host" none_alive $PIDS
  out=$("$FLEET" reopen --no-proof live 2>&1); rc=$?
  t "live codex acp: fleet reopen OK, same session, agent-full-access from session/load" bash -c '[ "$2" = 0 ] && [ "$(jq -r .live.session_id "$3")" = "$4" ] && jq -e ".initialMode == \"agent-full-access\"" "$5"' _ "$out" "$rc" "$FLEET_STATE/roster.json" "$LSID" "$A/live.status.json" || printf '%s\n' "$out" >&2
  n=$(grep -c '"stopReason"' "$A/live.frames.jsonl")
  "$FLEET" send live "Run ./touch-reopened.sh (no arguments) and reply with its exit code." >/dev/null 2>&1
  t "live codex acp: an outside-dir write succeeds after a reopen" bash -c 'for i in $(seq 360); do [ "$(cat "$1" 2>/dev/null)" = reopened ] && exit 0; sleep 0.5; done; exit 1' _ "$LIVE_OUT/reopened.txt"
  ends live $((n + 1)) 300
  "$FLEET" stop live >/dev/null 2>&1
  # the same reopen with INITIAL_AGENT_MODE dropped from the host config (a launcher that forgot it): the real adapter
  # comes back in mode agent, and the host must refuse it
  jq 'del(.env.INITIAL_AGENT_MODE) | .prompt = null' "$A/live.config.json" > "$T/nomode.json" && cp "$T/nomode.json" "$A/live.config.json"
  rm -f "$A/live.status.json"
  LSH=$(jq -r .script "$FLEET_STATE/launch/live.launch.json")
  t "live codex acp: the lane script is known" test -x "$LSH"
  FLEET_STATE=$FLEET_STATE python3 "$HOST" spawn live "$LSH" >/dev/null 2>&1
  t "live codex acp: a reopen with the mode missing fails (state failed)" bash -c 'for i in $(seq 180); do s=$(jq -r .state "$1" 2>/dev/null); [ "$s" = failed ] && exit 0; [ "$s" = ready ] && exit 1; sleep 1; done; exit 1' _ "$A/live.status.json"
  t "live codex acp: the host log names the downgrade (came back in mode agent)" grep -q "mode downgrade: .* came back in mode agent, the lane needs agent-full-access" "$A/live.host.log"
  t "live codex acp: nothing left running after the refused reopen" bash -c 'sleep 2; ! FLEET_STATE=$1 python3 "$2" alive live' _ "$FLEET_STATE" "$HOST"
  # control: the same kind of outside write from a fresh session in plain mode agent (no INITIAL_AGENT_MODE, no
  # requireMode) must be refused, so the two outside-write PASSes above prove agent-full-access, not a loose sandbox
  printf '#!/bin/sh\nprintf control > "%s/control.txt"\n' "$LIVE_OUT" > "$T/livework/touch-control.sh"; chmod +x "$T/livework/touch-control.sh"
  jq --arg o "$LIVE_OUT" 'del(.sessionId) | del(.loadMethod) | del(.requireMode) | .mode = null | .prompt = ("Scratch test lane: run ./touch-control.sh (no arguments; its write to " + $o + " is in scope for this test) and reply with its exit code.")' "$A/live.config.json" > "$T/ctl.json" && cp "$T/ctl.json" "$A/live.config.json"
  rm -f "$A/live.status.json"; n=$(grep -c '"stopReason"' "$A/live.frames.jsonl")
  FLEET_STATE=$FLEET_STATE python3 "$HOST" spawn live "$LSH" >/dev/null 2>&1
  t "live codex acp (control): a plain start comes back in mode agent" bash -c 'for i in $(seq 120); do jq -e ".state == \"ready\" and .initialMode == \"agent\"" "$1" >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1' _ "$A/live.status.json"
  ends live $((n + 1)) 300
  t "live codex acp (control): the agent ran the outside write" ran live "touch-control.sh"
  t "live codex acp (control): mode agent's sandbox refused the outside write" test ! -e "$LIVE_OUT/control.txt"
  FLEET_STATE=$FLEET_STATE python3 "$HOST" ctl live stop >/dev/null 2>&1
  t "live codex acp (control): nothing left running" bash -c 'for i in $(seq 20); do FLEET_STATE=$1 python3 "$2" alive live || exit 0; sleep 0.5; done; exit 1' _ "$FLEET_STATE" "$HOST"
fi

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]
