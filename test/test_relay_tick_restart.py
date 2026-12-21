#!/usr/bin/env python3
"""fleet tick restarts a stopped relay agent, bounded and backed off (issue #339).

The relay agent is a side run with a bound (12h at most). When the bound passes, the agent crashes or the machine
reboots, it stays down until someone runs `fleet relay start`. Now `fleet tick` restarts an agent that was started
before (relay/agent/side.json) and prints `RELAY restarted the relay agent (side S.. pid=N)`.

Real relay server (lib/fleet_relay_server.py on loopback), real agents through `bin/fleet relay start`, killed by pid,
then the real `bin/fleet tick`. Every wait is a bounded poll.

  no relay.json: tick says nothing and writes nothing
  killed: tick restarts it, `fleet relay ls` alive, the next tick is quiet and resets the failure count
  `fleet relay stop` holds it down until the next `fleet relay start`
  `auth refused` (the relay answered 401): never restarted, one WARN naming `fleet relay start`
  backoff: no retry inside the wait after a failed restart; after 6 failed restarts in a row a give-up WARN
  reboot behind a TLS-intercepting proxy: relay.json's trust_ca_file (#356) names a CA with no keyUsage (Python 3.13+
  strict mode refuses it); with no SSL_CERT_FILE and the CA not in the trust store, the restarted agent reaches ok

Run: env -u FLEET_ROLE python3 -m unittest test/test_relay_tick_restart.py
"""
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_relay_agent as ra  # noqa: E402
import test_relay_trust_ca as tc  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402


def _pid(fleet):
    m = re.search(r"side run (\S+) pid=(\d+)", fleet.fleet("relay", "status").stdout)
    return int(m.group(2)) if m else None


def _kill(fleet):
    """A crash: SIGKILL the agent's process group, then wait for `fleet relay ls` to say dead."""
    pid = _pid(fleet)
    assert pid, fleet.fleet("relay", "status").stdout
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        os.kill(pid, signal.SIGKILL)
    assert ra.wait_for(lambda: " dead " in fleet.fleet("relay", "ls").stdout + " ", 20), \
        fleet.fleet("relay", "ls").stdout


def _tick(fleet):
    p = fleet.fleet("tick", check=False)
    return p.stdout + p.stderr


def _relay_lines(out):
    return [ln for ln in out.splitlines() if ln.startswith("RELAY ") or "relay agent" in ln]


class TickRestartBase(ra.RelayAgentBase):
    def setUp(self):
        super().setUp()
        for f in (self.a, self.b):
            no_host_tick(f.env, self.root)  # #383: a full tick also reads the browser and the home

    def restarts(self, fleet):
        return os.path.join(fleet.agent_dir(), "restarts.json")

    def alive(self, fleet):
        return " alive " in fleet.fleet("relay", "ls").stdout + " "


class TestRelayTickRestart(TickRestartBase):
    def test_no_relay_json_tick_says_nothing_and_writes_nothing(self):
        os.unlink(os.path.join(self.b.state, "relay.json"))
        out = _tick(self.b)
        self.assertEqual(_relay_lines(out), [], out)
        self.assertFalse(os.path.exists(os.path.join(self.b.state, "relay")), out)

    def test_never_started_is_left_alone(self):
        out = _tick(self.b)
        self.assertEqual(_relay_lines(out), [], out)
        self.assertFalse(os.path.exists(self.b.agent_dir()))

    def test_killed_agent_is_restarted_by_tick_and_alive_resets_the_count(self):
        self.assert_started(self.b, self.b.start())
        _kill(self.b)
        out = _tick(self.b)
        self.assertRegex(out, r"(?m)^RELAY restarted the relay agent \(side S\d+ pid=\d+\)$", out)
        self.assertTrue(ra.wait_for(lambda: self.b.status() == "ok", 30), self.b.log())
        self.assertTrue(self.alive(self.b))
        self.assertTrue(os.path.exists(self.restarts(self.b)))
        out = _tick(self.b)  # alive: quiet, and the failure count starts over
        self.assertEqual(_relay_lines(out), [], out)
        self.assertFalse(os.path.exists(self.restarts(self.b)))
        # the restarted agent still carries messages
        self.a.configure([(self.b, ["ROUTE"])])
        self.assert_started(self.a, self.a.start())
        self.assertIn("relayed worker-1@b", self.a.send("ROUTE", "worker-1@b", "after restart").stdout)
        self.assertTrue(ra.wait_for(lambda: self.delivered(self.b, "worker-1", "after restart"), 40), self.b.log())

    def test_start_after_the_tick_started_it_first_is_success(self):
        """#1030: the schedule's tick brings the agent back just before a setup script runs start."""
        self.assert_started(self.b, self.b.start())
        _kill(self.b)
        self.assertIn("RELAY restarted", _tick(self.b))
        side = self.b.fleet("relay", "ls").stdout.split()[0]
        p = self.b.start()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("already running (b %s pid=" % side, p.stdout)
        self.assertEqual(self.b.fleet("relay", "ls").stdout.split()[0], side)

    def test_stop_holds_it_down_until_the_next_start(self):
        self.assert_started(self.b, self.b.start())
        self.assertIn("OK stopped", self.b.stop().stdout)
        out = _tick(self.b)
        self.assertEqual(_relay_lines(out), [], out)
        self.assertFalse(self.alive(self.b))
        self.assertTrue(os.path.exists(os.path.join(self.b.agent_dir(), "hold")))
        self.assert_started(self.b, self.b.start())
        self.assertFalse(os.path.exists(os.path.join(self.b.agent_dir(), "hold")))
        _kill(self.b)
        self.assertIn("RELAY restarted", _tick(self.b))

    def test_auth_refused_is_never_restarted(self):
        self.assert_started(self.b, self.b.start())
        self.b.fleet("relay", "revoke", "b", "--admin-token-file", self.relay.admin_file)
        self.assertTrue(ra.wait_for(lambda: self.b.status() == "auth refused", 30), self.b.log())
        self.assertTrue(ra.wait_for(lambda: not self.alive(self.b), 20))
        out = _tick(self.b)
        self.assertNotIn("RELAY restarted", out)
        self.assertIn("WARN relay agent stopped: the relay refused its token (auth refused)", out)
        self.assertIn("fleet relay start", out)
        self.assertFalse(self.alive(self.b))

    def test_backs_off_then_gives_up(self):
        self.assert_started(self.b, self.b.start())
        _kill(self.b)
        now = time.time()
        with open(self.restarts(self.b), "w") as f:  # one restart already failed, 10s ago: wait 1m
            json.dump({"n": 1, "at": now - 10}, f)
        out = _tick(self.b)
        self.assertEqual(_relay_lines(out), [], out)
        self.assertFalse(self.alive(self.b))
        with open(self.restarts(self.b), "w") as f:  # the minute has passed
            json.dump({"n": 1, "at": now - 61}, f)
        self.assertIn("RELAY restarted", _tick(self.b))
        with open(self.restarts(self.b)) as f:
            self.assertEqual(json.load(f)["n"], 2)
        self.assertTrue(ra.wait_for(lambda: self.b.status() == "ok", 30), self.b.log())
        _kill(self.b)
        with open(self.restarts(self.b), "w") as f:
            json.dump({"n": 6, "at": now - 7200}, f)
        out = _tick(self.b)
        self.assertIn("WARN relay agent down: gave up after 6 restarts in a row", out)
        self.assertFalse(self.alive(self.b))
        self.assert_started(self.b, self.b.start())  # a start by hand clears the give-up
        self.assertFalse(os.path.exists(self.restarts(self.b)))

    def test_no_hooks_skips_it(self):
        self.assert_started(self.b, self.b.start())
        _kill(self.b)
        p = self.b.fleet("tick", "--no-hooks", check=False)
        self.assertNotIn("RELAY", p.stdout + p.stderr)
        self.assertFalse(self.alive(self.b))


@unittest.skipUnless(tc.OPENSSL, "needs the openssl CLI to make test certificates")
class TestRelayTickRestartTrustCA(TickRestartBase):
    """The reboot case behind a TLS-intercepting proxy: the agent comes back through the kit, no PATH or SSL_CERT_FILE
    workaround, because the restart reads relay.trust_ca_file from relay.json."""

    def setUp(self):
        super().setUp()
        d = os.path.join(self.root, "certs")
        os.makedirs(d)
        tc.make_ca(d, "proxyca", tc.BAD_CA_EXT)
        cert, key = tc.make_leaf(d, "proxyca", "leaf")
        self.proxy = ra._DropProxy(self.relay.url, drop_nth=0)
        sc = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sc.load_cert_chain(cert, key)
        self.proxy.srv.socket = sc.wrap_socket(self.proxy.srv.socket, server_side=True)
        self.proxy.srv.handle_error = lambda *a: None  # a long poll cut by the kill: no traceback in the run log
        url = "https://localhost:%d" % self.proxy.srv.server_address[1]
        with open(os.path.join(self.b.state, "relay.json")) as f:
            cfg = json.load(f)
        cfg["relay"].update(endpoint=url, trust_ca_file=os.path.join(d, "proxyca.pem"))
        with open(os.path.join(self.b.state, "relay.json"), "w") as f:
            json.dump(cfg, f)
        for k in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
            self.b.env.pop(k, None)

    def tearDown(self):
        super().tearDown()
        self.proxy.stop()

    def test_restarted_agent_reaches_ok_through_the_trusted_ca(self):
        self.assert_started(self.b, self.b.start())
        _kill(self.b)
        out = _tick(self.b)
        self.assertIn("RELAY restarted", out)
        self.assertTrue(ra.wait_for(lambda: self.b.status() == "ok", 30), self.b.log())

    def test_without_trust_ca_file_the_restart_never_reaches_ok(self):
        """Control: the same proxy with no trust_ca_file; the agent starts but never gets a TLS connection."""
        p = os.path.join(self.b.state, "relay.json")
        with open(p) as f:
            cfg = json.load(f)
        del cfg["relay"]["trust_ca_file"]
        with open(p, "w") as f:
            json.dump(cfg, f)
        self.assertEqual(self.b.start().returncode, 0)
        self.assertTrue(ra.wait_for(lambda: self.b.status().startswith("stalled"), 40),
                        "%r\n%s" % (self.b.status(), self.b.log()))
        self.assertNotEqual(self.b.status(), "ok")


if __name__ == "__main__":
    unittest.main()
