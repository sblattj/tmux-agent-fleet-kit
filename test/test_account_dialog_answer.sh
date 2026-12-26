#!/usr/bin/env bash
# Part 1 of 3 of the issue #374 account dialog tests: (A), (I), control, (B), (C), (C2) and (J). Setup is in account_dialog_answer_common.sh.
. "$(dirname "$0")/account_dialog_answer_common.sh"

# --- (A)
setting off
out=$(lane acda-off); t "A: a lane launches with the setting off" has "$out" "OK acda-off" || echo "$out"
login b; dialog acda-off $ALL
t "A: the dialog shows" until_ok 40 at_dialog acda-off
t "A: no watcher runs" not running
"$FLEET" tick >/dev/null 2>&1
t "A: tick starts none either" not running
t "A: no key was sent" test -z "$(picks acda-off)"
"$FLEET" stop acda-off >/dev/null 2>&1
out=$("$FLEET" reopen acda-off 2>&1); rc=$?
t "A: a resume at the dialog fails its proof and names AUTH" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "fleet auth ask"' _ "$rc" "$out" || echo "$out"

# --- (I), the setting still off
out=$(FLEET_ROLE=worker FLEET_NAME=x "$FLEET" account-dialog answer acda-off --mode continue 2>&1)
t "I: a worker can't answer" has "$out" "can't account-dialog answer"
out=$("$FLEET" account-dialog answer acda-off 2>&1)
out2=$(FLEET_ROLE=auth FLEET_NAME=x "$FLEET" account-dialog answer acda-off 2>&1)
t "I: role auth is let through (to the off setting)" has "$out2" "the setting is off"
# Q1499: only AUTH or the human answers Claude's account question. The mode is given, so a role let through presses keys
for v in "answer acda-off --mode continue" "proof acda-off" "run --once"; do
  # shellcheck disable=SC2086
  out2=$(FLEET_ROLE=route FLEET_NAME=x "$FLEET" account-dialog $v 2>&1)
  t "I: role route can't account-dialog ${v%% *}" has "$out2" "role route can't account-dialog ${v%% *}" || echo "$out2"
done
for r in route worker; do  # a leading -- once walked past the role check
  for v in "answer acda-off --mode continue" "proof acda-off" "run --once"; do
    # shellcheck disable=SC2086
    out2=$(FLEET_ROLE=$r FLEET_NAME=x "$FLEET" account-dialog -- $v 2>&1)
    t "I: role $r can't account-dialog -- ${v%% *}" has "$out2" "takes no leading --" || echo "$out2"
  done
done
t "I: and route's tries pressed nothing" test -z "$(picks acda-off)"
out2=$("$FLEET" account-dialog check acda-off 2>&1)
t "I: check says what it would do" has "$out2" "answer would press keys now" || echo "$out2"
t "I: and pressed nothing" test -z "$(picks acda-off)"
t "I: without --mode the off setting refuses" has "$out" "the setting is off"
s0=$(sid acda-off)
out=$("$FLEET" account-dialog answer acda-off --mode continue 2>&1)
t "I: answer --mode continue gets the one lane past it" has "$out" "OK account-dialog acda-off: continued" || echo "$out"
t "I: picked Continue and nothing else" test "$(picks acda-off)" = "open-continue CONTINUED "
t "I: same session id" test "$(sid acda-off)" = "$s0"

# --- control: the stub can be made to Copy
# Issue #807: the stub reads a burst of keys as one unknown key and drops it, so one key goes at a time and the next waits
# until the stub has drawn the cursor where the last one put it (a fixed sleep let two keys meet under load).
cursor() { tm capture-pane -p -t "$1" | grep -qxF -- " ❯ $2"; }
key_to() { tm send-keys -t "$1" "$2"; until_ok 80 cursor "$1" "$3"; }
# the confirm ignores keys for its first half second, a time the screen does not show: press Up again until it lands
# (Up on the top row stays there, so a late first Up can't overshoot)
up_to() { local n; for n in 1 2 3 4 5 6 7 8 9 10; do tm send-keys -t "$1" Up; until_ok 8 cursor "$1" "$2" && return 0; done; return 1; }
state() { echo "--- picks: $(picks "$1")"; echo "--- pane:"; tm capture-pane -p -t "$(pane "$1")"; echo "--- fleet.log tail:"; tail -n 20 "$FLEET_STATE/log/fleet.log" 2>/dev/null; }
to_copy_confirm() {  # Down, Down onto Copy, Enter: the Copy confirm, its cursor on Go Back
  key_to "$1" Down "Change login" && key_to "$1" Down "Copy to new@example.com and continue" &&
    tm send-keys -t "$1" Enter && until_ok 80 cursor "$1" "Go Back" && shows "$1" "Copy this session to"
}
dialog acda-off $ALL
t "control: the dialog shows again" until_ok 40 at_dialog acda-off || state acda-off
p=$(pane acda-off)
t "control: keys open the Copy confirm" to_copy_confirm "$p" || state acda-off
t "control: Up puts the cursor on Continue" up_to "$p" Continue || state acda-off
tm send-keys -t "$p" Enter
t "control: keys that pick Copy are recorded as COPIED" until_ok 40 grep -qx COPIED "$ACCT_STUB/acda-off.picks" || state acda-off
# the kit, finding the Copy confirm open, goes back and takes Continue
# the stub notes COPIED, then removes its dialog file: wait for that, or it removes the next one written here
t "control: the stub is past its dialog" until_ok 40 not test -e "$ACCT_STUB/acda-off.dialog" || state acda-off
: > "$ACCT_STUB/acda-off.picks"; dialog acda-off $ALL
t "control: the dialog shows a third time" until_ok 40 at_dialog acda-off || state acda-off
t "control: keys open the Copy confirm again" to_copy_confirm "$p" || state acda-off
out=$("$FLEET" account-dialog answer acda-off --mode continue 2>&1)
t "an open Copy confirm is left by Go Back, then Continue" test "$(picks acda-off)" = "open-copy back open-continue CONTINUED " || { echo "$out"; state acda-off; }

# --- (B)
setting continue; login a
out=$(lane acda-run); t "B: a lane launches" has "$out" "OK acda-run" || echo "$out"
t "B: fleet launch started the watcher" until_ok 40 running
s0=$(sid acda-run); p0=$(pane acda-run)
login b; dialog acda-run $ALL
t "B: the running lane gets past it with no human step" until_ok 120 grep -qx CONTINUED "$ACCT_STUB/acda-run.picks"
t "B: Continue only, never Copy" test "$(picks acda-run)" = "open-continue CONTINUED " || state acda-run
t "B: same session and pane" test "$(sid acda-run) $(pane acda-run)" = "$s0 $p0"
t "B: one log line" until_ok 40 bash -c '[ "$(grep -c "account-dialog acda-run: continued" "$1")" = 1 ]' _ "$FLEET_STATE/log/fleet.log"
t "B: the log has no account id or address" not grep -Eq 'acct-|org-|@example' "$FLEET_STATE/log/fleet.log"
# Q1499: route may not answer, but ROUTE's tick and ensure still start the watcher
for v in tick "account-dialog ensure"; do
  tm kill-window -t "=${FLEET_TMUX_SESSION}-bg:account-dialog" >/dev/null 2>&1
  t "B: the watcher is down before route's $v" until_ok 40 not running
  # shellcheck disable=SC2086
  FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" $v >/dev/null 2>&1
  t "B: route's $v starts the watcher" until_ok 40 running
done

# --- (C)
"$FLEET" stop acda-run >/dev/null 2>&1; : > "$ACCT_STUB/acda-run.picks"; dialog acda-run $ALL
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" reopen acda-run 2>&1); rc=$?  # Q1499: the launch proof still answers for ROUTE
t "C: a resume gets past the dialog and the reopen succeeds" test "$rc" = 0 || echo "$out"
t "C: Continue only, same session" test "$(picks acda-run)|$(sid acda-run)" = "open-continue CONTINUED |$s0" || { echo "--- sid $(sid acda-run), was $s0; reopen said:"; echo "$out"; state acda-run; }

# --- (C2) a resume where Continue is not offered, and the fresh setting where it is
"$FLEET" stop acda-run >/dev/null 2>&1; : > "$ACCT_STUB/acda-run.picks"; dialog acda-run exit login copy
"$FLEET" reopen acda-run >/dev/null 2>&1
t "C2: a resume without Continue is exited by the watcher" until_ok 120 grep -qx exit "$ACCT_STUB/acda-run.picks"
rm -f "$ACCT_STUB/acda-run.dialog"
t "C2: and started fresh" until_ok 160 grep -q "account-dialog acda-run: fresh" "$FLEET_STATE/log/fleet.log"
login a; out=$(lane acda-fr); until_ok 40 running; w0=$(wpid)
: > "$FLEET_ROLES_FILE"; sleep 1.2; setting fresh  # issue #403: a rewrite the watcher reads while the file is empty (two polls)
login b; dialog acda-fr $ALL
t "C2: the fresh setting picks Exit though Continue is offered" until_ok 120 grep -qx exit "$ACCT_STUB/acda-fr.picks"
rm -f "$ACCT_STUB/acda-fr.dialog"
t "C2: and starts it fresh" until_ok 160 grep -q "account-dialog acda-fr: fresh" "$FLEET_STATE/log/fleet.log"
t "C2: Exit only" test "$(picks acda-fr)" = "exit "
t "C2: the watcher outlived the rewrite of roles.toml" bash -c '[ -n "$1" ] && [ "$1" = "$2" ] && kill -0 "$1"' _ "$w0" "$(wpid)"
setting continue

# --- (J)
# a whole copy of the dialog, its cursor on Exit, above a live input box
cat > "$T/copy.txt" <<'COPY'
 This session belongs to another account

 Started as    old@example.com
 Logged in as  new@example.com

 ❯ Exit Claude Code
   Change login
   Copy to new@example.com and continue
   Continue, and don't ask again for old@example.com → new@example.com

 Enter to confirm · Esc to exit

COPY
tm new-window -d -t keep: -n quote "cat $T/copy.txt; printf '❯ '; cat > $T/typed"
qp=$(tm display-message -p -t keep:quote '#{pane_id}')
t "J: the copy is on screen" until_ok 40 shows "$qp" "Exit Claude Code"
jq --arg p "$qp" '."acda-quote" = (."acda-run" | .pane = $p | .name = "acda-quote")' "$R" > "$R.n" && mv "$R.n" "$R"
for m in continue fresh; do  # one full round over the whole roster in each mode, in this process
  setting $m
  until_ok 80 "$FLEET" account-dialog status; "$FLEET" account-dialog check acda-quote > "$T/check.txt" 2>&1
  t "J: $m: a whole copy above an input box is no dialog" grep -qx "dialog none" "$T/check.txt" || cat "$T/check.txt"
  out=$("$FLEET" account-dialog answer acda-quote 2>&1)
  t "J: $m: answer presses nothing on it" has "$out" "no account dialog in its pane"
done
t "J: no key and no reopen for the copy" bash -c '[ ! -s "$1" ] && ! grep -q "account-dialog acda-quote" "$2"' _ "$T/typed" "$FLEET_STATE/log/fleet.log"
setting continue
p1=$(wpid); printf 'account_dialog = \n' > "$FLEET_ROLES_FILE"
t "J: a broken roles.toml reads as off" bash -c '"$1" account-dialog status 2>/dev/null | grep -qx "setting off"' _ "$FLEET"
sleep 2  # four polls: the old code ended on the first
t "J: the watcher outlives a broken roles.toml" bash -c '[ "$1" = "$2" ] && kill -0 "$1"' _ "$(wpid)" "$p1"
setting continue
kill -9 "$p1"
back() { [ "$(wpid)" != "$p1" ] && kill -0 "$(wpid)" && running; }
t "J: a killed watcher is started again by its window" until_ok 80 back
setting off
t "J: the watcher ends when the setting goes off" until_ok 80 not running
t "never Copy, in any lane the kit answered" bash -c 'n=0; for f; do [ -e "$f" ] || continue; n=$((n+1)); ! grep -qx COPIED "$f" || exit 1; done; [ "$n" -gt 0 ]' _ "$ACCT_STUB"/acda-run.picks "$ACCT_STUB"/acda-goal.picks "$ACCT_STUB"/INBOX.picks "$ACCT_STUB"/acda-off.picks

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
