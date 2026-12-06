#!/usr/bin/env bash
# Issue #152: fleet launch refuses a worker goal naming 2+ issue/PR refs without --bundle-reason (dry runs too), records
# items and reason in the roster and routing-log.jsonl, fleet ls tags the lane and fleet tick flags a reasonless one.
# Stub CLIs, --no-proof launches, own tmux socket and FLEET_STATE. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
GOALBIN=$HERE/../bin/fleet-goal
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetbundle.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=fleetbundle-$$
export FLEET_TMUX_SESSION=bundlesess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_ROLES_FILE=$T/absent-roles.toml
export FLEET_STOP_WAIT=1
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
eq() { [ "$1" = "$2" ]; }
ROSTER=$FLEET_STATE/roster.json
LOG=$FLEET_STATE/routing-log.jsonl
row() { jq -r --arg n "$1" --arg k "$2" '.[$n] | if has($k) then (.[$k] | tostring) else "<absent>" end' "$ROSTER" 2>/dev/null; }
launch() { # flags... NAME MODE ARG: RC, OUT, ERR
  RC=0; OUT=$("$FLEET" launch --no-proof --cli claude --dir "$T" "$@" 2>"$T/err") || RC=$?; ERR=$(cat "$T/err")
}
mkgoal() { # name goal-text [fleet-goal new flags]: writes $T/<name>.goal.json and $T/<name>.cond.txt
  local n=$1 g=$2; shift 2
  "$GOALBIN" new "$T/$n.goal.json" --goal "$g" --report-to ROUTE "$@" >/dev/null || return 1
  "$GOALBIN" condition "$T/$n.goal.json" --report-to ROUTE --turns 50 > "$T/$n.cond.txt"
}

# ---- the issue's failure case: one lane for 2 of 6 independent issues, no reason: refused with the why
mkgoal B2 "Fix acme/a#1 and acme/b#2"
RC=0; OUT=$("$FLEET" launch --dry-run --cli claude --dir "$T" B2 goal "$T/B2.cond.txt" 2>"$T/err") || RC=$?; ERR=$(cat "$T/err")
t "dry run: a 2-ref goal is refused" eq "$RC" 1
t "dry run: the refusal says why and names the items" has "$ERR" "FAIL bundle: B2 names 2 items (acme/a#1, acme/b#2): one lane per independent item"
t "dry run: the refusal names --bundle-reason" has "$ERR" '--bundle-reason'
t "dry run: nothing printed past the refusal" eq "$OUT" ""
launch B2 goal "$T/B2.cond.txt"
t "real launch: refused" eq "$RC" 1
t "real launch: no roster row" bash -c '[ ! -s "$1" ] || ! jq -e "has(\"B2\")" "$1"' _ "$ROSTER"
t "real launch: no routing-log row" bash -c '! grep -q "\"name\": \"B2\"" "$1" 2>/dev/null' _ "$LOG"

# ---- six independent issues start six lanes (one ref each), each launch passes
for i in 1 2 3 4 5 6; do mkgoal "S$i" "Fix acme/r$i#$i"; done
ok=0
for i in 1 2 3 4 5 6; do launch "S$i" goal "$T/S$i.cond.txt"; [ "$RC" = 0 ] && ok=$((ok+1)); done
t "six one-item goals: six launches pass" eq "$ok" 6
t "a one-item lane's roster row lists its item" eq "$(row S3 items)" '["acme/r3#3"]'
t "routing log: six rows" eq "$(grep -c '"itemCount": 1' "$LOG")" 6

# ---- --bundle-reason overrides, lands in roster, routing log and fleet ls
launch --bundle-reason "both edit lib/x.py" BR goal "$T/B2.cond.txt"
t "--bundle-reason: launch passes" eq "$RC" 0
t "--bundle-reason: roster bundleReason" eq "$(row BR bundleReason)" "both edit lib/x.py"
t "--bundle-reason: roster items" eq "$(row BR items)" '["acme/a#1","acme/b#2"]'
t "--bundle-reason: routing log row" bash -c 'grep "\"name\": \"BR\"" "$1" | grep -q "\"bundleReason\": \"both edit lib/x.py\""' _ "$LOG"
launch --bundle-reason "  " BX goal "$T/B2.cond.txt"
t "control: a blank --bundle-reason is refused" eq "$RC" 1
# the goal file's bundleReason works too
mkgoal GR "Fix acme/a#1 then acme/a#2" --bundle-reason "must land in order"
launch GR goal "$T/GR.cond.txt"
t "goal bundleReason: launch passes" eq "$RC" 0

# ---- split sub-lanes: rating and parent reach the routing log
mkgoal P1 "CLI verb part of acme/big#9" --complexity 4 --parent acme/big#9
launch P1 goal "$T/P1.cond.txt"
t "sub-lane: launch passes" eq "$RC" 0
t "sub-lane: routing log has rating, parent and split" bash -c 'grep "\"name\": \"P1\"" "$1" | grep "\"complexity\": 4" | grep "\"parent\": \"acme/big#9\"" | grep -q "sub-lane of acme/big#9"' _ "$LOG"
mkgoal WH "All of acme/big#9" --complexity 8
launch WH goal "$T/WH.cond.txt"
t "an unsplit item rated 8: logged as needs split" bash -c 'grep "\"name\": \"WH\"" "$1" | grep -q "needs split (rated 8 > 5)"' _ "$LOG"

# ---- prompt mode counts the prompt text; a hand-written condition counts its goal file
printf 'Fix #4 and #5 please.\n' > "$T/p.txt"
launch PR prompt "$T/p.txt"
t "prompt mode: a 2-ref prompt is refused" eq "$RC" 1
printf '/goal Work %s until done; the file wins; or stop after 50 turns\n' "$T/B2.goal.json" > "$T/hand.cond.txt"
launch HC goal "$T/hand.cond.txt"
t "hand-written condition: its goal file is checked" eq "$RC" 1

# ---- fleet ls and fleet tick flag a live lane whose goal was edited into a bundle afterwards
jq '.goal = "Fix acme/r1#1 and acme/r1#7"' "$T/S1.goal.json" > "$T/x" && mv "$T/x" "$T/S1.goal.json"
LS=$("$FLEET" ls 2>&1)
t "fleet ls: the edited lane shows BUNDLED-NO-REASON" bash -c 'printf "%s\n" "$1" | grep "^S1 " | grep -q "items=2 BUNDLED-NO-REASON"' _ "$LS"
t "fleet ls: the bundled lane shows its reason" bash -c 'printf "%s\n" "$1" | grep "^BR " | grep -qF "items=2 bundle=\"both edit lib/x.py\""' _ "$LS"
t "control: a one-item lane has no items tag" bash -c 'printf "%s\n" "$1" | grep "^S2 " | grep -qv "items="' _ "$LS"
TICK=$("$FLEET" tick --no-hooks 2>&1)
t "fleet tick: flags the reasonless lane" has "$TICK" "bundled: S1 goal names 2 items (acme/r1#1, acme/r1#7) with no bundle reason"
t "control: fleet tick does not flag the lane with a reason" hasnt "$TICK" "bundled: BR "

# ---- a resume relaunch is not checked and keeps the stored reason
t "a resume of a bundled lane is not checked (dry run passes)" bash -c '
  "$1" launch --no-proof --dry-run --cli claude --dir "$2" BR resume 11111111-2222-3333-4444-555555555555 >/dev/null 2>&1' _ "$FLEET" "$T"
t "roster bundleReason unchanged" eq "$(row BR bundleReason)" "both edit lib/x.py"

# ---- issue #353: fleet tick names a parked Claude lane started under another account (the real tick entry point)
mkdir -p "$FLEET_CLAUDE_HOME/projects/slug"
printf '{"oauthAccount":{"accountUuid":"aaaaaaaa-0000-4000-8000-000000000001"}}\n' > "$FLEET_CLAUDE_HOME/.claude.json"
for s in 0000000a-0000-4000-8000-000000000353:bbbbbbbb-0000-4000-8000-000000000002 \
         0000000b-0000-4000-8000-000000000353:aaaaaaaa-0000-4000-8000-000000000001; do
  printf '{"type":"session-owner","accountUuid":"%s","sessionId":"%s"}\n' "${s#*:}" "${s%%:*}" \
    > "$FLEET_CLAUDE_HOME/projects/slug/${s%%:*}.jsonl"
done
jq '.ACCTX = {name:"ACCTX",cli:"claude",mode:"goal",role:"worker",status:"parked",pane:null,
              session_id:"0000000a-0000-4000-8000-000000000353"}
  | .ACCTS = {name:"ACCTS",cli:"claude",mode:"goal",role:"worker",status:"parked",pane:null,
              session_id:"0000000b-0000-4000-8000-000000000353"}' "$ROSTER" > "$T/x" && mv "$T/x" "$ROSTER"
TICK=$("$FLEET" tick --no-hooks 2>&1)
t "#353 fleet tick: names the parked lane under another account" has "$TICK" "WARN account: 1 parked Claude lane(s) were started under another Claude account; a reopen stops on Claude's account dialog (hand it to AUTH first): ACCTX"
t "#353 control: no WARN line names the lane under the signed-in account" hasnt "$(printf '%s\n' "$TICK" | grep '^WARN')" "ACCTS"

echo "---"
[ "$FAILS" = 0 ] && { echo "ALL PASS"; exit 0; }
echo "$FAILS FAILED"; exit 1
