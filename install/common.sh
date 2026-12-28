#!/usr/bin/env bash
# common.sh: helpers shared by install/claude.sh, codex.sh and opencode.sh. Source it, do not run it.
# Portable to bash 3.2 and 5. Every write goes through fc_commit so --dry-run can print instead of write.

FC_REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
FC_DRY=0
FC_PREFIX=${FLEET_PREFIX:-$HOME/.local}
FC_PREFIX_ARG=""  # --prefix, which the check for the installed copy has to know too
FC_TRUST=""
FC_DESKS=1  # --no-desks (or FLEET_NO_DESKS=1) skips the closing `fleet desks up` step
[ "${FLEET_NO_DESKS:-0}" != 1 ] || FC_DESKS=0
FC_HUMAN="" FC_DESK="" FC_ORCH=""  # set, with the saved rules scope, by fc_load_names (fc_require_python calls it), before any write
FC_TMP=""
# one id per install run: every backup this run makes carries it, so each file is backed up once, before its first edit,
# even when the run crosses a second boundary, and two runs in the same second never share a backup name (the pid tells
# them apart). Never taken from the environment nor exported (issue #542): a tmux server can hand an older run's id to
# every lane, and a run that reuses it finds that run's copies there and makes none of its own.
unset FC_RUN_ID
FC_RUN_ID=$(date +%Y%m%d%H%M%S)-$$
FC_LINK=0       # --link: symlink kit skill dirs instead of copying them (issue #81)
FC_ALLOW_GIT=0  # --allow-git-dir: write into a dir inside a git work tree anyway (issues #81, #80)
FC_GITIGNORE=0  # --gitignore: append the kit's paths to that repo's .gitignore (implies --allow-git-dir)
FC_NO_BAK=0     # set for one fc_commit call that must not leave a backup next to its target
# Role files (roles/<role>.codex.toml, roles/<role>.opencode.json); override for tests.
FC_ROLES_DIR=${FLEET_ROLES_DIR:-$FC_REPO/roles}

fc_say() {
  if [ "$FC_DRY" = 1 ]; then printf '[dry-run] %s\n' "$*"; else printf '%s\n' "$*"; fi
}
fc_warn() { printf 'WARN: %s\n' "$*" >&2; }
fc_die() { printf 'FAIL %s\n' "$*" >&2; exit 1; }

. "$FC_REPO/bootstrap.sh"

fc_require_python() {
  fleet_python_check "FAIL " || exit $?
  fc_load_names
}

# The three names, each on its own: --human, --decide or --route, then rules.env (read as data, never run), then
# FLEET_* in the environment, then the default. A long-lived tmux server hands every pane the FLEET_* it was once given,
# so the environment only fills a name rules.env does not have, and a differing one is named on stderr (issue #540).
# The rules scope: FLEET_RULES_SCOPE or --rules-scope, then rules.env, then global; with FLEET_RULES_KEEP_SAVED=1
# (fleet update) rules.env comes first.
FC_SET_HUMAN="" FC_SET_DECIDE="" FC_SET_ROUTE=""
fc_load_names() {
  local t
  set -- read "$FC_FLEET_DIR/rules.env"
  [ -z "$FC_SET_HUMAN" ] || set -- "$@" --set "FLEET_HUMAN=$FC_SET_HUMAN"
  [ -z "$FC_SET_DECIDE" ] || set -- "$@" --set "FLEET_DECIDE=$FC_SET_DECIDE"
  [ -z "$FC_SET_ROUTE" ] || set -- "$@" --set "FLEET_ROUTE=$FC_SET_ROUTE"
  fc_mktemp; t=$FC_TMP
  if ! FLEET_RULES_SCOPE=$FC_RULES_SCOPE python3 -B "$FC_REPO/lib/fleet_rules_env.py" "$@" > "$t"; then rm -f "$t"; exit 1; fi
  { IFS= read -r -d '' FC_HUMAN && IFS= read -r -d '' FC_DESK && IFS= read -r -d '' FC_ORCH && IFS= read -r -d '' FC_RULES_SCOPE; } < "$t" \
    || { rm -f "$t"; fc_die "could not read the fleet names from $FC_FLEET_DIR/rules.env"; }
  rm -f "$t"
}

fc_need() {
  command -v "$1" >/dev/null 2>&1 || fc_die "$1 is required but not on PATH"
}

fc_mktemp() { FC_TMP=$(mktemp "${TMPDIR:-/tmp}/fleet-install.XXXXXX"); }

# fc_same <new> <target>: the same bytes, or (issue #1051: the CLI or editor that saved the target dropped it) the same
# but for one newline that one of them lacks at its end. An empty file is only the same as an empty file. Markdown the
# kit renders stays byte-exact, since fleet doctor compares it so; the user's CLAUDE.md and AGENTS.md do not.
fc_same() {
  cmp -s "$1" "$2" && return 0
  case $2 in */CLAUDE.md|*/AGENTS.md) ;; *.md) return 1 ;; esac
  [ -s "$1" ] && [ -s "$2" ] || return 1
  fc_same_plus_newline "$1" "$2" || fc_same_plus_newline "$2" "$1"
}
# true when $1 does not end in a newline and $1 plus one newline is $2
fc_same_plus_newline() {
  [ "$(tail -c 1 "$1" | wc -l)" -eq 0 ] && { cat "$1" && printf '\n'; } 2>/dev/null | cmp -s - "$2"
}

# issue #542: a hand edit is never replaced without a word. $FC_FLEET_DIR/installed/.files keeps the checksum of each kit
# file as the kit wrote it ("<sum><TAB><path>"), so the next write can tell your edit from an older release's text. Your
# text always goes to a copy first; an edit is also named, with that copy. A file from before this list has no line: it is
# only copied, and fc_unknown_note says so once at the end of a refresh.
# the files the kit owns whole; a file it only merges into (config.toml, CLAUDE.md, AGENTS.md) is not one
fc_owned() {
  case $1 in
    */fleet-*.config.toml|*/rules/fleet-outbox.rules|*/agents/fleet-*.json|*/agents/fleet-*.md|*/steering/AGENTS.fleet.md|*/steering/fleet-rules.md|*/rules/fleet-rules.md|"$FC_LANES_DIR"/*.md|"$FC_FLEET_MD") return 0 ;;
  esac
  return 1
}
fc_sum() { # file or dir
  if [ -d "$1" ]; then
    (cd "$1" && find . -type f ! -name .DS_Store ! -name '*.pyc' -print | LC_ALL=C sort | while IFS= read -r f; do printf '%s ' "$f"; cksum < "$f"; done) | cksum | awk '{print $1 "-" $2}'
  else cksum < "$1" | awk '{print $1 "-" $2}'; fi
}
fc_known() { # key: the checksum the kit last wrote, empty when it has none
  [ -f "$FC_FLEET_DIR/installed/.files" ] || return 0
  K=$1 awk -F '\t' '$2 == ENVIRON["K"] {print $1}' "$FC_FLEET_DIR/installed/.files"
}
fc_remember() { # key sum (an empty sum takes the key off the list)
  local list=$FC_FLEET_DIR/installed/.files stage
  [ "$FC_NO_BAK" != 1 ] || return 0  # a home the kit generates (kiro-lane-home.sh): no copies there, so none to name
  [ "$FC_DRY" != 1 ] && [ "$(fc_known "$1")" != "$2" ] || return 0
  mkdir -p "$FC_FLEET_DIR/installed" && stage=$(mktemp "$list.XXXXXX") || return 0
  { [ ! -f "$list" ] || K=$1 awk -F '\t' '$2 != ENVIRON["K"]' "$list"; [ -z "$2" ] || printf '%s\t%s\n' "$2" "$1"; } > "$stage" && mv -f "$stage" "$list"
}
fc_replaced() { # key, the sum it had, what to call it, where its copy is
  local known
  [ "$FC_NO_BAK" != 1 ] || return 0
  known=$(fc_known "$1")
  if [ -z "$known" ]; then mkdir -p "$FC_FLEET_DIR/installed"; printf '%s\n' "$4" >> "$FC_FLEET_DIR/installed/.replaced.$FC_RUN_ID"
  elif [ "$known" != "$2" ]; then fc_warn "you had changed $3 (or an older kit rewrote it); the kit's version replaced it, and your text is in $4"; fi
}
fc_unknown_note() {
  local list all=""
  for list in "$FC_FLEET_DIR"/installed/.replaced.*; do  # also the ones of a run that stopped before it said so
    [ -s "$list" ] || continue
    all="$all$(cat "$list")
"
    [ "$FC_DRY" = 1 ] || rm -f "$list"
  done
  [ -n "$all" ] || return 0
  all=$(printf '%s' "$all" | LC_ALL=C sort -u)
  fc_say "note: $(printf '%s\n' "$all" | grep -c .) kit file(s) replaced or removed; any change of your own in them is in these copies:"
  printf '%s\n' "$all" | sed 's/^/  /'
}

# Write $1 (temp file) to $2 (target) when different (fc_same); backs up an existing target first.
# Uses cat > target so a symlinked target (dotfiles) stays a symlink and keeps its mode.
fc_commit() {
  local tmp=$1 target=$2 label=$3
  if [ -f "$target" ] && fc_same "$tmp" "$target"; then
    if fc_owned "$target"; then fc_remember "$target" "$(fc_sum "$target")"; fi
    fc_say "unchanged: $label ($target)"; rm -f "$tmp"; return 0
  fi
  if [ "$FC_DRY" = 1 ]; then
    fc_say "would write: $label ($target)"; rm -f "$tmp"; return 0
  fi
  mkdir -p "$(dirname "$target")"
  # one backup per run: several edits to one file in a run keep the pre-run copy, not an intermediate one
  local bak
  bak=$target.fleet-bak.$FC_RUN_ID
  if [ "$FC_NO_BAK" != 1 ] && [ -f "$target" ] && [ ! -e "$bak" ]; then cp -p "$target" "$bak"; fi
  if [ -f "$target" ] && fc_owned "$target"; then fc_replaced "$target" "$(fc_sum "$target")" "$target" "$bak"; fi
  if [ -L "$target" ]; then
    cat "$tmp" > "$target"  # a symlinked file (dotfiles): write through the link, never replace it
  else
    # stage next to the target, then rename over it (issue #69): a reader (Claude Code reads ~/.claude.json all
    # the time) sees the old file or the new one, never a half-written one. cp -p keeps the old mode.
    local stage
    stage=$(mktemp "$target.fleet-tmp.XXXXXX")
    if [ -f "$target" ]; then cp -p "$target" "$stage"
    else chmod "$(printf '%o' $(( 0666 & ~0$(umask) )))" "$stage"; fi  # a new file gets the umask mode, not mktemp's 600
    cat "$tmp" > "$stage"
    mv -f "$stage" "$target"
  fi
  rm -f "$tmp"
  if fc_owned "$target"; then fc_remember "$target" "$(fc_sum "$target")"; fi
  fc_say "wrote: $label ($target)"
}

# Print a sed-safe version of $1 for use in s|a|b|.
fc_esc() { printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'; }

# The kit's rules layer (issue #55): rules/AGENTS.fleet.md, rendered once per install to $FC_FLEET_MD (outside the
# repo, placeholders filled), extends the home AGENTS.md. Claude imports it with one @ line, OpenCode lists it in
# opencode.json instructions, Codex (no include) gets it merged into its AGENTS.md block, Kiro gets a steering copy.
# That is the global scope; in lanes scope (issue #94) only the fleet role prompts carry it (see fc_lane_prompt).
FC_FLEET_DIR=${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/fleet}
FC_FLEET_MD=$FC_FLEET_DIR/AGENTS.fleet.md
FC_RULES_SRC=$FC_REPO/rules/AGENTS.fleet.md
FC_LANES_DIR=$FC_FLEET_DIR/lanes  # lanes scope: OpenCode agents' rendered prompts (role text + rules)

# issue #94: the rules scope. global (the default): each CLI's home config loads the rules, so every session on the
# machine sees them. lanes: no home config is touched; only fleet lanes get the rules, through their role prompt
# (Claude per launch, Codex in the role profile, OpenCode, Kiro and agy in the fleet agent). FLEET_RULES_SCOPE or
# --rules-scope win over the scope saved in rules.env, which fc_load_names reads. Empty until then, unless one is given.
FC_RULES_SCOPE=${FLEET_RULES_SCOPE:-}
fc_check_scope() {
  case $1 in global|lanes) ;; *) fc_die "rules scope must be global or lanes (got: $1)" ;; esac
}
[ -z "$FC_RULES_SCOPE" ] || fc_check_scope "$FC_RULES_SCOPE"

# issue #615: a fleet lane exports FLEET_CONFIG_DIR (bin/fleet launch) and CODEX_HOME (fleet-lifecycle, then the tmux
# server's global env), and every installer resolves those before HOME. So an install or rules refresh run by hand in a
# lane with a scratch HOME (a sandbox check) still wrote the live rules and configs. When HOME is not the login home but
# one of these still points inside the login home (and not inside HOME), refuse before any write and name the variable.
# FLEET_INSTALL_ALLOW_INHERITED=1 writes there anyway; --dry-run only warns. HOME equal to the login home (a normal
# install in your own shell) is never checked. FLEET_LOGIN_HOME stands in for the passwd home (tests).
FC_INHERIT_VARS="FLEET_CONFIG_DIR CODEX_HOME CLAUDE_CONFIG_DIR KIRO_HOME FLEET_AGY_HOME FLEET_OC_CONFIG_DIR XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME FLEET_STATE FLEET_PREFIX"
fc_guard_inherited() {
  [ "${FLEET_INSTALL_ALLOW_INHERITED:-0}" != 1 ] || return 0
  local hits
  # shellcheck disable=SC2086  # a word list
  hits=$(python3 -B -c '
import os, pwd, sys
def real(p):
    return os.path.realpath(os.path.expanduser(p))
def inside(p, d):
    return p == d or p.startswith(d.rstrip("/") + "/")
home = os.environ.get("HOME", "")
login = os.environ.get("FLEET_LOGIN_HOME")
if not login:
    try:
        login = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:  # a uid with no passwd entry (some containers): no login home to protect
        sys.exit(0)
if not home or not login or real(home) == real(login):
    sys.exit(0)
h, l = real(home), real(login)
for k in sys.argv[1:]:
    v = os.environ.get(k, "")
    if v and inside(real(v), l) and not inside(real(v), h):
        print("%s=%s" % (k, v))
' $FC_INHERIT_VARS) || fc_die "could not check the config variables against the login home"
  [ -n "$hits" ] || return 0
  local names
  names=$(printf '%s\n' "$hits" | sed 's/=.*//' | tr '\n' ' ')
  if [ "$FC_DRY" = 1 ]; then
    fc_warn "HOME ($HOME) is not your login home, but ${names% } still point into it; a real run would refuse (issue #615)"
    return 0
  fi
  printf 'FAIL HOME is %s, not your login home, but these still point into the login home, so this run would write the live config there:\n' "$HOME" >&2
  printf '%s\n' "$hits" | sed 's/^/  /' >&2
  printf 'They are usually inherited from a fleet lane. Unset them to write under HOME (env%s <command>),\n' \
    "$(printf ' -u %s' $names)" >&2
  printf 'or set FLEET_INSTALL_ALLOW_INHERITED=1 to write there on purpose. Nothing was written.\n' >&2
  exit 1
}

# Render rules/AGENTS.fleet.md with the placeholder values into a temp file ($FC_TMP), no markers.
fc_render_rules() {
  [ -f "$FC_RULES_SRC" ] || fc_die "missing $FC_RULES_SRC"
  local ver
  ver=$(cat "$FC_REPO/VERSION" 2>/dev/null || echo unknown)
  fc_mktemp
  { printf '<!-- AGENTS.fleet.md v%s, generated by the fleet kit from rules/AGENTS.fleet.md; edit the kit, not this copy -->\n' "$ver"
    sed -e "s|{{HUMAN}}|$(fc_esc "$FC_HUMAN")|g" \
        -e "s|{{DECIDE}}|$(fc_esc "$FC_DESK")|g" \
        -e "s|{{ROUTE}}|$(fc_esc "$FC_ORCH")|g" \
        "$FC_RULES_SRC"; } > "$FC_TMP"
}

# $1 with a leading $HOME/ shown as ~/ (the form a Claude @ import takes).
fc_tilde() { case $1 in "$HOME"/*) printf '~/%s' "${1#"$HOME"/}" ;; *) printf '%s' "$1" ;; esac; }

# Write the rendered AGENTS.fleet.md and the placeholder values it was rendered with (rules.env, so
# `fleet rules refresh` after an upgrade renders the same names).
fc_write_fleet_md() {
  fc_render_rules
  fc_commit "$FC_TMP" "$FC_FLEET_MD" "AGENTS.fleet.md (the fleet rules layer)"
  fc_mktemp
  python3 -B "$FC_REPO/lib/fleet_rules_env.py" write "$FC_FLEET_DIR/rules.env" "$FC_TMP" "$FC_HUMAN" "$FC_DESK" "$FC_ORCH" "$FC_RULES_SCOPE" \
    || { rm -f "$FC_TMP"; fc_die "could not render $FC_FLEET_DIR/rules.env"; }
  fc_commit "$FC_TMP" "$FC_FLEET_DIR/rules.env" "fleet rules placeholder values"
}

# fc_upsert_block <target> <content file>: replace the block between the fleet-rules markers in target with the
# markers around the content, or append it after the file's own text. Idempotent. Consumes the content file.
fc_upsert_block() {
  local target=$1 body=$2 blk out b e
  fc_mktemp; blk=$FC_TMP
  { printf '<!-- fleet-rules:begin -->\n'; cat "$body"; printf '<!-- fleet-rules:end -->\n'; } > "$blk"
  rm -f "$body"
  fc_mktemp; out=$FC_TMP
  if [ -f "$target" ]; then
    b=$(grep -c 'fleet-rules:begin' "$target" || true)
    e=$(grep -c 'fleet-rules:end' "$target" || true)
    if [ "$b" = 1 ] && [ "$e" = 1 ]; then
      awk -v blockfile="$blk" '
        /<!-- fleet-rules:begin -->/ { while ((getline line < blockfile) > 0) print line; close(blockfile); inb = 1; next }
        /<!-- fleet-rules:end -->/ { if (inb) { inb = 0; next } }
        inb { next }
        { print }
      ' "$target" > "$out"
    elif [ "$b" = 0 ] && [ "$e" = 0 ]; then
      { cat "$target"; if [ -s "$target" ]; then printf '\n'; fi; cat "$blk"; } > "$out"
    else
      rm -f "$blk" "$out"
      fc_die "$target has $b begin and $e end fleet-rules markers; fix by hand (expected 0/0 or 1/1)"
    fi
  else
    cp "$blk" "$out"
  fi
  rm -f "$blk"
  fc_commit "$out" "$target" "fleet rules block"
}

# Merge: the whole rendered rules inside the markers (Codex, which has no include).
fc_upsert_rules() {
  fc_render_rules
  fc_upsert_block "$1" "$FC_TMP"
}

# fc_lane_prompt <roles/<role>.md>: the prompt text a fleet agent gets, into $FC_TMP. In lanes scope (issue #94) the
# rendered rules follow the role text; in global scope it is the role text alone (the home config has the rules).
fc_lane_prompt() {
  local r
  if [ "$FC_RULES_SCOPE" != lanes ]; then fc_mktemp; cat "$1" > "$FC_TMP"; return 0; fi
  fc_render_rules; r=$FC_TMP
  fc_mktemp
  { cat "$1"; printf '\n'; cat "$r"; } > "$FC_TMP"
  rm -f "$r"
}

# fc_claude_rules <CLAUDE.md>: the Claude side of the scope. global: the @ import (fc_claude_import); lanes: the
# rendered file only, and any fleet import or block taken out (fc_claude_unimport), since fleet launch passes the
# rules with the role prompt.
fc_claude_rules() {
  if [ "$FC_RULES_SCOPE" = lanes ]; then
    fc_write_fleet_md
    fc_claude_unimport "$1"
    fc_say "rules scope lanes: Claude lanes get the rules per launch (--append-system-prompt-file), not from $1"
  else
    fc_claude_import "$1"
  fi
}

# Import: one @ line inside the markers pointing at the rendered AGENTS.fleet.md (Claude Code). An old inline
# block is replaced in place, so the import sits where the rules were, after the home imports.
fc_upsert_import() {
  fc_write_fleet_md
  fc_mktemp
  printf '@%s\n' "$(fc_tilde "$FC_FLEET_MD")" > "$FC_TMP"
  fc_upsert_block "$1" "$FC_TMP"
}

# fc_link_target <symlink>: the file a chain of symlinks ends at (physical path; the last hop may not exist).
fc_link_target() {
  local f=$1 d t n=0
  while [ -L "$f" ] && [ "$n" -lt 40 ]; do
    d=$(cd "$(dirname "$f")" && pwd -P); t=$(readlink "$f")
    case $t in /*) f=$t ;; *) f=$d/$t ;; esac
    n=$((n + 1))
  done
  fc_phys "$f"
}

# fc_md_managed <file>: issue #80. Exit 0 when <file> belongs to something else: it is a symlink, or it sits inside a
# git work tree (a dotfiles repo). Sets FC_MD_WHY (what it is), FC_MD_ROOT (the repo, or empty) and FC_MD_SRC (the
# file to edit by hand: the link's physical target, else the file itself).
fc_md_managed() {
  local f=$1
  FC_MD_WHY="" FC_MD_ROOT="" FC_MD_SRC=$f
  if [ -L "$f" ]; then FC_MD_SRC=$(fc_link_target "$f"); FC_MD_WHY="a symlink to $FC_MD_SRC"; fi
  FC_MD_ROOT=$(fc_git_root "$FC_MD_SRC")
  if [ -n "$FC_MD_ROOT" ]; then FC_MD_WHY="${FC_MD_WHY:+$FC_MD_WHY, }inside the git repo $FC_MD_ROOT"; fi
  [ -n "$FC_MD_WHY" ]
}

# fc_md_local_hint <file>: the *.local.md the user's file already imports (first @...local.md line), or empty.
fc_md_local_hint() {
  [ -f "$1" ] || return 0
  sed -n 's/^[[:space:]]*@\([^[:space:]]*\.local\.md\)[[:space:]]*$/\1/p' "$1" | head -1
}

# fc_claude_import <CLAUDE.md>: issue #80. The one @ import of the rendered rules, unless CLAUDE.md is managed
# (symlink or git): then nothing is written and no backup is made; a WARN names the repo, the exact line to add and
# a *.local.md to put it in. --allow-git-dir writes anyway (without a backup inside the repo: git holds the old file).
fc_claude_import() {
  local md=$1 line hint
  fc_write_fleet_md
  line="@$(fc_tilde "$FC_FLEET_MD")"
  if ! fc_md_managed "$md"; then fc_upsert_import "$md"; return 0; fi
  if [ "$FC_ALLOW_GIT" = 1 ]; then
    fc_warn "$md is $FC_MD_WHY; writing the import anyway (--allow-git-dir)"
    FC_NO_BAK=1 fc_upsert_import "$md"; return 0
  fi
  if [ -f "$md" ] && grep -qxF -- "$line" "$md"; then fc_say "unchanged: $md already imports $line ($FC_MD_WHY)"; return 0; fi
  hint=$(fc_md_local_hint "$md")
  fc_warn "not touching $md: it is $FC_MD_WHY (nothing written, no backup)."
  fc_warn "  add this one line to $FC_MD_SRC${FC_MD_ROOT:+ in the repo $FC_MD_ROOT}:"
  fc_warn "    $line"
  if [ -n "$hint" ]; then
    fc_warn "  or, to keep it out of the repo, add it to $hint, which $md already imports"
  else
    fc_warn "  or, to keep it out of the repo, add it to ~/.claude/CLAUDE.local.md and import that once: @~/.claude/CLAUDE.local.md"
  fi
  fc_warn "  or rerun with --allow-git-dir to let the installer write it"
}

# fc_claude_unimport <CLAUDE.md>: issue #80. Take the fleet block out, under the same rule as fc_claude_import.
fc_claude_unimport() {
  local md=$1 line
  line="@$(fc_tilde "$FC_FLEET_MD")"
  if ! fc_md_managed "$md"; then fc_remove_block "$md"; return 0; fi
  if [ "$FC_ALLOW_GIT" = 1 ]; then
    fc_warn "$md is $FC_MD_WHY; removing the fleet block anyway (--allow-git-dir)"
    FC_NO_BAK=1 fc_remove_block "$md"; return 0
  fi
  if [ ! -f "$md" ] || { ! grep -q 'fleet-rules:begin' "$md" && ! grep -qxF -- "$line" "$md"; }; then
    fc_say "unchanged: no fleet import in $md"; return 0
  fi
  fc_warn "not touching $md: it is $FC_MD_WHY (nothing written, no backup)."
  fc_warn "  remove the fleet-rules markers and this line from $FC_MD_SRC${FC_MD_ROOT:+ in the repo $FC_MD_ROOT}:"
  fc_warn "    $line"
  fc_warn "  or rerun with --allow-git-dir to let the uninstaller do it"
}

# Remove file $1 (label $2) when it exists; honors --dry-run.
fc_rm() {
  [ -e "$1" ] || [ -L "$1" ] || return 0
  if [ "$FC_DRY" = 1 ]; then fc_say "would remove: $2 ($1)"; return 0; fi
  if [ -f "$1" ] && fc_owned "$1"; then  # issue #542: an edit of yours is never deleted without a copy
    local known; known=$(fc_known "$1")
    if [ "$known" != "$(fc_sum "$1")" ]; then
      cp -p "$1" "$1.fleet-bak.$FC_RUN_ID" || fc_die "could not copy $1; nothing removed"
      if [ -n "$known" ]; then fc_warn "you had changed $1 (or an older kit rewrote it); it is removed, and your text is in $1.fleet-bak.$FC_RUN_ID"
      else fc_replaced "$1" "" "$1" "$1.fleet-bak.$FC_RUN_ID"; fi
    fi
    fc_remember "$1" ""
  fi
  rm -f "$1"; fc_say "removed: $2 ($1)"
}

# OpenCode: list the rendered AGENTS.fleet.md in opencode.json instructions (once), and drop an old inline block
# from its AGENTS.md.
fc_opencode_rules() {
  local conf=$1
  fc_write_fleet_md
  if [ "$FC_RULES_SCOPE" = lanes ]; then  # issue #94: the fleet agents' prompts carry the rules instead
    fc_opencode_unlist "$conf/opencode.json"
  else
    fc_jq_edit "$conf/opencode.json" "AGENTS.fleet.md in opencode.json instructions" --arg f "$FC_FLEET_MD" \
      '.instructions = (((.instructions // []) | map(select(. != $f))) + [$f])'
  fi
  fc_remove_block "$conf/AGENTS.md"
}

# fc_opencode_unlist <opencode.json>: take the rendered AGENTS.fleet.md out of its instructions, when it is there.
fc_opencode_unlist() {
  if [ -f "$1" ] && jq -e --arg f "$FC_FLEET_MD" '(.instructions // []) | index($f) != null' "$1" >/dev/null 2>&1; then
    fc_jq_edit "$1" "AGENTS.fleet.md out of opencode.json instructions" --arg f "$FC_FLEET_MD" \
      '.instructions |= map(select(. != $f)) | if .instructions == [] then del(.instructions) else . end'
  fi
}

# Remove the fleet-rules block from $1 (and the blank line the append put before it). No block: unchanged.
fc_remove_block() {
  local target=$1 out b e
  [ -f "$target" ] || return 0
  b=$(grep -c 'fleet-rules:begin' "$target" || true)
  e=$(grep -c 'fleet-rules:end' "$target" || true)
  if [ "$b" = 0 ] && [ "$e" = 0 ]; then fc_say "unchanged: no fleet rules block ($target)"; return 0; fi
  [ "$b" = 1 ] && [ "$e" = 1 ] || fc_die "$target has $b begin and $e end fleet-rules markers; fix by hand (expected 0/0 or 1/1)"
  fc_mktemp; out=$FC_TMP
  awk '
    /<!-- fleet-rules:begin -->/ { inb = 1; if (held) held = 0; next }
    /<!-- fleet-rules:end -->/ { if (inb) { inb = 0; next } }
    inb { next }
    { if (held) print ""; held = 0; if ($0 == "") { held = 1; next } print }
    END { }
  ' "$target" > "$out"
  fc_commit "$out" "$target" "fleet rules block removed"
}

# fc_jq_edit <target.json> <label> <jq args...> <filter>   (target created as {} when missing)
fc_jq_edit() {
  local target=$1 label=$2; shift 2
  local in out
  fc_mktemp; out=$FC_TMP
  if [ -f "$target" ]; then
    in=$target
    jq -e . "$in" >/dev/null 2>&1 || { rm -f "$out"; fc_die "$target is not plain JSON (comments?); edit by hand: $label"; }
  else
    fc_mktemp; in=$FC_TMP; printf '{}\n' > "$in"
  fi
  if ! jq "$@" "$in" > "$out"; then
    [ "$in" = "$target" ] || rm -f "$in"
    rm -f "$out"; fc_die "jq edit failed for $target ($label)"
  fi
  # issue #1051: the same JSON in the same key order is no change, however the file is spaced or ends. Both sides go
  # through jq, so a number it respells (1e-7) does not count either.
  if [ "$in" = "$target" ] && [ "$(jq -c . "$target")" = "$(jq -c . "$out")" ]; then
    if [ "$FC_DRY" != 1 ] && fc_owned "$target"; then fc_remember "$target" "$(fc_sum "$target")"; fi
    fc_say "unchanged: $label ($target)"; rm -f "$out"; return 0
  fi
  [ "$in" = "$target" ] || rm -f "$in"
  fc_commit "$out" "$target" "$label"
}

# fc_phys <path>: the physical path of <path>, resolving its nearest existing parent (the rest may not exist yet).
fc_phys() {
  local p=$1 rest=""
  while [ ! -d "$p" ] && [ "$p" != / ] && [ "$p" != . ]; do rest=/$(basename "$p")$rest; p=$(dirname "$p"); done
  printf '%s%s' "$(cd "$p" 2>/dev/null && pwd -P || printf '%s' "$p")" "$rest"
}

# fc_git_root <path>: the top of the git work tree that holds <path> (or would hold it); empty when none or no git.
fc_git_root() {
  command -v git >/dev/null 2>&1 || return 0
  local p
  p=$(fc_phys "$1")
  while [ ! -d "$p" ] && [ "$p" != / ]; do p=$(dirname "$p"); done
  git -C "$p" rev-parse --show-toplevel 2>/dev/null </dev/null || true
}

# fc_gitignore_add <repo root> <lines file>: append the lines the repo's .gitignore lacks (no backup in the repo).
fc_gitignore_add() {
  local root=$1 lines=$2 gi out l add=""
  gi=$root/.gitignore
  while IFS= read -r l; do
    [ -n "$l" ] || continue
    if [ -f "$gi" ] && grep -qxF -e "$l" -e "$l"$'\r' "$gi"; then continue; fi  # a CRLF file has the line too
    add="$add$l
"
  done < "$lines"
  if [ -z "$add" ]; then fc_say "unchanged: $gi already ignores the kit's paths"; return 0; fi
  fc_mktemp; out=$FC_TMP
  # issue #1051: a last line with no newline is ended first, or the header would be glued onto that rule
  { if [ -s "$gi" ]; then cat "$gi"; [ "$(tail -c 1 "$gi" | wc -l)" -ne 0 ] || printf '\n'; fi; printf '# tmux-agent-fleet-kit (fleet install)\n%s' "$add"; } > "$out"
  FC_NO_BAK=1 fc_commit "$out" "$gi" ".gitignore lines for the kit's paths"
}

# fc_guard_skills <dest>: issue #81. Call before any write. When <dest> sits inside a git work tree, print the
# .gitignore lines for the kit's skill paths; without --allow-git-dir (or --gitignore) stop with exit 1 so
# nothing is written; with --gitignore append the lines to that repo's .gitignore.
fc_guard_skills() {
  local dest=$1 root pd rel d lines
  root=$(fc_git_root "$dest"); [ -n "$root" ] || return 0
  pd=$(fc_phys "$dest"); rel=${pd#"$root"/}
  fc_mktemp; lines=$FC_TMP
  for d in "$FC_REPO"/skills/*/; do [ -d "$d" ] && printf '%s/%s\n' "$rel" "$(basename "$d")" >> "$lines"; done
  printf '%s is inside the git repo %s. These .gitignore lines keep the kit'"'"'s skills out of it:\n' "$dest" "$root" >&2
  sed 's/^/  /' "$lines" >&2
  if [ "$FC_ALLOW_GIT" != 1 ]; then
    rm -f "$lines"
    fc_die "refusing to write kit skills into the git repo $root (nothing written). Rerun with --allow-git-dir to write anyway, --gitignore to also append the lines above, or --link to link instead of copy"
  fi
  if [ "$FC_GITIGNORE" = 1 ]; then fc_gitignore_add "$root" "$lines"; fi
  rm -f "$lines"
}

# This copy of the kit becomes the installed one: it may use the fleet's real records (lib/fleet_state_guard.py). A git
# worktree next to another install is refused. A dry run asks the same and writes nothing.
fc_adopt_state() { . "$FC_REPO/lib/fleet_state_guard.sh"; FLEET_PREFIX=${FC_PREFIX_ARG:-${FLEET_PREFIX:-}} fleet_state_adopt "$FC_REPO" "$(fc_state_dir)" "$FC_DRY"; }

# fleet update refreshed this copy: it stays installed, and so does any other install on the same records.
fc_updated_state() { . "$FC_REPO/lib/fleet_state_guard.sh"; FLEET_PREFIX=${FC_PREFIX_ARG:-${FLEET_PREFIX:-}} fleet_state_updated "$FC_REPO" "$(fc_state_dir)"; }

# The home these installers change is not this copy's to change while another kit is installed there: `home` stops a git
# worktree, `uninstall` every work copy. A test folder for the records does not change that; a test HOME does.
fc_own_home() { . "$FC_REPO/lib/fleet_state_guard.sh"; FLEET_PREFIX=${FC_PREFIX_ARG:-${FLEET_PREFIX:-}} fleet_state_home "$FC_REPO" "$HOME" "$1"; }

fc_state_dir() { printf '%s' "${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet}"; }

# fc_link_skill <kit skill dir> <dest>: issue #81 (--link). A link into this kit stays; a copied dir moves to a
# backup outside any git repo it sits in, then becomes a link; a symlink to anything else is left alone.
fc_link_skill() {
  local src=$1 dst=$2 n bdir
  n=$(basename "$dst")
  if [ -L "$dst" ] && [ "$(readlink "$dst")" = "$src" ]; then
    fc_say "unchanged: skill $n ($dst -> $src)"; return 0
  fi
  if [ -L "$dst" ]; then
    fc_warn "$dst is a symlink to $(readlink "$dst"), not this kit; leaving it alone (remove it and rerun to link)"
    return 0
  fi
  if [ -e "$dst" ]; then
    bdir=$(fc_state_dir)/install-backups/$FC_RUN_ID
    local broot droot
    broot=$(fc_git_root "$bdir"); droot=$(fc_git_root "$dst")
    if [ -n "$broot" ] && [ "$broot" = "$droot" ]; then
      fc_die "the backup dir $bdir is inside the same git repo as $dst ($droot); set FLEET_STATE outside it and rerun (nothing replaced)"
    fi
    if [ "$FC_DRY" = 1 ]; then
      fc_say "would move: copied skill $n ($dst) -> $bdir/$n, then link $dst -> $src"; return 0
    fi
    mkdir -p "$bdir"
    mv "$dst" "$bdir/$n"
    ln -s "$src" "$dst"
    fc_say "linked: skill $n -> $src (the old copy is at $bdir/$n)"
    return 0
  fi
  if [ "$FC_DRY" = 1 ]; then fc_say "would link: skill $n $dst -> $src"; return 0; fi
  mkdir -p "$(dirname "$dst")"
  ln -s "$src" "$dst"
  fc_say "linked: skill $n $dst -> $src"
}

# The skills the kit wrote to $1 (its list has them) that this release no longer has, one name a line.
fc_dropped_skills() {
  local k n
  [ -f "$FC_FLEET_DIR/installed/.files" ] || return 0
  D=$1/ awk -F '\t' 'index($2, ENVIRON["D"]) == 1 {print $2}' "$FC_FLEET_DIR/installed/.files" | while IFS= read -r k; do
    n=${k#"$1/"}
    if [ -d "$k" ] && [ ! -L "$k" ] && [ ! -d "$FC_REPO/skills/$n" ]; then printf '%s\n' "$n"; fi
  done
}

# True when fc_copy_skills has something to write in $1: nothing to write needs no --allow-git-dir (issue #542).
fc_skills_differ() {
  local dest=$1 d n
  for d in "$FC_REPO"/skills/*/; do
    [ -d "$d" ] || continue
    n=$(basename "$d")
    [ ! -L "$dest/$n" ] || continue  # a link is never written through
    [ -d "$dest/$n" ] && diff -rq -x .DS_Store -x __pycache__ "$d" "$dest/$n" >/dev/null 2>&1 || return 0
  done
  [ -n "$(fc_dropped_skills "$dest")" ]
}

# Copy every skills/<name>/ into $1/<name>/ (--link: symlink it instead, issue #81). A copy that differs moves whole to
# the backup dir first (issue #542: your edits are kept, and a file the new release dropped does not stay behind).
fc_copy_skills() {
  local dest=$1 d n bdir sum
  bdir=$(fc_state_dir)/install-backups/$FC_RUN_ID
  for d in "$FC_REPO"/skills/*/; do
    [ -d "$d" ] || continue
    n=$(basename "$d")
    if [ "$FC_LINK" = 1 ]; then fc_link_skill "${d%/}" "$dest/$n"; continue; fi
    if [ -L "$dest/$n" ] && [ "$(fc_phys "$dest/$n")" != "$(fc_phys "${d%/}")" ]; then
      # never copy through a link into someone else's tree (a dotfiles fork of the skill, say)
      fc_warn "$dest/$n is a symlink to $(readlink "$dest/$n"), not this kit; leaving it alone"
    elif [ -d "$dest/$n" ] && diff -rq -x .DS_Store -x __pycache__ "$d" "$dest/$n" >/dev/null 2>&1; then
      fc_remember "$dest/$n" "$(fc_sum "$dest/$n")"
      fc_say "unchanged: skill $n ($dest/$n)"
    elif [ "$FC_DRY" = 1 ]; then
      fc_say "would copy: skill $n -> $dest/$n"
    else
      if [ -d "$dest/$n" ] && [ ! -L "$dest/$n" ]; then
        sum=$(fc_sum "$dest/$n")
        mkdir -p "$bdir"
        mv "$dest/$n" "$bdir/$n" || fc_die "could not move $dest/$n to $bdir/$n"
        fc_replaced "$dest/$n" "$sum" "the skill $n ($dest/$n)" "$bdir/$n"
      fi
      mkdir -p "$dest/$n"
      cp -R "$d". "$dest/$n/" || fc_die "could not copy the skill $n to $dest/$n"
      chmod +x "$dest/$n"/*.sh 2>/dev/null || true
      fc_remember "$dest/$n" "$(fc_sum "$dest/$n")"
      fc_say "copied: skill $n -> $dest/$n"
    fi
  done
  fc_dropped_skills "$dest" | while IFS= read -r n; do
    if [ "$FC_DRY" = 1 ]; then fc_say "would retire: skill $n, which this kit no longer has ($dest/$n)"; continue; fi
    if [ "$(fc_known "$dest/$n")" = "$(fc_sum "$dest/$n")" ]; then
      mkdir -p "$bdir"
      mv "$dest/$n" "$bdir/$n" || fc_die "could not move $dest/$n to $bdir/$n"
      fc_say "retired: skill $n, which this kit no longer has (kept in $bdir/$n)"
    else
      fc_warn "this kit no longer has the skill $n, but you had changed your copy, so it stays: $dest/$n"
    fi
    fc_remember "$dest/$n" ""
  done
}

# Symlink bin/fleet, bin/fleet-goal and bin/tafk (fleet under a second name) into $FC_PREFIX/bin.
fc_link_bins() {
  local b link target
  for b in fleet fleet-goal tafk; do
    link=$FC_PREFIX/bin/$b; target=$FC_REPO/bin/$b
    if [ -L "$link" ] && [ "$(readlink "$link")" = "$target" ]; then
      fc_say "unchanged: symlink $link"
    elif [ -e "$link" ] && [ ! -L "$link" ]; then
      fc_warn "$link exists and is not a symlink; leaving it alone"
    elif [ "$FC_DRY" = 1 ]; then
      fc_say "would link: $link -> $target"
    else
      mkdir -p "$FC_PREFIX/bin"
      ln -sfn "$target" "$link"
      fc_say "linked: $link -> $target"
    fi
  done
  case ":$PATH:" in
    *":$FC_PREFIX/bin:"*) ;;
    *) fc_say "note: $FC_PREFIX/bin is not on PATH; add it to your shell profile" ;;
  esac
}

# Handle the flags every installer shares. Returns 0 when it consumed the flag ($FC_SHIFT = args used).
FC_SHIFT=0
fc_common_flag() {
  case $1 in
    --dry-run) FC_DRY=1; FC_SHIFT=1 ;;
    --prefix) [ $# -ge 2 ] || fc_die "--prefix needs a directory"; FC_PREFIX=$2; FC_PREFIX_ARG=$2; FC_SHIFT=2 ;;
    --trust) [ $# -ge 2 ] || fc_die "--trust needs a directory"; FC_TRUST=$2; FC_SHIFT=2 ;;
    --no-desks) FC_DESKS=0; FC_SHIFT=1 ;;
    --link) FC_LINK=1; FC_SHIFT=1 ;;
    --allow-git-dir) FC_ALLOW_GIT=1; FC_SHIFT=1 ;;
    --gitignore) FC_GITIGNORE=1; FC_ALLOW_GIT=1; FC_SHIFT=1 ;;
    --rules-scope) [ $# -ge 2 ] || fc_die "--rules-scope needs global or lanes"; fc_check_scope "$2"; FC_RULES_SCOPE=$2; FC_SHIFT=2 ;;
    --human|--decide|--route) fc_name_flag "$@"; FC_SHIFT=2 ;;
    *) return 1 ;;
  esac
  return 0
}

# --human, --decide, --route NAME (issue #540): rename on purpose; saved in rules.env and rendered into the rules.
fc_name_flag() {
  [ $# -ge 2 ] && [ -n "$2" ] || fc_die "$1 needs a name, for example $1 'Ann Lee'"
  case $1 in --human) FC_SET_HUMAN=$2 ;; --decide) FC_SET_DECIDE=$2 ;; --route) FC_SET_ROUTE=$2 ;; esac
}

# Resolve the --trust dir to a real path; dies if it is missing.
fc_trust_dir() {
  [ -d "$FC_TRUST" ] || fc_die "--trust: $FC_TRUST is not a directory"
  (cd "$FC_TRUST" && pwd -P)
}

# Roles renamed in v0.2.0 (desk -> decide, orchestrator -> route, listener -> watch). An upgrade retires
# their installed files and agent entries, whose prompts point at roles/*.md files that no longer exist.
FC_RETIRED_ROLES="desk orchestrator listener"

# Issue #653: the desks 1.0 retired (WATCH, LEARN, LISTEN, BROWSE). One that is gone (lib/fleet_desks_retired.py gone:
# retired by fleet update, or never run by this fleet on a 1.x kit) gets no role file from an install or a refresh, and
# the files earlier runs wrote for it are moved aside like the v0.2.0 renames. One that still has a roster row and no
# retired record (the update not applied yet, or rolled back) keeps its files, since it can still be restarted. While
# desks-off.json can't be read nothing can start the four, so none is written, and none is moved aside either.
FC_DESK_ROLES_1X="watch learn listen browse"
# fc_gone_roles: set FC_GONE_ROLES (lowercase role names to skip) and FC_GONE_RETIRE (the ones to move aside), once.
fc_gone_roles() {
  [ -z "${FC_GONE_DONE:-}" ] || return 0
  FC_GONE_DONE=1
  local out
  if out=$(python3 "$FC_REPO/lib/fleet_desks_retired.py" gone 2>/dev/null); then
    FC_GONE_ROLES=$(printf '%s' "$out" | tr '[:upper:]' '[:lower:]'); FC_GONE_RETIRE=$FC_GONE_ROLES
  else
    FC_GONE_ROLES=$FC_DESK_ROLES_1X; FC_GONE_RETIRE=
    fc_warn "can't tell which 1.0 desks are retired (fleet desks up says why); writing no role file for WATCH, LEARN, LISTEN or BROWSE and moving none aside"
  fi
}
# fc_role_gone <role>: true when <role> is a retired 1.0 desk that is gone (fc_gone_roles)
fc_role_gone() {
  fc_gone_roles
  case " $FC_GONE_ROLES " in *" $1 "*) return 0 ;; esac
  return 1
}

# fc_retire_role_files <dir> <suffix> <label>: move $dir/fleet-<old><suffix> aside to a .fleet-bak copy, for the
# v0.2.0 renames and the gone 1.0 desks (issue #653).
fc_retire_role_files() {
  local dir=$1 suffix=$2 label=$3 r f why
  fc_gone_roles
  for r in $FC_RETIRED_ROLES $FC_GONE_RETIRE; do
    f=$dir/fleet-$r$suffix
    [ -e "$f" ] || continue
    why="renamed in v0.2.0"
    case " $FC_DESK_ROLES_1X " in *" $r "*) why="desk retired in 1.0" ;; esac
    if [ "$FC_DRY" = 1 ]; then fc_say "would retire: stale $label fleet-$r ($f, $why)"; continue; fi
    mv "$f" "$f.fleet-bak.$FC_RUN_ID"
    fc_say "retired: stale $label fleet-$r ($f, $why; kept in $f.fleet-bak.$FC_RUN_ID)"
  done
}

# Write $CODEX_HOME/fleet-<role>.config.toml from each roles/<role>.codex.toml. Idempotent.
fc_install_codex_roles() {
  local home=${CODEX_HOME:-$HOME/.codex} f role found=0 t
  fc_retire_role_files "$home" .config.toml "codex role profile"
  for f in "$FC_ROLES_DIR"/*.codex.toml; do
    [ -f "$f" ] || continue
    found=1
    role=$(basename "$f" .codex.toml)
    if fc_role_gone "$role"; then continue; fi  # issue #653: a retired 1.0 desk
    fc_mktemp; t=$FC_TMP; cp "$f" "$t"
    fc_codex_fill_root "$t" || fc_die "$f: the kit path $FC_REPO can't go in the role guard hook (a quote, backslash or newline in it)"
    if [ "$FC_RULES_SCOPE" = lanes ]; then fc_codex_add_rules "$t" || fc_die "$f: no developer_instructions = \"\"\"...\"\"\" to add the fleet rules to"; fi
    fc_commit "$t" "$home/fleet-$role.config.toml" "codex role profile fleet-$role"
  done
  if [ "$found" = 0 ]; then fc_say "no role profiles found in $FC_ROLES_DIR (roles/*.codex.toml); skipping"; fi
}

# fc_codex_fill_root <profile.toml>: issue #672. The role profiles run the role guard as a PreToolUse hook at
# '@FLEET_ROOT@/lib/fleet_role_guard.py'; put this kit's path in, in place. A path with a quote, backslash or newline
# would break the TOML string or the shell word, so it is refused (exit 1) rather than written half-quoted.
fc_codex_fill_root() {
  grep -q '@FLEET_ROOT@' "$1" || return 0
  case $FC_REPO in *"'"*|*'"'*|*\\*|*"
"*) return 1 ;; esac
  python3 -B -c 'import sys; p, root = sys.argv[1], sys.argv[2]; s = open(p).read(); open(p, "w").write(s.replace("@FLEET_ROOT@", root))' "$1" "$FC_REPO"
}

# Write $CODEX_HOME/rules/fleet-outbox.rules from roles/codex-outbox-deny.rules (issue #175): codex profiles carry no
# deny list, so a codex execpolicy rule forbids `fleet|tafk outbox send`. host_executable() lines name the
# kit's bin/fleet and bin/tafk (checkout and $FC_PREFIX/bin links), so an absolute path to either matches too. The
# rule is global to this CODEX_HOME (codex has no per-profile rules), which is why a codex OUTBOX lane is refused.
fc_install_codex_outbox_rules() {
  local home=${CODEX_HOME:-$HOME/.codex} src=$FC_ROLES_DIR/codex-outbox-deny.rules t b bins=${1:-$FC_PREFIX/bin}
  if [ ! -f "$src" ]; then fc_say "no codex outbox rules in $FC_ROLES_DIR (codex-outbox-deny.rules); skipping"; return 0; fi
  fc_mktemp; t=$FC_TMP
  {
    cat "$src"
    for b in fleet tafk; do
      printf 'host_executable(name = "%s", paths = ["%s", "%s"])\n' "$b" "$FC_REPO/bin/$b" "$bins/$b"
    done
  } > "$t"
  fc_commit "$t" "$home/rules/fleet-outbox.rules" "codex execpolicy rules fleet-outbox (outbox send)"
}

# fc_codex_add_rules <profile.toml>: issue #94, lanes scope. Append the rendered rules to the profile's
# developer_instructions (a TOML multi-line basic string), in place. A launch-time -c developer_instructions= would
# replace the profile's text, so the rules live in the profile. Backslashes and triple quotes are escaped.
fc_codex_add_rules() {
  local toml=$1 r out
  fc_render_rules; r=$FC_TMP
  fc_mktemp; out=$FC_TMP
  python3 - "$toml" "$r" > "$out" <<'PY' || { rm -f "$r" "$out"; return 1; }
import re, sys
try:
    import tomllib  # python 3.11+; without it the edit is made unchecked
except ImportError:
    tomllib = None
src = open(sys.argv[1]).read()
rules = open(sys.argv[2]).read()
# the span of the developer_instructions value: a multi-line """...""" or a one-line "..." basic string
m = re.search(r'^developer_instructions\s*=\s*("""(?:[^"\\]|\\.|"(?!""))*"""|"(?:[^"\\\n]|\\.)*")', src, re.M | re.S)
if not m:
    sys.exit(1)
if tomllib:
    old = tomllib.loads(src).get("developer_instructions")
else:  # unescape the basic string by hand: strip the quotes and the first newline, undo \\ and \"
    v = m.group(1)
    old = (v[3:-3].removeprefix("\n") if v.startswith('"""') else v[1:-1])
    old = re.sub(r'\\(.)', lambda x: {"n": "\n", "t": "\t"}.get(x.group(1), x.group(1)), old)
if not isinstance(old, str):
    sys.exit(1)
want = old.rstrip("\n") + "\n\n" + rules.rstrip("\n") + "\n"
esc = want.replace("\\", "\\\\").replace('"', '\\"')
out = src[:m.start(1)] + '"""\n' + esc + '"""' + src[m.end(1):]
if tomllib and tomllib.loads(out).get("developer_instructions") != want:
    sys.exit(1)
sys.stdout.write(out)
PY
  rm -f "$r"
  cat "$out" > "$toml"; rm -f "$out"
}

# Merge each roles/<role>.opencode.json into .agent["fleet-<role>"] of $1 (opencode.json), rewriting
# "{file:./roles/<role>.md}" to the absolute roles dir. Idempotent. Skips a gone 1.0 desk (fc_role_gone, issue #653) and drops the agents of retired roles
# (FC_RETIRED_ROLES, and FC_GONE_RETIRE), and fails when any {file:...} it writes, or any left on a fleet-* agent, is missing:
# OpenCode rejects the whole config over one bad {file:} path, so every lane on it would exit 1.
# one agent's own permission with fleet-probe_* denied (see fc_install_opencode_roles); a jq filter on the agent object
FC_OC_PROBE_DENY='(.permission = (((.permission // {}) | if type == "string" then {"*": .} else . end) + {"fleet-probe_*": "deny"}))'
fc_oc_agent_sum() { # opencode.json agent: the checksum of that agent's entry, empty when there is none
  [ -f "$1" ] || return 0
  { jq -cS --arg r "$2" '.agent[$r] // empty' "$1" 2>/dev/null || true; } | cksum | awk '$2 > 0 {print $1 "-" $2}'
}
fc_install_opencode_roles() {
  local target=$1 f role found=0 ref missing old pdir was now
  fc_gone_roles
  old=$(for r in $FC_RETIRED_ROLES $FC_GONE_RETIRE; do printf '"fleet-%s",' "$r"; done); old="[${old%,}]"
  if [ -f "$target" ] && jq -e --argjson o "$old" '(.agent // {}) | keys | any(. as $k | $o | index($k))' "$target" >/dev/null 2>&1; then
    fc_jq_edit "$target" "retired opencode agents $(jq -r --argjson o "$old" '[(.agent // {}) | keys[] | select(. as $k | $o | index($k))] | join(", ")' "$target")" \
      --argjson o "$old" '.agent |= with_entries(select(.key as $k | $o | index($k) | not))'
    [ "$FC_DRY" = 1 ] || fc_say "kept: $target as it was, with those agents, is in $target.fleet-bak.$FC_RUN_ID"
  fi
  for f in "$FC_ROLES_DIR"/*.opencode.json; do
    [ -f "$f" ] || continue
    found=1
    role=$(basename "$f" .opencode.json)
    if fc_role_gone "$role"; then continue; fi  # issue #653: a retired 1.0 desk
    jq -e . "$f" >/dev/null 2>&1 || fc_die "$f is not valid JSON"
    pdir=$FC_ROLES_DIR
    [ "$FC_RULES_SCOPE" != lanes ] || pdir=$FC_LANES_DIR  # issue #94: a rendered copy, role text + rules
    for ref in $(jq -r '.. | strings | scan("\\{file:\\./roles/([^}]+)\\}") | .[0]' "$f"); do
      [ -f "$FC_ROLES_DIR/$ref" ] || fc_die "$f points at {file:./roles/$ref}, but $FC_ROLES_DIR/$ref does not exist"
      if [ "$FC_RULES_SCOPE" = lanes ]; then
        fc_lane_prompt "$FC_ROLES_DIR/$ref"
        fc_commit "$FC_TMP" "$FC_LANES_DIR/$ref" "opencode lane prompt $ref (role text + fleet rules)"
      fi
    done
    was=$(fc_oc_agent_sum "$target" "fleet-$role")
    # the probe deny (below) goes in here too: a dry run checks each edit against the file on disk, so an agent written
    # without it would read as changed on every refresh, and the 1.0 migration's refresh check would never pass
    fc_jq_edit "$target" "opencode agent fleet-$role" --arg r "fleet-$role" --arg d "$pdir" \
      --slurpfile a "$f" \
      '.agent[$r] = ($a[0] | walk(if type == "string" then (split("{file:./roles/") | join("{file:" + $d + "/")) else . end))
        | if $r == "fleet-probe" then . else .agent[$r] |= '"$FC_OC_PROBE_DENY"' end'
    now=$(fc_oc_agent_sum "$target" "fleet-$role")
    if [ -n "$was" ] && [ "$was" != "$now" ]; then
      fc_replaced "$target#fleet-$role" "$was" "$target (agent fleet-$role)" "$target.fleet-bak.$FC_RUN_ID"
    fi
    fc_remember "$target#fleet-$role" "$now"
  done
  if [ "$found" = 0 ]; then fc_say "no role agents found in $FC_ROLES_DIR (roles/*.opencode.json); skipping"; fi
  # The probe verbs are for fleet-probe only. OpenCode 1.19 turns the global tools["fleet-probe_*"]=false into a
  # deny rule that the global permission (e.g. "allow" from --bypass) overrides, last match wins, so every agent
  # was offered them. An agent's own permission comes after the global ones, so each agent but fleet-probe gets
  # the deny there: every agent in the config plus the built-in build, plan and general.
  fc_jq_edit "$target" "fleet-probe_* denied on every agent but fleet-probe" \
    '.agent = ((.agent // {}) as $a | reduce ((($a | keys) + ["build", "plan", "general"]) | unique[]
        | select(. != "fleet-probe")) as $k ($a; .[$k] = ((.[$k] // {}) | '"$FC_OC_PROBE_DENY"')))'
  if [ "$FC_DRY" = 1 ] || [ ! -f "$target" ]; then return 0; fi
  missing=$(jq -r '(.agent // {}) | to_entries[] | select(.key | startswith("fleet-")) | .key as $k
      | .value | .. | strings | scan("\\{file:([^}]+)\\}") | "\($k) \(.[0])"' "$target" |
    while read -r k path; do
      [ "${path#\~/}" = "$path" ] || path=$HOME/${path#\~/}
      [ -f "$path" ] || printf '  agent %s: {file:%s}\n' "$k" "$path"
    done)
  [ -z "$missing" ] || fc_die "$target has fleet agents whose {file:...} prompt does not exist; OpenCode would reject the config:
$missing"
}

# Write $1/fleet-<role>.json (agents dir) from each roles/<role>.kiro.json: .name = "fleet-<role>" and
# .prompt = the INLINE text of roles/<role>.md (Kiro rejects absolute file:// prompts and silently falls
# back to the default agent, dropping the deny rules). Idempotent; reuses fc_jq_edit for backups.
# Issue #436: a role with a guard file (roles/<role>.guard.json) also gets the role guard as a PreToolUse hook, on top
# of the native deny rules, which miss `sh -c "..."`. A role file's own hooks stay; Kiro's older object form
# ({trigger: [{matcher, command}]}) is rewritten to the list form, since one file can't hold both.
# fleet-probe sets includeMcpJson false, so it gets its servers here: the mesh (inbox) and the read-only
# fleet-probe verbs (docs/design/four-desks.md 2.5).
fc_install_kiro_roles() {
  local dir=$1 f role found=0 p fleet_call hook
  fc_retire_role_files "$dir" .json "kiro agent"
  for f in "$FC_ROLES_DIR"/*.kiro.json; do
    [ -f "$f" ] || continue
    found=1
    role=$(basename "$f" .kiro.json)
    if fc_role_gone "$role"; then continue; fi  # issue #653: a retired 1.0 desk
    jq -e . "$f" >/dev/null 2>&1 || fc_die "$f is not valid JSON"
    [ -f "$FC_ROLES_DIR/$role.md" ] || fc_die "missing $FC_ROLES_DIR/$role.md (prompt text for kiro agent fleet-$role)"
    fc_lane_prompt "$FC_ROLES_DIR/$role.md"; p=$FC_TMP  # issue #94: + the rules in lanes scope
    fleet_call=false
    # Only unrestricted roles get the alternate server. Restricted roles keep the normal per-tool filtering.
    if [ "$role" != probe ] && jq -e '
      .tools == ["*"] and .includeMcpJson != false and ((.mcpServers // {}) | has("fleet") | not)
      and all(.permissions.rules[]?; .capability != "mcp" and .capability != "all")
    ' "$f" >/dev/null; then
      fleet_call=true
      cat "$FC_REPO/roles/kiro-fleet-call.txt" >> "$p"
    fi
    # issue #606: a goal lane has one actor; while Kiro's goal workflow runs, its step works the goal, not main
    if [ "$role" = worker ]; then cat "$FC_REPO/roles/kiro-goal-workflow.txt" >> "$p"; fi
    hook=$(python3 -B "$FC_REPO/lib/fleet_role_guard.py" kiro-entry "$role" "$FC_REPO") && [ -n "$hook" ] \
      || fc_die "can't build the role guard hook for kiro agent fleet-$role"
    fc_jq_edit "$dir/fleet-$role.json" "kiro agent fleet-$role" --arg n "fleet-$role" \
      --rawfile p "$p" --slurpfile a "$f" --argjson hook "$hook" \
      --arg m "$FC_REPO/lib/fleet_mesh.py" --arg q "$FC_REPO/lib/fleet_probe.py" --argjson fleet_call "$fleet_call" \
      '$a[0] | .name = $n | .prompt = $p
       | if (.hooks | type) == "object" then .hooks |= [to_entries[] | .key as $t | .value | to_entries[]
           | {name: "\($t)-\(.key)", trigger: $t, action: {type: "command", command: .value.command}}
             + (if .value.matcher then {matcher: .value.matcher} else {} end)
             + (if (.value.timeout_ms | type) == "number" then {timeout: (.value.timeout_ms / 1000 | ceil)} else {} end)] else . end
       | if $hook then .hooks = (.hooks // []) + [$hook] else . end
       | if $n == "fleet-probe" then .mcpServers = {fleet:{command:"python3",args:[$m,"serve"]},"fleet-probe":{command:"python3",args:[$q,"serve"]}}
         elif $fleet_call then .mcpServers.fleet = {command:"python3",args:[$m,"serve","--kiro"]} else . end'
    rm -f "$p"
  done
  if [ "$found" = 0 ]; then fc_say "no role agents found in $FC_ROLES_DIR (roles/*.kiro.json); skipping"; fi
}

# Write $1/fleet-<role>.md (agy agents dir) from each roles/<role>.agy.md (YAML frontmatter: name, tools,
# inheritMcp) followed by the text of roles/<role>.md as the agent's system prompt. Idempotent.
# The deny rules are not here: fleet launch passes roles/<role>.agy.json as the lane's --settings.
fc_install_agy_roles() {
  local dir=$1 f role found=0 p
  fc_retire_role_files "$dir" .md "agy agent"
  for f in "$FC_ROLES_DIR"/*.agy.md; do
    [ -f "$f" ] || continue
    found=1
    role=$(basename "$f" .agy.md)
    if fc_role_gone "$role"; then continue; fi  # issue #653: a retired 1.0 desk
    [ -f "$FC_ROLES_DIR/$role.md" ] || fc_die "missing $FC_ROLES_DIR/$role.md (prompt text for agy agent fleet-$role)"
    head -1 "$f" | grep -qx -- '---' || fc_die "$f does not start with a --- frontmatter line"
    fc_lane_prompt "$FC_ROLES_DIR/$role.md"; p=$FC_TMP  # issue #94: + the rules in lanes scope
    fc_mktemp
    { cat "$f"; printf '\n'; cat "$p"; } > "$FC_TMP"
    rm -f "$p"
    fc_commit "$FC_TMP" "$dir/fleet-$role.md" "agy agent fleet-$role"
  done
  if [ "$found" = 0 ]; then fc_say "no role agents found in $FC_ROLES_DIR (roles/*.agy.md); skipping"; fi
}

# Last step of every installer (issue #9): bring the six desks up, windows deskA (AUTH over ROUTE | DECIDE) and deskB
# (WATCH | LEARN over BROWSE), with this CLI. OUTBOX (#151) is opt-in and stays down unless roles.toml desks names it. Idempotent (live desks are left alone). --no-desks or FLEET_NO_DESKS=1 skips it;
# --dry-run prints the command. Uses this repo's bin/fleet (FLEET_BIN overrides), not whatever `fleet` is on PATH.
# issue #284: record that the kit is installed for <cli>, so `fleet doctor install` checks that CLI (and only the CLIs
# with a marker, a roster lane, kit files in their config, or a FLEET_CLIS entry). One file per CLI, never in a dry run.
fc_mark_installed() { # cli
  [ "$FC_DRY" = 1 ] && return 0
  [ -n "${FC_NOTE_LATER:-}" ] || fc_unknown_note  # an installer's last step; a refresh says it once for every CLI
  mkdir -p "$FC_FLEET_DIR/installed" && printf 'v%s %s\n' "$(tr -d ' \n' < "$FC_REPO/VERSION" 2>/dev/null)" \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$FC_FLEET_DIR/installed/$1" || fc_warn "could not write $FC_FLEET_DIR/installed/$1"
}

# issue #1021: the Fleet UI page of this version, ready built, so nobody needs bun and a first open works offline. Never
# a reason to fail an install: without it Fleet UI gets or builds the page when it opens.
fc_ui_page() {
  [ -f "$FC_REPO/lib/fleet_ui_page.py" ] || return 0
  if [ "$FC_DRY" = 1 ]; then fc_say "would run: fleet ui page (the ready built Fleet UI page of this version)"; return 0; fi
  python3 "$FC_REPO/lib/fleet_ui.py" page || true
}

fc_desks_up() { # cli
  local cli=$1 fb=${FLEET_BIN:-$FC_REPO/bin/fleet}
  if [ "$FC_DESKS" = 0 ]; then fc_say "skipped: fleet desks up (--no-desks)"; return 0; fi
  if [ "$FC_DRY" = 1 ]; then fc_say "would run: $fb desks up --cli $cli"; return 0; fi
  # issue #1049: a desk can't start on a Claude Code that is not signed in. Only a plain "no" skips the step
  local signed=0 binary
  if [ "$cli" = claude ]; then
    . "$FC_REPO/lib/fleet_cli_bin.sh"
    if binary=$(fleet_cli_bin claude); then
      python3 "$FC_REPO/lib/fleet_first_prompt.py" signed-in "$binary" || signed=$?
    fi
  fi
  if [ "$signed" = 1 ]; then
    fc_say "skipped: fleet desks up (Claude Code is not signed in yet)"
    FC_NEXT="next: run claude, sign in, then: fleet desks up --cli $cli"  # the installer prints it as its last line
    return 0
  fi
  fc_say "running: $fb desks up --cli $cli"
  "$fb" desks up --cli "$cli" || fc_die "fleet desks up failed (install itself is done); rerun it by hand: fleet desks up --cli $cli, or install with --no-desks"
}
