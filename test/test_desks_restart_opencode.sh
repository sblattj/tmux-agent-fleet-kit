#!/usr/bin/env bash
# Part 1 of the issue #477 desks restart tests: the refusal cases and the idle restart on OpenCode 1.18.18.
. "$(dirname "$0")/desks_restart_opencode_common.sh"

for v in 1.18.18; do
  while IFS='|' read -r label screen server more why; do
    t "$v: setup: the pane shows $screen" show "$v" "$screen" "$server" "$more"
    p0=$(row pane); pid0=$(tm display-message -p -t "$p0" '#{pane_pid}')
    out=$("$FLEET" desks restart OUTBOX --no-proof --poll 0.2 --timeout 2 --wait 2>&1); rc=$?
    eq "$v: $label: refused" 1 "$rc"
    t "$v: $label: it says why ($why)" grep -qF "$why): nothing stopped" <<< "$out" || printf '    %s\n' "$out"
    eq "$v: $label: the same process still runs in the same pane" "$p0 $pid0" "$(row pane) $(tm display-message -p -t "$p0" '#{pane_pid}')"
  done <<'CASES'
a turn|turn|turn|{}|an OpenCode turn is running
a turn the screen does not show yet|idle|turn|{}|an OpenCode turn is running
unsent text|typed|typed|{}|text in the OpenCode input
a permission prompt|permission|permission|{}|an OpenCode permission prompt is open
a question|question|question|{}|an OpenCode question is open
the command palette|palette|palette|{}|not OpenCode's empty input box (a dialog, a menu or another screen)
a server that answers 500|idle|down|{}|the OpenCode server answered with HTTP status 500
typed spaces, the cursor back at the start|spaces_home|idle|{}|text in the OpenCode input
a log that does not show this server|idle|idle|{"nolog":true}|can't tell which directories the OpenCode server has loaded (its log is missing, incomplete or above level INFO)
a turn in another directory|idle|idle|{"at":{"/old dir":"turn","/third":"idle"}}|an OpenCode turn is running
a permission prompt in another directory|idle|idle|{"at":{"/old dir":"permission"}}|an OpenCode permission prompt is open
a question in another directory|idle|idle|{"at":{"/old dir":"question"}}|an OpenCode question is open
another server on the port|idle|idle|{"session":"ses_other"}|the OpenCode server does not show this desk's session
a footer that wraps inside the word|turn40|idle|{}|an OpenCode turn is running
a pane too short for the footer|turn_6rows|idle|{}|the row under the OpenCode input is cut off
CASES
  # a reply that never ends: the check gives up by itself, so the runner ends near its own --timeout and frees its locks
  t "$v: setup: the pane shows idle over a slow server" show "$v" idle idle '{"slow":true}'
  p0=$(row pane); out=$(python3 - "$FLEET" <<'PY'
import subprocess, sys
p = subprocess.Popen([sys.argv[1], "desks", "restart", "OUTBOX", "--no-proof", "--poll", "0.2", "--timeout", "2", "--wait"],
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
try:
    print(p.communicate(timeout=60)[0].decode("utf-8", "replace"))
except subprocess.TimeoutExpired:
    import os, signal
    os.killpg(p.pid, signal.SIGKILL)
    print("STILL RUNNING after 60 s")
PY
)
  t "$v: a slow server: refused in time" grep -qF "the OpenCode server did not answer in time): nothing stopped" <<< "$out" || printf '    %s\n' "$out"
  eq "$v: a slow server: the desk keeps its pane" "$p0" "$(row pane)"
  rm -rf "${FLEET_STATE:?}/locks/desk-restart-OUTBOX"  # left over only when the runner had to be killed
  # idle, with two more directories loaded
  t "$v: setup: the pane shows idle" show "$v" idle idle '{"at":{"/old dir":"idle","/third":"idle"}}'
  p0=$(row pane)
  out=$("$FLEET" desks restart OUTBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
  eq "$v: idle: the restart exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
  t "$v: idle: OUTBOX came back on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(row pane)" "$p0"
  eq "$v: idle: the roster keeps the session" "$SID" "$(row session_id)"
  t "$v: idle: the new opencode was started on that session" bash -c 'for i in $(seq 50); do grep -A1 -x -e "-s" "$1" 2>/dev/null | grep -qx "$2" && exit 0; sleep 0.2; done; exit 1' _ "$FLEET_STATE/oc-argv/$(row port)" "$SID"
done

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
