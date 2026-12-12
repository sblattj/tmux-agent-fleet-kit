#!/usr/bin/env python3
"""#626: the dry run has to list the adaptive desk layout change, the way the apply does."""

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_migration_engine as engine  # noqa: E402


class DryRunLayout(engine.Case):
    modules = ("fleet_migration_settings",)

    def setUp(self):
        super().setUp()
        # A fleet that does have its own session, so the layout step is reachable at all.
        for patch in (mock.patch.object(engine.core, "own_session", lambda ctx: "=fleet"),
                      mock.patch.object(engine.core.Ctx, "tmux", lambda self, *argv: "")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_dry_run_of_a_finished_fleet_lists_the_layout_change(self):
        self.run_it()  # the 1.0 move, complete: nothing is pending any more
        said = self.run_it(dry_run=True)
        self.assertEqual(said, "migration: adaptive desk layout on (fleet desks layout disable turns it off)\n")

    def test_the_layout_line_is_said_once(self):
        self.run_it()
        self.assertEqual(self.run_it(dry_run=True).count("adaptive desk layout"), 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
