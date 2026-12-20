#!/usr/bin/env bash
# test_update_plugin_doctor.sh: issue #284. `fleet update` re-points a Claude plugin marketplace whose checkout is
# gone, the doctor's fix lines work, old ~/.claude/skills copies with local-only lines get a `mv` (never `rm -rf`),
# and `fleet doctor install` checks a CLI only when the kit is in use for it.
# Scratch everything: a mktemp HOME, FLEET_STATE, config dir, prefix, a local bare origin and a stub `claude`
# (test/stubs/claude-plugin) and `agy`. Never touches the real ~/.claude, the network or tmux (FLEET_NO_DESKS=1).
# One PASS/FAIL line per assertion; exit 1 on any FAIL.
# FLEET_TEST_ROOT=<an older kit tree> runs the same checks against that tree (the red half of red/green).
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${FLEET_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-284.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $1 in *"$2"*) pass "$3" ;; *) fail "$3 (no '$2' in: $(printf '%s' "$1" | tr '\n' ' ' | cut -c1-300))" ;; esac; }
hasnt() { case $1 in *"$2"*) fail "$3 (found '$2')" ;; *) pass "$3" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }

export HOME=$tmp/home; mkdir -p "$HOME/.claude"
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
export GIT_CONFIG_NOSYSTEM=1 FLEET_UPDATE_TIMEOUT=10 FLEET_NO_DESKS=1 FLEET_CDP_INSTALL=0
export FLEET_STATE=$tmp/state FLEET_PREFIX=$tmp/prefix FLEET_AGY_HOME=$HOME/.gemini XDG_CONFIG_HOME=$HOME/.config
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
unset CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT  # issue #406: the doctor reports it as a finding when the caller has it set
unset FLEET_ROLE FLEET_UPDATE_API FLEET_UPDATE_TARBALLS FLEET_UPDATE_REPO XDG_STATE_HOME FLEET_CONFIG_DIR CLAUDE_CONFIG_DIR
unset FLEET_DESK_GOAL FLEET_HUMAN FLEET_DECIDE FLEET_ROUTE FLEET_RULES_SCOPE FLEET_CLIS FLEET_CLAUDE_BIN FLEET_AGY_BIN TMUX FLEET_OUTBOX_CONFIG
mkdir -p "$FLEET_STATE"
stubs=$tmp/stubs; mkdir -p "$stubs"
cp "$HERE/stubs/claude-plugin" "$stubs/claude"   # this tree's stub, also for a red run against an older ROOT
printf '#!/bin/sh\n[ -n "${STUB_LOG:-}" ] && echo "agy $*" >> "$STUB_LOG"\nexit 0\n' > "$stubs/agy"; chmod +x "$stubs/claude" "$stubs/agy"
export PATH="$stubs:$PATH" STUB_LOG=$tmp/stub.log
S=$HOME/.claude/settings.json
mkt() { jq -r '.extraKnownMarketplaces["fleet-kit"].source.path // ""' "$S" 2>/dev/null; }
from() { claude plugin list --json | jq -r '.[] | select(.id == "fleet@fleet-kit") | .readFromFolder // "null"'; }

# ---- fixture: a kit at v0.8.1 then v0.9.0 on a local bare origin; two clones that know only v0.8.1
src=$tmp/src; mkdir -p "$src"
(cd "$ROOT" && tar --exclude .git --exclude __pycache__ -cf - .) | (cd "$src" && tar -xf -)
git -C "$src" init -q -b main; printf '0.8.1\n' > "$src/VERSION"
git -C "$src" add -A; git -C "$src" commit -q -m c1; git -C "$src" tag -a v0.8.1 -m v0.8.1
git init -q --bare -b main "$tmp/origin.git"; git -C "$src" remote add origin "$tmp/origin.git"
git -C "$src" push -q origin main v0.8.1
old=$tmp/old-clone; new=$tmp/new-clone; other=$tmp/other-clone
git clone -q "$tmp/origin.git" "$old"; git clone -q "$tmp/origin.git" "$new"; git clone -q "$tmp/origin.git" "$other"
printf '0.9.0\n' > "$src/VERSION"; git -C "$src" commit -q -am c2; git -C "$src" tag -a v0.9.0 -m v0.9.0
git -C "$src" push -q origin main v0.9.0
mkdir -p "$FLEET_PREFIX/bin"; ln -s "$new/bin/fleet" "$FLEET_PREFIX/bin/fleet"
F=$new/bin/fleet

# ==== 1. the issue's case: the plugin was installed from a checkout that has since been deleted
claude plugin marketplace add "$old" && claude plugin install fleet@fleet-kit --scope user
eq "fixture: the plugin loads from the old clone" "$(from)" "$old"
rm -rf "$old"
eq "fixture: old clone gone, claude reads no folder (readFromFolder null)" "$(from)" null
cp "$S" "$tmp/settings.stale"

out=$("$F" update --dry-run 2>&1)
has "$out" "would re-point" "update --dry-run says it would re-point the stale marketplace"
eq "update --dry-run writes nothing to settings.json" "$(mkt)" "$old"

: > "$STUB_LOG"
out=$("$F" update 2>&1); rc=$?
eq "update: exit 0" "$rc" 0
has "$out" "updated: v0.8.1 -> v0.9.0" "update: moved the checkout"
has "$out" "re-pointed" "update: says it re-pointed the plugin marketplace"
eq "update: the fleet-kit marketplace now points at the updated clone" "$(mkt)" "$new"
eq "update: claude reads the plugin from the updated clone" "$(from)" "$new"
hasnt "$(cat "$STUB_LOG")" "marketplace remove" "update: never runs marketplace remove"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null
eq "doctor after update: plugin ok" "$(jq -r '.items[] | select(.kind == "plugin") | .verdict' "$tmp/doc.json")" ok

# a second update is a no-op for the plugin (already at the latest, so no claude call at all)
: > "$STUB_LOG"; "$F" update >/dev/null 2>&1
hasnt "$(cat "$STUB_LOG")" "plugin" "update when current: no claude plugin call"

# ==== 2. the doctor's fix line for the stale case works, and keeps desks down
cp "$tmp/settings.stale" "$S"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null
eq "stale marketplace: doctor says foreign" "$(jq -r '.items[] | select(.kind == "plugin") | .verdict' "$tmp/doc.json")" foreign
fix=$(jq -r '.items[] | select(.kind == "plugin") | .fix' "$tmp/doc.json")
hasnt "$fix" "marketplace remove" "stale marketplace fix: no 'marketplace remove' step (fails when the old marketplace is gone)"
has "$fix" "--no-desks" "stale marketplace fix: --no-desks (a plain install ends with fleet desks up)"
has "$(jq -r '.items[] | select(.kind == "plugin") | .detail' "$tmp/doc.json")" "no longer exists" "stale marketplace detail: says the old checkout is gone"
(export PATH="$FLEET_PREFIX/bin:$PATH"; eval "$fix") > "$tmp/fix.log" 2>&1
eq "running the doctor's fix line: marketplace points at this kit" "$(mkt)" "$new"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null
eq "after the fix line: plugin ok" "$(jq -r '.items[] | select(.kind == "plugin") | .verdict' "$tmp/doc.json")" ok

# the installer's own hint for a plugin from another live checkout: one command, no remove chain
claude plugin marketplace add "$other" >/dev/null
out=$(bash "$new/install/claude.sh" --no-desks --prefix "$FLEET_PREFIX" 2>&1)
hasnt "$out" "marketplace remove" "installer, plugin from another checkout: hint has no 'marketplace remove &&' chain"
eq "installer leaves a plugin from another live checkout alone" "$(mkt)" "$other"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null
fix=$(jq -r '.items[] | select(.kind == "plugin") | .fix' "$tmp/doc.json")
hasnt "$fix" "marketplace remove" "doctor, plugin from another checkout: fix has no 'marketplace remove'"
(export PATH="$FLEET_PREFIX/bin:$PATH"; eval "$fix") > "$tmp/fix.log" 2>&1
eq "running that fix line moves the marketplace here" "$(mkt)" "$new"
# fleet update leaves a live other checkout alone, with a WARN that names the command
claude plugin marketplace add "$other" >/dev/null
git -C "$new" -c advice.detachedHead=false checkout -q --detach v0.8.1
out=$("$F" update 2>&1)
has "$out" "WARN" "update, plugin from another live checkout: a WARN line"
eq "update leaves a live other checkout's marketplace alone" "$(mkt)" "$other"
claude plugin marketplace add "$new" >/dev/null

# ==== 4. stale skill copies: a copy equal to the kit gets rm -rf; one with local-only lines gets a mv, not rm -rf
C=$HOME/.claude/skills; mkdir -p "$C"
cp -R "$new/skills/launching-a-goal-lane" "$C/"
cp -R "$new/skills/checking-a-peer-before-relaying" "$C/"
printf '\nA line only this host has.\n' >> "$C/checking-a-peer-before-relaying/SKILL.md"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null
sk() { jq -r --arg n "claude skill $1" '.items[] | select(.name == $n) | .'"$2" "$tmp/doc.json"; }
eq "copy identical to this kit: stale" "$(sk launching-a-goal-lane verdict)" stale
eq "copy identical to this kit: rm -rf fix" "$(sk launching-a-goal-lane fix)" "rm -rf $C/launching-a-goal-lane"
eq "copy with local-only lines: edited" "$(sk checking-a-peer-before-relaying verdict)" edited
fix=$(sk checking-a-peer-before-relaying fix)
hasnt "$fix" "rm -rf" "copy with local-only lines: no rm -rf"
has "$fix" "mv " "copy with local-only lines: moves it aside"
has "$(sk checking-a-peer-before-relaying detail)" "checking-a-peer-before-relaying.local.md" "copy with local-only lines: names the per-skill add-on"
(eval "$fix") > "$tmp/fix.log" 2>&1
if [ ! -e "$C/checking-a-peer-before-relaying" ] && grep -rqs 'A line only this host has.' "$FLEET_STATE/install-backups"; then
  pass "running the mv fix keeps the local line in a backup"; else fail "running the mv fix keeps the local line in a backup ($(cat "$tmp/fix.log"))"; fi
cp -R "$new/skills/checking-a-peer-before-relaying" "$C/"
printf '\nA line only this host has.\n' >> "$C/checking-a-peer-before-relaying/SKILL.md"
out=$(bash "$new/install/claude.sh" --no-desks --prefix "$FLEET_PREFIX" 2>&1)
line=$(printf '%s\n' "$out" | grep 'skills/checking-a-peer-before-relaying')
hasnt "$line" "rm -rf" "installer, copy with local-only lines: no rm -rf hint"
has "$line" "mv " "installer, copy with local-only lines: a mv hint"
rm -rf "$C"

# ==== 3. doctor checks a CLI only when the kit is in use for it
mkdir -p "$HOME/.gemini/config"; echo '{}' > "$HOME/.gemini/config/settings.json"   # agy's own config, no kit files
"$new/bin/fleet-goal" new "$FLEET_STATE/desk.goal.json" --goal "Run the decisions desk" --report-to ROUTE >/dev/null 2>&1
bash "$new/install/claude.sh" --no-desks --prefix "$FLEET_PREFIX" > "$tmp/install.log" 2>&1
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null; rc=$?
nagy() { jq -r '[.items[] | select(.name | startswith("agy skill"))] | length' "$tmp/doc.json"; }
eq "agy on PATH with its own config dir, kit never installed for it: no agy skill items" "$(nagy)" 0
eq "...listed once as optional" "$(jq -r '[.items[] | select(.kind == "cli" and .name == "agy") | .verdict] | join(",")' "$tmp/doc.json")" optional
eq "clean claude install with an unused agy: 0 findings" "$(jq -r .findings "$tmp/doc.json")" 0
eq "clean claude install with an unused agy: exit 0" "$rc" 0
# an agy lane in the roster makes agy in use: its missing skills are findings again
printf '{"made-up-agy-lane": {"name": "made-up-agy-lane", "cli": "agy", "status": "parked"}}\n' > "$FLEET_STATE/roster.json"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null
eq "an agy lane in the roster: agy skills checked (missing)" "$(jq -r '[.items[] | select(.name | startswith("agy skill")) | .verdict] | unique | join(",")' "$tmp/doc.json")" missing
# FLEET_CLIS in rules.env wins over the roster
echo 'FLEET_CLIS="claude codex"' >> "$HOME/.config/fleet/rules.env"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null; rc=$?
eq "FLEET_CLIS=claude codex: agy not checked" "$(nagy)" 0
eq "FLEET_CLIS=claude codex: exit 0" "$rc" 0
# the installed agy kit (its own footprint) is in use with no roster or setting
sed -i.bak '/^FLEET_CLIS=/d' "$HOME/.config/fleet/rules.env"; rm -f "$HOME/.config/fleet/rules.env.bak" "$FLEET_STATE/roster.json"
FLEET_AGY_BIN=/nonexistent bash "$new/install/agy.sh" --no-desks --prefix "$FLEET_PREFIX" > "$tmp/install-agy.log" 2>&1
rm -rf "$HOME/.gemini/config/skills/retiring-the-fleet-into-handoffs" "$HOME/.config/fleet/installed"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null
eq "agy installed by the kit (no marker, no roster): a removed skill is still missing" \
  "$(jq -r '.items[] | select(.name == "agy skill retiring-the-fleet-into-handoffs") | .verdict' "$tmp/doc.json")" missing
# claude unused: a ~/.claude dir with no kit footprint and FLEET_CLIS=agy is not checked
echo 'FLEET_CLIS=agy' >> "$HOME/.config/fleet/rules.env"
"$F" doctor install --json > "$tmp/doc.json" 2>/dev/null
eq "FLEET_CLIS=agy: no claude plugin item" "$(jq -r '[.items[] | select(.kind == "plugin")] | length' "$tmp/doc.json")" 0
eq "FLEET_CLIS=agy: claude listed as optional" "$(jq -r '[.items[] | select(.kind == "cli" and .name == "claude") | .verdict] | join(",")' "$tmp/doc.json")" optional
"$F" doctor install > "$tmp/doc.txt" 2>&1
if grep -q '^optional cli' "$tmp/doc.txt"; then pass "text output: an optional cli line"; else fail "text output: an optional cli line"; fi

echo "---"
if [ "$fails" = 0 ]; then echo "ALL PASS"; exit 0; fi
echo "$fails FAIL(S)"; exit 1
