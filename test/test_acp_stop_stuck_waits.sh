#!/usr/bin/env bash
# Issue #494, part 3 of 3: short waits, and waits that are empty or no number.
. "$(dirname "$0")/acp_stop_stuck_common.sh"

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
