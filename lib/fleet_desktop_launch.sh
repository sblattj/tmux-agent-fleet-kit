# shellcheck shell=bash
# fleet launch --needs desktop, build row B2a of docs/design/needs-desktop-host-lane.md (issue #935). Sourced by
# bin/fleet; every function reads cmd_launch's globals (ROOT, STATE) and takes the rest as arguments.
#
# Shape: the lane's claude runs in its own tmux server, `tmux -L <desk socket>` (FLEET_DESK_TMUX_SOCKET, default
# fleet-desk), started by a script that Terminal.app runs (`open -a Terminal <script>`), so macOS charges that server
# and the claude in it to Terminal.app, the one app the human grants. The lane's pane in the fleet layout runs
# launch/<name>.sh as usual, but that script is only a client of the desk session (`tmux -L <desk socket> attach -t
# =<name>`): the kit's pane-owner checks still see the lane's own wrapper with a live child, and wakes and captures
# reach the claude through the client. The claude body goes in $STATE/desktop/<name>/lane.sh, outside launch/, so no
# second process matches launch/<name>.sh.
#
# Hands only: --tools Read --strict-mcp-config and an MCP file naming only the fleet server (computer-use is Claude
# Code's built-in server, turned on in /mcp, with no config entry of its own [D1]; whether --strict-mcp-config keeps it
# is spike question S1.2), no --plugin-dir. The settings overlay roles/desktop.need.claude.json adds the action gate
# hook on every tool, with no FLEET_MESH guard and onFailure block, after the role's own hooks. The gate itself,
# lib/fleet_desktop_gate.py, is build row B3: until it lands the hook's command fails (python3 exits 2 on a missing
# file, which blocks the call) and every tool call of a desktop lane is refused, closed by default.
#
# Nothing here reads or changes macOS privacy settings, and nothing here kills a tmux server: desktop_abort ends only
# the lane's own session, by name, on the named desk socket.

desktop_socket() { printf '%s\n' "${FLEET_DESK_TMUX_SOCKET:-fleet-desk}"; }
desktop_dir() { printf '%s\n' "$STATE/desktop/$1"; }  # name

# The tmux server dir both sides use: the fleet's own (a launch from inside a lane on a default-socket fleet has a
# private TMUX_TMPDIR, issue #673, and keeps the server's in FLEET_SERVER_TMUX_TMPDIR). Empty: tmux's default.
desktop_tmux_tmpdir() { printf '%s\n' "${FLEET_SERVER_TMUX_TMPDIR-${TMUX_TMPDIR:-}}"; }
desktop_tmpdir_line() { # the line a generated script uses to point tmux at that dir
  local d; d=$(desktop_tmux_tmpdir)
  if [ -n "$d" ]; then printf 'export TMUX_TMPDIR=%q\n' "$d"; else printf 'unset TMUX_TMPDIR\n'; fi
}
desktop_tmux_bin() { type -P tmux 2>/dev/null || printf 'tmux\n'; }  # absolute: Terminal.app's PATH may not have it

# The lane settings: the role's (stdin, JSON) with the overlay's hooks appended per event, never replacing the role's
# own (a jq + or * would drop the worker guard). __FLEET_ROOT__ in the overlay becomes the kit's absolute path.
desktop_settings_merge() {
  local ov=$ROOT/roles/desktop.need.claude.json
  [ -f "$ov" ] || { echo "desktop overlay missing: $ov" >&2; return 1; }
  jq --slurpfile ov "$ov" --arg root "$ROOT" '
    . as $r | ($ov[0] | walk(if type == "string" then gsub("__FLEET_ROOT__"; $root) else . end) | .hooks // {}) as $oh
    | .hooks = (($r.hooks // {}) as $rh
        | reduce ($oh | keys[]) as $k ($rh; .[$k] = ((.[$k] // []) + $oh[$k])))'
}

# The MCP file: the fleet server only. computer-use is the built-in server (see the header).
desktop_mcp_json() {
  jq -cn --arg m "$ROOT/lib/fleet_mesh.py" '{mcpServers:{fleet:{command:"python3",args:[$m,"serve"]}}}'
}
desktop_claude_flags() { # mcp json -> the hands-only flags, with a leading space
  printf ' --tools Read --strict-mcp-config --mcp-config %q' "$1"
}

# launch/<name>.sh for a desktop lane: the fleet pane's client of the desk session. FLEET_MESH names fleet_mesh.py, so
# lib/fleet_mesh.py has_mesh reads the lane as a mesh lane. attach runs as a child (never exec): the pane-owner checks
# want the wrapper alive with a child. TMUX is cleared for that one command (tmux refuses to nest a client, and on a
# -L fleet the lane's TMUX is a decoy anyway).
desktop_client_script() { # name dir log
  local name=$1 dir=$2 log=$3 sock tbin
  sock=$(desktop_socket); tbin=$(desktop_tmux_bin)
  cat <<EOF
#!/usr/bin/env bash
# written by fleet launch $(date -u +%Y-%m-%dT%H:%M:%SZ): $name (--needs desktop, issue #935). This pane is a client:
# claude runs in session =$name on tmux -L $sock, started by Terminal.app from $(printf '%q' "$(desktop_dir "$name")/terminal.command").
cd $(printf '%q' "$dir") || exit 1
export FLEET_NAME=$name FLEET_STATE=$(printf '%q' "$STATE") FLEET_MESH=$(printf '%q' "$ROOT/lib/fleet_mesh.py")
$(desktop_tmpdir_line)
fl() { printf '%s %s\n' "\$(date -u +%Y-%m-%dT%H:%M:%SZ)" "\$*" >> $(printf '%q' "$log"); }
fl "$name desk client started (tmux -L $sock attach -t =$name)"
env -u TMUX $(printf '%q' "$tbin") -L $sock attach -t =$name
rc=\$?
fl "$name desk client exited rc=\$rc"
exit \$rc
EOF
}

# terminal.command: what Terminal.app runs. It starts the desk server and session (the lane's claude, in lane.sh) and
# then attaches this Terminal window to it, so the human can watch it there too. Every value is baked in: open -a
# passes no arguments and no environment.
desktop_terminal_script() { # name dir lane.sh
  local name=$1 dir=$2 lsh=$3 sock tbin q_t
  sock=$(desktop_socket); tbin=$(desktop_tmux_bin); q_t=$(printf '%q' "$tbin")
  cat <<EOF
#!/bin/bash
# written by fleet launch $(date -u +%Y-%m-%dT%H:%M:%SZ): the desk tmux server for desktop lane $name (issue #935).
# Terminal.app runs this, so tmux -L $sock and the claude in it are charged to Terminal.app's grants.
unset TMUX TMUX_PANE
export FLEET_NAME=$name FLEET_ROLE=worker FLEET_STATE=$(printf '%q' "$STATE") FLEET_MESH=$(printf '%q' "$ROOT/lib/fleet_mesh.py")
$(desktop_tmpdir_line)
$q_t -L $sock new-session -d -s $name -x 200 -y 50 -c $(printf '%q' "$dir") $(printf '%q' "bash $(printf '%q' "$lsh")") \\
  || { echo "fleet: could not start session $name on tmux -L $sock"; sleep 30; exit 1; }
$q_t -L $sock set-option -t =$name status off >/dev/null 2>&1 || true
exec $q_t -L $sock attach -t =$name
EOF
}

# launch.json: the trust level and desktop.apps, read from the goal file once, at launch (the gate, B3, reads only this)
desktop_pin_json() { # name goal-file
  jq -c --arg n "$1" --arg g "$2" --arg at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --arg s "$(desktop_socket)" \
    '{name:$n, goalFile:$g, at:$at, apps:.desktop.apps, trust:(.desktop.trust // 0), socket:$s, session:$n}' "$2"
}

DESKTOP_STARTED=''; DESKTOP_STARTED_PID=''  # set by desktop_arm in cmd_launch's own shell, cleared once the lane is up
desktop_arm() { DESKTOP_STARTED=$1 DESKTOP_STARTED_PID=${BASHPID:-$$}; }
# open -a Terminal terminal.command, then wait (bounded) for the desk session; prints the desk pane's pid
desktop_start() { # name timeout
  local name=$1 t=$2 sock d i=0 pid
  sock=$(desktop_socket); d=$(desktop_dir "$name")
  open -a Terminal "$d/terminal.command" || { echo "open -a Terminal $d/terminal.command failed" >&2; return 1; }
  while [ "$i" -lt $((t * 5)) ]; do
    pid=$(desktop_tmux display-message -p -t "=$name:" '#{pane_pid}' 2>/dev/null || true)
    case $pid in ''|*[!0-9]*) ;; *) printf '%s\n' "$pid"; return 0 ;; esac
    sleep 0.2; i=$((i + 1))
  done
  echo "no session $name on tmux -L $sock ${t}s after open -a Terminal (is Terminal.app allowed to run $d/terminal.command?)" >&2
  return 1
}
desktop_tmux() { # tmux on the desk socket, from the fleet side, in the server's dir
  local d; d=$(desktop_tmux_tmpdir)
  if [ -n "$d" ]; then env -u TMUX TMUX_TMPDIR="$d" tmux -L "$(desktop_socket)" "$@"
  else env -u TMUX -u TMUX_TMPDIR tmux -L "$(desktop_socket)" "$@"; fi
}
# a launch that dies after desktop_start ends the lane's desk session (by name, on the named desk socket), so it does
# not hold the one-desktop-lane check against every later launch. Only in the shell that armed it: a die inside $(...)
# is a check the caller handles (as launch_rollback and desktop_lock_release). lane.sh goes first, so a session that
# Terminal.app starts after the wait gave up finds no script and ends at once.
desktop_abort() {
  [ -n "${DESKTOP_STARTED:-}" ] && [ "${BASHPID:-$$}" = "${DESKTOP_STARTED_PID:-}" ] || return 0
  rm -f "$(desktop_dir "$DESKTOP_STARTED")/lane.sh"
  desktop_tmux kill-session -t "=$DESKTOP_STARTED" 2>/dev/null || true
  printf 'note: ended desk session %s on tmux -L %s (the launch failed)\n' "$DESKTOP_STARTED" "$(desktop_socket)" >&2
  DESKTOP_STARTED=
}
