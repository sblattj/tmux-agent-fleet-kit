# Sourced by the fleet scripts (issue #388): does a lane's recorded pane still belong to it? A pane id alone can name
# another lane's pane after a tmux server restart. The check itself is lib/fleet_pane_owner.py. Needs $STATE; $SOCKET
# is the tmux -L name, empty for the default server.
_PANE_OWNER_PY=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/fleet_pane_owner.py
pane_owner() { FLEET_STATE=$STATE FLEET_TMUX_SOCKET=${SOCKET:-} python3 -ES "$_PANE_OWNER_PY" "$@"; }
lane_pane_state() { # name [pane] [--no-dead] -> own | other | gone | unknown | paneless (unknown too when the check itself fails)
  local s
  s=$(pane_owner state "$@" 2>/dev/null) || s=
  printf '%s\n' "${s:-unknown}"
}
lanes_alive() { # every roster lane whose pane reads alive, from one tmux call (all of them when the check itself fails)
  pane_owner alive 2>/dev/null || jq -r 'to_entries[] | select((.value|type)=="object" and (.value.pane or .value.adopted.paneless == true)) | .key' "$STATE/roster.json" 2>/dev/null || true
}
lane_alive() { # name [pane] [--no-dead] -> 0 when the pane is the lane's, or that can't be told: for reads and refusals
  case $(lane_pane_state "$@") in own|unknown|paneless) return 0 ;; *) return 1 ;; esac  # paneless: #836
}
lane_owns_pane() { # name [pane] [--no-dead] -> 0 only when the pane is the lane's: before closing, typing or splitting
  [ "$(lane_pane_state "$@")" = own ]
}
lane_paneless() { # name -> 0 when NAME is a live pane-less adopted desk (#836): alive, with no pane to close, type into or split
  [ "$(lane_pane_state "$1" "")" = paneless ]
}
