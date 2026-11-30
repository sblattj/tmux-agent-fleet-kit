#!/usr/bin/env bash
# install/claude.sh: install the fleet kit for Claude Code.
#   - copies skills/* to ~/.claude/skills/ (--link: symlinks each skill dir to this checkout instead, so
#     `fleet update` moves them with no reinstall; a copied dir is moved to a backup under $FLEET_STATE first)
#   - renders rules/AGENTS.fleet.md to ~/.config/fleet/AGENTS.fleet.md and puts one @ import of it in
#     ~/.claude/CLAUDE.md (between the fleet-rules markers; an old inline block is replaced in place). A CLAUDE.md
#     that is a symlink or sits in a git repo (dotfiles) is not touched: a WARN prints the line to add (issue #80)
#   - installs no role files: roles are passed per launch (--settings and --append-system-prompt-file
#     point at roles/<role>.claude.json and roles/<role>.md in this repo)
#   - symlinks bin/fleet, bin/fleet-goal and bin/tafk into <prefix>/bin
#   - turns off Claude's two install-a-plugin dialogs in ~/.claude.json (lspRecommendationDisabled,
#     claudeCodeHints.disabled): they take over a lane's prompt, so wakes defer until someone answers (#69)
# Flags: --dry-run  --no-desks (skip the closing `fleet desks up --cli claude`)  --prefix DIR (default $HOME/.local)  --mesh  --trust DIR  --trust-only
#   --mesh   also register the fleet-mesh MCP server (needed for mixed fleets: Claude lanes reaching Codex/OpenCode)
#   --trust  mark DIR as trusted in ~/.claude.json (/goal needs a trusted workspace)
#   --trust-only  with --trust: only mark the dir trusted, install nothing else
#   --link   symlink the skills instead of copying them (issue #81)
#   --allow-git-dir  write into ~/.claude even when it sits inside a git work tree (otherwise: exit 1, nothing
#            written, and the .gitignore lines are printed); --gitignore also appends those lines to its .gitignore.
#            It also lets the installer edit a symlinked or git-tracked CLAUDE.md (without a backup in the repo)
# Placeholders come from FLEET_HUMAN / FLEET_DECIDE / FLEET_ROUTE.
set -eu
. "$(cd "$(dirname "$0")" && pwd)/common.sh"

MESH=0 TRUST_ONLY=0
while [ $# -gt 0 ]; do
  if fc_common_flag "$@"; then shift "$FC_SHIFT"; continue; fi
  case $1 in
    --mesh) MESH=1; shift ;;
    --trust-only) TRUST_ONLY=1; shift ;;
    -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
    *) fc_die "unknown flag $1 (see --help)" ;;
  esac
done

fc_need jq
CLAUDE_BIN=${FLEET_CLAUDE_BIN:-claude}

if [ "$TRUST_ONLY" = 1 ]; then
  [ -n "$FC_TRUST" ] || fc_die "--trust-only needs --trust DIR"
  dir=$(fc_trust_dir)
  fc_jq_edit "$HOME/.claude.json" "trust $dir" --arg d "$dir" '.projects[$d].hasTrustDialogAccepted = true'
  fc_say "done: trusted $dir"; exit 0
fi

fc_guard_skills "$HOME/.claude/skills"  # issue #81: before any write
fc_link_bins
fc_copy_skills "$HOME/.claude/skills"
fc_claude_import "$HOME/.claude/CLAUDE.md"  # issue #80: a symlinked or git-tracked CLAUDE.md is left alone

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

fc_desks_up claude
fc_say "done: Claude Code install (rules in ~/.claude/CLAUDE.md, skills in ~/.claude/skills)"
