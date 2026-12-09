#!/usr/bin/env bash
# Issue #494, part 2 of 3: frozen hosts (confirmed and unconfirmed), a dead host that left its agent, and reused pids.
. "$(dirname "$0")/acp_stop_stuck_common.sh"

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

# ---- (8) this test leaves nothing of its agents behind: an agent's pid is its group's id
left() { local p; for p in $PIDS; do ps -axo pgid=,pid=,stat=,args= | awk -v g="$p" '$1 == g && $3 !~ /^Z/'; done; }
out=$(left); t "no process of this run's agents is left" [ -z "$out" ] || echo "$out"

echo "FAILS=$FAILS"; [ "$FAILS" = 0 ]
