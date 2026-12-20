#!/usr/bin/env bash
# Issue #571 live check against the real kiro-cli: a tmux kiro lane started by `fleet launch` runs with the
# roles.toml [compact] threshold as kiro's auto-compaction percent of its model's window. Runs only with KIRO_LIVE=1,
# kiro-cli on PATH (or FLEET_KIRO_BIN) and a logged-in kiro (login lives outside KIRO_HOME); else it skips.
# Spends two tiny model turns. Everything is scratch: a mktemp -d, its own FLEET_STATE, tmux -L socket
# (FLEET_TMUX_SOCKET), roles.toml and source KIRO_HOME, FLEET_NO_DESKS=1; the cleanup kills only its own tmux server.
# The human's ~/.kiro is never used (test/live_home.sh fingerprints the real homes and fails on a change).
# Evidence per lane, two design points that differ only in the threshold:
#   qk1  no roles.toml            -> 175000 tokens (#700)
#   qk2  [compact.kiro] 100000    -> 100000 tokens
# The percent the kiro process itself ran with is read from its session.json
# (_meta.kiro.settings.compaction.autoCompactionThreshold, written by kiro, not by fleet), next to
# floor(threshold*100/window) from `kiro-cli chat --list-models`. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do case $v in FLEET_KIRO_BIN) ;; *) unset "$v" ;; esac; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
unset TMUX TMUX_PANE
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
skip() { echo "SKIP $*"; exit 0; }
[ "${KIRO_LIVE:-0}" = 1 ] || skip "live kiro compaction check: set KIRO_LIVE=1 (needs a logged-in kiro-cli; spends model turns)"
KBIN=${FLEET_KIRO_BIN:-$(command -v kiro-cli || true)}
[ -n "$KBIN" ] && [ -x "$KBIN" ] || skip "kiro-cli not found (PATH or FLEET_KIRO_BIN)"
env -u KIRO_API_KEY "$KBIN" whoami >/dev/null 2>&1 || skip "kiro-cli is not logged in (kiro-cli whoami failed)"

T=$(mktemp -d "${TMPDIR:-/tmp}/fleetkcl.XXXXXX"); T=$(cd "$T" && pwd)
export FLEET_KIRO_BIN=$KBIN
export KIRO_HOME=$T/src-kiro  # the lanes' source home: a fresh install/kiro.sh home, so no human MCP server starts in a test lane
export FLEET_TMUX_SOCKET=fleetkcl-$$
export FLEET_TMUX_SESSION=kclsess
export FLEET_STATE=$T/state
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_PROOF_TIMEOUT=180
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_CLAUDE_PROJECTS=$T/claude-home/projects
export FLEET_ROLES_FILE=$T/roles.toml
. "$HERE/live_home.sh"
live_home_begin "$T"
mkdir -p "$FLEET_STATE" "$KIRO_HOME/settings" "$KIRO_HOME/sessions" "$T/work"
# seed the source as a real box has it (install/kiro.sh: fleet agents, fleet MCP, chat.disableTrustAllConfirmation);
# the overlay mirrors it, so an unseeded home stops at kiro's trust-all dialog exactly as ~/.kiro would without an install
HOME=$T/install-home FLEET_CONFIG_DIR=$T/fleet-config bash "$HERE/../install/kiro.sh" --no-desks --prefix "$T/prefix" > "$T/install.log" 2>&1 \
  || { cat "$T/install.log"; echo "FAIL install/kiro.sh into the scratch source home"; exit 1; }
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # only the server this script started (-L $FLEET_TMUX_SOCKET)
  reap_run_procs "$T"
  live_home_end || rc=1
  [ -n "${KC_KEEP:-}" ] || rm -rf "${T:?}"; echo "T=$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
eq() { if [ "$2" = "$3" ]; then echo "PASS $1 ($3)"; else echo "FAIL $1 (want '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
rj() { jq -r --arg n "$1" ".[\$n].$2 // empty" "$FLEET_STATE/roster.json"; }
ran_with() { # home sid: the percent kiro recorded for the session, polled (kiro writes session.json after the lease)
  local i f v
  for i in $(seq 180); do
    for f in "$1"/sessions/*/"$2"/session.json; do
      [ -f "$f" ] || continue
      v=$(jq -r '._meta.kiro.settings.compaction.autoCompactionThreshold // empty' "$f" 2>/dev/null)
      [ -z "$v" ] || { printf '%s' "$v"; return 0; }
    done
    sleep 1
  done
  printf 'none'
}
printf 'Reply with the single word ok, then stop.\n' > "$T/p.txt"
MODELS=$(env -u KIRO_API_KEY KIRO_HOME="$KIRO_HOME" "$KBIN" chat --list-models --format json)
MODEL=$(jq -r '.default_model' <<< "$MODELS")
WIN=$(jq -r --arg m "$MODEL" '.models[] | select(.model_id == $m) | .context_window_tokens' <<< "$MODELS")
echo "model=$MODEL window=$WIN (kiro-cli $("$KBIN" --version 2>/dev/null | tr -d '\n'))"

lane() { # name threshold
  local name=$1 tok=$2 out rc lh sid want got
  want=$(( tok * 100 / WIN )); [ "$want" -le 80 ] || want=80; [ "$want" -ge 1 ] || want=1
  out=$("$FLEET" launch --cli kiro --dir "$T/work" "$name" prompt "$T/p.txt" 2>&1); rc=$?
  echo "$out" | sed 's/^/  | /'
  eq "$name: fleet launch exits 0" 0 "$rc"
  lh=$(rj "$name" kiroHome); sid=$(rj "$name" session_id)
  echo "  $name kiroHome=$lh session=$sid"
  eq "$name: the lane home is the kit's overlay, not ~/.kiro" "$FLEET_STATE/kiro-home/$name" "$lh"
  eq "$name: percent fleet wrote (floor($tok*100/$WIN))" "$want" "$(jq -r '."compaction.autoCompactionThreshold" // "unset"' "$lh/settings/cli.json" 2>/dev/null)"
  got=$(ran_with "$lh" "$sid")
  eq "$name: percent the kiro process ran with (its session.json)" "$want" "$got"
  [ "$got" = none ] || echo "LIVE $name threshold=$tok window=$WIN percent=$got compacts_at=$(( got * WIN / 100 )) tokens"
}

rm -f "$FLEET_ROLES_FILE"
lane qk1 175000
printf '[compact.kiro]\nthreshold = 100000\n' > "$FLEET_ROLES_FILE"
lane qk2 100000

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
