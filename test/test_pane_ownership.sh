#!/usr/bin/env bash
# Issue #388: pane ids start over when the tmux server restarts, so an old roster row can record the pane id a newer
# lane now holds. The kit asked only "does this id exist?", so `fleet stop` and `fleet park` on the old row closed the
# newer lane, a message to it was typed into the newer lane's pane, and it could be neither launched nor reopened.
# Real fleet commands on a private tmux server with stub CLIs, temp state and homes. Each case starts from a fresh
# server generation with two rows on one pane id. PANE_OWNER_TEST_KIT runs another tree (a red run against an older
# commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${PANE_OWNER_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/pown.XXXXXX"); T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE CLAUDECODE
. "$HERE/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=pown-$$ FLEET_TMUX_SESSION=pown FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude CLAUDE_CONFIG_DIR=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg FLEET_ROLES_FILE=$T/absent/roles.toml
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_WAKE_SPAWN=0 FLEET_WAKE_QUIET=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1 FLEET_PARK_WAIT=2 FLEET_COMPACT_WAIT=3 FLEET_PARK_CC_GAP=0 FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1 FLEET_NO_DESKS=1
W=$T/work
mkdir -p "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

for c in claude codex opencode kiro agy; do
  printf '#!/usr/bin/env bash\nprintf "\\342\\235\\257 "\nexec sleep 600\n' > "$T/bin/$c"; chmod +x "$T/bin/$c"
done
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_CODEX_BIN=$T/bin/codex FLEET_OPENCODE_BIN=$T/bin/opencode
export FLEET_KIRO_BIN=$T/bin/kiro FLEET_AGY_BIN=$T/bin/agy
# a message's reopen runs $FLEET_BIN; a stub CLI has no session to prove
printf '#!/usr/bin/env bash\nif [ "$1" = reopen ]; then exec "%s" "$@" --no-proof; fi\nexec "%s" "$@"\n' "$FLEET" "$FLEET" > "$T/bin/fleet-np"
chmod +x "$T/bin/fleet-np"; export FLEET_BIN=$T/bin/fleet-np

R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
rset() { local x; x=$(mktemp "$T/r.XXXXXX"); jq --arg n "$1" --argjson p "$2" '.[$n] += $p' "$R" > "$x" && mv "$x" "$R"; }
alive() { tm list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$1 0"; }
ppid_of() { tm list-panes -a -F '#{pane_id} #{pane_pid}' | awk -v p="$1" '$1==p {print $2}'; }
launch() { # name [cli]
  (cd "$W" && "$FLEET" launch --cli "${2:-claude}" --no-proof --dir "$W" "$1" prompt hi) > "$T/launch.out" 2>&1 || { sed 's/^/    /' "$T/launch.out"; return 1; }
  local s; s=$(rget "$1" session_id)
  [ -z "$s" ] || printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"x"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$s.jsonl"
}
server() { # a new tmux server generation: pane ids start over
  if tm has-session -t pown 2>/dev/null; then
    kill_own_tmux "$FLEET_TMUX_SOCKET" || exit 1
    local i; for (( i = 0; i < 100; i++ )); do tm ls >/dev/null 2>&1 || break; sleep 0.05; done
  fi
  tm -f /dev/null new-session -d -s pown -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
}
shared() { # [old-cli] [new-cli]: rows pwold and pwnew on one pane id, the pane being pwnew's
  rm -rf "${FLEET_STATE:?}"; mkdir -p "$FLEET_STATE/inbox"
  server; launch pwold "${1:-claude}"; server; launch pwnew "${2:-claude}"
  P=$(rget pwnew pane); PP=$(ppid_of "$P")
  [ -n "$P" ] && [ "$(rget pwold pane)" = "$P" ] || { echo "FAIL setup: the two rows do not share a pane"; FAILS=$((FAILS+1)); }
}
kept() { # label: the newer lane's pane and its first process are the ones it started with
  t "$1: the newer lane's pane is untouched" test "$(ppid_of "$P")" = "$PP" -a -n "$PP"
}
screen() { tm capture-pane -p -t "$P" 2>/dev/null; }
lsline() { "$FLEET" ls 2>/dev/null | grep "^$1 "; }
tickf() { "$FLEET" tick --json --no-hooks 2>/dev/null | jq -r --arg n "$1" --arg f "$2" '.[]|select(.name==$n)|.[$f]'; }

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
