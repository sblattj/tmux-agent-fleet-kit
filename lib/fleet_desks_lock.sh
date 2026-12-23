# fleet_desks_lock.sh: the fleet-wide desks layout lock (issue #228), sourced by bin/fleet-desks and
# bin/fleet-desks-restart. One `fleet desks up` (or the stop + desks up step of one `fleet desks restart`) arranges the
# desk windows at a time, so a restart of one desk never stops a pane another desk's layout step is about to swap.
#
# The lock is a symlink $STATE/locks/desks-layout whose target is the holder's pid (ln -s is atomic and carries the
# value). A holder whose pid is gone is stale and is taken over; so is one whose pid a later program has now, as after
# a power cut (#1053). A caller that already holds it (the restart runner)
# exports FLEET_DESKS_LOCK_HOLDER=<its pid> to the desks up it runs, which then does not take it again.
#
# Needs: STATE set before sourcing.

DESKS_LOCK=$STATE/locks/desks-layout

desks_lock_holder() { readlink "$DESKS_LOCK" 2>/dev/null || true; }

lock_made_by() { # pid path -> 0 when pid lives and is no younger than the lock at path: a later program can get the pid
  local e d=0 made n
  kill -0 "$1" 2>/dev/null || return 1
  made=$(stat -c %Y "$2" 2>/dev/null) || made=$(stat -f %m "$2" 2>/dev/null) || return 0
  e=$(LC_ALL=C ps -o etime= -p "$1" 2>/dev/null | tr -d ' ')  # [[DD-]HH:]MM:SS
  case $e in *-*) d=${e%%-*}; e=${e#*-} ;; esac
  case $e in *:*:*) ;; *:*) e=0:$e ;; *) return 0 ;; esac
  case $d$e$made in *[!0-9:]*) return 0 ;; esac  # can't tell: it holds
  n=$((10#$d * 86400 + 10#${e%%:*} * 3600)); e=${e#*:}
  n=$((n + 10#${e%%:*} * 60 + 10#${e##*:}))
  [ $(($(date +%s) - n)) -le $((made + 30)) ]  # 30 s: ps counts whole seconds, and a clock can be set
}

desks_lock_take() { # pid wait-secs -> 0 when taken; 1 when another live holder kept it past wait-secs (prints its pid)
  local me=$1 wait=$2 end op
  end=$(( $(date +%s) + wait ))
  mkdir -p "${DESKS_LOCK%/*}"
  until ln -s "$me" "$DESKS_LOCK" 2>/dev/null; do
    op=$(desks_lock_holder)
    if [ -n "$op" ] && ! lock_made_by "$op" "$DESKS_LOCK"; then
      # stale: its holder is gone. Re-read first so a waiter never removes a lock another waiter just took
      [ "$(desks_lock_holder)" != "$op" ] || rm -f "$DESKS_LOCK"
      continue
    fi
    if [ "$(date +%s)" -ge "$end" ]; then printf '%s' "$op"; return 1; fi
    sleep 0.5
  done
}

desks_lock_drop() { # pid -> removes the lock only when that pid holds it
  [ "$(desks_lock_holder)" != "$1" ] || rm -f "$DESKS_LOCK"
}
