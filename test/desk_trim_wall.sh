#!/usr/bin/env bash
# The wall inside a throwaway machine: it may talk to public web addresses and its name server, nothing else. Refs #920.
# test/desk_trim_vm.py runs it as root in a machine it just made, before anything of ours goes in:  desk_trim_wall.sh USER
#
# OrbStack's --isolate-network is not enough: seen 2026-12, such a machine still opens a port the Mac has open on its
# network address, and other machines still answer it. So the machine gets rules of its own, and USER (who runs the desks)
# loses every way to root, or they could take the rules away.
# After a machine start only the network rules come back by themselves. Seen 2026-12: USER is back in some of OrbStack's
# groups, so run this again after every start. desk_trim_vm.py does, before every isolation check.
# desk_trim_isolation.sh is what proves it, before every run.
set -eu
user=$1
[ "$(uname)" = Linux ] && [ "$(id -u)" = 0 ] && [ "$user" != root ] && id "$user" >/dev/null
if ! command -v nft >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y -qq --no-install-recommends nftables >/dev/null
fi
dns=$(awk '$1 == "nameserver" && $2 ~ /^[0-9.]+$/ { print $2 }' /etc/resolv.conf | paste -sd, -)
[ -n "$dns" ] || { echo "no IPv4 name server in /etc/resolv.conf" >&2; exit 1; }
cat > /etc/nftables.conf <<E2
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
  chain through {
    type filter hook forward priority 0; policy drop;
  }
}
E2
nft -c -f /etc/nftables.conf
systemctl enable -q nftables
systemctl restart nftables
nft list chain inet wall out | grep -q 'policy drop'

usermod -G "" "$user"
grep -lwE -- "$user" /etc/sudoers.d/* 2>/dev/null | while IFS= read -r f; do rm -f -- "$f"; done
passwd -q -l "$user"
[ "$(id -nG "$user")" = "$(id -gn "$user")" ]
if runuser -u "$user" -- sudo -n true 2>/dev/null; then echo "$user still has root" >&2; exit 1; fi
echo "wall up: web and name server only, $user has no root"
