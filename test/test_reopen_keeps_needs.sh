#!/usr/bin/env bash
# issue #936: fleet reopen brings a lane back with the --needs (browser, monitor) it was launched with.
#  (1) argv: a parked row with needs (the field the launch writes, bin/fleet roster_merge {needs}) reopens with
#      --needs on the launch line for a plain resume, --for-message and --fresh; the row keeps needs; a row with no
#      needs gets no --needs (control).
#  (2) checks rerun: a codex row with needs=browser whose profile has no cdp-toolkit is refused by
#      `fleet reopen --native-script` (the real launcher, in its dry run) the way a first launch is; with cdp-toolkit
#      in the profile it prints the script; a codex row with no needs prints it either way (control).
# Dry runs only (the launcher's --dry-run and a fake FLEET_BIN): no tmux server, no lane starts. Temp state and homes.
# REOPEN_NEEDS_TEST_KIT runs another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${REOPEN_NEEDS_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
LC=$KIT/bin/fleet-lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/reopenneeds.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=reopenneeds-$$
export FLEET_TMUX_SESSION=rnd
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export XDG_CONFIG_HOME=$T/xdg
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_ROLES_FILE=$T/absent/roles.toml
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin
for c in claude codex kiro opencode agy; do export "FLEET_$(printf '%s' "$c" | tr a-z A-Z)_BIN=$HERE/stubs/$c"; done
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_COST_MODE FLEET_REOPEN_NO_SPEND_GUARD
W=$T/work
mkdir -p "$FLEET_STATE/handoff" "$FLEET_CLAUDE_HOME/projects" "$CODEX_HOME" "$KIRO_HOME" "$XDG_CONFIG_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
cleanup() { local rc=$?; rm -rf "${T:?}"; exit "$rc"; }
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# a fake fleet: records each call, starts nothing
cat > "$T/bin/fakefleet" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/fake.log"
exit 0
EOF
chmod +x "$T/bin/fakefleet"

R=$FLEET_STATE/roster.json
printf '{}\n' > "$R"
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] | if . == null then "" else tostring end' "$R"; }
rset() { jq --arg n "$1" --argjson x "$2" '.[$n] += $x' "$R" > "$R.t" && mv "$R.t" "$R"; }
uid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
addlane() { # name cli sid [extra-json]: a parked worker row as fleet launch and fleet park leave it
  local x=${4:-}; [ -n "$x" ] || x='{}'
  jq --arg n "$1" --arg c "$2" --arg s "$3" --arg d "$W" --argjson x "$x" \
    '.[$n] = ({name:$n,cli:$c,role:"worker",mode:"prompt",pane:null,session_id:$s,port:null,dir:$d,pid:null,
      at:"2026-01-01T00:00:00Z",status:"parked",parkedAt:"2026-01-01T01:00:00Z"} + $x)' "$R" > "$R.t" && mv "$R.t" "$R"
}
reopen() { : > "$T/fake.log"; FLEET_BIN=$T/bin/fakefleet "$LC" reopen "$@" 2>&1; }
launchline() { grep -E '(^| )launch ' "$T/fake.log" | tail -1; }

# ============================================================ (1) the launch line carries the row's needs
addlane NB claude "$(uid 1)" '{"needs":"browser,monitor"}'
addlane N0 claude "$(uid 2)"

out=$(reopen NB --no-proof); rc=$?
eq "(1) reopen NB exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
l=$(launchline)
t "(1) reopen NB resumes its session" has "$l" "NB resume $(uid 1)"
t "(1) reopen NB passes --needs browser,monitor" has "$l" "--needs browser,monitor" || printf '    %s\n' "$l"
eq "(1) reopen NB keeps needs on the row" "browser,monitor" "$(rget NB needs)"

rset NB '{"status":"parked"}'
out=$(reopen NB --for-message --no-proof); rc=$?
eq "(1) reopen NB --for-message exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
t "(1) reopen NB --for-message passes --needs browser,monitor" has "$(launchline)" "--needs browser,monitor" || printf '    %s\n' "$(launchline)"

rset NB '{"status":"parked"}'
printf 'Handoff: the widget loop, carry on.\n' > "$FLEET_STATE/handoff/NB.md"
out=$(reopen NB --fresh --no-proof); rc=$?
eq "(1) reopen NB --fresh exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
l=$(launchline)
t "(1) reopen NB --fresh starts on its handoff" has "$l" "NB prompt $FLEET_STATE/handoff/NB.md"
t "(1) reopen NB --fresh passes --needs browser,monitor" has "$l" "--needs browser,monitor" || printf '    %s\n' "$l"

out=$(reopen N0 --no-proof); rc=$?
eq "(1) control: reopen N0 (no needs) exits 0" 0 "$rc"
l=$(launchline)
t "(1) control: reopen N0 resumes its session" has "$l" "N0 resume $(uid 2)"
t "(1) control: reopen N0 passes no --needs" hasnot "$l" "--needs"

# ============================================================ (2) the launcher reruns the browser check
addlane CX codex "$(uid 3)" '{"needs":"browser"}'
addlane C0 codex "$(uid 4)"
native() { "$LC" reopen "$1" --native-script --no-proof 2>&1; }

out=$(native CX); rc=$?
t "(2) no cdp-toolkit: reopen CX --native-script is refused" test "$rc" != 0 || printf '    %s\n' "$out"
t "(2) no cdp-toolkit: the refusal names --needs browser for codex" has "$out" "--needs browser for codex"
t "(2) no cdp-toolkit: no script printed for CX" hasnot "$out" "## script"
out=$(native C0); rc=$?
eq "(2) control: no cdp-toolkit, reopen C0 (no needs) --native-script exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
t "(2) control: C0 prints its script" has "$out" "## script"

printf '[mcp_servers.cdp-toolkit]\ncommand="fixture-cdp"\n' > "$CODEX_HOME/fleet-worker.config.toml"
out=$(native CX); rc=$?
eq "(2) cdp-toolkit present: reopen CX --native-script exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
t "(2) cdp-toolkit present: CX prints its script" has "$out" "## script"
t "(2) cdp-toolkit present: CX resumes its session" has "$out" "$(uid 3)"
eq "(2) the dry runs leave CX parked" parked "$(rget CX status)"

if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
