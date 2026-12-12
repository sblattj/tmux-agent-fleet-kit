#!/usr/bin/env bash
# Tests for issue #361, part 2: scenarios D (#228 control), F (resume never registers) and E (relay agent side run).
# Scenario letters and the setup are described in test_desks_restart_account_dialog.sh and the common file.
. "$(dirname "$0")/desks_restart_account_dialog_common.sh"
echo "== (D) control (#228): desks up exits 1 after OUTBOX printed its own OK line"
fresh
C=$T/tree
mkdir -p "$C"
(cd "$TREE" && tar cf - --exclude ./.git --exclude ./ui --exclude ./test .) | (cd "$C" && tar xf -)
mv "$C/bin/fleet-desks" "$C/bin/fleet-desks.real"
cat > "$C/bin/fleet-desks" <<'EOS'
#!/usr/bin/env bash
bash "$(dirname "$0")/fleet-desks.real" "$@"; rc=$?
if [ "${1:-}" = up ]; then echo "can't find pane: %9999"; exit 1; fi
exit $rc
EOS
chmod +x "$C/bin/fleet-desks"
out=$("$C/bin/fleet" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "D: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$(tail -6 "$LOG")"
t "D: ROUTE hears done with the desks up WARN" bash -c 'grep "desk restart of OUTBOX done" "$1" | grep -q "WARN desks up exit 1"' _ "$IN"

echo "== (F) proof on, the resume never registers (no dialog, no OK line)"
fresh; : > "$T/noreg"
out=$(FLEET_PROOF_TIMEOUT=4 "$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
rm -f "$T/noreg"
t "F: the restart exits 1" test "$rc" -eq 1 || printf '    %s\n' "$(tail -6 "$LOG")"
t "F: ROUTE hears FAILED, a live pane whose launch proof failed" grep -q "desk restart of OUTBOX FAILED.*live but its launch proof failed" "$IN" || sed 's/^/    inbox: /' "$IN"
t "F: ROUTE never hears done" bash -c '! grep -q "desk restart of OUTBOX done" "$1"' _ "$IN"
t "F: the log has no ROLE-CURRENT ok and no OK restarted" bash -c '! grep -qE "ROLE-CURRENT ok|OK restarted OUTBOX" "$1"' _ "$LOG"

echo "== (E) the relay agent, a side run of OUTBOX, runs again after the restart"
fresh
mkdir -p "$T/sec"; chmod 700 "$T/sec"
( umask 077; head -c 32 /dev/urandom | base64 > "$T/sec/key"; printf 'tok-made-up-%s\n' "$$" > "$T/sec/token" )
port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
jq -n --arg k "$T/sec/key" --arg tk "$T/sec/token" --arg e "http://127.0.0.1:$port" \
  '{self:{name:"alpha",key_file:$k},relay:{kind:"http",endpoint:$e,token_file:$tk},peers:{}}' > "$FLEET_STATE/relay.json"
out=$("$FLEET" relay start --wait 1 --bound 10m --parent OUTBOX 2>&1); rc=$?
t "E: setup: the relay agent starts as a side run of OUTBOX" test $rc -eq 0 || printf '    %s\n' "$out"
relay_id() { jq -r '.id // ""' "$FLEET_STATE/relay/agent/side.json" 2>/dev/null; }
t "E: setup: fleet relay ls says alive" until_ok 80 bash -c '"$1" relay ls | grep -q alive' _ "$FLEET"
s0=$(relay_id)
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "E: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$(tail -6 "$LOG")"
t "E: the restart stopped the old relay side run" grep -q "stopped 1 side run of OUTBOX ($s0)" "$LOG"
t "E: the relay agent is alive again after the restart" until_ok 80 bash -c '"$1" relay ls | grep -q alive' _ "$FLEET" \
  || "$FLEET" relay ls | sed 's/^/    /'
t "E: on a new side run" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(relay_id)" "$s0"
t "E: ROUTE hears the relay agent was started again" bash -c 'grep "desk restart of OUTBOX done" "$1" | grep -q "relay agent"' _ "$IN"
"$FLEET" relay stop >/dev/null 2>&1

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
