#!/usr/bin/env bash
# Part 3 of the desks layout test: turn-off/rollback, install and disable crashes, fresh opt-in, deskB
# rollback geometry, cutover regressions. Re-states the setup lines of part 1 it relies on.
. "$(dirname "$0")/desks_layout_common.sh"
# state the earlier scenarios left (default up, status options, adaptive layout on, all popups shown)
up || exit 1
tm set-option -t "$FLEET_TMUX_SESSION" status-right 'test prior status'
tm set-option -t "$FLEET_TMUX_SESSION" status-position top
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
FLEET_DESK_LAYOUT=1 up || exit 1
for desk in AUTH INBOX OUTBOX; do layout show "$desk" || exit 1; done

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
