#!/usr/bin/env bash
# Issue #297: headed mode, `fleet acp attach NAME`, the mirror client in a tmux window (lib/fleet_acp_attach.py).
# Scratch state, a private tmux server, the stub ACP agent (test/stubs/acp-agent). Proves the acceptance with real
# panes: a line typed in an attached pane (tmux send-keys) runs as a session/prompt, its reply shows in that pane and
# in the frame log (with the pane's label as "from"); two panes on one lane both see the stream, and their prompts
# queue and never interleave (each session/prompt is sent only after the previous one's answer). Also: the renderer on
# canned frames, refusals, /now, /cancel, /status, detaching keeps the lane, a stopped lane ends the mirror.
# The same client runs for every CLI; test_acp_attach_live.sh runs it on the real claude, kiro, codex and opencode
# (ACP_LIVE=1). Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
ATT=$HERE/../lib/fleet_acp_attach.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetatt.XXXXXX"); T=$(cd "$T" && pwd -P)
export FLEET_TMUX_SOCKET=fleetatt-$$
export FLEET_TMUX_SESSION=attsess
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
cleanup() { local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; [ -n "${ACP_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"; exit "$rc"; }
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
A=$FLEET_STATE/acp
tmx() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
pane_has() { # pane text [secs]: until the pane's screen (whole history) holds text
  local i; for i in $(seq $(( ${3:-15} * 5 ))); do
    tmx capture-pane -p -J -S - -t "$1" 2>/dev/null | grep -qF -- "$2" && return 0; sleep 0.2; done; return 1; }
type_in() { tmx send-keys -t "$1" -l -- "$2"; tmx send-keys -t "$1" Enter; }  # pane text: a human typing a line
prompt_from() { # name text from: a session/prompt frame carrying text, recorded as from
  python3 - "$A/$1.frames.jsonl" "$2" "$3" <<'EOF'
import json, sys
for l in open(sys.argv[1]):
    r = json.loads(l); m = r.get("msg") or {}
    if r.get("dir") == ">" and m.get("method") == "session/prompt" and r.get("from") == sys.argv[3] \
            and any(sys.argv[2] in (b.get("text") or "") for b in m["params"]["prompt"]):
        sys.exit(0)
sys.exit(1)
EOF
}
wait_ok() { local i; for i in $(seq $(( ${2:-15} * 5 ))); do eval "$1" && return 0; sleep 0.2; done; return 1; }

# ---- (1) the renderer on canned frames (no host)
out=$(python3 - "$ATT" <<'EOF'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("att", sys.argv[1]); att = importlib.util.module_from_spec(spec); spec.loader.exec_module(att)
r = att.Renderer(); o = ""
o += r.feed({"dir": ">", "from": "mirror:%9", "msg": {"id": 7, "method": "session/prompt", "params": {"prompt": [{"type": "text", "text": "hi"}]}}})
for c in ("Hel", "lo"):
    o += r.feed({"dir": "<", "msg": {"method": "session/update", "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": c}}}}})
o += r.feed({"dir": "<", "msg": {"method": "session/update", "params": {"update": {"sessionUpdate": "tool_call", "kind": "execute", "title": "ls"}}}})
o += r.feed({"dir": "<", "msg": {"id": 3, "method": "session/request_permission", "params": {"toolCall": {"title": "rm x"}}}})
o += r.feed({"dir": ">", "msg": {"id": 3, "result": {"outcome": {"outcome": "selected", "optionId": "a1"}}}})
o += r.feed({"dir": "<", "msg": {"id": 7, "result": {"stopReason": "end_turn"}}})
o += r.feed({"dir": "<", "msg": {"id": 99, "result": {}}})  # an answer to some other call: nothing
print(o, end="")
EOF
)
t "render: the prompt line names who typed it" bash -c 'printf "%s\n" "$1" | grep -qx "» \[mirror:%9\] hi"' _ "$out"
t "render: chunks stream onto one line" bash -c 'printf "%s\n" "$1" | grep -qx "Hello"' _ "$out"
t "render: tool call, permission asked and answered" bash -c 'printf "%s" "$1" | grep -q "· tool execute: ls" && printf "%s" "$1" | grep -q "permission asked: rm x" && printf "%s" "$1" | grep -q "permission answered: a1"' _ "$out"
t "render: the turn end with its stop reason, other answers silent" bash -c '[ "$(printf "%s\n" "$1" | tail -1)" = "· turn ended [mirror:%9]: end_turn" ]' _ "$out"

# ---- (2) refusals: no host, a tmux lane, usage
out=$("$FLEET" acp attach nolane 2>&1); rc=$?
t "attach with no host: refused, exit 1" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "no ACP host answers for nolane"' _ "$out" "$rc"
out=$("$FLEET" acp attach 2>&1); rc=$?
t "attach with no name: usage" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "usage: fleet acp attach NAME"' _ "$out" "$rc"
t "fleet acp NAME VERB still reaches the host ctl (no host: ok false)" bash -c '! "$1" acp nolane status 2>/dev/null | grep -q "\"ok\": true"' _ "$FLEET"

# ---- (3) a lane, then one attached pane: a typed line runs as a prompt; the reply shows in the pane and the log
printf '%s\n' 'remember N-297' > "$T/first.txt"
out=$("$FLEET" launch --no-proof --cli claude --dir "$T" --transport acp L prompt "$T/first.txt" 2>&1); rc=$?
t "launch --transport acp L" bash -c '[ "$2" = 0 ]' _ "$out" "$rc" || printf '%s\n' "$out" >&2
t "the launch prompt ran" wait_ok "grep -qF 'OK remembered' '$A/L.frames.jsonl'"
tmx has-session -t attsess 2>/dev/null || tmx new-session -d -s attsess -n keep
out=$("$FLEET" acp attach L 2>&1); rc=$?
t "fleet acp attach L: OK with a pane" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK L mirror pane=%"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
P1=$(printf '%s' "$out" | sed -n 's/.*pane=\(%[0-9]*\).*/\1/p')
t "the window is acp:L, detached (the active window did not change)" bash -c '[ "$(tmux -L "$1" display -p -t "$2" "#{window_name}")" = acp:L ] && [ "$(tmux -L "$1" display -p -t attsess: "#{window_name}")" = keep ]' _ "$FLEET_TMUX_SOCKET" "$P1"
t "pane 1: attached banner" pane_has "$P1" "attached to L as mirror:$P1"
t "pane 1: replays the history (the launch prompt and its reply)" pane_has "$P1" "OK remembered"
type_in "$P1" "reply PONG-ONE"
t "typed line -> session/prompt in the frame log, from mirror:$P1" wait_ok "prompt_from L 'reply PONG-ONE' 'mirror:$P1'"
t "its reply in the frame log" wait_ok "grep -F '\"dir\": \"<\"' '$A/L.frames.jsonl' | grep -qF PONG-ONE"
t "its reply in the pane, then the turn end" bash -c 'tmux -L "$1" capture-pane -p -J -S - -t "$2" | grep -qx "PONG-ONE"' _ "$FLEET_TMUX_SOCKET" "$P1" || pane_has "$P1" "PONG-ONE"
t "pane 1: turn ended end_turn" pane_has "$P1" "· turn ended [mirror:$P1]: end_turn"
type_in "$P1" "/status"
t "/status shows the host state" pane_has "$P1" '· status: {"state": "ready"'
type_in "$P1" "/bogus"
t "an unknown /command is refused, not sent" bash -c 'sleep 0.5; ! grep -qF "/bogus" "$1"' _ "$A/L.frames.jsonl"
type_in "$P1" "//literal slash"
t "// sends a literal leading slash" wait_ok "prompt_from L '/literal slash' 'mirror:$P1'"

# ---- (4) two panes: both see the stream; their prompts queue and never interleave
out=$("$FLEET" acp attach L --from second-pane 2>&1)
P2=$(printf '%s' "$out" | sed -n 's/.*pane=\(%[0-9]*\).*/\1/p')
t "a second pane attaches" pane_has "$P2" "attached to L as second-pane"
type_in "$P1" "sleep 3"
t "pane 1's long turn starts" wait_ok "prompt_from L 'sleep 3' 'mirror:$P1'"
type_in "$P2" "reply FROM-TWO"
type_in "$P1" "reply FROM-ONE-AGAIN"
t "pane 2 is told its prompt queued" pane_has "$P2" "· queued (1 in the queue)"
t "both later prompts ran" wait_ok "prompt_from L 'reply FROM-ONE-AGAIN' 'mirror:$P1'" 20
t "both panes saw every reply (SLEPT, FROM-TWO, FROM-ONE-AGAIN)" bash -c 'for p in "$2" "$3"; do s=$(tmux -L "$1" capture-pane -p -J -S - -t "$p"); for w in "SLEPT end_turn" FROM-TWO FROM-ONE-AGAIN; do printf "%s" "$s" | grep -qF "$w" || exit 1; done; done' _ "$FLEET_TMUX_SOCKET" "$P1" "$P2"
t "pane 1 sees pane 2's prompt labeled second-pane" pane_has "$P1" "» [second-pane] reply FROM-TWO"
interleave_check() { python3 - "$1" <<'EOF'
import json, sys
open_, bad, seq = None, 0, []
for l in open(sys.argv[1]):
    r = json.loads(l); m = r.get("msg") or {}
    if r.get("dir") == ">" and m.get("method") == "session/prompt":
        if open_ is not None:
            bad += 1  # a second prompt sent while one is still out: interleaved
        open_ = m["id"]; seq.append(m["params"]["prompt"][0]["text"])
    elif r.get("dir") == "<" and open_ is not None and m.get("id") == open_ and "method" not in m:
        open_ = None
print(bad, "|".join(seq[-3:]))
EOF
}
order=$(interleave_check "$A/L.frames.jsonl")
# control: the checker must catch a log where a second prompt went out before the first one's answer
printf '%s\n' '{"dir": ">", "msg": {"id": 1, "method": "session/prompt", "params": {"prompt": [{"text": "a"}]}}}' \
  '{"dir": ">", "msg": {"id": 2, "method": "session/prompt", "params": {"prompt": [{"text": "b"}]}}}' \
  '{"dir": "<", "msg": {"id": 1, "result": {"stopReason": "end_turn"}}}' > "$T/interleaved.jsonl"
t "control: the interleave checker flags an interleaved log" bash -c '[ "${1%% *}" = 1 ]' _ "$(interleave_check "$T/interleaved.jsonl")"
t "no session/prompt was sent while another was out (never interleave)" bash -c '[ "${1%% *}" = 0 ]' _ "$order"
t "queue order kept: sleep 3, then pane 2, then pane 1 again" bash -c '[ "${1#* }" = "sleep 3|reply FROM-TWO|reply FROM-ONE-AGAIN" ]' _ "$order" || echo "  order: $order" >&2

# ---- (5) /now and /cancel from a pane
type_in "$P2" "sleep 20"
t "pane 2's long turn starts" wait_ok "prompt_from L 'sleep 20' second-pane"
type_in "$P1" "/now reply JUMPED"
t "/now: the running turn ends cancelled" pane_has "$P1" "SLEPT cancelled" 10
t "/now: its prompt runs next" pane_has "$P2" "» [mirror:$P1] reply JUMPED" 10
type_in "$P1" "sleep 20"; wait_ok "prompt_from L 'sleep 20' 'mirror:$P1'" >/dev/null
type_in "$P2" "/cancel"
t "/cancel from pane 2 cancels pane 1's turn" pane_has "$P2" "· cancel: sent" 10
t "the cancelled turn ends in both panes" wait_ok "[ \$(tmx capture-pane -p -J -S - -t '$P1' | grep -c 'SLEPT cancelled') -ge 2 ]" 10

# ---- (6) detaching keeps the lane; a stopped lane ends the other mirror
type_in "$P2" "/quit"
t "/quit: pane 2 says detached" pane_has "$P2" "detached from L (the lane keeps running)"
t "the lane still answers after a mirror left" bash -c '"$1" acp L status | grep -q "\"state\": \"ready\""' _ "$FLEET"
"$FLEET" stop L >/dev/null 2>&1
t "stopping the lane ends pane 1's mirror with a note" pane_has "$P1" "host closed the stream" 10
t "the pane stays to show it (remain-on-exit, the mirror process exited)" wait_ok "[ \"\$(tmx display -p -t '$P1' '#{pane_dead}')\" = 1 ]" 5

# ---- (7) --here runs in this terminal (stdin a pipe): one prompt, then EOF detaches
"$FLEET" launch --no-proof --cli claude --dir "$T" --transport acp H prompt "$T/first.txt" >/dev/null 2>&1
wait_ok "grep -qF 'OK remembered' '$A/H.frames.jsonl'" >/dev/null
out=$( { echo "reply HERE-OK"; sleep 2; } | "$FLEET" acp attach H --here --from pipe 2>&1)
t "--here: the typed line ran and its reply printed" bash -c 'printf "%s" "$1" | grep -q "» \[pipe\] reply HERE-OK" && printf "%s\n" "$1" | grep -qx "HERE-OK"' _ "$out" || printf '%s\n' "$out" >&2
t "--here: EOF detaches, lane alive" bash -c 'printf "%s" "$1" | grep -q "detached from H" && "$2" acp H status | grep -q "\"ok\": true"' _ "$out" "$FLEET"
"$FLEET" stop H >/dev/null 2>&1

echo "== $FAILS failure(s)"
[ "$FAILS" = 0 ]
