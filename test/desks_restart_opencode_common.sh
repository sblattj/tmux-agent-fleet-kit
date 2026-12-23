# Shared setup of the test_desks_restart_opencode*.sh files (issue #477): private tmux server, temp FLEET_STATE, the
# opencode stub, helpers, and the OUTBOX desk brought up on opencode. Sourced, never run on its own; the parts run side by side.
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
export HOME=$T/home  # the idle check also reads the log under ~/.local/share, and the real one can grow faster than it reads
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_STOP_WAIT=0
export XDG_CONFIG_HOME=$T/config XDG_DATA_HOME=$T/data FLEET_CONFIG_DIR=$T/config/fleet FLEET_RULES_SCOPE=lanes FC_RUN_ID=drotest-$$
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_ROLES_DIR FLEET_ROLES_FILE
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$XDG_CONFIG_HOME/opencode" "$HOME"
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
