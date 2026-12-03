#!/usr/bin/env bash
# Issue #291: the ACP lane host (lib/fleet_acp_host.py) and fleet launch --transport acp|tmux.
# Scratch state, a private tmux server, the stub ACP agent (test/stubs/acp-agent). Proves the acceptance:
# launch with no pane, fleet send puts PONG in the frame log, stop leaves no agent processes, a reopen after stop
# recalls a nonce from the earlier session. Then the socket verbs, the config re-sent on every start, park/reopen, and
# that tmux stays the default. A live run with a real ACP CLI (opencode acp) runs only when ACP_LIVE=1 and the
# CLI is on PATH, else it skips with a reason. #309: the live run writes only scratch XDG_DATA_HOME and XDG_STATE_HOME
# dirs under the scratch dir (it only reads ~/.config/opencode); test/live_home.sh fingerprints the real homes before it
# and checks them after it, and a change adds to FAILS. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HOST=$HERE/../lib/fleet_acp_host.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetacp.XXXXXX")
export FLEET_TMUX_SOCKET=fleetacp-$$
export FLEET_TMUX_SESSION=acpsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export STUB_ACP_STORE=$T/stub-store
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
mkdir -p "$FLEET_STATE" "$STUB_ACP_STORE"
. "$(dirname "$0")/reap_run_procs.sh"
. "$HERE/live_home.sh"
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
frames_has() { grep -qF -- "$2" "$A/$1.frames.jsonl"; }  # name text
wait_frames() { # name text [secs]: until an agent frame holds text
  local i; for i in $(seq $(( ${3:-15} * 5 ))); do
    grep -F -- '"dir": "<"' "$A/$1.frames.jsonl" 2>/dev/null | grep -qF -- "$2" && return 0; sleep 0.2; done; return 1
}
wait_count() { # name text n: until n agent frames hold text (15 s)
  local i; for i in $(seq 75); do
    [ "$(grep -F -- '"dir": "<"' "$A/$1.frames.jsonl" 2>/dev/null | grep -cF -- "$2")" -ge "$3" ] && return 0; sleep 0.2; done; return 1
}
agent_said() { # name text [secs] [n]: until the agent's own reply text (agent_message_chunk, joined) holds text n times
  local i; for i in $(seq $(( ${3:-15} * 5 ))); do
    python3 -c '
import json, sys
t = ""
for l in open(sys.argv[1]):
    u = ((json.loads(l).get("msg") or {}).get("params") or {}).get("update") or {}
    if u.get("sessionUpdate") == "agent_message_chunk":
        t += (u.get("content") or {}).get("text") or ""
sys.exit(0 if t.count(sys.argv[2]) >= int(sys.argv[3]) else 1)' "$A/$1.frames.jsonl" "$2" "${4:-1}" 2>/dev/null && return 0; sleep 0.2; done; return 1
}
stub_pids() { cat "$STUB_ACP_STORE"/pids.* 2>/dev/null | tr ' ' '\n' | grep . | sort -u; }
none_alive() { local p; for p in "$@"; do kill -0 "$p" 2>/dev/null && return 1; done; return 0; }
rj() { jq -r --arg n "$1" ".[\$n].$2 // empty" "$FLEET_STATE/roster.json"; }
printf '%s\n' 'remember N-4711' > "$T/first.txt"

# ---- (1) bad transport, refusals, dry run
out=$("$FLEET" launch --dry-run --cli claude --dir "$T" --transport pigeon X1 prompt "$T/first.txt" 2>&1); rc=$?
t "--transport pigeon: refused" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "unknown --transport pigeon"' _ "$out" "$rc"
out=$("$FLEET" launch --dry-run --cli agy --dir "$T" --transport acp X1 prompt "$T/first.txt" 2>&1); rc=$?
t "--transport acp --cli agy: allowed since #320, mode default, host deny rules (test_acp_agy.sh)" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -Eq "\"mode\": *\"default\"" && printf "%s" "$1" | grep -q agyDeny' _ "$out" "$rc"
out=$("$FLEET" launch --dry-run --cli claude --dir "$T" --transport acp X1 prompt "$T/first.txt" 2>&1)
t "dry run: shows the ACP config with bypassPermissions" bash -c 'printf "%s" "$1" | grep -q "^## acp config" && printf "%s" "$1" | grep -q "\"mode\": \"bypassPermissions\""' _ "$out"
t "dry run: no pane, the host serves the socket" bash -c 'printf "%s" "$1" | grep -q "(no pane) fleet_acp_host.py spawn X1"' _ "$out"
t "dry run: the script runs the host serve" bash -c 'printf "%s" "$1" | grep -q "fleet_acp_host.py serve X1"' _ "$out"
t "dry run: CLAUDE_CODE_EXECUTABLE is the resolved claude" bash -c 'printf "%s" "$1" | grep -qF "CLAUDE_CODE_EXECUTABLE=$2"' _ "$out" "$FLEET_CLAUDE_BIN"
out=$("$FLEET" launch --dry-run --cli claude --dir "$T" X1 prompt "$T/first.txt" 2>&1)
t "control: no --transport is tmux (no acp config, a tmux window)" bash -c '! printf "%s" "$1" | grep -q "acp config" && ! printf "%s" "$1" | grep -q fleet_acp_host' _ "$out"
t "no state written by the dry runs" test ! -e "$FLEET_STATE/roster.json"

# ---- (2) acceptance 1: launch with no pane; fleet send "reply PONG" puts PONG in the frame log
out=$("$FLEET" launch --no-proof --cli claude --dir "$T" --transport acp demo-lane prompt "$T/first.txt" 2>&1); rc=$?
t "launch --transport acp: OK pane=none transport=acp" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK demo-lane .*pane=none transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "roster: transport acp, pane null, a session id" bash -c '[ "$(jq -r ".\"demo-lane\".transport" "$1")" = acp ] && [ "$(jq -r ".\"demo-lane\".pane" "$1")" = null ] && [ -n "$(jq -r ".\"demo-lane\".session_id // empty" "$1")" ]' _ "$FLEET_STATE/roster.json"
t "no tmux pane for the lane" bash -c '! tmux -L "$1" list-panes -a -F "#{window_name}" 2>/dev/null | grep -qx demo-lane' _ "$FLEET_TMUX_SOCKET"
SID1=$(rj demo-lane session_id); HPID1=$(rj demo-lane pid)
t "the initial prompt ran (remember: OK remembered)" wait_frames demo-lane "OK remembered"
t "fleet ls: demo-lane alive, pane acp" bash -c '"$1" ls 2>&1 | grep demo-lane | grep -q alive' _ "$FLEET"
out=$("$FLEET" send demo-lane "reply PONG" 2>&1)
t "fleet send: inbox + wake via the acp socket" bash -c 'printf "%s" "$1" | grep -q "wake via acp socket ok"' _ "$out" || printf '%s\n' "$out" >&2
t "PONG in the frame log (an agent frame)" wait_frames demo-lane '"text": "PONG"'
t "every frame is logged both ways (out initialize, in session/update)" bash -c 'grep -q "\"dir\": \">\".*initialize" "$1" && grep -q "\"dir\": \"<\".*session/update" "$1"' _ "$A/demo-lane.frames.jsonl"
t "the stub was set to bypassPermissions (the danger mode is re-sent)" bash -c 'jq -e "any(.setLog[]; . == [\"mode\",\"bypassPermissions\"])" "$1"' _ "$STUB_ACP_STORE/$SID1.json"

# ---- (3) socket verbs: status, prompt --now cancels the running turn, cancel, permission answered allow_once
out=$("$FLEET" acp demo-lane status 2>&1)
t "fleet acp status: ok, state ready, the session" bash -c 'printf "%s" "$1" | grep -q "\"ok\": true" && printf "%s" "$1" | grep -qF "$2"' _ "$out" "$SID1"
"$FLEET" acp demo-lane prompt "sleep 20" >/dev/null 2>&1
sleep 1
"$FLEET" acp demo-lane prompt --now "reply FAST" >/dev/null 2>&1
t "--now: the running turn ends cancelled" wait_frames demo-lane "SLEPT cancelled" 8
t "--now: its prompt runs next" wait_frames demo-lane FAST 8
"$FLEET" acp demo-lane prompt "sleep 20" >/dev/null 2>&1; sleep 1
"$FLEET" acp demo-lane cancel >/dev/null 2>&1
t "cancel: the turn ends cancelled" wait_count demo-lane "SLEPT cancelled" 2
"$FLEET" acp demo-lane prompt perm >/dev/null 2>&1
t "a permission request is answered allow_once (never allow_always)" wait_frames demo-lane '\"optionId\": \"a1\"' 8
t "the answer is logged in perm.jsonl" bash -c 'grep -q allow_once "$1" && ! grep -q "\"chosen\": \"a2\"" "$1"' _ "$A/demo-lane.perm.jsonl"
out=$(FLEET_ROLE=worker "$FLEET" acp demo-lane stop 2>&1); rc=$?
t "a worker can't stop a lane through fleet acp" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "role worker"' _ "$out" "$rc"

# ---- (4) acceptance 2: stop leaves no agent child processes
PIDS=$(stub_pids)
t "the stub agent and its child were running" bash -c '[ -n "$1" ] && for p in $1; do kill -0 $p || exit 1; done' _ "$PIDS"
out=$("$FLEET" stop demo-lane 2>&1)
t "stop: OK stopped transport=acp" bash -c 'printf "%s" "$1" | grep -q "^OK stopped demo-lane transport=acp"' _ "$out" || printf '%s\n' "$out" >&2
t "stop: no agent process left (stub and its child)" none_alive $PIDS
t "stop: the host is gone" none_alive "$HPID1"
t "stop: the socket answers no more" bash -c '! FLEET_STATE=$1 python3 "$2" alive demo-lane' _ "$FLEET_STATE" "$HOST"
t "fleet ls: demo-lane dead" bash -c '"$1" ls 2>&1 | grep demo-lane | grep -q dead' _ "$FLEET"

# ---- (5) acceptance 3: a reopen after stop loads the session and recalls the nonce
out=$("$FLEET" reopen --no-proof demo-lane 2>&1); rc=$?
t "reopen of the stopped lane: ok, on acp" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "reopen: same session id" bash -c '[ "$(jq -r ".\"demo-lane\".session_id" "$1")" = "$2" ]' _ "$FLEET_STATE/roster.json" "$SID1"
t "reopen: the agent was asked session/load" bash -c 'jq -e ".loads >= 1" "$1"' _ "$STUB_ACP_STORE/$SID1.json"
t "reopen: bypassPermissions re-sent on the reopen (twice in all)" bash -c '[ "$(jq "[.setLog[] | select(. == [\"mode\",\"bypassPermissions\"])] | length" "$1")" -ge 2 ]' _ "$STUB_ACP_STORE/$SID1.json"
"$FLEET" send demo-lane recall >/dev/null 2>&1
t "reopen: recall answers the nonce from the earlier session" wait_frames demo-lane "NONCE N-4711"

# ---- (6) park and reopen
PIDS=$(stub_pids)
out=$("$FLEET" park --no-compact demo-lane 2>&1); rc=$?
t "park: OK parked" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK parked demo-lane"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "park: no agent process left" none_alive $PIDS
t "park: roster parked" bash -c '[ "$(jq -r ".\"demo-lane\".status" "$1")" = parked ]' _ "$FLEET_STATE/roster.json"
out=$("$FLEET" reopen --no-proof demo-lane 2>&1); rc=$?
t "reopen of the parked lane: ok" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
"$FLEET" acp demo-lane prompt recall >/dev/null 2>&1
t "after park + reopen: the nonce is still recalled" wait_count demo-lane "NONCE N-4711" 2
out=$("$FLEET" launch --no-proof --cli claude --dir "$T" --transport acp demo-lane prompt "$T/first.txt" 2>&1); rc=$?
t "a second launch over a live ACP lane is refused" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "already live (ACP host"' _ "$out" "$rc"
PIDS=$(stub_pids)
"$FLEET" stop demo-lane >/dev/null 2>&1
t "stop again: no agent process left" none_alive $PIDS

# ---- (7) the host reaps an agent that leaves its child behind (killpg of the agent's group)
rm -f "$STUB_ACP_STORE"/pids.*
STUB_ACP_LEAVE_CHILD=1 "$FLEET" launch --no-proof --cli claude --dir "$T" --transport acp leaky prompt "$T/first.txt" >/dev/null 2>&1
PIDS=$(stub_pids)
"$FLEET" stop leaky >/dev/null 2>&1
t "stop: a child the agent leaves behind is ended too" bash -c '[ -n "$1" ]' _ "$PIDS" && t "stop (leaky): none alive" none_alive $PIDS

# ---- (8) a config error is not fatal; the host records it
FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent" "$FLEET" launch --no-proof --cli claude --model bad-unused --dir "$T" --transport acp cfg prompt "$T/first.txt" >/dev/null 2>&1
t "a lane with a model config starts" bash -c 'FLEET_STATE=$1 python3 "$2" alive cfg' _ "$FLEET_STATE" "$HOST"
SIDC=$(rj cfg session_id)
t "the model is set through session/set_config_option" bash -c 'jq -e ".config.model == \"bad-unused\"" "$1"' _ "$STUB_ACP_STORE/$SIDC.json"
"$FLEET" stop cfg >/dev/null 2>&1

# ---- (9) the default stays tmux: a plain launch gets a pane and no ACP files
"$FLEET" launch --no-proof --cli claude --dir "$T" plain prompt "$T/first.txt" >/dev/null 2>&1
t "tmux default: the lane has a pane" bash -c '[ -n "$(jq -r ".plain.pane // empty" "$1")" ] && [ "$(jq -r ".plain.transport // \"tmux\"" "$1")" != acp ]' _ "$FLEET_STATE/roster.json"
t "tmux default: no ACP socket" test ! -e "$A/plain.sock"
"$FLEET" stop plain >/dev/null 2>&1

# ---- (10) live: a real ACP CLI (opencode acp), only on request
if [ "${ACP_LIVE:-0}" != 1 ]; then
  echo "SKIP live opencode acp run: set ACP_LIVE=1 (needs opencode on PATH and a working model; it spends tokens)"
elif ! command -v opencode >/dev/null 2>&1; then
  echo "SKIP live opencode acp run: opencode is not on PATH"
else
  live_home_begin "$T"
  unset FLEET_ACP_AGENT_CMD
  export FLEET_OPENCODE_BIN; FLEET_OPENCODE_BIN=$(command -v opencode)
  export XDG_DATA_HOME=$T/xdg-data XDG_STATE_HOME=$T/xdg-state
  out=$("$FLEET" launch --no-proof --cli opencode --dir "$T" --transport acp live prompt "$T/first.txt" 2>&1); rc=$?
  t "live opencode acp: launch OK" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  "$FLEET" send live "Reply with exactly the word PONG and nothing else." >/dev/null 2>&1
  t "live opencode acp: the agent replied PONG (agent_message_chunk)" agent_said live PONG 180
  t "live opencode acp: the turn ended (stopReason)" wait_count live stopReason 2
  lp=$(jq -r '"\(.agentPid) \(.hostPid)"' "$A/live.status.json"); lkids=$(pgrep -P "${lp%% *}" | tr '\n' ' ')
  t "live opencode acp: the agent and host pids are known" bash -c '[ -n "${1%% *}" ] && kill -0 ${1%% *}' _ "$lp"
  "$FLEET" stop live >/dev/null 2>&1
  t "live opencode acp: stop leaves no agent, child or host process ($lp $lkids)" none_alive $lp $lkids
  out=$("$FLEET" reopen --no-proof live 2>&1); rc=$?
  t "live opencode acp: reopen OK" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  "$FLEET" send live "What nonce did I ask you to remember? Reply with the nonce only." >/dev/null 2>&1
  t "live opencode acp: the reopened session recalls N-4711 (2nd mention in the agent text)" agent_said live N-4711 180 2
  "$FLEET" stop live >/dev/null 2>&1
  live_home_end || FAILS=$((FAILS+1))  # #309: the real homes are unchanged, else the test fails
fi

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]
