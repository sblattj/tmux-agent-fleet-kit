#!/usr/bin/env bash
# Tests for issue #378: a lane or desk that stopped on Claude's usage limit goes on by itself once an account works.
#   (A) off (the default): no watcher, no key, the dialog stays
#   (B) the limit is still on: the watcher runs and sends nothing
#   (C) the limit reset: a goal lane, a plain lane, a lane with no dialog and a desk each get one Esc at most and one
#       continue line that says to check the real state first; nothing is picked, nothing is lost, the goal goes on
#   (D) the wakes are staggered
#   (E) unsent text in the box is never submitted, and ROUTE hears it once; the lane goes on once the box is empty
#   (F) a dialog that takes no key, or offers no Esc: left alone, one line to ROUTE
#   (G) the login changed to an account that works: the limit dialog, then the account dialog, then the lane goes on
#   (H) the login changed to an account that is blocked too: one lane finds out, the others are not woken
#   (I) DECIDE never gets typed text: Esc, then one inbox line
#   control: the stub records a pick when Enter or a digit reaches the dialog, so "nothing was picked" can fail
# Private tmux server, HOME, FLEET_STATE and macsub vault. Stub claude (stubs/claude-limit). Every wait is bounded.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${LIM_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/limr.XXXXXX"); T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Z_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE MACSUB_HOME CLAUDE_CONFIG_DIR
export HOME=$T/home FLEET_STATE=$T/state FLEET_TMUX_SOCKET=limr-$$ FLEET_TMUX_SESSION=limr
export FLEET_CLAUDE_HOME=$HOME/.claude FLEET_CLAUDE_BIN=$HERE/stubs/claude-limit LIM_STUB=$T/stub
export FLEET_ROLES_FILE=$T/roles.toml FLEET_ACCOUNT_DIALOG_POLL=0.5 FLEET_PROOF_TIMEOUT=20 FLEET_STOP_WAIT=0
export FLEET_NO_DESKS=1 FLEET_DESK_PASSTHROUGH=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_SIDE_WATCH_SPAWN=0
export FLEET_LIMIT_GRACE=0 FLEET_LIMIT_GAP=2 FLEET_LIMIT_REPLY=4 FLEET_LIMIT_STUCK=1
W=$T/work; V=$HOME/.macsub/accounts; R=$FLEET_STATE/roster.json
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$V" "$W" "$LIM_STUB"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  if [ -n "${LIM_KEEP:-}" ]; then echo "kept $T"; else rm -rf "${T:?}"; fi
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm new-session -d -s keep -x 160 -y 50 "sleep 100000"

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
not() { ! "$@"; }
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R"; }
keys() { cat "$LIM_STUB/$1.keys" 2>/dev/null | tr '\n' ' '; }
nturns() { [ "$(grep -c . "$LIM_STUB/$1.turns" 2>/dev/null || true)" = "$2" ]; }
turns() { cat "$LIM_STUB/$1.turns" 2>/dev/null; }
told() { cat "$FLEET_STATE/inbox/ROUTE.jsonl" 2>/dev/null | grep -cF "LIMIT-RESUME $1:"; }
told_once() { [ "$(told "$1")" = 1 ]; }
shows() { tm capture-pane -p -t "$(pane "$1")" | grep -qF -- "$2"; }
at_limit() { shows "$1" "What do you want to do?"; }
running() { "$FLEET" account-dialog status | grep -qx "watcher running"; }
setting() { : > "$FLEET_ROLES_FILE"; for s in "$@"; do printf '%s\n' "$s" >> "$FLEET_ROLES_FILE"; done; }
login() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "$1" > "$FLEET_CLAUDE_HOME/.claude.json"; }
vaulted() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "$1" > "$V/$1.json"; }
block() { printf '%s' "$(( $(date +%s) + ${2:-3600} ))" > "$LIM_STUB/blocked.acct-$1"; }
unblock() { rm -f "$LIM_STUB/blocked.acct-$1"; }
lane() { printf 'work on it\n' > "$T/$1.txt"; "$FLEET" launch --dir "$W" "$1" prompt "$T/$1.txt" 2>&1; }
stop_lanes() { local n; for n in "$@"; do "$FLEET" stop "$n" >/dev/null 2>&1; done; }
checks_first() { local s; s=$(turns "$1" | tail -1); case $s in *"check the real state"*"never repeat"*"can't tell"*) return 0 ;; esac; return 1; }
settle() { sleep "${1:-3}"; }  # only for "nothing happens": the watcher polls every 0.5 s

vaulted a; vaulted b; vaulted c; login a

# --- (A)
setting
block a 6
out=$(lane lim-off); t "A: a lane launches and stops on the limit" until_ok 40 at_limit lim-off || echo "$out"
t "A: no watcher runs" not running
t "A: Claude's own continue is left as it is" bash -c '! grep -rqs autoContinueAtUsageLimit "$1/launch"' _ "$FLEET_STATE"
unblock a; settle 8
t "A: no key was sent, the dialog stays" bash -c '[ -z "$1" ]' _ "$(keys lim-off)"
# control: a digit reaching the dialog is a pick
tm send-keys -t "$(pane lim-off)" 3
t "control: a digit picks an option, and the stub says so" until_ok 20 grep -qx "pick:Upgrade your plan" "$LIM_STUB/lim-off.keys"
stop_lanes lim-off

# --- (B), (C), (D)
setting 'limit_resume = "on"'
G=$T/lim-goal.goal.json
"$HERE/../bin/fleet-goal" new "$G" --goal "work the list" --report-to ROUTE >/dev/null 2>&1
"$HERE/../bin/fleet-goal" condition "$G" > "$T/lim-goal.txt" 2>/dev/null
out=$("$FLEET" launch --dir "$W" lim-goal goal "$T/lim-goal.txt" 2>&1)
t "B: a goal lane launches on a working account" until_ok 40 nturns lim-goal 1 || echo "$out"
rm -f "$LIM_STUB/lim-goal.turns"
block a 30
tm send-keys -t "$(pane lim-goal)" -l "next item"; tm send-keys -t "$(pane lim-goal)" Enter  # its next turn hits the limit
lane lim-plain >/dev/null
touch "$LIM_STUB/lim-nodlg.nodialog"; lane lim-nodlg >/dev/null
printf 'work on it\n' > "$T/lim-desk.txt"; "$FLEET" launch --dir "$W" --role watch WATCH prompt "$T/lim-desk.txt" >/dev/null 2>&1
for n in lim-goal lim-plain WATCH; do t "B: $n stops at the dialog" until_ok 40 at_limit "$n"; done
t "B: fleet launch started the watcher" until_ok 20 running
# Claude Code goes on by itself about a minute after a reset, every lane at once and without the check-first text
own_off() { local f=$FLEET_STATE/launch/$1.settings.json
  jq -e --slurpfile role "$HERE/../roles/$2.claude.json" '.autoContinueAtUsageLimit == false and del(.autoContinueAtUsageLimit) == $role[0]' "$f" >/dev/null \
    && grep -qF -- "--settings $f " "$FLEET_STATE/launch/$1.sh"; }
t "B: Claude's own continue is off in a lane, its role settings stay" own_off lim-plain worker
t "B: and in a desk" own_off WATCH watch
settle 3
t "B: nothing is sent while the limit is on" bash -c '[ -z "$1" ]' _ "$(keys lim-goal)$(keys lim-plain)$(keys WATCH)$(turns lim-nodlg)"
unblock a
for n in lim-goal lim-plain lim-nodlg WATCH; do t "C: $n goes on by itself" until_ok 240 nturns "$n" 1; done
for n in lim-goal lim-plain WATCH; do t "C: $n: one Esc, nothing picked, nothing lost" test "$(keys "$n")" = "esc "; done
for n in lim-goal lim-plain lim-nodlg WATCH; do t "C: $n is told to check the real state first" checks_first "$n" || turns "$n"; done
settle 6
for n in lim-goal lim-plain lim-nodlg WATCH; do t "C: $n was woken once" nturns "$n" 1; done
t "C: the goal goes on after the limit" python3 - "$FLEET_CLAUDE_HOME/projects/slug/$(jq -r '."lim-goal".session_id' "$R").jsonl" <<'PY'
import json, sys
rows = [json.loads(l) for l in open(sys.argv[1])]
last = max(i for i, r in enumerate(rows) if r.get("apiError") == "usage_limit_reached")
assert any((r.get("attachment") or {}).get("type") == "goal_status" for r in rows[last:])
PY
t "D: the wakes are at least 2 s apart" python3 - "$LIM_STUB" <<'PY'
import glob, sys
ts = sorted(float(l.split()[0]) for f in glob.glob(sys.argv[1] + "/*.turns") for l in open(f))
assert len(ts) == 4 and all(b - a >= 1.5 for a, b in zip(ts, ts[1:])), ts
PY
t "C: one log line per wake" bash -c '[ "$(cat "$1"/log/*.log "$1"/*.log 2>/dev/null | grep -c "limit-resume lim-plain: woke")" = 1 ]' _ "$FLEET_STATE"
stop_lanes lim-goal lim-plain lim-nodlg WATCH

# --- (E)
block a 8; echo "half a thought" > "$LIM_STUB/lim-draft.draft"
lane lim-draft >/dev/null; until_ok 40 at_limit lim-draft; sleep 8; unblock a
t "E: ROUTE hears about the unsent text" until_ok 60 told_once lim-draft
settle 4
t "E: the text is still in the box, unsent" shows lim-draft "half a thought"
t "E: no turn ran" test ! -s "$LIM_STUB/lim-draft.turns"
t "E: ROUTE heard it once" told_once lim-draft
tm send-keys -t "$(pane lim-draft)" C-k
t "E: an empty box and the lane goes on" until_ok 80 nturns lim-draft 1
t "E: the draft was never part of it" not grep -q "half a thought" "$LIM_STUB/lim-draft.turns"
stop_lanes lim-draft

# --- (F)
block a 8; touch "$LIM_STUB/lim-deaf.deaf"; echo NOESC > "$LIM_STUB/lim-noesc.menu"
lane lim-deaf >/dev/null; lane lim-noesc >/dev/null; until_ok 40 at_limit lim-noesc; sleep 6; unblock a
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
