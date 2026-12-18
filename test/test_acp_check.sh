#!/usr/bin/env bash
# Issue #299: the ACP env check (lib/fleet_acp_check.py), run by fleet launch --transport acp as the lane's proof and
# by `fleet acp NAME check`. Scratch state, a private tmux server, the stub ACP agent (test/stubs/acp-agent).
#   (1) acceptance: a claude ACP lane whose policy approves passes (launch OK, check OK); the same lane with its policy
#       off (a role that rejects, or a perm.deny rule over the rm canary) fails the check, naming the policy
#   (2) the mode the agent reports decides, never the config echo: a refused set_mode fails the launch proof
#   (3) a flagged perm row of this start fails; one from before the host started does not (a reopen keeps working)
#   (4) kiro: the session id comes from the host's status (no lease pid, no pane); a lane home without the allow-all
#       preset fails
#   (5) a dead host fails; --no-proof skips the check
# The live claude run is ACP_LIVE=1 with a claude-agent-acp adapter (FLEET_CLAUDE_ACP_BIN, else the pinned prefix
# from #300), else it skips with a reason: (L1) a live claude lane passes the check through fleet launch, (L2) the
# same adapter under a policy that rejects fails it. #309: the live claude runs in a scratch CLAUDE_CONFIG_DIR ($T/live-claude,
# test/live_home.sh: a read-only copy of the login, the live dir pre-trusted), so no transcript or trust entry reaches the
# real ~/.claude or ~/.claude.json; the real homes are fingerprinted before the live part and checked after it (a change
# adds to FAILS). Exit 1 on any FAIL.
set -u
LIVE_ADAPTER=${FLEET_CLAUDE_ACP_BIN:-}  # read before the FLEET_* scrub below
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HOST=$HERE/../lib/fleet_acp_host.py
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/fleetchk.XXXXXX")" && pwd -P)
export FLEET_TMUX_SOCKET=fleetchk-$$
export FLEET_TMUX_SESSION=chksess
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
host_up() { # name config-json: write the config and start a host for it outside fleet launch
  printf '%s\n' "$2" > "$A/$1.config.json"
  nohup python3 "$HOST" serve "$1" > "$A/$1.serve.out" 2>&1 &
  local i; for i in $(seq 150); do [ "$(jq -r '.state // empty' "$A/$1.status.json" 2>/dev/null)" = ready ] && return 0; sleep 0.2; done
  return 1
}
cfg() { # name role cli [extra-json]: a host config running the stub, with the claude _meta and mode fleet launch sets
  local x=${4:-'{}'}
  jq -nc --arg n "$1" --arg r "$2" --arg c "$3" --arg cwd "$T" --arg a "$STUBCMD" --argjson x "$x" \
    '{name:$n, role:$r, cli:$c, argv:($a|split(" ")), cwd:$cwd, mcpServers:[], config:{}, sessionId:null, prompt:null,
      mode:(if $c=="claude" then "bypassPermissions" else null end),
      meta:(if $c=="claude" then {claudeCode:{options:{disallowedTools:["AskUserQuestion"]}}} else null end)} + $x'
}
chk() { "$FLEET" acp "$1" check 2>&1; }  # name -> the check's line; exit 1 on a miss

# ---- (1) acceptance: policy on passes, policy off fails
out=$("$FLEET" launch --cli claude --role worker --dir "$T" --transport acp on prompt "reply hi" 2>&1); rc=$?
t "(1) claude ACP lane, policy on: launch proof passes (OK)" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK on .*transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "(1) the launch logged the ACP proof" grep -q "on acp danger proof ok: session=" "$FLEET_STATE/log/fleet.log"
out=$(chk on); rc=$?
t "(1) fleet acp on check: OK, the rm canary approved by the worker role" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK on session=.* cli=claude mode=bypassPermissions policy=role:worker approve"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "(1) the env var is not part of it: the ACP check reads no environment" bash -c '! grep -q "environ" "$1"' _ "$HERE/../lib/fleet_acp_check.py"
t "(1) policy off (role rejects): host up" host_up off1 "$(cfg off1 nope claude)"
out=$(chk off1); rc=$?
t "(1) claude ACP lane, policy off: check FAILs on perm-policy" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "^FAIL off1: perm-policy=reject(role:nope unknown: reject)$"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "(1) policy off (perm.deny over rm): host up" host_up off2 "$(cfg off2 worker claude '{"perm":{"deny":["rm -rf"]}}')"
out=$(chk off2); rc=$?
t "(1) perm.deny catching the canary: check FAILs on perm-policy" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "perm-policy=reject(deny:rm -rf)"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "(1) the same config with the policy on: host up" host_up on2 "$(cfg on2 worker claude)"
out=$(chk on2); rc=$?
t "(1) ... and its check passes" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK on2 "' _ "$out" "$rc" || printf '%s\n' "$out" >&2

# ---- (2) the mode the agent reports decides
out=$(STUB_ACP_REJECT_MODE=bypassPermissions "$FLEET" launch --cli claude --role worker --dir "$T" --transport acp nomode prompt "reply hi" 2>&1); rc=$?
t "(2) set_mode refused: the launch dies on the ACP danger proof" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "ACP danger proof failed for nomode:.*mode=default.*set_mode-error"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "(2) ... though the config still says bypassPermissions" bash -c '[ "$(jq -r .mode "$1")" = bypassPermissions ]' _ "$A/nomode.config.json"
python3 "$HOST" ctl nomode stop >/dev/null 2>&1

# ---- (3) perm rows: this start's flagged row fails, an earlier one does not
sid=$(jq -r .sessionId "$A/on.status.json")
jq -nc --arg s "$sid" '{t: 1, sessionId: $s, title: "old", timedOut: true}' >> "$A/on.perm.jsonl"
t "(3) a flagged row from before the host started is ignored" bash -c '"$1" acp on check' _ "$FLEET"
jq -nc --arg s "$sid" --argjson t "$(date +%s)" '{t: $t, sessionId: $s, title: "x", verdict: "reject", timedOut: true}' >> "$A/on.perm.jsonl"
out=$(chk on); rc=$?
t "(3) a timed-out request of this start: FAIL unexpected-requests=1" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "unexpected-requests=1"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
"$FLEET" stop on >/dev/null 2>&1
out=$("$FLEET" reopen on 2>&1); rc=$?
t "(3) reopen runs the proof and passes: the earlier start's rows do not count" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "(3) the reopen logged its ACP proof" bash -c '[ "$(grep -c "on acp danger proof ok" "$1")" -ge 2 ]' _ "$FLEET_STATE/log/fleet.log"

# ---- (4) kiro: session id from the host, the allow-all preset in the lane home
export STUB_ACP_SID_PREFIX=sess_  # the host refuses a kiro session id that is not v3-shaped (#294)
KH=$T/kiro-home; mkdir -p "$KH/settings"; printf 'rules: []\npolicies:\n  - allow-all\n' > "$KH/settings/permissions.yaml"
t "(4) kiro host up" host_up kr "$(cfg kr worker kiro "$(jq -nc --arg h "$KH" '{kiroHome:$h, env:{KIRO_HOME:$h}}')")"
out=$(chk kr); rc=$?
t "(4) kiro: OK with the session id the host reports (no pane, no lease)" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK kr session=$3 cli=kiro"' _ "$out" "$rc" "$(jq -r .sessionId "$A/kr.status.json")" || printf '%s\n' "$out" >&2
printf 'rules: []\npolicies: []\n' > "$KH/settings/permissions.yaml"
out=$(chk kr); rc=$?
t "(4) kiro without the allow-all preset: FAIL preset=allow-all" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "preset=allow-all"' _ "$out" "$rc" || printf '%s\n' "$out" >&2

# ---- (5) a dead host fails; --no-proof skips the check
python3 "$HOST" ctl kr stop >/dev/null 2>&1
# the host answers the stop verb before it shuts down, so a check right after can still reach it (#910)
end=$((SECONDS + 30))
while out=$(chk kr); rc=$?; [ "$out" != "FAIL kr: host-dead" ] && [ $SECONDS -lt $end ]; do sleep 0.2; done
t "(5) a stopped host: FAIL host-dead" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "^FAIL kr: host-dead$"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
out=$(STUB_ACP_REJECT_MODE=bypassPermissions "$FLEET" launch --no-proof --cli claude --role worker --dir "$T" --transport acp np prompt "reply hi" 2>&1); rc=$?
t "(5) --no-proof: the launch skips the ACP check" bash -c '[ "$2" = 0 ] && ! grep -q "np acp danger proof" "$3"' _ "$out" "$rc" "$FLEET_STATE/log/fleet.log"

# ---- live (opt-in)
ADP=$LIVE_ADAPTER
[ -n "$ADP" ] || ADP=$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_acp_adapters as a; print(a.adapter_bin("claude") or "")' "$HERE/../lib" 2>/dev/null)
if [ "${ACP_LIVE:-}" != 1 ]; then echo "SKIP live claude ACP check: set ACP_LIVE=1 to run it"
elif [ -z "$ADP" ] || [ ! -x "$ADP" ]; then echo "SKIP live claude ACP check: no claude-agent-acp adapter (FLEET_CLAUDE_ACP_BIN or the #300 pin)"
elif ! command -v claude >/dev/null 2>&1; then echo "SKIP live claude ACP check: no claude on PATH"
elif LD=$T/live; mkdir -p "$LD"; live_home_begin "$T"; ! live_home_claude "$T/live-claude" "$LD" > "$T/live-home.out"; then
  echo "SKIP live claude ACP check: $(cat "$T/live-home.out")"
else
  out=$(env -u FLEET_ACP_AGENT_CMD FLEET_CLAUDE_BIN="$(command -v claude)" FLEET_CLAUDE_ACP_BIN="$ADP" FLEET_ACP_START_T=120 \
    "$FLEET" launch --cli claude --role worker --dir "$LD" --transport acp live1 prompt "reply with the word READY" 2>&1); rc=$?
  t "(L1) live claude ACP lane: the launch proof passes" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK live1 "' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  out=$(chk live1); rc=$?
  t "(L1) live: check OK with mode bypassPermissions the adapter reports" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "mode=bypassPermissions"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
  # live2: live1's own launch script and config (adapter, env, _meta), with a role whose policy rejects the rm canary
  jq -c '.role = "nope" | .sessionId = null | .name = "live2"' "$A/live1.config.json" > "$A/live2.config.json"
  sed 's/live1/live2/g' "$FLEET_STATE/launch/live1.sh" > "$FLEET_STATE/launch/live2.sh"; chmod +x "$FLEET_STATE/launch/live2.sh"
  python3 "$HOST" ctl live1 stop >/dev/null 2>&1
  python3 "$HOST" spawn live2 "$FLEET_STATE/launch/live2.sh" >/dev/null 2>&1
  t "(L2) live claude under a rejecting policy: host up" bash -c 'for i in $(seq 600); do [ "$(jq -r ".state // empty" "$1" 2>/dev/null)" = ready ] && exit 0; sleep 0.2; done; exit 1' _ "$A/live2.status.json"
  out=$(chk live2); rc=$?
  t "(L2) live: check FAILs on perm-policy alone (mode, session, AskUserQuestion still hold)" bash -c '[ "$2" = 1 ] && [ "$1" = "FAIL live2: perm-policy=reject(role:nope unknown: reject)" ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
fi
live_home_end || FAILS=$((FAILS+1))  # #309: no-op unless the live part began; a changed real home fails the test

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
