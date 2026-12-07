#!/usr/bin/env bash
# fleet restart (issue #404) on a scratch fleet: the refusals, --check, a stop that is undone, a side run that ends in the
# middle (and a control without the hold), and a killed restart. Reruns: test_restart_again.sh. Advice: test_restart_advice.sh. The clean list: test_restart_list.sh.
# Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
P=RST  # this file's lane names: the test files run at the same time
. "$HERE/restart_common.sh"

echo "---- refusals: each one leaves the fleet as it was"
old=$(srv); before=$(state_sum)
refuse() { local l=$1 want=$2; shift 2; FLEET_RESTART_TEST=$G env "$@" "$FLEET" restart --no-proof < /dev/null > "$T/o" 2>&1
  t "refuses $l" test $? != 0; t "refuses $l: says why" said "$want" || cat "$T/o"; }
refuse "inside tmux" "inside tmux" TMUX=/x,1,0
refuse "in a lane" "fleet lane or desk" FLEET_ROLE=worker FLEET_NAME=X
refuse "with TMUX_TMPDIR" "TMUX_TMPDIR" TMUX_TMPDIR="$T"
refuse "without a terminal" "no terminal" -u FLEET_RESTART_TEST
refuse "the test switch on the default socket" "scratch fleets" -u FLEET_TMUX_SOCKET
refuse "a server that runs none of this fleet's lanes" "not this fleet's to stop" FLEET_TMUX_SOCKET="$OTHER"
eq "refusals: nothing was written" "$before" "$(state_sum)"
refuse "without the typed word" "not confirmed"
t "refusals: it says nothing was stopped" said "Nothing was stopped"
ses=$FLEET_TMUX_SESSION
printf '%s\n' ' Bash command' ' Do you want to proceed?' ' ❯ 1. Yes' '   2. No' > "$T/prompt.txt"
printf '%s\n' 'list any lane whose pane shows "Do you want to proceed?" and stop' 'Do you want to proceed? was there' ' 1. Yes, I agree' > "$T/quote.txt"
q=$(tm new-window -d -P -F '#{pane_id}' -n QUOTES -t "=$ses:" "cat '$T/quote.txt'; exec tail -f /dev/null")
p=$(tm new-window -d -P -F '#{pane_id}' -n ASKING -t "=$ses:" "cat '$T/prompt.txt'; exec tail -f /dev/null")
shows() { tm capture-pane -p -t "$1" | grep -q "$2"; }
waitfor shows "$q" "I agree"; waitfor shows "$p" "2. No"
refuse "a waiting permission prompt" "wait on a permission prompt"
t "prompt: it names the lane" bash -c 'sed -n "/wait on a permission/,\$p" "$1" | grep -q ASKING' _ "$T/o"
t "prompt: not the one that quotes the words" bash -c '! sed -n "/wait on a permission/,\$p" "$1" | grep -q QUOTES' _ "$T/o"
t "prompt: it is still unanswered" shows "$p" "2. No"
tm kill-pane -t "$p"; tm kill-pane -t "$q"
echo '{"pane": "%999999"}' > "$FLEET_STATE/zz.json"; refuse "a recorded pane id that looks wrong" "looks wrong"; rm -f "$FLEET_STATE/zz.json"
eq "refusals: the server is the same" "$old" "$(srv)"; t "refusals: the fleet is up" allup

echo "---- --check changes nothing"
L=check; before=$(state_sum); panes=$(tm list-panes -a -F '#{pane_id} #{pane_pid}')
rr 0 "" --check; t "$L: says so" said "CHECK OK. Nothing was changed."; t "$L: names the lanes" said "lanes that come back: ${P}GOAL ${P}MET"
L=dry-run; rr 0 "" --dry-run
TMUX=/x,1,0 FLEET_RESTART_TEST=$G "$FLEET" restart --check > "$T/o" 2>&1; eq "check inside tmux: exit code" 1 $?
t "check inside tmux: says a real run would refuse" said "a real run would refuse here"
eq "check: the state dir is the same" "$before" "$(state_sum)"; eq "check: the panes are the same" "$panes" "$(tm list-panes -a -F '#{pane_id} #{pane_pid}')"
t "check: the relay agent was left alone" test ! -e "$T/relay.log"; t "check: no model call was made" test ! -e "$T/oc.ran"

echo "---- a stop before the server is touched is undone"
L="relay won't stop"; touch "$T/relay.nostop"; rr 1 restart; rm -f "$T/relay.nostop"
t "$L: says so" said "the relay agent did not stop"; t "$L: and how to start it" said "run: fleet relay start --parent ROUTE"; t "$L: the hold is off" test ! -e "$FLEET_STATE/restart-hold.json"
L="interrupted before the stop"; bg stop restart; t "$L: the relay agent is stopped" test ! -e "$T/relay.up"; kill -INT "$BG" 2>/dev/null; kill -TERM "$BG"; go
eq "$L: exit code" 130 "$RC"; t "$L: says the server was not stopped" said "The server was not stopped"
t "$L: the relay agent is back" test -e "$T/relay.up"; t "$L: no hold, no record" test ! -e "$FLEET_STATE/restart-hold.json" -a ! -e "$FLEET_STATE/restart.json"
eq "$L: same server" "$old" "$(srv)"; t "$L: the fleet is up" allup
L="interrupted right before the kill, slow relay"; touch "$T/relay.slow"; bg kill restart; kill -TERM "$BG"; go; rm -f "$T/relay.slow"
eq "$L: exit code" 130 "$RC"; t "$L: says the server was not stopped" said "The server was not stopped"; t "$L: the relay agent is back" test -e "$T/relay.up"
t "$L: no hold, no record" test ! -e "$FLEET_STATE/restart-hold.json" -a ! -e "$FLEET_STATE/restart.json"; eq "$L: same server" "$old" "$(srv)"; t "$L: the fleet is up" allup
L="background command"; mkdir -p "$FLEET_CLAUDE_HOME/sessions"
printf '{"sessionId":"%s","status":"shell","statusUpdatedAt":2}\n' "$(get ${P}GOAL session_id)" > "$FLEET_CLAUDE_HOME/sessions/1.json"
rr 0 "" --check; t "$L: the plan names the lane" said "ends with the server: ${P}GOAL"; rm -f "$FLEET_CLAUDE_HOME/sessions/1.json"

echo "---- a side run ends in the middle of a restart"
notified() { [ -n "$("$FLEET" side show "$1" | jq -r '.notifiedAt // ""')" ]; }
logged() { grep -q "side watch $1: notified" "$FLEET_STATE"/log/*; }
inbox() { grep -c "side:$1" "$FLEET_STATE/inbox/ROUTE.jsonl" 2>/dev/null; }
side() { sleep 900 & SP=$!; SIDE=$("${RST_KIT:-$KIT}/bin/fleet" side start --parent ROUTE --host test --pid $SP --bound 20m); }
sleep 901 & KP=$!; KEEP=$("$FLEET" side start --parent ${P}GOAL --host test --pid $KP --bound 20m); KEEP=${KEEP%% *}
L="side run"; side; rm -f "$T/relay.log"; bg pane-ids restart
kill $SP; wait $SP 2>/dev/null; t "$L: its message was handled" waitfor logged "$SIDE"
eq "$L: the message is in ROUTE's inbox" 1 "$(inbox "$SIDE")"
t "$L: ROUTE was not started by it" no own ROUTE; eq "$L: only the holder session is there" restart-holder "$(tm list-sessions -F '#{session_name}')"
"$FLEET" reopen ${P}PARK --no-proof > "$T/o2" 2>&1; t "$L: a reopen by hand is refused" test $? != 0; t "$L: and says why" grep -q "fleet restart is running" "$T/o2"
tick > "$T/o2" 2>&1; t "$L: the tick output shows the running restart" grep -q "^RESTART running" "$T/o2"
FLEET_RESTART_TEST=$G "$FLEET" restart --no-proof < /dev/null > "$T/o2" 2>&1; t "$L: a second restart is refused" grep -q "another fleet restart is running" "$T/o2"
go; eq "$L: exit code" 0 "$RC" || cat "$T/o"; good
t "$L: a new server" test "$(srv)" != "$old"; t "$L: ROUTE was woken for the message" said "messages waited for ROUTE"
eq "$L: the message came once" 1 "$(inbox "$SIDE")"
t "$L: a lane's own side run goes on" kill -0 $KP; eq "$L: and is still the lane's" running "$("$FLEET" side show "$KEEP" | jq -r .status)"; kill $KP; wait $KP 2>/dev/null
t "$L: and the lane hears when it ends" waitfor grep -q "side:$KEEP" "$FLEET_STATE/inbox/${P}GOAL.jsonl"
eq "$L: the relay agent was stopped and started" "stop start --parent ROUTE " "$(tr '\n' ' ' < "$T/relay.log")"
for x in "the old server is gone (pid $old)" "one process per desk (3 running)" "every desk is alive on its own session" "no live pane id is shared" \
  "every lane that was live is back: 2 of 2" "the relay agent is back" "the other tmux servers are still there" "the gateway answered a model call from the new server"; do t "$L: PASS $x" said "PASS $x"; done
eq "$L: the other server is untouched" "$other" "$(tmux -L "$OTHER" list-sessions -F '#{pid}')"
t "$L: the model call ran inside the new server" grep -q "^tmux=.*/$FLEET_TMUX_SOCKET " "$T/oc.ran"
t "$L: new pane ids are above the old ones" test "$(get ROUTE pane | tr -d %)" -gt 20
tick > "$T/o2" 2>&1; t "$L: the tick output has nothing left to say" no grep -q -i "restart" "$T/o2"

echo "---- control: the same without the hold brings ROUTE up too early"
L=control; mkdir "$T/kit"; cp -R "$KIT/bin" "$KIT/lib" "$T/kit/"
for f in "$KIT"/*; do b=${f##*/}; [ -e "$T/kit/$b" ] || ln -s "$f" "$T/kit/$b"; done
printf '\n\ndef reason(token=True, now=None):\n    return None\n' > "$T/nohold"
python3 - "$T/kit/lib/fleet_restart_hold.py" "$T/nohold" <<'E'
import sys
s = open(sys.argv[1]).read(); cut = '\n\nif __name__ == "__main__":'
assert s.count(cut) == 1
open(sys.argv[1], "w").write(s.replace(cut, open(sys.argv[2]).read() + cut))
E
export RST_KIT=$T/kit; side; bg pane-ids restart
kill $SP; wait $SP 2>/dev/null; t "$L: without the hold the message starts ROUTE in the middle" waitfor own ROUTE
kill -KILL "$BG"; wait "$BG" 2>/dev/null; unset RST_KIT; rm -f "$G"/*.pause "$G"/*.reached

echo "---- killed halfway: the hold has an end, and the same command goes on"
L="killed"; tick > "$T/o2" 2>&1; t "$L: the tick output warns" grep -q "WARN fleet restart stopped halfway (stage pane-ids" "$T/o2"
"$FLEET" reopen ${P}PARK --no-proof > "$T/o2" 2>&1; t "$L: the hold is still on" grep -q "fleet restart is running" "$T/o2"
jq '.expiresAt = now - 1' "$FLEET_STATE/restart-hold.json" > "$T/h" && cp "$T/h" "$FLEET_STATE/restart-hold.json"
python3 "$KIT/lib/fleet_restart_hold.py" check; eq "$L: past its end it holds nothing" 0 $?
tick > "$T/o2" 2>&1; t "$L: the tick output still names the unfinished restart" grep -q "WARN the fleet restart of .* did not finish" "$T/o2"
s=$(srv); rr 0 ""; eq "$L: the rerun kept the new server, with no typed word" "$s" "$(srv)"; good

echo; [ "$FAILS" = 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
