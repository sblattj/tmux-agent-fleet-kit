#!/usr/bin/env bash
# Q105 stall park in bin/fleet-lifecycle (LANDER-NOTES-fd-p4-probe.md patch 2): a live probe lane whose pane has
# shown no progress for 10 min gets action park-stalled in `fleet tick --json` and is listed by `fleet cleanup`.
# An open claude turn counts for 20 min without new output (#493).
# Controls that must differ: the same lane at 9 min, a worker lane at the same age, a parked probe.
# Needs tmux; uses a private tmux socket and a temp FLEET_STATE, never the real fleet. Launches no lane.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
pass=0 fail=0
ok() { if [ "$1" = "$2" ]; then echo "PASS $3"; pass=$((pass+1)); else echo "FAIL $3 (want $2, got $1)"; fail=$((fail+1)); fi; }
command -v tmux >/dev/null || { echo "SKIP no tmux"; exit 0; }
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NOW FLEET_PARK_WAIT  # a lane running this test has them set
export FLEET_STATE=$(mktemp -d) FLEET_TMUX_SOCKET=fd-p4-stall-$$ FLEET_TMUX_SESSION=fd-p4-stall-$$
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$FLEET_STATE"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_CLAUDE_HOME=$(mktemp -d) CODEX_HOME=$(mktemp -d) KIRO_HOME=$(mktemp -d) FLEET_AGY_HOME=$(mktemp -d)
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$FLEET_STATE"; rm -rf "$FLEET_STATE"
  exit "$rc"
}
trap cleanup EXIT
. "$(dirname "$0")/lane_pane.sh"
tmux -L "$FLEET_TMUX_SOCKET" new-session -d -s "$FLEET_TMUX_SESSION" -n p "$(lane_cmd "$FLEET_STATE" probe-1)"
tmux -L "$FLEET_TMUX_SOCKET" new-window -t "$FLEET_TMUX_SESSION" -n w "$(lane_cmd "$FLEET_STATE" worker-1)"
tmux -L "$FLEET_TMUX_SOCKET" new-window -t "$FLEET_TMUX_SESSION" -n q "$(lane_cmd "$FLEET_STATE" probe-2)"
panes=($(tmux -L "$FLEET_TMUX_SOCKET" list-panes -s -t "$FLEET_TMUX_SESSION" -F '#{pane_id}'))
act=$(tmux -L "$FLEET_TMUX_SOCKET" display -p -t "${panes[0]}" '#{window_activity}')
cat > "$FLEET_STATE/roster.json" <<EOF
{"probe-1": {"cli": "opencode", "role": "probe", "status": "live", "pane": "${panes[0]}"},
 "worker-1": {"cli": "opencode", "role": "worker", "status": "live", "pane": "${panes[1]}"},
 "probe-2": {"cli": "opencode", "role": "probe", "status": "parked", "pane": "${panes[2]}"}}
EOF
action() { FLEET_NOW=$1 "$ROOT/bin/fleet" tick --json | python3 -c "import json,sys; d=json.load(sys.stdin); d=d.get('lanes', d) if isinstance(d, dict) else d; print([x['action'] for x in d if x['name']=='$2'][0])"; }
ok "$(action $((act + 601)) probe-1)" park-stalled "probe idle 10m01s -> park-stalled"
ok "$(action $((act + 540)) probe-1)" - "control: probe idle 9m -> no action"
ok "$(action $((act + 601)) worker-1)" orchestrator-decides "control: worker at the same age is not park-stalled"
ok "$(action $((act + 601)) probe-2)" - "control: parked probe -> no action"
out=$(FLEET_NOW=$((act + 601)) "$ROOT/bin/fleet" cleanup 2>&1)
ok "$(printf '%s\n' "$out" | grep -c '^  STALLED-PROBE probe-1 ')" 1 "cleanup lists the stalled probe"
ok "$(printf '%s\n' "$out" | grep -c 'STALLED-PROBE worker-1\|STALLED-PROBE probe-2')" 0 "control: cleanup lists no other lane"
ok "$(jq -r '."probe-1".status' "$FLEET_STATE/roster.json")" live "dry cleanup parked nothing (probe-1 still live)"
out=$(FLEET_NOW=$((act + 540)) "$ROOT/bin/fleet" cleanup 2>&1)
ok "$(printf '%s\n' "$out" | grep -c 'STALLED-PROBE')" 0 "control: nothing stalled at 9m"
# #493: a claude probe in an open turn. Its transcript is its output; the status time only moves with the status.
mkdir -p "$FLEET_CLAUDE_HOME/sessions" "$FLEET_CLAUDE_HOME/projects/p"
sid=3c952b2a-4452-4bcf-ac2f-f42157967724
jq --arg s "$sid" '."probe-1".cli = "claude" | ."probe-1".session_id = $s | ."worker-1".cli = "claude" | ."worker-1".session_id = $s' \
  "$FLEET_STATE/roster.json" > "$FLEET_STATE/roster.tmp" && mv "$FLEET_STATE/roster.tmp" "$FLEET_STATE/roster.json"
python3 - "$FLEET_CLAUDE_HOME" "$sid" "$act" <<'EOF_PY'
import json, os, sys
home, sid, act = sys.argv[1], sys.argv[2], int(sys.argv[3])
json.dump({"sessionId": sid, "status": "busy", "statusUpdatedAt": act * 1000}, open(home + "/sessions/1.json", "w"))
open(home + "/projects/p/%s.jsonl" % sid, "w").close()
os.utime(home + "/projects/p/%s.jsonl" % sid, (act, act))
EOF_PY
ok "$(action $((act + 1199)) probe-1)" - "open turn silent for 19m59s goes on"
ok "$(action $((act + 1201)) probe-1)" park-stalled "hung turn: silent for 20m01s -> park-stalled"
python3 -c 'import os, sys; os.utime(sys.argv[1], (int(sys.argv[2]),) * 2)' "$FLEET_CLAUDE_HOME/projects/p/$sid.jsonl" $((act + 3000))
ok "$(action $((act + 3600)) probe-1)" - "control: an hour-long turn with output 10m ago goes on"
# #493: the same open turn through the real `fleet probe stalled`, for a probe row of a live call
python3 -c 'import os, sys; os.utime(sys.argv[1], (int(sys.argv[2]),) * 2)' "$FLEET_CLAUDE_HOME/projects/p/$sid.jsonl" "$act"
mkdir -p "$FLEET_STATE/decide"
echo '{"id": "probe-1", "lane": "probe-1", "target": "acme/widget", "cli": "claude", "status": "running", "startedAt": "2026-01-01T00:00:00Z", "lastSeenAt": null, "liveCall": "3c952b2a-4452-4bcf-ac2f-f42157967724", "callItem": "ci-3c952b2a-1", "callThing": "acme/widget"}' > "$FLEET_STATE/decide/probes.jsonl"
stalled() { FLEET_NOW=$1 FLEET_PROBE_NOW=$1 "$ROOT/bin/fleet" probe stalled --json | jq length; }
ok "$(stalled $((act + 1199)))" 0 "call probe in an open turn silent for 19m59s is not stuck"
ok "$(stalled $((act + 1201)))" 1 "call probe in a hung turn is stuck after 20 min"
# #493: cleanup parks the lane first; the park is no progress, so the probe is stopped in the same run, with one line
stops() { cat "$FLEET_STATE/inbox/DECIDE.jsonl" 2>/dev/null | grep -c CALL-PROBE-STOPPED; }
ok "$(stops)" 0 "control: no stopped line before cleanup --apply"
FLEET_NOW=$((act + 1201)) FLEET_PROBE_NOW=$((act + 1201)) "$ROOT/bin/fleet" cleanup --apply > "$FLEET_STATE/cleanup.log" 2>&1
ok "$(jq -r '."probe-1".status' "$FLEET_STATE/roster.json")" parked "cleanup --apply parked the stuck call probe"
ok "$(jq -r .status "$FLEET_STATE/decide/probes.jsonl")" stalled "its row is stalled"
FLEET_NOW=$((act + 1300)) FLEET_PROBE_NOW=$((act + 1300)) "$ROOT/bin/fleet" probe stalled --apply > /dev/null 2>&1
ok "$(stops)" 1 "DECIDE got one stopped line"
echo "probe stall park: $pass passed, $fail failed"
[ "$fail" = 0 ]
