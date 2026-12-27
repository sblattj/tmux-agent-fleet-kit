#!/usr/bin/env bash
# install/rules.sh: the fleet rules layer (AGENTS.fleet.md, issue #55) on its own, for every CLI at once.
#   refresh    re-render ~/.config/fleet/AGENTS.fleet.md from this kit with the names saved at install
#              (rules.env), and refresh the copies that are merged rather than imported: the Codex block, the
#              Kiro steering file and the Antigravity rule, each only where it is already installed
#              Then the fleet role files are re-rendered where they are installed, in either scope (issue #625;
#              in lanes scope they carry the rules, issue #94): the Codex role profiles, the OpenCode fleet
#              agents, the Kiro and agy fleet agents. Last the agy skill copies, where any kit skill is installed
#              there (a --link install stays linked; issue #625)
#              --rules-scope lanes|global saves a new scope and moves the rules: lanes takes out the home-config
#              copies (Claude import, Codex block, OpenCode instructions entry, Kiro steering, agy rule); global
#              puts back the ones that refresh can (Codex block, OpenCode entry, Claude import) and says which
#              installer to rerun for the rest
#   uninstall  take the layer out: the Claude @ import and the Codex and OpenCode blocks (with their markers),
#              the OpenCode instructions entry, the Kiro steering file, the Antigravity rule, then the rendered
#              file and rules.env. The user's own text around a block is kept. Only the rules layer: skills,
#              role agents, MCP entries and bin links stay (their prompts are re-rendered without the rules)
#   path       print where the rendered file lives
#   scope      print the rules scope (global or lanes)
# Flags: --dry-run (print, change nothing)  --cli LIST (comma list of claude,codex,opencode,kiro,agy; default all)
#        --allow-git-dir (edit ~/.claude/CLAUDE.md even when it is a symlink or inside a git repo; issue #80)
#        --rules-scope global|lanes (refresh only: save and apply a new scope; issue #94)
#        --human NAME, --decide NAME, --route NAME (refresh only: save and render a new name; issue #540)
set -eu
cmd=${1:-}; [ $# -gt 0 ] && shift
FLEET_CONFIG_DIR=${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/fleet}
# fc_load_names (common.sh) reads the saved names and scope (rules.env, as data). A saved name wins over FLEET_* in the
# env, which only fills a missing one, because a long-lived tmux server can hand every pane a stale name; --human,
# --decide and --route rename (issue #540). An explicit FLEET_RULES_SCOPE wins, except under fleet update
# (FLEET_RULES_KEEP_SAVED=1, or an older updater as the parent)
. "$(cd "$(dirname "$0")" && pwd)/common.sh"

CLIS=claude,codex,opencode,kiro,agy
OLD_SCOPE= NEW_SCOPE=
while [ $# -gt 0 ]; do
  case $1 in
    --dry-run) FC_DRY=1; shift ;;
    --allow-git-dir) FC_ALLOW_GIT=1; shift ;;
    --cli) [ $# -ge 2 ] || fc_die "--cli needs a list"; CLIS=$2; shift 2 ;;
    --rules-scope) [ $# -ge 2 ] || fc_die "--rules-scope needs global or lanes"; fc_check_scope "$2"; NEW_SCOPE=$2; shift 2 ;;
    --human|--decide|--route) fc_name_flag "$@"; shift 2 ;;
    -h|--help) sed -n '2,23p' "$0"; exit 0 ;;
    *) fc_die "unknown flag $1 (see --help)" ;;
  esac
done
want() { case ",$CLIS," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }

CLAUDE_MD=$HOME/.claude/CLAUDE.md
CODEX_MD=${CODEX_HOME:-$HOME/.codex}/AGENTS.md
OC=${FLEET_OC_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/opencode}
KIRO_STEER=${KIRO_HOME:-$HOME/.kiro}/steering/AGENTS.fleet.md
AGY_RULE=${FLEET_AGY_HOME:-$HOME/.gemini}/config/rules/fleet-rules.md

has_block() { [ -f "$1" ] && grep -q 'fleet-rules:begin' "$1"; }
CODEX_HOME_DIR=${CODEX_HOME:-$HOME/.codex}
KIRO_AGENTS=${KIRO_HOME:-$HOME/.kiro}/agents
AGY_AGENTS=${FLEET_AGY_HOME:-$HOME/.gemini}/config/agents
AGY_SKILLS=${FLEET_AGY_HOME:-$HOME/.gemini}/config/skills
some() { local f; for f in "$@"; do [ -e "$f" ] && return 0; done; return 1; }
oc_agents() { [ -f "$OC/opencode.json" ] && jq -e '(.agent // {}) | keys | any(startswith("fleet-"))' "$OC/opencode.json" >/dev/null 2>&1; }

# issue #94: the role prompts that carry the rules in lanes scope, re-rendered where a CLI's fleet roles are installed
# (in global scope this writes them without the rules, so a move back to global cleans them up)
# issue #625: `roles_refresh every` (refresh) runs in every scope. The role files are copies of the kit's roles/ (the
# Codex profiles, the Kiro agents with the role text inline, the agy agents, the OpenCode agent entries), so a global
# install that skipped this kept the old release's roles after fleet update. A hand edit is rewritten, as an installer
# rerun does, and kept in the .fleet-bak.<run> copy fc_commit makes. Without `every` (uninstall) only when lanes scope
# is involved, and the lanes-scope prompt dir is removed only on a move out of lanes scope.
roles_refresh() {
  local lanes=0
  if [ "$FC_RULES_SCOPE" = lanes ] || [ "$OLD_SCOPE" = lanes ]; then lanes=1; fi
  [ "$lanes" = 1 ] || [ "${1:-}" = every ] || return 0
  if want codex && some "$CODEX_HOME_DIR"/fleet-*.config.toml; then fc_install_codex_roles; fi
  if want opencode && oc_agents; then fc_install_opencode_roles "$OC/opencode.json"; fi
  if want kiro && some "$KIRO_AGENTS"/fleet-*.json; then fc_install_kiro_roles "$KIRO_AGENTS"; fi
  if want agy && some "$AGY_AGENTS"/fleet-*.md; then fc_install_agy_roles "$AGY_AGENTS"; fi
  if [ "$lanes" = 1 ] && [ "$FC_RULES_SCOPE" != lanes ] && [ -d "$FC_LANES_DIR" ] && { want opencode || ! oc_agents; }; then fc_rm_dir "$FC_LANES_DIR"; fi
}
# issue #625: agy is the one CLI that gets the kit skills as copies (install/agy.sh, fc_copy_skills); the Claude plugin
# loads them from the checkout. Refresh them where any kit skill is installed, so fleet update moves them too, new
# skills included. A --link install (every kit skill there a symlink) stays linked; a symlink to another tree is
# left alone. Never fatal: a refusal (the dir is in a git repo, issue #81) is a WARN with the rerun command.
skills_refresh() {
  want agy || return 0
  local d n any=0 link=1
  for d in "$FC_REPO"/skills/*/; do
    [ -d "$d" ] || continue
    n=$(basename "$d")
    if [ -L "$AGY_SKILLS/$n" ]; then any=1
    elif [ -e "$AGY_SKILLS/$n" ]; then any=1; link=0
    fi
  done
  [ "$any" = 1 ] || return 0
  ( FC_LINK=$link; fc_guard_skills "$AGY_SKILLS"; fc_copy_skills "$AGY_SKILLS" ) \
    || fc_warn "the agy skills in $AGY_SKILLS were not refreshed; rerun: fleet install agy --no-desks (add --allow-git-dir for a dir in a git repo)"
}
fc_rm_dir() {
  if [ "$FC_DRY" = 1 ]; then fc_say "would remove: lanes-scope prompts ($1)"; return 0; fi
  rm -rf "$1"; fc_say "removed: lanes-scope prompts ($1)"
}

agy_render() {
  local r
  fc_render_rules; r=$FC_TMP
  fc_mktemp
  { printf -- '---\ntrigger: always_on\n---\n'; cat "$r"; } > "$FC_TMP"
  rm -f "$r"
  fc_commit "$FC_TMP" "$AGY_RULE" "fleet rules (agy global rule)"
}

legacy_updater_parent() {
  local shell script args
  if [ -r "/proc/$PPID/cmdline" ]; then
    # Read argv as bytes for paths the caller's locale cannot represent.
    {
      IFS= read -r -d '' shell && IFS= read -r -d '' script
    } < "/proc/$PPID/cmdline" || return 1
  else
    # BSD ps formats argv rather than exposing it as a NUL-delimited array.
    args=$(LC_ALL=en_US.UTF-8 ps -ww -p "$PPID" -o args= 2>/dev/null) || return 1
    shell=${args%% *}
    script=${args#* }
  fi
  case $shell in bash|*/bash) ;; *) return 1 ;; esac
  case $script in
    "$FC_REPO/bin/fleet-update") return 0 ;;
    bin/fleet-update|./bin/fleet-update) [ "$(pwd -P)" = "$FC_REPO" ] ;;
    *) return 1 ;;
  esac
}

refresh_migration() {
  local migration=$FC_REPO/lib/fleet_update_migration.py version
  [ -f "$migration" ] && [ "${FLEET_UPDATE_MIGRATION_HANDLED:-0}" != 1 ] || return 0
  version=v$(tr -d ' \n' < "$FC_REPO/VERSION")
  if [ "$FC_DRY" = 0 ] && legacy_updater_parent; then
    # That updater has already moved the code, so a rules.env line we refuse must not hold up the migration: the refresh
    # inside it leaves the rules alone, and ours refuses afterwards with the line and the one command that is left.
    FLEET_RULES_SKIP_UNREADABLE=1 python3 -B "$migration" --from legacy --to "$version" --install-root "$FC_REPO" </dev/null \
      || fc_die "migration failed; fix the error and rerun fleet update from the installed release"
  else
    python3 -B "$migration" --from "$version" --to "$version" --install-root "$FC_REPO" --check </dev/null \
      || fc_warn "could not check for pending migration; run fleet update"
  fi
}

case $cmd in
  path) printf '%s\n' "$FC_FLEET_MD" ;;
  scope) fc_require_python; printf '%s\n' "$FC_RULES_SCOPE" ;;
  refresh)
    fleet_python_check "FAIL " || exit $?
    fc_guard_inherited  # issue #615: before the migration check and any write
    if [ "${FLEET_UPDATE_MIGRATION_HANDLED:-0}" = 1 ]; then fc_adopt_state  # fleet update: the copy it updated is the installed one
    else . "$FC_REPO/lib/fleet_state_guard.sh"; fleet_state_guard "$FC_REPO" "$(fc_state_dir)"; fc_own_home home; fi
    refresh_migration
    # issue #540: an updater older than this one does not pass FLEET_RULES_KEEP_SAVED. From v0.74 on every updater marks
    # its rules refresh with FLEET_UPDATE_MIGRATION_HANDLED=1 (only fleet update and its migration set that); an older
    # one is told by its process (legacy_updater_parent; on macOS only when the old updater ran with no arguments, since
    # ps joins argv with spaces: `fleet update --to TAG` there stays env-first, as before). Set after the migration,
    # which can start desks: they must not inherit it.
    if [ "${FLEET_RULES_KEEP_SAVED:-}" != 1 ] && { [ "${FLEET_UPDATE_MIGRATION_HANDLED:-0}" = 1 ] || legacy_updater_parent; }; then
      export FLEET_RULES_KEEP_SAVED=1
    fi
    if [ "${FLEET_RULES_SKIP_UNREADABLE:-0}" = 1 ] && ! (fc_load_names); then
      fc_warn "left the fleet rules as they are; correct that line, then run: fleet rules refresh"; exit 0
    fi
    fc_load_names
    OLD_SCOPE=$FC_RULES_SCOPE
    if [ -z "$NEW_SCOPE" ] && [ ! -f "$FC_FLEET_MD" ] && ! has_block "$CODEX_MD" && [ ! -f "$KIRO_STEER" ] && [ ! -f "$AGY_RULE" ]; then
      fc_say "no fleet rules layer installed; nothing to refresh (run an installer, or: fleet rules refresh --rules-scope lanes)"; exit 0
    fi
    [ -z "$NEW_SCOPE" ] || FC_RULES_SCOPE=$NEW_SCOPE
    fc_write_fleet_md
    if [ "$FC_RULES_SCOPE" = lanes ]; then
      # issue #94: no home config keeps a copy; each fleet lane gets the rules with its role prompt
      if want claude; then fc_claude_unimport "$CLAUDE_MD"; fi
      if want codex; then fc_remove_block "$CODEX_MD"; fi
      if want opencode; then fc_opencode_unlist "$OC/opencode.json"; fi
      if want kiro; then fc_rm "$KIRO_STEER" "fleet rules (Kiro steering; rules scope lanes)"; fi
      if want agy; then fc_rm "$AGY_RULE" "fleet rules (agy global rule; rules scope lanes)"; fi
    else
      if [ "$OLD_SCOPE" = lanes ]; then  # back to global: put back what refresh can
        if want claude; then fc_claude_import "$CLAUDE_MD"; fi
        if want codex && some "$CODEX_HOME_DIR"/fleet-*.config.toml; then fc_upsert_rules "$CODEX_MD"; fi
        if want opencode && oc_agents; then fc_opencode_rules "$OC"; fi
        if { want kiro && some "$KIRO_AGENTS"/fleet-*.json; } || { want agy && some "$AGY_AGENTS"/fleet-*.md; }; then
          fc_say "note: rerun install/kiro.sh or install/agy.sh to put their global rule files back"
        fi
      else
        if want codex && has_block "$CODEX_MD"; then fc_upsert_rules "$CODEX_MD"; fi
        if want kiro && [ -f "$KIRO_STEER" ]; then fc_render_rules; fc_commit "$FC_TMP" "$KIRO_STEER" "fleet rules (Kiro steering)"; fi
        if want agy && [ -f "$AGY_RULE" ]; then agy_render; fi
      fi
    fi
    roles_refresh every
    skills_refresh
    fc_say "done: fleet rules refreshed ($FC_FLEET_MD, scope $FC_RULES_SCOPE)"
    ;;
  uninstall)
    fleet_python_check "FAIL " || exit $?
    fc_guard_inherited  # issue #615: before any write
    fc_own_home uninstall
    # no name is needed to take the rules out; with an unreadable rules.env every role prompt is written without them
    OLD_SCOPE=lanes
    if (fc_load_names) 2>/dev/null; then fc_load_names; OLD_SCOPE=$FC_RULES_SCOPE; fi
    if want claude; then fc_claude_unimport "$CLAUDE_MD"; fi  # issue #80: same rule as the install
    if want codex; then fc_remove_block "$CODEX_MD"; fi
    if want opencode; then
      fc_remove_block "$OC/AGENTS.md"
      fc_opencode_unlist "$OC/opencode.json"
    fi
    if want kiro; then fc_rm "$KIRO_STEER" "fleet rules (Kiro steering)"; fi
    if want agy; then fc_rm "$AGY_RULE" "fleet rules (agy global rule)"; fi
    FC_RULES_SCOPE=global roles_refresh  # issue #94: role prompts lose the rules they carried in lanes scope
    if [ "$CLIS" = claude,codex,opencode,kiro,agy ]; then
      fc_rm "$FC_FLEET_MD" "AGENTS.fleet.md"
      fc_rm "$FLEET_CONFIG_DIR/rules.env" "fleet rules placeholder values"
    else
      fc_say "kept: $FC_FLEET_MD (other CLIs may still load it; uninstall without --cli removes it)"
    fi
    fc_say "done: fleet rules layer removed ($CLIS)"
    ;;
  *) fc_die "usage: fleet rules refresh|uninstall|path|scope [--dry-run] [--cli LIST] [--rules-scope global|lanes]" ;;
esac
