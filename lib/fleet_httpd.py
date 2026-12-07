"""The kit's threaded HTTP server: handler threads never outlive server_close() while holding stdio.

Every page the kit serves (fleet ui, DECISIONS, WATCH, LEARN, listen, the WATCH webhook) runs a ThreadingHTTPServer
with daemon handler threads. On CPython 3.13+ a daemon thread that holds the sys.stdout/sys.stderr buffer lock when
the interpreter finalizes is fatal: "Fatal Python error: _enter_buffered_busy: could not acquire lock for
<_io.BufferedWriter name='<stderr>'> at interpreter shutdown, possibly due to daemon threads", then abort() and a
macOS "Python quit unexpectedly" dialog. A handler is in that state when SIGTERM lands mid log line, or mid
handle_error traceback (a client that hung up), or when its stderr pipe is full.

Server closes that window:
- server_close() marks the server closing and joins the live handler threads (bounded by join_timeout), so a
  handler mid-write finishes before the interpreter starts finalizing;
- handle_error() stays quiet while closing and for clients that hung up, and otherwise writes the traceback with
  fleet_mesh.stderr_write, which never takes the stderr buffer lock off the main thread;
- a handler that is still stuck after join_timeout (a full pipe nobody reads) is left behind; it holds no stdio
  lock, so finalization still completes.
"""
import http.server
import os
import socketserver
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fleet_mesh import stderr_write  # noqa: E402

HUNG_UP = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    join_timeout = 3.0

    def __init__(self, *a, **kw):
        self._closing = False
        self._stop_requested = False
        self._live = set()
        self._live_lock = threading.Lock()
        self.on_close = []  # callables run once closing is set, before the join: wake handlers parked on a wait
        super().__init__(*a, **kw)

    def server_bind(self):
        # http.server.HTTPServer.server_bind calls socket.getfqdn(host), a reverse DNS lookup that can block for
        # tens of seconds (seen on GitHub's macOS runners, issue #218) before the port is open. Every kit server
        # binds a literal loopback address, so the name is the address.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def request_stop(self, signum=None, frame=None):
        """A signal handler that only sets a flag. One that raises can be lost: Python ignores an exception raised
        inside a weakref callback or __del__, and the server would serve on (issue #411)."""
        self._stop_requested = True

    def serve_until_stopped(self, poll=0.1):
        """Serve until request_stop(), also one that came before this call. A stop is seen within `poll` seconds."""
        self.timeout = poll
        while not self._stop_requested:
            self.handle_request()

    @property
    def closing(self):
        return self._closing

    def process_request(self, request, client_address):
        if self._closing:
            self.shutdown_request(request)
            return
        t = threading.Thread(target=self._run, args=(request, client_address), daemon=True)
        with self._live_lock:
            self._live.add(t)
        t.start()

    def _run(self, request, client_address):
        try:
            self.process_request_thread(request, client_address)
        finally:
            with self._live_lock:
                self._live.discard(threading.current_thread())

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if self._closing or isinstance(exc, HUNG_UP):
            return
        stderr_write("%s\nexception while handling a request from %s\n%s%s\n" % (
            "-" * 40, client_address, traceback.format_exc(), "-" * 40))

    def server_close(self):
        self._closing = True
        super().server_close()
        for fn in self.on_close:
            try:
                fn()
            except Exception:
                pass
        deadline = time.monotonic() + self.join_timeout
        with self._live_lock:
            live = list(self._live)
        for t in live:
            if t is threading.current_thread():
                continue
            t.join(max(0.0, deadline - time.monotonic()))
