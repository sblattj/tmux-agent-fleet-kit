#!/usr/bin/env bash
# Part 1 of 2 of the issue #1063 tests: fleet restart --all through the real commands on a throwaway fleet: who may run it,
# what is left alone, a lane that does not come back, a run that dies half way, two runs at once, a lane that was stopped.
# Part 2 is test_fleet_restart_all_route.sh; setup is in fleet_restart_all_common.sh.
# RESTART_TEST_FLEET: run against another tree's bin/fleet, for a red run, such as a copy with one safety check taken out.
# Exit 1 on any FAIL.
. "$(dirname "$0")/fleet_restart_all_common.sh"

launch_fleet PARKD GONEX DESKT SWAPD FAILR
talk ACT active
run "$FLEET" park PARKD --no-compact --force; eq "PARKD is parked" parked "$(field PARKD status)"
run "$FLEET" stop GONEX; t "GONEX was stopped by a person" down GONEX
edit '.DESKT.needs = "desktop"'

# ---- who may, and the refusals
run "$FLEET" restart; eq "bare restart is usage" 2 "$rc"; has "it names --all" "$out" "--all"
for r in decide worker outbox auth; do
  run env FLEET_ROLE=$r "$FLEET" restart --all --wait 0
  eq "role $r can't" 1 "$rc"; has "role $r hears that ROUTE runs it" "$out" "ROUTE runs it"
done
run env FLEET_ROLE=worker "$FLEET" restart --status; eq "any role may look" 0 "$rc" || said
# the hold counts only a live process that looks like the restart's own runner
python3 -c 'import time; time.sleep(600)' "$T/fleet_tmux_socket_move.sh" --restart & other=$!
mkdir -p "$FLEET_STATE/locks/tmux-restart"; echo "$other" > "$FLEET_STATE/locks/tmux-restart/pid"
run "$FLEET" restart --all; eq "control: refused while the tmux server is being restarted" 1 "$rc"
run "$FLEET" restart --status; eq "a look works then too" 0 "$rc"
kill "$other"; wait "$other" 2>/dev/null; rm -rf "${FLEET_STATE:?}/locks/tmux-restart"
run "$FLEET" pause --wait 0 --no-tell --yes; [ -e "$FLEET_STATE/pause.json" ] || run "$FLEET" pause --wait 0 --no-tell
t "control: the fleet is paused" test -e "$FLEET_STATE/pause.json"
run "$FLEET" restart --all --wait 0 --no-proof
eq "a paused fleet is refused" 1 "$rc"; has "in plain words" "$out" "paused"; t "nothing is written" test ! -e "$ROLL"
run "$FLEET" restart --status; eq "a look works while paused" 0 "$rc"
run "$FLEET" restart; eq "so does the usage" 2 "$rc"
run "$FLEET" resume; eq "resume" 0 "$rc" || said
mkdir -p "$FLEET_STATE/restart"; echo '{}' > "$FLEET_STATE/restart/record.json"
run "$FLEET" restart --all --wait 0 --no-proof; eq "an open computer restart is refused" 1 "$rc"; has "it says so" "$out" "fleet restore"
rm "$FLEET_STATE/restart/record.json"

# ---- one lane of each kind that must be left alone
turn BUSY busy; turn BGC shell
tm send-keys -t "$(field TYPED pane)" -l "half a thought"
t "TYPED has text in its box" waitfor bash -c "tmux -L '$FLEET_TMUX_SOCKET' capture-pane -p -t '$(field TYPED pane)' | grep -q 'half a thought'"
f=$FLEET_CLAUDE_HOME/sessions/$(cat "$T/typed/SWAPD.pid").json
jq -c '.sessionId = "0d5cb51d-0000-4000-8000-000000000001"' "$f" > "$f.t" && mv "$f.t" "$f"
edit --argjson p "$(cat "$T/typed/SWAPD.pid")" '.SWAPD.pid = $p'
edit --arg d "$T/nodir" '.FAILR.dir = $d'
ALL="$DESKS $OK $LEFT $OTHER"
s0=$(count $ALL)
facts_of() { "$HERE/../bin/fleet-lifecycle" all-facts "$@" | jq -r '[.[].name] | join(" ")'; }
eq "all-facts reads the lanes it is asked for" "ONE TWO" "$(facts_of --names TWO ONE)"
eq "and another argument is not a lane name" "$(facts_of)" "$(facts_of files)"
run "$FLEET" restart --all --dry-run; eq "dry run" 0 "$rc" || said
eq "it starts nobody" "$s0" "$(count $ALL)"; t "and writes nothing" test ! -e "$ROLL"
has "it names the busy lane" "$out" "BUSY is in the middle of a turn"

run "$FLEET" restart --all --wait 0 --batch 3 --no-proof
eq "one lane did not come back: exit 1" 1 "$rc" || said
for n in $OK $DESKS; do eq "$n started once more" 2 "$(starts "$n")"; one_session "$n"; t "$n runs" up "$n"; done
for n in $LEFT DESKT SWAPD PARKD GONEX; do eq "$n was not touched" 1 "$(starts "$n")"; done
for n in $LEFT DESKT SWAPD; do t "$n still runs" up "$n"; done
eq "PARKD stays parked" parked "$(field PARKD status)"; t "GONEX stays stopped" down GONEX
has "BUSY is named" "$out" "left alone BUSY: BUSY is in the middle of a turn"
has "BGC is named" "$out" "left alone BGC: BGC has a background command running"
has "TYPED is named" "$out" "left alone TYPED: TYPED has text in its input box"
hasnt "the text itself is never shown" "$out" "half a thought"
has "SWAPD is named" "$out" "another session than the roster has"
has "DESKT is named" "$out" "a desktop lane"
has "FAILR is named" "$out" "DID NOT COME BACK FAILR (claude, session $(awk 'NR == 1 {print $1}' "$T/typed/FAILR.starts"))"
eq "FAILR is on the record as down" down "$(state FAILR)"
eq "FAILR keeps its session in the roster" "$(awk 'NR == 1 {print $1}' "$T/typed/FAILR.starts")" "$(field FAILR session_id)"
last=$(tail -n 3 "$T/typed/order" | tr '\n' ' ')
eq "the desks came after the workers, ROUTE last of them" "DECIDE AUTH ROUTE " "$last"
has "the goal that ran gets its first prompt" "$(tail -1 "$T/typed/ACT.starts")" "goal"
hasnt "a lane with nothing to do gets none" "$(tail -1 "$T/typed/ONE.starts")" "work"
hasnt "nor the one whose goal waits" "$(tail -1 "$T/typed/WAITG.starts")" "goal"
t "the goal that waited still waits" test -e "$FLEET_STATE/goal-wait/WAITG.json"
eq "ROUTE hears how it ended, once" 1 "$(lines ROUTE 'fleet restart --all is over')"
t "no pause was made" test ! -e "$FLEET_STATE/pause.json"

# ---- the lane that did not come back: a reopen keeps its conversation, and the next run finds it
edit --arg d "$W" '.FAILR.dir = $d'
for n in $DESKS $OK; do talk "$n" none; done
# a reopen in between that failed too: the row says when, and that its launch never ended
edit '.FAILR += {at: "2026-01-01T00:00:00Z", resumedAt: "2026-01-01T00:00:00Z", launchPending: true}'
run "$FLEET" restart --all --wait 0 --cut BUSY --no-proof
eq "some are left alone: exit 3" 3 "$rc" || said
eq "FAILR is back" back "$(state FAILR)"; one_session FAILR; t "FAILR runs" up FAILR
eq "BUSY was cut, since it was named" 2 "$(starts BUSY)"; one_session BUSY
eq "BUSY hears what was cut" 1 "$(lines BUSY 'your turn was cut')"
eq "BGC, which was not named, was not" 1 "$(starts BGC)"
run "$FLEET" restart --all --wait 0 --cut DECIDE --dry-run; eq "a cut desk in a dry run changes nothing" 0 "$rc"

# ---- the runner dies half way
turn BGC idle
tm send-keys -t "$(field TYPED pane)" C-u; tm send-keys -t "$(field TYPED pane)" Enter
s1=$(count $ALL)
run env FLEET_RESTART_DIE_AFTER=2 "$FLEET" restart --all --wait 0 --batch 2 --no-proof
eq "control: it died" 9 "$rc" || said
dead=$(jq -r '.lanes | to_entries[] | select(.value.state == "down") | .key' "$ROLL")
eq "one lane is on the record as down" 1 "$(echo "$dead" | grep -c .)"; t "and it is down" down "$dead"
run "$FLEET" restart --status; has "status says it is not finished" "$out" "NOT FINISHED"; has "and names the lane" "$out" "$dead"
first=$(jq -r '.lanes | to_entries[] | select(.value.state == "back") | .key' "$ROLL")
sf=$(starts "$first")
run "$FLEET" restart --all --wait 5 --no-proof
eq "the next run ends well" 0 "$rc" || said
has "it goes on with the same run" "$out" "going on with the run of"
t "$dead is back" up "$dead"; one_session "$dead"
eq "$first, which was back, is not restarted twice" "$sf" "$(starts "$first")"
for n in $DESKS $OK $LEFT FAILR; do t "$n runs" up "$n"; one_session "$n"; done

# ---- two runs at once
sleep 300 & holder=$!
python3 - "$FLEET_STATE/restart/.lock" "$T/held" <<'PY' &
import fcntl, sys, time
f = open(sys.argv[1], "a"); fcntl.flock(f, fcntl.LOCK_EX); open(sys.argv[2], "w").close(); time.sleep(300)
PY
lock=$!
t "control: another run holds the lock" waitfor test -e "$T/held"
s2=$(count $ALL)
run "$FLEET" restart --all --wait 0 --no-proof
t "a second run is refused" test "$rc" != 0; has "it says why" "$out" "another run is at work"; eq "it starts nobody" "$s2" "$(count $ALL)"
kill "$lock" "$holder"; wait "$lock" "$holder" 2>/dev/null

# ---- a message for a lane that is down on the record keeps its conversation
run "$FLEET" stop ONE; t "ONE is down" down ONE
jq '.lanes.ONE.state = "down"' "$ROLL" > "$ROLL.t" && mv "$ROLL.t" "$ROLL"
run "$FLEET" reopen ONE --no-proof; eq "ONE reopens" 0 "$rc" || said
t "ONE runs" waitfor up ONE; one_session ONE

# ---- somebody stops it after that: the old record starts nobody
for n in $DESKS $OK $LEFT FAILR; do talk "$n" none; done
run "$FLEET" stop ONE; t "a person stopped ONE" down ONE
o0=$(starts ONE)
run "$FLEET" restart --all --wait 5 --no-proof
eq "ONE is left alone: exit 3" 3 "$rc" || said
has "it says that somebody stopped it" "$out" "somebody stopped it"
t "ONE stays down" down ONE; eq "ONE was not started" "$o0" "$(starts ONE)"
run "$FLEET" reopen ONE --no-proof; t "ONE runs again" waitfor up ONE; one_session ONE

one_session ACT; one_session DECIDE
[ "$FAILS" = 0 ] && echo "OK all" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
