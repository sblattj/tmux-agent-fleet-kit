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

FLEET_TMUX_SOCKET_LIB=${BASH_SOURCE[0]:-$0}
case $FLEET_TMUX_SOCKET_LIB in */*) FLEET_TMUX_SOCKET_LIB=${FLEET_TMUX_SOCKET_LIB%/*} ;; *) FLEET_TMUX_SOCKET_LIB=. ;; esac
FLEET_TMUX_SOCKET_LIB=$(cd "$FLEET_TMUX_SOCKET_LIB" && pwd -P)
[ ! -f "$FLEET_TMUX_SOCKET_LIB/fleet_state_guard.sh" ] || . "$FLEET_TMUX_SOCKET_LIB/fleet_state_guard.sh"

# fleet_tmux_socket_pick: prints the socket name (empty = the default socket); exit 1 with a FAIL line on stderr when
# both servers hold the session.
fleet_tmux_socket_pick() {
  # only the installed kit talks to the live fleet's server; asked before the first tmux call
  if [ "${FLEET_TMUX_SOCKET:-}" != default ] && [ "${FLEET_TMUX_SOCKET_LEGACY:-}" != 1 ] && type fleet_state_server >/dev/null 2>&1; then
    if [ "${socket_later:-0}" = 1 ]; then  # nothing is refused yet, so nothing is said
      fleet_state_server "${FLEET_TMUX_SOCKET_LIB%/lib}" "${FLEET_TMUX_SOCKET:-${FLEET_TMUX_SOCKET_NAME:-fleet}}" 2>/dev/null || return 3
    else
      fleet_state_server "${FLEET_TMUX_SOCKET_LIB%/lib}" "${FLEET_TMUX_SOCKET:-${FLEET_TMUX_SOCKET_NAME:-fleet}}" || return 3
    fi
  fi
  case ${FLEET_TMUX_SOCKET:-} in
    default) return 0 ;;  # the default socket on purpose: an old fleet, so its lanes keep #673's private TMUX_TMPDIR
    ?*) printf '%s' "$FLEET_TMUX_SOCKET"; return 0 ;;
  esac
  [ "${FLEET_TMUX_SOCKET_LEGACY:-}" != 1 ] || return 0
  local sess=${FLEET_TMUX_SESSION:-fleet} own=${FLEET_TMUX_SOCKET_NAME:-fleet} o=0 d=0 op= dp=
  # one call per server: is the session there, and every pane's id and start command (for #1060 below)
  op=$(env -u TMUX tmux -u -L "$own" has-session -t "=$sess" ';' list-panes -a -F '#{pane_id} #{pane_start_command}' 2>/dev/null) && o=1
  dp=$(env -u TMUX tmux -u -L default has-session -t "=$sess" ';' list-panes -a -F '#{pane_id} #{pane_start_command}' 2>/dev/null) && d=1
  if [ "$o" = 1 ] && [ "$d" = 1 ]; then
    printf 'FAIL tmux socket: the fleet session %s is on two servers, tmux -L %s and the default socket (a move half done?). Pick one: FLEET_TMUX_SOCKET=%s for the new one, FLEET_TMUX_SOCKET=default for the old one, or stop the one you do not want (issue #680)\n' \
      "$sess" "$own" "$own" >&2
    return 1
  fi
  [ "$d" = 0 ] || { own=; op=$dp; }
  # issue #1060: a name is weak evidence (the default server can hold a session called `fleet` too, and a fleet started
  # with FLEET_TMUX_SOCKET=<name> is on neither). A server that runs one of this fleet's launch scripts in
  # a pane the roster records is the fleet's; when the one picked by name runs none, the python twin looks for the server
  # that holds the roster's panes.
  local st=${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet} got rc=0
  st=${st%/}
  if [ -s "$st/roster.json" ] && ! fleet_tmux_socket_holds "$st" "$op"; then
    got=$(python3 "$FLEET_TMUX_SOCKET_LIB/fleet_tmux_socket.py" pick 2>/dev/null) || rc=$?
    got=${got##*$'\n'}  # a python that prints a line of its own at start
    # 3 and a FAIL line: refused. Python missing, broken or too old: the pick by name, as before, and the command says so
    case $rc$got in 3FAIL*) printf '%s\n' "$got" >&2; return 1 ;; esac
    [ "$rc" = 0 ] && [ -n "$got" ] || got=${own:-default}
    [ "$got" = default ] || printf '%s' "$got"
    return 0
  fi
  printf '%s' "$own"
}

fleet_tmux_socket_holds() { # STATE PANES: does a pane run STATE's launch script of a lane, with its id in the roster?
  local LC_ALL=C ln id name ros row pre real= miss=0  # C: bash 3.2 cuts a long string much faster by bytes
  case $2 in
    *"$1/launch/"*) ;;
    *) real=$(cd "$1" 2>/dev/null && pwd -P) || return 1  # the lanes may have been started with the other spelling
       case $2 in *"$real/launch/"*) ;; *) return 1 ;; esac ;;
  esac
  ros=$(<"$1/roster.json")
  while IFS= read -r ln; do
    case $ln in *"${real:-$1}/launch/"*) ;; *) continue ;; esac
    id=${ln%% *} name=${ln#*"${real:-$1}/launch/"}
    name=${name%%.sh*}
    # that lane's own row, up to its first closing brace; one this can't read costs only the python look
    case $ros in *"\"$name\": {"*) ;; *) continue ;; esac
    # bash 3.2 is slow at each look into a long roster: after three that are not it, python looks at them all at once
    miss=$((miss + 1)); [ "$miss" -le 3 ] || return 1
    pre=${ros%%"\"$name\": {"*}  # not ${ros#*...}: bash 3.2 takes seconds for that on a long roster
    row=${ros:$((${#pre} + ${#name} + 5))}
    row=${row%%\}*}
    case $row in *'"status": "parked"'* | *'"status": "done"'*) continue ;; esac
    case $row in *"\"pane\": \"$id\""* | *"\"pane\":\"$id\""*) return 0 ;; esac
  done <<< "$2"
  return 1
}

# socket_later=1 (bin/fleet): the command itself uses no tmux and hands over to a helper that asks before it does, so a
# copy that is not installed gets 3 and an empty SOCKET here instead of the end of the command.
fleet_tmux_socket_resolve() { # sets SOCKET, exports FLEET_TMUX_SOCKET (empty = the default socket); 1 on refusal
  local rc=0
  SOCKET=$(fleet_tmux_socket_pick) || rc=$?
  if [ "$rc" = 3 ] && [ "${socket_later:-0}" = 1 ]; then SOCKET=; return 3; fi
  [ "$rc" != 3 ] || exit 3  # not the installed kit: it stops here, whatever the command would do without a server
  [ "$rc" = 0 ] || return 1
  export FLEET_TMUX_SOCKET=$SOCKET
  [ -n "$SOCKET" ] || export FLEET_TMUX_SOCKET_LEGACY=1  # children (python helpers) skip the lookup
}
