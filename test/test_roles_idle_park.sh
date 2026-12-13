#!/usr/bin/env bash
# Issue #143: roles.toml idle_park. A standing desk whose role has idle_park set and that has been idle that long, with no
# young unread inbox line, gets action park in `fleet tick --json` (injected FLEET_NOW clock); `off` desks, ROUTE and
# DECIDE and a box with no file stay `-`. `fleet park DESK` is allowed only with idle_park set, and `fleet reopen DESK`
# brings the parked desk back (the fake fleet binary records the launch). Private tmux server, temp state and homes.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
LC=$HERE/../bin/fleet-lifecycle
FIX=$HERE/fixtures/lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/lcidle.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=lcidle-$$
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_TMUX_SESSION=lci
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN FLEET_CONFIG_DIR
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_ROLES_FILE=$T/none.toml   # no file until a case writes one
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME/sessions/2026/11/18" "$KIRO_HOME/sessions" "$W"
SRVPID=
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

# helpers only (the common file also starts the fake opencode server; this test needs none of it, so copy the helpers)
FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
uid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
. "$(dirname "$0")/lane_pane.sh"
mkwin() { tm new-window -d -P -F '#{pane_id}' -t "$FLEET_TMUX_SESSION:" -n "$1" "$(lane_cmd "$FLEET_STATE" "$1" "${2:-sleep 300}")"; }
addlane() { # name cli role sid pane [extra-json]
  local extra=${6:-'{}'} t2
  t2=$(mktemp "$T/r.XXXXXX")
  jq --arg n "$1" --arg c "$2" --arg r "$3" --arg s "$4" --arg p "$5" --arg d "$W" --argjson x "$extra" \
    '.[$n] = ({name:$n,cli:$c,role:$r,mode:"desk",pane:$p,session_id:(if $s=="" then null else $s end),port:null,dir:$d,model:"sonnet",pid:null,at:"2026-01-01T00:00:00Z"} + $x)' \
    "$FLEET_STATE/roster.json" > "$t2" && mv "$t2" "$FLEET_STATE/roster.json"
}
action() { # name now-epoch
  FLEET_NOW=$2 "$LC" tick --json | jq -r --arg n "$1" '.[]|select(.name==$n)|.action'
}

printf '{}\n' > "$FLEET_STATE/roster.json"
cp "$FIX/claude-achieved.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(uid 81).jsonl"
for d in route:ROUTE decide:DECIDE auth:AUTH watch:WATCH inbox:INBOX; do  # INBOX: issue #345
  p=$(mkwin "${d#*:}")
  addlane "${d#*:}" claude "${d%%:*}" "$(uid 81)" "$p"
done
NOW=$(date +%s)   # every desk was last active at about this second (live pane, fresh transcript)
IDLE16=$((NOW + 960)); IDLE14=$((NOW + 840))

# ---- no file: today's behavior, every desk `-`, however idle
for d in ROUTE DECIDE AUTH WATCH INBOX; do
  eq "no file: $d stays - at 16 min idle" "-" "$(action $d $IDLE16)"
done
eq "no file: a desk may not be parked (today's refusal text)" 1 "$("$LC" park AUTH 2>&1 | grep -c 'is a standing desk (role auth) and is never parked')"

# ---- idle_park file
cat > "$T/roles.toml" <<'TOML'
[idle_park]
auth = "15m"
watch = "off"
TOML
# wake event: the kit's cron:15m wake would leave INBOX an unread WAKE line, and an unread line blocks a park
printf '[idle_park]\ninbox = "15m"\n[wake]\ninbox = "event"\n' > "$T/inbox.toml"
export FLEET_ROLES_FILE=$T/roles.toml
eq "AUTH idle_park 15m, idle 16 min: park" park "$(action AUTH $IDLE16)"
eq "AUTH idle_park 15m, idle 14 min: -" "-" "$(action AUTH $IDLE14)"
eq "WATCH idle_park off, idle 16 min: -" "-" "$(action WATCH $IDLE16)"
eq "ROUTE (no idle_park line) stays - at 16 min" "-" "$(action ROUTE $IDLE16)"
eq "DECIDE (no idle_park line) stays -" "-" "$(action DECIDE $IDLE16)"
eq "INBOX (no idle_park line) stays - at 16 min (#345)" "-" "$(action INBOX $IDLE16)"
out=$("$LC" park INBOX 2>&1); rc=$?
t "park INBOX (no idle_park) refused with the roles.toml hint (#345)" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "is a standing desk (role inbox) and is never parked" && printf "%s" "$2" | grep -qF "(set idle_park in roles.toml"' _ "$rc" "$out"
rm -f "$FLEET_STATE/inbox/INBOX.jsonl"  # the earlier no-file ticks woke INBOX on the kit's cron:15m; that unread line blocks a park
eq "INBOX idle_park 15m, idle 16 min: park (#345)" park "$(FLEET_ROLES_FILE=$T/inbox.toml action INBOX $IDLE16)"
eq "INBOX idle_park 15m, idle 14 min: - (#345)" "-" "$(FLEET_ROLES_FILE=$T/inbox.toml action INBOX $IDLE14)"
# ROUTE is never parked even if the file asks: the check refuses that key alone (#676), so AUTH's line still applies
cat > "$T/bad.toml" <<'TOML'
[idle_park]
auth = "15m"
route = "15m"
TOML
eq "#676 a bad key (idle_park for route) drops only itself: AUTH still parks" "park" "$(FLEET_ROLES_FILE=$T/bad.toml action AUTH $IDLE16)"
eq "an invalid file never parks ROUTE" "-" "$(FLEET_ROLES_FILE=$T/bad.toml action ROUTE $IDLE16)"
# a young unread inbox line blocks the park
mkdir -p "$FLEET_STATE/inbox"
printf '{"id":"m1","at":"%s","from":"X","to":"AUTH","text":"hi"}\n' "$(python3 -c 'import time;print(time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(time.time()-60)))')" > "$FLEET_STATE/inbox/AUTH.jsonl"
eq "AUTH idle 16 min with a fresh unread message: -" "-" "$(action AUTH $IDLE16)"
rm -f "$FLEET_STATE/inbox/AUTH.jsonl"

# cleanup lists the idle desk (dry run parks nothing) and names it
out=$(FLEET_NOW=$IDLE16 "$LC" cleanup 2>&1)
t "cleanup lists the idle-park desk" has "$out" "IDLE-DESK AUTH"
t "cleanup does not list WATCH (off)" bash -c '! printf "%s" "$1" | grep -q "IDLE-DESK WATCH"' _ "$out"
out=$(FLEET_NOW=$IDLE14 "$LC" cleanup 2>&1)
t "control: cleanup lists no idle desk at 14 min" bash -c '! printf "%s" "$1" | grep -q "IDLE-DESK"' _ "$out"

# ---- fleet park DESK: allowed with idle_park, refused for off, route and decide
out=$("$LC" park WATCH 2>&1); rc=$?
t "park WATCH (idle_park off) refused with today's text" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "is a standing desk (role watch) and is never parked"' _ "$rc" "$out"
t "park WATCH refusal carries the roles.toml hint" has "$out" "(set idle_park in roles.toml to let it idle-park)"
out=$("$LC" park ROUTE 2>&1); rc=$?
t "park ROUTE refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "is a standing desk"' _ "$rc" "$out"
t "park ROUTE refusal has no idle_park hint" bash -c '! printf "%s" "$1" | grep -q "idle_park"' _ "$out"
out=$("$LC" park DECIDE 2>&1)
t "park DECIDE refusal has no idle_park hint" bash -c '! printf "%s" "$1" | grep -q "idle_park"' _ "$out"
eq "refused park left WATCH live" live "$(jq -r '.WATCH.status // "live"' "$FLEET_STATE/roster.json")"
out=$("$LC" park AUTH --no-compact 2>&1); rc=$?
eq "park AUTH (idle_park 15m) exits 0" 0 "$rc"
eq "park AUTH sets status parked" parked "$(jq -r .AUTH.status "$FLEET_STATE/roster.json")"
t "park AUTH records a resume command with its session id" has "$(jq -r .AUTH.resume "$FLEET_STATE/roster.json")" "--resume $(uid 81)"
eq "parked AUTH is no longer a park candidate: -" "-" "$(action AUTH $IDLE16)"

# ---- the round trip's reopen half: a parked desk comes back with its own role and roster model
cat > "$T/fakefleet" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/fake.log"
exit 0
EOF
chmod +x "$T/fakefleet"
export FLEET_BIN=$T/fakefleet
out=$("$LC" reopen AUTH --for-message 2>&1); rc=$?
eq "reopen AUTH --for-message exits 0 (no role refusal for a desk)" 0 "$rc"
# a desk reopens through fleet desks up (its own desk window; test_roles_parked_desks.sh proves the placement). This
# fake fleet launches nothing, so reopen falls back to the plain launch with a WARN: both calls are checked here
eq "reopen AUTH first asks fleet desks up to resume it in its window" "desks up --only AUTH --reopen AUTH --cli claude --dir $W --resume" "$(head -1 "$T/fake.log")"
t "reopen AUTH warns when desks up brought no pane back" has "$out" "WARN fleet desks up did not bring AUTH back into its desk window"
eq "reopen AUTH resumes its session as role auth with its roster model" "launch --cli claude --model sonnet --role auth --dir $W --keep-tools all AUTH resume $(uid 81)" "$(tail -1 "$T/fake.log")"
eq "reopen AUTH flips the roster status to live" live "$(jq -r .AUTH.status "$FLEET_STATE/roster.json")"
unset FLEET_BIN

# ---- control: with no file, AUTH is refused again even after the file is gone
export FLEET_ROLES_FILE=$T/none.toml
jq '.AUTH.status = "live"' "$FLEET_STATE/roster.json" > "$T/r.tmp" && mv "$T/r.tmp" "$FLEET_STATE/roster.json"
out=$("$LC" park AUTH 2>&1); rc=$?
t "no file again: park AUTH refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "is a standing desk"' _ "$rc" "$out"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
