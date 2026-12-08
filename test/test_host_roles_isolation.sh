#!/usr/bin/env bash
# test_host_roles_isolation.sh: issue #255. A test that drops every FLEET_* var also drops run_all.py's
# FLEET_ROLES_FILE shield (#143), so the box's own roles.toml ($XDG_CONFIG_HOME/fleet or ~/.config/fleet) reached it:
# a desks list without OUTBOX made test_desks_default.sh's empty-fleet tick case fail on that box only.
#  1. behavior: on a private tmux socket and a mktemp -d FLEET_STATE, fleet tick on an empty fleet with a planted host
#     roles.toml (every desk but OUTBOX) reads it once the shield is gone (control), and flags all three windows
#     with test/no_host_roles.sh sourced (the issue's failure case).
#  2. lint: every test/*.sh that drops FLEET_* sets a file-scope shield after the drop (sources no_host_roles.sh, or
#     exports FLEET_CONFIG_DIR or FLEET_ROLES_FILE), with fixtures the lint must flag. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/hostroles.XXXXXX")
. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
FLEET=$(kit_0x "$FLEET" "$T")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
. "$(dirname "$0")/no_host_roles.sh"  # again: the shield under test here, not no_host_tick's own FLEET_ROLES_FILE
SOCK=hostroles-$$
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }
not() { ! "$@"; }

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# =========================================================== 1. behavior: the issue's failure case
mkdir -p "$T/host/fleet" "$T/state"
printf 'desks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "LISTEN", "BROWSE"]\n' > "$T/host/fleet/roles.toml"
tk() { env "$@" XDG_CONFIG_HOME="$T/host" FLEET_STATE="$T/state" FLEET_TMUX_SOCKET="$SOCK" FLEET_TMUX_SESSION=hrsess "$FLEET" tick 2>/dev/null; }
FULL="WARN desks down: deskA (ROUTE missing, DECIDE missing, AUTH missing); deskB (WATCH missing, LEARN missing); deskC (LISTEN missing, BROWSE missing, OUTBOX missing); run fleet desks up"
bare=$(tk -u FLEET_ROLES_FILE)
t "control: with FLEET_* dropped and no shield, tick reads the host roles.toml (deskC without OUTBOX)" \
  bash -c 'printf "%s" "$1" | grep -qF "deskC (LISTEN missing, BROWSE missing); run fleet desks up"' _ "$bare"
shielded=$(tk)
t "issue #255: with no_host_roles.sh, tick on an empty fleet flags all three windows, OUTBOX included" has "$shielded" "$FULL"
t "the shielded tick touched no host roles.toml desks list (no narrowed deskC)" hasnot "$shielded" "deskC (LISTEN missing, BROWSE missing);"

# =========================================================== 2. lint: every FLEET_*-dropping test has a shield after the drop
lint() { python3 - "$@" <<'PY'
import os, re, sys
STRIP = re.compile(r"sed -n 's/\^\\\(FLEET_\[A-Za-z0-9_\]\*\\\)=")
SHIELD = re.compile(r"^(?:(?:\.|source)\s.*no_host_roles\.sh|export\s.*\b(?:FLEET_CONFIG_DIR|FLEET_ROLES_FILE)=)")
bad = 0
for d in sys.argv[1:]:
    for n in sorted(os.listdir(d)):
        if not n.endswith(".sh") or n == "no_host_roles.sh":
            continue
        lines = open(os.path.join(d, n), encoding="utf-8", errors="replace").read().splitlines()
        strip = [i for i, ln in enumerate(lines) if STRIP.search(ln)]
        if not strip:
            continue
        if not any(SHIELD.match(ln) for ln in lines[strip[0] + 1:]):
            print("UNSHIELDED %s:%d drops FLEET_* with no file-scope shield after it (source test/no_host_roles.sh)" % (n, strip[0] + 1))
            bad += 1
sys.exit(1 if bad else 0)
PY
}
F=$T/fixtures; mkdir -p "$F/none" "$F/helper" "$F/before" "$F/nested" "$F/export"
DROP="for v in \$(env | sed -n 's/^\\(FLEET_[A-Za-z0-9_]*\\)=.*/\\1/p'); do unset \"\$v\"; done"
printf '%s\necho hi\n' "$DROP" > "$F/none/test_a.sh"
printf '%s\n. "$(dirname "$0")/no_host_roles.sh"\n' "$DROP" > "$F/helper/test_a.sh"
printf '. "$(dirname "$0")/no_host_roles.sh"\n%s\n' "$DROP" > "$F/before/test_a.sh"
printf '%s\nf() { FLEET_CONFIG_DIR=$T/x fleet mcp path; }\n' "$DROP" > "$F/nested/test_a.sh"
printf '%s\nexport FLEET_STATE=$T/s FLEET_CONFIG_DIR=$T/cfg\n' "$DROP" > "$F/export/test_a.sh"
t "lint control: a drop with no shield is flagged" not lint "$F/none"
t "lint control: a shield sourced before the drop is flagged (the drop removes it)" not lint "$F/before"
t "lint control: a FLEET_CONFIG_DIR only inside a function is flagged" not lint "$F/nested"
t "lint: sourcing no_host_roles.sh after the drop passes" lint "$F/helper"
t "lint: a file-scope export of FLEET_CONFIG_DIR passes" lint "$F/export"
out=$(lint "$HERE" 2>&1); rc=$?
[ "$rc" = 0 ] || printf '%s\n' "$out"
t "every test/*.sh that drops FLEET_* shields the host roles.toml after the drop" test "$rc" = 0

if [ "$FAILS" = 0 ]; then echo "PASS test_host_roles_isolation.sh: all assertions"; else echo "FAIL test_host_roles_isolation.sh: $FAILS failed"; exit 1; fi
