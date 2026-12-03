#!/usr/bin/env bash
# Tests for `fleet browse` (lib/fleet_browse.py, issue #84): claim/release round trip, lease loss on park/stop/tick,
# reap closes agent-origin tabs only, the one-relauncher lock, one foreground job at a time, desk -> BROWSE handoff.
# Never touches the real browser: a stub CDP HTTP server on an ephemeral port, a stub `cdp` CLI (FLEET_CDP_CLI), a
# temp CDP_ARTIFACT_DIR, FLEET_STATE and a private tmux socket. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
LC=$ROOT/bin/fleet-lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/browsetest.XXXXXX")
export FLEET_STATE=$T/state CDP_ARTIFACT_DIR=$T/cdp FLEET_TMUX_SOCKET=browsetest-$$ FLEET_TMUX_SESSION=bts
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BROWSER_RELAUNCH FLEET_TAB_WARN
mkdir -p "$FLEET_STATE" "$CDP_ARTIFACT_DIR" "$T/srv" "$FLEET_CLAUDE_HOME"
freeport() { python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])'; }
PIDS=() W=()
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$? p
  for p in ${PIDS[@]+"${PIDS[@]}"}; do kill "$p" 2>/dev/null; done
  for p in "$T"/srv/*.pid; do [ -f "$p" ] && kill "$(cat "$p")" 2>/dev/null; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }

# ---- stubs: CDP HTTP (json/version, json/list from pages.json, json/activate/<id> logged + moved to front)
cat > "$T/cdpsrv.py" <<'PY'
import base64, hashlib, http.server, json, os, socketserver, struct, sys
port, d = int(sys.argv[1]), sys.argv[2]
P = os.path.join(d, "pages.json")
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, body):
        b = body.encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def page_ws(self, page):  # a page socket: answers Runtime.evaluate with [visibilityState, hasFocus()] from pages.json
        acc = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101); self.send_header("Upgrade", "websocket"); self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", acc); self.end_headers(); self.wfile.flush()
        r = self.rfile; b0, b1 = r.read(2); n = b1 & 0x7F
        if n == 126: n = struct.unpack(">H", r.read(2))[0]
        m = r.read(4); req = json.loads(bytes(c ^ m[i % 4] for i, c in enumerate(r.read(n))))
        open(os.path.join(d, "probe.log"), "a").write(page["id"] + "\n")
        v = [page.get("vis", "hidden"), bool(page.get("focus"))]
        out = json.dumps({"id": req["id"], "result": {"result": {"type": "object", "value": v}}}).encode()
        self.wfile.write(bytes([0x81]) + (bytes([len(out)]) if len(out) < 126 else bytes([126]) + struct.pack(">H", len(out))) + out)
        self.wfile.flush(); self.close_connection = True
    def do_GET(self):
        pages = json.load(open(P)) if os.path.exists(P) else []
        if self.path == "/json/version": return self.send('{"Browser":"stub"}')
        if self.path == "/json/list":
            return self.send(json.dumps([dict(p, webSocketDebuggerUrl="ws://127.0.0.1:%d/devtools/page/%s" % (port, p["id"])) for p in pages]))
        if self.path.startswith("/devtools/page/"):
            i = self.path.rsplit("/", 1)[1]
            for p in pages:
                if p["id"] == i: return self.page_ws(p)
            self.send_response(404); self.end_headers(); return
        if self.path.startswith("/json/activate/"):
            i = self.path.rsplit("/", 1)[1]
            open(os.path.join(d, "activate.log"), "a").write(i + "\n")
            pages.sort(key=lambda p: p.get("id") != i); json.dump(pages, open(P, "w"))
            return self.send("Target activated")
        self.send_response(404); self.end_headers()
# no reverse DNS lookup on bind (HTTPServer.server_bind calls getfqdn, which can block for tens of seconds)
class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    server_bind = socketserver.TCPServer.server_bind
S(("127.0.0.1", port), H).serve_forever()
PY
# the cdp CLI stand-in: release_page unlinks the lease file when the token's nonce matches (cdp-toolkit's
# releaseLease); close_page drops the page from pages.json. Every call is logged.
cat > "$T/cdpcli" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$CDP_STUB_LOG"
python3 - "$@" <<'PY'
import json, os, re, sys
a = sys.argv[1:]; d = os.environ["CDP_ARTIFACT_DIR"]; P = os.environ["CDP_STUB_PAGES"]
def arg(k): return a[a.index(k) + 1] if k in a else None
if a[0] == "release_page":
    b, t, n = re.match(r"^([^:]+):(.+):([0-9a-f]{24})$", arg("--lease")).groups()
    f = os.path.join(d, "lease-%s-%s.json" % (b, t))
    if os.path.exists(f) and json.load(open(f)).get("nonce") == n: os.unlink(f); print('{"released":true}')
    else: print('{"released":false}')
elif a[0] == "close_page":
    t = arg("--target"); pages = json.load(open(P))
    json.dump([p for p in pages if p.get("id") != t], open(P, "w")); print('{"closed":true}')
PY
SH
chmod +x "$T/cdpcli"
export FLEET_CDP_CLI=$T/cdpcli CDP_STUB_LOG=$T/cdp.log CDP_STUB_PAGES=$T/srv/pages.json
: > "$CDP_STUB_LOG"
start_srv() { # port -> starts the stub, waits until it answers
  python3 "$T/cdpsrv.py" "$1" "$T/srv" >/dev/null 2>&1 & echo $! > "$T/srv/$1.pid"
  for _ in $(seq 50); do curl -s -m 1 "http://127.0.0.1:$1/json/version" >/dev/null 2>&1 && return 0; sleep 0.1; done
  return 1
}
pages() { python3 -c 'import json,sys; json.dump([{"id":i,"type":"page","url":"about:blank"} for i in sys.argv[2:]], open(sys.argv[1],"w"))' "$T/srv/pages.json" "$@"; }
nonce() { printf '%024x' "$1"; }
lease() { # target label pid n -> a cdp-toolkit lease record
  jq -n --arg t "$1" --arg l "$2" --argjson p "$3" --arg n "$(nonce "$4")" \
    '{backend:"chrome",targetId:$t,nonce:$n,pid:$p,label:$l,createdAt:0,lastUsedAt:0,ttlMs:900000,auto:false}' > "$CDP_ARTIFACT_DIR/lease-chrome-$1.json"
}
origin() { jq -n --arg t "$1" --arg l "$2" '{backend:"chrome",targetId:$t,label:$l,pid:1,createdAt:0}' > "$CDP_ARTIFACT_DIR/origin-chrome-$1.json"; }

PORT=$(freeport); export FLEET_CDP_URL=http://127.0.0.1:$PORT
pages TA TB TC TH
start_srv "$PORT" || { echo "FAIL stub CDP server did not start"; exit 1; }

# ---- control: the harness reports a failing check
ctl=$(FAILS=0; t "inner" false; echo "n=$FAILS"); t "control: a failing check prints FAIL" has "$ctl" "n=1"

# ---- claim and release round trip (a live holder: this shell's pid)
tok="chrome:TA:$(nonce 1)"
lease TA w1 $$ 1
o=$("$FLEET" browse claim "$tok" --lane w1 2>&1)
t "claim: OK, sees the cdp-toolkit lease held by its label" has "$o" "OK w1 claims TA; cdp-toolkit lease held by 'w1'"
t "claim: the record is in the fleet ledger with its token" jq -e --arg k "$tok" '.w1[0].target=="TA" and .w1[0].lease==$k' "$FLEET_STATE/browse/leases.json"
o=$(FLEET_NAME=w1 "$FLEET" browse claim TB 2>&1)
t "claim by target id, lane from FLEET_NAME, no lease: advisory record and a hint" has "$o" "no cdp-toolkit lease on it (claim it with claim_page, label w1"
o=$("$FLEET" browse claim TB --lane w2 2>&1)
t "claim of a tab another lane recorded: WARN, still recorded (never a gate)" has "$o" "WARN w1 already has TB on record"
o=$("$FLEET" browse leases 2>&1)
t "leases lists w1 (fleet TA,TB; cdp TA)" has "$o" "w1 fleet=TA,TB cdp=TA"
o=$("$FLEET" browse release "$tok" --lane w1 2>&1)
t "release: OK released through release_page" has "$o" "OK w1 released TA (released)"
t "release: the cdp-toolkit lease file is gone" test ! -e "$CDP_ARTIFACT_DIR/lease-chrome-TA.json"
t "release: the stub cdp CLI got release_page --lease <token>" grep -qx "release_page --lease $tok" "$CDP_STUB_LOG"
t "release: the ledger keeps w1's other record only" jq -e '.w1|map(.target)==["TB"]' "$FLEET_STATE/browse/leases.json"
lease TA other $$ 2
o=$("$FLEET" browse release "$tok" --lane w1 2>&1)
t "release of a reclaimed lease leaves the new holder's lease alone" bash -c 'printf "%s" "$1" | grep -q "reclaimed by '"'"'other'"'"'" && test -e "$2"' _ "$o" "$CDP_ARTIFACT_DIR/lease-chrome-TA.json"
rm -f "$CDP_ARTIFACT_DIR/lease-chrome-TA.json"
"$FLEET" browse release --all --lane w1 >/dev/null 2>&1; "$FLEET" browse release --all --lane w2 >/dev/null 2>&1
t "release --all empties the ledger" jq -e '.=={}' "$FLEET_STATE/browse/leases.json"
o=$("$FLEET" browse claim TA 2>&1); rc=$?
t "claim with no lane and no FLEET_NAME refuses (exit 2)" bash -c '[ "$1" = 2 ]' _ "$rc"

# ---- a lane that never claims: nothing blocks it (the stub cdp CLI acts on any tab, no fleet record involved)
: > "$CDP_STUB_LOG"
t "a lane that never claimed still drives cdp-toolkit directly" "$T/cdpcli" close_page --target TZ
t "control: that call never touched the fleet ledger" jq -e '.=={}' "$FLEET_STATE/browse/leases.json"

# ---- a parked or stopped lane loses its lease (tick, park, stop), and reap closes agent-origin tabs only
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T"
LIVEP=$(tmux -L "$FLEET_TMUX_SOCKET" display-message -p -t "=$FLEET_TMUX_SESSION:" '#{pane_id}')
jq -n --arg p "$LIVEP" '{live1:{cli:"claude",role:"worker",pane:$p},parked1:{cli:"claude",role:"worker",pane:"%nope",status:"parked"},stopped1:{cli:"claude",role:"worker",pane:"%999"}}' > "$FLEET_STATE/roster.json"
sleep 300 & HOLD=$!; PIDS+=("$HOLD")  # a live lease holder (the parked lane's MCP server outliving it)
lease TA parked1 "$HOLD" 3
"$FLEET" browse claim "chrome:TA:$(nonce 3)" --lane parked1 >/dev/null 2>&1
"$FLEET" browse claim TB --lane stopped1 >/dev/null 2>&1
"$FLEET" browse claim TC --lane live1 >/dev/null 2>&1
lease TH stopped1 999999 4   # the stopped lane's own lease, holder dead (dead-pid stale), on the human-opened tab TH
origin TA parked1; origin TC live1   # TA, TC agent-origin; TB and TH have no origin record
: > "$CDP_STUB_LOG"
tk=$(FLEET_KIT_LIB=$ROOT/lib "$LC" tick 2>&1)
t "tick: the parked lane lost its lease" has "$tk" "browse: parked1 (parked) lost 1 lease(s): TA"
t "tick: the stopped lane (dead pane) lost its leases" has "$tk" "browse: stopped1 (stopped (pane %999 dead)) lost 2 lease(s): TB TH"
t "tick: the live lane keeps its lease" hasnt "$tk" "browse: live1"
t "tick: the parked lane's live lease went back through release_page" grep -qx "release_page --lease chrome:TA:$(nonce 3)" "$CDP_STUB_LOG"
t "tick: the dead holder's lease file is left to cdp-toolkit's dead-pid rule" test -e "$CDP_ARTIFACT_DIR/lease-chrome-TH.json"
t "tick: ledger keeps only live1" jq -e 'keys==["live1"]' "$FLEET_STATE/browse/leases.json"
t "tick: a dead holder's stale lease is not counted as held" hasnt "$tk" "stopped1 1"
t "tick: leases per lane next to the tab count" has "$tk" "chrome tabs: 4 (agent 2, other 2); leases: live1 1"
t "tick never closes a tab" bash -c '! grep -q close_page "$1"' _ "$CDP_STUB_LOG"
tk2=$(FLEET_KIT_LIB=$ROOT/lib "$LC" tick 2>&1)
t "a second tick finds nothing more to release" hasnt "$tk2" "lost"
o=$("$FLEET" browse reap --dry-run 2>&1)
t "reap --dry-run: would close the parked lane's agent tab" has "$o" "would close TA (parked1, origin agent"
t "reap --dry-run closes nothing" bash -c '! grep -q close_page "$1"' _ "$CDP_STUB_LOG"
o=$("$FLEET" browse reap 2>&1)
t "reap closes the agent-origin tab TA by target id" grep -qx "close_page --target TA" "$CDP_STUB_LOG"
t "reap keeps TB (no agent origin) and says so" has "$o" "kept TB (stopped1): no agent origin record, never closed"
t "reap keeps TH (no agent origin)" has "$o" "kept TH (stopped1)"
t "reap never closes the live lane's tab TC or an unknown-origin tab" bash -c '! grep -qE "close_page --target (TB|TC|TH)" "$1"' _ "$CDP_STUB_LOG"
t "after reap the stub lists TB TC TH" jq -e 'map(.id)==["TB","TC","TH"]' "$T/srv/pages.json"
t "reap: summary line" has "$o" "OK reap: closed 1, kept 2 unknown-origin, 0 left to retry"
# park and stop release on the spot (fleet stop: kill the pane, then sweep this lane)
tmux -L "$FLEET_TMUX_SOCKET" new-window -d -t "=$FLEET_TMUX_SESSION:" -n s2 'sleep 300'
SP=$(tmux -L "$FLEET_TMUX_SOCKET" list-panes -t "=$FLEET_TMUX_SESSION:s2" -F '#{pane_id}')
jq --arg p "$SP" '.stop2={cli:"claude",role:"worker",pane:$p}' "$FLEET_STATE/roster.json" > "$T/r" && mv "$T/r" "$FLEET_STATE/roster.json"
"$FLEET" browse claim TC --lane stop2 >/dev/null 2>&1
o=$("$FLEET" stop stop2 2>&1)
t "fleet stop: the lane lost its lease on the spot" has "$o" "browse: stop2 (stopped (pane $SP dead)) lost 1 lease(s): TC"
t "fleet stop: stop2 gone from the ledger" jq -e 'has("stop2")|not' "$FLEET_STATE/browse/leases.json"
t "fleet park releases too (its sweep line is in park)" grep -q 'fleet_browse.py" sweep --lane "$name"' "$LC"
# ---- control: the sweep leaves a cdp-toolkit lease whose label is not a roster lane alone (the human's own, or pid-N)
lease TC pid-4242 $$ 5
FLEET_KIT_LIB=$ROOT/lib "$LC" tick >/dev/null 2>&1
t "control: an unlabelled lease is never released by the sweep" test -e "$CDP_ARTIFACT_DIR/lease-chrome-TC.json"
t "tick counts it as unlabelled" bash -c 'FLEET_KIT_LIB=$2/lib "$1" tick 2>&1 | grep -q "leases: live1 1, unlabelled 1"' _ "$LC" "$ROOT"
rm -f "$CDP_ARTIFACT_DIR/lease-chrome-TC.json"

# ---- relaunch lock: two lanes find the port down at once -> exactly one relaunch, the other waits for the port
RP=$(freeport)
export FLEET_BROWSER_RELAUNCH="echo x >> $T/relaunches; sleep 1; python3 $T/cdpsrv.py $RP $T/srv >/dev/null 2>&1 & echo \$! > $T/srv/$RP.pid"
( FLEET_CDP_URL=http://127.0.0.1:$RP FLEET_NAME=laneA "$FLEET" browse relaunch --wait 20 > "$T/ra.out" 2>&1; echo $? > "$T/ra.rc" ) &
W+=($!)
( FLEET_CDP_URL=http://127.0.0.1:$RP FLEET_NAME=laneB "$FLEET" browse relaunch --wait 20 > "$T/rb.out" 2>&1; echo $? > "$T/rb.rc" ) &
W+=($!)
wait "${W[@]}"; W=()
t "relaunch: exactly one relaunch ran (got $(wc -l < "$T/relaunches" 2>/dev/null | tr -d ' '))" test "$(wc -l < "$T/relaunches" | tr -d ' ')" = 1
t "relaunch: both lanes exit 0" bash -c '[ "$(cat "$1")" = 0 ] && [ "$(cat "$2")" = 0 ]' _ "$T/ra.rc" "$T/rb.rc"
t "relaunch: one says relaunched, the other waited and saw the port up" bash -c 'cat "$1" "$2" | grep -q "OK relaunched; port up" && cat "$1" "$2" | grep -q "^waiting: lane[AB] pid" && cat "$1" "$2" | grep -q "after lane[AB] pid .* relaunch"' _ "$T/ra.out" "$T/rb.out"
t "relaunch: the lock is gone afterwards" test ! -e "$FLEET_STATE/browse/relaunch.lock"
o=$(FLEET_CDP_URL=http://127.0.0.1:$RP "$FLEET" browse relaunch 2>&1)
t "relaunch with the port up: nothing to relaunch" has "$o" "nothing to relaunch"
t "still one relaunch" test "$(wc -l < "$T/relaunches" | tr -d ' ')" = 1
# control: two lanes with no shared lock (separate state dirs) relaunch twice: the check can see a double relaunch
kill "$(cat "$T/srv/$RP.pid")" 2>/dev/null; sleep 0.3
CP=$(freeport); : > "$T/relaunches"
export FLEET_BROWSER_RELAUNCH="echo x >> $T/relaunches; sleep 1; python3 $T/cdpsrv.py $CP $T/srv >/dev/null 2>&1 & echo \$! >> $T/srv/c.pids"
( FLEET_STATE=$T/s1 FLEET_CDP_URL=http://127.0.0.1:$CP "$FLEET" browse relaunch --wait 10 >/dev/null 2>&1 ) &
W+=($!)
( FLEET_STATE=$T/s2 FLEET_CDP_URL=http://127.0.0.1:$CP "$FLEET" browse relaunch --wait 10 >/dev/null 2>&1 ) &
W+=($!)
wait "${W[@]}"; W=()
t "control: without a shared lock two relaunches run" test "$(wc -l < "$T/relaunches" | tr -d ' ')" = 2
for p in $(cat "$T/srv/c.pids" 2>/dev/null); do kill "$p" 2>/dev/null; done
# a stale lock past its TTL is taken over
SP2=$(freeport); : > "$T/relaunches"
mkdir -p "$FLEET_STATE/browse/relaunch.lock"; printf 'ghost pid 1 on h\n%s\n' "$(( $(date +%s) - 600 ))" > "$FLEET_STATE/browse/relaunch.lock/owner"
export FLEET_BROWSER_RELAUNCH="echo x >> $T/relaunches; python3 $T/cdpsrv.py $SP2 $T/srv >/dev/null 2>&1 & echo \$! > $T/srv/$SP2.pid"
o=$(FLEET_CDP_URL=http://127.0.0.1:$SP2 "$FLEET" browse relaunch --ttl 120 --wait 10 2>&1)
t "relaunch: a lock older than its TTL is taken over and the relaunch runs" bash -c 'printf "%s" "$1" | grep -q "OK relaunched" && [ "$(wc -l < "$2" | tr -d " ")" = 1 ]' _ "$o" "$T/relaunches"
# a fresh lock held by a live relauncher whose port never comes: the waiter does not relaunch, it times out
DP=$(freeport); : > "$T/relaunches"
mkdir -p "$FLEET_STATE/browse/relaunch.lock"; printf 'busy pid 1 on h\n%s\n' "$(date +%s)" > "$FLEET_STATE/browse/relaunch.lock/owner"
o=$(FLEET_CDP_URL=http://127.0.0.1:$DP "$FLEET" browse relaunch --ttl 120 --wait 2 2>&1); rc=$?
t "relaunch: a waiter behind a fresh lock never relaunches; exit 1 when the port stays down" bash -c '[ "$1" = 1 ] && [ ! -s "$2" ] && printf "%s" "$3" | grep -q "still down"' _ "$rc" "$T/relaunches" "$o"
rm -rf "$FLEET_STATE/browse/relaunch.lock"

# ---- foreground jobs: one at a time, the previous front tab comes back afterwards
pages TC TB TH; : > "$T/srv/activate.log"
job="python3 -c 'import time,sys; open(sys.argv[1],\"a\").write(\"s %f\\n\" % time.time()); time.sleep(1); open(sys.argv[1],\"a\").write(\"e %f\\n\" % time.time())' $T/fg.log"
( "$FLEET" browse fg --wait 20 -- sh -c "curl -s $FLEET_CDP_URL/json/activate/TH >/dev/null; $job" > "$T/f1.out" 2>&1 ) &
W+=($!)
( "$FLEET" browse fg --wait 20 -- sh -c "curl -s $FLEET_CDP_URL/json/activate/TB >/dev/null; $job" > "$T/f2.out" 2>&1 ) &
W+=($!)
wait "${W[@]}"; W=()
t "fg: the two jobs never overlapped (s e s e)" bash -c 'test "$(cut -c1 "$1" | tr -d "\n")" = sese' _ "$T/fg.log"
t "fg: each job restored the front tab it found (TC first)" bash -c 'grep -q "front tab TC restored" "$1" "$2"' _ "$T/f1.out" "$T/f2.out"
t "fg: TC is the front tab again at the end" jq -e '.[0].id=="TC"' "$T/srv/pages.json"
t "fg: activate log ends with TC" bash -c 'test "$(tail -n 1 "$1")" = TC' _ "$T/srv/activate.log"
t "fg: the job's exit code is passed through" bash -c '"$1" browse fg -- sh -c "exit 3"; [ $? = 3 ]' _ "$FLEET"

# issue #111: /json/list lists a tab an agent just opened in the background FIRST; fg restores the tab that was
# visible and focused (TF), not the newest one (TN). Stub pages carry vis/focus; the page socket answers with them.
python3 -c 'import json,sys; json.dump([{"id":"TN","type":"page","url":"about:blank"},{"id":"TV","type":"page","url":"about:blank","vis":"visible"},{"id":"TF","type":"page","url":"about:blank","vis":"visible","focus":True},{"id":"TX","type":"page","url":"about:blank"}], open(sys.argv[1],"w"))' "$T/srv/pages.json"
: > "$T/srv/activate.log"; : > "$T/srv/probe.log"
t "#111 control: /json/list lists the newest tab TN first, ahead of the focused tab TF" bash -c 'curl -s "$1/json/list" | jq -e ".[0].id==\"TN\" and .[2].id==\"TF\""' _ "$FLEET_CDP_URL"
o=$("$FLEET" browse fg -- sh -c "curl -s $FLEET_CDP_URL/json/activate/TX >/dev/null" 2>&1)
t "#111: fg asked the pages in list order (TN first)" bash -c 'test "$(head -n 1 "$1")" = TN' _ "$T/srv/probe.log"
t "#111: fg restores the focused visible tab TF, not the newest tab TN" has "$o" "front tab TF restored"
t "#111: the last activate is TF" bash -c 'test "$(tail -n 1 "$1")" = TF' _ "$T/srv/activate.log"
python3 -c 'import json,sys; json.dump([{"id":"TN","type":"page","url":"about:blank"},{"id":"TV","type":"page","url":"about:blank","vis":"visible"},{"id":"TX","type":"page","url":"about:blank"}], open(sys.argv[1],"w"))' "$T/srv/pages.json"
o=$("$FLEET" browse fg -- true 2>&1)
t "#111: with no focused tab (browser not frontmost) the first visible tab TV comes back" has "$o" "front tab TV restored"
pages TN TX
o=$("$FLEET" browse fg -- true 2>&1)
t "#111: with no visible tab fg falls back to the first listed tab" has "$o" "front tab TN restored"

# issue #112: fg --help prints usage (exit 0) instead of running --help; a missing command is a FAIL line, rc 127
o=$("$FLEET" browse fg --help 2>&1); rc=$?
t "#112: fg --help exits 0" test "$rc" = 0
t "#112: fg --help prints the usage line" has "$o" "usage: fleet browse fg"
t "#112: fg --help has no traceback" hasnt "$o" "Traceback"
o=$("$FLEET" browse fg -h 2>&1)
t "#112: fg -h prints the usage line" has "$o" "usage: fleet browse fg"
o=$("$FLEET" browse fg -- sh -c 'printf "%s\n" "$@"' _ -h 2>&1)
t "#112: -h after -- belongs to the job, not to fg" has "$o" "-h"
o=$("$FLEET" browse fg -- /nonexistent/fleet-no-such-cmd 2>&1); rc=$?
t "#112: a missing command exits 127" test "$rc" = 127
t "#112: a missing command prints a FAIL line" has "$o" "FAIL cannot run /nonexistent/fleet-no-such-cmd"
t "#112: a missing command has no traceback" hasnt "$o" "Traceback"
t "#112: the fg lock is released after a missing command" "$FLEET" browse fg --wait 1 -- true

# ---- port
t "port: up" "$FLEET" browse port
t "port: down exits 1" bash -c '! FLEET_CDP_URL=http://127.0.0.1:1 "$1" browse port' _ "$FLEET"

# ---- desk -> BROWSE handoff: a coordination desk sends BROWSE a browser task with peer_send, BROWSE answers
for d in route decide watch learn; do
  t "$d.md hands browser tasks to BROWSE with peer_send" grep -q "hand it to BROWSE with \`peer_send\`" "$ROOT/roles/$d.md"
done
t "browse.md: do a desk's task and send the result back to that desk" grep -q "send the result back to the desk that asked" "$ROOT/roles/browse.md"
t "browse.md: lanes drive cdp-toolkit themselves, never through BROWSE" grep -q "Lanes drive cdp-toolkit themselves" "$ROOT/roles/browse.md"
MS=$T/mesh; mkdir -p "$MS"
FLEET_STATE=$MS python3 "$ROOT/lib/fleet_mesh.py" send DECIDE BROWSE "screenshot the PR page" >/dev/null 2>&1
t "handoff: DECIDE's task lands in BROWSE's inbox" bash -c 'jq -e "select(.from==\"DECIDE\" and .text==\"screenshot the PR page\")" "$1/inbox/BROWSE.jsonl"' _ "$MS"
FLEET_STATE=$MS python3 "$ROOT/lib/fleet_mesh.py" send BROWSE DECIDE "done: /tmp/shot.png" >/dev/null 2>&1
t "handoff: BROWSE's result lands in DECIDE's inbox" bash -c 'jq -e "select(.from==\"BROWSE\" and (.text|startswith(\"done:\")))" "$1/inbox/DECIDE.jsonl"' _ "$MS"

echo
[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
