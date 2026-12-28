#!/usr/bin/env bash
# Lean tools, part 6 (#1161): a tool that was added reaches a running lane. The lane is closed at a safe moment and opened
# again on its own session, a check looks, and only then the lane is told. Real launches, parks and reopens in the test's
# own tmux, with a stub CLI that writes the status file and the transcript a real one does.
#  (1) a busy lane is never closed  (2) who has agreed  (3) several adds, one reopen  (4) refused before anything is closed
#  (5) a tool that isn't there, a failed reopen, three tries  (6) killed at every step, finished by tick and by restore
#  (7) cost mode  (8) a deny on the way  (9) a paused fleet, a goal that runs again  (10) Codex  (11) OpenCode's live add
# TOOLS_APPLY_TEST_KIT runs another tree. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset SLASH_COMMAND_TOOL_CHAR_BUDGET ENABLE_CLAUDEAI_MCP_SERVERS CLAUDE_CODE_DISABLE_ARTIFACT CLAUDE_CONFIG_DIR TMUX TMUX_PANE
unset OPENCODE_CONFIG_CONTENT CODEX_CONFIG
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "${TOOLS_APPLY_TEST_KIT:-$HERE/..}" && pwd -P)
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/toolsapply.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
SOCK=toolsapply-$$
export FLEET_TMUX_SOCKET=$SOCK FLEET_TMUX_SESSION=toolsapply
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude-home FLEET_CLAUDE_MANAGED_DIRS=$T/managed
export FLEET_ROLES_FILE=$T/config/roles.toml FLEET_CLAUDE_JSON=$T/claude.json
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro XDG_CONFIG_HOME=$T/xdg FLEET_AGY_HOME=$T/agy
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=0 FLEET_GOAL_REARM_SPAWN=0 FLEET_TOOLS_APPLY_SPAWN=0 FLEET_WAKE_QUIET=0 FLEET_PANE_RETRY=0
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$T/managed" "$CODEX_HOME" "$KIRO_HOME" \
  "$XDG_CONFIG_HOME" "$T/work" "$T/bin" "$T/run"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

R=$FLEET_STATE/roster.json W=$T/work FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); return 1; fi; }
has() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "PASS $1"; else echo "FAIL $1 (no '$3' in: $2)"; FAILS=$((FAILS+1)); fi; }
hasnt() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "FAIL $1 ('$3' is in: $2)"; FAILS=$((FAILS+1)); else echo "PASS $1"; fi; }
waitfor() { local i; for i in $(seq 1 600); do "$@" >/dev/null 2>&1 && return 0; sleep 0.1; done; return 1; }
ctl=$(FAILS=0; eq "inner" a b; has inner2 abc x; hasnt inner3 abc b; echo "inner_fails=$FAILS")
eq "control: a failing check prints FAIL and counts it" "inner_fails=3" "$(printf '%s\n' "$ctl" | tail -1)"

# The stub for claude and codex: an idle prompt, and for claude the status file and a transcript with one old turn
cat > "$T/bin/cli" <<STUB
#!/usr/bin/env bash
case \${1:-} in --version|debug|auth) exit 0 ;; sandbox|features|mcp) exit 64 ;; esac
d=$T/run/\${RUN_AS:-\$FLEET_NAME}; mkdir -p "\$d"; echo \$\$ > "\$d/up"; printf '%s\n' "\$*" >> "\$d/starts"
sid=; p=; for a in "\$@"; do case \$p in --session-id|--resume) sid=\$a ;; esac; p=\$a; done
if [ -n "\$sid" ]; then
  mkdir -p "$T/claude-home/sessions"
  printf '{"pid":%s,"sessionId":"%s","status":"%s","statusUpdatedAt":%s000}\n' \$\$ "\$sid" "\$(cat "\$d/status" 2>/dev/null || echo idle)" "\$(date +%s)" > "$T/claude-home/sessions/\$\$.json"
  f=$T/claude-home/projects/slug/\$sid.jsonl
  [ -s "\$f" ] || printf '{"type":"user","timestamp":"2026-01-01T00:00:00.000Z","sessionId":"%s","message":{"role":"user","content":"start"}}\n' "\$sid" > "\$f"
fi
while :; do
  if [ -f "\$d/cmd" ]; then
    mv "\$d/cmd" "\$d/doing"; bash "\$d/doing" > "\$d/out.tmp" 2>&1 < /dev/null; echo "rc=\$?" >> "\$d/out.tmp"; mv "\$d/out.tmp" "\$d/out"
  fi
  sleep 0.05
done &
trap 'kill \$!' EXIT
stty -icanon  # a terminal in line mode cuts a long /goal at about 1000 characters
while printf '\n\xe2\x9d\xaf ' && IFS= read -r l; do printf '%s\n' "\$l" >> "\$d/typed"; done
STUB
chmod +x "$T/bin/cli"
export FLEET_CLAUDE_BIN=$T/bin/cli FLEET_CODEX_BIN=$T/bin/cli
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin  # without it no OpenCode lane starts
for c in kiro opencode agy; do export "FLEET_$(printf '%s' "$c" | tr a-z A-Z)_BIN=$HERE/stubs/$c"; done
# A tmux in front of the real one, not the kit's own guard: it counts the windows, and a file makes the next one fail
# ($T/fail holds how many), or ends the start and the run above it with KILL, before ($T/cut-before) or after ($T/cut-after)
REAL_TMUX=$(which -a tmux | grep -v '/pr-shim/' | head -1)
cat > "$T/bin/tmux" <<STUB
#!/usr/bin/env bash
cut_all() { # every process from this one's parent up to the run itself
  local p=\$PPID c n list=
  while [ "\${p:-1}" -gt 1 ]; do
    c=\$(ps -o command= -p "\$p"); n=\$(ps -o ppid= -p "\$p" | tr -d ' '); list="\$list \$p"
    case \$c in *fleet_tools_apply.py*" run "*) echo cut > "$T/was-cut"; kill -9 \$list; exit 1 ;; esac
    p=\$n
  done
}
case " \$* " in *" new-window "*)
  echo x >> "$T/windows"
  n=\$(cat "$T/fail" 2>/dev/null || echo 0)
  if [ "\$n" -gt 0 ]; then echo \$((n-1)) > "$T/fail"; echo "no new window (test)" >&2; exit 1; fi
  if [ -f "$T/cut-before" ]; then rm -f "${T:?}/cut-before"; cut_all; fi
  if [ -f "$T/cut-after" ]; then rm -f "${T:?}/cut-after"; "$REAL_TMUX" "\$@" > /dev/null; cut_all; fi ;;
esac
exec "$REAL_TMUX" "\$@"
STUB
chmod +x "$T/bin/tmux"; export PATH=$T/bin:$PATH

# a message's reopen runs $FLEET_BIN; a stub CLI has no session to prove
printf '#!/usr/bin/env bash\n[ "${1:-}" != reopen ] || set -- "$@" --no-proof\nexec "%s" "$@"\n' "$FLEET" > "$T/bin/fleet-noproof"
chmod +x "$T/bin/fleet-noproof"; export FLEET_BIN=$T/bin/fleet-noproof

hand() { # LANE command: hand it over without waiting
  mkdir -p "$T/run/$1"; rm -f "$T/run/$1/out"
  printf 'export FLEET_GOAL_REARM_SPAWN=0 FLEET_TOOLS_APPLY_SPAWN=0 FLEET_BIN="%s"\nfleet() { "%s" "$@"; }\ncd "%s"\n%s\n' "$FLEET_BIN" "$FLEET" "$W" "$2" > "$T/run/$1/cmd.new"
  mv "$T/run/$1/cmd.new" "$T/run/$1/cmd"
}
take() { waitfor test -f "$T/run/$1/out" || { OUT="no answer from $1"; RC=timeout; return; }
  OUT=$(sed '$d' "$T/run/$1/out"); RC=$(sed -n '$s/^rc=//p' "$T/run/$1/out"); }
in_() { hand "$1" "$2"; take "$1"; }
row() { jq -c --arg n "$1" ".[\$n]$2" "$R"; }
edit() { jq "$@" "$R" > "$T/r.new" && cp "$T/r.new" "$R"; }
lastmsg() { jq -rs 'last.text // ""' "$FLEET_STATE/inbox/$1.jsonl" 2>/dev/null; }
lastfrom() { jq -rs 'last.from // ""' "$FLEET_STATE/inbox/$1.jsonl" 2>/dev/null; }
count() { cat "$FLEET_STATE/inbox/$1.jsonl" 2>/dev/null | grep -c .; }
rearms() { cat "$FLEET_STATE"/log/*.log "$FLEET_STATE"/*.log 2>/dev/null | grep -c "goal-rearm $1: would start"; }
idof() { printf '%s' "$OUT" | grep -o 'T[0-9][0-9]*' | head -1; }
APPLY=$KIT/lib/fleet_tools_apply.py
run_() { OUT=$(python3 "$APPLY" run "$1" 2>&1); RC=$?; }  # one run of the code, in the foreground
die_at() { OUT=$(FLEET_TOOLS_APPLY_DIE=$1 python3 "$APPLY" run "$2" 2>&1); RC=$?; }
windows() { cat "$T/windows" 2>/dev/null | grep -c .; }
sid() { row "$1" .session_id | tr -d '"'; }
step() { row "$1" '.toolsPending.step // "none"' | tr -d '"'; }
state_() { row "$1" ".tools.asks[] | select(.id == \"$2\") | .state" | tr -d '"'; }
status_() { # LANE status: what the CLI's own status file says
  local f; f=$FLEET_CLAUDE_HOME/sessions/$(cat "$T/run/$1/up").json
  jq --arg s "$2" --argjson at "$(date +%s)000" '.status = $s | .statusUpdatedAt = $at' "$f" > "$T/s.new" && cp "$T/s.new" "$f"; }
turn_() { printf '{"type":"user","timestamp":"%s","message":{"role":"user","content":"%s"}}\n' "$(date -u +%Y-%m-%dT%H:%M:%S.999Z)" "$2" \
  >> "$FLEET_CLAUDE_HOME/projects/slug/$(sid "$1").jsonl"; }
wait_on() { OUT=$(FLEET_NAME=$1 "$KIT/bin/fleet-goal" wait "$T/$1.goal.json" --on ROUTE --reason "$2" 2>&1); RC=$?; }
ready() { waitfor test -s "$FLEET_CLAUDE_HOME/sessions/$(cat "$T/run/$1/up").json"; }
prompt_() { waitfor sh -c 'tmux -L "$0" capture-pane -p -t "$1" | grep -q "❯"' "$SOCK" "$(row "$1" .pane | tr -d '"')"; }
said() { jq -r .text "$FLEET_STATE/inbox/$1.jsonl" 2>/dev/null | grep -cF -- "$2"; }  # how many messages to $1 hold $2
# the lane as if nothing was ever added: what its last start left out is out again, no ask, no add, no wait
OUT0=
again() { edit --arg n "$1" --argjson o "$OUT0" '.[$n].tools.adds = [] | .[$n].tools.asks = [] | .[$n].tools.out = $o | .[$n].toolsPending = null'
  rm -f "${FLEET_STATE:?}/goal-wait/${1:?}.json" "${FLEET_STATE:?}/goal-wait/.${1:?}.owed" "${T:?}/windows" "${T:?}/was-cut"
  rm -f "${FLEET_STATE:?}/inbox/${1:?}.jsonl" "${FLEET_STATE:?}/inbox/ROUTE.jsonl"; ready "$1"; prompt_ "$1"; }
ask_() { in_ "$1" "fleet tools ask $2 --why 'for the work'"; ID=$(idof); }
add_() { in_ ROUTE "fleet tools add $*"; }

jq -n '{mcpServers:{usersrv:{command:"x"}, denied:{command:"x"}, "cdp-toolkit":{command:"x"}}}' > "$FLEET_CLAUDE_JSON"
printf '[mcp_servers.usersrv]\ncommand = "x"\n[mcp_servers.denied]\ncommand = "x"\n[mcp_servers.offsrv]\ncommand = "x"\nenabled = false\n' > "$CODEX_HOME/config.toml"
printf '[mcp_deny]\nworker = ["denied"]\n' > "$FLEET_ROLES_FILE"
printf 'Do the thing.\n' > "$T/p.txt"

A=TPA$$ C=TPC$$ X=TPX$$ O=TPO$$ U=TPU$$  # lane names no other test file uses
start() { OUT=$("$FLEET" launch --no-proof --dir "$W" "$@" 2>&1); RC=$?; }
start --cli claude --role route ROUTE prompt "$T/p.txt"; eq "ROUTE runs" 0 "$RC" || printf '%s\n' "$OUT"
start --cli claude --role decide DECIDE prompt "$T/p.txt"; eq "DECIDE runs" 0 "$RC" || printf '%s\n' "$OUT"
for n in $A $C $X; do
  "$KIT/bin/fleet-goal" new "$T/$n.goal.json" --goal "the work of $n" --report-to ROUTE >/dev/null
  "$KIT/bin/fleet-goal" condition "$T/$n.goal.json" > "$T/$n.cond"
done
start --cli claude --tools base "$A" goal "$T/$A.cond"; eq "a Claude lane with base runs" 0 "$RC" || printf '%s\n' "$OUT"
start --cli claude --tools base "$X" goal "$T/$X.cond"; eq "a second one" 0 "$RC"
start --cli codex --tools base "$C" prompt "$T/p.txt"; eq "a Codex lane with base runs" 0 "$RC" || printf '%s\n' "$OUT"
tmux -L "$SOCK" new-window -d -t "=toolsapply:" -n human -e FLEET_NAME= -e FLEET_ROLE= -e FLEET_SIDE= -e RUN_AS=human \
  -e "FLEET_STATE=$FLEET_STATE" -e FLEET_GOAL_REARM_SPAWN=0 "$T/bin/cli"
for n in ROUTE DECIDE $A $C $X human; do t "$n's pane takes commands" waitfor test -s "$T/run/$n/up"; done
OUT0=$(row "$A" .tools.out); ready "$A"; prompt_ "$A"
S=$(sid "$A")

# ---- (1) a busy lane is never closed
ask_ "$A" web; status_ "$A" busy
add_ "$A" web; eq "ROUTE adds web to a lane in a turn" 0 "$RC"
has "ROUTE reads: on its way" "$OUT" "It is on its way, not there yet"; hasnt "and never Added" "$OUT" "Added"
eq "the ask has a state of its own" coming "$(state_ "$A" "$ID")"
eq "the lane has heard nothing yet" 0 "$(count "$A")"
in_ "$A" "fleet tools"; has "its own list says the same" "$OUT" "approved, on its way, not there yet: web"
hasnt "and isn't open to answer" "$OUT" "web, open"
in_ "$A" 'fleet tools ask web --why x'; has "a second ask too" "$OUT" "approved, on its way, not there yet"
rm -f "${T:?}/windows"
for st in busy waiting; do
  status_ "$A" $st; run_ "$A"; eq "status $st: not closed" "1 waiting 0" "$RC $(step "$A") $(windows)"; has "and why ($st)" "$OUT" "WAIT $A: "
done
add_ "$A" web --now; eq "--now is taken" "0 true" "$RC $(row "$A" .toolsPending.now)"
for st in busy waiting; do status_ "$A" $st; run_ "$A"; eq "--now never ends a turn ($st)" "1 waiting 0" "$RC $(step "$A") $(windows)"; done
eq "no try was used up" 0 "$(row "$A" .toolsPending.tries)"
mv "$FLEET_CLAUDE_HOME/sessions" "$T/sessions.away"; run_ "$A"; eq "a status that can't be read: not closed" "1 0" "$RC $(windows)"
mv "$T/sessions.away" "$FLEET_CLAUDE_HOME/sessions"
# the turn begins after the first look: the park looks again right before it closes
status_ "$A" idle
status_ "$A" busy
OUT=$(FLEET_PARK_TOOLS_ADD=1 FLEET_PARK_REOPENS=1 "$KIT/bin/fleet-lifecycle" park "$A" --no-compact --force 2>&1); RC=$?
eq "a park for a tool looks again right before it closes" "75 live" "$RC $(row "$A" .status | tr -d '"')"
t "the lane still runs" kill -0 "$(cat "$T/run/$A/up")"
t "and is not marked as closing" test ! -e "$FLEET_STATE/parking/$A"
status_ "$A" idle; run_ "$A"; eq "the turn is over: closed, opened, told" "0 none 1" "$RC $(step "$A") $(windows)" || printf '%s\n' "$OUT"
eq "on its own session" "$S" "$(sid "$A")"
hasnt "the new start has the tool" "$(tail -1 "$T/run/$A/starts")" "WebSearch"
has "control: what it wasn't given is still off" "$(tail -1 "$T/run/$A/starts")" "Agent"
eq "the lane is told once" "1 1" "$(count "$A") $(said "$A" "Added: web. Try it now, even if it failed before")"
eq "in ROUTE's name, for this ask" "ROUTE 1" "$(lastfrom "$A") $(said "$A" "This answers $ID only")"
eq "the ask is approved now" approved "$(state_ "$A" "$ID")"

# ---- (2) who has agreed: its own wait, for this ask, and no turn since
again "$A"; ask_ "$A" web; add_ "$A" web; status_ "$A" shell; run_ "$A"
eq "a background command and no agreement: not closed" "1 0" "$RC $(windows)"; has "says so" "$OUT" "background command"
wait_on "$A" "PUBLISH GO"; run_ "$A"; eq "a wait for something else is no agreement" "1 0" "$RC $(windows)"
wait_on "$A" "tools ${ID}9"; run_ "$A"; eq "nor is one for an ask with a longer number" "1 0" "$RC $(windows)"
wait_on "$A" "tools $ID"; turn_ "$A" "look at the PR"; run_ "$A"
eq "woken for something else since: it has not agreed" "1 0" "$RC $(windows)"; has "says so" "$OUT" "a new turn since its wait began"
f=$FLEET_CLAUDE_HOME/projects/slug/$(sid "$A").jsonl; sed -i.bak '$d' "$f"
mv "$f" "$f.away"; run_ "$A"; eq "a transcript that can't be read: it has not agreed" "1 0" "$RC $(windows)"; mv "$f.away" "$f"
mv "$FLEET_STATE/goal-wait/$A.json" "$T/w.json"; run_ "$A"; eq "a hold in the goal file without its live wait is not enough" "1 0" "$RC $(windows)"
mv "$T/w.json" "$FLEET_STATE/goal-wait/$A.json"
run_ "$A"; eq "it waits for this ask: closed, background command and all" "0 none 1 $S" "$RC $(step "$A") $(windows) $(sid "$A")" || printf '%s\n' "$OUT"
eq "and its goal is armed again" 1 "$(rearms "$A")"
again "$A"; add_ "$A" web; status_ "$A" shell; add_ "$A" web --now; run_ "$A"
eq "--now ends a background command" "0 none 1" "$RC $(step "$A") $(windows)" || printf '%s\n' "$OUT"

# ---- (3) several adds, one reopen
again "$A"; ask_ "$A" web; I1=$ID; ask_ "$A" agents; I2=$ID; status_ "$A" busy
add_ "$A" web; add_ "$A" agents; status_ "$A" idle; run_ "$A"
eq "two adds, one reopen, one message" "0 1 1" "$RC $(windows) $(count "$A")"
has "it names both" "$(lastmsg "$A")" "$I1 and $I2 approved"
eq "both are approved" "approved approved" "$(state_ "$A" "$I1") $(state_ "$A" "$I2")"
run_ "$A"; eq "another run does nothing" "0 1 1" "$RC $(windows) $(count "$A")"

# ---- (4) what can refuse does so before anything is closed
refused() { # label needle
  eq "$1: refused" 1 "$RC"; has "$1: why" "$OUT" "$2"; eq "$1: nothing changed" "[] none 0" "$(row "$A" .tools.adds) $(step "$A") $(windows)"; }
again "$A"
edit --arg n "$A" '.[$n].needs = "desktop"'; add_ "$A" web; refused "a desktop lane" "fresh lane"
edit --arg n "$A" '.[$n].needs = null | .[$n].session_id = null'; add_ "$A" web; refused "a lane with no session" "no session id"
edit --arg n "$A" --arg s "$S" '.[$n].session_id = $s'
"$FLEET" pause --wait 0 --no-tell >/dev/null 2>&1; add_ "$A" web; refused "a paused fleet" "paused"; "$FLEET" resume >/dev/null 2>&1
cp "$FLEET_ROLES_FILE" "$T/roles.keep"; printf '[mcp_deny]\nworker = "denied"\n' > "$FLEET_ROLES_FILE"
add_ "$A" web; refused "an [mcp_deny] that can't be read" "mcp_deny"; cp "$T/roles.keep" "$FLEET_ROLES_FILE"
add_ "$A" web; "$FLEET" pause --wait 0 --no-tell >/dev/null 2>&1; run_ "$A"
eq "a pause after the add: nothing is closed, no try used" "1 0 0" "$RC $(windows) $(row "$A" .toolsPending.tries)"; has "says so" "$OUT" "paused"
"$FLEET" resume >/dev/null 2>&1
printf '[mcp_deny]\nworker = "denied"\n' > "$FLEET_ROLES_FILE"; run_ "$A"
eq "so does a roles.toml that broke since" "1 0 0" "$RC $(windows) $(row "$A" .toolsPending.tries)"; cp "$T/roles.keep" "$FLEET_ROLES_FILE"
again "$A"; add_ "$A" mcp:usersrv; printf '[mcp_deny]\nworker = ["denied", "usersrv"]\n' > "$FLEET_ROLES_FILE"; run_ "$A"
eq "a server blocked since the add: never closed for it, never given" "0 [] none" "$(windows) $(row "$A" .tools.adds) $(step "$A")"
has "ROUTE hears why" "$(lastmsg ROUTE)" "[mcp_deny]"; cp "$T/roles.keep" "$FLEET_ROLES_FILE"

# ---- (5) a tool that isn't there, a reopen that fails, three tries
again "$A"; ask_ "$A" mcp:usersrv; add_ "$A" mcp:usersrv
cp "$FLEET_CLAUDE_JSON" "$T/claude.keep"; jq 'del(.mcpServers.usersrv)' "$T/claude.keep" > "$FLEET_CLAUDE_JSON"
run_ "$A"; eq "its server is gone after the reopen: the ask is open again" "open [] none" "$(state_ "$A" "$ID") $(row "$A" .tools.adds) $(step "$A")"
eq "the lane never reads Added" 0 "$(said "$A" Added)"; has "ROUTE hears why" "$(lastmsg ROUTE)" "Not added: mcp:usersrv for $A ($ID). Why:"
eq "the lane runs, on its session" "live $S" "$(row "$A" .status | tr -d '"') $(sid "$A")"
cp "$T/claude.keep" "$FLEET_CLAUDE_JSON"
again "$A"; ask_ "$A" web; add_ "$A" web; echo 1 > "$T/fail"; run_ "$A"
eq "the reopen fails: it runs again with the tools it had" "live $S open [] none" "$(row "$A" .status | tr -d '"') $(sid "$A") $(state_ "$A" "$ID") $(row "$A" .tools.adds) $(step "$A")"
has "the old set" "$(tail -1 "$T/run/$A/starts")" "WebSearch"; eq "never Added" 0 "$(said "$A" Added)"
eq "ROUTE hears once, DECIDE isn't needed" "1 0" "$(said ROUTE "Not added: web") $(said DECIDE "Not added: web for $A ($ID)")"
again "$A"; ask_ "$A" web; add_ "$A" web; echo 99 > "$T/fail"
for i in 1 2 3 4 5 6; do run_ "$A"; done
eq "no window opens at all: three tries, then it stops" "none open" "$(step "$A") $(state_ "$A" "$ID")"
eq "one with the tool, three without" 4 "$(windows)"
eq "ROUTE and DECIDE hear once" "1 1" "$(said ROUTE "Not added: web for $A ($ID)") $(said DECIDE "Not added: web for $A ($ID)")"
has "and that it is down" "$(lastmsg DECIDE)" "NOT RUNNING"
echo 0 > "$T/fail"; "$FLEET_BIN" reopen "$A" >/dev/null 2>&1; eq "a plain reopen brings the lane back" live "$(row "$A" .status | tr -d '"')"
again "$A"; ask_ "$A" web; add_ "$A" web
for i in 1 2 3; do die_at opening "$A"; done; run_ "$A"
eq "cut off three times on the way: the old set, and both desks hear" "live open 1 1" "$(row "$A" .status | tr -d '"') $(state_ "$A" "$ID") $(said ROUTE "Not added: web for $A ($ID)") $(said DECIDE "tries to open it with the tool were cut off")"

# ---- (6) killed at every step; the 2-minute job, then restore, finds it: finished once, told once
job() { FLEET_TOOLS_APPLY_SPAWN=1 "$FLEET" tick --hooks-only > "$T/tick.out" 2>&1; waitfor sh -c '[ "$(jq -r --arg n "$1" ".[\$n].toolsPending.step // \"none\"" "$0")" = none ]' "$R" "$A"; }
restore_() { "$FLEET" restore --no-proof > "$T/restore.out" 2>&1; }
for by in job restore_; do
  for at in closing parked opening cut-before cut-after reopened looked told; do
    again "$A"; ask_ "$A" web; add_ "$A" web; wait_on "$A" "tools $ID"; r0=$(rearms "$A")
    case $at in
      cut-*) touch "$T/$at"; (python3 "$APPLY" run "$A") > "$T/cut.out" 2>&1; t "$by, $at: control, it was cut" test -s "$T/was-cut" ;;
      *) die_at "$at" "$A"; eq "$by, $at: control, it was killed" 137 "$RC" ;;
    esac
    hasnt "$by, $at: no text says it is done" "$(row "$A" .toolsPending)" '"step":null'
    [ "$at" = told ] || eq "$by, $at: nothing says Added yet" 0 "$(said "$A" Added)"
    $by || true
    eq "$by, $at: finished, on its session" "none live $S approved" "$(step "$A") $(row "$A" .status | tr -d '"') $(sid "$A") $(state_ "$A" "$ID")" || cat "$T/tick.out" "$T/restore.out" "$FLEET_STATE/log/tools-apply.log" 2>/dev/null | tail -20
    eq "$by, $at: told once" 1 "$(said "$A" "Added: web")"
    case $at in cut-*) n=2 ;; *) n=1 ;; esac
    eq "$by, $at: opened as often as needed" "$n" "$(windows)"
    eq "$by, $at: one pane is the lane's" 1 "$(tmux -L "$SOCK" list-panes -a -F '#{pane_start_command}' | grep -cF "launch/$A.sh")"
    ready "$A"; t "$by, $at: its goal is armed again" test "$(rearms "$A")" -gt "$r0"
  done
done

again "$A"; ask_ "$A" web; add_ "$A" web; wait_on "$A" "tools $ID"; die_at closing "$A"; status_ "$A" busy
restore_; eq "restore, killed before the close and busy since: left alone, and restore doesn't fail over it" "0 waiting 0" "$? $(step "$A") $(windows)"
has "it says so" "$(cat "$T/restore.out")" "OK $A runs; its new tool comes later"
status_ "$A" idle; run_ "$A"; eq "and it goes on" none "$(step "$A")"

again "$A"; ask_ "$A" web; add_ "$A" web; wait_on "$A" "tools $ID"; die_at looked "$A"; add_ "$A" agents
eq "an add while the lane is about to be told: taken" 0 "$RC"; has "its own list has it on its way" "$("$FLEET" tools "$A")" "not there yet: agents"
run_ "$A"; eq "the lane hears only of the one that was seen" "1 0" "$(said "$A" "Added: web. ") $(said "$A" agents)"
eq "the other waits for the next reopen" '["waiting",["agents"]]' "$(row "$A" '.toolsPending | [.step,.names]')"
rm -f "${FLEET_STATE:?}/inbox/${A:?}.jsonl"; ready "$A"; prompt_ "$A"; run_ "$A"  # as if it had read that message
eq "which brings it, and then it is told" "none 0 1" "$(step "$A") $(said "$A" "Added: web") $(said "$A" "Added: agents. ")" || printf '%s\n' "$OUT"

# a lane that went down after the look, with nothing but a tool that didn't come left to tell: restore brings the lane back
# too, and says so only when it runs
gone_() { # step closed: as a run leaves the row that was killed there; and the lane's pane is gone
  edit --arg n "$A" --arg s "$1" --argjson c "$2" '.[$n].tools.adds = [] | .[$n].toolsPending |= (. + {step: $s, names: [], ids: [], missing: ["web"],
    missingIds: [], failed: "its last start left it out", closed: $c, tries: 0})'
  tmux -L "$SOCK" kill-pane -t "$(row "$A" .pane | tr -d '"')"; }
for c in true false; do
  again "$A"; add_ "$A" web; gone_ telling $c; FLEET_RESTORE_WAS_LIVE=$A restore_
  eq "restore, down before ROUTE heard that a tool didn't come (closed for it: $c): the lane runs again" "0 none 1 1" "$? $(step "$A") $(windows) $(said ROUTE "Not added: web")" || cat "$T/restore.out"
  has "and it says so" "$(cat "$T/restore.out")" "OK restored $A"
done
again "$A"; add_ "$A" web; gone_ telling false; restore_
eq "control: a dead lane that restore wouldn't open anyway stays down" "0 none 0" "$? $(step "$A") $(windows)"
has "and restore gives its own reason" "$(cat "$T/restore.out")" "OK $A: its new tool is settled; not opened again (goal "
again "$A"; add_ "$A" web; gone_ back true; echo 9 > "$T/fail"; restore_
eq "restore, and no start works: a failure, not a success" "0 none" "$(grep -c "OK restored $A" "$T/restore.out") $(step "$A")"
has "it says which lane" "$(cat "$T/restore.out")" "FAIL $A not restored"; has "ROUTE hears it" "$(lastmsg ROUTE)" "It is NOT RUNNING"
rm -f "${T:?}/fail"; restore_
eq "a second restore opens it, though its add is over" "0 live $S yes" "$? $(row "$A" .status | tr -d '"') $(sid "$A") $(python3 "$APPLY" up "$A" && echo yes)" || cat "$T/restore.out"
edit --arg n "$A" '.[$n].restorePending = true'; tmux -L "$SOCK" kill-pane -t "$(row "$A" .pane | tr -d '"')"
"$FLEET" reopen "$A" --no-proof >/dev/null 2>&1; eq "opened by hand after a failed restore: no later restore owes it a start" "null yes" "$(row "$A" .restorePending) $(python3 "$APPLY" up "$A" && echo yes)"
again "$A"; ask_ "$A" web; add_ "$A" web; "$FLEET" park "$A" --no-compact --force >/dev/null 2>&1
OUT=$("$FLEET" retire "$A" --why "not needed" --force 2>&1); eq "a lane is retired with an add on its way" 0 "$?" || printf '%s\n' "$OUT"
job; eq "the 2-minute job ends that add: its ask is over, nothing is opened" "none approved 0 0" "$(step "$A") $(state_ "$A" "$ID") $(windows) $(said ROUTE "Not added")"
"$FLEET" reopen "$A" --no-proof >/dev/null 2>&1; eq "the lane is back for the rest" "live $S" "$(row "$A" .status | tr -d '"') $(sid "$A")"
# retired and opened again before that job, by a start that could not bring the tool: the add goes on as the lane's own
CJ=$FLEET_CLAUDE_JSON
nosrv() { cp "$CJ" "$T/claude.json.was"; jq 'del(.mcpServers.usersrv)' "$T/claude.json.was" > "$CJ"; }
srv() { cp "$T/claude.json.was" "$CJ"; }
hooks_() { FLEET_TOOLS_APPLY_SPAWN=1 "$FLEET" tick --hooks-only > "$T/tick.out" 2>&1; }
own() { row "$A" '| .toolsPending.laneId == .laneId'; }
late() { # how it stands after the tick that takes the add over
  again "$A"; ask_ "$A" mcp:usersrv; add_ "$A" mcp:usersrv; "$FLEET" park "$A" --no-compact --force >/dev/null 2>&1
  "$FLEET" retire "$A" --why "not needed" --force >/dev/null 2>&1
  nosrv; "$FLEET" reopen "$A" --no-proof >/dev/null 2>&1; rm -f "${T:?}/windows"; ready "$A"; prompt_ "$A"
  eq "$1: control, the add is still the earlier lane's" "live false" "$(row "$A" .status | tr -d '"') $(own)"
  turn_ "$A" "go on"; status_ "$A" busy; }
late "opened again"; srv; hooks_; waitfor sh -c '[ "$(jq -r --arg n "$1" ".[\$n] | .toolsPending.laneId == .laneId" "$0")" = true ]' "$R" "$A"
eq "opened again without its tool, and in a turn: the add is its own now, and nothing is closed" "true waiting coming 0" "$(own) $(step "$A") $(state_ "$A" "$ID") $(windows)" || cat "$T/tick.out"
FLEET_NOW=$(( $(date +%s) + 7200 )) python3 "$KIT/lib/fleet_tools_watch.py" remind >/dev/null 2>&1
eq "ROUTE is reminded, with the command" 1 "$(said ROUTE "fleet tools add $A mcp:usersrv --now")"
wait_on "$A" "tools reopen"; status_ "$A" idle; "$FLEET" park "$A" --no-compact --force >/dev/null 2>&1; r0=$(rearms "$A")
"$FLEET" reopen "$A" --no-proof >/dev/null 2>&1; ready "$A"; prompt_ "$A"; job
eq "a later start brings it: the lane is told, and nobody is reminded any more" "none approved 1" "$(step "$A") $(state_ "$A" "$ID") $(said "$A" "Added: mcp:usersrv")" || cat "$T/tick.out"
t "and its goal is armed again" test "$(rearms "$A")" -gt "$r0"
late "waits for it"; srv; wait_on "$A" "tools $ID"; status_ "$A" idle; job
eq "opened again without its tool, and waiting for it: the job brings it" "none approved 1 1" "$(step "$A") $(state_ "$A" "$ID") $(windows) $(said "$A" "Added: mcp:usersrv")" || cat "$T/tick.out"
late "its server is gone"; job
eq "opened again, and its server is gone: ROUTE hears it, and the ask is open again" "none open 0 1" "$(step "$A") $(state_ "$A" "$ID") $(windows) $(said ROUTE "Not added: mcp:usersrv for $A ($ID)")" || cat "$T/tick.out"
srv; status_ "$A" idle
for how in parked dead; do  # restore, before that job, and the earlier add had got as far as a reopen
  late "restore, $how"; srv; status_ "$A" idle; edit --arg n "$A" '.[$n].toolsPending |= (. + {step: "opening", closed: true, tries: 1, snap: .names, cut: true})'
  if [ $how = parked ]; then "$FLEET" park "$A" --no-compact --force >/dev/null 2>&1; restore_; rc=$?; restore_; rc=$rc$?
  else tmux -L "$SOCK" kill-pane -t "$(row "$A" .pane | tr -d '"')"; FLEET_RESTORE_WAS_LIVE=$A restore_; rc=$?; fi
  case $how in parked) want="00 parked 0" ;; *) want="0 live 1" ;; esac
  eq "restore does with it as with any $how lane, and the job sees to that add" "$want" "$rc $(row "$A" .status | tr -d '"') $(windows)" || cat "$T/restore.out"
  if [ $how = parked ]; then
    hooks_; waitfor sh -c '[ "$(jq -r --arg n "$1" ".[\$n] | .toolsPending.laneId == .laneId" "$0")" = true ]' "$R" "$A"; hooks_; restore_; rc=$?; restore_
    eq "that job and two more restores leave a lane parked by hand as it is, and its add waits" "00 parked true waiting coming 0" \
      "$rc$? $(row "$A" .status | tr -d '"') $(own) $(step "$A") $(state_ "$A" "$ID") $(windows)" || cat "$T/restore.out"
    "$FLEET" reopen "$A" --no-proof >/dev/null 2>&1
  fi
  ready "$A"; prompt_ "$A"; job
  eq "and that job still brings it its tool, once it runs ($how)" "live none approved 1 no" "$(row "$A" .status | tr -d '"') $(step "$A") $(state_ "$A" "$ID") $(said "$A" "Added: mcp:usersrv") $(row "$A" '.tools.out | if index("mcp:usersrv") then "yes" else "no" end' | tr -d '"')" || cat "$T/tick.out"
done
N=TPN$$; start --cli claude --tools base "$N" prompt "$T/p.txt"; ready "$N"; prompt_ "$N"; turn_ "$N" "go on"; status_ "$N" busy; add_ "$N" web
"$FLEET" park "$N" --no-compact --force >/dev/null 2>&1; "$FLEET" retire "$N" --why "not needed" --force >/dev/null 2>&1; start --cli claude --tools base "$N" prompt "$T/p.txt"
eq "a new lane with a retired one's name: control, that add is still in the row" "0 live waiting" "$RC $(row "$N" .status | tr -d '"') $(step "$N")" || printf '%s\n' "$OUT"
rm -f "${FLEET_STATE:?}/inbox/${N:?}.jsonl" "${FLEET_STATE:?}/inbox/ROUTE.jsonl" "${T:?}/windows"; ready "$N"; prompt_ "$N"; A0=$A; A=$N; job; A=$A0
eq "it gets nothing that was approved for the other, and nobody is told" "none [] 0 0 0" "$(step "$N") $(row "$N" .tools.adds) $(windows) $(count "$N") $(count ROUTE)" || cat "$T/tick.out"
"$FLEET" park "$N" --no-compact --force >/dev/null 2>&1
for how in reopen restore; do  # and that add takes nothing from what the new lane was given
  start --cli claude "$N" prompt "$T/p.txt"; ready "$N"; prompt_ "$N"; status_ "$N" busy; add_ "$N" tool:Artifact
  edit --arg n "$N" '.[$n].toolsPending |= (. + {step: "telling", more: ["tool:Workflow"], moreIds: [], moreWhy: ""})'
  "$FLEET" park "$N" --no-compact --force >/dev/null 2>&1; "$FLEET" retire "$N" --why "not needed" --force >/dev/null 2>&1
  start --cli claude --keep-tools Workflow "$N" prompt "$T/p.txt"; ready "$N"; prompt_ "$N"
  eq "$how: control, a new lane that keeps a tool, and the earlier add is in its row" "0 live Workflow telling false" "$RC $(row "$N" .status | tr -d '"') $(row "$N" .keepTools | tr -d '"') $(step "$N") $(A=$N; own)"
  if [ $how = reopen ]; then "$FLEET" park "$N" --no-compact --force >/dev/null 2>&1; "$FLEET" reopen "$N" --no-proof >/dev/null 2>&1
  else tmux -L "$SOCK" kill-pane -t "$(row "$N" .pane | tr -d '"')"; FLEET_RESTORE_WAS_LIVE=$N restore_; fi
  eq "$how: it still has that tool" "live Workflow" "$(row "$N" .status | tr -d '"') $(row "$N" .keepTools | tr -d '"')" || cat "$T/restore.out"
  "$FLEET" park "$N" --no-compact --force >/dev/null 2>&1; "$FLEET" retire "$N" --why "not needed" --force >/dev/null 2>&1
done
start --cli claude "$N" prompt "$T/p.txt"; ready "$N"; prompt_ "$N"; status_ "$N" busy; add_ "$N" all
"$FLEET" park "$N" --no-compact --force >/dev/null 2>&1; "$FLEET" retire "$N" --why "not needed" --force >/dev/null 2>&1
start --cli claude --keep-tools Workflow "$N" prompt "$T/p.txt"; ready "$N"; prompt_ "$N"; ask_ "$N" all
eq "a no to a new lane: control, it keeps a tool, and the earlier add of everything is in its row" "0 Workflow waiting false" "$RC $(row "$N" .keepTools | tr -d '"') $(step "$N") $(A=$N; own)"
in_ ROUTE "fleet tools deny $ID --why no"
eq "that no takes only what was asked for: it still has its tool" "0 denied Workflow" "$RC $(state_ "$N" "$ID") $(row "$N" .keepTools | tr -d '"')" || printf '%s\n' "$OUT"
"$FLEET" park "$N" --no-compact --force >/dev/null 2>&1

# a tool that is added while the lane goes back to the set it had is not in that start, which it could break as well: it comes with the next
back_() { # LANE NAME: as a run leaves the row that was killed after another tool's start failed, NAME added since
  edit --arg n "$1" --arg t "$2" '.[$n].toolsPending |= (. + {step: "back", names: [], ids: [], missing: ["browser"], missingIds: [], failed: "test",
    closed: true, tries: 0, more: [$t], moreIds: [], moreWhy: ""})'
  tmux -L "$SOCK" kill-pane -t "$(row "$1" .pane | tr -d '"')"; }
start --cli claude "$U" prompt "$T/p.txt"; eq "a lane without a tool answer runs" 0 "$RC" || printf '%s\n' "$OUT"
t "$U's pane takes commands" waitfor test -s "$T/run/$U/up"
for p in "$A web WebSearch" "$U tool:Workflow Workflow"; do
  read -r n name tool <<< "$p"
  ready "$n"; prompt_ "$n"; [ "$n" = "$U" ] || again "$n"
  rm -f "${T:?}/windows"; add_ "$n" "$name"; back_ "$n" "$name"; die_at told "$n"
  has "$name added on the way back: that start leaves it out" "$(tail -1 "$T/run/$n/starts")" "$tool"
  eq "and it still waits ($name)" "1 telling [\"$name\"] 1" "$(windows) $(step "$n") $(row "$n" .tools.adds) $(row "$n" .tools.out | grep -c "\"$name\"")"
  ready "$n"; prompt_ "$n"; run_ "$n"; eq "it hears that the other one didn't come ($name)" "1 1" "$(windows) $(said "$n" "but it didn't come")"
  rm -f "${FLEET_STATE:?}/inbox/${n:?}.jsonl"; prompt_ "$n"; run_ "$n"  # as if it had read that the other one didn't come
  eq "the next one brings it ($name)" "2 none 1" "$(windows) $(step "$n") $(said "$n" "Added: $name. ")" || printf '%s\n' "$OUT"
  hasnt "it is in that start ($name)" "$(tail -1 "$T/run/$n/starts")" "$tool"
done
"$FLEET" park "$U" --no-compact --force >/dev/null 2>&1

# ---- (7) cost mode: a lane past the threshold starts fresh on any other reopen, never on this one
printf '{"on": true, "since": "2026-11-30T10:00:00Z", "by": "test", "parts": ["model","wake","idle_park","auto"]}' > "$FLEET_STATE/cost-mode.json"
big() { printf '{"type":"assistant","timestamp":"2026-01-01T00:00:01.000Z","message":{"role":"assistant","content":[],"usage":{"input_tokens":900000,"cache_read_input_tokens":0,"cache_creation_input_tokens":0}}}\n' >> "$FLEET_CLAUDE_HOME/projects/slug/$(sid "$1").jsonl"; }
again "$A"; ask_ "$A" web; add_ "$A" web; wait_on "$A" "tools $ID"; big "$A"; run_ "$A"
eq "cost mode, a waiting goal: the same session and goal" "0 $S $T/$A.goal.json" "$RC $(sid "$A") $(row "$A" .goalFile | tr -d '"')" || printf '%s\n' "$OUT"
ready "$X"; prompt_ "$X"; SX=$(sid "$X"); big "$X"
"$FLEET" park "$X" --no-compact --force >/dev/null 2>&1; "$FLEET_BIN" reopen "$X" >/dev/null 2>&1
t "control: a plain reopen in cost mode starts a new session" test "$(sid "$X")" != "$SX"
rm -f "$FLEET_STATE/cost-mode.json"

# ---- (8) a deny on the way
again "$A"; ask_ "$A" web; status_ "$A" busy; add_ "$A" web; in_ ROUTE "fleet tools deny $ID --why 'not after all'"
eq "a deny before the close takes the add back" "0 denied [] none" "$RC $(state_ "$A" "$ID") $(row "$A" .tools.adds) $(step "$A")"
has "the lane hears it" "$(lastmsg "$A")" "$ID denied: web"; status_ "$A" idle
again "$A"; ask_ "$A" web; add_ "$A" web; die_at parked "$A"; in_ ROUTE "fleet tools deny $ID --why no"
eq "once it is being closed: refused" "1 coming" "$RC $(state_ "$A" "$ID")"; has "with that reason" "$OUT" "was closed for web"
run_ "$A"; eq "and it goes on" "none approved" "$(step "$A") $(state_ "$A" "$ID")"

# ---- (9) a paused fleet starts nothing; the message really starts the goal again
again "$A"; ask_ "$A" web; add_ "$A" web; wait_on "$A" "tools $ID"; die_at parked "$A"; "$FLEET" pause --wait 0 --no-tell >/dev/null 2>&1
FLEET_TOOLS_APPLY_SPAWN=1 "$FLEET" tick --hooks-only >/dev/null 2>&1; run_ "$A"
eq "paused: nothing starts, whoever tries" "1 0 parked" "$RC $(windows) $(row "$A" .status | tr -d '"')"
"$FLEET" resume >/dev/null 2>&1; run_ "$A"; eq "after the resume it goes on" "0 1 none" "$RC $(windows) $(step "$A")" || printf '%s\n' "$OUT"
again "$A"; ask_ "$A" web; add_ "$A" web; wait_on "$A" "tools $ID"; rm -f "${T:?}/run/$A/typed"
FLEET_GOAL_REARM_SPAWN=1 FLEET_TOOLS_APPLY_DIE=told python3 "$APPLY" run "$A" >/dev/null 2>&1
FLEET_GOAL_REARM_SPAWN=1 python3 "$APPLY" run "$A" >/dev/null 2>&1
t "killed between the message and the mark: /goal is typed into the lane" waitfor grep -q '/goal ' "$T/run/$A/typed"
eq "and the message came once" 1 "$(said "$A" "Added: web")"

# ---- (10) Codex: no sign of a background command, so it waits or ROUTE says --now
CS=0198a1b2-0000-7000-8000-000000000001; mkdir -p "$CODEX_HOME/sessions/2026/01/01"
roll=$CODEX_HOME/sessions/2026/01/01/rollout-2026-01-01T00-00-00-$CS.jsonl
printf '{"timestamp":"2026-01-01T00:00:00.000Z","type":"session_meta","payload":{"id":"%s"}}\n{"timestamp":"2026-01-01T00:00:01.000Z","type":"event_msg","payload":{"type":"task_started"}}\n{"timestamp":"2026-01-01T00:00:02.000Z","type":"event_msg","payload":{"type":"task_complete"}}\n' "$CS" > "$roll"
edit --arg n "$C" --arg s "$CS" --arg g "$T/$C.goal.json" '.[$n].session_id = $s | .[$n].goalFile = $g'
now_() { date -u +%Y-%m-%dT%H:%M:%S.999Z; }  # a turn dated before the lane's start is one a dead process left open
turnc() { printf '{"timestamp":"%s","type":"event_msg","payload":{"type":"%s"}}\n' "$(now_)" "$1" >> "$roll"; }
heard() { rm -f "${FLEET_STATE:?}/inbox/${1:?}.jsonl"; }  # as if it had read its messages
rm -f "${T:?}/windows"; ask_ "$C" mcp:usersrv; add_ "$C" mcp:usersrv; has "ROUTE reads what Codex doesn't show" "$OUT" "--now"
run_ "$C"; eq "Codex, no agreement: not closed" "1 0" "$RC $(windows)"; has "names --now" "$OUT" "--now closes it once its turn is over"
turnc task_started
add_ "$C" mcp:usersrv --now; run_ "$C"; eq "Codex in a turn: not closed, also with --now" "1 0" "$RC $(windows)"; has "for that reason" "$OUT" "it is in a turn"
turnc task_complete
run_ "$C"; eq "its turn is over: closed and opened on its session" "0 1 $CS" "$RC $(windows) $(sid "$C")" || printf '%s\n' "$OUT"
has "the new start still leaves out the rest" "$(row "$C" .tools.out)" '"web"'; hasnt "but not what was added" "$(row "$C" .tools.out)" "mcp:usersrv"
m=$(lastmsg "$C"); has "Codex is told" "$m" "Added: mcp:usersrv."; has "and that its first line no longer counts, also later" "$m" 'line from your first start no longer counts for mcp:usersrv, even if you still read it there, also after a compaction'
heard "$C"; in_ ROUTE "fleet tools add $C web"; wait_on "$C" "tools reopen"; run_ "$C"
eq "a Codex lane that waits for the reopen has agreed" "0 2" "$RC $(windows)" || printf '%s\n' "$OUT"
heard "$C"; in_ ROUTE "fleet tools add $C agents"; wait_on "$C" "tools reopen"; turnc task_started; turnc task_complete
run_ "$C"; eq "woken since: it has not (Codex)" "1 2" "$RC $(windows)"; has "for that reason too" "$OUT" "it has had a new turn since its wait began"

# ---- (11) OpenCode 1: only what a permission holds back, in the running session, and never an allow for a role's rule
cat > "$T/bin/ocserver.py" <<'E'
import http.server, json, sys
d = sys.argv[1]
sys.path.insert(0, sys.argv[2])
import loopback_httpd
cfg = {"permission": {"bash": "deny", "webfetch": "deny", "websearch": "deny", "codesearch": "deny", "task": "deny", "usersrv_*": "deny"}}
mcp, session = {"usersrv": {"status": "connected"}}, {"id": "ses_1", "permission": [{"permission": "edit", "pattern": "*", "action": "ask"}]}
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, x):
        b = json.dumps(x).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        p = self.path.split("?")[0]
        self.out({"/config": cfg, "/mcp": mcp, "/session/ses_1": session, "/session/status": {"ses_1": {"type": "busy"}}}.get(p, []))
    def do_PATCH(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        open(d + "/patches", "a").write(json.dumps(body) + "\n")
        session["permission"] = body["permission"]; self.out(session)
s = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
open(d + "/port.new", "w").write(str(s.server_port))
import os; os.rename(d + "/port.new", d + "/port")
s.serve_forever()
E
python3 "$T/bin/ocserver.py" "$T" "$HERE" & OCPID=$!
t "the stub server runs" waitfor test -s "$T/port"
start --cli opencode --tools base "$O" prompt "$T/p.txt"; eq "an OpenCode lane runs" 0 "$RC" || printf '%s\n' "$OUT"
edit --arg n "$O" --argjson p "$(cat "$T/port")" '.[$n].port = $p | .[$n].session_id = "ses_1" | .[$n].opencodeApi = null'
rm -f "${T:?}/windows"; add_ "$O" web; eq "ROUTE adds web on OpenCode" 0 "$RC"; run_ "$O"
eq "given in the running session, though it is busy: no reopen" "0 0 none" "$RC $(windows) $(step "$O")" || printf '%s\n' "$OUT"
eq "an allow for exactly these, the session's own rules kept" '["edit:ask","webfetch:allow","websearch:allow","codesearch:allow"]' "$(jq -c '[.permission[] | .permission + ":" + .action]' "$T/patches" 2>/dev/null)"
eq "never for the shell or a role's rule" 0 "$(grep -cE '"(bash|question|plan_enter|plan_exit)"' "$T/patches")"
has "the lane is told" "$(lastmsg "$O")" "Added: web"; has "and what isn't known" "$(lastmsg "$O")" "your subagents may not"
hasnt "nothing leaves it out any more" "$(row "$O" .tools.out)" '"web"'; has "a later start gives it too" "$(row "$O" .tools.adds)" '"web"'
python3 - "$KIT/lib" "$(cat "$T/port")" > "$T/oc.out" 2>&1 <<'E'
import sys
sys.path.insert(0, sys.argv[1])
import fleet_tools_apply as a, fleet_tools, fleet_tools_ask
row = {"cli": "opencode", "port": int(sys.argv[2]), "session_id": "ses_1"}
box = fleet_tools_ask.Box("none", row, [])
print("v2", a.live_add(dict(row, opencodeApi="v2"), ["agents"], box))
print("off", a.live_add(row, ["mcp:offsrv"], box))
fleet_tools.OPENCODE["bad"] = ("bash",)
print("shell", a.live_add(row, ["bad"], box))
print("mixed", a.live_add(row, ["agents", "bad"], box))
print("dead", a.live_add(dict(row, port=1), ["agents"], box))
print("yes", a.live_add(row, ["agents"], box))
E
eq "OpenCode 2, a server that is off, the shell, a mix, no server: nothing sent" "v2 False off False shell False mixed False dead False yes True" "$(tr '\n' ' ' < "$T/oc.out" | sed 's/ $//')"
eq "one request each for the two that may" "2 0" "$(grep -c . "$T/patches") $(grep -c '"bash"' "$T/patches")"
kill "$OCPID" 2>/dev/null

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
