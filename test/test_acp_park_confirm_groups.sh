#!/usr/bin/env bash
# Issue #494/#479, part (2b) first half: fleet park ends a command the agent runs in its own process group,
# keeps side runs with --keep-sides, and ends a step started while park waits. Exit 1 on any FAIL.
. "$(dirname "$0")/acp_park_confirm_common.sh"

# ---- (2b) issue #479: a command the agent runs in its own process group and that ignores TERM (agent-tool in
# acp_park_confirm_common.sh)
export FLEET_ACP_AGENT_CMD=$TOOL_AGENT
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
echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
