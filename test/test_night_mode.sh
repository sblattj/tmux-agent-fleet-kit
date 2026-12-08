#!/usr/bin/env bash
# Issue #269: `fleet night on|off|status`. On turns the night desks off (#268; default WATCH LEARN LISTEN OUTBOX,
# roles.toml night_desks), parks each idle pr-loop lane (a busy one, with a young unread message, stays up) and turns
# WATCH, LEARN and LISTEN auto off after saving them. A message to a night-parked lane is held, with no reopen. Every
# roster model stays as it was. Off brings back exactly what on took down, on their own session ids, and restores auto;
# a desk turned off by hand before night stays off. ROUTE, DECIDE and AUTH can't be night desks; on/off are ROUTE or
# the human only. Real `fleet desks up` and `fleet launch` on a private tmux server with a stub claude, temp state and
# homes. NIGHT_TEST_KIT runs another tree (the red run against main). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${NIGHT_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
LC=$KIT/bin/fleet-lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/night.XXXXXX")
export FLEET_TMUX_SOCKET=night-$$
export FLEET_TMUX_SESSION=ngt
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
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN FLEET_COST_MODE FLEET_NOW
export FLEET_PARK_CC_GAP=0.1  # issue #290: night's parks send their two C-c 0.1 s apart, not 1 s (the stub needs no gap)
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

# the old night desks on 0.x, OUTBOX on 1.x; ND one of them, HAND the desk turned off by hand
case $(cat "$KIT/VERSION") in
  0.*) NIGHT="WATCH LEARN LISTEN OUTBOX" ND=WATCH HAND=BROWSE UP="ROUTE DECIDE AUTH WATCH LEARN BROWSE LISTEN OUTBOX" ;;
  *) NIGHT=OUTBOX ND=OUTBOX HAND=INBOX UP="ROUTE DECIDE AUTH OUTBOX INBOX" ;;
esac
old() { [ "$ND" = WATCH ]; }
FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }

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
cat > "$T/bin/fleetnp" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = reopen ]; then exec "$FLEET" "\$@" --no-proof; fi
exec "$FLEET" "\$@"
EOF
chmod +x "$T/bin/fleetnp"
R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
st() { local v; v=$(rget "$1" status); printf "%s" "${v:-live}"; }
alive() { [ -n "$1" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$1 0"; }
models() { jq -c 'to_entries | map({(.key): .value.model}) | add' "$R"; }
autotext() { "$FLEET" auto status "$1" --json | jq -r '.desks[0].on'; }

out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
t "setup: desks up (stub claude) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for n in loopA loopB plain; do
  out=$("$FLEET" launch --no-proof --dir "$W" "$n" prompt "work" 2>&1) || printf '    %s\n' "$out"
done
for n in $UP loopA loopB plain; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$n" session_id).jsonl"
done
# two pr-loop lanes, both waiting on us; loopB has a fresh unread message, so it is busy
printf '{"loops": {"o/r#1": {"lane": "loopA", "state": "waiting-on-us"}, "o/r#2": {"lane": "loopB", "state": "waiting-on-us"}}}\n' \
  > "$FLEET_STATE/pr-loops.json"
mkdir -p "$FLEET_STATE/inbox"
printf '{"id":"m1","at":"%s","from":"ROUTE","to":"loopB","text":"new review"}\n' \
  "$(python3 -c 'import time;print(time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()))')" > "$FLEET_STATE/inbox/loopB.jsonl"
ASID=$(rget loopA session_id); WSID=$(rget $ND session_id)
M0=$(models)
old && eq "control: WATCH auto on before night" true "$(autotext watch)"
# $HAND turned off by hand first: night must not bring it back
out=$("$FLEET" desks off $HAND --no-compact 2>&1) || printf '    %s\n' "$out"

# ---- guards
out=$(FLEET_ROLE=worker "$FLEET" night on 2>&1); rc=$?
t "a worker can't turn night on" bash -c '[ "$1" != 0 ]' _ "$rc"
out=$(FLEET_ROLE=worker "$FLEET" night status 2>&1); rc=$?
t "a worker may read night status" test $rc -eq 0
for d in ROUTE DECIDE AUTH; do
  out=$("$FLEET" night on --desks "$d" --no-compact 2>&1); rc=$?
  t "night on --desks $d is refused" bash -c '[ "$1" != 0 ]' _ "$rc"
done
eq "the refusals changed nothing ($ND live)" live "$(st $ND)"
printf 'night_desks = ["WATCH", "DECIDE"]\n' > "$T/bad.toml"
out=$(FLEET_ROLES_FILE=$T/bad.toml "$FLEET" roles check 2>&1); rc=$?
t "roles check refuses DECIDE in night_desks" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q night_desks' _ "$rc" "$out"
printf 'night_desks = ["WATCH", "LISTEN"]\nnight_lane_idle = "20m"\n' > "$T/good.toml"
out=$(FLEET_ROLES_FILE=$T/good.toml "$FLEET" roles check 2>&1); rc=$?
t "roles check accepts night_desks and night_lane_idle" test $rc -eq 0 || printf '    %s\n' "$out"
out=$("$FLEET" night on --dry-run --no-compact 2>&1); rc=$?
t "night on --dry-run exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "dry run changed nothing ($ND live)" live "$(st $ND)"

# ---- on (the clock 20 minutes ahead, so the pr-loop lanes have been quiet past the 15m default)
out=$(FLEET_NOW=$(( $(date +%s) + 1200 )) "$FLEET" night on --no-compact 2>&1); rc=$?
t "night on exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for d in $NIGHT; do
  eq "night: $d parked" parked "$(st "$d")"
  eq "night: $d is off by night" night "$(jq -r --arg d "$d" '.[$d].by // ""' "$FLEET_STATE/desks-off.json")"
done
for d in ROUTE DECIDE AUTH; do t "night: $d still live" alive "$(rget "$d" pane)"; done
eq "night: the idle pr-loop lane loopA is parked" parked "$(st loopA)"
eq "night: loopA carries the nightParked stamp" true "$(rget loopA nightParked)"
eq "night: the busy pr-loop lane loopB stays live" live "$(st loopB)"
t "night on says why loopB stayed up" has "$out" "loopB"
eq "night: a lane with no pr-loop stays live" live "$(st plain)"
old && eq "night: WATCH auto off" false "$(autotext watch)"
old && eq "night: LISTEN auto off" false "$(autotext listen)"
eq "night: every model unchanged" "$M0" "$(models)"
out=$("$FLEET" night status --json 2>&1)
eq "status --json: on" true "$(printf '%s' "$out" | jq -r .on)"
eq "status --json: the lanes night parked" '["loopA"]' "$(printf '%s' "$out" | jq -c .lanes)"
t "fleet ls shows night mode on" has "$("$FLEET" ls 2>&1)" "night mode: on"
out=$(FLEET_BIN=$T/bin/fleetnp FLEET_NAME=ROUTE "$FLEET" send loopA "CI went green" 2>&1); rc=$?
t "a message to the night-parked loopA exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "the send result says it is held for the night" has "$out" "held for the night"
eq "the message did not reopen loopA" parked "$(st loopA)"

# ---- off
rm -f "$T/argv/$ND" "$T/argv/loopA"
out=$("$FLEET" night off --no-proof 2>&1); rc=$?
t "night off exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "night off points loopA at the message held overnight" has "$out" "loopA reopened on its own session; 1 queued"
t "loopA's inbox has the NIGHT-OFF pointer" grep -q NIGHT-OFF "$FLEET_STATE/inbox/loopA.jsonl"
for i in $(seq 1 50); do [ -s "$T/argv/$ND" ] && [ -s "$T/argv/loopA" ] && break; sleep 0.2; done
for d in $NIGHT loopA; do
  eq "morning: $d live" live "$(st "$d")"
  t "morning: $d has a live pane" alive "$(rget "$d" pane)"
done
t "morning: $ND resumed its own session" grep -qx -- "$WSID" "$T/argv/$ND"
t "morning: loopA resumed its own session" grep -qx -- "$ASID" "$T/argv/loopA"
eq "morning: loopA stamp cleared" false "$(jq -r .loopA.nightParked "$R")"
eq "morning: $HAND (off by hand) stays off" parked "$(st $HAND)"
eq "morning: desks-off.json keeps only $HAND" "[\"$HAND\"]" "$(jq -c 'keys' "$FLEET_STATE/desks-off.json")"
old && eq "morning: WATCH auto back on" true "$(autotext watch)"
old && eq "morning: LISTEN auto back on" true "$(autotext listen)"
eq "morning: night status off" false "$("$FLEET" night status --json | jq -r .on)"
eq "morning: every model unchanged" "$M0" "$(models | jq -c '.')"
t "decisions log has night rows" bash -c 'grep -q "\"kind\": \"night\"" "$1"' _ "$FLEET_STATE/decisions-log.jsonl"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
