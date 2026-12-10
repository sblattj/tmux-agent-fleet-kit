# Shared setup of the test_desks_restart_clis*.sh files (issue #172): scratch state, a private tmux server, stub
# CLIs, the older-kit roles copy and the helpers each part uses. Sourced, never run on its own; the parts run side by side.
# Tests for issue #172: fleet desks restart checks ROLE-CURRENT on every CLI, not only claude. For codex, kiro, agy and
# opencode a restarted desk runs on the role text its CLI's role install holds, so the check reads that install (written
# here by the real install/common.sh functions, lanes rules scope so the rules follow the role text) and compares it
# with the kit's roles/<role>.md: current is ok, an install from an older kit is FAIL, no install is FAIL (the relaunch
# went on without its role). On v0.45.0 all three said `ROLE-CURRENT skip` and the restart reported done.
# Private tmux server, temp FLEET_STATE, CLI homes and config dir, stub CLIs. Never touches the live fleet.
# DESKS_RESTART_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "$HERE/.." && pwd -P)
FLEET=${DESKS_RESTART_TEST_FLEET:-$KIT/bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/drctest.XXXXXX")
export FLEET_TMUX_SOCKET=drctest-$$
export FLEET_TMUX_SESSION=drcs
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0  # every stop here ends the stub CLI as a leftover pid after the grace: skip the idle grace (#290)
export FLEET_BG_SESSION=drcbg
export XDG_CONFIG_HOME=$T/config XDG_DATA_HOME=$T/data FLEET_CONFIG_DIR=$T/config/fleet
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_RULES_SCOPE=lanes FC_RUN_ID=drctest-$$
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_ROLES_DIR FLEET_ROLES_FILE
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$XDG_CONFIG_HOME/opencode" "$CODEX_HOME" \
  "$KIRO_HOME/agents" "$FLEET_AGY_HOME/config/agents"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
# keep the private server up: with INBOX as its only pane, the stop would end it and pane ids would start over
tm new-session -d -s keep "sleep 100000"
tm set-option -g default-size 180x50  # room for the opencode stub's 80x24 screen

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
# one stub for every CLI: an idle desk. Like a REPL it takes each submitted line (the wake a restart's outcome line
# types into kiro and agy panes) and shows an empty prompt again, so the next restart's idle check (#179) sees one.
# `codex queue` (the wake a restart's outcome line sends a codex desk, lib/fleet_mesh.py wake) exits 0 at once: as a
# REPL it never returned, and each codex restart sat out fleet_mesh's 15 s _run timeout (#290).
for c in codex kiro-cli agy opencode; do
  printf '#!/usr/bin/env bash\n[ "${1:-}" != queue ] || exit 0\nprintf "> "\nwhile IFS= read -r _; do clear; printf "> "; done\nwhile :; do sleep 1; done\n' > "$T/bin/$c"
  chmod +x "$T/bin/$c"
done
# opencode's idle check (#477) reads its server and its own input box, so its stub draws and serves the real thing
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexec python3 %q "$@"\n' "$FLEET_STATE" "$HERE/stubs/opencode-desk" > "$T/bin/opencode"
export FLEET_CODEX_BIN=$T/bin/codex FLEET_KIRO_BIN=$T/bin/kiro-cli FLEET_AGY_BIN=$T/bin/agy FLEET_OPENCODE_BIN=$T/bin/opencode
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }

# an older kit's roles: inbox's role text differs (in roles/inbox.md and the codex profile that carries it inline)
OLD=$T/oldroles; cp -R "$KIT/roles" "$OLD"
for f in "$OLD/inbox.md" "$OLD/inbox.codex.toml"; do
  sed 's/^# Role: inbox$/# Role: inbox (an older kit)/' "$f" > "$f.new" && mv "$f.new" "$f"
done
install_roles() { # cli rolesdir|none: the real installer function, or no install at all
  rm -rf "${CODEX_HOME:?}"/* "${KIRO_HOME:?}"/agents/* "${FLEET_AGY_HOME:?}"/config/agents/* "$XDG_CONFIG_HOME/opencode/opencode.json" "${FLEET_CONFIG_DIR:?}"
  mkdir -p "$KIRO_HOME/agents" "$FLEET_AGY_HOME/config/agents"
  [ "$2" != none ] || return 0
  ( export FLEET_ROLES_DIR=$2
    . "$KIT/install/common.sh"
    case $1 in
      codex) fc_install_codex_roles ;;
      kiro) fc_install_kiro_roles "$KIRO_HOME/agents" ;;
      agy) fc_install_agy_roles "$FLEET_AGY_HOME/config/agents" ;;
      opencode) fc_install_opencode_roles "$XDG_CONFIG_HOME/opencode/opencode.json" ;;
    esac ) >/dev/null
}
sid_for() { case $1 in kiro) echo sess_11111111-2222-3333-4444-555555555555 ;; *) echo 11111111-2222-3333-4444-555555555555 ;; esac; }
