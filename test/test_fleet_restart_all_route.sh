#!/usr/bin/env bash
# Part 2 of 2 of the issue #1063 tests: fleet restart --all when ROUTE runs it and goes on without it, when a start ends at
# a sign-in and loses its session id, when ROUTE is stopped, and when the tmux server died. Part 1 is
# test_fleet_restart_all.sh; setup is in fleet_restart_all_common.sh.
# RESTART_TEST_FLEET: run against another tree's bin/fleet, for a red run, such as a copy with one safety check taken out.
# Exit 1 on any FAIL.
. "$(dirname "$0")/fleet_restart_all_common.sh"

launch_fleet FAILR  # with the ten lanes that must come back while ROUTE works

# ---- the runner of a desk looks as closely as the run does: a background command holds it, once and without news to AUTH
turn AUTH shell
a0=$(starts AUTH) n0=$(lines AUTH 'desk restart of AUTH')
run env FLEET_RESTART_ALL=1 "$FLEET" desks restart AUTH --wait --timeout 0 --no-proof
t "AUTH's runner refuses" test "$rc" != 0; has "it says why" "$out" "AUTH has a background command running"
eq "AUTH was not touched" "$a0" "$(starts AUTH)"; eq "and heard nothing" "$n0" "$(lines AUTH 'desk restart of AUTH')"
turn AUTH idle

# ---- ROUTE runs it: it goes on without ROUTE, and ROUTE is the last. The relay agent, a side run of ROUTE, runs again
mkdir -p "$T/sec"; chmod 700 "$T/sec"
( umask 077; head -c 32 /dev/urandom | base64 > "$T/sec/key"; printf 'tok-made-up-%s\n' "$$" > "$T/sec/token" )
port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
jq -n --arg k "$T/sec/key" --arg tk "$T/sec/token" --arg e "http://127.0.0.1:$port" \
  '{self:{name:"alpha",key_file:$k},relay:{kind:"http",endpoint:$e,token_file:$tk},peers:{}}' > "$FLEET_STATE/relay.json"
relay_id() { jq -r '.id // ""' "$FLEET_STATE/relay/agent/side.json" 2>/dev/null; }
relay_up() { "$FLEET" relay ls | grep -q alive; }
run "$FLEET" relay start --wait 1 --bound 30m --parent ROUTE; eq "control: the relay agent starts" 0 "$rc" || said
t "control: it is alive" waitfor relay_up
relay0=$(relay_id)
for n in $DESKS $OK $LEFT FAILR; do talk "$n" none; done
turn ROUTE busy
r0=$(starts ROUTE) id0=$(jq -r .id "$ROLL" 2>/dev/null)  # no run was before this one: empty
run env FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" restart --all --wait 5 --no-proof
eq "ROUTE may" 0 "$rc" || said; has "it names its log" "$out" "restart-all.log"
others() { [ "$(jq -r --arg id "$id0" 'select(.id != $id) | [.lanes[] | select(.state == "back")] | length' "$ROLL")" -ge 10 ]; }
t "the others come back while ROUTE works" waitrun others || cat "$FLEET_STATE/log/restart-all.log"
eq "ROUTE was not cut" "$r0" "$(starts ROUTE)"
turn ROUTE idle
ended() { jq -e --arg id "$id0" '.done == true and .id != $id' "$ROLL"; }
t "it ends" waitrun ended || cat "$FLEET_STATE/log/restart-all.log"
eq "ROUTE was restarted" "$((r0 + 1))" "$(starts ROUTE)"; one_session ROUTE
eq "ROUTE was the last" ROUTE "$(tail -1 "$T/typed/order")"
t "the relay agent is alive again" waitfor relay_up
t "as a new side run, since ROUTE's stop ended the old one" test -n "$relay0" -a "$(relay_id)" != "$relay0"
"$FLEET" relay stop >/dev/null 2>&1
eq "the session of the schedule was never touched" "$bg0" "$(tm list-panes -s -t "=$FLEET_TMUX_SESSION-bg" -F '#{pane_pid} #{pane_dead}')"

# ---- a start that ends at a sign-in and loses its session id (as bin/fleet does it: the row's id is nulled, the launch
# fails, the pane stays): the run types nothing into the lane, and the two commands that the summary names go on in that
# conversation, with the settings of the lane. GOAL is a worker with settings of its own; AUTH is a desk
run "$FLEET" launch --no-proof --dir "$W" --effort max --model sonnet --keep-tools Workflow --env FOO=bar GOAL goal "$T/cond.txt"
eq "launch GOAL" 0 "$rc" || said
t "GOAL's stub runs" waitfor test -s "$T/typed/GOAL.starts"; talk GOAL none
cat > "$T/bin/signin" <<STUB
#!/usr/bin/env bash
case " \$* " in
  *" launch "*" GOAL resume "*) "$FLEET" "\$@" ;;
  *) exec "$FLEET" "\$@" ;;
esac
"$T/bin/edit" '.GOAL.session_id = null | .GOAL.launchPending = true'
echo "FAIL GOAL shows a sign-in"; exit 1
STUB
chmod +x "$T/bin/signin"
keeps() { jq -c --arg n "$1" '.[$n] | [.session_id, .role, .dir, .mode, .goalFile, .effort, .effortSource, .model, .modelSource, .keepTools]' "$R"; }
kGOAL=$(keeps GOAL) kAUTH=$(keeps AUTH) sGOAL=$(field GOAL session_id) sAUTH=$(field AUTH session_id)
printf '{"id":"signin","from":"ROUTE","text":"hello","at":"%s"}\n' "$(date -u +%FT%TZ)" >> "$FLEET_STATE/inbox/GOAL.jsonl"
for n in ROUTE DECIDE $OK FAILR; do turn "$n" busy; done
export FLEET_BIN=$T/bin/signin
# --wait 1 is over before the turn of GOAL: a lane that is then taken for busy at one look, as can happen on a busy machine, is
# left alone, and keeps its session id. That is no fault, and not what is tested here: such a run is done again
for i in 1 2 3; do
  rm -f "$T/typed/GOAL"
  run "$FLEET" restart --all --wait 1 --no-proof
  case $(state GOAL) in skipped|-) echo "    run $i left GOAL alone: $(jq -r '.lanes.GOAL.why // .untouched.GOAL' "$ROLL")" ;; *) break ;; esac
done
unset FLEET_BIN
eq "GOAL: nothing was typed into it" "" "$(cat "$T/typed/GOAL" 2>/dev/null)"
# the launch of a desk takes no FLEET_BIN: AUTH, which this run started for real, is given that end by hand
eq "control: AUTH was restarted" back "$(state AUTH)"
jq '.lanes.AUTH += {state: "failed", owe: "held", why: .lanes.GOAL.why}' "$ROLL" > "$ROLL.t" && mv "$ROLL.t" "$ROLL"
edit '.AUTH.session_id = null | .AUTH.launchPending = true'
run "$FLEET" restart --status; all=$out
for n in ROUTE DECIDE $OK FAILR; do turn "$n" idle; done
for n in GOAL AUTH; do
  k=k$n s=s$n n0=$(starts "$n")
  eq "control: $n lost its session id" "" "$(field "$n" session_id)"; t "control: $n runs" up "$n"
  has "$n: the summary says what is wrong" "$all" "DID NOT COME BACK $n (claude, session ${!s}): it runs, but its start was not confirmed"
  has "$n: it names the two commands" "$all" "then: fleet stop $n, then fleet reopen $n"
  run "$FLEET" stop "$n"; eq "$n: the first command works" 0 "$rc" || said
  run "$FLEET" reopen "$n" --no-proof; eq "$n: so does the second" 0 "$rc" || said; has "$n: it says where the id is from" "$out" "${!s}"
  more() { [ "$(starts "$n")" -gt "$n0" ]; }; t "$n was started" waitfor more; one_session "$n"
  eq "$n keeps its session and settings" "${!k}" "$(keeps "$n")"
done
eq "control: GOAL has a goal file" "$T/g.json" "$(field GOAL goalFile)"
eq "AUTH is in the window of the desks" "$(tm display-message -p -t "$(field ROUTE pane)" '#{window_id}')" "$(tm display-message -p -t "$(field AUTH pane)" '#{window_id}')"
# a conversation that began after that run is never swapped for the one on its record, though its last start was a resume too
run "$FLEET" stop GOAL; run "$FLEET" launch --no-proof --dir "$W" GOAL prompt "$T/cond.txt"; eq "GOAL is started anew" 0 "$rc" || said
new=$(field GOAL session_id); run "$FLEET" stop GOAL; run "$FLEET" reopen GOAL --no-proof
eq "control: its new conversation goes on" "$new" "$(field GOAL session_id)"; t "control: that is another one" test -n "$new" -a "$new" != "$sGOAL"
edit '.GOAL.session_id = null'; run "$FLEET" stop GOAL; n0=$(starts GOAL)
run "$FLEET" reopen GOAL --no-proof; has "no other conversation is started for it" "$out" "GOAL has no session id"; eq "nothing was started" "$n0" "$(starts GOAL)"
edit --arg s "$new" '.GOAL.session_id = $s'; run "$FLEET" park GOAL --no-compact --force

# ---- a person runs it while ROUTE is stopped: the news of each desk and of the end waits in its inbox and starts nobody
for n in $DESKS $OK $LEFT FAILR; do talk "$n" none; done
run "$FLEET" stop ROUTE; t "a person stopped ROUTE" down ROUTE
r0=$(starts ROUTE) d0=$(starts DECIDE) e0=$(lines ROUTE 'restart --all is over') k0=$(lines ROUTE 'desk restart of DECIDE done')
run "$FLEET" restart --all --wait 5 --no-proof
eq "control: DECIDE was restarted" "$((d0 + 1))" "$(starts DECIDE)" || said
eq "ROUTE has the news of DECIDE" "$((k0 + 1))" "$(lines ROUTE 'desk restart of DECIDE done')"
eq "and of the end" "$((e0 + 1))" "$(lines ROUTE 'restart --all is over')"
eq "ROUTE was not started" "$r0" "$(starts ROUTE)"; t "ROUTE stays down" down ROUTE

# ---- the tmux server died with a lane down on the record: the run starts a new one, which must not keep the run's switches
tm kill-server
t "control: ONE went with its server" down ONE
o0=$(starts ONE) d0=$(starts DECIDE)
export FLEET_NO_DESKS=0  # a person's own setting stays theirs
jq --slurpfile r "$R" '.done = false | .lanes.ONE += {state: "down", begun: [$r[0].ONE.at, $r[0].ONE.resumedAt]}' "$ROLL" > "$ROLL.t" && mv "$ROLL.t" "$ROLL"
run "$FLEET" restart --all --wait 0 --no-proof
t "ONE runs on a new server" up ONE || said; eq "it was started once" "$((o0 + 1))" "$(starts ONE)"; one_session ONE
eq "DECIDE, which went too, was not started in a new conversation" "$d0" "$(starts DECIDE)"
eq "the server keeps no switch of the run" "" "$(tm show-environment -g | grep -E '^FLEET_(RESUME_QUIET|REOPEN_|RESTART_DETACHED)')"
eq "and keeps the person's own" FLEET_NO_DESKS=0 "$(tm show-environment -g | grep '^FLEET_NO_DESKS')"
unset FLEET_NO_DESKS

one_session ACT; one_session DECIDE
[ "$FAILS" = 0 ] && echo "OK all" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
