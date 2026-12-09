# Shared setup for test_opencode_late_session*.sh (not a test itself: run_all.py only runs test_*.sh).
# Sourced by every part: private tmux server, temp state, the stub opencode, helpers, the cleanup trap.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${OCL_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/ocltest.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=ocltest-$$ FLEET_TMUX_SESSION=ocl FLEET_STATE=$T/state FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_PROOF_TIMEOUT=3 FLEET_STOP_WAIT=1 FLEET_PARK_CC_GAP=0.1 FLEET_PARK_WAIT=5
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN
W=$T/work
mkdir -p "$FLEET_STATE" "$W" "$T/bin" "$FLEET_CLAUDE_HOME/projects" "$CODEX_HOME" "$KIRO_HOME"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexport OC_STUB_KNOWN="$(cat %q 2>/dev/null)"\nexec python3 %q "$@"\n' \
  "$FLEET_STATE" "$T/known" "$HERE/stubs/opencode-server" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
R=$FLEET_STATE/roster.json
row() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
stub() { printf '%s\n' "$1" > "$FLEET_STATE/oc-stub.json"; }
launch() { printf '%s\n' "$2" > "$T/$1.txt"; out=$("$FLEET" launch --cli opencode --dir "$W" "$1" prompt "$T/$1.txt" 2>&1); rc=$?; }
made() { # name: wait until the lane's server lists the session it made
  local i p; p=$(row "$1" port)
  for i in $(seq 1 60); do curl -s --max-time 2 "http://127.0.0.1:$p/session" | grep -q "ses_MINE$p" && return 0; sleep 0.5; done
  return 1
}
