# Sourced by bin/fleet and bin/fleet-lifecycle: the only code that writes $STATE/roster.json (issue #224).
# The caller sets STATE and ROSTER and defines die(). Every write runs under one exclusive lock, so two launches,
# parks, reopens or forgets at the same moment can no longer read the same old roster and lose a row (last mv won).
# Readers stay lock-free: each write still lands as one atomic mv of a complete file.
#
# Lock: flock(1) on $STATE/roster.lock when flock is installed (Linux), else a mkdir lock at $STATE/roster.lock.d
# (macOS) holding an owner pid. lib/fleet_roster.py takes the same lock the same way, so Python writers join it.
#   FLEET_ROSTER_LOCK=flock|mkdir   force the mechanism (every writer of one fleet must pick the same one)
#   FLEET_ROSTER_LOCK_TIMEOUT=SECS  how long a writer waits for the lock (default 30), then fails without writing
#   FLEET_ROSTER_LOCK_NOPID_SECS=N  whole seconds before a pid-less mkdir lock counts as stale (default 5; tests)
# A mkdir lock whose owner pid is gone is stale and is taken over in place (issue #237): the owner file is always
# installed by one exclusive hard link of a complete temp file (ln fails if pid exists), and a taker first renames
# the dead owner's pid file to a claim (only one renamer wins), checks it holds the pid it judged dead, then links its
# own. Nobody but the holder's unlock ever renames or removes roster.lock.d, so a burst of waiters can't slip a mkdir
# into a gap and give the lock two holders. One with no owner file for 5 s (its holder died between mkdir and linking
# the pid) is taken by that same exclusive link, unless a claim in it holds a live pid: then a taker renamed a live
# owner's pid file (the lock changed hands after it judged the old owner dead) and hasn't put it back yet, maybe
# because it is frozen, so a waiter links that claim back as the pid instead (issue #248).
# After a power cut a leftover lock can name a pid that a later program has: see roster_holds (#1053). That program may
# be a writer itself, so a taker asks roster_holds again after its rename (the writer may have taken the lock between),
# and a writer taking over a lock that names its own pid drops the old claim before its new note goes in (#1053).

ROSTER_LOCK_FD=9
unset ROSTER_BOOT

roster_lock_kind() {
  case ${FLEET_ROSTER_LOCK:-} in
    flock|mkdir) printf '%s\n' "$FLEET_ROSTER_LOCK" ;;
    *) if command -v flock >/dev/null 2>&1; then echo flock; else echo mkdir; fi ;;
  esac
}

roster_write_owner() { # file: write this (sub)shell's own pid. $$ is the parent's in a ( ... ) subshell, bash 3.2
  # has no BASHPID, and $(...) would report its own short-lived subshell, so sh is forked straight from this shell.
  if [ -n "${BASHPID:-}" ]; then printf '%s\n' "$BASHPID" > "$1"; else sh -c 'echo $PPID' > "$1"; fi
}

roster_pid_alive() { [ -n "${1:-}" ] && ps -p "$1" >/dev/null 2>&1; }

roster_boot() { # -> ROSTER_BOOT: this boot of the computer, or empty. The same text as _boot_id in lib/fleet_roster.py
  [ -z "${ROSTER_BOOT+x}" ] || return 0
  ROSTER_BOOT=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || sysctl -n kern.bootsessionuuid 2>/dev/null \
    || /usr/sbin/sysctl -n kern.bootsessionuuid 2>/dev/null || true)
  roster_is_boot "$ROSTER_BOOT" || ROSTER_BOOT=
}

roster_is_boot() { case $1 in *[!0-9A-Fa-f-]*) return 1 ;; esac; [ "${#1}" = 36 ]; } # a whole boot id

roster_holds() { # dir pid -> 0 when that pid, which the lock names, still holds it. Every owner leaves an empty file
  # dir/boot.<pid>.<boot id>. Notes for this pid that all name other boots mean the pid is a later program's, as after a
  # power cut (#1053). No note (an older kit's lock), one that names no whole boot id, or an unknown boot of our own
  # means it holds.
  local n seen=
  roster_pid_alive "$2" || return 1
  for n in "$1/boot.$2."*; do
    [ -e "$n" ] || continue
    roster_boot
    [ -n "$ROSTER_BOOT" ] && [ "${n##*.}" != "$ROSTER_BOOT" ] && roster_is_boot "${n##*.}" || return 0
    seen=1
  done
  [ -z "$seen" ]
}

roster_install_pid() { # dir -> 0 when this (sub)shell now owns dir: its pid linked to dir/pid in one exclusive step.
  # The boot note goes in first, so no reader sees the pid without it; one an earlier boot left for this pid goes out.
  # While the notes name only earlier boots, a claim holding this pid is the leftover pid file, not a live owner's: it
  # goes out first, or a waiter would put it back as ours once the new note is in, and we would wait for ourselves.
  local tmp me c rc=1
  tmp=$(mktemp "$1/own.XXXXXX" 2>/dev/null) || return 1
  roster_boot
  if roster_write_owner "$tmp" && me=$(cat "$tmp") && [ -n "$me" ]; then
    if ! roster_holds "$1" "$me"; then
      for c in "$1"/claim.*; do
        [ "$(cat "$c" 2>/dev/null)" != "$me" ] || rm -f "$c"
      done
    fi
    rm -f "$1/boot.$me."*
    [ -z "$ROSTER_BOOT" ] || { : > "$1/boot.$me.$ROSTER_BOOT"; } 2>/dev/null || true
  fi
  [ -s "$tmp" ] && ln "$tmp" "$1/pid" 2>/dev/null && rc=0
  rm -f "$tmp"
  return "$rc"
}

roster_live_claim() { # dir -> 0 when a pid-less dir is still held: a taker that renamed a live owner's pid file to
  # its claim is between that rename and putting it back (issue #248). Put it back for it (exclusive, never over anyone's).
  local c o
  for c in "$1"/claim.*; do
    [ -f "$c" ] || continue
    o=$(cat "$c" 2>/dev/null || true)
    if roster_holds "$1" "$o"; then ln "$c" "$1/pid" 2>/dev/null; return 0; fi
  done
  return 1
}

roster_lock() { # -> 0 holding the lock, 1 timed out (nothing held)
  local kind timeout d pid nopid=0 waited=0 claim grace
  timeout=${FLEET_ROSTER_LOCK_TIMEOUT:-30}
  grace=${FLEET_ROSTER_LOCK_NOPID_SECS:-5}  # whole seconds a pid-less dir must stay pid-less before a takeover
  case $grace in ''|*[!0-9]*) grace=5 ;; esac
  kind=$(roster_lock_kind)
  mkdir -p "$STATE"
  if [ "$kind" = flock ]; then
    eval "exec $ROSTER_LOCK_FD>\"\$STATE/roster.lock\"" || return 1
    if flock -w "$timeout" "$ROSTER_LOCK_FD"; then ROSTER_LOCK_HELD=flock; return 0; fi
    eval "exec $ROSTER_LOCK_FD>&-"
    return 1
  fi
  d=$STATE/roster.lock.d
  # 10 tries a second; bounded by timeout (whole seconds, counted in tenths)
  while :; do
    if mkdir "$d" 2>/dev/null; then
      if roster_install_pid "$d"; then ROSTER_LOCK_HELD=mkdir; return 0; fi
      # a waiter took this pid-less dir over after its grace (we stalled): it is theirs now
    fi
    pid=$(cat "$d/pid" 2>/dev/null || true)
    if [ -n "$pid" ]; then
      nopid=0
      if ! roster_holds "$d" "$pid"; then
        claim=$d/claim.$$.$RANDOM$RANDOM
        if mv "$d/pid" "$claim" 2>/dev/null; then # only one claimer can take this pid file
          # asked again after the mv: a later program with this pid may have taken the lock since we judged it
          if [ "$(cat "$claim" 2>/dev/null || true)" = "$pid" ] && ! roster_holds "$d" "$pid" && roster_install_pid "$d"; then
            rm -f "$claim"
            echo "WARN took over a stale roster lock (owner pid $pid is gone)" >&2
            ROSTER_LOCK_HELD=mkdir; return 0
          fi
          ln "$claim" "$d/pid" 2>/dev/null # not a dead owner's: put it back, never over anyone's
          rm -f "$claim" # no return to the top from here: every failed try meets the deadline and the sleep
        fi
      fi
    elif roster_live_claim "$d"; then
      nopid=0 # held: its owner's pid file is in a taker's claim, not gone (the taker may be frozen; we put it back)
    elif [ -d "$d" ]; then
      nopid=$((nopid + 1))
      if [ "$nopid" -ge $((grace * 10)) ]; then
        nopid=0
        if ! roster_live_claim "$d" && roster_install_pid "$d"; then
          echo "WARN took over a roster lock with no owner pid" >&2
          ROSTER_LOCK_HELD=mkdir; return 0
        fi
      fi
    fi
    waited=$((waited + 1))
    [ "$waited" -lt $((timeout * 10)) ] || return 1
    sleep 0.1
  done
}

roster_unlock() {
  local gone
  case ${ROSTER_LOCK_HELD:-} in
    flock) flock -u "$ROSTER_LOCK_FD" 2>/dev/null; eval "exec $ROSTER_LOCK_FD>&-" ;;
    mkdir) # rename it away first, so a late put-back never lands in a half-removed dir
      gone=$STATE/roster.lock.d.free.$$.$RANDOM$RANDOM
      if mv "$STATE/roster.lock.d" "$gone" 2>/dev/null; then rm -rf "${gone:?}"; fi ;;
  esac
  ROSTER_LOCK_HELD=
}

roster_lock_holder() { # for error text: the mkdir lock's owner pid, if any
  local p
  p=$(cat "$STATE/roster.lock.d/pid" 2>/dev/null || true)
  [ -z "$p" ] || printf ' (held by pid %s)' "$p"
}

roster_first() { # no roster yet: 1.x records that the fleet starts on 1.x, so no update takes it for one from 0.x (#505)
  local root
  [ ! -e "$STATE/roster.json" ] || return 0
  root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd) || return 1
  case $(cat "$root/VERSION" 2>/dev/null) in ''|0.*|v0.*) return 0 ;; esac
  FLEET_STATE=$STATE python3 -B "$root/lib/fleet_update_migration.py" --record-start
}

roster_update() { # jq-args... (filter last): rewrite the roster with jq under the lock; dies on failure
  local t rc=0
  roster_lock || die "could not lock $ROSTER within ${FLEET_ROSTER_LOCK_TIMEOUT:-30}s$(roster_lock_holder); not written"
  roster_first || { roster_unlock; die "could not write $ROSTER for the first time"; }
  [ -s "$ROSTER" ] || printf '{}\n' > "$ROSTER"
  if t=$(mktemp "$STATE/.roster.XXXXXX"); then
    if jq "$@" "$ROSTER" > "$t"; then mv "$t" "$ROSTER" || rc=1; else rm -f "$t"; rc=1; fi
  else
    rc=1
  fi
  roster_unlock
  [ "$rc" = 0 ] || die "could not update $ROSTER"
}

roster_merge() { # name json-patch: shallow-merge the patch into the row (a null value is kept as null)
  roster_update --arg n "$1" --argjson p "$2" '.[$n] = ((.[$n] // {}) + $p)'
}

roster_del() { # name: drop the row
  roster_update --arg n "$1" 'del(.[$n])'
}
