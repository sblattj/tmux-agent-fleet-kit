#!/usr/bin/env bash
# Reproduce changes that land between planning and a live tmux command batch.
set -eu
for key in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$key"; done
unset TMUX
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_LAYOUT_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
. "$(dirname "$0")/reap_run_procs.sh"
pty_count=$(ps -ax -o tty= | awk '$1 != "??" && !seen[$1]++ { n++ } END { print n+0 }')
[ "$pty_count" -le 200 ] || { echo "FAIL layout recovery: $pty_count PTYs are already open"; exit 1; }
T=$(mktemp -d "${TMPDIR:-/tmp}/dlrepair.XXXXXX")
export FLEET_TMUX_SOCKET=dlrepair-$$ FLEET_TMUX_SESSION=fleet-repair FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/config FLEET_SIDE_WATCH_SPAWN=0
export LAYOUT_REAL_TMUX=$(command -v tmux)
export LAYOUT_RACE_STATE=$T
main=$FLEET_TMUX_SESSION
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  local remaining
  remaining=$(run_procs "$T")
  if [ -n "$remaining" ]; then
    printf 'FAIL layout recovery left processes: %s\n' "$remaining" >&2
    rc=1
  fi
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
layout() { "$ROOT/bin/fleet" desks layout "$@"; }
helper() { python3 "$ROOT/lib/fleet_desk_layout.py" "$@"; }
geo() { tm display-message -p -t "$1" "#{$2}"; }
check() {
  local label=$1; shift
  if "$@"; then echo "PASS $label"; else echo "FAIL $label"; exit 1; fi
}
await_check() {
  local i
  for ((i=0; i<65; i++)); do
    if "$@"; then return 0; fi
    sleep .1
  done
  return 1
}
tag() {
  local name=$1 pane=$2 role=$3
  tm set-option -p -t "$pane" @fleet-desk "$role"
  jq --arg name "$name" --arg pane "$pane" --arg role "$role" \
    '.[$name] = {name:$name, pane:$pane, role:$role}' "$FLEET_STATE/roster.json" > "$T/roster"
  mv "$T/roster" "$FLEET_STATE/roster.json"
}
spawn_browser() {
  browser=$(tm new-window -d -n BROWSER-JOBS -P -F '#{pane_id}' "bash $FLEET_STATE/launch/BROWSER-JOBS.sh")
  tag BROWSER-JOBS "$browser" browse
}
shown() { test "$(geo "$1" window_id)" = "$(geo "$decide" window_id)"; }

mkdir -p "$FLEET_STATE/launch" "$FLEET_CONFIG_DIR" "$T/shim"
printf '{}\n' > "$FLEET_STATE/roster.json"
for desk in ROUTE DECIDE AUTH; do printf '/bin/sleep 95\n' > "$FLEET_STATE/launch/$desk.sh"; done
printf 'exec /bin/sleep 95\n' > "$FLEET_STATE/launch/BROWSER-JOBS.sh"
printf '/bin/sleep 30\n' > "$T/idle.sh"
printf "set -g default-command 'exec /bin/sh %s/idle.sh'\n" "$T" > "$T/tmux.conf"
route=$(tm -f "$T/tmux.conf" new-session -d -x 170 -y 40 -s "$main" -n deskA -P -F '#{pane_id}' "bash $FLEET_STATE/launch/ROUTE.sh")
decide=$(tm split-window -d -h -t "$route" -P -F '#{pane_id}' "bash $FLEET_STATE/launch/DECIDE.sh")
auth=$(tm new-window -d -P -F '#{pane_id}' "bash $FLEET_STATE/launch/AUTH.sh")
tag ROUTE "$route" route
tag DECIDE "$decide" decide
tag AUTH "$auth" auth
helper enable
tm select-pane -t "$decide"

slot_races() {
  local window mirror
  window=$(geo "$decide" window_id)
  cat > "$T/shim/tmux" <<'SHIM'
#!/usr/bin/env bash
set -eu
if [ "${3:-}" = source-file ] && [ "${4:-}" = - ]; then
  commands=$(cat)
  if [[ $commands == *"'link-window'"*"'unlink-window'"* ]] && [ ! -e "$LAYOUT_RACE_STATE/taken" ]; then
    "$LAYOUT_REAL_TMUX" -L "$FLEET_TMUX_SOCKET" new-window -d -t "=$FLEET_TMUX_SESSION:0" '/bin/sleep 30'
    touch "$LAYOUT_RACE_STATE/taken"
  fi
  printf '%s\n' "$commands" | "$LAYOUT_REAL_TMUX" "$@"
  exit "$?"
fi
exec "$LAYOUT_REAL_TMUX" "$@"
SHIM
  chmod +x "$T/shim/tmux"
  for mirror in "$@"; do
    rm -f "$T/taken"
    tm move-window -d -s "$main:0" -t "$main:30"
    tm select-window -t "$main:30"
    tm select-pane -t "$decide"
    if [ "$mirror" = linked ]; then
      tm new-session -d -s mirror '/bin/sleep 30'
      tm link-window -d -s "$window" -t mirror:7
      tm select-window -t mirror:7
    fi
    if PATH="$T/shim:$PATH" helper place "$window" 0 >"$T/place" 2>&1; then
      echo "FAIL occupied-index race unexpectedly succeeded"
      exit 1
    fi
    check "$mirror race hit the real tmux index conflict" grep -q 'index in use: 0' "$T/place"
    check "$mirror race retains deskA's fleet link" test "$(geo "$main:30" window_id)" = "$window"
    check "$mirror race retains the main viewer's exact pane" test "$(geo "$main:" pane_id)" = "$decide"
    if [ "$mirror" = linked ]; then
      check 'linked mirror keeps its selected pane during the race' test "$(geo mirror: pane_id)" = "$decide"
      tm unlink-window -t "$main:30"
      helper place "$window" 0
      check 'place relinks missing deskA and puts it at slot zero' test "$(geo "$main:0" window_id)" = "$window"
      check 'recovery preserves the mirror link' test "$(geo mirror:7 window_id)" = "$window"
      tm link-window -d -s "$window" -t "$main:40"
      helper place "$window" 0
      check 'place removes an alias left by a failed unlink' test "$(tm list-windows -t "$main" -F '#{window_id}' | grep -Fxc "$window")" = 1
      tm kill-session -t mirror
      tm select-window -t "$main:0"
    else
      tm kill-window -t "$main:0"
      helper place "$window" 0
    fi
  done
}
broken_decide() {
  layout show AUTH
  layout show BROWSER-JOBS
  tm break-pane -d -s "$decide"
  layout refresh
  check 'refresh reunites ROUTE after DECIDE is broken out' shown "$route"
  check 'refresh also brings shown AUTH back' shown "$auth"
  check 'refresh also brings the browser back' shown "$browser"
}
roster_blip() {
  layout show BROWSER-JOBS
  mv "$FLEET_STATE/roster.json" "$T/saved-roster"
  layout refresh
  mv "$T/saved-roster" "$FLEET_STATE/roster.json"
  layout refresh
  check 'browser remains shown when the roster returns' shown "$browser"
}
deferred_death() {
  tm resize-window -t "$decide" -x 80 -y 40
  check 'browser show is deferred at 80 columns' test "$(layout show BROWSER-JOBS)" = 'BROWSER-JOBS: deferred'
  tm kill-pane -t "$browser"
  spawn_browser
  tm resize-window -t "$decide" -x 170 -y 40
  layout refresh
  if shown "$browser"; then echo 'FAIL a replacement browser inherited the deferred request'; exit 1; fi
  echo 'PASS a replacement browser needs its own show after deferred death'
  tm resize-window -t "$decide" -x 80 -y 40
  check 'replacement show can be deferred independently' test "$(layout show BROWSER-JOBS)" = 'BROWSER-JOBS: deferred'
  tm kill-pane -t "$browser"
  check 'watcher clears a deferred request when the hidden process dies' await_check request_cleared
}
request_cleared() {
  test "$(tm show-options -qv -t "$main" @fleet-desk-layout-request-browser-jobs)" = 0
}

case ${1:-} in
  slot) slot_races none linked; exit ;;
  slot-none) slot_races none; exit ;;
  slot-linked) slot_races linked; exit ;;
esac
spawn_browser
case ${1:-all} in
  broken) broken_decide ;;
  roster) roster_blip ;;
  deferred) deferred_death ;;
  all)
    slot_races none linked
    broken_decide
    roster_blip
    deferred_death ;;
esac
