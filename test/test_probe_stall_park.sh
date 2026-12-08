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
export FLEET_CLAUDE_BIN=$ROOT/test/stubs/claude FLEET_OPENCODE_BIN=$ROOT/test/stubs/opencode  # a park needs the CLI (#125); CI has none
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
echo '{"id": "probe-1", "lane": "probe-1", "target": "acme/widget", "candidates": ["acme/widget"], "cli": "claude", "status": "running", "startedAt": "2026-01-01T00:00:00Z", "endedAt": null, "tokensIn": null, "tokensOut": null, "found": false, "callId": null, "lastSeenAt": null, "liveCall": "3c952b2a-4452-4bcf-ac2f-f42157967724", "callItem": "ci-3c952b2a-1", "callThing": "acme/widget"}' > "$FLEET_STATE/decide/probes.jsonl"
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
# #493: cleanup lists a stalled probe, and then the second tick, which `fleet probe stalled --apply` runs, fails
for n in probe-3 probe-4; do
  tmux -L "$FLEET_TMUX_SOCKET" new-window -t "$FLEET_TMUX_SESSION" -n "$n" "$(lane_cmd "$FLEET_STATE" "$n")"
done
pane3=$(tmux -L "$FLEET_TMUX_SOCKET" display -p -t "$FLEET_TMUX_SESSION:probe-3" '#{pane_id}')
pane4=$(tmux -L "$FLEET_TMUX_SOCKET" display -p -t "$FLEET_TMUX_SESSION:probe-4" '#{pane_id}')
act=$(tmux -L "$FLEET_TMUX_SOCKET" display -p -t "$pane4" '#{window_activity}')
sid3=4c952b2a-4452-4bcf-ac2f-f42157967724
: > "$FLEET_CLAUDE_HOME/projects/p/$sid3.jsonl"
python3 -c 'import os, sys; os.utime(sys.argv[1], (int(sys.argv[2]),) * 2)' "$FLEET_CLAUDE_HOME/projects/p/$sid3.jsonl" $((act + 655))
echo '{"sessionId": "'$sid3'", "status": "busy", "statusUpdatedAt": '$((act + 655))'000}' > "$FLEET_CLAUDE_HOME/sessions/3.json"
jq --arg p3 "$pane3" --arg p4 "$pane4" --arg s "$sid3" \
  '."probe-3" = {cli: "claude", role: "probe", status: "live", pane: $p3, session_id: $s} | ."probe-4" = {cli: "opencode", role: "probe", status: "live", pane: $p4}' \
  "$FLEET_STATE/roster.json" > "$FLEET_STATE/roster.tmp" && mv "$FLEET_STATE/roster.tmp" "$FLEET_STATE/roster.json"
for n in probe-3 probe-4; do
  echo '{"id": "'$n'", "lane": "'$n'", "target": "acme/'$n'", "cli": "claude", "status": "running", "startedAt": "2026-01-01T00:00:00Z", "lastSeenAt": null}'
done > "$FLEET_STATE/decide/probes.jsonl"
cat > "$FLEET_STATE/no-tick" <<EOF_SH
#!/bin/sh
case "\$*" in "tick --json --no-hooks") echo no >> "$FLEET_STATE/no-tick.log"; exit 1 ;; esac
exec "$ROOT/bin/fleet" "\$@"
EOF_SH
chmod +x "$FLEET_STATE/no-tick"
row() { jq -r "select(.id == \"$1\") | .status" "$FLEET_STATE/decide/probes.jsonl"; }
out=$(FLEET_BIN=$FLEET_STATE/no-tick FLEET_NOW=$((act + 660)) FLEET_PROBE_NOW=$((act + 660)) "$ROOT/bin/fleet" cleanup --apply 2>&1)
ok "$(printf '%s\n' "$out" | grep '^  STALLED-PROBE' | tr -s ' ' | cut -d' ' -f3)" probe-4 "cleanup listed only the silent probe"
ok "$(wc -l < "$FLEET_STATE/no-tick.log" | tr -d ' ')" 1 "the second tick ran and failed"
ok "$(row probe-3)" running "the working probe goes on when the second tick fails"
ok "$(printf '%s\n' "$out" | grep -c 'WARN fleet probe stalled --apply failed')" 1 "cleanup says the second tick failed"
ok "$(jq -r '."probe-4".status' "$FLEET_STATE/roster.json") $(row probe-4)" "parked running" "the silent probe's lane is parked and its row is still open"
# a later cleanup finishes the job: the lane is not listed as stalled any more, its open row is
clean() { FLEET_NOW=$((act + $1)) FLEET_PROBE_NOW=$((act + $1)) "$ROOT/bin/fleet" cleanup ${2:+"$2"} 2>&1; }
start4() { FLEET_ROLE=decide FLEET_NAME=DECIDE FLEET_NOW=$((act + 700)) FLEET_PROBE_NOW=$((act + 700)) "$ROOT/bin/fleet" probe start acme/probe-4 2>&1 | grep -o '^BUSY\|^PROBE-REQUEST'; }
ok "$(start4)" BUSY "control: its repo is busy until then"
out=$(FLEET_BIN=$FLEET_STATE/no-tick clean 670 --apply)
ok "$(row probe-3) $(row probe-4)" "running running" "a cleanup whose tick fails again still judges nothing"
out=$(clean 680)
ok "$(printf '%s\n' "$out" | grep -o 'STALLED-PROBE [^ ]*\|OPEN-PROBE [^ ]*')" "OPEN-PROBE probe-4" "a dry cleanup lists only the open row of the parked lane"
ok "$(row probe-4)" running "control: the dry run closed nothing"
out=$(clean 680 --apply)
ok "$(row probe-3) $(row probe-4)" "running stalled" "the next cleanup closes the parked probe's row and the working one goes on"
ok "$(clean 690 | grep -c 'OPEN-PROBE')" 0 "then nothing is left to close"
ok "$(start4)" PROBE-REQUEST "a new probe on that repo starts"
ok "$(jq -r '."probe-3".status' "$FLEET_STATE/roster.json") $(row probe-3)" "live running" "the working probe is still open"
# a silent worker that has the name of an old open probe is no probe: closing another probe's row leaves it alone
tmux -L "$FLEET_TMUX_SOCKET" new-window -t "$FLEET_TMUX_SESSION" -n worker-4 "$(lane_cmd "$FLEET_STATE" probe-4)"
pane4=$(tmux -L "$FLEET_TMUX_SOCKET" display -p -t "$FLEET_TMUX_SESSION:worker-4" '#{pane_id}')
jq --arg p "$pane4" '."probe-4" = {cli: "opencode", role: "worker", status: "live", pane: $p}
  | ."probe-9" = {cli: "opencode", role: "probe", status: "parked", lastActive: 1}' \
  "$FLEET_STATE/roster.json" > "$FLEET_STATE/roster.tmp" && mv "$FLEET_STATE/roster.tmp" "$FLEET_STATE/roster.json"
for n in probe-4 probe-9; do
  echo '{"id": "'$n'", "lane": "'$n'", "target": "acme/'$n'", "cli": "claude", "status": "running", "startedAt": "2026-01-01T00:00:00Z", "lastSeenAt": null}'
done > "$FLEET_STATE/decide/probes.jsonl"
clean 1500 --apply > /dev/null
ok "$(row probe-9)" stalled "control: the open row of the parked probe is closed"
ok "$(jq -r '."probe-4".status' "$FLEET_STATE/roster.json") $(row probe-4)" "live running" "the silent worker named probe-4 is not parked"
# #479: a park that fails leaves the probe's row open, so no second probe starts beside it. Here the lane's CLI is missing
tmux -L "$FLEET_TMUX_SOCKET" new-window -t "$FLEET_TMUX_SESSION" -n probe-5 "$(lane_cmd "$FLEET_STATE" probe-5)"
pane5=$(tmux -L "$FLEET_TMUX_SOCKET" display -p -t "$FLEET_TMUX_SESSION:probe-5" '#{pane_id}')
act=$(tmux -L "$FLEET_TMUX_SOCKET" display -p -t "$pane5" '#{window_activity}')
jq --arg p "$pane5" '."probe-5" = {cli: "opencode", role: "probe", status: "live", pane: $p}' \
  "$FLEET_STATE/roster.json" > "$FLEET_STATE/roster.tmp" && mv "$FLEET_STATE/roster.tmp" "$FLEET_STATE/roster.json"
echo '{"id": "probe-5", "lane": "probe-5", "target": "acme/probe-5", "cli": "opencode", "status": "running", "startedAt": "2026-01-01T00:00:00Z", "lastSeenAt": null}' > "$FLEET_STATE/decide/probes.jsonl"
start5() { FLEET_ROLE=decide FLEET_NAME=DECIDE FLEET_NOW=$((act + 700)) FLEET_PROBE_NOW=$((act + 700)) "$ROOT/bin/fleet" probe start acme/probe-5 2>&1 | grep -o '^BUSY\|^PROBE-REQUEST'; }
out=$(FLEET_OPENCODE_BIN=$FLEET_STATE/none clean 660 --apply)
ok "$(printf '%s\n' "$out" | grep -c 'WARN could not park stalled probe probe-5')" 1 "control: the park of the silent probe fails"
ok "$(jq -r '."probe-5".status' "$FLEET_STATE/roster.json") $(row probe-5)" "live running" "its row stays open"
ok "$(start5)" BUSY "no second probe starts beside it"
clean 680 --apply > /dev/null
ok "$(jq -r '."probe-5".status' "$FLEET_STATE/roster.json") $(row probe-5)" "parked stalled" "once the park works, its row is closed"
echo "probe stall park: $pass passed, $fail failed"
[ "$fail" = 0 ]
