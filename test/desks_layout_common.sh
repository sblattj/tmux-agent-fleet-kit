# Shared setup of the test_desks_layout*.sh files: scratch dir, private tmux server, stub claude, the
# helpers every part uses and the tmux shim the crash controls use. Sourced, never run on its own; the
# parts run side by side.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_LAYOUT_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
FLEET=$ROOT/bin/fleet
pty_count=$(ps -ax -o tty= | awk '$1 != "??" && !seen[$1]++ { n++ } END { print n+0 }')
[ "$pty_count" -le 200 ] || { echo "FAIL layout test: $pty_count PTYs are already open"; exit 1; }
T=$(mktemp -d "${TMPDIR:-/tmp}/dltest.XXXXXX")
export FLEET_TMUX_SOCKET=dltest-$$
export FLEET_TMUX_SESSION=dls
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_LIVE_GLOB=$T/live/*.jsonl
export FLEET_COST_MODE=off
unset TMUX
W=$T/work
mkdir -p "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  [ -z "${paused_watcher:-}" ] || kill -CONT "$paused_watcher" 2>/dev/null || true
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"
  local remaining
  remaining=$(run_procs "$T")
  if [ -n "$remaining" ]; then
    printf 'FAIL layout test left processes: %s\n' "$remaining" >&2
    rc=1
  fi
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
# #913: a TERM, HUP or INT ends the run through cleanup, with the signal's exit status
trap 'exit 143' TERM; trap 'exit 129' HUP; trap 'exit 130' INT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }


export FLEET_STATE=$T/state
mkdir -p "$FLEET_STATE" "$T/config"
printf 'while read -r _; do :; done\n' > "$T/idle.sh"  # an idle shell: desks up keeps a `home` that runs something (#1075)
printf "set -g default-command 'exec /bin/sh %s/idle.sh'\nset -s exit-empty off\n" "$T" > "$T/tmux.conf"
tm -f "$T/tmux.conf" start-server || exit 1
cat > "$T/bin/claude" <<'STUB'
#!/usr/bin/env bash
printf '> '
while read -r line; do printf 'received %s\n' "$line"; done
STUB
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
up() { "$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE,AUTH,INBOX,OUTBOX; }
layout() { "$FLEET" desks layout "$@"; }
pane() { jq -r --arg n "$1" '.[$n].pane' "$FLEET_STATE/roster.json"; }
geo() { tm display-message -p -t "$(pane "$1")" "#{$2}"; }
visible() { test "$(geo "$1" window_id)" = "$(geo DECIDE window_id)"; }
hidden() { test "$(geo "$1" pane_dead)" = 0 && ! visible "$1"; }
focus() { tm display-message -p -t "=$FLEET_TMUX_SESSION:" '#{pane_id}'; }
await_geometry() {
  local n
  for ((n=0; n<100; n++)); do
    "$@" && return
    sleep .1
  done
  return 1
}
all_hidden() { hidden AUTH && hidden INBOX && hidden OUTBOX; }
summary() { tm display-message -p -t "$(pane DECIDE)" '#{@fleet-desk-layout-summary}'; }
all_visible() { visible AUTH && visible INBOX && visible OUTBOX; }


# Stop just the request process after tmux accepted the batch; the server must
# finish the move and focus without its caller doing any later repair.
mkdir -p "$T/shim"
export LAYOUT_REAL_TMUX=$(command -v tmux)
export LAYOUT_SHIM_STATE=$T
cat > "$T/shim/tmux" <<'SHIM'
#!/usr/bin/env bash
if [ "${3:-}" = set-option ] && [ "${4:-}" = -t ] && [ "${6:-}" = status-right ] &&
   [ "${LAYOUT_SHIM_MODE:-}" = install-crash ]; then
  "$LAYOUT_REAL_TMUX" "$@" || exit
  kill -KILL "$PPID"
  exit 0
fi
if [ "${LAYOUT_SHIM_MODE:-}" = disable-crash ] &&
   { { [ "${3:-}" = set-environment ] && [ "${5:-}" = FLEET_DESK_LAYOUT ]; } ||
     { [ "${3:-}" = set-option ] && [ "${4:-}" = -u ] && [ "${7:-}" = @fleet-desk-layout ]; }; }; then
  "$LAYOUT_REAL_TMUX" "$@" || exit
  kill -KILL "$PPID"
  exit 0
fi
if { [ "${3:-}" = source-file ] && [ "${4:-}" = - ]; } ||
   { [ "${3:-}" = if-shell ] && [ "${5:-}" = 1 ]; }; then
  case ${LAYOUT_SHIM_MODE:-} in
    crash)
      "$LAYOUT_REAL_TMUX" "$@" || exit
      kill -KILL "$PPID"
      exit 0 ;;
    place-conflict)
      commands=$(cat)
      case "$commands" in
        *"'swap-window'"*|*"'move-window'"*|*"'unlink-window'"*)
          printf 'retry\n'
          exit 0 ;;
      esac
      printf '%s\n' "$commands" | "$LAYOUT_REAL_TMUX" "$@"
      exit $? ;;
    join-failure)
      sed "s/\('join-pane'[^;]*'-s' \)'%[0-9][0-9]*'/\1'%99999'/" | "$LAYOUT_REAL_TMUX" "$@"
      exit $? ;;
    focus)
      : > "$LAYOUT_SHIM_STATE/batch-ready"
      for ((n=0; n<100; n++)); do
        [ ! -f "$LAYOUT_SHIM_STATE/batch-go" ] || break
        sleep .05
      done ;;
  esac
fi
exec "$LAYOUT_REAL_TMUX" "$@"
SHIM
chmod +x "$T/shim/tmux"
