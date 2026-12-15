#!/usr/bin/env bash
# Tests for issue #143 (roles.toml) in fleet desks up: per-desk model, the desks list, the wake sentence in the launch
# brief, and `fleet desks status` for a desk the file leaves out. Every case is --dry-run (or status on an empty
# state), so no tmux session or CLI is started. ROLES_DESKS_TEST_FLEET runs an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${ROLES_DESKS_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/rolesdesks.XXXXXX")
. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
FLEET1=$FLEET; FLEET=$(kit_0x "$FLEET" "$T"); FLEET0=$FLEET
case $(cat "$(dirname "$FLEET1")/../VERSION") in
  0.*) REST="decide auth watch learn browse listen outbox" N=8 ;;
  *) REST="decide auth outbox inbox" N=5 ;;
esac
trap 'rm -rf "$T"' EXIT
export FLEET_TMUX_SOCKET=rd-$$
export FLEET_TMUX_SESSION=rds
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/cfg
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS
mkdir -p "$FLEET_STATE" "$T/work"
NOFILE=$T/absent/roles.toml
export FLEET_ROLES_FILE=$NOFILE

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

up() { "$FLEET" desks up --no-proof --dir "$T/work" --dry-run "$@" 2>&1; }          # stdout and stderr
upo() { "$FLEET" desks up --no-proof --dir "$T/work" --dry-run "$@" 2>/dev/null; }  # stdout only
launch_line() { printf '%s\n' "$1" | grep "^would run: .* launch .* --role $2 " | head -1; }
# the token after --model on that desk's launch line ("" when there is none)
model_of() { launch_line "$1" "$2" | tr ' ' '\n' | awk 'p {print; exit} $0=="--model" {p=1}'; }
nlaunch() { printf '%s\n' "$1" | grep -c "^would run: .* launch "; }
wfile() { printf '%s\n' "$2" > "$1"; }

# ---- (1) no file: today's output plus one models line; every desk is --model opus
out=$(up)
eq "no file: eight launches (OUTBOX a default desk, #230)" 8 "$(nlaunch "$out")"
for r in route decide auth watch learn browse listen outbox; do eq "no file: $r launches at opus" opus "$(model_of "$out" $r)"; done
eq "no file: exactly one models line" 1 "$(printf '%s\n' "$out" | grep -c '^models: ')"
eq "no file: the models line text" "models: kit default opus for every desk (roles.toml: $NOFILE)" "$(printf '%s\n' "$out" | grep '^models: ')"
ml=$(printf '%s\n' "$out" | grep -n '^models: ' | cut -d: -f1); fl=$(printf '%s\n' "$out" | grep -n '^would run: .* launch ' | head -1 | cut -d: -f1)
t "no file: the models line comes before the first launch" test "$ml" -lt "$fl"
t "no file: a live-nudge step is still there" has "$out" "watch live-nudge ensure"
t "no file: no wake sentence in any brief" hasnot "$out" "Wake (roles.toml)"
t "no file: nothing mentions roles.toml desks" hasnot "$out" "not in roles.toml desks"
base=$(printf '%s\n' "$out" | grep -v '^models: ' | sed 's/ --model opus//')
# a non-claude CLI keeps its own model: no --model, no models line
cx=$(up --cli codex --only ROUTE,DECIDE)
eq "no file, --cli codex: no --model on a desk" "" "$(model_of "$cx" route)"
t "no file, --cli codex: no models line" hasnot "$cx" "models:"

# ---- (2) [model] default and a per-role line, on this kit (2 to 3)
FLEET=$FLEET1
F=$T/roles.toml; export FLEET_ROLES_FILE=$F
wfile "$F" '[model]
default = "sonnet"
route = "opus"'
out=$(up)
eq "file: ROUTE is opus" opus "$(model_of "$out" route)"
for r in $REST; do eq "file: $r is sonnet" sonnet "$(model_of "$out" $r)"; done
t "file: no models line when the file sets a model" hasnot "$out" "models: kit default"
# ---- (2b) [model.agy]: each desk gets its own model on that CLI
wfile "$T/agy.toml" '[cli]
desks = "agy"
[model.agy]
default = "small-medium"
route = "big-medium"
[effort.agy]
default = "medium"'
ag=$(FLEET_ROLES_FILE=$T/agy.toml up)
eq "agy file: ROUTE has its own model" big-medium "$(model_of "$ag" route)"
for r in $REST; do eq "agy file: $r has the agy default" small-medium "$(model_of "$ag" $r)"; done
eq "agy file: every desk launches at effort medium" $N "$(printf '%s\n' "$ag" | grep '^would run: .* launch ' | grep -c -- '--effort medium')"
eq "agy file, --cli claude: ROUTE keeps the Claude kit model" opus "$(model_of "$(FLEET_ROLES_FILE=$T/agy.toml up --cli claude)" route)"
# ---- (3) --model beats the file for every desk
out=$(up --model haiku)
for r in route $REST; do eq "--model haiku: $r is haiku" haiku "$(model_of "$out" $r)"; done
eq "--model haiku: one --model per launch line" 0 "$(printf '%s\n' "$out" | grep '^would run: .* launch ' | while read -r l; do printf '%s\n' "$l" | tr ' ' '\n' | grep -cx -- '--model'; done | grep -vc '^1$')"
t "--model haiku: no models line" hasnot "$out" "models:"

# ---- (4) desks list
FLEET=$FLEET0
wfile "$F" 'desks = ["ROUTE", "DECIDE", "AUTH"]'
out=$(up)
eq "desks list: three launches" 3 "$(nlaunch "$out")"
for r in route decide auth; do t "desks list: $r launches" test -n "$(launch_line "$out" $r)"; done
for r in watch learn browse listen; do t "desks list: $r does not launch" test -z "$(launch_line "$out" $r)"; done
t "desks list: WATCH reported left down by the file" has "$out" "WATCH not in roles.toml desks: left down"
t "desks list: no WATCH status pane step" hasnot "$out" "split-window"
t "desks list: no live-nudge step (LISTEN is not wanted)" hasnot "$out" "live-nudge"
out=$(up --only ROUTE,DECIDE)
eq "--only beats the file: two launches" 2 "$(nlaunch "$out")"
t "--only beats the file: AUTH is left down by --only" has "$out" "AUTH not in --only: left down"
# four desks: deskA keeps its tidy layout, deskB holds WATCH alone with its status pane
wfile "$F" 'desks = ["ROUTE", "DECIDE", "AUTH", "WATCH"]'
out=$(up)
eq "four desks: four launches" 4 "$(nlaunch "$out")"
t "four desks: deskA is tidied" has "$out" "window deskA: tidy layout AUTH over ROUTE | DECIDE"
t "four desks: deskB keeps the WATCH status pane" has "$out" "WATCH status pane under WATCH"
t "four desks: no deskB tidy for the missing LEARN" hasnot "$out" "tidy layout WATCH | LEARN"
t "four desks: no LISTEN, so no live-nudge step (issue #208: the watcher is LISTEN's)" hasnot "$out" "watch live-nudge ensure"
t "four desks: LEARN left down by the file" has "$out" "LEARN not in roles.toml desks: left down"
# desks status
st=$("$FLEET" desks status 2>/dev/null)
t "status: LEARN is 'not in roles.toml desks'" bash -c 'printf "%s\n" "$1" | grep -q "^LEARN .*not in roles.toml desks"' _ "$st"
t "status: BROWSE is 'not in roles.toml desks'" bash -c 'printf "%s\n" "$1" | grep -q "^BROWSE .*not in roles.toml desks"' _ "$st"
t "status: ROUTE (in the file) is 'not launched'" bash -c 'printf "%s\n" "$1" | grep -q "^ROUTE .*not launched"' _ "$st"
t "status: WATCH (in the file) is 'not launched'" bash -c 'printf "%s\n" "$1" | grep -q "^WATCH .*not launched"' _ "$st"
export FLEET_ROLES_FILE=$NOFILE
st=$("$FLEET" desks status 2>/dev/null)
t "status, no file: LEARN is 'not launched'" bash -c 'printf "%s\n" "$1" | grep -q "^LEARN .*not launched"' _ "$st"
t "status, no file: no desk says roles.toml" hasnot "$st" "roles.toml"
export FLEET_ROLES_FILE=$F

# ---- (5) wake sentences, fresh desks only
wfile "$F" '[wake]
listen = "event"
route = "cron:30m"
auth = "expiry"'
out=$(up)
wl=$(launch_line "$out" listen); rl=$(launch_line "$out" route); al=$(launch_line "$out" auth); dl=$(launch_line "$out" decide)
t "wake event: LISTEN launch text carries the event sentence" has "$wl" "Wake\ \(roles.toml\):\ event.\ Act\ on\ inbox\ messages\ and\ wakes\ only\;\ do\ not\ arm\ recurring\ timers\,\ loops\ or\ Monitors\ on\ your\ own."
t "wake event: no live-nudge step" hasnot "$out" "live-nudge ensure"
t "wake event: it says why" has "$out" "LISTEN wake is event (roles.toml): live-nudge watcher not started"
t "wake cron: ROUTE launch text carries the cron sentence" has "$rl" "Wake\ \(roles.toml\):\ cron:30m.\ fleet\ tick\ sends\ you\ a\ WAKE\ message\ after\ 30m\ idle\;\ between\ wakes\ act\ on\ inbox\ messages\ only\ and\ arm\ no\ timers\ of\ your\ own."
t "wake expiry: AUTH launch text carries the expiry sentence" has "$al" "Wake\ \(roles.toml\):\ expiry.\ fleet\ tick\ wakes\ you\ before\ a\ git-host\ token\,\ API\ key\ or\ AWS\ SSO\ session\ reaches\ its\ renew\ window\;\ otherwise\ act\ on\ inbox\ messages\ only."
t "wake unset: DECIDE has no wake sentence" hasnot "$dl" "Wake"
eq "wake: three sentences in all" 3 "$(printf '%s\n' "$out" | grep -o 'Wake\\ \\(roles.toml' | wc -l | tr -d ' ')"
# a wake line on another desk leaves LISTEN's live-nudge alone
wfile "$F" '[wake]
route = "event"'
out=$(up)
t "wake on ROUTE only: live-nudge step stays" has "$out" "watch live-nudge ensure"
# a wake=cron LISTEN keeps its live-nudge watcher (only event drops it)
wfile "$F" '[wake]
listen = "cron:30m"'
out=$(up)
t "wake cron on LISTEN: live-nudge step stays" has "$out" "watch live-nudge ensure"

# ---- (6) a bad file: one warning, today's behavior
wfile "$F" '[model]
nonsense = "sonnet"'
both=$(up); out=$(upo)
eq "bad file: one warning" 1 "$(printf '%s\n' "$both" | grep -c '^fleet: .*roles.toml')"
eq "bad file: eight launches" 8 "$(nlaunch "$out")"
for r in route decide auth watch learn browse; do eq "bad file: $r launches at opus" opus "$(model_of "$out" $r)"; done
t "bad file: no wake sentence" hasnot "$out" "Wake (roles.toml)"
cmp_a=$(printf '%s\n' "$out" | grep -v '^models: ' | sed 's/ --model opus//')
eq "bad file: output is the no-file output (less the models line and --model opus)" "$base" "$cmp_a"

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_roles_desks.sh: all assertions"; exit 0; fi
echo "FAIL test_roles_desks.sh: $FAILS failed"; exit 1
