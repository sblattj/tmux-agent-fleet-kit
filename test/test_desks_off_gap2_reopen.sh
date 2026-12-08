#!/usr/bin/env bash
# Issue #279 gap 2: `fleet desks up --reopen DESK` refuses a desk that `fleet desks off` turned off (dry run too),
# naming `fleet desks on DESK`, the way `fleet reopen` does, and leaves it down. Control: `fleet desks on DESK` (which
# clears the record, then reopens) still brings it back on its own session. Private tmux server, stub claude, temp
# state. Exit 1 on any FAIL.
GAP=2
. "$(dirname "$0")/desks_off_gap_common.sh"

out=$(desks_up); rc=$?
t "setup: desks up exits 0" test $rc -eq 0 || show "$out"
seed_transcripts OUTBOX
LSID=$(rget OUTBOX session_id)

out=$("$FLEET" desks off OUTBOX --no-compact 2>&1); rc=$?
t "desks off OUTBOX exits 0" test $rc -eq 0 || show "$out"
eq "OUTBOX parked" parked "$(st OUTBOX)"

rm -f "$T/argv/OUTBOX"
out=$(desks_up --reopen OUTBOX --dry-run); rc=$?
t "desks up --reopen OUTBOX --dry-run is refused" test $rc -ne 0 || show "$out"
t "the dry-run refusal names fleet desks on OUTBOX" has "$out" "fleet desks on OUTBOX" || show "$out"
t "the dry run plans no OUTBOX launch" bash -c '! printf "%s\n" "$1" | grep "^would run" | grep -qw OUTBOX' _ "$out"
out=$(desks_up --reopen OUTBOX); rc=$?
t "desks up --reopen OUTBOX is refused" test $rc -ne 0 || show "$out"
t "the refusal names fleet desks on OUTBOX" has "$out" "fleet desks on OUTBOX" || show "$out"
eq "OUTBOX still parked" parked "$(st OUTBOX)"
t "no OUTBOX claude was started" test ! -e "$T/argv/OUTBOX"
eq "OUTBOX still recorded off" true "$(jq 'has("OUTBOX")' "$FLEET_STATE/desks-off.json")"

# ---- control: desks on brings it back on its own session
out=$("$FLEET" desks on OUTBOX --no-proof 2>&1); rc=$?
t "control: desks on OUTBOX exits 0" test $rc -eq 0 || show "$out"
for i in $(seq 1 50); do [ -s "$T/argv/OUTBOX" ] && break; sleep 0.2; done
t "control: OUTBOX has a live pane" alive "$(rget OUTBOX pane)"
t "control: OUTBOX resumed its own session id" grep -qx -- "$LSID" "$T/argv/OUTBOX"

finish
