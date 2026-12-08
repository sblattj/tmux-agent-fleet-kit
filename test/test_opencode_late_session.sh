#!/usr/bin/env bash
# issue #479: a fresh opencode launch whose server makes its session only after the proof gave up. The launch says the
# lane has no session id, nothing guesses one, and fleet tick or fleet park records the lane's own session once it is
# there, so reopen resumes it. Private tmux server, temp state, the stub opencode with a slow session (OC_STUB_DELAY).
# Exit 1 on any FAIL. OCL_TEST_FLEET runs it against an older tree.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${OCL_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/ocltest.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=ocltest-$$ FLEET_TMUX_SESSION=ocl FLEET_STATE=$T/state FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_PROOF_TIMEOUT=3 FLEET_STOP_WAIT=1 FLEET_PARK_CC_GAP=0.1 FLEET_PARK_WAIT=5
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN
W=$T/work
mkdir -p "$FLEET_STATE" "$W" "$T/bin" "$FLEET_CLAUDE_HOME/projects" "$CODEX_HOME" "$KIRO_HOME"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexport OC_STUB_KNOWN="$(cat %q 2>/dev/null)"\nexec python3 %q "$@"\n' \
  "$FLEET_STATE" "$T/known" "$HERE/stubs/opencode-server" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
R=$FLEET_STATE/roster.json
row() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
stub() { printf '%s\n' "$1" > "$FLEET_STATE/oc-stub.json"; }
launch() { printf '%s\n' "$2" > "$T/$1.txt"; out=$("$FLEET" launch --cli opencode --dir "$W" "$1" prompt "$T/$1.txt" 2>&1); rc=$?; }
made() { # name: wait until the lane's server lists the session it made
  local i p; p=$(row "$1" port)
  for i in $(seq 1 60); do curl -s --max-time 2 "http://127.0.0.1:$p/session" | grep -q "ses_MINE$p" && return 0; sleep 0.5; done
  return 1
}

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

# ---- (3) park records it too, and reopen resumes exactly that one
stub '{"OC_STUB_DELAY": "8", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1"}'
launch PARKL "park me late"
eq "PARKL starts with no id" "1/" "$rc/$(row PARKL session_id)"
made PARKL; want=ses_MINE$(row PARKL port)
out=$("$FLEET" park PARKL --no-compact 2>&1); rc=$?
t "park exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "park records the lane's own session first" "$want" "$(row PARKL session_id)"
t "its resume command names that session" has "$(row PARKL resume)" "-s $want"
printf '%s' "$want" > "$T/known"
out=$("$FLEET" reopen PARKL 2>&1); rc=$?
t "reopen exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "reopen resumed that session" grep -qx "$want" "$FLEET_STATE/oc-argv/$(row PARKL port)"
eq "and the row still holds it" "$want" "$(row PARKL session_id)"

# ---- (4) no session of its own: park and reopen say so and guess nothing
stub '{"OC_STUB_NOMINE": "1", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1"}'
launch NONE "never starts"
out=$("$FLEET" park NONE --no-compact 2>&1); rc=$?
t "a lane with no session still parks" test $rc -eq 0 || printf '    %s\n' "$out"
t "park says it has no session id" has "$out" "NONE has no session id" || printf '    %s\n' "$out"
eq "park records no id" "" "$(row NONE session_id)"
out=$("$FLEET" reopen NONE 2>&1); rc=$?
t "reopen refuses and names --fresh" bash -c '[ "$1" -ne 0 ] && printf "%s" "$2" | grep -q "no session id; use: fleet reopen NONE --fresh"' _ "$rc" "$out"
eq "reopen records no id" "" "$(row NONE session_id)"

# ---- (5) two sessions with the lane's prompt, or one a parked lane holds: not this lane's to take
stub '{"OC_STUB_DELAY": "6", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1", "OC_STUB_SAME": "EARLY"}'
printf 'two of them\n' > "$T/TWO.txt"
"$FLEET" launch --cli opencode --no-proof --dir "$W" TWO prompt "$T/TWO.txt" >/dev/null 2>&1
made TWO; p=$(row TWO port)
"$FLEET" tick >/dev/null 2>&1
eq "two sessions with its prompt: no guess" "" "$(row TWO session_id)"
jq --arg s "ses_EARLY$p" '.GONE = {name:"GONE", cli:"opencode", status:"parked", pane:"%999999", session_id:$s, dir:"x"}' "$R" > "$R.t" && mv "$R.t" "$R"
"$FLEET" tick >/dev/null 2>&1
eq "one of them is a parked lane's: the other is this lane's (also a --no-proof launch)" "ses_MINE$p" "$(row TWO session_id)"

# ---- (6) a server that never answers (opencode's TUI can stay up blank): the launch says that, not only "no session"
printf '#!/usr/bin/env bash\n# %s\nexec sleep 300\n' "$T" > "$T/bin/opencode-silent"; chmod +x "$T/bin/opencode-silent"
printf 'nobody home\n' > "$T/MUTE.txt"
out=$(FLEET_OPENCODE_BIN=$T/bin/opencode-silent "$FLEET" launch --cli opencode --dir "$W" MUTE prompt "$T/MUTE.txt" 2>&1); rc=$?
t "a silent server: the launch fails and says it never answered" has "$rc $out" "opencode for MUTE never answered on port" || printf '    %s\n' "$out"
t "and that the lane has no session id" has "$out" "MUTE is running with no session id"
eq "and its row holds no id" "1/" "$rc/$(row MUTE session_id)"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
