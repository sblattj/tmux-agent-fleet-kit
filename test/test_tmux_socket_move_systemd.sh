#!/usr/bin/env bash
# own-tmux: real tmux servers on this test's private TMUX_TMPDIR (tmux -L default and tmux -L <own name>), never the host's
# test_tmux_socket_move_systemd.sh: issue #721, `fleet tmux-socket move --apply` run inside a transient systemd user
# unit (systemd-run --user ...) leaves the new tmux server running after the unit exits. Before the fix the server that
# step 5 starts stayed in the unit's control group, and systemd's default KillMode=control-group killed it (and every
# desk) the moment the move's main process exited.
# Real tmux and a real user systemd; the fleet steps are a stub (FLEET_TMUX_SOCKET_MOVE_FLEET): `tmux-socket` runs this
# kit's own code, `restore` starts a real `tmux -L <own> new-session`, `doctor install --json` and `ls` print fixed rows.
#  (1) the move runs to DONE inside the unit, with its five PASS lines (so the server was up while the unit ran)
#  (2) the move says step 5 runs in its own scope
#  (3) once the unit is gone (its cgroup emptied), the new server still holds the session
#  (4) the new server's cgroup is not the unit's; the old default server is gone
#  (5) a failing scope probe (a systemd-run stub on the unit's PATH): exit 1 before step 3, nothing done, the old
#      server still up, no new server
# Skips where there is no user systemd (macOS, a CI runner without a user manager). MOVE_TEST_KIT: run against another
# kit tree (the base) for the red run.
# issue #681: tmux socket tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ]; then
  echo "SKIP test_tmux_socket_move_systemd.sh: needs Linux with a user systemd, and tmux socket tests never run on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # #255: the FLEET_* drop above took run_all's roles.toml shield
unset TMUX TMUX_PANE ZDOTDIR BASH_ENV
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
KIT=$(cd "${MOVE_TEST_KIT:-$SRC}" && pwd -P)
for c in tmux jq systemd-run systemctl; do command -v "$c" >/dev/null || { echo "SKIP no $c"; exit 0; }; done
[ -n "${XDG_RUNTIME_DIR:-}" ] || export XDG_RUNTIME_DIR=/run/user/$(id -u)
if ! timeout 20 systemd-run --user --wait --collect --quiet true >/dev/null 2>&1; then
  echo "SKIP test_tmux_socket_move_systemd.sh: no user systemd here (systemd-run --user --wait true fails)"
  exit 0
fi
T=$(mktemp -d "${TMPDIR:-/tmp}/tsmsd.XXXXXX"); T=$(cd "$T" && pwd -P)
mkdir -p "$T/bin" "$T/state" "$T/h/.config/fleet" "$T/s"
chmod 700 "$T/s"
export HOME=$T/h TMUX_TMPDIR=$T/s
OWN=tsmsd$$
UNIT=tafk-test-tsmsd-$$-$RANDOM
UNIT2=$UNIT-probe
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $2)" ;; esac; }
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  systemctl --user stop "$UNIT.service" "$UNIT2.service" >/dev/null 2>&1
  # only this test's own servers: both by -L name, on this test's private TMUX_TMPDIR (exported above); a leak fails it
  kill_own_tmux "$OWN" default || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

cat > "$T/bin/fleetstub" <<EOF
#!/bin/sh
# stub of the fleet steps the move runs; tmux-socket is the kit's own code, restore starts a real tmux server
case \$1 in
  tmux-socket) exec "$KIT/bin/fleet" "\$@" ;;
  restore) tmux -L "$OWN" new-session -d -s fleet 'sleep 3600' && echo "OK restore done (on $OWN)" ;;
  doctor) echo '{"items":[{"kind":"tmux-socket","name":"the fleet tmux server is on its own socket","verdict":"ok"}]}' ;;
  ls) echo "ROUTE cli=claude mode=desk pane=%1 alive mesh=yes" ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$T/bin/fleetstub"

# the old fleet: a real server on this test's default socket
tmux -L default new-session -d -s fleet 'sleep 3600' || { echo "FAIL could not start the old test server"; exit 1; }
tmux -L default has-session -t =fleet && pass "setup: the old server holds session fleet" || fail "setup: the old server holds session fleet"

# the move, in a transient user service. A service does not inherit this shell's env, so every var goes in by
# --setenv, and the unit's command refuses to run unless TMUX_TMPDIR is this test's own dir (never the host's socket).
timeout 120 systemd-run --user --wait --collect --quiet --unit "$UNIT" \
  --setenv=PATH="$PATH" --setenv=HOME="$T/h" --setenv=TMUX_TMPDIR="$T/s" --setenv=FLEET_STATE="$T/state" \
  --setenv=FLEET_CONFIG_DIR="$T/h/.config/fleet" --setenv=FLEET_TMUX_SESSION=fleet --setenv=FLEET_TMUX_SOCKET_NAME="$OWN" \
  --setenv=FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" --setenv=FLEET_TMUX_SOCKET_MOVE_WAIT=10 \
  --setenv=XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" \
  /bin/bash -c '[ "$TMUX_TMPDIR" = "$1" ] || { echo "REFUSED wrong TMUX_TMPDIR"; exit 99; } >"$1/../out.log" 2>&1
    "$2/bin/fleet" tmux-socket move --apply --yes >"$1/../out.log" 2>&1' _ "$T/s" "$KIT"
urc=$?
out=$(cat "$T/out.log" 2>/dev/null)
printf '%s\n' "$out" | sed 's/^/  | /'
[ "$urc" = 0 ] && pass "(1) the unit exited 0" || fail "(1) the unit exited 0 (got $urc)"
for c in socket old-gone restore doctor ls; do has "(1) PASS $c inside the unit" "$out" "PASS $c:"; done
has "(1) DONE inside the unit" "$out" "DONE the fleet is on tmux -L $OWN"
has "(2) step 5 runs in its own scope" "$out" "step 5 runs in its own scope"

# the unit is gone once its cgroup is empty: what KillMode=control-group would kill is dead by then
gone=0
for _ in $(seq 1 100); do
  st=$(systemctl --user show -p ActiveState --value "$UNIT.service" 2>/dev/null)
  case $st in ''|inactive|failed) gone=1; break ;; esac
  sleep 0.1
done
[ "$gone" = 1 ] && pass "(3) the unit is gone" || fail "(3) the unit is gone (state $st)"
if tmux -L "$OWN" has-session -t =fleet 2>/dev/null; then pass "(3) the new server still holds session fleet after the unit"
else fail "(3) the new server still holds session fleet after the unit (it died with the unit's cgroup)"
fi
spid=$(tmux -L "$OWN" display-message -p '#{pid}' 2>/dev/null)
if [ -n "$spid" ] && [ -r "/proc/$spid/cgroup" ]; then
  scg=$(cat "/proc/$spid/cgroup")
  case $scg in *"$UNIT"*) fail "(4) the new server's cgroup is not the unit's ($scg)" ;; *) pass "(4) the new server's cgroup is not the unit's (${scg##*/})" ;; esac
else
  fail "(4) the new server's cgroup is not the unit's (no server pid)"
fi
tmux -L default has-session -t =fleet 2>/dev/null && fail "(4) the old default server is gone" || pass "(4) the old default server is gone"

# ---- (5) the scope probe fails (a systemd-run stub first on the unit's PATH): the move stops before the kill-server
kill_own_tmux "$OWN" || fail "(5) setup: this test's own server from (3) did not stop"   # back to the old layout
tmux -L default new-session -d -s fleet 'sleep 3600' || fail "(5) setup: could not start the old test server"
mkdir -p "$T/fail"
printf '#!/bin/sh\necho "stub systemd-run: no scope here" >&2\nexit 1\n' > "$T/fail/systemd-run"
chmod +x "$T/fail/systemd-run"
timeout 120 systemd-run --user --wait --collect --quiet --unit "$UNIT2" \
  --setenv=PATH="$T/fail:$PATH" --setenv=HOME="$T/h" --setenv=TMUX_TMPDIR="$T/s" --setenv=FLEET_STATE="$T/state" \
  --setenv=FLEET_CONFIG_DIR="$T/h/.config/fleet" --setenv=FLEET_TMUX_SESSION=fleet --setenv=FLEET_TMUX_SOCKET_NAME="$OWN" \
  --setenv=FLEET_TMUX_SOCKET_MOVE_FLEET="$T/bin/fleetstub" --setenv=FLEET_TMUX_SOCKET_MOVE_WAIT=10 \
  --setenv=XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" \
  /bin/bash -c '[ "$TMUX_TMPDIR" = "$1" ] || { echo "REFUSED wrong TMUX_TMPDIR"; exit 99; } >"$1/../out5.log" 2>&1
    "$2/bin/fleet" tmux-socket move --apply --yes >"$1/../out5.log" 2>&1' _ "$T/s" "$KIT"
urc=$?
out=$(cat "$T/out5.log" 2>/dev/null)
printf '%s\n' "$out" | sed 's/^/  | /'
[ "$urc" != 0 ] && pass "(5) the unit failed (exit $urc)" || fail "(5) the unit failed (got exit 0)"
has "(5) names the failing scope probe" "$out" "--scope fails (stub systemd-run: no scope here)"
has "(5) nothing done" "$out" "Nothing done."
has "(5) names the way out" "$out" "FLEET_TMUX_SOCKET_MOVE_SCOPE=off is enough"
case $out in *"step 3"*) fail "(5) stopped before step 3 (step 3 ran)" ;; *) pass "(5) stopped before step 3" ;; esac
tmux -L default has-session -t =fleet 2>/dev/null && pass "(5) the old default server still holds session fleet" \
  || fail "(5) the old default server still holds session fleet"
tmux -L "$OWN" has-session -t =fleet 2>/dev/null && fail "(5) no new server" || pass "(5) no new server"

if [ "$fails" = 0 ]; then echo "ALL PASS"; else echo "$fails FAIL"; fi
[ "$fails" = 0 ]
