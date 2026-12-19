#!/usr/bin/env bash
# Issue #674: the adaptive desk layout lives in tmux session options, which die with the tmux server. After the
# server is lost and rebuilt, fleet desks up (what fleet restore and fleet desks restart run) and fleet restore with
# every desk live put the saved layout back from $FLEET_STATE/desk-layout.json and roles.toml deska_burn_pane: the
# options, the status line, the burn pane in deskA, ROUTE in hidden-route and prefix R, with one desk-layout.log
# line saying what came back. A second desks up changes nothing; a disable survives the server loss too.
. "$(dirname "$0")/desks_layout_common.sh"
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/burn.sh" <<'STUB'
#!/bin/sh
echo "burn pane stub"
exec sleep 600
STUB
chmod +x "$T/burn.sh"
export FLEET_BURN_PANE_COMMAND=$T/burn.sh
LOG=$FLEET_STATE/desk-layout.log
SAVED=$FLEET_STATE/desk-layout.json
LAYOUT_PY=$ROOT/lib/fleet_desk_layout.py
sopt() { tm show-options -qv -t "=$FLEET_TMUX_SESSION:" "$1" 2>/dev/null; }
burn() { sopt @fleet-desk-burn-pane; }
bgeo() { tm display-message -p -t "$(burn)" "#{$1}"; }
burn_in_deska() { [ -n "$(burn)" ] && [ "$(bgeo window_id)" = "$(geo DECIDE window_id)" ] && [ "$(bgeo pane_dead)" = 0 ]; }
route_hidden() { hidden ROUTE && [ "$(geo ROUTE window_name)" = hidden-route ]; }
# the whole listing: tmux 3.7c prints nothing for any filtered `list-keys -T prefix R` (#810)
key() { tm list-keys 2>/dev/null | python3 "$ROOT/lib/fleet_tmux_keys.py" prefix R; }
burn_count() { tm list-panes -a -F '#{pane_dead} #{pane_start_command}' | grep -c "^0 .*burn.sh"; }
lines() { [ -f "$LOG" ] && grep -c 'enable (' "$LOG" || echo 0; }
saved_value() { jq -r '.layout // ""' "$SAVED" 2>/dev/null; }
new_server() { # the tmux server is lost (every pane with it) and a new one starts on the same socket
  kill_own_tmux "$FLEET_TMUX_SOCKET" || return 1
  reap_run_procs "$T"
  tm -f "$T/tmux.conf" start-server
  # a rebuilt server has some session (the human's own tmux); on a server with no session at all desks up reports
  # the old roster desks as already live and starts none (as on main before #674; not traced here)
  tm new-session -d -s scratch -x 170 -y 38
}
layout_back() { # what fleet desks layout enable brought back by hand in #674
  eq "$1: @fleet-desk-layout on" 1 "$(sopt @fleet-desk-layout)"
  eq "$1: the adaptive status line" '#{@fleet-desk-layout-summary}' "$(sopt status-right)"
  t "$1: the burn pane runs in deskA" await_geometry burn_in_deska
  t "$1: ROUTE is in its own hidden-route window" await_geometry route_hidden
  t "$1: AUTH is hidden" await_geometry hidden AUTH
  t "$1: prefix R runs swap-route" bash -c 'printf "%s" "$1" | grep -q swap-route' _ "$(key)"
}

printf 'deska_burn_pane = "on"\n' > "$FLEET_CONFIG_DIR/roles.toml"
eq "saved: no file and the burn switch on asks for the layout" "1" "$(python3 "$LAYOUT_PY" saved | cut -f1)"
eq "saved: no file and no switch asks for nothing" "" \
  "$(FLEET_ROLES_FILE=$T/none.toml python3 "$LAYOUT_PY" saved | cut -f1)"

# server 1: the layout on with the burn pane, as the human had it
FLEET_DESK_LAYOUT=1 up >/dev/null || exit 1
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
layout refresh || exit 1
layout_back "server 1"
eq "server 1: desk-layout.json says on" on "$(saved_value)"

# the server is lost; desks up on the new one (fleet restore and fleet desks restart run it)
new_server || { echo "FAIL could not start a new tmux server"; exit 1; }
eq "new server: no layout options left" "" "$(sopt @fleet-desk-layout)"
before=$(lines)
up >/dev/null || exit 1
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
layout_back "desks up on a new server"
eq "desks up on a new server: one desk-layout.log line" $((before + 1)) "$(lines)"
t "desks up on a new server: the line says what came back and why" \
  grep -q 'enable (desks up on a session without layout options: desk-layout.json says on): reapplied layout options, status line, burn pane, hidden-route, prefix R' "$LOG"

# idempotent: a second desks up keeps it all and logs one line saying so
burn_pane=$(burn) route_pid=$(geo ROUTE pane_pid)
before=$(lines)
up >/dev/null || exit 1
eq "second desks up: the same burn pane" "$burn_pane" "$(burn)"
eq "second desks up: one burn pane" 1 "$(burn_count)"
eq "second desks up: ROUTE keeps its process" "$route_pid" "$(geo ROUTE pane_pid)"
t "second desks up: ROUTE stays hidden" route_hidden
eq "second desks up: one more log line" $((before + 1)) "$(lines)"
t "second desks up: it says nothing was reapplied" bash -c 'tail -1 "$1" | grep -q "already on, nothing reapplied"' _ "$LOG"

# no server at all: desks up starts it; the reason for the log line never lands in the server's environment
kill_own_tmux "$FLEET_TMUX_SOCKET" || exit 1
reap_run_procs "$T"
up >/dev/null 2>&1
tm new-session -d -s scratch2 -x 170 -y 38 2>/dev/null
up >/dev/null || exit 1
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
layout_back "desks up starting the server"
eq "desks up starting the server: no FLEET_DESK_LAYOUT_WHY in the server env" "" \
  "$(tm show-environment -g FLEET_DESK_LAYOUT_WHY 2>/dev/null)"

# a reapply that fails only warns: desks up (and fleet restore after it) goes on
new_server || { echo "FAIL could not start a new tmux server"; exit 1; }
# enable can't open its lock: it fails. #933: the old server's watcher opens the lock (mode a) until its next poll
# sees the server gone, so it can make it a file again between rm and mkdir: retry, bounded, until it is a directory
i=0
until [ -d "$FLEET_STATE/desk-layout.lock" ] && [ ! -L "$FLEET_STATE/desk-layout.lock" ]; do
  [ "$i" -lt 100 ] || { echo "FAIL failing reapply: could not make desk-layout.lock a directory"; exit 1; }
  rm -f "$FLEET_STATE/desk-layout.lock"; mkdir "$FLEET_STATE/desk-layout.lock" 2>/dev/null || sleep 0.1; i=$((i + 1))
done
out=$("$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE,AUTH,INBOX,OUTBOX 2>&1); rc=$?
rmdir "$FLEET_STATE/desk-layout.lock"
eq "failing reapply: desks up exits 0" 0 "$rc"
t "failing reapply: it warns" has "$out" "WARN desk layout not reapplied"
t "failing reapply: desks up still starts the desks" has "$out" "OK desks up"

# a session whose desks came back without the layout (another way than desks up): restore with every desk live
# reapplies it
new_server || { echo "FAIL could not start a new tmux server"; exit 1; }
FLEET_DESK_LAYOUT=0 up >/dev/null || exit 1
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
t "legacy rebuild: ROUTE beside DECIDE" visible ROUTE
eq "legacy rebuild: no layout options" "" "$(sopt @fleet-desk-layout)"
out=$(env -u FLEET_ROLE "$FLEET" restore --no-proof 2>&1)
t "restore, every desk live: says so" has "$out" "every desk is live"
t "restore, every desk live: reapplies the layout" has "$out" "OK desk layout reapplied (desk-layout.json says on)"
layout_back "restore, every desk live"
t "restore, every desk live: the log line names restore" grep -q 'enable (restore, every desk live: desk-layout.json says on): reapplied' "$LOG"

# a disable is the human's choice: it survives the server loss too
layout disable || exit 1
eq "disable: desk-layout.json says off" off "$(saved_value)"
new_server || { echo "FAIL could not start a new tmux server"; exit 1; }
up >/dev/null || exit 1
eq "after a disable, new server: layout left off" "" "$(sopt @fleet-desk-layout)"
eq "after a disable, new server: no burn pane" 0 "$(burn_count)"
t "after a disable, new server: ROUTE beside DECIDE" visible ROUTE
out=$(env -u FLEET_ROLE "$FLEET" restore --no-proof 2>&1)
t "after a disable, restore leaves it off" bash -c '! printf "%s" "$1" | grep -q "desk layout reapplied"' _ "$out"

# fleet doctor: the switch on but the session has no layout is a finding with the fix; on, it is ok
doc() { (cd "$ROOT/lib" && python3 -c 'import json, fleet_doctor as d; print(json.dumps(d.check_desk_layout()))'); }
eq "doctor: layout off with the switch on is a finding" "stale|fleet desks layout enable" \
  "$(doc | jq -r '.[0] | "\(.verdict)|\(.fix)"')"
layout enable >/dev/null 2>&1 || exit 1
tm set-option -t "=$FLEET_TMUX_SESSION:" @fleet-desk-layout 0
eq "doctor: a disabled layout (0) is ok" ok "$(doc | jq -r '.[0].verdict')"
tm set-option -t "=$FLEET_TMUX_SESSION:" @fleet-desk-layout 1
eq "doctor: layout on is ok" ok "$(doc | jq -r '.[0].verdict')"
eq "doctor: no fleet session is ok" ok "$(FLEET_TMUX_SESSION=nosuch doc | jq -r '.[0].verdict')"
eq "doctor: switch off says nothing" "[]" "$(FLEET_ROLES_FILE=$T/none.toml doc)"

echo "$FAILS failure(s)"
[ "$FAILS" = 0 ]
