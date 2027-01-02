#!/usr/bin/env bash
# Tests for issues #660 and #661: fleet desks move DESK --cli C|--back|--recover. A fleet moving its standing desks from
# claude to agy: DECIDE moves to agy on a fresh session that starts on its handoff, the old claude session is kept on the
# roster row (deskMoves), --back resumes that same session, --recover brings a desk back from a move cut off half way,
# a launch that fails on the new CLI is rolled back by the runner itself, and ROUTE moves itself from its own pane with
# the relay agent (a side run of ROUTE) started again afterwards. On origin/main before #660 there is no move verb.
# Private tmux server, temp FLEET_STATE, CLI homes and config dir, stub claude and agy. Never touches the live fleet.
# DESKS_MOVE_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "$HERE/.." && pwd -P)
FLEET=${DESKS_MOVE_TEST_FLEET:-$KIT/bin/fleet}
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/dmvtest.XXXXXX")" && pwd -P)  # physical: the kit writes resolved paths (macOS /private/tmp, no //) (#732)
export FLEET_TMUX_SOCKET=dmvtest-$$
export FLEET_TMUX_SESSION=dmvs
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_SCHEDULE_SPAWN=0  # its tick, every 2 minutes, may start the relay agent of (7) before the move does
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0  # every stop here ends a stub CLI as a leftover pid after the grace: skip the idle grace (#290)
export FLEET_BG_SESSION=dmvbg
export FLEET_DESKS_RESTART_POLL=0.3
export XDG_CONFIG_HOME=$T/config XDG_DATA_HOME=$T/data FLEET_CONFIG_DIR=$T/config/fleet
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_RULES_SCOPE=lanes FC_RUN_ID=dmvtest-$$
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_ROLES_DIR FLEET_ROLES_FILE FLEET_LIFECYCLE_LOCK
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$T/cmd" \
  "$CODEX_HOME" "$KIRO_HOME/agents" "$FLEET_AGY_HOME/config/agents"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  "$FLEET" relay stop >/dev/null 2>&1
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
put_cmd() { cat > "$T/cmd/.$1.tmp" && mv "$T/cmd/.$1.tmp" "$T/cmd/$1"; }  # whole, in one step (see test_desks_restart.sh)

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude: argv per lane name, a prompt, and $T/cmd/<name> files run inside its own pane (a desk's Bash tool)
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n"
printf '> '
while :; do
  f="$T/cmd/\$n"
  if [ -f "\$f" ]; then mv "\$f" "\$f.run"; bash "\$f.run"; fi
  # a typed wake ("[fleet] message from ...") is taken like a real CLI takes a prompt: the screen is an empty prompt again
  # whole seconds: macOS bash 3.2 rejects a fractional read -t, and its error lines hide the prompt (#732)
  if IFS= read -r -t 1 _; then clear; printf '> '; fi
done
EOS
# stub agy: an idle REPL (like desks_restart_clis_common.sh); its argv goes to $T/argv/agy.<n>
cat > "$T/bin/agy" <<EOS
#!/usr/bin/env bash
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/agy.\$\$"
printf '> '
while IFS= read -r _; do clear; printf '> '; done
while :; do sleep 1; done
EOS
# stub codex: `codex queue` (the wake an outcome line sends a codex desk) exits 0 at once (#290); else an idle REPL
cat > "$T/bin/codex" <<EOS
#!/usr/bin/env bash
[ "\${1:-}" != queue ] || exit 0
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/codex.\$\$"
printf '> '
while IFS= read -r _; do clear; printf '> '; done
while :; do sleep 1; done
EOS
printf '#!/usr/bin/env bash\nexit 3\n' > "$T/bin/agy-broken"
chmod +x "$T/bin/claude" "$T/bin/agy" "$T/bin/agy-broken" "$T/bin/codex"
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_AGY_BIN=$T/bin/agy FLEET_CODEX_BIN=$T/bin/codex
R=$FLEET_STATE/roster.json
IN=$FLEET_STATE/inbox/ROUTE.jsonl
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
cli() { jq -r --arg n "$1" '.[$n].cli // ""' "$R"; }
live() { local p; p=$(pane "$1"); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
setsid() { local tmp; tmp=$(mktemp); jq --arg n "$1" --arg s "$2" '.[$n].session_id = $s' "$R" > "$tmp" && mv "$tmp" "$R"; }
transcript() { printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work on %s"}}\n' "$1" > "$FLEET_CLAUDE_HOME/projects/slug/$(sid "$1").jsonl"; }
install_agy_roles() { ( export FLEET_ROLES_DIR=$KIT/roles; . "$KIT/install/common.sh"; fc_install_agy_roles "$FLEET_AGY_HOME/config/agents" ) >/dev/null 2>&1; }
install_codex_roles() { ( export FLEET_ROLES_DIR=$KIT/roles; . "$KIT/install/common.sh"; fc_install_codex_roles ) >/dev/null 2>&1; }
uuid() { python3 -c 'import uuid; print(uuid.uuid4())'; }
# the session a real launch of that CLI records once its proof sees it (--no-proof skips that): an id on the row and
# the transcript file fleet handoff reads for it (bin/fleet-lifecycle collect_codex / agy_file)
codex_session() { # desk -> sets the row's session id and writes its rollout; prints the id
  local s; s=$(uuid); setsid "$1" "$s"; mkdir -p "$CODEX_HOME/sessions/2026/12/01"
  printf '{"type":"response_item","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"codex desk work on %s"}]}}\n' "$1" \
    > "$CODEX_HOME/sessions/2026/12/01/rollout-2026-12-01T10-00-00-$s.jsonl"; echo "$s"
}
agy_session() { # desk -> the same for agy
  local s d; s=$(uuid); setsid "$1" "$s"; d=$FLEET_AGY_HOME/antigravity-cli/brain/$s/.system_generated/logs; mkdir -p "$d"
  printf '{"type":"USER_INPUT","content":"<USER_REQUEST>agy desk work on %s</USER_REQUEST>"}\n' "$1" > "$d/transcript.jsonl"; echo "$s"
}
lastargv() { ls -t "$T/argv/$1".* 2>/dev/null | head -1; }  # newest argv file of a stub CLI
moved() { # label desk args...: run fleet desks move in the foreground, print FAIL output on a failure
  local label=$1 d=$2; shift 2
  out=$("$FLEET" desks move "$d" "$@" --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
  t "$label: the move exits 0" test "$rc" -eq 0 || { printf '    %s\n' "$out" | tail -12
    printf '    log: %s\n' "$(grep -v '^OK \|^WARN \|not in --only\|^window \|^no live' "$FLEET_STATE/log/desk-move-$d.log" 2>/dev/null | tail -25)"; }
}

out=$("$FLEET" desks up --no-proof --dir "$W" --only route,decide 2>&1); rc=$?
t "setup: desks up --only route,decide exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "setup: ROUTE and DECIDE are live on claude" bash -c 'test "$1:$2" = claude:claude' _ "$(cli ROUTE)" "$(cli DECIDE)"
for d in ROUTE DECIDE; do transcript "$d"; done
csid=$(sid DECIDE); p0=$(pane DECIDE)
t "setup: DECIDE has a claude session id" test -n "$csid"

echo "== (1) refusals: who may move, and moves that can't work stop nothing"
out=$(FLEET_ROLE=worker FLEET_NAME=w1 "$FLEET" desks move DECIDE --cli agy --no-proof 2>&1); rc=$?
t "1: a worker is refused" bash -c 'test "$1" != 0' _ "$rc"
t "1: it says only ROUTE or the human move a desk" has "$out" "only ROUTE or the human move a desk"
out=$(FLEET_ROLE=decide FLEET_NAME=DECIDE "$FLEET" desks move DECIDE --cli agy --no-proof 2>&1); rc=$?
t "1: a desk moving itself without being ROUTE is refused" has "$out" "only ROUTE or the human move a desk"
out=$("$FLEET" desks move DECIDE --cli claude --no-proof 2>&1); rc=$?
t "1: the CLI it is on now is refused" has "$out" "DECIDE is already on claude"
out=$("$FLEET" desks move DECIDE --back --no-proof 2>&1); rc=$?
t "1: --back with no earlier move is refused" has "$out" "no previous desk move"
out=$("$FLEET" desks move DECIDE --cli nope 2>&1); rc=$?
t "1: an unknown CLI is refused" has "$out" "unknown --cli nope"
out=$("$FLEET" desks move DECIDE 2>&1); rc=$?
t "1: no --cli, --back or --recover is refused" has "$out" "needs one of --cli C, --back or --recover"
out=$("$FLEET" desks move DECIDE --cli agy --no-proof --wait 2>&1); rc=$?
t "1: agy with no role install is refused before anything stops" has "$out" "role install on agy is not current"
out=$("$FLEET" desks move DECIDE --recover 2>&1); rc=$?
t "1: --recover with nothing to recover exits 0" test "$rc" -eq 0
t "1: and says so" has "$out" "OK DECIDE: no interrupted desk move"
eq "1: nothing was stopped" "$p0" "$(pane DECIDE)"

install_agy_roles
echo "== (2) --dry-run prints the plan and changes nothing"
out=$("$FLEET" desks move DECIDE --cli agy --dry-run 2>&1); rc=$?
t "2: --dry-run exits 0" test "$rc" -eq 0 || printf '    %s\n' "$out"
t "2: it names the fresh launch on agy" has "$out" "fleet desks up --only DECIDE --cli agy --moving DECIDE --handoff $FLEET_STATE/handoff (from claude session $csid"
t "2: it names the rollback" has "$out" "would stop the new pane and resume its old session $csid"
eq "2: the pane is the same" "$p0" "$(pane DECIDE)"
t "2: no move record" test ! -e "$FLEET_STATE/desks/DECIDE.move.json"

echo "== (3) DECIDE moves from claude to agy: a new agy session on its handoff, the old one kept"
out=$("$FLEET" desks move DECIDE --cli agy --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "3: the move exits 0" test "$rc" -eq 0 || printf '    %s\n' "$out" | tail -12
eq "3: the roster CLI is agy" agy "$(cli DECIDE)"
t "3: DECIDE is live on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p0"
t "3: DECIDE is live" live DECIDE
eq "3: deskMoves keeps the claude session" "claude $csid" "$(jq -r '.DECIDE.deskMoves[-1] | "\(.cli) \(.session_id)"' "$R")"
t "3: the move record is gone" test ! -e "$FLEET_STATE/desks/DECIDE.move.json"
t "3: a fresh handoff was written" test -s "$FLEET_STATE/handoff/DECIDE.md"
t "3: the agy launch starts on that handoff" grep -qF "$FLEET_STATE/handoff/DECIDE.md" "$FLEET_STATE/launch/DECIDE.txt"
t "3: the launch script runs the agy binary" grep -qF "$T/bin/agy" "$FLEET_STATE/launch/DECIDE.sh"
t "3: ROUTE hears done, claude -> agy" grep -q "desk move of DECIDE done: claude -> agy" "$IN" || sed 's/^/    inbox: /' "$IN"
t "3: the outcome line names the relay" bash -c 'grep "desk move of DECIDE done" "$1" | grep -q "relay agent"' _ "$IN"
t "3: the outcome line says how to go back" bash -c 'grep "desk move of DECIDE done" "$1" | grep -q "fleet desks move DECIDE --back"' _ "$IN"
# the stub agy never records a conversation and --no-proof skips the agy proof that writes session_id (bin/fleet
# proof_agy path), so the row has none yet: give it one, as a real agy launch would
eq "3: --no-proof left the agy session id unset" "" "$(sid DECIDE)"
asid=$(agy_session DECIDE)
t "3: desks restart keeps the CLI (the move did not break it)" bash -c '"$1" desks restart DECIDE --dry-run | grep -q "desks up --only DECIDE --resume --reopen DECIDE (session $2)"' _ "$FLEET" "$asid"

echo "== (4) --back resumes the same claude session"
p1=$(pane DECIDE)
out=$("$FLEET" desks move DECIDE --back --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "4: --back exits 0" test "$rc" -eq 0 || printf '    %s\n' "$out" | tail -12
eq "4: the roster CLI is claude again" claude "$(cli DECIDE)"
eq "4: on the old claude session" "$csid" "$(sid DECIDE)"
t "4: the claude stub was started with --resume of that session" bash -c 'awk "p {print; exit} \$0==\"--resume\" {p=1}" "$1" | grep -qx "$2"' _ "$T/argv/DECIDE" "$csid"
t "4: on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p1"
t "4: its first prompt points at the handoff of the agy session" grep -q "back on this session after fleet desks move DECIDE --back" "$T/argv/DECIDE"
eq "4: deskMoves now ends with the agy session (a second --back returns to it)" "agy $asid" "$(jq -r '.DECIDE.deskMoves[-1] | "\(.cli) \(.session_id)"' "$R")"
t "4: ROUTE hears done, agy -> claude" grep -q "desk move of DECIDE done: agy -> claude" "$IN"

echo "== (5) a launch that fails on the new CLI is rolled back to the old session by the runner"
p2=$(pane DECIDE)
out=$(FLEET_AGY_BIN=$T/bin/agy-broken "$FLEET" desks move DECIDE --cli agy --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "5: the move exits 1" test "$rc" -eq 1 || printf '    %s\n' "$out" | tail -12
eq "5: DECIDE is on claude again" claude "$(cli DECIDE)"
eq "5: on its old session" "$csid" "$(sid DECIDE)"
t "5: and live on a new pane" bash -c 'test "$1" != "$2"' _ "$(pane DECIDE)" "$p2"
t "5: DECIDE is live" live DECIDE
t "5: ROUTE hears FAILED, rolled back" grep -q "desk move of DECIDE FAILED: .*rolled back: DECIDE is on its old session $csid (claude) again" "$IN" || sed 's/^/    inbox: /' "$IN"
t "5: the move record is gone" test ! -e "$FLEET_STATE/desks/DECIDE.move.json"

echo "== (6) --recover: a runner that died after the stop leaves DECIDE down; --recover resumes its old session"
python3 "$KIT/lib/fleet_desk_move.py" record DECIDE --mode cli --to-cli agy --runner 999999 >/dev/null 2>&1
"$FLEET" stop DECIDE >/dev/null 2>&1
t "6: setup: DECIDE is down with a move record" bash -c '! "$@"' _ live DECIDE
t "6: setup: the record is there" test -s "$FLEET_STATE/desks/DECIDE.move.json"
out=$("$FLEET" desks move DECIDE --cli agy --no-proof 2>&1); rc=$?
t "6: a new move is refused while the record is there" has "$out" "run fleet desks move DECIDE --recover"
out=$("$FLEET" desks move DECIDE --recover --no-proof 2>&1); rc=$?
t "6: --recover exits 0" test "$rc" -eq 0 || printf '    %s\n' "$out" | tail -8
t "6: DECIDE is live again" live DECIDE
eq "6: on its old claude session" "claude $csid" "$(cli DECIDE) $(sid DECIDE)"
t "6: the record is gone" test ! -e "$FLEET_STATE/desks/DECIDE.move.json"
t "6: it says rolled back" has "$out" "rolled back: DECIDE is on its old session $csid (claude) again"

echo "== (C) #1230: DECIDE's own compaction limit across a move: claude holds 250000, this codex model can't, --back does again"
win() { jq -r '.env.CLAUDE_CODE_AUTO_COMPACT_WINDOW' "$FLEET_STATE/launch/DECIDE.settings.json"; }
mkdir -p "$FLEET_CONFIG_DIR"
printf '[compact]\ndecide = 250000\n' > "$FLEET_CONFIG_DIR/roles.toml"
printf '{"models":[{"slug":"small","context_window":272000}]}\n' > "$CODEX_HOME/models_cache.json"
printf 'model = "small"\n' > "$CODEX_HOME/config.toml"
install_codex_roles
t "C: setup: DECIDE restarts" "$FLEET" desks restart DECIDE --no-proof --poll 0.2 --timeout 60 --wait
eq "C: on claude: a window of 283000, so 250000" 283000 "$(win)"
moved "C: claude -> codex" DECIDE --cli codex
t "C: on codex: the normal 175000" grep -q 'model_auto_compact_token_limit=175000' "$FLEET_STATE/launch/DECIDE.sh"
show=$("$FLEET" roles show 2>&1)
t "C: roles show has the number in use" has "$show" "compact limit of DECIDE: 250000 (file); in use: 175000 on codex"
t "C: and why" has "$show" "codex compacts small at 244800 at the latest, 90% of its window of 272000"
codex_session DECIDE >/dev/null
rm -f "$FLEET_STATE/launch/DECIDE.settings.json"
moved "C: codex -> claude (--back)" DECIDE --back
eq "C: back on claude: 283000 again" 283000 "$(win)"
t "C: and roles show says 250000 in use" has "$("$FLEET" roles show 2>&1)" "compact limit of DECIDE: 250000 (file); in use: 250000 on claude"
rm -f "$FLEET_CONFIG_DIR/roles.toml" "$CODEX_HOME/models_cache.json" "$CODEX_HOME/config.toml"

echo "== (P) every pair with codex: claude -> codex -> agy -> (--back) codex -> claude"
install_codex_roles
eq "P: setup: DECIDE starts on claude, its old session" "claude $csid" "$(cli DECIDE) $(sid DECIDE)"
out=$("$FLEET" desks move DECIDE --cli codex --dry-run 2>&1)
t "P: claude -> codex --dry-run names the codex launch" has "$out" "fleet desks up --only DECIDE --cli codex --moving DECIDE"
pa=$(pane DECIDE)
moved "P: claude -> codex" DECIDE --cli codex
eq "P: claude -> codex: the roster CLI is codex" codex "$(cli DECIDE)"
t "P: claude -> codex: a new live pane" bash -c 'test "$1" != "$2"' _ "$(pane DECIDE)" "$pa"
t "P: claude -> codex: the launch passes the codex role profile" grep -q -- "-p fleet-decide" "$FLEET_STATE/launch/DECIDE.sh"
t "P: claude -> codex: it starts on the claude session's handoff" grep -qF "$FLEET_STATE/handoff/DECIDE.md" "$FLEET_STATE/launch/DECIDE.txt"
t "P: claude -> codex: the handoff was read from the claude session" grep -qF "session=$csid" "$FLEET_STATE/handoff/DECIDE.md"
t "P: claude -> codex: ROUTE hears done" grep -q "desk move of DECIDE done: claude -> codex" "$IN"
xsid=$(codex_session DECIDE)

pa=$(pane DECIDE)
moved "P: codex -> agy" DECIDE --cli agy
eq "P: codex -> agy: the roster CLI is agy" agy "$(cli DECIDE)"
t "P: codex -> agy: a new live pane" bash -c 'test "$1" != "$2"' _ "$(pane DECIDE)" "$pa"
t "P: codex -> agy: the handoff was read from the codex session" grep -qF "cli=codex role=decide" "$FLEET_STATE/handoff/DECIDE.md"
t "P: codex -> agy: the handoff carries the codex transcript" grep -qF "codex desk work on DECIDE" "$FLEET_STATE/handoff/DECIDE.md"
eq "P: codex -> agy: deskMoves keeps the codex session" "codex $xsid" "$(jq -r '.DECIDE.deskMoves[-1] | "\(.cli) \(.session_id)"' "$R")"
t "P: codex -> agy: ROUTE hears done" grep -q "desk move of DECIDE done: codex -> agy" "$IN"
gsid=$(agy_session DECIDE)

pa=$(pane DECIDE)
moved "P: agy -> codex (--back)" DECIDE --back
eq "P: agy -> codex: back on codex, the same session" "codex $xsid" "$(cli DECIDE) $(sid DECIDE)"
t "P: agy -> codex: a new live pane" bash -c 'test "$1" != "$2"' _ "$(pane DECIDE)" "$pa"
t "P: agy -> codex: the codex stub resumed that session" grep -qx -- "$xsid" "$(lastargv codex)"
t "P: agy -> codex: the handoff of the agy session it left was written" grep -qF "agy desk work on DECIDE" "$FLEET_STATE/handoff/DECIDE.md"
eq "P: agy -> codex: deskMoves ends with the agy session" "agy $gsid" "$(jq -r '.DECIDE.deskMoves[-1] | "\(.cli) \(.session_id)"' "$R")"
t "P: agy -> codex: ROUTE hears done" grep -q "desk move of DECIDE done: agy -> codex" "$IN"
t "P: agy -> codex: the return note (no --resume-prompt on codex) is in DECIDE's inbox" grep -q "back on this session after fleet desks move DECIDE --back: you ran on agy" "$FLEET_STATE/inbox/DECIDE.jsonl"

pa=$(pane DECIDE)
moved "P: codex -> claude" DECIDE --cli claude
eq "P: codex -> claude: the roster CLI is claude" claude "$(cli DECIDE)"
t "P: codex -> claude: a fresh claude session, not the first one" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(sid DECIDE)" "$csid"
t "P: codex -> claude: the claude stub was not resumed" bash -c '! grep -qx -- --resume "$1"' _ "$T/argv/DECIDE"
t "P: codex -> claude: it starts on the codex session's handoff" grep -qF "codex desk work on DECIDE" "$FLEET_STATE/handoff/DECIDE.md"
t "P: codex -> claude: a new live pane" bash -c 'test "$1" != "$2"' _ "$(pane DECIDE)" "$pa"
eq "P: codex -> claude: deskMoves keeps the codex session" "codex $xsid" "$(jq -r '.DECIDE.deskMoves[-1] | "\(.cli) \(.session_id)"' "$R")"
t "P: codex -> claude: ROUTE hears done" grep -q "desk move of DECIDE done: codex -> claude" "$IN"
out=$("$FLEET" desks move OUTBOX --cli codex --no-proof 2>&1)
t "P: OUTBOX can't move to codex" has "$out" "role outbox can't run on codex"

echo "== (7) #661: ROUTE moves itself from its own pane; the relay agent (a side run of ROUTE) starts again"
mkdir -p "$T/sec"; chmod 700 "$T/sec"
( umask 077; head -c 32 /dev/urandom | base64 > "$T/sec/key"; printf 'tok-made-up-%s\n' "$$" > "$T/sec/token" )
port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
jq -n --arg k "$T/sec/key" --arg tk "$T/sec/token" --arg e "http://127.0.0.1:$port" \
  '{self:{name:"alpha",key_file:$k},relay:{kind:"http",endpoint:$e,token_file:$tk},peers:{}}' > "$FLEET_STATE/relay.json"
out=$("$FLEET" relay start --wait 1 --bound 10m --parent ROUTE 2>&1); rc=$?
t "7: setup: the relay agent starts as a side run of ROUTE" test $rc -eq 0 || printf '    %s\n' "$out"
relay_id() { jq -r '.id // ""' "$FLEET_STATE/relay/agent/side.json" 2>/dev/null; }
t "7: setup: fleet relay ls says alive" until_ok 80 bash -c '"$1" relay ls | grep -q alive' _ "$FLEET"
s0=$(relay_id); rp0=$(pane ROUTE); rsid=$(sid ROUTE)
put_cmd ROUTE <<EOS
export FLEET_TMUX_SOCKET=$FLEET_TMUX_SOCKET FLEET_TMUX_SESSION=$FLEET_TMUX_SESSION FLEET_STATE=$FLEET_STATE
export FLEET_CLAUDE_HOME=$FLEET_CLAUDE_HOME FLEET_CLAUDE_BIN=$FLEET_CLAUDE_BIN FLEET_AGY_BIN=$FLEET_AGY_BIN FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=$FLEET_CDP_URL CDP_ARTIFACT_DIR=$CDP_ARTIFACT_DIR FLEET_STOP_WAIT=0 FLEET_BG_SESSION=$FLEET_BG_SESSION
export XDG_CONFIG_HOME=$XDG_CONFIG_HOME XDG_DATA_HOME=$XDG_DATA_HOME FLEET_CONFIG_DIR=$FLEET_CONFIG_DIR FLEET_AGY_HOME=$FLEET_AGY_HOME
export FLEET_RULES_SCOPE=lanes FLEET_ROLE=route FLEET_NAME=ROUTE
"$FLEET" desks move ROUTE --cli agy --no-proof --poll 0.3 --timeout 60 > "$T/self.out" 2>&1
echo \$? > "$T/self.rc"
EOS
t "7: the command in ROUTE's pane returns" until_ok 120 test -s "$T/self.rc"
eq "7: it exits 0" 0 "$(cat "$T/self.rc" 2>/dev/null)"
t "7: it queued the move in the fleet-bg session" grep -q "OK move of ROUTE queued in tmux session $FLEET_BG_SESSION" "$T/self.out" || sed 's/^/    out: /' "$T/self.out"
t "7: it tells ROUTE to end its turn" grep -q "You are ROUTE: end your turn now so the move can start" "$T/self.out"
t "7: ROUTE comes back on agy" until_ok 240 bash -c 'test "$(jq -r .ROUTE.cli "$1")" = agy' _ "$R"
t "7: ROUTE hears done" until_ok 120 grep -q "desk move of ROUTE done: claude -> agy" "$IN" || sed 's/^/    log: /' "$FLEET_STATE/log/desk-move-ROUTE.log"
t "7: ROUTE is live on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane ROUTE)" "$rp0"
eq "7: deskMoves keeps ROUTE's claude session" "claude $rsid" "$(jq -r '.ROUTE.deskMoves[-1] | "\(.cli) \(.session_id)"' "$R")"
t "7: the old relay side run was stopped with the pane" grep -q "stopped 1 side run of ROUTE ($s0)" "$FLEET_STATE/log/desk-move-ROUTE.log"
t "7: the relay agent is alive again" until_ok 80 bash -c '"$1" relay ls | grep -q alive' _ "$FLEET" || "$FLEET" relay ls | sed 's/^/    /'
t "7: on a new side run" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(relay_id)" "$s0"
t "7: under ROUTE" bash -c 'jq -r --arg i "$1" "select(.id == \$i) | .parent" "$2" | tail -1 | grep -qx ROUTE' _ "$(relay_id)" "$FLEET_STATE/sides.jsonl"
t "7: the outcome line says the relay agent was started again" bash -c 'grep "desk move of ROUTE done" "$1" | grep -q "relay agent stopped with the old pane and was started again"' _ "$IN" || grep "desk move of ROUTE" "$IN" | tail -1 | cut -c1-600 | sed 's/^/    inbox: /'

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
