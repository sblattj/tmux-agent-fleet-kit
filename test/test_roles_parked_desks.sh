#!/usr/bin/env bash
# Issue #143 follow-up: a desk parked by roles.toml idle_park, or left out of the roles.toml desks list, is a legitimate
# state everywhere else in the kit. (1) `fleet tick` does not report it in `WARN desks down`; (2) `fleet desks up`
# (with or without --resume) leaves a parked idle_park desk parked instead of clobbering it with a fresh launch;
# (3) `fleet restore` plans skip for it; (4) `fleet reopen` of a desk (and a message by `fleet send`) brings it back
# into its desk window (deskA / deskB), not a stray window. Controls: with no roles.toml (or idle_park off) every
# check shows today's behavior. Real `fleet desks up` on a private tmux server with a stub claude, temp state and homes.
# PARKED_DESKS_TEST_KIT runs another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${PARKED_DESKS_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
LC=$KIT/bin/fleet-lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/pkdesk.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=pkdesk-$$
export FLEET_TMUX_SESSION=pkd
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
NOFILE=$T/absent/roles.toml
export FLEET_ROLES_FILE=$NOFILE
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude (paths baked in: a tmux window does not inherit this shell's env): record argv per lane, then idle
cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n"
printf '> '
sleep 600
EOF
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
winof() { tm display-message -p -t "$1" '#{window_name}' 2>/dev/null; }
alive() { tm list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$1 0"; }
tickw() { "$LC" tick --no-hooks 2>/dev/null | grep '^WARN desks down' || true; }
plan() { "$LC" restore --dry-run --no-proof 2>&1; }
up_dry() { "$FLEET" desks up --no-proof --dir "$W" --dry-run "$@" 2>&1; }
wfile() { printf '%s\n' "$2" > "$1"; }
# each section starts from AUTH parked with no pane, so a red run (older tree) of one item does not taint the next
repark_auth() {
  local p; p=$(rget AUTH pane)
  if [ -n "$p" ] && alive "$p"; then tm kill-pane -t "$p"; fi
  jq '.AUTH.status = "parked"' "$R" > "$R.t" && mv "$R.t" "$R"
}

# ---- the fleet: six live desks, each with a transcript so a resume has something to resume
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
t "desks up (stub claude) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for n in ROUTE DECIDE AUTH OUTBOX; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$n" session_id).jsonl"
done
eq "AUTH starts in window deskA" deskA "$(winof "$(rget AUTH pane)")"
eq "control: no desks-down warning with six live desks" "" "$(tickw)"

F=$T/roles.toml
wfile "$F" '[idle_park]
auth = "15m"'
export FLEET_ROLES_FILE=$F
out=$("$LC" park AUTH --no-compact 2>&1); rc=$?
t "park AUTH (idle_park 15m) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "AUTH is parked" parked "$(rget AUTH status)"
AUTH_OLD=$(rget AUTH pane)
t "AUTH's pane is gone" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$AUTH_OLD"

# ---- (1) tick's desks-down line
eq "(1) idle_park AUTH parked: no desks-down warning" "" "$(tickw)"
# issue #147: fleet park stamped idleParked true, so AUTH stays parked by design with the file gone or idle_park off
# (test_cost_mode_lifecycle.sh covers that in full). The controls below are about a row from before the stamp (the
# #143 rule: parked AND idle_park set now), so drop the stamp for the rest of this file
eq "(1) park stamped AUTH idleParked true" true "$(rget AUTH idleParked)"
eq "(1) stamped AUTH, no file: still no desks-down warning" "" "$(FLEET_ROLES_FILE=$NOFILE tickw)"
jq '.AUTH |= del(.idleParked)' "$R" > "$R.t" && mv "$R.t" "$R"
eq "(1) no file: today's warning for the parked AUTH" "WARN desks down: deskA (AUTH missing); run fleet desks up" \
  "$(FLEET_ROLES_FILE=$NOFILE tickw)"
wfile "$T/off.toml" '[idle_park]
auth = "off"
watch = "15m"'
eq "(1) idle_park off for auth: the parked AUTH still warns" "WARN desks down: deskA (AUTH missing); run fleet desks up" \
  "$(FLEET_ROLES_FILE=$T/off.toml tickw)"
# OUTBOX goes down; a desks list without OUTBOX does not count it
tm kill-pane -t "$(rget OUTBOX pane)"
eq "(1) no file: dead OUTBOX warns" "WARN desks down: deskA (AUTH missing); deskC (OUTBOX dead); run fleet desks up" \
  "$(FLEET_ROLES_FILE=$NOFILE tickw)"
wfile "$F" 'desks = ["ROUTE", "DECIDE", "AUTH", "INBOX"]
[idle_park]
auth = "15m"'
eq "(1) OUTBOX not in roles.toml desks and AUTH idle-parked: no warning" "" "$(tickw)"
wfile "$T/nb.toml" 'desks = ["ROUTE", "DECIDE", "AUTH", "INBOX"]'
eq "(1) desks list without idle_park: AUTH warns, OUTBOX does not" "WARN desks down: deskA (AUTH missing); run fleet desks up" \
  "$(FLEET_ROLES_FILE=$T/nb.toml tickw)"

# ---- (2) desks up leaves an idle-parked desk parked
out=$(up_dry)
t "(2) desks up: AUTH reported parked by design" has "$out" "AUTH parked (roles.toml idle_park): a message reopens it"
t "(2) desks up: no AUTH launch" bash -c '! printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role auth "' _ "$out"
t "(2) desks up: no deskA tidy without AUTH" hasnot "$out" "tidy layout AUTH over ROUTE"
out=$(up_dry --resume)
t "(2) desks up --resume: AUTH reported parked by design" has "$out" "AUTH parked (roles.toml idle_park): a message reopens it"
t "(2) desks up --resume: no AUTH launch or resume" bash -c '! printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role auth "' _ "$out"
out=$(FLEET_ROLES_FILE=$NOFILE up_dry)
t "(2) control, no file: desks up launches the parked AUTH (today)" bash -c 'printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role auth "' _ "$out"
out=$(FLEET_ROLES_FILE=$T/off.toml up_dry)
t "(2) control, idle_park off: desks up launches AUTH" bash -c 'printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role auth "' _ "$out"
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
t "(2) real desks up exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "(2) real desks up: AUTH still parked" parked "$(rget AUTH status)"
eq "(2) real desks up: AUTH's roster pane untouched" "$AUTH_OLD" "$(rget AUTH pane)"
t "(2) real desks up: OUTBOX left down by the file" has "$out" "OUTBOX not in roles.toml desks: left down"

# ---- (3) restore plan
repark_auth; AUTH_OLD=$(rget AUTH pane)
out=$(plan)
t "(3) restore: AUTH skip, parked by design" bash -c 'printf "%s\n" "$1" | grep -qx "AUTH  skip  desk parked (roles.toml idle_park); a message reopens it"' _ "$out"
t "(3) restore: OUTBOX skip, not in roles.toml desks" bash -c 'printf "%s\n" "$1" | grep -qx "OUTBOX  skip  not in roles.toml desks"' _ "$out"
t "(3) restore: no desks up run" hasnot "$out" "would run: fleet desks up"
out=$(FLEET_ROLES_FILE=$NOFILE plan)
t "(3) control, no file: AUTH desk pane dead" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH  desk  desk pane dead"' _ "$out"
t "(3) control, no file: OUTBOX desk pane dead" bash -c 'printf "%s\n" "$1" | grep -q "^OUTBOX  desk  desk pane dead"' _ "$out"
out=$(FLEET_ROLES_FILE=$T/off.toml plan)
t "(3) control, idle_park off: AUTH desk pane dead" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH  desk  desk pane dead"' _ "$out"

# ---- (4) reopen brings AUTH back into window deskA
repark_auth; AUTH_OLD=$(rget AUTH pane)
out=$("$LC" reopen AUTH --for-message --no-proof 2>&1); rc=$?
t "(4) reopen AUTH exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "(4) reopen AUTH: status live" live "$(rget AUTH status)"
P=$(rget AUTH pane)
t "(4) reopen AUTH: a new live pane" bash -c '[ -n "$1" ] && [ "$1" != "$2" ]' _ "$P" "$AUTH_OLD"
t "(4) reopen AUTH: the pane is alive" alive "$P"
eq "(4) reopen AUTH: its pane is in window deskA" deskA "$(winof "$P")"
eq "(4) reopen AUTH: it resumed its own session" "$(rget AUTH session_id)" "$(awk 'p {print; exit} $0=="--resume" {p=1}' "$T/argv/AUTH" 2>/dev/null)"
eq "(4) reopen AUTH: no stray AUTH window" 0 "$(tm list-windows -t "=$FLEET_TMUX_SESSION" -F '#{window_name}' | grep -cx AUTH)"
eq "(4) deskA holds ROUTE DECIDE AUTH (3 panes)" 3 "$(tm list-panes -t "$P" -F x | wc -l | tr -d ' ')"
eq "(4) after reopen: no desks-down warning" "" "$(tickw)"

# (4b) the message path: fleet send to the parked AUTH reopens it (mesh deliver -> fleet reopen --for-message)
out=$("$LC" park AUTH --no-compact 2>&1) || printf '    %s\n' "$out"
eq "(4b) AUTH parked again" parked "$(rget AUTH status)"
OLD2=$(rget AUTH pane); rm -f "$T/argv/AUTH"
# the mesh runs `fleet reopen AUTH --for-message` through FLEET_BIN; this wrapper adds --no-proof, because a proofed
# claude launch pgreps the whole box for `claude ... -n AUTH`, and a real AUTH desk on the test machine refuses it
cat > "$T/bin/fleetnp" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = reopen ]; then exec "$FLEET" "\$@" --no-proof; fi
exec "$FLEET" "\$@"
EOF
chmod +x "$T/bin/fleetnp"
out=$(FLEET_BIN=$T/bin/fleetnp FLEET_NAME=ROUTE "$FLEET" send AUTH "token check" 2>&1); rc=$?
t "(4b) fleet send to the parked AUTH exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "(4b) fleet send says it reopened AUTH" has "$out" "reopened AUTH" || printf '    %s\n' "$out"
for i in $(seq 1 50); do [ -s "$T/argv/AUTH" ] && break; sleep 0.2; done
P=$(rget AUTH pane)
eq "(4b) fleet send: AUTH live again" live "$(rget AUTH status)"
t "(4b) fleet send reopened AUTH in a new pane" bash -c '[ -n "$1" ] && [ "$1" != "$2" ]' _ "$P" "$OLD2"
eq "(4b) fleet send reopened AUTH in window deskA" deskA "$(winof "$P")"
t "(4b) fleet send reopened AUTH with --resume" grep -qx -- --resume "$T/argv/AUTH"

# (4c) --fresh: the desk starts a new session on its handoff, still in window deskA
out=$("$LC" park AUTH --no-compact 2>&1) || printf '    %s\n' "$out"
OLD3=$(rget AUTH pane); rm -f "$T/argv/AUTH"
mkdir -p "$FLEET_STATE/handoff"; printf 'Was: AUTH\nopen items: none\n' > "$FLEET_STATE/handoff/AUTH.md"
out=$("$LC" reopen AUTH --fresh --no-proof 2>&1); rc=$?
t "(4c) reopen AUTH --fresh exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for i in $(seq 1 50); do [ -s "$T/argv/AUTH" ] && break; sleep 0.2; done
P=$(rget AUTH pane)
t "(4c) reopen --fresh: a new pane" bash -c '[ -n "$1" ] && [ "$1" != "$2" ]' _ "$P" "$OLD3"
eq "(4c) reopen --fresh: its pane is in window deskA" deskA "$(winof "$P")"
t "(4c) reopen --fresh: no --resume" bash -c '! grep -qx -- --resume "$1"' _ "$T/argv/AUTH"
t "(4c) reopen --fresh: it starts on its handoff" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH picks up handoff .*/state/handoff/AUTH.md$"' _ "$out"
eq "(4c) reopen --fresh: status live" live "$(rget AUTH status)"
eq "(4c) reopen --fresh: keeps the roster model" opus "$(awk 'p {print; exit} $0=="--model" {p=1}' "$T/argv/AUTH")"

# ---- (5) dry-run layout steps with idle-parked AUTH and WATCH and nothing live: no deskA/deskB tidy. LISTEN is never
# parked (issue #230): its parked row still comes back up, and a roles.toml listen idle_park is refused
. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
FLEET=$(kit_0x "$FLEET" "$T")
S5=$T/state5; mkdir -p "$S5"
printf '{"AUTH":{"name":"AUTH","cli":"claude","role":"auth","status":"parked","pane":"%%990","dir":"%s"},"WATCH":{"name":"WATCH","cli":"claude","role":"watch","status":"parked","pane":"%%991","dir":"%s"},"LISTEN":{"name":"LISTEN","cli":"claude","role":"listen","status":"parked","pane":"%%992","dir":"%s"}}\n' "$W" "$W" "$W" > "$S5/roster.json"
wfile "$T/p5.toml" '[idle_park]
auth = "15m"
watch = "30m"'
out=$(FLEET_STATE=$S5 FLEET_ROLES_FILE=$T/p5.toml up_dry)
t "(5) ROUTE launches" bash -c 'printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role route "' _ "$out"
t "(5) LEARN launches" bash -c 'printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role learn "' _ "$out"
t "(5) AUTH parked line" has "$out" "AUTH parked (roles.toml idle_park): a message reopens it"
t "(5) WATCH parked line" has "$out" "WATCH parked (roles.toml idle_park): a message reopens it"
t "(5) no AUTH or WATCH launch" bash -c '! printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role \(auth\|watch\) "' _ "$out"
t "(5) no deskA tidy" hasnot "$out" "tidy layout AUTH over ROUTE"
t "(5) no deskB tidy" hasnot "$out" "tidy layout WATCH | LEARN"
t "(5) LISTEN not parked by design: the live-nudge step runs (#230)" has "$out" "live-nudge ensure"
t "(5) no LISTEN parked line (#230)" hasnot "$out" "LISTEN parked ("
wfile "$T/p5l.toml" '[idle_park]
listen = "30m"'
err=$(FLEET_ROLES_FILE=$T/p5l.toml python3 "$KIT/lib/fleet_roles.py" get idle_park listen --source 2>&1)
t "(5) roles.toml listen idle_park refused (#230)" has "$err" "LISTEN is never parked"
t "(5) refused file: listen idle_park off" has "$err" "off	kit"
out=$(FLEET_STATE=$S5 FLEET_ROLES_FILE=$NOFILE up_dry)
t "(5) control, no file: deskA tidy" has "$out" "tidy layout AUTH over ROUTE"
t "(5) control, no file: deskB tidy" has "$out" "tidy layout WATCH | LEARN"
t "(5) control, no file: live-nudge step" has "$out" "live-nudge ensure"
st=$(FLEET_STATE=$S5 FLEET_ROLES_FILE=$T/p5.toml "$FLEET" desks status 2>/dev/null)
t "(5) desks status: AUTH parked by idle_park" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH .*parked (roles.toml idle_park)"' _ "$st"
st=$(FLEET_STATE=$S5 FLEET_ROLES_FILE=$NOFILE "$FLEET" desks status 2>/dev/null)
t "(5) control, no file: desks status AUTH down" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH  *down$"' _ "$st"

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_roles_parked_desks.sh: all assertions"; exit 0; fi
echo "FAIL test_roles_parked_desks.sh: $FAILS failed"; exit 1
