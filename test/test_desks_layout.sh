#!/usr/bin/env bash
# Part 1 of the desks layout test: legacy default layout, adaptive enable, show/hide/resize, roles,
# zoom, extra panes, and the crash/focus/parallel request controls.
. "$(dirname "$0")/desks_layout_common.sh"
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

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

exit "$((FAILS != 0))"
