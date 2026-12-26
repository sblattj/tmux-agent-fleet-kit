#!/usr/bin/env python3
"""Part of #505: `fleet pr-loop find-new`, the timer job that reports PRs no lane has yet. Fake hosts only (the `gh` stub
and the HTTP server of test_pr_sweep.py), a temp FLEET_STATE and the real `fleet`. acme/widget#12 asks for our review on
GitHub, ws/app#7 is our own PR on Bitbucket with an open question. Every check has a control that must differ."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
import test_pr_sweep as S  # noqa: E402
from pr_lanes_box import AUTHORED, Box, ONE, snapshot  # noqa: E402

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


class FinderBase(S.SweepCase):
    def setUp(self):
        super().setUp()
        self.put("roster.json", {"DECIDE": {"cli": "codex", "status": "parked"}})
        self.put("desks-off.json", {"DECIDE": {"since": 1, "by": "test"}})  # inbox only: nothing is reopened or typed
        os.makedirs(self.path("bin"), exist_ok=True)
        S.write_exe(self.path("bin/codex"), "#!/bin/sh\nexit 0\n")  # a wake must never reach the real one
        self.watch()

    def env(self, **kw):
        env = {k: v for k, v in super().env().items() if not k.startswith(("FLEET_", "TMUX", "GH_", "GITHUB_", "XDG_"))}
        os.makedirs(self.path("home"), exist_ok=True)
        env.update(HOME=self.path("home"), FLEET_STATE=self.state, FLEET_CONFIG_DIR=self.path("home/config"),
                   FLEET_ROLES_FILE=self.path("no-roles.toml"), FLEET_CODEX_BIN=self.path("bin/codex"),
                   FLEET_GOAL_REARM_SPAWN="0", FLEET_PR_SWEEP_GAP_SEC="0", TMUX_TMPDIR=self.state,
                   PATH=self.path("bin") + os.pathsep + env["PATH"])
        env.update(kw)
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
            got = [w.split("(")[0] for w in head.split(" pending: ")[1].split(" (reported before")[0].split()]
            self.assertEqual(sorted(s["pr"]["key"] for s in S.jsonl(path)), sorted(got))
            out.append(sorted(got))
        return out

    def sweep(self, line):
        """Run what ROUTE runs for LINE. Returns how many lanes were started so far."""
        S.write_exe(self.path("bin/fleet-stub"), STUB)
        r = subprocess.run([S.FLEET, "pr-loop", "sweep", line.split(" file=")[1], "--cli", "codex", "--dir", self.state,
                            "--no-proof"], env=self.env(FLEET_BIN=self.path("bin/fleet-stub")), capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return sum(a[0] == "launch" for a in S.jsonl(self.path("stub.log")))

    def new_head(self, sha):
        doc = json.loads(json.dumps(S.GQL).replace(S.HEAD_GH, sha * 40))
        self.put("gql.json", doc)

    def calls(self):
        return S.read(self.path("gh.log")) if os.path.exists(self.path("gh.log")) else ""


class FindNew(FinderBase):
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

    def aged(self, **fields):
        """Change what the job remembers about GH."""
        doc = json.loads(S.read(self.path("pr-sweep/finder.json")))
        doc["sent"][GH].update(fields)
        self.put("pr-sweep/finder.json", doc)

    def test_a_pr_still_without_a_lane_is_repeated_after_an_hour_then_daily(self):
        self.find()
        self.assertNotIn("reported before", self.lines()[0])
        for ago, lines in ((3500, 1), (3700, 2), (3700, 2), (86000, 2), (86500, 3), (3700, 3), (86500, 4)):
            self.aged(at=time.time() - ago)
            self.find()
            self.assertEqual(len(self.lines()), lines, ago)
        for text in self.lines()[1:]:
            self.assertIn("reported before and still without a lane, look at the cause: %s)" % GH, text)
        self.assertEqual(self.keys(), [[GH, BB], [GH], [GH], [GH]])
        self.new_head("c")  # reported at once, as new, and the hour starts again
        self.find()
        self.assertNotIn("reported before", self.lines()[4])
        self.aged(at=time.time() - 3700)
        self.find()
        self.assertEqual(len(self.lines()), 6)

    def test_a_time_that_cannot_be_right_silences_nothing(self):
        self.find()
        for n, at in enumerate((time.time() + 1e6, float("nan"), float("inf"), -5, "yesterday", None, True, [1]), 2):
            self.aged(at=at, times="x")
            self.find()
            self.assertEqual(len(self.lines()), n, at)
            self.find()
            self.assertEqual(len(self.lines()), n, "once")

    def test_a_lane_that_could_not_start_is_repeated_and_the_repeat_reaches_route(self):
        self.put("roster.json", {"ROUTE": {"cli": "codex", "status": "parked"}})
        self.put("desks-off.json", {d: {"since": 1, "by": "test"} for d in ("DECIDE", "ROUTE")})
        self.find()
        S.write_exe(self.path("bin/fleet-stub"), "#!/bin/sh\necho no room >&2\nexit 1\n")
        r = subprocess.run([S.FLEET, "pr-loop", "sweep", self.lines()[0].split(" file=")[1], "--cli", "codex", "--dir",
                            self.state, "--no-proof"], env=self.env(FLEET_BIN=self.path("bin/fleet-stub")),
                           capture_output=True, text=True, timeout=120)
        self.assertIn("FAIL " + GH, r.stdout)
        self.aged(at=time.time() - 3700)
        self.find()
        r = subprocess.run([S.FLEET, "decisions", "intake"], input=self.lines()[1] + "\n",
                           env=self.env(FLEET_ROLE="decide", FLEET_NAME="DECIDE"), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("still without a lane, look at the cause: %s) file=" % GH, self.texts("ROUTE"))
        self.assertEqual(self.sweep(self.lines()[1]), 1)
        self.aged(at=1)
        self.find()
        self.assertEqual(len(self.lines()), 2, "it has a lane now")

    def test_a_pr_the_sweep_leaves_alone_is_not_reported(self):
        # The lane that opened it is live: the sweep prints OWNED. Control: the same lane parked.
        self.put("pr-ledger.jsonl", json.dumps({"at": "2026-11-30T10:00:00Z", "host": "github.com", "repo": "acme/widget",
                                                "number": 12, "lane": "opener", "source": "hook",
                                                "url": "https://github.com/acme/widget/pull/12"}) + "\n")
        for status, want in (("live", [BB]), ("parked", [GH])):
            self.put("roster.json", {"opener": {"cli": "codex", "status": status}})
            self.find()
            self.assertEqual(self.keys()[-1], want, status)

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

    # Q1489: a few unread PRs fail no run, the same one three runs in a row is told

    BB8 = "/2.0/repositories/ws/app/pullrequests/8"

    def second_pr(self):
        """ws/app#8 is open too, but its host only lists it: reading it answers 404."""
        listing = "/2.0/repositories/ws/app/pullrequests"
        routes = dict(S._BB.routes)
        routes[listing] = {"values": [{"id": 7}, {"id": 8}]}
        was = S._BB.routes
        S._BB.routes = routes
        self.addCleanup(setattr, S._BB, "routes", was)
        self.put("roster.json", {d: {"cli": "codex", "status": "parked"} for d in ("ROUTE", "DECIDE")})
        self.put("desks-off.json", {d: {"since": 1, "by": "test"} for d in ("ROUTE", "DECIDE")})

    def unread(self, desk="ROUTE"):
        return [m["text"] for m in self.inbox(desk) if "PR-UNREAD" in m["text"]]

    def test_one_unread_pr_fails_no_run_and_is_told_the_third_time(self):
        self.second_pr()
        for n in (0, 0, 1, 1):
            r = self.find()
            self.assertIn("ws/app#8: HTTP 404", r.stderr)
            self.assertIn("1 not read", r.stdout)
            self.assertEqual(len(self.unread()), n)
        for desk in ("ROUTE", "DECIDE"):
            self.assertEqual(len(self.unread(desk)), 1)
            self.assertIn("ws/app#8 (HTTP 404)", self.unread(desk)[0])
        S._BB.status = (500, "text/plain", b"down")
        self.find(rc=1)
        self.assertEqual(len(self.unread()), 1)

    def test_a_dropped_read_is_tried_once_more(self):
        real, drops = S._BB.do_GET, [1]

        def do_get(handler):
            if handler.path.split("?")[0].endswith("/pullrequests/7") and drops[0] > 0:
                drops[0] -= 1
                handler.close_connection = True
                return None
            return real(handler)
        S._BB.do_GET = do_get
        self.addCleanup(setattr, S._BB, "do_GET", real)
        self.assertIn("0 not read", self.find().stdout)
        self.assertEqual(self.keys(), [[GH, BB]])
        drops[0] = 9
        self.assertIn("ws/app#7: connection dropped", self.find(rc=1).stderr)
        self.assertEqual(drops[0], 7)

    def test_one_hanging_pr_or_a_later_rate_limit_hides_no_other_pr(self):
        code = """import json, subprocess, sys
sys.path.insert(0, sys.argv[1])
import fleet_pr_hosts as h
BAD = {"hang": subprocess.TimeoutExpired("gh", 120), "502": h.HostError("gh: 502", status=502),
       "404": h.HostError("gone", status=404), "gone": h.HostError("gone", why=h.GONE),
       "limit": h.HostLimited(90, None, "primary")}
asked, plan = [], sys.argv[3].split(",")
class Host(h.GithubHost):
    def __init__(self):
        self.kind, self.cfg, self.token, self.fps, self.cache = "github", {}, "x", {}, {}
        self.want_tickets, self.tickets = False, None
    def me(self):
        return ["me"]
    def discover(self, *_a, **_k):
        return ["o/r#%d" % n for n in range(len(plan))]
    def snapshot(self, key, _ids, **_k):
        asked.append(key)
        if plan[len(asked) - 1] in BAD:
            raise BAD[plan[len(asked) - 1]]
        return {"pr": {"key": key, "state": "open", "headSha": "a" * 40, "author": "me", "host": "github", "url": ""},
                "me": {"ids": ["me"]}, "threads": [], "tasks": []}
h.host_for = lambda *_a, **_k: Host()
out = h.sweep({"repos": ["o/r"], "hosts": [{"kind": "github"}]}, state=sys.argv[2])
print(json.dumps([len(asked), len(out["evals"]), [why for _h, _k, why in out["failures"]], [why for _h, why in out["down"]]]))
"""
        hang, gone, h_gone = "gh gave no answer in time", "HTTP 502", "no such pull request, or no access to it"
        skipped = "not asked, two reads before it hung"
        for plan, want in (("ok,hang,ok", [3, 2, [hang], []]), ("ok,502,hang,hang,ok,ok", [4, 1, [gone, hang, hang, skipped, skipped], []]),
                           ("hang,hang,ok", [2, 0, [], ["o/r#0: " + hang, "o/r#1: " + hang, "o/r#2: " + skipped]]),
                           ("404,limit", [2, 0, ["HTTP 404"], []]), ("gone,limit", [2, 0, [h_gone], []]), ("404,404", [2, 0, [], ["o/r#0: HTTP 404", "o/r#1: HTTP 404"]]),
                           ("ok,502,limit", [3, 1, [gone], []]), ("502,limit", [2, 0, [], ["o/r#0: " + gone]])):
            with self.subTest(plan=plan):
                state = tempfile.mkdtemp(dir=self.path("."))
                r = subprocess.run([sys.executable, "-c", code, S.LIB, state, plan], env=dict(self.env(), FLEET_STATE=state),
                                   capture_output=True, text=True, timeout=60)
                self.assertEqual(json.loads(r.stdout or "null"), want, r.stderr)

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
        self.assertEqual([self.sweep(line) for line in (first, second)], [2, 2], "one lane per PR after the first file, none from the second")
        self.find()
        self.assertEqual(len(self.lines()), 2, "both PRs have a lane now")

    def test_a_pr_of_watch_or_of_a_lane_that_is_gone_gets_a_lane(self):
        for holder in ("WATCH", "gone"):
            with self.subTest(holder):
                self.put("roster.json", {})
                self.put("stub.log", "")
                self.put("pr-sweep/finder.json", {})
                self.put("pr-loops.json", {"loops": {GH: {
                    "key": GH, "as": "reviewer", "lane": holder, "state": "waiting-on-us", "host": "github",
                    "url": "https://github.com/acme/widget/pull/12"}}})
                self.find()
                self.assertEqual(self.keys()[-1], [GH, BB])
                self.assertEqual(self.sweep(self.lines()[-1]), 2)
                rows = json.loads(S.read(self.path("pr-loops.json")))["loops"]
                self.assertIn(rows[GH]["lane"], json.loads(S.read(self.path("roster.json"))))
                n = len(self.lines())
                self.find()
                self.assertEqual(len(self.lines()), n)

    def test_a_shared_pr_goes_to_the_live_goal_lane_that_names_it(self):
        """Issue #817 through the timer: the shared lane holds our PR, and a live worker lane whose own goal names it
        works on it. find-new moves the row to that lane (no loop lane starts); the control, with no such lane, leaves it."""
        row = {"key": BB, "as": "author", "lane": AUTHORED, "state": "waiting-on-us", "host": "bitbucket"}
        self.put("rework.goal.json", {"goal": "Rework %s so it passes review" % BB, "phases": [], "gates": {},
                                      "mustNot": [], "nextAction": "P1", "done": [], "openCalls": []})
        lane = {"cli": "codex", "role": "worker", "status": "live", "dir": self.state,
                "goalFile": self.path("rework.goal.json")}
        for named, owner in ((False, AUTHORED), (True, "rework-seven")):
            with self.subTest(named=named):
                self.put("pr-loops.json", {"loops": {BB: dict(row)}})
                self.put("pr-sweep/finder.json", {})
                roster = {AUTHORED: {"cli": "codex", "role": "worker", "status": "live", "dir": self.state}}
                if named:
                    roster["rework-seven"] = lane
                self.put("roster.json", roster)
                out = self.find().stdout
                rows = json.loads(S.read(self.path("pr-loops.json")))["loops"]
                self.assertEqual(rows[BB]["lane"], owner, out)
                self.assertNotIn("handoff", rows[BB])
                self.assertEqual(("OWNED %s lane=rework-seven" % BB) in out, named, out)
                self.assertNotIn(BB, " ".join(self.lines()), "the PR is never reported as one without a lane")
        self.assertNotIn("OWNED", self.find().stdout, "a second pass moves nothing")
        self.assertFalse(os.path.exists(self.path("stub.log")) and "launch" in S.read(self.path("stub.log")))

    def test_a_returned_pr_stays_with_the_shared_lane(self):
        """A return lasts through the timer: ROUTE hands the PR back while the goal lane that names it is still live, and
        no later find-new moves it to that lane again."""
        self.put("rework.goal.json", {"goal": "Rework %s so it passes review" % BB, "phases": [], "gates": {},
                                      "mustNot": [], "nextAction": "P1", "done": [], "openCalls": []})
        lane = {"cli": "codex", "role": "worker", "status": "live", "dir": self.state}
        shared = dict(lane, goalFile=self.path("pr-loops/%s.goal.json" % AUTHORED))
        self.put("roster.json", {AUTHORED: shared, "rework-seven": dict(lane, goalFile=self.path("rework.goal.json"))})
        self.put("pr-loops.json", {"loops": {BB: {"key": BB, "as": "author", "lane": AUTHORED,
                                                  "state": "waiting-on-us", "host": "bitbucket"}}})
        self.assertIn("OWNED %s lane=rework-seven" % BB, self.find().stdout)
        r = subprocess.run([S.FLEET, "pr-lanes", "return", BB], env=self.env(FLEET_ROLE="route", FLEET_NAME="ROUTE"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for n in range(3):
            with self.subTest(run=n):
                out = self.find().stdout
                row = json.loads(S.read(self.path("pr-loops.json")))["loops"][BB]
                self.assertEqual(row["lane"], AUTHORED, out)
                self.assertNotIn("handoff", row)
                self.assertNotIn("OWNED", out)

    def test_only_route_the_human_or_the_timer_runs_it(self):
        self.find(rc=1, FLEET_ROLE="worker", FLEET_NAME="w")
        self.assertEqual((self.calls(), self.lines()), ("", []))
        self.find(FLEET_ROLE="route", FLEET_NAME="ROUTE")
        self.assertEqual(len(self.lines()), 1)


class NoWatchJson(FinderBase):
    """Part of #505: a 1.0 fleet without watch.json. WATCH, which used to ask which repos to follow, is retired, so
    find-new asks instead: it searches gh's own account, reads no PR, and opens one DECIDE call. Only the human's
    accept writes the file and turns PR lanes on, so the next find-new looks for new PRs."""

    def setUp(self):
        super().setUp()
        os.unlink(self.path("watch.json"))
        # signed in: a bare `gh auth token` succeeds; empty, so callers that use its token still use gh's own account
        os.rename(self.path("bin/gh"), self.path("bin/gh-stub"))
        S.write_exe(self.path("bin/gh"),
                    '#!/bin/sh\n[ "$*" != "auth token" ] || exit 0\nexec "$(dirname "$0")/gh-stub" "$@"\n')

    def calls_to_decide(self):
        return [d for d in S.jsonl(self.path("decisions.jsonl")) if d.get("question")] \
            if os.path.exists(self.path("decisions.jsonl")) else []

    def answer(self, cid, text):
        code = ("import json, os, sys; sys.path.insert(0, %r); import fleet_mesh as m; "
                "print(m.call_tool('decision_answer', {'id': %r, 'answer': %r, "
                "'version': m.decision_version(m.get_decision(%r))}))" % (os.path.join(S.ROOT, "lib"), cid, text, cid))
        r = subprocess.run([sys.executable, "-c", code], env=self.env(FLEET_NAME="DECIDE", FLEET_ROLE="decide"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def test_it_asks_which_repos_to_follow_and_the_accept_writes_the_file(self):
        out = self.find().stdout
        self.assertIn("OK no watch.json; 1 repo(s) hold your open PRs: acme/widget.", out)
        asked = self.calls_to_decide()
        self.assertEqual([(d["from"], d["status"]) for d in asked], [("pr-finder", "open")])
        self.assertIn("+acme/widget", asked[0]["question"])
        self.assertIn("search(query", self.calls(), "it searched as gh's own account")
        self.assertNotIn("pullRequest(", self.calls(), "it read no PR")
        self.assertEqual([t for t in self.lines() if "PR-SWEEP" in t], [], "no PR-SWEEP line")
        self.assertFalse(os.path.exists(self.path("watch.json")))
        self.find()
        self.assertEqual(len(self.calls_to_decide()), 1, "one call at a time")
        r = subprocess.run([S.FLEET, "pr-lanes", "on"], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("watch.json doesn't exist", r.stdout + r.stderr)
        said = self.answer(asked[0]["id"], "a")
        self.assertIn("answered", said)
        self.assertIn("added acme/widget; watch.json made and PR lanes turned on", self.find().stdout)
        doc = json.loads(S.read(self.path("watch.json")))
        self.assertEqual(doc["prSweep"]["repos"], ["acme/widget"])
        self.assertEqual(doc["prSweep"]["lanes"], {"state": "on", "author": "shared", "reviewer": "dedicated",
                                                   "rebuildAfter": 5}, "the accept turned PR lanes on")
        self.assertTrue(json.loads(S.read(self.path("pr-loops.json")))["lanesUsed"], "the mark came with it")
        out = self.find().stdout
        self.assertNotIn("not on", out)
        self.assertNotIn("no watch.json", out)
        self.assertIn("1 reported", out, "the lanes-on path ran")
        self.assertEqual(len([t for t in self.lines() if t.startswith("PR-SWEEP")]), 1, self.lines())

    def test_a_fleet_that_used_lanes_and_lost_its_file_is_broken_not_asked(self):
        self.put("pr-loops.json", {"lanesUsed": True, "loops": {}})
        self.assertIn("broken", self.find(rc=1).stderr)
        self.assertEqual((self.calls(), self.calls_to_decide()), ("", []))
        r = subprocess.run([S.FLEET, "pr-loop", "repos", "accept", "acme/widget"], env=self.env(), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.path("watch.json")), "a new file would end the owner checks")

    def test_an_accept_that_cannot_turn_lanes_on_leaves_no_file_and_is_retried(self):
        self.find()
        cid = self.calls_to_decide()[0]["id"]
        with open(self.path("pr-loops.json"), "w") as f:
            f.write("{")
        self.answer(cid, "a")
        out = self.find(rc=1).stdout
        self.assertIn("repo ask failed", out)
        self.assertFalse(os.path.exists(self.path("watch.json")), "no watch.json without lanes")
        os.unlink(self.path("pr-loops.json"))
        self.find()
        doc = json.loads(S.read(self.path("watch.json")))
        self.assertEqual((doc["prSweep"]["repos"], doc["prSweep"]["lanes"]["state"]), (["acme/widget"], "on"))

    def test_a_first_accept_in_the_shell_says_it_turned_lanes_on(self):
        r = subprocess.run([S.FLEET, "pr-loop", "repos", "accept", "acme/widget"], env=self.env(), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK prSweep.repos: acme/widget; watch.json made and PR lanes turned on", r.stdout)
        self.assertEqual(json.loads(S.read(self.path("watch.json")))["prSweep"]["lanes"]["state"], "on")

    def assert_skipped(self, out, why):
        self.assertIn("OK no watch.json; skipped: %s" % why, out)
        self.assertEqual(self.calls_to_decide(), [])
        self.assertFalse(os.path.exists(self.path("watch.json")))

    def path_without_gh(self):
        """This box's PATH with every gh left out (a runner has one in /usr/bin): links to everything else."""
        os.unlink(self.path("bin/gh"))
        d = self.path("no-gh")
        os.makedirs(d)
        for p in os.environ.get("PATH", "").split(os.pathsep):
            if not os.path.isdir(p):
                continue
            for n in os.listdir(p):
                src, dst = os.path.join(p, n), os.path.join(d, n)
                if n != "gh" and not os.path.lexists(dst) and os.path.isfile(src) and os.access(src, os.X_OK):
                    os.symlink(src, dst)
        path = self.path("bin") + os.pathsep + d
        self.assertIsNone(shutil.which("gh", path=path), "gh is hidden")
        return path

    def test_a_box_without_gh_skips_and_exits_0(self):
        out = self.find(PATH=self.path_without_gh()).stdout
        self.assert_skipped(out, "gh is not installed")
        self.assertFalse(os.path.exists(self.path("gh.log")), "no gh ran")

    def signed_out_gh(self, said):
        S.write_exe(self.path("bin/gh"), "#!/bin/sh\n"
                    "if [ \"$*\" = 'auth token' ]; then echo 'no oauth token found for github.com' >&2; exit 1; fi\n"
                    "printf '%%s\\n' %s >&2\nexit 4\n" % " ".join("'%s'" % x for x in said))

    def test_gh_signed_out_skips_and_exits_0(self):
        self.signed_out_gh(["To get started with GitHub CLI, please run:  gh auth login",
                            "Alternatively, populate the GH_TOKEN environment variable with a GitHub API "
                            "authentication token."])
        self.assert_skipped(self.find().stdout, "gh is not signed in")

    def test_gh_signed_out_in_github_actions_skips_and_exits_0(self):
        self.signed_out_gh(["gh: To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment "
                            "variable. Example:", "  env:", "    GH_TOKEN: ${{ github.token }}"])
        self.assert_skipped(self.find(CI="true", GITHUB_ACTIONS="true").stdout, "gh is not signed in")

    def find_with_real_gh(self, hosts_yml=None, **kw):
        """find-new with the real gh (FLEET_TEST_GH, else the PATH's) and a gh config of its own, as on a CI runner."""
        # a lane's PATH starts with the fleet's gh shim (lib/pr-shim): that is no real gh, so skip it (issue #617)
        path = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep)
                               if os.path.basename(os.path.realpath(d)) != "pr-shim")
        real = os.environ.get("FLEET_TEST_GH") or shutil.which("gh", path=path)
        if not real:
            self.skipTest("no gh on this PATH")
        os.unlink(self.path("bin/gh"))
        os.symlink(real, self.path("bin/gh"))
        os.makedirs(self.path("gh-config"))
        if hosts_yml is not None:
            with open(self.path("gh-config/hosts.yml"), "w") as f:
                f.write(hosts_yml)
        env = self.env(GH_CONFIG_DIR=self.path("gh-config"), CI="true", GITHUB_ACTIONS="true")
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST"):
            env.pop(k, None)
        env.update(kw)
        return subprocess.run([S.FLEET, "pr-loop", "find-new"], env=env, capture_output=True, text=True, timeout=60)

    def test_a_real_signed_out_gh_skips_as_on_a_ci_runner(self):
        r = self.find_with_real_gh()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_skipped(r.stdout, "gh is not signed in")

    def test_a_real_gh_with_a_broken_hosts_yml_fails_and_says_why(self):
        # GH_TOKEN is set, so only the config is wrong; gh stops before it would use the token
        r = self.find_with_real_gh("github.com: [\n", GH_TOKEN="tok-example")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("skipped", r.stdout)
        self.assertIn("FAIL no watch.json; could not look for repos to offer", r.stdout)
        self.assertIn("invalid", r.stdout)

    def test_a_gh_that_cannot_load_its_config_fails_and_exits_1(self):
        S.write_exe(self.path("bin/gh"), "#!/bin/sh\n"
                    "echo 'warning: failed to load config: open /nope/config.yml: permission denied' >&2\n"
                    "echo 'failed to create root command: failed to read configuration' >&2\nexit 1\n")
        out = self.find(rc=1).stdout
        self.assertNotIn("skipped", out)
        self.assertIn("FAIL no watch.json; could not look for repos to offer", out)
        self.assertIn("failed to create root command", out)

    def test_a_search_that_fails_says_so_and_exits_1(self):
        S.write_exe(self.path("bin/gh"), "#!/bin/sh\n[ \"$*\" != 'auth token' ] || exit 0\n"
                    "echo 'HTTP 502: Bad Gateway (https://api.github.com/graphql)' >&2\nexit 1\n")
        out = self.find(rc=1).stdout
        self.assertIn("FAIL no watch.json; could not look for repos to offer", out)
        self.assertEqual(self.calls_to_decide(), [])
        self.assertFalse(os.path.exists(self.path("watch.json")))


class SweepAndAdopt(Box, unittest.TestCase):
    """A PR that WATCH held: ROUTE's sweep of the reported file and `fleet pr-lanes adopt --apply`, in any order."""

    def held_by_watch(self):
        self.start(ONE)
        self.put("roster.json", {"WATCH": {"cli": "codex", "role": "watch", "session_id": "w", "dir": str(self.work),
                                           "status": "parked"}})
        self.put("desks-off.json", {"WATCH": {"by": "fleet update", "retired": True, "prior": None}})
        self.edit_row(lane="WATCH", calls=["Q7"], notes=[{"at": "2026-11-30T10:00:00Z", "lane": "WATCH", "text": "known flake"}])
        self.decision("Q7", "WATCH", attachments=["the drafted reply"])
        self.on()
        (self.state / "fake.log").write_text("")
        (self.state / "found.jsonl").write_text(json.dumps(snapshot(ONE, build="failing")) + "\n")

    SWEEP = ("pr-loop", "sweep")
    ADOPT = ("pr-lanes", "adopt", "--apply")

    def args(self, cmd):
        return cmd + ((str(self.state / "found.jsonl"), "--cli", "codex", "--dir", str(self.work)) if cmd == self.SWEEP else ())

    def whole(self):
        self.assertEqual(self.launched(), [AUTHORED], "one lane, started once")
        self.assertEqual(self.owner(), AUTHORED)
        row = self.row()
        self.assertNotIn("handoff", row)
        self.assertEqual((row["calls"], [n["text"] for n in row["notes"]]), (["Q7"], ["known flake"]))
        call = json.loads(self.lines("decisions.jsonl")[-1])
        self.assertEqual((call["id"], call["status"], call["attachments"]), ("Q7", "open", ["the drafted reply"]))
        brief = self.lanes("brief", ONE, lane=AUTHORED).stdout
        self.assertIn("Q7", brief)
        self.assertIn("known flake", brief)

    def test_one_after_the_other(self):
        for first, second in ((self.SWEEP, self.ADOPT), (self.ADOPT, self.SWEEP), (self.SWEEP, self.SWEEP)):
            with self.subTest(first=first[1], second=second[1]):
                self.held_by_watch()
                for cmd in (first, second):
                    self.run_fleet(*self.args(cmd), env=self.as_route())
                self.whole()
                self.put("pr-loops.json", {"loops": {}})
                cfg = self.get("watch.json")
                del cfg["prSweep"]["lanes"]
                self.put("watch.json", cfg)

    def at_once(self, first, second):
        """SECOND runs while FIRST is in the middle of the launch. Whatever SECOND says, `sync` then finds it whole."""
        (self.state / "launch-wait").touch()
        p = self.spawn(*self.args(first), env=self.as_route())
        self.wait_for(self.state / "launch-ready")
        self.run_fleet(*self.args(second), env=self.as_route(), rc=None)
        (self.state / "launch-wait").unlink()
        out, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 0, out + err)
        self.lanes("sync", env=self.as_route())

    def test_adopt_during_a_sweep(self):
        self.held_by_watch()
        self.at_once(self.SWEEP, self.ADOPT)
        self.whole()

    def test_sweep_during_an_adopt(self):
        self.held_by_watch()
        self.at_once(self.ADOPT, self.SWEEP)
        self.whole()

    def test_a_repeat_during_the_first_sweep_of_a_new_pr(self):
        self.on()
        (self.state / "found.jsonl").write_text(json.dumps(snapshot(ONE, build="failing")) + "\n")
        self.at_once(self.SWEEP, self.SWEEP)
        self.assertEqual((self.launched(), self.owner()), ([AUTHORED], AUTHORED))


if __name__ == "__main__":
    unittest.main()
