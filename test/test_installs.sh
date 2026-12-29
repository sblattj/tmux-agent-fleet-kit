#!/usr/bin/env bash
# test_installs.sh: run each installer against a throwaway HOME with stubbed claude/codex/git on PATH.
# One PASS/FAIL line per assertion; exits 1 on any FAIL. Never touches the real HOME.
set -u
for v in ${!FLEET_@}; do unset "$v"; done  # run from a lane, its folders are the live fleet's
. "$(dirname "$0")/no_host_roles.sh"; export FLEET_SCHEDULE_SPAWN=0   # what run_all.py sets and the loop above dropped
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-inst.XXXXXX" | sed 's#//#/#g')
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
export TMUX_TMPDIR=$tmp/tmux; mkdir -p "$TMUX_TMPDIR"; unset TMUX  # run on its own too, no lookup in the caller's socket folder
# #305: kill_own_tmux fails the run if its (never started) insttest server were alive after the kill
trap 'rc=$?; kill_own_tmux insttest-$$ || rc=1; reap_run_procs "$tmp"; rm -rf "$tmp"; exit "$rc"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
check() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
count() { local n; n=$(grep -F -c -- "$1" "$2" 2>/dev/null || true); printf '%s' "${n:-0}"; }
nfiles() { find "$1" -mindepth 1 2>/dev/null | wc -l | tr -d ' '; }

command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }
REAL_CODEX=$(command -v codex 2>/dev/null || true)  # before the stubs: the real codex checks the #175 rules file

# ---- stubs: log argv, fake just enough state
stubs=$tmp/stubs; mkdir -p "$stubs"
export STUB_LOG=$tmp/argv.log STUB_STATE=$tmp/stubstate
mkdir -p "$STUB_STATE"; : > "$STUB_LOG"
export FLEET_CDP_INSTALL=0  # test_plugin.sh covers the cdp-toolkit step
cp "$ROOT/test/stubs/claude-plugin" "$stubs/claude"  # logs argv; plugin and mcp subcommands write what the real CLI writes
cat > "$stubs/codex" <<'EOF'
#!/usr/bin/env bash
echo "codex $*" >> "$STUB_LOG"
if [ "${1:-}" = mcp ] && [ "${2:-}" = list ]; then cat "$STUB_STATE/codex_mcp" 2>/dev/null; exit 0; fi
if [ "${1:-}" = mcp ] && [ "${2:-}" = add ]; then
  echo "fleet  python3  enabled" >> "$STUB_STATE/codex_mcp"
  ch=${CODEX_HOME:-$HOME/.codex}; mkdir -p "$ch"
  python3 - "$ch/config.toml" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
old = path.read_bytes() if path.exists() else b""
entry = b'[mcp_servers.fleet]\ncommand = "python3"\nargs = ["x", "serve"]\n'
# Codex 0.174.0 inserts before the final comment, splitting this fixture's other-tool block.
marker = b"# sample:end"
if old.endswith(marker):
    old = old[:-len(marker)] + entry + marker
else:
    old += entry
path.write_bytes(old)
PY
  exit 0
fi
exit 0
EOF
cat > "$stubs/git" <<'EOF'
#!/usr/bin/env bash
echo "git $*" >> "$STUB_LOG"
if [ "${1:-}" = clone ]; then
  last=""; for a in "$@"; do last=$a; done
  mkdir -p "$last/.git"; exit 0
fi
if [ "${1:-}" = -C ] && [ "${3:-}" = describe ]; then
  # the tag a clone is at: STUB_GOAL_TAG / STUB_COMPACT_TAG, else the installer's pins
  case $2 in *opencode-goal-pro-max-complete-plugin*) echo "${STUB_GOAL_TAG:-v1.6.0}" ;; *) echo "${STUB_COMPACT_TAG:-v0.1.2}" ;; esac
  exit 0
fi
if [ "${1:-}" = -C ] && [ "${3:-}" = status ]; then printf '%s' "${STUB_DIRTY:-}"; exit 0; fi
exit 0
EOF
chmod +x "$stubs"/*

# run an installer with a given HOME; XDG vars unset so nothing can leak to the real HOME
inst() {
  local h=$1 script=$2; shift 2
  ( unset CODEX_HOME KIRO_HOME FLEET_AGY_HOME FLEET_AGY_BIN XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME FLEET_STATE FLEET_PREFIX
    if [ -n "${INST_CODEX_HOME:-}" ]; then export CODEX_HOME=$INST_CODEX_HOME; fi
    if [ -n "${INST_KIRO_HOME:-}" ]; then export KIRO_HOME=$INST_KIRO_HOME; fi
    if [ -n "${INST_AGY_HOME:-}" ]; then export FLEET_AGY_HOME=$INST_AGY_HOME; fi
    if [ -n "${INST_XDG_CONFIG_HOME:-}" ]; then export XDG_CONFIG_HOME=$INST_XDG_CONFIG_HOME; fi
    if [ -n "${INST_XDG_STATE_HOME:-}" ]; then export XDG_STATE_HOME=$INST_XDG_STATE_HOME; fi
    export HOME="$h" PATH="$stubs:$PATH" FLEET_CLAUDE_BIN=claude FLEET_CODEX_BIN=codex
    # issue #9: installers end with `fleet desks up`; never against the live fleet: scratch socket and state, and
    # skipped unless a test opts in (test_desks_default.sh covers the step)
    export FLEET_TMUX_SOCKET=insttest-$$ FLEET_TMUX_SESSION=instsess FLEET_NO_DESKS=1
    bash "$ROOT/install/$script" "$@" )
}
newhome() { local h=$tmp/home.$1; mkdir -p "$h"; printf '%s' "$h"; }

proj=$tmp/proj; mkdir -p "$proj"
projreal=$(cd "$proj" && pwd -P)

# =========================================================== claude.sh
h=$(newhome claude)
mkdir -p "$h/.claude"
printf '# my notes\nkeep this line\n' > "$h/.claude/CLAUDE.md"
# issue #69: a ~/.claude.json fixture with keys of its own (scratch HOME, never the real file)
printf '{"numStartups": 7, "theme": "dark", "claudeCodeHints": {"plugin": ["a@m"]}, "projects": {"/x": {"k": 1}}}\n' > "$h/.claude.json"
chmod 600 "$h/.claude.json"
export FLEET_HUMAN=Pat FLEET_DECIDE=DESKX FLEET_ROUTE=ORCHX
out=$(inst "$h" claude.sh --mesh --trust "$proj" --prefix "$h/.local" 2>&1); rc=$?
eq "claude.sh first run exits 0" "$rc" 0
md=$h/.claude/CLAUDE.md
fmd=$h/.config/fleet/AGENTS.fleet.md
blockof() { sed -n '/fleet-rules:begin/,/fleet-rules:end/p' "$1" | sed '1d;$d'; }
eq "claude: the block is one @ import of the rendered AGENTS.fleet.md" "$(blockof "$md")" "@~/.config/fleet/AGENTS.fleet.md"
check "claude: AGENTS.fleet.md rendered outside the repo" test -f "$fmd"
check "claude: AGENTS.fleet.md says it extends the home rules" grep -q 'extend your home instructions' "$fmd"
check "claude: AGENTS.fleet.md names AUTH" grep -q 'AUTH' "$fmd"
check "claude: rules.env keeps the names for a refresh" grep -q '^FLEET_DECIDE=DESKX$' "$h/.config/fleet/rules.env"
eq "claude: begin marker once" "$(count 'fleet-rules:begin' "$md")" 1
eq "claude: end marker once" "$(count 'fleet-rules:end' "$md")" 1
check "claude: existing user text preserved" grep -q 'keep this line' "$md"
check "claude: placeholder HUMAN substituted" grep -q 'Pat' "$fmd"
check "claude: placeholder DESK substituted" grep -q 'DESKX' "$fmd"
check "claude: placeholder ORCHESTRATOR substituted" grep -q 'ORCHX' "$fmd"
eq "claude: no unreplaced {{ placeholders" "$(cat "$md" "$fmd" | grep -c '{{')" 0
# issue #79: the kit is the Claude Code plugin fleet@fleet-kit, loaded from this checkout; no skill is copied
check "claude: ran claude plugin marketplace add <this kit>" grep -qxF "claude plugin marketplace add $ROOT" "$STUB_LOG"
check "claude: ran claude plugin install fleet@fleet-kit --scope user" grep -qxF "claude plugin install fleet@fleet-kit --scope user" "$STUB_LOG"
check "claude: settings.json marketplace fleet-kit is this kit's dir" jq -e --arg r "$ROOT" '.extraKnownMarketplaces["fleet-kit"].source == {source: "directory", path: $r}' "$h/.claude/settings.json"
check "claude: settings.json enables fleet@fleet-kit" jq -e '.enabledPlugins["fleet@fleet-kit"] == true' "$h/.claude/settings.json"
eq "claude: no skill copied into ~/.claude/skills" "$(nfiles "$h/.claude/skills")" 0
eq "claude: bin/fleet symlink target" "$(readlink "$h/.local/bin/fleet")" "$ROOT/bin/fleet"
eq "claude: bin/tafk symlink (fleet under a second name)" "$(readlink "$h/.local/bin/tafk")" "$ROOT/bin/tafk"
eq "claude: bin/fleet-goal symlink target" "$(readlink "$h/.local/bin/fleet-goal")" "$ROOT/bin/fleet-goal"
check "claude: --mesh ran mcp add with the exact argv" grep -qF "claude mcp add --scope user fleet -- python3 $ROOT/lib/fleet_mesh.py serve" "$STUB_LOG"
check "claude: --trust wrote hasTrustDialogAccepted" jq -e --arg d "$projreal" '.projects[$d].hasTrustDialogAccepted == true' "$h/.claude.json"
check "claude: lspRecommendationDisabled seeded true" jq -e '.lspRecommendationDisabled == true' "$h/.claude.json"
check "claude: claudeCodeHints.disabled seeded true" jq -e '.claudeCodeHints.disabled == true' "$h/.claude.json"
check "claude: claudeCodeHints.plugin kept" jq -e '.claudeCodeHints.plugin == ["a@m"]' "$h/.claude.json"
check "claude: other ~/.claude.json keys kept" jq -e '.numStartups == 7 and .theme == "dark" and .projects["/x"].k == 1' "$h/.claude.json"
eq "claude: ~/.claude.json keeps mode 600" "$(stat -c %a "$h/.claude.json" 2>/dev/null || stat -f %Lp "$h/.claude.json")" 600
eq "claude: one backup of the pre-existing ~/.claude.json" "$(find "$h" -maxdepth 1 -name '.claude.json.fleet-bak.*' | wc -l | tr -d ' ')" 1
check "claude: the backup is the untouched fixture" bash -c 'jq -e "(.lspRecommendationDisabled == null) and (.claudeCodeHints.disabled == null)" "$(find "$1" -maxdepth 1 -name ".claude.json.fleet-bak.*")"' _ "$h"
eq "claude: no staging file left beside ~/.claude.json" "$(find "$h" -maxdepth 1 -name '.claude.json.fleet-tmp.*' | wc -l | tr -d ' ')" 0
cjbefore=$(cksum < "$h/.claude.json")
bk=$(find "$h/.claude" -name 'CLAUDE.md.fleet-bak.*' | wc -l | tr -d ' ')
eq "claude: one backup of the pre-existing CLAUDE.md" "$bk" 1
before=$(cksum < "$md"); fbefore=$(cksum < "$fmd")
out=$(inst "$h" claude.sh --mesh --trust "$proj" --prefix "$h/.local" 2>&1); rc=$?
eq "claude.sh second run exits 0" "$rc" 0
eq "claude: second run leaves CLAUDE.md byte-identical" "$(cksum < "$md")" "$before"
eq "claude: second run leaves AGENTS.fleet.md byte-identical" "$(cksum < "$fmd")" "$fbefore"
eq "claude: markers still once after second run" "$(count 'fleet-rules:begin' "$md")" 1
eq "claude: mcp add ran exactly once across two runs" "$(count 'claude mcp add' "$STUB_LOG")" 1
eq "claude: plugin install ran exactly once across two runs" "$(count 'claude plugin install' "$STUB_LOG")" 1
check "claude: second run says the plugin is unchanged" bash -c "printf '%s' \"\$1\" | grep -q 'unchanged: plugin fleet@fleet-kit'" _ "$out"
eq "claude: no extra backup on second run" "$(find "$h/.claude" -name 'CLAUDE.md.fleet-bak.*' | wc -l | tr -d ' ')" 1
eq "claude: second run leaves ~/.claude.json byte-identical" "$(cksum < "$h/.claude.json")" "$cjbefore"
eq "claude: no second ~/.claude.json backup" "$(find "$h" -maxdepth 1 -name '.claude.json.fleet-bak.*' | wc -l | tr -d ' ')" 1
check "claude: second run says the dialogs are already off" bash -c "printf '%s' \"\$1\" | grep -q 'unchanged: plugin install dialogs off'" _ "$out"
check "claude: second run reports unchanged" bash -c "printf '%s' \"\$1\" | grep -q unchanged" _ "$out"
# issue #540: a name in the environment no longer renames (FLEET_DECIDE=DESKX is still exported); --decide does
FLEET_DECIDE=DESKZ inst "$h" claude.sh --prefix "$h/.local" >/dev/null 2>&1
eq "claude: an env name that differs from rules.env renames nothing" "$(count 'DESKZ' "$fmd")" 0
inst "$h" claude.sh --prefix "$h/.local" --decide DESKY >/dev/null 2>&1
eq "claude: changed placeholder replaces the block (markers still once)" "$(count 'fleet-rules:begin' "$md")" 1
check "claude: re-rendered rules carry the new value" grep -q 'DESKY' "$fmd"
eq "claude: re-rendered rules dropped the old value" "$(count 'DESKX' "$fmd")" 0
eq "claude: the import line is unchanged by a new name" "$(blockof "$md")" "@~/.config/fleet/AGENTS.fleet.md"
check "claude: user text still preserved after replace" grep -q 'keep this line' "$md"

h=$(newhome claude-nojson)
umask 022  # #321 sets 077 for the file; under 077 the umask mode equals mktemp's 600 and this check can't fail
inst "$h" claude.sh --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "claude: install with no ~/.claude.json exits 0" "$rc" 0
eq "claude: a new file gets the umask mode, not mktemp's 600" "$(stat -c %a "$h/.claude/CLAUDE.md" 2>/dev/null || stat -f %Lp "$h/.claude/CLAUDE.md")" 644
umask 077
check "claude: a missing ~/.claude.json is created with both dialog keys" jq -e '. == {"lspRecommendationDisabled": true, "claudeCodeHints": {"disabled": true}}' "$h/.claude.json"
h=$(newhome claude-link); mkdir -p "$h/dot"
printf '{"keep": 1}\n' > "$h/dot/claude.json"; ln -s "$h/dot/claude.json" "$h/.claude.json"
inst "$h" claude.sh --prefix "$h/.local" >/dev/null 2>&1
check "claude: a symlinked ~/.claude.json stays a symlink" test -L "$h/.claude.json"
check "claude: the link target got both keys and kept its own" jq -e '.keep == 1 and .lspRecommendationDisabled == true and .claudeCodeHints.disabled == true' "$h/dot/claude.json"

h=$(newhome claude-dry); : > "$STUB_STATE/claude_mcp"
out=$(inst "$h" claude.sh --dry-run --mesh --trust "$proj" --prefix "$h/.local" 2>&1); rc=$?
eq "claude --dry-run exits 0" "$rc" 0
eq "claude --dry-run wrote nothing under HOME" "$(nfiles "$h")" 0
check "claude --dry-run prints would-write lines" bash -c "printf '%s' \"\$1\" | grep -q 'would write'" _ "$out"
check "claude --dry-run prints the mcp command" bash -c "printf '%s' \"\$1\" | grep -q 'would run: claude mcp add'" _ "$out"
eq "claude --dry-run did not run mcp add again" "$(count 'claude mcp add' "$STUB_LOG")" 1

# =========================================================== codex.sh
h=$(newhome codex-preserve)
cfg=$h/.codex/config.toml
mkdir -p "$h/.codex"
printf '# sample:begin\r\n[mcp_servers.sample]\r\ncommand = "sample"\r\nenabled = true\r\nstartup_timeout_sec = 1_000\r\n# sample:end' > "$cfg"
cp "$cfg" "$tmp/codex-original"
inst "$h" codex.sh --prefix "$h/.local" >/dev/null 2>&1
eq "#421: install into an existing Codex config exits 0" "$?" 0
bytes=$(wc -c < "$tmp/codex-original")
dd if="$cfg" of="$tmp/codex-prefix" bs=1 count="$bytes" 2>/dev/null
check "#421: install preserves the original bytes, including CRLF and the final marker" cmp -s "$tmp/codex-original" "$tmp/codex-prefix"
cp "$cfg" "$tmp/codex-installed"
inst "$h" codex.sh --prefix "$h/.local" >/dev/null 2>&1
check "#421: reinstall leaves config bytes identical" cmp -s "$tmp/codex-installed" "$cfg"
inst "$h" codex.sh --uninstall --dry-run >/dev/null 2>&1
eq "#421: Codex uninstall dry run exits 0" "$?" 0
check "#421: uninstall dry run leaves config bytes identical" cmp -s "$tmp/codex-installed" "$cfg"
inst "$h" codex.sh --uninstall >/dev/null 2>&1
eq "#421: Codex uninstall exits 0" "$?" 0
check "#421: uninstall restores the exact original config" cmp -s "$tmp/codex-original" "$cfg"

h=$(newhome codex-legacy)
cfg=$h/.codex/config.toml
mkdir -p "$h/.codex"
cat > "$cfg" <<'EOF'
developer_instructions = """
[mcp_servers.fleet]
command = "fiction"
# fleet-mcp:begin
"""
# sample:begin
[mcp_servers.sample]
command = "sample"
startup_timeout_sec = 1_000
# sample:end
EOF
cp "$cfg" "$tmp/codex-original"
cat >> "$cfg" <<'EOF'
[mcp_servers.fleet]
command = "python3"
args = ["/old-kit/lib/fleet_mesh.py", "serve"]
env_vars = ["FLEET_NAME"]
[mcp_servers.fleet.env]
FLEET_STATE = "/old-state"
EOF
python3 - "$cfg" "$tmp/codex-expected" "$ROOT" "$h" <<'PY'
from pathlib import Path
import sys

config, expected, root, home = sys.argv[1:]
Path(expected).write_bytes(Path(config).read_bytes()
    .replace(b"/old-kit/lib/", (root + "/lib/").encode())
    .replace(b"/old-state", (home + "/.local/state/fleet").encode())
    .replace(b'["FLEET_NAME"]', b'["FLEET_NAME", "FLEET_ROLE", "FLEET_DECIDE"]'))
PY
inst "$h" codex.sh >/dev/null 2>&1
eq "#421: upgrade of a legacy entry exits 0" "$?" 0
check "#421: upgrade changes the mesh path, state and forwarded identity in place" cmp -s "$cfg" "$tmp/codex-expected"
inst "$h" codex.sh --uninstall >/dev/null 2>&1
eq "#421: removal of a legacy entry exits 0" "$?" 0
check "#421: removal of a legacy entry keeps unrelated tables and multiline strings" cmp -s "$cfg" "$tmp/codex-original"

cat >> "$cfg" <<'EOF'
[mcp_servers.fleet]
command = "custom-server"
EOF
cp "$cfg" "$tmp/codex-custom"
out=$(inst "$h" codex.sh --uninstall 2>&1); rc=$?
eq "#421: uninstall refuses a user-defined Fleet entry" "$rc" 1
check "#421: uninstall leaves the user-defined entry byte-identical" cmp -s "$cfg" "$tmp/codex-custom"
: > "$STUB_STATE/codex_mcp"
: > "$STUB_LOG"

h=$(newhome codex)
out=$(inst "$h" codex.sh --trust "$proj" --prefix "$h/.local" 2>&1); rc=$?
eq "codex.sh first run exits 0" "$rc" 0
md=$h/.codex/AGENTS.md; cfg=$h/.codex/config.toml
eq "codex: begin marker once" "$(count 'fleet-rules:begin' "$md")" 1
eq "codex: end marker once" "$(count 'fleet-rules:end' "$md")" 1
check "codex: placeholder substituted" grep -q 'DESKX' "$md"
check "codex: config points to the current fleet mesh server" grep -Fxq "args = [\"$ROOT/lib/fleet_mesh.py\", \"serve\"]" "$cfg"
check "codex: config sets the default fleet state" grep -Fxq "FLEET_STATE = \"$h/.local/state/fleet\"" "$cfg"
eq "codex: env_vars forwarded once" "$(count 'env_vars = ["FLEET_NAME", "FLEET_ROLE", "FLEET_DECIDE"]' "$cfg")" 1
check "codex: env_vars sits under [mcp_servers.fleet]" bash -c "awk '/^\\[/{s=(\$0==\"[mcp_servers.fleet]\")} s&&/env_vars/{f=1} END{exit !f}' \"\$1\"" _ "$cfg"
eq "codex: trust header once" "$(count "[projects.\"$projreal\"]" "$cfg")" 1
check "codex: trust_level trusted written" grep -q 'trust_level = "trusted"' "$cfg"
eq "codex: bin/fleet symlink" "$(readlink "$h/.local/bin/fleet")" "$ROOT/bin/fleet"
eq "codex: bin/tafk symlink (fleet under a second name)" "$(readlink "$h/.local/bin/tafk")" "$ROOT/bin/tafk"
# issue #175: codex profiles have no deny list; an execpolicy rule in $CODEX_HOME/rules fences outbox send (#503: approve stays open, a codex DECIDE needs it)
xr=$h/.codex/rules/fleet-outbox.rules
check "#175 codex: rules/fleet-outbox.rules written" test -f "$xr"
check "#175 codex: the rules name the kit's bin/fleet and the prefix link as host executables" grep -qF "host_executable(name = \"fleet\", paths = [\"$ROOT/bin/fleet\", \"$h/.local/bin/fleet\"])" "$xr"
check "#175 codex: the rules name bin/tafk too" grep -qF "host_executable(name = \"tafk\", paths = [\"$ROOT/bin/tafk\", \"$h/.local/bin/tafk\"])" "$xr"
if [ -n "$REAL_CODEX" ]; then # the real codex parses the file and gives the decision a lane's tool call would get
  xdec() { CODEX_HOME=$h/.codex "$REAL_CODEX" execpolicy check --resolve-host-executables -r "$xr" -- "$@" 2>/dev/null | jq -r '.decision // "none"'; }
  for v in send; do
    eq "#175 codex execpolicy: fleet outbox $v is forbidden" "$(xdec fleet outbox "$v" m1)" forbidden
    eq "#175 codex execpolicy: tafk outbox $v is forbidden" "$(xdec tafk outbox "$v" m1)" forbidden
    eq "#175 codex execpolicy: $ROOT/bin/fleet outbox $v is forbidden" "$(xdec "$ROOT/bin/fleet" outbox "$v" m1)" forbidden
    eq "#175 codex execpolicy: the prefix bin/tafk outbox $v is forbidden" "$(xdec "$h/.local/bin/tafk" outbox "$v" m1)" forbidden
  done
  for v in preview approve mark-sent; do
    eq "#503 codex execpolicy: fleet outbox $v is not matched (the live desk check decides)" "$(xdec fleet outbox "$v" m1)" none
  done
  eq "#175 codex execpolicy control: fleet outbox add is not matched" "$(xdec fleet outbox add m1 --chat c)" none
  eq "#175 codex execpolicy control: fleet outbox ls is not matched" "$(xdec fleet outbox ls)" none
  eq "#175 codex execpolicy control: fleet send (peer message) is not matched" "$(xdec fleet send ROUTE hi)" none
else
  echo "SKIP #175 codex execpolicy checks (no codex on PATH)"
fi
before=$(cksum < "$cfg")
inst "$h" codex.sh --trust "$proj" --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "codex.sh second run exits 0" "$rc" 0
eq "codex: second run leaves config.toml byte-identical" "$(cksum < "$cfg")" "$before"
eq "codex: markers once after second run" "$(count 'fleet-rules:begin' "$md")" 1
eq "codex: CLI did not rewrite config across two installs" "$(count 'codex mcp add' "$STUB_LOG")" 0
eq "codex: env_vars still once after second run" "$(count 'env_vars = ["FLEET_NAME", "FLEET_ROLE", "FLEET_DECIDE"]' "$cfg")" 1
eq "codex: trust header still once after second run" "$(count "[projects.\"$projreal\"]" "$cfg")" 1

h=$(newhome codex-dry)
: > "$STUB_STATE/codex_mcp"
out=$(inst "$h" codex.sh --dry-run --trust "$proj" --prefix "$h/.local" 2>&1); rc=$?
eq "codex --dry-run exits 0" "$rc" 0
eq "codex --dry-run wrote nothing under HOME" "$(nfiles "$h")" 0
check "codex --dry-run prints the config edit" bash -c "printf '%s' \"\$1\" | grep -q 'would write: Codex fleet MCP entry'" _ "$out"
eq "codex --dry-run did not run mcp add" "$(count 'codex mcp add' "$STUB_LOG")" 0

# =========================================================== opencode.sh
h=$(newhome opencode)
out=$(inst "$h" opencode.sh --bypass --prefix "$h/.local" 2>&1); rc=$?
eq "opencode.sh first run exits 0" "$rc" 0
cdir=$h/.config/opencode; pdir=$h/.local/share/opencode-goal-pro-max-complete-plugin; cpdir=$h/.local/share/opencode-compact-at-token-limit
check "opencode: git clone pinned to v1.6.0 from the plugin repo (OpenCode 2 support, #801)" grep -qF "git clone --depth 1 --branch v1.6.0 https://github.com/sblattj/opencode-goal-pro-max-complete-plugin $pdir" "$STUB_LOG"
# One compactor: the compact plugin owns forced compaction, the goal plugin's compactAtTokens is 0.
# goal-plugin.js (v1.5.3 on) forcedCompactionAllowed needs compactAtTokens > 0; plugin options seed every goal.
ONE_COMPACTOR='[.plugin[] | if type == "array" then . else [., {}] end
  | if (.[0] | test("opencode-goal-pro-max-complete-plugin")) then (.[1].compactAtTokens // 200000) != 0
    elif (.[0] | test("opencode-compact-at-token-limit")) then ((.[1].limit // 175000) | tostring) != "0"
    else false end | select(.)] | length == 1'
check "opencode: opencode.json lists the plugin once" jq -e --arg p "file://$pdir" '[.plugin[] | select(. == $p or (type == "array" and .[0] == $p))] | length == 1' "$cdir/opencode.json"
check "opencode: goal plugin entry turns its own forced compaction off" jq -e --arg p "file://$pdir" '.plugin[0] == [$p, {"compactAtTokens":0}]' "$cdir/opencode.json"
check "opencode: exactly one compactor is active in opencode.json" jq -e "$ONE_COMPACTOR" "$cdir/opencode.json"
check "opencode: compact plugin cloned at v0.1.2 from its repo" grep -qF "git clone --depth 1 --branch v0.1.2 https://github.com/sblattj/opencode-compact-at-token-limit $cpdir" "$STUB_LOG"
check "opencode: opencode.json lists the compact plugin once, after the goal plugin, with the default limit as an option" jq -e --arg g "file://$pdir" --arg c "file://$cpdir" '.plugin == [[$g, {"compactAtTokens":0}], [$c, {"limit":175000}]]' "$cdir/opencode.json"
check "opencode: tui.json does not list the compact plugin (server plugin only)" jq -e --arg c "file://$cpdir" '(.plugin | index($c)) == null' "$cdir/tui.json"
check "opencode: tui.json lists the plugin once, as a plain entry" jq -e --arg p "file://$pdir" '.plugin == [$p]' "$cdir/tui.json"
check "opencode: mcp.fleet entry is local, enabled, runs fleet_mesh.py serve" jq -e --arg m "$ROOT/lib/fleet_mesh.py" '.mcp.fleet == {"type":"local","command":["python3",$m,"serve"],"enabled":true}' "$cdir/opencode.json"
check "opencode: --bypass sets autoupdate false and unattended permission map denying question/plan tools" jq -e '.autoupdate == false and .permission["*"] == "allow" and .permission.external_directory == "allow" and .permission.doom_loop == "allow" and .permission.question == "deny" and .permission.plan_enter == "deny" and .permission.plan_exit == "deny"' "$cdir/opencode.json"
check "opencode: kv.json disables go upsell and rate-limit modals" jq -e '.go_upsell_dont_show == true and .go_upsell_account_rate_limit_dont_show == true' "$h/.local/state/opencode/kv.json"
# #801: OpenCode v1 knows /goal only from this entry; without it a session command call for goal fails, so #794's arm can't
check "opencode: opencode.json has the goal plugin's /goal command" jq -e '.command.goal == {"description":"Set a session-scoped goal and auto-continue until complete.","template":"$ARGUMENTS","agent":"build"}' "$cdir/opencode.json"
check "opencode: mcp.fleet-probe entry runs fleet_probe.py serve" jq -e --arg p "$ROOT/lib/fleet_probe.py" '.mcp["fleet-probe"] == {"type":"local","command":["python3",$p,"serve"],"enabled":true}' "$cdir/opencode.json"
check "opencode: fleet-probe tools off by default, on only in agent fleet-probe" jq -e '.tools["fleet-probe_*"] == false and .agent["fleet-probe"].tools["fleet-probe_*"] == true and (.agent["fleet-worker"].tools // {} | has("fleet-probe_*") | not)' "$cdir/opencode.json"
check "opencode: agent fleet-probe denies bash and edit, all other tools off" jq -e '.agent["fleet-probe"] | .tools["*"] == false and .tools.bash == false and .tools.write == false and .tools.edit == false and .permission.bash == {"*":"deny"} and .permission.edit == "deny"' "$cdir/opencode.json"
check "opencode: control: agent fleet-worker does not deny bash" jq -e '.agent["fleet-worker"].tools.bash != false' "$cdir/opencode.json"
# the global tools deny is overridden by permission "allow" (last match wins), so each agent but fleet-probe denies
# fleet-probe_* in its own permission; a live opencode 1.19 run showed the worker offered all 8 verbs without it
nroles=$(ls "$ROOT"/roles/*.opencode.json | grep -Evc '/(probe|watch|learn|listen|browse)\.opencode\.json$')  # every role but probe and the desks 1.0 retired (#653)
check "opencode: every fleet agent but fleet-probe denies fleet-probe_* itself" jq -e --argjson n "$nroles" '[.agent | to_entries[] | select(.key | startswith("fleet-")) | select(.key != "fleet-probe") | .value.permission["fleet-probe_*"]] | length == $n and $n >= 6 and all(. == "deny")' "$cdir/opencode.json"
check "opencode: built-in build, plan and general deny fleet-probe_*" jq -e '[.agent.build, .agent.plan, .agent.general | .permission["fleet-probe_*"]] == ["deny","deny","deny"]' "$cdir/opencode.json"
check "opencode: control: agent fleet-probe does not deny its own verbs" jq -e '.agent["fleet-probe"].permission | has("fleet-probe_*") | not' "$cdir/opencode.json"
check "opencode: the worker keeps its bash deny map next to the probe deny" jq -e '.agent["fleet-worker"].permission.bash["fleet park*"] == "deny"' "$cdir/opencode.json"
# a lanes-scope refresh leaves nothing for a second one to write: the 1.0 migration's install-refresh step runs the refresh,
# then checks with --dry-run, and the dry run's per-agent edits used to drop the probe deny, so each role agent read as
# changed forever and the migration stopped there. A copy of the home, so the checks below see the global-scope install.
hl=$(newhome opencode-lanes); cp -R "$h/." "$hl/"
inst "$hl" rules.sh refresh --rules-scope lanes --cli opencode >/dev/null 2>&1; eq "opencode lanes: the refresh exits 0" "$?" 0
out=$(inst "$hl" rules.sh refresh --dry-run --cli opencode 2>&1)
eq "opencode lanes: a dry-run refresh after it has no role agent left to write" "$(printf '%s\n' "$out" | grep -c 'would write: opencode agent')" 0
check "opencode lanes: control: the dry run did look at the role agents" bash -c "printf '%s' \"\$1\" | grep -q 'unchanged: opencode agent fleet-route'" _ "$out"
check "opencode: instructions lists the rendered AGENTS.fleet.md once" jq -e --arg f "$h/.config/fleet/AGENTS.fleet.md" '[.instructions[] | select(. == $f)] | length == 1' "$cdir/opencode.json"
check "opencode: the listed AGENTS.fleet.md exists and names AUTH" grep -q AUTH "$h/.config/fleet/AGENTS.fleet.md"
eq "opencode: no inline rules block in AGENTS.md" "$(count 'fleet-rules:begin' "$cdir/AGENTS.md")" 0
eq "opencode: bin/fleet-goal symlink" "$(readlink "$h/.local/bin/fleet-goal")" "$ROOT/bin/fleet-goal"
eq "opencode: bin/tafk symlink (fleet under a second name)" "$(readlink "$h/.local/bin/tafk")" "$ROOT/bin/tafk"
before=$(cksum < "$cdir/opencode.json")
inst "$h" opencode.sh --bypass --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "opencode.sh second run exits 0" "$rc" 0
eq "opencode: second run leaves opencode.json byte-identical" "$(cksum < "$cdir/opencode.json")" "$before"
check "opencode: plugin array still has two entries" jq -e '.plugin | length == 2' "$cdir/opencode.json"
eq "opencode: git clone ran exactly twice (goal + compact) across two runs" "$(count 'git clone' "$STUB_LOG")" 2
hg=$(newhome opencode-owngoal); mkdir -p "$hg/.config/opencode"
echo '{"command":{"goal":{"template":"mine $ARGUMENTS","agent":"plan"}}}' > "$hg/.config/opencode/opencode.json"
inst "$hg" opencode.sh --prefix "$hg/.local" >/dev/null 2>&1; eq "opencode: install over a user's own /goal command exits 0" "$?" 0
check "opencode: a /goal command the user already has is kept as it is" jq -e '.command.goal == {"template":"mine $ARGUMENTS","agent":"plan"}' "$hg/.config/opencode/opencode.json"
out=$(inst "$h" opencode.sh --bypass --prefix "$h/.local" 2>&1)
check "opencode: a rerun says the compact plugin is unchanged" bash -c "printf '%s' \"\$1\" | grep -q 'unchanged: compact plugin already cloned'" _ "$out"
check "opencode: instructions entry still once after second run" jq -e --arg f "$h/.config/fleet/AGENTS.fleet.md" '[.instructions[] | select(. == $f)] | length == 1' "$cdir/opencode.json"
# #801: a box cloned at the old pin moves to the new one on the next install; a clone with local changes is left alone
: > "$STUB_LOG"
out=$(STUB_GOAL_TAG=v1.5.3 inst "$h" opencode.sh --bypass --prefix "$h/.local" 2>&1); rc=$?
eq "opencode: a rerun over an old goal plugin clone exits 0" "$rc" 0
check "opencode: the old clone fetches the pinned tag" grep -qF "git -C $pdir fetch --depth 1 origin tag v1.6.0" "$STUB_LOG"
check "opencode: the old clone checks out the pinned tag" grep -qF "git -C $pdir -c advice.detachedHead=false checkout --quiet v1.6.0" "$STUB_LOG"
check "opencode: the update is reported" bash -c "printf '%s' \"\$1\" | grep -qF 'updated: goal plugin v1.5.3 -> v1.6.0'" _ "$out"
eq "opencode: the compact plugin at its pin is not fetched" "$(count "git -C $cpdir fetch" "$STUB_LOG")" 0
: > "$STUB_LOG"
out=$(STUB_GOAL_TAG=v1.5.3 STUB_DIRTY=' M dist/goal-plugin.js' inst "$h" opencode.sh --bypass --prefix "$h/.local" 2>&1); rc=$?
eq "opencode: a rerun over a changed old clone exits 0" "$rc" 0
eq "opencode: a changed clone is not checked out" "$(count "checkout" "$STUB_LOG")" 0
check "opencode: a changed clone is reported" bash -c "printf '%s' \"\$1\" | grep -qF 'has local changes'" _ "$out"
: > "$STUB_LOG"
out=$(inst "$h" opencode.sh --bypass --prefix "$h/.local" 2>&1)
eq "control: a clone at the pin is not fetched" "$(count "fetch" "$STUB_LOG")" 0
check "control: a clone at the pin says unchanged" bash -c "printf '%s' \"\$1\" | grep -q 'unchanged: goal plugin already cloned'" _ "$out"

h=$(newhome opencode-nobypass)
printf '{"theme":"x","plugin":["other"]}\n' > /dev/null
mkdir -p "$h/.config/opencode"; printf '{"theme":"x","plugin":["other"],"agent":{"mine":{"description":"u","permission":"ask"}}}\n' > "$h/.config/opencode/opencode.json"
FLEET_OC_GOAL_PLUGIN_REF=v9.9.9 FLEET_OC_GOAL_PLUGIN_URL=https://example.invalid/p.git FLEET_OC_COMPACT_PLUGIN_REF=v8.8.8 FLEET_OC_COMPACT_PLUGIN_URL=https://example.invalid/c.git inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "opencode (no --bypass, env overrides) exits 0" "$rc" 0
check "opencode: no permission key without --bypass" jq -e 'has("permission") | not' "$h/.config/opencode/opencode.json"
check "opencode: a user agent's string permission becomes {*: it} plus the probe deny" jq -e '.agent.mine == {"description":"u","permission":{"*":"ask","fleet-probe_*":"deny"}}' "$h/.config/opencode/opencode.json"
check "opencode: existing keys preserved, plugin appended" jq -e '.theme == "x" and .plugin[0] == "other" and (.plugin | length) == 3' "$h/.config/opencode/opencode.json"
check "opencode: ref and url overrides honored" grep -qF "git clone --depth 1 --branch v9.9.9 https://example.invalid/p.git" "$STUB_LOG"
check "opencode: compact ref and url overrides honored" grep -qF "git clone --depth 1 --branch v8.8.8 https://example.invalid/c.git" "$STUB_LOG"

h_xdg=$(newhome opencode-xdg)
INST_XDG_CONFIG_HOME="$h_xdg/custom-cfg" INST_XDG_STATE_HOME="$h_xdg/custom-state" inst "$h_xdg" opencode.sh --prefix "$h_xdg/.local" >/dev/null 2>&1; rc=$?
eq "opencode (XDG_CONFIG_HOME + XDG_STATE_HOME) exits 0" "$rc" 0
check "opencode: XDG_CONFIG_HOME honored without FLEET_OC_CONFIG_DIR" test -f "$h_xdg/custom-cfg/opencode/opencode.json"
check "opencode: XDG_STATE_HOME honored for kv.json" jq -e '.go_upsell_dont_show == true' "$h_xdg/custom-state/opencode/kv.json"

# FLEET_OC_COMPACT_LIMIT writes the tuple form [ref, {limit}] in place of the plain entry
h=$(newhome opencode-limit); oj=$h/.config/opencode/opencode.json; cref=file://$h/.local/share/opencode-compact-at-token-limit
inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1
FLEET_OC_COMPACT_LIMIT=5k inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "opencode (FLEET_OC_COMPACT_LIMIT=5k) exits 0" "$rc" 0
check "opencode: limit replaces the default in the same slot" jq -e --arg c "$cref" '(.plugin | length) == 2 and .plugin[1] == [$c, {"limit":"5k"}]' "$oj"
check "opencode (limit 5k): exactly one compactor is active" jq -e "$ONE_COMPACTOR" "$oj"
before=$(cksum < "$oj")
FLEET_OC_COMPACT_LIMIT=5k inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1
eq "opencode: same limit again leaves opencode.json byte-identical" "$(cksum < "$oj")" "$before"
FLEET_OC_COMPACT_LIMIT=150000 inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1
check "opencode: a new numeric limit replaces the tuple in place, as a number" jq -e --arg c "$cref" '(.plugin | length) == 2 and .plugin[1] == [$c, {"limit":150000}]' "$oj"
inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1
check "opencode: no FLEET_OC_COMPACT_LIMIT keeps an existing tuple" jq -e --arg c "$cref" '.plugin[1] == [$c, {"limit":150000}]' "$oj"
before=$(cksum < "$oj")
out=$(FLEET_OC_COMPACT_LIMIT=lots inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
eq "opencode: invalid FLEET_OC_COMPACT_LIMIT exits 1" "$rc" 1
check "opencode: invalid limit names the variable" bash -c "printf '%s' \"\$1\" | grep -q 'FLEET_OC_COMPACT_LIMIT'" _ "$out"
eq "opencode: invalid limit left opencode.json alone" "$(cksum < "$oj")" "$before"
FLEET_OC_COMPACT_LIMIT=0 inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1
check "opencode: FLEET_OC_COMPACT_LIMIT=0 turns forced compaction off in both plugins" jq -e --arg c "$cref" '.plugin[1] == [$c, {"limit":0}] and .plugin[0][1].compactAtTokens == 0' "$oj"

# an older install (plain entries) or a hand-made goal tuple: options kept, goal compaction forced off,
# compact limit written, so OPENCODE_COMPACT_AT_TOKENS in the tmux server env never decides the limit
h=$(newhome opencode-upgrade); oj=$h/.config/opencode/opencode.json
g=file://$h/.local/share/opencode-goal-pro-max-complete-plugin; c=file://$h/.local/share/opencode-compact-at-token-limit
mkdir -p "$h/.config/opencode"
jq -n --arg g "$g" --arg c "$c" '{plugin: [[$g, {"maxTurns":5, "compactAtTokens":150000}], $c]}' > "$oj"
inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "opencode (upgrade) exits 0" "$rc" 0
check "opencode (upgrade): goal tuple keeps its options and gets compactAtTokens 0" jq -e --arg g "$g" '.plugin[0] == [$g, {"maxTurns":5, "compactAtTokens":0}]' "$oj"
check "opencode (upgrade): plain compact entry gets the default limit option" jq -e --arg c "$c" '.plugin[1] == [$c, {"limit":175000}] and (.plugin | length) == 2' "$oj"
check "opencode (upgrade): exactly one compactor is active" jq -e "$ONE_COMPACTOR" "$oj"
jq -n --arg g "$g" --arg c "$c" '{plugin: [$g, $c]}' > "$oj"
check "control: the old plain-entry config has two compactors (the check can fail)" bash -c '! jq -e "$1" "$2"' _ "$ONE_COMPACTOR" "$oj"

# plugin dir filled by the plugin's own installer (package.json, no .git): reuse it, never clone over it
h=$(newhome opencode-preinst)
mkdir -p "$h/.local/share/opencode-goal-pro-max-complete-plugin"; echo '{}' > "$h/.local/share/opencode-goal-pro-max-complete-plugin/package.json"
mkdir -p "$h/.local/share/opencode-compact-at-token-limit"; echo '{}' > "$h/.local/share/opencode-compact-at-token-limit/package.json"
n=$(count 'git clone' "$STUB_LOG")
out=$(inst "$h" opencode.sh --bypass --prefix "$h/.local" 2>&1); rc=$?
eq "opencode (pre-installed plugin dir) exits 0" "$rc" 0
eq "opencode (pre-installed plugin dir) ran no git clone" "$(count 'git clone' "$STUB_LOG")" "$n"
check "opencode (pre-installed plugin dir) says already installed" bash -c "printf '%s' \"\$1\" | grep -q 'already installed'" _ "$out"
check "opencode (pre-installed plugin dir) says the compact plugin is already installed" bash -c "printf '%s' \"\$1\" | grep -q 'unchanged: compact plugin already installed'" _ "$out"
check "opencode (pre-installed plugin dir) still lists both plugins" jq -e '.plugin | length == 2' "$h/.config/opencode/opencode.json"
# non-empty dir with no plugin: fail loud, no clone
h=$(newhome opencode-junk)
mkdir -p "$h/.local/share/opencode-goal-pro-max-complete-plugin"; echo x > "$h/.local/share/opencode-goal-pro-max-complete-plugin/junk"
out=$(inst "$h" opencode.sh --bypass --prefix "$h/.local" 2>&1); rc=$?
eq "opencode (junk plugin dir) exits 1" "$rc" 1
check "opencode (junk plugin dir) names the dir" bash -c "printf '%s' \"\$1\" | grep -q 'holds no plugin'" _ "$out"
eq "opencode (junk plugin dir) ran no git clone" "$(count 'git clone' "$STUB_LOG")" "$n"
h=$(newhome opencode-junk-compact)
mkdir -p "$h/.local/share/opencode-compact-at-token-limit"; echo x > "$h/.local/share/opencode-compact-at-token-limit/junk"
n=$(count 'git clone' "$STUB_LOG")
out=$(inst "$h" opencode.sh --bypass --prefix "$h/.local" 2>&1); rc=$?
eq "opencode (junk compact plugin dir) exits 1" "$rc" 1
check "opencode (junk compact plugin dir) names the dir" bash -c "printf '%s' \"\$1\" | grep -q 'opencode-compact-at-token-limit exists, is not empty and holds no plugin'" _ "$out"
eq "opencode (junk compact plugin dir) cloned only the goal plugin" "$(count 'git clone' "$STUB_LOG")" "$((n + 1))"

h=$(newhome opencode-dry)
n=$(count 'git clone' "$STUB_LOG")
out=$(inst "$h" opencode.sh --dry-run --bypass --prefix "$h/.local" 2>&1); rc=$?
eq "opencode --dry-run exits 0" "$rc" 0
eq "opencode --dry-run wrote nothing under HOME" "$(nfiles "$h")" 0
eq "opencode --dry-run ran no git clone" "$(count 'git clone' "$STUB_LOG")" "$n"
check "opencode --dry-run prints would-write lines" bash -c "printf '%s' \"\$1\" | grep -q 'would write'" _ "$out"
check "opencode --dry-run prints the compact plugin clone" bash -c "printf '%s' \"\$1\" | grep -q 'would run: git clone --depth 1 --branch v0.1.2 https://github.com/sblattj/opencode-compact-at-token-limit'" _ "$out"
out=$(inst "$h" opencode.sh --help 2>&1)
check "opencode --help names FLEET_OC_COMPACT_LIMIT" bash -c "printf '%s' \"\$1\" | grep -q 'FLEET_OC_COMPACT_LIMIT'" _ "$out"

# =========================================================== role installs (fixture roles dir)
roles=$tmp/roles; mkdir -p "$roles"
printf 'developer_instructions = "alpha role"\n' > "$roles/alpha.codex.toml"
printf 'developer_instructions = "beta role"\n[mcp_servers.fleet]\nenabled_tools = ["peer_send"]\n' > "$roles/beta.codex.toml"
printf '{"description":"alpha","prompt":"{file:./roles/alpha.md}","tools":{"write":false}}\n' > "$roles/alpha.opencode.json"
printf '{"description":"beta","prompt":"{file:./roles/beta.md}","permission":{"bash":{"fleet launch*":"deny"}}}\n' > "$roles/beta.opencode.json"
printf 'alpha prompt\n' > "$roles/alpha.md"; printf 'beta prompt\n' > "$roles/beta.md"

h=$(newhome roles-codex); empty=$tmp/emptyroles; mkdir -p "$empty"
out=$(FLEET_ROLES_DIR="$empty" inst "$h" codex.sh --prefix "$h/.local" 2>&1); rc=$?
eq "codex roles: no role files exits 0" "$rc" 0
check "codex roles: prints 'no role profiles found'" bash -c "printf '%s' \"\$1\" | grep -q 'no role profiles found'" _ "$out"
check "codex roles: no fleet-*.config.toml written when none exist" bash -c "! ls \"\$1\"/.codex/fleet-*.config.toml >/dev/null 2>&1" _ "$h"
out=$(FLEET_ROLES_DIR="$roles" inst "$h" codex.sh --prefix "$h/.local" 2>&1); rc=$?
eq "codex roles: with fixtures exits 0" "$rc" 0
check "codex roles: fleet-alpha.config.toml is a copy of the role file" cmp -s "$roles/alpha.codex.toml" "$h/.codex/fleet-alpha.config.toml"
check "codex roles: fleet-beta.config.toml is a copy of the role file" cmp -s "$roles/beta.codex.toml" "$h/.codex/fleet-beta.config.toml"
before=$(cat "$h/.codex/fleet-alpha.config.toml" "$h/.codex/fleet-beta.config.toml" | cksum)
out=$(FLEET_ROLES_DIR="$roles" inst "$h" codex.sh --prefix "$h/.local" 2>&1)
eq "codex roles: second run byte-identical" "$(cat "$h/.codex/fleet-alpha.config.toml" "$h/.codex/fleet-beta.config.toml" | cksum)" "$before"
eq "codex roles: no backup of an unchanged profile" "$(find "$h/.codex" -name 'fleet-*.fleet-bak.*' | wc -l | tr -d ' ')" 0
h=$(newhome roles-codex-home); mkdir -p "$tmp/chome"
INST_CODEX_HOME=$tmp/chome FLEET_ROLES_DIR="$roles" inst "$h" codex.sh --prefix "$h/.local" >/dev/null 2>&1
check "codex roles: CODEX_HOME is honored for profiles" test -f "$tmp/chome/fleet-alpha.config.toml"
check "codex: CODEX_HOME is honored for the rules block" grep -q 'fleet-rules:begin' "$tmp/chome/AGENTS.md"
check "codex: CODEX_HOME set, nothing written to HOME/.codex" test ! -e "$h/.codex"
INST_CODEX_HOME=$tmp/chome FLEET_ROLES_DIR="$roles" inst "$h" codex.sh --prefix "$h/.local" --trust "$proj" >/dev/null 2>&1
check "codex: CODEX_HOME is honored for --trust" grep -qF "[projects.\"$projreal\"]" "$tmp/chome/config.toml"
check "codex: CODEX_HOME set, --trust wrote nothing to HOME/.codex" test ! -e "$h/.codex"
h=$(newhome roles-codex-dry)
out=$(FLEET_ROLES_DIR="$roles" inst "$h" codex.sh --dry-run --prefix "$h/.local" 2>&1)
eq "codex roles: --dry-run wrote nothing under HOME" "$(nfiles "$h")" 0
check "codex roles: --dry-run says would write the profile" bash -c "printf '%s' \"\$1\" | grep -q 'would write: codex role profile fleet-alpha'" _ "$out"

h=$(newhome roles-oc)
out=$(FLEET_ROLES_DIR="$roles" inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
eq "opencode roles: first run exits 0" "$rc" 0
oj=$h/.config/opencode/opencode.json
check "opencode roles: agent fleet-alpha merged with absolute prompt path" jq -e --arg p "{file:$roles/alpha.md}" '.agent["fleet-alpha"].prompt == $p and .agent["fleet-alpha"].tools.write == false' "$oj"
check "opencode roles: agent fleet-beta merged" jq -e --arg p "{file:$roles/beta.md}" '.agent["fleet-beta"].prompt == $p and .agent["fleet-beta"].permission.bash["fleet launch*"] == "deny"' "$oj"
check "opencode roles: relative ./roles path is gone" bash -c "! grep -q '{file:./roles' \"\$1\"" _ "$oj"
check "opencode roles: mcp and plugin entries survive the merge" jq -e '.mcp.fleet.enabled == true and (.plugin | length) == 2' "$oj"
before=$(cksum < "$oj")
FLEET_ROLES_DIR="$roles" inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1
eq "opencode roles: second run byte-identical" "$(cksum < "$oj")" "$before"
# A custom XDG_CONFIG_HOME: opencode and the launcher (bin/fleet, oc_home) read $XDG_CONFIG_HOME/opencode, so the
# installer, the rules refresh and the uninstall all write there, and nothing lands in ~/.config/opencode.
h=$(newhome roles-oc-xdg); x=$h/xdg; ox=$x/opencode/opencode.json
out=$(INST_XDG_CONFIG_HOME="$x" FLEET_ROLES_DIR="$roles" inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
eq "opencode xdg: install exits 0" "$rc" 0
check "opencode xdg: role agents land in \$XDG_CONFIG_HOME/opencode" jq -e '.agent["fleet-alpha"] != null and .agent["fleet-beta"] != null' "$ox"
check "opencode xdg: nothing written to ~/.config/opencode" test ! -e "$h/.config/opencode"
# rules scope lanes re-renders the role agents (roles_refresh) and unlists the rules; back to global lists them again
( unset CODEX_HOME; export HOME="$h" XDG_CONFIG_HOME="$x" FLEET_ROLES_DIR="$roles"; FLEET_DECIDE= bash "$ROOT/install/rules.sh" refresh --rules-scope lanes >/dev/null 2>&1 )
eq "opencode xdg: rules refresh --rules-scope lanes exits 0" "$?" 0
check "opencode xdg: lanes scope re-renders the role agent in \$XDG_CONFIG_HOME/opencode" jq -e --arg p "{file:$roles/alpha.md}" '.agent["fleet-alpha"].prompt != $p' "$ox"
check "opencode xdg: lanes scope unlists the fleet rules from \$XDG_CONFIG_HOME/opencode" jq -e '[.instructions[]? | select(endswith("AGENTS.fleet.md"))] | length == 0' "$ox"
( unset CODEX_HOME; export HOME="$h" XDG_CONFIG_HOME="$x" FLEET_ROLES_DIR="$roles"; FLEET_DECIDE= bash "$ROOT/install/rules.sh" refresh --rules-scope global >/dev/null 2>&1 )
eq "opencode xdg: rules refresh --rules-scope global exits 0" "$?" 0
check "opencode xdg: global scope lists the fleet rules again in \$XDG_CONFIG_HOME/opencode" jq -e '[.instructions[]? | select(endswith("AGENTS.fleet.md"))] | length == 1' "$ox"
check "opencode xdg: the refreshes wrote nothing to ~/.config/opencode" test ! -e "$h/.config/opencode"
( unset CODEX_HOME; export HOME="$h" XDG_CONFIG_HOME="$x"; bash "$ROOT/install/rules.sh" uninstall >/dev/null 2>&1 )
eq "opencode xdg: rules uninstall exits 0" "$?" 0
check "opencode xdg: rules uninstall unlists the fleet rules from \$XDG_CONFIG_HOME/opencode" jq -e '[.instructions[]? | select(endswith("AGENTS.fleet.md"))] | length == 0' "$ox"
h=$(newhome roles-oc-dry)
FLEET_ROLES_DIR="$roles" inst "$h" opencode.sh --dry-run --prefix "$h/.local" >/dev/null 2>&1
eq "opencode roles: --dry-run wrote nothing under HOME" "$(nfiles "$h")" 0
h=$(newhome roles-oc-empty)
out=$(FLEET_ROLES_DIR="$empty" inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
eq "opencode roles: empty roles dir exits 0" "$rc" 0
check "opencode roles: empty roles dir adds no fleet-* agent" jq -e '(.agent // {}) | keys | map(select(startswith("fleet-"))) == []' "$h/.config/opencode/opencode.json"
check "opencode roles: empty roles dir still denies fleet-probe_* on build, plan and general" jq -e '.agent | keys == ["build","general","plan"] and all(.[]; .permission["fleet-probe_*"] == "deny")' "$h/.config/opencode/opencode.json"

# upgrade from v0.1.x: agents of renamed roles (desk/orchestrator/listener) point at deleted roles/*.md files,
# which makes OpenCode reject the whole config. The installer drops them and checks every {file:} it leaves.
h=$(newhome roles-oc-upgrade); oj=$h/.config/opencode/opencode.json; mkdir -p "$(dirname "$oj")"
gone=$tmp/oldcheckout/roles
printf '{"agent":{"fleet-desk":{"prompt":"{file:%s/desk.md}"},"fleet-orchestrator":{"prompt":"{file:%s/orchestrator.md}"},"fleet-listener":{"prompt":"{file:%s/listener.md}"},"mine":{"prompt":"{file:/nowhere/mine.md}"}}}\n' "$gone" "$gone" "$gone" > "$oj"
out=$(inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
eq "opencode upgrade: real roles dir over a v0.1.x config exits 0" "$rc" 0
check "opencode upgrade: retired agents fleet-desk/orchestrator/listener are gone" jq -e '.agent | has("fleet-desk") or has("fleet-orchestrator") or has("fleet-listener") | not' "$oj"
check "opencode upgrade: no prompt still points at desk.md" bash -c "! grep -q 'desk.md' \"\$1\"" _ "$oj"
check "opencode upgrade: the install says which agents it retired" bash -c "printf '%s' \"\$1\" | grep -q 'retired opencode agents fleet-desk, fleet-listener, fleet-orchestrator'" _ "$out"
check "opencode upgrade: new role agents decide/route/outbox point at existing files" jq -e --arg d "$ROOT/roles" '[.agent["fleet-decide","fleet-route","fleet-outbox"].prompt] == ["{file:\($d)/decide.md}","{file:\($d)/route.md}","{file:\($d)/outbox.md}"]' "$oj"
check "opencode upgrade: no agent for a retired 1.0 desk (issue #653)" jq -e '.agent | has("fleet-watch") or has("fleet-learn") or has("fleet-listen") or has("fleet-browse") | not' "$oj"
check "opencode upgrade: control: a non-fleet agent is left alone, even with a bad path" jq -e '.agent.mine.prompt == "{file:/nowhere/mine.md}"' "$oj"
check "opencode upgrade: the pre-upgrade config was backed up" bash -c "grep -l 'fleet-desk' \"\$1\".fleet-bak.* >/dev/null" _ "$oj"
before=$(cksum < "$oj")
out=$(inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
eq "opencode upgrade: a rerun exits 0" "$rc" 0
eq "opencode upgrade: a rerun is byte-identical" "$(cksum < "$oj")" "$before"
check "opencode upgrade: a rerun retires nothing" bash -c "! printf '%s' \"\$1\" | grep -q retired" _ "$out"
h=$(newhome roles-oc-upgrade-dry); oj=$h/.config/opencode/opencode.json; mkdir -p "$(dirname "$oj")"
printf '{"agent":{"fleet-desk":{"prompt":"{file:%s/desk.md}"}}}\n' "$gone" > "$oj"; before=$(cksum < "$oj")
out=$(inst "$h" opencode.sh --dry-run --prefix "$h/.local" 2>&1); rc=$?
eq "opencode upgrade --dry-run exits 0" "$rc" 0
eq "opencode upgrade --dry-run leaves the old config untouched" "$(cksum < "$oj")" "$before"
check "opencode upgrade --dry-run says it would retire fleet-desk" bash -c "printf '%s' \"\$1\" | grep -q 'would write: retired opencode agents fleet-desk'" _ "$out"
# fail loudly: a {file:} the installer would write that does not exist
badroles=$tmp/badroles; mkdir -p "$badroles"
printf '{"description":"gamma","prompt":"{file:./roles/gamma.md}"}\n' > "$badroles/gamma.opencode.json"
h=$(newhome roles-oc-badref)
out=$(FLEET_ROLES_DIR="$badroles" inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
check "opencode roles: a role prompt file that does not exist fails the install" test "$rc" -ne 0
check "opencode roles: the failure names the missing prompt file" bash -c "printf '%s' \"\$1\" | grep -q 'FAIL.*gamma.md does not exist'" _ "$out"
check "opencode roles: the bad agent was not written" bash -c "! jq -e '.agent[\"fleet-gamma\"]' \"\$1\" >/dev/null 2>&1" _ "$h/.config/opencode/opencode.json"
printf 'gamma prompt\n' > "$badroles/gamma.md"
out=$(FLEET_ROLES_DIR="$badroles" inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
eq "opencode roles: control: the same role with its prompt file present installs" "$rc" 0
# fail loudly: a fleet agent outside the retired list whose prompt file is gone
h=$(newhome roles-oc-leftover); oj=$h/.config/opencode/opencode.json; mkdir -p "$(dirname "$oj")"
printf '{"agent":{"fleet-old":{"prompt":"{file:%s/old.md}"}}}\n' "$gone" > "$oj"
out=$(FLEET_ROLES_DIR="$roles" inst "$h" opencode.sh --prefix "$h/.local" 2>&1); rc=$?
check "opencode roles: a fleet agent left with a missing {file:} fails the install" test "$rc" -ne 0
check "opencode roles: the failure names the agent and the path" bash -c "printf '%s' \"\$1\" | grep -qF 'agent fleet-old: {file:$gone/old.md}'" _ "$out"

# kiro, agy and codex keep one file per role: an upgrade retires the old names, other roles stay
h=$(newhome roles-retire); kd=$h/.kiro/agents; ad=$h/.gemini/config/agents; cd_=$h/.codex
mkdir -p "$kd" "$ad" "$cd_"
for r in desk orchestrator listener; do
  echo '{}' > "$kd/fleet-$r.json"; printf -- '---\nname: fleet-%s\n---\n' "$r" > "$ad/fleet-$r.md"; echo 'x = 1' > "$cd_/fleet-$r.config.toml"
done
echo '{"keep":1}' > "$kd/mine.json"
out=$(inst "$h" kiro.sh --dry-run --prefix "$h/.local" 2>&1)
check "kiro upgrade --dry-run says it would retire fleet-desk" bash -c "printf '%s' \"\$1\" | grep -q 'would retire: stale kiro agent fleet-desk'" _ "$out"
check "kiro upgrade --dry-run leaves fleet-desk.json in place" test -f "$kd/fleet-desk.json"
inst "$h" kiro.sh --prefix "$h/.local" >/dev/null 2>&1
inst "$h" agy.sh --prefix "$h/.local" >/dev/null 2>&1
inst "$h" codex.sh --prefix "$h/.local" >/dev/null 2>&1
for r in desk orchestrator listener; do
  check "kiro upgrade: fleet-$r.json retired" test ! -e "$kd/fleet-$r.json"
  check "agy upgrade: fleet-$r.md retired" test ! -e "$ad/fleet-$r.md"
  check "codex upgrade: fleet-$r.config.toml retired" test ! -e "$cd_/fleet-$r.config.toml"
done
eq "upgrade: every retired file kept as a .fleet-bak copy" "$(find "$kd" "$ad" "$cd_" -name 'fleet-desk*.fleet-bak.*' -o -name 'fleet-orchestrator*.fleet-bak.*' -o -name 'fleet-listener*.fleet-bak.*' | wc -l | tr -d ' ')" 9
check "kiro upgrade: control: fleet-decide.json installed" test -f "$kd/fleet-decide.json"
check "agy upgrade: control: fleet-route.md installed" test -f "$ad/fleet-route.md"
check "codex upgrade: control: fleet-outbox.config.toml installed" test -f "$cd_/fleet-outbox.config.toml"
check "codex upgrade: no fleet-watch.config.toml for the retired 1.0 desk (issue #653)" test ! -e "$cd_/fleet-watch.config.toml"
check "kiro upgrade: control: a non-fleet agent file is left alone" test -f "$kd/mine.json"

h=$(newhome roles-claude)
out=$(inst "$h" claude.sh --help 2>&1)
check "claude roles: --help says no role install is needed" bash -c "printf '%s' \"\$1\" | grep -q 'installs no role files'" _ "$out"
check "claude roles: the installer writes no fleet-* role files" bash -c "! find \"\$1\" -name 'fleet-*' | grep -q ." _ "$h"

# =========================================================== kiro.sh
h=$(newhome kiro); kh=$h/.kiro
mkdir -p "$kh/settings"
printf '{"chat.defaultModel":"keep-me"}\n' > "$kh/settings/cli.json"
printf '{"mcpServers":{"other":{"url":"http://127.0.0.1:1/mcp"}}}\n' > "$kh/settings/mcp.json"
out=$(inst "$h" kiro.sh --prefix "$h/.local" 2>&1); rc=$?
eq "kiro.sh first run exits 0" "$rc" 0
check "kiro: cli.json disables the trust-all confirmation, keeps other keys" jq -e '."chat.disableTrustAllConfirmation" == true and ."chat.defaultModel" == "keep-me"' "$kh/settings/cli.json"
check "kiro: the install prints the trust-all note" bash -c "printf '%s' \"\$1\" | grep -q 'chat.disableTrustAllConfirmation=true'" _ "$out"
check "kiro: the shared mesh leaves fleet_call to opt-in roles" jq -e --arg m "$ROOT/lib/fleet_mesh.py" '.mcpServers.fleet == {"command":"python3","args":[$m,"serve"]}' "$kh/settings/mcp.json"
check "kiro: the unrestricted worker has its own fleet_call server" jq -e --arg m "$ROOT/lib/fleet_mesh.py" '.mcpServers.fleet == {"command":"python3","args":[$m,"serve","--kiro"]}' "$kh/agents/fleet-worker.json"
check "kiro: the fleet-worker prompt explains how to reuse fleet_call" jq -e '.prompt | contains("Load fleet_call once with the resource ID tool::fleet::fleet_call")' "$kh/agents/fleet-worker.json"
check "kiro: existing mcp server preserved" jq -e '.mcpServers.other.url == "http://127.0.0.1:1/mcp"' "$kh/settings/mcp.json"
check "kiro: steering AGENTS.fleet.md says it extends the home rules" grep -q 'extend your home instructions' "$kh/steering/AGENTS.fleet.md"
eq "kiro: steering has no unreplaced placeholders" "$(count '{{' "$kh/steering/AGENTS.fleet.md")" 0
check "kiro: steering placeholder substituted" grep -q 'DESKY\|DESKX' "$kh/steering/AGENTS.fleet.md"
check "kiro: no old fleet-rules.md steering file" test ! -e "$kh/steering/fleet-rules.md"
for r in watch learn listen browse; do  # the desks 1.0 retired get no agent (#653)
  check "kiro: no fleet-$r agent for a retired desk" test ! -e "$kh/agents/fleet-$r.json"
done
for r in route decide auth worker; do
  af=$kh/agents/fleet-$r.json
  check "kiro: agent fleet-$r valid JSON named fleet-$r" jq -e --arg n "fleet-$r" '.name == $n and .tools == ["*"] and .includeMcpJson == true' "$af"
  g=/dev/null; [ "$r" = worker ] && g=$ROOT/roles/kiro-goal-workflow.txt  # the goal-workflow text: workers only
  check "kiro: fleet-$r prompt is exactly the role and fleet_call text (+ goal-workflow text for a worker)" jq -e \
    --rawfile p "$ROOT/roles/$r.md" --rawfile s "$ROOT/roles/kiro-fleet-call.txt" --rawfile g "$g" \
    '.prompt == ($p + $s + $g)' "$af"
done
check "kiro: the worker prompt says the goal workflow's step is the one actor (one-actor issue)" jq -e \
  '.prompt | contains("this main session does not act on the goal")' "$kh/agents/fleet-worker.json"
check "kiro: control: fleet-decide has no goal-workflow text" jq -e \
  '.prompt | contains("this main session does not act on the goal") | not' "$kh/agents/fleet-decide.json"
for r in worker decide auth; do
  for v in launch park stop reopen; do
    check "kiro: fleet-$r denies shell 'fleet $v*'" jq -e --arg g "fleet $v*" '[.permissions.rules[] | select(.capability=="shell" and .effect=="deny" and (.match | index($g)))] | length == 1' "$kh/agents/fleet-$r.json"
  done
done
for r in route decide auth; do
  check "kiro: fleet-$r denies fs_write **" jq -e '[.permissions.rules[] | select(.capability=="fs_write" and .effect=="deny" and .match == ["**"])] | length == 1' "$kh/agents/fleet-$r.json"
  check "kiro: fleet-$r denies git commit and git push" jq -e '([.permissions.rules[] | select(.capability=="shell" and .effect=="deny") | .match[]] | index("git commit*") != null and index("git push*") != null)' "$kh/agents/fleet-$r.json"
done
check "kiro: worker has no fs_write deny" jq -e '[.permissions.rules[] | select(.capability=="fs_write")] | length == 0' "$kh/agents/fleet-worker.json"
check "kiro: route does not deny fleet launch" jq -e '[.permissions.rules[].match[]] | index("fleet launch*") == null' "$kh/agents/fleet-route.json"
pf=$kh/agents/fleet-probe.json
check "kiro: agent fleet-probe: no shell or write tool, mcp.json not inherited" jq -e '.name == "fleet-probe" and .includeMcpJson == false and (.tools | index("*") == null and index("shell") == null and index("fs_write") == null)' "$pf"
check "kiro: agent fleet-probe carries only the fleet + fleet-probe servers" jq -e --arg m "$ROOT/lib/fleet_mesh.py" --arg p "$ROOT/lib/fleet_probe.py" '.mcpServers == {"fleet":{"command":"python3","args":[$m,"serve"]},"fleet-probe":{"command":"python3","args":[$p,"serve"]}}' "$pf"
check "kiro: agent fleet-probe prompt is the inline text of roles/probe.md" jq -e --rawfile t "$ROOT/roles/probe.md" '.prompt == $t' "$pf"
check "kiro: control: fleet-worker gets no fleet-probe server" jq -e '(.mcpServers // {}) | has("fleet-probe") | not' "$kh/agents/fleet-worker.json"
eq "kiro: bin/fleet symlink" "$(readlink "$h/.local/bin/fleet")" "$ROOT/bin/fleet"
eq "kiro: bin/tafk symlink (fleet under a second name)" "$(readlink "$h/.local/bin/tafk")" "$ROOT/bin/tafk"
# CONTROL: the deny assertion must fail on an agent whose deny rule was stripped
jq '.permissions.rules |= map(select((.match // []) | index("fleet park*") | not))' "$kh/agents/fleet-worker.json" > "$tmp/stripped-agent.json"
if jq -e '[.permissions.rules[] | select(.capability=="shell" and .effect=="deny" and (.match | index("fleet park*")))] | length == 1' "$tmp/stripped-agent.json" >/dev/null 2>&1; then fail "control: kiro deny assertion catches an agent missing the fleet park rule"; else pass "control: kiro deny assertion catches an agent missing the fleet park rule"; fi
sumbefore=$(cat "$kh/settings/cli.json" "$kh/settings/mcp.json" "$kh"/agents/fleet-*.json "$kh/steering/AGENTS.fleet.md" | cksum)
nbak=$(find "$kh" -name '*.fleet-bak.*' | wc -l | tr -d ' ')
eq "kiro: backups made for the two pre-existing settings files" "$nbak" 2
check "kiro: cli.json backup holds the original content" bash -c "grep -q 'keep-me' \"\$1\"/settings/cli.json.fleet-bak.* && ! grep -q disableTrust \"\$1\"/settings/cli.json.fleet-bak.*" _ "$kh"
out=$(inst "$h" kiro.sh --prefix "$h/.local" 2>&1); rc=$?
eq "kiro.sh second run exits 0" "$rc" 0
eq "kiro: second run leaves every file byte-identical" "$(cat "$kh/settings/cli.json" "$kh/settings/mcp.json" "$kh"/agents/fleet-*.json "$kh/steering/AGENTS.fleet.md" | cksum)" "$sumbefore"
eq "kiro: second run makes no extra backup" "$(find "$kh" -name '*.fleet-bak.*' | wc -l | tr -d ' ')" "$nbak"
check "kiro: second run reports no 'wrote:' lines" bash -c "! printf '%s' \"\$1\" | grep -q '^wrote:'" _ "$out"
eq "kiro: fleet server entry still once after second run" "$(jq '.mcpServers | keys | map(select(. == "fleet")) | length' "$kh/settings/mcp.json")" 1

h=$(newhome kiro-dry)
out=$(inst "$h" kiro.sh --dry-run --prefix "$h/.local" 2>&1); rc=$?
eq "kiro --dry-run exits 0" "$rc" 0
eq "kiro --dry-run wrote nothing under HOME" "$(nfiles "$h")" 0
check "kiro --dry-run prints would-write lines for agents and mcp" bash -c "printf '%s' \"\$1\" | grep -q 'would write: kiro agent fleet-worker' && printf '%s' \"\$1\" | grep -q 'would write: fleet MCP in kiro mcp.json'" _ "$out"

h=$(newhome kiro-home); mkdir -p "$tmp/khome"
INST_KIRO_HOME=$tmp/khome inst "$h" kiro.sh --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "kiro (KIRO_HOME set) exits 0" "$rc" 0
check "kiro: KIRO_HOME is honored for agents, mcp, cli.json and steering" bash -c "test -f \"\$1\"/agents/fleet-worker.json && test -f \"\$1\"/settings/mcp.json && test -f \"\$1\"/settings/cli.json && test -f \"\$1\"/steering/AGENTS.fleet.md" _ "$tmp/khome"
check "kiro: KIRO_HOME set, nothing written to HOME/.kiro" test ! -e "$h/.kiro"

h=$(newhome kiro-jsonc); mkdir -p "$h/.kiro/settings"
printf '{\n  // comment\n  "mcpServers": {}\n}\n' > "$h/.kiro/settings/mcp.json"
before=$(cksum < "$h/.kiro/settings/mcp.json")
out=$(inst "$h" kiro.sh --prefix "$h/.local" 2>&1); rc=$?
eq "kiro (JSONC mcp.json) exits 1" "$rc" 1
check "kiro (JSONC mcp.json) says it is not plain JSON" bash -c "printf '%s' \"\$1\" | grep -q 'not plain JSON'" _ "$out"
eq "kiro (JSONC mcp.json) left untouched" "$(cksum < "$h/.kiro/settings/mcp.json")" "$before"

h=$(newhome kiro-roles-fixture)
fx=$tmp/kiroroles; mkdir -p "$fx"
printf '{"name":"x","description":"gamma","tools":["*"],"permissions":{"rules":[]}}\n' > "$fx/gamma.kiro.json"
printf 'Gamma "role" text\nline two\n' > "$fx/gamma.md"
printf '{"tools":["@fleet/peer_inbox","@fleet/fleet_call"],"includeMcpJson":true}\n' > "$fx/limited.kiro.json"
printf 'Limited role\n' > "$fx/limited.md"
FLEET_ROLES_DIR="$fx" inst "$h" kiro.sh --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "kiro roles (fixture dir) exits 0" "$rc" 0
check "kiro roles: fixture prompt is exactly the role and fleet_call text" jq -e \
  --rawfile p "$fx/gamma.md" --rawfile s "$ROOT/roles/kiro-fleet-call.txt" \
  '.name == "fleet-gamma" and .prompt == ($p + $s)' "$h/.kiro/agents/fleet-gamma.json"
check "kiro roles: restricted role cannot list, describe or call the shared wrapper" env HOME="$h" FLEET_STATE="$h/state" FLEET_TMUX_SOCKET=insttest-$$ python3 - "$h/.kiro" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

home = Path(sys.argv[1])
agent = json.loads((home / 'agents/fleet-limited.json').read_text())
assert agent['prompt'] == 'Limited role\n'
shared = json.loads((home / 'settings/mcp.json').read_text())['mcpServers']
server = agent.get('mcpServers', {}).get('fleet', shared['fleet'])
requests = ['{"id":1,"method":"tools/list"}']
for describe in (True, False):
    requests.append(json.dumps({'id': len(requests) + 1, 'method': 'tools/call', 'params': {
        'name': 'fleet_call', 'arguments': {'operation': 'peer_list', 'describe': describe},
    }}))
out = subprocess.run([server['command'], *server['args']], input='\n'.join(requests) + '\n',
                     text=True, capture_output=True, check=True, timeout=5)
listed, describe, call = [json.loads(line)['result'] for line in out.stdout.splitlines()]
names = {tool['name'] for tool in listed['tools']}
assert 'peer_inbox' in names and 'fleet_call' not in names
assert describe['isError'] and call['isError']
PY
rm -f "$fx/gamma.md"; h=$(newhome kiro-roles-nomd)
out=$(FLEET_ROLES_DIR="$fx" inst "$h" kiro.sh --prefix "$h/.local" 2>&1); rc=$?
eq "kiro roles: a role json without its .md fails" "$rc" 1

# =========================================================== agy.sh
# agy on PATH is a stub that only handles `mcp add` (writes $HOME/.gemini/config/mcp_config.json like agy 1.5.13)
cat > "$stubs/agy" <<'EOF'
#!/usr/bin/env bash
echo "agy $*" >> "$STUB_LOG"
if [ "${1:-}" = mcp ] && [ "${2:-}" = add ]; then
  shift 2; n=$1; c=$2; shift 2; f=$HOME/.gemini/config/mcp_config.json; mkdir -p "$(dirname "$f")"
  [ -s "$f" ] || echo '{}' > "$f"
  jq --arg n "$n" --arg c "$c" --args '.mcpServers[$n] = {command:$c,args:$ARGS.positional,disabled:false}' "$@" < "$f" > "$f.t" && mv "$f.t" "$f"
  exit 0
fi
exit 0
EOF
chmod +x "$stubs/agy"
h=$(newhome agy); ah=$h/.gemini; mkdir -p "$ah/config" "$h/proj"
printf '{"mcpServers":{"other":{"serverUrl":"http://127.0.0.1:1/mcp"}}}\n' > "$ah/config/mcp_config.json"
out=$(inst "$h" agy.sh --prefix "$h/.local" --trust "$h/proj" 2>&1); rc=$?
eq "agy.sh first run exits 0" "$rc" 0
check "agy: fleet MCP added via agy mcp add" grep -q "^agy mcp add fleet python3 $ROOT/lib/fleet_mesh.py serve" "$STUB_LOG"
check "agy: mcp_config.json fleet server is python3 <repo>/lib/fleet_mesh.py serve" jq -e --arg m "$ROOT/lib/fleet_mesh.py" '.mcpServers.fleet.command == "python3" and .mcpServers.fleet.args == [$m,"serve"]' "$ah/config/mcp_config.json"
check "agy: existing mcp server preserved" jq -e '.mcpServers.other.serverUrl == "http://127.0.0.1:1/mcp"' "$ah/config/mcp_config.json"
eq "agy: rules file starts with always_on frontmatter" "$(head -3 "$ah/config/rules/fleet-rules.md" | tr '\n' '|')" "---|trigger: always_on|---|"
eq "agy: rules have no unreplaced placeholders" "$(count '{{' "$ah/config/rules/fleet-rules.md")" 0
for r in watch learn listen browse; do  # the desks 1.0 retired get no agent (#653)
  check "agy: no fleet-$r agent for a retired desk" test ! -e "$ah/config/agents/fleet-$r.md"
done
for r in route decide auth worker; do
  af=$ah/config/agents/fleet-$r.md
  check "agy: agent fleet-$r frontmatter parses with name fleet-$r, mainAgent, inheritMcp" python3 -c '
import json, sys  # stdlib only: the frontmatter is flat key: value lines (a quoted string, a bool or a [list])
t = open(sys.argv[1]).read(); assert t.startswith("---\n")
def val(v):
    v = v.strip()
    if v in ("true", "false"): return v == "true"
    if v.startswith("[") and v.endswith("]"): return [x.strip().strip("\x27\"") for x in v[1:-1].split(",") if x.strip()]
    return json.loads(v) if v.startswith("\"") else v
fm = {k.strip(): val(v) for k, v in (ln.split(":", 1) for ln in t.split("---\n")[1].splitlines() if ln.strip())}
assert fm["name"] == "fleet-" + sys.argv[2] and fm["mainAgent"] is True and fm["inheritMcp"] is True and fm["subagent"] is False' "$af" "$r"
  check "agy: agent fleet-$r body is roles/$r.md verbatim" python3 -c '
import sys; t = open(sys.argv[1]).read(); b = open(sys.argv[2]).read(); assert t.endswith(b) and t.count("---\n") >= 2' "$af" "$ROOT/roles/$r.md"
done
check "agy: worker agent has write tools, decide does not" bash -c 'grep -q write_file "$1"/fleet-worker.md && ! grep -q write_file "$1"/fleet-decide.md' _ "$ah/config/agents"
check "agy: skills copied with SKILL.md" test -f "$ah/config/skills/running-the-decisions-desk/SKILL.md"
check "agy: --trust adds the dir to antigravity-cli/settings.json trustedWorkspaces" jq -e --arg d "$(cd "$h/proj" && pwd -P)" '.trustedWorkspaces | index($d) != null' "$ah/antigravity-cli/settings.json"
eq "agy: bin/fleet symlink" "$(readlink "$h/.local/bin/fleet")" "$ROOT/bin/fleet"
eq "agy: bin/tafk symlink (fleet under a second name)" "$(readlink "$h/.local/bin/tafk")" "$ROOT/bin/tafk"
sumbefore=$(cat "$ah/config/mcp_config.json" "$ah"/config/agents/fleet-*.md "$ah/config/rules/fleet-rules.md" "$ah/antigravity-cli/settings.json" | cksum)
nadd=$(grep -c '^agy mcp add' "$STUB_LOG")
out=$(inst "$h" agy.sh --prefix "$h/.local" --trust "$h/proj" 2>&1); rc=$?
eq "agy.sh second run exits 0" "$rc" 0
eq "agy: second run leaves every file byte-identical" "$(cat "$ah/config/mcp_config.json" "$ah"/config/agents/fleet-*.md "$ah/config/rules/fleet-rules.md" "$ah/antigravity-cli/settings.json" | cksum)" "$sumbefore"
eq "agy: second run does not call agy mcp add again" "$(grep -c '^agy mcp add' "$STUB_LOG")" "$nadd"
eq "agy: trustedWorkspaces stays unique" "$(jq '.trustedWorkspaces | length' "$ah/antigravity-cli/settings.json")" 1

h=$(newhome agy-dry)
out=$(inst "$h" agy.sh --dry-run --prefix "$h/.local" 2>&1); rc=$?
eq "agy --dry-run exits 0" "$rc" 0
eq "agy --dry-run wrote nothing under HOME" "$(nfiles "$h")" 0
check "agy --dry-run says it would add the fleet MCP" bash -c "printf '%s' \"\$1\" | grep -q 'would add: fleet MCP'" _ "$out"

h=$(newhome agy-home); mkdir -p "$tmp/ahome"; nadd=$(grep -c '^agy mcp add' "$STUB_LOG")
INST_AGY_HOME=$tmp/ahome inst "$h" agy.sh --prefix "$h/.local" >/dev/null 2>&1; rc=$?
eq "agy (FLEET_AGY_HOME set) exits 0" "$rc" 0
check "agy: FLEET_AGY_HOME honored, mcp written by jq (agy mcp add only knows HOME/.gemini)" jq -e --arg m "$ROOT/lib/fleet_mesh.py" '.mcpServers.fleet.args == [$m,"serve"]' "$tmp/ahome/config/mcp_config.json"
eq "agy: FLEET_AGY_HOME set, agy mcp add not called" "$(grep -c '^agy mcp add' "$STUB_LOG")" "$nadd"
check "agy: FLEET_AGY_HOME set, nothing written to HOME/.gemini" test ! -e "$h/.gemini"

# ---- control: a half-marked file must make the installer fail, not corrupt the file
h=$(newhome control); mkdir -p "$h/.codex"
printf 'x\n<!-- fleet-rules:begin -->\nno end marker\n' > "$h/.codex/AGENTS.md"
before=$(cksum < "$h/.codex/AGENTS.md")
if inst "$h" codex.sh --prefix "$h/.local" >/dev/null 2>&1; then fail "control: unbalanced markers make the installer fail"; else pass "control: unbalanced markers make the installer fail"; fi
eq "control: unbalanced AGENTS.md left untouched" "$(cksum < "$h/.codex/AGENTS.md")" "$before"

# =========================================================== AGENTS.fleet.md layer (issue #55): migrate, merge, refresh, uninstall
h=$(newhome layer); mkdir -p "$h/.claude" "$h/.codex" "$h/.config/opencode"
old='<!-- fleet-rules:begin -->
## Fleet operating rules
old inline rules OLDTEXT
<!-- fleet-rules:end -->'
printf '@~/AGENTS.md\n@~/AGENTS.extra.md\n%s\n\n# after\nkeep after\n' "$old" > "$h/.claude/CLAUDE.md"
printf 'my opencode notes\n\n%s\n' "$old" > "$h/.config/opencode/AGENTS.md"
printf '{"instructions":["/elsewhere/mine.md"]}\n' > "$h/.config/opencode/opencode.json"
printf 'my codex notes\n' > "$h/.codex/AGENTS.md"
inst "$h" claude.sh --prefix "$h/.local" >/dev/null 2>&1; eq "layer: claude install over an old inline block exits 0" "$?" 0
inst "$h" codex.sh --prefix "$h/.local" >/dev/null 2>&1; eq "layer: codex install exits 0" "$?" 0
inst "$h" opencode.sh --prefix "$h/.local" >/dev/null 2>&1; eq "layer: opencode install over an old inline block exits 0" "$?" 0
md=$h/.claude/CLAUDE.md; fmd=$h/.config/fleet/AGENTS.fleet.md
eq "layer: claude old inline text is gone" "$(count OLDTEXT "$md")" 0
eq "layer: claude import sits where the block was, after the home imports" "$(grep -n . "$md" | sed -n 1,5p | tr '\n' '|')" "1:@~/AGENTS.md|2:@~/AGENTS.extra.md|3:<!-- fleet-rules:begin -->|4:@~/.config/fleet/AGENTS.fleet.md|5:<!-- fleet-rules:end -->|"
check "layer: claude text after the block kept" grep -q 'keep after' "$md"
eq "layer: codex block is the rendered AGENTS.fleet.md (merge, no include in Codex)" "$(blockof "$h/.codex/AGENTS.md")" "$(cat "$fmd")"
check "layer: codex user text kept above the block" bash -c 'head -1 "$1" | grep -q "my codex notes"' _ "$h/.codex/AGENTS.md"
eq "layer: opencode old inline block removed" "$(count 'fleet-rules:' "$h/.config/opencode/AGENTS.md")" 0
eq "layer: opencode user text kept, no stray blank line" "$(cat "$h/.config/opencode/AGENTS.md")" "my opencode notes"
check "layer: opencode instructions keep the user's entry and add ours last" jq -e --arg f "$fmd" '.instructions == ["/elsewhere/mine.md", $f]' "$h/.config/opencode/opencode.json"
# rules resolve per CLI: follow each CLI's own chain and find the rules text
claude_chain() { local f l p; f=$1; while IFS= read -r l; do case $l in @*) p=${l#@}; p=${p/#\~/$h}; [ -f "$p" ] && cat "$p" ;; esac; done < "$f"; }
check "layer: claude chain (CLAUDE.md @ imports) resolves to the fleet rules" bash -c 'printf "%s" "$1" | grep -q "extend your home instructions"' _ "$(claude_chain "$md")"
check "layer: opencode chain (opencode.json instructions) resolves to the fleet rules" bash -c 'for f in $(jq -r ".instructions[]" "$1"); do [ -f "$f" ] && cat "$f"; done | grep -q "extend your home instructions"' _ "$h/.config/opencode/opencode.json"
check "layer: codex chain (AGENTS.md) carries the fleet rules" grep -q 'extend your home instructions' "$h/.codex/AGENTS.md"
# refresh: a new rules source re-renders with the saved names, and refreshes the codex merge
( unset XDG_CONFIG_HOME CODEX_HOME; export HOME="$h"; FLEET_DECIDE= bash "$ROOT/install/rules.sh" refresh >/dev/null 2>&1 ); eq "layer: fleet rules refresh exits 0" "$?" 0
check "layer: refresh keeps the saved names (rules.env)" grep -q 'DESKX\|DESKY' "$fmd"
eq "layer: refresh leaves the codex block equal to the rendered file" "$(blockof "$h/.codex/AGENTS.md")" "$(cat "$fmd")"
# uninstall
before=$(cat "$md")
out=$( unset XDG_CONFIG_HOME CODEX_HOME; export HOME="$h"; bash "$ROOT/bin/fleet" uninstall --dry-run 2>&1 ); eq "layer: uninstall --dry-run exits 0" "$?" 0
eq "layer: uninstall --dry-run changes nothing" "$(cat "$md")" "$before"
( unset XDG_CONFIG_HOME CODEX_HOME; export HOME="$h"; bash "$ROOT/bin/fleet" uninstall >/dev/null 2>&1 ); eq "layer: fleet uninstall exits 0" "$?" 0
eq "layer: claude block gone" "$(count 'fleet-rules:' "$md")" 0
eq "layer: claude home imports and own text kept" "$(cat "$md")" "$(printf '@~/AGENTS.md\n@~/AGENTS.extra.md\n\n# after\nkeep after')"
eq "layer: codex block gone, user text kept" "$(cat "$h/.codex/AGENTS.md")" "my codex notes"
check "layer: opencode instructions keep only the user's entry" jq -e '.instructions == ["/elsewhere/mine.md"]' "$h/.config/opencode/opencode.json"
check "layer: rendered AGENTS.fleet.md and rules.env removed" bash -c 'test ! -e "$1/AGENTS.fleet.md" && test ! -e "$1/rules.env"' _ "$h/.config/fleet"
( unset XDG_CONFIG_HOME CODEX_HOME; export HOME="$h"; bash "$ROOT/bin/fleet" uninstall >/dev/null 2>&1 ); eq "layer: a second uninstall is a no-op, exit 0" "$?" 0
inst "$h" claude.sh --prefix "$h/.local" >/dev/null 2>&1
eq "layer: reinstall after uninstall adds the import once" "$(count '@~/.config/fleet/AGENTS.fleet.md' "$md")" 1

# =========================================================== fleet skills show with no Claude install (refs #527)
# DECIDE's role text sends a codex, kiro or opencode desk to this command, and those installs get no copy of the skills:
# the installed fleet, run from / with a plain env, prints the kit's SKILL.md; again with the home and cwd read-only,
# as in a sandboxed shell
for cli in codex kiro opencode; do
  h=$(newhome "show-$cli"); : > "$STUB_STATE/codex_mcp"
  inst "$h" "$cli.sh" --prefix "$h/.local" >/dev/null 2>&1; eq "skills show, $cli only: install exits 0" "$?" 0
  eq "skills show, $cli only: no kit skill in that home" "$(find "$h" -name SKILL.md 2>/dev/null | wc -l | tr -d ' ')" 0
  show() { (cd / && env -i HOME="$h" PATH="$h/.local/bin:$PATH" fleet skills show running-the-decisions-desk 2>/dev/null); }
  check "skills show, $cli only: prints the kit's SKILL.md" cmp -s <(show) "$ROOT/skills/running-the-decisions-desk/SKILL.md"
  # the shared rules send every lane to this skill for the detail behind a rule (refs #920)
  show_detail() { (cd / && env -i HOME="$h" PATH="$h/.local/bin:$PATH" fleet skills show fleet-rules-detail "$@" 2>/dev/null); }
  check "skills show, $cli only: prints the rules detail" cmp -s <(show_detail) "$ROOT/skills/fleet-rules-detail/SKILL.md"
  for f in route auth outbox inbox worker; do
    check "skills show, $cli only: prints the rules detail for $f" cmp -s <(show_detail "$f.md") "$ROOT/skills/fleet-rules-detail/$f.md"
  done
  chmod -R a-w "$h"
  check "skills show, $cli only: prints it with the home read-only" cmp -s <(show) "$ROOT/skills/running-the-decisions-desk/SKILL.md"
  chmod -R u+w "$h"
done

echo "---"
if [ $fails -gt 0 ]; then echo "FAIL test_installs.sh: $fails failing assertion(s)"; exit 1; fi
echo "PASS test_installs.sh: all assertions"
