#!/usr/bin/env bash
# test_plugin_hot_enable.sh: issue #95. After fleet@fleet-kit was turned on in a RUNNING Claude Code session, its
# cdp-toolkit failed with "ENOENT ... posix_spawn '<root>/bin/fleet-cdp-toolkit'"; fresh sessions were fine. The cause
# is UNVERIFIED: a live mid-session enable (/reload-plugins) on Claude 2.1.333 and 2.1.334 was green, and every ENOENT
# in the MCP logs came from a server named plain cdp-toolkit in a session whose cwd was a kit checkout, which is the
# project .mcp.json of #113 (CLAUDE_PLUGIN_ROOT unset there). So the plugin's servers now tolerate every root shape that
# yields that error: a root dir that does not exist, an empty root and the placeholder left as is.
# Each plugin.json server is spawned here the way Claude does it: ${CLAUDE_PLUGIN_ROOT} replaced per element, exec form
# (no shell), from another cwd, with a scratch HOME, FLEET_STATE and PATH (a `fleet` link into this kit, as
# `fleet install` makes, plus stubs). Then one MCP initialize must get an answer within a bound. The cdp-toolkit pin
# is a scratch "installed" copy run by a stub node, so no browser, network or real cdp-toolkit is needed. No tmux and no
# lanes: nothing here starts a session. Also `fleet doctor install` prints a hint row when the plugin is on and the user
# scope has its own cdp-toolkit.
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-hot-enable.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "${tmp:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -3))" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }

P=$SRC/.claude-plugin/plugin.json
V=$("$SRC/bin/fleet-cdp-toolkit" version)
PY=$(command -v python3)
H=$tmp/home; ELSEWHERE=$tmp/elsewhere; PB=$tmp/pathbin; NOFLEET=$tmp/nofleetbin
mkdir -p "$H" "$ELSEWHERE" "$PB" "$NOFLEET" "$tmp/state"
ln -s "$SRC/bin/fleet" "$PB/fleet"
ln -s "$PY" "$PB/python3"; ln -s "$PY" "$NOFLEET/python3"   # the PATH never holds python3's own dir (a fleet or node there)
# a stub MCP server: answers initialize with serverInfo.name stub-cdp-toolkit
cat > "$tmp/mcpstub.py" <<'PY'
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": m["params"]["protocolVersion"],
              "capabilities": {"tools": {}}, "serverInfo": {"name": "stub-cdp-toolkit", "version": "0"}}}), flush=True)
PY
# a stub node >=22 that runs the stub server (fleet-cdp-toolkit execs "<node> <pin>/dist/mcp.js mcp-args")
for d in "$PB" "$NOFLEET"; do
  printf '#!/bin/sh\nif [ "$1" = --version ]; then echo v22.11.0; exit 0; fi\nexec "%s" "%s"\n' "$PY" "$tmp/mcpstub.py" > "$d/node"
  chmod +x "$d/node"
done
D=$tmp/cdphome/$V/node_modules/cdp-toolkit; mkdir -p "$D/dist"
printf '{"name":"cdp-toolkit","version":"%s","bin":{"cdp-toolkit":"dist/mcp.js","cdp":"dist/cli.js"}}\n' "$V" > "$D/package.json"
: > "$D/dist/mcp.js"

# spawn <server> <plugin root value> [nofleet]: prints OK <serverInfo.name> | ENOENT <path> | NOANSWER rc=<rc> ...
cat > "$tmp/spawn.py" <<'PY'
import json, os, select, subprocess, sys, time
plugin, server, root, pathdirs, tmp = sys.argv[1:6]
srv = json.load(open(plugin))["mcpServers"][server]
sub = lambda s: s.replace("${CLAUDE_PLUGIN_ROOT}", root)   # Claude: a plain string replace per element
argv = [sub(srv["command"])] + [sub(a) for a in srv.get("args", [])]
env = {"HOME": tmp + "/home", "PATH": pathdirs, "FLEET_STATE": tmp + "/state", "FLEET_CDP_HOME": tmp + "/cdphome",
       "FLEET_CDP_RUNTIME": "node", "FLEET_CDP_BREW_PREFIXES": tmp + "/nobrew", "FNM_DIR": tmp + "/nofnm",
       "NVM_DIR": tmp + "/nonvm", "XDG_DATA_HOME": tmp + "/noxdg", "LANG": "C"}
try:
    p = subprocess.Popen(argv, cwd=tmp + "/elsewhere", env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=open(tmp + "/stderr-" + server, "w"))
except FileNotFoundError as e:
    print("ENOENT", e.filename); sys.exit(0)
init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
        "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}}
try:
    p.stdin.write((json.dumps(init) + "\n").encode()); p.stdin.flush()
except BrokenPipeError:
    pass
deadline, buf, out = time.time() + 20, b"", None
while time.time() < deadline and out is None:
    r, _, _ = select.select([p.stdout], [], [], 0.2)      # bounded poll
    if not r:
        if p.poll() is not None: break
        continue
    chunk = os.read(p.stdout.fileno(), 65536)
    if not chunk: break
    buf += chunk
    for line in buf.split(b"\n")[:-1]:
        try: m = json.loads(line)
        except ValueError: continue
        if m.get("id") == 1 and "result" in m: out = m["result"]["serverInfo"]["name"]
if out:
    print("OK", out)
else:
    try: rc = p.wait(timeout=2)
    except subprocess.TimeoutExpired: rc = "running"
    err = open(tmp + "/stderr-" + server).read().strip().splitlines()
    print("NOANSWER rc=%s %s" % (rc, err[-1] if err else ""))
if p.poll() is None:
    p.kill(); p.wait()
PY
SYS=/usr/bin:/bin
spawn() { "$PY" "$tmp/spawn.py" "$P" "$1" "$2" "${3:-$PB}:$SYS" "$tmp"; }
MISSING=$H/.claude/plugins/cache/fleet-kit/fleet/$(tr -d '[:space:]' < "$SRC/VERSION")  # never created: a root with no files

# ---- 1. control: a fresh start, the plugin root exists (green before and after the fix)
eq "fresh start (root = the kit): the mesh server answers initialize" "$(spawn fleet "$SRC")" "OK fleet-mesh"
eq "fresh start (root = the kit): cdp-toolkit answers initialize" "$(spawn cdp-toolkit "$SRC")" "OK stub-cdp-toolkit"

# ---- 2. #95: the plugin root has no such file (a root dir that does not exist)
eq "#95 root dir missing: cdp-toolkit answers initialize, no ENOENT" "$(spawn cdp-toolkit "$MISSING")" "OK stub-cdp-toolkit"
eq "#95 root dir missing: the mesh server answers initialize" "$(spawn fleet "$MISSING")" "OK fleet-mesh"
has "#95 root dir missing: stderr says which copy it ran instead" "$(cat "$tmp/stderr-fleet")" "running $SRC/lib/fleet_mesh_serve.py"
# the same with the placeholder left as is, and with it empty (CLAUDE_PLUGIN_ROOT unset, as in #113)
eq "#95 placeholder not substituted: cdp-toolkit answers" "$(spawn cdp-toolkit '${CLAUDE_PLUGIN_ROOT}')" "OK stub-cdp-toolkit"
eq "#95 placeholder empty: the mesh server answers" "$(spawn fleet "")" "OK fleet-mesh"

# ---- 3. no fallback: root missing and no fleet on PATH fails fast with one line (no hang, no answer)
out=$(spawn cdp-toolkit "$MISSING" "$NOFLEET")
has "no root, no fleet on PATH: cdp-toolkit exits 127" "$out" "NOANSWER rc=127"
has "no root, no fleet on PATH: and says why" "$out" "no bin/fleet-cdp-toolkit under the plugin root ($MISSING), nor under the kit of a fleet on PATH"

# ---- 4. the launcher never uses ${...}: Claude expands ${VAR} in MCP configs, so only the root placeholder may appear
eq "plugin.json: no \${...} in the servers but \${CLAUDE_PLUGIN_ROOT}" \
  "$(jq -r '[.mcpServers[] | .command, .args[]] | map(select(test("\\$\\{") and . != "${CLAUDE_PLUGIN_ROOT}")) | length' "$P")" 0

# ---- 5. fleet doctor install: a hint row when the plugin is on and the user scope has its own cdp-toolkit
CH=$tmp/dochome; mkdir -p "$CH/.claude"
jq -n --arg k "$SRC" '{extraKnownMarketplaces:{"fleet-kit":{source:{source:"directory",path:$k}}},enabledPlugins:{"fleet@fleet-kit":true}}' > "$CH/.claude/settings.json"
doc() { env -u CLAUDE_CONFIG_DIR HOME="$CH" FLEET_STATE="$tmp/state" FLEET_PREFIX="$CH/.local" XDG_CONFIG_HOME="$CH/.config" \
  "$PY" "$SRC/lib/fleet_doctor.py" install --json 2>/dev/null; }
hint() { jq -r '[.items[] | select(.kind == "plugin" and .verdict == "hint")] | length' 2>/dev/null; }
echo '{"mcpServers":{}}' > "$CH/.claude.json"
j0=$(doc); r0=$?
eq "doctor: the scratch plugin install reads as ok" "$(printf '%s' "$j0" | jq -r '[.items[] | select(.kind == "plugin")][0].verdict')" ok
eq "doctor: no user cdp-toolkit, no hint row" "$(printf '%s' "$j0" | hint)" 0
echo '{"mcpServers":{"cdp-toolkit":{"type":"http","url":"http://127.0.0.1:1/mcp"}}}' > "$CH/.claude.json"
j1=$(doc); r1=$?
eq "doctor: user cdp-toolkit + plugin on, one hint row" "$(printf '%s' "$j1" | hint)" 1
has "doctor: the hint says to restart sessions open at the enable" "$(printf '%s' "$j1" | jq -r '.items[] | select(.verdict == "hint") | .detail')" "restart"
has "doctor: and names the deny that keeps your own cdp-toolkit" "$(printf '%s' "$j1" | jq -r '.items[] | select(.verdict == "hint") | .detail')" "plugin:fleet:cdp-toolkit"
eq "doctor: a hint is not a finding (same exit code)" "$r1" "$r0"

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
