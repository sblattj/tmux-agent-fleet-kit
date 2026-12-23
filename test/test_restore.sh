#!/usr/bin/env bash
# Tests for fleet restore, the launch wrapper's TERM/HUP trap, and fleet stop ending a CLI that ignores SIGHUP.
# Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME, stub CLIs. Every signal goes to a pid this test
# captured from its own private tmux panes (never a pattern match). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${RESTORE_TEST_FLEET:-$HERE/../bin/fleet}  # RESTORE_TEST_FLEET: run against an older tree for a red run
T=$(mktemp -d "${TMPDIR:-/tmp}/rstest.XXXXXX")
export FLEET_TMUX_SOCKET=rstest-$$
export FLEET_TMUX_SESSION=rss
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_CONFIG_DIR=$T/config  # never the real roles.toml (issue #190)
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$? p
  # only pids this test recorded from its own panes
  for p in $(cat "$T/pids" 2>/dev/null); do kill -KILL "$p" 2>/dev/null; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude: record its argv per lane name (a tmux window does not inherit this shell's env, so paths are baked in),
# then idle like a CLI waiting for input
cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; pwd -P > "$T/argv/\$n.cwd"
printf '%s\n' "\$@" > "$T/argv/.\$n.\$\$"; mv "$T/argv/.\$n.\$\$" "$T/argv/\$n"  # atomic: a reader never sees half
echo "pid \$\$ \$PPID" >> "$T/argv/\$n.pids"
printf '> '
sleep 600
EOF
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
argsid() { awk 'p {print; exit} $0=="--resume" || $0=="--session-id" {p=1}' "$T/argv/$1" 2>/dev/null; }
argmode() { grep -x -e --resume -e --session-id "$T/argv/$1" 2>/dev/null | head -1; }
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R"; }
tree() { # pid -> it and every descendant
  ps -ax -o pid= -o ppid= | awk -v r="$1" '{k[$1]=$2} END {s[r]=1; do {c=0; for (p in k) if (!(p in s) && (k[p] in s)) {s[p]=1; c=1}} while (c); for (p in s) print p}'
}
panepids() { local p pp; for p in "$@"; do pp=$(tm display-message -p -t "$(pane "$p")" '#{pane_pid}' 2>/dev/null) && [ -n "$pp" ] && tree "$pp"; done; }
goalfix() { # sid state(active|achieved): a claude transcript whose goal is in that state
  local f=$FLEET_CLAUDE_HOME/projects/slug/$1.jsonl
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"<local-command-stdout>Goal set: work the goal file</local-command-stdout>"}}\n' > "$f"
  [ "$2" != achieved ] || printf '{"type":"attachment","timestamp":"2026-11-30T10:05:00Z","attachment":{"type":"goal_status","met":true}}\n' >> "$f"
}
# Issue #190: under parallel load nothing here may wait a fixed time. waitfor polls a condition for up to WAIT_SECS.
WAIT_SECS=${RESTORE_TEST_WAIT:-90}
waitfor() { local end=$(( $(date +%s) + WAIT_SECS )); while ! "$@" 2>/dev/null; do [ "$(date +%s)" -lt "$end" ] || return 1; sleep 0.2; done; }
paneup() { tm list-panes -a -F '#{pane_id}' | grep -qx "$1"; }
panegone() { ! paneup "$1"; }
waitgone() { waitfor panegone "$1"; }
# --no-proof launches return before the stub CLI runs: wait until each lane's stub has written its argv file. Before a
# relaunch, unargv drops the old file so the checks read the new CLI's argv, never the last one's.
waitargv() { local n; for n in "$@"; do waitfor test -s "$T/argv/$n" || echo "    $n's stub CLI never started"; done; }
unargv() { local n; for n in "$@"; do rm -f "$T/argv/$n"; done; }

printf '/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n' "$T/g.json" > "$T/cond.txt"
printf 'work on it\n' > "$T/prompt.txt"

# ---- (1) a fleet: the desks every kit version has, four workers
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
t "desks up (stub claude) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
DESKS="ROUTE DECIDE AUTH OUTBOX"
for n in ACT PARKD DONEG LIVE; do
  lo=$("$FLEET" launch --no-proof --dir "$W" "$n" goal "$T/cond.txt" 2>&1) || printf '    launch %s failed:\n%s\n' "$n" "$lo"
done
waitargv $DESKS ACT PARKD DONEG LIVE
goalfix "$(sid ACT)" active; goalfix "$(sid PARKD)" active; goalfix "$(sid DONEG)" achieved; goalfix "$(sid LIVE)" active
before_ACT=$(sid ACT); before_PARKD=$(sid PARKD); before_DONEG=$(sid DONEG); before_LIVE=$(sid LIVE)
t "every worker has a session id" test -n "$before_ACT" -a -n "$before_PARKD" -a -n "$before_DONEG" -a -n "$before_LIVE"
eq "ACT started on --session-id its roster id" "$before_ACT" "$(argsid ACT)"
# issue #120: every desk and lane launch path hands claude the kit as --plugin-dir <kit root>, so the plugin's MCP
# servers come from plugin.json with CLAUDE_PLUGIN_ROOT set. Checked here for fresh launches (desks up, fleet launch),
# after restore for the resume paths (desks up --resume, reopen), and in (4b) for a reopen by fleet send.
KIT=$(cd "$(dirname "$FLEET")/.." && pwd -P)
plugdir() { awk 'p {print; exit} $0=="--plugin-dir" {p=1}' "$T/argv/$1" 2>/dev/null; }
plugcheck() { # path-label lane...
  local how=$1 n; shift
  for n in "$@"; do eq "#120 $how: $n's claude got --plugin-dir <kit root>" "$KIT" "$(plugdir "$n")"; done
}
plugcheck "fresh (desks up / fleet launch)" $DESKS ACT
t "#120: the kit root has no .mcp.json (a session whose cwd is the checkout would load it as a project config, #113)" \
  test ! -e "$KIT/.mcp.json"
# three desks have a transcript, so they resume their own session (and get a handoff written as the fallback); OUTBOX
# has none, so it is the control that starts a new session
for n in ROUTE DECIDE AUTH; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid "$n").jsonl"
done
for n in $DESKS; do eval "dsid_$n=\$(sid $n)"; done

# PARKD was parked by hand earlier (status parked), so restore leaves it alone even with a dead pane
jq '.PARKD.status = "parked"' "$R" > "$R.t" && mv "$R.t" "$R"

# ---- (2) mass death: SIGTERM every desk's and worker's process tree except LIVE (captured pids only)
victims=$(panepids $DESKS ACT PARKD DONEG)
printf '%s\n' $victims >> "$T/pids"
t "captured the pids to kill (wrapper + CLI per lane)" test "$(printf '%s\n' $victims | wc -l)" -ge 14
deadpanes=$(for n in $DESKS ACT PARKD DONEG; do pane "$n"; done)
kill -TERM $victims 2>/dev/null
for p in $deadpanes; do waitgone "$p" || echo "    pane $p still there"; done
t "every killed lane's pane is gone" bash -c 'for p in $1; do tmux -L "$2" list-panes -a -F "#{pane_id}" | grep -qx "$p" && exit 1; done; exit 0' _ "$deadpanes" "$FLEET_TMUX_SOCKET"
t "LIVE's pane survived" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$(pane LIVE)"
log=$(cat "$FLEET_STATE/log/fleet.log")
t "wrapper trap: ACT left a 'wrapper got SIGTERM' line" has "$log" "ACT wrapper got SIGTERM"
t "wrapper trap: ROUTE left a 'wrapper got SIGTERM' line" has "$log" "ROUTE wrapper got SIGTERM"
t "control: LIVE left no wrapper line" bash -c '! printf "%s" "$1" | grep -q "LIVE wrapper got"' _ "$log"

# ---- (3) dry run: the plan, and nothing written
snap() { (cd "$FLEET_STATE" && find . -type f ! -name '*.lock' -exec cksum {} + | sort); }
s0=$(snap); f3=$FAILS
dry=$("$FLEET" restore --dry-run --no-proof 2>&1); rc=$?
s1=$(snap)
t "restore --dry-run exits 0" test $rc -eq 0 || printf '%s\n' "$dry"
eq "restore --dry-run writes nothing under FLEET_STATE" "$s0" "$s1"
t "dry run plans ACT restore" bash -c 'printf "%s\n" "$1" | grep -q "^ACT  restore  goal active, pane dead"' _ "$dry"
t "dry run names what ACT's last log line was" bash -c 'printf "%s\n" "$1" | grep "^ACT  restore" | grep -q "wrapper got SIGTERM"' _ "$dry"
t "dry run skips PARKD (status parked)" bash -c 'printf "%s\n" "$1" | grep -q "^PARKD  skip  status parked"' _ "$dry"
t "dry run skips DONEG (goal achieved)" bash -c 'printf "%s\n" "$1" | grep -q "^DONEG  skip  goal achieved"' _ "$dry"
t "dry run skips LIVE (live)" bash -c 'printf "%s\n" "$1" | grep -q "^LIVE  skip  live$"' _ "$dry"
t "dry run plans the dead desks" bash -c 'printf "%s\n" "$1" | grep -q "^ROUTE  desk  desk pane dead"' _ "$dry"
t "dry run would run desks up --resume --handoff" bash -c 'printf "%s\n" "$1" | grep -q "^would run: fleet desks up --resume --handoff .*/handoff"' _ "$dry"
# issue #143: ROUTE's row model no longer rides on desks up (it flattened every desk's own model)
t "control: ROUTE's roster row carries a model" test -n "$(jq -r '.ROUTE.model // empty' "$R")"
t "dry run leaves per-desk CLI and model to desks up --resume" bash -c 'l=$(printf "%s\n" "$1" | grep "^would run: fleet desks up --resume"); [ -n "$l" ] && ! printf "%s" "$l" | grep -Eq -- "--(model|cli)"' _ "$dry"
t "dry run would park and reopen ACT" bash -c 'printf "%s\n" "$1" | grep -q "^would run: fleet park ACT --no-compact; fleet reopen ACT"' _ "$dry"
t "dry run ends with fleet ls" bash -c 'printf "%s\n" "$1" | grep -q "^ACT .*claude"' _ "$dry"
[ "$FAILS" -eq "$f3" ] || printf 'dry run output:\n%s\n' "$dry"
# control: the snapshot sees a write
touch "$FLEET_STATE/ctl"; s2=$(snap); rm -f "$FLEET_STATE/ctl"
t "control: the state snapshot changes when a file is written" test "$s0" != "$s2"

# ---- (4) restore
unargv $DESKS ACT
out=$("$FLEET" restore --no-proof 2>&1); rc=$?
waitargv $DESKS ACT
t "restore exits 0" test $rc -eq 0 || printf '%s\n' "$out"
t "restore prints OK restore done" bash -c 'printf "%s\n" "$1" | grep -qx "OK restore done"' _ "$out"
for n in $DESKS ACT; do
  t "$n has a live pane again" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$(pane "$n")"
done
eq "ACT keeps its session id in the roster" "$before_ACT" "$(sid ACT)"
eq "ACT's new CLI was started with --resume" "--resume" "$(argmode ACT)"
eq "ACT's new CLI resumed its own session id" "$before_ACT" "$(argsid ACT)"
eq "ACT status live" live "$(jq -r .ACT.status "$R")"
eq "ACT restore marker cleared" null "$(jq -r '.ACT.restorePending // null' "$R")"
eq "PARKD left parked" parked "$(jq -r .PARKD.status "$R")"
eq "PARKD session id unchanged" "$before_PARKD" "$(sid PARKD)"
t "PARKD not relaunched (no new pane)" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$(pane PARKD)"
eq "DONEG left alone (status still live, achieved goal)" live "$(jq -r '.DONEG.status // "live"' "$R")"
t "DONEG not relaunched" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$(pane DONEG)"
for n in $DESKS; do
  t "$n desk is back (role desk, live pane)" test -n "$(pane "$n")"
done
t "restore wrote ROUTE's handoff" test -s "$FLEET_STATE/handoff/ROUTE.md"
for n in ROUTE DECIDE AUTH; do
  v=dsid_$n
  eq "$n desk keeps its session id in the roster" "${!v}" "$(sid "$n")"
  eq "$n desk's new CLI was started with --resume" "--resume" "$(argmode "$n")"
  eq "$n desk resumed its own session id" "${!v}" "$(argsid "$n")"
done
t "restore said ROUTE resumes its own session" bash -c 'printf "%s\n" "$1" | grep -q "^ROUTE resumes its own session $2"' _ "$out" "$dsid_ROUTE"
t "control: OUTBOX (no transcript) says it starts a new session" bash -c 'printf "%s\n" "$1" | grep -q "^OUTBOX has no session to resume"' _ "$out"
eq "control: OUTBOX's new CLI was started with --session-id" "--session-id" "$(argmode OUTBOX)"
t "control: OUTBOX got a new session id" test "$dsid_OUTBOX" != "$(sid OUTBOX)"
t "restore ended with fleet ls" bash -c 'printf "%s\n" "$1" | grep -q "^== now"' _ "$out"
t "fleet.log has restore done" grep -q "restore done$" "$FLEET_STATE/log/fleet.log"
plugcheck "resume (desks up --resume)" ROUTE DECIDE AUTH
plugcheck "resume (reopen)" ACT

# ---- (4b) issue #120: a message to a parked lane reopens it (fleet send -> fleet reopen --for-message -> fleet launch
# resume), and that claude gets the kit as --plugin-dir too
victims=$(panepids ACT); printf '%s\n' $victims >> "$T/pids"
p=$(pane ACT); kill -TERM $victims 2>/dev/null; waitgone "$p"
jq '.ACT.status = "parked"' "$R" > "$R.t" && mv "$R.t" "$R"
rm -f "$T/argv/ACT"
# the reopen behind send runs a proofed launch of a stub that never passes the env check; it only has to end
out7=$(FLEET_PROOF_TIMEOUT=3 FLEET_NAME=ROUTE "$FLEET" send ACT "wake up" 2>&1); rc=$?
t "#120 fleet send to a parked lane exits 0" test $rc -eq 0 || printf '    %s\n' "$out7"
waitargv ACT
eq "#120 fleet send reopened ACT with --resume" "--resume" "$(argmode ACT)"
eq "#120 fleet send reopened ACT on its own session id" "$before_ACT" "$(argsid ACT)"
plugcheck "resume (fleet send reopen)" ACT

# ---- (5) idempotent: a second run changes nothing
r0=$(jq -S 'map_values(del(.at))' "$R")
out2=$("$FLEET" restore --no-proof 2>&1); rc=$?
t "second restore exits 0" test $rc -eq 0 || printf '%s\n' "$out2"
t "second restore: every desk live" bash -c 'printf "%s\n" "$1" | grep -qx "every desk is live"' _ "$out2"
t "second restore: ACT skipped as live" bash -c 'printf "%s\n" "$1" | grep -q "^ACT  skip  live$"' _ "$out2"
eq "second restore leaves the roster as it was" "$r0" "$(jq -S 'map_values(del(.at))' "$R")"

# ---- (6) a half-done restore (parked, marker set, reopen never ran) is finished on the next run
victims=$(panepids ACT); printf '%s\n' $victims >> "$T/pids"
p=$(pane ACT); kill -TERM $victims 2>/dev/null; waitgone "$p"
jq '.ACT.status = "parked" | .ACT.restorePending = true' "$R" > "$R.t" && mv "$R.t" "$R"
unargv ACT
out3=$("$FLEET" restore --no-proof 2>&1); rc=$?
waitargv ACT
t "half-done: restore exits 0" test $rc -eq 0 || printf '%s\n' "$out3"
t "half-done: ACT planned as reopen" bash -c 'printf "%s\n" "$1" | grep -q "^ACT  reopen  parked by an earlier restore"' _ "$out3"
eq "half-done: ACT live again" live "$(jq -r .ACT.status "$R")"
eq "half-done: ACT resumed its own session id" "$before_ACT" "$(argsid ACT)"
eq "half-done: marker cleared" null "$(jq -r '.ACT.restorePending // null' "$R")"
# control: the same parked lane without the marker is left alone (it was parked on purpose)
victims=$(panepids ACT); printf '%s\n' $victims >> "$T/pids"
p=$(pane ACT); kill -TERM $victims 2>/dev/null; waitgone "$p"
jq '.ACT.status = "parked"' "$R" > "$R.t" && mv "$R.t" "$R"
out4=$("$FLEET" restore --dry-run --no-proof 2>&1)
t "control: parked ACT without the marker is skipped" bash -c 'printf "%s\n" "$1" | grep -q "^ACT  skip  status parked"' _ "$out4"

# ---- (7) role guard: a worker may read the plan (issue #1053: that whole command and nothing more), never run it
out5=$(FLEET_ROLE=worker "$FLEET" restore --dry-run 2>&1); rc=$?
t "FLEET_ROLE=worker restore --dry-run is allowed" test $rc -eq 0 || printf '%s\n' "$out5"
t "and shows the plan" bash -c 'printf "%s\n" "$1" | grep -q "^ACT  skip  status parked"' _ "$out5"
out5=$(FLEET_ROLE=worker "$FLEET" restore --dry-run --no-proof 2>&1); rc=$?
t "with any other option it is refused" test $rc -ne 0
before=$(jq -S . "$R")
out5=$(FLEET_ROLE=worker "$FLEET" restore --no-proof 2>&1); rc=$?
t "FLEET_ROLE=worker restore is refused" test $rc -ne 0
t "and says which roles may" bash -c 'printf "%s\n" "$1" | grep -qi "role"' _ "$out5"
eq "and the list of lanes is unchanged" "$before" "$(jq -S . "$R")"
t "control: no role may run restore --dry-run" test -n "$dry"

# ---- (8) fleet stop ends a CLI that ignores SIGHUP (stuck at a startup dialog), so the name can launch again
cat > "$T/bin/claude-hup" <<EOF
#!/usr/bin/env python3
import os, signal, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
open("$T/hup.pid", "w").write(str(os.getpid()))
print("Is this a project you created or one you trust?"); sys.stdout.flush()
time.sleep(600)
EOF
chmod +x "$T/bin/claude-hup"
FLEET_CLAUDE_BIN=$T/bin/claude-hup "$FLEET" launch --no-proof --dir "$W" STUCK prompt "$T/prompt.txt" >/dev/null 2>&1
waitfor test -s "$T/hup.pid"
hp=$(cat "$T/hup.pid" 2>/dev/null); echo "$hp" >> "$T/pids"
t "the HUP-ignoring stub is running" kill -0 "$hp"
out6=$("$FLEET" stop STUCK 2>&1); rc=$?
t "fleet stop STUCK exits 0" test $rc -eq 0 || printf '%s\n' "$out6"
t "fleet stop ended the CLI that ignored SIGHUP" bash -c '! kill -0 "$1" 2>/dev/null' _ "$hp"
t "fleet stop says it ended the leftover pid" bash -c 'printf "%s" "$1" | grep -q "ended leftover pid"' _ "$out6"

# ---- (9) issue #190: a pty pool that runs dry for a moment. tmux then fails new-window with "fork failed: Device not
# configured"; launch used to retry 5 times back to back and die with tmux's error hidden. A shim tmux fails the next K
# pane-creating calls (K in $T/ptyfail) with tmux's real text, then hands every call to the real tmux.
REALTMUX=$(command -v tmux)
mkdir -p "$T/shim"
cat > "$T/shim/tmux" <<EOF
#!/usr/bin/env bash
case " \$* " in
  *" new-window "*|*" split-window "*)
    k=\$(cat "$T/ptyfail" 2>/dev/null || echo 0)
    if [ "\$k" -gt 0 ]; then echo \$((k - 1)) > "$T/ptyfail"; echo "create window failed: fork failed: Device not configured" >&2; exit 1; fi ;;
esac
exec "$REALTMUX" "\$@"
EOF
chmod +x "$T/shim/tmux"
echo 7 > "$T/ptyfail"  # more than the old 5 back-to-back tries
# issue #290: a fixed 0.1 s retry step instead of the 0.2/0.5/1/2 s backoff; the burst is counted, not timed
out8=$(FLEET_PANE_RETRY_BACKOFF_SCALE=0.1 PATH="$T/shim:$PATH" "$FLEET" launch --no-proof --dir "$W" BURST prompt "$T/prompt.txt" 2>&1); rc=$?
t "#190 launch rides out a burst of 7 pty fork failures" test $rc -eq 0 || printf '    %s\n' "$out8"
eq "#190 the shim's burst was used up" 0 "$(cat "$T/ptyfail")"
waitargv BURST
t "#190 the lane's CLI started after the burst" test -s "$T/argv/BURST"
echo 100000 > "$T/ptyfail"  # a pool that stays dry: the launch ends within its bound and names tmux's error
s=$(date +%s)
out9=$(FLEET_PANE_RETRY=2 PATH="$T/shim:$PATH" "$FLEET" launch --no-proof --dir "$W" DRY prompt "$T/prompt.txt" 2>&1); rc=$?
el=$(( $(date +%s) - s ))
t "#190 launch fails when the pty pool stays dry" test $rc -ne 0
t "#190 its error carries tmux's own text" has "$out9" "fork failed: Device not configured"
t "#190 it gave up within its bound (FLEET_PANE_RETRY=2, took ${el}s)" test "$el" -lt 30
t "control: a launch with no shim still works" bash -c 'echo 0 > "$1/ptyfail"; PATH="$1/shim:$PATH" "$2" launch --no-proof --dir "$3" CALM prompt "$4" >/dev/null 2>&1' _ "$T" "$FLEET" "$W" "$T/prompt.txt"

echo
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
