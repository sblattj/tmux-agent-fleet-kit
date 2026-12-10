#!/usr/bin/env bash
# Issue #494, part 1 of 4: stop and park with default waits: controls, a blocked write, and a pause during a 100 KB prompt.
. "$(dirname "$0")/acp_stop_stuck_common.sh"

# ---- (1) controls, default waits. 100 KB is more than a pipe holds (64 KB) and fits in one Linux argument (128 KB)
up c1 reads 100000
out=$(lane stop c1); t "stop, agent reads a 100 KB prompt: OK" has "$out" "OK stopped c1"; ended "stop, agent reads"; byself "stop, agent reads" c1
up c2 stuck 10
out=$(lane stop c2); t "stop, stuck agent, small prompt: OK" has "$out" "OK stopped c2"; ended "stop, stuck agent, small prompt"; byself "stop, stuck agent, small prompt" c2
up c3 reads 10; kill -STOP "$APID"
out=$(lane stop c3); t "stop, frozen agent: OK" has "$out" "OK stopped c3"; ended "stop, frozen agent"; byself "stop, frozen agent" c3

# ---- (2) the agent stops reading during a 100 KB prompt, default waits
up s1 stuck 100000
t "blocked write: the host still answers status" python3 "$HOST" alive s1
out=$(python3 "$HOST" ctl s1 cancel 2>&1)
t "blocked write: cancel says it did not reach the agent" bash -c 'printf %s "$1" | jq -e ".pending and (.cancelled | not)"' _ "$out"
t "blocked write: the host still answers after the cancel" python3 "$HOST" alive s1
out=$(lane stop s1); rc=$?
t "stop, blocked write: exit 0" [ "$rc" = 0 ]; t "stop, blocked write: OK" has "$out" "OK stopped s1"; ended "stop, blocked write"
byself "stop, blocked write" s1
up p1 stuck 100000
out=$(lane park p1 --no-compact); t "park, blocked write: OK" has "$out" "OK parked p1"; ended "park, blocked write"; byself "park, blocked write" p1

# ---- (2b) the agent pauses during a 100 KB prompt and then reads on: a cancel asked for meanwhile reaches it after that
# prompt and before the next one, once, and the frame log names no frame the agent has not taken
sent() { # name: the methods of the prompts and cancels in the frame log, in order
  jq -r 'select(.dir == ">") | .msg.method // empty' "$A/$1.frames.jsonl" | grep -E '^session/(prompt|cancel)$' | tr '\n' ' '
}
got() { tr '\n' ' ' < "$T/store-$1/got" 2>/dev/null; }
idle() { # name prompts: no turn and no queue after that many prompts, within 15 s
  local i; for i in $(seq 75); do
    jq -e --argjson n "$2" '.turn == "idle" and .queue == 0 and .prompts == $n' "$A/$1.status.json" >/dev/null 2>&1 && return 0; sleep 0.2; done; return 1
}
up n1 pause 100000 "sleep 60"
for i in 1 2 3; do python3 "$HOST" ctl n1 prompt --now "reply urgent$i" > "$T/n1.$i" 2>&1 & eval "J$i=\$!"; done
t "paused agent, prompt --now 3 times at once: the host answers status within 1 s" python3 -c 'import sys
sys.path.insert(0, sys.argv[1]); import fleet_acp_host as h
sys.exit(0 if h.alive("n1", 1.0) else 1)' "$HERE/../lib"
wait "$J1" "$J2" "$J3"
t "paused agent, prompt --now: all 3 say OK" [ "$(cat "$T"/n1.[123] | grep -c '"ok": true')" = 3 ]
t "paused agent: the frame log has no frame that was not sent" [ -z "$(sent n1)" ]
touch "$T/store-n1/go"
t "the agent reads again: every turn ends" idle n1 4
want="session/prompt session/cancel session/prompt session/prompt session/prompt "
t "the agent got the prompt, one cancel, then the urgent prompts" [ "$(got n1)" = "$want" ]
t "the frame log has the same order" [ "$(sent n1)" = "$want" ]
out=$(lane stop n1); t "stop after that: OK" has "$out" "OK stopped n1"; ended "stop after that"
up n2 pause 100000 "sleep 60"
out=$(python3 "$HOST" ctl n2 cancel 2>&1)
t "paused agent, cancel: says it waits" bash -c 'printf %s "$1" | jq -e ".ok and .pending and (.cancelled | not)"' _ "$out"
touch "$T/store-n2/go"
t "the agent reads again: the cancelled turn ends" idle n2 1
t "it ended as cancelled" [ "$(jq -r .lastStop "$A/n2.status.json")" = cancelled ]
t "the agent got the prompt, then the cancel" [ "$(got n2)" = "session/prompt session/cancel " ]
out=$(lane stop n2); t "stop after the cancel: OK" has "$out" "OK stopped n2"; ended "stop after the cancel"

# ---- (8) this test leaves nothing of its agents behind: an agent's pid is its group's id
left() { local p; for p in $PIDS; do ps -axo pgid=,pid=,stat=,args= | awk -v g="$p" '$1 == g && $3 !~ /^Z/'; done; }
out=$(left); t "no process of this run's agents is left" [ -z "$out" ] || echo "$out"

echo "FAILS=$FAILS"; [ "$FAILS" = 0 ]
