#!/usr/bin/env bash
# own-tmux: real tmux on -L names under this test's own TMUX_TMPDIR (TMUX unset), torn down by kill_own_tmux in cleanup
# test_tmux_socket_restart.sh: issue #712, `fleet tmux-socket restart --dry-run | --apply` restarts the fleet's tmux
# server on its own socket (lib/fleet_tmux_socket_move.sh --restart). Every server here is a throwaway one: TMUX is
# unset, TMUX_TMPDIR is a mktemp dir, every -L name carries this run's pid, FLEET_STATE and HOME are decoys. A second
# server on another socket stands in for anything else on the box and must come through untouched. The fleet steps
# the restart runs (FLEET_TMUX_SOCKET_MOVE_FLEET) are a stub: `tmux-socket` runs this kit's real code, `restore` starts
# the fleet session with stub lanes on the socket its env names, `doctor install --json` and `ls` print rows.
#  (1) dry run: exit 0, the plan (socket, pid, steps), nothing stopped, no log; ROUTE inside tmux may run it
#  (2) refusals, nothing stopped: a worker role (role guard), inside tmux (TMUX), stdin not a terminal (piped
#      restart, /dev/null), a wrong word or an empty line typed on a pty, --yes, no mode flag, a default-socket fleet
#      (that is a move), the fleet down (no server)
#  (3) a server that outlives kill-server (a stub that drops the kill): FAIL step 3, exit 1, no restore
#  (4) restart typed on a pty: kill-server by -L <socket> only, a new server pid, stub lanes back, PASS lines,
#      log, roster backup and rollback note; the other server's pid and session unchanged
#  (5) the tmux guard still refuses a bare kill-server from a lane of the restarted server, which survives
# RESTART_TEST_KIT: run against another kit tree (the base) for the red run.
# issue #681: tmux tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ] && [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "SKIP test_tmux_socket_restart.sh: tmux socket tests run only on Linux (the release gate's Linux leg) and in CI, never on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # #255: the FLEET_* drop above took run_all's roles.toml shield
unset TMUX TMUX_PANE ZDOTDIR BASH_ENV
# a lane's PATH holds the guard (lib/pr-shim); drop it so the kit runs the real tmux, as from a plain terminal
_p=; _ifs=$IFS; IFS=:
for _d in $PATH; do case ${_d%/} in *pr-shim) continue ;; esac; _p=${_p:+$_p:}$_d; done
IFS=$_ifs; export PATH=$_p; unset _p _d _ifs
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
KIT=$(cd "${RESTART_TEST_KIT:-$SRC}" && pwd -P)
command -v tmux >/dev/null || { echo "SKIP no tmux"; exit 0; }
command -v jq >/dev/null || { echo "SKIP no jq"; exit 0; }
command -v python3 >/dev/null || { echo "SKIP no python3"; exit 0; }
T=$(mktemp -d "${TMPDIR:-/tmp}/tsr712.XXXXXX"); T=$(cd "$T" && pwd -P)
# the tmux dir is short and under /tmp: a socket path over 104 bytes fails on macOS, where $T under run_all is long (#748)
SD=$(mktemp -d /tmp/tsr.XXXXXX); SD=$(cd "$SD" && pwd -P)
mkdir -p "$T/bin" "$T/drop" "$T/state" "$T/h/.config/fleet"
export HOME=$T/h TMUX_TMPDIR=$SD
S=tsr712f-$$ O=tsr712o-$$
EV=$T/events.log
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $2)" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 ('$3' in: $2)" ;; *) pass "$1" ;; esac; }
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$S" "$O" default || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}" "${SD:?}"
  exit "$rc"
}
trap cleanup EXIT

# stub fleet steps; tmux-socket is the kit's own code
cat > "$T/bin/fleetstub" <<EOF
#!/bin/sh
echo "fleet \$* FLEET_TMUX_SOCKET=\${FLEET_TMUX_SOCKET-unset} LEGACY=\${FLEET_TMUX_SOCKET_LEGACY-unset}" >> "$EV"
case \$1 in
  tmux-socket) exec "$KIT/bin/fleet" "\$@" ;;
  restore)
    s=\${FLEET_TMUX_SOCKET:?restore needs the socket}
    env -u TMUX tmux -L "\$s" new-session -d -s fleet -n ROUTE 'sleep 600' || exit 1
    env -u TMUX tmux -L "\$s" new-window -d -t "=fleet:" -n lane-a 'sleep 600' || exit 1
    echo "OK restore done (on \$s)" ;;
  doctor) echo '{"items":[{"kind":"tmux-socket","name":"the fleet tmux server is on its own socket","verdict":"ok"}]}' ;;
  ls) env -u TMUX tmux -L "\${FLEET_TMUX_SOCKET:-none}" list-windows -t "=fleet" -F '#{window_name} cli=stub pane=#{pane_id} alive' 2>/dev/null; true ;;
  *) exit 1 ;;
esac
EOF
# a tmux that drops kill-server (a server that outlives the kill), everything else to the real one; used in (3) only
cat > "$T/drop/tmux" <<EOF
#!/bin/sh
for a in "\$@"; do [ "\$a" = kill-server ] && { echo "drop kill-server \$*" >> "$EV"; exit 0; }; done
PATH=\$(printf '%s' "\$PATH" | sed "s#^$T/drop:##") exec tmux "\$@"
EOF
cat > "$T/type_word.py" <<'EOF'
# type_word.py WORD CMD...: run CMD on a new pty, type WORD and Enter once the restart prompt shows; print all output, exit CMD's rc
import fcntl, os, pty, select, subprocess, sys, termios, time
word, cmd = sys.argv[1], sys.argv[2:]
# openpty, not pty.fork: this process keeps the slave end open too, so the last lines CMD writes stay readable after it
# exits (macOS drops unread pty output once the last slave fd closes; Linux keeps it) (#748)
# CMD runs under a leader that waits, after CMD exits, for the rest of its process group (the tee CMD starts in the
# background for its log, still writing its last lines) to end, up to 10 s: on macOS the exit of the session leader
# revokes the tty, and a write after that is lost (#834)
LEAD = """
import os, subprocess, sys, time
rc = subprocess.call(sys.argv[1:])
me, g, end = os.getpid(), os.getpgrp(), time.time() + 10
def others():
    p = subprocess.Popen(["ps", "-A", "-o", "pid=,pgid="], stdout=subprocess.PIPE, universal_newlines=True)
    f = p.communicate()[0].split()
    return [a for a, b in zip(f[::2], f[1::2]) if int(b) == g and int(a) not in (me, p.pid)]
while time.time() < end and others():
    time.sleep(0.1)
sys.exit(rc)
"""
fd, slave = pty.openpty()
def ctty():
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
proc = subprocess.Popen([sys.executable, "-I", "-c", LEAD] + cmd, stdin=slave, stdout=slave, stderr=slave,
                        start_new_session=True, preexec_fn=ctty)
pid = proc.pid
# a tmux server started under CMD (the restore) keeps the pty open, so EOF may never come: stop once CMD has exited
out, typed, end, st = b"", False, time.time() + 120, None
while time.time() < end:
    if st is None:
        done, s = os.waitpid(pid, os.WNOHANG)
        if done:
            st, end = s, min(end, time.time() + 1)
    r, _, _ = select.select([fd], [], [], 0.2)
    if r:
        try:
            b = os.read(fd, 4096)
        except OSError:
            break
        if not b:
            break
        out += b
    if not typed and b"Type restart to go" in out:
        os.write(fd, word.encode() + b"\r"); typed = True
sys.stdout.write(out.decode(errors="replace").replace("\r\n", "\n"))
if st is None:
    _, st = os.waitpid(pid, 0)
sys.exit(os.waitstatus_to_exitcode(st))
EOF
chmod +x "$T/bin/fleetstub" "$T/drop/tmux"
TM() { env -u TMUX tmux -L "$1" "${@:2}"; }
spid() { TM "$1" display-message -p -t "=$2" '#{pid}' 2>/dev/null; }
start_fleet() { # the fleet server on $S: ROUTE and lane-a, roster rows with their pane pids
  TM "$S" new-session -d -s fleet -n ROUTE 'sleep 600' && TM "$S" new-window -d -t "=fleet:" -n lane-a 'sleep 600' || return 1
  local rp lp
  rp=$(TM "$S" display-message -p -t "=fleet:ROUTE" '#{pane_pid}'); lp=$(TM "$S" display-message -p -t "=fleet:lane-a" '#{pane_pid}')
  jq -n --argjson r "$rp" --argjson l "$lp" '{"ROUTE": {"role": "route", "status": "live", "pid": $r}, "lane-a": {"role": "worker", "status": "live", "pid": $l}}' > "$T/state/roster.json"
}
R() { # the restart from a plain terminal: decoy state, the throwaway socket, stub steps
  env FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$T/h/.config/fleet" FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET="$S" \
    FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" FLEET_TMUX_SOCKET_MOVE_WAIT=10 "$KIT/bin/fleet" tmux-socket restart "$@"
}
# TERM: CI sets none, and on a tty tmux then refuses even has-session ("missing or unsuitable terminal") (#745)
RPTY() { python3 -I "$T/type_word.py" "$1" env TERM=xterm-256color FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$T/h/.config/fleet" FLEET_TMUX_SESSION=fleet \
  FLEET_TMUX_SOCKET="$S" FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" FLEET_TMUX_SOCKET_MOVE_WAIT="${2:-10}" "$KIT/bin/fleet" tmux-socket restart --apply; }
untouched() { # label: no kill-server ran, the fleet server pid is still $P0, no restart log
  if grep -q 'kill-server' "$EV" 2>/dev/null; then fail "$1: no kill-server"; else pass "$1: no kill-server"; fi
  eq "$1: the fleet server pid is unchanged" "$(spid "$S" fleet)" "$P0"
  if ls "$T/state/log/"tmux-socket-restart-* >/dev/null 2>&1; then fail "$1: no restart log or backup"; else pass "$1: no restart log or backup"; fi
}

TM "$O" new-session -d -s other 'sleep 600' || { echo "FAIL could not start the other server"; exit 1; }
OP=$(spid "$O" other)
start_fleet || { echo "FAIL could not start the throwaway fleet server"; exit 1; }
P0=$(spid "$S" fleet)
case $P0 in ''|*[!0-9]*) echo "FAIL no fleet server pid"; exit 1 ;; esac
eq "socket proof: the fleet server's socket is under this test's TMUX_TMPDIR" "$(TM "$S" display-message -p '#{socket_path}')" "$SD/tmux-$(id -u)/$S"

# ---- (1) dry run
: > "$EV"
out=$(R --dry-run 2>&1); rc=$?
eq "(1) dry run: exit 0" "$rc" 0
has "(1) dry run names the socket and pid" "$out" "tmux -L $S (session fleet, server pid $P0)"
has "(1) dry run lists the lanes" "$out" "lane-a cli=stub"
has "(1) dry run lists the server's sessions" "$out" "fleet: 2 windows"
has "(1) dry run names the kill by -L" "$out" "tmux -L $S kill-server"
has "(1) dry run says nothing was done" "$out" "Dry run: nothing done"
has "(1) dry run: --apply from a plain terminal" "$out" "Run it from a plain terminal outside tmux"
untouched "(1) dry run"
out=$(env TMUX="$SD/x,1,0" TMUX_PANE=%1 FLEET_ROLE=route FLEET_NAME=ROUTE FLEET_STATE="$T/state" FLEET_TMUX_SESSION=fleet \
  FLEET_TMUX_SOCKET="$S" FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" "$KIT/bin/fleet" tmux-socket restart --dry-run 2>&1); rc=$?
eq "(1) ROUTE inside tmux: dry run exit 0" "$rc" 0
has "(1) ROUTE inside tmux: the plan" "$out" "Dry run: nothing done"
untouched "(1) ROUTE dry run"

# ---- (2) refusals
: > "$EV"
out=$(env FLEET_ROLE=worker FLEET_STATE="$T/state" FLEET_TMUX_SOCKET="$S" "$KIT/bin/fleet" tmux-socket restart --dry-run 2>&1); rc=$?
eq "(2) a worker: exit 1" "$rc" 1
has "(2) a worker: the role guard" "$out" "role worker can't tmux-socket restart"
out=$(env TMUX="$SD/x,1,0" FLEET_STATE="$T/state" FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET="$S" \
  FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" "$KIT/bin/fleet" tmux-socket restart --apply 2>&1 </dev/null); rc=$?
eq "(2) inside tmux: exit 1" "$rc" 1
has "(2) inside tmux: refused" "$out" "REFUSED: this shell runs inside tmux or a fleet lane"
has "(2) inside tmux: names restart --apply" "$out" "fleet tmux-socket restart --apply"
out=$(printf 'restart\n' | R --apply 2>&1); rc=$?
eq "(2) piped restart: exit 1" "$rc" 1
has "(2) piped restart: refused, not a terminal" "$out" "REFUSED: the confirm must be typed on a terminal"
out=$(R --apply 2>&1 </dev/null); rc=$?
eq "(2) stdin /dev/null: exit 1" "$rc" 1
has "(2) stdin /dev/null: refused" "$out" "REFUSED: the confirm must be typed on a terminal"
out=$(RPTY restar 2>&1); rc=$?
eq "(2) a wrong word on a pty: exit 1" "$rc" 1
has "(2) a wrong word: the prompt showed" "$out" "Type restart to go"
has "(2) a wrong word: not confirmed" "$out" "Not confirmed (typed 'restar', want restart). Nothing done."
out=$(RPTY "" 2>&1); rc=$?
eq "(2) an empty line on a pty: exit 1" "$rc" 1
has "(2) an empty line: not confirmed" "$out" "Not confirmed"
out=$(R --apply --yes 2>&1 </dev/null); rc=$?
eq "(2) --yes: exit 2" "$rc" 2
has "(2) --yes: no --yes" "$out" "no --yes"
out=$(R --apply --bogus 2>&1 </dev/null); rc=$?
eq "(2) an unknown flag: exit 2" "$rc" 2
has "(2) an unknown flag: the restart usage" "$out" "usage: fleet tmux-socket restart --dry-run | --apply"
out=$(R 2>&1 </dev/null); rc=$?
eq "(2) no mode flag: exit 1 with usage" "$rc" 1
has "(2) no mode flag: usage" "$out" "usage: fleet tmux-socket restart --dry-run | --apply"
untouched "(2) refusals"
TM default new-session -d -s fleet 'sleep 600' || fail "(2) could not start a default-socket server"
DP=$(spid default fleet)
out=$(env FLEET_STATE="$T/state" FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET=default FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" \
  "$KIT/bin/fleet" tmux-socket restart --dry-run 2>&1); rc=$?
eq "(2) a default-socket fleet: exit 1" "$rc" 1
has "(2) a default-socket fleet: that is a move" "$out" "fleet tmux-socket move --apply"
eq "(2) a default-socket fleet: its server is untouched" "$(spid default fleet)" "$DP"
out=$(env FLEET_STATE="$T/state" FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET="tsr712none-$$" FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" \
  "$KIT/bin/fleet" tmux-socket restart --dry-run 2>&1); rc=$?
eq "(2) the fleet down: exit 1" "$rc" 1
has "(2) the fleet down: names restore" "$out" "The fleet is down"
untouched "(2) default and down"

# ---- (3) a server that outlives kill-server: FAIL step 3, no restore
: > "$EV"
out=$(PATH="$T/drop:$PATH" RPTY restart 1 2>&1); rc=$?
eq "(3) the server outlives the kill: exit 1" "$rc" 1
has "(3) the kill went to -L $S" "$(cat "$EV")" "drop kill-server -L $S kill-server"
has "(3) FAIL step 3" "$out" "FAIL step 3: after 1s the old server (pid $P0) is still up"
has "(3) stopped before the restore" "$out" "Stopped before fleet restore"
if grep -q '^fleet restore' "$EV"; then fail "(3) no restore ran"; else pass "(3) no restore ran"; fi
eq "(3) the fleet server pid is unchanged" "$(spid "$S" fleet)" "$P0"
rm -f "$T/state/log/"tmux-socket-restart-*

# ---- (4) the restart, typed on a pty
: > "$EV"
out=$(RPTY restart 2>&1); rc=$?
eq "(4) restart: exit 0" "$rc" 0
has "(4) the prompt showed" "$out" "Type restart to go"
NP=$(spid "$S" fleet)
case $NP in ''|*[!0-9]*) fail "(4) a server holds the fleet session again (pid '$NP')" ;; *) pass "(4) a server holds the fleet session again" ;; esac
[ "$NP" != "$P0" ] && pass "(4) a new server pid ($P0 -> $NP)" || fail "(4) a new server pid (still $P0)"
kill -0 "$P0" 2>/dev/null && fail "(4) the old server process is gone" || pass "(4) the old server process is gone"
eq "(4) stub lanes restored" "$(TM "$S" list-windows -t "=fleet" -F '#{window_name}' | tr '\n' ' ')" "ROUTE lane-a "
eq "(4) restore ran on the same socket" "$(grep '^fleet restore' "$EV")" "fleet restore FLEET_TMUX_SOCKET=$S LEGACY=unset"
for c in socket new-server restore doctor ls; do has "(4) PASS $c" "$out" "PASS $c:"; done
eq "(4) no FAIL line" "$(printf '%s\n' "$out" | grep -c '^FAIL')" 0
has "(4) DONE" "$out" "DONE the fleet's tmux server is new: tmux -L $S, pid $NP"
log=$(printf '%s\n' "$out" | sed -n 's/^Log: //p' | tail -1)
case $log in "$T/state/log/"tmux-socket-restart-*.log) [ -f "$log" ] && pass "(4) a log under \$FLEET_STATE/log/" || fail "(4) the log file exists" ;; *) fail "(4) a log under \$FLEET_STATE/log/ ($log)" ;; esac
bak=${log%.log}.roster.json note=${log%.log}.rollback.txt
cmp -s "$bak" "$T/state/roster.json" && pass "(4) the roster backup matches the roster" || fail "(4) the roster backup matches the roster"
has "(4) the rollback note names the backup" "$(cat "$note" 2>/dev/null)" "$bak"
has "(4) the rollback note: kill only by -L" "$(cat "$note" 2>/dev/null)" "tmux -L $S kill-server"
eq "(4) the other server's pid is unchanged" "$(spid "$O" other)" "$OP"
TM "$O" has-session -t "=other" 2>/dev/null && pass "(4) the other server's session survives" || fail "(4) the other server's session survives"
eq "(4) the default-socket server is untouched" "$(spid default fleet)" "$DP"

# ---- (5) the guard still refuses a bare kill-server from a lane of the restarted server
FS=$(TM "$S" display-message -p '#{socket_path}')
env PATH="$SRC/lib/pr-shim:$PATH" TMUX="$FS,1,0" TMUX_PANE=%1 FLEET_NAME=lane-a FLEET_STATE="$T/state" \
  FLEET_TMUX_SOCKET_PATH="$FS" FLEET_TMUX_SOCKET="$S" tmux kill-server 2>/dev/null; rc=$?
eq "(5) bare kill-server from a lane: refused" "$rc" 1
eq "(5) the restarted server survives" "$(spid "$S" fleet)" "$NP"

if [ "$fails" = 0 ]; then echo "ALL PASS"; else echo "$fails FAIL"; fi
[ "$fails" = 0 ]
