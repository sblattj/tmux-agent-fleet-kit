# Shared setup of the test_pane_ownership*.sh files (issue #388): scratch state, a private tmux server, stub CLIs,
# and the helpers each part uses. Sourced, never run on its own; the parts run side by side.
# Issue #388: pane ids start over when the tmux server restarts, so an old roster row can record the pane id a newer
# lane now holds. The kit asked only "does this id exist?", so `fleet stop` and `fleet park` on the old row closed the
# newer lane, a message to it was typed into the newer lane's pane, and it could be neither launched nor reopened.
# Real fleet commands on a private tmux server with stub CLIs, temp state and homes. Each case starts from a fresh
# server generation with two rows on one pane id. PANE_OWNER_TEST_KIT runs another tree (a red run against an older
# commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${PANE_OWNER_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/pown.XXXXXX"); T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
unset TMUX TMUX_PANE CLAUDECODE
. "$HERE/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=pown-$$ FLEET_TMUX_SESSION=pown FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude CLAUDE_CONFIG_DIR=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg FLEET_ROLES_FILE=$T/absent/roles.toml
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_WAKE_SPAWN=0 FLEET_WAKE_QUIET=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1 FLEET_PARK_WAIT=2 FLEET_COMPACT_WAIT=3 FLEET_PARK_CC_GAP=0 FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1 FLEET_NO_DESKS=1
W=$T/work
mkdir -p "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

for c in claude codex opencode kiro agy; do
  printf '#!/usr/bin/env bash\n[ "${1:-}" != --help ] || { echo "--port --agent --model"; exit 0; }\nprintf "\\342\\235\\257 "\nexec sleep 600\n' > "$T/bin/$c"; chmod +x "$T/bin/$c"
done
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_CODEX_BIN=$T/bin/codex FLEET_OPENCODE_BIN=$T/bin/opencode
export FLEET_KIRO_BIN=$T/bin/kiro FLEET_AGY_BIN=$T/bin/agy
# a message's reopen runs $FLEET_BIN; a stub CLI has no session to prove
printf '#!/usr/bin/env bash\nif [ "$1" = reopen ]; then exec "%s" "$@" --no-proof; fi\nexec "%s" "$@"\n' "$FLEET" "$FLEET" > "$T/bin/fleet-np"
chmod +x "$T/bin/fleet-np"; export FLEET_BIN=$T/bin/fleet-np

R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
rset() { local x; x=$(mktemp "$T/r.XXXXXX"); jq --arg n "$1" --argjson p "$2" '.[$n] += $p' "$R" > "$x" && mv "$x" "$R"; }
alive() { tm list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$1 0"; }
ppid_of() { tm list-panes -a -F '#{pane_id} #{pane_pid}' | awk -v p="$1" '$1==p {print $2}'; }
launch() { # name [cli]
  (cd "$W" && "$FLEET" launch --cli "${2:-claude}" --no-proof --dir "$W" "$1" prompt hi) > "$T/launch.out" 2>&1 || { sed 's/^/    /' "$T/launch.out"; return 1; }
  local s; s=$(rget "$1" session_id)
  [ -z "$s" ] || printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"x"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$s.jsonl"
}
server() { # a new tmux server generation: pane ids start over
  if tm has-session -t pown 2>/dev/null; then
    kill_own_tmux "$FLEET_TMUX_SOCKET" || exit 1
    local i; for (( i = 0; i < 100; i++ )); do tm ls >/dev/null 2>&1 || break; sleep 0.05; done
  fi
  tm -f /dev/null new-session -d -s pown -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
}
shared() { # [old-cli] [new-cli]: rows pwold and pwnew on one pane id, the pane being pwnew's
  rm -rf "${FLEET_STATE:?}"; mkdir -p "$FLEET_STATE/inbox"
  server; launch pwold "${1:-claude}"; server; launch pwnew "${2:-claude}"
  P=$(rget pwnew pane); PP=$(ppid_of "$P")
  [ -n "$P" ] && [ "$(rget pwold pane)" = "$P" ] || { echo "FAIL setup: the two rows do not share a pane"; FAILS=$((FAILS+1)); }
}
kept() { # label: the newer lane's pane and its first process are the ones it started with
  t "$1: the newer lane's pane is untouched" test "$(ppid_of "$P")" = "$PP" -a -n "$PP"
}
screen() { tm capture-pane -p -t "$P" 2>/dev/null; }
lsline() { "$FLEET" ls 2>/dev/null | grep "^$1 "; }
tickf() { "$FLEET" tick --json --no-hooks 2>/dev/null | jq -r --arg n "$1" --arg f "$2" '.[]|select(.name==$n)|.[$f]'; }
