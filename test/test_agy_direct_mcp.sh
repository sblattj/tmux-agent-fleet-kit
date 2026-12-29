#!/usr/bin/env bash
# test_agy_direct_mcp.sh: issue #666, agy lanes get their mcp.json servers (and the mesh, when the agy home has no
# fleet server) through a per-lane agent: $FLEET_STATE/launch/<lane>.agy-agent/.agents/agents/fleet-<role>-direct.md,
# passed as --add-dir <dir> --agent fleet-<role>-direct on tmux and ACP. Scratch HOME, state, agy home and tmux socket;
# the agy stub (test/stubs/agy). Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
unset CODEX_HOME
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
HERE=$(cd "$(dirname "$0")" && pwd -P)
SRC=$(cd "$HERE/.." && pwd -P)
F=$SRC/bin/fleet
D=$SRC/lib/fleet_mcp_direct.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetagymcp.XXXXXX"); T=$(cd "$T" && pwd -P)
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config
export FLEET_STATE=$T/state FLEET_DIR=$T FLEET_NO_DESKS=1
export FLEET_TMUX_SOCKET=fleetagymcp-$$ FLEET_TMUX_SESSION=agymcpsess
export FLEET_AGY_BIN=$HERE/stubs/agy FLEET_AGY_HOME=$T/home/.gemini
mkdir -p "$HOME/bin" "$FLEET_STATE" "$XDG_CONFIG_HOME/fleet" "$FLEET_AGY_HOME/config"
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
printf 'Do the thing.\n' > "$T/prompt.txt"
printf '#!/bin/sh\nexit 0\n' > "$HOME/bin/inj"; chmod +x "$HOME/bin/inj"
printf '#!/bin/sh\nexit 0\n' > "$HOME/bin/gws"; chmod +x "$HOME/bin/gws"
cat > "$XDG_CONFIG_HOME/fleet/mcp.json" <<EOF
{
  "servers": {
    "inj": {"command": "\${HOME}/bin/inj", "args": ["serve", "a b"], "env": {"INJ_TAG": "auth"}},
    "gws": {"command": "$HOME/bin/gws", "args": [], "tools": ["get_events"]}
  },
  "roles": {"auth": ["inj"], "worker": ["gws"], "*": []}
}
EOF
MESHCFG=$FLEET_AGY_HOME/config/mcp_config.json
mesh_on() { printf '{"mcpServers":{"fleet":{"command":"python3","args":["%s","serve"],"disabled":false}}}\n' "$SRC/lib/fleet_mesh.py" > "$MESHCFG"; }
dry() { "$F" launch --dry-run --dir "$T" "$@" 2>&1; }
agent_of() { printf '%s\n' "$1" | sed -n '/^## agy agent /,/^## /p' | sed '1d;$d'; }   # the dry run's lane agent text
servers_of() { # agent text -> the mcpServers list as JSON (each item is one JSON flow mapping)
  printf '%s\n' "$1" | sed -n '/^mcpServers:/,/^---/p' | sed -n 's/^  - //p' | jq -sc .
}

# ---- (1) the agy-agent builder: list form, env kept, mesh first, the name replaced, an old mcpServers key replaced
printf -- '---\nname: fleet-auth\ndescription: "x"\nmainAgent: true\ninheritMcp: true\nmcpServers:\n  - name: old\n    command: /bin/false\ntools: [read_file]\n---\n# Role\nbody line\n' > "$T/role.agy.md"
out=$(python3 "$D" agy-agent --name fleet-auth-direct --src "$T/role.agy.md" --role auth --mesh /kit/lib/fleet_mesh.py 2>&1)
eq "agy-agent: renamed in frontmatter" "$(printf '%s\n' "$out" | sed -n 2p)" "name: fleet-auth-direct"
eq "agy-agent: one name line" "$(printf '%s\n' "$out" | grep -c '^name:')" 1
eq "agy-agent: the old mcpServers list is gone" "$(printf '%s\n' "$out" | grep -c -e 'name: old' -e '"old"' -e '/bin/false')" 0
has "agy-agent: other frontmatter keys kept" "$out" "tools: [read_file]"
has "agy-agent: body kept" "$out" "body line"
s=$(servers_of "$out")
eq "agy-agent: mesh first, then the role's server" "$(printf '%s' "$s" | jq -c 'map(.name)')" '["fleet","inj"]'
eq "agy-agent: mesh command" "$(printf '%s' "$s" | jq -c '.[0] | [.command, .args]')" '["python3",["/kit/lib/fleet_mesh.py","serve"]]'
eq "agy-agent: ~ / \${HOME} expanded, args kept" "$(printf '%s' "$s" | jq -c '.[1] | [.command, .args]')" "[\"$HOME/bin/inj\",[\"serve\",\"a b\"]]"
eq "agy-agent: env as a map" "$(printf '%s' "$s" | jq -r '.[1].env.INJ_TAG')" auth
out=$(python3 "$D" agy-agent --name fleet-worker-direct --src "$T/role.agy.md" --role worker 2>&1)
s=$(servers_of "$out")
eq "agy-agent: a tools list goes through the allowlist proxy" "$(printf '%s' "$s" | jq -r '.[0].args[0] | split("/") | last')" fleet_mcp_filter.py
eq "agy-agent: no --mesh, no fleet server" "$(printf '%s' "$s" | jq -c 'map(.name)')" '["gws"]'
printf 'no frontmatter\n' > "$T/bad.md"
python3 "$D" agy-agent --name x --src "$T/bad.md" --role auth >/dev/null 2>&1; eq "agy-agent: a source with no frontmatter exits 2" "$?" 2
eq "render --cli agy: the frontmatter block" "$(python3 "$D" render --cli agy --role auth | head -1)" "mcpServers:"
eq "AGY_DIRECT predicate is on" "$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_mcp_direct as d; print(getattr(d, "AGY_DIRECT", False))' "$SRC/lib")" True

# ---- (2) tmux dry run, mesh installed, auth role: the lane agent carries inj, not the mesh; no "not attached" warning
mesh_on
out=$(dry --cli agy --role auth AUTHX prompt "$T/prompt.txt")
adir=$FLEET_STATE/launch/AUTHX.agy-agent
hasnt "agy auth: no 'not attached' warning" "$out" "are not attached on --cli agy"
hasnt "agy auth, mesh installed: no mesh warning" "$out" "no fleet server"
has "agy auth, no role install: the warning says the launch agent carries roles/auth.md" "$out" "warn: agy agent fleet-auth not installed ($FLEET_AGY_HOME/config/agents/fleet-auth.md); its launch agent carries roles/auth.md without the installed rules (run install/agy.sh)"
hasnt "agy auth, lane agent: no 'launching without role' claim" "$out" "launching without role"
has "agy auth: --agent fleet-auth-direct --add-dir <lane agent dir>" "$out" "--agent fleet-auth-direct --add-dir $adir"
has "agy auth: the dry run names the agent file" "$out" "## agy agent $adir/.agents/agents/fleet-auth-direct.md"
a=$(agent_of "$out")
eq "agy auth: lane agent lists only inj" "$(servers_of "$a" | jq -c 'map(.name)')" '["inj"]'
has "agy auth: lane agent is built from roles/auth (installed agent absent)" "$a" "$(sed -n 's/^description: //p' "$SRC/roles/auth.agy.md" | head -1)"
has "agy auth: lane agent body is roles/auth.md" "$a" "$(sed -n '1p' "$SRC/roles/auth.md")"
st=$(printf '%s\n' "$out" | sed -n '/^## settings /,/^}/p' | sed 1d)
eq "agy auth: settings trust the lane dir and the agent dir" "$(printf '%s' "$st" | jq -c --arg a "$adir" '.trustedWorkspaces | index($a) != null')" true
test ! -e "$adir" && pass "dry run writes no lane agent" || fail "dry run writes no lane agent"

# ---- (3) an installed role agent is the source; --no-mcp with the mesh installed keeps the plain role agent
mkdir -p "$FLEET_AGY_HOME/config/agents"
printf -- '---\nname: fleet-auth\ndescription: "installed copy"\nmainAgent: true\ninheritMcp: true\n---\nINSTALLED BODY\n' > "$FLEET_AGY_HOME/config/agents/fleet-auth.md"
out=$(dry --cli agy --role auth AUTHX prompt "$T/prompt.txt")
has "installed agent: the lane agent copies it" "$(agent_of "$out")" "INSTALLED BODY"
out=$(dry --cli agy --role auth --no-mcp AUTHX prompt "$T/prompt.txt")
has "--no-mcp, mesh installed: plain --agent fleet-auth" "$out" "--agent fleet-auth "
hasnt "--no-mcp, mesh installed: no lane agent" "$out" "-direct"
out=$(dry --cli agy --role auth --mcp-only gws AUTHX prompt "$T/prompt.txt")
eq "--mcp-only gws: the lane agent lists gws only" "$(servers_of "$(agent_of "$out")" | jq -c 'map(.name)')" '["gws"]'
out=$(dry --cli agy --role route R1 prompt "$T/prompt.txt")
hasnt "route (no servers), mesh installed: no lane agent" "$out" "-direct"

# ---- (4) no fleet server in the agy home: a warning, and the mesh rides in the lane agent first
rm -f "$MESHCFG"
out=$(dry --cli agy --role route R1 prompt "$T/prompt.txt")
has "no mesh: a plain warning naming the fix" "$out" "warn: agy has no fleet server in $MESHCFG; R1 gets the mesh from its launch agent (fix for every agy session: fleet install agy)"
eq "no mesh, route: the lane agent lists the mesh" "$(servers_of "$(agent_of "$out")" | jq -c 'map(.name)')" '["fleet"]'
eq "no mesh: the mesh is this kit's" "$(servers_of "$(agent_of "$out")" | jq -r '.[0].args[0]')" "$SRC/lib/fleet_mesh_serve.py"
printf '{"mcpServers":{"fleet":{"command":"python3","args":["x","serve"],"disabled":true}}}\n' > "$MESHCFG"
out=$(dry --cli agy --role route R1 prompt "$T/prompt.txt")
has "a disabled fleet server counts as missing" "$out" "no fleet server"

# ---- (5) ACP dry run: --add-dir and the lane agent in argv; no second copy of the servers in mcpServers
mesh_on
out=$(dry --cli agy --role auth --transport acp AUTHA prompt "$T/prompt.txt")
cfg=$(printf '%s\n' "$out" | sed -n '/^## acp config/{n;p;}')
eq "acp: argv ends --agent fleet-auth-direct --add-dir <dir>" "$(printf '%s' "$cfg" | jq -c '.argv[-4:]')" "[\"--agent\",\"fleet-auth-direct\",\"--add-dir\",\"$FLEET_STATE/launch/AUTHA.agy-agent\"]"
eq "acp: mcpServers holds no direct server (the agent has them)" "$(printf '%s' "$cfg" | jq -c '.mcpServers')" '[]'

# ---- (6) a real launch writes the lane agent (rebuilt each start) and agy gets the flags
"$F" launch --no-proof --cli agy --role auth --dir "$T" AUTHL prompt "$T/prompt.txt" >"$T/l.out" 2>&1
af=$FLEET_STATE/launch/AUTHL.agy-agent/.agents/agents/fleet-auth-direct.md
test -f "$af" && pass "launch: lane agent written under the launch dir" || fail "launch: lane agent written under the launch dir ($(head -3 "$T/l.out"))"
eq "launch: the written agent lists inj" "$(servers_of "$(cat "$af" 2>/dev/null)" | jq -c 'map(.name)')" '["inj"]'
eq "launch: launch record says inj attached" "$(jq -c .mcp.attached "$FLEET_STATE/launch/AUTHL.launch.json" 2>/dev/null)" '["inj"]'
test ! -e "$FLEET_AGY_HOME/config/agents/fleet-auth-direct.md" && pass "launch: nothing written to the agy home's agents" || fail "launch: nothing written to the agy home's agents"
eq "launch: the agy home's mcp_config.json is untouched" "$(jq -c '.mcpServers | keys' "$MESHCFG")" '["fleet"]'
sh=$FLEET_STATE/launch/AUTHL.sh
grep -q -- "--agent fleet-auth-direct --add-dir $FLEET_STATE/launch/AUTHL.agy-agent" "$sh" && pass "launch: window script runs agy with the lane agent" || fail "launch: window script runs agy with the lane agent"

# ---- (7) fleet doctor: agy-mesh is ok with the mesh, a hint (never a finding) without it
doc() { FLEET_CLIS=agy FLEET_CONFIG_DIR=$XDG_CONFIG_HOME/fleet "$F" doctor install --json 2>/dev/null | jq -c '[.items[] | select(.kind == "agy-mesh") | [.verdict, .finding, .fix]]'; }
eq "doctor: mesh installed -> agy-mesh ok" "$(doc)" '[["ok",false,null]]'
rm -f "$MESHCFG"
eq "doctor: no mesh -> agy-mesh hint with the fix" "$(doc)" '[["hint",false,"fleet install agy"]]'

printf '%s\n' "---"
if [ "$fails" = 0 ]; then echo "ALL PASS test_agy_direct_mcp"; else echo "$fails FAIL test_agy_direct_mcp"; exit 1; fi
