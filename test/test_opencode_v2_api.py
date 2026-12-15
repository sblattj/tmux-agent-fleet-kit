"""Issue #801: on an OpenCode v2 lane, fleet desks restart's idle check and the wake's read proof go through the v2 API
(/api, basic auth). The fake server answers in the shapes a real OpenCode 2.4.5 server returned: the old v1 paths give
an HTML page, /api/session/active lists running sessions, a prompt sent mid-turn waits in /api/session/<id>/inbox, and
/api/session/<id>/message holds user, assistant, idle and compaction items, newest first with order=desc."""
import base64
import http.server
import json
import os
import sys
import threading
import time
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402
from test_mesh import MeshBase, mesh  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_opencode_idle as oc  # noqa: E402

PASSWORD = "test-pass-801"
SID = "ses_abc"
PAGE = b"<!doctype html><html><body>OpenCode</body></html>"


class V2(http.server.BaseHTTPRequestHandler):
    def _authed(self):
        want = "Basic " + base64.b64encode(("opencode:" + PASSWORD).encode()).decode()
        return self.headers.get("Authorization") == want

    def _send(self, doc, status=200):
        data = json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _page(self):
        self.send_response(200)  # what 2.4.5 answers on a v1 path: its web app, not JSON
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)

    def _route(self, method):
        url = urllib.parse.urlsplit(self.path)
        s = self.server
        s.calls.append((method, url.path))
        if not url.path.startswith("/api/"):
            return self._page()
        if not self._authed():
            return self._send({"error": "unauthorized"}, 401)
        if s.broken:
            return self._send({"error": "boom"}, 500)
        p = url.path[len("/api"):]
        base = "/session/" + SID
        if method == "GET" and p == "/session/active":
            return self._send({"data": dict(s.active)})
        if method == "GET" and p == base:
            return self._send({"data": {"id": SID, "title": "lane", "time": {"created": 1}}})
        if method == "GET" and p == base + "/permission":
            return self._send({"data": list(s.permission)})
        if method == "GET" and p == base + "/form":
            return self._send({"data": list(s.form)})
        if method == "GET" and p == base + "/inbox":
            return self._send({"data": list(s.inbox)})
        if method == "GET" and p == base + "/message":
            q = urllib.parse.parse_qs(url.query)
            items = list(reversed(s.items)) if q.get("order", ["asc"])[0] == "desc" else list(s.items)
            limit = int(q.get("limit", ["50"])[0])
            return self._send({"data": items[:limit], "cursor": {"previous": None, "next": None}})
        if method == "POST" and p == base + "/prompt":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            return self._send({"data": s.prompt(body.get("text") or "")})
        return self._send({"error": "not found"}, 404)

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def log_message(self, *a):
        pass


class Server(loopback_httpd.ThreadingServer):
    def __init__(self):
        loopback_httpd.ThreadingServer.__init__(self, ("127.0.0.1", 0), V2)
        self.calls, self.items, self.inbox, self.permission, self.form = [], [], [], [], []
        self.active, self.broken, self.n = {}, False, 0

    def _id(self):
        self.n += 1
        return "msg_%04d" % self.n

    @staticmethod
    def now():
        return int(time.time() * 1000)

    def prompt(self, text):
        """While a turn runs the prompt waits in the inbox (delivery steer), as on 2.4.5; else it is the next user item."""
        item = {"id": self._id(), "sessionID": SID, "time": {"created": self.now()}, "type": "user",
                "payload": {"text": text}, "delivery": "steer"}
        if SID in self.active:
            self.inbox.append(item)
        else:
            self.items.append({"id": item["id"], "text": text, "time": {"created": self.now()}, "type": "user"})
        return item

    def deliver_inbox(self):
        """The running turn takes the waiting prompts: each becomes a user item, its time the delivery time."""
        for it in self.inbox:
            self.items.append({"id": it["id"], "text": it["payload"]["text"], "time": {"created": self.now()},
                               "type": "user"})
        self.inbox.clear()

    def user(self, text):
        self.items.append({"id": self._id(), "text": text, "time": {"created": self.now()}, "type": "user"})

    def reply(self, text="noted", error=None, content=None):
        t = self.now()
        item = {"agent": "build", "content": [{"type": "text", "text": text}] if content is None else content,
                "cost": 0, "finish": "error" if error else "stop", "id": self._id(),
                "model": {"id": "m1", "providerID": "mock"}, "type": "assistant",
                "time": {"created": t, "firstToken": t, "streamed": t, "completed": t}}
        if error:
            item["error"] = {"type": "provider.invalid-request", "message": "bad request", "status": 400}
            item["content"] = [] if content is None else content
        else:
            item["rawFinish"] = "stop"
            item["tokens"] = {"input": 1, "output": 1}
        self.items.append(item)
        self.idle("failed" if error else "succeeded")

    def idle(self, outcome="succeeded"):
        self.items.append({"id": self._id(), "outcome": outcome, "time": {"created": self.now()}, "type": "idle"})

    def compaction(self, status="completed"):
        self.items.append({"type": "compaction", "id": self._id(), "time": {"created": self.now()}, "status": status,
                           "reason": "manual", "cost": 0, "tokens": {"input": 1, "output": 1}})


class V2Base(MeshBase):
    def setUp(self):
        super().setUp()
        self.oc = Server()
        threading.Thread(target=self.oc.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.oc.server_close)
        self.addCleanup(self.oc.shutdown)
        port = self.oc.server_address[1]
        self.roster["oc"].update(port=port, role="decide", status="live", opencodeApi="v2", session_id=SID)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        svc = os.path.join(self.state, "opencode", "oc", "opencode", "service.json")
        os.makedirs(os.path.dirname(svc))
        with open(svc, "w") as f:
            json.dump({"url": "http://127.0.0.1:%d" % port, "password": PASSWORD}, f)
        os.chmod(svc, 0o600)

    def texts(self, **kw):
        return [m["text"] for m in mesh.read_inbox("oc", **kw)]


class V2Confirm(V2Base):
    """The wake posts one joined text (the message, a blank line, the inbox hint); the line is read once a reply after
    that prompt holds model output."""

    def test_wake_goes_to_the_v2_prompt_route(self):
        mesh.deliver("alpha", "oc", "body one")
        self.assertIn(("POST", "/api/session/%s/prompt" % SID), self.oc.calls, "control: the v2 wake posts the prompt")
        self.assertTrue(self.oc.items[-1]["text"].startswith("[fleet message from alpha] body one"))

    def test_answered_message_is_read_and_not_shown_again(self):
        mesh.deliver("alpha", "oc", "body one")
        self.assertEqual(mesh.unread_count("oc"), 1, "control: an accepted POST alone is not proof")
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 0)
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.texts(all_msgs=True), ["body one"])

    def test_a_text_with_blank_lines_is_found(self):
        mesh.deliver("alpha", "oc", "line one\n\nline two")
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 0)

    def test_failed_turn_stays_unread_and_is_shown(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(error=True)
        self.assertEqual(mesh.unread_count("oc"), 1)
        self.assertEqual(self.texts(), ["body one"])

    def test_a_later_reply_proves_an_earlier_failed_prompt(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(error=True)
        self.oc.user("typed by hand")
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 0)

    def test_a_prompt_in_the_inbox_of_a_running_turn_is_held(self):
        self.oc.user("slow")
        self.oc.active[SID] = {"type": "running"}
        mesh.deliver("alpha", "oc", "queued")
        self.assertEqual(len(self.oc.inbox), 1, "control: the prompt waits in the v2 inbox")
        mesh.inbox_note("alpha", "oc", "note only")
        self.assertEqual(self.texts(), ["note only"])
        self.assertEqual(mesh.unread_count("oc"), 1, "the queued line is not read yet")
        self.oc.deliver_inbox()
        self.assertEqual(self.texts(), [], "delivered to the running turn, no output yet: still held")
        self.oc.reply()
        self.oc.active.clear()
        self.assertEqual(mesh.unread_count("oc"), 0)
        self.assertEqual(self.texts(), [])

    def test_a_prompt_left_in_the_inbox_of_an_ended_turn_is_shown(self):
        self.oc.active[SID] = {"type": "running"}
        mesh.deliver("alpha", "oc", "queued")
        self.oc.active.clear()
        self.assertEqual(self.texts(), ["queued"])

    def test_a_compaction_ends_what_a_later_reply_proves(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(error=True)
        self.oc.compaction()
        self.oc.user("typed by hand")
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 1, "after a compaction a reply does not carry the texts before it")

    def test_a_server_error_leaves_it_unread(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply()
        self.oc.broken = True
        self.assertEqual(mesh.unread_count("oc"), 1)
        self.oc.broken = False
        self.assertEqual(mesh.unread_count("oc"), 0, "control: the same log, read")

    def test_never_reads_a_v1_path(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply()
        mesh.unread_count("oc")
        self.assertEqual([c for c in self.oc.calls if not c[1].startswith("/api/")], [])


class V2Idle(V2Base):
    """fleet desks restart: the server half of restart_idle. The screen half is stubbed out here (no pane), so an idle
    server reaches it and reports the pane it could not read."""

    def why(self):
        with mock.patch.object(mesh, "human_active", return_value=False), \
                mock.patch.object(mesh, "_read_screen", return_value=None):
            return mesh.restart_idle("%2", "oc")

    def test_idle_server_passes_to_the_screen(self):
        self.oc.user("hi")
        self.oc.reply()
        self.assertEqual(self.why(), (False, "could not read pane %2"))

    def test_a_session_the_server_lacks_is_not_ours(self):
        """live 2.4.5 answers 404 for a session it doesn't have: that server is not this desk's"""
        rows = json.load(open(os.path.join(self.state, "roster.json")))
        rows["oc"]["session_id"] = "ses_gone"
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(rows, f)
        self.assertEqual(self.why(), (False, oc.NOT_OURS))

    def test_a_running_turn_is_busy(self):
        self.oc.active["ses_child"] = {"type": "running"}
        self.assertEqual(self.why(), (False, "an OpenCode turn is running"))

    def test_a_permission_prompt_is_busy(self):
        self.oc.permission.append({"id": "per_1", "sessionID": SID, "action": "shell", "resources": ["echo hi"]})
        self.assertEqual(self.why(), (False, "an OpenCode permission prompt is open"))

    def test_a_form_is_busy(self):
        self.oc.form.append({"id": "frm_1", "sessionID": SID})
        self.assertEqual(self.why(), (False, "an OpenCode question is open"))

    def test_a_waiting_prompt_is_busy(self):
        self.oc.inbox.append({"id": "msg_9", "sessionID": SID, "time": {"created": 1}, "type": "user",
                              "payload": {"text": "x"}, "delivery": "steer"})
        self.assertEqual(self.why(), (False, "a prompt waits in the OpenCode session's inbox"))

    def test_a_server_error_is_busy(self):
        self.oc.broken = True
        idle, why = self.why()
        self.assertFalse(idle)
        self.assertNotEqual(why, "could not read pane %2")

    def test_wrong_password_is_busy(self):
        svc = os.path.join(self.state, "opencode", "oc", "opencode", "service.json")
        with open(svc) as f:
            doc = json.load(f)
        doc["password"] = "wrong"
        with open(svc, "w") as f:
            json.dump(doc, f)
        idle, why = self.why()
        self.assertFalse(idle)
        self.assertNotEqual(why, "could not read pane %2")

    def test_v1_desk_still_takes_the_v1_check(self):
        """A v1 row still goes to the v1 reads (its server has no /api), so it is not judged by the v2 routes."""
        with mock.patch.object(oc, "server_reason", return_value="v1 check") as v1:
            self.roster["oc"].pop("opencodeApi")
            with open(os.path.join(self.state, "roster.json"), "w") as f:
                json.dump(self.roster, f)
            self.assertEqual(self.why(), (False, "v1 check"))
            v1.assert_called_once()


if __name__ == "__main__":
    import unittest
    unittest.main()
