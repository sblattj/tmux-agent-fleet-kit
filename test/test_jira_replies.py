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
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
import fleet_jira_send as jira  # noqa: E402
import fleet_outbox_replies as replies  # noqa: E402
import http.server  # noqa: E402
from loopback_httpd import ThreadingServer  # noqa: E402
import test_jira_send as rest  # noqa: E402
import test_outbox_jira_issue_and_proof as proof  # noqa: E402

READER = HERE.parent / "lib" / "fleet_jira_replies.py"
FLEET = HERE.parent / "bin" / "fleet"
KEY = "ABC-7"
SITE = "0a1b2c3d-1111-2222-3333-444455556666"
OTHER_SITE = "0a1b2c3d-9999-2222-3333-444455556666"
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
        srv.sent.append((self.requestline, list(self.headers.items())))
        if srv.redirect and srv.redirect[1] in u.path:  # (status, part of the path, where to)
            self.send_response(srv.redirect[0])
            self.send_header("Location", srv.redirect[2] + self.path)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if u.path == "/_edge/tenant_info":
            return self.answer(200, {"cloudId": srv.site})
        if srv.status == 401:  # a server that says the header back
            return self.answer(401, {"errorMessages": [self.headers.get("Authorization")]})
        if u.path.endswith("/myself"):
            return self.answer(srv.status, srv.me)
        q = dict(urllib.parse.parse_qsl(u.query))
        rows = sorted(srv.rows, key=lambda x: x["created"], reverse=True) if srv.ordered else list(srv.rows)
        start, most = int(q.get("startAt", 0)), int(q.get("maxResults", 50))
        srv.pages += 1
        if srv.arriving and srv.pages == 2:  # a comment posted between two pages pushes every row down by one
            rows = [srv.arriving] + rows
        self.answer(srv.status, {"total": len(rows), "startAt": start, "comments": rows[start:start + most]})

    def do_POST(self):  # a reader never writes
        self.server.posts += 1
        self.answer(405, {})


class Reader(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="jira-replies-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.srv = self.serve()
        self.api = "http://127.0.0.1:%d" % self.srv.server_address[1]
        (self.root / "secret").write_text(rest.TOKEN + "\n")
        printer = self.root / "token-printer"
        printer.write_text("#!/bin/sh\nexec cat %s\n" % (self.root / "secret"))
        printer.chmod(0o755)
        self.auth = {"type": "basic", "user": rest.USER, "token": "cmd:%s" % printer}
        self.config = self.root / "outbox.json"
        self.write(deployment="cloud")

    def serve(self):
        srv = ThreadingServer(("127.0.0.1", 0), Pages)
        srv.daemon_threads = True
        srv.rows, srv.me, srv.status, srv.ordered = [], ME, 200, True
        srv.paths, srv.auths, srv.pages, srv.posts = [], set(), 0, 0
        srv.sent, srv.redirect, srv.arriving, srv.site = [], None, None, SITE
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def write(self, named_base=None, **block):
        cfg = {"jira": {"api": self.api, "sender": "mcp", "auth": self.auth, **block}}
        if named_base:
            cfg["replies"] = {"jira": {"command": ["fleet", "outbox", "jira-replies", "--api", named_base, "{thread}",
                                                   "{since}"]}}
        self.config.write_text(json.dumps(cfg))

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
        self.write(named_base=self.api + "/ex/jira/" + SITE + "", deployment="cloud")
        got, _ = self.run_reader("--api", self.api + "/ex/jira/" + SITE + "/", KEY)
        self.assertEqual([m["id"] for m in got["messages"]], ["31"])
        self.assertEqual(sorted(set(self.srv.paths)), ["/_edge/tenant_info", "/ex/jira/" + SITE + "/rest/api/2/myself",
                                                       "/ex/jira/" + SITE + "/rest/api/3/issue/%s/comment" % KEY])
        for args in ((), ("--api", self.api + "/ex/jira/" + SITE)):  # jira.gateway needs no --api, and names one (#1046)
            with self.subTest(args=args):
                del self.srv.paths[:]
                self.write(deployment="cloud", gateway=self.api + "/ex/jira/" + SITE)
                self.assertEqual([m["id"] for m in self.run_reader(*args, KEY)[0]["messages"]], ["31"])
                self.assertEqual({p for p in self.srv.paths if not p.startswith("/ex/jira/" + SITE + "/")}, {"/_edge/tenant_info"})
        self.run_reader("--api", rc=2)
        self.run_reader("--api", "", KEY, rc=2)

    def test_a_base_outbox_json_does_not_name_gets_no_request(self):
        """Only jira.api, jira.gateway or the --api of replies.jira.command is ever sent the token."""
        other = self.serve()
        elsewhere = "http://127.0.0.1:%d" % other.server_address[1]
        self.write(named_base=self.api + "/ex/jira/" + SITE + "", deployment="cloud")
        for bad in (elsewhere, elsewhere + "/ex/jira/" + SITE + "", self.api + "/ex/jira/" + OTHER_SITE + "",
                    "https://jira.example.com/ex", "ftp://example.com/x", self.api + "/x?y=1"):
            with self.subTest(bad=bad):
                self.assertIn(": base: ", self.run_reader("--api", bad, KEY, rc=3)[1])
        self.assertEqual((self.srv.sent, other.sent), ([], []))
        self.run_reader("--api", self.api + "/", KEY)  # jira.api itself needs no naming

    def test_the_gateway_must_be_the_configured_sites_before_the_token_is_resolved(self):
        base = self.api + "/ex/jira/" + SITE
        self.auth = dict(self.auth, token="cmd:/bin/false")  # resolving it would say no-token
        for site, code in ((OTHER_SITE, "wrong-site"), ("not-an-id", "site-unread"), (None, "site-unread")):
            with self.subTest(site=site):
                self.write(named_base=base, deployment="cloud")
                self.srv.site = site
                self.assertIn(": %s: " % code, self.run_reader("--api", base, KEY, rc=3)[1])
        self.write(named_base=self.api + "/proxy", deployment="cloud")
        self.assertIn(": no-gateway: ", self.run_reader("--api", self.api + "/proxy", KEY, rc=3)[1])
        self.assertEqual({line.split()[1] for line, _ in self.srv.sent}, {"/_edge/tenant_info"})
        self.assertNotIn("Authorization", [h for _, headers in self.srv.sent for h, _ in headers])

    def test_only_the_atlassian_gateway_is_a_gateway(self):
        good = "https://api.atlassian.com/ex/jira/" + SITE
        for value in (good, good + "/", "https://API.ATLASSIAN.COM/ex/jira/" + SITE.upper()):
            self.assertEqual(jira.gateway_of(value)[0], "https://api.atlassian.com", value)
            self.assertEqual(jira.gateway_of(value)[2], SITE, value)
        for bad in (None, "", good.replace("https", "http"), good + "/x", good + "?a=1", good + "#a",
                    good.replace(".com", ".com:443"), good.replace("//", "//u@"), good.replace(".com", ".com.example.com"),
                    "https://jira.example.com/ex/jira/" + SITE, "https://api.atlassian.com/ex/jira/..",
                    "https://api.atlassian.com/ex/jira/site-0001", "https://[::1/ex/jira/" + SITE):
            self.assertIsNone(jira.gateway_of(bad), bad)

    def test_the_token_is_in_the_authorization_header_and_nowhere_else(self):
        self.comment(41, 10)
        self.run_reader(KEY)
        self.assertEqual(len(self.srv.sent), 2)
        for line, headers in self.srv.sent:
            self.assertTrue(line.startswith("GET "), line)
            self.assertEqual(dict(headers)["Authorization"], "Basic " + rest.BASIC)
            rest_of_it = line + repr([h for h in headers if h[0] != "Authorization"])
            for secret in (rest.TOKEN, rest.BASIC):
                self.assertNotIn(secret, rest_of_it)
        self.srv.status = 401  # the answer says the header back; run_reader checks that neither stream does
        self.assertIn("http-401", self.run_reader(KEY, rc=3)[1])

    def test_a_redirect_is_not_followed(self):
        other = self.serve()
        where = "http://127.0.0.1:%d" % other.server_address[1]
        self.comment(51, 10)
        for status in (301, 302, 303, 307, 308):
            for part in ("/myself", "/comment"):
                with self.subTest(status=status, part=part):
                    self.srv.redirect = (status, part, where)
                    self.assertIn(": read-failed: ", self.run_reader(KEY, rc=3)[1])
        self.assertEqual(other.sent, [])

    def test_a_date_that_does_not_exist_is_usage(self):
        _, err = self.run_reader(KEY, "2026-13-01T00:00:00Z", rc=2)
        self.assertNotIn("Traceback", err)
        self.comment(61, 10)
        self.srv.rows[0]["created"] = "2026-02-30T00:00:00.000-0600"
        self.assertIn(": malformed: ", self.run_reader(KEY, rc=3)[1])

    def test_a_lone_surrogate_in_a_comment_still_prints(self):
        self.comment(71, 10, body="half \ud800 pair")
        got, _ = self.run_reader(KEY)
        self.assertEqual(got["messages"][0]["text"], "half \ud800 pair")

    def test_a_comment_posted_between_two_pages_is_not_named_twice(self):
        for n in range(70):
            self.comment(3000 + n, 100 + 10 * (70 - n))
        t = jira_time(time.time())
        self.srv.arriving = {"id": "3999", "author": OTHER, "created": t, "updated": t, "body": "late"}
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))  # so it reads the second page
        got, _ = self.run_reader(KEY, since)
        ids = [m["id"] for m in got["messages"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 70)

    def test_reasons_speak_of_a_read(self):
        for status in (400, 401, 403, 404, 413, 418, 429, 500):
            with self.subTest(status=status):
                self.srv.status = status
                err = self.run_reader(KEY, rc=3)[1]
                for word in ("may not comment", "refused the comment", "posted", "sent", "jira jira-replies"):
                    self.assertNotIn(word, err)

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
