"""Issue #476: an OpenCode lane gets the full text of a message as a prompt. The line counts as read once the session's
own message log shows the text reached the model; an accepted POST proves nothing. The fake server keeps the log in the
shape a real OpenCode 1.19.0 server returned (GET /session/<id>/message)."""
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402
import no_host_tick  # noqa: E402,F401  (fails early when the helper moves; the tick test below uses its shell twin)
from test_mesh import ROOT, MeshBase, mesh  # noqa: E402


class Session(http.server.BaseHTTPRequestHandler):
    """prompt_async appends a user message; a test then adds the replies the real server would."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if self.server.drop:
            self.send_response(500)
        else:
            self.server.user(body["parts"][0]["text"])
            self.send_response(204)
        self.end_headers()

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        self.server.gets.append(self.path)
        if self.server.broken or url.path != "/session/ses_abc/message":
            self.send_response(500 if self.server.broken else 404)
            self.end_headers()
            return
        limit = int(urllib.parse.parse_qs(url.query).get("limit", ["0"])[0])
        data = json.dumps(self.server.log[-limit:]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class Server(loopback_httpd.ThreadingServer):
    def __init__(self):
        loopback_httpd.ThreadingServer.__init__(self, ("127.0.0.1", 0), Session)
        self.log, self.gets, self.drop, self.broken = [], [], False, False

    def add(self, role, parts, **info):
        mid = "msg_%04d" % (len(self.log) + 1)
        t = {"created": int(time.time() * 1000)}
        if info.pop("completed", False):
            t["completed"] = t["created"] + 1
        self.log.append({"info": dict(info, id=mid, role=role, time=t), "parts": parts})
        return mid

    def user(self, text):
        return self.add("user", [{"type": "text", "text": text}])

    def last_user(self):
        return [m["info"]["id"] for m in self.log if m["info"]["role"] == "user"][-1]

    def reply(self, parent=None, parts=None, **info):
        info.setdefault("completed", True)
        parts = [{"type": "step-start"}, {"type": "text", "text": "noted"}] if parts is None else parts
        return self.add("assistant", parts, parentID=parent or self.last_user(), **info)


TOOL = [{"type": "step-start"}, {"type": "tool", "tool": "fleet_peer_inbox"}]


class OpenCodeRead(MeshBase):
    def setUp(self):
        super().setUp()
        self.oc = Server()
        threading.Thread(target=self.oc.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.oc.server_close)
        self.addCleanup(self.oc.shutdown)
        self.roster["oc"].update(port=self.oc.server_address[1], role="decide", status="live")
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def texts(self, **kw):
        return [m["text"] for m in mesh.read_inbox("oc", **kw)]

    def old(self, name="oc"):
        return mesh.stale_unread(name, time.time() + 3600)

    def test_answered_message_is_read_and_not_shown_again(self):
        mesh.deliver("alpha", "oc", "body one")
        self.assertEqual(mesh.unread_count("oc"), 1, "control: an accepted POST alone is not proof")
        self.assertIsNotNone(self.old(), "control: the alarm still covers it")
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 0)
        self.assertIsNone(self.old())
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.texts(all_msgs=True), ["body one"])

    def test_peer_inbox_in_the_turn_the_message_started(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(parts=TOOL, completed=False)
        self.assertEqual(self.texts(), [])

    def test_failed_turn_stays_unread_until_a_later_request_carries_it(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(parts=[], error={"name": "APIError"})
        self.assertEqual(mesh.unread_count("oc"), 1)
        self.oc.user("typed by hand")
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 0)

    def test_failed_turn_is_shown_by_peer_inbox(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(parts=[], error={"name": "APIError"})
        self.assertEqual(self.texts(), ["body one"])
        self.assertEqual(self.texts(), [])

    def test_one_reply_to_the_last_of_two_queued_messages_reads_both(self):
        self.oc.user("slow")
        self.oc.reply()
        mesh.deliver("alpha", "oc", "mid a")
        mesh.deliver("alpha", "oc", "mid b")
        self.assertEqual(mesh.unread_count("oc"), 2)
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 0)

    def test_reply_to_an_older_prompt_proves_nothing(self):
        first = self.oc.user("slow")
        mesh.deliver("alpha", "oc", "mid a")
        self.oc.reply(parent=first)
        self.assertEqual(mesh.unread_count("oc"), 1)

    def test_queued_message_waits_for_its_prompt_and_the_rest_is_shown_once(self):
        self.oc.user("slow")
        self.oc.reply(parts=TOOL, completed=False)
        mesh.deliver("alpha", "oc", "queued")
        mesh.inbox_note("alpha", "oc", "note only")
        self.assertEqual(self.texts(), ["note only"])
        self.assertEqual(mesh.unread_count("oc"), 1, "the queued line is not read yet")
        self.assertEqual(self.texts(), [])
        self.oc.log[1]["info"]["time"]["completed"] = 1
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 0)
        self.assertEqual(self.texts(), [])

    def test_refused_post_stays_unread_ahead_of_a_read_one(self):
        self.oc.drop = True
        mesh.deliver("alpha", "oc", "lost post")
        self.oc.drop = False
        mesh.deliver("alpha", "oc", "body two")
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 1)
        self.assertEqual(self.texts(), ["lost post"])

    def test_unreadable_log_leaves_it_unread(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply()
        self.oc.broken = True
        self.assertEqual(mesh.unread_count("oc"), 1)
        self.assertEqual(self.texts(), ["body one"])

    def test_odd_log_shapes_never_break_the_inbox(self):
        for i, bad in enumerate(({"time": {"created": "soon"}}, {"id": ["x"]}, {"time": 7, "id": {}})):
            body = "body %d" % i
            mesh.deliver("alpha", "oc", body)
            self.oc.log[-1]["info"].update(bad)
            self.assertEqual(mesh.unread_count("oc"), 1, bad)
            self.assertEqual(self.texts(), [body], bad)
            self.oc.log.clear()

    def test_pointer_text_is_not_the_message(self):
        mesh.inbox_note("alpha", "oc", "the real text")
        mesh.wake("alpha", "oc", "Read peer_inbox for T1", self.roster["oc"])
        self.oc.reply()
        self.assertEqual(self.texts(), ["the real text"])

    def test_an_older_prompt_with_the_same_text_is_not_proof(self):
        self.oc.user("[fleet message from alpha] again")
        self.oc.reply()
        self.oc.log[0]["info"]["time"]["created"] -= 60000
        mesh.inbox_note("alpha", "oc", "again")
        self.assertEqual(self.texts(), ["again"])

    def test_two_lines_with_one_id_are_not_both_read_by_one_proof(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply()
        path = os.path.join(self.state, "inbox", "oc.jsonl")
        with open(path) as f:
            rec = json.loads(f.readline())
        with open(path, "a") as f:
            f.write(json.dumps(dict(rec, text="same id, never posted")) + "\n")
        self.assertIn("same id, never posted", self.texts())

    def test_compaction_between_the_message_and_the_reply(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(parts=[], error={"name": "APIError"})
        self.oc.reply(summary=True)
        self.oc.user("go on")
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 1, "the model saw a summary, not the text")

    def test_message_behind_a_long_turn(self):
        mesh.deliver("alpha", "oc", "body one")
        first = self.oc.last_user()
        for _ in range(150):
            self.oc.reply(parent=first)
        self.assertEqual(mesh.unread_count("oc"), 0)

    def test_other_clis_never_ask_the_server(self):
        mesh.deliver("alpha", "cx", "codex body")
        mesh.deliver("alpha", "cl", "claude body")
        self.assertEqual((mesh.unread_count("cx"), mesh.unread_count("cl")), (1, 1))
        self.assertEqual([m["text"] for m in mesh.read_inbox("cl")], ["claude body"])
        self.assertEqual(self.oc.gets, [])

    def test_a_native_link_still_covers_only_its_own_claude_line(self):
        rec = {"id": "2026-01-01T00:00:00Z-cl-1", "at": "2026-01-01T00:00:00Z", "from": "alpha", "to": "cl"}
        os.makedirs(os.path.join(self.state, "inbox"), exist_ok=True)
        with open(os.path.join(self.state, "inbox", "cl.jsonl"), "w") as f:
            f.write(json.dumps(dict(rec, text="linked", native="pending")) + "\n")
            f.write(json.dumps(dict(rec, text="same id, not linked")) + "\n")
        with open(os.path.join(self.state, "inbox", "cl.native"), "w") as f:
            f.write(rec["id"] + "\n")
        self.assertEqual(mesh.unread_count("cl"), 1)
        self.assertEqual([m["text"] for m in mesh.read_inbox("cl")], ["linked", "same id, not linked"])

    def test_alert_names_the_hook_for_claude_only(self):
        mesh.deliver("alpha", "oc", "body one")
        for name, hook in (("oc", False), ("cl", True)):
            mesh.deliver("alpha", name, "ask")
            mesh.alert_unread(name, mesh.stale_unread(name, time.time() + 3600))
            with open(os.path.join(self.state, "inbox", "ORCHESTRATOR.jsonl")) as f:
                text = json.loads(f.read().splitlines()[-1])["text"]
            self.assertTrue(text.startswith("DECIDE-UNREAD %s " % name), text)
            self.assertEqual("doorbell hook" in text, hook, text)

    def test_tick_counts_it_the_same_way(self):
        self.roster = {"oc": dict(self.roster["oc"], role="worker")}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        mesh.deliver("alpha", "oc", "body one")
        self.assertEqual(self.tick(), "1/1", "control: not answered yet")
        self.oc.reply()
        self.assertEqual(self.tick(), "0/0")

    def tick(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") or k in self.env}
        env.update(FLEET_NAME="", FLEET_TICK_NO_MESH_SCAN="1", FLEET_NO_DESKS="1")
        p = subprocess.run(["bash", "-c", '. "$1/test/no_host_tick.sh"; no_host_tick "$2"; '
                            'exec "$1/bin/fleet" tick --no-hooks', "tick", ROOT, self.tmp], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=60)
        rows = [ln.split() for ln in p.stdout.splitlines()]
        head = [r for r in rows if r[:1] == ["NAME"]]
        row = [r for r in rows if r[:1] == ["oc"]]
        self.assertTrue(head and row, p.stdout)
        return row[0][head[0].index("UNREAD")]


del MeshBase  # its own tests run in test_mesh.py

if __name__ == "__main__":
    unittest.main()
