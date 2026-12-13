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
import unittest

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
            b0, b1 = recv(2)
            n = b1 & 0x7F
            if n == 126:
                n = int.from_bytes(recv(2), "big")
            m = recv(4)
            data = bytes(x ^ m[i % 4] for i, x in enumerate(recv(n)))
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


if __name__ == "__main__":
    unittest.main()
