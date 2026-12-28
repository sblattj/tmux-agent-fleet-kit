"""Who may give another fleet more reach: ROUTE and the human. Every other role is refused on each command that does it,
and nothing is written. Narrowing, setting up, reruns that change nothing, the running agent and tick are not refused.

Made-up fleets over the in-process fake relay, as in test_relay_safety.py; nothing listens at the endpoint.

Run: env -u FLEET_ROLE python3 -m unittest test/test_relay_reach_roles.py
"""
import base64
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from no_host_tick import no_host_tick  # noqa: E402
from test_relay_agent import RelayAgentBase  # noqa: E402
from test_relay_rename import RenameBase  # noqa: E402
from test_relay_safety import LABEL, SafetyBase  # noqa: E402

ENDPOINT = "http://127.0.0.1:1"
OTHERS = ("worker", "decide")  # an ordinary lane and a desk that is not ROUTE
MAY = ("", "route")  # the human's own shell and ROUTE
PUB = base64.b64encode(bytes(range(1, 33))).decode()
PUB2 = base64.b64encode(bytes(range(2, 34))).decode()


class ReachBase(SafetyBase):
    def set_doc(self, peer=None, self_type=None, **peers):
        """This fleet's first relay.json: peer bravo as given, plus any further peers."""
        entry = dict({"pub": PUB, "allow": ["cx"]}, **(peer or {}))
        entry = {k: v for k, v in entry.items() if v is not None}
        doc = {"self": {"name": "alpha", "key_file": self.a.key_file},
               "relay": {"kind": "http", "endpoint": ENDPOINT, "token_file": self.a.token_file},
               "peers": dict({"bravo": entry}, **peers)}
        if self_type:
            doc["self"]["type"] = self_type
        with open(os.path.join(self.a.state, "relay.json"), "w") as f:
            json.dump(doc, f)

    def settings(self):
        """Every file under this fleet's state, byte for byte, by path (lock files aside)."""
        out = {}
        for d, _dirs, names in os.walk(self.a.state):
            for n in names:
                if os.path.basename(d) != "lock" and not n.endswith(".lock"):
                    with open(os.path.join(d, n), "rb") as f:
                        out[os.path.relpath(os.path.join(d, n), self.a.state)] = f.read()
        return out

    def run_as(self, role, *args):
        return self.out(*args, **({"FLEET_ROLE": role} if role else {}))

    def join_args(self, *peers, label=None, name="alpha"):
        args = ["join"] + (["--relay", label] if label else []) + ["--name", name, "--endpoint",
                                                                   ENDPOINT if not label else "http://127.0.0.1:2",
                                                                   "--no-tools"]
        for p in peers:
            args += ["--peer", p]
        return args

    def assertRefused(self, role, args):
        before = self.settings()
        code, shown = self.run_as(role, *args)
        self.assertEqual(code, 1, shown)
        self.assertIn("ask ROUTE", shown)
        self.assertIn("role %s can't" % role, shown)
        self.assertEqual(len(shown.strip().splitlines()), 1, shown)
        self.assertEqual(self.settings(), before, "a refused command wrote something")

    def assertRuns(self, role, args):
        code, shown = self.run_as(role, *args)
        self.assertEqual(code, 0, shown)
        return shown

    def bravo(self):
        return self.config()["peers"]["bravo"]


# (name, what bravo and this fleet have before, the command)
def widening(t):
    mine = {"self_type": "personal"}
    return [
        ("one more lane allowed", {}, ["peer", "bravo", "--allow", "DECIDE"]),
        ("back to the default list", {}, ["peer", "bravo", "--allow-default"]),
        ("a name the default list never has", {"peer": {"allow": None}},
         t.join_args("bravo=%s:cx,LIVE-INTAKE" % PUB)),
        ("on to calendar, past the list", dict(mine, peer={"auto_forward": True}),
         ["peer", "bravo", "--auto-forward", "calendar"]),
        ("calendar-only peer marked company", dict(mine, peer={"type": "personal", "auto_forward_only": "calendar"}),
         ["peer", "bravo", "--type", "company"]),
        ("own type personal, calendar-only peer", {"self_type": "company", "peer": {"auto_forward_only": "calendar"}},
         ["type", "personal"]),
        ("files on", {"peer": {"files": False}}, ["peer", "bravo", "--files", "on"]),
        ("marked personal", {}, ["peer", "bravo", "--type", "personal"]),
        ("company marked personal", {"peer": {"type": "company"}}, ["peer", "bravo", "--type", "personal"]),
        ("auto-forward on", {}, ["peer", "bravo", "--auto-forward", "on"]),
        ("auto-forward calendar to on", {"peer": {"auto_forward_only": "calendar"}},
         ["peer", "bravo", "--auto-forward", "on"]),
        ("auto-forward off to calendar", {"peer": {"auto_forward": False}},
         ["peer", "bravo", "--auto-forward", "calendar"]),
        ("peer renamed", {}, ["peer", "bravo", "--renamed-to", "delta"]),
        ("narrow and widen", {"peer": {"files": False, "auto_forward": True}},
         ["peer", "bravo", "--auto-forward", "off", "--files", "on"]),
        ("own type to company", {"self_type": "personal"}, ["type", "company"]),
        ("join a new peer", {}, t.join_args("carol=%s:cx" % PUB2)),
        ("join a new peer with no lanes", {}, t.join_args("carol=%s" % PUB2)),
        ("join more lanes", {}, t.join_args("bravo=%s:cx,DECIDE" % PUB)),
        ("join other lanes", {}, t.join_args("bravo=%s:DECIDE" % PUB)),
        ("join a new key", {}, t.join_args("bravo=%s:cx" % PUB2)),
        ("join narrow one, add one", {}, t.join_args("bravo=%s:cx" % PUB, "carol=%s:cx" % PUB2)),
        ("join with a CA file and a new peer", {}, t.join_args("carol=%s:cx" % PUB2) + ["--trust-ca-file", t.ca()]),
    ]


class TestOnlyRouteAndTheHumanWiden(ReachBase):
    def ca(self):
        path = os.path.join(self.tmp, "ca.pem")
        if not os.path.exists(path):
            import ssl
            certs = ssl.create_default_context().get_ca_certs(binary_form=True)
            with open(path, "w") as f:
                f.write(ssl.DER_cert_to_PEM_cert(certs[0]))
        return path

    def test_every_other_role_is_refused_and_nothing_is_written(self):
        for role in OTHERS:
            for name, before, args in widening(self):
                with self.subTest(role=role, case=name):
                    self.set_doc(**before)
                    self.assertRefused(role, args)

    def test_route_and_the_human_run_each_one(self):
        for role in MAY:
            for name, before, args in widening(self):
                if "--trust-ca-file" in args:
                    continue  # the host's CA store is not ours to depend on for a success
                with self.subTest(role=role, case=name):
                    self.set_doc(**before)
                    was = self.settings()
                    self.assertRuns(role, args)
                    self.assertNotEqual(self.settings(), was)


class TestNarrowingAndSetupStayFree(ReachBase):
    def test_narrowing_and_no_change(self):
        cases = [
            ("files off", {}, ["peer", "bravo", "--files", "off"]),
            ("files on already", {}, ["peer", "bravo", "--files", "on"]),
            ("auto-forward off", {"peer": {"auto_forward": True}}, ["peer", "bravo", "--auto-forward", "off"]),
            ("auto-forward on to calendar", {"peer": {"auto_forward": True}},
             ["peer", "bravo", "--auto-forward", "calendar"]),
            ("on to calendar, INBOX listed already",
             {"self_type": "personal", "peer": {"auto_forward": True, "allow": ["cx", "INBOX"]}},
             ["peer", "bravo", "--auto-forward", "calendar"]),
            ("auto-forward on already", {"peer": {"auto_forward": True}},
             ["peer", "bravo", "--auto-forward", "on"]),
            ("marked company", {"peer": {"type": "personal"}}, ["peer", "bravo", "--type", "company"]),
            ("personal already", {"peer": {"type": "personal"}}, ["peer", "bravo", "--type", "personal"]),
            ("own type to personal", {"self_type": "company"}, ["type", "personal"]),
            ("own type company from unset", {}, ["type", "company"]),
            ("join fewer lanes", {"peer": {"allow": ["cx", "DECIDE"]}}, self.join_args("bravo=%s:cx" % PUB)),
            ("join a list over the default", {"peer": {"allow": None}}, self.join_args("bravo=%s:cx" % PUB)),
            ("join the same again", {}, self.join_args("bravo=%s:cx" % PUB)),
            ("join with no lane list", {}, self.join_args("bravo=%s" % PUB)),
            ("join with no peer", {}, self.join_args()),
            ("show a peer", {}, ["peer", "bravo"]),
            ("show own type", {}, ["type"]),
        ]
        for name, before, args in cases:
            with self.subTest(case=name):
                self.set_doc(**before)
                self.assertRuns("worker", args)

    def test_a_broken_allow_list_is_reported_not_a_crash(self):
        self.set_doc(peer={"allow": 5})
        code, shown = self.run_as("", *self.join_args("bravo=%s:cx" % PUB))
        self.assertNotIn("Traceback", shown)

    def test_the_human_sets_up_a_relay_from_nothing(self):
        os.unlink(os.path.join(self.a.state, "relay.json"))
        self.assertRuns("", self.join_args("bravo=%s:cx" % PUB))
        self.assertEqual(self.bravo(), {"pub": PUB, "allow": ["cx"]})

    def test_init_then_join_adds_the_first_peer(self):
        os.unlink(os.path.join(self.a.state, "relay.json"))
        self.assertRuns("", ["init", "--name", "alpha", "--endpoint", ENDPOINT])
        self.assertRuns("", self.join_args("bravo=%s:cx" % PUB))
        self.assertIn("bravo", self.config()["peers"])

    def test_setup_with_no_peer_is_free_and_setup_with_one_is_not(self):
        os.unlink(os.path.join(self.a.state, "relay.json"))
        self.assertRefused("worker", self.join_args("bravo=%s:cx" % PUB))
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "relay.json")))
        self.assertRuns("worker", self.join_args())

    def test_tick_is_not_refused(self):
        self.set_doc()
        with mock.patch.dict(os.environ):
            no_host_tick(os.environ, self.tmp)  # #383
            for role in OTHERS:
                code, shown = self.run_as(role, "tick")
                self.assertEqual(code, 0, shown)
                self.assertNotIn("ask ROUTE", shown)


class TestAFurtherRelay(ReachBase):
    def setUp(self):
        ReachBase.setUp(self)
        self.set_doc()
        self.assertRuns("", self.join_args("carol=%s:cx" % PUB2, label=LABEL, name="annex"))

    def test_added_relay_is_checked_the_same(self):
        join = lambda *p: self.join_args(*p, label=LABEL, name="annex")  # noqa: E731
        for role in OTHERS:
            for args in (["peer", "carol", "--files", "on"],  # found on its relay with no --relay
                         ["peer", "carol", "--relay", LABEL, "--auto-forward", "on"],
                         join("carol=%s:cx,DECIDE" % PUB2), join("dave=%s:cx" % PUB),
                         join("bravo=%s:cx" % PUB)):  # a peer of the first relay is new on this one
                with self.subTest(role=role, args=args):
                    self.assertRefused(role, args)
        self.assertRuns("worker", ["peer", "carol", "--files", "off"])
        self.assertRuns("route", ["peer", "carol", "--files", "on"])


class TestAnUpdateIsNotRefused(RelayAgentBase):
    AGENT_WAIT = 1

    def test_the_agent_starts_again_as_after_an_update(self):
        # an update ends in `fleet desks restart`, which starts the relay agent again with `relay start`
        path = os.path.join(self.a.state, "relay.json")
        with open(path, "rb") as f:
            before = f.read()
        for role in OTHERS:
            with self.subTest(role=role):
                self.a.env["FLEET_ROLE"] = role
                self.assert_started(self.a, self.a.start())
                self.assertEqual(self.a.stop().returncode, 0)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)


class TestTheAgentIsNotRefused(RenameBase):
    def test_a_peers_rename_notice_applies_under_any_role(self):
        os.environ["FLEET_ROLE"] = "worker"  # the agent inherits the role of whoever started it
        rc, out = self.cli(self.a, ["rename", "alpha", "delta", "--apply"])
        self.assertEqual(rc, 0, out)
        self.settle()
        self.assertIn("delta", self.doc(self.b)["peers"])


if __name__ == "__main__":
    unittest.main()
