#!/usr/bin/env bash
# fleet restart (issue #404) on a scratch fleet: every result of the gateway check. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
P=RSG  # this file's lane names: the test files run at the same time
. "$HERE/restart_common.sh"

echo "---- gateway: each result, and a failed check undoes nothing"
L="gateway error"; echo error > "$T/oc"; s=$(srv); rr 1 restart
t "$L: FAIL with the reason" said "FAIL the gateway's address answers, but the model call (stub/small) failed: no such model"
t "$L: the fleet is up on the new server" waitfor allup; t "$L: the restart counts as finished" test "$(jq -r '.finishedAt // 0' "$FLEET_STATE/restart.json")" != 0
probe() { local want=$1; rm -f "$T/g"; python3 "$KIT/lib/fleet_restart_gateway.py" probe "$T/g"; jq -r '.result + " " + .text' "$T/g" > "$T/o"; t "$L: $want" grep -q -- "$want" "$T/o" || cat "$T/o"; }
L="gateway ok"; echo ok > "$T/oc"; probe "^PASS the gateway answered"
L="gateway empty"; echo empty > "$T/oc"; probe "^FAIL .*no answer text"
L="gateway hang"; echo hang > "$T/oc"; gw "" 5; probe "^FAIL .*no answer in 5 s"
L="gateway unreachable"; echo ok > "$T/oc"; gw 127.0.0.1:1; rm -f "$T/oc.ran"; probe "^FAIL the new server can't reach"; t "$L: no model call" test ! -e "$T/oc.ran"
L="gateway bad config"; echo '{"address": 3}' > "$FLEET_CONFIG_DIR/gateway.json"; probe "^FAIL .*not usable"
L="no opencode"; gw; FLEET_OPENCODE_BIN=$T/none probe "^SKIP .*OpenCode is not installed"
L="no gateway"; rm -f "$FLEET_CONFIG_DIR/gateway.json"; rr 0 restart; t "$L: skipped, and it says so" said "SKIP gateway not checked: no "; good
echo; [ "$FAILS" = 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
