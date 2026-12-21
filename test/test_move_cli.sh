#!/usr/bin/env bash
# #419: move a parked worker with goal proof and a fresh handoff.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
T=$(mktemp -d "${TMPDIR:-/tmp}/move-cli.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$(dirname "$0")/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=move-cli-$$ FLEET_TMUX_SESSION=move-cli
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config CODEX_HOME=$T/codex
export FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=5 FLEET_WAKE_QUIET=0 FLEET_STOP_WAIT=0
export FLEET_GOAL_REARM_NOW_WAIT=4 FLEET_GOAL_REARM_CONFIRM=4 FLEET_GOAL_REARM_LAND=2 FLEET_GOAL_REARM_WAIT=4 FLEET_GOAL_REARM_POLL=0.1
export FLEET_ROLES_FILE=$T/roles.toml
export FLEET_CODEX_BIN=$HERE/stubs/codex-goal
FLEET=$HERE/../bin/fleet
mkdir -p "$CODEX_HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work"
goal="$T/codex.goal.json"
"$HERE/../bin/fleet-goal" new "$goal" --goal 'Codex goal regression' --report-to ROUTE >/dev/null
"$HERE/../bin/fleet-goal" condition "$goal" > "$T/condition.txt"

fails=0
verdict() {
  local label=$1
  shift
  if "$@"; then printf 'PASS %s\n' "$label"
  else printf 'FAIL %s\n' "$label"; fails=$((fails + 1)); fi
}

export FLEET_CLAUDE_HOME=$T/home/.claude
export HOME=$T/home
mkdir -p "$FLEET_CLAUDE_HOME/projects/test"
sid=00000000-0000-4000-8000-000000000419
cat > "$FLEET_CLAUDE_HOME/projects/test/$sid.jsonl" <<'JSON'
{"type":"user","message":{"content":"Start the test goal"}}
{"type":"assistant","message":{"content":"Work from the prior Claude session."}}
JSON
jq -n --arg dir "$T/work" --arg sid "$sid" --arg goal "$goal" '
  {MV419:{name:"MV419",role:"worker",status:"parked",mode:"goal",cli:"claude",dir:$dir,goalFile:$goal,
  session_id:$sid,model:"opus",effort:"high",effortSource:"flag",modelSource:"flag",items:["example/repo#1"],keepTools:"Artifact",blockedTools:"Workflow,ScheduleWakeup,ReportFindings"}}' > "$FLEET_STATE/roster.json"
cp "$FLEET_STATE/roster.json" "$T/before"

row() { jq -er --arg name "$1" "$2" "$FLEET_STATE/roster.json"; }
poll_file() {
  for _ in $(seq 1 100); do [ ! -e "$1" ] || return 0; sleep 0.05; done
  return 1
}
export FLEET_PARK_CC_GAP=0 FLEET_PARK_WAIT=1 FLEET_WAKE_DEFER_MAX=12 FLEET_WAKE_BACKOFF=0.1
export FLEET_CLAUDE_BIN=$T/claude
# issue #1024: the lane has a direct MCP server with an env value, made up per run and never printed
( umask 077
  python3 -c 'import secrets; print("cnry" + secrets.token_hex(16))' > "$T/canary"
  jq -n --rawfile c "$T/canary" '{servers:{cnry:{command:"/bin/cat",args:[],env:{CNRY_KEY:($c|rtrimstr("\n"))}}},roles:{worker:["cnry"]}}' > "$FLEET_CONFIG_DIR/mcp.json"
  python3 -c 'import secrets; print("cnre" + secrets.token_hex(16))' > "$T/canary-env" )
# and an --env value in its launch record, which an older kit left readable by others
mkdir -p "$FLEET_STATE/launch"
jq -n --rawfile c "$T/canary-env" '{name:"MV419",cli:"claude",env:{CNRY_LANE:($c|rtrimstr("\n"))}}' > "$FLEET_STATE/launch/MV419.launch.json"; chmod 644 "$FLEET_STATE/launch/MV419.launch.json"
env_moved() { # the lane keeps its --env value, in files only the user can read, and nothing shows it
  local l=$FLEET_STATE/launch/MV419
  [ "$(python3 -c 'import os,sys; print(*(oct(os.stat(p).st_mode & 0o777) for p in sys.argv[1:]))' "$l.launch.json" "$l.sh")" = "0o600 0o700" ] || { echo "$1 launch files are not private"; return 1; }
  jq -e --rawfile c "$T/canary-env" '.env.CNRY_LANE == ($c|rtrimstr("\n"))' "$l.launch.json" >/dev/null || { echo "$1 record lacks the value"; return 1; }
  grep -F -f "$T/canary-env" "$l.sh" | grep -q '^export CNRY_LANE=' || { echo "$1 script lacks the value"; return 1; }
  [ "$(ps -A -ww -o args= | grep -cF -f "$T/canary-env")" = 0 ] || { echo "$1 a process shows the value"; return 1; }
}
mcp_moved() { # the lane's MCP file is private and holds the value, its script names the file, and nothing shows the value
  local f=$FLEET_STATE/launch/MV419.mcp.json
  [ "$(python3 -c 'import os,sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777))' "$f" 2>/dev/null)" = 0o600 ] || { echo "no private $1 file"; return 1; }
  jq -e --rawfile c "$T/canary" '.mcpServers.cnry.env.CNRY_KEY == ($c|rtrimstr("\n"))' "$f" >/dev/null || { echo "$1 file lacks the value"; return 1; }
  grep -qF "$f" "$FLEET_STATE/launch/MV419.sh" || { echo "$1 script does not name the file"; return 1; }
  ! grep -qF -f "$T/canary" "$FLEET_STATE/launch/MV419.sh" || { echo "$1 script holds the value"; return 1; }
  [ "$(ps -A -ww -o args= | grep -cF -f "$T/canary")" = 0 ] || { echo "$1 a process shows the value"; return 1; }
}
cat > "$FLEET_CLAUDE_BIN" <<'STUB'
#!/usr/bin/env bash
set -eu
config=$HOME/.claude
mkdir -p "$config/sessions"
while [ "$#" -gt 0 ]; do
  case $1 in
    --resume|--session-id) sid=$2; shift 2 ;;
    --) shift; break ;;
    *) shift ;;
  esac
done
printf '%s\n' "${CLAUDE_CODE_DISABLE_ARTIFACT-unset}" > "$FLEET_STATE/$FLEET_NAME.artifact"
printf '{"pid":%s,"sessionId":"%s","status":"idle"}\n' "$$" "$sid" > "$config/sessions/$$.json"
transcript=$config/projects/test/$sid.jsonl
if [[ ${1:-} = "/goal "* && ! -f "$FLEET_STATE/no-claude-goal" ]]; then
  jq -nc --arg goal "${1#/goal }" '{type:"system",content:("Goal set: "+$goal)}' >> "$transcript"
fi
printf '> '
while IFS= read -r line; do printf '%s\n' "$line" >> "$FLEET_STATE/$FLEET_NAME.claude.input"; printf '> '; done
STUB
chmod +x "$FLEET_CLAUDE_BIN"

out=$("$FLEET" move MV419 --cli codex --dry-run 2>&1) || true
verdict 'dry run identifies the parked Claude worker and Codex destination' grep -q '^DRY RUN MV419 from=claude to=codex ' <<< "$out"
verdict 'dry run leaves the roster unchanged' cmp "$T/before" "$FLEET_STATE/roster.json"
verdict 'dry run creates no transaction or handoff files' test ! -e "$FLEET_STATE/moves"
out=$("$FLEET" move MV419 --cli opencode-v2 --dry-run 2>&1) || true
verdict 'OpenCode v2 names its missing dependency' grep -q 'PR #398' <<< "$out"
out=$(FLEET_ROLE=worker "$FLEET" move MV419 --cli codex 2>&1) || true
verdict 'worker may plan but cannot move the lane' grep -q "role worker can't move" <<< "$out"

# Hold startup while the real mesh entry point writes a message to the lane.
cat > "$T/hold-start" <<'STUB'
#!/usr/bin/env bash
touch "$FLEET_STATE/$1.launching"
for _ in $(seq 1 180); do [ ! -f "$FLEET_STATE/$1.release" ] || exit 0; sleep 0.05; done
exit 1
STUB
chmod +x "$T/hold-start"
# Q822: from here the stub draws Codex's update menu unless argv turns the update check off
touch "$FLEET_STATE/stub-codex.update-unless-off"
FLEET_PRELAUNCH_HOOK="$T/hold-start" "$FLEET" move MV419 --cli codex > "$T/move.out" 2>&1 &
move_pid=$!
verdict 'move reaches staged launch' poll_file "$FLEET_STATE/MV419.launching"
verdict 'roster still points to the source during launch' cmp "$T/before" "$FLEET_STATE/roster.json"
out=$("$FLEET" send MV419 '[answer Q419] continue the work' 2>&1) || true
verdict 'answer during move waits in lane inbox' grep -q 'CLI move in progress' <<< "$out"
out=$("$FLEET" reopen MV419 2>&1) || true
verdict 'concurrent reopen cannot start the source session' grep -q 'lifecycle command in progress' <<< "$out"
out=$("$FLEET" handoff MV419 2>&1) || true
verdict 'concurrent handoff cannot overwrite the transaction handoff' grep -q 'lifecycle command in progress' <<< "$out"
# Both characters are valid in a lane name, so its transaction path must differ from another lane's lock.
verdict 'transaction and lock namespaces are distinct' test -f "$FLEET_STATE/move-locks/MV419.lock"

touch "$FLEET_STATE/MV419.release"
verdict 'running move exits successfully' wait "$move_pid"
out=$(cat "$T/move.out")
verdict 'move starts a proven active Codex goal' grep -q '^OK moved .*goal=active' <<< "$out"
verdict 'the moved lane (Codex) keeps its MCP env value, on no command line (#1024)' mcp_moved codex
verdict 'the moved lane (Codex) keeps its --env value, private (#1024)' env_moved codex
verdict 'the moved lane (Codex) reads it through the wrapper (#1024)' grep -q 'fleet_mcp_env.py' "$FLEET_STATE/launch/MV419.sh"
verdict 'move starts Codex with its update check off (no update menu)' test ! -e "$FLEET_STATE/MV419.menu"
verdict 'Codex gets the same goal file' test "$(row MV419 '.[$name].goalFile')" = "$goal"
verdict 'Codex gets its kit default model and effort' test "$(row MV419 '.[$name] | [.model,.effort] | join(" ")')" = 'gpt-6.2-sol medium'
verdict 'the old Claude session, model and effort are retained' test "$(row MV419 '.[$name].cliMoves[-1] | [.session_id,.model,.effort] | join(" ")')" = "$sid opus high"
verdict 'handoff came from source transcript' grep -q 'Work from the prior Claude session' "$FLEET_STATE/handoff/MV419.md"
verdict 'inbox record retains the original answer' jq -e 'select(.text == "[answer Q419] continue the work")' "$FLEET_STATE/inbox/MV419.jsonl"
verdict 'queued wake is addressed to the new Codex session' \
  jq -e --arg sid "$(row MV419 '.[$name].session_id')" \
  'select(.[0:3] == ["queue","--thread",$sid] and (.[4] | contains("peer_inbox")))' "$FLEET_STATE/stub-codex.queue.jsonl"
verdict 'Codex objective names live goal and handoff' python3 - "$CODEX_HOME" "$(row MV419 '.[$name].session_id')" "$goal" "$FLEET_STATE/handoff/MV419.md" <<'PY_GOAL'
import pathlib, sqlite3, sys
home, sid, goal, handoff = sys.argv[1:]
with sqlite3.connect(pathlib.Path(home) / "goals_1.sqlite") as db:
    status, objective = db.execute("select status, objective from thread_goals where thread_id=?", (sid,)).fetchone()
assert status == "active" and goal in objective and handoff in objective
PY_GOAL

out=$("$FLEET" move MV419 --back 2>&1) || true
verdict 'return refuses a live destination' grep -q 'must be a parked worker' <<< "$out"
codex_sid=$(row MV419 '.[$name].session_id')
printf '{"type":"response_item","payload":{"type":"message","role":"assistant","content":"Finished the intervening Codex work."}}\n' \
  >> "$CODEX_HOME/sessions/rollout-stub-$codex_sid.jsonl"
verdict 'park uses the normal Codex lifecycle' "$FLEET" park MV419 --force --no-compact
# Preserve a stale Goal set marker in the retired Claude session and prove it cannot validate the return.
printf '{"type":"system","content":"Goal set: earlier objective"}\n' >> "$FLEET_CLAUDE_HOME/projects/test/$sid.jsonl"
cp "$FLEET_STATE/roster.json" "$T/before-back"
touch "$FLEET_STATE/no-claude-goal"
out=$("$FLEET" move MV419 --back 2>&1) || true
verdict 'a stale Claude goal marker cannot prove the return' grep -q "no 'Goal set:'" <<< "$out"
verdict 'failed return restores the exact parked Codex row' cmp "$T/before-back" "$FLEET_STATE/roster.json"
rm "$FLEET_STATE/no-claude-goal"
out=$("$FLEET" move MV419 --back 2>&1) || true
printf '%s\n' "$out"
verdict 'return activates a goal in the original Claude session' grep -q "^OK moved .*to=claude session=$sid goal=active" <<< "$out"
verdict 'the lane moved back (Claude) keeps its MCP env value, on no command line (#1024)' mcp_moved claude
verdict 'the lane moved back (Claude) keeps its --env value, private (#1024)' env_moved claude
verdict 'the lane moved back (Claude) reads it with --mcp-config (#1024)' grep -q -- '--mcp-config [^ ]*MV419.mcp.json' "$FLEET_STATE/launch/MV419.sh"
verdict 'a lane that kept the Artifact tool has it after the round trip (#976)' test "$(cat "$FLEET_STATE/MV419.artifact")" = 0
verdict 'return handoff contains the intervening Codex work' grep -q 'Finished the intervening Codex work' "$FLEET_STATE/handoff/MV419.md"
verdict 'Codex session remains available for another return' test "$(row MV419 '.[$name].cliMoves[-1].session_id')" = "$codex_sid"

# Forge the stale status on the actual live pane, then confirm it still blocks the move.
python3 "$HERE/../lib/fleet_roster.py" merge MV419 '{"status":"parked"}'
out=$("$FLEET" move MV419 --back 2>&1) || true
verdict 'parked status cannot hide a live source pane' grep -q 'still has a live pane' <<< "$out"
python3 "$HERE/../lib/fleet_roster.py" merge MV419 '{"status":"live"}'
verdict 'park the returned Claude session' "$FLEET" park MV419 --force --no-compact
for need in browser monitor; do
  python3 "$HERE/../lib/fleet_roster.py" merge MV419 "{\"needs\":\"$need\"}"
  out=$("$FLEET" move MV419 --cli codex --dry-run 2>&1) || true
  verdict "$need capability is a specific refusal" grep -q "needs $need" <<< "$out"
done
python3 "$HERE/../lib/fleet_roster.py" merge MV419 '{"needs":null}'

# issue #701: the Codex session already has the lane's name, so the return types no /rename and /goal is the first
# submit; with Codex's startup composer dropping that Enter (#567, stub-codex.startup-draft) the kit types it again
# The goal is blocked, so the return re-arms it with /goal resume (an active goal with the same objective types nothing).
block_codex_goal() {
  python3 -c 'import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute("update thread_goals set status=? where thread_id=?", ("blocked", sys.argv[2]))' "$CODEX_HOME/goals_1.sqlite" "$codex_sid"
}
k0=$(wc -c < "$FLEET_STATE/MV419.keys" | tr -d ' ')
block_codex_goal
echo 1 > "$FLEET_STATE/stub-codex.startup-draft"
out=$("$FLEET" move MV419 --back 2>&1) || true
rm -f "$FLEET_STATE/stub-codex.startup-draft"
verdict 'return also reuses the archived Codex session' grep -q "^OK moved .*to=codex session=$codex_sid goal=active" <<< "$out"
verdict 'control: the return dropped the first Enter of the start' grep -q "^/goal " "$FLEET_STATE/MV419.dropped-enter"
verdict 'return to a named Codex session types no /rename' bash -c '! tail -c +"$(( $1 + 1 ))" "$2" | grep -q /rename' _ "$k0" "$FLEET_STATE/MV419.keys"
verdict 'control: the first move to Codex named the session' grep -qx MV419 "$FLEET_STATE/MV419.renamed"
verdict 'return explicitly wakes Codex to read its inbox' \
  jq -e --arg sid "$codex_sid" \
  'select(.[0:3] == ["queue","--thread",$sid] and (.[4] | contains("peer_inbox")))' "$FLEET_STATE/stub-codex.queue.jsonl"
verdict 'the updated handoff line waits in the inbox the wake points to (#705)' \
  jq -e 'select(.text | contains("updated CLI handoff"))' "$FLEET_STATE/inbox/MV419.jsonl"
verdict 'park Codex before the failure cases' "$FLEET" park MV419 --force --no-compact
# #976: without a kept tool the same return starts Claude without it
python3 - "$FLEET_STATE/roster.json" <<'PY_KEEP'
import json, sys
rows = json.load(open(sys.argv[1]))
for row in [rows["MV419"], *rows["MV419"]["cliMoves"]]:
    if "keepTools" in row:
        row["keepTools"] = ""
json.dump(rows, open(sys.argv[1], "w"))
PY_KEEP
# The failure controls below need a parked source on the other CLI.
verdict 'restore Claude as the source of the failure controls' "$FLEET" move MV419 --back
verdict 'a move to Claude leaves the Artifact tool out by default (#976)' test "$(cat "$FLEET_STATE/MV419.artifact")" = 1
verdict 'park Claude before the failure cases' "$FLEET" park MV419 --force --no-compact

# issue #701: a person types into the box while the kit's /goal waits after a dropped Enter. Whatever the kit then
# does, Codex never takes a line holding their text, and no goal is recorded with it. A failed start rolls back to the
# parked Claude row the failure cases below need.
echo 1 > "$FLEET_STATE/stub-codex.startup-draft"
echo "my own note" > "$FLEET_STATE/stub-codex.person-draft"
echo 1 > "$FLEET_STATE/stub-codex.person-draft-delay"
rm -f "$FLEET_STATE/MV419.person-typed"
block_codex_goal
out=$("$FLEET" move MV419 --back 2>&1) || true
verdict 'control: the person typed into the Codex box' poll_file "$FLEET_STATE/MV419.person-typed"
rm -f "$FLEET_STATE/stub-codex.startup-draft" "$FLEET_STATE/stub-codex.person-draft" "$FLEET_STATE/stub-codex.person-draft-delay"
verdict 'a person'"'"'s draft is never submitted' bash -c '! grep -q "my own note" "$1" 2>/dev/null' _ "$FLEET_STATE/MV419.submitted"
verdict 'no goal recorded with the person'"'"'s draft' python3 -c 'import sqlite3, sys
sys.exit(any("my own note" in (r[0] or "") for r in sqlite3.connect(sys.argv[1]).execute("select objective from thread_goals")))' "$CODEX_HOME/goals_1.sqlite"
if ! grep -q '"status": *"parked"' <<< "$(jq '.MV419' "$FLEET_STATE/roster.json")" || [ "$(jq -r '.MV419.cli' "$FLEET_STATE/roster.json")" != claude ]; then
  "$FLEET" park MV419 --force --no-compact >/dev/null 2>&1 || true
  "$FLEET" move MV419 --back >/dev/null 2>&1 || true
  "$FLEET" park MV419 --force --no-compact >/dev/null 2>&1 || true
fi
verdict 'the source is parked Claude again for the failure cases' \
  test "$(jq -r '.MV419 | "\(.cli) \(.status)"' "$FLEET_STATE/roster.json")" = "claude parked"

# Q822: an update menu that shows anyway is skipped with Esc, never Enter, and the move goes on.
jq '.MV419 as $lane | .MV419SKIPUPDATE = ($lane | .name = "MV419SKIPUPDATE")' "$FLEET_STATE/roster.json" > "$T/tmp-roster"
mv "$T/tmp-roster" "$FLEET_STATE/roster.json"
out=$("$FLEET" move MV419SKIPUPDATE --cli codex 2>&1) || true
verdict 'move gets past an update menu with Esc (Skip)' grep -q '^OK moved .*to=codex .*goal=active' <<< "$out"
verdict 'move skipped the menu, never ran the update' \
  sh -c 'test "$(cat "$1/MV419SKIPUPDATE.skipped")" = esc && test ! -e "$1/MV419SKIPUPDATE.updated"' _ "$FLEET_STATE"
verdict 'the menu got one Esc and no other key' \
  sh -c '[ "$(od -An -c "$1/MV419SKIPUPDATE.menukeys" | tr -d " \n")" = 033 ]' _ "$FLEET_STATE"
verdict 'close the skipped-menu lane' "$FLEET" stop MV419SKIPUPDATE

# A failing Codex proof (an update screen that ignores Esc) rolls back to the old row and launch files.
jq '.MV419 as $lane | .MV419UPDATESTUCK = ($lane | .name = "MV419UPDATESTUCK")' "$FLEET_STATE/roster.json" > "$T/tmp-roster"
mv "$T/tmp-roster" "$FLEET_STATE/roster.json"
cp "$FLEET_STATE/roster.json" "$T/before-update"
out=$("$FLEET" move MV419UPDATESTUCK --cli codex 2>&1) || true
verdict 'failed start reports the Codex update screen' grep -q 'Codex shows its update menu' <<< "$out"
verdict 'failed start leaves the whole roster byte-for-byte unchanged' cmp "$T/before-update" "$FLEET_STATE/roster.json"
verdict 'failed start removes provisional launch files' test ! -e "$FLEET_STATE/launch/MV419UPDATESTUCK.sh"
out=$("$FLEET" reopen MV419UPDATESTUCK 2>&1) || true
verdict 'source session can still reopen after the failed move' grep -q "^OK MV419UPDATESTUCK .*session=$sid " <<< "$out"
verdict 'close the recovered source before the interruption check' "$FLEET" stop MV419UPDATESTUCK

# Kill the manager while the child is staged. The child holds the same lock until it exits.
jq '.MV419 as $lane | .MV419INT = ($lane | .name = "MV419INT")' "$FLEET_STATE/roster.json" > "$T/tmp-roster"
mv "$T/tmp-roster" "$FLEET_STATE/roster.json"
cp "$FLEET_STATE/roster.json" "$T/before-interrupt"
FLEET_PRELAUNCH_HOOK="$T/hold-start" "$FLEET" move MV419INT --cli codex > "$T/interrupted.out" 2>&1 &
interrupted_pid=$!
verdict 'interruption test reaches the startup barrier' poll_file "$FLEET_STATE/MV419INT.launching"
kill -KILL "$interrupted_pid" 2>/dev/null || true
wait "$interrupted_pid" 2>/dev/null || true
out=$("$FLEET" move MV419INT --recover 2>&1) || true
verdict 'recovery cannot race the surviving launcher' grep -q 'lifecycle command in progress' <<< "$out"
touch "$FLEET_STATE/MV419INT.release"
for _ in $(seq 1 140); do
  out=$("$FLEET" move MV419INT --recover 2>&1) && break
  if ! grep -q 'lifecycle command in progress' <<< "$out"; then break; fi
  sleep 0.05
done
printf '%s\n' "$out"
verdict 'interrupted move is recoverable after its launcher exits' grep -q '^OK MV419INT: recovered' <<< "$out"
verdict 'staged destination cannot commit after manager dies' cmp "$T/before-interrupt" "$FLEET_STATE/roster.json"
listing=$(tmux -L "$FLEET_TMUX_SOCKET" list-panes -a -F '#{pane_start_command}')
verdict 'recovery removes the interrupted destination pane' bash -c '! grep -q "/MV419INT.sh" <<< "$1"' _ "$listing"
exit "$fails"
