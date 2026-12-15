#!/usr/bin/env bash
# Part 3 of 3 of the issue #374 account dialog tests: (H), (K). Setup is in account_dialog_answer_common.sh.
. "$(dirname "$0")/account_dialog_answer_common.sh"
setting continue  # the state (C2) left in part 1
# The first launch in a fresh state brings the desks up (ROUTE, DECIDE, AUTH, INBOX, OUTBOX) under the login of now. In
# the whole file that was (A)'s, under login a; without it here (D)'s launch under login x would start them under an
# account outside the vault, and (H) and (K) would find every desk refused.
lane acda-off >/dev/null

# --- (H)
login a; out=$("$FLEET" desks up --no-proof --dir "$W" --only inbox 2>&1)
t "H: INBOX is up" test -n "$(pane INBOX)" || echo "$out"
s0=$(sid INBOX); login b; dialog INBOX exit login copy
t "H: Exit is picked" until_ok 120 grep -qx exit "$ACCT_STUB/INBOX.picks"
rm -f "$ACCT_STUB/INBOX.dialog"
t "H: the desk starts fresh" until_ok 200 grep -q "account-dialog INBOX: fresh" "$FLEET_STATE/log/fleet.log" || tail -5 "$FLEET_STATE/log/fleet.log"
t "H: the desk's handoff quotes nothing of the old session (issue #792)" bash -c 'grep -qF "/inbox/INBOX.jsonl" "$1" && ! grep -q "Last assistant messages\|Files touched\|Last goal" "$1"' _ "$FLEET_STATE/handoff/INBOX.md"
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

t "never Copy, in any lane the kit answered" bash -c 'n=0; for f; do [ -e "$f" ] || continue; n=$((n+1)); ! grep -qx COPIED "$f" || exit 1; done; [ "$n" -gt 0 ]' _ "$ACCT_STUB"/acda-run.picks "$ACCT_STUB"/acda-goal.picks "$ACCT_STUB"/INBOX.picks "$ACCT_STUB"/acda-off.picks

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
