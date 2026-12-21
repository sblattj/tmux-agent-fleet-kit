#!/usr/bin/env python3
"""The Jira sender through jira.gateway (#1046), which address may get the token, and the dry run `fleet outbox jira-check`.

A scoped Cloud API token answers only on the Atlassian API gateway (https://api.atlassian.com/ex/jira/<cloud id>), never
on the site itself. Three stubs run here, on loopback ports the system picks:
  site   what jira.api names. It answers only /_edge/tenant_info, the cloud id of the site, which is read with no token
  srv    the gateway. It answers only under /ex/jira/<cloud id>
  other  another host, where a redirect points. It must never hear anything
The token's `cmd:` script leaves a mark each time it runs, so "the token was never resolved" is a missing file. Keys,
hosts, ids and names are made up.
usage: test_jira_send_gateway.py [unittest args]
"""
import fcntl
import hashlib
import http.server
import json
from pathlib import Path
import sys
import threading
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "lib")]
import fleet_jira_send as jira  # noqa: E402
import fleet_outbox  # noqa: E402,F401  the reply check works only once it is loaded
from loopback_httpd import ThreadingServer  # noqa: E402
import test_jira_send as base  # noqa: E402

CLOUD_ID = "00000000-0000-4000-8000-000000000042"
OTHER_CLOUD = "00000000-0000-4000-8000-000000000043"
PREFIX = "/ex/jira/" + CLOUD_ID
REAL = "https://api.atlassian.com"
TENANT = "/_edge/tenant_info"
ME = "acct-example-me"


class Keeps(http.server.BaseHTTPRequestHandler):
    """Keeps every request with its headers, and answers what server.says holds: (status, headers, body)."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.heard.append((self.command, self.path, dict(self.headers.items())))
        status, headers, body = self.server.says
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    do_POST = do_GET


class GatewayStub(base.Stub):
    """The same Jira, served only under PREFIX. A request outside it is kept and answered 404. /rest/api/2/myself names
    the token's account. server.redirect (part of a path, where to) answers such a path with a 302."""

    def route(self):
        srv = self.server
        srv.paths.append(self.path)
        if srv.redirect and self.command == srv.redirect[0] and srv.redirect[1] in self.path:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(302)
            self.send_header("Location", srv.redirect[2] + self.path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        if not self.path.startswith(PREFIX + "/"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False
        self.path = self.path[len(PREFIX):]
        return True

    def do_GET(self):
        if not self.route():
            return
        if self.path == "/rest/api/2/myself":
            self.server.probes.append(self.headers.get("Authorization"))
            out = json.dumps({"accountId": ME}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        base.Stub.do_GET(self)

    def do_POST(self):
        if self.route():
            base.Stub.do_POST(self)


class JiraGateway(base.JiraSend):
    def setUp(self):
        super().setUp()
        self.srv.RequestHandlerClass = GatewayStub
        self.srv.paths, self.srv.probes, self.srv.redirect = [], [], None
        self.site, self.other = self.keeps(), self.keeps()
        self.site_is(CLOUD_ID)
        self.marks = self.root / "token-was-resolved"
        self.printer.write_text("#!/bin/sh\necho run >> %s\nexec cat %s\n" % (self.marks, self.secret))
        self.gateway = self.api + PREFIX
        self.via()

    def keeps(self):
        srv = ThreadingServer(("127.0.0.1", 0), Keeps)
        srv.heard, srv.says = [], (200, {}, b"{}")
        srv.url = "http://127.0.0.1:%d" % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def site_is(self, cloud_id):
        self.site.says = (200, {}, json.dumps({"cloudId": cloud_id}).encode())

    def via(self, gateway=None, **kw):
        """jira.api is the site and jira.gateway the gateway stub, Cloud. gateway=False leaves the key out."""
        self.jira(api=kw.pop("api", self.site.url), deployment="cloud", **kw)
        cfg = json.loads(self.config.read_text())
        if gateway is not False:
            cfg["jira"]["gateway"] = self.gateway if gateway is None else gateway
        self.config.write_text(json.dumps(cfg))

    def draft(self, mid="g1", key=base.KEY):
        self.ready(mid, text=self.MENTIONED, key=key, extra=["--mention", base.SAM])

    def check(self, mid="g1", *extra, rc=0, **kw):
        return self.fleet("jira-check", mid, *extra, rc=rc, **kw)

    def switch(self):
        return {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}["jira"]

    def token_runs(self):
        return len(self.marks.read_text().splitlines()) if self.marks.exists() else 0

    def assert_untouched(self):
        """No request with the token anywhere, and the token was never even resolved."""
        self.assertEqual(self.token_runs(), 0, "the token was resolved")
        self.assertEqual((self.srv.paths, self.srv.requests, self.other.heard), ([], [], []))
        for _, path, headers in self.site.heard:
            self.assertEqual(path, TENANT)
            self.assertNotIn("authorization", {k.lower() for k in headers})

    # ---- sent through the gateway

    def test_the_right_site_posts_once_through_the_gateway_path(self):
        self.draft()
        card, _ = self.card("g1")
        self.assertIn("Goes to: Jira issue %s on 127.0.0.1" % base.KEY, card)
        self.approve("g1")
        out = self.send("g1")
        self.assertIn("OK sent g1 (message jira-comment:10077)", out)
        reqs = self.requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["path"], "/rest/api/3/issue/%s/comment" % base.KEY)  # after the prefix
        self.assertIn(PREFIX + "/rest/api/3/issue/%s/comment" % base.KEY, self.srv.paths)
        self.assertIn(PREFIX + "/rest/api/3/issue/%s/comment/10077" % base.KEY, self.srv.paths)
        self.assertFalse([p for p in self.srv.paths if not p.startswith(PREFIX + "/")], self.srv.paths)
        doc = json.loads(reqs[0]["body"])["body"]
        self.assertEqual([n["attrs"] for n in self.nodes(doc) if n["type"] == "mention"],
                         [{"id": base.SAM_ID, "text": "@Sam Example"}])
        self.assertEqual((self.row("g1")["state"], self.row("g1").get("flag")), ("sent", None))
        self.assert_no_token(out)
        # the site heard only the read of its cloud id, never with the token
        self.assertTrue(self.site.heard)
        for method, path, headers in self.site.heard:
            self.assertEqual((method, path), ("GET", TENANT))
            self.assertNotIn("authorization", {k.lower() for k in headers})
        self.assertGreater(self.token_runs(), 0)  # control: the mark works
        self.assertEqual(self.other.heard, [])

    # ---- (1) the gateway's cloud id must be the one of the site on the card, before the token is resolved

    def refused_by_copy(self, mid, words):
        out, _ = self.card(mid)
        self.assertIn(words, out)
        self.assertEqual(self.row(mid)["sendPreview"]["way"], "copy")
        out = self.approve(mid, rc=1)[1]
        self.assertIn(words, out)
        self.assert_untouched()

    def test_another_sites_gateway_goes_by_copy_and_never_uses_the_token(self):
        self.site_is(OTHER_CLOUD)
        self.draft()
        self.refused_by_copy("g1", "another site")

    def test_a_cloud_id_that_cant_be_read_goes_by_copy(self):
        self.draft()
        good = json.dumps({"cloudId": CLOUD_ID}).encode()
        for n, says in enumerate(((404, {}, good), (500, {}, good), (200, {}, b"<html>"), (200, {}, b"{}"), (200, {}, b"[]"),
                                  (200, {}, b'{"cloudId": 7}'), (200, {}, b'{"cloudId": "x"}'),
                                  (200, {}, b" " * 70000 + good),
                                  (302, {"Location": self.other.url + TENANT}, b""),
                                  (302, {"Location": self.other.url + TENANT}, good))):
            with self.subTest(says=str(says)[:60]):
                self.site.says = says
                self.other.says = (200, {}, good)  # a redirect that would give the right id is not followed
                self.refused_by_copy("g1", "cloud id")
        self.via(api="http://127.0.0.1:1")  # nobody answers
        self.refused_by_copy("g1", "cloud id")
        self.via()
        self.site_is(CLOUD_ID.upper())  # control: the same id in capitals is the same site
        self.assertIn("Goes to", self.card("g1")[0])
        self.assertEqual(self.row("g1")["sendPreview"]["way"], "send")

    def test_a_site_that_changes_after_the_card_stops_the_send_before_the_token(self):
        for n, (says, words) in enumerate((((200, {}, json.dumps({"cloudId": OTHER_CLOUD}).encode()), "another site"),
                                           ((503, {}, b""), "cloud id"))):
            with self.subTest(words=words):
                mid = "late%d" % n
                self.site_is(CLOUD_ID)
                self.draft(mid, key="ABC-2%d" % n)
                self.approve(mid)
                self.site.says = says
                self.marks.unlink(missing_ok=True)
                del self.srv.paths[:]
                out = self.send(mid, rc=4)
                self.assertIn(words, out)
                self.assertNotEqual(self.state_of(mid), "sent")
                self.assert_untouched()

    def snapshot(self, name, row=None, **more):
        """The folder the outbox hands the sender: receipt, body, and the spent approval row one level up."""
        folder = self.root / name / "snap"
        folder.mkdir(parents=True)
        body = b"Hello.\n"
        ap = {"approval": "ap-1", "id": "x1", "fingerprint": "fp", "app": "jira", "threadId": base.KEY,
              "chatId": self.site.url + "/browse/" + base.KEY, "bodyHash": hashlib.sha256(body).hexdigest(), **more}
        (folder / "body").write_bytes(body)
        (folder / "approval.json").write_text(json.dumps(ap))
        row = dict(ap, used=True, **(row or {}))
        (folder.parent / "approvals.jsonl").write_text(json.dumps({k: v for k, v in row.items() if v is not None}) + "\n")
        lease = open(folder / ".lease", "wb")  # the outbox holds the lease while the sender runs
        self.addCleanup(lease.close)
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return str(folder / "approval.json")

    def run_sender(self, path, module="fleet_jira_send"):
        """The sender by itself, as the outbox runs it, with the lease it inherits. Its reason code, or ok."""
        import contextlib
        import importlib
        import io
        import os
        import unittest.mock
        out = io.StringIO()
        with unittest.mock.patch.dict(os.environ, {"FLEET_OUTBOX_CONFIG": str(self.config), "FLEET_JIRA_SEND_TIMEOUT": "2"}), \
                contextlib.redirect_stdout(out):
            importlib.import_module(module).main([path])
        got = json.loads(out.getvalue().splitlines()[-1])
        return "ok" if got.get("ok") else got["reason"]

    def test_the_sender_itself_checks_the_site_before_the_token(self):
        for n, (says, code) in enumerate((((200, {}, json.dumps({"cloudId": OTHER_CLOUD}).encode()), "wrong-site"),
                                          ((404, {}, b""), "site-unread"),
                                          ((302, {"Location": self.other.url + TENANT}, b""), "site-unread"))):
            with self.subTest(code=code, n=n):
                self.site.says = says
                self.other.says = (200, {}, json.dumps({"cloudId": CLOUD_ID}).encode())
                self.assertEqual(self.run_sender(self.snapshot("s%d" % n, via=self.gateway)), code)
                self.assert_untouched()
        self.site_is(CLOUD_ID)  # control: the same snapshot with the right site posts
        self.assertEqual(self.run_sender(self.snapshot("s-ok", via=self.gateway)), "ok")
        self.assertEqual(len(self.requests()), 1)

    def test_every_read_with_the_token_checks_the_site_first(self):
        """The reply check, sent N's read, the probe and the kit's own reader go through the one check."""
        import fleet_jira_replies as reader
        import fleet_outbox_living as outbox
        import fleet_outbox_replies as replies
        import unittest.mock
        block = json.loads(self.config.read_text())["jira"]
        cfg = {"jira": block, "replies": {}}
        calls = {"reply check": lambda: replies.from_jira(cfg, base.KEY),
                 "sent N": lambda: replies.own_comments(cfg, base.KEY, 0, "g1"),
                 "reader": lambda: reader.read(block, base.KEY)}
        for says, words in (((200, {}, json.dumps({"cloudId": OTHER_CLOUD}).encode()), "another site"),
                            ((404, {}, b""), "cloud id")):
            self.site.says = says
            for name, call in calls.items():
                with self.subTest(call=name, words=words):
                    with self.assertRaises(Exception) as got:
                        call()
                    said = str(got.exception)
                    self.assertIn(words, jira.REASONS.get(said, said))
                    self.assert_untouched()
            with self.subTest(call="probe", words=words):
                self.assertIn(words, jira.REASONS[outbox.probe_myself(block)])
                self.assert_untouched()
        self.site_is(CLOUD_ID)
        with unittest.mock.patch.dict("os.environ", {"FLEET_JIRA_SEND_TIMEOUT": "2"}):
            for name, call in calls.items():  # control: the right site is read
                call()
            self.assertEqual(outbox.probe_myself(block), "ok")
        self.assertTrue(all(p.startswith(PREFIX + "/") for p in self.srv.paths), self.srv.paths)

    # ---- (2) the only addresses that may get the token

    def test_only_the_atlassian_gateway_or_this_machine_is_a_gateway(self):
        for good, want in ((REAL + PREFIX, (REAL, PREFIX)), (REAL + PREFIX + "/", (REAL, PREFIX)),
                           ("https://API.atlassian.com" + PREFIX, (REAL, PREFIX)),
                           ("http://127.0.0.1:81" + PREFIX, ("http://127.0.0.1:81", PREFIX)),
                           ("http://localhost:81" + PREFIX, ("http://localhost:81", PREFIX))):
            with self.subTest(good=good):
                self.assertEqual(jira.gateway_of(good), (*want, CLOUD_ID))
        for bad in ("https://gw.example.com" + PREFIX, "https://api.atlassian.com.example.com" + PREFIX,
                    "https://example.atlassian.net" + PREFIX, "http://api.atlassian.com" + PREFIX,
                    "https://api.atlassian.com:8443" + PREFIX, "https://api.atlassian.com:443" + PREFIX,
                    "https://api.atlassian.com." + PREFIX, "https://u:p@api.atlassian.com" + PREFIX,
                    "https://api.atlassian.com@gw.example.com" + PREFIX, "http://gw.example.com" + PREFIX,
                    REAL, REAL + "/", REAL + "/ex/jira", REAL + "/ex/jira/", REAL + "/ex/jira/..", REAL + "/ex/jira/x",
                    REAL + "/ex/confluence/" + CLOUD_ID, REAL + PREFIX + "/rest", REAL + "/x" + PREFIX,
                    REAL + "/ex/jira/../jira/" + CLOUD_ID, REAL + "/ex//jira/" + CLOUD_ID, REAL + PREFIX + "?x=1",
                    REAL + PREFIX + "#f", self.api, self.api + "/ex/jira/a b", self.api + "/other/" + CLOUD_ID,
                    "ftp://127.0.0.1" + PREFIX, PREFIX, "", 7, None, [REAL + PREFIX]):
            with self.subTest(bad=bad):
                self.assertIsNone(jira.gateway_of(bad))

    def test_a_gateway_that_cant_be_used_goes_by_copy(self):
        self.draft()
        for bad in ("https://gw.example.com" + PREFIX, self.api, self.api + "/ex/jira/..", self.gateway + "?x=1", 7):
            with self.subTest(bad=bad):
                self.via(gateway=bad)
                row = self.switch()
                self.assertEqual(row["way"], "copy", row)
                self.assertIn("gateway", row["reason"])
                self.refused_by_copy("g1", "gateway")
                self.assertEqual(self.site.heard, [])  # refused before any request

    def test_every_sender_names_a_gateway_it_cant_use(self):
        """The REST, MCP and command senders give the same code for it."""
        for n, (module, sender) in enumerate((("fleet_jira_send", "rest"), ("fleet_jira_mcp", "mcp"),
                                              ("fleet_jira_command", {"command": ["x", "{approval_file}"],
                                                                      "readback": ["y", "{issue}", "{comment_id}"]}))):
            with self.subTest(module=module):
                self.via(gateway="https://gw.example.com" + PREFIX)
                cfg = json.loads(self.config.read_text())
                cfg["jira"]["sender"] = sender
                self.config.write_text(json.dumps(cfg))
                self.assertEqual(self.run_sender(self.snapshot("bad%d" % n), module), "no-gateway")
                self.assert_untouched()

    def test_a_read_with_a_gateway_it_cant_use_says_so(self):
        """The reply check names a gateway it can't use, and the token stays unread."""
        import fleet_outbox_replies as replies
        block = dict(json.loads(self.config.read_text())["jira"], gateway="https://gw.example.com" + PREFIX)
        with self.assertRaises(replies.Unread) as got:
            replies.from_jira({"jira": block, "replies": {}}, base.KEY)
        self.assertIn("gateway address", str(got.exception))
        self.assert_untouched()

    # ---- (3) no redirect carries the token to another host

    def test_a_redirect_never_carries_the_token_to_another_host(self):
        here = PREFIX + "/rest/api/"
        self.other.says = (200, {}, json.dumps({"id": "10077", "accountId": ME, "total": 0, "comments": []}).encode())
        self.srv.redirect = ("GET", here + "2/issue/", self.other.url)  # the reply check, at the card
        self.draft("r1")
        self.approve("r1", rc=1)
        self.assertEqual((self.other.heard, self.requests()), ([], []))
        self.assertGreater(self.token_runs(), 0)  # control: the request with the token did go to the gateway
        self.srv.redirect = ("POST", here + "3/issue/", self.other.url)
        self.draft("r2", key="ABC-21")
        self.approve("r2")
        self.send("r2", rc=None)
        self.assertEqual(self.other.heard, [])
        self.assertEqual(self.state_of("r2"), "delivery-unclear")
        self.srv.redirect = ("GET", "/comment/10077", self.other.url)  # the read-back
        self.draft("r3", key="ABC-22")
        self.approve("r3")
        self.send("r3")
        self.assertEqual(self.other.heard, [])
        self.assertEqual((self.row("r3")["state"], self.row("r3")["flag"].split(":")[0]), ("sent", "sent-unverified"))
        self.srv.redirect = ("GET", "/myself", self.other.url)
        got = json.loads(self.check("r1", "--probe", "--json", rc=3, desk="outbox"))
        self.assertEqual(got["probe"], "read-failed")
        self.assertEqual(self.other.heard, [])

    # ---- the card binds the gateway

    def test_another_gateway_after_the_card_needs_a_new_card(self):
        self.draft()
        self.approve("g1")
        self.via(gateway=self.api + "/ex/jira/" + OTHER_CLOUD)
        self.site_is(OTHER_CLOUD)  # a gateway that is right for the site, and still not the one on the card
        out = self.send("g1", rc=None)
        self.assertEqual(self.requests(), [])
        self.assertNotEqual(self.state_of("g1"), "sent", out)
        # and a card shown before the gateway was set binds none: setting one (same jira.api) needs a new card too
        self.site_is(CLOUD_ID)
        self.srv.RequestHandlerClass = base.Stub
        self.via(gateway=False, api=self.api)
        self.draft("g2", key="ABC-13")
        self.approve("g2")
        self.srv.RequestHandlerClass = GatewayStub
        self.via(api=self.api)
        self.send("g2", rc=None)
        self.assertEqual(self.requests(), [])
        self.assertNotEqual(self.state_of("g2"), "sent")

    def test_the_sender_itself_refuses_a_gateway_the_approval_does_not_bind(self):
        for n, (via, row) in enumerate(((None, {}), (self.api + "/ex/jira/" + OTHER_CLOUD, {}))):
            with self.subTest(via=via):
                more = {"via": via} if via else {}
                self.assertEqual(self.run_sender(self.snapshot("v%d" % n, row=row, **more)), "gateway-changed")
                self.assert_untouched()

    def test_the_receipts_gateway_must_be_the_approval_rows(self):
        """A receipt edited after the approval was recorded is not an approved send."""
        for n, row in enumerate(({"via": None}, {"via": self.api + "/ex/jira/" + OTHER_CLOUD})):
            with self.subTest(row=row):
                self.assertEqual(self.run_sender(self.snapshot("w%d" % n, row=row, via=self.gateway)), "not-approved")
                self.assert_untouched()

    # ---- (5) no gateway, no change

    def test_without_a_gateway_nothing_changes(self):
        self.srv.RequestHandlerClass = base.Stub  # the plain Jira again, answering on the api itself
        seen = []
        real = base.Stub.do_GET

        class Plain(base.Stub):
            def do_GET(self):
                seen.append(self.path)
                real(self)
        self.srv.RequestHandlerClass = Plain
        self.jira()
        self.ready()
        self.approve("j1")
        self.send("j1")
        self.assertEqual(self.requests()[0]["path"], "/rest/api/2/issue/%s/comment" % base.KEY)  # no prefix
        self.assertEqual([p for p in seen if "tenant_info" in p], [])  # and the cloud id is never asked for
        self.assertEqual(self.site.heard, [])
        self.assertNotIn('"via"', self.everything_written())  # not in the ledger, nor in the approval row
        self.assertIn('"chatId"', self.everything_written())  # control: the approval row is read here

    def test_without_a_gateway_a_card_binds_what_it_did_before(self):
        import fleet_outbox_living as outbox
        cfg = {"sendBuiltin": ["jira"], "switches": {"jira": True}, "send": {"enabled": True},
               "jira": {"api": "https://jira.example.com"}}
        m = {"id": "x", "app": "jira", "threadId": base.KEY}
        self.assertEqual(outbox.bound_chat(cfg, "jira", m), {"chatId": "https://jira.example.com/browse/" + base.KEY})
        cfg["jira"]["gateway"] = REAL + PREFIX  # control
        self.assertEqual(outbox.bound_chat(cfg, "jira", m)["via"], REAL + PREFIX)

    # ---- the dry run, and (4) who may probe

    def test_jira_check_says_what_it_would_post_and_posts_nothing(self):
        self.draft()
        got = json.loads(self.check("g1", "--json"))
        self.assertEqual(got["verdict"], "would-post", got)
        self.assertEqual(got["endpoint"], self.gateway + "/rest/api/3/issue/%s/comment" % base.KEY)
        self.assertEqual(got["card"], self.site.url + "/browse/" + base.KEY)
        self.assertEqual((got["via"], got["way"]), (self.gateway, "send"))
        self.assertEqual(got["mentionNodes"], [{"id": base.SAM_ID, "text": "@Sam Example"}])
        self.assertNotIn("probe", got)
        plain = self.check("g1")
        self.assertIn("would-post", plain)
        self.assertIn("nothing was posted", plain)
        self.assertNotIn("the fix is in", plain)  # no draft text
        self.assert_untouched()  # no token without --probe

    def test_jira_check_names_a_gateway_of_another_site(self):
        self.draft()
        self.site_is(OTHER_CLOUD)
        got = json.loads(self.check("g1", "--json", rc=3))
        self.assertEqual((got["verdict"], got["way"]), ("would-refuse", "copy"))
        self.assertIn("another site", got["reason"])
        self.assert_untouched()

    def test_jira_check_probe_runs_only_for_outbox(self):
        self.draft()
        self.edit("g1", **{"from": "WORKER"})
        for who, env in (("worker", {}), ("worker", {"FLEET_ROLE": "outbox"}), ("decide", {}), ("human", {}), (None, {})):
            with self.subTest(who=who, env=env):
                self.assertIn("OUTBOX", self.check("g1", "--probe", "--json", rc=1, desk=who, **env))
                self.assert_untouched()
        out = self.check("g1", "--probe", "--json", desk="outbox")
        self.assertEqual(json.loads(out)["probe"], "ok")
        self.assertEqual(self.srv.probes, ["Basic " + base.BASIC])
        self.assertIn(PREFIX + "/rest/api/2/myself", self.srv.paths)
        self.assertEqual(self.requests(), [])
        self.assert_no_token(out)
        # control: the same probe straight on jira.api (no gateway) is refused by this stub, exit 3
        self.via(gateway=False, api=self.api)
        out = self.check("g1", "--probe", "--json", rc=3, desk="outbox")
        self.assertEqual(json.loads(out)["probe"], "http-404")
        self.assertEqual(self.requests(), [])

    def test_a_lane_checks_its_own_draft_only(self):
        self.draft()
        for owner in ("SOMEONE", None):
            self.edit("g1", **{"from": owner})
            for flags in ((), ("--json",)):
                with self.subTest(owner=owner, flags=flags):
                    out = self.check("g1", *flags, rc=1, desk="worker")
                    self.assertIn("a lane reads only its own", out)
                    for hidden in (base.KEY, "Sam", base.SAM_ID, "127.0.0.1", CLOUD_ID, "would-"):
                        self.assertNotIn(hidden, out)
        self.edit("g1", **{"from": "WORKER"})
        self.assertEqual(json.loads(self.check("g1", "--json", desk="worker"))["issue"], base.KEY)
        self.edit("g1", **{"from": "SOMEONE"})
        for desk in ("outbox", "decide", "human"):
            self.assertEqual(json.loads(self.check("g1", "--json", desk=desk))["issue"], base.KEY)
        self.assert_untouched()

    def test_jira_check_names_the_refusal(self):
        self.draft()
        cfg = json.loads(self.config.read_text())
        cfg["jira"]["sender"] = "mcp"
        self.config.write_text(json.dumps(cfg))
        got = json.loads(self.check("g1", "--json", rc=3))
        self.assertEqual(got["verdict"], "would-refuse")
        self.assertIn("MCP", got["reason"])
        self.via()
        self.ready("g3", text="Thanks @Sam for the fix.\n", key="ABC-15")  # an @Name with no mention
        got = json.loads(self.check("g3", "--json", rc=3))
        self.assertEqual(got["verdict"], "would-refuse")
        self.assertEqual(self.requests(), [])

    def test_jira_check_refuses_a_draft_that_is_not_jira(self):
        self.add("t1", "hello\n")
        self.assertIn("not a Jira draft", self.check("t1", rc=1))


for _name in [n for n in dir(base.JiraSend) if n.startswith("test_")]:  # the parent's cases run in their own file
    if _name not in vars(JiraGateway):
        setattr(JiraGateway, _name, None)


if __name__ == "__main__":
    unittest.main()
