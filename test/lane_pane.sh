# Sourced by tests that open a lane's pane without the launcher (issue #388): the kit knows a lane's pane by its start
# command, `bash <state>/launch/<NAME>.sh`, so a stand-in pane must be started that way too.
lane_cmd() { # state-dir name [command] -> the tmux command for lane NAME's pane (runs `sleep 600` by default)
  mkdir -p "$1/launch"
  printf 'exec sh -c %q\n' "${3:-sleep 600}" > "$1/launch/$2.sh"
  printf 'bash %q\n' "$1/launch/$2.sh"
}
