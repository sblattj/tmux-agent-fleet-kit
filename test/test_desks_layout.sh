#!/usr/bin/env bash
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
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

export FLEET_STATE=$T/state
mkdir -p "$FLEET_STATE" "$T/config"
printf '/bin/sleep 45\n' > "$T/idle.sh"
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

up || exit 1
t "default: AUTH still shares deskA" visible AUTH
if layout show AUTH; then echo "FAIL default accepted layout command"; exit 1; fi
t "default: INBOX outside deskA" hidden INBOX
t "default: OUTBOX outside deskA" hidden OUTBOX
t "default: INBOX launch brief still mentions FYIs" grep -q FYI "$FLEET_STATE/launch/INBOX.txt"

tm new-session -d -s legacy-mirror -n terminal 'sleep 600' || exit 1
tm link-window -d -s "=$FLEET_TMUX_SESSION:deskA" -t '=legacy-mirror:7' || exit 1
tm select-window -t "=$FLEET_TMUX_SESSION:deskA" || exit 1
tm select-window -t '=legacy-mirror:terminal' || exit 1
eq "default: detached mirror starts in terminal" terminal "$(tm display-message -p -t '=legacy-mirror:' '#{window_name}')"
up || exit 1
eq "default: desks up preserves the detached mirror's selection" terminal "$(tm display-message -p -t '=legacy-mirror:' '#{window_name}')"
desk_a=$(geo DECIDE window_id)
desk_b=$(geo INBOX window_id)
tm swap-window -d -s "=$FLEET_TMUX_SESSION:0" -t "=$FLEET_TMUX_SESSION:1" || exit 1
tm link-window -d -s "=$FLEET_TMUX_SESSION:$desk_b" -t '=legacy-mirror:8' || exit 1
mirror_windows() { tm list-windows -t '=legacy-mirror' -F '#{window_index}:#{window_id}:#{window_active}'; }
mirror_before=$(mirror_windows)
up || exit 1
eq "default: swap restores the fleet slots" "$desk_a $desk_b" "$(tm display-message -p -t "=$FLEET_TMUX_SESSION:0" '#{window_id}') $(tm display-message -p -t "=$FLEET_TMUX_SESSION:1" '#{window_id}')"
eq "default: swap leaves linked mirror slots and focus alone" "$mirror_before" "$(mirror_windows)"
tm move-window -d -s "=$FLEET_TMUX_SESSION:$desk_a" -t "=$FLEET_TMUX_SESSION:30" || exit 1
up || exit 1
eq "default: move puts deskA at index 0 exactly once" "0" "$(tm list-windows -t "=$FLEET_TMUX_SESSION" -F '#{window_id} #{window_index}' | awk -v id="$desk_a" '$1 == id {print $2}')"
eq "default: move leaves linked mirror slots and focus alone" "$mirror_before" "$(mirror_windows)"
tm kill-session -t '=legacy-mirror' || exit 1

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
# Freeze sampling, but leave the command lock available. Zoom, request
# and unzoom all happen between watcher passes.
server_pid=$(tm display-message -p -t "$FLEET_TMUX_SESSION:" '#{pid}')
watcher_pid() {
  ps -axo pid=,command= | awk -v server="$server_pid"     '$NF == server && $(NF-3) ~ /\/fleet_desk_layout.py$/ && $(NF-2) == "watch" {print $1; exit}'
}
sleep 2
paused_watcher=$(watcher_pid)
[ -n "$paused_watcher" ] || { echo "FAIL no watcher for the zoom control"; exit 1; }
python3 - "$FLEET_STATE/desk-layout.lock" "$paused_watcher" <<'PYPAUSE' || exit 1
import fcntl
import os
import signal
import sys

with open(sys.argv[1], "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    os.kill(int(sys.argv[2]), signal.SIGSTOP)
PYPAUSE
tm resize-pane -t "$(pane DECIDE)" -Z
layout hide INBOX || exit 1
t "request preserves zoom" test "$(geo DECIDE window_zoomed_flag)" = 1
t "hide while zoomed leaves INBOX in its working window" visible INBOX
tm resize-pane -t "$(pane DECIDE)" -Z
kill -CONT "$paused_watcher" || exit 1
paused_watcher=
t "unzoom applies the queued hide even between watcher passes" await_geometry hidden INBOX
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

python3 - "$FLEET" "$W" "$(pane ROUTE)" "$(pane DECIDE)" "$(pane AUTH)" "$(pane INBOX)" "$(pane OUTBOX)" <<'PYCLIENT'
import fcntl
import json
import os
import pty
import signal
import struct
import subprocess
import sys
import termios
import time

fleet, work, *ids = sys.argv[1:]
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
    state = tm("list-panes", "-s", "-t", session, "-F",
               "#{window_name} #{pane_id} #{pane_width}x#{pane_height} of #{window_width}x#{window_height}")
    raise AssertionError(f"{label}\n{state}\n{tm('show-options', '-t', session)}")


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


def layout_flag():
    return tm("show-options", "-qv", "-t", session, "@fleet-desk-layout")


def watcher_pids():
    server = tm("display-message", "-p", "-t", session + ":", "#{pid}")
    processes = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True)
    return [int(pid) for row in processes.splitlines()
            for pid, command in [row.strip().split(maxsplit=1)]
            if "fleet_desk_layout.py watch " in command and command.endswith(" " + server)]


def typing(client, desk, action, popup, marker):
    command = [fleet, "desks", "layout", action]
    if popup:
        command.append(popup)
    process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
    count = 0
    while process.poll() is None or count < 20:
        client.key(marker.encode() + bytes([13]))
        count += 1
        time.sleep(.02)
    assert process.returncode == 0, process.communicate()
    for pane in panes:
        def count_lines():
            # Each pair may produce both an echo and a received line.
            # Include the pane's full history when a move takes longer.
            return tm("capture-pane", "-p", "-S", "-", "-t", panes[pane]).splitlines().count(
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
    mirror.close()
    mirror = None
    tm("kill-session", "-t", "layout-mirror")

    first = Client(session, 170, 40)
    window = geo("DECIDE", "window_id")
    tm("select-window", "-t", session + ":" + window)
    tm("select-pane", "-t", panes["DECIDE"])
    # An unrelated session count must not affect the parser or resize recovery.
    for index in range(8):
        tm("new-session", "-d", "-s", f"unrelated-{index}", "sleep 90")
    assert layout("hide", "AUTH") == "AUTH: hidden"
    assert layout("show", "AUTH") == "AUTH: visible"
    first.resize(110, 27)
    poll("nine sessions allow show, hide and resize reconciliation",
         lambda: int(geo("DECIDE", "pane_width")) >= 80 and not shown("OUTBOX"))
    layout("disable")
    assert tm("show-options", "-qv", "-t", session, "@fleet-desk-layout") == "0"
    print("PASS nine sessions allow rollback")
    for index in range(8):
        tm("kill-session", "-t", f"unrelated-{index}")
    subprocess.run([fleet, "desks", "up", "--no-proof", "--dir", work, "--only", ",".join(panes)],
                   check=True, env={**os.environ, "FLEET_DESK_LAYOUT": "1"}, stdout=subprocess.DEVNULL)
    for popup in ("AUTH", "INBOX", "OUTBOX"):
        layout("show", popup)

    first.resize(170, 40)
    poll("wide window has all popups for recovery controls", lambda: all(shown(d) for d in ("AUTH", "INBOX", "OUTBOX")))
    tm("new-session", "-d", "-s", "linked", "sleep 90")
    tm("link-window", "-d", "-s", session + ":" + window, "-t", "linked:7")
    tm("select-window", "-t", "linked:7")
    mirror = Client("linked", 170, 40)
    before = tm("list-windows", "-t", session, "-F", "#{window_index}:#{window_id}")
    mirror_before = tm("list-windows", "-t", "linked", "-F", "#{window_index}:#{window_id}")
    subprocess.run([fleet, "desks", "up", "--no-proof", "--dir", work,
                    "--only", ",".join(panes)], check=True, stdout=subprocess.DEVNULL)
    assert tm("list-windows", "-t", session, "-F", "#{window_index}:#{window_id}") == before
    assert tm("list-windows", "-t", "linked", "-F", "#{window_index}:#{window_id}") == mirror_before
    assert tm("display-message", "-p", "-t", "linked:", "#{pane_id}") == panes["DECIDE"]
    print("PASS linked mirror with a different index leaves both window orders and focus intact")
    mirror.close()
    mirror = None

    # Leave deskA as the detached mirror's last window. tmux 3.8 can
    # crash if the join closes the current window before our select-window.
    poll("linked mirror is detached", lambda: not tm("list-clients", "-t", "linked"))
    layout("hide", "OUTBOX")
    hidden = geo("OUTBOX", "window_id")
    server_pid = geo("DECIDE", "pid")
    outbox_pid = geo("OUTBOX", "pane_pid")
    tm("link-window", "-d", "-s", session + ":" + hidden, "-t", "linked:8")
    tm("select-window", "-t", "linked:7")
    tm("select-window", "-t", "linked:8")
    assert layout("show", "OUTBOX") == "OUTBOX: visible"
    assert geo("DECIDE", "pid") == server_pid
    assert geo("OUTBOX", "pane_pid") == outbox_pid
    assert tm("display-message", "-p", "-t", "linked:", "#{window_id}") == window
    print("PASS show survives closing the detached mirror's current window with the same server and pane", flush=True)
    first.resize(110, 34)
    poll("clientless linked mirror does not veto DECIDE size repair",
         lambda: geo("DECIDE", "window_width") == "110" and int(geo("DECIDE", "pane_width")) >= 80)
    tm("kill-session", "-t", "linked")

    # Hold the watcher while arranging two hidden desks by hand. Each show
    # and refresh below reconciles the same topology an operator can create.
    first.resize(170, 40)
    poll("wide window ready for shared optional windows", lambda: geo("DECIDE", "window_width") == "170")
    poll("watcher ready for shared optional windows", lambda: len(watcher_pids()) == 1)
    paused = watcher_pids()[0]
    with open(os.path.join(os.environ["FLEET_STATE"], "desk-layout.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        os.kill(paused, signal.SIGSTOP)
    try:
        for grouped in (False, True):
            for attached in (False, True):
                kind = ("grouped" if grouped else "linked") + (" attached" if attached else " detached")
                for action, selected in ((("show", "OUTBOX"), "INBOX"), (("refresh",), "OUTBOX")):
                    layout("hide", "INBOX")
                    layout("hide", "OUTBOX")
                    tm("join-pane", "-d", "-s", panes["INBOX"], "-t", panes["OUTBOX"])
                    shared = geo("OUTBOX", "window_id")
                    assert geo("INBOX", "window_id") == shared
                    if grouped:
                        tm("new-session", "-d", "-s", "shared", "-t", session)
                    else:
                        tm("new-session", "-d", "-s", "shared", "sleep 90")
                        tm("link-window", "-d", "-k", "-s", shared, "-t", "shared:0")
                    tm("select-window", "-t", "shared:" + shared)
                    tm("select-pane", "-t", panes[selected])
                    if attached:
                        mirror = Client("shared", 170, 40)
                    try:
                        layout(*action)
                        assert geo("DECIDE", "pid") == server_pid
                        assert tm("display-message", "-p", "-t", "shared:", "#{pane_id}") == panes[selected]
                        assert shown("OUTBOX") == (action[0] == "show")
                        assert geo("INBOX", "window_id") != geo("OUTBOX", "window_id")
                        if action[0] == "refresh":
                            assert geo("OUTBOX", "window_id") == shared
                        if attached:
                            assert tm("list-clients", "-t", "shared")
                        print(f"PASS shared optional window {kind}, {action[0]} keeps server and focus", flush=True)
                    finally:
                        if mirror:
                            mirror.close()
                            mirror = None
                    tm("kill-session", "-t", "shared")

        tm("new-session", "-d", "-s", "failed-join", "sleep 90")
        hidden = geo("OUTBOX", "window_id")
        tm("link-window", "-d", "-s", hidden, "-t", "failed-join:7")
        tm("select-window", "-t", "failed-join:7")
        shim = os.path.join(os.environ["LAYOUT_SHIM_STATE"], "shim")
        failed = subprocess.run([fleet, "desks", "layout", "show", "OUTBOX"], capture_output=True,
                                text=True, env={**os.environ, "PATH": shim + ":" + os.environ["PATH"],
                                                "LAYOUT_SHIM_MODE": "join-failure"})
        assert failed.returncode == 1 and "99999" in failed.stderr, failed
        assert tm("display-message", "-p", "-t", "failed-join:", "#{window_id}") == hidden
        assert geo("OUTBOX", "window_id") == hidden
        assert geo("DECIDE", "pid") == server_pid
        print("PASS failed join returns the mirror to its original pane", flush=True)
        tm("kill-session", "-t", "failed-join")
    finally:
        os.kill(paused, signal.SIGCONT)

    # Recreate the shared window while the watcher is the only layout caller.
    layout("hide", "INBOX")
    layout("show", "OUTBOX")
    inbox_window = geo("INBOX", "window_id")
    tm("new-session", "-d", "-s", "watched-shared", "sleep 90")
    tm("link-window", "-d", "-k", "-s", inbox_window, "-t", "watched-shared:0")
    tm("join-pane", "-d", "-s", panes["OUTBOX"], "-t", panes["INBOX"])
    poll("watcher repairs shared optional window and retains mirror focus",
         lambda: geo("DECIDE", "pid") == server_pid and shown("OUTBOX")
         and tm("display-message", "-p", "-t", "watched-shared:", "#{pane_id}") == panes["INBOX"])
    tm("kill-session", "-t", "watched-shared")

    layout("show", "INBOX")
    layout("show", "OUTBOX")
    first.resize(170, 40)
    poll("wide window restores popups", lambda: shown("OUTBOX"))
    layout("hide", "INBOX")
    tm("resize-pane", "-Z", "-t", panes["DECIDE"])
    assert layout("show", "INBOX") == "INBOX: deferred"
    first.key(b"\x02o")
    poll("prefix-o unzooms and shows the waiting pane", lambda: shown("INBOX"))
    tm("select-pane", "-t", panes["DECIDE"])

    first.resize(170, 26)
    poll("26-row client initially has INBOX", lambda: shown("INBOX") and geo("DECIDE", "window_height") == "25")
    tm("set-option", "-t", session, "status", "3")
    poll("status height changes defer INBOX and keep DECIDE at least 18 rows",
         lambda: int(geo("DECIDE", "pane_height")) >= 18 and not shown("INBOX")
         and "Waiting: INBOX, OUTBOX" in tm("show-options", "-qv", "-t", session, "@fleet-desk-layout-summary"))
    tm("set-option", "-t", session, "status", "on")
    tm("set-hook", "-t", "=" + session + ":", "client-resized", "set-option -g @test-resized yes")
    first.resize(110, 32)
    poll("session's own resize handler and DECIDE repair both run",
         lambda: tm("show-options", "-gqv", "@test-resized") == "yes"
         and geo("DECIDE", "window_width") == "110" and int(geo("DECIDE", "pane_width")) >= 80)
    tm("set-option", "-w", "-t", panes["DECIDE"], "window-size", "manual")
    tm("resize-window", "-t", panes["DECIDE"], "-x", "170", "-y", "40")
    poll("manual window size shows OUTBOX", lambda: shown("OUTBOX"))
    tm("set-option", "-w", "-t", panes["DECIDE"], "window-size", "latest")
    poll("window-size option change alone restores terminal geometry", lambda: not shown("OUTBOX")
         and geo("DECIDE", "window_width") == "110" and int(geo("DECIDE", "pane_width")) >= 80)

    first.resize(170, 40)
    poll("large client restores OUTBOX before ignore-size test", lambda: shown("OUTBOX"))
    second = Client(session, 110, 32)
    second.key(b"\x0d")
    poll("second client is initially counted for sizing", lambda: geo("DECIDE", "window_width") == "110")
    clients = dict(line.split(" ", 1) for line in tm("list-clients", "-F", "#{client_pid} #{client_name}").splitlines())
    tm("refresh-client", "-t", clients[str(second.pid)], "-f", "ignore-size")
    poll("ignoring the small client restores the requested popup", lambda: shown("OUTBOX"))
    second.close()
    second = None

    first.resize(83, 19)
    poll("83 by 18 window can give DECIDE 80 by 18",
         lambda: geo("DECIDE", "window_width") == "83" and geo("DECIDE", "pane_width") == "80"
         and geo("DECIDE", "pane_height") == "18")
    # Stress the event path without using process-name polling or the live server.
    for index in range(45):
        first.resize(100 + index, 38 + index % 5)
        time.sleep(.015)
    first.resize(170, 40)
    poll("resize burst converges without queued global hooks", lambda: shown("OUTBOX")
         and "fleet_desk_layout" not in tm("show-hooks", "-g"))

    # Witness that a conflict changes neither the journal nor live focus.
    tm("select-pane", "-t", panes["DECIDE"])
    layout("hide", "AUTH")
    tm("new-session", "-d", "-s", "rollback-conflict", "-t", session)
    tm("select-window", "-t", "rollback-conflict:" + geo("AUTH", "window_id"))
    mirror = Client("rollback-conflict", 170, 40)
    before = tm("show-options", "-t", session)
    refused = subprocess.run([fleet, "desks", "layout", "disable"], capture_output=True, text=True)
    assert refused.returncode == 1 and "two attached sessions" in refused.stderr, refused
    if tm("show-options", "-t", session) != before:
        print("FAIL refused rollback changed session options", flush=True)
        open(work + "/review3-failed", "a").close()
    else:
        print("PASS refused rollback leaves session options untouched", flush=True)

    # Model a previous rollback interrupted after starting. Up must launch a
    # missing desk even while the same focus conflict prevents completion.
    tm("set-option", "-t", session, "@fleet-desk-layout", "disabling")
    tm("kill-pane", "-t", panes["OUTBOX"])
    up_command = [fleet, "desks", "up", "--no-proof", "--dir", work, "--only", ",".join(panes)]
    result = subprocess.run(up_command, capture_output=True, text=True)
    with open(os.path.join(os.environ["FLEET_STATE"], "roster.json")) as source:
        replacement = json.load(source)["OUTBOX"]["pane"]
    if result.returncode or replacement == panes["OUTBOX"]:
        print("FAIL pending rollback prevented OUTBOX launch", flush=True)
        open(work + "/review3-failed", "a").close()
    else:
        print("PASS pending rollback still starts missing OUTBOX", flush=True)
        panes["OUTBOX"] = replacement
    mirror.close()
    mirror = None
    tm("kill-session", "-t", "rollback-conflict")
    layout("disable")
    subprocess.run(up_command, check=True, env={**os.environ, "FLEET_DESK_LAYOUT": "1"},
                   stdout=subprocess.DEVNULL)
    with open(os.path.join(os.environ["FLEET_STATE"], "roster.json")) as source:
        panes["OUTBOX"] = json.load(source)["OUTBOX"]["pane"]
    for desk in ("AUTH", "INBOX", "OUTBOX"):
        layout("show", desk)

    def probe(label, predicate):
        try:
            poll(label, predicate)
        except AssertionError:
            print("FAIL", label, flush=True)
            open(work + "/review3-failed", "a").close()

    tm("rename-window", "-t", window, "operator-desk")
    # Let the watcher observe the rename before sending a separate resize.
    time.sleep(2)
    first.resize(110, 29)
    probe("renamed deskA still reconciles on resize",
          lambda: int(geo("DECIDE", "pane_width")) >= 80 and not shown("OUTBOX"))
    tm("rename-window", "-t", window, "deskA")
    first.resize(170, 40)
    layout("refresh")

    roster = os.path.join(os.environ["FLEET_STATE"], "roster.json")
    os.rename(roster, roster + ".held")
    try:
        first.resize(111, 29)
        time.sleep(2)
    finally:
        os.rename(roster + ".held", roster)
    probe("restored roster retries the same resize without another event",
          lambda: int(geo("DECIDE", "pane_width")) >= 80 and not shown("OUTBOX"))
    first.resize(170, 40)
    layout("refresh")

    # Freeze only this test's private tmux server long enough to time out.
    server = int(tm("display-message", "-p", "-t", session + ":", "#{pid}"))
    os.kill(server, signal.SIGSTOP)
    try:
        time.sleep(12)
    finally:
        os.kill(server, signal.SIGCONT)
    first.resize(110, 29)
    probe("watcher survives a real tmux timeout and repairs geometry",
          lambda: int(geo("DECIDE", "pane_width")) >= 80 and not shown("OUTBOX"))

    for action in (("refresh",), ("hide", "AUTH"), ("show", "AUTH")):
        for pid in watcher_pids():
            os.kill(pid, signal.SIGKILL)
        layout(*action)
        probe(action[0] + " revives the watcher", lambda: len(watcher_pids()) == 1)

    first.resize(170, 40)
    layout("refresh")
    for desk, marker in (("INBOX", "w"), ("OUTBOX", "x")):
        tm("select-pane", "-t", panes[desk])
        typing(first, desk, "disable", None, marker)
        assert tm("display-message", "-p", "-t", session + ":", "#{pane_id}") == panes[desk]
        subprocess.run([fleet, "desks", "up", "--no-proof", "--dir", work, "--only", ",".join(panes)],
                       check=True, env={**os.environ, "FLEET_DESK_LAYOUT": "1"}, stdout=subprocess.DEVNULL)
        for popup in ("AUTH", "INBOX", "OUTBOX"):
            layout("show", popup)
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
watcher_stopped() {
  python3 - "$FLEET_STATE/desk-layout.watch.lock" <<'PYLOCK'
import fcntl
import sys

with open(sys.argv[1], "r") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
PYLOCK
}
t "turn off releases the watcher lock" await_geometry watcher_stopped
t "third review attached-client checks passed" test ! -e "$W/review3-failed"

tm move-window -d -s "=$FLEET_TMUX_SESSION:0" -t "=$FLEET_TMUX_SESSION:21"
placement=$(PATH="$T/shim:$PATH" LAYOUT_SHIM_MODE=place-conflict FLEET_DESK_LAYOUT=1 up 2>&1)
placement_rc=$?
t "placement contention warns and lets up finish" has "$placement" "WARN window deskA: not placed"
eq "placement contention still reaches adaptive enable" "0 1" "$placement_rc $(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)"
FLEET_DESK_LAYOUT=1 up || exit 1
t "next up completes the deferred placement" test "$(geo DECIDE window_index)" = 0
tm resize-window -t "$(pane DECIDE)" -x 83 -y 40
layout refresh || exit 1
tm kill-pane -t "$(pane DECIDE)"
"$FLEET" desks up --no-proof --dir "$W" --only DECIDE || exit 1
t "DECIDE relaunches on an 83-column terminal" test "$(geo DECIDE pane_dead)" = 0
t "relaunched DECIDE remains in ROUTE's window" visible ROUTE
layout disable || exit 1
t "explicit disable persists the off setting" test "$(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)" = 0

prior_status=" | person's status #S | ; "
tm source-file - <<'STATUS'
set-option -t dls status-right " | person's status #S | ; "
set-option -t dls status-position top
set-option -t dls status-right-length 44
STATUS
if PATH="$T/shim:$PATH" LAYOUT_SHIM_MODE=install-crash FLEET_DESK_LAYOUT=1 up; then
  echo "FAIL install crash injection did not trigger"
  exit 1
fi
FLEET_DESK_LAYOUT=1 up || exit 1
layout show INBOX || exit 1
focus_before=$(focus)
if PATH="$T/shim:$PATH" LAYOUT_SHIM_MODE=disable-crash layout disable; then
  echo "FAIL disable crash injection did not trigger"
  exit 1
fi
t "interrupted rollback keeps the current pane" test "$(focus)" = "$focus_before"
layout disable || exit 1
t "install and disable crashes preserve original status text exactly" test "$(tm show-options -qv -t "$FLEET_TMUX_SESSION" status-right)" = "$prior_status"
t "repeated disable clears stale status and request metadata" test -z "$(tm show-options -t "$FLEET_TMUX_SESSION" | grep -E '^@fleet-desk-layout-(request|summary|saved)')"
t "rollback restores status position and length after crash" test "$(tm show-options -qv -t "$FLEET_TMUX_SESSION" status-position) $(tm show-options -qv -t "$FLEET_TMUX_SESSION" status-right-length)" = 'top 44'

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
t "fresh opt-in selects deskA instead of hidden OUTBOX" test "$(tm display-message -p -t "=$FLEET_TMUX_SESSION:" '#{window_name}')" = deskA

# Model both a fresh pane and a pane whose shell already inherited the flag.
layout disable || exit 1
t "disable removes the startup flag from the tmux environment" bash -c '! tmux -L "$1" show-environment -g FLEET_DESK_LAYOUT' _ "$FLEET_TMUX_SOCKET"
printf -v inherited 'FLEET_DESK_LAYOUT=1 %q desks up --no-proof --dir %q --only ROUTE,DECIDE,AUTH,INBOX,OUTBOX >%q 2>&1; echo $? >%q' "$FLEET" "$W" "$T/inherited.log" "$T/inherited.rc"
tm new-window -d -t "=$FLEET_TMUX_SESSION:20" "$inherited"
t "an already running pane with the inherited flag can run desks up" await_geometry test -s "$T/inherited.rc"
t "inside tmux, opt-in explains how to re-enable" grep -q 'run fleet desks layout enable to turn it on' "$T/inherited.log"
t "the inherited pane flag does not re-enable the layout" test "$(cat "$T/inherited.rc") $(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)" = '0 0'

decide_before=$(pane DECIDE)
sid=$(jq -r '.DECIDE.session_id' "$FLEET_STATE/roster.json")
printf '{"type":"user","timestamp":"2026-01-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$sid.jsonl"
"$FLEET" desks restart DECIDE --wait --no-proof --poll .5 --timeout 30 || exit 1
t "DECIDE restarted into the ordinary desk layout" test "$(pane DECIDE)" != "$decide_before"
t "the restart runner did not reactivate the startup flag" test "$(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)" = 0

# #446: re-enable after a disable from inside tmux, with the explicit verb. Live desks move, none restarts.
optional_ids() { local d; for d in AUTH INBOX OUTBOX; do tm display-message -p -t "$(pane "$d")" "$d #{pane_id} #{pane_pid}"; done; }
ids_before=$(optional_ids)
printf -v inside 'cd %q && FLEET_STATE=%q %q desks layout enable >%q 2>&1; echo $? >%q' "$W" "$FLEET_STATE" "$FLEET" "$T/enable.log" "$T/enable.rc"
tm new-window -d -t "=$FLEET_TMUX_SESSION:21" "$inside"
t "inside tmux: layout enable finishes" await_geometry test -s "$T/enable.rc"
eq "inside tmux: layout enable turns the layout on" "0 1" "$(cat "$T/enable.rc") $(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)"
t "inside tmux: enable hides AUTH, INBOX and OUTBOX alive" await_geometry all_hidden
eq "inside tmux: enable keeps every optional desk's pane and process" "$ids_before" "$(optional_ids)"
t "inside tmux: enable keeps ROUTE and DECIDE together" test "$(geo ROUTE window_id)" = "$(geo DECIDE window_id)"
if FLEET_ROLE=worker FLEET_NAME=lane1 layout enable >/dev/null 2>&1; then echo "FAIL a worker lane may enable the layout"; FAILS=$((FAILS+1)); else echo "PASS a worker lane can't enable the layout"; fi
if FLEET_ROLE=decide FLEET_NAME=DECIDE layout enable >/dev/null 2>&1; then echo "FAIL DECIDE may enable the layout"; FAILS=$((FAILS+1)); else echo "PASS DECIDE can't enable the layout"; fi
mkdir -p "$FLEET_STATE/migration-1.0" && : >"$FLEET_STATE/migration-1.0/layout-pending"
t "ROUTE can enable the layout" env FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks layout enable
t "enable clears the 1.0 move's layout-pending mark" test ! -e "$FLEET_STATE/migration-1.0/layout-pending"
"$FLEET" desks layout enable >/dev/null || exit 1
eq "enable again is a no-op" "$ids_before" "$(optional_ids)"
printf -v inside_restart 'cd %q && FLEET_STATE=%q %q desks restart DECIDE --wait --no-proof --poll .5 --timeout 30 >%q 2>&1; echo $? >%q' \
  "$W" "$FLEET_STATE" "$FLEET" "$T/restart.log" "$T/restart.rc"
decide_before=$(pane DECIDE)
tm new-window -d -t "=$FLEET_TMUX_SESSION:22" "$inside_restart"
for ((n=0; n<600; n++)); do [ -s "$T/restart.rc" ] && break; sleep .1; done
t "inside tmux: desks restart finishes" test -s "$T/restart.rc"
eq "inside tmux: desks restart keeps the adaptive layout on" "0 1" "$(cat "$T/restart.rc") $(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)"
t "inside tmux: the restarted DECIDE is a new pane next to ROUTE" test "$(pane DECIDE)" != "$decide_before" -a "$(geo ROUTE window_id)" = "$(geo DECIDE window_id)"
t "inside tmux: optional desks stay hidden after the restart" await_geometry all_hidden
layout disable || exit 1
# Compare all WATCH/LEARN/INBOX combinations with the regular launcher.
# Keep the OUTBOX and core panes between cases; reset only deskB.
deskb_geometry() {
  local desk wp
  for desk in WATCH LEARN INBOX; do
    wp=$(pane "$desk")
    [ "$wp" != null ] || continue
    tm display-message -p -t "$wp" "$desk #{pane_left} #{pane_top} #{pane_width} #{pane_height}" 2>/dev/null || true
  done
  tm list-panes -s -t "$FLEET_TMUX_SESSION" -F '#{@fleet-watch-status} #{pane_left} #{pane_top} #{pane_width} #{pane_height}' |
    awk '$1 == 1 { print "status", $2, $3, $4, $5 }'
}
deskb_matches() {
  python3 - "$1" "$2" <<'PYGEOMETRY'
import sys

def rows(text):
    return {name: list(map(int, geometry)) for name, *geometry in
            (line.split() for line in text.splitlines())}

before, after = map(rows, sys.argv[1:])
assert before.keys() == after.keys()
for name, bounds in before.items():
    assert all(abs(a - b) <= 1 for a, b in zip(bounds, after[name])), (before, after)
PYGEOMETRY
}
tm set-option -g default-size 170x40
tm resize-window -t "$(pane DECIDE)" -x 170 -y 40
combos=('' WATCH LEARN INBOX WATCH,LEARN WATCH,INBOX LEARN,INBOX WATCH,LEARN,INBOX)
case $(cat "$HERE/../VERSION") in 0.*) ;; *) combos=('' INBOX) ;; esac # 1.x has no WATCH and LEARN
for desks in "${combos[@]}"; do
  while IFS= read -r wp; do
    [ -z "$wp" ] || tm kill-pane -t "$wp"
  done < <(tm list-panes -s -t "$FLEET_TMUX_SESSION" -F '#{pane_id} #{@fleet-desk} #{@fleet-watch-status}' |
    awk '$2 ~ /^(watch|learn|inbox)$/ || $2 == 1 || $3 == 1 { print $1 }')
  only="ROUTE,DECIDE${desks:+,$desks}"
  "$FLEET" desks up --no-proof --dir "$W" --only "$only" >"$T/deskb.log" 2>&1 || { cat "$T/deskb.log"; exit 1; }
  deskb=$(tm list-windows -t "$FLEET_TMUX_SESSION" -F '#{window_id} #{window_name}' | awk '$2 == "deskB" { print $1 }')
  [ -z "$deskb" ] || tm resize-window -t "$deskb" -x 170 -y 40
  before=$(deskb_geometry)
  FLEET_DESK_LAYOUT=1 "$FLEET" desks up --no-proof --dir "$W" --only "$only" >"$T/deskb.log" 2>&1 || { cat "$T/deskb.log"; exit 1; }
  layout disable || exit 1
  deskb=$(tm list-windows -t "$FLEET_TMUX_SESSION" -F '#{window_id} #{window_name}' | awk '$2 == "deskB" { print $1 }')
  [ -z "$deskb" ] || tm resize-window -t "$deskb" -x 170 -y 40
  after=$(deskb_geometry)
  if ! t "rollback restores deskB with ${desks:-none}" deskb_matches "$before" "$after"; then
    printf 'Expected deskB bounds:\n%s\nActual deskB bounds:\n%s\n' "$before" "$after"
  fi
done
# Follow-up cutover regressions. Requests and status stay recoverable
# when tmux or the roster makes a turn-off unsafe.
FLEET_DESK_LAYOUT=1 up || exit 1
layout show INBOX || exit 1
before=$(tm show-options -t "$FLEET_TMUX_SESSION")
mv "$FLEET_STATE/roster.json" "$T/roster.held"
unreadable=$(layout disable 2>&1)
unreadable_rc=$?
mv "$T/roster.held" "$FLEET_STATE/roster.json"
eq "disable with unreadable roster refuses" 1 "$unreadable_rc"
t "unreadable roster refusal explains the retry" has "$unreadable" "cannot verify ROUTE and DECIDE"
eq "unreadable roster refusal preserves adaptive state" "$before" "$(tm show-options -t "$FLEET_TMUX_SESSION")"
layout disable || exit 1

# A restart from inside tmux may finish an install that was already
# authorized and started from outside, even when the persisted flag is off.
if PATH="$T/shim:$PATH" LAYOUT_SHIM_MODE=install-crash FLEET_DESK_LAYOUT=1 up; then
  echo "FAIL cutover install crash did not trigger"
  exit 1
fi
: > "$T/inherited.rc"
tm new-window -d -t "=$FLEET_TMUX_SESSION:21" "$inherited" || exit 1
t "inside tmux resumes the interrupted install" await_geometry test -s "$T/inherited.rc"
eq "resumed install activates adaptive layout" "0 1" "$(cat "$T/inherited.rc") $(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)"
# Restore the setup on the old head so the late-failure control also runs.
FLEET_DESK_LAYOUT=1 up || exit 1
layout show INBOX || exit 1
# Not window 1: on 1.x deskB is only INBOX, which is in deskA now.
tm move-window -d -s "$(geo OUTBOX window_id)" -t "=$FLEET_TMUX_SESSION:25" || exit 1
late=$(PATH="$T/shim:$PATH" LAYOUT_SHIM_MODE=place-conflict layout disable 2>&1)
late_rc=$?
eq "placement failure during disable returns failure" 1 "$late_rc"
t "placement failure during disable reaches window placement" has "$late" "focus changed while placing desk windows"
eq "failed rollback leaves adaptive mode available" 1 "$(tm show-options -qv -t "$FLEET_TMUX_SESSION" @fleet-desk-layout)"
t "manual refresh survives a failed rollback" layout refresh
layout disable || exit 1

# Rollback uses join-pane too. Select the linked deskA before closing
# hidden AUTH and check that both sessions still select deskA.
FLEET_DESK_LAYOUT=1 up || exit 1
tm select-window -t "$(pane DECIDE)"
tm select-pane -t "$(pane DECIDE)"
server_pid=$(geo DECIDE pid)
auth_pid=$(geo AUTH pane_pid)
desk_a=$(geo DECIDE window_id)
tm new-session -d -s rollback-linked 'sleep 90'
tm link-window -d -s "$FLEET_TMUX_SESSION:$desk_a" -t rollback-linked:7
tm link-window -d -s "$FLEET_TMUX_SESSION:$(geo AUTH window_id)" -t rollback-linked:8
tm select-window -t rollback-linked:7
tm select-window -t rollback-linked:8
layout disable || exit 1
eq "rollback keeps the same server and AUTH process" "$server_pid $auth_pid" "$(geo DECIDE pid) $(geo AUTH pane_pid)"
eq "rollback selects deskA in the detached mirror" "$desk_a" "$(tm display-message -p -t rollback-linked: '#{window_id}')"
eq "rollback preserves the main session window" "$desk_a" "$(tm display-message -p -t "=$FLEET_TMUX_SESSION:" '#{window_id}')"
tm kill-session -t rollback-linked

exit "$((FAILS != 0))"
