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
# what an earlier park could not end: its pids can be any process once the lane starts again
left() { jq --arg n "$1" '.[$n] = ((.[$n] // {name:$n, cli:"opencode", status:"parked"}) + {parkLeft:"999999\tx\tsleep 250"})' "$R" > "$R.t" && mv "$R.t" "$R"; }
left PARKL
out=$("$FLEET" reopen PARKL 2>&1); rc=$?
t "reopen exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "reopen resumed that session" grep -qx "$want" "$FLEET_STATE/oc-argv/$(row PARKL port)"
eq "and the row still holds it" "$want" "$(row PARKL session_id)"
eq "a reopen forgets what an earlier park could not end" "" "$(row PARKL parkLeft)"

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
left TWO
"$FLEET" launch --cli opencode --no-proof --dir "$W" TWO prompt "$T/TWO.txt" >/dev/null 2>&1
made TWO; p=$(row TWO port)
eq "and so does a launch" "live/" "$(row TWO status)/$(row TWO parkLeft)"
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
out=$(FLEET_OPENCODE_SID_WAIT=1 "$FLEET" park MUTE --no-compact 2>&1); rc=$?
eq "nobody listens on the port of a live lane: park refuses too" "1/live" "$rc/$(row MUTE status)"
out=$(FLEET_OPENCODE_SID_WAIT=1 "$FLEET" park MUTE --no-compact --force 2>&1); rc=$?
eq "and --force parks it" "0/parked" "$rc/$(row MUTE status)"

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

# ---- (8) two sessions with the lane's prompt, one of them unreadable: still a choice between two
stub '{"OC_STUB_DELAY": "6", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1", "OC_STUB_SAME": "EARLY"}'
printf 'half readable\n' > "$T/HALF.txt"
"$FLEET" launch --cli opencode --no-proof --dir "$W" HALF prompt "$T/HALF.txt" >/dev/null 2>&1
t "control: HALF's session is there" made HALF
printf 'ses_MINE' > "$FLEET_STATE/oc-stall"
"$FLEET" tick >/dev/null 2>&1
eq "the readable one isn't taken for the lane's own" "" "$(row HALF session_id)"
rm -f "$FLEET_STATE/oc-stall"

# ---- (9) the lane is launched again while a tick asks its old server: the old session is not the new launch's
stub '{"OC_STUB_DELAY": "0", "OC_STUB_STATUS": "0"}'
printf 'launched twice\n' > "$T/AGAIN.txt"
"$FLEET" launch --cli opencode --no-proof --dir "$W" AGAIN prompt "$T/AGAIN.txt" >/dev/null 2>&1
t "control: AGAIN's session is there" made AGAIN
tick_locked() { # jq-filter: a tick finds the id while the roster is locked, the filter changes the row, the lock goes
  local i asked=1
  mkdir "$FLEET_STATE/roster.lock.d"; printf '%s\n' "$$" > "$FLEET_STATE/roster.lock.d/pid"
  FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=180 "$FLEET" tick >/dev/null 2>"$T/tick.err" & waiter=$!
  for i in $(seq 1 600); do
    if grep -q "/session/ses_MINE$(row AGAIN port)/message" "$FLEET_STATE/oc-gets" 2>/dev/null; then asked=0; break; fi
    kill -0 "$waiter" 2>/dev/null || break
    sleep 0.2
  done
  t "control: the tick read the row and asked the server before the row changes" test "$asked" = 0
  sleep 2
  jq "$1" "$R" > "$R.t" && mv "$R.t" "$R"
  rm -f "$FLEET_STATE/roster.lock.d/pid"; rmdir "$FLEET_STATE/roster.lock.d"
  wait "$waiter"
}
: > "$FLEET_STATE/oc-gets"
tick_locked '.AGAIN.sidSince += 1'
eq "a row launched again meanwhile keeps no id" "" "$(row AGAIN session_id)"
: > "$FLEET_STATE/oc-gets"
tick_locked '.AGAIN.model = "other"'
eq "control: the same launch gets it" "ses_MINE$(row AGAIN port)" "$(row AGAIN session_id)"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
