#!/usr/bin/env bash
# Part 2 of 2 of the issue #374 account dialog tests: (D), (E), (F), (G), (H), (K). Setup is in account_dialog_answer_common.sh.
. "$(dirname "$0")/account_dialog_answer_common.sh"
setting continue  # the state (C2) left in part 1
# The first launch in a fresh state brings the desks up (ROUTE, DECIDE, AUTH, INBOX, OUTBOX) under the login of now. In
# the whole file that was (A)'s, under login a; without it here (D)'s launch under login x would start them under an
# account outside the vault, and (H) and (K) would find every desk refused.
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
t "E: the lane has the note in its inbox" until_ok 40 grep -q "fresh start of acda-goal" "$FLEET_STATE/inbox/acda-goal.jsonl"
t "E: Exit only, never Copy" test "$(picks acda-goal)" = "exit "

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

# --- (H)
login a; out=$("$FLEET" desks up --no-proof --dir "$W" --only inbox 2>&1)
t "H: INBOX is up" test -n "$(pane INBOX)" || echo "$out"
s0=$(sid INBOX); login b; dialog INBOX exit login copy
t "H: Exit is picked" until_ok 120 grep -qx exit "$ACCT_STUB/INBOX.picks"
rm -f "$ACCT_STUB/INBOX.dialog"
t "H: the desk starts fresh" until_ok 200 grep -q "account-dialog INBOX: fresh" "$FLEET_STATE/log/fleet.log" || tail -5 "$FLEET_STATE/log/fleet.log"
t "H: a new session in window deskB" bash -c '[ "$1" != "$2" ] && [ "$3" = deskB ]' _ "$s0" "$(sid INBOX)" "$(tm display-message -p -t "$(pane INBOX)" '#{window_name}')"

# --- (K)
rm -f "$ACCT_STUB"/*.dialog; login a
"$FLEET" desks up --no-proof --dir "$W" --only route,decide,auth,outbox > "$T/desks.txt" 2>&1
for n in acda-k1 acda-k2 acda-k3 acda-k4; do lane $n >/dev/null; done
KS="AUTH ROUTE DECIDE OUTBOX acda-k1 acda-k2 acda-k3 acda-k4"
sids() { local n; for n in $KS; do printf '%s=%s=%s ' "$n" "$(sid "$n")" "$(pane "$n")"; done; }
t "K: the desks and workers are up, with the watcher" bash -c '! printf "%s" "$1" | grep -q "==" && [ "$2" = 0 ]' _ "$(sids)" "$(running; echo $?)" || { cat "$T/desks.txt"; sids; }
before=$(sids); asks0=$(cat "$FLEET_STATE"/inbox/*.jsonl | grep -c "account dialog"); : > "$ACCT_STUB/all.order"
lay=$(tm list-windows -a -F "#{window_name} #{window_layout}" | grep "^desk")
login b; for n in $KS; do echo "$ALL" > "$T/d.$n"; done; for n in $KS; do mv "$T/d.$n" "$ACCT_STUB/$n.dialog"; done
all_on() { [ "$(grep -c ' CONTINUED$' "$ACCT_STUB/all.order")" = 8 ]; }
t "K: all eight go on, with only the watcher running" until_ok 480 all_on || cat "$ACCT_STUB/all.order"
t "K: one at a time: each lane's Continue is opened and confirmed before the next lane's" bash -c 'awk "NR%2{n=\$1; if(\$2!=\"open-continue\")exit 1; next} \$1!=n||\$2!=\"CONTINUED\"{exit 1}" "$1"' _ "$ACCT_STUB/all.order"
t "K: each lane once, no Exit and no Copy" bash -c '[ "$(wc -l < "$1" | tr -d " ")" = 16 ] && ! grep -Eq " (exit|COPIED|open-copy)$" "$1"' _ "$ACCT_STUB/all.order" || cat "$ACCT_STUB/all.order"
t "K: the desk windows have their layout back" until_ok 40 bash -c '[ "$(tmux -L "$1" list-windows -a -F "#{window_name} #{window_layout}" | grep "^desk")" = "$2" ]' _ "$FLEET_TMUX_SOCKET" "$lay"
t "K: same sessions and panes, nobody restarted" test "$(sids)" = "$before"
t "K: nobody was asked" test "$(cat "$FLEET_STATE"/inbox/*.jsonl | grep -c "account dialog")" = "$asks0"

t "never Copy, in any lane the kit answered" not grep -lx COPIED "$ACCT_STUB"/acda-run.picks "$ACCT_STUB"/acda-goal.picks "$ACCT_STUB"/INBOX.picks "$ACCT_STUB"/acda-off.picks

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
