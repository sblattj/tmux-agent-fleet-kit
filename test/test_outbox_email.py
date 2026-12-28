#!/usr/bin/env python3
"""send N for an email through the Gmail API (refs #1003): one request per approval, `sent` only once the same message is
found in Sent, off by default.

Everything runs through the real entry points (`fleet outbox add/verify/preview/approve/send`, `fleet decisions queue
input`) against a made-up Gmail on 127.0.0.1 that keeps its own Sent and counts every request. No real mailbox, login or
token is used, and every address is under example.com.
usage: test_outbox_email.py [unittest args]
"""
import base64
import email
import email.header
import email.policy
import http.server
import json
import os
import re
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "lib"))
import fleet_gmail_send  # noqa: E402
import fleet_outbox_living  # noqa: E402
import loopback_httpd  # noqa: E402
from outbox_living_base import LivingBase  # noqa: E402

ME, PAT, LEE, KIM = "me@example.com", "pat@example.com", "Lee.Smith@example.com", "kim@example.com"
SUBJECT = "Quarterly numbers, \u00e9t\u00e9 \U0001F44D"
TEXT = "Hi both,\n\nthe numbers are in the sheet. \u00e9t\u00e9 \U0001F44D\nSee you Thursday."
TOKEN = "made-up-token-value"
THREAD, PARENT = "18c0ffee00000001", "<parent.1@example.com>"


class Gmail:
    """Answers like the real API for the four requests the kit makes. `posts` is what was asked to send, `box` is Sent."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()
        gmail = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, status, body):
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def allowed(self):
                if self.headers.get("Authorization") == "Bearer " + gmail.token:
                    return True
                self.answer(401, {"error": {"code": 401, "message": "SERVER-SAYS invalid"}})
                return False

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                with gmail.lock:
                    gmail.gets.append(self.path)
                if not self.allowed():
                    return
                if u.path == "/gmail/v1/users/me/profile":
                    return self.answer(200, {"emailAddress": gmail.account, "messagesTotal": 5})
                with gmail.lock:
                    gmail.looks += 1
                    seen = gmail.box if gmail.looks > gmail.hidden else []
                q = urllib.parse.parse_qs(u.query)
                if u.path == "/gmail/v1/users/me/messages":
                    if gmail.no_search:  # what Google answers to a token with only gmail.metadata
                        return self.answer(403, {"error": {"code": 403, "message": "SERVER-SAYS scope"}})
                    found = [m for m in seen if q.get("q") == ["rfc822msgid:" + m["mid"].strip("<>")]]
                    return self.answer(200, {"messages": [{"id": m["id"], "threadId": m["threadId"]} for m in found],
                                             "resultSizeEstimate": len(found)} if found else {"resultSizeEstimate": 0})
                m = next((m for m in seen if u.path == "/gmail/v1/users/me/messages/" + m["id"]), None)
                if m is None:
                    return self.answer(404, {"error": {"code": 404}})
                self.answer(200, {"id": m["id"], "threadId": m["threadId"], "labelIds": m["labels"],
                                  "payload": {"headers": [{"name": k, "value": v} for k, v in m["headers"]
                                                          if k in q.get("metadataHeaders", [])]}})

            def do_POST(self):
                if gmail.how == "cut-request":  # the line breaks while the request is still on its way
                    with gmail.lock:
                        gmail.posts.append(self.path)
                    self.close_connection = True
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    return self.connection.close()
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with gmail.lock:
                    gmail.posts.append(self.path)
                if gmail.on_post:
                    gmail.on_post()
                if not self.allowed():
                    return
                how = gmail.how
                if how == "cut-400":  # the refusal breaks off after a few bytes
                    part = b'{"error": {"code": 400'
                    self.send_response(400)
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(part)
                    self.close_connection = True
                    return
                if how == "page-403":  # a complete 403, from something in between that isn't Gmail
                    return self.answer(403, b"<html>no</html>")
                if how.startswith("refuse-") or how == "redirect":
                    if how == "redirect":
                        self.send_response(307)
                        self.send_header("Location", "/gmail/v1/users/me/messages/send")
                        self.send_header("Content-Length", "0")
                        return self.end_headers()
                    return self.answer(int(how[-3:]), {"error": {"code": int(how[-3:]), "message": "SERVER-SAYS no"}})
                m = gmail.keep(json.loads(raw))
                if how == "drop":
                    self.close_connection = True
                    return self.connection.close()
                if how == "slow":
                    time.sleep(3)
                if how == "accept-500":
                    return self.answer(500, {"error": {"message": "SERVER-SAYS oops"}})
                if how == "odd":
                    return self.answer(200, b"<html>hm")
                self.answer(200, {"id": m["id"], "threadId": m["threadId"], "labelIds": ["SENT"]})

        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def reset(self):
        self.account, self.token, self.how, self.hidden, self.looks = ME, TOKEN, "ok", 0, 0
        self.on_post, self.change, self.own_ids, self.no_search = None, None, False, False
        self.posts, self.gets, self.box = [], [], []

    def keep(self, body):
        msg = email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]), policy=email.policy.SMTP)
        n = len(self.box) + 1
        m = {"id": "18aa%012x" % n, "threadId": body.get("threadId") or "18aa%012x" % n, "labels": ["SENT"],
             "mid": str(msg["Message-ID"]), "text": msg.get_content(), "msg": msg,
             "headers": [(k, str(v)) for k, v in msg.items()]}
        if self.own_ids:  # a server that replaces the Message-ID it was given
            m["mid"] = "<server.%d@mail.example.com>" % n
            m["headers"] = [(k, m["mid"] if k == "Message-ID" else v) for k, v in m["headers"]]
        if self.change:
            self.change(m)
        with self.lock:
            self.box.append(m)
        return m


class Email(LivingBase):
    @classmethod
    def setUpClass(cls):
        cls.gmail = Gmail()

    @classmethod
    def tearDownClass(cls):
        cls.gmail.srv.shutdown()
        cls.gmail.srv.server_close()

    def setUp(self):
        self.gmail.reset()
        super().setUp()
        # every fleet auth ask of these runs lands in the scratch state; short waits, which the sender only ever lowers
        self.env.update(FLEET_GMAIL_SEND_TIMEOUT="1.5", FLEET_GMAIL_PROOF_WAIT="2")

    def configure(self, switch=True, builtin=("email",), account=ME, token=None, block=None, enabled=True, **top):
        (self.root / "token").write_text(TOKEN)
        auth = {"token": token or "cmd:cat %s" % (self.root / "token")}
        super().configure(send={"enabled": enabled, "builtin": list(builtin)}, **{
            "switches": {"teams": True, "messages": True, "email": switch},
            "email": block or {"api": self.gmail.url, "account": account, "auth": auth}, **top})

    # ---- helpers

    def email(self, mid="m1", to=(PAT,), cc=(), subject=SUBJECT, text=TEXT, account=ME, reply=None, extra=(), chat=None,
              rc=0, verify=True):
        args = [x for a in to for x in ("--to", a)] + [x for a in cc for x in ("--cc", a)]
        args += ["--reply-thread", reply[0], "--reply-message", reply[1]] if reply else []
        args += ["--topic", subject] if subject is not None else []
        out = self.fleet("add", mid, "--app", "email", "--chat", chat or ", ".join(to), "--account", account, *args, *extra,
                         *(("--text-file", "-") if text is not None else ()), text=text, rc=rc)
        if rc == 0 and verify:
            self.fleet("verify", mid)
        return out

    def queue(self, words, card, rc=0):
        """What the human types in DECIDE, with the card on the screen."""
        shown = re.search(r"^Send card: (\S+) (\S+) (\S+)$", card, re.M).groups()
        argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--send-card", *shown, "--", words]
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertEqual(p.returncode == 0, rc == 0, p.stdout)
        return p.stdout

    def approved(self, mid="m1"):
        """Card, typed line, approval: the whole path DECIDE takes."""
        card, _ = self.card(mid)
        route = json.loads(self.queue("send " + self.label, card))
        self.assertEqual((route["route"], route["id"]), ("send", mid))
        self.fleet("approve", mid, "--version", route["version"], "--words", route["words"], desk="decide")
        return card

    def approvals(self):
        path = self.odir / "approvals.jsonl"
        return path.read_text() if path.exists() else ""

    def said(self):
        """Everything the kit wrote or could show, for the checks that a value never leaks."""
        return "".join(p.read_text(errors="replace") for p in self.state.rglob("*") if p.is_file())

    def nothing_went_out(self):
        self.assertEqual((self.gmail.posts, self.gmail.box), ([], []))

    def one(self):
        self.assertEqual((len(self.gmail.posts), len(self.gmail.box)), (1, 1))
        return self.gmail.box[0]

    def refused(self, mid):
        """The send verb refuses: 1, or 4 when what was approved isn't what would go out now, which voids the approval."""
        p = subprocess.run(self.argv("send", mid, desk="outbox"), env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertIn(p.returncode, (1, 4), p.stdout)
        self.assertTrue(p.stdout.startswith("FAIL "), p.stdout)

    def is_unclear(self, mid="m1"):
        self.assertEqual(self.row(mid)["state"], "delivery-unclear")
        before = len(self.gmail.posts)
        self.send(mid, rc=1)   # nothing sends it again: not the verb, not the tick
        self.tick()
        self.assertEqual(len(self.gmail.posts), before)

    # ---- it goes out once and is found in Sent

    def test_a_new_email_goes_out_once_and_is_found_in_sent(self):
        self.email(to=(PAT, LEE), cc=(KIM,))
        card = self.approved()
        for line in ("From: " + ME, "To: %s, %s" % (PAT, LEE), "Cc: " + KIM, "Subject: " + SUBJECT, "Reply: no, a new email"):
            self.assertIn(line, card.splitlines())
        self.assertNotIn("one person", card)
        self.assertIsNone(fleet_outbox_living.chat_kind("gmail:%s:%s" % (fleet_gmail_send.API, ME)))  # Gmail's own address too
        self.assertIn("OK sent", self.send("m1"))
        m = self.one()
        got = m["msg"]
        self.assertEqual([str(got[k]) for k in ("From", "To", "Cc", "Subject")], [ME, PAT + ", " + LEE, KIM, SUBJECT])
        self.assertEqual((got["Bcc"], got["In-Reply-To"], m["text"].replace("\r\n", "\n").rstrip("\n")), (None, None, TEXT))
        row = self.row("m1")
        self.assertEqual((row["state"], row["messageId"], row["sentProof"]), ("sent", "gmail:" + m["id"], "readback"))
        self.send("m1", rc=1)
        self.one()

    def test_a_reply_goes_into_its_thread(self):
        self.email(subject="Re: the plan", reply=(THREAD, PARENT))
        card = self.approved()
        self.assertIn("Reply: yes, in Gmail thread %s to message %s" % (THREAD, PARENT), card)
        self.send("m1")
        m = self.one()
        self.assertEqual((m["threadId"], str(m["msg"]["In-Reply-To"]), str(m["msg"]["References"])), (THREAD, PARENT, PARENT))
        self.assertEqual(self.row("m1")["state"], "sent")

    def test_only_its_own_message_is_looked_up(self):
        for how in ("ok", "drop"):
            with self.subTest(how):
                self.gmail.reset()
                self.gmail.how = how
                self.email("m-" + how, text=TEXT + how, extra=("--separate",))
                self.approved("m-" + how)
                self.send("m-" + how)
                m = self.one()
                for path in self.gmail.gets:
                    u = urllib.parse.urlsplit(path)
                    self.assertIn(u.path, ["/gmail/v1/users/me/profile", "/gmail/v1/users/me/messages/" + m["id"],
                                           "/gmail/v1/users/me/messages"])
                    if u.path.endswith("/messages"):
                        self.assertEqual(urllib.parse.parse_qs(u.query)["q"], ["rfc822msgid:" + m["mid"].strip("<>")])

    # ---- unclear, never twice

    def test_an_answer_that_is_lost_still_needs_the_message_in_sent(self):
        for how in ("drop", "slow", "accept-500", "odd"):
            for found in (True, False):
                with self.subTest(how=how, found=found):
                    self.gmail.reset()
                    self.gmail.how, self.gmail.hidden = how, 0 if found else 10 ** 6
                    mid = "%s-%s" % (how, found)
                    self.email(mid, text=TEXT + mid, extra=("--separate",))
                    self.approved(mid)
                    self.send(mid)
                    self.one()
                    if found:
                        self.assertEqual((self.row(mid)["state"], self.row(mid)["sentProof"]), ("sent", "readback"))
                    else:
                        self.is_unclear(mid)

    def test_a_refusal_of_unknown_meaning_is_unclear(self):
        for how in ("refuse-500", "refuse-408", "refuse-409", "cut-400", "page-403", "redirect"):
            with self.subTest(how):
                self.gmail.reset()
                self.gmail.how = how
                self.email("m-" + how, text=TEXT + how, extra=("--separate",))
                self.approved("m-" + how)
                self.send("m-" + how)
                self.assertEqual(len(self.gmail.posts), 1)
                self.is_unclear("m-" + how)

    def test_a_line_that_breaks_while_the_request_goes_out_is_unclear(self):
        """Some bytes left, so nobody can say what Gmail has: never `not sent`, never sent again."""
        self.gmail.how = "cut-request"
        self.email(text="A long line of words. " * 40000)  # more than the socket takes at once
        self.approved()
        self.send("m1")
        self.assertEqual((len(self.gmail.posts), self.gmail.box), (1, []))
        self.is_unclear()

    def test_a_certificate_that_is_not_right_gets_no_byte(self):
        """The host is fixed to Gmail's own, so this calls the sender's one POST itself. A good certificate is the control."""
        got = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                got.append(self.headers.get("Authorization"))
                self.rfile.read(int(self.headers["Content-Length"]))
                raw = b'{"id": "18aa000000000001"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        for name, trusted, goes in (("localhost", True, True), ("localhost", False, False), ("mail.example.com", True, False)):
            with self.subTest(name=name, trusted=trusted):
                got.clear()
                cert, key = str(self.root / "cert.pem"), str(self.root / "key.pem")
                subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=" + name,
                                "-addext", "subjectAltName=DNS:" + name, "-keyout", key, "-out", cert], check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
                (self.root / "none.pem").write_text("")
                srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
                srv.handle_error = lambda *a: None  # the client hangs up in the handshake: that is the point
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(cert, key)
                srv.socket = tls.wrap_socket(srv.socket, server_side=True)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    trust = {"SSL_CERT_FILE": cert if trusted else str(self.root / "none.pem"), "SSL_CERT_DIR": str(self.root)}
                    with unittest.mock.patch.dict(os.environ, trust):
                        args = ("https://localhost:%d" % srv.server_address[1], "Bearer " + TOKEN, b"{}")
                        if goes:
                            self.assertEqual(fleet_gmail_send.post(*args), "18aa000000000001")
                        else:
                            with self.assertRaises(fleet_gmail_send.NotSent):
                                fleet_gmail_send.post(*args)
                    self.assertEqual(len(got), 1 if goes else 0)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_the_look_in_sent_ends_on_time(self):
        """A search that comes back after the time is up isn't followed by another slow read."""
        clock, asked = [0.0], []

        def get(api, path, authorization):
            asked.append(path.split("?")[0])
            clock[0] += 20
            return 200, {"messages": [{"id": "18aa000000000001"}] if clock[0] >= 40 else []}
        with unittest.mock.patch.object(fleet_gmail_send, "get", get), \
                unittest.mock.patch.object(fleet_gmail_send, "time", unittest.mock.Mock(
                    monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))):
            self.assertIsNone(fleet_gmail_send.proven("", "", {}, "", "<1@example.com>", None))
        self.assertEqual(asked, ["messages", "messages"])

    def test_sent_that_shows_it_late_or_never(self):
        self.gmail.hidden = 2
        self.email()
        self.approved()
        self.send("m1")
        self.assertEqual(self.row("m1")["state"], "sent")
        self.gmail.reset()
        self.gmail.hidden = 10 ** 6  # Gmail said yes, Sent never shows it
        self.email("m2", text="another text")
        self.approved("m2")
        self.send("m2")
        self.one()
        self.is_unclear("m2")

    def test_a_different_message_in_sent_is_no_proof(self):
        def without(name):
            return lambda m: m.update(headers=[h for h in m["headers"] if h[0] != name])

        def other(name, value):
            return lambda m: m.update(headers=[(k, value if k == name else v) for k, v in m["headers"]])
        cases = {"cc dropped": without("Cc"), "other to": other("To", KIM), "other from": other("From", KIM),
                 "other subject": other("Subject", "Something else"), "other thread": lambda m: m.update(threadId="18bb"),
                 "a draft": lambda m: m.update(labels=["DRAFT"]),
                 "a bcc": lambda m: m["headers"].append(("Bcc", KIM)), "two tos": lambda m: m["headers"].append(("To", PAT))}
        for n, (name, change) in enumerate(cases.items()):
            with self.subTest(name):
                self.gmail.reset()
                self.gmail.change = change
                self.email("m%d" % n, cc=(LEE,), text=TEXT + name, reply=(THREAD, PARENT), extra=("--separate",))
                self.approved("m%d" % n)
                self.send("m%d" % n)
                self.one()
                self.is_unclear("m%d" % n)

    def test_a_server_that_names_its_own_message_id(self):
        self.gmail.own_ids = True
        self.email()
        self.approved()
        self.send("m1")
        self.assertEqual(self.row("m1")["state"], "sent")  # found by the id Gmail answered with
        self.gmail.how = "drop"
        self.email("m2", text="another text")
        self.approved("m2")
        self.send("m2")
        self.assertEqual(len(self.gmail.posts), 2)
        self.is_unclear("m2")  # no answer and no message with our id: only the human can tell

    def test_a_sender_killed_after_the_post_is_unclear(self):
        pid = self.root / "sender.pid"  # the sender runs the token command itself, which saves its parent's pid
        script = self.root / "token.sh"
        script.write_text('echo "$PPID" > "$1"\ncat "$2"\n')
        self.configure(token="cmd:/bin/sh %s %s %s" % (script, pid, self.root / "token"))
        self.email()
        self.approved()
        killed = []

        def kill():
            killed.append(int(pid.read_text()))
            os.kill(killed[0], signal.SIGKILL)
        self.gmail.on_post = kill
        self.send("m1", rc=1)
        self.gmail.on_post = None
        self.assertEqual((len(killed), len(self.gmail.posts)), (1, 1))
        self.is_unclear()

    def test_a_token_that_may_not_search(self):
        """The narrowest token: a normal answer is still proven by its id, and a lost one stays unclear."""
        self.gmail.no_search = True
        self.email()
        self.approved()
        self.send("m1")
        self.assertEqual((self.row("m1")["state"], self.row("m1")["sentProof"]), ("sent", "readback"))
        self.gmail.how = "drop"
        self.email("m2", text="second")
        self.approved("m2")
        self.send("m2")
        self.assertEqual((len(self.gmail.posts), len([x for x in self.gmail.gets if "messages?" in x])), (2, 1))
        self.is_unclear("m2")

    def test_the_token_goes_to_gmail_and_nowhere_else(self):
        """A proxy in the environment isn't used, and no other address is taken from outbox.json."""
        proxy = Gmail()
        try:
            for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
                self.env[name] = proxy.url
            self.env["no_proxy"] = self.env["NO_PROXY"] = ""
            self.email()
            self.approved()
            self.send("m1")
            self.one()
            self.assertEqual((proxy.posts, proxy.gets), ([], []))
        finally:
            proxy.srv.shutdown()
            proxy.srv.server_close()
        port = self.gmail.url.rsplit(":", 1)[1]
        for n, api in enumerate(("http://localhost:" + port, "http://gmail.googleapis.com", "https://mail.example.com",
                                 "https://gmail.googleapis.com.example.com", "http://127.0.0.1:%s@example.com" % port)):
            with self.subTest(api):
                self.gmail.reset()
                self.configure(block={"api": api, "account": ME, "auth": {"token": "cmd:cat %s" % (self.root / "token")}})
                self.email("n%d" % n, text=TEXT + str(n))
                self.assertEqual(self.preview("n%d" % n)["delivery"]["way"], "copy")
                self.send("n%d" % n, rc=1)
                self.assertEqual((self.gmail.posts, self.gmail.gets), ([], []))

    def test_an_unclear_email_holds_the_same_text_to_anybody_who_got_it(self):
        self.gmail.how, self.gmail.hidden = "drop", 10 ** 6
        self.email(to=(PAT,), cc=(LEE,))
        self.approved()
        self.send("m1")
        self.one()
        self.email("m2", to=(LEE.lower(),), subject="Another subject")
        card = self.fleet("preview", "m2", "--card", desk="decide", rc=1)
        self.assertIn("this text is held for this place by draft", card)
        self.assertEqual(len(self.gmail.posts), 1)

    def test_two_senders_at_the_same_moment(self):
        self.email()
        self.approved()
        argv = self.argv("send", "m1", desk="outbox")  # both under one stand-in lane: two of those race on its roster file
        both = ("import subprocess, sys\nruns = [subprocess.Popen(sys.argv[1:]) for _ in range(2)]\n"
                "print('RCS', sorted(p.wait() for p in runs))")
        k = argv.index("--") + 1
        p = subprocess.run(argv[:k] + [sys.executable, "-c", both] + argv[k:], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertIn("RCS [0, 1]", p.stdout)
        self.one()
        self.assertEqual(self.row("m1")["state"], "sent")

    # ---- nothing goes out

    def test_a_token_that_fails_sends_nothing_and_asks_auth(self):
        for name, token in (("expired", None), ("unresolved", "cmd:false")):
            with self.subTest(name):
                self.gmail.reset()
                self.configure(token=token)
                (self.root / "token").write_text("an-old-token")
                self.email("m-" + name, text=TEXT + name)
                self.approved("m-" + name)
                out = self.send("m-" + name, rc=1)
                self.assertIn("not sent, nothing typed", out)
                self.nothing_went_out()
                self.assertEqual(self.row("m-" + name)["state"], "verified")
                asked = [x for x in self.inbox("AUTH") if "outbox email send" in x]
                self.assertTrue(asked)
                self.assertNotIn("an-old-token", self.said())
                self.assertNotIn("SERVER-SAYS", self.said() + out)
                for p in (self.state / "inbox").glob("AUTH.jsonl"):
                    p.unlink()

    def test_the_wrong_account_sends_nothing(self):
        self.gmail.account = KIM  # the login behind the token is somebody else's
        self.email()
        self.approved()
        self.assertIn("another account", self.send("m1", rc=1))
        self.nothing_went_out()
        self.email("m2", account=KIM, text="other")  # and a draft for an account that isn't the configured one is no send
        card, _ = self.card("m2")
        self.assertIn("isn't sent from here", card)
        self.assertIn("m2", self.queue("send " + self.label, card, rc=1))
        self.nothing_went_out()

    def test_a_plain_refusal_sends_nothing(self):
        for how in ("refuse-400", "refuse-401", "refuse-403", "refuse-404", "refuse-429"):
            with self.subTest(how):
                self.gmail.reset()
                self.gmail.how = how
                self.email("m-" + how, text=TEXT + how, extra=("--separate",))
                self.approved("m-" + how)
                out = self.send("m-" + how, rc=1)
                self.assertIn("not sent, nothing typed", out)
                self.assertNotIn("SERVER-SAYS", out + self.said())
                self.assertEqual((len(self.gmail.posts), self.row("m-" + how)["state"]), (1, "verified"))
                self.assertIn("needs a new preview and a new send", out)
                self.gmail.how = "ok"  # Gmail was asked once, so this approval is done, even though nothing went out
                self.refused("m-" + how)
                self.assertEqual((len(self.gmail.posts), self.gmail.box), (1, []))
                self.approved("m-" + how)
                self.send("m-" + how)
                self.assertEqual((len(self.gmail.posts), self.row("m-" + how)["state"]), (2, "sent"))

    def test_a_send_that_never_asked_gmail_may_go_again(self):
        """The token was the trouble, so no request to send was made: the same approval still counts, once."""
        (self.root / "token").write_text("another-value")
        self.email()
        self.approved()
        self.assertIn("still counts for one retry", self.send("m1", rc=1))
        self.nothing_went_out()
        (self.root / "token").write_text(TOKEN)
        self.send("m1")
        self.one()
        self.assertEqual(self.row("m1")["state"], "sent")

    def test_any_change_after_the_approval_voids_it(self):
        base = dict(to=(PAT,), cc=(LEE,), reply=(THREAD, PARENT))
        changes = {"account": {"account": KIM}, "to": {"to": (KIM,)}, "one more to": {"to": (PAT, KIM)},
                   "case of to": {"to": (PAT.upper(),)}, "cc": {"cc": (KIM,)}, "no cc": {"cc": ()}, "subject": {"subject": "Other"},
                   "text": {"text": "Other words"}, "thread": {"reply": ("18c0ffee00000002", PARENT)},
                   "parent": {"reply": (THREAD, "<other@example.com>")}, "no thread": {"reply": None}}
        for n, (name, change) in enumerate(changes.items()):
            for verified in (True, False):
                with self.subTest(name, verified=verified):
                    mid = "m%d%s" % (n, "v" if verified else "")
                    self.email(mid, **{**base, "text": TEXT + mid})
                    self.approved(mid)
                    self.email(mid, **{**base, "text": TEXT + mid, **change}, verify=verified)
                    self.refused(mid)
                    self.nothing_went_out()
                    self.assertIn(self.row(mid)["state"], ("verified", "stale"))

    def test_an_edited_record_sends_nothing(self):
        """The same fields changed behind the kit's back: in the ledger, and in the approval row the sender reads."""
        good = {"account": ME, "to": [PAT], "cc": [LEE], "replyThread": THREAD, "replyMessage": PARENT}
        for n, change in enumerate(({"account": KIM}, {"to": [KIM]}, {"cc": []}, {"replyThread": "18c0ffee00000002"},
                                    {"replyMessage": "<other@example.com>"}, "subject",
                                    {"to": [KIM], "whole": True}, {"cc": [], "whole": True})):
            with self.subTest(change=change):
                whole = isinstance(change, dict) and change.pop("whole", False)  # the threadId changed along with it
                mid = "m%d" % n
                self.email(mid, cc=(LEE,), reply=(THREAD, PARENT), text=TEXT + mid)
                self.assertEqual(self.row(mid)["email"], good)
                self.approved(mid)
                ledger = (self.odir / "ledger.json").read_text()
                new = {"topic": "Other"} if change == "subject" else {"email": {**good, **change}}
                if whole:
                    new.update(threadId=fleet_gmail_send.key(new["email"]), chat=fleet_gmail_send.label(new["email"]))
                self.edit(mid, **new)
                self.send(mid, rc=1)
                (self.odir / "ledger.json").write_text(ledger)
                path = self.odir / "approvals.jsonl"
                rows = [json.loads(x) for x in path.read_text().splitlines()]
                rows[-1].update({"subject": "Other"} if change == "subject" else new)
                path.write_text("".join(json.dumps(r) + "\n" for r in rows))
                self.assertIn("doesn't match what the human approved, so nothing was sent", self.send(mid, rc=4))
                self.nothing_went_out()
                path.unlink()
                (self.odir / "ledger.json").unlink()

    def test_the_switch_or_the_origin_changed_after_the_approval(self):
        other = {"api": "http://127.0.0.1:9", "account": ME, "auth": {"token": "cmd:cat %s" % (self.root / "token")}}
        for n, change in enumerate(({"switch": False}, {"builtin": ()}, {"enabled": False}, {"block": other})):
            with self.subTest(change=change):
                self.configure()
                self.email("m%d" % n, text=TEXT + str(n))
                self.approved("m%d" % n)
                self.configure(**change)
                self.refused("m%d" % n)
                self.assertEqual((self.gmail.posts, self.gmail.gets), ([], []))
                self.assertEqual(self.row("m%d" % n)["state"], "verified")

    def test_the_switch_turned_off_while_the_token_is_fetched(self):
        """The last look at outbox.json is right before the POST: what the token command does here, the human could do."""
        script = self.root / "off.sh"
        script.write_text('sed \'s/"email": true/"email": false/\' "$1" > "$1.new" && mv "$1.new" "$1"\ncat "$2"\n')
        self.configure(token="cmd:/bin/sh %s %s %s" % (script, self.config, self.root / "token"))
        self.email()
        self.approved()
        self.assertIn("turned off", self.send("m1", rc=1))
        self.assertIs(json.loads(self.config.read_text())["switches"]["email"], False)
        self.nothing_went_out()
        self.assertEqual(self.row("m1")["state"], "verified")

    # ---- off by default

    def test_off_nothing_starts_and_send_n_is_refused_with_nothing_recorded(self):
        for n, off in enumerate(({"switch": False}, {"switch": True, "builtin": ()}, {"enabled": False},
                                 {"switch": False, "builtin": (), "block": {}})):
            with self.subTest(off=off):
                mid = "m%d" % n
                self.configure(token="cmd:touch %s" % (self.root / "token-asked"), **off)
                self.email(mid, text=TEXT + mid)
                card, _ = self.card(mid)
                self.assertIn("isn't sent from here", card)
                self.assertNotIn("To send exactly this", card)
                before = self.tree()
                out = self.queue("send " + self.label, card, rc=1)
                self.assertIn("draft %s is an email" % mid, out)
                self.assertIn("fleet outbox copy " + mid, out)
                self.assertNotIn("route", out)
                self.assertEqual(self.tree(), before)
                self.send(mid, rc=1)
                self.assertEqual((self.gmail.posts, self.gmail.gets, (self.root / "token-asked").exists()), ([], [], False))
                self.fleet("copy", mid)
                self.assertEqual((self.root / "clipboard").read_text(), TEXT + mid)

    def test_one_email_on_a_line_of_several_refuses_the_whole_line(self):
        self.configure(switch=False)
        self.email()
        self.ready("t1")
        cards = [re.search(r"^Send card: (\S+) (\S+) (\S+)$", self.card(x)[0], re.M).groups() for x in ("m1", "t1")]
        words = " ".join("send " + c[0] for c in cards)
        argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input"]
        p = subprocess.run(argv + [x for c in cards for x in ("--send-card", *c)] + ["--", words], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=60)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("draft m1 is an email", p.stdout)
        self.assertEqual(self.approvals(), "")

    def test_an_outbox_json_from_before_keeps_its_meaning(self):
        """switches.email may be there already, and email may be in send.apps: neither ever sent anything, nor does now."""
        run = [sys.executable, str(self.root / "adapter.py")]
        for n, cfg in enumerate(({"switches": {"email": True}}, {"switches": {"email": True}, "send": {
                "enabled": True, "snapshot": True, "command": run + ["send", "{id}", "{approval_file}"], "apps": ["email", "teams"]}})):
            with self.subTest(cfg=cfg):
                self.config.write_text(json.dumps({"copy": {"command": run + ["copy", "{body_file}"]}, **cfg}))
                self.add("m%d" % n, "for Pat", app="email", thread=None, chat="Pat %d" % n)
                self.fleet("verify", "m%d" % n)
                shown = self.preview("m%d" % n)
                self.assertEqual(shown["delivery"], {"way": "copy", "reason": "the fleet doesn't send email"})
                self.assertNotIn("subject", shown)
                self.send("m%d" % n, rc=1)
                self.assertEqual(self.sent(), [])
                self.fleet("copy", "m%d" % n)
                self.assertEqual((self.root / "clipboard").read_text(), "for Pat")

    def test_an_email_with_no_account_goes_by_copy(self):
        self.add("m1", "for Pat", app="email", thread=None, chat="Pat")
        self.fleet("verify", "m1")
        shown = self.preview("m1")
        self.assertEqual(shown["delivery"]["way"], "copy")
        self.assertIn("--account", shown["delivery"]["reason"])

    def test_copy_only_emails_hold_each_other_as_before(self):
        """Two drafts from before this feature, same words, different people: one doesn't hold the other."""
        for n, (one, two) in enumerate((("thr-A", "thr-B"), ("pat@example.com", "kim@example.com"))):
            for block in ({}, None):
                with self.subTest(one, block=block):
                    self.configure(switch=False, builtin=() if block == {} else ("email",), **({"email": {}} if block == {} else {}))
                    a, b = "a%d%s" % (n, block is None), "b%d%s" % (n, block is None)
                    text = "Same words %s %s" % (n, block is None)
                    self.add(a, text, app="email", thread=one, chat="Pat")
                    self.add(b, text, app="email", thread=two, chat="Kim")
                    self.fleet("verify", a)
                    self.fleet("verify", b)
                    self.fleet("copy", a, desk="human")
                    self.assertEqual(self.preview(b)["delivery"]["way"], "copy")
                    self.assertIn("is on the clipboard", self.fleet("copy", b, desk="human"))

    # ---- what a draft may hold

    def test_what_a_draft_may_not_hold(self):
        plan = self.root / "plan.txt"
        plan.write_text("x")
        cases = {
            "bcc": (dict(extra=("--bcc", KIM)), "bcc"), "attachment": (dict(extra=("--attachment", str(plan))), "attachment"),
            "newline in to": (dict(to=("pat@example.com\nBcc: kim@example.com",)), "address"),
            "display name": (dict(to=("Pat <pat@example.com>",)), "address"),
            "two in one": (dict(to=("pat@example.com,kim@example.com",)), "address"),
            "look-alike": (dict(to=("p\u0430t@example.com",)), "address"), "no domain": (dict(to=("pat",)), "address"),
            "account": (dict(account="Me <me@example.com>"), "address"), "cc": (dict(cc=("kim@example.com\r",)), "address"),
            "twice": (dict(to=(PAT,), cc=(PAT.upper(),)), "twice"),
            "newline in subject": (dict(subject="Hi\nBcc: kim@example.com"), "subject"),
            "hidden in subject": (dict(subject="Hi\u202eyou"), "subject"), "separator": (dict(subject="Hi\u2028you"), "subject"),
            "no subject": (dict(subject=None), "subject"), "spaces": (dict(subject=" Hi "), "subject"),
            "half a reply": (dict(extra=("--reply-thread", THREAD)), "--reply-message"),
            "reply thread": (dict(reply=("../profile", PARENT)), "--reply-thread"),
            "reply message": (dict(reply=(THREAD, "<a@b>\r\nBcc: x@example.com")), "--reply-message"),
            "other label": (dict(chat="Pat"), "--chat"), "thread": (dict(extra=("--thread", "t-1")), "--thread"),
            "mention": (dict(extra=("--mention", "Pat")), "mention"),
            "bidi text": (dict(text="pay \u202eexample"), "text"), "nul text": (dict(text="a\x07b"), "text")}
        for name, (kw, word) in cases.items():
            with self.subTest(name):
                self.assertIn(word, self.email("bad", rc=1, **kw))
        self.assertFalse((self.odir / "ledger.json").exists() and "bad" in self.ledger())
        self.assertIn("--app email", self.fleet("add", "bad", "--app", "teams", "--chat", PAT, "--to", PAT, "--account", ME,
                                                "--text-file", "-", text="x", rc=1))

    def test_only_real_line_ends_become_line_ends(self):
        """What the card shows as one line with a mark in it arrives as one line with that mark."""
        mail = {"account": ME, "to": [PAT], "cc": [], "replyThread": None, "replyMessage": None}
        raw = fleet_gmail_send.message(mail, "Hi", "one\u2028still one\u2029still\ntwo\r\nthree\rfour", "<1@example.com>")
        self.assertEqual(email.message_from_bytes(raw).get_payload(decode=True).decode(),
                         "one\u2028still one\u2029still\r\ntwo\r\nthree\r\nfour\r\n")

    def test_a_subject_that_looks_encoded_arrives_as_written(self):
        for n, subject in enumerate(("=?utf-8?q?Hi=0ABcc:_kim@example.com?=", "x" * 200, "\u00e9" * 200)):
            with self.subTest(subject=subject[:20]):
                self.email("m%d" % n, subject=subject, text=TEXT + str(n))
                self.approved("m%d" % n)
                self.send("m%d" % n)
                self.assertEqual(self.row("m%d" % n)["state"], "sent")
                raw = self.gmail.box[-1]["msg"]
                self.assertIsNone(raw["Bcc"])

    def test_an_update_keeps_what_it_does_not_name(self):
        self.email(cc=(LEE,))
        self.fleet("add", "m1", "--chat", PAT, "--text-file", "-", text="New words")
        row = self.row("m1")
        self.assertEqual((row["email"]["cc"], row["topic"]), ([LEE], SUBJECT))
        self.add("m2", "old words \u202e turned", "--separate", app="email", thread=None, chat=PAT)  # its text was never checked for an email
        self.assertIn("reading order", self.email("m2", text=None, rc=1))
        self.fleet("add", "m2", "--chat", PAT, "--separate", "--sha", "a" * 64)  # a hash of another text doesn't get around it
        self.assertIn("needs its text", self.email("m2", text=None, rc=1))
        self.assertIn("needs its text", self.email("m3", text=None, extra=("--separate",), rc=1))
        self.assertIsNone(self.row("m2").get("email"))
        self.assertEqual(json.loads(row["threadId"][len("email:"):]), [ME, [PAT], [LEE], None, None])  # its place has it all
        self.fleet("add", "m1", "--chat", "Pat", "--text-file", "-", text="New words", rc=1)
        self.fleet("add", "m1", "--chat", PAT, "--app", "teams", "--text-file", "-", text="New words", rc=1)
        self.fleet("add", "m1", "--chat", PAT, "--topic", "two\nlines", rc=1)
        self.assertEqual(self.row("m1"), row)

    def test_two_emails_to_the_same_people_never_become_one(self):
        self.email()
        self.email("m2", text="second", subject="Second", extra=("--join", "m1"), rc=1)
        self.email("m2", text="second", subject="Second")
        self.assertEqual((self.row("m1")["topic"], self.row("m2")["topic"]), (SUBJECT, "Second"))

    def test_nothing_private_in_argv_logs_or_errors(self):
        """Every process started while a send runs, sampled from the server's side, and all the kit wrote."""
        seen = []
        self.gmail.on_post = lambda: seen.append(subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True,
                                                                encoding="utf-8", errors="replace").stdout)
        self.email()
        self.approved()
        out = self.send("m1")
        mine = "\n".join(x for x in seen[0].splitlines() if str(self.root) in x or "fleet_gmail_send" in x)
        self.assertIn("fleet_gmail_send", mine)
        for secret in (TOKEN, PAT, "the numbers are in the sheet", SUBJECT):
            self.assertNotIn(secret, mine)
        self.assertNotIn(TOKEN, self.said() + out)
        log = (self.odir / "log.jsonl").read_text()
        self.assertIn('"event": "sent"', log)
        for private in ("the numbers are in the sheet", "@example.com", "Quarterly"):
            self.assertNotIn(private, log)

    def test_the_unclear_card_names_all_of_it(self):
        self.gmail.how, self.gmail.hidden = "drop", 10 ** 6
        self.email(cc=(LEE,))
        self.approved()
        self.send("m1")
        card, _ = self.card("m1")
        for line in ("From: " + ME, "To: " + PAT, "Cc: " + LEE, "Subject: " + SUBJECT):
            self.assertIn(line, card.splitlines())
        self.assertIn("won't be tried again", card)


if __name__ == "__main__":
    unittest.main()
