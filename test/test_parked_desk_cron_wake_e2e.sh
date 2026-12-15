#!/usr/bin/env bash
# Issue #782, from the real entry points: cost mode on (idle_park inbox 15m, wake inbox cron:15m), INBOX live in a
# private tmux server. Tick marks it for park, the real park command parks it and stamps idleParked true, the desks-down
# line stays quiet, and the next due `fleet tick` (hooks on, the real mesh send) sends the parked INBOX its wake, which
# reopens it: the roster row is live again with a pane. Then an INBOX parked before the fix (stamped false) reads
# `INBOX parked by cost mode idle_park` on the desks-down line, not `INBOX missing`.
# Private tmux server, temp state and homes, a stub claude. PDCW_E2E_KIT runs another tree (a red run against an older
# commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${PDCW_E2E_KIT:-$HERE/..}
LC=$KIT/bin/fleet-lifecycle
FIX=$HERE/fixtures/lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/pdcwe2e.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=pdcwe2e-$$
export FLEET_TMUX_SESSION=pdcw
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
export FLEET_PARK_CC_GAP=0.1
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
export FLEET_ROLES_FILE=$T/absent/roles.toml
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN FLEET_COST_MODE
unset FLEET_COST_NOW FLEET_AUTO_NOW FLEET_TICK_HOOKS_SEND FLEET_TICK_HOOKS_RENEW
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
. "$HERE/reap_run_procs.sh"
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

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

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

R=$FLEET_STATE/roster.json
printf '{}\n' > "$R"
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] | if . == null then "" else tostring end' "$R"; }
rset() { jq --arg n "$1" --argjson x "$2" '.[$n] += $x' "$R" > "$R.t" && mv "$R.t" "$R"; }
SID=00000000-0000-4000-8000-000000000782
. "$HERE/lane_pane.sh"
mkwin() { tm new-window -d -P -F '#{pane_id}' -t "$FLEET_TMUX_SESSION:" -n "$1" "$(lane_cmd "$FLEET_STATE" "$1")"; }
iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -r "$1" +%Y-%m-%dT%H:%M:%SZ; }
cp "$FIX/claude-achieved.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$SID.jsonl"
jq --arg p "$(mkwin INBOX)" --arg d "$W" --arg s "$SID" \
  '.INBOX = {name:"INBOX",cli:"claude",role:"inbox",mode:"desk",pane:$p,session_id:$s,port:null,dir:$d,model:"opus",pid:null,at:"2026-01-01T00:00:00Z",idleParked:false}' \
  "$R" > "$R.t" && mv "$R.t" "$R"
printf '{"on": true, "since": "2026-11-30T10:00:00Z", "by": "test", "parts": ["model", "wake", "idle_park", "auto"]}\n' > "$FLEET_STATE/cost-mode.json"
NOW=$(date +%s); IDLE16=$((NOW + 960))

# the park mark: INBOX idle 16 min, its last cron wake 5 min ago (a wake it slept through), so no wake is due this tick
printf '{"INBOX": "%s"}\n' "$(iso $((IDLE16 - 300)))" > "$FLEET_STATE/wake.json"
eq "cost mode on: INBOX idle 16 min, wake not due: tick marks park" park \
  "$(FLEET_NOW=$IDLE16 "$LC" tick --json --no-hooks | jq -r '.[]|select(.name=="INBOX")|.action')"
out=$("$LC" park INBOX --no-compact 2>&1); rc=$?
eq "the park command parks INBOX (exit 0)" 0 "$rc"
eq "INBOX row is parked" parked "$(rget INBOX status)"
eq "the park command stamps INBOX idleParked true" true "$(rget INBOX idleParked)"
# only INBOX runs here, so the other desks read missing; these checks look at INBOX's part of the line
inbox_down() { "$LC" tick --no-hooks 2>/dev/null | grep '^WARN desks down' | grep -o 'INBOX [^);,]*' || true; }
eq "a parked-by-design INBOX is not on the desks-down line" "" "$(FLEET_NOW=$IDLE16 inbox_down)"

# the next due tick, hooks on, the real mesh send: the wake reaches the parked INBOX and reopens it
WAKE_AT=$((IDLE16 + 960))
out=$(FLEET_NOW=$WAKE_AT "$LC" tick 2>&1)
t "the due tick sends the parked INBOX its cron wake" bash -c 'printf "%s\n" "$1" | grep -q "^WAKE INBOX (cron:15m, idle .*, parked: the wake reopens it)$"' _ "$out" \
  || printf '%s\n' "$out" | grep -E 'WAKE|WARN|INBOX' | sed 's/^/    /'
t "the wake is in INBOX's mesh inbox" grep -q "wake cron:15m): run your standing duties" "$FLEET_STATE/inbox/INBOX.jsonl"
t "wake.json records the wake" bash -c 'jq -e --arg t "$1" ".INBOX == \$t" "$2"' _ "$(iso $WAKE_AT)" "$FLEET_STATE/wake.json"
for _ in $(seq 1 100); do [ "$(rget INBOX status)" = live ] && break; sleep 0.2; done
eq "the wake reopened INBOX: roster row live" live "$(rget INBOX status)"
pane=$(rget INBOX pane)
t "the reopened INBOX has a live pane" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id} #{pane_dead}" | grep -qx "$2 0"' _ "$FLEET_TMUX_SOCKET" "$pane"
eq "a reopen stamps idleParked false" false "$(rget INBOX idleParked)"

# an INBOX parked before #782 (the park command never stamped inbox, so the row kept launch's false stamp)
"$LC" park INBOX --no-compact >/dev/null 2>&1
rset INBOX '{"idleParked":false}'
eq "an INBOX parked before the fix is named, not missing" "INBOX parked by cost mode idle_park" "$(inbox_down)"
printf '{"on": false}\n' > "$FLEET_STATE/cost-mode.json"
eq "control: cost mode off, the same row is missing" "INBOX missing" "$(inbox_down)"

[ "$FAILS" -eq 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
[ "$FAILS" -eq 0 ]
