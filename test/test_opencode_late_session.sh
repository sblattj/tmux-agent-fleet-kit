#!/usr/bin/env bash
# issue #479: a fresh opencode launch whose server makes its session only after the proof gave up. The launch says the
# lane has no session id, nothing guesses one, and fleet tick or fleet park records the lane's own session once it is
# there, so reopen resumes it. Private tmux server, temp state, the stub opencode with a slow session (OC_STUB_DELAY).
# Exit 1 on any FAIL. OCL_TEST_FLEET runs it against an older tree.
# This part: (1) (2) the late session and the tick, (7) the stalled server.
. "$(dirname "$0")/opencode_late_session_common.sh"

# ---- (1) the launch gives up before the session is there
stub '{"OC_STUB_DELAY": "15", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1"}'
launch LATE "late work"
t "a launch whose session is late exits 1" test $rc -eq 1
t "it says the lane runs with no session id" has "$out" "LATE is running with no session id" || printf '    %s\n' "$out"
eq "its row holds no id" "" "$(row LATE session_id)"
"$FLEET" tick >/dev/null 2>"$T/tick.err"
eq "a tick before the session is there records nothing (another lane's is there)" "" "$(row LATE session_id)"

# ---- (2) once it is there, a tick records the lane's own
t "control: the slow session is there" made LATE
"$FLEET" tick --json > "$T/tick.json" 2>"$T/tick.err"
eq "a later tick records the lane's own session" "ses_MINE$(row LATE port)" "$(row LATE session_id)"
t "tick --json stays pure JSON" jq -e . "$T/tick.json"

# ---- (7) a server that is there but doesn't answer in time: unknown, not "no session"
stub '{"OC_STUB_DELAY": "6", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1"}'
launch STALL "stalled for a while"
eq "STALL starts with no id" "1/" "$rc/$(row STALL session_id)"
t "control: its session is there" made STALL
launch LOST "stalled for good"
t "control: LOST's session is there" made LOST
want=ses_MINE$(row STALL port)
: > "$FLEET_STATE/oc-stall"
"$FLEET" tick >/dev/null 2>"$T/tick.err"
t "tick says the server didn't answer" grep -q "STALL has no session id yet: its opencode on port .* didn't answer" "$T/tick.err" || cat "$T/tick.err"
t "and doesn't send anyone to --fresh" bash -c '! grep -q "reopen STALL needs --fresh" "$1"' _ "$T/tick.err"
for flag in "" --night; do
  out=$(FLEET_OPENCODE_SID_WAIT=1 "$FLEET" park STALL --no-compact $flag 2>&1); rc=$?
  t "park $flag refuses while it can't know the id" bash -c '[ "$1" = 1 ] && printf "%s" "$2" | grep -q "FAIL the opencode session of STALL is unknown, not parked: .* didn.t answer .*(looked for 1s)"' _ "$rc" "$out" || printf '    %s\n' "$out"
  t "and names --force and what it costs" has "$out" "fleet park STALL --force parks it anyway: the session id is then lost and fleet reopen STALL needs --fresh"
  t "and leaves the lane running" bash -c '[ "$1" = live ] && printf "%s\n" "$2" | grep -qxF -- "$3"' _ "$(row STALL status)" "$(tm list-panes -a -F '#{pane_id}')" "$(row STALL pane)"
done
t "control: LATE has its id" test -n "$(row LATE session_id)"
# the wait holds only its own lane's lock: a tick and another lane's park finish while it runs. It ends when the stall does;
# its limit only has to be longer than the commands in between take on a busy machine
rm -f "$FLEET_STATE/parking/STALL"
FLEET_OPENCODE_SID_WAIT=600 "$FLEET" park STALL --no-compact > "$T/wait.out" 2>&1 & waiter=$!
for i in $(seq 1 50); do [ -e "$FLEET_STATE/parking/STALL" ] && break; sleep 0.2; done
"$FLEET" tick >/dev/null 2>&1; rc=$?
t "a tick finishes while that park waits" bash -c '[ "$1" = 0 ] && kill -0 "$2"' _ "$rc" "$waiter"
out=$("$FLEET" park LATE --no-compact 2>&1); rc=$?
t "a lane with an id parks at once, its server stalled too" bash -c '[ "$1" = 0 ] && kill -0 "$2"' _ "$rc" "$waiter" || printf '    %s\n' "$out"
out=$(FLEET_OPENCODE_SID_WAIT=1 "$FLEET" park LOST --no-compact --force 2>&1); rc=$?
eq "--force parks a lane whose server never answers" "0/parked/" "$rc/$(row LOST status)/$(row LOST session_id)"
t "and says the reopen needs --fresh" has "$out" "parking it without its session id, so fleet reopen LOST needs --fresh" || printf '    %s\n' "$out"
rm -f "$FLEET_STATE/oc-stall"
wait "$waiter"; rc=$?
t "a park that waits the stall out exits 0" test $rc -eq 0 || cat "$T/wait.out"
eq "and has the lane's own session" "parked/$want" "$(row STALL status)/$(row STALL session_id)"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
