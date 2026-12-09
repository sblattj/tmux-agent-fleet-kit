#!/usr/bin/env bash
# Issue #494, part 2 of 4: frozen hosts that are confirmed and then ended, and a forking child.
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

# ---- (8) this test leaves nothing of its agents behind: an agent's pid is its group's id
left() { local p; for p in $PIDS; do ps -axo pgid=,pid=,stat=,args= | awk -v g="$p" '$1 == g && $3 !~ /^Z/'; done; }
out=$(left); t "no process of this run's agents is left" [ -z "$out" ] || echo "$out"

echo "FAILS=$FAILS"; [ "$FAILS" = 0 ]
