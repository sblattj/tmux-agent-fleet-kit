"""The split CI run (run_all.py --part, test/check_parts.py, .github/workflows/tests.yml) runs every file exactly once.

- split: every discovered file is in exactly one part, for several N; the local timings cache changes nothing; a file
  with no committed time still runs; the heaviest files land in different parts.
- runs: real `run_all.py --part I/N` runs over stub test files in a scratch git tree, checked by that tree's own
  check_parts.py. The untouched run is green; it names the files with no committed time and --write-times writes
  every file's time into the file of the records' system (ci_times.tsv for Darwin, ci_times_linux.tsv for Linux). --set runs
  and checks a subset (SYSTEM=N:FILE); a missing name and a file run outside the set are red; part.json holds one unit per process. One part dropped, one file run twice, one file missing from a record, one
  failed part, a cancelled or skipped job result, a stale commit, and a missing system each turn it red.
- workflow: tests.yml has its triggers (push, pull request, nightly schedule, dispatch input), the matrix has exactly the
  parts the last job expects for each macOS shape (none 0 for a release commit's push to main, full 10, set 10 of
  test/macos_set.txt, pr 1 of test/macos_pr_set.txt, a subset of the set) and for Linux, and that job always runs,
  needs the parts, passes their result on and keeps the check's exit code. A copy with any of these broken is red.
  The README lists exactly the files of the set a pull request no longer runs on macOS.
- shapes: the matrix and the expectation evaluated per event: a push to main of a release commit runs Linux only, its
  v* tag and every other push to main the full suite, manual macos=none the release shape, pull requests their own.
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
import check_parts  # noqa: E402

ME = platform.system()


PY312 = sys.version_info >= (3, 12)

DURATIONS_LOG = """test_a (test.test_x.T.test_a) ... ok
test_b (test.test_x.T.test_b) ... ok

Slowest test durations
----------------------------------------------------------------------
72.850s    test_a (test.test_x.T.test_a)
0.120s     test_b (test.test_x.T.test_b)

(durations < 0.001s were hidden; use -vv to show these durations)
----------------------------------------------------------------------
Ran 2 tests in 73.0s

OK
"""


class Shards(unittest.TestCase):
    IDS = [f"test.test_x.T.test_{n}" for n in "abcdefgh"]
    TIMES = dict(zip(IDS, [70, 14, 7, 6, 3, 3, 3, 3]))

    def test_lpt_beats_round_robin(self):
        for k, old in ((4, 73), (3, 79)):  # what ids[i::k] gave: the 70 s test shares a shard with 3 s or 6 s + 3 s of others
            bins, load = run_all.shards(self.IDS, 109, k, self.TIMES)
            robin = [sum(self.TIMES[i] for i in self.IDS[j::k]) for j in range(k)]
            self.assertEqual(max(robin), old)
            self.assertLessEqual(max(load), 70)
            self.assertLess(max(load), max(robin))
        self.assertEqual(sorted(i for b in bins for i in b), sorted(self.IDS))
        for b in bins:  # listing order kept inside a shard
            self.assertEqual(b, sorted(b, key=self.IDS.index))

    def test_plan_uses_it(self):
        old = run_all.test_ids
        run_all.test_ids = lambda n, env: list(self.IDS)
        self.addCleanup(setattr, run_all, "test_ids", old)
        units = run_all.plan(["test_x.py"], {"test_x.py": 109.0}, 4, True, {}, self.TIMES)
        self.assertEqual(len(units), 4)
        self.assertLessEqual(max(u[3] for u in units), 70)
        self.assertEqual(units[0][3], 70)
        self.assertEqual(sorted(i for u in units for i in u[2]), sorted(self.IDS))

    def test_unknown_ids_share_the_rest_of_the_file_time(self):
        known = {self.IDS[0]: 70.0, self.IDS[1]: 14.0}
        secs = run_all.deal(self.IDS, 100.0, known)
        self.assertEqual(secs[self.IDS[0]], 70.0)
        self.assertAlmostEqual(secs[self.IDS[2]], 16.0 / 6)
        # nothing left of the file time, or nothing known: even split
        self.assertEqual(set(run_all.deal(self.IDS, 50.0, known).values()) - {70.0, 14.0}, {50.0 / 8})
        self.assertEqual(set(run_all.deal(self.IDS, 80.0, {}).values()), {10.0})

    def test_deterministic_and_ties_to_lowest_index(self):
        a = run_all.shards(self.IDS, 40.0, 3, {})
        self.assertEqual(a, run_all.shards(list(self.IDS), 40.0, 3, {}))
        self.assertEqual(a[0], [[self.IDS[j] for j in (0, 3, 6)], [self.IDS[j] for j in (1, 4, 7)],
                                [self.IDS[j] for j in (2, 5)]])


class Durations(unittest.TestCase):
    def test_block_is_parsed(self):
        self.assertEqual(run_all.parse_durations(DURATIONS_LOG),
                         {"test.test_x.T.test_a": 72.85, "test.test_x.T.test_b": 0.12})

    def test_hidden_line_is_not_a_row_and_no_block_is_empty(self):
        self.assertNotIn("hidden", " ".join(run_all.parse_durations(DURATIONS_LOG)))
        self.assertEqual(run_all.parse_durations("test_a (m.T.test_a) ... ok\nRan 1 test\n\nOK\n"), {})
        self.assertEqual(run_all.parse_durations("Traceback (most recent call last):\n  boom\n"), {})
        self.assertEqual(run_all.parse_durations(""), {})


class Split(unittest.TestCase):
    def test_every_file_in_exactly_one_part(self):
        names, times = run_all.discover(), run_all.load_times(run_all.ci_times_path())
        quiet = run_all.load_quiet()
        for slots in (1, 4):  # 4: the -j every CI part runs at, which weighs the quiet file
            for n in (1, 2, 3, 4, 5, 8, 9, 10):
                parts = run_all.split_parts(names, n, times, quiet, slots)
                self.assertEqual(len(parts), n)
                self.assertEqual(sorted(x for p in parts for x in p), names)
                self.assertEqual(parts, run_all.split_parts(list(reversed(names)), n, times, quiet, slots),
                                 "input order matters")

    def test_heavy_files_are_spread(self):
        times = run_all.load_times(run_all.ci_times_path())
        self.assertGreater(len(times), 100, "the committed times file is missing or unreadable")
        quiet = run_all.load_quiet()
        for slots in (1, 4):
            # #929: heavy by the weight the split uses: a quiet file costs its seconds once per slot
            heavy = sorted(times, key=lambda x: -times[x] * (slots if x in quiet else 1))[:4]
            parts = run_all.split_parts(sorted(times), 4, times, quiet, slots)
            self.assertEqual([sum(h in p for h in heavy) for p in parts], [1, 1, 1, 1], f"-j {slots}")

    def test_times_file_by_system(self):
        self.assertEqual(run_all.ci_times_path("Linux"), run_all.CI_TIMES_LINUX)
        self.assertTrue(os.path.exists(run_all.CI_TIMES_LINUX))
        self.assertEqual(run_all.ci_times_path("Darwin"), run_all.CI_TIMES)
        self.assertEqual(run_all.ci_times_path("Plan9"), run_all.CI_TIMES)
        self.assertGreater(len(run_all.load_times(run_all.CI_TIMES_LINUX)), 100, "two columns per row, or load_times drops it")

    def test_linux_times_cover_the_suite(self):
        times = run_all.load_times(run_all.CI_TIMES_LINUX)
        self.assertEqual([n for n in run_all.discover() if n not in times], [])

    def test_quiet_file_costs_every_slot(self):
        # q runs alone (the part's other slots idle), so with 3 slots it weighs 30, not 10, and b moves off its part
        times = {"test_q.py": 10.0, "test_b.py": 9.0, "test_c.py": 8.0, "test_d.py": 12.0}
        plain = run_all.split_parts(sorted(times), 2, times)
        self.assertIn(["test_b.py", "test_q.py"], plain)
        parts = run_all.split_parts(sorted(times), 2, times, {"test_q.py"}, 3)
        self.assertIn(["test_q.py"], parts)
        self.assertIn(["test_b.py", "test_c.py", "test_d.py"], parts)
        self.assertEqual(run_all.split_parts(sorted(times), 2, times, {"test_q.py"}, 1), plain)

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
            f.write("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n    def test_y(self): pass\n")
        with open(os.path.join(cls.test_dir, "ci_times.tsv"), "w") as f:
            f.write("# header\ntest_a.sh\t100.0\ntest_b.sh\t90.0\ntest_c.sh\t5.0\n")  # d, e and f have no time
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
               "-c", "core.hooksPath=/dev/null"]
        for c in (["init", "-q"], ["add", "test"], ["commit", "-q", "-m", "x"]):
            # #974: without GIT_DIR and friends, so this init can't land in a calling repo (git bisect run, a hook)
            subprocess.run(git + c, cwd=tree, check=True, capture_output=True,
                           env={k: v for k, v in os.environ.items() if k not in run_all.GIT_REPO_VARS})
        cls.records = os.path.join(cls.t, "records")
        cls.run_parts(cls.records)

    @classmethod
    def run_part(cls, out, i, cache="cache", *extra):
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(cls.t, cache))
        return subprocess.run([sys.executable, os.path.join(cls.test_dir, "run_all.py"), "-j", "2", "-t", "60",
                               "--part", f"{i}/2", "-o", os.path.join(out, f"p{i}"), *extra],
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

    def test_untimed_files_are_named_not_failed(self):
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"{ME}: 3 file(s) have no row in test/ci_times.tsv", out)
        self.assertIn("test_d.sh, test_e.sh, test_f.py", out)

    def test_write_times(self):
        new = os.path.join(self.t, "times-" + os.path.basename(os.path.dirname(self.d)))
        rc, out = self.check("--write-times", new)
        self.assertEqual(rc, 0, out)
        mine = "ci_times.tsv" if ME == "Darwin" else "ci_times_linux.tsv"
        other = "ci_times_linux.tsv" if ME == "Darwin" else "ci_times.tsv"
        mine_tests = mine.replace("ci_", "ci_test_")
        self.assertEqual(sorted(os.listdir(new)), sorted([mine] + ([mine_tests] if PY312 else [])))
        self.assertFalse(os.path.exists(os.path.join(new, other)))
        with open(os.path.join(new, mine)) as f:
            lines = f.read().splitlines()
        self.assertEqual([x.split("\t")[0] for x in lines if not x.startswith("#")],
                         ["test_a.sh", "test_b.sh", "test_c.sh", "test_d.sh", "test_e.sh", "test_f.py"])
        if ME == "Darwin":
            self.assertEqual(lines[0], "# header")  # copied from the committed file

    def test_write_times_keeps_rows_outside_the_set(self):
        sf = self.set_file("test_a.sh", "test_f.py")
        for i in (1, 2):
            r = self.run_part(self.d, i, "cache", "--set", sf)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        new = os.path.join(self.t, "merge-" + os.path.basename(os.path.dirname(self.d)))
        rc, out = self.check("--write-times", new, expect=f"{ME}=2:{sf}")
        self.assertEqual(rc, 0, out)
        with open(os.path.join(new, "ci_times.tsv" if ME == "Darwin" else "ci_times_linux.tsv")) as f:
            rows = dict(x.split("\t") for x in f.read().splitlines() if not x.startswith("#"))
        self.assertEqual(sorted(rows), ["test_a.sh", "test_b.sh", "test_c.sh", "test_f.py"])  # b and c were not in the run
        self.assertEqual((rows["test_b.sh"], rows["test_c.sh"]), ("90.0", "5.0"))
        self.assertNotEqual(rows["test_a.sh"], "100.0")  # a row in the run is updated

    @unittest.skipUnless(PY312, "--durations needs python 3.12")
    def test_part_json_has_per_test_seconds(self):
        for i in (1, 2):
            with open(os.path.join(self.d, f"p{i}", "part.json")) as f:
                r = json.load(f)
            if "test_f.py" in [x["file"] for x in r["results"]]:
                self.assertEqual(sorted(r["tests"]), ["test.test_f.T.test_x", "test.test_f.T.test_y"])
                return
        self.fail("test_f.py ran in no part")

    def test_write_test_times_merges_and_keeps_rows_outside_the_run(self):
        out = os.path.join(self.t, "tt-" + os.path.basename(os.path.dirname(self.d)))
        old = run_all.ci_test_times_path
        committed = os.path.join(self.t, "committed-tt.tsv")
        with open(committed, "w") as f:
            f.write("# head\ntest.a.T.keep\t5.00\ntest.a.T.upd\t1.00\n")
        run_all.ci_test_times_path = lambda system=None: committed
        self.addCleanup(setattr, run_all, "ci_test_times_path", old)
        recs = [{"system": "Darwin", "results": [], "tests": {"test.a.T.upd": 2.5, "test.a.T.new": 0.25}},
                {"system": "Darwin", "results": []},  # no "tests": contributes nothing
                {"system": "Linux", "results": []}]
        check_parts.write_times(out, recs)
        self.assertEqual(sorted(os.listdir(out)), ["ci_test_times.tsv", "ci_times.tsv", "ci_times_linux.tsv"])
        with open(os.path.join(out, "ci_test_times.tsv")) as f:
            self.assertEqual(f.read(), "# head\ntest.a.T.keep\t5.00\ntest.a.T.new\t0.25\ntest.a.T.upd\t2.50\n")

    def test_write_times_follows_the_records_system(self):
        for i in (1, 2):
            self.edit(i, lambda r: r.update(system=other_system()))
        rc, out = self.check("--write-times", os.path.join(self.t, "both"), expect=f"{other_system()}=2")
        self.assertEqual(rc, 0, out)
        want = ["ci_times.tsv"] if ME == "Linux" else ["ci_times_linux.tsv"]
        if PY312:
            want = sorted(want + [want[0].replace("ci_", "ci_test_")])
        self.assertEqual(sorted(os.listdir(os.path.join(self.t, "both"))), want)

    def test_units_record_every_process(self):
        for i in (1, 2):
            with open(os.path.join(self.d, f"p{i}", "part.json")) as f:
                r = json.load(f)
            self.assertEqual(sorted(u["file"] for u in r["units"]), sorted(x["file"] for x in r["results"]))
            for u in r["units"]:
                self.assertEqual(sorted(u), ["file", "secs", "shard", "status"])
                self.assertIsNone(u["shard"])

    # --set: a subset of the files, run and checked as such
    def set_file(self, *names):
        p = os.path.join(tempfile.mkdtemp(dir=self.t), "set.txt")
        with open(p, "w") as f:
            f.write("# the set\n" + "".join(f"{n}  # why\n" for n in names) + "\n")
        return p

    def test_set_runs_and_checks_only_the_set(self):
        sf = self.set_file("test_a.sh", "test_c.sh", "test_f.py")
        for i in (1, 2):
            r = self.run_part(self.d, i, "cache", "--set", sf)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.d, "p1", "part.json")) as f:
            self.assertEqual(json.load(f)["discovered"], ["test_a.sh", "test_c.sh", "test_f.py"])
        rc, out = self.check(expect=f"{ME}=2:{sf}")
        self.assertEqual(rc, 0, out)
        self.assertIn("3 of 3 discovered files ran", out)
        ran = []
        for i in (1, 2):
            with open(os.path.join(self.d, f"p{i}", "part.json")) as f:
                ran += [x["file"] for x in json.load(f)["results"]]
        ran.sort()
        self.assertEqual(ran, ["test_a.sh", "test_c.sh", "test_f.py"])

    def test_set_naming_a_missing_file_is_an_error(self):
        sf = self.set_file("test_a.sh", "test_nope.sh")
        r = subprocess.run([sys.executable, os.path.join(self.test_dir, "run_all.py"), "--list", "--set", sf],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("test_nope.sh", r.stderr)
        good = subprocess.run([sys.executable, os.path.join(self.test_dir, "run_all.py"), "--list", "--set",
                               self.set_file("test_a.sh")], capture_output=True, text=True, timeout=60)
        self.assertEqual((good.returncode, good.stdout.split()), (0, ["test_a.sh"]))

    def test_record_that_ran_a_file_outside_the_set_is_red(self):
        sf = self.set_file("test_a.sh", "test_c.sh", "test_f.py")  # self.d holds a run of all six files
        self.red("ran but is not in the set", expect=f"{ME}=2:{sf}")

    def test_set_check_names_a_set_file_missing_from_the_checkout(self):
        self.red("the set names test_nope.sh, which is not in this checkout",
                 expect=f"{ME}=2:{self.set_file('test_a.sh', 'test_nope.sh')}")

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

    def test_a_cut_off_part_is_red_and_says_what_it_was_doing(self):
        def cut(r):
            r["finished"] = False
            gone = r["assigned"][-1]
            r["results"] = [x for x in r["results"] if x["file"] != gone]
            r["unfinished"], r["not_run"] = [gone], []
        self.edit(1, cut)
        self.red(f"{ME} part 1: was cut off after 2 of 3 files; still running: ")

    def test_a_record_that_does_not_say_it_finished_is_red(self):
        # every file passed, so nothing else is wrong: cut off before the retries or the last save
        self.edit(1, lambda r: r.update(finished=False))
        self.red(f"{ME} part 1: was cut off after 3 of 3 files")
        self.edit(1, lambda r: r.pop("finished"))
        self.red(f"{ME} part 1: was cut off")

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


def other_system():
    return "Darwin" if ME == "Linux" else "Linux"


def block(text, head):
    """The lines under the line `head`, up to the next line indented as far or less. No comments, no blank lines."""
    lines = [x.split(" #")[0].rstrip() for x in text.split("\n") if x.strip() and not x.lstrip().startswith("#")]
    if lines.count(head) != 1:
        return []
    depth = len(head) - len(head.lstrip())
    out = []
    for x in lines[lines.index(head) + 1:]:
        if len(x) - len(x.lstrip()) <= depth:
            break
        out.append(x)
    return out


# a push to main of a release commit ("release vX.Y.Z", the subject cut-release writes): its v* tag runs the full
# suite at the same commit seconds later, so the main run skips macOS (#702)
RELEASE_PUSH = ("github.event_name == 'push' && github.ref == 'refs/heads/main' && "
                "startsWith(github.event.head_commit.message, 'release v')")


def workflow_problems(text):
    """Every way tests.yml lost a trigger, a part or what makes its last job a check that can't be skipped or fooled."""
    out = []
    on = [x for x in block(text, "on:") if not x.startswith("        description:")]
    if on != ["  pull_request:", "  push:", "    branches: [main]", "    tags: ['v*']", "  schedule:",
              "    - cron: '17 6 * * *'", "  workflow_dispatch:", "    inputs:", "      macos:", "        type: choice",
              "        options: [set, full, pr, none]", "        default: set", "      jobs:", "        type: string",
              "        default: ''", "      macos_runner:", "        type: string", "        default: ''"]:
        out.append(f"triggers: {on}")
    last = block(text, "  complete:")
    # the matrix is one expression holding four macOS shapes (each with the same Linux rows): none (Linux only), then
    # full, then pr, else set. The last job's expectation for macOS uses the same three conditions. Whole-expression
    # regexes, so a changed condition or row is red.
    m = re.search(r"include: >-\n(.*?)\n    defaults:", text, re.S)
    inc = re.fullmatch(r"\$\{\{ fromJSON\((\(.*\)) && '(\[.*\])' \|\| \((\(.*\)) && '(\[.*\])' \|\| "
                       r"\((\(.*\)) && '(\[.*\])' \|\| '(\[.*\])'\)\)\) \}\}",
                       " ".join(m[1].split()) if m else "")
    d = re.search(r"DARWIN: \$\{\{ (\(.*\)) && '([^']*)' \|\| \((\(.*\)) && '([^']*)' \|\| "
                  r"\((\(.*\)) && '([^']*)' \|\| '([^']*)'\)\) \}\}", "\n".join(last))
    if not inc or not d:
        out.append("parts: the matrix include expression or the DARWIN expectation is not in the expected form")
    else:
        if (inc[1], inc[3], inc[5]) != (d[1], d[3], d[5]):
            out.append("parts: the matrix and the last job pick the macOS shape by different conditions")
        for c in (RELEASE_PUSH, "github.event_name == 'workflow_dispatch' && inputs.macos == 'none'"):
            if c not in inc[1]:
                out.append(f"parts: the none shape condition does not mention {c}")
        if d[2] != "none":
            out.append(f"parts (none): the last job expects {d[2]!r} for macOS, not 'none'")
        # renumber so the rest reads the full, pr and set groups at their old places
        inc = (None, inc[3], inc[4], inc[5], inc[6], inc[7], inc[2])
        d = (None, d[3], d[4], d[5], d[6], d[7])
        for c in ("push", "schedule", "workflow_dispatch", "inputs.macos == 'full'"):
            if c not in inc[1]:
                out.append(f"parts: the full shape condition does not mention {c}")
        for c in ("github.event_name == 'pull_request' && !startsWith(github.head_ref, 'integ/')",
                  "inputs.macos == 'pr'"):
            if c not in inc[3]:
                out.append(f"parts: the pr shape condition does not mention {c}")
        linux = re.search(r"--expect Linux=(\d+)", "\n".join(last))
        run = "\n".join(last)
        if ('mac=(--expect "$DARWIN")' not in run or 'if [ "$DARWIN" = none ]; then mac=(); fi' not in run
                or '"${mac[@]}" --expect Linux=' not in run or not linux):
            out.append("parts: the last job does not pass --expect \"$DARWIN\" (none: no macOS) and --expect Linux=N")
        try:
            none_rows = json.loads(inc[6])
        except ValueError:
            none_rows = None
        if linux and none_rows != [{"os": "ubuntu-latest", "part": f"{i}/{linux[1]}", "id": i}
                                   for i in range(1, int(linux[1]) + 1)]:
            out.append(f"parts (none): the matrix has {none_rows}, the last job expects only the Linux parts")
        shapes = {}
        for shape, rows, expect in (("full", inc[2], d[2]), ("pr", inc[4], d[4]), ("set", inc[5], d[5])):
            em = re.fullmatch(r"Darwin=(\d+)(?::(\S+))?", expect)
            try:
                rows = json.loads(rows)
            except ValueError:
                rows = None
            if not em or not linux or not rows:
                out.append(f"parts ({shape}): unreadable matrix rows or expectation {expect!r}")
                continue
            n, setf, nl = int(em[1]), em[2], int(linux[1])
            shapes[shape] = (n, setf)
            want = [{"os": "macos-latest", "part": f"{i}/{n}", "id": i, **({"set": setf} if setf else {})}
                    for i in range(1, n + 1)]
            want += [{"os": "ubuntu-latest", "part": f"{i}/{nl}", "id": i} for i in range(1, nl + 1)]
            if rows != want:
                out.append(f"parts ({shape}): the matrix has {rows}, the last job expects {want}")
        if shapes.get("full", (0, None))[1] or shapes.get("set", (0, None))[1] != "test/macos_set.txt":
            out.append("parts: the full shape must not use a set and the set shape must use test/macos_set.txt")
        if "pr" in shapes and shapes["pr"] != (1, "test/macos_pr_set.txt"):
            out.append(f"parts (pr): a pull request runs one macOS job of test/macos_pr_set.txt, not {shapes['pr']}")
    if "--no-shard" in text:
        out.append("--no-shard is back")
    # whole lines, so a step's deeper-indented `if: always()` never stands in for the job's own
    for x in ("    name: suite complete", "    needs: [suite]", "    if: always()",
              "          RESULT: ${{ needs.suite.result }}"):
        if last.count(x) != 1:
            out.append(f"last job: no line {x.strip()!r} at its place")
    step = block("\n".join(last), "      - name: Every test file ran exactly once per system and passed")
    run = block("\n".join(step), "        run: |")
    pipe = [i for i, x in enumerate(run) if "check_parts.py" in x]
    if "        if: always()" not in step:
        out.append("last step: not always run")
    if len(pipe) != 1 or "          set -o pipefail" not in run[:pipe[0]]:
        out.append("last step: no pipefail before the check, so tee hides its exit code")
    if '--result "$RESULT"' not in "\n".join(run):
        out.append("last step: the parts' job result is not passed on")
    if "continue-on-error" in text:
        out.append("continue-on-error")
    # a part that runs out of time still leaves its logs
    limits = [re.search(r"^ +timeout-minutes: \$\{\{ matrix\.os == 'macos-latest' && (\d+) \|\| (\d+) \}\}$", x, re.M)
              for x in (text, "\n".join(block(text, "      - name: Test suite")))]
    if not all(limits) or any(int(limits[1][i]) > int(limits[0][i]) - 2 for i in (1, 2)):
        out.append("test step: no time limit below the job's")
    for name, when in (("      - name: Collect logs of failing files",
                        "always() && (steps.suite.outcome != 'success' || steps.flaky.outputs.any == '1')"),
                       ("      - uses: actions/upload-artifact@v7\n        if: always() && steps.collect",
                        "always() && steps.collect.outcome != 'skipped'")):
        at = text.find(name)
        if at < 0 or "\n        if: %s\n" % when not in text[at:at + 300]:
            out.append("logs: a step does not run after a time limit")
    if text.count("\n        id: suite\n") != 1:
        out.append("logs: no step has the id suite")
    return out


class Workflow(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, ".github", "workflows", "tests.yml")) as f:
            self.text = f.read()

    def test_macos_set_file(self):
        with open(os.path.join(HERE, "macos_set.txt")) as f:
            names = [x.strip() for x in f.read().splitlines() if x.strip() and not x.startswith("#")]
        self.assertEqual(len(names), len(set(names)), "duplicate names")
        self.assertEqual([n for n in names if n not in run_all.discover()], [])
        self.assertEqual(names, sorted(names))
        self.assertEqual(run_all.load_set(os.path.join(HERE, "macos_set.txt")), names)
        self.assertIn("test/macos_set.txt", self.text)

    def test_macos_pr_set_file(self):
        with open(os.path.join(HERE, "macos_pr_set.txt")) as f:
            names = [x.strip() for x in f.read().splitlines() if x.strip() and not x.startswith("#")]
        whole = run_all.load_set(os.path.join(HERE, "macos_set.txt"))
        self.assertTrue(names, "a pull request runs no macOS test")
        self.assertEqual(names, sorted(set(names)))
        self.assertEqual([n for n in names if n not in whole], [], "not in test/macos_set.txt")
        self.assertEqual(run_all.load_set(os.path.join(HERE, "macos_pr_set.txt")), names)
        self.assertIn("test/macos_pr_set.txt", self.text)

    def test_readme_lists_what_a_pull_request_no_longer_runs_on_macos(self):
        whole = run_all.load_set(os.path.join(HERE, "macos_set.txt"))
        pr = run_all.load_set(os.path.join(HERE, "macos_pr_set.txt"))
        with open(os.path.join(ROOT, "README.md")) as f:
            line = [x for x in f.read().splitlines() if x.startswith("A pull request that is not from an `integ/` branch")]
        self.assertEqual(len(line), 1, "the README paragraph is missing")
        self.assertEqual(re.findall(r"`(test_[^`]+)`", line[0]), [n for n in whole if n not in pr])

    def test_workflow_is_whole(self):
        self.assertEqual(workflow_problems(self.text), [])

    def test_each_broken_copy_is_red(self):
        job_if = "    needs: [suite]\n    if: always()\n"
        for name, old, new, want in (
                ("step limit removed", "        timeout-minutes: ${{ matrix.os == 'macos-latest' && 40 || 16 }}\n", "",
                 "test step"),
                ("step limit at the job's", "&& 40 || 16", "&& 45 || 16", "test step"),
                ("suite id removed", "        id: suite\n", "", "id suite"),
                ("collect not after a cancel", "if: always() && (steps.suite", "if: failure() && (steps.suite", "logs"),
                ("upload not after a cancel", "if: always() && steps.collect", "if: failure() && steps.collect", "logs"),
                ("pipefail removed", "          set -o pipefail\n", "", "pipefail"),
                ("pipefail off", "set -o pipefail", "set +o pipefail", "pipefail"),
                ("job if removed", job_if, "    needs: [suite]\n", "'if: always()'"),
                ("job if changed", job_if, "    needs: [suite]\n    if: success()\n", "'if: always()'"),
                ("needs removed", "    needs: [suite]\n", "", "'needs: [suite]'"),
                ("main removed", "    branches: [main]\n", "", "triggers"),
                ("every branch", "    branches: [main]\n", "    branches: ['**']\n", "triggers"),
                ("tags removed", "    tags: ['v*']\n", "", "triggers"),
                ("pull_request removed", "\n  pull_request:\n", "\n", "triggers"),
                ("result not passed", ' --result "$RESULT"', "", "job result"),
                ("full part dropped", '{"os":"macos-latest","part":"2/10","id":2},', "", "parts (full)"),
                ("set part dropped", '{"os":"macos-latest","part":"2/10","id":2,"set":"test/macos_set.txt"},', "", "parts (set)"),
                ("full expect changed", "'Darwin=10'", "'Darwin=11'", "parts (full)"),
                ("set expect count changed", "Darwin=10:test/macos_set.txt", "Darwin=9:test/macos_set.txt", "parts (set)"),
                ("set expect loses the set", "Darwin=10:test/macos_set.txt", "Darwin=10", "parts (set)"),
                ("linux expect changed", "--expect Linux=26", "--expect Linux=25", "parts ("),
                ("condition differs in the last job", "inputs.macos == 'full')) && 'Darwin=10'",
                 "inputs.macos == 'set')) && 'Darwin=10'", "different conditions"),
                ("schedule removed", "  schedule:\n    - cron: '17 6 * * *'\n", "", "triggers"),
                ("dispatch input removed", "        options: [set, full, pr, none]\n", "", "triggers"),
                ("pr input dropped", "options: [set, full, pr, none]", "options: [set, full, none]", "triggers"),
                ("none input dropped", "options: [set, full, pr, none]", "options: [set, full, pr]", "triggers"),
                ("none runs a macOS job", "'[{\"os\":\"ubuntu-latest\"",
                 "'[{\"os\":\"macos-latest\",\"part\":\"1/1\",\"id\":1},{\"os\":\"ubuntu-latest\"", "parts (none)"),
                ("none expects macOS", "&& 'none' ||", "&& 'Darwin=10' ||", "parts (none)"),
                ("none condition differs in the last job", "inputs.macos == 'none')) && 'none'",
                 "inputs.macos == 'full')) && 'none'", "different conditions"),
                ("tag pushes lose macOS", "fromJSON(((github.event_name == 'push' && github.ref == 'refs/heads/main' && ",
                 "fromJSON(((github.event_name == 'push' && ", "none shape condition"),
                ("none still expects macOS records", '          if [ "$DARWIN" = none ]; then mac=(); fi', "",
                 "(none: no macOS)"),
                ("pr runs two macOS jobs", '{"os":"macos-latest","part":"1/1","id":1,"set":"test/macos_pr_set.txt"}',
                 '{"os":"macos-latest","part":"1/2","id":1,"set":"test/macos_pr_set.txt"},'
                 '{"os":"macos-latest","part":"2/2","id":2,"set":"test/macos_pr_set.txt"}', "parts (pr)"),
                ("pr expect changed", "'Darwin=1:test/macos_pr_set.txt'", "'Darwin=2:test/macos_pr_set.txt'", "parts (pr)"),
                ("pr expect loses its set", "'Darwin=1:test/macos_pr_set.txt'", "'Darwin=1'", "parts (pr)"),
                ("pr runs the whole set", "test/macos_pr_set.txt\"}", "test/macos_set.txt\"}", "parts (pr)"),
                ("integ PRs cut to one job", "\n          || (((github.event_name == 'pull_request' && !startsWith(github.head_ref, 'integ/'))",
                 "\n          || (((github.event_name == 'pull_request')", "pr shape condition"),
                ("pr condition differs in the last job", "inputs.macos == 'pr')) && 'Darwin=1",
                 "inputs.macos == 'set')) && 'Darwin=1", "different conditions"),
                ("no-shard back", "python3 test/run_all.py ${JOBS", "python3 test/run_all.py --no-shard ${JOBS", "--no-shard")):
            with self.subTest(name):
                self.assertEqual(self.text.count(old), 1, "the text to break is not there exactly once")
                found = workflow_problems(self.text.replace(old, new))
                self.assertTrue(any(want in p for p in found), found)


class Caps(unittest.TestCase):
    """A file listed in test/ci_caps.tsv gets the larger of -t and its own seconds; every other file keeps -t (#909)."""

    def run_tree(self, caps):
        t = tempfile.mkdtemp(prefix="ci-caps.")
        self.addCleanup(shutil.rmtree, t, ignore_errors=True)
        d = os.path.join(t, "test")
        os.makedirs(d)
        shutil.copy(os.path.join(HERE, "run_all.py"), d)
        open(os.path.join(d, "__init__.py"), "w").close()
        for n in ("slow", "other"):
            with open(os.path.join(d, f"test_{n}.sh"), "w") as f:
                f.write("sleep 3\n")
        if caps is not None:
            with open(os.path.join(d, "ci_caps.tsv"), "w") as f:
                f.write(caps)
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(t, "cache"))
        r = subprocess.run([sys.executable, os.path.join(d, "run_all.py"), "-j", "2", "-t", "1", "-o", os.path.join(t, "o")],
                           env=env, capture_output=True, text=True, timeout=120)
        with open(os.path.join(t, "o", "results.tsv")) as f:
            return {p[0]: p[1] for p in (line.rstrip("\n").split("\t") for line in f) if len(p) > 1}, r

    def test_a_listed_file_outlasts_the_default_and_others_do_not(self):
        got, r = self.run_tree("# file<TAB>secs\ntest_slow.sh\t60\n")
        self.assertEqual(got.get("test_slow.sh"), "PASS", r.stdout + r.stderr)
        self.assertEqual(got.get("test_other.sh"), "TIMEOUT", r.stdout + r.stderr)

    def test_control_no_list_both_time_out(self):
        got, r = self.run_tree(None)
        self.assertEqual((got.get("test_slow.sh"), got.get("test_other.sh")), ("TIMEOUT", "TIMEOUT"), r.stdout + r.stderr)

    def test_a_listed_cap_never_lowers_t(self):
        self.assertEqual(run_all.file_cap("test_x.sh", 900.0, {"test_x.sh": 60.0}), 900.0)
        self.assertEqual(run_all.file_cap("test_x.sh", 900.0, {"test_x.sh": 1500.0}), 1500.0)
        self.assertEqual(run_all.file_cap("test_y.sh", 900.0, {"test_x.sh": 1500.0}), 900.0)

    def test_the_committed_list_holds_desks_restart_and_only_real_files(self):
        caps = run_all.load_caps()
        self.assertGreaterEqual(caps.get("test_desks_restart.sh", 0), 1500)
        self.assertEqual(sorted(set(caps) - set(run_all.discover())), [])


class Shapes(unittest.TestCase):
    """The matrix and the last job's expectation, evaluated for each event the way GitHub would (#702)."""

    def setUp(self):
        from test_ci_concurrency import eval_expr
        with open(os.path.join(ROOT, ".github", "workflows", "tests.yml")) as f:
            text = f.read()
        m = re.search(r"include: >-\n\s*\$\{\{ fromJSON\((.*)\) \}\}\n    defaults:", text, re.S)
        d = re.search(r"DARWIN: \$\{\{ (.*) \}\}", text)
        self.assertTrue(m and d, "matrix or DARWIN not found")
        self.shape = lambda ctx: (json.loads(eval_expr(" ".join(m[1].split()), ctx)), eval_expr(d[1], ctx))

    def ctx(self, event, ref="refs/heads/main", message="", macos="", head_ref=""):
        return {"github.event_name": event, "github.ref": ref, "github.event.head_commit.message": message,
                "inputs.macos": macos, "github.head_ref": head_ref}

    def macos(self, ctx):
        rows, darwin = self.shape(ctx)
        self.assertEqual(len([r for r in rows if r["os"] == "ubuntu-latest"]), 26)
        return [r["part"] + (":" + r["set"] if "set" in r else "") for r in rows if r["os"] == "macos-latest"], darwin

    def test_release_commit_on_main_runs_linux_only(self):
        for msg in ("release v1.0.15", "release v1.0.15 (fixes #702)\n\nbody"):
            with self.subTest(msg):
                self.assertEqual(self.macos(self.ctx("push", message=msg)), ([], "none"))

    def test_its_tag_runs_the_full_suite_on_macos(self):
        full = ([f"{i}/10" for i in range(1, 11)], "Darwin=10")
        self.assertEqual(self.macos(self.ctx("push", "refs/tags/v1.0.15", "release v1.0.15")), full)

    def test_other_pushes_to_main_and_the_nightly_run_stay_full(self):
        full = ([f"{i}/10" for i in range(1, 11)], "Darwin=10")
        for ctx in (self.ctx("push", message="ci: split the parts (refs #702)"),
                    self.ctx("push", message="tests: release vs nightly shapes"),
                    self.ctx("schedule", message=""), self.ctx("workflow_dispatch", "refs/heads/x", macos="full")):
            with self.subTest(ctx):
                self.assertEqual(self.macos(ctx), full)

    def test_manual_none_reproduces_the_release_shape(self):
        self.assertEqual(self.macos(self.ctx("workflow_dispatch", "refs/heads/x", macos="none")), ([], "none"))

    def test_the_macos_jobs_run_every_file_once(self):
        """The files the matrix's own macOS jobs run, against the list itself and what five parts ran before (#611)."""
        times, quiet = run_all.load_times(run_all.ci_times_path("Darwin")), run_all.load_quiet()
        for shape, files in (("full", run_all.discover()), ("set", run_all.load_set(os.path.join(HERE, "macos_set.txt")))):
            rows, _ = self.macos(self.ctx("workflow_dispatch", "refs/heads/x", macos=shape))
            ran = []
            for row in rows:
                i, n = (int(x) for x in row.split(":")[0].split("/"))
                ran += run_all.split_parts(files, n, times, quiet, 4)[i - 1]
            before = [f for p in run_all.split_parts(files, 5, times, quiet, 4) for f in p]
            with self.subTest(shape):
                self.assertEqual(len(rows), 10)
                self.assertGreater(len(files), 40)
                self.assertEqual(sorted(ran), sorted(files), "a file runs twice or not at all")
                self.assertEqual(sorted(ran), sorted(before), "not the files the five parts ran")

    def test_pull_requests_keep_their_shapes(self):
        pr = (["1/1:test/macos_pr_set.txt"], "Darwin=1:test/macos_pr_set.txt")
        self.assertEqual(self.macos(self.ctx("pull_request", "refs/pull/1/merge", "release v9.9.9",
                                             head_ref="fix/x")), pr)
        setshape = self.macos(self.ctx("pull_request", "refs/pull/1/merge", head_ref="integ/x"))
        self.assertEqual(setshape[1], "Darwin=10:test/macos_set.txt")
        self.assertEqual(len(setshape[0]), 10)


if __name__ == "__main__":
    unittest.main()
