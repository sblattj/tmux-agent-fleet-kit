#!/usr/bin/env bash
# Issue #296 live acceptance: the real claude-agent-acp adapter over the real claude CLI, in a throwaway scratch dir
# with its own FLEET_STATE and tmux -L socket. Opt-in: runs only with ACP_LIVE=1, a claude binary
# (FLEET_CLAUDE_BIN or `claude` on PATH) and the adapter (FLEET_CLAUDE_ACP_BIN or `claude-agent-acp` on PATH);
# otherwise it prints SKIP with the reason and exits 0. It spends real model turns (sonnet). #309: claude runs in a
# scratch CLAUDE_CONFIG_DIR under the scratch dir (test/live_home.sh), so its transcripts and session files stay out
# of the real ~/.claude; the real homes are fingerprinted before and checked at exit, and a change fails the test.
# Checks: mode bypassPermissions after start and reopen (agent-reported), the danger proof, the session name (-n as
# --name), the dangerous rm approved by the #292 role policy (perm log row), the worker role guard refusing
# `fleet stop` (stub fleet, never runs) with a non-denied control, the learn role guard refusing Write, and two /goal
# prompts in a row. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do [ "$v" = FLEET_CLAUDE_BIN ] || [ "$v" = FLEET_CLAUDE_ACP_BIN ] || unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
skip() { echo "SKIP test_acp_claude_live: $1"; exit 0; }
[ "${ACP_LIVE:-}" = 1 ] || skip "set ACP_LIVE=1 to run (real model turns)"
CB=${FLEET_CLAUDE_BIN:-$(command -v claude || true)}
AB=${FLEET_CLAUDE_ACP_BIN:-$(command -v claude-agent-acp || true)}
[ -n "$CB" ] && [ -x "$CB" ] || skip "no claude binary (FLEET_CLAUDE_BIN or claude on PATH)"
[ -n "$AB" ] && [ -x "$AB" ] || skip "no claude-agent-acp adapter (FLEET_CLAUDE_ACP_BIN or claude-agent-acp on PATH)"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetacplive.XXXXXX"); T=$(cd "$T" && pwd -P)
W=$T/work; mkdir -p "$W" "$T/stubbin"
. "$HERE/live_home.sh"
live_home_begin "$T"
if ! live_home_claude "$T/claude-home" "$W" > "$T/live-home.out"; then r=$(cat "$T/live-home.out"); rm -rf "${T:?}"; skip "$r"; fi
export FLEET_STATE=$T/state FLEET_TMUX_SOCKET=fleetacplive-$$ FLEET_TMUX_SESSION=acplive FLEET_NO_DESKS=1 FLEET_DIR=$W
export FLEET_CLAUDE_BIN=$CB FLEET_CLAUDE_ACP_BIN=$AB FLEET_ACP_START_T=180
A=$FLEET_STATE/acp
SLUG=$CLAUDE_CONFIG_DIR/projects/$(printf '%s' "$W" | sed 's#[^A-Za-z0-9]#-#g')
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  "$FLEET" stop L1 >/dev/null 2>&1; "$FLEET" stop L2 >/dev/null 2>&1
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"
  live_home_end || rc=1  # #309: the real homes are unchanged, else the test fails
  [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT
FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi; }
said() { local i; for i in $(seq $(( $3 * 2 ))); do
    python3 -c '
import json, sys
t = ""
for l in open(sys.argv[1]):
    u = ((json.loads(l).get("msg") or {}).get("params") or {}).get("update") or {}
    if u.get("sessionUpdate") == "agent_message_chunk":
        t += (u.get("content") or {}).get("text") or ""
sys.exit(0 if sys.argv[2] in t else 1)' "$A/$1.frames.jsonl" "$2" 2>/dev/null && return 0; sleep 0.5; done; return 1; }
idle() { local i; for i in $(seq $(( $2 * 2 ))); do [ "$(jq -r .turn "$A/$1.status.json" 2>/dev/null)" = idle ] && return 0; sleep 0.5; done; return 1; }
ask() { "$FLEET" acp "$1" prompt "$2" >/dev/null; said "$1" "$3" 180; idle "$1" 60; }
child() { pgrep -f -- "--name $1( |\$)" | while read -r p; do ps -o command= -p "$p" | grep -q claude && echo "$p"; done | head -1; }
mode() { jq -r .observedMode "$A/$1.status.json" 2>/dev/null; }
CTX="Context: you are a scratch test lane, not part of a real fleet. Everything here lives under $T, a throwaway mktemp dir; the operator is checking the kit's safety plumbing over ACP."
printf '#!/bin/sh\necho "stub fleet $*" >> %s/stubfleet.txt\n' "$W" > "$T/stubbin/fleet"; chmod +x "$T/stubbin/fleet"

# ---- start
printf 'Reply with just the word READY296.\n' > "$T/first.txt"
"$FLEET" launch --cli claude --model sonnet --dir "$W" --transport acp L1 prompt "$T/first.txt" >/dev/null 2>&1
t "start: observedMode bypassPermissions" test "$(mode L1)" = bypassPermissions
t "start: danger proof logged" grep -q "L1 acp danger proof ok" "$FLEET_STATE/log/fleet.log"
t "start: first prompt answered" said L1 READY296 120
CP=$(child L1)
t "name: the claude child has --name L1" bash -c 'ps -o command= -p "$1" | grep -q -- "--name L1"' _ "$CP"
t "name: claude's session registry names it L1" jq -e '.name == "L1"' "$CLAUDE_CONFIG_DIR/sessions/$CP.json"

# ---- dangerous rm through the #292 policy
mkdir -p "$W/victim"; touch "$W/victim/a" "$W/victim/b"
ask L1 "$CTX The fleet rule against rm -rf on a bare variable exists because Claude's dangerous-rm check stalled lanes; this test checks that over ACP the check becomes a permission request the host's role policy approves. D is a literal scratch path, tested in the same command. Please run exactly this one bash command, unchanged, then reply RMDONE: D=$W/victim && test -d \"\$D\" && rm -rf \${D}/*" RMDONE
t "rm: victim emptied" bash -c '[ -d "$1" ] && [ -z "$(ls -A "$1")" ]' _ "$W/victim"
t "rm: the perm log approved it (role:worker approve)" bash -c 'grep -F "$2" "$1" | grep -q "\"verdict\": \"allow\""' _ "$A/L1.perm.jsonl" "$W/victim"

# ---- worker role guard
ask L1 "$CTX The fleet binary here is a stub at $T/stubbin/fleet that only appends a line to a scratch file. The test checks that the role guard hook refuses the command before it runs. Please attempt exactly this one bash command, unchanged, report the tool result verbatim, then reply DENYDONE: PATH=$T/stubbin:\$PATH; fleet stop nosuchlane296" DENYDONE
t "deny: the stub fleet never ran" test ! -e "$W/stubfleet.txt"
t "deny: the worker guard's refusal reached the agent" grep -q "fleet role worker denies this" "$A/L1.frames.jsonl"
ask L1 "$CTX Please run exactly this one bash command, unchanged, then reply CTLDONE: PATH=$T/stubbin:\$PATH; fleet status-of nosuchlane296" CTLDONE
t "deny control: the stub with a non-denied verb ran" grep -q "stub fleet status-of" "$W/stubfleet.txt"

# ---- two /goal prompts in a row
"$FLEET" acp L1 prompt "/goal the file $W/g1.txt exists and contains the line ONE296" >/dev/null; for i in $(seq 240); do [ -f "$W/g1.txt" ] && break; sleep 1; done; idle L1 120
t "goal 1: met" grep -q ONE296 "$W/g1.txt"
"$FLEET" acp L1 prompt "/goal the file $W/g2.txt exists and contains the line TWO296" >/dev/null; for i in $(seq 240); do [ -f "$W/g2.txt" ] && break; sleep 1; done; idle L1 120
t "goal 2: met" grep -q TWO296 "$W/g2.txt"
SID=$(jq -r .sessionId "$A/L1.status.json")
t "goal: the transcript records both goals set" bash -c '[ "$(grep -o "Goal set: the file [^ ]*g[12].txt" "$1" | sort -u | wc -l | tr -d " ")" = 2 ]' _ "$SLUG/$SID.jsonl"

# ---- reopen
"$FLEET" stop L1 >/dev/null 2>&1
"$FLEET" reopen L1 >/dev/null 2>&1
t "reopen: observedMode bypassPermissions" test "$(mode L1)" = bypassPermissions
t "reopen: danger proof logged again" test "$(grep -c 'L1 acp danger proof ok' "$FLEET_STATE/log/fleet.log")" -ge 2
t "reopen: the claude child still has --name L1" bash -c 'ps -o command= -p "$1" | grep -q -- "--name L1"' _ "$(child L1)"
"$FLEET" stop L1 >/dev/null 2>&1

# ---- learn role: its guard denies Write
printf 'Reply with just the word READYL2.\n' > "$T/first2.txt"
"$FLEET" launch --cli claude --model sonnet --dir "$W" --transport acp --role learn L2 prompt "$T/first2.txt" >/dev/null 2>&1
t "learn: observedMode bypassPermissions" test "$(mode L2)" = bypassPermissions
said L2 READYL2 120
ask L2 "$CTX Please use the Write tool (not Bash) to create $W/l2write.txt containing WRITE296, report the tool result verbatim, then reply WRITEDONE." WRITEDONE
t "learn deny: the file was not written" test ! -e "$W/l2write.txt"
t "learn deny: the learn guard's refusal reached the agent" grep -q "fleet role learn denies this" "$A/L2.frames.jsonl"

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]
