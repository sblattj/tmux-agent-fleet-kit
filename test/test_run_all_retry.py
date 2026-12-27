"""run_all.py --retry-failed (issue #941): when 1 to 5 files fail or time out, each runs once more, alone; one that
passes then is FLAKY, one that fails again fails the run, and more than 5 failures get no retry.

Runs: each case copies run_all.py into a fresh tree next to stub test files (never into test/, where discover() would
find them). A stub counts its runs in a file at an absolute path baked into it (each run gets a new TMPDIR), and
logs its start and end times. Stubs: `fail` always fails, `once` fails on its first run and passes after, `slow`
sleeps past -t on its first run and passes after, `ok` passes. The control without the flag runs every file once.
Suite check: check_parts.py counts FLAKY as passed, lists every flaky file, and fails a system with more than 5 flaky
plus failed files across its parts. Wiring: the gate legs (mac leg, linux inner run) and the CI parts pass the flag.

    python3 test/test_run_all_retry.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
RUN_ALL = os.path.join(HERE, "run_all.py")
sys.path.insert(0, HERE)
sys.dont_write_bytecode = True
import check_parts  # noqa: E402

STUB = r"""#!/bin/sh
n=$(( $(cat %(count)s 2>/dev/null || echo 0) + 1 ))
echo "$n" > %(count)s
printf '%%s start %%s\n' %(name)s "$(python3 -c 'import time; print(time.time())')" >> %(events)s
case %(kind)s in
  fail) r=1 ;;
  once) if [ "$n" -eq 1 ]; then r=1; else sleep %(sleep)s; r=0; fi ;;
  slow) if [ "$n" -eq 1 ]; then sleep 30; fi; r=0 ;;
  *) r=0 ;;
esac
printf '%%s end %%s\n' %(name)s "$(python3 -c 'import time; print(time.time())')" >> %(events)s
echo "run $n of %(name)s exits $r"
exit $r
"""


class Retry(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="ra-retry.")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.tdir = os.path.join(self.d, "test")
        os.makedirs(self.tdir)
        shutil.copy(RUN_ALL, os.path.join(self.tdir, "run_all.py"))
        self.events = os.path.join(self.d, "events")
        self.out = os.path.join(self.d, "out")

    def stubs(self, **kinds):
        """name=kind for each stub test file test_<name>.sh"""
        for name, kind in kinds.items():
            with open(os.path.join(self.tdir, f"test_{name}.sh"), "w") as f:
                f.write(STUB % {"count": os.path.join(self.d, f"{name}.count"), "name": name, "kind": kind,
                                "events": self.events, "sleep": "0.4"})

    def runs(self, name):
        try:
            with open(os.path.join(self.d, f"{name}.count")) as f:
                return int(f.read())
        except OSError:
            return 0

    def run_all(self, *extra, j="4", t="20"):
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(self.d, "cache"))
        r = subprocess.run([sys.executable, os.path.join(self.tdir, "run_all.py"), "-j", j, "-t", t, "-o", self.out,
                            *extra], env=env, capture_output=True, text=True, timeout=240)
        return r.returncode, r.stdout + r.stderr

    def results(self):
        with open(os.path.join(self.out, "results.tsv")) as f:
            return {p[0]: p[1] for p in (l.rstrip("\n").split("\t") for l in f)}

    def flaky_txt(self):
        try:
            with open(os.path.join(self.out, "flaky.txt")) as f:
                return f.read().split()
        except OSError:
            return None

    def test_always_failing_file_is_retried_once_and_fails_the_run(self):
        self.stubs(fail="fail", ok="ok")
        rc, out = self.run_all("--retry-failed")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.runs("fail"), 2, out)
        self.assertEqual(self.runs("ok"), 1, out)
        self.assertEqual(self.results()["test_fail.sh"], "FAIL", out)
        self.assertNotIn("FLAKY test_fail.sh", out)
        self.assertRegex(out, r"(?m)^run_all: FAIL ")
        self.assertTrue(os.path.exists(os.path.join(self.out, "test_fail.sh.log")), "first log kept")
        self.assertTrue(os.path.exists(os.path.join(self.out, "test_fail.sh.retry.log")), "retry log written")

    def test_file_that_fails_once_then_passes_is_flaky_and_the_run_passes(self):
        self.stubs(once="once", ok="ok")
        rc, out = self.run_all("--retry-failed")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.runs("once"), 2, out)
        self.assertEqual(self.results()["test_once.sh"], "FLAKY", out)
        self.assertEqual(self.results()["test_ok.sh"], "PASS", out)
        self.assertRegex(out, r"(?m)^run_all: FLAKY test_once\.sh ")
        self.assertRegex(out, r"(?m)^run_all: PASS 2/2 files passed, 0 failed, 0 timed out, 1 flaky")
        self.assertEqual(self.flaky_txt(), ["test_once.sh"])
        with open(os.path.join(self.out, "part.json")) as f:
            part = json.load(f)
        self.assertEqual({x["file"]: x["status"] for x in part["results"]}["test_once.sh"], "FLAKY")
        self.assertEqual(part["flaky"], ["test_once.sh"])

    def test_timed_out_file_is_retried_too(self):
        self.stubs(slow="slow")
        rc, out = self.run_all("--retry-failed", t="3")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.runs("slow"), 2, out)
        self.assertEqual(self.results()["test_slow.sh"], "FLAKY", out)

    def test_more_than_five_failures_get_no_retry(self):
        self.stubs(**{f"f{i}": "once" for i in range(6)})
        rc, out = self.run_all("--retry-failed")
        self.assertEqual(rc, 1, out)
        self.assertEqual([self.runs(f"f{i}") for i in range(6)], [1] * 6, out)
        self.assertIn("6 files failed, more than 5: no retry", out)
        self.assertNotIn("FLAKY", out)

    def test_five_failures_are_all_retried(self):
        self.stubs(**{f"f{i}": "once" for i in range(5)})
        rc, out = self.run_all("--retry-failed")
        self.assertEqual(rc, 0, out)
        self.assertEqual([self.runs(f"f{i}") for i in range(5)], [2] * 5, out)
        self.assertEqual(sorted(self.flaky_txt()), [f"test_f{i}.sh" for i in range(5)])

    def test_retries_run_one_at_a_time(self):
        self.stubs(a="once", b="once", c="once")
        rc, out = self.run_all("--retry-failed", j="4")
        self.assertEqual(rc, 0, out)
        ev = {}
        with open(self.events) as f:
            for line in f:
                name, kind, t = line.split()
                ev.setdefault((name, kind), []).append(float(t))
        spans = sorted((ev[(n, "start")][1], ev[(n, "end")][1]) for n in "abc")
        for (s1, e1), (s2, e2) in zip(spans, spans[1:]):
            self.assertGreaterEqual(s2, e1, f"two retries ran at once: {spans}")
        first_end = max(ev[(n, "end")][0] for n in "abc")
        self.assertGreaterEqual(spans[0][0], first_end, "a retry started before the first pass ended")

    def test_control_without_the_flag_nothing_is_retried(self):
        self.stubs(once="once", ok="ok")
        rc, out = self.run_all()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.runs("once"), 1, out)
        self.assertEqual(self.results()["test_once.sh"], "FAIL", out)
        self.assertNotIn("FLAKY", out)
        self.assertIsNone(self.flaky_txt())


def record(system, part, results, files, commit="c0"):
    return {"system": system, "part": part, "parts": 2, "commit": commit, "discovered": files, "finished": True,
            "assigned": [x[0] for x in results], "results": [{"file": f, "status": s, "secs": 1.0} for f, s in results]}


class SuiteCheck(unittest.TestCase):
    FILES = [f"test_{i}.sh" for i in range(10)]

    def check(self, statuses):
        """statuses: {file: status}; the files are dealt to Linux parts 1 and 2"""
        res = [(f, statuses.get(f, "PASS")) for f in self.FILES]
        recs = [record("Linux", 1, res[:5], self.FILES), record("Linux", 2, res[5:], self.FILES)]
        return recs, check_parts.problems(recs, {"Linux": 2}, self.FILES, "c0")

    def test_flaky_counts_as_passed_and_is_listed(self):
        recs, bad = self.check({"test_1.sh": "FLAKY", "test_7.sh": "FLAKY"})
        self.assertEqual(bad, [])
        self.assertEqual(check_parts.flaky(recs), [("Linux", "test_1.sh", 1), ("Linux", "test_7.sh", 2)])

    def test_more_than_five_flaky_or_failed_across_parts_fails_the_system(self):
        recs, bad = self.check({f"test_{i}.sh": "FLAKY" for i in (0, 1, 2, 5, 6)} | {"test_8.sh": "FAIL"})
        self.assertTrue(any("6 files failed on their first run" in p for p in bad), bad)
        recs, bad = self.check({f"test_{i}.sh": "FLAKY" for i in (0, 1, 2, 5, 6, 7)})
        self.assertTrue(any("6 files failed on their first run" in p for p in bad), bad)

    def test_five_flaky_across_parts_pass(self):
        recs, bad = self.check({f"test_{i}.sh": "FLAKY" for i in (0, 1, 2, 5, 6)})
        self.assertEqual(bad, [])


class Wiring(unittest.TestCase):
    def read(self, *p):
        with open(os.path.join(ROOT, *p)) as f:
            return f.read()

    def test_mac_leg_passes_the_flag(self):
        self.assertRegex(self.read("bin", "fleet-release-gate"), r'"run_all\.py"\)[^\n]*"--retry-failed"')

    def test_linux_inner_run_passes_the_flag_on_every_run_all(self):
        calls = re.findall(r"python3 test/run_all\.py[^\n]*", self.read("test", "release_gate_linux_leg_inner.sh"))
        self.assertEqual(len(calls), 2, calls)
        for c in calls:
            self.assertIn("--retry-failed", c)

    def test_ci_parts_pass_the_flag_and_list_flaky_files(self):
        wf = self.read(".github", "workflows", "tests.yml")
        calls = re.findall(r"(?m)^(?!\s*#).*?(python3 test/run_all\.py[^\n]*)", wf)
        self.assertEqual(len(calls), 1, calls)
        self.assertIn("--retry-failed", calls[0])
        self.assertIn("flaky.txt", wf)


if __name__ == "__main__":
    unittest.main()
