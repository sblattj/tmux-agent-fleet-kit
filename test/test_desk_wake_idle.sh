#!/usr/bin/env bash
# Issue #401: a lane's idle time is its own, not its tmux window's. Every lane here sits in ONE window with a pane that
# prints all the time, and the real `fleet tick` runs: the idle desk gets its cron wake, a desk with a turn running gets
# none (its status stamp is older than the interval, as Claude writes it only when the status changes) and is not
# idle-parked, each CLI's lastActive comes from its own records, and an overdue cron wake prints a WARN.
# Private tmux socket, temp state and homes, a fake mesh send. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
LC=$HERE/../bin/fleet-lifecycle
FIX=$HERE/fixtures/lifecycle
command -v tmux >/dev/null || { echo "SKIP no tmux"; exit 0; }
T=$(mktemp -d "${TMPDIR:-/tmp}/wakeidle.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=wakeidle-$$ FLEET_TMUX_SESSION=wakeidle FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CLAUDE_PROJECTS=$T/claude/projects FLEET_ROLES_FILE=$T/roles.toml FLEET_TICK_HOOKS_SEND=$T/send
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NOW
W=$T/work SRVPID= OCPIDS= HOSTPID=
SK=$(mktemp -d /tmp/wakeidle.XXXXXX)  # short: AF_UNIX paths stop at 104 bytes
mkdir -p "$FLEET_STATE/inbox" "$T/claude/sessions" "$T/claude/projects/slug" "$T/codex/sessions/2026/01/01" "$T/kiro/sessions" "$W"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  [ -z "$SRVPID" ] || kill "$SRVPID" 2>/dev/null
  [ -z "$OCPIDS" ] || kill $OCPIDS 2>/dev/null
  [ -z "$HOSTPID" ] || kill "$HOSTPID" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}" "${SK:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 60 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
. "$HERE/lifecycle_common.sh"
. "$HERE/lane_pane.sh"
ticks() { "$LC" tick --json --no-hooks; }  # reading a field sends no wake
printf '#!/bin/sh\nprintf "%%s\\n" "$2" >> "%s/sent"\n' "$T" > "$T/send"; chmod +x "$T/send"

NOISY=$(mkwin desks 'while :; do date; sleep 0.2; done')
lane_split() { # name: that lane's own pane in the noisy window, started the way the launcher does (issue #388)
  tm select-layout -t "$NOISY" tiled >/dev/null
  tm split-window -d -P -F '#{pane_id}' -t "$NOISY" "$(lane_cmd "$FLEET_STATE" "$1")"
}
IDLE=$(lane_split LEARN)
BUSY=$(lane_split WATCH)
OWNPID=$$   # a live pid for the session files
sess() { # sid status secs-ago [pid]: Claude's sessions/<pid>.json (ms epochs)
  jq -n --arg s "$1" --arg st "$2" --argjson t "$(ago "$3")" --argjson p "${4:-$OWNPID}" \
    '{pid:$p,sessionId:$s,kind:"interactive",status:$st,statusUpdatedAt:($t*1000),updatedAt:($t*1000)}' > "$T/claude/sessions/$1.json"
}
# Every stamp counts back from T0, so a lane's own time is compared exactly however slow the box is.
T0=$(date +%s)
ago() { echo "$((T0 - $1))"; }
iso_ago() { python3 -c 'import sys,time;print(time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(int(sys.argv[1]))))' "$(ago "$1")"; }
now_ish() { [ "${1%.*}" -ge "$(ago 60)" ]; }  # active now, or the noisy window's time; the lanes' own stamps are 300 s or older
sent() { grep -cx "$1" "$T/sent" 2>/dev/null || true; }
fresh() { T0=$(date +%s); printf '{}\n' > "$FLEET_STATE/roster.json"; : > "$T/sent"; rm -f "$FLEET_STATE/wake.json" "$T"/claude/sessions/*.json; }

# ---- the issue's failure case, and its control
fresh
printf '[wake]\nlearn = "cron:1m"\nwatch = "cron:1m"\n[idle_park]\nlearn = "5m"\nwatch = "5m"\n' > "$FLEET_ROLES_FILE"
addlane LEARN claude learn "$(uid 1)" "$IDLE"; sess "$(uid 1)" idle 600
addlane WATCH claude watch "$(uid 2)" "$BUSY"; sess "$(uid 2)" busy 600
wact=$(tm display -p -t "$IDLE" '#{window_activity}')
t "the idle desk's window is active now (the noisy pane)" now_ish "$wact"
out=$("$LC" tick 2>&1)
eq "idle desk beside a noisy pane gets its wake" 1 "$(sent LEARN)"
t "tick prints the wake with the desk's own idle time" has "$out" "WAKE LEARN (cron:1m, idle 10m)"
eq "control: a desk with a turn running gets none" 0 "$(sent WATCH)"
eq "idle desk's lastActive is its own status time" "$(ago 600)" "$(field LEARN lastActive)"
t "a running turn counts as active now" now_ish "$(field WATCH lastActive)"
eq "idle desk past idle_park -> park" park "$(field LEARN action)"
eq "control: a desk busy longer than idle_park is not parked" - "$(field WATCH action)"
sess "$(uid 1)" shell 600
eq "shell (idle with a background command) keeps its own time" "$(ago 600)" "$(field LEARN lastActive)"
sess "$(uid 1)" waiting 600; : > "$T/sent"; rm -f "$FLEET_STATE/wake.json"; "$LC" tick >/dev/null 2>&1
eq "a desk stopped in a dialog mid-turn gets no wake" 0 "$(sent LEARN)"
eq "a desk stopped in a dialog mid-turn is not parked" - "$(field LEARN action)"
sess "$(uid 1)" idle 600; mkdir -p "$T/claude/projects/slug/$(uid 1)/subagents"; echo '{}' > "$T/claude/projects/slug/$(uid 1)/subagents/agent-a.jsonl"
t "a subagent still writing counts as activity" now_ish "$(field LEARN lastActive)"
rm -rf "${T:?}/claude/projects/slug/$(uid 1)"
rm -f "$T"/claude/sessions/*.json
t "no session record: the window time is the fallback (looks active)" now_ish "$(field LEARN lastActive)"

# ---- issue #388: an old desk row that names WATCH's pane (pane ids start over with the tmux server) is not that desk
fresh
addlane WATCH claude watch "$(uid 2)" "$BUSY"; sess "$(uid 2)" idle 600
addlane OLDLEARN claude learn "$(uid 3)" "$BUSY" "{\"at\":\"$(iso_ago 3600)\",\"lastActive\":\"$(iso_ago 3000)\"}"
out=$("$LC" tick 2>&1)
eq "control: the desk whose pane it is gets its wake" 1 "$(sent WATCH)"
eq "an old row on that pane gets no wake" 0 "$(sent OLDLEARN)"
t "and no overdue WARN" hasnt "$out" "WARN wake OLDLEARN"
eq "its pane is not alive" false "$(field OLDLEARN paneAlive)"
eq "and it never takes the window's time" "$(ago 3000)" "$(field OLDLEARN lastActive)"
eq "nor is it up for an idle park" - "$(field OLDLEARN action)"

# ---- the other CLIs, idle and mid-turn, in the same noisy window
fresh
roll() { # sid secs-ago rows...: a codex rollout whose last write is secs-ago
  local f=$T/codex/sessions/2026/01/01/rollout-2026-01-01T00-00-00-$1.jsonl s=$2 r; shift 2; : > "$f"
  for r in "$@"; do printf '{"timestamp":"%s","type":"event_msg","payload":{"type":"%s"}}\n' "$(iso_ago "$s")" "$r" >> "$f"; done
  python3 -c 'import os,sys;os.utime(sys.argv[1],(float(sys.argv[2]),)*2)' "$f" "$(ago "$s")"
}
roll cx-idle 600 task_started task_complete; roll cx-abort 600 task_started turn_aborted; roll cx-busy 600 task_started
for s in idle abort busy; do addlane "x$s" codex learn "cx-$s" "$(lane_split "x$s")"; done
addlane xold codex learn cx-busy "$(lane_split xold)" "{\"at\":\"$(iso_ago 300)\"}"
eq "codex idle: its rollout time" "$(ago 600)" "$(field xidle lastActive)"
eq "codex interrupted turn: idle" "$(ago 600)" "$(field xabort lastActive)"
t "codex open turn: active now" now_ish "$(field xbusy lastActive)"
eq "codex turn left open before the lane's last launch is not running; idle counts from that launch" "$(ago 300)" "$(field xold lastActive)"

kdir() { # sid rows...: a kiro session last written 600 s ago
  local d=$KIRO_HOME/sessions/h/$1 r; shift; mkdir -p "$d"; : > "$d/messages.jsonl"
  for r in "$@"; do printf '{"timestamp":"%s","payload":{"type":"%s"}}\n' "$(iso_ago 600)" "$r" >> "$d/messages.jsonl"; done
  printf '{"lastModifiedAt":"%s"}\n' "$(iso_ago 600)" > "$d/session.json"
}
kdir sess_idle turn_start assistant turn_end; kdir sess_busy turn_start tool_call
addlane kidle kiro learn sess_idle "$(lane_split kidle)"; addlane kbusy kiro learn sess_busy "$(lane_split kbusy)"
eq "kiro idle: its session time" "$(ago 600)" "$(field kidle lastActive)"
t "kiro open turn: active now" now_ish "$(field kbusy lastActive)"

aconv() { # cid last-row-json
  local d; d=$(afix agy-none "$1"); printf '%s\n' "$2" > "$d/transcript_full.jsonl"
  python3 -c 'import os,sys;os.utime(sys.argv[1],(float(sys.argv[2]),)*2)' "$d/transcript_full.jsonl" "$(ago 600)"
}
aconv "$(uid 11)" "{\"type\":\"PLANNER_RESPONSE\",\"status\":\"DONE\",\"content\":\"done\",\"created_at\":\"$(iso_ago 600)\"}"
aconv "$(uid 12)" "{\"type\":\"PLANNER_RESPONSE\",\"status\":\"DONE\",\"tool_calls\":[{\"name\":\"run\"}],\"created_at\":\"$(iso_ago 600)\"}"
addlane aidle agy learn "$(uid 11)" "$(lane_split aidle)"; addlane abusy agy learn "$(uid 12)" "$(lane_split abusy)"
eq "agy idle: its transcript time" "$(ago 600)" "$(field aidle lastActive)"
t "agy tool call with no answer yet: active now" now_ish "$(field abusy lastActive)"

# OpenCode answers /session/status for one directory, its own or the one asked for, and names each directory it loads in
# its log. One server per lane, as in a fleet: argv is the port file, the session's time, its directory, the directory
# that runs a turn ("-" for none), the one with an unreadable status ("-" for none)
export XDG_DATA_HOME=$T/ocdata
mkdir -p "$XDG_DATA_HOME/opencode/log"; : > "$XDG_DATA_HOME/opencode/log/opencode.log"
cat > "$T/oc2.py" <<'PY'
import http.server, json, os, sys
from urllib.parse import parse_qs, urlsplit
from loopback_httpd import Server
up, home, busy, odd = int(sys.argv[2]) * 1000, sys.argv[3], sys.argv[4], sys.argv[5]
LOG, ORDER = os.environ["XDG_DATA_HOME"] + "/opencode/log/opencode.log", os.path.dirname(sys.argv[1]) + "/oc.order"
def add(path, line):
    with open(path, "a") as fh:
        fh.write(line + "\n")
def log(text):
    add(LOG, "timestamp=2026-01-01T00:00:00.000Z level=INFO run=r%d message=%s" % (os.getpid(), text))
class H(http.server.BaseHTTPRequestHandler):
    def out(self, body):
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(body).encode())
    def do_GET(self):
        u = urlsplit(self.path); d = parse_qs(u.query).get("directory", ["/srv"])[0]
        if u.path == "/session/status":
            add(ORDER, "status")
            return self.out("not a map" if d == odd else {"ses_x": {"type": "busy"}} if d == busy else {})
        if u.path == "/path":
            return self.out({"directory": "/srv"})
        if u.path == "/session/ses_lane":
            return self.out({"id": "ses_lane", "title": "x", "directory": home, "time": {"created": up, "updated": up}})
        self.send_response(404); self.end_headers()
    def do_POST(self):
        m = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())["message"]
        add(ORDER, "mark")
        log(m + " service=fleet"); self.out(True)
    def log_message(self, *a): pass
for d in dict.fromkeys(["/srv", home, busy, odd]):
    if d != "-":
        log('"creating instance" directory=' + d)
s = Server(("127.0.0.1", 0), H)
open(sys.argv[1], "w").write(str(s.server_address[1]))
s.serve_forever()
PY
kill "$SRVPID" 2>/dev/null; SRVPID=
oclane() { # name session-directory busy-directory odd-directory
  python3 "$T/oc2.py" "$T/$1.port" "$(ago 600)" "$2" "$3" "$4" >/dev/null 2>&1 & OCPIDS="$OCPIDS $!"
  for _ in $(seq 100); do [ -s "$T/$1.port" ] && break; sleep 0.1; done
  addlane "$1" opencode learn ses_lane "$(lane_split "$1")" "{\"port\":$(cat "$T/$1.port")}"
}
oclane oidle /srv - -; oclane obusy /srv /srv -; oclane omoved /moved /moved -; oclane ostill /still - -
oclane ochild /still /third -; oclane oodd /odd - /odd
addlane onone opencode learn ses_lane "$(lane_split onone)" '{"port":1}'
eq "opencode idle: its session time" "$(ago 600)" "$(field oidle lastActive)"
t "opencode busy: active now" now_ish "$(field obusy lastActive)"
# issue #479: a lane resumed in another folder keeps its session's old directory, and its turn shows only there
eq "opencode busy in its session's own directory: the turn is open" true "$(field omoved turnOpen)"
t "opencode busy in its session's own directory: active now" now_ish "$(field omoved lastActive)"
eq "control, idle in another directory: no open turn" false "$(field ostill turnOpen)"
eq "control, idle in another directory: its session time" "$(ago 600)" "$(field ostill lastActive)"
eq "opencode child session busy in a third directory: the turn is open" true "$(field ochild turnOpen)"
eq "opencode status unreadable: counts as an open turn" true "$(field oodd turnOpen)"
eq "opencode server unreachable: counts as an open turn" true "$(field onone turnOpen)"
t "opencode server unreachable: active now" now_ish "$(field onone lastActive)"
# a read takes over a second, so one command asks four servers at a time: of the six marks, four come before the first status
for c in "tick --json --no-hooks" cleanup; do
  : > "$T/oc.order"; "$LC" $c >/dev/null 2>&1
  eq "fleet ${c%% *} reads four opencode lanes at a time" 4 "$(sed '/status/,$d' "$T/oc.order" | grep -c mark)"
done
kill $OCPIDS 2>/dev/null; OCPIDS=

# ---- an ACP lane has no pane: its host's status file says whether a turn runs
mkdir -p "$FLEET_STATE/acp"
acp() { # name turn: a live host that wrote its status 600 s ago
  printf '{"name":"%s","hostPid":%s,"turn":"%s"}\n' "$1" "$OWNPID" "$2" > "$FLEET_STATE/acp/$1.status.json"
  python3 -c 'import os,sys;os.utime(sys.argv[1],(float(sys.argv[2]),)*2)' "$FLEET_STATE/acp/$1.status.json" "$(ago 600)"
  addlane "$1" kiro learn "" "" '{"transport":"acp"}'
}
acp hidle idle; acp hbusy busy
cat > "$T/host.py" <<'PY'
import socketserver, sys
class H(socketserver.StreamRequestHandler):
    def handle(self):
        self.rfile.readline(); self.wfile.write(b'{"ok": true}\n')
socketserver.ThreadingUnixStreamServer(sys.argv[1], H).serve_forever()
PY
python3 "$T/host.py" "$SK/s" >/dev/null 2>&1 & HOSTPID=$!
for _ in $(seq 100); do [ -S "$SK/s" ] && break; sleep 0.1; done
ln -s "$SK/s" "$FLEET_STATE/acp/hidle.sock"; ln -s "$SK/s" "$FLEET_STATE/acp/hbusy.sock"
eq "the fake acp host is alive" true "$(field hbusy paneAlive)"
eq "acp idle: its host's status time" "$(ago 600)" "$(field hidle lastActive)"
t "acp busy: active now" now_ish "$(field hbusy lastActive)"

# ---- WARN: a cron wake that has not fired for several intervals
fresh
warns() { "$LC" tick 2>&1 | grep -c "^WARN wake LEARN" || true; }
addlane LEARN claude learn "$(uid 1)" "$IDLE" "{\"at\":\"$(iso_ago 3600)\"}"; sess "$(uid 1)" busy 600
eq "never woken since its launch 60 intervals ago, still busy -> WARN" 1 "$(warns)"
eq "and again on the next tick" 1 "$(warns)"
eq "control: the lane that runs the tick is not warned about" 0 "$(FLEET_NAME=LEARN warns)"
T0=$(date +%s); printf '{"LEARN":"%s"}\n' "$(iso_ago 120)" > "$FLEET_STATE/wake.json"
eq "control: woken two intervals ago -> no WARN" 0 "$(warns)"
printf '{"LEARN":"%s"}\n' "$(iso_ago 3600)" > "$FLEET_STATE/wake.json"
eq "last wake 60 intervals ago -> WARN" 1 "$(warns)"
sess "$(uid 1)" idle 600
eq "control: the wake fires on this tick -> no WARN" 0 "$(warns)"
T0=$(date +%s); addlane LEARN claude learn "$(uid 1)" "$IDLE" "{\"at\":\"$(iso_ago 120)\"}"; sess "$(uid 1)" busy 60; rm -f "$FLEET_STATE/wake.json"
eq "control: launched two intervals ago, never woken -> no WARN" 0 "$(warns)"

echo "desk wake idle: $FAILS failed"
[ "$FAILS" = 0 ]
