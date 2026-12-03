#!/usr/bin/env bash
# Issue #296: claude over ACP (claude-agent-acp). Stub tests, no real claude: the kit's claude flags ride as
# _meta.claudeCode.options (extraArgs settings, append-system-prompt-file, plugin-dir, name; disallowedTools; env) on
# session/new AND session/load; the host reports the mode the agent itself says (observedMode); the claude ACP danger
# proof (proof_claude_acp) passes on observed bypassPermissions plus the #292 policy, and FAILS when the mode does not
# take even with CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1 exported (dead under ACP, #299). The live run with
# the real adapter is test/test_acp_claude_live.sh. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetacpc.XXXXXX")
export FLEET_TMUX_SOCKET=fleetacpc-$$
export FLEET_TMUX_SESSION=acpcsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export STUB_ACP_STORE=$T/stub-store
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
mkdir -p "$FLEET_STATE" "$STUB_ACP_STORE"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
A=$FLEET_STATE/acp
rj() { jq -r --arg n "$1" ".[\$n].$2 // empty" "$FLEET_STATE/roster.json"; }
printf '%s\n' 'remember N-296' > "$T/first.txt"
SKIPVAR=CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS

# ---- (1) dry run: the meta block, from raw values
out=$("$FLEET" launch --dry-run --cli claude --dir "$T" --transport acp m1 prompt "$T/first.txt" 2>&1)
cfg=$(printf '%s\n' "$out" | sed -n '/^## acp config/,/^## /p' | sed '1d;$d')
[ -n "$cfg" ] || cfg=$(printf '%s\n' "$out" | sed -n '/^## acp config/,$p' | sed '1d' | python3 -c 'import json,sys; d=json.JSONDecoder(); s=sys.stdin.read(); print(json.dumps(d.raw_decode(s.lstrip())[0]))')
O='.meta.claudeCode.options'
t "meta: extraArgs.settings is the role's claude settings" bash -c 'jq -e --arg s "$2/roles/worker.claude.json" "$3.extraArgs.settings == \$s" <<< "$1"' _ "$cfg" "$ROOT" "$O"
t "meta: extraArgs append-system-prompt-file is the role prompt" bash -c 'jq -e "$2.extraArgs[\"append-system-prompt-file\"] | test(\"worker.md$|m1.role.md$\")" <<< "$1"' _ "$cfg" "$O"
t "meta: extraArgs plugin-dir is the kit" bash -c 'jq -e --arg d "$2" "$3.extraArgs[\"plugin-dir\"] == \$d" <<< "$1"' _ "$cfg" "$ROOT" "$O"
t "meta: extraArgs.name names the session (claude -n, as --name)" bash -c 'jq -e "$2.extraArgs.name == \"m1\"" <<< "$1"' _ "$cfg" "$O"
t "meta: no extraArgs.n (the adapter dies: unknown option --n)" bash -c 'jq -e "$2.extraArgs | has(\"n\") | not" <<< "$1"' _ "$cfg" "$O"
t "meta: disallowedTools has AskUserQuestion" bash -c 'jq -e "$2.disallowedTools | index(\"AskUserQuestion\")" <<< "$1"' _ "$cfg" "$O"
t "meta: env carries the lane env (SKIPVAR kept, FLEET_MESH)" bash -c 'jq -e --arg k "$3" "$2.env[\$k] == \"1\" and ($2.env.FLEET_MESH | test(\"fleet_mesh.py$\"))" <<< "$1"' _ "$cfg" "$O" "$SKIPVAR"
t "meta: mesh rides as mcpServers, not --mcp-config" bash -c 'jq -e "(.mcpServers | length) >= 1 and ($2.extraArgs | has(\"mcp-config\") | not)" <<< "$1"' _ "$cfg" "$O"
t "config: mode bypassPermissions" bash -c 'jq -e ".mode == \"bypassPermissions\"" <<< "$1"' _ "$cfg"
out=$("$FLEET" launch --dry-run --cli claude --dir "$T" --transport acp --env FOO296=bar m2 prompt "$T/first.txt" 2>&1)
t "meta: --env pairs join the meta env" bash -c 'printf "%s" "$1" | grep -q "\"FOO296\": \"bar\""' _ "$out"
out=$("$FLEET" launch --dry-run --cli claude --dir "$T" --transport acp --role probe p1 prompt "$T/first.txt" 2>&1); rc=$?
t "probe stays on tmux (refused over acp)" bash -c '[ "$2" != 0 ]' _ "$out" "$rc"

# ---- (2) launch with the proof on: meta on session/new, observedMode, danger proof passes
out=$("$FLEET" launch --cli claude --dir "$T" --transport acp c1 prompt "$T/first.txt" 2>&1); rc=$?
t "launch with proof: OK" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK c1 .*transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
SID=$(rj c1 session_id)
S=$STUB_ACP_STORE/$SID.json
t "the agent got the meta on session/new" bash -c 'jq -e ".metas[0][0] == \"new\" and .metas[0][1].claudeCode.options.extraArgs.name == \"c1\"" "$1"' _ "$S"
t "status: initialMode default (what session/new came back in)" bash -c '[ "$(jq -r .initialMode "$1")" = default ]' _ "$A/c1.status.json"
t "status: observedMode bypassPermissions (the agent took set_mode)" bash -c '[ "$(jq -r .observedMode "$1")" = bypassPermissions ]' _ "$A/c1.status.json"
t "the proof is logged" grep -q "c1 acp danger proof ok" "$FLEET_STATE/log/fleet.log"

# ---- (3) reopen: the meta and the mode are re-sent on session/load
"$FLEET" stop c1 >/dev/null 2>&1
out=$("$FLEET" reopen c1 2>&1); rc=$?
t "reopen with proof: ok" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "reopen: session/load carried the same meta" jq -e '(.metas | map(select(.[0] == "session/load")) | .[0][1]) as $l | $l != null and $l == .metas[0][1]' "$S" || jq -c '.metas' "$S" >&2
t "reopen: the worker tool block survives (roster blockedTools, not --keep-tools all)" jq -e '(.metas | map(select(.[0] == "session/load")) | .[0][1].claudeCode.options.disallowedTools) | index("Workflow")' "$S"
t "reopen: set_mode bypassPermissions re-sent" bash -c '[ "$(jq "[.setLog[] | select(. == [\"mode\",\"bypassPermissions\"])] | length" "$1")" -ge 2 ]' _ "$S"
t "reopen: observedMode bypassPermissions" bash -c '[ "$(jq -r .observedMode "$1")" = bypassPermissions ]' _ "$A/c1.status.json"
"$FLEET" stop c1 >/dev/null 2>&1

# ---- (4) negative: SKIPVAR=1 alone never passes the ACP proof (#299)
out=$(STUB_ACP_REJECT_MODE=bypassPermissions "$FLEET" launch --cli claude --dir "$T" --transport acp n1 prompt "$T/first.txt" 2>&1); rc=$?
t "mode refused: the proof fails though SKIPVAR=1 is exported" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "ACP danger proof failed for n1:.*mode=default"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "  (control: SKIPVAR=1 was in the lane script)" grep -q "$SKIPVAR=1" "$FLEET_STATE/launch/n1.sh"
t "  the failure names the set_mode error" bash -c 'printf "%s" "$1" | grep -q "set_mode-error"' _ "$out"
"$FLEET" stop n1 >/dev/null 2>&1
out=$(STUB_ACP_LOAD_MODE=default STUB_ACP_REJECT_MODE=bypassPermissions "$FLEET" launch --cli claude --dir "$T" --transport acp --no-proof n2 prompt "$T/first.txt" 2>&1); rc=$?
t "control: --no-proof skips the danger proof" bash -c '[ "$2" = 0 ]' _ "$out" "$rc"
"$FLEET" stop n2 >/dev/null 2>&1

# ---- (5) tmux stays the default for claude, unchanged
out=$("$FLEET" launch --dry-run --cli claude --dir "$T" tm1 prompt "$T/first.txt" 2>&1)
t "tmux: --dangerously-skip-permissions -n tm1 unchanged" bash -c 'printf "%s" "$1" | grep -q -- "--dangerously-skip-permissions -n tm1 "' _ "$out"

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]
