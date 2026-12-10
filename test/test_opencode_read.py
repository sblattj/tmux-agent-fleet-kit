"""Issue #476: an OpenCode lane gets the full text of a message as a prompt. The line counts as read once the session's
own message log shows the text reached the model; an accepted POST proves nothing. The fake server keeps the log in the
shape a real OpenCode 1.19.0 server returned (GET /session/<id>/message)."""
import fcntl
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
from test_mesh import ROOT, MeshBase, mesh  # noqa: E402


class Session(http.server.BaseHTTPRequestHandler):
    """prompt_async appends a user message; a test then adds the replies the real server would."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        if self.path == "/log":  # the idle check's marker: OpenCode writes it to its own log file
            self.server.oclog("message=" + body["message"])
            return self.send(True)
        if self.server.drop:
            self.send_response(500)
        else:
            # every text part, as the real server logs it (issue #554: the wake adds a peer_inbox line as a second part)
            self.server.add("user", [{"type": "text", "text": p["text"]} for p in body["parts"] if p.get("type") == "text"])
            self.send_response(204)
        self.end_headers()

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        self.server.gets.append(self.path)
        if self.server.slow:
            return self.drip()
        if url.path in self.server.extra:
            return self.send(self.server.extra[url.path])
        if self.server.broken or url.path != "/session/ses_abc/message":
            self.send_response(500 if self.server.broken else 404)
            self.end_headers()
            return
        limit = int(urllib.parse.parse_qs(url.query).get("limit", ["0"])[0])
        self.send(self.server.log[-limit:])

    def drip(self):
        """A whole, valid answer, so slowly that only a deadline on the whole read ends it: no recv waits 0.2 s."""
        data = json.dumps(self.server.log).encode()
        head = b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\nX-Pad: " % len(data)
        if self.server.slow == "body":
            self.wfile.write(head + b"\r\n\r\n")
        else:
            self.wfile.write(head)
            data = b"x" * 1000
        try:
            for i in range(len(data)):
                self.wfile.write(data[i:i + 1])
                if self.server.gone.wait(0.1):
                    return
        except OSError:  # the reader hung up, as it should
            pass

    def send(self, doc):
        data = json.dumps(doc).encode()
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
        self.slow, self.extra, self.gone = None, {}, threading.Event()

    def serve_idle_check(self, home):
        """What the idle check reads besides /session/status: the server's directory and its log, which names each directory
        it has loaded. No /api/session/active here: a 404, as from a version without it."""
        self.logfile = os.path.join(home, ".local", "share", "opencode", "log", "opencode.log")
        os.makedirs(os.path.dirname(self.logfile))
        self.extra["/path"] = {"directory": "/work"}
        self.oclog('message="creating instance" directory=/work')

    def oclog(self, rest):
        with open(self.logfile, "a") as f:
            f.write("timestamp=2026-01-01T00:00:00.000Z level=INFO run=abc12345 %s\n" % rest)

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

    def shell(self):
        """A `!` command typed by the human, as 1.18.18 and 1.19.0 log it: no request to the model, no step-start."""
        self.add("user", [{"type": "text", "synthetic": True, "text": "The following tool was executed by the user"}])
        self.reply(parts=[{"type": "tool", "tool": "bash", "state": {"status": "completed", "output": "hi"}}])

    def subtask(self):
        """A /command with `subtask: true` while its subagent runs; the session's own model is asked only after it."""
        self.add("user", [{"type": "subtask", "agent": "general", "prompt": "look around"}])
        self.reply(parts=[{"type": "tool", "tool": "task", "state": {"status": "running"}}], completed=False)


TOOL = [{"type": "step-start"}, {"type": "tool", "tool": "fleet_peer_inbox"}]


class OpenCodeRead(MeshBase):
    def setUp(self):
        super().setUp()
        self.oc = Server()
        threading.Thread(target=self.oc.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.oc.server_close)
        self.addCleanup(self.oc.shutdown)
        self.addCleanup(self.oc.gone.set)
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

    def failed(self, name="APIError"):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(parts=[], error={"name": name})

    def test_a_shell_command_after_a_failed_or_aborted_turn_is_not_proof(self):
        for name in ("APIError", "MessageAbortedError"):
            self.failed(name)
            self.oc.shell()
            self.assertEqual(mesh.unread_count("oc"), 1, name)
            self.assertIsNotNone(self.old(), name)
            self.assertEqual(self.texts(), ["body one"], name)
            self.oc.log.clear()

    def test_a_subtask_is_not_proof_until_the_sessions_own_model_replies(self):
        self.failed()
        self.oc.subtask()
        self.assertEqual(mesh.unread_count("oc"), 1, "the subagent runs; the session's model was not asked")
        self.assertIsNotNone(self.old())
        task = self.oc.log[-1]
        task["info"]["time"]["completed"] = 1
        task["parts"][0]["state"]["status"] = "completed"
        self.assertEqual(mesh.unread_count("oc"), 1)
        self.oc.add("user", [{"type": "text", "synthetic": True, "text": "Summarize the task tool output"}])
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 0)

    def test_shell_command_then_compaction_does_not_lose_the_message(self):
        self.failed()
        self.oc.shell()
        mesh.unread_count("oc")  # a tick between the two would have written the read row
        self.oc.add("user", [{"type": "compaction", "auto": False}])
        self.oc.reply(summary=True)
        self.oc.user("go on")
        self.oc.reply()
        self.assertEqual(self.texts(), ["body one"])

    def test_the_alarm_asks_the_log_itself(self):
        mesh.deliver("alpha", "oc", "body one")
        self.assertIsNotNone(self.old(), "control")
        self.oc.reply()
        self.assertIsNone(self.old(), "nothing else read the log since the reply")

    def test_reasoning_alone_is_model_output(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(parts=[{"type": "step-start"}, {"type": "reasoning", "text": ""}], completed=False)
        self.assertEqual(mesh.unread_count("oc"), 1, "control: no output yet")
        self.oc.log[-1]["parts"][1]["text"] = "let me see"
        self.assertEqual(mesh.unread_count("oc"), 0)

    def test_one_prompt_proves_one_of_two_equal_lines(self):
        mesh.deliver("alpha", "oc", "again")
        self.oc.drop = True
        mesh.deliver("alpha", "oc", "again")
        self.oc.log[-1]["info"]["time"]["created"] += 5000  # both lines are older than the one prompt
        self.oc.reply()
        self.assertEqual(mesh.unread_count("oc"), 1)

    def test_a_queued_message_whose_own_turn_failed_is_shown(self):
        self.oc.user("slow")
        self.oc.reply(parts=TOOL, completed=False)
        mesh.deliver("alpha", "oc", "queued")
        self.assertEqual(self.texts(), [], "control: its prompt is still to come")
        self.oc.reply(parts=[], error={"name": "APIError"})
        self.assertEqual(self.texts(), ["queued"])

    def test_a_turn_that_ended_in_an_error_holds_nothing_back(self):
        self.oc.user("slow")
        self.oc.reply(parts=TOOL, completed=False, error={"name": "APIError"})
        mesh.deliver("alpha", "oc", "body one")
        self.assertEqual(self.texts(), ["body one"])

    def test_a_slow_server_ends_at_the_deadline_and_leaves_it_unread(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply()
        for slow in ("body", "headers"):
            self.oc.slow = slow
            at = time.monotonic()
            self.assertEqual(mesh.unread_count("oc"), 1, slow)
            self.assertLess(time.monotonic() - at, 10, slow)
        self.oc.slow = None
        self.assertEqual(mesh.unread_count("oc"), 0, "control: the same log, read in time")

    def test_a_log_over_the_size_cap_leaves_it_unread(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply(parts=[{"type": "step-start"}, {"type": "text", "text": "x" * 5000}])
        with mock.patch.object(mesh, "OPENCODE_LOG_BYTES", 4000, create=True):
            self.assertEqual(mesh.unread_count("oc"), 1)
        self.assertEqual(mesh.unread_count("oc"), 0, "control: under the real cap")

    def test_a_slower_reader_never_moves_the_cursor_back(self):
        self.oc.user("slow")
        self.oc.reply(parts=TOOL, completed=False)
        mesh.deliver("alpha", "oc", "queued")
        real, inner = mesh.opencode_confirm, []

        def confirm(name):
            held = real(name)
            if not inner:  # the other reader runs to its end while this one still holds the old answer
                inner.append(1)
                self.assertEqual(held, {0}, "control")
                self.oc.log[1]["info"]["time"]["completed"] = 1
                self.oc.reply()
                self.assertEqual(self.texts(), [])
                self.assertEqual(mesh.read_cursor("oc"), 1, "control")
            return held
        with mock.patch.object(mesh, "opencode_confirm", confirm):
            self.texts()
        self.assertEqual(mesh.read_cursor("oc"), 1)

    def test_the_cursor_check_waits_for_the_inbox_lock(self):
        for body in ("one", "two"):
            mesh.inbox_note("alpha", "oc", body)
        with open(os.path.join(self.state, "inbox", "oc.jsonl")) as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            t = threading.Thread(target=mesh._move_cursor, args=("oc", 1))
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive(), "it must wait for the lock")
            mesh._atomic_write(mesh._cursor_path("oc"), "2\n")
        t.join(10)
        self.assertEqual(mesh.read_cursor("oc"), 2)

    def test_a_cursor_past_the_end_of_a_replaced_inbox_is_corrected(self):
        mesh.inbox_note("alpha", "oc", "one")
        mesh._atomic_write(mesh._cursor_path("oc"), "50\n")
        self.texts()
        mesh.inbox_note("alpha", "oc", "two")
        self.assertEqual(self.texts(), ["two"])

    def test_an_acp_lane_is_never_asked(self):
        mesh.deliver("alpha", "oc", "body one")
        self.oc.reply()
        self.roster["oc"]["transport"] = "acp"
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        self.assertEqual(mesh.unread_count("oc"), 1)
        self.assertEqual(self.oc.gets, [])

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

    def test_tick_does_not_park_a_finished_worker_in_the_middle_of_a_turn(self):
        self.roster = {"oc": dict(self.roster["oc"], role="worker")}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        self.oc.serve_idle_check(os.path.join(self.tmp, "nohost-home"))  # tick()'s HOME
        mesh.deliver("alpha", "oc", "one more thing")
        self.oc.reply(parts=TOOL, completed=False)
        self.oc.extra["/session/ses_abc"] = {"id": "ses_abc", "title": "\u2713 goal", "time": {"updated": time.time() * 1000}}
        self.oc.extra["/session/status"] = {"ses_abc": {"type": "busy"}}
        self.assertEqual((self.tick(), self.tick("ACTION")), ("0/0", "-"))
        self.roster["oc"]["pane"] = ""
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        self.assertEqual(self.tick("ACTION"), "-", "its server says busy, whatever tmux shows")
        self.oc.extra["/session/status"] = {}
        self.assertEqual(self.tick("ACTION"), "park", "control: the turn is over")

    def test_a_damaged_row_costs_only_its_own_lane(self):
        good = dict(self.roster["oc"], role="worker")
        live = {"cli": "opencode", "status": "live", "role": "worker"}
        for bad in ("junk", None, [1], dict(live, port=[1], session_id="s"), dict(live, port=1, session_id={"a": 1}),
                    dict(live, port={"a": 1}, session_id=["s"]), dict(live, port="x y", session_id="s"),
                    dict(live, port=1, session_id={}), dict(live, port=[1], session_id={}),
                    dict(live, port=1, session_id=7), dict(live, port=1, sidSince={"a": 1}), dict(live, port=[1], sidSince=5, dir=3),
                    *[dict(live, cli=cli, session_id=sid) for cli in ("claude", "kiro", "agy") for sid in (7, ["s"], {"a": 1})]):
            with open(os.path.join(self.state, "roster.json"), "w") as f:
                json.dump({"BAD": bad, "oc": good}, f)
            with self.subTest(bad=bad):
                self.assertEqual(self.tick(), "0/0")
                p = self.fleet("cleanup")
                self.assertEqual(p.returncode, 0, p.stdout)
                self.assertNotIn("Traceback", p.stdout)

    def test_tick_finds_a_late_session_beside_a_damaged_row(self):
        """The lane that still needs its session id is asked about even when another row is no object."""
        late = dict(self.roster["oc"], role="worker", session_id=None, sidSince=5, pane="%999999")
        for rows in ({"oc": late}, {"AAA": "junk", "oc": late}):
            with open(os.path.join(self.state, "roster.json"), "w") as f:
                json.dump(rows, f)
            with self.subTest(rows=sorted(rows)):
                self.assertIn("oc has no session id", self.fleet("tick", "--no-hooks").stdout)

    def fleet(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") or k in self.env}
        env = no_host_tick(env, self.tmp)
        env.update(FLEET_NAME="", FLEET_TICK_NO_MESH_SCAN="1", FLEET_NO_DESKS="1")
        return subprocess.run([os.path.join(ROOT, "bin", "fleet")] + list(args), env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)

    def tick(self, col="UNREAD"):
        p = self.fleet("tick", "--no-hooks")
        rows = [ln.split() for ln in p.stdout.splitlines()]
        head = [r for r in rows if r[:1] == ["NAME"]]
        row = [r for r in rows if r[:1] == ["oc"]]
        self.assertTrue(head and row, p.stdout)
        return row[0][head[0].index(col)]


del MeshBase  # its own tests run in test_mesh.py

if __name__ == "__main__":
    unittest.main()
