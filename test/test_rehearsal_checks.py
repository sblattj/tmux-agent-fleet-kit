"""The rehearsal's no-change filters (test/migration_rehearsal/checks.py): what they ignore and what they still flag.
Run: python3 -m unittest test/test_rehearsal_checks.py"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migration_rehearsal import checks  # noqa: E402


class Filters(unittest.TestCase):
    def test_schedule_runtime_ignored(self):
        for line in ("added state/pr-sweep", "added state/pr-sweep/offer.jsonl", "added state/learn/cursors.json",
                     "added state/watch/.lock", "changed state/schedule/pr-lanes.json", "removed state/schedule/x.json",
                     "added state/tick-hooks.lock", "added state/hold-recheck.lock", "added state/hold-recheck.json",
                     "added state/register-renew.json", "added state/logs/register-renew.log",
                     "added state/approval-dialog", "added state/approval-dialog/.lock",
                     "added state/approval-dialog/w1.json"):
            self.assertTrue(checks.schedule_runtime(line), line)

    def test_schedule_runtime_still_flags_real_changes(self):
        for line in ("changed state/watch/accepted-repos.json", "removed state/learn/learn.json",
                     "changed state/learn/cursors.json", "removed state/pr-sweep/repos-ask.json",
                     "added state/watch.json", "added state/learnx", "changed config/roles.toml", "added kit/bin/x",
                     "added state/scheduled/x", "changed state/hold-recheck.json", "removed state/tick-hooks.lock",
                     "added state/wake.json", "changed state/wake.json", "added state/tick-hooks.lockx",
                     "added state/logs/other.log", "changed state/approval-dialog/w1.json",
                     "removed state/approval-dialog/.lock", "added state/approval-dialogx"):
            self.assertFalse(checks.schedule_runtime(line), line)

    def test_housekeeping(self):
        ignored = (".git/objects/info/commit-graphs/commit-graph-chain", ".git/objects/info/commit-graphs",
                   ".git/objects/pack/pack-a.idx", ".git/objects/info/packs",
                   ".git/modules/sub/objects/info/commit-graphs/commit-graph-chain",
                   ".git/modules/a/b/objects/pack/pack-a.rev", "sub/.git/objects/info/commit-graph")
        flagged = (".git/objects/pack/pack-a.pack", ".git/objects/ab/cdef", ".git/HEAD", ".git/refs/heads/main",
                   ".git/modules/sub/HEAD", ".git/modules/sub/objects/ab/cdef", "x.idx", "dir/objects/info/packs")
        for p in ignored:
            self.assertTrue(checks.housekeeping(p), p)
        for p in flagged:
            self.assertFalse(checks.housekeeping(p), p)


if __name__ == "__main__":
    unittest.main()
