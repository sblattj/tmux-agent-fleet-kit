#!/usr/bin/env bash
# Exercise the browser supervisor seam through the real fleet command.
set -eu
for key in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$key"; done
unset TMUX
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_LAYOUT_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
FLEET=$ROOT/bin/fleet
pty_count=$(ps -ax -o tty= | awk '$1 != "??" && !seen[$1]++ { n++ } END { print n+0 }')
[ "$pty_count" -le 200 ] || { echo "FAIL browser layout test: $pty_count PTYs are already open"; exit 1; }
T=$(mktemp -d "${TMPDIR:-/tmp}/dlbrowser.XXXXXX")
export FLEET_TMUX_SOCKET=dlbrowser-$$ FLEET_TMUX_SESSION=browser-layout
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude
export FLEET_CLAUDE_BIN=$T/claude-stub FLEET_SIDE_WATCH_SPAWN=0 FLEET_COST_MODE=off
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  local remaining
  remaining=$(run_procs "$T")
  if [ -n "$remaining" ]; then
    printf 'FAIL browser layout test left processes: %s\n' "$remaining" >&2
    rc=1
  fi
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
layout() { "$FLEET" desks layout "$@"; }
browser_layout() { layout "$1" BROWSER-JOBS; }
geo() { tm display-message -p -t "$1" "#{$2}"; }
check() {
  local label=$1; shift
  if "$@"; then echo "PASS $label"; else echo "FAIL $label"; exit 1; fi
}
up() { "$FLEET" desks up --no-proof --dir "$T/work" --only ROUTE,DECIDE,AUTH; }
await_check() {
  local attempt
  for ((attempt=0; attempt<100; attempt++)); do
    if "$@"; then return; fi
    sleep .1
  done
  return 1
}
missing_show() {
  if browser_layout show >"$T/stdout" 2>"$T/stderr"; then return 1; fi
  test ! -s "$T/stdout" &&
    test "$(wc -l < "$T/stderr" | tr -d ' ')" = 1 &&
    grep -Fxq 'FAIL desk layout: BROWSER-JOBS has no live pane' "$T/stderr"
}
add_browser() {
  local role=$1
  local pane
  pane=$(tm new-window -d -P -F '#{pane_id}' -n BROWSER-JOBS "bash $FLEET_STATE/launch/BROWSER-JOBS.sh")
  jq --arg pane "$pane" --arg role "$role" \
    '.["BROWSER-JOBS"] = {name:"BROWSER-JOBS", pane:$pane, role:$role, status:"live"}' \
    "$FLEET_STATE/roster.json" > "$T/roster"
  mv "$T/roster" "$FLEET_STATE/roster.json"
  printf '%s\n' "$pane"
}
pane_layout() { tm list-panes -t "$1" -F '#{pane_id}/#{pane_pid}/#{pane_left}/#{pane_top}/#{pane_width}/#{pane_height}'; }
focus() { geo "=$FLEET_TMUX_SESSION:" pane_id; }

mkdir -p "$T/work" "$FLEET_CLAUDE_HOME" "$FLEET_CONFIG_DIR" "$FLEET_STATE/launch"
printf '#!/bin/sh\nwhile read -r line; do :; done\n' > "$FLEET_CLAUDE_BIN"
chmod +x "$FLEET_CLAUDE_BIN"
printf 'exec sleep 120\n' > "$FLEET_STATE/launch/BROWSER-JOBS.sh"
printf '/bin/sleep 45\n' > "$T/idle.sh"
printf "set -g default-command 'exec /bin/sh %s/idle.sh'\n" "$T" > "$T/tmux.conf"
tm -f "$T/tmux.conf" new-session -d -s "$FLEET_TMUX_SESSION" -n terminal 'sleep 120'
tm set-option -g default-size 170x40
FLEET_DESK_LAYOUT=1 up
decide=$(jq -r '.DECIDE.pane' "$FLEET_STATE/roster.json")
route=$(jq -r '.ROUTE.pane' "$FLEET_STATE/roster.json")
deska=$(geo "$decide" window_id)
tm resize-window -t "$deska" -x 170 -y 40
tm select-window -t "=$FLEET_TMUX_SESSION:$deska"
tm select-pane -t "$decide"
check 'desks up leaves BROWSER-JOBS absent' jq -e 'has("BROWSER-JOBS") | not' "$FLEET_STATE/roster.json"
check 'show with no roster row fails with one line' missing_show
check 'hide with no pane succeeds' browser_layout hide
check 'repeat absent hide succeeds' browser_layout hide

browser=$(add_browser worker)
check 'a same-name worker cannot satisfy show' missing_show
jq '.["BROWSER-JOBS"].role = "browse"' "$FLEET_STATE/roster.json" > "$T/roster"
mv "$T/roster" "$FLEET_STATE/roster.json"
for role in route decide auth inbox outbox browse worker ''; do
  for action in show hide; do
    if FLEET_NAME=some-lane FLEET_ROLE=$role browser_layout "$action" >"$T/stdout" 2>"$T/stderr"; then
      echo "FAIL role ${role:-unset} could $action BROWSER-JOBS"
      exit 1
    fi
    check "role ${role:-unset} refused $action" grep -q '^FAIL role ' "$T/stderr"
  done
done
browser_pid=$(geo "$browser" pane_pid)
layout show AUTH
check 'show reports visible' test "$(browser_layout show)" = 'BROWSER-JOBS: visible'
check 'show keeps the pane and process' test "$(geo "$browser" window_id)/$(geo "$browser" pane_pid)" = "$deska/$browser_pid"
check 'show keeps DECIDE selected' test "$(focus)" = "$decide"
check 'browser is in the left column' test "$(geo "$browser" pane_left)" = "$(geo "$route" pane_left)"
check 'browser is below ROUTE' test "$(geo "$browser" pane_top)" -gt "$(geo "$route" pane_top)"
check 'DECIDE has at least 80 columns' test "$(geo "$decide" pane_width)" -ge 80
check 'DECIDE has at least 18 rows' test "$(geo "$decide" pane_height)" -ge 18
before=$(pane_layout "$deska")
browser_layout show
check 'repeated show preserves pane layout and focus' test "$(pane_layout "$deska")/$(focus)" = "$before/$decide"
check 'hide reports hidden' test "$(browser_layout hide)" = 'BROWSER-JOBS: hidden'
hidden=$(geo "$browser" window_id)
check 'hide preserves the process in its named standalone window' test "$(geo "$browser" window_name)/$(geo "$browser" pane_pid)" = "BROWSER-JOBS/$browser_pid"
check 'hide keeps DECIDE selected' test "$(focus)" = "$decide"
check 'browser has the hidden window to itself' test "$(tm list-panes -t "$hidden" -F '#{pane_id}')" = "$browser"
browser_layout hide
check 'repeated hide keeps the same window and focus' test "$(geo "$browser" window_id)/$(focus)" = "$hidden/$decide"

browser_layout show
layout disable
check 'disable returns browser to its own window' test "$(geo "$browser" window_name)/$(geo "$browser" pane_pid)" = "BROWSER-JOBS/$browser_pid"
FLEET_DESK_LAYOUT=1 up
tm resize-window -t "$deska" -x 170 -y 40
browser_layout show
tm set-option -p -t "$browser" remain-on-exit on
kill -TERM "$browser_pid"
browser_repaired() {
  test "$(geo "$browser" pane_dead)" = 1 &&
    test "$(geo "$browser" window_id)" != "$deska" &&
    test "$(geo "$route" pane_height)" = "$(geo "$decide" pane_height)" &&
    test "$(focus)" = "$decide"
}
check 'watcher closes the gap after a retained browser pane dies' await_check browser_repaired
check 'show with a dead roster pane fails with one line' missing_show
check 'hide with a dead roster pane succeeds' browser_layout hide
tm kill-pane -t "$browser"
check 'show with a stale roster pane fails with one line' missing_show
check 'hide with a stale roster pane succeeds' browser_layout hide

browser=$(add_browser browse)
browser_layout show
kill -TERM "$(geo "$browser" pane_pid)"
browser_removed() {
  ! tm list-panes -a -F '#{pane_id}' | grep -Fxq "$browser" &&
    test "$(geo "$route" pane_height)" = "$(geo "$decide" pane_height)" &&
    test "$(focus)" = "$decide" &&
    [[ "$(geo "=$FLEET_TMUX_SESSION:" @fleet-desk-layout-summary)" != *BROWSER-JOBS* ]]
}
check 'watcher closes the gap after the browser process exits normally' await_check browser_removed
