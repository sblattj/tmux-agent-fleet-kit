#!/usr/bin/env bash
# install/claude.sh: install the fleet kit for Claude Code.
#   - installs the kit as the Claude Code plugin `fleet` (issue #79): `claude plugin marketplace add <this checkout>`
#     and `claude plugin install fleet@fleet-kit --scope user`. The plugin loads IN PLACE from this checkout: the
#     skills (as fleet:<name>), the fleet mesh MCP server, the pinned cdp-toolkit MCP server and the skill add-on
#     hook. Nothing is written under ~/.claude/skills, and `fleet update` moves the skills with the checkout.
#     An old copied or linked kit skill in ~/.claude/skills is reported, never deleted: a copy equal to this kit gets
#     an `rm -rf` hint, one that differs (an older release or local edits) a `mv` to a backup dir (issue #284).
#     A plugin whose fleet-kit marketplace dir is gone (the checkout was moved or deleted) is re-pointed here with
#     `claude plugin marketplace add <this checkout>`, which re-points the marketplace in place (issue #284); one
#     loading from another checkout that still exists is left alone, with that one command to move it.
#     When ~/.claude/settings.json is a symlink or sits in a git repo (dotfiles), claude would write into it, so the
#     installer runs nothing and prints the two settings keys to add by hand (claude installs the plugin from them)
#   - installs the pinned cdp-toolkit once (bin/fleet-cdp-toolkit install; --no-cdp-toolkit or FLEET_CDP_INSTALL=0
#     skips it, and the plugin's cdp-toolkit server then downloads the pinned version on each start)
#   - renders rules/AGENTS.fleet.md to ~/.config/fleet/AGENTS.fleet.md and puts one @ import of it in
#     ~/.claude/CLAUDE.md (between the fleet-rules markers; an old inline block is replaced in place). A CLAUDE.md
#     that is a symlink or sits in a git repo (dotfiles) is not touched: a WARN prints the line to add (issue #80).
#     --rules-scope lanes (issue #94): no import; an existing fleet import is taken out (same symlink/git rule), and
#     fleet launch passes the rules with each lane's role prompt, so only fleet lanes see them
#   - installs no role files: roles are passed per launch (--settings and --append-system-prompt-file
#     point at roles/<role>.claude.json and roles/<role>.md in this repo; lanes also get --plugin-dir <checkout>)
#   - symlinks bin/fleet, bin/fleet-goal and bin/tafk into <prefix>/bin
#   - turns off Claude's two install-a-plugin dialogs in ~/.claude.json (lspRecommendationDisabled,
#     claudeCodeHints.disabled): they take over a lane's prompt, so wakes defer until someone answers (#69)
# Flags: --dry-run  --no-desks (skip the closing `fleet desks up --cli claude`)  --prefix DIR (default $HOME/.local)  --mesh  --trust DIR  --trust-only
#   --mesh   also register the fleet-mesh MCP server user-wide (the plugin already serves it as plugin:fleet:fleet,
#            so with the plugin on every session loads the mesh twice; fleet doctor install flags that, #756)
#   --trust  mark DIR as trusted in ~/.claude.json (/goal needs a trusted workspace)
#   --trust-only  with --trust: only mark the dir trusted, install nothing else
#   --no-cdp-toolkit  skip installing the pinned cdp-toolkit
#   --allow-git-dir  let the installer edit a symlinked or git-tracked CLAUDE.md (without a backup in the repo), and
#            run `claude plugin install` even when ~/.claude/settings.json is symlinked or git-tracked
#   --rules-scope global|lanes  where the fleet rules load (default: the scope saved in rules.env, else global)
#   --link   has no effect here any more: the plugin loads the skills from the checkout (agy still uses it)
#   --plugin-only  only re-point a stale fleet-kit marketplace at this checkout, nothing else (what `fleet update` runs)
#   --human NAME, --decide NAME, --route NAME  rename: save the name in rules.env and render it (issue #540)
# Placeholders come from rules.env; FLEET_HUMAN / FLEET_DECIDE / FLEET_ROUTE fill only a name it does not have.
set -eu
. "$(cd "$(dirname "$0")" && pwd)/common.sh"

MESH=0 TRUST_ONLY=0 PLUGIN_ONLY=0 CDP=${FLEET_CDP_INSTALL:-1}
while [ $# -gt 0 ]; do
  if fc_common_flag "$@"; then shift "$FC_SHIFT"; continue; fi
  case $1 in
    --mesh) MESH=1; shift ;;
    --trust-only) TRUST_ONLY=1; shift ;;
    --no-cdp-toolkit) CDP=0; shift ;;
    --plugin-only) PLUGIN_ONLY=1; shift ;;
    -h|--help) sed -n '2,38p' "$0"; exit 0 ;;
    *) fc_die "unknown flag $1 (see --help)" ;;
  esac
done

fc_require_python
fc_guard_inherited  # issue #615: no write to the live config through a lane-inherited override
if [ "$PLUGIN_ONLY" = 1 ]; then fc_own_home home; elif [ "$TRUST_ONLY" = 0 ]; then fc_adopt_state; fi
fc_need jq
CLAUDE_BIN=${FLEET_CLAUDE_BIN:-claude}
if ! command -v "$CLAUDE_BIN" >/dev/null 2>&1; then  # issue #542: a lane finds it off PATH too (~/.local/bin), so do we
  . "$FC_REPO/lib/fleet_cli_bin.sh"
  if found=$(fleet_cli_bin claude); then CLAUDE_BIN=$found; fi
fi

if [ "$TRUST_ONLY" = 1 ]; then
  [ -n "$FC_TRUST" ] || fc_die "--trust-only needs --trust DIR"
  dir=$(fc_trust_dir)
  fc_jq_edit "$HOME/.claude.json" "trust $dir" --arg d "$dir" '.projects[$d].hasTrustDialogAccepted = true'
  fc_say "done: trusted $dir"; exit 0
fi

PLUGIN_ID=fleet@fleet-kit MKT=fleet-kit
SETTINGS=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json
# one claude call, bounded (a hung CLI must not hang the install), stdin closed
# (the call runs in its own process group, and the whole group is killed at the deadline, so a child it left
# behind cannot hold the output pipe open)
cl() {
  perl -e '$t = shift; my $p = fork; die "fork: $!" unless defined $p;
    if (!$p) { setpgrp(0, 0); exec @ARGV or exit 127 }
    $SIG{ALRM} = sub { kill "TERM", -$p; select(undef, undef, undef, 0.5); kill "KILL", -$p; exit 124 };
    alarm $t; waitpid($p, 0); exit($? & 127 ? 128 + ($? & 127) : $? >> 8)' \
    "${FLEET_CLAUDE_CALL_TIMEOUT:-60}" "$CLAUDE_BIN" "$@" </dev/null
}
# the fleet-kit marketplace source in settings.json: its directory path, else the source as JSON, else empty
mkt_source() {
  [ -f "$SETTINGS" ] || return 0
  jq -r --arg m "$MKT" '.extraKnownMarketplaces[$m].source // empty
    | if .source == "directory" then .path else tojson end' "$SETTINGS" 2>/dev/null || true
}
# the plugin as `claude plugin list --json` sees it: ok | disabled | absent | unknown (the call failed) | gone:<dir> | elsewhere:<dir>
# gone: the fleet-kit marketplace is a directory that no longer exists (claude 2.1.334 then lists the plugin with
# readFromFolder null and keeps serving its cached copy; issue #284)
plugin_state() {
  local row dir en src
  row=$(cl plugin list --json 2>/dev/null) || { echo unknown; return; }
  row=$(printf '%s\n' "$row" | jq -r --arg id "$PLUGIN_ID" \
    '[.[]? | select(.id == $id)][0] // empty | "\(.enabled)\t\(.readFromFolder // "")"' 2>/dev/null) || row=
  [ -n "$row" ] || { echo absent; return; }
  en=${row%%$'\t'*}; dir=${row#*$'\t'}
  if [ -z "$dir" ] || [ ! -d "$dir" ]; then
    src=$(mkt_source)
    case $src in
      /*) if [ -d "$src" ]; then echo "elsewhere:$src"; else echo "gone:$src"; fi ;;
      "") echo "gone:${dir:-?}" ;;
      *) echo "elsewhere:$src" ;;
    esac
  elif [ "$(fc_phys "$dir")" != "$(fc_phys "$FC_REPO")" ]; then echo "elsewhere:$dir"
  elif [ "$en" = true ]; then echo ok; else echo disabled; fi
}
# settings.json belongs to dotfiles (symlink or git): print the keys to set by hand and write nothing
settings_managed() {
  local keys
  fc_md_managed "$SETTINGS" && [ "$FC_ALLOW_GIT" != 1 ] || return 1
  keys=$(jq -cn --arg m "$MKT" --arg r "$FC_REPO" --arg id "$PLUGIN_ID" \
    '{extraKnownMarketplaces: {($m): {source: {source: "directory", path: $r}}}, enabledPlugins: {($id): true}}')
  fc_warn "not running claude plugin $1: $SETTINGS is $FC_MD_WHY (claude would write into it; nothing written)."
  fc_warn "set these two keys in $FC_MD_SRC${FC_MD_ROOT:+ in the repo $FC_MD_ROOT} (claude loads the plugin from them at the next start):"
  printf '    %s\n' "$keys" >&2
  # that path is this machine's checkout; a dotfiles repo shared across machines would carry it to boxes without it
  local shown
  shown=$(fc_tilde "$FC_REPO")
  # FC_REPO is physical, so a HOME reached through a link (/tmp on macOS) is matched physically too
  [ "$shown" != "$FC_REPO" ] || shown=$(HOME=$(fc_phys "$HOME"); fc_tilde "$FC_REPO")
  fc_warn "that path is this machine's kit checkout ($shown); if the file is shared with other machines, each one needs the path of its own checkout there"
  fc_warn "or rerun with --allow-git-dir to let claude write them"
  return 0
}
# issue #284: the marketplace dir is gone, so point it at this checkout. `claude plugin marketplace add <dir>` over the
# existing name re-points it in place (claude 2.1.334: "now points at dir:<new>"), so no `marketplace remove` first
# (that step is the one that failed with "Marketplace 'fleet-kit' not found" in the issue).
repoint_plugin() {
  local was=$1 add="$CLAUDE_BIN plugin marketplace add $FC_REPO" st
  settings_managed "marketplace add" && return 1  # still the old one until the keys are set by hand
  if [ "$FC_DRY" = 1 ]; then fc_say "would re-point: claude plugin marketplace $MKT $was (gone) -> $FC_REPO ($add)"; return 0; fi
  if ! cl plugin marketplace add "$FC_REPO" >/dev/null; then fc_warn "failed or timed out: $add (run it by hand)"; return 1; fi
  st=$(plugin_state)
  if [ "$st" = absent ] || [ "$st" = unknown ] || [ "$st" = disabled ]; then
    cl plugin install "$PLUGIN_ID" --scope user >/dev/null || { fc_warn "failed or timed out: $CLAUDE_BIN plugin install $PLUGIN_ID --scope user (run it by hand)"; return 1; }
    st=$(plugin_state)
  fi
  if [ "$st" = ok ]; then fc_say "re-pointed: claude plugin marketplace $MKT $was (gone) -> $FC_REPO"; return 0; fi
  fc_warn "re-pointed the $MKT marketplace at $FC_REPO, but claude plugin list shows $PLUGIN_ID as: $st; check: $CLAUDE_BIN plugin list"
  return 1
}
# issue #79: the kit as the plugin `fleet`, loaded in place from this checkout (claude reads the marketplace dir)
claude_plugin() {
  local add="$CLAUDE_BIN plugin marketplace add $FC_REPO" ins="$CLAUDE_BIN plugin install $PLUGIN_ID --scope user" st
  if ! command -v "$CLAUDE_BIN" >/dev/null 2>&1; then
    if [ "$FC_DRY" = 1 ]; then fc_say "would run (claude not on PATH now): $add && $ins"; return 0; fi
    fc_warn "claude is not on PATH: the fleet plugin is not installed. Lanes still load it (--plugin-dir); for your own sessions run: $add && $ins"
    return 0
  fi
  st=$(plugin_state)
  case $st in
    ok) fc_say "unchanged: plugin $PLUGIN_ID (skills fleet:<name>, MCP plugin:fleet:fleet) loads from $FC_REPO"; return 0 ;;
    disabled) fc_warn "plugin $PLUGIN_ID is installed but disabled; leaving it (enable it with: $CLAUDE_BIN plugin enable $PLUGIN_ID)"; return 0 ;;
    gone:*) repoint_plugin "${st#gone:}" || [ "$PLUGIN_ONLY" != 1 ] || return 1; return 0 ;;  # issue #542: fleet update names it
    elsewhere:*)
      fc_warn "plugin $PLUGIN_ID loads from ${st#elsewhere:}, not this checkout; leaving it. To move it here run: $add (re-points the $MKT marketplace in place)"
      return 0 ;;
  esac
  if [ "$PLUGIN_ONLY" = 1 ] && [ "$st" = unknown ]; then fc_warn "failed or timed out: $CLAUDE_BIN plugin list --json"; return 1; fi
  [ "$PLUGIN_ONLY" = 1 ] && return 0  # fleet update: never installs a plugin that was not there
  settings_managed install && return 0
  if [ "$FC_DRY" = 1 ]; then fc_say "would run: $add && $ins"; return 0; fi
  # a failed or hung claude call warns and the install goes on (lanes load the plugin with --plugin-dir anyway)
  if ! cl plugin marketplace add "$FC_REPO" >/dev/null; then fc_warn "failed or timed out: $add (run it by hand)"; return 0; fi
  if ! cl plugin install "$PLUGIN_ID" --scope user >/dev/null; then fc_warn "failed or timed out: $ins (run it by hand)"; return 0; fi
  fc_say "ran: $add && $ins"
  st=$(plugin_state)
  [ "$st" = ok ] || fc_warn "claude plugin list does not show $PLUGIN_ID enabled from $FC_REPO (got: $st); check: $CLAUDE_BIN plugin list"
}
# kit skills an older install copied or linked into ~/.claude/skills: reported, never deleted
old_skills() {
  local d n dst bak
  for d in "$FC_REPO"/skills/*/; do
    [ -d "$d" ] || continue
    n=$(basename "$d"); dst=$HOME/.claude/skills/$n
    if [ -L "$dst" ] && [ "$(fc_phys "$dst")" = "$(fc_phys "${d%/}")" ]; then
      fc_warn "$dst is an old link to this kit's skill (the plugin serves it as fleet:$n now); remove the link with: rm $(fc_tilde "$dst")"
    elif [ -L "$dst" ]; then
      fc_warn "$dst is a symlink to $(readlink "$dst"), not this kit: your own copy, loaded as $n next to the plugin's fleet:$n. Leaving it alone"
    elif [ -e "$dst" ] && diff -rq -x .DS_Store -x __pycache__ "${d%/}" "$dst" >/dev/null 2>&1; then
      fc_warn "$dst is an old copy of the kit skill, the same as this kit (the plugin serves it as fleet:$n now); it is not updated and still loads as $n. Remove it with: rm -rf $(fc_tilde "$dst")"
    elif [ -e "$dst" ]; then
      # issue #284: it may hold local edits, so a move, never rm -rf (fleet doctor install says which release it matches)
      bak=$(fc_state_dir)/install-backups/claude-skills
      fc_warn "$dst is an old copy of the kit skill that differs from this kit (an older release, or local edits: fleet doctor install says which); the plugin serves it as fleet:$n now. Keep any local lines in $(fc_tilde "$FC_FLEET_DIR/skills/$n.local.md") (the per-skill add-on), then move it aside with: mkdir -p $(fc_tilde "$bak") && mv $(fc_tilde "$dst") $(fc_tilde "$bak")/$n.\$(date +%Y%m%d%H%M%S)"
    fi
  done
}

if [ "$PLUGIN_ONLY" = 1 ]; then  # fleet update (issue #284): only re-point a stale marketplace
  command -v "$CLAUDE_BIN" >/dev/null 2>&1 || { fc_warn "claude is not on PATH: the fleet-kit marketplace still points at $(mkt_source); run: $CLAUDE_BIN plugin marketplace add $FC_REPO"; exit 0; }
  claude_plugin || exit 1; exit 0
fi
fc_link_bins
claude_plugin
old_skills
if [ "$FC_LINK" = 1 ]; then fc_say "note: --link has no effect for Claude Code: the plugin loads the skills from $FC_REPO"; fi
if [ "$CDP" = 1 ]; then
  if [ "$FC_DRY" = 1 ]; then fc_say "would run: $FC_REPO/bin/fleet-cdp-toolkit install ($("$FC_REPO/bin/fleet-cdp-toolkit" spec))"
  elif out=$("$FC_REPO/bin/fleet-cdp-toolkit" install 2>&1); then fc_say "$(printf '%s\n' "$out" | tail -1)"
  else fc_warn "fleet-cdp-toolkit install failed (the plugin's cdp-toolkit server downloads the pin on each start until it works): $(printf '%s\n' "$out" | tail -1)"; fi
fi
fc_claude_rules "$HOME/.claude/CLAUDE.md"  # issue #80: a symlinked or git-tracked CLAUDE.md is left alone; #94: lanes scope

# issue #69: both keys live in the global config only (settings.json can't hold them). Read from the Claude Code
# 2.1.332 bundle: the LSP dialog is skipped when `lspRecommendationDisabled === true` (its "Disable all LSP
# recommendations" choice writes that), and the plugin-hint dialog when `claudeCodeHints?.disabled` (its "No, and
# don't show plugin installation hints again" choice writes `claudeCodeHints: {...claudeCodeHints, disabled: true}`).
# Merge-safe: every other key, and claudeCodeHints.plugin, stays; already set means unchanged.
fc_jq_edit "$HOME/.claude.json" "plugin install dialogs off (lspRecommendationDisabled, claudeCodeHints.disabled)" \
  '.lspRecommendationDisabled = true | .claudeCodeHints.disabled = true'

if [ "$MESH" = 1 ]; then
  mesh_cmd="$CLAUDE_BIN mcp add --scope user fleet -- python3 $FC_REPO/lib/fleet_mesh.py serve"
  if command -v "$CLAUDE_BIN" >/dev/null 2>&1; then
    if "$CLAUDE_BIN" mcp list 2>/dev/null | grep -Eq '^fleet[: ]'; then
      fc_say "unchanged: MCP server fleet already registered with claude"
    elif [ "$FC_DRY" = 1 ]; then
      fc_say "would run: $mesh_cmd"
    else
      "$CLAUDE_BIN" mcp add --scope user fleet -- python3 "$FC_REPO/lib/fleet_mesh.py" serve
      fc_say "ran: $mesh_cmd"
    fi
  elif [ "$FC_DRY" = 1 ]; then
    fc_say "would run (claude not on PATH now): $mesh_cmd"
  else
    fc_die "--mesh needs the claude CLI on PATH (or FLEET_CLAUDE_BIN)"
  fi
fi

if [ -n "$FC_TRUST" ]; then
  dir=$(fc_trust_dir)
  # UNVERIFIED: the key name `hasTrustDialogAccepted` under .projects["<dir>"] is not proven on this
  # Claude Code version. If /goal still reports an untrusted workspace, run claude once in the dir and accept.
  fc_jq_edit "$HOME/.claude.json" "trust $dir" --arg d "$dir" '.projects[$d].hasTrustDialogAccepted = true'
fi

fc_mark_installed claude
fc_ui_page
fc_desks_up claude
fc_say "done: Claude Code install (rules in ~/.claude/CLAUDE.md, skills from the fleet plugin as fleet:<name>)"
[ -z "${FC_NEXT:-}" ] || fc_say "$FC_NEXT"
