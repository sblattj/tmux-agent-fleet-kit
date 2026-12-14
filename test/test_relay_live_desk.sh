#!/usr/bin/env bash
# Issue #357: a relay message (or any message) to a live desk whose roster row says parked and whose recorded pid is
# gone (the agent restarted inside the same pane) ran a reopen the launcher refuses ("already live (pane X)"), so the
# RELAY-ACK said "reopen FAILED" and the desk was never woken. (a) control: row parked, recorded pid live: woken, no
# reopen (#337); (b) the bug: row parked, recorded pid dead, the pane still runs the agent: woken, row healed, the ACK
# says delivered with no FAILED, nothing relaunched; (c) control: row parked, recorded pid dead, the pane holds only a
# bare shell (the agent exited): not woken as live, the reopen still runs. Real `fleet desks up` and the real relay
# receive path (fleet_relay._process -> deliver) on a private tmux server with a stub claude, temp state and homes.
# RELAY_LIVE_DESK_TEST_KIT runs another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${RELAY_LIVE_DESK_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
LC=$KIT/bin/fleet-lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/rldesk.XXXXXX")
export FLEET_TMUX_SOCKET=rldesk-$$
export FLEET_TMUX_SESSION=rld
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
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude (paths baked in: a tmux window does not inherit this shell's env): record argv per lane, then idle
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
launches() { [ -f "$T/argv/ROUTE" ] && grep -c -x -- '-n' "$T/argv/ROUTE" || echo 0; }
# the message's reopen runs $FLEET_BIN; this wrapper adds --no-proof to it (a stub claude has no session to prove)
cat > "$T/bin/fleet-np" <<EOF
#!/usr/bin/env bash
if [ "\$1" = reopen ]; then exec "$FLEET" "\$@" --no-proof; fi
exec "$FLEET" "\$@"
EOF
chmod +x "$T/bin/fleet-np"
export FLEET_BIN=$T/bin/fleet-np
# the result line only (stdout); the mesh log lines go to stderr, into $T/send.err
# one relay message through the real receive path; prints "status|detail" (mesh log lines go to $T/relay.err)
relay() {
  KIT="$KIT" python3 - "$1" "$2" "$3" 2>>"$T/relay.err" <<'PY'
import os, sys
sys.path.insert(0, os.path.join(os.environ["KIT"], "lib"))
import fleet_relay
cfg = {"self": {"name": "home"}, "peers": {"otherbox": {"allow": ["ROUTE"]}}}
st, det = fleet_relay._process(cfg, "otherbox", sys.argv[1],
                               {"to_lane": "ROUTE", "from_lane": "ROUTE", "text": sys.argv[2], "seq": int(sys.argv[3])})
print("%s|%s" % (st, det.replace("\n", " / ")))
PY
}
setrow() { jq "$1" "$R" > "$R.t" && mv "$R.t" "$R"; }
deadpid() { local p; sh -c 'exit 0' & p=$!; wait "$p"; echo "$p"; }

out=$("$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE 2>&1); rc=$?
t "desks up ROUTE,DECIDE (stub claude) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for n in ROUTE DECIDE; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$n" session_id).jsonl"
done
P0=$(rget ROUTE pane)
t "ROUTE's pane is alive" alive "$P0"

# ---- (a) control: parked row, live pane, live recorded pid (#337)
setrow '.ROUTE.status = "parked" | .ROUTE.parkedAt = "2026-11-30T10:00:00Z"'
n0=$(launches)
res=$(relay m1 "hello a" 1)
echo "    (a) ack: $res"
t "(a) ack status delivered" has "$res" "delivered|"
t "(a) no FAILED" hasnot "$res" "FAILED"
eq "(a) row healed to live" live "$(rget ROUTE status)"

# ---- (b) the bug: parked row, live pane still running the agent, recorded pid gone
D=$(deadpid)
t "(b) control: the recorded pid is really gone" bash -c "! kill -0 $D"
setrow ".ROUTE.status = \"parked\" | .ROUTE.parkedAt = \"2026-11-30T10:00:00Z\" | .ROUTE.pid = $D"
res=$(relay m2 "hello b" 2)
echo "    (b) ack: $res"
t "(b) ack status delivered" has "$res" "delivered|delivered ROUTE@otherbox -> ROUTE"
t "(b) no FAILED in the ack" hasnot "$res" "FAILED"
t "(b) no reopen in the ack" hasnot "$res" "reopen"
# the stub never redraws, so the wake typed in (a) may still sit at the cursor and this one defer: a wake still ran
t "(b) the wake path ran (typed, or deferred to an unread inbox line)" has "$res" "wake"
eq "(b) row healed to live" live "$(rget ROUTE status)"
eq "(b) same pane" "$P0" "$(rget ROUTE pane)"
eq "(b) nothing relaunched" "$n0" "$(launches)"
t "(b) the inbox holds the message" grep -qF "hello b" "$FLEET_STATE/inbox/ROUTE.jsonl"

# ---- (c) control: the agent exited, the pane holds only a bare shell: not woken as live, the reopen runs
tm respawn-pane -k -t "$P0" "exec /bin/sh"
shellnow() { tm display-message -p -t "$P0" '#{pane_current_command}' | grep -Eqx -- '-?(sh|bash|zsh|dash|fish)'; }
ok=0; for _ in $(seq 1 50); do shellnow && { ok=1; break; }; sleep 0.1; done  # bounded poll: 5 s
t "(c) control: the pane now runs a bare shell" test "$ok" = 1
D=$(deadpid)
setrow ".ROUTE.status = \"parked\" | .ROUTE.pid = $D"
res=$(relay m30 "hello c" 3)
echo "    (c) ack: $res"
t "(c) a bare-shell pane is not taken for a live desk: the reopen ran" has "$res" "reopen"
eq "(c) and no wake was typed into the shell" 0 "$(tm capture-pane -p -t "$P0" | grep -c 'hello c\|inbox' || true)"

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "FAILS=$FAILS"; exit 1; }
