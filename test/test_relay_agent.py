#!/usr/bin/env python3
"""fleet relay agent (issue #93, transport): NAME@FLEET messages between two fleets through the real relay server.

Stdlib only. Two throwaway FLEET_STATE dirs stand in for fleets `a` and `b`. The relay is lib/fleet_relay_server.py
(the same file a relay host deploys) on 127.0.0.1 with a free port; each fleet's agent is started with
`bin/fleet relay start`, i.e. detached under the side-run supervisor, and stopped with `fleet relay stop`. A fake
`fleet` binary (FLEET_BIN) records the `fleet reopen ... --for-message` the receive path runs for a parked lane.
Every wait is a bounded poll, never a fixed sleep.

  case 1: a parked lane in b gets a@ROUTE's message through both agents; b reopens it; a's sender gets RELAY-ACK delivered
  case 5: b's agent is down: the relay holds the message, b's inbox stays empty; once b's agent starts, it is
          delivered and acked
  plus: the sender's agent down (outbox holds it), a revoked token stops the agent (`auth refused`), and the token
  never shows in argv, env, the log or `fleet side ls`.

Run: env -u FLEET_ROLE python3 -m unittest test/test_relay_agent.py
"""
import base64
import hashlib
import http.server
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
SERVER = os.path.join(LIB, "fleet_relay_server.py")
AGENT = os.path.join(LIB, "fleet_relay_agent.py")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, LIB)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bounded_case import BoundedCase  # noqa: E402  per-test bound + TIME line (#366)
from loopback_httpd import ThreadingServer as _LoopbackServer  # noqa: E402  no getfqdn at bind (#366, #367)
# Optional second backend: a checkout of deploy/relay/cloudflare with node_modules installed (npm ci). When set, the
# same cases also run against the Cloudflare Worker + Durable Object under `wrangler dev --local` (no account used).
CF_DIR = os.environ.get("FLEET_RELAY_TEST_CF_DIR", "")

FAKE_FLEET = """#!/bin/sh
printf '%s\\n' "$*" >> "$0.argv"
exit 0
"""


def wait_for(pred, secs=40.0, step=0.05):
    """Poll pred until truthy or secs pass: a ceiling, not a wait (a loaded run_all -j3 machine can be slow)."""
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
    os.chmod(path, 0o600)


SLOW_SECS = 3.0


def _slow(what, t0):
    """One SLOW line on stderr for a step over SLOW_SECS, so the file's log shows which wait ate the time (#366)."""
    secs = time.monotonic() - t0
    if secs > SLOW_SECS:
        sys.stderr.write("SLOW %.1fs %s\n" % (secs, what))
        sys.stderr.flush()


def _lines(path):
    try:
        with open(path) as f:
            return [json.loads(ln) for ln in f if ln.strip()]
    except OSError:
        return []


class Relay:
    """lib/fleet_relay_server.py on 127.0.0.1:0, admin token from a 0600 file."""

    def __init__(self, root):
        self.data = os.path.join(root, "relay-data")
        self.admin_file = os.path.join(root, "admin.tok")
        self.admin = "admin-" + os.urandom(16).hex()
        _secret(self.admin_file, self.admin)
        t0 = time.monotonic()
        self.p = subprocess.Popen([sys.executable, SERVER, "--data", self.data, "--port", "0",
                                   "--admin-token-file", self.admin_file],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                  universal_newlines=True, start_new_session=True)
        self.port = None
        end = time.monotonic() + 30
        while time.monotonic() < end:
            ln = self.p.stdout.readline()
            if not ln:
                break
            if ln.startswith("PORT "):
                self.port = int(ln.split()[1])
            if ln.strip() == "READY":
                break
        if not self.port:
            self.p.kill()
            err = self.p.stderr.read()[-400:]
            self.stop()
            raise RuntimeError("relay server did not start: %s" % err)
        self.url = "http://127.0.0.1:%d" % self.port
        _slow("relay server start", t0)

    def admit(self, fleet):
        """Admit a fleet over the server's admin API directly (no kit code), so a run without the agent still sets up."""
        body = json.dumps({"name": fleet.name, "pub": fleet.pub,
                           "token_sha256": hashlib.sha256(fleet.token.encode()).hexdigest()}).encode()
        req = urllib.request.Request(self.url + "/v1/admin/fleets", data=body, method="POST",
                                     headers={"Authorization": "Bearer " + self.admin,
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read() or b"{}")

    def roster(self, token=None):
        db = sqlite3.connect(os.path.join(self.data, "relay.sqlite3"))
        try:
            return sorted(r[0] for r in db.execute("SELECT name FROM fleets"))
        finally:
            db.close()

    def held_for(self, fleet):
        db = sqlite3.connect(os.path.join(self.data, "relay.sqlite3"))
        try:
            return db.execute("SELECT COUNT(*) FROM messages WHERE recipient = ?", (fleet,)).fetchone()[0]
        finally:
            db.close()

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


def _free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class CfRelay(Relay):
    """deploy/relay/cloudflare/run_local.sh (wrangler dev --local) instead of the stdlib server. The Durable Object's
    storage is not readable from here, so held_for() answers None and the tests skip that one look."""

    def __init__(self, root):
        self.data = os.path.join(root, "relay-data")
        self.admin_file = os.path.join(root, "admin.tok")
        self.admin = "admin-" + os.urandom(16).hex()
        _secret(self.admin_file, self.admin)
        self.port = _free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLOUDFLARE_")}
        env.update(PORT=str(self.port), RELAY_DATA_DIR=self.data, RELAY_ADMIN_TOKEN=self.admin)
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
            self.p.kill()
            err = self.p.stderr.read()[-600:]
            self.stop()
            raise RuntimeError("wrangler dev relay did not start: %s" % err)
        threading.Thread(target=self.p.stderr.read, daemon=True).start()  # drain wrangler's log
        self.url = "http://127.0.0.1:%d" % self.port

    def held_for(self, fleet):
        return None

    def roster(self, token=None):
        req = urllib.request.Request(self.url + "/v1/roster", headers={"Authorization": "Bearer " + token})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                body = json.loads(r.read() or b"{}")
        except Exception:
            return []
        fleets = body.get("fleets", body)
        return sorted(f["name"] if isinstance(f, dict) else f for f in fleets)


class Fleet:
    """One fleet: its own FLEET_STATE, roster, X25519 key, relay token and relay.json."""

    def __init__(self, root, name, relay, lanes, wait=2):
        import fleet_seal
        self.name = name
        self.wait = wait  # the agent's long-poll seconds: latency only, every wait on it is a wait_for ceiling
        self.state = os.path.join(root, "fleet-" + name)
        os.makedirs(os.path.join(self.state, "inbox"), mode=0o700)
        self.secrets = os.path.join(root, "secrets-" + name)
        os.makedirs(self.secrets, mode=0o700)
        priv = os.urandom(32)
        self.pub = base64.b64encode(fleet_seal.x25519(priv, (9).to_bytes(32, "little"))).decode()
        self.key_file = os.path.join(self.secrets, "key")
        _secret(self.key_file, base64.b64encode(priv).decode())
        self.token = "tok-%s-%s" % (name, os.urandom(16).hex())
        self.token_file = os.path.join(self.secrets, "token")
        _secret(self.token_file, self.token)
        self.relay = relay
        self.bin = os.path.join(root, "bin-" + name)
        os.makedirs(self.bin)
        self.fake_fleet = os.path.join(self.bin, "fleet")
        with open(self.fake_fleet, "w") as f:
            f.write(FAKE_FLEET)
        os.chmod(self.fake_fleet, 0o755)
        roster = {ln: {"cli": "claude", "status": st, "mode": "prompt", "session": "s-%s-%s" % (name, ln)}
                  for ln, st in lanes.items()}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        self.env = dict(os.environ)
        for k in ("FLEET_ROLE", "TMUX", "TMUX_PANE", "CLAUDECODE", "FLEET_RELAY_TOKEN"):
            self.env.pop(k, None)
        self.env.update(FLEET_STATE=self.state, FLEET_NAME="ROUTE", FLEET_BIN=self.fake_fleet,
                        FLEET_TMUX_SOCKET="relay-test-none-%s" % os.urandom(4).hex(), FLEET_WAKE_SPAWN="0",
                        FLEET_SIDE_POLL="0.2")

    def configure(self, peers):
        cfg = {"self": {"name": self.name, "key_file": self.key_file},
               "relay": {"kind": "http", "endpoint": self.relay.url, "token_file": self.token_file},
               "peers": {p.name: {"pub": p.pub, "allow": allow} for p, allow in peers}}
        with open(os.path.join(self.state, "relay.json"), "w") as f:
            json.dump(cfg, f, indent=1)

    def fleet(self, *args, check=True):
        t0 = time.monotonic()
        p = subprocess.run([FLEET] + list(args), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           stdin=subprocess.DEVNULL, universal_newlines=True, timeout=120)
        _slow("fleet[%s] %s" % (self.name, " ".join(args[:2])), t0)
        if check and p.returncode != 0:
            raise AssertionError("fleet %s -> %d\n%s%s" % (" ".join(args), p.returncode, p.stdout, p.stderr))
        return p

    def admit(self):
        return self.fleet("relay", "admit", "--admin-token-file", self.relay.admin_file)

    def start(self, wait=None):
        wait = self.wait if wait is None else wait
        return self.fleet("relay", "start", "--wait", str(wait), "--bound", "10m", check=False)

    def stop(self):
        return self.fleet("relay", "stop", check=False)

    def send(self, frm, to, text):
        """peer_send as lane `frm` of this fleet: the same deliver() the MCP tool calls."""
        code = ("import sys, fleet_mesh as m; print(m.deliver(sys.argv[1], sys.argv[2], sys.argv[3]))")
        p = subprocess.run([sys.executable, "-c", code, frm, to, text], env=dict(self.env, PYTHONPATH=LIB),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        return p

    def inbox(self, lane):
        return _lines(os.path.join(self.state, "inbox", lane + ".jsonl"))

    def acks(self, lane):
        return [m for m in self.inbox(lane) if "RELAY-ACK" in str(m.get("text", ""))]

    def reopens(self):
        try:
            with open(self.fake_fleet + ".argv") as f:
                return [ln.split() for ln in f if ln.strip()]
        except OSError:
            return []

    def mesh_log(self):
        out = []
        for n in sorted(os.listdir(self.state)):
            if n.endswith(".log"):
                with open(os.path.join(self.state, n)) as f:
                    out.append("== %s\n%s" % (n, f.read()[-3000:]))
        return "\n".join(out)

    def agent_dir(self):
        return os.path.join(self.state, "relay", "agent")

    def status(self):
        try:
            with open(os.path.join(self.agent_dir(), "status")) as f:
                return f.read().strip()
        except OSError:
            return ""

    def log(self):
        try:
            with open(os.path.join(self.agent_dir(), "log")) as f:
                return f.read()
        except OSError:
            return ""

    def pushed(self):
        """The outbox is fully pushed: its saved byte offset reached the file size."""
        ob = os.path.join(self.state, "relay", "outbox.jsonl")
        try:
            size = os.path.getsize(ob)
            with open(os.path.join(self.state, "relay", "outbox.offset")) as f:
                off = int(f.read().strip() or 0)
        except (OSError, ValueError):
            return False
        return size > 0 and off >= size


class RelayAgentBase(BoundedCase):
    RELAY = Relay
    AGENT_WAIT = 2  # long-poll seconds of the agents a test starts; this file's own classes take 1

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tafk-relay-agent-")
        self.relay = self.RELAY(self.root)
        self.additional_peers = []
        self.a = Fleet(self.root, "a", self.relay, {"ROUTE": "live"}, wait=self.AGENT_WAIT)
        self.b = Fleet(self.root, "b", self.relay, {"ROUTE": "live", "worker-1": "parked"}, wait=self.AGENT_WAIT)
        self.a.configure([(self.b, ["ROUTE"])])
        self.b.configure([(self.a, ["ROUTE", "worker-1"])])
        self.relay.admit(self.a)
        self.relay.admit(self.b)

    def tearDown(self):
        for f in (self.a, self.b, *self.additional_peers):
            f.stop()
        self.relay.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def delivered(self, fleet, lane, text):
        return [m for m in fleet.inbox(lane) if m.get("text") == text]

    def assert_started(self, fleet, p):
        self.assertEqual(p.returncode, 0, "fleet relay start (%s): %s%s" % (fleet.name, p.stdout, p.stderr))
        self.assertTrue(wait_for(lambda: fleet.status() == "ok", 30),
                        "agent %s never reached status ok: %r\n%s" % (fleet.name, fleet.status(), fleet.log()))


class TestRelayAgent(RelayAgentBase):
    AGENT_WAIT = 1  # an idle sender pushes a new outbox line when its poll ends: 1 s, not 2

    def test_case1_parked_lane_gets_message_and_sender_gets_ack_through_both_agents(self):
        text = "case1 hello from a " + os.urandom(4).hex()
        pa, pb = self.a.start(), self.b.start()
        r = self.a.send("ROUTE", "worker-1@b", text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("relayed", r.stdout)
        got = wait_for(lambda: self.delivered(self.b, "worker-1", text))
        self.assertTrue(got, "message never reached b's inbox/worker-1.jsonl (start a: %s%s start b: %s%s)"
                        % (pa.stdout, pa.stderr, pb.stdout, pb.stderr))
        self.assertEqual(len(got), 1)
        self.assertTrue(wait_for(lambda: ["reopen", "worker-1", "--for-message"] in self.b.reopens(), 20),
                        "b never reopened parked worker-1: acks %r\nb mesh log:\n%s"
                        % ([m.get("text") for m in self.a.acks("ROUTE")], self.b.mesh_log()))
        ack = wait_for(lambda: self.a.acks("ROUTE"))
        self.assertTrue(ack, "sender never got a RELAY-ACK line; a log:\n%s" % self.a.log())
        self.assertIn("delivered", ack[0]["text"])
        self.assert_started(self.a, pa)
        self.assert_started(self.b, pb)
        # exactly once, even after the agents ran a few more pumps
        wait_for(lambda: self.relay.held_for("b") in (0, None) and self.relay.held_for("a") in (0, None), 20)
        self.assertEqual(len(self.delivered(self.b, "worker-1", text)), 1)
        self.assertEqual(len(self.a.acks("ROUTE")), 1)

    def test_case5_held_while_receiver_agent_down_then_delivered_and_acked(self):
        text = "case5 queued for b " + os.urandom(4).hex()
        pa = self.a.start()
        r = self.a.send("ROUTE", "worker-1@b", text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(wait_for(lambda: self.relay.held_for("b") in (1, None) and self.a.pushed()),
                        "the relay never held the message for b (start a: %s%s)\n%s"
                        % (pa.stdout, pa.stderr, self.a.log()))
        # held: b's agent is down, so nothing reached b and no ack came back
        self.assertEqual(self.b.inbox("worker-1"), [])
        self.assertEqual(self.b.reopens(), [])
        self.assertEqual(self.a.acks("ROUTE"), [])
        pb = self.b.start()
        got = wait_for(lambda: self.delivered(self.b, "worker-1", text))
        self.assertTrue(got, "held message never delivered after b's agent started: %s%s\n%s"
                        % (pb.stdout, pb.stderr, self.b.log()))
        self.assertEqual(len(got), 1)
        self.assertTrue(wait_for(lambda: ["reopen", "worker-1", "--for-message"] in self.b.reopens(), 20),
                        "b never reopened parked worker-1: acks %r\nb mesh log:\n%s"
                        % ([m.get("text") for m in self.a.acks("ROUTE")], self.b.mesh_log()))
        ack = wait_for(lambda: self.a.acks("ROUTE"))
        self.assertTrue(ack, "sender never got a RELAY-ACK after b's agent started")
        self.assertIn("delivered", ack[0]["text"])
        self.assertTrue(wait_for(lambda: self.relay.held_for("b") in (0, None), 20), "b never acked the relay")
        self.assert_started(self.a, pa)
        self.assert_started(self.b, pb)

    def test_sender_agent_down_outbox_holds_until_it_starts(self):
        text = "outbox waits " + os.urandom(4).hex()
        pb = self.b.start()
        self.assert_started(self.b, pb)
        r = self.a.send("ROUTE", "ROUTE@b", text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("delivered", r.stdout.split("(")[0])
        self.assertIn(self.relay.held_for("b"), (0, None))
        self.assertFalse(self.a.pushed())
        pa = self.a.start()
        self.assert_started(self.a, pa)
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "ROUTE", text)))
        self.assertTrue(wait_for(lambda: self.a.acks("ROUTE")))

    def test_restart_resumes_without_loss_or_duplicate(self):
        self.assert_started(self.a, self.a.start())
        self.assert_started(self.b, self.b.start())
        first = "first " + os.urandom(4).hex()
        self.a.send("ROUTE", "ROUTE@b", first)
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "ROUTE", first)))
        self.b.stop()
        self.assertTrue(wait_for(lambda: self.b.status() == "stopped", 20), self.b.status())
        second = "second " + os.urandom(4).hex()
        self.a.send("ROUTE", "ROUTE@b", second)
        self.assertTrue(wait_for(lambda: self.relay.held_for("b") in (1, None) and self.a.pushed()))
        self.assert_started(self.b, self.b.start())
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "ROUTE", second)))
        texts = [m.get("text") for m in self.b.inbox("ROUTE")]
        self.assertEqual(texts.count(first), 1)
        self.assertEqual(texts.count(second), 1)
        self.assertLess(texts.index(first), texts.index(second))

    def test_restart_refuses_reserved_text_and_retries_local_delivery_error(self):
        self.b.configure([(self.a, ["ROUTE", "LIVE-INTAKE", "worker-1"])])
        self.assert_started(self.a, self.a.start())
        self.assert_started(self.b, self.b.start())
        self.b.stop()
        self.assertTrue(wait_for(lambda: self.b.status() == "stopped", 20))

        broken = "synthetic delivery error"
        following = "later message to the held lane"
        control = "ordinary message to a healthy lane"
        flag = os.path.join(self.root, "block-local-delivery")
        with open(flag, "w"):
            pass
        with open(os.path.join(self.b.bin, "sitecustomize.py"), "w") as hook:
            hook.write(
                "import os, fleet_mesh\n"
                "deliver = fleet_mesh.deliver\n"
                "def inject(sender, recipient, text, *args, **kwargs):\n"
                "    if text == %r and os.path.exists(%r):\n"
                "        raise RuntimeError('synthetic')\n"
                "    return deliver(sender, recipient, text, *args, **kwargs)\n"
                "fleet_mesh.deliver = inject\n" % (broken, flag)
            )
        self.b.env["PYTHONPATH"] = os.pathsep.join((self.b.bin, LIB))
        for lane, message in (("LIVE-INTAKE", "reserved target"), ("ROUTE", broken),
                              ("ROUTE", following), ("worker-1", control)):
            result = self.a.send("ROUTE", lane + "@b", message)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wait_for(lambda: self.a.pushed()))
        self.assert_started(self.b, self.b.start())
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "worker-1", control)), self.b.log())
        self.assertTrue(wait_for(lambda: len(self.a.acks("ROUTE")) == 2))
        self.assertEqual(self.b.inbox("LIVE-INTAKE"), [])

        def relayed_to_route():
            return [row["text"] for row in self.b.inbox("ROUTE") if row["from"] == "ROUTE@a"]

        self.assertEqual(relayed_to_route(), [])
        seen_path = os.path.join(self.b.state, "relay", "seen", "a.jsonl")
        self.assertEqual([row["seq"] for row in _lines(seen_path)], [1, 4])

        os.unlink(flag)
        self.assertTrue(wait_for(lambda: len(self.a.acks("ROUTE")) == 4), self.b.log())
        self.assertEqual(relayed_to_route(), [broken, following])
        self.assertEqual(len(self.delivered(self.b, "worker-1", control)), 1)
        self.assertEqual(sum(" refused " in msg["text"] for msg in self.a.acks("ROUTE")), 1)

    def test_agent_backs_off_until_relay_state_can_be_read_and_written(self):
        self.b.env["FLEET_RELAY_AGENT_BACKOFF_START"] = "0.25"  # only deadlines are asserted, not the 1 s default
        self.assert_started(self.a, self.a.start())
        seen = os.path.join(self.b.state, "relay", "seen", "a.jsonl")
        os.makedirs(os.path.dirname(seen), exist_ok=True)
        with open(seen, "w"):
            pass
        outbox = os.path.join(self.b.state, "relay", "outbox.jsonl")
        with open(os.path.join(self.b.bin, "sitecustomize.py"), "w") as f:
            f.write(
                "import builtins, errno, os\n"
                "real_open = builtins.open\n"
                "def guarded(path, mode='r', *args, **kwargs):\n"
                "    if path == %r:\n"
                "        if 'r' in mode and os.path.exists(%r):\n"
                "            raise OSError(errno.EIO, 'synthetic seen read failure')\n"
                "        if 'a' in mode and os.path.exists(%r):\n"
                "            raise PermissionError('synthetic seen write failure')\n"
                "    if path == %r and 'r' in mode and os.path.exists(%r):\n"
                "        raise OSError(errno.EMFILE, 'synthetic outbox read failure')\n"
                "    return real_open(path, mode, *args, **kwargs)\n"
                "builtins.open = guarded\n"
                % (seen, seen + ".unreadable", seen + ".unwritable", outbox, outbox + ".unreadable")
            )
        self.b.env["PYTHONPATH"] = os.pathsep.join((self.b.bin, LIB))
        with open(seen + ".unreadable", "w"):
            pass
        self.assert_started(self.b, self.b.start())
        first = "wait for readable relay ledger"
        self.assertEqual(self.a.send("ROUTE", "ROUTE@b", first).returncode, 0)
        self.assertTrue(wait_for(lambda: self.b.status().startswith("stalled (1:"), 5), self.b.log())
        self.assertEqual(self.delivered(self.b, "ROUTE", first), [])
        os.unlink(seen + ".unreadable")
        self.assertTrue(wait_for(lambda: len(self.a.acks("ROUTE")) == 1))
        self.assertEqual(len(self.delivered(self.b, "ROUTE", first)), 1)
        self.assertTrue(wait_for(lambda: self.b.status() == "ok"))

        with open(seen + ".unwritable", "w"):
            pass
        second = "wait for writable relay ledger"
        self.assertEqual(self.a.send("ROUTE", "ROUTE@b", second).returncode, 0)
        self.assertTrue(wait_for(lambda: self.b.status().startswith("stalled (2:"), 8), self.b.log())
        self.assertEqual(self.delivered(self.b, "ROUTE", second), [])
        self.assertEqual(len(self.a.acks("ROUTE")), 1)
        os.unlink(seen + ".unwritable")
        self.assertTrue(wait_for(lambda: len(self.a.acks("ROUTE")) == 2))
        self.assertEqual(len(self.delivered(self.b, "ROUTE", second)), 1)
        self.assertEqual(len(_lines(seen)), 2)

        self.assertTrue(wait_for(lambda: self.b.status() == "ok"))
        with open(outbox + ".unreadable", "w"):
            pass
        self.assertTrue(wait_for(lambda: self.b.status().startswith("stalled (1:"), 5), self.b.log())
        third = "wait for readable relay outbox"
        self.assertEqual(self.a.send("ROUTE", "ROUTE@b", third).returncode, 0)
        self.assertEqual(self.delivered(self.b, "ROUTE", third), [])
        os.unlink(outbox + ".unreadable")
        self.assertTrue(wait_for(lambda: len(self.a.acks("ROUTE")) == 3), self.b.log())
        self.assertEqual(len(self.delivered(self.b, "ROUTE", third)), 1)

    def test_held_mailbox_survives_restart_and_other_destinations_keep_moving(self):
        # storage retries at most 0.25 s apart, not 2, 4, 8 s: the inbox comes back writable at an untimed point
        self.b.env["FLEET_RELAY_STORAGE_RETRY_MAX_S"] = "0.25"
        peer = Fleet(self.root, "c", self.relay, {"ROUTE": "live"}, wait=self.AGENT_WAIT)
        self.additional_peers.append(peer)
        self.relay.admit(peer)
        peer.configure([(self.b, ["ROUTE"])])
        self.b.configure([(self.a, ["ROUTE", "worker-1"]), (peer, ["ROUTE"])])
        for fleet in (self.a, self.b, peer):
            self.assert_started(fleet, fleet.start())
        inbox = os.path.join(self.b.state, "inbox", "worker-1.jsonl")
        with open(inbox, "w"):
            pass
        os.chmod(inbox, 0o400)

        held = ["held first", "held second"]
        for text in held:
            self.assertEqual(self.a.send("ROUTE", "worker-1@b", text).returncode, 0)
        self.assertTrue(wait_for(lambda: "for storage retry (PermissionError)" in self.b.log(), 8), self.b.log())
        self.b.stop()
        self.assertTrue(wait_for(lambda: self.b.status() == "stopped", 20))
        self.assert_started(self.b, self.b.start())
        for sender, message in ((self.a, "healthy lane"), (peer, "healthy peer")):
            self.assertEqual(sender.send("ROUTE", "ROUTE@b", message).returncode, 0)
            self.assertTrue(wait_for(lambda: self.delivered(self.b, "ROUTE", message), 8), self.b.log())
        self.assertEqual(self.b.inbox("worker-1"), [])
        self.assertFalse(any("worker-1@b" in item["text"] for item in self.a.acks("ROUTE")))
        seen = _lines(os.path.join(self.b.state, "relay", "seen", "a.jsonl"))
        self.assertEqual([row["seq"] for row in seen], [3])
        os.chmod(inbox, 0o600)
        self.assertTrue(wait_for(lambda: len(self.b.inbox("worker-1")) == 2, 15), self.b.log())
        self.assertEqual([item["text"] for item in self.b.inbox("worker-1")], held)
        self.assertTrue(wait_for(lambda: len(self.a.acks("ROUTE")) == 3))
        self.assertFalse(any(" refused " in item["text"] for item in self.a.acks("ROUTE")))

    def test_restart_after_failed_seen_append_does_not_deliver_text_twice(self):
        flag = os.path.join(self.root, "block-seen-append")
        with open(flag, "w"):
            pass
        with open(os.path.join(self.b.bin, "sitecustomize.py"), "w") as hook:
            hook.write(
                "import os, fleet_mesh\n"
                "append = fleet_mesh._append_line\n"
                "def inject(path, line):\n"
                "    if '/seen/' in path and os.path.exists(%r):\n"
                "        raise PermissionError('synthetic after delivery')\n"
                "    return append(path, line)\n"
                "fleet_mesh._append_line = inject\n" % flag
            )
        self.b.env["PYTHONPATH"] = os.pathsep.join((self.b.bin, LIB))
        self.assert_started(self.a, self.a.start())
        self.assert_started(self.b, self.b.start())
        text = "once even without seen record"
        self.assertEqual(self.a.send("ROUTE", "ROUTE@b", text).returncode, 0)
        self.assertTrue(wait_for(lambda: self.b.status().startswith("stalled (1:"), 8), self.b.log())
        self.b.stop()
        self.assertTrue(wait_for(lambda: self.b.status() == "stopped", 20))
        self.assertEqual(len(self.delivered(self.b, "ROUTE", text)), 1)
        self.assertEqual(self.a.acks("ROUTE"), [])
        os.unlink(flag)
        self.assert_started(self.b, self.b.start())
        self.assertTrue(wait_for(lambda: len(self.a.acks("ROUTE")) == 1), self.a.log())
        self.assertEqual(len(self.delivered(self.b, "ROUTE", text)), 1)

    def test_admit_cli_registers_fleet_from_relay_json(self):
        c = Fleet(self.root, "c", self.relay, {"ROUTE": "live"}, wait=self.AGENT_WAIT)
        self.addCleanup(c.stop)
        c.configure([(self.a, ["ROUTE"])])
        self.assertNotIn("c", self.relay.roster(self.a.token))
        p = c.admit()
        self.assertIn("c", self.relay.roster(self.a.token), p.stdout + p.stderr)
        self.assertNotIn(c.token, p.stdout + p.stderr)
        self.assertNotIn(self.relay.admin, p.stdout + p.stderr)
        c.configure([(self.a, ["ROUTE"])])
        self.assertEqual(c.start().returncode, 0)
        self.assertTrue(wait_for(lambda: c.status() == "ok", 30), c.status() + c.log())

    def test_init_then_admit_by_sha_then_messages_flow(self):
        c = Fleet(self.root, "c", self.relay, {"ROUTE": "live"}, wait=self.AGENT_WAIT)
        self.addCleanup(c.stop)
        p = c.fleet("relay", "init", "--name", "c", "--endpoint", self.relay.url)
        kv = dict(ln.split("=", 1) for ln in p.stdout.splitlines() if "=" in ln and " " not in ln.split("=", 1)[0])
        cfg_path = os.path.join(c.state, "relay.json")
        with open(cfg_path) as f:
            cfg = json.load(f)
        key_file, token_file = cfg["self"]["key_file"], cfg["relay"]["token_file"]
        for f in (cfg_path, key_file, token_file):
            self.assertEqual(os.stat(f).st_mode & 0o777, 0o600, f)
        with open(key_file) as f:
            priv = f.read().strip()
        with open(token_file) as f:
            tok = f.read().strip()
        self.assertNotIn(priv, p.stdout + p.stderr)
        self.assertNotIn(tok, p.stdout + p.stderr)
        self.assertEqual(kv["token_sha256"], hashlib.sha256(tok.encode()).hexdigest())
        self.assertEqual(c.fleet("relay", "pub").stdout.strip(), kv["pub"])
        # a second init refuses and changes nothing
        again = c.fleet("relay", "init", "--name", "c", "--endpoint", self.relay.url, check=False)
        self.assertNotEqual(again.returncode, 0)
        with open(token_file) as f:
            self.assertEqual(f.read().strip(), tok)
        # the admin (fleet a's machine) admits c from the two printed values only
        self.a.fleet("relay", "admit", "--admin-token-file", self.relay.admin_file, "--name", "c",
                     "--pub", kv["pub"], "--token-sha256", kv["token_sha256"])
        self.assertIn("c", self.relay.roster(self.a.token))
        # peers on both sides, then a message c -> a
        cfg["peers"] = {"a": {"pub": self.a.pub, "allow": ["ROUTE"]}}
        with open(cfg_path, "w") as f:
            json.dump(cfg, f)
        c.pub = kv["pub"]
        self.a.configure([(self.b, ["ROUTE"]), (c, ["ROUTE"])])
        self.assert_started(self.a, self.a.start())
        self.assert_started(c, c.start())
        text = "from init fleet " + os.urandom(4).hex()
        self.assertEqual(c.send("ROUTE", "ROUTE@a", text).returncode, 0)
        self.assertTrue(wait_for(lambda: self.delivered(self.a, "ROUTE", text)), c.log())
        self.assertTrue(wait_for(lambda: c.acks("ROUTE")))

    def _kv(self, out):
        return dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln and " " not in ln.split("=", 1)[0])

    def test_join_without_admin_asks_then_joins_on_rerun_and_messages_flow(self):
        c = Fleet(self.root, "c", self.relay, {"ROUTE": "live"})
        self.addCleanup(c.stop)
        args = ["relay", "join", "--name", "c", "--endpoint", self.relay.url, "--no-tools",
                "--peer", "a=%s:ROUTE" % self.a.pub, "--start", "--wait", "2"]
        p1 = c.fleet(*args)
        kv = self._kv(p1.stdout)
        self.assertIn("STEP init       done", p1.stdout)
        self.assertIn("STEP registered todo", p1.stdout)
        self.assertIn("JOIN INCOMPLETE", p1.stdout)
        self.assertFalse(c.status(), "no agent before admission")
        with open(os.path.join(c.state, "relay.json")) as f:
            cfg = json.load(f)
        with open(cfg["relay"]["token_file"]) as f:
            tok = f.read().strip()
        with open(cfg["self"]["key_file"]) as f:
            priv = f.read().strip()
        req = os.path.join(c.state, "relay", "join-request.txt")
        with open(req) as f:
            line = f.read().strip()
        for out in (p1.stdout + p1.stderr, line):
            self.assertNotIn(tok, out)
            self.assertNotIn(priv, out)
        self.assertIn("--token-sha256 %s" % hashlib.sha256(tok.encode()).hexdigest(), line)
        self.assertEqual(cfg["peers"]["a"], {"pub": self.a.pub, "allow": ["ROUTE"]})
        # the admin runs the requested line as written, with their own admin token file
        argv = line.replace("<admin token file>", self.relay.admin_file).split()
        self.assertEqual(argv[:3], ["fleet", "relay", "admit"])
        self.a.fleet(*argv[1:])
        p2 = c.fleet(*args)
        self.assertIn("STEP init       ok", p2.stdout)
        self.assertIn("STEP registered ok", p2.stdout)
        self.assertIn("STEP start      done", p2.stdout)
        self.assertIn("OK joined c on", p2.stdout)
        self.assertEqual(self._kv(p2.stdout)["pub"], kv["pub"])
        pid = re.search(r"^OK relay agent c \S+ pid=(\d+)", p2.stdout, re.M).group(1)
        agent = subprocess.run(["ps", "-o", "args=", "-p", pid], stdout=subprocess.PIPE, text=True).stdout
        self.assertRegex(agent, r"_run --wait 2(\s|$)", "join --start passes --wait to the agent")
        c.pub = kv["pub"]
        self.a.configure([(self.b, ["ROUTE"]), (c, ["ROUTE"])])
        self.assert_started(self.a, self.a.start())
        self.assertTrue(wait_for(lambda: c.status() == "ok", 30), c.log())
        text = "joined fleet says hi " + os.urandom(4).hex()
        self.assertEqual(c.send("ROUTE", "ROUTE@a", text).returncode, 0)
        self.assertTrue(wait_for(lambda: self.delivered(self.a, "ROUTE", text)), c.log())
        self.assertTrue(wait_for(lambda: c.acks("ROUTE")))
        # a third run changes nothing and says so
        p3 = c.fleet(*args)
        self.assertIn("STEP start      ok", p3.stdout)
        self.assertIn("OK joined c", p3.stdout)

    def test_join_as_admin_is_one_command(self):
        c = Fleet(self.root, "c", self.relay, {"ROUTE": "live"})
        self.addCleanup(c.stop)
        p = c.fleet("relay", "join", "--name", "c", "--endpoint", self.relay.url, "--no-tools",
                    "--admin-token-file", self.relay.admin_file, "--start")
        self.assertIn("STEP admit      done", p.stdout)
        self.assertIn("STEP registered ok", p.stdout)
        self.assertIn("OK joined c on", p.stdout)
        self.assertIn("c", self.relay.roster(self.a.token))
        pid = re.search(r"^OK relay agent c \S+ pid=(\d+)", p.stdout, re.M).group(1)
        agent = subprocess.run(["ps", "-o", "args=", "-p", pid], stdout=subprocess.PIPE, text=True).stdout
        self.assertRegex(agent, r"_run --wait 25(\s|$)", "join --start with no --wait keeps the 25 s long-poll")
        t0 = time.monotonic()
        self.assertTrue(wait_for(lambda: c.status() == "ok", 30), c.log())
        # #366: ok as soon as the relay answered once, not after the first 25s long-poll (join --start's default wait)
        self.assertLess(time.monotonic() - t0, 10, "status ok took the whole first long-poll:\n%s" % c.log())

    def test_join_refuses_a_relay_json_for_another_fleet(self):
        p = self.a.fleet("relay", "join", "--name", "zz", "--endpoint", self.relay.url, "--no-tools", check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("refusing to change it", p.stderr)
        with open(os.path.join(self.a.state, "relay.json")) as f:
            self.assertEqual(json.load(f)["self"]["name"], "a")

    def test_join_refuses_a_wait_out_of_range_before_writing_anything(self):
        c = Fleet(self.root, "c", self.relay, {"ROUTE": "live"})
        self.addCleanup(c.stop)
        for wait in ("26", "-1"):
            p = c.fleet("relay", "join", "--name", "c", "--endpoint", self.relay.url, "--no-tools", "--start",
                        "--wait", wait, check=False)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("--wait must be 0..25", p.stderr)
            self.assertNotIn("STEP", p.stdout)
            self.assertFalse(os.path.exists(os.path.join(c.state, "relay.json")))

    def test_join_peer_replaces_a_non_object_peers_and_keeps_other_keys(self):
        # #336: "peers": [] (or any non-object) made join --peer die on list.update
        cfg_path = os.path.join(self.a.state, "relay.json")
        pub_c = base64.b64encode(os.urandom(32)).decode()
        for bad in ({}, [], [{"name": "x"}], None, "nope"):  # {} is the control
            with self.subTest(peers=bad):
                with open(cfg_path) as f:
                    doc = json.load(f)
                doc["peers"] = bad
                doc["note"] = "kept-%s" % os.urandom(2).hex()
                with open(cfg_path, "w") as f:
                    json.dump(doc, f)
                p = self.a.fleet("relay", "join", "--name", "a", "--endpoint", self.relay.url, "--no-tools",
                                 "--peer", "c=%s:ROUTE" % pub_c, check=False)
                self.assertNotIn("Traceback", p.stderr, p.stderr)
                self.assertIn("STEP peers      done", p.stdout, p.stdout + p.stderr)
                with open(cfg_path) as f:
                    after = json.load(f)
                self.assertEqual(after["peers"], {"c": {"pub": pub_c, "allow": ["ROUTE"]}})
                for k in ("self", "relay", "note"):
                    self.assertEqual(after[k], doc[k])

    def test_revoked_token_stops_agent_with_auth_refused(self):
        self.assert_started(self.b, self.b.start())
        p = self.b.fleet("relay", "revoke", "b", "--admin-token-file", self.relay.admin_file)
        self.assertIn("revoked", p.stdout)
        self.assertTrue(wait_for(lambda: self.b.status() == "auth refused", 30),
                        "status %r\n%s" % (self.b.status(), self.b.log()))
        ls = self.b.fleet("relay", "ls").stdout
        self.assertTrue(wait_for(lambda: "dead" in self.b.fleet("relay", "ls").stdout, 20), ls)

    def test_tokens_and_keys_stay_out_of_argv_env_log_and_side_ls(self):
        pa, pb = self.a.start(), self.b.start()
        self.assert_started(self.a, pa)
        self.assert_started(self.b, pb)
        text = "secret hygiene " + os.urandom(4).hex()
        self.a.send("ROUTE", "ROUTE@b", text)
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "ROUTE", text)))
        with open(self.a.key_file) as f:
            akey = f.read().strip()
        secrets = [self.a.token, self.b.token, self.relay.admin, akey]
        side = self.a.fleet("side", "ls", check=False)
        start_out = pa.stdout + pa.stderr + pb.stdout + pb.stderr
        ps = subprocess.run(["ps", "-axww", "-o", "args="], stdout=subprocess.PIPE, universal_newlines=True).stdout
        ps_env = ""
        for f in (self.a, self.b):
            with open(os.path.join(f.agent_dir(), "side.json")) as fh:
                row = json.load(fh)
            pid = self._agent_pid(f, row["id"])
            if pid:
                ps_env += subprocess.run(["ps", "eww", "-p", str(pid)], stdout=subprocess.PIPE,
                                         universal_newlines=True).stdout
        for s in secrets:
            for where, blob in (("argv (ps)", ps), ("agent env (ps e)", ps_env), ("a log", self.a.log()),
                                ("b log", self.b.log()), ("fleet side ls", side.stdout + side.stderr),
                                ("start output", start_out), ("a inbox", json.dumps(self.a.inbox("ROUTE"))),
                                ("b inbox", json.dumps(self.b.inbox("ROUTE")))):
                self.assertNotIn(s, blob, "a secret leaked into %s" % where)
        self.assertIn("relay", side.stdout)  # control: the agents do show in fleet side ls
        self.assertTrue(ps_env, "control: could not read the agent's environment")

    def _agent_pid(self, f, sid):
        p = subprocess.run([sys.executable, "-c", "import sys, json, fleet_side as s; "
                            "print((s.get(sys.argv[1]) or {}).get('pid') or '')", sid],
                           env=dict(f.env, PYTHONPATH=LIB), stdout=subprocess.PIPE, universal_newlines=True)
        return p.stdout.strip()


class _DropProxy:
    """A loopback HTTP proxy in front of the relay that loses one big POST /v1/send on the wire (#335).

    It forwards every request unchanged, except the `drop_nth` send whose body is over 30000 bytes (a file chunk; a
    manifest or a message is far smaller): that one gets a 200 {"ok":true} back and never reaches the relay."""

    def __init__(self, upstream, drop_nth):
        proxy = self
        self.upstream, self.drop_nth, self.big, self.dropped, self.largest = upstream, drop_nth, 0, 0, 0
        self.lock = threading.Lock()

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _forward(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else None
                if method == "POST" and self.path == "/v1/send" and body:
                    with proxy.lock:
                        proxy.largest = max(proxy.largest, len(body))
                        drop = False
                        if len(body) > 30000:
                            proxy.big += 1
                            drop = proxy.big == proxy.drop_nth
                            proxy.dropped += drop
                    if drop:
                        out = json.dumps({"ok": True, "id": json.loads(body)["id"]}).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(out)))
                        self.end_headers()
                        self.wfile.write(out)
                        return
                headers = {k: v for k, v in self.headers.items() if k.lower() in ("authorization", "content-type")}
                req = urllib.request.Request(proxy.upstream + self.path, data=body, method=method, headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=60) as r:
                        status, out = r.status, r.read()
                except urllib.error.HTTPError as e:
                    status, out = e.code, e.read()
                except Exception:  # the relay stopped under a held recv (teardown): answer, don't print a trace
                    status, out = 502, b"{}"
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_GET(self):
                self._forward("GET")

            def do_POST(self):
                self._forward("POST")

        self.srv = _LoopbackServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestRelayAgentFiles(RelayAgentBase):
    """`fleet relay send-file` (#335) between two fleets through real agents and the real relay: 1 MiB in chunks
    under the 64 KiB cap, and the same with one chunk lost on the wire (asked for again, resent, never partial)."""
    AGENT_WAIT = 1  # latency only: NACK_S=4 and EXPIRE_S=5 stay as they are

    def tree(self, total=1024 * 1024):
        src = os.path.join(self.root, "src", "call-0001")
        out, sizes = {}, [("transcript.md", total // 2), ("lines.jsonl", total // 4),
                          ("notes/summary.md", total - total // 2 - total // 4)]
        for i, (name, size) in enumerate(sizes):
            data = (hashlib.sha256(name.encode()).digest() * (size // 32 + 1))[:size]
            p = os.path.join(src, *name.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
            out["call-0001/" + name] = data
        return src, out

    def dropped(self, xfer):
        root = os.path.join(self.b.state, "relay", "files", "a", xfer)
        out = {}
        for d, _, files in os.walk(root):
            for fn in files:
                if fn != ".relay-manifest.json":
                    with open(os.path.join(d, fn), "rb") as f:
                        out[os.path.relpath(os.path.join(d, fn), root).replace(os.sep, "/")] = f.read()
        return out

    def send_file(self, src, wait="90"):
        p = self.a.fleet("relay", "send-file", "worker-1@b", src, "--wait", wait, check=False)
        m = re.search(r"QUEUED ([0-9a-f]{32})", p.stdout)
        self.assertIsNotNone(m, p.stdout + p.stderr)
        return p, m.group(1)

    def start_both(self):
        self.assert_started(self.a, self.a.start())
        self.assert_started(self.b, self.b.start())

    def test_permanent_file_storage_error_refuses_one_transfer_and_delivers_text(self):
        src, _ = self.tree(total=1024)
        with open(os.path.join(self.b.bin, "sitecustomize.py"), "w") as hook:
            hook.write(
                "import errno, os\n"
                "real_open = os.open\n"
                "def inject(path, *args, **kwargs):\n"
                "    if '/.staging/' in str(path) and str(path).endswith('/transcript.md'):\n"
                "        raise OSError(errno.ENAMETOOLONG, 'File name too long')\n"
                "    return real_open(path, *args, **kwargs)\n"
                "os.open = inject\n"
            )
        self.b.env["PYTHONPATH"] = os.pathsep.join((self.b.bin, LIB))
        self.start_both()
        _, xfer = self.send_file(src, wait="0")
        self.assertEqual(self.a.send("ROUTE", "ROUTE@b", "text after impossible file").returncode, 0)
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "ROUTE", "text after impossible file"), 8), self.b.log())
        self.assertTrue(wait_for(lambda: any(xfer in m["text"] and "File name too long" in m["text"]
                                            for m in self.a.inbox("ROUTE")), 8), self.a.log())
        self.assertEqual(self.dropped(xfer), {})

    def test_read_only_file_drop_retries_without_blocking_text_or_losing_chunks(self):
        self.b.env["FLEET_RELAY_STORAGE_RETRY_MAX_S"] = "0.25"  # a retry soon after the chmod, not 2 or 4 s later
        src, want = self.tree(total=65536)
        drop = os.path.join(self.b.state, "relay", "files")
        os.makedirs(drop, mode=0o500)
        self.addCleanup(lambda: os.path.exists(drop) and os.chmod(drop, 0o700))
        self.start_both()
        _, xfer = self.send_file(src, wait="0")
        self.assertEqual(self.a.send("ROUTE", "ROUTE@b", "text during read-only drop").returncode, 0)
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "ROUTE", "text during read-only drop"), 8), self.b.log())
        self.assertTrue(wait_for(lambda: "held file transfer " + xfer in self.b.log(), 8), self.b.log())
        self.assertEqual(self.dropped(xfer), {})
        self.assertFalse(any(xfer in m["text"] for m in self.a.inbox("ROUTE")))
        os.chmod(drop, 0o700)
        self.assertTrue(wait_for(lambda: any(xfer in m["text"] and " delivered " in m["text"]
                                            for m in self.a.inbox("ROUTE")), 15), self.b.log())
        self.assertEqual(self.dropped(xfer), want)

    def test_read_only_file_drop_expires_without_stalling_receiver_timer(self):
        src, _ = self.tree(total=1024)
        drop = os.path.join(self.b.state, "relay", "files")
        os.makedirs(drop, mode=0o500)
        self.b.env["FLEET_RELAY_FILE_EXPIRE_S"] = "5"
        self.start_both()
        _, xfer = self.send_file(src, wait="0")
        held = wait_for(lambda: "held file transfer " + xfer in self.b.log(), 8)
        self.assertEqual(self.a.send("ROUTE", "ROUTE@b", "text while expiry runs").returncode, 0)
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "ROUTE", "text while expiry runs"), 8), self.b.log())
        self.assertTrue(held, self.b.log())
        self.assertTrue(wait_for(lambda: any(xfer in m["text"] and "partial transfer dropped" in m["text"]
                                            for m in self.a.inbox("ROUTE")), 15), self.b.log())
        self.assertFalse(os.path.exists(os.path.join(self.b.state, "relay", "incoming", "a", xfer)))

    def test_1mib_crosses_through_both_agents(self):
        src, want = self.tree()
        self.start_both()
        p, x = self.send_file(src)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr + self.a.log() + self.b.log())
        self.assertIn("DELIVERED %s" % x, p.stdout)
        self.assertEqual(self.dropped(x), want)
        notes = [m["text"] for m in self.b.inbox("worker-1") if m.get("text", "").startswith("RELAY-FILE ")]
        self.assertEqual(len(notes), 1, notes)
        self.assertTrue(any(r[:1] == ["reopen"] for r in self.b.reopens()), self.b.reopens())

    def test_dropped_chunk_resent_and_never_partial(self):
        src, want = self.tree()
        proxy = _DropProxy(self.relay.url, drop_nth=4)
        self.addCleanup(proxy.stop)
        self.a.configure([(self.b, ["ROUTE"])])
        with open(os.path.join(self.a.state, "relay.json")) as f:
            cfg = json.load(f)
        cfg["relay"]["endpoint"] = proxy.url
        with open(os.path.join(self.a.state, "relay.json"), "w") as f:
            json.dump(cfg, f)
        self.b.env["FLEET_RELAY_FILE_NACK_S"] = "4"
        self.start_both()
        p, x = self.send_file(src, wait="1")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        final = os.path.join(self.b.state, "relay", "files", "a", x)
        incoming = os.path.join(self.b.state, "relay", "incoming", "a", x, "c")
        self.assertTrue(wait_for(lambda: proxy.dropped == 1 and os.path.isdir(incoming)
                                 and len(os.listdir(incoming)) == 31, 60),
                        "dropped=%d %s" % (proxy.dropped, self.b.log()))
        self.assertFalse(os.path.exists(final), "a partial transfer reached the drop dir")
        meta = os.path.join(self.a.state, "relay", "sending", x, "meta.json")
        self.assertTrue(wait_for(lambda: _lines(meta) and _lines(meta)[0].get("state") == "delivered", 90),
                        "%s\n%s\n%s" % (_lines(meta), self.a.log(), self.b.log()))
        self.assertEqual(_lines(meta)[0]["rounds"], 1)
        self.assertEqual(self.dropped(x), want)
        self.assertLessEqual(proxy.largest, 65536)
        acks = [m["text"] for m in self.a.inbox("ROUTE") if m.get("text", "").startswith("RELAY-FILE-ACK")]
        self.assertEqual(len(acks), 1, acks)
        self.assertIn("%s delivered worker-1@b" % x, acks[0])


@unittest.skipUnless(CF_DIR and os.path.isdir(os.path.join(CF_DIR, "node_modules")),
                     "FLEET_RELAY_TEST_CF_DIR (a deploy/relay/cloudflare checkout with node_modules) not set")
class TestRelayAgentFilesCloudflare(TestRelayAgentFiles):
    RELAY = CfRelay


@unittest.skipUnless(CF_DIR and os.path.isdir(os.path.join(CF_DIR, "node_modules")),
                     "FLEET_RELAY_TEST_CF_DIR (a deploy/relay/cloudflare checkout with node_modules) not set")
class TestRelayAgentCloudflare(TestRelayAgent):
    RELAY = CfRelay


def _fake_tool(tool):
    """A stand-in cloudflared or wrangler: records argv and whether CLOUDFLARE_API_TOKEN reached it."""
    return ("#!/bin/sh\n"
            "printf '%s|%s\\n' \"$*\" \"${CLOUDFLARE_API_TOKEN:-unset}\" >> \"$0.argv\"\n"
            "case \"$1\" in\n"
            "  --version) echo '" + tool + " 9.9.9';;\n"
            "  whoami) echo 'You are not authenticated. Please run wrangler login.'; exit 1;;\n"
            "esac\n"
            "exit 0\n")


def _fake_installer(bindir, tool):
    """A stand-in brew or bun: records argv and drops the fake tool into bindir."""
    target = os.path.join(bindir, tool)
    return ("#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >> \"$0.argv\"\n"
            "cat > '" + target + "' <<'EOS'\n" + _fake_tool(tool) + "EOS\n"
            "chmod 755 '" + target + "'\n")


class TestRelayPeerFiles(RelayAgentBase):
    """#362: `fleet relay peer FLEET --files off|on` sets peers.<fleet>.files; join --peer keeps it on a rerun."""
    AGENT_WAIT = 1

    def _cfg(self):
        with open(os.path.join(self.a.state, "relay.json")) as f:
            return json.load(f)

    def _raw(self):
        with open(os.path.join(self.a.state, "relay.json"), "rb") as f:
            return f.read()

    def _loaded_files(self):
        code = "import fleet_relay as r, json; print(json.dumps(r.load_config()['peers']['b']['files']))"
        p = subprocess.run([sys.executable, "-c", code], env=dict(self.a.env, PYTHONPATH=LIB),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_peer_files_off_then_on_keeps_pub_allow_and_other_keys(self):
        doc = self._cfg()
        doc["note"] = "kept"
        with open(os.path.join(self.a.state, "relay.json"), "w") as f:
            json.dump(doc, f)
        self.relay.stop()  # no relay call: the command works with the relay down
        p = self.a.fleet("relay", "peer", "b", "--files", "off", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("files=off", p.stdout)
        after = self._cfg()
        self.assertEqual(after["peers"]["b"], {"pub": self.b.pub, "allow": ["ROUTE"], "files": False})
        for k in ("self", "relay", "note"):
            self.assertEqual(after[k], doc[k])
        self.assertIs(self._loaded_files(), False)
        show = self.a.fleet("relay", "peer", "b", check=False)
        self.assertEqual(show.returncode, 0, show.stderr)
        self.assertIn("files=off", show.stdout)
        self.assertIn("allow=ROUTE", show.stdout)
        p = self.a.fleet("relay", "peer", "b", "--files", "on", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIs(self._cfg()["peers"]["b"]["files"], True)
        self.assertIs(self._loaded_files(), True)
        self.assertEqual(os.stat(os.path.join(self.a.state, "relay.json")).st_mode & 0o777, 0o600)

    def test_peer_refuses_unknown_peer_and_bad_value_and_leaves_the_file(self):
        before = self._raw()
        for args, rc in ((["peer", "zz", "--files", "off"], 1), (["peer", "b", "--files", "maybe"], 2),
                         (["peer", "Bad_Name", "--files", "off"], 1)):
            with self.subTest(args=args):
                p = self.a.fleet("relay", *args, check=False)
                self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
                self.assertNotIn("Traceback", p.stderr, p.stderr)
                self.assertEqual(self._raw(), before)

    def test_running_agent_picks_up_peer_files_change_without_restart(self):
        """#589: the running agent rereads relay.json on its next pump; neither the verb nor a hand edit needs a
        restart, and a broken hand edit keeps the last good config."""
        self.assert_started(self.a, self.a.start())
        wait_for(lambda: "status: ok" in self.a.log())
        p = self.a.fleet("relay", "peer", "b", "--files", "off")
        self.assertNotIn("NOTE", p.stdout)
        self.assertTrue(wait_for(lambda: "relay.json reloaded: peers b(files off)" in self.a.log()), self.a.log())
        doc = self._cfg()
        path = os.path.join(self.a.state, "relay.json")
        with open(path, "w") as f:
            f.write("{ not json")
        self.assertTrue(wait_for(lambda: "keeping the last good config" in self.a.log()), self.a.log())
        doc["peers"]["b"]["files"] = True
        with open(path, "w") as f:  # a hand edit, in place
            json.dump(doc, f, indent=1)
        self.assertTrue(wait_for(lambda: "relay.json reloaded: peers b(files on)" in self.a.log()), self.a.log())
        self.assertIn("status: ok", self.a.log())
        self.assertNotIn("crashed", self.a.log())

    def test_join_peer_rerun_keeps_files_off(self):
        doc = self._cfg()  # set by hand, so this case is red on the join bug alone
        doc["peers"]["b"]["files"] = False
        with open(os.path.join(self.a.state, "relay.json"), "w") as f:
            json.dump(doc, f)
        p = self.a.fleet("relay", "join", "--name", "a", "--endpoint", self.relay.url, "--no-tools",
                         "--peer", "b=%s:ROUTE,DECIDE" % self.b.pub, check=False)
        self.assertIn("STEP peers      done", p.stdout, p.stdout + p.stderr)
        self.assertEqual(self._cfg()["peers"]["b"], {"pub": self.b.pub, "allow": ["ROUTE", "DECIDE"], "files": False})


class TestRelayPeerAllow(RelayAgentBase):
    """#519: `fleet relay peer FLEET --allow LANE[,LANE]` adds lanes to peers.<fleet>.allow, `--disallow` drops them,
    `--allow-default` goes back to the default list (no allow key); each edit is checked first and written atomically
    (mode 600, every other key kept), a refusal leaves relay.json byte-identical, and a join --peer rerun with no lane
    list keeps the list. ROUTE or the human only."""
    AGENT_WAIT = 1

    def _path(self, f=None):
        return os.path.join((f or self.a).state, "relay.json")

    def _cfg(self, f=None):
        with open(self._path(f)) as fh:
            return json.load(fh)

    def _raw(self, f=None):
        with open(self._path(f), "rb") as fh:
            return fh.read()

    def _loaded_allow(self, f=None, peer="b"):
        code = "import fleet_relay as r, json, sys; print(json.dumps(list(r.load_config()['peers'][sys.argv[1]]['allow'])))"
        p = subprocess.run([sys.executable, "-c", code, peer], env=dict((f or self.a).env, PYTHONPATH=LIB),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_allow_adds_dedupes_and_keeps_every_other_key_and_mode(self):
        doc = self._cfg()
        doc["note"] = "kept"
        doc["peers"]["b"]["files"] = False
        with open(self._path(), "w") as fh:
            json.dump(doc, fh)
        os.chmod(self._path(), 0o600)
        with open(self._path() + ".tmp", "w") as fh:  # a stale temp file from an old crash must not lend its mode
            fh.write("junk")
        os.chmod(self._path() + ".tmp", 0o644)
        self.relay.stop()  # no relay call: works with the relay down
        p = self.a.fleet("relay", "peer", "b", "--allow", "worker-1,DECIDE,ROUTE,worker-1", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("allow=ROUTE,worker-1,DECIDE", p.stdout)
        after = self._cfg()
        self.assertEqual(after["peers"]["b"], {"pub": self.b.pub, "allow": ["ROUTE", "worker-1", "DECIDE"], "files": False})
        for k in ("self", "relay", "note"):
            self.assertEqual(after[k], doc[k])
        self.assertEqual(os.stat(self._path()).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(self._path() + ".tmp"))
        self.assertEqual(self._loaded_allow(), ["ROUTE", "worker-1", "DECIDE"])
        again = self._raw()
        p = self.a.fleet("relay", "peer", "b", "--allow", "DECIDE", check=False)  # already there: a no-op
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self._raw(), again)

    def test_files_write_does_not_take_a_stale_temp_files_mode(self):
        os.chmod(self._path(), 0o600)
        with open(self._path() + ".tmp", "w") as fh:  # left by a crash, world-readable
            fh.write("junk")
        os.chmod(self._path() + ".tmp", 0o644)
        p = self.a.fleet("relay", "peer", "b", "--files", "off", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(os.stat(self._path()).st_mode & 0o777, 0o600)

    def test_disallow_drops_names_and_can_leave_an_empty_list(self):
        self.a.fleet("relay", "peer", "b", "--allow", "worker-1,DECIDE")
        p = self.a.fleet("relay", "peer", "b", "--disallow", "worker-1", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self._cfg()["peers"]["b"]["allow"], ["ROUTE", "DECIDE"])
        p = self.a.fleet("relay", "peer", "b", "--disallow", "ROUTE,DECIDE", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self._cfg()["peers"]["b"]["allow"], [])  # empty is reach-nothing, not the default
        self.assertIn("allow=none", p.stdout)
        self.assertIn("NOTE", p.stdout)
        self.assertEqual(self._loaded_allow(), [])

    def test_allow_default_removes_the_key_and_allow_on_a_default_peer_refuses(self):
        p = self.a.fleet("relay", "peer", "b", "--allow-default", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("allow", self._cfg()["peers"]["b"])
        self.assertIn("ROUTE", self._loaded_allow())  # the live default: every desk plus every roster lane
        before = self._raw()
        p = self.a.fleet("relay", "peer", "b", "--allow-default", check=False)  # already default: a no-op
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self._raw(), before)
        # --allow on a peer with the default list refuses: an explicit list would narrow it to the names given
        p = self.a.fleet("relay", "peer", "b", "--allow", "worker-9", check=False)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("default", p.stderr)
        self.assertEqual(self._raw(), before)
        p = self.a.fleet("relay", "peer", "b", "--disallow", "ROUTE", check=False)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self._raw(), before)

    def test_refusals_leave_the_file_byte_identical(self):
        before = self._raw()
        cases = ((["zz", "--allow", "ROUTE"], 1),                    # unknown peer
                 (["b", "--allow", "bad name"], 1),                   # not a lane name
                 (["b", "--allow", "x@y"], 1),
                 (["b", "--allow", ","], 1),                          # no names
                 (["b", "--disallow", "nobody"], 1),                  # not on the list
                 (["b", "--allow", "ROUTE", "--disallow", "ROUTE"], 2),  # one edit at a time
                 (["b", "--allow", "x", "--allow-default"], 2),
                 (["Bad_Name", "--allow", "x"], 1),
                 (["b", "--renamed-to", "c", "--allow", "x"], 1))        # a rename would write first
        for args, rc in cases:
            with self.subTest(args=args):
                p = self.a.fleet("relay", "peer", *args, check=False)
                self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
                self.assertNotIn("Traceback", p.stderr, p.stderr)
                self.assertEqual(self._raw(), before)

    def test_only_route_or_the_human_edits_the_allow_list(self):
        before = self._raw()
        env = dict(self.a.env, FLEET_ROLE="worker")
        p = subprocess.run([FLEET, "relay", "peer", "b", "--allow", "worker-1"], env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("role worker", p.stderr)
        self.assertEqual(self._raw(), before)
        show = subprocess.run([FLEET, "relay", "peer", "b"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              stdin=subprocess.DEVNULL, universal_newlines=True, timeout=60)
        self.assertEqual(show.returncode, 0, show.stderr)  # showing stays open to every lane
        p = subprocess.run([FLEET, "relay", "peer", "b", "--allow", "worker-1"], env=dict(self.a.env, FLEET_ROLE="route"),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_join_peer_rerun_without_lanes_keeps_the_allow_list(self):
        doc = self._cfg()  # set by hand, so this case is red on the join bug alone
        doc["peers"]["b"]["allow"] = ["ROUTE", "DECIDE"]
        with open(self._path(), "w") as fh:
            json.dump(doc, fh)
        p = self.a.fleet("relay", "join", "--name", "a", "--endpoint", self.relay.url, "--no-tools",
                         "--peer", "b=%s" % self.b.pub, check=False)
        self.assertIn("STEP peers      done", p.stdout, p.stdout + p.stderr)
        self.assertEqual(self._cfg()["peers"]["b"], {"pub": self.b.pub, "allow": ["ROUTE", "DECIDE"]})
        p = self.a.fleet("relay", "join", "--name", "a", "--endpoint", self.relay.url, "--no-tools",
                         "--peer", "b=%s:ROUTE" % self.b.pub, check=False)  # an explicit list still replaces it
        self.assertIn("STEP peers      done", p.stdout, p.stdout + p.stderr)
        self.assertEqual(self._cfg()["peers"]["b"]["allow"], ["ROUTE"])

    def test_running_agent_takes_an_added_lane_without_a_restart(self):
        self.b.configure([(self.a, ["ROUTE"])])  # b lets a reach ROUTE only
        self.assert_started(self.a, self.a.start())
        self.assert_started(self.b, self.b.start())
        sid = _read_side(self.b)["id"]
        t1 = "before allow " + os.urandom(4).hex()
        self.assertEqual(self.a.send("ROUTE", "worker-1@b", t1).returncode, 0)
        self.assertTrue(wait_for(lambda: any("refused" in m["text"] for m in self.a.acks("ROUTE"))),
                        "a never got a refused RELAY-ACK: %r\n%s" % (self.a.acks("ROUTE"), self.b.log()))
        self.assertFalse(self.delivered(self.b, "worker-1", t1))
        p = self.b.fleet("relay", "peer", "a", "--allow", "worker-1", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(wait_for(lambda: "relay.json reloaded" in self.b.log()), self.b.log())
        t2 = "after allow " + os.urandom(4).hex()
        self.assertEqual(self.a.send("ROUTE", "worker-1@b", t2).returncode, 0)
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "worker-1", t2)), self.b.log())
        self.assertEqual(_read_side(self.b)["id"], sid)  # the same agent run took it


def _read_side(f):
    with open(os.path.join(f.agent_dir(), "side.json")) as fh:
        return json.load(fh)


def _side_row(f, sid):
    p = subprocess.run([sys.executable, "-c", "import sys, json, fleet_side as s; print(json.dumps(s.get(sys.argv[1])))",
                        sid], env=dict(f.env, PYTHONPATH=LIB), stdout=subprocess.PIPE, universal_newlines=True, timeout=60)
    return json.loads(p.stdout)


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# Writer A runs `fleet relay ...` with os.replace wrapped: when it is about to replace relay.json (its read done, its
# new doc in hand) it marks that and waits, up to a bound, for writer B to finish. Without one lock held from read to
# write, B reads, writes and exits inside that window and A's stale doc then drops B's change. With the lock, B can't
# read until A is done, so A's bound runs out (the proof that B was held), A writes, B reads A's change and adds its own.
_RACER = r"""
import os, runpy, sys, time
mark, wait_for, bound = sys.argv[1], sys.argv[2], float(sys.argv[3])
real = os.replace
def paused(src, dst, *a, **k):
    if os.path.basename(dst) == "relay.json" and not os.path.exists(mark):
        open(mark, "w").close()
        end = time.monotonic() + bound
        while time.monotonic() < end and not os.path.exists(wait_for):
            time.sleep(0.02)
    return real(src, dst, *a, **k)
os.replace = paused
lib = os.environ["RACE_LIB"]
sys.path.insert(0, lib)
sys.argv = [os.path.join(lib, "fleet_relay_agent.py")] + sys.argv[5:]  # bin/fleet drops the word relay too
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class TestRelayConfigWritersRace(RelayAgentBase):
    """#519: every relay.json writer (peer --allow/--files/--type/--auto-forward/--renamed-to, type, join --peer) holds
    one lock from its read to its write, so two writers at once never lose a change."""
    AGENT_WAIT = 1
    HOLD_S = 5  # how long A holds its write open; B finishing inside it means B was not held

    def _cfg(self):
        with open(os.path.join(self.a.state, "relay.json")) as fh:
            return json.load(fh)

    def _race(self, a_args, b_args):
        d = tempfile.mkdtemp(dir=self.root)
        mark, b_done = os.path.join(d, "a-writing"), os.path.join(d, "b-done")
        pa = subprocess.Popen([sys.executable, "-c", _RACER, mark, b_done, str(self.HOLD_S)] + list(a_args),
                              env=dict(self.a.env, RACE_LIB=LIB), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              stdin=subprocess.DEVNULL, universal_newlines=True)
        try:
            end = time.monotonic() + 60
            while not os.path.exists(mark) and pa.poll() is None and time.monotonic() < end:
                time.sleep(0.02)
            if not os.path.exists(mark):
                pa.kill()
                out, err = pa.communicate(timeout=60)
                self.fail("writer A never reached its relay.json write: %s\n%s%s" % (a_args, out, err))
            pb = subprocess.Popen([FLEET] + list(b_args), env=self.a.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, universal_newlines=True)
            out_b, err_b = pb.communicate(timeout=120)
            open(b_done, "w").close()
            out_a, err_a = pa.communicate(timeout=120)
        finally:
            for p in (pa, locals().get("pb")):
                if p is not None and p.poll() is None:
                    p.kill()
                    p.wait()
        self.assertEqual(pa.returncode, 0, "A %s\n%s%s" % (a_args, out_a, err_a))
        self.assertEqual(pb.returncode, 0, "B %s\n%s%s" % (b_args, out_b, err_b))
        return self._cfg()

    def test_two_writers_at_once_lose_neither_change(self):
        self.relay.stop()  # none of these writers calls the relay
        path = os.path.join(self.a.state, "relay.json")
        with open(path, "rb") as fh:
            original = fh.read()
        join_b = ["relay", "join", "--name", "a", "--endpoint", self.relay.url, "--no-tools",
                  "--peer", "b=%s:ROUTE,worker-2" % self.b.pub]
        cases = [
            ("allow vs files", ["relay", "peer", "b", "--allow", "worker-1"], ["relay", "peer", "b", "--files", "off"],
             lambda c: (c["peers"]["b"].get("allow"), c["peers"]["b"].get("files")), (["ROUTE", "worker-1"], False)),
            ("files vs type", ["relay", "peer", "b", "--files", "off"], ["relay", "type", "personal"],
             lambda c: (c["peers"]["b"].get("files"), c["self"].get("type")), (False, "personal")),
            ("type vs join", ["relay", "type", "personal"], join_b,
             lambda c: (c["self"].get("type"), c["peers"]["b"].get("allow")), ("personal", ["ROUTE", "worker-2"])),
            ("join vs peer type", join_b, ["relay", "peer", "b", "--type", "personal"],
             lambda c: (c["peers"]["b"].get("allow"), c["peers"]["b"].get("type")), (["ROUTE", "worker-2"], "personal")),
            ("disallow vs auto-forward off", ["relay", "peer", "b", "--disallow", "ROUTE"],
             ["relay", "peer", "b", "--auto-forward", "off"],
             lambda c: (c["peers"]["b"].get("allow"), c["peers"]["b"].get("auto_forward")), ([], False)),
            ("rename vs type", ["relay", "peer", "b", "--renamed-to", "bb"], ["relay", "type", "personal"],
             lambda c: ("bb" in c["peers"] and "b" not in c["peers"], c["self"].get("type")), (True, "personal")),
        ]
        for name, a_args, b_args, got, want in cases:
            with self.subTest(name):
                with open(path, "wb") as fh:
                    fh.write(original)
                os.chmod(path, 0o600)
                after = self._race(a_args, b_args)
                self.assertEqual(got(after), want, "%s: %s" % (name, json.dumps(after, sort_keys=True)))
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
                self.assertFalse(os.path.exists(path + ".tmp"))


class TestRelayRestart(RelayAgentBase):
    """#519: `fleet relay restart` stops the running agent, waits for it to exit, then starts it again with the same
    bound and parent; --dry-run says what it would do and changes nothing; a stopped agent is not started."""
    AGENT_WAIT = 1

    def test_restart_replaces_the_agent_and_messages_still_flow(self):
        self.assert_started(self.a, self.a.start())
        self.assert_started(self.b, self.b.start())
        old = _read_side(self.b)
        old_row = _side_row(self.b, old["id"])
        p = self.b.fleet("relay", "restart", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("OK restarted the relay agent", p.stdout)
        new = _read_side(self.b)
        self.assertNotEqual(new["id"], old["id"])
        new_row = _side_row(self.b, new["id"])
        self.assertTrue(_side_row(self.b, old["id"]).get("endedAt"), "the old run never ended")
        self.assertFalse(_pid_alive(old_row["pid"]), "the old agent pid %s is still alive" % old_row["pid"])
        self.assertEqual(new_row["boundSec"], old_row["boundSec"])
        self.assertEqual(new_row["parent"], old_row["parent"])
        self.assertEqual(new["wait"], old["wait"])  # the long-poll wait carries over
        self.assertEqual(new["wait"], self.AGENT_WAIT)
        self.assertFalse(os.path.exists(os.path.join(self.b.agent_dir(), "hold")))
        self.assertTrue(wait_for(lambda: self.b.status() == "ok", 30), self.b.log())
        text = "after restart " + os.urandom(4).hex()
        self.assertEqual(self.a.send("ROUTE", "worker-1@b", text).returncode, 0)
        self.assertTrue(wait_for(lambda: self.delivered(self.b, "worker-1", text)), self.b.log())

    def test_dry_run_changes_nothing(self):
        self.assert_started(self.b, self.b.start())
        old = _read_side(self.b)
        pid = _side_row(self.b, old["id"])["pid"]
        p = self.b.fleet("relay", "restart", "--dry-run", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("DRY-RUN", p.stdout)
        self.assertIn(str(pid), p.stdout)
        self.assertEqual(_read_side(self.b), old)
        self.assertTrue(_pid_alive(pid))
        self.assertIsNone(_side_row(self.b, old["id"]).get("endedAt"))
        self.assertFalse(os.path.exists(os.path.join(self.b.agent_dir(), "hold")))

    def test_a_stopped_agent_is_not_started(self):
        self.assert_started(self.b, self.b.start())
        self.b.stop()
        side = _read_side(self.b)
        p = self.b.fleet("relay", "restart", check=False)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("not running", p.stderr)
        self.assertEqual(_read_side(self.b), side)
        self.assertTrue(os.path.exists(os.path.join(self.b.agent_dir(), "hold")))  # the stop hold stays

    def test_a_broken_config_refuses_before_stopping(self):
        self.assert_started(self.b, self.b.start())
        old = _read_side(self.b)
        pid = _side_row(self.b, old["id"])["pid"]
        with open(self._cfg_path(), "w") as fh:
            fh.write("{ not json")
        p = self.b.fleet("relay", "restart", check=False)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertTrue(_pid_alive(pid), "a refused restart stopped the agent")
        self.assertEqual(_read_side(self.b), old)

    def test_only_route_or_the_human_restarts(self):
        self.assert_started(self.b, self.b.start())
        old = _read_side(self.b)
        p = subprocess.run([FLEET, "relay", "restart"], env=dict(self.b.env, FLEET_ROLE="worker"),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("role worker", p.stderr)
        self.assertEqual(_read_side(self.b), old)

    def _cfg_path(self):
        return os.path.join(self.b.state, "relay.json")


class TestRelayFleetType(RelayAgentBase):
    """#577: each fleet and each peer is personal or company (relay.json self.type, peers.<fleet>.type); unset is
    company, the stricter one. `fleet relay type` and `fleet relay peer --type` set it; status, peer and check show it."""

    def _path(self):
        return os.path.join(self.a.state, "relay.json")

    def _cfg(self):
        with open(self._path()) as f:
            return json.load(f)

    def _raw(self):
        with open(self._path(), "rb") as f:
            return f.read()

    def _loaded(self):
        code = ("import fleet_relay as r, json; c = r.load_config(); "
                "print(json.dumps([c['self']['type'], c['peers']['b']['type'], r.fleet_type(c['self']['type']), "
                "r.fleet_type(c['peers']['b']['type'])]))")
        p = subprocess.run([sys.executable, "-c", code], env=dict(self.a.env, PYTHONPATH=LIB),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_unset_is_company_and_shown_as_unset(self):
        self.relay.stop()  # no relay call anywhere here
        self.assertEqual(self._loaded(), [None, None, "company", "company"])
        p = self.a.fleet("relay", "type", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("fleet a: type=company (unset)", p.stdout)
        p = self.a.fleet("relay", "peer", "b", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("type=company (unset)", p.stdout)
        p = self.a.fleet("relay", "status", check=False)
        self.assertIn("fleet a (company (unset))", p.stdout, p.stdout + p.stderr)
        self.assertIn("b (company (unset))", p.stdout)
        p = self.a.fleet("relay", "check", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(p.stdout.startswith("relay.json OK: fleet a, peers b"), p.stdout)
        self.assertIn("types: a=company (unset), b=company (unset)", p.stdout)

    def test_set_self_and_peer_type_keeps_other_keys_and_shows_it(self):
        doc = self._cfg()
        doc["note"] = "kept"
        with open(self._path(), "w") as f:
            json.dump(doc, f)
        self.relay.stop()
        p = self.a.fleet("relay", "type", "personal", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("fleet a: type=personal", p.stdout)
        p = self.a.fleet("relay", "peer", "b", "--type", "company", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("type=company", p.stdout)
        self.assertNotIn("(unset)", p.stdout)
        after = self._cfg()
        self.assertEqual(after["self"], dict(doc["self"], type="personal"))
        self.assertEqual(after["peers"]["b"], dict(doc["peers"]["b"], type="company"))
        for k in ("relay", "note"):
            self.assertEqual(after[k], doc[k])
        self.assertEqual(os.stat(self._path()).st_mode & 0o777, 0o600)
        self.assertEqual(self._loaded(), ["personal", "company", "personal", "company"])
        p = self.a.fleet("relay", "status", check=False)
        self.assertIn("fleet a (personal)", p.stdout, p.stdout + p.stderr)
        self.assertIn("b (company)", p.stdout)
        p = self.a.fleet("relay", "check", check=False)
        self.assertIn("types: a=personal, b=company", p.stdout, p.stdout + p.stderr)
        # setting --files leaves the type alone, and setting --type leaves files alone
        self.a.fleet("relay", "peer", "b", "--files", "off")
        self.a.fleet("relay", "peer", "b", "--type", "personal")
        self.assertEqual(self._cfg()["peers"]["b"]["files"], False)
        self.assertEqual(self._cfg()["peers"]["b"]["type"], "personal")

    def test_join_peer_rerun_keeps_the_peer_type(self):
        doc = self._cfg()
        doc["peers"]["b"]["type"] = "personal"
        with open(self._path(), "w") as f:
            json.dump(doc, f)
        p = self.a.fleet("relay", "join", "--name", "a", "--endpoint", self.relay.url, "--no-tools",
                         "--peer", "b=%s:ROUTE" % self.b.pub, check=False)
        self.assertIn("STEP peers      done", p.stdout, p.stdout + p.stderr)
        self.assertEqual(self._cfg()["peers"]["b"]["type"], "personal")

    def test_join_peer_rerun_keeps_the_calendar_only_switch(self):  # #993
        for setting in ({"auto_forward_only": "calendar"}, {"auto_forward": True}, {"auto_forward": False}):
            with self.subTest(setting):
                doc = self._cfg()
                doc["peers"]["b"] = dict({"pub": self.b.pub, "allow": ["ROUTE"]}, **setting)
                with open(self._path(), "w") as f:
                    json.dump(doc, f)
                p = self.a.fleet("relay", "join", "--name", "a", "--endpoint", self.relay.url, "--no-tools",
                                 "--peer", "b=%s:ROUTE" % self.b.pub, check=False)
                self.assertIn("STEP peers      done", p.stdout, p.stdout + p.stderr)
                self.assertEqual(self._cfg()["peers"]["b"], dict({"pub": self.b.pub, "allow": ["ROUTE"]}, **setting))

    def test_refuses_bad_values_and_leaves_the_file(self):
        self.relay.stop()
        before = self._raw()
        for args, rc in ((["type", "work"], 2), (["peer", "b", "--type", "maybe"], 2),
                         (["peer", "zz", "--type", "personal"], 1)):
            with self.subTest(args=args):
                p = self.a.fleet("relay", *args, check=False)
                self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
                self.assertNotIn("Traceback", p.stderr, p.stderr)
                self.assertEqual(self._raw(), before)
        for where in ("self", "peer"):
            with self.subTest(where=where):
                doc = json.loads(before)
                (doc["self"] if where == "self" else doc["peers"]["b"])["type"] = "work"
                with open(self._path(), "w") as f:
                    json.dump(doc, f)
                p = self.a.fleet("relay", "check", check=False)
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertIn("type must be personal or company", p.stderr)
        with open(self._path(), "wb") as f:
            f.write(before)


class TestRelayJoinTools(RelayAgentBase):
    """join installs missing tools with brew/bun, hands Cloudflare sign-ins to AUTH, never logs in itself."""

    def _bin(self):
        d = os.path.join(self.root, "toolbin")
        os.makedirs(d)
        for tool, installer in (("cloudflared", "brew"), ("wrangler", "bun")):
            with open(os.path.join(d, installer), "w") as f:
                f.write(_fake_installer(d, tool))
            os.chmod(os.path.join(d, installer), 0o755)
        return d

    def test_join_installs_tools_and_hands_logins_to_auth(self):
        d = self._bin()
        c = Fleet(self.root, "c", self.relay, {"ROUTE": "live"})
        home = os.path.join(self.root, "home-c")
        os.makedirs(home)
        c.env.update(PATH=os.pathsep.join([d, os.path.dirname(sys.executable), "/usr/bin", "/bin"]), HOME=home,
                     CLOUDFLARE_API_TOKEN="not-for-wrangler-" + os.urandom(4).hex())
        p = c.fleet("relay", "join", "--name", "c", "--endpoint", self.relay.url, "--cloudflare")
        with open(os.path.join(d, "brew.argv")) as f:
            self.assertEqual(f.read().split("\n")[0], "install cloudflared")
        with open(os.path.join(d, "bun.argv")) as f:
            self.assertEqual(f.read().split("\n")[0], "add -g wrangler@4.166.0")
        self.assertIn("STEP cloudflared done    installed cloudflared 9.9.9", p.stdout)
        self.assertIn("STEP wrangler   done    installed wrangler 9.9.9", p.stdout)
        self.assertIn("STEP wrangler-login todo", p.stdout)
        self.assertIn("STEP cloudflared-login todo", p.stdout)
        with open(c.fake_fleet + ".argv") as f:
            asks = [ln for ln in f.read().splitlines() if ln.startswith("auth ask")]
        self.assertEqual(len(asks), 2, asks)
        self.assertIn("wrangler login", asks[0])
        self.assertIn("cloudflared tunnel login", asks[1])
        calls = []
        for tool in ("wrangler", "cloudflared"):
            with open(os.path.join(d, tool + ".argv")) as f:
                calls += f.read().splitlines()
        self.assertFalse([c_ for c_ in calls if "login" in c_.split("|")[0]], calls)
        self.assertTrue(calls and all(c_.endswith("|unset") for c_ in calls), calls)
        # second run: tools are there, nothing is installed again
        os.unlink(os.path.join(d, "brew.argv"))
        p2 = c.fleet("relay", "join", "--name", "c", "--endpoint", self.relay.url)
        self.assertIn("STEP cloudflared ok      cloudflared 9.9.9", p2.stdout)
        self.assertFalse(os.path.exists(os.path.join(d, "brew.argv")))

    def test_no_installer_is_a_todo_not_a_failure(self):
        c = Fleet(self.root, "c", self.relay, {"ROUTE": "live"})
        empty = os.path.join(self.root, "emptybin")
        os.makedirs(empty)
        c.env.update(PATH=os.pathsep.join([empty, os.path.dirname(sys.executable), "/usr/bin", "/bin"]))
        p = c.fleet("relay", "join", "--name", "c", "--endpoint", self.relay.url)
        self.assertIn("STEP cloudflared todo    cloudflared not found and no brew/bun/npm", p.stdout)
        self.assertIn("JOIN INCOMPLETE", p.stdout)


class TestRelayServerBind(BoundedCase):
    """#366: the relay server opens its port without a reverse DNS lookup. http.server's server_bind calls
    socket.getfqdn(host), which took 35 s per start on GitHub's macOS runner (the same trap as #218)."""

    def test_server_starts_without_getfqdn(self):
        root = tempfile.mkdtemp(prefix="tafk-relay-bind-")
        self.addCleanup(shutil.rmtree, root, True)
        tok = os.path.join(root, "admin.tok")
        _secret(tok, "admin-" + os.urandom(8).hex())
        code = ("import socket, runpy, sys\n"
                "def no(*a):\n"
                "    raise SystemExit('FAIL socket.getfqdn called')\n"
                "socket.getfqdn = no\n"
                "sys.argv = [sys.argv[1], '--data', sys.argv[2], '--port', '0', '--admin-token-file', sys.argv[3]]\n"
                "runpy.run_path(sys.argv[0], run_name='__main__')\n")
        p = subprocess.Popen([sys.executable, "-c", code, SERVER, os.path.join(root, "data"), tok],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             universal_newlines=True, start_new_session=True)
        self.addCleanup(p.wait, 10)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        out = []
        for ln in p.stdout:
            out.append(ln)
            if ln.strip() == "READY" or ln.startswith("FAIL"):
                break
        self.assertIn("READY\n", out, "".join(out))
        port = int([ln for ln in out if ln.startswith("PORT ")][0].split()[1])
        with urllib.request.urlopen("http://127.0.0.1:%d/v1/health" % port, timeout=10) as r:  # it serves
            self.assertEqual(r.status, 200)


class _Redirector(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Redirector.seen.append(dict(self.headers))
        self.send_response(302)
        self.send_header("Location", "http://127.0.0.1:9/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET


class TestHttpClient(BoundedCase):
    def setUp(self):
        import fleet_relay_agent as A
        self.A = A

    def test_plain_http_only_on_loopback(self):
        A = self.A
        for bad in ("http://relay.example.net", "ftp://x", "https://u:p@relay.example.net",
                    "https://relay.example.net/?t=1"):
            with self.assertRaises(A.AgentError, msg=bad):
                A.check_endpoint(bad)
        for good in ("https://relay.example.net", "http://127.0.0.1:8080", "http://localhost:1", "http://[::1]:2"):
            A.check_endpoint(good)

    def test_redirect_not_followed_and_user_agent_sent(self):
        A = self.A
        srv = _LoopbackServer(("127.0.0.1", 0), _Redirector)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            class E(Exception):
                def __init__(self, status):
                    super().__init__(status)
                    self.status = status
            c = A.HttpRelayClient("http://127.0.0.1:%d" % srv.server_address[1], "tok-x", timeout=5, http_error=E)
            with self.assertRaises(E) as cm:
                c.recv("", 0)
            self.assertEqual(cm.exception.status, 302)
            self.assertEqual(len(_Redirector.seen), 1, "the redirect was followed")
            self.assertTrue(_Redirector.seen[0].get("User-Agent", "").startswith("tafk-relay/"))
            self.assertNotIn("tok-x", repr(c))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_unreachable_is_not_an_http_error_and_holds_no_url(self):
        A = self.A
        c = A.HttpRelayClient("http://127.0.0.1:9", "tok-y", timeout=3, http_error=RuntimeError)
        with self.assertRaises(A.Unreachable) as cm:
            c.send({"v": 1})
        self.assertNotIn("127.0.0.1", str(cm.exception))
        self.assertNotIn("tok-y", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
