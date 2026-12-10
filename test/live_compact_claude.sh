#!/usr/bin/env bash
# Q844 live check (not part of the suite: it starts a real Claude Code session on the subscription).
# Launches one claude lane the kit's way from this checkout (fleet launch, real claude, tiny prompt) on its own tmux
# socket and temp FLEET_STATE, then prints:
#   1. what the launch script exported (CLAUDE_CODE_AUTO_COMPACT_WINDOW line of the lane's .sh)
#   2. the CLAUDE_CODE_AUTO_COMPACT_WINDOW the running claude process actually has (ps eww of its pid)
#   3. Claude's own /autocompact view (it says the env var is set and takes precedence, with the window)
# Usage: test/live_compact_claude.sh [THRESHOLD]   (no arg: no roles.toml, so the kit default 200000)
# The work dir is the repo's main checkout (already trusted, so no trust dialog; the lane only answers "ready").
# Cleanup: a trap kills only this script's own tmux server (-L) and removes only its own temp dir.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
WORK=${Q844_LIVE_WORKDIR:-$HOME/code/tmux-agent-fleet-kit}
SOCK=q844live-$$
L=$(mktemp -d "${TMPDIR:-/tmp}/q844live.XXXXXX")
cleanup() {
  tmux -L "$SOCK" kill-server >/dev/null 2>&1 || true
  rm -rf "${L:?}"
}
trap cleanup EXIT
unset TMUX FLEET_NAME FLEET_ROLE FLEET_GOAL_FILE CLAUDE_CODE_AUTO_COMPACT_WINDOW
export FLEET_TMUX_SOCKET=$SOCK FLEET_TMUX_SESSION=$SOCK FLEET_STATE=$L/state FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$L/config FLEET_ROLES_FILE=$L/config/roles.toml
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR"
if [ -n "${1:-}" ]; then printf '[compact.claude]\nthreshold = %s\n' "$1" > "$FLEET_ROLES_FILE"; fi
echo "roles get compact threshold --cli claude: $("$FLEET" roles get compact threshold --cli claude --source | tr '\t' ' ')"
printf '%s\n' 'Reply with just the word ready.' > "$L/prompt.txt"
echo "launching Q844LIVE (claude, sonnet) in $WORK on tmux -L $SOCK"
timeout 180 "$FLEET" launch --cli claude --model sonnet --dir "$WORK" Q844LIVE prompt "$L/prompt.txt" 2>&1 | tail -5
echo "1. launch script export:"
grep -ho 'CLAUDE_CODE_AUTO_COMPACT_WINDOW=[0-9]*' "$FLEET_STATE"/launch/Q844LIVE*.sh 2>/dev/null | sort -u | sed 's/^/   /'
pane_pid=$(tmux -L "$SOCK" list-panes -a -F '#{pane_pid}' 2>/dev/null | head -1)
desc() { local c; for c in $(pgrep -P "$1" 2>/dev/null); do echo "$c"; desc "$c"; done; }
cpid=
for _ in $(seq 40); do  # bounded: up to 20 s for the claude process under the pane
  for p in $(desc "$pane_pid"); do
    case $(ps -o comm= -p "$p" 2>/dev/null) in *claude*|*/versions/*) cpid=$p; break ;; esac
  done
  [ -n "$cpid" ] && break; sleep 0.5
done
echo "2. claude process ($(ps -o comm= -p "${cpid:-0}" 2>/dev/null || echo none), pid ${cpid:-none}) env:"
got=$(ps eww -p "${cpid:-0}" 2>/dev/null | tr ' ' '\n' | grep '^CLAUDE_CODE_AUTO_COMPACT_WINDOW=')
echo "   ${got:-NOT FOUND}"
echo "3. Claude's /autocompact view:"
for _ in $(seq 60); do  # bounded: up to 60 s for the first turn to finish (the prompt line is back)
  tmux -L "$SOCK" capture-pane -p -t "$SOCK" 2>/dev/null | grep -q '⏺ ready' && break; sleep 1
done
tmux -L "$SOCK" send-keys -t "$SOCK" -l '/autocompact'; sleep 1; tmux -L "$SOCK" send-keys -t "$SOCK" Enter
for _ in $(seq 20); do
  tmux -L "$SOCK" capture-pane -p -t "$SOCK" 2>/dev/null | grep -qi 'auto-compact' && break; sleep 0.5
done
tmux -L "$SOCK" capture-pane -p -t "$SOCK" 2>/dev/null | grep -i -A3 'compact\|precedence\|tokens' | head -25 | sed 's/^/   /'
tmux -L "$SOCK" send-keys -t "$SOCK" Escape
