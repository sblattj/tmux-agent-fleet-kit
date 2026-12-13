"""fleet relay rename OLD NEW --apply (#722) end to end: running relay agents over lib/fleet_relay_server.py.

Three example fleets (rn-a, rn-b, rn-c) with running agents; rn-a renames itself rn-d with the real CLI. The agent of
rn-a is stopped, the relay renames it, relay.json switches, the notices go out and the agent comes back as rn-d. rn-b
re-keys while its agent runs; rn-c is offline during the rename and re-keys on its next connect. Mail flows both ways
during the grace, including mail sent to the old name. Skipped when the server has no /v1/rename yet.
"""
import json
import os
import sys
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from test_relay_agent import SERVER, Fleet, RelayAgentBase, wait_for  # noqa: E402

with open(SERVER) as _f:
    HAS_RENAME = "/v1/rename" in _f.read()


@unittest.skipUnless(HAS_RENAME, "lib/fleet_relay_server.py has no /v1/rename")
class TestRenameWithRunningAgents(RelayAgentBase):
    AGENT_WAIT = 1

    def setUp(self):
        super().setUp()
        self.a.stop(), self.b.stop()
        self.a = Fleet(self.root, "rn-a", self.relay, {"ROUTE": "live", "cx": "live"}, wait=1)
        self.b = Fleet(self.root, "rn-b", self.relay, {"ROUTE": "live", "cx": "live"}, wait=1)
        self.c = Fleet(self.root, "rn-c", self.relay, {"ROUTE": "live", "cx": "live"}, wait=1)
        self.additional_peers = [self.c]
        self.a.configure([(self.b, ["ROUTE", "cx"]), (self.c, ["ROUTE", "cx"])])
        self.b.configure([(self.a, ["ROUTE", "cx"]), (self.c, ["ROUTE"])])
        self.c.configure([(self.a, ["ROUTE", "cx"]), (self.b, ["ROUTE"])])
        doc = self.doc(self.b)
        doc["peers"]["rn-a"].update(files=False, account_claims=False)
        self.write(self.b, doc)
        for f in (self.a, self.b, self.c):
            self.relay.admit(f)

    def doc(self, f):
        with open(os.path.join(f.state, "relay.json")) as fh:
            return json.load(fh)

    def write(self, f, doc):
        with open(os.path.join(f.state, "relay.json"), "w") as fh:
            json.dump(doc, fh, indent=1)

    def got(self, f, lane, text):
        return wait_for(lambda: self.delivered(f, lane, text), 40)

    def test_rename_with_running_agents_and_an_offline_peer(self):
        for f in (self.a, self.b):
            self.assert_started(f, f.start())
        self.assertEqual(self.a.send("ROUTE", "cx@rn-b", "before").returncode, 0)
        self.assertTrue(self.got(self.b, "cx", "before"), self.b.log())

        dry = self.a.fleet("relay", "rename", "rn-a", "rn-d")
        self.assertIn("DRY RUN", dry.stdout)
        self.assertEqual(self.doc(self.a)["self"]["name"], "rn-a")

        p = self.a.fleet("relay", "rename", "rn-a", "rn-d", "--apply")
        self.assertIn("OK relay renamed rn-a -> rn-d", p.stdout)
        self.assertIn("OK relay agent rn-d", p.stdout, p.stdout + p.stderr)
        self.assertNotIn(self.a.token, p.stdout + p.stderr)
        self.assertEqual(self.doc(self.a)["self"]["name"], "rn-d")
        self.assertTrue(wait_for(lambda: self.a.status() == "ok", 30), self.a.log())
        self.assertIn("rn-d", sorted(self.relay.roster()))

        # rn-b re-keys while running, keeping files and account_claims off
        self.assertTrue(wait_for(lambda: "rn-d" in self.doc(self.b)["peers"], 40), self.b.log())
        bd = self.doc(self.b)["peers"]["rn-d"]
        self.assertEqual((bd["allow"], bd.get("files"), bd.get("account_claims")), (["ROUTE", "cx"], False, False))
        # rn-b reaches rn-d by both names; rn-d reaches rn-b
        self.assertEqual(self.b.send("ROUTE", "cx@rn-a", "to old name").returncode, 0)
        self.assertEqual(self.b.send("ROUTE", "cx@rn-d", "to new name").returncode, 0)
        self.assertEqual(self.a.send("ROUTE", "cx@rn-b", "from rn-d").returncode, 0)
        self.assertTrue(self.got(self.a, "cx", "to old name"), self.a.log())
        self.assertTrue(self.got(self.a, "cx", "to new name"), self.a.log())
        self.assertTrue(self.got(self.b, "cx", "from rn-d"), self.b.log())

        # rn-c was offline: mail sent to it as rn-d waits at the relay, its agent re-keys on its next connect
        self.assertEqual(self.a.send("ROUTE", "cx@rn-c", "raced the notice").returncode, 0)
        self.assertTrue(wait_for(lambda: self.a.pushed(), 30), self.a.log())
        self.assert_started(self.c, self.c.start())
        self.assertTrue(wait_for(lambda: "rn-d" in self.doc(self.c)["peers"], 40), self.c.log())
        self.assertTrue(self.got(self.c, "cx", "raced the notice"), self.c.log())
        self.assertEqual(self.c.send("ROUTE", "cx@rn-d", "from rn-c").returncode, 0)
        self.assertTrue(self.got(self.a, "cx", "from rn-c"), self.a.log())

        st = self.a.fleet("relay", "status").stdout
        self.assertTrue(wait_for(lambda: "every peer re-keyed (2)" in self.a.fleet("relay", "status").stdout, 40),
                        st)
        self.assertIn("previous name rn-a", st)
        self.assertIn("peer rn-d renamed itself", self.b.fleet("relay", "status").stdout)

    def post(self, f, path, body):
        req = urllib.request.Request(self.relay.url + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + f.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}

    def test_rerun_after_a_no_grace_rename_finishes_through_the_roster(self):
        # the relay took the rename (no alias), then the run died before relay.json changed
        p = self.a.fleet("relay", "rename", "rn-a", "rn-d", "--grace", "0")
        self.assertIn("DRY RUN", p.stdout)
        status, out = self.post(self.a, "/v1/rename", {"new": "rn-d", "grace_s": 0})
        self.assertEqual((status, out.get("old"), out.get("new")), (200, "rn-a", "rn-d"))
        self.assertEqual(self.post(self.a, "/v1/rename", {"new": "rn-d", "grace_s": 0})[0], 400)
        p = self.a.fleet("relay", "rename", "rn-a", "rn-d", "--apply", "--grace", "0")
        self.assertIn("OK relay.json self.name rn-a -> rn-d", p.stdout)
        self.assertEqual(self.doc(self.a)["self"]["name"], "rn-d")
        # with no grace the old name is gone at once: a peer that never re-keyed is refused
        self.assertEqual(self.b.send("ROUTE", "cx@rn-a", "to a dead name").returncode, 0)
        self.assert_started(self.b, self.b.start())
        self.assertTrue(wait_for(lambda: any("refused" in m.get("text", "") for m in self.b.acks("ROUTE"))
                                 or "rn-d" in self.doc(self.b)["peers"], 40), self.b.log())
        # the notice still re-keys rn-b once rn-d's agent runs. The refused message used up rn-b's seq 1, so rn-d
        # holds seq 2 for the gap bound, as for any message refused before sending; shrink the bound here
        self.a.env["FLEET_RELAY_GAP_S"] = "2"
        self.assert_started(self.a, self.a.start())
        self.assertTrue(wait_for(lambda: "rn-d" in self.doc(self.b)["peers"], 40), self.b.log())
        self.assertEqual(self.b.send("ROUTE", "cx@rn-d", "after re-key").returncode, 0)
        self.assertTrue(self.got(self.a, "cx", "after re-key"), self.a.log())

    def test_a_refused_rename_restarts_the_agent_under_the_old_name(self):
        self.assert_started(self.a, self.a.start())
        p = self.a.fleet("relay", "rename", "rn-a", "rn-b", "--apply", check=False)
        self.assertIn("peer fleet", p.stderr)  # refused locally before anything stops
        p = self.a.fleet("relay", "rename", "rn-a", "rn-z", "--apply", check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.relay.admit(Fleet(self.root, "rn-y", self.relay, {"ROUTE": "live"}))
        p = self.a.fleet("relay", "rename", "rn-z", "rn-y", "--apply", check=False)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("taken", p.stderr)
        self.assertEqual(self.doc(self.a)["self"]["name"], "rn-z")
        self.assertTrue(wait_for(lambda: self.a.status() == "ok", 30), self.a.log())
        self.assertNotIn("PENDING", self.a.fleet("relay", "status").stdout)


if __name__ == "__main__":
    unittest.main()
