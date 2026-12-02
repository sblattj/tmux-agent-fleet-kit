# fleet_desks_lock.sh: the fleet-wide desks layout lock (issue #228), sourced by bin/fleet-desks and
# bin/fleet-desks-restart. One `fleet desks up` (or the stop + desks up step of one `fleet desks restart`) arranges the
# desk windows at a time, so a restart of one desk never stops a pane another desk's layout step is about to swap.
#
# The lock is a symlink $STATE/locks/desks-layout whose target is the holder's pid (ln -s is atomic and carries the
# value). A holder whose pid is gone is stale and is taken over. A caller that already holds it (the restart runner)
# exports FLEET_DESKS_LOCK_HOLDER=<its pid> to the desks up it runs, which then does not take it again.
#
# Needs: STATE set before sourcing.

DESKS_LOCK=$STATE/locks/desks-layout

desks_lock_holder() { readlink "$DESKS_LOCK" 2>/dev/null || true; }

desks_lock_take() { # pid wait-secs -> 0 when taken; 1 when another live holder kept it past wait-secs (prints its pid)
  local me=$1 wait=$2 end op
  end=$(( $(date +%s) + wait ))
  mkdir -p "${DESKS_LOCK%/*}"
  until ln -s "$me" "$DESKS_LOCK" 2>/dev/null; do
    op=$(desks_lock_holder)
    if [ -n "$op" ] && ! kill -0 "$op" 2>/dev/null; then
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
