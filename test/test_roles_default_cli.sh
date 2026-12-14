#!/usr/bin/env bash
# Issue #316: roles.toml [cli] worker is the CLI a worker lane gets when fleet launch (or fleet pr-loop) has no --cli;
# --cli still wins, --needs monitor forces claude, other roles stay claude. Dry runs show the lane script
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
export FLEET_CONFIG_DIR=$T/config XDG_CONFIG_HOME=$T/xdg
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
t "file kiro, --needs browser: missing capability is refused" test "$RC" != 0
t "file kiro, --needs browser: refusal names the selected CLI" has "$ERR" "--needs browser for kiro"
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
# issue #754: the row and launch.json say where the CLI came from; a fallback keeps its reason
echo "R1 record: roster=$(jq -c '.R1 | {cliSource, fallbackReason}' "$FLEET_STATE/roster.json") launch.json=$(jq -c '{cliSource, fallbackReason}' "$FLEET_STATE/launch/R1.launch.json")"
t "#754 roster row R1 has cliSource roles.toml" test "$(jq -r .R1.cliSource "$FLEET_STATE/roster.json")" = roles.toml
t "#754 R1 launch.json has cliSource roles.toml and no fallbackReason" \
  test "$(jq -c '[.cliSource, .fallbackReason]' "$FLEET_STATE/launch/R1.launch.json")" = '["roles.toml",null]'
RC=0; LOUT=$("$FLEET" launch --no-proof --dir "$T" --needs monitor R2 prompt "$T/prompt.txt" 2>&1) || RC=$?
echo "real launch R2 (--needs monitor, file kiro): rc=$RC $(printf '%s\n' "$LOUT" | grep -E '^OK|CLI fallback' | tr '\n' ' ')"
t "#754 --needs monitor under kiro prints the CLI fallback line" has "$LOUT" "fleet: CLI fallback: claude instead of kiro"
t "#754 a real launch prints it once, not again from the lane-lock rerun" \
  test "$(printf '%s\n' "$LOUT" | grep -c 'CLI fallback')" = 1
t "#754 R2 launch.json records the fallback and its reason" \
  test "$(jq -r '.cliSource + " " + (.fallbackReason // "")' "$FLEET_STATE/launch/R2.launch.json")" = "fallback --needs monitor runs on claude only ([cli] worker is kiro)"
t "#754 roster row R2 records the fallback" test "$(jq -r .R2.cliSource "$FLEET_STATE/roster.json")" = fallback
LSOUT=$("$FLEET" ls 2>&1)
t "#754 fleet ls marks R2 off the default with its source" bash -c 'printf "%s\n" "$1" | grep "^R2 " | grep -qF "cli-default=kiro source=fallback reason="' _ "$LSOUT"
t "#754 fleet ls does not mark R1 on the default" bash -c '! printf "%s\n" "$1" | grep "^R1 " | grep -qF "cli-default="' _ "$LSOUT"
dry NEW resume 11111111-2222-4333-8444-555555555555
echo "dry resume NEW (no roster row, file kiro): rc=$RC claude=$(uses claude && echo yes || echo no) err=$(printf '%s' "$ERR" | head -1)"
t "file kiro: a resume with no roster row stays claude" uses claude
printf '[cli]\nworker = "codex"\n' > "$FILE"
dry R1 resume sess_11111111-2222-4333-8444-555555555555
echo "dry resume R1 (roster kiro, file codex): rc=$RC kiro=$(uses kiro && echo yes || echo no) err=$(printf '%s' "$ERR" | head -1)"
t "a resume keeps its roster row's CLI over the file" uses kiro
t "#754 a resume carries the source its first launch recorded" has "$OUT" "## cli kiro source=roles.toml"
dry R1 resume sess_11111111-2222-4333-8444-555555555555 --needs browser
t "--needs browser on a kiro resume is refused" test "$RC" != 0
t "that refusal names the roster as the source" has "$ERR" "kiro (roster CLI"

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

# ---- Shared desk CLI and per-CLI defaults (issue #418).
printf '[cli]\ndesks = "codex"\n' > "$FILE"
dry D10 prompt "$T/prompt.txt"
t "desk CLI alone: a worker runs codex" uses codex
t "codex worker kit model reaches the command line" has "$OUT" "-m gpt-6.2-sol"
t "codex worker kit effort reaches the command line" has "$OUT" "model_reasoning_effort=medium"
DOUT=$("$FLEET" desks up --no-proof --dir "$T" --only ROUTE,DECIDE --dry-run 2>&1)
t "desks up uses the configured CLI without a flag" has "$DOUT" "launch --cli codex"

t "roles get names the inherited desk CLI" test "$("$FLEET" roles get cli worker --source --why)" = "$(printf 'codex\tfile\tinherits desks CLI')"
t "roles get reports the Codex worker effort by default" test "$("$FLEET" roles get effort worker --source)" = "$(printf 'medium\tkit')"

cat > "$FILE" <<'TOML'
desks = ["ROUTE", "DECIDE"]
[cli]
desks = "codex"
worker = "kiro"
[model]
claude = "test-claude"
codex = "test-codex"
kiro = "test-kiro"
[effort]
claude = "high"
codex = "medium"
kiro = "low"
TOML
shows_defaults() {
  "$FLEET" roles show --json | jq -e '
    .cli.desks.value == "codex" and .cli.worker.value == "kiro"
    and .cliDefaults.kiro.worker.effort == {value:"low", source:"file", why:""}
  '
}
t "roles show reports both CLI choices and effort provenance" shows_defaults
dry D11 prompt "$T/prompt.txt" --cli opencode --effort medium
t "a CLI without a launch effort setting refuses the flag" has "$ERR" "opencode does not support a launch effort setting"
outbox_preflight() { # issue #671: desks up no longer refuses a codex OUTBOX; the launcher sandboxes it
  local output rc=0
  output=$("$FLEET" desks up --no-proof --dir "$T" --only ROUTE,DECIDE,OUTBOX --dry-run 2>&1) || rc=$?
  hasnt "$output" "role outbox can't run on codex"
}
dry D12 desk "Run the desk." --role outbox
t "#671: a direct codex OUTBOX is not refused" hasnt "$ERR" "role outbox can't run on codex"
t "#671: it launches sandboxed, without the bypass flag" bash -c 'printf "%s" "$1" | grep -qF "sandbox_workspace_write.network_access=false" && ! printf "%s" "$1" | grep -qF dangerously-bypass-approvals-and-sandbox' _ "$OUT"
t "#671: desks up no longer refuses a codex OUTBOX" outbox_preflight

# ---- issue #676: a desk's own [cli] key beats desks, and one bad key costs only itself
cp "$FILE" "$T/roles-before-676.toml"  # the sections below read the file as it was
cat > "$FILE" <<'TOML'
[cli]
desks = "codex"
outbox = "claude"
bogus = "kiro"
TOML
desk_line() { printf '%s\n' "$DOUT" | grep -F -- "--role $1 " | grep -F -- " desk "; }
RC=0; DOUT=$("$FLEET" desks up --no-proof --dir "$T" --only ROUTE,DECIDE,OUTBOX --dry-run 2>&1) || RC=$?
echo "desks up #676: rc=$RC outbox=[$(desk_line outbox | grep -o -- '--cli [a-z]*')] decide=[$(desk_line decide | grep -o -- '--cli [a-z]*')]"
t "#676 desks up with [cli] outbox = claude and one bad key exits 0" test "$RC" = 0
t "#676 OUTBOX is planned on its own [cli] outbox CLI (claude)" has "$(desk_line outbox)" "launch --cli claude "
t "#676 DECIDE keeps [cli] desks (codex) next to a bad key" has "$(desk_line decide)" "launch --cli codex "
t "#676 no OUTBOX-on-codex refusal" hasnt "$DOUT" "role outbox can't run on codex"
t "#676 the bad key is named once" test "$(printf '%s' "$DOUT" | grep -c 'key cli.bogus')" -ge 1
t "#676 roles get cli outbox says [cli] outbox" test "$("$FLEET" roles get cli outbox --source --why 2>/dev/null)" = "$(printf 'claude\tfile\t[cli] outbox')"
t "#676 roles get cli auth falls back to [cli] desks" test "$("$FLEET" roles get cli auth --source --why 2>/dev/null)" = "$(printf 'codex\tfile\t[cli] desks')"
RC=0; "$FLEET" roles check >/dev/null 2>&1 || RC=$?
t "#676 roles check still fails on the bad key" test "$RC" = 1
RC=0; DOUT=$("$FLEET" desks up --no-proof --dir "$T" --only DECIDE,OUTBOX --cli kiro --dry-run 2>&1) || RC=$?
t "#676 --cli beats a desk's own key" has "$(desk_line outbox)" "launch --cli kiro "
cp "$T/roles-before-676.toml" "$FILE"

# A failed resolver is distinct from an invalid launch flag.
mkdir -p "$T/shim"
REALPY=$(command -v python3)
cat > "$T/shim/python3" <<SHIM
#!/usr/bin/env bash
case " \$* " in *fleet_roles.py\ get\ effort\ *|*fleet_roles.py\ show\ --json*) exit 3 ;; esac
exec "$REALPY" "\$@"
SHIM
chmod +x "$T/shim/python3"
PATH="$T/shim:$PATH" dry D13 prompt "$T/prompt.txt" --cli codex
t "effort lookup failure still launches" uses codex
t "effort lookup failure warns about the missing override" has "$ERR" "could not resolve effort"
t "effort lookup failure omits the effort override" hasnt "$OUT" "model_reasoning_effort="
DOUT=$(PATH="$T/shim:$PATH" "$FLEET" desks up --no-proof --dir "$T" --only ROUTE --dry-run 2>&1)
t "roles show failure warns about the missing desk configuration" has "$DOUT" "could not resolve desk defaults"
t "roles show failure uses Claude without a flag" has "$DOUT" "launch --cli claude"
DOUT=$(PATH="$T/shim:$PATH" "$FLEET" desks up --no-proof --dir "$T" --only ROUTE --cli codex --dry-run 2>&1)
t "roles show failure honors the explicit desk CLI" has "$DOUT" "launch --cli codex"

cat > "$T/shim/python3" <<SHIM
#!/usr/bin/env bash
case " \$* " in
  *fleet_roles.py\ get\ cli\ *|*fleet_roles.py\ get\ model\ *) exit 3 ;;
  *fleet_roles.py\ show\ --json*) echo 'invalid json'; exit 0 ;;
esac
exec "$REALPY" "\$@"
SHIM
PATH="$T/shim:$PATH" dry D14 prompt "$T/prompt.txt"
t "worker CLI lookup failure warns" has "$ERR" "could not resolve CLI"
t "worker CLI lookup failure falls back to Claude" uses claude
PATH="$T/shim:$PATH" dry D15 prompt "$T/prompt.txt" --cli codex
t "Codex model lookup failure warns" has "$ERR" "could not resolve the model"
t "Codex model lookup failure uses the native model" hasnt "$OUT" " -m "
DOUT=$(PATH="$T/shim:$PATH" "$FLEET" desks up --no-proof --dir "$T" --only ROUTE --dry-run 2>&1)
t "malformed desk JSON warns" has "$DOUT" "could not resolve desk defaults"
t "malformed desk JSON uses Claude" has "$DOUT" "launch --cli claude"

stub_rejects() {
  python3 -c '
import subprocess, sys
result = subprocess.run(sys.argv[1:], stdin=subprocess.DEVNULL, capture_output=True, timeout=3)
sys.exit(not (result.returncode != 0 and b"unknown switch" in result.stderr))
' "$@"
}
t "Kiro stub refuses an unknown flag" stub_rejects "$HERE/stubs/kiro" chat --unexpected-switch < /dev/null
t "agy stub refuses an unknown flag" stub_rejects "$HERE/stubs/agy" --unexpected-switch < /dev/null
dry D16 prompt "$T/prompt.txt" --cli kiro --effort bogus
t "Kiro invalid effort has a fleet-level refusal" has "$ERR" "invalid effort level for kiro"
dry D17 prompt "$T/prompt.txt" --cli agy --effort bogus
t "agy invalid effort has a fleet-level refusal" has "$ERR" "invalid effort level for agy"

# Record argv per lane so ROUTE and DECIDE cannot overwrite each other's evidence.
CLI_TEST_ARGV=$T/argv
mkdir -p "$CLI_TEST_ARGV"
# Wrapper paths also carry the fixture paths into the private tmux server's existing environment.
for cli in claude codex kiro agy; do
  wrapper=$T/stub-$cli
  printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$@" > %q/"${FLEET_NAME:?}"\nexec %q "$@"\n' "$CLI_TEST_ARGV" "$HERE/stubs/$cli" > "$wrapper"
  chmod +x "$wrapper"
done
export FLEET_CLAUDE_BIN=$T/stub-claude FLEET_CODEX_BIN=$T/stub-codex FLEET_KIRO_BIN=$T/stub-kiro FLEET_AGY_BIN=$T/stub-agy
await_argv() {
  local name=$1 i
  for i in $(seq 1 100); do
    [ -s "$CLI_TEST_ARGV/$name" ] && return 0
    sleep 0.1
  done
  return 1
}
arg_is() {
  local name=$1 flag=$2 value=$3
  await_argv "$name" && awk -v flag="$flag" -v value="$value" '
    last == flag && $0 == value { found=1 } { last=$0 } END { exit !found }
  ' "$CLI_TEST_ARGV/$name"
}
stub_ready() {
  local name=$1 pattern=$2 pane i
  pane=$(jq -r --arg name "$name" '.[$name].pane' "$FLEET_STATE/roster.json")
  for i in $(seq 1 100); do
    if tmux -L "$FLEET_TMUX_SOCKET" capture-pane -p -t "$pane" 2>/dev/null | grep -qF "$pattern"; then return 0; fi
    sleep 0.1
  done
  return 1
}
start() { local name=$1; shift; "$FLEET" launch --no-proof --dir "$T" "$@" "$name" prompt "$T/prompt.txt" >"$T/start.log" 2>&1 || { cat "$T/start.log"; return 1; }; }
up() { "$FLEET" desks up --no-proof --dir "$T" "$@" >"$T/desk.log" 2>&1 || { cat "$T/desk.log"; return 1; }; }

t "launch Kiro worker using file defaults" start FWK
t "Kiro stub receives the file model" arg_is FWK --model test-kiro
t "Kiro stub receives the file effort" arg_is FWK --effort low
t "Kiro stub starts a session after parsing effort" stub_ready FWK "stub kiro: session"
t "agy accepts a supported effort flag" start FWA --cli agy --effort xhigh
t "agy stub receives the explicit effort" arg_is FWA --effort xhigh
t "agy stub starts a conversation after parsing effort" stub_ready FWA "stub agy: conversation"
t "launch worker with all flags overriding the file" start FWC --cli claude --model flag-model --effort max
t "Claude stub receives the flag model" arg_is FWC --model flag-model
t "Claude stub receives the flag effort" arg_is FWC --effort max
t "desks up launches configured Codex desks without a CLI flag" up
t "Codex ROUTE stub receives the file model" arg_is ROUTE -m test-codex
t "Codex DECIDE stub receives the file effort" arg_is DECIDE -c model_reasoning_effort=medium

printf '[cli]\ndesks = "codex"\n' > "$FILE"
t "launch a Codex worker with inherited CLI and kit defaults" start FKX
t "Codex worker stub receives the kit model" arg_is FKX -m gpt-6.2-sol
t "Codex worker stub receives the kit effort" arg_is FKX -c model_reasoning_effort=medium

# Launch with file defaults, then change the file before reopening.
# The Codex stub has no transcript, so give its roster rows synthetic session ids.
sid=11111111-2222-4333-8444-555555555555
printf '[cli]\ndesks = "codex"\n[model]\ncodex = "old-model"\n[effort]\ncodex = "low"\n' > "$FILE"
t "launch inherited Codex worker using file defaults" start FCX
t "Codex worker stub receives original file model" arg_is FCX -m old-model
t "Codex worker stub receives original file effort" arg_is FCX -c model_reasoning_effort=low
for name in FCX DECIDE; do
  tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$(jq -r --arg n "$name" '.[$n].pane' "$FLEET_STATE/roster.json")"
  jq --arg n "$name" --arg sid "$sid" '.[$n].session_id = $sid | .[$n].status = "parked"' "$FLEET_STATE/roster.json" > "$T/roster.json"
  mv "$T/roster.json" "$FLEET_STATE/roster.json"
  rm -f "$CLI_TEST_ARGV/$name"
done
printf '[cli]\ndesks = "claude"\nworker = "kiro"\n[model]\ncodex = "new-model"\n[effort]\ncodex = "high"\n' > "$FILE"
t "reopen Codex worker after editing settings" "$FLEET" reopen FCX --no-proof
t "reopened Codex worker receives its original model" arg_is FCX -m old-model
t "reopened Codex worker receives its original effort" arg_is FCX -c model_reasoning_effort=low
t "reopened Codex worker resumes the roster session" arg_is FCX resume "$sid"
desk_rc=0
desk_out=$("$FLEET" desks up --no-proof --dir "$T" --resume --only DECIDE --reopen DECIDE --cli claude --model opus --effort high --dry-run 2>&1) || desk_rc=$?
t "conflicting desk resume CLI fails" test "$desk_rc" != 0
t "conflicting desk resume names the saved CLI" has "$desk_out" "DECIDE keeps its saved CLI codex"
t "conflicting desk resume prints no launch" hasnt "$desk_out" "would run:"
dry DECIDE resume "$sid" --cli claude --role decide --model opus --effort high
t "direct desk resume also rejects a conflicting CLI" has "$ERR" "DECIDE keeps its saved CLI codex"
t "restart Codex desk after editing settings" up --resume --only DECIDE --reopen DECIDE
t "restarted Codex desk receives its original model" arg_is DECIDE -m test-codex
t "restarted Codex desk receives its original effort" arg_is DECIDE -c model_reasoning_effort=medium
t "restarted Codex desk resumes the roster session" arg_is DECIDE resume "$sid"
t "launch a new Codex worker after editing settings" start FNX --cli codex
t "new Codex stub receives the revised model" arg_is FNX -m new-model
t "new Codex stub receives the revised effort" arg_is FNX -c model_reasoning_effort=high
t "launch a desk with flags overriding the file" up --only INBOX --cli claude --model desk-model --effort low
t "Claude desk stub receives the flag model" arg_is INBOX --model desk-model
t "Claude desk stub receives the flag effort" arg_is INBOX --effort low

# ---- [model.agy] and [effort.agy]: per-role values for one CLI
cat > "$FILE" <<'TOML'
[cli]
desks = "agy"
[model.agy]
default = "small-medium"
route = "big-medium"
worker = "big-medium"
[effort.agy]
default = "medium"
TOML
t "roles check accepts per-role agy values" "$FLEET" roles check
t "launch an agy worker using per-role values" start FPA
t "agy worker stub receives its role's model" arg_is FPA --model big-medium
t "agy worker stub receives its effort" arg_is FPA --effort medium
dry D30 prompt "$T/prompt.txt" --needs browser,monitor
t "--needs browser,monitor with an agy default runs claude" has "$OUT" "$T/stub-claude --dangerously-skip-permissions -n "
t "--needs browser,monitor: claude gets its own model" has "$OUT" "--model opus"
t "--needs browser,monitor: no agy model reaches claude" hasnt "$OUT" "big-medium"
dry D31 prompt "$T/prompt.txt" --model other-high
t "a --model flag with its own effort launches" test "$RC" = 0
t "a --model flag with its own effort drops the file effort" hasnt "$OUT" "--effort"
dry D32 prompt "$T/prompt.txt" --effort high
t "an --effort flag against the model's own effort is refused" test "$RC" != 0
t "the refusal names the model" has "$ERR" "agy model big-medium already sets its effort"
dry D33 prompt "$T/prompt.txt" --model big --effort high
t "a model without an effort in its name takes --effort" has "$OUT" "--effort high"

[ "$FAILS" = 0 ] || { echo "$FAILS FAILED"; exit 1; }
echo "ALL PASS"
