# Shared setup of the test_limit_resume*.sh files: private tmux server, HOME, FLEET_STATE, vault, stub claude, helpers.
# Sourced, never run on its own; the parts run side by side.
# Tests for issue #378: a lane or desk that stopped on Claude's usage limit goes on by itself once an account works.
#   (A) off (the default): no watcher, no key, the dialog stays
#   (B) the limit is still on: the watcher runs and sends nothing
#   (C) the limit reset: a goal lane, a plain lane, a lane with no dialog and a desk each get one Esc at most and one
#       continue line that says to check the real state first; nothing is picked, nothing is lost, the goal goes on
#   (D) the wakes are staggered
#   (E) unsent text in the box is never submitted, and ROUTE hears it once; the lane goes on once the box is empty
#   (F) a dialog that takes no key, or offers no Esc: left alone, one line to ROUTE
#   (G) the login changed to an account that works: the limit dialog, then the account dialog, then the lane goes on
#   (H) the login changed to an account that is blocked too: one lane finds out, the others are not woken
#   (I) DECIDE never gets typed text: Esc, then one inbox line
#   control: the stub records a pick when Enter or a digit reaches the dialog, so "nothing was picked" can fail
# Private tmux server, HOME, FLEET_STATE and macsub vault. Stub claude (stubs/claude-limit). Every wait is bounded.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${LIM_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/limr.XXXXXX"); T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Z_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE MACSUB_HOME CLAUDE_CONFIG_DIR
export HOME=$T/home FLEET_STATE=$T/state FLEET_TMUX_SOCKET=limr-$$ FLEET_TMUX_SESSION=limr
export FLEET_CLAUDE_HOME=$HOME/.claude FLEET_CLAUDE_BIN=$HERE/stubs/claude-limit LIM_STUB=$T/stub
export FLEET_ROLES_FILE=$T/roles.toml FLEET_ACCOUNT_DIALOG_POLL=0.5 FLEET_PROOF_TIMEOUT=20 FLEET_STOP_WAIT=0
export FLEET_NO_DESKS=1 FLEET_DESK_PASSTHROUGH=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_SIDE_WATCH_SPAWN=0
export FLEET_LIMIT_GRACE=0 FLEET_LIMIT_GAP=2 FLEET_LIMIT_REPLY=4 FLEET_LIMIT_STUCK=1
W=$T/work; V=$HOME/.macsub/accounts; R=$FLEET_STATE/roster.json
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$V" "$W" "$LIM_STUB"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  if [ -n "${LIM_KEEP:-}" ]; then echo "kept $T"; else rm -rf "${T:?}"; fi
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm new-session -d -s keep -x 160 -y 50 "sleep 100000"

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
not() { ! "$@"; }
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R"; }
keys() { cat "$LIM_STUB/$1.keys" 2>/dev/null | tr '\n' ' '; }
nturns() { [ "$(grep -c . "$LIM_STUB/$1.turns" 2>/dev/null || true)" = "$2" ]; }
turns() { cat "$LIM_STUB/$1.turns" 2>/dev/null; }
told() { cat "$FLEET_STATE/inbox/ROUTE.jsonl" 2>/dev/null | grep -cF "LIMIT-RESUME $1:"; }
told_once() { [ "$(told "$1")" = 1 ]; }
shows() { tm capture-pane -p -t "$(pane "$1")" | grep -qF -- "$2"; }
at_limit() { shows "$1" "What do you want to do?"; }
running() { "$FLEET" account-dialog status | grep -qx "watcher running"; }
setting() { : > "$FLEET_ROLES_FILE"; for s in "$@"; do printf '%s\n' "$s" >> "$FLEET_ROLES_FILE"; done; }
login() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "$1" > "$HOME/.claude.json"; }
printf '{"firstStartTime":"2026-01-01T00:00:00Z"}\n' > "$FLEET_CLAUDE_HOME/.claude.json"  # the old leftover a real ~/.claude can hold: never the login
vaulted() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "$1" > "$V/$1.json"; }
block() { printf '%s' "$(( $(date +%s) + ${2:-3600} ))" > "$LIM_STUB/blocked.acct-$1"; }
unblock() { rm -f "$LIM_STUB/blocked.acct-$1"; }
lane() { printf 'work on it\n' > "$T/$1.txt"; "$FLEET" launch --dir "$W" "$1" prompt "$T/$1.txt" 2>&1; }
stop_lanes() { local n; for n in "$@"; do "$FLEET" stop "$n" >/dev/null 2>&1; done; }
checks_first() { local s; s=$(turns "$1" | tail -1); case $s in *"check the real state"*"never repeat"*"can't tell"*) return 0 ;; esac; return 1; }
settle() { sleep "${1:-3}"; }  # only for "nothing happens": the watcher polls every 0.5 s

vaulted a; vaulted b; vaulted c; login a
