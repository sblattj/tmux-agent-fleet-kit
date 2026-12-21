#!/usr/bin/env bash
# test_mcp_direct.sh: issue #87, direct per-role MCP servers from ${FLEET_CONFIG_DIR:-~/.config/fleet}/mcp.json.
# A fake stdio MCP server, scratch HOME/state, dry-run launches for claude, codex, opencode and kiro, a stub
# claude launch for the launch record, and `fleet mcp ls|check`. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"  # #704: no compact plugin refuses an opencode launch
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
HERE=$(cd "$(dirname "$0")" && pwd -P)
SRC=$(cd "$HERE/.." && pwd -P)
F=$SRC/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetmcp.XXXXXX"); T=$(cd "$T" && pwd -P)
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config
export FLEET_STATE=$T/state FLEET_DIR=$T FLEET_NO_DESKS=1
export FLEET_TMUX_SOCKET=fleetmcp-$$ FLEET_TMUX_SESSION=mcpsess
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_CLAUDE_HOME=$T/claude-home
mkdir -p "$HOME" "$FLEET_STATE" "$XDG_CONFIG_HOME/fleet"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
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
printf 'Do the thing.\n' > "$T/prompt.txt"
CFG=$XDG_CONFIG_HOME/fleet/mcp.json

# a fake stdio MCP server: initialize, tools/list (one tool, echo), tools/call echo; FAKE_TAG env is echoed back
mkdir -p "$HOME/bin"
cat > "$HOME/bin/fake-mcp" <<'PY'
#!/usr/bin/env python3
import json, os, sys
for line in sys.stdin:
    try: m = json.loads(line)
    except ValueError: continue
    i = m.get("id"); meth = m.get("method")
    if i is None: continue
    if meth == "initialize": r = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "1"}}
    elif meth == "tools/list": r = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
    elif meth == "tools/call": r = {"content": [{"type": "text", "text": "echo " + os.environ.get("FAKE_TAG", "") + " " + json.dumps(m["params"].get("arguments"))}]}
    else: r = None
    out = {"jsonrpc": "2.0", "id": i, "result": r} if r is not None else {"jsonrpc": "2.0", "id": i, "error": {"code": -32601, "message": "no"}}
    sys.stdout.write(json.dumps(out) + "\n"); sys.stdout.flush()
PY
chmod +x "$HOME/bin/fake-mcp"
printf '#!/bin/sh\nexit 3\n' > "$HOME/bin/dead-mcp"; chmod +x "$HOME/bin/dead-mcp"

# window-script argument after a flag, from a dry run (shell-unquoted)
argafter() { # flag dry-output -> the arg that follows flag on the launch command line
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
dry() { "$F" launch --dry-run --dir "$T" "$@" 2>&1; }

# ---- (1) no mcp.json: nothing attached, claude keeps only the mesh
out=$("$F" mcp ls)
has "no config: ls says missing" "$out" "missing: no direct MCP servers"
out=$(dry --cli claude W1 prompt "$T/prompt.txt")
eq "no config: claude gets no --mcp-config (the --plugin-dir plugin serves the mesh, #756)" "$(argafter --mcp-config "$out")" ""

# ---- (2) a config: role lists, ${HOME} and ~ expanded, env passed
cat > "$CFG" <<'EOF'
// comment lines are allowed
{
  "servers": {
    "inj": {"command": "${HOME}/bin/fake-mcp", "args": ["~/x"], "env": {"FAKE_TAG": "inj", "BASE": "${HOME}/b"}},
    "gws": {"command": "~/bin/fake-mcp", "args": [], "env": {"FAKE_TAG": "gws"}},
    "extra": {"command": "fake-mcp-on-path", "args": []},
    "dead": {"command": "${HOME}/bin/dead-mcp"}
  },
  "roles": {"auth": ["inj"], "worker": ["inj", "gws"], "*": []}
}
EOF
out=$("$F" mcp ls)
has "ls: auth row" "$out" "auth    inj"
has "ls: worker row" "$out" "worker  inj, gws"
has "ls: route falls back to * (none)" "$out" "route   -"
out=$(dry --cli claude W1 prompt "$T/prompt.txt")
mc=$(mcpcfg "$out")
eq "claude worker: --mcp-config is the lane's 0600 file (#1024)" "$(argafter --mcp-config "$out")" "$FLEET_STATE/launch/W1.mcp.json"
hasnt "claude worker: the dry run hides env values (#1024)" "$out" '"FAKE_TAG":"inj"'
eq "claude worker: inj + gws, in order, no launcher fleet entry (#756)" "$(printf '%s' "$mc" | jq -c '.mcpServers|keys_unsorted')" '["inj","gws"]'
eq "claude worker: \${HOME} expanded in command" "$(printf '%s' "$mc" | jq -r .mcpServers.inj.command)" "$HOME/bin/fake-mcp"
eq "claude worker: ~ expanded in args" "$(printf '%s' "$mc" | jq -r '.mcpServers.inj.args[0]')" "$HOME/x"
eq "claude worker: env key kept, value hidden in the dry run" "$(printf '%s' "$mc" | jq -r .mcpServers.inj.env.BASE)" "<hidden>"
eq "claude worker: env expanded (fleet mcp resolve)" "$("$F" mcp resolve --role worker | jq -r .inj.env.BASE)" "$HOME/b"
eq "claude worker: no fleet mesh in --mcp-config (#756)" "$(printf '%s' "$mc" | jq -r '.mcpServers.fleet // "none"')" "none"
has "claude worker: plugin dir still passed" "$out" "--plugin-dir"
out=$(dry --cli claude --role auth A1 prompt "$T/prompt.txt")
eq "claude auth: inj" "$(mcpcfg "$out" | jq -c '.mcpServers|keys_unsorted')" '["inj"]'
out=$(dry --cli claude --role route R1 prompt "$T/prompt.txt")
eq "claude route (*): no --mcp-config" "$(argafter --mcp-config "$out")" ""

# ---- (3) --mcp, --mcp-only, --no-mcp
out=$(PATH=$HOME/bin:$PATH; ln -sf "$HOME/bin/fake-mcp" "$HOME/bin/fake-mcp-on-path"; dry --cli claude --mcp extra W1 prompt "$T/prompt.txt")
eq "--mcp adds to the role list" "$(mcpcfg "$out" | jq -c '.mcpServers|keys_unsorted')" '["inj","gws","extra"]'
out=$(dry --cli claude --mcp-only gws W1 prompt "$T/prompt.txt")
eq "--mcp-only replaces the role list" "$(mcpcfg "$out" | jq -c '.mcpServers|keys_unsorted')" '["gws"]'
out=$(dry --cli claude --no-mcp W1 prompt "$T/prompt.txt")
eq "--no-mcp: no --mcp-config" "$(argafter --mcp-config "$out")" ""
out=$(dry --cli claude --mcp nosuch W1 prompt "$T/prompt.txt"); r=$?
has "--mcp unknown server: FAIL names it" "$out" "server nosuch is not defined"
out=$(dry --cli claude --mcp extra W1 prompt "$T/prompt.txt")
has "a bare command not on PATH: FAIL" "$out" "command not on PATH: fake-mcp-on-path"

# ---- (4) bad configs refuse the launch with a FAIL line
cp "$CFG" "$T/good.json"
jq '.roles.worker += ["ghost"]' "$T/good.json" > "$CFG" 2>/dev/null || printf '%s' "$(grep -v '^//' "$T/good.json" | jq '.roles.worker += ["ghost"]')" > "$CFG"
out=$(dry --cli claude W1 prompt "$T/prompt.txt")
has "roles naming an undefined server: FAIL" "$out" "roles.worker names server ghost"
grep -v '^//' "$T/good.json" | jq '.servers.inj.command = "${HOME}/bin/missing"' > "$CFG"
out=$(dry --cli claude W1 prompt "$T/prompt.txt")
has "a missing command: FAIL" "$out" "not an executable file"
grep -v '^//' "$T/good.json" | jq '.servers.fleet = {"command":"x"}' > "$CFG"
out=$(dry --cli claude W1 prompt "$T/prompt.txt")
has "the name fleet is reserved" "$out" "is the kit's own"
printf '{not json' > "$CFG"
out=$(dry --cli claude W1 prompt "$T/prompt.txt")
has "invalid JSON: FAIL" "$out" "not JSON"
cp "$T/good.json" "$CFG"

# ---- (5) codex: -c mcp_servers.<name>.* overrides that parse as TOML
out=$(dry --cli codex W1 prompt "$T/prompt.txt")
has "codex: command override" "$out" "mcp_servers.inj.command="
cline=$(printf '%s\n' "$out" | grep -F 'mcp_servers.inj.command' | head -1)
toml=$(python3 -c '
import shlex, sys
w = shlex.split(sys.argv[1])
print("\n".join(w[i + 1] for i, x in enumerate(w) if x == "-c" and w[i + 1].startswith("mcp_servers.")))' "$cline")
parsed=$(printf '%s\n' "$toml" | python3 -c '
import sys, json
try: import tomllib
except ImportError: print("SKIP"); sys.exit(0)
d = tomllib.loads(sys.stdin.read()); print(json.dumps(d["mcp_servers"], sort_keys=True))')
if [ "$parsed" = SKIP ]; then pass "codex: TOML parse (skipped: no tomllib)"; else
  # issue #1024: a server with env starts through the wrapper; its values are in the 0600 file, not in the overrides
  eq "codex: inj starts through the env wrapper" "$(printf '%s' "$parsed" | jq -r '.inj | .command + " " + (.args[:7] | join(" "))')" \
    "python3 $(cd "$HERE/.." && pwd -P)/lib/fleet_mcp_env.py --file $FLEET_STATE/launch/W1.mcp.json --server inj -- $HOME/bin/fake-mcp"
  eq "codex: inj env is empty in the overrides" "$(printf '%s' "$parsed" | jq -c .inj.env)" "{}"
  has "codex: the dry run names the file and hides its values" "$out" '"inj":{"env":{"FAKE_TAG":"<hidden>","BASE":"<hidden>"'
  eq "codex: gws (no args) ends at its command" "$(printf '%s' "$parsed" | jq -r '.gws.args[-1]')" "$HOME/bin/fake-mcp"
fi
out=$(PATH=$HOME/bin:$PATH dry --cli codex --mcp-only extra W1 prompt "$T/prompt.txt")
has "codex: a server without env is attached" "$out" "mcp_servers.extra.command="
hasnt "codex: a server without env needs no wrapper and no file" "$out" "mcp.json"
out=$(dry --cli codex --role route R1 prompt "$T/prompt.txt")
hasnt "codex route: no overrides" "$out" "mcp_servers."

# ---- (6) opencode: OPENCODE_CONFIG_CONTENT with local servers
out=$(dry --cli opencode W1 prompt "$T/prompt.txt")
line=$(printf '%s\n' "$out" | grep '^export OPENCODE_CONFIG_CONTENT=' | head -1)
occ=$(bash -c 'eval "$1"; printf "%s" "$OPENCODE_CONFIG_CONTENT"' _ "$line")
eq "opencode: inj is a local server" "$(printf '%s' "$occ" | jq -r .mcp.inj.type)" local
eq "opencode: command array" "$(printf '%s' "$occ" | jq -c .mcp.inj.command)" "[\"$HOME/bin/fake-mcp\",\"$HOME/x\"]"
eq "opencode: environment" "$(printf '%s' "$occ" | jq -r .mcp.gws.environment.FAKE_TAG)" gws
out=$(dry --cli opencode --role route R1 prompt "$T/prompt.txt")
line_r=$(printf '%s\n' "$out" | grep '^export OPENCODE_CONFIG_CONTENT=' | head -1)
occ_r=$(bash -c 'eval "$1"; printf "%s" "$OPENCODE_CONFIG_CONTENT"' _ "$line_r")
eq "opencode route: OPENCODE_CONFIG_CONTENT attaches only fleet (no direct servers)" "$(printf '%s' "$occ_r" | jq -c '.mcp | keys')" '["fleet"]'

# ---- (7) kiro: a warning, nothing attached
out=$(dry --cli kiro W1 prompt "$T/prompt.txt")
has "kiro: warns the servers are not attached" "$out" "are not attached on --cli kiro"

# ---- (8) a stub launch records the choice in launch/<name>.launch.json; reopen reapplies it
"$F" launch --no-proof --cli claude --dir "$T" --mcp-only gws L1 prompt "$T/prompt.txt" >/dev/null 2>&1
lj=$FLEET_STATE/launch/L1.launch.json
eq "launch record: mcp.only" "$(jq -r .mcp.only "$lj" 2>/dev/null)" gws
eq "launch record: mcp.attached" "$(jq -c .mcp.attached "$lj" 2>/dev/null)" '["gws"]'
grep -q -- '--mcp-only "$monly"' "$SRC/bin/fleet-lifecycle" && pass "fleet reopen passes the stored --mcp-only" || fail "fleet reopen passes the stored --mcp-only"
"$F" launch --no-proof --cli claude --dir "$T" W9 prompt "$T/prompt.txt" >/dev/null 2>&1
eq "launch record: role list attached" "$(jq -c .mcp.attached "$FLEET_STATE/launch/W9.launch.json" 2>/dev/null)" '["inj","gws"]'

# ---- (9) fleet mcp check: stdio initialize + tools/list + one call
out=$("$F" mcp check --role worker --call 'inj:echo:{"a":1}'); r=$?
eq "check worker: exit 0" "$r" 0
has "check: inj OK with the call" "$out" "OK inj tools=1 call=echo"
has "check: gws OK" "$out" "OK gws tools=1"
out=$("$F" mcp check dead --timeout 5); r=$?
eq "check dead server: exit 1" "$r" 1
has "check dead server: FAIL line" "$out" "FAIL dead"
out=$("$F" mcp check inj --call 'inj:nope:{}'); r=$?
has "check: a tool not listed is a FAIL" "$out" "tool nope not listed"
out=$("$F" mcp resolve --role probe)
eq "probe role resolves to nothing" "$out" "{}"
eq "mcp path honors XDG_CONFIG_HOME" "$("$F" mcp path)" "$CFG"
eq "mcp path honors FLEET_CONFIG_DIR" "$(FLEET_CONFIG_DIR=$T/x "$F" mcp path)" "$T/x/mcp.json"

# ---- (10) a worker lane can read it (fleet mcp is not lifecycle)
out=$(FLEET_ROLE=worker "$F" mcp ls 2>&1)
has "FLEET_ROLE=worker may run fleet mcp ls" "$out" "worker  inj, gws"

printf '%s\n' "---"
if [ "$fails" = 0 ]; then echo "ALL PASS test_mcp_direct"; else echo "$fails FAIL test_mcp_direct"; exit 1; fi
