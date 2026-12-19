#!/usr/bin/env bash
# Issue #976: Claude lanes and desks start without the Artifact tool (about 8k tokens a session) unless asked.
#  (1) launch: CLAUDE_CODE_DISABLE_ARTIFACT=1 in every Claude role's script by default; roles.toml artifact_tool = "on",
#      keepTools/--keep-tools Artifact and --env bring it back; cost mode takes it out again; other CLIs get nothing.
#  (2) reopen: the default applies to a lane with no record of it, a lane that kept the tool keeps it.
#  (3) desks up, and the env a real pane gets.
#  (4) fleet artifact-tool on|off|status: only its own line of roles.toml changes; status names the Claude settings
#      that turn the tool off on their own.
# move and desks restart are in test_move_cli.sh and test_desks_restart.sh, ACP in test_acp_claude.sh.
# ARTIFACT_TOOL_TEST_KIT runs another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset CLAUDE_CODE_DISABLE_ARTIFACT CLAUDE_CONFIG_DIR TMUX TMUX_PANE
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${ARTIFACT_TOOL_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/arttool.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=arttool-$$ FLEET_TMUX_SESSION=arttool
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude-home FLEET_CLAUDE_MANAGED_DIRS=$T/managed
export FLEET_ROLES_FILE=$T/config/roles.toml
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro XDG_CONFIG_HOME=$T/xdg FLEET_AGY_HOME=$T/agy
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=0
for c in claude codex kiro opencode agy; do export "FLEET_$(printf '%s' "$c" | tr a-z A-Z)_BIN=$HERE/stubs/$c"; done
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$T/managed" "$CODEX_HOME" "$KIRO_HOME" "$XDG_CONFIG_HOME" "$T/work"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

KEY=CLAUDE_CODE_DISABLE_ARTIFACT
ROLES=$FLEET_ROLES_FILE
ROSTER=$FLEET_STATE/roster.json
FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
dry() { local cli=$1; shift; "$FLEET" launch --dry-run --cli "$cli" --dir "$T/work" "$@" 2>"$T/err"; }
# val SCRIPT-TEXT: what the script's export lines leave in KEY, evaluated by a shell, or <unset>; <no script> without one
val() {
  printf '%s\n' "$1" | grep '^export ' > "$T/exports.sh" || { printf '<no script>'; return; }
  env -u "$KEY" bash -c '. "$1" 2>/dev/null; printf %s "${'"$KEY"'-<unset>}"' _ "$T/exports.sh"
}

# ---- (1) launch
for role in worker route auth outbox inbox; do
  eq "launch: a claude $role leaves the tool out" 1 "$(val "$(dry claude --role "$role" "L$role" prompt "$T/prompt.txt")")"
done
eq "launch: DECIDE leaves the tool out" 1 "$(val "$(dry claude LD desk)")"
eq "--env $KEY=0 wins for a worker" 0 "$(val "$(dry claude --env "$KEY=0" L1 prompt "$T/prompt.txt")")"
eq "--env $KEY=0 wins for a desk" 0 "$(val "$(dry claude --role route --env "$KEY=0" L1 prompt "$T/prompt.txt")")"
out=$(dry claude --keep-tools Artifact L2 prompt "$T/prompt.txt")
eq "--keep-tools Artifact keeps the tool" 0 "$(val "$out")"
t "--keep-tools Artifact leaves the worker block as it was" has "$out" '--disallowed-tools=AskUserQuestion,EnterPlanMode,Workflow,ScheduleWakeup,ReportFindings '
out=$(dry claude --keep-tools all L2 prompt "$T/prompt.txt")
eq "--keep-tools all does not cover Artifact" 1 "$(val "$out")"
t "control: --keep-tools all still lifts the worker block" has "$out" '--disallowed-tools=AskUserQuestion,EnterPlanMode '
eq "--keep-tools all,Artifact keeps it" 0 "$(val "$(dry claude --keep-tools all,Artifact L2 prompt "$T/prompt.txt")")"
printf '{"goal":"x","keepTools":["Artifact"]}' > "$T/ga.json"
printf '/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n' "$T/ga.json" > "$T/ca.txt"
eq "the goal file's keepTools [Artifact] keeps it" 0 "$(val "$(dry claude L3 goal "$T/ca.txt")")"
dry claude --keep-tools Artefact L3 prompt "$T/prompt.txt" >/dev/null; rc=$?
t "an unknown tool is refused and the message lists Artifact" bash -c 'test "$1" != 0 && grep -q "unknown tool Artefact.*Artifact" "$2"' _ "$rc" "$T/err"
"$KIT/bin/fleet-goal" new "$T/kt.json" --goal x --report-to ROUTE >/dev/null
jq '.keepTools=["Artifact"]' "$T/kt.json" > "$T/kt2.json"
t "fleet-goal check accepts keepTools [Artifact]" "$KIT/bin/fleet-goal" check "$T/kt2.json"
for c in codex opencode kiro agy; do
  out=$(dry "$c" "L$c" prompt "$T/prompt.txt")
  t "control: $c prints a script" has "$out" FLEET_NAME
  t "$c: nothing about the tool" hasnt "$out" "$KEY"
done
printf 'artifact_tool = "on"\n' > "$ROLES"
eq "roles.toml artifact_tool on: a worker has the tool" 0 "$(val "$(dry claude L4 prompt "$T/prompt.txt")")"
eq "roles.toml artifact_tool on: a desk has the tool" 0 "$(val "$(dry claude --role route L4 prompt "$T/prompt.txt")")"
eq "roles.toml artifact_tool on: an inherited $KEY=1 does not leak in" 0 "$(val "$(env "$KEY=1" "$FLEET" launch --dry-run --cli claude --dir "$T/work" L4 prompt "$T/prompt.txt" 2>/dev/null)")"
eq "roles.toml artifact_tool on, --env $KEY=1 wins" 1 "$(val "$(dry claude --env "$KEY=1" L4 prompt "$T/prompt.txt")")"
eq "cost mode takes the tool out with artifact_tool on" 1 "$(val "$(FLEET_COST_MODE=on dry claude L4 prompt "$T/prompt.txt")")"
eq "cost mode: --keep-tools Artifact still keeps it" 0 "$(val "$(FLEET_COST_MODE=on dry claude --keep-tools Artifact L4 prompt "$T/prompt.txt")")"
printf 'artifact_tool = "maybe"\n' > "$ROLES"
out=$(dry claude L4 prompt "$T/prompt.txt")
eq "a bad value: the tool stays out" 1 "$(val "$out")"
t "a bad value is named" grep -q 'artifact_tool.*on or off' "$T/err"
rm -f "$ROLES"

# ---- (2) reopen
sid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
row() { # NAME N JSON: a parked claude worker with a transcript
  local s; s=$(sid "$2")
  printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$s.jsonl"
  [ -s "$ROSTER" ] || printf '{}\n' > "$ROSTER"
  jq --arg n "$1" --arg s "$s" --arg d "$T/work" --argjson x "$3" '.[$n] = {name:$n,cli:"claude",role:"worker",mode:"prompt",status:"parked",dir:$d,session_id:$s,model:"opus",pane:null} + $x' "$ROSTER" > "$T/r" && mv "$T/r" "$ROSTER"
}
reopen() { "$FLEET" reopen "$1" --native-script 2>"$T/err"; }
row R1 1 '{"keepTools":"","blockedTools":"Workflow,ScheduleWakeup,ReportFindings"}'
row R2 2 '{}'
row R3 3 '{"keepTools":"Artifact","blockedTools":"Workflow,ScheduleWakeup,ReportFindings"}'
row R4 4 '{"keepTools":"","blockedTools":"Workflow,ScheduleWakeup,ReportFindings"}'
mkdir -p "$FLEET_STATE/launch"
jq -n --arg k "$KEY" '{env:{($k):"0"}}' > "$FLEET_STATE/launch/R4.launch.json"
out=$(reopen R1)
t "control: the reopen prints a resume script" has "$out" "--resume $(sid 1)"
eq "reopen: a lane from before this comes back without the tool" 1 "$(val "$out")"
eq "reopen: a row older than blockedTools too" 1 "$(val "$(reopen R2)")"
eq "reopen: a lane that kept the tool keeps it" 0 "$(val "$(reopen R3)")"
eq "reopen: a stored --env keeps it" 0 "$(val "$(reopen R4)")"

# ---- (3) real panes
"$FLEET" launch --no-proof --dir "$T/work" --keep-tools Artifact P1 prompt "$T/prompt.txt" >"$T/out" 2>&1 || cat "$T/out"
eq "a kept tool is in the roster row, for the reopen" Artifact "$(jq -r '.P1.keepTools' "$ROSTER")"
t "the default is not stored with the lane's --env set" bash -c '! jq -e --arg k "$1" ".env | has(\$k)" "$2"' _ "$KEY" "$FLEET_STATE/launch/P1.launch.json"
# a desk stub that writes its env by lane name
cat > "$T/claude" <<'STUB'
#!/usr/bin/env bash
( umask 077; env | grep -E '^(FLEET_NAME|CLAUDE_CODE_DISABLE_ARTIFACT)=' > "$FLEET_STATE/env.$FLEET_NAME.tmp"; mv "$FLEET_STATE/env.$FLEET_NAME.tmp" "$FLEET_STATE/env.$FLEET_NAME" )
printf '> '; while IFS= read -r _l; do printf '> '; done
STUB
chmod +x "$T/claude"
envof() { local i; for i in $(seq 120); do [ -s "$FLEET_STATE/env.$1" ] && break; sleep 0.25; done; sed -n "s/^$KEY=//p" "$FLEET_STATE/env.$1" 2>/dev/null; }
env -u FLEET_NO_DESKS FLEET_CLAUDE_BIN="$T/claude" "$FLEET" desks up --no-proof --dir "$T/work" --only route,decide >"$T/out" 2>&1 || cat "$T/out"
eq "desks up: ROUTE's process has the tool off" 1 "$(envof ROUTE)"
eq "desks up: DECIDE's process has the tool off" 1 "$(envof DECIDE)"

# ---- (4) the command
at() { "$FLEET" artifact-tool "$@" 2>&1; }
js() { at status --json | jq -r "$1" 2>/dev/null; }
out=$(at status); rc=$?
t "status exits 0 and says off, the kit default" bash -c 'test "$1" = 0 && printf "%s" "$2" | grep -qi "^artifact tool: off (kit default)"' _ "$rc" "$out"
t "status: no Claude setting to report" hasnt "$out" 'enableArtifact'
at off >/dev/null
t "off with nothing set writes no file" test ! -e "$ROLES"
at on >/dev/null
eq "on with no file writes one line" 'artifact_tool = "on"' "$(cat "$ROLES" 2>/dev/null)"
eq "status --json: on, from the file" "on file" "$(js '[.setting,.source]|join(" ")')"
at off >/dev/null
eq "off rewrites that line" 'artifact_tool = "off"' "$(cat "$ROLES" 2>/dev/null)"
cat > "$T/full.toml" <<'TOML'
# my box
desks = ["ROUTE", "DECIDE"]   # two

[model]
default = "sonnet"
TOML
cp "$T/full.toml" "$ROLES"; chmod 640 "$ROLES"
at on >/dev/null
t "on adds one line above the first table, the rest is unchanged" bash -c 'diff <(grep -v "^artifact_tool" "$1") "$2" && test "$(grep -n "^artifact_tool = \"on\"$" "$1" | cut -d: -f1)" -lt "$(grep -n "^\[model\]" "$1" | cut -d: -f1)"' _ "$ROLES" "$T/full.toml"
eq "the file mode is kept" 640 "$(python3 -c 'import os,sys; print("%o" % (os.stat(sys.argv[1]).st_mode & 0o777))' "$ROLES")"
eq "fleet roles get reads it" on "$("$FLEET" roles get artifact_tool 2>/dev/null)"
printf "artifact_tool = 'on'  # for demos\n[model]\ndefault = \"sonnet\"\n" > "$ROLES"
at off >/dev/null
eq "a line already there keeps its comment" 'artifact_tool = "off"  # for demos' "$(head -1 "$ROLES")"
eq "and is not doubled" 1 "$(grep -c artifact_tool "$ROLES")"
mv "$ROLES" "$T/real.toml"; ln -s "$T/real.toml" "$ROLES"
at on >/dev/null
t "a symlinked roles.toml stays a symlink, its target changes" bash -c 'test -L "$1" && grep -q "^artifact_tool = \"on\"" "$2"' _ "$ROLES" "$T/real.toml"
rm -f "$ROLES"
printf 'artifact_tool = "on"\nartifact_tool = "off"\n' > "$ROLES"; cp "$ROLES" "$T/dup"
at on >"$T/out"; rc=$?
t "a file with the key twice is refused and left alone" bash -c 'test "$1" = 1 && cmp "$2" "$3" && grep -q "artifact_tool" "$4"' _ "$rc" "$ROLES" "$T/dup" "$T/out"
rm -f "$ROLES"
out=$(at sideways); rc=$?
t "an unknown verb is a usage error" bash -c 'test "$1" = 2 && printf "%s" "$2" | grep -q "on|off|status"' _ "$rc" "$out"
at on >/dev/null
t "status names cost mode when that keeps the tool out" bash -c 'printf "%s" "$1" | grep -qi "cost mode"' _ "$(FLEET_COST_MODE=on at status)"
eq "status --json: lanes off under cost mode" "on off" "$(FLEET_COST_MODE=on js '[.setting,.lanes]|join(" ")')"
blocked() { # LABEL FILE JSON WORD: status and `on` both say FILE's WORD keeps the tool off
  printf '%s\n' "$3" > "$2"
  t "status: $1 keeps the tool off" bash -c 'printf "%s" "$1" | grep -F "$2" | grep -qF "$3"' _ "$(at status)" "$(basename "$2")" "$4"
  t "on warns about it too: $1" has "$(at on)" "$4"
  eq "status --json: $1" "1 off" "$(js '[(.blockedBy|length|tostring),.lanes]|join(" ")')"
  rm -f "$2"
}
CS=$FLEET_CLAUDE_HOME/settings.json
blocked "enableArtifact false in the user's settings" "$CS" '{"enableArtifact":false}' enableArtifact
blocked "the env variable in the user's settings" "$CS" "{\"env\":{\"$KEY\":\"1\"}}" "$KEY"
blocked "a permissions deny in the user's settings" "$CS" '{"permissions":{"deny":["Bash(rm *)","Artifact"]}}' 'permissions.deny'
blocked "enableArtifact false in managed settings" "$T/managed/managed-settings.json" '{"enableArtifact":false}' enableArtifact
printf '{"enableArtifact":true,"env":{"%s":"0"},"permissions":{"deny":["ArtifactData"]}}\n' "$KEY" > "$CS"
eq "control: settings that leave the tool on are not reported" "0 on" "$(js '[(.blockedBy|length|tostring),.lanes]|join(" ")')"
cp "$CS" "$T/cs"; at off >/dev/null; at on >/dev/null
t "the command never writes the user's Claude settings" cmp "$CS" "$T/cs"
printf '{broken\n' > "$CS"
t "settings it can't read: said, not guessed" bash -c 'printf "%s" "$1" | grep -F settings.json | grep -qi "could not read"' _ "$(at status)"

echo
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
