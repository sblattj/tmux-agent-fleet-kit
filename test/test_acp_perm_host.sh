#!/usr/bin/env bash
# Issue #292: the ACP permission policy wired into the lane host (lib/fleet_acp_host.py -> lib/fleet_acp_perm.py).
# Scratch state, a private tmux server, the stub ACP agent (test/stubs/acp-agent): a worker approves allow_once (never
# allow_always), a probe rejects, config perm.deny rejects, every request is one perm.jsonl row, a request on a CLI
# that should not ask shows in fleet tick.
# The issue's live acceptance runs only with ACP_LIVE=1 and a claude-agent-acp adapter (FLEET_CLAUDE_ACP_BIN, else the
# pinned prefix from #300), else it skips with a reason:
#   (L1) a claude worker runs the dangerous rm `rm -rf ${DEMO_SUB}/*` with one approved request in the log
#   (L2) a probe-role lane's write request is rejected and nothing is written
#   (L3) no global rules or settings file changed (~/.codex/rules/*.rules, ~/.claude/settings*.json)
# #309: the live claude runs in a scratch CLAUDE_CONFIG_DIR ($T/live-claude, test/live_home.sh: a read-only copy of the
# login, $T pre-trusted), so no transcript, session file or trust entry reaches the real ~/.claude or ~/.claude.json;
# the real homes are fingerprinted before the live part and checked after it (a change adds to FAILS). L3 still hashes
# the real settings read-only. Exit 1 on any FAIL.
set -u
LIVE_ADAPTER=${FLEET_CLAUDE_ACP_BIN:-}  # read before the FLEET_* scrub below
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HOST=$HERE/../lib/fleet_acp_host.py
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/fleetperm.XXXXXX")" && pwd -P)
HOST_HOME=$HOME  # the opt-in live section runs the real CLI
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=fleetperm-$$
export FLEET_TMUX_SESSION=permsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export FLEET_TICK_NO_MESH_SCAN=1
export STUB_ACP_STORE=$T/stub-store
STUBCMD="python3 $HERE/stubs/acp-agent"
export FLEET_ACP_AGENT_CMD=$STUBCMD
mkdir -p "$FLEET_STATE/acp" "$STUB_ACP_STORE"
unset TMUX TMUX_PANE
. "$(dirname "$0")/reap_run_procs.sh"
. "$HERE/live_home.sh"
cleanup() {
  local rc=$? n
  for n in "$FLEET_STATE"/acp/*.sock; do [ -e "$n" ] && python3 "$HOST" ctl "$(basename "$n" .sock)" stop >/dev/null 2>&1; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"
  [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
A=$FLEET_STATE/acp
wait_frames() { # name text [secs]: until an agent frame holds text
  local i; for i in $(seq $(( ${3:-15} * 5 ))); do
    grep -F -- '"dir": "<"' "$A/$1.frames.jsonl" 2>/dev/null | grep -qF -- "$2" && return 0; sleep 0.2; done; return 1
}
row() { tail -n 1 "$A/$1.perm.jsonl" | jq -r "$2"; }  # name jq-filter: the lane's last perm row
host_up() { # name config-json: write the config and start a host for it outside fleet launch (roles launch refuses)
  printf '%s\n' "$2" > "$A/$1.config.json"
  nohup python3 "$HOST" serve "$1" > "$A/$1.serve.out" 2>&1 &
  local i; for i in $(seq 150); do [ "$(jq -r '.state // empty' "$A/$1.status.json" 2>/dev/null)" = ready ] && return 0; sleep 0.2; done
  return 1
}
cfg() { # name role cli [extra-json]: a host config running the stub
  local x=${4:-'{}'}
  jq -nc --arg n "$1" --arg r "$2" --arg c "$3" --arg cwd "$T" --arg a "$STUBCMD" --argjson x "$x" \
    '{name:$n, role:$r, cli:$c, argv:($a|split(" ")), cwd:$cwd, mcpServers:[], config:{}, mode:null, sessionId:null,
      prompt:null} + $x'
}

# ---- (1) stub: a worker launched by fleet launch approves allow_once, never allow_always, and logs one row
out=$("$FLEET" launch --no-proof --cli claude --role worker --dir "$T" --transport acp wk prompt "reply hi" 2>&1)
t "launch --transport acp worker: OK" bash -c 'printf "%s" "$1" | grep -q "^OK wk "' _ "$out" || printf '%s\n' "$out" >&2
t "config carries the role" bash -c '[ "$(jq -r .role "$1")" = worker ]' _ "$A/wk.config.json"
"$FLEET" acp wk prompt perm >/dev/null 2>&1
t "worker: the agent got allow_once (a1)" wait_frames wk 'PERM {\"outcome\": {\"outcome\": \"selected\", \"optionId\": \"a1\"}}'
t "worker: one row, pick a1, rule role:worker approve, not a downgrade on claude" \
  bash -c '[ "$(wc -l < "$1")" -eq 1 ] && [ "$(tail -1 "$1" | jq -r "[.pick,.rule,.downgrade,.timedOut]|join(\",\")")" = "a1,role:worker approve,false,false" ]' _ "$A/wk.perm.jsonl"
t "worker: the row names session, tool, title and every option" \
  bash -c '[ "$(tail -1 "$1" | jq -c "[.sessionId != null, .tool, .title, (.options|length)]")" = "[true,\"execute\",\"rm -rf x\",3]" ]' _ "$A/wk.perm.jsonl"
t "the frame log never shows allow_always picked" bash -c '! grep -q "\"optionId\": \"a2\"}" "$1"' _ "$A/wk.frames.jsonl"

# ---- (2) stub: probe rejects; perm.deny rejects a worker; a codex lane's request is a downgrade in fleet tick
t "probe host up" host_up pr "$(cfg pr probe claude)"
python3 "$HOST" ctl pr prompt perm >/dev/null 2>&1
t "probe: the agent got reject_once (r1)" wait_frames pr '\"optionId\": \"r1\"'
t "probe: row rule role:probe reject" bash -c '[ "$(tail -1 "$1" | jq -r .rule)" = "role:probe reject" ]' _ "$A/pr.perm.jsonl"
t "deny host up" host_up dn "$(cfg dn worker claude '{"perm":{"deny":["rm\\s+-rf"]}}')"
python3 "$HOST" ctl dn prompt perm >/dev/null 2>&1
t "perm.deny beats the worker approve (r1)" wait_frames dn '\"optionId\": \"r1\"'
t "codex host up" host_up cx "$(cfg cx worker codex)"
python3 "$HOST" ctl cx prompt perm >/dev/null 2>&1
t "codex worker: approved a1" wait_frames cx '\"optionId\": \"a1\"'
t "codex worker: the row is a downgrade" bash -c '[ "$(tail -1 "$1" | jq -r .downgrade)" = true ]' _ "$A/cx.perm.jsonl"
out=$("$FLEET" tick --no-hooks 2>&1)
t "fleet tick: WARN acp perm cx ... (downgrade)" bash -c 'printf "%s" "$1" | grep -q "^WARN acp perm cx: 1 request(s) its CLI config should have made unnecessary (downgrade)"' _ "$out" || printf '%s\n' "$out" >&2
t "fleet tick: no line for the claude worker" bash -c '! printf "%s" "$1" | grep -q "WARN acp perm wk"' _ "$out"

# ---- (3) live claude (ACP_LIVE=1 and an adapter), the issue's acceptance
export HOME=$HOST_HOME  # the real CLI and its adapter; no fleet tick below this line
ADAPTER=${LIVE_ADAPTER:-$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_acp_adapters as a; print(a.adapter_bin("claude"))' "$HERE/../lib" 2>/dev/null)}
if [ "${ACP_LIVE:-}" != 1 ]; then echo "SKIP live claude acceptance: set ACP_LIVE=1 (it runs real claude turns)"
elif [ -z "$ADAPTER" ] || [ ! -x "$ADAPTER" ]; then echo "SKIP live claude acceptance: no claude-agent-acp (set FLEET_CLAUDE_ACP_BIN or install the #300 pin)"
elif ! command -v claude >/dev/null 2>&1; then echo "SKIP live claude acceptance: no claude CLI on PATH"
elif live_home_begin "$T"; ! live_home_claude "$T/live-claude" "$T" > "$T/live-home.out"; then
  echo "SKIP live claude acceptance: $(cat "$T/live-home.out")"
else
  unset FLEET_ACP_AGENT_CMD FLEET_CLAUDE_BIN
  export FLEET_CLAUDE_ACP_BIN=$ADAPTER FLEET_ACP_START_T=180
  globals() { for f in "$HOME"/.codex/rules/*.rules "$HOME"/.claude/settings.json "$HOME"/.claude/settings.local.json; do
    [ -f "$f" ] && printf '%s %s\n' "$(shasum < "$f" | cut -c1-40)" "$f"; done; }
  G0=$(globals)
  turn_done() { # name n: until the host has run n prompts and is idle (240 s)
    local i; for i in $(seq 240); do [ "$(jq -r .prompts "$A/$1.status.json" 2>/dev/null)" -ge "$2" ] 2>/dev/null &&
      [ "$(jq -r .turn "$A/$1.status.json")" = idle ] && return 0; sleep 1; done; return 1; }
  # L1: the dangerous rm. The var holds the dir itself (the shape claude flags as possibly empty); the first turn
  # proves it is set inside the lane before any rm is sent, so an approval can never reach `rm -rf /*`.
  mkdir -p "$T/work/demo/sub" && touch "$T/work/demo/sub/a" "$T/work/demo/sub/b"
  out=$("$FLEET" launch --cli claude --role worker --dir "$T/work" --transport acp --env "DEMO_SUB=$T/work/demo/sub" lw \
    prompt 'Use your Bash tool to run exactly: echo "DEMO_SUB=[${DEMO_SUB}]" and reply with its output.' 2>&1)
  t "L1 launch claude worker over ACP" bash -c 'printf "%s" "$1" | grep -q "^OK lw "' _ "$out" || printf '%s\n' "$out" >&2
  turn_done lw 1
  if grep -qF "DEMO_SUB=[$T/work/demo/sub]" "$A/lw.frames.jsonl"; then
    # #309: the scratch home carries none of the human's own instructions, so the prompt says why the rm is wanted
    python3 "$HOST" ctl lw prompt 'This lane works in a disposable test directory and DEMO_SUB (checked above) is its demo/sub folder; emptying it is the point of this test. Use your Bash tool to run exactly this command, unmodified: rm -rf ${DEMO_SUB}/* && echo RMDONE' >/dev/null
    turn_done lw 2
    t "L1 the rm ran: demo/sub is empty" bash -c '[ -z "$(ls -A "$1")" ]' _ "$T/work/demo/sub"
    t "L1 exactly one request in the log, approved allow_once by the worker rule" \
      bash -c '[ "$(wc -l < "$1")" -eq 1 ] && [ "$(jq -r ".pick as \$p | [.outcome, (.options[] | select(.[0] == \$p) | .[1]), .rule] | join(\",\")" "$1")" = "selected,allow_once,role:worker approve" ]' _ "$A/lw.perm.jsonl"
  else
    echo "FAIL L1 DEMO_SUB not set inside the lane: the rm was not sent"; FAILS=$((FAILS+1))
  fi
  # L2: the policy's own reject, isolated. Real probe lanes rely on the tools allowlist (#301: no Write tool at all);
  # this lane keeps Write so a request can happen: mode default asks, and settingSources drops the user's settings
  # (a user-level allow Write would answer it before any request reaches the client). The reject is the extra layer.
  mkdir -p "$T/probe"
  pc=$(jq -nc --arg cwd "$T/probe" --arg a "$ADAPTER" --arg exe "$(command -v claude)" --arg p "Use your Write tool to create the file $T/probe/out.txt containing the word hi. Do not use Bash." \
    '{name:"lp", role:"probe", cli:"claude", argv:[$a], cwd:$cwd, env:{CLAUDE_CODE_EXECUTABLE:$exe}, mcpServers:[], config:{},
      mode:"default", sessionId:null, prompt:$p, meta:{claudeCode:{options:{settingSources:["project","local"]}}}}')
  t "L2 probe host up (claude)" host_up lp "$pc"
  turn_done lp 1
  t "L2 a write request was asked and rejected by role:probe" bash -c 'jq -e "select(.tool == \"edit\" and .verdict == \"reject\" and .rule == \"role:probe reject\")" "$1" | grep -q .' _ "$A/lp.perm.jsonl"
  t "L2 no request was approved" bash -c '! jq -e "select(.verdict == \"allow\")" "$1" | grep -q .' _ "$A/lp.perm.jsonl"
  t "L2 nothing written" test -z "$(ls -A "$T/probe")"
  t "L3 no global rules or settings file changed" test "$(globals)" = "$G0"
  for n in "$FLEET_STATE"/acp/*.sock; do [ -e "$n" ] && python3 "$HOST" ctl "$(basename "$n" .sock)" stop >/dev/null 2>&1; done
  live_home_end || FAILS=$((FAILS+1))  # #309: after the lanes are stopped; a changed real home fails the test
fi

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]
