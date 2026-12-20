#!/usr/bin/env bash
# Issue #644: roles.toml deska_burn_pane = "on" puts the burn pane (a stub command here) where ROUTE sits in deskA,
# and ROUTE in its own hidden-route window, live and reachable: fleet attach ROUTE, prefix R and
# fleet desks layout swap-route swap them back. A dead burn pane gives ROUTE its cell back and is not
# started again by the watcher; off, and fleet desks layout disable, put ROUTE back beside DECIDE.
. "$(dirname "$0")/desks_layout_common.sh"
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/burn.sh" <<'STUB'
#!/bin/sh
env | grep '^FLEET_' > "$BURN_ENV_OUT"
echo "burn pane stub"
exec sleep 600
STUB
chmod +x "$T/burn.sh"
# the burn panes are counted by this full path, as a fixed string: the temp folder's own name can hold "burn.sh" (#1006)
BURN_SH=$T/burn.sh
export BURN_ENV_OUT=$T/burn.env
export FLEET_BURN_PANE_COMMAND="BURN_ENV_OUT=$T/burn.env $T/burn.sh"
sopt() { tm show-options -qv -t "$FLEET_TMUX_SESSION" "$1"; }
burn() { sopt @fleet-desk-burn-pane; }
bgeo() { tm display-message -p -t "$(burn)" "#{$1}"; }
burn_in_deska() { [ -n "$(burn)" ] && [ "$(bgeo window_id)" = "$(geo DECIDE window_id)" ] && [ "$(bgeo pane_dead)" = 0 ]; }
route_hidden() { hidden ROUTE && [ "$(geo ROUTE window_name)" = hidden-route ]; }
# the whole listing: tmux 3.7c prints nothing for any filtered `list-keys -T prefix R` (#810)
key() { tm list-keys 2>/dev/null | python3 "$ROOT/lib/fleet_tmux_keys.py" prefix R; }

eq "default command: the info-pane verb every 30s (#659)" "info-pane --watch 30" \
  "$(cd "$ROOT/lib" && env -u FLEET_BURN_PANE_COMMAND python3 -c 'import fleet_desk_layout as l; print(l.burn_command().split("/bin/fleet ")[1])')"

up || exit 1
tm resize-window -t "$(pane DECIDE)" -x 170 -y 38
FLEET_DESK_LAYOUT=1 up || exit 1
# flag off: the adaptive layout as before
t "off: ROUTE shares deskA" visible ROUTE
eq "off: no burn pane" "" "$(burn)"
eq "off: prefix R left unbound" "" "$(key)"

# flag on
printf 'deska_burn_pane = "on"\n' > "$FLEET_CONFIG_DIR/roles.toml"
route_pid=$(geo ROUTE pane_pid)
tm select-window -t "$(pane DECIDE)"
tm select-pane -t "$(pane DECIDE)"
tm send-keys -t "$(pane DECIDE)" -l pending
layout refresh || exit 1
t "on: the burn pane runs in deskA" burn_in_deska
t "on: the burn pane sits left of DECIDE, in ROUTE's spot" test "$(bgeo pane_left)" -lt "$(geo DECIDE pane_left)"
t "on: ROUTE is in its own hidden-route window" route_hidden
eq "on: ROUTE keeps its process" "$route_pid" "$(geo ROUTE pane_pid)"
eq "on: focus stays on DECIDE" "$(pane DECIDE)" "$(focus)"
eq "on: the burn pane gets the focus tint (#717, #726 default)" "bg=#18202e" "$(tm show-options -pqv -t "$(burn)" window-active-style)"
eq "on: DECIDE's pane styles are untouched (#717)" "" "$(tm show-options -p -t "$(pane DECIDE)" | grep -E '^window-(active-)?style ')"
eq "on: focus-events on, on the fleet's own socket (#717)" "on" "$(tm show-options -sqv focus-events)"
t "on: DECIDE keeps 80 columns" test "$(geo DECIDE pane_width)" -ge 80
t "on: the burn command got the fleet's state dir" await_geometry grep -qx "FLEET_STATE=$FLEET_STATE" "$T/burn.env"
t "on: prefix R runs swap-route in this session" bash -c 'printf "%s" "$1" | grep -q swap-route && printf "%s" "$1" | grep -qF "#{session_id},$2}"' _ "$(key)" "$(tm display-message -p -t "=$FLEET_TMUX_SESSION:" '#{session_id}')"
layout refresh || exit 1
eq "on: a second refresh keeps the same burn pane" "1" "$(tm list-panes -a -F '#{pane_current_command} #{pane_start_command}' | grep -cF "$BURN_SH")"

layout show AUTH || exit 1
t "AUTH: shown in deskA" visible AUTH
t "AUTH: sits over the burn pane, in its column" test "$(geo AUTH pane_left)" = "$(bgeo pane_left)" -a "$(geo AUTH pane_top)" -lt "$(bgeo pane_top)"
t "AUTH: ROUTE stays hidden" route_hidden
layout hide AUTH || exit 1

FLEET_DESK_LAYOUT=1 up || exit 1
eq "desks up: deskA (DECIDE's window) stays at index 0" 0 "$(geo DECIDE window_index)"
t "desks up: ROUTE stays hidden and live" route_hidden
t "desks up: the burn pane stays" burn_in_deska
eq "desks up: ROUTE still the same process" "$route_pid" "$(geo ROUTE pane_pid)"

# fleet attach ROUTE lands on ROUTE's pane; prefix R swaps ROUTE back into deskA from that client
python3 - "$FLEET" "$(pane ROUTE)" "$(pane DECIDE)" <<'PYCLIENT'
import os, pty, subprocess, sys, threading, time, fcntl, struct, termios
fleet, route, decide = sys.argv[1:]
tmux = ["tmux", "-L", os.environ["FLEET_TMUX_SOCKET"]]
session = os.environ["FLEET_TMUX_SESSION"]
def tm(*a):
    return subprocess.run([*tmux, *a], text=True, capture_output=True).stdout.strip()
def poll(label, pred):
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if pred():
            print("PASS", label, flush=True); return True
        time.sleep(.15)
    print("FAIL", label, tm("list-clients", "-F", "#{client_name} #{window_name} #{pane_id}"), flush=True); return False
pid, fd = pty.fork()
if pid == 0:
    fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 170, 0, 0))
    os.environ["TERM"] = "xterm-256color"
    os.environ.pop("TMUX", None)
    os.execvp(fleet, [fleet, "attach", "ROUTE"])
def drain():
    while True:
        try:
            if not os.read(fd, 65536): return
        except OSError: return
threading.Thread(target=drain, daemon=True).start()
ok = poll("attach ROUTE: the client lands on ROUTE in hidden-route",
          lambda: tm("list-clients", "-F", "#{window_name} #{pane_id}") == "hidden-route " + route)
os.write(fd, b"\x02R")
ok &= poll("prefix R: ROUTE back in deskA",
           lambda: tm("display-message", "-p", "-t", route, "#{window_id}") == tm("display-message", "-p", "-t", decide, "#{window_id}"))
ok &= poll("prefix R: the client follows ROUTE into deskA", lambda: tm("list-clients", "-F", "#{window_name}") == "deskA")
tm("detach-client", "-s", session)
for _ in range(100):
    if os.waitpid(pid, os.WNOHANG)[0]: break
    time.sleep(.1)
else:
    os.kill(pid, 9); os.waitpid(pid, 0)
sys.exit(0 if ok else 1)
PYCLIENT
[ $? = 0 ] || FAILS=$((FAILS+1))
t "prefix R: the burn pane waits in its own hidden-burn window" test "$(bgeo window_name)" = hidden-burn -a "$(bgeo pane_dead)" = 0
eq "swap-route: says what deskA holds now" "deskA: burn pane (ROUTE in its own window; prefix R swaps back)" "$(layout swap-route)"
t "swap-route: burn pane back in deskA" burn_in_deska
t "swap-route: ROUTE hidden again" route_hidden

# a burn pane that dies gives ROUTE its cell back; only a CLI entry starts a new one
old_burn=$(burn)
kill "$(bgeo pane_pid)"
t "dead burn pane: ROUTE back in deskA" await_geometry visible ROUTE
t "dead burn pane: the watcher starts no new one" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_start_command}" | grep -qF "$2"' _ "$FLEET_TMUX_SOCKET" "$BURN_SH"
layout refresh || exit 1
t "refresh: a new burn pane in deskA" burn_in_deska
t "refresh: it is a new pane" test "$(burn)" != "$old_burn"
t "refresh: ROUTE hidden again" route_hidden

# a prefix R the human bound is left alone
tm unbind-key -T prefix R
tm bind-key -T prefix R display-message mine
layout refresh || exit 1
# some tmux builds pad list-keys columns (bind-key  -T prefix R ..., seen on the macOS CI runner): squeeze blanks
eq "taken key: the human's prefix R stays" "bind-key -T prefix R display-message mine" "$(key | tr -s '[:blank:]' ' ')"
eq "taken key: noted" taken "$(sopt @fleet-desk-burn-key)"
tm unbind-key -T prefix R
layout refresh || exit 1
t "freed key: bound again" bash -c 'printf "%s" "$1" | grep -q swap-route' _ "$(key)"

# switch off: ROUTE back, burn pane ended, key unbound
printf 'deska_burn_pane = "off"\n' > "$FLEET_CONFIG_DIR/roles.toml"
layout refresh || exit 1
t "off again: ROUTE in deskA" visible ROUTE
eq "off again: no burn pane left" 0 "$(tm list-panes -a -F '#{pane_start_command}' | grep -cF "$BURN_SH")"
eq "off again: prefix R unbound" "" "$(key)"
eq "off again: swap-route refuses" 1 "$(layout swap-route >/dev/null 2>&1; echo $?)"
eq "off again: ROUTE keeps its process" "$route_pid" "$(geo ROUTE pane_pid)"

# who may swap: a worker and AUTH are refused, ROUTE's own role is not (the switch is off here, so it fails as "no burn pane")
t "swap-route: a worker is refused" bash -c '! env FLEET_ROLE=worker "$1" desks layout swap-route 2>&1 | grep -q "no burn pane"; ! env FLEET_ROLE=worker "$1" desks layout swap-route >/dev/null 2>&1' _ "$FLEET"
t "swap-route: AUTH is refused" bash -c '! env FLEET_ROLE=auth "$1" desks layout swap-route >/dev/null 2>&1' _ "$FLEET"
t "swap-route: ROUTE gets past the role gate" bash -c 'env FLEET_ROLE=route "$1" desks layout swap-route 2>&1 | grep -qi "burn pane"' _ "$FLEET"

# a burn command that exits at once (today's fleet without the burn-pane verb) leaves ROUTE in deskA
printf 'deska_burn_pane = "on"\n' > "$FLEET_CONFIG_DIR/roles.toml"
auth_left=$(geo AUTH pane_left 2>/dev/null)
for i in 1 2; do
  eq "exiting burn command: refresh $i exits 0" 0 "$(FLEET_BURN_PANE_COMMAND=false "$FLEET" desks layout refresh >/dev/null 2>&1; echo $?)"
  t "exiting burn command: ROUTE in deskA after refresh $i" await_geometry visible ROUTE
  eq "exiting burn command: ROUTE same process after refresh $i" "$route_pid" "$(geo ROUTE pane_pid)"
  t "exiting burn command: DECIDE keeps 80 columns after refresh $i" test "$(geo DECIDE pane_width)" -ge 80
done
eq "exiting burn command: enable exits 0" 0 "$(FLEET_BURN_PANE_COMMAND=false "$FLEET" desks layout enable >/dev/null 2>&1; echo $?)"
t "exiting burn command: ROUTE in deskA after enable" await_geometry visible ROUTE
t "exiting burn command: ROUTE left of DECIDE" test "$(geo ROUTE pane_left)" -lt "$(geo DECIDE pane_left)"
eq "exiting burn command: no hidden-route window left" 0 "$(tm list-windows -t "=$FLEET_TMUX_SESSION" -F '#{window_name}' | grep -c '^hidden-route$')"
eq "exiting burn command: no burn pane left over" 0 "$(tm list-panes -a -F '#{pane_dead} #{pane_start_command}' | grep -c '^0 false')"

# disable with the burn pane on puts ROUTE back beside DECIDE and ends the burn pane
layout show AUTH || exit 1
layout refresh || exit 1
t "before disable: burn pane in deskA" burn_in_deska
t "before disable: AUTH shown" visible AUTH
layout disable || exit 1
t "disable: ROUTE back in deskA" visible ROUTE
t "disable: ROUTE left of DECIDE" test "$(geo ROUTE pane_left)" -lt "$(geo DECIDE pane_left)"
t "disable: AUTH over ROUTE" test "$(geo AUTH pane_left)" = "$(geo ROUTE pane_left)" -a "$(geo AUTH pane_top)" -lt "$(geo ROUTE pane_top)"
eq "disable: the burn pane is ended" 0 "$(tm list-panes -a -F '#{pane_start_command}' | grep -cF "$BURN_SH")"
eq "disable: prefix R unbound" "" "$(key)"
eq "disable: burn options unset" "" "$(sopt @fleet-desk-burn)$(burn)$(sopt @fleet-desk-route-shown)$(sopt @fleet-desk-burn-key)"
eq "disable: ROUTE keeps its process" "$route_pid" "$(geo ROUTE pane_pid)"
tm send-keys -t "$(pane DECIDE)" Enter
received() { tm capture-pane -p -t "$(pane DECIDE)" | grep -qx 'received pending'; }
t "DECIDE kept its pending input through every move" await_geometry received

echo "$FAILS failure(s)"
[ "$FAILS" = 0 ]
