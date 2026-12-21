"""The kit's served pages stop on SIGTERM without a CPython abort (issue #201).

On CPython 3.13+ a daemon handler thread that holds the sys.stderr buffer lock when the interpreter finalizes is
fatal: "Fatal Python error: _enter_buffered_busy: could not acquire lock for <_io.BufferedWriter name='<stderr>'> at
interpreter shutdown, possibly due to daemon threads", abort(), and a macOS "Python quit unexpectedly" dialog.

TestStuckHandler forces that state deterministically: each request logs its (40 KB) path to stderr from a handler
thread, nobody reads the stderr pipe, so a handler blocks inside the write. Then SIGTERM. In the field the same
lock-held state came from a race (SIGTERM landing mid log line or mid handle_error traceback); the full pipe just
makes it certain. Each server must exit 0 with no fatal error.

Run: python3 -m unittest test/test_serve_shutdown.py
"""
import http.client
import io
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

try:  # missing before issue #201; only TestServerClass needs it, so the stuck-handler tests still run red on main
    import fleet_httpd  # noqa: E402
except ImportError:
    fleet_httpd = None

SERVERS = {  # name -> argv after the interpreter; each prints its URL on stdout and logs each request to stderr
    "ui": [os.path.join(LIB, "fleet_ui.py"), "serve", "--port", "0"],
    "decisions": [os.path.join(LIB, "fleet_decisions.py"), "serve", "--port", "0"],
    "watch": [os.path.join(LIB, "fleet_watch_serve.py"), "serve", "--port", "0"],
    # the standalone LEARN page through its module entry point (fleet_learn.main -> fleet_learn_serve)
    "learn": [os.path.join(LIB, "fleet_learn.py"), "serve", "--port", "0"],
}
FATAL = re.compile(rb"Fatal Python error: [^\n]*")


def scrubbed_env(state):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("FLEET_", "CLAUDE_CODE_", "TMUX")) and k != "CLAUDECODE"}
    env.update(FLEET_STATE=state, FLEET_OPEN_CMD="true")
    return env


class Served(object):
    """A serve process whose stderr is a pipe this test reads only when it chooses to."""

    def __init__(self, tmp, name):
        self.r, w = os.pipe()
        self.state = os.path.join(tmp, name)
        self.p = subprocess.Popen([sys.executable] + SERVERS[name], env=scrubbed_env(self.state),
                                  stdout=subprocess.PIPE, stderr=w, stdin=subprocess.DEVNULL)
        os.close(w)
        line = self.p.stdout.readline().decode("utf-8", "replace")
        m = re.search(r"http://127\.0\.0\.1:(\d+)/\?t=([A-Za-z0-9_-]+)", line)
        if not m:
            self.p.kill()
            raise AssertionError("%s printed no URL line: %r" % (name, line))
        self.port, self.token = int(m.group(1)), m.group(2)
        self.err = b""

    def drain(self, wait):
        """Read stderr until the process has exited and the pipe is empty (or `wait` seconds pass)."""
        end = time.time() + wait
        while time.time() < end:
            if select.select([self.r], [], [], 0.1)[0]:
                chunk = os.read(self.r, 65536)
                if not chunk:
                    break
                self.err += chunk
            elif self.p.poll() is not None:
                break
        return self.p.wait(10)

    def close(self):
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait(10)
        self.p.stdout.close()
        os.close(self.r)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="serve-shutdown-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def start(self, name):
        s = Served(self.tmp, name)
        self.addCleanup(s.close)
        return s


class TestStuckHandler(Base):
    """SIGTERM while a handler thread is blocked writing its log line to a full stderr pipe."""

    def check(self, name):
        s = self.start(name)
        socks = []
        for _ in range(3):  # 3 x 40 KB log lines overfill the 64 KB pipe
            c = socket.create_connection(("127.0.0.1", s.port), timeout=5)
            self.addCleanup(c.close)
            c.sendall(b"GET /" + b"x" * 40000 + b" HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % s.port)
            socks.append(c)
        # precondition: a handler is stuck in its log write. The log line is written before any response byte, so a
        # stuck handler's socket has received nothing. Without one this test proves nothing: error out, never pass.
        time.sleep(1.0)  # a handler that is not stuck answers a 404/403 in milliseconds
        answered = select.select(socks, [], [], 0)[0]
        stuck = len(socks) - len(answered)
        if not stuck:
            raise RuntimeError("precondition failed: no %s handler is blocked writing to stderr" % name)
        s.p.send_signal(signal.SIGTERM)
        time.sleep(1.5)  # past CPython's 1 s wait for the stderr lock at finalization, before anyone reads the pipe
        rc = s.drain(20)
        fatal = FATAL.search(s.err)
        self.assertIsNone(fatal, "%s: %s" % (name, fatal and fatal.group(0).decode()))
        self.assertEqual(rc, 0, "%s exited %s" % (name, rc))

    def test_ui_hub(self):
        self.check("ui")

    def test_decisions_page(self):
        self.check("decisions")

    def test_watch_page(self):
        self.check("watch")

    def test_learn_page(self):
        self.check("learn")


class TestCleanStop(Base):
    """Control: with stderr read as it comes, every server already stops cleanly on SIGTERM."""

    def test_sigterm_exits_zero(self):
        for name in SERVERS:
            with self.subTest(name):
                s = self.start(name)
                c = http.client.HTTPConnection("127.0.0.1", s.port, timeout=5)
                c.request("GET", "/nope", headers={"Host": "127.0.0.1:%d" % s.port})
                c.getresponse().read()
                c.close()
                s.p.send_signal(signal.SIGTERM)
                rc = s.drain(20)
                self.assertIsNone(FATAL.search(s.err), s.err[-500:])
                self.assertEqual(rc, 0, s.err[-500:])

    def test_learn_sigterm_runs_the_clean_close(self):
        """SIGTERM to `fleet learn serve` takes the same close path as its siblings: exit 0, URL file removed, port free.

        Before the fix it had no SIGTERM handler, so the default action killed it (exit -15): no server_close, no
        handler join, and a stale learn-ui.url pointing at a dead port."""
        s = self.start("learn")
        urlfile = os.path.join(s.state, "learn-ui.url")
        self.assertTrue(os.path.exists(urlfile), "precondition: learn serve wrote %s" % urlfile)
        c = http.client.HTTPConnection("127.0.0.1", s.port, timeout=5)
        c.request("GET", "/nope", headers={"Host": "127.0.0.1:%d" % s.port})
        c.getresponse().read()
        c.close()
        s.p.send_signal(signal.SIGTERM)
        rc = s.drain(20)
        self.assertIsNone(FATAL.search(s.err), s.err[-500:])
        self.assertEqual(rc, 0, "learn serve exited %s on SIGTERM (want 0, the clean close)" % rc)
        self.assertFalse(os.path.exists(urlfile), "learn-ui.url left behind after SIGTERM")
        b = socket.socket()
        try:
            b.bind(("127.0.0.1", s.port))  # released: the closed listener no longer holds it
        finally:
            b.close()

    def test_open_event_stream_does_not_hold_shutdown(self):
        """A DECISIONS page left open (its /events stream parked on a 15 s wait) must not stall the stop."""
        s = self.start("decisions")
        c = socket.create_connection(("127.0.0.1", s.port), timeout=5)
        self.addCleanup(c.close)
        c.sendall(b"GET /events?t=%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nX-Fleet-Token: %s\r\n\r\n" % (
            s.token.encode(), s.port, s.token.encode()))
        got = b""
        end = time.time() + 5
        while b"event: state" not in got and time.time() < end:
            got += c.recv(65536)
        self.assertIn(b"event: state", got)
        t0 = time.time()
        s.p.send_signal(signal.SIGTERM)
        rc = s.drain(20)
        self.assertEqual(rc, 0, s.err[-500:])
        self.assertLess(time.time() - t0, 2.0, "the SSE handler held the stop")


# Runs one real server and raises SIGTERM inside a weakref callback, where Python ignores an exception (issue #411).
# argv: lib dir, module, when: "handler" = right after the server installs its SIGTERM handler, "url" = right after it
# announces its URL.
TERM_IN_CALLBACK = """
import importlib, signal, sys, weakref
lib, module, when = sys.argv[1:4]
sys.path.insert(0, lib)
real_signal, real_out, fired = signal.signal, sys.stdout, []

class Thing:
    pass

def fire(point):
    if point != when or fired:
        return
    fired.append(1)
    sys.stderr.write("SIGTERM at %s\\n" % point)
    sys.stderr.flush()
    thing = Thing()
    ref = weakref.ref(thing, lambda r: signal.raise_signal(signal.SIGTERM))
    del thing

def install(num, handler):
    old = real_signal(num, handler)
    if num == signal.SIGTERM:
        fire("handler")
    return old

class Out:
    def write(self, s):
        return real_out.write(s)

    def flush(self):
        real_out.flush()
        fire("url")

signal.signal, sys.stdout = install, Out()
rc = importlib.import_module(module).serve(0, "127.0.0.1", False)
sys.stdout = real_out
sys.exit(rc)
"""


class TestLostSignal(Base):
    """A SIGTERM that lands inside a callback, or as soon as the URL is out, still stops the server and removes its
    URL file."""

    def check(self, module, urlfile):
        for when in ("handler", "url"):
            with self.subTest(when):
                state = os.path.join(self.tmp, when)
                os.makedirs(state)
                p = subprocess.Popen([sys.executable, "-c", TERM_IN_CALLBACK, LIB, module, when],
                                     env=scrubbed_env(state), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, universal_newlines=True)
                hung = False
                try:
                    out, err = p.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    hung = True
                    p.kill()
                    out, err = p.communicate()
                got = "rc %s, hung %s, %s left %s" % (p.returncode, hung, urlfile,
                                                      os.path.exists(os.path.join(state, urlfile)))
                self.assertIn("SIGTERM at %s" % when, err)  # the signal was sent where this case says
                self.assertEqual(got, "rc 0, hung False, %s left False" % urlfile, err[-1500:])

    def test_ui_hub(self):
        self.check("fleet_ui", "ui.url")

    def test_decisions_page(self):
        self.check("fleet_decisions", "decisions-ui.url")

    def test_watch_page(self):
        self.check("fleet_watch_serve", "watch-ui.url")

    def test_learn_page(self):
        self.check("fleet_learn_serve", "learn-ui.url")


class TestServerClass(unittest.TestCase):
    """fleet_httpd.Server in process: close joins live handlers; handle_error stays quiet for hung-up clients."""

    def setUp(self):
        self.assertIsNotNone(fleet_httpd, "lib/fleet_httpd.py is missing")

    def serve(self, handler):
        srv = fleet_httpd.Server(("127.0.0.1", 0), handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        return srv

    def test_close_joins_a_handler_mid_request(self):
        done = threading.Event()
        entered = threading.Event()

        class H(fleet_httpd.http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                entered.set()
                time.sleep(0.5)
                done.set()

            def log_message(self, *a):
                pass

        srv = self.serve(H)
        c = socket.create_connection(srv.server_address, timeout=5)
        self.addCleanup(c.close)
        c.sendall(b"GET / HTTP/1.0\r\n\r\n")
        self.assertTrue(entered.wait(5))
        srv.shutdown()
        srv.server_close()
        self.assertTrue(done.is_set(), "server_close returned with the handler still running")

    def test_handle_error_is_quiet_for_a_client_that_hung_up_and_while_closing(self):
        srv = fleet_httpd.Server(("127.0.0.1", 0), fleet_httpd.http.server.BaseHTTPRequestHandler)
        self.addCleanup(srv.server_close)
        old = sys.stderr
        sys.stderr = buf = io.StringIO()
        try:
            for exc in (BrokenPipeError(), ConnectionResetError()):
                try:
                    raise exc
                except OSError:
                    srv.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(buf.getvalue(), "")
            try:
                raise ValueError("boom")
            except ValueError:
                srv.handle_error(None, ("127.0.0.1", 1))
            self.assertIn("ValueError: boom", buf.getvalue())
            srv._closing = True
            buf.truncate(0)
            buf.seek(0)
            try:
                raise ValueError("late")
            except ValueError:
                srv.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(buf.getvalue(), "")
        finally:
            sys.stderr = old


if __name__ == "__main__":
    unittest.main()
