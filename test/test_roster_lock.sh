#!/usr/bin/env bash
# test_roster_lock.sh: every roster.json write runs under one lock (issue #224), so concurrent launches and forgets
# never lose a row. Private tmux socket, temp FLEET_STATE, stub CLIs; never touches a real fleet.
#
# The race is forced, not hoped for: a PATH shim for mv holds every write to roster.json at a one-shot barrier until
# N writers have reached it (each has already read the roster by then), then lets them all through. Without a lock
# all N read the same old roster and the last mv wins, every time. With the lock only the holder reaches the
# barrier; it waits out the barrier's bound (3 s) and the rest follow one at a time. pauses.log proves the shim fired.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
command -v tmux >/dev/null 2>&1 || { echo "FAIL tmux is required"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-roster-lock.XXXXXX")
export FLEET_TMUX_SOCKET=fleet-test-roster-lock-$$ FLEET_TMUX_SESSION=rlock
export FLEET_STATE=$T/state FLEET_DIR=$T FLEET_NO_DESKS=1 FLEET_CONFIG_DIR=$T/config FLEET_STOP_WAIT=1
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_CLAUDE_JSON=$T/claude.json CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy XDG_CONFIG_HOME=$T/xdg
. "$(dirname "$0")/reap_run_procs.sh"
HOLDERS=
cleanup() {
  local rc=$? p; for p in $HOLDERS; do kill "$p" 2>/dev/null; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS + 1)); fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want '$3' got '$2')"; FAILS=$((FAILS + 1)); fi; }

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c \
  'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- shims: mv (the barrier) and, where the host has no flock(1) (macOS), a flock(1) twin on fcntl.flock
SHIM=$T/shim; mkdir -p "$SHIM"
cat > "$SHIM/mv" <<'EOF'
#!/bin/sh
# test shim: hold a write to roster.json at the barrier in $ROSTER_TEST_BARRIER until $ROSTER_TEST_N writers are there
for last; do :; done
case $last in
  */roster.json)
    b=${ROSTER_TEST_BARRIER:-}
    if [ -n "$b" ]; then
      echo "$$" >> "$b/pauses.log"
      i=0
      while [ ! -e "$b/release" ] && [ "$(wc -l < "$b/pauses.log")" -lt "$ROSTER_TEST_N" ] && [ "$i" -lt 30 ]; do
        sleep 0.1; i=$((i + 1))
      done
      : > "$b/release"
    fi ;;
esac
exec /bin/mv "$@"
EOF
chmod +x "$SHIM/mv"
if ! command -v flock >/dev/null 2>&1; then
  cat > "$SHIM/flock" <<'EOF'
#!/usr/bin/env python3
# test shim for flock(1): `flock -w SECS FD` and `flock -u FD` on an fd inherited from the calling shell. The lock
# belongs to the shared open file description, so it outlives this process, exactly as with flock(1).
import fcntl, sys, time
a = sys.argv[1:]
if a[0] == "-u":
    fcntl.flock(int(a[1]), fcntl.LOCK_UN); sys.exit(0)
w = None
if a[0] == "-w":
    w = float(a[1]); a = a[2:]
fd = int(a[0]); end = None if w is None else time.monotonic() + w
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); sys.exit(0)
    except BlockingIOError:
        if end is not None and time.monotonic() >= end:
            sys.exit(1)
        time.sleep(0.05)
EOF
  chmod +x "$SHIM/flock"
  FLOCK_NOTE="flock(1) shim on fcntl.flock (host has no flock)"
else
  FLOCK_NOTE="host flock(1)"
fi
export PATH="$SHIM:$PATH"

tmux -L "$FLEET_TMUX_SOCKET" new-session -d -s rlock -n home 'sleep 600'
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"

seed() { # a roster with one pre-existing row that no racer touches
  rm -rf "${FLEET_STATE:?}"; mkdir -p "$FLEET_STATE/inbox"
  jq -n '{SEED:{name:"SEED",cli:"claude",role:"worker",status:"parked",pane:"%9999",session_id:"s0",dir:"/tmp"}}' \
    > "$FLEET_STATE/roster.json"
}
barrier() { # n : a fresh barrier for n writers
  export ROSTER_TEST_BARRIER=$T/barrier ROSTER_TEST_N=$1
  rm -rf "${ROSTER_TEST_BARRIER:?}"; mkdir -p "$ROSTER_TEST_BARRIER"; : > "$ROSTER_TEST_BARRIER/pauses.log"
}
nobarrier() { unset ROSTER_TEST_BARRIER ROSTER_TEST_N; }
kill_lanes() { local p; for p in $(jq -r '.[] | .pane // empty' "$FLEET_STATE/roster.json" 2>/dev/null); do
  [ "$p" = "%9999" ] || tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$p" >/dev/null 2>&1; done; return 0; }
row_ok() { # name : the row is whole (name, cli and pane from its launch)
  jq -e --arg n "$1" '.[$n] | .name == $n and (.cli | length) > 0 and (.pane | startswith("%"))' \
    "$FLEET_STATE/roster.json" >/dev/null 2>&1
}

race_launch() { # label kind n : n concurrent launches of different lanes; every row and the seed must survive
  local label=$1 kind=$2 n=$3 i pids= rc=0
  seed; barrier "$n"
  for i in $(seq 1 "$n"); do
    FLEET_ROSTER_LOCK=$kind "$FLEET" launch --no-proof --dir "$T" "R$i" prompt "$T/prompt.txt" > "$T/launch-R$i.out" 2>&1 &
    pids="$pids $!"
  done
  for i in $pids; do wait "$i" || rc=1; done
  t "$label: all $n launches exit 0" test "$rc" = 0
  [ "$rc" = 0 ] || for i in $(seq 1 "$n"); do sed 's/^/    /' "$T/launch-R$i.out"; done
  t "$label: the barrier held writes to roster.json (pauses >= $n)" test "$(wc -l < "$ROSTER_TEST_BARRIER/pauses.log")" -ge "$n"
  for i in $(seq 1 "$n"); do t "$label: row R$i survives whole" row_ok "R$i"; done
  t "$label: the untouched SEED row survives" jq -e '.SEED.session_id == "s0"' "$FLEET_STATE/roster.json"
  t "$label: no lock left behind" test ! -e "$FLEET_STATE/roster.lock.d"
  nobarrier; kill_lanes
}

# ---- 1. the issue's failure case: N concurrent merges of different rows, on both lock mechanisms
race_launch "3 launches, mkdir lock" mkdir 3
race_launch "3 launches, flock ($FLOCK_NOTE)" flock 3

# ---- 2. a delete (fleet forget) racing a merge (fleet launch): the forgotten row stays gone, the new row stays
seed; barrier 2
FLEET_ROSTER_LOCK=mkdir "$FLEET" forget SEED > "$T/forget.out" 2>&1 & fp=$!
FLEET_ROSTER_LOCK=mkdir "$FLEET" launch --no-proof --dir "$T" R9 prompt "$T/prompt.txt" > "$T/launch-R9.out" 2>&1 & lp=$!
wait "$fp"; frc=$?; wait "$lp"; lrc=$?
t "forget vs launch: both exit 0" test "$frc$lrc" = 00
t "forget vs launch: the barrier held both writes" test "$(wc -l < "$ROSTER_TEST_BARRIER/pauses.log")" -ge 2
t "forget vs launch: the forgotten SEED row stays gone" jq -e 'has("SEED") | not' "$FLEET_STATE/roster.json"
t "forget vs launch: the launched R9 row survives whole" row_ok R9
nobarrier; kill_lanes

# ---- 3. mkdir lock: a live holder makes a writer fail within its bound and write nothing; a dead one is taken over
seed; mkdir "$FLEET_STATE/roster.lock.d"
sleep 60 & holder=$!; HOLDERS="$HOLDERS $holder"
printf '%s\n' "$holder" > "$FLEET_STATE/roster.lock.d/pid"
before=$(cat "$FLEET_STATE/roster.json")
out=$(FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=1 "$FLEET" forget SEED 2>&1); rc=$?
t "live mkdir holder: forget fails" test "$rc" != 0
t "live mkdir holder: the error names the lock and its holder" bash -c \
  'printf "%s" "$1" | grep -q "could not lock .*held by pid $2"' _ "$out" "$holder"
eq "live mkdir holder: roster unchanged" "$(cat "$FLEET_STATE/roster.json")" "$before"
t "live mkdir holder: its lock is left alone" test "$(cat "$FLEET_STATE/roster.lock.d/pid")" = "$holder"
out=$(FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=1 python3 "$ROOT/lib/fleet_roster.py" merge PY '{"cli":"codex"}' 2>&1); rc=$?
t "live mkdir holder: a Python writer waits on the same lock and fails" test "$rc" != 0
t "live mkdir holder: the Python writer wrote nothing" jq -e 'has("PY") | not' "$FLEET_STATE/roster.json"
{ kill "$holder"; wait "$holder"; } 2>/dev/null
out=$(FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=5 "$FLEET" forget SEED 2>&1); rc=$?
t "dead mkdir holder: forget takes the stale lock over and succeeds" test "$rc" = 0
t "dead mkdir holder: it says it took a stale lock over" bash -c 'printf "%s" "$1" | grep -q "took over a stale roster lock"' _ "$out"
t "dead mkdir holder: the row is gone" jq -e 'has("SEED") | not' "$FLEET_STATE/roster.json"
t "dead mkdir holder: no lock left behind" test ! -e "$FLEET_STATE/roster.lock.d"
seed; mkdir "$FLEET_STATE/roster.lock.d"  # a holder that died between mkdir and writing its pid
out=$(FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=10 FLEET_ROSTER_LOCK_NOPID_SECS=1 "$FLEET" forget SEED 2>&1); rc=$?
t "pid-less mkdir lock: taken over after its grace (1 s here, FLEET_ROSTER_LOCK_NOPID_SECS)" test "$rc" = 0
t "pid-less mkdir lock: the row is gone" jq -e 'has("SEED") | not' "$FLEET_STATE/roster.json"

# ---- 4. flock: a held lock makes bash and Python writers fail within their bound and write nothing
seed
( eval 'exec 7>"$FLEET_STATE/roster.lock"'; flock -w 5 7 && { : > "$T/flock-held"; sleep 60; } ) & holder=$!
HOLDERS="$HOLDERS $holder"
for i in $(seq 1 50); do [ -e "$T/flock-held" ] && break; sleep 0.1; done
t "flock holder: control: the holder has the lock" test -e "$T/flock-held"
before=$(cat "$FLEET_STATE/roster.json")
out=$(FLEET_ROSTER_LOCK=flock FLEET_ROSTER_LOCK_TIMEOUT=1 "$FLEET" forget SEED 2>&1); rc=$?
t "flock holder: forget fails" test "$rc" != 0
t "flock holder: the error names the lock" bash -c 'printf "%s" "$1" | grep -q "could not lock"' _ "$out"
out=$(FLEET_ROSTER_LOCK=flock FLEET_ROSTER_LOCK_TIMEOUT=1 python3 "$ROOT/lib/fleet_roster.py" merge PY '{"cli":"codex"}' 2>&1); rc=$?
t "flock holder: a Python writer waits on the same lock and fails" test "$rc" != 0
eq "flock holder: roster unchanged" "$(cat "$FLEET_STATE/roster.json")" "$before"
{ pkill -P "$holder"; kill "$holder"; wait "$holder"; } 2>/dev/null
t "flock released: forget succeeds" env FLEET_ROSTER_LOCK=flock FLEET_ROSTER_LOCK_TIMEOUT=5 "$FLEET" forget SEED

# ---- 5. Python writers: merge keeps the other rows and fields, del drops one row
seed
for kind in mkdir flock; do
  t "python merge ($kind) exits 0" env FLEET_ROSTER_LOCK=$kind python3 "$ROOT/lib/fleet_roster.py" merge SEED "{\"note$kind\":1}"
done
t "python merge: both patches landed, other fields kept" jq -e '.SEED.notemkdir == 1 and .SEED.noteflock == 1 and .SEED.session_id == "s0"' "$FLEET_STATE/roster.json"
t "python del exits 0" python3 "$ROOT/lib/fleet_roster.py" del SEED
t "python del: the row is gone" jq -e 'has("SEED") | not' "$FLEET_STATE/roster.json"
t "python: no lock left behind" test ! -e "$FLEET_STATE/roster.lock.d"
printf '{"KEEP": {"name": "KEEP"' > "$FLEET_STATE/roster.json"  # truncated, unparseable
before=$(cat "$FLEET_STATE/roster.json")
t "python merge into a corrupt roster fails" bash -c '! python3 "$1" merge PY "{\"cli\":\"codex\"}"' _ "$ROOT/lib/fleet_roster.py"
eq "python merge into a corrupt roster leaves the file unchanged" "$(cat "$FLEET_STATE/roster.json")" "$before"
t "control: bash merge into a corrupt roster fails too" bash -c '! "$1" forget KEEP' _ "$FLEET"
t "python: no lock left behind after the refusal" test ! -e "$FLEET_STATE/roster.lock.d"

if [ "$FAILS" -gt 0 ]; then echo "FAILED $FAILS"; exit 1; fi
echo "ALL PASS"
