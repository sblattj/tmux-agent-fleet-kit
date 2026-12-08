#!/usr/bin/env bash
# Issue #268: `fleet desks off DESK` and `fleet desks on DESK`. An off desk stays down until `on`: `fleet desks up`
# (with --resume too) and the restore plan leave it down, tick does not count it in `WARN desks down`, `fleet reopen`
# refuses it, and a message to it is written to its inbox and queued with no reopen. `on` brings it back into its own
# window on its own session id and points it at the queued inbox. ROUTE and DECIDE need --yes; only ROUTE or the
# human may flip a desk. Controls: before `off` the same desk is live and a message to a parked desk would reopen it.
# Real `fleet desks up` on a private tmux server with a stub claude, temp state and homes. DESKS_OFF_TEST_KIT runs
# another tree (the red run against main). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${DESKS_OFF_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
LC=$KIT/bin/fleet-lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/dskoff.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=dskoff-$$
export FLEET_TMUX_SESSION=dko
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_TICK_NO_MESH_SCAN=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN FLEET_COST_MODE
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
export FLEET_ROLES_FILE=$T/absent/roles.toml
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

# stub claude (paths baked in: a tmux window does not inherit this shell's env): record argv per lane, then idle
cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n"
printf '> '
sleep 600
EOF
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
# the mesh reopens through FLEET_BIN; --no-proof, since a proofed claude launch pgreps the whole box for a real desk
cat > "$T/bin/fleetnp" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = reopen ]; then exec "$FLEET" "\$@" --no-proof; fi
exec "$FLEET" "\$@"
EOF
chmod +x "$T/bin/fleetnp"
R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
st() { local v; v=$(rget "$1" status); printf "%s" "${v:-live}"; }
winof() { tm display-message -p -t "$1" '#{window_name}' 2>/dev/null; }
alive() { [ -n "$1" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$1 0"; }
tickw() { FLEET_TICK_NO_UNREAD=1 "$LC" tick --no-hooks 2>/dev/null | grep '^WARN desks down' || true; }
plan() { "$LC" restore --dry-run --no-proof 2>&1; }
up_dry() { "$FLEET" desks up --no-proof --dir "$W" --dry-run "$@" 2>&1; }
runs_for() { printf '%s\n' "$1" | grep '^would run' | grep -cw -- "$2"; }

out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
t "setup: desks up (stub claude) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for n in ROUTE DECIDE AUTH OUTBOX; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$n" session_id).jsonl"
done
WSID=$(rget OUTBOX session_id); LSID=$(rget AUTH session_id)
eq "control: OUTBOX live before off" live "$(st OUTBOX)"
eq "control: no desks-down warning with every desk live" "" "$(tickw)"

# ---- guards
out=$(FLEET_ROLE=outbox "$FLEET" desks off AUTH 2>&1); rc=$?
t "a desk other than ROUTE may not turn a desk off" bash -c '[ "$1" != 0 ]' _ "$rc"
eq "refused off left AUTH live" live "$(st AUTH)"
out=$("$FLEET" desks off ROUTE --no-compact 2>&1); rc=$?
t "ROUTE off without --yes is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q -- "--yes"' _ "$rc" "$out"
t "ROUTE still live after the refusal" alive "$(rget ROUTE pane)"
out=$("$FLEET" desks off NOPE 2>&1); rc=$?
t "an unknown desk is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "unknown desk"' _ "$rc" "$out"

# ---- off
WOLD=$(rget OUTBOX pane)
out=$("$FLEET" desks off OUTBOX --why "quiet tonight" --no-compact 2>&1); rc=$?
t "desks off OUTBOX exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "desks off OUTBOX names how to bring it back" has "$out" "fleet desks on OUTBOX"
eq "OUTBOX roster status parked" parked "$(st OUTBOX)"
t "OUTBOX pane is gone" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$WOLD"
eq "OUTBOX keeps its session id" "$WSID" "$(rget OUTBOX session_id)"
eq "desks-off.json records OUTBOX with its why" "quiet tonight" "$(jq -r '.OUTBOX.why // ""' "$FLEET_STATE/desks-off.json" 2>/dev/null)"
t "decisions log has a desks-off row" bash -c 'grep -q "\"kind\": \"desks-off\"" "$1"' _ "$FLEET_STATE/decisions-log.jsonl"
out=$("$FLEET" desks off AUTH --no-compact 2>&1); rc=$?
t "desks off AUTH, a second desk, exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
out=$("$FLEET" desks off OUTBOX --no-compact 2>&1); rc=$?
t "a second off is a no-op that exits 0" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "already off"' _ "$rc" "$out"

# ---- while off
eq "tick: no desks-down warning for the off desks" "" "$(tickw)"
out=$(up_dry)
t "desks up leaves OUTBOX down and says why" has "$out" "OUTBOX off (fleet desks off): fleet desks on OUTBOX brings it back"
eq "desks up plans no launch for OUTBOX" 0 "$(runs_for "$out" OUTBOX)"
eq "desks up plans no launch for AUTH" 0 "$(runs_for "$out" AUTH)"
out=$(up_dry --resume --only OUTBOX)
eq "desks up --resume --only OUTBOX plans no launch" 0 "$(runs_for "$out" OUTBOX)"
out=$(plan)
t "restore plan skips the off OUTBOX" bash -c 'printf "%s\n" "$1" | grep -q "^OUTBOX  skip  desk off (fleet desks off)"' _ "$out"
out=$("$FLEET" desks status 2>&1)
t "desks status: OUTBOX off since" bash -c 'printf "%s\n" "$1" | grep -q "^OUTBOX  *off since"' _ "$out"
out=$("$FLEET" desks restart OUTBOX --no-proof --dry-run 2>&1); rc=$?
t "fleet desks restart OUTBOX is refused and names desks on" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "fleet desks on OUTBOX"' _ "$rc" "$out"
out=$("$FLEET" reopen OUTBOX --no-proof 2>&1); rc=$?
t "fleet reopen OUTBOX is refused and names desks on" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "fleet desks on OUTBOX"' _ "$rc" "$out"
out=$(FLEET_BIN=$T/bin/fleetnp FLEET_NAME=ROUTE "$FLEET" send OUTBOX "new review request" 2>&1); rc=$?
t "a message to the off OUTBOX exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "the send result says OUTBOX is off and queued" has "$out" "OUTBOX is off (fleet desks off): queued"
eq "the message did not reopen OUTBOX" parked "$(st OUTBOX)"
eq "the message is in OUTBOX's inbox" 1 "$(grep -c 'new review request' "$FLEET_STATE/inbox/OUTBOX.jsonl" 2>/dev/null)"

# ---- on
rm -f "$T/argv/OUTBOX"
out=$("$FLEET" desks on OUTBOX --no-proof 2>&1); rc=$?
t "desks on OUTBOX exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for i in $(seq 1 50); do [ -s "$T/argv/OUTBOX" ] && break; sleep 0.2; done
eq "OUTBOX live again" live "$(st OUTBOX)"
t "OUTBOX has a live pane" alive "$(rget OUTBOX pane)"
eq "OUTBOX is back in window deskC" deskC "$(winof "$(rget OUTBOX pane)")"
t "OUTBOX resumed its own session id" grep -qx -- "$WSID" "$T/argv/OUTBOX"
t "desks on says how many messages wait" has "$out" "1 queued"
eq "desks-off.json no longer has OUTBOX" false "$(jq 'has("OUTBOX")' "$FLEET_STATE/desks-off.json")"
out=$("$FLEET" desks on AUTH --no-proof 2>&1); rc=$?
t "desks on AUTH exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "AUTH live again" live "$(st AUTH)"
out=$("$FLEET" desks on AUTH --no-proof 2>&1); rc=$?
t "on for a desk that is not off is a no-op that exits 0" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "not off"' _ "$rc" "$out"
eq "tick clean again" "" "$(tickw)"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
