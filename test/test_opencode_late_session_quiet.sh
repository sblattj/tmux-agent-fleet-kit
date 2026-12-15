#!/usr/bin/env bash
# issue #479, quiet-server half: (6) a server that never answers, (8) one unreadable session, (9) a launch again
# while a tick asks the old server. Exit 1 on any FAIL.
. "$(dirname "$0")/opencode_late_session_common.sh"

# ---- (6) a server that never answers (opencode's TUI can stay up blank): the launch says that, not only "no session"
printf '#!/usr/bin/env bash\n# %s\n[ "${1:-}" != --help ] || { echo "--port --agent --model"; exit 0; }\nexec sleep 300\n' "$T" > "$T/bin/opencode-silent"; chmod +x "$T/bin/opencode-silent"
printf 'nobody home\n' > "$T/MUTE.txt"
out=$(FLEET_OPENCODE_BIN=$T/bin/opencode-silent "$FLEET" launch --cli opencode --dir "$W" MUTE prompt "$T/MUTE.txt" 2>&1); rc=$?
t "a silent server: the launch fails and says it never answered" has "$rc $out" "opencode for MUTE never answered on port" || printf '    %s\n' "$out"
t "and that the lane has no session id" has "$out" "MUTE is running with no session id"
eq "and its row holds no id" "1/" "$rc/$(row MUTE session_id)"
out=$(FLEET_OPENCODE_SID_WAIT=1 "$FLEET" park MUTE --no-compact 2>&1); rc=$?
eq "nobody listens on the port of a live lane: park refuses too" "1/live" "$rc/$(row MUTE status)"
out=$(FLEET_OPENCODE_SID_WAIT=1 "$FLEET" park MUTE --no-compact --force 2>&1); rc=$?
eq "and --force parks it" "0/parked" "$rc/$(row MUTE status)"

# ---- (8) two sessions with the lane's prompt, one of them unreadable: still a choice between two
stub '{"OC_STUB_DELAY": "6", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1", "OC_STUB_SAME": "EARLY"}'
printf 'half readable\n' > "$T/HALF.txt"
"$FLEET" launch --cli opencode --no-proof --dir "$W" HALF prompt "$T/HALF.txt" >/dev/null 2>&1
t "control: HALF's session is there" made HALF
printf 'ses_MINE' > "$FLEET_STATE/oc-stall"
"$FLEET" tick >/dev/null 2>&1
eq "the readable one isn't taken for the lane's own" "" "$(row HALF session_id)"
rm -f "$FLEET_STATE/oc-stall"

# ---- (9) the lane is launched again while a tick asks its old server: the old session is not the new launch's
stub '{"OC_STUB_DELAY": "0", "OC_STUB_STATUS": "0"}'
printf 'launched twice\n' > "$T/AGAIN.txt"
"$FLEET" launch --cli opencode --no-proof --dir "$W" AGAIN prompt "$T/AGAIN.txt" >/dev/null 2>&1
t "control: AGAIN's session is there" made AGAIN
tick_locked() { # jq-filter: a tick finds the id while the roster is locked, the filter changes the row, the lock goes
  local i asked=1
  mkdir "$FLEET_STATE/roster.lock.d"; printf '%s\n' "$$" > "$FLEET_STATE/roster.lock.d/pid"
  FLEET_ROSTER_LOCK=mkdir FLEET_ROSTER_LOCK_TIMEOUT=180 "$FLEET" tick >/dev/null 2>"$T/tick.err" & waiter=$!
  for i in $(seq 1 600); do
    if grep -q "/session/ses_MINE$(row AGAIN port)/message" "$FLEET_STATE/oc-gets" 2>/dev/null; then asked=0; break; fi
    kill -0 "$waiter" 2>/dev/null || break
    sleep 0.2
  done
  t "control: the tick read the row and asked the server before the row changes" test "$asked" = 0
  sleep 2
  jq "$1" "$R" > "$R.t" && mv "$R.t" "$R"
  rm -f "$FLEET_STATE/roster.lock.d/pid"; rmdir "$FLEET_STATE/roster.lock.d"
  wait "$waiter"
}
: > "$FLEET_STATE/oc-gets"
tick_locked '.AGAIN.sidSince += 1'
eq "a row launched again meanwhile keeps no id" "" "$(row AGAIN session_id)"
: > "$FLEET_STATE/oc-gets"
tick_locked '.AGAIN.model = "other"'
eq "control: the same launch gets it" "ses_MINE$(row AGAIN port)" "$(row AGAIN session_id)"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
