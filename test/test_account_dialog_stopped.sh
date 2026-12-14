#!/usr/bin/env bash
# Tests for issue #374, the login moving in the MIDDLE of a turn: Claude ends the turn with "nothing was sent" and shows
# its account dialog only once a message comes. The watcher sends one message, then answers the dialog as always.
#   (A) off: a stopped lane is left alone; check names the state
#   (B) continue: a running lane gets one message, Continue, and goes on in the same session; the message says to check
#       the real state first
#   (C) a goal lane where Continue is not offered: Exit and a fresh start with the goal set again
#   (D) the move is approved already: the one message is enough, no dialog, no AUTH
#   (E) an account outside the vault: no message at all, one ask to AUTH
#   (F) unsent text in the box: nothing is typed, the text stays
#   (G) the message changes nothing: no second one, one ask to AUTH; a session refused again and again ends at AUTH too
#   (H) DECIDE: no typed message, its StopFailure hook starts the turn, then Continue
#   (I) the line on screen or in the transcript as quoted text: no message
#   (J) the login went back while the dialog was open: it still names the other account; the vault check goes by the
#       accounts' ids, so answer still works, and an account outside the vault is still refused
# Private tmux server, HOME, FLEET_STATE and macsub vault. Stub claude (stubs/claude-account). Every wait is bounded.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${ACCT_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/acds.XXXXXX"); T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Z_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
unset TMUX TMUX_PANE MACSUB_HOME CLAUDE_CONFIG_DIR
export HOME=$T/home FLEET_STATE=$T/state FLEET_TMUX_SOCKET=acds-$$ FLEET_TMUX_SESSION=acds
export FLEET_CLAUDE_HOME=$HOME/.claude FLEET_CLAUDE_BIN=$HERE/stubs/claude-account ACCT_STUB=$T/stub
export FLEET_ROLES_FILE=$T/roles.toml FLEET_ACCOUNT_DIALOG_POLL=0.5 FLEET_PROOF_TIMEOUT=20 FLEET_STOP_WAIT=0 FLEET_ACCOUNT_DIALOG_WOKE=4 FLEET_REWAKE_POLL=0.2
export FLEET_DESK_PASSTHROUGH=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_SIDE_WATCH_SPAWN=0
export FLEET_BG_SESSION=acdsbg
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
gave_up() { jq -e --arg n "$1" '.[$n].gaveUp' "$FLEET_STATE/account-dialog/tries.json"; }
setting() { if [ "$1" = off ]; then : > "$FLEET_ROLES_FILE"; else printf 'account_dialog = "%s"\n' "$1" > "$FLEET_ROLES_FILE"; fi; }
login() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "${2:-$1}" > "$HOME/.claude.json"; }
printf '{"firstStartTime":"2026-01-01T00:00:00Z"}\n' > "$FLEET_CLAUDE_HOME/.claude.json"  # the old leftover a real ~/.claude can hold: never the login
vaulted() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "$1" > "$V/$1.json"; }
lane() { printf 'work on it\n' > "$T/$1.txt"; "$FLEET" launch --dir "$W" "$1" prompt "$T/$1.txt" 2>&1; }  # started under the login of now
dialog() { local n=$1; shift; printf '%s\n' "$*" > "$T/d.$n"; mv "$T/d.$n" "$ACCT_STUB/$n.dialog"; }  # whole at once (#403): the stub reads it once, and an empty one is a dialog with no options
ALL="exit login copy continue"
refuse() { local n=$1; shift; printf '%s\n' "$*" > "$ACCT_STUB/$n.refuse.tmp"; mv "$ACCT_STUB/$n.refuse.tmp" "$ACCT_STUB/$n.refuse"; }
sent() { grep -c . "$ACCT_STUB/$1.sent" 2>/dev/null || true; }
went() { [ -s "$ACCT_STUB/$1.turns" ]; }
L=$FLEET_STATE/log/fleet.log

vaulted a; vaulted b; login a

# --- (A)
setting off; lane acds-off >/dev/null; login b; refuse acds-off $ALL
stopped() { "$FLEET" account-dialog check "$1" | grep -q "^dialog stopped"; }
t "A: check names the state" until_ok 40 stopped acds-off || "$FLEET" account-dialog check acds-off
"$FLEET" tick >/dev/null 2>&1; sleep 1
t "A: nothing was sent with the setting off" test "$(sent acds-off)" = 0 -o ! -e "$ACCT_STUB/acds-off.sent"
out=$("$FLEET" account-dialog answer acds-off --mode continue 2>&1)
t "A: answer --mode continue sends the message and answers the dialog" has "$out" "OK account-dialog acds-off: continued" || echo "$out"
t "A: then check says none" bash -c '"$1" account-dialog check acds-off | grep -qx "dialog none"' _ "$FLEET"

# --- (B)
setting continue; login a; lane acds-run >/dev/null; s0=$(sid acds-run); p0=$(pane acds-run)
t "B: the watcher runs" until_ok 40 running
login b; refuse acds-run $ALL
t "B: the stopped lane goes on with no human step" until_ok 120 went acds-run
t "B: one message" test "$(sent acds-run)" = 1
t "B: it says to check the real state first" grep -q "^typed \[fleet\] .*check the real state" "$ACCT_STUB/acds-run.sent"
t "B: Continue only" test "$(picks acds-run)" = "open-continue CONTINUED "
t "B: same session and pane" test "$(sid acds-run) $(pane acds-run)" = "$s0 $p0"
t "B: the log has the message and the answer, once each" until_ok 40 bash -c '[ "$(grep -c "account-dialog acds-run: sent one message" "$1")" = 1 ] && [ "$(grep -c "account-dialog acds-run: continued" "$1")" = 1 ]' _ "$L" || grep acds-run "$L"

# --- (C)
G=$T/lane.goal.json
"$HERE/../bin/fleet-goal" new "$G" --goal "fix the widget" --report-to ROUTE >/dev/null 2>&1
"$HERE/../bin/fleet-goal" condition "$G" --turns 77 > "$T/cond.txt"
login a; "$FLEET" launch --dir "$W" acds-goal goal "$T/cond.txt" >/dev/null 2>&1
s0=$(sid acds-goal); login b; refuse acds-goal exit login copy
t "C: Exit is picked" until_ok 120 grep -qx exit "$ACCT_STUB/acds-goal.picks"
rm -f "$ACCT_STUB/acds-goal.dialog"
t "C: a fresh start with the goal set again" until_ok 160 grep -q "account-dialog acds-goal: fresh: .*goal set again" "$L" || grep acds-goal "$L"
t "C: a new session, Exit only" bash -c '[ -n "$1" ] && [ "$1" != "$2" ] && [ "$3" = "exit " ]' _ "$(sid acds-goal)" "$s0" "$(picks acds-goal)"

# --- (D)
login a; lane acds-app >/dev/null; login b; refuse acds-app approved
t "D: one message is enough where the move is approved" until_ok 120 went acds-app
sleep 2; t "D: one message, no pick, no AUTH" test "$(sent acds-app)|$(picks acds-app)|$(nasks acds-app)" = "1||0"

# --- (E)
login x; lane acds-unk >/dev/null; login b; refuse acds-unk $ALL
t "E: an unknown account goes to AUTH" until_ok 80 gave_up acds-unk
t "E: asked once" until_ok 40 asked_once acds-unk
t "E: no message was sent" test ! -e "$ACCT_STUB/acds-unk.sent"

# --- (F)
login a; lane acds-draft >/dev/null; login b; refuse acds-draft draft $ALL; sleep 5
t "F: unsent text: nothing typed, the text stays" bash -c '[ ! -e "$1" ] && [ "$2" = 0 ]' _ "$ACCT_STUB/acds-draft.sent" "$(tm capture-pane -p -t "$(pane acds-draft)" | grep -qx "❯ draft"; echo $?)" || tm capture-pane -p -t "$(pane acds-draft)"
t "F: AUTH hears once that the box is in the way" until_ok 80 asked_once acds-draft
tm send-keys -t "$(pane acds-draft)" C-k
t "F: once the box is empty it goes on" until_ok 120 went acds-draft

# --- (G)
login a; lane acds-mute >/dev/null; lane acds-again >/dev/null; login b; refuse acds-mute mute; refuse acds-again again
t "G: a message that changes nothing ends at AUTH" until_ok 160 gave_up acds-mute
t "G: asked once, one message" until_ok 40 asked_once acds-mute
sleep 2; t "G: and no second message" test "$(sent acds-mute)" = 1
t "G: refused again and again ends at AUTH" until_ok 240 gave_up acds-again
sleep 2; t "G: after three messages" test "$(sent acds-again)" = 3 || sent acds-again

# --- (H)
login a; "$FLEET" desks up --no-proof --dir "$W" --only decide > "$T/desks.txt" 2>&1
s0=$(sid DECIDE); login b; refuse DECIDE $ALL
t "H: DECIDE goes on" until_ok 160 went DECIDE || { cat "$T/desks.txt"; tail -5 "$L"; }
t "H: by its hook, nothing typed" bash -c '[ "$(grep -c . "$1")" = 1 ] && grep -q "^hook .*ask the human" "$1"' _ "$ACCT_STUB/DECIDE.sent" || cat "$ACCT_STUB/DECIDE.sent"
t "H: Continue only, same session" test "$(picks DECIDE)|$(sid DECIDE)" = "open-continue CONTINUED |$s0"

# --- (I)
login a; lane acds-quote >/dev/null; login b
Q="This session belongs to another account, so nothing was sent. Send a message to choose which account to use."
jq -nc --arg q "$Q stored_login_refused" '{type:"user",uuid:"q1",message:{role:"user",content:$q}}, {type:"assistant",uuid:"q2",message:{role:"assistant",model:"m",content:[{type:"text",text:$q}]}}' >> "$FLEET_CLAUDE_HOME/projects/slug/$(sid acds-quote).jsonl"
sleep 3
t "I: quoted text is not the state" bash -c '"$1" account-dialog check acds-quote | grep -qx "dialog none" && ! grep -q "account-dialog acds-quote" "$2"' _ "$FLEET" "$L"
# --- (J)
setting off; login a; lane acds-back >/dev/null; lane acds-backx >/dev/null
login b; dialog acds-back $ALL; dialog acds-backx $ALL
t "J: the dialog is open under the other login" until_ok 60 at_dialog acds-back
t "J: and on the second lane" until_ok 60 at_dialog acds-backx
login a; s0=$(sid acds-back); out=$("$FLEET" account-dialog check acds-back 2>&1)
t "J: check allows it after the swap back" has "$out" "answer would press keys now" || echo "$out"
out=$("$FLEET" account-dialog answer acds-back --mode continue 2>&1)
t "J: answer continues it, same session" test "$(picks acds-back)|$(sid acds-back)" = "open-continue CONTINUED |$s0" || echo "$out"
login x; out=$("$FLEET" account-dialog answer acds-backx --mode continue 2>&1)
t "J: signed in to an account outside the vault: no key" test -z "$(picks acds-backx)" || echo "$out"

t "never Copy" not grep -lx COPIED "$ACCT_STUB"/*.picks

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
