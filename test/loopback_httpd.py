"""Loopback HTTP servers for test fixtures: bind without a reverse DNS lookup (#367).

http.server.HTTPServer.server_bind calls socket.getfqdn(host), a reverse DNS lookup that took about 35 s per bind
on GitHub's macOS runner, and the port is not listening until it returns. The kit's own servers skip it through
lib/fleet_httpd.Server (#218); every test fixture binds through this module instead, and
test/test_loopback_httpd.py fails on any test file that builds an http.server or socketserver server directly.

    from loopback_httpd import Server, ThreadingServer   # sys.path holds test/ (python tests run as test.<name>
                                                         # with test/ on the path; scripts insert it themselves)
    srv = ThreadingServer(("127.0.0.1", 0), Handler)

Shell tests that need a static file server run this file instead of `python3 -m http.server`:

    python3 test/loopback_httpd.py --port PORT --directory DIR
"""
import argparse
import functools
import http.server
import socketserver


class Server(http.server.HTTPServer):
    """http.server.HTTPServer, one request at a time, minus the reverse DNS lookup at bind."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host  # what HTTPServer would set from getfqdn; fixtures bind literal loopback addresses
        self.server_port = port


class ThreadingServer(socketserver.ThreadingMixIn, Server):
    """http.server.ThreadingHTTPServer minus the reverse DNS lookup at bind."""

    daemon_threads = True


def main(argv=None):
    ap = argparse.ArgumentParser(description="Serve a directory on loopback (python3 -m http.server, no getfqdn).")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--directory", default=".")
    a = ap.parse_args(argv)

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    handler = functools.partial(Quiet, directory=a.directory)
    with ThreadingServer((a.bind, a.port), handler) as srv:
        srv.serve_forever()


if __name__ == "__main__":
    main()
