#!/usr/bin/env bash
# Issue #167: the launch liveness check (a `claude ... -n NAME` in argv, or a live pid's sessions/<pid>.json named
# NAME) matched any process on the machine. Now:
#   * `-n NAME` must be two whole argv elements after the claude CLI element, so a lane whose prompt only mentions
#     "claude -n OUTBOX" does not hold OUTBOX;
#   * a holder is skipped when it provably belongs to another fleet: its FLEET_STATE env, or an ancestor lane
#     wrapper <state>/launch/<lane>.sh under another state dir. A holder we can't attribute still counts.
# Two private tmux servers, scratch state dirs (A = the caller, B = "another fleet", like a parallel test run),
# a scratch Claude home, stub CLIs. Never touches a live fleet. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetlc.XXXXXX")
export FLEET_TMUX_SOCKET=fleetlc-$$
export FLEET_TMUX_SESSION=lcsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_PROOF_TIMEOUT=1  # every "already live" verdict comes before the pane exists; the proof wait after it is dead time
B=$T/other; BSOCK=fleetlcb-$$
mkdir -p "$FLEET_STATE/launch" "$B/launch" "$T/xdg/fleet" "$FLEET_CLAUDE_HOME/sessions" "$T/bin"
LOOSE=()
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  local p; for p in ${LOOSE[@]+"${LOOSE[@]}"}; do kill "$p" 2>/dev/null; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" "$BSOCK" "fleetlcx-$$" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
held() { printf '%s' "$1" | grep -q "^FAIL .*already live (pid "; }
launchA() { "$FLEET" launch --cli claude --dir "$T" "$1" prompt "$T/prompt.txt" 2>&1; }
waitp() { local i; for i in $(seq 1 25); do pgrep -f -- "$1" >/dev/null && return 0; sleep 0.2; done; return 1; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
# a stand-in CLI whose argv reads `.../claude ...`; it stays alive until killed
printf '#!/usr/bin/env bash\nsleep 300 & wait\n' > "$T/bin/claude"; chmod +x "$T/bin/claude"
# issue #216: the wrapper exports FLEET_STATE as fleet launch's does (bin/fleet). Without it the stub inherited this
# test's FLEET_STATE (fleet A), and where the holder's env is readable (a Homebrew bash first on PATH) the env check
# rightly attributed it to fleet A. ENV=unset drops FLEET_STATE instead, so only the wrapper ancestry can decide.
wrap() { # STATE LANE NAME [unset] : a lane wrapper <STATE>/launch/<LANE>.sh running `claude -n NAME` under it
  local envline="export FLEET_STATE='$1'"; [ "${4:-}" = unset ] && envline="unset FLEET_STATE"
  printf '#!/usr/bin/env bash\n%s\n"%s" --dangerously-skip-permissions -n "%s" --stub\n' "$envline" "$T/bin/claude" "$3" \
    > "$1/launch/$2.sh"
  bash "$1/launch/$2.sh" >/dev/null 2>&1 & disown
  waitp "claude --dangerously-skip-permissions -n $3 --stub"
}

# ---- (1) the issue's failure case: fleet B (another FLEET_STATE, its own tmux server) runs the stub as OUTBOX
FLEET_STATE=$B FLEET_TMUX_SOCKET=$BSOCK FLEET_TMUX_SESSION=bsess \
  "$FLEET" launch --no-proof --cli claude --dir "$T" OUTBOX prompt "$T/prompt.txt" >/dev/null 2>&1
t "setup: fleet B's stub claude -n OUTBOX is live" waitp "stubs/claude .*-n OUTBOX "
out=$(launchA OUTBOX)
t "#167: fleet B's OUTBOX does not refuse OUTBOX in fleet A" hasnt "$out" "already live" || printf '    launcher said: %s\n' "$out"
# a caller on the default state dir (scratch XDG_STATE_HOME), on its own scratch socket
out=$(env -u FLEET_STATE XDG_STATE_HOME="$T/xdg" FLEET_TMUX_SOCKET=fleetlcx-$$ "$FLEET" launch --cli claude --dir "$T" OUTBOX prompt "$T/prompt.txt" 2>&1)
tmux -L "fleetlcx-$$" kill-server >/dev/null 2>&1
t "#167: fleet B's OUTBOX does not refuse OUTBOX on the default state dir" hasnt "$out" "already live" \
  || printf '    launcher said: %s\n' "$out"

# ---- (2) ROUTE's repro: a lane whose prompt (one argv element) mentions "claude -n LCPROMPT" does not hold LCPROMPT
# orphaned (ppid 1): run from inside any lane, a plain child would sit under that lane's wrapper and be attributed to it
( "$T/bin/claude" --dangerously-skip-permissions -n LCTALKER "start the desk with: claude -n LCPROMPT --x" >/dev/null 2>&1 & )
waitp "claude -n LCPROMPT --x" >/dev/null
out=$(launchA LCPROMPT)
t "#167: a prompt that mentions 'claude -n LCPROMPT' does not refuse LCPROMPT" hasnt "$out" "already live" \
  || printf '    launcher said: %s\n' "$out"
out=$(launchA LCTALKER)
t "control: that lane's own -n LCTALKER still refuses LCTALKER (unattributable holder counts)" held "$out" \
  || printf '    launcher said: %s\n' "$out"

# ---- (3) controls by wrapper: same state refuses, another state does not
wrap "$FLEET_STATE" LCSAMEW LCSAME
out=$(launchA LCSAME)
t "control: claude -n LCSAME under this fleet's lane wrapper refuses" held "$out" || printf '    launcher said: %s\n' "$out"
wrap "$B" LCOTHERW LCOTHER
out=$(launchA LCOTHER)
t "#167: claude -n LCOTHER under another fleet's lane wrapper does not refuse" hasnt "$out" "already live" \
  || printf '    launcher said: %s\n' "$out"
# the same two with no FLEET_STATE in the holder's env: the ancestor wrapper's state dir decides
wrap "$FLEET_STATE" LCSAMENW LCSAMEN unset
out=$(launchA LCSAMEN)
t "control: no FLEET_STATE env, under this fleet's wrapper, refuses" held "$out" || printf '    launcher said: %s\n' "$out"
wrap "$B" LCOTHERNW LCOTHERN unset
out=$(launchA LCOTHERN)
t "#167: no FLEET_STATE env, under another fleet's wrapper, does not refuse" hasnt "$out" "already live" \
  || printf '    launcher said: %s\n' "$out"

# ---- (4) the session-file check (issue #5) is scoped the same way
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nsleep 300\n' "$B" > "$B/launch/LCSESSW.sh"; bash "$B/launch/LCSESSW.sh" & disown
waitp "$B/launch/LCSESSW.sh"; SO=$(pgrep -f -- "$B/launch/LCSESSW.sh" | head -1); SO=$(pgrep -P "$SO" | head -1)
printf '{"pid":%s,"sessionId":"x","name":"LCSESS"}\n' "$SO" > "$FLEET_CLAUDE_HOME/sessions/$SO.json"
out=$(launchA LCSESS)
t "#167: a session file held by a pid under another fleet's wrapper does not refuse" hasnt "$out" "already live" \
  || printf '    launcher said: %s\n' "$out"
( sleep 300 >/dev/null 2>&1 & echo $! > "$T/ss.pid" ); SS=$(cat "$T/ss.pid"); LOOSE+=("$SS")  # orphaned, as above
printf '{"pid":%s,"sessionId":"y","name":"LCSESS2"}\n' "$SS" > "$FLEET_CLAUDE_HOME/sessions/$SS.json"
out=$(launchA LCSESS2)
t "control: a session file held by an unattributable live pid refuses" held "$out" || printf '    launcher said: %s\n' "$out"

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
