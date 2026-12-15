#!/usr/bin/env bash
# test_detach_others.sh: issue #791, `fleet detach-others` (alias `fleet attach --only-me`). Two private tmux servers:
# the "fleet" one (tmux -L kit791in-PID, session dsess) and an outer one (tmux -L kit791out-PID) whose sessions A, B
# and C each run a real `tmux attach` to the fleet one, so the fleet server has real clients with their own ttys and
# sizes. A command typed into outer session A reaches the fleet pane through client A, the way a human types it.
# Never the live fleet: every FLEET_* var from the calling lane is dropped first. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/detach791.XXXXXX")
IN=kit791in-$$; OUT=kit791out-$$; SESS=dsess
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$OUT" "$IN" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
S=$T/state; mkdir -p "$S"
TMUXBIN=$(command -v tmux)

FAILS=0; PASSES=0
t() { local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; PASSES=$((PASSES+1)); else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
ti() { tmux -L "$IN" "$@"; }
to() { tmux -L "$OUT" "$@"; }
fl() { env -u TMUX -u TMUX_PANE FLEET_STATE="$S" FLEET_TMUX_SOCKET="$IN" FLEET_TMUX_SESSION="$SESS" "$FLEET" "$@"; }
waitfor() { # waitfor SECS CMD...: poll CMD until it succeeds, at most SECS seconds
  local end=$(( $(date +%s) + $1 )); shift
  while ! "$@" >/dev/null 2>&1; do [ "$(date +%s)" -lt "$end" ] || return 1; sleep 0.1; done; }
clients() { ti list-clients -F '#{client_tty}' 2>/dev/null | sort | tr '\n' ' ' | sed 's/ $//'; }
nclients() { ti list-clients -F x 2>/dev/null | wc -l | tr -d ' '; }
ptty() { to display-message -p -t "=$1:" '#{pane_tty}'; }
has_clients() { [ "$(clients)" = "$1" ]; }
nclients_is() { [ "$(nclients)" = "$1" ]; }

# The fleet pane runs a plain shell with the fleet's env, so a line typed through a client runs `fleet` there.
cat > "$T/run.sh" <<EOF
#!/usr/bin/env bash
export FLEET_STATE="$S" FLEET_TMUX_SOCKET="$IN" FLEET_TMUX_SESSION="$SESS"
exec "$FLEET" "\$@"
EOF
chmod +x "$T/run.sh"
# A client attach from inside the outer server: TMUX names the outer one, so drop it (the attach names its server).
cat > "$T/attach.sh" <<EOF
#!/usr/bin/env bash
unset TMUX TMUX_PANE
exec "$TMUXBIN" -L "$IN" attach -t "=$SESS"
EOF
chmod +x "$T/attach.sh"

ti new-session -d -s "$SESS" -x 80 -y 24 -c "$T" "bash --norc --noprofile"
ti set -g window-size latest
outer() { to new-session -d -s "$1" -x "$2" -y "$3" "$T/attach.sh"; }
outer A 100 30
to set -g remain-on-exit on  # after the outer server exists: a detached client's pane stays, so respawn-pane can reattach it
outer B 60 20
t "setup: two real clients attach to the fleet server" waitfor 10 nclients_is 2
TA=$(ptty A); TB=$(ptty B)
t "setup: clients are A and B by tty" has_clients "$(printf '%s\n%s\n' "$TA" "$TB" | sort | tr '\n' ' ' | sed 's/ $//')"

typeA() { # typeA TAG ARGS...: type `run.sh ARGS > TAG.out` into the fleet pane through client A, wait for TAG.rc
  local tag=$1; shift
  # client_activity is in seconds: wait for a new second, so A's keystrokes make it the newest client on a tie-free clock
  local last; last=$(ti list-clients -F '#{client_activity}' | sort -n | tail -1)
  waitfor 5 test "$(date +%s)" -gt "$last"
  rm -f "$T/$tag.rc"
  to send-keys -t "=A:" "$T/run.sh $* > $T/$tag.out 2> $T/$tag.err; echo \$? > $T/$tag.rc" Enter
  waitfor 20 test -s "$T/$tag.rc"
}

# ===== 1. dry run from the fleet pane, typed through A: both listed, A kept, nothing detached
typeA dry detach-others --dry-run --json
t "dry: exits 0" test "$(cat "$T/dry.rc")" = 0
t "dry: JSON lists both clients" test "$(jq '.clients|length' "$T/dry.out")" = 2
t "dry: keeper is A, the client that typed (got $(jq -r .keeper "$T/dry.out" 2>/dev/null), want $TA)" test "$(jq -r .keeper "$T/dry.out")" = "$TA"
t "dry: keeper found by the pane's last-typed client" test "$(jq -r .keeperHow "$T/dry.out")" = last-typed
t "dry: A is marked keep, B detach" test "$(jq -r --arg a "$TA" --arg b "$TB" '[(.clients[]|select(.tty==$a).action), (.clients[]|select(.tty==$b).action)]|join(",")' "$T/dry.out")" = keep,detach
t "dry: A's size is 100x30" test "$(jq -r --arg a "$TA" '.clients[]|select(.tty==$a).size' "$T/dry.out")" = 100x30
t "dry: B's size is 60x20" test "$(jq -r --arg b "$TB" '.clients[]|select(.tty==$b).size' "$T/dry.out")" = 60x20
t "dry: each row has activity, kind and addr" test "$(jq '[.clients[]|select(has("activity") and has("activityAgo") and (.kind=="local") and has("addr"))]|length' "$T/dry.out")" = 2
t "dry: nothing detached" has_clients "$(printf '%s\n%s\n' "$TA" "$TB" | sort | tr '\n' ' ' | sed 's/ $//')"
t "dry: no log row" test ! -s "$S/detach-others.jsonl"
typeA drytxt detach-others --dry-run
t "dry text: the KEEP line names A" grep -q "KEEP *$TA" "$T/drytxt.out"
t "dry text: the detach line names B" grep -q "detach *$TB" "$T/drytxt.out"

# ===== 2. the real run, typed through A: B detached, A kept, B's attach ended by a detach, not a kill
typeA run detach-others
t "run: exits 0" test "$(cat "$T/run.rc")" = 0
t "run: only A is left" waitfor 10 has_clients "$TA"
t "run: B's client ended (its outer pane is dead)" waitfor 10 test "$(to display-message -p -t "=B:" '#{pane_dead}')" = 1
t "run: B's client exited 0 on no signal: a detach, not a kill (got $(to display-message -p -t "=B:" 'status=#{pane_dead_status} signal=#{pane_dead_signal}'))" \
  test "$(to display-message -p -t "=B:" '#{pane_dead_status}:#{pane_dead_signal}')" = "0:"
echo "NOTE B's outer pane after the detach: $(to capture-pane -p -t "=B:" | grep -v '^$' | tr '\n' '|')"
t "run: one log row" test "$(wc -l < "$S/detach-others.jsonl" | tr -d ' ')" = 1
t "run: the row keeps A and detached B" test "$(jq -r '[.keeper, (.detached|map(.tty)|join(","))]|join(" ")' "$S/detach-others.jsonl")" = "$TA $TB"
t "run: the output says it detached B" grep -q "$TB" "$T/run.out"

# ===== 3. no keeper (run outside any fleet pane): refused, nothing detached
to respawn-pane -k -t "=B:" "$T/attach.sh"
t "setup: B is back" waitfor 10 nclients_is 2
TB=$(ptty B)  # a respawned pane gets a new pty, and under load its old number is gone (#805)
out=$(fl detach-others 2>&1); rc=$?
t "no keeper: refused with exit 2 (got $rc)" test "$rc" = 2
t "no keeper: points at --keep" bash -c 'printf "%s" "$1" | grep -q -- "--keep"' _ "$out"
t "no keeper: nothing detached" test "$(nclients)" = 2
t "no keeper: no new log row" test "$(wc -l < "$S/detach-others.jsonl" | tr -d ' ')" = 1
P=$(ti display-message -p -t "=$SESS:" '#{pane_id}')
out=$(env TMUX_PANE="$P" FLEET_STATE="$S" FLEET_TMUX_SOCKET="$IN" FLEET_TMUX_SESSION="$SESS" "$FLEET" detach-others 2>&1); rc=$?
t "foreign pane: TMUX_PANE of a fleet pane from another tty is no keeper (exit 2, got $rc)" test "$rc" = 2
t "foreign pane: nothing detached" test "$(nclients)" = 2

# ===== 4. --keep TTY from outside: the named client stays
out=$(fl detach-others --keep /dev/nope 2>&1); rc=$?
t "keep unknown: refused" test "$rc" != 0
t "keep unknown: nothing detached" test "$(nclients)" = 2
out=$(fl detach-others --keep "${TB#/dev/}" 2>&1); rc=$?
t "keep B (short tty): exits 0" test "$rc" = 0 || printf '%s\n' "$out"
t "keep B: only B is left" waitfor 10 has_clients "$TB"
t "keep B: the row says --keep" test "$(tail -1 "$S/detach-others.jsonl" | jq -r .keeperHow)" = keep

# ===== 5. lanes may look but not detach
to respawn-pane -k -t "=A:" "$T/attach.sh"
t "setup: A is back" waitfor 10 nclients_is 2
TA=$(ptty A)  # a respawned pane gets a new pty, and under load its old number is gone (#805)
out=$(env FLEET_ROLE=worker FLEET_NAME=w1 FLEET_STATE="$S" FLEET_TMUX_SOCKET="$IN" FLEET_TMUX_SESSION="$SESS" "$FLEET" detach-others --keep "$TA" 2>&1); rc=$?
t "lane: a worker's real run is refused" test "$rc" != 0
t "lane: nothing detached" test "$(nclients)" = 2
t "lane: a worker's dry run works" env FLEET_ROLE=worker FLEET_NAME=w1 FLEET_STATE="$S" FLEET_TMUX_SOCKET="$IN" FLEET_TMUX_SESSION="$SESS" "$FLEET" detach-others --dry-run

# ===== 6. fleet attach --only-me from the fleet pane: the others go, A stays attached
typeA only attach --only-me
t "attach --only-me inside: exits 0" test "$(cat "$T/only.rc")" = 0
t "attach --only-me inside: only A is left" waitfor 10 has_clients "$TA"

# ===== 7. fleet attach --detach-others from a fresh terminal: every other client goes, the new one attaches
to respawn-pane -k -t "=B:" "$T/attach.sh"
t "setup: B is back" waitfor 10 nclients_is 2
TB=$(ptty B)  # a respawned pane gets a new pty, and under load its old number is gone (#805)
cat > "$T/attach-c.sh" <<EOF
#!/usr/bin/env bash
unset TMUX TMUX_PANE
exec "$T/run.sh" attach --detach-others
EOF
chmod +x "$T/attach-c.sh"
to new-session -d -s C -x 90 -y 25 "$T/attach-c.sh"
TC=$(ptty C)
t "attach --detach-others outside: only the new client C is left" waitfor 10 has_clients "$TC"
t "attach --detach-others outside: logged with --keep none" test "$(tail -1 "$S/detach-others.jsonl" | jq -r '.keeperHow + " " + (.detached|length|tostring)')" = "none 2"

# ===== 8. --keep none detaches everyone
to respawn-pane -k -t "=A:" "$T/attach.sh"
t "setup: A is back" waitfor 10 nclients_is 2
TA=$(ptty A)  # a respawned pane gets a new pty, and under load its old number is gone (#805)
out=$(fl detach-others --keep none 2>&1); rc=$?
t "keep none: exits 0" test "$rc" = 0
t "keep none: no client left" waitfor 10 nclients_is 0

# ===== 9. the kind/addr classifier and the pick rule (pure functions)
py() { python3 -c "import sys; sys.path.insert(0, '$ROOT/lib'); import fleet_detach_others as d; $1"; }
t "classify: mosh by who host" test "$(py 'print(*d.classify(["bash","tmux"], "100.64.0.2 via mosh [4242]"))')" = "mosh 100.64.0.2"
t "classify: mosh by ancestor" test "$(py 'print(*d.classify(["tmux","bash","mosh-server"], ""))')" = "mosh -"
t "classify: ssh by who host" test "$(py 'print(*d.classify(["tmux","bash"], "100.64.0.3"))')" = "ssh 100.64.0.3"
t "classify: ssh by ancestor (sshd-session)" test "$(py 'print(*d.classify(["tmux","zsh","sshd-session"], ""))')" = "ssh -"
t "classify: local" test "$(py 'print(*d.classify(["tmux","zsh","login","Terminal"], ""))')" = "local -"
t "classify: a local X display host is not remote" test "$(py 'print(*d.classify(["tmux"], ":0"))')" = "local -"
t "who: parses macOS and Linux lines" test "$(py 'print(d.parse_who("me ttys003 Dec 14 20:01 (100.64.0.2)\nme pts/3 2026-12-14 20:01 (10.0.0.9 via mosh [77])\nme console Dec 1 09:00\n"))')" = "{'ttys003': '100.64.0.2', 'pts/3': '10.0.0.9 via mosh [77]'}"
t "pick: newest client on the pane's session" test "$(py 'print(d.pick_last_typed([{"tty":"/dev/a","session":"s","activity":5},{"tty":"/dev/b","session":"s","activity":9},{"tty":"/dev/c","session":"o","activity":20}], "s"))')" = /dev/b
t "pick: a tie is no keeper" test "$(py 'print(d.pick_last_typed([{"tty":"/dev/a","session":"s","activity":9},{"tty":"/dev/b","session":"s","activity":9}], "s"))')" = None

echo "detach-others: $PASSES passed, $FAILS failed"
[ "$FAILS" = 0 ]
