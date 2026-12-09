#!/usr/bin/env bash
# Issue #388, part 1: reads, stop, park, reopen, launch, send, cleanup/forget/restore, split target, a plain shell on
# the old id, every CLI the kit launches, and an unreadable tmux start command. Exit 1 on any FAIL.
. "$(dirname "$0")/pane_ownership_common.sh"

ctl=$(FAILS=0; eq inner a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- reads
shared
t "ls: the old row is dead" has "$(lsline pwold)" "pane=$P dead"
t "ls: the newer lane is alive" has "$(lsline pwnew)" "pane=$P alive"
eq "tick: the old row's pane is not alive" false "$(tickf pwold paneAlive)"
eq "tick: the newer lane's pane is alive" true "$(tickf pwnew paneAlive)"
tm rename-window -t "$P" something-else
t "renamed window: the newer lane is still alive" has "$(lsline pwnew)" "pane=$P alive"
t "renamed window: the old row is still dead" has "$(lsline pwold)" "pane=$P dead"

# ---- stop
out=$("$FLEET" stop pwold 2>&1); rc=$?
t "stop on the old row fails" test $rc -ne 0
kept "stop"
t "control: stop on the newer lane still closes it" "$FLEET" stop pwnew
t "control: its pane is gone" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$P"

# ---- park, with and without the compact step (the compact is typed into the pane)
shared
out=$("$FLEET" park pwold 2>&1); rc=$?
t "park (with compact) on the old row exits 0: its own pane is gone" test $rc -eq 0 || printf '    %s\n' "$out"
kept "park"
t "park typed no /compact into the newer lane" hasnot "$(screen)" compact
eq "park marked the old row parked" parked "$(rget pwold status)"
eq "park left the newer row live" live "$(rget pwnew status)"
shared
"$FLEET" park pwold --no-compact >/dev/null 2>&1
kept "park --no-compact"

# ---- reopen, launch, send (old row live, then parked)
t "reopen of the parked old row works" "$FLEET" reopen pwold --no-proof --yes
kept "reopen"
t "the reopened lane has its own live pane" alive "$(rget pwold pane)"
t "the reopened lane is not on the newer lane's pane" test "$(rget pwold pane)" != "$P"
shared
t "launch under the old name works" launch pwold
kept "launch"
t "both lanes are alive after it" test "$("$FLEET" ls 2>/dev/null | grep -c '^pw.* alive ')" = 2
for st in live parked; do
  shared; rset pwold "{\"status\":\"$st\"}"
  out=$(FLEET_NAME=tester "$FLEET" send pwold hello 2>/dev/null)
  kept "send ($st row)"
  t "send ($st row): nothing typed into the newer lane" hasnot "$(screen)" "[fleet]"
  t "send ($st row): no failed reopen" hasnot "$out" FAILED || printf '    %s\n' "$out"
  t "send ($st row): the old lane came back in its own pane" test "$(rget pwold pane)" != "$P"
done

# ---- cleanup, forget, restore
shared
"$FLEET" cleanup --apply > "$T/clean.out" 2>&1
kept "cleanup --apply"
eq "cleanup marks the old row parked" parked "$(rget pwold status)"
eq "cleanup leaves the newer row live" live "$(rget pwnew status)"
t "forget drops the old row with no --force" "$FLEET" forget pwold
kept "forget"
shared
tm rename-window -t "$P" elsewhere
"$FLEET" cleanup --apply --kill-orphans > "$T/clean.out" 2>&1
kept "cleanup --apply --kill-orphans, renamed window"
shared
out=$("$FLEET" restore --dry-run 2>&1)
t "restore does not call the old row live" hasnot "$(printf '%s\n' "$out" | grep pwold)" "check it by hand"
kept "restore --dry-run"

# ---- a split target: --of an old row must not split the newer lane's window
shared
t "launch --split --of the old row is refused" bash -c '! "$1" launch --no-proof --dir "$2" --split right --of pwold pwsplit prompt hi' _ "$FLEET" "$W"
t "control: --split --of the newer lane works" "$FLEET" launch --no-proof --dir "$W" --split right --of pwnew pwsplit prompt hi
S=$(rget pwsplit pane)
t "a split pane reads alive for its own lane" has "$(lsline pwsplit)" "pane=$S alive"
t "stop on the split lane closes it" "$FLEET" stop pwsplit
kept "stop on a split"

# ---- the id went to a pane that is no lane at all (a shell)
rm -rf "${FLEET_STATE:?}"; mkdir -p "$FLEET_STATE/inbox"
server; launch pwold; server
P=$(tm new-window -d -P -F '#{pane_id}' -t pown: -n shell); PP=$(ppid_of "$P")
eq "setup: a plain shell has the old id" "$(rget pwold pane)" "$P"
"$FLEET" stop pwold >/dev/null 2>&1; "$FLEET" park pwold --no-compact >/dev/null 2>&1
kept "a plain shell on the old id"

# ---- every CLI the kit launches, as the old row and as the newer lane
for c in codex opencode kiro agy; do
  shared "$c" claude
  "$FLEET" stop pwold >/dev/null 2>&1; kept "$c old row, stop"
  shared claude "$c"
  t "$c lane reads alive" has "$(lsline pwnew)" "pane=$P alive"
  "$FLEET" park pwold --no-compact >/dev/null 2>&1; kept "$c newer lane, park of the old row"
  t "stop closes the $c lane itself" "$FLEET" stop pwnew
done

# ---- ownership can't be told: a tmux whose start command can't be read
shared
REAL=$(command -v tmux); mkdir -p "$T/shim"
printf '#!/usr/bin/env bash\n"%s" "$@" | if [ -n "${PWSHIM:-}" ]; then sed "s#bash .*launch/[a-z]*[.]sh#bash \\x27unreadable#"; else cat; fi\nexit "${PIPESTATUS[0]}"\n' "$REAL" > "$T/shim/tmux"; chmod +x "$T/shim/tmux"
for verb in "stop pwnew" "park pwnew --no-compact"; do
  out=$(PWSHIM=1 PATH=$T/shim:$PATH "$FLEET" $verb 2>&1); rc=$?
  t "unknown owner: ${verb%% *} refuses" test $rc -ne 0
  t "unknown owner: ${verb%% *} says why" has "$out" "can't tell"
  kept "unknown owner, ${verb%% *}"
  eq "unknown owner: ${verb%% *} left the row live" live "$(rget pwnew status)"
done
out=$(PWSHIM=1 PATH=$T/shim:$PATH FLEET_NAME=tester "$FLEET" send pwnew hello 2>/dev/null)
t "unknown owner: a message types nothing" hasnot "$(screen)" "[fleet]"
t "unknown owner: the message is in the inbox" grep -q hello "$FLEET_STATE/inbox/pwnew.jsonl"


echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
