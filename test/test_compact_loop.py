#!/usr/bin/env python3
"""Issue #975: a lane that compacts again and again with no progress is stopped, marked stalled and reported, once, to
ROUTE and DECIDE by fleet tick (and its 2-minute job, tick --hooks-only). A lane that compacts and keeps working is not."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from compact_loop_box import (POINT, REREAD, Box, agy_rows, claude_rows, codex_rows, jsonl, kiro_rows, oc_session,
                              oc_step, oc_summary, oc_user, varied)  # noqa: E402

WORD = "COMPACT-LOOP"


class CompactLoop(unittest.TestCase):
    def setUp(self):
        self.b = Box()
        self.addCleanup(self.b.close)

    def tick(self, *args, **env):
        rc, out = self.b.run("tick", *args, **env)
        self.assertEqual(rc, 0, out)
        return out

    def told(self, name):
        return [[x for x in self.b.inbox(who, WORD) if name in x] for who in ("ROUTE", "DECIDE")]

    def assert_quiet(self, name, out):
        self.assertEqual(self.told(name), [[], []])
        self.assertNotIn(WORD, out)
        self.assertFalse(self.b.roster()[name].get("stalled"))

    # ---- OpenCode: stopped and told
    def test_loop_is_stopped_marked_and_told_once(self):
        sid = self.b.oc_lane("loopy", oc_session([REREAD] * 3))
        out = self.tick()
        route, decide = self.told("loopy")
        self.assertEqual((len(route), len(decide)), (1, 1), out)
        for text in (route[0], decide[0]):
            self.assertIn("3 compactions", text)
            self.assertIn("50,000", text)
            self.assertIn("{:,}".format(POINT), text)
            self.assertIn("goal loop stopped", text)
            self.assertNotIn("\n", text)
        self.assertIn("WARN " + WORD, out)
        self.assertEqual(self.b.oc.halted(sid), ["command", "abort"])
        st = self.b.roster()["loopy"]["stalled"]
        self.assertEqual((st["compactions"], st["context"], st["limit"], st["stopped"]), (3, 50000, POINT, True))
        self.tick()
        self.assertEqual([len(x) for x in self.told("loopy")], [1, 1])
        self.assertEqual(self.b.oc.halted(sid), ["command", "abort"])

    def test_the_two_minute_job_catches_it_too(self):
        sid = self.b.oc_lane("hooky", oc_session([REREAD] * 4))
        out = self.tick("--hooks-only")
        self.assertEqual([len(x) for x in self.told("hooky")], [1, 1], out)
        self.assertEqual(self.b.oc.halted(sid), ["command", "abort"])

    def test_a_halt_the_plugin_ignores_is_not_called_stopped(self):
        self.b.oc_lane("deaf", oc_session([REREAD] * 3), halts=False)
        out = self.tick()
        route, decide = self.told("deaf")
        self.assertEqual((len(route), len(decide)), (1, 1), out)
        self.assertIn("NOT stopped", route[0])
        self.assertIs(self.b.roster()["deaf"]["stalled"]["stopped"], False)

    def test_first_request_over_the_compaction_point_is_stopped_at_once(self):
        sid = self.b.oc_lane("fat", [oc_user(), oc_step(98400)])
        out = self.tick()
        route, decide = self.told("fat")
        self.assertEqual((len(route), len(decide)), (1, 1), out)
        self.assertIn("first request", route[0])
        self.assertIn("98,400", route[0])
        self.assertIn("{:,}".format(POINT), route[0])
        self.assertEqual(self.b.oc.halted(sid), ["command", "abort"])

    # ---- controls: these must never trip
    def test_healthy_lane_that_compacts_and_works_never_trips(self):
        sid = self.b.oc_lane("healthy", oc_session([varied(i) for i in range(8)]))
        for _ in range(2):
            out = self.tick()
        self.assert_quiet("healthy", out)
        self.assertEqual(self.b.oc.halted(sid), [])

    def test_two_compactions_do_not_trip(self):
        self.b.oc_lane("two", oc_session([REREAD] * 2))
        self.assert_quiet("two", self.tick())

    def test_work_after_the_last_compaction_resets(self):
        self.b.oc_lane("woke", oc_session([REREAD] * 3) + [oc_step(40000, varied(1))])
        self.assert_quiet("woke", self.tick())

    def test_a_huge_pasted_prompt_is_not_a_fixed_first_request(self):
        self.b.oc_lane("paste", [oc_user("x" * 240000), oc_step(70000)])
        self.assert_quiet("paste", self.tick())

    def test_first_request_fine_when_opencode_does_not_compact(self):
        self.b.oc.config = {"compaction": {"auto": False}}
        self.b.oc_lane("noauto", [oc_user(), oc_step(60000)])
        self.assert_quiet("noauto", self.tick())

    def test_compactions_before_the_last_reopen_do_not_count(self):
        old = time.time() - 7200
        self.b.oc_lane("back", oc_session([REREAD] * 5, at=old),
                       resumedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(old + 3600)))
        self.assert_quiet("back", self.tick())

    def test_desks_and_parked_lanes_are_left_alone(self):
        self.b.oc_lane("INBOX", oc_session([REREAD] * 4), role="inbox")
        self.b.oc_lane("slept", oc_session([REREAD] * 4), status="parked")
        out = self.tick()
        self.assert_quiet("INBOX", out)
        self.assert_quiet("slept", out)

    def test_readonly_tick_touches_nothing(self):
        sid = self.b.oc_lane("ro", oc_session([REREAD] * 3))
        self.assert_quiet("ro", self.tick(FLEET_TICK_READONLY="1"))
        self.assertEqual(self.b.oc.halted(sid), [])

    # ---- the life of the mark
    def test_progress_clears_the_mark_and_a_new_loop_tells_again(self):
        sid = self.b.oc_lane("life", oc_session([REREAD] * 3))
        self.tick()
        self.assertTrue(self.b.roster()["life"].get("stalled"))
        msgs = self.b.oc.sessions[sid]["messages"]
        msgs.append(oc_step(40000, varied(1)))
        self.b.oc.goal(sid)
        self.tick()
        self.assertFalse(self.b.roster()["life"].get("stalled"))
        for _ in range(4):
            msgs += [oc_step(50000, REREAD), oc_summary()]
        self.tick()
        self.assertEqual([len(x) for x in self.told("life")], [2, 2])

    def test_the_count_is_a_setting(self):
        with open(self.b.roles, "w") as fh:
            fh.write("[compact_loop]\nlimit = 5\n")
        sid = self.b.oc_lane("set5", oc_session([REREAD] * 4))
        self.assert_quiet("set5", self.tick())
        self.b.oc.sessions[sid]["messages"] += [oc_step(50000, REREAD), oc_summary()]
        self.tick()
        self.assertEqual([len(x) for x in self.told("set5")], [1, 1])

    def test_limit_zero_turns_it_off(self):
        with open(self.b.roles, "w") as fh:
            fh.write("[compact_loop]\nlimit = 0\n")
        self.b.oc_lane("off", oc_session([REREAD] * 6))
        self.assert_quiet("off", self.tick())

    # ---- the other CLIs: told, not stopped
    def put(self, cli, name, cycles):
        e, at = self.b.env, time.time()
        sid = "00000000-0000-4000-8000-%012d" % (abs(hash(name)) % 10 ** 12)
        if cli == "claude":
            jsonl(os.path.join(e["FLEET_CLAUDE_HOME"], "projects", "p", sid + ".jsonl"), claude_rows(cycles, at))
        elif cli == "codex":
            jsonl(os.path.join(e["CODEX_HOME"], "sessions", "2026", "12", "19", "rollout-1-%s.jsonl" % sid),
                  codex_rows(cycles, at))
        elif cli == "kiro":
            jsonl(os.path.join(e["KIRO_HOME"], "sessions", "h", sid, "messages.jsonl"), kiro_rows(cycles, at))
        else:
            jsonl(os.path.join(e["FLEET_AGY_HOME"], "antigravity-cli", "brain", sid, ".system_generated", "logs",
                               "transcript_full.jsonl"), agy_rows(cycles, at))
        self.b.lane(name, cli, sid)

    def test_other_clis_are_told_and_said_not_stopped(self):
        clis = ("claude", "codex", "kiro", "agy")
        for c in clis:
            self.put(c, c + "-loop", [REREAD[:1]] * 4)
            self.put(c, c + "-fine", [varied(i) for i in range(6)])
        out = self.tick()
        for c in clis:
            with self.subTest(cli=c):
                route, decide = self.told(c + "-loop")
                self.assertEqual((len(route), len(decide)), (1, 1), out)
                self.assertIn("NOT stopped", route[0])
                self.assert_quiet(c + "-fine", "")
        self.assertIn("190,000", self.told("codex-loop")[0][0])
        self.assertIn("200,000", self.told("codex-loop")[0][0])
        self.assertIn("limit unknown", self.told("claude-loop")[0][0])


if __name__ == "__main__":
    unittest.main()
