#!/usr/bin/env bash
# test_update_keeps_names.sh: issue #540. A tmux server keeps its global environment for as long as it runs, so a
# FLEET_HUMAN (or FLEET_DECIDE, FLEET_ROUTE, FLEET_RULES_SCOPE) set there once reaches every pane started later. An
# update typed in such a pane used to take that stale value over the one saved in rules.env and write it back. Now
# `fleet update` keeps a saved value, and still fills a value rules.env does not have from the environment, as before;
# `FLEET_HUMAN=x fleet rules refresh` (or an installer) still renames.
# Each update runs from a pane of a private tmux server (its own -L socket) whose environment holds only scratch
# paths, so nothing reaches the real fleet state, config or tmux server. One PASS/FAIL line per assertion.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-keepnames.XXXXXX")
tmp=$(cd "$tmp" && pwd -P)
. "$(dirname "$0")/reap_run_procs.sh"
SOCK=keepnames-$$
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$tmp"; rm -rf "${tmp:?}"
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
env > "$tmp/$case.env"
for v in HOME FLEET_STATE FLEET_CONFIG_DIR FLEET_PREFIX; do
  eval "p=\${$v:-}"
  case $p in "$tmp"/*) ;; *) echo "UNSAFE $v=$p" > "$tmp/$case.out"; echo 99 > "$tmp/$case.rc"; exit 0 ;; esac
done
case ${TMUX:-} in *"$FLEET_TMUX_SOCKET"*) ;; *) echo "UNSAFE TMUX=${TMUX:-}" > "$tmp/$case.out"; echo 99 > "$tmp/$case.rc"; exit 0 ;; esac
"$@" > "$tmp/$case.out" 2>&1
echo $? > "$tmp/$case.rc"
EOF
chmod +x "$runner"

# start the private server from an empty environment: its global env (and so every pane's) is only what we name here
h=$tmp/home; mkdir -p "$h/.config/fleet" "$h/state" "$h/.local/bin"
env -i HOME="$h" PATH="$PATH" TERM=xterm-256color LANG="${LANG:-en_US.UTF-8}" TMPDIR="$tmp" \
  FLEET_STATE="$h/state" FLEET_CONFIG_DIR="$h/.config/fleet" FLEET_PREFIX="$h/.local" FLEET_NO_DESKS=1 \
  FLEET_TMUX_SOCKET="$SOCK" FLEET_TMUX_SESSION=keepsess FLEET_ROLES_FILE="$FLEET_ROLES_FILE" FLEET_CDP_INSTALL=0 \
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

# ---- case 5 (control): an explicit rename through fleet rules refresh still wins, also in a stale pane
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_DECIDE=DESKX" "FLEET_ROUTE=ROUTEX" "FLEET_RULES_SCOPE=lanes"
genv FLEET_HUMAN 'Stale Zed'
if in_pane rename env FLEET_HUMAN='New Name' bash "$ROOT/install/rules.sh" refresh; then
  eq "rename: fleet rules refresh exits 0" "$(cat "$tmp/rename.rc")" 0
  eq "rename: FLEET_HUMAN=x fleet rules refresh replaces the saved name" "$(saved "$env_file" FLEET_HUMAN)" "New Name"
fi
genv FLEET_HUMAN ""

# ---- case 6: the scope: a stale FLEET_RULES_SCOPE=global in the tmux env does not move a lanes fleet to global
reset_cfg "FLEET_HUMAN='Configured Name'" "FLEET_RULES_SCOPE=lanes"
genv FLEET_RULES_SCOPE global
if update scope; then
  eq "scope: rules.env keeps FLEET_RULES_SCOPE=lanes" "$(saved "$env_file" FLEET_RULES_SCOPE)" lanes
fi
genv FLEET_RULES_SCOPE ""

[ "$fails" = 0 ] || { echo "FAILED: $fails"; exit 1; }
echo "ALL PASS"
