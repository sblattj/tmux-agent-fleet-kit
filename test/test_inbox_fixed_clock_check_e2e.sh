#!/usr/bin/env bash
# INBOX's fixed clock from the real entry point: `fleet tick --hooks-only` with an INBOX live in a private tmux server,
# a real inbox.toml chat source (a stub command), the real poll and the real mesh send. INBOX was active seconds ago
# (other desks write to it), so the idle rule would not check. A new item found while its turn is open is not typed into
# the turn; the same run sends it once the turn ends. Then nothing new sends nothing, and the preview consumed nothing.
# Temp state and homes, a stub claude. INBOX_CLOCK_KIT runs another tree (a red run). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${INBOX_CLOCK_KIT:-$HERE/..}
T=$(mktemp -d "${TMPDIR:-/tmp}/ifce2e.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=ifce2e-$$ FLEET_TMUX_SESSION=ifce
export FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg FLEET_ROLES_FILE=$T/roles.toml FLEET_COST_MODE=off
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NOW FLEET_INBOX_CONFIG FLEET_TICK_HOOKS_SEND FLEET_TICK_HOOKS_POLL FLEET_TICK_HOOKS_RENEW
mkdir -p "$FLEET_STATE/logs" "$FLEET_STATE/inbox" "$FLEET_CLAUDE_HOME/sessions" "$CODEX_HOME" "$KIRO_HOME" "$FLEET_AGY_HOME" "$FLEET_CONFIG_DIR" "$T/bin" "$T/work"
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
. "$HERE/reap_run_procs.sh"
cleanup() { local rc=$?; kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1; reap_run_procs "$T"; rm -rf "${T:?}"; exit "$rc"; }
trap cleanup EXIT
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
iso() { python3 -c 'import sys,time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(sys.argv[1]))))' "$1"; }

printf '#!/usr/bin/env bash\nprintf "> "\nsleep 600\n' > "$T/bin/claude"; chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
printf '[wake]\ninbox = "cron:5m"\n' > "$FLEET_ROLES_FILE"
printf '#!/bin/sh\ncat "%s/items" 2>/dev/null\nexit 0\n' "$T" > "$T/bin/chat"; chmod +x "$T/bin/chat"
printf '[sources.chat]\ncmd = ["%s/bin/chat"]\n' "$T" > "$FLEET_CONFIG_DIR/inbox.toml"
python3 "$KIT/bin/../lib/fleet_inbox.py" poll --json > "$T/first.out" 2>&1  # INBOX's own first poll

SID=00000000-0000-4000-8000-000000001793
. "$HERE/lane_pane.sh"
P=$(tm new-window -d -P -F '#{pane_id}' -t "$FLEET_TMUX_SESSION:" -n INBOX "$(lane_cmd "$FLEET_STATE" INBOX)")
jq -n --arg p "$P" --arg d "$T/work" --arg s "$SID" \
  '{INBOX: {name:"INBOX",cli:"claude",role:"inbox",mode:"desk",status:"live",pane:$p,session_id:$s,dir:$d,at:"2026-01-01T00:00:00Z"}}' > "$FLEET_STATE/roster.json"
turn() { printf '{"sessionId": "%s", "status": "%s", "statusUpdatedAt": "%s"}\n' "$SID" "$1" "$(iso "$(date +%s)")" > "$FLEET_CLAUDE_HOME/sessions/1.json.t" && mv "$FLEET_CLAUDE_HOME/sessions/1.json.t" "$FLEET_CLAUDE_HOME/sessions/1.json"; }
wakes() { local n; n=$(grep -c 'WAKE (roles.toml wake cron:5m)' "$FLEET_STATE/inbox/INBOX.jsonl" 2>/dev/null); echo "${n:-0}"; }
job() { env -u FLEET_ROLE -u FLEET_NAME "$KIT/bin/fleet" tick --hooks-only; }
# the last check was one slot ago, the last wake 6 min ago, and INBOX was active just now
slot_ago() { jq -n --arg a "$(iso $(($(date +%s) - 300)))" --arg w "$(iso $(($(date +%s) - 360)))" --argjson r "$1" '{INBOX: $w, _inbox_check: {INBOX: {at: $a, refs: $r}}}' > "$FLEET_STATE/wake.json"; }

printf '{"id": "m1", "from": "someone", "chat": "room", "body": "can you look at this please?", "time": "2026-12-15T10:00:00Z"}\n' > "$T/items"
turn busy; slot_ago '[]'
job > "$T/job1.out" 2>&1 &
JOB=$!
for _ in $(seq 1 300); do jq -e '._inbox_check.INBOX.pending' "$FLEET_STATE/wake.json" >/dev/null 2>&1 && break; sleep 0.1; done
eq "the check ran on time while the turn is open, and its wake waits" "1 new" "$(jq -r '._inbox_check.INBOX.pending.why' "$FLEET_STATE/wake.json")"
# a negative needs a window: 5 s (two of the job's looks at the open turn), stopping early if a wake lands
for _ in $(seq 1 50); do [ "$(wakes)" = 0 ] || break; sleep 0.1; done
eq "nothing is sent into the open turn" 0 "$(wakes)"
turn idle; AT=$(date +%s)
for _ in $(seq 1 300); do [ "$(wakes)" = 1 ] && break; sleep 0.1; done
TOOK=$(($(date +%s) - AT))
eq "the same run sends the wake once the turn ends" 1 "$(wakes)"
echo "info: ${TOOK}s after the turn ended"
eq "well before the next run (under 20 s)" yes "$([ "$TOOK" -lt 20 ] && echo yes || echo no)"
wait "$JOB"; eq "the job's run exits 0" 0 "$?"
eq "nothing waits any more" null "$(jq -c '._inbox_check.INBOX.pending' "$FLEET_STATE/wake.json")"
eq "no message text in wake.json or the wake" 0 "$(cat "$FLEET_STATE/wake.json" "$FLEET_STATE/inbox/INBOX.jsonl" | grep -c 'look at this')"

REFS=$(jq -c '._inbox_check.INBOX.refs' "$FLEET_STATE/wake.json")
slot_ago "$REFS"; turn idle
job > "$T/job2.out" 2>&1
eq "the next slot: the same item, not new, no second wake" 1 "$(wakes)"
eq "the checks consumed nothing: INBOX's own poll still shows the item" 1 "$(python3 "$KIT/lib/fleet_inbox.py" poll --json 2>/dev/null | grep -c '"m1"')"

[ "$FAILS" = 0 ] || { echo "FAILS=$FAILS"; for f in first job1 job2; do echo "--- $f"; cat "$T/$f.out"; done; cat "$FLEET_STATE/wake.json"; exit 1; }
echo "ALL PASS"
