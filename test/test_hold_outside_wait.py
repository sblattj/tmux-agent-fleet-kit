"""A hold on someone outside the fleet is listed but never rechecked (issue #962).

A lane waiting on a PR author's push or a person's reply had only `fleet-goal wait --on ROUTE`, so fleet tick's hold
recheck (lib/fleet_hold_recheck.py, #713, #781) sent ROUTE a RECHECK line and DECIDE a HOLDS-DUE digest every 2h for a
wait ROUTE cannot answer. `fleet-goal wait <goal> --on outside --reason TEXT` records the hold with on "outside": the
recheck never sends it, `holds` JSON and text-mode tick (the `queue` step) list it, a message from ROUTE still re-arms
it, and a repeat with the reason of an open ROUTE hold moves that hold to outside in place.

No tmux: bin/fleet-goal and lib/fleet_hold_recheck.py run as children with a decoy HOME, FLEET_STATE and config.
Run: python3 -m unittest test/test_hold_outside_wait.py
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
GOAL = os.path.join(ROOT, "bin", "fleet-goal")
H = 3600


def iso_ago(secs):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=secs)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.T = tempfile.mkdtemp(prefix="fleet-test-holdoutside.")
        self.state = os.path.join(self.T, "state")
        for d in ("state", "home", "cfg", "goals", "xdg"):
            os.makedirs(os.path.join(self.T, d))
        self.roster = {}
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.join(self.T, "home"),
                    "FLEET_STATE": self.state, "FLEET_CONFIG_DIR": os.path.join(self.T, "cfg"),
                    "FLEET_ROLES_FILE": os.path.join(self.T, "roles.toml"),
                    "XDG_CONFIG_HOME": os.path.join(self.T, "xdg"),
                    "FLEET_TMUX_SOCKET": "fleet-test-holdoutside-%d" % os.getpid(),
                    "FLEET_TMUX_SESSION": "holdoutsidetest", "FLEET_CLAUDE_HOME": os.path.join(self.T, "claude"),
                    "CODEX_HOME": os.path.join(self.T, "codex"), "FLEET_BIN": "/usr/bin/true"}

    def tearDown(self):
        shutil.rmtree(self.T, ignore_errors=True)

    def lane(self, name, holds=(), done=("P1",)):
        """A parked worker whose goal has P1 done and P2 open; holds are (id, on, reason, age secs)."""
        calls = [{"id": i, "question": r, "status": "open", "on": on, "blocks": ["P2", "G1"], "at": iso_ago(a)}
                 for i, on, r, a in holds]
        g = {"goal": "g " + name, "phases": [{"id": "P1"}, {"id": "P2"}], "gates": {"G1": "x"},
             "nextAction": "wait", "done": [{"phase": p} for p in done], "openCalls": calls, "decisions": []}
        path = os.path.join(self.T, "goals", name + ".json")
        with open(path, "w") as fh:
            json.dump(g, fh)
        self.roster[name] = {"name": name, "cli": "claude", "role": "worker", "mode": "goal", "status": "parked",
                             "goalFile": path, "pane": "%999", "dir": self.T}
        with open(os.path.join(self.state, "roster.json"), "w") as fh:
            json.dump(self.roster, fh)
        return path

    def run_cmd(self, argv, extra=None):
        env = dict(self.env, **(extra or {}))
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    def goal_wait(self, path, *flags, name=None):
        return self.run_cmd(["bash", GOAL, "wait", path] + list(flags), {"FLEET_NAME": name} if name else None)

    def recheck(self, cmd):
        p = self.run_cmd([sys.executable, os.path.join(LIB, "fleet_hold_recheck.py"), cmd])
        self.assertEqual(p.returncode, 0, "recheck %s failed: %s %s" % (cmd, p.stdout, p.stderr))
        return p.stdout

    def inbox(self, desk):
        p = os.path.join(self.state, "inbox", desk + ".jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]

    def text(self, desk):
        return "\n".join(m.get("text", "") for m in self.inbox(desk))


class Record(Base):
    def test_wait_on_outside_records_hold_and_waits(self):
        path = self.lane("ho-rec")
        p = self.goal_wait(path, "--on", "outside", "--reason", "PR 12 gets a new push")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("GOAL WAIT: R1 ", p.stdout)
        self.assertIn("R1 waits on outside: PR 12 gets a new push", p.stdout)
        with open(path) as fh:
            calls = json.load(fh)["openCalls"]
        self.assertEqual([(q["id"], q["on"], q["question"]) for q in calls], [("R1", "outside", "PR 12 gets a new push")])

    def test_rerecord_moves_open_route_hold_in_place(self):
        path = self.lane("ho-move", holds=[("R1", "ROUTE", "PR 12 gets a new push", 5 * H)])
        p = self.goal_wait(path, "--on", "outside", "--reason", "PR 12 gets a new push")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(path) as fh:
            d = json.load(fh)
        self.assertEqual([(q["id"], q["on"]) for q in d["openCalls"]], [("R1", "outside")])
        self.assertTrue(any("R1" in c.get("change", "") and "outside" in c.get("change", "")
                            for c in d.get("changelog", [])), d.get("changelog"))

    def test_incident_rerecorded_route_hold_stops_recheck(self):
        """The live case: a 3h-old ROUTE hold on a PR push, re-recorded as outside, is no longer sent."""
        reason = "watching PR 12: background poll (/tmp/x/poll.log) wakes this lane on a push; ROUTE may also re-arm"
        path = self.lane("ho-incident", holds=[("R1", "ROUTE", reason, 3 * H)])
        self.lane("ho-ctl", holds=[("R1", "ROUTE", "PUBLISH GO", 3 * H)])  # control: a ROUTE hold still goes out
        p = self.goal_wait(path, "--on", "outside", "--reason", reason)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.recheck("send")
        route, decide = self.text("ROUTE"), self.text("DECIDE")
        self.assertIn("RECHECK R1 ho-ctl: PUBLISH GO", route)
        self.assertNotIn("ho-incident", route)
        self.assertNotIn("ho-incident", decide)
        self.assertRegex(self.recheck("queue"), r"(?m)^OUTSIDE ho-incident R1: watching PR 12")

    def test_resource_refused_with_outside(self):
        path = self.lane("ho-res")
        p = self.goal_wait(path, "--on", "outside", "--reason", "x", "--resource", "test-slot")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("--resource goes with --on ROUTE", p.stdout + p.stderr)

    def test_control_unknown_on_still_refused(self):
        path = self.lane("ho-bad")
        p = self.goal_wait(path, "--on", "DECIDE", "--reason", "x")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("--on takes ROUTE or outside", p.stdout + p.stderr)


class Recheck(Base):
    def test_outside_hold_never_sent_route_hold_still_is(self):
        self.lane("ho-out", holds=[("R1", "outside", "PR 12 gets a new push", 3 * H)])
        self.lane("ho-route", holds=[("R1", "ROUTE", "PUBLISH GO", 3 * H)])  # control: still sent
        self.recheck("send")
        route, decide = self.text("ROUTE"), self.text("DECIDE")
        self.assertIn("RECHECK R1 ho-route: PUBLISH GO", route)
        self.assertNotIn("ho-out", route)
        self.assertTrue(decide.startswith("HOLDS-DUE 1 hold "), decide)
        self.assertNotIn("ho-out", decide)

    def test_only_outside_holds_send_nothing(self):
        self.lane("ho-only", holds=[("R1", "outside", "reply from the requester", 30 * H)])
        self.recheck("send")
        self.assertEqual(self.inbox("ROUTE"), [])
        self.assertEqual(self.inbox("DECIDE"), [])

    def test_holds_json_and_tick_listing_name_the_outside_hold(self):
        self.lane("ho-list", holds=[("R1", "outside", "PR 12 gets a new push", 3 * H)])
        hs = json.loads(self.recheck("holds"))
        mine = [h for h in hs if h["lane"] == "ho-list"]
        self.assertEqual(len(mine), 1, hs)
        self.assertEqual(mine[0]["on"], "outside")
        out = self.recheck("queue")  # text-mode fleet tick prints this step's lines
        self.assertRegex(out, r"(?m)^OUTSIDE ho-list R1: PR 12 gets a new push \(3h0\dm\), not rechecked$")


class Rearm(Base):
    def test_route_message_rearms_outside_wait_peer_chatter_does_not(self):
        code = ("import sys; sys.path.insert(0, %r)\nimport fleet_mesh as m\n"
                "mk = {'calls': ['R1'], 'holds': {'R1': 'outside'}}\n"
                "print(repr(m.rearm_reason('ROUTE', 'PR 12 pushed', mk)))\n"
                "print(repr(m.rearm_reason('some-lane', 'hi', mk)))\n" % LIB)
        p = self.run_cmd([sys.executable, "-c", code])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.splitlines(), ["'from ROUTE'", "None"])


if __name__ == "__main__":
    unittest.main()
