#!/usr/bin/env bash
# own-tmux: real tmux on -L names under this test's own TMUX_TMPDIR (TMUX unset), torn down by kill_own_tmux in cleanup
# test_tmux_socket_restart_hold.sh: issue #790, what `fleet tmux-socket restart --apply` (#712) adds from PR #409:
#  (1) the hold: from the confirm to the end of the restore, $FLEET_STATE/locks/tmux-restart names the runner. Inside
#      the restart's own restore (a child of the runner) starts are let through; from anywhere else (a pane of the new
#      server, a timer) the hold module, bin/fleet's lane-start gate and the pane makers refuse, and a message to a lane
#      that is down stays in its inbox. Once the restart lets go, a follower wakes that lane. The hold is gone after
#      DONE and after a step 3 FAIL. A second restart while one runs is refused; a lock whose runner is gone holds
#      nothing.
#  (2) every lane that had a live pane before the stop goes to the restore (FLEET_RESTORE_WAS_LIVE), not only
#      active-goal workers: the list the restart hands on, and fleet restore --dry-run's plan for a waiting-goal lane.
#  (3) the gateway check from a pane of the new server: SKIP with no gateway.json, PASS through a stub OpenCode and a
#      local listener; the probe alone: FAIL on a closed address, FAIL on a failed model call, SKIP with no OpenCode,
#      FAIL on a broken gateway.json.
# Every server here is a throwaway one: TMUX unset, TMUX_TMPDIR a mktemp dir, -L names carry this run's pid,
# FLEET_STATE, FLEET_CONFIG_DIR and HOME are decoys. HOLD_TEST_KIT: run against another kit tree (the base) for a red run.
# issue #681: tmux tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ] && [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "SKIP test_tmux_socket_restart_hold.sh: tmux socket tests run only on Linux (the release gate's Linux leg) and in CI, never on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
unset TMUX TMUX_PANE ZDOTDIR BASH_ENV
_p=; _ifs=$IFS; IFS=:
for _d in $PATH; do case ${_d%/} in *pr-shim) continue ;; esac; _p=${_p:+$_p:}$_d; done
IFS=$_ifs; export PATH=$_p; unset _p _d _ifs
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
KIT=$(cd "${HOLD_TEST_KIT:-$SRC}" && pwd -P)
command -v tmux >/dev/null || { echo "SKIP no tmux"; exit 0; }
command -v jq >/dev/null || { echo "SKIP no jq"; exit 0; }
command -v python3 >/dev/null || { echo "SKIP no python3"; exit 0; }
T=$(mktemp -d "${TMPDIR:-/tmp}/tsrh790.XXXXXX"); T=$(cd "$T" && pwd -P)
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: a tick run here never reads the host's browser or home
SD=$(mktemp -d /tmp/tsrh.XXXXXX); SD=$(cd "$SD" && pwd -P)
mkdir -p "$T/bin" "$T/drop" "$T/state" "$T/h/.config/fleet" "$T/oc" "$T/x"
export HOME=$T/h TMUX_TMPDIR=$SD
S=tsrh790f-$$ S2=tsrh790r-$$
EV=$T/events.log
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $2)" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 ('$3' in: $2)" ;; *) pass "$1" ;; esac; }
. "$(dirname "$0")/reap_run_procs.sh"
LPID= DUMMY=
cleanup() {
  local rc=$?
  [ -z "$LPID" ] || kill "$LPID" 2>/dev/null
  [ -z "$DUMMY" ] || kill "$DUMMY" 2>/dev/null
  kill_own_tmux "$S" || rc=1
  kill_own_tmux "$S2" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}" "${SD:?}"
  exit "$rc"
}
trap cleanup EXIT
HOLDPY=$KIT/lib/fleet_tmux_restart_hold.py
GWPY=$KIT/lib/fleet_tmux_restart_gateway.py
LOCK=$T/state/locks/tmux-restart

# what a process outside the restart sees, run from a pane of the new server (its parent is the tmux server, never the
# runner): the hold module, bin/fleet's lane-start gate, and a message to a lane that is down
cat > "$T/bin/outside.sh" <<EOF
#!/bin/sh
export FLEET_STATE="$T/state" FLEET_TMUX_SOCKET="$S" FLEET_TMUX_SESSION=fleet FLEET_BIN="$T/bin/reopenstub" FLEET_ROLE= FLEET_NAME=
python3 "$HOLDPY" check > "$T/out.check" 2>&1; echo "rc=\$?" >> "$T/out.check"
"$KIT/bin/fleet" launch held-lane goal /dev/null > "$T/out.launch" 2>&1; echo "rc=\$?" >> "$T/out.launch"
python3 "$KIT/lib/fleet_mesh.py" send tester lane-b "hello during the restart" > "$T/out.send" 2>&1; echo "rc=\$?" >> "$T/out.send"
EOF
# the reopen a message would run (FLEET_BIN): recorded, never a real launch
cat > "$T/bin/reopenstub" <<EOF
#!/bin/sh
echo "reopenstub \$*" >> "$EV"
exit 0
EOF
# stub fleet steps; tmux-socket is the kit's own code. restore: records the hold as its own child sees it and the
# was-live list, starts the fleet session, then runs outside.sh in a pane of the new server and waits for it
cat > "$T/bin/fleetstub" <<EOF
#!/bin/sh
echo "fleet \$* FLEET_TMUX_SOCKET=\${FLEET_TMUX_SOCKET-unset}" >> "$EV"
case \$1 in
  tmux-socket) exec "$KIT/bin/fleet" "\$@" ;;
  restore)
    s=\${FLEET_TMUX_SOCKET:?restore needs the socket}
    echo "WAS_LIVE=\${FLEET_RESTORE_WAS_LIVE-unset}" >> "$EV"
    if [ -d "$LOCK" ]; then echo "lock during restore: yes" >> "$EV"; else echo "lock during restore: no" >> "$EV"; fi
    python3 "$HOLDPY" check >/dev/null 2>&1; echo "inside check rc=\$?" >> "$EV"
    env -u TMUX tmux -L "\$s" new-session -d -s fleet -n ROUTE 'sleep 600' || exit 1
    env -u TMUX tmux -L "\$s" new-window -d -t "=fleet:" -n lane-a 'sleep 600' || exit 1
    rm -f "$T/out.done"
    env -u TMUX tmux -L "\$s" new-window -d -t "=fleet:" -n outside "sh $T/bin/outside.sh; touch $T/out.done"
    i=0; while [ ! -f "$T/out.done" ] && [ \$i -lt 300 ]; do sleep 0.1; i=\$((i + 1)); done
    echo "OK restore done (on \$s)" ;;
  doctor) echo '{"items":[{"kind":"tmux-socket","name":"the fleet tmux server is on its own socket","verdict":"ok"}]}' ;;
  ls) env -u TMUX tmux -L "\${FLEET_TMUX_SOCKET:-none}" list-windows -t "=fleet" -F '#{window_name} cli=stub pane=#{pane_id} alive' 2>/dev/null; true ;;
  *) exit 1 ;;
esac
EOF
cat > "$T/drop/tmux" <<EOF
#!/bin/sh
for a in "\$@"; do [ "\$a" = kill-server ] && { echo "drop kill-server \$*" >> "$EV"; exit 0; }; done
PATH=\$(printf '%s' "\$PATH" | sed "s#^$T/drop:##") exec tmux "\$@"
EOF
cp "$SRC/test/test_tmux_socket_restart.sh" "$T/x/src.sh"
sed -n "/^cat > \"\$T\/type_word.py\" <<'EOF'$/,/^EOF$/p" "$T/x/src.sh" | sed '1d;$d' > "$T/type_word.py"
[ -s "$T/type_word.py" ] || { echo "FAIL could not take type_word.py from test_tmux_socket_restart.sh"; exit 1; }
chmod +x "$T/bin/fleetstub" "$T/bin/outside.sh" "$T/bin/reopenstub" "$T/drop/tmux"
TM() { env -u TMUX tmux -L "$1" "${@:2}"; }
spid() { TM "$1" display-message -p -t "=$2" '#{pid}' 2>/dev/null; }
start_fleet() { # ROUTE, lane-a (no goal), lane-b (goal waiting): all live panes; lane-c parked
  TM "$S" new-session -d -s fleet -n ROUTE 'sleep 600' && TM "$S" new-window -d -t "=fleet:" -n lane-a 'sleep 600' \
    && TM "$S" new-window -d -t "=fleet:" -n lane-b 'sleep 600' || return 1
  local w pp pi args=()
  for w in ROUTE lane-a lane-b; do
    pp=$(TM "$S" display-message -p -t "=fleet:$w" '#{pane_pid}'); pi=$(TM "$S" display-message -p -t "=fleet:$w" '#{pane_id}')
    args+=(--argjson "p_${w//-/_}" "$pp" --arg "i_${w//-/_}" "$pi")
  done
  jq -n "${args[@]}" '{"ROUTE": {"role": "route", "status": "live", "pid": $p_ROUTE, "pane": $i_ROUTE, "cli": "claude"},
    "lane-a": {"role": "worker", "status": "live", "pid": $p_lane_a, "pane": $i_lane_a, "cli": "claude"},
    "lane-b": {"role": "worker", "status": "live", "pid": $p_lane_b, "pane": $i_lane_b, "cli": "claude", "goalState": "waiting"},
    "lane-c": {"role": "worker", "status": "parked", "cli": "claude"}}' > "$T/state/roster.json"
}
ENVS=(TERM=xterm-256color FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$T/h/.config/fleet" FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET="$S"
  FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" FLEET_RESTART_FOLLOW_MAX=60 FLEET_BIN="$T/bin/reopenstub")
R() { env "${ENVS[@]}" FLEET_TMUX_SOCKET_MOVE_WAIT=10 "$KIT/bin/fleet" tmux-socket restart "$@"; }
RPTY() { python3 -I "$T/type_word.py" "$1" env "${ENVS[@]}" FLEET_TMUX_SOCKET_MOVE_WAIT="${2:-10}" "$KIT/bin/fleet" tmux-socket restart --apply; }
waitfor() { # label file pattern secs: poll until the file has the pattern
  local i=0
  while [ "$i" -lt $(($4 * 10)) ]; do grep -q -- "$3" "$2" 2>/dev/null && { pass "$1"; return 0; }; sleep 0.1; i=$((i + 1)); done
  fail "$1 (no '$3' in $2 after $4 s: $(cat "$2" 2>/dev/null | tr '\n' '|'))"
}

start_fleet || { echo "FAIL could not start the throwaway fleet server"; exit 1; }
P0=$(spid "$S" fleet)
eq "socket proof: the fleet server's socket is under this test's TMUX_TMPDIR" "$(TM "$S" display-message -p '#{socket_path}')" "$SD/tmux-$(id -u)/$S"

# ---- (1) the dry run names the hold and the was-live restore, and takes no hold
: > "$EV"
out=$(R --dry-run 2>&1); rc=$?
eq "(1) dry run: exit 0" "$rc" 0
has "(1) dry run: the hold step" "$out" "hold lane starts"
has "(1) dry run: every lane with a live pane comes back" "$out" "every lane that had a live pane"
has "(1) dry run: the gateway check" "$out" "gateway"
[ -e "$LOCK" ] && fail "(1) dry run takes no hold" || pass "(1) dry run takes no hold"

# ---- (1) a step 3 FAIL lets the hold go
: > "$EV"
out=$(PATH="$T/drop:$PATH" RPTY restart 1 2>&1); rc=$?
eq "(1) the server outlives the kill: exit 1" "$rc" 1
has "(1) FAIL step 3" "$out" "FAIL step 3"
has "(1) the hold was taken before the kill" "$out" "OK hold: lane starts held"
[ -e "$LOCK" ] && fail "(1) no hold left after the step 3 FAIL" || pass "(1) no hold left after the step 3 FAIL"
eq "(1) the fleet server pid is unchanged" "$(spid "$S" fleet)" "$P0"
rm -f "$T/state/log/"tmux-socket-restart-*

# ---- (1) a lock whose runner is gone holds nothing; a live runner holds, and a second restart is refused
mkdir -p "$LOCK"; sleep 600 & SP=$!; echo "$SP" > "$LOCK/pid"
out=$(env FLEET_STATE="$T/state" python3 "$HOLDPY" check 2>&1); rc=$?
eq "(1) a lock naming a pid that is no restart: not held" "$rc" 0
kill "$SP" 2>/dev/null; wait "$SP" 2>/dev/null
printf '#!/bin/sh\nexec sleep 600\n' > "$T/x/fleet_tmux_socket_move.sh"
bash -c 'exec -a "bash '"$T"'/x/fleet_tmux_socket_move.sh --restart --apply" sleep 600' & DUMMY=$!
echo "$DUMMY" > "$LOCK/pid"
out=$(env FLEET_STATE="$T/state" python3 "$HOLDPY" check 2>&1); rc=$?
eq "(1) a live restart runner: held" "$rc" 1
has "(1) held: the reason names the restart" "$out" "fleet tmux-socket restart in progress"
out=$(env FLEET_STATE="$T/state" python3 "$HOLDPY" tick 2>&1)
has "(1) tick names the running restart" "$out" "RESTART fleet tmux-socket restart running (runner pid $DUMMY)"
: > "$EV"
out=$(RPTY restart 2>&1); rc=$?
eq "(1) a second restart while one runs: exit 1" "$rc" 1
has "(1) a second restart: refused" "$out" "another fleet tmux-socket restart is running (runner pid $DUMMY)"
if grep -q 'kill-server' "$EV"; then fail "(1) a second restart: no kill-server"; else pass "(1) a second restart: no kill-server"; fi
kill "$DUMMY" 2>/dev/null; wait "$DUMMY" 2>/dev/null; DUMMY=
out=$(env FLEET_STATE="$T/state" python3 "$HOLDPY" check 2>&1); rc=$?
eq "(1) the runner gone: not held" "$rc" 0
out=$(env FLEET_STATE="$T/state" python3 "$HOLDPY" tick 2>&1)
has "(1) tick names a lock left by a gone runner" "$out" "WARN a fleet tmux-socket restart lock is left"
rm -rf "${LOCK:?}"

# ---- (1)(2)(3) the restart, typed on a pty: no gateway.json, so the gateway is skipped
: > "$EV"; rm -f "$T"/out.*
out=$(RPTY restart 2>&1); rc=$?
eq "(1) restart: exit 0" "$rc" 0
has "(1) restart: DONE" "$out" "DONE the fleet's tmux server is new"
has "(1) restart: the hold was let go" "$out" "OK hold released"
grep -q 'lock during restore: yes' "$EV" && pass "(1) the hold is on during the restore" || fail "(1) the hold is on during the restore ($(tr '\n' '|' < "$EV"))"
grep -q 'inside check rc=0' "$EV" && pass "(1) the restart's own restore is let through" || fail "(1) the restart's own restore is let through"
has "(1) outside: the hold module refuses" "$(cat "$T/out.check" 2>/dev/null)" "rc=1"
has "(1) outside: the reason" "$(cat "$T/out.check" 2>/dev/null)" "fleet tmux-socket restart in progress"
has "(1) outside: fleet launch refused" "$(cat "$T/out.launch" 2>/dev/null)" "fleet tmux-socket restart in progress"
has "(1) outside: fleet launch exit 1" "$(cat "$T/out.launch" 2>/dev/null)" "rc=1"
has "(1) outside: the message is written" "$(cat "$T/out.send" 2>/dev/null)" "inbox written"
has "(1) outside: the message is held, no reopen" "$(cat "$T/out.send" 2>/dev/null)" "fleet tmux-socket restart in progress"
hasnt "(1) outside: no reopen FAILED" "$(cat "$T/out.send" 2>/dev/null)" "reopen FAILED"
grep -q 'held-lane' "$T/state/roster.json" && fail "(1) no roster row for the refused launch" || pass "(1) no roster row for the refused launch"
[ -e "$LOCK" ] && fail "(1) no hold left after DONE" || pass "(1) no hold left after DONE"
waitfor "(1) after the restart the follower reopens lane-b for its message" "$EV" "reopenstub reopen lane-b --for-message" 30
grep -c 'reopenstub reopen lane-b' "$EV" | { read -r n; eq "(1) lane-b reopened once" "$n" 1; }
wl=$(sed -n 's/^WAS_LIVE=//p' "$EV" | tr ' ' '\n' | grep . | LC_ALL=C sort | tr '\n' ' ')
eq "(2) the restore gets every lane that had a live pane" "$wl" "ROUTE lane-a lane-b "
log=$(printf '%s\n' "$out" | sed -n 's/^Log: //p' | tail -1)
has "(2) the rollback note names the was-live list" "$(cat "${log%.log}.rollback.txt" 2>/dev/null)" "FLEET_RESTORE_WAS_LIVE="
has "(3) no gateway.json: SKIP gateway" "$out" "SKIP gateway: "
eq "(3) a SKIP is no FAIL" "$(printf '%s\n' "$out" | grep -c '^FAIL')" 0

# ---- (2) fleet restore --dry-run: a waiting-goal worker on the list is restored, off the list it is skipped
D=$T/rs; mkdir -p "$D"
jq -n '{"wl-b": {"role": "worker", "status": "live", "pane": "%77", "cli": "claude", "session_id": "s-b"}}' > "$D/roster.json"
plan() { env FLEET_STATE="$D" FLEET_TMUX_SOCKET="tsrh790none-$$" FLEET_TMUX_SESSION=fleet FLEET_ROLE= "$@" "$KIT/bin/fleet" restore --dry-run 2>&1; }
out=$(plan env); has "(2) off the list: skipped" "$out" "wl-b  skip  goal"
out=$(plan env FLEET_RESTORE_WAS_LIVE="wl-b"); has "(2) on the list: restored" "$out" "wl-b  restore  had a live pane when fleet tmux-socket restart began"

# ---- (3) the gateway: PASS through a stub OpenCode and a local listener, in a full restart
cat > "$T/oc/opencode" <<EOF
#!/bin/sh
echo "opencode \$*" >> "$T/oc.log"
case "\$*" in "run --help") echo "  --standalone  run without the background service" ; exit 0 ;; esac
case \${OC_MODE:-ok} in
  ok) echo '{"type":"text","part":{"text":"OK"}}' ;;
  err) echo '{"type":"error","error":{"message":"model refused"}}'; exit 1 ;;
esac
EOF
chmod +x "$T/oc/opencode"
python3 -c 'import socket,sys
s=socket.socket(); s.bind(("127.0.0.1",0)); s.listen(8); print(s.getsockname()[1]); sys.stdout.flush()
while True:
    c,_=s.accept(); c.close()' > "$T/port" & LPID=$!
i=0; while [ ! -s "$T/port" ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
PORT=$(cat "$T/port")
printf '{"address": "127.0.0.1:%s", "model": "stub/model", "timeout": 20}\n' "$PORT" > "$T/h/.config/fleet/gateway.json"
ENVS+=(FLEET_OPENCODE_BIN="$T/oc/opencode")
: > "$EV"
out=$(RPTY restart 2>&1); rc=$?
eq "(3) restart with a gateway: exit 0" "$rc" 0
has "(3) PASS gateway" "$out" "PASS gateway: the gateway answered a model call from the new server (stub/model"
has "(3) the call ran standalone, stdin closed, one model" "$(cat "$T/oc.log" 2>/dev/null)" "run --standalone --format json"
probe() { rm -f "$T/gw.out"; env FLEET_CONFIG_DIR="$T/h/.config/fleet" "$@" python3 "$GWPY" probe "$T/gw.out" >/dev/null 2>&1; cat "$T/gw.out" 2>/dev/null; }
out=$(probe FLEET_OPENCODE_BIN="$T/oc/opencode" OC_MODE=err)
has "(3) a failed model call: FAIL" "$out" '"result": "FAIL"'
has "(3) a failed model call: the error" "$out" "model refused"
out=$(probe FLEET_OPENCODE_BIN="$T/oc/nope" PATH=/usr/bin:/bin)
has "(3) no OpenCode: SKIP" "$out" '"result": "SKIP"'
kill "$LPID" 2>/dev/null; wait "$LPID" 2>/dev/null; LPID=
out=$(probe FLEET_OPENCODE_BIN="$T/oc/opencode")
has "(3) a closed address: FAIL" "$out" '"result": "FAIL"'
has "(3) a closed address: can't reach" "$out" "can't reach the gateway's address"
printf '{"address": 5}\n' > "$T/h/.config/fleet/gateway.json"
out=$(probe FLEET_OPENCODE_BIN="$T/oc/opencode")
has "(3) a broken gateway.json: FAIL" "$out" '"result": "FAIL"'

# ---- (4) the kit's own code under a live runner: the pane makers, the mesh, bin/fleet tick; then a real fleet restore
# of a dead fleet, refused from outside and let through as a child of the runner
rm -rf "${LOCK:?}"; mkdir -p "$LOCK"
bash -c 'exec -a "bash '"$T"'/x/fleet_tmux_socket_move.sh --restart --apply" sleep 600' & DUMMY=$!
echo "$DUMMY" > "$LOCK/pid"
PANESH='. "$KIT/lib/fleet_tmux_pane.sh"; tm() { tmux -L "$SOCK" "$@"; }'
out=$(env STATE="$T/state" SOCK="$S" KIT="$KIT" bash -c "$PANESH"'
  tm_new_pane new-window -d -P -F "#{pane_id}" -n held790; echo "rc=$? PANE=$PANE TMERR=$TMERR"' 2>&1)
has "(4) tm_new_pane refused: rc 1 and the reason in TMERR" "$out" "rc=1 PANE= TMERR=fleet tmux-socket restart in progress"
out=$(env STATE="$T/state" SOCK="$S2" KIT="$KIT" bash -c "$PANESH"'
  tm_exec tmux -L "$SOCK" -f /dev/null new-session -d -s held790; echo "rc=$?"' 2>&1)
has "(4) tm_exec new-session refused: rc 1" "$out" "rc=1"
has "(4) tm_exec new-session refused: the reason" "$out" "fleet tmux-socket restart in progress"
tmux -L "$S2" has-session 2>/dev/null && fail "(4) tm_exec: no server started" || pass "(4) tm_exec: no server started"
out=$(env FLEET_STATE="$T/state" FLEET_TMUX_SOCKET="$S2" PYTHONPATH="$KIT/lib" python3 -c '
import fleet_mesh as m
a = m.scoped_tmux_argv(["tmux", "new-session", "-d", "-s", "held790"])
print("argv", a[0], a[-1])
print("pane", m.tmux_new_pane("new-session", "-d", "-s", "held790", "-P"))' 2>&1)
has "(4) scoped_tmux_argv: a failing argv with the reason" "$out" "argv sh fleet tmux-socket restart in progress"
has "(4) fleet_mesh.tmux_new_pane: (None, the reason)" "$out" "pane (None, 'fleet tmux-socket restart in progress"
tmux -L "$S2" has-session 2>/dev/null && fail "(4) the mesh: no server started" || pass "(4) the mesh: no server started"
tick() { env FLEET_STATE="$1" FLEET_TMUX_SOCKET="$2" FLEET_TMUX_SESSION=fleet FLEET_TICK_READONLY=1 "$KIT/bin/fleet" tick 2>&1; }
out=$(tick "$T/state" "$S"); has "(4) fleet tick, lanes: names the running restart" "$out" "RESTART fleet tmux-socket restart running (runner pid $DUMMY)"
mkdir -p "$T/tk/locks/tmux-restart"; echo "$DUMMY" > "$T/tk/locks/tmux-restart/pid"
out=$(tick "$T/tk" "tsrh790none-$$"); has "(4) fleet tick, no lanes: names the running restart" "$out" "RESTART fleet tmux-socket restart running"
kill "$DUMMY" 2>/dev/null; wait "$DUMMY" 2>/dev/null
out=$(tick "$T/state" "$S"); has "(4) fleet tick, lanes: a lock left by a gone runner" "$out" "WARN a fleet tmux-socket restart lock is left"
out=$(tick "$T/tk" "tsrh790none-$$"); has "(4) fleet tick, no lanes: a lock left by a gone runner" "$out" "WARN a fleet tmux-socket restart lock is left"
rm -rf "${LOCK:?}" "${T:?}/tk"

# a fleet on its own server S2: the desks and one goal-less worker, stub claude; then the server dies
R2=$T/r2; mkdir -p "$R2/state" "$R2/claude/projects/slug" "$R2/w" "$R2/argv"
cat > "$R2/cl" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
echo "\$*" > "$R2/argv/\$n"
printf '> '
sleep 600
EOF
chmod +x "$R2/cl"
printf '/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n' "$R2/g.json" > "$R2/cond.txt"
F2ENV=(FLEET_STATE="$R2/state" FLEET_TMUX_SOCKET="$S2" FLEET_TMUX_SESSION=fleet FLEET_CLAUDE_HOME="$R2/claude"
  FLEET_CLAUDE_BIN="$R2/cl" FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_CONFIG_DIR="$R2/config")
f2() { env "${F2ENV[@]}" "$KIT/bin/fleet" "$@"; }
out=$(f2 desks up --no-proof --dir "$R2/w" 2>&1) || printf '    desks up: %s\n' "$out"
out=$(f2 launch --no-proof --dir "$R2/w" wl790 goal "$R2/cond.txt" 2>&1) || printf '    lane: %s\n' "$out"
waitfile() { local i=0; while [ ! -s "$1" ] && [ $i -lt 300 ]; do sleep 0.2; i=$((i + 1)); done; [ -s "$1" ]; }
LIVE2=$(jq -r 'to_entries[] | select(.value.status == "live") | .key' "$R2/state/roster.json" | sort | tr '\n' ' ')
case " $LIVE2 " in *" ROUTE "*) case " $LIVE2 " in *" wl790 "*) pass "(4) the fleet is up: $LIVE2" ;; *) fail "(4) the fleet is up ($LIVE2)" ;; esac ;; *) fail "(4) the fleet is up ($LIVE2)" ;; esac
for n in $LIVE2; do waitfile "$R2/argv/$n" || echo "    $n's stub never started"; done
kill_own_tmux "$S2" >/dev/null 2>&1
i=0; while tmux -L "$S2" has-session 2>/dev/null && [ $i -lt 100 ]; do sleep 0.1; i=$((i + 1)); done
rm -f "$R2"/argv/*
L2=$R2/state/locks/tmux-restart
# outside the restart: refused, no server
mkdir -p "$L2"
bash -c 'exec -a "bash '"$T"'/x/fleet_tmux_socket_move.sh --restart --apply" sleep 600' & DUMMY=$!
echo "$DUMMY" > "$L2/pid"
out=$(env FLEET_RESTORE_WAS_LIVE="$LIVE2" "${F2ENV[@]}" "$KIT/bin/fleet" restore --no-proof 2>&1); rc=$?
eq "(4) outside: a real fleet restore exits 1" "$rc" 1
has "(4) outside: a real fleet restore is refused" "$out" "fleet tmux-socket restart in progress"
tmux -L "$S2" has-session 2>/dev/null && fail "(4) outside: no server started" || pass "(4) outside: no server started"
kill "$DUMMY" 2>/dev/null; wait "$DUMMY" 2>/dev/null; DUMMY=
# inside: the same restore run by a process that is the runner
cat > "$R2/runner.sh" <<EOF
echo \$\$ > "$L2/pid"
env FLEET_RESTORE_WAS_LIVE="$LIVE2" $(printf '%q ' "${F2ENV[@]}") "$KIT/bin/fleet" restore --no-proof > "$R2/restore.out" 2>&1
echo "rc=\$?" >> "$R2/restore.out"
EOF
bash -c 'exec -a "bash '"$T"'/x/fleet_tmux_socket_move.sh --restart --apply" bash "$1"' _ "$R2/runner.sh"
rm -rf "${L2:?}"
out=$(cat "$R2/restore.out" 2>/dev/null)
has "(4) inside: the real fleet restore exits 0" "$out" "rc=0"
hasnt "(4) inside: no hold in the restore's output" "$out" "restart in progress"
hasnt "(4) inside: no hold in fleet.log" "$(cat "$R2/state/log/fleet.log" 2>/dev/null)" "restart in progress"
for n in $LIVE2; do
  if waitfile "$R2/argv/$n"; then pass "(4) inside: $n is back (its CLI ran again)"; else fail "(4) inside: $n is back ($out)"; fi
done

if [ "$fails" = 0 ]; then echo "ALL PASS"; else echo "$fails FAIL"; fi
[ "$fails" = 0 ]
