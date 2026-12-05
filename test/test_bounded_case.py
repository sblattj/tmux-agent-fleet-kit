#!/usr/bin/env python3
"""test/bounded_case.py (#366): a per-test bound, so a stuck test fails fast and by name instead of eating
run_all's whole per-file timeout, and a TIME line per test, so a slow but green file shows where its time goes.

Each case runs a throwaway unittest file in a child python with a tiny bound and checks what it printed.

Run: python3 -m unittest test/test_bounded_case.py
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))

CHILD = textwrap.dedent("""
    import os, sys, time, unittest
    sys.path.insert(0, {here!r})
    from bounded_case import BoundedCase

    MARK = {mark!r}

    class TestChild(BoundedCase):
        BOUND = {bound!r}

        def setUp(self):
            self.addCleanup(self._mark)

        def _mark(self):
            with open(MARK, "a") as f:
                f.write("cleanup-%s\\n" % self._testMethodName)

        def test_a_stuck(self):
            time.sleep(600)

        def test_b_fine(self):
            pass

        def test_c_stuck_in_its_cleanup_too(self):
            self.addCleanup(time.sleep, 600)
            time.sleep(600)

    unittest.main(verbosity=2)
""")


def run_child(bound, grace="1", only=()):
    d = tempfile.mkdtemp(prefix="tafk-bounded-")
    mark = os.path.join(d, "mark")
    path = os.path.join(d, "test_child.py")
    with open(path, "w") as f:
        f.write(CHILD.format(here=HERE, mark=mark, bound=bound))
    env = dict(os.environ, FLEET_TEST_BOUND_GRACE=grace)
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, path] + list(only), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       stdin=subprocess.DEVNULL, universal_newlines=True, env=env, timeout=120)
    secs = time.monotonic() - t0
    try:
        with open(mark) as f:
            marks = f.read().split()
    except OSError:
        marks = []
    return p, secs, marks


class TestBoundedCase(unittest.TestCase):
    def test_a_stuck_test_fails_by_name_runs_its_cleanups_and_the_file_goes_on(self):
        p, secs, marks = run_child(0.5)
        out = p.stdout
        self.assertLess(secs, 30, out)  # three 600s sleeps, cut to the bound plus grace
        self.assertIn("TestChild.test_a_stuck ran over its 0.5s bound", out)
        self.assertRegex(out, r"test_b_fine .*\.\.\. ok")  # the next test still ran
        self.assertIn("cleanup-test_a_stuck", marks, out)  # cleanups ran after the bound hit
        self.assertNotEqual(p.returncode, 0, out)

    def test_stuck_in_cleanup_too_ends_the_file_with_a_name_and_a_stack(self):
        p, secs, marks = run_child(0.5)
        out = p.stdout
        self.assertIn("TestChild.test_c_stuck_in_its_cleanup_too stuck in its cleanup", out)
        self.assertIn("doCleanups", out.split("stuck in its cleanup", 1)[1])  # the stack shows where it is stuck
        self.assertEqual(p.returncode, 70, out)

    def test_every_test_prints_a_time_line(self):
        p, _secs, _marks = run_child(0.5)
        for name in ("test_a_stuck", "test_b_fine"):
            self.assertRegex(p.stdout, r"TIME +\d+\.\d+s \S*TestChild\.%s" % name)

    def test_control_a_fast_test_is_untouched(self):
        p, secs, _marks = run_child(30, only=["TestChild.test_b_fine"])  # control: a big bound never trips
        self.assertRegex(p.stdout, r"test_b_fine .*\.\.\. ok")
        self.assertNotIn("BOUND", p.stdout)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertLess(secs, 30, p.stdout)


if __name__ == "__main__":
    unittest.main()
