#!/usr/bin/env python3
"""Issue #982: a lane that makes the same tool call with the same result 4 times or more in a row, with no file changed,
gets ROUTE and DECIDE one REPEAT-LOOP line each from fleet tick (and its 2-minute job). The lane is never stopped. Polling
with a changing result, a lane that waits, and a lane whose files change are left alone."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from compact_loop_box import Box, agy_rows, claude_rows, codex_rows, jsonl, kiro_rows, oc_step, oc_user  # noqa: E402

WORD = "REPEAT-LOOP"


def listing(minute, size=14202):
    """`ls -la` of the lane's directory: the `..` line is the parent's clock and moves by itself."""
    return ("total 48\ndrwxr-xr-x@    6 u  g     192 Dec 19 10:38 .\ndrwxrwxrwt  %d root g  167424 Dec 19 10:%02d ..\n"
            "-rw-r--r--@    1 u  g  %d Dec 19 10:41 out.html\n---\n 493 out.html\n" % (5232 + minute, minute, size))


def check(i, out=None, cmd="ls -la work; wc -l work/out.html", ok=True):
    return ("bash", {"command": cmd}, out or listing(i), ok)


class RepeatLoop(unittest.TestCase):
    def setUp(self):
        self.b = Box()
        self.addCleanup(self.b.close)

    def tick(self, *args):
        rc, out = self.b.run("tick", *args)
        self.assertEqual(rc, 0, out)
        return out

    def told(self, name):
        return [[x for x in self.b.inbox(who, WORD) if " %s:" % name in x] for who in ("ROUTE", "DECIDE")]

    def lane(self, name, calls, **extra):
        """One call a step, 20 s apart, the last one just now."""
        now = time.time()
        steps = [oc_step(19000, [c], now - 20 * (len(calls) - i)) for i, c in enumerate(calls)]
        return self.b.oc_lane(name, [oc_user(at=now - 900)] + steps, **extra)

    def add(self, sid, *calls):
        self.b.oc.sessions[sid]["messages"] += [oc_step(19000, [c]) for c in calls]

    def assert_quiet(self, name, out=""):
        self.assertEqual(self.told(name), [[], []], out)
        self.assertNotIn(WORD, out)

    def test_the_same_check_again_and_again_is_told_once_and_not_stopped(self):
        sid = self.lane("again", [check(i) for i in range(6)])
        out = self.tick()
        self.assertIn("WARN " + WORD, out)
        route, decide = self.told("again")
        self.assertEqual((len(route), len(decide)), (1, 1), out)
        for text in (route[0], decide[0]):
            self.assertIn("same bash call 6 times in a row", text)
            self.assertIn("NOT stopped", text)
            self.assertNotIn("\n", text)
            self.assertNotIn("out.html", text)  # never what the lane ran
        self.assertEqual(self.b.oc.halted(sid), [])
        self.assertFalse(self.b.roster()["again"].get("stalled"))
        self.add(sid, check(7), check(8))
        self.tick()
        self.assertEqual([len(x) for x in self.told("again")], [1, 1])

    def test_the_two_minute_job_catches_it_at_four(self):
        self.lane("four", [check(i) for i in range(4)])
        out = self.tick("--hooks-only")
        self.assertEqual([len(x) for x in self.told("four")], [1, 1], out)

    def test_the_same_failing_call_counts(self):
        self.lane("fails", [check(i, "no such file", ok=False) for i in range(4)])
        out = self.tick()
        self.assertEqual([len(x) for x in self.told("fails")], [1, 1], out)

    def test_three_do_not_trip(self):
        self.lane("three", [check(i) for i in range(3)])
        self.assert_quiet("three", self.tick())

    # ---- controls
    def test_polling_with_a_changing_result_never_trips(self):
        self.lane("poll", [check(0, listing(0, 14000 + i)) for i in range(9)])
        self.assert_quiet("poll", self.tick())

    def test_a_lane_that_waits_never_trips(self):
        waits = {"inbox": ("fleet_peer_inbox", {}, "no unread messages", True),
                 "goalwait": check(0, "WAIT R1", "fleet-goal wait g.json --on ROUTE --reason GO"),
                 "sleeps": check(0, "still running", "sleep 40; cat status"),
                 "emptykeys": ("write_stdin", {"session_id": 7, "chars": ""}, "", True)}
        for name, call in waits.items():
            self.lane(name, [call] * 8)
        sid = self.lane("blocks", [check(0, "pending", "ci-poll")] * 8)  # the waiting is inside the call
        for m in self.b.oc.sessions[sid]["messages"][1:]:
            end = m["info"]["time"]["created"]
            m["parts"][0]["state"]["time"] = {"start": end - 51000, "end": end}
        waits["blocks"] = None
        self.lane("typed", [("write_stdin", {"session_id": 7, "chars": "ls\n"}, "a", True)] * 8)  # control: not a wait
        out = self.tick()
        for name in waits:
            with self.subTest(name):
                self.assertEqual(self.told(name), [[], []], out)
        self.assertEqual([len(x) for x in self.told("typed")], [1, 1], out)

    def test_a_goal_that_is_stopped_never_trips(self):
        sid = self.lane("paused", [check(i) for i in range(6)])
        self.b.oc.goal(sid, stopped=True)
        self.assert_quiet("paused", self.tick())

    def test_a_file_change_in_between_never_trips(self):
        os.makedirs(os.path.join(self.b.work, "src"))
        with open(os.path.join(self.b.work, "src", "new.txt"), "w") as fh:
            fh.write("x")
        self.lane("writes", [check(i) for i in range(6)])
        self.assert_quiet("writes", self.tick())

    def test_another_call_in_between_starts_the_count_again(self):
        self.lane("mixed", [check(0), check(1), check(2), ("read", {"filePath": "a"}, "a", True), check(4), check(5)])
        self.assert_quiet("mixed", self.tick())

    def test_an_old_run_and_one_before_the_reopen_do_not_trip(self):
        now = time.time()
        self.b.oc_lane("old", [oc_user()] + [oc_step(19000, [check(i)], now - 3000 + i) for i in range(6)])
        self.lane("reopened", [check(i) for i in range(6)],
                  resumedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30)))
        out = self.tick()
        self.assert_quiet("old", out)
        self.assert_quiet("reopened", out)

    def test_repeats_zero_turns_it_off_and_limit_zero_does_not(self):
        with open(self.b.roles, "w") as fh:
            fh.write("[compact_loop]\nrepeats = 0\n")
        self.lane("off", [check(i) for i in range(6)])
        self.assert_quiet("off", self.tick())
        with open(self.b.roles, "w") as fh:
            fh.write("[compact_loop]\nlimit = 0\n")
        out = self.tick()
        self.assertEqual([len(x) for x in self.told("off")], [1, 1], out)

    def test_the_other_clis(self):
        e, now = self.b.env, time.time()
        where = {"claude": (claude_rows, "FLEET_CLAUDE_HOME", ("projects", "p", "%s.jsonl")),
                 "codex": (codex_rows, "CODEX_HOME", ("sessions", "2026", "12", "19", "rollout-1-%s.jsonl")),
                 "kiro": (kiro_rows, "KIRO_HOME", ("sessions", "h", "%s", "messages.jsonl")),
                 "agy": (agy_rows, "FLEET_AGY_HOME", ("antigravity-cli", "brain", "%s", ".system_generated", "logs",
                                                      "transcript_full.jsonl"))}
        n = 0
        for cli, (rows, home, path) in where.items():
            for kind, calls in (("same", [check(i) for i in range(5)]),
                                ("poll", [check(0, "step %d" % i) for i in range(5)])):
                n += 1
                sid = "00000000-0000-4000-8000-%012d" % n
                jsonl(os.path.join(e[home], *[p.replace("%s", sid) for p in path]), rows([calls], now))
                self.b.lane("%s-%s" % (cli, kind), cli, sid)
        out = self.tick()
        for cli in where:
            with self.subTest(cli):
                self.assertEqual([len(x) for x in self.told(cli + "-same")], [1, 1], out)
                self.assertEqual(self.told(cli + "-poll"), [[], []], out)


if __name__ == "__main__":
    unittest.main()
