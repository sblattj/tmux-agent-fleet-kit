# fleet tmux socket resolver (issue #680). Sourced by every bin script; sets SOCKET and exports FLEET_TMUX_SOCKET.
#
# A fleet on tmux's default socket can be reached by accident from a lane: a stripped env (env -i, env -u TMUX
# -u TMUX_TMPDIR) falls back to /tmp/tmux-UID/default. So a new fleet runs on its own socket, `tmux -L fleet`, and its
# lanes carry a decoy TMUX (see the lane script in bin/fleet). The kit's own calls name the socket with -L.
#
# Which socket, in order:
# - FLEET_TMUX_SOCKET=<name> wins (tests, a second fleet); `default` is the default socket on purpose, the same as
#   an old fleet (printed empty, so its lanes get #673's private TMUX_TMPDIR, not a decoy);
# - FLEET_TMUX_SOCKET_LEGACY=1 (exported by a lane of a default-socket fleet): the default socket, no lookup;
# - a live `-L fleet` server that holds the fleet session: fleet;
# - a live default-socket server that holds it: the default socket (an old fleet, kept as is until its server
#   stops; `fleet doctor` and `fleet desks up` say it moves on the next start);
# - both: refused (a move half done), FAIL line, exit 1 from fleet_tmux_socket_resolve's caller;
# - neither (no server yet): fleet, so the next desks up or restore starts there.
# FLEET_TMUX_SOCKET_NAME overrides the name `fleet`. The lookups run tmux with TMUX unset, so a decoy or another
# server's TMUX never decides it.
#
# - the server that rule names holds no pane of this fleet and one other does: that other one (issue #1060).
#
# Also (issue #673): inside a lane of a default-socket fleet TMUX_TMPDIR is the lane's private dir; the kit's own tmux
# calls use the fleet's again. A TMUX_TMPDIR the caller set itself (a test's sandbox) is kept.
if [ -n "${FLEET_LANE_TMUX_TMPDIR:-}" ] && [ "${TMUX_TMPDIR:-}" = "$FLEET_LANE_TMUX_TMPDIR" ]; then
  if [ -n "${FLEET_SERVER_TMUX_TMPDIR:-}" ]; then export TMUX_TMPDIR=$FLEET_SERVER_TMUX_TMPDIR; else unset TMUX_TMPDIR; fi
fi

FLEET_TMUX_SOCKET_LIB=$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd -P)

# fleet_tmux_socket_pick: prints the socket name (empty = the default socket); exit 1 with a FAIL line on stderr when
# both servers hold the session.
fleet_tmux_socket_pick() {
  case ${FLEET_TMUX_SOCKET:-} in
    default) return 0 ;;  # the default socket on purpose: an old fleet, so its lanes keep #673's private TMUX_TMPDIR
    ?*) printf '%s' "$FLEET_TMUX_SOCKET"; return 0 ;;
  esac
  [ "${FLEET_TMUX_SOCKET_LEGACY:-}" != 1 ] || return 0
  local sess=${FLEET_TMUX_SESSION:-fleet} own=${FLEET_TMUX_SOCKET_NAME:-fleet} o=0 d=0
  env -u TMUX tmux -L "$own" has-session -t "=$sess" 2>/dev/null && o=1
  env -u TMUX tmux -L default has-session -t "=$sess" 2>/dev/null && d=1
  if [ "$o" = 1 ] && [ "$d" = 1 ]; then
    printf 'FAIL tmux socket: the fleet session %s is on two servers, tmux -L %s and the default socket (a move half done?). Pick one: FLEET_TMUX_SOCKET=%s for the new one, FLEET_TMUX_SOCKET=default for the old one, or stop the one you do not want (issue #680)\n' \
      "$sess" "$own" "$own" >&2
    return 1
  fi
  [ "$d" = 0 ] || own=
  # issue #1060: a name is weak evidence (the default server can hold a session called `fleet` too, and a fleet started
  # with FLEET_TMUX_SOCKET=<name> is on neither). A server that runs one of this fleet's launch scripts is the fleet's;
  # when the one picked by name runs none, the python twin looks for the server that holds the roster's panes.
  local st=${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet} got
  if [ -s "$st/roster.json" ] &&
    ! env -u TMUX tmux -uL "${own:-default}" list-panes -a -F '#{pane_start_command}' 2>/dev/null | grep -qF "$st/launch/"; then
    got=$(python3 "$FLEET_TMUX_SOCKET_LIB/fleet_tmux_socket.py" pick) || {
      [ $? != 3 ] || return 1  # 3: refused, with its FAIL line. No python: the pick by name, as before
      got=${own:-default}
    }
    [ "$got" = default ] || printf '%s' "$got"
    return 0
  fi
  printf '%s' "$own"
}

fleet_tmux_socket_resolve() { # sets SOCKET, exports FLEET_TMUX_SOCKET (empty = the default socket); 1 on refusal
  SOCKET=$(fleet_tmux_socket_pick) || return 1
  export FLEET_TMUX_SOCKET=$SOCKET
  [ -n "$SOCKET" ] || export FLEET_TMUX_SOCKET_LEGACY=1  # children (python helpers) skip the lookup
}
