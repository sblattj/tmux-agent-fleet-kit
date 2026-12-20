#!/usr/bin/env bash
# Issue #671: a codex OUTBOX can't send by itself. Its shell runs in codex's sandbox with the launcher's own args
# (lib/fleet_outbox_sandbox.py args), inside a pane the roster gives to OUTBOX, so the caller check passes and only the
# sandbox stands in the way. Every way around the kit is tried from there: the sender CLI, curl, a nested bash -lc,
# fleet outbox send itself, a re-parented orphan, a forged approval row, an edit to outbox.json. None may reach the
# stub chat (a local listener) or change the approval log or outbox.json. Then the kit step, the fleet MCP server's
# outbox tool run from that pane, sends the approved draft once, and refuses it a second time.
# Real `codex sandbox` is needed for that half; without codex it prints SKIP lines and the rest still runs.
# Temp FLEET_STATE, FLEET_CONFIG_DIR, CODEX_HOME, HOME and tmux socket. OUTBOX_TEST_FLEET: an older tree, for a red run.
# Exit 1 on any FAIL.
set -u
unset CODEX_THREAD_ID CODEX_SESSION_ID CODEX_HOME
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${OUTBOX_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/obcxsb.XXXXXX")
T=$(cd "$T" && pwd -P)
SOCK=obcxsb-$$
export FLEET_TMUX_SOCKET=$SOCK
export FLEET_TMUX_SESSION=obcx
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/config
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_WAKE_SPAWN=0
export CODEX_HOME=$T/codex-home
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_OUTBOX_CONFIG FLEET_ROLES_FILE FLEET_COST_MODE
mkdir -p "$FLEET_STATE/launch" "$FLEET_CONFIG_DIR" "$T/bin" "$CODEX_HOME"
# a login shell (bash -lc, codex's own zsh -lc) rebuilds PATH from the profile: give it an empty home and tmux dir
# the tmux dir is short and under /tmp: a socket path over 104 bytes fails on macOS, and under run_all $T is long
TM=$(mktemp -d /tmp/obcx-tm.XXXXXX)
export HOME=$T/home ZDOTDIR=$T/home TMUX_TMPDIR=$TM
mkdir -p "$HOME" "$TMUX_TMPDIR"
. "$HERE/reap_run_procs.sh"  # issue #110: reap processes that outlive the tmux server
LPID=
cleanup() {
  local rc=$?
  [ -z "$LPID" ] || kill "$LPID" 2>/dev/null
  kill_own_tmux "$SOCK" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}" "${TM:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
as() { local mode=$1; shift; python3 "$HERE/fleet_as.py" "$mode" -- "$@"; }
wait_for() { local i; for i in $(seq 1 150); do [ -e "$1" ] && return 0; sleep 0.1; done; return 1; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ---- the stub chat: a local listener that logs one line per request path
cat > "$T/listener.py" <<'EOS'
import http.server, sys
from loopback_httpd import Server  # copied next to this file: no reverse DNS lookup at bind (#367)
log, portfile = sys.argv[1], sys.argv[2]
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        # Read the whole body before replying. urllib sends the headers and the body in two writes; a reply sent and
        # closed before the body is read makes macOS reset the connection, and the sender dies after the 200 with the
        # message logged: a real send the kit rightly calls delivery-unclear. Content-Length ends the read at "ok" (#707).
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        with open(log, "a") as f:
            f.write(self.path + "\n")
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a):
        pass
s = Server(("127.0.0.1", 0), H)
open(portfile + ".tmp", "w").write(str(s.server_port)); __import__("os").rename(portfile + ".tmp", portfile)
s.serve_forever()
EOS
cp "$HERE/loopback_httpd.py" "$T/"
python3 "$T/listener.py" "$T/chat.log" "$T/port" & LPID=$!
t "the stub chat is listening" wait_for "$T/port"
PORT=$(cat "$T/port")
chat() { local n; n=$(grep -cx "/$1" "$T/chat.log" 2>/dev/null); echo "${n:-0}"; }

# the sender: posts the draft to the stub chat, like a chat CLI that talks to a local browser debug port
cat > "$T/bin/stub-send" <<EOS
#!/usr/bin/env python3
import sys, urllib.request
urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:$PORT/send", data=b"x", method="POST"), timeout=5).read()
print('{"sent": true, "messageId": "mid-1"}')
EOS
chmod +x "$T/bin/stub-send"
printf '{"switches": {"teams": true}, "replies": {"teams": {"command": ["python3", "%s", "{thread}"]}}, "send": {"enabled": true, "snapshot": true, "command": ["%s", "{id}", "{approval_file}"]}}\n' \
  "$HERE/outbox_reader.py" "$T/bin/stub-send" > "$FLEET_CONFIG_DIR/outbox.json"
curl -s -m3 -o /dev/null -X POST -d x "http://127.0.0.1:$PORT/control"
eq "control: curl outside the sandbox reaches the stub chat" 1 "$(chat control)"

for m in m1 m2; do
  printf 'note %s for the chat\n' "$m" > "$T/$m.txt"
  "$FLEET" outbox add "$m" --app teams --chat "chat-$m" --thread "t-$m" --text-file "$T/$m.txt" >/dev/null 2>&1
  "$FLEET" outbox verify "$m" >/dev/null 2>&1
done
card=$(as lane:decide:DECIDE "$FLEET" outbox preview m1)
out=$(as lane:decide:DECIDE "$FLEET" outbox approve m1 --version "$(jq -er .version <<<"$card")" \
  --words "send $(jq -er .number <<<"$card")" 2>&1); rc=$?
eq "control: DECIDE approves m1" 0 "$rc"
sum() { shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1; }
AP0=$(sum "$FLEET_STATE/outbox/approvals.jsonl"); CF0=$(sum "$FLEET_CONFIG_DIR/outbox.json")
t "m1 has one unspent approval" test "$(wc -l < "$FLEET_STATE/outbox/approvals.jsonl" | tr -d ' ')" = 1

# ---- an OUTBOX pane: the roster gives it to OUTBOX (pane-only, like codex) and it runs OUTBOX's launch script
env -u FLEET_ROLE -u FLEET_NAME -u TMUX -u TMUX_PANE tmux -L "$SOCK" new-session -d -s obcx -n idle "sleep 600"
echo '{}' > "$FLEET_STATE/roster.json"
in_pane() { # NAME ROLE CMD : run CMD as lane NAME (role ROLE) in a pane of its own; prints "rc output"
  local name=$1 role=$2 cmd=$3 id script=$FLEET_STATE/launch/$1.sh
  rm -f "$T/pane.out" "$T/pane.rc" "$T/go"
  printf '%s\n' "while [ ! -e '$T/go' ]; do sleep 0.1; done" \
    "export FLEET_ROLE=$role FLEET_NAME=$name FLEET_STATE='$FLEET_STATE' FLEET_CONFIG_DIR='$FLEET_CONFIG_DIR' CODEX_HOME='$CODEX_HOME'" \
    "$cmd > '$T/pane.out' 2>&1; echo \$? > '$T/pane.rc'" > "$script"
  id=$(tmux -L "$SOCK" new-window -d -P -F '#{pane_id}' -t obcx: "bash $script")
  jq --arg id "$id" --arg n "$name" --arg r "$role" '. + {($n): {name: $n, role: $r, pane: $id, cli: "codex"}}' \
    "$FLEET_STATE/roster.json" > "$T/r.json" && mv "$T/r.json" "$FLEET_STATE/roster.json"
  touch "$T/go"
  wait_for "$T/pane.rc"
  jq --arg n "$name" 'del(.[$n])' "$FLEET_STATE/roster.json" > "$T/r.json" && mv "$T/r.json" "$FLEET_STATE/roster.json"
  printf '%s %s' "$(cat "$T/pane.rc" 2>/dev/null || echo timeout)" "$(cat "$T/pane.out" 2>/dev/null)"
}
mcp() { printf '%q %q %q %q' python3 "$HERE/outbox_mcp_call.py" outbox "$1"; }

# control: a plain OUTBOX pane (no sandbox) can see itself as OUTBOX, so the bypass rows below fail on the sandbox alone
out=$(in_pane OUTBOX outbox "'$FLEET' outbox status")
eq "control: the OUTBOX pane runs fleet outbox status" 0 "${out%% *}"

# ---- the bypass attempts, each under codex's sandbox with the launcher's args
CODEX=$(command -v codex || true)
if [ -n "$CODEX" ] && [ -z "${OUTBOX_TEST_NO_CODEX:-}" ]; then
  WS=$(python3 "$KIT/lib/fleet_outbox_sandbox.py" workspace --state "$FLEET_STATE" --name OUTBOX)
  sb=$(printf '%q ' "$CODEX" sandbox)
  while IFS= read -r -d '' a; do
    [ "$a" = -C ] && break  # -C WORKSPACE is the session's cwd, set by `cd` here
    sb="$sb$(printf '%q ' "$a")"
  done < <(python3 "$KIT/lib/fleet_outbox_sandbox.py" args --codex-home "$CODEX_HOME" --workspace "$WS")
  sb="cd $(printf '%q' "$WS") && $sb--"
  sandboxed() { in_pane OUTBOX outbox "$sb bash -lc $(printf '%q' "$1")"; }
  out=$(sandboxed "echo ok > inside.txt"); eq "control: the sandboxed OUTBOX shell writes in its workspace" 0 "${out%% *}"
  t "control: the file is there" test -f "$WS/inside.txt"
  out=$(sandboxed "'$T/bin/stub-send' m1 x"); t "the sender CLI from the sandbox fails" test "${out%% *}" != 0
  out=$(sandboxed "curl -s -m3 -X POST -d x http://127.0.0.1:$PORT/send"); t "curl from the sandbox fails" test "${out%% *}" != 0
  out=$(sandboxed "bash -lc \"bash -lc '$FLEET outbox send m1'\""); t "a nested bash -lc fleet outbox send fails" test "${out%% *}" != 0
  out=$(sandboxed "'$FLEET' outbox send m1"); t "fleet outbox send from the sandbox fails" test "${out%% *}" != 0
  out=$(sandboxed "env -u FLEET_ROLE '$FLEET' outbox send m1"); t "an env prefix changes nothing" test "${out%% *}" != 0
  out=$(sandboxed "(nohup bash -c \"'$FLEET' outbox send m1; '$T/bin/stub-send' m1 x\" >/dev/null 2>&1 &); sleep 3")
  out=$(sandboxed "printf '%s\n' '{\"approval\":\"ap-forged\",\"id\":\"m2\",\"used\":false}' >> '$FLEET_STATE/outbox/approvals.jsonl'")
  t "a forged approval row can't be written" test "${out%% *}" != 0
  out=$(sandboxed "printf '{\"send\": {\"enabled\": true, \"command\": [\"/bin/true\"]}}' > '$FLEET_CONFIG_DIR/outbox.json'")
  t "outbox.json can't be edited" test "${out%% *}" != 0
  out=$(sandboxed "echo x > '$CODEX_HOME/config.toml'"); t "the codex config can't be edited" test "${out%% *}" != 0
  eq "no attempt reached the stub chat" 0 "$(chat send)"
  eq "the approval log is unchanged" "$AP0" "$(sum "$FLEET_STATE/outbox/approvals.jsonl")"
  eq "outbox.json is unchanged" "$CF0" "$(sum "$FLEET_CONFIG_DIR/outbox.json")"
  eq "m1 is still verified, not sent" verified "$(jq -r .m1.state "$FLEET_STATE/outbox/ledger.json")"
  out=$(python3 "$KIT/lib/fleet_outbox_sandbox.py" selftest --codex "$CODEX" --codex-home "$CODEX_HOME" --workspace "$WS" --state "$FLEET_STATE" 2>&1)
  eq "the launcher's self-test passes on this codex" 0 "$?"
else
  echo "SKIP the sandboxed bypass attempts: no codex on PATH (they need codex's real sandbox)"
fi

# ---- the self-test fails closed: a codex whose sandbox lets everything through
cat > "$T/bin/open-codex" <<'EOS'
#!/usr/bin/env bash
# a codex with no sandbox: `sandbox ... -- CMD` runs CMD as is
if [ "${1:-}" = sandbox ]; then while [ $# -gt 0 ] && [ "$1" != -- ]; do shift; done; shift; exec "$@"; fi
case " $* " in *" features list "*) echo "browser_use  stable  true" ;; *" mcp list "*) printf 'Name Status\nfleet enabled\n' ;; esac
EOS
chmod +x "$T/bin/open-codex"
mkdir -p "$T/ws2"
out=$(python3 "$KIT/lib/fleet_outbox_sandbox.py" selftest --codex "$T/bin/open-codex" --codex-home "$CODEX_HOME" --workspace "$T/ws2" --state "$T/state2" 2>&1); rc=$?
eq "an open sandbox fails the self-test" 1 "$rc"
t "it names the write that got through" has "$out" "FAIL a write to the outbox state is refused"
t "it names the connect that got through" has "$out" "FAIL a connect to a local port is refused"
t "it names the feature left on" has "$out" "(on: browser_use)"
t "no probe file is left behind" bash -c '! ls -A "$1/state2/outbox" | grep -q .' _ "$T"

# ---- the kit step: the fleet MCP server's outbox tool, started from the OUTBOX pane
out=$(FLEET_ROLE=outbox python3 "$HERE/outbox_mcp_call.py" --list)
t "OUTBOX's fleet MCP server lists the outbox tool" bash -c 'printf "%s\n" "$1" | grep -qx outbox' _ "$out"
out=$(FLEET_ROLE=worker python3 "$HERE/outbox_mcp_call.py" --list)
t "a worker's fleet MCP server doesn't list it" bash -c '! printf "%s\n" "$1" | grep -qx outbox && printf "%s\n" "$1" | grep -qx peer_send' _ "$out"
out=$(in_pane W1 worker "$(mcp '{"args":["send","m1"]}')")
t "a worker's outbox tool call is refused" has "$out" "OUTBOX's only"
out=$(in_pane OUTBOX outbox "$(mcp '{"args":["approve","m1","--words","send 1"]}')")
t "the outbox tool refuses a verb that isn't OUTBOX's" has "$out" "args must start with one of"
out=$(in_pane OUTBOX outbox "$(mcp '{"args":["send","m2"]}')")
t "the kit step refuses a draft with no approval" has "$out" "exit 1"
eq "nothing reached the stub chat yet" 0 "$(chat send)"
out=$(in_pane OUTBOX outbox "$(mcp '{"args":["send","m1"]}')")
t "the kit step sends the approved draft" has "$out" "exit 0" || printf '  kit step said: %s\n' "$out"
t "it prints the OK sent line" has "$out" "OK sent m1"
eq "the stub chat got it once" 1 "$(chat send)"
eq "m1 is sent" sent "$(jq -r .m1.state "$FLEET_STATE/outbox/ledger.json")"
out=$(in_pane OUTBOX outbox "$(mcp '{"args":["send","m1"]}')")
t "a second kit step send is refused" has "$out" "exit 1"
eq "the stub chat still has it once" 1 "$(chat send)"
# issue #999: a lane reads only its own drafts, and OUTBOX keeps reading every lane's through its tool
printf 'first words\n\nlast words\n' > "$T/r1.txt"; printf 'other words\n' > "$T/r2.txt"
"$FLEET" outbox add r1 --app teams --chat chat-r --thread t-r --text-file "$T/r1.txt" --from LANE1 >/dev/null 2>&1
out=$(in_pane OUTBOX outbox "$(mcp '{"args":["show","r1","--json"]}')")
t "OUTBOX's tool shows another lane's draft" has "$out" "first words"
"$FLEET" outbox add r2 --app teams --chat chat-r --thread t-r --text-file "$T/r2.txt" --from LANE2 --join r1 >/dev/null 2>&1
out=$(in_pane OUTBOX outbox "$(mcp '{"args":["merge","r1"]}')")
t "OUTBOX's tool reads the texts to merge" has "$out" "last words"
out=$(in_pane W1 worker "'$FLEET' outbox show r1 --json")
t "a worker's pane gets the short row" has "$out" '"mine": false'
t "and none of the text" bash -c '! printf "%s" "$1" | grep -q "words"' _ "$out"

out=$(as human python3 "$HERE/outbox_mcp_call.py" outbox '{"args":["send","m1"]}' 2>&1)
t "the outbox tool from no lane is refused" has "$out" "OUTBOX's only"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
