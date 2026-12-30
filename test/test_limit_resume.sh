#!/usr/bin/env bash
# Issue #378, part 1: sections (A) to (E): off sends no key, still-on sends nothing, reset wakes goal/plain/desk, stagger, unsent text.
. "$(dirname "$0")/limit_resume_common.sh"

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
block a 600  # far past the checks below on any machine; section C ends it
tm send-keys -t "$(pane lim-goal)" -l "next item"; tm send-keys -t "$(pane lim-goal)" Enter  # its next turn hits the limit
lane lim-plain >/dev/null
touch "$LIM_STUB/lim-nodlg.nodialog"; lane lim-nodlg >/dev/null
printf 'work on it\n' > "$T/lim-desk.txt"; "$FLEET" launch --dir "$W" --role auth AUTH prompt "$T/lim-desk.txt" >/dev/null 2>&1
for n in lim-goal lim-plain AUTH; do t "B: $n stops at the dialog" until_ok 40 at_limit "$n"; done
t "B: fleet launch started the watcher" until_ok 20 running
# Claude Code goes on by itself about a minute after a reset, every lane at once and without the check-first text
own_off() { local f=$FLEET_STATE/launch/$1.settings.json
  jq -e --slurpfile role "$HERE/../roles/$2.claude.json" '.autoContinueAtUsageLimit == false and del(.autoContinueAtUsageLimit, .autoCompactEnabled, .env) == ($role[0] | del(.env))' "$f" >/dev/null \
    && grep -qF -- "--settings $f " "$FLEET_STATE/launch/$1.sh"; }
t "B: Claude's own continue is off in a lane, its role settings stay" own_off lim-plain worker
t "B: and in a desk" own_off AUTH auth
settle 3
t "B: nothing is sent while the limit is on" bash -c '[ -z "$1" ]' _ "$(keys lim-goal)$(keys lim-plain)$(keys AUTH)$(turns lim-nodlg)"
# the limit ends when the test says so: the login works again, and the reset time the watcher reads in each transcript is now
unblock a
t "C: the limit ends" python3 - "$FLEET_CLAUDE_HOME/projects/slug" <<'PY'
import glob, re, sys, time
n = 0
for p in glob.glob(sys.argv[1] + "/*.jsonl"):
    with open(p, "r+b") as f:
        for m in reversed(list(re.finditer(rb'"resetsAt": (\d{10})\b', f.read()))):
            if int(m[1]) > time.time() + 60:  # not the short limit of section A
                f.seek(m.start(1)); f.write(b"%d" % time.time()); n += 1
assert n == 4, n
PY
for n in lim-goal lim-plain lim-nodlg AUTH; do t "C: $n goes on by itself" until_ok 240 nturns "$n" 1; done
for n in lim-goal lim-plain AUTH; do t "C: $n: one Esc, nothing picked, nothing lost" test "$(keys "$n")" = "esc "; done
for n in lim-goal lim-plain lim-nodlg AUTH; do t "C: $n is told to check the real state first" checks_first "$n" || turns "$n"; done
settle 6
for n in lim-goal lim-plain lim-nodlg AUTH; do t "C: $n was woken once" nturns "$n" 1; done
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
stop_lanes lim-goal lim-plain lim-nodlg AUTH


# --- (E)
block a 8; echo "half a thought" > "$LIM_STUB/lim-draft.draft"
block_over() { [ "$(date +%s)" -ge "$(cat "$LIM_STUB/blocked.acct-$1")" ]; }  # the reset time the dialog shows has passed
lane lim-draft >/dev/null; until_ok 40 at_limit lim-draft; until_ok 80 block_over a || echo "block a did not run out"; unblock a
t "E: ROUTE hears about the unsent text" until_ok 60 told_once lim-draft
settle 4
t "E: the text is still in the box, unsent" shows lim-draft "half a thought"
t "E: no turn ran" test ! -s "$LIM_STUB/lim-draft.turns"
t "E: ROUTE heard it once" told_once lim-draft
tm send-keys -t "$(pane lim-draft)" C-k
t "E: an empty box and the lane goes on" until_ok 80 nturns lim-draft 1
t "E: the draft was never part of it" not grep -q "half a thought" "$LIM_STUB/lim-draft.turns"
stop_lanes lim-draft

echo; [ "$FAILS" = 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
exit "$((FAILS > 0))"
