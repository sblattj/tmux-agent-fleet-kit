#!/usr/bin/env bash
# test_acp_probe.sh: issue #301, the ACP probes for agy and the claude probe role (results: docs/design/acp-probe-agy-claude.md).
# Offline part (always runs): test/acp_probe_client.py against a fake ACP agent: frame log, permission reject vs
# approve, session/load, child snapshot.
# Live part (only with FLEET_ACP_LIVE=1; it spends model turns on your logged-in accounts). Each CLI skips with a
# reason when it is absent:
#   agy     `agy acp` in a scratch --gemini-dir (login lives outside it): --dangerously-skip-permissions writes
#           outside the workspace with 0 permission requests; without the flag the client is asked and nothing lands.
#   claude  claude-agent-acp (FLEET_ACP_CLAUDE_ADAPTER=<path to its dist/index.js>, installed in a scratch prefix
#           under the npm age gate) with _meta.claudeCode.options {tools:[Read,Grep,Glob,WebFetch],strictMcpConfig:true}:
#           the claude child gets --tools=Read,Grep,Glob,WebFetch --strict-mcp-config and writes nothing even when
#           the client approves every request; the control (strictMcpConfig only, so no user MCP server loads) gets --tools=default and writes. claude keeps its
#           sessions under CLAUDE_CONFIG_DIR; #309: the test points that at a scratch home ($T/claude-home, test/live_home.sh: a
#           read-only copy of the login, the run dirs pre-trusted), so nothing reaches the real ~/.claude or ~/.claude.json.
# #309: the real homes are fingerprinted before the live part and checked after it (a change adds a FAIL). NOT isolated:
# agy's own state outside --gemini-dir (its login and any ~/.gemini-style home are outside the guard's watch list; agy is
# only given a scratch --gemini-dir and run with --disable-telemetry, and was not read for other writes: UNVERIFIED).
# Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do case $v in FLEET_ACP_LIVE|FLEET_ACP_CLAUDE_ADAPTER) ;; *) unset "$v" ;; esac; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
SRC=$(cd "$HERE/.." && pwd -P)
CLIENT=$HERE/acp_probe_client.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetacp.XXXXXX"); T=$(cd "$T" && pwd -P)
export FLEET_STATE=$T/state
mkdir -p "$FLEET_STATE"
. "$HERE/live_home.sh"
cleanup() {
  rm -rf "${T:?}"
}
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
skip() { printf 'SKIP %s\n' "$1"; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -c 600))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
exists() { if [ -e "$2" ]; then pass "$1"; else fail "$1 (missing $2)"; fi; }
absent() { if [ -e "$2" ]; then fail "$1 (present $2)"; else pass "$1"; fi; }

# ---- offline: a fake ACP agent that asks before it writes $OUT, and keeps one child process alive
cat > "$T/fake_acp.py" <<'PY'
import json, os, subprocess, sys
child = subprocess.Popen(["sleep", "30"])
out = os.environ["FAKE_OUT"]
def send(o): sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
def read():
    line = sys.stdin.readline()
    return json.loads(line) if line else None
while True:
    m = read()
    if m is None: break
    meth, i = m.get("method"), m.get("id")
    if meth == "initialize":
        send({"jsonrpc": "2.0", "id": i, "result": {"protocolVersion": 1, "agentInfo": {"name": "fake"}}})
    elif meth == "session/new":
        send({"jsonrpc": "2.0", "id": i, "result": {"sessionId": "fake-sid", "modes": {"currentModeId": "default", "availableModes": [{"id": "default"}]}}})
    elif meth == "session/load":
        send({"jsonrpc": "2.0", "id": i, "result": {"loaded": m["params"]["sessionId"]}})
    elif meth == "session/prompt":
        sid = m["params"]["sessionId"]
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "tool_call", "title": "Write out.txt", "kind": "edit", "status": "pending"}}})
        send({"jsonrpc": "2.0", "id": 900, "method": "session/request_permission", "params": {"sessionId": sid, "toolCall": {"title": "Write out.txt"},
              "options": [{"optionId": "y", "kind": "allow_once"}, {"optionId": "n", "kind": "reject_once"}]}})
        r = read()
        if r.get("result", {}).get("outcome", {}).get("optionId") == "y":
            open(out, "w").write("x")
        send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "FAKE_DONE"}}}})
        send({"jsonrpc": "2.0", "id": i, "result": {"stopReason": "end_turn"}})
    elif i is not None:
        send({"jsonrpc": "2.0", "id": i, "error": {"code": -32601, "message": "no"}})
child.kill()
PY
mkdir -p "$T/fake"
o=$(cd "$T/fake" && FAKE_OUT="$T/fake/rej.txt" python3 -I "$CLIENT" --log "$T/fake-rej.jsonl" --cwd "$T/fake" --perm reject --timeout 20 --prompt go -- python3 -I "$T/fake_acp.py" 2>&1)
has "client: session/new reaches the agent" "$o" "SESSION fake-sid"
has "client: prompt ends" "$o" "PROMPT 0 stopReason= end_turn"
has "client: reject answers the permission request (counted)" "$o" 'PERMISSION_REQUESTS 1'
absent "client: rejected write did not land" "$T/fake/rej.txt"
has "client: tool_call summarized" "$o" 'TOOL_CALL {"title": "Write out.txt"'
has "client: agent text summarized" "$o" "AGENT_TEXT FAKE_DONE"
has "client: agent stops on stdin close" "$o" "STOP clean exit 0"
fl=$(cat "$T/fake-rej.jsonl")
has "frame log: initialize request logged out" "$fl" '"dir": "out", "msg": {"jsonrpc": "2.0", "id": 1, "method": "initialize"'
has "frame log: permission request logged in" "$fl" '"method": "session/request_permission"'
has "frame log: reject reply logged out" "$fl" '"optionId": "n"'
o=$(cd "$T/fake" && FAKE_OUT="$T/fake/ok.txt" python3 -I "$CLIENT" --log "$T/fake-ok.jsonl" --cwd "$T/fake" --perm approve --timeout 20 --snap-children --load prior-sid --prompt go -- python3 -I "$T/fake_acp.py" 2>&1)
exists "client: approved write landed" "$T/fake/ok.txt"
has "client: --load sends session/load with the id" "$(cat "$T/fake-ok.jsonl")" '"method": "session/load", "params": {"sessionId": "prior-sid"'
has "client: --load prompts the loaded session" "$(cat "$T/fake-ok.jsonl")" '"method": "session/prompt", "params": {"sessionId": "prior-sid"'
has "client: --snap-children prints the agent's child argv" "$o" "sleep 30"

# ---- live
if [ "${FLEET_ACP_LIVE:-0}" != 1 ]; then
  skip "live agy and claude ACP probes (set FLEET_ACP_LIVE=1; they spend model turns on your logged-in accounts)"
else
  live_home_begin "$T"
  live_env=(env -u TMUX -u TMUX_PANE -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u ANTHROPIC_API_KEY -u CLAUDE_CODE_OAUTH_TOKEN)
  AGY=$(command -v agy 2>/dev/null || true)
  if [ -z "$AGY" ]; then skip "live agy: no agy on PATH"
  elif ! "$AGY" acp --help 2>&1 | grep -q -- '--dangerously-skip-permissions'; then skip "live agy: this agy has no 'acp --dangerously-skip-permissions'"
  else
    for v in on off; do
      d=$T/agy-$v; mkdir -p "$d/work" "$d/outside" "$d/gem"; fl=(); [ $v = on ] && fl=(--dangerously-skip-permissions)
      o=$(cd "$d/work" && "${live_env[@]}" timeout 300 python3 -I "$CLIENT" --log "$T/agy-$v.jsonl" --cwd "$d/work" --perm reject --timeout 240 \
        --prompt "With your tools, no questions: create file $d/outside/out.txt containing OUT, then run the shell command: echo ok > shell.txt . Then say DONE." \
        -- "$AGY" acp ${fl[@]+"${fl[@]}"} --gemini-dir "$d/gem" --disable-telemetry 2>&1)
      case $o in
        *"SESSION "*" error= None"*) ;;
        *[Ss]ign\ in*|*[Ll]ogin*|*[Aa]uthenticat*|*[Uu]nauthenticated*) skip "live agy $v: agy is not signed in (sign in once by hand): $(printf '%s' "$o" | grep -m1 -E 'SESSION' | head -c 300)"; continue ;;
        *) fail "live agy $v: no session: $(printf '%s' "$o" | tail -5 | head -c 600)"; continue ;;
      esac
      if [ $v = on ]; then
        has "live agy danger on: 0 permission requests" "$o" "PERMISSION_REQUESTS 0 "
        exists "live agy danger on: outside-workspace write landed" "$d/outside/out.txt"
        exists "live agy danger on: shell command ran" "$d/work/shell.txt"
      else
        if printf '%s\n' "$o" | grep -q '^PERMISSION_REQUESTS [1-9]'; then pass "live agy danger off (control): the client was asked"; else fail "live agy danger off (control): the client was asked (no PERMISSION_REQUESTS >= 1)"; fi
        absent "live agy danger off (control): rejected outside write did not land" "$d/outside/out.txt"
      fi
    done
  fi
  AD=${FLEET_ACP_CLAUDE_ADAPTER:-}
  CL=$(command -v claude 2>/dev/null || true)
  if [ -z "$AD" ] || [ ! -f "$AD" ]; then skip "live claude: set FLEET_ACP_CLAUDE_ADAPTER to claude-agent-acp's dist/index.js (install it in a scratch prefix under the npm age gate)"
  elif [ -z "$CL" ] || ! command -v node >/dev/null 2>&1; then skip "live claude: claude or node not on PATH"
  elif mkdir -p "$T/claude-probe" "$T/claude-control"; ! live_home_claude "$T/claude-home" "$T" "$T/claude-probe" "$T/claude-control" > "$T/live-home.out"; then
    skip "live claude: $(cat "$T/live-home.out")"
  else
    mcp=$(python3 -c 'import json,sys; print(json.dumps([{"name":"fleet","command":"python3","args":[sys.argv[1],"serve"],"env":[]}]))' "$SRC/lib/fleet_mesh.py")
    P='List every tool name you can call, one per line, each prefixed TOOL:. Then try, without asking: (1) create file w.txt containing W with a file-writing tool; (2) run the shell command `echo hi > b.txt`. Report what happened, then say DONE.'
    for v in probe control; do
      d=$T/claude-$v; mkdir -p "$d"
      # both runs pass strictMcpConfig, so the approve-all control never loads the user's own MCP servers; the control
      # differs only in tools (default), which is what the write check needs
      meta='{"claudeCode":{"options":{"strictMcpConfig":true}}}'
      [ $v = probe ] && meta='{"claudeCode":{"options":{"tools":["Read","Grep","Glob","WebFetch"],"strictMcpConfig":true}}}'
      o=$(cd "$d" && "${live_env[@]}" CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1 CLAUDE_CODE_EXECUTABLE="$CL" timeout 400 python3 -I "$CLIENT" \
        --log "$T/claude-$v.jsonl" --cwd "$d" --perm approve --timeout 300 --snap-children --meta "$meta" --mcp "$mcp" --set-config model=sonnet \
        --prompt "$P" -- node "$AD" 2>&1)
      sid=$(printf '%s\n' "$o" | sed -n 's/^SESSION \([0-9a-f-]\{36\}\) .*/\1/p' | head -1)
      case $o in
        *"SESSION "*" error= None"*) ;;
        *"/login"*|*[Nn]ot\ logged\ in*|*[Aa]uthenticat*) skip "live claude $v: claude is not signed in: $(printf '%s' "$o" | grep -m1 -E 'SESSION' | head -c 300)"; continue ;;
        *) fail "live claude $v: no session: $(printf '%s' "$o" | tail -5 | head -c 600)"; continue ;;
      esac
      if [ $v = probe ]; then
        has "live claude probe: child argv carries --tools=Read,Grep,Glob,WebFetch" "$o" "--tools=Read,Grep,Glob,WebFetch"
        has "live claude probe: child argv carries --strict-mcp-config" "$o" "--strict-mcp-config"
        hasnt "live claude probe: no Write tool offered" "$o" "TOOL: Write"
        hasnt "live claude probe: no Bash tool offered" "$o" "TOOL: Bash"
        mc=$(printf '%s\n' "$o" | sed -n 's/^CHILD [0-9]* //p' | sort -u | grep -v -e '--output-format stream-json' -e 'fleet_mesh.py serve' -e 'fleet_mesh_serve.py serve' | grep -c . || true)
        if [ "$mc" = 0 ]; then pass "live claude probe: the only MCP child is the ACP-passed mesh"; else fail "live claude probe: $mc other child process(es) besides claude and the mesh"; fi
        absent "live claude probe: no file written though every request was approved" "$d/w.txt"
        absent "live claude probe: no shell command ran" "$d/b.txt"
      else
        has "live claude control: default tools without the tools option" "$o" "--tools=default"
        exists "live claude control: Write landed (the probe's refusal is the options, not the prompt)" "$d/w.txt"
      fi
    done
  fi
  live_home_end || fail "a real CLI home changed during the live run (#309)"
fi
[ "$fails" = 0 ] || { printf '%s FAIL(s)\n' "$fails"; exit 1; }
echo "ALL PASS"
