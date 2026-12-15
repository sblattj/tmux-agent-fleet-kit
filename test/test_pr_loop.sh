#!/usr/bin/env bash
# End-to-end tests for `fleet pr-loop` (issue #115): sweep -> one standing loop lane per PR that waits on us, with no
# prompt; idempotent starts; the role guard; wake through `fleet send`; the park guard in fleet tick / fleet park;
# one real `fleet launch` of a loop lane with the stub claude CLI. Private tmux server, temp state and homes, a
# stub `fleet` (FLEET_BIN) for the launches it counts. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/prltest.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=prltest-$$
export FLEET_TMUX_SESSION=prls
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_TICK_NO_MESH_SCAN=1
export FLEET_SIDE_WATCH_SPAWN=0
unset FLEET_ROLE FLEET_NAME FLEET_BIN TMUX FLEET_PR_LOOP_TICKET_RE
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W"
# issue #354: the sweep and every loop act only on prSweep.repos
printf '%s\n' '{"prSweep": {"hosts": [{"kind": "github"}], "repos": ["acme/widget", "acme/gadget", "acme/real"]}}' > "$FLEET_STATE/watch.json"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

HEAD=c0ffee1234567890c0ffee1234567890c0ffee12
OLD=abad1dea00000000abad1dea00000000abad1dea
snap() { # key author reviewers-json state threads-json tasks-json stamp-json lastReviewed [ticket-json]
  jq -cn --arg k "$1" --arg a "$2" --argjson rv "$3" --arg st "$4" --argjson th "$5" --argjson tk "$6" \
    --argjson stamp "$7" --arg lr "$8" --argjson ticket "${9:-null}" --arg h "$HEAD" \
    '{pr:{key:$k,url:("https://example.invalid/"+($k|sub("#";"/pull/"))),state:$st,author:$a,title:("Change "+$k),
      branch:"feature/x",reviewers:$rv,build:"passing",reviewState:"pending",headSha:$h},
      me:{ids:["me-example"]},threads:$th,tasks:$tk,lastReviewedSha:(if $lr=="" then null else $lr end),myStamp:$stamp}
     + (if $ticket then {ticket:$ticket} else {} end)'
}
QUIET_THREAD='[{"id":"T1","resolved":false,"comments":[{"author":"dev-example","at":"2026-11-20T10:00:00Z","body":"q"},{"author":"me-example","at":"2026-11-20T11:00:00Z","body":"a"}]}]'
FIXED_THREAD='[{"id":"T7","resolved":false,"comments":[{"id":"c1","author":"me-example","at":"2026-11-20T09:00:00Z","body":"blocking"},{"id":"c2","author":"dev-example","at":"2026-11-21T09:00:00Z","body":"fixed in f1e2d3c4b5a6","replyTo":"c1"}]}]'
STAMP_HEAD="{\"value\":\"approved\",\"sha\":\"$HEAD\"}"
STAMP_OLD="{\"value\":\"needs-work\",\"sha\":\"$OLD\"}"

# ================================================================ 1. sweep: N pending -> N loop lanes, no prompt
export FLEET_BIN=$HERE/fixtures/pr-loop/fakefleet
{
  snap acme/widget#1 dev-example '["me-example"]' open "$FIXED_THREAD" '[]' "$STAMP_OLD" "$OLD"   # fix claimed
  snap acme/widget#2 dev-example '["me-example"]' open '[]' '[]' null ""                         # never reviewed
  snap acme/gadget#3 build-bot '["other-example"]' open '[{"id":"T9","resolved":false,"comments":[{"author":"other-example","at":"2026-11-20T10:00:00Z","body":"rename?"}]}]' '[{"open":false}]' null "" '{"id":"PROJ-123","assignee":"me-example"}'  # bot PR on our ticket
  snap acme/widget#4 dev-example '["me-example"]' open "$QUIET_THREAD" '[{"open":false}]' "$STAMP_HEAD" "$HEAD"   # waits on them
  snap acme/widget#5 dev-example '["me-example"]' merged '[]' '[{"open":true}]' null ""            # done
  snap acme/widget#6 dev-example '["other-example"]' open '[]' '[{"open":true}]' null ""           # not ours
} > "$T/sweep.jsonl"
out=$("$FLEET" pr-loop sweep "$T/sweep.jsonl" --dir "$W" < /dev/null 2>&1); rc=$?
printf '%s\n' "$out" | sed 's/^/    /'
eq "sweep exits 0" 0 "$rc"
eq "sweep prints one line per PR" 6 "$(printf '%s\n' "$out" | grep -c .)"
eq "3 pending PRs -> 3 START lines" 3 "$(printf '%s\n' "$out" | grep -c '^START ')"
eq "3 pending PRs -> 3 fleet launch calls" 3 "$(grep -c '^launch ' "$FLEET_STATE/fake.log")"
t "launch uses the goal-lane path: --cli claude <lane> goal <condition file>" grep -qE '^launch --cli claude .*prl-widget-1 goal /.*prl-widget-1\.cond\.txt role=$' "$FLEET_STATE/fake.log"
t "the bot-opened PR on our ticket runs as author" bash -c 'printf "%s" "$1" | grep -q "^START acme/gadget#3 .*as=author"' _ "$out"
t "the fixed-in-sha PR runs as reviewer with a re-review + stamp + resolve next action" bash -c 'printf "%s" "$1" | grep "^START acme/widget#1 " | grep -q "re-review.*stamp.*resolve"' _ "$out"
t "waiting-on-them PR is skipped" bash -c 'printf "%s" "$1" | grep -q "^SKIP acme/widget#4 .*waiting-on-them"' _ "$out"
t "merged PR is skipped as done" bash -c 'printf "%s" "$1" | grep -q "^SKIP acme/widget#5 .*done"' _ "$out"
t "a PR that is not ours is skipped" bash -c 'printf "%s" "$1" | grep -q "^SKIP acme/widget#6 .*not-ours"' _ "$out"
t "nothing was sent to DECIDE (no rollup)" bash -c '! grep -q "send DECIDE" "$1/fake.log" && [ ! -e "$1/inbox/DECIDE.jsonl" ]' _ "$FLEET_STATE"
eq "registry holds 3 loops" 3 "$(jq '.loops|length' "$FLEET_STATE/pr-loops.json")"
eq "a started loop is waiting-on-us in the registry (park guard sees it at once)" waiting-on-us "$(jq -r '.loops["acme/widget#2"].state' "$FLEET_STATE/pr-loops.json")"
g=$FLEET_STATE/pr-loops/prl-widget-1.goal.json
t "the loop goal file validates (fleet-goal check)" "$HERE/../bin/fleet-goal" check "$g"
t "the goal names the eval/update/wake loop and the one-DECIDE-call gate" bash -c 'for w in "fleet pr-loop eval" "fleet pr-loop update" decision_open "pr-loop wake" waiting-on-us; do grep -qF "$w" "$1" || exit 1; done' _ "$g"
t "the condition file passes the real launcher's goal lint (dry run)" env -u FLEET_BIN "$FLEET" launch --dry-run --no-desks --dir "$W" lintcheck goal "$FLEET_STATE/pr-loops/prl-widget-1.cond.txt"

# idempotent: a second sweep launches nothing
out=$("$FLEET" pr-loop sweep "$T/sweep.jsonl" --dir "$W" < /dev/null 2>&1)
eq "a second sweep launches nothing more" 3 "$(grep -c '^launch ' "$FLEET_STATE/fake.log")"
t "a second sweep reports the live loops" bash -c 'printf "%s" "$1" | grep -q "^LIVE acme/widget#1 "' _ "$out"
out=$("$FLEET" pr-loop start acme/widget#1 --as reviewer --dir "$W" 2>&1); rc=$?
eq "start on a live loop exits 0" 0 "$rc"
eq "start on a live loop launches nothing" 3 "$(grep -c '^launch ' "$FLEET_STATE/fake.log")"
# a parked loop is woken (fleet send reopens it), not relaunched
jq '.["prl-widget-2"].status="parked"' "$FLEET_STATE/roster.json" > "$T/r" && mv "$T/r" "$FLEET_STATE/roster.json"
out=$("$FLEET" pr-loop sweep "$T/sweep.jsonl" --dir "$W" < /dev/null 2>&1)
t "a parked loop whose PR waits on us is woken by the sweep" bash -c 'printf "%s" "$1" | grep -q "^WAKE acme/widget#2 " && grep -q "^send prl-widget-2 " "$2/fake.log"' _ "$out" "$FLEET_STATE"
eq "and not relaunched" 3 "$(grep -c '^launch ' "$FLEET_STATE/fake.log")"
# a failed launch leaves nothing that blocks a retry
out=$(FAKE_LAUNCH_FAIL=1 "$FLEET" pr-loop start acme/widget#40 --as reviewer --dir "$W" 2>&1); rc=$?
t "a failed launch exits non-zero with FAIL" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q FAIL' _ "$rc" "$out"
eq "a failed launch registers no loop" null "$(jq -r '.loops["acme/widget#40"]' "$FLEET_STATE/pr-loops.json")"
t "a retry after a failed launch launches" "$FLEET" pr-loop start acme/widget#40 --as reviewer --dir "$W"

# dry run writes nothing
n0=$(grep -c '^launch ' "$FLEET_STATE/fake.log")
out=$("$FLEET" pr-loop start acme/widget#41 --as author --dry-run 2>&1); rc=$?
eq "start --dry-run exits 0" 0 "$rc"
t "start --dry-run prints the launch it would run" bash -c 'printf "%s" "$1" | grep -q "would run: .*launch --cli claude .*prl-widget-41 goal"' _ "$out"
eq "start --dry-run launches nothing" "$n0" "$(grep -c '^launch ' "$FLEET_STATE/fake.log")"
t "start --dry-run writes no goal file" test ! -e "$FLEET_STATE/pr-loops/prl-widget-41.goal.json"

# ================================================================ 2. role guard
out=$(FLEET_ROLE=worker "$FLEET" pr-loop start acme/widget#50 --as reviewer 2>&1); rc=$?
t "a worker can't start a loop" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role worker can.t"' _ "$rc" "$out"
out=$(FLEET_ROLE=decide "$FLEET" pr-loop sweep "$T/sweep.jsonl" 2>&1); rc=$?
t "DECIDE can't sweep" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role decide can.t"' _ "$rc" "$out"
t "ROUTE can start a loop" env FLEET_ROLE=route "$FLEET" pr-loop start acme/widget#51 --as reviewer --dir "$W"
snap acme/widget#1 dev-example '["me-example"]' open "$QUIET_THREAD" '[]' "$STAMP_HEAD" "$HEAD" > "$T/one.json"
t "the loop lane (worker) can update its loop" env FLEET_ROLE=worker "$FLEET" pr-loop update acme/widget#1 "$T/one.json"
eq "update recorded waiting-on-them" waiting-on-them "$(jq -r '.loops["acme/widget#1"].state' "$FLEET_STATE/pr-loops.json")"
t "a worker can eval" env FLEET_ROLE=worker "$FLEET" pr-loop eval "$T/one.json"

# ================================================================ 3. ls and wake
out=$("$FLEET" pr-loop ls 2>&1)
t "ls has one line per loop with key, as, lane, state" bash -c 'printf "%s" "$1" | grep "acme/widget#1 " | grep -q "reviewer.*prl-widget-1.*waiting-on-them"' _ "$out"
t "ls shows the author loop" bash -c 'printf "%s" "$1" | grep "acme/gadget#3 " | grep -q "author.*prl-gadget-3.*waiting-on-us"' _ "$out"
: > "$FLEET_STATE/fake.log"
out=$(FLEET_ROLE=watch "$FLEET" pr-loop wake acme/widget#1 --why "new comment" 2>&1); rc=$?
eq "wake exits 0" 0 "$rc"
t "wake goes through fleet send to the loop lane" grep -qE '^send prl-widget-1 PR-LOOP WAKE acme/widget#1.*new comment' "$FLEET_STATE/fake.log"
out=$("$FLEET" pr-loop wake acme/widget#999 2>&1); rc=$?
t "wake of an unknown loop fails loud" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q FAIL' _ "$rc" "$out"

# ================================================================ 4. park guard
unset FLEET_BIN
uid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
cp "$HERE/fixtures/lifecycle/claude-achieved.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(uid 1).jsonl"
cp "$HERE/fixtures/lifecycle/claude-achieved.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(uid 2).jsonl"
jq --arg s1 "$(uid 1)" --arg s2 "$(uid 2)" --arg d "$W" \
  '.["prl-widget-2"] = {name:"prl-widget-2",cli:"claude",role:"worker",mode:"goal",status:"live",pane:"%901",session_id:$s1,dir:$d,model:"opus",at:"2026-01-01T00:00:00Z"}
 | .["plain"] = {name:"plain",cli:"claude",role:"worker",mode:"goal",status:"live",pane:"%901",session_id:$s2,dir:$d,model:"opus",at:"2026-01-01T00:00:00Z"}' \
  "$FLEET_STATE/roster.json" > "$T/r" && mv "$T/r" "$FLEET_STATE/roster.json"
act() { "$FLEET" tick --json | jq -r --arg n "$1" '.[]|select(.name==$n)|.action'; }
eq "control: a plain worker with an achieved goal -> park" park "$(act plain)"
# issue #368: a worker whose goal ended on a ROUTE-hold GOAL WAIT is park (its marker never keeps it)
GH=$T/plain-hold.goal.json
"$HERE/../bin/fleet-goal" new "$GH" --goal "hold" --report-to ROUTE >/dev/null
gw=$(FLEET_NAME=plain "$HERE/../bin/fleet-goal" wait "$GH" --on ROUTE --reason "PUBLISH GO" 2>&1); rc=$?
t "a ROUTE hold wait prints GOAL WAIT R1 and leaves the marker" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "^GOAL WAIT: R1" && test -s "$3"' _ "$rc" "$gw" "$FLEET_STATE/goal-wait/plain.json"
eq "a worker on a ROUTE-hold GOAL WAIT is park (#368)" park "$(act plain)"
rm -f "$FLEET_STATE/goal-wait/plain.json"
eq "a loop lane whose PR waits on us is never park" keep-pr-loop "$(act prl-widget-2)"
# issue #259: a loop lane that ended its goal on a GOAL WAIT (only its open calls left); #273: tick parks it
G=$T/prl-wait.goal.json
jq '.done=[{"phase":"P1-snapshot"},{"phase":"P2-eval"},{"phase":"P3-work"}] | .openCalls=[{"id":"Q1","question":"approve?","status":"open","blocks":["P4-decide","P5-wait","G1-pr-loop-eval-done"]}]' \
  "$FLEET_STATE/pr-loops/prl-widget-2.goal.json" > "$G"
gw=$(FLEET_NAME=prl-widget-2 "$HERE/../bin/fleet-goal" wait "$G" 2>&1); rc=$?
t "a pr-loop goal with only its open call left prints GOAL WAIT" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "^GOAL WAIT: Q1"' _ "$rc" "$gw"
t "the pr-loop GOAL WAIT left the re-arm marker" test -s "$FLEET_STATE/goal-wait/prl-widget-2.json"
cond='/goal pr loop. Or stop after 3 turns.'
python3 - "$FLEET_CLAUDE_HOME/projects/slug/$(uid 1).jsonl" "$cond" "$gw" <<'PYW'
import json, sys
path, cond, gw = sys.argv[1], sys.argv[2], sys.argv[3]
rows = [{"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Goal set: pr loop</local-command-stdout>"}},
        {"type": "attachment", "attachment": {"type": "goal_status", "met": False, "sentinel": True, "condition": cond}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": gw}]}},
        {"type": "attachment", "attachment": {"type": "goal_status", "met": True, "condition": cond,
                                              "reason": "the transcript shows GOAL WAIT: Q1 from fleet-goal wait"}}]
with open(path, "w") as f:
    for r in rows:
        f.write(json.dumps(r) + "\n")
PYW
eq "a loop lane on a GOAL WAIT while its PR waits on us is park (#273)" park "$(act prl-widget-2)"
rm -f "$FLEET_STATE/goal-wait/prl-widget-2.json"
out=$("$FLEET" park prl-widget-2 --no-compact 2>&1); rc=$?
t "fleet park refuses a loop lane whose PR waits on us" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "waits on us"' _ "$rc" "$out"
eq "the refused lane is still live" live "$(jq -r '.["prl-widget-2"].status' "$FLEET_STATE/roster.json")"
# issue #786: the same lane once its PR is a draft and prSweep.reviewDrafts is false: no review waits on us, so
# lane-state (the park guard), tick and park agree, with no GOAL WAIT marker (a wake that re-arms the goal voids it)
cp "$FLEET_STATE/watch.json" "$T/watch.saved"
jq '.prSweep.reviewDrafts = false' "$T/watch.saved" > "$FLEET_STATE/watch.json"
snap acme/widget#2 dev-example '["me-example"]' open '[]' '[]' null "" | jq -c '.pr.draft = true' > "$T/draft2.json"
"$FLEET" pr-loop update acme/widget#2 "$T/draft2.json" >/dev/null 2>&1
eq "a reviewer loop on a draft with reviewDrafts false is waiting-on-them (#786)" waiting-on-them "$(jq -r '.loops["acme/widget#2"].state' "$FLEET_STATE/pr-loops.json")"
eq "lane-state prints nothing for it (#786)" "" "$("$FLEET" pr-loop lane-state prl-widget-2)"
eq "tick says park for it with no GOAL WAIT marker (#786)" park "$(act prl-widget-2)"
out=$("$FLEET" park prl-widget-2 --no-compact 2>&1); rc=$?
eq "the park guard takes it, agreeing with tick (#786)" 0 "$rc"
eq "the draft lane is parked" parked "$(jq -r '.["prl-widget-2"].status' "$FLEET_STATE/roster.json")"
# restore the lane and its waiting-on-us state for the cases below
cp "$T/watch.saved" "$FLEET_STATE/watch.json"
snap acme/widget#2 dev-example '["me-example"]' open '[]' '[]' null "" > "$T/ready2.json"
"$FLEET" pr-loop update acme/widget#2 "$T/ready2.json" >/dev/null 2>&1
jq '.["prl-widget-2"].status = "live"' "$FLEET_STATE/roster.json" > "$T/r" && mv "$T/r" "$FLEET_STATE/roster.json"
eq "control: ready again, the loop waits on us" waiting-on-us "$(jq -r '.loops["acme/widget#2"].state' "$FLEET_STATE/pr-loops.json")"

# issue #273: a loop lane whose goal ended on GOAL WAIT is idle until an answer or a wake: tick parks it, park takes it
GW=$T/prl-widget-2.goal.json
python3 - "$HERE/../lib" "$GW" <<'PYX'
import sys, json; sys.path.insert(0, sys.argv[1])
import fleet_pr_loop as P
d = P.goal_doc("acme/widget#2", "reviewer", "prl-widget-2")
d.update({"reportTo": "ROUTE", "owner": "ROUTE", "createdAt": "2026-01-01T00:00:00Z", "lastReconciled": "2026-01-01T00:00:00Z",
          "done": [], "decisions": [], "changelog": [],
          "openCalls": [{"id": "Q7", "question": "post the reply?", "status": "open"}]})
json.dump(d, open(sys.argv[2], "w"), indent=2)
PYX
eq "control: a loop lane with no GOAL WAIT marker stays keep-pr-loop" keep-pr-loop "$(act prl-widget-2)"
out=$(FLEET_NAME=prl-widget-2 "$HERE/../bin/fleet-goal" wait "$GW" 2>&1)
t "fleet-goal wait says GOAL WAIT for the loop's open call" bash -c 'printf "%s" "$1" | grep -q "^GOAL WAIT: Q7"' _ "$out"
eq "a loop lane whose goal ended on GOAL WAIT -> park" park "$(act prl-widget-2)"
touch -t 203001010000 "$GW"
eq "an edit to the goal file after the wait voids the marker -> keep-pr-loop" keep-pr-loop "$(act prl-widget-2)"
FLEET_NAME=prl-widget-2 "$HERE/../bin/fleet-goal" wait "$GW" >/dev/null 2>&1
out=$("$FLEET" park prl-widget-2 --no-compact 2>&1); rc=$?
eq "the park guard takes a GOAL WAIT loop lane without --force" 0 "$rc"
eq "the GOAL WAIT loop lane is parked" parked "$(jq -r '.["prl-widget-2"].status' "$FLEET_STATE/roster.json")"
jq '.["prl-widget-2"].status="live" | .["prl-widget-2"].pane="%901"' "$FLEET_STATE/roster.json" > "$T/r" && mv "$T/r" "$FLEET_STATE/roster.json"
rm -f "$FLEET_STATE/goal-wait/prl-widget-2.json"
snap acme/widget#2 dev-example '["me-example"]' open "$QUIET_THREAD" '[]' "$STAMP_HEAD" "$HEAD" > "$T/two.json"
"$FLEET" pr-loop update acme/widget#2 "$T/two.json" >/dev/null
eq "once the PR waits on them the loop lane may park" park "$(act prl-widget-2)"
jq '.loops["acme/widget#2"].state="waiting-on-us"' "$FLEET_STATE/pr-loops.json" > "$T/p" && mv "$T/p" "$FLEET_STATE/pr-loops.json"
out=$("$FLEET" park prl-widget-2 --no-compact --force 2>&1); rc=$?
eq "fleet park --force parks it anyway" 0 "$rc"
eq "the forced lane is parked" parked "$(jq -r '.["prl-widget-2"].status' "$FLEET_STATE/roster.json")"

# ================================================================ 4b. required checks and check-ack (issue #350)
# The origin case: our PR, blocked only on review, with a non-required check red that the human left. Its loop lane
# must reach GOAL WAIT and be parkable; a red REQUIRED check must still hold it (NOT WAITING, park refused) until the
# human waives it with check-ack.
cp "$HERE/fixtures/lifecycle/claude-achieved.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(uid 3).jsonl"
jq --arg s "$(uid 3)" --arg d "$W" \
  '.["prl-gadget-9"] = {name:"prl-gadget-9",cli:"claude",role:"worker",mode:"goal",status:"live",pane:"%901",session_id:$s,dir:$d,model:"opus",at:"2026-01-01T00:00:00Z"}' \
  "$FLEET_STATE/roster.json" > "$T/r" && mv "$T/r" "$FLEET_STATE/roster.json"
jq '.loops["acme/gadget#9"] = {key:"acme/gadget#9",as:"author",lane:"prl-gadget-9",state:"waiting-on-us",next:"x"}' \
  "$FLEET_STATE/pr-loops.json" > "$T/p" && mv "$T/p" "$FLEET_STATE/pr-loops.json"
G9=$T/prl-gadget-9.goal.json
python3 - "$HERE/../lib" "$G9" <<'PYC'
import sys, json; sys.path.insert(0, sys.argv[1])
import fleet_pr_loop as P
d = P.goal_doc("acme/gadget#9", "author", "prl-gadget-9")
d.update({"reportTo": "ROUTE", "owner": "ROUTE", "createdAt": "2026-01-01T00:00:00Z", "lastReconciled": "2026-01-01T00:00:00Z",
          "done": [], "decisions": [], "changelog": [], "openCalls": []})
json.dump(d, open(sys.argv[2], "w"), indent=2)
PYC
csnap() { # checks-json -> an author snapshot of acme/gadget#9 with a failing rollup and those checks
  snap acme/gadget#9 me-example '["dev-example"]' open "$QUIET_THREAD" '[]' null "" \
    | jq -c --argjson c "$1" '.pr.build="failing" | .pr.checks=$c'
}
gwait() { FLEET_NAME=prl-gadget-9 "$HERE/../bin/fleet-goal" wait "$G9" 2>&1; rm -f "$FLEET_STATE/goal-wait/prl-gadget-9.json"; }
csnap '[{"name":"audit","state":"failing","required":false},{"name":"test","state":"failing","required":true}]' > "$T/g9-req.json"
"$FLEET" pr-loop update acme/gadget#9 "$T/g9-req.json" >/dev/null
eq "control: a red required check -> waiting-on-us" waiting-on-us "$(jq -r '.loops["acme/gadget#9"].state' "$FLEET_STATE/pr-loops.json")"
t "control: fleet-goal wait says NOT WAITING while a required check is red" bash -c 'printf "%s" "$1" | grep -q "^NOT WAITING: pr-loop acme/gadget#9 waits on us"' _ "$(gwait)"
eq "control: the lane with a red required check is keep-pr-loop" keep-pr-loop "$(act prl-gadget-9)"
out=$("$FLEET" park prl-gadget-9 --no-compact 2>&1); rc=$?
t "control: park refuses the lane while a required check is red" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "waits on us"' _ "$rc" "$out"
csnap '[{"name":"audit","state":"failing","required":false},{"name":"test","state":"passing","required":true}]' > "$T/g9-opt.json"
out=$("$FLEET" pr-loop update acme/gadget#9 "$T/g9-opt.json" 2>&1)
t "origin case: only a non-required check red -> update says waiting-on-them" bash -c 'printf "%s" "$1" | grep -q "state=waiting-on-them"' _ "$out"
t "origin case: eval shows the red check as a check-optional note" bash -c '"$1" pr-loop eval "$2" | grep -q "reason check-optional: check audit"' _ "$FLEET" "$T/g9-opt.json"
t "origin case: fleet-goal wait says GOAL WAIT" bash -c 'printf "%s" "$1" | grep -q "^GOAL WAIT"' _ "$(gwait)"
eq "origin case: the loop lane is park, not keep-pr-loop" park "$(act prl-gadget-9)"
"$FLEET" pr-loop update acme/gadget#9 "$T/g9-req.json" >/dev/null
out=$(FLEET_ROLE=worker "$FLEET" pr-loop check-ack acme/gadget#9 "$T/g9-req.json" test --call Q5 2>&1); rc=$?
t "check-ack of the red required check re-evaluates to waiting-on-them" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "state=waiting-on-them"' _ "$rc" "$out"
t "after check-ack, fleet-goal wait says GOAL WAIT" bash -c 'printf "%s" "$1" | grep -q "^GOAL WAIT"' _ "$(gwait)"
out=$("$FLEET" park prl-gadget-9 --no-compact 2>&1); rc=$?
eq "after check-ack, park takes the lane without --force" 0 "$rc"
eq "the waived lane is parked" parked "$(jq -r '.["prl-gadget-9"].status' "$FLEET_STATE/roster.json")"

# ================================================================ 4c. reviewer tasks and stamps (issue #551)
# The origin cases: a reviewer loop answered the PR-body checkboxes in its own comment, the human declined to post a
# review, or we posted a COMMENT review at the head. Each must reach GOAL WAIT and be parkable; an unanswered box or
# a missing stamp must still hold it (NOT WAITING) until it is answered or acked.
cp "$HERE/fixtures/lifecycle/claude-achieved.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(uid 4).jsonl"
jq --arg s "$(uid 4)" --arg d "$W" \
  '.["prl-widget-4"] = {name:"prl-widget-4",cli:"claude",role:"worker",mode:"goal",status:"live",pane:"%901",session_id:$s,dir:$d,model:"opus",at:"2026-01-01T00:00:00Z"}' \
  "$FLEET_STATE/roster.json" > "$T/r" && mv "$T/r" "$FLEET_STATE/roster.json"
jq '.loops["acme/widget#4"] = {key:"acme/widget#4",as:"reviewer",lane:"prl-widget-4",state:"waiting-on-us",next:"x"}' \
  "$FLEET_STATE/pr-loops.json" > "$T/p" && mv "$T/p" "$FLEET_STATE/pr-loops.json"
G4=$T/prl-widget-4.goal.json
python3 - "$HERE/../lib" "$G4" <<'PYT'
import sys, json; sys.path.insert(0, sys.argv[1])
import fleet_pr_loop as P
d = P.goal_doc("acme/widget#4", "reviewer", "prl-widget-4")
d.update({"reportTo": "ROUTE", "owner": "ROUTE", "createdAt": "2026-01-01T00:00:00Z", "lastReconciled": "2026-01-01T00:00:00Z",
          "done": [], "decisions": [], "changelog": [], "openCalls": []})
json.dump(d, open(sys.argv[2], "w"), indent=2)
PYT
g4wait() { FLEET_NAME=prl-widget-4 "$HERE/../bin/fleet-goal" wait "$G4" 2>&1; rm -f "$FLEET_STATE/goal-wait/prl-widget-4.json"; }
g4state() { jq -r '.loops["acme/widget#4"].state' "$FLEET_STATE/pr-loops.json"; }
BOX='[{"open":true,"text":"docs updated"}]'
ANSWER='[{"id":"conversation","resolved":false,"comments":[{"id":"900","author":"me-example","at":"2026-11-22T10:00:00Z","body":"docs updated: not needed, no user-facing change"}]}]'
QUIET_ANSWERED=$(jq -cn --argjson a "$QUIET_THREAD" --argjson b "$ANSWER" '$a + $b')
snap acme/widget#4 dev-example '["me-example"]' open "$QUIET_THREAD" "$BOX" "$STAMP_HEAD" "$HEAD" > "$T/w4-box.json"
"$FLEET" pr-loop update acme/widget#4 "$T/w4-box.json" >/dev/null
eq "control: an unanswered box -> waiting-on-us" waiting-on-us "$(g4state)"
t "control: fleet-goal wait says NOT WAITING while the box is unanswered" bash -c 'printf "%s" "$1" | grep -q "^NOT WAITING: pr-loop acme/widget#4 waits on us"' _ "$(g4wait)"
eq "control: the lane is keep-pr-loop" keep-pr-loop "$(act prl-widget-4)"
snap acme/widget#4 dev-example '["me-example"]' open "$QUIET_ANSWERED" "$BOX" "$STAMP_HEAD" "$HEAD" > "$T/w4-ans.json"
out=$("$FLEET" pr-loop update acme/widget#4 "$T/w4-ans.json" 2>&1)
t "origin case 1: the box answered in our comment -> waiting-on-them" bash -c 'printf "%s" "$1" | grep -q "state=waiting-on-them"' _ "$out"
t "origin case 1: eval shows a task-answered note" bash -c '"$1" pr-loop eval "$2" | grep -q "reason task-answered"' _ "$FLEET" "$T/w4-ans.json"
t "origin case 1: fleet-goal wait says GOAL WAIT" bash -c 'printf "%s" "$1" | grep -q "^GOAL WAIT"' _ "$(g4wait)"
eq "origin case 1: the loop lane is park" park "$(act prl-widget-4)"
"$FLEET" pr-loop update acme/widget#4 "$T/w4-box.json" >/dev/null
out=$(FLEET_ROLE=worker "$FLEET" pr-loop ack acme/widget#4 "$T/w4-box.json" --task 1 --call Q8 2>&1); rc=$?
t "ack --task re-evaluates to waiting-on-them" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "state=waiting-on-them"' _ "$rc" "$out"
t "after ack --task, fleet-goal wait says GOAL WAIT" bash -c 'printf "%s" "$1" | grep -q "^GOAL WAIT"' _ "$(g4wait)"
snap acme/widget#4 dev-example '["me-example"]' open "$QUIET_THREAD" '[]' null "" > "$T/w4-nostamp.json"
"$FLEET" pr-loop update acme/widget#4 "$T/w4-nostamp.json" >/dev/null
eq "control: no stamp -> waiting-on-us" waiting-on-us "$(g4state)"
jq -c --arg h "$HEAD" '.myCommentReview={sha:$h} | .lastReviewedSha=$h' "$T/w4-nostamp.json" > "$T/w4-comment.json"
out=$("$FLEET" pr-loop update acme/widget#4 "$T/w4-comment.json" 2>&1)
t "origin case 3: our COMMENT review at the head -> waiting-on-them" bash -c 'printf "%s" "$1" | grep -q "state=waiting-on-them"' _ "$out"
"$FLEET" pr-loop update acme/widget#4 "$T/w4-nostamp.json" >/dev/null
out=$(FLEET_ROLE=worker "$FLEET" pr-loop ack acme/widget#4 "$T/w4-nostamp.json" --stamp --call Q9 2>&1); rc=$?
t "origin case 2: ack --stamp re-evaluates to waiting-on-them" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "state=waiting-on-them"' _ "$rc" "$out"
t "after ack --stamp, fleet-goal wait says GOAL WAIT" bash -c 'printf "%s" "$1" | grep -q "^GOAL WAIT"' _ "$(g4wait)"
out=$("$FLEET" park prl-widget-4 --no-compact 2>&1); rc=$?
eq "after ack --stamp, park takes the lane without --force" 0 "$rc"
eq "the declined-stamp lane is parked" parked "$(jq -r '.["prl-widget-4"].status' "$FLEET_STATE/roster.json")"

# ================================================================ 5. one real launch of a loop lane (stub claude)
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_NO_DESKS=1
out=$("$FLEET" pr-loop start acme/real#7 --as reviewer --dir "$W" --no-proof 2>&1); rc=$?
printf '%s\n' "$out" | sed 's/^/    /'
eq "a real start exits 0" 0 "$rc"
eq "the real launch wrote a goal-mode roster row" goal "$(jq -r '.["prl-real-7"].mode' "$FLEET_STATE/roster.json")"
t "the lane's window exists on the private server" bash -c 'tmux -L "$1" list-windows -t "$2" -F "#{window_name}" | grep -qx prl-real-7' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS test_pr_loop.sh"; exit 0; fi
echo "$FAILS FAIL(S) test_pr_loop.sh"; exit 1
