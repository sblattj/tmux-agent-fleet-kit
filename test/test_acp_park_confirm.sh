#!/usr/bin/env bash
# Issue #494: fleet park does not say OK while the lane's host or agent runs: when the lane is already marked parked, when
# the host died before it saved its agent's pid, after a reopen that came in between, and while the session is handed off to
# the native TUI, also when that handoff is just starting or its record is damaged or gone. Scratch state, a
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
OLD_AGENT=$FLEET_ACP_AGENT_CMD; export FLEET_ACP_AGENT_CMD="python3 $T/agent-tool" STUB_AGENT=$HERE/stubs/acp-agent-stubborn
TOOLPIDS=
pidof() { local i; for i in $(seq 100); do [ -s "$STUB_ACP_STORE/$1.pid" ] && break; sleep 0.1; done; cat "$STUB_ACP_STORE/$1.pid"; }
tup() { up "$1" "${2:-reads}" 10; TOOL=$(pidof tool); TOOLPIDS="$TOOLPIDS $TOOL"; t "$1: control, the agent's command runs" runs "${TOOL:-0}"; }
tup d1; out=$(lane park d1 --no-compact); rc=$?
t "command in its own group: park says OK" [ "$rc:$(row d1)" = 0:parked ]; ended "command in its own group"
t "command in its own group: it is gone" gone "$TOOL"
tup d2; mark d2 parked; out=$(lane park d2 --no-compact)
t "the same, already marked parked: says it was ended" has "$out" "still ran and was ended"; t "the same, already marked parked: it is gone" gone "$TOOL"
tup d3 late; kill -KILL "$HPID"; gone "$HPID"; t "host dead: control, the agent outlived it" runs "$APID"
out=$(lane park d3 --no-compact); rc=$?
t "host dead: park says OK" [ "$rc:$(row d3)" = 0:parked ]; ended "host dead"; t "host dead: the command is gone" gone "$TOOL"
# --keep-sides keeps a side run that is the agent's own child, for park and for stop, and nothing else of the lane
for verb in park marked stop; do
  export TOOLS=side; tup "k$verb"; unset TOOLS; SIDE=$(pidof side); TOOLPIDS="$TOOLPIDS $SIDE"
  python3 "$HERE/../lib/fleet_side.py" start --parent "k$verb" --host codex --pid "$SIDE" > /dev/null
  [ "$verb" != marked ] || mark kmarked parked  # the side run's row still says running then
  if [ "$verb" = stop ]; then out=$(lane stop kstop --keep-sides); else out=$(lane park "k$verb" --no-compact --keep-sides); fi
  t "$verb --keep-sides: says OK" has "$out" "OK "; t "$verb --keep-sides: the side run still runs" runs "$SIDE"
  t "$verb --keep-sides: the other command is gone" gone "$TOOL"
done
# a script that starts its next step while park waits for the host: that step is ended too. With --keep-sides it stays when it
# was registered as a side run meanwhile, and the rest of the lane is ended
for verb in step sidestep; do
  export TOOLS=steps; FLEET_ACP_STOP_WAIT=4 tup "n$verb" late; unset TOOLS; rm -f "$STUB_ACP_STORE/step.pid"
  flag=; [ "$verb" = step ] || flag=--keep-sides
  : > "$STUB_ACP_STORE/go"; FLEET_ACP_STOP_WAIT=4 lane park "n$verb" --no-compact $flag > "$T/steps.out" & PARK=$!
  STEP=$(pidof step); TOOLPIDS="$TOOLPIDS $STEP"
  t "$verb: control, it started while park was at work" [ -n "$STEP" -a "$(row "n$verb")" = live ]
  [ "$verb" = step ] || python3 "$HERE/../lib/fleet_side.py" start --parent "n$verb" --host codex --pid "$STEP" > /dev/null
  wait "$PARK"; rc=$?
  t "$verb: park says OK" [ "$rc:$(row "n$verb")" = 0:parked ] || cat "$T/steps.out"
  t "$verb: the other command is gone" gone "$TOOL"
  if [ "$verb" = step ]; then t "step: it is gone" gone "${STEP:-0}"; else t "sidestep: the side run still runs" runs "${STEP:-0}"; fi
done
# a step whose parent exited (a double fork) keeps the group of the script that started it: park ends it, whether it was
# started while park was at work or before. A process of the test's own group, outside the lane, stays
orphaned() { # pid: runs, and its parent (1, or a subreaper on Linux) is not of its group
  local pp; pp=$(ps -p "$1" -o ppid= | tr -d ' ')
  [ -n "$pp" ] && [ "$(ps -p "$pp" -o pgid= | tr -d ' ')" != "$(ps -p "$1" -o pgid= | tr -d ' ')" ]
}
sleep 300 & OUTSIDE=$!
for how in orphan early; do
  export TOOLS=$how; FLEET_ACP_STOP_WAIT=4 tup "o$how" late; unset TOOLS
  if [ "$how" = early ]; then STEP=$(pidof step); else rm -f "$STUB_ACP_STORE/step.pid"; fi
  : > "$STUB_ACP_STORE/go"; FLEET_ACP_STOP_WAIT=4 lane park "o$how" --no-compact > "$T/steps.out" & PARK=$!
  [ "$how" = early ] || STEP=$(pidof step); TOOLPIDS="$TOOLPIDS $STEP"
  t "$how: control, the step runs without a parent in the lane" orphaned "${STEP:-0}"
  wait "$PARK"; rc=$?
  t "$how: park says OK" [ "$rc:$(row "o$how")" = 0:parked ] || cat "$T/steps.out"
  t "$how: the step is gone" gone "${STEP:-0}"
  t "$how: the other command is gone" gone "$TOOL"
  t "$how: a process outside the lane still runs" runs "$OUTSIDE"
done
kill "$OUTSIDE" 2>/dev/null; wait "$OUTSIDE" 2>/dev/null
# --keep-sides: a kept side run in the group another lane process leads double-forks a step. That step is the side run's,
# not found by its parent any more, and stays with it; the rest of the lane is ended
export TOOLS=sidekid; FLEET_ACP_STOP_WAIT=4 tup xsidekid late; unset TOOLS
SIDE=$(pidof side); TOOLPIDS="$TOOLPIDS $SIDE"
t "kept side run's step: control, the side run is in a group it does not lead" [ -n "$SIDE" -a "$(ps -p "${SIDE:-0}" -o pgid= | tr -d ' ')" != "$SIDE" ]
python3 "$HERE/../lib/fleet_side.py" start --parent xsidekid --host codex --pid "$SIDE" > /dev/null
: > "$STUB_ACP_STORE/go"; FLEET_ACP_STOP_WAIT=4 lane park xsidekid --no-compact --keep-sides > "$T/steps.out" & PARK=$!
STEP=$(pidof step); TOOLPIDS="$TOOLPIDS $STEP"
t "kept side run's step: control, it runs without a parent, in the side run's group" orphaned "${STEP:-0}"
wait "$PARK"; rc=$?
t "kept side run's step: park says OK" [ "$rc:$(row xsidekid)" = 0:parked ] || cat "$T/steps.out"
t "kept side run's step: the side run still runs" runs "${SIDE:-0}"
t "kept side run's step: so does its step" runs "${STEP:-0}"
t "kept side run's step: the other command is gone" gone "$TOOL"
for p in $SIDE $STEP; do kill -KILL "$p" 2>/dev/null; done
# a park the lane starts itself ends the lane and not itself
export TOOLS=park PARK_FLEET=$FLEET PARK_NAME=e1; tup e1; unset TOOLS; : > "$STUB_ACP_STORE/go"
for i in $(seq 300); do [ "$(row e1)" = parked ] && break; sleep 0.1; done
t "a park inside the lane finishes" [ "$(row e1)" = parked ]; ended "a park inside the lane"; t "a park inside the lane: the command is gone" gone "$TOOL"
# a command that can't be ended (the fake os.kill leaves it alone): no OK, and the next park looks at it again
tup g1; mkdir -p "$T/site"; cat > "$T/site/sitecustomize.py" <<X
import os
real = os.kill
os.kill = lambda p, s: None if p == $TOOL and s else real(p, s)
X
out=$(PYTHONPATH=$T/site lane park g1 --no-compact); rc=$?
t "command that can't be ended: not OK, names it" [ "$rc:$(row g1):$(printf '%s' "$out" | grep -c "still runs: pid.* $TOOL")" = 1:live:1 ]
t "command that can't be ended: control, it runs" runs "$TOOL"
out=$(lane park g1 --no-compact); rc=$?
t "the next park: OK" [ "$rc:$(row g1)" = 0:parked ]; t "the next park: the command is gone" gone "$TOOL"
export FLEET_ACP_AGENT_CMD=$OLD_AGENT

# ---- (3) a reopen replaces the files that lead to the last start's agent, so it ends that agent first
again() { # label: reopen the lane in $L, whose old agent is $APID, then park it
  local old=$APID
  out=$(lane reopen "$L" --no-proof); rc=$?
  HPID=$(jq -r .hostPid "$A/$L.status.json"); APID=$(jq -r .agentPid "$A/$L.status.json"); PIDS="$PIDS $HPID $APID"
  t "$1: the reopen works" [ "$rc" = 0 ]; t "$1: control, another agent runs now" bash -c '[ "$1" != "$2" ] && kill -0 "$1"' _ "$APID" "$old"
  t "$1: the old agent is gone" gone "$old"
  out=$(lane park "$L" --no-compact); t "$1: park says OK" has "$out" "OK parked $L"; ended "$1"
}
L=c1; up c1 late 10; kill -KILL "$HPID"; gone "$HPID"
t "reopen after a killed host: control, the agent outlived it" runs "$APID"
again "reopen after a killed host"
L=c2; lost c2; again "reopen after a host that never saved its agent's pid"
up c3 late 10; undate c3; kill -KILL "$HPID"; gone "$HPID"
out=$(lane reopen c3 --no-proof); rc=$?
t "reopen, agent can't be confirmed: refused" [ "$rc" != 0 ]; t "reopen, agent can't be confirmed: names it" has "$out" "can't confirm that agent pid $APID"
t "reopen, agent can't be confirmed: it was left alone" runs "$APID"
out=$(lane park c3 --no-compact); rc=$?
t "reopen, agent can't be confirmed: park still knows it" bash -c '[ "$1" != 0 ] && printf %s "$2" | grep -qF "agent pid $3"' _ "$rc" "$out" "$APID"
kill -KILL -- "-$APID"; gone "$APID"
APID=none; L=c3; again "reopen, once that agent is gone"
# issue #479: what the old agent runs in its own process group goes with it, the lane's side run stays
export FLEET_ACP_AGENT_CMD="python3 $T/agent-tool" TOOLS=side; tup c4 late; unset TOOLS; SIDE=$(pidof side); TOOLPIDS="$TOOLPIDS $SIDE"
python3 "$HERE/../lib/fleet_side.py" start --parent c4 --host codex --pid "$SIDE" > /dev/null
kill -KILL "$HPID"; gone "$HPID"; t "reopen with a command left: control, the agent outlived the host" runs "$APID"
OLDTOOL=$TOOL OLDAGENT=$APID; rm -f "$STUB_ACP_STORE/tool.pid"
out=$(lane reopen c4 --no-proof); rc=$?
HPID=$(jq -r .hostPid "$A/c4.status.json"); APID=$(jq -r .agentPid "$A/c4.status.json"); PIDS="$PIDS $HPID $APID"
TOOL=$(pidof tool); TOOLPIDS="$TOOLPIDS $TOOL"
t "reopen with a command left: it works" [ "$rc:$(row c4)" = 0:live ]; t "reopen with a command left: the old agent is gone" gone "$OLDAGENT"
t "reopen with a command left: that command is gone" gone "$OLDTOOL"; t "reopen with a command left: the side run still runs" runs "$SIDE"
t "reopen with a command left: control, the new agent's command runs" runs "${TOOL:-0}"
out=$(lane park c4 --no-compact --keep-sides); t "reopen with a command left: park says OK" has "$out" "OK parked c4"
ended "reopen with a command left"; t "reopen with a command left: the new command is gone" gone "${TOOL:-0}"
export FLEET_ACP_AGENT_CMD=$OLD_AGENT

# a copied state directory: its record names the original's host and agent, which are not the copy's to end
up d1 late 10; cp -R "$FLEET_STATE" "$T/copy" 2>/dev/null; rm -f "$T"/copy/acp/*.sock
OWN=$FLEET_STATE; REAL=$(cd "$OWN" && pwd -P); SOCK=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$A/d1.sock")
both() { runs "$HPID" && runs "$APID"; }
out=$(FLEET_STATE=$T/copy lane reopen d1 --no-proof); rc=$?
PIDS="$PIDS $(jq -r '.hostPid, .agentPid' "$T/copy/acp/d1.status.json" | tr '\n' ' ')"
t "reopen in a copied state: refused, names the original" bash -c '[ "$1" != 0 ] && printf %s "$2" | grep -qF "lane d1 of $3"' _ "$rc" "$out" "$REAL"
t "reopen in a copied state: the original's host and agent run on" both
ln -s "$SOCK" "$T/copy/acp/d1.sock"  # what a copy has when the path is too long for a socket
out=$(FLEET_STATE=$T/copy lane park d1 --no-compact); rc=$?
t "park in a copied state, linked socket: not OK" [ "$rc" != 0 ]
t "park in a copied state, linked socket: the original's host and agent run on" both
out=$(lane park d1 --no-compact); t "copied state: the original still parks" has "$out" "OK parked d1"; ended "copied state, the original"
rm -f "$T/copy/acp/d1.sock"; export FLEET_STATE=$T/copy; A=$T/copy/acp; L=d1; again "copied state, once the original is gone"
export FLEET_STATE=$OWN; A=$OWN/acp

# a live host whose launch link is gone or leads elsewhere now: the state directory itself never moved
mkdir -p "$T/other"
for how in removed re-pointed; do for verb in park stop; do
  ln -s "$OWN" "$T/link"; export FLEET_STATE=$T/link; up "l-$how-$verb" late 10; export FLEET_STATE=$OWN
  rm -f "$T/link"; [ "$how" = removed ] || ln -s "$T/other" "$T/link"
  if [ "$verb" = park ]; then out=$(lane park "l-$how-$verb" --no-compact); else out=$(lane stop "l-$how-$verb"); fi; rc=$?
  t "launch link $how: $verb is OK" [ "$rc" = 0 ]; ended "launch link $how, $verb"
  rm -f "$T/link"
done; done

# a state directory that was moved while its lane runs: refused, and the message has the way out
export FLEET_STATE=$T/old; A=$T/old/acp; mkdir -p "$FLEET_STATE"; up m1 late 10
mv "$T/old" "$T/new"; export FLEET_STATE=$T/new; A=$T/new/acp
out=$(lane park m1 --no-compact); rc=$?
t "moved state: park is not OK" [ "$rc" != 0 ]
t "moved state: says what helps" has "$out" "put a symlink to the new place at the old path"
t "moved state: the host and agent run on" both
ln -s "$T/new" "$T/old"; out=$(lane park m1 --no-compact)
t "moved state, symlink at the old path: park says OK" has "$out" "OK parked m1"; ended "moved state"
export FLEET_STATE=$OWN; A=$OWN/acp

# ---- (4) handed off to the native TUI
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
for how in damaged gone; do
  if [ "$how" = damaged ]; then echo '{"state": "tu' > "$A/h1.handoff.json"; else rm "$A/h1.handoff.json"; fi
  out=$(lane park h1 --no-compact); rc=$?
  t "handoff record $how: park is not OK, says why" bash -c '[ "$1" = 1 ] && printf %s "$2" | grep -qF "handed off to the native TUI"' _ "$rc" "$out"
  t "handoff record $how: the lane's row is still live" [ "$(row h1)" = live ]
  t "handoff record $how: the TUI and the side run were left alone" bash -c 'kill -0 "$1" && kill -0 "$2"' _ "$TUI" "$BYSTANDER"
  out=$(lane reopen h1 --no-proof); rc=$?
  t "handoff record $how: no reopen next to the TUI" bash -c '[ "$1" != 0 ] && printf %s "$2" | grep -qF "handed off to the native TUI"' _ "$rc" "$out"
done
kill "$BYSTANDER"; wait "$BYSTANDER" 2>/dev/null; BYSTANDER=
printf 'exit\n' >> "$T/in.txt"
t "handed off: the host comes back after the TUI" until_state "done"
HPID=$(jq -r .hostPid "$A/h1.status.json"); APID=$(jq -r .agentPid "$A/h1.status.json")
t "after the handoff: control, the host runs" runs "$HPID"
out=$(lane park h1 --no-compact); t "after the handoff: park says OK" has "$out" "OK parked h1"; ended "after the handoff"
# a stop and a park while the handoff starts: it builds its script with $FLEET_BIN, which waits here until both are done
lane reopen h1 --no-proof > "$T/h1.re"; rm -f "$A/h1.handoff.json"
cat > "$T/bin/slowfleet" <<X
#!/usr/bin/env bash
case "\$*" in *--native-script*) : > "$T/building"; for i in \$(seq 300); do [ -e "$T/go" ] && break; sleep 0.1; done ;; esac
exec "$FLEET" "\$@"
X
chmod +x "$T/bin/slowfleet"
FLEET_BIN=$T/bin/slowfleet STUB_TUI_INPUT=$T/in2.txt "$FLEET" acp handoff h1 --stop --no-proof > "$T/h1.handoff2" 2>&1 & L=$!
: > "$T/in2.txt"; for i in $(seq 100); do [ -e "$T/building" ] && break; sleep 0.1; done
t "handoff starts: control, it is at its script" [ -e "$T/building" ]
out=$(lane stop h1); rc=$?
t "handoff starts: stop is not OK, says why" bash -c '[ "$1" != 0 ] && printf %s "$2" | grep -qF "lifecycle command in progress"' _ "$rc" "$out"
out=$(lane park h1 --no-compact); rc=$?
t "handoff starts: park is not OK" [ "$rc:$(row h1)" = 1:live ]
: > "$T/go"; wait "$L"; t "handoff starts: control, the TUI opens" [ "$(state)" = tui ]
echo '[]' > "$A/h1.handoff.json"  # valid JSON, but no record
printf 'exit\n' >> "$T/in2.txt"; t "handoff record is no object: the host comes back after the TUI" until_state "done"
HPID=$(jq -r .hostPid "$A/h1.status.json"); APID=$(jq -r .agentPid "$A/h1.status.json")
out=$(lane park h1 --no-compact); t "handoff starts: park says OK at the end" has "$out" "OK parked h1"; ended "handoff starts, at the end"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
