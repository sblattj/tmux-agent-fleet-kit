#!/usr/bin/env bash
# test_update_keeps_names.sh: issue #540. A tmux server keeps its global environment for as long as it runs, so a
# FLEET_HUMAN (or FLEET_DECIDE, FLEET_ROUTE, FLEET_RULES_SCOPE) set there once reaches every pane started later. An
# update typed in such a pane used to take that stale value over the one saved in rules.env and write it back. Now
# `fleet update` keeps a saved value, and still fills a value rules.env does not have from the environment, as before;
# `fleet rules refresh --human x` (or an installer's --human) renames, and a stale FLEET_HUMAN in the pane does not
# (installers and refresh keep saved names too; test_installs_saved_names.sh). An older updater moving to this release
# gets the same, the saved scope included, through install/rules.sh refresh (an rc.2-style and a pre-0.74 stub updater,
# with a control that is no updater, where an explicit FLEET_RULES_SCOPE still wins).
# Each update runs from a pane of a private tmux server (its own -L socket) whose environment holds only scratch
# paths, so nothing reaches the real fleet state, config or tmux server. One PASS/FAIL line per assertion.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"  # issue #255
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-keepnames.XXXXXX")
own_sock=; [ -n "${TMUX_TMPDIR:-}" ] || { own_sock=$(mktemp -d /tmp/fkn.XXXXXX); export TMUX_TMPDIR=$own_sock; }
tmp=$(cd "$tmp" && pwd -P)
. "$(dirname "$0")/reap_run_procs.sh"
SOCK=keepnames-$$
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$tmp"; rm -rf "${tmp:?}"; [ -z "$own_sock" ] || rm -rf "${own_sock:?}"
  exit "$rc"
}
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
command -v tmux >/dev/null 2>&1 || { echo "FAIL tmux is required for this test"; exit 1; }

# the value of KEY in a rules.env, as the kit reads it (data, never run)
saved() { python3 -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_rules_env as r
_, _, v, _ = r.parse(sys.argv[2]); print(v.get(sys.argv[3], "<none>"))' "$ROOT/lib" "$1" "$2"; }

# The runner a pane executes: refuse unless every path it could write is under $tmp, then run the command.
runner=$tmp/runner.sh
cat > "$runner" <<'EOF'
#!/usr/bin/env bash
# runner.sh TMP CASE CMD...: the pane's side. Writes CASE.env (what the pane got), CASE.out and CASE.rc.
tmp=$1 case=$2; shift 2
env | grep "^FLEET_" > "$tmp/$case.env"  # never the whole environment (#1209)
for v in HOME FLEET_STATE FLEET_CONFIG_DIR FLEET_PREFIX; do
  eval "p=\${$v:-}"
  case $p in "$tmp"/*) ;; *) echo "UNSAFE $v=$p" > "$tmp/$case.out"; echo 99 > "$tmp/$case.rc"; exit 0 ;; esac
done
case ${TMUX:-} in *"$FLEET_TMUX_SOCKET"*) ;; *) echo "UNSAFE TMUX=${TMUX:-}" > "$tmp/$case.out"; echo 99 > "$tmp/$case.rc"; exit 0 ;; esac
"$@" > "$tmp/$case.out" 2>&1
echo $? > "$tmp/$case.rc"
EOF
chmod +x "$runner"

# start the private server from an empty environment: its global env (and so every pane's) is only what we name here.
# TMUX_TMPDIR rides along (#673: run_all gives each file a private one), so this tmux -L and every later one share a dir
# Run on its own it makes one (above): `fleet update` would look for the fleet's server in the user's own socket folder.
h=$tmp/home; mkdir -p "$h/.config/fleet" "$h/state" "$h/.local/bin"
env -i HOME="$h" PATH="$PATH" TERM=xterm-256color LANG="${LANG:-en_US.UTF-8}" TMPDIR="$tmp" \
  ${TMUX_TMPDIR:+TMUX_TMPDIR="$TMUX_TMPDIR"} \
  FLEET_STATE="$h/state" FLEET_CONFIG_DIR="$h/.config/fleet" FLEET_PREFIX="$h/.local" FLEET_NO_DESKS=1 \
  FLEET_TMUX_SOCKET="$SOCK" FLEET_TMUX_SESSION=keepsess FLEET_ROLES_FILE="$FLEET_ROLES_FILE" FLEET_CDP_INSTALL=0 FLEET_UI_PAGES=off \
  tmux -L "$SOCK" -f /dev/null new-session -d -s keepsess -x 120 -y 30 || { echo "FAIL could not start tmux -L $SOCK"; exit 1; }

# in_pane CASE CMD...: run CMD in a new window of the private server, wait (bounded) for it to finish
in_pane() {
  local case=$1 i=0; shift
  rm -f "$tmp/$case.rc"
  tmux -L "$SOCK" new-window -d -t keepsess "$(printf '%q ' "$runner" "$tmp" "$case" "$@")"
  while [ ! -s "$tmp/$case.rc" ] && [ $i -lt 600 ]; do sleep 0.1; i=$((i + 1)); done
  [ -s "$tmp/$case.rc" ] || { fail "$case: the pane did not finish in 60 s"; return 1; }
  if [ "$(cat "$tmp/$case.rc")" = 99 ]; then fail "$case: $(cat "$tmp/$case.out")"; return 1; fi
  return 0
}
genv() { if [ -n "$2" ]; then tmux -L "$SOCK" set-environment -g "$1" "$2"; else tmux -L "$SOCK" set-environment -gu "$1"; fi; }

cfg=$h/.config/fleet env_file=$cfg/rules.env md=$cfg/AGENTS.fleet.md
reset_cfg() {  # an installed rules layer in lanes scope (no home config is touched), with the saved names given
  printf '%s\n' "$@" > "$env_file"
  printf 'old render\n' > "$md"
}
update() { in_pane "$1" bash "$ROOT/bin/fleet-update" --refresh; }

# ---- case 1 (issue #540): saved names, stale ones in the tmux global env: the update keeps the saved ones
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_DECIDE=DESKX" "FLEET_ROUTE=ROUTEX" "FLEET_RULES_SCOPE=lanes"
genv FLEET_HUMAN 'Stale Zed'; genv FLEET_DECIDE OLDDESK; genv FLEET_ROUTE OLDROUTE
if update stale; then
  eq "stale: the pane really got the stale FLEET_HUMAN from the tmux global env" \
    "$(sed -n 's/^FLEET_HUMAN=//p' "$tmp/stale.env")" 'Stale Zed'
  eq "stale: fleet update --refresh exits 0" "$(cat "$tmp/stale.rc")" 0
  eq "stale: rules.env keeps FLEET_HUMAN" "$(saved "$env_file" FLEET_HUMAN)" "Configured Name"
  eq "stale: rules.env keeps FLEET_DECIDE" "$(saved "$env_file" FLEET_DECIDE)" DESKX
  eq "stale: rules.env keeps FLEET_ROUTE" "$(saved "$env_file" FLEET_ROUTE)" ROUTEX
  eq "stale: the rendered rules name the saved human" "$(grep -c 'Configured Name' "$md")" "$(grep -c '{{HUMAN}}' "$ROOT/rules/AGENTS.fleet.md")"
  eq "stale: the rendered rules never name the stale one" "$(grep -c 'Stale Zed' "$md")" 0
fi

# ---- case 2 (control, the second design point): the same saved names, nothing in the tmux global env
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_DECIDE=DESKX" "FLEET_ROUTE=ROUTEX" "FLEET_RULES_SCOPE=lanes"
genv FLEET_HUMAN ""; genv FLEET_DECIDE ""; genv FLEET_ROUTE ""
if update clean; then
  eq "clean: the pane got no FLEET_HUMAN" "$(grep -c '^FLEET_HUMAN=' "$tmp/clean.env")" 0
  eq "clean: rules.env keeps FLEET_HUMAN" "$(saved "$env_file" FLEET_HUMAN)" "Configured Name"
fi

# ---- case 3 (control): rules.env has no FLEET_HUMAN; the env still fills it, as before
reset_cfg "FLEET_DECIDE=DESKX" "FLEET_ROUTE=ROUTEX" "FLEET_RULES_SCOPE=lanes"
genv FLEET_HUMAN 'Env Name'
if update fill; then
  eq "fill: fleet update --refresh exits 0" "$(cat "$tmp/fill.rc")" 0
  eq "fill: a missing FLEET_HUMAN is filled from the environment" "$(saved "$env_file" FLEET_HUMAN)" "Env Name"
  eq "fill: FLEET_DECIDE kept" "$(saved "$env_file" FLEET_DECIDE)" DESKX
fi
genv FLEET_HUMAN ""

# ---- case 4 (control): neither has it: the default, as before
reset_cfg "FLEET_RULES_SCOPE=lanes"
if update default; then
  eq "default: a FLEET_HUMAN neither has is the default" "$(saved "$env_file" FLEET_HUMAN)" "the human"
fi

# ---- case 5 (control): an explicit rename through fleet rules refresh --human wins, also in a stale pane
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_DECIDE=DESKX" "FLEET_ROUTE=ROUTEX" "FLEET_RULES_SCOPE=lanes"
genv FLEET_HUMAN 'Stale Zed'
if in_pane rename bash "$ROOT/bin/fleet" rules refresh --human 'New Name'; then
  eq "rename: fleet rules refresh exits 0" "$(cat "$tmp/rename.rc")" 0
  eq "rename: fleet rules refresh --human x replaces the saved name" "$(saved "$env_file" FLEET_HUMAN)" "New Name"
fi
# and the stale name alone, in front of a plain refresh, renames nothing (issue #540)
if in_pane plainref bash "$ROOT/bin/fleet" rules refresh; then
  eq "plainref: a refresh in a stale pane keeps the saved name" "$(saved "$env_file" FLEET_HUMAN)" "New Name"
fi
genv FLEET_HUMAN ""

# ---- case 6: the scope: a stale FLEET_RULES_SCOPE=global in the tmux env does not move a lanes fleet to global
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_RULES_SCOPE=lanes"
genv FLEET_RULES_SCOPE global
if update scope; then
  eq "scope: rules.env keeps FLEET_RULES_SCOPE=lanes" "$(saved "$env_file" FLEET_RULES_SCOPE)" lanes
fi
genv FLEET_RULES_SCOPE ""

# ---- older updaters moving to this release run its install/rules.sh refresh without FLEET_RULES_KEEP_SAVED.
# A scratch copy of the kit (the code an older updater has just moved into place) with bin/fleet-update replaced by a
# stub that calls the new rules.sh the way that release did.
kit=$tmp/kit; mkdir -p "$kit"
for d in bin lib install rules roles skills bootstrap.sh VERSION; do cp -R "$ROOT/$d" "$kit/"; done
stub() {  # stub FILE [ENV=VALUE...]: an updater that refreshes the rules of the tree it lives in, as old ones did
  local f=$1; shift
  printf '#!/usr/bin/env bash\nROOT=$(cd "$(dirname "$0")/.." && pwd -P)\n%s bash "$ROOT/install/rules.sh" refresh\n' "$*" > "$f"
}
# v0.74 to v1.0.0-rc.2: FLEET_UPDATE_MIGRATION_HANDLED=1 bash "$ROOT/install/rules.sh" refresh (bin/fleet-update refresh_rules)
stub "$kit/bin/fleet-update" FLEET_UPDATE_MIGRATION_HANDLED=1
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_DECIDE=DESKX" "FLEET_RULES_SCOPE=lanes"
genv FLEET_HUMAN 'Stale Zed'
if in_pane rc2 bash "$kit/bin/fleet-update"; then
  eq "rc2: an rc.2-style updater's refresh exits 0" "$(cat "$tmp/rc2.rc")" 0
  eq "rc2: rules.env keeps FLEET_HUMAN" "$(saved "$env_file" FLEET_HUMAN)" "Configured Name"
fi
# before v0.74: bash "$ROOT/install/rules.sh" refresh, nothing else; rules.sh knows it by its parent, bin/fleet-update.
# Under that parent rules.sh runs the real 1.0 migration first (refresh_migration --from legacy), which can start desks:
# the migration here is a stub that records the environment it got, which must not carry the flag (a desk started with
# it would keep a saved scope over a later FLEET_RULES_SCOPE=x fleet rules refresh).
stub "$kit/bin/fleet-update"
printf 'import os, sys\nwith open(os.environ["KEEPNAMES_MIGRATION_ENV"], "w") as f:\n    f.write("\\n".join("%%s=%%s" %% kv for kv in os.environ.items() if kv[0].startswith("FLEET_")) + "\\n" + " ".join(sys.argv[1:]) + "\\n")\n' \
  > "$kit/lib/fleet_update_migration.py"
tmux -L "$SOCK" set-environment -g KEEPNAMES_MIGRATION_ENV "$tmp/old.migration.env"
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_RULES_SCOPE=lanes"
genv FLEET_RULES_SCOPE global
if in_pane old bash "$kit/bin/fleet-update"; then
  eq "old: a pre-0.74 updater's refresh exits 0" "$(cat "$tmp/old.rc")" 0
  eq "old: rules.env keeps FLEET_HUMAN" "$(saved "$env_file" FLEET_HUMAN)" "Configured Name"
  eq "old: rules.env keeps FLEET_RULES_SCOPE" "$(saved "$env_file" FLEET_RULES_SCOPE)" lanes
  eq "old: rules.sh ran the legacy migration" "$(grep -c -- '--from legacy' "$tmp/old.migration.env" 2>/dev/null)" 1
  eq "old: the migration's environment has no FLEET_RULES_KEEP_SAVED" "$(grep -c '^FLEET_RULES_KEEP_SAVED=' "$tmp/old.migration.env" 2>/dev/null)" 0
fi
tmux -L "$SOCK" set-environment -gu KEEPNAMES_MIGRATION_ENV
# control: the same stub under another name is no updater, so an explicit scope wins as for any refresh; a saved
# name wins there too (issue #540: no refresh takes a name from the environment over rules.env)
cp "$kit/bin/fleet-update" "$kit/bin/not-an-updater"
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_RULES_SCOPE=lanes"
if in_pane notupd bash "$kit/bin/not-an-updater"; then
  eq "notupd: the refresh exits 0" "$(cat "$tmp/notupd.rc")" 0
  eq "notupd: a refresh that no updater runs takes the environment's scope" "$(saved "$env_file" FLEET_RULES_SCOPE)" global
  eq "notupd: and keeps the saved name" "$(saved "$env_file" FLEET_HUMAN)" "Configured Name"
fi
genv FLEET_HUMAN ""
genv FLEET_RULES_SCOPE ""

# ---- the flag never leaks: the refresh's own environment carries it, the pane's does not
eq "leak: the pane that ran the updates has no FLEET_RULES_KEEP_SAVED" "$(grep -c '^FLEET_RULES_KEEP_SAVED=' "$tmp/stale.env")" 0
eq "leak: the tmux global env has no FLEET_RULES_KEEP_SAVED" "$(tmux -L "$SOCK" show-environment -g FLEET_RULES_KEEP_SAVED 2>/dev/null | grep -c '^FLEET_RULES_KEEP_SAVED=')" 0

[ "$fails" = 0 ] || { echo "FAILED: $fails"; exit 1; }
echo "ALL PASS"
