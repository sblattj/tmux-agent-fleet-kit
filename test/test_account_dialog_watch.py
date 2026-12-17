#!/usr/bin/env python3
"""Issue #374: the account-dialog watcher takes more than one kind of stopped lane (WATCHES): it runs while any row is
on, the first row that does something ends a lane's round, and a row that raises does not stop the others.
Issue #403: a roles.toml that is empty for a moment (truncated, then written) is not "off": the watcher goes on, and a
lane's step that reads it then presses nothing. A setting that stays off still ends the watcher.
Issue #784: the resume-size dialog rider rides along only while another row is on (its own test is in
test_resume_size_dialog.py); this file is about the WATCHES rows and leaves the riders out.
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

ad.RIDERS = []


class Watches(unittest.TestCase):
    def test_off_by_default_and_another_row_keeps_the_watcher_on(self):
        self.assertEqual(ad.watches_on(), [])
        self.assertEqual(ad.ensure(), "account-dialog: off")
        other = ("limit", lambda: True, lambda n: "none")
        with mock.patch.object(ad, "WATCHES", ad.WATCHES + [other]):
            self.assertEqual(ad.watches_on(), [other])

    def test_skip_inactive_lanes_before_reading_the_roster_again(self):
        rows = {"old": {"status": "parked"}, "ended": {"status": "done"},
                "AUTH": {"status": "live"}, "legacy": {}}
        seen = []
        with mock.patch.object(ad.mesh, "load_roster", return_value=rows) as read:
            self.assertEqual(ad.scan([("dialog", None, ad._watch_lane)]), [])
            self.assertEqual(read.call_count, 3)  # snapshot plus a fresh check for each live lane
            ad.scan([("record", None, lambda name: seen.append(name) or "none")])
        self.assertEqual(seen, ["AUTH", "legacy"])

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


def roles(text):
    with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
        f.write(text)


class Ended(Exception):
    pass


class RewrittenSetting(unittest.TestCase):
    """The clock and the sleep are fakes: each sleep moves the clock, and `at` says what the file holds from when on."""

    def tearDown(self):
        os.remove(os.environ["FLEET_ROLES_FILE"])

    def watch(self, at, stop=60.0, poll=0.5):
        """Run the watcher over the timeline [(second, file text)]. (the second it ended or None, seconds of its rounds)"""
        clock, rounds, todo = [0.0], [], list(at)

        def step():
            while todo and todo[0][0] <= clock[0]:
                roles(todo.pop(0)[1])

        def sleep(s):
            clock[0] += s
            if clock[0] > stop:
                raise Ended()
            step()
        step()
        with mock.patch.object(ad.time, "sleep", sleep), mock.patch.object(ad.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(ad, "scan", lambda on: rounds.append(clock[0]) or []), mock.patch("builtins.print"):
            try:
                ad.run(poll=poll)
            except Ended:
                return None, rounds
        return clock[0], rounds

    def test_empty_for_a_moment_does_not_end_it(self):
        for poll in (0.5, 10):
            ended, rounds = self.watch([(0, 'account_dialog = "continue"\n'), (poll, ""),
                                        (poll + 0.4, 'account_dialog = "fresh"\n')], poll=poll)
            self.assertIsNone(ended, "poll %s: the watcher ended at %s" % (poll, ended))
            self.assertTrue([r for r in rounds if r > poll + 0.4], rounds)

    def test_two_short_gaps_are_not_one_long_one(self):
        on = 'account_dialog = "continue"\n'
        ended, _ = self.watch([(0, on), (2, ""), (4, on), (5, ""), (7, on)])
        self.assertIsNone(ended)

    def test_off_that_stays_off_ends_it_soon(self):
        for poll in (0.5, 10):
            ended, _ = self.watch([(0, 'account_dialog = "continue"\n'), (poll, "")], poll=poll)
            self.assertIsNotNone(ended)
            self.assertLessEqual(ended, poll + 5)

    def test_a_lane_step_that_reads_off_presses_nothing(self):
        roles('account_dialog = "continue"\n')
        on, did = ad.watches_on(), []
        with mock.patch.object(ad.mesh, "load_roster", lambda: {"a-lane": {}}), \
                mock.patch.object(ad, "entry_of", lambda n: ({}, "sid", "%1")), \
                mock.patch.object(ad, "handle", lambda n, how: did.append(how) or "did"):
            for text in ("", 'account_dialog = "cont'):
                roles(text)
                self.assertEqual(ad.scan(on), [])
            self.assertEqual(did, [])
            roles('account_dialog = "continue"\n')
            ad.scan(on)
        self.assertEqual(did, ["continue"])


if __name__ == "__main__":
    unittest.main()
