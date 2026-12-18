#!/usr/bin/env bash
# install/linux-root.sh: the root half of bootstrap.sh on Ubuntu or Debian (WSL 2 included), issue #916.
# Installs the apt packages the fleet needs: tmux mosh jq git curl unzip xz-utils python3 ca-certificates, and gh from
# GitHub's own apt repo (cli.github.com/packages). Idempotent: installed packages are left alone. Run it as root, once:
#
#   sudo bash install/linux-root.sh
#   wsl.exe -u root -- bash -c 'curl -fsSL https://raw.githubusercontent.com/sblattj/tmux-agent-fleet-kit/main/install/linux-root.sh | bash'
#
# Then run bootstrap.sh as yourself (never as root): node, bun, uv and Claude Code go under your own home.
# --dry-run prints what it would install and changes nothing (no root needed).
set -eu
dry=0
case ${1:-} in --dry-run|-n) dry=1 ;; -h|--help) sed -n '2,10p' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null | sed 's/^# \{0,1\}//'; exit 0 ;; "") ;; *) echo "ERROR: unknown arg $1" >&2; exit 2 ;; esac
pkgs="tmux mosh jq git curl unzip xz-utils python3 ca-certificates"
keyring=/etc/apt/keyrings/githubcli-archive-keyring.gpg
list=/etc/apt/sources.list.d/github-cli.list
keyurl=https://cli.github.com/packages/githubcli-archive-keyring.gpg

if [ "$dry" = 1 ]; then
  echo "[dry-run] would run: apt-get update && apt-get install -y --no-install-recommends $pkgs"
  echo "[dry-run] would add GitHub's apt repo for gh: $keyurl -> $keyring, $list (https://cli.github.com/packages stable main)"
  echo "[dry-run] would run: apt-get install -y gh"
  exit 0
fi
if [ "$(id -u)" != 0 ]; then
  echo "FAIL run this as root (sudo bash $0, or from Windows: wsl.exe -u root ...); bootstrap.sh itself runs as you" >&2
  exit 1
fi
command -v apt-get >/dev/null 2>&1 || { echo "FAIL no apt-get: this script is for Ubuntu or Debian" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive
need=
for p in $pkgs; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' || need="$need $p"; done
if [ -n "$need" ]; then
  echo "==> apt-get install$need"
  apt-get update -qq
  # shellcheck disable=SC2086
  apt-get install -y -qq --no-install-recommends $need
else
  echo "    ok: $pkgs already installed"
fi
if dpkg-query -W -f='${Status}' gh 2>/dev/null | grep -q 'install ok installed'; then
  echo "    ok: gh already installed"
else
  echo "==> gh from GitHub's apt repo"
  install -d -m 0755 /etc/apt/keyrings
  tmp=$(mktemp)
  curl -fsSL -o "$tmp" "$keyurl"
  install -m 0644 "$tmp" "$keyring"; rm -f "$tmp"
  echo "deb [arch=$(dpkg --print-architecture) signed-by=$keyring] https://cli.github.com/packages stable main" > "$list"
  apt-get update -qq
  apt-get install -y -qq gh
fi
echo "==> done; now run bootstrap.sh as yourself (not root)"
