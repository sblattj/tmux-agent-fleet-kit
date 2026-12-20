# Tests for issue #151: the OUTBOX desk (`fleet outbox`, role outbox, opt-in in `fleet desks up`). Temp FLEET_STATE,
# FLEET_CONFIG_DIR and tmux socket; every adapter and send command is a fake script under $T that writes a local file,
# so no chat app is ever touched. OUTBOX_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
# Shared setup of the test_outbox*.sh files (issue #151): scratch state, a private tmux server, the helpers and the fake
# send adapter each part uses. Sourced, never run on its own; the parts run side by side. Exit 1 on any FAIL (per part).
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
# issue #999: bare fleet calls here play the human, so a lane that runs this file starts it again with no lane above it
if [ -z "${FLEET_TEST_AS_PERSON:-}" ] && python3 "$HERE/lane_env.py"; then
  FLEET_TEST_AS_PERSON=1 exec python3 "$HERE/fleet_as.py" human -- bash "$HERE/$(basename "$0")" "$@"
fi
FLEET=${OUTBOX_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/obtest.XXXXXX")
export FLEET_TMUX_SOCKET=obtest-$$
export FLEET_TMUX_SESSION=obs
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_DESK_PASSTHROUGH=0
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_OUTBOX_CONFIG FLEET_ROLES_FILE FLEET_COST_MODE
unset CODEX_THREAD_ID CODEX_SESSION_ID  # issue #175: a run from inside codex must still look like the human's shell
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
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
ob() { "$FLEET" outbox "$@" 2>&1; }
# issue #165: approve/send read the caller from its process ancestry, not FLEET_ROLE, so "as OUTBOX" means a real
# detached parent registered in the roster with role outbox (test/fleet_as.py), not just an env var
as_outbox() { python3 "$HERE/fleet_as.py" lane:outbox:OUTBOX -- "$@"; }
L=$FLEET_STATE/outbox/ledger.json
state() { jq -r --arg i "$1" '.[$i].state // "none"' "$L" 2>/dev/null || echo none; }
CFG=$FLEET_CONFIG_DIR/outbox.json

as_decide() { python3 "$HERE/fleet_as.py" lane:decide:DECIDE -- "$FLEET" outbox "$@"; }
send() { as_outbox "$FLEET" outbox send "$@"; }
preview() {
  card=$(as_decide preview "$1") || { printf '%s\n' "$card" >&2; return 1; }
  number=$(jq -er .number <<<"$card") || return
  send_label=$(jq -er '.label // .number' <<<"$card") || return  # what send names: 3, or 3b for a later version (#950)
  version=$(jq -er .version <<<"$card")
}
approve() { local id=$1; shift; as_decide approve "$id" --version "$version" --words "send $send_label" "$@"; }
refused() {
  local label=$1 rc=0; shift
  "$@" >"$T/refusal" 2>&1 || rc=$?
  eq "$label" 1 "$rc"
}
changed() {
  local label=$1 rc=0; shift
  "$@" >"$T/refusal" 2>&1 || rc=$?
  eq "$label" 4 "$rc"
}
approvals() { wc -l < "$FLEET_STATE/outbox/approvals.jsonl" | tr -d ' '; }
invocations() { if [ -f "$T/sent.log" ]; then wc -l < "$T/sent.log" | tr -d ' '; else echo 0; fi; }
cat > "$T/bin/fake-send" <<EOS
#!/usr/bin/env bash
set -eu
jq -ce 'del(.body_file) | .attachments |= map(del(.path))' "\$2" >> "$T/sent.log"
cp "\$(jq -er .body_file "\$2")" "$T/snapshot-body"
attachment=\$(jq -r '.attachments[0].path // empty' "\$2")
if [ -n "\$attachment" ]; then cp "\$attachment" "$T/snapshot-attachment"; fi
[ -f "$T/send-fails" ] && { echo 'adapter details must stay private' >&2; exit 1; }
[ -f "$T/send-invalid" ] && { printf '{broken'; exit 0; }
[ -f "$T/send-bad-bytes" ] && { printf '\\377'; exit 0; }
echo '{"sent": true, "mid": "mid-42"}'
[ ! -f "$T/send-unconfirmed" ] || exit 3
EOS
chmod +x "$T/bin/fake-send"
config() { printf '{"switches":{"teams":true,"messages":true},"replies":{"teams":{"command":["python3","%s","{thread}"]},"messages":{"command":["python3","%s","{thread}"]}},"send":{"apps":["teams","messages"],"enabled":%s,"snapshot":%s,"command":["%s","{id}","{approval_file}"],"unconfirmed_exit":[3]}}\n' "$HERE/outbox_reader.py" "$HERE/outbox_reader.py" "$1" "$2" "$T/bin/fake-send" > "$CFG"; }
