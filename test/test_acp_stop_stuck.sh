#!/usr/bin/env bash
# Issue #494: fleet stop and fleet park end an ACP lane's host, agent and the agent's process group, also when the agent
# stops reading during a large prompt, when the host can't answer, and with short waits. They never say OK while one
# of them runs, and they never end a process that is not confirmed as the lane's. Scratch state, a private tmux server,
# the stub agent (test/stubs/acp-agent-stubborn). Exit 1 on any FAIL.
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
  sleep 0.5
}
ended() { t "$1: the host is gone" gone "$HPID"; t "$1: the agent is gone" gone "$APID"; }

# ---- (1) controls, default waits. 100 KB is more than a pipe holds (64 KB) and fits in one Linux argument (128 KB)
up c1 reads 100000
out=$(lane stop c1); t "stop, agent reads a 100 KB prompt: OK" has "$out" "OK stopped c1"; ended "stop, agent reads"; byself "stop, agent reads" c1
up c2 stuck 10
out=$(lane stop c2); t "stop, stuck agent, small prompt: OK" has "$out" "OK stopped c2"; ended "stop, stuck agent, small prompt"; byself "stop, stuck agent, small prompt" c2
up c3 reads 10; kill -STOP "$APID"
out=$(lane stop c3); t "stop, frozen agent: OK" has "$out" "OK stopped c3"; ended "stop, frozen agent"; byself "stop, frozen agent" c3

# ---- (2) the agent stops reading during a 100 KB prompt, default waits
up s1 stuck 100000
t "blocked write: the host still answers status" python3 "$HOST" alive s1
out=$(python3 "$HOST" ctl s1 cancel 2>&1)
t "blocked write: cancel says it did not reach the agent" bash -c 'printf %s "$1" | jq -e ".pending and (.cancelled | not)"' _ "$out"
t "blocked write: the host still answers after the cancel" python3 "$HOST" alive s1
out=$(lane stop s1); rc=$?
t "stop, blocked write: exit 0" [ "$rc" = 0 ]; t "stop, blocked write: OK" has "$out" "OK stopped s1"; ended "stop, blocked write"
byself "stop, blocked write" s1
up p1 stuck 100000
out=$(lane park p1 --no-compact); t "park, blocked write: OK" has "$out" "OK parked p1"; ended "park, blocked write"; byself "park, blocked write" p1

# ---- (2b) the agent pauses during a 100 KB prompt and then reads on: a cancel asked for meanwhile reaches it after that
# prompt and before the next one, once, and the frame log names no frame the agent has not taken
sent() { # name: the methods of the prompts and cancels in the frame log, in order
  jq -r 'select(.dir == ">") | .msg.method // empty' "$A/$1.frames.jsonl" | grep -E '^session/(prompt|cancel)$' | tr '\n' ' '
}
got() { tr '\n' ' ' < "$T/store-$1/got" 2>/dev/null; }
idle() { # name prompts: no turn and no queue after that many prompts, within 15 s
  local i; for i in $(seq 75); do
    jq -e --argjson n "$2" '.turn == "idle" and .queue == 0 and .prompts == $n' "$A/$1.status.json" >/dev/null 2>&1 && return 0; sleep 0.2; done; return 1
}
up n1 pause 100000 "sleep 60"
for i in 1 2 3; do python3 "$HOST" ctl n1 prompt --now "reply urgent$i" > "$T/n1.$i" 2>&1 & eval "J$i=\$!"; done
t "paused agent, prompt --now 3 times at once: the host answers status within 1 s" python3 -c 'import sys
sys.path.insert(0, sys.argv[1]); import fleet_acp_host as h
sys.exit(0 if h.alive("n1", 1.0) else 1)' "$HERE/../lib"
wait "$J1" "$J2" "$J3"
t "paused agent, prompt --now: all 3 say OK" [ "$(cat "$T"/n1.[123] | grep -c '"ok": true')" = 3 ]
t "paused agent: the frame log has no frame that was not sent" [ -z "$(sent n1)" ]
touch "$T/store-n1/go"
t "the agent reads again: every turn ends" idle n1 4
want="session/prompt session/cancel session/prompt session/prompt session/prompt "
t "the agent got the prompt, one cancel, then the urgent prompts" [ "$(got n1)" = "$want" ]
t "the frame log has the same order" [ "$(sent n1)" = "$want" ]
out=$(lane stop n1); t "stop after that: OK" has "$out" "OK stopped n1"; ended "stop after that"
up n2 pause 100000 "sleep 60"
out=$(python3 "$HOST" ctl n2 cancel 2>&1)
t "paused agent, cancel: says it waits" bash -c 'printf %s "$1" | jq -e ".ok and .pending and (.cancelled | not)"' _ "$out"
touch "$T/store-n2/go"
t "the agent reads again: the cancelled turn ends" idle n2 1
t "it ended as cancelled" [ "$(jq -r .lastStop "$A/n2.status.json")" = cancelled ]
t "the agent got the prompt, then the cancel" [ "$(got n2)" = "session/prompt session/cancel " ]
out=$(lane stop n2); t "stop after the cancel: OK" has "$out" "OK stopped n2"; ended "stop after the cancel"

# ---- (3) a host that can't answer at all (frozen here): confirmed, then ended. f1's record has no start times, so
# the session's writer lock confirms it; f2's session is unknown, so its start does
export FLEET_ACP_STOP_WAIT=1 FLEET_STOP_WAIT=1
up f1 reads 10; kill -STOP "$HPID"; undate f1
out=$(lane stop f1); t "stop, frozen host: OK" has "$out" "OK stopped f1"; ended "stop, frozen host"
up f2 late 10; kill -STOP "$HPID"
jq '.sessionId = null' "$A/f2.status.json" > "$T/f2" && cp "$T/f2" "$A/f2.status.json"
jq 'del(.sessionId)' "$A/f2.config.json" > "$T/f2" && cp "$T/f2" "$A/f2.config.json"
out=$(lane park f2 --no-compact); t "park, frozen host, agent ignores TERM: OK" has "$out" "OK parked f2"; ended "park, frozen host"

# a child that keeps forking has another pid by the time a signal to its own pid goes out: the group is ended as one
group_gone() { # pgid: no member in 5 looks in a row
  local i; for i in 1 2 3 4 5; do
    [ -z "$(ps -axo pgid=,stat= | awk -v g="$1" '$1 == g && $2 !~ /^Z/')" ] || return 1; sleep 0.1; done
}
up f3 forks 10; kill -STOP "$HPID"
t "frozen host, forking child: its group runs" bash -c '[ "$(ps -axo pgid= | grep -cx " *$1")" -ge 2 ]' _ "$APID"
out=$(lane park f3 --no-compact); t "park, frozen host, forking child: OK" has "$out" "OK parked f3"; ended "park, forking child"
t "park, forking child: nothing of its group is left" group_gone "$APID"

# ---- (4) a frozen host nothing confirms: no OK, and nothing is ended
up u1 reads 10; kill -STOP "$HPID"
cp "$A/u1.status.json" "$T/u1.status"; jq '.sessionId = null | .hostStart = null | .agentStart = null' "$T/u1.status" > "$A/u1.status.json"
cp "$A/u1.config.json" "$T/u1.config"; jq 'del(.sessionId)' "$T/u1.config" > "$A/u1.config.json"
out=$(lane park u1 --no-compact); rc=$?
t "park, unconfirmed host: fails" [ "$rc" != 0 ]; t "park, unconfirmed host: no OK" lacks "$out" "OK parked"
t "park, unconfirmed host: says how to go on" has "$out" "end it yourself, then retry"
t "park, unconfirmed host: the row stays live" bash -c '[ "$(jq -r .u1.status "$1")" = live ]' _ "$FLEET_STATE/roster.json"
out=$(lane stop u1); t "stop, unconfirmed host: no OK" lacks "$out" "OK stopped"
t "unconfirmed: the host was not ended" runs "$HPID"; t "unconfirmed: the agent was not ended" runs "$APID"
cp "$T/u1.status" "$A/u1.status.json"; cp "$T/u1.config" "$A/u1.config.json"
out=$(lane stop u1); t "the same host, confirmed: OK" has "$out" "OK stopped u1"; ended "the same host, confirmed"

# ---- (5) the host died and left its agent: confirmed by its pid and start time
up o1 late 10; kill -KILL "$HPID"; gone "$HPID"
out=$(lane park o1 --no-compact); t "park, host dead, agent left: OK" has "$out" "OK parked o1"; ended "park, host dead"
up o2 late 10; kill -KILL "$HPID"; gone "$HPID"; undate o2
out=$(lane park o2 --no-compact); t "park, host dead, agent not confirmed: no OK" lacks "$out" "OK parked"
t "park, host dead, agent not confirmed: it was not ended" runs "$APID"; kill -KILL -- "-$APID"; gone "$APID"
out=$(lane park o2 --no-compact); t "the same lane once that agent is gone: OK" has "$out" "OK parked o2"

# ---- (6) saved pids that are another process now are left alone
up r1 reads 10; kill -KILL "$HPID"; gone "$HPID"; gone "$APID"
python3 -c 'import os, time; os.setsid(); time.sleep(120)' & BYSTANDER=$!
sleep 0.5
jq --argjson p "$BYSTANDER" '.hostPid = $p | .agentPid = $p' "$A/r1.status.json" > "$T/r1" && cp "$T/r1" "$A/r1.status.json"
jq --argjson p "$BYSTANDER" '.r1.pid = $p | .r1.wrapperPid = $p' "$FLEET_STATE/roster.json" > "$T/r1" && cp "$T/r1" "$FLEET_STATE/roster.json"
# the recorded starts are the dead pair's: move them back, since they started only seconds before the bystander
jq 'if .agentStart then .agentStart -= 60 | .hostStart -= 60 else . end' "$A/r1.status.json" > "$T/r1" && cp "$T/r1" "$A/r1.status.json"
out=$(lane stop r1); t "stop, reused pids: says there is no live host" has "$out" "no live ACP host"
t "stop, reused pids: the other process still runs" runs "$BYSTANDER"
out=$(lane park r1 --no-compact); t "park, reused pids: OK, nothing of the lane runs" has "$out" "OK parked r1"
t "park, reused pids: the other process still runs" runs "$BYSTANDER"

# ---- (7) short waits: a TERM-ignoring child the agent starts during the stop
late() { # label name verb...
  local label=$1 name=$2 c; shift 2
  up "$name" late 10
  out=$(lane "$@"); t "$label: OK" has "$out" "OK "; ended "$label"
  c=$(cat "$STUB_ACP_STORE/late.pid" 2>/dev/null); t "$label: the late child had started" [ -n "$c" ]
  t "$label: the late child is gone" gone "${c:-0}"
}
unset FLEET_ACP_STOP_WAIT FLEET_STOP_WAIT
late "stop, default waits" l1 stop l1; byself "stop, default waits" l1
export FLEET_ACP_STOP_WAIT=2 FLEET_STOP_WAIT=1
late "stop, waits 2 and 1" l2 stop l2; byself "stop, waits 2 and 1" l2
late "park, waits 2 and 1" l3 park l3 --no-compact; byself "park, waits 2 and 1" l3

# ---- (7b) waits that are empty or no number count as the default: the lane starts, and stop and park end it
export FLEET_ACP_STOP_WAIT= FLEET_STOP_WAIT=5s
if up w1 reads 10; then out=$(lane stop w1); t "stop, waits empty and 5s: OK" has "$out" "OK stopped w1"; ended "stop, bad waits"; fi
export FLEET_ACP_STOP_WAIT=x FLEET_STOP_WAIT=nan
if up w2 reads 10; then kill -STOP "$HPID"
  out=$(lane park w2 --no-compact); t "park, waits x and nan, frozen host: OK" has "$out" "OK parked w2"; ended "park, bad waits"; fi
unset FLEET_ACP_STOP_WAIT FLEET_STOP_WAIT

# ---- (8) this test leaves nothing of its agents behind: an agent's pid is its group's id
left() { local p; for p in $PIDS; do ps -axo pgid=,pid=,stat=,args= | awk -v g="$p" '$1 == g && $3 !~ /^Z/'; done; }
out=$(left); t "no process of this run's agents is left" [ -z "$out" ] || echo "$out"

echo "FAILS=$FAILS"; [ "$FAILS" = 0 ]
