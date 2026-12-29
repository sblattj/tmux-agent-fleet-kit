#!/usr/bin/env bash
# Issue #591: every lane gets the launcher's FLEET_CONFIG_DIR. Before, a lane's window took it from the tmux server's
# global env (whatever the first launch had), so a second launch with another config dir, or with none, ran its lane on
# the first one's roles.toml, mcp.json and env file. Private tmux server, scratch state, stub CLI. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetcfg.XXXXXX")
export FLEET_TMUX_SOCKET=fleetcfg-$$
export FLEET_TMUX_SESSION=cfgsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=0
export XDG_CONFIG_HOME=$T/xdg  # case 3 resolves the default here, never the host's ~/.config/fleet
mkdir -p "$FLEET_STATE" "$T/cfgA" "$T/cfg B" "$T/xdg/fleet"
printf '%s\n' FLEET_CONFIG_DIR > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
check() { # label want got
  if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want [$2], got [$3])"; FAILS=$((FAILS+1)); fi
}
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
SENV=$FLEET_STATE/stub-claude.env
lane_cfg() { # name [config dir]: launch a lane, print the FLEET_CONFIG_DIR its CLI saw ("<unset>" when none)
  local name=$1 i; rm -f "$SENV"
  if [ $# -ge 2 ]; then FLEET_CONFIG_DIR=$2 "$FLEET" launch --no-proof --cli claude --dir "$T" "$name" prompt "$T/prompt.txt" >/dev/null 2>&1
  else env -u FLEET_CONFIG_DIR "$FLEET" launch --no-proof --cli claude --dir "$T" "$name" prompt "$T/prompt.txt" >/dev/null 2>&1; fi
  for i in $(seq 40); do [ -s "$SENV" ] && break; sleep 0.25; done
  [ -s "$SENV" ] || { echo "<no env dump>"; return; }
  sed -n 's/^FLEET_CONFIG_DIR=//p' "$SENV" | grep . || echo "<unset>"
}

# (1) the first launch starts the tmux server with config dir A in its env; its lane gets A
check "first lane gets the launcher's config dir" "$T/cfgA" "$(lane_cfg LCA "$T/cfgA")"
# (2) a second launch names another dir (with a space): its lane gets that, not the server's A
check "second lane gets its own launcher's config dir, not the tmux server's" "$T/cfg B" "$(lane_cfg LCB "$T/cfg B")"
# (4) a relative dir is made absolute, so the lane (which cds to --dir) finds the same one
check "a relative config dir reaches the lane absolute" "$PWD/rel-cfg" "$(lane_cfg LCD rel-cfg)"
# (3) a launch with no FLEET_CONFIG_DIR: its lane gets the default, not the server's A
check "a launch with no config dir gives its lane the default" "$T/xdg/fleet" "$(lane_cfg LCC)"

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
