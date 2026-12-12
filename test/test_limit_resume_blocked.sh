#!/usr/bin/env bash
# Issue #378, part 2: sections (F) to (I) and the closing checks: deaf dialog, login change, blocked second account, DECIDE.
. "$(dirname "$0")/limit_resume_common.sh"

setting 'limit_resume = "on"'  # (B) set it in the original; (F) relied on it

# --- (F)
block a 8; touch "$LIM_STUB/lim-deaf.deaf"; echo NOESC > "$LIM_STUB/lim-noesc.menu"
lane lim-deaf >/dev/null; lane lim-noesc >/dev/null; until_ok 40 at_limit lim-noesc
block_over() { [ "$(date +%s)" -ge "$(cat "$LIM_STUB/blocked.acct-$1")" ]; }  # the reset time the dialog shows has passed
until_ok 80 block_over a || echo "block a did not run out"; unblock a
t "F: a dialog without Esc: ROUTE hears it" until_ok 80 told_once lim-noesc
t "F: a deaf dialog: ROUTE hears it after the tries" until_ok 200 told_once lim-deaf
settle 4
t "F: no key reached the one without Esc" test -z "$(keys lim-noesc)"
t "F: one line each" bash -c '[ "$1" = 1 ] && [ "$2" = 1 ]' _ "$(told lim-deaf)" "$(told lim-noesc)"
stop_lanes lim-deaf lim-noesc

# --- (G)
setting 'limit_resume = "on"' 'account_dialog = "continue"'
block a 3600; lane lim-swap >/dev/null; t "G: stops on the limit" until_ok 40 at_limit lim-swap
settle 2; t "G: nothing while the only account is blocked" test -z "$(keys lim-swap)"
login b
t "G: after the login change the lane goes on" until_ok 240 nturns lim-swap 1
t "G: Esc at the limit, Continue at the account dialog, no other choice" test "$(keys lim-swap)" = "esc acct:continued "
t "G: it is told to check the real state first" checks_first lim-swap
stop_lanes lim-swap; unblock a

# --- (H)
login a; block a 3600; block c 3600
for n in lim-h1 lim-h2 lim-h3; do lane $n >/dev/null; done
for n in lim-h1 lim-h2 lim-h3; do until_ok 40 at_limit $n; done
login c
acct_seen() { [ "$(cat "$LIM_STUB"/lim-h?.keys 2>/dev/null | grep -c "acct:continued")" -ge 1 ]; }
t "H: one lane tries the new login" until_ok 120 acct_seen
settle 25
t "H: only that one was woken" bash -c '[ "$(cat "$1"/lim-h?.keys | grep -c "acct:continued")" = 1 ]' _ "$LIM_STUB"
t "H: the other two still sit at the dialog, untouched" bash -c 'n=0; for f in 1 2 3; do [ -s "$1/lim-h$f.keys" ] || n=$((n+1)); done; [ $n = 2 ]' _ "$LIM_STUB"
t "H: no turn went through" bash -c '! ls "$1"/lim-h?.turns' _ "$LIM_STUB"
stop_lanes lim-h1 lim-h2 lim-h3; unblock a; unblock c; login a

# --- (I)
setting 'limit_resume = "on"'
block a 6; printf 'work on it\n' > "$T/DECIDE.txt"
"$FLEET" launch --dir "$W" --role decide DECIDE prompt "$T/DECIDE.txt" >/dev/null 2>&1
until_ok 40 at_limit DECIDE; unblock a
dline() { [ "$(grep -c '"from": "limit-resume"' "$FLEET_STATE/inbox/DECIDE.jsonl" 2>/dev/null)" -ge 1 ]; }
t "I: DECIDE gets one inbox line" until_ok 80 dline
t "I: its dialog got one Esc" test "$(keys DECIDE)" = "esc "
t "I: nothing was typed into its pane" test ! -e "$LIM_STUB/DECIDE.turns"
t "I: the line says to check the real state first" grep -q "check the real state" "$FLEET_STATE/inbox/DECIDE.jsonl"
stop_lanes DECIDE

t "stopped lanes are left alone: no line to ROUTE about them" bash -c '[ "$1" = 0 ] && [ "$2" = 1 ] && [ "$3" = 1 ]' _ "$(told lim-off)" "$(told lim-deaf)" "$(told lim-noesc)"

setting
t "the watcher ends when the setting goes off" until_ok 40 not running
echo; [ "$FAILS" = 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
exit "$((FAILS > 0))"
