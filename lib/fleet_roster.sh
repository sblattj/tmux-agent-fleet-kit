# Sourced by bin/fleet and bin/fleet-lifecycle: the only code that writes $STATE/roster.json (issue #224).
# The caller sets STATE and ROSTER and defines die(). Every write runs under one exclusive lock, so two launches,
# parks, reopens or forgets at the same moment can no longer read the same old roster and lose a row (last mv won).
# Readers stay lock-free: each write still lands as one atomic mv of a complete file.
#
# Lock: flock(1) on $STATE/roster.lock when flock is installed (Linux), else a mkdir lock at $STATE/roster.lock.d
# (macOS) holding an owner pid. lib/fleet_roster.py takes the same lock the same way, so Python writers join it.
#   FLEET_ROSTER_LOCK=flock|mkdir   force the mechanism (every writer of one fleet must pick the same one)
#   FLEET_ROSTER_LOCK_TIMEOUT=SECS  how long a writer waits for the lock (default 30), then fails without writing
# A mkdir lock whose owner pid is gone is stale and is taken over (renamed away, never rm -rf then mkdir, which two
# waiters can both win). One with no owner file for 5 s (its holder died between mkdir and writing the pid) too.

ROSTER_LOCK_FD=9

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

roster_lock() { # -> 0 holding the lock, 1 timed out (nothing held)
  local kind timeout d pid nopid=0 waited=0 stale
  timeout=${FLEET_ROSTER_LOCK_TIMEOUT:-30}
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
  while ! mkdir "$d" 2>/dev/null; do
    pid=$(cat "$d/pid" 2>/dev/null || true)
    if [ -n "$pid" ]; then
      nopid=0
      if ! roster_pid_alive "$pid"; then
        stale=$d.stale.$$.$RANDOM
        if mv "$d" "$stale" 2>/dev/null; then
          if [ "$(cat "$stale/pid" 2>/dev/null || true)" = "$pid" ]; then
            rm -rf "${stale:?}"
            echo "WARN took over a stale roster lock (owner pid $pid is gone)" >&2
          else # another waiter took it over and a live writer holds it now: hand it back
            mv "$stale" "$d" 2>/dev/null || rm -rf "${stale:?}"
          fi
          continue
        fi
      fi
    elif [ -d "$d" ]; then
      nopid=$((nopid + 1))
      if [ "$nopid" -ge 50 ]; then
        stale=$d.stale.$$.$RANDOM
        if mv "$d" "$stale" 2>/dev/null; then
          if [ -e "$stale/pid" ]; then mv "$stale" "$d" 2>/dev/null || rm -rf "${stale:?}"; else
            rm -rf "${stale:?}"; echo "WARN took over a roster lock with no owner pid" >&2; fi
        fi
        nopid=0; continue
      fi
    fi
    waited=$((waited + 1))
    [ "$waited" -lt $((timeout * 10)) ] || return 1
    sleep 0.1
  done
  roster_write_owner "$d/pid"
  ROSTER_LOCK_HELD=mkdir
  return 0
}

roster_unlock() {
  case ${ROSTER_LOCK_HELD:-} in
    flock) flock -u "$ROSTER_LOCK_FD" 2>/dev/null; eval "exec $ROSTER_LOCK_FD>&-" ;;
    mkdir) rm -rf "${STATE:?}/roster.lock.d" ;;
  esac
  ROSTER_LOCK_HELD=
}

roster_lock_holder() { # for error text: the mkdir lock's owner pid, if any
  local p
  p=$(cat "$STATE/roster.lock.d/pid" 2>/dev/null || true)
  [ -z "$p" ] || printf ' (held by pid %s)' "$p"
}

roster_update() { # jq-args... (filter last): rewrite the roster with jq under the lock; dies on failure
  local t rc=0
  roster_lock || die "could not lock $ROSTER within ${FLEET_ROSTER_LOCK_TIMEOUT:-30}s$(roster_lock_holder); not written"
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
