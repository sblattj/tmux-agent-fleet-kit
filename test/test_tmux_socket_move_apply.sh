#!/usr/bin/env bash
# own-tmux: tmux here is a stub script on PATH that keeps its "servers" as files under this test's dir; no real server
# test_tmux_socket_move_apply.sh: issue #697, `fleet tmux-socket move --apply [--yes]` moves an older fleet from the
# default tmux socket to tmux -L fleet in one command (lib/fleet_tmux_socket_move.sh).
# Every tmux by name is a stub ($T/bin/tmux): a server is a file $T/srv/<socket>, its lane pids are in
# $T/srv/<socket>.pids, and it never runs a real tmux. The fleet steps the move runs (FLEET_TMUX_SOCKET_MOVE_FLEET) are a
# stub too ($T/bin/fleetstub): `tmux-socket` and `remote attach-line` run this kit's real code, `restore` places the
# session on the socket its env picks (so an inherited old-fleet pick shows up as a restore on the default socket),
# `doctor install --json` and `ls` print fixed rows. Both stubs append to one event log, so the order of steps shows.
#  (1) refusals: TMUX, TMUX_PANE, FLEET_ROLE, FLEET_NAME, a tmux ancestor process: exit 1, nothing stopped
#  (2) nothing to do (already on tmux -L fleet), the fleet down (no server), split (both): no kill-server
#  (3) no Enter (stdin closed, no --yes): nothing done
#  (4) the full move with --yes: kill-server by -L default only, the old server and lane pids gone before the pick
#      check, restore with the pick unset (lands on tmux -L fleet), five PASS lines, a log under $FLEET_STATE/log/,
#      no remote section when fleet remote is not set up
#  (5) with fleet remote set up ($FLEET_STATE/remote.json) and Enter typed: the new attach line names tmux -L fleet
#      and the saved command must be replaced, no new key
# MOVE_TEST_KIT: run against another kit tree (the base) for the red run.
# issue #681: tmux guard tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ] && [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "SKIP test_tmux_socket_move_apply.sh: tmux socket tests run only on Linux (the release gate's Linux leg) and in CI, never on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # #255: the FLEET_* drop above took run_all's roles.toml shield
export FLEET_TMUX_SOCKET_MOVE_SCOPE=off  # #721: stub tmux, no real server to keep out of a unit (a CI runner may sit in one)
unset TMUX TMUX_PANE ZDOTDIR BASH_ENV
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
KIT=$(cd "${MOVE_TEST_KIT:-$SRC}" && pwd -P)
command -v jq >/dev/null || { echo "SKIP no jq"; exit 0; }
command -v ps >/dev/null || { echo "SKIP no ps"; exit 0; }
T=$(mktemp -d "${TMPDIR:-/tmp}/tsma.XXXXXX"); T=$(cd "$T" && pwd -P)
mkdir -p "$T/bin" "$T/srv" "$T/state" "$T/h/.config/fleet" "$T/s" "$T/anc"
export HOME=$T/h TMUX_TMPDIR=$T/s
EV=$T/events.log
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $2)" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 ('$3' in: $2)" ;; *) pass "$1" ;; esac; }
PIDS=()
cleanup() {
  local p
  for p in ${PIDS[@]+"${PIDS[@]}"}; do kill "$p" 2>/dev/null; done
  rm -rf "${T:?}"
}
trap cleanup EXIT

cat > "$T/bin/tmux" <<EOF
#!/bin/sh
# stub tmux: a server is the file $T/srv/<socket>; -S is refused (the move names servers by -L only)
sock=default cmd= a="\$*"
while [ \$# -gt 0 ]; do
  case \$1 in
    -L) sock=\$2; shift 2 ;;
    -S) echo "stub tmux: -S refused: \$a" >&2; echo "tmux REFUSED-S \$a" >> "$EV"; exit 97 ;;
    -f) shift 2 ;; -*) shift ;; *) cmd=\$1; break ;;
  esac
done
echo "tmux -L \$sock \$cmd TMUX=\${TMUX-unset}" >> "$EV"
f="$T/srv/\$sock"
case \$cmd in
  has-session) [ -f "\$f" ] ;;
  list-sessions) [ -f "\$f" ] || { echo "no server running on \$f" >&2; exit 1; }; echo "fleet: 4 windows"; echo "scratch: 1 windows" ;;
  kill-server)
    [ -f "\$f" ] || { echo "no server running on \$f" >&2; exit 1; }
    rm -f "\$f"
    if [ -f "\$f.pids" ]; then for p in \$(cat "\$f.pids"); do kill "\$p" 2>/dev/null; done; rm -f "\$f.pids"; fi ;;
  new-session) : > "\$f" ;;
  *) exit 1 ;;
esac
EOF
cat > "$T/bin/fleetstub" <<EOF
#!/bin/sh
# stub of the fleet steps the move runs; tmux-socket and remote attach-line are the kit's own code
echo "fleet \$* FLEET_TMUX_SOCKET=\${FLEET_TMUX_SOCKET-unset} LEGACY=\${FLEET_TMUX_SOCKET_LEGACY-unset}" >> "$EV"
case \$1 in
  tmux-socket) exec "$KIT/bin/fleet" "\$@" ;;
  remote) exec "$KIT/bin/fleet" "\$@" ;;
  restore)
    # the kit's own pick (lib/fleet_tmux_socket.sh): an inherited old-fleet pick restores on the default socket
    if [ "\${FLEET_TMUX_SOCKET_LEGACY:-}" = 1 ] || { [ "\${FLEET_TMUX_SOCKET+x}" = x ] && [ -z "\$FLEET_TMUX_SOCKET" ]; }; then s=default
    else s=\${FLEET_TMUX_SOCKET:-fleet}; fi
    tmux -L "\$s" new-session -d -s fleet; echo "OK restore done (on \$s)" ;;
  doctor) echo '{"items":[{"kind":"tmux-socket","name":"the fleet tmux server is on its own socket","verdict":"ok"},{"kind":"other","name":"x","verdict":"blocks"}]}' ;;
  ls) echo "ROUTE cli=claude mode=desk pane=%1 alive mesh=yes"; echo "old-lane cli=claude mode=goal pane=%9 dead mesh=yes" ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$T/bin/tmux" "$T/bin/fleetstub"
ln -s "$(command -v bash)" "$T/anc/tmux"   # a process whose name is tmux, for the ancestor refusal
BASEPATH=$T/bin:$PATH
# socket proof: every tmux by name in this test (and in the kit it runs) is the stub
eq "socket proof: tmux on this test's PATH is the stub" "$(PATH=$BASEPATH command -v tmux)" "$T/bin/tmux"

reset_srv() { # reset_srv <socket>...: exactly those stub servers hold the fleet session; empty event log
  rm -f "$T/srv/"*; : > "$EV"
  local s; for s in "$@"; do : > "$T/srv/$s"; done
}
M() { # the move, from outside any lane: this test's state, the stub tmux and fleet steps
  env PATH="$BASEPATH" FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$T/h/.config/fleet" FLEET_TMUX_SESSION=fleet \
    FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" FLEET_TMUX_SOCKET_MOVE_WAIT=10 "$KIT/bin/fleet" tmux-socket move "$@"
}
no_kill() { # label: no kill-server reached the stub and the old server still holds the session
  if grep -q ' kill-server' "$EV"; then fail "$1: no kill-server (events: $(tr '\n' '|' < "$EV"))"; else pass "$1: no kill-server"; fi
  [ -f "$T/srv/default" ] && pass "$1: the old server is still up" || fail "$1: the old server is gone"
}

# ---- (1) refusals, each with the old fleet up
for r in "TMUX=$T/s/x,1,0" "TMUX_PANE=%3" "FLEET_ROLE=worker" "FLEET_NAME=some-lane"; do
  reset_srv default
  out=$(env "$r" PATH="$BASEPATH" FLEET_STATE="$T/state" FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" \
    "$KIT/bin/fleet" tmux-socket move --apply --yes 2>&1); rc=$?
  eq "(1) ${r%%=*} set: exit 1" "$rc" 1
  has "(1) ${r%%=*} set: refused, names it" "$out" "REFUSED: this shell runs inside tmux or a fleet lane"
  has "(1) ${r%%=*} set: says why" "$out" "${r%%=*} is set"
  no_kill "(1) ${r%%=*} set"
done
reset_srv default
out=$(env PATH="$BASEPATH" FLEET_STATE="$T/state" FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" \
  "$T/anc/tmux" -c '"$1/bin/fleet" tmux-socket move --apply --yes; exit $?' _ "$KIT" 2>&1); rc=$?
eq "(1) a tmux ancestor process: exit 1" "$rc" 1
has "(1) a tmux ancestor process: refused, names it" "$out" "is tmux"
no_kill "(1) a tmux ancestor"
reset_srv default
out=$(M --apply --bogus 2>&1); rc=$?
eq "(1) an unknown flag: exit 2" "$rc" 2
no_kill "(1) an unknown flag"

# ---- (2) nothing to move
reset_srv fleet
out=$(M --apply --yes 2>&1); rc=$?
eq "(2) already on tmux -L fleet: exit 0" "$rc" 0
has "(2) already on tmux -L fleet: nothing to do" "$out" "Nothing to do: the fleet is already on tmux -L fleet."
grep -q ' kill-server' "$EV" && fail "(2) already moved: a kill-server ran" || pass "(2) already moved: no kill-server"
reset_srv
out=$(M --apply --yes 2>&1); rc=$?
eq "(2) no server holds the session: exit 1" "$rc" 1
has "(2) no server: says the fleet is down and names fleet restore" "$out" "Bring it back on tmux -L fleet with: fleet restore"
grep -q ' kill-server' "$EV" && fail "(2) down: a kill-server ran" || pass "(2) down: no kill-server"
reset_srv default fleet
out=$(M --apply --yes 2>&1); rc=$?
eq "(2) both servers hold it: exit 1" "$rc" 1
has "(2) both: a move half done" "$out" "on two servers"
no_kill "(2) both"

# ---- (3) no Enter: stdin closed and no --yes
reset_srv default
out=$(M --apply 2>&1 </dev/null); rc=$?
eq "(3) no input: exit 1" "$rc" 1
has "(3) no input: nothing done" "$out" "no input; nothing done"
no_kill "(3) no input"

# ---- (4) the full move, --yes, fleet remote not set up
reset_srv default
sleep 300 & lp=$!; PIDS+=("$lp")
printf '%s\n' "$lp" > "$T/srv/default.pids"
jq -n --argjson p "$lp" '{"ROUTE": {"role": "route", "status": "live", "pid": $p}, "old-lane": {"status": "parked", "pid": 1}}' > "$T/state/roster.json"
out=$(M --apply --yes 2>&1); rc=$?
eq "(4) full move: exit 0" "$rc" 0
has "(4) shows the live lanes" "$out" "ROUTE cli=claude mode=desk pane=%1 alive"
has "(4) shows every default-server session" "$out" "scratch: 1 windows"
has "(4) --yes goes on without the prompt" "$out" "--yes: going on without the Enter prompt"
kills=$(grep ' kill-server' "$EV")
eq "(4) one kill-server, by -L default" "$kills" "tmux -L default kill-server TMUX=unset"
if kill -0 "$lp" 2>/dev/null; then fail "(4) the lane pid exited"; else pass "(4) the lane pid exited"; fi
has "(4) waited for the old server and lane processes" "$out" "OK old server down, lane processes exited"
order=$(grep -nE ' kill-server|^fleet restore|^fleet doctor' "$EV" | cut -d: -f1 | tr '\n' ' ')
k=$(grep -n ' kill-server' "$EV" | cut -d: -f1); r=$(grep -n '^fleet restore' "$EV" | cut -d: -f1); d=$(grep -n '^fleet doctor' "$EV" | cut -d: -f1)
[ -n "$k" ] && [ -n "$r" ] && [ -n "$d" ] && [ "$k" -lt "$r" ] && [ "$r" -lt "$d" ] \
  && pass "(4) order: kill-server, then restore, then doctor" || fail "(4) order: kill-server, then restore, then doctor (lines $order)"
p4=$(awk -v k="$k" -v r="$r" 'NR > k && NR < r && /^fleet tmux-socket/' "$EV")
has "(4) the pick is checked between the kill and restore" "$p4" "fleet tmux-socket"
eq "(4) restore ran with the socket pick unset" "$(grep '^fleet restore' "$EV")" "fleet restore FLEET_TMUX_SOCKET=unset LEGACY=unset"
[ -f "$T/srv/fleet" ] && [ ! -f "$T/srv/default" ] && pass "(4) the session is on tmux -L fleet only" || fail "(4) the session is on tmux -L fleet only ($(ls "$T/srv"))"
for c in socket old-gone restore doctor ls; do has "(4) PASS $c" "$out" "PASS $c:"; done
hasnt "(4) no FAIL line" "$out" "FAIL"
hasnt "(4) no remote section without fleet remote" "$out" "attach line changed"
has "(4) DONE names fleet attach" "$out" "DONE the fleet is on tmux -L fleet. Attach: fleet attach"
log=$(printf '%s\n' "$out" | sed -n 's/^Log: //p' | tail -1)  # this run's own log: (3) opened one too
[ -n "$log" ] && [ -f "$log" ] && case $log in "$T/state/log/"tmux-socket-move-*.log) true ;; *) false ;; esac && pass "(4) a log under \$FLEET_STATE/log/" || fail "(4) a log under \$FLEET_STATE/log/"
k=0; while [ -n "$log" ] && ! grep -q '^Log: ' <(tail -1 "$log") && [ "$k" -lt 50 ]; do k=$((k + 1)); sleep 0.1; done
[ -n "$log" ] && has "(4) the log holds the PASS lines" "$(cat "$log")" "PASS doctor: 1 tmux-socket items ok"

# ---- (5) fleet remote set up, Enter typed
reset_srv default
printf '{"sshd_was_on_before_setup": false, "dropin": "x"}\n' > "$T/state/remote.json"
out=$(printf '\n' | env FLEET_REMOTE_IP=100.64.0.7 PATH="$BASEPATH" FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$T/h/.config/fleet" \
  FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" FLEET_TMUX_SOCKET_MOVE_WAIT=10 \
  "$KIT/bin/fleet" tmux-socket move --apply 2>&1); rc=$?
eq "(5) remote set up, Enter: exit 0" "$rc" 0
has "(5) the Enter prompt was shown" "$out" "Press Enter to go"
has "(5) the remote section" "$out" "== fleet remote: the attach line changed"
has "(5) the new attach line names tmux -L fleet" "$out" "-L fleet attach -t fleet"
has "(5) the attach line is for the overlay address" "$out" "@100.64.0.7 -- "
has "(5) the saved command must be replaced" "$out" "Replace the attach command saved in your phone's terminal app"
has "(5) no new key needed" "$out" "no new key needed"
eq "(5) attach-line ran after the move, with the pick unset" "$(grep '^fleet remote' "$EV")" "fleet remote attach-line FLEET_TMUX_SOCKET=unset LEGACY=unset"

if [ "$fails" = 0 ]; then echo "ALL PASS"; else echo "$fails FAIL"; fi
[ "$fails" = 0 ]
