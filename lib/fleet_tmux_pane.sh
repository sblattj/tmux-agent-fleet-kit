# lib/fleet_tmux_pane.sh: open a tmux pane with a bounded retry (sourced by bin/fleet, bin/fleet-desks and
# bin/fleet-desks-restart; issues #190, #225). The caller defines tm (tmux on the fleet's socket) and STATE.
# Python's twin is fleet_mesh.tmux_new_pane: same bound, same backoff, same errors that are never retried.
#
# tm_new_pane new-window|split-window|new-session args... -> sets PANE (tmux's -P output) or TMERR (tmux's error text).
# Returns 0; 2 when the window index was taken (the caller picks another index); 1 on any other failure. Under load the
# machine's pty pool can run dry for a moment and tmux then fails with "fork failed: Device not configured" or "create
# pty failed": any failure is retried with backoff (0.2, 0.5, 1, then 2 s) for FLEET_PANE_RETRY seconds (default 30),
# except the ones a retry can't fix, which return at once: a taken index, a session that already exists, and a target
# tmux can't find. FLEET_PANE_RETRY_BACKOFF_SCALE (default 1; tests set it small) multiplies each step, as in the twin.
# The clock here is whole seconds (bash 3.2 has no EPOCHREALTIME), so the helper gives up only once more than N whole
# seconds have passed: the window is at least N and under N+1 s, never short of it (issue #365: a whole-second deadline
# reached with ">=" left 0 to 1 s for N=1, and a failure that came back after the tick got no retry). 0 never retries.
# Issue #404: while `fleet restart` holds lane starts, no pane is made but its own (checked before every try).
restart_held() { # [--no-token] -> 0 and the reason in HELD while a fleet restart holds lane starts
  HELD=
  [ -e "$STATE/restart-hold.json" ] || return 1
  HELD=$(FLEET_STATE=$STATE python3 "${BASH_SOURCE[0]%/*}/fleet_restart_hold.py" check "$@") && return 1
  [ -n "$HELD" ]
}

tm_new_pane() {
  local ef end delay=0.2 out n=${FLEET_PANE_RETRY:-30}
  PANE= TMERR=
  mkdir -p "$STATE"
  ef=$(mktemp "$STATE/.tmerr.XXXXXX")
  end=$(( $(date +%s) + n ))
  while :; do
    if restart_held; then TMERR=$HELD; rm -f "$ef"; return 1; fi
    if out=$(tm "$@" 2>"$ef"); then PANE=$out; rm -f "$ef"; return 0; fi
    TMERR=$(tr '\n' ' ' < "$ef"); TMERR=${TMERR% }
    case $TMERR in
      *"index "*" in use"*) rm -f "$ef"; return 2 ;;
      *"duplicate session"*|*"can't find"*) rm -f "$ef"; return 1 ;;
    esac
    [ "$n" -gt 0 ] && [ "$(date +%s)" -le "$end" ] || { rm -f "$ef"; return 1; }
    if [ -n "${FLEET_PANE_RETRY_BACKOFF_SCALE:-}" ]; then  # issue #290: same knob as fleet_mesh.tmux_new_pane
      sleep "$(awk -v d="$delay" -v s="$FLEET_PANE_RETRY_BACKOFF_SCALE" 'BEGIN { print d * s }')"
    else
      sleep "$delay"
    fi
    case $delay in 0.2) delay=0.5 ;; 0.5) delay=1 ;; *) delay=2 ;; esac
  done
}
