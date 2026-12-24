#!/usr/bin/env python3
"""Fleet UI end to end (docs/ui/lanes.md, wave 2, ui-e2e; refs #124), on the fixture harness (test/ui_harness.py):
a temp FLEET_STATE, the stub tmux, never the live fleet.

Always on (stdlib only):
  - /api/v1/health lists every feature.
  - Every GET endpoint's live output matches its contract example (test/fixtures/ui/api/*.json, ui_shape.NULLABLE).
  - The built ui/dist loads from /app/ with every asset 200 (skipped while ui/dist is not built: `fleet ui build`,
    or `cd ui && bun run build`).
  - Answering a call, typing into a lane and tell ROUTE all work over HTTP through the stub tmux.

Browser tier (local only, skipped unless FLEET_UI_E2E_BROWSER names a Chromium-family binary, so CI skips it):
  a headless test instance with its own --user-data-dir and a free debugging port, stopped on exit. It loads /app/,
  screenshots CMD, MTR, LRN and one lane tab, checks that DECIDE's chat keeps at least half its pane under several
  open call cards (pixel heights printed), then answers a call, types into a lane and tells ROUTE through the page. On
  the first screen it clicks a recommendation whose call has changed: refused on screen, nothing typed. It also opens
  a long call and a draft there by hover and by click, in a large and a small window: the message box is never covered.
  Never point it at the browser you browse with.

    FLEET_UI_E2E_BROWSER=/path/to/chromium FLEET_UI_E2E_SHOTS=/tmp/fleet-ui-shots \\
      python3 -m unittest test.test_ui_e2e -v

Run: python3 -m unittest test.test_ui_e2e -v"""
import atexit
import base64
import glob
import html.parser
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import LIB, UiCase, example  # noqa: E402
from ui_shape import NULLABLE, assert_shape  # noqa: E402

if LIB not in sys.path:
    sys.path.insert(0, LIB)
import fleet_ui  # noqa: E402

# Read at import: UiCase.setUp clears os.environ and drops every FLEET_* name.
BROWSER = os.environ.get("FLEET_UI_E2E_BROWSER", "")
SHOTS = os.environ.get("FLEET_UI_E2E_SHOTS", "")
FEATURES = ["lanes", "transcript", "screen", "input", "keys", "calls", "answer", "auth", "tell", "auto",
            "answer-version", "answers", "input-images", "decide-chat", "burn", "outbox", "decisions-recent", "relay-messages", "desks",
            "outbox-text", "outbox-snooze"]


def dist_built():
    """ui/dist holds a real Vite build (a module script under /app/assets/), not test_ui_app's fake one."""
    idx = os.path.join(fleet_ui.UI_DIST, "index.html")
    if not os.path.exists(idx):
        return False
    with open(idx, encoding="utf-8") as f:
        return 'type="module"' in f.read()


class _Assets(html.parser.HTMLParser):
    def __init__(self):
        html.parser.HTMLParser.__init__(self)
        self.urls = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        url = a.get("src") if tag == "script" else a.get("href") if tag == "link" else None
        if url:
            self.urls.append(url)


class Base(UiCase):
    def inbox(self, name):
        path = os.path.join(self.state, "inbox", name + ".jsonl")
        with open(path, encoding="utf-8") as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def frozen(self):
        """The files the UI must never write (Q339): the decisions store, its log and the auth log."""
        out = {}
        for rel in ("decisions.jsonl", "decisions-log.jsonl", os.path.join("auth", "auth-log.jsonl")):
            p = os.path.join(self.state, rel)
            if os.path.exists(p):
                with open(p, "rb") as f:
                    out[rel] = f.read()
        return out


SITECUSTOMIZE = """import sys
sys.path.insert(0, %(lib)r)
import %(mod)s as _m
def _stub(*a, **k):
    raise NotImplementedError
setattr(_m, %(fn)r, _stub)
_m.STUBS = tuple(getattr(_m, "STUBS", ())) + (%(fn)r,)
"""


def stub_in_hub(case, mod, fn):
    """Make the hub process see mod.fn as a scaffold stub (named in STUBS, raising NotImplementedError), through a
    sitecustomize on PYTHONPATH in the hub's env only. The repo's modules are untouched."""
    d = os.path.join(case.tmp, "stub-site")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "sitecustomize.py"), "w", encoding="utf-8") as f:
        f.write(SITECUSTOMIZE % {"lib": LIB, "mod": mod, "fn": fn})
    case.env["PYTHONPATH"] = d


class TestContract(Base):
    def test_health_lists_all_nine_features(self):
        with self.hub() as h:
            code, body, _ = h.get("/api/v1/health")
        self.assertEqual(code, 200)
        self.assertEqual(sorted(body["features"]), sorted(FEATURES))
        self.assertEqual(sorted(example("health")["features"]), sorted(FEATURES))
        assert_shape(self, body, example("health"), NULLABLE["health"])

    def test_every_get_matches_its_contract_example(self):
        gets = {"health": "/api/v1/health", "lanes": "/api/v1/lanes", "calls": "/api/v1/calls",
                "auth": "/api/v1/auth", "transcript": "/api/v1/lanes/demo-api/transcript",
                "screen": "/api/v1/lanes/ROUTE/screen"}
        with self.hub() as h:
            for name, path in sorted(gets.items()):
                with self.subTest(endpoint=name):
                    code, body, headers = h.get(path)
                    self.assertEqual(code, 200, "%s %s" % (path, body))
                    assert_shape(self, body, example(name), NULLABLE[name])
                    if "rev" in body:  # every GET with a rev sends it as the ETag and honours If-None-Match
                        self.assertEqual(headers.get("ETag"), '"%s"' % body["rev"])
                        code, _, _ = h.get(path, headers={"If-None-Match": headers["ETag"]})
                        self.assertEqual(code, 304, path)

    def test_a_stubbed_endpoint_is_left_out_of_health_and_answers_501(self):
        stub_in_hub(self, "fleet_ui_input", "type_input")
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/health")
            self.assertNotIn("input", body["features"])
            self.assertIn("tell", body["features"])  # control: the rest of the module still counts
            code, body, _ = h.post("/api/v1/lanes/demo-api/input", {"text": "x", "submit": True})
        self.assertEqual((code, body["error"]), (501, "not_implemented"))

    def test_lanes_and_calls_carry_the_fixture(self):
        with self.hub() as h:
            _, lanes, _ = h.get("/api/v1/lanes")
            _, calls, _ = h.get("/api/v1/calls")
        self.assertEqual(lanes["desks"]["decide"], "DECIDE")
        names = [l["name"] for l in lanes["lanes"]]
        self.assertNotIn("demo-parked", names)
        self.assertEqual([c["id"] for c in calls["calls"]], ["Q901", "Q902"])


@unittest.skipUnless(dist_built(), "ui/dist is not built (cd ui && bun install && bun run build)")
class TestAppLoads(Base):
    def test_built_index_and_every_asset_are_200(self):
        with self.hub() as h:
            code, page, hdr = h.get("/app/?t=" + h.token, token=False)
            self.assertEqual(code, 200)
            self.assertIn(('<meta name="fleet-token" content="%s">' % h.token).encode(), page)
            p = _Assets()
            p.feed(page.decode("utf-8"))
            self.assertTrue([u for u in p.urls if u.endswith(".js")], p.urls)
            self.assertTrue([u for u in p.urls if u.endswith(".css")], p.urls)
            for url in p.urls:
                with self.subTest(asset=url):
                    self.assertTrue(url.startswith("/app/assets/"), url)
                    code, body, hdr = h.get(url, token=False)
                    self.assertEqual(code, 200, url)
                    self.assertTrue(len(body) > 0, url)
            names = sorted(os.listdir(os.path.join(fleet_ui.UI_DIST, "assets")))
            for n in names:  # every built file, not only the ones the index names
                code, _, _ = h.get("/app/assets/" + n, token=False)
                self.assertEqual(code, 200, n)


class TestWritesThroughTheStub(Base):
    def test_answer_a_call_types_into_decide(self):
        before = self.frozen()
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/calls/Q901/answer", {"letter": "a"})
            self.assertEqual(code, 200, body)
            self.assertEqual(body["typed"], "901a")
            code, body, _ = h.post("/api/v1/calls/Q902/answer", {"text": "mint, a bit darker"})
            self.assertEqual(code, 200, body)
            self.assertEqual(body["typed"], "Q902: mint, a bit darker")
        lines = self.panes()["%3"]["lines"]
        self.assertIn("> 901a", lines)
        self.assertIn("> Q902: mint, a bit darker", lines)
        self.assertEqual(self.frozen(), before)  # DECIDE records answers; the UI never writes the log

    def test_type_into_a_lane(self):
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/lanes/demo-api/input", {"text": "run the tests", "submit": True})
            self.assertEqual((code, body), (200, {"ok": True, "detail": "typed"}))
            code, body, _ = h.post("/api/v1/lanes/demo-docs/input", {"text": "x", "submit": True})
            self.assertEqual((code, body["error"]), (409, "busy"))  # the human's half-typed text is never typed over
        self.assertIn("> run the tests", self.panes()["%7"]["lines"])
        self.assertEqual(self.panes()["%8"]["lines"][-1], " ❯ half typed by the human")

    def test_tell_route(self):
        before = len(self.inbox("ROUTE"))
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/tell", {"lane": "demo-api", "text": "the api lane looks stuck"})
        self.assertEqual(code, 200, body)
        after = self.inbox("ROUTE")
        self.assertEqual(len(after), before + 1)
        self.assertEqual((after[-1]["from"], after[-1]["text"]), ("human", "[ui, about demo-api] the api lane looks stuck"))

    def test_the_api_has_no_launch_park_or_stop(self):
        """Q341: the UI never launches, parks or stops a lane; those paths do not exist."""
        with self.hub() as h:
            for verb in ("launch", "park", "stop", "reopen"):
                code, _, _ = h.post("/api/v1/lanes/demo-api/" + verb, {})
                self.assertEqual(code, 404, verb)


# ---- browser tier ---------------------------------------------------------------------------------------------------

class Cdp(object):
    """A minimal CDP client over a stdlib websocket (client frames masked, server frames unmasked, no fragmentation)."""

    def __init__(self, ws_url):
        import urllib.parse
        u = urllib.parse.urlsplit(ws_url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n"
                           % (u.path, u.hostname, u.port, key)).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk:
                raise RuntimeError("websocket handshake closed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise RuntimeError("websocket handshake: %r" % head[:80])
        self.n = 0
        self.events = []

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise RuntimeError("websocket closed")
            buf += chunk
        return buf

    def _send(self, text):
        data = text.encode("utf-8")
        hdr = bytearray([0x81])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(bytes(hdr) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _read(self):
        b0, b1 = self._recv(2)
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._recv(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._recv(8))[0]
        payload = self._recv(n)
        return b0 & 0x0F, payload

    def call(self, method, params=None):
        self.n += 1
        mid = self.n
        self._send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            op, payload = self._read()
            if op != 1:
                continue
            msg = json.loads(payload.decode("utf-8"))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError("%s: %s" % (method, msg["error"]))
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def eval(self, expr):
        r = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r:
            raise RuntimeError("eval %r: %s" % (expr[:60], r["exceptionDetails"]))
        return r["result"].get("value")

    def wait(self, expr, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            if self.eval(expr):
                return True
            time.sleep(0.1)
        raise AssertionError("timed out waiting for: %s" % expr)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class Browser(object):
    """A headless test instance: its own temp profile, a free debugging port, killed on exit (and at interpreter exit,
    in case a test dies mid-way)."""

    def __init__(self, binary, width=1440, height=900):
        self.profile = tempfile.mkdtemp(prefix="fleet-ui-e2e-profile-")
        self.proc = subprocess.Popen(
            [binary, "--headless=new", "--remote-debugging-port=0", "--user-data-dir=" + self.profile,
             "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--disable-sync",
             "--disable-background-networking", "--use-mock-keychain", "--password-store=basic",
             "--window-size=%d,%d" % (width, height), "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        atexit.register(self.stop)
        portfile = os.path.join(self.profile, "DevToolsActivePort")
        end = time.time() + 20
        while time.time() < end and not os.path.exists(portfile):
            if self.proc.poll() is not None:
                raise RuntimeError("test browser exited %s" % self.proc.returncode)
            time.sleep(0.1)
        time.sleep(0.2)
        with open(portfile) as f:
            self.port = int(f.readline().strip())
        self.cdp = self.attach()
        self.cdp.call("Runtime.enable")
        self.cdp.call("Log.enable")
        self.cdp.call("Emulation.setDeviceMetricsOverride",
                      {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})

    def attach(self):
        """A client on the start page, once it has loaded: until then its title is empty. A client that attaches to it
        earlier, while a browser with its own window UI (Vivaldi) sets it up, never gets a reply, from later tabs
        either."""
        end = time.time() + 60
        while time.time() < end:
            with urllib.request.urlopen("http://127.0.0.1:%d/json/list" % self.port, timeout=10) as r:
                pages = [p for p in json.loads(r.read().decode()) if p.get("type") == "page" and p.get("title")]
            if pages:
                cdp = Cdp(pages[0]["webSocketDebuggerUrl"])
                cdp.call("Page.enable")
                return cdp
            time.sleep(0.1)
        raise RuntimeError("the test browser's start page did not load within 60 s")

    def goto(self, url):
        page = json.dumps(url.split("?")[0])
        end = time.time() + 15
        while time.time() < end:  # a browser that is still starting can drop a navigation and stay on about:blank
            self.cdp.call("Page.navigate", {"url": url})
            try:
                return self.cdp.wait("document.readyState === 'complete' && location.href.startsWith(%s)" % page, 3)
            except AssertionError:
                pass
        raise AssertionError("the page never opened: " + url.split("?")[0])

    def shot(self, path):
        data = self.cdp.call("Page.captureScreenshot", {"format": "png"})["data"]
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))
        return path

    def click(self, selector):
        ok = self.cdp.eval("(() => { const e = document.querySelector(%s); if (!e) return false; e.click(); "
                           "return true; })()" % json.dumps(selector))
        if not ok:
            raise AssertionError("no element: " + selector)

    def mouse(self, selector):
        """A real mouse click on the middle of the element, which must be what is on top there."""
        # a scroll by script looks to the page like a list that moved by itself: see rest()
        if self.cdp.eval("(() => { const e = document.querySelector(%s); if (!e) return false; const y = e.getBoundingClientRect().y; "
                         "e.scrollIntoView({block: 'nearest'}); return e.getBoundingClientRect().y !== y; })()" % json.dumps(selector)):
            self.rest()
        at = self.cdp.eval("(() => { const e = document.querySelector(%s); if (!e) return null; const r = e.getBoundingClientRect(); "
                           "const x = r.x + r.width / 2, y = r.y + r.height / 2; "
                           "return e.contains(document.elementFromPoint(x, y)) ? [x, y] : null; })()" % json.dumps(selector))
        if not at:
            raise AssertionError("no element, or it is covered: " + selector)
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.cdp.call("Input.dispatchMouseEvent", {"type": t, "x": at[0], "y": at[1], "clickCount": 1,
                                                       "button": "none" if t == "mouseMoved" else "left"})

    def rest(self):
        """The page takes no click on an answer that moved or came up in the last 0.6 s (stillClicks.ts, OpenCall.tsx).
        That time is the rule itself, so there is nothing to poll for."""
        time.sleep(0.9)

    def posts(self, path):
        """The bodies the page has sent to `path` (Network.enable first)."""
        self.cdp.eval("0")  # reads the events that are waiting
        reqs = [e["params"]["request"] for e in self.cdp.events if e.get("method") == "Network.requestWillBeSent"]
        return [json.loads(q["postData"]) for q in reqs if q["method"] == "POST" and q["url"].endswith(path)]

    def type_into(self, selector, text, enter=False):
        self.mouse(selector)  # focus() from a script is not enough in Vivaldi: the keys stay with its own window
        self.cdp.call("Input.insertText", {"text": text})
        if enter:
            for t in ("keyDown", "keyUp"):
                self.cdp.call("Input.dispatchKeyEvent", {"type": t, "key": "Enter", "code": "Enter",
                                                         "windowsVirtualKeyCode": 13, "text": "\r" if t == "keyDown" else ""})

    def errors(self):
        """Console errors, uncaught exceptions and CSP violations seen so far."""
        out = []
        for e in self.cdp.events:
            m, p = e.get("method"), e.get("params", {})
            if m == "Runtime.exceptionThrown":
                out.append("exception: %s" % p.get("exceptionDetails", {}).get("text"))
            elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
                out.append("console: %s" % [a.get("value") for a in p.get("args", [])])
            elif m == "Log.entryAdded" and p.get("entry", {}).get("level") == "error" \
                    and not (p["entry"].get("url") or "").endswith("/favicon.ico"):  # the browser's own request
                out.append("log: %s" % p["entry"].get("text"))
        return out

    def stop(self):
        try:
            self.cdp.close()
        except AttributeError:
            pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(5)
        shutil.rmtree(self.profile, ignore_errors=True)


MEASURE_DECIDE = """(() => {
    const pane = document.querySelector('.pane-decide');
    const above = pane.querySelector('.pane-above');
    const body = pane.querySelector('.pane-body');
    const h = (e) => e.getBoundingClientRect().height;
    return {pane: h(pane), cards: h(above), body: h(body), cardsScroll: above.scrollHeight,
            cardsClient: above.clientHeight, cardCount: pane.querySelectorAll('.call-card').length};
})()"""
# Holds the page's reads of calls and chat, so it keeps showing a call that changed. Only reads: an answer still goes out.
HOLD_READS = """(() => {
    const real = window.fetch;
    let go = Promise.resolve(), open = () => {};
    const held = window.heldReads = {running: 0, hold() { go = new Promise((r) => { open = r; }); }, release() { open(); }};
    window.fetch = async (url, init) => {
        if ((init?.method ?? 'GET') !== 'GET' || !/\\/(calls|decide\\/chat)(\\?|$)/.test(String(url))) return real(url, init);
        await go;
        held.running++;
        try { return await real(url, init); } finally { held.running--; }
    };
})()"""
# A paste of a made-up picture: drawn on a canvas, handed to the box as the browser hands over a copied picture.
PASTE_PICTURE = """((selector, name, back, front) => new Promise((done) => {
    const c = Object.assign(document.createElement('canvas'), {width: 320, height: 200}), g = c.getContext('2d');
    g.fillStyle = back; g.fillRect(0, 0, 320, 200);
    g.fillStyle = front; g.beginPath(); g.arc(160, 100, 70, 0, 7); g.fill();
    c.toBlob((b) => {
        const d = new DataTransfer();
        d.items.add(new File([b], name, {type: 'image/png'}));
        done(document.querySelector(selector).dispatchEvent(
            new ClipboardEvent('paste', {clipboardData: d, bubbles: true, cancelable: true})));
    });
}))(%s)"""
EXTRA_CALLS = 5  # open calls added to the temp decisions store, so the cards overflow their box


@unittest.skipUnless(BROWSER and os.path.exists(BROWSER), "set FLEET_UI_E2E_BROWSER to a Chromium-family binary "
                                                           "(local only; never the browser you browse with)")
@unittest.skipUnless(dist_built(), "ui/dist is not built (cd ui && bun install && bun run build)")
class TestBrowser(Base):
    def setUp(self):
        Base.setUp(self)
        self.shots = SHOTS or os.path.join(self.tmp, "shots")
        os.makedirs(self.shots, exist_ok=True)
        rows = []
        for i in range(EXTRA_CALLS):
            n = 910 + i
            rows.append({"id": "Q%d" % n, "from": "demo-api", "origin": "lane", "at": "2026-11-30T19:2%d:00Z" % i,
                         "status": "open", "answer": None, "answeredAt": None, "options": [],
                         "question": "Extra call %d for the layout check: which retry budget? (a, rec) three tries "
                                     "(b) five tries (c) no retry" % (i + 1)})
        with open(os.path.join(self.state, "decisions.jsonl"), "a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        self.browser = Browser(BROWSER)
        self.addCleanup(self.browser.stop)

    def leave_home(self):
        """From the first screen (#989), which has no tab bar, to CMD, the way a person goes: the Desks button."""
        self.browser.cdp.wait("!!document.querySelector('.home .home-desks[title*=AUTH]')")
        self.browser.click(".home .home-desks[title*=AUTH]")
        self.browser.cdp.wait("document.querySelectorAll('[role=tab]').length >= 6")

    def open_desks(self, h):
        self.browser.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
        self.leave_home()

    def pick(self, tab):
        self.browser.click('[role=tab][data-tab="%s"]' % tab)
        self.browser.cdp.wait('document.querySelector(\'[role=tab][data-tab="%s"]\').getAttribute("aria-selected")'
                              ' === "true"' % tab)
        time.sleep(1.2)  # one poll round, so the panes have their transcript and screen

    def test_tabs_layout_and_writes_through_the_page(self):
        b = self.browser
        before = self.frozen()
        route_before = len(self.inbox("ROUTE"))
        with self.hub() as h:
            self.open_desks(h)
            b.cdp.wait("document.querySelectorAll('.call-card').length === %d" % (2 + EXTRA_CALLS))
            tabs = b.cdp.eval("[...document.querySelectorAll('[role=tab]')].map(t => t.dataset.tab)")
            self.assertEqual(tabs[:4], ["home", "cmd", "mtr", "lrn"])
            self.assertIn("lane:demo-api", tabs)
            self.assertNotIn("lane:demo-parked", tabs)

            # screenshots of each fixed tab plus one lane tab
            shots = {}
            for tab, name in (("cmd", "cmd"), ("mtr", "mtr"), ("lrn", "lrn"), ("lane:demo-api", "lane-demo-api")):
                self.pick(tab)
                shots[name] = b.shot(os.path.join(self.shots, "fleet-ui-%s.png" % name))
            for name, path in sorted(shots.items()):
                self.assertGreater(os.path.getsize(path), 5000, name)
                print("SHOT %s %s" % (name, path))

            # CMD: DECIDE's chat keeps at least half the pane under the call cards, at two window heights
            self.pick("cmd")
            for width, height in ((1440, 900), (1280, 720)):
                b.cdp.call("Emulation.setDeviceMetricsOverride",
                           {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
                time.sleep(0.3)
                m = b.cdp.eval(MEASURE_DECIDE)
                print("DECIDE pane px at %dx%d: pane=%.0f cards=%.0f (scroll %d > client %d) chat=%.0f, %d call cards"
                      % (width, height, m["pane"], m["cards"], m["cardsScroll"], m["cardsClient"], m["body"],
                         m["cardCount"]))
                self.assertEqual(m["cardCount"], 2 + EXTRA_CALLS)
                self.assertGreater(m["cardsScroll"], m["cardsClient"], "the cards must overflow their box")
                self.assertGreaterEqual(m["body"], m["pane"] / 2.0, m)
                path = b.shot(os.path.join(self.shots, "fleet-ui-cmd-%d-calls-%dx%d.png" % (2 + EXTRA_CALLS, width,
                                                                                             height)))
                print("SHOT cmd-%d-calls-%dx%d %s" % (2 + EXTRA_CALLS, width, height, path))
            b.cdp.call("Emulation.setDeviceMetricsOverride",
                       {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})

            # writes through the page: a call card button, the lane composer, the tell-ROUTE box
            b.click('[aria-label="call Q901"] .call-option-rec')
            b.cdp.wait("document.querySelectorAll('.call-card').length > 0")
            self.wait_for(lambda: "> 901a" in self.panes()["%3"]["lines"], "901a typed into DECIDE's pane")

            self.pick("lane:demo-api")
            b.type_into('textarea[aria-label="message to demo-api"]', "please run the tests", enter=True)
            self.wait_for(lambda: "> please run the tests" in self.panes()["%7"]["lines"], "text typed into demo-api")

            b.type_into('input[aria-label="tell ROUTE"]', "demo-api needs a look")
            b.click("form.tell-route button[type=submit]")
            self.wait_for(lambda: len(self.inbox("ROUTE")) == route_before + 1, "one line in ROUTE's inbox")
            self.assertEqual(self.inbox("ROUTE")[-1]["text"], "[ui, about demo-api] demo-api needs a look")
            b.cdp.wait("document.querySelector('input[aria-label=\"tell ROUTE\"]').value === ''")  # cleared on success
            b.shot(os.path.join(self.shots, "fleet-ui-lane-demo-api-after-writes.png"))
            errs = b.errors()
        self.assertEqual(errs, [], "console errors or CSP violations in the page")
        self.assertEqual(self.frozen(), before)

    def edit_call(self, cid, **change):
        """Change an open call in the temp store, as its asker does with decision_revise."""
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        for row in rows:
            if row["id"] == cid:
                row.update(change)
        with open(path + ".new", "w", encoding="utf-8") as f:
            f.writelines(json.dumps(row) + "\n" for row in rows)
        os.replace(path + ".new", path)

    def version(self, h, cid):
        return [c["version"] for c in h.get("/api/v1/calls")[1]["calls"] if c["id"] == cid][0]

    def test_a_recommendation_click_sends_its_version_and_a_stale_one_is_refused_on_screen(self):
        """The first screen (#989): a rec is clicked after its call changed but before the page heard of it."""
        b = self.browser
        # opened 25 minutes ago: a call past its TTL has no one-click rec
        self.edit_call("Q901", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1500)))
        # the call's card is in DECIDE's chat only once that chat has something in it
        os.makedirs(os.path.join(self.projects, "-demo"), exist_ok=True)
        sid = "00000003-0000-4000-8000-000000000003"
        with open(os.path.join(self.projects, "-demo", sid + ".jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-11-30T18:40:00Z", "sessionId": sid,
                                "isSidechain": False, "message": {"role": "user", "content": "calls?"}}) + "\n")
        left, chat = '[data-waiting="Q901"] .wait-rec-live', '[aria-label="Call Q901"] .dc-rec'
        typed = lambda: [ln for ln in self.panes()["%3"]["lines"] if "901a" in ln]  # noqa: E731
        with self.hub() as h:
            b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
            b.cdp.call("Network.enable")
            for sel in (left, chat):
                b.cdp.wait("!!document.querySelector(%s)" % json.dumps(sel))
            b.shot(os.path.join(self.shots, "fleet-ui-home.png"))
            old = self.version(h, "Q901")
            b.cdp.eval(HOLD_READS)
            b.cdp.eval("window.heldReads.hold()")
            b.cdp.wait("window.heldReads.running === 0")
            self.edit_call("Q901", question="Ship the docs page and the old one? (a, rec) yes, both (b) wait")
            new = self.version(h, "Q901")
            self.assertNotEqual(new, old)

            b.rest()
            b.mouse(left)
            b.cdp.wait("!!document.querySelector('.home-left .left-note-error')")
            # the refusal shows on the chat's card too, which moves it
            b.cdp.wait("!!document.querySelector('[aria-label=\"Call Q901\"] .dc-warn[role=status]')")
            # off the row, or its quick look covers the chat
            b.cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 700, "y": 20, "button": "none"})
            b.cdp.wait("!document.querySelector('.item-full')")
            b.rest()
            sent = lambda: [i for p in b.posts("/api/v1/answers") for i in p["items"]]  # noqa: E731
            b.mouse(chat)
            self.wait_for(lambda: len(sent()) == 2, "the chat card's answer sent too", 10)
            b.cdp.wait("!!document.querySelector('[aria-label=\"Call Q901\"] .dc-warn[role=status]')")
            b.shot(os.path.join(self.shots, "fleet-ui-home-stale-answer-refused.png"))
            item = {"id": "Q901", "letter": "a", "sawStale": False}
            self.assertEqual(sent(), [dict(item, version=old)] * 2)
            self.assertEqual(typed(), [])

            # the control: once the page has the changed call, the same click goes through with its new version
            b.cdp.eval("window.heldReads.release()")
            b.cdp.wait("/yes, both/.test(document.querySelector(%s)?.textContent || '')" % json.dumps(left))
            b.cdp.eval("window.shownAt = performance.now()")
            b.cdp.wait("performance.now() - window.shownAt > 700")  # a click right after the rows moved sends nothing
            undo = ".bottombar .btn"
            b.mouse(left)
            b.cdp.wait("!!document.querySelector('%s') && !document.querySelector('[data-waiting=Q901]')" % undo)
            b.shot(os.path.join(self.shots, "fleet-ui-home-answer-waits.png"))
            self.assertEqual(typed(), [])  # it waits in the hub (#1078)
            b.mouse(undo)
            b.cdp.wait("/^Undone, nothing was sent/.test(document.querySelector('.bottom-text').textContent) && "
                       "!!document.querySelector(%s)" % json.dumps(left))
            b.cdp.eval("window.shownAt = performance.now()")
            b.cdp.wait("performance.now() - window.shownAt > 700")
            b.mouse(left)
            self.wait_for(typed, "901a typed into DECIDE's pane", 30)
            b.cdp.wait("/DECIDE has it/.test(document.querySelector('.right-answered').textContent)")
            self.assertEqual(sent()[2:], [dict(item, version=new)] * 2)
            self.assertEqual(len(typed()), 1)  # the one that was undone never went out

    def test_a_tap_on_a_phone_opens_the_call_and_a_narrow_window_on_a_computer_keeps_the_one_click(self):
        """#1078: a finger can't rest on a pick to see its downside, so the tap shows the call, and the answer is given there."""
        b = self.browser
        self.edit_call("Q901", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1500)))
        pick, option = '[data-waiting="Q901"] .wait-rec', ".item .oc-option"
        there = lambda sel: "!!document.querySelector(%s)" % json.dumps(sel)  # noqa: E731
        sent = lambda: [(i["id"], i["letter"]) for p in b.posts("/api/v1/answers") for i in p["items"]]  # noqa: E731

        def phone(on):
            b.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": on})
            b.cdp.call("Emulation.setTouchEmulationEnabled", {"enabled": on, "maxTouchPoints": 5 if on else 1})

        def tap(sel):
            b.cdp.eval("document.querySelector(%s).scrollIntoView({block: 'nearest'})" % json.dumps(sel))
            b.rest()
            x, y = b.cdp.eval("(() => { const r = document.querySelector(%s).getBoundingClientRect(); "
                              "return [r.x + r.width / 2, r.y + r.height / 2]; })()" % json.dumps(sel))
            b.cdp.call("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
            b.cdp.call("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

        with self.hub() as h:
            phone(True)
            b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
            b.cdp.call("Network.enable")
            b.cdp.wait(there(pick))
            self.assertTrue(b.cdp.eval("matchMedia('(hover: none)').matches"))
            self.assertFalse(b.cdp.eval(there(pick + "-live")))
            tap(pick)
            b.cdp.wait(there(option))
            b.shot(os.path.join(self.shots, "fleet-ui-phone-tap-opens-the-call.png"))
            self.assertEqual(sent(), [])
            tap(option)
            self.wait_for(lambda: sent() == [("Q901", "a")], "the option tapped on the open call is sent", 10)
            b.cdp.wait(there(".bottombar .btn"))  # Undo
            tap(".bottombar .btn")
            b.cdp.wait("/^Undone, nothing was sent/.test(document.querySelector('.bottom-text').textContent)")

            phone(False)
            b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
            b.cdp.wait(there(pick + "-live"))
            self.assertFalse(b.cdp.eval("matchMedia('(hover: none)').matches"))
            b.rest()
            b.mouse(pick)
            self.wait_for(lambda: len(sent()) == 2, "a mouse click on the pick answers at once", 10)
            self.assertFalse(b.cdp.eval(there(option)))
            self.assertEqual(b.errors(), [])

    def test_a_call_or_draft_over_the_chat_never_covers_the_message_box(self):
        """The first screen (#989): hover shows the whole thing over the chat, a click keeps it, the box stays usable."""
        b = self.browser
        self.edit_call("Q901", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1500)),
                       question="Made-up background line about the docs page. " * 120 + "Ship the docs page now? "
                                "(a, rec) yes, ship it " + "with the new index and the old links kept " * 4 + "(b) wait")
        body = os.path.join(self.tmp, "draft.md")
        with open(body, "w") as f:
            f.write("made-up words for the garden plan " * 8 + "\n")
        subprocess.run([os.path.join(os.path.dirname(LIB), "bin", "fleet"), "outbox", "add", "draft-demo", "--app", "teams",
                        "--thread", "t-demo", "--chat", "Robin", "--topic", "Garden plan", "--text-file", body, "--from",
                        "demo-api"], env=self.env, check=True, stdout=subprocess.DEVNULL, timeout=60)
        box = ".home textarea"
        state = """(() => {
            const box = document.querySelector('.home textarea'), r = box.getBoundingClientRect();
            const on = (x, y) => document.elementFromPoint(x, y) === box;
            const item = document.querySelector('.item'), i = item && item.getBoundingClientRect();
            const full = item && item.querySelector('.item-full');
            return {name: item && item.querySelector('.oc-id, h2').textContent, kept: item && item.dataset.kept === 'true',
                    text: box.value, inside: r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth,
                    top: on(r.x + r.width / 2, r.y + 3) && on(r.x + r.width / 2, r.bottom - 3) && on(r.x + 3, r.y + r.height / 2),
                    above: !item || i.bottom <= r.top + 1, fullPx: full && full.clientHeight,
                    scrolls: full && full.scrollHeight > full.clientHeight,
                    page: document.documentElement.scrollHeight <= innerHeight};
        })()"""

        def hover(selector):
            at = b.cdp.eval("(() => { const e = document.querySelector(%s); e.scrollIntoView({block: 'nearest'}); "
                            "const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2]; })()"
                            % json.dumps(selector))
            for dx in (0, 2):
                b.cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": at[0] + dx, "y": at[1]})

        def check(name, kept, text, where):
            m = b.cdp.eval(state)
            self.assertEqual((m["name"], bool(m["kept"]), m["text"]), (name, kept, text), where)
            for k in ("inside", "top", "above", "page"):
                self.assertTrue(m[k], "%s: %s %s" % (where, k, m))
            return m

        call, draft = '[data-item="call:Q901"] [data-open]', '[data-item="draft:draft-demo"] [data-open]'
        with self.hub() as h:
            b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
            b.cdp.call("Network.enable")
            for sel in (call, draft, box):
                b.cdp.wait("!!document.querySelector(%s)" % json.dumps(sel))
            text = ""
            for width, height in ((1440, 900), (1000, 560), (760, 480)):
                size = "%dx%d" % (width, height)
                b.cdp.call("Emulation.setDeviceMetricsOverride",
                           {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
                time.sleep(0.4)
                lines = b.cdp.eval("[...document.querySelectorAll('[data-item] .two-lines')].map(e => "
                                   "e.getBoundingClientRect().height / parseFloat(getComputedStyle(e).lineHeight))")
                self.assertTrue(b.cdp.eval("getComputedStyle(document.documentElement).getPropertyValue('--bg')"),
                                "the theme is off at " + size)
                self.assertGreaterEqual(len(lines), 3 + EXTRA_CALLS)
                self.assertLessEqual(max(lines), 2.05, size)
                for sel, kind in ((call, "call"), (draft, "draft")):
                    if not b.cdp.eval("(() => { const e = document.querySelector(%s); return !!e && e.offsetParent !== null; "
                                      "})()" % json.dumps(sel)):
                        self.fail("no %s row at %s" % (kind, size))
                    hover(sel)
                    b.cdp.wait("!!document.querySelector('.item')")
                    name = b.cdp.eval("document.querySelector('.item .oc-id, .item h2').textContent")
                    m = check(name, False, text, "hover %s %s" % (kind, size))
                    if kind == "call":
                        self.assertEqual(name, "Q901")
                        self.assertTrue(m["scrolls"], m)
                        self.assertGreater(m["fullPx"], 40, "some of the full text shows at " + size)
                    b.shot(os.path.join(self.shots, "fleet-ui-home-%s-hover-%s.png" % (kind, size)))
                    b.mouse(box)  # off the row: the chat is back and the box has the keys
                    b.cdp.wait("!document.querySelector('.item')")
                    b.mouse(sel)
                    b.cdp.wait("document.querySelector('.item')?.dataset.kept === 'true'")
                    b.type_into(box, "x")
                    text += "x"
                    check(name, True, text, "kept %s %s" % (kind, size))
                    b.shot(os.path.join(self.shots, "fleet-ui-home-%s-kept-%s.png" % (kind, size)))
                    if kind == "call":  # every option can be reached with the mouse
                        b.cdp.eval("document.querySelector('.oc-option:last-child').scrollIntoView({block: 'nearest'})")
                        self.assertTrue(b.cdp.eval(
                            "(() => { const e = document.querySelector('.oc-option:last-child'), r = "
                            "e.getBoundingClientRect(); return e.contains(document.elementFromPoint(r.x + r.width / 2, "
                            "r.y + r.height / 2)); })()"), size)
                    b.mouse(".item :is(.item-top, .oc-top) button")
                    b.cdp.wait("!document.querySelector('.item')")
                    check(None, False, text, "closed %s %s" % (kind, size))
                # from one kept open straight to the other, and back, with words in the box
                names = []
                for sel in (call, draft, call):
                    b.mouse(sel)
                    b.cdp.wait("document.querySelector('.item')?.dataset.kept === 'true' && "
                               "!!document.querySelector('%s[aria-current]')" % sel.replace("'", "\\'"))
                    names.append(b.cdp.eval("document.querySelector('.item .oc-id, .item h2').textContent"))
                    check(names[-1], True, text, "switched to %s %s" % (sel, size))
                self.assertEqual((names[0], names[2]), ("Q901", "Q901"), size)
                self.assertNotEqual(names[1], "Q901", size)
                b.mouse(".item :is(.item-top, .oc-top) button")
                b.cdp.wait("!document.querySelector('.item')")
            # the app's smallest window has one column: resting on a row changes nothing, a click opens it
            b.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 640, "height": 480, "deviceScaleFactor": 1, "mobile": False})
            b.cdp.wait("getComputedStyle(document.querySelector('.home-centre')).display === 'none'")
            hover(call)
            time.sleep(0.5)
            self.assertFalse(b.cdp.eval("!!document.querySelector('.item')"))
            b.mouse(call)
            b.cdp.wait("document.querySelector('.item')?.dataset.kept === 'true'")
            check("Q901", True, text, "kept in one column")
            b.shot(os.path.join(self.shots, "fleet-ui-home-call-kept-640x480.png"))
            b.mouse(".oc-top button")
            b.cdp.wait("!document.querySelector('.item') && document.querySelector('.wait-row').offsetParent !== null")
            self.assertEqual(b.posts("/api/v1/answers"), [])
            self.assertEqual(b.posts("/input"), [])
            b.mouse(call)
            b.cdp.wait("document.querySelector('.item')?.dataset.kept === 'true'")
            b.rest()
            b.mouse(".oc-option-rec")
            self.wait_for(lambda: any("901a" in ln for ln in self.panes()["%3"]["lines"]), "901a typed into DECIDE's pane", 30)
            self.assertEqual(len(b.posts("/api/v1/answers")), 1)
            self.assertEqual(b.cdp.eval("document.querySelector('.home textarea').value"), text)
            self.assertEqual(b.errors(), [])

    def test_three_columns_then_two_then_one_with_long_names_cut_where_it_does_not_hurt(self):
        """#1005, #1078: under 1180 px the right column goes below the list, under 760 px all is one column. A lane name is
        cut in the middle, a draft's words go before its recipient does, the card's command is there on hover only, and the
        top chat line fades."""
        b = self.browser
        long = "demo-seed-catalogue-cleanup-for-the-spring-q1291"
        path = os.path.join(self.state, "roster.json")
        with open(path, encoding="utf-8") as f:
            roster = json.load(f)
        roster[long] = dict(roster.pop("demo-gone"), name=long)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(roster, f)
        self.edit_call("Q901", at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1500)))
        os.makedirs(os.path.join(self.projects, "-demo"), exist_ok=True)
        sid = "00000003-0000-4000-8000-000000000003"
        with open(os.path.join(self.projects, "-demo", sid + ".jsonl"), "w", encoding="utf-8") as f:
            for i in range(40):
                f.write(json.dumps({"type": "user", "uuid": "u%d" % i, "timestamp": "2026-11-30T18:%02d:00Z" % i,
                                    "sessionId": sid, "isSidechain": False,
                                    "message": {"role": "user", "content": "made-up line %d" % i}}) + "\n")
        body = os.path.join(self.tmp, "draft.md")
        with open(body, "w") as f:
            f.write("made-up words for the garden plan " * 8 + "\n")
        subprocess.run([os.path.join(os.path.dirname(LIB), "bin", "fleet"), "outbox", "add", "draft-long", "--app", "teams",
                        "--thread", "t-demo", "--chat", "Robin and the allotment group", "--topic",
                        "Who waters the tomatoes and the beans while the greenhouse is closed", "--text-file", body,
                        "--from", "demo-api"], env=self.env, check=True, stdout=subprocess.DEVNULL, timeout=60)
        measure = """(() => {
            const at = (s) => document.querySelector(s).getBoundingClientRect();
            const [l, c, r] = ['.home-left', '.home-centre', '.home-right'].map(at);
            const draft = document.querySelector('[data-item="draft:draft-long"] .two-lines'), text = draft.textContent;
            const walk = document.createTreeWalker(draft, NodeFilter.SHOW_TEXT);
            let who = null;
            for (let n; (n = walk.nextNode());) if (n.data.includes('Robin and the allotment group')) who = n;
            const range = document.createRange();
            if (who) range.selectNodeContents(who);
            const name = document.querySelector('[data-lane="%s"] .sess-name'), [head, tail] = [...name.children].map(
                (e) => e.getBoundingClientRect());
            const under = l.right <= c.left + 1 && r.right <= c.left + 1 && l.bottom <= r.top + 1;
            const columns = !c.width ? 1 : c.right <= r.left + 1 ? 3 : under ? 2 : 0;
            return {columns, middle: c.width, wide: innerWidth,
                    overflow: document.documentElement.scrollWidth - innerWidth,
                    sides: ['.home-left', '.home-right'].map((s) => { const e = document.querySelector(s); return e.scrollWidth - e.clientWidth; }),
                    who: !!who && range.getBoundingClientRect().bottom <= draft.getBoundingClientRect().bottom + 1, text,
                    cut: name.children[0].scrollWidth > name.children[0].clientWidth, end: name.children[1].textContent,
                    gap: tail.left - head.right, tailIn: tail.right <= name.parentElement.getBoundingClientRect().right + 1,
                    faded: getComputedStyle(document.querySelector('[data-testid=decide-scroll]')).maskImage !== 'none'};
        })()""" % long
        shown = "getComputedStyle(document.querySelector('[aria-label=\"Call Q901\"] .dc-cmd')).opacity"
        with self.hub() as h:
            b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
            for sel in ('[data-item="draft:draft-long"]', '[data-lane="%s"]' % long, '[aria-label="Call Q901"]'):
                b.cdp.wait("!!document.querySelector(%s)" % json.dumps(sel))
            for width, height, columns in ((1600, 900, 3), (1400, 900, 3), (1180, 800, 3), (1179, 800, 2), (1000, 560, 2),
                                           (760, 800, 2), (759, 800, 1), (390, 844, 1)):
                b.cdp.call("Emulation.setDeviceMetricsOverride",
                           {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
                b.cdp.wait("innerWidth === %d" % width)
                time.sleep(0.4)  # the rows measure themselves again
                b.shot(os.path.join(self.shots, "fleet-ui-home-%dx%d.png" % (width, height)))
                m = b.cdp.eval(measure)
                where = "%dx%d: %s" % (width, height, m)
                self.assertEqual(m["columns"], columns, where)
                if columns > 1:
                    self.assertGreaterEqual(m["middle"], 0.4 * width, where)
                self.assertEqual((m["overflow"], m["sides"]), (0, [0, 0]), where)
                self.assertTrue(m["who"], where)
                self.assertTrue(m["tailIn"] and (m["faded"] or columns == 1), where)  # one column: the chat is away
                self.assertEqual(m["end"], "-q1291", where)
                if columns > 1:
                    self.assertTrue(m["cut"], where)
                self.assertLess(m["gap"], 2, where)
            b.cdp.call("Emulation.setDeviceMetricsOverride", {"width": 1400, "height": 900, "deviceScaleFactor": 1, "mobile": False})
            b.cdp.wait("innerWidth === 1400")
            b.mouse(".home textarea")
            b.cdp.wait(shown + " === '0'")
            at = b.cdp.eval("(() => { const e = document.querySelector('[aria-label=\"Call Q901\"] .dc-head'); "
                            "e.scrollIntoView({block: 'center'}); const r = e.getBoundingClientRect(); "
                            "return [r.x + 20, r.y + r.height / 2]; })()")
            b.cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": at[0], "y": at[1]})
            b.cdp.wait(shown + " === '1'")
            self.assertEqual(b.errors(), [])

    def test_every_call_desk_and_lane_can_be_reached_with_many_open_calls(self):
        """#1078: the list of calls scrolls by itself, and the right column holds the answered and snoozed calls first, then
        the desks and lanes. In a usual window and in the app's smallest one nothing is dropped and nothing needs a sideways
        scroll."""
        path = os.path.join(self.state, "roster.json")
        with open(path, encoding="utf-8") as f:
            roster = json.load(f)
        for name in ("WATCH", "LEARN", "BROWSE", "LISTEN"):  # a 1.x fleet has none of them
            roster.pop(name, None)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(roster, f)
        with open(os.path.join(os.path.dirname(LIB), "ui", "src-tauri", "tauri.conf.json"), encoding="utf-8") as f:
            win = json.load(f)["app"]["windows"][0]
        measure = """(() => {
            const all = (s) => [...document.querySelectorAll(s)];
            const reach = (e) => { e.scrollIntoView({block: 'center'}); const r = e.getBoundingClientRect(), x = r.x + Math.min(20, r.width / 2);
                return r.height > 0 && e.contains(document.elementFromPoint(x, r.y + 3)) && e.contains(document.elementFromPoint(x, r.bottom - 3)); };
            const top = (l) => document.querySelector('.home [aria-label="' + l + '"]').getBoundingClientRect().top;
            const first = document.querySelector('.wait-row .wait-q').getBoundingClientRect();
            return {first: first.top >= 0 && first.bottom <= innerHeight, order: ['Answered', 'Desks', 'Lanes'].map(top),
                    calls: all('.wait-row').map((e) => [e.dataset.waiting, reach(e.querySelector('.wait-q'))]),
                    desks: all('.home-right [data-desk]').map((e) => [e.dataset.desk, e.dataset.state, reach(e)]),
                    lanes: all('.home-right [data-lane]').map((e) => [e.dataset.lane, reach(e)]),
                    cut: all('.desk-full .sess-text').filter((e) => e.scrollWidth > e.clientWidth + 1).length,
                    overflow: document.documentElement.scrollWidth - innerWidth};
        })()"""
        b = self.browser
        with self.hub() as h:
            for width, height in ((1440, 900), (win["minWidth"], win["minHeight"])):
                b.cdp.call("Emulation.setDeviceMetricsOverride",
                           {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
                b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
                b.cdp.wait("!!document.querySelector('.home-right [data-desk]') && !!document.querySelector('[data-lane]') && "
                           "!!document.querySelector('.wait-row')", 30)
                b.shot(os.path.join(self.shots, "fleet-ui-home-left-%dx%d.png" % (width, height)))
                m = b.cdp.eval(measure)
                where = "%dx%d: %s" % (width, height, m)
                self.assertTrue(m["first"], where)
                self.assertEqual(m["order"], sorted(m["order"]), where)
                self.assertEqual(len(m["calls"]), 2 + EXTRA_CALLS, where)
                self.assertTrue(m["desks"] and m["lanes"], where)
                self.assertTrue(all(row[-1] for row in m["calls"] + m["desks"] + m["lanes"]), where)
                self.assertFalse({"WATCH", "LEARN", "BROWSE", "LISTEN"} & {row[0] for row in m["desks"]}, where)
                self.assertEqual((m["cut"], m["overflow"]), (0, 0), where)
            self.assertEqual(b.errors(), [])

    def test_with_no_open_calls_it_says_so_and_a_new_call_shows_by_itself(self):
        """#1005, #1078: one line in place of the list, the answered calls beside it; a call that comes in is on screen at
        once."""
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip()]
        call = next(r for r in rows if r.get("status") == "open")
        with open(path, "w", encoding="utf-8") as f:
            for r in rows:
                if r.get("status") == "open":
                    r = dict(r, status="answered", answer="a", answeredAt="2026-11-30T20:40:00Z")
                f.write(json.dumps(r) + "\n")
        b = self.browser
        with self.hub() as h:
            b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
            b.cdp.wait("/Nothing is waiting on you/.test(document.querySelector('.left-decisions')?.textContent || '') && "
                       "!document.querySelector('.wait-row') && !!document.querySelector('.right-answered .done-row')", 30)
            b.shot(os.path.join(self.shots, "fleet-ui-no-open-calls.png"))
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(dict(call, id="Q990", at="2026-11-30T20:41:00Z")) + "\n")
            b.cdp.wait("!!document.querySelector('[data-waiting=Q990] .wait-q')", 30)
            self.assertTrue(b.cdp.eval("(() => { const e = document.querySelector('.wait-row .wait-q'), r = "
                                       "e.getBoundingClientRect(); return e.contains(document.elementFromPoint(r.x + 20, r.y + 3)); })()"))
            self.assertEqual(b.errors(), [])

    def test_a_failed_send_keeps_the_text_and_says_so(self):
        """Issue #998. demo-docs' own input box already holds a person's text, so the hub refuses."""
        b, text = self.browser, "a longer note for the docs lane"
        docs = 'textarea[aria-label="message to demo-docs"]'
        with self.hub() as h:
            self.open_desks(h)
            self.pick("lane:demo-docs")
            b.cdp.wait("!!document.querySelector(%s)" % json.dumps(docs))
            before = self.panes()["%8"]["lines"]
            b.type_into(docs, text, enter=True)
            b.cdp.wait("document.body.innerText.includes('Not sent.')")
            self.assertIn("Your text is still here.", b.cdp.eval("document.body.innerText"))
            self.assertEqual(b.cdp.eval("document.querySelector(%s).value" % json.dumps(docs)), text)
            self.assertEqual(self.panes()["%8"]["lines"], before)
            b.shot(os.path.join(self.shots, "fleet-ui-failed-send.png"))

    def test_a_pasted_picture_shows_and_is_sent_from_both_boxes(self):
        """Issue #1018. Both panes are the stub's Claude Code box, which turns a pasted picture path into [Image #N]."""
        b, d = self.browser, self.panes()
        for pane in ("%3", "%7"):
            d[pane] = {"lines": ["idle", "", "\u2500" * 100, "\u276f\u00a0", "\u2500" * 100], "cols": 100, "rows": 40,
                       "cursor": [2, 3], "box": {"items": [], "at": 0, "sent": [], "pastes": 0}}
        with open(self.panes_file, "w", encoding="utf-8") as f:
            json.dump(d, f)
        strip = "document.querySelectorAll('.picture img').length === %d"

        def paste(box, *picture):
            b.cdp.call("Runtime.evaluate", {"expression": PASTE_PICTURE % json.dumps([box, *picture])[1:-1],
                                            "awaitPromise": True})
        with self.hub() as h:
            for where, pane, box in (("decide", "%3", '.dc-box textarea'),
                                     ("lane", "%7", 'textarea[aria-label="message to demo-api"]')):
                if where == "lane":
                    self.open_desks(h)
                    self.pick("lane:demo-api")
                else:
                    b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
                b.cdp.wait("!!document.querySelector(%s)" % json.dumps(box))
                end = time.time() + 15
                while not b.cdp.eval(strip % 1) and time.time() < end:  # the box takes none before /health has answered
                    paste(box, "one.png", "navy", "gold")
                    time.sleep(0.3)
                paste(box, "two.png", "seagreen", "tomato")
                b.cdp.wait(strip % 2)
                b.type_into(box, "which of these two?")
                drawn = b.cdp.eval("[...document.querySelectorAll('.picture img')].every(i => i.naturalWidth === 320 "
                                   "&& i.getBoundingClientRect().height > 40)")
                self.assertTrue(drawn)
                b.shot(os.path.join(self.shots, "paste-%s.png" % where))
                b.mouse('button[aria-label="Remove picture 1"]')
                b.cdp.wait(strip % 1)
                self.assertTrue(b.cdp.eval("document.activeElement === document.querySelector(%s)" % json.dumps(box)))
                b.shot(os.path.join(self.shots, "paste-%s-one-removed.png" % where))
                b.type_into(box, "", enter=True)
                b.cdp.wait(strip % 0)
                b.cdp.wait("document.querySelector(%s).value === ''" % json.dumps(box))
                self.assertEqual(self.panes()[pane]["box"]["sent"], ["[Image #1] which of these two?"])
            self.assertEqual(b.errors(), [])

    def test_a_lane_with_long_names_beside_it_and_goal_text_in_its_chat(self):
        """#1005: tab names stay inside their tabs at every width, and text the CLI wrote by itself folds to one line, so
        the chat opens on what a person last wrote."""
        b = self.browser
        names = ["demo-seed-catalogue-cleanup-for-the-spring-q%d" % n for n in range(1291, 1299)]
        path = os.path.join(self.state, "roster.json")
        with open(path, encoding="utf-8") as f:
            roster = json.load(f)
        gone = roster.pop("demo-gone")
        roster.update({n: dict(gone, name=n) for n in names})
        with open(path, "w", encoding="utf-8") as f:
            json.dump(roster, f)
        goal = "Goal set: water the beans every morning.\n" + "Made-up goal line about the garden.\n" * 60
        sid = roster["demo-api"]["session_id"]
        [chat] = glob.glob(os.path.join(self.projects, "*", sid + ".jsonl"))
        with open(chat, "a", encoding="utf-8") as f:
            for uuid, text, more in (
                    ("g-1", "Did <local-command-stdout> show up for you too?", {"origin": {"kind": "human"}}),
                    ("g-2", "<command-name>/goal</command-name>\n<command-args>%s</command-args>" % goal, {}),
                    ("g-3", "<local-command-stdout>%s</local-command-stdout>" % goal, {}),
                    ("g-4", "A made-up stop hook is now active.\n" + goal, {"isMeta": True})):
                f.write(json.dumps(dict({"type": "user", "uuid": uuid, "timestamp": "2026-11-30T20:30:00Z",
                                         "sessionId": sid, "isSidechain": False,
                                         "message": {"role": "user", "content": text}}, **more)) + "\n")
        tabs = """(() => {
            const bar = document.querySelector('[role=tablist]'), room = bar.getBoundingClientRect();
            const all = [...bar.querySelectorAll('[role=tab]')].map((t) => ({t, r: t.getBoundingClientRect()}));
            const open = bar.querySelector('[aria-selected=true]').getBoundingClientRect();
            return {out: all.filter(({t, r}) => [...t.querySelectorAll('span')].some((s) => {
                        const q = s.getBoundingClientRect(); return q.right > r.right + 1 || q.left < r.left - 1; })
                        || t.scrollWidth > t.clientWidth + 1).map(({t}) => t.dataset.tab),
                    over: all.filter(({r}, i) => i && r.left < all[i - 1].r.right - 1).length,
                    narrow: all.filter(({t, r}) => t.classList.contains('tab-long') && r.width < 219).length,
                    ends: [...bar.querySelectorAll('.sess-mid > :last-child')].map((s) => s.textContent),
                    seen: open.left >= room.left - 1 && open.right <= room.right + 1,
                    page: document.documentElement.scrollWidth - innerWidth};
        })()"""
        with self.hub() as h:
            self.open_desks(h)
            for width in (1600, 1400, 1176, 1000, 900):
                b.cdp.call("Emulation.setDeviceMetricsOverride",
                           {"width": width, "height": 800, "deviceScaleFactor": 1, "mobile": False})
                b.cdp.wait("innerWidth === %d" % width)
                for name in (names[-1], "demo-api"):
                    self.pick("lane:" + name)
                    time.sleep(0.3)  # the names measure themselves again
                    m = b.cdp.eval(tabs)
                    where = "%d, %s: %s" % (width, name, m)
                    self.assertEqual((m["out"], m["over"], m["narrow"], m["page"]), ([], 0, 0, 0), where)
                    self.assertEqual(m["ends"], ["-q%d" % n for n in range(1291, 1299)], where)
                    self.assertTrue(m["seen"], where)
                b.cdp.wait("!!document.querySelector('[data-id=\"g-4\"]')")
                b.shot(os.path.join(self.shots, "fleet-ui-lane-%d.png" % width))
                self.assertTrue(b.cdp.eval("""(() => {
                    const box = document.querySelector('[data-testid=chat-scroll]').getBoundingClientRect();
                    return ['g-1', 'g-2', 'g-3', 'g-4'].every((id) => {
                        const r = document.querySelector(`[data-id="${id}"]`).getBoundingClientRect();
                        return r.height > 0 && r.top >= box.top - 1 && r.bottom <= box.bottom + 1; }); })()"""), width)
            text = "document.querySelector('[data-testid=chat-scroll]').innerText"
            self.assertEqual(b.cdp.eval(text + ".match(/<[^>]*>/g)"), ["<local-command-stdout>"])
            self.assertEqual(b.cdp.eval("[...document.querySelectorAll('.msg-user')].filter("
                                        "(e) => e.innerText.includes('Goal set')).length"), 0)
            self.assertNotIn("goal line", b.cdp.eval(text))
            b.mouse('[data-id="g-3"] button')
            b.cdp.wait(text + ".includes('goal line')")
            self.assertEqual(b.errors(), [])

    def test_half_typed_text_stays_with_its_lane_and_its_call(self):
        """Issue #992, with a real mouse and real keys."""
        b = self.browser
        api, codex = ('textarea[aria-label="message to %s"]' % n for n in ("demo-api", "demo-codex"))
        answer, send = ('[aria-label="call Q901"] .call-freeform ' + s for s in ("input", "button[type=submit]"))
        tell = 'input[aria-label="tell ROUTE"]'

        def value(selector):
            return b.cdp.eval("document.querySelector(%s).value" % json.dumps(selector))

        def go(tab, shows):
            b.mouse('[role=tab][data-tab="%s"]' % tab)
            b.cdp.wait("!!document.querySelector(%s)" % json.dumps(shows))

        def edit(name, fn):
            path = os.path.join(self.state, name)
            with open(path, encoding="utf-8") as f:
                new = fn(f.read())
            with open(path + ".new", "w", encoding="utf-8") as f:
                f.write(new)
            os.replace(path + ".new", path)

        with self.hub() as h:
            self.open_desks(h)
            b.cdp.wait("!!document.querySelector(%s)" % json.dumps(answer))
            b.type_into(answer, "ship, but")
            go("lane:demo-api", api)
            b.type_into(api, "for demo-api")
            b.type_into(tell, "about demo-api")
            go("lane:demo-codex", codex)
            self.assertEqual((value(codex), value(tell)), ("", ""))
            before = self.panes()
            b.type_into(codex, "", enter=True)
            b.type_into(codex, "for demo-codex")
            b.shot(os.path.join(self.shots, "fleet-ui-half-typed-next-lane.png"))
            go("cmd", answer)
            self.assertEqual(value(answer), "ship, but")
            go("lane:demo-api", api)
            self.assertEqual((value(api), value(tell)), ("for demo-api", "about demo-api"))
            go("lane:demo-codex", codex)
            self.assertEqual(value(codex), "for demo-codex")
            self.assertEqual(self.panes(), before)  # nothing was typed into any lane

            # another lane under the same name: the old text is not its
            edit("roster.json", lambda s: s.replace("00000007-0000-4001", "00000097-0000-4001"))
            go("lane:demo-api", api)
            b.cdp.wait("document.querySelector(%s).value === ''" % json.dumps(api))

            # a call revised meanwhile: its old answer waits for the human
            def revised(s):
                row = [r for r in map(json.loads, s.splitlines()) if r["id"] == "Q901"][-1]
                return s + json.dumps(dict(row, question="Ship the docs page to every customer now?")) + "\n"
            edit("decisions.jsonl", revised)
            go("cmd", answer)
            b.cdp.wait("!!document.querySelector('[aria-label=\"call Q901\"] [role=alert]')")
            b.shot(os.path.join(self.shots, "fleet-ui-half-typed-call-changed.png"))
            b.type_into(answer, "", enter=True)
            b.mouse(send)
            self.assertEqual((value(answer), b.cdp.eval("document.querySelector(%s).disabled" % json.dumps(send))),
                             ("ship, but", True))
            self.assertEqual(self.panes(), before)
            b.mouse('[aria-label="call Q901"] [role=alert] button')
            b.cdp.wait("!document.querySelector(%s).disabled" % json.dumps(send))
            b.mouse(send)
            self.wait_for(lambda: "> Q901: ship, but" in self.panes()["%3"]["lines"], "the answer typed into DECIDE's pane")
            self.assertEqual(b.cdp.eval("[localStorage.length, sessionStorage.length]"), [0, 0])

    def test_sign_in_banner_covers_every_tab(self):
        b = self.browser
        self.env["FLEET_UI_BANNER_SEC"] = str(10 ** 9)  # the fixture's number-shown row is old; keep it showing
        with self.hub() as h:
            b.goto("http://%s:%d/app/?t=%s" % (h.host, h.port, h.token))
            for tab in ("home", "cmd", "lane:demo-api"):
                if tab == "home":  # the first screen has no tab bar
                    b.cdp.wait("!!document.querySelector('.home')")
                else:
                    if tab == "cmd":
                        self.leave_home()
                    self.pick(tab)
                b.cdp.wait("(document.querySelector('.auth-banner-match') || {}).textContent === '54'")
            path = b.shot(os.path.join(self.shots, "fleet-ui-auth-banner.png"))
            print("SHOT auth-banner %s" % path)

    def test_a_control_the_hub_lacks_is_hidden(self):
        """The api-v1 handshake: with input stubbed, /health leaves it out and the lane tab renders no composer,
        while tell ROUTE (still listed) stays. Control: the same tab on a full hub has the composer."""
        b = self.browser
        seen = {}
        for stubbed in (False, True):
            if stubbed:
                stub_in_hub(self, "fleet_ui_input", "type_input")
            with self.hub() as h:
                self.open_desks(h)
                self.pick("lane:demo-api")
                time.sleep(1.0)  # the /health poll runs at start; give it a round
                b.cdp.wait("!!document.querySelector('form.tell-route')")
                seen[stubbed] = b.cdp.eval("document.querySelectorAll('.composer').length")
                if stubbed:
                    path = b.shot(os.path.join(self.shots, "fleet-ui-lane-demo-api-input-stubbed.png"))
                    print("SHOT lane-demo-api-input-stubbed %s" % path)
        self.assertEqual(seen, {False: 1, True: 0})

    def wait_for(self, pred, what, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return
            time.sleep(0.1)
        self.fail("timed out: " + what)


if __name__ == "__main__":
    unittest.main()
