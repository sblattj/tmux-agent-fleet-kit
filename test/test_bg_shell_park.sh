#!/usr/bin/env bash
# Issue #390: a worker whose Claude session has a background command running (sessions/<pid>.json status `shell`) is not
# parked: ending the session kills the command. `fleet tick` shows keep-shell, `fleet park` refuses without --force,
# `fleet cleanup` does not list it as quiet, and `fleet night` leaves such a loop lane up. Controls: the same lane with
# status idle is parked as before, a dead pane's leftover `shell` file counts for nothing, a desk with only a Monitor
# is parked by idle_park as before, and one with a command running is not (issue #1124).
# Issue #1096: the refusal says what runs, and a command Claude moved to the background itself (its records carry
# backgroundTaskId, not run_in_background) also holds a lane that is in the middle of a turn, where the status is `busy`.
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

sess() { printf '{"pid":%s,"sessionId":"%s","status":"%s","statusUpdatedAt":1000}\n' "$$" "$(uid "$1")" "$2" > "$FLEET_CLAUDE_HOME/sessions/$1.json"; }
act() { field "$1" action; }
lstat() { jq -r --arg n "$1" '.[$n].status // "live"' "$FLEET_STATE/roster.json"; }
busy() { # N [status]: a turn runs; only a live process's file says so, and this test is one
  printf '{"pid":%s,"sessionId":"%s","status":"%s","statusUpdatedAt":1000}\n' "$$" "$(uid "$1")" "${2:-busy}" > "$FLEET_CLAUDE_HOME/sessions/$1.json"
}
bgrec() { # N id description [purpose]: a Bash call of lane N that now runs in the background, moved there by Claude
  local f ts; f=$FLEET_CLAUDE_HOME/projects/slug/$(uid "$1").jsonl; ts=$(date -u +%Y-%m-%dT%H:%M:%S.000Z)
  jq -cn --arg i "toolu_$2" --arg ts "$ts" --arg d "$3" --argjson p "$([ "${4:-}" = purpose ] && echo '{"run_in_background":true}' || echo '{}')" \
    '{type:"assistant",timestamp:$ts,message:{role:"assistant",content:[{type:"tool_use",id:$i,name:"Bash",input:({command:"sleep 900",description:$d}+$p)}]}}' >> "$f"
  jq -cn --arg i "toolu_$2" --arg t "$2" --arg ts "$ts" --arg x "$([ "${4:-}" = purpose ] && echo "Command running in background with ID: $2. Output is being written to: /tmp/x" || echo "Command was moved to the background (ID: $2) after running for 2s. Output is being written to: /tmp/x")" \
    '{type:"user",timestamp:$ts,message:{role:"user",content:[{type:"tool_result",tool_use_id:$i,content:$x}]},toolUseResult:{stdout:"",backgroundTaskId:$t,backgroundOutputPath:"/tmp/x"}}' >> "$f"
}
bgend() { # N id: its end, as Claude queues it while a turn runs
  jq -cn --arg t "$2" '{type:"queue-operation",operation:"enqueue",content:("<task-notification>\n<task-id>"+$t+"</task-id>\n<status>completed</status>\n</task-notification>")}' \
    >> "$FLEET_CLAUDE_HOME/projects/slug/$(uid "$1").jsonl"
}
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

# ---- #1096: a command Claude moved to the background
cfix claude-achieved "$(uid 10)"; p10=$(mkwin m10); addlane m10 claude worker "$(uid 10)" "$p10"; sess 10 shell
bgrec 10 bmoved10 "Run the long suite"
out=$("$LC" park m10 --no-compact 2>&1); rc=$?
eq "park refuses an idle worker whose moved command still runs" "1 live" "$rc $(lstat m10)"
t "and says which command" has "$out" "Run the long suite" || printf '    %s\n' "$out"
busy 10
out=$("$LC" park m10 --no-compact 2>&1); rc=$?
eq "park refuses it in the middle of a turn too" "1 live" "$rc $(lstat m10)"
t "and says which command there too" has "$out" "Run the long suite" || printf '    %s\n' "$out"
t "the pane is still up" alive "$p10"
bgend 10 bmoved10
out=$("$LC" park m10 --no-compact 2>&1); rc=$?
eq "control: once it ended, the same lane parks as before" "0 parked" "$rc $(lstat m10)" || printf '    %s\n' "$out"
cfix claude-achieved "$(uid 11)"; p11=$(mkwin m11); addlane m11 claude worker "$(uid 11)" "$p11"; busy 11
bgrec 11 bpurp11 "Watch the build" purpose
out=$("$LC" park m11 --no-compact 2>&1); rc=$?
eq "one started in the background on purpose holds a turn the same way" "1 live" "$rc $(lstat m11)"
t "and is named" has "$out" "Watch the build" || printf '    %s\n' "$out"
busy 11 idle
out=$("$LC" park m11 --no-compact 2>&1); rc=$?
eq "control: at an idle prompt Claude runs nothing, whatever the transcript lacks" "0 parked" "$rc $(lstat m11)"
cfix claude-achieved "$(uid 12)"; p12=$(mkwin m12); addlane m12 claude worker "$(uid 12)" "$p12"; busy 12; bgrec 12 bmoved12 "Forced one"
out=$("$LC" park m12 --no-compact --force 2>&1); rc=$?
eq "park --force parks it in a turn too" "0 parked" "$rc $(lstat m12)"

cfix claude-achieved "$(uid 13)"; p13=$(mkwin m13); addlane m13 claude worker "$(uid 13)" "$p13"; busy 13; bgrec 13 bmoved13 "Not readable"
mkdir -p "$T/pybad"; printf '#!/bin/sh\ncase "$*" in *fleet_bg_tasks.py*) exit 1 ;; esac\nexec %s "$@"\n' "$(command -v python3)" > "$T/pybad/python3"; chmod +x "$T/pybad/python3"
out=$(PATH="$T/pybad:$PATH" "$LC" park m13 --no-compact 2>&1); rc=$?
eq "a check that fails is not a lane that runs nothing: refused" "1 live" "$rc $(lstat m13)"
t "and says that it did not read" has "$out" "is in a turn and may have a background command running (can't tell which: its transcript did not read)" || printf '    %s\n' "$out"

cfix claude-achieved "$(uid 14)"; p14=$(mkwin m14); addlane m14 claude worker "$(uid 14)" "$p14"; busy 14
f14=$FLEET_CLAUDE_HOME/projects/slug/$(uid 14).jsonl; mv "$f14" "$T/away.jsonl"
out=$("$LC" park m14 --no-compact 2>&1); rc=$?
eq "a turn with no transcript to read is not parked either" "1 live" "$rc $(lstat m14)"
t "and is not said to run a command, only that it may" has "$out" "may have a background command running (can't tell which: its transcript was not found)" || printf '    %s\n' "$out"
mv "$T/away.jsonl" "$f14"; rm -f "$FLEET_CLAUDE_HOME/sessions/14.json"
chmod 000 "$f14"
out=$("$LC" park m14 --no-compact 2>&1); rc=$?
chmod 600 "$f14"
eq "no session status and a transcript that can't be opened: refused" "1 live" "$rc $(lstat m14)"
t "and is not said to be in a turn" has "$out" "m14 may be in a turn, and may have" || printf '    %s\n' "$out"
bgrec 14 bmoved14 "No status file"
out=$("$LC" park m14 --no-compact 2>&1); rc=$?
eq "with no session status, the transcript still holds the lane" "1 live" "$rc $(lstat m14)"
t "and the command is named" has "$out" "No status file" || printf '    %s\n' "$out"
bgend 14 bmoved14
out=$("$LC" park m14 --no-compact 2>&1); rc=$?
eq "control: with nothing running it parks" "0 parked" "$rc $(lstat m14)" || printf '    %s\n' "$out"
cfix claude-achieved "$(uid 15)"; p15=$(mkwin m15); addlane m15 claude worker "$(uid 15)" "$p15"; busy 15
chmod 000 "$FLEET_CLAUDE_HOME/projects/slug/$(uid 15).jsonl"
out=$("$LC" park m15 --no-compact 2>&1); rc=$?
eq "a transcript that can't be opened: refused" "1 live" "$rc $(lstat m15)"
out=$("$LC" park m15 --force 2>&1); rc=$?
eq "--force with a compact it can't confirm: refused with the way out" "1 live 1" "$rc $(lstat m15) $(grep -c -- '--no-compact parks without it' <<< "$out")" || printf '    %s\n' "$out"
out=$("$LC" park m15 --no-compact --force 2>&1); rc=$?
eq "and --force parks it" "0 parked" "$rc $(lstat m15)" || printf '    %s\n' "$out"
# a subagent's command ends with the session too; its end can be in either transcript
cfix claude-achieved "$(uid 16)"; p16=$(mkwin m16); addlane m16 claude worker "$(uid 16)" "$p16"; busy 16
f16=$FLEET_CLAUDE_HOME/projects/slug/$(uid 16); mv "$f16.jsonl" "$T/keep.jsonl"; : > "$f16.jsonl"
bgrec 16 bsub16 "The subagent's build"; mkdir -p "$f16/subagents"; mv "$f16.jsonl" "$f16/subagents/agent-a1.jsonl"; mv "$T/keep.jsonl" "$f16.jsonl"
out=$("$LC" park m16 --no-compact 2>&1); rc=$?
eq "a subagent's running command holds the lane" "1 live" "$rc $(lstat m16)"
t "and is named" has "$out" "The subagent's build" || printf '    %s\n' "$out"
bgend 16 bsub16; printf '{"type":"system","timestamp":"2026-13-01T00:00:00Z"}\n' >> "$f16.jsonl"
out=$("$LC" park m16 --no-compact 2>&1); rc=$?
eq "control: ended, it parks, a record with month 13 or not" "0 parked" "$rc $(lstat m16)" || printf '    %s\n' "$out"

# a Claude that died leaves a turn and a command open in its transcript: nothing runs any more
sh -c 'exit 0' & dead=$!; wait "$dead"
cfix claude-achieved "$(uid 17)"; p17=$(mkwin m17); addlane m17 claude worker "$(uid 17)" "$p17" "{\"pid\":$$}"; bgrec 17 bdead17 "Died with it"
out=$("$LC" park m17 --no-compact 2>&1); rc=$?
eq "control: no status, but its Claude's process is there: held" "1 live" "$rc $(lstat m17)"
addlane m17 claude worker "$(uid 17)" "$p17" "{\"pid\":$dead}"
out=$("$LC" park m17 --no-compact 2>&1); rc=$?
eq "a lane whose Claude is gone parks" "0 parked" "$rc $(lstat m17)" || printf '    %s\n' "$out"

# Claude stops a finished subagent's command without a word in any transcript: only the output file says so
cfix claude-achieved "$(uid 18)"; p18=$(mkwin m18); addlane m18 claude worker "$(uid 18)" "$p18"; busy 18
f18=$FLEET_CLAUDE_HOME/projects/slug/$(uid 18); mv "$f18.jsonl" "$T/keep.jsonl"
bgrec 18 bsub18 "Dead sub build"; mkdir -p "$f18/subagents"; sed "s#\"/tmp/x\"#\"$T/sub18.out\"#" "$f18.jsonl" > "$f18/subagents/agent-a1.jsonl"; mv "$T/keep.jsonl" "$f18.jsonl"
printf 'building\n' > "$T/sub18.out"
out=$("$LC" park m18 --no-compact 2>&1); rc=$?
eq "control: a subagent's command with no end in its output file holds the lane" "1 live" "$rc $(lstat m18)"
printf '\n[killed]\n' >> "$T/sub18.out"
out=$("$LC" park m18 --no-compact 2>&1); rc=$?
eq "one whose output file says killed does not" "0 parked" "$rc $(lstat m18)" || printf '    %s\n' "$out"

# a crashed Claude leaves its status file behind, also one that says shell
cfix claude-achieved "$(uid 19)"; p19=$(mkwin m19); addlane m19 claude worker "$(uid 19)" "$p19" "{\"pid\":$dead}"
printf '{"pid":%s,"sessionId":"%s","status":"shell","statusUpdatedAt":1000}\n' "$dead" "$(uid 19)" > "$FLEET_CLAUDE_HOME/sessions/$dead.json"
out=$("$LC" park m19 --no-compact 2>&1); rc=$?
eq "a dead Claude's leftover shell status does not hold the lane" "0 parked" "$rc $(lstat m19)" || printf '    %s\n' "$out"

# the lane's Claude went on in another session: that one's commands count
cfix claude-achieved "$(uid 20)"; p20=$(mkwin m20); addlane m20 claude worker "$(uid 20)" "$p20" "{\"pid\":$$}"
bgrec 21 bnew21 "Runs in the new session"; busy 21; mv "$FLEET_CLAUDE_HOME/sessions/21.json" "$FLEET_CLAUDE_HOME/sessions/$$.json"
out=$("$LC" park m20 --no-compact 2>&1); rc=$?
eq "a command of the session the lane's Claude runs now holds the lane" "1 live" "$rc $(lstat m20)"
t "and is named" has "$out" "Runs in the new session" || printf '    %s\n' "$out"
bgend 21 bnew21
# and so does one the first session started, in a turn and while Claude says something runs
bgrec 20 bold20 "Runs since the first session"
out=$("$LC" park m20 --no-compact 2>&1); rc=$?
eq "a command of the session before the change holds the lane" "1 live" "$rc $(lstat m20)" || printf '    %s\n' "$out"
t "and is named" has "$out" "Runs since the first session" || printf '    %s\n' "$out"
bgend 21 bold20  # the new session hears of its end
mv "$FLEET_CLAUDE_HOME/projects/slug/$(uid 20).jsonl" "$T/first.jsonl"
out=$("$LC" park m20 --no-compact 2>&1); rc=$?
eq "the first session's transcript is gone: nothing can say what it started, so refused" "1 live" "$rc $(lstat m20)" || printf '    %s\n' "$out"
t "and says so" has "$out" "one of its transcripts was not found" || printf '    %s\n' "$out"
mv "$FLEET_CLAUDE_HOME/projects/slug/$(uid 21).jsonl" "$T/second.jsonl"
jq -c '.status = "busy"' "$FLEET_CLAUDE_HOME/sessions/$$.json" > "$T/s.json"; cp "$FLEET_CLAUDE_HOME/sessions/$$.json" "$T/was.json"; cp "$T/s.json" "$FLEET_CLAUDE_HOME/sessions/$$.json"
out=$("$LC" park m20 --no-compact 2>&1); rc=$?
eq "both transcripts are gone and Claude says busy: refused" "1 live" "$rc $(lstat m20)" || printf '    %s\n' "$out"
t "and is said to be maybe in a turn" has "$out" "m20 may be in a turn, and may have a background command running (can't tell which" || printf '    %s\n' "$out"
cp "$T/was.json" "$FLEET_CLAUDE_HOME/sessions/$$.json"; mv "$T/second.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(uid 21).jsonl"
mv "$T/first.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(uid 20).jsonl"
printf '{"pid":%s,"sessionId":"%s","status":"shell","statusUpdatedAt":%s000}\n' "$$" "$(uid 21)" "$(date +%s)" > "$FLEET_CLAUDE_HOME/sessions/$$.json"
out=$("$LC" park m20 --no-compact 2>&1); rc=$?
eq "status shell in the new session holds the lane" "1 live" "$rc $(lstat m20)" || printf '    %s\n' "$out"
busy 21; mv "$FLEET_CLAUDE_HOME/sessions/21.json" "$FLEET_CLAUDE_HOME/sessions/$$.json"
out=$("$LC" park m20 --no-compact 2>&1); rc=$?
eq "control: ended, the lane parks" "0 parked" "$rc $(lstat m20)" || printf '    %s\n' "$out"
# an old command with no end on record does not hold a lane whose new session is idle; in a turn it still does
cfix claude-achieved "$(uid 22)"; p22=$(mkwin m22); addlane m22 claude worker "$(uid 22)" "$p22" "{\"pid\":$$}"
bgrec 22 bold22 "Never told of its end"
busy 21; mv "$FLEET_CLAUDE_HOME/sessions/21.json" "$FLEET_CLAUDE_HOME/sessions/$$.json"
out=$("$LC" park m22 --no-compact 2>&1); rc=$?
eq "in a turn of the new session the old command holds the lane" "1 live" "$rc $(lstat m22)" || printf '    %s\n' "$out"
printf '{"pid":%s,"sessionId":"%s","status":"idle","statusUpdatedAt":%s000}\n' "$$" "$(uid 21)" "$(date +%s)" > "$FLEET_CLAUDE_HOME/sessions/$$.json"
out=$("$LC" park m22 --no-compact 2>&1); rc=$?
eq "a new session that is idle has no command running: the lane parks" "0 parked" "$rc $(lstat m22)" || printf '    %s\n' "$out"
rm -f "$FLEET_CLAUDE_HOME/sessions/$$.json"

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
bgrec 6 mv1 "Build it all"
eq "a command Claude moved to the background holds it too (#1099)" keep-shell "$(learn)"
bgend 6 mv1
eq "and once that one ended it is park" park "$(learn)"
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
jq '.loopA.tools = {answer: ["base"], out: ["web"], asks: [{id: "T1", names: ["web"], why: "x", at: "2026-01-01T00:00:00Z", state: "open"}]}' \
  "$FLEET_STATE/roster.json" > "$T/r.json" && cp "$T/r.json" "$FLEET_STATE/roster.json"
out=$(FLEET_NOW=$later "$FLEET" night on --dry-run 2>&1)
t "and one that waits for a tool (#1163)" has "$out" "loopA stays up: it asked for a tool nobody has answered" || printf '    %s\n' "$out"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
