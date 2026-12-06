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
for n in ROUTE DECIDE AUTH WATCH LEARN BROWSE LISTEN OUTBOX; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$n" session_id).jsonl"
done
WSID=$(rget WATCH session_id); LSID=$(rget LISTEN session_id)
eq "control: WATCH live before off" live "$(st WATCH)"
eq "control: no desks-down warning with every desk live" "" "$(tickw)"

# ---- guards
out=$(FLEET_ROLE=watch "$FLEET" desks off LEARN 2>&1); rc=$?
t "a desk other than ROUTE may not turn a desk off" bash -c '[ "$1" != 0 ]' _ "$rc"
eq "refused off left LEARN live" live "$(st LEARN)"
out=$("$FLEET" desks off ROUTE --no-compact 2>&1); rc=$?
t "ROUTE off without --yes is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q -- "--yes"' _ "$rc" "$out"
t "ROUTE still live after the refusal" alive "$(rget ROUTE pane)"
out=$("$FLEET" desks off NOPE 2>&1); rc=$?
t "an unknown desk is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "unknown desk"' _ "$rc" "$out"

# ---- off
WOLD=$(rget WATCH pane)
out=$("$FLEET" desks off WATCH --why "quiet tonight" --no-compact 2>&1); rc=$?
t "desks off WATCH exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "desks off WATCH names how to bring it back" has "$out" "fleet desks on WATCH"
eq "WATCH roster status parked" parked "$(st WATCH)"
t "WATCH pane is gone" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$WOLD"
eq "WATCH keeps its session id" "$WSID" "$(rget WATCH session_id)"
eq "desks-off.json records WATCH with its why" "quiet tonight" "$(jq -r '.WATCH.why // ""' "$FLEET_STATE/desks-off.json" 2>/dev/null)"
t "decisions log has a desks-off row" bash -c 'grep -q "\"kind\": \"desks-off\"" "$1"' _ "$FLEET_STATE/decisions-log.jsonl"
out=$("$FLEET" desks off LISTEN --no-compact 2>&1); rc=$?
t "desks off LISTEN (never idle-parked) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
out=$("$FLEET" desks off WATCH --no-compact 2>&1); rc=$?
t "a second off is a no-op that exits 0" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "already off"' _ "$rc" "$out"

# ---- while off
eq "tick: no desks-down warning for the off desks" "" "$(tickw)"
out=$(up_dry)
t "desks up leaves WATCH down and says why" has "$out" "WATCH off (fleet desks off): fleet desks on WATCH brings it back"
eq "desks up plans no launch for WATCH" 0 "$(runs_for "$out" WATCH)"
eq "desks up plans no launch for LISTEN" 0 "$(runs_for "$out" LISTEN)"
out=$(up_dry --resume --only WATCH)
eq "desks up --resume --only WATCH plans no launch" 0 "$(runs_for "$out" WATCH)"
out=$(plan)
t "restore plan skips the off WATCH" bash -c 'printf "%s\n" "$1" | grep -q "^WATCH  skip  desk off (fleet desks off)"' _ "$out"
out=$("$FLEET" desks status 2>&1)
t "desks status: WATCH off since" bash -c 'printf "%s\n" "$1" | grep -q "^WATCH  *off since"' _ "$out"
out=$("$FLEET" desks restart WATCH --no-proof --dry-run 2>&1); rc=$?
t "fleet desks restart WATCH is refused and names desks on" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "fleet desks on WATCH"' _ "$rc" "$out"
out=$("$FLEET" reopen WATCH --no-proof 2>&1); rc=$?
t "fleet reopen WATCH is refused and names desks on" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "fleet desks on WATCH"' _ "$rc" "$out"
out=$(FLEET_BIN=$T/bin/fleetnp FLEET_NAME=ROUTE "$FLEET" send WATCH "new review request" 2>&1); rc=$?
t "a message to the off WATCH exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "the send result says WATCH is off and queued" has "$out" "WATCH is off (fleet desks off): queued"
eq "the message did not reopen WATCH" parked "$(st WATCH)"
eq "the message is in WATCH's inbox" 1 "$(grep -c 'new review request' "$FLEET_STATE/inbox/WATCH.jsonl" 2>/dev/null)"

# ---- on
rm -f "$T/argv/WATCH"
out=$("$FLEET" desks on WATCH --no-proof 2>&1); rc=$?
t "desks on WATCH exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for i in $(seq 1 50); do [ -s "$T/argv/WATCH" ] && break; sleep 0.2; done
eq "WATCH live again" live "$(st WATCH)"
t "WATCH has a live pane" alive "$(rget WATCH pane)"
eq "WATCH is back in window deskB" deskB "$(winof "$(rget WATCH pane)")"
t "WATCH resumed its own session id" grep -qx -- "$WSID" "$T/argv/WATCH"
t "desks on says how many messages wait" has "$out" "1 queued"
eq "desks-off.json no longer has WATCH" false "$(jq 'has("WATCH")' "$FLEET_STATE/desks-off.json")"
out=$("$FLEET" desks on LISTEN --no-proof 2>&1); rc=$?
t "desks on LISTEN exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "LISTEN live again" live "$(st LISTEN)"
out=$("$FLEET" desks on LISTEN --no-proof 2>&1); rc=$?
t "on for a desk that is not off is a no-op that exits 0" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "not off"' _ "$rc" "$out"
eq "tick clean again" "" "$(tickw)"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
