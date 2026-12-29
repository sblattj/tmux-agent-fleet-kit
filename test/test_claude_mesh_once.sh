#!/usr/bin/env bash
# test_claude_mesh_once.sh: issue #756, a Claude lane loads the fleet mesh MCP server once. Every non-probe Claude lane
# gets --plugin-dir (the plugin serves the mesh as plugin:fleet:fleet), so the launcher leaves its own fleet entry out
# unless a settings scope blocks the plugin's server; the probe keeps its own (--strict-mcp-config, no plugin).
# Dry runs only, with a tmux shim that records any call (the test asserts there were none), a scratch HOME, state and
# managed settings dir. Plus lib/fleet_claude_mesh.py and the `fleet doctor install` row for a double load.
# Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_OC_COMPACT_PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/stubs/opencode-compact-plugin"
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
SRC=$(cd "$HERE/.." && pwd -P)
F=$SRC/bin/fleet
M=$SRC/lib/fleet_claude_mesh.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetmesh1.XXXXXX"); T=$(cd "$T" && pwd -P)
trap 'rm -rf "${T:?}"' EXIT
unset CLAUDE_CONFIG_DIR
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config
export FLEET_STATE=$T/state FLEET_DIR=$T FLEET_NO_DESKS=1 FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_TMUX_SOCKET=fleetmesh1-$$ FLEET_TMUX_SESSION=mesh1sess
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"
export FLEET_CLAUDE_MANAGED_DIRS=$T/managed
mkdir -p "$HOME/.claude" "$FLEET_STATE" "$XDG_CONFIG_HOME/fleet" "$T/managed" "$T/shim" "$T/lane"
printf '#!/bin/sh\necho "$*" >> %s/tmux.calls\nexit 1\n' "$T" > "$T/shim/tmux"; chmod +x "$T/shim/tmux"
export PATH="$T/shim:$PATH"
printf 'Do the thing.\n' > "$T/prompt.txt"
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -3))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
argafter() { # flag dry-output -> the arg after flag on the launch command line, empty when absent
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
dry() { "$F" launch --dry-run --dir "$T/lane" "$@" 2>&1; }
servers() { local j; j=$(mcpcfg "$1"); [ -n "$j" ] && printf '%s' "$j" | jq -c '.mcpServers|keys_unsorted' || printf 'none'; }
US=$HOME/.claude/settings.json
entry() { python3 "$M" launcher-entry --dir "$T/lane" "$@"; }

# ---- (1) lib: when the plugin serves the mesh, and when the launcher keeps its own entry
eq "lib: no settings files -> plugin" "$(entry)" plugin
printf '{"enabledPlugins":{"fleet@fleet-kit":false}}\n' > "$US"
eq "lib: installed plugin disabled -> still plugin (--plugin-dir loads it anyway, #756 probe)" "$(entry)" plugin
printf '{"deniedMcpServers":[{"serverName":"plugin:fleet:fleet"}]}\n' > "$US"
has "lib: user deniedMcpServers names it -> keep" "$(entry)" "keep: $US: deniedMcpServers names plugin:fleet:fleet"
printf '{"deniedMcpServers":[{"serverName":"plugin:fleet:cdp-toolkit"}]}\n' > "$US"
eq "lib: a deny of another plugin server -> plugin" "$(entry)" plugin
printf '{"deniedMcpServers":[{"serverCommand":["sh","-c","x"]}]}\n' > "$US"
has "lib: a serverCommand deny -> keep (never guessed)" "$(entry)" "serverCommand"
printf '{"allowedMcpServers":[{"serverName":"github"}]}\n' > "$US"
has "lib: an allowlist without it -> keep" "$(entry)" "allowedMcpServers does not name"
printf '{"allowedMcpServers":[{"serverName":"plugin:fleet:fleet"}]}\n' > "$US"
eq "lib: an allowlist naming it -> plugin" "$(entry)" plugin
printf '{not json' > "$US"
has "lib: unreadable user settings -> keep" "$(entry)" "is unreadable"
rm -f "$US"
mkdir -p "$T/lane/.claude"; printf '{"deniedMcpServers":[{"serverName":"plugin:fleet:fleet"}]}\n' > "$T/lane/.claude/settings.local.json"
has "lib: project settings.local.json deny -> keep" "$(entry)" "settings.local.json: deniedMcpServers"
rm -f "$T/lane/.claude/settings.local.json"
printf '{"deniedMcpServers":[{"serverName":"plugin:fleet:fleet"}]}\n' > "$T/managed/managed-settings.json"
has "lib: managed settings deny -> keep" "$(entry)" "managed-settings.json: deniedMcpServers"
rm -f "$T/managed/managed-settings.json"
printf '{"deniedMcpServers":[{"serverName":"plugin:fleet:fleet"}]}\n' > "$T/extra.json"
has "lib: a --settings file deny -> keep" "$(entry --settings "$T/extra.json")" "extra.json: deniedMcpServers"

# ---- (2) tmux launches: one mesh
out=$(dry --cli claude W1 prompt "$T/prompt.txt")
eq "worker: no --mcp-config at all (the plugin serves the mesh)" "$(servers "$out")" none
has "worker: --plugin-dir is the kit" "$out" "--plugin-dir $SRC"
hasnt "worker: no fleet_mesh.py on the command line" "$(printf '%s\n' "$out" | grep -- '--plugin-dir')" "fleet_mesh"
for r in route decide auth outbox; do
  out=$(dry --cli claude --role "$r" "D$r" prompt "$T/prompt.txt")
  eq "desk role $r: no launcher fleet entry" "$(servers "$out")" none
done
cat > "$XDG_CONFIG_HOME/fleet/mcp.json" <<'EOF'
{"servers": {"inj": {"command": "/bin/cat", "args": []}}, "roles": {"worker": ["inj"], "*": []}}
EOF
out=$(dry --cli claude W2 prompt "$T/prompt.txt")
eq "worker with a direct server: --mcp-config keeps it, no fleet" "$(servers "$out")" '["inj"]'
printf '{"deniedMcpServers":[{"serverName":"plugin:fleet:fleet"}]}\n' > "$US"
out=$(dry --cli claude W3 prompt "$T/prompt.txt")
eq "plugin mesh denied: the launcher entry comes back, before the direct server" "$(servers "$out")" '["fleet","inj"]'
has "plugin mesh denied: a note names why" "$out" "keeps the launcher fleet MCP entry"
rm -f "$US" "$XDG_CONFIG_HOME/fleet/mcp.json"
mkdir -p "$FLEET_STATE/decide"
for p in P1 A3; do printf '{"id":"%s","lane":"%s","status":"queued","target":"ACME/widgets"}\n' "$p" "$p" >> "$FLEET_STATE/decide/probes.jsonl"; done
calls() { cat "$T/tmux.calls" 2>/dev/null; }
# each reads the lane's environment, for a hook limit in the lane's own Claude config folder (issue #1183)
eq "no tmux call from any launch above but reads of the environment" "$(calls | grep -cvE '^-uL [^ ]+ show-environment -g$')" 0
rm -f "$T/tmux.calls"
out=$(dry --cli claude --role probe P1 prompt "$T/prompt.txt")
eq "probe: unchanged, its own fleet and fleet-probe" "$(servers "$out")" '["fleet","fleet-probe"]'
has "probe: --strict-mcp-config" "$out" "--strict-mcp-config"
hasnt "probe: no plugin" "$out" "--plugin-dir"
hasnt "probe: has no role hook, so Claude is started without its pid (#1183)" "$out" FLEET_CLAUDE_PID
# it reads the lane's environment, for the home files it leaves out (issue #1130)
eq "probe: no tmux call but reads of the environment" "$(calls | grep -cvE '^-uL [^ ]+ show-environment -g$')" 0
rm -f "$T/tmux.calls"

# ---- (3) ACP: the host's mcpServers carry no fleet mesh next to plugin-dir
acpcfg() { printf '%s\n' "$1" | sed -n '/^## acp config/,$p' | sed '1d' | python3 -c 'import json,sys; d=json.JSONDecoder(); s=sys.stdin.read(); print(json.dumps(d.raw_decode(s.lstrip())[0]))'; }
cfg=$(acpcfg "$(dry --cli claude --transport acp A1 prompt "$T/prompt.txt")")
eq "acp worker: no fleet_mesh.py in mcpServers" "$(jq '[.mcpServers[] | tostring | select(test("fleet_mesh"))] | length' <<< "$cfg")" 0
eq "acp worker: plugin-dir in extraArgs" "$(jq -r '.meta.claudeCode.options.extraArgs["plugin-dir"]' <<< "$cfg")" "$SRC"
printf '{"deniedMcpServers":[{"serverName":"plugin:fleet:fleet"}]}\n' > "$US"
cfg=$(acpcfg "$(dry --cli claude --transport acp A2 prompt "$T/prompt.txt")")
eq "acp, plugin mesh denied: the host's fleet server comes back" "$(jq '[.mcpServers[] | tostring | select(test("fleet_mesh.py"))] | length' <<< "$cfg")" 1
rm -f "$US"
cfg=$(acpcfg "$(dry --cli claude --transport acp --role probe A3 prompt "$T/prompt.txt")")
eq "acp probe: unchanged, its own fleet mesh" "$(jq '[.mcpServers[] | tostring | select(test("fleet_mesh.py"))] | length' <<< "$cfg")" 1

eq "no tmux call from any launch since" "$(calls | wc -l | tr -d ' ')" 0

# ---- (4) doctor: launch records that load the mesh twice
mkdir -p "$FLEET_STATE/launch" "$FLEET_STATE/acp"
mj=$(jq -cn --arg m "$SRC/lib/fleet_mesh.py" '{mcpServers:{fleet:{command:"python3",args:[$m,"serve"]}}}')
printf 'exec claude --settings s.json --mcp-config %s --plugin-dir %s\n' "$(printf '%q' "$mj")" "$SRC" > "$FLEET_STATE/launch/old.sh"
printf 'exec claude --settings s.json --plugin-dir %s\n' "$SRC" > "$FLEET_STATE/launch/new.sh"
printf 'exec claude --tools Read --strict-mcp-config --mcp-config %s\n' "$(printf '%q' "$mj")" > "$FLEET_STATE/launch/prb.sh"
jq -n --arg m "$SRC/lib/fleet_mesh.py" --arg d "$SRC" '{cli:"claude", mcpServers:[{name:"fleet",command:"python3",args:[$m,"serve"]}], meta:{claudeCode:{options:{extraArgs:{"plugin-dir":$d}}}}}' > "$FLEET_STATE/acp/oldacp.config.json"
printf '%s\n' "$mj" > "$FLEET_STATE/launch/filed.mcp.json"  # #1024: the --mcp-config is a file path
printf 'exec claude --settings s.json --mcp-config %s --plugin-dir %s\n' "$(printf '%q' "$FLEET_STATE/launch/filed.mcp.json")" "$SRC" > "$FLEET_STATE/launch/filed.sh"
cp "$FLEET_STATE/launch/old.sh" "$FLEET_STATE/launch/nap.sh"   # a parked lane: its reopen rewrites the record
cp "$FLEET_STATE/launch/old.sh" "$FLEET_STATE/launch/gone.sh"  # no roster row (a forgotten lane): nothing to fix
rost=$FLEET_STATE/roster.json; [ -s "$rost" ] || echo '{}' > "$rost"
jq '. + {old:{cli:"claude",status:"live",role:"worker"}, oldacp:{cli:"claude",status:"live",role:"decide"},
         nap:{cli:"claude",status:"parked",role:"worker"}}' "$rost" > "$rost.tmp" && mv "$rost.tmp" "$rost"
eq "twice: the old tmux and ACP records, not the new or the probe" "$(python3 "$M" twice --state "$FLEET_STATE" | awk '{print $1}' | tr '\n' ' ')" "filed gone nap old oldacp "
dj=$(FLEET_CLIS=claude "$F" doctor install --json 2>/dev/null)
eq "doctor: one mesh-twice finding per live lane, none for the parked or forgotten record" "$(jq -c '[.items[] | select(.kind == "mesh" and .finding) | .name] | sort' <<< "$dj")" '["lane old","lane oldacp"]'
eq "doctor: a worker lane's fix parks and reopens it" "$(jq -r '.items[] | select(.kind == "mesh" and .name == "lane old") | .fix' <<< "$dj")" "fleet park old && fleet reopen old"
eq "doctor: a standing desk's fix is a desks restart" "$(jq -r '.items[] | select(.kind == "mesh" and .name == "lane oldacp") | .fix' <<< "$dj")" "fleet desks restart oldacp"
rm -f "$FLEET_STATE/launch/filed.sh" "$FLEET_STATE/launch/filed.mcp.json" "$FLEET_STATE/launch/old.sh" "$FLEET_STATE/launch/nap.sh" "$FLEET_STATE/launch/gone.sh" "$FLEET_STATE/acp/oldacp.config.json"
jq -n --arg m "$SRC/lib/fleet_mesh.py" '{mcpServers:{fleet:{command:"python3",args:[$m,"serve"]}}}' > "$HOME/.claude.json"
printf '{"enabledPlugins":{"fleet@fleet-kit":true}}\n' > "$US"
dj=$(FLEET_CLIS=claude "$F" doctor install --json 2>/dev/null)
eq "doctor: user-scope mesh next to the enabled plugin is a finding" "$(jq -r '[.items[] | select(.kind == "mcp" and .name == "fleet MCP entry")][0].finding' <<< "$dj")" true
printf '{"enabledPlugins":{"fleet@fleet-kit":true},"deniedMcpServers":[{"serverName":"plugin:fleet:fleet"}]}\n' > "$US"
dj=$(FLEET_CLIS=claude "$F" doctor install --json 2>/dev/null)
eq "doctor control: plugin mesh denied, the user-scope entry is the only one" "$(jq -r '[.items[] | select(.kind == "mcp" and .name == "fleet MCP entry")][0].finding' <<< "$dj")" false


[ "$fails" = 0 ] && echo "ALL PASS test_claude_mesh_once" || echo "$fails FAIL test_claude_mesh_once"
[ "$fails" = 0 ]
