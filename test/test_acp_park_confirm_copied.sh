#!/usr/bin/env bash
# Issue #494/#479, part (3b): a reopen or park in a copied state directory, a launch link that is gone or re-pointed,
# and a moved state directory. Exit 1 on any FAIL.
. "$(dirname "$0")/acp_park_confirm_common.sh"

again() { # label: reopen the lane in $L, whose old agent is $APID, then park it
  local old=$APID
  out=$(lane reopen "$L" --no-proof); rc=$?
  HPID=$(jq -r .hostPid "$A/$L.status.json"); APID=$(jq -r .agentPid "$A/$L.status.json"); PIDS="$PIDS $HPID $APID"
  t "$1: the reopen works" [ "$rc" = 0 ]; t "$1: control, another agent runs now" bash -c '[ "$1" != "$2" ] && kill -0 "$1"' _ "$APID" "$old"
  t "$1: the old agent is gone" gone "$old"
  out=$(lane park "$L" --no-compact); t "$1: park says OK" has "$out" "OK parked $L"; ended "$1"
}

# a copied state directory: its record names the original's host and agent, which are not the copy's to end
up d1 late 10; cp -R "$FLEET_STATE" "$T/copy" 2>/dev/null; rm -f "$T"/copy/acp/*.sock
OWN=$FLEET_STATE; REAL=$(cd "$OWN" && pwd -P); SOCK=$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$A/d1.sock")
both() { runs "$HPID" && runs "$APID"; }
out=$(FLEET_STATE=$T/copy lane reopen d1 --no-proof); rc=$?
PIDS="$PIDS $(jq -r '.hostPid, .agentPid' "$T/copy/acp/d1.status.json" | tr '\n' ' ')"
t "reopen in a copied state: refused, names the original" bash -c '[ "$1" != 0 ] && printf %s "$2" | grep -qF "lane d1 of $3"' _ "$rc" "$out" "$REAL"
t "reopen in a copied state: the original's host and agent run on" both
ln -s "$SOCK" "$T/copy/acp/d1.sock"  # what a copy has when the path is too long for a socket
out=$(FLEET_STATE=$T/copy lane park d1 --no-compact); rc=$?
t "park in a copied state, linked socket: not OK" [ "$rc" != 0 ]
t "park in a copied state, linked socket: the original's host and agent run on" both
out=$(lane park d1 --no-compact); t "copied state: the original still parks" has "$out" "OK parked d1"; ended "copied state, the original"
rm -f "$T/copy/acp/d1.sock"; export FLEET_STATE=$T/copy; A=$T/copy/acp; L=d1; again "copied state, once the original is gone"
export FLEET_STATE=$OWN; A=$OWN/acp

# a live host whose launch link is gone or leads elsewhere now: the state directory itself never moved
mkdir -p "$T/other"
for how in removed re-pointed; do for verb in park stop; do
  ln -s "$OWN" "$T/link"; export FLEET_STATE=$T/link; up "l-$how-$verb" late 10; export FLEET_STATE=$OWN
  rm -f "$T/link"; [ "$how" = removed ] || ln -s "$T/other" "$T/link"
  if [ "$verb" = park ]; then out=$(lane park "l-$how-$verb" --no-compact); else out=$(lane stop "l-$how-$verb"); fi; rc=$?
  t "launch link $how: $verb is OK" [ "$rc" = 0 ]; ended "launch link $how, $verb"
  rm -f "$T/link"
done; done

# a state directory that was moved while its lane runs: refused, and the message has the way out
export FLEET_STATE=$T/old; A=$T/old/acp; mkdir -p "$FLEET_STATE"; up m1 late 10
mv "$T/old" "$T/new"; export FLEET_STATE=$T/new; A=$T/new/acp
out=$(lane park m1 --no-compact); rc=$?
t "moved state: park is not OK" [ "$rc" != 0 ]
t "moved state: says what helps" has "$out" "put a symlink to the new place at the old path"
t "moved state: the host and agent run on" both
ln -s "$T/new" "$T/old"; out=$(lane park m1 --no-compact)
t "moved state, symlink at the old path: park says OK" has "$out" "OK parked m1"; ended "moved state"
export FLEET_STATE=$OWN; A=$OWN/acp

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
