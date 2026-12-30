#!/usr/bin/env bash
# test_plugin.sh: issue #79, the kit as the Claude Code plugin `fleet` (skills as fleet:<name>, the mesh and the
# pinned cdp-toolkit MCP servers, the skill add-on hook), and install/claude.sh's plugin step: it runs
# `claude plugin marketplace add <kit>` + `claude plugin install fleet@fleet-kit`, never when ~/.claude/settings.json
# is a symlink or in a git repo (it prints the keys instead), reports old ~/.claude/skills copies without deleting
# them, and installs the cdp-toolkit pin unless told not to. Scratch HOMEs and a stub claude
# (test/stubs/claude-plugin) only. FLEET_LIVE_PLUGIN=1 also runs the real claude: `claude plugin validate` and a
# `claude -p --plugin-dir` init event in a scratch CLAUDE_CONFIG_DIR (at most one short turn). #309: that scratch home
# ($tmp/live-claude, test/live_home.sh: a read-only copy of the login, the checkout pre-trusted) is used for `plugin
# validate` too, and the real homes are fingerprinted before the live part and checked after it (a change adds a FAIL;
# LIVE_HOME_REAL pins the guard to the real HOME, since the stub sections above point HOME at scratch dirs).
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-plugin.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -5))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
g() { git -C "$1" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false "${@:2}" >/dev/null 2>&1; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
REAL_HOME=$HOME REAL_CLAUDE=$(command -v claude || echo claude)  # the live checks run the real claude, which needs the real HOME (its config dir is still scratch)
count() { local n; n=$(grep -F -c -- "$1" "$2" 2>/dev/null || true); printf '%s' "${n:-0}"; }

# ---- 1. the plugin files
P=$SRC/.claude-plugin/plugin.json M=$SRC/.claude-plugin/marketplace.json
eq "plugin.json: name fleet (skills load as fleet:<name>)" "$(jq -r .name "$P")" fleet
eq "plugin.json: version is the kit's VERSION" "$(jq -r .version "$P")" "$(tr -d '[:space:]' < "$SRC/VERSION")"
eq "marketplace.json: name fleet-kit" "$(jq -r .name "$M")" fleet-kit
eq "marketplace.json: one plugin, fleet, from the repo root" "$(jq -c '[.plugins[] | {name, source}]' "$M")" '[{"name":"fleet","source":"./"}]'
# issue #95: both servers start through one sh -c launcher that falls back to the kit of the `fleet` on PATH when the
# plugin root has no such file yet (a mid-session enable); test_plugin_hot_enable.sh spawns them both ways
eq "plugin.json mcpServers: the mesh server runs fleet_mesh_serve.py serve under the plugin root" "$(jq -c '.mcpServers.fleet | [.command, .args[0]] + .args[2:]' "$P")" '["sh","-c","fleet-plugin","${CLAUDE_PLUGIN_ROOT}","lib/fleet_mesh_serve.py","serve"]'
eq "plugin.json mcpServers: cdp-toolkit goes through the pin wrapper" "$(jq -c '.mcpServers["cdp-toolkit"] | [.command, .args[0]] + .args[2:]' "$P")" '["sh","-c","fleet-plugin","${CLAUDE_PLUGIN_ROOT}","bin/fleet-cdp-toolkit","mcp"]'
eq "plugin.json mcpServers: one launcher script for both" "$(jq -r '[.mcpServers[].args[1]] | unique | length' "$P")" 1
# issue #113: no .mcp.json at the repo root. Claude Code also reads it as the PROJECT config of any session whose cwd
# is this checkout (BROWSE and lanes cd here), where CLAUDE_PLUGIN_ROOT is unset: the spawn of /bin/fleet-cdp-toolkit
# fails, and the broken project cdp-toolkit shadows a working user-scope one of the same name.
eq "#113: no .mcp.json at the repo root (the servers live in plugin.json)" "$([ -e "$SRC/.mcp.json" ] && echo present || echo absent)" absent
HC=$(jq -r '.hooks.PostToolUse[] | select(.matcher == "Skill") | .hooks[0].command' "$SRC/hooks/hooks.json")
has "hooks.json: a PostToolUse Skill hook runs fleet_skill_local" "$HC" 'lib/fleet_skill_local.py" local --hook'
# issue #373: the rm-dialog gate runs on every Bash call, and its wrapper ends in exit 0 so a missing python3 fails open
RG=$(jq -r '.hooks.PreToolUse[] | select(.matcher == "Bash") | .hooks[0].command' "$SRC/hooks/hooks.json")
has "#373: hooks.json: a PreToolUse Bash hook runs fleet_rm_dialog_gate" "$RG" 'lib/fleet_rm_dialog_gate.py" hook; exit 0'
eq "#373: the rm-dialog gate denies a dialog shape through the plugin wrapper" "$(printf '%s' '{"tool_name":"Bash","tool_input":{"command":"rm -rf $(pwd)"}}' | CLAUDE_PLUGIN_ROOT=$SRC sh -c "$RG" | jq -r .hookSpecificOutput.permissionDecision)" deny
eq "#373: the plugin wrapper stays silent when FLEET_RM_DIALOG_GATE=off" "$(printf '%s' '{"tool_name":"Bash","tool_input":{"command":"rm -rf $(pwd)"}}' | FLEET_RM_DIALOG_GATE=off CLAUDE_PLUGIN_ROOT=$SRC sh -c "$RG")" ""
n=0; for d in "$SRC"/skills/*/; do [ -f "$d/SKILL.md" ] && n=$((n + 1)); done
eq "every skills/<name>/ has a SKILL.md (the plugin loads skills/ by convention)" "$n" "$(ls -d "$SRC"/skills/*/ | wc -l | tr -d ' ')"

# ---- 1b. every place the kit tells a session to load a kit skill also gives the Claude Code name, fleet:<name>
# (an invocation is "Load the <name> skill", "skill `<name>`" or "`<name>` skill"; file names and paths are not)
bad=$(cd "$SRC" && for d in skills/*/; do n=$(basename "$d")
  grep -rnE "(Load the $n skill|skill \`$n\`|\`$n\` skill)" --exclude-dir=.git --exclude-dir=test --exclude-dir=openspec \
    --exclude=CHANGELOG.md --exclude='*.toml' . | grep -v "fleet:$n"; done)
eq "skill invocations name fleet:<name> for Claude Code (codex .toml roles keep the plain name)" "$bad" ""

# ---- 2. the plugin hook: outside lanes only (lanes keep their role-file hook, so it never fires twice)
export FLEET_CONFIG_DIR=$tmp/fcfg; mkdir -p "$FLEET_CONFIG_DIR/skills"
printf 'PINEAPPLE add-on\n' > "$FLEET_CONFIG_DIR/skills/launching-a-goal-lane.local.md"
hj='{"hook_event_name":"PostToolUse","tool_name":"Skill","tool_input":{"skill":"fleet:launching-a-goal-lane"},"tool_response":{}}'
out=$(printf '%s' "$hj" | env -u FLEET_MESH CLAUDE_PLUGIN_ROOT=$SRC sh -c "$HC"); r=$?
eq "plugin hook, plain session: exit 0" "$r" 0
has "plugin hook, plain session: carries the add-on for fleet:<name>" "$(printf '%s' "$out" | jq -r .hookSpecificOutput.additionalContext 2>/dev/null)" PINEAPPLE
out=$(printf '%s' "$hj" | FLEET_MESH=$SRC/lib/fleet_mesh.py CLAUDE_PLUGIN_ROOT=$SRC sh -c "$HC"); r=$?
eq "plugin hook, in a lane (FLEET_MESH set): exit 0" "$r" 0
eq "plugin hook, in a lane: prints nothing (the role hook does it)" "$out" ""
unset FLEET_CONFIG_DIR

# ---- 3. install/claude.sh in a plain HOME: marketplace add + plugin install, once
stubs=$tmp/stubs; mkdir -p "$stubs"; cp "$SRC/test/stubs/claude-plugin" "$stubs/claude"
export PATH="$stubs:$PATH" STUB_LOG=$tmp/argv.log FLEET_CDP_INSTALL=0
unset FLEET_DESK_GOAL FLEET_AGY_HOME XDG_STATE_HOME FLEET_NAME FLEET_ROLE CLAUDE_CONFIG_DIR FLEET_CLAUDE_BIN
newhome() { export HOME=$tmp/$1 FLEET_STATE=$tmp/$1-state XDG_CONFIG_HOME=$tmp/$1/.config; mkdir -p "$HOME/.claude"; : > "$STUB_LOG"; }
inst() { bash "$SRC/install/claude.sh" --prefix "$HOME/.local" --no-desks "$@" 2>&1; }
newhome h1
out=$(inst --dry-run); eq "dry-run: exit 0" "$?" 0
has "dry-run: says what it would run" "$out" "would run: claude plugin marketplace add $SRC && claude plugin install fleet@fleet-kit --scope user"
eq "dry-run: only plugin list ran (read-only)" "$(grep -vc '^claude plugin list --json$' "$STUB_LOG")" 0
eq "dry-run: no settings.json" "$([ -e "$HOME/.claude/settings.json" ] && echo yes || echo no)" no
out=$(inst); eq "install: exit 0" "$?" 0
eq "install: marketplace add <kit> ran once" "$(grep -cxF "claude plugin marketplace add $SRC" "$STUB_LOG")" 1
eq "install: plugin install ran once" "$(grep -cxF "claude plugin install fleet@fleet-kit --scope user" "$STUB_LOG")" 1
has "install: says what it ran" "$out" "ran: claude plugin marketplace add"
hasnt "install: no WARN about the plugin" "$out" "fleet@fleet-kit enabled from"
eq "install: no ~/.claude/skills" "$([ -e "$HOME/.claude/skills" ] && echo yes || echo no)" no
: > "$STUB_LOG"; out=$(inst)
has "rerun: plugin unchanged" "$out" "unchanged: plugin fleet@fleet-kit"
eq "rerun: no marketplace add or install" "$(grep -c 'plugin marketplace add\|plugin install' "$STUB_LOG")" 0
d=$(HOME=$HOME "$SRC/bin/fleet" doctor install --json 2>/dev/null | jq -r '.items[] | select(.kind == "plugin") | .verdict')
eq "fleet doctor: plugin ok after the install" "$d" ok

# ---- 4. a managed settings.json (symlink into a git-tracked dotfiles repo): nothing runs, the keys are printed
newhome h2; dots=$tmp/dots; mkdir -p "$dots/claude"; printf '{"theme": "dark"}\n' > "$dots/claude/settings.json"
g "$dots" init -q -b main; g "$dots" add -A; g "$dots" commit -q -m init
ln -s "$dots/claude/settings.json" "$HOME/.claude/settings.json"; orig=$(cat "$dots/claude/settings.json")
out=$(inst); eq "managed settings: exit 0" "$?" 0
eq "managed settings: no plugin add or install ran" "$(grep -c 'plugin marketplace add\|plugin install' "$STUB_LOG")" 0
eq "managed settings: the repo file is unchanged" "$(cat "$dots/claude/settings.json")" "$orig"
eq "managed settings: the dotfiles repo is clean" "$(git -C "$dots" status --porcelain | wc -l | tr -d ' ')" 0
has "managed settings: WARN says why" "$out" "not running claude plugin install"
has "managed settings: WARN names the file to edit" "$out" "$dots/claude/settings.json"
keys=$(printf '%s\n' "$out" | sed -n 's/^    \({"extraKnownMarketplaces.*\)$/\1/p' | head -1)
eq "managed settings: the printed keys point at this kit" "$(printf '%s' "$keys" | jq -r '.extraKnownMarketplaces["fleet-kit"].source.path')" "$SRC"
eq "managed settings: the printed keys enable fleet@fleet-kit" "$(printf '%s' "$keys" | jq -r '.enabledPlugins["fleet@fleet-kit"]')" true
hint() { printf '%s\n' "$1" | grep "that path is this machine's kit checkout"; }
has "managed settings: WARN says the path is this machine's checkout" "$(hint "$out")" "kit checkout ($SRC)"
has "managed settings: WARN says a shared file needs each machine's own path" "$(hint "$out")" "each one needs the path of its own checkout there"
# a copy of the kit under HOME, in a directory with a space: the installer's own hint names it ~/..., also when HOME is
# reached through a link (FC_REPO is the physical path); the keys keep the absolute path
kit2="$tmp/h2/my kit"; mkdir -p "$kit2"; (cd "$SRC" && tar --exclude .git --exclude __pycache__ -cf - .) | (cd "$kit2" && tar -xf -)
ln -s "$tmp/h2" "$tmp/h2-link"
for h in "$tmp/h2" "$tmp/h2-link"; do
  o2=$(HOME=$h bash "$kit2/install/claude.sh" --prefix "$h/.local" --no-desks 2>&1)
  has "kit under HOME (${h##*/}): the hint names it ~/my kit" "$(hint "$o2")" "kit checkout (~/my kit)"
  hasnt "kit under HOME (${h##*/}): the hint line holds no home path" "$(hint "$o2")" "$tmp"
  has "kit under HOME (${h##*/}): the printed keys keep the absolute path" "$o2" "\"path\":\"$kit2\""
done
: > "$STUB_LOG"
# the user adds the keys by hand in the repo: the install sees the plugin and writes nothing
jq -s '.[0] * .[1]' "$dots/claude/settings.json" <(printf '%s' "$keys") > "$tmp/s.json" && cat "$tmp/s.json" > "$dots/claude/settings.json"
g "$dots" commit -qam keys; orig=$(cat "$dots/claude/settings.json"); : > "$STUB_LOG"
out=$(inst); has "keys added by hand: plugin unchanged" "$out" "unchanged: plugin fleet@fleet-kit"
eq "keys added by hand: no write" "$(cat "$dots/claude/settings.json")" "$orig"
g "$dots" reset -q --hard HEAD~1; : > "$STUB_LOG"
out=$(inst --allow-git-dir); eq "managed + --allow-git-dir: exit 0" "$?" 0
eq "managed + --allow-git-dir: plugin install ran" "$(grep -cxF "claude plugin install fleet@fleet-kit --scope user" "$STUB_LOG")" 1

# ---- 5. the plugin already loads from another checkout: leave it, say how to move it
newhome h3; printf '{"extraKnownMarketplaces":{"fleet-kit":{"source":{"source":"directory","path":"%s"}}},"enabledPlugins":{"fleet@fleet-kit":true}}\n' "$tmp" > "$HOME/.claude/settings.json"
orig=$(cat "$HOME/.claude/settings.json")
out=$(inst); has "another checkout: WARN names it" "$out" "loads from $tmp, not this checkout"
eq "another checkout: settings unchanged" "$(cat "$HOME/.claude/settings.json")" "$orig"

# ---- 6. old kit skills in ~/.claude/skills: reported with the rm, never deleted; a foreign symlink is the user's
newhome h4; S=$HOME/.claude/skills; mkdir -p "$S" "$tmp/mine/launching-a-goal-lane"
cp -R "$SRC/skills/running-the-decisions-desk" "$S/"
ln -s "$SRC/skills/checking-a-peer-before-relaying" "$S/checking-a-peer-before-relaying"
ln -s "$tmp/mine/launching-a-goal-lane" "$S/launching-a-goal-lane"
out=$(inst)
has "old copy: WARN with the rm -rf" "$out" "Remove it with: rm -rf ~/.claude/skills/running-the-decisions-desk"
has "old link: WARN with the rm" "$out" "remove the link with: rm ~/.claude/skills/checking-a-peer-before-relaying"
has "foreign symlink: left alone and said so" "$out" "your own copy"
eq "old copy: still there" "$([ -f "$S/running-the-decisions-desk/SKILL.md" ] && echo yes)" yes
eq "old link: still there" "$([ -L "$S/checking-a-peer-before-relaying" ] && echo yes)" yes
out=$(inst --link); has "--link: a note, no effect for Claude Code" "$out" "note: --link has no effect for Claude Code"
eq "--link: nothing new in ~/.claude/skills" "$(ls "$S" | wc -l | tr -d ' ')" 3

# ---- 7. no claude on PATH, and a claude that hangs: the install still finishes
newhome h5
out=$(FLEET_CLAUDE_BIN=/nonexistent/claude inst); eq "no claude: exit 0" "$?" 0
has "no claude: WARN with the commands" "$out" "claude is not on PATH: the fleet plugin is not installed"
printf '#!/usr/bin/env bash\nsleep 30\n' > "$tmp/hang"; chmod +x "$tmp/hang"
s0=$(date +%s); out=$(FLEET_CLAUDE_BIN=$tmp/hang FLEET_CLAUDE_CALL_TIMEOUT=2 inst); r=$?; s1=$(date +%s)
eq "hung claude: exit 0" "$r" 0
has "hung claude: WARN, run it by hand" "$out" "failed or timed out: $tmp/hang plugin marketplace add"
if [ $((s1 - s0)) -lt 20 ]; then pass "hung claude: bounded ($((s1 - s0))s)"; else fail "hung claude: bounded (took $((s1 - s0))s)"; fi
has "hung claude: the CLAUDE.md import still ran" "$(cat "$HOME/.claude/CLAUDE.md" 2>/dev/null)" "@~/.config/fleet/AGENTS.fleet.md"

# ---- 8. the cdp-toolkit pin step
newhome h6; unset FLEET_CDP_INSTALL
V=$("$SRC/bin/fleet-cdp-toolkit" version)
out=$(inst --dry-run); has "cdp: dry-run would install the pin" "$out" "would run: $SRC/bin/fleet-cdp-toolkit install (cdp-toolkit@$V)"
out=$(inst --dry-run --no-cdp-toolkit); hasnt "cdp: --no-cdp-toolkit skips it" "$out" "fleet-cdp-toolkit install"
out=$(FLEET_CDP_INSTALL=0 inst --dry-run); hasnt "cdp: FLEET_CDP_INSTALL=0 skips it" "$out" "fleet-cdp-toolkit install"
# the pin already installed in FLEET_CDP_HOME: the step says unchanged and downloads nothing
export FLEET_CDP_HOME=$tmp/cdphome; d=$FLEET_CDP_HOME/$V/node_modules/cdp-toolkit; mkdir -p "$d"
printf '{"name":"cdp-toolkit","version":"%s"}\n' "$V" > "$d/package.json"
out=$(inst); has "cdp: installed pin is unchanged" "$out" "unchanged: cdp-toolkit@$V is installed at $d"
export FLEET_CDP_INSTALL=0; unset FLEET_CDP_HOME

# ---- 9. live: the real claude validates the plugin and a lane-style session loads it
if [ "${FLEET_LIVE_PLUGIN:-0}" != 1 ]; then :
elif export LIVE_HOME_REAL=$REAL_HOME; . "$SRC/test/live_home.sh"; live_home_begin "$tmp"; ! live_home_claude "$tmp/live-claude" "$tmp" "$SRC" > "$tmp/live-home.out"; then
  echo "SKIP live plugin checks: $(cat "$tmp/live-home.out")"
else
  out=$(HOME=$REAL_HOME CLAUDE_CONFIG_DIR=$CLAUDE_CONFIG_DIR perl -e 'alarm 60; exec @ARGV' "$REAL_CLAUDE" plugin validate "$SRC" </dev/null 2>&1); r=$?
  eq "live: claude plugin validate exit 0" "$r" 0
  cfg=$CLAUDE_CONFIG_DIR
  ( cd "$tmp" && HOME=$REAL_HOME CLAUDE_CONFIG_DIR=$cfg FLEET_STATE=$tmp/live-state perl -e 'alarm 120; exec @ARGV' \
      "$REAL_CLAUDE" -p --max-turns 1 --output-format stream-json --verbose --plugin-dir "$SRC" -- "x" </dev/null 2>/dev/null ) \
    | jq -c 'select(.type == "system" and .subtype == "init")' | head -1 > "$tmp/init.json"
  eq "live: init lists the fleet plugin from this checkout" "$(jq -r '[.plugins[] | select(.name == "fleet") | .path][0]' "$tmp/init.json")" "$SRC"
  eq "live: init has every kit skill as fleet:<name>" "$(jq -r '[.skills[] | select(startswith("fleet:"))] | length' "$tmp/init.json")" "$(ls -d "$SRC"/skills/*/ | wc -l | tr -d ' ')"
  has "live: fleet:running-the-decisions-desk is loaded" "$(jq -r '.skills | join(" ")' "$tmp/init.json")" "fleet:running-the-decisions-desk"
  has "live: the plugin's mesh server is listed" "$(jq -r '[.mcp_servers[].name] | join(" ")' "$tmp/init.json")" "plugin:fleet:fleet"
  has "live: the plugin's cdp-toolkit server is listed" "$(jq -r '[.mcp_servers[].name] | join(" ")' "$tmp/init.json")" "plugin:fleet:cdp-toolkit"
  # issue #113: a session whose cwd IS the checkout (BROWSE, lanes), fresh and then resumed, gets no project-scope copy
  # of the plugin's servers (it failed to spawn with CLAUDE_PLUGIN_ROOT unset) and no failed server at all
  for mode in fresh resume; do
    ra=(); [ "$mode" = resume ] && ra=(--resume "$(jq -r .session_id "$tmp/init-cwd.json")")
    ( cd "$SRC" && HOME=$REAL_HOME CLAUDE_CONFIG_DIR=$cfg FLEET_STATE=$tmp/live-state perl -e 'alarm 120; exec @ARGV' \
        "$REAL_CLAUDE" -p --max-turns 1 --output-format stream-json --verbose --dangerously-skip-permissions \
        --plugin-dir "$SRC" ${ra[@]+"${ra[@]}"} -- "x" </dev/null 2>/dev/null ) \
      | jq -c 'select(.type == "system" and .subtype == "init")' | head -1 > "$tmp/init-$mode.json"
    [ "$mode" = fresh ] && cp "$tmp/init-fresh.json" "$tmp/init-cwd.json"
    eq "#113 live ($mode, cwd = checkout): no project-scope cdp-toolkit or fleet server" \
      "$(jq -r '[.mcp_servers[] | select(.name == "cdp-toolkit" or .name == "fleet")] | length' "$tmp/init-$mode.json")" 0
    eq "#113 live ($mode, cwd = checkout): no MCP server failed" \
      "$(jq -r '[.mcp_servers[] | select(.status == "failed") | .name] | join(" ")' "$tmp/init-$mode.json")" ""
    has "#113 live ($mode, cwd = checkout): the plugin's cdp-toolkit is listed" "$(jq -r '[.mcp_servers[].name] | join(" ")' "$tmp/init-$mode.json")" "plugin:fleet:cdp-toolkit"
  done
  # issue #95: a plugin root that lacks the server files (only .claude-plugin/ there) still starts both servers, from
  # the kit of the fleet on PATH, under the real claude's own ${CLAUDE_PLUGIN_ROOT} substitution and spawn
  bare=$tmp/bare-plugin; mkdir -p "$bare" "$tmp/live-bin"; cp -R "$SRC/.claude-plugin" "$bare/"; ln -s "$SRC/bin/fleet" "$tmp/live-bin/fleet"
  ( cd "$tmp" && PATH=$tmp/live-bin:$PATH HOME=$REAL_HOME CLAUDE_CONFIG_DIR=$cfg FLEET_STATE=$tmp/live-state perl -e 'alarm 120; exec @ARGV' \
      "$REAL_CLAUDE" -p --max-turns 1 --output-format stream-json --verbose --plugin-dir "$bare" -- "x" </dev/null 2>/dev/null ) \
    | jq -c 'select(.type == "system" and .subtype == "init")' | head -1 > "$tmp/init-bare.json"
  eq "#95 live (plugin root without the server files): the mesh server connected" \
    "$(jq -r '[.mcp_servers[] | select(.name == "plugin:fleet:fleet") | .status][0]' "$tmp/init-bare.json")" connected
  eq "#95 live (plugin root without the server files): cdp-toolkit connected" \
    "$(jq -r '[.mcp_servers[] | select(.name == "plugin:fleet:cdp-toolkit") | .status][0]' "$tmp/init-bare.json")" connected
  live_home_end || fail "a real CLI home changed during the live run (#309)"
fi

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
