#!/usr/bin/env bash
# test_agy_role_guard.sh: issue #436, an agy lane's commands go through the kit's role guard before they run. fleet
# launch writes a PreToolUse hook in the lane's own folder ($FLEET_STATE/launch/<lane>.agy-agent/.agents/hooks.json) and
# passes it as --add-dir; the hook command is run here the way agy runs it (sh -c, the call as JSON on stdin).
# Scratch HOME, state, agy home and tmux socket; the agy stub (test/stubs/agy). Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
HERE=$(cd "$(dirname "$0")" && pwd -P)
SRC=$(cd "$HERE/.." && pwd -P)
F=$SRC/bin/fleet
G=$SRC/lib/fleet_agy_guard.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetagyguard.XXXXXX"); T=$(cd "$T" && pwd -P)
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config CODEX_HOME=$T/codex
export FLEET_STATE=$T/state FLEET_DIR=$T FLEET_NO_DESKS=1
export FLEET_TMUX_SOCKET=fleetagyguard-$$ FLEET_TMUX_SESSION=agyguardsess
export FLEET_AGY_BIN=$HERE/stubs/agy FLEET_AGY_HOME=$T/home/.gemini
mkdir -p "$HOME" "$FLEET_STATE" "$XDG_CONFIG_HOME/fleet" "$FLEET_AGY_HOME/config/agents"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -5))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
printf 'Do the thing.\n' > "$T/prompt.txt"
printf '{"mcpServers":{"fleet":{"command":"python3","args":["%s","serve"],"disabled":false}}}\n' "$SRC/lib/fleet_mesh.py" > "$FLEET_AGY_HOME/config/mcp_config.json"
for r in worker route; do printf -- '---\nname: fleet-%s\ndescription: "x"\nmainAgent: true\ninheritMcp: true\n---\nBODY\n' "$r" > "$FLEET_AGY_HOME/config/agents/fleet-$r.md"; done

call() { jq -nc --arg t "$1" --argjson a "$2" '{toolCall: {id: "c1", name: $t, args: $a}, stepIdx: 2, hookEventName: "PreToolUse", cwd: "/tmp"}'; }
cmdcall() { call run_command "$(jq -nc --arg c "$1" '{CommandLine: $c, WaitMsBeforeAsync: 500}')"; }
send() { call manage_task "$(jq -nc --arg i "$1" '{Action: "send_input", Input: $i, TaskId: "t"}')"; }
verdict() { # agy's reading: decision deny blocks; nothing is no objection; anything else is an error, which agy lets through
  local out; out=$(cat)
  if [ -z "$out" ]; then echo none; else printf '%s' "$out" | jq -r '.decision // "error"' 2>/dev/null || echo error; fi
}
hookcmd() { jq -r '.["fleet-role-guard"].PreToolUse[0].hooks[0].command' "$1" 2>/dev/null; }
runhook() { sh -c "$(hookcmd "$1")" 2>/dev/null | verdict; }  # hooks.json; the call on stdin

# ---- (1) a real launch gives the lane the hook, with no launch agent needed (mesh installed, no MCP servers)
"$F" launch --no-proof --cli agy --role worker --dir "$T" GUARDW prompt "$T/prompt.txt" > "$T/l.out" 2>&1 || fail "launch ran ($(head -3 "$T/l.out"))"
gdir=$FLEET_STATE/launch/GUARDW.agy-agent; hj=$gdir/.agents/hooks.json
test -f "$hj" && pass "launch: hooks.json written in the lane's own folder" || fail "launch: hooks.json written in the lane's own folder"
has "launch: the window script passes the folder" "$(cat "$FLEET_STATE/launch/GUARDW.sh")" "--agent fleet-worker --add-dir $gdir"
eq "launch: agy trusts the folder" "$(jq -c --arg a "$gdir" '.trustedWorkspaces | index($a) != null' "$FLEET_STATE/launch/GUARDW.agy-settings.json")" true
eq "launch: the hook sees every tool" "$(jq -r '.["fleet-role-guard"].PreToolUse[0].matcher' "$hj" 2>/dev/null)" "*"
test ! -e "$FLEET_AGY_HOME/config/hooks.json" && pass "launch: nothing written to the agy home's hooks" || fail "launch: nothing written to the agy home's hooks"

# ---- (2) the written hook refuses the three forms and lets everyday commands run
for c in 'fleet park X' 'cd /tmp && fleet park X' "sh -c 'fleet park X'" "true; bash -lc 'cd /tmp && fleet launch X goal g.json'" 'tmux kill-server' 'rm -rf $S/x'; do
  eq "worker denied: $c" "$(cmdcall "$c" | runhook "$hj")" deny
done
for c in 'echo ok' 'fleet ls' 'git status && ls -la' 'echo "fleet park X"' "sh -c 'echo hi'"; do
  eq "worker allowed: $c" "$(cmdcall "$c" | runhook "$hj")" none
done
has "the reason names the role and the rule" "$(cmdcall 'fleet park X' | sh -c "$(hookcmd "$hj")" 2>/dev/null)" "fleet role worker denies this (Bash(fleet park:*) in roles/worker.guard.json)"
eq "text sent to a running task: a denied command" "$(send $'fleet park X\n' | runhook "$hj")" deny
eq "text sent to a running task: anything else" "$(send $'hello there\n' | runhook "$hj")" none
# control characters and escape sequences are line breaks to the guard, in text for a task and in a command; tab is a space
for c in '\u0003' '\u0015' '\r' '\u001b' '\u007f' '\u0085' '\u001b[200~' '\u001b[1;31m' '\u001bOA' '\u009b2K' '\u001b]0;title\u0007'; do
  eq "a denied command after $c, sent to a task" "$(call manage_task '{"Input":"'"$c"'fleet park X\n"}' | runhook "$hj")" deny
  eq "a denied command after $c, run" "$(call run_command '{"CommandLine":"echo hi'"$c"'fleet park X"}' | runhook "$hj")" deny
done
for c in '\u001b(Bfleet park X' '\u001bcfleet park X' '\u001b7fleet park X' 'fleet\u001b[0m park X' 'fleet \u001b[Cpark X' 'f\u001b[0mleet park X'; do
  eq "a denied command with a sequence before or inside it: $c" "$(call manage_task '{"Input":"'"$c"'\n"}' | runhook "$hj")" deny
done
eq "tabs between the words of a denied command" "$(call manage_task '{"Input":"fleet\tpark\tX\r"}' | runhook "$hj")" deny
eq "everyday text with a tab and line breaks" "$(call manage_task '{"Input":"yes\tplease\r\nls -l\n"}' | runhook "$hj")" none
eq "a key press on its own" "$(call manage_task '{"Input":"\u0003"}' | runhook "$hj")" none
eq "an everyday command with colors" "$(call run_command '{"CommandLine":"printf \"\u001b[1mok\u001b[0m\""}' | runhook "$hj")" none
eq "worker may write files" "$(call write_file '{"Path":"/tmp/x","Content":"y"}' | runhook "$hj")" none

# ---- (3) a desk role: writes are refused too, under every name agy has for them
for t in write_file write_to_file edit_file replace_file_content multi_replace_file_content; do
  eq "route denied: $t" "$(call "$t" '{"Path":"/tmp/x"}' | python3 "$G" hook route 2>/dev/null | verdict)" deny
done
eq "route allowed: fleet park (ROUTE owns it)" "$(cmdcall 'fleet park X' | python3 "$G" hook route 2>/dev/null | verdict)" none
eq "route allowed: read_file" "$(call read_file '{"Path":"/tmp/x"}' | python3 "$G" hook route 2>/dev/null | verdict)" none

# agy wraps every MCP call in one tool of its own (seen live on 1.6.4)
mcp() { call call_mcp_tool "$(jq -nc --arg t "$1" --argjson a "$2" '{ServerName: "tracker", ToolName: $t, Arguments: $a}')"; }
eq "an MCP call the guard denies for every role" "$(mcp addOrEditJiraIssueComment '{"commentId":"1","commentBody":"x"}' | runhook "$hj")" deny
eq "any other MCP call" "$(mcp addOrEditJiraIssueComment '{"commentBody":"x"}' | runhook "$hj")" none
eq "text that is not ASCII" "$(cmdcall 'echo é' | PYTHONIOENCODING=ascii runhook "$hj")" none

# ---- (4) agy lets a call through when its hook fails, so every failure must come out as a deny
eq "unreadable input" "$(echo garbage | runhook "$hj")" deny
eq "a command call with no command" "$(call run_command '{}' | runhook "$hj")" deny
eq "no guard file for the role" "$(cmdcall 'echo ok' | python3 "$G" hook nosuchrole 2>/dev/null | verdict)" deny
sed "s#lib/fleet_agy_guard.py#lib/gone.py#" "$hj" > "$T/gone.json" 2>/dev/null
eq "the guard script is gone" "$(cmdcall 'echo ok' | runhook "$T/gone.json")" deny
eq "no python3" "$(cmdcall 'echo ok' | PATH=$T/nobin /bin/sh -c "$(hookcmd "$hj")" 2>/dev/null | verdict)" deny
# input that never ends: the guard answers before agy's own limit, which would let the call through
mkfifo "$T/slow"; exec 7<>"$T/slow"
eq "input that never ends" "$(FLEET_AGY_GUARD_SECONDS=1 python3 "$G" hook worker < "$T/slow" 2>/dev/null | verdict)" deny
eq "a limit set to 0 is still a limit" "$(FLEET_AGY_GUARD_SECONDS=0 perl -e '$p = fork; exec @ARGV unless $p; $SIG{ALRM} = sub { kill 9, $p }; alarm 25; waitpid $p, 0' python3 "$G" hook worker < "$T/slow" 2>/dev/null | verdict)" deny
exec 7>&-
# input that comes in pieces, slowly: the guard waits for the rest and then judges the whole call
slowly() { local c; c=$(cmdcall "$1"); printf '%s' "${c:0:40}"; sleep 1; printf '%s' "${c:40}"; }
eq "slow input: a denied command" "$(slowly 'fleet park X' | runhook "$hj")" deny
has "slow input: denied by its rule, not by the time limit" "$(slowly 'fleet park X' | sh -c "$(hookcmd "$hj")" 2>/dev/null)" "Bash(fleet park:*)"
eq "slow input: anything else" "$(slowly 'echo ok' | runhook "$hj")" none
eq "text for a running task in a shape the guard can't read" "$(call manage_task '{"Action":"send_input","Input":["fleet park X"]}' | runhook "$hj")" deny
# a damaged guard file of the role, in a copy of the kit: no rules must not read as no objection, and check must see it
mkdir -p "$T/kit/roles"; cp -R "$SRC/lib" "$T/kit/lib"; cp "$SRC"/roles/*.guard.json "$T/kit/roles/"
K=$T/kit/lib/fleet_agy_guard.py; kg=$T/kit/roles/worker.guard.json
eq "the copied kit: its guard file whole" "$(python3 "$K" check worker) $(cmdcall 'echo ok' | python3 "$K" hook worker 2>/dev/null | verdict)" "ok none"
for bad in '{"deny": [' '{}' '{"deny": []}' '[]' '{"deny": ["Bash(fleet launch:*)", "Bash(fleet park"]}'; do
  printf '%s' "$bad" > "$kg"
  eq "damaged guard file $bad: denied" "$(cmdcall 'fleet park X' | python3 "$K" hook worker 2>/dev/null | verdict)" deny
  python3 "$K" check worker >/dev/null 2>&1; eq "damaged guard file $bad: check fails" "$?" 1
done
printf '{"deny": ["Bash(fleet park:*)"]}' > "$kg"; mv "$T/kit/lib/fleet_role_guard.py" "$T/kit/lib/g.py"
printf 'from g import *\nimport g\ndef decide(*a):\n    return None\n' > "$T/kit/lib/fleet_role_guard.py"
python3 "$K" check worker >/dev/null 2>&1; eq "check: a guard that denies nothing fails" "$?" 1
# the time limit runs out while the guard file is being read, where a plain TimeoutError would be taken for a missing file
cp "$SRC/lib/fleet_role_guard.py" "$T/kit/lib/"; rm -f "$kg"; mkfifo "$kg"; exec 7<>"$kg"
eq "the guard file never finishes loading" "$(cmdcall 'fleet park X' | FLEET_AGY_GUARD_SECONDS=1 python3 "$K" hook worker 2>/dev/null | verdict)" deny
exec 7>&-

# ---- (5) dry run shows the hook and writes nothing; a resumed lane gets it again
out=$("$F" launch --dry-run --cli agy --role route --dir "$T" GUARDR prompt "$T/prompt.txt" 2>&1)
has "dry run names the hook file" "$out" "## agy hooks $FLEET_STATE/launch/GUARDR.agy-agent/.agents/hooks.json"
has "dry run shows the role's hook" "$out" "fleet_agy_guard.py hook route"
hasnt "dry run: no launch agent when none is needed" "$out" "## agy agent"
test ! -e "$FLEET_STATE/launch/GUARDR.agy-agent" && pass "dry run writes nothing" || fail "dry run writes nothing"
out=$("$F" launch --dry-run --cli agy --role worker --dir "$T" GUARDZ resume 11111111-2222-4333-8444-555555555555 2>&1)
has "a resumed lane gets the hook" "$out" "## agy hooks $FLEET_STATE/launch/GUARDZ.agy-agent/.agents/hooks.json"
has "a resumed lane passes the folder" "$out" "--add-dir $FLEET_STATE/launch/GUARDZ.agy-agent"

"$F" launch --dry-run --cli agy --role probe --dir "$T" GUARDP prompt "$T/prompt.txt" > "$T/p.out" 2>&1
hasnt "a probe has no shell and gets no hook" "$(cat "$T/p.out")" "## agy hooks"
out=$("$F" launch --dry-run --cli agy --role worker --transport acp --dir "$T" GUARDA prompt "$T/prompt.txt" 2>&1)
hasnt "over ACP: no hook, the lane host answers" "$out" "## agy hooks"
# a lane folder left by an earlier start: the hook and the lane agent of that start are gone when this one has none
old=$FLEET_STATE/launch/GUARDO.agy-agent; mkdir -p "$old/.agents/agents"
echo old > "$old/.agents/hooks.json"; echo old > "$old/.agents/agents/fleet-route-direct.md"
"$F" launch --no-proof --cli agy --role worker --dir "$T" GUARDO prompt "$T/prompt.txt" > "$T/o.out" 2>&1 || fail "relaunch over an old folder ran ($(head -3 "$T/o.out"))"
eq "an old folder: this start's hook" "$(jq -c . "$old/.agents/hooks.json" 2>/dev/null)" "$(python3 "$G" hooks-json worker | jq -c .)"
test ! -e "$old/.agents/agents/fleet-route-direct.md" && pass "an old folder: the earlier lane agent is gone" || fail "an old folder: the earlier lane agent is gone"

# ---- (6) doctor: the guard answers right, and a live lane started without it is named
doc() { FLEET_CLIS=agy FLEET_CONFIG_DIR=$XDG_CONFIG_HOME/fleet "$F" doctor install --json 2>/dev/null | jq -c '[.items[] | select(.kind == "agy-guard") | [.verdict, .finding]] | unique'; }
eq "doctor: guard ok" "$(doc)" '[["ok",false]]'
fixes() { FLEET_CLIS=agy FLEET_CONFIG_DIR=$XDG_CONFIG_HOME/fleet "$F" doctor install --json 2>/dev/null | jq -r '[.items[] | select(.kind == "agy-guard" and .finding) | .fix] | join(";")'; }
rm -f "$hj"
eq "doctor: a live lane without its hook is a finding" "$(doc)" '[["ok",false],["stale",true]]'
has "doctor: a worker lane is fixed by park and reopen" "$(fixes)" "park, then reopen"
python3 "$G" hooks-json route > "$hj"; eq "doctor: a hook of another role is a finding" "$(doc)" '[["ok",false],["stale",true]]'
python3 "$G" hooks-json worker | sed "s#$SRC/lib#/gone/lib#" > "$hj"; eq "doctor: a hook whose script is gone is a finding" "$(doc)" '[["ok",false],["stale",true]]'
: > "$hj"; eq "doctor: an empty hook file is a finding" "$(doc)" '[["ok",false],["stale",true]]'
# a time limit that is no usable number: NaN, and a whole number too large for a float
for odd in NaN "$(printf '9%.0s' $(seq 400))"; do
  python3 "$G" hooks-json worker | sed "s/\"timeout\": 30/\"timeout\": $odd/" > "$hj"
  has "doctor: the odd time limit is in the file (${odd:0:5})" "$(cat "$hj")" "\"timeout\": ${odd:0:5}"
  eq "doctor: an odd time limit is a finding (${odd:0:5})" "$(doc)" '[["ok",false],["stale",true]]'
done
python3 "$G" hooks-json worker > "$hj"; eq "doctor: the hook file as written is fine again" "$(doc)" '[["ok",false]]'
for odd in '.["fleet-role-guard"].PreToolUse[0].matcher = "nothing"' '.["fleet-role-guard"].PreToolUse[0].hooks[0].command = 5' \
  '.["fleet-role-guard"].PreToolUse[0].hooks[0].command = "python3 /k/fleet_agy_guard.py hook"' '.["fleet-role-guard"].PreToolUse[0].hooks[0].command |= sub(" [|][|] printf.*"; "")' \
  '.["fleet-role-guard"].PreToolUse[0].hooks[0].timeout = 1'; do
  python3 "$G" hooks-json worker | jq "$odd" > "$hj"; eq "doctor: an odd hook file is a finding ($odd)" "$(doc)" '[["ok",false],["stale",true]]'
done
jq '.GUARDW.role = "goneguard"' "$FLEET_STATE/roster.json" > "$T/r.json"; cp "$FLEET_STATE/roster.json" "$T/r.keep"; cp "$T/r.json" "$FLEET_STATE/roster.json"
has "doctor: a live lane whose role has no guard file blocks" "$(doc)" '["blocks",true]'
cp "$T/r.keep" "$FLEET_STATE/roster.json"
jq '.GUARDW.mode = "desk"' "$FLEET_STATE/roster.json" > "$T/r.json" && cp "$T/r.json" "$FLEET_STATE/roster.json"
has "doctor: a desk is fixed by a desk restart" "$(fixes)" "fleet desks restart GUARDW"
eq "check: every guarded role" "$(for f in "$SRC"/roles/*.guard.json; do python3 "$G" check "$(basename "$f" .guard.json)"; done | sort -u)" ok
python3 "$G" check nosuchrole >/dev/null 2>&1; eq "check: a role with no guard file fails" "$?" 1

printf '%s\n' "---"
if [ "$fails" = 0 ]; then echo "ALL PASS test_agy_role_guard"; else echo "$fails FAIL test_agy_role_guard"; exit 1; fi
