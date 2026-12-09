#!/usr/bin/env bash
# Issue #494/#479, part (2b) second half: double-forked steps, a kept side run's step, a park the lane starts
# itself, and a command that can't be ended. Exit 1 on any FAIL.
. "$(dirname "$0")/acp_park_confirm_common.sh"

export FLEET_ACP_AGENT_CMD=$TOOL_AGENT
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
echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
