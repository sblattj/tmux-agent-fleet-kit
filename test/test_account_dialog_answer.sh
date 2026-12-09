#!/usr/bin/env bash
# Tests for issue #374: after a Claude login change between the owner's own macsub accounts no lane stays at Claude's
# 'This session belongs to another account' dialog, running or resumed, with no human step.
#   (A) off (the default): the dialog is left alone, no watcher runs, a resume still fails its proof naming AUTH
#   (B) continue, a running lane: the watcher, started by fleet launch, picks Continue; same session and pane; never Copy
#   (the accounts here have no personal gmail address, so Copy is never the kit's pick; test_account_dialog_copy.sh (E)
#   covers the gmail pair, where Copy is the default)
#   (C) continue, a resumed lane: the launch proof itself gets past it and fleet reopen succeeds
#   (C2) a resume where Continue is not offered; the fresh setting, with roles.toml empty for a moment while it is
#       rewritten (issue #403): the same watcher goes on and takes the dialog
#   (D) an account outside the vault, another organization, no vault: no key at all, one ask to AUTH
#   (E) Continue not offered: Exit, then a fresh start from a new handoff, the goal set again, and a note in the inbox
#   (F) an active goal whose goal file is gone: not exited, AUTH asked
#   (G) the dialog takes no key: three tries, then one ask to AUTH
#   (H) a desk goes back through fleet desks up, into its own window
#   (I) the one-lane verb works with the setting off, and only for the human, ROUTE and AUTH
#   (K) every desk, ROUTE and AUTH included, and four workers stop at once: with no Claude awake and no fleet command run,
#       the watcher gets each past it by Continue, one lane at a time, AUTH, ROUTE and DECIDE first; nobody is restarted
#   (J) a whole copy of the dialog above an input box gets no key; the watcher outlives a broken roles.toml and a kill,
#       and ends when the setting goes off
#   control: the stub records a Copy when Copy is what the keys pick, so "never Copy" can fail
# Private tmux server, HOME, FLEET_STATE and macsub vault. Stub claude (stubs/claude-account). Every wait is bounded.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${ACCT_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/acda.XXXXXX"); T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Z_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
unset TMUX TMUX_PANE MACSUB_HOME CLAUDE_CONFIG_DIR
export HOME=$T/home FLEET_STATE=$T/state FLEET_TMUX_SOCKET=acda-$$ FLEET_TMUX_SESSION=acda
export FLEET_CLAUDE_HOME=$HOME/.claude FLEET_CLAUDE_BIN=$HERE/stubs/claude-account ACCT_STUB=$T/stub
export FLEET_ROLES_FILE=$T/roles.toml FLEET_ACCOUNT_DIALOG_POLL=0.5 FLEET_PROOF_TIMEOUT=20 FLEET_STOP_WAIT=0
export FLEET_DESK_PASSTHROUGH=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_SIDE_WATCH_SPAWN=0
export FLEET_BG_SESSION=acdabg
W=$T/work; V=$HOME/.macsub/accounts; R=$FLEET_STATE/roster.json
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$V" "$W" "$ACCT_STUB"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  if [ -n "${ACCT_KEEP:-}" ]; then echo "kept $T"; else rm -rf "${T:?}"; fi
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm new-session -d -s keep -x 160 -y 50 "sleep 100000"

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
not() { ! "$@"; }
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R"; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
picks() { cat "$ACCT_STUB/$1.picks" 2>/dev/null | tr '\n' ' '; }
nasks() { cat "$FLEET_STATE"/inbox/*.jsonl 2>/dev/null | grep -F "$1: Claude account dialog" -c; }
asked_once() { [ "$(nasks "$1")" = 1 ]; }
shows() { tm capture-pane -p -t "$1" | grep -qF -- "$2"; }
at_dialog() { shows "$(pane "$1")" "belongs to another account"; }
running() { "$FLEET" account-dialog status | grep -qx "watcher running"; }
wpid() { cat "$FLEET_STATE/account-dialog/run.pid"; }
gave_up() { jq -e --arg n "$1" '.[$n].gaveUp' "$FLEET_STATE/account-dialog/tries.json"; }
setting() { if [ "$1" = off ]; then : > "$FLEET_ROLES_FILE"; else printf 'account_dialog = "%s"\n' "$1" > "$FLEET_ROLES_FILE"; fi; }
login() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "${2:-$1}" > "$FLEET_CLAUDE_HOME/.claude.json"; }
vaulted() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "$1" > "$V/$1.json"; }
lane() { printf 'work on it\n' > "$T/$1.txt"; "$FLEET" launch --dir "$W" "$1" prompt "$T/$1.txt" 2>&1; }  # started under the login of now
dialog() { local n=$1; shift; printf '%s\n' "$*" > "$T/d.$n"; mv "$T/d.$n" "$ACCT_STUB/$n.dialog"; }  # whole at once (#403): the stub reads it once, and an empty one is a dialog with no options
ALL="exit login copy continue"

vaulted a; vaulted b; login a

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
for r in route auth; do
  out2=$(FLEET_ROLE=$r FLEET_NAME=x "$FLEET" account-dialog answer acda-off 2>&1)
  t "I: role $r is let through (to the off setting)" has "$out2" "the setting is off"
done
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
dialog acda-off $ALL; until_ok 40 at_dialog acda-off
p=$(pane acda-off); tm send-keys -t "$p" Down; sleep 0.3; tm send-keys -t "$p" Down; sleep 0.3; tm send-keys -t "$p" Enter
until_ok 40 shows "$p" "Copy this session to"; sleep 0.8; tm send-keys -t "$p" Up; sleep 0.3; tm send-keys -t "$p" Enter
t "control: keys that pick Copy are recorded as COPIED" until_ok 40 grep -qx COPIED "$ACCT_STUB/acda-off.picks"
# the kit, finding the Copy confirm open, goes back and takes Continue
: > "$ACCT_STUB/acda-off.picks"; dialog acda-off $ALL; until_ok 40 at_dialog acda-off
tm send-keys -t "$p" Down; sleep 0.3; tm send-keys -t "$p" Down; sleep 0.3; tm send-keys -t "$p" Enter
until_ok 40 shows "$p" "Copy this session to"
out=$("$FLEET" account-dialog answer acda-off --mode continue 2>&1)
t "an open Copy confirm is left by Go Back, then Continue" test "$(picks acda-off)" = "open-copy back open-continue CONTINUED " || picks acda-off

# --- (B)
setting continue; login a
out=$(lane acda-run); t "B: a lane launches" has "$out" "OK acda-run" || echo "$out"
t "B: fleet launch started the watcher" until_ok 40 running
s0=$(sid acda-run); p0=$(pane acda-run)
login b; dialog acda-run $ALL
t "B: the running lane gets past it with no human step" until_ok 120 grep -qx CONTINUED "$ACCT_STUB/acda-run.picks"
t "B: Continue only, never Copy" test "$(picks acda-run)" = "open-continue CONTINUED "
t "B: same session and pane" test "$(sid acda-run) $(pane acda-run)" = "$s0 $p0"
t "B: one log line" until_ok 40 bash -c '[ "$(grep -c "account-dialog acda-run: continued" "$1")" = 1 ]' _ "$FLEET_STATE/log/fleet.log"
t "B: the log has no account id or address" not grep -Eq 'acct-|org-|@example' "$FLEET_STATE/log/fleet.log"

# --- (C)
"$FLEET" stop acda-run >/dev/null 2>&1; : > "$ACCT_STUB/acda-run.picks"; dialog acda-run $ALL
out=$("$FLEET" reopen acda-run 2>&1); rc=$?
t "C: a resume gets past the dialog and the reopen succeeds" test "$rc" = 0 || echo "$out"
t "C: Continue only, same session" test "$(picks acda-run)|$(sid acda-run)" = "open-continue CONTINUED |$s0"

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
t "never Copy, in any lane the kit answered" not grep -lx COPIED "$ACCT_STUB"/acda-run.picks "$ACCT_STUB"/acda-goal.picks "$ACCT_STUB"/INBOX.picks "$ACCT_STUB"/acda-off.picks

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
