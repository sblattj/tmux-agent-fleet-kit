#!/usr/bin/env bash
# Issue #494: fleet park does not say OK while the lane's host or agent runs: when the lane is already marked parked, when
# the host died before it saved its agent's pid, after a reopen that came in between, and while the session is handed off to
# the native TUI, also when that handoff is just starting or its record is damaged or gone. Scratch state, a
# private tmux server, stub agents. Exit 1 on any FAIL.
# Parts (1) and (2); the other parts are test_acp_park_confirm_*.sh, set up by acp_park_confirm_common.sh.
. "$(dirname "$0")/acp_park_confirm_common.sh"

# ---- (1) already marked parked
up a1 reads 10; mark a1 parked
out=$(lane park a1 --no-compact); rc=$?
t "marked parked, host and agent run: exit 0" [ "$rc" = 0 ]; t "marked parked, host and agent run: says they were ended" has "$out" "OK a1 already parked (its host or agent still ran and was ended)"
ended "marked parked"
out=$(lane park a1 --no-compact); rc=$?
t "control, marked parked and nothing runs: the same OK as before" [ "$rc:$out" = "0:OK a1 already parked" ]
up a2 late 10; mark a2 parked; undate a2; kill -KILL "$HPID"; gone "$HPID"
out=$(lane park a2 --no-compact); rc=$?
t "marked parked, agent can't be confirmed: not OK" [ "$rc" != 0 ]; t "marked parked, agent can't be confirmed: names it" has "$out" "can't confirm that agent pid $APID"
t "marked parked, agent can't be confirmed: it was left alone" runs "$APID"
kill -KILL -- "-$APID"; gone "$APID"
out=$(lane park a2 --no-compact); t "marked parked, once that agent is gone: OK" [ "$out" = "OK a2 already parked" ]

# ---- (2) the host dies before it saved its agent's pid (fake ps and lost() in acp_park_confirm_common.sh)
lost b1
out=$(lane park b1 --no-compact); rc=$?
t "agent's pid never saved, failed reopen: exit 0" [ "$rc" = 0 ]; t "agent's pid never saved, failed reopen: says it was ended" has "$out" "still ran and was ended"
t "agent's pid never saved, failed reopen: the agent is gone" gone "$APID"
lost b2; mark b2 live
out=$(lane park b2 --no-compact); rc=$?
t "agent's pid never saved, row live: OK" [ "$rc:$(row b2)" = 0:parked ]; t "agent's pid never saved, row live: the agent is gone" gone "$APID"
# a holder that leads no group can't be told apart from a process the agent left behind
up b3 reads 10; lane park b3 --no-compact > /dev/null; mark b3 live
rm -f "$A/b3.status.json"
python3 -c 'import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT); fcntl.flock(fd, fcntl.LOCK_SH); print("up", flush=True); time.sleep(300)' "$A/b3.agent" > "$T/b3.up" & BYSTANDER=$!
for i in $(seq 50); do [ -s "$T/b3.up" ] && break; sleep 0.1; done
out=$(lane park b3 --no-compact); rc=$?
t "unclear holder of the agent's lock: not OK" [ "$rc:$(row b3)" = 1:live ]; t "unclear holder: names its pid" has "$out" "can't confirm that pid $BYSTANDER"
t "unclear holder: it was left alone" runs "$BYSTANDER"
kill "$BYSTANDER"; wait "$BYSTANDER" 2>/dev/null; BYSTANDER=
out=$(lane park b3 --no-compact); t "unclear holder, once it is gone: OK" has "$out" "OK parked b3"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
