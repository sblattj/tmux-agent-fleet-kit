#!/usr/bin/env bash
# install/codex.sh: install the fleet kit for Codex CLI.
#   - replaces or appends the fleet rules block in $CODEX_HOME/AGENTS.md (CODEX_HOME defaults to ~/.codex)
#   - adds or updates the fleet MCP entry in $CODEX_HOME/config.toml, forwarding FLEET_NAME
#   - --uninstall removes the fleet MCP entry only, preserving the rest of config.toml
#   - writes ${CODEX_HOME:-~/.codex}/fleet-<role>.config.toml from roles/<role>.codex.toml (prints
#     `no role profiles found` when none exist); FLEET_ROLES_DIR overrides the roles directory
#   - writes ${CODEX_HOME:-~/.codex}/rules/fleet-outbox.rules (issue #175: forbids outbox send in codex sessions)
#   - symlinks bin/fleet, bin/fleet-goal and bin/tafk into <prefix>/bin
# Flags: --dry-run  --no-desks (skip the closing `fleet desks up --cli codex`)  --prefix DIR (default $HOME/.local)  --trust DIR
#   --human NAME, --decide NAME, --route NAME  rename (saved in rules.env; issue #540)
#   --trust  append [projects."DIR"] trust_level = "trusted" to $CODEX_HOME/config.toml (for hand-run codex; fleet launch trusts its --dir per launch)
# Placeholders come from rules.env; FLEET_HUMAN / FLEET_DECIDE / FLEET_ROUTE fill only a name it does not have.
set -eu
. "$(cd "$(dirname "$0")" && pwd)/common.sh"

action=install
while [ $# -gt 0 ]; do
  if fc_common_flag "$@"; then shift "$FC_SHIFT"; continue; fi
  case $1 in
    --uninstall) action=uninstall; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) fc_die "unknown flag $1 (see --help)" ;;
  esac
done

fc_require_python
fc_guard_inherited  # issue #615: no write to the live config through a lane-inherited override
if [ "$action" = uninstall ]; then fc_own_home uninstall; else fc_adopt_state; fi
CXH=${CODEX_HOME:-$HOME/.codex}
CFG=$CXH/config.toml
STATE=${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet}

trust=
if [ -n "$FC_TRUST" ]; then
  [ "$action" != uninstall ] || fc_die "--uninstall cannot be combined with --trust"
  trust=$(fc_trust_dir)
fi
if [ "$action" != uninstall ] || [ -f "$CFG" ]; then
  fc_mktemp; out=$FC_TMP
  if ! python3 "$FC_REPO/lib/fleet_codex_config.py" "$CFG" "$out" "$FC_REPO/lib/fleet_mesh.py" "$STATE" "$trust" "$action"; then
    rm -f "$out"
    exit 1
  fi
  fc_commit "$out" "$CFG" "Codex fleet MCP entry ($action)"
fi
if [ "$action" = uninstall ]; then exit 0; fi

fc_link_bins
fc_write_fleet_md
if [ "$FC_RULES_SCOPE" = lanes ]; then  # issue #94: the role profiles carry the rules (fc_install_codex_roles)
  fc_remove_block "$CXH/AGENTS.md"
else
  fc_upsert_rules "$CXH/AGENTS.md"  # Codex has no include: the rendered rules are merged into the block
fi
fc_install_codex_roles
fc_install_codex_outbox_rules

fc_mark_installed codex
fc_ui_page
fc_desks_up codex
fc_say "done: Codex install (rules in $CXH/AGENTS.md)"
