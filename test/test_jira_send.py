#!/usr/bin/env python3
"""The outbox's own Jira sender (issue #709): an approved draft becomes one comment on its issue.

A stub Jira server runs in this process on a loopback port the system picks. The token comes from a `cmd:` reference to a
scratch script, the way AUTH would leave it, so the tests can look for it everywhere it must not be: argv, the sender's
environment, the outbox's files and logs, and what the commands print. Keys, hosts and names are made up.
usage: test_jira_send.py [unittest args]
"""
import base64
import http.server
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "lib")]
import outbox_living_base as living  # noqa: E402
from loopback_httpd import ThreadingServer  # no reverse DNS lookup at bind (#367, #727)  # noqa: E402

TOKEN = "tok-Zq81-jira-4242-made-up"
USER = "me@example.com"
BASIC = base64.b64encode(("%s:%s" % (USER, TOKEN)).encode()).decode()
KEY = "ABC-12"
SAM = "Sam Example=accountid:acct-example-0001"  # made-up people and accountIds (#945)
SAM_ID, OTHER_ID = "acct-example-0001", "557058:00000000-0000-0000-0000-000000000001"
BY_ID = re.compile(r"/rest/api/([23])/issue/([^/?]+)/comment/([0-9]+)")


class Stub(http.server.BaseHTTPRequestHandler):
    """The Jira comment endpoint. self.server.mode says what it answers; every request is kept."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        """The issue's comments, newest first: the reply check's read (#890). Kept apart from the posts. A GET of one
        comment by its id is the sender's read-back (#945): it answers the last posted body unless told otherwise."""
        srv = self.server
        if BY_ID.fullmatch(self.path):
            return self.read_back()
        srv.reads.append({"path": self.path, "auth": self.headers.get("Authorization")})
        rows = srv.comments
        out = json.dumps({"total": len(rows), "comments": rows} if srv.read_status == 200 else {}).encode()
        self.send_response(srv.read_status)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def read_back(self):
        srv = self.server
        srv.readbacks.append({"path": self.path, "auth": self.headers.get("Authorization")})
        how = srv.readback
        if how.get("reset"):
            self.connection.close()
            return
        posted = json.loads(srv.requests[-1]["body"])["body"] if srv.requests else None
        out = json.dumps({"id": BY_ID.fullmatch(self.path).group(3), "body": how.get("body", posted)}).encode()
        self.send_response(how.get("status", 200))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_POST(self):
        srv = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        srv.requests.append({"path": self.path, "auth": self.headers.get("Authorization"),
                             "type": self.headers.get("Content-Type"), "body": body.decode("utf-8")})
        srv.arrived.set()
        mode = srv.mode
        if mode.get("hold"):
            srv.release.wait(30)
        if mode.get("sleep"):
            time.sleep(mode["sleep"])
        status = mode.get("status", 201)
        out = mode.get("raw")
        if out is None:
            out = json.dumps({"id": "10077", "body": "echo"} if status < 300 else
                             {"errorMessages": ["private server text Zq81"]}).encode()
        self.send_response(status)
        if mode.get("location"):
            self.send_header("Location", mode["location"])
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        try:
            self.wfile.write(out)
        except OSError:
            pass


class JiraSend(living.LivingBase):
    def setUp(self):
        super().setUp()
        self.srv = ThreadingServer(("127.0.0.1", 0), Stub)
        self.srv.daemon_threads = True
        self.srv.requests, self.srv.mode = [], {}
        self.srv.reads, self.srv.comments, self.srv.read_status = [], [], 200
        self.srv.readbacks, self.srv.readback = [], {}  # the sender's read-back of its own comment (#945)
        self.srv.arrived, self.srv.release = threading.Event(), threading.Event()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.release.set)
        self.api = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.secret = self.root / "secret"
        self.secret.write_text(TOKEN + "\n")
        self.printer = self.root / "token-printer"
        self.printer.write_text("#!/bin/sh\nexec cat %s\n" % self.secret)
        self.printer.chmod(0o755)
        self.env.update(FLEET_JIRA_SEND_TIMEOUT="2", FLEET_NAME="OUTBOX")
        self.jira()

    def jira(self, switch=True, enabled=True, builtin=("jira",), auth=None, api=None, deployment=None, **top):
        run = [sys.executable, str(self.root / "adapter.py")]
        cfg = {"switches": {"teams": True, "jira": switch}, "copy": {"command": run + ["copy", "{body_file}"]},
               "send": {"enabled": enabled, "apps": [], "builtin": list(builtin)},
               "jira": {"api": api or self.api,
                        "auth": auth or {"type": "basic", "user": USER, "token": "cmd:%s" % self.printer}}}
        if deployment:
            cfg["jira"]["deployment"] = deployment
        cfg.update(top)
        self.config.write_text(json.dumps(cfg))

    def ready(self, mid="j1", text="The fix is in [PR 7](https://example.com/pr/7).\n", key=KEY, extra=(), **kw):
        self.add(mid, text, *extra, app="jira", thread=key, chat="Issue " + key, **kw)
        self.fleet("verify", mid)

    def go(self, mid="j1", rc=0, **kw):
        self.ready(mid, **kw)
        self.approve(mid)
        return self.send(mid, rc=rc)

    def requests(self):
        return list(self.srv.requests)

    def state_of(self, mid="j1"):
        return self.row(mid)["state"]

    def auth_asks(self):
        p = subprocess.run([living.FLEET, "auth", "log", "--json"], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=60)
        rows = json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip().startswith("[") else []
        return [r for r in rows if r.get("event") == "requested"]

    def everything_written(self):
        """Every byte under the scratch state: ledger, logs, approvals, inboxes, the auth log."""
        out = []
        for path in self.state.rglob("*"):
            if path.is_file():
                out.append(path.read_bytes().decode("utf-8", "replace"))
        return "\n".join(out)

    def assert_no_token(self, *texts):
        for text in texts + (self.everything_written(),):
            for secret in (TOKEN, BASIC, "Zq81"):
                self.assertNotIn(secret, text)

    # ---- off by default

    def test_off_by_default_nothing_goes_out(self):
        for n, case in enumerate(({"switch": False}, {"enabled": False}, {"builtin": ("messages",)})):
            with self.subTest(case=case):
                self.jira(**case)
                mid = "off%d" % n
                self.ready(mid, key="ABC-3%d" % n)
                card = self.preview(mid)
                self.assertEqual(card["delivery"]["way"], "copy", card)
                self.send(mid, rc=1)
                self.assertEqual(self.requests(), [])
        self.jira()
        self.config.write_text(json.dumps({k: v for k, v in json.loads(self.config.read_text()).items()
                                           if k != "switches"}))
        self.assertIn("switches.jira", json.dumps(json.loads(self.fleet("switches", "--json"))))
        self.assertEqual(self.requests(), [])

    def test_switches_names_the_missing_setting(self):
        self.jira(switch=False)
        rows = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
        self.assertEqual(rows["jira"]["way"], "copy")
        self.assertIn("switches.jira", rows["jira"]["reason"])
        self.jira()
        rows = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
        self.assertEqual(rows["jira"]["way"], "send", rows["jira"])
        for bad in ({"token": "env:JIRA_TOKEN"}, {"token": TOKEN}, {"type": "basic", "token": "cmd:x"}):
            self.jira(auth=bad)
            rows = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
            self.assertEqual(rows["jira"]["way"], "copy", bad)
        self.jira(api="http://jira.example.com")  # plain http off this machine
        rows = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
        self.assertEqual(rows["jira"]["way"], "copy")

    # ---- sent once

    def test_an_approved_draft_posts_one_comment_with_the_converted_body(self):
        out = self.go()
        self.assertIn("OK sent j1 (message jira-comment:10077)", out)
        reqs = self.requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["path"], "/rest/api/2/issue/%s/comment" % KEY)
        self.assertEqual(reqs[0]["auth"], "Basic " + BASIC)
        self.assertEqual(json.loads(reqs[0]["body"]), {"body": "The fix is in [PR 7|https://example.com/pr/7]."})
        self.assertEqual((self.state_of(), self.row("j1")["messageId"]), ("sent", "jira-comment:10077"))
        self.assertEqual(list(self.odir.glob("send-*")), [])
        self.assert_no_token(out)

    def test_a_resend_of_the_same_card_is_refused(self):
        self.go()
        again = self.send("j1", rc=1)
        self.assertEqual(len(self.requests()), 1, again)
        self.assertEqual(self.state_of(), "sent")

    def test_the_card_names_the_issue_and_host(self):
        self.ready()
        card, number = self.card("j1")
        self.assertIn("Goes to: Jira issue %s on 127.0.0.1" % KEY, card)
        self.assertEqual(self.requests(), [])

    def test_bearer_token(self):
        self.jira(auth={"type": "bearer", "token": "cmd:%s" % self.printer})
        self.go()
        self.assertEqual(self.requests()[0]["auth"], "Bearer " + TOKEN)

    def test_another_host_needs_a_new_card(self):
        self.ready()
        self.approve("j1")
        self.jira(api="http://localhost:%d" % self.srv.server_address[1])
        self.send("j1", rc=None)
        self.assertEqual(self.requests(), [])
        self.assertNotEqual(self.state_of(), "sent")

    # ---- unclear, never retried

    def test_a_timeout_is_unclear_and_never_retried(self):
        self.srv.mode = {"sleep": 4}
        out = self.go()
        self.assertIn("delivery unclear", out)
        self.assertEqual(self.state_of(), "delivery-unclear")
        self.assertEqual(len(self.requests()), 1)
        self.send("j1", rc=1)
        self.tick()
        time.sleep(0)  # nothing to wait for: a retry would be a second request now
        self.assertEqual(len(self.requests()), 1)
        self.assert_no_token(out)

    def test_a_5xx_or_a_3xx_or_no_comment_id_is_unclear(self):
        for n, mode in enumerate(({"status": 500}, {"status": 302, "location": "https://elsewhere.example.com/"},
                                  {"status": 201, "raw": b"<html>sign in</html>"}, {"status": 200, "raw": b"{}"})):
            with self.subTest(mode=mode):
                self.srv.mode = mode
                mid = "u%d" % n
                self.go(mid, key="ABC-2%d" % n)  # one issue each: a second draft for an unclear issue is asked about
                self.assertEqual(self.state_of(mid), "delivery-unclear")
                self.assertEqual(len(self.requests()), n + 1)  # one request, never followed or retried

    def test_a_reset_after_the_request_is_unclear(self):
        class Reset(Stub):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.server.requests.append({"path": self.path})
                self.connection.close()
        self.srv.RequestHandlerClass = Reset
        self.go()
        self.assertEqual(self.state_of(), "delivery-unclear")
        self.assertEqual(len(self.requests()), 1)

    # ---- not sent, with the reason

    def test_401_and_404_fail_with_their_reasons(self):
        for status, words, asks in ((401, "Jira refused the token (401)", 1), (404, "Jira has no issue with that key", 0)):
            with self.subTest(status=status):
                self.srv.mode = {"status": status}
                mid = "f%d" % status
                before = len(self.auth_asks())
                out = self.go(mid, rc=1)
                self.assertIn(words, out)
                self.assertIn("not sent", out)
                self.assertNotIn("private server text", out)
                self.assertEqual(self.state_of(mid), "verified")
                self.assertEqual(len(self.auth_asks()) - before, asks)
                self.assert_no_token(out)
        asks = self.auth_asks()
        self.assertTrue(asks and "jira.auth.token" in asks[-1]["what"] and "127.0.0.1" not in asks[-1]["what"], asks)

    def test_a_404_keeps_one_retry_then_needs_a_new_card(self):
        self.srv.mode = {"status": 404}
        self.go(rc=1)
        self.srv.mode = {}
        self.send("j1")
        self.assertEqual(self.state_of(), "sent")
        self.assertEqual(len(self.requests()), 2)

    def test_a_missing_token_sends_nothing_and_asks_auth(self):
        self.ready()
        self.approve("j1")
        self.secret.unlink()
        out = self.send("j1", rc=1)  # the reply check needs the token too, and finds out first (#890)
        self.assertIn("the Jira token didn't resolve", out)
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.state_of(), "verified")
        self.assertEqual(len(self.auth_asks()), 1)

    def test_a_server_that_isnt_there_sends_nothing(self):
        self.ready()
        self.approve("j1")
        self.srv.shutdown()
        self.srv.server_close()
        out = self.send("j1", rc=1)
        self.assertIn("couldn't be reached", out)
        self.assertEqual(self.state_of(), "verified")

    def test_attachments_and_a_bad_key_go_by_copy(self):
        self.ready("k1", key="not a key")
        self.assertEqual(self.preview("k1")["delivery"]["way"], "copy")
        att = self.root / "a.txt"
        att.write_text("x")
        self.ready("k2", key="ABC-13", extra=("--attachment", str(att)))
        self.assertEqual(self.preview("k2")["delivery"]["way"], "copy")
        self.assertEqual(self.requests(), [])

    # ---- the token never leaks

    def test_the_token_is_never_in_argv_environment_logs_or_files(self):
        self.srv.mode = {"hold": True}
        self.ready()
        self.approve("j1")
        p = subprocess.Popen(self.argv("send", "j1", desk="outbox"), env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, encoding="utf-8")
        try:
            self.assertTrue(self.srv.arrived.wait(60), "the request never came")
            ps = subprocess.run(["ps", "-eww", "-o", "pid=,args="], stdout=subprocess.PIPE, encoding="utf-8").stdout
            sender = [line for line in ps.splitlines() if "fleet_jira_send" in line]
            self.assertTrue(sender, "the sender wasn't running while the request was held: the check proves nothing")
            environ = ""
            pid = sender[0].split()[0]
            if os.path.exists("/proc/%s/environ" % pid):
                with open("/proc/%s/environ" % pid, "rb") as f:
                    environ = f.read().decode("utf-8", "replace")
            self.assertEqual(self.requests()[0]["auth"], "Basic " + BASIC)  # control: the token was used
        finally:
            self.srv.release.set()
            out = p.communicate(timeout=90)[0]
        self.assertEqual(p.returncode, 0, out)
        self.assert_no_token(ps, environ, out, self.fleet("log", "--json"), self.fleet("status"))

    # ---- read back by the comment's id (#945)

    def test_a_sent_comment_is_read_back_by_its_id(self):
        out = self.go()
        self.assertIn("OK sent j1 (message jira-comment:10077)", out)
        self.assertEqual(len(self.requests()), 1)
        self.assertEqual(self.srv.readbacks, [{"path": "/rest/api/2/issue/%s/comment/10077" % KEY,
                                               "auth": "Basic " + BASIC}])
        self.assertIsNone(self.row("j1").get("flag"))
        self.assertEqual(self.row("j1").get("sentProof"), "readback")  # the match is recorded (#945)
        # control: a comment that reads back other words is sent and flagged, and never posted again
        self.srv.readback = {"body": "Something else entirely."}
        out = self.go("j2", key="ABC-13")
        self.assertIn("unverified", out)
        self.assertIn("differs", out)
        row = self.row("j2")
        self.assertEqual(row["state"], "sent")
        self.assertTrue(row["flag"].startswith("sent-unverified: "), row)
        self.assertNotIn("sentProof", row)
        self.assertEqual(len(self.requests()), 2)
        self.send("j2", rc=1)
        self.assertEqual(len(self.requests()), 2)
        self.assert_no_token(out)

    def test_a_read_back_that_fails_leaves_it_sent_unverified(self):
        for n, how in enumerate(({"status": 500}, {"reset": True}, {"status": 404})):
            with self.subTest(how=how):
                self.srv.readback = how
                mid = "b%d" % n
                out = self.go(mid, key="ABC-3%d" % n)  # exit 0: posted, whatever the read-back did
                self.assertIn("could not be read back", out)
                row = self.row(mid)
                self.assertEqual((row["state"], row["messageId"]), ("sent", "jira-comment:10077"))
                self.assertTrue(row["flag"].startswith("sent-unverified: "), row)
                self.assertEqual((len(self.requests()), len(self.srv.readbacks)), (n + 1, n + 1))
                self.send(mid, rc=1)
                self.assertEqual(len(self.requests()), n + 1)  # never posted again

    # ---- @mentions by accountId on Cloud (#945)

    MENTIONED = "Thanks @Sam, the fix is in [PR 7](https://example.com/pr/7).\n"

    def cloud_draft(self, mid="m1", text=MENTIONED, mentions=(SAM,), key=KEY):
        self.jira(deployment="cloud")
        self.ready(mid, text=text, key=key, extra=[w for m in mentions for w in ("--mention", m)])

    @staticmethod
    def nodes(doc):
        out = [doc]
        for child in doc.get("content") or []:
            out += JiraSend.nodes(child)
        return out

    def test_cloud_posts_adf_with_a_real_mention_and_reads_it_back(self):
        self.cloud_draft()
        self.approve("m1")
        out = self.send("m1")
        self.assertIn("OK sent m1 (message jira-comment:10077)", out)
        reqs = self.requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["path"], "/rest/api/3/issue/%s/comment" % KEY)
        doc = json.loads(reqs[0]["body"])["body"]
        self.assertEqual((doc["type"], doc["version"]), ("doc", 1))
        nodes = self.nodes(doc)
        self.assertEqual([n["attrs"] for n in nodes if n["type"] == "mention"], [{"id": SAM_ID, "text": "@Sam Example"}])
        self.assertIn({"type": "link", "attrs": {"href": "https://example.com/pr/7"}},
                      [m for n in nodes for m in n.get("marks") or []])
        self.assertFalse([n for n in nodes if n["type"] == "text" and "@Sam" in n["text"]])  # not plain text
        self.assertNotIn("[~", reqs[0]["body"])
        self.assertNotIn("\\\\[", reqs[0]["body"])
        self.assertEqual(self.srv.readbacks, [{"path": "/rest/api/3/issue/%s/comment/10077" % KEY,
                                               "auth": "Basic " + BASIC}])
        self.assertEqual((self.row("m1")["state"], self.row("m1").get("flag")), ("sent", None))
        # control: the comment reads back with a mention of another account: sent, flagged, one post only
        self.srv.readback = {"body": json.loads(json.dumps(doc).replace(SAM_ID, OTHER_ID))}
        self.cloud_draft("m2", key="ABC-14")
        self.approve("m2")
        out = self.send("m2")
        self.assertIn("unverified", out)
        self.assertIn("differs", out)
        self.assertTrue(self.row("m2")["flag"].startswith("sent-unverified: "))
        self.assertEqual(len(self.requests()), 2)
        self.send("m2", rc=1)
        self.assertEqual(len(self.requests()), 2)

    def test_an_at_name_no_mention_covers_is_refused_and_nothing_is_posted(self):
        self.jira(deployment="cloud")
        added = self.add("c1", "Thanks @Pat, see the fix.\n", "--mention", SAM, app="jira", thread=KEY,
                         chat="Issue " + KEY)
        self.assertIn("WARN c1", added)
        self.assertIn("no --mention covers", added)
        self.fleet("verify", "c1")
        self.approve("c1")
        out = self.send("c1", rc=1)
        self.assertIn("not sent", out)
        self.assertIn("no --mention covers", out)
        self.cloud_draft("u1", text="Thanks all.\n", key="ABC-15")  # a mention the text never uses
        self.approve("u1")
        self.assertIn("never @mentions", self.send("u1", rc=1))
        self.jira()  # Server: a plain @Name with no mention is refused too
        self.ready("p1", text="Thanks @Pat.\n", key="ABC-16")
        self.approve("p1")
        self.assertIn("no --mention covers", self.send("p1", rc=1))
        self.assertEqual(self.requests(), [])
        # control: code is not a mention, and the same draft with the mention covered goes out
        self.cloud_draft("k1", text="Thanks @Sam, run `@Pat` again.\n", key="ABC-17")
        self.approve("k1")
        self.send("k1")
        self.assertEqual(len(self.requests()), 1)

    def test_a_teams_draft_keeps_its_own_mention_warning(self):
        added = self.add("t1", "Thanks @Pat.\n")
        self.assertIn("so a Teams stage refuses it", added)
        self.assertNotIn("Jira sender", added)
        self.assertNotIn("mentions", self.row("t1"))
        self.add("t2", "Thanks @Pat.\n", "--mention", "Pat Example", chat="Pat 2", thread="t-2")
        self.assertEqual(self.row("t2")["mentions"], ["Pat Example"])  # a plain full name, as before

    def test_mentions_on_server_or_malformed_go_by_copy(self):
        self.jira()  # 127.0.0.1 is not *.atlassian.net, so Server: no accountIds there
        self.ready("s1", text="Thanks @Sam.\n", extra=("--mention", SAM))
        card = self.preview("s1")
        self.assertEqual(card["delivery"]["way"], "copy", card)
        self.assertIn("only Cloud takes an @mention", card["delivery"]["reason"])
        out = self.add("x1", "Hi @Sam.\n", "--mention", "Sam Example=accountid:bad id!", app="jira", thread="ABC-18",
                       chat="Issue ABC-18", rc=None)
        self.assertIn("a Jira mention is", out)
        self.assertNotIn("x1", self.ledger())
        self.jira(deployment="cloud")  # control: the same draft on Cloud is sent
        self.assertEqual(self.preview("s1")["delivery"]["way"], "send")
        self.assertEqual(self.requests(), [])

    def test_changed_mentions_need_a_new_card(self):
        self.cloud_draft("b1")
        self.approve("b1")
        self.add("b1", self.MENTIONED, "--mention", "Sam Example=accountid:%s" % OTHER_ID, app="jira", thread=KEY,
                 chat="Issue " + KEY)
        self.send("b1", rc=1)
        self.fleet("verify", "b1")
        self.assertIn("draft changed", self.send("b1", rc=1))
        self.assertEqual(self.requests(), [])

    def test_load_refuses_mentions_the_approval_row_does_not_bind(self):
        """#945: the snapshot's mentions must be the ones the spent approval row names; a changed list is not sent."""
        import fcntl
        import hashlib
        import fleet_jira_send as j
        body = self.MENTIONED.encode("utf-8")
        ap = {"approval": "ap-example-1", "id": "l1", "fingerprint": "fp-example", "app": "jira", "threadId": KEY,
              "chatId": "Issue " + KEY, "bodyHash": hashlib.sha256(body).hexdigest(), "mentions": [SAM]}
        for n, (row_mentions, refused) in enumerate((([SAM], False), ([], True), (None, True),
                                                      (["Sam Example=accountid:%s" % OTHER_ID], True))):
            with self.subTest(row_mentions=row_mentions):
                folder = self.root / ("load-%d" % n) / "snap"
                folder.mkdir(parents=True)
                (folder / "body").write_bytes(body)
                (folder / "approval.json").write_text(json.dumps(ap))
                row = dict(ap, used=True)
                if row_mentions is None:
                    row.pop("mentions")
                else:
                    row["mentions"] = row_mentions
                (folder.parent / "approvals.jsonl").write_text(json.dumps(row) + "\n")
                with open(folder / ".lease", "wb") as lease:  # the outbox holds the lease while the sender runs
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if refused:
                        with self.assertRaises(j.NotSent) as got:
                            j.load(str(folder / "approval.json"), with_mentions=True)
                        self.assertEqual(str(got.exception.args[0]), "not-approved")
                    else:  # control: the same mentions load
                        self.assertEqual(j.load(str(folder / "approval.json"), with_mentions=True)[1:],
                                         (self.MENTIONED, KEY, "Issue " + KEY, [SAM]))

    def test_mention_aware_same_text(self):
        import fleet_jira_send as j
        mentions = [SAM]
        text = self.MENTIONED
        doc = j.to_adf(text, j.jira_mentions(mentions))
        wiki = "Thanks [~accountid:%s], the fix is in [PR 7|https://example.com/pr/7]." % SAM_ID
        for readback in (doc, json.dumps(doc), wiki,
                         json.loads(json.dumps(doc).replace("@Sam Example", "@Sam E."))):  # Jira's display name
            with self.subTest(readback=str(readback)[:60]):
                self.assertTrue(j.same_text(text, readback, mentions))
        self.assertTrue(j.same_text("Thanks @Sam Example, ok", "Thanks [~accountid:%s], ok" % SAM_ID, mentions))
        for readback in (json.loads(json.dumps(doc).replace(SAM_ID, OTHER_ID)),  # another account
                         j.to_adf(text, []),  # @Sam as plain text
                         json.loads(json.dumps(doc).replace("pr/7", "pr/8")),  # another link
                         "Thanks @Sam, the fix is in [PR 7|https://example.com/pr/7].",
                         wiki.replace(SAM_ID, OTHER_ID), "", None):
            with self.subTest(readback=str(readback)[:60]):
                self.assertFalse(j.same_text(text, readback, mentions))
        # no mentions: the comparison of #724 as before
        self.assertTrue(j.same_text(text, "Thanks @Sam, the fix is in [PR 7|https://example.com/pr/7]."))
        self.assertFalse(j.same_text(text, "Thanks @Sam, the fix is NOT in [PR 7|https://example.com/pr/7]."))
        self.assertFalse(j.same_text(text, doc, ["Sam Example"]))  # not a Jira mention: never a match
        for draft, given, want in (("Hi @Sam", [SAM], None), ("Hi @Pat", [SAM], "mention-loose"),
                                   ("Hi all", [SAM], "mention-unused"), ("Hi @Sam, `@Pat`", [SAM], None),
                                   ("Hi [@Sam](https://example.com)", [SAM], "mention-loose"),
                                   ("Hi @Sam", ["Sam Example"], "mentions"),
                                   ("Hi @Sam", [SAM, "sam Other=accountid:acct-example-0002"], "mentions"),
                                   ("mail me@example.com", [], None), ("Hi @Pat", [], "mention-loose")):
            with self.subTest(draft=draft):
                self.assertEqual(j.mention_problem(draft, given), want)

    def test_markdown_to_adf(self):
        import fleet_jira_send as j
        doc = j.to_adf("# Title\n**bold** `a_b` [doc](https://example.com/a)\nnext\n\n- one\n  - two\n1. first\n"
                       "> quoted\n```\nraw *x*\n```")
        self.assertEqual([n["type"] for n in doc["content"]],
                         ["heading", "paragraph", "bulletList", "orderedList", "blockquote", "codeBlock"])
        para = doc["content"][1]["content"]
        self.assertEqual([(n["type"], n.get("text"), n.get("marks")) for n in para[:3]],
                         [("text", "bold", [{"type": "strong"}]), ("text", " ", None),
                          ("text", "a_b", [{"type": "code"}])])
        self.assertIn({"type": "hardBreak"}, para)
        nested = doc["content"][2]["content"][0]["content"]
        self.assertEqual([n["type"] for n in nested], ["paragraph", "bulletList"])
        self.assertEqual(doc["content"][5]["content"], [{"type": "text", "text": "raw *x*"}])
        for n in self.nodes(doc):  # ADF refuses an empty text node
            self.assertTrue(n["type"] != "text" or n["text"], n)

    # ---- markdown to Jira

    def test_markdown_conversion(self):
        import fleet_jira_send as j
        cases = [
            ("see [doc](https://example.com/a)", "see [doc|https://example.com/a]"),
            ("**bold** and *it* and _it_", "*bold* and _it_ and _it_"),
            ("`a_b` code", "{{a\\_b}} code"),
            ("- one\n  - two\n1. first", "* one\n** two\n# first"),
            ("# Title", "h1. Title"),
            ("> quoted", "bq. quoted"),
            ("```\nraw *x* {noformat}\n```", "{noformat}\nraw *x* {noformat​}\n{noformat}"),
            ("hi [~someone] {color} a|b !img! -x-", "hi \\[\\~someone\\] \\{color\\} a\\|b \\!img\\! \\-x\\-"),
            ("back\\slash", "back&#92;slash"),
            ("bare https://example.com/x. end", "bare [https://example.com/x]. end"),
            ("[x](https://example.com/a|b]c)", "[x|https://example.com/a%7Cb%5Dc]"),
        ]
        for md, want in cases:
            with self.subTest(md=md):
                self.assertEqual(j.to_jira(md), want)


class JiraReplies(JiraSend):
    """#890: the issue's comments are read for the card and right before the post."""

    def comment(self, n, body="private words Zq81", **kw):
        at = time.strftime("%Y-%m-%dT%H:%M:%S.000+0000", time.gmtime())
        return {"id": str(n), "author": {"accountId": "a-1"}, "body": body, "created": at, "updated": at, **kw}

    def test_a_new_or_edited_comment_stops_the_post(self):
        for n, change in enumerate((lambda c: c.insert(0, self.comment(99)), lambda c: c[0].update(body="other"),
                                    lambda c: c.pop())):
            with self.subTest(n):
                self.srv.comments = [self.comment(1)]
                mid, key = "r%d" % n, "ABC-%d" % (20 + n)
                self.ready(mid, key=key)
                self.approve(mid)
                change(self.srv.comments)
                out = self.send(mid, rc=1)
                self.assertIn("STOPPED", out)
                self.assertNotIn("private", out)
                self.send(mid, rc=1)
        self.assertEqual(self.requests(), [])
        self.assertTrue(self.srv.reads[0]["path"].startswith("/rest/api/2/issue/ABC-20/comment?"))
        self.assertEqual(self.srv.reads[0]["auth"], "Basic " + BASIC)

    def test_comments_that_cant_be_read_stop_the_post(self):
        self.ready()
        self.approve("j1")
        self.srv.read_status = 500
        out = self.send("j1", rc=1)
        self.assertIn("couldn't be read", out)
        self.assertIn("answered the read with an error", out)
        self.assertEqual(self.requests(), [])
        self.assertIn("NOT READ", self.card("j1")[0])


# the parent's cases ran once already
for _name in [n for n in dir(JiraSend) if n.startswith("test_")]:
    if _name not in vars(JiraReplies):
        setattr(JiraReplies, _name, None)


if __name__ == "__main__":
    unittest.main()
