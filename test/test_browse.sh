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
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_STATE=$T/state CDP_ARTIFACT_DIR=$T/cdp FLEET_TMUX_SOCKET=browsetest-$$ FLEET_TMUX_SESSION=bts
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BROWSER_RELAUNCH FLEET_TAB_WARN CDP_BASE CDP_ENDPOINTS CDP_ENDPOINTS_FILE CDP_BROWSER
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
import base64, hashlib, http.server, json, os, struct, sys
from loopback_httpd import ThreadingServer  # copied next to this file: no reverse DNS lookup at bind (#367)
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
ThreadingServer(("127.0.0.1", port), H).serve_forever()
PY
cp "$HERE/loopback_httpd.py" "$T/"  # cdpsrv.py imports it from its own dir
# the cdp CLI stand-in: release_page unlinks the lease file when the token's nonce matches (cdp-toolkit's
# releaseLease); close_page drops the page from pages.json and its lease file, behind cdp-toolkit's lease gate (#377):
# a live lease needs its token, and a token for a stale lease (dead pid or expired) is refused. Every call is logged.
# Like cdp-toolkit it picks its own browser from CDP_ENDPOINTS_FILE, CDP_ENDPOINTS and CDP_BASE, never FLEET_CDP_URL (#379).
cat > "$T/cdpcli" <<'SH'
#!/usr/bin/env bash
if [ $# = 0 ]; then  # the MCP server, asked only for its version
  echo mcp >> "$CDP_STUB_LOG"; read -r _; v=3.15.0; [ "${STUB_TOOLKIT:-}" != old ] || v=3.13.0
  printf '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2024-11-05","serverInfo":{"name":"cdp-toolkit","version":"%s"}}}\n' "$v"; exit 0
fi
python3 - "$@" <<'PY'
import json, os, re, sys, time
a = sys.argv[1:]
if "--json" in a:  # --json and --key value mean the same to cdp-toolkit; log and read one form
    i = a.index("--json"); a[i:i + 2] = [x for k, v in json.loads(a[i + 1]).items() for x in ("--" + k, str(v))] or a[i:i + 2]
for f in (os.environ["CDP_STUB_LOG"] + ".all", os.environ["CDP_STUB_LOG"]):  # .all is never emptied (#392)
    with open(f, "a") as h: h.write(" ".join(a) + "\n")
OLD = os.environ.get("STUB_TOOLKIT") == "old"  # 3.13.0: close_page ignores ifUntouched and closes (#451)
d = os.environ["CDP_ARTIFACT_DIR"]; P = os.environ["CDP_STUB_PAGES"]
def arg(k): return a[a.index(k) + 1] if k in a else None
if a[0] == "inspect_page_close_state":  # VN: the page does not answer
    print(json.dumps({"documentId": None if arg("--target") == "VN" else "DOC-" + arg("--target")}))
elif a[0] == "release_page":
    b, t, n = re.match(r"^([^:]+):(.+):([0-9a-f]{24})$", arg("--lease")).groups()
    f = os.path.join(d, "lease-%s-%s.json" % (b, t))
    if os.path.exists(f) and json.load(open(f)).get("nonce") == n: os.unlink(f); print('{"released":true}')
    else: print('{"released":false}')
elif a[0] in ("close_page", "list_tab_groups"):
    eps = dict(e.split("=", 1) for e in os.environ.get("CDP_ENDPOINTS", "").split(",") if e); name = "default"
    if os.environ.get("CDP_ENDPOINTS_FILE"):
        c = json.load(open(os.environ["CDP_ENDPOINTS_FILE"])); name = c.get("default", name)
        eps.update((k, v["base"]) for k, v in c["endpoints"].items())
    if os.environ.get("CDP_BASE"): eps["default"] = os.environ["CDP_BASE"]
    base = eps.get(name, "http://127.0.0.1:9222").rstrip("/")
    if os.environ.get("CDP_BROWSER", "chrome") != "chrome": sys.exit('{"error":"asked to act on %s"}' % os.environ["CDP_BROWSER"])
    if base == os.environ.get("CDP_STUB_URL2"): P = os.environ["CDP_STUB_PAGES2"]
    elif base != os.environ["CDP_STUB_URL"]: sys.exit('{"error":"no stub browser at %s"}' % base)
    if a[0] == "list_tab_groups":  # a tab is where its record says it was put, unless pages.json has "group" ("" = dragged out) (#391)
        if os.environ.get("STUB_GROUPS") == "fail": sys.exit('{"error":"the helper did not start"}')
        if os.environ.get("STUB_GROUPS") == "odd": print('{"windows":null}'); sys.exit(0)
        gs = {}
        for p in json.load(open(P)):
            f = os.path.join(d, "origin-chrome-%s.json" % p["id"])
            g = p.get("group", json.load(open(f)).get("group") if os.path.exists(f) else None)
            if g: gs.setdefault(g, []).append({"tabId": 1, "targetId": p["id"]})
        print(json.dumps({"windows": [{"windowId": 1, "groups": [{"groupId": i, "title": g, "tabs": v} for i, (g, v) in enumerate(gs.items())]}]}))
        sys.exit(0)
    t = arg("--target"); pages = json.load(open(P)); f = os.path.join(d, "lease-chrome-%s.json" % t); held = None
    if os.path.exists(f):
        held = json.load(open(f))
        try: os.kill(held["pid"], 0)
        except OSError: held = None
        if held and time.time() * 1000 - held["lastUsedAt"] > held["ttlMs"]: held = None
    tok = arg("--lease")
    if tok and not held: sys.exit('{"error":"target %s is not leased any more"}' % t)
    if held and (not tok or not tok.endswith(":" + held["nonce"])): sys.exit('{"error":"target %s is leased by %s"}' % (t, held["label"]))
    if arg("--ifUntouched") and not OLD and (t == "VK" or arg("--ifUntouched") != "DOC-" + t):  # VK: typed in
        print(json.dumps({"closed": t, "success": False, "status": "kept", "reason": "The page has been used."})); sys.exit(0)
    if t == "VF": print(json.dumps({"closed": t, "success": False})); sys.exit(0)  # the browser refused: exit 0, still open
    if os.path.exists(f): os.unlink(f)
    json.dump([p for p in pages if p.get("id") != t], open(P, "w")); print('{"closed":"%s","success":true}' % t)
PY
SH
chmod +x "$T/cdpcli"
export FLEET_CDP_CLI=$T/cdpcli CDP_STUB_LOG=$T/cdp.log CDP_STUB_PAGES=$T/srv/pages.json
: > "$CDP_STUB_LOG"
start_srv() { # port [dir] -> starts the stub, waits until it answers
  python3 "$T/cdpsrv.py" "$1" "${2:-$T/srv}" >/dev/null 2>&1 & echo $! > "$T/srv/$1.pid"
  for _ in $(seq 50); do curl -s -m 1 "http://127.0.0.1:$1/json/version" >/dev/null 2>&1 && return 0; sleep 0.1; done
  return 1
}
pages() { python3 -c 'import json,sys; json.dump([{"id":i,"type":"page","url":"about:blank"} for i in sys.argv[2:]], open(sys.argv[1],"w"))' "$T/srv/pages.json" "$@"; }
nonce() { printf '%024x' "$1"; }
lease() { # target label pid n [idle seconds] -> a cdp-toolkit lease record (ttl 900 s), last used now or that long ago
  jq -n --arg t "$1" --arg l "$2" --argjson p "$3" --arg n "$(nonce "$4")" --argjson u "$(( ($(date +%s) - ${5:-0}) * 1000 ))" \
    '{backend:"chrome",targetId:$t,nonce:$n,pid:$p,label:$l,createdAt:$u,lastUsedAt:$u,ttlMs:900000,auto:false}' > "$CDP_ARTIFACT_DIR/lease-chrome-$1.json"
}
origin() { # target label [jq filter]: a cdp-toolkit record of a background tab a server opened and put in its label's group (#391); pid 1 is alive
  jq -n --arg t "$1" --arg l "$2" '{backend:"chrome",targetId:$t,label:$l,pid:1,createdAt:0,openedBy:"server",kept:false,group:$l}'" | ${3:-.}" > "$CDP_ARTIFACT_DIR/origin-chrome-$1.json"
}

PORT=$(freeport); export FLEET_CDP_URL=http://127.0.0.1:$PORT
export CDP_BASE=$FLEET_CDP_URL CDP_STUB_URL=$FLEET_CDP_URL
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
lanepane() { # name -> the id of a new pane started the way the launcher starts lane NAME (issue #388)
  mkdir -p "$FLEET_STATE/launch"; echo 'exec sleep 300' > "$FLEET_STATE/launch/$1.sh"
  tmux -L "$FLEET_TMUX_SOCKET" new-window -d -P -F '#{pane_id}' -t "=$FLEET_TMUX_SESSION:" -n "$1" "bash $(printf %q "$FLEET_STATE/launch/$1.sh")"
}
LIVEP=$(lanepane live1)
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
t "reap --dry-run: would close the parked lane's agent tab" has "$o" "would close TA (parked1, group 'parked1')"
t "reap --dry-run closes nothing" bash -c '! grep -q "close_page --target" "$1"' _ "$CDP_STUB_LOG"
o=$("$FLEET" browse reap 2>&1)
t "reap closes the agent-origin tab TA by target id" grep -qx "close_page --target TA --ifUntouched DOC-TA" "$CDP_STUB_LOG"
t "reap keeps TB (no agent origin) and says so" has "$o" "kept TB (stopped1): no agent origin record, never closed"
t "reap keeps TH (no agent origin)" has "$o" "kept TH (stopped1)"
t "reap never closes the live lane's tab TC or an unknown-origin tab" bash -c '! grep -qE "close_page --target (TB|TC|TH)" "$1"' _ "$CDP_STUB_LOG"
t "after reap the stub lists TB TC TH" jq -e 'map(.id)==["TB","TC","TH"]' "$T/srv/pages.json"
t "reap: summary line" has "$o" "OK reap: closed 1, kept 2 (0 never in a tab group), 0 left to retry"
# park and stop release on the spot (fleet stop: kill the pane, then sweep this lane)
SP=$(lanepane stop2)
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

# ---- issue #377: hidden tabs (another process's CDP_HIDDEN_TABS=always tab, =1 before cdp-toolkit 3.12.0, is listed as type "other") and stale leases.
# HX hidden, expired lease of a live pid (the shared server); HL hidden, live lease; HN hidden, no origin record;
# VD visible, dead holder; VL visible, live lease of another lane; GX really closed
python3 -c 'import json,sys; json.dump([{"id":i,"type":"page" if i[0] in "TV" else "other","url":"about:blank"} for i in sys.argv[2:]], open(sys.argv[1],"w"))' "$T/srv/pages.json" TC TB TH VD VL HX HL HN
rm -f "$CDP_ARTIFACT_DIR"/lease-*.json "$CDP_ARTIFACT_DIR"/origin-*.json "$FLEET_STATE/browse/reap.jsonl"
for x in VD VL GX; do origin "$x" parked1; done
for x in HX HL; do origin "$x" parked1 'del(.group)'; done  # a hidden tab is not in the tab strip, so in no group
lease HX parked1 "$HOLD" 11 3600; lease HL parked1 "$HOLD" 12; lease VD parked1 999999 13; lease VL live1 "$HOLD" 14
lease GC parked1 "$HOLD" 15  # a live-looking lease on a tab that is not open any more
for x in HN TH; do printf '{"lane":"parked1","target":"%s","why":"parked"}\n' "$x"; done > "$FLEET_STATE/browse/reap.jsonl"
t "#377 control: /json/list has HX as type other" bash -c 'curl -s "$1/json/list" | jq -e "any(.[]; .id==\"HX\" and .type==\"other\")"' _ "$FLEET_CDP_URL"
o=$("$FLEET" browse leases 2>&1)
t "#377 leases: an expired lease is marked although its pid is alive" has "$o" "HX(stale: expired)"
t "#377 leases: a lease on a closed tab is marked" has "$o" "GC(stale: target-gone)"
t "#377 leases: a live lease on a hidden tab is not marked" bash -c 'printf "%s" "$1" | grep -q "HL" && ! printf "%s" "$1" | grep -qF "HL("' _ "$o"
o=$("$FLEET" browse leases --json 2>&1)
t "#377 leases --json: a stale map per lane, the cdp list unchanged" jq -e '.parked1.stale=={"HX":"expired","GC":"target-gone"} and (.parked1.cdp|sort)==["GC","HL","HX"] and .live1.stale=={}' <<< "$o"
o=$(FLEET_CDP_URL=http://127.0.0.1:1 "$FLEET" browse leases 2>&1)
t "#377 leases with the port down: expired still marked, nothing called target-gone" bash -c 'printf "%s" "$1" | grep -qF "HX(stale: expired)" && ! printf "%s" "$1" | grep -q target-gone' _ "$o"
o=$(FLEET_KIT_LIB=$ROOT/lib "$LC" tick 2>&1)
t "#377 tick: the lease count says how many are stale" has "$o" "parked1 3 (2 stale)"
: > "$CDP_STUB_LOG"
o=$("$FLEET" browse reap --dry-run 2>&1)
t "#377 reap --dry-run: the open hidden tab is not called closed" hasnt "$o" "gone HX"
t "#391 reap --dry-run: a hidden tab is in no group, so it is kept" has "$o" "kept HX (parked1): never in a tab group"
t "#377 reap --dry-run: would close the dead holder's tab" has "$o" "would close VD (parked1, group 'parked1')"
t "#377 reap --dry-run: a hidden tab with a live lease is kept, holder named" has "$o" "kept HL (parked1): live lease held by 'parked1'"
t "#377 reap --dry-run: a tab that is not listed at all is closed" has "$o" "gone GX (parked1): the tab is already closed"
t "#377 reap --dry-run closes nothing" bash -c '! grep -q "close_page --target" "$1"' _ "$CDP_STUB_LOG"
o=$("$FLEET" browse reap 2>&1)
t "#377 reap closes the dead holder's tab, no token (a stale one is refused)" bash -c 'printf "%s" "$1" | grep -qF "closed VD (parked1, group" && grep -qx "close_page --target VD --ifUntouched DOC-VD" "$2"' _ "$o" "$CDP_STUB_LOG"
t "#377 reap never asks to close a live lease's tab or an unknown-origin tab" bash -c '! grep -qE "close_page --target (HX|HL|VL|HN|TH|TB|TC)" "$1"' _ "$CDP_STUB_LOG"
t "#377 reap keeps the hidden tab with no origin record" has "$o" "kept HN (parked1): no agent origin record, never closed"
t "#377 reap keeps a tab a live lane has claimed since" has "$o" "kept VL (parked1): live lease held by 'live1'"
t "#377 after reap TC TB TH VL HX HL HN are open" jq -e 'map(.id)==["TC","TB","TH","VL","HX","HL","HN"]' "$T/srv/pages.json"
t "#377 reap: the live-lease tabs stay queued" bash -c 'test "$(jq -r .target "$1" | sort | tr "\n" " ")" = "HL VL "' _ "$FLEET_STATE/browse/reap.jsonl"
t "#377 reap: summary line" has "$o" "OK reap: closed 1, kept 3 (1 never in a tab group), 2 left to retry"
# a queued tab whose lane is back, or that a live lane claimed and then left idle past the ttl, is not up for reaping
pages TC TB TH VE VB; origin VE parked1; origin VB live1; lease VE live1 "$HOLD" 16 3600
rm -f "$CDP_ARTIFACT_DIR"/origin-chrome-{HX,HL,VD,VL,GX}.json; : > "$CDP_STUB_LOG"
printf '{"lane":"live1","target":"VB","why":"parked"}\n' > "$FLEET_STATE/browse/reap.jsonl"
o=$("$FLEET" browse reap 2>&1)
t "#377 reap keeps an expired lease's tab while its lane is live" has "$o" "kept VE (parked1): lane live1 is live"
t "#377 reap keeps a queued tab whose lane is live again" has "$o" "kept VB (live1): lane live1 is live"
t "#377 reap asked to close neither" test ! -s "$CDP_STUB_LOG"
pages TC TB TH VF; origin VF parked1; rm -f "$FLEET_STATE/browse/reap.jsonl"
o=$("$FLEET" browse reap 2>&1)
t "#377 reap: a close the browser refused (success false, exit 0) is a WARN and stays queued" bash -c 'printf "%s" "$1" | grep -q "WARN could not close VF" && jq -e "select(.target==\"VF\")" "$2"' _ "$o" "$FLEET_STATE/browse/reap.jsonl"
# #451: cdp-toolkit closes only a page where nothing can be lost, and a toolkit that can't check that never gets a close call
pages TC TB TH VK VN VD; origin VK parked1; origin VN parked1; origin VD parked1; rm -f "$FLEET_STATE/browse/reap.jsonl"
for x in VK VN VD; do printf '{"lane":"parked1","target":"%s"}\n' "$x"; done > "$FLEET_STATE/browse/reap.jsonl"
cp "$FLEET_STATE/browse/reap.jsonl" "$T/reap.before"; : > "$CDP_STUB_LOG"
o=$(STUB_TOOLKIT=old "$FLEET" browse reap 2>&1); rc=$?
t "#451 reap refuses an older cdp-toolkit and says why" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "refusing to reap: cdp-toolkit 3.13.0 can.t close a tab safely"' _ "$rc" "$o"
t "#451 the older toolkit was asked for its version, never for a close" bash -c 'grep -qx mcp "$1" && ! grep -q "close_page --target" "$1"' _ "$CDP_STUB_LOG"
t "#451 refused: every tab is open and the queue is unchanged" bash -c 'jq -e "map(.id)==[\"TC\",\"TB\",\"TH\",\"VK\",\"VN\",\"VD\"]" "$1" && cmp "$2" "$3"' _ "$T/srv/pages.json" "$FLEET_STATE/browse/reap.jsonl" "$T/reap.before"
cp "$T/srv/pages.json" "$T/pages.before"
t "#451 control: the older stub closes a tab even with a wrong document" bash -c 'STUB_TOOLKIT=old "$1" close_page --target VK --ifUntouched WRONG && jq -e "all(.id!=\"VK\")" "$2"' _ "$T/cdpcli" "$T/srv/pages.json"
cp "$T/pages.before" "$T/srv/pages.json"; : > "$CDP_STUB_LOG"
o=$("$FLEET" browse reap 2>&1)
t "#451 reap closes the untouched tab" has "$o" "closed VD (parked1"
t "#451 reap keeps a used tab, with cdp-toolkit's reason" has "$o" "kept VK (parked1): The page has been used."
t "#451 reap keeps a tab it can't inspect and never asks to close it" bash -c 'printf "%s" "$1" | grep -q "kept VN (parked1): its page could not be inspected" && ! grep -q "close_page --target VN" "$2"' _ "$o" "$CDP_STUB_LOG"
t "#451 both stay open and queued" bash -c 'jq -e "map(.id)==[\"TC\",\"TB\",\"TH\",\"VK\",\"VN\"]" "$1" && [ "$(jq -r .target "$2" | sort | tr "\n" " ")" = "VK VN " ]' _ "$T/srv/pages.json" "$FLEET_STATE/browse/reap.jsonl"
rm -f "$CDP_ARTIFACT_DIR"/lease-*.json "$CDP_ARTIFACT_DIR"/origin-*.json "$FLEET_STATE/browse/reap.jsonl"

# ---- issue #391: a killed server's background tabs. Reap closes a tab only when its record says a server opened it and it
# was not kept, it is still in the group it was put in, its opener is gone, no live lease holds it and nobody is looking at it.
DEADPID=$(bash -c 'echo $$')  # a process that has exited
o391() { origin "$1" "pid-$DEADPID" ".pid=$DEADPID | .group=\"agents\" | ${2:-.}"; }
o391 L1                                        # the leftover: the one tab to close
o391 L2 '.label="solo" | .group="solo"'        # a label that is no fleet lane, its server dead: a leftover too
o391 K1 '.kept=true | .keptWhy="shown" | .group="For you"'  # opened or shown for the human
o391 K2 '.kept=true | .keptWhy="released"'     # released open on purpose, still in the agents' group
o391 K3 '.openedBy="cli"'                      # a one-off CLI call: its pid is always dead
o391 K4; o391 K5                               # dragged out of the group; dragged into another one
o391 K6 'del(.openedBy,.kept,.group)'          # a record from before this release
o391 K7 'del(.kept)'; o391 K8 'del(.group)'; o391 K9 'del(.openedBy)'; o391 KA 'del(.pid)'  # one field missing
o391 KB ".pid=$HOLD | .label=\"pid-$HOLD\""    # its server is alive
o391 KC; lease KC other "$HOLD" 21             # a live lease since
o391 KD '.label="live1" | .group="live1"'      # its server died, its lane works on
o391 KE                                        # the human has it in front right now
o391 KF '.kept="no"'                           # a value that is not a boolean
t391() { python3 - "$T/srv/pages.json" <<'PY'
import json, sys
ids = "L1 L2 K1 K2 K3 K4 K5 K6 K7 K8 K9 KA KB KC KD KE KF HU".split()
extra = {"K4": {"group": ""}, "K5": {"group": "Reading"}, "KE": {"vis": "visible"}, "HU": {"group": "agents"}}
json.dump([dict({"id": i, "type": "page", "url": "about:blank"}, **extra.get(i, {})) for i in ids], open(sys.argv[1], "w"))
PY
}
t391; cp "$T/srv/pages.json" "$T/p391.json"; : > "$CDP_STUB_LOG"; rm -f "$FLEET_STATE/browse/reap.jsonl"
for m in fail odd; do
  o=$(STUB_GROUPS=$m "$FLEET" browse reap 2>&1); rc=$?
  t "#391 the groups can't be read ($m): exit non-zero, nothing closed" bash -c 'test "$1" != 0 && printf "%s" "$2" | grep -q "nothing closed, queue kept" && cmp "$3" "$4"' _ "$rc" "$o" "$T/srv/pages.json" "$T/p391.json"
done
o=$("$FLEET" browse reap --dry-run 2>&1)
t "#391 --dry-run names both leftovers and nothing else" test "$(printf '%s\n' "$o" | sed -n 's/^would close \([^ ]*\) .*/\1/p' | tr '\n' ' ')" = "L1 L2 "
t "#391 --dry-run closes nothing" cmp "$T/srv/pages.json" "$T/p391.json"
o=$("$FLEET" browse reap 2>&1)
t "#391 reap closes the dead server's leftovers" bash -c 'grep -qx "close_page --target L1 --ifUntouched DOC-L1" "$1" && grep -qx "close_page --target L2 --ifUntouched DOC-L2" "$1"' _ "$CDP_STUB_LOG"
t "#391 and only those: every control and the human's own tab HU are open" jq -e 'map(.id)|join(" ")=="K1 K2 K3 K4 K5 K6 K7 K8 K9 KA KB KC KD KE KF HU"' "$T/srv/pages.json"
t "#391 a tab kept for the human says so" has "$o" "kept K1 (pid-$DEADPID): kept on purpose (shown)"
t "#391 a CLI-opened tab says so" has "$o" "kept K3 (pid-$DEADPID): a server did not open it"
t "#391 a dragged-out tab says so" has "$o" "kept K4 (pid-$DEADPID): no longer in its group 'agents'"
t "#391 the tab in front says so" has "$o" "kept KE (pid-$DEADPID): someone may be looking at it"
t "#391 a live server's tab is not even listed" hasnt "$o" "KB"
t "#391 an old record says never grouped" has "$o" "kept K6 (pid-$DEADPID): never in a tab group"
t "#391 the last line counts the never-grouped tabs (K6 K8), not the kept, CLI or dragged-out ones" has "$o" "(2 never in a tab group)"
# the same rule for a queued tab: being queued for a gone lane proves nothing
t391; : > "$CDP_STUB_LOG"; for x in L1 K1 K2 K3 K4 K6 KB; do printf '{"lane":"parked1","target":"%s","why":"parked"}\n' "$x"; done > "$FLEET_STATE/browse/reap.jsonl"
o=$("$FLEET" browse reap 2>&1)
t "#391 queued: only the leftovers are closed" test "$(sed -n 's/^close_page --target \([^ ]*\) --ifUntouched .*/\1/p' "$CDP_STUB_LOG" | sort | tr '\n' ' ')" = "L1 L2 "
t "#391 queued: a live server's tab stays queued" bash -c 'jq -e "select(.target==\"KB\")" "$1" && printf "%s" "$2" | grep -q "kept KB (parked1): its opener is still running"' _ "$FLEET_STATE/browse/reap.jsonl" "$o"
# no candidate left: the groups are not read, since that call installs the helper extension when it is missing
pages HU K6; rm -f "$FLEET_STATE/browse/reap.jsonl"; : > "$CDP_STUB_LOG"; "$FLEET" browse reap >/dev/null 2>&1
t "#391 with no candidate reap never asks for the groups" test ! -s "$CDP_STUB_LOG"
rm -f "$CDP_ARTIFACT_DIR"/lease-*.json "$CDP_ARTIFACT_DIR"/origin-*.json "$FLEET_STATE/browse/reap.jsonl"

# ---- issue #379: reap lists and closes in one browser. A = the stub above, B = a second one; the worst case, tab EP is
# in both. A refusal exits non-zero, calls no tool and leaves the queue and both browsers as they were.
A=$FLEET_CDP_URL; PB=$(freeport); B=http://127.0.0.1:$PB; mkdir -p "$T/srvb"
export CDP_STUB_URL2=$B CDP_STUB_PAGES2=$T/srvb/pages.json
start_srv "$PB" "$T/srvb" || { echo "FAIL second stub CDP server did not start"; exit 1; }
rm -f "$CDP_ARTIFACT_DIR"/origin-chrome-*.json "$CDP_ARTIFACT_DIR"/lease-chrome-*.json
eps() { # A and B each get EP, plus EA in A and EB in B; all three queued for a gone lane
  pages EP EA; cp "$T/srv/pages.json" "$T/a.json"; sed 's/"EA"/"EB"/' "$T/a.json" > "$T/srvb/pages.json"; cp "$T/srvb/pages.json" "$T/b.json"
  local i; for i in EP EA EB; do origin $i parked1; printf '{"lane":"parked1","target":"%s","why":"parked"}\n' $i; done > "$FLEET_STATE/browse/reap.jsonl"
  cp "$FLEET_STATE/browse/reap.jsonl" "$T/q.jsonl"; : > "$CDP_STUB_LOG"
}
untouched() { cmp "$T/srv/pages.json" "$T/a.json" && cmp "$T/srvb/pages.json" "$T/b.json" && cmp "$FLEET_STATE/browse/reap.jsonl" "$T/q.jsonl" && test ! -s "$CDP_STUB_LOG"; }
ids() { jq -r 'map(.id)|join(",")' "$1"; }
refuses() { # label, VAR=... for env
  local l=$1 rc; shift; eps
  o=$(env -u CDP_BASE "$@" "$FLEET" browse reap 2>&1); rc=$?
  t "#379 $l: reap refuses, exit non-zero" bash -c 'test "$1" != 0 && printf "%s" "$2" | grep -q "nothing closed, queue kept"' _ "$rc" "$o"
  t "#379 $l: both browsers and the queue untouched" untouched
}
jq -n --arg b "$B" '{default:"other",endpoints:{other:{base:$b}}}' > "$T/ep-b.json"
printf '{"default":' > "$T/ep-bad.json"
refuses "FLEET_CDP_URL=A, CDP_BASE=B" FLEET_CDP_URL="$A" CDP_BASE="$B"
t "#379 the refusal names both endpoints" bash -c 'printf "%s" "$1" | grep -F "$2" | grep -qF "$3"' _ "$o" "$A" "$B"
refuses "endpoints file with default B" FLEET_CDP_URL="$A" CDP_ENDPOINTS_FILE="$T/ep-b.json"
refuses "endpoints file with default B, CDP_BASE=A" FLEET_CDP_URL="$A" CDP_BASE="$A" CDP_ENDPOINTS_FILE="$T/ep-b.json"
refuses "CDP_ENDPOINTS default=B" FLEET_CDP_URL="$A" CDP_ENDPOINTS="default=$B"
refuses "unreadable endpoints file" FLEET_CDP_URL="$A" CDP_ENDPOINTS_FILE="$T/ep-bad.json"
eps; o=$(CDP_BASE=$B "$FLEET" browse reap --dry-run 2>&1); rc=$?
t "#379 --dry-run refuses too" bash -c 'test "$1" != 0 && printf "%s" "$2" | grep -q "nothing closed"' _ "$rc" "$o"
eps; o=$(env -u FLEET_CDP_URL CDP_BASE="$B" "$FLEET" browse reap 2>&1)
t "#379 only CDP_BASE=B: lists and closes in B (EP, EB), A untouched" test "$(ids "$T/srvb/pages.json")/$(ids "$T/srv/pages.json")" = "/EP,EA"
eps; o=$(env -u CDP_BASE FLEET_CDP_URL="$B" "$FLEET" browse reap 2>&1)
t "#379 only FLEET_CDP_URL=B: the close goes to B, A untouched" test "$(ids "$T/srvb/pages.json")/$(ids "$T/srv/pages.json")" = "/EP,EA"
eps; o=$(env -u CDP_BASE -u FLEET_CDP_URL CDP_ENDPOINTS_FILE="$T/ep-b.json" "$FLEET" browse reap 2>&1)
t "#379 only an endpoints file with default B: lists and closes in B" test "$(ids "$T/srvb/pages.json")/$(ids "$T/srv/pages.json")" = "/EP,EA"
eps; o=$(FLEET_CDP_URL=$B/ CDP_BASE=$B "$FLEET" browse reap 2>&1)
t "#379 control: same browser, trailing slash: no refusal" has "$o" "OK reap: closed 2"
eps; o=$(CDP_BROWSER=firefox FLEET_CDP_URL=$B CDP_BASE=$B "$FLEET" browse reap 2>&1)
t "#379 CDP_BROWSER=firefox: the close still goes to the Chrome browser that was listed" has "$o" "OK reap: closed 2"
refuses "localhost and 127.0.0.1 are not assumed to be one browser" FLEET_CDP_URL="$A" CDP_BASE="http://localhost:$PORT"
o=$(env -u FLEET_CDP_URL CDP_BASE="$B" "$FLEET" browse port 2>&1)
t "#379 browse port uses CDP_BASE when FLEET_CDP_URL is unset" has "$o" "OK port up at $B"
rm -f "$CDP_ARTIFACT_DIR"/origin-chrome-E?.json "$FLEET_STATE/browse/reap.jsonl"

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
t "#111: fg asked every page, TN too" bash -c 'test "$(sort "$1" | tr "\n" " ")" = "TF TN TV TX "' _ "$T/srv/probe.log"
t "#111: fg restores the focused visible tab TF, not the newest tab TN" has "$o" "front tab TF restored"
t "#111: the last activate is TF" bash -c 'test "$(tail -n 1 "$1")" = TF' _ "$T/srv/activate.log"
python3 -c 'import json,sys; json.dump([{"id":"TN","type":"page","url":"about:blank"},{"id":"TV","type":"page","url":"about:blank","vis":"visible"},{"id":"TX","type":"page","url":"about:blank"}], open(sys.argv[1],"w"))' "$T/srv/pages.json"
o=$("$FLEET" browse fg -- true 2>&1)
t "#111: with no focused tab (browser not frontmost) the first visible tab TV comes back" has "$o" "front tab TV restored"
pages TN TX
o=$("$FLEET" browse fg -- true 2>&1)
t "#111: with no visible tab fg falls back to the first listed tab" has "$o" "front tab TN restored"

# issue #387: more than 20 agent background tabs are listed ahead of the front tab (cdp-toolkit 3.12.0 opens them as pages)
many() { # FRONT_FOCUS: 25 background tabs BG0..BG24, then FT (visible), then TX
  python3 -c 'import json,sys; json.dump([{"id":"BG%d"%i,"type":"page","url":"about:blank"} for i in range(25)]+[{"id":"FT","type":"page","url":"about:blank","vis":"visible","focus":sys.argv[2]=="1"},{"id":"TX","type":"page","url":"about:blank"}], open(sys.argv[1],"w"))' "$T/srv/pages.json" "$1"
}
many 1; : > "$T/srv/activate.log"
o=$("$FLEET" browse fg -- sh -c "curl -s $FLEET_CDP_URL/json/activate/TX >/dev/null" 2>&1)
t "#387: fg restores the focused front tab FT behind 25 background tabs" has "$o" "front tab FT restored"
t "#387: the last activate is FT" bash -c 'test "$(tail -n 1 "$1")" = FT' _ "$T/srv/activate.log"
many 0
o=$("$FLEET" browse fg -- true 2>&1)
t "#387: the same with the browser not frontmost (FT visible, not focused)" has "$o" "front tab FT restored"
many 0  # the job above moved FT to the front of the list
o=$(FLEET_BROWSE_FRONT_PROBE=20 "$FLEET" browse fg -- true 2>&1)
t "#387 control: FLEET_BROWSE_FRONT_PROBE=20 still limits the search and misses FT" has "$o" "front tab BG0 restored"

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
# issue #967: ROUTE hands browser work to a worker lane or the browser-job queue, since BROWSE is retired in 1.0
t "route.md hands browser work to a --tools base,browser lane or fleet browser-job request" grep -qE "tools base,browser.*fleet browser-job request" "$ROOT/roles/route.md"
t "route.md no longer hands browser tasks to BROWSE" bash -c '! grep -qiE "browser task.*BROWSE (with|via) \`peer_send\`" "$1/roles/route.md"' _ "$ROOT"
for d in watch learn; do
  t "$d.md hands browser tasks to BROWSE with peer_send" grep -qiE "browser task.*BROWSE (with|via) \`peer_send\`" "$ROOT/roles/$d.md"
done
# issue #920: DECIDE hands a browser task to the browser-job queue (BROWSE is retired), never to BROWSE
for f in decide.md decide.codex.toml; do
  t "$f hands browser tasks to fleet browser-job request" grep -qE "browser task.*\`fleet browser-job request" "$ROOT/roles/$f"
  t "$f no longer names BROWSE" sh -c "! grep -q 'BROWSE' '$ROOT/roles/$f'"
done
t "browse.md: do a desk's task and send the result back to that desk" grep -q "send the result back to the desk that asked" "$ROOT/roles/browse.md"
t "browse.md: lanes drive cdp-toolkit themselves, never through BROWSE" grep -q "Lanes drive cdp-toolkit themselves" "$ROOT/roles/browse.md"
MS=$T/mesh; mkdir -p "$MS"
printf '{"BROWSE":{"name":"BROWSE","role":"browse"}}\n' > "$MS/roster.json"  # without a row, 1.x sends this to ROUTE
FLEET_STATE=$MS python3 "$ROOT/lib/fleet_mesh.py" send ROUTE BROWSE "screenshot the PR page" >/dev/null 2>&1
t "handoff: ROUTE's task lands in BROWSE's inbox" bash -c 'jq -e "select(.from==\"ROUTE\" and .text==\"screenshot the PR page\")" "$1/inbox/BROWSE.jsonl"' _ "$MS"
FLEET_STATE=$MS python3 "$ROOT/lib/fleet_mesh.py" send BROWSE DECIDE "done: /tmp/shot.png" >/dev/null 2>&1
t "handoff: BROWSE's result lands in DECIDE's inbox" bash -c 'jq -e "select(.from==\"BROWSE\" and (.text|startswith(\"done:\")))" "$1/inbox/DECIDE.jsonl"' _ "$MS"

# ---- #392: sorting the human's tabs is on demand only
t "#392 no tick, park, stop, sweep or reap in this file moved a tab (reap only reads the groups)" bash -c '[ -s "$1" ] && ! grep -qE "group_tabs" "$1"' _ "$CDP_STUB_LOG.all"
t "#392 no other kit code runs fleet browse topics" bash -c '! grep -rnE "browse[\", ]+topics|cmd_topics" "$1/bin" "$1/lib" --include="*" --exclude=fleet_browse.py --exclude-dir=__pycache__' _ "$ROOT"

echo
[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
