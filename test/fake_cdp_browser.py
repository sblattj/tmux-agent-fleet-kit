#!/usr/bin/env python3
"""fake_cdp_browser: a stand-in headless browser for test_show_html.sh (issue #912). No network, no real browser.

It does just enough of what Chromium does for `fleet show PAGE.html`: reads --user-data-dir and --remote-debugging-port
from argv, listens on 127.0.0.1 (port 0 = any free one), writes DevToolsActivePort into the profile dir, answers
/json/version and /json/list, and speaks CDP over one websocket per page. It logs its argv (FAKE_BROWSER_LOG/argv.PID),
its pid (FAKE_BROWSER_LOG/pids) and every CDP call as a JSON line (FAKE_BROWSER_LOG/cdp.jsonl).
Env: FAKE_PAGE_W, FAKE_PAGE_H (the page's CSS content size, default 1200 x 900), FAKE_HANG=1 (never fire
Page.loadEventFired, so a test can TERM the helper mid-capture), FAKE_CHILD=1 (fork a helper child like Chromium's
renderers, which must die with the browser).
"""
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

from loopback_httpd import ThreadingServer  # this file's dir is on sys.path; no reverse DNS lookup at bind (#367)

LOG = os.environ.get("FAKE_BROWSER_LOG", "/tmp")
# a valid 1x1 PNG; chafa in the test is a stub, so the bytes only have to look like a PNG
PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082")).decode()


def log(rec):
    with open(os.path.join(LOG, "cdp.jsonl"), "a") as f:
        f.write(json.dumps(rec) + "\n")


def arg(name, default=None):
    for a in sys.argv[1:]:
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default


profile = arg("--user-data-dir")
port = int(arg("--remote-debugging-port", "0"))
with open(os.path.join(LOG, "argv.%d" % os.getpid()), "w") as f:
    f.write("\n".join(sys.argv[1:]) + "\n")
with open(os.path.join(LOG, "pids"), "a") as f:
    f.write("%d\n" % os.getpid())
if os.environ.get("FAKE_CHILD") == "1":
    kid = os.fork()
    if kid == 0:
        with open(os.path.join(LOG, "pids"), "a") as f:
            f.write("%d\n" % os.getpid())
        while True:
            time.sleep(1)

W = int(os.environ.get("FAKE_PAGE_W", "1200"))
H = int(os.environ.get("FAKE_PAGE_H", "900"))
HANG = os.environ.get("FAKE_HANG") == "1"
PAGE_ID = "FAKEPAGE0001"


def recv_exact(s, n):
    b = b""
    while len(b) < n:
        c = s.recv(n - len(b))
        if not c:
            raise OSError("closed")
        b += c
    return b


def send_frame(s, text):
    data = text.encode()
    n = len(data)
    if n < 126:
        hdr = bytes([0x81, n])
    elif n < 65536:
        hdr = bytes([0x81, 126]) + struct.pack(">H", n)
    else:
        hdr = bytes([0x81, 127]) + struct.pack(">Q", n)
    s.sendall(hdr + data)


def read_frame(s):
    b0, b1 = recv_exact(s, 2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", recv_exact(s, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", recv_exact(s, 8))[0]
    m = recv_exact(s, 4) if b1 & 0x80 else b"\0\0\0\0"
    p = recv_exact(s, n)
    return b0 & 0x0F, bytes(c ^ m[i % 4] for i, c in enumerate(p))


def serve_cdp(s):
    url = "about:blank"
    while True:
        op, payload = read_frame(s)
        if op == 8:
            return
        if op != 1:
            continue
        msg = json.loads(payload)
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        log({"method": method, "params": params})
        result = {}
        if method == "Page.navigate":
            url = params.get("url", "")
            result = {"frameId": "F1"}
            send_frame(s, json.dumps({"id": mid, "result": result}))
            if not HANG:
                send_frame(s, json.dumps({"method": "Page.loadEventFired", "params": {"timestamp": 1}}))
            continue
        if method == "Page.getLayoutMetrics":
            result = {"cssContentSize": {"x": 0, "y": 0, "width": W, "height": H},
                      "contentSize": {"x": 0, "y": 0, "width": W, "height": H}}
        elif method == "Page.captureScreenshot":
            result = {"data": PNG}
        elif method == "Runtime.evaluate":
            result = {"result": {"type": "boolean", "value": True}}
        send_frame(s, json.dumps({"id": mid, "result": result}))


class H_(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        host = "127.0.0.1:%d" % self.server.server_address[1]
        if self.path.startswith("/json/version"):
            return self._json({"Browser": "FakeBrowser/1.0",
                               "webSocketDebuggerUrl": "ws://%s/devtools/browser/FAKE" % host})
        if self.path.startswith("/json/list") or self.path == "/json":
            return self._json([{"id": PAGE_ID, "type": "page", "url": "about:blank",
                                "webSocketDebuggerUrl": "ws://%s/devtools/page/%s" % (host, PAGE_ID)}])
        if self.path.startswith("/devtools/page/") and self.headers.get("Upgrade", "").lower() == "websocket":
            key = self.headers["Sec-WebSocket-Key"]
            acc = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", acc.decode())
            self.end_headers()
            self.wfile.flush()
            try:
                serve_cdp(self.connection)
            except OSError:
                pass
            self.close_connection = True
            return
        self.send_error(404)


srv = ThreadingServer(("127.0.0.1", port), H_)
real = srv.server_address[1]
if profile:
    with open(os.path.join(profile, "DevToolsActivePort"), "w") as f:
        f.write("%d\n/devtools/browser/FAKE\n" % real)
threading.Thread(target=srv.serve_forever, daemon=True).start()
while True:
    time.sleep(1)
