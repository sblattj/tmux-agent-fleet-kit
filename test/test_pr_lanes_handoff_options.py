#!/usr/bin/env python3
"""A start or a sweep that finishes an unfinished handoff uses the options it was given (issue #1157), through the real
`fleet` command on scratch state."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pr_lanes_box import AUTHORED, Box, ONE, snapshot  # noqa: E402


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


class Options(Box, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.other = self.root / "other"
        self.other.mkdir()
        self.broken = self.state / "launch-fail"

    def start_with(self, *args, key=ONE, rc=0, verb="start"):
        # a sweep passes over a PR that needs nothing
        self.put("snap.json", snapshot(key, build="failing") if verb == "sweep" else snapshot(key))
        what = (key, self.state / "snap.json", "--as", "author") if verb == "start" else (self.state / "snap.json",)
        return self.run_fleet("pr-loop", verb, *what, *args, rc=rc)

    def gone(self, key=ONE):
        """The PR's lane is gone from the roster, as after a cleanup."""
        lane, roster = self.owner(key), self.get("roster.json")
        del roster[lane]
        self.put("roster.json", roster)
        return lane

    def stuck(self):
        """The state of the issue: the PR belongs to a lane of its own that is gone, and starting it failed."""
        self.on(author="dedicated")
        self.start_with("--cli", "claude", "--dir", self.work)
        lane = self.gone()
        self.broken.write_text("FAIL no such model")
        self.start_with("--cli", "claude", rc=None)
        h = self.row()["handoff"]
        self.assertEqual((h["step"], h["tries"], self.row()["cli"]), ("moved", 1, "claude"))
        return lane

    def last(self):
        return self.launches()[-1]["args"]

    def test_a_start_gives_the_unfinished_handoff_its_options(self):
        lane = self.stuck()
        self.broken.unlink()
        before = len(self.launches())
        self.start_with("--cli", "codex", "--dir", self.other, "--no-proof", "--yes", "--tools", "base,web")
        args = self.last()
        self.assertEqual(len(self.launches()), before + 1)
        self.assertEqual((args[-3], option(args, "--cli"), option(args, "--dir"), option(args, "--tools")),
                         (lane, "codex", str(self.other), "base,web"))
        self.assertIn("--no-proof", args)
        self.assertIn("--yes", args)
        row = self.row()
        self.assertNotIn("handoff", row)
        self.assertEqual((row["lane"], row["cli"], row["tools"]), (lane, "codex", ["base", "web"]))

    def test_control_without_the_handoff_the_same_options_arrive(self):
        self.stuck()
        self.broken.unlink()
        doc = self.get("pr-loops.json")
        del doc["loops"][ONE]["handoff"]
        self.put("pr-loops.json", doc)
        self.start_with("--cli", "codex", "--dir", self.other)
        self.assertEqual((option(self.last(), "--cli"), option(self.last(), "--dir")), ("codex", str(self.other)))

    def test_a_sweep_gives_them_too(self):
        self.stuck()
        self.broken.unlink()
        self.start_with("--cli", "codex", "--dir", self.other, "--tools", "base", verb="sweep")
        args = self.last()
        self.assertEqual((option(args, "--cli"), option(args, "--dir"), option(args, "--tools")),
                         ("codex", str(self.other), "base"))
        self.assertEqual(self.row()["cli"], "codex")

    def test_what_was_not_given_comes_from_the_row(self):
        self.stuck()
        self.broken.unlink()
        self.start_with()
        self.assertEqual(option(self.last(), "--cli"), "claude")
        self.assertIsNone(option(self.last(), "--tools"))
        self.assertEqual(self.row()["cli"], "claude")

    def test_the_default_of_a_sweep_is_no_option(self):
        self.on(author="dedicated")
        self.start_with("--cli", "codex")
        self.gone()
        self.broken.write_text("FAIL no such model")
        self.start_with(rc=None)
        self.broken.unlink()
        self.assertNotIn("not used", self.start_with(verb="sweep").stdout)
        self.assertEqual((option(self.last(), "--cli"), self.row()["cli"]), ("codex", "codex"))

    def test_the_cli_that_worked_is_used_the_next_time(self):
        self.stuck()
        self.broken.unlink()
        self.start_with("--cli", "codex")
        self.gone()
        self.broken.write_text("FAIL again")
        self.start_with("--cli", "claude", rc=None)
        self.assertEqual(self.row()["cli"], "codex", "a CLI that failed isn't kept")
        self.broken.unlink()
        self.lanes("sync", env=self.as_route())
        self.assertEqual(option(self.last(), "--cli"), "codex")

    def test_a_failed_try_keeps_the_answer_for_the_next_one_and_not_the_cli(self):
        self.stuck()
        self.start_with("--cli", "codex", "--tools", "base,web", rc=None)
        row = self.row()
        self.assertEqual((row["cli"], row["tools"], row["handoff"]["tries"]), ("claude", ["base", "web"], 2))
        self.broken.unlink()
        self.lanes("sync", env=self.as_route())
        self.assertEqual((option(self.last(), "--cli"), option(self.last(), "--tools")), ("claude", "base,web"))

    def test_a_handoff_before_its_flip_takes_them_too(self):
        self.on()
        self.start_with("--cli", "claude", "--dir", self.work)
        self.failing()
        self.broken.write_text("FAIL no such model")
        self.dedicate(rc=75)
        self.assertEqual(self.row()["handoff"]["step"], "begun")
        self.broken.unlink()
        self.start_with("--cli", "codex", "--dir", self.other, "--tools", "base")
        args = self.last()
        self.assertEqual((option(args, "--cli"), option(args, "--dir"), option(args, "--tools")),
                         ("codex", str(self.other), "base"))
        self.assertNotEqual(self.owner(), AUTHORED)
        self.assertEqual((self.row()["cli"], self.row()["tools"]), ("codex", ["base"]))

    def test_options_that_reach_no_launch_are_said(self):
        self.stuck()
        self.broken.unlink()
        # its lane runs meanwhile, so the handoff only has the wake left
        lane = self.owner()
        roster = self.get("roster.json")
        roster[lane] = {"name": lane, "cli": "codex", "role": "worker", "status": "live", "session_id": "s",
                        "goalFile": str(self.state / "pr-loops" / (lane + ".goal.json"))}
        self.put("roster.json", roster)
        before = len(self.launches())
        p = self.start_with("--cli", "claude", "--dir", self.other, "--tools", "base")
        self.assertEqual(len(self.launches()), before)
        note = [ln for ln in p.stdout.splitlines() if ln.startswith("note ")]
        self.assertEqual(len(note), 1, p.stdout)
        for word in (lane, "--cli", "--dir", "--tools", "not used"):
            self.assertIn(word, note[0])
        self.assertNotIn("--yes", note[0], "only what was given")
        self.assertNotIn("tools", self.row(), "the lane runs without that answer")

    def test_no_note_without_options(self):
        self.stuck()
        self.broken.unlink()
        self.assertNotIn("not used", self.start_with().stdout)

    def test_sync_has_none_to_give(self):
        self.stuck()
        self.broken.unlink()
        self.lanes("sync", env=self.as_route())
        args = self.last()
        self.assertEqual(option(args, "--cli"), "claude")
        self.assertNotIn("--yes", args)

    def test_a_shared_lane_never_gets_the_answer_of_one_pr(self):
        self.on()
        self.start_with("--cli", "claude", "--dir", self.work)
        self.gone()
        self.broken.write_text("FAIL no such model")
        self.start_with("--cli", "claude", rc=None)
        self.broken.unlink()
        p = self.start_with("--cli", "codex", "--tools", "base")
        self.assertIn("shared lane", p.stdout)
        self.assertEqual((self.last()[-3], option(self.last(), "--cli"), option(self.last(), "--tools")),
                         (AUTHORED, "codex", None))


if __name__ == "__main__":
    unittest.main()
