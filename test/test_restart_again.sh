#!/usr/bin/env bash
# fleet restart (issue #404) on a scratch fleet: interrupted at each stage after the stop, then run again. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
P=RSA  # this file's lane names: the test files run at the same time
. "$HERE/restart_common.sh"

echo "---- interrupted at each stage after the stop: run it again, no flag, no typed word"
for st in end-old-lanes start pane-ids restore relay-start wake list; do
  L="interrupted at $st"; bg "$st" restart; kill -TERM "$BG"; go; eq "$L: exit code" 130 "$RC" || cat "$T/o"
  t "$L: says to run it again" said "Run fleet restart again: it goes on from there."
  s=$(srv); rr 0 ""; [ -z "$s" ] || eq "$L: the rerun kept the new server" "$s" "$(srv)"; good
done

echo; [ "$FAILS" = 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
