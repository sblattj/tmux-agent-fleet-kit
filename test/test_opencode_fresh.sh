#!/usr/bin/env bash
# Tests for issue #104: a fresh opencode launch (prompt or goal mode) records only a session it created. Before the fix
# the proof took "the newest session in the lane's dir", which on a shared session store can be another live lane's
# session. Private tmux server, temp FLEET_STATE, a stub opencode (test/stubs/opencode-server) whose list already holds
# ses_NEWEST (newest in the dir, held by the live roster row OTHER) and ses_PRE (older than the launch), then makes
# ses_MINE<port> plus a newer child after 1 s. Exit 1 on any FAIL. OCF_TEST_FLEET: run against an older tree.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
export FLEET_OC_COMPACT_PLUGIN_DIR=${FLEET_OC_COMPACT_PLUGIN_DIR:-$HERE/stubs/opencode-compact-plugin}  # #803: alone (not via run_all.py), no compact plugin refuses every opencode launch (#704)
FLEET=${OCF_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/ocftest.XXXXXX")
export FLEET_TMUX_SOCKET=ocftest-$$
export FLEET_TMUX_SESSION=ocf
export FLEET_STATE=$T/state
export FLEET_NO_DESKS=1
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_PROOF_TIMEOUT=8
export FLEET_STOP_WAIT=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN
W=$T/work
mkdir -p "$FLEET_STATE" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexec python3 %q "$@"\n' "$FLEET_STATE" "$HERE/stubs/opencode-server" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
R=$FLEET_STATE/roster.json
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
port() { jq -r --arg n "$1" '.[$n].port // ""' "$R"; }
stub() { printf '%s\n' "$1" > "$FLEET_STATE/oc-stub.json"; }  # per-launch stub settings, read when the stub starts
printf 'work on it\n' > "$T/prompt.txt"
printf '/goal finish what goal.json says; the file wins; or stop after 3 turns\n' > "$T/goal.txt"

# OTHER: a live lane in the same dir that already holds ses_NEWEST (its pane is a real pane on the private server)
. "$(dirname "$0")/lane_pane.sh"
livepane=$(tm new-window -d -P -F '#{pane_id}' -t "=$FLEET_TMUX_SESSION:" -n OTHER "$(lane_cmd "$FLEET_STATE" OTHER)")
t "control: OTHER's pane is live" test -n "$livepane"
printf '{}\n' > "$R"
other() { jq --arg p "$1" '.OTHER = {name:"OTHER", cli:"opencode", mode:"prompt", pane:$p, session_id:"ses_NEWEST", dir:"x"}' "$R" > "$R.t" && mv "$R.t" "$R"; }
other "$livepane"

# ---- (1) acceptance: no /session/status help. The newest session in the dir is OTHER's; the lane records its own.
stub '{"OC_STUB_STATUS": "0"}'
out=$("$FLEET" launch --cli opencode --dir "$W" FRESHP prompt "$T/prompt.txt" 2>&1); rc=$?
t "fresh prompt launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "fresh prompt launch did not record OTHER's live session ses_NEWEST" test "$(sid FRESHP)" != ses_NEWEST
eq "fresh prompt launch records the session it created" "ses_MINE$(port FRESHP)" "$(sid FRESHP)"
t "its OK line names its own session" bash -c 'printf "%s" "$1" | grep -q "^OK FRESHP .*session=ses_MINE$2 "' _ "$out" "$(port FRESHP)"

stub '{"OC_STUB_STATUS": "0"}'
out=$("$FLEET" launch --cli opencode --dir "$W" FRESHG goal "$T/goal.txt" 2>&1); rc=$?
t "fresh goal launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "fresh goal launch records the session it created" "ses_MINE$(port FRESHG)" "$(sid FRESHG)"
t "fresh goal launch proved the goal on its own session (goal=active)" bash -c 'printf "%s" "$1" | grep -q "^OK FRESHG .*goal=active"' _ "$out"

# ---- (2) the session named by the lane's own GET /session/status wins over a newer unheld root from elsewhere
stub '{"OC_STUB_RIVAL": "1"}'
out=$("$FLEET" launch --cli opencode --dir "$W" STAT prompt "$T/prompt.txt" 2>&1); rc=$?
t "status-preferred launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "the id in /session/status beats a newer unheld rival" "ses_MINE$(port STAT)" "$(sid STAT)"
stub '{"OC_STUB_RIVAL": "1", "OC_STUB_STATUS": "0"}'
out=$("$FLEET" launch --cli opencode --dir "$W" NOSTAT prompt "$T/prompt.txt" 2>&1); rc=$?
eq "with no status the session that holds this launch's prompt wins over a newer rival" "ses_MINE$(port NOSTAT)" "$(sid NOSTAT)"

# ---- (2b) issue #479: lanes launched at the same time in one dir. Another lane's new session (ses_EARLY) is in the
# shared store, held by no row yet, before this lane's own session exists: it is never recorded for this lane.
stub '{"OC_STUB_EARLY": "1", "OC_STUB_DELAY": "2"}'
out=$("$FLEET" launch --cli opencode --dir "$W" EARLYS prompt "$T/prompt.txt" 2>&1); rc=$?
t "launch next to another lane's new session exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "it waits for its own session (status)" "ses_MINE$(port EARLYS)" "$(sid EARLYS)"
stub '{"OC_STUB_EARLY": "1", "OC_STUB_DELAY": "2", "OC_STUB_STATUS": "0"}'
out=$("$FLEET" launch --cli opencode --dir "$W" EARLYP prompt "$T/prompt.txt" 2>&1); rc=$?
eq "it waits for its own session (first message, no status)" "ses_MINE$(port EARLYP)" "$(sid EARLYP)"
stub '{"OC_STUB_EARLY": "1", "OC_STUB_DELAY": "2", "OC_STUB_STATUS": "0"}'
out=$("$FLEET" launch --cli opencode --dir "$W" EARLYG goal "$T/goal.txt" 2>&1); rc=$?
eq "a goal launch waits for its own session too" "ses_MINE$(port EARLYG)" "$(sid EARLYG)"
stub '{"OC_STUB_EARLY": "1", "OC_STUB_DELAY": "2", "OC_STUB_STATUS": "0", "OC_STUB_PLUGIN": "1"}'
printf '/goal finish what "goal two.json" says; the file wins\nor stop after 3 turns\n' > "$T/goalq.txt"
out=$("$FLEET" launch --cli opencode --dir "$W" EARLYQ goal "$T/goalq.txt" 2>&1); rc=$?
eq "a goal the plugin rewrote (no quotes) is still its own" "ses_MINE$(port EARLYQ)" "$(sid EARLYQ)"
stub '{"OC_STUB_EARLY": "1", "OC_STUB_DELAY": "2", "OC_STUB_STATUS": "0", "OC_STUB_PLUGIN": "1", "OC_STUB_LONGER": "1"}'
printf '/goal finish goal.json, the file wins, or stop after 3 turns, for issue 1\n' > "$T/goal1.txt"
out=$("$FLEET" launch --cli opencode --dir "$W" EARLYL goal "$T/goal1.txt" 2>&1); rc=$?
eq "another lane's longer goal (issue 12) is not this one's (issue 1)" "ses_MINE$(port EARLYL)" "$(sid EARLYL)"
# TWIN: a live lane in the same dir, launched with the same prompt, whose session is not recorded yet. The prompt can't
# tell the two apart, so only the lane's own /session/status counts.
printf 'the same words\n' > "$T/same.txt"; cp "$T/same.txt" "$FLEET_STATE/launch/TWIN.txt"
twinpane=$(tm new-window -d -P -F '#{pane_id}' -t "=$FLEET_TMUX_SESSION:" -n TWIN "$(lane_cmd "$FLEET_STATE" TWIN)")
WP=$(cd "$W" && pwd -P)
jq --arg p "$twinpane" --arg d "$WP" '.TWIN = {name:"TWIN", cli:"opencode", mode:"prompt", pane:$p, session_id:null, dir:$d}' "$R" > "$R.t" && mv "$R.t" "$R"
stub '{"OC_STUB_EARLY": "1", "OC_STUB_DELAY": "2", "OC_STUB_SAME": "EARLY"}'
out=$("$FLEET" launch --cli opencode --dir "$W" SAME1 prompt "$T/same.txt" 2>&1); rc=$?
eq "same prompt as a lane still starting: its own status decides" "ses_MINE$(port SAME1)" "$(sid SAME1)"
tm kill-pane -t "$(jq -r .SAME1.pane "$R")"
stub '{"OC_STUB_EARLY": "1", "OC_STUB_NOMINE": "1", "OC_STUB_STATUS": "0", "OC_STUB_SAME": "EARLY"}'
out=$(FLEET_PROOF_TIMEOUT=4 "$FLEET" launch --cli opencode --dir "$W" SAME2 prompt "$T/same.txt" 2>&1); rc=$?
t "same prompt and no status: the launch fails instead of guessing" test $rc -eq 1
eq "and it records no session" "" "$(sid SAME2)"
tm kill-pane -t "$(jq -r .SAME2.pane "$R")"; tm kill-pane -t "$twinpane"
out=$("$FLEET" launch --cli opencode --dir "$W" SAME3 prompt "$T/same.txt" 2>&1); rc=$?
eq "control: with the other lane gone the same session is taken" "ses_EARLY$(port SAME3)" "$(sid SAME3)"

# ---- (3) the only candidate is held by a live lane: the launch fails naming both lanes, the roster keeps no copy
stub '{"OC_STUB_NOMINE": "1", "OC_STUB_STATUS": "0", "OC_STUB_SAME": "ses_NEWEST"}'
out=$(FLEET_PROOF_TIMEOUT=4 "$FLEET" launch --cli opencode --dir "$W" HELD prompt "$T/prompt.txt" 2>&1); rc=$?
t "fresh launch whose only candidate is held exits 1" test $rc -eq 1
t "it says FAIL naming HELD, OTHER and ses_NEWEST" bash -c 'printf "%s" "$1" | grep "^FAIL " | grep "HELD" | grep "OTHER" | grep -q "ses_NEWEST"' _ "$out" \
  || printf '    %s\n' "$out"
t "HELD's roster does not hold ses_NEWEST" test "$(sid HELD)" != ses_NEWEST

# ---- (3b) guard on the fresh path: the lane's own /session/status names a session a live lane holds. The launch
# fails naming both lanes instead of quietly falling back to some other session.
stub '{"OC_STUB_STATUS_ID": "ses_NEWEST"}'
out=$(FLEET_PROOF_TIMEOUT=4 "$FLEET" launch --cli opencode --dir "$W" CLASH prompt "$T/prompt.txt" 2>&1); rc=$?
t "fresh launch whose status names OTHER's session exits 1" test $rc -eq 1
t "it says FAIL naming CLASH, OTHER and ses_NEWEST (the guard)" bash -c 'printf "%s" "$1" | grep "^FAIL " | grep "already held" | grep "CLASH" | grep "OTHER" | grep -q "ses_NEWEST"' _ "$out" \
  || printf '    %s\n' "$out"
t "CLASH's roster does not hold ses_NEWEST" test "$(sid CLASH)" != ses_NEWEST

# ---- (4) guard: a resume onto a session a live lane holds fails naming both lanes
out=$("$FLEET" launch --cli opencode --dir "$W" RESB resume ses_NEWEST 2>&1); rc=$?
t "resume onto OTHER's live session exits 1" test $rc -eq 1
t "it says FAIL naming RESB, OTHER and ses_NEWEST" bash -c 'printf "%s" "$1" | grep "^FAIL " | grep "RESB" | grep "OTHER" | grep -q "ses_NEWEST"' _ "$out" \
  || printf '    %s\n' "$out"
t "RESB's roster does not keep OTHER's session" test "$(sid RESB)" != ses_NEWEST

# ---- (5) controls: the same two launches succeed once OTHER's pane is gone (only liveness changed)
other "%999999"
printf 'work on it, again\n' > "$T/prompt2.txt"  # HELD and CLASH are live with no session id and hold prompt.txt
stub '{"OC_STUB_NOMINE": "1", "OC_STUB_STATUS": "0", "OC_STUB_SAME": "ses_NEWEST"}'
out=$("$FLEET" launch --cli opencode --dir "$W" HELD2 prompt "$T/prompt2.txt" 2>&1); rc=$?
t "control: with OTHER dead the fresh launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "control: with OTHER dead it may take ses_NEWEST" ses_NEWEST "$(sid HELD2)"
out=$("$FLEET" launch --cli opencode --dir "$W" RESC resume ses_PRE 2>&1); rc=$?
t "control: a resume onto an unheld session exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "control: the resume keeps its given session" ses_PRE "$(sid RESC)"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
