#!/usr/bin/env bash
# Tests for issue #477: fleet desks restart on an OpenCode desk. An idle one restarts and resumes the same session; one
# with a turn running (in any directory its server has loaded), unsent text, a permission prompt, a question, another
# screen, or a server that fails, stalls or doesn't show in its log which directories it has loaded, is refused and nothing
# is stopped. The stub (test/stubs/opencode-desk) draws real screens of OpenCode 1.18.18 and 1.19.0 and gives the answers the real server gave. Before the fix the idle desk was refused too: "no empty prompt at the cursor".
# Private tmux server, temp FLEET_STATE. DESKS_RESTART_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "$HERE/.." && pwd -P)
FLEET=${DESKS_RESTART_TEST_FLEET:-$KIT/bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/drotest.XXXXXX")
export FLEET_TMUX_SOCKET=drotest-$$ FLEET_TMUX_SESSION=dros FLEET_BG_SESSION=drobg
export FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_STOP_WAIT=0
export XDG_CONFIG_HOME=$T/config XDG_DATA_HOME=$T/data FLEET_CONFIG_DIR=$T/config/fleet FLEET_RULES_SCOPE=lanes FC_RUN_ID=drotest-$$
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_ROLES_DIR FLEET_ROLES_FILE
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$XDG_CONFIG_HOME/opencode"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s keep -x 180 -y 50 "sleep 100000"  # keeps the server up while OUTBOX is the only desk
tm set-option -g default-size 180x50

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexec python3 %q "$@"\n' "$FLEET_STATE" "$HERE/stubs/opencode-desk" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
( . "$KIT/install/common.sh"; fc_install_opencode_roles "$XDG_CONFIG_HOME/opencode/opencode.json" ) >/dev/null
R=$FLEET_STATE/roster.json
row() { jq -r --arg k "$1" '.OUTBOX[$k] // ""' "$R"; }
show() { # version screen server [more keys as JSON]: switch the desk, and wait until its pane shows that screen (cursor included)
  jq -n --arg v "$1" --arg s "$2" --arg r "$3" --argjson m "${4:-null}" '{version:$v, screen:$s, server:$r} + $m' > "$T/d.json"; mv "$T/d.json" "$FLEET_STATE/oc-desk.json"
  python3 - "$HERE/fixtures/opencode_screens.json" "$1" "$2" "$FLEET_TMUX_SOCKET" "$(row pane)" <<'PY'
import json, re, subprocess, sys, time
fx, ver, name, sock, pane = sys.argv[1:]
s = json.load(open(fx, encoding="utf-8"))[ver][name]
want = [re.sub("\x1b\\[[0-9;:]*m", "", ln).rstrip() for ln in s["screen"].split("\n")]
tm = lambda *a: subprocess.run(["tmux", "-L", sock] + list(a), stdout=subprocess.PIPE).stdout.decode("utf-8", "replace")
end = time.time() + 20
while time.time() < end:
    got = [ln.rstrip() for ln in tm("capture-pane", "-p", "-t", pane).split("\n")][:len(want)]
    if got == want and tm("display-message", "-p", "-t", pane, "#{cursor_x} #{cursor_y}").split() == [str(s["cx"]), str(s["cy"])]:
        sys.exit(0)
    time.sleep(0.1)
sys.exit(1)
PY
}

SID=ses_testdesk0001
out=$("$FLEET" desks up --no-proof --dir "$W" --cli opencode --only outbox 2>&1); rc=$?
t "setup: OUTBOX is up on opencode" test $rc -eq 0 || printf '    %s\n' "$out"
jq --arg s "$SID" '.OUTBOX.session_id = $s' "$R" > "$T/r.json" && mv "$T/r.json" "$R"

for v in 1.18.18 1.19.0; do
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
