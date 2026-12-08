#!/usr/bin/env bash
# Issue #494: fleet park does not say OK while the lane's host or agent runs: when the lane is already marked parked, when
# the host died before it saved its agent's pid, and while the session is handed off to the native TUI. Scratch state, a
# private tmux server, stub agents. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HOST=$HERE/../lib/fleet_acp_host.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetacppark.XXXXXX")
export FLEET_TMUX_SOCKET=fleetacppark-$$
export FLEET_TMUX_SESSION=acppark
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
  sleep 0.5
}
ended() { t "$1: the host is gone" gone "$HPID"; t "$1: the agent is gone" gone "$APID"; }

export FLEET_ACP_STOP_WAIT=1 FLEET_STOP_WAIT=1 FLEET_SIDE_WATCH_SPAWN=0
row() { jq -r --arg n "$1" '.[$n].status' "$FLEET_STATE/roster.json"; }
mark() { jq --arg n "$1" --arg s "$2" '.[$n].status = $s' "$FLEET_STATE/roster.json" > "$T/row" && cp "$T/row" "$FLEET_STATE/roster.json"; }

# ---- (1) already marked parked
up a1 reads 10; mark a1 parked
out=$(lane park a1 --no-compact); rc=$?
t "marked parked, host and agent run: exit 0" [ "$rc" = 0 ]; t "marked parked, host and agent run: says they were ended" has "$out" "OK a1 already parked (its host or agent still ran and was ended)"
ended "marked parked"
out=$(lane park a1 --no-compact); rc=$?
t "control, marked parked and nothing runs: the same OK as before" [ "$rc:$out" = "0:OK a1 already parked" ]
up a2 late 10; mark a2 parked; undate a2; kill -KILL "$HPID"; gone "$HPID"
out=$(lane park a2 --no-compact); rc=$?
t "marked parked, agent can't be confirmed: not OK" [ "$rc" != 0 ]; t "marked parked, agent can't be confirmed: names it" has "$out" "can't confirm that agent pid $APID"
t "marked parked, agent can't be confirmed: it was left alone" runs "$APID"
kill -KILL -- "-$APID"; gone "$APID"
out=$(lane park a2 --no-compact); t "marked parked, once that agent is gone: OK" [ "$out" = "OK a2 already parked" ]

# ---- (2) the host dies before it saved its agent's pid. The fake ps hangs the host's second look at the processes, the one
# for its agent's start, so that the KILL lands in that gap
REALPS=$(command -v ps); export REALPS PS_COUNT=$T/pscount
mkdir -p "$T/bin"; cat > "$T/bin/ps" <<'X'
#!/usr/bin/env bash
case $("$REALPS" -o args= -p "$PPID") in *fleet_acp_host.py*serve*)
  echo x >> "$PS_COUNT"; if [ "$(wc -l < "$PS_COUNT")" -ge 2 ]; then : > "$PS_COUNT.hung"; exec sleep 8; fi ;;
esac
exec "$REALPS" "$@"
X
chmod +x "$T/bin/ps"
lost() { # name: a lane whose reopen lost its host in that gap; sets APID to the agent it left
  local i L
  up "$1" late 10; lane park "$1" --no-compact > /dev/null; gone "$HPID"; gone "$APID"
  rm -f "$PS_COUNT" "$PS_COUNT.hung"
  PATH=$T/bin:$PATH "$FLEET" reopen "$1" --no-proof > "$T/$1.re" 2>&1 & L=$!
  for i in $(seq 200); do [ -e "$PS_COUNT.hung" ] && break; sleep 0.1; done
  HPID=$(jq -r .hostPid "$A/$1.status.json"); APID=$(pgrep -P "$HPID" -f acp-agent-stubborn); PIDS="$PIDS $HPID $APID"
  t "$1: the agent runs and its pid is not saved" [ "$(jq -r .agentPid "$A/$1.status.json"):${APID:+runs}" = null:runs ]
  kill -KILL "$HPID"
  for i in $(seq 20); do case $(ps -p "$HPID" -o stat= 2>/dev/null) in ''|Z*) break ;; esac; sleep 0.1; done
  jq '.state = "failed"' "$A/$1.status.json" > "$T/st" && cp "$T/st" "$A/$1.status.json"  # so the reopen gives up now, not after 30 s
  wait "$L"; t "$1: control, the agent outlived its host" runs "$APID"
}
lost b1
out=$(lane park b1 --no-compact); rc=$?
t "agent's pid never saved, failed reopen: exit 0" [ "$rc" = 0 ]; t "agent's pid never saved, failed reopen: says it was ended" has "$out" "still ran and was ended"
t "agent's pid never saved, failed reopen: the agent is gone" gone "$APID"
lost b2; mark b2 live
out=$(lane park b2 --no-compact); rc=$?
t "agent's pid never saved, row live: OK" [ "$rc:$(row b2)" = 0:parked ]; t "agent's pid never saved, row live: the agent is gone" gone "$APID"
# a holder that leads no group can't be told apart from a process the agent left behind
up b3 reads 10; lane park b3 --no-compact > /dev/null; mark b3 live
rm -f "$A/b3.status.json"
python3 -c 'import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT); fcntl.flock(fd, fcntl.LOCK_SH); print("up", flush=True); time.sleep(300)' "$A/b3.agent" > "$T/b3.up" & BYSTANDER=$!
for i in $(seq 50); do [ -s "$T/b3.up" ] && break; sleep 0.1; done
out=$(lane park b3 --no-compact); rc=$?
t "unclear holder of the agent's lock: not OK" [ "$rc:$(row b3)" = 1:live ]; t "unclear holder: names its pid" has "$out" "can't confirm that pid $BYSTANDER"
t "unclear holder: it was left alone" runs "$BYSTANDER"
kill "$BYSTANDER"; wait "$BYSTANDER" 2>/dev/null; BYSTANDER=
out=$(lane park b3 --no-compact); t "unclear holder, once it is gone: OK" has "$out" "OK parked b3"

# ---- (3) handed off to the native TUI
export FLEET_CLAUDE_BIN=$HERE/stubs/acp-tui FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent" STUB_ACP_STORE=$T/store-h1
mkdir -p "$STUB_ACP_STORE"; printf 'remember N-1\n' > "$T/h1.txt"; : > "$T/in.txt"
state() { jq -r .state "$A/h1.handoff.json" 2>/dev/null; }
until_state() { local i; for i in $(seq 150); do [ "$(state)" = "$1" ] && return 0; sleep 0.2; done; return 1; }
"$FLEET" launch --no-proof --cli claude --dir "$T" --transport acp h1 prompt "$T/h1.txt" > "$T/h1.out" 2>&1
for i in $(seq 50); do jq -e '.turn == "idle" and .prompts == 1' "$A/h1.status.json" >/dev/null 2>&1 && break; sleep 0.1; done
STUB_TUI_INPUT=$T/in.txt "$FLEET" acp handoff h1 --stop --no-proof > "$T/h1.handoff" 2>&1
t "handoff: control, the TUI has the session" [ "$(state)" = tui ]
sleep 300 & BYSTANDER=$!
python3 "$HERE/../lib/fleet_side.py" start --parent h1 --host codex --pid "$BYSTANDER" > /dev/null
TUI=$(jq -r .pid "$A/h1.handoff.json")
out=$(lane park h1 --no-compact); rc=$?
t "handed off: not OK" [ "$rc:$(row h1)" = 1:live ]; t "handed off: says why" has "$out" "handed off to the native TUI"
out=$(lane park h1 --no-compact --force); rc=$?
t "handed off, --force: not OK either" [ "$rc:$(row h1)" = 1:live ]
t "handed off: the TUI was left alone" runs "$TUI"; t "handed off: the lane's side run was left alone" runs "$BYSTANDER"
out=$(lane stop h1); rc=$?
t "handed off, stop: not OK, says why" bash -c '[ "$1" = 1 ] && printf %s "$2" | grep -qF "handed off to the native TUI"' _ "$rc" "$out"
kill "$BYSTANDER"; wait "$BYSTANDER" 2>/dev/null; BYSTANDER=
printf 'exit\n' >> "$T/in.txt"
t "handed off: the host comes back after the TUI" until_state "done"
HPID=$(jq -r .hostPid "$A/h1.status.json"); APID=$(jq -r .agentPid "$A/h1.status.json")
t "after the handoff: control, the host runs" runs "$HPID"
out=$(lane park h1 --no-compact); t "after the handoff: park says OK" has "$out" "OK parked h1"; ended "after the handoff"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
