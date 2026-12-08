"""Issue #477: is an OpenCode desk idle for fleet desks restart? lib/fleet_opencode_idle.py on real captures of OpenCode
1.18.18 and 1.19.0 (test/fixtures/opencode_screens.json: the screen, the cursor and the server's answers at that moment),
and fleet_mesh.restart_idle's choice of check by the desk's CLI."""
import http.server
import json
import os
import sys
import threading
import time
import unittest
import urllib.parse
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


def box(shot, **over):
    shot = dict(shot, **over)
    return oc.box_reason([fm.screen_cells(ln) for ln in shot["screen"].split("\n")], shot["cx"], shot["cy"])


class FakeServer:
    """routes: path -> body. A bytes body is sent as it is, a tuple is (status, headers, body), a callable gets the handler.
    A path with ?directory=X is looked up as "path X". A missing path is a 404. asked: the keys in the order they came."""
    def __init__(self, routes, delay=0):
        self.asked = asked = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                time.sleep(delay)
                path, _, query = self.path.partition("?")
                d = urllib.parse.parse_qs(query).get("directory")
                key = path + (" " + d[0] if d else "")
                asked.append(key)
                body = routes.get(key)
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


def routes(shot, where=OWN, children=(), **over):
    """A server in OWN whose answers there are the capture's; the desk's session is from `where`, and children are (id,
    parent, directory). Every other directory is idle."""
    r = {"/session/" + SID: {"id": SID, "directory": where}, "/session/%s/children" % SID: []}
    for cid, parent, d in children:
        r["/session/%s/children" % cid] = []
        r["/session/%s/children" % parent].append({"id": cid, "parentID": parent, "directory": d})
    for d in {where} | {c[2] for c in children}:
        r.update({"/session/status " + d: {}, "/permission " + d: [], "/question " + d: []})
    for d in ("", " " + OWN):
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

    def test_every_directory_of_the_session_and_its_children_counts(self):
        idle = SCREENS["1.19.0"]["idle"]
        kids = [("ses_kid", SID, "/third dir&x=1"), ("ses_grandkid", "ses_kid", "/fourth")]
        with FakeServer(routes(idle, "/old", kids)) as port:
            self.assertIsNone(oc.server_reason(port, SID))  # control: idle everywhere
            self.assertEqual(oc.running_sessions(port, SID), {})
        for d in ("/old", "/third dir&x=1", "/fourth"):
            for path, busy, why in (("/session/status ", TURN, "an OpenCode turn is running"),
                                    ("/permission ", [{"id": "per_1"}], "an OpenCode permission prompt is open"),
                                    ("/question ", [{"id": "que_1"}], "an OpenCode question is open")):
                with self.subTest(directory=d, path=path), FakeServer(dict(routes(idle, "/old", kids), **{path + d: busy})) as port:
                    self.assertEqual(oc.server_reason(port, SID), why)
                    self.assertEqual(oc.running_sessions(port, SID), TURN if busy is TURN else {})
                with self.subTest(directory=d, path=path, unreadable=True), \
                        FakeServer(dict(routes(idle, "/old", kids), **{path + d: None})) as port:
                    self.assertIsNotNone(oc.server_reason(port, SID))
        with FakeServer(routes(idle, "/old", session_status=TURN)) as port:  # the server's own directory still counts
            self.assertEqual(oc.running_sessions(port, SID), TURN)

    def test_the_server_must_know_the_desks_session(self):
        idle = routes(SCREENS["1.19.0"]["idle"])
        for key, body in (("/session/" + SID, None), ("/session/" + SID, {"id": "ses_other", "directory": OWN}),
                          ("/session/" + SID, {"id": SID}), ("/session/" + SID, []), ("/session/%s/children" % SID, None),
                          ("/session/%s/children" % SID, {}), ("/session/%s/children" % SID, [{"id": "ses_kid"}])):
            with self.subTest(key=key, body=body), FakeServer(dict(idle, **{key: body})) as port:
                self.assertIsNotNone(oc.server_reason(port, SID))
                self.assertRaises(oc.ServerError, oc.running_sessions, port, SID)
        other = dict(idle, **{"/session/" + SID: {"id": "ses_other", "directory": OWN}, "/session/ses_other/children": []})
        with FakeServer(other) as port:  # an idle server that is complete, but for another session
            self.assertEqual(oc.server_reason(port, SID), "the OpenCode server does not show this desk's session")
        with FakeServer(idle) as port:
            for sid in (None, "", "ses_other"):
                self.assertIsNotNone(oc.server_reason(port, sid))
            self.assertIsNone(oc.server_reason(port, SID))  # control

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
        for head in (True, False):
            with self.subTest(slow_headers=head), FakeServer(dict(idle, **{"/question": slow(head)})) as port:
                t = time.monotonic()
                self.assertEqual(oc.server_reason(port, SID, timeout=1), "the OpenCode server did not answer in time")
                self.assertLess(time.monotonic() - t, 6)
        with FakeServer(idle, delay=0.3) as port:  # each reply is quick enough, all of them together are not
            self.assertEqual(oc.server_reason(port, SID, timeout=1), "the OpenCode server did not answer in time")
        with mock.patch.object(oc, "MAX_REPLY", 5000), FakeServer(dict(idle, **{"/question": b"[" + b" " * 9000 + b"]"})) as port:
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
            with self.subTest(status=status), FakeServer(dict(idle, **{"/session/status": (status, {}, b"{}")})) as port:
                self.assertEqual(oc.server_reason(port, SID), "the OpenCode server answered with HTTP status %d" % status)

    def test_a_password_is_named_and_no_reply_text_is_repeated(self):
        idle = routes(SCREENS["1.19.0"]["idle"])
        with FakeServer(dict(idle, **{"/session/" + SID: (401, {"WWW-Authenticate": "Basic realm=hush"}, b"hush")})) as port:
            self.assertEqual(oc.server_reason(port, SID), "the OpenCode server needs a password")
        for body in ((500, {}, b"hush"), b"hush", {"hush": 1}):
            with self.subTest(body=body), FakeServer(dict(idle, **{"/question": body})) as port:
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


if __name__ == "__main__":
    unittest.main()
