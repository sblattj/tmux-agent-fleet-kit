#!/usr/bin/env bash
# test_installs_saved_names.sh (issue #540): a FLEET_HUMAN, FLEET_DECIDE or FLEET_ROUTE left in the environment (a tmux
# server's global env hands one to every pane) must not rename anything. Each installer (claude, codex, opencode, kiro,
# agy) and `fleet rules refresh` keep the names saved in rules.env and say which environment name they ignored; the
# environment only fills a name rules.env does not have; --human, --decide and --route rename on purpose.
# Throwaway HOME, stub CLIs, no tmux. One PASS/FAIL line per assertion; exits 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-savednames.XXXXXX" | sed 's#//#/#g')
tmp=$(cd "$tmp" && pwd -P)
trap 'rc=$?; rm -rf "${tmp:?}"; exit "$rc"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: ${2:0:160})" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3' in: ${2:0:160})" ;; *) pass "$1" ;; esac; }

unset FLEET_HUMAN FLEET_DECIDE FLEET_ROUTE FLEET_RULES_KEEP_SAVED FLEET_UPDATE_MIGRATION_HANDLED  # only the prefix assignments below set them
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }

stubs=$tmp/stubs; mkdir -p "$stubs"
export STUB_LOG=$tmp/argv.log STUB_STATE=$tmp/stubstate
mkdir -p "$STUB_STATE"; : > "$STUB_LOG"
cp "$ROOT/test/stubs/claude-plugin" "$stubs/claude"
printf '#!/usr/bin/env bash\necho "codex $*" >> "$STUB_LOG"\nexit 0\n' > "$stubs/codex"
cat > "$stubs/git" <<'EOF'
#!/usr/bin/env bash
echo "git $*" >> "$STUB_LOG"
if [ "${1:-}" = clone ]; then last=""; for a in "$@"; do last=$a; done; mkdir -p "$last/.git"; exit 0; fi
if [ "${1:-}" = -C ] && [ "${3:-}" = describe ]; then
  case $2 in *opencode-goal-pro-max-complete-plugin*) echo v1.6.0 ;; *) echo v0.1.2 ;; esac; exit 0
fi
exit 0
EOF
chmod +x "$stubs"/*

# run a kit script with HOME=$1; the caller's FLEET_HUMAN/DECIDE/ROUTE reach it only through the prefix assignments
run() {
  local h=$1 script=$2; shift 2
  ( unset CODEX_HOME KIRO_HOME FLEET_AGY_HOME XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME FLEET_STATE FLEET_PREFIX \
      FLEET_CONFIG_DIR FLEET_RULES_SCOPE FLEET_OC_CONFIG_DIR \
      OPENCODE_CONFIG OPENCODE_CONFIG_DIR FLEET_CLAUDE_HOME TMUX TMUX_PANE
    export HOME="$h" PATH="$stubs:$PATH" FLEET_CLAUDE_BIN=claude FLEET_CODEX_BIN=codex FLEET_AGY_BIN=$tmp/no-agy \
      FLEET_STATE=$h/.state FLEET_CDP_INSTALL=0 FLEET_NO_DESKS=1 FLEET_TMUX_SOCKET=savednames-$$
    bash "$ROOT/$script" "$@" )
}
saved() { python3 -B "$ROOT/lib/fleet_rules_env.py" read "$1/.config/fleet/rules.env" | tr '\0' '\n' | sed -n "${2}p"; }
# every file under the home but the installers' backups, with the name in it
holders() { grep -rlF -- "$2" "$1" 2>/dev/null | grep -v 'fleet-bak' | sed "s#^$1#~#" | sort | tr '\n' ' '; }

newhome() {
  local h=$tmp/home.$1; mkdir -p "$h/.claude"
  FLEET_HUMAN='Pat Example' FLEET_DECIDE=DESKP FLEET_ROUTE=ROUTEP run "$h" install/claude.sh --no-desks >"$h.seed.log" 2>&1 \
    || { fail "$1: seeding install failed: $(cat "$h.seed.log")"; }
  printf '%s' "$h"
}

# ---- 1. each installer, run with stale names in the environment, keeps the saved ones
for cli in claude codex opencode kiro agy; do
  h=$(newhome "$cli")
  out=$(FLEET_HUMAN='Stale Zed' FLEET_DECIDE=OLDDESK FLEET_ROUTE=OLDROUTE run "$h" "install/$cli.sh" --no-desks 2>&1); rc=$?
  eq "$cli: install exits 0 with stale names in the env" "$rc" 0
  eq "$cli: rules.env keeps the saved FLEET_HUMAN" "$(saved "$h" 1)" "Pat Example"
  eq "$cli: rules.env keeps the saved FLEET_DECIDE" "$(saved "$h" 2)" "DESKP"
  eq "$cli: rules.env keeps the saved FLEET_ROUTE" "$(saved "$h" 3)" "ROUTEP"
  eq "$cli: no file under HOME carries the stale human name" "$(holders "$h" 'Stale Zed')" ""
  eq "$cli: no file under HOME carries the stale desk name" "$(holders "$h" OLDDESK)" ""
  has "$cli: the rendered rules carry the saved name" "$(cat "$h/.config/fleet/AGENTS.fleet.md")" "Pat Example"
  has "$cli: install says the environment's FLEET_HUMAN was not used" "$out" "FLEET_HUMAN"
  has "$cli: install names the rename flag" "$out" "--human"
  hasnt "$cli: install does not print the stale value" "$out" "Stale Zed"
done
# codex, kiro and agy keep their own copy of the rules: each one renders the saved name
h=$tmp/home.codex; has "codex: AGENTS.md block has the saved name" "$(cat "$h/.codex/AGENTS.md" 2>/dev/null)" "Pat Example"
h=$tmp/home.kiro; has "kiro: steering file has the saved name" "$(cat "$h/.kiro/steering/AGENTS.fleet.md" 2>/dev/null)" "Pat Example"
h=$tmp/home.agy; has "agy: global rule has the saved name" "$(cat "$h/.gemini/config/rules/fleet-rules.md" 2>/dev/null)" "Pat Example"

# ---- 2. fleet rules refresh: same
h=$(newhome refresh)
out=$(FLEET_HUMAN='Stale Zed' run "$h" bin/fleet rules refresh 2>&1); rc=$?
eq "refresh: exits 0 with a stale name in the env" "$rc" 0
eq "refresh: rules.env keeps the saved FLEET_HUMAN" "$(saved "$h" 1)" "Pat Example"
eq "refresh: no file under HOME carries the stale name" "$(holders "$h" 'Stale Zed')" ""
has "refresh: says the environment's FLEET_HUMAN was not used" "$out" "FLEET_HUMAN"
# an environment name equal to the saved one is no news
out=$(FLEET_HUMAN='Pat Example' run "$h" bin/fleet rules refresh 2>&1)
hasnt "refresh: an env name equal to the saved one prints no note" "$out" "--human"

# ---- 3. renaming on purpose: the flags
out=$(FLEET_HUMAN='Stale Zed' run "$h" bin/fleet rules refresh --human 'Ann Lee' --decide DESKN --route ROUTEN 2>&1); rc=$?
eq "rename: refresh --human exits 0" "$rc" 0
eq "rename: refresh --human saves the new FLEET_HUMAN" "$(saved "$h" 1)" "Ann Lee"
eq "rename: refresh --decide saves the new FLEET_DECIDE" "$(saved "$h" 2)" "DESKN"
eq "rename: refresh --route saves the new FLEET_ROUTE" "$(saved "$h" 3)" "ROUTEN"
has "rename: the rendered rules carry the new name" "$(cat "$h/.config/fleet/AGENTS.fleet.md")" "Ann Lee"
hasnt "rename: no note about the env name the flag replaced" "$out" "FLEET_HUMAN in the environment"
eq "rename: the stale env name reached no file" "$(holders "$h" 'Stale Zed')" ""
out=$(run "$h" bin/fleet rules refresh 2>&1)
eq "rename: a later plain refresh keeps the new name" "$(saved "$h" 1)" "Ann Lee"
h=$tmp/home.codex
out=$(FLEET_HUMAN='Stale Zed' run "$h" install/codex.sh --no-desks --human 'Kim Rename' 2>&1); rc=$?
eq "rename: codex.sh --human exits 0" "$rc" 0
eq "rename: codex.sh --human saves the new name" "$(saved "$h" 1)" "Kim Rename"
has "rename: codex.sh --human renders it in the codex block" "$(cat "$h/.codex/AGENTS.md")" "Kim Rename"
out=$(run "$h" install/codex.sh --no-desks --human 2>&1); rc=$?
eq "rename: --human with no value fails" "$rc" 1
has "rename: --human with no value says why" "$out" "--human needs a name"
out=$(run "$h" install/codex.sh --no-desks --human '' 2>&1); rc=$?
eq "rename: --human '' fails" "$rc" 1
out=$(run "$h" install/codex.sh --no-desks --human "$(printf 'A\nB')" 2>&1); rc=$?
eq "rename: --human with a line break fails" "$rc" 1
eq "rename: a refused --human leaves rules.env as it was" "$(saved "$h" 1)" "Kim Rename"

# ---- 4. the environment still fills a name rules.env does not have
h=$tmp/home.fresh; mkdir -p "$h/.claude"
out=$(FLEET_HUMAN='Fresh Name' run "$h" install/claude.sh --no-desks 2>&1); rc=$?
eq "fresh: install exits 0" "$rc" 0
eq "fresh: the env fills a FLEET_HUMAN rules.env lacks" "$(saved "$h" 1)" "Fresh Name"
hasnt "fresh: no note when the env only fills a missing name" "$out" "--human"
h=$tmp/home.fresh2; mkdir -p "$h/.claude"
out=$(run "$h" install/claude.sh --no-desks --human 'Flag Name' 2>&1); rc=$?
eq "fresh: --human on a first install saves it" "$(saved "$h" 1)" "Flag Name"

# ---- 5. fleet update keeps a saved name as before (FLEET_RULES_KEEP_SAVED=1 path)
h=$(newhome update)
out=$(FLEET_HUMAN='Stale Zed' FLEET_RULES_KEEP_SAVED=1 run "$h" install/rules.sh refresh 2>&1)
eq "update path: keep-saved refresh keeps the saved name" "$(saved "$h" 1)" "Pat Example"

if [ "$fails" -gt 0 ]; then echo "test_installs_saved_names: $fails FAIL"; exit 1; fi
echo "test_installs_saved_names: all PASS"
