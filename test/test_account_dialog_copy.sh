#!/usr/bin/env bash
# End-to-end tests for 'fleet account-dialog' copy mode and --all sweep:
#   (A) answer NAME --mode copy (with roles.toml off): presses 'Copy to <account> and continue', backs out if
#       'Continue this session as ...?' ('don't ask again') confirm is open, confirms Copy, never sets don't-ask-again,
#       and updates roster session_id + launch.json to the copied session id.
#   (B) roster follow-up on the copied session: fleet tick prints no 'WARN session changed' and no 'WARN account';
#       goal-rearm (both explicit fleet goal-rearm and automatic re-arm of an answer queued while stuck at the dialog)
#       sets /goal on the copied session; fleet park compacts the copied transcript; fleet reopen resumes the copied
#       session under the new account with no dialog.
#   (C) answer --all --mode copy (for macsub's account swap): sweeps every live Claude lane, desks first (including
#       --no-proof desks whose roster pid is the wrapper shell), adopts an already-forked session, skips idle lanes
#       with no dialog without failing, and exits 0 on a second pass when nothing needs an answer.
#   (D) roles.toml account_dialog = "copy": watcher copies running workers and DECIDE (via its StopFailure hook),
#       resume proof copies on fleet reopen and fleet desks restart, fallback to fresh when Copy is not offered, and
#       nofork failure hands over to AUTH.
#   (E) Copy only between two personal gmail accounts: under account_dialog = "copy" a work -> gmail and a
#       gmail -> work pair never get Copy (fresh instead), --mode copy on a work pair does fresh too; under
#       account_dialog = "continue" a gmail -> gmail pair gets Copy (the default), a typed --mode fresh is kept.
# Private tmux server, temp HOME, FLEET_STATE and macsub vault. Stub claude (stubs/claude-account). Every wait bounded.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${ACCT_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/acdc.XXXXXX"); T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Z_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
unset TMUX TMUX_PANE MACSUB_HOME CLAUDE_CONFIG_DIR
export HOME=$T/home FLEET_STATE=$T/state FLEET_TMUX_SOCKET=acdc-$$ FLEET_TMUX_SESSION=acdc
export FLEET_CLAUDE_HOME=$HOME/.claude FLEET_CLAUDE_BIN=$HERE/stubs/claude-account ACCT_STUB=$T/stub
export FLEET_ROLES_FILE=$T/roles.toml FLEET_ACCOUNT_DIALOG_POLL=0.5 FLEET_PROOF_TIMEOUT=20 FLEET_STOP_WAIT=0
export FLEET_ACCOUNT_DIALOG_WOKE=4 FLEET_ACCOUNT_DIALOG_COPY_WAIT=2 FLEET_REWAKE_POLL=0.2
export FLEET_GOAL_REARM_POLL=0.2 FLEET_GOAL_REARM_NOW_WAIT=15 FLEET_COMPACT_WAIT=15 FLEET_COMPACT_POLL=0.2
export FLEET_DESK_PASSTHROUGH=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_SIDE_WATCH_SPAWN=0
export FLEET_BG_SESSION=acdcbg
W=$T/work; V=$HOME/.macsub/accounts; R=$FLEET_STATE/roster.json; L=$FLEET_STATE/log/fleet.log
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
shows() { tm capture-pane -p -t "$1" | grep -qF -- "$2"; }
at_dialog() { shows "$(pane "$1")" "belongs to another account"; }
running() { "$FLEET" account-dialog status | grep -qx "watcher running"; }
gave_up() { jq -e --arg n "$1" '.[$n].gaveUp' "$FLEET_STATE/account-dialog/tries.json"; }
setting() { if [ "$1" = off ]; then : > "$FLEET_ROLES_FILE"; else printf 'account_dialog = "%s"\n' "$1" > "$FLEET_ROLES_FILE"; fi; }
# accounts a and b are personal gmail ones, w and x are work ones (domain built at run time: test_privacy.sh refuses the
# literal at-gmail string in the repo)
dom() { case $1 in w|x) echo example.com ;; *) echo gmail.com ;; esac; }
login() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s","emailAddress":"u%s@%s"}}\n' "$1" "${2:-$1}" "$1" "$(dom "$1")" > "$HOME/.claude.json"; }
printf '{"firstStartTime":"2026-01-01T00:00:00Z"}\n' > "$FLEET_CLAUDE_HOME/.claude.json"  # the old leftover a real ~/.claude can hold: never the login
vaulted() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s","emailAddress":"u%s@%s"}}\n' "$1" "$1" "$1" "$(dom "$1")" > "$V/$1.json"; }
lane() { printf 'work on it\n' > "$T/$1.txt"; "$FLEET" launch --dir "$W" "$1" prompt "$T/$1.txt" 2>&1; }
dialog() { local n=$1; shift; printf '%s\n' "$*" > "$T/d.$n"; mv "$T/d.$n" "$ACCT_STUB/$n.dialog"; }
refuse() { local n=$1; shift; printf '%s\n' "$*" > "$ACCT_STUB/$n.refuse.tmp"; mv "$ACCT_STUB/$n.refuse.tmp" "$ACCT_STUB/$n.refuse"; }
went() { [ -s "$ACCT_STUB/$1.turns" ]; }
ALL="exit login copy continue"

vaulted a; vaulted b; vaulted w; vaulted x; login a
setting off

# --- (A) answer NAME --mode copy (including backing out of an open Continue confirm, never setting don't-ask-again)
G=$T/one.goal.json
"$HERE/../bin/fleet-goal" new "$G" --goal "ship copy mode" --report-to ROUTE >/dev/null 2>&1
"$HERE/../bin/fleet-goal" condition "$G" --turns 55 > "$T/one.cond.txt"
out=$("$FLEET" launch --dir "$W" acdc-one goal "$T/one.cond.txt" 2>&1)
t "A: goal lane launches" has "$out" "OK acdc-one" || echo "$out"
s0=$(sid acdc-one); p0=$(pane acdc-one)
login b; dialog acdc-one $ALL
t "A: dialog opens on acdc-one" until_ok 40 at_dialog acdc-one
# Open the Continue ("don't ask again") confirm first to prove --mode copy backs out of it
tm send-keys -t "$p0" Down; sleep 0.2; tm send-keys -t "$p0" Down; sleep 0.2; tm send-keys -t "$p0" Down; sleep 0.2; tm send-keys -t "$p0" Enter
t "A: Continue confirm is open" until_ok 40 shows "$p0" "Continue this session as"
out=$("$FLEET" account-dialog answer acdc-one --mode copy 2>&1); rc=$?
s1=$(sid acdc-one)
t "A: answer --mode copy exits 0 and reports copied" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "^OK account-dialog acdc-one: copied ("' _ "$rc" "$out" || echo "$out"
t "A: backed out of Continue confirm, then picked Copy" test "$(picks acdc-one)" = "open-continue back open-copy COPIED " || echo "picks=$(picks acdc-one)"
t "A: never set don't-ask-again" test ! -e "$ACCT_STUB/acdc-one.dont_ask_again"
t "A: roster adopted new session id in same pane" bash -c '[ -n "$1" ] && [ "$1" != "$2" ] && [ "$3" = "$4" ]' _ "$s1" "$s0" "$(pane acdc-one)" "$p0"
t "A: launch.json sessionId updated to new session id" test "$(jq -r .sessionId "$FLEET_STATE/launch/acdc-one.launch.json")" = "$s1"
t "A: copied transcript exists with session-owner acct-b" grep -q '"acct-b"' "$FLEET_CLAUDE_HOME/projects/slug/$s1.jsonl"

# --- (B) fleet tick, goal-rearm, park (with /compact) and reopen all follow the new session id
tick_out=$("$FLEET" tick --no-hooks 2>&1)
t "B: fleet tick has no session-changed or account warning" bash -c '! printf "%s" "$1" | grep -Eq "WARN (session changed|account)"' _ "$tick_out" || echo "$tick_out"

# Simulate the goal ending on GOAL WAIT, an answer arriving while stuck on another dialog, and --mode copy auto-rearming
login a
printf '{"type":"attachment","attachment":{"type":"goal_status","met":true,"condition":"done wait"}}\n' >> "$FLEET_CLAUDE_HOME/projects/slug/$s1.jsonl"
mkdir -p "$FLEET_STATE/goal-wait"
jq -nc --arg g "$G" '{lane:"acdc-one",goal:$g,calls:["Q9"],at:"2026-12-09T18:00:00Z",reportTo:"ROUTE"}' > "$FLEET_STATE/goal-wait/acdc-one.json"
dialog acdc-one $ALL
t "B: second dialog opens on acdc-one" until_ok 40 at_dialog acdc-one
mkdir -p "$FLEET_STATE/inbox"
printf '{"id":"m-q9","at":"2026-12-09T18:01:00Z","from":"DECIDE","to":"acdc-one","text":"[answer Q9] proceed"}\n' >> "$FLEET_STATE/inbox/acdc-one.jsonl"
out=$("$FLEET" account-dialog answer acdc-one --mode copy 2>&1)
s2=$(sid acdc-one)
t "B: second copy moved roster to s2" bash -c '[ -n "$1" ] && [ "$1" != "$2" ]' _ "$s2" "$s1" || echo "$out"
t "B: queued goal-wait marker re-armed automatically onto s2" until_ok 80 test ! -e "$FLEET_STATE/goal-wait/acdc-one.json"
t "B: s2 transcript received Goal set:" until_ok 40 grep -q "Goal set:.*$G" "$FLEET_CLAUDE_HOME/projects/slug/$s2.jsonl"

# Explicit fleet goal-rearm also works directly on s2
out=$("$FLEET" goal-rearm acdc-one --turns 44 2>&1); rc=$?
t "B: explicit fleet goal-rearm succeeds on copied session" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "OK goal-rearm acdc-one"' _ "$rc" "$out" || echo "$out"
t "B: explicit re-arm turn bound landed in s2 transcript" grep -q "stop after 44 turns" "$FLEET_CLAUDE_HOME/projects/slug/$s2.jsonl"

# fleet park (WITH /compact) and fleet reopen work on s2
out=$("$FLEET" park acdc-one 2>&1); rc=$?
t "B: fleet park (with /compact) succeeds on copied session" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "OK compacted acdc-one"' _ "$rc" "$out" || echo "$out"
t "B: roster resume line names s2" has "$(jq -r '."acdc-one".resume' "$R")" "--resume $s2"
out=$("$FLEET" reopen acdc-one 2>&1); rc=$?
t "B: fleet reopen resumes s2 cleanly with no dialog" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "session=$3"' _ "$rc" "$out" "$s2" || echo "$out"
"$FLEET" stop acdc-one >/dev/null 2>&1

# --- (C) answer --all --mode copy (desks first, --no-proof desks, already-copied lane, refused turn, idle lane)
login b
"$FLEET" desks up --no-proof --dir "$W" --only route,decide,auth,outbox > "$T/desks.txt" 2>&1
lane acdc-w1 >/dev/null
lane acdc-w2 >/dev/null
lane acdc-pre >/dev/null
lane acdc-idle >/dev/null
ALL_MOVED="AUTH ROUTE DECIDE OUTBOX acdc-pre acdc-w1 acdc-w2"
for n in $ALL_MOVED acdc-idle; do eval "old_${n//-/_}=$(sid "$n")"; done

login a
# Manually copy acdc-pre first (like A27 where a pane was already copied before fleet ran)
dialog acdc-pre $ALL; until_ok 40 at_dialog acdc-pre
ppre=$(pane acdc-pre); tm send-keys -t "$ppre" Down; sleep 0.2; tm send-keys -t "$ppre" Down; sleep 0.2; tm send-keys -t "$ppre" Enter
until_ok 40 shows "$ppre" "Copy this session to"; sleep 0.7; tm send-keys -t "$ppre" Up; sleep 0.2; tm send-keys -t "$ppre" Enter
until_ok 40 grep -qx COPIED "$ACCT_STUB/acdc-pre.picks"
t "C: acdc-pre starts with swapped session not yet in roster" test "$(sid acdc-pre)" = "$old_acdc_pre"

: > "$ACCT_STUB/all.order"
for n in AUTH ROUTE DECIDE OUTBOX acdc-w1; do dialog "$n" $ALL; done
for n in AUTH ROUTE DECIDE OUTBOX acdc-w1; do until_ok 40 at_dialog "$n"; done
refuse acdc-w2 $ALL
until_ok 40 bash -c '"$1" account-dialog check acdc-w2 | grep -q "^dialog stopped"' _ "$FLEET"

check_all=$("$FLEET" account-dialog check --all 2>&1); crc=$?
t "C: check --all exits 0 when live lanes need keys" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "== AUTH =="' _ "$crc" "$check_all" || echo "$check_all"

out=$(env -u FLEET_ROLE -u FLEET_NAME "$FLEET" account-dialog answer --all --mode copy 2>&1); rc=$?
t "C: answer --all --mode copy exits 0" test "$rc" = 0 || echo "$out"
for n in $ALL_MOVED; do
  eval "prev=\$old_${n//-/_}"
  t "C: $n adopted its new copied session id" bash -c '[ -n "$1" ] && [ "$1" != "$2" ]' _ "$(sid "$n")" "$prev" || echo "$n: $(sid "$n") vs $prev ($out)"
done
t "C: idle lane with no dialog kept its session untouched" test "$(sid acdc-idle)" = "$old_acdc_idle"
t "C: desks answered in AUTH, ROUTE, DECIDE, OUTBOX order before workers" bash -c '
  got=$(awk "\$2==\"COPIED\"{printf \"%s \", \$1}" "$1")
  [ "$got" = "AUTH ROUTE DECIDE OUTBOX acdc-w1 acdc-w2 " ]
' _ "$ACCT_STUB/all.order" || cat "$ACCT_STUB/all.order"
t "C: refused-turn worker acdc-w2 nudged and went on" until_ok 40 went acdc-w2
t "C: fleet tick after --all has zero session-changed warnings" bash -c '! "$1" tick --no-hooks 2>&1 | grep -q "WARN session changed"' _ "$FLEET"

out2=$("$FLEET" account-dialog answer --all --mode copy 2>&1); rc2=$?
t "C: second answer --all with no dialogs exits 0 cleanly" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "OK account-dialog --all: no live Claude lane needed an answer"' _ "$rc2" "$out2" || echo "$out2"

# --- (D) roles.toml account_dialog = "copy": watcher, DECIDE StopFailure hook, reopen proof, desks restart, fallback & nofork
setting copy
"$FLEET" account-dialog ensure >/dev/null 2>&1
t "D: watcher runs under account_dialog = copy" until_ok 40 running

# Stop previous DECIDE and launch DECIDE while account_dialog = copy so its StopFailure hook sees the setting
login a
"$FLEET" stop DECIDE >/dev/null 2>&1
"$FLEET" desks up --no-proof --dir "$W" --only decide >/dev/null 2>&1
lane acdc-watch >/dev/null
sw0=$(sid acdc-watch); sd0=$(sid DECIDE)
login b
dialog acdc-watch exit login copy   # 3-option dialog (Continue not offered at all)
refuse DECIDE $ALL
t "D: watcher copies 3-option worker and updates roster" until_ok 120 bash -c '[ "$(jq -r ".\"acdc-watch\".session_id" "$1")" != "$2" ]' _ "$R" "$sw0"
t "D: DECIDE goes on via StopFailure hook and copies to new session" until_ok 160 bash -c '[ -s "$1" ] && [ "$(jq -r ".DECIDE.session_id" "$2")" != "$3" ]' _ "$ACCT_STUB/DECIDE.turns" "$R" "$sd0"

# Resume proof on fleet reopen under account_dialog = copy
sr0=$(sid acdc-watch)
"$FLEET" stop acdc-watch >/dev/null 2>&1
login a; dialog acdc-watch $ALL
out=$("$FLEET" reopen acdc-watch 2>&1); rc=$?
sr1=$(sid acdc-watch)
t "D: fleet reopen proof copies at dialog and exits 0 with new session" bash -c '[ "$1" = 0 ] && [ "$2" != "$3" ] && printf "%s" "$4" | grep -q "session=$2"' _ "$rc" "$sr1" "$sr0" "$out" || echo "$out"

# fleet desks restart OUTBOX when resumed OUTBOX hits the account dialog under account_dialog = copy
so0=$(sid OUTBOX)
login b; dialog OUTBOX $ALL
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
so1=$(sid OUTBOX)
t "D: fleet desks restart succeeds when proof copies OUTBOX to new session" bash -c '[ "$1" = 0 ] && [ "$2" != "$3" ] && grep -q "ROLE-CURRENT ok" "$4"' _ "$rc" "$so1" "$so0" "$FLEET_STATE/log/desk-restart-OUTBOX.log" || { echo "$out"; tail -10 "$FLEET_STATE/log/desk-restart-OUTBOX.log"; }

# Fallback to fresh when Copy is not offered (e.g. [exit, login] only), never setting don't-ask-again
login b; lane acdc-nocopy >/dev/null; snc0=$(sid acdc-nocopy)
login a; dialog acdc-nocopy exit login
t "D: when Copy is not offered, copy mode exits and starts fresh" until_ok 160 grep -q "account-dialog acdc-nocopy: fresh:" "$L"
rm -f "$ACCT_STUB/acdc-nocopy.dialog"
t "D: fresh fallback moved acdc-nocopy to a new session" test "$(sid acdc-nocopy)" != "$snc0"

# nofork failure hands over to AUTH after MAX_FAILS
login a; lane acdc-nofork >/dev/null
login b; dialog acdc-nofork exit login copy nofork
t "D: Copy that fails to register a new session id gives up to AUTH" until_ok 120 gave_up acdc-nofork

# --- (E) Copy only between two personal gmail accounts (still account_dialog = "copy" here)
login w; lane acdc-work >/dev/null; sk0=$(sid acdc-work)
login b; dialog acdc-work $ALL
t "E: work -> gmail under copy: no Copy, the lane starts fresh" until_ok 160 grep -q "account-dialog acdc-work: fresh:" "$L"
rm -f "$ACCT_STUB/acdc-work.dialog"
t "E: work -> gmail: never picked Copy" bash -c 'grep -qx exit "$1" && ! grep -Eq "^(open-copy|COPIED)$" "$1"' _ "$ACCT_STUB/acdc-work.picks" || echo "picks=$(picks acdc-work)"
t "E: work -> gmail: fresh moved it to a new session" test "$(sid acdc-work)" != "$sk0"

login a; lane acdc-g2w >/dev/null; sg0=$(sid acdc-g2w)
login x; dialog acdc-g2w $ALL
t "E: gmail -> work under copy: no Copy, the lane starts fresh" until_ok 160 grep -q "account-dialog acdc-g2w: fresh:" "$L"
rm -f "$ACCT_STUB/acdc-g2w.dialog"
t "E: gmail -> work: never picked Copy" bash -c 'grep -qx exit "$1" && ! grep -Eq "^(open-copy|COPIED)$" "$1"' _ "$ACCT_STUB/acdc-g2w.picks" || echo "picks=$(picks acdc-g2w)"

setting off
until_ok 80 bash -c '! "$1" account-dialog status | grep -qx "watcher running"' _ "$FLEET"
login w; lane acdc-wx >/dev/null
login x; dialog acdc-wx $ALL
t "E: dialog opens on acdc-wx (setting off)" until_ok 40 at_dialog acdc-wx
out=$("$FLEET" account-dialog check acdc-wx 2>&1)
t "E: check says Copy is not used for a work pair" has "$out" "copy not used: the accounts are not two personal gmail ones" || echo "$out"
out=$("$FLEET" account-dialog answer acdc-wx --mode copy 2>&1); rc=$?
t "E: --mode copy on a work pair starts fresh, never Copy" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "^OK account-dialog acdc-wx: fresh" && ! grep -Eq "^(open-copy|COPIED)$" "$3"' _ "$rc" "$out" "$ACCT_STUB/acdc-wx.picks" || { echo "$out"; echo "picks=$(picks acdc-wx)"; }
rm -f "$ACCT_STUB/acdc-wx.dialog"

login a; lane acdc-gg >/dev/null; sgg0=$(sid acdc-gg)
login b; dialog acdc-gg $ALL
t "E: dialog opens on acdc-gg (setting off)" until_ok 40 at_dialog acdc-gg
out=$("$FLEET" account-dialog check acdc-gg 2>&1)
t "E: check says Copy is the default for a gmail pair" has "$out" "copy the default: both accounts are personal gmail" || echo "$out"
out=$("$FLEET" account-dialog answer acdc-gg --mode fresh 2>&1); rc=$?
t "E: a typed --mode fresh on a gmail pair is kept as asked, no Copy" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "^OK account-dialog acdc-gg: fresh" && ! grep -Eq "^(open-copy|COPIED)$" "$3"' _ "$rc" "$out" "$ACCT_STUB/acdc-gg.picks" || { echo "$out"; echo "picks=$(picks acdc-gg)"; }
rm -f "$ACCT_STUB/acdc-gg.dialog"

setting continue
login a; lane acdc-gc >/dev/null; sgc0=$(sid acdc-gc)
login b; dialog acdc-gc $ALL
t "E: gmail -> gmail under continue: the watcher picks Copy (the default)" until_ok 160 bash -c '[ "$(jq -r ".\"acdc-gc\".session_id" "$1")" != "$2" ]' _ "$R" "$sgc0"
t "E: gmail -> gmail under continue: Copy, not Continue" bash -c 'grep -qx COPIED "$1" && ! grep -qx CONTINUED "$1"' _ "$ACCT_STUB/acdc-gc.picks" || echo "picks=$(picks acdc-gc)"
rm -f "$ACCT_STUB/acdc-gc.dialog"

t "never set don't-ask-again in any lane" bash -c '! compgen -G "$1/*.dont_ask_again" >/dev/null' _ "$ACCT_STUB"
t "log contains no account id or email address" not grep -Eq 'acct-|org-|@example|gmail\.com' "$L"

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
