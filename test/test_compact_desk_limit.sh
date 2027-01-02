#!/usr/bin/env bash
# issue #1230: one standing desk's own compaction limit, roles.toml [compact] route = 250000 (also decide, auth, outbox,
# inbox), above the 200000 cap every other lane keeps (#700).
#   (1) the reader: what check takes and refuses, and that the shared threshold stays what it was
#   (2) each CLI: the desk gets its number, or falls back with one line when its model can't hold it
#   (3) everybody else: another desk, a worker, a worker under a desk's role or name: the same dry run with and without
#       the entries, byte for byte
#   (4) planted ways round the cap: --env, a desk's environment, managed settings, a [compact.CLI] value
#   (5) real starts of stub desks: up, resume, restart, reopen and restore each end on the desk's number
#   (6) fleet roles show prints the number in use and why
# A desk moved to another CLI and back: test_desks_move.sh (C). Own tmux server, HOME and state. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset CLAUDE_CODE_AUTO_COMPACT_WINDOW CLAUDE_AUTOCOMPACT_PCT_OVERRIDE AGY_CLI_AUTO_COMPACT_OVERRIDE OPENCODE_CONFIG_CONTENT \
  CLAUDE_CODE_DISABLE_1M_CONTEXT CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY CLAUDECODE \
  CLAUDE_CONFIG_DIR ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL ANTHROPIC_DEFAULT_HAIKU_MODEL TMUX TMUX_PANE CODEX_CONFIG STUB_KIRO_WINDOW STUB_KIRO_LIST_FAIL
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=${COMPACT_DESK_TEST_FLEET:-$ROOT/bin/fleet}  # an older tree's, for a red run
LIB=$(cd "$(dirname "$FLEET")/../lib" && pwd -P)
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/cmpdesk.XXXXXX")" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export HOME=$T/home XDG_CONFIG_HOME=$T/home/.config XDG_DATA_HOME=$T/data
export FLEET_TMUX_SOCKET=cmpdesk-$$ FLEET_TMUX_SESSION=cmpdesk FLEET_BG_SESSION=cmpdeskbg
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_DIR=$T/work FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex FLEET_AGY_HOME=$T/agy KIRO_HOME=$T/kiro
export FLEET_STOP_WAIT=0 FLEET_SIDE_WATCH_SPAWN=0 FLEET_SCHEDULE_SPAWN=0 FLEET_DESKS_RESTART_POLL=0.3
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_RULES_SCOPE=lanes
export FLEET_CODEX_SYSTEM_CONFIG=$T/no-system-codex.toml
W=$FLEET_DIR
mkdir -p "$HOME" "$W" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" \
  "$CODEX_HOME" "$FLEET_AGY_HOME/config/agents" "$KIRO_HOME/settings" "$KIRO_HOME/agents" "$XDG_CONFIG_HOME/opencode" "$T/bin"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "PASS $1"; else echo "FAIL $1 (no '$3' in: $(printf '%s' "$2" | tail -5 | cut -c1-400))"; FAILS=$((FAILS+1)); fi; }
hasnt() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "FAIL $1 (found '$3')"; FAILS=$((FAILS+1)); else echo "PASS $1"; fi; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }

ROLES=$FLEET_CONFIG_DIR/roles.toml; export FLEET_ROLES_FILE=$ROLES  # no_host_tick points it at a missing file
put() { printf '%s\n' "$@" > "$ROLES"; }
TWO=('[compact]' 'route = 250000' 'decide = 250000')
chk() { "$FLEET" roles check 2>&1; }
show() { "$FLEET" roles show 2>&1; }
printf 'Do the thing.\n' > "$T/prompt.txt"

# stub claude: an idle prompt; its compaction window goes to $T/win/<name>
mkdir -p "$T/win"
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
printf '%s' "\${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-unset}" > "$T/win/\$n"
printf '> '
while :; do if IFS= read -r -t 1 _; then clear; printf '> '; fi; done
EOS
printf '#!/usr/bin/env bash\nexit 0\n' > "$T/bin/agy"
chmod +x "$T/bin/claude" "$T/bin/agy"
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_AGY_BIN=$T/bin/agy FLEET_CODEX_BIN=$HERE/stubs/codex \
  FLEET_OPENCODE_BIN=$HERE/stubs/opencode FLEET_KIRO_BIN=$HERE/stubs/kiro
PLUG=$XDG_DATA_HOME/opencode-compact-at-token-limit
mkdir -p "$PLUG"; printf '{"name":"opencode-compact-at-token-limit"}\n' > "$PLUG/package.json"
ocagents='{}'
for r in worker route decide auth inbox; do
  [ ! -f "$ROOT/roles/$r.opencode.json" ] || ocagents=$(jq -c --arg n "fleet-$r" --slurpfile a "$ROOT/roles/$r.opencode.json" '.[$n] = $a[0]' <<< "$ocagents")
done
jq -n --argjson a "$ocagents" '{agent: $a}' > "$XDG_CONFIG_HOME/opencode/opencode.json"
( export FLEET_ROLES_DIR=$ROOT/roles; . "$ROOT/install/common.sh"; fc_install_agy_roles "$FLEET_AGY_HOME/config/agents"; fc_install_codex_roles ) >/dev/null 2>&1
printf '%s\n' '{"models":[{"slug":"big","context_window":500000},{"slug":"small","context_window":272000}]}' > "$CODEX_HOME/models_cache.json"
printf '{"chat.defaultModel":"some-model"}\n' > "$KIRO_HOME/settings/cli.json"
for r in worker route decide; do printf '{"name":"fleet-%s","tools":["*"]}\n' "$r" > "$KIRO_HOME/agents/fleet-$r.json"; done

dry() { # CLI flags... NAME MODE [ARG]: the dry run's stdout in OUT, its stderr in ERR
  local cli=$1; shift
  OUT=$("$FLEET" launch --dry-run --cli "$cli" --dir "$W" "$@" 2>"$T/err"); ERR=$(cat "$T/err")
}
last_export() { # KEY: the value OUT's exports leave for KEY, evaluated by a shell
  printf '%s\n' "$OUT" | grep '^export ' > "$T/exports.sh"
  bash -c 'unset "$2"; . "$1" 2>/dev/null; printf %s "${!2-unset}"' _ "$T/exports.sh" "$1"
}
num() { # CLI: the limit in OUT, in the CLI's own unit
  case $1 in
    claude) last_export CLAUDE_CODE_AUTO_COMPACT_WINDOW ;;
    agy) last_export AGY_CLI_AUTO_COMPACT_OVERRIDE ;;
    codex) printf '%s\n' "$OUT" | grep -o 'model_auto_compact_token_limit=[0-9]*' | tail -1 | cut -d= -f2 ;;
    opencode) last_export OPENCODE_CONFIG_CONTENT | jq -r '[.plugin[]? | arrays | .[1].limit // empty] | last' ;;
  esac
}

echo "== (1) the reader and fleet roles check"
put "${TWO[@]}"
t "check takes route and decide = 250000" "$FLEET" roles check
eq "the shared threshold does not move (every CLI)" "200000 175000 175000 175000 175000 " \
  "$(for c in claude codex kiro agy opencode; do "$FLEET" roles get compact threshold --cli $c; done | tr '\n' ' ')"
eq "nor does claude-window" 233000 "$("$FLEET" roles claude-window)"
for r in auth outbox inbox; do put '[compact]' "$r = 250000"; t "check takes $r" "$FLEET" roles check; done
put '[compact]' 'route = 267000'; t "267000 is the top" "$FLEET" roles check
put '[compact]' 'route = 267001'; has "267001 is refused, with the range" "$(chk)" "key compact.route: a whole number of tokens from 67000 to 267000"
put '[compact]' 'route = 66999'; has "66999 is refused" "$(chk)" "from 67000 to 267000"
put '[compact]' 'route = "250k"'; has "a string is refused" "$(chk)" "from 67000 to 267000"
put '[compact]' 'route = true'; has "true is refused" "$(chk)" "from 67000 to 267000"
put '[compact]' 'worker = 250000'; has "a worker is refused, and told why" "$(chk)" "key compact.worker: unknown key (threshold); only a standing desk can have a limit of its own here (auth, route, decide, outbox, inbox), a worker lane can't"
put '[compact]' 'kit-fix-7 = 250000'; has "so is a lane's name" "$(chk)" "a worker lane can't"
put '[compact]' 'ROUTE = 250000'; has "the key is the lower-case role" "$(chk)" "only a standing desk"
put '[compact.claude]' 'route = 250000'; has "a desk in [compact.CLI] is sent to [compact]" "$(chk)" "a desk's own limit goes in [compact]"
put '[compact]' 'threshold = 180000' 'route = 999999'
eq "a bad desk entry leaves the shared threshold alone" 180000 "$("$FLEET" roles get compact threshold --cli codex 2>/dev/null)"

echo "== (2) each CLI"
put "${TWO[@]}"
dry claude --role route ROUTE desk; eq "claude ROUTE: window 283000, so it compacts at 250000" 283000 "$(num claude)"
has "claude ROUTE: the lane's settings file has it too" "$OUT$ERR" 283000
dry claude --role decide DECIDE desk; eq "claude DECIDE: 283000" 283000 "$(num claude)"
dry claude --role route --model 'claude-opus-4-6' ROUTE desk; eq "claude, a 200000 model: the normal 233000" 233000 "$(num claude)"
has "and one line says so" "$ERR" "fleet compact: this desk's own limit of 250000 can't be used: claude-opus-4-6 has a window of 200000 and this needs 283000. It starts on the normal limit"
eq "exactly one" 1 "$(printf '%s\n' "$ERR" | grep -c "own limit of 250000 can't be used")"
dry claude --role route --model 'claude-opus-4-6[1m]' ROUTE desk; eq "the same model with [1m] holds it" 283000 "$(num claude)"
dry claude --role route --model claude-haiku-4-5-20251001 ROUTE desk; eq "a dated 200000 model is known too" 233000 "$(num claude)"
dry claude --role route --model claude-opus-5-6 ROUTE desk; eq "a 1M model holds it" 283000 "$(num claude)"
dry claude --role route --env CLAUDE_CODE_DISABLE_1M_CONTEXT=1 ROUTE desk; eq "1M switched off: the normal limit" 233000 "$(num claude)"
mkdir -p "$T/conf2" "$T/managed"; printf '{"env":{"CLAUDE_CODE_DISABLE_1M_CONTEXT":"1"}}\n' | tee "$T/conf2/settings.json" > "$T/managed/managed-settings.json"
dry claude --role route --env CLAUDE_CONFIG_DIR="$T/conf2" ROUTE desk; eq "the same in the settings of --env CLAUDE_CONFIG_DIR" 233000 "$(num claude)"
FLEET_CLAUDE_MANAGED_DIRS=$T/managed dry claude --role route ROUTE desk; eq "and in managed settings" 233000 "$(num claude)"
dry claude --role route --model opus --env ANTHROPIC_DEFAULT_OPUS_MODEL=claude-opus-4-6 ROUTE desk; eq "an alias pointed at a 200000 model" 233000 "$(num claude)"
dry codex --role route --model big ROUTE desk; eq "codex with a 500000 window: 250000" 250000 "$(num codex)"
dry codex --role route --model small ROUTE desk; eq "codex with a 272000 window: the normal 175000" 175000 "$(num codex)"
has "and it says what codex can do" "$ERR" "codex compacts small at 244800 at the latest, 90% of its window of 272000"
dry codex --role route --model new ROUTE desk; eq "codex with a window the kit can't read: the normal limit" 175000 "$(num codex)"
has "and it says so" "$ERR" "the window of new is not known here"
put '[compact]' 'route = 100000'
dry codex --role route --model new ROUTE desk; eq "a low limit is used there all the same" 100000 "$(num codex)"
put "${TWO[@]}"
printf 'model_context_window = 200_000\n' > "$CODEX_HOME/config.toml"
dry codex --role route --model big ROUTE desk; eq "a smaller window in the codex config counts" 175000 "$(num codex)"
printf 'model_context_window = 1000000\n' > "$CODEX_HOME/config.toml"
dry codex --role route --model small ROUTE desk; eq "a larger one there does not make the model larger" 175000 "$(num codex)"
dry codex --role route --model new ROUTE desk; eq "nor a model codex's list does not have" 175000 "$(num codex)"
printf 'model_auto_compact_token_limit = 190000\n' > "$CODEX_HOME/config.toml"
dry codex --role route --model big ROUTE desk; eq "the desk's entry beats the person's codex-wide limit" 250000 "$(num codex)"
dry codex --role route --model small ROUTE desk; eq "a fallback goes to the person's limit, as any lane does" 190000 "$(num codex)"
rm -f "$CODEX_HOME/config.toml"
dry agy --role route ROUTE desk "$T/prompt.txt"; eq "agy: 250000" 250000 "$(num agy)"
dry opencode --role decide DECIDE desk; eq "opencode: 250000" 250000 "$(num opencode)"
ocref=$(printf '%s\n' "$(last_export OPENCODE_CONFIG_CONTENT)" | jq -c '[.plugin[]? | arrays | select(.[1].limit?)] | last | .[0]')
mkdir -p "$T/oc"
for n in 175000 200000; do  # the installer's number now, and the one it wrote up to v1.0.14
  printf '{"plugin":[[%s,{"limit":%s}]]}\n' "$ocref" "$n" > "$T/oc/opencode.json"
  FLEET_OC_CONFIG_DIR=$T/oc dry opencode --role decide DECIDE desk; eq "opencode: the $n the installer wrote does not lower it" 250000 "$(num opencode)"
done
printf '{"plugin":[[%s,{"limit":120000}]]}\n' "$ocref" > "$T/oc/opencode.json"
FLEET_OC_CONFIG_DIR=$T/oc dry opencode --role decide DECIDE desk; eq "opencode: a limit of your own does" 120000 "$(num opencode)"
acpnum() { # KEY: what the ACP host config gives the lane for KEY
  printf '%s\n' "$OUT" | sed -n '/^## acp config/{n;p;}' | jq -r --arg k "$1" '.env[$k] // "unset"' 2>/dev/null
}
dry codex --transport acp --role route --model big ROUTE desk; has "a desk start over ACP is refused" "$ERR" "desks stay on tmux"
# a desk's name started by hand with a prompt is not
dry claude --transport acp --role route ROUTE prompt "$T/prompt.txt"; eq "ROUTE with a prompt over ACP, claude: 283000" 283000 "$(num claude)"
dry agy --transport acp --role route ROUTE prompt "$T/prompt.txt"; eq "the same on agy: 250000" 250000 "$(acpnum AGY_CLI_AUTO_COMPACT_OVERRIDE)"
dry codex --transport acp --role route --model big ROUTE prompt "$T/prompt.txt"; eq "the same on codex: 250000" 250000 "$(acpnum CODEX_CONFIG | jq -r .model_auto_compact_token_limit)"
dry codex --transport acp --model big wrk prompt "$T/prompt.txt"; eq "a codex worker over ACP: 175000" 175000 "$(acpnum CODEX_CONFIG | jq -r .model_auto_compact_token_limit)"
cxacp() { dry codex --transport acp --model big --env "CODEX_CONFIG={\"model_auto_compact_token_limit\":$1}" "${@:2}"; acpnum CODEX_CONFIG | jq -r .model_auto_compact_token_limit; }
eq "--env CODEX_CONFIG can't lift a desk above its own number" 250000 "$(cxacp 300000 --role route ROUTE prompt "$T/prompt.txt")"
eq "it can lower it" 120000 "$(cxacp 120000 --role route ROUTE prompt "$T/prompt.txt")"
eq "nor lift a worker above 200000" 200000 "$(cxacp 300000 wrk prompt "$T/prompt.txt")"
dry claude --transport acp wrk prompt "$T/prompt.txt"; eq "a claude worker over ACP: 233000" 233000 "$(num claude)"
put '[model]' 'route = "opus"' 'decide = "opus"' '' '[compact]' 'threshold = 200000' 'route = 250000' 'decide = 250000'
for d in route:ROUTE:283000 decide:DECIDE:283000 auth:AUTH:233000; do  # a box whose lanes are all at 200000, its desks on opus
  IFS=: read -r r n w <<< "$d"
  dry claude --role "$r" "$n" desk; eq "two lines under a 200000 threshold: $n" "$w" "$(num claude)"
  hasnt "and $n has no fallback line" "$ERR" "own limit of"
done
dry claude wrk prompt "$T/prompt.txt"; eq "and a worker" 233000 "$(num claude)"
put '[compact]' 'route = 90000'
dry claude --role route ROUTE desk; eq "a desk's limit can be lower than the others' too" 123000 "$(num claude)"
put '[compact]' 'threshold = 150000' 'route = 250000' '' '[compact.claude]' 'threshold = 160000'
dry claude --role route ROUTE desk; eq "the desk's entry beats [compact.claude] and [compact]" 283000 "$(num claude)"
dry claude --role decide DECIDE desk; eq "control: DECIDE, with no entry, follows [compact.claude]" 193000 "$(num claude)"

echo "== (3) everybody else, byte for byte"
same() { # LABEL CLI args...: the dry run is the same text with and without the two entries
  local label=$1 a; shift
  put '# none'; dry "$@"; a=$OUT$'\n'$ERR
  put "${TWO[@]}"; dry "$@"
  if [ -n "$(num "$1")" ] && [ "$a" = "$OUT"$'\n'"$ERR" ]; then echo "PASS same: $label ($(num "$1"))"
  else echo "FAIL same: $label"; diff <(printf '%s' "$a") <(printf '%s\n%s' "$OUT" "$ERR") | head -8 | cut -c1-300; FAILS=$((FAILS+1)); fi
}
# the start time, the port and the made-up session ids differ per run, so they are taken out
strip_ids() { sed -E 's/[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z/TIME/g; s/--port [0-9]+/--port N/g; s/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/ID/g'; }
eval "$(declare -f dry | sed 's/^dry /dry_raw /')"
dry() { dry_raw "$@"; OUT=$(printf '%s' "$OUT" | strip_ids); ERR=$(printf '%s' "$ERR" | strip_ids); }
for c in claude codex agy opencode; do same "a worker on $c" "$c" wrk prompt "$T/prompt.txt"; done
same "AUTH on claude" claude --role auth AUTH desk
same "OUTBOX on claude" claude --role outbox OUTBOX desk
same "INBOX on claude" claude --role inbox INBOX desk
same "INBOX on agy" agy --role inbox INBOX desk "$T/prompt.txt"
same "a lane of another name with ROUTE's role" claude --role route route-helper desk
same "a worker that took ROUTE's name" claude --role worker ROUTE prompt "$T/prompt.txt"
same "a desk renamed" claude --role decide DESK2 desk
export CLAUDE_CODE_AUTO_COMPACT_WINDOW=283000 FLEET_NAME=ROUTE FLEET_ROLE=route CLAUDECODE=1
same "a worker started from ROUTE's own shell" claude wrk prompt "$T/prompt.txt"
unset CLAUDE_CODE_AUTO_COMPACT_WINDOW FLEET_NAME FLEET_ROLE CLAUDECODE
for w in 090000 150k 50000; do  # what the kit takes from --env today, each as it was
  dry claude --env "CLAUDE_CODE_AUTO_COMPACT_WINDOW=$w" wrk prompt "$T/prompt.txt"; eq "a worker's --env $w still goes through" "$w" "$(num claude)"
done
put '[compact]' 'threshold = "x"' 'route = 250000'; dry claude --role inbox INBOX desk; a=$(printf '%s\n' "$ERR" | grep -c 'bad key ignored')
eq "a bad key is not reported once more for a desk (2 before #1230)" 2 "$a"

echo "== (4) planted ways round the cap"
put "${TWO[@]}"
dry claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=283000 wrk prompt "$T/prompt.txt"; eq "a worker's --env 283000 is still lowered" 233000 "$(num claude)"
dry claude --role route --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=900000 ROUTE desk; eq "--env on the desk can't lift it past the cap either" 233000 "$(num claude)"
dry claude --role route --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=150000 ROUTE desk; eq "--env can lower the desk" 150000 "$(num claude)"
printf '{"env":{"CLAUDE_CODE_AUTO_COMPACT_WINDOW":"283000"}}\n' > "$T/managed/managed-settings.json"
for l in "ROUTE desk --role route" "wrk prompt $T/prompt.txt"; do
  # shellcheck disable=SC2086  # the words are the arguments
  FLEET_CLAUDE_MANAGED_DIRS=$T/managed dry claude $l; has "managed settings of 283000 are refused for ${l%% *}" "$ERR" "lifts this lane's 200000-token compaction cap"
done
dry agy --env AGY_CLI_AUTO_COMPACT_OVERRIDE=250000 wrk prompt "$T/prompt.txt"; eq "the same on agy" 200000 "$(num agy)"
for c in claude codex agy opencode; do
  put '[compact]' 'threshold = 250000' 'route = 250000' '' "[compact.$c]" 'threshold = 260000'
  dry "$c" wrk prompt "$T/prompt.txt"
  case $c in claude) want=233000 ;; *) want=200000 ;; esac
  eq "a worker on $c: [compact] and [compact.$c] above the cap stay capped" "$want" "$(num "$c")"
done
put "${TWO[@]}"
for e in FLEET_ROLE=route FLEET_NAME=ROUTE FLEET_COMPACT_DESK=250000; do
  dry claude --env "$e" wrk prompt "$T/prompt.txt"
  n=$(num claude)
  t "--env $e makes no desk of a worker: refused, or 233000 as always" bash -c '[ "$1" = 233000 ] || { [ "$1" = unset ] && printf "%s" "$2" | grep -q "^fleet: "; }' _ "$n" "$ERR"
done
FLEET_ROLE=route FLEET_NAME=ROUTE FLEET_COMPACT_DESK=250000 dry claude wrk prompt "$T/prompt.txt"
eq "nor does the same in the caller's own environment" 233000 "$(num claude)"
eq "the module itself: a worker named like a desk, a desk's role on a worker" "" \
  "$(python3 "$LIB/fleet_compact_desk.py" limit --name ROUTE --role worker --cli claude; python3 "$LIB/fleet_compact_desk.py" limit --name w1 --role route --cli claude)"
inner() { env "$@" CLAUDE_ENV_FILE= bash -c '. "$1"; printf %s "${CLAUDE_CODE_AUTO_COMPACT_WINDOW-unset}"' _ "$LIB/claude-env.sh"; }
eq "a claude run inside the desk's shell does not take its limit over" 233000 "$(inner CLAUDE_CODE_AUTO_COMPACT_WINDOW=283000)"
eq "control: a normal window goes through as it is" 183000 "$(inner CLAUDE_CODE_AUTO_COMPACT_WINDOW=183000)"
eq "control: no window stays none" unset "$(inner -u CLAUDE_CODE_AUTO_COMPACT_WINDOW)"

echo "== (5) real starts"
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
win() { jq -r '.env.CLAUDE_CODE_AUTO_COMPACT_WINDOW' "$FLEET_STATE/launch/$1.settings.json" 2>/dev/null; }
forget() { rm -f "$T/win/ROUTE" "$T/win/DECIDE" "$T/win/INBOX" "$FLEET_STATE/launch/ROUTE.settings.json" \
  "$FLEET_STATE/launch/DECIDE.settings.json" "$FLEET_STATE/launch/INBOX.settings.json"; }
started() { # LABEL desk window: both what the settings file says and what the process got
  until_ok 80 test -s "$T/win/$2"
  eq "$1: $2's settings file" "$3" "$(win "$2")"
  eq "$1: $2's process" "$3" "$(cat "$T/win/$2" 2>/dev/null)"
}
run() { local label=$1 out rc; shift; out=$("$@" 2>&1); rc=$?; t "$label exits 0" test "$rc" = 0 || printf '    %s\n' "$out" | tail -12; }
put "${TWO[@]}"
out=$(show)
has "roles show before a start: the number set, and that it is not in use" "$out" "compact limit of ROUTE: 250000 (file); not in use yet: ROUTE has not started since this was set"
run "desks up" "$FLEET" desks up --no-proof --dir "$W" --only route,decide,inbox
started "up" ROUTE 283000; started "up" DECIDE 283000; started "up" INBOX 233000
for d in ROUTE DECIDE INBOX; do
  printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid $d).jsonl"
done
rsid=$(sid ROUTE)
forget
run "desks restart ROUTE" "$FLEET" desks restart ROUTE --no-proof --poll 0.2 --timeout 60 --wait
started "restart" ROUTE 283000
eq "restart: the same session" "$rsid" "$(sid ROUTE)"
for d in ROUTE DECIDE INBOX; do "$FLEET" stop "$d" >/dev/null 2>&1; done
forget
run "desks up --resume" "$FLEET" desks up --resume --no-proof --dir "$W" --only route,decide,inbox
started "resume" ROUTE 283000; started "resume" DECIDE 283000; started "resume" INBOX 233000
"$FLEET" stop DECIDE >/dev/null 2>&1; forget
run "reopen DECIDE" "$FLEET" reopen DECIDE --no-proof
started "reopen" DECIDE 283000
tmux -L "$FLEET_TMUX_SOCKET" kill-server >/dev/null 2>&1; forget
run "restore" "$FLEET" restore --no-proof
started "restore" ROUTE 283000; started "restore" DECIDE 283000; started "restore" INBOX 233000

echo "== (6) fleet roles show"
out=$(show)
has "ROUTE: the number in use, the CLI and since when" "$out" "compact limit of ROUTE: 250000 (file); in use: 250000 on claude"
hasnt "INBOX has no entry, so no line" "$out" "compact limit of INBOX"
eq "the same in --json" "250000 250000" "$("$FLEET" roles show --json | jq -r '.compactDesks.route | "\(.value) \(.used)"')"
put '[compact]' 'route = 240000' 'decide = 250000'
has "changed since its start: it says so" "$(show)" "compact limit of ROUTE: 240000 (file); in use: 250000 on claude"
has "with the reason" "$(show)" "it was 250000 when ROUTE last started"
cp "$FLEET_STATE/launch/ROUTE.settings.json" "$T/keep.json"  # an older kit's start: its settings file, and our record left behind
jq '.env.CLAUDE_CODE_AUTO_COMPACT_WINDOW="233000"' "$T/keep.json" > "$FLEET_STATE/launch/ROUTE.settings.json"
has "a start since by an older kit: not in use" "$(show)" "not in use: ROUTE last started without it"
cp "$T/keep.json" "$FLEET_STATE/launch/ROUTE.settings.json"
"$FLEET" stop ROUTE >/dev/null 2>&1; forget
run "a start on a 200000 model" "$FLEET" launch --no-proof --cli claude --dir "$W" --role route --model claude-opus-4-6 ROUTE desk
started "fallback" ROUTE 233000
has "fallback: show says what it really compacts at, and why" "$(show)" "in use: 167000 on claude claude-opus-4-6"
has "fallback: the reason" "$(show)" "claude-opus-4-6 has a window of 200000 and this needs 273000"
"$FLEET" stop ROUTE >/dev/null 2>&1
run "a start with a lower --env" "$FLEET" launch --no-proof --cli claude --dir "$W" --role route --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=183000 ROUTE desk
has "a lower --env shows as the number in use" "$(show)" "in use: 150000 on claude"
"$FLEET" stop ROUTE >/dev/null 2>&1
put '# none'
run "a start with the entry gone" "$FLEET" launch --no-proof --cli claude --dir "$W" --role route ROUTE desk
t "its record is gone too" test ! -e "$FLEET_STATE/launch/ROUTE.compact.json"
eq "and ROUTE is back on today's number" 233000 "$(win ROUTE)"

rec() { # WHAT...: the number and the reason a record ends on
  printf '{"asked":250000,"used":250000,"why":"","top":null,"cli":"claude","model":"","at":"x"}' > "$T/rec.json"
  python3 "$LIB/fleet_compact_desk.py" used --record "$T/rec.json" "$@"; jq -r '"\(.used) \(.why)"' "$T/rec.json"; }
eq "a window of 283000 is 250000, no reason needed" "250000 " "$(rec --window 283000)"
eq "150k is 117000" "117000 a lower limit of your own, or an --env value, applies" "$(rec --window 150k)"
eq "50000: Claude makes it 100000" "67000 a lower limit of your own, or an --env value, applies" "$(rec --window 50000)"
printf '{"env":{"CLAUDE_CODE_AUTO_COMPACT_WINDOW":"183000"}}\n' > "$T/managed/managed-settings.json"
eq "managed settings rank above the desk's" "150000 Claude's managed settings set a window of 183000" "$(FLEET_CLAUDE_MANAGED_DIRS=$T/managed rec --window 283000)"
printf '{"autoCompactWindow":183000}\n' > "$T/managed/managed-settings.json"
eq "their autoCompactWindow does not: Claude reads the variable first" "250000 " "$(FLEET_CLAUDE_MANAGED_DIRS=$T/managed rec --window 283000)"
put "${TWO[@]}"
eq "a local model: no limit, and one line" "fleet compact: this desk's own limit of 250000 can't be used: a local model has a limit of its own. It starts on the normal limit (#1230)" \
  "$(python3 "$LIB/fleet_compact_desk.py" limit --name ROUTE --role route --cli opencode --local m --record "$FLEET_STATE/launch/ROUTE.compact.json" 2>&1)"
has "and roles show says so" "$(show)" "compact limit of ROUTE: 250000 (file); not in use: a local model has a limit of its own"
rm -f "$FLEET_STATE/launch/ROUTE.compact.json"

echo "== (7) kiro: a percent of the window"
KC=$LIB/fleet_kiro_compact.py
pct() { jq -r '."compaction.autoCompactionThreshold" // "unset"' "$1/settings/cli.json" 2>/dev/null; }
kapply() { rm -rf "${T:?}/kh"; mkdir -p "$T/kh/settings"; cp "$KIRO_HOME/settings/cli.json" "$T/kh/settings/cli.json"; printf '{"asked":250000,"used":250000,"why":"","cli":"kiro","model":"","at":"x"}' > "$T/rec.json"
  ERR=$(STUB_KIRO_WINDOW=$1 python3 "$KC" apply --home "$T/kh" --bin "$FLEET_KIRO_BIN" "${@:2}" 2>&1); }
kapply 1000000 --desk-limit 250000 --desk-record "$T/rec.json"; eq "250000 of 1000000 is 25%" 25 "$(pct "$T/kh")"
kapply 200000 --desk-limit 250000 --desk-record "$T/rec.json"; eq "a 200000 window can't hold it: the normal limit, at kiro's own top" 80 "$(pct "$T/kh")"
has "and it says so" "$ERR" "this desk's own limit of 250000 can't be used"
eq "and the record has the real number" 160000 "$(jq -r .used "$T/rec.json")"
kapply 1000000 --desk-limit 267000 --desk-record "$T/rec.json"; eq "267000: whole percents only, and the record says what that is" "260000 kiro takes whole percents of the window" "$(jq -r '"\(.used) \(.why)"' "$T/rec.json")"
kapply 1000000 --desk-limit 250000 --desk-record "$T/rec.json"; mkdir -p "$T/khro"; : > "$T/khro/settings"
python3 "$KC" apply --home "$T/khro" --bin "$FLEET_KIRO_BIN" --desk-limit 250000 --desk-record "$T/rec.json" >/dev/null 2>&1
has "settings it can't write: the record has kiro's own 80%" "$(jq -r '"\(.used) \(.why)"' "$T/rec.json")" "800000 its kiro settings could not be written"
kapply 1000000; eq "without one: 175000, 17%" 17 "$(pct "$T/kh")"
put "${TWO[@]}"
"$FLEET" stop ROUTE >/dev/null 2>&1
run "a kiro ROUTE starts" "$FLEET" launch --no-proof --cli kiro --dir "$W" --role route ROUTE desk
eq "at 25% of 1000000" 25 "$(pct "$FLEET_STATE/kiro-home/ROUTE")"
run "a kiro worker starts" "$FLEET" launch --no-proof --cli kiro --dir "$W" wrk prompt "$T/prompt.txt"
eq "at today's 17%" 17 "$(pct "$FLEET_STATE/kiro-home/wrk")"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
