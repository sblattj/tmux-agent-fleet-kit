# shellcheck shell=bash
# Sourced by every kit script that picks the state folder. Only the installed kit uses the fleet's real records: the rules
# are in lib/fleet_state_guard.py. bash 3.2 safe.

# fleet_state_guard ROOT PATH: returns 0 when the kit under ROOT may use the state folder PATH. Else it exits 3, after
# the two lines that say how to set a test folder.
fleet_state_guard() { _fleet_state_ask check "$1" "$2" || exit 3; }

# fleet_state_may ROOT PATH: the same answer as a return code, with nothing printed and nothing written.
fleet_state_may() { _fleet_state_ask may "$1" "$2" 2>/dev/null; }

# fleet_state_adopt ROOT PATH DRY: an installer names ROOT as the installed kit. DRY=1 asks and writes nothing.
fleet_state_adopt() {
  local verb=adopt; [ "${3:-0}" = 0 ] || verb=adopt-dry
  _fleet_state_ask "$verb" "$1" "$2" || exit 3
}

# fleet_state_updated ROOT PATH: `fleet update` refreshed ROOT, so it stays installed, next to any other install.
fleet_state_updated() { _fleet_state_ask updated "$1" "$2" || exit 3; }

# fleet_state_home ROOT HOME VERB: may ROOT's installers change this home? VERB home: not a git worktree next to another
# install. VERB uninstall: no work copy at all.
fleet_state_home() { _fleet_state_ask "$3" "$1" "$2" || exit 3; }

# fleet_state_server ROOT NAME: may the kit under ROOT talk to `tmux -L NAME`? 3 and two lines when that is the live
# fleet's server and ROOT is not the installed kit. Only a name that can be the live one costs a Python start.
# NAME default: the caller is about to stop tmux's default server, where an older fleet runs.
fleet_state_server() {
  local dir=${TMUX_TMPDIR:-/tmp}
  [ -d "$dir" ] || dir=/tmp  # what tmux does with a folder that isn't there
  local py=$1/lib/fleet_state_guard.py rc=0 verb=server
  [ "$2" != default ] || verb=old-server
  if [ -z "${FLEET_LIVE_TMUX_SOCKET:-}" ]; then
    case $2 in fleet|default) ;; *) return 0 ;; esac
    dir=$(cd "$dir" 2>/dev/null && pwd -P) || return 0
    case $dir in /tmp|/private/tmp) ;; *) return 0 ;; esac
  fi
  [ -f "$py" ] || return 0
  python3 -I -S -B "$py" "$verb" "$1" "$dir/tmux-$UID/$2" </dev/null || rc=$?
  [ "$rc" != 3 ] || return 3
}

_fleet_state_ask() {
  local real up py=$2/lib/fleet_state_guard.py rc=0
  # A folder under the temp dirs without a marker is never a real one, so it costs no Python start. FLEET_LOGIN_HOME
  # (tests) turns this short cut off. An installer is asked about the home too, so it never takes it.
  case $1 in check|may) up= ;; *) up=ask ;; esac
  if [ -z "$up" ] && [ -z "${FLEET_LOGIN_HOME:-}" ] && [ -d "$3" ] && real=$(cd "$3" 2>/dev/null && pwd -P); then
    case $real in
      /tmp/*|/private/tmp/*|/var/tmp/*|/private/var/tmp/*|/private/var/folders/*)
        up=$real
        while [ -n "$up" ] && [ ! -e "$up/.fleet-install.json" ] && [ ! -L "$up/.fleet-install.json" ]; do up=${up%/*}; done
        [ -n "$up" ] || return 0 ;;
    esac
  fi
  if [ -f "$py" ]; then python3 -I -S -B "$py" "$1" "$2" "$3" </dev/null || rc=$?; else rc=127; fi
  case $rc in
    0) return 0 ;;
    3) return 3 ;;
  esac
  # The check itself did not run. An installed kit goes on; a linked worktree is a work copy, so it stops.
  if [ -f "$2/.git" ] && grep -q '/worktrees/' "$2/.git" 2>/dev/null; then
    printf 'fleet: the check for the real records did not run (exit %s), and this copy of the kit (%s) is a git worktree, so it stops.\n' "$rc" "$2" >&2
    printf 'Give it a test folder under /tmp: export FLEET_STATE=$(mktemp -d /tmp/fleet-state.XXXXXX) FLEET_TMUX_SOCKET=fleet-test\n' >&2
    return 3
  fi
  printf 'fleet: the check for the real records did not run (exit %s); going on with %s\n' "$rc" "$3" >&2
}
