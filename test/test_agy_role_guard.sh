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
eq "worker may write files" "$(call write_file '{"Path":"/tmp/x","Content":"y"}' | runhook "$hj")" none

# ---- (3) a desk role: writes are refused too, under every name agy has for them
for t in write_file write_to_file edit_file replace_file_content multi_replace_file_content; do
  eq "route denied: $t" "$(call "$t" '{"Path":"/tmp/x"}' | python3 "$G" hook route 2>/dev/null | verdict)" deny
done
eq "route allowed: fleet park (ROUTE owns it)" "$(cmdcall 'fleet park X' | python3 "$G" hook route 2>/dev/null | verdict)" none
eq "route allowed: read_file" "$(call read_file '{"Path":"/tmp/x"}' | python3 "$G" hook route 2>/dev/null | verdict)" none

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

# ---- (6) doctor: the guard answers right, and a live lane started without it is named
doc() { FLEET_CLIS=agy FLEET_CONFIG_DIR=$XDG_CONFIG_HOME/fleet "$F" doctor install --json 2>/dev/null | jq -c '[.items[] | select(.kind == "agy-guard") | [.verdict, .finding]] | unique'; }
eq "doctor: guard ok" "$(doc)" '[["ok",false]]'
rm -f "$hj"
eq "doctor: a live lane without its hook is a finding" "$(doc)" '[["ok",false],["stale",true]]'
eq "check: every guarded role" "$(for f in "$SRC"/roles/*.guard.json; do python3 "$G" check "$(basename "$f" .guard.json)"; done | sort -u)" ok
python3 "$G" check nosuchrole >/dev/null 2>&1; eq "check: a role with no guard file fails" "$?" 1

printf '%s\n' "---"
if [ "$fails" = 0 ]; then echo "ALL PASS test_agy_role_guard"; else echo "$fails FAIL test_agy_role_guard"; exit 1; fi
