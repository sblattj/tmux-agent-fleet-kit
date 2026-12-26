#!/usr/bin/env bash
# Q844 live check (not part of the suite: it starts a real Claude Code session on the subscription).
# Launches one claude lane the kit's way from this checkout (fleet launch, real claude, tiny prompt) on its own tmux
# socket and temp FLEET_STATE, then prints:
#   1. what the launch script exported (CLAUDE_CODE_AUTO_COMPACT_WINDOW line of the lane's .sh)
#   2. the CLAUDE_CODE_AUTO_COMPACT_WINDOW the running claude process actually has (ps eww of its pid)
#   3. Claude's own /autocompact view (it says the env var is set and takes precedence, with the window)
# Usage: test/live_compact_claude.sh [THRESHOLD]   (no arg: no roles.toml, so the kit default 200000, #1099)
# The export is THRESHOLD + 33000 (233000 with no arg): Claude compacts 33000 under the window it reads (issue #603).
# The work dir is the repo's main checkout (already trusted, so no trust dialog; the lane only answers "ready").
# Cleanup: a trap kills only this script's own tmux server (-L) and removes only its own temp dir.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
WORK=${Q844_LIVE_WORKDIR:-$HOME/code/tmux-agent-fleet-kit}
SOCK=q844live-$$
L=$(mktemp -d "${TMPDIR:-/tmp}/q844live.XXXXXX")
FAILED=0
cleanup() {
  tmux -L "$SOCK" kill-server >/dev/null 2>&1 || true
  if [ "$FAILED" = 1 ]; then echo "kept $L for a look (fleet.log, launch script)"; else rm -rf "${L:?}"; fi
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
out=$(timeout 180 "$FLEET" launch --cli claude --model sonnet --dir "$WORK" Q844LIVE prompt "$L/prompt.txt" 2>&1)
printf '%s\n' "$out" | tail -5
# the lane has its own window; the session's first window is a plain shell, so always target the lane's pane id
PANE=$(printf '%s\n' "$out" | sed -n 's/.* pane=\(%[0-9]*\).*/\1/p' | tail -1)
[ -n "$PANE" ] || PANE=$(tmux -L "$SOCK" list-panes -a -F '#{window_name} #{pane_id}' 2>/dev/null | awk '$1=="Q844LIVE"{print $2; exit}')
echo "lane pane: ${PANE:-none}"
fail() {
  FAILED=1; echo "FAIL: $*"
  echo "--- lane pane scrollback:"; tmux -L "$SOCK" capture-pane -p -S -60 -t "$PANE" 2>/dev/null | sed 's/^/   /'
  echo "--- fleet.log:"; tail -20 "$FLEET_STATE"/log/fleet.log 2>/dev/null | sed 's/^/   /'
  exit 1
}
[ -n "$PANE" ] || fail "no lane pane"
echo "1. launch script export:"
grep -ho 'CLAUDE_CODE_AUTO_COMPACT_WINDOW=[0-9]*' "$FLEET_STATE"/launch/Q844LIVE*.sh 2>/dev/null | sort -u | sed 's/^/   /'
pane_pid=$(tmux -L "$SOCK" display-message -p -t "$PANE" '#{pane_pid}' 2>/dev/null)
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
[ -n "$got" ] || fail "no CLAUDE_CODE_AUTO_COMPACT_WINDOW in a claude process under the lane pane"
echo "3. Claude's /autocompact view:"
for _ in $(seq 60); do  # bounded: up to 60 s for the first turn to finish (the prompt line is back)
  tmux -L "$SOCK" capture-pane -p -t "$PANE" 2>/dev/null | grep -q '⏺ ready' && break; sleep 1
done
tmux -L "$SOCK" send-keys -t "$PANE" -l '/autocompact'; sleep 1; tmux -L "$SOCK" send-keys -t "$PANE" Enter
for _ in $(seq 20); do
  tmux -L "$SOCK" capture-pane -p -t "$PANE" 2>/dev/null | grep -qi 'auto-compact' && break; sleep 0.5
done
tmux -L "$SOCK" capture-pane -p -t "$PANE" 2>/dev/null | grep -i -A3 'compact\|precedence\|tokens' | head -25 | sed 's/^/   /'
tmux -L "$SOCK" send-keys -t "$PANE" Escape
