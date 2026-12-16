#!/usr/bin/env bash
# Issue #854: fleet launch records the decision-desk call ids that authorized a lane (--decision, the goal's
# authorizedBy, a TASK ... by human:Qn line, else Qn refs in the goal) in the roster and routing-log.jsonl, fleet ls
# shows decisions=Qn, fleet lane-decisions maps a Qn to its lanes, and backfill --apply is ROUTE's or the human's.
# Stub CLIs, --no-proof launches, own tmux socket and FLEET_STATE. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
GOALBIN=$HERE/../bin/fleet-goal
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetlanedec.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=fleetlanedec-$$
export FLEET_TMUX_SESSION=lanedecsess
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
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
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
row() { jq -c --arg n "$1" --arg k "$2" '.[$n] | if has($k) then .[$k] else "<absent>" end' "$ROSTER" 2>/dev/null; }
launch() { # flags... NAME MODE ARG: RC, OUT, ERR
  RC=0; OUT=$("$FLEET" launch --no-proof --cli claude --dir "$T" "$@" 2>"$T/err") || RC=$?; ERR=$(cat "$T/err")
}
mkgoal() { # name goal-text [fleet-goal new flags]
  local n=$1 g=$2; shift 2
  "$GOALBIN" new "$T/$n.goal.json" --goal "$g" --report-to ROUTE "$@" >/dev/null || return 1
  "$GOALBIN" condition "$T/$n.goal.json" --report-to ROUTE --turns 50 > "$T/$n.cond.txt"
}

# ---- the issue's case: a goal naming Q123 records it in the roster, the routing log, fleet ls and the lookup
mkgoal GT "Info pane link part of Q123"
launch GT goal "$T/GT.cond.txt"
t "goal text: launch passes" eq "$RC" 0
t "goal text: roster decisionIds" eq "$(row GT decisionIds)" '["Q123"]'
t "goal text: roster decisionSource" eq "$(row GT decisionSource)" '"goal-text"'
t "goal text: routing log row" bash -c 'grep "\"name\": \"GT\"" "$1" | grep "\"kind\": \"decisions\"" | grep -qF "\"decisionIds\": [\"Q123\"]"' _ "$LOG"

# ---- --decision wins over the goal; a dry run shows the ids and a bad value is refused before anything is written
RC=0; OUT=$("$FLEET" launch --dry-run --cli claude --dir "$T" --decision Q7 --decision 8 DRY goal "$T/GT.cond.txt" 2>"$T/err") || RC=$?
t "dry run: passes" eq "$RC" 0
t "dry run: prints the ids and source" has "$OUT" "## decisions Q7,Q8 source=flag"
t "dry run: no roster row" bash -c '! jq -e "has(\"DRY\")" "$1"' _ "$ROSTER"
launch --decision Q7,8 FL goal "$T/GT.cond.txt"
t "--decision: roster ids" eq "$(row FL decisionIds)" '["Q7","Q8"]'
t "--decision: source flag" eq "$(row FL decisionSource)" '"flag"'
launch --decision nope BAD goal "$T/GT.cond.txt"
t "--decision nope: refused" eq "$RC" 1
t "--decision nope: says why" has "$ERR" "--decision takes call ids like Q123"
t "--decision nope: no roster row" bash -c '! jq -e "has(\"BAD\")" "$1"' _ "$ROSTER"

# ---- the goal's authorizedBy (fleet-goal new --decision) beats Qn refs in its text
mkgoal AB "Q1 mentioned in passing" --decision Q55
launch AB goal "$T/AB.cond.txt"
t "authorizedBy: roster ids" eq "$(row AB decisionIds)" '["Q55"]'
t "authorizedBy: source goal-field" eq "$(row AB decisionSource)" '"goal-field"'

# ---- a prompt lane: a TASK ... by human:Qn line counts, a passing mention does not
printf 'TASK e1 acme/r#3 "fix the thing" https://example.invalid/3 by human:Q99\nitems: 1\n' > "$T/task.txt"
launch TK prompt "$T/task.txt"
t "TASK line: roster ids" eq "$(row TK decisionIds)" '["Q99"]'
t "TASK line: source task-line" eq "$(row TK decisionSource)" '"task-line"'
printf 'tidy the README, as Q12 said\n' > "$T/plain.txt"
launch PL prompt "$T/plain.txt"
t "control: a passing Qn in a prompt records nothing" eq "$(row PL decisionIds)" '"<absent>"'

# ---- fleet ls and the lookup
LS=$("$FLEET" ls 2>&1)
t "fleet ls: decisions=Q123 on GT" bash -c 'printf "%s\n" "$1" | grep "^GT " | grep -q "decisions=Q123"' _ "$LS"
t "fleet ls: decisions=Q7,Q8 on FL" bash -c 'printf "%s\n" "$1" | grep "^FL " | grep -q "decisions=Q7,Q8"' _ "$LS"
t "control: fleet ls has no decisions tag on PL" bash -c 'printf "%s\n" "$1" | grep "^PL " | grep -qv "decisions="' _ "$LS"
t "lanes Q123 lists GT" eq "$("$FLEET" lane-decisions lanes Q123 | cut -f1)" "GT"
t "map --json" eq "$("$FLEET" lane-decisions map --json | jq -c '.Q7')" '["FL"]'

# ---- a resume keeps the recorded ids
t "a resume (dry run) passes" bash -c '"$1" launch --no-proof --dry-run --cli claude --dir "$2" GT resume 11111111-2222-3333-4444-555555555555 >/dev/null 2>&1' _ "$FLEET" "$T"
t "roster ids unchanged after it" eq "$(row GT decisionIds)" '["Q123"]'

# ---- backfill: an old row whose goal names a Qn; dry run first, --apply refused for a worker, allowed for ROUTE
mkgoal OLD "Old lane for Q400"
jq --arg g "$T/OLD.goal.json" '.OLD = {name:"OLD",cli:"claude",mode:"goal",role:"worker",status:"parked",pane:null,goalFile:$g}' \
  "$ROSTER" > "$T/x" && mv "$T/x" "$ROSTER"
DRYB=$("$FLEET" lane-decisions backfill 2>&1)
t "backfill dry run names the row" has "$DRYB" "would set OLD Q400 (goal-text)"
t "backfill dry run writes nothing" eq "$(row OLD decisionIds)" '"<absent>"'
RC=0; FLEET_ROLE=worker "$FLEET" lane-decisions backfill --apply >/dev/null 2>"$T/err" || RC=$?
t "backfill --apply: refused for a worker" eq "$RC" 1
t "backfill --apply: the refusal names the verb" has "$(cat "$T/err")" "can't lane-decisions backfill --apply"
t "backfill --apply: nothing written by the refused run" eq "$(row OLD decisionIds)" '"<absent>"'
FLEET_ROLE=route "$FLEET" lane-decisions backfill --apply >/dev/null 2>&1
t "backfill --apply as ROUTE: written" eq "$(row OLD decisionIds)" '["Q400"]'
t "backfill --apply as ROUTE: source backfill" eq "$(row OLD decisionSource)" '"backfill"'

echo "---"
[ "$FAILS" = 0 ] && { echo "ALL PASS"; exit 0; }
echo "$FAILS FAILED"; exit 1
