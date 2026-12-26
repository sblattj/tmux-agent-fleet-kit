#!/usr/bin/env bash
# Issue #390: a worker whose Claude session has a background command running (sessions/<pid>.json status `shell`) is not
# parked: ending the session kills the command. `fleet tick` shows keep-shell, `fleet park` refuses without --force,
# `fleet cleanup` does not list it as quiet, and `fleet night` leaves such a loop lane up. Controls: the same lane with
# status idle is parked as before, a dead pane's leftover `shell` file counts for nothing, a desk with only a Monitor is parked by
# idle_park as before, and one with a command running is not (issue #1124).
# Private tmux server, temp state and homes. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
LC=$HERE/../bin/fleet-lifecycle
FLEET=$HERE/../bin/fleet
FIX=$HERE/fixtures/lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/bgshell.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=bgshell-$$ FLEET_TMUX_SESSION=bgs FLEET_SIDE_WATCH_SPAWN=0
export FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg FLEET_TICK_NO_MESH_SCAN=1 FLEET_PARK_CC_GAP=0.1 FLEET_STOP_WAIT=1
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN FLEET_COST_MODE FLEET_NOW
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$CODEX_HOME/sessions/2026/11/18" "$KIRO_HOME/sessions" "$W" "$FLEET_CONFIG_DIR"
SRVPID=
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  [ -z "$SRVPID" ] || kill "$SRVPID" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
. "$HERE/lifecycle_common.sh"  # helpers shared by the test_lifecycle*.sh files

sess() { printf '{"pid":%s,"sessionId":"%s","status":"%s","statusUpdatedAt":1000}\n' "$1" "$(uid "$1")" "$2" > "$FLEET_CLAUDE_HOME/sessions/$1.json"; }
act() { field "$1" action; }
lstat() { jq -r --arg n "$1" '.[$n].status // "live"' "$FLEET_STATE/roster.json"; }
alive() { tm list-panes -a -F '#{pane_id}' | grep -qx "$1"; }

reset_state
cfix claude-achieved "$(uid 1)"; p1=$(mkwin w1); addlane w1 claude worker "$(uid 1)" "$p1"
cfix claude-achieved "$(uid 2)"; addlane gone claude worker "$(uid 2)" %999; sess 2 shell

# ---- tick
sess 1 idle
eq "control: an achieved worker at an idle prompt is park" park "$(act w1)"
sess 1 busy
eq "the same worker in the middle of a turn is not park (#476)" - "$(act w1)"
sess 1 shell
eq "the same worker with a background shell is keep-shell" keep-shell "$(act w1)"
eq "control: a dead pane's leftover shell file does not keep the lane" park "$(act gone)"

# ---- park
out=$("$LC" park w1 --no-compact 2>&1); rc=$?
neq "park refuses a worker with a background shell" 0 "$rc"
t "the refusal names the background command and --force" bash -c 'printf "%s" "$1" | grep -q "background command" && printf "%s" "$1" | grep -q -- "--force"' _ "$out"
eq "the refused lane stays live" live "$(lstat w1)"
t "and keeps its pane" alive "$p1"
t "and no parking signal is left" test ! -e "$FLEET_STATE/parking/w1"
cfix claude-achieved "$(uid 9)"; p9=$(mkwin w9); addlane w9 claude worker "$(uid 9)" "$p9"; sess 9 shell
out=$("$LC" park w9 --no-compact --force 2>&1); rc=$?
eq "park --force parks it" "0 parked" "$rc $(lstat w9)"
cfix claude-achieved "$(uid 3)"; p3=$(mkwin w3); addlane w3 claude worker "$(uid 3)" "$p3"; sess 3 idle
out=$("$LC" park w3 --no-compact 2>&1); rc=$?
eq "control: an idle worker is parked without --force" "0 parked" "$rc $(lstat w3)"

# ---- cleanup's quiet list (workers with no goal)
for i in 4 5; do
  printf '{"type":"user","timestamp":"2026-01-01T00:00:00Z","message":{"role":"user","content":"work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(uid $i).jsonl"
done
p4=$(mkwin q4); addlane q4 claude worker "$(uid 4)" "$p4"; sess 4 idle
p5=$(mkwin q5); addlane q5 claude worker "$(uid 5)" "$p5"; sess 5 shell
later=$(( $(date +%s) + 10000 ))
out=$(FLEET_NOW=$later "$LC" cleanup 2>&1)
t "control: a quiet goal-less worker is listed" has "$out" "QUIET q4 " || printf '    %s\n' "$out"
t "one with a background shell is not" hasnt "$out" "QUIET q5 "

# ---- a desk past its idle_park: a standing Monitor is status shell too and does not hold it, a command does (#1124)
printf '[idle_park]\nlearn = "10m"\n' > "$T/desk-roles.toml"
task() { # N id tool words input-json: a background task of session N that starts now
  jq -cn --arg ts "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --arg i "$2" --arg n "$3" --arg w "$4" --argjson in "$5" \
    '{type:"assistant",timestamp:$ts,message:{role:"assistant",content:[{type:"tool_use",id:$i,name:$n,input:$in}]}}, {type:"user",timestamp:$ts,message:{role:"user",content:[{type:"tool_result",tool_use_id:$i,content:$w}]}}' \
    >> "$FLEET_CLAUDE_HOME/projects/slug/$(uid "$1").jsonl"
}
learn() { FLEET_ROLES_FILE=$T/desk-roles.toml FLEET_NOW=$later "$LC" tick --json --no-hooks 2>/dev/null | jq -r '.[]|select(.name=="LEARN")|.action'; }
p6=$(mkwin LEARN); addlane LEARN claude learn "$(uid 6)" "$p6"; sess 6 shell
task 6 mon1 Monitor "Monitor started (task mon1, persistent)" '{"command":"tail -f x","description":"Watch x","persistent":true}'
eq "a desk past idle_park with only a Monitor is still park" park "$(learn)"
task 6 cmd1 Bash "Command running in background with ID: cmd1" '{"command":"make all","description":"Build it all","run_in_background":true}'
eq "with a command running too it is kept" keep-shell "$(learn)"
FLEET_ROLES_FILE=$T/desk-roles.toml FLEET_NOW=$later "$LC" cleanup --apply > "$T/cleanup.out" 2>&1
eq "cleanup --apply leaves it up" live "$(lstat LEARN)" || cat "$T/cleanup.out"
out=$(FLEET_ROLES_FILE=$T/desk-roles.toml "$LC" park LEARN --no-compact 2>&1); rc=$?
eq "and park refuses it" "1 live" "$rc $(lstat LEARN)"
t "saying why" has "$out" "background command running" || printf '    %s\n' "$out"
eq "the cost mode's idle park keeps it the same way" keep-shell \
  "$(FLEET_COST_MODE=on FLEET_ROLES_FILE=/dev/null FLEET_NOW=$later "$LC" tick --json --no-hooks 2>/dev/null | jq -r '.[]|select(.name=="LEARN")|.action')"
printf '{"type":"user","message":{"role":"user","content":"<task-notification><task-id>cmd1</task-id><status>completed</status></task-notification>"}}\n' >> "$FLEET_CLAUDE_HOME/projects/slug/$(uid 6).jsonl"
eq "once the command ended it is park again" park "$(learn)"
printf '[idle_park]\noutbox = "10m"\n' > "$T/off-roles.toml"
p77=$(mkwin OUTBOX); addlane OUTBOX claude outbox "$(uid 77)" "$p77"; sess 77 shell
task 77 cmd9 Bash "Command running in background with ID: cmd9" '{"command":"make all","run_in_background":true}'
eq "control: this desk is held as well" true "$(FLEET_ROLES_FILE=$T/off-roles.toml "$LC" tick --json --no-hooks 2>/dev/null | jq -r '.[]|select(.name=="OUTBOX")|.bgShell')"
out=$(FLEET_ROLES_FILE=$T/off-roles.toml "$FLEET" desks off OUTBOX --no-compact 2>&1); rc=$?
eq "a desk that a person turns off is not held by it" "0 parked" "$rc $(lstat OUTBOX)" || printf '    %s\n' "$out"

# ---- night
cfix claude-achieved "$(uid 7)"; p7=$(mkwin loopA); addlane loopA claude worker "$(uid 7)" "$p7"; sess 7 idle
cfix claude-achieved "$(uid 8)"; p8=$(mkwin loopB); addlane loopB claude worker "$(uid 8)" "$p8"; sess 8 shell
printf '{"loops": {"o/r#1": {"lane": "loopA", "state": "waiting-on-us"}, "o/r#2": {"lane": "loopB", "state": "waiting-on-us"}}}\n' \
  > "$FLEET_STATE/pr-loops.json"
out=$(FLEET_NOW=$later "$FLEET" night on --dry-run 2>&1)
t "control: night would park the idle loop lane" has "$out" "would park pr-loop lane loopA" || printf '    %s\n' "$out"
t "night leaves the loop lane with a background shell up" has "$out" "loopB stays up: a background command still runs"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
