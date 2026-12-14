"""Holds on ROUTE 2h old do not flood DECIDE, and DECIDE's intake knows their lines (issue #781).

fleet tick's hold recheck (lib/fleet_hold_recheck.py, issue #713) used to send one `RECHECK R<n> <lane>: ...` line per
due hold to ROUTE and to DECIDE, so a box with many holds put dozens of lines in DECIDE's inbox at once, and
`fleet decisions intake` skipped every one as "not a line intake knows". Now ROUTE gets the per-hold lines in one
message, DECIDE gets at most one HOLDS-DUE digest per tick, holds whose wait is dead (retired lane, PR loop done,
hold's blocks all done) are not sent, and intake records both forms as holds for ROUTE.

No tmux: send() and intake() run in a child python with a decoy HOME, FLEET_STATE and config, and a tmux socket name
no server listens on. Run: python3 -m unittest test/test_hold_recheck_flood.py
"""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
H = 3600


def iso_ago(secs):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=secs)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.T = tempfile.mkdtemp(prefix="fleet-test-holdflood.")
        self.state = os.path.join(self.T, "state")
        for d in ("state", "home", "cfg", "goals", "xdg"):
            os.makedirs(os.path.join(self.T, d))
        self.roster = {}
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.join(self.T, "home"),
                    "FLEET_STATE": self.state, "FLEET_CONFIG_DIR": os.path.join(self.T, "cfg"),
                    "FLEET_ROLES_FILE": os.path.join(self.T, "roles.toml"),
                    "XDG_CONFIG_HOME": os.path.join(self.T, "xdg"),
                    "FLEET_TMUX_SOCKET": "fleet-test-holdflood-%d" % os.getpid(),
                    "FLEET_TMUX_SESSION": "holdfloodtest", "FLEET_CLAUDE_HOME": os.path.join(self.T, "claude"),
                    "CODEX_HOME": os.path.join(self.T, "codex"), "FLEET_BIN": "/usr/bin/true"}

    def tearDown(self):
        shutil.rmtree(self.T, ignore_errors=True)

    def lane(self, name, secs, reason="PUBLISH GO", status="parked", goal_extra=None, resource=None, blocks=("P2",)):
        hold = {"id": "R1", "question": reason, "status": "open", "on": "ROUTE", "blocks": list(blocks),
                "at": iso_ago(secs)}
        if resource:
            hold["resource"] = resource
        g = {"goal": "g " + name, "phases": [{"id": "P1"}, {"id": "P2"}], "gates": {"G1": "x"},
             "done": [{"phase": "P1"}], "openCalls": [hold]}
        g.update(goal_extra or {})
        path = os.path.join(self.T, "goals", name + ".json")
        with open(path, "w") as fh:
            json.dump(g, fh)
        self.roster[name] = {"name": name, "cli": "claude", "role": "worker", "mode": "goal", "status": status,
                             "goalFile": path, "pane": "%999", "dir": self.T}
        self.save_roster()
        return path

    def save_roster(self):
        with open(os.path.join(self.state, "roster.json"), "w") as fh:
            json.dump(self.roster, fh)

    def py(self, code):
        p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n%s" % (LIB, code)],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, "child failed: %s %s" % (p.stdout, p.stderr))
        return p.stdout

    def send(self):
        return self.py("import fleet_hold_recheck as h; h.send()")

    def inbox(self, desk):
        p = os.path.join(self.state, "inbox", desk + ".jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]

    def lines(self, desk, prefix):
        return [ln for m in self.inbox(desk) for ln in m.get("text", "").splitlines() if ln.startswith(prefix)]


class Flood(Base):
    def test_many_due_holds_give_decide_one_digest_and_route_one_message(self):
        for i in range(12):
            self.lane("hf%02d" % i, 3 * H)
        self.lane("hyoung", 30 * 60)  # control: too young, in no line
        out = self.send()
        decide = self.inbox("DECIDE")
        self.assertEqual(len(decide), 1, "DECIDE got %d messages: %s" % (len(decide), [m["text"] for m in decide]))
        self.assertTrue(decide[0]["text"].startswith("HOLDS-DUE 12 "), decide[0]["text"])
        self.assertNotIn("\n", decide[0]["text"])
        self.assertNotIn("hyoung", decide[0]["text"])
        route = self.inbox("ROUTE")
        self.assertEqual(len(route), 1, "ROUTE got %d messages" % len(route))
        r = self.lines("ROUTE", "RECHECK ")
        self.assertEqual(len(r), 12)  # control: ROUTE still gets every hold, one line each
        self.assertRegex(r[0], r"^RECHECK R1 hf00: PUBLISH GO \(3h0\d+m\)$")
        self.assertFalse(any("hyoung" in ln for ln in r))
        self.assertEqual(out.count("sent RECHECK "), 12)

    def test_incident_size_37_holds_one_short_digest(self):
        for i in range(37):
            self.lane("hbig-lane-%02d" % i, 3 * H)
        self.send()
        decide = self.inbox("DECIDE")
        self.assertEqual(len(decide), 1)
        t = decide[0]["text"]
        self.assertTrue(t.startswith("HOLDS-DUE 37 holds "), t)
        self.assertNotIn("\n", t)
        self.assertLessEqual(len(t), 400)
        self.assertRegex(t, r", \+\d+ more$")
        self.assertEqual(len(self.lines("ROUTE", "RECHECK ")), 37)
        self.assertEqual(len(self.inbox("ROUTE")), 1)

    def test_second_tick_sends_nothing_new(self):
        self.lane("hf00", 3 * H)
        self.send()
        self.send()
        self.assertEqual(len(self.inbox("DECIDE")), 1)
        self.assertEqual(len(self.lines("ROUTE", "RECHECK ")), 1)

    def test_queue_place_kept_on_route_line(self):
        self.lane("hqa", 4 * H, "TEST SLOT GO", resource="test-slot")
        self.lane("hqb", 3 * H, "TEST SLOT GO", resource="test-slot")
        self.send()
        self.assertIn("RECHECK R1 hqa: TEST SLOT GO (4h00m) [test-slot 1 of 2]",
                      [ln[:len("RECHECK R1 hqa: TEST SLOT GO (4h00m) [test-slot 1 of 2]")] for ln in
                       self.lines("ROUTE", "RECHECK R1 hqa")])


class DeadWaits(Base):
    def sent_lanes(self):
        return {ln.split()[2].rstrip(":") for ln in self.lines("ROUTE", "RECHECK ")}

    def test_retired_and_dead_waits_are_not_nagged(self):
        self.lane("hlive", 3 * H)                       # control: parked, wait alive -> rechecked
        self.lane("hret", 3 * H, status="done")         # fleet retire sets done
        self.lane("harch", 3 * H, status="archived")
        self.lane("hblk", 3 * H, goal_extra={"done": [{"phase": "P1"}, {"phase": "P2"}]})  # its blocks [P2] are done
        # control: every phase and gate done, hold with no blocks: a lane waiting for PUBLISH GO, still live
        self.lane("hpub", 3 * H, blocks=(), goal_extra={"done": [{"phase": "P1"}, {"phase": "P2"}, {"gate": "G1"}]})
        self.lane("hprc", 3 * H, goal_extra={"prLoop": {"key": "Acme/Widget#7"}})  # key case differs from registry
        self.lane("hprm", 3 * H, goal_extra={"prLoop": {"key": "acme/widget#5"}})
        self.lane("hpro", 3 * H, goal_extra={"prLoop": {"key": "acme/widget#6"}})  # control: PR still open
        with open(os.path.join(self.state, "pr-loops.json"), "w") as fh:
            json.dump({"loops": {"acme/widget#5": {"key": "acme/widget#5", "lane": "hprm", "state": "done"},
                                 "acme/widget#7": {"key": "acme/widget#7", "lane": "hprc", "state": "done"},
                                 "acme/widget#6": {"key": "acme/widget#6", "lane": "hpro",
                                                   "state": "waiting-on-them"}}}, fh)
        self.send()
        self.assertEqual(self.sent_lanes(), {"hlive", "hpro", "hpub"})
        digest = self.inbox("DECIDE")
        self.assertEqual(len(digest), 1)
        self.assertTrue(digest[0]["text"].startswith("HOLDS-DUE 3 "), digest[0]["text"])

    def test_holds_json_says_why_a_hold_is_dead(self):
        self.lane("hblk", 3 * H, goal_extra={"done": [{"phase": "P1"}, {"phase": "P2"}]})
        self.lane("hret", 3 * H, status="retired")
        self.lane("hlive", 3 * H)
        hs = json.loads(self.py("import json, fleet_hold_recheck as h; print(json.dumps(h.holds()))"))
        by = {h["lane"]: h for h in hs}
        self.assertIsNone(by["hlive"].get("dead"))
        self.assertIn("P2", by["hblk"].get("dead") or "")
        self.assertIn("retired", by["hret"].get("dead") or "")

    def test_no_due_hold_sends_nothing(self):
        self.lane("hret", 3 * H, status="done")
        self.send()
        self.assertEqual(self.inbox("DECIDE"), [])
        self.assertEqual(self.inbox("ROUTE"), [])


class Intake(Base):
    def intake(self, text):
        self.env["FLEET_ROLE"] = "decide"
        return json.loads(self.py("import json, fleet_decisions as d; print(json.dumps(d.intake(%r)))" % text))

    def test_route_hold_line_is_recorded_not_skipped(self):
        out = self.intake("RECHECK R3 some-lane: PUBLISH GO (2h05m)")
        self.assertEqual(out["skipped"], [], out.get("why"))
        self.assertEqual([(h["id"], h["lane"]) for h in out.get("holds", [])], [("R3", "some-lane")])
        self.assertIn("ROUTE", out["holds"][0]["note"])

    def test_route_hold_line_with_queue_suffix(self):
        out = self.intake("RECHECK R1 some-lane: TEST SLOT GO (3h00m) [test-slot 1 of 2]")
        self.assertEqual(out["skipped"], [], out.get("why"))
        self.assertEqual(len(out.get("holds", [])), 1)

    def test_digest_line_is_recorded(self):
        out = self.intake("HOLDS-DUE 2 holds on ROUTE 2h+ old, sent to ROUTE: a-lane R1 (3h00m), b-lane R2 (2h10m)")
        self.assertEqual(out["skipped"], [], out.get("why"))
        self.assertEqual(len(out.get("holds", [])), 1)

    def test_intake_does_not_forward_holds(self):
        self.intake("RECHECK R3 some-lane: PUBLISH GO (2h05m)")
        self.assertEqual(self.inbox("ROUTE"), [])
        self.assertEqual(self.inbox("some-lane"), [])

    def test_control_unknown_line_still_skipped(self):
        out = self.intake("RECHECKX nonsense")
        self.assertEqual(len(out["skipped"]), 1)
        self.assertEqual(out["why"][0]["why"], "not a line intake knows")

    def test_control_q_recheck_still_goes_to_stale_path(self):
        out = self.intake("RECHECK Q9 from some-lane: recheckAfter 2030-01-02T11:00:00Z passed")
        self.assertNotIn("holds", out)
        self.assertIn("no longer open", json.dumps(out.get("why", [])))  # Q9 is not an open call here


if __name__ == "__main__":
    unittest.main()
