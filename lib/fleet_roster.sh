# Sourced by bin/fleet and bin/fleet-lifecycle: the only code that writes $STATE/roster.json (issue #224).
# The caller sets STATE and ROSTER and defines die(). Every write runs under one exclusive lock, so two launches,
# parks, reopens or forgets at the same moment can no longer read the same old roster and lose a row (last mv won).
# Readers stay lock-free: each write still lands as one atomic mv of a complete file.
#
# The lock is lib/fleet_roster_lock.py, the same one for both languages (issue #1114). It belongs to two files this
# shell opens, so the system drops it when the shell and what it started under the lock are gone: nothing is taken over.
#   FLEET_ROSTER_LOCK_TIMEOUT=SECS  how long a writer waits for the lock (default 30), then fails without writing

ROSTER_LIB=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# read now, not at the write: a command that runs while the kit goes back to a version without this file can still write
ROSTER_LOCK_PY=$(cat "$ROSTER_LIB/fleet_roster_lock.py" 2>/dev/null) || ROSTER_LOCK_PY=

roster_write_owner() { # file: write this (sub)shell's own pid. $$ is the parent's in a ( ... ) subshell, bash 3.2
  # has no BASHPID, and $(...) would report its own short-lived subshell, so sh is forked straight from this shell.
  if [ -n "${BASHPID:-}" ]; then printf '%s\n' "$BASHPID" > "$1"; else sh -c 'echo $PPID' > "$1"; fi
}

roster_lock() { # -> 0 holding the lock; else nothing held and ROSTER_LOCK_WHY says why. Uses fd 8 and 9, and 7:
  # the pipe to the command that asked for the write. When that command is killed while we wait, we stop waiting too.
  ROSTER_LOCK_WHY="could not lock $ROSTER: the lock can't be opened in $STATE"
  mkdir -p "$STATE" || return 1
  { exec 8< "$STATE" 9>> "$STATE/roster.lock"; } || return 1
  # only the word "locked" counts: python also ends with 0 on an empty or cut-off file
  ROSTER_LOCK_WHY=$(python3 -ISB - take "$STATE" "${FLEET_ROSTER_LOCK_TIMEOUT:-30}" 8 9 7 <<< "$ROSTER_LOCK_PY")
  exec 7>&-  # else a slow jq keeps the command waiting after this shell was killed
  [ "$ROSTER_LOCK_WHY" != locked ] || return 0
  : "${ROSTER_LOCK_WHY:=could not lock $ROSTER: the lock helper did not run}"
  exec 8<&- 9>&-
  return 1
}

roster_unlock() { # the file goes first (never a folder: that is an older kit's), then the lock
  trap '' TERM INT HUP QUIT  # Ctrl-C goes to rm as well: it must not end before the file is gone
  rm -f "$STATE/roster.lock.d" 2>/dev/null
  exec 8<&- 9>&-
}

roster_first() { # no roster yet: 1.x records that the fleet starts on 1.x, so no update takes it for one from 0.x (#505)
  local root=$ROSTER_LIB/..
  [ ! -e "$STATE/roster.json" ] || return 0
  case $(cat "$root/VERSION" 2>/dev/null) in ''|0.*|v0.*) return 0 ;; esac
  FLEET_STATE=$STATE python3 -B "$root/lib/fleet_update_migration.py" --record-start
}

roster_write() { # jq-args...: one locked rewrite, in a (sub)shell of its own: it ends here. What went wrong is on stdout.
  # Everything started under the lock is short and waited for, and keeps the lock open: if this shell is killed, the
  # lock lasts until its last command is done. TERM, INT, HUP and QUIT wait for the unlock.
  local t stop= why=
  exec 7>&1
  trap 'stop=143' TERM; trap 'stop=130' INT; trap 'stop=129' HUP; trap 'stop=131' QUIT
  if ! roster_lock; then
    [ -z "$stop" ] || { echo "stopped; $ROSTER not written"; exit "$stop"; }
    echo "$ROSTER_LOCK_WHY; not written"; exit 1
  fi
  if [ -n "$stop" ]; then why="stopped; $ROSTER not written"
  elif ! roster_first >&2; then why="could not write $ROSTER for the first time"
  else
    [ -s "$ROSTER" ] || printf '{}\n' > "$ROSTER"
    if ! t=$(mktemp "$STATE/.roster.XXXXXX"); then why="could not update $ROSTER"
    elif ! { jq "$@" "$ROSTER" > "$t" && mv "$t" "$ROSTER"; }; then rm -f "$t"; why="could not update $ROSTER"; fi
  fi
  roster_unlock
  [ -z "$stop" ] || { echo "${why:-stopped just after $ROSTER was written}"; exit "$stop"; }
  [ -z "$why" ] || { echo "$why"; exit 1; }
  exit 0
}

roster_update() { # jq-args... (filter last): rewrite the roster with jq under the lock; dies on failure
  local why
  # A command started with no stdin or stderr gets /dev/null there: else the pipe below takes that number, what we
  # start inherits it, and nobody can tell any more that this command was killed. (3 is only borrowed.)
  true >&2 || exec 2>/dev/null
  { true 3<&0; } 2>/dev/null || exec 0</dev/null
  why=$(roster_write "$@") || die "${why:-could not update $ROSTER}"
}

roster_merge() { # name json-patch: shallow-merge the patch into the row (a null value is kept as null)
  roster_update --arg n "$1" --argjson p "$2" '.[$n] = ((.[$n] // {}) + $p)'
}

# A lane an older kit moved out of tmux and back kept transport "acp" beside its new pane: it listed as dead, and stop
# and wakes went to an ACP host that isn't there. A no-pane launch writes pane null, so a row with both was started in
# a pane since. (An older kit also left both after a failed start in a pane: that row is healed to tmux too.) Nothing is
# written when no row is wrong or under FLEET_TICK_READONLY=1 (a paused fleet's tick sets it), and a failed write never
# fails the command. A paused fleet is repaired too, or stop would fail on such a lane.
roster_heal() {
  [ "${FLEET_TICK_READONLY:-}" != 1 ] || return 0
  local bad='(.value | type) == "object" and .value.transport == "acp" and (.value.pane // "") != ""'
  [ -s "$ROSTER" ] && jq -e "any(to_entries[]; $bad)" "$ROSTER" >/dev/null 2>&1 || return 0
  (roster_update "with_entries(if $bad then .value.transport = \"tmux\" else . end)") >/dev/null 2>&1 || true
}

roster_del() { # name: drop the row
  roster_update --arg n "$1" 'del(.[$n])'
}
