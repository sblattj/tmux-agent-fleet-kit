#!/usr/bin/env python3
"""The undo brings the old desks back. See migration_rehearsal/cases.py."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migration_rehearsal import cases  # noqa: E402


class Undo(cases.Rehearsal):
    def test_a_undo(self):
        self.undone()
        self.verdict()


if __name__ == "__main__":
    unittest.main(verbosity=2)
