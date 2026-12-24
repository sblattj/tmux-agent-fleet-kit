#!/usr/bin/env bash
# Issue #1075: coming back from fleet prepare-restart, with a real Claude Code, over a real restart of a machine.
# macOS with OrbStack only. It is not part of the suite: it needs a sign-in and costs tokens.
#
#   FLEET_VM=NAME bash test/live_restart_vm.sh create     an isolated machine (2 CPUs, 3 GB) with this checkout's kit
#   sign in to Claude Code once in that machine
#   FLEET_VM=NAME bash test/live_restart_vm.sh run OUT    four passes, each over a real restart; logs and report.txt in OUT
#   FLEET_VM=NAME bash test/live_restart_vm.sh kit        put this checkout's kit in again
#   FLEET_VM=NAME bash test/live_restart_vm.sh delete     sign out in the machine, then delete it
#
# It only touches a machine it made itself (its id is kept in ~/.cache/fleet-live-restart/NAME.id), and that machine gets
# nothing of this computer but the committed files of the kit. FLEET_VM_CLAUDE pins the Claude Code version.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
VM=${FLEET_VM:?set FLEET_VM to the name of the machine to make and use}
VUSER=dev
IDFILE=$HOME/.cache/fleet-live-restart/$VM.id
CLAUDE_VERSION=${FLEET_VM_CLAUDE:-$(claude --version 2>/dev/null | cut -d' ' -f1)}

die() { echo "FAIL $*" >&2; exit 1; }
info() { orbctl info "${VM:?}" -f json 2>/dev/null; }
mine() {
  [ -s "$IDFILE" ] || die "$VM was not made by this script ($IDFILE is missing): not touching it"
  [ "$(info | jq -r .record.id)" = "$(cat "$IDFILE")" ] || die "$VM is not the machine this script made: not touching it"
  [ "$(info | jq -r '.record.config | .isolated and .isolate_network and (.forward_ssh_agent | not) and ((.mounts // []) == [])')" = true ] \
    || die "$VM is not fully isolated"
}
# vm USER SCRIPT [ARG...]: a clean environment, so nothing of this shell's reaches the machine
vm() {
  local u=$1 s=$2 home; shift 2
  home=/home/$u; [ "$u" != root ] || home=/root
  orb -m "${VM:?}" -u "$u" /usr/bin/env -i HOME="$home" USER="$u" LOGNAME="$u" LANG=C.UTF-8 TERM=xterm-256color \
    PATH="$home/.local/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" /bin/bash -c "cd; $s" _ "$@"
}

# The wall: OrbStack's own network isolation still lets a machine open a port this computer has open on its network
# address (seen 2026-12). So the machine may reach public web addresses and its name server, and its user has no root.
wall() {
  vm root 'cat > wall.sh && bash wall.sh "$1"' "$VUSER" <<'WALL'
set -eu
user=$1
export DEBIAN_FRONTEND=noninteractive
command -v nft >/dev/null || { apt-get update -qq && apt-get install -y -qq --no-install-recommends nftables >/dev/null; }
dns=$(awk '$1 == "nameserver" && $2 ~ /^[0-9.]+$/ { print $2 }' /etc/resolv.conf | paste -sd, -)
[ -n "$dns" ] || { echo "no IPv4 name server" >&2; exit 1; }
cat > /etc/nftables.conf <<NFT
#!/usr/sbin/nft -f
flush ruleset
table inet wall {
  chain out {
    type filter hook output priority 0; policy drop;
    oifname "lo" accept
    ip daddr { $dns } meta l4proto { tcp, udp } th dport 53 accept
    udp sport 68 udp dport 67 accept
    ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 224.0.0.0/3 } drop
    meta nfproto ipv4 tcp dport { 80, 443 } accept
  }
  chain in {
    type filter hook input priority 0; policy drop;
    iifname "lo" accept
    ct state established,related accept
    udp sport 67 udp dport 68 accept
  }
  chain through { type filter hook forward priority 0; policy drop; }
}
NFT
systemctl enable -q nftables
systemctl restart nftables
nft list chain inet wall out | grep -q 'policy drop'
usermod -G "" "$user"
grep -lwE -- "$user" /etc/sudoers.d/* 2>/dev/null | while IFS= read -r f; do rm -f -- "$f"; done
passwd -q -l "$user"
loginctl enable-linger "$user"
if runuser -u "$user" -- sudo -n true 2>/dev/null; then echo "$user still has root" >&2; exit 1; fi
echo "OK wall up"
WALL
}

# A port this computer has open on its network address must not answer from the machine. The control: it answers here.
isolation() {
  local ip port pid rc=0 tmp
  ip=$(ipconfig getifaddr "$(route -n get default | awk '/interface:/ {print $2}')") \
    || die "isolation: no network address on the default route to test with (a VPN?)"
  tmp=$(mktemp -d "${TMPDIR:-/tmp}/vmwall.XXXXXX")
  python3 -c 'import socket,sys,time; s=socket.socket(); s.bind(("0.0.0.0",0)); s.listen(8); print(s.getsockname()[1],flush=True); time.sleep(120)' > "$tmp/port" &
  pid=$!
  for _ in $(seq 100); do [ -s "$tmp/port" ] && break; sleep 0.1; done
  port=$(cat "$tmp/port")
  nc -z -G 3 "$ip" "$port" >/dev/null 2>&1 || { kill "$pid"; die "isolation: the test port does not answer on this computer either"; }
  vm "$VUSER" '
    bad=0
    [ ! -e /Users ] || [ -z "$(ls -A /Users 2>/dev/null)" ] || { echo "FAIL this computer'\''s home folders are visible"; bad=1; }
    [ "$(timeout 10 mac uname -s 2>/dev/null)" != Darwin ] || { echo "FAIL the mac command works"; bad=1; }
    [ -z "${SSH_AUTH_SOCK:-}" ] || { echo "FAIL an ssh agent is forwarded"; bad=1; }
    for h in "$1" host.orb.internal; do
      if timeout 5 bash -c "exec 3<>/dev/tcp/$h/$2" 2>/dev/null; then echo "FAIL $h port $2 answers"; bad=1; fi
    done
    timeout 10 bash -c "exec 3<>/dev/tcp/api.anthropic.com/443" 2>/dev/null || { echo "FAIL control: no public web address answers, so the test above proves nothing"; bad=1; }
    exit $bad' "$ip" "$port" || rc=1
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  rm -rf "${tmp:?}"
  [ "$rc" = 0 ] || die "isolation check"
  echo "OK isolation: no home folders, no working mac command, no ssh agent, this computer's open port does not answer"
}

put_kit() {
  [ -z "$(git -C "$ROOT" status --porcelain)" ] || echo "WARN uncommitted changes are not copied"
  git -C "$ROOT" archive --format=tar HEAD | vm "$VUSER" 'rm -rf "${HOME:?}/fleet-kit"; mkdir fleet-kit && tar -x -C fleet-kit &&
    cd fleet-kit && git init -q -b main && git add -A && git -c user.name=kit -c user.email=kit@example.invalid commit -q -m "kit" && echo "OK kit in"'
  vm "$VUSER" 'printf %s "$1" > kit-sha; : > .fleet-live-restart-guest' "$(git -C "$ROOT" rev-parse HEAD)"
}

install_all() {
  git -C "$ROOT" show HEAD:install/linux-root.sh | vm root 'cat > packages.sh && bash packages.sh </dev/null'
  wall
  isolation
  put_kit
  vm "$VUSER" 'set -e
    curl -fsSL https://claude.ai/install.sh -o claude-install.sh && bash claude-install.sh "$1" </dev/null
    bash fleet-kit/bootstrap.sh --yes --human Sam --no-tools --no-desks </dev/null || echo "bootstrap exit $? (nobody is signed in yet)"
    mkdir -p work .claude
    bash fleet-kit/install/claude.sh --no-desks --no-cdp-toolkit --trust "$HOME/work" </dev/null
    python3 - <<PY
import json, os
def edit(p, **kv):
    d = json.load(open(p)) if os.path.exists(p) else {}
    for k, v in kv.items():
        if isinstance(v, dict):
            d.setdefault(k, {}).update(v)
        else:
            d[k] = v
    json.dump(d, open(p, "w"), indent=1)
home = os.path.expanduser("~")
edit(home + "/.claude/settings.json", skipDangerousModePermissionPrompt=True, env={"DISABLE_AUTOUPDATER": "1"})
edit(home + "/.claude.json", hasCompletedOnboarding=True, theme="dark")
PY
    claude --version' "$CLAUDE_VERSION"
}

case ${1:-} in
  create)
    [ -n "$CLAUDE_VERSION" ] || die "set FLEET_VM_CLAUDE to a Claude Code version"
    if info >/dev/null; then
      mine
    else
      orbctl create --isolated --isolate-network -u "$VUSER" --cpus 2 --memory 3G --disk 16G ubuntu:resolute "${VM:?}"
      mkdir -p "$(dirname "$IDFILE")"
      info | jq -r .record.id > "$IDFILE"
      mine
    fi
    install_all ;;
  kit) mine; put_kit ;;
  isolation) mine; isolation ;;
  run)
    mine; isolation
    [ -n "${2:-}" ] || die "run OUTDIR"
    FLEET_VM_CHECKED=$VM exec python3 "$HERE/live_restart_vm.py" "$VM" "$2" "${@:3}" ;;
  delete)
    mine
    orbctl start "${VM:?}" >/dev/null
    vm "$VUSER" 'claude auth logout </dev/null; claude auth status </dev/null | head -3' || true
    orbctl delete -f "${VM:?}"
    rm -f "${IDFILE:?}"
    orbctl list ;;
  *) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
