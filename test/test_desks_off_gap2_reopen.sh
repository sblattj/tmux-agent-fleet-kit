#!/usr/bin/env bash
# Issue #279 gap 2: `fleet desks up --reopen DESK` refuses a desk that `fleet desks off` turned off (dry run too),
# naming `fleet desks on DESK`, the way `fleet reopen` does, and leaves it down. Control: `fleet desks on DESK` (which
# clears the record, then reopens) still brings it back on its own session. Private tmux server, stub claude, temp
# state. Exit 1 on any FAIL.
GAP=2
. "$(dirname "$0")/desks_off_gap_common.sh"

out=$(desks_up); rc=$?
t "setup: desks up exits 0" test $rc -eq 0 || show "$out"
seed_transcripts LEARN
LSID=$(rget LEARN session_id)

out=$("$FLEET" desks off LEARN --no-compact 2>&1); rc=$?
t "desks off LEARN exits 0" test $rc -eq 0 || show "$out"
eq "LEARN parked" parked "$(st LEARN)"

rm -f "$T/argv/LEARN"
out=$(desks_up --reopen LEARN --dry-run); rc=$?
t "desks up --reopen LEARN --dry-run is refused" test $rc -ne 0 || show "$out"
t "the dry-run refusal names fleet desks on LEARN" has "$out" "fleet desks on LEARN" || show "$out"
t "the dry run plans no LEARN launch" bash -c '! printf "%s\n" "$1" | grep "^would run" | grep -qw LEARN' _ "$out"
out=$(desks_up --reopen LEARN); rc=$?
t "desks up --reopen LEARN is refused" test $rc -ne 0 || show "$out"
t "the refusal names fleet desks on LEARN" has "$out" "fleet desks on LEARN" || show "$out"
eq "LEARN still parked" parked "$(st LEARN)"
t "no LEARN claude was started" test ! -e "$T/argv/LEARN"
eq "LEARN still recorded off" true "$(jq 'has("LEARN")' "$FLEET_STATE/desks-off.json")"

# ---- control: desks on brings it back on its own session
out=$("$FLEET" desks on LEARN --no-proof 2>&1); rc=$?
t "control: desks on LEARN exits 0" test $rc -eq 0 || show "$out"
for i in $(seq 1 50); do [ -s "$T/argv/LEARN" ] && break; sleep 0.2; done
t "control: LEARN has a live pane" alive "$(rget LEARN pane)"
t "control: LEARN resumed its own session id" grep -qx -- "$LSID" "$T/argv/LEARN"

finish
