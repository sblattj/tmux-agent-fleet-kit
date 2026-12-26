#!/usr/bin/env bash
# test_link.sh: issue #81. install/agy.sh --link (symlinks instead of copies), the git-tracked-dir guard
# (--allow-git-dir, --gitignore) and --dry-run, against scratch HOMEs, a scratch git repo as the agy config dir
# (~/.gemini/config), and a scratch kit with a local bare origin so `fleet update` can move the links. Claude Code
# gets the skills from the plugin since issue #79 (test_plugin.sh), so agy is the CLI that still copies or links them.
# One PASS/FAIL line per assertion.
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-link.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
export TMUX_TMPDIR=$tmp/tmux; mkdir -p "$TMUX_TMPDIR"; unset TMUX  # run on its own too, the lookup stays off the caller's servers
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -5))" ;; esac; }
g() { git -C "$1" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false -c tag.gpgsign=false "${@:2}" >/dev/null 2>&1; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }

# ---- scratch kit v0.1.0 on a bare origin; v0.2.0 pushed later for the update check
src=$tmp/src; mkdir -p "$src"
(cd "$SRC" && tar -cf - --exclude .git --exclude __pycache__ --exclude '*.pyc' .) | (cd "$src" && tar -xf -)
echo 0.1.0 > "$src/VERSION"
g "$src" init -q -b main; g "$src" add -A; g "$src" commit -q -m c1; g "$src" tag -a v0.1.0 -m v0.1.0
git init -q --bare -b main "$tmp/origin.git"; g "$src" remote add origin "$tmp/origin.git"; g "$src" push -q origin main v0.1.0
KIT=$tmp/kit; git clone -q "$tmp/origin.git" "$KIT" 2>/dev/null
export FLEET_AGY_BIN=/nonexistent
unset FLEET_CONFIG_DIR FLEET_DESK_GOAL XDG_STATE_HOME FLEET_NAME FLEET_ROLE
inst() { bash "$KIT/install/agy.sh" --prefix "$HOME/.local" --no-desks "$@"; }
newhome() { export HOME=$tmp/$1 FLEET_STATE=$tmp/$1-state XDG_CONFIG_HOME=$tmp/$1/.config FLEET_AGY_HOME=$tmp/$1/.gemini
  CFG=$tmp/$1/.gemini/config; mkdir -p "$CFG"; }

# ---- 1. the agy config dir is a git repo: refuse without the flag, write nothing
newhome h1
g "$CFG" init -q; printf 'mine\n' > "$CFG/CLAUDE.md"; g "$CFG" add -A; g "$CFG" commit -q -m init
before=$(git -C "$CFG" status --porcelain --ignored)
out=$(inst 2>&1); r=$?
after=$(git -C "$CFG" status --porcelain --ignored)
eq "git-tracked config dir, no flag: exit 1" "$r" 1
eq "git-tracked config dir, no flag: git status --porcelain unchanged" "$after" "$before"
eq "git-tracked config dir, no flag: no skills dir" "$([ -e "$CFG/skills" ] && echo yes || echo no)" no
eq "git-tracked config dir, no flag: no bin links either (refused before any write)" "$([ -e "$HOME/.local/bin/fleet" ] && echo yes || echo no)" no
eq "git-tracked config dir, no flag: no agy rule written" "$([ -e "$CFG/rules/fleet-rules.md" ] && echo yes || echo no)" no
has "refusal names the repo" "$out" "inside the git repo $CFG"
has "refusal prints a .gitignore line per skill" "$out" "  skills/running-the-decisions-desk"
has "refusal names the flags" "$out" "--allow-git-dir"
dout=$(inst --dry-run 2>&1); r=$?
eq "--dry-run into git-tracked config dir: same refusal, exit 1" "$r" 1
has "--dry-run prints the same .gitignore lines" "$dout" "  skills/running-the-decisions-desk"

# ---- 2. with --allow-git-dir: writes go ahead, the lines are printed, no .gitignore change
out=$(inst --allow-git-dir 2>&1); r=$?
eq "--allow-git-dir: exit 0" "$r" 0
eq "--allow-git-dir: skills copied" "$([ -f "$CFG/skills/running-the-decisions-desk/SKILL.md" ] && echo yes || echo no)" yes
has "--allow-git-dir: still prints the .gitignore lines" "$out" "  skills/launching-a-goal-lane"
eq "--allow-git-dir: no .gitignore written" "$([ -e "$CFG/.gitignore" ] && echo yes || echo no)" no

# ---- 3. --gitignore: appends the lines once, no backup file inside the repo
inst --gitignore >/dev/null 2>&1
eq "--gitignore: the desk skill line is in .gitignore" "$(grep -cx 'skills/running-the-decisions-desk' "$CFG/.gitignore")" 1
inst --gitignore >/dev/null 2>&1
eq "--gitignore rerun: no duplicate line" "$(grep -cx 'skills/running-the-decisions-desk' "$CFG/.gitignore")" 1
eq "--gitignore: no .gitignore backup left in the repo" "$(ls "$CFG" | grep -c 'gitignore.fleet-bak')" 0
eq "--gitignore: the kit skills are now ignored by git" "$(git -C "$CFG" status --porcelain | grep -c 'skills/')" 0

# ---- 4. --link in a plain HOME: links into the kit, rerun unchanged, dry-run shows the plan
newhome h2
dout=$(inst --link --dry-run 2>&1)
has "--link --dry-run: would link" "$dout" "would link: skill running-the-decisions-desk"
eq "--link --dry-run: nothing written" "$([ -e "$CFG/skills" ] && echo yes || echo no)" no
inst --link >/dev/null 2>&1; r=$?
eq "--link: exit 0" "$r" 0
n_links=0; n_ok=0
for d in "$KIT"/skills/*/; do
  n=$(basename "$d"); l=$CFG/skills/$n
  [ -L "$l" ] && n_links=$((n_links + 1))
  [ "$(cd "$l" 2>/dev/null && pwd -P)" = "$(cd "$d" && pwd -P)" ] && n_ok=$((n_ok + 1))
done
n_kit=$(ls -d "$KIT"/skills/*/ | wc -l | tr -d ' ')
eq "--link: every kit skill is a symlink" "$n_links" "$n_kit"
eq "--link: every link resolves into the kit checkout" "$n_ok" "$n_kit"
out=$(inst --link 2>&1)
eq "--link rerun: every skill unchanged" "$(printf '%s\n' "$out" | grep -c '^unchanged: skill ')" "$n_kit"
eq "--link: fleet doctor says linked" "$("$KIT/bin/fleet" doctor install --json | jq -r '[.items[] | select(.kind == "skill" and .verdict == "linked")] | length')" "$n_kit"

# ---- 5. fleet update moves what the links show, with no reinstall
printf '\nA v0.2.0 line.\n' >> "$src/skills/launching-a-goal-lane/SKILL.md"; echo 0.2.0 > "$src/VERSION"
g "$src" commit -q -am c2; g "$src" tag -a v0.2.0 -m v0.2.0; g "$src" push -q origin main v0.2.0
eq "before update: the link shows v0.1.0 text" "$(grep -c 'A v0.2.0 line.' "$CFG/skills/launching-a-goal-lane/SKILL.md")" 0
"$KIT/bin/fleet" update > "$tmp/upd.log" 2>&1; r=$?
eq "fleet update: exit 0" "$r" 0
eq "after update: the same link shows the v0.2.0 text" "$(grep -c 'A v0.2.0 line.' "$CFG/skills/launching-a-goal-lane/SKILL.md")" 1

# ---- 6. an existing copy becomes a link only after a backup outside the config dir
newhome h3
inst >/dev/null 2>&1
printf 'local edit\n' >> "$CFG/skills/running-the-decisions-desk/SKILL.md"
dout=$(inst --link --dry-run 2>&1)
has "--link --dry-run over a copy: would move it to a backup" "$dout" "would move: copied skill running-the-decisions-desk"
eq "--link --dry-run over a copy: still a dir" "$([ -L "$CFG/skills/running-the-decisions-desk" ] && echo link || echo dir)" dir
out=$(inst --link 2>&1)
eq "--link over a copy: now a link" "$([ -L "$CFG/skills/running-the-decisions-desk" ] && echo link || echo dir)" link
bk=$(ls -d "$FLEET_STATE"/install-backups/*/running-the-decisions-desk 2>/dev/null | head -1)
eq "--link over a copy: the old copy (with the local edit) is in the backup" "$(grep -c 'local edit' "$bk/SKILL.md" 2>/dev/null)" 1
case $bk in "$CFG"/*) fail "backup is outside the config dir ($bk)" ;; ?*) pass "backup is outside the config dir" ;; *) fail "no backup found" ;; esac
has "--link over a copy: says where the old copy went" "$out" "the old copy is at $bk"

# ---- 7. a symlink to someone else's tree is left alone, in copy mode and link mode
newhome h4
mkdir -p "$tmp/fork/running-the-decisions-desk" "$CFG/skills"; printf 'fork\n' > "$tmp/fork/running-the-decisions-desk/SKILL.md"
ln -s "$tmp/fork/running-the-decisions-desk" "$CFG/skills/running-the-decisions-desk"
out=$(inst 2>&1)
eq "copy mode: a foreign symlink is not copied through" "$(cat "$tmp/fork/running-the-decisions-desk/SKILL.md")" fork
has "copy mode: warns about the foreign symlink" "$out" "not this kit; leaving it alone"
out=$(inst --link 2>&1)
eq "link mode: the foreign symlink still points at the fork" "$(readlink "$CFG/skills/running-the-decisions-desk")" "$tmp/fork/running-the-decisions-desk"

# ---- 8. backup dir inside the same git repo: stop and say so, nothing replaced
newhome h5
g "$HOME" init -q  # HOME itself is the repo: the config dir and $HOME/state sit in it
inst --allow-git-dir >/dev/null 2>&1
export FLEET_STATE=$HOME/state
out=$(inst --allow-git-dir --link 2>&1); r=$?
eq "backup would land in the same repo: exit 1" "$r" 1
has "backup in the same repo: says so" "$out" "inside the same git repo"
eq "backup in the same repo: the copy is still a dir" "$([ -L "$CFG/skills/checking-a-peer-before-relaying" ] && echo link || echo dir)" dir

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
