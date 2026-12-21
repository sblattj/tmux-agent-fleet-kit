"""Relay door (issue #340): ROUTE is the default door of a peer fleet, NAME@FLEET still reaches the named lane, and a
peer with no `allow` key may reach every desk plus every roster lane (checked when the message arrives), while an
explicit `allow` list still narrows it. Two FLEET_STATE dirs as two fleets over the in-process fake relay.
"""
import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, HERE)

import fleet_mesh as mesh  # noqa: E402
import fleet_relay as relay  # noqa: E402
from relay_fake import FakeClient  # noqa: E402
from test_relay import RelayBase  # noqa: E402


class DoorBase(RelayBase):
    """Fleet bravo has no `allow` key for alpha (the default), and a live worker lane `builder` on its roster."""

    def setUp(self):
        RelayBase.setUp(self)
        self.a.configure({"bravo": {"pub": self.b.pub()}})
        self.b.configure({"alpha": {"pub": self.a.pub()}})
        self.b.roster["builder"] = {"name": "builder", "cli": "codex", "mode": "prompt", "pane": "%4",
                                    "session_id": "thr-4", "port": None, "status": "live"}
        self.b.write_roster()

    def status_of(self, rb):
        return [r["status"] for r in rb["received"]]


class TestDefaultDoor(DoorBase):
    def test_bare_peer_lands_in_route_on_the_peer(self):
        with self.at(self.a):
            res = relay.send_to_peer("alice", "bravo", "hello door")
        self.assertTrue(res.startswith("relayed ROUTE@bravo (id "), res)
        rb, _ = self.round_trip()
        self.assertEqual(self.texts(self.b, "ROUTE"), ["hello door"])
        self.assertEqual(self.b.inbox("ROUTE")[0]["from"], "alice@alpha")
        self.assertRegex(self.acks(self.a, "alice")[0], r" (queued|delivered) ROUTE@bravo: ")

    def test_cli_relay_send_bare_peer_through_bin_fleet(self):
        env = dict(os.environ, **self.a.env())
        env.pop("FLEET_NAME", None)
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "relay", "send", "bravo", "via the cli",
                            "--from", "alice"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("relayed ROUTE@bravo", p.stdout)
        self.round_trip()
        self.assertEqual(self.texts(self.b, "ROUTE"), ["via the cli"])

    def test_cli_relay_send_from_a_plain_shell_is_not_route(self):
        env = dict(os.environ, **self.a.env())
        for key in ("FLEET_NAME", "FLEET_ROLE"):
            env.pop(key, None)
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "relay", "send", "bravo", "from a shell"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.round_trip()
        self.assertEqual(self.b.inbox("ROUTE")[0]["from"], "plain-shell@alpha")
        self.assertEqual(len(self.acks(self.a, "plain-shell")), 1)

    def test_cli_relay_send_named_lane(self):
        env = dict(os.environ, **self.a.env())
        env["FLEET_NAME"] = "alice"
        p = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_relay.py"), "send", "builder@bravo",
                            "named"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("relayed builder@bravo", p.stdout)
        self.round_trip()
        self.assertEqual(self.texts(self.b, "builder"), ["named"])
        self.assertEqual(self.texts(self.b, "ROUTE"), [], "control: a named lane never falls back to the door")

    def test_cli_relay_send_refuses_unknown_peer(self):
        env = dict(os.environ, **self.a.env())
        p = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_relay.py"), "send", "charlie", "x",
                            "--from", "alice"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("unknown fleet 'charlie'", p.stderr)

    def test_bare_name_through_peer_send_stays_local(self):
        res = self.send(self.a, "alice", "bravo", "a local lane called bravo")
        self.assertTrue(res.startswith("delivered alice -> bravo") or res.startswith("queued"), res)
        self.assertEqual(self.texts(self.a, "bravo"), ["a local lane called bravo"])
        self.round_trip()
        self.assertEqual(self.b.inbox("ROUTE"), [], "control: a bare NAME through peer_send never leaves the fleet")


class TestNamedDelivery(DoorBase):
    def test_named_roster_lane_lands_with_no_allow_key(self):
        """The issue's failure case: refused before #340."""
        self.send(self.a, "alice", "builder@bravo", "hi builder")
        rb, _ = self.round_trip()
        self.assertEqual(self.status_of(rb), ["delivered"])
        self.assertEqual(self.texts(self.b, "builder"), ["hi builder"])
        self.assertEqual(self.b.inbox("builder")[0]["from"], "alice@alpha")
        self.assertEqual(self.texts(self.b, "ROUTE"), [])

    def test_named_desk_still_lands(self):
        self.send(self.a, "alice", "DECIDE@bravo", "a call")
        self.round_trip()
        self.assertEqual(self.texts(self.b, "DECIDE"), ["a call"])


class TestDefaultAllow(DoorBase):
    def test_auth_and_outbox_reachable(self):
        self.send(self.a, "alice", "AUTH@bravo", "sign-in note")
        self.send(self.a, "alice", "OUTBOX@bravo", "draft note")
        rb, _ = self.round_trip()
        self.assertEqual(self.status_of(rb), ["queued", "queued"])
        self.assertEqual(self.texts(self.b, "AUTH"), ["sign-in note"])
        self.assertEqual(self.texts(self.b, "OUTBOX"), ["draft note"])

    def test_name_neither_desk_nor_roster_lane_refused(self):
        self.send(self.a, "alice", "ghost@bravo", "anyone?")
        rb, _ = self.round_trip()
        self.assertEqual(self.status_of(rb), ["refused"])
        self.assertEqual(self.b.inbox("ghost"), [])
        self.assertRegex(self.acks(self.a, "alice")[0], r" refused ghost@bravo: ghost is not on fleet bravo's allowlist")

    def test_lane_launched_after_the_agent_loaded_its_config(self):
        """The relay agent reads relay.json once at start: a lane on the roster later must still count."""
        with self.at(self.b):
            cfg_b = relay.load_config()
        self.b.roster["latecomer"] = {"name": "latecomer", "cli": "codex", "mode": "prompt", "pane": "%5",
                                      "session_id": "thr-5", "port": None, "status": "live"}
        self.b.write_roster()
        self.send(self.a, "alice", "latecomer@bravo", "joined late")
        self.pump(self.a)
        with self.at(self.b):
            rb = relay.pump_once(cfg_b, FakeClient(self.relay, relay.relay_token(cfg_b)))
        self.assertEqual(self.status_of(rb), ["delivered"])
        self.assertEqual(self.texts(self.b, "latecomer"), ["joined late"])

    def test_roster_read_error_falls_back_to_desks_only(self):
        with self.at(self.b):
            real = mesh.load_roster

            def boom():
                raise OSError("roster unreadable")
            mesh.load_roster = boom
            try:
                cfg = relay.load_config()
                allow = cfg["peers"]["alpha"]["allow"]
                self.assertFalse(relay.allowed(cfg, "alpha", "builder"))
                self.assertNotIn("builder", allow)
                self.assertIn("AUTH", allow)
                self.assertTrue(relay.allowed(cfg, "alpha", "OUTBOX"))
            finally:
                mesh.load_roster = real

    def test_join_with_no_lanes_writes_no_allow_key(self):
        """relay.json keeps no `allow` key for a peer added without lanes, so the live default applies."""
        with open(os.path.join(self.b.state, "relay.json")) as f:
            self.assertNotIn("allow", json.load(f)["peers"]["alpha"])


class TestExplicitAllowNarrows(DoorBase):
    def setUp(self):
        DoorBase.setUp(self)
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"]}})

    def test_roster_lane_and_desks_outside_the_list_refused(self):
        self.send(self.a, "alice", "builder@bravo", "x")
        self.send(self.a, "alice", "AUTH@bravo", "y")
        self.send(self.a, "alice", "cx@bravo", "z")
        rb, _ = self.round_trip()
        self.assertEqual(self.status_of(rb), ["refused", "refused", "delivered"])
        self.assertEqual(self.b.inbox("builder"), [])
        self.assertEqual(self.b.inbox("AUTH"), [])
        self.assertEqual(self.texts(self.b, "cx"), ["z"])

    def test_default_door_refused_when_route_is_not_listed(self):
        with self.at(self.a):
            relay.send_to_peer("alice", "bravo", "door shut")
        rb, _ = self.round_trip()
        self.assertEqual(self.status_of(rb), ["refused"])
        self.assertEqual(self.b.inbox("ROUTE"), [])
        self.assertRegex(self.acks(self.a, "alice")[0], r" refused ROUTE@bravo: ROUTE is not on fleet bravo's allowlist")


if __name__ == "__main__":
    unittest.main()
