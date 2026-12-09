#!/usr/bin/env bash
# Issue #388, part 2: desks up/restart, and fleet restore after a server restart with old rows on ids new panes get.
# Exit 1 on any FAIL.
. "$(dirname "$0")/pane_ownership_common.sh"

# ---- desks
rm -rf "${FLEET_STATE:?}"; mkdir -p "$FLEET_STATE/inbox"
server; "$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE >/dev/null 2>&1
take_id() { # pane id: a new server generation where pwnew holds that id
  server
  while :; do launch pwnew; P=$(rget pwnew pane); [ "$P" != "$1" ] || break; [ "${P#%}" -lt "${1#%}" ] || break; "$FLEET" stop pwnew >/dev/null 2>&1; done
  PP=$(ppid_of "$P")
}
DP=$(rget ROUTE pane); take_id "$DP"
eq "setup: a lane has ROUTE's old pane id" "$DP" "$P"
t "desks up brings ROUTE back" "$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE
t "ROUTE has its own pane" test "$(rget ROUTE pane)" != "$P"
t "ROUTE is alive" has "$(lsline ROUTE)" " alive "
t "DECIDE is alive" has "$(lsline DECIDE)" " alive "
kept "desks up"
"$FLEET" stop pwnew >/dev/null 2>&1
s=$(rget DECIDE session_id)
printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"x"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$s.jsonl"
DP=$(rget DECIDE pane); take_id "$DP"
eq "setup: a lane has DECIDE's old pane id" "$DP" "$P"
out=$("$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 60 --wait 2>&1); rc=$?
t "desks restart brings DECIDE back" test $rc -eq 0 || printf '%s\n' "$out" | sed 's/^/    /'
t "restarted DECIDE has its own pane" test "$(rget DECIDE pane)" != "$P"
t "restarted DECIDE is alive" has "$(lsline DECIDE)" " alive "
kept "desks restart"

# ---- fleet restore after a server restart: old rows on ids that new panes get, before or during that restore
rm -rf "${FLEET_STATE:?}"; mkdir -p "$FLEET_STATE/inbox"
printf 'desks = ["ROUTE", "DECIDE", "OUTBOX"]\n' > "$T/roles.toml"; export FLEET_ROLES_FILE=$T/roles.toml
RDESKS="ROUTE DECIDE OUTBOX"; RLANES="pwa pwb"
own() { tm list-panes -a -F '#{pane_id} #{pane_dead} #{pane_start_command}' | grep "^$(rget "$1" pane) 0 " | grep -qF "/launch/$1.sh"; }
goal_on() { printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"<local-command-stdout>Goal set: work the goal file</local-command-stdout>"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$1" session_id).jsonl"; }
all_own() { local n; for n in $RDESKS $RLANES; do t "$1: $n is in its own pane" own "$n"; done; }
restore() { out=$("$FLEET" restore --no-proof 2>&1); rc=$?; t "$1: restore exits 0" test $rc -eq 0 || printf '%s\n' "$out" | sed 's/^/    /'; all_own "$1"; }
before() { cp "$T/base.json" "$R"; server; }  # the rows from before the restart, on a new server
server; "$FLEET" desks up --no-proof --dir "$W" >/dev/null 2>&1
for n in $RDESKS pwa pwb pwp; do case $n in pw*) launch "$n" ;; esac; goal_on "$n"; done
jq 'to_entries | to_entries | map(.value.value.pane = "%\(.key + 900)" | .value) | from_entries | .pwp.status = "parked" | map_values(del(.pid))' "$R" > "$T/base.json"
before; restore "control, no id shared"
idA=$(rget pwa pane); idO=$(rget OUTBOX pane)
before; rset pwb "{\"pane\":\"$idA\"}"
restore "an active row on the id another worker gets"
eq "setup: that worker did get the id" "$idA" "$(rget pwa pane)"
before; rset pwa "{\"pane\":\"$idO\"}"
restore "an active row on the id OUTBOX gets"
eq "setup: OUTBOX did get the id" "${idO:-no pane}" "$(rget OUTBOX pane)"
before; launch pwnew; P=$(rget pwnew pane); PP=$(ppid_of "$P"); rset pwa "{\"pane\":\"$P\",\"pid\":999999}"
restore "an active row on the id of a lane started before the restore"
kept "restore"
P=$(rget DECIDE pane); PP=$(ppid_of "$P"); rset pwp "{\"pane\":\"$P\",\"status\":\"parked\"}"
"$FLEET" stop pwp >/dev/null 2>&1; kept "stop on a parked row with DECIDE's id"
t "reopen of a parked row with DECIDE's id works" "$FLEET" reopen pwp --no-proof --yes
t "the reopened lane is in its own pane" own pwp
kept "reopen of a parked row with DECIDE's id"
export FLEET_ROLES_FILE=$T/absent/roles.toml

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
