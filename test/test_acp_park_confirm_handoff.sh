#!/usr/bin/env bash
# Issue #494, part (4): fleet park and stop while the session is handed off to the native TUI. Exit 1 on any FAIL.
. "$(dirname "$0")/acp_park_confirm_common.sh"

# ---- (4) handed off to the native TUI
export FLEET_CLAUDE_BIN=$HERE/stubs/acp-tui FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent" STUB_ACP_STORE=$T/store-h1
mkdir -p "$STUB_ACP_STORE"; printf 'remember N-1\n' > "$T/h1.txt"; : > "$T/in.txt"
state() { jq -r .state "$A/h1.handoff.json" 2>/dev/null; }
until_state() { local i; for i in $(seq 150); do [ "$(state)" = "$1" ] && return 0; sleep 0.2; done; return 1; }
"$FLEET" launch --no-proof --cli claude --dir "$T" --transport acp h1 prompt "$T/h1.txt" > "$T/h1.out" 2>&1
for i in $(seq 50); do jq -e '.turn == "idle" and .prompts == 1' "$A/h1.status.json" >/dev/null 2>&1 && break; sleep 0.1; done
STUB_TUI_INPUT=$T/in.txt "$FLEET" acp handoff h1 --stop --no-proof > "$T/h1.handoff" 2>&1
t "handoff: control, the TUI has the session" [ "$(state)" = tui ]
sleep 300 & BYSTANDER=$!
python3 "$HERE/../lib/fleet_side.py" start --parent h1 --host codex --pid "$BYSTANDER" > /dev/null
TUI=$(jq -r .pid "$A/h1.handoff.json")
out=$(lane park h1 --no-compact); rc=$?
t "handed off: not OK" [ "$rc:$(row h1)" = 1:live ]; t "handed off: says why" has "$out" "handed off to the native TUI"
out=$(lane park h1 --no-compact --force); rc=$?
t "handed off, --force: not OK either" [ "$rc:$(row h1)" = 1:live ]
t "handed off: the TUI was left alone" runs "$TUI"; t "handed off: the lane's side run was left alone" runs "$BYSTANDER"
out=$(lane stop h1); rc=$?
t "handed off, stop: not OK, says why" bash -c '[ "$1" = 1 ] && printf %s "$2" | grep -qF "handed off to the native TUI"' _ "$rc" "$out"
for how in damaged gone; do
  if [ "$how" = damaged ]; then echo '{"state": "tu' > "$A/h1.handoff.json"; else rm "$A/h1.handoff.json"; fi
  out=$(lane park h1 --no-compact); rc=$?
  t "handoff record $how: park is not OK, says why" bash -c '[ "$1" = 1 ] && printf %s "$2" | grep -qF "handed off to the native TUI"' _ "$rc" "$out"
  t "handoff record $how: the lane's row is still live" [ "$(row h1)" = live ]
  t "handoff record $how: the TUI and the side run were left alone" bash -c 'kill -0 "$1" && kill -0 "$2"' _ "$TUI" "$BYSTANDER"
  out=$(lane reopen h1 --no-proof); rc=$?
  t "handoff record $how: no reopen next to the TUI" bash -c '[ "$1" != 0 ] && printf %s "$2" | grep -qF "handed off to the native TUI"' _ "$rc" "$out"
done
kill "$BYSTANDER"; wait "$BYSTANDER" 2>/dev/null; BYSTANDER=
printf 'exit\n' >> "$T/in.txt"
t "handed off: the host comes back after the TUI" until_state "done"
HPID=$(jq -r .hostPid "$A/h1.status.json"); APID=$(jq -r .agentPid "$A/h1.status.json")
t "after the handoff: control, the host runs" runs "$HPID"
out=$(lane park h1 --no-compact); t "after the handoff: park says OK" has "$out" "OK parked h1"; ended "after the handoff"
# a stop and a park while the handoff starts: it builds its script with $FLEET_BIN, which waits here until both are done
lane reopen h1 --no-proof > "$T/h1.re"; rm -f "$A/h1.handoff.json"
cat > "$T/bin/slowfleet" <<X
#!/usr/bin/env bash
case "\$*" in *--native-script*) : > "$T/building"; for i in \$(seq 300); do [ -e "$T/go" ] && break; sleep 0.1; done ;; esac
exec "$FLEET" "\$@"
X
chmod +x "$T/bin/slowfleet"
FLEET_BIN=$T/bin/slowfleet STUB_TUI_INPUT=$T/in2.txt "$FLEET" acp handoff h1 --stop --no-proof > "$T/h1.handoff2" 2>&1 & L=$!
: > "$T/in2.txt"; for i in $(seq 100); do [ -e "$T/building" ] && break; sleep 0.1; done
t "handoff starts: control, it is at its script" [ -e "$T/building" ]
out=$(lane stop h1); rc=$?
t "handoff starts: stop is not OK, says why" bash -c '[ "$1" != 0 ] && printf %s "$2" | grep -qF "lifecycle command in progress"' _ "$rc" "$out"
out=$(lane park h1 --no-compact); rc=$?
t "handoff starts: park is not OK" [ "$rc:$(row h1)" = 1:live ]
: > "$T/go"; wait "$L"; t "handoff starts: control, the TUI opens" [ "$(state)" = tui ]
echo '[]' > "$A/h1.handoff.json"  # valid JSON, but no record
printf 'exit\n' >> "$T/in2.txt"; t "handoff record is no object: the host comes back after the TUI" until_state "done"
HPID=$(jq -r .hostPid "$A/h1.status.json"); APID=$(jq -r .agentPid "$A/h1.status.json")
out=$(lane park h1 --no-compact); t "handoff starts: park says OK at the end" has "$out" "OK parked h1"; ended "handoff starts, at the end"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
