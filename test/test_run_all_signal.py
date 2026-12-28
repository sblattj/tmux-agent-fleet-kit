#!/usr/bin/env python3
"""run_all.py on SIGTERM (issue #251): it stops every child, writes the partial summary and exits, within a bound.

Each case copies run_all.py into a fresh mktemp -d tree next to stub test files that start a background `sleep` (in
their own process group) and record its pid, runs it with a private XDG_CACHE_HOME (the real timings cache is never
touched), signals it, and polls (bounded, no fixed sleeps) until it exits.

- a burst of TERMs while handlers run: before #251 a nested handler blocked on LIVE_LOCK held by its outer frame and
  the runner never exited (about half of the runs), so the burst case loops several times.
- a TERM the kernel gives a worker thread (#961): the main thread sat in an untimed join and never ran the
  handler; Linux only, since it aims the signal at a thread through /proc/<pid>/task.
- more files than -j: before #251 the worker whose child was just killed started the next file, whose child outlived
  the runner.
- a file that ignores TERM and leaves a process in its own session naming its TMPDIR: the KILL escalation and the
  TMPDIR reap both have to run, and the runner still exits well inside its 20 s cap.
- no signal at all: a file that times out and a file that passes, each leaving a backgrounded grandchild in its
  group and one in its own session that only its environment (TMPDIR) ties to the file, like a test's scratch tmux
  server and the fleet CLIs in its panes. Before, the per-file kill missed the second kind and a passing file was
  never reaped, so those processes outlived the run.
- the reap is scoped: processes outside the file's tree whose TMPDIR is a similar path (the file's TMPDIR plus a
  suffix, or the shared parent temp dir every lane and suite uses) survive it.

RUN_ALL_UNDER_TEST=path/to/run_all.py runs the cases against another copy (to show the old one red).

Run: python3 -m unittest test/test_run_all_signal.py
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_ALL = os.environ.get("RUN_ALL_UNDER_TEST") or os.path.join(HERE, "run_all.py")
EXIT_BOUND = 25.0  # run_all's own hard cap is 20 s; a fixed runner exits in about 1 s
BURST_ROUNDS = 12


def wait_for(pred, secs, step=0.05):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class RunAllSignal(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tafk-runall-sig.")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.pids = []
        self.runners = []
        self.addCleanup(self._kill_leftovers)

    def _kill_leftovers(self):
        for p in self.runners:
            if p.poll() is None:
                p.kill()
                p.wait(5)
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

    def tree(self, n_slow, tag):
        d = os.path.join(self.root, tag)
        os.makedirs(os.path.join(d, "test"))
        shutil.copy(RUN_ALL, os.path.join(d, "test", "run_all.py"))
        for i in range(n_slow):
            with open(os.path.join(d, "test", f"test_slow_{i}.sh"), "w") as f:
                f.write(f"#!/bin/bash\nsleep 300 &\necho $! > {d}/pid.{i}\nwait\n")
        return d

    def recorded(self, d):
        out = []
        for n in sorted(os.listdir(d)):
            if n.startswith("pid."):
                with open(os.path.join(d, n)) as f:
                    s = f.read().strip()
                if s.isdigit():
                    out.append(int(s))
        self.pids += [p for p in out if p not in self.pids]
        return out

    def start(self, d, jobs):
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(d, "cache"), FLEET_STATE=os.path.join(d, "state"))
        log = open(os.path.join(d, "runner.log"), "wb")
        self.addCleanup(log.close)
        p = subprocess.Popen([sys.executable, os.path.join(d, "test", "run_all.py"), "-j", str(jobs), "-o",
                              os.path.join(d, "out")], cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT)
        self.runners.append(p)
        return p

    def assert_exited_clean(self, d, p, label):
        """The #251 failure itself: run_all exits within the bound with 128+TERM and leaves no child running."""
        t0 = time.monotonic()
        exited = wait_for(lambda: p.poll() is not None, EXIT_BOUND)
        with open(os.path.join(d, "runner.log")) as f:
            log = f.read()
        self.assertTrue(exited, f"{label}: run_all still running {EXIT_BOUND:g}s after SIGTERM\n{log}")
        pids = self.recorded(d)
        wait_for(lambda: not [x for x in pids if alive(x)], 5)
        left = [x for x in pids if alive(x)]
        self.assertEqual(left, [], f"{label}: child processes left running after run_all exited\n{log}")
        self.assertEqual(p.returncode, 128 + signal.SIGTERM, f"{label}: exit code\n{log}")
        self.assertLess(time.monotonic() - t0, EXIT_BOUND)

    def assert_summary(self, d, label, never=0):
        """The partial summary: the STOPPED verdict line and a results.tsv row per stopped file and per file that never
        ran (`never` of them). -> the stopped rows."""
        with open(os.path.join(d, "runner.log")) as f:
            log = f.read()
        self.assertIn("run_all: STOPPED by signal 15:", log, f"{label}: no partial summary\n{log}")
        tsv = os.path.join(d, "out", "results.tsv")
        self.assertTrue(os.path.exists(tsv), f"{label}: no results.tsv\n{log}")
        with open(tsv) as f:
            rows = [line.split("\t") for line in f.read().splitlines()]
        stopped = [r for r in rows if r[1] == "STOPPED"]
        self.assertTrue(stopped, f"{label}: results.tsv rows {rows}")
        self.assertEqual([r[1] for r in rows if r not in stopped], ["NOT-RUN"] * never, f"{label}: results.tsv rows {rows}")
        with open(os.path.join(d, "out", "part.json")) as f:
            self.assertIs(json.load(f)["finished"], False, f"{label}: a stopped run's record says it finished")
        return stopped

    def test_burst_of_terms_exits_and_stops_every_child(self):
        for r in range(BURST_ROUNDS):
            d = self.tree(3, f"burst{r}")
            p = self.start(d, jobs=3)
            self.assertTrue(wait_for(lambda: len(self.recorded(d)) == 3, 30), f"round {r}: stubs never started")
            for _ in range(20):
                if p.poll() is not None:
                    break
                os.kill(p.pid, signal.SIGTERM)
            self.assert_exited_clean(d, p, f"burst round {r}")
        for r in range(BURST_ROUNDS):
            rows = self.assert_summary(os.path.join(self.root, f"burst{r}"), f"burst round {r}")
            self.assertEqual(len(rows), 3, f"burst round {r}: {rows}")

    @unittest.skipUnless(os.path.isdir("/proc/self/task"), "needs Linux /proc/<pid>/task to aim a TERM at a thread")
    def test_a_term_the_kernel_gives_a_worker_thread_still_stops_the_runner(self):
        """#961: the kernel hands a process-wide signal to any thread; one that landed on a worker only marked the
        handler pending, and the main thread, parked in an untimed join, never woke to run it until the files ended
        (here 300 s). kill() on a worker's thread id sends a process-wide TERM that Linux gives that thread first."""
        d = self.tree(2, "thread")
        p = self.start(d, jobs=2)
        self.assertTrue(wait_for(lambda: len(self.recorded(d)) == 2, 30), "stubs never started")
        tids = [int(t) for t in os.listdir(f"/proc/{p.pid}/task") if int(t) != p.pid]
        self.assertTrue(tids, "run_all has no worker threads")
        os.kill(tids[0], signal.SIGTERM)
        self.assert_exited_clean(d, p, "TERM on a worker thread")
        rows = self.assert_summary(d, "TERM on a worker thread")
        self.assertEqual(len(rows), 2, rows)

    def test_term_ignoring_and_detached_children_are_killed_within_bound(self):
        d = self.tree(0, "stubborn")
        with open(os.path.join(d, "test", "test_stubborn.sh"), "w") as f:
            f.write("#!/bin/bash\n"
                    "trap '' TERM\n"  # bash and its sleep (which inherits the ignore) need the KILL step
                    f"{sys.executable} -c 'import os, time; os.setsid(); time.sleep(300)' \"$TMPDIR/detached\" &\n"
                    f"echo $! > {d}/pid.detached\n"
                    "sleep 300 &\n"
                    f"echo $! > {d}/pid.ignore\n"
                    "wait\n")
        p = self.start(d, jobs=1)
        self.assertTrue(wait_for(lambda: len(self.recorded(d)) == 2, 30), "stubborn stub never started")
        t0 = time.monotonic()
        os.kill(p.pid, signal.SIGTERM)
        self.assert_exited_clean(d, p, "stubborn")
        self.assertLess(time.monotonic() - t0, 15, "stop path took longer than TERM 5 s + KILL + reap")
        rows = self.assert_summary(d, "stubborn")
        self.assertEqual([r[0] for r in rows], ["test_stubborn.sh"], rows)

    def test_timed_out_and_passing_files_leave_no_grandchildren(self):
        d = self.tree(0, "leaky")
        # the escaped child's argv never names TMPDIR: only its environment ties it to the file
        escape = f"{sys.executable} -c 'import os, time; os.setsid(); time.sleep(300)' &\n"
        for name, tail in (("test_hangs.sh", "wait\n"), ("test_leaks.sh", "exit 0\n")):
            tag = name[5:-3]
            with open(os.path.join(d, "test", name), "w") as f:
                f.write("#!/bin/bash\n"
                        f"sleep 300 &\necho $! > {d}/pid.{tag}.plain\n"
                        f"{escape}echo $! > {d}/pid.{tag}.escaped\n" + tail)
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(d, "cache"))
        log = open(os.path.join(d, "runner.log"), "wb")
        self.addCleanup(log.close)
        p = subprocess.Popen([sys.executable, os.path.join(d, "test", "run_all.py"), "-j", "2", "-t", "3", "-o",
                              os.path.join(d, "out")], cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT)
        self.runners.append(p)
        exited = wait_for(lambda: p.poll() is not None, 60)
        with open(os.path.join(d, "runner.log")) as f:
            out = f.read()
        self.assertTrue(exited, f"run_all never finished\n{out}")
        pids = self.recorded(d)
        self.assertEqual(len(pids), 4, f"stubs did not record their children\n{out}")
        wait_for(lambda: not [x for x in pids if alive(x)], 5)
        self.assertEqual([x for x in pids if alive(x)], [], f"grandchildren outlived run_all\n{out}")
        with open(os.path.join(d, "out", "results.tsv")) as f:
            rows = sorted(tuple(line.split("\t")[:2]) for line in f.read().splitlines())
        self.assertEqual(rows, [("test_hangs.sh", "TIMEOUT"), ("test_leaks.sh", "PASS")], out)
        self.assertEqual(p.returncode, 1, out)

    def test_reap_spares_processes_with_a_similar_tmpdir(self):
        d = self.tree(0, "scoped")
        with open(os.path.join(d, "test", "test_scoped.sh"), "w") as f:
            f.write("#!/bin/bash\n"
                    f"echo \"$TMPDIR\" > {d}/tmpdir.tmp && mv {d}/tmpdir.tmp {d}/tmpdir\n"
                    f"for _ in $(seq 1200); do [ -f {d}/go ] && exit 0; sleep 0.05; done\nexit 1\n")
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(d, "cache"))
        log = open(os.path.join(d, "runner.log"), "wb")
        self.addCleanup(log.close)
        p = subprocess.Popen([sys.executable, os.path.join(d, "test", "run_all.py"), "-j", "1", "-o",
                              os.path.join(d, "out")], cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT)
        self.runners.append(p)
        tmpdir_file = os.path.join(d, "tmpdir")
        self.assertTrue(wait_for(lambda: os.path.exists(tmpdir_file), 30), "stub never reported its TMPDIR")
        with open(tmpdir_file) as f:
            tmp = f.read().strip().rstrip("/")
        siblings = []
        for other in (tmp + "x/", tmp + "-other/", os.path.dirname(tmp) + "/"):
            sib = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", other],
                                   env=dict(os.environ, TMPDIR=other), start_new_session=True)
            self.pids.append(sib.pid)
            siblings.append((other, sib))
        open(os.path.join(d, "go"), "w").close()
        self.assertTrue(wait_for(lambda: p.poll() is not None, 60), "run_all never finished")
        with open(os.path.join(d, "runner.log")) as f:
            out = f.read()
        self.assertEqual(p.returncode, 0, out)
        for other, sib in siblings:
            self.assertIsNone(sib.poll(), f"the reap of {tmp} killed a process with TMPDIR={other}\n{out}")
            sib.kill()
            sib.wait(5)

    def test_term_with_queued_files_starts_nothing_new(self):
        d = self.tree(3, "queued")
        p = self.start(d, jobs=1)
        self.assertTrue(wait_for(lambda: len(self.recorded(d)) == 1, 30), "first stub never started")
        os.kill(p.pid, signal.SIGTERM)
        self.assert_exited_clean(d, p, "queued")
        rows = self.assert_summary(d, "queued", never=2)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(len(self.recorded(d)), 1, "a queued file started after SIGTERM")
        with open(os.path.join(d, "runner.log")) as f:
            self.assertIn("1 stopped, 2 not started", f.read())

    def kill_midway(self, tag, stubs, ready, *args, start=None):
        """START: python code that starts the runner instead of the plain command. Run these stub files, SIGKILL the runner (no handler runs) once `ready(d)`, -> (dir, rows, part.json)."""
        d = self.tree(0, tag)
        for name, body in stubs.items():
            with open(os.path.join(d, "test", name), "w") as f:
                f.write(body.replace("$D", d))
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(d, "cache"), FLEET_STATE=os.path.join(d, "state"))
        with open(os.path.join(d, "runner.log"), "wb") as log:
            runner = ["-c", start, os.path.join(d, "test")] if start else [os.path.join(d, "test", "run_all.py")]
            p = subprocess.Popen([sys.executable, *runner, "-o", os.path.join(d, "out"),
                                  *args], cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.runners.append(p)
        ok = wait_for(lambda: ready(d), 30)
        p.kill()
        p.wait(10)
        self.recorded(d)
        with open(os.path.join(d, "runner.log")) as f:
            self.assertTrue(ok, f.read())
        with open(os.path.join(d, "out", "results.tsv")) as f:
            rows = {x.split("\t")[0]: x.split("\t")[1] for x in f.read().splitlines()}
        with open(os.path.join(d, "out", "part.json")) as f:
            part = json.load(f)
        return d, rows, part  # a kill in the middle of a save may leave its temp file, which nothing reads

    HANG = "sleep 300 &\necho $! > $D/pid.hang\necho hanging\nwait\n"

    def saved(self, d):
        try:
            with open(os.path.join(d, "out", "results.tsv")) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def test_a_killed_run_leaves_what_passed_what_failed_and_what_never_ran(self):
        """#611: GitHub's Mac parts were cut off with no results at all. Results are saved after every file."""
        d, rows, part = self.kill_midway(
            "killed", {"test_a_ok.sh": "true\n", "test_b_bad.sh": "exit 3\n", "test_c_hang.sh": self.HANG,
                       "test_d_never.sh": "true\n"},
            lambda d: "test_b_bad.sh\tFAIL" in self.saved(d) and self.recorded(d), "-j", "1")
        self.assertEqual(rows, {"test_a_ok.sh": "PASS", "test_b_bad.sh": "FAIL", "test_c_hang.sh": "UNFINISHED",
                                "test_d_never.sh": "NOT-RUN"})
        self.assertIs(part["finished"], False)
        self.assertEqual({x["file"]: x["status"] for x in part["results"]}, {"test_a_ok.sh": "PASS", "test_b_bad.sh": "FAIL"})
        self.assertEqual((part["unfinished"], part["not_run"]), (["test_c_hang.sh"], ["test_d_never.sh"]))
        with open(os.path.join(d, "out", "test_c_hang.sh.log")) as f:
            self.assertEqual(f.read(), "hanging\n", "the log of the file that was running")

    def test_a_kill_in_the_first_file_or_in_a_retry_is_not_a_finished_run(self):
        d, rows, part = self.kill_midway("first", {"test_a_hang.sh": self.HANG, "test_b.sh": "true\n"},
                                         lambda d: self.recorded(d) and "UNFINISHED" in self.saved(d), "-j", "1")
        self.assertEqual((rows, part["finished"]), ({"test_a_hang.sh": "UNFINISHED", "test_b.sh": "NOT-RUN"}, False))
        d, rows, part = self.kill_midway(
            "retry", {"test_a.sh": "true\n", "test_b.sh": "[ -e $D/again ] || { touch $D/again; exit 1; }\n" + self.HANG},
            lambda d: self.recorded(d), "-j", "1", "--retry-failed")
        self.assertEqual((rows, part["finished"]), ({"test_a.sh": "PASS", "test_b.sh": "FAIL"}, False))

    def test_a_kill_while_it_waits_for_a_quiet_mac_names_every_file_as_not_run(self):
        # the real program, on a Mac that is never quiet; the stub slot is what makes it share the machine
        slot = "state_dir = default_holder = lambda: ''\ninherited_slot = lambda *_a: (None, {'jobs': 8})\n"
        start = ("import os, runpy, sys; os.environ.pop('GITHUB_ACTIONS', None); os.environ.pop('FLEET_TEST_SLOT_JOBS', None)\n"
                 "os.getloadavg = lambda: (1e6, 1e6, 1e6)\ntest = sys.argv.pop(1)\nos.mkdir('bin')\n"
                 f"open('bin/fleet-test-slot', 'w').write({slot!r})\n"
                 "runpy.run_path(os.path.join(test, 'run_all.py'), run_name='__main__')")

        def waiting(d):
            with open(os.path.join(d, "runner.log")) as f:
                return "waiting for a quiet Mac" in f.read()
        d, rows, part = self.kill_midway("waits", {"test_a.sh": "true\n", "test_b.sh": "true\n"}, waiting, "-j", "8",
                                         start=start)
        self.assertEqual(rows, {"test_a.sh": "NOT-RUN", "test_b.sh": "NOT-RUN"})
        self.assertEqual((part["finished"], part["results"], part["not_run"]), (False, [], ["test_a.sh", "test_b.sh"]))

    def test_a_split_file_with_a_piece_missing_never_reads_as_passed(self):
        d, rows, part = self.kill_midway(
            "split", {"__init__.py": "", "ci_times.tsv": "test_big.py\t40\n", "ci_times_linux.tsv": "test_big.py\t40\n",
                      "test_big.py": "import subprocess, unittest\nclass T(unittest.TestCase):\n"
                                     "    def test_a(self): pass\n    def test_b(self):\n"
                                     "        p = subprocess.Popen(['sleep', '300'])\n"
                                     "        open('$D/pid.big', 'w').write(str(p.pid))\n        p.wait()\n"},
            lambda d: self.recorded(d) and "PASS    test_big.py#" in open(os.path.join(d, "runner.log")).read(), "-j", "2")
        self.assertEqual(rows, {"test_big.py": "UNFINISHED"})
        self.assertEqual((part["finished"], part["results"], part["unfinished"]), (False, [], ["test_big.py"]))

    def test_a_used_dir_never_keeps_the_earlier_runs_record(self):
        # the second run is killed while it still plans: listing the big file's tests hangs
        hang = "import os, time\nopen('$D/pid.plan', 'w').write(str(os.getpid()))\ntime.sleep(300)\n"
        d = self.tree(0, "reused")
        os.mkdir(os.path.join(d, "out"))
        for n in ("results.tsv", "part.json"):
            with open(os.path.join(d, "out", n), "w") as f:
                f.write('{"finished": true}')
        for n, text in (("__init__.py", ""), ("ci_times.tsv", "test_big.py\t400\n"),
                        ("ci_times_linux.tsv", "test_big.py\t400\n"), ("test_big.py", hang.replace("$D", d))):
            with open(os.path.join(d, "test", n), "w") as f:
                f.write(text)
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(d, "cache"), FLEET_STATE=os.path.join(d, "state"))
        p = subprocess.Popen([sys.executable, os.path.join(d, "test", "run_all.py"), "-o", os.path.join(d, "out")],
                             cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.runners.append(p)
        self.assertTrue(wait_for(lambda: self.recorded(d), 30), "it never got to planning")
        p.kill()
        p.wait(10)
        self.assertEqual([n for n in ("results.tsv", "part.json") if os.path.exists(os.path.join(d, "out", n))], [])

    def test_a_run_that_lost_a_worker_fails_and_is_not_finished(self):
        d = self.tree(0, "lost")
        for n in ("test_a.sh", "test_b.sh"):
            with open(os.path.join(d, "test", n), "w") as f:
                f.write("true\n")
        os.makedirs(os.path.join(d, "out", "test_a.sh.log"))  # its log can't be opened, so its worker dies
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(d, "cache"), FLEET_STATE=os.path.join(d, "state"))
        for jobs, b in (("1", "NOT-RUN"), ("2", "PASS")):
            with self.subTest(jobs=jobs):
                r = subprocess.run([sys.executable, os.path.join(d, "test", "run_all.py"), "-o", os.path.join(d, "out"),
                                    "-j", jobs], cwd=d, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("NO RESULT test_a.sh", r.stdout)
                self.assertNotIn("run_all: PASS", r.stdout)
                self.assertEqual(self.saved(d), f"test_a.sh\tUNFINISHED\t-\t0.0\ntest_b.sh\t{b}\t{'-' if jobs == '1' else 0}\t"
                                 + self.saved(d).splitlines()[1].split("\t")[3] + "\n")
                with open(os.path.join(d, "out", "part.json")) as f:
                    self.assertIs(json.load(f)["finished"], False)

    def test_a_stop_during_a_retry_keeps_the_retries_that_ended(self):
        d = self.tree(0, "retrystop")
        for n, body in (("test_a.sh", "[ -e $D/a ] || { touch $D/a; exit 1; }\n"),
                        ("test_b.sh", "[ -e $D/b ] || { touch $D/b; exit 1; }\n" + self.HANG)):
            with open(os.path.join(d, "test", n), "w") as f:
                f.write(body.replace("$D", d))
        env = dict(os.environ, XDG_CACHE_HOME=os.path.join(d, "cache"), FLEET_STATE=os.path.join(d, "state"))
        p = subprocess.Popen([sys.executable, os.path.join(d, "test", "run_all.py"), "-o", os.path.join(d, "out"),
                              "-j", "1", "--retry-failed"], cwd=d, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.runners.append(p)
        self.assertTrue(wait_for(lambda: self.recorded(d), 30), "the second retry never started")
        p.terminate()
        self.assertEqual(p.wait(30), 128 + signal.SIGTERM)
        rows = [x.split("\t")[:2] for x in self.saved(d).splitlines()]
        self.assertEqual(rows, [["test_a.sh", "FLAKY"], ["test_b.sh", "FAIL"]])


if __name__ == "__main__":
    unittest.main()
