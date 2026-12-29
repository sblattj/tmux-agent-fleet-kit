#!/usr/bin/env bash
# Tests for issue #165: `fleet outbox approve|send` must not trust FLEET_ROLE from the env. Unsetting it (`env -u`) or
# forging it (FLEET_ROLE=outbox) from a lane is refused; the caller is read from its process ancestry (roster lane
# pids, each ancestor's launch env) and from the fleet's tmux server. Every caller runs under a real, detached parent
# (test/fleet_as.py), so the result doesn't depend on whether a fleet lane runs this suite. Temp FLEET_STATE,
# FLEET_CONFIG_DIR and tmux socket; the send command is a fake script that writes a local file.
# OUTBOX_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
unset CODEX_THREAD_ID CODEX_SESSION_ID
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${OUTBOX_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/obtrust.XXXXXX")
SOCK=obtrust-$$
export FLEET_TMUX_SOCKET=$SOCK
export FLEET_TMUX_SESSION=obt
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/config
export FLEET_SIDE_WATCH_SPAWN=0
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_OUTBOX_CONFIG FLEET_ROLES_FILE FLEET_COST_MODE
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/bin" "$T/stub"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap processes that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
as() { local mode=$1; shift; python3 "$HERE/fleet_as.py" "$mode" -- "$@"; }
sent() { [ -f "$T/sent.log" ] && wc -l < "$T/sent.log" | tr -d ' ' || echo 0; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/bin/fake-send" <<EOS
#!/usr/bin/env bash
# fake chat: records the call locally; never talks to any chat app
printf '%s\n' "\$*" >> "$T/sent.log"
echo '{"sent": true, "messageId": "mid-1"}'
EOS
chmod +x "$T/bin/fake-send"
printf '{"switches": {"teams": true}, "replies": {"teams": {"command": ["python3", "%s", "{thread}"]}}, "send": {"enabled": true, "snapshot": true, "command": ["%s", "{id}", "{approval_file}"]}}\n' "$HERE/outbox_reader.py" "$T/bin/fake-send" \
  > "$FLEET_CONFIG_DIR/outbox.json"
for m in m1 m2 m30 m4 m50 m6 m7 m8 m9 m10 m11; do
  printf 'note %s for the chat\n' "$m" > "$T/$m.txt"
  "$FLEET" outbox add "$m" --app teams --chat "chat-$m" --thread "t-$m" --text-file "$T/$m.txt" >/dev/null 2>&1
  "$FLEET" outbox verify "$m" >/dev/null 2>&1
done
napprovals() { cat "$FLEET_STATE"/outbox/approvals.jsonl 2>/dev/null | wc -l | tr -d ' '; }

# ---- (1) a worker lane that unsets FLEET_ROLE is still that lane
out=$(as lane:worker:W1 env -u FLEET_ROLE "$FLEET" outbox approve m1 --words "send it" 2>&1); rc=$?
eq "worker lane + env -u FLEET_ROLE: approve refused (exit 1)" 1 "$rc"
t "it names the lane it runs under" has "$out" "runs under lane W1"
out=$(as lane:worker:W1 env -u FLEET_ROLE "$FLEET" outbox send m1 2>&1); rc=$?
eq "worker lane + env -u FLEET_ROLE: send refused (exit 1)" 1 "$rc"

# ---- (2) a worker lane that sets FLEET_ROLE=outbox is still that lane
out=$(as lane:worker:W1 env FLEET_ROLE=decide "$FLEET" outbox approve m4 --words "send it" 2>&1); rc=$?
eq "worker lane + FLEET_ROLE=decide: approve refused (exit 1)" 1 "$rc"
out=$(as lane:worker:W1 env FLEET_ROLE=outbox FLEET_NAME=OUTBOX "$FLEET" outbox send m4 2>&1); rc=$?
eq "worker lane + FLEET_ROLE=outbox: send refused (exit 1)" 1 "$rc"

# ---- (3) each kind of evidence alone is enough to refuse
out=$(as roster:worker:W2 "$FLEET" outbox approve m50 --words "send it" 2>&1); rc=$?
eq "a roster worker pid above, no FLEET_ROLE anywhere: refused (exit 1)" 1 "$rc"
out=$(as env:worker env -u FLEET_ROLE "$FLEET" outbox approve m6 --words "send it" 2>&1); rc=$?
eq "an ancestor launched with FLEET_ROLE=worker, not in the roster: refused (exit 1)" 1 "$rc"
t "it says an ancestor was launched with FLEET_ROLE=worker" has "$out" "launched with FLEET_ROLE=worker"
out=$(FLEET_ROLE=decide as human "$FLEET" outbox approve m7 --words "send it" 2>&1); rc=$?
eq "FLEET_ROLE=decide with no DECIDE lane above: refused (exit 1)" 1 "$rc"

# ---- (4) a PATH stub for ps can't empty the ancestry
printf '#!/bin/sh\nexit 0\n' > "$T/stub/ps"; chmod +x "$T/stub/ps"
out=$(as lane:worker:W1 env -u FLEET_ROLE PATH="$T/stub:$PATH" "$FLEET" outbox approve m8 --words "send it" 2>&1); rc=$?
eq "worker lane + a stub ps first on PATH: refused (exit 1)" 1 "$rc"
eq "no refused call wrote an approval" 0 "$(napprovals)"
eq "no refused call ran the send command" 0 "$(sent)"

# ---- (5) the two trusted desks and the local shell see the exact same draft
preview() { as lane:decide:DECIDE "$FLEET" outbox preview "$1"; }
card=$(preview m1)
token=$(jq -er .version <<<"$card")
words="send $(jq -er .number <<<"$card")"
out=$(as human "$FLEET" outbox approve m1 --version "$token" --words "$words" 2>&1); rc=$?
eq "the local shell cannot approve the displayed draft" 1 "$rc"
out=$(as lane:outbox:OUTBOX "$FLEET" outbox approve m1 --version "$token" --words "$words" 2>&1); rc=$?
eq "OUTBOX cannot approve the displayed draft" 1 "$rc"
# the refusal's hint reads the Claude folder of every running process; one of a real session here would end a test copy
# of the kit with 3 before the refusal is printed, so this call may read those records, never write them (#1140)
as roster:decide:DECIDE env FLEET_REAL_RECORDS=read "$FLEET" outbox preview m1 >/dev/null 2>&1; rc=$?
eq "control: the same PID with its real registration time passes the desk check" 0 "$rc"
out=$(FLEET_TEST_ROSTER_AT=2020-01-01T00:00:00Z as roster:decide:DECIDE env FLEET_REAL_RECORDS=read "$FLEET" outbox approve m1 --version "$token" --words "$words" 2>&1); rc=$?
eq "a live PID reused after its DECIDE roster registration cannot approve" 1 "$rc"
t "it is refused as not the live DECIDE desk" has "$out" "approve: requires the live DECIDE desk"
out=$(as lane:decide:DECIDE "$FLEET" outbox approve m1 --version "$token" --words "$words" 2>&1); rc=$?
eq "control: DECIDE approves the displayed draft" 0 "$rc"
out=$(as human "$FLEET" outbox send m1 2>&1); rc=$?
eq "the local shell cannot spend the approval" 1 "$rc"
out=$(as lane:worker:W1 env FLEET_ROLE=outbox "$FLEET" outbox send m1 2>&1); rc=$?
eq "a worker impersonating OUTBOX cannot spend the approval" 1 "$rc"
eq "neither impersonator ran the adapter" 0 "$(sent)"
out=$(as lane:outbox:OUTBOX "$FLEET" outbox send m1 2>&1); rc=$?
eq "control: OUTBOX spends the approval" 0 "$rc"
eq "control: the send command ran once" 1 "$(sent)"
card=$(preview m9)
pane_token=$(jq -er .version <<<"$card")
pane_words="send $(jq -er .number <<<"$card")"

# ---- (6) a pane of the fleet's tmux server that is no lane is not the human's shell
env -u FLEET_ROLE -u FLEET_NAME -u TMUX -u TMUX_PANE tmux -L "$SOCK" new-session -d -s obt -n lane1 "sleep 600"
lane_pid=$(tmux -L "$SOCK" display-message -p -t obt:lane1 '#{pane_pid}')
jq -n --argjson p "$lane_pid" '{lane1: {name: "lane1", role: "worker", pid: $p, cli: "test"}}' > "$FLEET_STATE/roster.json"
pane_try() { # MSG ROLE|- ENV... : run approve MSG in a new pane of the server (ENV words go before it); with a ROLE,
  # the new pane is first registered with tmux pane identity, optionally plus its live PID, and runs that lane's
  # launch script, or the one of lane $RUNS (issue #388). VERB=mark-sent runs that instead of approve. Prints "rc output"
  local msg=$1 role=$2 id script pid=0 words="--words '$pane_words'"; shift 2
  [ "${VERB:-approve}" = approve ] || words=
  rm -f "$T/pane.out" "$T/pane.rc" "$T/go" "$T/cli.pid"
  script=$FLEET_STATE/launch/${RUNS:-p-$role}.sh; mkdir -p "$FLEET_STATE/launch"
  local run="while [ ! -e '$T/go' ]; do sleep 0.1; done; $* '$FLEET' outbox ${VERB:-approve} $msg --version '$pane_token' $words > '$T/pane.out' 2>&1; echo \$? > '$T/pane.rc'"
  if [ -n "${PANE_AT:-}" ]; then
    printf '%s\n' "echo \$\$ > '$T/cli.pid'" "$run" > "$script.child"
    printf '%s\n' "bash '$script.child'; exit \$?" > "$script"
  else
    printf '%s\n' "$run" > "$script"
  fi
  if [ "$role" = - ]; then id=$(tmux -L "$SOCK" new-window -d -P -F '#{pane_id}' -t obt: "$(cat "$script")")
  else id=$(tmux -L "$SOCK" new-window -d -P -F '#{pane_id}' -t obt: "bash $script"); fi
  if [ "$role" != - ]; then
    if [ -n "${PANE_AT:-}" ]; then
      for _ in $(seq 1 30); do [ -s "$T/cli.pid" ] && break; sleep 0.1; done
      pid=$(cat "$T/cli.pid") || return 1
      if [ "$PANE_AT" = now ]; then PANE_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ); fi
    fi
    jq --arg id "$id" --arg r "$role" --arg at "${PANE_AT:-}" --argjson pid "$pid" '
      . + {("p-" + $r): ({name: ("p-" + $r), role: $r, pane: $id, cli: "codex"} +
        if $pid > 0 then {pid:$pid, at:$at, cli:"claude"} else {} end)}' \
      "$FLEET_STATE/roster.json" > "$T/r.json" && mv "$T/r.json" "$FLEET_STATE/roster.json"
  fi
  touch "$T/go"
  for _ in $(seq 1 100); do [ -s "$T/pane.rc" ] && break; sleep 0.2; done
  if [ "$role" != - ]; then
    jq --arg r "p-$role" 'del(.[$r])' "$FLEET_STATE/roster.json" > "$T/r.json" && mv "$T/r.json" "$FLEET_STATE/roster.json"
  fi
  printf '%s %s' "$(cat "$T/pane.rc" 2>/dev/null || echo timeout)" "$(cat "$T/pane.out" 2>/dev/null)"
}
out=$(pane_try m30 - env -u FLEET_ROLE)
eq "an unknown pane in the fleet's tmux server: approve refused (exit 1)" 1 "${out%% *}"
t "it says the pane is in the fleet's tmux server" has "$out" "pane of the fleet's tmux server"
out=$(pane_try m30 - env FLEET_ROLE=outbox)
eq "an unknown pane in the fleet's tmux server with FLEET_ROLE=outbox: refused (exit 1)" 1 "${out%% *}"

# ---- (7) lanes with no recorded CLI pid (codex, opencode, kiro, agy) are named by their roster pane
out=$(pane_try m10 worker env -u FLEET_ROLE)
eq "a pane-only worker lane + env -u FLEET_ROLE: refused (exit 1)" 1 "${out%% *}"
t "it names the pane's lane" has "$out" "runs under lane p-worker"
out=$(pane_try m10 worker env FLEET_ROLE=decide)
eq "a pane-only worker lane + FLEET_ROLE=decide: refused (exit 1)" 1 "${out%% *}"
out=$(pane_try m9 decide env FLEET_ROLE=decide FLEET_NAME=DECIDE)
eq "control: a pane-only DECIDE lane (no pid, like codex) approves (exit 0)" 0 "${out%% *}"
out=$(RUNS=other pane_try m9 decide env FLEET_ROLE=decide FLEET_NAME=DECIDE)
eq "issue #388: another lane on an old OUTBOX row's pane id: refused (exit 1)" 1 "${out%% *}"

card=$(preview m10)
pane_token=$(jq -er .version <<<"$card")
pane_words="send $(jq -er .number <<<"$card")"
out=$(PANE_AT=2020-01-01T00:00:00Z pane_try m10 decide env FLEET_ROLE=decide FLEET_NAME=DECIDE)
eq "a desk with both pane and a recycled pid is refused" 1 "${out%% *}"
card=$(preview m11)
pane_token=$(jq -er .version <<<"$card")
pane_words="send $(jq -er .number <<<"$card")"
out=$(PANE_AT=now pane_try m11 decide env FLEET_ROLE=decide FLEET_NAME=DECIDE)
eq "control: a desk with both pane and a live registered pid approves" 0 "${out%% *}"

# issue #503: Codex has no rule for approve and mark-sent, so for a Codex lane this check is the only layer
card=$(preview m8)
pane_token=$(jq -er .version <<<"$card")
pane_words="send $(jq -er .number <<<"$card")"
rows=$(napprovals)
for r in worker route watch; do
  for v in approve mark-sent; do
    for e in "FLEET_ROLE=$r" "-u FLEET_ROLE" "FLEET_ROLE=decide FLEET_NAME=DECIDE"; do
      # shellcheck disable=SC2086
      out=$(VERB=$v pane_try m8 "$r" env $e)
      eq "#503 a pane-only $r lane, env $e: $v refused (exit 1)" 1 "${out%% *}"
      # a lane that states its own role is refused by that alone; a hidden or claimed one only by its pane
      [ "$e" = "FLEET_ROLE=$r" ] || t "#503 $v, env $e: it names the lane p-$r" has "$out" "runs under lane p-$r"
    done
  done
done
eq "#503 nothing was approved" "$rows" "$(napprovals)"
eq "#503 the draft is still open" verified "$(jq -r .m8.state "$FLEET_STATE/outbox/ledger.json")"
out=$(pane_try m8 decide env FLEET_ROLE=decide FLEET_NAME=DECIDE)
eq "#503 control: the pane-only DECIDE approves that same card" 0 "${out%% *}"
out=$(VERB=mark-sent pane_try m8 decide env FLEET_ROLE=decide FLEET_NAME=DECIDE)
# #619: the trusted pane is not refused (exit 1); a bare mark-sent from DECIDE asks the human first (exit 3)
eq "#503 control: and asks before marking it sent" 3 "${out%% *}"
t "#503 control: the ask names confirm sent" has "$out" "confirm sent"

echo '{}' > "$FLEET_STATE/roster.json"
out=$(pane_try m11 worker env -u FLEET_ROLE)
eq "a pane-only worker lane in a fleet with no CLI pids (all codex): refused (exit 1)" 1 "${out%% *}"
t "it names the pane's lane there too" has "$out" "runs under lane p-worker"
out=$(pane_try m30 - env -u FLEET_ROLE)
eq "the same pane with no live lane still cannot approve (exit 1)" 1 "${out%% *}"

# ---- (8) if ps fails the answer is no (fail closed); unit-level, no env seam in the command
out=$(cd "$HERE/.." && python3 -c '
import sys; sys.path.insert(0, "lib"); import fleet_outbox as o, fleet_caller
def boom(args): raise OSError("ps is gone")
fleet_caller._ps = boom
try:
    o.require_sender("approve"); print("ALLOWED")
except o.Fail as e:
    print("REFUSED", e)
' 2>&1)
t "a ps failure refuses approve" has "$out" "REFUSED approve: could not resolve the calling desk"

# ---- (9) issue #503: a real launch whose CLI starts seconds after its pane still counts as the live desk. The slow
# mkdir holds up the lane script before the CLI; the stub CLI runs the desk's command from its own process.
mkdir -p "$T/slow" "$T/home/.claude/projects/p"
cat > "$T/slow/mkdir" <<EOS
#!/bin/sh
[ "\$FLEET_NAME" != DECIDE ] || sleep 3
exec /bin/mkdir "\$@"
EOS
cat > "$T/slow/claude" <<EOS
#!/usr/bin/env bash
id=; for a in "\$@"; do [ "\$id" != next ] || { : > "$T/home/.claude/projects/p/\$a.jsonl"; break; }; [ "\$a" != --session-id ] || id=next; done
printf '> '
while [ ! -e "$T/late.go" ]; do sleep .1; done
"$FLEET" outbox preview m4 > "$T/late.out" 2>&1; echo "\$?" > "$T/late.rc.tmp"; mv "$T/late.rc.tmp" "$T/late.rc"
sleep 300
EOS
chmod +x "$T/slow/mkdir" "$T/slow/claude"
echo '{}' > "$FLEET_STATE/roster.json"
printf 'Run the desk.\n' > "$T/late.txt"
tmux -L "$SOCK" set-environment -g PATH "$T/slow:$PATH" 2>/dev/null
out=$(env HOME="$T/home" PATH="$T/slow:$PATH" FLEET_CLAUDE_BIN="$T/slow/claude" FLEET_PROOF_TIMEOUT=40 FLEET_NO_DESKS=1 \
  "$FLEET" launch --cli claude --dir "$T" --role decide DECIDE prompt "$T/late.txt" 2>&1); rc=$?
eq "a late CLI: the launch passes its proof ($(printf '%s' "$out" | tail -1 | cut -c1-120))" 0 "$rc"
: > "$T/late.go"
for _ in $(seq 200); do [ ! -e "$T/late.rc" ] || break; sleep .1; done
eq "a late CLI is the live DECIDE: its preview works ($(head -c 160 "$T/late.out" 2>/dev/null))" 0 "$(cat "$T/late.rc" 2>/dev/null)"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
