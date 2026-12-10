#!/usr/bin/env bash
# Issue #494/#479, part (3): a reopen ends the last start's agent first; copied, linked and moved state
# directories. Exit 1 on any FAIL.
. "$(dirname "$0")/acp_park_confirm_common.sh"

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

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
