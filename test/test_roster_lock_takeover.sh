#!/usr/bin/env bash
# test_roster_lock_takeover.sh: a stale mkdir roster lock (its holder crashed) is taken over by exactly one writer,
# even when a burst of writers arrives together (issue #237, a follow-up to #224). No tmux, temp state only.
#
# Each round leaves a lock behind (a dead owner pid, or no pid at all), then starts 4 writers together (3 bash writers
# sourcing lib/fleet_roster.sh, 1 Python writer through lib/fleet_roster.py) at a shared gate. Every writer merges its
# own row. Two probes:
#   rows     every writer's row and the SEED row survive (two holders lose one: the last mv of roster.json wins)
#   overlap  a PATH shim on mv takes a sentinel dir while a bash writer's roster.json mv is in flight and logs OVERLAP
#            if another writer's is already there, so two holders show up even when no row happens to be lost
# The "forced" rounds make the bad interleaving happen every time instead of hoping for it: a ps shim answers the
# first liveness check of the dead pid only once a second writer has read the same dead pid, and holds
# every later one until the first writer's takeover has installed a new owner pid; the mv shim stretches any rename
# of a lock back into place (the old code's hand-back) by 0.3 s. Each forced round checks the hold really happened.
# The live fleet roster is never touched: FLEET_STATE points into the temp dir and a guard checks the live roster.
set -u
# guard: the roster of whatever fleet this shell belongs to must never get a row from this test (rows are prefixed)
LIVE_ROSTER=${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet}/roster.json
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-roster-takeover.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
live_clean() { [ ! -f "$LIVE_ROSTER" ] || ! jq -e 'keys | any(startswith("rlt237-"))' "$LIVE_ROSTER" >/dev/null 2>&1; }
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS + 1)); fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want '$3' got '$2')"; FAILS=$((FAILS + 1)); fi; }

t "guard: control: the live roster has no test rows before the run" live_clean
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c \
  'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

ROUNDS=${ROSTER_TAKEOVER_ROUNDS:-12}  # unforced dead-pid rounds; pid-less rounds wait out the grace, so fewer
export FLEET_ROSTER_LOCK_NOPID_SECS=1  # the pid-less grace (default 5 s): every writer still waits it out together
export STATE=$T/state P=$T/probe
export FLEET_STATE=$STATE  # lib/fleet_roster.py reads FLEET_STATE; never let a writer reach a real fleet's roster
case $FLEET_STATE in "$T"/*) ;; *) echo "FAIL FLEET_STATE is not under the temp dir"; exit 1 ;; esac
export REAL_MV REAL_PS; REAL_MV=$(command -v mv); REAL_PS=$(command -v ps)

# ---- shims, live only while ROSTER_PROBE_HOLD / ROSTER_FORCE_PID are set
SHIM=$T/shim; mkdir -p "$SHIM"
cat > "$SHIM/mv" <<'EOF'
#!/bin/sh
# test shim: overlap probe around roster.json writes; stretch a rename of a lock back into place (the hand-back)
for last; do :; done
case $last in
  */roster.json)
    if [ -n "${ROSTER_PROBE_HOLD:-}" ]; then
      if mkdir "$P/in" 2>/dev/null; then
        sleep "$ROSTER_PROBE_HOLD"; "$REAL_MV" "$@"; rc=$?; rmdir "$P/in"; exit "$rc"
      fi
      echo "OVERLAP $$" >> "$P/log"
    fi ;;
  */roster.lock.d)
    case ${1:-} in *roster.lock.d.stale.*)
      if [ -n "${ROSTER_FORCE_PID:-}" ]; then echo "handback $$" >> "$P/log"; sleep 0.3; fi ;;
    esac ;;
esac
exec "$REAL_MV" "$@"
EOF
cat > "$SHIM/ps" <<'EOF'
#!/bin/sh
# test shim: the first liveness check of the dead pid answers at once; every later one waits (bounded, 3 s) until
# the lock holds a new owner pid, so a second writer judges the old owner dead after the first one took over
if [ -n "${ROSTER_FORCE_PID:-}" ] && [ "${1:-}" = -p ] && [ "${2:-}" = "$ROSTER_FORCE_PID" ]; then
  if mkdir "$P/first-judge" 2>/dev/null; then # answer only once a second writer has read the same dead pid too
    i=0; while [ ! -e "$P/second-judge" ] && [ "$i" -lt 150 ]; do sleep 0.02; i=$((i + 1)); done
  else
    : > "$P/second-judge"; i=0
    while [ "$i" -lt 60 ]; do
      o=$(cat "$STATE/roster.lock.d/pid" 2>/dev/null || true)
      [ -n "$o" ] && [ "$o" != "$ROSTER_FORCE_PID" ] && break
      sleep 0.05; i=$((i + 1))
    done
    echo "held-judge $$ $i" >> "$P/log"
  fi
fi
exec "$REAL_PS" "$@"
EOF
chmod +x "$SHIM/mv" "$SHIM/ps"
export PATH="$SHIM:$PATH"

cat > "$T/writer.sh" <<'EOF'
#!/usr/bin/env bash
# writer NAME: wait at the gate, then merge one row through lib/fleet_roster.sh
ROSTER=$STATE/roster.json
die() { echo "DIE $*" >&2; exit 1; }
. "$ROOT/lib/fleet_roster.sh"
i=0; while [ ! -e "$P/gate" ] && [ "$i" -lt 200 ]; do sleep 0.02; i=$((i + 1)); done
roster_merge "$1" '{"w":1}'
EOF
cat > "$T/pywriter.sh" <<'EOF'
#!/usr/bin/env bash
i=0; while [ ! -e "$P/gate" ] && [ "$i" -lt 200 ]; do sleep 0.02; i=$((i + 1)); done
exec python3 "$ROOT/lib/fleet_roster.py" merge "$1" '{"w":1}'
EOF
export ROOT

dead_pid() { local p; sh -c 'exit 0' & p=$!; wait "$p"; echo "$p"; }

round() { # label kind(dead|nopid) forced(0|1) hold -> 0 when every check held; prints one line per failure
  local label=$1 kind=$2 forced=$3 hold=$4 pids= i rc=0 bad=0 dp=
  rm -rf "${STATE:?}" "${P:?}"; mkdir -p "$STATE" "$P"; : > "$P/log"
  jq -n '{SEED:{name:"SEED",session_id:"s0"}}' > "$STATE/roster.json"
  mkdir "$STATE/roster.lock.d"
  if [ "$kind" = dead ]; then dp=$(dead_pid); printf '%s\n' "$dp" > "$STATE/roster.lock.d/pid"; fi
  for i in 1 2 3; do
    ( [ "$forced" = 1 ] && export ROSTER_FORCE_PID=$dp
      ROSTER_PROBE_HOLD=$hold FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=30 exec bash "$T/writer.sh" "rlt237-B$i" ) \
      > "$P/w-B$i.out" 2>&1 &
    pids="$pids $!"
  done
  # the Python writer isn't behind the ps shim: in forced rounds it starts only once the race is set up (a second
  # judge held), so it can't take the dead lock over first and leave the bash writers nothing to race for
  ( if [ "$forced" = 1 ]; then
      i=0; while ! grep -q held-judge "$P/log" 2>/dev/null && [ "$i" -lt 250 ]; do sleep 0.02; i=$((i + 1)); done
    fi
    FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=30 exec bash "$T/pywriter.sh" rlt237-PY ) > "$P/w-PY.out" 2>&1 &
  pids="$pids $!"
  sleep 0.2; : > "$P/gate"
  for i in $pids; do wait "$i" || rc=1; done
  [ "$rc" = 0 ] || { echo "    $label: a writer failed: $(cat "$P"/w-*.out | grep -v WARN | head -3)"; bad=1; }
  for i in rlt237-B1 rlt237-B2 rlt237-B3 rlt237-PY SEED; do
    jq -e --arg n "$i" 'has($n)' "$STATE/roster.json" >/dev/null 2>&1 || { echo "    $label: row $i lost"; bad=1; }
  done
  if grep -q OVERLAP "$P/log"; then echo "    $label: $(grep -c OVERLAP "$P/log") overlapping roster.json writes (two holders)"; bad=1; fi
  leftover=$(ls -a "$STATE" | grep '^roster\.lock' || true)
  [ -z "$leftover" ] || { echo "    $label: left behind: $(echo $leftover)"; bad=1; }
  if [ "$forced" = 1 ] && ! grep -q held-judge "$P/log"; then
    echo "    $label: control: no second judge of the dead pid was held (the race was not set up)"; bad=1; fi
  return "$bad"
}

many() { # label kind forced hold n -> one PASS/FAIL line for n rounds
  local label=$1 kind=$2 forced=$3 hold=$4 n=$5 k fails=0
  for k in $(seq 1 "$n"); do round "$label round $k" "$kind" "$forced" "$hold" || fails=$((fails + 1)); done
  eq "$label: $n rounds, no row lost and no two holders" "$fails failed" "0 failed"
}

# ---- 1. forced: the interleaving from the issue, every time
many "forced, dead owner (each round checks the ps shim held a second judge)" dead 1 1.0 3

# ---- 2. unforced bursts: a crashed holder's lock, then 4 writers released together
many "burst, dead owner" dead 0 0.05 "$ROUNDS"
many "burst, pid-less lock" nopid 0 0.05 2

# ---- 3. the takeover still says what it did, and the lock format is unchanged (holder pid in roster.lock.d/pid)
rm -rf "${STATE:?}"; mkdir -p "$STATE/roster.lock.d"; printf '%s\n' "$(dead_pid)" > "$STATE/roster.lock.d/pid"
jq -n '{}' > "$STATE/roster.json"
out=$(ROOT=$ROOT bash -c 'ROSTER=$STATE/roster.json; die() { echo "DIE $*"; exit 1; }; . "$ROOT/lib/fleet_roster.sh"
  FLEET_ROSTER_LOCK=mkdir roster_lock && cat "$STATE/roster.lock.d/pid" && echo "self $$" && roster_unlock' 2>&1)
t "takeover: it warns that it took over a stale lock" bash -c 'printf "%s" "$1" | grep -q "took over a stale roster lock"' _ "$out"
t "takeover: the new owner pid is the writer's own" bash -c \
  'p=$(printf "%s\n" "$1" | sed -n "s/^self //p"); printf "%s\n" "$1" | grep -qx "$p"' _ "$out"
t "takeover: unlock leaves nothing behind" test -z "$(ls -a "$STATE" | grep '^roster\.lock' || true)"

t "guard: the live fleet roster ($LIVE_ROSTER) got no row from this test" live_clean

if [ "$FAILS" -gt 0 ]; then echo "FAILED $FAILS"; exit 1; fi
echo "ALL PASS"
