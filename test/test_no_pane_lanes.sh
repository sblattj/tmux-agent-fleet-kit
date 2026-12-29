#!/usr/bin/env bash
# Lanes that run without a tmux pane (--transport acp). (1) The app's lane list (lib/fleet_ui_lanes.py) shows a running
# one as live and a dead one as gone, whatever its row's pid belongs to now. (2) A lane moved out of tmux and back is a
# tmux lane again: ls, send, park, reopen and stop all work, and a row already saved with the wrong kind heals on the
# next fleet command. Scratch state and HOME, a private tmux server, the stub CLI and ACP agent. Exit 1 on FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE
. "$(dirname "$0")/no_host_roles.sh"
. "$(dirname "$0")/no_host_tick.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetnp.XXXXXX"); T=$(cd "$T" && pwd -P)
no_host_tick "$T"
export HOME=$T/home CODEX_HOME=$T/codex-home FLEET_CONFIG_DIR=$T/cfg
export FLEET_TMUX_SOCKET=fleetnp-$$
export FLEET_TMUX_SESSION=npsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export STUB_ACP_STORE=$T/stub-store
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
mkdir -p "$HOME" "$CODEX_HOME" "$FLEET_CONFIG_DIR" "$FLEET_STATE" "$STUB_ACP_STORE"
. "$HERE/reap_run_procs.sh"
OTHER=
cleanup() { local rc=$?
  [ -z "$OTHER" ] || { kill "$OTHER" 2>/dev/null; wait "$OTHER" 2>/dev/null; }
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"; exit "$rc"; }
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
tmx() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
row() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // "none"' "$FLEET_STATE/roster.json"; }
patch_row() { jq --arg n "$1" --argjson p "$2" '.[$n] += $p' "$FLEET_STATE/roster.json" > "$T/r.json" && mv "$T/r.json" "$FLEET_STATE/roster.json"; }
app() { # name -> what the app's lane list says
  python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_ui_api, fleet_ui_lanes
print(next((l["status"] for l in fleet_ui_lanes.lanes(fleet_ui_api.Ctx())[1]["lanes"] if l["name"] == sys.argv[2]), "absent"))' "$ROOT/lib" "$1" 2>&1; }
says() { local got; got=$(app "$1"); [ "$got" = "$2" ] || { echo "  app says $1 is: $got" >&2; return 1; }; }
tt() { local label=$1; shift; if "$@"; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi; }
run() { out=$("$@" 2>&1); rc=$?; }
ok() { tt "$1" test "$rc" = 0; [ "$rc" = 0 ] || printf '%s\n' "$out" >&2; }
ls_line() { "$FLEET" ls 2>/dev/null | grep "^$1 "; }
printf 'hello\n' > "$T/first.txt"
launch() { run "$FLEET" launch --no-proof --cli claude --dir "$T" "$@"; }

# ---- (1) the app's lane list, first with no tmux server at all
launch --transport acp np prompt "$T/first.txt"; ok "launch a lane with no pane"
tt "running, no tmux server: the app says live" says np live
launch tm prompt "$T/first.txt"; ok "launch a tmux lane"
tt "running, tmux server up: the app says live" says np live
tt "a tmux lane: live, as before" says tm live
host=$(row np pid); agent=$(cat "$FLEET_STATE/acp/np.status.json" | jq -r '.agentPid // empty')
kill -9 "$host" $agent 2>/dev/null
for _ in $(seq 100); do kill -0 "$host" 2>/dev/null || break; sleep 0.1; done
tt "its host died (the socket file is left): gone" says np gone
sleep 600 & OTHER=$!
patch_row np "{\"pid\":$OTHER,\"wrapperPid\":$OTHER}"
tt "its pid belongs to something else now: gone" says np gone
mkdir -p "$FLEET_STATE/acp"
printf '{"state":"tui","pid":%s,"pidStart":1}\n' "$OTHER" > "$FLEET_STATE/acp/np.handoff.json"
tt "a handoff whose pid was reused: gone" says np gone
printf '{"state":"tui","pid":%s}\n' "$OTHER" > "$FLEET_STATE/acp/np.handoff.json"
tt "handed off to its own TUI, which runs: live" says np live

# ---- (2) out of tmux and back
launch mv prompt "$T/first.txt"; ok "launch a tmux lane to move"
sid=$(row mv session_id)
run "$FLEET" park --force --no-compact mv; ok "park it"
# the two fake agents keep separate stores (a real CLI has one): give the no-pane one this session
echo '{"history": [], "config": {}}' > "$STUB_ACP_STORE/$sid.json"
launch --transport acp mv resume "$sid"; ok "resume it with no pane"
tt "the row says acp, no pane" test "$(row mv transport) $(row mv pane)" = "acp none"
run "$FLEET" park --force --no-compact mv; ok "park the no-pane lane"
launch --transport tmux mv resume "$sid"; ok "resume it in tmux"
tt "the row is a tmux lane again" test "$(row mv transport)" = tmux
moved_works() { # label
  tt "$1: fleet ls says its pane is alive" bash -c 'printf "%s" "$1" | grep -q "pane=%[0-9]* alive"' _ "$(ls_line mv)"
  run "$FLEET" send mv "are you there"; ok "$1: send"
  tt "$1: the wake went to the pane" bash -c 'printf "%s" "$1" | grep -q "tmux send-keys"' _ "$out"
  tt "$1: the app says live" says mv live
}
moved_works "moved back"
run "$FLEET" park --force --no-compact mv; ok "moved back: park"
run "$FLEET" reopen --no-proof mv; ok "moved back: reopen, still in tmux"
tt "reopened in a pane" bash -c 'case $1 in %*) ;; *) exit 1 ;; esac' _ "$(row mv pane)"
run "$FLEET" stop mv; ok "moved back: stop"
tt "stop was a tmux stop, not an ACP one" bash -c 'case $1 in *transport=acp*) exit 1 ;; esac' _ "$out"

# ---- (3) a row an earlier kit saved with the wrong kind
launch --transport tmux mv resume "$sid"; ok "start it again"
patch_row mv '{"transport":"acp"}'
moved_works "saved wrong, then fleet ls"
tt "the row is healed" test "$(row mv transport)" = tmux
patch_row mv '{"transport":"acp"}'
run "$FLEET" send mv "run it with --dry-run first"; ok "saved wrong, send first: send"
tt "saved wrong, send first: the wake went to the pane" bash -c 'printf "%s" "$1" | grep -q "tmux send-keys"' _ "$out"
patch_row mv '{"transport":"acp"}'
LC="$(dirname "$FLEET")/fleet-lifecycle"
run env FLEET_TICK_READONLY=1 "$LC" tick --json --no-hooks; ok "read-only tick"; tt "a read-only tick repairs nothing" test "$(row mv transport)" = acp
run "$LC" cleanup; ok "cleanup dry run"; tt "a cleanup dry run repairs nothing" test "$(row mv transport)" = acp
: > "$FLEET_STATE/pause.json"
run "$LC" tick --json --no-hooks; ok "paused tick"; tt "a paused tick repairs nothing" test "$(row mv transport)" = acp
run "$LC" handoff mv --check; tt "handoff --check repairs nothing" test "$(row mv transport)" = acp
run "$LC" restore --help; tt "restore --help repairs nothing" test "$(row mv transport)" = acp
run "$FLEET" prepare-restart --wait 1m --dry-run; tt "a prepare-restart dry run repairs nothing" test "$(row mv transport)" = acp
run "$FLEET" sleep --status; tt "sleep --status repairs nothing" test "$(row mv transport)" = acp
run "$FLEET" ls; tt "a paused fleet's records are repaired, so stop works there" test "$(row mv transport)" = tmux
patch_row mv '{"transport":"acp"}'
rm -f "${FLEET_STATE:?}/pause.json"
run "$FLEET" park --force --no-compact mv; ok "saved wrong, park first: park"
tt "saved wrong, park first: the record is repaired" test "$(row mv transport)" = tmux
patch_row mv '{"status":"live"}'
run "$FLEET" reopen --no-proof mv; patch_row mv '{"transport":"acp"}'
run "$FLEET" stop mv; ok "saved wrong, stop first: stop"
# ---- (4) a start in a pane that fails leaves a no-pane lane as it was
run "$FLEET" park --force --no-compact mv
launch --transport acp mv resume "$sid"; ok "no pane again"
run "$FLEET" park --force --no-compact mv; ok "park it again"
run env FLEET_CLAUDE_BIN=/usr/bin/false FLEET_PROOF_TIMEOUT=5 "$FLEET" launch --cli claude --dir "$T" --transport tmux mv resume "$sid"
tt "a CLI that exits fails the start in a pane" test "$rc" != 0
tt "the failed start keeps it a lane with no pane" test "$(row mv transport) $(row mv pane)" = "acp none"
tt "the failed start leaves it parked" test "$(row mv status)" = parked
patch_row mv "$(jq -nc --arg g "$T/goal.json" '{session_id:null, startFromGoal:true, goalFile:$g}')"
printf '{}\n' > "$T/goal.json"
run env FLEET_CLAUDE_BIN=/usr/bin/false FLEET_PROOF_TIMEOUT=5 "$FLEET" launch --cli claude --dir "$T" --transport tmux mv prompt "$T/first.txt"
tt "from a goal, a CLI that exits fails the start too" test "$rc" != 0
tt "from a goal, it stays a lane with no pane" test "$(row mv transport) $(row mv pane) $(row mv status)" = "acp none parked"
patch_row mv '{"pane":""}'
run "$FLEET" ls; tt "an empty pane is no pane: the repair leaves the lane alone" test "$(row mv transport)" = acp
patch_row mv '{"pane":null}'
launch --transport acp np2 prompt "$T/first.txt"; ok "launch a second no-pane lane"
"$FLEET" ls >/dev/null 2>&1
tt "a real no-pane lane keeps its kind" test "$(row np2 transport) $(row np2 pane)" = "acp none"

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAIL"; exit 1; }
