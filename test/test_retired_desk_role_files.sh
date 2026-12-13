#!/usr/bin/env bash
# test_retired_desk_role_files.sh (issue #653): a 1.x fleet whose WATCH, LEARN, LISTEN and BROWSE are gone gets no role
# file for them from `install/rules.sh refresh` (the step fleet update runs) or an installer, the files earlier runs
# wrote are moved aside to a .fleet-bak copy, and `fleet roles show` / `fleet doctor roles` leave them out of the table.
# One that still has a roster row and no retired record keeps its files. Every run gets a throwaway HOME and FLEET_STATE.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-retrole.XXXXXX")
trap 'rc=$?; rm -rf "${tmp:?}"; exit "$rc"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
check() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -c 600))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }

GONE="watch learn listen browse"
# run <home> <cmd...>: the kit command with only that home's config and state, never the box's
run() {
  local h=$1; shift
  ( unset CODEX_HOME KIRO_HOME FLEET_AGY_HOME FLEET_AGY_BIN XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME FLEET_STATE \
      FLEET_CONFIG_DIR FLEET_PREFIX FLEET_OC_CONFIG_DIR FLEET_ROLES_DIR
    export HOME=$h FLEET_STATE=$h/state FLEET_NO_DESKS=1 FLEET_UPDATE_MIGRATION_HANDLED=1 FLEET_TMUX_SOCKET=retrole-$$
    export FLEET_ROLES_FILE=$h/no-roles.toml
    "$@" )
}
# seed <home>: an install as an older 1.x refresh left it: the rules layer, and role files for route and the four
seed() {
  local h=$1 r
  mkdir -p "$h/.config/fleet" "$h/.codex" "$h/.gemini/config/agents" "$h/.kiro/agents" "$h/.config/opencode" "$h/state"
  printf 'old rules\n' > "$h/.config/fleet/AGENTS.fleet.md"
  for r in route $GONE; do
    printf '# stale %s\ndeveloper_instructions = """\nold %s\n"""\n' "$r" "$r" > "$h/.codex/fleet-$r.config.toml"
    printf -- '---\nname: fleet-%s\n---\nold %s\n' "$r" "$r" > "$h/.gemini/config/agents/fleet-$r.md"
    printf '{"name":"fleet-%s","prompt":"old %s"}\n' "$r" "$r" > "$h/.kiro/agents/fleet-$r.json"
  done
  jq -n --arg d "$ROOT/roles" '{agent: ({mine: {prompt: "keep"}} + ([("route watch learn listen browse" | split(" "))[]
    | {key: "fleet-\(.)", value: {prompt: "{file:\($d)/\(.).md}"}}] | from_entries))}' > "$h/.config/opencode/opencode.json"
  cp "$h/.codex/fleet-watch.config.toml" "$tmp/watch.codex.orig"
}
oj() { printf '%s' "$1/.config/opencode/opencode.json"; }
refresh() { run "$1" bash "$ROOT/install/rules.sh" refresh "${@:2}"; }

# ---- gone (a fresh 1.x state: no roster row for the four)
h=$tmp/gone; seed "$h"
out=$(refresh "$h" --dry-run 2>&1); rc=$?
eq "dry run: exits 0" "$rc" 0
has "dry run: says it would retire the codex fleet-watch profile" "$out" "would retire: stale codex role profile fleet-watch"
has "dry run: says it would retire the agy fleet-browse agent" "$out" "would retire: stale agy agent fleet-browse"
check "dry run: leaves fleet-watch.config.toml in place" test -f "$h/.codex/fleet-watch.config.toml"
out=$(refresh "$h" 2>&1); rc=$?
eq "refresh: exits 0" "$rc" 0
for r in $GONE; do
  check "refresh: codex fleet-$r.config.toml retired" test ! -e "$h/.codex/fleet-$r.config.toml"
  check "refresh: agy fleet-$r.md retired" test ! -e "$h/.gemini/config/agents/fleet-$r.md"
  check "refresh: kiro fleet-$r.json retired" test ! -e "$h/.kiro/agents/fleet-$r.json"
  check "refresh: opencode agent fleet-$r dropped" jq -e --arg k "fleet-$r" '.agent | has($k) | not' "$(oj "$h")"
done
has "refresh: says why it retired fleet-learn" "$out" "fleet-learn.config.toml, desk retired in 1.0"
eq "refresh: each retired file kept as a .fleet-bak copy" \
  "$(find "$h/.codex" "$h/.gemini" "$h/.kiro" \( -name 'fleet-watch.*fleet-bak.*' -o -name 'fleet-learn.*fleet-bak.*' -o -name 'fleet-listen.*fleet-bak.*' -o -name 'fleet-browse.*fleet-bak.*' \) | wc -l | tr -d ' ')" 12
check "refresh: the codex backup is byte-identical to the stale file" cmp -s "$tmp/watch.codex.orig" "$(ls "$h"/.codex/fleet-watch.config.toml.fleet-bak.* | head -1)"
check "refresh: the opencode backup still holds fleet-watch" bash -c 'jq -e ".agent[\"fleet-watch\"]" "$(ls "$1".fleet-bak.* | head -1)"' _ "$(oj "$h")"
check "refresh: control: codex fleet-route rewritten from the kit" grep -q 'ROUTE' "$h/.codex/fleet-route.config.toml"
check "refresh: control: codex fleet-outbox written" test -f "$h/.codex/fleet-outbox.config.toml"
check "refresh: control: agy fleet-route rewritten" bash -c '! grep -q "^old route" "$1"' _ "$h/.gemini/config/agents/fleet-route.md"
check "refresh: control: kiro fleet-inbox written" test -f "$h/.kiro/agents/fleet-inbox.json"
check "refresh: control: opencode fleet-route kept, non-fleet agent left alone" jq -e '.agent["fleet-route"] and .agent.mine.prompt == "keep"' "$(oj "$h")"
out=$(refresh "$h" 2>&1)
hasnt "second refresh: retires nothing" "$out" "retired:"
hasnt "second refresh: writes no role file" "$out" "wrote: codex role profile"
check "second refresh: still no fleet-watch profile" test ! -e "$h/.codex/fleet-watch.config.toml"
out=$(refresh "$h" --dry-run 2>&1)
hasnt "dry run after: nothing would retire" "$out" "would retire"
hasnt "dry run after: no role file would be written" "$out" "would write: codex role profile"

# ---- a fresh codex profile set from the installer function writes none of the four
h=$tmp/fresh; mkdir -p "$h/state"
out=$(run "$h" bash -c '. "$1/install/common.sh"; fc_install_codex_roles; fc_install_agy_roles "$HOME/agy"' _ "$ROOT" 2>&1); rc=$?
eq "fresh install: exits 0" "$rc" 0
for r in $GONE; do
  check "fresh install: no codex fleet-$r profile" test ! -e "$h/.codex/fleet-$r.config.toml"
  check "fresh install: no agy fleet-$r agent" test ! -e "$h/agy/fleet-$r.md"
done
check "fresh install: control: codex fleet-worker profile written" test -f "$h/.codex/fleet-worker.config.toml"

# ---- not gone: WATCH has a roster row and no retired record (the update not applied, or rolled back)
h=$tmp/inuse; seed "$h"
printf '{"WATCH":{"name":"WATCH","role":"watch","mode":"desk","status":"parked"}}\n' > "$h/state/roster.json"
out=$(refresh "$h" 2>&1); rc=$?
eq "in use: refresh exits 0" "$rc" 0
check "in use: codex fleet-watch profile kept and rewritten from the kit" bash -c '[ -f "$1" ] && ! grep -q "^# stale" "$1"' _ "$h/.codex/fleet-watch.config.toml"
check "in use: opencode fleet-watch kept" jq -e '.agent["fleet-watch"]' "$(oj "$h")"
check "in use: control: LEARN, with no row, retired" test ! -e "$h/.codex/fleet-learn.config.toml"
# the same row, now with the update's retired record
printf '{"WATCH":{"since":"2026-01-01T00:00:00Z","by":"fleet update","why":null,"retired":true,"prior":null}}\n' > "$h/state/desks-off.json"
refresh "$h" >/dev/null 2>&1
check "retired record: codex fleet-watch profile retired" test ! -e "$h/.codex/fleet-watch.config.toml"

# ---- desks-off.json can't be read: write none of the four, move none aside
h=$tmp/damaged; seed "$h"
printf '{not json' > "$h/state/desks-off.json"
rm -f "$h/.codex/fleet-learn.config.toml"
out=$(refresh "$h" 2>&1); rc=$?
eq "damaged: refresh exits 0" "$rc" 0
has "damaged: says it can't tell" "$out" "can't tell which 1.0 desks are retired"
check "damaged: the stale fleet-watch profile is left as it was" cmp -s "$tmp/watch.codex.orig" "$h/.codex/fleet-watch.config.toml"
check "damaged: no fleet-learn profile is written" test ! -e "$h/.codex/fleet-learn.config.toml"
check "damaged: opencode fleet-watch left in place" jq -e '.agent["fleet-watch"]' "$(oj "$h")"
check "damaged: control: fleet-route still rewritten" bash -c '! grep -q "^# stale" "$1"' _ "$h/.codex/fleet-route.config.toml"

# ---- fleet doctor roles / fleet roles show
h=$tmp/doctor; mkdir -p "$h/state"
out=$(run "$h" "$ROOT/bin/fleet" doctor roles 2>&1)
has "doctor roles: names the retired roles on one line" "$out" "retired in 1.0, nothing starts them: watch, learn, browse, listen"
check "doctor roles: no table row for watch" bash -c '! printf "%s\n" "$1" | grep -Eq "^(watch|learn|browse|listen) "' _ "$out"
check "doctor roles: control: the route row is there" bash -c 'printf "%s\n" "$1" | grep -Eq "^route "' _ "$out"
j=$(run "$h" "$ROOT/bin/fleet" doctor roles --json 2>/dev/null)
check "doctor roles --json: the watch row is marked retired" jq -e '[.roles[] | select(.role == "watch")][0].retired == true' <<<"$j"
check "doctor roles --json: control: the route row is not" jq -e '[.roles[] | select(.role == "route")][0] | has("retired") | not' <<<"$j"
eq "doctor roles --json: rolesRetired" "$(jq -c .rolesRetired <<<"$j")" '["watch","learn","browse","listen"]'
printf '{"WATCH":{"name":"WATCH","role":"watch","mode":"desk","status":"parked"}}\n' > "$h/state/roster.json"
out=$(run "$h" "$ROOT/bin/fleet" roles show 2>&1)
check "roles show, WATCH in use: its row is back" bash -c 'printf "%s\n" "$1" | grep -Eq "^watch "' _ "$out"
has "roles show, WATCH in use: the other three are still named retired" "$out" "nothing starts them: learn, browse, listen"

[ "$fails" = 0 ] || { echo "FAILED $fails"; exit 1; }
echo "ALL PASS"
