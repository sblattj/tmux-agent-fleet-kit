#!/usr/bin/env bash
# Provision the release gate's Linux machine to match the Linux CI job (.github/workflows/tests.yml, job suite on
# ubuntu-latest). test/release_gate_linux_leg.sh pipes this file into `orb -m MACHINE -u root bash -s -- NODE BUN`, so
# it runs as root inside the OrbStack machine (never sudo on the Mac). Idempotent: a marker per tool set means a
# provisioned machine only prints its tool versions.
#
# CI's tools: tmux jq zsh sqlite3 from the Ubuntu archive (the same release as this machine: ubuntu 26.04), node from
# the runner image, bun from oven-sh/setup-bun, plus bash python3 git perl lsof gh and a Chromium-family browser
# from the image. Node and bun are pinned to
# the versions CI's "Check tools" step printed and checked against the vendors' SHASUMS256.txt.
set -euo pipefail
NODE_VERSION=${1:?node version}
BUN_VERSION=${2:?bun version}
PLAYWRIGHT_VERSION=${3:?playwright version}
MARK_DIR=/var/lib/tafk-gate
MARK="$MARK_DIR/provisioned-node$NODE_VERSION-bun$BUN_VERSION-pw$PLAYWRIGHT_VERSION-v3"

case "$(uname -m)" in
  aarch64|arm64) node_arch=arm64; bun_arch=aarch64 ;;
  x86_64|amd64) node_arch=x64; bun_arch=x64 ;;
  *) echo "provision: unsupported arch $(uname -m)" >&2; exit 1 ;;
esac

if [ ! -e "$MARK" ]; then
  export DEBIAN_FRONTEND=noninteractive
  dpkg --configure -a  # a leg stopped in the middle of an install leaves packages half set up (#874)
  apt-get -o Acquire::Retries=3 update -q
  apt-get -o Acquire::Retries=3 install -y -q --no-install-recommends curl ca-certificates gpg python3
  # git: the runner image takes it from the git-core PPA (CI printed a newer git than the Ubuntu archive has). Add it
  # when it serves this release; the signing key's fingerprint comes from Launchpad's API and must match the key.
  . /etc/os-release
  if curl -fsSI "https://ppa.launchpadcontent.net/git-core/ppa/ubuntu/dists/$VERSION_CODENAME/Release" >/dev/null 2>&1; then
    fpr=$(curl -fsSL https://launchpad.net/api/1.0/~git-core/+archive/ubuntu/ppa \
      | python3 -c 'import json,sys; print(json.load(sys.stdin)["signing_key_fingerprint"])')
    curl -fsSL "https://keyserver.ubuntu.com/pks/lookup?op=get&options=mr&search=0x$fpr" | gpg --dearmor > /tmp/git-core.gpg
    gpg --show-keys --with-colons /tmp/git-core.gpg | grep -q "^fpr:::::::::$fpr:" || { echo "provision: git-core key does not match $fpr" >&2; exit 1; }
    install -m 0644 /tmp/git-core.gpg /usr/share/keyrings/tafk-git-core.gpg
    printf 'Types: deb\nURIs: https://ppa.launchpadcontent.net/git-core/ppa/ubuntu/\nSuites: %s\nComponents: main\nSigned-By: /usr/share/keyrings/tafk-git-core.gpg\n' \
      "$VERSION_CODENAME" > /etc/apt/sources.list.d/tafk-git-core.sources
    apt-get -o Acquire::Retries=3 update -q
  else
    echo "provision: WARNING the git-core PPA has no $VERSION_CODENAME release; git comes from the Ubuntu archive, older than CI's"
  fi
  # gh: the runner image has GitHub's CLI from GitHub's own apt repo (tests that need it skip without it)
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/tafk-githubcli.gpg
  chmod 0644 /usr/share/keyrings/tafk-githubcli.gpg
  printf 'Types: deb\nURIs: https://cli.github.com/packages\nSuites: stable\nComponents: main\nSigned-By: /usr/share/keyrings/tafk-githubcli.gpg\n' \
    > /etc/apt/sources.list.d/tafk-githubcli.sources
  apt-get -o Acquire::Retries=3 update -q
  apt-get -o Acquire::Retries=3 install -y -q --no-install-recommends \
    tmux jq zsh sqlite3 git perl python3 curl ca-certificates unzip xz-utils procps lsof util-linux gh

  tmp=$(mktemp -d)
  trap 'rm -rf "${tmp:?}"' EXIT

  nd="node-v$NODE_VERSION-linux-$node_arch"
  curl -fsSL --retry 3 -o "$tmp/$nd.tar.xz" "https://nodejs.org/dist/v$NODE_VERSION/$nd.tar.xz"
  curl -fsSL --retry 3 -o "$tmp/node.sums" "https://nodejs.org/dist/v$NODE_VERSION/SHASUMS256.txt"
  (cd "$tmp" && grep " $nd.tar.xz\$" node.sums | sha256sum -c -)
  rm -rf "/opt/$nd"
  tar -C /opt -xJf "$tmp/$nd.tar.xz"
  for b in node npm npx; do ln -sfn "/opt/$nd/bin/$b" "/usr/local/bin/$b"; done

  bz="bun-linux-$bun_arch.zip"
  curl -fsSL --retry 3 -o "$tmp/$bz" "https://github.com/oven-sh/bun/releases/download/bun-v$BUN_VERSION/$bz"
  curl -fsSL --retry 3 -o "$tmp/bun.sums" "https://github.com/oven-sh/bun/releases/download/bun-v$BUN_VERSION/SHASUMS256.txt"
  (cd "$tmp" && grep " $bz\$" bun.sums | sha256sum -c -)
  unzip -q -o "$tmp/$bz" -d "$tmp/bun"
  install -m 0755 "$tmp/bun/bun-linux-$bun_arch/bun" /usr/local/bin/bun

  # a Chromium-family browser for the browser tests: the runner image has Google Chrome, which has no linux-arm64
  # build, so both arches get Playwright's Chromium (pinned, with its system deps) as `chromium` on PATH
  export PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers
  (cd "$tmp" && npx -y "playwright@$PLAYWRIGHT_VERSION" install --with-deps chromium)
  chrome=$(find /opt/pw-browsers -path '*/chromium-*/chrome-linux*/chrome' -type f | sort | tail -n 1)
  [ -n "$chrome" ] || { echo "provision: no Playwright chromium binary" >&2; exit 1; }
  ln -sfn "$chrome" /usr/local/bin/chromium

  mkdir -p "$MARK_DIR"
  date -u +%Y-%m-%dT%H:%M:%SZ > "$MARK"
  echo "provision: installed (marker $MARK)"
else
  echo "provision: already provisioned ($MARK)"
fi

for t in bash python3 tmux jq zsh git perl node bun sqlite3 lsof gh chromium setsid flock; do
  command -v "$t" >/dev/null || { echo "provision: $t is not installed" >&2; exit 1; }
done
