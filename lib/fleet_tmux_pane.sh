# lib/fleet_tmux_pane.sh: open a tmux pane with a bounded retry (sourced by bin/fleet, bin/fleet-desks and
# bin/fleet-desks-restart; issues #190, #225). The caller defines tm (tmux on the fleet's socket) and STATE.
# Python's twin is fleet_mesh.tmux_new_pane: same bound, same backoff, same errors that are never retried.
#
# tm_exec tmux ARGV... runs that tmux command; a new-session on Linux goes through lib/fleet_tmux_scope.sh run, which starts
# a new server in its own systemd scope when this runs inside a .service unit, so the server outlives the unit (#725).
# Every tm (bin/fleet, bin/fleet-desks, bin/fleet-desks-restart) calls tmux through it.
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
#
# Issue #790: while `fleet tmux-socket restart` holds lane starts ($STATE/locks/tmux-restart), tm_exec refuses a
# new-session and tm_new_pane refuses every pane (TMERR is the hold's reason, return 1), except in the restart's own
# restore (lib/fleet_tmux_restart_hold.py). No lock dir costs one stat. Issue #1053: the same while the fleet is paused
# ($STATE/pause.json, lib/fleet_pause.py), except in the restore that brings the recorded fleet back.
FLEET_TMUX_SCOPE_SH=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/fleet_tmux_scope.sh
tm_restart_hold() { # prints the hold's reason and returns 0 while held for this process
  local why
  if [ -d "${STATE:-}/locks/tmux-restart" ]; then
    why=$(FLEET_STATE=$STATE python3 "${FLEET_TMUX_SCOPE_SH%/*}/fleet_tmux_restart_hold.py" check) \
      || { printf '%s\n' "${why:-fleet tmux-socket restart in progress}"; return 0; }
  fi
  if [ -e "${STATE:-}/pause.json" ] || [ -L "${STATE:-}/pause.json" ]; then  # issue #1053: fleet pause
    why=$(FLEET_STATE=$STATE python3 "${FLEET_TMUX_SCOPE_SH%/*}/fleet_pause.py" check) \
      || { printf '%s\n' "${why:-the fleet is paused: nothing new starts until fleet resume}"; return 0; }
  fi
  return 1
}
tm_exec() {
  local why
  case " $* " in *" new-session "*)
    if why=$(tm_restart_hold); then echo "$why" >&2; return 1; fi
    [ -r /proc/self/cgroup ] && { "$FLEET_TMUX_SCOPE_SH" run "$@"; return; } ;; esac
  "$@"
}
tm_new_pane() {
  local ef end delay=0.2 out n=${FLEET_PANE_RETRY:-30}
  PANE= TMERR=
  if TMERR=$(tm_restart_hold); then return 1; fi
  TMERR=
  mkdir -p "$STATE"
  ef=$(mktemp "$STATE/.tmerr.XXXXXX")
  end=$(( $(date +%s) + n ))
  while :; do
    if out=$(tm "$@" 2>"$ef"); then PANE=$out; rm -f "$ef"; return 0; fi
    TMERR=$(tr '\n' ' ' < "$ef"); TMERR=${TMERR% }
    case $TMERR in
      *"index "*" in use"*) rm -f "$ef"; return 2 ;;
      *"duplicate session"*|*"can't find"*|*"no systemd scope"*) rm -f "$ef"; return 1 ;;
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
