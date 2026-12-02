#!/usr/bin/env bash
# Issue #279 gap 1: a worker launch with ROUTE or DECIDE turned off (fleet desks off --yes) goes ahead with a WARN
# line that the desk is off and messages to it queue; it does not run `fleet desks up` for the off desk. Controls: a
# desk whose pane just died (not off) still makes the launch run desks up; with DECIDE off and ROUTE's pane dead, the
# launch runs desks up for ROUTE only and still goes ahead. Also: `desks off DECIDE --yes` warns that launches go on
# and messages queue. Private tmux server, stub claude, temp state. Exit 1 on any FAIL.
GAP=1
. "$(dirname "$0")/desks_off_gap_common.sh"
printf 'gap one worker\n' > "$T/prompt.txt"
launch() { "$FLEET" launch --no-proof --dir "$W" "$@" prompt "$T/prompt.txt" 2>&1; }

out=$(desks_up); rc=$?
t "setup: desks up exits 0" test $rc -eq 0 || show "$out"
seed_transcripts ROUTE DECIDE

out=$("$FLEET" desks off DECIDE --yes --no-compact 2>&1); rc=$?
t "desks off DECIDE --yes exits 0" test $rc -eq 0 || show "$out"
t "desks off DECIDE --yes warns that launches continue and messages queue" \
  bash -c 'printf "%s" "$1" | grep "^WARN DECIDE" | grep -q "launches continue" && printf "%s" "$1" | grep "^WARN DECIDE" | grep -q "queue"' _ "$out" || show "$out"
eq "DECIDE parked" parked "$(st DECIDE)"

# ---- DECIDE off, ROUTE live: the launch goes ahead, no desks up
rm -f "$T/argv/DECIDE"
out=$("$FLEET" launch --dry-run --no-proof --dir "$W" G1DRY prompt "$T/prompt.txt" 2>&1); rc=$?
t "dry run with DECIDE off exits 0" test $rc -eq 0 || show "$out"
t "dry run with DECIDE off plans no desks up" hasnot "$out" "would run: fleet desks up" || show "$out"
out=$(launch G1A); rc=$?
t "launch G1A with DECIDE off exits 0" test $rc -eq 0 || show "$out"
t "launch G1A did not bring the desks up" hasnot "$out" "bringing the desks up first" || show "$out"
t "launch G1A warns that DECIDE is off and messages queue" \
  bash -c 'printf "%s" "$1" | grep "^WARN" | grep "DECIDE" | grep -q "queue"' _ "$out" || show "$out"
t "G1A has a roster row" jq -e --arg n G1A "has(\$n)" "$R"
t "G1A has a live pane" alive "$(rget G1A pane)"
eq "DECIDE still parked after the launch" parked "$(st DECIDE)"
t "no new DECIDE claude was started" test ! -e "$T/argv/DECIDE"

# ---- DECIDE off, ROUTE pane dead (not off): desks up runs for ROUTE, leaves DECIDE off, the launch goes ahead
tm kill-pane -t "$(rget ROUTE pane)"
out=$(launch G1B); rc=$?
t "launch G1B with DECIDE off and ROUTE dead exits 0" test $rc -eq 0 || show "$out"
t "launch G1B brought the desks up for the dead ROUTE" has "$out" "bringing the desks up first" || show "$out"
t "ROUTE has a live pane again" alive "$(rget ROUTE pane)"
eq "DECIDE still parked after desks up" parked "$(st DECIDE)"
t "still no new DECIDE claude" test ! -e "$T/argv/DECIDE"
t "G1B has a roster row" jq -e --arg n G1B "has(\$n)" "$R"

# ---- control: DECIDE back on, then its pane just dies (not off): the launch runs desks up as before
out=$("$FLEET" desks on DECIDE --no-proof 2>&1); rc=$?
t "desks on DECIDE exits 0" test $rc -eq 0 || show "$out"
t "DECIDE live again" alive "$(rget DECIDE pane)"
tm kill-pane -t "$(rget DECIDE pane)"
out=$(launch G1C); rc=$?
t "control: launch G1C with DECIDE's pane dead exits 0" test $rc -eq 0 || show "$out"
t "control: launch G1C ran desks up for the dead (not off) DECIDE" has "$out" "bringing the desks up first" || show "$out"
t "control: DECIDE has a live pane again" alive "$(rget DECIDE pane)"
t "control: no off warning when nothing is off" bash -c '! printf "%s" "$1" | grep "^WARN" | grep -q "is off"' _ "$out"

finish
