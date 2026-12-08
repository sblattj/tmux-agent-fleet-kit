#!/usr/bin/env bash
# Tests for issue #172: fleet desks restart checks ROLE-CURRENT on every CLI, not only claude. For codex, kiro, agy and
# opencode a restarted desk runs on the role text its CLI's role install holds, so the check reads that install (written
# here by the real install/common.sh functions, lanes rules scope so the rules follow the role text) and compares it
# with the kit's roles/<role>.md: current is ok, an install from an older kit is FAIL, no install is FAIL (the relaunch
# went on without its role). On v0.45.0 all three said `ROLE-CURRENT skip` and the restart reported done.
# Private tmux server, temp FLEET_STATE, CLI homes and config dir, stub CLIs. Never touches the live fleet.
# DESKS_RESTART_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "$HERE/.." && pwd -P)
FLEET=${DESKS_RESTART_TEST_FLEET:-$KIT/bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/drctest.XXXXXX")
export FLEET_TMUX_SOCKET=drctest-$$
export FLEET_TMUX_SESSION=drcs
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0  # every stop here ends the stub CLI as a leftover pid after the grace: skip the idle grace (#290)
export FLEET_BG_SESSION=drcbg
export XDG_CONFIG_HOME=$T/config XDG_DATA_HOME=$T/data FLEET_CONFIG_DIR=$T/config/fleet
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_RULES_SCOPE=lanes FC_RUN_ID=drctest-$$
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_ROLES_DIR FLEET_ROLES_FILE
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$XDG_CONFIG_HOME/opencode" "$CODEX_HOME" \
  "$KIRO_HOME/agents" "$FLEET_AGY_HOME/config/agents"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
# keep the private server up: with INBOX as its only pane, the stop would end it and pane ids would start over
tm new-session -d -s keep "sleep 100000"
tm set-option -g default-size 180x50  # room for the opencode stub's 80x24 screen

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# one stub for every CLI: an idle desk. Like a REPL it takes each submitted line (the wake a restart's outcome line
# types into kiro and agy panes) and shows an empty prompt again, so the next restart's idle check (#179) sees one.
# `codex queue` (the wake a restart's outcome line sends a codex desk, lib/fleet_mesh.py wake) exits 0 at once: as a
# REPL it never returned, and each codex restart sat out fleet_mesh's 15 s _run timeout (#290).
for c in codex kiro-cli agy opencode; do
  printf '#!/usr/bin/env bash\n[ "${1:-}" != queue ] || exit 0\nprintf "> "\nwhile IFS= read -r _; do clear; printf "> "; done\nwhile :; do sleep 1; done\n' > "$T/bin/$c"
  chmod +x "$T/bin/$c"
done
# opencode's idle check (#477) reads its server and its own input box, so its stub draws and serves the real thing
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexec python3 %q "$@"\n' "$FLEET_STATE" "$HERE/stubs/opencode-desk" > "$T/bin/opencode"
export FLEET_CODEX_BIN=$T/bin/codex FLEET_KIRO_BIN=$T/bin/kiro-cli FLEET_AGY_BIN=$T/bin/agy FLEET_OPENCODE_BIN=$T/bin/opencode
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }

# an older kit's roles: inbox's role text differs (in roles/inbox.md and the codex profile that carries it inline)
OLD=$T/oldroles; cp -R "$KIT/roles" "$OLD"
for f in "$OLD/inbox.md" "$OLD/inbox.codex.toml"; do
  sed 's/^# Role: inbox$/# Role: inbox (an older kit)/' "$f" > "$f.new" && mv "$f.new" "$f"
done
t "control: the older roles really differ from the kit's" bash -c '! cmp -s "$1/inbox.md" "$2/roles/inbox.md" && ! cmp -s "$1/inbox.codex.toml" "$2/roles/inbox.codex.toml"' _ "$OLD" "$KIT"

install_roles() { # cli rolesdir|none: the real installer function, or no install at all
  rm -rf "${CODEX_HOME:?}"/* "${KIRO_HOME:?}"/agents/* "${FLEET_AGY_HOME:?}"/config/agents/* "$XDG_CONFIG_HOME/opencode/opencode.json" "${FLEET_CONFIG_DIR:?}"
  mkdir -p "$KIRO_HOME/agents" "$FLEET_AGY_HOME/config/agents"
  [ "$2" != none ] || return 0
  ( export FLEET_ROLES_DIR=$2
    . "$KIT/install/common.sh"
    case $1 in
      codex) fc_install_codex_roles ;;
      kiro) fc_install_kiro_roles "$KIRO_HOME/agents" ;;
      agy) fc_install_agy_roles "$FLEET_AGY_HOME/config/agents" ;;
      opencode) fc_install_opencode_roles "$XDG_CONFIG_HOME/opencode/opencode.json" ;;
    esac ) >/dev/null
}
sid_for() { case $1 in kiro) echo sess_11111111-2222-3333-4444-555555555555 ;; *) echo 11111111-2222-3333-4444-555555555555 ;; esac; }

for cli in codex kiro agy opencode; do
  install_roles "$cli" "$KIT/roles"
  out=$("$FLEET" desks up --no-proof --dir "$W" --cli "$cli" --only inbox 2>&1); rc=$?
  t "$cli: setup: INBOX is up on $cli" test "$rc:$(pane INBOX | cut -c1)" = "0:%" || printf '    %s\n' "$out"
  tmp=$(mktemp); jq --arg s "$(sid_for "$cli")" '.INBOX.session_id = $s' "$R" > "$tmp" && mv "$tmp" "$R"

  # (1) a current role install: ROLE-CURRENT ok, done
  p0=$(pane INBOX)
  out=$("$FLEET" desks restart INBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
  t "$cli: current install: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out" | tail -5
  t "$cli: current install: INBOX came back on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane INBOX)" "$p0"
  t "$cli: current install: ROLE-CURRENT ok, on $cli" has "$out" "ROLE-CURRENT ok INBOX role inbox on $cli"
  t "$cli: current install: no skip" bash -c '! printf "%s" "$1" | grep -q "ROLE-CURRENT skip"' _ "$out"
  t "$cli: current install: ROUTE's inbox says done" grep -q "desk restart of INBOX done.*ROLE-CURRENT ok" "$FLEET_STATE/inbox/ROUTE.jsonl"

  # (2) the role install is from an older kit: ROLE-CURRENT FAIL, named, with the reinstall hint
  install_roles "$cli" "$OLD"
  out=$("$FLEET" desks restart INBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
  t "$cli: stale install: the restart exits 1" test $rc -eq 1 || printf '    %s\n' "$out" | tail -5
  t "$cli: stale install: ROLE-CURRENT FAIL, the installed text is not the kit's" bash -c 'printf "%s" "$1" | grep -qE "ROLE-CURRENT FAIL .*(does not start with the current|frontmatter)"' _ "$out"
  t "$cli: stale install: it says to run install/$cli.sh" has "$out" "run install/$cli.sh"
  t "$cli: stale install: ROUTE's inbox has the ROLE-CURRENT FAIL line" grep -q "desk restart of INBOX: back on pane.*ROLE-CURRENT FAIL" "$FLEET_STATE/inbox/ROUTE.jsonl"

  # (3) no role install: the relaunch went on without its role, FAIL
  install_roles "$cli" none
  out=$("$FLEET" desks restart INBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
  t "$cli: no install: the restart exits 1" test $rc -eq 1 || printf '    %s\n' "$out" | tail -5
  t "$cli: no install: ROLE-CURRENT FAIL, the relaunch has no role" has "$out" "launches $cli without its role"

  "$FLEET" stop INBOX >/dev/null 2>&1; : > "$FLEET_STATE/inbox/ROUTE.jsonl"
done

# every role, every CLI, both rules scopes, through the real installers: the text fleet_role_text reads starts with the
# kit's roles/<role>.md (a false FAIL here would fail every restart of that desk on that CLI). codex once more with
# tomllib hidden, the fallback python < 3.11 takes.
for scope in global lanes; do
  for cli in codex kiro agy opencode; do
    FLEET_RULES_SCOPE=$scope install_roles "$cli" "$KIT/roles"
    bad=
    for rf in "$KIT"/roles/*.agy.md; do
      r=$(basename "$rf" .agy.md); [ -f "$KIT/roles/$r.md" ] || continue
      for py in plain notoml; do
        [ "$py" = plain ] || [ "$cli" = codex ] || continue
        if [ "$py" = plain ]; then got=$(python3 "$KIT/lib/fleet_role_text.py" "$cli" "$r" 2>&1)
        else got=$(python3 -c 'import sys, runpy; sys.modules["tomllib"] = None; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")' "$KIT/lib/fleet_role_text.py" "$cli" "$r" 2>&1); fi
        n=$(wc -c < "$KIT/roles/$r.md" | tr -d ' ')
        [ "$(printf '%s\n' "$got" | tail -n +2 | head -c "$n" | shasum)" = "$(shasum < "$KIT/roles/$r.md")" ] || bad="$bad $r/$py"
      done
    done
    t "sweep: $cli, $scope rules scope: every role's installed text starts with roles/<role>.md${bad:+ (not:$bad)}" test -z "$bad"
  done
done

# a CLI the check knows, but a kit with no roles/<role>.md: the restart is reported unverified, never plain done
FK=$T/kit; mkdir -p "$FK/bin" "$FK/roles"; cp "$KIT/bin/fleet-desks-restart" "$FK/bin/"
printf '#!/usr/bin/env bash\nexec %q "$@"\n' "$KIT/bin/fleet" > "$FK/bin/fleet"; chmod +x "$FK/bin/fleet"; ln -s "$KIT/lib" "$FK/lib"
install_roles codex "$KIT/roles"
"$FLEET" desks up --no-proof --dir "$W" --cli codex --only inbox >/dev/null 2>&1
tmp=$(mktemp); jq --arg s "$(sid_for codex)" '.INBOX.session_id = $s' "$R" > "$tmp" && mv "$tmp" "$R"
out=$(bash "$FK/bin/fleet-desks-restart" INBOX --no-proof --poll 0.2 --timeout 30 --wait 2>&1); rc=$?
t "unverified: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out" | tail -5
t "unverified: the log says ROLE-CURRENT unverified" has "$out" "ROLE-CURRENT unverified"
t "unverified: ROUTE's inbox says NOT verified, not plain done" grep -q "desk restart of INBOX done, but its role is NOT verified" "$FLEET_STATE/inbox/ROUTE.jsonl"
"$FLEET" stop INBOX >/dev/null 2>&1

# lib/fleet_role_text.py: a CLI with no known role install says so (the restart reports it unverified, never done)
out=$(python3 "$KIT/lib/fleet_role_text.py" nosuchcli inbox 2>&1); rc=$?
t "an unknown CLI: fleet_role_text exits 1" test $rc -eq 1
t "an unknown CLI: it says there is no known role install" has "$out" "no known role install for cli nosuchcli"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
