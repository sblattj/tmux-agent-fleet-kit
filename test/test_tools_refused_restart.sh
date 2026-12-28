#!/usr/bin/env bash
# Lean tools, part 9 (#1168): ROUTE has to give a new lane its tool answer; a lane that is there starts again without one,
# whichever way ROUTE starts it. Real commands on the throwaway fleet of fleet_restart_all_common.sh, run as ROUTE.
#  (0) control: a new lane is refused  (1) reopen, fresh too  (2) to another CLI and back  (3) one lane by name, and all
#  (4) prepare-restart and restore  (5) restore after the tmux server died
# Lanes: NONE no answer, OLD a row from before answers. Exit 1 on any FAIL.
. "$(dirname "$0")/fleet_restart_all_common.sh"
export FLEET_CODEX_BIN=$HERE/stubs/codex-goal CODEX_HOME=$T/codex FLEET_CLAUDE_JSON=$T/claude.json FLEET_CLAUDE_MANAGED_DIRS=$T/managed
export FLEET_PROOF_TIMEOUT=30 FLEET_PARK_CC_GAP=0 FLEET_PARK_WAIT=1 FLEET_GOAL_REARM_SPAWN=0 FLEET_TICK_NO_MESH_SCAN=1
mkdir -p "$CODEX_HOME" "$T/managed"
# the stub of the common file, which also writes a transcript, with the goal when it got one
cat > "$T/bin/claude" <<STUB
#!/usr/bin/env bash
[ "\${1:-}" != auth ] || exit 0
n=; s=; prev=; last=
for a in "\$@"; do case \$prev in -n) n=\$a ;; --session-id|--resume) s=\$a ;; esac; prev=\$a; last=\$a; done
mkdir -p "$T/typed"
f=$FLEET_CLAUDE_HOME/projects/slug/\$s.jsonl
said() { jq -nc --arg c "\$1" '{type:"user",timestamp:(now|todate),message:{role:"user",content:\$c}}' >> "\$f"; }
said x
case \$last in "/goal "*) said "<local-command-stdout>Goal set: \${last#/goal }</local-command-stdout>" ;; esac
printf '{"sessionId":"%s","pid":%s,"status":"idle","statusUpdatedAt":%s000}\n' "\$s" "\$\$" "\$(date +%s)" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
printf %s "\$\$" > "$T/typed/\$n.pid"
echo "\$s \$\$" >> "$T/typed/\$n.starts"
while printf '\n\xe2\x9d\xaf ' && IFS= read -r l; do
  case \$l in "/goal "*) said "<local-command-stdout>Goal set: \${l#/goal }</local-command-stdout>" ;; esac
done
STUB
N=TRNONE$$ O=TROLD$$ X=TRNEW$$ ASKER=TRROUTE$$  # lane names no other test file uses
route() { run python3 "$HERE/fleet_as.py" "lane:route:$ASKER" -- "$FLEET" "$@"; }
answer() { jq -c --arg n "$1" '.[$n].tools.answer // "no field"' "$R"; }
passed() { # way: both run, with the answer they had, and nobody was asked for one
  local n
  hasnt "$1: nobody is asked for an answer" "$out" "has no tool answer"
  for n in "$N" "$O"; do t "$1: $n runs" waitfor up "$n"; done
  eq "$1: no answer stays marked" '"unanswered"' "$(answer "$N")"
  eq "$1: a row from before gets no field" '"no field"' "$(answer "$O")"
}
new() { route launch --no-proof --cli claude --dir "$W" "$X" prompt "$T/p.txt"; }
refused() { new; eq "$1: a new lane is refused" 1 "$rc"; has "$1: with how to answer" "$out" "not sure? --tools all"; eq "$1: and no row" "" "$(field "$X" cli)"; }
quiet() { local n; for n in ROUTE DECIDE AUTH "$N" "$O"; do turn "$n" idle; done; }

echo hi > "$T/p.txt"
run "$FLEET" desks up --no-proof --dir "$W"; eq "desks up" 0 "$rc" || said
for n in "$N" "$O"; do
  "$FLEET-goal" new "$T/$n.goal.json" --goal "the work of $n" --report-to ROUTE >/dev/null
  "$FLEET-goal" condition "$T/$n.goal.json" > "$T/$n.cond"
  run "$FLEET" launch --no-proof --cli claude --dir "$W" "$n" goal "$T/$n.cond"; eq "launch $n" 0 "$rc" || said
done
for n in ROUTE DECIDE AUTH "$N" "$O"; do t "$n's stub runs" waitfor test -s "$T/typed/$n.starts"; done
edit --arg n "$O" 'del(.[$n].tools)'
refused "control"

# ---- (1) reopen
parked() { local n; for n in "$N" "$O"; do run "$FLEET" park "$n" --no-compact --force; eq "$n is parked" parked "$(field "$n" status)" || said; done; }
both() { # way, arguments with NAME for the lane
  local way=$1 n a all=; shift
  for n in "$N" "$O"; do
    local args=(); for a in "$@"; do [ "$a" != NAME ] || a=$n; args+=("$a"); done
    route "${args[@]}"; eq "$way $n" 0 "$rc" || said; all="$all$out"
  done
  out=$all; passed "$way"
}
parked; both reopen reopen NAME --no-proof
parked; for n in "$N" "$O"; do run "$FLEET" handoff "$n"; done
both "fresh reopen" reopen NAME --fresh --no-proof

# ---- (2) to Codex and back
parked; both "move" move NAME --cli codex
eq "it is on Codex" "codex codex" "$(field "$N" cli) $(field "$O" cli)"
parked; both "move back" move NAME --back

# ---- (3) restart
quiet; before="$(starts "$N") $(starts "$O")"
route restart --all --wait 0 --no-proof; eq "restart of all" 0 "$rc" || said
more() { [ "$(starts "$N")" -gt "${before% *}" ] && [ "$(starts "$O")" -gt "${before#* }" ]; }
t "restart of all: both started again" waitrun more || cat "$ROLL"
over() { jq -e .ended "$ROLL"; }
t "restart of all: the run ends" waitrun over
passed "restart of all"
refused "after it"

# ---- (4) prepare-restart, then restore
quiet
route prepare-restart --wait 0; eq "prepare-restart" 0 "$rc" || said
for n in "$N" "$O"; do t "$n is stopped" waitfor down "$n"; done
tm has-session 2>/dev/null || tm -f /dev/null new-session -d -x 200 -y 50 -s "$FLEET_TMUX_SESSION" -n home -c "$T"
route restore; eq "restore on its record" 0 "$rc" || said
passed "restore on its record"

# ---- (5) restore after the server died
kill_own_tmux "$FLEET_TMUX_SOCKET"
tm -f /dev/null new-session -d -x 200 -y 50 -s "$FLEET_TMUX_SESSION" -n home -c "$T"
for n in "$N" "$O"; do t "$n is down" down "$n"; done
route restore --no-proof; eq "restore" 0 "$rc" || said
passed restore
refused "at the end"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
