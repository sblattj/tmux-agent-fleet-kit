#!/usr/bin/env bash
# Tests for issue #246: fleet desks restart brings a desk's standing Monitor back. Before the stop, a desk that reads
# claude session status `shell` has its still-running background tasks read from its transcript
# (lib/fleet_bg_tasks.py), recorded to $FLEET_STATE/desks/<DESK>.rearm.json, and handed to the resume as its first
# prompt (`claude --resume SID -- "<prompt>"`), which names each Monitor's exact input.
# The acceptance case: a stub desk runs a standing watch as a child of its pane (as a Monitor does); the restart reaps
# it with the old pane; with the fix a new copy runs in the new pane, on the old tree none does.
# Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME. The stub claude stands in for the agent: it runs the
# `command` of each `Monitor {json}` line of its resume prompt in the background, in its own pane.
# REARM_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${REARM_TEST_FLEET:-$HERE/../bin/fleet}
LIB=$HERE/../lib/fleet_bg_tasks.py
T=$(mktemp -d "${TMPDIR:-/tmp}/rearmtest.XXXXXX")
export FLEET_TMUX_SOCKET=rearmtest-$$
export FLEET_TMUX_SESSION=rat
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_BG_SESSION=ratbg
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$T/cmd" "$T/prompt"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$? p
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  for p in $(cat "$T/watch.pids" 2>/dev/null); do kill "$p" 2>/dev/null; done
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! has "$@"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
alive() { [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- (1) lib/fleet_bg_tasks.py on a synthetic transcript (only on a tree that has it)
iso() { python3 -c 'import datetime,sys; print(datetime.datetime.fromtimestamp(float(sys.argv[1]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))' "$1"; }
mon() { # id ts description command timeout_ms [extra json]
  local x=${6:-}; [ -n "$x" ] || x='{}'
  jq -cn --arg id "$1" --arg ts "$2" --arg d "$3" --arg c "$4" --argjson tm "$5" --argjson x "$x" \
    '{type:"assistant",timestamp:$ts,message:{role:"assistant",content:[{type:"tool_use",id:$id,name:"Monitor",input:({description:$d,command:$c,timeout_ms:$tm}+$x)}]}}'
}
res() { jq -cn --arg id "$1" --arg ts "$2" --arg txt "$3" '{type:"user",timestamp:$ts,message:{role:"user",content:[{type:"tool_result",tool_use_id:$id,content:$txt}]}}'; }
WCMD="echo \$\$ >> $T/watch.pids; while :; do touch $T/beat; sleep 0.3; done"
fixture() { # file since-epoch -> a transcript with one live Monitor (WCMD) and every kind of ended or stale task
  local f=$1 s=$2 now; now=$(iso $(( s + 2 )))
  {
    printf '{"type":"user","timestamp":"%s","message":{"role":"user","content":"desk work"}}\n' "$(iso $(( s - 100 )))"
    mon toolu_OLD "$(iso $(( s - 50 )))" "older pane watch" "sleep 1000" 3600000            # before the pane: died with it
    res toolu_OLD "$(iso $(( s - 50 )))" "Monitor started (task bold0001, expires in 60m)"
    mon toolu_LIVE "$now" "standing test watch" "$WCMD" 3600000                             # the live one
    res toolu_LIVE "$now" "Monitor started (task blive001, expires in 60m unless the source ends first)"
    mon toolu_DUP "$now" "standing test watch" "$WCMD" 3600000                              # same input twice: listed once
    res toolu_DUP "$now" "Monitor started (task bdup0001, expires in 60m)"
    mon toolu_DONE "$now" "finished watch" "true" 3600000
    res toolu_DONE "$now" "Monitor started (task bdone001, expires in 60m)"
    printf '{"type":"queue-operation","content":"<task-notification>\\n<task-id>bdone001</task-id>\\n<status>completed</status>\\n</task-notification>"}\n'
    mon toolu_EXP "$now" "expired watch" "sleep 1001" 3600000
    res toolu_EXP "$now" "Monitor started (task bexp0001, expires in 60m)"
    printf '{"type":"user","timestamp":"%s","message":{"role":"user","content":"<task-notification>\\n<task-id>bexp0001</task-id>\\n<event>[Monitor expired after 60m]</event>\\n</task-notification>"}}\n' "$now"
    mon toolu_TMO "$(iso $(( s + 1 )))" "timed out watch" "sleep 1002" 1                      # 1 ms timeout: long over
    res toolu_TMO "$now" "Monitor started (task btmo0001, expires in 0m)"
    mon toolu_PER "$(iso $(( s + 1 )))" "persistent watch" "sleep 1003" 1 '{"persistent":true}'  # persistent: no expiry
    res toolu_PER "$now" "Monitor started (task bper0001)"
    jq -cn --arg ts "$now" '{type:"assistant",timestamp:$ts,message:{content:[{type:"tool_use",id:"toolu_SH",name:"Bash",input:{command:"sleep 1004",run_in_background:true,description:"stopped shell"}}]}}'
    res toolu_SH "$now" "Command running in background with ID: bsh00001. Output is being written to: /tmp/x"
    jq -cn --arg ts "$now" '{type:"assistant",timestamp:$ts,message:{content:[{type:"tool_use",id:"toolu_KILL",name:"TaskStop",input:{task_id:"bsh00001"}}]}}'
    jq -cn --arg ts "$now" '{type:"assistant",timestamp:$ts,message:{content:[{type:"tool_use",id:"toolu_SH2",name:"Bash",input:{command:"sleep 1005",run_in_background:true,description:"running shell"}}]}}'
    res toolu_SH2 "$now" "Command running in background with ID: bsh00002"
    # #1096: Claude moved these foreground commands to the background itself: one still runs, one ended
    for x in "MV bmov0001 1007 moved_shell" "MV2 bmov0002 1008 ended_move"; do
      set -- $x
      jq -cn --arg ts "$now" --arg i "toolu_$1" --arg c "sleep $3" --arg d "$4" '{type:"assistant",timestamp:$ts,message:{content:[{type:"tool_use",id:$i,name:"Bash",input:{command:$c,description:$d,timeout:1}}]}}'
      res "toolu_$1" "$now" "Command was moved to the background (ID: $2) after running for 2s. Output is being written to: /tmp/x." \
        | jq -c --arg t "$2" '.toolUseResult={stdout:"",backgroundTaskId:$t,backgroundOutputPath:"/tmp/x",timedOutAfterMs:2000}'
    done
    printf '{"type":"queue-operation","operation":"enqueue","content":"<task-notification>\\n<task-id>bmov0002</task-id>\\n<status>completed</status>\\n</task-notification>"}\n'
    # an ordinary foreground command that only prints such a text is no background task
    jq -cn --arg ts "$now" '{type:"assistant",timestamp:$ts,message:{content:[{type:"tool_use",id:"toolu_CAT",name:"Bash",input:{command:"cat old.log",description:"printed text"}}]}}'
    res toolu_CAT "$now" "Command running in background with ID: bfake001." | jq -c '.toolUseResult={stdout:"x"}'
    # a replay record with no timestamp (Claude writes these too): never a start of its own
    jq -cn '{type:"api-request-blob",message:{content:[{type:"tool_use",id:"toolu_BLOB",name:"Monitor",input:{description:"blob",command:"sleep 1006",timeout_ms:3600000}}]}}'
    res toolu_BLOB "$now" "Monitor started (task bblob001)"
    # odd records: ids that are no strings, half a character in a description, and a command with a secret and no description
    printf '%s\n' '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":["x"],"content":"x"}]}}' '{"type":"assistant","message":{"content":[{"type":"tool_use","id":["x"],"name":"Bash","input":{}},{"type":"tool_use","id":"toolu_K","name":"TaskStop","input":{"task_id":["x"]}}]}}'
    # a stop that was refused ended nothing
    printf '%s\n' '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"toolu_K2","name":"TaskStop","input":{"task_id":"bsh00002"}}]}}' '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"toolu_K2","is_error":true,"content":"no"}]}}'
    # one refused because the task was over already says it ended
    jq -cn --arg ts "$now" '{type:"assistant",timestamp:$ts,message:{content:[{type:"tool_use",id:"toolu_SH3",name:"Bash",input:{command:"sleep 1009",run_in_background:true,description:"over shell"}}]}}'
    res toolu_SH3 "$now" "Command running in background with ID: bsh00003"
    printf '%s\n' '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"toolu_K3","name":"TaskStop","input":{"task_id":"bsh00003"}}]}}' '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"toolu_K3","is_error":true,"content":"<tool_use_error>Task bsh00003 is not running (status: completed)</tool_use_error>"}]}}'
    echo 'not json'
  } | sed 's/"persistent watch"/"persistent watch \\ud83d"/' > "$f"
}
if [ -f "$LIB" ]; then
  s0=$(date +%s); fixture "$T/unit.jsonl" "$s0"
  out=$(python3 "$LIB" live --transcript "$T/unit.jsonl" --since "$(iso "$s0")" --now $(( s0 + 10 ))); rc=$?
  eq "bg_tasks: live exits 0" 0 "$rc"
  eq "bg_tasks: the live tasks are the Monitor, the persistent one, the moved and the running shell" \
    "blive001 bmov0001 bper0001 bsh00002" "$(printf '%s' "$out" | jq -r '[.[].task_id] | sort | join(" ")')"
  eq "bg_tasks: the live Monitor keeps its exact command" "$WCMD" "$(printf '%s' "$out" | jq -r '.[] | select(.task_id=="blive001") | .input.command')"
  out2=$(python3 "$LIB" live --transcript "$T/unit.jsonl"); rc=$?
  t "bg_tasks: without --since the older pane's Monitor counts" has "$out2" bold0001
  printf '%s' "$out" | jq '{tasks:.}' > "$T/unit.spec.json"
  mkdir -p "$T/withsub/subagents"; cp "$T/unit.jsonl" "$T/withsub.jsonl"; fixture "$T/withsub/subagents/agent-a1.jsonl" "$s0"
  sed -i.bak 's/bsh00002/bsubcmd1/g; s/blive001/bsubmon1/g; s/sleep 100/sleep 200/g' "$T/withsub/subagents/agent-a1.jsonl"
  out3=$(python3 "$LIB" live --transcript "$T/withsub.jsonl" --since "$(iso "$s0")" --now $(( s0 + 10 )))
  t "bg_tasks: a subagent's running command is listed too" has "$out3" bsubcmd1
  t "bg_tasks: but not its Monitor, which is not the session's to re-arm" hasnt "$out3" bsubmon1
  nm() { # INPUT-JSON [names args]: how one moved command is named
    local i=$1; shift
    { printf '{"type":"assistant","timestamp":"%s","message":{"content":[{"type":"tool_use","id":"n1","name":"Bash","input":%s}]}}\n' "$(iso "$s0")" "$i"
      jq -cn '{type:"user",message:{content:[{type:"tool_result",tool_use_id:"n1",content:"moved"}]},toolUseResult:{backgroundTaskId:"bnam0001"}}'; } > "$T/n.jsonl"
    python3 "$LIB" names --transcript "$T/n.jsonl" "$@" 2>&1; }
  eq "names: a command with no description is named by its program and task id, never its text" "Bash curl (task bnam0001)" "$(nm '{"command":"curl -H \"Authorization: Bearer sk-abc\" https://x"}')"
  eq "names: nor by a variable set before it" "Bash (task bnam0001)" "$(nm '{"command":"GH_TOKEN=ghp_abc gh api x"}')"
  eq "names: control characters and half characters are dropped" "Bash Watch [2J x" "$(nm '{"command":"x","description":"Watch \u001b[2J\u0007 x\ud83d"}')"
  eq "names --moved: one inside its own timeout (120 s when it names none)" "Bash w" "$(nm '{"command":"x","description":"w"}' --moved --now $(( s0 + 100 )))"
  eq "names --moved: past it, nothing" "" "$(nm '{"command":"x","description":"w"}' --moved --now $(( s0 + 121 )))"
  eq "names --moved: its own timeout counts" "Bash w" "$(nm '{"command":"x","description":"w","timeout":600000}' --moved --now $(( s0 + 599 )))"
  eq "names --moved: a command started in the background on purpose is not one" "" "$(nm '{"command":"x","description":"w","run_in_background":true}' --moved --now $(( s0 + 1 )))"
  eq "names: nor by a first word that looks like a key" "Bash (task bnam0001)" "$(nm '{"command":"ghp_0123456789012345678901234567890123456789 x"}')"
  nm '{"command":"npm test","description":"w"}' > /dev/null; sed "s/$(iso "$s0")/$(iso $(( s0 + 300 )))/; s/n1/n2/g; s/bnam0001/bnam0002/" "$T/n.jsonl" > "$T/n2.jsonl"; cat "$T/n2.jsonl" >> "$T/n.jsonl"
  eq "names --moved: the same command moved twice, the later one still runs" "Bash w" "$(python3 "$LIB" names --moved --transcript "$T/n.jsonl" --now $(( s0 + 302 )))"
  pr=$(python3 "$LIB" prompt --spec "$T/unit.spec.json" --desk DECIDE)
  eq "bg_tasks: the prompt has two Monitor lines" 2 "$(printf '%s\n' "$pr" | grep -c '^Monitor {')"
  t "bg_tasks: the prompt says re-arm first" has "$pr" "re-arm each standing Monitor with exactly this input"
  t "bg_tasks: the shell is named but flagged as not a blind replay" has "$pr" "never a one-shot such as a push or a deploy"
  eq "bg_tasks: an empty spec gives no prompt" "" "$(echo '[]' > "$T/e.json"; python3 "$LIB" prompt --spec "$T/e.json" --desk DECIDE)"
fi

# ---- (2) the acceptance case: a stub desk with a standing watch, restarted
# stub claude: record argv per lane name; after `--resume SID --`, treat the next arg as the resume prompt and run each
# `Monitor {json}` line's command in the background (what the agent does when it re-arms); run $T/cmd/<name> files
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
n=; prev=; rp=; dd=0
for a in "\$@"; do
  [ "\$prev" = -n ] && n=\$a
  if [ "\$dd" = 1 ]; then rp=\$a; dd=2; fi
  [ "\$a" = -- ] && [ "\$dd" = 0 ] && dd=1
  prev=\$a
done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n"
printf '%s\n' "\${CLAUDE_CODE_AUTO_COMPACT_WINDOW-unset}" > "$T/argv/\$n.window"
if [ -n "\$rp" ]; then
  printf '%s' "\$rp" > "$T/prompt/\$n"
  while IFS= read -r j; do  # in this shell (no pipe subshell), so each watch stays a child of the stub
    c=\$(printf '%s' "\$j" | jq -r .command); bash -c "\$c" &
  done < <(printf '%s\n' "\$rp" | sed -n 's/^Monitor //p')
fi
printf '> '
while :; do
  f="$T/cmd/\$n"
  if [ -f "\$f" ]; then mv "\$f" "\$f.run"; bash "\$f.run"; fi
  sleep 0.2
done
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
live() { local p; p=$(pane "$1"); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
status() { printf '{"pid":1,"sessionId":"%s","status":"%s"}\n' "$(sid "$1")" "$2" > "$FLEET_CLAUDE_HOME/sessions/$1.json"; }
LOG=$FLEET_STATE/log/desk-restart-DECIDE.log
watchpid() { tail -1 "$T/watch.pids" 2>/dev/null; }
fresh_beat() { [ -f "$T/beat" ] && [ $(( $(date +%s) - $(stat -c %Y "$T/beat" 2>/dev/null || stat -f %m "$T/beat") )) -le 2 ]; }

out=$("$FLEET" desks up --no-proof --dir "$W" --only route,decide 2>&1); rc=$?
t "setup: desks up --only route,decide exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "setup: DECIDE is live" live DECIDE
printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid ROUTE).jsonl"
dsid=$(sid DECIDE); oldp=$(pane DECIDE)
at=$(jq -r '.DECIDE.at' "$R"); s1=$(python3 -c 'import datetime,sys; print(int(datetime.datetime.fromisoformat(sys.argv[1].replace("Z","+00:00")).timestamp()))' "$at")
fixture "$FLEET_CLAUDE_HOME/projects/slug/$dsid.jsonl" "$s1"
# the standing watch runs as a child of DECIDE's pane, the way a Monitor's command does
# beside it, then mv: the stub polls $T/cmd/DECIDE and could take a half-written file and run nothing (Q822)
printf 'bash -c %q &\n' "$WCMD" > "$T/cmd/.DECIDE.tmp" && mv "$T/cmd/.DECIDE.tmp" "$T/cmd/DECIDE"
t "setup: the standing watch runs in DECIDE's pane" until_ok 40 bash -c 'p=$(tail -1 "$1" 2>/dev/null); [ -n "$p" ] && kill -0 "$p"' _ "$T/watch.pids"
w1=$(watchpid)
t "setup: its heartbeat is fresh" until_ok 20 fresh_beat
status DECIDE shell

# #1096: a command Claude moved to the background after a moment is work the desk still waits for. The restart waits for it
# as it did while that command held the turn: until it ends, or for its own timeout (the fixture's other one is past it)
DT=$FLEET_CLAUDE_HOME/projects/slug/$dsid.jsonl
jq -cn --arg ts "$(iso "$(date +%s)")" '{type:"assistant",timestamp:$ts,message:{content:[{type:"tool_use",id:"toolu_ONE",name:"Bash",input:{command:"sleep 1010",description:"one shot"}}]}}' >> "$DT"
jq -cn '{type:"user",message:{content:[{type:"tool_result",tool_use_id:"toolu_ONE",content:"moved"}]},toolUseResult:{backgroundTaskId:"bone0001"}}' >> "$DT"
out=$("$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 3 --wait 2>&1); rc=$?
eq "a moved command inside its own timeout: the restart waits, then stops nothing" 1 "$rc"
t "and says which command" has "$out" "Bash one shot"
eq "DECIDE is still on its pane" "$oldp" "$(pane DECIDE)"
printf '{"type":"queue-operation","operation":"enqueue","content":"<task-notification>\\n<task-id>bone0001</task-id>\\n<status>completed</status>\\n</task-notification>"}\n' >> "$DT"

out=$(env -u CLAUDECODE CLAUDE_CODE_AUTO_COMPACT_WINDOW=120000 "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 60 --wait 2>&1); rc=$?
eq "restart exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out" | tail -15
t "a compaction window from a person's own shell still counts" until_ok 40 grep -qx 120000 "$T/argv/DECIDE.window"
t "the log ends OK restarted" grep -q "OK restarted DECIDE" "$LOG"
t "DECIDE is live on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$oldp"
eq "DECIDE resumed its own session" "$dsid" "$(sid DECIDE)"
t "the old watch stopped with the old pane" until_ok 40 bash -c '! kill -0 "$1" 2>/dev/null' _ "$w1"
# the acceptance line: a standing watch runs again after the restart, a new process in the new pane
t "after the restart the standing watch is running again" until_ok 40 bash -c 'p=$(tail -1 "$1" 2>/dev/null); [ -n "$p" ] && [ "$p" != "$2" ] && kill -0 "$p"' _ "$T/watch.pids" "$w1"
w2=$(watchpid)
t "the new watch is a child of DECIDE's new pane" bash -c 'pp=$(tmux -L "$1" display-message -p -t "$2" "#{pane_pid}"); p=$3; while [ -n "$p" ] && [ "$p" != 1 ]; do [ "$p" = "$pp" ] && exit 0; p=$(ps -o ppid= -p "$p" | tr -d " "); done; exit 1' _ "$FLEET_TMUX_SOCKET" "$(pane DECIDE)" "$w2"
t "its heartbeat is fresh again" until_ok 20 fresh_beat
eq "exactly one copy of the watch was re-armed" 2 "$(wc -l < "$T/watch.pids" | tr -d ' ')"
spec=$FLEET_STATE/desks/DECIDE.rearm.json
eq "the recorded spec has the live Monitor, the persistent one, the moved and the running shell" "blive001 bmov0001 bper0001 bsh00002" "$(jq -r '[.tasks[].task_id] | sort | join(" ")' "$spec" 2>/dev/null)"
eq "the spec names the session" "$dsid" "$(jq -r .session_id "$spec" 2>/dev/null)"
pr=$(cat "$T/prompt/DECIDE" 2>/dev/null)
want=$(jq -c '.tasks[] | select(.task_id=="blive001") | .input' "$spec" 2>/dev/null | python3 -c 'import json,sys; print(json.dumps(json.loads(sys.stdin.read()), ensure_ascii=False, sort_keys=True))' 2>/dev/null)
t "the resume prompt carries the watch's exact Monitor input" bash -c '[ -n "$2" ] && printf "%s\n" "$1" | grep -qxF -- "Monitor $2"' _ "$pr" "$want"
t "the resume prompt never names an ended task" bash -c '! printf "%s" "$1" | grep -qE "finished watch|expired watch|timed out watch|older pane watch|stopped shell|ended_move|printed text|sleep 1006"' _ "$pr"
t "#1096: the resume prompt lists the moved command, as a shell not to replay blindly" bash -c 'printf "%s\n" "$1" | grep -A9 "never a one-shot" | grep "^Bash " | grep -q "sleep 1007"' _ "$pr"
t "the argv resumes the session, then the prompt after --" bash -c 'grep -qx -- "--resume" "$1" && grep -qx -- "$2" "$1" && grep -qx -- "--" "$1"' _ "$T/argv/DECIDE" "$dsid"
t "the one-shot prompt file was consumed by the window script" test ! -e "$FLEET_STATE/launch/DECIDE.resume.txt"
t "the log names the re-armed tasks" grep -q "re-arm: 4 background task(s) still running" "$LOG"
t "DECIDE's outcome line names what its resume prompt re-arms" until_ok 20 grep -q "its resume prompt told it to re-arm first the 4 background task" "$FLEET_STATE/inbox/DECIDE.jsonl"

# ---- (3) controls: an idle desk (no background task) gets no resume prompt; `shell` with nothing live in the
# transcript keeps the hand re-arm note. The transcript holds a load of the current desk skill, so the #970 check
# (a changed or never-loaded desk skill adds a resume prompt line) adds nothing here.
skill_loaded() { # -> a meta user record of a load of the current running-the-decisions-desk text
  local sk=$HERE/../skills/running-the-decisions-desk/SKILL.md
  jq -cn --arg t "Base directory for this skill: $(cd "$(dirname "$sk")" && pwd -P)

$(python3 -c 'import re,sys; t=open(sys.argv[1]).read(); m=re.match(r"^---\n.*?\n---\n", t, re.S); print((t[m.end():] if m else t).strip())' "$sk")" \
    '{type:"user",timestamp:"2026-12-01T10:00:01Z",isMeta:true,message:{role:"user",content:[{type:"text",text:$t}]}}'
}
skill_loaded >> "$FLEET_CLAUDE_HOME/projects/slug/$dsid.jsonl"
status DECIDE idle; rm -f "$T/prompt/DECIDE"
out=$("$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 60 --wait 2>&1); rc=$?
eq "idle restart exits 0" 0 "$rc"
t "idle: no resume prompt reached the desk" test ! -e "$T/prompt/DECIDE"
t "idle: no -- in its argv" bash -c '! grep -qx -- "--" "$1"' _ "$T/argv/DECIDE"
t "idle: no re-arm spec left from the earlier run is reused" bash -c '! grep -q -- "--resume-prompt" "$1"' _ "$LOG"
{ printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n'; skill_loaded; } > "$FLEET_CLAUDE_HOME/projects/slug/$dsid.jsonl"
status DECIDE shell
out=$("$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 60 --wait 2>&1); rc=$?
eq "shell, nothing in the transcript: restart exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out" | tail -12
t "shell, nothing in the transcript: no resume prompt" test ! -e "$T/prompt/DECIDE"
t "shell, nothing in the transcript: the outcome asks for a hand re-arm" until_ok 20 grep -q "re-arm any standing Monitor or watch now" "$FLEET_STATE/inbox/DECIDE.jsonl"
t "shell, nothing in the transcript: no stale spec" test ! -e "$spec"

if [ "$FAILS" -gt 0 ]; then echo "test_desks_restart_rearm: $FAILS FAIL"; exit 1; fi
echo "test_desks_restart_rearm: all PASS"
