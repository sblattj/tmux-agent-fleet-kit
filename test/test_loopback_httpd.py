"""#367: test fixtures bind HTTP servers without a reverse DNS lookup.

http.server.HTTPServer.server_bind calls socket.getfqdn(host), which took about 35 s per bind on GitHub's macOS
runner. Every fixture binds through test/loopback_httpd.py; this file proves the helper never calls getfqdn and
fails on any test file that builds an http.server or socketserver server directly, or runs `python3 -m http.server`.
"""
import http.server
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import loopback_httpd  # noqa: E402

# A server built straight from the standard library: a call, or a subclass, of one of these classes.
SERVER = r"(?:ThreadingHTTPServer|HTTPServer|ThreadingTCPServer|TCPServer|ForkingTCPServer)"
RAW = [
    re.compile(r"(?<![\w.])(?:http\.server\.|socketserver\.)?" + SERVER + r"\s*\("),  # HTTPServer((host, port), H)
    re.compile(r"^\s*class\s+\w+\s*\([^)]*\b" + SERVER + r"\b"),                     # class S(..., HTTPServer)
    re.compile(r"-m\s+http\.server\b"),                                              # python3 -m http.server
]
SELF = {"loopback_httpd.py", "test_loopback_httpd.py"}
# Binds another open fix owns. Each entry must still hold a raw bind, so it is dropped once that fix lands.
EXEMPT = {
    "test_relay_agent.py": "#366 moves its binds off getfqdn on its own branch",
}


def raw_binds(root):
    """file:line: text for every raw server bind under root (python, shell and extensionless stubs)."""
    out = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in ("__pycache__", "fixtures")]
        for n in sorted(files):
            if n in SELF or n.endswith((".pyc", ".json", ".jsonl", ".md", ".txt")):
                continue
            p = os.path.join(d, n)
            try:
                with open(p, encoding="utf-8") as fh:
                    lines = fh.read().splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for i, line in enumerate(lines, 1):
                if line.lstrip().startswith("#"):
                    continue
                if any(r.search(line) for r in RAW):
                    out.append("%s:%d: %s" % (os.path.relpath(p, root), i, line.strip()))
    return out


class HelperSkipsGetfqdn(unittest.TestCase):
    """Both helper servers bind and answer with socket.getfqdn made to fail; HTTPServer itself would call it."""

    def boom(self, *a, **kw):
        raise AssertionError("socket.getfqdn called at bind")

    def serve(self, cls):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                b = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass

        with mock.patch.object(socket, "getfqdn", self.boom):
            srv = cls(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.assertEqual(srv.server_name, "127.0.0.1")
            self.assertEqual(srv.server_port, srv.server_address[1])
            with urllib.request.urlopen("http://127.0.0.1:%d/" % srv.server_port, timeout=5) as r:
                self.assertEqual(r.read(), b"ok")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(5)

    def test_control_stdlib_server_calls_getfqdn(self):
        # the check below can fail: the stock HTTPServer does call getfqdn at bind
        with mock.patch.object(socket, "getfqdn", self.boom):
            with self.assertRaises(AssertionError):
                http.server.HTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)

    def test_server(self):
        self.serve(loopback_httpd.Server)

    def test_threading_server(self):
        self.serve(loopback_httpd.ThreadingServer)

    def test_main_serves_a_directory(self):
        d = tempfile.mkdtemp(prefix="tafk-loopback-")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "hello.txt"), "w") as fh:
            fh.write("hi")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        code = ("import socket, sys, runpy\n"
                "def no(*a, **k): raise SystemExit('FAIL socket.getfqdn called')\n"
                "socket.getfqdn = no\n"
                "sys.argv = [sys.argv[1]] + sys.argv[2:]\n"
                "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        p = subprocess.Popen([sys.executable, "-c", code, os.path.join(HERE, "loopback_httpd.py"),
                              "--port", str(port), "--directory", d],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            body, end = None, time.monotonic() + 10
            while time.monotonic() < end and p.poll() is None:
                try:
                    with urllib.request.urlopen("http://127.0.0.1:%d/hello.txt" % port, timeout=1) as r:
                        body = r.read()
                    break
                except OSError:
                    time.sleep(0.05)
            self.assertIsNone(p.poll(), "server exited: %r" % (p.stderr.read() if p.poll() is not None else ""))
            self.assertEqual(body, b"hi")
        finally:
            p.kill()
            p.wait(5)
            p.stderr.close()


class NoRawBindsInTests(unittest.TestCase):
    def test_scanner_flags_raw_binds_and_passes_the_helper(self):
        d = tempfile.mkdtemp(prefix="tafk-rawbind-")
        self.addCleanup(shutil.rmtree, d, True)
        bad = {
            "a.py": "srv = http.server.HTTPServer(('127.0.0.1', 0), H)\n",
            "b.py": "from http.server import ThreadingHTTPServer\nsrv = ThreadingHTTPServer(('127.0.0.1', 0), H)\n",
            "c.sh": "python3 -m http.server \"$P\" --bind 127.0.0.1 &\n",
            "d": "#!/usr/bin/env python3\nclass S(socketserver.ThreadingMixIn, http.server.HTTPServer):\n    pass\n",
        }
        good = {
            "e.py": "srv = loopback_httpd.ThreadingServer(('127.0.0.1', 0), H)\n"
                    "# an HTTPServer(...) in a comment is fine\n"
                    "with mock.patch.object(WH.http.server.ThreadingHTTPServer, 'server_bind', f):\n"
                    "    srv = fleet_httpd.Server(('127.0.0.1', 0), H)\n",
        }
        for n, body in {**bad, **good}.items():
            with open(os.path.join(d, n), "w") as fh:
                fh.write(body)
        hits = raw_binds(d)
        self.assertEqual(sorted({h.split(":")[0] for h in hits}), sorted(bad), hits)

    def test_no_test_file_binds_a_raw_server(self):
        hits = raw_binds(HERE)
        left = [h for h in hits if h.split(":")[0] not in EXEMPT]
        self.assertEqual(left, [], "these binds call socket.getfqdn (35 s on macOS CI); use test/loopback_httpd.py:\n"
                         + "\n".join(left))

    def test_exemptions_still_needed(self):
        hit_files = {h.split(":")[0] for h in raw_binds(HERE)}
        stale = sorted(set(EXEMPT) - hit_files)
        self.assertEqual(stale, [], "no raw bind left in these exempt files; drop them from EXEMPT: %s" % stale)


if __name__ == "__main__":
    unittest.main()
