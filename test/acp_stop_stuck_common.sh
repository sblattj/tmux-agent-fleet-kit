# Shared setup of the test_acp_stop_stuck*.sh files (issue #494): scratch state, a private tmux server, the stub
# agent, and the helpers each part uses. Sourced, never run on its own; the parts run side by side.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HOST=$HERE/../lib/fleet_acp_host.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetacpstop.XXXXXX")
export FLEET_TMUX_SOCKET=fleetacpstop-$$
export FLEET_TMUX_SESSION=acpstop
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_ACP_START_T=30
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent-stubborn"
mkdir -p "$FLEET_STATE"
. "$(dirname "$0")/reap_run_procs.sh"
BYSTANDER= PIDS=
cleanup() {
  local rc=$? p
  [ -z "$BYSTANDER" ] || kill "$BYSTANDER" 2>/dev/null
  # an agent whose host is gone names no path under $T: end this run's own pids, still the stub or the host
  for p in $PIDS; do case $(ps -p "$p" -o args= 2>/dev/null) in
    *acp-agent-stubborn*) kill -KILL -- "-$p" 2>/dev/null ;;  # it leads its group
    *fleet_acp_host.py*) kill -KILL "$p" 2>/dev/null ;;
  esac; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
A=$FLEET_STATE/acp
gone() { # pid: not running within 2 s (a zombie counts as gone)
  local i s; for i in 1 2 3 4 5 6 7 8 9 10; do
    s=$(ps -p "$1" -o stat= 2>/dev/null); case $s in ''|Z*) return 0 ;; esac; sleep 0.2; done; return 1
}
runs() { ! gone "$1"; }
lane() { # fleet args: bounded, so a wait without an end is a FAIL here and not a hung run
  python3 -c 'import subprocess, sys
try: sys.exit(subprocess.run(sys.argv[1:], timeout=60).returncode)
except subprocess.TimeoutExpired: print("TIMED OUT"); sys.exit(124)' "$FLEET" "$@" 2>&1
}
byself() { t "$1: the host ended by itself" grep -q ' stopped$' "$A/$2.host.log"; }
undate() { # name: the status record of a host from before #494
  jq 'del(.hostStart, .agentStart, .stopWait)' "$A/$1.status.json" > "$T/undate" && cp "$T/undate" "$A/$1.status.json"
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
lacks() { ! has "$1" "$2"; }
up() { # name stubborn-mode prompt-bytes [command]: launch, set HPID and APID, and wait until the prompt is on its way
  local name=$1 i
  export STUBBORN=$2 STUB_ACP_STORE=$T/store-$name; mkdir -p "$STUB_ACP_STORE"
  python3 -c 'import sys; print(sys.argv[2] + " " + "x" * int(sys.argv[1]))' "$3" "${4:-reply}" > "$T/$name.txt"
  "$FLEET" launch --cli claude --no-proof --dir "$T" --transport acp "$name" prompt "$T/$name.txt" > "$T/$name.out" 2>&1 \
    || { echo "FAIL launch $name: $(tail -2 "$T/$name.out")"; FAILS=$((FAILS+1)); return 1; }
  HPID=$(jq -r .hostPid "$A/$name.status.json"); APID=$(jq -r .agentPid "$A/$name.status.json")
  PIDS="$PIDS $HPID $APID"
  for i in $(seq 50); do [ "$(jq -r .prompts "$A/$name.status.json" 2>/dev/null)" = 1 ] && break; sleep 0.1; done
  case $2 in
    reads|late) # the agent reads its prompt and the turn ends: that is the event (lastStop is set)
      for i in $(seq 50); do [ "$(jq -r .lastStop "$A/$name.status.json" 2>/dev/null)" != null ] && break; sleep 0.1; done
      [ "$(jq -r .lastStop "$A/$name.status.json" 2>/dev/null)" != null ] || { echo "FAIL $name: the prompt's turn did not end"; FAILS=$((FAILS+1)); } ;;
    *) sleep 0.5 ;; # stuck, pause: the turn never ends, there is no event to wait for: the host's write is under way
  esac
}
ended() { t "$1: the host is gone" gone "$HPID"; t "$1: the agent is gone" gone "$APID"; }
