#!/usr/bin/env python3
"""Part of #505: `fleet pr-loop find-new`, the timer job that reports PRs no lane has yet. Fake hosts only (the `gh` stub
and the HTTP server of test_pr_sweep.py), a temp FLEET_STATE and the real `fleet`. acme/widget#12 asks for our review on
GitHub, ws/app#7 is our own PR on Bitbucket with an open question. Every check has a control that must differ."""
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_pr_sweep as S  # noqa: E402

GH, BB = "acme/widget#12", "ws/app#7"
ON = {"state": "on"}

# Stands in for `fleet` where the sweep starts a lane or sends it a message.
STUB = r'''#!/usr/bin/env python3
import json, os, sys
state = os.environ["FLEET_STATE"]
with open(os.path.join(state, "stub.log"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1:2] == ["launch"]:
    name = sys.argv[sys.argv.index("goal") - 1]
    p = os.path.join(state, "roster.json")
    r = json.load(open(p))
    goal = sys.argv[sys.argv.index("goal") + 1].replace(".cond.txt", ".goal.json")
    r[name] = {"cli": "codex", "status": "live", "dir": state, "goalFile": goal}
    json.dump(r, open(p, "w"))
'''


class FindNew(S.SweepCase):
    def setUp(self):
        super().setUp()
        self.put("roster.json", {"DECIDE": {"cli": "codex", "status": "parked"}})
        self.put("desks-off.json", {"DECIDE": {"since": 1, "by": "test"}})  # inbox only: nothing is reopened or typed
        os.makedirs(self.path("bin"), exist_ok=True)
        S.write_exe(self.path("bin/codex"), "#!/bin/sh\nexit 0\n")  # a wake must never reach the real one
        self.watch()

    def env(self, **kw):
        env = super().env(**kw)
        env["PATH"] = self.path("bin") + os.pathsep + env["PATH"]
        return env

    def path(self, name):
        return os.path.join(self.state, name)

    def put(self, name, val):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "w") as f:
            f.write(val if isinstance(val, str) else json.dumps(val))

    def watch(self, **kw):
        kw.setdefault("lanes", ON)
        self.write_watch(self.sweep_cfg(**{k: v for k, v in kw.items() if v is not None}))

    def find(self, rc=0, **env):
        r = subprocess.run([S.FLEET, "pr-loop", "find-new"], env=self.env(**env), capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        return r

    def lines(self):
        return [m["text"] for m in self.inbox("DECIDE")]

    def keys(self):
        """The PRs of each line sent so far. Each line's own file must hold exactly those."""
        out = []
        for text in self.lines():
            head, path = text.split(" file=")
            got = [w.split("(")[0] for w in head.split(" pending: ")[1].split()]
            self.assertEqual(sorted(s["pr"]["key"] for s in S.jsonl(path)), sorted(got))
            out.append(sorted(got))
        return out

    def new_head(self, sha):
        doc = json.loads(json.dumps(S.GQL).replace(S.HEAD_GH, sha * 40))
        self.put("gql.json", doc)

    def calls(self):
        return S.read(self.path("gh.log")) if os.path.exists(self.path("gh.log")) else ""

    def test_one_line_once_and_again_only_for_a_new_head(self):
        self.find()
        self.assertEqual(self.keys(), [[GH, BB]])
        self.assertEqual(self.inbox("DECIDE")[0]["from"], "pr-finder")
        self.assertEqual(self.inbox("ROUTE"), [])
        self.find()
        self.assertEqual(len(self.lines()), 1)
        self.new_head("c")
        self.find()
        self.assertEqual(self.keys(), [[GH, BB], [GH]])

    def test_off_draining_and_no_repo_list_read_no_host(self):
        for kw in ({"lanes": None}, {"lanes": {"state": "draining"}}, {"repos": None}, {"repos": []}):
            with self.subTest(kw):
                ps = self.sweep_cfg(lanes=ON)
                ps.update(kw)
                self.write_watch({k: v for k, v in ps.items() if v is not None})
                self.find()
                self.assertEqual((self.calls(), S._BB.seen, self.lines()), ("", [], []))
        self.watch()
        self.find()
        self.assertEqual(len(self.lines()), 1)

    def test_a_broken_setting_fails_and_reads_no_host(self):
        self.watch(lanes={"state": "maybe"})
        self.assertIn("broken", self.find(rc=1).stderr)
        self.assertEqual((self.calls(), self.lines()), ("", []))

    def test_only_listed_repos_no_tickets_no_question_and_no_post(self):
        self.watch(repos=["ws/app"])
        before = S.read(self.path("watch.json"))
        self.find()
        self.assertEqual(self.keys(), [[BB]])
        self.assertEqual(S.read(self.path("watch.json")), before)
        self.assertFalse(os.path.exists(self.path("decisions.jsonl")))
        self.assertNotIn("TASK-CANDIDATE", self.texts("DECIDE"))
        self.assertNotIn("assignee:@me", self.calls())
        self.assertEqual(S._BB.posts, [])
        self.assertNotIn("mutation", self.calls())
        # Control: the plain sweep of the same box does ask about the other repo and does read the tickets.
        r = subprocess.run([S.FLEET, "pr-loop", "discover"], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertIn("TASK-CANDIDATE", r.stdout)
        self.assertNotEqual(S.read(self.path("watch.json")), before)

    def test_a_pr_with_a_lane_is_left_out_until_the_lane_is_gone(self):
        row = {"key": GH, "as": "reviewer", "lane": "pr-12", "state": "waiting-on-us", "host": "github"}
        self.put("pr-loops.json", {"loops": {GH.upper(): dict(row, key=GH.upper())}})
        for status in ("live", "parked"):
            self.put("roster.json", {"pr-12": {"cli": "codex", "status": status}})
            self.find()
            self.assertEqual(self.keys(), [[BB]], status)
        self.put("roster.json", {})
        self.find()
        self.assertEqual(self.keys(), [[BB], [GH]])

    def test_a_pr_in_the_middle_of_a_move_is_left_to_sync(self):
        row = {"key": GH, "as": "reviewer", "lane": "gone", "state": "waiting-on-us", "host": "github",
               "handoff": {"id": "prh-1", "from": "gone", "to": "prs-reviewed", "step": "begun", "at": "2026-11-30T10:00:00Z",
                           "by": "ROUTE", "why": "adopt", "tries": 0}}
        self.put("pr-loops.json", {"loops": {GH: row}})
        self.find()
        self.assertEqual(self.keys(), [[BB]])

    def test_unreadable_roster_or_registry_reports_nothing_and_loses_nothing(self):
        for name in ("roster.json", "pr-loops.json"):
            with self.subTest(name):
                self.put(name, "{ torn")
                self.find(rc=1)
                self.assertEqual(self.lines(), [])
                self.put(name, {"loops": {}} if name == "pr-loops.json" else {})
        self.find()
        self.assertEqual(self.keys(), [[GH, BB]])

    def test_a_failing_host_hides_no_other_and_its_prs_are_not_new_again(self):
        S._BB.status = (500, "text/plain", b"down")
        self.assertIn("FAIL bb", self.find(rc=1).stderr)
        self.assertEqual(self.keys(), [[GH]])
        S._BB.status = None
        self.find()
        self.assertEqual(self.keys(), [[GH], [BB]])
        S._BB.status = (500, "text/plain", b"down")
        self.find(rc=1)
        S._BB.status = None
        self.find()
        self.assertEqual(self.keys(), [[GH], [BB]])

    def test_a_rate_limit_is_no_failure_and_the_host_is_left_alone(self):
        self.find()
        S._BB.status = (429, "text/plain", b"slow down")
        self.find()
        S._BB.status, S._BB.seen = None, []
        self.find()
        self.assertEqual(S._BB.seen, [], "no call during the back-off")
        self.put("pr-sweep/backoff.json", {})
        self.find()
        self.assertNotEqual(S._BB.seen, [])
        self.assertEqual(self.keys(), [[GH, BB]])

    def test_a_failed_delivery_is_tried_again(self):
        os.makedirs(self.path("inbox/DECIDE.jsonl"))
        self.find(rc=1)
        os.rmdir(self.path("inbox/DECIDE.jsonl"))
        self.find()
        self.assertEqual(self.keys(), [[GH, BB]])

    def test_a_kill_before_or_after_the_delivery_loses_no_pr(self):
        code = ("import os, sys; sys.path.insert(0, sys.argv[1])\n"
                "import fleet_pr_finder as F\n"
                "real = F.mesh.deliver\n"
                "def deliver(*a, **kw):\n"
                "    if sys.argv[2] == 'after': real(*a, **kw)\n"
                "    os._exit(9)\n"
                "F.mesh.deliver = deliver\n"
                "F.command(None)\n")
        for when, lines in (("before", 0), ("after", 1)):
            r = subprocess.run([sys.executable, "-c", code, S.LIB, when], env=self.env(), capture_output=True, text=True,
                               timeout=60)
            self.assertEqual(r.returncode, 9, r.stdout + r.stderr)
            self.assertEqual(len(self.lines()), lines, when)
        self.find()
        self.assertEqual(self.keys(), [[GH, BB]] * 2)
        self.assertEqual(len({t.split(" file=")[1] for t in self.lines()}), 2, "DECIDE passes each file on once")
        self.find()
        self.assertEqual(len(self.lines()), 2)

    def test_damaged_state_old_or_own_does_not_stop_it(self):
        for text in ("{ torn", "[]", '{"sent": 7}', "[" * 5000):
            with self.subTest(text[:12]):
                for name in ("watch/pr-sweep.json", "pr-sweep/finder.json"):
                    self.put(name, text)
                n = len(self.lines())
                self.find()
                self.assertEqual(len(self.lines()), n + 1)
                self.assertEqual(S.read(self.path("watch/pr-sweep.json")), text, "the old sweep's file stays as it was")
        self.find()
        self.assertEqual(len(self.lines()), 4)

    def test_decide_passes_it_on_and_a_repeated_line_starts_no_second_lane(self):
        self.put("roster.json", {"ROUTE": {"cli": "codex", "status": "parked"}})
        self.put("desks-off.json", {d: {"since": 1, "by": "test"} for d in ("DECIDE", "ROUTE")})
        self.find()
        os.unlink(self.path("pr-sweep/finder.json"))  # as after a kill: the same PRs once more, in another file
        self.find()
        first, second = self.lines()
        r = subprocess.run([S.FLEET, "decisions", "intake"], input=first + "\n" + second + "\n",
                           env=self.env(FLEET_ROLE="decide", FLEET_NAME="DECIDE"), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.texts("ROUTE").count("-> run `fleet pr-loop sweep "), 2, r.stdout + r.stderr)
        S.write_exe(self.path("bin/fleet-stub"), STUB)
        started = []
        for line in (first, second):
            r = subprocess.run([S.FLEET, "pr-loop", "sweep", line.split(" file=")[1], "--cli", "codex", "--dir", self.state,
                                "--no-proof"], env=self.env(FLEET_BIN=self.path("bin/fleet-stub")), capture_output=True,
                               text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            started.append(sum(a[0] == "launch" for a in S.jsonl(self.path("stub.log"))))
        self.assertEqual(started, [2, 2], "one lane per PR after the first file, none from the second")
        self.find()
        self.assertEqual(len(self.lines()), 2, "both PRs have a lane now")

    def test_only_route_the_human_or_the_timer_runs_it(self):
        self.find(rc=1, FLEET_ROLE="worker", FLEET_NAME="w")
        self.assertEqual((self.calls(), self.lines()), ("", []))
        self.find(FLEET_ROLE="route", FLEET_NAME="ROUTE")
        self.assertEqual(len(self.lines()), 1)


if __name__ == "__main__":
    unittest.main()
