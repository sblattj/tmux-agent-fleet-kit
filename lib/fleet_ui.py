#!/usr/bin/env python3
"""fleet ui serve: one loopback page for every desk, on one port with one token (Q700).

  fleet ui serve [--port P] [--bind 127.0.0.1|::1] [--open] [--tab decide|learn|watch|route] [--url-file PATH]
  fleet ui url [--json] [--tab T]     the hub URL (token included) when the hub answers, else exit 3; --json
                                      adds "client": whether ui/dist holds the built page,
                                      and "clientOld": whether that page was built from another kit's source (#1009)
  fleet ui [open] [--browser]         the fleet UI (#124): start the hub when it is not answering, get a missing page or
                                      one from an older kit as `build --client` does (a failure keeps the old
                                      page), then open the built app (fleet ui build), else <hub>/app/ in the browser
  fleet ui build                      bun install + bun run build in ui/, then the Tauri app (target dir outside the repo)
  fleet ui build --client [--from-source]   the web page only, what the hub serves at /app/ (#922): the ready page of
                                      this kit's release when it fits (lib/fleet_ui_page.py, #1021), else bun
                                      install + bun run build; --from-source always builds
  fleet ui page                       only the ready page of this kit's release; never builds. The installers and
                                      fleet update use it, so a lane may run it too
  fleet ui decide-typing on|off|status   may the page type into DECIDE's pane? Off by default; only you can change it, in a
                                      normal terminal (lib/fleet_ui_decide_typing.py)

Tabs, each a mount of the desk page's own handler (the hub forks none of their code or HTML):
  /decide/   the DECISIONS page (fleet_decisions.make_handler, with its Hub thread for live updates and notify)
  /learn/    the LEARN page (fleet_learn_serve.make_handler)
  /watch/    the WATCH page (fleet_watch_serve.make_handler)
  /route/    the ROUTE board: the roster and the last answers in decisions-log.jsonl, read only
  /api/v1/   the fleet UI JSON API (lib/fleet_ui_api.py, docs/ui/api-v1.md, #124)
  /app/      the fleet UI client: ui/dist, its index with the token in <meta name="fleet-token">; /app/assets/*
             is build output with no data, served without the token (Host check still applies)
  /          redirects to /decide/

`fleet decisions serve`, `fleet learn serve` and `fleet watch serve` are aliases (bin/fleet): when the hub answers they
print its URL for their tab and exit; otherwise they start the hub. The standalone page servers stay reachable as
modules (python3 lib/fleet_learn_serve.py ...) for their own tests.

Security: the same rules as each page. Loopback bind only; a fresh token per launch, 403 without it; a GET takes it
as ?t= or the X-Fleet-Token header, a POST takes the header only, checks Host and refuses a cross-origin Origin.
The guard is LEARN's human_only (fleet_learn_serve.human_only). Only an operator shell without a fleet name or role
can get the token or serve the hub. The token opens every tab, including DECIDE.

The URL goes to $FLEET_STATE/ui.url (mode 0600) and stdout; the file is removed on exit.
--url-file PATH (#989) writes the URL to a new file of your own instead of $FLEET_STATE/ui.url, for a second hub beside
a running one (a build under test): `fleet ui url` and the installed app keep finding the first.
Port: --port, else $FLEET_STATE/app.json {"ports": {"ui": N}}, else 7343 (the standalone pages use 7340-7342).
Python 3.9+ stdlib only.
"""
import argparse
import hashlib
import hmac
import html
import http.server
import json
import os
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402
import fleet_httpd  # noqa: E402

LOOPBACK = ("127.0.0.1", "::1", "localhost")
KIT = os.path.dirname(HERE)
UI_DIR = os.path.join(KIT, "ui")
UI_DIST = os.environ.get("FLEET_UI_DIST") or os.path.join(UI_DIR, "dist")  # a test points the hub at its own build
APP_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
           "font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
STATIC_TYPES = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png",
                ".woff2": "font/woff2", ".map": "application/json", ".json": "application/json",
                ".ico": "image/x-icon", ".wasm": "application/wasm"}
DEFAULT_PORT = 7343
URL_FILE = "ui.url"
# tab -> (title, the old serve command's banner word). Menu order.
TABS = {
    "decide": ("DECIDE", "DECISIONS"),
    "learn": ("LEARN", "LEARN"),
    "watch": ("WATCH", "WATCH"),
    "route": ("ROUTE", "ROUTE"),
}
# the alias names bin/fleet passes (fleet <desk> serve) -> tab
ALIAS = {"decisions": "decide", "decide": "decide", "learn": "learn", "watch": "watch", "route": "route"}
ROUTE_LOG_ROWS = 30
PROBE_TIMEOUT = 1.5


def human_only(verb):
    """Use LEARN's operator-shell guard before exposing the shared token."""
    import fleet_learn_serve as fls
    try:
        fls.human_only(verb)
    except PermissionError:
        raise PermissionError("role %s can't %s: the fleet UI hub and its one token are the human's" % (
            os.environ.get("FLEET_ROLE") or os.environ.get("FLEET_NAME") or "side run", verb))


def _state(name):
    return os.path.join(mesh.state_dir(), name)


def configured_port():
    try:
        with open(_state("app.json")) as f:
            p = (json.load(f).get("ports") or {}).get("ui")
        if p:
            return int(p)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return DEFAULT_PORT


def tab_url(base, tab):
    """http://127.0.0.1:P/?t=X -> http://127.0.0.1:P/<tab>/?t=X"""
    u = urllib.parse.urlsplit(base)
    return urllib.parse.urlunsplit((u.scheme, u.netloc, "/%s/" % tab, u.query, ""))


def read_url():
    try:
        with open(_state(URL_FILE)) as f:
            u = f.read().strip()
    except OSError:
        return None
    return u if u.startswith("http://127.0.0.1:") or u.startswith("http://[::1]:") else None


def alive(url):
    """The hub answers 200 on /route/ with this URL's token (a stale file from a dead hub does not)."""
    if not url:
        return False
    try:
        with urllib.request.urlopen(tab_url(url, "route"), timeout=PROBE_TIMEOUT) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


# ---------------------------------------------------------------- the ROUTE board (read only)

def route_state(limit=ROUTE_LOG_ROWS):
    roster = mesh.load_roster()
    lanes = []
    for name in sorted(roster):
        e = roster[name] if isinstance(roster[name], dict) else {}
        lanes.append({"name": name, "role": e.get("role") or "", "cli": e.get("cli") or "",
                      "status": e.get("status") or "", "pane": e.get("pane") or "",
                      "goal": e.get("goal") or e.get("goalFile") or "", "dir": e.get("dir") or ""})
    rows = [{"id": str(r.get("id") or ""), "at": str(r.get("at") or ""),
             "asker": str(r.get("asker") or r.get("by") or ""),
             # A `fleet auto` flip has no verbatim: show its text.
             "verbatim": str(r.get("verbatim") or r.get("text") or ""), "by": str(r.get("by") or ""),
             # Where an answer given outside DECIDE was given: a report, not typed here. None for every other line.
             "reported": str(r.get("where") or "unknown") if mesh.is_elsewhere(r) else None}
            for r in mesh.decision_answer_history()]
    return {"lanes": lanes, "log": rows[-limit:][::-1]}


def _tab_strip(active, token):
    q = "?t=" + urllib.parse.quote(token)
    import fleet_roles
    gone = fleet_roles.gone_roles()  # #984: no link to a desk this fleet no longer has
    links = []
    for t, (title, _) in TABS.items():
        if t in gone and t != active:
            continue
        cls = ' class="on"' if t == active else ""
        links.append('<a%s href="/%s/%s">%s</a>' % (cls, t, q, title))
    return ('<nav id="fleet-tabs" style="display:flex;gap:4px;padding:6px 10px;background:#111827;'
            'font:13px system-ui,sans-serif;position:sticky;top:0;z-index:99">%s</nav>'
            '<style>#fleet-tabs a{color:#cbd5e1;text-decoration:none;padding:4px 12px;border-radius:6px}'
            '#fleet-tabs a.on{background:#334155;color:#fff}</style>' % "".join(links))


def route_page(token):
    s = route_state()
    esc = html.escape
    lane_rows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
        esc(l["name"]), esc(l["role"]), esc(l["cli"]), esc(l["status"]), esc(l["goal"] or l["dir"]))
        for l in s["lanes"]) or '<tr><td colspan="5">no lanes in the roster</td></tr>'
    log_rows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
        esc(r["at"]), esc(r["id"]), esc(r["asker"]), esc(r["verbatim"][:300] + (
            "" if r["reported"] is None else " (answered elsewhere: %s)" % r["reported"][:100])))
        for r in s["log"]) or '<tr><td colspan="4">no answers yet</td></tr>'
    return ("<!doctype html><html><head><meta charset=\"utf-8\"><title>Fleet ROUTE board</title>"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<style>body{margin:0;font:14px system-ui,sans-serif;background:#0b1020;color:#e2e8f0}"
            "main{padding:12px 16px}table{border-collapse:collapse;width:100%%;margin-bottom:20px}"
            "td,th{border-bottom:1px solid #1e293b;padding:4px 8px;text-align:left;vertical-align:top}"
            "th{color:#94a3b8;font-weight:600}h2{font-size:15px;color:#94a3b8}</style></head><body>%s<main>"
            "<h2>Lanes (roster.json, %d)</h2><table><tr><th>name</th><th>role</th><th>cli</th><th>status</th>"
            "<th>goal / dir</th></tr>%s</table>"
            "<h2>Last answers (decisions-log.jsonl)</h2><table><tr><th>at</th><th>id</th><th>asker</th>"
            "<th>answer</th></tr>%s</table>"
            "<p style=\"color:#64748b\">read only; in the pane: fleet ls, fleet tick</p></main></body></html>" % (
                _tab_strip("route", token), len(s["lanes"]), lane_rows, log_rows))


# ---------------------------------------------------------------- page HTML with the tab strip

PAGES = {"decide": "decisions-ui.html", "learn": "learn-ui.html", "watch": "watch-ui.html"}
PAGE_PATHS = {"decide": ("/", "/refresh"), "learn": ("/",), "watch": ("/",)}


def tab_page(tab, token):
    """The desk's own HTML with BASE set (the page prefixes its fetch, EventSource and path checks with it) and the
    tab strip after <body>."""
    with open(os.path.join(HERE, PAGES[tab])) as f:
        page = f.read()
    inject = "<script>window.FLEET_BASE=%s;</script>%s" % (json.dumps("/" + tab), _tab_strip(tab, token))
    i = page.find("<body")
    j = page.find(">", i) + 1 if i >= 0 else 0
    return page[:j] + inject + page[j:]


# ---------------------------------------------------------------- the server

HEADERS = (("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"))
CSP = ("default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
       "frame-ancestors 'none'")


def make_handler(token, allowed_hosts, mounts):
    """mounts: tab -> the desk page's own handler class (built with this token and allowed_hosts). A request under
    /<tab>/ runs that class's do_GET/do_POST on this same connection object with the prefix stripped: the class is
    swapped for that one request and restored after, so a keep-alive connection can move between tabs."""

    class H(http.server.BaseHTTPRequestHandler):
        server_version = "fleet-ui"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # never log the token (it rides in the query string)
            mesh.log("fleet-ui %s %s" % (self.command, urllib.parse.urlsplit(self.path).path))

        def _send(self, code, body, ctype="application/json", extra=()):
            data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode(
                "utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for k, v in HEADERS:
                self.send_header(k, v)
            if ctype == "text/html":
                self.send_header("Content-Security-Policy", CSP)
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            return (self.headers.get("Host") or "") in allowed_hosts

        def _token_ok(self, allow_query):
            got = self.headers.get("X-Fleet-Token") or ""
            if not got and allow_query:
                got = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("t") or [""])[0]
            return bool(got) and hmac.compare_digest(got.encode("utf-8"), token.encode("utf-8"))

        def _split(self):
            """(tab, path inside the tab, query) or (None, path, query)."""
            u = urllib.parse.urlsplit(self.path)
            parts = u.path.split("/", 2)  # "", tab, rest
            if len(parts) >= 2 and parts[1] in TABS:
                return parts[1], "/" + (parts[2] if len(parts) > 2 else ""), u.query
            return None, u.path, u.query

        def _mount(self, tab, inner, query, verb):
            cls = mounts.get(tab)
            if cls is None:
                return self._send(503, {"error": "the %s page is not available in this hub" % tab})
            mine = self.__class__
            self.path = inner + ("?" + query if query else "")
            self.__class__ = cls
            try:
                getattr(cls, verb)(self)
            finally:
                self.__class__ = mine

        def _app_asset(self, rel):
            """/app/assets/<file> from ui/dist/assets: build output only, never a path outside it."""
            root = os.path.realpath(os.path.join(UI_DIST, "assets"))
            full = os.path.realpath(os.path.join(root, rel))
            if not full.startswith(root + os.sep) or not os.path.isfile(full):
                return self._send(404, {"error": "not found"})
            with open(full, "rb") as f:
                data = f.read()
            ctype = STATIC_TYPES.get(os.path.splitext(full)[1], "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def _app_index(self):
            try:
                if not client_built():
                    raise OSError("no page")
                with open(os.path.join(UI_DIST, "index.html"), encoding="utf-8") as f:
                    page = f.read()
            except OSError:
                return self._send(503, "<p>The fleet UI client is not built: run "
                                  "<code>fleet ui build --client</code>.</p>", "text/html")
            meta = '<meta name="fleet-token" content="%s">' % html.escape(token, quote=True)
            page = page.replace("<head>", "<head>" + meta, 1) if "<head>" in page else meta + page
            data = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for k, v in HEADERS:
                self.send_header(k, v)
            self.send_header("Content-Security-Policy", APP_CSP)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            upath = urllib.parse.urlsplit(self.path).path
            if upath.startswith("/app/assets/") and self._host_ok():
                return self._app_asset(upath[len("/app/assets/"):])
            if not self._host_ok() or not self._token_ok(allow_query=True):
                return self._send(403, {"error": "forbidden"})
            if upath == "/app":
                return self._send(302, b"", "text/plain", extra=(("Location", "/app/"),))
            if upath == "/app/":
                return self._app_index()
            if upath.startswith("/api/v1/") or upath == "/api/v1":
                import fleet_ui_api
                return fleet_ui_api.handle(self, "GET")
            tab, inner, query = self._split()
            if tab is None:
                if inner == "/":
                    return self._send(302, b"", "text/plain",
                                      extra=(("Location", "/decide/" + ("?" + query if query else "")),))
                return self._send(404, {"error": "not found"})
            if tab == "route":
                if inner == "/":
                    return self._send(200, route_page(token), "text/html")
                if inner == "/api/state":
                    return self._send(200, route_state())
                return self._send(404, {"error": "not found"})
            if inner in PAGE_PATHS.get(tab, ()):
                try:
                    return self._send(200, tab_page(tab, token), "text/html")
                except OSError as e:
                    return self._send(500, {"error": str(e)})
            return self._mount(tab, inner, query, "do_GET")

        def do_POST(self):
            origin = self.headers.get("Origin")
            if not self._host_ok() or not self._token_ok(allow_query=False) or (
                    origin and origin != "http://%s" % self.headers.get("Host")):
                return self._send(403, {"error": "forbidden"})
            if urllib.parse.urlsplit(self.path).path.startswith("/api/v1/"):
                import fleet_ui_api
                return fleet_ui_api.handle(self, "POST")
            tab, inner, query = self._split()
            if tab is None or tab == "route":
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                return self._send(404, {"error": "not found"})
            return self._mount(tab, inner, query, "do_POST")

    return H


def build_mounts(token, allowed, url_for):
    """The three desk page handlers, each built the way its own serve() builds it. A page whose core is missing
    is left out (its tab answers 503) instead of taking the hub down. Returns (mounts, decisions Hub or None)."""
    mounts, dhub = {}, None
    try:
        import fleet_decisions as fd
        dhub = fd.Hub(fd.load_config(), lambda cid=None: url_for("decide", cid))
        mounts["decide"] = fd.make_handler(token, dhub, allowed)
    except Exception as e:  # noqa: BLE001 - one page failing must not stop the others
        mesh.log("fleet-ui: decide tab off: %s" % e)
    try:
        import fleet_learn_serve as fls
        mounts["learn"] = fls.make_handler(token, allowed)
    except Exception as e:  # noqa: BLE001
        mesh.log("fleet-ui: learn tab off: %s" % e)
    try:
        import fleet_watch_serve as fws
        mounts["watch"] = fws.make_handler(token, fws.load_watch(), fws.state_dir(), allowed)
    except Exception as e:  # noqa: BLE001
        mesh.log("fleet-ui: watch tab off: %s" % e)
    return mounts, dhub


def banner(url, tab=None):
    lines = []
    if tab:
        lines.append("%s UI: %s" % (TABS[tab][1], tab_url(url, tab)))
    lines.append("FLEET UI: %s" % url)
    for t in TABS:
        lines.append("  %-6s %s" % (t, tab_url(url, t)))
    return "\n".join(lines) + "\n"


def serve(port, bind, open_page, tab=None, out=sys.stdout, url_file=None):
    human_only("serve the fleet UI hub")
    mesh.caller_fence("this command can't serve the fleet UI hub")  # every answer on the page is the hub's (#1034)
    if url_file is not None and os.path.lexists(url_file):  # the hub deletes it on exit, so never someone's file
        raise ValueError("--url-file %s refused: it exists already; name a new file" % url_file)
    if bind not in LOOPBACK:
        raise ValueError("--bind %s refused: the fleet UI binds loopback only (127.0.0.1 or ::1)" % bind)
    if port is None:
        port = configured_port()
    token = secrets.token_urlsafe(24)
    srv_cls = fleet_httpd.Server  # joins its handler threads on close (issue #201)
    if bind == "::1":
        class V6(srv_cls):
            address_family = socket.AF_INET6
        srv_cls = V6
    host = "[::1]" if bind == "::1" else "127.0.0.1"
    holder = {}

    def url_for(t=None, cid=None):
        base = "http://%s:%d/?t=%s" % (host, holder["port"], token)
        return (tab_url(base, t) if t else base) + ("#" + cid if cid else "")

    import fleet_images
    fleet_images.sweep(mesh.state_dir())  # pictures past their age (#1018)
    allowed = set()  # filled once the port is known
    mounts, dhub = build_mounts(token, allowed, url_for)
    try:
        srv = srv_cls(("localhost" if bind == "localhost" else bind, port), make_handler(token, allowed, mounts))
    except OSError as e:
        raise ValueError("can't listen on %s:%s (%s); pick another --port or set ports.ui in app.json" % (
            bind, port, e.strerror or e))
    srv.daemon_threads = True
    holder["port"] = srv.server_address[1]
    for h in ("127.0.0.1", "localhost", "[::1]"):
        allowed.add("%s:%d" % (h, holder["port"]))
    url = url_for()

    # SIGTERM cleans up like Ctrl-C: the URL file goes away. Set before the file is written, so a kill right after the
    # banner still removes it. The handler sets a flag and never raises (issue #411).
    signal.signal(signal.SIGTERM, srv.request_stop)
    urlfile = os.path.abspath(url_file) if url_file is not None else _state(URL_FILE)
    os.makedirs(os.path.dirname(urlfile), exist_ok=True)
    tmp = "%s.%d.tmp" % (urlfile, os.getpid())  # write then rename: a reader never sees a half-written file
    fd_ = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd_, "w") as f:
        f.write(url + "\n")
    os.replace(tmp, urlfile)
    stop = threading.Event()
    try:  # everything after the URL file is written runs inside this, so any SIGTERM removes the file
        out.write(banner(url, tab))
        out.flush()
        if dhub is not None:
            srv.on_close.append(dhub.wake)
            dhub.tick()
            threading.Thread(target=dhub.loop, args=(stop,), daemon=True).start()
        import fleet_ui_hold
        threading.Thread(target=fleet_ui_hold.loop, args=(stop,), daemon=True).start()  # answers that wait (#1078)
        if open_page:
            opener = os.environ.get("FLEET_OPEN_CMD") or ("open -g" if sys.platform == "darwin" else "xdg-open")
            try:
                subprocess.Popen(shlex.split(opener) + [url_for(tab)], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            except OSError as e:
                sys.stderr.write("could not open a browser (%s); the URL is above\n" % e)
        srv.serve_until_stopped()
    except KeyboardInterrupt:
        pass
    finally:
        _cleanup(srv, stop, urlfile)
    return 0


def _cleanup(srv, stop, urlfile):
    stop.set()
    srv.server_close()
    try:
        os.remove(urlfile)
    except OSError:
        pass


def alias(desk, argv):
    """`fleet <desk> serve [args]`: the hub's URL for that tab when the hub answers, else start the hub."""
    tab = ALIAS[desk]
    human_only("serve the %s page" % TABS[tab][0])
    url = read_url()
    if alive(url):
        sys.stdout.write("%s UI: %s\n(the fleet UI hub is already running: %s)\n" % (TABS[tab][1], tab_url(url, tab),
                                                                                     url))
        return 0
    return main(["serve", "--tab", tab] + list(argv))


def app_path():
    """The built Fleet UI app (fleet ui build), or None. The Cargo target dir lives outside the repo."""
    target = os.environ.get("CARGO_TARGET_DIR") or os.path.join(os.path.expanduser("~"), ".cache", "fleet-ui",
                                                                  "target")
    for p in (os.path.join(target, "release", "bundle", "macos", "Fleet UI.app"),
              os.path.join(target, "release", "fleet-ui"), os.path.join(target, "release", "fleet-ui.exe")):
        if os.path.exists(p):
            return p
    return None


def ensure_hub(timeout=10.0):
    """The hub URL: the running one, else start `fleet ui serve` detached and wait for it to answer. A hub that exits
    (its port taken, say) fails at once with its own last log line, not after the whole wait."""
    import time
    url = read_url()
    if alive(url):
        return url
    logpath = _state("ui-serve.log")
    log = open(logpath, "ab")
    proc = subprocess.Popen([sys.executable, os.path.realpath(__file__), "serve"], stdout=log, stderr=log,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    log.close()
    end = time.time() + timeout
    while time.time() < end:
        url = read_url()
        if alive(url):
            return url
        if proc.poll() is not None:
            raise ValueError("the hub exited (%s); see %s" % (_last_line(logpath) or "rc %d" % proc.returncode,
                                                             logpath))
        time.sleep(0.2)
    raise ValueError("the hub did not answer within %ds; see %s" % (timeout, logpath))


def _last_line(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return ""
    return lines[-1] if lines else ""


def app_url(base):
    u = urllib.parse.urlsplit(base)
    t = (urllib.parse.parse_qs(u.query).get("t") or [""])[0]
    return "%s://%s/app/?t=%s" % (u.scheme, u.netloc, urllib.parse.quote(t))


def native_app_env():
    """Once the caller is authorized, launch the desktop app without fleet identity."""
    env = dict(os.environ)
    for key in ("FLEET_NAME", "FLEET_ROLE", "FLEET_SIDE"):
        env.pop(key, None)
    return env


def open_ui(browser=False):
    """`fleet ui` / `fleet ui open`: the app when built (unless --browser), else <hub>/app/ in the browser."""
    human_only("open the fleet UI")
    missing = not os.environ.get("FLEET_UI_DIST") and not client_built()
    if missing or client_old():
        print("The Fleet UI page is %s; getting the new one..." % ("not here yet" if missing else "from an older kit"),
              flush=True)
        try:
            why = "see above" if build_ui(client_only=True) else ""
        except (ValueError, OSError) as e:
            why = str(e)
        if why:
            if missing:
                raise ValueError(why if why != "see above" else "the Fleet UI page could not be built (see above)")
            sys.stderr.write("Could not build the new Fleet UI page (%s). Opening the old one. To try again: "
                             "fleet ui build --client\n" % why)
    url = ensure_hub()
    app = None if browser else app_path()
    opener = os.environ.get("FLEET_OPEN_CMD") or ("open -g" if sys.platform == "darwin" else "xdg-open")
    if app and app.endswith(".app"):
        argv = shlex.split(opener) + [app]
    elif app:
        argv = [app]
    else:
        argv = shlex.split(opener) + [app_url(url)]
    subprocess.Popen(argv, env=native_app_env() if app else None, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    print("OK fleet ui: %s" % ("app %s" % app if app else "browser on the hub's /app/ page"))
    return 0


BUILD_USAGE = """usage: fleet ui build [--client [--from-source]]
  (no flag)  bun install + bun run build in ui/, then the Tauri app (unsigned, local)
  --client   the web page only, what the hub serves at /app/: the ready page of this kit's release when it fits
             (no bun needed), else bun install + bun run build
  --from-source   with --client: always build it with bun
"""


def client_built():
    """The hub has a page to serve at /app/ (ui/dist/index.html, or $FLEET_UI_DIST's). A ready page with a damaged file
    counts as none (#1021)."""
    import fleet_ui_page
    return os.path.isfile(os.path.join(UI_DIST, "index.html")) and not fleet_ui_page.damaged(UI_DIST)


STAMP = "built-from.txt"  # ui/page-stamp.ts writes it into ui/dist; the two lists and hashes must stay the same
PAGE_INPUTS = ("bun.lock", "index.html", "package.json", "page-stamp.ts", "public", "src", "tsconfig.json",
               "vite.config.ts")


def page_inputs(ui=None):
    """The id of the source a page built now would come from, or None when it can't be read (pageInputs in
    ui/page-stamp.ts)."""
    ui = ui or UI_DIR

    def files(rel):
        if not os.path.isdir(os.path.join(ui, rel)):
            return [rel]
        return [f for n in os.listdir(os.path.join(ui, rel)) if not n.startswith(".") for f in files(rel + "/" + n)]

    lines = []
    try:
        for rel in (f for top in PAGE_INPUTS for f in files(top)):
            with open(os.path.join(ui, rel), "rb") as f:
                lines.append(("%s %s\n" % (rel, hashlib.sha256(f.read()).hexdigest())).encode())
    except OSError:
        return None
    return hashlib.sha256(b"".join(sorted(lines))).hexdigest()


def client_old():
    """The page in ui/dist was built from other source than this kit's: no stamp, or a different one (#1009). A page
    named by $FLEET_UI_DIST is someone's own, never old."""
    if os.environ.get("FLEET_UI_DIST") or not client_built():
        return False
    want = page_inputs()
    try:
        with open(os.path.join(UI_DIST, STAMP), encoding="utf-8") as f:
            return want is not None and f.read().strip() != want
    except (OSError, ValueError):
        return want is not None


def update_notes(say=print):
    """`fleet update` runs this from the new tree (fleet info-pane --after-update), so an older updater does it too
    (#1009): it fetches the ready page of the new version (#1021), else says the command for an old or missing page, and
    names a hub that still runs the kit from before. Nothing here builds or needs the human."""
    import glob
    import fleet_ui_page
    if not os.environ.get("FLEET_UI_DIST"):
        try:
            if fleet_ui_page.install() == "installed":
                say("Fleet UI: the page of v%s is in place" % fleet_ui_page.version())
        except fleet_ui_page.BadPage as e:
            say("Fleet UI: %s" % e)
        except fleet_ui_page.NotYet:
            say("Fleet UI: v%s has no ready page yet%s. To look again later, run: fleet ui page" % (
                fleet_ui_page.version(), "; the page you have still fits" if client_built() and not client_old() else ""))
        except fleet_ui_page.NoPage:
            pass  # the notes below say what to run when the page is old or gone
        if client_old():
            say("Fleet UI: the page is from an older kit. To get the new one, run: fleet ui build --client")
        elif not client_built() and glob.glob(glob.escape(KIT) + ".prev-*/ui/dist/index.html"):
            say("Fleet UI: this update left the page unbuilt. To build it, run: fleet ui build --client")
    try:
        started = os.path.getmtime(_state(URL_FILE))
        installed = os.stat(os.path.join(KIT, "VERSION")).st_ctime  # a tarball's mtime is its commit's
    except OSError:
        return
    url = read_url()
    if started < installed and alive(url):
        say("Fleet UI: the hub still runs the kit from before. Stop it (Ctrl-C where it runs, or: kill "
            "$(lsof -tiTCP:%d -sTCP:LISTEN)), then run: fleet ui" % urllib.parse.urlsplit(url).port)


def _swap_page(new, dist):
    """Put the finished build NEW in place of DIST with two renames; the old page comes back if the second fails."""
    if not os.path.isfile(os.path.join(new, "index.html")):
        raise ValueError("the build wrote no index.html")
    old = new + ".old"
    had = os.path.lexists(dist)
    if had:
        os.rename(dist, old)
    try:
        os.rename(new, dist)
    except OSError:
        if had:
            os.rename(old, dist)
        raise
    shutil.rmtree(old, ignore_errors=True)


NO_BUN = ("bun was not found. It builds the Fleet UI page. To install it, run in a terminal: "
          "curl -fsSL https://bun.sh/install | bash")  # the app looks for the first four words (build_error in main.rs)


def find_bun():
    """bun on PATH, else where its own installer or bootstrap.sh puts it, else None. An app opened from the Dock or the
    Finder gets a PATH without the home directory's folders (#1020)."""
    own = os.environ.get("BUN_INSTALL")
    home = os.path.expanduser("~")
    dirs = ([os.path.join(own, "bin")] if own else []) + [os.path.join(home, ".bun", "bin"),
                                                          os.path.join(home, ".local", "bin")]
    return shutil.which("bun") or shutil.which("bun", path=os.pathsep.join(dirs))


def build_ui(client_only=False, from_source=False):
    """The page alone (client_only): the ready one of this kit's release when it fits (#1021), else built with bun. Not
    client_only: bun install + bun run build in ui/, then the Tauri app. Unsigned, local. The page is built beside the
    one in use and swapped in when it is whole, so a failed build leaves the old page working (#1009)."""
    human_only("build the fleet UI")
    if client_only and not from_source:
        import fleet_ui_page
        print("Fleet UI: looking for the ready page of this version (%d seconds at most)..." % (
            fleet_ui_page.RECORD_WAIT + fleet_ui_page.PAGE_WAIT), flush=True)
        try:
            # a page built here is replaced (the command was asked for); a whole ready page of this version stays
            how = fleet_ui_page.install(force=fleet_ui_page.installed_record(os.path.join(UI_DIR, "dist")) is None)
            print("OK fleet ui build --client: %s (%s)" % (
                os.path.join(UI_DIST, "index.html"),
                "already here" if how == "current" else "the ready page of v%s" % fleet_ui_page.version()))
            return 0
        except fleet_ui_page.BadPage as e:
            sys.stderr.write("Fleet UI: %s\n" % e)
        except fleet_ui_page.NoPage as e:
            print("No ready page (%s); building it with bun..." % e, flush=True)
    bun = find_bun()
    if not bun:
        raise ValueError(NO_BUN)
    env = dict(os.environ)
    if not shutil.which("bun"):  # a build script that calls bun finds the same one
        env["PATH"] = os.path.dirname(bun) + os.pathsep + env.get("PATH", os.defpath)
    env.setdefault("CARGO_TARGET_DIR", os.path.join(os.path.expanduser("~"), ".cache", "fleet-ui", "target"))
    dist = os.path.join(UI_DIR, "dist")
    new = os.path.join(UI_DIR, "node_modules", ".fleet-page-%d" % os.getpid())  # ignored by git, the same disk as dist
    build = [bun, "run", "build", "--outDir", new]
    steps = [[bun, "install", "--frozen-lockfile"], build]
    if not client_only:
        steps.append([bun, "run", "tauri", "build"])
    what = "fleet ui build --client" if client_only else "fleet ui build"
    for argv in steps:
        rc = subprocess.call(argv, cwd=UI_DIR, env=env)
        if rc:
            shutil.rmtree(new, ignore_errors=True)
            sys.stderr.write("FAIL %s: %s exited %d\n" % (what, " ".join(argv[1:]), rc))
            return rc
        if argv is build:
            try:
                _swap_page(new, dist)
            except (OSError, ValueError) as e:
                shutil.rmtree(new, ignore_errors=True)
                raise ValueError("can't put the new page in %s (%s); the old one is unchanged" % (dist, e))
    if client_only:
        print("OK %s: %s" % (what, os.path.join(UI_DIST, "index.html")))
    else:
        print("OK %s: %s" % (what, app_path() or "built"))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["tmux"]:  # issue #959: layout A as a tmux layout on its own server, read only
        import fleet_ui_tmux
        return fleet_ui_tmux.main(argv[1:])
    if argv[:1] == ["build"] and len(argv) == 2 and argv[1] in ("-h", "--help"):
        sys.stdout.write(BUILD_USAGE)
        return 0
    if argv[:1] == ["decide-typing"]:
        import fleet_ui_decide_typing
        return fleet_ui_decide_typing.main(argv[1:])
    if argv == ["page"]:
        import fleet_ui_page
        return fleet_ui_page.command()
    if argv[:1] == ["build"] and argv[1:] not in ([], ["--client"], ["--client", "--from-source"]):
        sys.stderr.write(BUILD_USAGE)
        return 2
    if not argv or argv[0] in ("open", "--browser", "build"):
        try:
            if argv[:1] == ["build"]:
                return build_ui(client_only="--client" in argv, from_source="--from-source" in argv)
            return open_ui(browser="--browser" in argv)
        except PermissionError as e:
            sys.stderr.write("FAIL %s\n" % e)
            return 4
        except ValueError as e:
            sys.stderr.write("FAIL %s\n" % e)
            return 1
    if argv[:1] == ["alias"] and len(argv) >= 2 and argv[1] in ALIAS:
        try:
            return alias(argv[1], argv[2:])
        except PermissionError as e:
            sys.stderr.write("FAIL %s\n" % e)
            return 4
    ap = argparse.ArgumentParser(prog="fleet ui", description="one loopback page for every desk (one port, one token)")
    sub = ap.add_subparsers(dest="verb")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=None, help="port (default %d; 0 picks a free one)" % DEFAULT_PORT)
    s.add_argument("--bind", default="127.0.0.1", help="127.0.0.1 (default), ::1 or localhost")
    s.add_argument("--open", action="store_true", help="open the page in the browser")
    s.add_argument("--tab", choices=list(TABS), help="print (and open) this tab's URL first")
    s.add_argument("--url-file", metavar="PATH", help="write the URL to this new file, not $FLEET_STATE/ui.url")
    u = sub.add_parser("url")
    u.add_argument("--json", action="store_true")
    u.add_argument("--tab", choices=list(TABS))
    a = ap.parse_args(argv)
    if not a.verb:
        ap.print_help()
        return 2
    try:
        if a.verb == "serve":
            return serve(a.port, a.bind, a.open, a.tab, url_file=a.url_file)
        human_only("print the fleet UI URL")
        url = read_url()
        if not alive(url):
            sys.stderr.write("fleet ui: the hub is not running (fleet ui serve)\n")
            return 3
        if a.json:
            print(json.dumps({"url": url, "tabs": {t: tab_url(url, t) for t in TABS}, "client": client_built(),
                              "clientOld": client_old()}))
        else:
            print(tab_url(url, a.tab) if a.tab else url)
        return 0
    except PermissionError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 4
    except ValueError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
