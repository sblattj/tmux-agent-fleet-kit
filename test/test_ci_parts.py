"""The split CI run (run_all.py --part, test/check_parts.py, .github/workflows/tests.yml) runs every file exactly once.

- split: every discovered file is in exactly one part, for several N; the local timings cache changes nothing; a file
  with no committed time still runs; the heaviest files land in different parts.
- runs: real `run_all.py --part I/N` runs over stub test files in a scratch git tree, checked by that tree's own
  check_parts.py. The untouched run is green. One part dropped, one file run twice, one file missing from a record, one
  failed part, a cancelled or skipped job result, a stale commit, and a missing system each turn it red.
- workflow: the matrix in tests.yml has exactly the parts the last job expects, that job always runs, needs the parts
  and passes their result on.
Run: python3 -m unittest test/test_ci_parts.py
"""
import collections
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import run_all  # noqa: E402

ME = platform.system()


class Split(unittest.TestCase):
    def test_every_file_in_exactly_one_part(self):
        names, times = run_all.discover(), run_all.load_times(run_all.CI_TIMES)
        for n in (1, 2, 3, 4, 5, 9):
            parts = run_all.split_parts(names, n, times)
            self.assertEqual(len(parts), n)
            self.assertEqual(sorted(x for p in parts for x in p), names)
            self.assertEqual(parts, run_all.split_parts(list(reversed(names)), n, times), "input order matters")

    def test_heavy_files_are_spread(self):
        times = run_all.load_times(run_all.CI_TIMES)
        self.assertGreater(len(times), 100, "test/ci_times.tsv is missing or unreadable")
        heavy = sorted(times, key=lambda x: -times[x])[:4]
        parts = run_all.split_parts(sorted(times), 4, times)
        self.assertEqual([sum(h in p for h in heavy) for p in parts], [1, 1, 1, 1])

    def test_unknown_file_still_runs(self):
        parts = run_all.split_parts(["test_a.py", "test_new.py"], 2, {"test_a.py": 1.0})
        self.assertEqual(sorted(x for p in parts for x in p), ["test_a.py", "test_new.py"])


class Runs(unittest.TestCase):
    """One scratch tree with six stub files, run for real in two parts; each case damages a copy of the records."""

    @classmethod
    def setUpClass(cls):
        cls.t = tempfile.mkdtemp(prefix="ci-parts.")
        cls.addClassCleanup(shutil.rmtree, cls.t, ignore_errors=True)
        tree = os.path.join(cls.t, "tree")
        cls.test_dir = os.path.join(tree, "test")
        os.makedirs(cls.test_dir)
        for f in ("run_all.py", "check_parts.py"):
            shutil.copy(os.path.join(HERE, f), cls.test_dir)
        # without it, `test` is Python's own test package where one is installed (the Linux runners)
        open(os.path.join(cls.test_dir, "__init__.py"), "w").close()
        for n in "abcde":
            with open(os.path.join(cls.test_dir, f"test_{n}.sh"), "w") as f:
                f.write('[ ! -e "$(dirname "$0")/fail_%s" ]\n' % n)
        with open(os.path.join(cls.test_dir, "test_f.py"), "w") as f:
            f.write("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")
        with open(os.path.join(cls.test_dir, "ci_times.tsv"), "w") as f:
            f.write("# header\ntest_a.sh\t100.0\ntest_b.sh\t90.0\ntest_c.sh\t5.0\n")  # d, e and f have no time
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
               "-c", "core.hooksPath=/dev/null"]
        for c in (["init", "-q"], ["add", "test"], ["commit", "-q", "-m", "x"]):
            subprocess.run(git + c, cwd=tree, check=True, capture_output=True)
        cls.records = os.path.join(cls.t, "records")
        cls.run_parts(cls.records)

    @classmethod
    def run_part(cls, out, i, cache="cache"):
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(cls.t, cache))
        return subprocess.run([sys.executable, os.path.join(cls.test_dir, "run_all.py"), "-j", "2", "-t", "60",
                               "--part", f"{i}/2", "-o", os.path.join(out, f"p{i}")],
                              env=env, capture_output=True, text=True, timeout=120)

    @classmethod
    def run_parts(cls, out):
        return [cls.run_part(out, i) for i in (1, 2)]

    def setUp(self):
        self.d = os.path.join(tempfile.mkdtemp(dir=self.t), "r")
        shutil.copytree(self.records, self.d)

    def check(self, *extra, expect=None, result="success"):
        r = subprocess.run([sys.executable, os.path.join(self.test_dir, "check_parts.py"), self.d,
                            "--expect", expect or f"{ME}=2", "--result", result, *extra],
                           capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def edit(self, i, fn):
        p = os.path.join(self.d, f"p{i}", "part.json")
        with open(p) as f:
            r = json.load(f)
        fn(r)
        with open(p, "w") as f:
            json.dump(r, f)

    def red(self, want, **kw):
        rc, out = self.check(**kw)
        self.assertEqual(rc, 1, out)
        self.assertIn(want, out)

    def test_green_control(self):
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn("6 of 6 discovered files ran", out)
        self.assertIn("check_parts: PASS", out)

    def test_local_cache_does_not_change_the_split(self):
        os.makedirs(os.path.join(self.t, "odd", "tafk-tests"))
        with open(os.path.join(self.t, "odd", "tafk-tests", "timings.tsv"), "w") as f:
            f.write("test_a.sh\t0.1\ntest_f.py\t900.0\n")
        self.run_part(self.d, 1, cache="odd")
        with open(os.path.join(self.records, "p1", "part.json")) as a, open(
                os.path.join(self.d, "p1", "part.json")) as b:
            self.assertEqual(json.load(a)["assigned"], json.load(b)["assigned"])

    def test_dropped_part(self):
        shutil.rmtree(os.path.join(self.d, "p2"))
        self.red("part 2 of 2 has 0 records")

    def test_file_run_twice(self):
        def add(r):
            r["assigned"].append("test_a.sh")
            r["results"].append({"file": "test_a.sh", "status": "PASS", "secs": 1.0})
        with open(os.path.join(self.d, "p1", "part.json")) as f:
            other = 2 if "test_a.sh" in json.load(f)["assigned"] else 1
        self.edit(other, add)
        self.red("test_a.sh ran 2 times, not once")

    def test_file_missing_from_the_list(self):
        def drop(r):
            gone = r["assigned"].pop()
            r["results"] = [x for x in r["results"] if x["file"] != gone]
        self.edit(1, drop)
        self.red("ran 0 times, not once")

    def test_file_the_parts_never_discovered(self):
        new = os.path.join(self.test_dir, "test_new.sh")
        with open(new, "w") as f:
            f.write("true\n")
        self.addCleanup(os.unlink, new)
        self.red("test_new.sh ran 0 times, not once")

    def test_failed_part(self):
        flag = os.path.join(self.test_dir, "fail_a")
        open(flag, "w").close()
        self.addCleanup(os.unlink, flag)
        self.assertEqual(sorted(r.returncode for r in self.run_parts(self.d)), [0, 1])
        self.red("test_a.sh is FAIL")

    def test_job_result_other_than_success(self):
        for result in ("failure", "cancelled", "skipped", ""):
            with self.subTest(result=result):
                self.red("not success", result=result)

    def test_other_commit(self):
        self.edit(2, lambda r: r.update(commit="0" * 40))
        self.red("ran commit 0000")

    def test_missing_system(self):
        self.red("Plan9: part 1 of 2 has 0 records", expect="Plan9=2")

    def test_no_records_at_all(self):
        shutil.rmtree(self.d)
        os.makedirs(self.d)
        self.red("has 0 records")

    def test_unreadable_record(self):
        with open(os.path.join(self.d, "p1", "part.json"), "w") as f:
            f.write("{")
        self.red("unreadable record")

    def test_bad_part_arguments(self):
        for bad in ("0/2", "3/2", "x", "1"):
            r = subprocess.run([sys.executable, os.path.join(self.test_dir, "run_all.py"), "--list", "--part", bad],
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 2, bad)


class Workflow(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, ".github", "workflows", "tests.yml")) as f:
            self.text = f.read()
        self.suite, _, self.last = self.text.partition("\n  complete:\n")

    def test_matrix_is_what_the_last_job_expects(self):
        rows = re.findall(r"^ +- \{os: ([a-z]+)-latest, part: (\d+)/(\d+), id: (\d+)\}$", self.suite, re.M)
        got = collections.defaultdict(list)
        for os_, i, n, id_ in rows:
            self.assertEqual(i, id_)
            got[{"macos": "Darwin", "ubuntu": "Linux"}[os_]].append((int(i), int(n)))
        want = {s: [(i, int(n)) for i in range(1, int(n) + 1)]
                for s, n in re.findall(r"--expect (\w+)=(\d+)", self.last)}
        self.assertEqual(sorted(want), ["Darwin", "Linux"])
        self.assertEqual(dict(got), want)

    def test_last_job_always_runs_and_reads_the_parts(self):
        for line in ("    name: suite complete", "    needs: [suite]", "    if: always()",
                     "          RESULT: ${{ needs.suite.result }}"):
            self.assertIn(line + "\n", self.last)
        self.assertIn('--result "$RESULT"', self.last)
        self.assertNotIn("continue-on-error", self.text)


if __name__ == "__main__":
    unittest.main()
