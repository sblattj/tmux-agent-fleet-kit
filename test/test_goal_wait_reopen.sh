#!/usr/bin/env bash
# Issue #1172: a waiting lane is closed and opened again, by the kit's real park, reopen, message, restore and tool add, with
# stand-ins for Codex and OpenCode that begin a turn of their own every 0.3 s while their goal is active.
#  (1) a waiting lane gets a tool: its goal stays stopped with the same note, and the later answer starts it
#      and so it does when a restart of the whole fleet closed and opened it, which leaves out the first prompt of other lanes
#  (2) a goal a person paused stays paused when its lane is opened again, by `fleet reopen` and by a message
#  (3) a waiting lane whose pane died comes back by `fleet restore` still waiting, with no turn of its own
#  (4) a waiting lane is moved to the other CLI and back: each move works at the first try, and its goal runs
# GOAL_WAIT_TEST_KIT runs another tree. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE OPENCODE_CONFIG_CONTENT OPENCODE_GOAL_STATE_PATH CODEX_CONFIG
KIT=$(cd "${GOAL_WAIT_TEST_KIT:-$HERE/..}" && pwd -P)
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/goalwaitreopen.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
SOCK=goalwaitreopen-$$
export FLEET_TMUX_SOCKET=$SOCK FLEET_TMUX_SESSION=goalwaitreopen
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_ROLES_FILE=$T/config/roles.toml FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_CLAUDE_JSON=$T/claude.json CODEX_HOME=$T/codex XDG_CONFIG_HOME=$T/xdg XDG_DATA_HOME=$T/data
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=0 FLEET_WAKE_QUIET=0 FLEET_PANE_RETRY=0 FLEET_PROOF_TIMEOUT=30
export FLEET_GOAL_REARM_POLL=0.2 FLEET_OC_ARM_AFTER=1
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME" "$CODEX_HOME" "$XDG_CONFIG_HOME/opencode" "$T/bin"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

R=$FLEET_STATE/roster.json FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); return 1; fi; }
waitfor() { local i; for i in $(seq 1 300); do "$@" >/dev/null 2>&1 && return 0; sleep 0.1; done; return 1; }

export FLEET_CODEX_BIN=$HERE/stubs/codex-goal FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q XDG_DATA_HOME=%q\n[ "$1" != export ] || { cat "$FLEET_STATE/oc-export.json"; exit; }\nexec python3 %q "$@"\n' "$FLEET_STATE" "$XDG_DATA_HOME" "$HERE/stubs/opencode-server" > "$T/bin/opencode"
# ROUTE: it runs what the test puts in $T/route/cmd below its own process, since only ROUTE may add a tool
cat > "$T/bin/route" <<STUB
#!/usr/bin/env bash
case \${1:-} in --version|auth) exit 0 ;; mcp) exit 64 ;; esac
d=$T/route; mkdir -p "\$d"; touch "\$d/up"
while :; do
  if [ -f "\$d/cmd" ]; then
    mv "\$d/cmd" "\$d/doing"; bash "\$d/doing" > "\$d/out.tmp" 2>&1 < /dev/null; echo "rc=\$?" >> "\$d/out.tmp"; mv "\$d/out.tmp" "\$d/out"
  fi
  sleep 0.05
done &
trap 'kill \$!' EXIT
while printf '\n\xe2\x9d\xaf ' && IFS= read -r _; do :; done
STUB
chmod +x "$T/bin/route"; export FLEET_CLAUDE_BIN=$T/bin/route
chmod +x "$T/bin/opencode"; export FLEET_OPENCODE_BIN=$T/bin/opencode
touch "$FLEET_STATE/stub-codex.turns" "$FLEET_STATE/stub-codex.footer-gap"
printf '{"OC_STUB_V119": "1", "OC_STUB_TURNS": "1", "OC_STUB_STATUS": "0"}\n' > "$FLEET_STATE/oc-stub.json"
printf '[mcp_servers.usersrv]\ncommand = "x"\n' > "$CODEX_HOME/config.toml"
printf '{"mcp": {"usersrv": {"type": "local", "command": ["x"]}}}\n' > "$XDG_CONFIG_HOME/opencode/opencode.json"
printf '{}\n' > "$FLEET_CLAUDE_JSON"

field() { jq -c --arg n "$1" ".[\$n]$2" "$R"; }
sid() { field "$1" .session_id | tr -d '"'; }
pane() { field "$1" .pane | tr -d '"'; }
note() { field "$1" '.toolsHalt | [.id, .wait, .goal, .stopped, .sid]'; }
goal_() { # LANE: active, stopped, gone
  PYTHONPATH="$KIT/lib" python3 - "$1" <<'P'
import sys, fleet_tools_apply as a, fleet_mesh as m
print(a._goal(sys.argv[1], m.load_roster()[sys.argv[1]])[0])
P
}
is_() { [ "$(goal_ "$1")" = "$2" ]; }
says() { jq -e --arg n "$1" "$2" "$R"; }
count() { grep -c "^$2\$" "$FLEET_STATE/$1.turns" 2>/dev/null || true; }
more() { [ "$(count "$1" own)" -gt "$2" ]; }
prompted() { [ "$(count "$1" prompt)" = "$2" ]; }
quiet() { # LABEL LANE: no turn of its own for 3 s, in which an active goal would begin about ten
  local n; n=$(count "$2" own); sleep 3; eq "$1" 0 "$(( $(count "$2" own) - n ))"; }
answer() { PYTHONPATH="$KIT/lib" python3 -c 'import sys, fleet_mesh as m; m.deliver("DECIDE", sys.argv[1], "Q7 answered: a")' "$1"; }
as_route() { # COMMAND: -> OUT RC
  rm -f "$T/route/out"; printf '%s\n' "$1" > "$T/route/cmd.new"; mv "$T/route/cmd.new" "$T/route/cmd"
  waitfor test -f "$T/route/out" || { OUT="no answer from ROUTE's pane" RC=timeout; return; }
  OUT=$(sed '$d' "$T/route/out"); RC=$(sed -n '$s/^rc=//p' "$T/route/out"); }
start() { # CLI LANE
  mkdir -p "$T/work/$2"
  "$KIT/bin/fleet-goal" new "$T/$2.goal.json" --goal "the work of $2" --report-to ROUTE >/dev/null
  jq '.openCalls = [{id: "Q7", question: "which way?", status: "open", blocks: ([.phases[].id] + (.gates | keys))}]' "$T/$2.goal.json" > "$T/g.new" && mv "$T/g.new" "$T/$2.goal.json"
  "$KIT/bin/fleet-goal" condition "$T/$2.goal.json" > "$T/$2.cond"
  OUT=$("$FLEET" launch --cli "$1" --tools base --dir "$T/work/$2" "$2" goal "$T/$2.cond" 2>&1); eq "$1: a lane runs in a goal" 0 $? || printf '%s\n' "$OUT"
  t "$1: control: with an active goal it begins turns of its own" waitfor more "$2" 3; }
waits() { # CLI LANE
  OUT=$(FLEET_NAME=$2 "$KIT/bin/fleet-goal" wait "$T/$2.goal.json" 2>&1); eq "$1: its wait is taken" 0 $? || printf '%s\n' "$OUT"
  t "$1: the wait stops its goal" waitfor is_ "$2" stopped
  t "$1: and the note says so" waitfor says "$2" '.[$n].toolsHalt.stopped'; }
goes_on() { # CLI LANE HOW
  local n; answer "$2"; t "$1: the answer starts its goal ($3)" waitfor is_ "$2" active; n=$(count "$2" own)
  t "$1: and it works on" waitfor more "$2" "$n"
  t "$1: no note is left" waitfor says "$2" '.[$n].toolsHalt == null'; }
paused() { # CLI LANE: a person pauses its goal in its own pane
  if [ "$1" = codex ]; then
    tmux -L "$SOCK" send-keys -t "$(pane "$2")" -l '/goal pause'; tmux -L "$SOCK" send-keys -t "$(pane "$2")" Enter
  else
    curl -s -m 10 -o /dev/null -d '{"command": "goal", "arguments": "halt"}' "http://127.0.0.1:$(field "$2" .port)/session/$(sid "$2")/command"
  fi; }

printf 'Do the thing.\n' > "$T/p.txt"; mkdir -p "$T/work/ROUTE"
OUT=$("$FLEET" launch --cli claude --no-proof --role route --dir "$T/work/ROUTE" ROUTE prompt "$T/p.txt" 2>&1); eq "ROUTE runs" 0 $? || printf '%s\n' "$OUT"
t "its pane takes commands" waitfor test -e "$T/route/up"

for cli in codex opencode; do
  L=GWR$(printf '%s' "$cli" | cut -c1 | tr a-z A-Z)$$
  # ---- (1)
  printf '{"usersrv": {"status": "failed"}}\n' > "$FLEET_STATE/oc-mcp.json"  # so OpenCode has to be opened again for it
  start $cli "$L"; waits $cli "$L"
  quiet "$cli: no turn of its own while it waits" "$L"
  N=$(note "$L") S=$(sid "$L") P=$(pane "$L")
  printf '{"usersrv": {"status": "connected"}}\n' > "$FLEET_STATE/oc-mcp.json"
  t "$cli: control: it was started without the server" says "$L" '.[$n].tools.out | index("mcp:usersrv") != null'
  as_route "FLEET_TOOLS_APPLY_SPAWN=0 '$FLEET' tools add $L mcp:usersrv --now"; eq "$cli: ROUTE adds a tool while it waits" 0 "$RC" || printf '%s\n' "$OUT"
  OUT=$(python3 "$KIT/lib/fleet_tools_apply.py" run "$L" 2>&1); eq "$cli: the add is done" 0 $? || printf '%s\n' "$OUT"
  t "$cli: it was closed and opened again" test "$P" != "$(pane "$L")"; eq "$cli: in its own session" "$S" "$(sid "$L")"
  eq "$cli: it has the tool" '[["mcp:usersrv"],null]' "$(field "$L" '| [.tools.adds, (.tools.out | index("mcp:usersrv"))]')"
  if [ $cli = codex ]; then eq "$cli: also in its start" 0 "$(grep -c 'usersrv.*enabled=false' "$FLEET_STATE/launch/$L.sh")"
  else
    p=$(field "$L" .port)
    eq "$cli: also in its server" '["connected",null]' "$({ curl -s -m 10 "http://127.0.0.1:$p/mcp"; curl -s -m 10 "http://127.0.0.1:$p/config"; } | jq -sc '[.[0].usersrv.status, .[1].permission["usersrv_*"]]')"
  fi
  eq "$cli: its goal is still stopped" stopped "$(goal_ "$L")"; eq "$cli: with the same note" "$N" "$(note "$L")"
  quiet "$cli: and it begins no turn of its own" "$L"
  goes_on $cli "$L" "after the tool"

  # ---- (3)
  waits $cli "$L"; N=$(note "$L") n=$(count "$L" prompt)
  tmux -L "$SOCK" kill-pane -t "$(pane "$L")"
  "$FLEET" restore > "$T/restore.out" 2>&1; eq "$cli: restore" 0 $? || cat "$T/restore.out"
  t "$cli: it runs again" tmux -L "$SOCK" display-message -p -t "$(pane "$L")" ok; eq "$cli: in its session" "$S" "$(sid "$L")"
  t "$cli: it was told to read its goal file, in one turn" waitfor prompted "$L" "$((n + 1))"
  quiet "$cli: after which it begins none of its own" "$L"
  eq "$cli: the goal is stopped, the note the same" "stopped $N" "$(goal_ "$L") $(note "$L")"
  t "$cli: the wait stands" test -s "$FLEET_STATE/goal-wait/$L.json"
  goes_on $cli "$L" "after a restore"
  waits $cli "$L"; N=$(note "$L") n=$(count "$L" prompt)
  "$FLEET" park "$L" --no-compact > "$T/park.out" 2>&1; eq "$cli: parked while it waits" 0 $? || cat "$T/park.out"
  FLEET_RESUME_QUIET=1 "$FLEET" reopen "$L" > "$T/open.out" 2>&1; eq "$cli: opened as a restart of the fleet does it" 0 $? || cat "$T/open.out"
  # Codex asks "Resume paused goal?" over its input box when a session with a paused goal starts without a prompt
  [ $cli != codex ] || t "$cli: with its first prompt" waitfor prompted "$L" "$((n + 1))"
  quiet "$cli: and begins no turn of its own" "$L"; eq "$cli: the goal is stopped, the note the same" "stopped $N" "$(goal_ "$L") $(note "$L")"
  goes_on $cli "$L" "after a restart"

  # ---- (2)
  paused $cli "$L"; t "$cli: a person pauses its goal" waitfor is_ "$L" stopped; eq "$cli: which the kit has no note of" null "$(field "$L" .toolsHalt)"
  for how in reopen message; do
    "$FLEET" park "$L" --no-compact --force > "$T/park.out" 2>&1; eq "$cli: parked" 0 $? || cat "$T/park.out"
    if [ $how = reopen ]; then "$FLEET" reopen "$L" > "$T/open.out" 2>&1 || cat "$T/open.out"
    else "$FLEET" send "$L" "one more thing" > "$T/open.out" 2>&1 || cat "$T/open.out"; fi
    t "$cli: opened by a $how" waitfor says "$L" '.[$n].status == "live"'
    "$FLEET" tick > "$T/tick.out" 2>&1
    quiet "$cli: opened by a $how, a goal a person paused begins no turn" "$L"; eq "$cli: and is still paused" stopped "$(goal_ "$L")"
  done
  "$FLEET" stop "$L" >/dev/null 2>&1
done

# ---- (4)
printf '{"messages": [{"info": {"role": "user"}, "parts": [{"type": "text", "text": "do it"}]}, {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "worked"}]}]}\n' > "$FLEET_STATE/oc-export.json"
moves() { # LANE HOW CLI: parked while it waits, then moved
  "$FLEET" park "$1" --no-compact --force > "$T/park.out" 2>&1; eq "move $2: parked while it waits" 0 $? || cat "$T/park.out"
  # shellcheck disable=SC2086
  "$FLEET" move "$1" $2 > "$T/move.out" 2>&1; eq "move $2: done at the first try" 0 $? || cat "$T/move.out"
  eq "move $2: on its CLI, without the other session's note" "[\"$3\",\"live\",null]" "$(field "$1" '| [.cli, .status, .toolsHalt]')"
  t "move $2: its goal runs" waitfor is_ "$1" active; }
L=GWRM$$
start opencode "$L"; S=$(sid "$L"); waits opencode "$L"
moves "$L" "--cli codex" codex
waits codex "$L"
printf '{"type":"response_item","payload":{"type":"message","role":"assistant","content":"Codex work."}}\n' >> "$CODEX_HOME/sessions/rollout-stub-$(sid "$L").jsonl"
moves "$L" --back opencode; eq "move --back: in its old session" "$S" "$(sid "$L")"
"$FLEET" stop "$L" >/dev/null 2>&1
# the way back into a Codex session: its goal is paused, and Codex asks about it before it takes any text
: > "$FLEET_STATE/stub-codex.goal-menu"
L=GWRB$$
start codex "$L"; S=$(sid "$L"); waits codex "$L"
printf '{"type":"response_item","payload":{"type":"message","role":"assistant","content":"Codex work."}}\n' >> "$CODEX_HOME/sessions/rollout-stub-$S.jsonl"
moves "$L" "--cli opencode" opencode
waits opencode "$L"
moves "$L" --back codex; eq "move --back to codex: in its old session" "$S" "$(sid "$L")"
eq "move --back to codex: its question was answered with Esc, which leaves the old goal paused" esc "$(cat "$FLEET_STATE/$L.goalmenu")"
"$FLEET" stop "$L" >/dev/null 2>&1

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
