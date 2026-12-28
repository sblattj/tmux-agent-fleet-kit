#!/usr/bin/env bash
# issue #1125: a standing desk never holds a goal: the launcher refuses to give it one, with one line, before anything is started or
# written. A desk whose roster row still carries an old goal comes back without it and says so in one line. Workers,
# probes and worker-role lanes are unchanged. Private tmux socket, temp state, stub CLI.
# DESK_GOAL_TEST_KIT runs another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "${DESK_GOAL_TEST_KIT:-$HERE/..}" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for key in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$key"; done
unset TMUX TMUX_PANE
FLEET=$KIT/bin/fleet
LC=$KIT/bin/fleet-lifecycle
GOALBIN=$KIT/bin/fleet-goal
T=$(mktemp -d "/tmp/fleet-desk-goal.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config CODEX_HOME=$T/codex FLEET_CLAUDE_HOME=$T/claude
export FLEET_TMUX_SOCKET=deskgoal-$$ FLEET_TMUX_SESSION=deskgoal FLEET_NO_DESKS=1 FLEET_STOP_WAIT=0 FLEET_SIDE_WATCH_SPAWN=0
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin
mkdir -p "$HOME" "$FLEET_STATE/handoff" "$FLEET_CONFIG_DIR" "$T/work"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
# -n: an unnamed window is renamed to its command a moment later, which snap() would read as a change
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n base -c "$T/work"

cat > "$T/stub" <<'PY'
#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import time
if sys.argv[1:] == ["--help"]: print("--port --agent --model"); sys.exit(0)
rec = Path(os.environ['FLEET_STATE']) / (os.environ['FLEET_NAME'] + '.seen')
rec.with_suffix('.tmp').write_text(json.dumps({'argv': sys.argv[1:], 'goal': os.environ.get('FLEET_GOAL_FILE')}))
rec.with_suffix('.tmp').replace(rec)
print("? for shortcuts", flush=True)
time.sleep(600)
PY
chmod +x "$T/stub"
export FLEET_CLAUDE_BIN=$T/stub

FAILS=0
ok()  { echo "PASS $1"; }
bad() { echo "FAIL $1"; [ -z "${2:-}" ] || printf '  %s\n' "$2"; FAILS=$((FAILS+1)); }
eq()  { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1" "expected '$2', got '$3'"; fi; }

G=$T/goal.json
"$GOALBIN" new "$G" --goal 'Verify the desk goal rule.' >/dev/null
"$GOALBIN" condition "$G" > "$T/cond.txt"
printf '  /goal finish everything\n' > "$T/slash.txt"
printf 'hello\n' > "$T/plain.txt"
R=$FLEET_STATE/roster.json
printf '{}\n' > "$R"
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] | if . == null then "" else tostring end' "$R"; }
rset() { jq --arg n "$1" --argjson x "$2" '.[$n] = ((.[$n] // {}) + $x)' "$R" > "$R.t" && mv "$R.t" "$R"; }
sid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
# what a launch could write or start: the roster, launch files, goal files and tmux windows
snap() {
  cat "$R"
  find "$FLEET_STATE/launch" "$FLEET_STATE/handoff" "$G" -type f -exec shasum {} + 2>/dev/null | sort
  tm list-windows -a -F '#{window_name}' | sort
}
# refused <label> <command...>: non-zero, one line naming the desk and fleet desks up, nothing started or written
refused() {
  local label=$1 name=$2; shift 2
  local before after out rc
  before=$(snap)
  out=$("$@" 2>&1); rc=$?
  after=$(snap)
  if [ "$rc" != 0 ] && [ "$before" = "$after" ] && [ "$(printf '%s\n' "$out" | grep -c .)" = 1 ] \
     && grep -qF "$name" <<< "$out" && grep -qF 'never holds a goal' <<< "$out" && grep -qF 'fleet desks up' <<< "$out"; then
    ok "$label"
  else
    bad "$label" "rc=$rc changed=$([ "$before" = "$after" ] && echo no || echo yes) out: $(printf '%s' "$out" | head -3)"
    "$FLEET" stop "$name" >/dev/null 2>&1
    jq --arg n "$name" 'del(.[$n])' "$R" > "$R.t" && mv "$R.t" "$R"
  fi
}
L=("$FLEET" launch --no-proof --dir "$T/work")

refused "goal launch, desk role" DECIDE "${L[@]}" --role decide DECIDE goal "$T/cond.txt"
refused "goal launch, desk name with no --role" ROUTE "${L[@]}" ROUTE goal "$T/cond.txt"
refused "goal launch, desk role under another name" W5 "${L[@]}" --role route W5 goal "$T/cond.txt"
refused "goal launch, desk name with role worker" AUTH "${L[@]}" --role worker AUTH goal "$T/cond.txt"
refused "goal launch, FLEET_DECIDE's name" deskx env FLEET_DECIDE=deskx "${L[@]}" deskx goal "$T/cond.txt"
refused "goal launch, dry run" DECIDE "${L[@]}" --dry-run --role decide DECIDE goal "$T/cond.txt"
refused "prompt text that starts /goal" DECIDE "${L[@]}" --role decide DECIDE prompt "$T/slash.txt"
refused "desk text that starts with blanks and /goal" DECIDE "${L[@]}" --role decide DECIDE desk "$T/slash.txt"
refused "desk text that starts /goal" DECIDE "${L[@]}" --role decide DECIDE desk "/goal x"
refused "--resume-prompt that starts /goal" DECIDE "${L[@]}" --role decide --resume-prompt "$T/slash.txt" DECIDE resume "$(sid 9)"

rset DECIDE "{\"name\":\"DECIDE\",\"cli\":\"claude\",\"role\":\"decide\",\"mode\":\"desk\",\"status\":\"parked\",\"session_id\":\"$(sid 1)\",\"dir\":\"$T/work\"}"
cp "$T/cond.txt" "$FLEET_STATE/handoff/DECIDE.goal.txt"
printf 'handoff\n' > "$FLEET_STATE/handoff/DECIDE.md"
refused "reopen --fresh --with-goal" DECIDE "$LC" reopen --fresh --with-goal --no-proof DECIDE

# goal-rearm was refused before this; pinned
rset DECIDE "{\"goalFile\":\"$G\"}"
before=$(snap); out=$("$FLEET" goal-rearm DECIDE 2>&1); rc=$?
if [ "$rc" != 0 ] && [ "$before" = "$(snap)" ] && grep -qF 'never holds a goal' <<< "$out"; then ok "goal-rearm refuses a desk"
else bad "goal-rearm refuses a desk" "rc=$rc $out"; fi

# ---- unchanged: workers and probes
seen() { # name -> waits for the stub's record
  local i; for i in $(seq 200); do [ -f "$FLEET_STATE/$1.seen" ] && return 0; sleep .05; done; return 1
}
gone() { "$FLEET" stop "$1" >/dev/null 2>&1; rm -f "$FLEET_STATE/$1.seen"; }
"${L[@]}" w1 goal "$T/cond.txt" >/dev/null 2>"$T/err"; seen w1
eq "worker goal launch: FLEET_GOAL_FILE" "$G" "$(jq -r .goal "$FLEET_STATE/w1.seen" 2>/dev/null)"
eq "worker goal launch: row goalFile" "$G" "$(rget w1 goalFile)"
gone w1
"${L[@]}" w1 resume "$(rget w1 session_id)" >/dev/null 2>"$T/err"; seen w1
eq "worker resume keeps its goal" "$G" "$(jq -r .goal "$FLEET_STATE/w1.seen" 2>/dev/null)"
eq "worker resume prints no desk line" 0 "$(grep -c 'never holds a goal' "$T/err")"
gone w1
"${L[@]}" w2 prompt "$T/slash.txt" >/dev/null 2>"$T/err"; rc=$?
eq "worker prompt starting /goal launches as before" 0 "$rc"
gone w2
"${L[@]}" --dry-run DECISIONS goal "$T/cond.txt" >"$T/out" 2>&1; rc=$?
eq "a worker with a retired desk name still takes a goal" "0 0" "$rc $(grep -c 'never holds a goal' "$T/out")"
eq "a retired desk name with a desk role does not" 1 \
  "$(python3 "$KIT/lib/fleet_goal_owner.py" is-desk DECISIONS decide | grep -c 'never holds a goal')"
eq "a probe is not a desk" no "$(python3 "$KIT/lib/fleet_goal_owner.py" is-desk p1 probe)"

# ---- a desk with an old goal in its row comes back without it
old_row() { # name role sid mode
  jq --arg n "$1" 'del(.[$n])' "$R" > "$R.t" && mv "$R.t" "$R"
  rset "$1" "{\"name\":\"$1\",\"cli\":\"claude\",\"role\":\"$2\",\"mode\":\"$4\",\"status\":\"parked\",\"session_id\":\"$3\",\"dir\":\"$T/work\",\"goalFile\":\"$G\",\"goalState\":\"active\"}"
  rm -f "$FLEET_STATE/$1.seen"
}
came_back() { # label name
  local label=$1 name=$2
  if ! seen "$name"; then bad "$label: the desk runs" "$(head -3 "$T/err")"; return; fi
  ok "$label: the desk runs"
  eq "$label: no FLEET_GOAL_FILE" null "$(jq -r .goal "$FLEET_STATE/$name.seen")"
  eq "$label: no goal note in its prompt" 0 "$(jq -r '.argv[]' "$FLEET_STATE/$name.seen" | grep -c 'FLEET_GOAL_FILE names')"
  eq "$label: row goalFile cleared" "" "$(rget "$name" goalFile)"
  eq "$label: row goalState cleared" "" "$(rget "$name" goalState)"
  eq "$label: one line says so" 1 "$(grep -c 'never holds a goal' "$T/err")"
}
old_row DECIDE decide "$(sid 2)" goal
"${L[@]}" --role decide DECIDE resume "$(sid 2)" >"$T/out" 2>"$T/err"
came_back "launch resume" DECIDE
eq "launch resume: row mode is not goal" desk "$(rget DECIDE mode)"
gone DECIDE
old_row DECIDE decide "$(sid 3)" desk
"${L[@]}" --role decide DECIDE desk "$T/plain.txt" >"$T/out" 2>"$T/err"
came_back "fresh desk start" DECIDE
gone DECIDE
old_row ROUTE route "$(sid 4)" goal
printf 'handoff\n' > "$FLEET_STATE/handoff/ROUTE.md"
"${L[@]}" --role route ROUTE prompt "$FLEET_STATE/handoff/ROUTE.md" >"$T/out" 2>"$T/err"
came_back "handoff start" ROUTE
gone ROUTE
old_row ROUTE route "$(sid 5)" goal
"$LC" reopen --no-proof ROUTE >"$T/err" 2>&1
came_back "fleet reopen" ROUTE
gone ROUTE

# a desk-named worker row that never ran: a reopen starts it on its handoff instead of dying
old_row AUTH worker "" goal
"$LC" reopen --no-proof AUTH >"$T/err" 2>&1
came_back "reopen of a desk that never ran" AUTH
gone AUTH

# ---- the /goal Claude keeps in the conversation: a resume clears it, and a resume prompt goes to the inbox
held() { # sid -> a transcript with an active goal, as Claude Code writes it
  mkdir -p "$FLEET_CLAUDE_HOME/projects/p"
  printf '{"type":"attachment","attachment":{"type":"goal_status","met":false,"condition":"x"}}\n' > "$FLEET_CLAUDE_HOME/projects/p/$1.jsonl"
}
prompted() { jq -r '.argv[]' "$FLEET_STATE/$1.seen" | grep -cxF -- "$2"; }
old_row DECIDE decide "$(sid 6)" goal; held "$(sid 6)"
"${L[@]}" --role decide DECIDE resume "$(sid 6)" >"$T/out" 2>"$T/err"
came_back "resume of a conversation holding a goal" DECIDE
eq "it is cleared by the first prompt" 1 "$(prompted DECIDE '/goal clear')"
gone DECIDE
old_row DECIDE decide "$(sid 7)" desk; rset DECIDE '{"goalFile":null}'; held "$(sid 7)"
printf 're-arm the watchers\n' > "$T/rearm.txt"
"${L[@]}" --role decide --resume-prompt "$T/rearm.txt" DECIDE resume "$(sid 7)" >"$T/out" 2>"$T/err"
seen DECIDE
eq "goal only in the conversation: cleared" 1 "$(prompted DECIDE '/goal clear')"
eq "goal only in the conversation: one line" 1 "$(grep -c 'never holds a goal' "$T/err")"
eq "the resume prompt reaches the inbox" 1 "$(grep -c 're-arm the watchers' "$FLEET_STATE/inbox/DECIDE.jsonl" 2>/dev/null)"
gone DECIDE
rm -f "$FLEET_CLAUDE_HOME/projects/p/$(sid 1).jsonl"
"${L[@]}" w3 goal "$T/cond.txt" >/dev/null 2>&1; seen w3; ws=$(rget w3 session_id); held "$ws"; gone w3
"${L[@]}" w3 resume "$ws" >/dev/null 2>"$T/err"
if seen w3; then ok "the worker's resume runs"; else bad "the worker's resume runs" "$(head -3 "$T/err")"; fi
eq "the worker resumed that conversation" 1 "$(prompted w3 "$ws")"
eq "a worker's held goal is left alone" 0 "$(prompted w3 '/goal clear')"
gone w3

# the lane's own CLAUDE_CONFIG_DIR says where the conversation is
old_row DECIDE decide "$(sid 8)" desk; rset DECIDE '{"goalFile":null}'
mkdir -p "$T/cfg2/projects/p"
printf '{"type":"attachment","attachment":{"type":"goal_status","met":false,"condition":"x"}}\n' > "$T/cfg2/projects/p/$(sid 8).jsonl"
"${L[@]}" --dry-run --role decide --env "CLAUDE_CONFIG_DIR=$T/cfg2" DECIDE resume "$(sid 8)" >"$T/out" 2>"$T/err"
eq "a goal under the lane's CLAUDE_CONFIG_DIR is cleared" 1 "$(grep -c 'clearing the /goal' "$T/err")"
CLAUDE_CONFIG_DIR=$T/cfg2 "${L[@]}" --dry-run --role decide DECIDE resume "$(sid 8)" >"$T/out" 2>"$T/err"
eq "a goal under the caller's CLAUDE_CONFIG_DIR is cleared" 1 "$(grep -c 'clearing the /goal' "$T/err")"

# only the lane's own home counts: an ended goal there beats an old active copy elsewhere, and a bad file stops nothing
old_row DECIDE decide "$(sid 8)" desk; rset DECIDE '{"goalFile":null}'; held "$(sid 8)"
printf '{"type":"attachment","attachment":{"type":"goal_status","met":true,"condition":"x"}}\n' > "$T/cfg2/projects/p/$(sid 8).jsonl"
"${L[@]}" --dry-run --role decide --env "CLAUDE_CONFIG_DIR=$T/cfg2" DECIDE resume "$(sid 8)" >"$T/out" 2>"$T/err"
eq "an ended goal in the lane's own home is not cleared" 0 "$(grep -c 'clearing the /goal' "$T/err")"
mkdir -p "$FLEET_CLAUDE_HOME/projects/p"; ln -sfn "$T/nowhere" "$FLEET_CLAUDE_HOME/projects/p/$(sid 10).jsonl"
"${L[@]}" --dry-run --role decide DECIDE resume "$(sid 10)" >"$T/out" 2>"$T/err"; rc=$?
eq "a conversation file that cannot be read stops nothing, and the line says to check it" "0 1" "$rc $(grep -c 'could not be read' "$T/err")"
old_row DECIDE decide "$(sid 12)" desk; rset DECIDE '{"goalFile":null}'; held "$(sid 12)"
mkdir -p "$T/cfg3/projects/p"
printf '{"type":"attachment","attachment":{"type":"goal_status","met":true,"condition":"x"}}\n' > "$T/cfg3/projects/p/$(sid 12).jsonl"
CLAUDE_CONFIG_DIR="$T/cfg3" "${L[@]}" --dry-run --role decide DECIDE resume "$(sid 12)" >"$T/out" 2>"$T/err"
eq "an ended copy in the caller's home does not hide an active goal" 1 "$(grep -c 'clearing the /goal' "$T/err")"

# the row's role counts only for a resume with no --role
old_row W5 route "$(sid 11)" goal
"${L[@]}" --dry-run W5 goal "$T/cond.txt" >"$T/out" 2>&1; rc=$?
eq "a goal launch with no --role is a worker's, whatever the old row says" "0 0" "$rc $(grep -c 'never holds a goal' "$T/out")"
jq 'del(.W5)' "$R" > "$R.t" && mv "$R.t" "$R"
rset DECIDE '{"role":"worker"}'
"${L[@]}" --dry-run DECIDE desk "  /goal x" >"$T/out" 2>&1; rc=$?
eq "a desk start over a worker row still refuses /goal" "1 1" "$rc $(grep -c 'never holds a goal' "$T/out")"

# no --role: the row's desk role still makes it a desk
old_row W5 route "$(sid 9)" goal
"${L[@]}" W5 resume "$(sid 9)" >"$T/out" 2>"$T/err"
came_back "resume of a route row with no --role" W5
gone W5

# ---- account-dialog fresh restart and restart --all
out=$(cd "$KIT/lib" && python3 -c '
import fleet_account_dialog as a
for n, e in (("AUTH", {"role": "worker"}), ("DECIDE", {"role": "decide"}), ("w1", {"role": "worker"})):
    print(n, a.wants_goal(n, e))
' 2>&1)
eq "a fresh account restart carries only a worker's goal" $'AUTH False\nDECIDE False\nw1 True' "$out"
out=$(cd "$KIT/lib" && python3 -c '
import fleet_restart as r
def row(role, desk): return {"role": role, "desk": desk, "goalState": "active", "goalWait": False}
print(",".join(sorted(r.goals_owed({"AUTH": row("worker", True), "W5": row("route", True), "w1": row("worker", False),
                                    "DECISIONS": row("worker", True)}, ["AUTH", "W5", "w1", "DECISIONS"]))))
' 2>&1)
eq "restart --all rows: only workers are owed a goal" "DECISIONS,w1" "$out"

# ---- restore neither waits on a desk's old goal nor calls its absence a difference
out=$(cd "$KIT/lib" && python3 -c '
import fleet_restart as r
def lane(n, role):
    return {"name": n, "role": role, "status": "live", "live": True, "cli": "claude", "session_id": "s", "talked": True,
            "goalState": "active", "goalWait": False, "inboxLines": 0}
rec = {"lanes": [lane("DECIDE", "decide"), lane("w1", "worker")]}
snap = {x["name"]: dict(x, goalState="none", paneAlive=True) for x in rec["lanes"]}
print("\n".join(r.compare(rec, snap)))
print("owed=" + ",".join(sorted(r.goals_owed({x["name"]: x for x in rec["lanes"]}, ["DECIDE", "w1"]))))
' 2>&1)
eq "restore: only the worker's goal is owed and compared" $'w1: its goal is none, it was active\nowed=w1' "$out"

echo "failures: $FAILS"
[ "$FAILS" = 0 ]
