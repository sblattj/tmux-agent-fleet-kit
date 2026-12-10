"""run_all.py quiet files (test/ci_quiet.txt): they run first, one at a time, and no other file starts until they are done.

Each case copies run_all.py into a fresh tree next to stub test files that log their start and end times. The quiet
stub sleeps, so with -j 3 the other files would start beside it at once if run_all did not hold them back.

    python3 test/test_run_all_quiet.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_ALL = os.environ.get("RUN_ALL_UNDER_TEST") or os.path.join(HERE, "run_all.py")


class QuietFilesTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ra-q.")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.tdir = os.path.join(self.d, "test")
        os.makedirs(self.tdir)
        shutil.copy(RUN_ALL, os.path.join(self.tdir, "run_all.py"))
        self.log = os.path.join(self.d, "events")
        stub = ('#!/bin/sh\nprintf "%%s start %%s\\n" %s "$(python3 -c "import time; print(time.time())")" >> %s\n'
                'sleep %s\nprintf "%%s end %%s\\n" %s "$(python3 -c "import time; print(time.time())")" >> %s\n')
        for name, secs in (("q", "1.5"), ("q2", "0.5"), ("n1", "0.2"), ("n2", "0.2")):
            with open(os.path.join(self.tdir, f"test_{name}.sh"), "w") as f:
                f.write(stub % (name, self.log, secs, name, self.log))
        # the slowest file starts first, so without the quiet list the n files would go first
        with open(os.path.join(self.tdir, "ci_times.tsv"), "w") as f:
            f.write("test_q.sh\t1.0\ntest_q2.sh\t1.0\ntest_n1.sh\t50.0\ntest_n2.sh\t40.0\n")

    def run_all(self):
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(self.d, "cache"))
        r = subprocess.run([sys.executable, os.path.join(self.tdir, "run_all.py"), "-j", "3", "-t", "60", "-o",
                            os.path.join(self.d, "out")], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ev = {}
        with open(self.log) as f:
            for line in f:
                name, kind, t = line.split()
                ev[(name, kind)] = float(t)
        return r.stdout, ev

    def test_quiet_file_runs_alone_first(self):
        with open(os.path.join(self.tdir, "ci_quiet.txt"), "w") as f:
            f.write("# timing\ntest_q.sh  # why\n")
        out, ev = self.run_all()
        for n in ("n1", "n2"):
            self.assertGreaterEqual(ev[(n, "start")], ev[("q", "end")], f"{n} started while the quiet file ran")
        self.assertIn("1 quiet run(s) first", out)

    def test_quiet_files_run_one_at_a_time(self):
        with open(os.path.join(self.tdir, "ci_quiet.txt"), "w") as f:
            f.write("test_q.sh\ntest_q2.sh\n")
        out, ev = self.run_all()
        first, second = sorted(("q", "q2"), key=lambda n: ev[(n, "start")])
        self.assertGreaterEqual(ev[(second, "start")], ev[(first, "end")], "two quiet files ran at once")
        for n in ("n1", "n2"):
            self.assertGreaterEqual(ev[(n, "start")], max(ev[("q", "end")], ev[("q2", "end")]))
        self.assertIn("2 quiet run(s) first", out)

    def test_control_without_the_list_files_overlap(self):
        out, ev = self.run_all()
        self.assertNotIn("quiet run", out)
        self.assertLess(ev[("n1", "start")], ev[("q", "end")])
        self.assertLess(ev[("q2", "start")], ev[("q", "end")])  # with -j 3, all four start together

    def test_listed_quiet_files_exist(self):
        real = os.path.join(HERE, "ci_quiet.txt")
        with open(real) as f:
            names = [x.split("#")[0].strip() for x in f if x.split("#")[0].strip()]
        self.assertTrue(names)
        for n in names:
            self.assertTrue(os.path.exists(os.path.join(HERE, n)), f"ci_quiet.txt names a missing file: {n}")


if __name__ == "__main__":
    unittest.main()
