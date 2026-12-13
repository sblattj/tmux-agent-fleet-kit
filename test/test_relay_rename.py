"""fleet relay rename OLD NEW (#722), the client side: three example fleets over the fake relay, one renames itself.

Covers: the dry run changes nothing (a hash of the whole FLEET_STATE tree), --apply renames at the relay, switches
self.name and queues one sealed notice per peer; each peer's agent re-keys its entry keeping allow, files and
account_claims (and its account-claim exclusions); messages flow both ways during the grace (to OLD, and mail sealed
as NEW that reaches a peer before the notice) and after it; a forged notice is refused; a rerun is safe; the manual
fallback (fleet relay peer OLD --renamed-to NEW); fleet relay status shows the pending rename.
"""
import contextlib
import hashlib
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "lib"))
sys.path.insert(0, HERE)

import fleet_accounts  # noqa: E402
import fleet_relay as relay  # noqa: E402
import fleet_relay_agent as agent  # noqa: E402
from relay_fake import FakeClient  # noqa: E402
from test_relay import TOKEN_A, TOKEN_B, Fleet, RelayBase  # noqa: E402

KEY_C = bytes(range(201, 233))
TOKEN_C = "tok-charlie-SENTINEL-4d2a77"


def tree_hash(root):
    """Every path, mode and byte under root: equal before and after means nothing was written."""
    h = hashlib.sha256()
    for d, dirs, files in sorted(os.walk(root)):
        dirs.sort()
        for n in sorted(files) + ["/" + x for x in dirs]:
            p = os.path.join(d, n.lstrip("/"))
            st = os.lstat(p)
            h.update(("%s %o %d\n" % (os.path.relpath(p, root), st.st_mode, st.st_mtime_ns)).encode())
            if not n.startswith("/"):
                with open(p, "rb") as f:
                    h.update(f.read())
    return h.hexdigest()


class RenameBase(RelayBase):
    """alpha, bravo, charlie all peered; bravo keeps files off and account claims off for alpha."""

    def setUp(self):
        super().setUp()
        self.c = Fleet(self.tmp, "charlie", KEY_C, TOKEN_C)
        self.a.configure({"bravo": {"pub": self.b.pub(), "allow": ["cx", "DECIDE"]},
                          "charlie": {"pub": self.c.pub()}})
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx", "DECIDE"], "files": False,
                                    "account_claims": False},
                          "charlie": {"pub": self.c.pub(), "allow": ["cx"]}})
        self.c.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"]},
                          "bravo": {"pub": self.b.pub(), "allow": ["cx"]}})
        self.relay.admit("charlie", TOKEN_C)

    def cli(self, fleet, argv):
        """Run fleet relay <argv> as `fleet` in this process, the rename call going to the fake relay."""
        out, err = io.StringIO(), io.StringIO()
        with self.at(fleet), patch.object(agent, "_rename_client",
                                          lambda cfg: FakeClient(self.relay, relay.relay_token(cfg))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = agent.main(argv)
        for text in (out.getvalue(), err.getvalue()):
            self.assertNotIn(TOKEN_A, text)
        return (rc if rc == 0 else "ERR %s %s" % (rc, err.getvalue())), out.getvalue()

    def doc(self, fleet):
        with open(os.path.join(fleet.state, "relay.json")) as f:
            return json.load(f)

    def journal(self, fleet):
        with self.at(fleet):
            return relay.read_rename_journal()

    def rename_a(self, *extra):
        rc, out = self.cli(self.a, ["rename", "alpha", "delta", "--apply"] + list(extra))
        self.assertEqual(rc, 0, out)
        return out

    def settle(self, rounds=3):
        for _ in range(rounds):
            for f in (self.a, self.b, self.c):
                self.pump(f)


class TestRenameDryRun(RenameBase):
    def test_dry_run_prints_every_change_and_writes_nothing(self):
        before = [tree_hash(f.state) for f in (self.a, self.b, self.c)]
        rc, out = self.cli(self.a, ["rename", "alpha", "delta"])
        self.assertEqual(rc, 0, out)
        self.assertIn("DRY RUN fleet relay rename alpha delta", out)
        self.assertIn('POST /v1/rename {"new": "delta"}', out)
        self.assertIn("self.name alpha -> delta", out)
        self.assertIn("notice to peer bravo", out)
        self.assertIn("notice to peer charlie", out)
        self.assertEqual([tree_hash(f.state) for f in (self.a, self.b, self.c)], before)
        self.assertEqual(self.relay.renames, [])

    def test_refuses_a_wrong_old_name_and_a_peer_name(self):
        self.assertIn("not zulu", self.cli(self.a, ["rename", "zulu", "delta"])[0])
        self.assertIn("peer fleet", self.cli(self.a, ["rename", "alpha", "bravo"])[0])
        self.assertIn("same name", self.cli(self.a, ["rename", "alpha", "alpha"])[0])


class TestRenameEndToEnd(RenameBase):
    def test_rename_rekeys_every_peer_and_mail_flows_both_ways(self):
        # mail queued for alpha before the rename reaches delta through the relay alias
        self.send(self.b, "DECIDE", "cx@alpha", "before the rename")
        self.pump(self.b)
        out = self.rename_a()
        self.assertIn("OK relay renamed alpha -> delta", out)
        self.assertEqual(self.relay.renames, [("alpha", "delta")])
        me = self.doc(self.a)["self"]
        self.assertEqual(me["name"], "delta")
        self.assertEqual([p["name"] for p in me["previous_names"]], ["alpha"])
        j = self.journal(self.a)
        self.assertTrue(j["steps"].get("done"))
        self.assertEqual(sorted(j["notices"]), ["bravo", "charlie"])

        self.settle()
        self.assertIn("before the rename", self.texts(self.a, "cx"))
        for peer in (self.b, self.c):
            peers = self.doc(peer)["peers"]
            self.assertNotIn("alpha", peers)
            self.assertIn("delta", peers)
            self.assertEqual(self.doc(peer)["renamed_peers"]["alpha"]["new"], "delta")
        bd = self.doc(self.b)["peers"]["delta"]
        self.assertEqual((bd["allow"], bd["files"], bd["account_claims"]), (["cx", "DECIDE"], False, False))
        j = self.journal(self.a)
        self.assertEqual({p: j["acked"][p]["status"] for p in j["acked"]},
                         {"bravo": "delivered", "charlie": "delivered"})
        self.assertTrue(any("RELAY-RENAME" in m["text"] for m in self.b.inbox("ROUTE")))

        # both ways after the re-key: a peer writing the old name is resolved to the new one
        self.send(self.b, "DECIDE", "cx@alpha", "old name after re-key")
        self.send(self.c, "DECIDE", "cx@delta", "new name")
        self.send(self.a, "DECIDE", "cx@bravo", "from delta")
        self.settle()
        self.assertIn("old name after re-key", self.texts(self.a, "cx"))
        self.assertIn("new name", self.texts(self.a, "cx"))
        self.assertIn("from delta", self.texts(self.b, "cx"))
        self.assertTrue(any(m.get("from") == "DECIDE@delta" for m in self.b.inbox("cx")), self.b.inbox("cx"))

        # after the grace the relay drops alpha; the re-keyed peers never use it
        self.relay.clock = j["grace_until"] + 1
        self.send(self.b, "DECIDE", "cx@delta", "after grace")
        self.send(self.a, "DECIDE", "cx@charlie", "after grace from delta")
        self.settle()
        self.assertIn("after grace", self.texts(self.a, "cx"))
        self.assertIn("after grace from delta", self.texts(self.c, "cx"))
        with self.assertRaises(relay.RelayHTTPError) as e:
            self.relay.send(TOKEN_B, {"v": 1, "id": "f" * 32, "ts": 1, "from": "bravo", "to": "alpha", "ct": "AA"})
        self.assertEqual(e.exception.status, 404)

    def test_exclusions_follow_the_renamed_peer(self):
        with self.at(self.b):
            names, keys = fleet_accounts.exclusions(relay.load_config())
        self.assertIn("alpha", names)
        self.rename_a()
        self.settle()
        with self.at(self.b):
            cfg = relay.load_config()
            names, keys = fleet_accounts.exclusions(cfg)
            self.assertIn("delta", names)
            self.assertNotIn("delta", fleet_accounts._participants(cfg))

    def test_mail_sealed_as_new_before_the_notice_is_held_then_delivered(self):
        self.rename_a()
        self.send(self.a, "DECIDE", "cx@charlie", "raced the notice")
        self.pump(self.a)
        self.relay.reorder("charlie")  # the message now comes before the rename notice
        self.assertEqual(self.relay.queues["charlie"][0][1]["from"], "delta")
        self.settle()
        self.assertIn("raced the notice", self.texts(self.c, "cx"))
        self.assertIn("delta", self.doc(self.c)["peers"])

    def test_rerun_is_safe_and_changes_nothing(self):
        self.rename_a()
        self.settle()
        before = tree_hash(self.a.state)
        rc, out = self.cli(self.a, ["rename", "alpha", "delta", "--apply"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.relay.renames, [("alpha", "delta")])
        self.assertNotIn("queued the rename notice", out)
        self.assertEqual(self.doc(self.a)["self"]["name"], "delta")
        self.assertEqual(before, tree_hash(self.a.state))

    def test_a_failed_server_call_leaves_everything_local_and_a_rerun_finishes(self):
        self.relay.down = True
        rc, out = self.cli(self.a, ["rename", "alpha", "delta", "--apply"])
        self.assertIn("ERR", str(rc))
        self.assertEqual(self.doc(self.a)["self"]["name"], "alpha")
        rc, out = self.cli(self.a, ["status"])
        self.assertIn("rename alpha -> delta: PENDING", out)
        with self.at(self.a):
            self.assertRaises(agent.AgentError, agent._rename_guard)
        self.relay.down = False
        self.rename_a()
        self.settle()
        self.assertIn("delta", self.doc(self.b)["peers"])
        rc, out = self.cli(self.a, ["status"])
        self.assertIn("rename alpha -> delta: done; every peer re-keyed (2)", out)
        self.assertIn("previous name alpha", out)
        rc, out = self.cli(self.b, ["status"])
        self.assertIn("peer delta renamed itself", out)

    def test_crash_after_the_relay_renamed_with_no_grace_is_finished_by_a_rerun(self):
        self.relay.pubs["alpha"] = self.a.pub()
        with self.at(self.a):
            relay.write_rename_journal({"old": "alpha", "new": "delta", "steps": {}, "notices": {}, "acked": {},
                                        "agent_was_running": False})
        self.relay.rename(TOKEN_A, {"new": "delta", "grace_s": 0})  # the relay took it, then the run died
        with self.assertRaises(relay.RelayHTTPError) as e:
            self.relay.rename(TOKEN_A, {"new": "delta", "grace_s": 0})
        self.assertEqual(e.exception.status, 400)
        self.rename_a("--grace", "0")
        self.assertEqual(self.doc(self.a)["self"]["name"], "delta")
        self.settle()
        self.assertIn("delta", self.doc(self.b)["peers"])
        # a fleet holding the name with another key is not taken for this one
        self.relay.pubs["delta"] = "someone-else"
        with self.at(self.a):
            self.assertFalse(agent._renamed_already(FakeClient(self.relay, TOKEN_A), "delta", self.a.pub()))

    def test_old_relay_without_rename_is_named(self):
        self.relay.no_rename = True
        rc, _ = self.cli(self.a, ["rename", "alpha", "delta", "--apply"])
        self.assertIn("too old", str(rc))
        self.assertEqual(self.doc(self.a)["self"]["name"], "alpha")
        self.assert_undone()

    def test_name_taken_at_relay_is_named(self):
        self.relay.admit("delta", "tok-other")
        rc, _ = self.cli(self.a, ["rename", "alpha", "delta", "--apply"])
        self.assertIn("taken", str(rc))
        self.assert_undone()
        rc, out = self.cli(self.a, ["rename", "alpha", "echo", "--apply"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.doc(self.a)["self"]["name"], "echo")

    def assert_undone(self):
        """A refused rename leaves no journal, so start and tick are not blocked and another name can be tried."""
        self.assertIsNone(self.journal(self.a))
        with self.at(self.a):
            agent._rename_guard()
        self.assertNotIn("PENDING", self.cli(self.a, ["status"])[1])


class TestRenameRefusals(RenameBase):
    def test_a_forged_notice_is_refused(self):
        # charlie (a real peer of bravo) claims alpha renamed itself to its own new name: bravo must not re-key
        with self.at(self.c):
            cfg = relay.load_config()
            relay.queue_rename_notice(cfg, "bravo", "alpha", "evil", None, self.c.pub())
        self.settle()
        peers = self.doc(self.b)["peers"]
        self.assertIn("alpha", peers)
        self.assertNotIn("evil", peers)
        self.assertIn("charlie", peers)

    def test_a_notice_from_an_unknown_key_is_dropped(self):
        stranger = Fleet(self.tmp, "delta", bytes(range(50, 82)), "tok-delta-SENTINEL-0a0a")
        stranger.configure({"bravo": {"pub": self.b.pub()}})
        self.relay.admit("delta", "tok-delta-SENTINEL-0a0a")
        with self.at(stranger):
            cfg = relay.load_config()
            relay.queue_rename_notice(cfg, "bravo", "alpha", "delta", None, stranger.pub())
        self.pump(stranger)
        self.pump(self.b)
        self.assertIn("alpha", self.doc(self.b)["peers"])
        self.assertNotIn("delta", self.doc(self.b)["peers"])

    def test_manual_fallback_rekeys_by_hand(self):
        rc, out = self.cli(self.b, ["peer", "alpha", "--renamed-to", "delta"])
        self.assertEqual(rc, 0, out)
        bd = self.doc(self.b)["peers"]["delta"]
        self.assertEqual((bd["allow"], bd["files"], bd["account_claims"]), (["cx", "DECIDE"], False, False))
        self.assertEqual(self.doc(self.b)["renamed_peers"]["alpha"]["new"], "delta")


if __name__ == "__main__":
    unittest.main()
