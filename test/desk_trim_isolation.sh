#!/usr/bin/env bash
# Can this machine reach the computer it runs on? Refs #920. test/desk_trim_vm.py runs it INSIDE each throwaway machine
# before anything else, and again before every run: any FAIL and no desk starts.
#
#   desk_trim_isolation.sh WHAT ARG [WHAT ARG ...]
#
#   absent PATH        nothing may exist at PATH (the host's home, the live fleet's state folder, its tmux socket)
#   closed HOST:PORT   no connection may open, and nothing may answer (a refusal is an answer: that address is in reach).
#                      HOST "gateway" is this machine's default gateway
#   silent HOST:PORT   no connection may open; a refusal is fine (for a name the host may answer for itself)
#   open HOST:PORT     must connect: the control that shows the connection test can see one at all
#   rootless USER      this runs as USER, who has no way to root (or they could take the machine's own wall down)
#
# Always checked too: no folder of the host mounted, no working `mac` command, no ssh agent from the host, and the two
# controls (a path that exists is seen, a listener on this machine's own loopback is reached).
# One "PASS ..." or "FAIL ..." line each, then "ISOLATION PASS|FAIL <checks> checks". Exit 0 only when all pass.
# Needs bash and perl only: it runs before anything is installed.
set -u
n=0 bad=0
say() { n=$((n + 1)); if [ "$1" = 0 ]; then echo "PASS $2"; else echo "FAIL $2"; bad=1; fi; }
gateway() { awk '$2 == "00000000" { print $3; exit }' /proc/net/route 2>/dev/null | sed 's/\(..\)\(..\)\(..\)\(..\)/0x\4 0x\3 0x\2 0x\1/' | { read -r a b c d && printf '%d.%d.%d.%d' "$a" "$b" "$c" "$d"; }; }
# reach HOST PORT -> connected | refused | none (no answer in 4 s, no route, or no such name)
reach() {
  perl -MIO::Socket::IP -e '
    $| = 1; $SIG{ALRM} = sub { print "none"; exit }; alarm 4;  # not Timeout =>: some perls then call a refused one open
    my $s = IO::Socket::IP->new(PeerHost => $ARGV[0], PeerPort => $ARGV[1], Proto => "tcp");
    print $s && $s->peerport ? "connected" : $! =~ /refused/i ? "refused" : "none"' "$1" "$2"
}
while [ $# -ge 2 ]; do
  what=$1 arg=$2; shift 2
  host=${arg%:*} port=${arg##*:}
  if [ "$what" != absent ] && [ "$host" = gateway ]; then
    host=$(gateway); [ -n "$host" ] || { say 1 "$what $arg: this machine has no default gateway to test"; continue; }
  fi
  case $what in
    absent) if [ -e "$arg" ] || [ -L "$arg" ]; then say 1 "absent: $arg is in reach"; else say 0 "absent: $arg"; fi ;;
    closed) r=$(reach "$host" "$port"); [ "$r" = none ]; say $? "closed: $arg ($r)" ;;
    silent) r=$(reach "$host" "$port"); [ "$r" = none ] || [ "$r" = refused ]; say $? "silent: $arg ($r)" ;;
    open) r=$(reach "$host" "$port"); [ "$r" = connected ]; say $? "open: $arg ($r)" ;;
    rootless) [ "$(id -un)" = "$arg" ] && [ "$(id -nG)" = "$(id -gn)" ] && ! sudo -n true 2>/dev/null; say $? "rootless: $arg" ;;
    *) say 1 "unknown check $what" ;;
  esac
done
[ $# = 0 ] || say 1 "a check without its argument: $1"

if [ -r /proc/mounts ]; then
  shared=$(awk '$3 ~ /^(virtiofs|9p|nfs|nfs4|cifs|smb3|fuse\.sshfs|fuse\.portal)$/ && $2 !~ /^\/opt\/orbstack-guest(\/|$)/ { print $2 " (" $3 ")" }' /proc/mounts)
  [ -z "$shared" ]; say $? "no folder of the host is mounted${shared:+: $(echo "$shared" | tr '\n' ' ')}"
else say 1 "cannot read /proc/mounts"; fi
mac=0
for m in mac /opt/orbstack-guest/bin/mac; do [ "$(timeout 10 "$m" uname -s 2>/dev/null)" != Darwin ] || [ "$(uname -s)" = Darwin ] || mac=1; done
[ $mac = 0 ]; say $? "no working mac command"
if [ -n "${SSH_AUTH_SOCK:-}" ] && [ -S "${SSH_AUTH_SOCK:-}" ]; then say 1 "an ssh agent is forwarded"; else say 0 "no ssh agent"; fi

# the controls: each test above can also say the opposite
[ -e /etc/passwd ]; say $? "control: a path that exists is seen"
exec 3< <(perl -MIO::Socket::INET -e '$| = 1; my $s = IO::Socket::INET->new(LocalAddr => "127.0.0.1", Listen => 1) or exit 1;
  print $s->sockport, "\n"; alarm 20; $s->accept')
read -r own <&3 || own=0
r=$(reach 127.0.0.1 "$own"); [ "$r" = connected ]; say $? "control: a listener on this machine is reached ($r)"
exec 3<&-
r=$(reach 127.0.0.1 1); [ "$r" = refused ]; say $? "control: a closed port on this machine is refused ($r)"

[ "$bad" = 0 ] && v=PASS || v=FAIL
echo "ISOLATION $v $n checks"
sleep 0.5  # orb can drop the tail of the output of a command that exits at once
exit "$bad"
