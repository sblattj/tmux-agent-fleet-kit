#!/usr/bin/env bash
# Issue #279 gap 4: `fleet desks off DESK` (no --no-compact) turns a desk off even when it is not idle for /compact:
# a busy input box (typed text) or a compact that never confirms within FLEET_DESKS_OFF_COMPACT_WAIT falls back to a
# no-compact park and says so. Control: a park refusal that is not about the compact (no CLI binary) is not retried:
# the desk stays live and on. Private tmux server, stub claude (never confirms a compact), temp state. Exit 1 on any FAIL.
GAP=4
. "$(dirname "$0")/desks_off_gap_common.sh"
export FLEET_DESKS_OFF_COMPACT_WAIT=3
export FLEET_COMPACT_WAIT=3  # the red run against main: bound its compact wait the same way

out=$(desks_up); rc=$?
t "setup: desks up exits 0" test $rc -eq 0 || show "$out"
seed_transcripts AUTH OUTBOX

# ---- busy: half-typed text in AUTH's input box, so /compact can't be typed
APANE=$(rget AUTH pane)
tm send-keys -t "$APANE" -l "half typed reply"
sleep 4  # past FLEET_WAKE_QUIET, so the guard sees typed text, not just recent keys
out=$("$FLEET" desks off AUTH --why "busy test" 2>&1); rc=$?
t "desks off AUTH with a busy input box exits 0" test $rc -eq 0 || show "$out"
t "it says AUTH was parked without the compact" has "$out" "parking it without the compact" || show "$out"
t "the AUTH fallback names the busy input box" has "$out" "busy typed text in the input" || show "$out"
eq "AUTH parked" parked "$(st AUTH)"
t "AUTH pane is gone" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$APANE"
eq "AUTH recorded off" true "$(jq 'has("AUTH")' "$FLEET_STATE/desks-off.json")"
t "the final line is OK AUTH off" bash -c 'printf "%s\n" "$1" | tail -1 | grep -q "^OK AUTH off"' _ "$out" || show "$out"

# ---- control: a refusal that is not about the compact is not retried
out=$(FLEET_CLAUDE_BIN=$T/no/such/claude "$FLEET" desks off OUTBOX 2>&1); rc=$?
t "control: desks off OUTBOX with no CLI binary fails" test $rc -ne 0 || show "$out"
t "control: no no-compact retry for it" hasnot "$out" "parking it without the compact" || show "$out"
t "control: OUTBOX still has a live pane" alive "$(rget OUTBOX pane)"
eq "control: OUTBOX not recorded off" false "$(jq 'has("OUTBOX")' "$FLEET_STATE/desks-off.json")"

# ---- idle, but the compact never confirms within the bounded wait
WPANE=$(rget OUTBOX pane)
out=$("$FLEET" desks off OUTBOX 2>&1); rc=$?
t "desks off OUTBOX with an unconfirmed compact exits 0" test $rc -eq 0 || show "$out"
t "it says OUTBOX was parked without the compact" has "$out" "parking it without the compact" || show "$out"
eq "OUTBOX parked" parked "$(st OUTBOX)"
t "OUTBOX pane is gone" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$WPANE"

finish
