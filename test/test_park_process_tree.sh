#!/usr/bin/env bash
# issue #479: fleet park ends the lane's own process tree, also a command the CLI started in its own process group that
# ignores HUP and TERM (OpenCode's shell tool does the first), and says OK only once it is gone. Never a process outside
# that tree, even one with the same command line. PPT_TEST_LC runs the checks against another tree's fleet-lifecycle.
# Private tmux server and temp state; never touches a live lane. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
LC=${PPT_TEST_LC:-$HERE/../bin/fleet-lifecycle}
T=$(mktemp -d "${TMPDIR:-/tmp}/ppt.XXXXXX")
export FLEET_TMUX_SOCKET=ppt-$$ FLEET_TMUX_SESSION=ppt FLEET_STATE=$T/state FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
export FLEET_PARK_CC_GAP=0.1 FLEET_PARK_WAIT=5 FLEET_STOP_WAIT=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN
mkdir -p "$FLEET_STATE/launch" "$FLEET_CLAUDE_HOME/projects" "$CODEX_HOME" "$KIRO_HOME" "$T/work"
R=$FLEET_STATE/roster.json; printf '{}\n' > "$R"
. "$(dirname "$0")/reap_run_procs.sh"
. "$HERE/lane_pane.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS+1)); fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
gone() { ! kill -0 "$1" 2>/dev/null; }
row() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // empty' "$R"; }

# ---- a process that has exited and that nobody has waited for (a zombie) doesn't count as running
python3 - "$T/zombie" <<'PY' &
import os, subprocess, sys, time
p = subprocess.Popen(["sleep", "300"])
open(sys.argv[1] + ".pid", "w").write(str(p.pid))
end = time.time() + 60
while not os.path.exists(sys.argv[1] + ".end") and time.time() < end:
    time.sleep(0.1)
p.kill()  # and no wait: it stays a zombie until this process exits
while not os.path.exists(sys.argv[1] + ".done") and time.time() < end:
    time.sleep(0.1)
PY
HOLDER=$!
for i in $(seq 100); do [ -s "$T/zombie.pid" ] && break; sleep 0.1; done; Z=$(cat "$T/zombie.pid")
id_of() { bash -c '. "$1"; proc_id "$2"' _ "$(dirname "$LC")/../lib/fleet_procs.sh" "$1"; }
zombie() { case $(ps -p "$1" -o stat= 2>/dev/null) in Z*) ;; *) return 1 ;; esac; }
t "zombie: control, it has an id while it runs" test -n "$(id_of "$Z")"
: > "$T/zombie.end"
for i in $(seq 50); do zombie "$Z" && break; sleep 0.1; done
t "zombie: control, ps still lists it once it has exited" zombie "$Z"
eq "zombie: it has no id then" "" "$(id_of "$Z")"
: > "$T/zombie.done"; wait "$HOLDER"

cat > "$T/tool.py" <<'PY'
import os, signal, sys, time
if sys.argv[1] == "tidy":  # cleans up after itself on TERM, which a KILL would not let it
    def term(*_):
        open(sys.argv[2] + ".tidied", "w").close()
        sys.exit(0)
    signal.signal(signal.SIGTERM, term)
if sys.argv[1] == "stubborn":
    for s in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(s, signal.SIG_IGN)
with open(sys.argv[2] + ".tmp", "w") as f:
    f.write(str(os.getpid()))
os.rename(sys.argv[2] + ".tmp", sys.argv[2])
time.sleep(300)
PY
cat > "$T/cli.py" <<'PY'
# a CLI that runs one tool command in its own process group and exits on C-c without ending it
import subprocess, sys, time
subprocess.Popen([sys.executable] + sys.argv[1:], start_new_session=True)
try:
    time.sleep(300)
except KeyboardInterrupt:
    pass
PY
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
waitpid() { local i; for i in $(seq 1 100); do [ -s "$1" ] && { cat "$1"; return 0; }; sleep 0.1; done; return 1; }
lane() { # name cli plain|stubborn -> a live lane whose CLI runs a tool command; sets $tool to that command's pid
  local pane
  pane=$(tm new-window -d -P -F '#{pane_id}' -t "=$FLEET_TMUX_SESSION:" -n "$1" "$(lane_cmd "$FLEET_STATE" "$1" "exec python3 $T/cli.py $T/tool.py $3 $T/$1.pid")")
  jq --arg n "$1" --arg c "$2" --arg p "$pane" --arg d "$T/work" \
    '.[$n] = {name:$n,cli:$c,role:"worker",mode:"prompt",status:"live",pane:$p,session_id:(if $c=="opencode" then "ses_\($n)" else null end),port:null,dir:$d,pid:null,at:"2026-01-01T00:00:00Z"}' "$R" > "$R.t" && mv "$R.t" "$R"
  tool=$(waitpid "$T/$1.pid") || { echo "FAIL setup: $1's command did not start"; exit 1; }
}

# ---- (1) the command the CLI started is gone when park says OK; a neighbour lane and a look-alike stay up
lane NEXT opencode stubborn; next=$tool
for kind in plain stubborn; do
  for cli in opencode codex; do
    n=$cli-$kind
    lane "$n" "$cli" "$kind"
    # same command line, not in the lane's tree
    rm -f "$T/$n.pid"; python3 "$T/tool.py" "$kind" "$T/$n.pid" & twin=$!
    waitpid "$T/$n.pid" >/dev/null
    out=$("$LC" park "$n" --no-compact 2>&1); rc=$?
    eq "$n: park exits 0" 0 "$rc"
    t "$n: park says OK" has "$out" "OK parked $n"
    t "$n: the lane's command is gone" gone "$tool"
    t "$n: it names the process it ended" has "$out" "$tool"
    eq "$n: the row is parked" parked "$(row "$n" status)"
    t "$n: control: a process with the same command line outside the lane still runs" kill -0 "$twin"
    kill -KILL "$twin" 2>/dev/null; wait "$twin" 2>/dev/null
  done
done
t "control: the neighbour lane's command still runs" kill -0 "$next"
t "control: the neighbour lane's pane is open" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$(row NEXT pane)"

# ---- (2) a process that can't be ended: no OK, it is named, the row is not parked, and a second park checks it again
lane STUCK opencode stubborn
export STUCK_PID=$tool
kill() { case "$*" in "-TERM $STUCK_PID"|"-KILL $STUCK_PID") return 0 ;; esac; builtin kill "$@"; }
export -f kill
out=$("$LC" park STUCK --no-compact 2>&1); rc=$?
t "survivor: park exits non-zero" test "$rc" -ne 0
t "survivor: no OK parked" bash -c '! printf "%s" "$1" | grep -q "OK parked"' _ "$out"
t "survivor: park names the pid" has "$out" "pid $STUCK_PID"
t "survivor: the row is not parked" test "$(row STUCK status)" != parked
out=$("$LC" park STUCK --no-compact 2>&1); rc=$?
t "survivor: a second park still refuses, with the pane gone" test "$rc" -ne 0
# a probe parks without a provable session id, but not past a survivor
lane probe-1 opencode stubborn
jq '."probe-1" |= (.role = "probe" | .session_id = null)' "$R" > "$R.t" && mv "$R.t" "$R"
first=$STUCK_PID; STUCK_PID=$tool
out=$("$LC" park probe-1 --no-compact 2>&1); rc=$?
t "survivor of a probe with no id: park fails and names it" bash -c '[ "$1" -ne 0 ] && printf "%s" "$2" | grep -q "pid $3"' _ "$rc" "$out" "$tool"
eq "survivor of a probe with no id: the row is not parked" live "$(row probe-1 status)"
STUCK_PID=$first
out=$("$LC" park probe-1 --no-compact 2>&1); rc=$?
eq "survivor of a probe with no id: once it can be ended, park finishes" "0 parked" "$rc $(row probe-1 status)"
t "survivor of a probe with no id: and it is gone" gone "$tool"
unset -f kill
out=$("$LC" park STUCK --no-compact 2>&1); rc=$?
eq "survivor: once it can be ended, park finishes" "0 parked" "$rc $(row STUCK status)"
t "survivor: and it is gone" gone "$STUCK_PID"
eq "survivor: the leftover note is cleared" "" "$(row STUCK parkLeft)"

# ---- (3) remain-on-exit keeps a dead pane, and tmux goes on naming its old pid. That pid is another process by now: a tmux
# in front of the real one names a bystander's. A request that also asks for pane_dead gets the true dead flag
mkdir "$T/shim"
cat > "$T/shim/tmux" <<SH
#!/usr/bin/env bash
out=\$("$(command -v tmux)" "\$@"); rc=\$?
case "\$*" in *pane_pid*) [ -z "\${OLD_PID:-}" ] || out=\$(sed -E "s/[0-9]+\$/\$OLD_PID/" <<< "\$out") ;; esac
[ -z "\$out" ] || printf '%s\n' "\$out"
exit "\$rc"
SH
chmod +x "$T/shim/tmux"
tm set -g remain-on-exit on
for verb in park stop; do
  lane "dead-$verb" codex plain; pane=$(row "dead-$verb" pane)
  builtin kill -KILL "$tool" "$(tm display-message -p -t "$pane" '#{pane_pid}')"
  for i in $(seq 1 50); do [ "$(tm display-message -p -t "$pane" '#{pane_dead}')" = 1 ] && break; sleep 0.1; done
  eq "dead pane, $verb: setup: the pane is dead and kept" 1 "$(tm display-message -p -t "$pane" '#{pane_dead}')"
  rm -f "$T/by.pid"; python3 "$T/tool.py" plain "$T/by.pid" launch/codex & by=$!
  waitpid "$T/by.pid" >/dev/null
  jq --arg n "dead-$verb" --argjson p "$by" '.[$n].pid = $p' "$R" > "$R.t" && mv "$R.t" "$R"  # the row's pid is as old
  case $verb in park) set -- "$LC" park "dead-$verb" --no-compact ;; stop) set -- "$(dirname "$LC")/fleet" stop "dead-$verb" ;; esac
  out=$(OLD_PID=$by PATH=$T/shim:$PATH "$@" 2>&1); rc=$?
  eq "dead pane, $verb: exits 0" 0 "$rc"
  t "dead pane, $verb: the process that has the old pid now still runs" kill -0 "$by"
  t "dead pane, $verb: the pane is closed" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
  kill -KILL "$by" 2>/dev/null; wait "$by" 2>/dev/null
done
tm set -g remain-on-exit off

# ---- (4) a command that starts another one while park is ending it: the new one is ended too, or park says it still runs
cat > "$T/late.py" <<'PY'
# on TERM: start a stubborn command and wait for it, as a script's cleanup step does
import os, signal, subprocess, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
def term(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # inherited, so the new command ignores TERM from its first moment
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", sys.argv[3]], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=open(sys.argv[3] + ".err", "w"))  # the pane is closed
    with open(sys.argv[3] + ".late", "w") as f:
        f.write(str(p.pid))
    p.wait()
signal.signal(signal.SIGTERM, term)
with open(sys.argv[3] + ".tmp", "w") as f:
    f.write(str(os.getpid()))
os.rename(sys.argv[3] + ".tmp", sys.argv[3])
while True:
    time.sleep(1)
PY
mv "$T/cli.py" "$T/cli0.py"
sed "s#\[sys.executable\] + sys.argv\[1:\]#[sys.executable, '$T/late.py'] + sys.argv[1:]#" "$T/cli0.py" > "$T/cli.py"
lane LATE codex plain
out=$("$LC" park LATE --no-compact 2>&1); rc=$?
late=$(cat "$T/LATE.pid.late" 2>/dev/null)
t "late command: setup: it was started during the park" test -n "$late"
eq "late command: park exits 0" "0 parked" "$rc $(row LATE status)"
t "late command: the first command is gone" gone "$tool"
t "late command: the one it started is gone" gone "${late:-$$}"
t "late command: park names it" has "$out" "${late:-no pid}"
# the same with a late command that can't be ended
lane LATE2 codex plain
kill() { local l; l=$(cat "$LATE_FILE" 2>/dev/null); case "$*" in "-TERM $l"|"-KILL $l") return 0 ;; esac; builtin kill "$@"; }
export -f kill; export LATE_FILE=$T/LATE2.pid.late
out=$("$LC" park LATE2 --no-compact 2>&1); rc=$?
unset -f kill
late=$(cat "$LATE_FILE" 2>/dev/null)
t "late survivor: park exits non-zero" test "$rc" -ne 0
t "late survivor: park names it" has "$out" "pid ${late:-not known}"
t "late survivor: the row is not parked" test "$(row LATE2 status)" != parked
[ -z "$late" ] || kill -KILL "$late" 2>/dev/null
mv "$T/cli0.py" "$T/cli.py"

# ---- (5) a recorded pid that is another process by now is not the lane's. The same process keeps its start time when it turns
# into another command, and its command line when the start time reads a second off
. "$(dirname "$LC")/../lib/fleet_procs.sh"
sleep 300 & by=$!
for i in $(seq 1 100); do id=$(proc_id "$by"); case $id in *$'\tsleep 300') break ;; esac; sleep 0.1; done  # bash until it runs sleep
start=${id%%$'\t'*} args=${id#*$'\t'}
t "same process: same start time, another command line" same_proc "$by" "$start" "another command"
t "same process: same command line, another start time" same_proc "$by" "Thu Jan 1 00:00:00 2026" "$args"
t "another process: neither is the same" bash -c '. "$1"; ! same_proc "$2" "Thu Jan 1 00:00:00 2026" "another command"' _ "$(dirname "$LC")/../lib/fleet_procs.sh" "$by"
lane OLD codex plain
jq --arg l "$by"$'\tThu Jan 1 00:00:00 2026\tanother command' '.OLD.parkLeft = $l' "$R" > "$R.t" && mv "$R.t" "$R"
out=$("$LC" park OLD --no-compact 2>&1); rc=$?
eq "a pid from an earlier park that is another process now: park exits 0" "0 parked" "$rc $(row OLD status)"
t "and that process still runs" builtin kill -0 "$by"
builtin kill -KILL "$by" 2>/dev/null; wait "$by" 2>/dev/null

# ---- (6) a command gets TERM and time to clean up before it gets KILL
lane TIDY codex tidy
out=$("$LC" park TIDY --no-compact 2>&1); rc=$?
eq "tidy command: park exits 0" "0 parked" "$rc $(row TIDY status)"
t "tidy command: it could clean up" test -e "$T/TIDY.pid.tidied"

# ---- (7) a command the CLI starts after the first look, when it gets the C-c, and whose CLI only goes with its pane
mv "$T/cli.py" "$T/cli0.py"
cat > "$T/cli.py" <<'PY'
import signal, subprocess, sys, time
def start(*_):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    subprocess.Popen([sys.executable] + sys.argv[1:3] + [sys.argv[3] + ".second"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
signal.signal(signal.SIGINT, start)
open(sys.argv[3], "w").write("0")
while True:
    time.sleep(1)
PY
lane AFTER codex stubborn
out=$("$LC" park AFTER --no-compact 2>&1); rc=$?
second=$(waitpid "$T/AFTER.pid.second")
t "command started on the C-c: setup: it was started" test -n "$second"
eq "command started on the C-c: park exits 0" "0 parked" "$rc $(row AFTER status)"
t "command started on the C-c: it is gone" gone "${second:-$$}"
[ -z "$second" ] || builtin kill -KILL "$second" 2>/dev/null

# ---- (8) a park started inside the lane ends the lane and not itself
cat > "$T/cli.py" <<PY
import os, subprocess, sys, time
open(sys.argv[3], "w").write(str(os.getpid()))
while not os.path.exists("$T/go"):
    time.sleep(0.1)
env = {k: v for k, v in os.environ.items() if k not in ("FLEET_ROLE", "FLEET_NAME", "TMUX", "TMUX_PANE")}
subprocess.Popen(["bash", "-c", '"\$0" park SELF --no-compact > "$T/self.out" 2>&1; echo \$? > "$T/self.rc"', "$LC"], env=env,
                 start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    time.sleep(300)
except KeyboardInterrupt:
    pass
PY
lane SELF codex plain
: > "$T/go"
for i in $(seq 1 300); do [ "$(row SELF status)" != parked ] && [ ! -s "$T/self.rc" ] || break; sleep 0.1; done
eq "a park inside the lane finishes" parked "$(row SELF status)"
t "and the lane's CLI is gone" gone "$tool"
mv "$T/cli0.py" "$T/cli.py"

# ---- (9) --keep-sides keeps a side run that is the CLI's own child and what that run started, for park and for stop. Without
# the flag it goes with the lane
cat > "$T/side.py" <<'PY'
import subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[0].replace("side.py", "tool.py"), "stubborn", sys.argv[2] + ".child"])
exec(compile(open(sys.argv[0].replace("side.py", "tool.py")).read(), "tool.py", "exec"))
PY
mv "$T/cli.py" "$T/cli0.py"
cat > "$T/cli.py" <<'PY'
import subprocess, sys, time
subprocess.Popen([sys.executable] + sys.argv[1:], start_new_session=True)
subprocess.Popen([sys.executable, sys.argv[1].replace("tool.py", "side.py"), "stubborn", sys.argv[3] + ".side"], start_new_session=True)
try:
    time.sleep(300)
except KeyboardInterrupt:
    pass
PY
export FLEET_SIDE_KILL_GRACE=1
for how in park-keep stop-keep park-end; do
  lane "S-$how" codex stubborn
  side=$(waitpid "$T/S-$how.pid.side"); child=$(waitpid "$T/S-$how.pid.side.child")
  python3 "$HERE/../lib/fleet_side.py" start --parent "S-$how" --host codex --pid "$side" > /dev/null
  case $how in
    park-keep) "$LC" park "S-$how" --no-compact --keep-sides > "$T/side.out" 2>&1 ;;
    stop-keep) "${LC%-lifecycle}" stop "S-$how" --keep-sides > "$T/side.out" 2>&1 ;;
    park-end) "$LC" park "S-$how" --no-compact > "$T/side.out" 2>&1 ;;
  esac
  eq "side run, $how: exits 0" 0 "$?"
  t "side run, $how: the lane's other command is gone" gone "$tool"
  if [ "$how" = park-end ]; then
    t "side run, $how: it is gone" gone "$side"
  else
    t "side run, $how: it still runs" kill -0 "$side"; t "side run, $how: so does what it started" kill -0 "$child"
  fi
  for p in "$side" "$child"; do builtin kill -KILL "$p" 2>/dev/null; done
done
mv "$T/cli0.py" "$T/cli.py"

# ---- (10) a step whose parent exited (a double fork) keeps the group of the script that started it, the CLI's command in
# its own group: park ends it, whether it started before the park or while park was at work. A process of this test's own
# group, outside the lane, stays
cat > "$T/script.sh" <<'X'
# $1 tool.py  $2 base path. early: the step starts at once; during: it starts when park's TERM reaches this script.
# The shell writes the step's pid: park may freeze a new step before the step could write it
step() { ( python3 "$1" stubborn "$2.tool" & echo $! > "$2.step.t"; mv "$2.step.t" "$2.step" ); }
if [ "$HOW" = early ]; then step "$1" "$2"
else trap 'step "$1" "$2"; sleep 2; exit 0' TERM; fi
sleep 300 & wait $!
X
mv "$T/cli.py" "$T/cli0.py"
cat > "$T/cli.py" <<'PY'
import subprocess, sys, time
subprocess.Popen(["bash"] + sys.argv[1:], start_new_session=True)
try:
    time.sleep(300)
except KeyboardInterrupt:
    pass
PY
orphaned() { # pid: runs, and its parent (1, or a subreaper on Linux) is not of its group
  local pp; pp=$(ps -p "$1" -o ppid= 2>/dev/null | tr -d ' ')
  [ -n "$pp" ] && [ "$(ps -p "$pp" -o pgid= | tr -d ' ')" != "$(ps -p "$1" -o pgid= | tr -d ' ')" ]
}
started() { [ -n "$1" ] && kill -0 "$2"; }  # step pid, park pid
sleep 300 & outside=$!
for HOW in early during; do
  export HOW; n=O-$HOW
  pane=$(tm new-window -d -P -F '#{pane_id}' -t "=$FLEET_TMUX_SESSION:" -n "$n" "$(lane_cmd "$FLEET_STATE" "$n" "exec env HOW=$HOW python3 $T/cli.py $T/script.sh $T/tool.py $T/$n")")
  jq --arg n "$n" --arg p "$pane" --arg d "$T/work" \
    '.[$n] = {name:$n,cli:"codex",role:"worker",mode:"prompt",status:"live",pane:$p,session_id:null,port:null,dir:$d,pid:null,at:"2026-01-01T00:00:00Z"}' "$R" > "$R.t" && mv "$R.t" "$R"
  step=; if [ "$HOW" = early ]; then step=$(waitpid "$T/$n.step"); else sleep 1; fi
  FLEET_STOP_WAIT=3 "$LC" park "$n" --no-compact > "$T/$n.out" 2>&1 & park=$!
  if [ "$HOW" = early ]; then t "orphan step, early: control, it runs without a parent in the lane" orphaned "${step:-none}"
  else step=$(waitpid "$T/$n.step"); t "orphan step, during: control, it started while park was at work" started "$step" "$park"; fi
  wait "$park"; rc=$?
  eq "orphan step, $HOW: park exits 0" "0 parked" "$rc $(row "$n" status)"
  t "orphan step, $HOW: it is gone" gone "${step:-$$}"  # no step: $$ runs, so this fails
  t "orphan step, $HOW: a process outside the lane still runs" kill -0 "$outside"
  [ -z "$step" ] || builtin kill -KILL "$step" 2>/dev/null
done
builtin kill "$outside" 2>/dev/null; wait "$outside" 2>/dev/null
unset HOW
mv "$T/cli0.py" "$T/cli.py"

# ---- (11) the rules that grow a lane's tree, on a made-up process table ("pid ppid pgid"): a step whose parent exited is
# found by the group its lane leader leads; never in the group of this park (or its caller), of a kept side run, or of a
# recorded pid that matched by its command line alone (a reused pid); and never an outside group
. "$(dirname "$LC")/../lib/fleet_procs.sh"
TABLE='100 1 100
101 100 100
200 1 100
300 1 300
301 1 300
400 100 400
401 400 400
402 401 400
403 1 400
500 100 500
501 500 500
502 1 500
310 300 310
311 1 310'
grows() { # skip weak roots -> the pids found, sorted, on one line
  printf '%s\n' "$TABLE" | awk -v skip="$1" -v weak="$2" -v roots="$3" "$PROC_TREE_AWK"'
    END { n = split(roots, a, " "); for (i = 1; i <= n; i++) out[a[i]] = 1; grow(); for (p in out) print p }' | sort -n | tr '\n' ' '
}
eq "tree rules: the lane's orphan is found, the outside group and this park's group are not" "100 101 200 400 500 501 502 " "$(grows "401 402" "" 100)"
eq "tree rules: a kept side run's group is left alone, also its orphan" "100 101 200 400 401 402 403 500 " "$(grows "501" "" 100)"
eq "tree rules: a reused pid (command line only) brings no group, nor one its child leads" "300 310 " "$(grows "" "300" 300)"
eq "tree rules: control, the same pid confirmed by its start time brings both groups" "300 301 310 311 " "$(grows "" "" 300)"

# ---- (12) a pid saved from an earlier park that is now another process with the same command line, which leads its own
# group and has a step that double-forked, and a child that leads a group of its own with a step that double-forked too:
# neither step is the lane's, and both stay (the child is found below the reused pid, on every look)
cat > "$T/outside.py" <<'PY'
import os, subprocess, sys, time
os.setpgid(0, 0)  # leads its own group, like a shell job
subprocess.Popen(["bash", "-c", '( exec python3 "$0" stubborn "$1" & )', sys.argv[1], sys.argv[2]])
subprocess.Popen(["bash", "-c", '( exec python3 "$0" stubborn "$1" & ); exec sleep 300', sys.argv[1], sys.argv[2] + "2"],
                 start_new_session=True)  # a child that leads its own group
time.sleep(300)
PY
python3 "$T/outside.py" "$T/tool.py" "$T/outside.step" & X=$!
O=$(waitpid "$T/outside.step"); O2=$(waitpid "$T/outside.step2")
id=; for i in $(seq 1 50); do id=$(proc_id "$X"); [ -n "$id" ] && break; sleep 0.1; done
t "reused pid: control, the outside step runs outside the outside process, in its group" orphaned "${O:-none}"
t "reused pid: control, the child's step runs outside the child, in the child's group" orphaned "${O2:-none}"
lane REUSE codex plain
jq --arg l "$X"$'\tThu Jan 1 00:00:00 2026\t'"${id#*$'\t'}" '.REUSE.parkLeft = $l' "$R" > "$R.t" && mv "$R.t" "$R"
FLEET_STOP_WAIT=1 "$LC" park REUSE --no-compact > "$T/REUSE.out" 2>&1; rc=$?
eq "reused pid: park exits 0" "0 parked" "$rc $(row REUSE status)"
t "reused pid: the outside process's step still runs" kill -0 "${O:-none}"
t "reused pid: so does its child's step" kill -0 "${O2:-none}"
builtin kill -KILL "$X" ${O:+"$O"} ${O2:+"$O2"} 2>/dev/null; wait "$X" 2>/dev/null

echo "---"
[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAIL"; exit 1; }
