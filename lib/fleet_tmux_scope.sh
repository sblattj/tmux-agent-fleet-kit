#!/usr/bin/env bash
# lib/fleet_tmux_scope.sh: start the fleet's tmux server outside a systemd service unit (issues #721, #725).
# tmux forks its server from the client that runs new-session, so the server lands in that client's control group. Run
# from inside a .service unit (a systemd-run --user transient unit, a timer's service running fleet tick, desks up or
# restore from a unit), the new server and every lane in it then die when the unit's main process exits: systemd's
# default KillMode=control-group kills what is left in the unit. A transient scope (systemd-run --scope) outlives it.
#
#   fleet_tmux_scope.sh probe            one line, exit 0: empty when no scope is needed (not Linux, not inside a .service,
#                                        or FLEET_TMUX_SCOPE=off), else the systemd-run manager flag (--user, or --system
#                                        outside user@UID.service) once a scope probe worked. Exit 1, the reason on
#                                        stderr, when inside a .service and no scope can be made.
#   fleet_tmux_scope.sh unit             the systemd cgroup path of the caller when a scope is in play (Linux, the switch
#                                        not off), else empty; exit 0. A path ending in .service means inside a unit.
#   fleet_tmux_scope.sh run TMUX ARGV..  exec the tmux command as given, except a new-session when no server answers on
#                                        its socket and probe says a scope is needed: then it runs in its own scope
#                                        (systemd-run MGR --scope --quiet), which outlives the unit. Exit 1 with nothing
#                                        started, and "no systemd scope" in the error, when that scope can't be made.
#
# Callers: tm_exec (lib/fleet_tmux_pane.sh, the tm of bin/fleet, bin/fleet-desks, bin/fleet-desks-restart),
# fleet_mesh.scoped_tmux_argv (lib/fleet_mesh.py, its _tmux_argv, fleet_acp_attach, fleet_acp_handoff) and
# lib/fleet_tmux_socket_move.sh (probe, before it stops the old server).
# env: FLEET_TMUX_SCOPE (auto, the default; off: never, for a unit run with -p KillMode=process or one that outlives
#      the fleet). FLEET_TMUX_SOCKET_MOVE_SCOPE=off (the #721 name) is honored too.
set -u

scope_off() { [ "${FLEET_TMUX_SCOPE:-auto}" = off ] || [ "${FLEET_TMUX_SOCKET_MOVE_SCOPE:-auto}" = off ]; }

unit_cg() { # the systemd cgroup path of this process: cgroup v2 (0::) or the v1 name=systemd line; empty when none
  [ -r /proc/self/cgroup ] || return 0
  sed -n -e 's/^0:://p' -e 's/^[0-9]*:name=systemd://p' /proc/self/cgroup 2>/dev/null | head -1
}

user_bus() { # a kit command run with env -i inside a user unit has no XDG_RUNTIME_DIR, and systemd-run --user can't
  # find the user bus without it: use this user's runtime dir when it is there (the user manager's own value)
  [ "$1" = --user ] && [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] || return 0
  local d; d=/run/user/$(id -u)
  [ -d "$d" ] && [ -O "$d" ] && export XDG_RUNTIME_DIR=$d
  return 0
}

probe() { # -> prints "" or the manager flag; 1 with the reason on stderr
  local cg mgr out
  scope_off && return 0
  cg=$(unit_cg)
  case ${cg##*/} in *.service) ;; *) return 0 ;; esac
  case $cg in */user@*.service/*) mgr=--user ;; *) mgr=--system ;; esac
  user_bus "$mgr"
  local why="the tmux server it starts would die with the unit (KillMode=control-group). Start it from a login shell or ssh session; when this unit outlives the fleet (one run with -p KillMode=process), FLEET_TMUX_SCOPE=off is enough"
  command -v systemd-run >/dev/null 2>&1 || {
    echo "no systemd scope: inside the systemd unit ${cg##*/} but systemd-run is not on PATH, so $why" >&2; return 1; }
  out=$(systemd-run "$mgr" --scope --quiet true 2>&1) || {
    echo "no systemd scope: inside the systemd unit ${cg##*/} and systemd-run $mgr --scope fails ($(printf '%s' "$out" | tr '\n' ' ')), so $why" >&2
    return 1; }
  printf '%s\n' "$mgr"
}

run() { # tmux argv...
  local i=1 sub=-1 mgr a
  # the tmux subcommand: the first word after argv[0] that is no option and no option's value (-c -f -L -S -T take one,
  # also at the end of a group such as -uL)
  while [ "$i" -lt $# ]; do
    a=${*:$((i + 1)):1}
    case $a in
      -*[cfLST]) i=$((i + 2)) ;;
      -*) i=$((i + 1)) ;;
      new-session|new) sub=$i; break ;;
      *) break ;;
    esac
  done
  # not a new-session, or not inside a unit: the command as it was (the common case costs one sed of /proc)
  [ "$sub" -ge 0 ] || exec "$@"
  scope_off && exec "$@"
  case $(unit_cg) in *.service) ;; *) exec "$@" ;; esac
  # a server already answers on this socket: it lives where it lives, and new-session forks nothing new
  "${@:1:$sub}" list-sessions >/dev/null 2>&1 && exec "$@"
  mgr=$(probe) || exit 1
  [ -n "$mgr" ] || exec "$@"
  user_bus "$mgr"
  exec systemd-run "$mgr" --scope --quiet --description "fleet tmux server, started by fleet (issue #725)" "$@"
}

case ${1:-} in
  probe) probe ;;
  unit) scope_off || unit_cg ;;
  run) shift; [ $# -gt 0 ] || { echo "usage: fleet_tmux_scope.sh run TMUX ARGV..." >&2; exit 2; }; run "$@" ;;
  *) echo "usage: fleet_tmux_scope.sh probe | unit | run TMUX ARGV..." >&2; exit 2 ;;
esac
