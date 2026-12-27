#!/usr/bin/env bash
# test_update_every_cli.sh: issue #542. After `fleet update` every installed CLI's kit files are on the new version, or
# that CLI is named with the command to run and the update does not end like a plain success (exit 4).
# test_update_refreshes_copies.sh (#625) covers the role files and the agy skills; this covers what was still old after
# it: Codex's outbox deny rules, OpenCode's goal plugin and /goal entry, the installed/<cli> version markers; one CLI
# that can't be refreshed (it used to be skipped without a word, or to stop the CLIs after it); a hand-edited file (kept
# as a copy and named); a Claude-only box (no other CLI is run or written for); a CLI removed since (no download for it).
# Decoy releases vA (this tree) and vB, scratch HOMEs, a local git repo as the goal plugin's origin. No network.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"  # issue #255
unset CODEX_HOME KIRO_HOME CLAUDE_CONFIG_DIR XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME TMUX TMUX_PANE
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-everycli.XXXXXX")
tmp=$(cd "$tmp" && pwd -P)
cleanup() { local rc=$?; own_tmux_clean; rm -rf "${tmp:?}"; exit "$rc"; }
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { if grep -qE -- "$2" "$3"; then pass "$1"; else fail "$1 (no '$2' in: $(tail -4 "$3"))"; fi; }
hasnt() { if grep -qE -- "$2" "$3"; then fail "$1 ($(grep -E -- "$2" "$3" | head -2))"; else pass "$1"; fi; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 FLEET_NO_DESKS=1 FLEET_CDP_INSTALL=0
M=decoy542

# Every CLI is a stub that only logs its call.
mkdir -p "$tmp/bin"
for c in claude codex opencode kiro-cli agy; do
  printf '#!/bin/sh\necho "%s $*" >> "%s"\n' "$c" "$tmp/calls.log" > "$tmp/bin/$c"; chmod +x "$tmp/bin/$c"
done
export PATH="$tmp/bin:$PATH"
. "$ROOT/test/own_tmux.sh"  # never the live tmux server
: > "$tmp/calls.log"

A=$(tr -d ' \n' < "$ROOT/VERSION")
B=${A%.*}.$((${A##*.} + 1))
src=$tmp/src
mkdir -p "$src"
(cd "$ROOT" && tar --exclude ./.git -cf - .) | (cd "$src" && tar -xf -)
git -C "$src" init -q -b main
git -C "$src" add -A && git -C "$src" commit -qm "v$A" && git -C "$src" tag "v$A"
for f in roles/decide.md roles/codex-outbox-deny.rules roles/decide.codex.toml skills/running-the-decisions-desk/SKILL.md; do
  printf '\n# %s\n' "$M" >> "$src/$f"
done
jq --arg m "$M" '.description += " " + $m' "$src/roles/decide.opencode.json" > "$tmp/oc.json" && mv "$tmp/oc.json" "$src/roles/decide.opencode.json"
git -C "$src" rm -q skills/running-the-decisions-desk/desk.sh  # a file the new release no longer has
git -C "$src" rm -rq skills/retiring-the-fleet-into-handoffs  # and a whole skill
echo "$B" > "$src/VERSION"
git -C "$src" commit -qam "v$B" && git -C "$src" tag "v$B"

PIN=$(sed -n 's/.*FLEET_OC_GOAL_PLUGIN_REF:-\(v[0-9.]*\)}.*/\1/p' "$ROOT"/install/*.sh | head -1)
eq "the goal plugin's pin is readable (control)" "$(printf '%s' "$PIN" | grep -cE '^v[0-9]+\.[0-9]+\.[0-9]+$')" 1
plug=$tmp/plug
git init -q -b main "$plug"
printf '{"name":"fixture"}\n' > "$plug/package.json"
git -C "$plug" add -A && git -C "$plug" commit -qm old && git -C "$plug" tag v0.0.1
echo new > "$plug/new.js"
git -C "$plug" add -A && git -C "$plug" commit -qm pin && git -C "$plug" tag "$PIN"

# new_home NAME: a scratch HOME with its own kit clone at vA. Sets H, K and P (the goal plugin's dir).
new_home() {
  H=$tmp/$1/home K=$tmp/$1/kit
  mkdir -p "$H/.local/share/opencode-compact-at-token-limit"
  git clone -q "$src" "$K" && git -C "$K" checkout -q -B main "v$A"
  printf '{"name":"fixture"}\n' > "$H/.local/share/opencode-compact-at-token-limit/package.json"
  P=$H/.local/share/opencode-goal-pro-max-complete-plugin
  git clone -q "$plug" "$P"
}
# (install/agy.sh runs without agy: the stub can't do its `mcp add`)
inst() { FLEET_AGY_BIN=$tmp/no-agy HOME=$H FLEET_PREFIX=$H/.local bash "$K/install/$1.sh" --no-desks "${@:2}" > "$tmp/install.log" 2>&1 \
  || { fail "install $1 ($(tail -1 "$tmp/install.log"))"; }; }
fleet() { HOME=$H FLEET_PREFIX=$H/.local "$K/bin/fleet" "$@"; }
update() { fleet update --to "v$B" > "$tmp/update.log" 2>&1; rc=$?; }
all() { local c; new_home "$1"; for c in codex opencode kiro agy; do inst "$c"; done; }
older_opencode() {  # as an older release left it: the plugin at an older tag, no /goal entry
  git -C "$P" -c advice.detachedHead=false checkout -q v0.0.1
  jq 'del(.command)' "$OC" > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
}
state() { if [ ! -e "$1" ]; then echo absent; elif grep -q "$M" "$1"; then echo fresh; else echo stale; fi; }
marker() { cut -d' ' -f1 "$H/.config/fleet/installed/$1" 2>/dev/null || echo none; }
doc() { fleet doctor install --json 2>/dev/null | jq -r --arg n "$1 files" '[.items[] | select(.name == $n) | .verdict + " " + (.fix // "")][0] // "none"'; }

# 1. what was still old
all all; OC=$H/.config/opencode/opencode.json
older_opencode
eq "before: codex outbox rules" "$(state "$H/.codex/rules/fleet-outbox.rules")" stale
update
eq "update exits 0" "$rc" 0
has "a full refresh ends in the plain line" "^updated: v$A -> v$B \([^)]*\)\$" "$tmp/update.log"
eq "codex outbox rules" "$(state "$H/.codex/rules/fleet-outbox.rules")" fresh
eq "opencode goal plugin at the pin" "$(git -C "$P" describe --tags)" "$PIN"
eq "opencode /goal entry" "$(jq -r '.command.goal.template' "$OC")" '$ARGUMENTS'
for c in codex opencode kiro agy; do eq "$c marker" "$(marker "$c")" "v$B"; done
eq "a skill file the release dropped is gone" "$([ -e "$H/.gemini/config/skills/running-the-decisions-desk/desk.sh" ] && echo there || echo gone)" gone
eq "a skill the release dropped is retired" "$([ -e "$H/.gemini/config/skills/retiring-the-fleet-into-handoffs" ] && echo there || echo gone)" gone
has "a dropped skill: its copy is named" '^retired: skill retiring-the-fleet-into-handoffs.*kept in .*install-backups' "$tmp/update.log"
hasnt "no edit is reported when nothing was edited" "had changed" "$tmp/update.log"
eq "doctor: codex files fine" "$(doc codex)" none
printf 'v0.0.1 2026-01-01T00:00:00Z\n' > "$H/.config/fleet/installed/codex"
eq "doctor: codex files older than the kit" "$(doc codex)" "stale fleet install codex --no-desks"
printf 'v0.0.1 2026-01-01T00:00:00Z\n' > "$H/.config/fleet/installed/codex"
fleet rules refresh > "$tmp/again.log" 2>&1
eq "a second refresh writes no file" "$(grep -cE '^(wrote|copied|linked|updated):' "$tmp/again.log")" 0
eq "a refresh moves the marker" "$(marker codex)" "v$B"

# 2. hand edits: replaced, named, and the text is kept
all edits; OC=$H/.config/opencode/opencode.json
E=mine542
SK=$H/.gemini/config/skills/running-the-decisions-desk/SKILL.md
for f in "$H/.codex/fleet-decide.config.toml" "$H/.codex/rules/fleet-outbox.rules" "$H/.gemini/config/agents/fleet-decide.md" "$SK"; do
  printf '\n# %s\n' "$E" >> "$f"
done
for f in "$H/.kiro/agents/fleet-decide.json" "$OC"; do
  jq --arg e "$E" 'if .agent then .agent["fleet-decide"].description = $e | .model = "mine/model" else .description = $e end' "$f" > "$tmp/x.json" && cat "$tmp/x.json" > "$f"
done
update
eq "edits: update exits 0" "$rc" 0
for w in fleet-decide.config.toml fleet-outbox.rules fleet-decide.md fleet-decide.json running-the-decisions-desk 'opencode.json \(agent fleet-decide\)'; do
  has "edits: names $w" "^WARN: you had changed .*$w.*; .* is in " "$tmp/update.log"
done
eq "edits: only the edited ones are named" "$(grep -c 'you had changed' "$tmp/update.log")" 6
bad=
while IFS= read -r c; do grep -rq "$E" "$c" 2>/dev/null || bad="$bad $c"; done < <(sed -n 's/^WARN: you had changed .* is in //p' "$tmp/update.log")
eq "edits: every named copy holds the edit" "${bad:-none}" none
eq "edits: the user's own opencode.json key stays" "$(jq -r .model "$OC")" mine/model

# 3. one CLI can't be refreshed: named with its command, the others are refreshed, no plain success
all broken; OC=$H/.config/opencode/opencode.json
{ echo '// my note'; cat "$OC"; } > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
cp "$OC" "$tmp/oc.before"
update
eq "broken: update exits 4" "$rc" 4
has "broken: names opencode and its command" '^STILL OLD: opencode.*fleet install opencode --no-desks' "$tmp/update.log"
has "broken: names the file and the line" 'opencode.json is not plain JSON.* line [0-9]+' "$tmp/update.log"
hasnt "broken: only opencode is named" '^STILL OLD: (codex|kiro|agy|claude)' "$tmp/update.log"
has "broken: the last word is not a plain success" "^updated: v$A -> v$B .*but .*STILL OLD" "$tmp/update.log"
eq "broken: the file is left as it was" "$(cmp "$OC" "$tmp/oc.before" && echo same)" same
eq "broken: codex refreshed" "$(state "$H/.codex/fleet-decide.config.toml")" fresh
eq "broken: kiro refreshed" "$(state "$H/.kiro/agents/fleet-decide.json")" fresh
eq "broken: agy refreshed" "$(state "$H/.gemini/config/agents/fleet-decide.md")" fresh
eq "broken: opencode marker stays old" "$(marker opencode)" "v$A"
eq "broken: doctor names it" "$(doc opencode)" "stale fleet install opencode --no-desks"
cat "$tmp/oc.before" | sed 1d > "$OC"
fleet update --to "v$B" > "$tmp/update.log" 2>&1; eq "broken, then fixed: a rerun exits 0" "$?" 0
eq "broken, then fixed: opencode marker" "$(marker opencode)" "v$B"

# 4. the goal plugin's origin is gone (offline): named, and the rest of OpenCode and the other CLIs are refreshed
all offline; OC=$H/.config/opencode/opencode.json
older_opencode; git -C "$P" remote set-url origin "$tmp/nowhere"; git -C "$P" tag -d "$PIN" >/dev/null
update
eq "offline: update exits 4" "$rc" 4
has "offline: names opencode" '^STILL OLD: opencode.*fleet install opencode --no-desks' "$tmp/update.log"
eq "offline: opencode agent refreshed" "$(jq -r '.agent["fleet-decide"].description' "$OC" | grep -c "$M")" 1
eq "offline: agy refreshed" "$(state "$H/.gemini/config/agents/fleet-decide.md")" fresh

# 5. a plugin clone with the user's own commits, or newer than the pin, is never moved
all own; OC=$H/.config/opencode/opencode.json
git -C "$P" commit -q --allow-empty -m mine; at=$(git -C "$P" rev-parse HEAD)
update
eq "own plugin commit: exits 0" "$rc" 0
eq "own plugin commit: left alone" "$(git -C "$P" rev-parse HEAD)" "$at"

# 5b. changed files in the clone: named; once committed, the named command moves the clone and keeps the commit on a branch
all ownfile; OC=$H/.config/opencode/opencode.json
older_opencode; echo mine > "$P/mine.js"
update
eq "own plugin file: update exits 4" "$rc" 4
git -C "$P" add -A; git -C "$P" commit -qm mine; at=$(git -C "$P" rev-parse HEAD)
fleet install opencode --no-desks > "$tmp/install.log" 2>&1; eq "own plugin file: the named command works" "$?" 0
eq "own plugin file: the clone is at the pin" "$(git -C "$P" describe --tags)" "$PIN"
b=$(git -C "$P" for-each-ref --contains "$at" --format='%(refname:short)' refs/heads)
has "own plugin file: the commit is on a branch, and it is named" "^kept: your commit .* ${b:-NO BRANCH}\$" "$tmp/install.log"

# 6. OpenCode was removed since: nothing is downloaded for it
all removed; OC=$H/.config/opencode/opencode.json
older_opencode
FLEET_OPENCODE_BIN=$tmp/no-opencode fleet update --to "v$B" > "$tmp/update.log" 2>&1; rc=$?
eq "removed: update exits 0" "$rc" 0
eq "removed: its files stay" "$(jq -r '.agent | has("fleet-decide")' "$OC")" true
eq "removed: the plugin is not fetched" "$(git -C "$P" describe --tags)" v0.0.1
has "removed: says so" '^note: the opencode command was not found on this machine; its kit files are kept: ' "$tmp/update.log"
eq "removed: the marker waits for the plugin" "$(marker opencode)" "v$A"
eq "back again: doctor names it" "$(doc opencode)" "stale fleet install opencode --no-desks"
update
eq "back again: an update brings the plugin" "$rc $(git -C "$P" describe --tags) $(marker opencode)" "0 $PIN v$B"

# 7. Claude only: no other CLI is run, asked for or written for, and no plugin is fetched
new_home claudeonly
mkdir -p "$H/.claude"; inst claude
git -C "$P" -c advice.detachedHead=false checkout -q v0.0.1
: > "$tmp/calls.log"
update
eq "claude only: update exits 0" "$rc" 0
eq "claude only: no CLI is run" "$(cat "$tmp/calls.log")" ""
for d in .codex .kiro .gemini .config/opencode; do eq "claude only: no $d written" "$([ -e "$H/$d" ] && echo written || echo none)" none; done
eq "claude only: no plugin fetched" "$(git -C "$P" describe --tags)" v0.0.1
eq "claude only: one marker, moved, and the kit's own list" "$(ls -A "$H/.config/fleet/installed" | LC_ALL=C sort | tr '\n' ' ')$(marker claude)" ".files claude v$B"
hasnt "claude only: no other CLI is mentioned" 'codex|opencode|kiro|agy' "$tmp/update.log"

# 8. agy's config is in a git repo: named with the command that works, and only while there is something to write
new_home gitdir; mkdir -p "$H/.gemini"; git -C "$H/.gemini" init -q
inst agy --allow-git-dir
update
eq "git repo: update exits 4" "$rc" 4
has "git repo: names the flag too" '^STILL OLD: agy.*fleet install agy --no-desks --allow-git-dir$' "$tmp/update.log"
FLEET_AGY_BIN=$tmp/no-agy fleet install agy --no-desks --allow-git-dir > "$tmp/install.log" 2>&1; eq "git repo: the named command works" "$?" 0
if [ "$(id -u)" != 0 ]; then  # behind for another reason than the repo: the command needs the flag all the same
  printf 'x\n' >> "$H/.gemini/config/agents/fleet-decide.md"; chmod 500 "$H/.gemini/config/agents"; chmod 400 "$H/.gemini/config/agents/fleet-decide.md"
  update; chmod 700 "$H/.gemini/config/agents"; chmod 600 "$H/.gemini/config/agents/fleet-decide.md"
  has "git repo, unwritable: names the flag" '^STILL OLD: agy.*fleet install agy --no-desks --allow-git-dir$' "$tmp/update.log"
  FLEET_AGY_BIN=$tmp/no-agy fleet install agy --no-desks --allow-git-dir > "$tmp/install.log" 2>&1
fi
update
eq "git repo: with nothing to write, an update exits 0" "$rc" 0
hasnt "git repo: and names nothing" 'STILL OLD' "$tmp/update.log"

# 9. an opencode.json the kit never wrote to, with a comment and a "fleet-..." of the user's own
new_home notours; inst codex; mkdir -p "$H/.config/opencode"
printf '// mine\n{"mcp": {"fleet-of-cars": {"type": "local"}}}\n' > "$H/.config/opencode/opencode.json"
update
eq "not ours: update exits 0" "$rc" 0
hasnt "not ours: opencode is not named" 'STILL OLD' "$tmp/update.log"

# 10. lanes scope: an edited OpenCode prompt is named, and its copy outlives a move back to global
all lanes; fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
L=$H/.config/fleet/lanes/decide.md
printf '\n%s\n' "$E" >> "$L"
update
eq "lanes: update exits 0" "$rc" 0
has "lanes: names the prompt" '^WARN: you had changed .*lanes/decide.md .*; .* is in ' "$tmp/update.log"
fleet rules refresh --rules-scope global > "$tmp/scope.log" 2>&1
eq "lanes: the prompts are gone after the move to global" "$([ -e "$H/.config/fleet/lanes" ] && echo there || echo gone)" gone
eq "lanes: the edit is still kept" "$(grep -rlq "$E" "$H" && echo kept || echo lost)" kept

# 10b. the same move when OpenCode can't be refreshed: its agents still point at the prompts, so those stay
all lanesbroken; OC=$H/.config/opencode/opencode.json
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
{ echo '// my note'; cat "$OC"; } > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet rules refresh --rules-scope global > "$tmp/scope.log" 2>&1
eq "lanes, broken: the prompts OpenCode points at stay" "$([ -f "$H/.config/fleet/lanes/decide.md" ] && echo there || echo gone)" there
sed 1d "$OC" > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
echo mine > "$H/.config/fleet/lanes/.mine.md"
fleet rules refresh --rules-scope global > "$tmp/scope.log" 2>&1
eq "lanes, fixed: the same move takes them out" "$? $([ -e "$H/.config/fleet/lanes" ] && echo there || echo gone)" "0 gone"
eq "lanes, fixed: a hidden file of yours is kept" "$(find "$H/.local/state/fleet/install-backups" -name .mine.md | grep -c .)" 1
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
{ echo '// my note'; cat "$OC"; } > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet rules refresh --cli codex --rules-scope global > "$tmp/scope.log" 2>&1
eq "lanes, only codex moved: the prompts stay" "$([ -f "$H/.config/fleet/lanes/decide.md" ] && echo there || echo gone)" there
sed 1d "$OC" > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
{ echo '// my note'; cat "$OC"; } > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet uninstall > "$tmp/scope.log" 2>&1
eq "lanes, uninstall that can't edit opencode.json: the prompts stay" "$([ -f "$H/.config/fleet/lanes/decide.md" ] && echo there || echo gone)" there
has "lanes, uninstall: says so" '^WARN: kept: lanes-scope prompts' "$tmp/scope.log"
sed 1d "$OC" > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet uninstall > "$tmp/scope.log" 2>&1
eq "lanes, uninstall again once fixed: it finishes" "$(grep -c 'fleet/lanes' "$OC") $([ -e "$H/.config/fleet/lanes" ] && echo there || echo gone)" "0 gone"

# 10d. the scope changes only once every CLI has moved: until then the same command, run again, finishes the move
all halfway; OC=$H/.config/opencode/opencode.json
rules() { echo "$(jq -r '(.instructions // []) | length' "$OC" 2>/dev/null) $(grep -c 'fleet-rules:end' "$H/.codex/AGENTS.md")"; }
inlanes() { [ -f "$H/.config/fleet/lanes/decide.md" ] && echo there || echo gone; }
eq "halfway: both have the rules (control)" "$(rules)" "1 1"
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
eq "halfway: lanes scope takes them out (control)" "$(rules)" "0 0"
{ echo '// my note'; cat "$OC"; } > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet rules refresh --rules-scope global > "$tmp/scope.log" 2>&1
eq "halfway: exits 4, the scope stays lanes" "$? $(fleet rules scope) $(inlanes)" "4 lanes there"
has "halfway: says so, with the command" '^WARN: the rules scope stays lanes.*fleet rules refresh --rules-scope global$' "$tmp/scope.log"
sed 1d "$OC" > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
update
eq "halfway: an update keeps lanes scope for both" "$rc $(rules) $(inlanes)" "0 0 0 there"
eq "halfway: the role prompts still carry the rules" "$(grep -c 'Fleet operating rules' "$H/.codex/fleet-decide.config.toml") $(jq -r '.agent["fleet-decide"].prompt' "$OC" | grep -c fleet/lanes)" "1 1"
fleet rules refresh --rules-scope global > "$tmp/scope.log" 2>&1
eq "halfway: the same command finishes the move" "$? $(fleet rules scope) $(rules) $(inlanes)" "0 global 1 1 gone"
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
fleet rules refresh --cli codex --rules-scope global > "$tmp/scope.log" 2>&1
has "halfway, --cli codex: names OpenCode with its command" '^WARN: opencode was left out of this move.*no fleet rules until.*fleet install opencode --no-desks$' "$tmp/scope.log"
fleet install opencode --no-desks > "$tmp/scope.log" 2>&1
eq "halfway, --cli codex: that command gives it the rules" "$(rules)" "1 1"
fleet uninstall --cli opencode > "$tmp/scope.log" 2>&1
fleet rules refresh > "$tmp/scope.log" 2>&1
eq "halfway: rules taken out of one CLI stay out" "$(rules)" "0 1"

# 10e. the lanes path spelled another way in opencode.json still counts
all spelled; OC=$H/.config/opencode/opencode.json
XDG_CONFIG_HOME=$H/.config/ fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
eq "spelled: opencode.json has the other spelling (control)" "$(grep -q 'config//fleet/lanes' "$OC" && echo yes || echo no)" yes
fleet rules refresh --cli codex --rules-scope global > "$tmp/scope.log" 2>&1
eq "spelled: the prompts stay" "$([ -f "$H/.config/fleet/lanes/decide.md" ] && echo there || echo gone)" there

sed 's#config//fleet/lanes#config\\/fleet\\/lanes#g' "$OC" > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
sed 's#/fleet/lanes/#\\/fleet\\/lanes\\/#g' "$OC" > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
eq "spelled: escaped slashes, the same path (control)" "$(grep -c 'fleet/lanes' "$OC") $(jq -r '.agent["fleet-decide"].prompt' "$OC" | grep -c fleet/lanes)" "0 1"
fleet rules refresh --cli codex --rules-scope global > "$tmp/scope.log" 2>&1
eq "spelled: with escaped slashes the prompts stay too" "$([ -f "$H/.config/fleet/lanes/decide.md" ] && echo there || echo gone)" there
fleet rules refresh > "$tmp/scope.log" 2>&1; fleet uninstall > "$tmp/scope.log" 2>&1
eq "spelled: an uninstall takes the unused prompts out" "$([ -e "$H/.config/fleet/lanes" ] && echo there || echo gone)" gone

# 10f. an opencode.json that can't be read is not "no OpenCode here"
if [ "$(id -u)" != 0 ]; then
  all unreadable; OC=$H/.config/opencode/opencode.json
  chmod 000 "$OC"; update
  eq "unreadable: update exits 4, the marker stays old" "$rc $(marker opencode)" "4 v$A"
  has "unreadable: names OpenCode" '^STILL OLD: opencode .*fleet install opencode --no-desks$' "$tmp/update.log"
  chmod 600 "$OC"; update
  eq "readable again: an update brings it up to date" "$rc $(marker opencode)" "0 v$B"
  printf 'v0.0.1 2026-01-01T00:00:00Z\n' > "$H/.config/fleet/installed/opencode"
  mv "$OC" "$OC.away"; ln -s "$H/nowhere.json" "$OC"
  fleet rules refresh > "$tmp/scope.log" 2>&1
  eq "a link to nowhere: exits 4, the marker stays old" "$? $(marker opencode)" "4 v0.0.1"
fi

# 10h. no kit files where the kit looks: not called up to date, and named
new_home elsewhere
CODEX_HOME=$H/other inst codex
update
eq "elsewhere: update exits 4, the marker stays old" "$rc $(marker codex)" "4 v$A"
has "elsewhere: names codex, how to drop it, CODEX_HOME and the command" '^STILL OLD: codex: no role files .*delete .*/installed/codex.*set CODEX_HOME to it first.*fleet install codex --no-desks$' "$tmp/update.log"
has "elsewhere: doctor's line has the variable too" 'no role files in .*set CODEX_HOME to it first' <(fleet doctor install 2>/dev/null)
eq "elsewhere: doctor says it too" "$(doc codex)" "stale fleet install codex --no-desks"
CODEX_HOME=$H/other fleet rules refresh > "$tmp/scope.log" 2>&1
eq "elsewhere: with CODEX_HOME set, a refresh updates them" "$? $(marker codex) $(state "$H/other/rules/fleet-outbox.rules")" "0 v$B fresh"

# 10j. a folder that is there but can't be opened (its disk is away, or it is closed): STILL OLD, and bringing it back helps
new_home away; inst codex; inst kiro; inst agy
for d in codex kiro gemini; do mv "$H/.$d" "$H/disk-$d"; ln -s "$H/nowhere/$d" "$H/.$d"; done
update
eq "away: update exits 4, the markers stay old" "$rc $(marker codex) $(marker kiro) $(marker agy)" "4 v$A v$A v$A"
for c in codex kiro agy; do has "away: names $c with its command" "^STILL OLD: $c .*fleet install $c --no-desks" "$tmp/update.log"; done
has "away: says to bring the folder back" "\\.codex can't be opened.*bring it back" "$tmp/update.log"
for d in codex kiro gemini; do rm "$H/.$d"; mv "$H/disk-$d" "$H/.$d"; done
if [ "$(id -u)" != 0 ]; then
  chmod 000 "$H/.codex"; fleet rules refresh > "$tmp/scope.log" 2>&1
  eq "closed folder: exits 4, only that CLI stays old" "$? $(marker codex) $(marker kiro) $(marker agy)" "4 v$A v$B v$B"
  chmod 700 "$H/.codex"
fi
fleet install codex --no-desks > "$tmp/scope.log" 2>&1
eq "folder back: the named command brings it up to date" "$? $(marker codex) $(state "$H/.codex/rules/fleet-outbox.rules")" "0 v$B fresh"

# 10k. the rules block alone, without the role files, is not "up to date"
new_home blockonly; inst codex
rm "$H"/.codex/fleet-*.config.toml; update
eq "block only: update exits 4, the marker stays old" "$rc $(marker codex)" "4 v$A"
has "block only: named" '^STILL OLD: codex: no role files for codex in ' "$tmp/update.log"
# it doesn't hold back a scope move of the others, and with FLEET_CLIS leaving it out it is no error
inst kiro; fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
fleet rules refresh --rules-scope global > "$tmp/scope.log" 2>&1
eq "block only: a scope move goes through, and still exits 4" "$? $(fleet rules scope)" "4 global"
echo 'FLEET_CLIS="claude,kiro"' >> "$H/.config/fleet/rules.env"; fleet rules refresh > "$tmp/scope.log" 2>&1
eq "block only, not in FLEET_CLIS: exits 0" "$? $(marker codex)" "0 v$A"
has "block only, not in FLEET_CLIS: a note with the command" '^note: codex was not refreshed.*fleet install codex --no-desks$' "$tmp/scope.log"
printf 'FLEET_CLIS="claude codex"\r\n' >> "$H/.config/fleet/rules.env"; fleet rules refresh > "$tmp/scope.log" 2>&1
eq "block only, FLEET_CLIS with a Windows line ending: exits 4" "$?" 4
FLEET_CLIS="claude codex" fleet rules refresh > "$tmp/scope.log" 2>&1
eq "block only, in FLEET_CLIS: exits 4 (control)" "$?" 4
rm "$H/.config/fleet/installed/codex"; fleet rules refresh > "$tmp/scope.log" 2>&1
eq "block only: without the marker nothing is left to say" "$? $(grep -c 'STILL OLD\|no role files' "$tmp/scope.log")" "0 0"

# 10m. files in another folder, away while the scope moves from lanes to global: nothing they need is deleted, and the
# first refresh that sees them again puts the rules in the home config
new_home movedaway
for c in codex opencode kiro agy; do CODEX_HOME=$H/o/codex KIRO_HOME=$H/o/kiro FLEET_AGY_HOME=$H/o/agy FLEET_OC_CONFIG_DIR=$H/o/oc inst "$c"; done
away_refresh() { CODEX_HOME=$H/o/codex KIRO_HOME=$H/o/kiro FLEET_AGY_HOME=$H/o/agy FLEET_OC_CONFIG_DIR=$H/o/oc fleet rules refresh "$@" > "$tmp/scope.log" 2>&1; }
homes() { grep -c 'fleet-rules:end' "$H/o/codex/AGENTS.md"; ls "$H/o/kiro/steering" "$H/o/agy/config/rules" | grep -cE '^(AGENTS.fleet|fleet-rules)\.md$'; jq '.instructions // [] | length' "$H/o/oc/opencode.json"; }
away_refresh --rules-scope lanes
eq "moved away: lanes scope, no rules in the homes (control)" "$? $(homes 2>/dev/null | xargs)" "0 0 0 0"
FLEET_CLIS=claude fleet rules refresh --rules-scope global > "$tmp/scope.log" 2>&1
eq "moved away: the scope moves, the prompts stay" "$? $(fleet rules scope) $([ -f "$H/.config/fleet/lanes/decide.md" ] && echo there || echo gone)" "0 global there"
away_refresh
eq "moved away: seen again, the rules are in every home" "$? $(homes 2>/dev/null | xargs)" "0 1 2 1"
eq "moved away: and the role files no longer carry them" "$(grep -l 'Fleet operating rules' "$H"/o/codex/fleet-*.toml "$H"/o/kiro/agents/fleet-*.json "$H"/o/agy/config/agents/fleet-*.md | wc -l | tr -d ' ') $(grep -c fleet/lanes "$H/o/oc/opencode.json")" "0 0"

# rules taken out with uninstall --cli stay out, also with a fleet-* file of your own that has them in it
sed 's/^/# /' "$K/rules/AGENTS.fleet.md" > "$H/o/codex/fleet-mine.config.toml"
CODEX_HOME=$H/o/codex fleet uninstall --cli codex > "$tmp/scope.log" 2>&1
eq "own role file: the uninstall took them out (control)" "$(grep -c 'fleet-rules:end' "$H/o/codex/AGENTS.md" 2>/dev/null || true) $(grep -c '## Fleet operating rules' "$H/o/codex/fleet-mine.config.toml")" "0 1"
away_refresh
eq "own role file: a refresh doesn't put them back" "$? $(grep -c 'fleet-rules:end' "$H/o/codex/AGENTS.md" 2>/dev/null || true)" "0 0"

# 10l. one place inside a CLI's folder that can't be opened (the rest can) is not "nothing installed there"
all inside; P=$H/.local/share/opencode-goal-pro-max-complete-plugin
inside() { # CLI PATH: on a link to nowhere, then closed; then back
  printf 'v0.0.1 2026-01-01T00:00:00Z\n' > "$H/.config/fleet/installed/$1"
  mv "$2" "$2.disk"; ln -s "$H/nowhere/x" "$2"
  fleet rules refresh > "$tmp/scope.log" 2>&1
  eq "inside, ${2#"$H/"} to nowhere: exits 4, $1 stays old" "$? $(marker "$1")" "4 v0.0.1"
  has "inside, ${2#"$H/"}: named" "^FAIL ${2//./\\.} can't be opened" "$tmp/scope.log"
  rm "$2"; mv "$2.disk" "$2"
  if [ "$(id -u)" != 0 ]; then
    chmod 000 "$2"; fleet rules refresh > "$tmp/scope.log" 2>&1
    eq "inside, ${2#"$H/"} closed: exits 4, $1 stays old" "$? $(marker "$1")" "4 v0.0.1"
    chmod 700 "$2"
  fi
  fleet rules refresh > "$tmp/scope.log" 2>&1
  eq "inside, ${2#"$H/"} back: a refresh is enough" "$? $(marker "$1")" "0 v$(cat "$K/VERSION")"
}
[ -d "$P" ] || mkdir -p "$P"
inside codex "$H/.codex/AGENTS.md"
inside codex "$H/.codex/rules"
inside kiro "$H/.kiro/steering"
inside agy "$H/.gemini/config/skills"
inside agy "$H/.gemini/config/rules"
inside opencode "$P"
if [ "$(id -u)" != 0 ]; then
  printf 'v0.0.1 2026-01-01T00:00:00Z\n' > "$H/.config/fleet/installed/opencode"
  chmod 311 "$H/.local/share"; fleet rules refresh > "$tmp/scope.log" 2>&1
  eq "inside: ~/.local/share without listing is fine" "$? $(marker opencode)" "0 v$(cat "$K/VERSION")"
  chmod 755 "$H/.local/share"
fi
printf 'v0.0.1 2026-01-01T00:00:00Z\n' > "$H/.config/fleet/installed/opencode"
has "doctor: OpenCode's folder variable" 'set FLEET_OC_CONFIG_DIR to it first' <(FLEET_OC_CONFIG_DIR=$H/none fleet doctor install 2>/dev/null)
eq "doctor: no such hint where the files are" "$(fleet doctor install 2>/dev/null | grep -c 'FLEET_OC_CONFIG_DIR to it')" 0
fleet rules refresh > "$tmp/scope.log" 2>&1
# in lanes scope no home config has a rules copy, so a rules place that is away is no reason to stop
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
mv "$H/.codex/AGENTS.md" "$H/md.disk" 2>/dev/null; ln -s "$H/nowhere/x" "$H/.codex/AGENTS.md"
fleet rules refresh > "$tmp/scope.log" 2>&1
eq "inside, lanes scope: AGENTS.md to nowhere doesn't matter" "$?" 0

# 10i. a removed OpenCode whose opencode.json can't be edited: a note, and the other CLIs still move
all goneoc; OC=$H/.config/opencode/opencode.json
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
{ echo '// my note'; cat "$OC"; } > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
export FLEET_OPENCODE_BIN=$tmp/no-opencode
update
eq "removed, broken opencode.json: update exits 0" "$rc" 0
has "removed, broken opencode.json: a note" '^note: the opencode command was not found' "$tmp/update.log"
fleet rules refresh --rules-scope global > "$tmp/scope.log" 2>&1
eq "removed, broken opencode.json: the others move, its prompts stay" "$? $(fleet rules scope) $(grep -c 'fleet-rules:end' "$H/.codex/AGENTS.md") $([ -f "$H/.config/fleet/lanes/decide.md" ] && echo there || echo gone)" "0 global 1 there"
has "removed, broken opencode.json: the note has the command for later" 'When it is back, .*fleet install opencode --no-desks$' "$tmp/scope.log"
unset FLEET_OPENCODE_BIN

# 10g. linked agy skills: the command keeps them linked
new_home linked; inst agy --link
printf 'v0.0.1 2026-01-01T00:00:00Z\n' > "$H/.config/fleet/installed/agy"
eq "linked: doctor's command keeps the links" "$(doc agy)" "stale fleet install agy --no-desks --link"
fleet uninstall > "$tmp/uninstall.log" 2>&1; update
has "linked: so does the update's" '^STILL OLD: agy .*fleet install agy --no-desks --link$' "$tmp/update.log"
# a copy among the links: --link would replace it, so neither command has it
n=$(ls "$H/.gemini/config/skills" | sed -n 1p); s=$H/.gemini/config/skills/$n
rm "$s"; cp -R "$K/skills/$n" "$s"
eq "linked, one copy: doctor's command leaves the copy" "$(doc agy)" "stale fleet install agy --no-desks"
fleet rules refresh > "$tmp/scope.log" 2>&1
has "linked, one copy: so does the refresh's" '^STILL OLD: agy .*fleet install agy --no-desks$' "$tmp/scope.log"
all globalbroken; OC=$H/.config/opencode/opencode.json
{ echo '// my note'; cat "$OC"; } > "$tmp/x.json" && cat "$tmp/x.json" > "$OC"
fleet uninstall > "$tmp/scope.log" 2>&1
has "uninstall, broken opencode.json: names the entry left in it" '^WARN: .*fleet uninstall again, or take .*AGENTS.fleet.md out of its instructions' "$tmp/scope.log"

# 10c. a move to lanes scope takes Kiro's and Antigravity's rule files out: an edited one is kept as a copy and named
all lanesrules
for f in "$H/.kiro/steering/AGENTS.fleet.md" "$H/.gemini/config/rules/fleet-rules.md"; do printf '\n%s\n' "$E" >> "$f"; done
fleet rules refresh --rules-scope lanes > "$tmp/scope.log" 2>&1
for f in "$H/.kiro/steering/AGENTS.fleet.md" "$H/.gemini/config/rules/fleet-rules.md"; do
  c=$(sed -n "s#^WARN: you had changed $f .* is in ##p" "$tmp/scope.log")
  eq "to lanes: ${f##*/} is gone, its copy named and whole" "$([ ! -e "$f" ] && grep -c "$E" "${c:-/nonexistent}" 2>/dev/null)" 1
done

# 11. after `fleet uninstall` the role files stay and can't be refreshed: named; Claude has nothing left, so it is not
all unlayered; mkdir -p "$H/.claude"; inst claude
fleet uninstall > "$tmp/uninstall.log" 2>&1
update
eq "uninstalled: update exits 4" "$rc" 4
for c in codex opencode kiro agy; do has "uninstalled: names $c" "^STILL OLD: $c .*fleet install $c --no-desks" "$tmp/update.log"; done
hasnt "uninstalled: not Claude" '^STILL OLD: claude' "$tmp/update.log"
eq "uninstalled: doctor has nothing on Claude's files" "$(doc claude)" none
eq "uninstalled: the rules are not put back" "$([ -e "$H/.config/fleet/AGENTS.fleet.md" ] && echo back || echo out)" out

# 11b. the same with agy's config in a git repo, and with a CLI that was removed too
new_home unlayeredgit; mkdir -p "$H/.gemini"; git -C "$H/.gemini" init -q
inst agy --allow-git-dir; inst codex
fleet uninstall > "$tmp/uninstall.log" 2>&1
export FLEET_CODEX_BIN=$tmp/no-codex
update
eq "uninstalled, git repo: update exits 4" "$rc" 4
has "uninstalled, git repo: names the flag too" '^STILL OLD: agy.*fleet install agy --no-desks --allow-git-dir$' "$tmp/update.log"
eq "uninstalled, git repo: doctor names it too" "$(doc agy)" "stale fleet install agy --no-desks --allow-git-dir"
hasnt "uninstalled, removed: codex is not asked for" '^STILL OLD: codex' "$tmp/update.log"
has "uninstalled, removed: a note says so" '^note: the codex command was not found' "$tmp/update.log"
eq "uninstalled, removed: doctor asks nothing for it" "$(doc codex)" none
FLEET_AGY_BIN=$tmp/no-agy fleet install agy --no-desks --allow-git-dir > "$tmp/install.log" 2>&1; eq "uninstalled, git repo: the named command works" "$?" 0
update
eq "uninstalled, git repo: then an update exits 0" "$rc" 0
unset FLEET_CODEX_BIN

# 12. the Claude plugin's marketplace is gone and can't be put back
new_home plugin; mkdir -p "$H/.claude"; inst claude
printf '{"extraKnownMarketplaces": {"fleet-kit": {"source": {"source": "directory", "path": "%s"}}}}\n' "$tmp/moved-away" > "$H/.claude/settings.json"
mkdir -p "$tmp/failbin"; printf '#!/bin/sh\nexit 1\n' > "$tmp/failbin/claude"; chmod +x "$tmp/failbin/claude"
PATH=$tmp/failbin:$PATH update
eq "plugin: claude can't be asked: update exits 4" "$rc" 4
has "plugin: names Claude and its command" '^STILL OLD: claude.*fleet install claude --no-desks' "$tmp/update.log"
cat > "$tmp/failbin/claude" <<'EOF'
#!/bin/sh
[ "$2" = list ] || exit 1
echo '[{"id": "fleet@fleet-kit", "enabled": true, "readFromFolder": null}]'
EOF
PATH=$tmp/failbin:$PATH update
eq "plugin: it can't be re-pointed: update exits 4" "$rc" 4
has "plugin: names it again" '^STILL OLD: claude.*fleet install claude --no-desks$' "$tmp/update.log"
mv "$H/.claude/settings.json" "$H/my-settings.json"; ln -s "$H/my-settings.json" "$H/.claude/settings.json"
PATH=$tmp/failbin:$PATH update
has "plugin: settings.json is a symlink: names the flag too" '^STILL OLD: claude.*fleet install claude --no-desks --allow-git-dir$' "$tmp/update.log"

# 12b. claude off PATH but where a lane finds it
rm "$H/.claude/settings.json"; mv "$H/my-settings.json" "$H/.claude/settings.json"
mkdir -p "$H/.local/bin"; mv "$tmp/failbin/claude" "$H/.local/bin/claude"; mv "$tmp/bin/claude" "$tmp/claude.off"
off=$(IFS=:; for d in $PATH; do [ -x "$d/claude" ] || printf '%s:' "$d"; done)
if ! (PATH=$off; command -v git && command -v jq && command -v python3) > /dev/null; then echo "SKIP plugin, off PATH: claude shares a dir with git, jq or python3"; else
  PATH=${off%:} update
  eq "plugin, off PATH: update exits 4" "$rc" 4
  has "plugin, off PATH: names Claude" '^STILL OLD: claude' "$tmp/update.log"
fi
mv "$tmp/claude.off" "$tmp/bin/claude"

# 12c. an old Kiro steering file with an edit in it is copied before the installer takes it out
all oldsteer; f=$H/.kiro/steering/fleet-rules.md
printf '<!-- fleet-rules:begin -->\n<!-- fleet-rules:end -->\n%s\n' "$E" > "$f"
inst kiro
eq "old Kiro steering file: gone, its copy is named" "$([ ! -e "$f" ] && grep -c "^  $f.fleet-bak" "$tmp/install.log")" 1

# 13. a run id left in the environment (a tmux server can hand one to every lane) never reuses the older run's copies
all runid; S=$H/.gemini/config/skills/running-the-decisions-desk/SKILL.md; C=$H/.codex/fleet-decide.config.toml
export FC_RUN_ID=left-over
for e in edit-one edit-two edit-three edit-four; do
  printf '\n# %s\n' "$e" | tee -a "$S" >> "$C"
  case $e in
    edit-one|edit-two) fleet rules refresh > "$tmp/$e.log" 2>&1 ;;
    *) for c in codex agy; do inst "$c"; cat "$tmp/install.log"; done > "$tmp/$e.log" ;;  # the installer script by itself
  esac
  while IFS= read -r c; do grep -rq "$e" "$c" 2>/dev/null || fail "run id: $c does not hold $e"; done < <(sed -n 's/^WARN: you had changed .* is in //p' "$tmp/$e.log")
  eq "run id: $e, both files named" "$(grep -c 'you had changed' "$tmp/$e.log")" 2
done
unset FC_RUN_ID

# 14. a file that was already right is remembered too, so a later edit of it is named
rm "$H/.config/fleet/installed/.files"; fleet rules refresh > "$tmp/again.log" 2>&1
eq "an unchanged Kiro agent is on the list" "$(grep -c 'agents/fleet-decide.json$' "$H/.config/fleet/installed/.files")" 1

# 15. a Kiro lane's own generated home keeps no copies, so none is named
L=$H/.local/state/fleet/acp/kiro/w1
lane_home() { HOME=$H FLEET_PREFIX=$H/.local bash "$K/install/kiro-lane-home.sh" "$L" decide > "$tmp/lane.log" 2>&1 || fail "lane home ($(tail -1 "$tmp/lane.log"))"; }
lane_home
jq '.description = "mine"' "$L/agents/fleet-decide.json" > "$tmp/x.json" && cat "$tmp/x.json" > "$L/agents/fleet-decide.json"
lane_home
hasnt "lane home: no copy is named" 'is in ' "$tmp/lane.log"
eq "lane home: nothing on the kit's list" "$(cat "$H"/.config/fleet/installed/.files "$H"/.config/fleet/installed/.replaced.* 2>/dev/null | grep -c "$L")" 0

# 16. a step that fails in the middle of one CLI counts (bash ignores set -e in some forms of the call)
if [ "$(id -u)" != 0 ]; then
  all midway; chmod 500 "$H/.kiro/agents"
  update; chmod 700 "$H/.kiro/agents"
  eq "midway: update exits 4" "$rc" 4
  has "midway: names kiro" '^STILL OLD: kiro' "$tmp/update.log"
  eq "midway: kiro's marker stays old" "$(marker kiro)" "v$A"
fi

fleet rules refresh --help > "$tmp/help.log" 2>&1
hasnt "the help shows no code" '^set -eu' "$tmp/help.log"

own_tmux_check

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAILED"
[ "$fails" = 0 ]
