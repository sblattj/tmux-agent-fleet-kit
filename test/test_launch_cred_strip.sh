#!/usr/bin/env bash
# Issue #875: a lane never inherits CLAUDE_CODE_OAUTH_TOKEN (every CLI) or ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN (claude
# lanes) from the fleet tmux server or the launching shell, a launch clears the token from the server's env (never on
# --dry-run), --env still wins, and fleet doctor names a server or a live lane that carries one, never its value.
# Private tmux server, scratch state, stub CLIs, made-up values only. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetcred.XXXXXX")
export FLEET_TMUX_SOCKET=fleetcred-$$
export FLEET_TMUX_SESSION=credsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_LOGIN_ENV=off
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=0
FAKE=fake-q875-not-a-token-$$     # made up; never a real credential
FAKE2=fake-q875-env-wins-$$
FAKEKEY=fake-q875-not-a-key-$$
# the shell that starts the server exports all three plus a plain control, so the server's global env holds them
export CLAUDE_CODE_OAUTH_TOKEN=$FAKE ANTHROPIC_API_KEY=$FAKEKEY ANTHROPIC_AUTH_TOKEN=$FAKEKEY HELPER_MARK_CRED=1
mkdir -p "$FLEET_STATE"
printf '%s\n' CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN HELPER_MARK_CRED > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
. "$(dirname "$0")/reap_run_procs.sh"
PYPIDS=
cleanup() {
  local rc=$? p
  for p in $PYPIDS; do kill "$p" 2>/dev/null; wait "$p" 2>/dev/null; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
tmx() { env -u TMUX tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
srvhas() { tmx show-environment -g "$1" 2>/dev/null | grep -q "^$1="; }  # global env holds the var with a value
sesshas() { tmx show-environment -t "=$FLEET_TMUX_SESSION" "$1" 2>/dev/null | grep -q "^$1="; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
SENV=$FLEET_STATE/stub-claude.env
stubenv() { local i; for i in $(seq 40); do [ -s "$SENV" ] && return 0; sleep 0.25; done; return 1; }
launch() { rm -f "$SENV"; "$FLEET" launch --no-proof --cli claude --dir "$T" "$@" >/dev/null 2>&1 && stubenv; }
envhas() { grep -q "^$1=" "$SENV"; }

# ---- (1) the unset line names the credentials
out=$("$FLEET" launch --dry-run --cli claude --dir "$T" CRSTRIP0 prompt "$T/prompt.txt" 2>&1)
uline=$(printf '%s\n' "$out" | grep '^unset ')
t "dry-run claude: the unset line drops CLAUDE_CODE_OAUTH_TOKEN" bash -c 'printf "%s\n" "$1" | grep -qw CLAUDE_CODE_OAUTH_TOKEN' _ "$uline"
t "dry-run claude: the unset line drops ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN" \
  bash -c 'printf "%s\n" "$1" | grep -qw ANTHROPIC_API_KEY && printf "%s\n" "$1" | grep -qw ANTHROPIC_AUTH_TOKEN' _ "$uline"
t "control: the unset line keeps HELPER_MARK_CRED" bash -c '! printf "%s\n" "$1" | grep -qw HELPER_MARK_CRED' _ "$uline"
t "dry-run output never prints the token value" bash -c '! printf "%s\n" "$1" | grep -qF "$2"' _ "$out" "$FAKE"
# ACP: the host starts through the same window script, whose unset line runs before the --env exports. The host config's
# own unset list runs after them, so it must not name a credential: it would drop an explicit --env value
acpdry() { "$FLEET" launch --dry-run --cli "$1" --dir "$T" --transport acp CRSTRIPA prompt "$T/prompt.txt" 2>&1; }
acpunset() { acpdry "$1" | grep '^unset ' | tr ' ' '\n'; }  # cli -> the names on its script's unset line, one per line
acpcfgunset() { acpdry "$1" | sed -n '/^## acp config/,/^## /p' | sed '1d;/^## /d' | jq -r 'if type == "object" then "config", (.unset[]?) else empty end' 2>/dev/null; }
au=$(acpunset claude)
t "ACP claude: unset names CLAUDE_CODE_OAUTH_TOKEN, ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN" \
  bash -c 'for k in CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN; do printf "%s\n" "$1" | grep -qx "$k" || exit 1; done' _ "$au"
au=$(acpunset codex)
t "ACP codex: unset names CLAUDE_CODE_OAUTH_TOKEN" bash -c 'printf "%s\n" "$1" | grep -qx CLAUDE_CODE_OAUTH_TOKEN' _ "$au"
t "control: ACP codex keeps ANTHROPIC_API_KEY (another CLI may read it as its own key)" bash -c '! printf "%s\n" "$1" | grep -qx ANTHROPIC_API_KEY' _ "$au"

for c in claude codex; do
  t "ACP $c: the host config's unset list names no credential" \
    bash -c 'printf "%s\n" "$1" | grep -qx config && ! printf "%s\n" "$1" | grep -qE "CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_"' _ "$(acpcfgunset "$c")"
done

# ---- (2) a server started from a shell that exports the token; --dry-run leaves its env alone
tmx new-session -d -s "$FLEET_TMUX_SESSION" -n home "sleep 600"
t "setup: the server's global env holds the token" srvhas CLAUDE_CODE_OAUTH_TOKEN
"$FLEET" launch --dry-run --cli claude --dir "$T" CRSTRIP0 prompt "$T/prompt.txt" >/dev/null 2>&1
t "--dry-run does not change the server's env" srvhas CLAUDE_CODE_OAUTH_TOKEN

# ---- (3) doctor sees it in the server env, by name only
doc() { # print the cred-env items as "verdict name detail fix" lines
  FLEET_STATE=$FLEET_STATE python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_doctor as d
for i in d.check_cred_env(): print(i["verdict"], i["name"], i["path"], i.get("detail") or "", i.get("fix") or "")' "$HERE/../lib" 2>&1
}
dout=$(doc)
t "doctor: a finding names CLAUDE_CODE_OAUTH_TOKEN in the server env" \
  bash -c 'printf "%s\n" "$1" | grep "^blocks " | grep -q CLAUDE_CODE_OAUTH_TOKEN' _ "$dout"
t "doctor: the value is never printed" bash -c '! printf "%s\n" "$1" | grep -qF "$2"' _ "$dout" "$FAKE"

# ---- (4) a launch into that server: the lane lacks the credentials, keeps the control, and the server is cleared
launch CRSTRIP1 prompt "$T/prompt.txt"
t "setup: lane CRSTRIP1 dumped its env" test -s "$SENV"
t "lane CRSTRIP1 has no CLAUDE_CODE_OAUTH_TOKEN" bash -c '! grep -q "^CLAUDE_CODE_OAUTH_TOKEN=" "$1"' _ "$SENV"
t "lane CRSTRIP1 has no ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN" bash -c '! grep -q "^ANTHROPIC_\(API_KEY\|AUTH_TOKEN\)=" "$1"' _ "$SENV"
t "control: lane CRSTRIP1 keeps HELPER_MARK_CRED from the server env" envhas HELPER_MARK_CRED
t "the launch cleared CLAUDE_CODE_OAUTH_TOKEN from the server's global env" bash -c '! tmux -L "$1" show-environment -g CLAUDE_CODE_OAUTH_TOKEN 2>/dev/null | grep -q "^CLAUDE_CODE_OAUTH_TOKEN="' _ "$FLEET_TMUX_SOCKET"
t "control: the server's global env keeps HELPER_MARK_CRED" srvhas HELPER_MARK_CRED
dout=$(doc)
t "doctor: no finding once the server env is clean" bash -c '! printf "%s\n" "$1" | grep -q "^blocks "' _ "$dout"
t "doctor: says the server env is ok" bash -c 'printf "%s\n" "$1" | grep "^ok " | grep -q "server"' _ "$dout"

# ---- (5) the token put back into the global and session env of a live server: the next launch drops and clears it
tmx set-environment -g CLAUDE_CODE_OAUTH_TOKEN "$FAKE"
tmx set-environment -t "=$FLEET_TMUX_SESSION" CLAUDE_CODE_OAUTH_TOKEN "$FAKE"
t "setup: session env holds the token" sesshas CLAUDE_CODE_OAUTH_TOKEN
launch CRSTRIP2 prompt "$T/prompt.txt"
t "lane CRSTRIP2 has no CLAUDE_CODE_OAUTH_TOKEN" bash -c '! grep -q "^CLAUDE_CODE_OAUTH_TOKEN=" "$1"' _ "$SENV"
t "the launch cleared it from the global env" bash -c '! tmux -L "$1" show-environment -g CLAUDE_CODE_OAUTH_TOKEN 2>/dev/null | grep -q "="' _ "$FLEET_TMUX_SOCKET"
t "the launch cleared it from the session env" bash -c '! tmux -L "$1" show-environment -t "=$2" CLAUDE_CODE_OAUTH_TOKEN 2>/dev/null | grep -q "="' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"

# ---- (6) --env still wins
launch --env "CLAUDE_CODE_OAUTH_TOKEN=$FAKE2" CRSTRIP3 prompt "$T/prompt.txt"
t "--env CLAUDE_CODE_OAUTH_TOKEN=... reaches the lane" grep -qx "CLAUDE_CODE_OAUTH_TOKEN=$FAKE2" "$SENV"
if [ -d /proc/self ]; then  # /proc shows any process's env; macOS ps -E shows none for a stub that /bin/bash runs
  t "doctor: names live lane CRSTRIP3, whose --env set the token" \
    bash -c 'printf "%s\n" "$1" | grep "^blocks " | grep CRSTRIP3 | grep -q CLAUDE_CODE_OAUTH_TOKEN' _ "$(doc)"
fi

# ---- (7) doctor and a live lane: a process whose env carries the token is named; one without is ok
# python, not bash: macOS ps -E shows no env for /bin/bash, and the check reads a live process's env (ps -E or /proc)
env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN python3 -c 'import time; time.sleep(600)' 'a prompt that says CLAUDE_CODE_OAUTH_TOKEN=x' & pclean=$!
CLAUDE_CODE_OAUTH_TOKEN=$FAKE python3 -c 'import time; time.sleep(600)' & pdirty=$!
PYPIDS="$pclean $pdirty"
python3 - "$FLEET_STATE/roster.json" "$pclean" "$pdirty" <<'PY'
import json, sys
p = sys.argv[1]
r = json.load(open(p))
r["CRSTRIPCLEAN"] = {"cli": "claude", "pid": int(sys.argv[2])}
r["CRSTRIPDIRTY"] = {"cli": "claude", "pid": int(sys.argv[3])}
json.dump(r, open(p, "w"))
PY
for i in $(seq 40); do  # both have exec'd python (their env is the one the check reads)
  ps -o command= -p "$pclean" 2>/dev/null | grep -q python && ps -o command= -p "$pdirty" 2>/dev/null | grep -q python && break
  sleep 0.25
done
dout=$(doc)
t "doctor: a finding names live lane CRSTRIPDIRTY and CLAUDE_CODE_OAUTH_TOKEN" \
  bash -c 'printf "%s\n" "$1" | grep "^blocks " | grep CRSTRIPDIRTY | grep -q CLAUDE_CODE_OAUTH_TOKEN' _ "$dout"
t "control: no finding for live lane CRSTRIPCLEAN" bash -c '! printf "%s\n" "$1" | grep "^blocks " | grep -q CRSTRIPCLEAN' _ "$dout"
t "doctor: the lane check never prints the value" bash -c '! printf "%s\n" "$1" | grep -qF "$2"' _ "$dout" "$FAKE"

# ---- (8) nothing the kit wrote holds a value
t "fleet.log holds no credential value" bash -c '! grep -rqF -e "$2" -e "$3" "$1/log"' _ "$FLEET_STATE" "$FAKE" "$FAKEKEY"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
