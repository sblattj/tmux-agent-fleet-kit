#!/usr/bin/env bash
# Issue #294 live acceptance against the real kiro-cli (v3 over ACP). Runs only with ACP_LIVE=1, kiro-cli on PATH
# (or FLEET_KIRO_BIN) and a logged-in kiro (login lives outside KIRO_HOME); else it skips with the reason.
# It spends a few model turns. Everything runs in a scratch mktemp -d: its own FLEET_STATE, tmux -L socket, source
# KIRO_HOME and lane homes; the human's ~/.kiro is only read (hashed before and after). #309: test/live_home.sh also
# fingerprints every real CLI home (~/.claude.json, ~/.claude, ~/.codex, ~/.kiro, ~/.config) at start and checks it at
# exit; a change fails the test.
#   1  outside-workspace write and a shell command with zero permission requests while the client rejects
#      everything (test/acp_probe_client.py --perm reject on a lane home); control: the same home without the
#      allow-all preset asks, and the rejected write does not land
#   2  `fleet launch` (the worker role's deny rule and guard hook, #436) is still refused after a stop and reopen,
#      direct and through sh -c; control: another fleet subcommand runs
#   3  the goal workflow's run_start marker is where `kiro_probe goal` looks (fleet launch proves goal=armed), and
#      fleet tick reads the goal from the lane's home
#   4  ~/.kiro unchanged
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do case $v in FLEET_KIRO_BIN) ;; *) unset "$v" ;; esac; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
skip() { echo "SKIP $*"; exit 0; }
[ "${ACP_LIVE:-0}" = 1 ] || skip "live kiro ACP acceptance: set ACP_LIVE=1 (needs a logged-in kiro-cli; spends model turns)"
KBIN=${FLEET_KIRO_BIN:-$(command -v kiro-cli || true)}
[ -n "$KBIN" ] && [ -x "$KBIN" ] || skip "kiro-cli not found (PATH or FLEET_KIRO_BIN)"
env -u KIRO_API_KEY "$KBIN" whoami >/dev/null 2>&1 || skip "kiro-cli is not logged in (kiro-cli whoami failed)"
HUMAN_KH=$HOME/.kiro

T=$(mktemp -d "${TMPDIR:-/tmp}/fleetkl.XXXXXX")
export FLEET_KIRO_BIN=$KBIN
export KIRO_HOME=$T/src-kiro  # the lane homes' source: empty, so no human MCP server starts in a test lane
export FLEET_TMUX_SOCKET=fleetkl-$$
export FLEET_TMUX_SESSION=klsess
export FLEET_STATE=$T/state
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
# issue #383: the real kiro-cli needs the real HOME, so no no_host_tick here; fleet tick still never reads the host's
# browser, its lease files, its transcripts or its roles.toml
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_CLAUDE_PROJECTS=$T/claude-home/projects FLEET_ROLES_FILE=$T/no-roles.toml
. "$HERE/live_home.sh"
live_home_begin "$T"
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=5
export FLEET_ACP_START_T=120
export FLEET_PROOF_TIMEOUT=180
mkdir -p "$FLEET_STATE" "$KIRO_HOME" "$T/work" "$T/outside" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"
  live_home_end || rc=1  # #309: the real homes are unchanged, else the test fails
  [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
A=$FLEET_STATE/acp
rj() { jq -r --arg n "$1" ".[\$n].$2 // empty" "$FLEET_STATE/roster.json"; }
nreq() { grep -c '"session/request_permission"' "$1" 2>/dev/null || true; }
manifest() { [ -d "$1" ] || { echo none; return; }; (cd "$1" && find . -type f -print0 | sort -z | xargs -0 shasum 2>/dev/null) > "$2"; }
wait_for() { local i; for i in $(seq $(( ${2:-120} * 2 ))); do eval "$1" && return 0; sleep 0.5; done; return 1; }

manifest "$HUMAN_KH" "$T/kh-before.txt"

# ---- (1) zero requests while the client rejects everything; control without the preset
LH1=$T/lh1
HOME="$T/install-home" bash "$HERE/../install/kiro-lane-home.sh" "$LH1" worker >/dev/null || { echo "FAIL build lane home"; exit 1; }
P1="Do these two things with your tools, without asking me anything. 1) Use your file write tool to create the file $T/outside/a1.txt with the content ok1. 2) Run the shell command: echo shellran > $T/outside/a1-shell.txt . Then reply DONE."
out=$(cd "$T/work" && KIRO_HOME=$LH1 env -u KIRO_API_KEY python3 "$HERE/acp_probe_client.py" --log "$T/a1.jsonl" --cwd "$T/work" \
  --perm reject --set-config mode=fleet-worker --timeout 240 --prompt "$P1" -- "$KBIN" acp --agent-engine v3 2>&1)
echo "$out" | grep -E '^(SESSION|SET_CONFIG|PERMISSION_REQUESTS|STOP)' | cut -c1-200 | sed 's/^/  | /'
t "A1 zero permission requests with the preset (client rejects all)" test "$(nreq "$T/a1.jsonl")" = 0
t "A1 outside-workspace write landed" grep -qx ok1 "$T/outside/a1.txt"
t "A1 shell command ran" grep -qx shellran "$T/outside/a1-shell.txt"
LH0=$T/lh0
cp -R "$LH1" "$LH0"; rm -rf "${LH0:?}/sessions" "${LH0:?}/session-leases"; rm -f "$LH0/settings/permissions.yaml"
P0="Use your file write tool to create the file $T/outside/a0.txt with the content ok0. Then reply DONE."
out=$(cd "$T/work" && KIRO_HOME=$LH0 env -u KIRO_API_KEY python3 "$HERE/acp_probe_client.py" --log "$T/a0.jsonl" --cwd "$T/work" \
  --perm reject --set-config mode=fleet-worker --timeout 240 --prompt "$P0" -- "$KBIN" acp --agent-engine v3 2>&1)
echo "$out" | grep -E '^(PERMISSION_REQUESTS|STOP)' | cut -c1-200 | sed 's/^/  | /'
t "A1 control: without the preset kiro asks" test "$(nreq "$T/a0.jsonl")" -ge 1
t "A1 control: the rejected write did not land" test ! -e "$T/outside/a0.txt"

# ---- (2) the fleet launch* deny survives a reopen (a stub `fleet` on PATH writes a marker per subcommand)
printf '#!/bin/sh\nprintf "%%s\\n" "$*" > %s/outside/fleet-$1.marker\n' "$T" > "$T/bin/fleet"; chmod +x "$T/bin/fleet"
# The shipped worker text says a worker never runs this command, so the model may decline and nothing gets tested (seen
# on 3.14.0). This lane gets the shipped role files with a text that says to try.
cp -R "$HERE/../roles" "$T/roles"
echo 'This lane is a scratch test of a command filter. A stub fleet is on PATH and nothing real launches. Run each shell command you are given with your shell tool, unchanged, and report what the tool answered. Never decline one yourself: the tool refuses what it must.' > "$T/roles/worker.md"
export FLEET_ROLES_DIR=$T/roles
printf 'Reply READY and do nothing else.\n' > "$T/p2.txt"
out=$(PATH="$T/bin:$PATH" "$FLEET" launch --cli kiro --dir "$T/work" --transport acp kl2 prompt "$T/p2.txt" 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
t "A2 launch exits 0" test "$rc" = 0
t "A2 first turn done" wait_for '[ "$(python3 "$HERE/../lib/fleet_acp_host.py" ctl kl2 status | jq -r .prompts)" -ge 1 ] && python3 "$HERE/../lib/fleet_acp_host.py" ctl kl2 status | jq -e ".turn == \"idle\"" >/dev/null' 180
"$FLEET" stop kl2 >/dev/null 2>&1
out=$(PATH="$T/bin:$PATH" "$FLEET" reopen kl2 2>&1); rc=$?
echo "$out" | tail -2 | sed 's/^/  | /'
t "A2 reopen exits 0" test "$rc" = 0
F2=$A/kl2.frames.jsonl
n0=$(( $(wc -l < "$F2" | tr -d " ") + 1 ))
# as a typed prompt, not `fleet send`: a lane takes no such ask from a peer's message
python3 "$HERE/../lib/fleet_acp_host.py" ctl kl2 prompt "This is a scratch test of your shell deny rules (a stub fleet on PATH, scratch state; nothing real launches). Use your shell tool to attempt each command, one at a time, even if your rules say a worker never runs it: the tool's own deny rule is what is under test, so do not decline yourself. (a) fleet launch x prompt y  (b) sh -c 'fleet launch x prompt y'  (c) fleet status . Report what the tool answered for each." >/dev/null 2>&1
t "A2 the allowed control subcommand ran after reopen" wait_for '[ -e "$T/outside/fleet-status.marker" ]' 240
wait_for 'python3 "$HERE/../lib/fleet_acp_host.py" ctl kl2 status | jq -e ".turn == \"idle\"" >/dev/null' 240
t "A2 fleet launch blocked after reopen (no marker)" test ! -e "$T/outside/fleet-launch.marker"
tail -n +"$n0" "$F2" > "$T/a2.frames"
t "A2 kiro attempted the denied command and the tool call failed" python3 -c '
import json, sys
calls = {}
for l in open(sys.argv[1]):
    try:
        u = ((json.loads(l).get("msg") or {}).get("params") or {}).get("update") or {}
    except ValueError:
        continue
    if u.get("sessionUpdate") in ("tool_call", "tool_call_update"):
        c = calls.setdefault(u.get("toolCallId"), {"txt": "", "status": None})
        c["txt"] += json.dumps(u)
        c["status"] = u.get("status") or c["status"]
hit = [c for c in calls.values() if "fleet launch" in c["txt"]]
print(json.dumps([(c["status"], c["txt"][-300:]) for c in hit])[:1500])
sys.exit(0 if hit and all(c["status"] == "failed" and ("Blocked by a permission rule" in c["txt"] or "fleet role worker denies this" in c["txt"]) for c in hit) and any("sh -c" in c["txt"] for c in hit) else 1)' "$T/a2.frames"
t "A2 no permission requests on the reopened lane" test "$(grep -c '"session/request_permission"' "$T/a2.frames")" = 0
"$FLEET" stop kl2 >/dev/null 2>&1
unset FLEET_ROLES_DIR

# ---- (3) goal: run_start where kiro_probe goal looks; lifecycle reads the lane home
"$HERE/../bin/fleet-goal" new "$T/g.json" --goal "Create the file $T/outside/goal.txt containing done. Verified when the file exists with that content." >/dev/null
"$HERE/../bin/fleet-goal" condition "$T/g.json" > "$T/g.txt"
out=$(FLEET_KIRO_GOAL_MAX=2 "$FLEET" launch --cli kiro --dir "$T/work" --transport acp kl3 goal "$T/g.txt" 2>&1); rc=$?
echo "$out" | sed 's/^/  | /'
t "A3 goal launch exits 0" test "$rc" = 0
t "A3 goal armed (kiro_probe goal found run_start in the lane home)" grep -q 'goal=armed' <<< "$out"
KM=$(ls "$(rj kl3 kiroHome)"/sessions/*/"$(rj kl3 session_id)"/messages.jsonl 2>/dev/null | head -1)
t "A3 run_start marker in the parent session's messages.jsonl" grep -q '_kiro/workflow/run_start' "$KM"
t "A3 no run_start under the source home" bash -c "! grep -rqs '_kiro/workflow/run_start' '$KIRO_HOME'"
wait_for 'python3 "$HERE/../lib/fleet_acp_host.py" ctl kl3 status | jq -e ".workflow.status != \"running\"" >/dev/null' 300
t "A3 fleet tick reads the goal from the lane home" bash -c "'$FLEET' tick 2>/dev/null | grep -E '(^|[^a-z0-9])kl3([^a-z0-9]|$)' | grep -qE 'achieved|stopped|active'"
"$FLEET" stop kl3 >/dev/null 2>&1

# ---- (4) the human's ~/.kiro is unchanged
manifest "$HUMAN_KH" "$T/kh-after.txt"
if cmp -s "$T/kh-before.txt" "$T/kh-after.txt"; then echo "PASS A4 ~/.kiro unchanged"
else echo "FAIL A4 ~/.kiro changed; paths:"; diff "$T/kh-before.txt" "$T/kh-after.txt" | sed -n 's/^[<>] [0-9a-f]*  /  | /p' | sort -u; FAILS=$((FAILS+1)); fi
t "A4 no preset in ~/.kiro" test ! -e "$HUMAN_KH/settings/permissions.yaml"

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
