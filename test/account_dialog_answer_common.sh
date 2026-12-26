#!/usr/bin/env bash
# Shared setup for the parts of test_account_dialog_answer.sh (sourced; not a test: name does not start with test_).
# Tests for issue #374: after a Claude login change between the owner's own macsub accounts no lane stays at Claude's
# 'This session belongs to another account' dialog, running or resumed, with no human step.
#   (A) off (the default): the dialog is left alone, no watcher runs, a resume still fails its proof naming AUTH
#   (B) continue, a running lane: the watcher, started by fleet launch, picks Continue; same session and pane; never Copy
#   (the accounts here have no personal gmail address, so Copy is never the kit's pick; test_account_dialog_copy.sh (E)
#   covers the gmail pair, where Copy is the default)
#   (C) continue, a resumed lane: the launch proof itself gets past it and fleet reopen succeeds
#   (C2) a resume where Continue is not offered; the fresh setting, with roles.toml empty for a moment while it is
#       rewritten (issue #403): the same watcher goes on and takes the dialog
#   (D) an account outside the vault, another organization, no vault: no key at all, one ask to AUTH
#   (E) Continue not offered: Exit, then a fresh start from a new handoff, the goal set again, and a note in the inbox
#   (F) an active goal whose goal file is gone: not exited, AUTH asked
#   (G) the dialog takes no key: three tries, then one ask to AUTH
#   (H) a desk goes back through fleet desks up, into its own window
#   (I) the one-lane verb works with the setting off, and only for the human and AUTH (Q1499)
#   (K) every desk, ROUTE and AUTH included, and four workers stop at once: with no Claude awake and no fleet command run,
#       the watcher gets each past it by Continue, one lane at a time, AUTH, ROUTE and DECIDE first; nobody is restarted
#   (J) a whole copy of the dialog above an input box gets no key; the watcher outlives a broken roles.toml and a kill,
#       and ends when the setting goes off
#   control: the stub records a Copy when Copy is what the keys pick, so "never Copy" can fail
# Private tmux server, HOME, FLEET_STATE and macsub vault. Stub claude (stubs/claude-account). Every wait is bounded.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${ACCT_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/acda.XXXXXX"); T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Z_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
unset TMUX TMUX_PANE MACSUB_HOME CLAUDE_CONFIG_DIR
export HOME=$T/home FLEET_STATE=$T/state FLEET_TMUX_SOCKET=acda-$$ FLEET_TMUX_SESSION=acda
export FLEET_CLAUDE_HOME=$HOME/.claude FLEET_CLAUDE_BIN=$HERE/stubs/claude-account ACCT_STUB=$T/stub
export FLEET_ROLES_FILE=$T/roles.toml FLEET_ACCOUNT_DIALOG_POLL=0.5 FLEET_PROOF_TIMEOUT=20 FLEET_STOP_WAIT=0
export FLEET_DESK_PASSTHROUGH=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_SIDE_WATCH_SPAWN=0
export FLEET_BG_SESSION=acdabg
W=$T/work; V=$HOME/.macsub/accounts; R=$FLEET_STATE/roster.json
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$V" "$W" "$ACCT_STUB"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  if [ -n "${ACCT_KEEP:-}" ]; then echo "kept $T"; else rm -rf "${T:?}"; fi
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm new-session -d -s keep -x 160 -y 50 "sleep 100000"

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
not() { ! "$@"; }
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R"; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
picks() { cat "$ACCT_STUB/$1.picks" 2>/dev/null | tr '\n' ' '; }
nasks() { cat "$FLEET_STATE"/inbox/*.jsonl 2>/dev/null | grep -F "$1: Claude account dialog" -c; }
asked_once() { [ "$(nasks "$1")" = 1 ]; }
shows() { tm capture-pane -p -t "$1" | grep -qF -- "$2"; }
at_dialog() { shows "$(pane "$1")" "belongs to another account"; }
running() { "$FLEET" account-dialog status | grep -qx "watcher running"; }
wpid() { cat "$FLEET_STATE/account-dialog/run.pid"; }
gave_up() { jq -e --arg n "$1" '.[$n].gaveUp' "$FLEET_STATE/account-dialog/tries.json"; }
setting() { if [ "$1" = off ]; then : > "$FLEET_ROLES_FILE"; else printf 'account_dialog = "%s"\n' "$1" > "$FLEET_ROLES_FILE"; fi; }
login() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "${2:-$1}" > "$HOME/.claude.json"; }
printf '{"firstStartTime":"2026-01-01T00:00:00Z"}\n' > "$FLEET_CLAUDE_HOME/.claude.json"  # the old leftover a real ~/.claude can hold: never the login
vaulted() { printf '{"oauthAccount":{"accountUuid":"acct-%s","organizationUuid":"org-%s"}}\n' "$1" "$1" > "$V/$1.json"; }
lane() { printf 'work on it\n' > "$T/$1.txt"; "$FLEET" launch --dir "$W" "$1" prompt "$T/$1.txt" 2>&1; }  # started under the login of now
dialog() { local n=$1; shift; printf '%s\n' "$*" > "$T/d.$n"; mv "$T/d.$n" "$ACCT_STUB/$n.dialog"; }  # whole at once (#403): the stub reads it once, and an empty one is a dialog with no options
ALL="exit login copy continue"

vaulted a; vaulted b; login a
