#!/usr/bin/env bash
# test_probe_mcp_allowlist.sh: a probe lane gets read-only MCP servers through a per-server tools allowlist in
# mcp.json (lib/fleet_mcp_filter.py in front of the real server). A fake server shaped like a meeting-search server
# with a call_tool gateway, shaped like whosaid's: the probe can call whosaid_search, but not whosaid_draft_stage, directly
# or through whosaid_call_tool, and the server never sees either. Plus config fail-closed cases and the claude probe dry-run
# argv. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
HERE=$(cd "$(dirname "$0")" && pwd -P)
SRC=$(cd "$HERE/.." && pwd -P)
F=$SRC/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetpmcp.XXXXXX"); T=$(cd "$T" && pwd -P)
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config
export FLEET_STATE=$T/state FLEET_DIR=$T FLEET_NO_DESKS=1
export FLEET_TMUX_SOCKET=fleetpmcp-$$ FLEET_TMUX_SESSION=pmcpsess
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_OPENCODE_BIN=$HERE/stubs/opencode FLEET_KIRO_BIN=$HERE/stubs/kiro
export FLEET_CLAUDE_HOME=$T/claude-home
mkdir -p "$HOME/bin" "$FLEET_STATE" "$XDG_CONFIG_HOME/fleet"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -5))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
CFG=$XDG_CONFIG_HOME/fleet/mcp.json
CALLS=$T/calls.log

# fake server: every tools/call it receives is logged (call_tool logs itself and then the tool it runs)
cat > "$HOME/bin/fake-ws" <<'PY'
#!/usr/bin/env python3
import json, os, sys
TOOLS = ["whosaid_search", "whosaid_context", "whosaid_draft_stage", "whosaid_set_status", "whosaid_call_tool"]
log = os.environ["FAKE_CALLS"]
def run(name, args):
    with open(log, "a") as f: f.write(name + "\n")
    if name == "whosaid_call_tool":
        return run(args.get("name"), args.get("arguments") or {})
    return {"content": [{"type": "text", "text": "ran " + str(name)}]}
for line in sys.stdin:
    try: m = json.loads(line)
    except ValueError: continue
    i = m.get("id"); meth = m.get("method")
    if i is None: continue
    if meth == "initialize": r = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "ws", "version": "1"}}
    elif meth == "tools/list": r = {"tools": [{"name": t, "inputSchema": {"type": "object"}} for t in TOOLS]}
    elif meth == "tools/call": r = run(m["params"]["name"], m["params"].get("arguments") or {})
    elif meth == "resources/list": r = {"resources": [{"uri": "whosaid://guide", "name": "guide"}]}
    else: r = None
    out = {"jsonrpc": "2.0", "id": i, "result": r} if r is not None else {"jsonrpc": "2.0", "id": i, "error": {"code": -32601, "message": "no"}}
    sys.stdout.write(json.dumps(out) + "\n"); sys.stdout.flush()
PY
chmod +x "$HOME/bin/fake-ws"

cat > "$CFG" <<EOF
{
  "servers": {
    "ws": {"command": "~/bin/fake-ws", "args": [], "env": {"FAKE_CALLS": "$CALLS"},
           "tools": ["whosaid_search", "whosaid_context"]},
    "open": {"command": "~/bin/fake-ws", "args": [], "env": {"FAKE_CALLS": "$CALLS"}}
  },
  "roles": {"probe": ["ws"], "*": ["open"]}
}
EOF

# ---- (1) resolve: probe gets only roles.probe, wrapped in the allowlist proxy; "*" never reaches a probe
spec=$("$F" mcp resolve --role probe)
eq "probe resolves to ws only" "$(printf '%s' "$spec" | jq -c 'keys')" '["ws"]'
eq "probe ws runs the filter proxy" "$(printf '%s' "$spec" | jq -r '.ws.args[0]')" "$SRC/lib/fleet_mcp_filter.py"
eq "proxy allowlist is the config list" "$(printf '%s' "$spec" | jq -r '.ws.args[2]')" "whosaid_search,whosaid_context"
eq "proxy runs the real server after --" "$(printf '%s' "$spec" | jq -r '.ws.args[6]')" "$HOME/bin/fake-ws"
eq "worker keeps an unfiltered server as is" "$("$F" mcp resolve --role worker | jq -r '.open.command')" "$HOME/bin/fake-ws"

# ---- (2) drive the exact spec a probe lane gets over stdio
drive() { # spec-json -> one line per step
  python3 - "$1" <<'PY'
import json, os, subprocess, sys
s = json.loads(sys.argv[1])["ws"]
env = dict(os.environ); env.update(s.get("env", {}))
p = subprocess.Popen([s["command"]] + s["args"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True)
def rpc(i, method, params=None):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}) + "\n"); p.stdin.flush()
    while True:
        o = json.loads(p.stdout.readline())
        if o.get("id") == i: return o
rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
print("LIST " + ",".join(t["name"] for t in rpc(2, "tools/list")["result"]["tools"]))
def call(i, name, args=None):
    r = rpc(i, "tools/call", {"name": name, "arguments": args or {}})["result"]
    print("CALL %s err=%s %s" % (name if name != "whosaid_call_tool" else "whosaid_call_tool->" + args["name"], bool(r.get("isError")), r["content"][0]["text"]))
call(3, "whosaid_search", {"q": "x"})
call(4, "whosaid_draft_stage", {"id": "d1"})
call(5, "whosaid_call_tool", {"name": "whosaid_draft_stage", "arguments": {"id": "d1"}})
call(6, "whosaid_set_status", {"id": "AI-1"})
call(7, "whosaid_call_tool", {"name": "whosaid_search", "arguments": {}})
print("RES " + ",".join(r["uri"] for r in rpc(8, "resources/list")["result"]["resources"]))
p.stdin.close(); p.wait(timeout=10)
PY
}
: > "$CALLS"
out=$(drive "$spec")
has "tools/list shows only the allowlist" "$out" "LIST whosaid_search,whosaid_context"
hasnt "tools/list hides call_tool" "$(printf '%s' "$out" | grep '^LIST')" "whosaid_call_tool"
has "probe can call whosaid_search" "$out" "CALL whosaid_search err=False ran whosaid_search"
has "probe can't call whosaid_draft_stage" "$out" "CALL whosaid_draft_stage err=True fleet: tool whosaid_draft_stage is not allowed"
has "probe can't reach draft_stage through call_tool" "$out" "CALL whosaid_call_tool->whosaid_draft_stage err=True fleet: tool whosaid_call_tool is not allowed"
has "probe can't call whosaid_set_status" "$out" "CALL whosaid_set_status err=True"
has "call_tool is refused even for an allowed target" "$out" "CALL whosaid_call_tool->whosaid_search err=True"
has "resources pass through" "$out" "RES whosaid://guide"
eq "the server saw only the allowed call" "$(tr '\n' ' ' < "$CALLS")" "whosaid_search "

# control: without the proxy the same server runs draft_stage, directly and via call_tool (the test can see a hole)
: > "$CALLS"
out=$(drive "$("$F" mcp resolve --role worker --only open | jq -c '{ws: .open}')")
has "control: unfiltered server runs draft_stage" "$out" "CALL whosaid_draft_stage err=False"
has "control: unfiltered call_tool reaches draft_stage" "$out" "CALL whosaid_call_tool->whosaid_draft_stage err=False"

# ---- (3) fleet mcp check through the proxy
out=$("$F" mcp check --role probe --call 'ws:whosaid_search:{}'); r=$?
eq "check probe: exit 0" "$r" 0
has "check probe: 2 tools, the call ran" "$out" "OK ws tools=2 call=whosaid_search"
out=$("$F" mcp check --role probe --call 'ws:whosaid_draft_stage:{}')
has "check probe: draft_stage is not listed" "$out" "tool whosaid_draft_stage not listed"

# ---- (4) fail closed on config
cp "$CFG" "$T/good.json"
jq '.roles.probe = ["open"]' "$T/good.json" > "$CFG"
out=$("$F" mcp resolve --role probe 2>&1); r=$?
eq "probe server with no tools list: exit 2" "$r" 2
has "probe server with no tools list: says why" "$out" "no tools allowlist, so role probe can't have it"
out=$("$F" mcp resolve --role probe --only open 2>&1); r=$?
eq "--only can't sneak an unlisted server into a probe" "$r" 2
jq '.servers.ws.tools += ["whosaid_call_tool"]' "$T/good.json" > "$CFG"
out=$("$F" mcp resolve --role probe 2>&1); r=$?
eq "probe allowlist with call_tool: exit 2" "$r" 2
has "probe allowlist with call_tool: says gateway" "$out" "can't allow gateway tool whosaid_call_tool"
jq '.servers.ws.tools = []' "$T/good.json" > "$CFG"
out=$("$F" mcp resolve --role probe 2>&1); r=$?
has "empty tools list is a config error" "$out" "tools must be a non-empty list"
cp "$T/good.json" "$CFG"

# ---- (5) launcher dry-run argv for a claude probe
dry() { "$F" launch --dry-run --dir "$T" "$@" 2>&1; }
argafter() {
  python3 -c '
import shlex, sys
flag, text = sys.argv[1], sys.argv[2]
for line in text.splitlines():
    if flag not in line: continue
    try: w = shlex.split(line)
    except ValueError: continue
    if flag in w: print(w[w.index(flag) + 1]); break' "$1" "$2"
}
mcpcfg() { # dry-output -> the claude MCP config: inline after --mcp-config, or the "## mcp config <file>" section (#1024)
  local a; a=$(argafter --mcp-config "$1")
  case $a in '') ;; '{'*) printf '%s' "$a" ;; *) printf '%s\n' "$1" | awk -v p="## mcp config $a " 'f {print; exit} index($0, p) == 1 {f = 1}' ;; esac
}
PROBE_ID=$(FLEET_ROLE=decide "$SRC/bin/fleet-probe" start acme/widget --what "allowlist test" 2>/dev/null | awk '/^PROBE-REQUEST/{print $2}')
[ -n "$PROBE_ID" ] && pass "registered a probe ($PROBE_ID)" || fail "fleet probe start registered nothing"
printf 'Look.\n' > "$T/prompt.txt"
out=$(dry --cli claude --role probe "$PROBE_ID" prompt "$T/prompt.txt")
has "claude probe keeps --strict-mcp-config" "$out" "--strict-mcp-config"
has "claude probe keeps read-only built-ins" "$out" "--tools Read,Grep,Glob,WebFetch"
mj=$(mcpcfg "$out")
eq "claude probe --mcp-config: fleet, fleet-probe, ws" "$(printf '%s' "$mj" | jq -c '.mcpServers|keys')" '["fleet","fleet-probe","ws"]'
eq "claude probe ws goes through the proxy" "$(printf '%s' "$mj" | jq -r '.mcpServers.ws.args[0]')" "$SRC/lib/fleet_mcp_filter.py"
hasnt "claude probe never gets the * server" "$(printf '%s' "$mj" | jq -c '.mcpServers|keys')" "open"
jq '.roles.probe = ["open"]' "$T/good.json" > "$CFG"
out=$(dry --cli claude --role probe "$PROBE_ID" prompt "$T/prompt.txt"); r=$?
eq "claude probe with an unfiltered server fails the launch" "$r" 1
has "and says why" "$out" "no tools allowlist"
cp "$T/good.json" "$CFG"
out=$(dry --cli claude --role probe --no-mcp "$PROBE_ID" prompt "$T/prompt.txt")
eq "--no-mcp: probe back to fleet and fleet-probe" "$(mcpcfg "$out" | jq -c '.mcpServers|keys')" '["fleet","fleet-probe"]'

mkdir -p "$XDG_CONFIG_HOME/opencode" "$HOME/.kiro/agents"
printf '{"agent": {"fleet-probe": {}}}\n' > "$XDG_CONFIG_HOME/opencode/opencode.json"
printf '{}\n' > "$HOME/.kiro/agents/fleet-probe.json"
for c in opencode kiro; do
  out=$(dry --cli $c --role probe "$PROBE_ID" prompt "$T/prompt.txt"); r=$?
  eq "$c probe dry run exits 0" "$r" 0
  has "$c probe: warns that ws is not attached" "$out" "warn: direct MCP servers (ws) are not attached to a --cli $c probe"
  # #704: opencode carries the compact plugin in OPENCODE_CONFIG_CONTENT; no MCP server rides in it
  hasnt "$c probe: no MCP server in OPENCODE_CONFIG_CONTENT" "$(printf '%s\n' "$out" | grep OPENCODE_CONFIG_CONTENT)" '"mcp"'
  hasnt "$c probe: the filter proxy is nowhere in the launch" "$out" "fleet_mcp_filter.py"
done

printf '%s\n' "---"
if [ "$fails" = 0 ]; then echo "ALL PASS test_probe_mcp_allowlist"; else echo "$fails FAIL test_probe_mcp_allowlist"; exit 1; fi
