#!/usr/bin/env bash
# Tests for bin/fleet-lifecycle: side runs follow the parent (#18) and show under it (#17). Private tmux server, temp state/claude/codex/kiro homes, fake fleet binary.
# Never touches the default tmux server, ~/.claude, ~/.codex or ~/.kiro. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
LC=$HERE/../bin/fleet-lifecycle
FIX=$HERE/fixtures/lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/lctest.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=lctest-$$
export FLEET_SIDE_WATCH_SPAWN=0  # park/cleanup checks drive sides.jsonl themselves; the watcher has its own suite
export FLEET_TMUX_SESSION=lcs
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN
# issue #125: park checks the lane's CLI binary resolves before it stops anything; never depend on the host's CLIs
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
# never read the real Chrome: a closed port by default, a stub server in the chrome tabs section
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME/sessions/2026/11/18" "$KIRO_HOME/sessions" "$W"
SRVPID=
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  [ -z "$SRVPID" ] || kill "$SRVPID" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

. "$HERE/lifecycle_common.sh"  # helpers, fake opencode server and codex goals db shared by the test_lifecycle*.sh files

# ================================================================ 7. side runs follow the parent (issue #18)
SIDE=$HERE/../lib/fleet_side.py
FLEETBIN=$HERE/../bin/fleet
srow() { python3 "$SIDE" show "$1" 2>/dev/null | jq -r ".$2"; }
dead() { ! kill -0 "$1" 2>/dev/null || ps -o stat= -p "$1" 2>/dev/null | grep -q '^Z'; }
# 7.1 park stops the parent's running side runs and marks them killed
reset_state
pane=$(mkwin L); addlane L claude worker "$(uid 81)" "$pane"
sleep 300 & SPID=$!
sid=$(python3 "$SIDE" start --parent L --host codex --pid "$SPID" 2>&1)
eq "side setup: registered the sleep as S1" S1 "$sid"
pane2=$(mkwin M); addlane M claude worker "$(uid 82)" "$pane2"
sleep 300 & MPID=$!
python3 "$SIDE" start --parent M --host codex --pid "$MPID" >/dev/null 2>&1
out=$("$LC" park L --no-compact 2>&1); rc=$?
eq "park L --no-compact exits 0 with a side run" 0 "$rc"
sleep 1
t "park L killed its side run's pid" dead "$SPID"
eq "park L marked the side run killed" killed "$(srow S1 status)"
t "park L stamped endedAt on the killed run" test -n "$(srow S1 endedAt | grep -v null)"
t "park L stamped notifiedAt, so the watcher sends no completion to the parked parent" test -n "$(srow S1 notifiedAt | grep -v null)"
t "park L wrote nothing into L's inbox" test ! -s "$FLEET_STATE/inbox/L.jsonl"
t "control: park L left another lane's side run alive" kill -0 "$MPID"
eq "control: the other lane's row stays running" running "$(srow S2 status)"
t "park says how many side runs it stopped" has "$out" "OK stopped 1 side run of L"
# a group-leader side run: SIGTERM goes to its whole process group, so a grandchild dies too
python3 -c 'import os,sys; os.setpgid(0,0); os.execvp("sh", ["sh","-c","sleep 300 & echo $! > \"$1\"; wait", "sh", sys.argv[1]])' "$T/gchild" & GPID2=$!
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$T/gchild" ] && break; sleep 0.2; done
GC=$(cat "$T/gchild")
python3 "$SIDE" start --parent M --host agy --pid "$GPID2" >/dev/null 2>&1
out=$("$FLEETBIN" stop M 2>&1); rc=$?
eq "fleet stop M exits 0 with side runs" 0 "$rc"
sleep 1
t "fleet stop M killed its side run's pid" dead "$MPID"
t "fleet stop M killed the group leader" dead "$GPID2"
t "fleet stop M killed the leader's grandchild (process group)" dead "$GC"
eq "fleet stop M marked both its rows killed" "killed killed" "$(srow S2 status) $(srow S3 status)"
t "fleet stop M still closed the pane" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane2"
kill "$SPID" "$MPID" "$GPID2" "$GC" 2>/dev/null

# 7.2 --keep-sides leaves the run alive and marks it orphan
reset_state
pane=$(mkwin L); addlane L claude worker "$(uid 81)" "$pane"
sleep 300 & SPID=$!
python3 "$SIDE" start --parent L --host codex --pid "$SPID" >/dev/null 2>&1
out=$("$LC" park L --no-compact --keep-sides 2>&1); rc=$?
eq "park --keep-sides exits 0" 0 "$rc"
eq "park --keep-sides parked the lane" parked "$(jq -r .L.status "$FLEET_STATE/roster.json")"
sleep 1
t "park --keep-sides left the side pid alive" kill -0 "$SPID"
eq "park --keep-sides marked the row orphan" orphan "$(srow S1 status)"
t "park --keep-sides left endedAt empty (the watcher still enforces the bound)" test "$(srow S1 endedAt)" = null

# 7.3 cleanup lists ORPHAN-SIDE; a dry run changes nothing; --apply --kill-orphans kills it
before=$(cksum < "$FLEET_STATE/sides.jsonl")
dry=$("$LC" cleanup 2>&1)
t "cleanup prints section (6)" has "$dry" "(6) side runs whose parent is parked, done or gone, or whose pid outlived its bound:"
t "cleanup lists ORPHAN-SIDE S1 parent=L" has "$dry" "ORPHAN-SIDE S1 parent=L pid=$SPID"
t "cleanup line carries age and bound" bash -c 'printf "%s" "$1" | grep -Eq "ORPHAN-SIDE S1 parent=L pid=[0-9]+ age=[0-9]+m bound=30m"' _ "$dry"
t "cleanup dry run left the side pid alive" kill -0 "$SPID"
eq "cleanup dry run left sides.jsonl unchanged" "$before" "$(cksum < "$FLEET_STATE/sides.jsonl")"
# controls: a live parent's run under its bound is not listed; a run past its bound is, whatever the parent
pane=$(mkwin P); addlane P claude worker "$(uid 83)" "$pane"
sleep 300 & PPID2=$!
python3 "$SIDE" start --parent P --host codex --pid "$PPID2" >/dev/null 2>&1
sleep 300 & OPID=$!
python3 "$SIDE" start --parent P --host codex --pid "$OPID" --bound 1s >/dev/null 2>&1
sleep 2
dry=$("$LC" cleanup 2>&1)
t "control: cleanup does not list a live parent's run under its bound" hasnt "$dry" "ORPHAN-SIDE S2 "
t "cleanup lists a live parent's run past its bound" has "$dry" "ORPHAN-SIDE S3 parent=P pid=$OPID"
# a live roster entry whose pane is gone counts as a gone parent
addlane G claude worker "$(uid 84)" %9998
sleep 300 & GOPID=$!
python3 "$SIDE" start --parent G --host codex --pid "$GOPID" >/dev/null 2>&1
dry=$("$LC" cleanup 2>&1)
t "cleanup lists a run whose parent's pane is gone" has "$dry" "ORPHAN-SIDE S4 parent=G pid=$GOPID"
"$LC" cleanup --apply >/dev/null 2>&1
t "cleanup --apply without --kill-orphans keeps the orphan side pid" kill -0 "$SPID"
"$LC" cleanup --apply --kill-orphans >/dev/null 2>&1
sleep 1
t "cleanup --apply --kill-orphans killed the orphan side pid" dead "$SPID"
eq "cleanup --apply --kill-orphans marked the row killed" killed "$(srow S1 status)"
t "cleanup --apply --kill-orphans killed the over-bound run" dead "$OPID"
t "control: cleanup --apply --kill-orphans left the live parent's run alive" kill -0 "$PPID2"
eq "control: that row stays running" running "$(srow S2 status)"
kill "$SPID" "$PPID2" "$OPID" "$GOPID" 2>/dev/null
# 7.4 a saved pid alone never ends a side run (issue #494: pids get reused). The saved start has 1 s resolution on macOS, so
# the process that "got" the pid starts more than a second after the run
sedit() { # id jq-filter [pid]: change one row of sides.jsonl, pid as $p
  jq -c --arg id "$1" --argjson p "${3:-0}" "if .id == \$id then $2 else . end" "$FLEET_STATE/sides.jsonl" > "$T/sides.new" && cp "$T/sides.new" "$FLEET_STATE/sides.jsonl"
}
reset_state
pane=$(mkwin L); addlane L claude worker "$(uid 81)" "$pane"
sleep 300 & SPID=$!
python3 "$SIDE" start --parent L --host codex --pid "$SPID" >/dev/null 2>&1
kill "$SPID"; wait "$SPID" 2>/dev/null; sleep 1.2
sleep 300 & OTHER=$!
sedit S1 '.pid = $p' "$OTHER"
sleep 300 & NOSTART=$!
python3 "$SIDE" start --parent L --host codex --pid "$NOSTART" >/dev/null 2>&1
sedit S2 'del(.pidStart)'
python3 -c 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print("up", flush=True); time.sleep(300)' > "$T/deaf" & DEAF=$!
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$T/deaf" ] && break; sleep 0.2; done
python3 "$SIDE" start --parent L --host codex --pid "$DEAF" >/dev/null 2>&1
out=$(FLEET_SIDE_KILL_GRACE=1 "$LC" park L --no-compact 2>&1); rc=$?
eq "side pids: park exits 0" 0 "$rc"
eq "side pids: the lane is parked" parked "$(jq -r .L.status "$FLEET_STATE/roster.json")"
t "reused side pid: park left the other process alone" kill -0 "$OTHER"
eq "reused side pid: the run counts as over" killed "$(srow S1 status)"
t "side run without a saved start: park left it alone" kill -0 "$NOSTART"
eq "side run without a saved start: its row is orphan, not killed" orphan "$(srow S2 status)"
t "side run without a saved start: park says so" has "$out" "WARN side run S2 of L not stopped: can't confirm that pid $NOSTART is still this run"
t "control: a confirmed side run that ignores TERM is ended" dead "$DEAF"
eq "control: its row is killed" killed "$(srow S3 status)"
# the same for cleanup --kill-orphans
sedit S1 '.status = "orphan" | .endedAt = null'
out=$("$LC" cleanup --apply --kill-orphans 2>&1)
t "reused side pid: cleanup does not list it" hasnt "$out" "ORPHAN-SIDE S1 "
t "reused side pid: cleanup left the other process alone" kill -0 "$OTHER"
t "side run without a saved start: cleanup left it alone" kill -0 "$NOSTART"
eq "side run without a saved start: cleanup keeps its row" orphan "$(srow S2 status)"
kill "$OTHER" "$NOSTART" "$DEAF" 2>/dev/null
# ================================================================ 8. side runs under the parent (issue #17)
reset_state
sp=$(mkwin L)
addlane L codex worker "" "$sp"
side_rows() { # one running S1 (7 min in, 2.1M tok) and one done S2
  cat > "$FLEET_STATE/sides.jsonl" <<JSON
{"id":"S1","parent":"L","host":"codex","model":"gpt-x","pid":1,"boundSec":1800,"startedAt":"$(iso_ago 420)","status":"running","endedAt":null,"tokensIn":2000000,"tokensOut":100000,"children":1}
{"id":"S2","parent":"L","host":"agy","model":null,"pid":1,"boundSec":600,"startedAt":"$(iso_ago 900)","status":"done","endedAt":"$(iso_ago 60)","tokensIn":null,"tokensOut":null,"children":0}
JSON
}
side_rows
sj=$("$LC" tick --json)
eq "side: tick --json lane L has one running side row" 1 "$(printf '%s' "$sj" | jq '.[0].sides | length')"
eq "side: tick --json side row is S1" S1 "$(printf '%s' "$sj" | jq -r '.[0].sides[0].id')"
eq "side: tick --json side row is not orphan" false "$(printf '%s' "$sj" | jq -r '.[0].sides[0].orphan')"
st=$("$LC" tick)
t "side: tick text has the child line under L" bash -c 'printf "%s\n" "$1" | grep -A1 "^L " | tail -1 | grep -q "^  -> S1 codex gpt-x 7m/30m 2.1M tok$"' _ "$st"
t "side: tick text hides the done S2" hasnt "$st" "S2"
fl=$(FLEET_TMUX_SOCKET=$FLEET_TMUX_SOCKET bash "$HERE/../bin/fleet" ls)
t "side: fleet ls has the child line under L" bash -c 'printf "%s\n" "$1" | grep -A1 "^L " | tail -1 | grep -q "^  -> S1 codex gpt-x 7m/30m 2.1M tok$"' _ "$fl"
t "side: fleet ls hides the done S2" hasnt "$fl" "S2"
t2=$(mktemp "$T/r.XXXXXX"); jq '.L.status = "parked"' "$FLEET_STATE/roster.json" > "$t2" && mv "$t2" "$FLEET_STATE/roster.json"
t "side: parent parked -> tick line ends in ORPHAN" bash -c '"$1" tick | grep "^  -> S1 " | grep -q " ORPHAN$"' _ "$LC"
eq "side: parent parked -> tick --json orphan true" true "$("$LC" tick --json | jq -r '.[0].sides[0].orphan')"
t2=$(mktemp "$T/r.XXXXXX"); jq 'del(.L)' "$FLEET_STATE/roster.json" > "$t2" && mv "$t2" "$FLEET_STATE/roster.json"
t "side: parent gone -> tick still shows S1 as ORPHAN" bash -c '"$1" tick | grep "^  -> S1 " | grep -q " ORPHAN$"' _ "$LC"
rm -f "$FLEET_STATE/sides.jsonl"
t "side: control: no sides.jsonl -> no child line" bash -c '! "$1" tick | grep -q -- "->"' _ "$LC"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
