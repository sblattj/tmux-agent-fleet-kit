#!/usr/bin/env bash
# fleet restart (issue #404) on a scratch fleet: a message to a parked lane, and what the list at the end says about a lane or
# relay agent that does not come back. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
P=RSL  # this file's lane names: the test files run at the same time
. "$HERE/restart_common.sh"

echo "---- a message to a parked lane waits for the end, then brings it up"
L="parked lane"; bg pane-ids restart; "$FLEET" send ${P}PARK "are you there" > "$T/o2" 2>&1
t "$L: the message is in its inbox" grep -q "are you there" "$FLEET_STATE/inbox/${P}PARK.jsonl"; t "$L: it was not started by it" no own ${P}PARK
go; eq "$L: exit code" 0 "$RC" || cat "$T/o"; t "$L: the restart says so" said "messages waited for ${P}PARK: "; t "$L: it is up" waitfor own ${P}PARK || grep "messages waited" "$T/o"
"$FLEET" park ${P}PARK --no-compact --force > "$T/o2" 2>&1 || cat "$T/o2"; good
eq "$L: the restart's token is not in the new server's environment" "" "$({ tm show-environment -g; tm show-environment -t "=$FLEET_TMUX_SESSION"; } | grep FLEET_REST)"

echo "---- a lane that can't come back is named with the reason and what to do, and both ways work"
L="lane gone"; "$FLEET" launch --no-proof --dir "$W/bad" ${P}BAD goal "$T/cond.txt" > "$T/o" 2>&1 || cat "$T/o"; waitfor own ${P}BAD
cp "$FLEET_CLAUDE_HOME/projects/slug/$(get ${P}GOAL session_id).jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(get ${P}BAD session_id).jsonl"
for way in rerun command; do L="lane gone, $way"
  rmdir "$W/bad"; rr 1 restart; sed -n 's/^FAIL/  it said: FAIL/p' "$T/o"; t "$L: the others are up" waitfor allup
  t "$L: named with what to do" grep -q "^FAIL lane ${P}BAD is not back: .* Put .*/bad back, then run: fleet reopen ${P}BAD\$" "$T/o"
  t "$L: it says a rerun retries" said "Run fleet restart again to retry what is missing"
  mkdir "$W/bad"; s=$(srv)
  [ $way = rerun ] || { c=$(sed -n 's/^FAIL lane .*run: fleet //p' "$T/o"); "$FLEET" $c --no-proof > "$T/o2" 2>&1; eq "$L: the printed command works" 0 $? || cat "$T/o2"; waitfor own ${P}BAD; }
  rr 0 ""; eq "$L: the rerun kept the server" "$s" "$(srv)"; t "$L: it is back" waitfor own ${P}BAD
done
"$FLEET" park ${P}BAD --no-compact --force > "$T/o2" 2>&1 || cat "$T/o2"; cp "$R" "$T/r1"
L="relay won't start"; touch "$T/relay.nostart"; rr 1 restart; rm -f "$T/relay.nostart"
t "$L: FAIL with the command" said "FAIL the relay agent is not back. Run: fleet relay start --parent ROUTE"; rr 0 ""; good

echo; [ "$FAILS" = 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
