#!/usr/bin/env bash
# test_state_guard_update.sh: an install, an update, its preview and a rollback on a folder that only the installed kit
# may use (lib/fleet_state_guard.py). The updater is this kit's own; origin, home, records and tmux folder are made up.
# One PASS/FAIL line per assertion; exit 1 on any FAIL. FLEET_TEST_ROOT=<an older kit tree> is the red half.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${FLEET_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-guard-update.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "${tmp:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf %s "$2" | tail -c 600))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3' in: $(printf %s "$2" | tail -c 600))" ;; *) pass "$1" ;; esac; }

for v in ${!FLEET_@} ${!XDG_@} ${!CLAUDE_@} ${!TMUX@}; do unset "$v"; done
unset CODEX_HOME KIRO_HOME OPENCODE_CONFIG OPENCODE_CONFIG_DIR
. "$HERE/no_host_roles.sh"
export HOME=$tmp/home; export FLEET_LOGIN_HOME=$HOME TMUX_TMPDIR=$tmp FLEET_TMUX_SOCKET=state-guard-update
export FLEET_SCHEDULE_SPAWN=0 FLEET_UI_PAGES=off FLEET_UPDATE_TIMEOUT=30 GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
S=$HOME/.local/state/fleet; mkdir -p "$HOME/.codex" "$HOME/.local/bin" "$S"
REFUSED='is not the installed one'
printf '{"made-up-lane": {"cli": "claude", "role": "worker"}}\n' > "$S/roster.json"
printf '{"version": "1.0.90"}\n' > "$S/started-on-1.json"

src=$tmp/src; mkdir -p "$src"
(cd "$ROOT" && tar --exclude .git --exclude __pycache__ -cf - .) | (cd "$src" && tar -xf -)
g() { git -C "$1" "${@:2}"; }
g "$src" init -q -b main; printf '1.0.90\n' > "$src/VERSION"; g "$src" add -A; g "$src" commit -q -m c1; g "$src" tag -a v1.0.90 -m v1.0.90
git init -q --bare -b main "$tmp/origin.git"; g "$src" remote add origin "$tmp/origin.git"; g "$src" push -q origin main v1.0.90
inst=$tmp/inst; git clone -q "$tmp/origin.git" "$inst"
printf '1.0.91\n' > "$src/VERSION"; g "$src" commit -q -am c2; g "$src" tag -a v1.0.91 -m v1.0.91; g "$src" push -q origin main v1.0.91
F=$HOME/.local/bin/fleet
works() { # LABEL: the installed kit reads the records and nothing was refused
  local out; out=$("$F" ls 2>&1); has "$1" "$out" made-up-lane; hasnt "$1: nothing refused" "$out" "$REFUSED"
}

out=$(bash "$inst/install/codex.sh" --no-desks 2>&1); eq "the first install: exit 0" "$?" 0
hasnt "the first install is not refused" "$out" "$REFUSED"
eq "the first install links the command" "$(readlink "$F")" "$inst/bin/fleet"
works "after the install"

# a git worktree of the installed kit: its commands and its installer are refused, and nothing changes
g "$inst" worktree add -q "$tmp/wt" -b work; before=$(ls -lR "$S" "$HOME/.local/bin")
out=$("$tmp/wt/bin/fleet" ls 2>&1); eq "a worktree's fleet ls: exit 3" "$?" 3
has "a worktree's fleet ls says why" "$out" "$REFUSED"
out=$(bash "$tmp/wt/install/codex.sh" --no-desks 2>&1); eq "a worktree's installer: exit 3" "$?" 3
eq "a worktree changed nothing" "$(ls -lR "$S" "$HOME/.local/bin")" "$before"

for step in --check --dry-run ""; do
  out=$("$F" update $step 2>&1); eq "update ${step:-for real}: exit 0" "$?" 0
  hasnt "update ${step:-for real} is not refused" "$out" "$REFUSED"
done
has "the update landed" "$out" "updated: v1.0.90 -> v1.0.91"
eq "the new version runs" "$("$F" version 2>&1)" v1.0.91
works "after the update"

# a finished update step with a backup: the rollback writes to it
python3 - "$inst" "$S" "$HOME/.config/fleet" <<'PY'
import hashlib, json, os, sys
sys.path.insert(0, sys.argv[1] + "/lib")
import fleet_update_migration as core
work = sys.argv[2] + "/migration-1.0"
os.mkdir(work, 0o700)
def put(name, doc):
    with os.fdopen(os.open(f"{work}/{name}", os.O_WRONLY | os.O_CREAT, 0o600), "wb") as file:
        file.write(doc)
backup = json.dumps({"schema": core.SCHEMA, "roots": {"state": sys.argv[2], "config": sys.argv[3]}, "previous": None,
                     "entries": list(core.UNIT_MODULES), "units": []}).encode()
put("backup.json", backup)
put("journal.json", json.dumps({"schema": core.SCHEMA, "backupSha256": hashlib.sha256(backup).hexdigest(),
                                "phase": "complete", "settled": 0, "units": {}}).encode())
PY
out=$(python3 "$inst/lib/fleet_update_migration.py" --from 1.0.90 --to 1.0.91 --install-root "$inst" --rollback 2>&1); rc=$?
hasnt "a rollback is not refused" "$out" "$REFUSED"
eq "a rollback: exit 0" "$rc" 0; has "a rollback wrote its journal" "$(cat "$S/migration-1.0/journal.json")" rolled-back
rm -rf "${S:?}/migration-1.0"
g "$inst" checkout -q v1.0.90
works "back on the old version"
g "$inst" checkout -q main

# a copied tree takes the command over, updates by a swap, and the tree it put aside still works
copy=$tmp/copies/kit; mkdir -p "$copy" "$tmp/api/releases" "$tmp/tarballs"
g "$src" archive v1.0.90 | tar -xf - -C "$copy"
g "$src" archive --format=tar.gz --prefix=kit-1.0.91/ -o "$tmp/tarballs/v1.0.91.tar.gz" v1.0.91
printf '{"tag_name": "v1.0.91"}\n' > "$tmp/api/releases/latest"
rm -f "$HOME"/.local/bin/*
out=$(bash "$copy/install/codex.sh" --no-desks 2>&1); eq "a copied tree installs: exit 0" "$?" 0
hasnt "a copied tree's installer is not refused" "$out" "$REFUSED"
works "the copied tree"
out=$("$inst/bin/fleet" ls 2>&1); eq "the checkout it replaced is a work copy now: exit 3" "$?" 3
out=$(FLEET_UPDATE_API="file://$tmp/api" FLEET_UPDATE_TARBALLS="file://$tmp/tarballs" "$F" update 2>&1); eq "a copied tree's update: exit 0" "$?" 0
hasnt "a copied tree's update is not refused" "$out" "$REFUSED"
eq "a copied tree's new version runs" "$("$F" version 2>&1)" v1.0.91
works "the copied tree after its update"
old=$(ls -d "$copy".prev-v* 2>/dev/null | head -1)
out=$("$old/bin/fleet" ls 2>&1); has "the tree an update put aside still works" "$out" made-up-lane

if [ "$fails" = 0 ]; then echo "PASS test_state_guard_update"; else echo "FAIL test_state_guard_update: $fails"; exit 1; fi
