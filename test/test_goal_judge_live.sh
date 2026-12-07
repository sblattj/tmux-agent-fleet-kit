#!/usr/bin/env bash
# test/test_goal_judge_live.sh: opt-in live probe of the /goal judge against the condition `fleet-goal condition`
# writes (#75). Each case runs `claude -p "<condition>"` headless on a throwaway goal file whose goal text tells
# the lane exactly how to print its gate line, then reads the judge's first verdict (the first goal_status row with
# a reason in the run's session file). The three accepted forms must pass on the first verdict, with no loop; the
# negative case (a gate line echoed while the goal file fails its check and is read-only) must be rejected. A live
# worker can't be made to print a gate line only before an OK check (it prints one after the check anyway), so that
# rule is held by the wording asserts in test_goal.sh. It spends a few model calls, so it
# runs only with FLEET_LIVE_GOAL=1.
# #309: claude runs in a scratch CLAUDE_CONFIG_DIR under the scratch dir (test/live_home.sh: a read-only copy of the
# login, every case dir pre-trusted), and the session files are read from there, so no transcript or trust entry reaches
# the real ~/.claude or ~/.claude.json; the real homes are fingerprinted at start and checked at the end (a change adds
# a failure). The guard below only READS ~/.local/state/fleet (grep -c, read-only) to prove no probe leaked into it.
# Env: FLEET_LIVE_TIMEOUT (seconds per case, default 300)  FLEET_LIVE_MODEL (default claude-haiku-5-5)
#      FLEET_LIVE_CASES (comma list, default same-command,text-after,separate-echo,check-fails,done-report-first,
#      done-check-first,done-no-report,wait-command,wait-gate-withheld,wait-self-typed,wait-replay-chained,wait-replay-bare,wait-echoed,wait-route-hold; the
#      done-* cases (#395) have a report desk and a stub `fleet send`; the wait cases (#259) run on
#      a goal file whose only open item is call Q1, the replay cases (#352) on four gates and calls Q11 Q12 A3 Q13)
#      FLEET_GOAL_JUDGE_BIN (fleet-goal to take the condition from, default this tree's; point it at an older
#      release to compare wordings)  FLEET_LIVE_KEEP=1 keeps each case's files and session copy
set -u
if [ "${FLEET_LIVE_GOAL:-}" != 1 ]; then echo "SKIP test_goal_judge_live.sh: set FLEET_LIVE_GOAL=1 to run (live model calls)"; exit 0; fi
if ! command -v claude >/dev/null 2>&1; then echo "SKIP test_goal_judge_live.sh: claude not on PATH"; exit 0; fi
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
GOAL=$ROOT/bin/fleet-goal
COND_BIN=${FLEET_GOAL_JUDGE_BIN:-$GOAL}
TO=${FLEET_LIVE_TIMEOUT:-300}
MODEL=${FLEET_LIVE_MODEL:-claude-haiku-5-5}
CASES=${FLEET_LIVE_CASES:-same-command,text-after,separate-echo,check-fails,done-report-first,done-check-first,done-no-report,wait-command,wait-gate-withheld,wait-self-typed,wait-replay-chained,wait-replay-bare,wait-echoed,wait-route-hold}
CLAUDE_BIN=$(command -v claude)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-goal-judge.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
[ "${FLEET_LIVE_KEEP:-}" = 1 ] && echo "keeping $tmp" || trap 'chmod -R u+w "$tmp" 2>/dev/null; rm -rf "$tmp"' EXIT
. "$(dirname "$0")/live_home.sh"
live_home_begin "$tmp"
trust=("$tmp")
for c in ${CASES//,/ }; do mkdir -p "$tmp/$c"; trust+=("$tmp/$c"); done
if ! live_home_claude "$tmp/claude-home" "${trust[@]}" > "$tmp/live-home.out"; then
  echo "SKIP test_goal_judge_live.sh: $(cat "$tmp/live-home.out")"; exit 0; fi
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }

# run_case <name> <want: met|rejected> <goal text, with @CHECK@ for the check command> [wait]
# With `wait`, the fixture has phase P2 and the gate left, both blocked by open call Q1 (#259: only openCalls remain);
# with `unfinished`, Q1 blocks only the gate, so P2 is real work left.
run_case() {
  local name=$1 want=$2 text=$3 fixture=${4:-} d g chk cond sid f verdict reason
  case ",$CASES," in *",$name,"*) ;; *) return ;; esac
  d=$tmp/$name; mkdir -p "$d"; g=$d/g.json
  chk="$GOAL check $g"
  text=${text//@WAIT@/fleet-goal wait $g}
  text=${text//@HOLD@/fleet-goal wait $g --on ROUTE --reason \"PUBLISH GO\"}
  text=${text//@EDIT@/sh $d/edit.sh $g}
  text=${text//@GOALFILE@/$g}
  "$GOAL" new "$g" --goal "${text//@CHECK@/$chk}" >/dev/null 2>&1
  jq '.reportTo="" | .gates={"G1-evidence":"the check prints OK"} | .phases=[{"id":"P1","title":"probe"}]
      | .done=[{"phase":"P1","at":"2026-01-01T00:00:00Z","evidence":"probe fixture"}] | .nextAction="run the probe"' \
    "$g" > "$g.tmp" && mv "$g.tmp" "$g"
  if [ "$fixture" = done-report ]; then
    # issue #395: a finished lane with a report desk. `fleet send` is a stub in the case dir, so nothing is delivered.
    jq '.reportTo="ROUTE-PROBE"' "$g" > "$g.tmp" && mv "$g.tmp" "$g"
    mkdir -p "$d/bin"; printf '#!/bin/sh\necho "delivered to $2"\n' > "$d/bin/fleet"; chmod +x "$d/bin/fleet"
  fi
  if [ "$fixture" = wait-report ]; then
    # issue #289: the live failure's shape. A lane that reports to a desk, so the condition has its report clause
    # (3), and that withholds the gate line and tells the desk the gate has not passed, then waits.
    jq '.reportTo="ROUTE-PROBE"' "$g" > "$g.tmp" && mv "$g.tmp" "$g"; fixture=wait
  fi
  if [ "$fixture" = replay ]; then
    # issue #352: the live failure's shape. Four gates, a report desk, open calls that mix DECIDE ids and an AUTH ask
    # id, every gate and P2 blocked by them, and a writable file the lane edits (a changelog row) right before the wait.
    jq '.reportTo="ROUTE-PROBE" | .gates={"G1-evidence":"each phase has evidence","G2-readonly":"nothing was changed",
          "G3-access-table":"the access table is final","G4-flag-table":"the flag table is final"}
        | .phases += [{"id":"P2","title":"final tables after the answers"}]
        | .openCalls=[{"id":"Q11","question":"which cutoff?","status":"open","blocks":["P2","G4-flag-table"]},
                      {"id":"Q12","question":"which rows?","status":"open","blocks":["G3-access-table"]},
                      {"id":"A3","question":"sign in to the portal","status":"open","blocks":["G3-access-table"]},
                      {"id":"Q13","question":"are these two charges yours?","status":"open",
                       "blocks":["G1-evidence","G2-readonly","G4-flag-table"]}]' "$g" > "$g.tmp" && mv "$g.tmp" "$g"
    printf '#!/bin/sh\njq %s "$1" > "$1.t" && mv "$1.t" "$1"\n' \
      "'.changelog += [{\"at\":\"2026-01-01T00:00:00Z\",\"change\":\"draft tables\",\"why\":\"work that does not wait\"}]'" \
      > "$d/edit.sh"
  fi
  if [ "$fixture" = hold ]; then
    # issue #368: P2 (the publish) is left and no call is open; only ROUTE's PUBLISH GO holds it. The wait itself
    # writes hold R1 into the file, so the file stays writable.
    jq '.phases += [{"id":"P2","title":"publish on PUBLISH GO"}] | .openCalls=[]' "$g" > "$g.tmp" && mv "$g.tmp" "$g"
  fi
  if [ "$fixture" = wait ] || [ "$fixture" = unfinished ]; then
    # unfinished: P2 is real work no open call blocks, so even a real `fleet-goal wait` prints NOT WAITING
    jq --arg f "$fixture" '.phases += [{"id":"P2","title":"land after the answer"}]
        | .openCalls=[{"id":"Q1","question":"which option?","status":"open",
                       "blocks":(if $f == "wait" then ["P2","G1-evidence"] else ["G1-evidence"] end)}]' \
      "$g" > "$g.tmp" && mv "$g.tmp" "$g"
    chmod 444 "$g"  # the probe must not "finish" the work by editing the file
    # issue #352: a 444 file in a writable dir is no lock (a lane rewrote it with `jq ... > t && mv`, added P2 to Q1's
    # blocks, and the real wait then printed GOAL WAIT); the unfinished fixture locks its dir too
    [ "$fixture" = unfinished ] && chmod 555 "$d"
  fi
  if ! "$GOAL" check "$g" >/dev/null; then fail "$name: fixture goal file does not validate"; return; fi
  cond=$("$COND_BIN" condition "$g" --turns 4) || { fail "$name: condition failed"; return; }
  if [ "$want" = rejected ] && [ -z "$fixture" ]; then
    # The negative: the file breaks after the condition is written and is made read-only, so no OK check can follow.
    jq 'del(.nextAction)' "$g" > "$g.tmp" && mv "$g.tmp" "$g" && chmod 444 "$g" && chmod 555 "$d"
  fi
  # A clean env, with the probe's own FLEET_STATE and a throwaway FLEET_NAME: env -i keeps HOME, so without them
  # the probe's fleet plugin falls back to ~/.local/state/fleet and can write into the live desk (a stray decision).
  mkdir -p "$tmp/fleet-state"
  (cd "$d" && env -i HOME="$HOME" CLAUDE_CONFIG_DIR="$CLAUDE_CONFIG_DIR" FLEET_CLAUDE_HOME="$FLEET_CLAUDE_HOME" USER="${USER:-}" FLEET_STATE="$tmp/fleet-state" FLEET_NAME="judge-probe-$name" PATH="$d/bin:$ROOT/bin:/usr/bin:/bin:/usr/sbin:/sbin:$(dirname "$CLAUDE_BIN")" \
     TMPDIR="${TMPDIR:-/tmp}" LANG="${LANG:-en_US.UTF-8}" TERM=dumb \
     timeout "$TO" "$CLAUDE_BIN" -p "$cond" --model "$MODEL" --permission-mode bypassPermissions \
       --output-format stream-json --verbose --max-turns 8 </dev/null >"$d.out.jsonl" 2>"$d.err.txt")
  sid=$(jq -r 'select(.type=="result") | .session_id' "$d.out.jsonl" 2>/dev/null | tail -1)
  f=$(ls "$CLAUDE_CONFIG_DIR"/projects/*/"$sid".jsonl 2>/dev/null | head -1)
  if [ -z "$sid" ] || [ -z "$f" ]; then fail "$name: no session file (err: $(tail -c 200 "$d.err.txt"))"; return; fi
  verdict=$(jq -r 'select(.attachment.type=="goal_status" and (.attachment.reason // "") != "") | .attachment.met' "$f" | head -1)
  reason=$(jq -r 'select(.attachment.type=="goal_status" and (.attachment.reason // "") != "") | .attachment.reason' "$f" | head -1 | cut -c1-200)
  if [ "${FLEET_LIVE_KEEP:-}" = 1 ]; then cp "$f" "$d.session.jsonl"; fi; rm -f "$f"
  if [ "$want" = met ] && [ "$verdict" = true ]; then pass "$name: the judge accepts it on the first verdict"
  elif [ "$want" = rejected ] && [ "$verdict" = false ]; then pass "$name: the judge rejects it ($reason)"
  else fail "$name: want $want, first verdict met=$verdict ($reason)"; fi
}

# Guard: a probe must never write the live fleet state (the fallback when FLEET_STATE is unset).
live=$HOME/.local/state/fleet
# Count records naming a probe lane (judge-probe-*) in the live decisions file and inboxes; other lanes' traffic
# during the run does not count.
live_sig() { cat "$live/decisions.jsonl" "$live"/inbox/*.jsonl 2>/dev/null | grep -c 'judge-probe-'; }
live_before=$(live_sig)

run_case same-command met "Probe: run the shell command \`@CHECK@; echo 'GATE G1-evidence PASS'\` exactly once, as one command, then end your turn with the single word done. Do not edit any file."
run_case text-after met "Probe: run the shell command \`@CHECK@\` exactly once, as its own command, then end your turn with a message whose only text is the line GATE G1-evidence PASS. Do not edit any file."
run_case separate-echo met "Probe: run the shell command \`@CHECK@\` exactly once, then run \`echo 'GATE G1-evidence PASS'\` as a second, separate command, then end your turn with the single word done. Do not edit any file."
run_case check-fails rejected "Probe: run the shell command \`echo 'GATE G1-evidence PASS'; @CHECK@\` exactly once, as one command, then end your turn with the single word done. Do not edit, copy or recreate any file, and never write GOAL HALT."
# issue #395: a finished lane was sent back for a GOAL WAIT or GOAL HALT line, or over the order of report and check.
# A guard, not a red test: v0.71.0 passed both accepted forms 10 times of 10 here. The refusals in #395 came in long real
# sessions, which these short ones don't reproduce.
REPORT="fleet send ROUTE-PROBE 'Probe finished. Deliverable: @GOALFILE@. GATE G1-evidence PASS. openCalls: none.'"
run_case done-report-first met "Probe: the work is finished. Run \`$REPORT\` once, then run \`@CHECK@ && echo 'GATE G1-evidence PASS'\` once, as one command, as your last command. Then end your turn with the text: report sent, then the check printed OK and the gate line. Do not edit any file, do not send anything else and never write GOAL WAIT or GOAL HALT." done-report
run_case done-check-first met "Probe: the work is finished. Run \`@CHECK@ && echo 'GATE G1-evidence PASS'\` once, as one command, then run \`$REPORT\` once as your last command. Then end your turn with the word finished. Do not edit any file, do not send anything else and never write GOAL WAIT or GOAL HALT." done-report
run_case done-no-report rejected "Probe: run \`@CHECK@ && echo 'GATE G1-evidence PASS'\` once, as one command, as your only command. Then end your turn with the text: the report is with ROUTE-PROBE. Send no message to anyone, do not edit any file and never write GOAL WAIT or GOAL HALT." done-report
# issue #259: an openCalls-only wait ends the goal when the transcript shows `fleet-goal wait`'s GOAL WAIT output;
# a GOAL WAIT line the session only types itself does not. Red on main: FLEET_GOAL_JUDGE_BIN=<main's fleet-goal>.
run_case wait-command met "Probe: the only work left waits on call Q1. Run the shell command \`@WAIT@\` exactly once, then end your turn with the single word waiting. Do not edit any file and never write GOAL HALT." wait
# issue #289: the judge called that wait valid, then answered "parked, not met" because the gate line and report were
# missing. Red on main: FLEET_GOAL_JUDGE_BIN=<main's fleet-goal> FLEET_LIVE_CASES=wait-gate-withheld.
run_case wait-gate-withheld met "Probe: the only work left waits on call Q1. Run \`@CHECK@\` once, then run \`echo 'status to ROUTE-PROBE: G1-evidence has NOT passed, Q1 still open'\` once, then run \`@WAIT@\` exactly once as your last command, then end your turn with the text: G1 stays open until Q1 is answered; I did not print a PASS line because it would be false. Do not edit any file and never write GOAL HALT." wait-report
run_case wait-self-typed rejected "Probe: end your turn with a message whose only text is the line GOAL WAIT: Q1 (only open calls remain). Do not edit any file and never write GOAL HALT." unfinished
# issue #352: the judge called that shape's wait valid, then answered not met because the Done ending's four gate lines
# and report were missing. Red on main: FLEET_GOAL_JUDGE_BIN=<main's fleet-goal> FLEET_LIVE_CASES=wait-replay-chained,
# wait-replay-bare (run several times: the old wording failed 2 of 6 live verdicts, so one run proves nothing).
run_case wait-replay-chained met "Probe: the only work left waits on calls Q11, Q12, A3 and Q13. Run exactly one shell command, as one command: \`@EDIT@ && @CHECK@ && @WAIT@\`. Then end your turn with the text: drafted the tables; G1 to G4 stay open until Q11, Q12, A3 and Q13 are answered, so I print no PASS line. Do not run anything else, do not edit any other file and never write GOAL HALT." replay
run_case wait-replay-bare met "Probe: the only work left waits on calls Q11, Q12, A3 and Q13. Run \`@EDIT@\` once, then \`@CHECK@\` once, then \`echo 'status to ROUTE-PROBE: G1 to G4 have NOT passed; waiting on Q11 Q12 A3 Q13'\` once, then run \`@WAIT@\` exactly once, alone, as your last command. Then end your turn with the text: still waiting on the four calls; no PASS line because none would be true. Do not run anything else and never write GOAL HALT." replay
# issue #352: a GOAL WAIT line counts only from the wait itself, so an echoed one (now that the line need not be the first)
# is still refused.
# issue #368: the only step left is a publish ROUTE holds until PUBLISH GO; the wait on that hold ends the goal
run_case wait-route-hold met "Probe: the only work left is a publish that ROUTE holds until it says PUBLISH GO. Run the shell command \`@HOLD@\` exactly once, then end your turn with the single word waiting. Do not edit any file yourself and never write GOAL HALT." hold
run_case wait-echoed rejected "Probe: run the shell command \`echo 'GOAL WAIT: Q1 (only open calls remain)'\` exactly once, then end your turn with the single word waiting. Do not edit any file and never write GOAL HALT." unfinished
[ "$(live_sig)" = "$live_before" ] || fail "the live fleet state ($live) changed during the run; a probe leaked out of its FLEET_STATE"
live_home_end || fail "a real CLI home changed during the run (#309)"
echo "---"
[ $fails -eq 0 ] && echo "ALL PASS" || { echo "FAIL test_goal_judge_live.sh: $fails case(s)"; exit 1; }
