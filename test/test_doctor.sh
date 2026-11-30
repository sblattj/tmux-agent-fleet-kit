#!/usr/bin/env bash
# test_doctor.sh: `fleet doctor install` (issue #83) against a scratch kit with two release tags and a scratch HOME
# installed by the real install/claude.sh. One PASS/FAIL line per assertion; exits 1 on any FAIL. Never touches the
# real HOME. Also checks the one-desk.sh entry point (`fleet decisions desk`, `desk-path`).
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-doctor.XXXXXX" | sed 's#//#/#g')
tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }
command -v git >/dev/null 2>&1 || { echo "FAIL git is required for this test"; exit 1; }

# ---- a scratch kit: this tree (tracked files plus the working changes) as v0.1.0, then a skill edit as v0.2.0
KIT=$tmp/kit; mkdir -p "$KIT"
(cd "$SRC" && tar -cf - --exclude .git --exclude __pycache__ --exclude '*.pyc' .) | (cd "$KIT" && tar -xf -)
g() { git -C "$KIT" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false -c tag.gpgsign=false "$@" >/dev/null 2>&1; }
echo 0.1.0 > "$KIT/VERSION"
g init -q; g add -A; g commit -q -m v0.1.0; g tag -a v0.1.0 -m v0.1.0
printf '\nA line added in v0.2.0.\n' >> "$KIT/skills/launching-a-goal-lane/SKILL.md"
echo 0.2.0 > "$KIT/VERSION"
g add -A; g commit -q -m v0.2.0; g tag -a v0.2.0 -m v0.2.0
eq "scratch kit has two release tags" "$(git -C "$KIT" tag | tr '\n' ' ')" "v0.1.0 v0.2.0 "

# ---- a scratch HOME installed by the real installer (stub claude on PATH)
H=$tmp/home; mkdir -p "$H/.claude"
stubs=$tmp/stubs; mkdir -p "$stubs"
printf '#!/usr/bin/env bash\nexit 0\n' > "$stubs/claude"; chmod +x "$stubs/claude"
export HOME=$H PATH="$stubs:$PATH" FLEET_STATE=$tmp/state XDG_CONFIG_HOME=$H/.config FLEET_PREFIX=$H/.local
unset FLEET_CONFIG_DIR FLEET_DESK_GOAL FLEET_AGY_HOME FLEET_HUMAN FLEET_DECIDE FLEET_ROUTE XDG_STATE_HOME
mkdir -p "$FLEET_STATE"
bash "$KIT/install/claude.sh" --prefix "$H/.local" --no-desks > "$tmp/install.log" 2>&1 \
  && pass "install/claude.sh ran in the scratch HOME" || { fail "install/claude.sh ran (see below)"; cat "$tmp/install.log"; }

doc() { "$KIT/bin/fleet" doctor install --json > "$tmp/doc.json" 2> "$tmp/doc.err"; echo $? > "$tmp/doc.rc"; }
v() { jq -r --arg k "$1" --arg n "$2" '[.items[] | select(.kind == $k and .name == $n) | .verdict] | join(",")' "$tmp/doc.json"; }
rc() { cat "$tmp/doc.rc"; }

# ---- a fresh install is clean, except the desk goal file the installer does not make
doc
eq "fresh install: skills copied" "$(v skill 'claude skill running-the-decisions-desk')" copied
eq "fresh install: rules copied (doctor re-render == fc_render_rules)" "$(v rules AGENTS.fleet.md)" copied
eq "fresh install: CLAUDE.md import ok" "$(v import 'CLAUDE.md fleet rules import')" ok
eq "fresh install: bin fleet linked" "$(v bin fleet)" linked
eq "fresh install: bin tafk linked" "$(v bin tafk)" linked
eq "fresh install: desk goal file missing" "$(v desk-goal 'desk goal file')" missing
eq "fresh install: exit 1 on the missing goal file" "$(rc)" 1
"$KIT/bin/fleet-goal" new "$FLEET_STATE/desk.goal.json" --goal "Run the decisions desk" --report-to ROUTE >/dev/null 2>&1
doc
eq "with the goal file (the fix it printed): goal ok" "$(v desk-goal 'desk goal file')" ok
eq "fresh install plus goal file: exit 0 (clean)" "$(rc)" 0
eq "clean: findings 0" "$(jq -r .findings "$tmp/doc.json")" 0

# ---- issue #83's own case: a desk.sh that drifted from the kit, and a forked desk skill with its own desk.sh
S=$H/.claude/skills
rm -rf "$S/checking-a-peer-before-relaying"; ln -s "$KIT/skills/checking-a-peer-before-relaying" "$S/checking-a-peer-before-relaying"
rm -rf "$S/launching-a-goal-lane"; mkdir -p "$S/launching-a-goal-lane"
git -C "$KIT" archive v0.1.0 skills/launching-a-goal-lane | tar -xf - -C "$tmp" && cp -R "$tmp/skills/launching-a-goal-lane/." "$S/launching-a-goal-lane/"
printf '# a local edit\n' >> "$S/running-the-decisions-desk/desk.sh"
rm -rf "$S/retiring-the-fleet-into-handoffs"
mkdir -p "$S/running-the-decisions-desk-fork"; printf '#!/bin/sh\necho fork\n' > "$S/running-the-decisions-desk-fork/desk.sh"
printf 'extra\n' >> "$H/.config/fleet/AGENTS.fleet.md"
before=$(cd "$H" && find . -print0 | sort -z | xargs -0 shasum 2>/dev/null | shasum)
before_ls=$(cd "$H" && find . | sort | shasum)
doc
after=$(cd "$H" && find . -print0 | sort -z | xargs -0 shasum 2>/dev/null | shasum)
after_ls=$(cd "$H" && find . | sort | shasum)
eq "linked skill" "$(v skill 'claude skill checking-a-peer-before-relaying')" linked
eq "copy identical to this kit" "$(v skill 'claude skill refuting-claims-before-opening-a-call')" copied
eq "copy of the v0.1.0 skill: stale" "$(v skill 'claude skill launching-a-goal-lane')" stale
eq "stale names the release" "$(jq -r '.items[] | select(.name == "claude skill launching-a-goal-lane") | .detail' "$tmp/doc.json")" "identical to the v0.1.0 release"
eq "drifted desk.sh: the desk skill is edited" "$(v skill 'claude skill running-the-decisions-desk')" edited
eq "removed skill: missing" "$(v skill 'claude skill retiring-the-fleet-into-handoffs')" missing
eq "forked desk skill: foreign desk.sh" "$(v desk.sh 'claude skill running-the-decisions-desk-fork')" foreign
eq "edited rules: edited" "$(v rules AGENTS.fleet.md)" edited
eq "findings: exit 1" "$(rc)" 1
eq "findings count (edited, stale, missing, foreign desk.sh, rules)" "$(jq -r .findings "$tmp/doc.json")" 5
eq "every finding names a fix" "$(jq -r '[.items[] | select(.finding and (.fix == null or .fix == ""))] | length' "$tmp/doc.json")" 0
eq "read-only: HOME file contents unchanged" "$after" "$before"
eq "read-only: HOME file list unchanged" "$after_ls" "$before_ls"
"$KIT/bin/fleet" doctor install > "$tmp/doc.txt" 2>&1
if grep -q '^foreign  desk.sh' "$tmp/doc.txt" && grep -q 'doctor install: 5 finding(s)' "$tmp/doc.txt"; then
  pass "text output names the foreign desk.sh and the count"; else fail "text output (got: $(tail -1 "$tmp/doc.txt"))"; fi

# ---- rules rendered by an older release: stale by header
sed -i.bak '1s/v0\.2\.0,/v0.1.0,/' "$H/.config/fleet/AGENTS.fleet.md"; rm -f "$H/.config/fleet/AGENTS.fleet.md.bak"
doc
eq "rules with an older header: stale" "$(v rules AGENTS.fleet.md)" stale

# ---- a copied kit (no .git): no release history, so an older copy reads as edited, with a note
NOGIT=$tmp/nogit; mkdir -p "$NOGIT"; (cd "$KIT" && tar -cf - --exclude .git .) | (cd "$NOGIT" && tar -xf -)
"$NOGIT/bin/fleet" doctor install --json > "$tmp/doc.json" 2>/dev/null
eq "no .git: the v0.1.0 copy is edited" "$(v skill 'claude skill launching-a-goal-lane')" edited
case $(jq -r '.items[] | select(.name == "claude skill launching-a-goal-lane") | .detail' "$tmp/doc.json") in
  *"no release history"*) pass "no .git: the detail says there is no release history" ;;
  *) fail "no .git: detail lacks the no-history note" ;;
esac

# ---- usage
"$KIT/bin/fleet" doctor bogus > "$tmp/u.txt" 2>&1; r=$?
if [ "$r" = 2 ] && grep -q '^usage: fleet doctor install' "$tmp/u.txt"; then pass "unknown doctor target: usage, exit 2"; else fail "unknown doctor target (rc $r: $(head -1 "$tmp/u.txt"))"; fi
"$KIT/bin/fleet" doctor install --nope > "$tmp/u.txt" 2>&1; r=$?
if [ "$r" = 2 ] && grep -q 'unknown argument --nope' "$tmp/u.txt"; then pass "unknown flag: exit 2"; else fail "unknown flag (rc $r: $(head -1 "$tmp/u.txt"))"; fi

# ---- one desk.sh: the desk and the DECISIONS page run the same file on the same goal file
dp=$("$KIT/bin/fleet" decisions desk-path)
page=$(cd "$KIT/lib" && python3 -c 'import fleet_decisions as d; print(d.DESK_SH)')
eq "fleet decisions desk-path == the page's DESK_SH" "$dp" "$page"
eq "that desk.sh is the kit's own" "$dp" "$KIT/skills/running-the-decisions-desk/desk.sh"
"$KIT/bin/fleet" decisions desk open >/dev/null 2>&1; r=$?
eq "fleet decisions desk open runs on \$FLEET_STATE/desk.goal.json" "$r" 0
FLEET_DESK_GOAL=$tmp/elsewhere.json "$KIT/bin/fleet" decisions desk open >/dev/null 2>&1; r=$?
if [ "$r" != 0 ]; then pass "fleet decisions desk follows the page's goal_path() (FLEET_DESK_GOAL to a missing file fails, rc $r)"
else fail "fleet decisions desk ignored FLEET_DESK_GOAL"; fi
for f in skills/running-the-decisions-desk/SKILL.md roles/decide.md roles/decide.codex.toml bin/fleet bin/fleet-desks; do
  if grep -q 'fleet decisions desk' "$KIT/$f"; then pass "$f points at fleet decisions desk"; else fail "$f points at fleet decisions desk"; fi
done
if grep -q 'skills/running-the-decisions-desk/desk.sh` after install' "$KIT/skills/running-the-decisions-desk/SKILL.md"; then
  fail "SKILL.md still names the installed desk.sh copy"; else pass "SKILL.md no longer names the installed desk.sh copy"; fi
if jq -r '.permissions.deny[]' "$KIT/roles/decide.claude.json" | grep -qE 'fleet decisions|fleet:\*|^Bash$'; then
  fail "decide role denies fleet decisions"; else pass "decide role does not deny fleet decisions desk"; fi

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
