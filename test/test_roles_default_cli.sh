#!/usr/bin/env bash
# Issue #316: roles.toml [cli] worker is the CLI a worker lane gets when fleet launch (or fleet pr-loop) has no --cli;
# --cli still wins, --needs browser,monitor forces claude, other roles stay claude. Dry runs show the lane script
# (its CLI binary); one real launch checks the roster row. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES TMUX
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetdefcli.XXXXXX")
export FLEET_TMUX_SOCKET=fleetdefcli-$$
export FLEET_TMUX_SESSION=defclisess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
export KIRO_HOME=$T/kiro CODEX_HOME=$T/codex FLEET_AGY_HOME=$T/agy
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$KIRO_HOME" "$CODEX_HOME" "$FLEET_AGY_HOME"
printf '%s\n' '{"prSweep": {"hosts": [{"kind": "github"}], "repos": ["acme/widget"]}}' > "$FLEET_STATE/watch.json"  # issue #354
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
FILE=$T/roles.toml
export FLEET_ROLES_FILE=$T/absent-roles.toml
# dry NAME MODE ARG [flags]: flags go before the name; stdout in $OUT, stderr in $ERR, exit in $RC
dry() {
  local name=$1 mode=$2 arg=$3; shift 3
  RC=0; OUT=$("$FLEET" launch --dry-run --dir "$T" "$@" "$name" "$mode" "$arg" 2>"$T/err") || RC=$?; ERR=$(cat "$T/err")
}
uses() { # the lane script runs this CLI's binary (its launch line, not the FLEET_*_BIN exports every script carries)
  local flag
  case $1 in claude) flag=" --dangerously-skip-permissions -n " ;; kiro) flag=" chat --agent-engine" ;;
             codex) flag=" --dangerously-bypass-approvals-and-sandbox" ;; *) return 1 ;; esac
  printf '%s' "$OUT" | grep -qF -- "$HERE/stubs/$1$flag"
}

# ---- no file: claude, as before
dry D1 prompt "$T/prompt.txt"
t "no file, no --cli: a worker runs claude" uses claude
t "no file: fleet roles get cli worker --source says claude kit" test "$("$FLEET" roles get cli worker --source)" = "$(printf 'claude\tkit')"

# ---- [cli] worker = "kiro"
printf '[cli]\nworker = "kiro"\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
t "fleet roles check accepts [cli] worker" "$FLEET" roles check
t "fleet roles get cli worker --source says kiro file" test "$("$FLEET" roles get cli worker --source)" = "$(printf 'kiro\tfile')"
dry D2 prompt "$T/prompt.txt"
echo "dry D2 (file kiro, no --cli): rc=$RC kiro=$(uses kiro && echo yes || echo no) err=$(printf '%s' "$ERR" | head -1)"
t "file kiro, no --cli: the worker runs kiro" uses kiro
t "file kiro, no --cli: not claude" bash -c '! printf "%s" "$1" | grep -qF -- "$2/stubs/claude --dangerously-skip-permissions -n "' _ "$OUT" "$HERE"
dry D3 prompt "$T/prompt.txt" --cli codex
t "file kiro, --cli codex: the flag wins" uses codex
dry D4 prompt "$T/prompt.txt" --role learn
t "file kiro: a learn desk launch stays claude" uses claude
dry D5 prompt "$T/prompt.txt" --needs browser
echo "dry D5 (--needs browser): rc=$RC claude=$(uses claude && echo yes || echo no) err=$(printf '%s' "$ERR" | head -1)"
t "file kiro, --needs browser: claude" uses claude
dry D6 prompt "$T/prompt.txt" --needs monitor,browser
t "file kiro, --needs monitor,browser: claude" uses claude
dry D7 prompt "$T/prompt.txt" --needs monitor --cli kiro
t "--needs monitor with --cli kiro is refused" test "$RC" != 0
t "the refusal names the need and the CLI" has "$ERR" "--needs monitor needs claude"
dry D8 prompt "$T/prompt.txt" --needs sound
t "--needs with an unknown need is refused" test "$RC" != 0
t "the unknown-need refusal lists the needs" has "$ERR" "browser, monitor"

# ---- a bad file never stops a launch: kit default claude, one warning
printf '[cli]\nworker = "vim"\n' > "$FILE"
dry D9 prompt "$T/prompt.txt"
t "bad [cli] value: fleet roles check fails" bash -c '! "$1" roles check' _ "$FLEET"
t "bad [cli] value: the launch falls back to claude" uses claude

# ---- one real launch: the roster row records kiro
printf '[cli]\nworker = "kiro"\n' > "$FILE"
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
RC=0; LOUT=$("$FLEET" launch --no-proof --dir "$T" R1 prompt "$T/prompt.txt" 2>&1) || RC=$?
echo "real launch R1: rc=$RC $(printf '%s\n' "$LOUT" | grep '^OK' | head -1)"
t "real launch with no --cli under [cli] worker=kiro prints cli=kiro" has "$LOUT" "OK R1 cli=kiro"
t "roster row R1 has cli kiro" test "$(jq -r .R1.cli "$FLEET_STATE/roster.json")" = kiro
dry NEW resume 11111111-2222-4333-8444-555555555555
echo "dry resume NEW (no roster row, file kiro): rc=$RC claude=$(uses claude && echo yes || echo no) err=$(printf '%s' "$ERR" | head -1)"
t "file kiro: a resume with no roster row stays claude" uses claude
printf '[cli]\nworker = "codex"\n' > "$FILE"
dry R1 resume sess_11111111-2222-4333-8444-555555555555
echo "dry resume R1 (roster kiro, file codex): rc=$RC kiro=$(uses kiro && echo yes || echo no) err=$(printf '%s' "$ERR" | head -1)"
t "a resume keeps its roster row's CLI over the file" uses kiro
dry R1 resume sess_11111111-2222-4333-8444-555555555555 --needs browser
t "--needs browser on a kiro resume is refused" test "$RC" != 0
t "that refusal names the roster as the source" has "$ERR" "this lane's roster CLI is kiro"

# ---- pr-loop reads the same default (claude when the default is a CLI pr-loop does not run)
printf '[cli]\nworker = "codex"\n' > "$FILE"
POUT=$("$FLEET" pr-loop start acme/widget#7 --as reviewer --dry-run 2>&1)
echo "pr-loop dry (file codex): $(printf '%s\n' "$POUT" | grep 'would run' | head -1)"
t "pr-loop start with no --cli under [cli] worker=codex launches codex" has "$POUT" "launch --cli codex"
POUT=$("$FLEET" pr-loop start acme/widget#7 --as reviewer --cli opencode --dry-run 2>&1)
t "pr-loop --cli opencode still wins" has "$POUT" "launch --cli opencode"
printf '[cli]\nworker = "kiro"\n' > "$FILE"
POUT=$("$FLEET" pr-loop start acme/widget#7 --as reviewer --dry-run 2>&1)
echo "pr-loop dry (file kiro): $(printf '%s\n' "$POUT" | grep -E 'would run|note' | head -2 | tr '\n' ' ')"
t "pr-loop under [cli] worker=kiro falls back to claude" has "$POUT" "launch --cli claude"
t "pr-loop says why it fell back" has "$POUT" "which pr-loop does not run"

[ "$FAILS" = 0 ] || { echo "$FAILS FAILED"; exit 1; }
echo "ALL PASS"
