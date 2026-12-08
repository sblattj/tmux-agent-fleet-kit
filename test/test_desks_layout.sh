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

tm set-option -t "$FLEET_TMUX_SESSION" status-right 'test prior status'
tm set-option -t "$FLEET_TMUX_SESSION" status-position top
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
reject_layout() { ! env "$1" "$FLEET" desks layout "$2" "$3"; }
t "worker role is refused" reject_layout FLEET_ROLE=worker show AUTH
t "named lane without role is refused" reject_layout FLEET_NAME=layout-test-worker show AUTH
t "AUTH cannot show INBOX" reject_layout FLEET_ROLE=auth show INBOX
t "AUTH may show its own pane" env FLEET_ROLE=auth "$FLEET" desks layout show AUTH
t "INBOX may hide its own pane" env FLEET_ROLE=inbox "$FLEET" desks layout hide INBOX
t "OUTBOX may show its own pane" env FLEET_ROLE=outbox "$FLEET" desks layout show OUTBOX
t "DECIDE can show INBOX" env FLEET_ROLE=decide "$FLEET" desks layout show INBOX
t "ROUTE can refresh layout" env FLEET_ROLE=route "$FLEET" desks layout refresh

tm select-window -t "$(pane DECIDE)"
tm select-pane -t "$(pane DECIDE)"
tm resize-pane -t "$(pane DECIDE)" -Z
layout hide INBOX || exit 1
t "request preserves zoom" test "$(geo DECIDE window_zoomed_flag)" = 1
t "hide while zoomed leaves INBOX in its working window" visible INBOX
tm resize-pane -t "$(pane DECIDE)" -Z
t "unzoom applies the queued hide" await_geometry hidden INBOX
layout show INBOX || exit 1

extra=$(tm split-window -d -P -F '#{pane_id}' -t "$(pane DECIDE)" 'sleep 90')
tm resize-window -t "$(pane DECIDE)" -x 174 -y 39
t "extra pane leaves manual refresh successful" layout refresh
t "extra pane was not moved or killed" test "$(tm display-message -p -t "$extra" '#{window_id} #{pane_dead}')" = "$(geo DECIDE window_id) 0"
t "hook error writes to log instead of entering a mode" grep -q 'extra or dead pane' "$FLEET_STATE/desk-layout.log"
tm set-option -p -t "$extra" remain-on-exit on
tm respawn-pane -k -t "$extra" 'exit 0'
dead_extra() { test "$(tm display-message -p -t "$extra" '#{pane_dead}')" = 1; }
t "dead retained pane exists as control" await_geometry dead_extra
t "dead pane leaves show and refresh successful" layout show AUTH
t "dead pane stays in deskA" test "$(tm display-message -p -t "$extra" '#{window_id}')" = "$(geo DECIDE window_id)"
tm kill-pane -t "$extra"
layout refresh || exit 1

# Stop just the request process after tmux accepted the batch; the server must
# finish the move and focus without its caller doing any later repair.
mkdir -p "$T/shim"
export LAYOUT_REAL_TMUX=$(command -v tmux)
export LAYOUT_SHIM_STATE=$T
cat > "$T/shim/tmux" <<'SHIM'
#!/usr/bin/env bash
if [ "${3:-}" = if-shell ] && [ "${5:-}" = 1 ]; then
  case ${LAYOUT_SHIM_MODE:-} in
    crash)
      "$LAYOUT_REAL_TMUX" "$@" || exit
      kill -KILL "$PPID"
      exit 0 ;;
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
tm select-window -t "$(pane DECIDE)"
tm select-pane -t "$(pane DECIDE)"
if PATH="$T/shim:$PATH" LAYOUT_SHIM_MODE=crash layout hide AUTH; then
  echo "FAIL controlled request crash did not trigger"
  exit 1
fi
t "batch survives caller crash with AUTH hidden" hidden AUTH
t "batch survives caller crash with original focus" test "$(focus)" = "$(pane DECIDE)"
layout refresh || exit 1
t "refresh after crash reconciles status" test "$(summary)" = " Shown: INBOX, OUTBOX "

side=$(tm new-window -d -P -F '#{window_id}' 'sleep 90')
PATH="$T/shim:$PATH" LAYOUT_SHIM_MODE=focus layout show AUTH > "$T/focus.log" 2>&1 &
focus_request=$!
batch_ready() { test -f "$T/batch-ready"; }
t "focus control reached the batch barrier" await_geometry batch_ready
tm select-window -t "$side"
: > "$T/batch-go"
wait "$focus_request" || exit 1
t "operator window change wins over pending layout" test "$(tm display-message -p '#{window_id}')" = "$side"
tm select-window -t "$(pane DECIDE)"
tm kill-window -t "$side"

layout hide AUTH & a=$!
layout hide INBOX & b=$!
layout hide OUTBOX & c=$!
wait "$a" && wait "$b" && wait "$c" || exit 1
t "parallel requests preserve all three hidden processes" all_hidden
layout show AUTH & a=$!
layout show INBOX & b=$!
layout show OUTBOX & c=$!
wait "$a" && wait "$b" && wait "$c" || exit 1
t "parallel requests preserve all three shown panes" all_visible

python3 - "$FLEET" "$(pane ROUTE)" "$(pane DECIDE)" "$(pane AUTH)" "$(pane INBOX)" "$(pane OUTBOX)" <<'PYCLIENT'
import fcntl
import os
import pty
import signal
import struct
import subprocess
import sys
import termios
import time

fleet, *ids = sys.argv[1:]
panes = dict(zip(("ROUTE", "DECIDE", "AUTH", "INBOX", "OUTBOX"), ids))
session = os.environ["FLEET_TMUX_SESSION"]
tmux = ["tmux", "-L", os.environ["FLEET_TMUX_SOCKET"]]


def tm(*args):
    return subprocess.check_output([*tmux, *args], text=True).strip()


def geo(pane, field):
    return tm("display-message", "-p", "-t", panes[pane], "#{" + field + "}")


def shown(desk):
    return geo(desk, "window_id") == geo("DECIDE", "window_id")


def poll(label, predicate):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if predicate():
            print("PASS", label, flush=True)
            return
        time.sleep(.15)
    raise AssertionError(label)


class Client:
    def __init__(self, target, width, height):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
            os.environ["TERM"] = "xterm-256color"
            os.execvp(tmux[0], [*tmux, "attach-session", "-t", target])
        os.set_blocking(self.fd, False)
        self.resize(width, height)
        poll("terminal client attached", lambda: tm("list-clients", "-t", target))

    def resize(self, width, height):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))

    def key(self, data):
        try:
            while os.read(self.fd, 16384):
                pass
        except BlockingIOError:
            pass
        os.write(self.fd, data)

    def close(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.read(self.fd, 16384)
            except OSError:
                pass
            if os.waitpid(self.pid, os.WNOHANG)[0]:
                break
            time.sleep(.02)
        os.close(self.fd)


def layout(*args):
    return subprocess.check_output([fleet, "desks", "layout", *args], text=True).strip()


def typing(client, desk, action, popup, marker):
    process = subprocess.Popen([fleet, "desks", "layout", action, popup],
                               stdout=subprocess.PIPE, text=True)
    count = 0
    while process.poll() is None or count < 20:
        client.key(marker.encode() + bytes([13]))
        count += 1
        time.sleep(.02)
    assert process.returncode == 0, process.communicate()
    for pane in panes:
        def count_lines():
            return tm("capture-pane", "-p", "-S", "-1000", "-t", panes[pane]).splitlines().count(
                "received " + marker)
        if pane == desk:
            poll(f"{action} {popup}: all {count} key pairs arrived in {desk}", lambda: count_lines() == count)
        else:
            assert count_lines() == 0, (action, popup, pane, marker)


first = Client(session, 170, 40)
second = mirror = None
try:
    tm("set-option", "-w", "-t", panes["DECIDE"], "window-size", "largest")
    tm("select-pane", "-t", panes["DECIDE"])
    poll("attached wide terminal has all popups", lambda: all(shown(d) for d in ("AUTH", "INBOX", "OUTBOX")))
    for action, popup, marker in (("hide", "INBOX", "k"), ("show", "INBOX", "l"),
                                  ("hide", "AUTH", "m"), ("show", "AUTH", "n"),
                                  ("hide", "OUTBOX", "p"), ("show", "OUTBOX", "q")):
        typing(first, "DECIDE", action, popup, marker)
    tm("select-pane", "-t", panes["OUTBOX"])
    typing(first, "OUTBOX", "hide", "OUTBOX", "r")
    typing(first, "OUTBOX", "show", "OUTBOX", "s")
    tm("select-pane", "-t", panes["DECIDE"])
    second = Client(session, 110, 25)
    tm("set-option", "-w", "-t", panes["DECIDE"], "window-size", "latest")
    second.key(bytes([118, 13]))
    poll("two terminals respect DECIDE minimum", lambda: int(geo("DECIDE", "pane_width")) >= 80
         and int(geo("DECIDE", "pane_height")) >= 18 and not shown("OUTBOX"))
    second.close()
    second = None
    poll("small client detaches and requests return", lambda: shown("OUTBOX"))
    side = tm("new-window", "-d", "-P", "-F", "#{window_id}", "sleep 90")
    tm("select-window", "-t", session + ":" + side)
    first.resize(110, 26)
    tm("select-window", "-t", session + ":" + geo("DECIDE", "window_id"))
    poll("switching back to deskA recalculates the new terminal size",
         lambda: geo("DECIDE", "window_width") == "110" and int(geo("DECIDE", "pane_width")) >= 80)
    tm("kill-window", "-t", side)
    for width in (60, 83, 100, 110, 200):
        first.resize(width, 40)
        poll(f"terminal width {width} gives DECIDE available width",
             lambda: int(geo("DECIDE", "window_width")) == width
             and int(geo("DECIDE", "pane_width")) >= min(80, width))
    tm("new-session", "-d", "-s", "layout-mirror", "-t", session)
    tm("select-window", "-t", "layout-mirror:" + geo("DECIDE", "window_id"))
    first.close()
    first = None
    mirror = Client("layout-mirror", 170, 40)
    poll("mirror attaches with all requested popups", lambda: all(shown(d) for d in ("AUTH", "INBOX", "OUTBOX")))
    tm("select-pane", "-t", panes["OUTBOX"])
    typing(mirror, "OUTBOX", "hide", "OUTBOX", "t")
    typing(mirror, "OUTBOX", "show", "OUTBOX", "u")
    tm("select-pane", "-t", panes["DECIDE"])
    mirror.resize(73, 17)
    poll("mirror resize updates shared deskA", lambda: not shown("OUTBOX") and geo("DECIDE", "pane_width") == "73")
finally:
    for client in (mirror, second, first):
        if client is not None:
            client.close()
PYCLIENT
[ "$?" = 0 ] || exit 1

tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
route_id=$(pane ROUTE)
auth_pid=$(geo AUTH pane_pid)
inbox_pid=$(geo INBOX pane_pid)
outbox_pid=$(geo OUTBOX pane_pid)
FLEET_DESK_LAYOUT=0 up || exit 1
t "turn off restores AUTH in deskA without restart" test "$(geo AUTH pane_pid) $(geo AUTH window_id)" = "$auth_pid $(geo DECIDE window_id)"
t "turn off restores INBOX and OUTBOX to their legacy windows" test "$(geo INBOX pane_pid) $(geo INBOX window_name) $(geo OUTBOX pane_pid) $(geo OUTBOX window_name)" = "$inbox_pid deskB $outbox_pid deskC"
t "turn off restores optional window slots with a mirror linked" test "$(tm list-windows -t "$FLEET_TMUX_SESSION" -F '#{window_index}:#{window_name}' | grep -E '^[12]:desk[BC]$' | wc -l | tr -d ' ')" = 2
t "turn off keeps ROUTE identity" test "$(pane ROUTE)" = "$route_id"
t "turn off removes adaptive status" test -z "$(summary)"
t "turn off restores prior status position and text" test "$(tm show-options -v -t "$FLEET_TMUX_SESSION" status-position) $(tm show-options -v -t "$FLEET_TMUX_SESSION" status-right)" = 'top test prior status'
t "turn off removes layout hooks" bash -c '! tmux -L "$1" show-hooks -g | grep -q fleet_desk_layout' _ "$FLEET_TMUX_SOCKET"

FLEET_DESK_LAYOUT=1 up || exit 1
tm resize-window -t "$(pane DECIDE)" -x 83 -y 40
layout refresh || exit 1
tm kill-pane -t "$(pane DECIDE)"
"$FLEET" desks up --no-proof --dir "$W" --only DECIDE || exit 1
t "DECIDE relaunches on an 83-column terminal" test "$(geo DECIDE pane_dead)" = 0
t "relaunched DECIDE remains in ROUTE's window" visible ROUTE
layout disable || exit 1
t "explicit disable clears adaptive session setting" test -z "$(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)"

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
