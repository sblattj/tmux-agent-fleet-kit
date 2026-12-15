#!/usr/bin/env bash
# Tests for issue #764: a message to a desk that `fleet desks restart` has stopped no longer reopens it. Before the fix
# the message's auto-reopen (fleet send -> fleet reopen --for-message) relaunched the desk between the restart's stop
# and its own desks up; #569 only taught the restart to put up with that, and the restart's re-arm prompt never
# reached the desk. Now the message waits in the inbox while the restart's runner lives, the restart brings the desk
# back on its own, and its done line wakes it. A restart lock whose pid is dead or is not a restart runner is stale and
# never holds a reopen back; a runner killed after its stop leaves a follower that reopens the desk for the message.
# Issue #827: nor does a message reopen a desk while a fleet desks up holds the desks layout lock.
# Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME, a stub claude. MESSAGE_HOLD_TEST_FLEET: run against an
# older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${MESSAGE_HOLD_TEST_FLEET:-$HERE/../bin/fleet}
KIT=$(cd "$(dirname "$FLEET")/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/drmh.XXXXXX")
export FLEET_TMUX_SOCKET=drmh-$$
export FLEET_TMUX_SESSION=drmh
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0
export FLEET_BG_SESSION=drmhbg
export FLEET_DESKS_RESTART_POLL=0.3
export FLEET_PROOF_TIMEOUT=60
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_RESTART_RUNNER
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"
FAKE=
cleanup() {
  local rc=$?
  [ -z "$FAKE" ] || kill "$FAKE" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude: shows a prompt and registers its session the way Claude does once a resume is up, so a launch WITH its
# proof (a message's reopen runs without --no-proof) passes it at once
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
rs=; prev=; for a in "\$@"; do [ "\$prev" = --resume ] && rs=\$a; prev=\$a; done
[ -z "\$rs" ] || printf '{"pid":%s,"sessionId":"%s","status":"idle"}\n' \$\$ "\$rs" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
printf '> '
while :; do sleep 1; done
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
FL=$FLEET_STATE/log/fleet.log
IN=$FLEET_STATE/inbox/DECIDE.jsonl
LOG=$FLEET_STATE/log/desk-restart-DECIDE.log
LK=$FLEET_STATE/locks/desk-restart-DECIDE
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
live() { local p; p=$(pane "$1"); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
notlive() { ! live "$1"; }
status() { printf '{"pid":1,"sessionId":"%s","status":"%s"}\n' "$(sid "$1")" "$2" > "$FLEET_CLAUDE_HOME/sessions/$1.json"; }
reopens() { grep -c "DECIDE reopen of a stopped lane" "$FL" 2>/dev/null || true; }
send_route() { FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" send DECIDE "$1" 2>&1; }
# a reopen that just brought DECIDE back may still hold its lane lock (the launch proof): retry the stop, bounded
stop_decide() {
  local i
  for (( i = 0; i < 60; i++ )); do
    FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" stop DECIDE >/dev/null 2>&1; live DECIDE || return 0; sleep 0.5
  done
  return 1
}
# a process whose command line reads like a restart runner (`fleet-desks-restart ...`): the runner killed after its stop
fake_runner() { ( exec -a fleet-desks-restart sleep 300 ) </dev/null >/dev/null 2>&1 & FAKE=$!; }

out=$("$FLEET" desks up --no-proof --dir "$W" --only route,decide 2>&1); rc=$?
t "setup: desks up --only route,decide exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "setup: DECIDE is live" until_ok 40 live DECIDE
for d in ROUTE DECIDE; do
  printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid $d).jsonl"
done
dsid=$(sid DECIDE)
export FLEET_NO_TYPE_ROLES="decide route"  # no typed wakes into the stub panes

# ---- (1) the issue's case: a message reaches DECIDE between the restart's stop and its relaunch. A kit whose fleet
# shim sends the real message as ROUTE on the restart's first desks up (DECIDE is stopped, the runner holds its
# restart lock), and lets the desks up through once the send has finished or its reopen holds DECIDE's lane lock.
FK=$T/kit; mkdir -p "$FK/bin"; cp "$KIT/bin/fleet-desks-restart" "$FK/bin/"
ln -s "$KIT/lib" "$FK/lib"; ln -s "$KIT/roles" "$FK/roles"
cat > "$FK/bin/fleet" <<EOS
#!/usr/bin/env bash
if [ "\$1 \$2" = "desks up" ] && [ ! -e "$T/sent" ]; then
  : > "$T/sent"
  n0=\$(grep -c "DECIDE reopen of a stopped lane" "$FL" 2>/dev/null)
  ( env -u FLEET_DESKS_LOCK_HOLDER -u FLEET_RESTART_RUNNER FLEET_ROLE=route FLEET_NAME=ROUTE $(printf %q "$KIT/bin/fleet") send DECIDE "mid-restart message 764" > "$T/send.out" 2>&1; echo \$? > "$T/send.rc" ) </dev/null >/dev/null 2>&1 &
  for (( i = 0; i < 300; i++ )); do
    [ -s "$T/send.rc" ] && break
    [ "\$(grep -c "DECIDE reopen of a stopped lane" "$FL" 2>/dev/null)" -gt "\${n0:-0}" ] && break
    sleep 0.1
  done
fi
exec $(printf %q "$KIT/bin/fleet") "\$@"
EOS
chmod +x "$FK/bin/fleet"
status DECIDE idle
p0=$(pane DECIDE); n0=$(reopens)
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE bash "$FK/bin/fleet-desks-restart" DECIDE --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "setup: the shim sent the message during the restart" test -e "$T/sent"
t "the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "the restart went through its stop of DECIDE's live pane" grep -q "stopping pane $p0" "$LOG"
t "the log ends OK restarted" grep -q "OK restarted DECIDE" "$LOG"
t "the message's send finished" until_ok 400 test -s "$T/send.rc"
eq "the send exits 0" 0 "$(cat "$T/send.rc" 2>/dev/null)"
t "the send says the restart holds the message (no reopen)" grep -q "fleet desks restart in progress" "$T/send.out" \
  || printf '    send said: %s\n' "$(cat "$T/send.out" 2>/dev/null)"
eq "the message ran no reopen of DECIDE" "$n0" "$(reopens)"
t "the restart's own desks up brought DECIDE back (no other lifecycle command relaunched it)" bash -c '! grep -q "was already back\|lane lock: another lifecycle command" "$1"' _ "$LOG"
t "DECIDE is live on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p0"
eq "DECIDE is on its own session" "$dsid" "$(sid DECIDE)"
eq "one DECIDE desk pane, no second copy" 1 "$(tm list-panes -a -F '#{pane_dead} #{@fleet-desk}' | grep -cx '0 decide')"
lm=$(grep -n "mid-restart message 764" "$IN" | head -1 | cut -d: -f1)
ld=$(grep -n "desk restart of DECIDE done" "$IN" | tail -1 | cut -d: -f1)
t "the message is in DECIDE's inbox" test -n "$lm"
t "the restart's done line, which wakes DECIDE, comes after it in the inbox" test -n "$ld" -a "${lm:-0}" -lt "${ld:-0}"
t "the follower saw the restart end and DECIDE live" until_ok 40 grep -q "restart-follow DECIDE: restart ended, status live," "$FL"
t "the follower sent no second pointer to a live DECIDE" bash -c '! grep -q "waited in your inbox while fleet desks restart ran" "$1"' _ "$IN"

# ---- (2) a stale restart lock never holds a reopen back: a dead pid, a live pid that is no restart runner (reused),
# and a lock dir with no pid past the grace
for case in dead reused nopid; do
  t "setup ($case): DECIDE is stopped" stop_decide
  rm -rf "${LK:?}"; mkdir -p "$LK"
  case $case in
    dead) sleep 0 & dp=$!; wait "$dp"; echo "$dp" > "$LK/pid" ;;
    reused) sleep 300 </dev/null >/dev/null 2>&1 & rp=$!; echo "$rp" > "$LK/pid" ;;
    nopid) touch -t 202001010000 "$LK" ;;
  esac
  n1=$(reopens)
  out=$(send_route "stale lock $case 764"); rc=$?
  t "stale lock ($case): the send reopened DECIDE" has "$out" "reopened DECIDE" || printf '    %s\n' "$out"
  t "stale lock ($case): DECIDE is live" until_ok 40 live DECIDE
  t "stale lock ($case): one reopen ran" test "$(reopens)" -gt "$n1"
  [ "$case" != reused ] || kill "$rp" 2>/dev/null
done
rm -rf "${LK:?}"

# ---- (3) the runner dies after its stop: the message waits while the runner lives (a reopen --for-message is refused
# too), then the follower brings DECIDE back for it
t "setup (3): DECIDE is stopped" stop_decide
mkdir -p "$LK"; fake_runner; echo "$FAKE" > "$LK/pid"
t "setup (3): the fake runner reads as fleet-desks-restart" bash -c 'ps -o command= -p "$1" | grep -q fleet-desks-restart' _ "$FAKE"
n2=$(reopens)
out=$(send_route "message for a dead restart 764"); rc=$?
t "(3) the send holds the message for the restart" has "$out" "fleet desks restart in progress (runner pid $FAKE)" || printf '    %s\n' "$out"
out=$(FLEET_ROLE=worker FLEET_NAME=w1 "$FLEET" reopen DECIDE --for-message 2>&1); rc=$?
t "(3) fleet reopen --for-message is refused while the runner lives" test $rc -ne 0
t "(3) its refusal names the restart" has "$out" "fleet desks restart in progress (runner pid $FAKE)" || printf '    %s\n' "$out"
sleep 2
t "(3) DECIDE stays down while the runner lives" notlive DECIDE
eq "(3) no reopen ran" "$n2" "$(reopens)"
kill "$FAKE" 2>/dev/null; FAKE=
t "(3) the follower reopens DECIDE once the runner is gone" until_ok 120 live DECIDE
t "(3) DECIDE's inbox points it at the waiting message" until_ok 40 grep -q "message(s) waited in your inbox while fleet desks restart ran" "$IN"
eq "(3) DECIDE is still on its own session" "$dsid" "$(sid DECIDE)"
rm -rf "${LK:?}"

# ---- (4) the runner's own lines are not held: its FAILED line still brings back a desk it stopped
t "setup (4): DECIDE is stopped" stop_decide
mkdir -p "$LK"; fake_runner; echo "$FAKE" > "$LK/pid"
out=$(FLEET_RESTART_RUNNER=$FAKE python3 "$KIT/lib/fleet_mesh.py" send desk-restart DECIDE "desk restart of DECIDE FAILED: test 764" 2>&1)
t "(4) the runner's own line reopens DECIDE" has "$out" "reopened DECIDE" || printf '    %s\n' "$out"
t "(4) DECIDE is live" until_ok 40 live DECIDE
kill "$FAKE" 2>/dev/null; FAKE=; rm -rf "${LK:?}"

# ---- (5) issue #827: a message never reopens a desk while a fleet desks up holds the desks layout lock (#228). That
# reopen would hold the desk's lane lock while its own desks up waited on the layout lock, and the running desks up,
# needing the lane lock to start the desk, failed with "DECIDE has a lifecycle command in progress". A holder whose
# pid is gone is stale and blocks nothing.
DL=$FLEET_STATE/locks/desks-layout
t "setup (5): DECIDE is stopped" stop_decide
mkdir -p "${DL%/*}"; sleep 300 </dev/null >/dev/null 2>&1 & FAKE=$!; rm -f "$DL"; ln -s "$FAKE" "$DL"
n5=$(reopens)
out=$(FLEET_ROLE=worker FLEET_NAME=w1 "$FLEET" reopen DECIDE --for-message 2>&1); rc=$?
t "(5) a reopen --for-message of a desk is refused while a desks up holds the layout lock" test $rc -ne 0
t "(5) its refusal names the desks up" has "$out" "fleet desks up in progress (pid $FAKE)" || printf '    %s\n' "$out"
t "(5) the refusal is in the fleet log" grep -q "DECIDE reopen for a message refused: fleet desks up in progress" "$FL"
out=$(send_route "message during a desks up 827"); rc=$?
t "(5) the send exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "(5) the message is in DECIDE's inbox" grep -q "message during a desks up 827" "$IN"
sleep 2
t "(5) DECIDE stays down while the desks up holds the lock" notlive DECIDE
eq "(5) no reopen ran" "$n5" "$(reopens)"
kill "$FAKE" 2>/dev/null; wait "$FAKE" 2>/dev/null; FAKE=
out=$(send_route "message after a desks up died 827"); rc=$?
t "(5) a stale layout lock (holder gone) holds nothing: the send reopened DECIDE" has "$out" "reopened DECIDE" \
  || printf '    %s\n' "$out"
t "(5) DECIDE is live" until_ok 40 live DECIDE
rm -f "$DL"

echo
[ "$FAILS" -eq 0 ] && echo "ALL PASS" || echo "$FAILS FAIL"
[ "$FAILS" -eq 0 ]
