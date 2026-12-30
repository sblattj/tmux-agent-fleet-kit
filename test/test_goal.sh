#!/usr/bin/env bash
# test_goal.sh: fleet-goal new/check/condition and the decisions desk helper. One PASS/FAIL line per assertion.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
# issue #1034: these tests answer as the human or DECIDE, so a lane that runs this file starts it again with no lane above
if [ -z "${FLEET_TEST_AS_PERSON:-}" ] && python3 "$ROOT/test/lane_env.py"; then
  FLEET_TEST_AS_PERSON=1 exec env -u FLEET_ROLE -u FLEET_NAME python3 "$ROOT/test/fleet_as.py" human -- bash "$ROOT/test/$(basename "$0")" "$@"
fi
GOAL=$ROOT/bin/fleet-goal
DESK=$ROOT/skills/running-the-decisions-desk/desk.sh
export FLEET_GOAL_BIN=$GOAL
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-goal.XXXXXX" | sed "s#//#/#g")
trap 'rm -rf "$tmp"' EXIT
fails=0

pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
# expect <label> <condition-exit-status-0-means-pass> : usage: expect "label" cmd args...
expect() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
expect_not() { local label=$1; shift; if "$@" >/dev/null 2>&1; then fail "$label"; else pass "$label"; fi; }
contains() { case $1 in *"$2"*) return 0 ;; *) return 1 ;; esac; }
has() { if contains "$2" "$3"; then pass "$1"; else fail "$1 (missing: $3)"; fi; }

g=$tmp/lane-a.goal.json

# --- new / check
out=$("$GOAL" new "$g" --goal "Ship the thing" --report-to ORCHESTRATOR 2>&1); rc=$?
[ $rc -eq 0 ] && pass "new exits 0" || fail "new exits 0 ($out)"
[ -f "$g" ] && pass "new wrote the goal file" || fail "new wrote the goal file"
out=$("$GOAL" check "$g" 2>&1); rc=$?
[ "$out" = "OK" ] && [ $rc -eq 0 ] && pass "check on new file prints OK, exit 0" || fail "check on new file prints OK, exit 0 (rc=$rc out=$out)"
# JSON nested past what the parser or the checker's own walk can follow: one plain FAIL line, on every Python (issue #472)
for n in 5000 200000; do
  python3 -c 'import json, sys; d = json.dumps(json.load(open(sys.argv[1]))); n = int(sys.argv[2]); print(d[:-1] + ", \"note\": " + "[" * n + "]" * n + "}")' "$g" "$n" > "$tmp/deep.json"
  out=$("$GOAL" check "$tmp/deep.json" 2>&1); rc=$?
  [ "$out" = "FAIL $tmp/deep.json: JSON nested too deeply" ] && [ $rc -eq 1 ] && pass "check on $n levels of JSON: one FAIL line, exit 1" || fail "check on $n levels of JSON: one FAIL line, exit 1 (rc=$rc out=$(printf %s "$out" | tail -1 | cut -c1-200))"
done
expect_not "new refuses to overwrite an existing file" "$GOAL" new "$g" --goal "again"
expect "new records reportTo" jq -e '.reportTo == "ORCHESTRATOR"' "$g"
expect "new has all required keys" jq -e 'has("goal") and has("phases") and has("nextAction") and has("done") and has("openCalls") and (has("openForHuman")|not) and has("decisions") and has("gates") and has("mustNot") and has("changelog")' "$g"

jq '.keepTools=["Workflow"]' "$g" > "$g.kt" && expect "check accepts keepTools [Workflow]" "$GOAL" check "$g.kt"
jq '.keepTools=["Artifact"]' "$g" > "$g.kt" && expect "check accepts keepTools [Artifact] (#976)" "$GOAL" check "$g.kt"
jq '.keepTools=["Bogus"]' "$g" > "$g.kt" && expect_not "check refuses an unknown keepTools entry" "$GOAL" check "$g.kt"
jq '.keepTools="Workflow"' "$g" > "$g.kt" && expect_not "check refuses a non-list keepTools" "$GOAL" check "$g.kt"
# issue #147: optional integer complexity 1..10 (cost mode: a worker goal this complex gets the top model)
for c in 1 4 10; do
  jq ".complexity=$c" "$g" > "$g.kt" && expect "check accepts complexity $c" "$GOAL" check "$g.kt"
done
for c in 0 11 4.5 '"5"' true null -1; do
  jq ".complexity=$c" "$g" > "$g.kt"
  out=$("$GOAL" check "$g.kt" 2>&1); rc=$?
  if [ $rc -ne 0 ] && contains "$out" "FAIL $g.kt: complexity: must be a whole number from 1 to 10"; then
    pass "check refuses complexity $c and names the key"
  else
    fail "check refuses complexity $c and names the key (rc=$rc out=$out)"
  fi
done
rm -f "$g.kt"

# --- condition lint
cond=$("$GOAL" condition "$g" --report-to ORCHESTRATOR --turns 40 2>&1); rc=$?
[ $rc -eq 0 ] && pass "condition exits 0" || fail "condition exits 0 ($cond)"
case $cond in "/goal "*) pass "lint: starts with '/goal '" ;; *) fail "lint: starts with '/goal '" ;; esac
[ ${#cond} -le 4000 ] && pass "lint: <= 4000 chars (${#cond})" || fail "lint: <= 4000 chars (${#cond})"
has "lint: names the .json path" "$cond" "$g"
has "lint: says the file wins" "$cond" "the file wins"
has "lint: has a turn bound" "$cond" "stop after 40 turns"
has "condition: GATE line per gates key" "$cond" "GATE G1-evidence PASS"
has "condition: names the fleet-goal check OK line" "$cond" "fleet-goal check $g"
has "condition: first line OK required" "$cond" "\`fleet-goal check\` on this file printed OK first, after its last edit"
# #395: one command ends a finished goal, and its GOAL CLOSED line counts only when the command printed it
has "condition #395: Done is one close command" "$cond" "Done: \`fleet-goal close $g --report \"...\"\`"
has "condition #395: needs the line the command printed" "$cond" "a line starting GOAL CLOSED that the command printed"
has "condition #395: that line is enough" "$cond" "That line alone is enough"
has "condition #395: a typed, echoed or quoted one does not count" "$cond" "A typed, echoed or quoted GOAL CLOSED, a NOT CLOSED output"
has "condition #395: nor one before more work" "$cond" "or a goal-file edit or new work after the close, does not count"
# #75: in the ending from before close, a gate line counts in every form a lane prints it, and only after the OK check
has "condition: the older ending still counts" "$cond" "The older Done ending counts too"
has "condition: gate line in any form, after the check" "$cond" "then one line per gate (GATE G1-evidence PASS) in the session's own text or any command's output (its own echo counts)"
has "condition: the older ending has a report" "$cond" "a message to ORCHESTRATOR has the deliverable paths, the gate lines and the openCalls list"
if contains "$cond" "right after the check output it summarizes"; then fail "condition: no adjacency rule the judge misreads"; else pass "condition: no adjacency rule the judge misreads"; fi
has "condition: GOAL HALT exit" "$cond" "GOAL HALT: <reason>"
# issue #259: an openCalls-only wait is a defined end the transcript can show, so the stop hook stops re-firing
has "condition: only-openCalls turn runs fleet-goal wait" "$cond" "When only openCalls items remain, run that wait command as the last command of the turn"
has "condition: wait-end is fleet-goal wait on this file as the last tool call" "$cond" "the last tool call in the transcript runs \`fleet-goal wait $g\`"
has "condition: wait-end needs a GOAL WAIT output from the wait" "$cond" "its output has a line starting GOAL WAIT that the wait printed"
has "condition: closing text after the wait is fine" "$cond" "closing text after it is fine"
has "condition: an answered wait does not count" "$cond" "a wait with a message answering one of its calls after it"
has "condition: a self-typed GOAL WAIT does not count" "$cond" "GOAL WAIT line in the session's own text"
has "condition: a NOT WAITING output does not count" "$cond" "a NOT WAITING output"
# issue #289: the judge answers met/not met, so a wait or halt worded as "the goal also ends" read as "parked, not
# met" and blocked a valid wait. Each ending must satisfy the condition on its own, with no gate line or report.
has "condition #289: any one ending satisfies it" "$cond" "This condition is met when the transcript shows ANY ONE of these three endings; each alone is enough"
has "condition #289: the wait ending needs no gate line or report" "$cond" "The wait ending needs no gate line and no final report"
has "condition #289: an unpassed gate never blocks the wait" "$cond" "a missing gate line or a report that a gate has not passed never blocks it"
has "condition #289: a valid wait is met, not parked" "$cond" "a valid wait is met, not parked"
has "condition #289: the halt ending needs no gate line" "$cond" "The halt ending needs no gate line"
if contains "$cond" "also ends"; then fail "condition #289: no 'also ends' ending the judge scores as not met"; else pass "condition #289: no 'also ends' ending the judge scores as not met"; fi
has "condition: questions record blocks" "$cond" "blocks: the phase and gate ids it holds up"
if contains "$cond" "say so once and end the turn"; then fail "condition: no bare end-the-turn wait the judge rejects"; else pass "condition: no bare end-the-turn wait the judge rejects"; fi
has "condition: reports to ORCHESTRATOR" "$cond" "ORCHESTRATOR"
if printf '%s' "$cond" | grep -q "$(printf '\342\200\224')"; then fail "condition has no em dash"; else pass "condition has no em dash"; fi
# issue #352: the judge called a wait valid, listed the Done ending's missing gate lines and report, and answered
# not met. The condition names the order to judge in, lets a chained check's OK line come first, and names AUTH asks.
has "condition #352: judge the Wait ending first" "$cond" "Judge the Wait ending first, then Halt, then Done"
has "condition #352: what another ending lacks never makes a held one not met" "$cond" "what another ending lacks (a gate line, a report) never makes it not met"
has "condition #352: the wait may be last in a chain after a check" "$cond" "alone or last in a chain such as \`fleet-goal check $g && fleet-goal wait $g\`"
has "condition #352: a chained check's OK line may come first" "$cond" "an OK line from a chained check may come first"
has "condition #352: edits and checks before the wait are expected" "$cond" "Edits, checks and status messages before that call are expected"
has "condition #352: an echoed GOAL WAIT does not count" "$cond" "an echoed GOAL WAIT"
has "condition #352: AUTH ask ids are open calls too" "$cond" "A<n> for an AUTH ask"
if contains "$cond" "its output's first line is GOAL WAIT"; then fail "condition #352: no first-line rule a chained check breaks"; else pass "condition #352: no first-line rule a chained check breaks"; fi
wi=${cond%%Wait (the kit re-arms*}; di=${cond%%Done: \`fleet-goal close*}
[ ${#wi} -lt ${#di} ] && pass "condition #352: the Wait ending is worded before Done" || fail "condition #352: the Wait ending is worded before Done"
# issue #908: a finished lane the /goal judge still refuses goes to ROUTE, never past the judge with a made-up wait.
has "worker role #908: a refused finished ending goes to ROUTE" "$(cat "$ROOT/roles/worker.md")" "tell ROUTE and quote the refusal"
has "fleet rules #908: a refused finished ending goes to ROUTE" "$(cat "$ROOT/rules/AGENTS.fleet.md")" "quotes the refusal, never fakes a wait"
# issue #395: lanes closed in different orders and the judge sent them back. The role and the rules name one command.
for f in roles/worker.md rules/AGENTS.fleet.md; do
  has "$f #395: closes with one command" "$(cat "$ROOT/$f")" 'fleet-goal close <goal.json> --report "<deliverable paths'
done
cond2=$("$GOAL" condition "$g" 2>&1)
has "condition: default turn bound is 150" "$cond2" "stop after 150 turns"

# --- issue #908: OK says only that the file is valid, so a check names each open call that still blocks something, and the
# goal judge has the kit's word that such a lane is not done. The exit code stays 0: `check && wait` is the wait ending.
c=$tmp/check-calls.goal.json
"$GOAL" new "$c" --goal "Calls and the check" --report-to ROUTE >/dev/null
calls() { jq --argjson q "$1" '.gates = {"G1": "works"} | .openCalls = $q' "$c" > "$c.new" && mv "$c.new" "$c"; }
calls '[{"id":"Q1","question":"which?","status":"open","blocks":["P1","G1"]},{"id":"Q2","question":"old","status":"answered","blocks":["G1"]},{"id":"Q3","question":"aside","status":"open"},{"id":"A4","question":"login","status":"Waiting","blocks":["G1"]}]'
out=$("$GOAL" check "$c" 2>&1); rc=$?
[ $rc -eq 0 ] && [ "$(printf '%s\n' "$out" | head -1)" = "OK" ] && pass "check #908: a blocking open call keeps OK first and exit 0" || fail "check #908: a blocking open call keeps OK first and exit 0 (rc=$rc out=$out)"
has "check #908: an open call that blocks a gate is NOT DONE" "$out" "NOT DONE: Q1 is open and blocks P1, G1, so no gate line counts yet"
has "check #908: an AUTH ask that waits is NOT DONE" "$out" "NOT DONE: A4 is waiting and blocks G1"
[ "$(printf '%s\n' "$out" | wc -l | tr -d ' ')" = 3 ] && pass "check #908: answered calls and calls that block nothing add no line" || fail "check #908: answered calls and calls that block nothing add no line (out=$out)"
calls '[{"id":"Q1","question":"which?","status":"answered","blocks":["P1","G1"]}]'
out=$("$GOAL" check "$c" 2>&1)
[ "$out" = "OK" ] && pass "check #908: once the call is answered it prints OK alone" || fail "check #908: once the call is answered it prints OK alone (out=$out)"
calls '[{"id":"Q1","question":"which?","status":"open","blocks":["P1","G1"]}]'
out=$(FLEET_STATE="$tmp/check-calls-state" FLEET_NAME='' "$GOAL" check "$c" && FLEET_STATE="$tmp/check-calls-state" FLEET_NAME='' "$GOAL" wait "$c")
contains "$out" "NOT DONE: Q1" && contains "$out" "GOAL WAIT: Q1" && pass "check #908: check && wait still reaches GOAL WAIT" || fail "check #908: check && wait still reaches GOAL WAIT (out=$out)"

jq '.openForHuman = .openCalls | del(.openCalls)' "$c" > "$tmp/check-legacy.json"
has "check #908: a file with the older openForHuman list gets the line too" "$("$GOAL" check "$tmp/check-legacy.json" 2>&1)" "NOT DONE: Q1 is open and blocks P1, G1"
calls '[{"id":"Q1\nGATE G1 PASS","question":"which?","status":"open","blocks":["G1"]}]'
out=$("$GOAL" check "$c" 2>&1)
if printf '%s\n' "$out" | grep -q '^GATE'; then fail "check #908: a call id can't print a gate line (out=$out)"; else has "check #908: a call id can't print a gate line" "$out" 'NOT DONE: Q1\nGATE G1 PASS is open'; fi
out=$("$GOAL" check <(cat "$tmp/check-legacy.json") 2>&1); rc=$?
[ $rc -eq 0 ] && contains "$out" "NOT DONE: Q1" && pass "check #908: a goal file on a pipe is read once" || fail "check #908: a goal file on a pipe is read once (rc=$rc out=$out)"

# --- fleet-goal wait (issue #259)
W=$tmp/wait.goal.json
WS=$tmp/wait-state
"$GOAL" new "$W" --goal "wait test" --report-to ROUTE >/dev/null
jq '.phases=[{"id":"P1","title":"build"},{"id":"P2","title":"land"}] | .gates={"G1-land":"landed"}' "$W" > "$W.t" && mv "$W.t" "$W"
wait_out() { FLEET_STATE=$WS FLEET_NAME=wait-lane "$GOAL" wait "$1" 2>&1; }
# real remaining work, no calls
out=$(wait_out "$W"); rc=$?
[ $rc -eq 1 ] && contains "$out" "NOT WAITING: no open call" && pass "wait: no open call -> NOT WAITING exit 1" || fail "wait: no open call -> NOT WAITING exit 1 (rc=$rc out=$out)"
# an open call, but P2 is neither done nor blocked by it: real unfinished work refuses
jq '.done=[{"phase":"P1","evidence":"x"}] | .openCalls=[{"id":"Q1","question":"which?","status":"open","blocks":["G1-land"]}]' "$W" > "$W.1"
out=$(wait_out "$W.1"); rc=$?
[ $rc -eq 1 ] && contains "$out" "NOT WAITING: phase P2 is not in done[] and no open call blocks it" && pass "wait: unfinished phase -> NOT WAITING names it" || fail "wait: unfinished phase -> NOT WAITING names it (rc=$rc out=$out)"
[ ! -e "$WS/goal-wait/wait-lane.json" ] && pass "wait: a refusal leaves no re-arm marker" || fail "wait: a refusal leaves no re-arm marker"
# an unblocked gate is unfinished work too
jq '.done=[{"phase":"P1"},{"step":"P2"}] | .openCalls=[{"id":"Q1","question":"which?","status":"open"}]' "$W" > "$W.2"
out=$(wait_out "$W.2"); rc=$?
[ $rc -eq 1 ] && contains "$out" "gate G1-land is not in done[]" && pass "wait: unfinished gate -> NOT WAITING" || fail "wait: unfinished gate -> NOT WAITING (rc=$rc out=$out)"
# an answered call is not a wait
jq '.done=[{"phase":"P1"}] | .openCalls=[{"id":"Q1","question":"which?","status":"answered","blocks":["P2","G1-land"]}]' "$W" > "$W.3"
out=$(wait_out "$W.3"); rc=$?
[ $rc -eq 1 ] && contains "$out" "no open call" && pass "wait: answered call only -> NOT WAITING" || fail "wait: answered call only -> NOT WAITING (rc=$rc out=$out)"
# only open calls left: GOAL WAIT plus the marker
jq '.done=[{"phase":"P1"}] | .openCalls=[{"id":"Q1","question":"which?","status":"open","blocks":["P2","G1-land"]},{"id":"Q2","question":"ok?","status":"open"}]' "$W" > "$W.4"
out=$(wait_out "$W.4"); rc=$?
[ $rc -eq 0 ] && contains "$out" "GOAL WAIT: Q1 Q2" && pass "wait: only open calls left -> GOAL WAIT Q1 Q2 exit 0" || fail "wait: only open calls left -> GOAL WAIT Q1 Q2 exit 0 (rc=$rc out=$out)"
expect "wait: marker names lane, goal path, calls, reportTo" jq -e --arg g "$W.4" '.lane=="wait-lane" and .goal==$g and .calls==["Q1","Q2"] and .reportTo=="ROUTE"' "$WS/goal-wait/wait-lane.json"
rm -f "$WS/goal-wait/wait-lane.json"
out=$(FLEET_STATE=$WS FLEET_NAME= "$GOAL" wait "$W.4" 2>&1); rc=$?
[ $rc -eq 0 ] && [ ! -e "$WS/goal-wait/wait-lane.json" ] && pass "wait: no FLEET_NAME -> GOAL WAIT, no marker" || fail "wait: no FLEET_NAME -> GOAL WAIT, no marker (rc=$rc)"
# issue #352: an AUTH ask id (A<n>) is a wait reason like a DECIDE call, and the wait line says it waits on AUTH
jq '.openCalls += [{"id":"A3","question":"sign in","status":"open","blocks":["P2"]}]' "$W.4" > "$W.a"
out=$(FLEET_STATE=$WS FLEET_NAME= "$GOAL" wait "$W.a" 2>&1); rc=$?
[ $rc -eq 0 ] && contains "$out" "GOAL WAIT: Q1 Q2 A3 (only open calls remain; A3 waits on AUTH)" && pass "wait #352: an open AUTH ask A3 is a wait reason named as AUTH" || fail "wait #352: an open AUTH ask A3 is a wait reason named as AUTH (rc=$rc out=$out)"
# issue #368: a ROUTE hold is a wait reason: `wait --on ROUTE --reason R` records hold R<n> blocking what is left
jq '.done=[{"phase":"P1"}] | .openCalls=[]' "$W" > "$W.h"
rm -f "$WS/goal-wait/wait-lane.json"
out=$(wait_out "$W.h"); rc=$?
[ $rc -eq 1 ] && contains "$out" "NOT WAITING: no open call" && pass "wait #368 red case: a ROUTE hold with no call -> NOT WAITING" || fail "wait #368 red case: a ROUTE hold with no call -> NOT WAITING (rc=$rc out=$out)"
hold_out() { FLEET_STATE=$WS FLEET_NAME=wait-lane "$GOAL" wait "$@" 2>&1; }
out=$(hold_out "$W.h" --on ROUTE --reason "PUBLISH GO"); rc=$?
[ $rc -eq 0 ] && contains "$out" "GOAL WAIT: R1 (only open calls remain; R1 waits on ROUTE: PUBLISH GO)" && pass "wait #368: --on ROUTE --reason -> GOAL WAIT R1 on ROUTE exit 0" || fail "wait #368: --on ROUTE --reason -> GOAL WAIT R1 on ROUTE exit 0 (rc=$rc out=$out)"
expect "wait #368: the hold is in openCalls, on ROUTE, blocking P2 and G1-land" jq -e '.openCalls==[.openCalls[0]] and .openCalls[0].id=="R1" and .openCalls[0].on=="ROUTE" and .openCalls[0].status=="open" and .openCalls[0].question=="PUBLISH GO" and .openCalls[0].blocks==["P2","G1-land"]' "$W.h"
expect "wait #368: the goal file still checks OK" "$GOAL" check "$W.h"
expect "wait #368: the marker names R1 as a ROUTE hold and is newer than the goal edit" jq -e --arg g "$W.h" '.calls==["R1"] and .holds=={"R1":"ROUTE"} and .goal==$g' "$WS/goal-wait/wait-lane.json"
mt=$(python3 -c 'import os,sys;print(os.path.getmtime(sys.argv[1]))' "$W.h")
expect "wait #368: marker goalMtime matches the edited goal file" jq -e --argjson m "$mt" '.goalMtime==$m' "$WS/goal-wait/wait-lane.json"
out=$(hold_out "$W.h" --on ROUTE --reason "PUBLISH GO"); rc=$?
[ $rc -eq 0 ] && [ "$(jq '.openCalls|length' "$W.h")" = 1 ] && pass "wait #368: a second --on ROUTE wait adds no second hold" || fail "wait #368: a second --on ROUTE wait adds no second hold (rc=$rc out=$out)"
out=$(hold_out "$W.h"); rc=$?
[ $rc -eq 0 ] && contains "$out" "GOAL WAIT: R1 " && pass "wait #368: a plain wait after the hold also waits" || fail "wait #368: a plain wait after the hold also waits (rc=$rc out=$out)"
out=$(hold_out "$W.h" --on DECIDE --reason x); rc=$?
[ $rc -eq 2 ] && contains "$out" "--on takes ROUTE" && pass "wait #368: --on another lane is refused" || fail "wait #368: --on another lane is refused (rc=$rc out=$out)"
out=$(hold_out "$W.h" --on ROUTE); rc=$?
[ $rc -eq 2 ] && contains "$out" "--reason" && pass "wait #368: --on ROUTE needs --reason" || fail "wait #368: --on ROUTE needs --reason (rc=$rc out=$out)"
jq '.done=[] | .openCalls=[]' "$W" > "$W.hb"
out=$(hold_out "$W.hb" --on ROUTE --reason "PUBLISH GO" --blocks P2); rc=$?
[ $rc -eq 1 ] && contains "$out" "NOT WAITING: phase P1 is not in done[]" && pass "wait #368: --blocks narrows the hold; unfinished work still refuses" || fail "wait #368: --blocks narrows the hold; unfinished work still refuses (rc=$rc out=$out)"
# the condition keeps its old length (4000-char cap): the ROUTE hold is worded in the worker role and the rules
has "roles #368: the worker role says how to wait on a ROUTE hold" "$(cat "$ROOT/roles/worker.md")" "--on ROUTE --reason"
has "rules #368: the fleet rules say how to wait on a ROUTE hold" "$(cat "$ROOT/rules/AGENTS.fleet.md")" "--on ROUTE --reason"
rm -f "$W.h" "$W.hb" "$WS/goal-wait/wait-lane.json"
# a long path and four gates still fit the 4000-char condition
LP=$tmp/a-fairly-long-directory-name-for-the-goal-file/another-nested-directory-level/lane-with-a-long-name.goal.json
mkdir -p "$(dirname "$LP")"
jq '.gates={"G1-evidence":"a","G2-readonly":"b","G3-access-table":"c","G4-flag-table":"d"} | .openCalls |= map(.blocks=["P2"])' "$W.a" > "$LP"
out=$("$GOAL" condition "$LP" 2>&1); rc=$?
[ $rc -eq 0 ] && [ ${#out} -le 4000 ] && pass "condition #352: four gates and a long path fit in 4000 chars (${#out})" || fail "condition #352: four gates and a long path fit in 4000 chars (rc=$rc len=${#out})"
# blocks must name known phase or gate ids
jq '.openCalls[0].blocks=["P9"]' "$W.4" > "$W.5"
out=$("$GOAL" check "$W.5" 2>&1); rc=$?
[ $rc -eq 1 ] && contains "$out" "openCalls[0].blocks: P9 is not a phase or gate id" && pass "check: unknown blocks id fails" || fail "check: unknown blocks id fails (rc=$rc out=$out)"
jq '.openCalls[0].blocks="P2"' "$W.4" > "$W.5"
expect_not "check: non-list blocks fails" "$GOAL" check "$W.5"
expect "check: known blocks ids pass" "$GOAL" check "$W.4"
out=$(wait_out "$W.5"); rc=$?
[ $rc -eq 1 ] && contains "$out" "NOT WAITING: the goal file fails its check" && pass "wait: an invalid goal file -> NOT WAITING" || fail "wait: an invalid goal file -> NOT WAITING (rc=$rc out=$out)"
rm -f "$W".[0-9]

# --- pr-loop goal files (issues #270, #271): the loop's registry state decides, not the calls' blocks
PL=$tmp/prl.goal.json
python3 - "$ROOT/lib" "$PL" <<'PYX'
import sys, json; sys.path.insert(0, sys.argv[1])
import fleet_pr_loop as P
d = P.goal_doc("acme/widget#5", "reviewer", "prl-widget-5")
d.update({"reportTo": "ROUTE", "owner": "ROUTE", "createdAt": "2026-01-01T00:00:00Z", "lastReconciled": "2026-01-01T00:00:00Z",
          "done": [{"id": "P1-snapshot"}], "decisions": [], "changelog": [],
          "openCalls": [{"id": "Q7", "question": "post the reply? (opened before blocks existed)", "status": "open"}]})
json.dump(d, open(sys.argv[2], "w"), indent=2)
PYX
reg() { printf '{"loops":{"acme/widget#5":{"lane":"prl-widget-5","state":"%s"}}}\n' "$1" > "$WS/pr-loops.json"; }
plw() { FLEET_STATE=$WS FLEET_NAME=prl-widget-5 "$GOAL" wait "$1" 2>&1; }
mkdir -p "$WS"; rm -f "$WS/goal-wait/prl-widget-5.json"
reg waiting-on-us
out=$(plw "$PL"); rc=$?
[ $rc -eq 0 ] && contains "$out" "GOAL WAIT: Q7" && pass "wait #270: a waiting-on-us loop with a call opened before blocks -> GOAL WAIT" || fail "wait #270: a waiting-on-us loop with a call opened before blocks -> GOAL WAIT (rc=$rc out=$out)"
expect "wait #270: the marker names the loop" jq -e '.prLoop=="acme/widget#5" and .calls==["Q7"]' "$WS/goal-wait/prl-widget-5.json"
jq '.openCalls[0].status="answered"' "$PL" > "$PL.1"
out=$(plw "$PL.1"); rc=$?
[ $rc -eq 1 ] && contains "$out" "NOT WAITING" && pass "wait #270: waiting-on-us with no open call -> NOT WAITING (do the work)" || fail "wait #270: waiting-on-us with no open call -> NOT WAITING (rc=$rc out=$out)"
reg waiting-on-them
out=$(plw "$PL.1"); rc=$?
[ $rc -eq 0 ] && contains "$out" "GOAL WAIT" && contains "$out" "waiting-on-them" && pass "wait #271: a loop waiting on them, no call -> GOAL WAIT" || fail "wait #271: a loop waiting on them, no call -> GOAL WAIT (rc=$rc out=$out)"
expect "wait #271: the marker names the loop with no calls" jq -e '.prLoop=="acme/widget#5" and .calls==[]' "$WS/goal-wait/prl-widget-5.json"
reg done
out=$(plw "$PL.1"); rc=$?
[ $rc -eq 1 ] && contains "$out" "NOT WAITING" && pass "wait #271: a done loop is not a wait" || fail "wait #271: a done loop is not a wait (rc=$rc out=$out)"
rm -f "$WS/pr-loops.json" "$PL" "$PL.1"

# --- gates with several keys
g2=$tmp/multi.goal.json
"$GOAL" new "$g2" --goal "multi" >/dev/null
jq '.gates = {"G1-a":"x","G2-b":"y"}' "$g2" > "$g2.t" && mv "$g2.t" "$g2"
cond3=$("$GOAL" condition "$g2" 2>&1)
has "condition: first of two gates" "$cond3" "GATE G1-a PASS"
has "condition: second of two gates" "$cond3" "GATE G2-b PASS"

# --- control: a broken file must FAIL
b=$tmp/broken.goal.json
jq 'del(.nextAction)' "$g" > "$b"
out=$("$GOAL" check "$b" 2>&1); rc=$?
case $out in "FAIL $b: nextAction"*) pass "control: missing nextAction prints FAIL <path>: nextAction..." ;; *) fail "control: missing nextAction prints FAIL line (got: $out)" ;; esac
[ $rc -eq 1 ] && pass "control: missing nextAction exits 1" || fail "control: missing nextAction exits 1 (rc=$rc)"
expect_not "control: condition refuses a broken file" "$GOAL" condition "$b"

printf '{ not json' > "$tmp/bad.json"
out=$("$GOAL" check "$tmp/bad.json" 2>&1); rc=$?
case $out in FAIL*) [ $rc -eq 1 ] && pass "control: invalid JSON fails" || fail "control: invalid JSON exit code" ;; *) fail "control: invalid JSON fails (got: $out)" ;; esac

jq '.changelog[0].at = "yesterday"' "$g" > "$tmp/badat.json"
out=$("$GOAL" check "$tmp/badat.json" 2>&1)
case $out in FAIL*ISO-8601*) pass "control: non-ISO at is rejected" ;; *) fail "control: non-ISO at is rejected (got: $out)" ;; esac

jq '.openCalls = [{"id":"Q1","question":"q"}]' "$g" > "$tmp/noststatus.json"
out=$("$GOAL" check "$tmp/noststatus.json" 2>&1)
case $out in "FAIL $tmp/noststatus.json: openCalls[0]: missing status") pass "control: openCalls item without status FAILs naming status" ;; *) fail "control: openCalls item without status FAILs naming status (got: $out)" ;; esac

jq '.decisions = [{"id":"D1"}]' "$g" > "$tmp/nodec.json"
out=$("$GOAL" check "$tmp/nodec.json" 2>&1)
case $out in FAIL*decisions*) pass "control: decision without 'decision' is rejected" ;; *) fail "control: decision without 'decision' is rejected (got: $out)" ;; esac

# --- issue #3: object goal, id-only phases, legacy open-calls names
jq '.phases = [{"id":"P1"},{"id":"P2","title":"t"}]' "$g" > "$tmp/idphase.json"
out=$("$GOAL" check "$tmp/idphase.json" 2>&1)
[ "$out" = "OK" ] && pass "check accepts a phase with only an id" || fail "check accepts a phase with only an id (got: $out)"
jq '.phases = [{"title":"no id"}]' "$g" > "$tmp/nophase.json"
out=$("$GOAL" check "$tmp/nophase.json" 2>&1)
[ "$out" = "FAIL $tmp/nophase.json: phases[0]: missing id" ] && pass "control: phase without an id FAILs naming id" || fail "control: phase without an id FAILs naming id (got: $out)"
jq '.goal = {"id":"G-7","title":"Ship the thing","objective":"all of it"}' "$g" > "$tmp/objgoal.json"
out=$("$GOAL" check "$tmp/objgoal.json" 2>&1)
[ "$out" = "OK" ] && pass "check accepts an object goal with title" || fail "check accepts an object goal with title (got: $out)"
jq '.goal = {"objective":"all of it"}' "$g" > "$tmp/objgoal2.json"
out=$("$GOAL" check "$tmp/objgoal2.json" 2>&1)
[ "$out" = "OK" ] && pass "check accepts an object goal with only objective" || fail "check accepts an object goal with only objective (got: $out)"
expect "condition works on an object-goal file" "$GOAL" condition "$tmp/objgoal.json"
jq '.goal = {"id":"G-7"}' "$g" > "$tmp/objgoal3.json"
out=$("$GOAL" check "$tmp/objgoal3.json" 2>&1)
case $out in "FAIL $tmp/objgoal3.json: goal: an object goal needs a non-empty title or objective") pass "control: object goal with neither title nor objective FAILs" ;; *) fail "control: object goal with neither title nor objective FAILs (got: $out)" ;; esac
jq '.goal = 7' "$g" > "$tmp/numgoal.json"
out=$("$GOAL" check "$tmp/numgoal.json" 2>&1)
case $out in "FAIL $tmp/numgoal.json: goal:"*) pass "control: a number goal FAILs" ;; *) fail "control: a number goal FAILs (got: $out)" ;; esac
jq '.openForHuman = [{"id":"Q1","question":"q","status":"open"}] | del(.openCalls)' "$g" > "$tmp/legacy.json"
out=$("$GOAL" check "$tmp/legacy.json" 2>&1)
[ "$out" = "OK" ] && pass "check still reads the legacy openForHuman" || fail "check still reads the legacy openForHuman (got: $out)"
jq '.openForHuman = [{"id":"Q1","question":"q"}] | del(.openCalls)' "$g" > "$tmp/legacy2.json"
out=$("$GOAL" check "$tmp/legacy2.json" 2>&1)
[ "$out" = "FAIL $tmp/legacy2.json: openForHuman[0]: missing status" ] && pass "control: a broken legacy item FAILs under its own key" || fail "control: a broken legacy item FAILs under its own key (got: $out)"
cond=$("$GOAL" condition "$tmp/legacy.json" 2>&1) && pass "condition works on a legacy openForHuman file" || fail "condition works on a legacy openForHuman file ($cond)"
jq '.openForHuman = []' "$g" > "$tmp/both.json"
out=$("$GOAL" check "$tmp/both.json" 2>&1)
case $out in "FAIL $tmp/both.json: openCalls: use one open-calls list, not openCalls and openForHuman") pass "control: both openCalls and openForHuman FAILs naming both" ;; *) fail "control: both keys FAILs naming both (got: $out)" ;; esac
jq 'del(.openCalls)' "$g" > "$tmp/noopen.json"
out=$("$GOAL" check "$tmp/noopen.json" 2>&1)
[ "$out" = "FAIL $tmp/noopen.json: openCalls: must be a list" ] && pass "control: no open-calls list FAILs naming openCalls" || fail "control: no open-calls list FAILs naming openCalls (got: $out)"

# --- desk.sh on a temp goal file
d=$tmp/desk.goal.json
export FLEET_DESK_GOAL=$d
export FLEET_STATE=$tmp/state
dlog=$FLEET_STATE/decisions-log.jsonl
"$GOAL" new "$d" --goal "Run the decisions desk" >/dev/null
out=$("$DESK" add Q1 lane-a "Ship now? (a, rec) yes (b) no" lane-a ORCHESTRATOR 2>&1); rc=$?
[ "$out" = "OK" ] && [ $rc -eq 0 ] && pass "desk add prints OK" || fail "desk add prints OK (rc=$rc out=$out)"
out=$("$DESK" open 2>&1)
has "desk open lists Q1" "$out" "Q1"
has "desk open shows the asker" "$out" "lane-a"
expect "desk add stored relayTo" jq -e '.openCalls[0].relayTo == ["lane-a","ORCHESTRATOR"]' "$d"
"$DESK" add Q2 lane-b "Second call" >/dev/null 2>&1
out=$("$DESK" relayto Q2 add lane-c 2>&1)
[ "$out" = "OK" ] && pass "desk relayto add prints OK" || fail "desk relayto add (out=$out)"
expect "desk relayto stored the target" jq -e '.openCalls[1].relayTo == ["lane-c"]' "$d"
out=$("$DESK" revise Q2 "Second call, revised" 2>&1)
[ "$out" = "OK" ] && expect "desk revise changed the question" jq -e '.openCalls[1].question == "Second call, revised"' "$d" || fail "desk revise (out=$out)"
out=$("$DESK" answer Q1 "yes, ship it" lane-a ORCHESTRATOR 2>"$tmp/desk.err")
[ "$out" = "OK" ] && pass "desk answer prints OK" || fail "desk answer prints OK (out=$out)"
expect "desk answer closed Q1" jq -e '.openCalls[0].status == "answered" and .openCalls[0].answer == "yes, ship it"' "$d"
expect "desk answer appended decision D1" jq -e '.decisions | length == 1 and .[0].id == "D1" and .[0].decision == "yes, ship it"' "$d"
[ -f "$dlog" ] && [ "$(wc -l < "$dlog" | tr -d ' ')" = 1 ] && pass "desk answer appended one decisions-log line" || fail "desk answer appended one decisions-log line"
expect "decisions-log line has id, asker, verbatim, relayedTo, at" jq -e '.id == "Q1" and .asker == "lane-a" and .verbatim == "yes, ship it" and .relayedTo == ["lane-a","ORCHESTRATOR"] and (.at | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T"))' "$dlog"
"$DESK" add Q3 lane-d "Third call" >/dev/null 2>&1
"$DESK" open >/dev/null 2>&1
[ "$(wc -l < "$dlog" | tr -d ' ')" = 1 ] && pass "control: add/open do not touch the decisions log" || fail "control: add/open do not touch the decisions log"
"$DESK" answer Q3 "no, hold" lane-d >/dev/null 2>&1
expect "second answer appends a second line for its own asker" jq -es 'length == 2 and .[1].id == "Q3" and .[1].asker == "lane-d" and .[1].verbatim == "no, hold"' "$dlog"
out=$("$DESK" open 2>&1)
if contains "$out" "Q1"; then fail "desk open no longer lists answered Q1"; else pass "desk open no longer lists answered Q1"; fi
has "desk open still lists Q2" "$out" "Q2"
"$DESK" amend Q1 "and tag it" >/dev/null 2>&1
expect "desk amend extends the decision" jq -e '.decisions[0].decision | contains("amended: and tag it")' "$d"
# issue #207: ROUTE reads only the log, so the amend appends a row there: the whole amended answer, the addendum apart
expect "desk amend appends a decisions-log line marked amend" jq -es 'length == 3 and .[2].id == "Q1" and .[2].amend == true and .[2].amended == "and tag it" and .[2].verbatim == "yes, ship it | amended: and tag it" and .[2].asker == "lane-a" and .[2].relayedTo == ["lane-a","ORCHESTRATOR"] and (.[2].at | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T"))' "$dlog"
expect "desk amend leaves the answer line as it was" jq -es '.[0].verbatim == "yes, ship it" and (.[0].amend | not)' "$dlog"
"$DESK" amend Q3 "but only for a day" ROUTE >/dev/null 2>&1
expect "desk amend with relay targets logs them" jq -es 'length == 4 and .[3].id == "Q3" and .[3].relayedTo == ["ROUTE"] and .[3].verbatim == "no, hold | amended: but only for a day"' "$dlog"
out=$("$DESK" elsewhere Q2 "no (typed in ORCHESTRATOR)" 2>"$tmp/desk.err")
[ "$out" = "OK" ] && expect "desk elsewhere closes Q2" jq -e '.openCalls[1].status == "answered-elsewhere"' "$d" || fail "desk elsewhere (out=$out)"
out=$("$GOAL" check "$d" 2>&1)
[ "$out" = "OK" ] && pass "desk goal file still validates after all edits" || fail "desk goal file validates (out=$out)"
expect "desk wrote ISO-8601 at stamps" jq -e '[.. | objects | .at? | select(. != null)] | all(test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]+Z$"))' "$d"
expect_not "control: desk refuses a missing goal file" env FLEET_DESK_GOAL="$tmp/nope.json" "$DESK" add Q9 x "q"

# --- desk.sh on a legacy openForHuman file: reads and writes that key, never adds openCalls
L=$tmp/legacy-desk.goal.json
jq 'del(.openCalls) | .openForHuman = []' "$tmp/objgoal.json" > "$L"
out=$(FLEET_DESK_GOAL=$L "$DESK" add Q5 lane-z "Legacy call?" lane-z 2>&1)
[ "$out" = "OK" ] && pass "legacy desk add prints OK" || fail "legacy desk add prints OK (out=$out)"
has "legacy desk open lists Q5" "$(FLEET_DESK_GOAL=$L "$DESK" open 2>&1)" "Q5"
FLEET_DESK_GOAL=$L "$DESK" answer Q5 "yes" lane-z >/dev/null 2>&1
expect "legacy desk answer closed Q5 under openForHuman" jq -e '.openForHuman[0].status == "answered" and .openForHuman[0].id == "Q5"' "$L"
expect "legacy desk never added an openCalls key" jq -e 'has("openCalls") | not' "$L"
expect "legacy desk answer appended decision D1" jq -e '.decisions[0].item == "Q5"' "$L"

# --- retire roster.sh (bash 3.2 safe, no declare -A)
if grep -q 'declare -A' "$ROOT/skills/retiring-the-fleet-into-handoffs/roster.sh"; then fail "roster.sh avoids declare -A"; else pass "roster.sh avoids declare -A"; fi
mkdir -p "$tmp/peers"
printf 'Was: old-lane-a\nrest\n' > "$tmp/peers/new-lane-a.md"
out=$(bash "$ROOT/skills/retiring-the-fleet-into-handoffs/roster.sh" "$tmp/peers" old-lane-a old-lane-b 2>&1)
has "roster.sh lists the filed handoff" "$out" "new-lane-a"
has "roster.sh names the missing retiree" "$out" "old-lane-b"
if printf '%s\n' "$out" | grep -E '^  old-lane-a$' >/dev/null; then fail "roster.sh does not flag the filed retiree"; else pass "roster.sh does not flag the filed retiree"; fi

echo "---"
if [ $fails -gt 0 ]; then echo "FAIL test_goal.sh: $fails failing assertion(s)"; exit 1; fi
echo "PASS test_goal.sh: all assertions"
