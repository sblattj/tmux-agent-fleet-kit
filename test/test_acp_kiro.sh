#!/usr/bin/env bash
# Issue #294: kiro over ACP. `fleet launch --cli kiro --transport acp` builds the lane's own KIRO_HOME
# (install/kiro-lane-home.sh: allow-all preset at user scope, role agents, fleet mesh, steering, chat.defaultAgent),
# hands it to the agent in the host config (env KIRO_HOME, KIRO_API_KEY unset), records it in the roster (kiroHome)
# for lifecycle code, runs /goal as kiro's bundled goal workflow (_kiro/workflow/new then invoke) and proves the
# run_start marker where kiro_probe goal looks, refuses a v2 session id, and never writes the source home.
# Offline: the stub ACP agent (test/stubs/acp-agent) in kiro mode, scratch state, HOME, tmux -L socket.
# The live acceptance runs against real kiro-cli are test/test_acp_kiro_live.sh (ACP_LIVE=1). Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetacpk.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config
unset KIRO_HOME
export KIRO_API_KEY=stub-not-a-key  # the host must drop it, as the human's kiro-cli wrapper does
export FLEET_KIRO_BIN=$HERE/stubs/kiro  # #331: fleet launch resolves the kiro binary before the ACP agent command; CI has no kiro-cli
export FLEET_TMUX_SOCKET=fleetacpk-$$
export FLEET_TMUX_SESSION=acpksess
export FLEET_STATE=$T/state
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export FLEET_PROOF_TIMEOUT=20
export STUB_ACP_STORE=$T/stub-store
export STUB_ACP_SID_PREFIX=sess_
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
mkdir -p "$FLEET_STATE" "$STUB_ACP_STORE" "$HOME/.kiro/settings" "$HOME/.kiro/agents" "$T/work"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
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
cj() { jq -r "$2" "$A/$1.config.json"; }
store() { jq -r "$2" "$STUB_ACP_STORE/$1.json"; }
wait_for() { local i; for i in $(seq 75); do eval "$1" && return 0; sleep 0.2; done; return 1; }
manifest() { # #331: path, size, mtime, mode of every entry; python, since BSD `stat -f` is filesystem stats on GNU
  python3 -c 'import os, sys
for d, ds, fs in os.walk(sys.argv[1]):
    ds.sort()
    for n in [d] + [os.path.join(d, f) for f in sorted(fs)]:
        st = os.lstat(n); print(os.path.relpath(n, sys.argv[1]), st.st_size, st.st_mtime_ns, oct(st.st_mode))' "$1" | shasum | cut -d' ' -f1
}

# the human's own home: their defaults, an MCP server of theirs, an agent of theirs; no fleet agents, no preset
printf '{"chat.defaultAgent":"main","chat.defaultModel":"some-model","chat.agentEngine":"v3"}\n' > "$HOME/.kiro/settings/cli.json"
printf '{"mcpServers":{"theirs":{"command":"true","args":[]}}}\n' > "$HOME/.kiro/settings/mcp.json"
printf '{"name":"main","prompt":"mine"}\n' > "$HOME/.kiro/agents/main.json"
SRC_BEFORE=$(manifest "$HOME/.kiro")
printf 'reply hi\n' > "$T/p1.txt"

# ---- (1) launch: the lane home, the config handed to the agent, the roster row
out=$(FLEET_GOAL_FILE="$T/parent.json" "$FLEET" launch --no-proof --cli kiro --dir "$T/work" --transport acp k1 prompt "$T/p1.txt" 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
t "launch kiro over acp exits 0" test "$rc" = 0
LH=$FLEET_STATE/acp/kiro/k1
t "roster kiroHome is the lane's own home" test "$(rj k1 kiroHome)" = "$LH"
t "lane home: allow-all preset at user scope" test "$(cat "$LH/settings/permissions.yaml")" = "$(printf 'rules: []\npolicies:\n  - allow-all')"
t "lane home: role agent fleet-worker with its deny rules" jq -e '[.permissions.rules[] | select(.effect == "deny") | .match[]] | index("fleet launch*")' "$LH/agents/fleet-worker.json"
# every role with a kiro agent but the 1.0 desks #653 retired (gone on a fresh state, so not written: #728)
want=$(cd "$HERE/../roles" && ls *.kiro.json | sed 's/\.kiro\.json$//' | grep -cvxE 'watch|learn|listen|browse')
t "lane home: every role agent (a mode switch finds them)" test "$(ls "$LH/agents" | grep -c '^fleet-.*\.json$')" -ge "$want"
t "lane home: no agent for a retired 1.0 desk (#653)" test -z "$(ls "$LH/agents" | grep -E '^fleet-(watch|learn|listen|browse)\.json$')"
t "lane home: steering carries the fleet rules" grep -q 'Fleet operating rules' "$LH/steering/AGENTS.fleet.md"
t "lane home: fleet-worker's server enables fleet_call" jq -e '.mcpServers.fleet.args | (.[0] | endswith("lib/fleet_mesh.py")) and .[1:] == ["serve","--kiro"]' "$LH/agents/fleet-worker.json"
t "lane home: the human's own MCP server kept" jq -e '.mcpServers.theirs' "$LH/settings/mcp.json"
t "lane home: chat.defaultAgent is the role" jq -e '."chat.defaultAgent" == "fleet-worker" and ."chat.defaultModel" == "some-model"' "$LH/settings/cli.json"
t "host config: env KIRO_HOME is the lane home" test "$(cj k1 .env.KIRO_HOME)" = "$LH"
t "host config: KIRO_API_KEY unset" jq -e '.unset | index("KIRO_API_KEY")' "$A/k1.config.json"
t "host config: mode fleet-worker via set_config_option" test "$(cj k1 .config.mode)" = fleet-worker
t "host config: the mode is required (a mode that does not take fails the start)" jq -e '.requireConfig | index("mode")' "$A/k1.config.json"
t "default kiro argv runs acp --agent-engine v3" python3 -c '
import sys; sys.path.insert(0, sys.argv[1]); import fleet_acp_host as h
sys.exit(0 if h.default_argv("kiro")[1:] == ["acp", "--agent-engine", "v3"] else 1)' "$HERE/../lib"
SID1=$(rj k1 session_id)
t "session id is v3-shaped" test "${SID1#sess_}" != "$SID1"
t "agent ran with KIRO_HOME = lane home" test "$(store "$SID1" .env.KIRO_HOME)" = "$LH"
t "agent ran without KIRO_API_KEY" test "$(store "$SID1" .env.KIRO_API_KEY_set)" = false
t "goalless ACP agent drops the caller's goal file" test "$(store "$SID1" .env.FLEET_GOAL_FILE)" = null
t "mode set on the session" wait_for '[ "$(store "$SID1" .config.mode)" = fleet-worker ]'

# ---- (2) reopen keeps the home and rebuilds the preset (a deleted preset never leaves the lane asking)
"$FLEET" stop k1 >/dev/null 2>&1
rm -f "$LH/settings/permissions.yaml"
out=$(FLEET_GOAL_FILE="$T/parent.json" "$FLEET" reopen --no-proof k1 2>&1); rc=$?
t "reopen exits 0" test "$rc" = 0 || echo "$out" | sed 's/^/  | /'
t "reopen keeps the same lane home" test "$(cj k1 .kiroHome)" = "$LH"
t "reopen rebuilt the allow-all preset" grep -qx '  - allow-all' "$LH/settings/permissions.yaml"
t "reopen loads the same session" wait_for '[ "$(store "$SID1" ".loads // 0")" -ge 1 ]'
t "goalless ACP reopen drops the caller's goal file" jq -e \
  '.loadEnv | has("FLEET_GOAL_FILE") and .FLEET_GOAL_FILE == null' "$STUB_ACP_STORE/$SID1.json"
"$FLEET" stop k1 >/dev/null 2>&1

# ---- (3) goal: kiro's bundled goal workflow, the run_start marker where kiro_probe goal looks, lifecycle sees it
"$HERE/../bin/fleet-goal" new "$T/g.json" --goal "make the thing" >/dev/null
"$HERE/../bin/fleet-goal" condition "$T/g.json" > "$T/g.txt"
export STUB_WF_SECS=8
out=$("$FLEET" launch --cli kiro --dir "$T/work" --transport acp k2 goal "$T/g.txt" 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
t "goal launch exits 0" test "$rc" = 0
t "goal launch proves the goal armed" grep -q 'goal=armed' <<< "$out"
GOAL_PATH=$(python3 -c 'import os, sys; print(os.path.abspath(sys.argv[1]))' "$T/g.json")
t "ACP goal file reaches the agent environment" test "$(store "$(rj k2 session_id)" .env.FLEET_GOAL_FILE)" = "$GOAL_PATH"
F2=$A/k2.frames.jsonl
t "workflow/new: bundled://goal on the lane's session" jq -se --arg s "$(rj k2 session_id)" \
  'map(.msg? // .m? // .) | map(select(.method? == "_kiro/workflow/new")) | .[0].params | .workflowPath == "bundled://goal" and .parentSessionId == $s and .sessionId == $s' "$F2"
t "workflow/new: max_iterations is a string" jq -se \
  'map(.msg? // .m? // .) | map(select(.method? == "_kiro/workflow/new")) | .[0].params.inputs | (.max_iterations | type) == "string" and (.prompt | contains("g.json"))' "$F2"
t "workflow/invoke sent" grep -q '_kiro/workflow/invoke' "$F2"
t "no /goal typed as a prompt" bash -c "! grep -F 'session/prompt' '$F2' | grep -qF '/goal'"
t "status busy while the workflow runs" bash -c "python3 '$HERE/../lib/fleet_acp_host.py' ctl k2 status | jq -e '.turn == \"busy\" and .workflow.status == \"running\"'"
t "status idle once run_complete arrives" wait_for "python3 '$HERE/../lib/fleet_acp_host.py' ctl k2 status | jq -e '.turn == \"idle\" and .workflow.status == \"completed\"' >/dev/null"
KM=$(ls "$(rj k2 kiroHome)"/sessions/*/"$(rj k2 session_id)"/messages.jsonl 2>/dev/null)
t "run_start marker in the lane home's messages.jsonl" grep -q 'workflow/run_start' "$KM"
t "lifecycle reads the goal from the lane home (roster kiroHome)" \
  bash -c "'$FLEET' tick 2>/dev/null | grep -E '(^|[^a-z0-9])k2([^a-z0-9]|$)' | grep -q achieved"
"$FLEET" stop k2 >/dev/null 2>&1
SID2=$(rj k2 session_id)
out=$("$FLEET" reopen --no-proof k2 2>&1); rc=$?
t "ACP goal reopen exits 0" test "$rc" = 0 || echo "$out"
t "ACP goal reopen loads the same session" test "$(rj k2 session_id)" = "$SID2"
t "ACP reopened process gets the goal environment and its first prompt names the path" wait_for \
  'jq -e --arg p "$GOAL_PATH" '"'"'.loadEnv.FLEET_GOAL_FILE == $p and (.history[0] | startswith("FLEET_GOAL_FILE names " + $p + "."))'"'"' "$STUB_ACP_STORE/$SID2.json" >/dev/null'
"$FLEET" stop k2 >/dev/null 2>&1

# ---- (4) a v2 session id (no sess_ prefix) fails the start: no goal workflow, no preset, no session/load on v2
out=$(STUB_ACP_SID_PREFIX= "$FLEET" launch --no-proof --cli kiro --dir "$T/work" --transport acp k3 prompt "$T/p1.txt" 2>&1); rc=$?
t "v2 session id refused" test "$rc" != 0
t "v2 refusal says why" grep -q 'not a v3 session' "$A/k3.host.log"

# ---- (5) hooks over ACP (#436): the lane's agent carries the role guard, the host asks kiro to run hooks, and a role
#      with hooks of its own is no longer refused
t "lane home's worker agent carries the role guard" jq -e '[.hooks[]|select(.name=="fleet role guard" and .trigger=="PreToolUse" and .matcher=="shell")]|length==1' "$LH/agents/fleet-worker.json"
t "host asks kiro to run hooks in initialize" jq -se '[.[]|.msg|objects|select(.method=="initialize")|.params.clientCapabilities._meta.kiro.hooks]|length>=1 and all(.enabled==true and .v2==true)' "$A/k1.frames.jsonl"
mkdir -p "$T/roles"; cp "$HERE/../roles/"* "$T/roles/"
jq '.hooks = {agentSpawn: [{command: "true"}]}' "$HERE/../roles/worker.kiro.json" > "$T/roles/worker.kiro.json"
out=$(FLEET_ROLES_DIR=$T/roles "$FLEET" launch --dry-run --cli kiro --dir "$T/work" --transport acp k4 prompt "$T/p1.txt" 2>&1); rc=$?
t "role with its own hooks launches under --transport acp" test "$rc" = 0

# ---- (5b) the guard is also a hook of the lane's home, so goal steps and helpers run it too
t "lane home itself carries the role guard" jq -e '.version=="v1" and (.hooks|length)==1 and (.hooks[0]|.name=="fleet role guard" and .trigger=="PreToolUse" and (.action.command|contains(" kiro-hook worker ")))' "$LH/hooks/fleet-role-guard.json"

# ---- (6) builder guards: never the source home, never without the preset
out=$(bash "$HERE/../install/kiro-lane-home.sh" "$HOME/.kiro" worker "$HOME/.kiro" 2>&1); rc=$?
t "builder refuses the source home as a lane home" test "$rc" != 0
out=$(bash "$HERE/../install/kiro-lane-home.sh" "$T/lh-x" nosuchrole 2>&1); rc=$?
t "builder fails on an unknown role" test "$rc" != 0

# ---- (7) the human's own kiro home is unchanged (acceptance 4)
t "source ~/.kiro unchanged" test "$(manifest "$HOME/.kiro")" = "$SRC_BEFORE"
t "source ~/.kiro has no preset" test ! -e "$HOME/.kiro/settings/permissions.yaml"

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
