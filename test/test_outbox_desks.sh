#!/usr/bin/env bash
# Issue #151, part 6 of 6: OUTBOX as a default desk, in dry runs and live with stub claude (#230, #208). Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

case $(cat "$(dirname "$FLEET")/../VERSION") in
  0.*) DESKC="window deskC: LISTEN over BROWSE (left) | OUTBOX (right)" ;;
  *) DESKC="window deskC: OUTBOX" ;;
esac
# ---- (12) fleet desks: OUTBOX is a default desk (issue #230; opt-in before), the right column of deskC (issue #208)
out=$("$FLEET" desks status 2>&1)
t "desks status: an OUTBOX line like every desk (#230)" bash -c 'printf "%s\n" "$1" | grep -q "^OUTBOX  *not launched$"' _ "$out"
t "control: desks status lists AUTH" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH"' _ "$out"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" 2>&1); rc=$?
eq "desks up --dry-run exits 0" 0 "$rc"
t "a plain desks up launches OUTBOX (#230)" bash -c 'printf "%s" "$1" | grep -q -- "--role outbox"' _ "$out"
t "a plain desks up places it in deskC" has "$out" "$DESKC"
t "no opt-in line any more" hasnot "$out" "OUTBOX opt-in"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" --only OUTBOX 2>&1)
t "--only OUTBOX places it in deskC" has "$out" "$DESKC"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" --only outbox,decide,route 2>&1); rc=$?
eq "--only accepts outbox in any case" 0 "$rc"
printf 'desks = ["ROUTE", "DECIDE", "OUTBOX"]\n' > "$FLEET_CONFIG_DIR/roles.toml"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" 2>&1)
t "roles.toml desks naming OUTBOX brings it up" bash -c 'printf "%s" "$1" | grep -q -- "--role outbox"' _ "$out"
printf 'desks = ["ROUTE", "DECIDE", "AUTH"]\n' > "$FLEET_CONFIG_DIR/roles.toml"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" 2>&1)
t "roles.toml desks leaving OUTBOX out leaves it down" has "$out" "OUTBOX not in roles.toml desks: left down"
t "control: that run launches no OUTBOX lane" hasnot "$out" "--role outbox"
rm -f "$FLEET_CONFIG_DIR/roles.toml"

# live: stub claude desks; a default run, then --only OUTBOX as deskC's right column (issue #208)
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
printf '> '
sleep 600
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
pv() { tm display-message -p -t "$(pane "$1")" "$2"; }
out=$("$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE,AUTH 2>&1); rc=$?
eq "desks up ROUTE DECIDE AUTH exits 0" 0 "$rc"
t "no OUTBOX roster row after it" bash -c '! jq -e "has(\"OUTBOX\")" "$1"' _ "$R"
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
eq "a plain rerun exits 0" 0 "$rc"
t "a plain rerun brings OUTBOX up (#230)" bash -c 'jq -e "has(\"OUTBOX\")" "$1"' _ "$R"
eq "OUTBOX runs as role outbox" outbox "$(jq -r .OUTBOX.role "$R")"
if [ "$DESKC" != "window deskC: OUTBOX" ]; then  # 1.x has no LISTEN: OUTBOX has deskC to itself
eq "OUTBOX opens in LISTEN's window (deskC)" "$(pv LISTEN '#{window_id}')" "$(pv OUTBOX '#{window_id}')"
t "control: OUTBOX is not in DECIDE's window" test "$(pv DECIDE '#{window_id}')" != "$(pv OUTBOX '#{window_id}')"
t "OUTBOX sits right of LISTEN, full height" bash -c 'test "$1" -gt "$2" && test "$3" = 0 && test "$4" = "$5"' _ "$(pv OUTBOX '#{pane_left}')" "$(pv LISTEN '#{pane_left}')" "$(pv OUTBOX '#{pane_top}')" "$(pv OUTBOX '#{pane_height}')" "$(pv OUTBOX '#{window_height}')"
t "deskC got its layout line" has "$out" "OK deskC layout: LISTEN over BROWSE | OUTBOX"
else eq "OUTBOX opens in deskC" deskC "$(pv OUTBOX '#{window_name}')"
fi
eq "the OUTBOX pane is tagged @fleet-desk outbox" outbox "$(tm show-options -pqv -t "$(pane OUTBOX)" @fleet-desk)"
t "the final line names OUTBOX" has "$out" " OUTBOX=$(pane OUTBOX)"
out=$("$FLEET" desks status 2>&1)
t "desks status shows OUTBOX live" bash -c 'printf "%s\n" "$1" | grep "^OUTBOX" | grep -q live' _ "$out"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
