#!/usr/bin/env bash
# Issue #657: while deskA is zoomed the desk layout can't move a pane. It says so once in desk-layout.log, refresh and
# swap-route print "deferred: deskA is zoomed; unzoom to apply", and swap-route flips no flag it can't apply: the swap
# waits as pending (a second one cancels it) and applies after the unzoom. The burn pane joins deskA after the unzoom too.
. "$(dirname "$0")/desks_layout_common.sh"
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/stub.sh" <<'STUB'
#!/bin/sh
exec sleep 600
STUB
chmod +x "$T/stub.sh"
export FLEET_BURN_PANE_COMMAND="$T/stub.sh burn"
sopt() { tm show-options -qv -t "$FLEET_TMUX_SESSION" "$1"; }
burn() { sopt @fleet-desk-burn-pane; }
pgeo() { tm display-message -p -t "$1" "#{$2}"; }
in_deska() { [ -n "$1" ] && [ "$(pgeo "$1" window_id)" = "$(geo DECIDE window_id)" ]; }
roles() { printf '%s\n' "$@" > "$FLEET_CONFIG_DIR/roles.toml"; }
log_count() { local n; n=$(grep -c 'deskA is zoomed' "$FLEET_STATE/desk-layout.log" 2>/dev/null); echo "${n:-0}"; }
zoom() { tm resize-pane -Z -t "$(pane DECIDE)"; }
zoomed() { test "$(geo DECIDE window_zoomed_flag)" = "$1"; }
DEFER="deferred: deskA is zoomed; unzoom to apply"

up || exit 1
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
FLEET_DESK_LAYOUT=1 up || exit 1
tm select-window -t "$(pane DECIDE)"
tm select-pane -t "$(pane DECIDE)"

# zoomed while the burn pane is switched on: refresh says it is deferred, once in the log, and moves nothing in
zoom
t "zoomed: deskA is zoomed" zoomed 1
roles 'deska_burn_pane = "on"'
eq "zoomed: refresh prints the deferral" "$DEFER" "$(layout refresh 2>&1 | grep -Fx "$DEFER")"
t "zoomed: the burn pane is not in deskA yet" bash -c '! { [ -n "$1" ] && [ "$(tmux -L "$2" display-message -p -t "$1" "#{window_id}")" = "$3" ]; }' _ "$(burn)" "$FLEET_TMUX_SOCKET" "$(geo DECIDE window_id)"
t "zoomed: still zoomed" zoomed 1
eq "zoomed: one log line" 1 "$(log_count)"
layout refresh >/dev/null 2>&1
eq "zoomed: a second refresh adds no log line" 1 "$(log_count)"

# unzoom: the burn pane joins on the left, ROUTE hidden (the default), the log note cleared
zoom
t "unzoomed: the burn pane joins deskA" await_geometry in_deska "$(burn)"
t "unzoomed: ROUTE in hidden-route (the default)" await_geometry test "$(geo ROUTE window_name)" = hidden-route
eq "unzoomed: the zoomed note option is cleared" "" "$(sopt @fleet-desk-layout-zoomed)"

# swap-route while zoomed: the deferral, no flag flip, the swap applies after the unzoom
shown_before=$(sopt @fleet-desk-route-shown)
zoom
eq "zoomed swap: swap-route prints the deferral" "$DEFER" "$(layout swap-route 2>&1)"
eq "zoomed swap: the route-shown flag is left as is" "$shown_before" "$(sopt @fleet-desk-route-shown)"
eq "zoomed swap: the swap waits as pending" 1 "$(sopt @fleet-desk-route-swap-pending)"
t "zoomed swap: ROUTE has not moved" test "$(geo ROUTE window_name)" = hidden-route
t "zoomed swap: still zoomed" zoomed 1
zoom
t "after the unzoom: ROUTE is in deskA" await_geometry in_deska "$(pane ROUTE)"
t "after the unzoom: the burn pane in hidden-burn" await_geometry test "$(pgeo "$(burn)" window_name)" = hidden-burn
eq "after the unzoom: the flag now says ROUTE is shown" 1 "$(sopt @fleet-desk-route-shown)"
eq "after the unzoom: nothing pending" "" "$(sopt @fleet-desk-route-swap-pending)"

# two swaps while zoomed cancel out: nothing moves after the unzoom
zoom
layout swap-route >/dev/null 2>&1
eq "two zoomed swaps: the second cancels the first" "deferred: deskA is zoomed; the pending swap is cancelled" "$(layout swap-route 2>&1)"
eq "two zoomed swaps: nothing pending" "" "$(sopt @fleet-desk-route-swap-pending)"
zoom
layout refresh >/dev/null 2>&1
t "two zoomed swaps: ROUTE stays in deskA after the unzoom" await_geometry in_deska "$(pane ROUTE)"
eq "focus on DECIDE throughout" "$(pane DECIDE)" "$(focus)"

echo "$FAILS failure(s)"
[ "$FAILS" = 0 ]
