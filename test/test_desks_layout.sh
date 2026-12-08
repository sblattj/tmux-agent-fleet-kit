#!/usr/bin/env bash
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_LAYOUT_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
FLEET=$ROOT/bin/fleet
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
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

export FLEET_STATE=$T/state
mkdir -p "$FLEET_STATE" "$T/config"
cat > "$T/bin/claude" <<'STUB'
#!/usr/bin/env bash
printf 'layout-test> '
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

up || exit 1
t "default: AUTH still shares deskA" visible AUTH
if layout show AUTH; then echo "FAIL default accepted layout command"; exit 1; fi
t "default: INBOX outside deskA" hidden INBOX
t "default: OUTBOX outside deskA" hidden OUTBOX
t "default: INBOX launch brief still mentions FYIs" grep -q FYI "$FLEET_STATE/launch/INBOX.txt"

tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
FLEET_DESK_LAYOUT=1 up || exit 1
t "enabled: optional desks start hidden and live" all_hidden
t "ROUTE left of DECIDE" test "$(geo ROUTE pane_left)" -lt "$(geo DECIDE pane_left)"
t "status is one line at bottom" test "$(tm show-options -v -t "$FLEET_TMUX_SESSION" status) $(tm show-options -v -t "$FLEET_TMUX_SESSION" status-position)" = 'on bottom'
t "status starts with optional desks hidden" test "$(summary)" = " Optional desks hidden "
t "DECIDE width at least 80" test "$(geo DECIDE pane_width)" -ge 80

tm select-window -t "$(pane DECIDE)"
tm select-pane -t "$(pane DECIDE)"
tm send-keys -t "$(pane DECIDE)" -l continued
for desk in AUTH INBOX OUTBOX; do layout show "$desk" || exit 1; done
t "show: all optional desks share deskA" all_visible
t "status displays shown popups" test "$(summary)" = " Shown: AUTH, INBOX, OUTBOX "
t "AUTH sits above ROUTE" test "$(geo AUTH pane_top)" -lt "$(geo ROUTE pane_top)"
t "AUTH uses less than half the height" test "$((2 * $(geo AUTH pane_height)))" -lt "$(geo DECIDE window_height)"
t "INBOX sits above DECIDE" test "$(geo INBOX pane_top)" -lt "$(geo DECIDE pane_top)"
t "OUTBOX sits below DECIDE" test "$(geo OUTBOX pane_top)" -gt "$(geo DECIDE pane_top)"
t "right popups align with DECIDE" test "$(geo INBOX pane_left) $(geo OUTBOX pane_left)" = "$(geo DECIDE pane_left) $(geo DECIDE pane_left)"
t "DECIDE height at least 18 with all popups" test "$(geo DECIDE pane_height)" -ge 18
t "show preserves focus" test "$(focus)" = "$(pane DECIDE)"
auth_pid=$(geo AUTH pane_pid)
layout hide AUTH || exit 1
t "hide preserves AUTH process" test "$(geo AUTH pane_pid)" = "$auth_pid"
t "hide removes AUTH from deskA" hidden AUTH
t "hide preserves focus" test "$(focus)" = "$(pane DECIDE)"
layout show AUTH || exit 1

tm resize-window -t "$(pane DECIDE)" -x 74 -y 16
small_geometry() {
  all_hidden && test "$(geo DECIDE pane_width)" = 74 &&
    test "$(summary)" = " Waiting: AUTH, INBOX, OUTBOX "
}
t "resize hook automatically defers popups" await_geometry small_geometry
t "small: DECIDE gets available width" test "$(geo DECIDE pane_width)" = 74
t "small: DECIDE retains focus" test "$(focus)" = "$(pane DECIDE)"
t "small: show reports deferred" test "$(layout show OUTBOX)" = "OUTBOX: deferred"
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
grown_geometry() {
  all_visible && test "$(geo INBOX pane_top)" -lt "$(geo DECIDE pane_top)" &&
    test "$(geo OUTBOX pane_top)" -gt "$(geo DECIDE pane_top)"
}
t "growth automatically restores requested popups" await_geometry grown_geometry
t "growth retains focus" test "$(focus)" = "$(pane DECIDE)"
tm send-keys -t "$(pane DECIDE)" Enter
received() { tm capture-pane -p -t "$(pane DECIDE)" | grep -qx 'received continued'; }
t "show, hide and resize preserved the pending input" await_geometry received

up || exit 1
t "desk setup rerun keeps requested visibility" all_visible
t "rerun keeps original AUTH process" test "$(geo AUTH pane_pid)" = "$auth_pid"
t "rerun keeps focus" test "$(focus)" = "$(pane DECIDE)"

tm select-pane -t "$(pane OUTBOX)"
tm send-keys -t "$(pane OUTBOX)" -l still-editing
layout hide OUTBOX || exit 1
t "hiding focused OUTBOX moves it out of deskA" hidden OUTBOX
t "focus follows the moved pane" test "$(focus)" = "$(pane OUTBOX)"
layout show OUTBOX || exit 1
t "show returns focused OUTBOX to deskA" visible OUTBOX
t "show keeps OUTBOX focused" test "$(focus)" = "$(pane OUTBOX)"
tm send-keys -t "$(pane OUTBOX)" Enter
outbox_received() { tm capture-pane -p -t "$(pane OUTBOX)" | grep -qx 'received still-editing'; }
t "OUTBOX retains its pending input across both moves" await_geometry outbox_received
kill_own_tmux "$FLEET_TMUX_SOCKET" || exit 1
export FLEET_STATE=$T/fresh-state
mkdir -p "$FLEET_STATE"
FLEET_DESK_LAYOUT=1 up || exit 1
t "fresh opt-in: optional panes start alive outside deskA" all_hidden
inbox_brief() {
  grep -q 'questions, tasks and deadlines' "$FLEET_STATE/launch/INBOX.txt" &&
    grep -q 'fleet inbox what-changed' "$FLEET_STATE/launch/INBOX.txt"
}
t "fresh opt-in: INBOX launch brief describes filtered updates" inbox_brief
exit "$((FAILS != 0))"
