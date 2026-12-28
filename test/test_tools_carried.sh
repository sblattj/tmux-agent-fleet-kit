#!/usr/bin/env bash
# Lean tools, part 4 (#1135): a lane that starts again keeps its saved tool answer and what was added later, whichever way
# it starts. Real commands on the throwaway fleet of fleet_restart_all_common.sh: private tmux, temp state and homes, stubs.
#  (1) reopen  (2) a fresh reopen  (3) to another CLI and back  (4) restart of all  (5) prepare-restart and restore
#  (6) restore after the tmux server died  (7) a broken [mcp_deny]: nothing is stopped  (8) export and import
#  (9) PR lanes: start, sweep, a lane the timer starts, the shared lane
# Lanes: ANS an answer, ADD an answer and an addition, NONE no answer, OLD a row from before answers, BADA and BADD a row
# whose answer or additions can't be read. RESTART_TEST_FLEET: another tree's bin/fleet, for a red run. Exit 1 on any FAIL.
. "$(dirname "$0")/fleet_restart_all_common.sh"
KIT=$(cd "$(dirname "$FLEET")/.." && pwd -P)
export FLEET_CODEX_BIN=$HERE/stubs/codex-goal CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CLAUDE_JSON=$T/claude.json FLEET_CLAUDE_MANAGED_DIRS=$T/managed FLEET_PROOF_TIMEOUT=30 FLEET_PARK_CC_GAP=0 FLEET_PARK_WAIT=1
export FLEET_GOAL_REARM_SPAWN=0 FLEET_TICK_NO_MESH_SCAN=1
mkdir -p "$CODEX_HOME" "$T/managed"
echo '{"mcpServers":{"usersrv":{"command":"x"}}}' > "$FLEET_CLAUDE_JSON"
printf 'desks = ["ROUTE", "DECIDE", "AUTH"]\n[mcp_deny]\nworker = ["denied"]\n' > "$FLEET_ROLES_FILE"
cp "$FLEET_ROLES_FILE" "$T/good.toml"
printf 'desks = ["ROUTE", "DECIDE", "AUTH"]\n[mcp_deny]\nworker = "denied"\n' > "$T/broken.toml"

# the stub of the common file, which also writes a transcript, with the goal when it got one
cat > "$T/bin/claude" <<STUB
#!/usr/bin/env bash
[ "\${1:-}" != auth ] || exit 0
n=; s=; prev=; last=
for a in "\$@"; do case \$prev in -n) n=\$a ;; --session-id|--resume) s=\$a ;; esac; prev=\$a; last=\$a; done
mkdir -p "$T/typed"
f=$FLEET_CLAUDE_HOME/projects/slug/\$s.jsonl
said() { jq -nc --arg c "\$1" '{type:"user",timestamp:(now|todate),message:{role:"user",content:\$c}}' >> "\$f"; }
said x
case \$last in "/goal "*) said "<local-command-stdout>Goal set: \${last#/goal }</local-command-stdout>" ;; esac
printf '{"sessionId":"%s","pid":%s,"status":"idle","statusUpdatedAt":%s000}\n' "\$s" "\$\$" "\$(date +%s)" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
printf %s "\$\$" > "$T/typed/\$n.pid"
echo "\$s \$\$" >> "$T/typed/\$n.starts"
while printf '\n\xe2\x9d\xaf ' && IFS= read -r l; do
  case \$l in "/goal "*) said "<local-command-stdout>Goal set: \${l#/goal }</local-command-stdout>" ;; esac
done
STUB

A=TCANS$$ B=TCADD$$ N=TCNONE$$ O=TCOLD$$ D=TCBADA$$ E=TCBADD$$  # lane names no other test file uses
LANES="$A $B $N $O $D $E"
FULL=Workflow,ScheduleWakeup,ReportFindings  # what every worker's block ends with when it has everything
denied() { grep -o -- '--disallowed-tools=[^ ]*' "$FLEET_STATE/launch/$1.sh" | head -1 | tr -d "'\\\\"; }
left() { tail -1 "$FLEET_STATE/launch/$1.role.md" | grep '^Left out here' || echo "no line"; }
sig() { printf '%s | %s | %s' "$(jq -c --arg n "$1" '.[$n].tools // "no field"' "$R")" "$(denied "$1")" "$(left "$1")"; }
fieldof() { jq -c --arg n "$1" '.[$n].tools // "no field" | if type == "object" then del(.out) else . end' "$R"; }  # out is worked out anew at each start
tosay() { # a lane whose field can't be read: "says so" or "silent"
  case $(printf '%s\n' "$out" | grep -F "$1") in *"can't be read"*"starts with everything"*) echo "says so" ;; *) echo silent ;; esac
}
mark() { local n; for n in "$@"; do echo "# the start before" >> "$FLEET_STATE/launch/$n.sh"; done; }
carried() { # way lane...: each was started again, with the same field, block and line
  local way=$1 n; shift
  for n in "$@"; do
    t "$way: $n runs" waitfor up "$n"
    if tail -1 "$FLEET_STATE/launch/$n.sh" | grep -q '^# the start before'; then fail "$way: $n got a new launch script"; else pass "$way: $n got a new launch script"; fi
    eq "$way: $n has what it had" "$(cat "$T/sig.$n")" "$(sig "$n")"
  done
}

# ---- the fleet
run "$FLEET" desks up --no-proof --dir "$W"; eq "desks up" 0 "$rc" || said
for n in $LANES; do
  "$KIT/bin/fleet-goal" new "$T/$n.goal.json" --goal "the work of $n" --report-to ROUTE >/dev/null
  "$KIT/bin/fleet-goal" condition "$T/$n.goal.json" > "$T/$n.cond"
  set -- --no-proof --cli claude --dir "$W"
  case $n in "$N"|"$O") ;; *) set -- "$@" --tools base,web ;; esac
  run "$FLEET" launch "$@" "$n" goal "$T/$n.cond"; eq "launch $n" 0 "$rc" || said
done
for n in ROUTE DECIDE AUTH $LANES; do t "$n's stub runs" waitfor test -s "$T/typed/$n.starts"; done
edit --arg n "$B" '.[$n].tools.adds = ["agents"]'
edit --arg n "$O" 'del(.[$n].tools)'
edit --arg n "$D" '.[$n].tools.answer = ["base", 7]'
edit --arg n "$E" '.[$n].tools.adds = {"agents": true}'

# ---- (1) reopen
again() { local n; for n in "$@"; do "$FLEET" park "$n" --no-compact --force >/dev/null 2>&1; eq "$n is parked" parked "$(field "$n" status)"; done; }
again $LANES; mark $LANES
for n in $LANES; do
  f0=$(fieldof "$n")
  run "$FLEET" reopen "$n" --no-proof; eq "reopen $n" 0 "$rc" || said
  eq "reopen: the field of $n is as it was" "$f0" "$(fieldof "$n")"
  case $n in "$D"|"$E") eq "reopen: $n" "says so" "$(tosay "$n")" ;; *) eq "reopen: $n" silent "$(tosay "$n")" ;; esac
  sig "$n" > "$T/sig.$n"
done
has "the answer leaves the agents out" "$(denied "$A")," ",Agent,"
hasnt "the addition brings them back" "$(denied "$B")," ",Agent,"
has "and still leaves the rest out" "$(denied "$B")" "Workflow"
has "the line of the first says so" "$(left "$A")" "subagents: agents, "
hasnt "the line of the second doesn't" "$(left "$B")" "subagents: agents, "
eq "no answer stays marked" '"unanswered"' "$(jq -c --arg n "$N" '.[$n].tools.answer' "$R")"
eq "a row from before gets no field" '"no field"' "$(fieldof "$O")"
for n in $N $O $D $E; do
  eq "$n has everything but the worker block" "$(denied "$O")" "$(denied "$n")"; has "and that block" "$(denied "$n")" ",$FULL"
  hasnt "$n has the agents" "$(denied "$n")," ",Agent,"; hasnt "and the web" "$(denied "$n")," ",WebSearch,"
done
carried reopen $LANES

# ---- (2) fresh, with a handoff and with the goal
again $LANES; mark $LANES
for n in $LANES; do
  sid=$(field "$n" session_id)
  run "$FLEET" handoff "$n"; eq "handoff $n" 0 "$rc" || said
  case $n in "$B"|"$E") set -- --with-goal; cp "$T/$n.cond" "$FLEET_STATE/handoff/$n.goal.txt" ;; *) set -- ;; esac
  run "$FLEET" reopen "$n" --fresh "$@" --no-proof; eq "fresh $n" 0 "$rc" || said
  if [ "$sid" != "$(field "$n" session_id)" ]; then pass "it is another session"; else fail "it is another session"; fi
done
carried fresh $LANES

# ---- (3) to Codex and back
again $LANES
for n in $LANES; do
  f0=$(fieldof "$n")
  run "$FLEET" move "$n" --cli codex; eq "move $n" 0 "$rc" || said
  eq "$n is on Codex" codex "$(field "$n" cli)"
  same='if type == "object" then {answer, adds, at, by} else . end'
  eq "move: $n keeps answer, additions and when" "$(jq -c "$same" <<< "$f0")" "$(fieldof "$n" | jq -c "$same")"
  case $n in "$D"|"$E") eq "move: $n" "says so" "$(tosay "$n")" ;; esac
done
# what is out is worked out for Codex, from the same answer and additions, and the lane is told
cxout() { jq -r --arg n "$1" '.[$n].tools.out // [] | if type == "array" then "," + join(",") + "," else "none" end' "$R"; }
cxsays() { grep -o 'Left out here and in your subagents: [^.]*' "$FLEET_STATE/launch/$1.sh" | head -1; }
has "on Codex the answer leaves the agents out" "$(cxout "$A")" ",agents,"; has "and its lane is told" "$(cxsays "$A")" ": agents"
hasnt "on Codex too the addition brings them back" "$(cxout "$B")" ",agents,"; hasnt "and the line doesn't name them" "$(cxsays "$B")" "agents"
has "the agents are switched off for the first" "$(cat "$FLEET_STATE/launch/$A.sh")" "agents.enabled=false"
hasnt "and not for the second" "$(cat "$FLEET_STATE/launch/$B.sh")" "agents.enabled=false"
for n in $N $O $D $E; do
  eq "on Codex $n is told of nothing" "" "$(cxsays "$n")"; hasnt "and has the agents" "$(cat "$FLEET_STATE/launch/$n.sh")" "agents.enabled=false"
done
again $LANES; mark $LANES
for n in $LANES; do run "$FLEET" move "$n" --back; eq "move $n back" 0 "$rc" || said; eq "$n is on Claude" claude "$(field "$n" cli)"; done
carried "back" $LANES

# ---- (4) restart of all
pids() { local n o=; for n in ROUTE DECIDE AUTH $LANES; do o="$o$(cat "$T/typed/$n.pid") "; done; echo "$o"; }
quiet() { local n; for n in ROUTE DECIDE AUTH $LANES; do turn "$n" idle; done; }
quiet; mark $LANES; before=$(pids)
run "$FLEET" restart --all --wait 0 --no-proof; eq "restart of all" 0 "$rc" || said
for n in "$D" "$E"; do eq "restart of all: $n" "says so" "$(tosay "$n")" || said; done
carried "restart of all" $LANES

# ---- (5) prepare-restart, then restore
quiet; mark $LANES
run "$FLEET" prepare-restart --wait 0; eq "prepare-restart" 0 "$rc" || said
for n in $LANES; do t "$n is stopped" down "$n"; done
tm has-session 2>/dev/null || tm -f /dev/null new-session -d -x 200 -y 50 -s "$FLEET_TMUX_SESSION" -n home -c "$T"
run "$FLEET" restore; eq "restore on its record" 0 "$rc" || said
for n in "$D" "$E"; do eq "restore on its record: $n" "says so" "$(tosay "$n")" || said; done
carried "prepare-restart" $LANES

# ---- (6) restore after the server died
mark $LANES
kill_own_tmux "$FLEET_TMUX_SOCKET"
tm -f /dev/null new-session -d -x 200 -y 50 -s "$FLEET_TMUX_SESSION" -n home -c "$T"
for n in $LANES; do t "$n is down" down "$n"; done
run "$FLEET" restore --no-proof; eq "restore" 0 "$rc" || said
for n in "$D" "$E"; do eq "restore: $n" "says so" "$(tosay "$n")" || said; done
carried restore $LANES

# ---- (7) a broken [mcp_deny]: not one lane is stopped, and what to fix is said
quiet; cp "$T/broken.toml" "$FLEET_ROLES_FILE"; before=$(pids); rm -f "$ROLL"
sayswhat() { # label
  has "$1: it names the file and line" "$out" "roles.toml:3"
  has "$1: it names the first lane" "$out" "$A"; has "$1: and the last" "$out" "$O"
  has "$1: how to check" "$out" "fleet roles check"; has "$1: one desk still can" "$out" "fleet desks restart DESK"
}
for how in "restart --all --dry-run" "restart --all --wait 0 --no-proof" "restart --all --wait 0 --cut $A" \
           "prepare-restart --dry-run --wait 0" "prepare-restart --wait 0" "prepare-restart --wait 0 --cut $A"; do
  run "$FLEET" $how; eq "broken, $how: refused" 1 "$rc" || said
  sayswhat "$how"
  eq "$how: everyone runs on" "$before" "$(pids)"
  for n in ROUTE $LANES; do up "$n" || fail "$how: $n still runs"; done
  t "$how: no record" bash -c "test ! -e '$ROLL' && test ! -e '$FLEET_STATE/restart/record.json'"
  t "$how: no pause" test ! -e "$FLEET_STATE/pause.json"
  if [ -e "$FLEET_STATE/pause.json" ]; then "$FLEET" restore >/dev/null 2>&1; "$FLEET" resume >/dev/null 2>&1; before=$(pids); fi
done
for how in "restart --all --wait 0 --no-proof" "prepare-restart --wait 0"; do # ROUTE runs it: told now, not in a log
  run env FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" $how; eq "broken, ROUTE runs $how: refused" 1 "$rc" || said
  sayswhat "ROUTE: $how"
  hasnt "ROUTE: $how does not go on by itself" "$out" "goes on by itself"
done
run "$FLEET" desks restart AUTH --no-proof; eq "broken: one desk by name restarts" 0 "$rc" || said
again $LANES
run "$FLEET" restart --all --dry-run; eq "broken, no worker runs: not refused" 0 "$rc" || said
cp "$T/good.toml" "$FLEET_ROLES_FILE"
for n in $LANES; do run "$FLEET" reopen "$n" --no-proof; eq "mended: reopen $n" 0 "$rc" || said; done
carried mended $LANES

# ---- (8) export and import
run "$FLEET" export --to "$T/fleet.json"; eq "export" 0 "$rc" || said
for n in $D $E; do eq "the export says $n's answer stays here" 1 "$(printf '%s\n' "$out" | grep -F "$n" | grep -c "tool answer can't be read")"; done
( # another computer: its own state, homes and session
  export FLEET_STATE=$T/new FLEET_CONFIG_DIR=$T/newconfig FLEET_ROLES_FILE=$T/newconfig/roles.toml FLEET_TMUX_SESSION=new FLEET_NO_DESKS=1
  mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR"; R=$FLEET_STATE/roster.json; FAILS=0
  tm new-session -d -x 200 -y 50 -s new -n home -c "$T"
  run "$FLEET" import "$T/fleet.json" --apply; eq "import" 0 "$rc" || said
  same='if type == "object" then {answer, adds, at, by} else . end'
  for n in $A $B $N; do
    eq "import: $n: no start here yet, so nothing says what is left out" null "$(fieldof "$n" | jq -c .out)"
    eq "import: $n keeps answer, additions and when" "$(jq -c --arg n "$n" ".[\$n].tools | $same" "$T/state/roster.json")" "$(fieldof "$n" | jq -c "$same")"
  done
  for n in $O $D $E; do eq "import: $n has no field" '"no field"' "$(fieldof "$n")"; done
  rm "$FLEET_STATE/schedule/hold"  # what the human's `schedule start` does, without its timers
  for n in $LANES; do
    run "$FLEET" reopen "$n" --no-proof; eq "import: $n starts" 0 "$rc" || said
    eq "import: $n's block" "$(cut -d'|' -f2 "$T/sig.$n" | tr -d ' ')" "$(denied "$n" | tr -d ' ')"
    "$FLEET" stop "$n" >/dev/null 2>&1
  done
  exit "$FAILS"
); FAILS=$((FAILS + $?))
jq '.tools = ["base", "mcp:claude.ai Mail"]' "$T/$A.goal.json" > "$T/g" && cp "$T/g" "$T/$A.goal.json"
run "$FLEET" export --to "$T/fleet2.json"
eq "the goal file's tools travel" '["base","mcp:claude.ai Mail"]' "$(jq -c --arg n "$A" '.lanes[] | select(.row.name == $n) | .goal.tools' "$T/fleet2.json")"
for n in $LANES; do "$FLEET" stop "$n" >/dev/null 2>&1; done

# ---- (9) PR lanes
P=$FLEET_STATE/pr-loops.json
REPO=tcw$$
echo "{\"prSweep\": {\"repos\": [\"example/$REPO\"]}}" > "$FLEET_STATE/watch.json"
snap() { # number
  jq -cn --arg k "example/$REPO#$1" --arg u "https://github.com/example/$REPO/pull/$1" '{pr: {key: $k, state: "open", headSha: ("a" * 40), author: "fixture-author", host: "github",
    build: "failing", reviewState: "pending", url: $u}, me: {ids: ["fixture-author"]}, threads: [], tasks: []}' > "$T/snap-$1.json"
}
lane() { jq -r --arg k "example/$REPO#$1" '.loops[$k].lane // "none"' "$P"; }
kept() { jq -c --arg k "example/$REPO#$1" '.loops[$k].tools // "no field"' "$P"; }
answer() { jq -c --arg n "$1" '.[$n].tools.answer // "none"' "$R"; }
gone() { "$FLEET" stop "$1" >/dev/null 2>&1; "$FLEET" forget "$1" >/dev/null 2>&1; eq "$1 is gone" "" "$(field "$1" cli)"; }
for i in 1 2 3 4 5 6; do snap $i; done
start() { local i=$1; shift; run "$FLEET" pr-loop start "example/$REPO#$i" "$T/snap-$i.json" --as author --cli claude --dir "$W" --no-proof "$@"; }
start 1 --tools base,web; eq "start with an answer" 0 "$rc" || said
eq "its lane has it" '["base","web"]' "$(answer "$(lane 1)")"; eq "the registry keeps it" '["base","web"]' "$(kept 1)"
start 2; eq "start without one" 0 "$rc" || said
eq "its lane is unanswered" '"unanswered"' "$(answer "$(lane 2)")"; eq "the registry has none" '"no field"' "$(kept 2)"
start 3 --tools base,desktop; eq "desktop is refused" 1 "$rc"
mkdir -p "$T/proj"; echo '{"mcpServers":{"projsrv":{"command":"x"}}}' > "$T/proj/.mcp.json"
fromdir() { run env FLEET_DIR="$1" "$FLEET" pr-loop start "example/$REPO#3" "$T/snap-3.json" --as author --cli claude --dry-run --tools base,mcp:projsrv; }
fromdir "$T/proj"; eq "a server of the folder the lane starts in is known" 0 "$rc" || said
fromdir "$W"; eq "and in another folder it is not" 1 "$rc"
echo '{' > "$T/proj/.mcp.json"; fromdir "$T/proj"; has "a server file that can't be read is said" "$out" "can't read"
start 3 --tools base,tool:ReportFindings --cli codex; eq "a name Codex can't give is refused" 1 "$rc"
mkdir -p "$CODEX_HOME/plugins/cache/shop/pl/1.0/.codex-plugin"; cp "$CODEX_HOME/config.toml" "$T/noplugin.toml" 2>/dev/null || : > "$T/noplugin.toml"
echo '{"name":"pl"}' > "$CODEX_HOME/plugins/cache/shop/pl/1.0/.codex-plugin/plugin.json"
echo '{"mcpServers":{"plugsrv":{"command":"x"}}}' > "$CODEX_HOME/plugins/cache/shop/pl/1.0/.mcp.json"
printf '\n[plugins."pl@shop"]\nenabled = true\n' >> "$CODEX_HOME/config.toml"
if python3 -c 'import tomllib' 2>/dev/null; then  # Codex's settings can't be read without it
  start 3 --tools base,mcp:plugsrv --cli codex --dry-run; eq "a server of a Codex plugin is known, as at a launch" 0 "$rc" || said
else echo "SKIP a server of a Codex plugin: this python3 has no tomllib"; fi
start 3 --tools base,mcp:nosuch --cli codex --dry-run; eq "and one nobody has is refused" 1 "$rc"
cp "$T/noplugin.toml" "$CODEX_HOME/config.toml"
start 3 --tools bsae; eq "a misspelled name is refused" 1 "$rc"; eq "and nothing is registered" none "$(lane 3)"
run "$FLEET" pr-loop start "example/$REPO#3" --as author --cli claude --dry-run --tools base,web; has "a dry run shows it" "$out" "--tools base,web"
start 1 --tools base; has "a running lane keeps what it has, and that is said" "$out" "--tools is not used"
eq "so does the registry" '["base","web"]' "$(kept 1)"
l1=$(lane 1); l2=$(lane 2); gone "$l1"; gone "$l2"
sweep() { local i=$1; shift; run "$FLEET" pr-loop sweep "$T/snap-$i.json" --cli claude --dir "$W" --no-proof "$@"; }
sweep 1; eq "a sweep starts it again" "0 $l1" "$rc $(lane 1)" || said; eq "with its answer" '["base","web"]' "$(answer "$l1")"
sweep 2; eq "and the other" 0 "$rc" || said; eq "without one" '"unanswered"' "$(answer "$l2")"
sweep 3 --tools base,web; eq "a sweep takes an answer" 0 "$rc" || said
eq "for the lane it starts" '["base","web"] ["base","web"]' "$(answer "$(lane 3)") $(kept 3)"
gone "$l1"; jq --arg k "example/$REPO#1" '.loops[$k].tools = ["base", "web", "mcp:goneserver"]' "$P" > "$T/p" && cp "$T/p" "$P"
sweep 1; eq "a server that is gone since doesn't keep the lane down" "0 $l1" "$rc $(lane 1)" || said; has "the rest counts" "$(left "$l1")" "subagents: agents, "
has "and it is said" "$out" "no MCP server 'goneserver' on this box"
eq "and the answer stays whole" '["base","web","mcp:goneserver"] ["base","web","mcp:goneserver"]' "$(answer "$l1") $(kept 1)"
gone "$l1"; jq --arg k "example/$REPO#1" '.loops[$k].tools = ["base", 7]' "$P" > "$T/p" && cp "$T/p" "$P"
sweep 1; eq "a saved answer that can't be read" 0 "$rc" || said; eq "is no lean start" '"unanswered"' "$(answer "$l1")"
has "and that is said" "$out" "starts with everything"
gone "$l1"; jq --arg k "example/$REPO#1" '.loops[$k].tools = ["base", "web", "tool:ReportFindings"]' "$P" > "$T/p" && cp "$T/p" "$P"
sweep 1 --cli codex; eq "a name that only Claude has doesn't keep a Codex lane down" "0 codex" "$rc $(field "$l1" cli)" || said
eq "and the answer stays whole there" '["base","web","tool:ReportFindings"]' "$(answer "$l1")"
has "what the rest leaves out is out on Codex" "$(cxout "$l1")" ",agents,"; has "and the lane is told" "$(cxsays "$l1")" ": agents"
run "$FLEET" launch --cli codex --dir "$W" --no-proof --needs browser "TCCDX$$" prompt hi; eq "control: Codex has no cdp-toolkit here" 1 "$rc"; has "and that is the reason" "$out" "--needs browser for codex"
run "$FLEET" launch --cli codex --dir "$W" --no-proof --tools base,browser "TCCDX$$" prompt hi; eq "nor does an answer given now start without it" 1 "$rc"; has "for the same reason" "$out" "--needs browser for codex"
eq "and neither left a lane" "" "$(field "TCCDX$$" cli)"
gone "$l1"; jq --arg k "example/$REPO#1" '.loops[$k].tools = ["base", "browser"]' "$P" > "$T/p" && cp "$T/p" "$P"
sweep 1 --cli codex; eq "a saved browser doesn't keep a Codex lane down" "0 codex" "$rc $(field "$l1" cli)" || said
has "and it is said that it's missing" "$out" "tools: dropped: browser: "
eq "the answer keeps the browser" '["base","browser"] ["base","browser"]' "$(answer "$l1") $(kept 1)"
eq "and the lane is not one that needs it" "" "$(field "$l1" needs)"
again "$l1"; run "$FLEET" reopen "$l1" --no-proof; eq "it can be reopened" "0 live" "$rc $(field "$l1" status)" || said
has "and that is said again" "$out" "tools: dropped: browser: "; eq "with its answer whole" '["base","browser"]' "$(answer "$l1")"
again "$l1"; edit --arg n "$l1" '.[$n].needs = "browser"'
run "$FLEET" reopen "$l1" --no-proof; eq "control: a lane whose row needs the browser is still refused" "1 parked" "$rc $(field "$l1" status)" || said
edit --arg n "$l1" '.[$n].needs = null'
gone "$l1"; cp "$CODEX_HOME/config.toml" "$T/codex.toml" 2>/dev/null || : > "$T/codex.toml"
printf '\n[mcp_servers.cdp-toolkit]\ncommand = "bun"\nargs = ["run", "/fixture/cdp-toolkit/src/server.ts"]\n' >> "$CODEX_HOME/config.toml"
sweep 1 --cli codex; eq "where Codex has the browser, the lane gets it" "0 codex browser" "$rc $(field "$l1" cli) $(field "$l1" needs)" || said
hasnt "and nothing is dropped" "$out" "tools: dropped"; cp "$T/codex.toml" "$CODEX_HOME/config.toml"

# with shared lanes on, a PR's answer is for its own lane only
for i in 1 2 3; do gone "$(lane $i)"; done; echo '{"loops":{}}' > "$P"
run "$FLEET" pr-lanes on; eq "pr-lanes on" 0 "$rc" || said
start 4 --tools bsae; eq "a misspelled name is refused there too" "1 none" "$rc $(lane 4)" || said
start 4 --tools base,mcp:usersvr; eq "so is a misspelled server" "1 none" "$rc $(lane 4)" || said
start 4 --tools base,web; eq "a PR goes to the shared lane" "0 prs-authored" "$rc $(lane 4)" || said
eq "which is not narrowed" '"unanswered"' "$(answer prs-authored)"; eq "the PR keeps the answer" '["base","web"]' "$(kept 4)"
has "and that is said" "$out" "shared"
start 5; eq "a second one, with none" 0 "$rc" || said
start 5 --tools base,web; eq "an answer given later is kept too" '0 ["base","web"]' "$rc $(kept 5)" || said
eq "and the shared lane is as it was" '"unanswered"' "$(answer prs-authored)"
jq --arg k "example/$REPO#5" 'del(.loops[$k].tools)' "$P" > "$T/p" && cp "$T/p" "$P"
start 6; eq "and a third" 0 "$rc" || said
mkdir -p "$HOME/.claude/projects/slug"  # where the launcher looks for a first start
cat > "$T/bin/goalclaude" <<STUB
#!/usr/bin/env bash
prev=; s=  # the timer has no --no-proof: the launcher wants a transcript that shows the goal
for a in "\$@"; do case \$prev in --session-id|--resume) s=\$a ;; esac; prev=\$a; done
printf '%s\n' '{"type":"user","message":{"role":"user","content":"<local-command-stdout>Goal set: pr lane</local-command-stdout>"}}' >> "$HOME/.claude/projects/slug/\$s.jsonl"
exec "$T/bin/claude" "\$@"
STUB
chmod +x "$T/bin/goalclaude"
timer() { # number: the timer finds a handoff to a lane of its own that never started
  jq --arg k "example/$REPO#$1" --arg to "TCPR$1x$$" '.loops[$k].handoff = {id: ("prh-" + $to), from: "prs-authored", to: $to, step: "begun",
    at: "2026-12-01T10:00:00Z", by: "ROUTE", why: "code", tries: 0}' "$P" > "$T/p" && cp "$T/p" "$P"
  run env FLEET_CLAUDE_BIN="$T/bin/goalclaude" "$FLEET" pr-lanes sync
}
timer 4; eq "the timer starts its own lane" "TCPR4x$$" "$(lane 4)" || said; eq "with its answer" '["base","web"]' "$(answer "TCPR4x$$")"
timer 5; eq "and one without an answer" "TCPR5x$$" "$(lane 5)" || said; eq "unanswered" '"unanswered"' "$(answer "TCPR5x$$")"
jq --arg k "example/$REPO#6" '.loops[$k].tools = {"answer": 7}' "$P" > "$T/p" && cp "$T/p" "$P"
timer 6; eq "and one that can't be read" "TCPR6x$$" "$(lane 6)" || said; eq "with everything" '"unanswered"' "$(answer "TCPR6x$$")"
# a start that failed after the PR had moved: every later sweep finishes that handoff first, so the PR would stay stuck
snap 7; start 7; eq "a PR for a Codex lane" 0 "$rc" || said
jq --arg k "example/$REPO#7" --arg to "TCPR7x$$" '.loops[$k].tools = ["base", "browser"] | .loops[$k].handoff = {id: ("prh-" + $to), from: "prs-authored",
  to: $to, step: "moved", at: "2026-12-01T10:00:00Z", by: "ROUTE", why: "code", tries: 8} | .loops[$k].cli = "codex" | .loops[$k].lane = $to' "$P" > "$T/p" && cp "$T/p" "$P"
sweep 7 --cli codex; eq "a Codex lane with a saved browser gets out of a failed start" "TCPR7x$$ codex" "$(lane 7) $(field "TCPR7x$$" cli)" || said
t "and the log says so" grep -rq "starts with everything" "$FLEET_STATE/log"
eq "the shared lane is still unanswered" '"unanswered"' "$(answer prs-authored)"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
