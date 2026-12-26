#!/usr/bin/env bash
# test_update_refreshes_copies.sh: issue #625. Installers copy kit files into each CLI's config: the agy skills, and
# the role files (Codex profiles, Kiro agents with the role text inline, agy agents, OpenCode agent entries).
# `fleet update` used to leave every one of them at the old release in global rules scope (and the agy skills in
# lanes scope too), so an agy desk kept an old running-the-decisions-desk after an update. Now install/rules.sh
# refresh, which the update runs from the new tree, re-renders them where they are installed.
# Decoy releases: this tree as vA and vA plus a marker in each copied kind as vB, served from a scratch origin.
# Each case updates a scratch HOME from vA to vB and checks the copies. Controls: a CLI that is not installed gets
# nothing written; a --link install stays linked; --dry-run writes nothing; a second refresh writes nothing; a skills
# dir inside a git repo gets a WARN and the refresh still exits 0. One PASS/FAIL line per assertion.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"  # issue #255
unset CODEX_HOME KIRO_HOME CLAUDE_CONFIG_DIR XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME TMUX TMUX_PANE
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-refreshcopies.XXXXXX")
tmp=$(cd "$tmp" && pwd -P)
cleanup() { local rc=$?; own_tmux_clean; rm -rf "${tmp:?}"; exit "$rc"; }
trap cleanup EXIT
. "$ROOT/test/own_tmux.sh"  # never the live tmux server
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 FLEET_AGY_BIN=$tmp/no-agy FLEET_NO_DESKS=1
M=decoy625

# The decoy origin: this tree (no .git) committed as vA, then vB with the marker.
A=$(tr -d ' \n' < "$ROOT/VERSION")
B=${A%.*}.$((${A##*.} + 1))
src=$tmp/src
mkdir -p "$src"
(cd "$ROOT" && tar --exclude ./.git -cf - .) | (cd "$src" && tar -xf -)
git -C "$src" init -q -b main
git -C "$src" add -A && git -C "$src" commit -qm "v$A" && git -C "$src" tag "v$A"
printf '\n%s\n' "$M" >> "$src/roles/decide.md"
printf '\n%s\n' "$M" >> "$src/skills/running-the-decisions-desk/SKILL.md"
printf '# %s\n' "$M" >> "$src/roles/decide.codex.toml"
jq --arg m "$M" '.description += " " + $m' "$src/roles/decide.opencode.json" > "$tmp/oc.json" && mv "$tmp/oc.json" "$src/roles/decide.opencode.json"
echo "$B" > "$src/VERSION"
git -C "$src" commit -qam "v$B" && git -C "$src" tag "v$B"

# new_home NAME: a scratch HOME with its own kit clone at vA. Sets H and K.
new_home() {
  H=$tmp/$1/home K=$tmp/$1/kit
  mkdir -p "$H"
  git clone -q "$src" "$K" && git -C "$K" checkout -q -B main "v$A"
  local pl  # #964: install/opencode.sh reuses a plugin dir holding a package.json; without one it cloned from GitHub
  for pl in opencode-goal-pro-max-complete-plugin opencode-compact-at-token-limit; do
    mkdir -p "$H/.local/share/$pl" && printf '{"name":"fixture"}\n' > "$H/.local/share/$pl/package.json"
  done
}
inst() { HOME=$H FLEET_PREFIX=$H/.local bash "$K/install/$1.sh" --no-desks "${@:2}" > "$tmp/install.log" 2>&1 \
  || { fail "install $1 ($(tail -1 "$tmp/install.log"))"; }; }
fleet() { HOME=$H FLEET_PREFIX=$H/.local "$K/bin/fleet" "$@"; }
state() {  # FILE: fresh (has the marker), stale, or absent
  if [ ! -e "$1" ]; then echo absent; elif grep -q "$M" "$1"; then echo fresh; else echo stale; fi
}
oc_state() {
  local f=$H/.config/opencode/opencode.json
  if [ ! -f "$f" ]; then echo absent
  elif jq -e --arg m "$M" '.agent["fleet-decide"].description | contains($m)' "$f" >/dev/null; then echo fresh
  else echo stale; fi
}
copies() {  # LABEL WANT: the five copies in this HOME
  local G=$H/.gemini/config
  eq "$1 agy skill" "$(state "$G/skills/running-the-decisions-desk/SKILL.md")" "$2"
  eq "$1 agy agent" "$(state "$G/agents/fleet-decide.md")" "$2"
  eq "$1 codex profile" "$(state "$H/.codex/fleet-decide.config.toml")" "$2"
  eq "$1 kiro agent" "$(state "$H/.kiro/agents/fleet-decide.json")" "$2"
  eq "$1 opencode agent" "$(oc_state)" "$2"
}
snap() { (cd "$H" && find . \( -type f -o -type l \) -not -path './.local/state/*' -print | sort | while read -r f; do
  if [ -L "$f" ]; then printf '%s -> %s\n' "$f" "$(readlink "$f")"; else shasum "$f"; fi; done) | shasum; }
writes() { grep -cE '^(wrote|copied|linked):' "$1" || true; }

# 1. every CLI installed, global scope: stale before, a dry run writes nothing, fresh after, a second refresh is a no-op
new_home all
for c in agy codex kiro opencode; do inst "$c"; done
copies "global, before update:" stale
mkdir -p "$H/.config/fleet/lanes" && echo mine > "$H/.config/fleet/lanes/mine.md"  # a global refresh never removes it
h0=$(snap)
fleet update --to "v$B" --dry-run > "$tmp/dry.log" 2>&1
eq "dry run leaves HOME unchanged" "$(snap)" "$h0"
grep -q 'would refresh: the fleet rules layer, the installed files of every CLI' "$tmp/dry.log" \
  && pass "dry run names the role files and agy skills" || fail "dry run names the role files and agy skills ($(grep 'would refresh' "$tmp/dry.log"))"
fleet update --to "v$B" > "$tmp/update.log" 2>&1; eq "update exits 0" "$?" 0
grep -q "^updated: v$A -> v$B" "$tmp/update.log" && pass "update moved the kit" || fail "update moved the kit ($(tail -3 "$tmp/update.log"))"
copies "global, after update:" fresh
eq "global: a file in the lanes-scope prompt dir is kept" "$(cat "$H/.config/fleet/lanes/mine.md" 2>/dev/null)" mine
fleet rules refresh > "$tmp/again.log" 2>&1
eq "a second refresh writes nothing" "$(writes "$tmp/again.log")" 0

# 2. lanes scope: the agy skills were stale there too (the agents were already refreshed)
new_home lanes
inst agy --rules-scope lanes
fleet update --to "v$B" > "$tmp/update.log" 2>&1
eq "lanes, after update: agy skill" "$(state "$H/.gemini/config/skills/running-the-decisions-desk/SKILL.md")" fresh
eq "lanes, after update: agy agent" "$(state "$H/.gemini/config/agents/fleet-decide.md")" fresh

# 3. control: only agy installed, so nothing is written for the other CLIs
new_home agyonly
inst agy
fleet update --to "v$B" > "$tmp/update.log" 2>&1
eq "agy only: agy skill fresh" "$(state "$H/.gemini/config/skills/running-the-decisions-desk/SKILL.md")" fresh
for d in .codex .kiro .config/opencode; do eq "agy only: no $d written" "$([ -e "$H/$d" ] && echo written || echo none)" none; done

# 4. control: only codex installed, so no agy skills dir appears
new_home codexonly
inst codex
fleet update --to "v$B" > "$tmp/update.log" 2>&1
eq "codex only: codex profile fresh" "$(state "$H/.codex/fleet-decide.config.toml")" fresh
eq "codex only: no .gemini written" "$([ -e "$H/.gemini" ] && echo written || echo none)" none

# 5. a --link install stays linked into the kit
new_home link
inst agy --link
fleet update --to "v$B" > "$tmp/update.log" 2>&1
bad=
for d in "$K"/skills/*/; do n=$(basename "$d")
  [ -L "$H/.gemini/config/skills/$n" ] && [ "$(cd "$H/.gemini/config/skills/$n" && pwd -P)" = "$(cd "$d" && pwd -P)" ] || bad="$bad $n"
done
eq "link install: every skill still a symlink into the kit" "${bad:-none}" none

# 6. a skills dir inside a git repo: the refresh names agy and its command (exit 4, issue #542); the skill is left as it was
new_home gitdir
git -C "$H" init -q
inst agy --allow-git-dir
fleet update --to "v$B" > "$tmp/update.log" 2>&1; eq "git dir: update exits 4" "$?" 4
grep -q '^WARN: the agy skills in .* were not refreshed; rerun: fleet install agy --no-desks' "$tmp/update.log" \
  && pass "git dir: WARN names the rerun command" || fail "git dir: WARN names the rerun command ($(grep -i warn "$tmp/update.log" | head -2))"
grep -q '^STILL OLD: agy .*run: fleet install agy --no-desks --allow-git-dir$' "$tmp/update.log" \
  && pass "git dir: the exact command is named" || fail "git dir: the exact command is named ($(tail -2 "$tmp/update.log"))"
eq "git dir: skill left as it was" "$(state "$H/.gemini/config/skills/running-the-decisions-desk/SKILL.md")" stale
eq "git dir: agy agent still refreshed" "$(state "$H/.gemini/config/agents/fleet-decide.md")" fresh

own_tmux_check
[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAILED"
[ "$fails" = 0 ]
