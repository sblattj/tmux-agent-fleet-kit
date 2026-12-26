#!/usr/bin/env bash
# test_roster_lock_reused_pid.sh: after a power cut the mkdir roster lock can name a pid that a later program has now.
# Such a lock never holds; one that may be held always does (#1053). No tmux, temp state only.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-roster-reused.XXXXXX")
PIDS=
cleanup() { local p; for p in $PIDS; do kill "$p" 2>/dev/null; done; rm -rf "${T:?}"; }
trap cleanup EXIT
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS + 1)); fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want '$3' got '$2')"; FAILS=$((FAILS + 1)); fi; }

export STATE=$T/state FLEET_STATE=$T/state FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_NOPID_SECS=1
L=$STATE/roster.lock.d
OLD=11111111-2222-3333-4444-555555555555  # another boot
cat > "$T/w.sh" <<'EOS'
ROSTER=$STATE/roster.json; die() { echo "$*" >&2; exit 1; }
. "$1/lib/fleet_roster.sh"
[ -z "${T_BOOT+x}" ] || ROSTER_BOOT=$T_BOOT  # as if this writer ran in another boot, or couldn't read it
# T_LEFT: a dead owner's lock that also has another boot's note for this writer's own pid
[ -z "${T_LEFT:-}" ] || { mkdir -p "$STATE/roster.lock.d"; echo 999999 > "$STATE/roster.lock.d/pid"; : > "$STATE/roster.lock.d/boot.$$.$T_LEFT"; }
case $2 in
  boot) roster_boot 2>/dev/null; printf '%s\n' "${ROSTER_BOOT:-}" ;;
  merge) roster_merge "$3" '{"a":1}' ;;
  try) roster_lock || exit 1; roster_unlock ;;
  hold) roster_lock || exit 1; : > "$3"; while [ ! -e "$3.go" ]; do sleep 0.1; done; roster_unlock ;;
esac
EOS
cat > "$T/w.py" <<'EOS'
import os, sys, time
sys.path.insert(0, os.path.join(sys.argv[1], "lib"))
import fleet_roster as r
if "T_BOOT" in os.environ:
    r._boot = os.environ["T_BOOT"]
if os.environ.get("T_LEFT"):
    d = os.path.join(os.environ["STATE"], "roster.lock.d")
    os.makedirs(d)
    for n, text in (("pid", "999999\n"), ("boot.%d.%s" % (os.getpid(), os.environ["T_LEFT"]), "")):
        with open(os.path.join(d, n), "w") as f:
            f.write(text)
if sys.argv[2] == "boot":
    print(r._boot_id() if hasattr(r, "_boot_id") else "")
elif sys.argv[2] == "try":
    with r.locked():
        pass
else:
    with r.locked():
        open(sys.argv[3], "w").close()
        while not os.path.exists(sys.argv[3] + ".go"):
            time.sleep(0.1)
EOS
merge() { # bash|python row timeout
  if [ "$1" = bash ]; then FLEET_ROSTER_LOCK_TIMEOUT=$3 bash "$T/w.sh" "$ROOT" merge "$2"
  else FLEET_ROSTER_LOCK_TIMEOUT=$3 python3 -B "$ROOT/lib/fleet_roster.py" merge "$2" '{"a":1}'; fi
}
try() { # bash|python boot: does a writer that takes this for its own boot get the lock?
  if [ "$1" = bash ]; then T_BOOT=$2 FLEET_ROSTER_LOCK_TIMEOUT=1 bash "$T/w.sh" "$ROOT" try
  else T_BOOT=$2 FLEET_ROSTER_LOCK_TIMEOUT=1 python3 -B "$T/w.py" "$ROOT" try; fi
}
kept() { ! try "$@"; }
refused() { ! merge "$1" NEW 1 && ! jq -e 'has("NEW")' "$STATE/roster.json"; }
plant() { rm -rf "${STATE:?}"; mkdir -p "$L"; printf '{"SEED":{"a":0}}\n' > "$STATE/roster.json"; printf '%s\n' "$P" > "$L/${1:-pid}"; }
sleep 600 & P=$!; PIDS="$PIDS $P"

BOOT=$(bash "$T/w.sh" "$ROOT" boot)
t "this boot has a name" test -n "$BOOT"
eq "bash and Python name it the same" "$(python3 -B "$T/w.py" "$ROOT" boot)" "$BOOT"

for w in bash python; do
  plant; : > "$L/boot.$P.$OLD"
  t "$w: a lock from another boot is taken over though its pid runs" merge "$w" NEW 3
  t "$w: ... the new row and the old one are there" jq -e 'has("NEW") and has("SEED")' "$STATE/roster.json"
  t "$w: ... and no lock is left" test ! -e "$L"
  plant claim.99999.7; : > "$L/boot.$P.$OLD"
  t "$w: one cut off half way through a takeover is taken over too" merge "$w" NEW 4
  for c in "no note" "a note of this boot" "notes of both boots" "another pid's note" "an empty boot name" "half a boot name"; do
    plant
    case $c in
      "a note of this boot") : > "$L/boot.$P.$BOOT" ;;
      "notes of both boots") : > "$L/boot.$P.$OLD"; : > "$L/boot.$P.$BOOT" ;;
      "another pid's note") : > "$L/boot.1$P.$OLD" ;;
      "an empty boot name") : > "$L/boot.$P." ;;
      "half a boot name") : > "$L/boot.$P.${OLD%-*}" ;;
    esac
    t "$w: control: $c: the lock holds" refused "$w"
    eq "$w: control: $c: its owner is unchanged" "$(cat "$L/pid" 2>/dev/null)" "$P"
  done
  plant; : > "$L/boot.$P.$OLD"
  t "$w: control: this boot can't be read: the lock holds" kept "$w" ""
done

# a lock really held, by one language and wanted by the other
hold() { # bash|python flag
  if [ "$1" = bash ]; then bash "$T/w.sh" "$ROOT" hold "$2"; else python3 -B "$T/w.py" "$ROOT" hold "$2"; fi
}
for h in bash python; do
  rm -rf "${STATE:?}"; mkdir -p "$STATE"
  hold "$h" "$T/held.$h" & hp=$!; PIDS="$PIDS $hp"
  for _ in $(seq 1 100); do [ -e "$T/held.$h" ] && break; sleep 0.1; done
  t "$h holder: it has the lock" test -e "$T/held.$h"
  o=$(cat "$L/pid" 2>/dev/null)
  t "$h holder: its note names this boot" test -e "$L/boot.$o.$BOOT"
  for w in bash python; do
    t "$h holder: a $w writer waits and gives up" refused "$w"
    t "$h holder: ... also a $w writer that can't read its boot" kept "$w" ""
  done
  eq "$h holder: it still holds" "$(cat "$L/pid" 2>/dev/null)" "$o"
  : > "$T/held.$h.go"; wait "$hp"
  t "$h holder: a writer gets in once it lets go" merge bash NEW 5
done

# each side reads the note the other side's owner wrote: a writer in another boot takes the lock over
for h in bash python; do for w in bash python; do
  rm -rf "${STATE:?}"; mkdir -p "$STATE"
  hold "$h" "$T/x.$h.$w" & hp=$!; PIDS="$PIDS $hp"
  for _ in $(seq 1 100); do [ -e "$T/x.$h.$w" ] && break; sleep 0.1; done
  t "$w reads the note of a $h owner: same boot: held" kept "$w" "$BOOT"
  t "$w reads the note of a $h owner: another boot: taken over" try "$w" "$OLD"
  : > "$T/x.$h.$w.go"; wait "$hp"
done; done

# an owner that can't read its boot leaves no note; one that an earlier boot left for the same pid must not cost it the lock
for h in bash python; do
  rm -rf "${STATE:?}"; mkdir -p "$STATE"
  T_LEFT=$OLD T_BOOT='' hold "$h" "$T/left.$h" & hp=$!; PIDS="$PIDS $hp"
  for _ in $(seq 1 100); do [ -e "$T/left.$h" ] && break; sleep 0.1; done
  t "$h owner without a boot name, an old note for its pid: it has the lock" test -e "$T/left.$h"
  for w in bash python; do t "$h owner without a boot name, an old note for its pid: $w waits" kept "$w" "$BOOT"; done
  : > "$T/left.$h.go"; wait "$hp"
done

# many writers at once on a leftover lock: one takeover at a time, no row lost
for r in 1 2 3; do
  plant; : > "$L/boot.$P.$OLD"; ws=
  for i in 1 2 3; do merge bash "B$i" 20 2>/dev/null & ws="$ws $!"; merge python "Y$i" 20 2>/dev/null & ws="$ws $!"; done
  for p in $ws; do wait "$p"; done
  eq "burst $r: every row is there" "$(jq -r 'keys | join(" ")' "$STATE/roster.json")" "B1 B2 B3 SEED Y1 Y2 Y3"
done
# The leftover pid is the writer's OWN (after a restart it can be given the same number again). Two forced orders:
#   judged: a waiter judged that pid dead, then the writer took the lock over before the waiter's rename
#   putback: the writer is about to link its pid; another waiter looks at the writer's claim of the old pid file
cat > "$T/own.sh" <<'EOS'
# role scenario: owner plants the leftover lock with its own pid; other is the second writer
ROSTER=$STATE/roster.json; die() { echo "$*" >&2; exit 1; }
. "$1/lib/fleet_roster.sh"
role=$2 sc=$3
w() { local i=0; while [ ! -e "$F/$1" ] && [ "$i" -lt "$2" ]; do sleep 0.05; i=$((i + 1)); done; }
case $role.$sc in
  other.judged) mv() { case $1 in */pid) [ -e "$F/judged" ] || { : > "$F/judged"; w owner.in 100; command mv "$@"; local rc=$?; : > "$F/renamed"; return $rc; } ;; esac; command mv "$@"; } ;;
  owner.putback) ln() { case $2 in */pid) [ -e "$F/linking" ] || { : > "$F/linking"; local i=0; while [ ! -e "$2" ] && [ "$i" -lt 30 ]; do sleep 0.05; i=$((i + 1)); done; } ;; esac; command ln "$@"; } ;;
esac
if [ "$role" = owner ]; then
  mkdir "$L"; echo $$ > "$L/pid"; : > "$L/boot.$$.$OLD"; : > "$F/planted"
  [ "$sc" != judged ] || w judged 100
else
  w planted 100; [ "$sc" != putback ] || w linking 100
fi
roster_lock || { echo "timeout $role" >> "$F/log"; exit 1; }
mkdir "$F/in" 2>/dev/null || echo "OVERLAP $role" >> "$F/log"
: > "$F/$role.in"
if [ "$role.$sc" = owner.judged ]; then w renamed 100; w other.in 20; fi
rmdir "$F/in" 2>/dev/null
roster_unlock
echo "got $role" >> "$F/log"
EOS
cat > "$T/own.py" <<'EOS'
import os, sys, time
sys.path.insert(0, os.path.join(sys.argv[1], "lib"))
import fleet_roster as r
role, sc = sys.argv[2], sys.argv[3]
F, L = os.environ["F"], os.environ["L"]
def w(n, tries):
    for _ in range(tries):
        if os.path.exists(os.path.join(F, n)):
            break
        time.sleep(0.05)
def flag(n):
    open(os.path.join(F, n), "w").close()
def log(s):
    with open(os.path.join(F, "log"), "a") as f:
        f.write(s + "\n")
if (role, sc) == ("other", "judged"):
    rename = os.rename
    def hooked(a, b):
        if os.path.basename(a) != "pid" or os.path.exists(os.path.join(F, "judged")):
            return rename(a, b)
        flag("judged"); w("owner.in", 100)
        try:
            rename(a, b)
        finally:
            flag("renamed")
    os.rename = hooked
if (role, sc) == ("owner", "putback"):
    link = os.link
    def hooked(a, b):
        if os.path.basename(b) == "pid" and not os.path.exists(os.path.join(F, "linking")):
            flag("linking")
            for _ in range(30):
                if os.path.exists(b):
                    break
                time.sleep(0.05)
        return link(a, b)
    os.link = hooked
if role == "owner":
    os.mkdir(L)
    with open(os.path.join(L, "pid"), "w") as f:
        f.write("%d\n" % os.getpid())
    open(os.path.join(L, "boot.%d.%s" % (os.getpid(), os.environ["OLD"])), "w").close()
    flag("planted")
    if sc == "judged":
        w("judged", 100)
else:
    w("planted", 100)
    if sc == "putback":
        w("linking", 100)
try:
    with r.locked():
        try:
            os.mkdir(os.path.join(F, "in"))
        except FileExistsError:
            log("OVERLAP " + role)
        flag(role + ".in")
        if (role, sc) == ("owner", "judged"):
            w("renamed", 100); w("other.in", 20)
        try:
            os.rmdir(os.path.join(F, "in"))
        except OSError:
            pass
except r.RosterLockTimeout:
    log("timeout " + role)
    sys.exit(1)
log("got " + role)
EOS
export L OLD
own() { # bash|python role scenario
  if [ "$1" = bash ]; then exec bash "$T/own.sh" "$ROOT" "$2" "$3"; else exec python3 -B "$T/own.py" "$ROOT" "$2" "$3"; fi
}
for sc in judged putback; do for o in bash python; do for w in bash python; do
  rm -rf "${STATE:?}"; mkdir -p "$STATE"; export F=$T/own.$sc.$o.$w; mkdir "$F"; : > "$F/log"
  FLEET_ROSTER_LOCK_TIMEOUT=8; export FLEET_ROSTER_LOCK_TIMEOUT FLEET_ROSTER_LOCK_NOPID_SECS=5
  ( own "$o" owner "$sc" ) 2>/dev/null & a=$!; ( own "$w" other "$sc" ) 2>/dev/null & b=$!; PIDS="$PIDS $a $b"
  wait "$a"; wait "$b"
  l="own pid, $sc: $o writer, $w waiter"
  if [ "$sc" = judged ]; then t "$l: control: the waiter renamed after the writer had the lock" test -e "$F/renamed" -a -e "$F/owner.in"
  else t "$l: control: the writer stopped just before linking its pid" test -e "$F/linking"; fi
  eq "$l: one holder at a time, both got in" "$(sort "$F/log" | tr '\n' ';')" "got other;got owner;"
  t "$l: no lock is left" test ! -e "$L"
done; done; done
export FLEET_ROSTER_LOCK_NOPID_SECS=1; unset FLEET_ROSTER_LOCK_TIMEOUT

# a takeover that can't finish (a full disk, a lock dir that can't be written) still ends at the timeout
ends() { # bash|python full|ro|nopid (nopid: a full disk, a dir with no owner pid, no grace)
  rm -rf "${STATE:?}"; mkdir -p "$L"; [ "$2" = nopid ] || echo 999999 > "$L/pid"
  [ "$2" != ro ] || chmod 555 "$L"
  local full=$2 grace=1; [ "$2" != nopid ] || { full=full; grace=0; }
  if [ "$1" = bash ]; then
    local h=:; [ "$full" != full ] || h='mktemp() { return 1; }'
    FLEET_ROSTER_LOCK_NOPID_SECS=$grace bash -c "die() { exit 1; }; ROSTER=x; . '$ROOT/lib/fleet_roster.sh'; $h; roster_lock" >/dev/null 2>&1 &
  else
    FLEET_ROSTER_LOCK_NOPID_SECS=$grace python3 -B -c "
import sys; sys.path.insert(0, '$ROOT/lib'); import fleet_roster as r
if '$full' == 'full':
    def f(**k): raise OSError(28, 'no space')
    r.tempfile.mkstemp = f
with r.locked(): pass" >/dev/null 2>&1 &
  fi
  local p=$! i=0; PIDS="$PIDS $p"
  while kill -0 "$p" 2>/dev/null && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i + 1)); done
  local rc=0; kill -0 "$p" 2>/dev/null && { kill "$p"; rc=1; }
  wait "$p" 2>/dev/null; chmod 755 "$L"
  return "$rc"
}
export FLEET_ROSTER_LOCK_TIMEOUT=2
for w in bash python; do for how in full ro nopid; do t "$w: takeover fails ($how): the writer stops at its timeout" ends "$w" "$how"; done; done
unset FLEET_ROSTER_LOCK_TIMEOUT

# a taker that lost the rename to a writer who has since let go gets the free lock, even past its deadline
lost() {
  rm -rf "${STATE:?}"; mkdir -p "$L"; echo 999999 > "$L/pid"
  FLEET_ROSTER_LOCK_TIMEOUT=1 python3 -B -c "
import os, shutil, sys, time; sys.path.insert(0, '$ROOT/lib'); import fleet_roster as r
real = os.rename
def other(a, b):
    r.os.rename = real
    shutil.rmtree(os.path.dirname(a)); time.sleep(1.5)
    real(a, b)
r.os.rename = other
with r.locked(): pass"
}
t "python: lost the rename past its deadline, lock free: the writer gets it" lost

t "guard: the planted pid ran all along" kill -0 "$P"

if [ "$FAILS" -gt 0 ]; then echo "FAILED $FAILS"; exit 1; fi
echo "ALL PASS"
