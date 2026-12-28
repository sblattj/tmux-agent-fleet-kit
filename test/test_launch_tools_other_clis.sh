#!/usr/bin/env bash
# Lean tools, part 3 (#1135): a worker's tool answer on Codex and OpenCode, over tmux and ACP.
#  (1) Codex: the servers it really has, the options of each answer, the line, over ACP too  (2) [mcp_deny] with and
#  without an answer  (3) OpenCode: the rules at both levels, whatever the person's config allows  (4) skill names
#  (5) every block stays for every answer  (6) desks and unanswered lanes as before  (7) Kiro and agy  (8) the file's life.
# What the launch would run is read out of a dry run and worked out the way each CLI does it (test/lean_cli_eval.py).
# LAUNCH_TOOLS_TEST_KIT runs another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
for v in $(env | sed -n 's/^\(OPENCODE_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset SLASH_COMMAND_TOOL_CHAR_BUDGET CODEX_CONFIG CLAUDE_CONFIG_DIR TMUX TMUX_PANE
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "${LAUNCH_TOOLS_TEST_KIT:-$HERE/..}" && pwd -P)
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/lnchcli.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=lnchcli-$$ FLEET_TMUX_SESSION=lnchcli
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude-home FLEET_CLAUDE_MANAGED_DIRS=$T/managed
export FLEET_ROLES_FILE=$T/config/roles.toml FLEET_CLAUDE_JSON=$T/claude.json HOME=$T/home
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro XDG_CONFIG_HOME=$T/xdg FLEET_AGY_HOME=$T/agy OPENCODE_TEST_MANAGED_CONFIG_DIR=$T/oc-managed
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=0
for c in claude codex kiro opencode agy; do export "FLEET_$(printf '%s' "$c" | tr a-z A-Z)_BIN=$HERE/stubs/$c"; done
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$T/managed" "$CODEX_HOME" "$KIRO_HOME" \
  "$XDG_CONFIG_HOME/opencode" "$OPENCODE_TEST_MANAGED_CONFIG_DIR" "$HOME" "$W/.codex" "$W/.git"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

PY=
for c in $(type -aP python3) /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if [ -x "$c" ] && "$c" -c 'import tomllib' 2>/dev/null; then PY=$c; break; fi
done
[ -n "$PY" ] || { echo "SKIP: no Python with tomllib, which a Codex lane with an answer needs"; exit 0; }

ROLES=$FLEET_ROLES_FILE
FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

L=LTO$$  # lane names no other test file uses
P=$T/prompt.txt; echo 'Do the thing.' > "$P"
run() { OUT=$("$FLEET" launch --dry-run --dir "$W" "$@" 2>"$T/err"); RC=$?; ERR=$(cat "$T/err"); }
acp() { export FLEET_ACP_AGENT_CMD="python3 $HERE/stubs/acp-agent"; }  # any transport: tmux launches don't read it
acp
rec() { printf '%s\n' "$OUT" | sed -n 's/^## tools {/{/p'; }
outs() { rec | jq -r '.out | join(",")'; }
norm() { sed -E 's/[0-9a-f]{8}-[0-9a-f-]{27}/UUID/g; s/20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z/NOW/g; s/--port [0-9]+/--port N/g; s/"--port", *"[0-9]+"/"--port","N"/g'; }
same() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1"; diff <(tr ' ,' '\n\n' <<< "$2") <(tr ' ,' '\n\n' <<< "$3") | cut -c1-300 | head -20; FAILS=$((FAILS+1)); fi; }
deny() { printf '[mcp_deny]\nworker = [%s]\n' "$1" > "$ROLES"; }
: > "$ROLES"

# ---- (1) Codex
printf 'developer_instructions = "THE ROLE \xf0\x9f\x9a\x80 \\"text\\""\n[mcp_servers.fleet]\nenabled_tools = ["peer_send"]\n' > "$CODEX_HOME/fleet-worker.config.toml"
cat > "$CODEX_HOME/config.toml" <<'E'
[mcp_servers.fleet]
command = "python3"
[mcp_servers.docs]
command = "x"
[mcp_servers.web-docs]
url = "https://example.invalid/mcp"
[mcp_servers."a.b"]
command = "x"
[mcp_servers.asleep]
command = "x"
enabled = false
[plugins."on@shop"]
enabled = true
[plugins."gone@shop"]
enabled = false
E
for p in on gone; do
  mkdir -p "$CODEX_HOME/plugins/cache/shop/$p/1.0/.codex-plugin"
  printf '{"name":"%s"}' "$p" > "$CODEX_HOME/plugins/cache/shop/$p/1.0/.codex-plugin/plugin.json"
  printf '{"mcpServers":{"plug-%s":{"command":"x"}}}' "$p" > "$CODEX_HOME/plugins/cache/shop/$p/1.0/.mcp.json"
done
printf '[mcp_servers.proj]\ncommand = "x"\n' > "$W/.codex/config.toml"
echo '{"servers":{"dirsrv":{"command":"/bin/echo"},"rolesrv":{"command":"/bin/echo"}},"roles":{"worker":["rolesrv"]}}' > "$FLEET_CONFIG_DIR/mcp.json"
cx() { run --cli codex "$@"; CX=$(printf '%s' "$OUT" | "$PY" "$HERE/lean_cli_eval.py" codex "$CODEX_HOME" "$W" fleet-worker); }
q() { printf '%s' "$CX" | jq -r "$1"; }
on() { q '.on | sort | join(",")'; }
FLEETS='["peer_list","peer_send","peer_inbox","decision_open"]'
cx "$L" prompt "$P"
eq "control: without an answer every server is on" "a.b,docs,fleet,plug-on,proj,rolesrv,web-docs" "$(on)"
cx --tools base "$L" prompt "$P"
eq "codex base: launches" 0 "$RC"
eq "codex base: only the fleet's own server is on" fleet "$(on)"
eq "codex base: Codex takes the config" "" "$(q '.errors | join("; ")')"
eq "codex base: no subagents, no web, no account apps" "false disabled false" "$(q '"\(.config.agents.enabled) \(.config.web_search) \(.config.features.apps)"')"
eq "codex base: the fleet server keeps its short tool list" "$FLEETS" "$(q '.config.mcp_servers.fleet.enabled_tools | tojson')"
t "codex base: the role text is still there" has "$(q .config.developer_instructions)" 'THE ROLE 🚀 "text"'
t "codex base: and then the line" has "$(q .config.developer_instructions)" "Left out here and in your subagents: agents, web"
eq "codex base: the line is there once" 1 "$(q .config.developer_instructions | grep -c 'Left out here')"
for x in docs web-docs a.b plug-on proj rolesrv; do t "codex base: $x is named as out" has ",$(outs)," ",mcp:$x,"; done
for x in asleep plug-gone; do t "codex base: $x, which was off before, is not" hasnt ",$(outs)," ",mcp:$x,"; done
t "codex base: a browser this Codex lacks is not named" hasnt ",$(outs)," ",browser,"
cx --tools base,agents,mcp:docs,mcp:a.b "$L" prompt "$P"
eq "codex: the named servers are on" "a.b,docs,fleet" "$(on)"
eq "codex: agents brings the web" "null null" "$(q '"\(.config.agents.enabled) \(.config.web_search)"')"
cx --tools base,mcp:dirsrv "$L" prompt "$P"
eq "codex: a named server of mcp.json is attached, the role's own not" "dirsrv,fleet" "$(on)"
cx --tools all "$L" prompt "$P"
eq "codex all: everything" "a.b,docs,fleet,plug-on,proj,rolesrv,web-docs" "$(on)"
t "codex all: no line" hasnt "$OUT" "Left out"
for a in base base,web,mcp:docs all; do
  cx --transport acp --tools "$a" "$L" prompt "$P"; ACPCX=$CX
  eq "codex $a, ACP: launches" 0 "$RC"
  cx --tools "$a" "$L" prompt "$P"
  for k in '.on | sort' '.config.agents.enabled' .config.web_search '.config.features.apps' '.config.mcp_servers.fleet.enabled_tools'; do
    eq "codex $a: ACP gives the same ($k)" "$(q "$k | tojson")" "$(printf '%s' "$ACPCX" | jq -r "$k | tojson")"
  done
  eq "codex $a: ACP says the same line" "$(q '.config.developer_instructions // ""' | grep 'Left out')" "$(printf '%s' "$ACPCX" | jq -r '.config.developer_instructions // ""' | grep 'Left out')"
done
cx --transport acp --tools base --env 'CODEX_CONFIG={"web_search":"live","agents":{"enabled":true},"developer_instructions":"MINE","mcp_servers":{"docs":{"enabled":true},"envsrv":{"command":"x"},"fleet":{"enabled_tools":["everything"]}}}' "$L" prompt "$P"
eq "codex ACP: --env CODEX_CONFIG can't bring a tool back" "fleet disabled false" "$(on) $(q '"\(.config.web_search) \(.config.agents.enabled)"')"
eq "codex ACP: nor widen the fleet's own" "$FLEETS" "$(q '.config.mcp_servers.fleet.enabled_tools | tojson')"
t "codex ACP: its own text stays, with the line after it" has "$(q .config.developer_instructions | tr '\n' ' ')" "MINE  Left out here"
printf 'developer_instructions = "THE PROJECT"\n[mcp_servers.proj]\ncommand = "x"\n' > "$W/.codex/config.toml"
cx --tools base "$L" prompt "$P"
t "codex: a project's own text, which Codex would use, is the one that stays" has "$(q .config.developer_instructions)" "THE PROJECT"
printf '[mcp_servers.proj]\ncommand = "x"\n' > "$W/.codex/config.toml"
cp "$CODEX_HOME/config.toml" "$T/cx.toml"; echo 'broken = = ' >> "$CODEX_HOME/config.toml"
cx --tools base "$L" prompt "$P"; eq "codex: a config that can't be read refuses the answer" 1 "$RC"; t "and names the file" has "$ERR" config.toml
deny '"docs"'; cx "$L" prompt "$P"; eq "and a lane without an answer, when a server is denied" 1 "$RC"; : > "$ROLES"
cx --tools all "$L" prompt "$P"; eq "codex: but not all" 0 "$RC"
cp "$T/cx.toml" "$CODEX_HOME/config.toml"
# places Codex takes a server from that are easy to miss; the names are written out here, not read with the kit's reader
off_() { q "[$1] | map(tostring) | join(\" \")"; }
C=$CODEX_HOME/plugins/cache/shop
mkdir -p "$C/cl/1.0/.claude-plugin" "$C/cu/1.0/.cursor-plugin" "$C/left/1.0" "$T/top/.codex" "$T/top/sub/repo/.git"
echo '{"mcpServers":"./other.json"}' > "$C/cl/1.0/.claude-plugin/plugin.json"; echo '{"mcpServers":{"plug-cl":{"command":"x"}}}' > "$C/cl/1.0/other.json"
echo '{"mcpServers":{"plug-cu":{"url":"https://example.invalid"}}}' > "$C/cu/1.0/.cursor-plugin/plugin.json"
echo '{ broken' > "$C/left/1.0/.mcp.json"  # no entry in the config: Codex doesn't look at it
mkdir -p "$C/ap/1.0" "$C/two/1.0/.codex-plugin" "$C/two/1.0/.claude-plugin" "$C/old/0.9.0/.codex-plugin" "$C/old/0.10.0/.codex-plugin"
echo '{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json","name":"ap","version":"1.0.0","description":"d"}' > "$C/ap/1.0/plugin.json"
echo '{"$schema":"https://agent-plugins.org/schemas/1.0.0/mcp.schema.json","mcpServers":{"plug-ap":{"type":"stdio","command":"x"}}}' > "$C/ap/1.0/mcp.json"
echo '{"name":"two","mcpServers":{"plug-first":{"command":"x"}}}' > "$C/two/1.0/.codex-plugin/plugin.json"; echo '{ broken' > "$C/two/1.0/.claude-plugin/plugin.json"
echo '{"name":"old","mcpServers":{"plug-new":{"command":"x"}}}' > "$C/old/0.10.0/.codex-plugin/plugin.json"
mkdir -p "$C/flat/1.0.0+2/.codex-plugin" "$C/flat/1.0.0+02/.codex-plugin"; echo '{"name":"flat"}' | tee "$C/flat/1.0.0+2/.codex-plugin/plugin.json" > "$C/flat/1.0.0+02/.codex-plugin/plugin.json"
echo '{"mcpServers":null,"plug-flat":{"command":"x"}}' > "$C/flat/1.0.0+02/.mcp.json"
mkdir -p "$C/twin/1.0/.codex-plugin"; echo '{"name":"twin","mcpServers":{"plug-first":{"command":"x"}}}' > "$C/twin/1.0/.codex-plugin/plugin.json"
printf '[plugins."twin@shop"]\nenabled = true\n[plugins."twin@shop".mcp_servers.plug-first]\nenabled = false\n' >> "$CODEX_HOME/config.toml"
echo '{"name":"old","mcpServers":{"plug-gone":{"command":"x"}}}' > "$C/old/0.9.0/.codex-plugin/plugin.json"
for p in cl cu ap two old flat; do printf '[plugins."%s@shop"]\nenabled = true\n' "$p"; done >> "$CODEX_HOME/config.toml"
PL='.config.mcp_servers["plug-cl"].enabled, .config.mcp_servers["plug-cu"].enabled, .config.mcp_servers["plug-ap"].enabled'
EV=codex; cx() { run --cli codex "$@"; CX=$(printf '%s' "$OUT" | "$PY" "$HERE/lean_cli_eval.py" $EV "$T/empty" "$W" none); }  # the launch's own options only
cx --tools base "$L" prompt "$P"
eq "codex: servers named in a Claude, Cursor or Agent Plugins kind of plugin are off" "0 false false false" "$RC $(off_ "$PL")"
t "codex: and named" has ",$(outs)," ",mcp:plug-cl,"
eq "codex: a plugin's first manifest and its newest version count, the others don't" "plug-ap plug-cl plug-cu plug-first plug-flat plug-new" "$(outs | tr , '\n' | sed -n 's/^mcp:\(plug-\)/\1/p' | grep -v '^plug-on$' | sort | paste -sd' ' -)"
deny '"plug-cl", "plugin:cu:plug-cu", "plug-ap"'; cx "$L" prompt "$P"
eq "codex: denied, without an answer too, also as Claude spells a plugin's server" "0 false false false" "$RC $(off_ "$PL")"
: > "$ROLES"
W0=$W; W=$T/top/sub/repo; touch "$T/top/.top"; printf '[mcp_servers.upper]\ncommand = "x"\n' > "$T/top/.codex/config.toml"
cx --tools base "$L" prompt "$P"; t "codex: a folder above the checkout is not the project's" hasnt ",$(outs)," ,mcp:upper,
printf 'project_root_markers = [".top"]\n%s\n' "$(cat "$CODEX_HOME/config.toml")" > "$T/cfg"; mv "$T/cfg" "$CODEX_HOME/config.toml"
cx --tools base "$L" prompt "$P"; eq "codex: unless the person's own marker says so" false "$(q .config.mcp_servers.upper.enabled)"
W=$W0; rm -rf "${C:?}/cl" "${C:?}/cu" "${C:?}/left" "${C:?}/ap" "${C:?}/two" "${C:?}/old" "${C:?}/flat" "${C:?}/twin"; cp "$T/cx.toml" "$CODEX_HOME/config.toml"
cx() { run --cli codex "$@"; CX=$(printf '%s' "$OUT" | "$PY" "$HERE/lean_cli_eval.py" codex "$CODEX_HOME" "$W" fleet-worker); }
mkdir -p "$T/etc"; printf '[mcp_servers.docs]\nenabled = true\n' > "$T/etc/managed_config.toml"
eq "codex: a managed config that switches a denied server on refuses the start" "refused: Codex" "$("$PY" - "$KIT" "$T/etc" "$W" <<'E'
import os, sys
sys.path.insert(0, sys.argv[1] + "/lib")
import fleet_tools_other_clis as m
m.SYSTEM = sys.argv[2]
b = m.Codex(sys.argv[3], os.environ, "worker", {})
try:
    m.cut("codex", b, [], ["docs"], [], None, "")
    print("started")
except m.ToolsError as e:
    print("refused:", "Codex" if "managed Codex config" in str(e) else e)
E
)"
mkdir -p "$T/prefs"; eq "codex: what it brings back is known, from the managed preferences too" "web agents" "$("$PY" - "$KIT" "$T" "$W" <<'E'
import base64, os, plistlib, sys
sys.path.insert(0, sys.argv[1] + "/lib")
import fleet_tools_other_clis as m
m.SYSTEM, m.PREFERENCES = sys.argv[2] + "/etc", sys.argv[2] + "/prefs"
with open(m.PREFERENCES + "/com.openai.codex.plist", "wb") as f:
    plistlib.dump({"config_toml_base64": base64.b64encode(b'web_search = "live"\n[agents]\nenabled = true\n[features]\napps = false\n').decode()}, f)
print(*m.Codex(sys.argv[3], os.environ, "worker", {}).back({"web_search": "disabled", "agents": {"enabled": False}, "features": {"apps": False}}))
E
)"

# ---- (2) [mcp_deny], with and without an answer
OCF=$XDG_CONFIG_HOME/opencode/opencode.json
SRV='"mcp":{"docs":{"type":"local","command":["x"]},"docs_two":{"type":"remote","url":"https://example.invalid"},"cdp-toolkit":{"type":"local","command":["x"]}}'
AG='"agent":{"fleet-worker":{"mode":"primary","permission":{"bash":{"*":"allow","rm *":"deny"},"question":"deny"}},"helper":{"mode":"subagent","permission":{"webfetch":"allow","docs_*":"allow"}}}'
cfg() { printf '%s' "$1" > "$OCF"; }
cfg "{$SRV,$AG}"
oc() { run --cli opencode "$@"; OC=$(printf '%s' "$OUT" | "$PY" "$HERE/lean_cli_eval.py" opencode "$OCF" "$W"); }
o() { printf '%s' "$OC" | jq -r "$1"; }
deny '"docs"'
for a in "" base all base,mcp:web-docs; do for tr in tmux acp; do
  cx --transport "$tr" ${a:+--tools "$a"} "$L" prompt "$P"
  eq "codex $tr, answer '$a': a denied server is off and Codex takes the config" "0 false []" "$RC $(q '"\(.config.mcp_servers.docs.enabled) \(.errors | tojson)"')"
done; done
cx --transport acp --env 'CODEX_CONFIG={"mcp_servers":{"docs":{"enabled":true}}}' "$L" prompt "$P"
eq "codex: --env CODEX_CONFIG can't switch a denied one on, without an answer either" false "$(q .config.mcp_servers.docs.enabled)"
cx --tools base "$L" prompt "$P"; t "a denied server is not offered to the lane" hasnt ",$(outs)," ",mcp:docs,"
for a in "" base all base,mcp:docs_two; do for tr in tmux acp; do
  oc --transport "$tr" ${a:+--tools "$a"} "$L" prompt "$P"
  eq "opencode $tr, answer '$a': a denied server is off" "0 false" "$RC $(o .config.mcp.docs.enabled)"
done; done
oc --tools base,mcp:docs_two "$L" prompt "$P"; t "opencode: and a named one whose name begins the same stays" has "$(o '.allowed["fleet-worker"] | join(",")')" docs_two_ask
oc --env 'OPENCODE_CONFIG_CONTENT={"mcp":{"docs":{"type":"local","command":["x"],"enabled":true}}}' "$L" prompt "$P"
eq "opencode: --env can't switch it on" false "$(o .config.mcp.docs.enabled)"
echo '{"mcp":{"docs":{"type":"local","command":["x"],"enabled":true}}}' > "$OPENCODE_TEST_MANAGED_CONFIG_DIR/opencode.json"
run --cli opencode "$L" prompt "$P"; eq "opencode: a managed config that switches it on refuses the start" 1 "$RC"; t "and says why" has "$ERR" "mcp_deny"
rm "$OPENCODE_TEST_MANAGED_CONFIG_DIR/opencode.json"
for c in codex opencode; do
  : > "$ROLES"; run --cli $c "$L" prompt "$P"; a=$(norm <<< "$OUT"); deny '"other"'; run --cli $c "$L" prompt "$P"
  same "$c: a list that names none of the lane's servers changes nothing" "$a" "$(norm <<< "$OUT")"
  deny '"docs"'; run --cli $c --role route "$L" desk; b=$(norm <<< "$OUT"); : > "$ROLES"; run --cli $c --role route "$L" desk
  same "$c: a desk starts the same with a denied server" "$(norm <<< "$OUT")" "$b"
done
: > "$ROLES"

# ---- (3) OpenCode
allowed() { o ".allowed[\"$1\"] | sort | join(\",\")"; }
BASE=bash,edit,fleet_peer_send,read,skill
n=0
for user in '' '"permission":{"webfetch":"allow","docs_*":"allow"},' '"permission":"allow",' '"permission":{"web*":"allow","*":"allow","docs_ask":"allow"},'; do
  n=$((n+1)); cfg "{$user$SRV,$AG}"
  oc "$L" prompt "$P"; t "control, config $n: without an answer the web is on" has ",$(allowed fleet-worker)," ,webfetch,
  for tr in tmux acp; do
    oc --transport "$tr" --tools base "$L" prompt "$P"
    for who in fleet-worker helper general; do
      eq "opencode $tr base, config $n: $who has only the base and the fleet" "$BASE" "$(allowed $who)"
    done
  done
  for tr in tmux acp; do
    oc --transport "$tr" --tools base,web,mcp:docs_two "$L" prompt "$P"
    eq "opencode $tr, config $n: a server left out whose name begins a named one's is off, by its entry" "false null" "$(o '"\(.config.mcp.docs.enabled) \(.config.mcp.docs_two.enabled)"')"
    t "and is in the record" has ",$(rec | jq -r '.out | join(",")')," ",mcp:docs,"
    t "and in the line" has "$(printf '%s\n' "$OUT" | grep '^Left out here' | tr -c 'A-Za-z0-9_\n' ' ') " " docs "
  done
  oc --tools base,web,mcp:docs_two "$L" prompt "$P"
  eq "opencode, config $n: what is named is there" "bash,codesearch,docs_two_ask,edit,fleet_peer_send,read,skill,webfetch,websearch" "$(allowed fleet-worker)"
done
cfg '{"mcp":{"cdp_toolkit":{"type":"local","command":["x"]},"cdp_toolkit_two":{"type":"local","command":["x"]}},'"$AG}"
oc --tools base,mcp:cdp_toolkit_two "$L" prompt "$P"
eq "opencode: the browser under another name goes the same way, and doesn't take the named server's tools" "false $BASE" \
  "$(o .config.mcp.cdp_toolkit.enabled) $(allowed fleet-worker | sed 's/cdp_toolkit_two_ask,//')"
t "which is there" has ",$(allowed fleet-worker)," ,cdp_toolkit_two_ask,
cfg '{"mcp":{"cdp":{"type":"local","command":["x"]},"cdp-toolkit":{"type":"local","command":["x"]},"cdp_toolkit":{"type":"local","command":["x"]}},'"$AG}"
oc --tools base,browser "$L" prompt "$P"
eq "opencode: a browser that stays under two names keeps its tools" "false bash,cdp-toolkit_ask,cdp_toolkit_ask,edit,fleet_peer_send,read,skill" \
  "$(o .config.mcp.cdp.enabled) $(allowed fleet-worker)"
cfg "{$SRV,$AG}"
oc --tools base "$L" prompt "$P"
eq "opencode base: what is out" "agents,browser,mcp:dirsrv,mcp:docs,mcp:docs_two,mcp:rolesrv,web" "$(rec | jq -r '.out | sort | join(",")')"
text() { printf '%s\n' "$OUT" | awk '/^## tools text /{f=1;next} /^## /{f=0} f'; }
t "opencode base: the line is in the lane's own file" has "$(text)" "Left out here and in your subagents: agents, web"
eq "opencode base: which its config names" "$FLEET_STATE/launch/$L.tools.md" "$(o '.config.instructions[-1]')"
eq "opencode base: a role's own deny inside a tool stays" deny "$(o '.config.agent["fleet-worker"].permission.bash["rm *"]')"
mkdir -p "$W/.opencode/agent"; printf -- '---\ndescription: d\nmode: subagent\npermission:\n  webfetch: allow\n---\nHi\n' > "$W/.opencode/agent/mdhelper.md"
oc --tools base "$L" prompt "$P"
eq "opencode: an agent in a markdown file is cut too" "$BASE" "$(allowed mdhelper)"
printf -- '---\nname: bar\ndescription: d\nmode: subagent\npermission:\n  webfetch: allow\n  question: allow\n---\nHi\n' > "$W/.opencode/agent/foo.md"
oc --tools base "$L" prompt "$P"
eq "opencode: under the name its own text gives it, and no other" "deny deny null" "$(o '.config.agent | "\(.bar.permission.webfetch) \(.bar.permission.question) \(.foo)"')"
for n in '>-\n  bar' '\n  bar' '"b\\u0061r"' '~'; do
  printf -- "---\nname: $n\ndescription: d\nmode: subagent\npermission:\n  webfetch: allow\n---\nHi\n" > "$W/.opencode/agent/foo.md"
  oc --tools base "$L" prompt "$P"; t "opencode: a name it can't be sure of refuses the start and names the file: $n" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "agent/foo.md.*write its name on one line"' _ "$RC" "$ERR"
done
oc "$L" prompt "$P"; eq "opencode: not one without an answer" 0 "$RC"
oc --tools all "$L" prompt "$P"; t "opencode: all is refused too, the tools that ask a human stay out" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "agent/foo.md"' _ "$RC" "$ERR"
B='mode: subagent\npermission:\n  webfetch: allow\n'
for n in "---yaml\nname: bar\n$B---\n" "---\nname: bar\302\240\n$B---\n" "---\n!!str name: bar\n$B---\n" "---\n? name\n: bar\n$B---\n"; do
  printf -- "$n" > "$W/.opencode/agent/foo.md"; oc --tools base "$L" prompt "$P"; t "opencode: nor can front matter like this: $(printf %q "$n")" has "$ERR" "write its name on one line"
done
# each: the front matter | the name OpenCode gives the agent
while IFS='|' read -r n real; do
  printf -- "$n" > "$W/.opencode/agent/foo.md"; oc --tools base "$L" prompt "$P"
  eq "opencode: cut under the name it may have: $n" "0 deny" "$RC $(o ".config.agent[\"$real\"].permission.webfetch")"
done <<E
---\nname: bar\n$B|bar
---\ndescription: "like\nname: this"\n$B---\n|foo
---\ndescription: !!str "like\nname: this"\n$B---\n|foo
---\nx:\n  - "a\nname: this"\n$B---\n|foo
---\nname: bar\nname: this\n$B---\n|foo
---\nname: bar # note: x\ndescription: Use this when: a b\n$B---\n|bar # note: x
---\nname: bar\n$B---\ncaf\351\n|bar
---\ndescription: "Reviews code: use it after\n  a change"\nname: bar\n$B---\n|bar
---\n\nUse the tools.\n|foo
---\r\r\nname: bar\n$B---\n|bar
---\noptions: {\n"a": {"b": "c"},\n"name": "x"\n}\n$B---\n|foo
---\nname: "Triage #1"\n$B---\n|Triage #1
---\nname: 2fa\n$B---\n|2fa
---\nname:"bar: y"\n$B---\n|foo
---\ndescription: d\n\tname: bar\n$B---\n|bar
---\nx: a: b\nname\302\240: bar\n$B---\n|bar
E
rm "$W/.opencode/agent/foo.md"; printf -- "---\n$B---\n" > "$W/.opencode/agent/Up.MD"; oc --tools base "$L" prompt "$P"
eq "opencode: an agent file named .MD is cut too" deny "$(o .config.agent.Up.permission.webfetch)"; rm "$W/.opencode/agent/Up.MD"
for n in 'name: bar # a: b\n  # more\nx: a: b' 'name: bar\n  \302\240' '!!map\n  name: bar' '  # mine\n  name: bar' '\tx: y\n name: bar' 'x: a: b\nname: bar:y\357\273\277'; do
  printf -- "---\n$n\n$B---\n" > "$W/.opencode/agent/foo.md"; oc --tools base "$L" prompt "$P"
  t "opencode: refused, the name goes on or hides: $n" has "$ERR" "write its name on one line"
done
"$PY" -c 'import sys; n = sys.argv[1]
for f, s in ("a", "- a: " * 2000), ("b", "\n" * 60000), ("c", "x: a" + " " * 60000 + "b"), ("d", ("a" + " " * 300 + ": ") * 3):
    open("%s/%s.md" % (n, f), "w").write("---\nname: %s\n%s\n---\n" % (f, s))' "$W/.opencode/agent"
rm "$W/.opencode/agent/foo.md"
t "opencode: odd agent files don't hold the reading up" "$PY" -c 'import glob, signal, sys; signal.alarm(10); sys.path.insert(0, sys.argv[1] + "/lib")
import fleet_opencode_sources as oc
for p in glob.glob(sys.argv[2] + "/*.md"): oc.maybe_names(p, "f"), oc.front(p)' "$KIT" "$W/.opencode/agent"
rm "$W"/.opencode/agent/[abcd].md
eq "opencode: and no other when the reading is plain" "null" "$(printf -- "---\ndescription: a b\nmodel: x/y:z\nname: bar\n$B---\n" > "$W/.opencode/agent/foo.md"; oc --tools base "$L" prompt "$P"; o .config.agent.foo)"
for n in 3d-artist 'Docs & Tests' "Bob's helper" 'Reviewer (fast)' c++-expert 123 '"a: b"'; do
  printf -- "---\n\"name\": $n\n$B---\n" > "$W/.opencode/agent/foo.md"; oc --tools base "$L" prompt "$P"
  eq "opencode: a common name is read: $n" "0 deny" "$RC $(o ".config.agent[\"$(printf %s "$n" | tr -d '"')\"].permission.webfetch")"
done
printf -- '---\nname: >-\n  bar\ndescription: |\n  x\n<example>\nmode: subagent\n---\n' > "$W/.opencode/agent/foo.md"
oc --tools base "$L" prompt "$P"; eq "opencode: a file with no rules of its own refuses nothing" 0 "$RC"
printf -- '---\ndescription: >-\n  name: not this\nmode: subagent\n---\nHi\n' > "$W/.opencode/agent/foo.md"
oc --tools base "$L" prompt "$P"; eq "opencode: nor one with no name of its own" "0 deny" "$RC $(o .config.agent.foo.permission.webfetch)"
rm -rf "${W:?}/.opencode"
echo '{"agent":{"helper":{"tools":{"web*":true}}}}' > "$OPENCODE_TEST_MANAGED_CONFIG_DIR/opencode.json"
oc --tools base "$L" prompt "$P"; t "opencode: a managed config's older tools list counts too" has "$ERR" "may bring these back"
echo '{"permission":{"web*":"allow"}}' > "$OPENCODE_TEST_MANAGED_CONFIG_DIR/opencode.json"
oc --tools base "$L" prompt "$P"; t "opencode: a managed config that may bring a tool back is told" has "$ERR" "managed opencode config may bring these back"
t "opencode: with its name" bash -c 'printf "%s" "$1" | grep "may bring these back" | grep -q webfetch' _ "$ERR"
echo '{"permission":{"web*":"deny"}}' > "$OPENCODE_TEST_MANAGED_CONFIG_DIR/opencode.json"
oc --tools base "$L" prompt "$P"; t "opencode: and one that doesn't is not" hasnt "$ERR" "bring these back"
rm "$OPENCODE_TEST_MANAGED_CONFIG_DIR/opencode.json"
oc --tools base --env 'OPENCODE_CONFIG_CONTENT={"permission":{"webfetch":"allow"},"agent":{"mine":{"permission":{"task":"allow"}}}}' "$L" prompt "$P"
eq "opencode: --env OPENCODE_CONFIG_CONTENT can't bring a tool back" "$BASE $BASE" "$(allowed fleet-worker) $(allowed mine)"
oc --tools base --env 'OPENCODE_PERMISSION={"webfetch":"allow","task":"allow"}' "$L" prompt "$P"
eq "opencode: nor OPENCODE_PERMISSION" "$BASE" "$(allowed fleet-worker)"
cfg "{${SRV/cdp-toolkit/locs_},$AG}"; oc --tools base,mcp:locs_ --env 'OPENCODE_PERMISSION={"docs*":"allow","web*":"allow"}' "$L" prompt "$P"
eq "opencode: and there a named server keeps its tools beside one spelled almost the same" "bash,edit,fleet_peer_send,locs__ask,read,skill" "$(allowed fleet-worker)"
oc --tools base --env 'OPENCODE_PERMISSION={"webfet?h":"allow","web*":"allow"}' "$L" prompt "$P"
t "opencode: nor does a rule there in the kit's own spelling" hasnt ",$(allowed fleet-worker)," ,webfetch,
cfg "{$SRV,$AG}"
oc --tools all "$L" prompt "$P"
t "opencode all: every tool" has ",$(allowed fleet-worker)," ",webfetch,websearch,"
t "opencode all: nothing to tell" hasnt "$OUT" "## tools text"
echo '{ broken' > "$W/opencode.json"
run --cli opencode --tools base "$L" prompt "$P"; eq "opencode: a config that can't be read refuses the answer" 1 "$RC"; t "and names the file" has "$ERR" "opencode.json"
run --cli opencode --tools all "$L" prompt "$P"; eq "opencode: but not all" 0 "$RC"
rm "$W/opencode.json"
V1=$FLEET_OPENCODE_BIN; export FLEET_OPENCODE_BIN=$T/opencode-v2; mkdir "$T/oc2"
printf '#!/usr/bin/env bash\nexport OC2_DIR=%q\nexec python3 %q "$@"\n' "$T/oc2" "$HERE/stubs/opencode-v2" > "$FLEET_OPENCODE_BIN"; chmod +x "$FLEET_OPENCODE_BIN"
run --cli opencode --tools base "$L" prompt "$P"
eq "OpenCode 2: starts, with nothing out" "0 " "$RC $(outs)$([ "$RC" = 0 ] || tail -1 "$T/err")"
t "and says so" has "$ERR" "OpenCode 2 starts with everything"
cfg "{$SRV,$AG}"; oc --tools base,mcp:docs_two "$L" prompt "$P"
eq "OpenCode 2: no server is switched off, one with a name like another's too" "0 true []" \
  "$RC $(o '"\(.config.mcp | has("docs") and has("docs_two")) \([.config.mcp[] | select(.enabled == false)] | tojson)"')"
t "and the note says nothing is left out" has "$ERR" "whatever the answer: nothing is left out"
deny '"docs"'; oc --tools base,mcp:docs_two "$L" prompt "$P"
eq "OpenCode 2: only the denied server is off, and the note doesn't say nothing is" "0 false 1 0" \
  "$RC $(o '"\(.config.mcp.docs.enabled) \([.config.mcp[] | select(.enabled == false)] | length)"') $(grep -c 'nothing is left out' <<<"$ERR")"
: > "$ROLES"
export FLEET_OPENCODE_BIN=$V1

# ---- (4) skill names
sk() { mkdir -p "$1/$2"; printf -- '---\nname: %s\n%s---\nBody\n' "$2" "${3-description: What it does
}" > "$1/$2/SKILL.md"; }
sk "$HOME/.claude/skills" homeskill; sk "$W/.claude/skills" projskill; sk "$HOME/.claude/skills" nodesc ""
sk "$HOME/.claude/skills" both; sk "$HOME/.agents/skills" both
sk "$HOME/.claude/skills" mineoff; cfg "{\"permission\":{\"skill\":{\"mineoff\":\"deny\"}},$SRV,$AG}"
hidden() { printf '%s\n' "$OUT" | grep -Ec "^export OPENCODE_DISABLE_CLAUDE_CODE_SKILLS='?1"; }
oc --tools base "$L" prompt "$P"
eq "skills: without the answer the descriptions go" 1 "$(hidden)"
for x in homeskill projskill; do t "skills: $x is named" has "$(text)" "$x"; done
for x in nodesc both mineoff; do t "skills: $x, which this doesn't hide, is not" hasnt "$(text)" "$x"; done
t "skills: with the folder to read" has "$(text)" "$HOME/.claude/skills: homeskill"
t "skills: and how" has "$(text)" "SKILL.md"
oc --transport acp --tools base "$L" prompt "$P"; eq "skills: over ACP too" 1 "$(hidden)"
for a in base,skills all; do oc --tools $a "$L" prompt "$P"; eq "skills: $a keeps the list" "0 0" "$(hidden) $(text | grep -c homeskill)"; done
oc "$L" prompt "$P"; eq "skills: no answer keeps the list" 0 "$(hidden)"
oc --tools base --env OPENCODE_DISABLE_CLAUDE_CODE_SKILLS=0 "$L" prompt "$P"; t "skills: a person's own setting stays" hasnt "$(text)" homeskill
for i in $(seq 100 400); do sk "$HOME/.claude/skills" "skill-number-$i"; done
oc --tools base "$L" prompt "$P"
t "skills: a long list is cut at 3,000 characters" test "$(text | sed -n 's/^- [^:]*: //p' | wc -c)" -lt 3100
t "skills: and says how many are missing" bash -c 'printf "%s" "$1" | grep -Eq "[0-9]+ more \(list that folder\)"' _ "$(text)"
rm -rf "${HOME:?}/.claude" "${HOME:?}/.agents" "${W:?}/.claude"

# ---- (5) every block, for every answer
cfg "{\"permission\":{\"question\":\"allow\",\"plan_enter\":\"allow\"},$SRV,$AG}"
for a in base base,skills,agents,web,browser,mcp:docs all; do for tr in tmux acp; do
  oc --transport $tr --tools "$a" "$L" prompt "$P"
  eq "blocks, opencode $tr $a: nothing that waits for a human" "0 false" "$RC $(o '[.allowed[][]] | any(. == "question" or . == "plan_enter" or . == "plan_exit")')"
done; done
for a in base base,skills,agents,web,mcp:docs all; do for tr in tmux acp; do
  cx --transport $tr --tools "$a" "$L" prompt "$P"
  eq "blocks, codex $tr $a: every switch of the role file is off" "0 " "$RC $(printf '%s' "$CX" | "$PY" "$HERE/lean_cli_eval.py" codex-blocks "$KIT")"
done; done

# ---- (6) a desk and a lane without an answer
if [ -n "${LAUNCH_TOOLS_BASE_KIT:-}" ]; then
  B=$(cd "$LAUNCH_TOOLS_BASE_KIT" && pwd -P)
  for c in codex opencode kiro agy; do for tr in tmux acp; do for who in worker route auth inbox; do
    if [ $who = worker ]; then args=("$L" prompt "$P"); else args=(--role $who "$L" desk); fi
    run --cli $c --transport $tr "${args[@]}"; new="$RC $(norm <<< "$OUT" | sed "s#$KIT#KIT#g; s#${HERE%/test}#KIT#g")"
    FLEET=$B/bin/fleet; run --cli $c --transport $tr "${args[@]}"; old="$RC $(norm <<< "$OUT" | sed "s#$B#KIT#g; s#${HERE%/test}#KIT#g")"
    FLEET=$KIT/bin/fleet
    same "as before: $c $tr $who (rc ${old%% *})" "$old" "$new"
  done; done; done
else echo "SKIP (6) needs LAUNCH_TOOLS_BASE_KIT"; fi
for c in codex opencode; do run --cli $c "$L" prompt "$P"; t "$c without an answer: nothing is said of tools" hasnt "$OUT$ERR" "Left out"; done

# ---- (7) Kiro and agy record the answer and start with everything
for c in kiro agy; do
  run --cli $c "$L" prompt "$P"; a=$(norm <<< "$OUT" | grep -v '^## tools'); arc=$RC
  run --cli $c --tools base "$L" prompt "$P"
  eq "$c: recorded, nothing out" "$arc"' ["base"] []' "$RC $(rec | jq -c .answer) $(rec | jq -c .out)"
  same "$c: starts as before" "$a" "$(norm <<< "$OUT" | grep -v '^## tools\|^(nothing to tell')"
  t "$c: and says so" has "$ERR" "$c starts with all"
done

# ---- (8) the lane's own file: written at a start, gone with the lane
F=$FLEET_STATE/launch/$L.tools.md
t "a dry run writes no file" test ! -e "$F"
OUT=$("$FLEET" launch --no-proof --dir "$W" --cli opencode --transport tmux --tools base "$L" prompt "$P" 2>"$T/err"); eq "a live start" 0 "$?"
t "the file is there and only the user can read it" bash -c '[ "$(ls -l "$1" | cut -c1-10)" = "-rw-------" ] && grep -q "Left out here" "$1"' _ "$F"
"$FLEET" stop "$L" >/dev/null 2>&1; t "it goes with the lane" test ! -e "$F"
S=ses_abcdefghijklmnop; mkdir -p "$T/ho/acp"
jq -n --arg n "$L" --arg d "$W" --arg s "$S" '{($n):{cli:"opencode",transport:"acp",role:"worker",sessionId:$s,session_id:$s,dir:$d,status:"stopped",mode:"prompt",model:"stub/x",tools:{answer:["base"],out:[],by:"x",at:"x",adds:[],asks:[]}}}' > "$T/ho/roster.json"
FLEET_STATE=$T/ho FLEET_BIN=$FLEET python3 -c 'import sys; sys.path.insert(0, sys.argv[1] + "/lib"); import fleet_acp_handoff as h; h.take_over(sys.argv[2], sys.argv[3], "opencode", False, True)' "$KIT" "$L" "$S" > "$T/err" 2>&1
t "an ACP lane handed to its own TUI has the file its script names" bash -c 'grep -q "$2" "$1/acp/$3.handoff.sh" && grep -q "Left out here" "$1/launch/$3.tools.md"' _ "$T/ho" "launch/$L.tools.md" "$L" || head -3 "$T/err"

# agy: a dry run writes neither its settings nor its guard hook, so the handoff is refused before anything is written
jq '.[] |= (.cli = "agy" | .sessionId = "0e0c1c5e-7f0b-4c55-9a52-3f1f2d6a9b10" | .session_id = .sessionId)' "$T/ho/roster.json" > "$T/ho/r" && mv "$T/ho/r" "$T/ho/roster.json"; rm -f "$T/ho/acp/$L.handoff.sh" "$T/ho/acp/$L.handoff.json"
OUT=$(FLEET_ROLE= FLEET_STATE=$T/ho FLEET_BIN=$FLEET python3 "$KIT/lib/fleet_acp_handoff.py" handoff "$L" --stop --wait 1 2>&1); RC=$?
t "agy: an ACP lane isn't handed to its own TUI" bash -c '[ "$1" = 1 ] && case $2 in *"agy lane"*) ;; *) exit 1 ;; esac' _ "$RC" "$OUT" || printf '    %s\n' "$OUT"
t "agy: and nothing was written" bash -c '! ls "$1/acp/$2".handoff.* >/dev/null 2>&1' _ "$T/ho" "$L"

[ "$FAILS" = 0 ] || { echo "FAILS=$FAILS"; exit 1; }
echo "ALL PASS"
