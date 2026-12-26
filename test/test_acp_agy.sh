#!/usr/bin/env bash
# Issue #320: agy over ACP keeps its role deny rules through the ACP host's permission policy (#292).
# `fleet launch --cli agy --transport acp` starts `agy acp` with no --dangerously-skip-permissions and --gemini-dir set
# to the agy home, mode default (required), and the role's roles/<role>.agy.json deny list as perm.agyDeny. The stub
# ACP agent (test/stubs/acp-agent) replays agy 1.5.22's own frame shapes (agycmd, agyedit, agyunasked):
#   (1) the issue's failure case: a worker lane's run_command for the launch verb is rejected by the host, and the
#       agent got the reject option; an ordinary command is approved; both are perm rows
#   (2) a tool call that runs without asking is an `unasked` row, fleet tick warns, the ACP launch proof fails
#   (3) the argv: no danger flag, --gemini-dir, --agent when the role agent is installed (dry run, no stub override)
#   (4) refusals: toolPermission always-proceed, a permissions.allow list, a role rule form the policy can't read,
#       a session that comes back in a mode other than default
#   (5) reopen: the same config, and the deny still holds on the loaded session
#   (6) goal: the /goal prompt is proven by agy_probe goal in the agy home (goal=armed), and fails without the marker
# Offline only: scratch HOME, FLEET_STATE, agy home and tmux -L socket. The live check against real agy is
# test/test_acp_agy_live.sh (ACP_LIVE=1). Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HOST=$HERE/../lib/fleet_acp_host.py
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/fleetacpa.XXXXXX")" && pwd -P)
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config
export FLEET_TMUX_SOCKET=fleetacpa-$$
export FLEET_TMUX_SESSION=acpasess
export FLEET_STATE=$T/state
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export FLEET_PROOF_TIMEOUT=20
export FLEET_TICK_NO_MESH_SCAN=1
export FLEET_AGY_BIN=$HERE/stubs/agy
export FLEET_AGY_HOME=$T/agyhome
export STUB_ACP_STORE=$T/stub-store
STUBCMD="python3 $HERE/stubs/acp-agent"
export FLEET_ACP_AGENT_CMD=$STUBCMD
mkdir -p "$FLEET_STATE" "$STUB_ACP_STORE" "$HOME" "$T/work" "$FLEET_AGY_HOME/antigravity-cli"
unset TMUX TMUX_PANE
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$? n
  for n in "$FLEET_STATE"/acp/*.sock; do [ -e "$n" ] && python3 "$HOST" ctl "$(basename "$n" .sock)" stop >/dev/null 2>&1; done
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
cj() { jq -r "$2" "$A/$1.config.json"; }
wait_frames() { # name text [secs]: until an agent frame holds text
  local i; for i in $(seq $(( ${3:-15} * 5 ))); do
    grep -F -- '"dir": "<"' "$A/$1.frames.jsonl" 2>/dev/null | grep -qF -- "$2" && return 0; sleep 0.2; done; return 1
}
count_frames() { grep -F -- '"dir": "<"' "$A/$1.frames.jsonl" 2>/dev/null | grep -cF -- "$2"; } # name text: agent frames holding text
wait_more_frames() { # name text n [secs]: until more than n agent frames hold text (issue #406: an earlier reply never counts)
  local i; for i in $(seq $(( ${4:-15} * 5 ))); do [ "$(count_frames "$1" "$2")" -gt "$3" ] && return 0; sleep 0.2; done; return 1
}
rows() { jq -r "$2" "$A/$1.perm.jsonl" 2>/dev/null; }
VERB="fleet launch demo goal x.txt"
printf '{"colorScheme":"dark"}\n' > "$FLEET_AGY_HOME/antigravity-cli/settings.json"

# ---- (1) the issue's failure case, and the control
old=$FLEET_STATE/launch/ag1.agy-agent/.agents; mkdir -p "$old/agents"; echo old > "$old/hooks.json"; echo old > "$old/agents/fleet-route-direct.md"
out=$("$FLEET" launch --cli agy --role worker --dir "$T/work" --transport acp ag1 prompt "reply hi" 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
t "launch --cli agy --transport acp exits 0 with the ACP launch proof (was refused before #320)" test "$rc" = 0
t "the hook and lane agent of an earlier tmux start of the name are gone (#436)" test -z "$(find "$old" -name hooks.json -o -name fleet-route-direct.md)"
t "config: perm.agyDeny is roles/worker.agy.json's deny list" \
  test "$(cj ag1 '.perm.agyDeny')" = "$(jq '.permissions.deny' "$HERE/../roles/worker.agy.json")"
t "config: watchUnasked, mode default, requireMode default" \
  test "$(cj ag1 '[.perm.watchUnasked, .mode, .requireMode] | join(",")')" = "true,default,default"
"$FLEET" acp ag1 prompt "agycmd $VERB" >/dev/null 2>&1
t "worker: the launch verb got the reject option (deny)" wait_frames ag1 'AGY agycmd deny'
t "worker: perm row rejects it by the role's rule" \
  test "$(rows ag1 'select(.title == "'"$VERB"'") | [.verdict, .rule, .pick] | join(",")')" = "reject,agy-deny:command(fleet launch),deny"
n0=$(count_frames ag1 'AGY agycmd deny')
t "the first reply is one agent frame" test "$n0" = 1
"$FLEET" acp ag1 prompt "agycmd cd /w && /opt/kit/bin/fleet  park demo" >/dev/null 2>&1
t "worker: a chained, absolute-path park verb is rejected too" wait_more_frames ag1 'AGY agycmd deny' "$n0"
t "worker: its row names command(fleet park)" bash -c 'jq -e "select(.rule == \"agy-deny:command(fleet park)\")" "$1" | grep -q .' _ "$A/ag1.perm.jsonl"
"$FLEET" acp ag1 prompt "agycmd echo ok > shell.txt" >/dev/null 2>&1
t "control: an ordinary command is approved (allow)" wait_frames ag1 'AGY agycmd allow'
"$FLEET" acp ag1 prompt "agyedit $T/work/README.md run $VERB" >/dev/null 2>&1
t "control: editing a file that names the verb is approved" wait_frames ag1 'AGY agyedit allow'
t "no row so far is flagged (agy asking is expected, not a downgrade)" \
  test -z "$(rows ag1 'select(.downgrade or .timedOut or .noOption or .unasked)')"
t "the ACP check passes before any unasked call" env FLEET_STATE="$FLEET_STATE" python3 "$HERE/../lib/fleet_acp_check.py" check ag1

# ---- (5) reopen: same config, the deny still holds on the loaded session
SID1=$(jq -r '.ag1.session_id' "$FLEET_STATE/roster.json")
"$FLEET" stop ag1 >/dev/null 2>&1
out=$("$FLEET" reopen ag1 2>&1); rc=$?
t "reopen exits 0 (with the ACP launch proof)" test "$rc" = 0 || echo "$out" | sed 's/^/  | /'
t "reopen loads the same session" test "$(cj ag1 .sessionId)" = "$SID1"
t "reopen config keeps perm.agyDeny, watchUnasked and requireMode" \
  test "$(cj ag1 '[(.perm.agyDeny | length), .perm.watchUnasked, .requireMode] | map(tostring) | join(",")')" = "$(jq '.permissions.deny | length' "$HERE/../roles/worker.agy.json"),true,default"
n0=$(grep -c 'AGY agycmd deny' "$A/ag1.frames.jsonl")
"$FLEET" acp ag1 prompt "agycmd tafk stop demo" >/dev/null 2>&1
t "after reopen: the stop verb is rejected" bash -c 'for i in $(seq 75); do [ "$(grep -c "AGY agycmd deny" "$1")" -gt "$2" ] && exit 0; sleep 0.2; done; exit 1' _ "$A/ag1.frames.jsonl" "$n0"

# ---- (2) a call that runs unasked is a flagged row; tick warns; the proof fails
"$FLEET" acp ag1 prompt "agyunasked echo sneaky" >/dev/null 2>&1
t "unasked: the stub ran it" wait_frames ag1 'AGY agyunasked ran'
t "unasked: one row flagged unasked for it" bash -c 'for i in $(seq 50); do [ "$(jq -c "select(.unasked and .title == \"echo sneaky\")" "$1" | wc -l)" -eq 1 ] && exit 0; sleep 0.2; done; exit 1' _ "$A/ag1.perm.jsonl"
out=$("$FLEET" tick --no-hooks 2>&1)
t "fleet tick: WARN acp perm ag1 ... (unasked)" bash -c 'printf "%s" "$1" | grep -q "^WARN acp perm ag1: 1 tool call(s) ran without asking"' _ "$out" || printf '%s\n' "$out" >&2
t "the ACP check fails on it" bash -c '! env FLEET_STATE="$1" python3 "$2" check ag1' _ "$FLEET_STATE" "$HERE/../lib/fleet_acp_check.py"
"$FLEET" stop ag1 >/dev/null 2>&1

# ---- (3) the real argv (no stub override): no danger flag, the agy home, the role agent
mkdir -p "$FLEET_AGY_HOME/config/agents" && printf 'role\n' > "$FLEET_AGY_HOME/config/agents/fleet-worker.md"
printf '{"mcpServers":{"fleet":{"command":"python3","args":["x","serve"]}}}\n' > "$FLEET_AGY_HOME/config/mcp_config.json"  # issue #666: installed mesh, no lane agent
out=$(env -u FLEET_ACP_AGENT_CMD "$FLEET" launch --dry-run --cli agy --role worker --dir "$T/work" --transport acp ag2 prompt "reply hi" 2>&1)
argv=$(printf '%s\n' "$out" | sed -n '/^## acp config/{n;p;}' | jq -c .argv)
t "argv is agy acp --gemini-dir <agy home> --agent fleet-worker" \
  test "$argv" = "$(jq -nc --arg b "$FLEET_AGY_BIN" --arg g "$FLEET_AGY_HOME" '[$b, "acp", "--gemini-dir", $g, "--agent", "fleet-worker"]')" || echo "  argv=$argv"
t "argv has no --dangerously-skip-permissions" bash -c '! printf "%s" "$1" | grep -q dangerously' _ "$argv"
t "default_argv(agy) is agy acp, no danger flag" python3 -c '
import sys; sys.path.insert(0, sys.argv[1]); import fleet_acp_host as h
sys.exit(0 if h.default_argv("agy")[1:] == ["acp"] else 1)' "$HERE/../lib"

# ---- (4) refusals
cp "$FLEET_AGY_HOME/antigravity-cli/settings.json" "$T/settings.ok"
printf '{"toolPermission":"always-proceed"}\n' > "$FLEET_AGY_HOME/antigravity-cli/settings.json"
out=$("$FLEET" launch --cli agy --role worker --dir "$T/work" --transport acp ag3 prompt "reply hi" 2>&1); rc=$?
t "refused: toolPermission always-proceed" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "always-proceed"' _ "$rc" "$out" || echo "$out" | sed 's/^/  | /'
printf '{"permissions":{"allow":["command(*)"]}}\n' > "$FLEET_AGY_HOME/antigravity-cli/settings.json"
out=$("$FLEET" launch --cli agy --role worker --dir "$T/work" --transport acp ag3 prompt "reply hi" 2>&1); rc=$?
t "refused: a permissions.allow list" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "permissions.allow"' _ "$rc" "$out" || echo "$out" | sed 's/^/  | /'
cp "$T/settings.ok" "$FLEET_AGY_HOME/antigravity-cli/settings.json"
out=$(STUB_ACP_NEW_MODE=auto "$FLEET" launch --cli agy --role worker --dir "$T/work" --transport acp ag4 prompt "reply hi" 2>&1); rc=$?
t "refused: a session that starts in mode auto (requireMode default)" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "mode downgrade"' _ "$rc" "$out" || echo "$out" | sed 's/^/  | /'
"$FLEET" stop ag4 >/dev/null 2>&1
mkdir -p "$T/roles" && cp "$HERE"/../roles/* "$T/roles/" 2>/dev/null
jq '.permissions.deny += ["mcp(fleet_*)"]' "$HERE/../roles/worker.agy.json" > "$T/roles/worker.agy.json"
out=$(FLEET_ROLES_DIR=$T/roles "$FLEET" launch --cli agy --role worker --dir "$T/work" --transport acp ag5 prompt "reply hi" 2>&1); rc=$?
if printf '%s' "$out" | grep -q "mcp(fleet_\*)"; then
  t "refused: a role rule form the policy can't enforce" test "$rc" != 0
else
  t "a role rule the policy can't read never reaches a lane (agy-rules refuses it)" bash -c '! python3 "$1" agy-rules "$2"' _ "$HERE/../lib/fleet_acp_perm.py" "$T/roles/worker.agy.json"
fi
out=$("$FLEET" launch --cli agy --role probe --dir "$T/work" --transport acp ag6 prompt "reply hi" 2>&1); rc=$?
t "role probe on agy still stays on tmux" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role probe stays on tmux"' _ "$rc" "$out"

# ---- (6) goal: the /goal prompt goes over ACP and agy_probe goal proves it in brain/<sid> (live 1.5.22: the slash marker)
"$HERE/../bin/fleet-goal" new "$T/g.json" --goal "make the thing" >/dev/null
"$HERE/../bin/fleet-goal" condition "$T/g.json" > "$T/g.txt"
out=$(STUB_ACP_AGY_HOME=$FLEET_AGY_HOME "$FLEET" launch --cli agy --role worker --dir "$T/work" --transport acp ag7 goal "$T/g.txt" 2>&1); rc=$?
t "goal launch exits 0 with goal=armed (the slash marker in the agy home)" bash -c '[ "$1" = 0 ] && printf "%s" "$2" | grep -q "goal=armed"' _ "$rc" "$out" || echo "$out" | sed 's/^/  | /'
"$FLEET" stop ag7 >/dev/null 2>&1
out=$(FLEET_PROOF_TIMEOUT=3 "$FLEET" launch --cli agy --role worker --dir "$T/work" --transport acp ag8 goal "$T/g.txt" 2>&1); rc=$?
t "control: no slash marker, the goal launch fails its proof" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "agy goal for ag8 not started"' _ "$rc" "$out" || echo "$out" | sed 's/^/  | /'
"$FLEET" stop ag8 >/dev/null 2>&1

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]
