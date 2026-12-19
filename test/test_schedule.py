#!/usr/bin/env python3
"""Part of #505: the timer jobs of a 1.x fleet (lib/fleet_schedule.py), run for real against a stub `fleet`.
Temp state, a copied kit with its own VERSION and a private tmux server. FLEET_SCHEDULE_SCALE=0.01: 180 s is 1.8 s."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

LIB = os.path.join(HERE, "..", "lib")

STUB = r'''#!/bin/sh
# one line per start in calls; a file named like the verb says what to do: fail, hang (its child too), slow, held, srcerr
v=$1; [ "$v" = pr-loop ] && v=$2
echo "$v $$ [$*] role=${FLEET_ROLE-unset} name=${FLEET_NAME-unset}" >> "$STUB_DIR/calls"
[ "$v" = learn ] && echo '{"sources": {}}' > "$STUB_DIR/out.$$"
case $(cat "$STUB_DIR/$v" 2>/dev/null) in
  fail) echo broken >&2; exit 1 ;;
  held) exit 75 ;;
  badutf8) printf '\377\376'; exit 1 ;;
  hang) trap '' TERM; sleep 300 & echo $! >> "$STUB_DIR/children"; wait; sleep 300 ;;
  slow) sleep 4 ;;
  srcerr) echo '{"sources": {"error": "feed x is down"}}'; exit 0 ;;
esac
[ "$v" = learn ] && cat "$STUB_DIR/out.$$"
echo "$v $$" >> "$STUB_DIR/ends"
'''


def alive(pid):
    out = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


class Schedule(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "fleet-sched-*"), "fleet-sched")  # #913: a killed run's
        self.tmp = tempfile.mkdtemp(prefix="fleet-sched-")
        self.state, self.stub = os.path.join(self.tmp, "state"), os.path.join(self.tmp, "stub")
        self.kit = os.path.join(self.tmp, "kit")
        for d in (self.state, self.stub, os.path.join(self.kit, "bin")):
            os.makedirs(d)
        shutil.copytree(LIB, os.path.join(self.kit, "lib"), ignore=shutil.ignore_patterns("__pycache__"))
        self.version("1.0.0")
        fleet = os.path.join(self.kit, "bin", "fleet")
        with open(fleet, "w") as f:
            f.write(STUB)
        os.chmod(fleet, 0o755)
        self.sock = "fleet-sched-%d-%d" % (os.getpid(), time.monotonic_ns() % 10 ** 6)
        guard_own_tmux(self.sock, None, [self.tmp])  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        self.env = no_host_tick({"PATH": os.environ["PATH"], "TMPDIR": self.tmp}, self.tmp)
        del self.env["FLEET_SCHEDULE_SPAWN"]  # this file is about the schedule
        self.env.update({"FLEET_STATE": self.state, "FLEET_TMUX_SOCKET": self.sock, "FLEET_TMUX_SESSION": "t",
                         "FLEET_SCHEDULE_SCALE": "0.01", "STUB_DIR": self.stub, "FLEET_ROLE": "", "LC_ALL": "C"})
        self.roster({"ROUTE": {"cli": "claude", "status": "live"}})
        self.put("watch.json", {"prSweep": {"lanes": True}})
        self.py = os.path.join(self.kit, "lib", "fleet_schedule.py")
        self.procs = []
        self.addCleanup(self.clean)

    def clean(self):
        subprocess.run([sys.executable, self.py, "stop"], env=self.env, capture_output=True, timeout=90)
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        for ln in self.lines("children"):
            if alive(ln):
                os.kill(int(ln), signal.SIGKILL)
        shutil.rmtree(self.tmp, ignore_errors=True)
        kill_own_tmux(self.sock)

    def put(self, name, val):
        with open(os.path.join(self.state, name), "w") as f:
            json.dump(val, f)

    def version(self, v):
        with open(os.path.join(self.kit, "VERSION"), "w") as f:
            f.write(v + "\n")

    def roster(self, rows, off=None):
        for name, val in (("roster.json", rows), ("desks-off.json", off or {})):
            with open(os.path.join(self.state, name), "w") as f:
                json.dump(val, f)

    def does(self, verb, what):
        with open(os.path.join(self.stub, verb), "w") as f:
            f.write(what)

    def lines(self, name):
        try:
            with open(os.path.join(self.stub, name)) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def count(self, verb, name="calls"):
        return sum(ln.split()[0] == verb for ln in self.lines(name))

    def until(self, what, fn, sec=40):
        end = time.monotonic() + sec
        while time.monotonic() < end:
            if fn():
                return
            time.sleep(0.05)
        self.fail("not within %d s: %s\n%s" % (sec, what, "\n".join(self.lines("calls"))))

    def fleet(self, *args, **env):
        r = subprocess.run([sys.executable, self.py] + list(args), env=dict(self.env, **env), capture_output=True,
                           text=True, timeout=90)
        return r.returncode, (r.stdout + r.stderr).strip()

    def run_it(self):
        p = subprocess.Popen([sys.executable, self.py, "run"], env=self.env, stdout=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def told(self, who="ROUTE"):
        try:
            with open(os.path.join(self.state, "inbox", who + ".jsonl")) as f:
                return [json.loads(ln)["text"] for ln in f]
        except OSError:
            return []

    def rec(self, job):
        with open(os.path.join(self.state, "schedule", job + ".json")) as f:
            return json.load(f)

    def test_all_jobs_run_with_no_pr_tracked_and_sync_comes_first(self):
        self.run_it()
        self.until("two polls", lambda: self.count("poll") >= 2)
        self.until("the others", lambda: self.count("learn") and self.count("decisions"))
        self.assertEqual(self.count("learn"), 1, "learn has its own, longer interval")
        order = [ln.split()[0] for ln in self.lines("calls") if ln.split()[0] in ("pr-lanes", "poll")]
        self.assertEqual(order[:2], ["pr-lanes", "poll"])
        self.assertTrue(any("[pr-loop poll once]" in ln for ln in self.lines("calls")))

    def test_no_poll_without_watch_json(self):
        os.unlink(os.path.join(self.state, "watch.json"))
        self.put("pr-loops.json", {"loops": {"o/r#1": {"lane": "w"}}})
        self.run_it()
        self.until("three upkeeps", lambda: self.count("decisions") >= 3)
        self.assertEqual(self.count("poll"), 0)
        out = subprocess.run([sys.executable, self.py, "status"], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertIn("off: no watch.json", out.stdout)
        self.assertEqual(out.returncode, 0, out.stdout)
        self.put("watch.json", {"prSweep": {}})
        self.until("a poll", lambda: self.count("poll"))

    def test_new_prs_are_looked_for_every_every_min(self):
        self.assertEqual(json.loads(self.fleet("status", "--json")[1])["jobs"]["pr-new"]["everySec"], 9.0, "15 minutes")
        for bad in (0, -5, "5", True, 2.5):
            self.put("watch.json", {"prSweep": {"lanes": True, "everyMin": bad}})
            self.assertEqual(json.loads(self.fleet("status", "--json")[1])["jobs"]["pr-new"]["everySec"], 9.0, str(bad)[:9])
        self.put("watch.json", {"prSweep": {"lanes": True, "everyMin": 10 ** 400}})
        self.assertEqual(json.loads(self.fleet("status", "--json")[1])["jobs"]["pr-new"]["everySec"], 6048.0, "a week")
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            f.write('// mine\n{"prSweep": {"lanes": true, "everyMin": 2}}\n')
        self.assertEqual(json.loads(self.fleet("status", "--json")[1])["jobs"]["pr-new"]["everySec"], 1.2)
        self.run_it()
        self.until("two runs", lambda: self.count("find-new") >= 2)
        self.assertTrue(any("[pr-loop find-new]" in ln for ln in self.lines("calls")))

    def test_new_prs_are_looked_for_without_watch_json_but_not_after_a_stop(self):
        # #505: on a 1.0 fleet without watch.json find-new asks which repos to follow, so it is not off; poll stays off
        os.unlink(os.path.join(self.state, "watch.json"))
        code, out = self.fleet("status")
        self.assertIn("off: no watch.json", [ln for ln in out.splitlines() if ln.startswith("pr-poll")][0])
        self.assertNotIn("off: no watch.json", [ln for ln in out.splitlines() if ln.startswith("pr-new")][0])
        self.run_it()
        self.until("a search for new PRs", lambda: self.count("find-new"))
        self.assertEqual(self.count("poll"), 0)
        self.does("find-new", "hang")
        self.put("watch.json", {"prSweep": {"everyMin": 1}})
        self.until("a run", lambda: self.lines("children"))
        code, out = self.fleet("stop")
        self.assertEqual(code, 0, out)
        self.assertFalse([c for c in self.lines("children") if alive(c)])

    def test_a_failing_search_for_new_prs_is_told_to_route_and_decide_once(self):
        self.put("watch.json", {"prSweep": {"everyMin": 1}})
        self.does("find-new", "fail")
        self.run_it()
        self.until("four failures", lambda: self.count("find-new") >= 5, 90)
        for who in ("ROUTE", "DECIDE"):
            self.assertEqual(sum("fleet pr-loop find-new has failed 3 times" in t for t in self.told(who)), 1, who)

    def test_bad_started_at_does_not_stop_other_jobs(self):
        os.makedirs(os.path.join(self.state, "schedule"))
        for job in ("pr-lanes", "learn"):
            self.put("schedule/" + job + ".json", {"startedAt": "not a timestamp"})
        p = self.run_it()
        self.until("poll and upkeep, or supervisor exit",
                   lambda: (self.count("poll") and self.count("decisions")) or p.poll() is not None, 12)
        self.assertIsNone(p.poll())
        self.assertGreater(self.count("decisions"), 0)
        self.assertGreater(self.count("poll"), 0)

    def test_invalid_utf8_is_recorded_and_alarms_once(self):
        self.does("decisions", "badutf8")
        for _ in range(4):
            rc, out = self.fleet("job", "decisions")
            self.assertEqual(rc, 0, out)
        self.assertEqual(self.rec("decisions")["fails"], 4)
        self.assertIn("invalid UTF-8", self.rec("decisions")["result"])
        self.assertEqual(len(self.told()), 1)

    def test_learn_ignores_lanes_only_config_but_reports_bad_sources(self):
        fleet = os.path.join(HERE, "..", "bin", "fleet")
        for cfg in ({"prSweep": {}}, {"sources": []}):
            with self.subTest(config=cfg):
                self.put("watch.json", cfg)
                for _ in range(3):
                    self.assertEqual(self.fleet("job", "learn", FLEET_BIN=fleet)[0], 0)
                self.assertEqual(self.rec("learn")["result"], "ok")
                self.assertEqual(self.told(), [])
        self.put("watch.json", {"sources": [{"kind": "no-such-source", "name": "fixture"}]})
        for _ in range(3):  # #977: lessons are off, so no source is read and there is nothing to report
            self.assertEqual(self.fleet("job", "learn", FLEET_BIN=fleet)[0], 0)
        self.assertEqual((self.rec("learn")["result"], self.told()), ("ok", []))
        self.put("decisions-lessons.json", {"on": True})
        for _ in range(3):
            self.assertEqual(self.fleet("job", "learn", FLEET_BIN=fleet)[0], 0)
        self.assertEqual(self.rec("learn")["fails"], 3)
        self.assertEqual(len(self.told()), 1)
        self.assertIn("fixture", self.told()[0])

    def test_unopenable_run_lock_never_starts_a_pane(self):
        os.makedirs(os.path.join(self.state, "schedule", "run.lock"))
        try:
            p = subprocess.run([sys.executable, self.py, "ensure"], env=self.env,
                               text=True, capture_output=True, timeout=5)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("cannot check run.lock", p.stdout)
            tmux = subprocess.run(["tmux", "-L", self.sock, "has-session", "-t", "=t-bg"],
                                  env=self.env, capture_output=True, timeout=5)
            self.assertNotEqual(tmux.returncode, 0)
        finally:
            kill_own_tmux(self.sock)
            os.rmdir(os.path.join(self.state, "schedule", "run.lock"))

    def test_status_does_not_report_an_unopenable_run_lock_as_running(self):
        lock = os.path.join(self.state, "schedule", "run.lock")
        os.makedirs(lock)
        try:
            rc, out = self.fleet("status")
            self.assertEqual(rc, 1, out)
            self.assertIn("schedule not running", out)
            self.assertIn("cannot check run.lock", out)
            rc, out = self.fleet("status", "--json")
            self.assertEqual(rc, 1, out)
            self.assertFalse(json.loads(out)["running"])
        finally:
            os.rmdir(lock)

    def test_unreadable_roster_blocks_supervisor_before_start(self):
        for damaged in ('{"WATCH":', '[]', '{"WATCH": false}'):
            with self.subTest(roster=damaged):
                self.roster({"WATCH": {"status": "live"}})
                with open(os.path.join(self.state, "roster.json"), "w") as f:
                    f.write(damaged)
                rc, out = self.fleet("ensure")
                self.assertEqual(rc, 1, out)
                self.assertIn("WARN schedule: cannot read roster.json", out)
                self.assertFalse(os.path.exists(os.path.join(self.state, "schedule", "run.lock")))
                self.assertEqual(self.lines("calls"), [])

    def test_stop_does_not_signal_a_stale_pid_in_a_held_lock(self):
        os.makedirs(os.path.join(self.state, "schedule"))
        child = subprocess.Popen(["sleep", "30"], env=self.env, start_new_session=True)
        self.procs.append(child)
        with open(os.path.join(self.state, "schedule", "run.lock"), "w") as lock:
            json.dump({"pid": child.pid}, lock)
            lock.flush()
            fcntl.flock(lock, fcntl.LOCK_EX)
            stop = "import fleet_schedule as s; print(s.stop(wait=0.5))"
            p = subprocess.run([sys.executable, "-c", stop], capture_output=True, text=True, timeout=10,
                               env=dict(self.env, PYTHONPATH=os.path.dirname(self.py)))
            self.assertIn("still running", p.stdout, p.stderr)
            self.assertIsNone(child.poll(), "stop signalled an unrelated process")

    def test_interval_comes_from_the_settings_file(self):
        os.makedirs(os.path.join(self.state, "pr-poller"))
        with open(os.path.join(self.state, "pr-poller", "schedule.json"), "w") as f:
            json.dump({"intervalSec": 86400}, f)
        self.run_it()
        self.until("three upkeeps", lambda: self.count("decisions") >= 3)
        self.assertEqual((self.count("pr-lanes"), self.count("poll")), (1, 1))

    def test_a_hanging_job_holds_up_nothing_and_is_ended_with_its_children(self):
        self.does("decisions", "hang")  # limit 600 s, here 6 s
        self.run_it()
        self.until("the hang", lambda: self.lines("children"))
        child = self.lines("children")[0]
        n = self.count("poll")
        self.until("polls go on", lambda: self.count("poll") >= n + 2, 15)
        self.assertEqual(self.count("decisions"), 1, "never two of one job")
        self.until("its child is gone", lambda: not alive(child), 20)
        self.until("the record", lambda: "was stopped" in (self.rec("decisions").get("result") or ""))

    def test_stop_during_timeout_grace_kills_the_job_group(self):
        self.check_stop_during_grace(orphan=False)

    def test_stop_during_expired_orphan_cleanup_kills_the_job_group(self):
        self.check_stop_during_grace(orphan=True)

    def check_stop_during_grace(self, *, orphan):
        # The job ignores TERM but leaves a marker when cleanup begins.
        with open(os.path.join(self.kit, "bin", "fleet"), "w") as f:
            f.write("#!" + sys.executable + "\n" + """
import os
import signal
import time
from pathlib import Path

here = Path(os.environ["STUB_DIR"])
signal.signal(signal.SIGTERM, lambda *_: (here / "term").touch())
(here / "leader").write_text(str(os.getpid()))
time.sleep(300)
""")
        env = dict(self.env, PYTHONPATH=os.path.dirname(self.py))
        driver = """
import fleet_schedule as s
import sys

s.limit = lambda _: int(sys.argv[1])
s.GRACE = 400  # four seconds at the fixture's scale
sys.exit(s.main(["job", "decisions"]))
"""
        keeper = subprocess.Popen([sys.executable, "-c", driver, "30" if orphan else "2"], env=env)
        self.procs.append(keeper)
        leader = os.path.join(self.stub, "leader")
        self.until("job PID", lambda: os.path.exists(leader) and os.path.getsize(leader), 10)
        with open(leader) as f:
            pid = int(f.read())
        try:
            if orphan:
                lock = os.path.join(self.state, "schedule", "decisions.lock")

                def noted_child():
                    with open(lock) as f:
                        try:
                            return json.load(f).get("child") == pid
                        except ValueError:
                            return False

                self.until("the child is recorded", noted_child, 5)
                keeper.kill()
                keeper.wait(timeout=5)
                with open(lock) as f:
                    prior = json.load(f)
                self.put("schedule/decisions.lock", dict(prior, until=0))
                keeper = subprocess.Popen([sys.executable, "-c", driver, "2"], env=env)
                self.procs.append(keeper)
            self.until("cleanup sent TERM", lambda: os.path.exists(os.path.join(self.stub, "term")), 10)
            self.assertTrue(alive(pid), "the TERM-resistant job is still in its grace period")
            self.assertEqual(self.fleet("stop")[0], 0)
            self.assertFalse(alive(pid), "stop reported success before the job group was killed")
            self.assertEqual(keeper.wait(timeout=5), 1 if orphan else 0)
            if not orphan:
                self.assertEqual(self.rec("decisions")["result"], "no end after 2 s, so it was stopped")
        finally:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def test_job_spawned_before_stop_cannot_start_after_it(self):
        # Delay the job interpreter after supervisor spawn but before the keeper takes its lock.
        script = Path(self.py)
        script.rename(script.with_name("schedule_under_test.py"))
        script.write_text('''import os
import sys
import time
from pathlib import Path
import schedule_under_test as schedule

schedule.__file__ = __file__
state = Path(schedule.mesh.state_dir())
release = state / "release-decision-job"
delayed = sys.argv[1:] == ["job", "decisions"] and not release.exists()
if delayed:
    (state / "decision-job-spawned").touch()
    until = time.monotonic() + 40
    while not release.exists() and time.monotonic() < until:
        time.sleep(0.02)
    if not release.exists():
        sys.exit(2)
rc = schedule.main(sys.argv[1:])
if delayed:
    (state / "decision-job-exit").write_text(str(rc))
sys.exit(rc)
''', encoding="utf-8")

        state = Path(self.state)
        (state / "schedule").mkdir()
        original = {"startedAt": 1, "endedAt": 2, "result": "ok", "fails": 0}
        self.put("schedule/decisions.json", original)
        supervisor = self.run_it()
        self.until("supervisor spawned the delayed job", (state / "decision-job-spawned").exists)
        try:
            self.assertEqual(self.fleet("stop"), (0, "OK schedule stopped"))
            supervisor.wait(timeout=5)
        finally:
            (state / "release-decision-job").touch()

        exit_file = state / "decision-job-exit"
        self.until("delayed keeper exited", lambda: exit_file.exists() and exit_file.stat().st_size)
        self.assertEqual(exit_file.read_text(), "0")
        self.assertEqual(self.count("decisions"), 0, self.lines("calls"))
        self.assertEqual(self.rec("decisions"), original, "a skipped job must leave its record alone")
        self.assertEqual(self.fleet("start")[0], 0)
        self.until("a decision job after explicit restart", lambda: self.count("decisions"))

    def test_stop_during_orphan_adoption_waits_for_cleanup(self):
        child = subprocess.Popen(["sleep", "90"], env=self.env, start_new_session=True)
        self.procs.append(child)
        state = Path(self.state)
        (state / "schedule").mkdir()
        birth = subprocess.check_output(["ps", "-p", str(child.pid), "-o", "lstart="], text=True,
                                         env=dict(self.env, LC_ALL="C", TZ="UTC")).strip()
        self.assertTrue(birth)
        self.put("schedule/decisions.lock", {"child": child.pid, "born": birth, "until": time.time() + 60})
        driver = '''import sys
from pathlib import Path
import fleet_schedule as s

child = int(sys.argv[1])
state = Path(s.mesh.state_dir())
real_born, install = s.born, s.signal.signal
checked = False

def pause_verification(pid):
    global checked
    if pid == child and not checked:
        checked = True
        (state / "checking-orphan").touch()
        deadline = s.time.monotonic() + 30
        while not (state / "keeper-got-term").exists() and s.time.monotonic() < deadline:
            s.time.sleep(0.02)
    return real_born(pid)

def watch_term(sig, handler):
    if sig != s.signal.SIGTERM or not callable(handler):
        return install(sig, handler)
    def capture(*args):
        (state / "keeper-got-term").touch()
        return handler(*args)
    return install(sig, capture)

s.born, s.signal.signal = pause_verification, watch_term
sys.exit(s.main(["job", "decisions"]))
'''
        keeper = subprocess.Popen([sys.executable, "-c", driver, str(child.pid)],
                                  env=dict(self.env, PYTHONPATH=os.path.dirname(self.py)),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(keeper)
        self.until("keeper verifying the orphan", (state / "checking-orphan").exists)
        with (state / "schedule" / "decisions.lock").open() as f:
            during = json.load(f)
        self.assertEqual(self.fleet("stop"), (0, "OK schedule is not running"))
        _, err = keeper.communicate(timeout=5)
        self.assertTrue((state / "keeper-got-term").exists())
        self.assertFalse(alive(child.pid), "stop returned OK while the orphan was alive")
        self.assertEqual(during.get("child"), child.pid, "adoption erased the child record")
        self.assertEqual(keeper.returncode, 1, err)
        self.assertEqual(self.count("decisions"), 0)

    def test_a_long_sync_only_gives_the_poll_a_short_wait(self):
        self.does("pr-lanes", "slow")  # 4 s; the head start is 0.6 s here
        self.run_it()
        self.until("a poll", lambda: self.count("poll"))
        self.assertEqual(self.count("pr-lanes", "ends"), 0, "the poll started while the sync ran")

    def test_three_failures_tell_route_once_and_again_only_after_a_success(self):
        self.does("decisions", "fail")
        self.does("learn", "srcerr")
        self.does("pr-lanes", "held")
        self.run_it()
        self.until("five failures", lambda: self.count("decisions") >= 6, 60)
        self.assertEqual(len(self.told()), 1, self.told())
        self.assertIn("fleet decisions upkeep has failed 3 times", self.told()[0])
        self.assertEqual(self.told("DECIDE"), [], "only the PR jobs are for the human")
        self.assertEqual(self.rec("pr-lanes").get("fails") or 0, 0, "75 is not a failure")
        self.assertEqual(self.rec("learn")["fails"], 1, "exit 0 with a failed source is a failure")
        self.does("decisions", "")
        self.until("a success", lambda: self.rec("decisions").get("result") == "ok")
        self.does("decisions", "fail")
        self.until("the second message", lambda: len(self.told()) == 2, 60)

    def test_a_failed_poller_is_also_told_to_decide_once(self):
        self.roster({"ROUTE": {"status": "live"}, "DECIDE": {"status": "live"}})
        self.does("poll", "fail")
        self.run_it()
        self.until("five failures", lambda: self.count("poll") >= 5, 90)
        for who in ("ROUTE", "DECIDE"):
            self.assertEqual(len(self.told(who)), 1, self.told(who))
            self.assertIn("fleet pr-loop poll once has failed 3 times", self.told(who)[0])

    def test_one_per_fleet_and_a_killed_supervisor_leaves_no_second_copy(self):
        self.does("learn", "slow")
        a = self.run_it()
        self.until("learn", lambda: self.count("learn") == 1)
        rc, out = self.fleet("run")
        self.assertEqual((rc, out), (0, "schedule: already running"))
        a.send_signal(signal.SIGKILL)
        a.wait()
        rc, out = self.fleet("job", "learn")
        self.assertIn("already running", out)
        self.assertEqual(self.count("learn"), 1)

    def test_a_job_whose_keeper_was_killed_is_not_started_twice(self):
        self.does("learn", "slow")
        p = subprocess.Popen([sys.executable, self.py, "job", "learn"], env=self.env)
        self.procs.append(p)
        lock = os.path.join(self.state, "schedule", "learn.lock")
        self.until("the child is noted", lambda: os.path.exists(lock) and "until" in open(lock).read())
        p.send_signal(signal.SIGKILL)
        p.wait()
        rc, _ = self.fleet("job", "learn")
        self.assertEqual((rc, self.count("learn")), (1, 1))
        self.does("learn", "")
        self.assertEqual(self.fleet("job", "learn")[0], 0, "control: with nothing left running it starts")
        self.assertEqual(self.count("learn"), 2)

    def test_start_in_tmux_then_stop_stays_down(self):
        rc, out = self.fleet("ensure", FLEET_ROLE="watch", FLEET_NAME="w1")
        self.assertIn("schedule: started in tmux session t-bg", out)
        self.assertEqual(self.fleet("ensure")[1], "schedule: already running")
        self.until("a call", lambda: self.count("decisions"))
        self.assertTrue(all("role=unset name=unset" in ln for ln in self.lines("calls")), self.lines("calls"))
        self.does("pr-lanes", "hang")
        n = len(self.lines("children"))
        self.until("a hanging sync", lambda: len(self.lines("children")) > n)
        self.assertEqual(self.fleet("stop", FLEET_ROLE="worker")[0], 1, "a lane may not stop it")
        self.assertEqual(self.fleet("stop"), (0, "OK schedule stopped"))
        self.assertFalse(any(alive(c) for c in self.lines("children")), "its jobs ended with it")
        n = len(self.lines("calls"))
        self.assertIn("stopped", self.fleet("ensure")[1])
        time.sleep(3)
        self.assertEqual(len(self.lines("calls")), n)
        self.does("pr-lanes", "")
        self.assertIn("started", self.fleet("start")[1])

    def test_stop_during_supervisor_startup_ends_wrapper(self):
        self.check_wrapper_stop(during_startup=True)

    def test_a_late_sigterm_after_run_returned_does_not_end_the_process(self):
        # #957: stop() writes hold, then sends SIGTERM to the run.lock holder; the loop can see hold first and return,
        # and that SIGTERM must not raise Stopped in whatever runs after run()
        code = ("import os, signal, sys\n"
                "sys.path.insert(0, %r)\n"
                "import fleet_schedule as schedule\n"
                "rc = schedule.run()\n"
                "os.kill(os.getpid(), signal.SIGTERM)\n"
                "print('after run rc=%%s' %% rc)\n") % os.path.dirname(self.py)
        Path(self.state, "schedule").mkdir(parents=True, exist_ok=True)
        Path(self.state, "schedule", "hold").write_text("x\n")
        p = subprocess.run([sys.executable, "-c", code], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stdout.splitlines()[-1:]), (0, ["after run rc=0"]), p.stderr)

    def test_stop_even_when_supervisor_exits_unsuccessfully_ends_wrapper(self):
        self.check_wrapper_stop(during_startup=False)

    def check_wrapper_stop(self, *, during_startup):
        script = Path(self.py)
        script.rename(script.with_name("schedule_under_test.py"))
        script.write_text('''
import sys
from pathlib import Path
import schedule_under_test as schedule

schedule.__file__ = __file__
runs = Path(schedule.mesh.state_dir()) / "supervisor-runs"
first = sys.argv[1:] == ["run"] and not runs.exists()
if sys.argv[1:] == ["run"]:
    with runs.open("a") as f:
        print("run", file=f)
    if first and %r:
        install = schedule.signal.signal
        def pause_before_handler(sig, handler):
            runs.with_name("starting").touch()
            schedule.time.sleep(30)
            return install(sig, handler)
        schedule.signal.signal = pause_before_handler
rc = schedule.main(sys.argv[1:])
if first and not %r and Path(schedule.path("hold")).exists():
    runs.with_name("failed-exit").touch()
    rc = 1
sys.exit(rc)
''' % (during_startup, during_startup), encoding="utf-8")

        rc, out = self.fleet("ensure")
        self.assertEqual(rc, 0, out)
        self.assertIn("schedule: started", out)
        state = Path(self.state)
        if during_startup:
            self.until("supervisor between lock and signal handler", (state / "starting").exists)
            self.assertEqual(self.lines("calls"), [])
        else:
            self.until("decision job", lambda: self.count("decisions"))

        self.assertEqual(self.fleet("stop"), (0, "OK schedule stopped"))
        calls = self.lines("calls")

        def wrapper_gone():
            return subprocess.run(["tmux", "-L", self.sock, "has-session", "-t", "=t-bg"],
                                  env=self.env, capture_output=True).returncode != 0

        self.until("tmux wrapper exits", wrapper_gone, sec=10)
        self.assertEqual((state / "supervisor-runs").read_text().splitlines(), ["run"])
        self.assertEqual(self.lines("calls"), calls)
        if not during_startup:
            self.assertTrue((state / "failed-exit").exists())
        self.assertEqual(self.fleet("ensure"), (0, "schedule: stopped: fleet schedule start brings it back"))
        rc, out = self.fleet("start")
        self.assertEqual(rc, 0, out)
        self.assertIn("schedule: started", out)
        self.until("a job after explicit start", lambda: len(self.lines("calls")) > len(calls))

    def test_it_does_not_run_before_1_0_or_before_the_old_desks_are_retired(self):
        self.version("0.74.0")
        self.assertEqual(self.fleet("ensure"), (0, "schedule: off: this kit is older than 1.0"))
        self.assertFalse(os.path.exists(os.path.join(self.state, "schedule")), "a 0.x fleet gets no new files")
        self.version("1.0.0")
        rows = {"ROUTE": {"status": "live"}, "WATCH": {"status": "live"}, "LEARN": {"status": "parked"}}
        off = {"since": "2026-01-01T00:00:00Z", "by": "human", "why": None}
        self.roster(rows, {"LEARN": off})
        self.assertIn("has not retired WATCH, LEARN yet", self.fleet("ensure")[1])
        self.roster(rows, {"WATCH": dict(off, retired=True), "LEARN": dict(off, retired=True)})
        self.assertIn("started", self.fleet("ensure")[1])

    def test_fleet_tick_starts_it(self):
        shutil.copytree(os.path.join(HERE, "..", "bin"), os.path.join(self.kit, "real"))
        stub = os.path.join(self.kit, "bin", "fleet")
        os.rename(stub, os.path.join(self.tmp, "stub-fleet"))
        os.rmdir(os.path.join(self.kit, "bin"))
        os.rename(os.path.join(self.kit, "real"), os.path.join(self.kit, "bin"))
        self.env["FLEET_BIN"] = os.path.join(self.tmp, "stub-fleet")

        def tick(*args):
            r = subprocess.run([stub, "tick"] + list(args), env=self.env, capture_output=True, text=True, timeout=90)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout + r.stderr
        self.version("0.74.0")
        self.assertNotIn("schedule", tick())
        self.version("1.0.0")
        self.assertNotIn("schedule", tick("--no-hooks"))
        self.env["FLEET_SCHEDULE_SPAWN"] = "0"
        self.assertNotIn("schedule", tick())
        self.assertEqual(self.fleet("status")[0], 1, "not running: the environment said no")
        del self.env["FLEET_SCHEDULE_SPAWN"]
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            f.write('{"WATCH":')
        self.assertIn("WARN schedule: cannot read roster.json", tick())
        self.roster({"ROUTE": {"cli": "claude", "status": "live"}})
        self.assertIn("schedule: started in tmux session t-bg", tick())
        self.until("a call", lambda: self.count("decisions"))
        self.assertNotIn("schedule", tick(), "nothing to say while it runs")

    def test_it_ends_when_the_kit_goes_back_to_0_x(self):
        p = self.run_it()
        self.until("a call", lambda: self.lines("calls"))
        self.version("0.74.0")
        self.until("the end", lambda: p.poll() is not None, 10)
        self.assertEqual(p.returncode, 0)

    def test_new_kit_code_is_loaded(self):
        p = self.run_it()
        self.until("a call", lambda: self.count("decisions"))
        with open(self.py) as f:
            src = f.read()
        with open(self.py, "w") as f:
            f.write(src.replace('"decisions": ("decisions", "upkeep")', '"decisions": ("newverb", "upkeep")'))
        self.until("the new code runs", lambda: self.count("newverb"))
        self.assertIsNone(p.poll(), "the same process")


if __name__ == "__main__":
    unittest.main()
