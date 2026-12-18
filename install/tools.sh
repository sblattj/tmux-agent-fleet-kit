#!/usr/bin/env bash
# install/tools.sh: the tools half of the new-person bootstrap (issue #872). bootstrap.sh calls it after its brew step.
#   bash install/tools.sh [--dry-run] [--yes] [--browser NAME] [--only T,T] [--skip T,T] [--no-mcp] [--whosaid-full]
# Same entry point on macOS and inside WSL 2 (Ubuntu); FLEET_BOOTSTRAP_OS overrides the platform.
# Installs agentic-password-injector, macsub, ach (npm), whosaid (PyPI, one pin per platform) and the agent-chandlery skills (git
# tag + commit pin) at the versions pinned in deps/tools/,
# each only after its provenance checks out; verifies cdp-toolkit; links bin/fleet-cdp-browser and exports the
# chosen browser as CDP_BROWSER_APP; registers the injector and whosaid MCP servers. Details:
# lib/fleet_bootstrap_tools.py. Exit 0 ok, 1 a tool failed, 2 bad usage.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
command -v python3 >/dev/null 2>&1 || { echo "FAIL tools: python3 is not on PATH" >&2; exit 1; }
exec python3 "$here/../lib/fleet_bootstrap_tools.py" "$@"
