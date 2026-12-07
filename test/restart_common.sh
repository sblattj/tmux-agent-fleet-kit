# Sourced by the test_restart*.sh files of `fleet restart` (issue #404) with HERE set to the test dir and P to a lane name prefix: a scratch fleet for
# `fleet restart`. Private tmux servers, temp FLEET_STATE, HOME and FLEET_CLAUDE_HOME, stub claude and opencode, a stand-in
# relay agent. Never the live fleet. FLEET_RESTART_TEST=DIR (see lib/fleet_restart.py) lets it run without a terminal and
# stops it at a named stage.
KIT=$(cd "$HERE/.." && pwd -P); FLEET=$KIT/bin/fleet
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE TMUX_TMPDIR SSH_CONNECTION
T=$(mktemp -d "${TMPDIR:-/tmp}/rstart.XXXXXX"); T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"; no_host_tick "$T"
OTHER=rstart-other-$$
export FLEET_TMUX_SOCKET=rstart-$$ FLEET_TMUX_SESSION=rst FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude
export FLEET_CONFIG_DIR=$T/config FLEET_ROLES_FILE=$T/config/roles.toml FLEET_STOP_WAIT=1 FLEET_SIDE_POLL=0.2
W=$T/work; R=$FLEET_STATE/roster.json; G=$T/pause
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CONFIG_DIR" "$W" "$W/bad" "$T/bin" "$T/argv" "$G"
printf 'desks = ["ROUTE", "DECIDE", "WATCH"]\n' > "$FLEET_ROLES_FILE"
. "$HERE/reap_run_procs.sh"
LP=
cleanup() {
  local rc=$?
  rm -f "$G"/*.pause; [ -z "$LP" ] || kill "$LP" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" "$OTHER" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"; exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); return 1; fi; }
said() { grep -qF -- "$1" "$T/o"; }
unsaid() { ! said "$1"; }
no() { ! "$@"; }
waitfor() { local e=$(( $(date +%s) + ${WAIT:-90} )); while ! "$@" >/dev/null 2>&1; do [ "$(date +%s)" -lt "$e" ] || return 1; sleep 0.1; done; }
tick() { "$FLEET" tick; }  # shielded by no_host_tick above

cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
trap '' HUP
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
printf '%s\n' "\$@" > "$T/argv/.\$n.\$\$"; mv "$T/argv/.\$n.\$\$" "$T/argv/\$n"
printf '> '
while :; do sleep 1; done
EOF
# opencode: refuses to answer unless it is --standalone with stdin closed, then does what $T/oc says
cat > "$T/bin/opencode" <<EOF
#!/usr/bin/env bash
case " \$* " in *" --standalone "*) ;; *) echo "not standalone" >&2; exit 1 ;; esac
if read -r -t 2 x; then echo "stdin is open" >&2; exit 1; elif [ \$? -gt 128 ]; then echo "stdin is open" >&2; exit 1; fi
echo "tmux=\${TMUX%%,*} args=\$*" > "$T/oc.ran"
case \$(cat "$T/oc") in
  ok) echo '{"type":"text","part":{"text":"OK"}}' ;;
  error) echo '{"type":"error","error":{"type":"x","message":"no such model"}}'; exit 1 ;;
  empty) echo '{"type":"step_finish"}' ;;
  hang) sleep 600 ;;
esac
EOF
# the real fleet command with a stand-in relay agent
cat > "$T/bin/fleet" <<EOF
#!/usr/bin/env bash
[ "\$1" = relay ] || exec "\${RST_KIT:-$KIT}/bin/fleet" "\$@"
F=$T/relay
case \$2 in
  status) if [ -f \$F.up ]; then echo "relay agent: alive, status ok"; else echo "relay agent: dead, status stopped"; fi ;;
  stop) [ ! -f \$F.nostop ] || { echo "will not stop"; exit 1; }
    echo stop >> \$F.log; if [ -f \$F.slow ]; then (sleep 3; rm -f \$F.up) > /dev/null 2>&1 & else rm -f \$F.up; fi ;;
  start) [ ! -f \$F.up ] || { echo "already running"; exit 1; }; echo "start \$3 \$4" >> \$F.log; [ ! -f \$F.nostart ] || exit 1; touch \$F.up ;;
esac
EOF
chmod +x "$T/bin"/*
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_OPENCODE_BIN=$T/bin/opencode FLEET_BIN=$T/bin/fleet

get() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
own() { local pp; pp=$(tm display-message -p -t "$(get "$1" pane)" '#{pane_pid}' 2>/dev/null) && ps -ww -o command= -p "$pp" | grep -q "/launch/$1\.sh"; }
resumed() { [ "$(awk 'p {print; exit} $0=="--resume" {p=1}' "$T/argv/$1")" = "$(jq -r ".$1.session_id" "$T/r1")" ]; }
srv() { tm list-sessions -F '#{pid}' 2>/dev/null | head -1; }
clis() { ps -axww -o command= | grep -F "$T/bin/claude " | grep -v grep | sed -E 's/.* -n ([A-Z]+) .*/\1/' | sort | tr '\n' ' '; }
DESKS="ROUTE DECIDE WATCH"; WORK="${P}GOAL ${P}MET"
ALL=$(printf '%s\n' $DESKS $WORK | sort | tr '\n' ' ')
allup() { local n; for n in $DESKS $WORK; do own "$n" || return 1; done; }
state_sum() { (cd "$FLEET_STATE" && find . -type f ! -path './log/*' ! -name '*.lock' | sort | while read -r f; do cksum "$f"; done | cksum); }
# run the command under test: rr LABEL-RC INPUT ARGS...   output in $T/o
rr() { local want=$1 in=$2 rc; shift 2; printf '%s\n' "$in" | FLEET_RESTART_TEST=$G "$FLEET" restart --no-proof "$@" > "$T/o" 2>&1; rc=$?
  eq "$L: exit code" "$want" "$rc" || cat "$T/o"; }
# the same in the background, held at a stage
bg() { local stage=$1 in=$2; shift 2; rm -f "$G"/*.pause "$G"/*.reached; touch "$G/$stage.pause"; printf '%s\n' "$in" > "$T/in"
  FLEET_RESTART_TEST=$G "${RST_KIT:-$KIT}/bin/fleet" restart --no-proof "$@" < "$T/in" > "$T/o" 2>&1 & BG=$!
  WAIT=300 waitfor test -e "$G/$stage.reached" || { echo "FAIL $L: never got to stage $stage"; FAILS=$((FAILS+1)); cat "$T/o"; }; }
go() { rm -f "$G"/*.pause; wait "$BG"; RC=$?; rm -f "$G"/*.reached; }
# a test that ends with the whole fleet up again
good() { allup || waitfor allup
  t "$L: every desk and lane is in its own pane" allup
  eq "$L: one CLI per desk and lane" "$ALL" "$(clis)"
  for n in $DESKS $WORK; do t "$L: $n is on its own session" resumed "$n"; done
  t "$L: the hold is off" test ! -e "$FLEET_STATE/restart-hold.json"
  t "$L: no holder session is left" no tm has-session -t =restart-holder
  t "$L: the relay agent is up" test -e "$T/relay.up"
  t "$L: it says it is clean" said "RESTART OK"
  cp "$R" "$T/r1"; }

# ---- setup: 3 desks, a lane with an active goal, one whose goal is met, a parked one with a low old pane id
python3 - "$T/port" <<'E' &
import os, socket, sys
s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(50)
open(sys.argv[1] + ".t", "w").write(str(s.getsockname()[1])); os.rename(sys.argv[1] + ".t", sys.argv[1])
s.settimeout(1200)
try:
    while True: s.accept()[0].close()
except OSError: pass
E
LP=$!; waitfor test -s "$T/port"; PORT=$(cat "$T/port")
gw() { printf '{"address": "%s", "model": "%s", "timeout": %s}\n' "${1:-127.0.0.1:$PORT}" stub/small "${2:-30}" > "$FLEET_CONFIG_DIR/gateway.json"; }
gw; echo ok > "$T/oc"; echo '{}' > "$FLEET_STATE/relay.json"; touch "$T/relay.up"
printf '/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n' "$T/g.json" > "$T/cond.txt"
tm -f /dev/null new-session -d -s hold -c "$T"
i=0; while [ $i -lt 20 ]; do tm new-window -d -t =hold: true; i=$((i+1)); done
"$FLEET" desks up --no-proof --dir "$W" > "$T/o" 2>&1; t "setup: desks up" test $? = 0 || cat "$T/o"
for n in $WORK ${P}PARK; do "$FLEET" launch --no-proof --dir "$W" "$n" goal "$T/cond.txt" > "$T/o" 2>&1 || cat "$T/o"; waitfor test -s "$T/argv/$n"; done
for n in $DESKS $WORK ${P}PARK; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"<local-command-stdout>Goal set: work the goal file</local-command-stdout>"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(get "$n" session_id).jsonl"
done
printf '{"type":"attachment","timestamp":"2026-11-30T11:00:00Z","attachment":{"type":"goal_status","met":true,"condition":"x"}}\n' >> "$FLEET_CLAUDE_HOME/projects/slug/$(get ${P}MET session_id).jsonl"
"$FLEET" park ${P}PARK --no-compact --force > "$T/o" 2>&1 || cat "$T/o"
jq --arg n "${P}PARK" '.[$n].pane="%3"' "$R" > "$R.t" && mv "$R.t" "$R"; tm kill-session -t =hold
tmux -L "$OTHER" -f /dev/null new-session -d -s other; other=$(tmux -L "$OTHER" list-sessions -F '#{pid}')
echo "$OTHER" > "$G/others"  # not the servers of tests that run next to this one
t "setup: the fleet is up" waitfor allup; cp "$R" "$T/r1"

