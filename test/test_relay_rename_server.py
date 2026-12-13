#!/usr/bin/env python3
"""Relay server rename (issue #722): the same cases against both relay servers.

lib/fleet_relay_server.py always runs (127.0.0.1, port 0). The Cloudflare Worker + Durable Object runs too when
FLEET_RELAY_TEST_CF_DIR names a deploy/relay/cloudflare checkout with node_modules (`wrangler dev --local`, no account).
Each server is started with a 60 s rename grace (the max a rename may ask for), so an expired alias needs grace_s 1 and
a bounded poll, never a fixed sleep. The relay never opens envelopes, so the tests send well-formed random ones.

Run: python3 -m unittest test/test_relay_rename_server.py
"""
import base64
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "lib", "fleet_relay_server.py")
sys.path.insert(0, HERE)
from bounded_case import BoundedCase  # noqa: E402

CF_DIR = os.environ.get("FLEET_RELAY_TEST_CF_DIR", "")
GRACE_MAX = 60


def wait_for(pred, secs=30.0, step=0.1):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


def _secret(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value + "\n")


def _b64(n):
    return base64.b64encode(os.urandom(n)).decode()


class PyServer:
    def __init__(self, root):
        self.admin = "admin-" + os.urandom(16).hex()
        admin_file = os.path.join(root, "admin.tok")
        _secret(admin_file, self.admin)
        env = {k: v for k, v in os.environ.items() if not k.startswith("RELAY_")}
        self.p = subprocess.Popen(
            [sys.executable, SERVER, "--data", os.path.join(root, "data"), "--port", "0",
             "--admin-token-file", admin_file, "--rename-grace", str(GRACE_MAX)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env,
            universal_newlines=True, start_new_session=True)
        port = None
        end = time.monotonic() + 30
        while time.monotonic() < end:
            ln = self.p.stdout.readline()
            if not ln:
                break
            if ln.startswith("PORT "):
                port = int(ln.split()[1])
            if ln.strip() == "READY":
                break
        if not port:
            self.stop()
            raise RuntimeError("relay server did not start")
        self.url = "http://127.0.0.1:%d" % port

    def stop(self):
        if self.p.poll() is None:
            try:
                os.killpg(self.p.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                self.p.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.p.pid, signal.SIGKILL)
                self.p.wait(10)
        for s in (self.p.stdout, self.p.stderr):
            s.close()


class CfServer(PyServer):
    def __init__(self, root):
        self.admin = "admin-" + os.urandom(16).hex()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLOUDFLARE_", "RELAY_"))}
        env.update(PORT=str(port), RELAY_DATA_DIR=os.path.join(root, "data"), RELAY_ADMIN_TOKEN=self.admin,
                   RELAY_RENAME_GRACE_SECONDS=str(GRACE_MAX))
        self.p = subprocess.Popen(["bash", os.path.join(CF_DIR, "run_local.sh")], cwd=CF_DIR, env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                  universal_newlines=True, start_new_session=True)
        ready = False
        end = time.monotonic() + 120
        while time.monotonic() < end:
            ln = self.p.stdout.readline()
            if not ln:
                break
            if ln.strip() == "READY":
                ready = True
                break
        if not ready:
            self.stop()
            raise RuntimeError("wrangler dev relay did not start")
        threading.Thread(target=self.p.stderr.read, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % port


class RenameCases(BoundedCase):
    SERVER = PyServer

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="relay-rename-srv-")
        cls.server = cls.SERVER(cls.tmp)
        cls.n = 0

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ----- helpers -----

    def call(self, method, path, token=None, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(self.server.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"{}")
            except ValueError:
                return e.code, {}

    def name(self, stem):
        type(self).n += 1
        return "%s-%d" % (stem, type(self).n)

    def admit(self, stem):
        name, token, pub = self.name(stem), "tok-" + os.urandom(16).hex(), _b64(32)
        st, out = self.call("POST", "/v1/admin/fleets", self.server.admin,
                            {"name": name, "pub": pub, "token_sha256": hashlib.sha256(token.encode()).hexdigest()})
        self.assertEqual(st, 200, out)
        return name, token, pub

    def send(self, token, frm, to):
        env = {"v": 1, "id": os.urandom(16).hex(), "from": frm, "to": to, "ts": int(time.time()),
               "eph": _b64(32), "nonce": _b64(12), "ct": _b64(48)}
        st, out = self.call("POST", "/v1/send", token, env)
        return st, out, env

    def recv(self, token, after="", wait=0):
        st, out = self.call("GET", "/v1/recv?after=%s&wait=%d" % (after, wait), token)
        self.assertEqual(st, 200, out)
        return out

    def roster(self, token):
        st, out = self.call("GET", "/v1/roster", token)
        self.assertEqual(st, 200, out)
        return out

    def rename(self, token, new, **kw):
        return self.call("POST", "/v1/rename", token, dict(new=new, **kw))

    # ----- cases -----

    def test_rename_keeps_token_pub_and_lists_alias(self):
        old, tok, pub = self.admit("alpha")
        peer, ptok, _ = self.admit("bravo")
        new = self.name("alpha-new")
        t0 = int(time.time())
        st, out = self.rename(tok, new)
        self.assertEqual(st, 200, out)
        self.assertEqual((out["ok"], out["old"], out["new"]), (True, old, new))
        self.assertTrue(t0 + GRACE_MAX - 2 <= out["grace_until"] <= t0 + GRACE_MAX + 2, out)
        r = self.roster(ptok)
        fleets = {f["name"]: f["pub"] for f in r["fleets"]}
        self.assertNotIn(old, fleets)
        self.assertEqual(fleets[new], pub)
        self.assertIn({"name": old, "alias_of": new, "until": out["grace_until"]}, r["aliases"])

    def test_same_token_still_works_and_sender_is_new(self):
        old, tok, _ = self.admit("charlie")
        peer, ptok, _ = self.admit("delta")
        new = self.name("charlie-new")
        self.assertEqual(self.rename(tok, new)[0], 200)
        self.assertEqual(self.recv(tok)["messages"], [])
        st, out, _ = self.send(tok, old, peer)
        self.assertEqual(st, 403, out)  # from must be NEW
        st, out, env = self.send(tok, new, peer)
        self.assertEqual(st, 200, out)
        got = self.recv(ptok)["messages"]
        self.assertEqual([(m["id"], m["from"]) for m in got], [(env["id"], new)])
        self.assertNotIn("from_now", got[0])

    def test_queued_mail_moves_with_cursor_and_old_sender_gets_from_now(self):
        old, tok, _ = self.admit("echo")
        peer, ptok, _ = self.admit("foxtrot")
        _, _, first = self.send(ptok, peer, old)  # queued for OLD before the rename
        _, _, second = self.send(ptok, peer, old)
        _, _, out_env = self.send(tok, old, peer)  # OLD's mail to the peer, still unread at rename
        before = self.recv(tok)["messages"]
        new = self.name("echo-new")
        self.assertEqual(self.rename(tok, new)[0], 200)
        after = self.recv(tok)["messages"]
        self.assertEqual([(m["cursor"], m["id"], m["to"]) for m in after],
                         [(m["cursor"], m["id"], old) for m in before])
        self.assertEqual([m["id"] for m in after], [first["id"], second["id"]])
        # ack by the renamed fleet drops them
        st, _ = self.call("POST", "/v1/ack", tok, {"cursor": after[-1]["cursor"]})
        self.assertEqual(st, 200)
        self.assertEqual(self.recv(tok)["messages"], [])
        got = self.recv(ptok)["messages"]
        self.assertEqual([(m["id"], m["from"], m.get("from_now")) for m in got], [(out_env["id"], old, new)])
        # the header itself is never rewritten
        self.assertEqual({k: got[0][k] for k in out_env}, out_env)

    def test_old_alias_delivers_to_new_during_grace(self):
        old, tok, _ = self.admit("golf")
        peer, ptok, _ = self.admit("hotel")
        new = self.name("golf-new")
        self.assertEqual(self.rename(tok, new)[0], 200)
        st, out, env = self.send(ptok, peer, old)
        self.assertEqual(st, 200, out)
        got = self.recv(tok)["messages"]
        self.assertEqual(len(got), 1)
        self.assertEqual({k: got[0][k] for k in env}, env)  # stored unchanged: `to` stays OLD
        st, out, env2 = self.send(ptok, peer, new)
        self.assertEqual(st, 200, out)
        self.assertEqual([m["id"] for m in self.recv(tok, got[0]["cursor"])["messages"]], [env2["id"]])

    def test_expired_alias_refused_and_name_freed(self):
        old, tok, _ = self.admit("india")
        peer, ptok, _ = self.admit("juliet")
        new = self.name("india-new")
        st, out = self.rename(tok, new, grace_s=1)
        self.assertEqual(st, 200, out)
        self.assertTrue(wait_for(lambda: self.send(ptok, peer, old)[0] == 404, secs=20),
                        "send to an expired alias is still accepted")
        self.assertEqual([a for a in self.roster(ptok)["aliases"] if a["name"] == old], [])
        # the old name can be admitted again
        token = "tok-" + os.urandom(16).hex()
        st, out = self.call("POST", "/v1/admin/fleets", self.server.admin,
                            {"name": old, "pub": _b64(32), "token_sha256": hashlib.sha256(token.encode()).hexdigest()})
        self.assertEqual(st, 200, out)

    def test_grace_zero_leaves_no_alias(self):
        old, tok, _ = self.admit("kilo")
        peer, ptok, _ = self.admit("lima")
        st, out = self.rename(tok, self.name("kilo-new"), grace_s=0)
        self.assertEqual(st, 200, out)
        self.assertEqual(self.send(ptok, peer, old)[0], 404)

    def test_rename_to_taken_name_refused(self):
        a, atok, _ = self.admit("mike")
        b, btok, _ = self.admit("november")
        c, ctok, _ = self.admit("oscar")
        st, out = self.rename(atok, b)
        self.assertEqual(st, 409, out)
        # another fleet's live alias is taken too, by rename and by admit
        cnew = self.name("oscar-new")
        self.assertEqual(self.rename(ctok, cnew)[0], 200)
        st, out = self.rename(atok, c)
        self.assertEqual(st, 409, out)
        token = "tok-" + os.urandom(16).hex()
        st, out = self.call("POST", "/v1/admin/fleets", self.server.admin,
                            {"name": c, "pub": _b64(32), "token_sha256": hashlib.sha256(token.encode()).hexdigest()})
        self.assertEqual(st, 409, out)
        self.assertIn(a, [f["name"] for f in self.roster(atok)["fleets"]])

    def test_unauthorized_refused(self):
        a, atok, _ = self.admit("papa")
        self.assertEqual(self.rename(None, self.name("x"))[0], 401)
        self.assertEqual(self.rename("tok-" + os.urandom(16).hex(), self.name("x"))[0], 401)
        self.assertEqual(self.rename(self.server.admin, self.name("x"))[0], 401)
        st, _ = self.call("POST", "/v1/admin/fleets/%s/rename" % a, atok, {"new": self.name("x")})
        self.assertEqual(st, 401)
        self.assertIn(a, [f["name"] for f in self.roster(atok)["fleets"]])

    def test_bad_requests_refused(self):
        a, atok, _ = self.admit("quebec")
        for body in ({"new": "Bad_Name"}, {"new": ""}, {}, {"new": 7},
                     {"new": self.name("q"), "grace_s": -1}, {"new": self.name("q"), "grace_s": GRACE_MAX + 1},
                     {"new": self.name("q"), "grace_s": "5"}, {"new": self.name("q"), "grace_s": 1.5}):
            st, out = self.call("POST", "/v1/rename", atok, body)
            self.assertEqual(st, 400, (body, out))
        st, out = self.rename(atok, a)  # same name, never renamed
        self.assertEqual(st, 400, out)
        st, out = self.call("POST", "/v1/admin/fleets/%s/rename" % self.name("nobody"), self.server.admin,
                            {"new": self.name("q")})
        self.assertEqual(st, 404, out)

    def test_repeat_after_success_answers_the_same(self):
        old, tok, _ = self.admit("romeo")
        new = self.name("romeo-new")
        st, first = self.rename(tok, new)
        self.assertEqual(st, 200, first)
        st, again = self.rename(tok, new)
        self.assertEqual((st, again), (200, first))
        # admin route, and its repeat
        o2, t2, _ = self.admit("sierra")
        n2 = self.name("sierra-new")
        st, a1 = self.call("POST", "/v1/admin/fleets/%s/rename" % o2, self.server.admin, {"new": n2})
        self.assertEqual((st, a1["old"], a1["new"]), (200, o2, n2))
        st, a2 = self.call("POST", "/v1/admin/fleets/%s/rename" % o2, self.server.admin, {"new": n2})
        self.assertEqual((st, a2), (200, a1))
        self.assertEqual(self.recv(t2)["messages"], [])  # the fleet's token follows the admin rename

    def test_chain_and_rename_back(self):
        a, tok, _ = self.admit("tango")
        peer, ptok, _ = self.admit("uniform")
        b, c = self.name("tango-b"), self.name("tango-c")
        self.assertEqual(self.rename(tok, b)[0], 200)
        self.assertEqual(self.rename(tok, c)[0], 200)
        aliases = {x["name"]: x["alias_of"] for x in self.roster(ptok)["aliases"]}
        self.assertEqual((aliases.get(a), aliases.get(b)), (c, c))
        _, _, ea = self.send(ptok, peer, a)
        _, _, eb = self.send(ptok, peer, b)
        self.assertEqual([m["id"] for m in self.recv(tok)["messages"]], [ea["id"], eb["id"]])
        # back into its own alias b: allowed, b is a fleet again and no longer an alias
        st, out = self.rename(tok, b)
        self.assertEqual((st, out.get("old"), out.get("new")), (200, c, b), out)
        r = self.roster(ptok)
        aliases = {x["name"]: x["alias_of"] for x in r["aliases"]}
        self.assertNotIn(b, aliases)
        self.assertEqual((aliases.get(a), aliases.get(c)), (b, b))
        self.assertIn(b, [f["name"] for f in r["fleets"]])

    def test_held_recv_follows_the_rename(self):
        old, tok, _ = self.admit("victor")
        peer, ptok, _ = self.admit("whiskey")
        new = self.name("victor-new")
        result = {}

        def held():
            result["r"] = self.call("GET", "/v1/recv?after=&wait=20", tok)

        t = threading.Thread(target=held, daemon=True)
        t.start()
        # Not a wait on a condition: neither server shows from outside that a recv is parked, so this only makes the
        # parked path likely. The asserts hold in any order (a recv that starts after the rename sees NEW too).
        time.sleep(0.5)
        self.assertEqual(self.rename(tok, new)[0], 200)
        _, _, env = self.send(ptok, peer, new)
        t.join(30)
        self.assertFalse(t.is_alive())
        st, out = result["r"]
        self.assertEqual(st, 200, out)
        self.assertEqual([m["id"] for m in out["messages"]], [env["id"]])

    def test_revoke_drops_aliases(self):
        old, tok, _ = self.admit("xray")
        peer, ptok, _ = self.admit("yankee")
        new = self.name("xray-new")
        self.assertEqual(self.rename(tok, new)[0], 200)
        st, _ = self.call("DELETE", "/v1/admin/fleets/%s" % new, self.server.admin)
        self.assertEqual(st, 200)
        self.assertEqual(self.send(ptok, peer, old)[0], 404)
        self.assertEqual([a for a in self.roster(ptok)["aliases"] if a["alias_of"] == new], [])


@unittest.skipUnless(CF_DIR and os.path.isdir(os.path.join(CF_DIR, "node_modules")),
                     "FLEET_RELAY_TEST_CF_DIR (a deploy/relay/cloudflare checkout with node_modules) not set")
class RenameCasesCloudflare(RenameCases):
    SERVER = CfServer


if __name__ == "__main__":
    unittest.main()
