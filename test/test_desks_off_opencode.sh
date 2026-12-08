#!/usr/bin/env bash
# issue #479: an OpenCode desk whose session id is unknown. `fleet desks off` was asked for by a person: one look for the
# id, then the desk is closed with a WARN that its id is lost, and `fleet desks on` starts a new session. `fleet night on`
# leaves it up and says so in one line. Control: a desk whose server answers keeps its id and resumes it. Real `fleet desks
# up`, the stub opencode, a private tmux server, temp state. DESKS_OFF_TEST_KIT runs another tree. Exit 1 on any FAIL.
GAP=oc
. "$(dirname "$0")/desks_off_gap_common.sh"
export FLEET_PROOF_TIMEOUT=3 FLEET_PARK_CC_GAP=0.1 FLEET_PARK_WAIT=5 FLEET_OPENCODE_SID_WAIT=60 FLEET_DESKS_OFF_COMPACT_WAIT=3
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexec python3 %q "$@"\n' "$FLEET_STATE" "$HERE/stubs/opencode-server" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
printf '{"OC_STUB_DELAY": "0", "OC_STUB_STATUS": "0"}\n' > "$FLEET_STATE/oc-stub.json"
change() { jq "$1" "$R" > "$R.t" && mv "$R.t" "$R"; }
isoff() { jq -r 'has("OUTBOX")' "$FLEET_STATE/desks-off.json" 2>/dev/null || echo false; }
gone() { local i; for i in $(seq 1 20); do kill -0 "$1" 2>/dev/null || return 0; sleep 0.1; done; return 1; }
answers() { curl -s --max-time 2 "http://127.0.0.1:$1/session" | grep -q ses_; }
ready() { # why: OUTBOX runs with its session there and no id in its row, which WHY keeps unknown; sets pane, port and pid
  local i
  pane=$(rget OUTBOX pane); port=$(rget OUTBOX port)
  for i in $(seq 1 60); do answers "$port" && break; sleep 0.5; done
  pid=$(tm display-message -p -t "$pane" '#{pane_pid}')
  change '.OUTBOX.session_id = null'
  rm -f "$FLEET_STATE/oc-bad"
  case $1 in silent) printf '500 /session' > "$FLEET_STATE/oc-bad" ;; older) change '.OUTBOX.sidSince = null' ;; esac
  eq "control ($1): OUTBOX runs on opencode with no id" "live/opencode/" "$(st OUTBOX)/$(rget OUTBOX cli)/$(rget OUTBOX session_id)"
}
on() { # label: turn OUTBOX on again and check that it is a new session
  rm -f "$FLEET_STATE/oc-bad"
  out=$("$FLEET" desks on OUTBOX --no-proof 2>&1); rc=$?
  eq "$1: desks on brings it back" "0/live/false" "$rc/$(st OUTBOX)/$(isoff)" || show "$out"
  t "$1: it has a live pane" alive "$(rget OUTBOX pane)" || show "$out"
  t "$1: it says a new session, not a resumed one" has "$out" "OK OUTBOX on (a new session)" || show "$out"
  t "$1: opencode got no session to resume" bash -c '[ -s "$1" ] && ! grep -qx -- -s "$1"' _ "$FLEET_STATE/oc-argv/$(rget OUTBOX port)"
}

out=$(desks_up); rc=$?
t "setup: desks up exits 0" test $rc -eq 0 || show "$out"
"$FLEET" stop OUTBOX >/dev/null 2>&1
out=$(desks_up --only OUTBOX --cli opencode)
WARNING="parking it without its session id, so that id is lost and its next start is a new session"

# ---- (1) night never loses a session by itself
for why in silent older; do
  ready "$why"; before=$(jq -cS .OUTBOX "$R")
  if [ "$why" = silent ]; then w=2; else w=60; fi
  s=$(date +%s); out=$(FLEET_OPENCODE_SID_WAIT=$w "$FLEET" night on --desks OUTBOX --no-compact 2>&1); rc=$?; s=$(( $(date +%s) - s ))
  t "night on ($why): says that not all of it worked" test "$rc" -ne 0 || show "$out"
  eq "night on ($why): the desk stays up" "live/false" "$(st OUTBOX)/$(isoff)" || show "$out"
  t "night on ($why): its process still runs" kill -0 "$pid"; t "night on ($why): so does its pane" alive "$pane"
  eq "night on ($why): its row is as before" "$before" "$(jq -cS .OUTBOX "$R")"
  eq "night on ($why): one line says it stays up and names desks off" 1 \
    "$(printf '%s\n' "$out" | grep -F "WARN OUTBOX stays up, its OpenCode session id is unknown: " | grep -cF "fleet desks off OUTBOX turns it off anyway")" || show "$out"
  eq "night on ($why): no other line is about it, and none names --force" 1/0 \
    "$(printf '%s\n' "$out" | sed 1d | grep -c OUTBOX)/$(printf '%s\n' "$out" | grep -cF -- --force)" || show "$out"
  [ "$why" = silent ] || t "night on ($why): at once, not after the wait (${s}s)" test "$s" -lt 50
  eq "night on ($why): night is on and did not take it" 'true/[]' "$("$FLEET" night status --json | jq -r '"\(.on)/\(.desks | tojson)"')"
  out=$("$FLEET" night off --no-proof 2>&1); rc=$?
  eq "night off ($why): leaves the desk alone" "0/live/$pane" "$rc/$(st OUTBOX)/$(rget OUTBOX pane)" || show "$out"
done

# ---- (2) the refusal of a plain park names the way out that works; the internal flag counts only for a desk that is off
out=$("$FLEET" desks off OUTBOX --no-compact --bad-flag 2>&1); eq "control: an unknown flag changes nothing" "live/false" "$(st OUTBOX)/$(isoff)"
printf '[idle_park]\noutbox = "1h"\n' > "$T/idle.toml"
for flag in "" --lose-session; do
  out=$(FLEET_ROLES_FILE=$T/idle.toml "$FLEET" park OUTBOX --no-compact $flag 2>&1); rc=$?
  eq "park of an idle_park desk ${flag:-without the flag}: refuses" "1/live" "$rc/$(st OUTBOX)" || show "$out"
  t "  it names desks off" has "$out" "fleet desks off OUTBOX turns it off anyway" || show "$out"
done

# ---- (3) a person asked: one look, a WARN, and the desk is closed
for why in older silent; do for mode in compact no-compact; do
  ready "$why"
  flag=; [ "$mode" = compact ] || flag=--no-compact
  s=$(date +%s); out=$("$FLEET" desks off OUTBOX $flag 2>&1); rc=$?; s=$(( $(date +%s) - s ))
  eq "desks off ($why, $mode): the desk is off" "0/parked/true" "$rc/$(st OUTBOX)/$(isoff)" || show "$out"
  eq "desks off ($why, $mode): one WARN says the id is lost and the next start is a new session" 1 "$(printf '%s\n' "$out" | grep -cF "$WARNING")" || show "$out"
  t "desks off ($why, $mode): after one look, not the wait (${s}s)" test "$s" -lt 50
  t "desks off ($why, $mode): its process is gone" gone "$pid"
  t "desks off ($why, $mode): so is its server" bash -c '! curl -s --max-time 2 "http://127.0.0.1:$1/session"' _ "$port"
  on "after desks off ($why, $mode)"
done; done

# ---- (4) control: a server that answers gives the id, and the desk resumes it
ready none
out=$("$FLEET" desks off OUTBOX --no-compact 2>&1); rc=$?
eq "control: a desk whose server answers keeps its id" "0/parked/ses_MINE$port" "$rc/$(st OUTBOX)/$(rget OUTBOX session_id)" || show "$out"
t "control: no WARN about a lost id" hasnot "$out" "is lost" || show "$out"
printf '{"OC_STUB_DELAY": "0", "OC_STUB_STATUS": "0", "OC_STUB_KNOWN": "ses_MINE%s"}\n' "$port" > "$FLEET_STATE/oc-stub.json"
out=$("$FLEET" desks on OUTBOX --no-proof 2>&1); rc=$?
t "control: it resumes that session and says so" has "$out" "OK OUTBOX on (resumed its session)" || show "$out"
t "control: opencode got that id" grep -qx "ses_MINE$port" "$FLEET_STATE/oc-argv/$(rget OUTBOX port)"

finish
