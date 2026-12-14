#!/usr/bin/env bash
# own-tmux: real tmux servers on this test's private TMUX_TMPDIR (tmux -L <own name>), never the host's
# test_tmux_scope_systemd.sh: issue #725 (after #721). A kit command that starts the fleet's tmux server from inside a
# systemd .service unit (fleet launch, desks up, restore, tick's ensure from a unit or a timer's service) leaves the
# server outside the unit's control group, so it outlives the unit. Before the fix the server forked into the unit and
# systemd's default KillMode=control-group killed it, and every lane in it, when the unit's main process exited.
# Real tmux and a real user systemd, a stub CLI, private state. Each case runs in systemd-run --user --wait --collect:
#  (1) fleet launch --no-proof (bin/fleet tm_new_pane new-session): the server outlives the unit, in its own scope
#  (2) fleet watch live-nudge ensure (fleet_mesh.tmux_new_pane, the path of tick's schedule and account-dialog ensure)
#  (2b) the same with XDG_RUNTIME_DIR and DBUS_SESSION_BUS_ADDRESS dropped (fleet run under env -i in a unit)
#  (3) fleet restore --no-proof of (1)'s goal-active lane once its server is stopped (a mass death): the server and
#      the restored lane are alive after the unit
#  (4) a server already up and a failing systemd-run first on PATH: a new-session still works (no scope is needed)
#  (5) no server and a failing systemd-run first on PATH: "no systemd scope" with the reason, no server, no retry loop
#  (6) FLEET_TMUX_SCOPE=off: the helper's unit and probe print nothing; outside a unit run is the command as is
#  (7) fleet tmux-socket restart --dry-run: the probe runs before anything stops; no scope stops it, the server untouched
# Skips where there is no user systemd (macOS, a CI runner without a user manager). MOVE_TEST_KIT: run against another
# kit tree (the base) for the red run.
# issue #681: tmux socket tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ]; then
  echo "SKIP test_tmux_scope_systemd.sh: needs Linux with a user systemd, and tmux socket tests never run on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # #255: the FLEET_* drop above took run_all's roles.toml shield
unset TMUX TMUX_PANE ZDOTDIR BASH_ENV
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
KIT=$(cd "${MOVE_TEST_KIT:-$SRC}" && pwd -P)
for c in tmux python3 systemd-run systemctl; do command -v "$c" >/dev/null || { echo "SKIP no $c"; exit 0; }; done
[ -n "${XDG_RUNTIME_DIR:-}" ] || export XDG_RUNTIME_DIR=/run/user/$(id -u)
if ! timeout 20 systemd-run --user --wait --collect --quiet true >/dev/null 2>&1; then
  echo "SKIP test_tmux_scope_systemd.sh: no user systemd here (systemd-run --user --wait true fails)"
  exit 0
fi
T=$(mktemp -d "${TMPDIR:-/tmp}/tscsd.XXXXXX"); T=$(cd "$T" && pwd -P)
mkdir -p "$T/s" "$T/h/.config/fleet" "$T/dir" "$T/fail"
chmod 700 "$T/s"
export HOME=$T/h TMUX_TMPDIR=$T/s
OWN=tscsd$$
UNITS=()
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $2)" ;; esac; }
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$? u
  for u in ${UNITS[@]+"${UNITS[@]}"}; do systemctl --user stop "$u.service" >/dev/null 2>&1; done
  # only this test's own server, by -L name, on this test's private TMUX_TMPDIR (exported above); a leak fails it
  kill_own_tmux "$OWN" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

cat > "$T/cli" <<'EOF'
#!/usr/bin/env python3
import sys, time
if sys.argv[1:2] in (["mcp"], ["--version"]): sys.exit(0)
time.sleep(3600)
EOF
chmod +x "$T/cli"
printf '#!/bin/sh\necho "stub systemd-run: no scope here" >&2\nexit 1\n' > "$T/fail/systemd-run"
chmod +x "$T/fail/systemd-run"
"$KIT/bin/fleet-goal" new "$T/g.json" --goal "scope test lane" --report-to ROUTE >/dev/null \
  && "$KIT/bin/fleet-goal" condition "$T/g.json" > "$T/cond.txt" || { echo "FAIL setup: goal file"; exit 1; }

tm() { tmux -L "$OWN" "$@"; }
stop_srv() { kill_own_tmux "$OWN" >/dev/null 2>&1; }
srv_cg() { local p; p=$(tm display-message -p '#{pid}' 2>/dev/null) && [ -r "/proc/$p/cgroup" ] && cut -d: -f3- "/proc/$p/cgroup"; }
in_unit() { # tag path-prefix state cmd...: run cmd in a transient user service with only this test's env; sets out, urc
  local tag=$1 pre=$2 st=$3 unit=tafk-test-tscsd-$$-$1; shift 3
  UNITS+=("$unit")
  timeout 150 systemd-run --user --wait --collect --quiet --unit "$unit" \
    --setenv=PATH="$pre$PATH" --setenv=HOME="$T/h" --setenv=TMUX_TMPDIR="$T/s" --setenv=FLEET_STATE="$st" \
    --setenv=FLEET_CONFIG_DIR="$T/h/.config/fleet" --setenv=FLEET_DIR="$T/dir" --setenv=FLEET_TMUX_SOCKET="$OWN" \
    --setenv=FLEET_TMUX_SESSION=fleet --setenv=FLEET_NO_DESKS=1 --setenv=FLEET_CLAUDE_HOME="$T/h/.claude" \
    --setenv=FLEET_CLAUDE_BIN="$T/cli" --setenv=FLEET_PANE_RETRY_BACKOFF_SCALE=0.01 \
    --setenv=XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" \
    /bin/bash -c '[ "$TMUX_TMPDIR" = "$1" ] || { echo "REFUSED wrong TMUX_TMPDIR" >"$2"; exit 99; }; log=$2; shift 2
      "$@" >"$log" 2>&1' _ "$T/s" "$T/$tag.log" "$@"
  urc=$?
  out=$(cat "$T/$tag.log" 2>/dev/null)
  printf '%s\n' "$out" | tail -3 | sed 's/^/  | /'
  local st2= _i
  for _i in $(seq 1 100); do
    st2=$(systemctl --user show -p ActiveState --value "$unit.service" 2>/dev/null)
    case $st2 in ''|inactive|failed) break ;; esac
    sleep 0.1
  done
}
outlives() { # tag: the server is up after the unit, and its cgroup is not the unit's
  local cg
  if tm has-session 2>/dev/null; then pass "$1: the server is up after the unit ended"
  else fail "$1: the server is up after the unit ended (it died with the unit's cgroup)"; return; fi
  cg=$(srv_cg)
  case $cg in
    *tafk-test-tscsd-*) fail "$1: the server's cgroup is not the unit's ($cg)" ;;
    *.scope) pass "$1: the server runs in its own scope (${cg##*/})" ;;
    *) fail "$1: the server runs in its own scope (cgroup $cg)" ;;
  esac
}

# ---- (1) fleet launch
stop_srv
in_unit launch "" "$T/state" "$KIT/bin/fleet" launch --no-proof --dir "$T/dir" scopea goal "$T/cond.txt"
[ "$urc" = 0 ] && pass "(1) the unit exited 0" || fail "(1) the unit exited 0 (got $urc)"
has "(1) the lane started" "$out" "OK scopea"
outlives "(1) fleet launch"
tm list-panes -a -F '#{window_name} #{pane_dead}' 2>/dev/null | grep -q '^scopea 0$' \
  && pass "(1) the lane's pane is alive after the unit" || fail "(1) the lane's pane is alive after the unit"

# ---- (2) live-nudge ensure, the Python path
stop_srv
in_unit nudge "" "$T/state2" "$KIT/bin/fleet" watch live-nudge ensure
has "(2) live-nudge started" "$out" "started in tmux session fleet-bg"
outlives "(2) fleet watch live-nudge ensure"

# ---- (2b) the same with the unit's bus variables dropped (a caller that runs fleet under env -i): the helper finds
# the user's runtime dir itself
stop_srv
in_unit nobus "" "$T/state2b" env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS "$KIT/bin/fleet" watch live-nudge ensure
has "(2b) live-nudge started with no bus variables" "$out" "started in tmux session fleet-bg"
outlives "(2b) ensure with no XDG_RUNTIME_DIR"

# ---- (3) fleet restore of the lane from (1), its server gone as after a mass death
stop_srv
python3 - "$T/state/roster.json" "$T/h/.claude/projects/scope" <<'EOF'
import json, os, sys
p, proj = sys.argv[1:3]
r = json.load(open(p))
os.makedirs(proj, exist_ok=True)
for v in r.values():  # a real lane's goal is armed in its transcript; the stub CLI writes none
    with open(os.path.join(proj, v["session_id"] + ".jsonl"), "a") as f:
        f.write('{"type":"attachment","timestamp":"2026-01-01T00:00:00Z","attachment":{"type":"goal_status","met":false}}\n')
EOF
in_unit restore "" "$T/state" "$KIT/bin/fleet" restore --no-proof
has "(3) restore done" "$out" "OK restore done"
outlives "(3) fleet restore"
tm list-panes -a -F '#{window_name} #{pane_dead}' 2>/dev/null | grep -q '^scopea 0$' \
  && pass "(3) the restored lane is alive after the unit" || fail "(3) the restored lane is alive after the unit"

# ---- (4) a server already up, no scope possible: a new-session works as before
stop_srv
tm new-session -d -s keep 'sleep 3600' || fail "(4) setup: could not start the server"
in_unit up "$T/fail:" "$T/state4" "$KIT/bin/fleet" watch live-nudge ensure
has "(4) a new-session on a live server needs no scope" "$out" "started in tmux session fleet-bg"
case $out in *"no systemd scope"*) fail "(4) no scope error on a live server" ;; *) pass "(4) no scope error on a live server" ;; esac

# ---- (5) no server, no scope possible: the reason, nothing started, no 30 s retry loop
stop_srv
t0=$(date +%s)
in_unit noscope "$T/fail:" "$T/state5" "$KIT/bin/fleet" watch live-nudge ensure
dt=$(( $(date +%s) - t0 ))
has "(5) names the failing scope" "$out" "no systemd scope: inside the systemd unit tafk-test-tscsd-$$-noscope.service"
has "(5) names the probe's error" "$out" "(stub systemd-run: no scope here)"
has "(5) names the way out" "$out" "FLEET_TMUX_SCOPE=off is enough"
tm has-session 2>/dev/null && fail "(5) no server started" || pass "(5) no server started"
[ "$dt" -lt 20 ] && pass "(5) not retried (${dt}s)" || fail "(5) not retried (took ${dt}s)"

# ---- (7) fleet tmux-socket restart runs the probe before anything stops (--dry-run shows it, changes nothing)
stop_srv
tm new-session -d -s fleet 'sleep 3600' || fail "(7) setup: could not start the fleet server"
pid0=$(tm display-message -p '#{pid}' 2>/dev/null)
in_unit rsno "$T/fail:" "$T/state7" "$KIT/bin/fleet" tmux-socket restart --dry-run
[ "$urc" != 0 ] && pass "(7) restart in a unit with no scope stops" || fail "(7) restart in a unit with no scope stops (exit $urc)"
has "(7) restart names the failing scope" "$out" "(stub systemd-run: no scope here)"
has "(7) restart says the fleet is still up" "$out" "the fleet is still up"
[ "$(tm display-message -p '#{pid}' 2>/dev/null)" = "$pid0" ] && pass "(7) the old server is untouched" || fail "(7) the old server is untouched"
in_unit rsok "" "$T/state7" "$KIT/bin/fleet" tmux-socket restart --dry-run
has "(7) restart in a unit with a scope plans one" "$out" "step 4's server starts in its own scope, systemd-run --user --scope"
has "(7) restart --dry-run changes nothing" "$out" "Dry run: nothing done."

# ---- (6) the switch and the pass-through
got=$(FLEET_TMUX_SCOPE=off bash "$KIT/lib/fleet_tmux_scope.sh" unit; FLEET_TMUX_SCOPE=off bash "$KIT/lib/fleet_tmux_scope.sh" probe)
[ -z "$got" ] && pass "(6) FLEET_TMUX_SCOPE=off: unit and probe print nothing" || fail "(6) FLEET_TMUX_SCOPE=off: unit and probe print nothing (got $got)"
got=$(bash "$KIT/lib/fleet_tmux_scope.sh" run echo -uL x new-session -d)
[ "$got" = "-uL x new-session -d" ] && pass "(6) outside a unit, run is the command as is" || fail "(6) outside a unit, run is the command as is (got $got)"

if [ "$fails" = 0 ]; then echo "ALL PASS"; else echo "$fails FAIL"; fi
[ "$fails" = 0 ]
