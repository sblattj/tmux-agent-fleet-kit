"""Tests for the identity check before `fleet auth end --result ok` (#714, lib/fleet_auth_identity.py).

A sign-in with a saved login that belonged to another person was reported ok, because nothing checked whose account
got signed in. Every case runs bin/fleet-auth against a temp FLEET_STATE with stubs: a stub gh (FLEET_AUTH_GH), a stub
CLI whoami, and a stub CDP browser (one page whose websocket answers Runtime.evaluate) for web sites. Handles are
invented (example-user, other-user); no real account, sign-in, browser or credential is touched."""
import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FA = os.path.join(ROOT, "bin", "fleet-auth")
TOKEN = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"  # fake, shaped like a GitHub PAT
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


class StubCDP:
    """A stub CDP browser: GET /json/list lists one page on http://127.0.0.1:PORT/app; its websocket answers each
    Runtime.evaluate with `profile` (as the JSON text a same-origin profile read returns) when the expression makes a
    request, else `menu` (the account menu's text). None answers null."""

    def __init__(self):
        self.profile = None
        self.menu = None
        self.exprs = []
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        self.base = "http://127.0.0.1:%d" % self.port
        self.stop = False
        self.t = threading.Thread(target=self.loop, daemon=True)
        self.t.start()

    def close(self):
        self.stop = True
        try:
            self.srv.close()
        except OSError:
            pass

    def loop(self):
        while not self.stop:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    def serve(self, c):
        try:
            c.settimeout(5)
            head = b""
            while b"\r\n\r\n" not in head:
                b = c.recv(1)
                if not b:
                    return
                head += b
            line = head.split(b"\r\n", 1)[0].decode()
            if " /json/list " in line:
                body = json.dumps([{"id": "P1", "type": "page", "url": self.base + "/app",
                                    "webSocketDebuggerUrl": "ws://127.0.0.1:%d/devtools/page/P1" % self.port}]).encode()
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                          b"Connection: close\r\n\r\n" % len(body) + body)
                return
            key = [ln.split(b":", 1)[1].strip() for ln in head.split(b"\r\n") if ln.lower().startswith(b"sec-websocket-key")]
            if not key:  # /json/version: this stub has no browser websocket, so only /json/list lists its tab
                c.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            acc = base64.b64encode(hashlib.sha1(key[0] + WS_GUID.encode()).digest())
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      b"Sec-WebSocket-Accept: " + acc + b"\r\n\r\n")

            def recv(n):
                b = b""
                while len(b) < n:
                    x = c.recv(n - len(b))
                    if not x:
                        raise OSError("closed")
                    b += x
                return b
            while True:  # a real tab keeps its websocket open for more calls (#921 probes first, then reads)
                b0, b1 = recv(2)
                n = b1 & 0x7F
                if n == 126:
                    n = int.from_bytes(recv(2), "big")
                m = recv(4)
                data = bytes(x ^ m[i % 4] for i, x in enumerate(recv(n)))
                if b0 & 0x0F == 8:
                    return
                msg = json.loads(data.decode())
                expr = msg["params"]["expression"]
                self.exprs.append(expr)
                v = (json.dumps(self.profile) if self.profile is not None else None) if "XMLHttpRequest" in expr \
                    else self.menu
                out = json.dumps({"id": msg["id"], "result": {"result": {"type": "string", "value": v}}}).encode()
                hdr = bytes([0x81]) + (bytes([len(out)]) if len(out) < 126 else bytes([126]) + len(out).to_bytes(2, "big"))
                c.sendall(hdr + out)
        except OSError:
            pass
        finally:
            c.close()


class TabsCDP:
    """A stub CDP browser with several targets (#921): /json/list, /json/version, a browser websocket that answers
    Target.getTargets, and one websocket per target at /devtools/page/<id>. targets: [{id, type, login, mode, in_list,
    in_get}]. mode "answer" replies to every Runtime.evaluate (the profile read gets {"login": login}, null when login
    is None; anything else gets "1"); mode "stall" completes the handshake and never replies (a frozen or dead tab). A
    hidden cdp-toolkit tab is type "other", and may be only in Target.getTargets."""

    def __init__(self, targets):
        from http.server import BaseHTTPRequestHandler
        self.targets = targets
        self.evals = []  # (target id, expression)
        self.browser_calls = []
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, obj):
                b = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                host = "127.0.0.1:%d" % fake.port
                if self.path.startswith("/json/list") or self.path == "/json":
                    self._json([{"id": t["id"], "type": t["type"], "url": fake.base + "/app",
                                 "webSocketDebuggerUrl": "ws://%s/devtools/page/%s" % (host, t["id"])}
                                for t in fake.targets if t.get("in_list", True)])
                elif self.path.startswith("/json/version"):
                    self._json({"Browser": "Stub/1", "webSocketDebuggerUrl": "ws://%s/devtools/browser/stub" % host})
                elif self.headers.get("Upgrade", "").lower() == "websocket":
                    self._ws()
                else:
                    self.send_error(404)

            def _ws(self):
                acc = base64.b64encode(hashlib.sha1((self.headers.get("Sec-WebSocket-Key", "") + WS_GUID).encode())
                                       .digest()).decode()
                self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                                  "Sec-WebSocket-Accept: %s\r\n\r\n" % acc).encode())
                self.wfile.flush()
                sock = self.connection
                sock.settimeout(30)
                self.close_connection = True
                try:
                    if self.path.startswith("/devtools/browser/"):
                        while True:
                            op, msg = _read_frame(sock)
                            if op == 8:
                                return
                            fake.browser_calls.append(msg.get("method"))
                            if msg.get("method") == "Target.getTargets":
                                _send_frame(sock, {"id": msg["id"], "result": {"targetInfos": [
                                    {"targetId": t["id"], "type": t["type"], "url": fake.base + "/app",
                                     "attached": False} for t in fake.targets if t.get("in_get", True)]}})
                            else:
                                _send_frame(sock, {"id": msg["id"], "error": {"code": -32601, "message": "no"}})
                    tid = self.path.rsplit("/", 1)[-1]
                    t = next((x for x in fake.targets if x["id"] == tid), None)
                    while t:
                        op, msg = _read_frame(sock)
                        if op == 8:
                            return
                        expr = (msg.get("params") or {}).get("expression") or ""
                        fake.evals.append((tid, expr))
                        if t.get("mode") == "stall":
                            continue
                        if "XMLHttpRequest" in expr:
                            v = json.dumps({"login": t["login"]}) if t.get("login") is not None else None
                        else:
                            v = "1"
                        _send_frame(sock, {"id": msg["id"], "result": {"result": {"type": "string", "value": v}}})
                except (OSError, ValueError):
                    pass

        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def read_in(self):
        """The target ids the profile read ran in, in order."""
        return [tid for tid, e in self.evals if "XMLHttpRequest" in e]


def _read_frame(sock):
    def recv(n):
        b = b""
        while len(b) < n:
            x = sock.recv(n - len(b))
            if not x:
                raise OSError("closed")
            b += x
        return b
    b0, b1 = recv(2)
    n = b1 & 0x7F
    if n == 126:
        n = int.from_bytes(recv(2), "big")
    elif n == 127:
        n = int.from_bytes(recv(8), "big")
    m = recv(4) if b1 & 0x80 else None
    data = recv(n)
    if m:
        data = bytes(x ^ m[i % 4] for i, x in enumerate(data))
    return b0 & 0x0F, (json.loads(data.decode()) if b0 & 0x0F == 1 else None)


def _send_frame(sock, obj):
    out = json.dumps(obj).encode()
    n = len(out)
    hdr = bytes([0x81]) + (bytes([n]) if n < 126 else bytes([126]) + n.to_bytes(2, "big") if n < 65536
                           else bytes([127]) + n.to_bytes(8, "big"))
    sock.sendall(hdr + out)


class IdentityCase(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="authid.")
        self.bin = os.path.join(self.st, "stubbin")
        os.makedirs(self.bin)
        self.who = os.path.join(self.st, "who")  # what every stub whoami prints
        self.set_who("example-user")
        self.gh = self.stub("gh", 'echo "$@" >> "%s/gh-args"; cat "%s"' % (self.st, self.who))
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLEET_", "CDP_")) and k not in ("TMUX", "TMUX_PANE", "GH_TOKEN", "GITHUB_TOKEN")}
        self.env.update(FLEET_STATE=self.st, FLEET_TMUX_SOCKET="authid-%d" % os.getpid(), FLEET_AUTH_GH=self.gh,
                        FLEET_AUTH_WHOAMI_SECS="5", FLEET_AUTH_CDP_BASE="http://127.0.0.1:9")
        self.cdp = None

    def tearDown(self):
        if self.cdp:
            self.cdp.close()
        shutil.rmtree(self.st, ignore_errors=True)

    def set_who(self, v):
        with open(self.who, "w") as f:
            f.write(v + "\n")

    def stub(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n%s\n" % body)
        os.chmod(p, 0o755)
        return p

    def write_map(self, sites):
        os.makedirs(os.path.join(self.st, "auth"), exist_ok=True)
        with open(os.path.join(self.st, "auth", "identities.json"), "w") as f:
            json.dump({"sites": sites} if isinstance(sites, list) else sites, f)

    def run_fa(self, *args, role="auth", name="AUTH"):
        env = dict(self.env, FLEET_ROLE=role, FLEET_NAME=name)
        p = subprocess.run([FA] + list(args), env=env, capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", p.stdout + p.stderr)
        return p.returncode, p.stdout + p.stderr

    def log(self):
        return read_jsonl(os.path.join(self.st, "auth", "auth-log.jsonl"))

    def ended(self, rid="A1"):
        r = [x for x in self.log() if x.get("id") == rid and x.get("event") == "ended"]
        return r[-1] if r else None

    def lane_texts(self, lane="W1"):
        return [r.get("text") for r in read_jsonl(os.path.join(self.st, "inbox", lane + ".jsonl"))]

    def slot(self):
        p = os.path.join(self.st, "auth", "slot.json")
        return json.load(open(p)) if os.path.exists(p) else None

    def status(self):
        rc, out = self.run_fa("status", "--json")
        self.assertEqual(rc, 0, out)
        return json.loads(out)

    def begin(self, *extra, what="git host sign-in"):
        rc, out = self.run_fa("begin", "--what", what, "--for", "W1", *extra)
        self.assertEqual(rc, 0, out)
        return out


def desk_line(rid, service, lane):
    return ("AUTH %s wrong account: the %s sign-in for %s did not land on the expected account "
            "(details: fleet auth log)" % (rid, service, lane))


class TestGitHost(IdentityCase):
    def setUp(self):
        super().setUp()
        self.write_map([{"site": "git.example.test", "kind": "git-host", "expect": "example-user"}])

    def test_match_is_ok_with_the_identity_on_the_row(self):
        self.begin("--site", "git.example.test")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 0, out)
        self.assertIn("OK A1 ok: git host sign-in, signed in as example-user on git.example.test (the expected account)",
                      out)
        e = self.ended()
        self.assertEqual((e["result"], e["identity"], e["identityMatch"], e["site"]),
                         ("ok", "example-user", "match", "git.example.test"))
        self.assertIn("api user --hostname git.example.test --jq .login", open(os.path.join(self.st, "gh-args")).read())
        self.assertEqual(self.status()["verdicts"]["A1"], "assumed-expected")
        self.assertEqual(self.lane_texts()[-1], "AUTH A1 ok: git host sign-in")
        self.assertIsNone(self.slot())

    def test_mismatch_is_the_wrong_account_logged_refused_and_the_lane_told(self):
        self.set_who("other-user")
        self.begin("--site", "git.example.test")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertIn("FAIL A1 signed in as the wrong account: git host sign-in is other-user on git.example.test, "
                      "expected example-user", out)
        e = self.ended()
        self.assertEqual((e["result"], e["identity"], e["identityMatch"], e["expected"]),
                         ("wrong-account", "other-user", "mismatch", "example-user"))
        st = self.status()
        self.assertEqual(st["verdicts"]["A1"], "wrong-account")
        self.assertIsNone(st["slot"], "a mismatch still closes the sign-in")
        t = self.lane_texts()[-1]
        self.assertIn("AUTH A1 wrong-account: git host sign-in signed in as the wrong account (other-user, expected "
                      "example-user); do not use this session", t)
        self.assertFalse(t.startswith("AUTH A1 ok"), "never reads as ok to a waiting lane")
        rc, text = self.run_fa("status")
        self.assertIn("wrong account: A1", text)

    def test_the_site_comes_from_what_when_begin_named_none(self):
        self.set_who("other-user")
        self.begin(what="restore token on git.example.test for W1")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.ended()["site"], "git.example.test")

    def test_a_site_matches_what_only_as_a_whole_name(self):
        self.write_map([{"site": "git", "kind": "git-host", "expect": "example-user"}])
        self.set_who("other-user")
        self.begin(what="restore token on git.example.test for W1")  # "git" is part of a name here, not the name
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ended()["identityMatch"], "unverified")
        self.begin(what="restore token on git for W1")
        rc, out = self.run_fa("end", "A2", "--result", "ok")
        self.assertEqual(rc, 4, out)

    def test_end_site_overrides_and_handle_match_ignores_case(self):
        self.set_who("Example-User")
        self.begin()
        rc, out = self.run_fa("end", "A1", "--result", "ok", "--site", "git.example.test")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ended()["identityMatch"], "match")

    def test_a_whoami_with_no_answer_is_refused_and_keeps_the_slot(self):
        self.stub("gh", "exit 1")
        self.begin("--site", "git.example.test")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 1, out)
        self.assertIn("could not read whose account it landed on", out)
        self.assertIsNone(self.ended(), "nothing logged")
        self.assertEqual(self.slot()["id"], "A1", "the slot is still AUTH's")
        rc, out = self.run_fa("end", "A1", "--result", "failed", "--note", "whoami down")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ended()["result"], "failed")
        self.assertNotIn("identityMatch", self.ended(), "a failed sign-in runs no check")

    def test_an_answer_shaped_like_a_secret_is_never_logged(self):
        self.set_who(TOKEN)
        self.begin("--site", "git.example.test")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 1, out)
        self.assertIn("shaped like a secret", out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn(TOKEN, open(os.path.join(self.st, "auth", "auth-log.jsonl")).read())


class TestUnverified(IdentityCase):
    def test_no_map_is_ok_unverified_said_plainly(self):
        self.begin("--site", "git.example.test")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 0, out)
        self.assertIn("OK A1 ok-unverified: git host sign-in; whose account it landed on was NOT checked: no expected "
                      "account configured for site git.example.test", out)
        e = self.ended()
        self.assertEqual((e["result"], e["identityMatch"]), ("ok", "unverified"))
        self.assertNotIn("identity", e)
        self.assertTrue(self.lane_texts()[-1].startswith("AUTH A1 ok-unverified: git host sign-in (no expected account"))
        self.assertEqual(self.status()["verdicts"]["A1"], "assumed-expected")
        self.assertFalse(os.path.exists(os.path.join(self.st, "gh-args")), "no whoami ran")

    def test_a_site_not_in_the_map_and_no_site_at_all(self):
        self.write_map([{"site": "git.example.test", "kind": "git-host", "expect": "example-user"}])
        self.begin("--site", "tracker.example.test", what="tracker")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertIn("ok-unverified", out)
        self.begin(what="chat app")
        rc, out = self.run_fa("end", "A2", "--result", "ok")
        self.assertIn("OK A2 ok-unverified: chat app; whose account it landed on was NOT checked: no site named", out)
        self.assertEqual(self.ended("A2")["identityMatch"], "unverified")

    def test_a_malformed_map_is_refused(self):
        self.write_map({"sites": [{"site": "x.example.test", "kind": "web", "expect": "example-user"}]})
        self.begin("--site", "x.example.test")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 1, out)
        self.assertIn("needs a whoami", out)
        self.assertIsNone(self.ended())


class TestCli(IdentityCase):
    def test_cli_whoami_json_field_and_an_email_is_masked(self):
        cli = self.stub("examplecli", 'printf \'{"user": {"name": "%s"}}\' "$(cat "%s")"' % ("%s", self.who))
        self.write_map([{"site": "cloud-cli", "kind": "cli", "expect": ["example-user@example.test"],
                         "whoami": {"cmd": [cli, "whoami"], "field": "user.name"}}])
        self.set_who("other.person@example.test")
        self.begin(what="cloud-cli sign-in")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        e = self.ended()
        self.assertEqual((e["identity"], e["expected"]), ("oth***@example.test", "exa***@example.test"))
        raw = open(os.path.join(self.st, "auth", "auth-log.jsonl")).read()
        self.assertNotIn("other.person@", raw)
        self.assertNotIn("example-user@", raw)
        self.set_who("example-user@example.test")
        self.begin(what="cloud-cli sign-in")
        rc, out = self.run_fa("end", "A2", "--result", "ok")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.ended("A2")["identityMatch"], self.ended("A2")["identity"]),
                         ("match", "exa***@example.test"))


class TestWeb(IdentityCase):
    def setUp(self):
        super().setUp()
        self.cdp = StubCDP()
        self.env["FLEET_AUTH_CDP_BASE"] = self.cdp.base
        self.site = "127.0.0.1:%d" % self.cdp.port

    def test_profile_endpoint_read_in_the_signed_in_tab(self):
        self.write_map([{"site": self.site, "kind": "web", "expect": "example-user",
                         "whoami": {"url": self.cdp.base + "/api/me", "field": "login"}}])
        self.cdp.profile = {"login": "example-user"}
        self.begin("--site", self.site, "--flow", "session", what="tracker")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ended()["identityMatch"], "match")
        self.assertIn("/api/me", self.cdp.exprs[-1])
        self.cdp.profile = {"login": "other-user"}
        self.begin("--site", self.site, "--flow", "session", what="tracker")
        rc, out = self.run_fa("end", "A2", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.ended("A2")["identity"], "other-user")

    def test_account_menu_read(self):
        self.write_map([{"site": self.site, "kind": "web", "expect": "example-user",
                         "whoami": {"selector": "[data-testid=account-handle]"}}])
        self.cdp.menu = "  other-user \n"
        self.begin("--site", self.site, "--flow", "session", what="wiki")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertIn("account-handle", self.cdp.exprs[-1])
        self.assertEqual(self.ended()["identityMatch"], "mismatch")

    def test_no_tab_on_the_site_is_refused(self):
        self.write_map([{"site": "wiki.example.test", "kind": "web", "expect": "example-user",
                         "whoami": {"selector": "#me"}}])
        self.begin("--site", "wiki.example.test", "--flow", "session", what="wiki")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 1, out)
        self.assertIn("no open tab on wiki.example.test", out)
        self.assertEqual(self.cdp.exprs, [], "nothing evaluated in another site's tab")

    def test_a_password_sign_in_reads_its_own_browser_not_the_cdp_one(self):
        """#714: --flow password runs in a throwaway profile; the CDP browser's tab is another session."""
        self.write_map([{"site": self.site, "kind": "web", "expect": "example-user",
                         "whoami": {"url": self.cdp.base + "/api/me", "field": "login"}}])
        self.cdp.profile = {"login": "example-user"}
        self.env["FLEET_AUTH_CDP_BASE"] = "http://127.0.0.1:9"  # the everyday browser: must not be read
        self.begin("--site", self.site, "--flow", "password", what="tracker")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 0, out)
        self.assertIn("OK A1 ok-unverified", out)
        self.assertIn("own browser profile", out)
        self.assertEqual(self.ended()["identityMatch"], "unverified")
        self.assertEqual(self.cdp.exprs, [], "no read in a browser the sign-in did not use")
        self.cdp.profile = {"login": "other-user"}
        self.begin("--site", self.site, "--flow", "password", what="tracker")
        rc, out = self.run_fa("end", "A2", "--result", "ok", "--cdp-base", self.cdp.base)
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.ended("A2")["identityMatch"], "mismatch")


HID = "A1B2C3D4E5F60718293A4B5C6D7E8F90"  # target ids are hex, as Target.getTargets gives them
VIS = "0F1E2D3C4B5A69788796A5B4C3D2E1F0"
DEAD = "DEADBEEFDEADBEEFDEADBEEFDEADBEEF"
LNK = "1234567890ABCDEF1234567890ABCDEF"


class TestWebTabs(IdentityCase):
    """#921: the signed-in tab may be a hidden cdp-toolkit tab (type other, or only in Target.getTargets), and a dead
    tab listed first must be skipped fast, all inside one deadline (FLEET_AUTH_WHOAMI_SECS, 5 s here)."""

    def use(self, targets):
        self.cdp = TabsCDP(targets)
        self.env["FLEET_AUTH_CDP_BASE"] = self.cdp.base
        self.site = "127.0.0.1:%d" % self.cdp.port
        self.write_map([{"site": self.site, "kind": "web", "expect": "example-user",
                         "whoami": {"url": self.cdp.base + "/api/me", "field": "login"}}])
        self.begin("--site", self.site, "--flow", "session", what="tracker")

    def end_ok(self, rid="A1"):
        t0 = time.monotonic()
        rc, out = self.run_fa("end", rid, "--result", "ok")
        return rc, out, time.monotonic() - t0

    def test_a_hidden_tab_listed_as_other_is_read(self):
        self.use([{"id": HID, "type": "other", "login": "example-user"}])
        rc, out, _ = self.end_ok()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ended()["identityMatch"], "match")
        self.assertEqual(self.cdp.read_in(), [HID])

    def test_a_tab_only_in_target_get_targets_is_read(self):
        self.use([{"id": HID, "type": "other", "login": "example-user", "in_list": False}])
        rc, out, _ = self.end_ok()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ended()["identityMatch"], "match")
        self.assertEqual(self.cdp.browser_calls, ["Target.getTargets"], "nothing but the listing on the browser")

    def test_a_dead_tab_listed_first_is_skipped_fast(self):
        self.env["FLEET_AUTH_WHOAMI_SECS"] = "20"  # with no probe the stall would cost 10 s or more
        self.use([{"id": DEAD, "type": "page", "mode": "stall"}, {"id": VIS, "type": "page", "login": "example-user"}])
        rc, out, secs = self.end_ok()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ended()["identityMatch"], "match")
        self.assertLess(secs, 8, "the dead tab was not skipped by the probe")
        self.assertIn((DEAD, "1"), self.cdp.evals, "the dead tab was tried first, not sorted away")
        self.assertNotIn(DEAD, self.cdp.read_in(), "the profile read never ran in the dead tab")

    def test_a_tab_with_no_answer_falls_through_to_the_next(self):
        self.use([{"id": VIS, "type": "page", "login": None}, {"id": HID, "type": "page", "login": "other-user"}])
        rc, out, _ = self.end_ok()
        self.assertEqual(rc, 4, out)  # the second tab's answer counts, and it is the wrong account
        self.assertEqual(self.ended()["identity"], "other-user")

    def test_the_linked_tab_then_hidden_tabs_come_first(self):
        self.use([{"id": VIS, "type": "page", "login": "other-user"}, {"id": HID, "type": "other", "login": "example-user"}])
        rc, out, _ = self.end_ok()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cdp.read_in(), [HID])
        self.begin("--site", self.site, "--flow", "session", what="tracker")
        self.cdp.targets.append({"id": LNK, "type": "page", "login": "example-user"})
        rc, out = self.run_fa("tab", LNK)
        self.assertEqual(rc, 0, out)
        rc, out, _ = self.end_ok("A2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.cdp.read_in()[-1], LNK)

    def test_every_tab_dead_is_refused_inside_the_bound(self):
        self.use([{"id": DEAD, "type": "page", "mode": "stall"}, {"id": HID, "type": "other", "mode": "stall"},
                  {"id": VIS, "type": "page", "mode": "stall"}])
        rc, out, secs = self.end_ok()
        self.assertEqual(rc, 1, out)
        self.assertIn("did not answer", out)
        self.assertIsNone(self.ended(), "nothing logged")
        self.assertLess(secs, 8, "kept inside one deadline")

    def test_a_tab_on_another_port_is_never_read(self):
        self.cdp = TabsCDP([{"id": HID, "type": "other", "login": "example-user"}])
        self.env["FLEET_AUTH_CDP_BASE"] = self.cdp.base
        self.write_map([{"site": "127.0.0.1:9", "kind": "web", "expect": "example-user",
                         "whoami": {"url": "http://127.0.0.1:9/api/me", "field": "login"}}])
        self.begin("--site", "127.0.0.1:9", "--flow", "session", what="tracker")
        rc, out, _ = self.end_ok()
        self.assertEqual(rc, 1, out)
        self.assertIn("no open tab on 127.0.0.1", out)
        self.assertEqual(self.cdp.evals, [], "nothing evaluated in another site's tab")

class TestVerifiedByTheCaller(IdentityCase):
    def test_restore_and_claude_login_pass_what_they_checked(self):
        self.write_map([{"site": "git.example.test", "kind": "git-host", "expect": "example-user"}])
        self.stub("gh", "exit 1")  # a second read would be refused: the caller's own check is used instead
        self.begin("--site", "git.example.test")
        code = ("import sys; sys.path.insert(0, %r); import fleet_auth as A; "
                "A.end('A1', 'ok', note='mint, expires never', verified={'identity': 'example-user@example.test', "
                "'identityMatch': 'match', 'site': 'git.example.test'})" % os.path.join(ROOT, "lib"))
        p = subprocess.run([sys.executable, "-c", code], env=dict(self.env, FLEET_ROLE="auth", FLEET_NAME="AUTH"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        e = self.ended()
        self.assertEqual((e["result"], e["identityMatch"], e["identity"]), ("ok", "match", "exa***@example.test"))


class TestDeskToldOfAWrongAccount(IdentityCase):
    """#1194: the kit itself tells DECIDE, once, when `end` finds another account."""

    def setUp(self):
        super().setUp()
        self.write_map([{"site": "git.example.test", "kind": "git-host", "expect": "example-user"}])
        self.set_who("other-user")

    def desk(self):
        return [t for t in self.lane_texts("DECIDE") if not t.startswith("AUTH heads-up:")]

    def test_one_line_naming_the_service_and_the_lane_and_nothing_else(self):
        self.begin("--site", "git.example.test", what="sign-in as someone@example.com")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [desk_line("A1", "git.example.test", "W1")])
        rc, out = self.run_fa("end", "A1", "--result", "ok")  # a retried end
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(self.desk()), 1)

    def test_an_unread_identity_says_nothing_and_the_retried_end_says_it_once(self):
        self.begin("--site", "git.example.test")
        self.set_who("")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.desk(), [])
        self.set_who("other-user")
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [desk_line("A1", "git.example.test", "W1")])

    def test_a_second_try_for_the_same_ask_adds_no_second_line(self):
        rc, out = self.run_fa("ask", "--what", "git token expired", role="worker", name="W1")
        self.assertEqual(rc, 0, out)
        for rid in ("A1", "A1"):
            self.begin("--site", "git.example.test", "--ask", rid)
            started = [r["id"] for r in self.log() if r["event"] == "started"][-1]
            rc, out = self.run_fa("end", started, "--result", "ok")
            self.assertEqual(rc, 4, out)
        self.assertEqual(len(self.desk()), 1, self.desk())

    def test_a_sign_in_the_human_asked_for_is_told_too(self):
        rc, out = self.run_fa("begin", "--what", "git host sign-in", "--site", "git.example.test")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [desk_line("A1", "git.example.test", "human")])

    def test_an_address_given_as_the_asking_lane_stays_out_of_the_line(self):
        rc, out = self.run_fa("begin", "--what", "git host sign-in", "--site", "git.example.test", "--for",
                              "someone@example.com")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [desk_line("A1", "git.example.test", "an unnamed lane")])
        rows = read_jsonl(os.path.join(self.st, "inbox", "DECIDE.jsonl"))
        self.assertNotIn("@", json.dumps([r for r in rows if "wrong account" in r["text"]]))  # the id too

    def test_the_desk_as_the_asking_lane_hears_only_that_line_once_per_ask(self):
        rc, out = self.run_fa("ask", "--what", "git token expired", role="worker", name="DECIDE")
        self.assertEqual(rc, 0, out)
        for _ in range(2):
            rc, out = self.run_fa("begin", "--what", "sign-in as someone@example.com", "--site", "git.example.test",
                                  "--ask", "A1")
            self.assertEqual(rc, 0, out)
            started = [r["id"] for r in self.log() if r["event"] == "started"]
            rc, out = self.run_fa("end", started[-1], "--result", "ok")
            self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [desk_line(started[0], "git.example.test", "DECIDE")])

    def test_failed_and_cancelled_ends_send_nothing(self):
        for rid, result in (("A1", "failed"), ("A2", "cancelled")):
            self.begin("--site", "git.example.test")
            rc, out = self.run_fa("end", rid, "--result", result)
            self.assertEqual(rc, 0, out)
        self.assertEqual(self.desk(), [])

    def test_an_unwritable_desk_inbox_keeps_the_result_and_says_so(self):
        self.begin("--site", "git.example.test")
        box = os.path.join(self.st, "inbox", "DECIDE.jsonl")
        os.unlink(box)
        os.mkdir(box)
        rc, out = self.run_fa("end", "A1", "--result", "ok")
        self.assertEqual(rc, 4, out)
        self.assertIn("DECIDE was not told", out)
        self.assertEqual(self.ended()["result"], "wrong-account")
        self.assertIsNone(self.slot())
        self.assertIn("AUTH A1 wrong-account", self.lane_texts()[-1])


if __name__ == "__main__":
    unittest.main()
