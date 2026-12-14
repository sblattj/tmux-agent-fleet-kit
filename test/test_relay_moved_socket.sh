#!/usr/bin/env bash
# Issue #723: a relay agent started while the fleet ran on tmux's default socket keeps that pick in its environment
# (FLEET_TMUX_SOCKET empty plus FLEET_TMUX_SOCKET_LEGACY=1, lib/fleet_tmux_socket.py ensure()) and outlives the move
# to the fleet's own -L socket (it is a detached side run, not a pane). Every message it delivered after the move asked
# the old server whether the desk was alive. With some other session on the default socket the desk's pane read as
# gone, so deliver() ran a reopen the launcher refused ("reopen FAILED: already live") and desks up warned it did not
# bring the desk back. Real `fleet desks up` and the real relay receive path (fleet_relay._process -> deliver) run with
# that stale pick, on a private tmux server (-L) and a private TMUX_TMPDIR (so "the default socket" is this test's own),
# with a stub claude, temp state and homes:
#   (a) no default server: a live desk gets the message, the ack says delivered, no reopen, the wake went out;
#   (b) the bug: the default socket holds an unrelated session: the same, no reopen, no FAILED, nothing relaunched;
#   (c) control: a parked lane whose pane is gone is still reopened, on the fleet's own socket.
# RELAY_MOVED_SOCKET_TEST_KIT runs another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${RELAY_MOVED_SOCKET_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/rlmv.XXXXXX")
OWN=rlmv-$$
# the default socket this test can see is its own: never a real one. Short and under /tmp: a socket path over 104
# bytes fails on macOS ("File name too long"), and under run_all TMPDIR (so $T) is long (#746)
TT=$(mktemp -d /tmp/rlmvtm.XXXXXX)
export TMUX_TMPDIR=$TT
export FLEET_TMUX_SOCKET=$OWN
export FLEET_TMUX_SOCKET_NAME=$OWN
export FLEET_TMUX_SESSION=rlmv
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CLAUDE_CONFIG_DIR=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_ROLES_FILE=$T/absent/roles.toml
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_WAKE_SPAWN=0 FLEET_WAKE_QUIET=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN CLAUDECODE
unset FLEET_TMUX_SOCKET_LEGACY FLEET_TMUX_SOCKET_SPLIT FLEET_LANE_TMUX_TMPDIR FLEET_SERVER_TMUX_TMPDIR
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$OWN" || rc=1  # #305: a refused kill fails the test, never leaks silently
  # this test's own "default" server, by its full path under the private TMUX_TMPDIR (never a real one)
  [ -S "$TMUX_TMPDIR/tmux-$(id -u)/default" ] && tmux -S "$TMUX_TMPDIR/tmux-$(id -u)/default" kill-server 2>/dev/null
  reap_run_procs "$T"; rm -rf "${T:?}" "${TT:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$OWN" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"
t "control: TMUX_TMPDIR is this test's own" test "$TMUX_TMPDIR" = "$TT"

cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" >> "$T/argv/\$n"
printf '\342\235\257 '
exec sleep 600
EOF
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
alive() { tm list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$1 0"; }
launches() { [ -f "$T/argv/$1" ] && grep -c -x -- '-n' "$T/argv/$1" || echo 0; }
cat > "$T/bin/fleet-np" <<EOF
#!/usr/bin/env bash
if [ "\$1" = reopen ]; then exec "$FLEET" "\$@" --no-proof; fi
exec "$FLEET" "\$@"
EOF
chmod +x "$T/bin/fleet-np"
# one relay message to lane $1 through the real receive path, run the way a relay agent started before the move runs:
# the old default-socket pick in its environment, already resolved (ensure) and used (a pane snapshot) in-process. Prints "status|detail" (mesh log lines go to $T/relay.err)
relay() {
  env -u FLEET_TMUX_SOCKET FLEET_TMUX_SOCKET_LEGACY=1 FLEET_BIN="$T/bin/fleet-np" KIT="$KIT" \
    python3 - "$1" "$2" "$3" "$4" 2>>"$T/relay.err" <<'PY'
import os, sys
sys.path.insert(0, os.path.join(os.environ["KIT"], "lib"))
import fleet_relay, fleet_mesh, fleet_tmux_socket
# a long-lived agent: it resolved the socket (the old pick) and read panes before this message came
assert fleet_tmux_socket.ensure() == "" and os.environ.get("FLEET_TMUX_SOCKET_LEGACY") == "1"
fleet_mesh.pane_owner().snapshot()
cfg = {"self": {"name": "home"}, "peers": {"otherbox": {"allow": ["ROUTE", "DECIDE"]}}}
st, det = fleet_relay._process(cfg, "otherbox", sys.argv[2],
                               {"to_lane": sys.argv[1], "from_lane": "ROUTE", "text": sys.argv[3],
                                "seq": int(sys.argv[4])})
print("%s|%s" % (st, det.replace("\n", " / ")))
PY
}
setrow() { jq "$1" "$R" > "$R.t" && mv "$R.t" "$R"; }

out=$("$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE 2>&1); rc=$?
t "desks up ROUTE,DECIDE on tmux -L $OWN (stub claude) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for n in ROUTE DECIDE; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$n" session_id).jsonl"
done
PD=$(rget DECIDE pane)
t "DECIDE's pane is alive on tmux -L $OWN" alive "$PD"
eq "DECIDE's row says live" live "$(rget DECIDE status)"
t "control: no default-socket server yet" bash -c '! tmux -L default list-sessions'
n0=$(launches DECIDE)

# ---- (a) no default server
res=$(relay DECIDE m1 "hello a" 1)
echo "    (a) ack: $res"
t "(a) ack status delivered" has "$res" "delivered|"
t "(a) no FAILED" hasnot "$res" "FAILED"
t "(a) no reopen" hasnot "$res" "reopen"
t "(a) the wake went out" has "$res" "wake"
eq "(a) nothing relaunched" "$n0" "$(launches DECIDE)"

# ---- (b) the bug: some other session on the default socket (a bare `tmux` after the move)
tmux -L default -f /dev/null new-session -d -s other -x 80 -y 20 || echo "FAIL could not start the default-socket server"
t "control: the default socket now holds an unrelated session" tmux -L default has-session -t =other
t "control: the fleet session is not on the default socket" bash -c '! tmux -L default has-session -t =rlmv'
res=$(relay DECIDE m2 "hello b" 2)
echo "    (b) ack: $res"
t "(b) ack status delivered" has "$res" "delivered|delivered ROUTE@otherbox -> DECIDE"
t "(b) no FAILED in the ack" hasnot "$res" "FAILED"
t "(b) no reopen in the ack" hasnot "$res" "reopen"
t "(b) the wake went out" has "$res" "wake"
eq "(b) DECIDE's row still live" live "$(rget DECIDE status)"
eq "(b) same pane" "$PD" "$(rget DECIDE pane)"
eq "(b) nothing relaunched" "$n0" "$(launches DECIDE)"
t "(b) the inbox holds the message" grep -qF "hello b" "$FLEET_STATE/inbox/DECIDE.jsonl"

# ---- (c) control: a parked lane whose pane is gone is still reopened, on the fleet's own socket
PR=$(rget ROUTE pane)
tm kill-pane -t "$PR"
setrow '.ROUTE.status = "parked" | .ROUTE.parkedAt = "2026-11-30T10:00:00Z"'
r0=$(launches ROUTE)
res=$(relay ROUTE m30 "hello c" 3)
echo "    (c) ack: $res"
t "(c) the parked lane was reopened" has "$res" "reopened ROUTE"
t "(c) relaunched once" test "$(launches ROUTE)" -gt "$r0"
t "(c) its new pane is on tmux -L $OWN" alive "$(rget ROUTE pane)"
t "(c) nothing landed on the default socket" bash -c '! tmux -L default list-panes -a -F "#{pane_start_command}" | grep -q launch/'

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "FAILS=$FAILS"; echo "--- relay.err"; cat "$T/relay.err"; exit 1; }
