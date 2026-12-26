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
. "${BASH_SOURCE[0]%/*}/fleet_stale_lock.sh"

desks_lock_holder() { readlink "$DESKS_LOCK" 2>/dev/null || true; }

# The holder also leaves "pid boot-id" in $DESKS_LOCK.boot. A note for this pid from another boot means the pid is a later
# program's. No note for this pid (an older kit's lock, or one just taken) means it holds. No clock is read: it can be set.
desks_boot() { # this boot of the computer, or nothing
  cat /proc/sys/kernel/random/boot_id 2>/dev/null || sysctl -n kern.bootsessionuuid 2>/dev/null || true
}

desks_lock_live() { # pid -> 0 when that pid, which the lock names, still holds it
  local pid= boot= now
  kill -0 "$1" 2>/dev/null || return 1
  read -r pid boot 2>/dev/null < "$DESKS_LOCK.boot" || true
  [ "$pid" = "$1" ] && [ -n "$boot" ] || return 0
  now=$(desks_boot)
  [ -z "$now" ] || [ "$now" = "$boot" ]
}

desks_lock_clear() ( # pid, judged gone -> removes its lock, unless another waiter did and took it
  stale_lock_alone 9 || exit 1
  [ "$(desks_lock_holder)" = "$1" ] && ! desks_lock_live "$1" || exit 0
  rm -f "$DESKS_LOCK" "$DESKS_LOCK.boot"  # the note too: it would call a new holder with this number stale
) 9>> "${DESKS_LOCK%/*}/.take.desks-layout"

desks_lock_take() { # pid wait-secs -> 0 when taken; 1 when another live holder kept it past wait-secs (prints its pid)
  local me=$1 wait=$2 end op
  end=$(( $(date +%s) + wait ))
  mkdir -p "${DESKS_LOCK%/*}"
  until ln -s "$me" "$DESKS_LOCK" 2>/dev/null; do
    op=$(desks_lock_holder)
    if [ -n "$op" ] && ! desks_lock_live "$op" && desks_lock_clear "$op"; then continue; fi
    if [ "$(date +%s)" -ge "$end" ]; then printf '%s' "$op"; return 1; fi
    sleep 0.5
  done
  { printf '%s %s\n' "$me" "$(desks_boot)" > "$DESKS_LOCK.boot"; } 2>/dev/null || true
}

desks_lock_drop() { # pid -> removes the lock only when that pid holds it
  [ "$(desks_lock_holder)" != "$1" ] || rm -f "$DESKS_LOCK.boot" "$DESKS_LOCK"
}
