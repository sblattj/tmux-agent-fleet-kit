#!/usr/bin/env bash
# test_retire.sh (issue #710): `fleet retire NAME --why TEXT [--dry-run] [--force]` closes a parked or stopped worker's
# dead wait: roster status done with the reason, the goal-wait marker archived (not deleted), goal file, inbox and
# session kept so a reopen still resumes it; it leaves the burn pane's parked rows and fleet tick's text table.
# Private tmux socket, temp FLEET_STATE and homes, a fake fleet binary for the reopen. One PASS/FAIL line per assertion.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
LC=$ROOT/bin/fleet-lifecycle
FIX=$HERE/fixtures/lifecycle
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
command -v tmux >/dev/null 2>&1 || { echo "FAIL tmux is required"; exit 1; }
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-retire.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=fleet-test-retire-$$ FLEET_TMUX_SESSION=retiretest
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CLAUDE_PROJECTS=$T/claude/projects XDG_CONFIG_HOME=$T/xdg FLEET_CLAUDE_JSON=$T/claude.json
export FLEET_CONFIG_DIR=$T/cfg FLEET_ROLES_FILE=$T/roles.toml FLEET_OPENCODE_DATA=$T/opencode FLEET_INFO_ACH=
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/goals"
SRVPID=
. "$HERE/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  [ -z "$SRVPID" ] || kill "$SRVPID" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
. "$HERE/lifecycle_common.sh"  # t, eq, addlane, mkwin, cfix, inbox_line

# control: the harness really reports a failing check
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/fakefleet" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/fake.log"
exit 0
EOF
chmod +x "$T/fakefleet"
export FLEET_BIN=$T/fakefleet

gitrepo() { # dir: a clean git repo with one commit
  mkdir -p "$1" && git -C "$1" init -q && git -C "$1" -c user.email=t@example.invalid -c user.name=t commit -q --allow-empty -m init
}
goalfile() { # name -> path of a goal file with one open call
  printf '{"goal":"g %s","phases":[{"id":"P1"}],"done":[],"openCalls":[{"id":"Q9","question":"still?","status":"open"}]}\n' "$1" > "$T/goals/$1.json"
  printf '%s' "$T/goals/$1.json"
}
marker() { # name goal: a valid goal-wait marker and a landing screen
  mkdir -p "$FLEET_STATE/goal-wait"
  jq -n --arg n "$1" --arg g "$2" --argjson m "$(python3 -c 'import os,sys;print(os.path.getmtime(sys.argv[1]))' "$2")" \
    '{lane:$n, goal:$g, goalMtime:$m, calls:["Q9"]}' > "$FLEET_STATE/goal-wait/$1.json"
  printf 'screen\n' > "$FLEET_STATE/goal-wait/$1.landing-screen.txt"
}
tree() { (cd "$FLEET_STATE" && find . -type f | LC_ALL=C sort | while read -r f; do printf '%s %s\n' "$f" "$(cksum < "$f")"; done); }
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // empty' "$FLEET_STATE/roster.json"; }
waits() { # names of the burn pane's parked wait rows (view 1)
  "$ROOT/bin/fleet" burn-pane --json 2>/dev/null | jq -r '[.parked.waits[].name] | join(",")'
}

reset_state  # an empty roster and inbox dir
cfix claude-achieved "$(uid 1)"
gitrepo "$T/clean"; gitrepo "$T/dirty"; printf 'x\n' > "$T/dirty/new.txt"
gp=$(goalfile pw); gs=$(goalfile st)
addlane pw claude worker "$(uid 1)" %901 "$(jq -n --arg g "$gp" --arg d "$T/clean" '{status:"parked",goalFile:$g,dir:$d}')"
addlane st claude worker "$(uid 1)" %999 "$(jq -n --arg g "$gs" --arg d "$T/clean" '{status:"live",goalFile:$g,dir:$d}')"  # stopped: pane gone
lvpane=$(mkwin lv)
addlane lv claude worker "$(uid 1)" "$lvpane" '{"status":"live"}'
addlane dk claude decide "$(uid 1)" %998 '{"status":"parked"}'
addlane fi claude worker "$(uid 1)" %997 '{"status":"parked"}'
addlane dt claude worker "$(uid 1)" %996 "$(jq -n --arg d "$T/dirty" '{status:"parked",dir:$d}')"
marker pw "$gp"; marker st "$gs"
inbox_line pw 7200   # an old line: does not block
inbox_line fi 60     # a fresh line: blocks

# ---- refusals
out=$("$LC" retire pw 2>&1); rc=$?
t "no --why: refused" test "$rc" != 0
t "no --why: says it needs --why" bash -c 'printf "%s" "$1" | grep -q -- "--why"' _ "$out"
out=$(FLEET_ROLE=worker "$ROOT/bin/fleet" retire pw --why x 2>&1); rc=$?
t "a worker role can't retire (bin/fleet)" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role worker can.t retire"' _ "$rc" "$out"
out=$(FLEET_ROLE=worker "$LC" retire pw --why x 2>&1); rc=$?
t "a worker role can't retire (fleet-lifecycle)" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role worker can.t retire"' _ "$rc" "$out"
out=$("$LC" retire lv --why x 2>&1); rc=$?
t "a live lane is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "is live"' _ "$rc" "$out"
eq "a live lane keeps its status" live "$(rget lv status)"
out=$("$LC" retire dk --why x 2>&1); rc=$?
t "a desk is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "not a worker"' _ "$rc" "$out"
out=$("$LC" retire fi --why x 2>&1); rc=$?
t "an unread inbox line under 1h old is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "unread inbox"' _ "$rc" "$out"
eq "fresh inbox: status unchanged" parked "$(rget fi status)"
out=$("$LC" retire dt --why x 2>&1); rc=$?
t "a worktree with uncommitted changes is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "uncommitted"' _ "$rc" "$out"
eq "dirty worktree: status unchanged" parked "$(rget dt status)"
out=$("$LC" retire nosuch --why x 2>&1); rc=$?
t "an unknown lane is refused" test "$rc" != 0

# ---- dry run changes nothing
before=$(tree)
out=$("$LC" retire pw --why "work landed" --dry-run 2>&1); rc=$?
eq "dry run exits 0" 0 "$rc"
t "dry run says nothing changed" bash -c 'printf "%s" "$1" | grep -q "^dry run: nothing changed"' _ "$out"
t "dry run names the marker it would move" bash -c 'printf "%s" "$1" | grep -q "would move goal-wait/pw.json"' _ "$out"
eq "dry run: the state tree is byte for byte the same" "$before" "$(tree)"

# ---- before: the parked lane's wait shows (control)
eq "control: before retire, view 1 shows pw's and st's waits" "pw,st" "$(waits)"
tk=$("$LC" tick 2>/dev/null)
t "control: before retire, fleet tick lists pw" bash -c 'printf "%s\n" "$1" | grep -q "^pw "' _ "$tk"

# ---- retire
out=$("$LC" retire pw --why "work landed" 2>&1); rc=$?
eq "retire exits 0" 0 "$rc"
t "retire prints OK" bash -c 'printf "%s" "$1" | grep -q "^OK retired pw"' _ "$out"
eq "status done" done "$(rget pw status)"
eq "retiredWhy kept" "work landed" "$(rget pw retiredWhy)"
eq "retiredFrom parked" parked "$(rget pw retiredFrom)"
t "retiredAt set" test -n "$(rget pw retiredAt)"
eq "session id kept" "$(uid 1)" "$(rget pw session_id)"
t "goal-wait marker gone from goal-wait/" test ! -e "$FLEET_STATE/goal-wait/pw.json"
arch=$(ls -d "$FLEET_STATE"/archive/retired/pw-* 2>/dev/null | head -1)
t "marker archived, not deleted" test -s "$arch/goal-wait.json"
t "landing screen archived" test -s "$arch/landing-screen.txt"
eq "archived roster row is the row as it was" parked "$(jq -r .status "$arch/roster-entry-before.json" 2>/dev/null)"
t "goal file kept" test -s "$gp"
t "inbox kept" test -s "$FLEET_STATE/inbox/pw.jsonl"
t "logged" grep -q "pw retired (was parked): work landed" "$FLEET_STATE/log/fleet.log"

# ---- a stopped lane (status live, pane gone) retires too
out=$("$LC" retire st --why "PR merged" 2>&1); rc=$?
eq "a stopped lane retires" 0 "$rc"
eq "stopped lane: retiredFrom live" live "$(rget st retiredFrom)"

# ---- --force passes the fresh inbox and the dirty worktree
out=$("$LC" retire fi --why x --force 2>&1); rc=$?
t "--force retires past a fresh inbox line, with a WARN" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "^WARN fi has 1 unread"' _ "$rc" "$out"
out=$("$LC" retire dt --why x --force 2>&1); rc=$?
t "--force retires past a dirty worktree, with a WARN" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "^WARN dt.s worktree"' _ "$rc" "$out"

# ---- idempotent
r1=$(cksum < "$FLEET_STATE/roster.json")
out=$("$LC" retire pw --why again 2>&1); rc=$?
t "a second retire is OK already retired" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "already retired"' _ "$rc" "$out"
eq "a second retire leaves the roster as it was" "$r1" "$(cksum < "$FLEET_STATE/roster.json")"

# ---- hidden from view 1 and fleet tick
eq "after retire, view 1 shows no wait row for pw or st" "" "$(waits)"
pc=$("$ROOT/bin/fleet" burn-pane --json 2>/dev/null | jq -r '.parked.shown')
eq "after retire, the burn pane counts none shown" 0 "$pc"
tk=$("$LC" tick 2>/dev/null)
t "fleet tick's text table drops the retired lanes" bash -c '! printf "%s\n" "$1" | grep -qE "^(pw|st|fi|dt) "' _ "$tk"
t "fleet tick says how many retired lanes it hides" bash -c 'printf "%s\n" "$1" | grep -q "^4 retired lane(s) hidden"' _ "$tk"
t "control: fleet tick still lists the live lane" bash -c 'printf "%s\n" "$1" | grep -q "^lv "' _ "$tk"
t "fleet tick --json keeps the retired row" bash -c '"$1" tick --json 2>/dev/null | jq -e ".[] | select(.name==\"pw\")"' _ "$LC"

# ---- reopen still resumes it; retire works again after that
: > "$T/fake.log"
"$LC" reopen pw >/dev/null 2>&1
t "reopen of a retired lane resumes its session" grep -q "pw resume $(uid 1)\$" "$T/fake.log"
eq "reopen sets it live" live "$(rget pw status)"
out=$("$LC" retire pw --why "done again" 2>&1); rc=$?
t "retire after a reopen retires again" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "^OK retired pw"' _ "$rc" "$out"
eq "retire after a reopen: status done" done "$(rget pw status)"
: > "$T/fake.log"
"$LC" reopen st >/dev/null 2>&1
t "reopen of a retired stopped lane resumes its session" grep -q "st resume $(uid 1)\$" "$T/fake.log"

[ "$FAILS" = 0 ] || { echo "FAILED $FAILS"; exit 1; }
echo "ALL PASS"
