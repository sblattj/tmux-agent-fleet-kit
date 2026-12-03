#!/usr/bin/env bash
# test_roster_lock_frozen_taker.sh: a writer that freezes in the middle of taking over a stale mkdir roster lock can't
# give the lock two holders (issue #248, a follow-up to #237). No tmux, temp state only.
#
# The bad interleaving, forced every time:
#   1. the lock's owner pid is dead; taker B reads it and judges it dead
#   2. holder A takes the stale lock over first and holds it (until the test releases it)
#   3. B renames roster.lock.d/pid to its claim: that is A's live pid now, not the dead one
#   4. B freezes (SIGSTOP) before it puts A's pid back, so the held lock has no pid file
#   5. a bash waiter and a Python waiter start and wait well past the pid-less grace (1 s here via FLEET_ROSTER_LOCK_NOPID_SECS; default 5 s)
# Every holder takes a sentinel dir while it holds; a second holder finds it taken and logs OVERLAP.
# B is a bash writer (a PATH shim on mv does the rename, then stops its caller) or a Python writer (a test-side driver
# wraps os.rename the same way; nothing in lib/ knows about it). The control freezes B on the dead owner's own pid
# file instead (its claim really is the dead pid): that case was already safe, so it must pass with and without a fix.
# The live fleet state is never touched: FLEET_STATE points into the temp dir, and a guard looks in the live state dir
# for this test's own footprint (lock artifacts naming one of its pids), never for "anything changed": a real fleet
# rewrites roster.json and takes roster.lock.d whenever a lane launches or parks (issue #264).
# The freeze fires once per round: once resumed, B may legitimately rename an owner's pid file to a claim again (under
# load it can judge a stale pid dead: A unlocked and was reaped in between), and a second stop nobody continues hung
# the file on Linux (issue #343). Every wait is bounded; a writer still running at the end of a round is a FAIL.
set -u
LIVE_STATE=${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet}
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-roster-frozen.XXXXXX")
PIDS=
cleanup() { # never leave a stopped or waiting writer behind
  local p
  for p in $PIDS; do kill -CONT "$p" 2>/dev/null; kill "$p" 2>/dev/null; done
  rm -rf "${T:?}"
}
trap cleanup EXIT
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS + 1)); fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want '$3' got '$2')"; FAILS=$((FAILS + 1)); fi; }
dead_pid() { local p; sh -c 'exit 0' & p=$!; wait "$p"; echo "$p"; }

# ---- guard (issue #264): this test's footprint in a state dir, never a checksum of it
# PIDS: every writer this test starts (bash and Python lock their own pid); DEADS: each round's planted dead owner.
# A lock artifact is roster.lock.d itself, its pid / claim.<pid>.* / own.* files, and roster.lock.d.free.<pid>.* (an
# unlock's rename, with its files). It is the test's when its name has .<pid>. or its content is <pid>, for a test pid.
DEADS=
footprint() { # dir [dead] -> prints each lock artifact in dir naming a pid of this test; nothing means clean.
  # A foreign pid, a missing dir, an unmatched glob or a file gone mid-read all read as clean. With dead, a pid that is
  # alive is skipped: once every writer is reaped, a live process on that pid is not this test's (pid reuse).
  local d=$1 dead=${2:-} f n p hit
  for f in "$d/roster.lock.d" "$d"/roster.lock.d/* "$d"/roster.lock.d.free.* "$d"/roster.lock.d.free.*/*; do
    [ -e "$f" ] || continue
    n=${f##*/}
    for p in $PIDS $DEADS; do
      hit=
      case .$n. in *".$p."*) hit=1 ;; esac
      if [ -z "$hit" ] && [ -f "$f" ] && grep -qx "$p" "$f" 2>/dev/null; then hit=1; fi
      [ -n "$hit" ] || continue
      if [ -n "$dead" ] && ps -p "$p" >/dev/null 2>&1; then continue; fi
      printf '%s (pid %s)\n' "$f" "$p"; break
    done
  done
}
clean() { # label dir [dead]: PASS when footprint finds nothing in dir, else FAIL naming what it found
  local hits; hits=$(footprint "$2" "${3:-}")
  if [ -z "$hits" ]; then echo "PASS $1"; else echo "FAIL $1 (found: $(printf '%s' "$hits" | tr '\n' ';'))"; FAILS=$((FAILS + 1)); fi
}

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c \
  'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# guard controls on fake live dirs of their own (each a fresh dir standing in for the live state)
fake() { local f; f=$(mktemp -d "$T/fakelive.XXXXXX"); printf '{"lane-x":{"state":"live"}}\n' > "$f/roster.json"; echo "$f"; }
gp=$(dead_pid)
F=$(fake); mkdir "$F/roster.lock.d"; echo 1 > "$F/roster.lock.d/pid"; echo 1 > "$F/roster.lock.d/claim.1.77"
mkdir "$F/roster.lock.d.free.1.5"; echo 1 > "$F/roster.lock.d.free.1.5/pid"
eq "guard control: a foreign writer's roster.json and lock artifacts read clean" "$(PIDS=$gp footprint "$F")" ""
F=$(fake); eq "guard control: a fake live dir with no lock reads clean" "$(PIDS=$gp footprint "$F")" ""
eq "guard control: a missing dir reads clean" "$(PIDS=$gp footprint "$T/no-such-dir")" ""
F=$(fake); mkdir "$F/roster.lock.d"; echo "$gp" > "$F/roster.lock.d/pid"
t "guard control: a lock pid file holding a test pid reads dirty" test -n "$(PIDS=$gp footprint "$F")"
t "guard control: ... and clean() fails on it" bash -c 'case $1 in "FAIL "*"roster.lock.d/pid (pid "*) exit 0 ;; esac; exit 1' _ \
  "$(PIDS=$gp FAILS=0 clean x "$F")"
F=$(fake); mkdir "$F/roster.lock.d"; echo 1 > "$F/roster.lock.d/claim.$gp.42"
t "guard control: a claim named for a test pid reads dirty" test -n "$(PIDS=$gp footprint "$F")"
F=$(fake); mkdir "$F/roster.lock.d.free.$gp.9"
t "guard control: an unlock's free dir named for a test pid reads dirty" test -n "$(PIDS=$gp footprint "$F")"
F=$(fake); mkdir "$F/roster.lock.d"; echo "$gp" > "$F/roster.lock.d/claim.1.3"
t "guard control: a planted dead owner's pid (DEADS) reads dirty" test -n "$(DEADS=$gp footprint "$F")"
F=$(fake); mkdir "$F/roster.lock.d"; echo "$$" > "$F/roster.lock.d/pid"
t "guard control: dead mode skips a pid that is alive (reused, not ours)" test -z "$(PIDS=$$ footprint "$F" dead)"
t "guard control: ... which reads dirty outside dead mode" test -n "$(PIDS=$$ footprint "$F")"

export STATE=$T/state P=$T/probe ROOT
export FLEET_STATE=$STATE FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=30 FLEET_ROSTER_LOCK_NOPID_SECS=1
for v in "$FLEET_STATE" "$STATE"; do # the writers lock in $STATE (holder.sh, holder.py); lib/ falls back to FLEET_STATE
  case $v in "$T"/*) ;; *) echo "FAIL the writers' state dir is not under the temp dir"; exit 1 ;; esac
done
export REAL_MV; REAL_MV=$(command -v mv)

SHIM=$T/shim; mkdir -p "$SHIM"
cat > "$SHIM/mv" <<'EOF'
#!/bin/sh
# test shim, live only when ROSTER_FREEZE is set: a rename of the lock's pid file to a claim waits (live mode) until
# another writer owns the lock, does the rename, then stops the calling writer (SIGSTOP) before it can put it back.
# Once per round: a later claim rename by the resumed writer is a plain mv (issue #343).
for last; do :; done
case ${ROSTER_FREEZE:-}:$last in
  live:*/claim.*|dead:*/claim.*)
    [ -e "$P/b-in-mv" ] && exec "$REAL_MV" "$@"
    : > "$P/b-in-mv"
    if [ "$ROSTER_FREEZE" = live ]; then
      i=0
      while [ "$i" -lt 100 ]; do
        o=$(cat "$STATE/roster.lock.d/pid" 2>/dev/null || true)
        [ -n "$o" ] && [ "$o" != "$ROSTER_DEAD" ] && break
        sleep 0.05; i=$((i + 1))
      done
    fi
    "$REAL_MV" "$@"; rc=$?
    echo "frozen $(cat "$last" 2>/dev/null)" >> "$P/log"
    kill -STOP "$PPID"
    exit "$rc" ;;
esac
exec "$REAL_MV" "$@"
EOF
chmod +x "$SHIM/mv"

cat > "$T/holder.sh" <<'EOF'
#!/usr/bin/env bash
# holder NAME HOLD: take the roster lock through lib/fleet_roster.sh, hold the sentinel, wait for $P/release.NAME
# (bounded by HOLD tenths of a second), release
ROSTER=$STATE/roster.json
die() { echo "DIE $*" >&2; exit 1; }
. "$ROOT/lib/fleet_roster.sh"
roster_lock || { echo "timeout $1" >> "$P/log"; exit 1; }
if mkdir "$P/in" 2>/dev/null; then echo "acq $1" >> "$P/log"; else echo "OVERLAP $1" >> "$P/log"; fi
i=0; while [ ! -e "$P/release.$1" ] && [ "$i" -lt "$2" ]; do sleep 0.1; i=$((i + 1)); done
rmdir "$P/in" 2>/dev/null
roster_unlock
echo "done $1" >> "$P/log"
EOF
cat > "$T/holder.py" <<'EOF'
# holder NAME HOLD [freeze]: the Python twin of holder.sh. With freeze, os.rename of the lock's pid file to a claim is
# wrapped here (a test-side driver; lib/ has no hook): wait until another writer owns the lock, rename, then SIGSTOP.
# Once per round, like the bash shim: a later claim rename by the resumed writer is a plain rename (issue #343).
import os, signal, sys, time
sys.path.insert(0, os.path.join(os.environ["ROOT"], "lib"))
import fleet_roster

name, hold = sys.argv[1], int(sys.argv[2])
P, state = os.environ["P"], os.environ["STATE"]
log = lambda s: open(os.path.join(P, "log"), "a").write(s + "\n")
if len(sys.argv) > 3:
    real_rename = os.rename
    def rename(src, dst):
        if os.path.basename(str(dst)).startswith("claim.") and not os.path.exists(os.path.join(P, "b-in-mv")):
            open(os.path.join(P, "b-in-mv"), "w").close()
            for _ in range(100):
                try:
                    o = open(os.path.join(state, "roster.lock.d", "pid")).read().strip()
                except OSError:
                    o = ""
                if o and o != os.environ["ROSTER_DEAD"]:
                    break
                time.sleep(0.05)
            real_rename(src, dst)
            log("frozen " + open(dst).read().strip())
            os.kill(os.getpid(), signal.SIGSTOP)
            return
        real_rename(src, dst)
    os.rename = rename
try:
    with fleet_roster.locked(state):
        try:
            os.mkdir(os.path.join(P, "in"))
            log("acq " + name)
        except FileExistsError:
            log("OVERLAP " + name)
        for _ in range(hold):
            if os.path.exists(os.path.join(P, "release." + name)):
                break
            time.sleep(0.1)
        try:
            os.rmdir(os.path.join(P, "in"))
        except OSError:
            pass
except fleet_roster.RosterLockTimeout:
    log("timeout " + name)
    sys.exit(1)
log("done " + name)
EOF

wait_for() { # tenths cmd... -> 0 once cmd succeeds, 1 when the bound runs out (polls every 0.1 s, no busy loop)
  local n=$1; shift
  while [ "$n" -gt 0 ]; do "$@" && return 0; sleep 0.1; n=$((n - 1)); done; "$@"
}
logged() { grep -q "^$1\$" "$P/log" 2>/dev/null; }
stopped() { case $(ps -o stat= -p "$1" 2>/dev/null) in *T*) return 0 ;; esac; return 1; }
gone() { case $(ps -o stat= -p "$1" 2>/dev/null) in ''|Z*) return 0 ;; esac; return 1; }
reap() { # label tenths pid... -> waits up to tenths for each pid to exit, then reaps it. A writer still running (a
  # stopped one included) is continued, killed and reported as FAIL, so a round can never hang on it (issue #343).
  local l=$1 n=$2 p st; shift 2
  for p; do
    if ! wait_for "$n" gone "$p"; then
      st=$(ps -o stat= -p "$p" 2>/dev/null | tr -d ' ')
      echo "FAIL $l: writer $p still running after the bound (state ${st:-?}), killed"; FAILS=$((FAILS + 1))
      kill -CONT "$p" 2>/dev/null; kill -KILL "$p" 2>/dev/null
    fi
    wait "$p" 2>/dev/null
  done
  return 0
}
all_done() { local n; for n in "$@"; do logged "done $n" || return 1; done; }

start() { # name lang(sh|py) hold [freeze-mode] -> pid in LAST
  local name=$1 lang=$2 hold=$3 mode=${4:-}
  if [ "$lang" = sh ]; then
    ( if [ -n "$mode" ]; then export ROSTER_FREEZE=$mode PATH="$SHIM:$PATH"; fi
      exec bash "$T/holder.sh" "$name" "$hold" ) > "$P/$name.out" 2>&1 &
  else
    ( exec python3 "$T/holder.py" "$name" "$hold" ${mode:+freeze} ) > "$P/$name.out" 2>&1 &
  fi
  LAST=$!; PIDS="$PIDS $LAST"
}

round() { # label taker-lang(sh|py) mode(live|dead) -> PASS/FAIL lines
  local label=$1 lang=$2 mode=$3 b a w pw names
  rm -rf "${STATE:?}" "${P:?}"; mkdir -p "$STATE" "$P"; : > "$P/log"
  ROSTER_DEAD=$(dead_pid); export ROSTER_DEAD; DEADS="$DEADS $ROSTER_DEAD"
  mkdir "$STATE/roster.lock.d"; printf '%s\n' "$ROSTER_DEAD" > "$STATE/roster.lock.d/pid"
  start B "$lang" 3 "$mode"; b=$LAST
  t "$label: taker B judged the dead owner and reached its claim" wait_for 50 test -e "$P/b-in-mv"
  names="B W PW"
  if [ "$mode" = live ]; then # A takes the stale lock over while B is still on its way to the rename
    start A sh 150; a=$LAST; names="A $names"
    t "$label: holder A took the stale lock over" wait_for 50 logged "acq A"
  fi
  t "$label: control: B is stopped mid-claim" wait_for 50 stopped "$b"
  # B's claim is on disk now, wherever the writers resolved their state: the guard must see it here, and not in live
  t "$label: guard: control: the footprint shows in the test's own state dir" test -n "$(footprint "$STATE")"
  clean "$label: guard: the live state holds no lock artifact of this test mid-round" "$LIVE_STATE"
  if [ "$mode" = live ]; then
    t "$label: control: B's claim holds A's live pid" grep -q "^frozen $a\$" "$P/log"
  else
    t "$label: control: B's claim holds the dead owner's pid" grep -q "^frozen $ROSTER_DEAD\$" "$P/log"
  fi
  start W sh 3; w=$LAST
  start PW py 3; pw=$LAST
  # the waiters' pid-less grace is 1 s here: give them 3 (or stop at the first overlap), then release A and resume B
  wait_for 30 grep -q '^OVERLAP' "$P/log"
  : > "$P/release.A"
  kill -CONT "$b" 2>/dev/null
  t "$label: every writer got the lock in the end" wait_for 200 all_done $names
  eq "$label: no two holders at once" "$(grep -c '^OVERLAP' "$P/log")" 0
  eq "$label: no writer timed out" "$(grep -c '^timeout' "$P/log")" 0
  leftover=$(ls -a "$STATE" | grep '^roster\.lock' || true)
  eq "$label: nothing left behind in the state dir" "$leftover" ""
  eq "$label: B froze exactly once" "$(grep -c '^frozen' "$P/log")" 1
  reap "$label: every writer exited" 100 ${a:-} $b $w $pw
}

# reap controls, in a subshell that owns its writers (its stderr drops bash's "Killed" job note): a stopped writer
# fails the bound fast instead of hanging, and is gone after it; one that exits reaps quietly
rc=$( ( exec sh -c 'kill -STOP $$; exit 0' ) & sp=$!; wait_for 50 stopped "$sp" || echo "not-stopped"
  FAILS=0; reap "inner" 5 "$sp"; gone "$sp" && echo "reaped"; echo "inner_fails=$FAILS" ) 2>/dev/null
t "control: reap fails on a stopped writer instead of hanging, and kills it" bash -c \
  'printf "%s" "$1" | grep -q "^FAIL inner: writer .* (state T" && printf "%s\n" "$1" | grep -qx reaped &&
   printf "%s" "$1" | grep -q "inner_fails=1" && ! printf "%s" "$1" | grep -q not-stopped' _ "$rc"
rc=$( ( exec sh -c 'exit 0' ) & sp=$!; FAILS=0; reap "inner" 50 "$sp"; echo "inner_fails=$FAILS" ) 2>/dev/null
eq "control: reap on a writer that exits prints nothing" "$rc" "inner_fails=0"

round "frozen bash taker holding a live holder's pid" sh live
round "frozen Python taker holding a live holder's pid" py live
round "control: frozen bash taker holding the dead pid" sh dead

clean "guard: the live fleet state holds no lock artifact of this test" "$LIVE_STATE" dead
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; exit 0; fi
echo "$FAILS FAIL"; exit 1
