#!/usr/bin/env bash
# Issue #298: fleet acp handoff, headed mode by handing an ACP lane's session to the CLI's native TUI and back, with
# the one-writer lock $FLEET_STATE/acp/<sid>.writer. Scratch state, a private tmux server, the stub ACP agent
# (test/stubs/acp-agent) and the stub TUI (test/stubs/acp-tui) on one session store. Proves the acceptance:
# a turn from the ACP host is recalled in the TUI and a turn typed in the TUI is recalled after the ACP reopen;
# handoff while the host is live is refused; one writer at a time (a second writer is refused by the lock both ways,
# and the claude transcript keeps one branch); codex TUIs get --no-daemon and the reopen rides out
# thread_active_writer; today's danger flags reach the TUI. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HO=$HERE/../lib/fleet_acp_handoff.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleethandoff.XXXXXX")
export FLEET_TMUX_SOCKET=fleethandoff-$$
export FLEET_TMUX_SESSION=hosess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/acp-tui
export FLEET_CODEX_BIN=$HERE/stubs/acp-tui
export FLEET_KIRO_BIN=$HERE/stubs/acp-tui
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_CLAUDE_JSON=$T/claude.json FLEET_CLAUDE_MANAGED_DIRS=$T/managed  # --tools reads these: never the host's own
export CODEX_HOME=$T/codex-home
export KIRO_HOME=$T/kiro-home
export FLEET_STOP_WAIT=1
export FLEET_ACP_STOP_WAIT=2
export FLEET_ACP_START_T=30
export STUB_ACP_STORE=$T/stub-store
export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
mkdir -p "$FLEET_STATE" "$STUB_ACP_STORE" "$CODEX_HOME" "$KIRO_HOME"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  [ -z "${T:-}" ] || printf 'exit\n' >> "$T/in.txt" 2>/dev/null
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
until_ok() { # secs cmd...: poll until cmd succeeds
  local n=$(( $1 * 10 )) i; shift
  for i in $(seq "$n"); do "$@" >/dev/null 2>&1 && return 0; sleep 0.1; done; return 1
}
agent_said() { # name text [n]: until the agent's reply text (agent_message_chunk, joined) holds text n times (15 s)
  local i; for i in $(seq 75); do
    python3 -c '
import json, sys
t = ""
for l in open(sys.argv[1]):
    u = ((json.loads(l).get("msg") or {}).get("params") or {}).get("update") or {}
    if u.get("sessionUpdate") == "agent_message_chunk":
        t += (u.get("content") or {}).get("text") or ""
sys.exit(0 if t.count(sys.argv[2]) >= int(sys.argv[3]) else 1)' "$A/$1.frames.jsonl" "$2" "${3:-1}" 2>/dev/null && return 0; sleep 0.2; done; return 1
}
host_alive() { FLEET_STATE=$FLEET_STATE python3 "$HERE/../lib/fleet_acp_host.py" alive "$1"; }
hstate() { jq -r ".$2 // empty" "$A/$1.handoff.json" 2>/dev/null; }
state_is() { [ "$(hstate "$1" state)" = "$2" ]; }
sid_of() { jq -r --arg n "$1" '.[$n].session_id // empty' "$FLEET_STATE/roster.json"; }
last_argv() { tail -1 "$STUB_ACP_STORE/tui.argv"; }
argv_has() { last_argv | jq -e --arg a "$1" 'index($a) != null'; }
take_lock() { # sid: exit 0 when this process could take the writer lock (nobody holds it)
  FLEET_STATE=$FLEET_STATE python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_acp_host as H; sys.exit(0 if H.take_writer(sys.argv[2], "test", "t") is not None else 1)' "$HERE/../lib" "$1"
}
not() { ! "$@"; }  # in this shell, so it can negate a function
lock_kind() { python3 "$HO" writer "$1" | jq -r 'if .held then .kind else "free" end'; }
printf '%s\n' 'remember N-1' > "$T/first.txt"

# ---- (1) the verb: usage, role guard, refusals before anything changes
out=$("$FLEET" acp handoff 2>&1); rc=$?
t "handoff with no NAME: usage, exit 2" bash -c '[ "$2" = 2 ] && printf "%s" "$1" | grep -q "usage: fleet acp handoff NAME"' _ "$out" "$rc"
out=$("$FLEET" acp handoff nosuch 2>&1); rc=$?
t "handoff of an unknown lane: refused" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "no lane named nosuch"' _ "$out" "$rc"
out=$("$FLEET" launch --no-proof --cli claude --dir "$T" --transport acp --tools base L1 prompt "$T/first.txt" 2>&1); rc=$?
t "launch claude ACP lane L1" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK L1 .*transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
SID=$(sid_of L1)
# issue #1135: L1 has a saved tool answer and an addition; the TUI and the reopened host must both keep them
host_off() { jq -c '[.. | .disallowedTools? // empty][0] | sort' "$A/L1.config.json"; }
tui_off() { last_argv | jq -c '[.[] | select(startswith("--disallowed-tools=")) | ltrimstr("--disallowed-tools=") | split(",")[]] | sort'; }
saved() { jq -c '.L1.tools | [.answer, .adds]' "$FLEET_STATE/roster.json"; }
OFF0=$(host_off)
t "L1: the host starts without what the answer leaves out" jq -en --argjson o "$OFF0" '($o | index("Agent")) != null and ($o | index("WebFetch")) != null'
python3 "$HERE/../lib/fleet_roster.py" merge L1 "$(jq -c '{tools: (.L1.tools + {adds: ["web"]})}' "$FLEET_STATE/roster.json")" >/dev/null
OFF1=$(jq -cn --argjson o "$OFF0" '$o - ["WebFetch", "WebSearch"]')
FULL=$("$FLEET" launch --dry-run --cli claude --dir "$T" L0 prompt "$T/first.txt" 2>&1 | grep -oE -- '--disallowed-tools=[^ ]*' | head -1 | tr -d "'\\\\" |
  jq -Rc 'ltrimstr("--disallowed-tools=") | split(",") | sort')
t "control: a lane with no answer leaves out something else" jq -en --argjson f "$FULL" --argjson o "$OFF1" '($f | length) > 0 and $f != $o and ($f | index("Agent")) == null' ||
  echo "a full start leaves out: ${FULL:-nothing read}, L1: $OFF0, with the addition: $OFF1" >&2
t "L1: the host turn remembered N-1" agent_said L1 "OK remembered"
t "L1: the host holds the writer lock (kind host)" bash -c '[ "$(python3 "$1" writer "$2" | jq -r "select(.held) | .kind")" = host ]' _ "$HO" "$SID"
out=$(FLEET_ROLE=worker "$FLEET" acp handoff L1 2>&1); rc=$?
t "a worker can't hand off a lane (ROUTE or the human only)" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "role worker can.t hand off L1"' _ "$out" "$rc"

# ---- (2) acceptance: handoff while the host is live is refused, and changes nothing
out=$("$FLEET" acp handoff L1 --no-proof 2>&1); rc=$?
t "handoff while the host is live: refused, exit 1" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "ACP host is live and holds the writer lock"' _ "$out" "$rc"
t "after the refusal the host still answers" host_alive L1
t "after the refusal no TUI ran" test ! -e "$STUB_ACP_STORE/tui.argv"
# the pane side alone, while the host holds the lock: the lock refuses the second writer
printf 'exit\n' > "$T/never.txt"
printf '%s\n' '{"state":"starting","sessionId":"'"$SID"'","cli":"claude"}' > "$A/L1.handoff.json"
out=$(STUB_TUI_INPUT=$T/never.txt python3 "$HO" run L1 --script /dev/null --no-reopen 2>&1); rc=$?
t "a TUI writer while the host holds the lock: refused by the lock" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "has another writer (host pid"' _ "$out" "$rc"
t "  its handoff state says refused" state_is L1 refused
t "  no TUI ran" test ! -e "$STUB_ACP_STORE/tui.argv"

# ---- (3) acceptance: an ACP turn is recalled in the TUI, a TUI turn is recalled after the ACP reopen
printf 'recall\nremember N-2\n' > "$T/in.txt"
# #1023: a made-up key in the caller's FLEET_* env reaches the TUI, but never a command line: a tmux wrapper logs argv
mkdir -p "$T/wrap"
REAL_TMUX=$(command -v tmux)
printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s/tmux.argv"\nexec "%s" "$@"\n' "$T" "$REAL_TMUX" > "$T/wrap/tmux"
chmod +x "$T/wrap/tmux"
CANARY=canary-key-$$-$RANDOM$RANDOM
out=$(PATH=$T/wrap:$PATH FLEET_FAKE_MODEL_KEY=$CANARY STUB_TUI_ENV_SHA=FLEET_FAKE_MODEL_KEY STUB_TUI_INPUT=$T/in.txt \
  "$FLEET" acp handoff L1 --stop --no-proof 2>&1); rc=$?
t "handoff --stop: OK, a TUI window holds the session" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK L1 handoff cli=claude session=$3 .*writer=tui"' _ "$out" "$rc" "$SID" || printf '%s\n' "$out" >&2
t "  the ACP host is down" bash -c '! FLEET_STATE=$1 python3 "$2" alive L1' _ "$FLEET_STATE" "$HERE/../lib/fleet_acp_host.py"
t "  the window runs in the fleet's tmux session" bash -c 'tmux -L "$1" list-windows -t =hosess -F "#{window_name}" | grep -qx L1-tui' _ "$FLEET_TMUX_SOCKET"
t "ACP turn -> TUI: the TUI recalls N-1" until_ok 10 grep -qx 'NONCE N-1' "$STUB_ACP_STORE/tui.out"
t "  the handoff went through the logging tmux" grep -q -- '-tui' "$T/tmux.argv"
t "  the caller's FLEET_* key reached the TUI (#1023)" bash -c '[ "$(tail -1 "$1")" = "$(python3 -c "import hashlib, sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())" "$2")" ]' _ "$STUB_ACP_STORE/tui.envsha" "$CANARY"
t "  but no tmux command line held it (#1023)" bash -c '! grep -qF -- "$2" "$1"' _ "$T/tmux.argv" "$CANARY"
t "  and the env file the window read is gone" bash -c '! ls "$1"/.handoff-env-* >/dev/null 2>&1' _ "$A"
t "  the TUI resumed the session (--resume SID)" bash -c 'tail -1 "$1" | jq -e --arg s "$2" "(index(\"--resume\") as \$i | .[\$i+1]) == \$s"' _ "$STUB_ACP_STORE/tui.argv" "$SID"
t "  claude keeps --dangerously-skip-permissions" argv_has --dangerously-skip-permissions
t "  the script exports CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1" grep -q 'CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1' "$A/L1.handoff.sh"
files_named() { for f in $(grep -oE -- '--(settings|append-system-prompt-file) [^ ]+' "$1" | awk '{print $2}'); do [ -f "$f" ] || return 1; done; grep -q -- '--append-system-prompt-file' "$1"; }
t "  every file the script names (--settings, the role prompt) exists" files_named "$A/L1.handoff.sh"
t "  the role flags come along (--disallowed-tools, --settings)" bash -c 'tail -1 "$1" | jq -e "any(.[]; startswith(\"--disallowed-tools=\")) and index(\"--settings\") != null"' _ "$STUB_ACP_STORE/tui.argv"
[ "$(tui_off)" = "$OFF1" ] || echo "the TUI: $(tui_off), expected: $OFF1" >&2
t "  so does the saved tool answer, its addition included (#1135)" test "$(tui_off)|$(saved)" = "$OFF1|[[\"base\"],[\"web\"]]"
# one writer: while the TUI runs, every other writer is refused
t "while the TUI runs: the lock is kind tui" bash -c '[ "$(python3 "$1" writer "$2" | jq -r "select(.held) | .kind")" = tui ]' _ "$HO" "$SID"
t "while the TUI runs: a second writer is refused by the lock" not take_lock "$SID"
out=$("$FLEET" acp handoff L1 --stop --no-proof 2>&1); rc=$?
t "while the TUI runs: a second handoff is refused" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "already handed off"' _ "$out" "$rc"
out=$("$FLEET" reopen L1 --no-proof 2>&1); rc=$?
t "while the TUI runs: fleet reopen is refused" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "handed off to its native TUI"' _ "$out" "$rc"
t "  and started no host" bash -c '! FLEET_STATE=$1 python3 "$2" alive L1' _ "$FLEET_STATE" "$HERE/../lib/fleet_acp_host.py"
# a host past every fleet check (a twin config that loads the same session) still refuses: the lock is the last word
jq --arg s "$SID" '.sessionId = $s' "$A/L1.config.json" > "$A/L1twin.config.json"
# #332: perl alarm, not GNU timeout: the macOS runner has no timeout binary, so the host never ran and left no log
FLEET_STATE=$FLEET_STATE perl -e 'alarm 30; exec @ARGV' python3 "$HERE/../lib/fleet_acp_host.py" serve L1twin >/dev/null 2>&1
t "while the TUI runs: a host loading the session is refused by the lock" grep -q "FAIL session $SID has another writer .*\"kind\": \"tui\"" "$A/L1twin.host.log" || tail -3 "$A/L1twin.host.log" >&2
t "  and never sent session/load" bash -c '! grep -q "session/load" "$1"' _ "$A/L1twin.frames.jsonl"
t "  and the TUI still holds the lock" bash -c '[ "$(python3 "$1" writer "$2" | jq -r "select(.held) | .kind")" = tui ]' _ "$HO" "$SID"
printf 'exit\n' >> "$T/in.txt"
t "TUI exit: the handoff ends done, the host reopened" until_ok 30 state_is L1 done
t "  the host answers again" host_alive L1
[ "$(host_off)" = "$OFF1" ] || echo "the reopened host: $(host_off), expected: $OFF1" >&2
t "  the reopened host keeps the tool answer and its addition (#1135)" test "$(host_off)|$(saved)" = "$OFF1|[[\"base\"],[\"web\"]]"
t "  the host holds the writer lock again (kind host)" bash -c '[ "$(python3 "$1" writer "$2" | jq -r "select(.held) | .kind")" = host ]' _ "$HO" "$SID"
t "  the TUI window is gone" until_ok 5 bash -c '! tmux -L "$1" list-windows -a -F "#{window_name}" 2>/dev/null | grep -qx L1-tui' _ "$FLEET_TMUX_SOCKET"
"$FLEET" acp L1 prompt recall >/dev/null 2>&1
t "TUI turn -> ACP: the reopened host recalls N-2" agent_said L1 "NONCE N-2"
t "  same session id after the round trip" bash -c '[ "$(jq -r ".L1.session_id" "$1")" = "$2" ]' _ "$FLEET_STATE/roster.json" "$SID"
TR=$(ls "$FLEET_CLAUDE_HOME"/projects/*/"$SID".jsonl 2>/dev/null | head -1)
t "claude transcript: one branch after the handoff (forks 0)" bash -c '[ -n "$1" ] && python3 "$2" branches "$1" && [ "$(jq -r .forks "$3")" = 0 ]' _ "$TR" "$HO" "$A/L1.handoff.json"

# ---- (4) the branch check: a linear transcript passes, a forked one (two writers) fails, compaction roots don't count
python3 - "$T/lin.jsonl" "$T/fork.jsonl" <<'PY'
import json, sys
def u(i, p, typ="user", txt="hi", **kw):
    m = {"role": typ, "content": txt if typ == "user" else [{"type": "text", "text": txt}]}
    return dict({"type": typ, "uuid": i, "parentUuid": p, "message": m}, **kw)
tool = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "r"}]}
lin = [u("p1", None), u("a1", "p1", "assistant"), dict(type="user", uuid="r1", parentUuid="a1", message=tool),
       u("a1b", "r1", "assistant"), u("p2", "a1b"), u("a2", "p2", "assistant"),
       dict(type="system", subtype="compact_boundary", uuid="cb", parentUuid=None, logicalParentUuid="a2"),
       u("s1", "cb", isCompactSummary=True), u("p3", "s1"), u("a3", "p3", "assistant")]
fork = lin[:6] + [u("p2b", "a1b", txt="second writer"), u("a2b", "p2b", "assistant")]
for path, ents in zip(sys.argv[1:], (lin, fork)):
    with open(path, "w") as f:
        f.writelines(json.dumps(e) + "\n" for e in ents)
PY
t "branches: a linear transcript with tool results and a compaction: 0 forks, exit 0" bash -c 'python3 "$1" branches "$2" | jq -e ".forks == 0"' _ "$HO" "$T/lin.jsonl"
out=$(python3 "$HO" branches "$T/fork.jsonl"); rc=$?
t "branches: two prompts after one turn (a second writer): 1 fork, exit 1" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | jq -e ".forks == 1"' _ "$out" "$rc"

# ---- (5) codex: --no-daemon, the danger flag, and the reopen retries thread_active_writer
out=$(STUB_ACP_NEW_MODE=agent-full-access "$FLEET" launch --no-proof --cli codex --dir "$T" --transport acp C1 prompt "$T/first.txt" 2>&1); rc=$?
t "launch codex ACP lane C1" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK C1 .*transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
CSID=$(sid_of C1)
t "C1: the host turn remembered N-1" agent_said C1 "OK remembered"
"$HERE/../bin/fleet-goal" new "$T/codex goal.json" --goal "Verify native handoff" >/dev/null
python3 "$HERE/../lib/fleet_roster.py" merge C1 "$(jq -nc --arg p "$T/codex goal.json" '{goalFile:$p}')" >/dev/null
echo 1 > "$STUB_ACP_STORE/$CSID.busy-loads"   # like codex for a while after a TUI quits: refuse the first load, whenever it comes (#410)
printf 'recall\nremember C-2\nexit\n' > "$T/cin.txt"
out=$(STUB_TUI_INPUT=$T/cin.txt "$FLEET" acp handoff C1 --stop --here --no-proof 2>&1); rc=$?
t "codex handoff --here: done, the host reopened" bash -c '[ "$2" = 0 ] && [ "$(jq -r .state "$3")" = done ]' _ "$out" "$rc" "$A/C1.handoff.json" || printf '%s\n' "$out" >&2
t "  the Codex TUI gets one --no-daemon flag and resumes the same session with its goal prompt" \
  jq -se --arg sid "$CSID" --arg p "$T/codex goal.json" \
  'last | ([.[] | select(. == "--no-daemon")] | length) == 1 and .[-3:-1] == ["resume", $sid]
   and (.[-1] | startswith("FLEET_GOAL_FILE names " + $p + "."))' "$STUB_ACP_STORE/tui.argv"
t "  codex keeps --dangerously-bypass-approvals-and-sandbox" argv_has --dangerously-bypass-approvals-and-sandbox
t "  the reopen met thread_active_writer" jq -e '.busyRefusals == 1' "$STUB_ACP_STORE/$CSID.json"
t "  and the same host retried through it" bash -c 'grep -q "session/load $3: the session has another writer, retrying" "$2" && jq -e ".loads == 1" "$1"' _ "$STUB_ACP_STORE/$CSID.json" "$A/C1.host.log" "$CSID"
t "  ACP turn -> codex TUI: N-1" grep -qx 'NONCE N-1' "$STUB_ACP_STORE/tui.out"
"$FLEET" acp C1 prompt recall >/dev/null 2>&1
t "  codex TUI turn -> ACP: C-2" agent_said C1 "NONCE C-2"

# ---- (6) kiro: --trust-all-tools in the TUI (only kiro-cli acp refuses it), --no-reopen leaves the host down
out=$(STUB_ACP_SID_PREFIX=sess_ "$FLEET" launch --no-proof --cli kiro --dir "$T" --transport acp K1 prompt "$T/first.txt" 2>&1); rc=$?
t "launch kiro ACP lane K1" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK K1 .*transport=acp"' _ "$out" "$rc" || printf '%s\n' "$out" >&2
KSID=$(sid_of K1)
t "K1: the host turn remembered N-1" agent_said K1 "OK remembered"
printf 'recall\nexit\n' > "$T/kin.txt"
out=$(STUB_TUI_INPUT=$T/kin.txt "$FLEET" acp handoff K1 --stop --here --no-reopen --no-proof 2>&1); rc=$?
t "kiro handoff --no-reopen: done" bash -c '[ "$2" = 0 ] && [ "$(jq -r .state "$3")" = done ]' _ "$out" "$rc" "$A/K1.handoff.json" || printf '%s\n' "$out" >&2
t "  the kiro TUI resumed with --resume-id SID" bash -c 'tail -1 "$1" | jq -e --arg s "$2" "(index(\"--resume-id\") as \$i | .[\$i+1]) == \$s"' _ "$STUB_ACP_STORE/tui.argv" "$KSID"
t "  kiro keeps --trust-all-tools and --trust-workspace" bash -c 'tail -1 "$1" | jq -e "index(\"--trust-all-tools\") != null and index(\"--trust-workspace\") != null"' _ "$STUB_ACP_STORE/tui.argv"
t "  --no-reopen: the host stays down" bash -c '! FLEET_STATE=$1 python3 "$2" alive K1' _ "$FLEET_STATE" "$HERE/../lib/fleet_acp_host.py"
t "  and the lock is free (the TUI's exit released it)" take_lock "$KSID"
out=$("$FLEET" reopen K1 --no-proof 2>&1); rc=$?
t "  a later fleet reopen brings the host back on the same session" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "session=$3"' _ "$out" "$rc" "$KSID"

# a child the TUI leaves behind keeps the inherited lock: the reopen waits a bounded time, then fails loud
printf 'exit\n' > "$T/kin2.txt"
out=$(STUB_TUI_LEAVE_CHILD=4 FLEET_ACP_HANDOFF_LOCK_WAIT=1 STUB_TUI_INPUT=$T/kin2.txt "$FLEET" acp handoff K1 --stop --here --no-proof 2>&1); rc=$?
t "a TUI child still holding the lock: the handoff fails, names the lock" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "a process it left behind still holds the writer lock"' _ "$out" "$rc"
t "  state failed, the host stays down" bash -c '[ "$(jq -r .state "$1")" = failed ] && ! FLEET_STATE=$2 python3 "$3" alive K1' _ "$A/K1.handoff.json" "$FLEET_STATE" "$HERE/../lib/fleet_acp_host.py"
t "  a host can't take the session meanwhile" not take_lock "$KSID"
t "  once the child is gone the lock frees" until_ok 10 take_lock "$KSID"
out=$("$FLEET" reopen K1 --no-proof 2>&1); rc=$?
t "  and fleet reopen brings the host back" bash -c '[ "$2" = 0 ] && FLEET_STATE=$3 python3 "$4" alive K1' _ "$out" "$rc" "$FLEET_STATE" "$HERE/../lib/fleet_acp_host.py"

# after a power cut the record of a handoff can name a pid that a later program has: it doesn't keep the lane down (#1053)
"$FLEET" stop K1 >/dev/null 2>&1
t "control: K1's host is down" not env FLEET_STATE="$FLEET_STATE" python3 "$HERE/../lib/fleet_acp_host.py" alive K1
sleep 300 & other=$!
start=$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_acp_host as h; print(h.proc_start(int(sys.argv[2])))' "$HERE/../lib" "$other")
left() { jq -n --argjson p "$other" --argjson s "$1" '{state:"tui",pid:$p,pidStart:$s,cli:"kiro"}' > "$A/K1.handoff.json"; }
for s in "$start" null; do
left "$s"
out=$("$FLEET" reopen K1 --no-proof 2>&1); rc=$?
t "control: the handoff's process still runs (recorded start: $s): reopen refused" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "handed off to its native TUI"' _ "$out" "$rc"
done
left $((start - 1))
out=$("$FLEET" reopen K1 --no-proof 2>&1); rc=$?
t "another program has the handoff's pid: the lane reopens" bash -c '[ "$2" = 0 ] && FLEET_STATE=$3 python3 "$4" alive K1' _ "$out" "$rc" "$FLEET_STATE" "$HERE/../lib/fleet_acp_host.py" || printf '%s\n' "$out" >&2
{ kill "$other"; wait "$other"; } 2>/dev/null

# ---- (7) a lane that is not ACP: refused (its pane already is the native TUI)
out=$("$FLEET" launch --no-proof --cli claude --dir "$T" P1 prompt "$T/first.txt" 2>&1)
out=$("$FLEET" acp handoff P1 2>&1); rc=$?
t "handoff of a tmux-transport lane: refused" bash -c '[ "$2" = 1 ] && printf "%s" "$1" | grep -q "not an ACP lane"' _ "$out" "$rc"

# ---- (8) live: a real CLI's handoff needs its ACP adapter and a scratch home; skipped unless ACP_LIVE=1
if [ "${ACP_LIVE:-}" != 1 ]; then
  echo "SKIP live handoff: the real claude round trip is test/test_acp_handoff_live.sh (ACP_LIVE=1); codex and kiro handoffs are stub-only"
fi

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
