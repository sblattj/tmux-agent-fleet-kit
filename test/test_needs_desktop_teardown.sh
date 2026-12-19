#!/usr/bin/env bash
# Issue #935, build row B2b (docs/design/needs-desktop-host-lane.md, Kill paths and Test 11): a --needs desktop lane's
# claude runs in its own desk tmux server (tmux -L <desk socket>, session =<lane>), so ending the fleet pane is not
# enough. The desktop teardown ends that session by name on the named desk socket, then the lane's recorded processes
# (bounded, then KILL by pid), and the Terminal window closes itself through osascript once its attach client is gone.
#  11a. fleet stop with the fleet pane gone still ends the desk session and the claude pid (exit 0)
#  11b. fleet stop of a healthy desktop lane ends the desk session, the claude pid and the fleet pane
#  11c. a claude that ignores HUP, TERM and INT is killed within the bound
#  11d. fleet park ends the desk session, even when the claude ignores the C-c
#  11e. fleet cleanup lists a desk session with no live desktop lane, ends it only on --apply, leaves a live lane's alone,
#       and leaves one alone while a launch holds the lock
#  11f. fleet tick ends such a session; FLEET_TICK_READONLY=1 does not; --json stays JSON
#  11g. a desk socket that names the fleet's own server is refused: nothing on the fleet socket is killed
#  11j. the desk socket is per Mac: a session another fleet state launched, or one with no mark, is never swept
#  11h. the Terminal window (a pty here) closes itself: osascript is asked to close the window whose tty it ran in
#  11i. after the teardowns, fleet desktop check reads no live desktop lane and a free lock
# Never a real Terminal window, never a real osascript: open and osascript are stubs first on PATH (checked before the
# first launch). Own mktemp dir, own tmux sockets, own FLEET_STATE, lane names DKT*. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES TMUX TMUX_PANE XDG_CONFIG_HOME
FLEET=$ROOT/bin/fleet
GOALBIN=$ROOT/bin/fleet-goal
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetdeskdown.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
. "$HERE/reap_run_procs.sh"
TMUX_TMPDIR=$(mktemp -d /tmp/dktt.XXXXXX); export TMUX_TMPDIR  # short: a socket path has a ~104 byte limit
export FLEET_TMUX_SOCKET=dkt-fleet-$$ FLEET_TMUX_SESSION=dktsess FLEET_DESK_TMUX_SOCKET=dkt-desk-$$
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" "$FLEET_DESK_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  [ -n "${DKT_KEEP:-}" ] || rm -rf "${T:?}" "${TMUX_TMPDIR:?}"; [ -z "${DKT_KEEP:-}" ] || echo "kept $T"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM; trap 'exit 129' HUP; trap 'exit 130' INT
export HOME=$T/home
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_DIR=$T FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=20 FLEET_DESKTOP_STOP_WAIT=1 FLEET_STOP_WAIT=1
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/bin" "$T/work"
printf '%s\n' '{"prSweep": {"hosts": [{"kind": "github"}], "repos": ["acme/widget"]}}' > "$FLEET_STATE/watch.json"

# Stubs, first on PATH. open -a Terminal SCRIPT runs SCRIPT in the background under a pty (python pty.spawn), as a
# Terminal window would give it a tty, with no fd of the launcher's (LaunchServices starts Terminal, not the caller:
# an inherited lane-lock fd would hold the lane's lock for the desk server's life), and returns at once. osascript only logs its argv. tmux logs, then runs tmux.
REALPATH=$PATH
cat > "$T/bin/tmux" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/tmux.log"
PATH='$REALPATH' exec tmux "\$@"
EOF
cat > "$T/bin/open" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/open.log"
if [ "\${1:-}" = -a ] && [ "\${2:-}" = Terminal ] && [ -f "\${3:-}" ]; then
  nohup python3 -c 'import os, pty, sys; os.closerange(3, 4096); pty.spawn(sys.argv[1:])' bash "\$3" </dev/null >>"$T/open-run.log" 2>&1 &
fi
exit 0
EOF
cat > "$T/bin/osascript" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/osascript.log"
exit 0
EOF
cat > "$T/bin/uname" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = -s ]; then echo Darwin; exit 0; fi
PATH='$REALPATH' exec uname "\$@"
EOF
cat > "$T/bin/sw_vers" <<'EOF'
#!/usr/bin/env bash
case ${1:-} in -productVersion) echo 27.2.1 ;; *) echo "ProductVersion: 27.2.1" ;; esac
EOF
# claude: --version for the preflight; otherwise ignore INT (a busy claude does not quit on C-c), record argv and pid,
# write the transcript the proof waits for, print a marker and wait. DKTH* also ignores HUP and TERM (hung).
cat > "$T/bin/claude-stub" <<'EOF'
#!/usr/bin/env bash
if [ "${1:-}" = --version ]; then echo "2.1.353 (Claude Code)"; exit 0; fi
n=${FLEET_NAME:-none}
trap '' INT
case $n in DKTH*) trap '' HUP TERM ;; esac
printf '%s\n' "$@" > "$FLEET_STATE/dkt-stub.$n.argv"
echo $$ > "$FLEET_STATE/dkt-stub.$n.pid"
sid=; prev=
for a in "$@"; do [ "$prev" != --session-id ] || sid=$a; prev=$a; done
mkdir -p "$HOME/.claude/projects/dkt"
printf '{"type":"user","message":"Goal set: stub"}\n' > "$HOME/.claude/projects/dkt/${sid:-nosid}.jsonl"
echo "DKT-STUB-READY $n"
while :; do sleep 1; done
EOF
chmod +x "$T/bin/tmux" "$T/bin/open" "$T/bin/osascript" "$T/bin/uname" "$T/bin/sw_vers" "$T/bin/claude-stub"
export PATH=$T/bin:$PATH
export FLEET_CLAUDE_BIN=$T/bin/claude-stub
for s in open osascript; do
  if [ "$(type -P "$s")" != "$T/bin/$s" ]; then echo "FAIL $s is not the stub ($(type -P "$s")); not launching"; exit 1; fi
done

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
waitfor() { # seconds cmd... -> 0 once cmd succeeds, polled every 0.2 s
  local n=$(( $1 * 5 )) i=0; shift
  while [ "$i" -lt "$n" ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.2; i=$((i+1)); done
  return 1
}
dtm() { tmux -L "$FLEET_DESK_TMUX_SOCKET" "$@"; }
ftm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
desk_up() { dtm has-session -t "=$1" 2>/dev/null; }
desk_down() { ! desk_up "$1"; }
stub_pid() { cat "$FLEET_STATE/dkt-stub.$1.pid" 2>/dev/null; }
pid_gone() { [ -n "$1" ] && ! kill -0 "$1" 2>/dev/null; }
pane_of() { jq -r --arg n "$1" '.[$n].pane // empty' "$FLEET_STATE/roster.json"; }
pane_gone() { ! ftm list-panes -a -F '#{pane_id}' 2>/dev/null | grep -qxF -- "$1"; }  # display-message falls back on a miss
flog_has() { grep -qF -- "$1" "$FLEET_STATE/log/fleet.log" 2>/dev/null; }

"$GOALBIN" new "$T/desk.goal.json" --goal 'Desktop teardown test goal' --report-to ROUTE >/dev/null
python3 - "$T/desk.goal.json" <<'EOF'
import json, sys
p = sys.argv[1]; d = json.load(open(p)); d['desktop'] = {'apps': ['TextEdit'], 'trust': 1}; json.dump(d, open(p, 'w'), indent=2)
EOF
"$GOALBIN" condition "$T/desk.goal.json" > "$T/desk.cond.txt"
launch() { # NAME -> RC, and a live desk session and claude, or a FAIL line
  RC=0; "$FLEET" launch --dir "$T/work" --needs desktop "$1" goal "$T/desk.cond.txt" >"$T/$1.out" 2>&1 || RC=$?
  echo "  launch $1: rc=$RC [$(grep -m1 '^FAIL' "$T/$1.out" || true)]"
  [ "$RC" = 0 ] && desk_up "$1" && [ -n "$(stub_pid "$1")" ]
}
stop() { # NAME -> RC, OUT, SECS
  local s=$SECONDS; RC=0; OUT=$("$FLEET" stop "$1" 2>&1) || RC=$?; SECS=$((SECONDS - s))
  echo "  stop $1: rc=$RC ${SECS}s [$(printf '%s' "$OUT" | tr '\n' ' ' | cut -c1-200)]"
}

# ---- 11a: fleet stop with the fleet pane gone
t "11a: desktop lane DKTA launches" launch DKTA
PA=$(stub_pid DKTA); PANEA=$(pane_of DKTA)
ftm kill-pane -t "$PANEA" 2>/dev/null
setup_a() { waitfor 5 pane_gone "$PANEA" && desk_up DKTA; }
t "11a: (setup) the fleet pane is gone and the desk session still runs" setup_a
stop DKTA
t "11a: fleet stop exits 0 with the fleet pane gone" test "$RC" = 0
t "11a: ... and says OK stopped" bash -c 'printf "%s" "$1" | grep -q "^OK stopped DKTA"' _ "$OUT"
t "11a: ... and the desk session =DKTA is gone" waitfor 5 desk_down DKTA
t "11a: ... and the claude pid is gone" waitfor 5 pid_gone "$PA"
t "11a: ... and the teardown is in fleet.log" flog_has "DKTA desktop teardown"

# ---- 11b and 11h: a healthy lane, its Terminal window
t "11b: desktop lane DKTB launches" launch DKTB
PB=$(stub_pid DKTB); PANEB=$(pane_of DKTB)
TTYB=$(cat "$FLEET_STATE/desktop/DKTB/terminal.tty" 2>/dev/null || true)
echo "  DKTB Terminal tty: ${TTYB:-none}"
t "11h: terminal.command recorded the tty it runs in" bash -c 'case $1 in /dev/*) true ;; *) false ;; esac' _ "$TTYB"
stop DKTB
t "11b: fleet stop exits 0" test "$RC" = 0
t "11b: ... and the desk session =DKTB is gone" waitfor 5 desk_down DKTB
t "11b: ... and the claude pid is gone" waitfor 5 pid_gone "$PB"
t "11b: ... and the fleet pane is gone" waitfor 5 pane_gone "$PANEB"
t "11h: osascript is asked to close the Terminal window with that tty" waitfor 10 bash -c '[ -n "$2" ] && grep -F "Terminal" "$1" | grep -F "close" | grep -qF "tty is \"$2\""' _ "$T/osascript.log" "$TTYB"
t "11h: ... and never the front window" bash -c '! grep -qi "front window" "$1" 2>/dev/null' _ "$T/osascript.log"

# ---- 11c: a hung claude is killed within the bound
t "11c: desktop lane DKTH launches" launch DKTH
PH=$(stub_pid DKTH)
stop DKTH
t "11c: fleet stop exits 0" test "$RC" = 0
t "11c: ... and the hung claude pid is gone" waitfor 3 pid_gone "$PH"
t "11c: ... within the bound (under 15 s)" test "$SECS" -lt 15
t "11c: ... and the desk session is gone" desk_down DKTH

# ---- 11d: fleet park
t "11d: desktop lane DKTP launches" launch DKTP
PP=$(stub_pid DKTP)
RC=0; OUT=$("$FLEET" park DKTP --no-compact 2>&1) || RC=$?
echo "  park DKTP: rc=$RC [$(printf '%s' "$OUT" | tr '\n' ' ' | cut -c1-200)]"
t "11d: fleet park exits 0" test "$RC" = 0
t "11d: ... and the desk session =DKTP is gone" waitfor 5 desk_down DKTP
t "11d: ... and the claude pid is gone (it ignored the C-c)" waitfor 5 pid_gone "$PP"
t "11d: ... and the teardown is in fleet.log" flog_has "DKTP desktop teardown"
t "11d: ... and the row is parked" test "$(jq -r '.DKTP.status // empty' "$FLEET_STATE/roster.json")" = parked

# ---- 11e: fleet cleanup
t "11e: desktop lane DKTL launches (a live lane, left alone)" launch DKTL
t "11j: the launch marks its desk session with this fleet state" \
  test "$(dtm show-options -qv -t =DKTL: @fleet_state 2>/dev/null)" = "$FLEET_STATE"
dtm new-session -d -s DKTO "sleep 300"; dtm set-option -t =DKTO: @fleet_state "$FLEET_STATE"
dtm new-session -d -s DKTX "sleep 300"; dtm set-option -t =DKTX: @fleet_state "$T/another-fleet-state"
dtm new-session -d -s DKTU "sleep 300"
t "11e: (setup) an orphan desk session DKTO runs" desk_up DKTO
RC=0; OUT=$("$FLEET" cleanup 2>&1) || RC=$?
t "11e: cleanup dry run lists DKTO as a desk orphan" bash -c 'printf "%s" "$1" | grep -q "DESK-ORPHAN DKTO"' _ "$OUT"
t "11e: ... and not the live lane DKTL" bash -c '! printf "%s" "$1" | grep -q "DESK-ORPHAN DKTL"' _ "$OUT"
t "11e: ... and ends nothing" desk_up DKTO
mkdir -p "$FLEET_STATE/desktop/.lock"; printf '%s\n' "$$" > "$FLEET_STATE/desktop/.lock/pid"
RC=0; OUT=$("$FLEET" cleanup --apply 2>&1) || RC=$?
t "11e: cleanup --apply while a launch holds the lock leaves DKTO alone" desk_up DKTO
rm -f "$FLEET_STATE/desktop/.lock/pid"; rmdir "$FLEET_STATE/desktop/.lock"
RC=0; OUT=$("$FLEET" cleanup --apply 2>&1) || RC=$?
echo "  cleanup --apply: rc=$RC [$(printf '%s' "$OUT" | grep -i desk | tr '\n' ' ' | cut -c1-200)]"
t "11e: cleanup --apply ends the orphan desk session DKTO" waitfor 5 desk_down DKTO
t "11e: ... and leaves the live lane DKTL's session" desk_up DKTL
t "11j: cleanup --apply leaves another fleet state's session DKTX" desk_up DKTX
t "11j: ... and the unmarked session DKTU" desk_up DKTU

# ---- 11f: fleet tick
dtm new-session -d -s DKTT "sleep 300"; dtm set-option -t =DKTT: @fleet_state "$FLEET_STATE"
FLEET_TICK_READONLY=1 "$FLEET" tick >/dev/null 2>&1 || true
t "11f: FLEET_TICK_READONLY=1 tick leaves the orphan DKTT" desk_up DKTT
JS=$("$FLEET" tick --json 2>/dev/null) || true
t "11f: tick --json stdout is JSON" bash -c 'printf "%s" "$1" | jq -e . >/dev/null' _ "$JS"
t "11f: tick ends the orphan desk session DKTT" waitfor 5 desk_down DKTT
t "11f: ... and leaves the live lane DKTL's session" desk_up DKTL
t "11j: tick leaves another fleet state's session DKTX" desk_up DKTX
t "11j: ... and the unmarked session DKTU" desk_up DKTU
dtm kill-session -t =DKTX; dtm kill-session -t =DKTU  # the test's own desk socket, by name

# ---- 11g: a desk socket that is the fleet's own server is refused
SESS_BEFORE=$(ftm list-sessions -F '#{session_name}' 2>/dev/null | sort | paste -sd, -)
FLEET_DESK_TMUX_SOCKET=$FLEET_TMUX_SOCKET "$FLEET" tick >/dev/null 2>"$T/tick-g.err" || true
SESS_AFTER=$(ftm list-sessions -F '#{session_name}' 2>/dev/null | sort | paste -sd, -)
t "11g: tick with the desk socket set to the fleet's kills no fleet session" bash -c '[ -n "$1" ] && [ "$1" = "$2" ]' _ "$SESS_BEFORE" "$SESS_AFTER"
t "11g: ... and says it refused" grep -q "desk socket .* is the fleet's own" "$T/tick-g.err"

# ---- 11i: the one-desktop-lane check is free again once the live lane is stopped
stop DKTL
t "11i: fleet stop DKTL exits 0" test "$RC" = 0
CHK=$("$FLEET" desktop check 2>&1 || true)
t "11i: fleet desktop check: no live desktop lane" bash -c 'printf "%s" "$1" | grep -q "^OK desktop lanes none live"' _ "$CHK"
t "11i: fleet desktop check: the lock is free" bash -c 'printf "%s" "$1" | grep -q "^OK lock free"' _ "$CHK"
t "11i: no session is left on the desk socket" bash -c '[ -z "$(tmux -L "$1" list-sessions -F x 2>/dev/null)" ]' _ "$FLEET_DESK_TMUX_SOCKET"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
