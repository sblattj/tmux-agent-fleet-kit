#!/usr/bin/env python3
"""#626: `fleet update --dry-run` lists every step the real update runs, the adaptive desk layout step included, and the
real update counts the steps it ran, not every row its backup ever held. In this process, on the engine's scratch fleet."""
import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_migration_engine as engine  # noqa: E402
from test_migration_engine import core  # noqa: E402

BACKUP = "migration: save a private backup before changing fleet settings or state"


def steps(said):
    """The unit lines of a dry run: every migration line but the backup line and the layout line at the end."""
    return [line for line in said.splitlines()
            if line.startswith("migration: ") and line != BACKUP and not line.startswith("migration: at the end: ")]


def ran(said):
    found = re.search(r"migration: finished, (\d+) steps?", said)
    return int(found.group(1)) if found else None


class DryRunPlan(engine.Case):
    def later_entry(self):
        """A release after the 1.0 move that adds one entry with one unit, like rc.4's inbox_units."""
        def second(ctx):
            return [core.FileUnit.change(ctx, "second", "write the second file", "state", "second.json",
                                         core.json_snapshot({}))]
        self.fixture_module("fleet_migration_later", second_units=second)
        return mock.patch.object(core, "UNIT_MODULES", (*self.modules, "fleet_migration_later:second_units"))

    def test_the_dry_run_lists_as_many_steps_as_the_update_runs(self):
        first = self.run_it()
        self.assertGreater(len(core.Journal(core.Roots()).rows), 1, first)  # earlier rows the later count must leave out
        with self.later_entry():
            dry = self.run_it("v1.0.0", dry_run=True)
            said = self.run_it("v1.0.0")
        self.assertEqual(steps(dry), ["migration: write the second file"], dry)
        self.assertEqual(ran(said), len(steps(dry)), f"dry run:\n{dry}\nupdate:\n{said}")

    def test_the_first_move_counts_every_step_it_lists(self):  # the control: equal before #626 too
        dry = self.run_it(dry_run=True)
        said = self.run_it()
        self.assertTrue(steps(dry), dry)
        self.assertEqual(ran(said), len(steps(dry)), f"dry run:\n{dry}\nupdate:\n{said}")
        self.assertEqual([row["label"] for row in core.Journal(core.Roots()).rows],
                         [line.removeprefix("migration: ") for line in steps(dry)])

    def both(self, value):
        """The dry run, then the real update with `fleet desks layout enable` answered by a fake, on a later release that
        has nothing to migrate, with this fleet's session holding @fleet-desk-layout VALUE."""
        self.run_it()
        engine.LayoutGuard.own_session(self, value)
        asked = []

        def fleet(ctx, *argv, timeout=60, reads=False):
            asked.append(argv)
            return 0, "", ""
        with mock.patch.object(core, "layout_on", engine.LAYOUT_ON), mock.patch.object(core.Ctx, "fleet", fleet), \
                redirect_stderr(io.StringIO()) as err:
            dry = self.run_it("v1.0.0", dry_run=True)
            dry_asked = list(asked)
            said = self.run_it("v1.0.0")
        self.assertEqual((dry_asked, err.getvalue()), ([], ""), "the dry run changed the layout or warned")
        return dry, said, asked

    def test_the_dry_run_says_the_update_turns_the_layout_on(self):
        dry, said, asked = self.both("1")
        self.assertIn("migration: adaptive desk layout on", said)
        self.assertEqual(asked, [("desks", "layout", "enable")])
        self.assertIn("migration: at the end: turn on the adaptive desk layout", dry)

    def test_the_dry_run_says_a_layout_turned_off_stays_off(self):
        dry, said, asked = self.both("0")
        self.assertIn("migration: adaptive desk layout left off", said)
        self.assertEqual(asked, [engine.KEEP_DIVIDER])
        self.assertIn("migration: at the end: adaptive desk layout left off", dry)
        self.assertNotIn("turn on", dry)

    def test_no_fleet_session_no_layout_line(self):  # the control: apply says nothing then, and neither does the dry run
        self.run_it()
        with mock.patch.object(core, "layout_on", engine.LAYOUT_ON):
            self.assertEqual((self.run_it("v1.0.0", dry_run=True), self.run_it("v1.0.0")), ("", ""))

    def test_a_layout_it_cannot_read_does_not_fail_the_preview(self):
        self.run_it()
        engine.LayoutGuard.own_session(self, "1")
        with mock.patch.object(core, "own_session", side_effect=core.Refusal("tmux did not answer")):
            dry = self.run_it("v1.0.0", dry_run=True)
        self.assertIn("migration: at the end: the adaptive desk layout step, which can't tell now what it will do "
                      "(tmux did not answer)", dry)


if __name__ == "__main__":
    unittest.main(verbosity=2)
