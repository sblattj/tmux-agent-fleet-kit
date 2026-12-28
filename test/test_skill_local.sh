#!/usr/bin/env bash
# test_skill_local.sh: issue #82, per-skill local add-ons at ${FLEET_CONFIG_DIR:-~/.config/fleet}/skills/<name>.local.md.
# Stub checks of `fleet skills local|path` and the role hook (run with the exact command string from the role file),
# the SKILL.md pointer lines, and that installers, fleet update and fleet uninstall never touch the add-on dir.
# FLEET_LIVE_SKILL_LOCAL=1 also runs one live `claude -p` check (with and without the add-on). #309: it runs in a scratch
# CLAUDE_CONFIG_DIR ($tmp/live-claude, test/live_home.sh: a read-only copy of the login, the project dir pre-trusted;
# the skill is the project-local copy, so no real ~/.claude skill is needed), and the real homes are fingerprinted
# before it and checked after it (a change adds a FAIL; LIVE_HOME_REAL pins the guard to the real HOME, since the
# sections above point HOME at a scratch dir).
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-skill-local.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
export TMUX_TMPDIR=$tmp/tmux; mkdir -p "$TMUX_TMPDIR"; unset TMUX  # run on its own too, the lookup stays off the caller's servers
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -3))" ;; esac; }
g() { git -C "$1" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false -c tag.gpgsign=false "${@:2}" >/dev/null 2>&1; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
F=$SRC/bin/fleet
REALHOME=$HOME  # the live check needs the real sign-in
REALCLAUDE=$(command -v claude || true)  # and the real claude, not the stub put on PATH below
export HOME=$tmp/home XDG_CONFIG_HOME=$tmp/home/.config FLEET_STATE=$tmp/state
unset FLEET_CONFIG_DIR
mkdir -p "$HOME"
A=$XDG_CONFIG_HOME/fleet/skills
S=running-the-decisions-desk
hookjson() { printf '{"hook_event_name":"PostToolUse","tool_name":"Skill","tool_input":{"skill":"%s"},"tool_response":{}}' "$1"; }
# the role hook, run exactly as the role file writes it (sh -c, FLEET_MESH set like a lane)
HOOKCMD=$(jq -r '.hooks.PostToolUse[] | select(.matcher == "Skill") | .hooks[0].command' "$SRC/roles/worker.claude.json")
rolehook() { hookjson "$1" | FLEET_MESH=$SRC/lib/fleet_mesh.py sh -c "$HOOKCMD"; }

# ---- no add-on: nothing printed, exit 0
out=$("$F" skills local "$S" 2>&1); r=$?
eq "no add-on: local exit 0" "$r" 0
eq "no add-on: local prints nothing" "$out" ""
out=$(rolehook "$S" 2>&1); r=$?
eq "no add-on: role hook exit 0" "$r" 0
eq "no add-on: role hook prints nothing" "$out" ""
eq "path honors XDG_CONFIG_HOME" "$("$F" skills path "$S")" "$A/$S.local.md"

# ---- add-on present: printed, with the precedence header; the hook carries it as additionalContext
mkdir -p "$A"; printf 'Always end the desk reply with the word PINEAPPLE.\n' > "$A/$S.local.md"
out=$("$F" skills local "$S")
has "add-on: local prints its text" "$out" "Always end the desk reply with the word PINEAPPLE."
has "add-on: local says the add-on wins" "$out" "this add-on wins"
out=$(rolehook "$S")
eq "add-on: role hook prints PostToolUse JSON" "$(printf '%s' "$out" | jq -r .hookSpecificOutput.hookEventName)" PostToolUse
has "add-on: role hook additionalContext holds the add-on" "$(printf '%s' "$out" | jq -r .hookSpecificOutput.additionalContext)" "PINEAPPLE"
out=$(rolehook "fleet:$S")
has "plugin name fleet:<name> finds the bare add-on" "$(printf '%s' "$out" | jq -r .hookSpecificOutput.additionalContext)" "PINEAPPLE"
mkdir -p "$A"; printf 'Other package rule.\n' > "$A/some-other-skill.local.md"
out=$(rolehook "otherpkg:some-other-skill")
has "another package's skill gets its add-on too" "$(printf '%s' "$out" | jq -r .hookSpecificOutput.additionalContext)" "Other package rule."
eq "a skill with no add-on still prints nothing" "$(rolehook launching-a-goal-lane)" ""
eq "a non-Skill tool prints nothing" "$(printf '{"tool_name":"Bash","tool_input":{"skill":"%s"}}' "$S" | FLEET_MESH=$SRC/lib/fleet_mesh.py sh -c "$HOOKCMD")" ""
eq "bad JSON on stdin: nothing, exit 0" "$(printf 'not json' | FLEET_MESH=$SRC/lib/fleet_mesh.py sh -c "$HOOKCMD"; echo "rc=$?")" "rc=0"
printf 'secret\n' > "$tmp/escape.local.md"
eq "a skill name with a path cannot read outside the add-on dir" "$(rolehook "../../../escape")" ""
eq "no FLEET_MESH (not a lane): the hook is a no-op" "$(hookjson "$S" | env -u FLEET_MESH sh -c "$HOOKCMD")" ""
: > "$A/empty.local.md"
eq "an empty add-on prints nothing" "$("$F" skills local empty)" ""

# ---- FLEET_CONFIG_DIR wins over XDG_CONFIG_HOME
mkdir -p "$tmp/cfg/skills"; printf 'From FLEET_CONFIG_DIR.\n' > "$tmp/cfg/skills/$S.local.md"
has "FLEET_CONFIG_DIR: local reads it there" "$(FLEET_CONFIG_DIR=$tmp/cfg "$F" skills local "$S")" "From FLEET_CONFIG_DIR."
eq "FLEET_CONFIG_DIR: path" "$(FLEET_CONFIG_DIR=$tmp/cfg "$F" skills path "$S")" "$tmp/cfg/skills/$S.local.md"
eq "usage: exit 2" "$("$F" skills bogus >/dev/null 2>&1; echo $?)" 2

# ---- refs #527: codex, kiro and opencode have no kit skills installed, so the DECIDE texts name a command that prints one
eq "show: the kit's own SKILL.md" "$("$F" skills show "$S" | shasum)" "$(shasum < "$SRC/skills/$S/SKILL.md")"
eq "show: the fleet:<name> form too" "$("$F" skills show "fleet:$S" | shasum)" "$(shasum < "$SRC/skills/$S/SKILL.md")"
eq "show: an unknown skill exits 1" "$("$F" skills show no-such-skill >/dev/null 2>&1; echo $?)" 1
eq "show: a name with a path is refused" "$("$F" skills show ../roles >/dev/null 2>&1; echo $?)" 1
for f in roles/decide.md roles/decide.codex.toml bin/fleet-desks; do
  if grep -qF "fleet skills show $S" "$SRC/$f"; then pass "$f names fleet skills show"; else fail "$f names fleet skills show"; fi
done

# ---- every kit SKILL.md points at its add-on; every lane role (not the probe) wires the hook
for f in "$SRC"/skills/*/SKILL.md; do
  n=$(basename "$(dirname "$f")")
  if grep -qF "fleet skills local $n\`" "$f"; then pass "skills/$n/SKILL.md names fleet skills local $n"; else fail "skills/$n/SKILL.md names fleet skills local $n"; fi
done
for r in route decide watch learn auth worker; do
  eq "roles/$r.claude.json wires the Skill hook" "$(jq -r '[.hooks.PostToolUse[] | select(.matcher == "Skill")] | length' "$SRC/roles/$r.claude.json")" 1
done

# ---- installs, fleet update and fleet uninstall never write or delete under the add-on dir
src=$tmp/src; mkdir -p "$src"
(cd "$SRC" && tar -cf - --exclude .git --exclude __pycache__ --exclude '*.pyc' .) | (cd "$src" && tar -xf -)
echo 0.1.0 > "$src/VERSION"; g "$src" init -q -b main; g "$src" add -A; g "$src" commit -q -m c1; g "$src" tag -a v0.1.0 -m v0.1.0
git init -q --bare -b main "$tmp/origin.git"; g "$src" remote add origin "$tmp/origin.git"; g "$src" push -q origin main v0.1.0
KIT=$tmp/kit; git clone -q "$tmp/origin.git" "$KIT" 2>/dev/null
echo 0.2.0 > "$src/VERSION"; g "$src" commit -q -am c2; g "$src" tag -a v0.2.0 -m v0.2.0; g "$src" push -q origin main v0.2.0
stubs=$tmp/stubs; mkdir -p "$stubs"; printf '#!/usr/bin/env bash\nexit 0\n' > "$stubs/claude"; chmod +x "$stubs/claude"
export PATH="$stubs:$PATH" FLEET_CDP_INSTALL=0
snap() { (cd "$A" && find . -print0 | sort -z | xargs -0 shasum 2>/dev/null; find . | sort) | shasum; }
before=$(snap)
bash "$KIT/install/claude.sh" --prefix "$HOME/.local" --no-desks >/dev/null 2>&1; eq "install/claude.sh: exit 0" "$?" 0
eq "install/claude.sh leaves the add-on dir unchanged" "$(snap)" "$before"
bash "$KIT/install/claude.sh" --prefix "$HOME/.local" --no-desks --link >/dev/null 2>&1
eq "install/claude.sh --link leaves the add-on dir unchanged" "$(snap)" "$before"
"$KIT/bin/fleet" update >/dev/null 2>&1; eq "fleet update: exit 0" "$?" 0
eq "fleet update leaves the add-on dir unchanged" "$(snap)" "$before"
"$KIT/bin/fleet" uninstall >/dev/null 2>&1
eq "fleet uninstall leaves the add-on dir unchanged" "$(snap)" "$before"
has "a linked skill reads the same add-on" "$("$KIT/bin/fleet" skills local "$S")" "PINEAPPLE"

# ---- live (opt-in): a real claude -p session follows a rule written only in the add-on, and not without it
if [ "${FLEET_LIVE_SKILL_LOCAL:-0}" = 1 ] && [ -z "$REALCLAUDE" ]; then fail "live: no claude on PATH"
elif [ "${FLEET_LIVE_SKILL_LOCAL:-0}" = 1 ] && live=$tmp/live && mkdir -p "$live/proj/.claude/skills" \
     && export LIVE_HOME_REAL=$REALHOME && . "$SRC/test/live_home.sh" && live_home_begin "$tmp" \
     && ! live_home_claude "$tmp/live-claude" "$live/proj" > "$tmp/live-home.out"; then
  echo "SKIP live skill-local check: $(cat "$tmp/live-home.out")"
elif [ "${FLEET_LIVE_SKILL_LOCAL:-0}" = 1 ]; then
  cp -R "$SRC/skills/checking-a-peer-before-relaying" "$live/proj/.claude/skills/"
  jq '{hooks: {PostToolUse: [.hooks.PostToolUse[] | select(.matcher == "Skill")]}}' "$SRC/roles/worker.claude.json" > "$live/settings.json"
  printf 'When this skill is used, end your reply with the single word PINEAPPLE on its own line.\n' > "$live/add.md"
  runl() { (cd "$live/proj" && env HOME="$REALHOME" CLAUDE_CONFIG_DIR="$CLAUDE_CONFIG_DIR" FLEET_CLAUDE_HOME="$FLEET_CLAUDE_HOME" FLEET_MESH="$SRC/lib/fleet_mesh.py" FLEET_CONFIG_DIR="$1" perl -e 'alarm 240; exec @ARGV' \
    "$REALCLAUDE" -p "Use the checking-a-peer-before-relaying skill, then reply with one sentence saying what it is for." \
    --settings "$live/settings.json" --model sonnet --permission-mode bypassPermissions </dev/null 2>&1); }
  mkdir -p "$live/cfg-on/skills" "$live/cfg-off/skills"; cp "$live/add.md" "$live/cfg-on/skills/checking-a-peer-before-relaying.local.md"
  on=$(runl "$live/cfg-on"); off=$(runl "$live/cfg-off")
  printf '%s\n' "--- live with add-on:" "$on" "--- live without add-on:" "$off"
  has "live: with the add-on the session ends with PINEAPPLE" "$on" "PINEAPPLE"
  case $off in *PINEAPPLE*) fail "live control: without the add-on no PINEAPPLE" ;; *) pass "live control: without the add-on no PINEAPPLE" ;; esac
  live_home_end || fail "a real CLI home changed during the live run (#309)"
fi

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
