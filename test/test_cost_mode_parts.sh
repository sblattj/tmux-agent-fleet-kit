#!/usr/bin/env bash
# Issue #267: the cost-mode preset is split into parts (model, wake, idle_park, auto). Through the real bin/fleet:
#  (A) plain `fleet cost-mode on` turns the loops off (WATCH/LEARN/LISTEN auto off, desk wake event, idle_park 15m)
#      while every model stays as it was (the kit's opus, source kit) for a desk, a probe and a goal-less worker;
#      `fleet cost-mode status --json` lists the parts and no model keys.
#  (B) `fleet cost-mode on all` is the old preset (model sonnet, source cost-mode); `on model` is the model alone
#      (no wake from the mode, auto left on).
#  (C) changing the part set while on: dropping auto restores the saved auto entries, adding it back snapshots again,
#      and `off` restores auto to what it was before the first `on`.
#  (D) a legacy cost-mode.json {"on": true} (no parts) and $FLEET_COST_MODE=on read as the default parts (model kept);
#      $FLEET_COST_MODE_PARTS=all (or a list naming model) asks for the model part.
# Temp state, no tmux. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${COST_PARTS_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/costparts.XXXXXX")
trap 'rm -rf "$T"' EXIT
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/cfg FLEET_ROLES_FILE=$T/absent/roles.toml FLEET_NAME=tester
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR"
echo '{"WATCH": {"name": "WATCH", "role": "watch"}}' > "$FLEET_STATE/roster.json"  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)

FAILS=0
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
eq "control: a failing check prints FAIL and counts it" "FAIL inner (expected 'a', got 'b')|inner_fails=1" \
  "$(printf '%s' "$ctl" | tr '\n' '|')"

get() { "$FLEET" roles get "$1" "$2" --source 2>/dev/null | tr '\t' ' '; }
auto() { "$FLEET" auto status --json 2>/dev/null | jq -r --arg d "$1" '.desks[] | select(.desk == $d) | .on'; }
reset() { rm -f "$FLEET_STATE"/cost-mode.json "$FLEET_STATE"/auto.json; }

# ---- (A) plain on: loops off, models unchanged ------------------------------------------------------------------
reset
eq "A before: route model is the kit's opus" "opus kit" "$(get model route)"
"$FLEET" cost-mode on > "$T/on.out" 2>&1
eq "A on exits 0" 0 $?
eq "A on: route model unchanged (opus, kit)" "opus kit" "$(get model route)"
eq "A on: decide model unchanged (opus, kit)" "opus kit" "$(get model decide)"
eq "A on: probe model unchanged (opus, kit)" "opus kit" "$(get model probe)"
eq "A on: goal-less worker model unchanged (opus, kit)" "opus kit" "$(get model worker)"
eq "A on: WATCH auto off" false "$(auto watch)"
eq "A on: LEARN auto off" false "$(auto learn)"
eq "A on: LISTEN auto off" false "$(auto listen)"
eq "A on: watch wake event from the mode" "event cost-mode" "$(get wake watch)"
eq "A on: watch idle_park 15m from the mode" "15m cost-mode" "$(get idle_park watch)"
st=$("$FLEET" cost-mode status --json 2>/dev/null)
eq "A status parts" "auto,idle_park,wake" "$(printf '%s' "$st" | jq -r '.parts | sort | join(",")')"
eq "A status lists no model keys" 0 "$(printf '%s' "$st" | jq '[.keys[] | select(.setting == "model")] | length')"
eq "A status lists no lane model mismatch" 0 "$(printf '%s' "$st" | jq '.lanes | length')"
"$FLEET" cost-mode off >/dev/null 2>&1
eq "A off: WATCH auto back on" true "$(auto watch)"
eq "A off: watch wake back to the kit" " kit" "$(get wake watch)"

# ---- (B) on all / on model ----------------------------------------------------------------------------------------
reset
"$FLEET" cost-mode on all >/dev/null 2>&1
eq "B on all: route model sonnet from the mode" "sonnet cost-mode" "$(get model route)"
eq "B on all: WATCH auto off" false "$(auto watch)"
"$FLEET" cost-mode off >/dev/null 2>&1
reset
"$FLEET" cost-mode on model >/dev/null 2>&1
eq "B on model: route model sonnet" "sonnet cost-mode" "$(get model route)"
eq "B on model: watch wake not from the mode" " kit" "$(get wake watch)"
eq "B on model: WATCH auto left on" true "$(auto watch)"
"$FLEET" cost-mode off >/dev/null 2>&1
"$FLEET" cost-mode on bogus >/dev/null 2>&1
eq "B unknown part exits 2" 2 $?
eq "B unknown part leaves the mode off" " kit" "$(get wake watch)"

# ---- (C) changing the part set while on ----------------------------------------------------------------------------
reset
"$FLEET" auto off learn >/dev/null 2>&1   # LEARN was already off by hand before cost mode
eq "C before: LEARN auto off by hand" false "$(auto learn)"
"$FLEET" cost-mode on >/dev/null 2>&1
"$FLEET" cost-mode on wake idle_park > "$T/c.out" 2>&1
eq "C drop auto: WATCH auto restored on" true "$(auto watch)"
eq "C drop auto: LEARN keeps its own off" false "$(auto learn)"
eq "C drop auto: wake still from the mode" "event cost-mode" "$(get wake watch)"
"$FLEET" cost-mode on wake idle_park auto >/dev/null 2>&1
eq "C add auto back: WATCH auto off" false "$(auto watch)"
"$FLEET" cost-mode on wake idle_park auto >/dev/null 2>&1   # the same set again changes nothing
"$FLEET" cost-mode off >/dev/null 2>&1
eq "C off: WATCH auto on (as before the first on)" true "$(auto watch)"
eq "C off: LEARN auto still off (as before the first on)" false "$(auto learn)"

# ---- (D) legacy file and environment ------------------------------------------------------------------------------
reset
printf '{"on": true, "since": "2026-01-01T00:00:00Z", "by": "old"}\n' > "$FLEET_STATE/cost-mode.json"
eq "D legacy file: model kept" "opus kit" "$(get model route)"
eq "D legacy file: wake from the mode" "event cost-mode" "$(get wake watch)"
reset
eq "D FLEET_COST_MODE=on: model kept" "opus kit" "$(FLEET_COST_MODE=on get model route)"
eq "D FLEET_COST_MODE=on: wake from the mode" "event cost-mode" "$(FLEET_COST_MODE=on get wake watch)"
eq "D FLEET_COST_MODE_PARTS=all: sonnet" "sonnet cost-mode" "$(FLEET_COST_MODE=on FLEET_COST_MODE_PARTS=all get model route)"
eq "D FLEET_COST_MODE_PARTS=model: no wake" " kit" "$(FLEET_COST_MODE=on FLEET_COST_MODE_PARTS=model get wake watch)"

if [ "$FAILS" -gt 0 ]; then echo "FAILED $FAILS"; exit 1; fi
echo "ALL PASS"
