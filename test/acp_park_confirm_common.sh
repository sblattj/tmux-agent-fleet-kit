# Shared setup of the test_acp_park_confirm*.sh files (issue #494, #479): scratch state, a private tmux server, stub
# agents, and the helpers each part uses. Sourced, never run on its own; the parts run side by side.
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
    *acp-agent-stubborn*|*/agent-tool*) kill -KILL -- "-$p" 2>/dev/null ;;  # it leads its group
    *fleet_acp_host.py*) kill -KILL "$p" 2>/dev/null ;;
  esac; done
  for p in ${TOOLPIDS:-}; do case $(ps -p "$p" -o args= 2>/dev/null) in *"$T/store-"*) kill -KILL "$p" 2>/dev/null ;; esac; done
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
  case $2 in
    reads|late) # the agent reads its prompt and the turn ends: that is the event (lastStop is set)
      for i in $(seq 50); do [ "$(jq -r .lastStop "$A/$name.status.json" 2>/dev/null)" != null ] && break; sleep 0.1; done
      [ "$(jq -r .lastStop "$A/$name.status.json" 2>/dev/null)" != null ] || { echo "FAIL $name: the prompt's turn did not end"; FAILS=$((FAILS+1)); } ;;
    *) sleep 0.5 ;; # stuck, pause: the turn never ends, there is no event to wait for: the host's write is under way
  esac
}
ended() { t "$1: the host is gone" gone "$HPID"; t "$1: the agent is gone" gone "$APID"; }

export FLEET_ACP_STOP_WAIT=1 FLEET_STOP_WAIT=1 FLEET_SIDE_WATCH_SPAWN=0
export FLEET_ACP_TERM_GRACE=0.5 # the late stub ignores TERM: no assertion here depends on how long the host waits for it (issue #611)
row() { jq -r --arg n "$1" '.[$n].status' "$FLEET_STATE/roster.json"; }
mark() { jq --arg n "$1" --arg s "$2" '.[$n].status = $s' "$FLEET_STATE/roster.json" > "$T/row" && cp "$T/row" "$FLEET_STATE/roster.json"; }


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

# ---- (2b) issue #479: a command the agent runs in its own process group and that ignores TERM, which ending the agent's
# group doesn't reach. tool.pid is that command; "side" mode also starts one that is registered as a side run
cat > "$T/agent-tool" <<'X'
#!/usr/bin/env python3
import os, subprocess, sys
TOOL = "import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(300)"
store = os.environ["STUB_ACP_STORE"]
for name in ["tool"] + (["side"] if os.environ.get("TOOLS") == "side" else []):
    subprocess.Popen([sys.executable, "-c", TOOL, os.path.join(store, name + ".pid")], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
# a script in its own group: its next step starts 1 s after "go". orphan: through a subshell that exits at once, so the
# step's parent is gone before any look; early: the same at once, before the park
STEPS = {"steps": 'while [ ! -e "$2/go" ]; do sleep 0.1; done; sleep 1; "$0" -c "$1" "$2/step.pid"; :',
         "orphan": 'while [ ! -e "$2/go" ]; do sleep 0.1; done; sleep 1; ( "$0" -c "$1" "$2/step.pid" & ); sleep 300',
         "early": '( "$0" -c "$1" "$2/step.pid" & ); sleep 300'}
if os.environ.get("TOOLS") in STEPS:
    subprocess.Popen(["bash", "-c", STEPS[os.environ["TOOLS"]], sys.executable, TOOL, store], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
if os.environ.get("TOOLS") == "sidekid":  # L leads its own group and starts K in it; K (registered as a kept side run by the
    # test) double-forks a step after "go", so that step's parent is gone and its group is L's
    kid = os.path.join(store, "kid.sh")
    open(kid, "w").write('echo $$ > "$3/side.t"; mv "$3/side.t" "$3/side.pid"; while [ ! -e "$3/go" ]; do sleep 0.1; done; sleep 1\n'
                         '( "$1" -c "$2" "$3/step.pid" & ); exec sleep 300\n')
    subprocess.Popen(["bash", "-c", 'bash "$3" "$0" "$1" "$2" & exec sleep 300', sys.executable, TOOL, store, kid],
                     start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
if os.environ.get("TOOLS") == "park":  # a park that this lane starts itself, in its own process group
    env = {k: v for k, v in os.environ.items() if k not in ("FLEET_ROLE", "FLEET_NAME")}
    subprocess.Popen(["bash", "-c", 'while [ ! -e "$1/go" ]; do sleep 0.1; done; "$0" park "$2" --no-compact > "$1/self.out" 2>&1',
                      os.environ["PARK_FLEET"], store, os.environ["PARK_NAME"]], env=env, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
sys.argv = [os.environ["STUB_AGENT"]]
exec(compile(open(sys.argv[0]).read(), sys.argv[0], "exec"), dict(globals(), __file__=sys.argv[0]))
X
OLD_AGENT=$FLEET_ACP_AGENT_CMD; export STUB_AGENT=$HERE/stubs/acp-agent-stubborn
TOOL_AGENT="python3 $T/agent-tool"
TOOLPIDS=
pidof() { local i; for i in $(seq 100); do [ -s "$STUB_ACP_STORE/$1.pid" ] && break; sleep 0.1; done; cat "$STUB_ACP_STORE/$1.pid"; }
tup() { up "$1" "${2:-reads}" 10; TOOL=$(pidof tool); TOOLPIDS="$TOOLPIDS $TOOL"; t "$1: control, the agent's command runs" runs "${TOOL:-0}"; }
