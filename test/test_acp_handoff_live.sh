#!/usr/bin/env bash
# Issue #298 live acceptance: a real claude lane over ACP (claude-agent-acp) handed off to the real claude TUI and back,
# in a throwaway scratch dir with its own FLEET_STATE and tmux -L socket. Opt-in: runs only with ACP_LIVE=1, a claude
# binary (FLEET_CLAUDE_BIN or `claude` on PATH) and the adapter (FLEET_CLAUDE_ACP_BIN or `claude-agent-acp` on PATH);
# otherwise it prints SKIP with the reason and exits 0. It spends real model turns (sonnet). #309: claude runs in a
# scratch CLAUDE_CONFIG_DIR under the scratch dir (test/live_home.sh: a read-only copy of the login, the work dir
# pre-trusted), so its transcripts, session files and trust entry stay out of the real ~/.claude and ~/.claude.json;
# the real homes are fingerprinted before and checked at exit, and a change fails the test.
# Checks: an ACP turn is recalled in the TUI and a TUI turn is recalled over ACP after the reopen; while the TUI runs a
# second writer is refused (the lock, a reopen, a second handoff); the lock is kind tui then host; the transcript gains
# no fork. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do [ "$v" = FLEET_CLAUDE_BIN ] || [ "$v" = FLEET_CLAUDE_ACP_BIN ] || unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
skip() { echo "SKIP test_acp_handoff_live: $1"; exit 0; }
[ "${ACP_LIVE:-}" = 1 ] || skip "set ACP_LIVE=1 to run (real model turns)"
CB=${FLEET_CLAUDE_BIN:-$(command -v claude || true)}
AB=${FLEET_CLAUDE_ACP_BIN:-$(command -v claude-agent-acp || true)}
[ -n "$CB" ] && [ -x "$CB" ] || skip "no claude binary (FLEET_CLAUDE_BIN or claude on PATH)"
[ -n "$AB" ] && [ -x "$AB" ] || skip "no claude-agent-acp adapter (FLEET_CLAUDE_ACP_BIN or claude-agent-acp on PATH)"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleethandofflive.XXXXXX"); T=$(cd "$T" && pwd -P)
W=$T/work; mkdir -p "$W"
. "$HERE/live_home.sh"
live_home_begin "$T"
if ! live_home_claude "$T/claude-home" "$W" > "$T/live-home.out"; then r=$(cat "$T/live-home.out"); rm -rf "${T:?}"; skip "$r"; fi
export FLEET_STATE=$T/state FLEET_TMUX_SOCKET=fleethandofflive-$$ FLEET_TMUX_SESSION=hlive FLEET_NO_DESKS=1 FLEET_DIR=$W
export FLEET_CLAUDE_BIN=$CB FLEET_CLAUDE_ACP_BIN=$AB FLEET_ACP_START_T=180
A=$FLEET_STATE/acp
SLUG=$CLAUDE_CONFIG_DIR/projects/$(printf '%s' "$W" | sed 's#[^A-Za-z0-9]#-#g')
TM="tmux -L $FLEET_TMUX_SOCKET"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  $TM send-keys -t "=$FLEET_TMUX_SESSION:L1-tui" C-c C-c 2>/dev/null
  "$FLEET" stop L1 >/dev/null 2>&1
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"
  live_home_end || rc=1  # #309: the real homes are unchanged, else the test fails
  [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT
FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi; }
not() { ! "$@"; }
said() { local i; for i in $(seq $(( $3 * 2 ))); do
    python3 -c '
import json, sys
t = ""
for l in open(sys.argv[1]):
    u = ((json.loads(l).get("msg") or {}).get("params") or {}).get("update") or {}
    if u.get("sessionUpdate") == "agent_message_chunk":
        t += (u.get("content") or {}).get("text") or ""
sys.exit(0 if sys.argv[2] in t else 1)' "$A/$1.frames.jsonl" "$2" 2>/dev/null && return 0; sleep 0.5; done; return 1; }
idle() { local i; for i in $(seq $(( $2 * 2 ))); do [ "$(jq -r .turn "$A/$1.status.json" 2>/dev/null)" = idle ] && return 0; sleep 0.5; done; return 1; }
ask() { "$FLEET" acp "$1" prompt "$2" >/dev/null; said "$1" "$3" 180; idle "$1" 60; }
pane() { $TM capture-pane -p -J -S -200 -t "=$FLEET_TMUX_SESSION:L1-tui" 2>/dev/null; }
# a reply line: the word on a line that is not the typed prompt (the prompts never contain the answer words)
in_pane() { local i; for i in $(seq $(( $2 * 2 ))); do pane | grep -v '^>' | grep -q -- "$1" && return 0; sleep 0.5; done; return 1; }
type_tui() { $TM send-keys -t "=$FLEET_TMUX_SESSION:L1-tui" -l -- "$1"; sleep 1; $TM send-keys -t "=$FLEET_TMUX_SESSION:L1-tui" Enter; }
sid() { jq -r .sessionId "$A/L1.status.json" 2>/dev/null; }
lock_kind() { python3 "$ROOT/lib/fleet_acp_handoff.py" writer "$1" | jq -r 'select(.held) | .kind'; }
take_lock() { FLEET_STATE=$FLEET_STATE python3 -c 'import sys; sys.path.insert(0, sys.argv[2]); import fleet_acp_host as H
sys.exit(0 if H.take_writer(sys.argv[1], "probe", "probe") is not None else 1)' "$1" "$ROOT/lib"; }
hstate() { jq -r .state "$A/L1.handoff.json" 2>/dev/null; }
until_ok() { local n=$1 i; shift; for i in $(seq $(( n * 2 ))); do "$@" && return 0; sleep 0.5; done; return 1; }
N1=HERON-$RANDOM N2=OTTER-$RANDOM
CTX="Context: you are a scratch test lane under $T, a throwaway dir; no tools are needed."

# ---- an ACP turn
printf '%s Remember the codeword %s for later. Reply only OK.\n' "$CTX" "$N1" > "$T/first.txt"
"$FLEET" launch --cli claude --model sonnet --dir "$W" --transport acp L1 prompt "$T/first.txt" >/dev/null 2>&1
t "acp: the first turn finished" until_ok 180 bash -c '[ "$(jq -r .turn "$1")" = idle ] && grep -q agent_message_chunk "$2"' _ "$A/L1.status.json" "$A/L1.frames.jsonl"
SID=$(sid)
t "acp: a session id" test -n "$SID"
t "acp: the host holds the lock (kind host)" test "$(lock_kind "$SID")" = host
T0=$(ls "$SLUG"/"$SID".jsonl 2>/dev/null)
F0=$(python3 "$ROOT/lib/fleet_acp_handoff.py" branches "$T0" 2>/dev/null | jq -r .forks)

# ---- handoff refused while the host is live, then done with --stop
out=$(FLEET_ROLE= "$FLEET" acp handoff L1 2>&1); rc=$?
t "handoff while the host is live: refused" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "host is live"' _ "$out" "$rc"
out=$(FLEET_ROLE= "$FLEET" acp handoff L1 --stop 2>&1); rc=$?
echo "  | $out"
t "handoff --stop: OK" test "$rc" = 0
t "  the lock is kind tui" test "$(lock_kind "$SID")" = tui
t "  the script runs the real claude with the danger flags and --resume SID" \
  bash -c 'grep -q -- "--dangerously-skip-permissions" "$1" && grep -q -- "--resume $2" "$1" && grep -qF "$3" "$1"' _ "$A/L1.handoff.sh" "$SID" "$CB"
# the TUI: the scratch home pre-trusts the work dir; accept a trust prompt anyway if one shows (it lands in the
# scratch .claude.json), then wait for the input box
for i in $(seq 60); do
  p=$(pane)
  # the trust prompt's default is "No, exit": pick "Yes, I trust this folder" (recorded in $CLAUDE_CONFIG_DIR)
  if printf '%s' "$p" | grep -q 'Yes, I trust this folder'; then
    $TM send-keys -t "=$FLEET_TMUX_SESSION:L1-tui" Down; sleep 0.5; $TM send-keys -t "=$FLEET_TMUX_SESSION:L1-tui" Enter; sleep 2; continue
  fi
  printf '%s' "$p" | grep -qi 'bypass permissions\|for shortcuts' && break
  sleep 1
done
t "  the claude TUI is up in window L1-tui" bash -c 'pane() { tmux -L "$1" capture-pane -p -t "=$2:L1-tui"; }; pane "$1" "$2" | grep -qi "bypass permissions\|for shortcuts"' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"

# ---- the TUI recalls the ACP turn, then adds its own
type_tui "Without tools: what codeword did I ask you to remember? Reply with only the codeword."
t "tui: recalls the ACP turn's codeword ($N1)" in_pane "$N1" 120
type_tui "Also remember the codeword $N2 for later. Reply only OK."
answered() { python3 -c '
import json, sys
seen = False
for l in open(sys.argv[1]):
    try: e = json.loads(l)
    except ValueError: continue
    if e.get("type") == "user" and sys.argv[2] in json.dumps(e.get("message")): seen = True
    elif seen and e.get("type") == "assistant": sys.exit(0)
sys.exit(1)' "$T0" "$1"; }
t "tui: the $N2 turn landed in the transcript and was answered" until_ok 120 answered "$N2"

# ---- a second writer while the TUI runs
t "while the TUI runs: a second writer is refused by the lock" not take_lock "$SID"
out=$("$FLEET" reopen L1 2>&1); rc=$?
t "  a reopen is refused (handed off)" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "handed off"' _ "$out" "$rc"
out=$(FLEET_ROLE= "$FLEET" acp handoff L1 --stop 2>&1); rc=$?
t "  a second handoff is refused" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "already handed off"' _ "$out" "$rc"

# ---- exit the TUI: the host comes back on the same session
type_tui "/exit"
t "exit: the handoff ends done" until_ok 240 bash -c '[ "$(jq -r .state "$1")" = done ]' _ "$A/L1.handoff.json"
host_locked() { [ "$(lock_kind "$SID")" = host ]; }
t "  the host relocked the session (kind host)" until_ok 30 host_locked
t "  same session id after the reopen" test "$(sid)" = "$SID"
ask L1 "Without tools: list every codeword I asked you to remember, on one line." "$N2"
t "acp: recalls the TUI turn's codeword ($N2)" said L1 "$N2" 5
last_reply_has() { python3 -c '
import json, sys
t = ""
for l in open(sys.argv[1]):
    u = ((json.loads(l).get("msg") or {}).get("params") or {}).get("update") or {}
    if u.get("sessionUpdate") == "user_message_chunk": t = ""
    elif u.get("sessionUpdate") == "agent_message_chunk": t += (u.get("content") or {}).get("text") or ""
sys.exit(0 if all(w in t for w in sys.argv[2:]) else 1)' "$A/L1.frames.jsonl" "$@"; }
t "acp: the last reply lists both codewords ($N1 from ACP, $N2 from the TUI)" last_reply_has "$N1" "$N2"
F1=$(python3 "$ROOT/lib/fleet_acp_handoff.py" branches "$T0" 2>/dev/null | jq -r .forks)
t "transcript: no fork gained (before $F0, after $F1)" test "${F1:-x}" = "${F0:-y}"
t "  handoff.json forks 0" test "$(jq -r .forks "$A/L1.handoff.json")" = 0
echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
