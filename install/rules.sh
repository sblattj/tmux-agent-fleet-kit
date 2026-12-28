#!/usr/bin/env bash
# install/rules.sh: the fleet rules layer (AGENTS.fleet.md, issue #55) on its own, for every CLI at once.
#   refresh    re-render ~/.config/fleet/AGENTS.fleet.md from this kit with the names saved at install
#              (rules.env), and refresh the copies that are merged rather than imported: the Codex block, the
#              Kiro steering file and the Antigravity rule, each only where it is already installed
#              Then the fleet role files are re-rendered where they are installed, in either scope (issue #625;
#              in lanes scope they carry the rules, issue #94): the Codex role profiles, the OpenCode fleet
#              agents, the Kiro and agy fleet agents. Last the agy skill copies, where any kit skill is installed
#              there (a --link install stays linked; issue #625), Codex's outbox deny rules and the pinned OpenCode
#              plugins (issue #542). A CLI that can't be refreshed doesn't stop the others: it is named in a
#              "STILL OLD:" line with the command to run, and the exit code is 4. A file you had edited is replaced,
#              named, and kept as a copy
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
    -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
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
# opencode.json is there, also when it can't be reached (a link to nowhere, a closed folder)
oc_there() { [ -f "$OC/opencode.json" ] || [ -L "$OC/opencode.json" ] || { [ -d "$OC" ] && [ ! -x "$OC" ]; }; }
oc_agents() { [ -f "$OC/opencode.json" ] && jq -e '(.agent // {}) | keys | any(startswith("fleet-"))' "$OC/opencode.json" >/dev/null 2>&1; }

# the same for a file jq can't read: a kit agent's name as a key (not just any "fleet-..." of your own)
oc_agents_text() {
  local f
  [ -r "$OC/opencode.json" ] || { [ -f "$FC_FLEET_DIR/installed/opencode" ]; return; }  # unreadable: the marker tells
  for f in "$FC_ROLES_DIR"/*.opencode.json; do
    if grep -q "\"fleet-$(basename "$f" .opencode.json)\"[[:space:]]*:" "$OC/opencode.json"; then return 0; fi
  done
  return 1
}

# issue #94: the role prompts that carry the rules in lanes scope, re-rendered where a CLI's fleet roles are installed
# (in global scope this writes them without the rules, so a move back to global cleans them up)
# issue #625: a refresh re-renders them in every scope. The role files are copies of the kit's roles/ (the Codex profiles,
# the Kiro agents with the role text inline, the agy agents, the OpenCode agent entries), so a global install that skipped
# this kept the old release's roles after fleet update. A hand edit is replaced, as an installer rerun does, and named with
# its copy (issue #542, fc_replaced).
roles_one() { # cli
  case $1 in
    codex) if some "$CODEX_HOME_DIR"/fleet-*.config.toml; then fc_install_codex_roles; fi ;;
    opencode) if oc_agents; then fc_install_opencode_roles "$OC/opencode.json"; fi ;;
    kiro) if some "$KIRO_AGENTS"/fleet-*.json; then fc_need jq; fc_install_kiro_roles "$KIRO_AGENTS"; fi ;;
    agy) if some "$AGY_AGENTS"/fleet-*.md; then fc_install_agy_roles "$AGY_AGENTS"; fi ;;
  esac
}
# true when a {file:} in opencode.json is in the lanes dir, however the path is spelled, and when the file can't be read
oc_points_at_lanes() {
  oc_there || return 1
  python3 -B -I -c 'import os, re, sys
conf, lanes = sys.argv[1], os.path.realpath(sys.argv[2])
try:
    with open(conf, encoding="utf-8", errors="surrogateescape") as f: text = f.read().replace("\\/", "/")
except OSError: sys.exit(0)
for p in re.findall(r"\{file:([^}]+)\}", text):
    d = os.path.realpath(os.path.join(os.path.dirname(conf), os.path.expanduser(p)))
    while d != os.path.dirname(d):  # samefile: a Mac disk takes any letter case
        d = os.path.dirname(d)
        if d == lanes or (os.path.isdir(d) and os.path.isdir(lanes) and os.path.samefile(d, lanes)): sys.exit(0)
sys.exit(1)' "$OC/opencode.json" "$FC_LANES_DIR"
}
# the lanes-scope prompt dir is removed only on a move out of lanes scope, and never while opencode.json still points into it (issue
# #542: the file could not be edited, or --cli left OpenCode out): OpenCode refuses a config with a missing {file:}
lanes_dir_done() {
  [ "$OLD_SCOPE" = lanes ] && [ "$FC_RULES_SCOPE" != lanes ] && [ -d "$FC_LANES_DIR" ] || return 0
  # OpenCode was installed, but not where the kit looks now: an opencode.json in another folder may use them
  if [ -f "$FC_FLEET_DIR/installed/opencode" ] && ! oc_agents && ! { oc_there && oc_agents_text; }; then
    fc_warn "kept: lanes-scope prompts ($FC_LANES_DIR); OpenCode was installed, but $OC has no fleet agents, so an opencode.json in another folder may still use them. If none does, delete that folder"; return 0
  fi
  if oc_points_at_lanes; then
    if [ "$FC_DRY" != 1 ] || ! want opencode || ! oc_agents; then  # a dry run has not re-pointed the agents
      fc_warn "kept: lanes-scope prompts ($FC_LANES_DIR); $OC/opencode.json still points at them. Once it no longer does, copy out any text of yours and delete that folder"; return 0
    fi
  fi
  fc_rm_dir "$FC_LANES_DIR"
}
# issue #625: agy is the one CLI that gets the kit skills as copies (install/agy.sh, fc_copy_skills); the Claude plugin
# loads them from the checkout. Refresh them where any kit skill is installed, so fleet update moves them too, new
# skills included. A --link install (every kit skill there a symlink) stays linked; a symlink to another tree is
# left alone. A refusal (the dir is in a git repo, issue #81) is a WARN with the rerun command.
skills_refresh() {
  local d n any=0 link=1
  for d in "$FC_REPO"/skills/*/; do
    [ -d "$d" ] || continue
    n=$(basename "$d")
    if [ -L "$AGY_SKILLS/$n" ]; then any=1
    elif [ -e "$AGY_SKILLS/$n" ]; then any=1; link=0
    fi
  done
  [ "$any" = 1 ] || return 0
  FC_LINK=$link
  if fc_skills_differ "$AGY_SKILLS" && ! (fc_guard_skills "$AGY_SKILLS"); then
    fc_warn "the agy skills in $AGY_SKILLS were not refreshed; rerun: fleet install agy --no-desks (add --allow-git-dir for a dir in a git repo)"
    exit 1
  fi
  fc_copy_skills "$AGY_SKILLS"
}
# issue #542: Codex's `outbox send` deny rules, with the bin dir they were installed with (--prefix is not saved)
codex_outbox_refresh() {
  local f=$CODEX_HOME_DIR/rules/fleet-outbox.rules bins=
  some "$CODEX_HOME_DIR"/fleet-*.config.toml || return 0
  if [ -f "$f" ]; then bins=$(sed -n 's/^host_executable(name = "fleet", paths = \[".*", "\(.*\)\/fleet"\])$/\1/p' "$f" | head -1); fi
  fc_install_codex_outbox_rules "$bins"
}
# issue #542: the goal and compact plugins at the kit's pins, and the /goal entry, where the installer put them
opencode_plugins_refresh() {
  local bad=0
  . "$FC_REPO/install/opencode_plugins.sh"
  if jq -e --arg p "file://$PLUGIN_DIR" '[(.plugin // [])[] | if type == "array" then .[0] else . end] | index($p) != null' "$OC/opencode.json" >/dev/null; then
    fc_jq_edit "$OC/opencode.json" "/goal command in opencode.json" "$oc_goal_cmd"
  fi
  . "$FC_REPO/lib/fleet_cli_bin.sh"
  if ! fleet_cli_bin opencode >/dev/null; then
    fc_say "note: the opencode command was not found, so no plugin was downloaded"; NO_MARK=1; return 0
  fi
  oc_plugin_refresh "goal plugin" "$URL" "$REF" "$PLUGIN_DIR" || bad=1
  oc_plugin_refresh "compact plugin" "$C_URL" "$C_REF" "$C_DIR" || bad=1
  [ "$bad" = 0 ] || exit 1
}
# what agy's install command needs here: it writes into a git repo only with a flag (issue #81), and keeps linked skills
# linked only with one
install_flags() { # cli
  local d n linked=
  [ "$1" = agy ] || return 0
  if [ -n "$(fc_git_root "$AGY_SKILLS")" ]; then printf ' --allow-git-dir'; fi
  for d in "$FC_REPO"/skills/*/; do
    n=$(basename "$d")
    if [ -L "$AGY_SKILLS/$n" ]; then if [ "$AGY_SKILLS/$n" -ef "$d" ]; then linked=1; fi
    elif [ -e "$AGY_SKILLS/$n" ]; then return 0; fi  # copies among them: --link would replace those
  done
  if [ -n "$linked" ]; then printf ' --link'; fi
}
# issue #542: a CLI removed since its install: say where its kit files are; nothing is deleted
cli_gone() { . "$FC_REPO/lib/fleet_cli_bin.sh"; ! fleet_cli_bin "$1" >/dev/null; } # cli
gone_note() { # cli
  local at
  [ -f "$FC_FLEET_DIR/installed/$1" ] && cli_gone "$1" || return 0
  case $1 in
    claude) at="$CLAUDE_MD (the fleet-rules block) and the fleet plugin entry in settings.json" ;;
    codex) at="$CODEX_HOME_DIR/fleet-*.config.toml, $CODEX_HOME_DIR/rules/fleet-outbox.rules and the fleet block in $CODEX_MD" ;;
    opencode) at="the fleet-* agents in $OC/opencode.json" ;;
    kiro) at="$KIRO_AGENTS/fleet-*.json and $KIRO_STEER" ;;
    agy) at="$AGY_AGENTS/fleet-*.md, $AGY_RULE and the kit skills in $AGY_SKILLS" ;;
  esac
  fc_say "note: the $1 command was not found on this machine; its kit files are kept: $at"
}

# issue #542: are any of this CLI's kit files where the kit looks? Not when it was installed with another CODEX_HOME (or
# the like), or when its folder is on a disk that is away: then the old files are somewhere, and nothing was refreshed.
role_files() { # cli
  case $1 in
    codex) some "$CODEX_HOME_DIR"/fleet-*.config.toml ;;
    opencode) oc_agents || { oc_there && oc_agents_text; } ;;
    kiro) some "$KIRO_AGENTS"/fleet-*.json ;;
    agy) some "$AGY_AGENTS"/fleet-*.md ;;
    *) false ;;
  esac
}
# a folder or file of this CLI that is there but can't be read: a link to nowhere (a disk that is away), or closed to you.
# Every place a refresh writes to is here: one it can't see looks like "nothing installed there", and would be skipped
# without a word.
cli_away() { # cli
  local d at=() rules=() data=${XDG_DATA_HOME:-$HOME/.local/share}
  case $1 in
    codex) at=("$CODEX_HOME_DIR" "$CODEX_HOME_DIR/rules" "$CODEX_HOME_DIR/rules/fleet-outbox.rules" "$CODEX_HOME_DIR"/fleet-*.config.toml)
      rules=("$CODEX_MD") ;;
    opencode) at=("$OC")
      if oc_agents; then
        [ -x "$data" ] || at+=("$data")  # it needs no listing
        at+=("$data/opencode-goal-pro-max-complete-plugin" "$data/opencode-compact-at-token-limit")
      fi ;;
    kiro) at=("${KIRO_AGENTS%/agents}" "$KIRO_AGENTS" "$KIRO_AGENTS"/fleet-*.json)
      rules=("${KIRO_STEER%/*}" "$KIRO_STEER") ;;
    agy) at=("${AGY_AGENTS%/config/agents}" "${AGY_AGENTS%/agents}" "$AGY_AGENTS" "$AGY_AGENTS"/fleet-*.md "$AGY_SKILLS")
      rules=("${AGY_RULE%/*}" "$AGY_RULE") ;;
    *) return 1 ;;
  esac
  # the rules copy counts only where there is one: not after an uninstall, and not when the scope is and stays lanes
  if [ -f "$FC_FLEET_MD" ] && [ "$FC_RULES_SCOPE $OLD_SCOPE" != "lanes lanes" ]; then at+=(${rules[@]+"${rules[@]}"}); fi
  for d in "${at[@]}"; do
    if [ -L "$d" ] && [ ! -e "$d" ]; then printf '%s\n' "$d"; return 0; fi
    if [ -e "$d" ] && { [ ! -r "$d" ] || { [ -d "$d" ] && [ ! -x "$d" ]; }; }; then printf '%s\n' "$d"; return 0; fi
  done
  return 1
}
not_found_text() { # cli
  local at var
  case $1 in
    codex) at=$CODEX_HOME_DIR var=CODEX_HOME ;;
    opencode) at=$OC var=FLEET_OC_CONFIG_DIR ;;
    kiro) at=${KIRO_HOME:-$HOME/.kiro} var=KIRO_HOME ;;
    agy) at=${FLEET_AGY_HOME:-$HOME/.gemini} var=FLEET_AGY_HOME ;;
  esac
  printf '%s\n' "no role files for $1 in $at, so none were refreshed. If $1 should have none, delete $FC_FLEET_DIR/installed/$1. If they are in another folder, set $var to it first, for this and every later update. Then run: fleet install $1 --no-desks$(install_flags "$1")"
}
# FLEET_CLIS (env, else rules.env), when set, is the list of CLIs in use, as in fleet doctor: one it leaves out is never
# a reason for exit 4
unlisted() { # cli
  local v
  if [ -n "${FLEET_CLIS+x}" ]; then v=$FLEET_CLIS
  else v=$(sed -n 's/^[[:space:]]*FLEET_CLIS=//p' "$FC_FLEET_DIR/rules.env" 2>/dev/null | tail -1 | tr -d "\"'"); fi
  v=$(printf '%s' "$v" | tr ',\t\r\n' '    ')
  [ -n "${v// /}" ] || return 1
  case " $v " in *" $1 "*) return 1 ;; esac
}

# only the kit's own role files count: a fleet-* file of yours that mentions the rules must not bring them back
carries_rules() { # dir ending
  local f
  for f in "$FC_ROLES_DIR"/*.md; do
    if fc_role_gone "$(basename "$f" .md)"; then continue; fi  # never rendered again (issue #653)
    if grep -qs '## Fleet operating rules' "$1/fleet-$(basename "$f" .md)$2"; then return 0; fi
  done
  return 1
}

# Everything one CLI has from the kit, in one go. It runs in a subshell of its own (refresh_every), so a problem with one
# CLI never keeps the next one old.
refresh_one() { # cli
  local cli=$1 mark err away NO_MARK=
  if [ "$cli" = opencode ] && oc_there && oc_agents_text; then
    # without this check oc_agents says "no fleet agents" and OpenCode would be skipped without a word
    if cli_gone opencode && ! { [ -r "$OC/opencode.json" ] && jq . "$OC/opencode.json" >/dev/null 2>&1; }; then
      fc_say "note: the opencode command was not found on this machine; $OC/opencode.json can't be edited, so its kit files are kept as they are. When it is back, fix that file and run: fleet install opencode --no-desks"
      return 0
    fi
    fc_need jq
    [ -r "$OC/opencode.json" ] || fc_die "$OC/opencode.json can't be read; make it (and its folder) readable for you, or fix the link"
    err=$(jq . "$OC/opencode.json" 2>&1 >/dev/null) \
      || fc_die "$OC/opencode.json is not plain JSON, so the kit can't edit it: take out the comment or trailing comma (${err#jq: })"
  fi
  if [ -f "$FC_FLEET_DIR/installed/$cli" ] && ! cli_gone "$cli" && away=$(cli_away "$cli"); then
    fc_die "$away can't be opened (a link to nowhere, or closed to you), so not everything for $cli can be refreshed: bring it back or make it readable"
  fi
  if [ "$FC_RULES_SCOPE" = lanes ]; then
    # issue #94: no home config keeps a copy; each fleet lane gets the rules with its role prompt
    case $cli in
      claude) fc_claude_unimport "$CLAUDE_MD" ;;
      codex) fc_remove_block "$CODEX_MD" ;;
      opencode) fc_opencode_unlist "$OC/opencode.json" ;;
      kiro) fc_rm "$KIRO_STEER" "fleet rules (Kiro steering; rules scope lanes)" ;;
      agy) fc_rm "$AGY_RULE" "fleet rules (agy global rule; rules scope lanes)" ;;
    esac
  elif [ "$OLD_SCOPE" = lanes ]; then  # back to global: put back what refresh can
    case $cli in
      claude) fc_claude_import "$CLAUDE_MD" ;;
      codex) if some "$CODEX_HOME_DIR"/fleet-*.config.toml; then fc_upsert_rules "$CODEX_MD"; fi ;;
      opencode) if oc_agents; then fc_opencode_rules "$OC"; fi ;;
      kiro) if some "$KIRO_AGENTS"/fleet-*.json; then fc_say "note: rerun install/kiro.sh to put its global rule file back"; fi ;;
      agy) if some "$AGY_AGENTS"/fleet-*.md; then fc_say "note: rerun install/agy.sh to put its global rule file back"; fi ;;
    esac
  else
    # role files still in lanes form (another CODEX_HOME or the like, away when the scope moved) lose the rules they carry
    # below, so the home config gets them
    case $cli in
      codex) if has_block "$CODEX_MD" || carries_rules "$CODEX_HOME_DIR" .config.toml; then fc_upsert_rules "$CODEX_MD"; fi ;;
      opencode) if oc_agents && oc_points_at_lanes; then fc_opencode_rules "$OC"; fi ;;
      kiro) if [ -f "$KIRO_STEER" ] || carries_rules "$KIRO_AGENTS" .json; then fc_render_rules; fc_commit "$FC_TMP" "$KIRO_STEER" "fleet rules (Kiro steering)"; fi ;;
      agy) if [ -f "$AGY_RULE" ] || carries_rules "$AGY_AGENTS" .md; then agy_render; fi ;;
    esac
  fi
  roles_one "$cli"
  case $cli in
    codex) codex_outbox_refresh ;;
    opencode) if oc_agents; then opencode_plugins_refresh; fi ;;
    agy) skills_refresh ;;
  esac
  gone_note "$cli"
  # the version fleet doctor compares with the kit; only for a CLI an installer marked, and only when all of it worked
  mark=$FC_FLEET_DIR/installed/$cli
  if [ "$FC_DRY" = 0 ] && [ -z "$NO_MARK" ] && [ -f "$mark" ] && [ "$(cut -d' ' -f1 "$mark")" != "v$(tr -d ' \n' < "$FC_REPO/VERSION")" ]; then
    if [ "$cli" = claude ] || role_files "$cli"; then fc_mark_installed "$cli"
    elif ! cli_gone "$cli"; then exit 42; fi  # refresh_every says it
  fi
}
# issue #542: after `fleet uninstall` the role files and skills stay, but the names they carry are gone with rules.env, so
# a refresh can't render them again. Name each CLI that still has some from an older kit; for the others there is nothing
# left to refresh, so claude's marker moves on.
no_layer_behind() {
  local cli v away say rc=0
  v=v$(tr -d ' \n' < "$FC_REPO/VERSION")
  for cli in claude codex opencode kiro agy; do
    want "$cli" || continue
    [ -f "$FC_FLEET_DIR/installed/$cli" ] && [ "$(cut -d' ' -f1 "$FC_FLEET_DIR/installed/$cli")" != "$v" ] || continue
    say="STILL OLD"; if unlisted "$cli"; then say=note; fi
    if ! cli_gone "$cli" && away=$(cli_away "$cli"); then
      printf '%s: %s: %s can not be opened; bring it back or make it readable, then run: fleet install %s --no-desks%s\n' "$say" "$cli" "$away" "$cli" "$(install_flags "$cli")" >&2
      [ "$say" = note ] || rc=4
      continue
    fi
    if role_files "$cli"; then
      if cli_gone "$cli"; then gone_note "$cli"; continue; fi  # nothing to bring up to date until it is back
      printf '%s: %s has role files from an older kit, and without the rules layer they are not refreshed; to bring both back up to date, run: fleet install %s --no-desks%s\n' "$say" "$cli" "$cli" "$(install_flags "$cli")" >&2
      [ "$say" = note ] || rc=4
    elif [ "$cli" = claude ]; then fc_mark_installed claude
    elif ! cli_gone "$cli"; then fc_warn "$(not_found_text "$cli")"; fi
  done
  return $rc
}
BEHIND="" NOFILES="" FC_NOTE_LATER=1
refresh_every() {
  local cli rc
  fc_gone_roles  # once, not once per CLI
  for cli in claude codex opencode kiro agy; do
    want "$cli" || continue
    set +e  # not `( ... ) ||`: bash ignores set -e inside that, and a failed step would pass
    ( set -e; refresh_one "$cli" ); rc=$?
    set -e
    if [ "$rc" = 0 ]; then continue; fi
    if unlisted "$cli"; then
      fc_say "note: $cli was not refreshed; FLEET_CLIS leaves it out, so that is no error. To refresh it: fleet install $cli --no-desks$(install_flags "$cli")"
    elif [ "$rc" = 42 ]; then NOFILES="$NOFILES $cli"
    else BEHIND="$BEHIND $cli"; fi
  done
}
fc_rm_dir() {
  if [ "$FC_DRY" = 1 ]; then fc_say "would remove: lanes-scope prompts ($1)"; return 0; fi
  # issue #542: a prompt you had edited, or the copy of one, is never deleted
  local f mine=0 bdir
  for f in "$1"/* "$1"/.[!.]* "$1"/..?*; do
    [ -e "$f" ] && [ "${f##*/}" != .DS_Store ] || continue
    [ -f "$f" ] || { mine=1; continue; }  # a folder of your own
    case $f in
      *.fleet-bak.*) mine=1 ;;
      *) [ "$(fc_known "$f")" = "$(fc_sum "$f")" ] || mine=1 ;;
    esac
    fc_remember "$f" ""
  done
  if [ "$mine" = 1 ]; then
    bdir=$(fc_state_dir)/install-backups/$FC_RUN_ID
    mkdir -p "$bdir" && mv "$1" "$bdir/lanes" || { fc_warn "kept: lanes-scope prompts ($1): could not move them to $bdir/lanes. Nothing uses them now, but there is text of yours in them: copy that out before you delete the folder"; return 0; }
    fc_say "removed: lanes-scope prompts ($1; kept in $bdir/lanes)"; return 0
  fi
  rm -rf "${1:?}" || { fc_warn "could not delete $1 (lanes-scope prompts); nothing uses it now"; return 0; }
  fc_say "removed: lanes-scope prompts ($1)"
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
    if [ "${FLEET_UPDATE_MIGRATION_HANDLED:-0}" = 1 ]; then fc_updated_state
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
      fc_say "no fleet rules layer installed; nothing to refresh (run an installer, or: fleet rules refresh --rules-scope lanes)"
      no_layer_behind; exit $?
    fi
    [ -z "$NEW_SCOPE" ] || FC_RULES_SCOPE=$NEW_SCOPE
    fc_write_fleet_md
    refresh_every
    if [ "$OLD_SCOPE" = lanes ] && [ "$FC_RULES_SCOPE" != lanes ]; then
      if [ -n "$BEHIND" ]; then
        # issue #542: the scope is one setting for every CLI, so it only changes once each of them has moved; else the
        # next refresh would think the move was done, and the CLI that missed it would have the rules nowhere
        FC_RULES_SCOPE=lanes; fc_write_fleet_md
        fc_warn "the rules scope stays lanes, because not every CLI could move. Fix what is named here, then run again: fleet rules refresh --rules-scope global"
      else
        lanes_dir_done
        for cli in claude codex opencode kiro agy; do
          if want "$cli" || [ ! -f "$FC_FLEET_DIR/installed/$cli" ] || cli_gone "$cli"; then continue; fi
          fc_warn "$cli was left out of this move (--cli) and has no fleet rules until you run: fleet install $cli --no-desks$(install_flags "$cli")"
          if [ "$cli" = claude ] && fc_md_managed "$CLAUDE_MD"; then
            fc_warn "$CLAUDE_MD is a link or in a git repo: add the line that command prints yourself, or give it --allow-git-dir"
          fi
        done
      fi
    fi
    fc_unknown_note
    if [ -n "$BEHIND$NOFILES" ]; then
      for cli in $NOFILES; do printf 'STILL OLD: %s: %s\n' "$cli" "$(not_found_text "$cli")" >&2; done
      for cli in $BEHIND; do
        printf 'STILL OLD: %s has files from an older kit; fix what the WARN or error line above names, then run: fleet install %s --no-desks%s\n' "$cli" "$cli" "$(install_flags "$cli")" >&2
      done
      exit 4
    fi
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
      if oc_there && ! jq . "$OC/opencode.json" >/dev/null 2>&1 && oc_agents_text; then
        command -v jq >/dev/null || fc_warn "jq is not installed, and the kit needs it to edit opencode.json"
        fc_warn "$OC/opencode.json still names the fleet rules (no jq, not readable, or not plain JSON): fix that and run fleet uninstall again, or take $FC_FLEET_MD out of its instructions by hand"
      fi
    fi
    if want kiro; then fc_rm "$KIRO_STEER" "fleet rules (Kiro steering)"; fi
    if want agy; then fc_rm "$AGY_RULE" "fleet rules (agy global rule)"; fi
    if [ "$OLD_SCOPE" = lanes ]; then  # issue #94: role prompts lose the rules they carried in lanes scope
      FC_RULES_SCOPE=global
      for cli in codex opencode kiro agy; do if want "$cli"; then roles_one "$cli"; fi; done
    elif want opencode && [ -d "$FC_LANES_DIR" ]; then  # left by an uninstall that could not edit opencode.json (issue #542)
      OLD_SCOPE=lanes
      if oc_points_at_lanes; then roles_one opencode; fi
    fi
    lanes_dir_done
    if [ "$CLIS" = claude,codex,opencode,kiro,agy ]; then
      fc_rm "$FC_FLEET_MD" "AGENTS.fleet.md"
      fc_rm "$FLEET_CONFIG_DIR/rules.env" "fleet rules placeholder values"
    else
      fc_say "kept: $FC_FLEET_MD (other CLIs may still load it; uninstall without --cli removes it)"
    fi
    fc_unknown_note
    fc_say "done: fleet rules layer removed ($CLIS)"
    ;;
  *) fc_die "usage: fleet rules refresh|uninstall|path|scope [--dry-run] [--cli LIST] [--rules-scope global|lanes]" ;;
esac
