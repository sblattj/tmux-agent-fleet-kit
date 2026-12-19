"""Issue #477: is an OpenCode desk idle for fleet desks restart? lib/fleet_opencode_idle.py on real captures of OpenCode
1.18.18 and 1.19.0 (test/fixtures/opencode_screens.json: the screen, the cursor and the server's answers at that moment),
and fleet_mesh.restart_idle's choice of check by the desk's CLI."""
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.parse
import uuid
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import fleet_mesh as fm  # noqa: E402
import fleet_opencode_idle as oc  # noqa: E402
from loopback_httpd import Server  # noqa: E402

with open(os.path.join(HERE, "fixtures", "opencode_screens.json"), encoding="utf-8") as fh:
    SCREENS = json.load(fh)
IDLE = {"idle", "narrow44", "wide_idle", "idle40", "idle_7rows"}
SID, OWN = "ses_desk", "/own"
TURN = {"ses_x": {"type": "busy"}}
SERVER_BUSY = {"turn": "an OpenCode turn is running", "turn_esc": "an OpenCode turn is running",
               "permission": "an OpenCode permission prompt is open", "question": "an OpenCode question is open"}
SERVER_BUSY.update((k, "an OpenCode turn is running") for k in ("turn44", "turn40", "turn36", "turn34", "turn_6rows"))


def setUpModule():
    global DATA, LOG
    DATA = tempfile.mkdtemp(prefix="ocidle.")
    LOG = os.path.join(DATA, "opencode", "log", "opencode.log")
    os.makedirs(os.path.dirname(LOG))
    patches = [mock.patch.dict(os.environ, {"XDG_DATA_HOME": DATA, "HOME": DATA}), mock.patch.object(oc, "SETTLE", 0)]
    for p in patches:
        p.start()
        unittest.addModuleCleanup(p.stop)
    unittest.addModuleCleanup(shutil.rmtree, DATA)


def log(run, message, directory=None, at=None, level="INFO", sec=0):
    """One log line as OpenCode 1.18.18 and 1.19.0 write it: a value with a space, =, " or \\ is a JSON string."""
    def val(v):
        return json.dumps(v, ensure_ascii=False) if any(c in v for c in ' \n="\\') else v
    with open(at or LOG, "a", encoding="utf-8") as fh:
        fh.write("timestamp=2026-01-01T00:00:%02d.000Z level=%s run=%s message=%s%s\n"
                 % (sec, level, run, val(message), "" if directory is None else " directory=" + val(directory)))


def box(shot, **over):
    shot = dict(shot, **over)
    lines = shot["screen"].split("\n")
    return oc.box_reason([fm.screen_cells(ln) for ln in lines], shot["cx"], shot["cy"], lines)


class FakeServer:
    """routes: path -> body. A bytes body is sent as it is, a tuple is (status, headers, body), a callable gets the handler.
    A path with ?directory=X is looked up as "path X". A missing path is a 404. asked: the keys in the order they came.
    loaded: the directories its log names (default: each one that has a status). POST /log writes the message to the log,
    unless mark, called with (run, message), does something else."""
    def __init__(self, routes, delay=0, loaded=None, mark=log):
        self.asked = asked = []
        self.run = run = uuid.uuid4().hex[:8]
        for d in [k.partition(" ")[2] for k in sorted(routes) if k.startswith("/session/status ")] if loaded is None else loaded:
            log(run, "creating instance", d)

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
                if self.path == "/log" and "/log" not in routes:
                    assert body["level"] == "info" and body["service"], body
                    mark(run, body["message"])
                self.do_GET()

            def do_GET(self):
                time.sleep(delay)
                path, _, query = self.path.partition("?")
                d = urllib.parse.parse_qs(query).get("directory")
                key = path + (" " + d[0] if d else "")
                asked.append(key)
                body = routes.get(key, True if key == "/log" else None)
                status, headers = (404 if body is None else 200), {}
                if isinstance(body, tuple):
                    status, headers, body = body
                try:
                    if callable(body):
                        return body(self)
                    data = body if isinstance(body, bytes) else json.dumps(body).encode()
                    self.send_response(status)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # the client gave up
        self.srv = Server(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]

    def __enter__(self):
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        return self.port

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()


def routes(shot, others=(), **over):
    """A server in OWN whose answers there are the capture's. It has also loaded the directories others, idle."""
    r = {"/session/" + SID: {"id": SID, "directory": OWN}, "/path": {"directory": OWN}}
    for d in others:
        r.update({"/session/status " + d: {}, "/permission " + d: [], "/question " + d: []})
    d = " " + OWN
    r.update({"/session/status" + d: shot["status"], "/permission" + d: shot["permission"], "/question" + d: shot["question"]})
    r.update({"/" + k.replace("_", "/") + d: v for k, v in over.items()})
    return r


class BoxTest(unittest.TestCase):
    def test_only_the_empty_box_is_idle(self):
        for ver, shots in SCREENS.items():
            for name, shot in shots.items():
                with self.subTest(version=ver, screen=name):
                    self.assertEqual(box(shot) is None, name in IDLE, box(shot))

    def test_the_reason_never_holds_the_typed_text(self):
        for ver, shots in SCREENS.items():
            self.assertIn("good morni", shots["typed"]["screen"])  # control: the capture has it
            for name in ("typed", "typed_home", "blank_first_row", "wide_typed"):
                self.assertNotIn("good", box(shots[name]))

    def test_a_moved_cursor_or_a_cut_screen_is_not_idle(self):
        for ver, shots in SCREENS.items():
            s = shots["idle"]
            for over in ({"cx": s["cx"] + 1}, {"cy": s["cy"] - 1}, {"cy": s["cy"] + 1}, {"cy": 999}, {"cy": -1},
                         {"screen": ""}, {"screen": "\n".join(s["screen"].split("\n")[:s["cy"] + 2])}):
                with self.subTest(version=ver, over=sorted(over)):
                    self.assertIsNotNone(box(s, **over))

    def test_a_turn_shows_at_every_width_and_a_cut_footer_proves_nothing(self):
        for ver, shots in SCREENS.items():
            for name, want in (("turn44", "an OpenCode turn is running"), ("turn40", "an OpenCode turn is running"),
                               ("turn36", "an OpenCode turn is running"), ("turn_6rows", "the row under the OpenCode input is cut off"),
                               ("idle_6rows", "the row under the OpenCode input is cut off")):
                with self.subTest(version=ver, screen=name):
                    self.assertEqual(box(shots[name]), want)
            for name in ("turn40", "turn36"):  # another key than esc: the word itself, wrapped inside its column
                with self.subTest(version=ver, screen=name, key="f9"):
                    self.assertEqual(box(shots[name], screen=shots[name]["screen"].replace("esc", "f9 ")), "an OpenCode turn is running")

    def test_typed_spaces_are_text_wherever_the_cursor_is(self):
        for ver, shots in SCREENS.items():
            s = shots["spaces_home"]
            row = s["screen"].split("\n")[s["cy"]]
            with self.subTest(version=ver):
                self.assertEqual("".join(c for c, _, _ in fm.screen_cells(row)).strip(" \u2503"), "")  # control: only spaces
                self.assertEqual(box(s), "text in the OpenCode input")
                self.assertIsNone(box(s, screen=s["screen"].replace(row, row.replace("38;2;238;238;238", "38;2;255;255;255"))))

    def test_the_footer_alone_shows_a_turn_or_nothing(self):
        for ver, shots in SCREENS.items():
            s = shots["idle"]
            lines = s["screen"].split("\n")
            at = s["cy"] + 4  # the row under the rule
            for foot, want in (("   esc  tab agents", "an OpenCode turn is running"), ("   describe  tab agents", None),
                               ("", "the row under the OpenCode input is cut off"), ("     ", "the row under the OpenCode input is cut off")):
                with self.subTest(version=ver, foot=foot):
                    self.assertEqual(box(s, screen="\n".join(lines[:at] + [foot] + lines[at + 1:])), want)

    def test_a_wrapped_word_that_touches_the_next_column(self):
        for ver, shots in SCREENS.items():  # the footer a real 44-column desk drew, with another key than esc
            s = shots["narrow44"]
            lines = s["screen"].split("\n")[:s["cy"] + 4]
            foot = ["   \u2b1d\u2b1d\u2b1d\u2b1d\u2b1d\u2b1d\u2b1d\u2b1d  f9      tab      ctrl+p", "             interrupagents   commands", "             t"]
            with self.subTest(version=ver):
                self.assertEqual(box(s, screen="\n".join(lines + foot)), "an OpenCode turn is running")
                self.assertIsNone(box(s, screen="\n".join(lines + [foot[0], "             agents     commands"])))  # control

    def test_a_fifth_row_is_not_idle(self):
        for ver, shots in SCREENS.items():
            lines = shots["idle"]["screen"].split("\n")
            cy = shots["idle"]["cy"]
            for at in (cy + 1, cy + 3):  # a blank row more, above or below the agent row
                more = lines[:at] + [lines[cy]] + lines[at:]
                with self.subTest(version=ver, at=at - cy):
                    self.assertIsNotNone(box(shots["idle"], screen="\n".join(more[1:]), cy=cy - 1))

    def test_a_side_panel_beside_the_box_is_not_the_box(self):
        for ver, shots in SCREENS.items():
            s = shots["idle"]
            for row in range(s["cy"] - 1, s["cy"] + 5):  # the box's four rows, its rule and the footer
                lines = s["screen"].split("\n")
                lines[row] = "\x1b[0m" + lines[row] + "\x1b[0m" + " " * (90 - sum(w for _, _, w in fm.screen_cells(lines[row]))) + "esc interrupt"
                with self.subTest(version=ver, row=row - s["cy"]):
                    self.assertIsNone(box(s, screen="\n".join(lines)))


class ServerTest(unittest.TestCase):
    def test_the_captured_answers(self):
        for ver, shots in SCREENS.items():
            for name, shot in shots.items():
                with self.subTest(version=ver, screen=name), FakeServer(routes(shot)) as port:
                    self.assertEqual(oc.server_reason(port, SID), SERVER_BUSY.get(name))

    def test_any_session_that_is_not_idle_counts(self):
        idle = SCREENS["1.19.0"]["idle"]
        for status, want in (({"ses_child": {"type": "busy"}}, False), ({"ses_a": {"type": "retry", "attempt": 2}}, False),
                             ({"ses_a": {"type": "idle"}, "ses_b": {"type": "busy"}}, False), ({"ses_a": "x"}, False),
                             ({"ses_a": {"type": "idle"}}, True)):
            with self.subTest(status=status), FakeServer(routes(idle, session_status=status)) as port:
                self.assertEqual(oc.server_reason(port, SID) is None, want)

    def test_a_turn_started_through_the_v2_api_counts(self):
        idle, path, html = routes(SCREENS["1.19.0"]["idle"]), "/api/session/active", {"Content-Type": "text/html;charset=UTF-8"}
        v2 = {"ses_v2": {"type": "running"}}
        with FakeServer(dict(idle, **{path: {"data": v2}})) as port:
            self.assertEqual(oc.running_sessions(port, SID), v2)
            self.assertEqual(oc.server_reason(port, SID), "an OpenCode turn is running")
        with FakeServer(dict(idle, **{path: {"data": v2}, "/session/status " + OWN: TURN})) as port:
            self.assertEqual(oc.running_sessions(port, SID), dict(v2, **TURN))
        for label, body in (("nothing runs", {"data": {}}), ("no such route", None), ("a web page for it", (200, html, b"<!doctype html>"))):
            with self.subTest(label), FakeServer(dict(idle, **{path: body})) as port:
                self.assertEqual(oc.running_sessions(port, SID), {})
                self.assertIsNone(oc.server_reason(port, SID))
        for body in ({}, [], {"data": []}, {"data": None}, b"null", b'{"data":', b"<html>", (500, {}, b"{}"), (500, html, b"<html>")):
            with self.subTest(body=body), FakeServer(dict(idle, **{path: body})) as port:
                self.assertRaises(oc.ServerError, oc.running_sessions, port, SID)
                self.assertIsNotNone(oc.server_reason(port, SID))
        with FakeServer(dict(idle, **{"/session/status " + OWN: (200, html, b"<html>")})) as port:  # only that route can be absent
            self.assertRaises(oc.ServerError, oc.running_sessions, port, SID)

    def test_fails_closed(self):
        idle = SCREENS["1.19.0"]["idle"]
        with FakeServer(routes(idle)) as port:
            self.assertIsNone(oc.server_reason(port, SID))  # control
        self.assertIsNotNone(oc.server_reason(port, SID))  # nothing listens there now
        self.assertIsNotNone(oc.server_reason(None, SID))
        for over in ({"session_status": None}, {"permission": None}, {"question": None}, {"session_status": []},
                     {"permission": {}}, {"question": {}}, {"session_status": b"<html>"}):
            with self.subTest(over=over), FakeServer(routes(idle, **over)) as port:
                self.assertIsNotNone(oc.server_reason(port, SID))
        with FakeServer(routes(idle), delay=1) as port:
            self.assertEqual(oc.server_reason(port, SID, timeout=0.2), "the OpenCode server did not answer in time")

    def test_every_directory_the_server_has_loaded_counts(self):
        idle = SCREENS["1.19.0"]["idle"]
        others = ["/elsewhere", "/a dir&x=1", '/q"uo\\te', "/uni-\u00e9\u4e2d", "/new\nline"]
        with FakeServer(routes(idle, others)) as port:
            self.assertIsNone(oc.server_reason(port, SID))  # control: idle everywhere
            self.assertEqual(oc.running_sessions(port, SID), {})
        for d in others:
            for path, busy, why in (("/session/status ", TURN, "an OpenCode turn is running"),
                                    ("/permission ", [{"id": "per_1"}], "an OpenCode permission prompt is open"),
                                    ("/question ", [{"id": "que_1"}], "an OpenCode question is open")):
                with self.subTest(directory=d, path=path), FakeServer(dict(routes(idle, others), **{path + d: busy})) as port:
                    self.assertEqual(oc.server_reason(port, SID), why)
                    self.assertEqual(oc.running_sessions(port, SID), TURN if busy is TURN else {})
                with self.subTest(directory=d, path=path, unreadable=True), \
                        FakeServer(dict(routes(idle, others), **{path + d: None})) as port:
                    self.assertIsNotNone(oc.server_reason(port, SID))

    def test_a_reloaded_directory_counts_and_another_servers_does_not(self):
        r = dict(routes(SCREENS["1.19.0"]["idle"]), **{"/session/status /again": TURN, "/permission /again": [], "/question /again": []})
        srv = FakeServer(r, loaded=[OWN])
        with srv as port:
            log("0therrun", "creating instance", "/again")  # another lane's server over the same store and log
            log(srv.run, 'x message="creating instance" directory=/again')
            self.assertEqual(oc.running_sessions(port, SID), {})
            self.assertIsNone(oc.server_reason(port, SID))
            self.assertNotIn("/session/status /again", srv.asked)  # asking would load it
            for sec, what in enumerate(("creating", "disposing", "reloading")):
                log(srv.run, what + " instance", "/again", sec=sec)
            self.assertEqual(oc.running_sessions(port, SID), TURN)

    def test_a_log_that_does_not_show_this_server_is_unknown(self):
        idle = routes(SCREENS["1.19.0"]["idle"])

        def nothing(run, message):
            pass
        for label, r, kw in (("no marker (another log, or a higher level)", idle, {"mark": nothing}),
                             ("the start of the run is gone", idle, {"loaded": []}),
                             ("only another directory is left", idle, {"loaded": ["/elsewhere"]}),
                             ("a directory that is cut", idle, {"raw": b'"/cut'}),
                             ("a directory with another field after it", idle, {"raw": b"/a project=b"}),
                             ("a directory that is not UTF-8", idle, {"raw": b"/a\xff"}),
                             ("no /log route", dict(idle, **{"/log": (404, {}, b"{}")}), {}),
                             ("a web page for /log", dict(idle, **{"/log": b"<html>"}), {}),
                             ("/log answers something else", dict(idle, **{"/log": {"ok": 1}}), {})):
            if label.startswith("a directory"):
                srv = FakeServer(r, loaded=[OWN])
                with open(LOG, "ab") as fh:
                    fh.write(b'timestamp=x level=INFO run=%s message="creating instance" directory=%s\n' % (srv.run.encode(), kw["raw"]))
            else:
                srv = FakeServer(r, **kw)
            with self.subTest(label), srv as port:
                self.assertEqual(oc.server_reason(port, SID, timeout=1), oc.NO_LOG)
                with self.assertRaises(oc.ServerError):
                    oc.running_sessions(port, SID, timeout=1)
        for body in (None, [], {}, {"directory": 1}, b"<html>"):
            with self.subTest(path=body), FakeServer(dict(idle, **{"/path": body})) as port:
                self.assertIsNotNone(oc.server_reason(port, SID))

    def test_a_log_that_was_emptied_before_a_reload_is_unknown(self):
        r = routes(SCREENS["1.19.0"]["idle"])
        c, d, l = "creating", "disposing", "reloading"
        for label, events, known in (("disposed and loaded again", ((1, c), (2, d), (3, c)), True),
                                     ("reloaded", ((1, c), (2, l)), True),
                                     ("the two log writers swapped the lines", ((2, d), (1, c), (3, c)), True),
                                     ("the same millisecond, swapped", ((1, d), (1, c)), True),
                                     ("emptied, then disposed and loaded again", ((2, d), (3, c)), False),
                                     ("emptied, then reloaded", ((2, l),), False)):
            for where in (OWN, "/elsewhere"):
                srv = FakeServer(dict(r, **{"/session/status /elsewhere": {}, "/permission /elsewhere": [], "/question /elsewhere": []}),
                                 loaded=[] if where == OWN else [OWN])
                for sec, what in events:
                    log(srv.run, what + " instance", where, sec=sec)
                with self.subTest(label, directory=where), srv as port:
                    self.assertEqual(oc.server_reason(port, SID), None if known else oc.NO_LOG)

    def test_the_log_is_written_late_and_can_be_in_the_home_directory(self):
        idle = routes(SCREENS["1.19.0"]["idle"], ["/late"], session_status={})
        idle["/session/status /late"] = TURN

        def later(run, message):  # the marker's batch first, then the one of the process's other writer
            threading.Timer(0.3, log, (run, message)).start()
            threading.Timer(0.6, log, (run, "creating instance", "/late")).start()
        with mock.patch.object(oc, "SETTLE", 1.2), FakeServer(idle, loaded=[OWN], mark=later) as port:
            self.assertEqual(oc.running_sessions(port, SID), TURN)
        home = os.path.join(DATA, "home")
        at = os.path.join(home, ".local", "share", "opencode", "log", "opencode.log")
        os.makedirs(os.path.dirname(at))
        for env in ({"HOME": home, "XDG_DATA_HOME": ""}, {"HOME": home}):
            srv = FakeServer(idle, loaded=[], mark=lambda run, message: log(run, message, at=at))
            for d in (OWN, "/late"):
                log(srv.run, "creating instance", d, at=at)
            with self.subTest(env=env), mock.patch.dict(os.environ, env), srv as port:
                self.assertEqual(oc.running_sessions(port, SID), TURN)

    def test_a_log_read_that_breaks_off_is_unknown(self):
        r = routes(SCREENS["1.19.0"]["idle"], ["/late"])
        r["/session/status /late"] = TURN
        real = open

        class Breaks:  # gives the server's own directory, then fails before /late
            def __init__(self, fh):
                self.fh = fh

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.fh.close()

            def seek(self, at):
                self.at = at
                self.fh.seek(at)

            def read(self, n):
                data = self.fh.read(n)
                if self.at == 0 and b"directory=/late\n" in data:
                    self.at = None
                    return data[:data.index(b"directory=/late\n")]
                if self.at is None:
                    raise OSError("read error")
                return data
        os.remove(LOG)  # so that only this server's lines are in it
        with FakeServer(r, loaded=[OWN, "/late"]) as port:
            self.assertEqual(oc.running_sessions(port, SID), TURN)  # control
            with mock.patch.object(oc, "open", lambda *a: Breaks(real(*a)), create=True):
                self.assertEqual(oc.server_reason(port, SID), oc.NO_LOG)

    def test_the_log_is_searched_in_blocks_of_any_size(self):
        others = ["/elsewhere", "/a dir&x=1"]
        r = dict(routes(SCREENS["1.19.0"]["idle"], others), **{"/session/status /elsewhere": TURN})
        for size in (1, 7, 64, 1000):
            srv = FakeServer(r)
            log(srv.run, 'x message="creating instance" directory=/quoted')
            with self.subTest(block=size), mock.patch.object(oc, "BLOCK", size), srv as port:
                self.assertEqual(oc.running_sessions(port, SID, timeout=20), TURN)
                self.assertEqual({k.partition(" ")[2] for k in srv.asked if k.startswith("/session/status")}, {OWN} | set(others))

    def test_a_huge_line_does_not_fill_the_memory(self):
        self.addCleanup(lambda: open(LOG, "w").close())
        open(LOG, "w").close()
        r = dict(routes(SCREENS["1.19.0"]["idle"]), **{"/session/status /after": TURN})
        srv = FakeServer(r, loaded=[OWN])
        with open(LOG, "ab") as fh:
            for _ in range(64):
                fh.write(b"x" * 1024 * 1024)
            fh.write(b"\n")
        log(srv.run, "creating instance", "/after")
        with srv as port:
            tracemalloc.start()
            self.addCleanup(tracemalloc.stop)
            self.assertEqual(oc.running_sessions(port, SID, timeout=20), TURN)
            self.assertLess(tracemalloc.get_traced_memory()[1], 16 * 1024 * 1024)

    def test_the_log_read_keeps_the_deadline_and_skips_a_half_written_line(self):
        at = os.path.join(DATA, "part.log")
        with open(at, "wb") as fh:
            fh.write(b"a text\nb\nc text\nd text")
        self.assertEqual(list(oc._lines(at, 0, time.monotonic() + 20, b"text")), [b"a text\n", b"c text\n"])
        self.assertEqual(list(oc._lines(at, 7, time.monotonic() + 20, b"text")), [b"c text\n"])
        now = time.monotonic()
        with mock.patch.object(oc, "BLOCK", 4), mock.patch.object(oc.time, "monotonic", side_effect=[now, now, now + 9]):
            with self.assertRaisesRegex(oc.ServerError, "too long to read in time"):
                list(oc._lines(at, 0, now + 5, b"nowhere"))

    def test_the_server_must_know_the_desks_session(self):
        idle = routes(SCREENS["1.19.0"]["idle"])
        for body in (None, {"id": "ses_other", "directory": OWN}, [], {}):
            with self.subTest(body=body), FakeServer(dict(idle, **{"/session/" + SID: body})) as port:
                self.assertEqual(oc.server_reason(port, SID), "the OpenCode server does not show this desk's session")
                self.assertRaises(oc.ServerError, oc.running_sessions, port, SID)
        with FakeServer(idle) as port:
            for sid in (None, "", "ses_other"):
                self.assertIsNotNone(oc.server_reason(port, sid))
            self.assertIsNone(oc.server_reason(port, SID))  # control

    def test_text_that_is_no_unicode_is_a_server_error(self):
        idle = routes(SCREENS["1.19.0"]["idle"])
        with FakeServer(idle) as port:
            self.assertRaises(oc.ServerError, oc.running_sessions, port, "ses_\ud800")
            self.assertIsNotNone(oc.server_reason(port, "ses_\ud800"))
        srv = FakeServer(idle)
        with open(LOG, "a") as fh:  # JSON.stringify writes a lone surrogate as an escape
            fh.write('timestamp=x level=INFO run=%s message="creating instance" directory="/bad \\ud800"\n' % srv.run)
        with srv as port:
            self.assertRaises(oc.ServerError, oc.running_sessions, port, SID)
            self.assertIsNotNone(oc.server_reason(port, SID))

    def test_one_deadline_and_a_size_limit_for_the_whole_check(self):
        idle = routes(SCREENS["1.19.0"]["idle"])

        def slow(head):
            def send(h):
                h.wfile.write(b"HTTP/1.1 200 OK\r\n" + (b"" if head else b"\r\n"))
                for _ in range(100):  # 10 s, with no gap near the timeout
                    h.wfile.write(b"X-A: b\r\n" if head else b" ")
                    h.wfile.flush()
                    time.sleep(0.1)
            return send
        # #951: the log stage is stubbed here, so the one deadline these cases time covers only the replies they make slow
        # (a slow log read alone used it up on Linux); the log stage's own deadline is tested above
        loaded = mock.patch.object(oc, "_loaded", lambda port, end: [OWN])
        for head in (True, False):
            with self.subTest(slow_headers=head), loaded, FakeServer(dict(idle, **{"/question " + OWN: slow(head)})) as port:
                t = time.monotonic()
                self.assertEqual(oc.server_reason(port, SID, timeout=1), "the OpenCode server did not answer in time")
                self.assertLess(time.monotonic() - t, 6)
        with loaded, FakeServer(idle, delay=0.3) as port:  # each reply is quick enough, all of them together are not
            self.assertEqual(oc.server_reason(port, SID, timeout=1), "the OpenCode server did not answer in time")
        with mock.patch.object(oc, "MAX_REPLY", 5000), FakeServer(dict(idle, **{"/question " + OWN: b"[" + b" " * 9000 + b"]"})) as port:
            self.assertEqual(oc.server_reason(port, SID), "the OpenCode server's answer is too large")

    def test_no_proxy_no_redirect_and_only_status_200(self):
        idle, busy = routes(SCREENS["1.19.0"]["idle"]), routes(SCREENS["1.19.0"]["turn"])
        proxy, real = FakeServer(idle), FakeServer(busy)
        with proxy as pport, real as port:
            url = "http://127.0.0.1:%d" % pport
            with mock.patch.dict(os.environ, {"http_proxy": url, "HTTP_PROXY": url, "all_proxy": url, "no_proxy": "", "NO_PROXY": ""}):
                self.assertEqual(oc.server_reason(port, SID), "an OpenCode turn is running")
            self.assertEqual(proxy.asked, [])
            for key in sorted(idle):
                to = {"Location": url + key.split(" ")[0]}
                with self.subTest(redirect=key), FakeServer(dict(idle, **{key: (302, to, b"[]")})) as p2:
                    self.assertEqual(oc.server_reason(p2, SID), "the OpenCode server answered with HTTP status 302")
            self.assertEqual(proxy.asked, [])
        for status in (201, 203, 500):
            with self.subTest(status=status), FakeServer(dict(idle, **{"/session/status " + OWN: (status, {}, b"{}")})) as port:
                self.assertEqual(oc.server_reason(port, SID), "the OpenCode server answered with HTTP status %d" % status)

    def test_a_password_is_named_and_no_reply_text_is_repeated(self):
        idle = routes(SCREENS["1.19.0"]["idle"])
        with FakeServer(dict(idle, **{"/session/" + SID: (401, {"WWW-Authenticate": "Basic realm=hush"}, b"hush")})) as port:
            self.assertEqual(oc.server_reason(port, SID), "the OpenCode server needs a password")
        for body in ((500, {}, b"hush"), b"hush", {"hush": 1}):
            with self.subTest(body=body), FakeServer(dict(idle, **{"/question " + OWN: body})) as port:
                self.assertNotIn("hush", oc.server_reason(port, SID))


class RestartIdleTest(unittest.TestCase):
    def ask(self, shot, entry, name="LEARN"):
        with mock.patch.object(fm, "load_roster", return_value={"LEARN": entry}), \
                mock.patch.object(fm, "human_active", return_value=False), \
                mock.patch.object(fm, "_read_screen", return_value=(shot["screen"], shot["cx"], shot["cy"], False)):
            return fm.restart_idle("%1", name) if name else fm.restart_idle("%1")

    def test_an_opencode_desk_needs_both_the_server_and_the_screen(self):
        for ver, s in SCREENS.items():
            for screen, server, want in (("idle", "idle", True), ("idle", "turn", False), ("typed", "idle", False),
                                         ("idle", "permission", False), ("idle", "question", False)):
                with self.subTest(version=ver, screen=screen, server=server), FakeServer(routes(s[server])) as port:
                    self.assertEqual(self.ask(s[screen], {"cli": "opencode", "port": port, "session_id": SID})[0], want)

    def test_every_other_cli_keeps_its_check(self):
        with open(os.path.join(HERE, "fixtures", "wake_screens.json"), encoding="utf-8") as fh:
            shots = {k: v for k, v in json.load(fh).items() if isinstance(v, dict) and {"screen", "cx", "cy"} <= set(v)}
        answers = set()
        with mock.patch.object(oc, "server_reason", side_effect=AssertionError("asked")), \
                mock.patch.object(oc, "box_reason", side_effect=AssertionError("asked")):
            for key, shot in shots.items():
                why = fm.restart_reason(shot["screen"], shot["cx"], shot["cy"])
                want = (False, why) if why else (True, "empty prompt")
                answers.add(want[0])
                for cli in ("claude", "codex", "kiro", "agy", None):
                    with self.subTest(screen=key, cli=cli):
                        self.assertEqual(self.ask(shot, {"cli": cli, "port": 1}), want)
                self.assertEqual(self.ask(shot, {"cli": "opencode", "port": 1}, name=None), want)
        self.assertEqual(answers, {True, False})  # control: the captures cover both answers


class AgySurveyTest(unittest.TestCase):
    """agy's feedback survey on a desk: one 0 (its Skip), then the screen is read again."""

    def setUp(self):
        with open(os.path.join(HERE, "fixtures", "wake_screens.json"), encoding="utf-8") as fh:
            self.empty = json.load(fh)["agy_empty"]
        # the lines a real agy 1.5.25 desk showed in the move to 1.0
        lines = ["  Nothing to report to DECIDE yet; standing by.", " How's the CLI experience so far? Help us improve:",
                 " [1] Good  [2] Fine  [3] Bad  [0] Skip", "? for shortcuts               auto \u00b7 fleet-watch  /agents"]
        self.survey = {"screen": "\n".join(lines), "cx": 0, "cy": 3}

    def ask(self, cli, *shots, human=False, send=None):
        keys = []

        def run(argv, **kw):
            keys.append(argv[-4:])
            if send:
                raise send

        reads = [s if s is None or isinstance(s, tuple) else (s["screen"], s["cx"], s["cy"], False) for s in shots]
        with mock.patch.object(fm, "load_roster", return_value={"WATCH": {"cli": cli}}), \
                mock.patch.object(fm, "human_active", return_value=human), \
                mock.patch.object(fm.time, "sleep"), \
                mock.patch.object(fm.subprocess, "run", side_effect=run), \
                mock.patch.object(fm, "_read_screen", side_effect=reads):
            return fm.restart_idle("%1", "WATCH"), keys

    def quoted(self, draft=False):
        """The survey's two rows in the conversation, agy's input box below them (empty, or with a draft)."""
        e = self.empty
        lines = e["screen"].split("\n")
        top = next(i for i, ln in enumerate(lines) if fm._is_rule(fm._plain(fm.screen_cells(ln)).strip()))
        quote = self.survey["screen"].split("\n")[1:3]
        out = lines[:top] + quote + lines[top:]
        if draft:
            out[e["cy"] + 2] = out[e["cy"] + 2].replace("\x1b[39m ", "\x1b[39m hello0 ", 1)
        return {"screen": "\n".join(out), "cx": e["cx"] + (7 if draft else 0), "cy": e["cy"] + 2}

    def test_the_survey_is_skipped_once_and_the_desk_read_again(self):
        self.assertTrue(fm.agy_survey(self.survey["screen"].split("\n")))
        self.assertFalse(fm.agy_survey(self.empty["screen"].split("\n")))  # control: an empty agy prompt is no survey
        self.assertEqual(self.ask("agy", self.survey, self.empty), ((True, "empty prompt"), [["send-keys", "-t", "%1", "0"]]))

    def test_a_survey_a_narrow_pane_wraps_is_still_the_survey(self):
        wrapped = ["How's the CLI experience so far? Help u", "s improve:", " [1] Good  [2] Fine  [3] Bad  [0] Skip", "", ""]
        self.assertTrue(fm.agy_survey(wrapped))
        self.assertTrue(fm.agy_survey(["How's the CLI experience", "so far? Help us improve:", "[1] Good  [2] Fine  [3] Bad",
                                       " [0] Skip"]))
        self.assertFalse(fm.agy_survey(["[0] Skip", "How's the CLI experience so far?"]))  # control: wrong order

    def test_a_survey_that_stays_is_busy_and_named(self):
        self.assertEqual(self.ask("agy", self.survey, self.survey), ((False, fm.AGY_SURVEY_WHY), [["send-keys", "-t", "%1", "0"]]))

    def test_text_that_quotes_the_survey_above_agys_box_gets_no_key(self):
        shot = self.quoted()
        self.assertFalse(fm.agy_survey(shot["screen"].split("\n")))
        self.assertEqual(self.ask("agy", shot), ((True, "empty prompt"), []))
        (idle, why), keys = self.ask("agy", self.quoted(draft=True))
        self.assertEqual((idle, keys), (False, []))
        self.assertNotEqual(why, fm.AGY_SURVEY_WHY)

    def test_no_key_while_the_human_is_at_the_pane_or_in_copy_mode(self):
        self.assertEqual(self.ask("agy", self.survey, human=True)[1], [])
        copy = (self.survey["screen"], self.survey["cx"], self.survey["cy"], True)
        self.assertEqual(self.ask("agy", copy), ((False, "pane is in copy mode"), []))

    def test_after_the_key_an_unreadable_pane_or_copy_mode_is_named(self):
        self.assertEqual(self.ask("agy", self.survey, None)[0], (False, "could not read pane %1"))
        copy = (self.empty["screen"], self.empty["cx"], self.empty["cy"], True)
        self.assertEqual(self.ask("agy", self.survey, copy)[0], (False, "pane is in copy mode"))

    def test_a_key_tmux_could_not_send_leaves_the_second_read_to_decide(self):
        for err in (OSError("no tmux"), fm.subprocess.TimeoutExpired("tmux", 15)):
            with self.subTest(err=type(err).__name__):
                self.assertEqual(self.ask("agy", self.survey, self.survey, send=err)[0], (False, fm.AGY_SURVEY_WHY))
                self.assertEqual(self.ask("agy", self.survey, self.empty, send=err)[0], (True, "empty prompt"))

    def test_no_key_goes_to_another_cli(self):
        for cli in ("claude", "codex", "kiro", None):
            with self.subTest(cli=cli):
                (idle, _), keys = self.ask(cli, self.survey)
                self.assertEqual((idle, keys), (False, []))


if __name__ == "__main__":
    unittest.main()
