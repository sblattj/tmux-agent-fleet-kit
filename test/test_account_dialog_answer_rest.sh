#!/usr/bin/env bash
# Part 2 of 3 of the issue #374 account dialog tests: (D), (E), (E2), (F), (G). Setup is in account_dialog_answer_common.sh.
. "$(dirname "$0")/account_dialog_answer_common.sh"
setting continue  # the state (C2) left in part 1
export FLEET_ACCOUNT_DIALOG_WINDOW=8  # one try at a dialog; the stub takes keys at once, and (G) has three tries (issue #611)
# The first launch in a fresh state brings the desks up (ROUTE, DECIDE, AUTH, INBOX, OUTBOX) under the login of now. In
# the whole file that was (A)'s, under login a; without it here (D)'s launch under login x would start them under an
# account outside the vault, and the later picks would come from desks the kit refused (the desks part,
# test_account_dialog_answer_desks.sh, does the same before (H) and (K)).
lane acda-off >/dev/null

# --- (D)
login x; out=$(lane acda-unk); login b; dialog acda-unk $ALL
t "D: a session of an unknown account goes to AUTH" until_ok 80 gave_up acda-unk
login a; out=$(lane acda-org); login a other; dialog acda-org $ALL
t "D: the signed-in account in an organization not in the vault goes to AUTH" until_ok 80 gave_up acda-org
login b; mv "$V" "$V.off"; login a; out=$(lane acda-nov); login b; dialog acda-nov $ALL
t "D: no vault goes to AUTH" until_ok 80 gave_up acda-nov
mv "$V.off" "$V"
t "D: not one key in any of them" test -z "$(picks acda-unk)$(picks acda-org)$(picks acda-nov)"
for n in acda-unk acda-org acda-nov; do t "D: $n asked AUTH once" until_ok 40 asked_once $n || nasks $n; done

# --- (E)
G=$T/lane.goal.json
"$HERE/../bin/fleet-goal" new "$G" --goal "fix the widget" --report-to ROUTE >/dev/null 2>&1
"$HERE/../bin/fleet-goal" condition "$G" --turns 77 > "$T/cond.txt"
login a
out=$("$FLEET" launch --dir "$W" acda-goal goal "$T/cond.txt" 2>&1); t "E: a goal lane launches" has "$out" "OK acda-goal" || echo "$out"
s0=$(sid acda-goal); login b; dialog acda-goal exit login copy
t "E: Exit is picked" until_ok 120 grep -qx exit "$ACCT_STUB/acda-goal.picks"
rm -f "$ACCT_STUB/acda-goal.dialog"
t "E: a fresh start follows" until_ok 160 grep -q "account-dialog acda-goal: fresh: .*goal set again" "$FLEET_STATE/log/fleet.log" || tail -5 "$FLEET_STATE/log/fleet.log"
s1=$(sid acda-goal); TR=$FLEET_CLAUDE_HOME/projects/slug/$s1.jsonl
t "E: a new session" test -n "$s1" -a "$s1" != "$s0"
t "E: the goal is set again on the same goal file and turn bound" bash -c 'grep -q "Goal set:" "$1" && grep -qF "$2" "$1" && grep -q "stop after 77 turns" "$1"' _ "$TR" "$G"
t "E: the new session is pointed at the handoff" grep -qF "$FLEET_STATE/handoff/acda-goal.md" "$TR"
t "E: the handoff has only the goal file and inbox pointers (issue #792)" bash -c 'grep -qF "$2" "$1" && grep -qF "/inbox/acda-goal.jsonl" "$1" && ! grep -q "Last assistant messages\|Files touched\|Last goal" "$1"' _ "$FLEET_STATE/handoff/acda-goal.md" "$G"
t "E: the lane has the note in its inbox" until_ok 40 grep -q "fresh start of acda-goal" "$FLEET_STATE/inbox/acda-goal.jsonl"
t "E: Exit only, never Copy" test "$(picks acda-goal)" = "exit "

# --- (E2) a background command that runs is not ended by Exit
login a; out=$(lane acda-cmd); s2=$(sid acda-cmd); TR=$FLEET_CLAUDE_HOME/projects/slug/$s2.jsonl; ts=$(date -u -v+5S +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '+5 seconds' +%Y-%m-%dT%H:%M:%SZ)
jq -cn --arg ts "$ts" '{type:"assistant",timestamp:$ts,message:{role:"assistant",content:[{type:"tool_use",id:"t1",name:"Bash",input:{command:"sleep 900",description:"The long build",run_in_background:true}}]}}, {type:"user",timestamp:$ts,message:{role:"user",content:[{type:"tool_result",tool_use_id:"t1",content:"Command running in background with ID: bcmd1"}]}}' >> "$TR"
login b; dialog acda-cmd exit login copy
t "E2: a lane whose background command runs waits at the dialog" until_ok 80 jq -e '."acda-cmd".commandSince' "$FLEET_STATE/account-dialog/tries.json"
sleep 2  # four more rounds of the watcher
t "E2: and is not exited" test -z "$(picks acda-cmd)"
jq -cn '{type:"user",message:{role:"user",content:"<task-notification><task-id>bcmd1</task-id><status>completed</status></task-notification>"}}' >> "$TR"
t "E2: once the command ended, Exit is picked" until_ok 120 grep -qx exit "$ACCT_STUB/acda-cmd.picks"
rm -f "$ACCT_STUB/acda-cmd.dialog"
t "E2: and a fresh start follows" until_ok 160 grep -q "account-dialog acda-cmd: fresh: " "$FLEET_STATE/log/fleet.log"

# --- (F)
login a; "$FLEET" launch --dir "$W" acda-lost goal "$T/cond.txt" >/dev/null 2>&1
mv "$G" "$G.gone"; login b; dialog acda-lost exit login copy
t "F: an active goal without its goal file ends at AUTH" until_ok 160 gave_up acda-lost
t "F: and was not exited" test -z "$(picks acda-lost)"
mv "$G.gone" "$G"

# --- (G)
login a; out=$(lane acda-deaf); login b; dialog acda-deaf $ALL deaf
t "G: a dialog that takes no key ends at AUTH" until_ok 480 gave_up acda-deaf
t "G: after three tries" test "$(jq -r '."acda-deaf".fails' "$FLEET_STATE/account-dialog/tries.json")" = 3
t "G: AUTH is asked once" until_ok 40 asked_once acda-deaf || nasks acda-deaf


t "never Copy, in any lane the kit answered" bash -c 'n=0; for f; do [ -e "$f" ] || continue; n=$((n+1)); ! grep -qx COPIED "$f" || exit 1; done; [ "$n" -gt 0 ]' _ "$ACCT_STUB"/acda-run.picks "$ACCT_STUB"/acda-goal.picks "$ACCT_STUB"/INBOX.picks "$ACCT_STUB"/acda-off.picks

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
