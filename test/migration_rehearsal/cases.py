"""What the rehearsal's test files share: the base case, with its step-by-step pass/fail record.

A rehearsal runs a scratch fleet (see fleet.py) through an install and an update with stub CLIs, a release server in the
scratch dir and no network. FLEET_REHEARSAL_CANDIDATE=<commit> tests another tree than HEAD, FLEET_REHEARSAL_KEEP=1 leaves
the scratch dir. Every failure names the part that is missing.

test_migration_rehearsal.py runs in CI and never skips: a missing tool is a failure. It covers a fresh 1.x fleet's install
and update; the cases from older releases were dropped in #645.
"""
import time
import unittest


class Rehearsal(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.bad, self.t0 = [], time.monotonic()

    def check(self, step, problems):
        self.bad += ["%s: %s" % (step, p) for p in problems]
        print("%s %4.0fs %s: %s%s" % ("FAIL" if problems else "PASS", time.monotonic() - self.t0, self._testMethodName, step,
                                      "".join("\n     " + p for p in problems[:30])), flush=True)

    def verdict(self):
        self.assertFalse(self.bad, "\n" + "\n".join(self.bad))
