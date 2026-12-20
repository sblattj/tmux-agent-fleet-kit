#!/usr/bin/env python3
"""The kit's own replies.jira reader (`fleet outbox jira-replies ISSUE [SINCE]`): an issue's comments in the reply
check's fleet format, so that with jira.sender mcp `sent N` finds a comment the human posted by hand.

A stub Jira answers on a loopback port, with paging. Keys, hosts, accounts and the token are made up.
usage: test_jira_replies.py [unittest args]
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "lib")]
import fleet_outbox_replies as replies  # noqa: E402
import http.server  # noqa: E402
from loopback_httpd import ThreadingServer  # noqa: E402
import test_jira_send as rest  # noqa: E402
import test_outbox_jira_issue_and_proof as proof  # noqa: E402

READER = HERE.parent / "lib" / "fleet_jira_replies.py"
FLEET = HERE.parent / "bin" / "fleet"
KEY = "ABC-7"
ME = {"accountId": "acct-example-0009", "displayName": "Sam Example"}
OTHER = {"accountId": "acct-example-0002", "displayName": "Lee Example"}
NO_TESTS = {n: None for c in (rest.JiraSend,) for n in dir(c) if n.startswith("test_")}


def jira_time(t, hours=-6):
    """A time as Jira Cloud writes it: milliseconds and a -0600 offset."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t + hours * 3600)) + ".123%+03d00" % hours


class Pages(http.server.BaseHTTPRequestHandler):
    """/myself and an issue's comments, newest first, honouring startAt and maxResults (unless told not to)."""

    def log_message(self, *a):
        pass

    def answer(self, status, body):
        out = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        srv = self.server
        u = urllib.parse.urlsplit(self.path)
        srv.paths.append(u.path)
        srv.auths.add(self.headers.get("Authorization"))
        if u.path.endswith("/myself"):
            return self.answer(srv.status, srv.me)
        q = dict(urllib.parse.parse_qsl(u.query))
        rows = sorted(srv.rows, key=lambda x: x["created"], reverse=True) if srv.ordered else list(srv.rows)
        start, most = int(q.get("startAt", 0)), int(q.get("maxResults", 50))
        srv.pages += 1
        self.answer(srv.status, {"total": len(rows), "startAt": start, "comments": rows[start:start + most]})

    def do_POST(self):  # a reader never writes
        self.server.posts += 1
        self.answer(405, {})


class Reader(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="jira-replies-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.srv = ThreadingServer(("127.0.0.1", 0), Pages)
        self.srv.daemon_threads = True
        self.srv.rows, self.srv.me, self.srv.status, self.srv.ordered = [], ME, 200, True
        self.srv.paths, self.srv.auths, self.srv.pages, self.srv.posts = [], set(), 0, 0
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.api = "http://127.0.0.1:%d" % self.srv.server_address[1]
        (self.root / "secret").write_text(rest.TOKEN + "\n")
        printer = self.root / "token-printer"
        printer.write_text("#!/bin/sh\nexec cat %s\n" % (self.root / "secret"))
        printer.chmod(0o755)
        self.auth = {"type": "basic", "user": rest.USER, "token": "cmd:%s" % printer}
        self.config = self.root / "outbox.json"
        self.write(deployment="cloud")

    def write(self, **block):
        self.config.write_text(json.dumps({"jira": {"api": self.api, "sender": "mcp", "auth": self.auth, **block}}))

    def comment(self, cid, ago, author=ME, body="words"):
        t = time.time() - ago
        self.srv.rows.append({"id": str(cid), "author": author, "created": jira_time(t), "updated": jira_time(t),
                              "body": body})

    def run_reader(self, *args, rc=0, via_fleet=False):
        env = {k: v for k, v in os.environ.items() if "TOKEN" not in k.upper()}
        env.update(FLEET_OUTBOX_CONFIG=str(self.config), FLEET_JIRA_SEND_TIMEOUT="5")
        argv = [str(FLEET), "outbox", "jira-replies"] if via_fleet else [sys.executable, str(READER)]
        p = subprocess.run(argv + list(args), env=env, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, rc, p.stderr)
        for text in (p.stdout, p.stderr):
            for secret in (rest.TOKEN, rest.BASIC, "Zq81"):
                self.assertNotIn(secret, text)
        self.assertEqual(self.srv.posts, 0)
        return (json.loads(p.stdout) if rc == 0 else None), p.stderr

    def test_the_fleet_format_with_own_zone_text_and_as_of(self):
        doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hi"}]}]}
        self.comment(11, 300, body=doc)
        self.comment(12, 60, author=OTHER)
        before = int(time.time())
        got, _ = self.run_reader(KEY, via_fleet=True)
        self.assertEqual(got["chat"], KEY)
        self.assertTrue(before - 1 <= replies.when(got["as_of"]) <= time.time() + 1)
        self.assertEqual([(m["id"], m["own"]) for m in got["messages"]], [("12", False), ("11", True)])
        first = got["messages"][1]
        self.assertTrue(first["at"].endswith("Z"))
        self.assertAlmostEqual(replies.when(first["at"]), time.time() - 300, delta=5)
        self.assertEqual(first["text"], doc)
        self.assertEqual(got["messages"][0]["author"], "Lee Example")
        self.assertIn("/rest/api/3/issue/%s/comment" % KEY, self.srv.paths)
        self.assertIn("/rest/api/2/myself", self.srv.paths)
        self.assertEqual(self.srv.auths, {"Basic " + rest.BASIC})

    def test_server_reads_v2_and_knows_its_own_account_by_key(self):
        self.write(deployment="server")
        self.srv.me = {"key": "JIRAUSER1", "name": "sam"}
        self.comment(21, 30, author={"key": "JIRAUSER1", "name": "sam"})
        self.comment(22, 20, author={"key": "JIRAUSER2", "name": "lee"})
        got, _ = self.run_reader(KEY)
        self.assertEqual([(m["id"], m["own"]) for m in got["messages"]], [("22", False), ("21", True)])
        self.assertIn("/rest/api/2/issue/%s/comment" % KEY, self.srv.paths)

    def test_every_comment_since_then_across_pages_and_at_least_the_newest_fifty(self):
        for n in range(130):
            self.comment(1000 + n, 10 * (130 - n))  # 1129 is the newest
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 10 * 80 - 5))
        got, _ = self.run_reader(KEY, since)
        ids = [m["id"] for m in got["messages"]]
        self.assertEqual(ids, [str(1129 - n) for n in range(80)])
        self.assertEqual(self.srv.pages, 2)
        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 25))
        got, _ = self.run_reader(KEY, recent)
        self.assertEqual(len(got["messages"]), 50)
        self.assertEqual(got["messages"][0]["id"], "1129")

    def test_an_order_jira_did_not_keep_is_read_whole_and_sorted(self):
        self.srv.ordered = False
        for n in range(70):
            self.comment(2000 + n, 10 * (70 - n))
        got, _ = self.run_reader(KEY, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 100)))
        self.assertEqual(got["messages"][0]["id"], "2069")
        self.assertEqual(len(got["messages"]), 50)
        self.assertEqual(self.srv.pages, 2)

    def test_what_cannot_be_read_exits_3_with_a_fixed_reason(self):
        for change, code in (({"status": 401}, "http-401"), ({"status": 404}, "http-404"), ({"me": {}}, "read-failed")):
            with self.subTest(change=change):
                self.srv.status, self.srv.me = 200, ME
                for k, v in change.items():
                    setattr(self.srv, k, v)
                _, err = self.run_reader(KEY, rc=3)
                self.assertIn(": %s: " % code, err)
                self.assertEqual(code == "http-401", "fleet auth ask" in err)
        self.srv.status, self.srv.me = 200, ME
        self.srv.rows.append({"id": "9", "author": ME, "created": "2026-01-01T00:00:00", "body": "no zone"})
        self.assertIn("malformed", self.run_reader(KEY, rc=3)[1])

    def test_settings_a_read_cannot_use(self):
        for auth in (None, {"type": "basic", "token": "cmd:/bin/true"}, {"type": "bearer", "token": "env:TOK"}):
            with self.subTest(auth=auth):
                self.config.write_text(json.dumps({"jira": {"api": self.api, "sender": "mcp",
                                                            **({"auth": auth} if auth else {})}}))
                self.assertIn(": settings: ", self.run_reader(KEY, rc=3)[1])
        self.auth = dict(self.auth, token="cmd:/bin/false")
        self.write()
        self.assertIn("no-token", self.run_reader(KEY, rc=3)[1])
        self.assertEqual(self.srv.paths, [])

    def test_usage(self):
        for args in ((), ("abc-1",), (KEY, "2026-01-01T00:00:00"), (KEY, "x", "y")):
            with self.subTest(args=args):
                self.run_reader(*args, rc=2)
        self.assertEqual(self.srv.paths, [])

    def test_a_gateway_base_with_a_path_is_used_for_every_read(self):
        """A scoped Cloud token answers only on the API gateway, whose base carries a path; jira.api stays the site."""
        self.comment(31, 10)
        got, _ = self.run_reader("--api", self.api + "/ex/jira/site-0001/", KEY)
        self.assertEqual([m["id"] for m in got["messages"]], ["31"])
        self.assertEqual(sorted(set(self.srv.paths)), ["/ex/jira/site-0001/rest/api/2/myself",
                                                       "/ex/jira/site-0001/rest/api/3/issue/%s/comment" % KEY])
        for bad in ("ftp://example.com/x", "http://example.com/ex", self.api + "/x?y=1", self.api + "/a b", ""):
            with self.subTest(bad=bad):
                self.run_reader("--api", bad, KEY, rc=2)
        self.run_reader("--api", rc=2)

    def test_the_doctor_line_for_jira_names_the_reader(self):
        line = replies.fix({"path": "outbox.json"}, "jira")
        self.assertIn('"replies": {"jira": {"command": ["fleet", "outbox", "jira-replies", "{thread}", "{since}"]}}', line)


class SentNWithTheKitsReader(type("ReaderBase", (proof.Rest,), dict(NO_TESTS))):
    """jira.sender mcp, which has no read of its own, plus the kit's reader: sent N finds the hand-posted comment."""

    def setUp(self):
        super().setUp()
        cfg = json.loads(self.config.read_text())
        cfg["jira"]["sender"] = "mcp"
        cfg["replies"] = {"jira": {"command": [sys.executable, str(READER), "{thread}", "{since}"]}}
        self.config.write_text(json.dumps(cfg))

    def test_sent_n_settles_a_comment_the_human_posted_by_hand(self):
        self.draft(thread=proof.KEY)
        self.comment()
        self.card("j1")
        self.typed("sent %s" % self.label, run_rc=0)
        row = self.row("j1")
        self.assertEqual((row["state"], row.get("messageId"), row.get("sentProof")), ("sent", "jira-comment:501", "chat"))
        self.assertEqual(self.requests(), [])
        self.assert_no_token()

    def test_someone_elses_comment_still_asks(self):
        self.draft(thread=proof.KEY)
        self.comment(author=proof.OTHER)
        self.card("j1")
        self.typed("sent %s" % self.label, run_rc=3)
        self.assertNotEqual(self.row("j1")["state"], "sent")

    def test_read_check_reads_the_issue(self):
        self.comment()
        out = self.fleet("read-check", "--app", "jira", "--thread", proof.KEY)
        self.assertIn("OK the jira chat can be read: 1 message", out)
        self.assert_no_token(out)


if __name__ == "__main__":
    unittest.main()
