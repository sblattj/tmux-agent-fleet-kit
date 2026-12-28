#!/usr/bin/env bash
# install/kiro-lane-home.sh: build (or refresh) one kiro lane's own KIRO_HOME for --transport acp (issue #294).
#   install/kiro-lane-home.sh LANE_HOME ROLE [SOURCE_HOME]
# kiro v3 refuses --trust-all-tools under `kiro-cli acp`; its stand-in is the allow-all permission preset at user
# scope. User scope in the shared ~/.kiro would make the human's own kiro allow-all too, so every ACP kiro lane gets
# its own home (login lives outside KIRO_HOME, so it carries over). Written on every launch and reopen:
#   settings/permissions.yaml  policies: [allow-all]          (the danger setting; outside writes and shell, no asks)
#   settings/mcp.json          SOURCE_HOME's servers + fleet  (fleet = python3 <repo>/lib/fleet_mesh.py serve)
#   settings/cli.json          SOURCE_HOME's settings + chat.defaultAgent fleet-ROLE, chat.disableTrustAllConfirmation
#   agents/fleet-<role>.json   from roles/<role>.kiro.json, as install/kiro.sh writes them (deny rules included)
#   hooks/fleet-role-guard.json  the role guard, for every session in this home, goal steps and helpers too (#436)
#   steering/AGENTS.fleet.md   the fleet rules (rules scope global; lanes scope puts them in the agent prompts)
# Never touched: sessions/, session-leases/ and the rest of the lane's own kiro state (a reopen loads from them),
# and SOURCE_HOME (default ${KIRO_HOME:-~/.kiro}), which is only read.
# Prints the lane home on success. Any failure exits non-zero: a lane never starts without its allow-all preset.
set -eu
[ $# -ge 2 ] || { sed -n '2,3p' "$0" >&2; exit 2; }
LH=$1 ROLE=$2 SRC=${3:-${KIRO_HOME:-$HOME/.kiro}}
. "$(cd "$(dirname "$0")" && pwd)/common.sh"
fc_require_python
fc_need jq
case $LH in /*) ;; *) fc_die "lane home must be an absolute path: $LH" ;; esac
. "$FC_REPO/lib/fleet_state_guard.sh"; fleet_state_guard "$FC_REPO" "$LH"  # a work copy builds none in the real records
[ "$(cd "$SRC" 2>/dev/null && pwd -P || printf '%s' "$SRC")" != "$(mkdir -p "$LH" && cd "$LH" && pwd -P)" ] \
  || fc_die "lane home $LH is the source home $SRC: allow-all would leak into every kiro session"
FC_NO_BAK=1  # a generated home: no .fleet-bak copies piling up on every reopen
mkdir -p "$LH/settings" "$LH/agents" "$LH/steering"
{
  fc_mktemp
  printf 'rules: []\npolicies:\n  - allow-all\n' > "$FC_TMP"
  fc_commit "$FC_TMP" "$LH/settings/permissions.yaml" "allow-all preset (user scope, this lane only)"

  # seed from the source home, so the lane keeps the human's MCP servers and model defaults as a tmux lane would
  for f in mcp.json cli.json; do
    if [ ! -f "$LH/settings/$f" ] && [ -f "$SRC/settings/$f" ] && jq -e . "$SRC/settings/$f" >/dev/null 2>&1; then
      cp "$SRC/settings/$f" "$LH/settings/$f"; chmod 600 "$LH/settings/$f"
    fi
  done
  fc_jq_edit "$LH/settings/mcp.json" "fleet MCP" --arg m "$FC_REPO/lib/fleet_mesh.py" \
    '.mcpServers.fleet = {command:"python3",args:[$m,"serve"]}'
  fc_jq_edit "$LH/settings/cli.json" "lane cli.json" --arg a "fleet-$ROLE" \
    '."chat.defaultAgent" = $a | ."chat.disableTrustAllConfirmation" = true'

  fc_install_kiro_roles "$LH/agents"
  python3 "$FC_REPO/lib/fleet_role_guard.py" kiro-home "$ROLE" "$LH" || fc_die "can't write the role guard into $LH/hooks"
  if [ "$FC_RULES_SCOPE" = lanes ]; then rm -f "$LH/steering/AGENTS.fleet.md"
  else fc_render_rules; fc_commit "$FC_TMP" "$LH/steering/AGENTS.fleet.md" "fleet rules (steering)"; fi
} >/dev/null
[ -f "$LH/agents/fleet-$ROLE.json" ] || fc_die "no kiro agent fleet-$ROLE in $LH/agents (roles/$ROLE.kiro.json missing?)"
grep -qx '  - allow-all' "$LH/settings/permissions.yaml" || fc_die "allow-all preset not written to $LH/settings/permissions.yaml"
printf '%s\n' "$LH"
