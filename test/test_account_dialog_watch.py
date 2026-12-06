#!/usr/bin/env python3
"""Issue #374: the account-dialog watcher takes more than one kind of stopped lane (WATCHES): it runs while any row is
on, the first row that does something ends a lane's round, and a row that raises does not stop the others.
No tmux: the roster and the rows are fakes, FLEET_STATE and the roles file are in a temp dir."""
import os
import sys
import tempfile
import unittest
from unittest import mock

T = tempfile.TemporaryDirectory()
os.environ["FLEET_STATE"] = T.name
os.environ["FLEET_ROLES_FILE"] = os.path.join(T.name, "roles.toml")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_account_dialog as ad  # noqa: E402


class Watches(unittest.TestCase):
    def test_off_by_default_and_another_row_keeps_the_watcher_on(self):
        self.assertEqual(ad.watches_on(), [])
        self.assertEqual(ad.ensure(), "account-dialog: off")
        other = ("limit", lambda: True, lambda n: "none")
        with mock.patch.object(ad, "WATCHES", ad.WATCHES + [other]):
            self.assertEqual(ad.watches_on(), [other])

    def test_desks_first_then_first_row_that_acts_wins(self):
        seen = []

        def one(n):
            seen.append(("one", n))
            if n == "AUTH":
                raise ValueError("bad row")
            return "did" if n == "ROUTE" else "none"

        def two(n):
            seen.append(("two", n))
            return "none"
        with mock.patch.object(ad.mesh, "load_roster", lambda: {"a-lane": {}, "ROUTE": {}, "AUTH": {}}):
            out = ad.scan([("one", None, one), ("two", None, two)])
        self.assertEqual(out, [("AUTH", "one: error: bad row"), ("ROUTE", "one: did")])
        self.assertEqual(seen, [("one", "AUTH"), ("one", "ROUTE"), ("one", "a-lane"), ("two", "a-lane")])


if __name__ == "__main__":
    unittest.main()
