#!/usr/bin/env bash
# Issue #875, the reopen case: a lane launched from a clean environment, parked, and reopened after the fleet tmux server
# (global and session env) and the calling shell got a static Claude credential must not carry it. Covers a worker reopen
# (resume and --fresh), one a message triggers, a desk (resume and --fresh) and an ACP lane. An explicit
# `--env CLAUDE_CODE_OAUTH_TOKEN=...` from the launch survives each of them, over another inherited value.
# Controls: plain variables put in the same places do reach the reopened lane.
# Private tmux server, scratch state, stub CLIs, made-up values only. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
. "$(dirname "$0")/no_host_roles.sh"  # issue #255
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetrecred.XXXXXX")
export FLEET_TMUX_SOCKET=fleetrecred-$$
export FLEET_TMUX_SESSION=recredsess
export FLEET_STATE=$T/state
export FLEET_DIR=$T
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_NO_DESKS=1
export FLEET_LOGIN_ENV=off
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1 FLEET_ACP_STOP_WAIT=1 FLEET_SIDE_WATCH_SPAWN=0
export STUB_ACP_STORE=$T/acp-store
FAKE=fake-q875-inherited-$$      # made up; never a real credential
FAKE2=fake-q875-explicit-$$
FAKEKEY=fake-q875-not-a-key-$$
mkdir -p "$FLEET_STATE/handoff" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CONFIG_DIR" "$STUB_ACP_STORE" "$T/bin" "$T/env" "$T/argv"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$? n
  for n in RCACP RCACPENV; do "$FLEET" park "$n" --no-compact >/dev/null 2>&1; done  # ends the ACP host and its agent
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

# the stub CLI and the ACP agent record argv and env per lane (the env file is complete once it has its final name)
cat > "$T/bin/claude" <<X
#!/usr/bin/env bash
printf '%s\n' "\$@" > "$T/argv/\$FLEET_NAME"
env | grep -E "^(FLEET_NAME|HELPER_MARK_[A-Z]*|CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN)=" > "$T/env/.\$FLEET_NAME.\$\$"; mv "$T/env/.\$FLEET_NAME.\$\$" "$T/env/\$FLEET_NAME"
printf '> '
while IFS= read -r _line; do printf '> '; done
sleep 300
X
cat > "$T/bin/acp-agent" <<X
#!/usr/bin/env bash
env | grep -E "^(FLEET_NAME|HELPER_MARK_[A-Z]*|CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN)=" > "$T/env/.\$FLEET_NAME.\$\$"; mv "$T/env/.\$FLEET_NAME.\$\$" "$T/env/\$FLEET_NAME"
exec python3 "$HERE/stubs/acp-agent"
X
# a message's reopen takes no flags from the sender: this wrapper adds --no-proof for the stub CLI
cat > "$T/bin/fleet-noproof" <<X
#!/usr/bin/env bash
[ "\${1:-}" != reopen ] || set -- "\$@" --no-proof
exec "$FLEET" "\$@"
X
chmod +x "$T/bin/claude" "$T/bin/acp-agent" "$T/bin/fleet-noproof"
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_ACP_AGENT_CMD=$T/bin/acp-agent
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"

dumped() { local i; for i in $(seq 100); do [ -s "$T/env/$1" ] && return 0; sleep 0.1; done; return 1; }
row() { jq -r --arg n "$1" --arg k "$2" '.[$n][$k] // empty' "$FLEET_STATE/roster.json"; }
envhas() { grep -q "^$2=" "$T/env/$1"; }
envis() { grep -qxF "$2=$3" "$T/env/$1"; }
clean() { test -s "$T/env/$1" && ! grep -qE '^(CLAUDE_CODE_OAUTH_TOKEN|ANTHROPIC_API_KEY|ANTHROPIC_AUTH_TOKEN)=' "$T/env/$1"; }
seed() { # the transcript and the handoff a resume and a --fresh reopen start from
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(row "$1" session_id).jsonl"
  printf 'Carry on with the work.\n' > "$FLEET_STATE/handoff/$1.md"
}
launch() { # name launch-args...: launch it from the clean shell and wait for its env
  local n=$1; shift
  rm -f "$T/env/$n"
  "$FLEET" launch --no-proof --cli claude --dir "$T" "$@" > "$T/$n.out" 2>&1 && dumped "$n" && seed "$n" \
    || { echo "FAIL setup: launch $n"; tail -5 "$T/$n.out"; FAILS=$((FAILS+1)); }
}
park() { # a desk is never parked: it is stopped, which reopens the same way
  case $1 in OUTBOX|INBOX) set -- "$1" stop "$1" ;; *) set -- "$1" park "$1" --no-compact ;; esac
  local n=$1; shift
  "$FLEET" "$@" > "$T/$n.park" 2>&1 || { echo "FAIL setup: $*"; tail -5 "$T/$n.park"; FAILS=$((FAILS+1)); }
}
poison() { # the parent environment changes after the launch; each launch clears the server's token, so put it back every time
  local k
  for k in -g "-t=$FLEET_TMUX_SESSION"; do
    tmx set-environment "$k" CLAUDE_CODE_OAUTH_TOKEN "$FAKE"
    tmx set-environment "$k" ANTHROPIC_API_KEY "$FAKEKEY"
    tmx set-environment "$k" ANTHROPIC_AUTH_TOKEN "$FAKEKEY"
  done
  tmx set-environment -g HELPER_MARK_GLOBAL 1
  tmx set-environment "-t=$FLEET_TMUX_SESSION" HELPER_MARK_SESSION 1
  for k in CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN; do
    tmx show-environment -g "$k" | grep -q "^$k=" && tmx show-environment "-t=$FLEET_TMUX_SESSION" "$k" | grep -q "^$k=" || return 1
  done
}
dirty() { env CLAUDE_CODE_OAUTH_TOKEN="$FAKE" ANTHROPIC_API_KEY="$FAKEKEY" ANTHROPIC_AUTH_TOKEN="$FAKEKEY" HELPER_MARK_CALLER=1 "$@"; }
reopen() { # name [--fresh]: park it, change the parent environment, reopen it from a shell that has the credentials too
  local n=$1 rc=0; park "$n"
  t "setup: $n, the server's global and session env hold the credentials" poison
  rm -f "$T/env/$n" "$T/argv/$n"
  dirty "$FLEET" reopen "$@" --no-proof > "$T/$n.re" 2>&1 || rc=$?
  t "$*: the reopen exits 0" test "$rc" = 0 || tail -5 "$T/$n.re"
  t "$*: the reopened lane started" dumped "$n"
}
marks() { envhas "$1" HELPER_MARK_GLOBAL && envhas "$1" HELPER_MARK_SESSION; }

# a server and a shell with no credential in them, as on the day the lanes were launched
tmx -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 "sleep 900"
launch RCWORK RCWORK prompt "$T/prompt.txt"
launch RCENV --env "CLAUDE_CODE_OAUTH_TOKEN=$FAKE2" RCENV prompt "$T/prompt.txt"
t "control: RCWORK starts without a credential" clean RCWORK
t "control: RCENV starts with its --env token" envis RCENV CLAUDE_CODE_OAUTH_TOKEN "$FAKE2"

# ---- (1) a worker: resume, then --fresh
SID=$(row RCWORK session_id)
reopen RCWORK
t "resume: RCWORK has none of the three credentials" clean RCWORK
t "resume: control, RCWORK resumed its own session" grep -qxF -- "$SID" "$T/argv/RCWORK"
t "resume: control, plain variables from the server's global and session env reach RCWORK" marks RCWORK
reopen RCWORK --fresh
t "--fresh: RCWORK has none of the three credentials" clean RCWORK
t "--fresh: control, RCWORK started a new session" bash -c '[ -s "$1" ] && ! grep -qxF -- "$2" "$1"' _ "$T/argv/RCWORK" "$SID"
t "--fresh: control, plain variables from the server reach RCWORK" marks RCWORK

# ---- (2) a worker launched with an explicit token keeps it, over the inherited one
reopen RCENV
t "resume: RCENV keeps its --env token" envis RCENV CLAUDE_CODE_OAUTH_TOKEN "$FAKE2"
t "resume: RCENV has no inherited API key" bash -c '[ -s "$1" ] && ! grep -qE "^ANTHROPIC_(API_KEY|AUTH_TOKEN)=" "$1"' _ "$T/env/RCENV"
reopen RCENV --fresh
t "--fresh: RCENV keeps its --env token" envis RCENV CLAUDE_CODE_OAUTH_TOKEN "$FAKE2"

# ---- (3) a message to a parked lane reopens it (lib/fleet_mesh.py), from a sender that has the credentials
for n in RCWORK RCENV; do
  seed "$n"; park "$n"
  t "setup: $n, the server holds the credentials before the message" poison
  rm -f "$T/env/$n"
  dirty env FLEET_BIN="$T/bin/fleet-noproof" FLEET_NAME=ROUTE "$FLEET" send "$n" "carry on" > "$T/$n.send" 2>&1
  t "message: $n was reopened" dumped "$n" || tail -5 "$T/$n.send"
done
t "message: RCWORK has none of the three credentials" clean RCWORK
t "message: control, plain variables from the server reach RCWORK" marks RCWORK
t "message: RCENV keeps its --env token" envis RCENV CLAUDE_CODE_OAUTH_TOKEN "$FAKE2"

# ---- (4) a desk comes back through fleet desks up: resume, then --fresh
launch OUTBOX --role outbox OUTBOX desk "You are OUTBOX."
reopen OUTBOX
t "desk resume: OUTBOX has none of the three credentials" clean OUTBOX
t "desk resume: control, plain variables from the server reach OUTBOX" marks OUTBOX
seed OUTBOX; reopen OUTBOX --fresh
t "desk --fresh: OUTBOX has none of the three credentials" clean OUTBOX
t "desk --fresh: control, plain variables from the server reach OUTBOX" marks OUTBOX
launch INBOX --env "CLAUDE_CODE_OAUTH_TOKEN=$FAKE2" --role inbox INBOX desk "You are INBOX."
reopen INBOX
t "desk resume: INBOX keeps its --env token" envis INBOX CLAUDE_CODE_OAUTH_TOKEN "$FAKE2"
for i in first second; do  # the second one proves the first stored the set again
  seed INBOX; reopen INBOX --fresh
  t "desk --fresh, $i time: INBOX keeps its --env token" envis INBOX CLAUDE_CODE_OAUTH_TOKEN "$FAKE2"
done

# ---- (5) an ACP lane: its host takes the calling shell's env, no tmux pane
launch RCACP --transport acp RCACP prompt "$T/prompt.txt"
launch RCACPENV --transport acp --env "CLAUDE_CODE_OAUTH_TOKEN=$FAKE2" RCACPENV prompt "$T/prompt.txt"
reopen RCACP
t "ACP: RCACP has none of the three credentials" clean RCACP
t "ACP: control, a plain variable from the calling shell reaches RCACP" envhas RCACP HELPER_MARK_CALLER
reopen RCACPENV
t "ACP: RCACPENV keeps its --env token" envis RCACPENV CLAUDE_CODE_OAUTH_TOKEN "$FAKE2"

# ---- (6) no log holds a value
t "the kit's logs hold no credential value" bash -c '[ -d "$1/log" ] && ! grep -rqF -e "$2" -e "$3" -e "$4" "$1/log"' _ "$FLEET_STATE" "$FAKE" "$FAKEKEY" "$FAKE2"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
