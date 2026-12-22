"""A repeated hold reminder does not wake ROUTE again for 6 hours (issue #1041).

fleet tick's hold recheck (lib/fleet_hold_recheck.py) resends an open hold every 2h. The first reminder of a hold wakes
ROUTE; repeats go to its inbox with no wake until 6 hours after the last reminder that woke it.

No tmux: ROUTE is a codex roster row, so a wake is one `codex queue` call, and FLEET_CODEX_BIN is a script that logs
each call and fails while a flag file exists. send(now=...) is the fake clock.
Run: python3 -m unittest test/test_hold_recheck_quiet.py
"""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
H = 3600


class Quiet(unittest.TestCase):
    def setUp(self):
        self.T = tempfile.mkdtemp(prefix="fleet-test-holdquiet.")
        self.state = os.path.join(self.T, "state")
        for d in ("state", "home", "cfg", "goals", "xdg"):
            os.makedirs(os.path.join(self.T, d))
        self.t0 = time.time()
        self.wake_log = os.path.join(self.T, "wakes.log")
        self.broken = os.path.join(self.T, "codex-broken")
        codex = os.path.join(self.T, "codex-stub")
        with open(codex, "w") as fh:
            fh.write('#!/bin/sh\n[ -e "%s" ] && exit 1\necho wake >> "%s"\n' % (self.broken, self.wake_log))
        os.chmod(codex, 0o755)
        self.roster = {"ROUTE": {"name": "ROUTE", "cli": "codex", "role": "route", "status": "live",
                                 "session_id": "t-route", "dir": self.T}}
        self.save_roster()
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.join(self.T, "home"),
                    "FLEET_STATE": self.state, "FLEET_CONFIG_DIR": os.path.join(self.T, "cfg"),
                    "FLEET_ROLES_FILE": os.path.join(self.T, "roles.toml"),
                    "XDG_CONFIG_HOME": os.path.join(self.T, "xdg"),
                    "FLEET_TMUX_SOCKET": "fleet-test-holdquiet-%d" % os.getpid(),
                    "FLEET_TMUX_SESSION": "holdquiettest", "FLEET_CLAUDE_HOME": os.path.join(self.T, "claude"),
                    "CODEX_HOME": os.path.join(self.T, "codex"), "FLEET_BIN": "/usr/bin/true",
                    "FLEET_CODEX_BIN": codex, "FLEET_WAKE_SPAWN": "0"}

    def tearDown(self):
        shutil.rmtree(self.T, ignore_errors=True)

    def save_roster(self):
        with open(os.path.join(self.state, "roster.json"), "w") as fh:
            json.dump(self.roster, fh)

    def lane(self, name, due_at):
        """A parked lane with one open hold on ROUTE that turns 2h old at t0 + due_at."""
        at = datetime.datetime.fromtimestamp(int(self.t0 + due_at - 2 * H), datetime.timezone.utc)
        hold = {"id": "R1", "question": "PUBLISH GO", "status": "open", "on": "ROUTE", "blocks": ["P1"],
                "at": at.strftime("%Y-%m-%dT%H:%M:%SZ")}
        path = os.path.join(self.T, "goals", name + ".json")
        with open(path, "w") as fh:
            json.dump({"goal": "g", "phases": [{"id": "P1"}], "done": [], "openCalls": [hold]}, fh)
        self.roster[name] = {"name": name, "cli": "claude", "role": "worker", "status": "parked", "goalFile": path,
                             "dir": self.T}
        self.save_roster()

    def py(self, code):
        p = subprocess.run([sys.executable, "-c", "import sys, json; sys.path.insert(0, %r)\n%s" % (LIB, code)],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, "child failed: %s %s" % (p.stdout, p.stderr))
        return p.stdout

    def tick(self, at):
        self.py("import fleet_hold_recheck as h; h.send(now=%r)" % (self.t0 + at))

    def wakes(self):
        if not os.path.exists(self.wake_log):
            return 0
        with open(self.wake_log) as fh:
            return len(fh.readlines())

    def rows(self, desk):
        p = os.path.join(self.state, "inbox", desk + ".jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]

    def quiet(self):
        return [r.get("quiet") for r in self.rows("ROUTE")]

    def test_repeats_are_quiet_for_6h_then_one_wakes(self):
        self.lane("a", 0)
        self.tick(0)
        self.assertEqual((self.wakes(), self.quiet()), (1, [None]), "the first reminder wakes")
        self.tick(2 * H)
        self.tick(4 * H)
        self.assertEqual((self.wakes(), self.quiet()), (1, [None, "record-only", "record-only"]))
        self.tick(6 * H)
        self.assertEqual((self.wakes(), self.quiet()[-1]), (2, None), "6h after the last wake it wakes again")
        self.tick(8 * H)
        self.assertEqual((self.wakes(), self.quiet()[-1]), (2, "record-only"), "and the 6h starts over")

    def test_the_next_wake_shows_the_quiet_lines(self):
        self.lane("a", 0)
        self.tick(0)
        self.py("import fleet_mesh as m; m.read_inbox('ROUTE')")
        self.tick(2 * H)
        self.tick(4 * H)
        self.assertEqual(self.wakes(), 1)
        self.tick(6 * H)
        got = json.loads(self.py("import fleet_mesh as m; print(json.dumps(m.read_inbox('ROUTE')))"))
        self.assertEqual([r.get("quiet") for r in got], ["record-only", "record-only", None])
        self.assertTrue(all(r["text"].startswith("RECHECK R1 a: ") for r in got), got)

    def test_a_new_hold_in_the_same_tick_still_wakes(self):
        self.lane("a", 0)
        self.tick(0)
        self.tick(2 * H)
        self.assertEqual(self.wakes(), 1)
        self.lane("b", 4 * H)
        self.tick(4 * H)
        self.assertEqual(self.wakes(), 2)
        last = self.rows("ROUTE")[-1]
        self.assertIsNone(last.get("quiet"))
        self.assertIn("RECHECK R1 a: ", last["text"])
        self.assertIn("RECHECK R1 b: ", last["text"])

    def test_decide_digest_never_wakes(self):
        self.roster["DECIDE"] = {"name": "DECIDE", "cli": "codex", "role": "decide", "status": "live",
                                 "session_id": "t-decide", "dir": self.T}
        self.lane("a", 0)
        for k in (0, 2, 4):
            self.tick(k * H)
        self.assertEqual([r.get("quiet") for r in self.rows("DECIDE")], ["record-only"] * 3)
        self.assertEqual(self.wakes(), 1, "the one wake is ROUTE's first reminder")

    def test_a_failed_first_wake_does_not_count(self):
        self.lane("a", 0)
        open(self.broken, "w").close()
        self.tick(0)
        self.assertEqual(self.wakes(), 0)
        os.remove(self.broken)
        self.tick(2 * H)
        self.assertEqual((self.wakes(), self.quiet()[-1]), (1, None), "the next reminder wakes")
        self.tick(4 * H)
        self.assertEqual((self.wakes(), self.quiet()[-1]), (1, "record-only"))

    def test_a_missing_route_does_not_count(self):
        del self.roster["ROUTE"]
        route = {"name": "ROUTE", "cli": "codex", "role": "route", "status": "live", "session_id": "t", "dir": self.T}
        self.lane("a", 0)
        self.tick(0)
        self.roster["ROUTE"] = route
        self.save_roster()
        self.tick(2 * H)
        self.assertEqual((self.wakes(), self.quiet()[-1]), (1, None))
        self.tick(4 * H)
        self.assertEqual((self.wakes(), self.quiet()[-1]), (1, "record-only"))


if __name__ == "__main__":
    unittest.main()
