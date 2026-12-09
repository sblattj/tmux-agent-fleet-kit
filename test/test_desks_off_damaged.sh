#!/usr/bin/env bash
# Part of issue #505: a desks-off.json that is there but can't be read. ROUTE and DECIDE still start, with one WARN; a desk
# that may be off or retired doesn't come back by itself, and no command writes the file. Every case runs the real
# commands from a copy of the kit with its own VERSION (0.74.0 and 1.0.0), on a private tmux server with temp state and a
# stub claude. Messages that wait for the repair: test_desks_off_damaged.py.
# DESKS_DAMAGED_TEST_ROOT: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_DAMAGED_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
T=$(mktemp -d "${TMPDIR:-/tmp}/dskdmg.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=dskdmg-$$ FLEET_TMUX_SESSION=dkd FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_COST_MODE=off FLEET_TICK_NO_MESH_SCAN=1
export FLEET_LIVE_GLOB=$T/live/*.jsonl FLEET_STATE=$T/state-none
unset TMUX FLEET_ROLES_FILE
W=$T/work RF=$FLEET_CONFIG_DIR/roles.toml
mkdir -p "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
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

cat > "$T/bin/claude" <<'EOS'
#!/usr/bin/env bash
printf '> '
sleep 600
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_SCHEDULE_SPAWN=0

for v in 0.74.0 1.0.0; do
  mkdir -p "$T/kit-$v"
  (cd "$ROOT" && tar cf - --exclude ./.git --exclude ./test --exclude __pycache__ .) | tar xf - -C "$T/kit-$v"
  echo "$v" > "$T/kit-$v/VERSION"
done
fresh() { # case name: new state and a new tmux server
  kill_own_tmux "$FLEET_TMUX_SOCKET" >/dev/null 2>&1 || true
  reap_run_procs "$T/state-"
  export FLEET_STATE=$T/state-$1
  F=$FLEET_STATE/desks-off.json
  mkdir -p "$FLEET_STATE"; rm -f "$RF"
}
damage() { # kind: desks-off.json as a crash, a full disk or a slip of the hand leaves it
  rm -f "$F"
  case $1 in
    empty) : > "$F" ;;
    cut) printf '{"AUTH": {"since": "2026' > "$F" ;;
    list) echo '[]' > "$F" ;;
    null) echo null > "$F" ;;
    mode000) echo '{"AUTH": {}}' > "$F"; chmod 000 "$F" ;;
    dir) mkdir "$F" ;;
    deep) python3 -c 'import sys; open(sys.argv[1], "w").write("[" * 1000000 + "]" * 1000000)' "$F" ;;  # 3.14 parses 100000 levels
  esac
}
sig() { python3 -c 'import os, sys; s = os.lstat(sys.argv[1]); print(s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns)' "$F"; }
up() { "$FLEET" desks up --no-proof --dir "$W" "$@" 2>&1; }
status() { "$FLEET" desks status 2>&1; }
live() { status | awk '$2 == "live" {print $1}' | LC_ALL=C sort | tr '\n' ' '; }
warns() { printf '%s\n' "$1" | grep -c "^WARN .*desks-off.json can't be read"; }
tick() { FLEET_TICK_NO_UNREAD=1 "$FLEET" tick --no-hooks 2>/dev/null; }
kill_desks() { local p; for p in $(jq -r '.[].pane // empty' "$FLEET_STATE/roster.json"); do tm kill-pane -t "$p" 2>/dev/null; done; tm new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" 2>/dev/null; true; }
refused() { # label, command...: exit 1 with the reason, and no desk started
  local label=$1 out rc before; shift; before=$(live)
  out=$("$@" 2>&1 </dev/null); rc=$?
  eq "$label: refused" 1 "$rc"
  t "$label: says why" has "$out" "can't be read"
  eq "$label: starts nothing" "$before" "$(live)"
}
KINDS="empty cut list null mode000 dir deep"
[ "$(id -u)" != 0 ] || KINDS="empty cut list null dir deep"  # root reads a mode 000 file

for v in 0.74.0 1.0.0; do
  FLEET=$T/kit-$v/bin/fleet
  # ========================================================= 1. a fleet that never ran, each kind of damage
  for k in $KINDS; do
    fresh "$v-$k"; damage "$k"; before=$(sig)
    out=$(up); rc=$?
    eq "$v $k: desks up exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
    eq "$v $k: ROUTE and DECIDE start, nothing else" "DECIDE ROUTE " "$(live)"
    eq "$v $k: one WARN" 1 "$(warns "$out")"
    t "$v $k: it names the file" has "$out" "$F"
    t "$v $k: and shows valid content" has "$out" '"retired": true'
    out=$(status); rc=$?
    eq "$v $k: status exits 0 with one WARN" "0 1" "$rc $(warns "$out")"
    out=$("$FLEET" desks off-list); rc=$?
    eq "$v $k: off-list exits 0 with one WARN" "0 1" "$rc $(warns "$out")"
    t "$v $k: off-list doesn't say that no desk is off" bash -c '! grep -q "no desk is off" <<< "$1"' _ "$out"
    eq "$v $k: the file is as it was" "$before" "$(sig)"
    [ "$k" != mode000 ] || chmod 600 "$F"
  done

  # ========================================================= 2. a worker's launch brings up ROUTE and DECIDE
  fresh "$v-launch"; damage cut; echo hello > "$T/p.md"
  out=$("$FLEET" launch --dir "$W" --no-proof w1 prompt "$T/p.md" 2>&1 </dev/null); rc=$?
  eq "$v launch: exit 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
  eq "$v launch: one WARN" 1 "$(warns "$out")"
  eq "$v launch: ROUTE, DECIDE and the lane" "DECIDE ROUTE w1" "$(jq -r 'keys | join(" ")' "$FLEET_STATE/roster.json")"

  # ========================================================= 3. a fleet that ran, with AUTH off when the file broke
  fresh "$v-ran"
  out=$(up)
  if [ "$v" = 1.0.0 ]; then  # rows of old desks that were retired
    jq '. + ([("WATCH", "LEARN", "LISTEN", "BROWSE") as $d | {($d): {name: $d, role: ($d | ascii_downcase), cli: "claude", status: "parked", session_id: "s", dir: "/"}}] | add)' \
      "$FLEET_STATE/roster.json" > "$T/r" && cp "$T/r" "$FLEET_STATE/roster.json"
  fi
  "$FLEET" desks off AUTH --no-compact --yes >/dev/null 2>&1
  t "$v ran: AUTH was turned off" jq -e 'has("AUTH")' "$F"
  kill_desks; cp "$F" "$T/good.json"; damage cut; before=$(sig)
  out=$(tick)
  eq "$v ran: tick lists ROUTE and DECIDE as down" "WARN desks down: deskA (ROUTE dead, DECIDE dead); run fleet desks up" "$(grep '^WARN desks down' <<< "$out")"
  eq "$v ran: tick has the WARN once" 1 "$(warns "$out")"
  out=$("$FLEET" restore --dry-run --no-proof 2>&1)
  t "$v ran: the restore plan leaves AUTH alone and says why" bash -c 'grep -w AUTH <<< "$1" | grep -q "may be off or retired"' _ "$out"
  out=$("$FLEET" restore --no-proof 2>&1 </dev/null)
  eq "$v ran: restore brings back ROUTE and DECIDE" "DECIDE ROUTE " "$(live)"
  eq "$v ran: then tick lists no desk" "" "$(tick | grep '^WARN desks down')"
  out=$(up --resume)
  eq "$v ran: so does desks up --resume" "DECIDE ROUTE " "$(live)"
  echo 'desks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "INBOX"]' > "$RF"
  out=$(up)
  eq "$v ran: a roles.toml desks line starts no other desk" "DECIDE ROUTE " "$(live)"
  t "$v ran: and the run promises no INBOX" bash -c '! grep -q "INBOX starts" <<< "$1"' _ "$out"
  rm -f "$RF"
  out=$("$FLEET" send AUTH hello 2>&1 </dev/null)
  eq "$v ran: a message to AUTH doesn't bring it back" "DECIDE ROUTE " "$(live)"
  eq "$v ran: it waits in AUTH's inbox" 1 "$(grep -c '"hello"' "$FLEET_STATE/inbox/AUTH.jsonl")"
  refused "$v reopen AUTH" "$FLEET" reopen AUTH --no-proof
  refused "$v restart AUTH" "$FLEET" desks restart AUTH
  refused "$v --reopen AUTH" up --only AUTH --reopen AUTH --resume
  for d in WATCH LEARN LISTEN BROWSE; do
    refused "$v --only $d" up --only "$d"
    refused "$v reopen $d" "$FLEET" reopen "$d" --no-proof
  done
  out=$(up --only AUTH,WATCH); rc=$?
  eq "$v ran: the human's own --only AUTH starts it, and not WATCH" "0 AUTH DECIDE ROUTE " "$rc $(live)"
  eq "$v ran: the file is as it was" "$before" "$(sig)"
  for k in deep cut; do  # part of #505: every reader of the file, with one nested too deep for json.load too
    damage "$k"; before=$(sig)
    out=$(FLEET_TICK_NO_UNREAD=1 "$FLEET" tick 2>&1); rc=$?
    eq "$v $k: tick exits 0" 0 "$rc"; t "$v $k: tick shows no traceback" bash -c '! grep -q Traceback <<< "$1"' _ "$out"
    out=$("$FLEET" restore --dry-run --no-proof 2>&1); rc=$?
    eq "$v $k: restore --dry-run exits 0" 0 "$rc"; t "$v $k: restore shows no traceback" bash -c '! grep -q Traceback <<< "$1"' _ "$out"
    out=$("$FLEET" night on --dry-run 2>&1)
    t "$v $k: night on --dry-run shows no traceback" bash -c '! grep -q Traceback <<< "$1"' _ "$out"
    out=$(python3 "$T/kit-$v/lib/fleet_desks_off.py" is-off WATCH 2>&1)
    t "$v $k: the desks-off helper shows no traceback" bash -c '! grep -q Traceback <<< "$1"' _ "$out"
    eq "$v $k: the file is as it was" "$before" "$(sig)"
  done
  cp "$T/good.json" "$F"
  t "$v ran: control: with the file repaired there is no WARN" test "$(warns "$(status; up --dry-run; tick)")" = 0
done

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_desks_off_damaged.sh: all assertions"; exit 0; fi
echo "FAIL test_desks_off_damaged.sh: $FAILS failed"; exit 1
