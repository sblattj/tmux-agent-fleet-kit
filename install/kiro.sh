#!/usr/bin/env bash
# install/kiro.sh: install the fleet kit for Kiro CLI (v3 engine). Uses jq only, never calls kiro-cli.
# Everything lands under ${KIRO_HOME:-$HOME/.kiro}:
#   - steering/AGENTS.fleet.md     the fleet rules (Kiro loads global steering *.md)
#   - settings/mcp.json            .mcpServers.fleet = python3 <repo>/lib/fleet_mesh.py serve
#   - agents/fleet-<role>.json     from roles/<role>.kiro.json, prompt = inline text of roles/<role>.md
#   - settings/cli.json            "chat.disableTrustAllConfirmation": true (lanes always run trust-all)
#   - symlinks bin/fleet, bin/fleet-goal and bin/tafk into <prefix>/bin
# Flags: --dry-run  --no-desks (skip the closing `fleet desks up --cli kiro`)  --prefix DIR (default $HOME/.local)
# Env: KIRO_HOME (default $HOME/.kiro); FLEET_ROLES_DIR overrides the roles dir.
#   --human NAME, --decide NAME, --route NAME  rename (saved in rules.env; issue #540)
# Placeholders come from rules.env; FLEET_HUMAN / FLEET_DECIDE / FLEET_ROUTE fill only a name it does not have.
set -eu
. "$(cd "$(dirname "$0")" && pwd)/common.sh"

while [ $# -gt 0 ]; do
  if fc_common_flag "$@"; then shift "$FC_SHIFT"; continue; fi
  case $1 in
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) fc_die "unknown flag $1 (see --help)" ;;
  esac
done

fc_require_python
fc_guard_inherited  # issue #615: no write to the live config through a lane-inherited override
fc_adopt_state
fc_need jq
KH=${KIRO_HOME:-$HOME/.kiro}

fc_link_bins

fc_say "note: fleet lanes always run Kiro trust-all, so this sets chat.disableTrustAllConfirmation=true in $KH/settings/cli.json"
fc_jq_edit "$KH/settings/cli.json" "kiro cli.json trust-all confirmation off" '."chat.disableTrustAllConfirmation" = true'

mesh_path="$FC_REPO/lib/fleet_mesh.py"
fc_jq_edit "$KH/settings/mcp.json" "fleet MCP in kiro mcp.json" --arg m "$mesh_path" \
  '.mcpServers.fleet = {command:"python3",args:[$m,"serve"]}'

fc_install_kiro_roles "$KH/agents"

fc_write_fleet_md
if [ "$FC_RULES_SCOPE" = lanes ]; then  # issue #94: the fleet agents' inline prompts carry the rules
  fc_rm "$KH/steering/AGENTS.fleet.md" "fleet rules (Kiro steering; rules scope lanes)"
else
  fc_render_rules
  fc_commit "$FC_TMP" "$KH/steering/AGENTS.fleet.md" "fleet rules (Kiro steering)"
fi
if [ -f "$KH/steering/fleet-rules.md" ] && grep -q 'fleet-rules:begin' "$KH/steering/fleet-rules.md"; then
  fc_rm "$KH/steering/fleet-rules.md" "old fleet rules steering file"
fi

fc_mark_installed kiro
fc_ui_page
fc_desks_up kiro
fc_say "done: Kiro install (config in $KH)"
