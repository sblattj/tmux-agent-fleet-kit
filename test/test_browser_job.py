"""fleet browser-job (issue #483) through the real bin/fleet: own state dir, own tmux server, a stub CLI, no browser."""
import contextlib
import fcntl
import io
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
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "lib")]
from no_host_tick import no_host_tick
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners
import fleet_browser_job as bj

FLEET = str(HERE.parent / "bin/fleet")
KIT_PROMPT = HERE.parent / "lib/browser_jobs_prompt.md"
NAME = "BROWSER-JOBS"
CLIS = ("claude", "codex", "opencode", "kiro", "agy")
# One line per start. With $FLEET_STATE/auto present it works like the real session: on start and on each wake it takes
# jobs until there are none.
STUB = r'''#!/usr/bin/env bash
printf '%s\n' "$$" >> "$FLEET_STATE/starts"
printf '%s\n' "$@" > "$FLEET_STATE/argv"
env | grep "^FLEET_" | sort > "$FLEET_STATE/session-env"
mkdir -p "$HOME/.claude/sessions"; printf '{"pid":%s}' "$$" > "$HOME/.claude/sessions/$$.json"  # what a resume waits for
work() {
  [ -e "$FLEET_STATE/auto" ] || return 0
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    out=$("$KIT_FLEET" browser-job next 2>&1) && rc=0 || rc=$?
    printf '%s\n' "$out" >> "$FLEET_STATE/seen"
    case $rc:$out in
      1:*) sleep 0.5 ;;
      0:JOB*) set -- $out; "$KIT_FLEET" browser-job done "$2" --result "did $2" >> "$FLEET_STATE/seen" 2>&1 ;;
      *) return 0 ;;
    esac
  done
}
printf '> '
work
while IFS= read -r _line; do work; printf '> '; done
sleep 300
'''


class BrowserJobTests(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "bj*"))  # #913: what an earlier killed run left
        tmp = tempfile.TemporaryDirectory(prefix="bj")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state, self.conf, self.work = self.root / "state", self.root / "conf", self.root / "work"
        for d in (self.state, self.conf, self.work):
            d.mkdir()
        stub = self.script("stub-claude", STUB)
        self.sock = "bj-" + self.root.name
        guard_own_tmux(self.sock, "/tmp", [str(self.root)])  # #913: a TERM, HUP, INT or exit stops both
        self.env = no_host_tick({"PATH": os.environ["PATH"]}, str(self.root))
        self.env.update({
            "FLEET_STATE": str(self.state), "FLEET_CONFIG_DIR": str(self.conf), "FLEET_NO_DESKS": "1",
            "FLEET_TMUX_SOCKET": self.sock, "TMUX_TMPDIR": "/tmp", "FLEET_TMUX_SESSION": "bj-fixture",
            "TMPDIR": str(self.root), "PYTHONDONTWRITEBYTECODE": "1", "KIT_FLEET": FLEET,
            "FLEET_CLAUDE_BIN": str(stub), "FLEET_BROWSER_JOBS_NO_PROOF": "1", "FLEET_BROWSER_JOBS_POLL": "0.2",
            "FLEET_BROWSER_JOBS_WAKE_GAP": "3", "FLEET_BROWSER_JOBS_WAIT": "40",
            "FLEET_BROWSER_JOBS_PANE": str(self.script("pane", '#!/bin/sh\necho "$@" >> "$FLEET_STATE/pane-calls"\n'
                                                               'cat "$FLEET_STATE/pane-says" 2>/dev/null\n'
                                                               '[ ! -e "$FLEET_STATE/pane-fails" ]\n')),
        })
        os.environ["TMUX_TMPDIR"] = "/tmp"  # kill_own_tmux and tmux() below look for the socket there
        self.addCleanup(self.end_all)
        self.roster({"asker": {"name": "asker", "cli": "codex", "role": "worker", "status": "parked"},
                     "other": {"name": "other", "cli": "kiro", "role": "worker", "status": "parked"}})
        self.config()

    hurt = False  # a test that damages the store sets this

    def tearDown(self):
        p = self.state / "browser-jobs/jobs.json"
        if p.exists() and not self.hurt:  # what the module writes must pass its own check on load
            self.assertEqual((self.saved().get("damaged", []), self.kept()), ([], []))
            self.assertEqual([t for t in self.inbox("ROUTE") if "set aside" in t or "could not be read" in t], [])

    # ---- helpers
    def script(self, name, text):
        p = self.root / name
        p.write_text(text)
        p.chmod(0o755)
        return p

    def config(self, **kw):
        c = dict({"enabled": True, "idle": "600s", "dir": str(self.work)}, **kw)
        (self.conf / "browser-jobs.json").write_text(json.dumps(c))

    def roster(self, rows=None):
        p = self.state / "roster.json"
        if rows is not None:
            p.write_text(json.dumps(rows))
        return json.loads(p.read_text())

    def fleet(self, *argv, lane="asker", role="worker", timeout=90, **env):
        e = dict(self.env, **env)
        if lane:
            e.update(FLEET_NAME=lane, FLEET_ROLE=role)
        return subprocess.run([FLEET, *argv], env=e, cwd=str(self.work), capture_output=True, text=True, timeout=timeout)

    def job(self, *argv, **kw):
        return self.fleet("browser-job", *argv, **kw)

    def ok(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr + self.log())
        return r.stdout

    def request(self, text="open the fixture page", **kw):
        out = self.ok(self.job("request", "--text", text, **kw))
        self.assertTrue(out.startswith("OK bj-"), out)
        return out.split()[1]

    def session(self, *argv):
        return self.job(*argv, lane=NAME, role="browse")

    def show(self, jid):
        return json.loads(self.ok(self.job("show", jid)))

    def jobs(self):
        return json.loads(self.ok(self.job("list", "--json")))

    def lines(self, name):
        p = self.state / name
        return p.read_text().splitlines() if p.exists() else []

    def log(self):
        return "\n--- supervise.log\n" + "\n".join(self.lines("browser-jobs/supervise.log")[-25:])

    def inbox(self, lane):
        return [json.loads(x)["text"] for x in self.lines("inbox/%s.jsonl" % lane)]

    def until(self, what, fn, secs=40):
        end = time.time() + secs
        while time.time() < end:
            v = fn()
            if v:
                return v
            time.sleep(0.1)
        self.fail("no %s in %ss%s" % (what, secs, self.log()))

    def state_is(self, jid, state):
        self.until("%s %s" % (jid, state), lambda: self.show(jid)["state"] == state)

    def supervisors(self, spawned=False):
        """Live supervisor pids of this test, from its own log: the ones up, or (spawned) every one a command started,
        up or not yet (#820)."""
        pids = [int(x.split()[2]) for x in self.lines("browser-jobs/supervise.log")
                if x.endswith((" up", " spawned") if spawned else " up") and x.split()[1] == "supervisor"]
        live = []
        for p in pids:
            cmd = subprocess.run(["ps", "-p", str(p), "-o", "command="], capture_output=True, text=True).stdout
            if "fleet_browser_job.py supervise" in cmd and self.cwd_of(p) == str(self.state / "browser-jobs"):
                live.append(p)  # #820: files run in parallel, so a pid of ours that ended may be another test's now
        return live

    @staticmethod
    def cwd_of(pid):
        """The working dir of pid (a supervisor runs in its own job dir), or None."""
        try:
            return os.path.realpath(os.readlink("/proc/%d/cwd" % pid))
        except OSError:
            pass
        out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True).stdout
        cwd = [x[1:] for x in out.splitlines() if x.startswith("n")]
        return os.path.realpath(cwd[0]) if cwd else None

    def end_supervisors(self):
        def gone():
            left = sorted(set(self.supervisors(spawned=True)))
            for p in left:  # every poll, so one a command spawned since the last kill goes too (#820)
                for kill in (os.killpg, os.kill):  # killpg: its own session, so the fleet command it runs goes too
                    with contextlib.suppress(OSError):
                        kill(p, signal.SIGKILL)
            return not left
        try:
            self.until("end of the supervisors", gone, 10)
        except AssertionError as e:
            left = self.supervisors(spawned=True)
            ps = subprocess.run(["ps", "-o", "pid,ppid,pgid,stat,etime,args", "-p", ",".join(map(str, left)) or "0"],
                                capture_output=True, text=True).stdout
            raise AssertionError("%s\n--- still live after SIGKILL\n%s" % (e, ps)) from None

    def end_all(self):
        """Nothing of this test may still write to its temp dir when that is deleted."""
        (self.state / "browser-jobs").mkdir(exist_ok=True)
        with open(self.state / "browser-jobs/supervise.lock", "a") as lk:
            def held():
                self.end_supervisors()
                try:
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one that a stub spawns from here on is not needed
                    return True
                except OSError:
                    return False
            try:
                self.until("supervise.lock", held, 10)
            finally:
                try:
                    kill_own_tmux(self.sock)
                finally:
                    subprocess.run(["bash", "-c", '. "$0"; reap_run_procs "$1"', str(HERE / "reap_run_procs.sh"), str(self.root)],
                                   timeout=60)
                    # issue #820: a lane command reaped just now may have spawned one that is not up yet; while the lock
                    # is still held, end it too, or it takes the lock once it is let go and writes into the deleted dir
                    self.end_supervisors()

    def settled(self, n):
        """The n commands so far each spawned a supervisor: wait for them, so none comes up later than the test thinks."""
        self.until("%d supervisors" % n, lambda: sum(x.endswith((" up", " not needed"))
                                                     for x in self.lines("browser-jobs/supervise.log")) >= n)

    def saved(self):
        return json.loads((self.state / "browser-jobs/jobs.json").read_text())

    def put(self, change):
        """Write the store from outside: change(old text) gives the new one. Under jobs.lock: a supervisor
        that comes up late may be in the middle of a save, and that save would undo a write without the lock."""
        with open(self.state / "browser-jobs/jobs.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            p = self.state / "browser-jobs/jobs.json"
            new = change(p.read_text())
            p.write_bytes(new if isinstance(new, bytes) else new.encode())
        return new

    def put_doc(self, change):
        def edit(old):
            doc = json.loads(old)
            change(doc)
            return json.dumps(doc)
        self.put(edit)

    def kept(self):
        return sorted((self.state / "browser-jobs").glob("jobs.damaged-*"))

    def tmux(self, *argv):
        return subprocess.run(["tmux", "-L", self.sock, *argv], capture_output=True, text=True).stdout

    def kill_pane(self):
        self.tmux("kill-pane", "-t", self.roster()[NAME]["pane"])

    def pane_gone(self):
        pane = (self.roster().get(NAME) or {}).get("pane")
        return pane not in self.tmux("list-panes", "-a", "-F", "#{pane_id}").split()

    # ---- behavior
    def test_off_changes_nothing(self):
        p = self.conf / "browser-jobs.json"
        for text in (None, "{broken", '{"enabled": "yes"}', "[]"):
            if text is None:
                p.unlink()
            else:
                p.write_text(text)
            before = sorted(str(x) for x in self.state.rglob("*"))
            r = self.job("request", "--text", "x")
            self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
            self.assertEqual(before, sorted(str(x) for x in self.state.rglob("*")))
        self.ok(self.fleet("tick", lane="ROUTE", role="route"))
        self.assertFalse((self.state / "browser-jobs").exists())
        self.assertEqual(self.lines("starts"), [])
        self.config()  # control: the same request with the opt-in on
        self.request()
        # the session writes its starts line once its pane runs, after the request returns (#738)
        self.until("a session start", lambda: self.lines("starts"))
        self.assertEqual(len(self.lines("starts")), 1)

    def test_whole_run_results_idle_stop_and_next_session(self):
        (self.state / "auto").touch()
        self.config(idle="2s")
        a = self.request("first")
        self.state_is(a, "done")
        self.until("report", lambda: [t for t in self.inbox("asker") if a in t and "did " + a in t])
        self.assertEqual(self.inbox("other"), [])
        self.until("idle stop", lambda: self.roster()[NAME].get("status") == "parked" and self.pane_gone())
        row = self.roster()[NAME]
        self.assertTrue(row["idleParked"])
        self.until("supervisor exit", lambda: not self.supervisors())
        b = self.request("second", lane="other")
        self.state_is(b, "done")
        self.until("report", lambda: [t for t in self.inbox("other") if b in t])
        self.assertEqual(len(self.lines("starts")), 2)
        self.assertEqual(self.roster()[NAME].get("laneId"), row.get("laneId"))
        self.assertEqual(sum(x.startswith("JOB ") for x in self.lines("seen")), 2)

    def test_many_at_once_start_one_session(self):
        e = dict(self.env, FLEET_ROLE="worker")
        ps = [subprocess.Popen([FLEET, "browser-job", "request", "--text", "job %d" % i],
                               env=dict(e, FLEET_NAME=("asker", "other")[i % 2]), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True) for i in range(6)]
        for p in ps:
            out, err = p.communicate(timeout=90)
            self.assertEqual(p.returncode, 0, out + err)
        self.assertEqual(len(self.jobs()), 6)
        self.until("a session start", lambda: self.lines("starts"))  # written from its pane, after the requests (#738)
        self.assertEqual(len(self.lines("starts")), 1, self.log())
        self.assertEqual(len(self.supervisors()), 1)
        (self.state / "auto").touch()  # a wake gets all six done by that one session
        self.until("six done", lambda: all(j["state"] == "done" for j in self.jobs()))
        self.assertEqual(len(self.lines("starts")), 1)

    def test_request_during_the_stop_is_not_lost(self):
        # tmux kill-pane waits for the test, so the request lands inside the stop
        # never the kit's guard, which is on PATH in a lane: it and the shim would call each other forever
        path = os.pathsep.join(d for d in self.env["PATH"].split(os.pathsep) if Path(d).name != "pr-shim")
        real = shutil.which("tmux", path=path)
        bindir = self.root / "bin"
        bindir.mkdir()
        shim = bindir / "tmux"
        shim.write_text('#!/bin/sh\ncase " $* " in *" kill-pane "*) touch "$FLEET_STATE/in-stop"; i=0\n'
                        'while [ ! -e "$FLEET_STATE/go" ] && [ $i -lt 200 ]; do sleep 0.1; i=$((i+1)); done ;; esac\n'
                        'exec "%s" "$@"\n' % real)
        shim.chmod(0o755)
        self.env["PATH"] = "%s%s%s" % (bindir, os.pathsep, self.env["PATH"])
        (self.state / "auto").touch()
        self.config(idle="1s")
        self.state_is(self.request("first"), "done")
        self.until("stop begins", lambda: (self.state / "in-stop").exists())
        late = self.request("late", FLEET_BROWSER_JOBS_WAIT="0")
        self.assertIn("NONE", self.ok(self.session("next")))  # the stopping session gets no new job
        self.assertEqual(self.show(late)["state"], "queued")
        (self.state / "go").touch()
        self.state_is(late, "done")
        self.assertEqual(len(self.lines("starts")), 2, self.log())

    def test_crash_keeps_queued_jobs_and_never_reruns_a_running_one(self):
        a, b = self.request("changes a page"), self.request("still queued")
        self.assertIn("JOB " + a, self.ok(self.session("next")))
        self.kill_pane()
        self.state_is(a, "unclear")
        self.until("second session", lambda: len(self.lines("starts")) == 2)
        self.until("report", lambda: [t for t in self.inbox("asker") if a in t and "unclear" in t and "not run again" in t])
        self.until("roster row", lambda: not self.pane_gone() and self.roster()[NAME]["status"] == "live")
        self.assertIn("JOB " + b, self.ok(self.session("next")))
        self.assertEqual(self.session("done", a, "--result", "late").returncode, 2)
        self.assertEqual(self.show(a)["state"], "unclear")
        self.ok(self.session("done", b, "--result", "fine"))
        self.assertIn("NONE", self.ok(self.session("next")))

    def test_crash_reports_a_held_job_as_unclear(self):
        a = self.request()
        self.ok(self.session("next"))
        self.ok(self.session("wait", a, "--on", "decide", "--why", "may I post this"))
        self.kill_pane()
        self.state_is(a, "unclear")  # control: test_a_park_keeps_a_held_job
        self.until("report", lambda: [t for t in self.inbox("asker") if a in t and "while this job was waiting" in t])

    def test_tick_brings_the_supervisor_back_after_a_reboot(self):
        a, b = self.request("running"), self.request("queued")
        self.ok(self.session("next"))
        # each of the three commands spawned one; a late one would do the tick's work
        self.until("three supervisors", lambda: sum(x.endswith((" up", " not needed"))
                                                    for x in self.lines("browser-jobs/supervise.log")) == 3)
        self.end_supervisors()
        kill_own_tmux(self.sock)
        self.assertEqual((self.show(a)["state"], self.show(b)["state"]), ("running", "queued"))
        (self.state / "auto").touch()
        self.ok(self.fleet("tick", lane="ROUTE", role="route"))
        self.state_is(b, "done")
        self.assertEqual(self.show(a)["state"], "unclear")

    def test_a_read_error_holds_and_never_moves_the_store(self):
        a = self.request()
        self.settled(1)
        self.end_supervisors()
        p = self.state / "browser-jobs/jobs.json"
        before = p.read_bytes()
        p.chmod(0)
        try:
            r = self.fleet("tick", lane="ROUTE", role="route")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("WARN browser jobs", r.stdout)
            self.assertEqual(self.job("request", "--text", "x").returncode, 1)
        finally:
            p.chmod(0o600)
        self.assertEqual((p.read_bytes(), self.kept(), self.inbox("ROUTE")), (before, [], []))
        self.assertIn("JOB " + a, self.ok(self.session("next")))

    def test_a_store_that_cannot_be_read_is_kept_and_a_new_one_starts(self):
        self.hurt = True
        for n, text in enumerate(("{half", "", "[]", '{"jobs": []}', '{"jobs": {}, "session": {}}', "\udcff")):
            with self.subTest(text=text):
                raw = text.encode("utf-8", "surrogateescape")
                a = self.request("was running")
                self.assertIn("JOB " + a, self.ok(self.session("next")))
                self.end_supervisors()
                self.put(lambda old: raw)
                if n % 2:  # a request or a tick finds it first
                    r = self.fleet("tick", lane="ROUTE", role="route")
                    self.assertEqual((r.returncode, "WARN browser" in r.stdout), (0, False), r.stdout + r.stderr)
                    self.until("line to ROUTE", lambda: len(self.inbox("ROUTE")) == n + 1)
                b = self.request("after the damage")
                self.until("line to ROUTE", lambda: len(self.inbox("ROUTE")) == n + 1)
                self.assertEqual(len(self.kept()), n + 1)
                name = [p for p in self.kept() if p.read_bytes() == raw][0]
                self.assertIn(str(name), self.inbox("ROUTE")[-1])
                self.assertIn("JOB " + b, self.ok(self.session("next")))  # not a: it may have changed a page
                self.ok(self.session("done", b, "--result", "ok"))
                self.until("report", lambda: self.show(b).get("reportedAt"))
                self.assertIn("NONE", self.ok(self.session("next")))
                self.assertEqual([j["id"] for j in self.jobs()], [b])
                self.assertEqual(len(self.inbox("ROUTE")), n + 1)
        self.assertEqual(len(self.lines("starts")), 1)

    # The damaged rows, each a list put in front of the good ones; the last is one id twice, one of them running.
    @staticmethod
    def damaged_rows():
        good = {"id": "bj-bad", "from": "asker", "text": "damaged", "state": "queued", "at": "2020-01-01T00:00:00Z", "t": 1.0}
        run = dict(good, state="running", runAt=1.0, run="x", session="y")
        bad = ["text", None, 7, [], {}] + [{k: v for k, v in good.items() if k != d} for d in good]
        bad += [dict(good, **{k: {"odd": 1}}) for k in good] + [dict(good, t=float("nan")), dict(good, text="\ud800")]
        bad += [dict(run, runAt="x"), dict(run, state="waiting"), dict(run, nudges="x"), dict(run, state="done", notice=5, sends=0),
                dict(run, state="done", notice="n", sends="x")]
        return [[b] for b in bad] + [[good, run]]

    # Split in two so the shards balance; together the parts cover every row of damaged_rows().
    PARTS = 2

    def test_one_damaged_row_does_not_block_the_others(self):
        self.damaged_rows_do_not_block(0)

    def test_one_damaged_row_does_not_block_the_others_part2(self):
        self.damaged_rows_do_not_block(1)

    def test_the_parts_cover_every_damaged_row(self):
        every = self.damaged_rows()
        parts = [every[i::self.PARTS] for i in range(self.PARTS)]
        self.assertEqual(sorted(json.dumps(r) for part in parts for r in part), sorted(json.dumps(r) for r in every))
        self.assertTrue(all(parts))

    def damaged_rows_do_not_block(self, part):
        self.hurt = True
        cases = self.damaged_rows()[part::self.PARTS]
        a = self.request("first")
        self.settled(1)
        p = self.state / "browser-jobs/jobs.json"
        for n, rows in enumerate(cases):
            with self.subTest(rows=rows):
                self.end_supervisors()
                self.put_doc(lambda doc: doc["jobs"].__setitem__(slice(0, 0), rows))
                self.assertIn("JOB " + a, self.ok(self.session("next")))
                self.ok(self.session("done", a, "--result", "ok"))
                self.until("report", lambda: self.show(a).get("reportedAt"))
                self.until("line to ROUTE", lambda: len(self.inbox("ROUTE")) == n + 1)
                a = self.request("next one")
                kept = json.loads(p.read_text())["damaged"]
                self.assertEqual(json.dumps(kept[-len(rows):]), json.dumps(rows))
                self.assertNotIn("bj-bad", [j["id"] for j in self.jobs()])
        self.assertEqual(len(self.inbox("ROUTE")), len(cases))
        if part:  # the session's own fields are checked once, in the first part
            self.assertEqual(self.kept(), [])
            return
        self.end_supervisors()
        self.put_doc(lambda doc: doc["session"].update(starts="x", lastWake=[], state={}))  # the session's own fields
        self.assertIn("JOB " + a, self.ok(self.session("next")))
        self.until("line to ROUTE", lambda: len(self.inbox("ROUTE")) == len(cases) + 1)
        self.assertEqual(self.kept(), [])

    def test_failed_start_reports_never_started(self):
        self.env["FLEET_CLAUDE_BIN"] = str(self.root / "no-such-cli")
        a = self.request()
        self.state_is(a, "failed")
        self.until("report", lambda: [t for t in self.inbox("asker") if a in t and "never ran" in t])
        self.assertEqual(sum(" start ok=False" in x for x in self.lines("browser-jobs/supervise.log")), 2)
        self.until("supervisor exit", lambda: not self.supervisors())

    def test_pane_shows_only_for_the_human(self):
        a = self.request()
        self.ok(self.session("next"))
        for on in ("auth", "decide"):
            self.ok(self.session("wait", a, "--on", on, "--why", "fixture"))
            self.until("hold notice", lambda: [t for t in self.inbox("asker") if "on hold for " + on in t])
            self.ok(self.session("resume", a))
        self.assertEqual(self.lines("pane-calls"), [])
        self.ok(self.session("wait", a, "--on", "human", "--why", "captcha"))
        self.until("show", lambda: self.lines("pane-calls") == ["show " + NAME])
        self.ok(self.session("resume", a))
        self.until("hide", lambda: self.lines("pane-calls") == ["show " + NAME, "hide " + NAME])
        self.assertEqual(self.inbox("DECIDE"), [])
        (self.state / "pane-fails").touch()
        self.ok(self.session("wait", a, "--on", "human", "--why", "captcha two"))
        self.until("line to DECIDE", lambda: [t for t in self.inbox("DECIDE") if "captcha two" in t])
        self.assertEqual(self.show(a)["state"], "waiting")
        (self.state / "pane-fails").unlink()
        (self.state / "pane-says").write_text(NAME + ": deferred\n")
        self.ok(self.session("resume", a))
        self.until("hide", lambda: len(self.lines("pane-calls")) == 4)
        self.ok(self.session("wait", a, "--on", "human", "--why", "captcha three"))
        self.until("line to DECIDE", lambda: [t for t in self.inbox("DECIDE") if "captcha three" in t])

    def hold(self, why, on="human"):
        """A new job, taken and put on hold."""
        jid = self.request(why)
        self.assertIn("JOB " + jid, self.ok(self.session("next")))
        self.ok(self.session("wait", jid, "--on", on, "--why", why))
        return jid

    def told(self, why):
        return sum(why in t for t in self.inbox("DECIDE"))

    def test_every_job_that_needs_the_human_is_announced_once(self):
        self.env["FLEET_BROWSER_JOBS_PANE_GAP"] = "1"
        for how in ("fails", "deferred"):
            with self.subTest(how=how):
                if how == "fails":
                    (self.state / "pane-fails").touch()
                else:
                    (self.state / "pane-says").write_text(NAME + ": deferred\n")
                a = self.hold("first " + how)
                self.until("line about a", lambda: self.told("first " + how))
                b = self.hold("second " + how)  # while a waits
                self.until("line about b", lambda: self.told("second " + how))
                self.ok(self.session("resume", a))
                self.ok(self.session("done", a, "--result", "ok"))
                c = self.hold("third " + how)  # after a is closed, b still waits
                self.until("line about c", lambda: self.told("third " + how))
                n = len(self.lines("pane-calls"))
                self.until("show tried again", lambda: self.lines("pane-calls")[n:].count("show " + NAME) >= 2)
                self.assertEqual([self.told(x + how) for x in ("first ", "second ", "third ")], [1, 1, 1])
                for x in (b, c):
                    self.ok(self.session("resume", x))
                    self.ok(self.session("done", x, "--result", "ok"))
                (self.state / "pane-fails").unlink() if how == "fails" else (self.state / "pane-says").unlink()
                self.until("hidden", lambda: self.lines("pane-calls")[-1] == "hide " + NAME)
        d = self.hold("seen in the pane")  # control: the pane is up, so DECIDE hears nothing
        self.until("show", lambda: self.lines("pane-calls")[-1] == "show " + NAME)
        e = self.hold("also seen")
        self.until("notices", lambda: self.show(d).get("reportedAt") and self.show(e).get("reportedAt") and self.show(e)["paned"])
        (self.state / "pane-fails").touch()  # no room any more: only the new one is not seen there
        self.hold("not seen")
        self.until("line", lambda: self.told("not seen"))

    def test_a_failed_hide_is_tried_again(self):
        self.env["FLEET_BROWSER_JOBS_PANE_GAP"] = "1"
        a = self.hold("captcha")
        self.until("show", lambda: self.lines("pane-calls") == ["show " + NAME])
        (self.state / "pane-fails").touch()
        self.ok(self.session("resume", a))
        self.until("second hide", lambda: self.lines("pane-calls").count("hide " + NAME) >= 2)
        (self.state / "pane-fails").unlink()
        self.until("hidden", lambda: not self.saved()["session"].get("shown"))  # only a hide that worked clears it
        n = len(self.lines("pane-calls"))
        time.sleep(2.5)  # more than two gaps
        self.assertEqual(len(self.lines("pane-calls")), n)

    def test_a_park_before_the_first_show_is_announced(self):
        (self.root / "nohost-roles.toml").write_text('[idle_park]\nbrowse = "15m"\n')
        a = self.request()
        self.ok(self.session("next"))
        self.settled(2)
        self.end_supervisors()
        with open(self.state / "browser-jobs/supervise.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)  # no supervisor sees the hold before the park
            self.ok(self.session("wait", a, "--on", "human", "--why", "captcha"))
            self.ok(self.fleet("park", NAME, "--no-compact", "--force", lane="ROUTE", role="route"))
            self.settled(3)
        self.ok(self.fleet("tick", lane="ROUTE", role="route"))
        self.until("line to DECIDE", lambda: self.told("captcha"))
        self.assertEqual((self.show(a)["state"], self.lines("pane-calls")), ("waiting", []))
        self.until("supervisor exit", lambda: not self.supervisors())
        self.ok(self.fleet("tick", lane="ROUTE", role="route"))
        self.assertEqual(self.told("captcha"), 1)

    def test_a_failed_stop_is_tried_again_with_a_pause(self):
        self.env["FLEET_BROWSER_JOBS_POLL"] = "1"
        self.config(idle="1s")
        a = self.request()
        self.ok(self.session("next"))
        (self.state / "move-locks").mkdir(exist_ok=True)

        def stops():
            return sum(" stop ok=False" in x for x in self.lines("browser-jobs/supervise.log"))
        with open(self.state / "move-locks" / (NAME + ".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.ok(self.session("done", a, "--result", "ok"))
            self.until("failed stop", stops)
            n, t = stops(), time.time()
            time.sleep(4)
            self.assertLessEqual(stops() - n, time.time() - t + 1)
            self.assertFalse(self.pane_gone())
        self.until("stop", lambda: self.pane_gone() and self.roster()[NAME]["status"] == "parked")

    def test_a_store_that_cannot_be_written_sends_no_copies(self):
        a = self.request()
        self.ok(self.session("next"))
        self.settled(2)
        self.end_supervisors()
        with open(self.state / "browser-jobs/supervise.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.ok(self.session("done", a, "--result", "fine"))
            self.settled(3)
        d = self.state / "browser-jobs"
        d.chmod(0o500)
        try:
            self.ok(self.fleet("tick", lane="ROUTE", role="route"))
            self.until("failed rounds", lambda: sum("round failed" in x for x in self.lines("browser-jobs/supervise.log")) >= 4)
            self.assertEqual(self.inbox("asker"), [])
        finally:
            d.chmod(0o700)
        self.until("report", lambda: self.show(a).get("reportedAt"))
        self.assertEqual(len(self.inbox("asker")), 1)

    def test_an_undeliverable_report_has_a_bound(self):
        (self.state / "inbox/asker.jsonl").mkdir(parents=True)
        a = self.request()
        self.ok(self.session("next"))
        self.ok(self.session("done", a, "--result", "kept"))
        self.until("end of the tries", lambda: self.show(a).get("reportFailedAt"))
        self.assertEqual(sum("WARN send to asker failed" in x for x in self.lines("browser-jobs/supervise.log")), bj.MAX_SENDS)
        self.assertEqual((self.show(a)["result"], self.show(a)["notice"]), ("kept", None))

    def test_unread_message_keeps_the_session_up(self):
        self.config(idle="1s")
        a = self.request()
        self.ok(self.session("next"))
        box = self.state / "inbox" / (NAME + ".jsonl")
        box.parent.mkdir(exist_ok=True)
        with open(box, "a") as f:
            f.write(json.dumps({"from": "other", "to": NAME, "text": "fixture", "at": "2020-01-01T00:00:00Z"}) + "\n")
        self.ok(self.session("done", a, "--result", "ok"))
        self.until("report", lambda: self.show(a).get("reportedAt"))
        end = time.time() + 4  # well past idle
        while time.time() < end:
            self.assertFalse(self.pane_gone())
            time.sleep(0.2)
        with mock.patch.dict(os.environ, {"FLEET_STATE": str(self.state)}):
            Path(bj.fleet_mesh._cursor_path(NAME)).write_text(str(len(self.lines("inbox/%s.jsonl" % NAME))))
        self.until("idle stop", self.pane_gone)

    def test_one_job_at_a_time_and_only_for_the_current_pane(self):
        a, b = self.request("one"), self.request("two")
        r = self.job("next", lane=NAME, role="browse", TMUX_PANE="%9999")  # a CLI that outlived its pane
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertEqual([self.show(x)["state"] for x in (a, b)], ["queued", "queued"])
        out = self.ok(self.job("next", lane=NAME, role="browse", TMUX_PANE=self.roster()[NAME]["pane"]))
        self.assertIn("JOB " + a, out)
        r = self.session("next")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn(a + " is still running", r.stderr)
        self.assertEqual(self.show(b)["state"], "queued")

    def test_a_cli_that_outlived_its_pane_gets_no_work(self):
        a = self.request("one")
        self.assertIn("JOB " + a, self.ok(self.session("next")))  # control: the pane is there
        b, c = self.request("two"), self.request("three")
        self.settled(4)
        self.end_supervisors()
        mine = self.roster()[NAME]["pane"]
        with open(self.state / "browser-jobs/supervise.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)  # nobody parks the row
            self.ok(self.session("wait", a, "--on", "auth", "--why", "x"))
            self.assertIn("JOB " + b, self.ok(self.session("next")))
            self.kill_pane()
            self.until("pane gone", self.pane_gone)
            self.assertEqual(self.roster()[NAME]["status"], "live")
            self.ok(self.job("done", b, "--result", "what it did", lane=NAME, role="browse", TMUX_PANE=mine))  # no result is lost
            for argv in (("next",), ("resume", a)):
                r = self.job(*argv, lane=NAME, role="browse", TMUX_PANE=mine)
                self.assertEqual(r.returncode, 1, r.stdout)
            self.assertEqual([self.show(x)["state"] for x in (a, b, c)], ["waiting", "done", "queued"])

    def test_the_lane_of_a_damaged_row_is_told_once(self):
        self.hurt = True
        a = self.request("good one", lane="other")
        self.settled(1)
        self.end_supervisors()
        row = {"id": "bj-lost", "from": "asker", "text": 5, "state": "queued", "at": "x", "t": 1.0}
        rows = [row, dict(row, text="x"), dict(row, id="bj-reported", state="done", notice=None),
                dict(row, id="bj-far", **{"from": "asker@elsewhere"}), dict(row, id=None), dict(row, id="bj-x", **{"from": "../x"}),
                dict(row, id="bj-line\n"), dict(row, id="bj-nolane", **{"from": "nolane"}), dict(row, id="bj-self", **{"from": NAME})]
        self.put_doc(lambda doc: doc["jobs"].__setitem__(slice(0, 0), rows))
        self.ok(self.fleet("tick", lane="ROUTE", role="route"))
        self.until("line to ROUTE", lambda: self.inbox("ROUTE"))
        self.until("line to the lane", lambda: self.inbox("asker"))
        self.assertIn("JOB " + a, self.ok(self.session("next")))
        self.ok(self.session("done", a, "--result", "ok"))
        self.until("report", lambda: self.show(a).get("reportedAt"))
        self.assertEqual(self.saved()["tells"], [])
        self.assertEqual([t.split(":")[0] for t in self.inbox("asker")], ["BROWSER-JOB bj-lost lost"])
        self.assertIn("hand the job over again", self.inbox("asker")[0])
        self.assertIn("asker about bj-lost. ", self.inbox("ROUTE")[0])
        self.assertEqual((len(self.inbox("ROUTE")), len(self.inbox("other"))), (1, 1))
        self.assertFalse((self.state / "inbox/nolane.jsonl").exists())
        self.assertEqual([t for t in self.inbox(NAME) if "lost" in t], [])

    def test_the_line_about_damage_is_tried_until_it_arrives(self):
        self.hurt = True
        self.config(idle="1s")
        # past MAX_SENDS the pause doubles from 2 x POLL; at 0.02 the five more tries below take 1.24 s, not 6.2 s
        self.env["FLEET_BROWSER_JOBS_POLL"] = "0.02"
        box = self.state / "inbox/ROUTE.jsonl"
        box.mkdir(parents=True)
        a = self.request()
        self.assertIn("JOB " + a, self.ok(self.session("next")))
        self.settled(2)
        self.end_supervisors()
        self.put(lambda old: "{half")
        self.ok(self.fleet("tick", lane="ROUTE", role="route"))

        def tries():
            return sum("WARN send to ROUTE failed" in x for x in self.lines("browser-jobs/supervise.log"))
        self.until("more tries than a report gets", lambda: tries() > bj.MAX_SENDS + 5)
        self.until("idle stop", lambda: self.pane_gone() and self.roster()[NAME]["status"] == "parked")  # it needs no session
        box.rmdir()
        self.until("line", lambda: box.is_file() and self.inbox("ROUTE"))
        self.until("supervisor exit", lambda: not self.supervisors())
        self.assertEqual((len(self.inbox("ROUTE")), self.saved()["tells"]), (1, []))

    def test_the_pause_between_tries_grows(self):
        self.in_process()
        with bj.store() as doc:
            bj.tell(doc, "ROUTE", "about damage", keep=True)
        tries, now = [], 1e6

        def rounds(secs):
            nonlocal now
            n = len(tries)
            for _ in range(secs // 3):
                now += 3
                bj.send_notices()
            return len(tries) - n
        with mock.patch.object(bj, "send", lambda to, text: tries.append(now)), \
                mock.patch.object(bj.time, "time", lambda: now), mock.patch.dict(os.environ, FLEET_BROWSER_JOBS_POLL="3"):
            self.assertEqual(rounds(60), bj.MAX_SENDS)  # the first ones come every round
            rounds(3600)
            gaps = [b - a for a, b in zip(tries, tries[1:])]
            self.assertEqual(gaps, sorted(gaps))
            self.assertEqual((gaps[-1], rounds(3000)), (300, 10))  # and it never stops
            now -= 1e5  # a clock that was set back must not hold it for a day
            self.assertEqual(rounds(3), 1)
            with mock.patch.object(bj, "send", return_value=True):
                rounds(300)
        self.assertEqual(self.saved()["tells"], [])

    def test_a_paused_line_does_not_hold_up_the_next_one(self):
        self.in_process()
        now, sent = 1e6, []
        with bj.store() as doc:
            bj.tell(doc, "ROUTE", "paused", keep=True)
            doc["tells"][0].update(sends=bj.MAX_SENDS + 50, tried=now)
            bj.tell(doc, "asker", "next")
        with mock.patch.object(bj, "send", lambda to, text: sent.append((to, text)) or True), \
                mock.patch.object(bj.time, "time", lambda: now + 1):
            bj.send_notices()
        self.assertEqual(sent, [("asker", "next")])
        self.assertEqual([t["text"] for t in self.saved()["tells"]], ["paused"])

    def test_a_result_names_the_reserved_tab_and_never_its_address(self):
        self.in_process()
        rows = self.roster()
        rows["asker"].update(laneId="lane-one", session_id="one")
        self.roster(rows)
        with mock.patch.dict(os.environ, FLEET_NAME="asker", FLEET_BROWSER_JOBS_WAIT="0"), \
                mock.patch.object(bj, "spawn_supervisor"), contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())):
            bj.main(["request", "--text", "x"])
        j, = self.saved()["jobs"]
        self.assertEqual((j["fromLaneId"], j["fromSession"]), ("lane-one", "one"))
        tab = {"lane": "asker", "url": "https://example.test/?token=PRIVATE-FIXTURE", "target": "A"}
        records = {"key-1": dict(tab, job=j["id"]), "key-2": dict(tab, job="bj-other"), "key-3": tab}
        with mock.patch("fleet_browse.advisory_tab_records", return_value=records), bj.store() as doc:
            bj.close(doc["jobs"][0], "done", "the result", result="the result")
        j, = self.saved()["jobs"]
        self.assertEqual((j["tabs"], j["result"]), ("key-1", "the result"))
        self.assertIn("fleet browse tabs reopen key-1", j["notice"])
        for other in ("PRIVATE-FIXTURE", "key-2", "key-3"):
            self.assertNotIn(other, json.dumps(j))

    def test_damage_just_under_the_depth_limit_stays_readable(self):
        self.hurt = True
        self.in_process()
        for depth in range(90, 101):
            for where in ("session", "tells", "damaged", "jobs"):
                with self.subTest(depth=depth, where=where):
                    odd = json.loads("[" * depth + "]" * depth)
                    good = {"id": "bj-1", "from": "asker", "text": "x", "state": "queued", "at": "x", "t": 1.0}
                    doc = dict(bj._new(), jobs=[good])
                    doc[where] = {"session": {"error": odd}, "jobs": [good, odd]}.get(where, {"x": odd})
                    one, _ = bj._parse(json.dumps(doc).encode())
                    if one is None:  # too deep as it was: the whole file is kept instead
                        self.assertTrue(bj._deep(doc))
                        continue
                    two, bad = bj._parse(json.dumps(one).encode())
                    self.assertEqual((two, bad), (one, []))
                    self.assertEqual(two["jobs"], [good])
                    self.assertIn("[" * depth, json.dumps(two["damaged"]))

    def test_a_value_nested_too_deeply_is_damage_of_the_whole_file(self):
        self.hurt = True
        a = self.request()
        self.settled(1)
        for n, depth in enumerate((150, 1100, 200000)):  # json gives up at another depth on each Python
            with self.subTest(depth=depth):
                self.end_supervisors()
                odd = '"odd": %s%s' % ("[" * depth, "]" * depth)
                raw = self.put(lambda old: json.dumps(dict(json.loads(old), odd=0)).replace('"odd": 0', odd))
                b = self.request("after the damage")
                self.until("line to ROUTE", lambda: len(self.inbox("ROUTE")) == n + 1)
                self.assertIn(raw, [p.read_text() for p in self.kept()])
                self.assertEqual([j["id"] for j in self.jobs()], [b])
                self.assertIn("JOB " + b, self.ok(self.session("next")))
                self.ok(self.session("done", b, "--result", "ok"))
                self.until("report", lambda: self.show(b).get("reportedAt"))
        self.assertNotEqual(a, b)

    def test_request_with_a_held_lock_or_broken_text_saves_nothing(self):
        (self.state / "browser-jobs").mkdir()
        with open(self.state / "browser-jobs/jobs.lock", "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            t = time.time()
            r = self.job("request", "--text", "x", timeout=30)
            self.assertLess(time.time() - t, 20)
            self.assertEqual(r.returncode, 1, r.stdout)
            self.assertIn("Nothing was saved", r.stderr)
        for lang in ("en_US.UTF-8", "C"):
            r = self.job("request", "--text", b"caf\xe9", LC_ALL=lang)
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("UTF-8", r.stderr)
        self.assertEqual((self.jobs(), self.lines("starts")), ([], []))
        a = self.request("caf\u00e9")  # control, and a locale that can't print it
        r = self.job("next", lane=NAME, role="browse", LC_ALL="en_US.ISO8859-1", PYTHONIOENCODING="ascii")
        self.assertIn("caf\u00e9", self.ok(r))
        self.assertEqual(self.show(a)["state"], "running")

    def test_a_roster_that_is_empty_for_a_moment_loses_no_job(self):
        a = self.request()
        self.ok(self.session("next"))
        p = self.state / "roster.json"
        was = p.read_bytes()
        for text in ("", "{}"):
            p.write_text(text)
            time.sleep(2)  # ten rounds
            self.assertEqual(self.session("done", a, "--result", "x").returncode, 1)
            p.write_bytes(was)
            self.assertEqual(self.show(a)["state"], "running")
        self.ok(self.session("done", a, "--result", "ok"))
        self.assertEqual(len(self.lines("starts")), 1)

    # ---- one function, where the real command can't hit the moment
    def in_process(self):
        p = mock.patch.dict(os.environ, self.env)
        p.start()
        self.addCleanup(p.stop)

    def test_a_held_job_outlives_a_missing_row_but_not_for_good(self):
        self.in_process()
        j = {"id": "bj-1", "from": "asker", "text": "x", "state": "waiting", "at": "x", "t": 1.0, "waitOn": "auth", "why": "x",
             "run": "a|b|c", "session": "s"}
        doc = dict(bj._new(), jobs=[j])
        for now in (1000, 1029):
            bj.plan(doc, {}, "gone", now)
            self.assertEqual(j["state"], "waiting")
        bj.plan(doc, {"status": "parked", "session_id": "s"}, "gone", 1031)  # the row is back
        bj.plan(doc, {}, "gone", 1040)
        self.assertEqual(j["state"], "waiting")
        bj.plan(doc, {}, "gone", 1071)
        self.assertEqual(j["state"], "unclear")

    def test_command_output_that_is_not_utf8_is_still_an_answer(self):
        self.in_process()
        cmd = self.script("odd", "#!/bin/sh\nprintf 'caf\\351'\nexit 1\n")
        ok, out = bj.run_fleet([str(cmd)])
        self.assertEqual((ok, out), (False, "caf\ufffd"))
        self.assertTrue(bj._str(out))

    def test_half_a_copy_does_not_count_as_kept(self):
        self.hurt = True
        self.in_process()
        bj.os.makedirs(bj.base())
        p = self.state / "browser-jobs/jobs.json"
        p.write_text("{half")

        def part(src, dst):
            Path(dst).write_text("{h")
            raise OSError("disk full")
        with mock.patch.object(bj.os, "link", side_effect=OSError("no links")):
            with mock.patch.object(bj.shutil, "copyfile", part), self.assertRaises(OSError):
                bj._load()
            self.assertEqual((p.read_text(), [x for x in self.kept() if x.suffix == ".json"]), ("{half", []))
            bj._load()
        self.assertEqual([x.read_text() for x in self.kept() if x.suffix == ".json"], ["{half"])
        self.assertEqual(len(self.saved()["tells"]), 1)

    def test_null_session_fields_count_as_missing(self):
        self.in_process()
        job = {"id": "bj-1", "from": "asker", "text": "x", "state": "queued", "at": "x", "t": 1.0}
        r = {"status": "live", "pane": "%1", "session_id": "s"}
        held = dict(job, state="waiting", waitOn="human", why="x", told=True, paned=True, run=bj.token(r), session="s")
        for j, ps, want in ((job, "gone", "start"), (job, "own", "wake"), (held, "own", "show")):
            raw = json.dumps(dict(bj._new(), jobs=[j], session=dict.fromkeys(bj.SESSION_OK)))
            doc, bad = bj._parse(raw.encode())
            self.assertEqual((bad, bj.plan(doc, r, ps, 1e9)), ([], want))

    def test_jobs_on_hold_for_an_unknown_pane_are_reported_once(self):
        self.in_process()
        doc = dict(bj._new(), jobs=[{"id": "bj-1", "from": "asker", "text": "x", "state": "queued", "at": "x", "t": 1.0}])
        for now in (1000, 1299, 1300, 1400):
            self.assertIsNone(bj.plan(doc, {}, "unknown", now))
            self.assertEqual(len(doc["tells"]), int(now >= 1300))

    def test_supervise_lock_is_free_before_a_new_job_can_be_written(self):
        self.in_process()
        real, free = bj.store, []

        @bj.contextlib.contextmanager
        def store(*a):
            with real(*a) as doc:
                yield doc
            with open(self.state / "browser-jobs/supervise.lock", "a") as lk:  # jobs.lock was let go just now
                try:
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    free.append(True)
                except OSError:
                    free.append(False)
        with mock.patch.object(bj, "store", store), mock.patch.object(bj, "say"):
            self.assertEqual(bj.supervise(), 0)
        self.assertEqual(free, [True])

    def test_a_failed_save_at_the_exit_ends_or_keeps_the_lock(self):
        self.in_process()
        bj.os.makedirs(bj.base())
        (self.state / "browser-jobs/jobs.json").write_text(json.dumps(dict(bj._new(), session={"state": "live"})))
        real, held = bj._save, []

        def save(doc):
            with open(self.state / "browser-jobs/supervise.lock", "a") as lk:
                try:
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except OSError:
                    held.append(True)
            if len(held) == 1:
                raise OSError("disk full")
            real(doc)
        with mock.patch.object(bj, "_save", save), mock.patch.object(bj, "say"):
            self.assertEqual(bj.supervise(), 0)
        self.assertEqual(held, [True, True])

    def test_a_failure_after_the_lock_is_given_up_ends_the_supervisor(self):
        self.in_process()
        self.roster({NAME: {"name": NAME, "status": "live", "pane": "%1"}})
        with mock.patch.object(bj.fleet_roster, "update", side_effect=OSError("disk full")) as park, mock.patch.object(bj, "say"):
            self.assertEqual(bj.supervise(), 1)
        self.assertEqual(park.call_count, 1)  # a second round would run without supervise.lock

    def test_a_session_reopened_between_two_looks_is_shown_again(self):
        self.in_process()
        r = {"status": "live", "pane": "%1", "session_id": "s", "at": "x"}
        j = {"id": "bj-1", "from": "asker", "text": "x", "state": "waiting", "at": "x", "t": 1.0, "waitOn": "human", "why": "x",
             "run": bj.token(r), "session": "s"}
        doc = dict(bj._new(), jobs=[j])
        self.assertEqual(bj.plan(doc, r, "own", 1000), "show")
        j["paned"] = True
        doc["session"].update(shown="yes", paneVerb="show", paneAt=1000)
        self.assertIsNone(bj.plan(doc, r, "own", 1001))  # control: the same pane
        self.assertEqual(bj.plan(doc, dict(r, pane="%2", resumedAt="y"), "own", 1002), "show")

    def test_a_pane_that_changed_before_the_lock_gets_no_work(self):
        self.in_process()
        with bj.store() as doc:
            doc["jobs"].append({"id": "bj-1", "from": "asker", "text": "x", "state": "queued", "at": "x", "t": 1.0})
        self.roster({NAME: {"name": NAME, "status": "live", "pane": "%2"}})
        with mock.patch.dict(os.environ, FLEET_NAME=NAME), mock.patch.object(bj, "spawn_supervisor"):
            os.environ.pop("TMUX_PANE", None)
            with mock.patch.object(bj, "look", return_value=({"pane": "%1"}, "own")):
                self.assertRaises(bj.Refused, bj.cmd_next, None)
            self.assertEqual(self.saved()["jobs"][0]["state"], "queued")
            with mock.patch.object(bj, "look", return_value=({"pane": "%2"}, "own")):  # control
                bj.cmd_next(None)
        self.assertEqual(self.saved()["jobs"][0]["state"], "running")

    def test_a_second_hold_of_one_job_asks_for_the_pane_again(self):
        self.in_process()
        r = {"name": NAME, "status": "live", "pane": "%1", "session_id": "s"}
        self.roster({NAME: r})
        j = {"id": "bj-1", "from": "asker", "text": "x", "state": "waiting", "at": "x", "t": 1.0, "waitOn": "human", "why": "x",
             "run": bj.token(r), "session": "s", "paned": True}
        with bj.store() as doc:  # another job keeps the pane up, so only this job's own mark can ask
            doc["jobs"] += [dict(j, id="bj-2"), dict(j, state="running", runAt=1.0)]
            doc["session"].update(shown="yes", paneVerb="show", paneAt=1000, run=bj.token(r))
        self.assertNotEqual(bj.plan(bj._load(), r, "own", 1001), "show")  # control
        with mock.patch.dict(os.environ, FLEET_NAME=NAME), mock.patch.object(bj, "spawn_supervisor"):
            os.environ.pop("TMUX_PANE", None)
            bj.cmd_wait(mock.Mock(id="bj-1", on="human", why="again"))
        self.assertEqual(bj.plan(bj._load(), r, "own", 1001), "show")

    def test_the_tick_starts_a_supervisor_for_damage_alone(self):
        self.hurt = True
        self.in_process()
        bj.os.makedirs(bj.base())
        self.roster({})
        for text, want in ((json.dumps(bj._new()), 0), ("{half", 1), (json.dumps(dict(bj._new(), jobs=[5])), 1)):
            (self.state / "browser-jobs/jobs.json").write_text(text)
            with mock.patch.object(bj, "spawn_supervisor") as up:
                bj.recover()
            self.assertEqual(up.call_count, want, text)

    def test_the_tick_does_not_wait_for_tmux(self):
        self.in_process()
        bj.os.makedirs(bj.base())
        (self.state / "browser-jobs/jobs.json").write_text(json.dumps(bj._new()))
        for status, want in (("live", 1), ("parked", 0)):
            self.roster({NAME: {"name": NAME, "status": status, "pane": "%1"}})
            with mock.patch.object(bj.fleet_pane_owner, "snapshot") as ask, mock.patch.object(bj, "spawn_supervisor") as up:
                bj.recover()
            self.assertEqual((ask.call_count, up.call_count), (0, want))

    def test_waiting_job_keeps_the_session_up(self):
        self.config(idle="1s")
        a = self.request()
        self.ok(self.session("next"))
        self.ok(self.session("wait", a, "--on", "decide", "--why", "may I post this"))
        self.until("notice sent", lambda: self.show(a).get("reportedAt"))
        end = time.time() + 3  # well past idle
        while time.time() < end:
            self.assertFalse(self.pane_gone())
            time.sleep(0.2)
        self.ok(self.session("resume", a))
        self.ok(self.session("done", a, "--result", "ok"))
        self.until("idle stop", self.pane_gone)

    def test_idle_session_lost_in_a_reboot_is_not_a_dead_desk(self):
        a = self.request()
        self.ok(self.session("next"))
        self.ok(self.session("done", a, "--result", "ok"))
        self.until("report", lambda: self.show(a).get("reportedAt"))
        self.until("spawned supervisors", lambda: sum(x.endswith((" up", " not needed"))
                                                      for x in self.lines("browser-jobs/supervise.log")) == 3)
        self.end_supervisors()
        kill_own_tmux(self.sock)

        rows = self.roster()

        def plan(*argv):
            out = self.ok(self.fleet("restore", *argv, lane="ROUTE", role="route"))
            return out, [x.split("  ")[1] for x in out.splitlines() if x.startswith(NAME + "  ")]
        self.roster(dict(rows, BROWSE=dict(rows[NAME], name="BROWSE")))
        out, mine = plan("--dry-run")
        self.assertEqual(mine, ["skip"])
        self.assertIn("\nBROWSE  desk  desk pane dead", out)  # control: the standing desk with the same row
        self.assertIn("handoff BROWSE\n", out)
        self.assertNotIn("handoff " + NAME, out)
        self.roster(rows)
        out, mine = plan()  # before the first tick after a reboot
        self.assertEqual((mine, "plain brief" in out, (self.state / "handoff" / (NAME + ".md")).exists()), (["skip"], False, False))
        self.assertEqual(self.roster()[NAME]["status"], "live")
        self.ok(self.fleet("tick", lane="ROUTE", role="route"))
        self.until("parked row", lambda: self.roster()[NAME]["status"] == "parked")
        self.assertEqual(plan("--dry-run")[1], ["skip"])
        r = self.job("next", lane=NAME, role="browse", TMUX_PANE=self.roster()[NAME]["pane"])
        self.assertEqual(r.returncode, 1, r.stdout)  # a new session with the old pane id, before its own row is there
        self.assertEqual(len(self.lines("starts")), 1)

    def test_a_park_keeps_a_held_job_and_a_new_job_reopens_the_session(self):
        (self.root / "nohost-roles.toml").write_text('[idle_park]\nbrowse = "15m"\n')
        a = self.request("needs a click")
        self.ok(self.session("next"))
        self.ok(self.session("wait", a, "--on", "human", "--why", "captcha"))
        self.until("show", lambda: self.lines("pane-calls"))
        sid = self.roster()[NAME]["session_id"]
        self.ok(self.fleet("park", NAME, "--no-compact", "--force", lane="ROUTE", role="route"))
        self.until("line to DECIDE", lambda: [t for t in self.inbox("DECIDE") if "was parked" in t and "captcha" in t])
        self.assertEqual(self.show(a)["state"], "waiting")
        self.until("supervisor exit", lambda: not self.supervisors())
        b = self.request("another one")
        self.until("reopened", lambda: len(self.lines("starts")) == 2)
        self.until("shown again", lambda: self.lines("pane-calls") == ["show " + NAME] * 2)
        self.assertEqual(self.roster()[NAME]["session_id"], sid)
        self.assertIn("JOB " + b, self.ok(self.session("next")))
        self.ok(self.session("done", b, "--result", "ok"))
        self.ok(self.session("resume", a))
        self.ok(self.session("done", a, "--result", "ok"))

    def test_a_job_that_is_never_closed_is_reported(self):
        self.env["FLEET_BROWSER_JOBS_NUDGE"] = "1"
        a = self.request()
        self.ok(self.session("next"))
        self.until("line to ROUTE", lambda: [t for t in self.inbox("ROUTE") if a in t and "still running" in t])
        self.assertEqual(sum("BROWSER-JOB-CHECK" in t for t in self.inbox(NAME)), 3)
        self.assertEqual(self.show(a)["state"], "running")

    def test_standing_browse_desk_is_left_alone(self):
        rows = self.roster()
        rows["BROWSE"] = {"name": "BROWSE", "cli": "claude", "role": "browse", "status": "parked", "idleParked": True,
                          "laneId": "fixture-browse"}
        self.roster(rows)
        (self.state / "auto").touch()
        self.config(idle="1s")
        self.state_is(self.request(), "done")
        self.until("idle stop", lambda: self.roster()[NAME].get("status") == "parked" and self.pane_gone())
        self.assertEqual(self.roster()["BROWSE"], rows["BROWSE"])
        self.assertEqual(self.inbox("BROWSE"), [])

    def test_request_text_is_only_data(self):
        first = self.request("harmless")
        want = self.lines("argv")
        rows = set(self.roster())
        self.ok(self.session("next"))
        self.ok(self.session("done", first, "--result", "ok"))
        self.kill_pane()
        self.until("parked row", lambda: self.roster()[NAME].get("status") == "parked")
        hostile = ("--role route --dir / --cli codex\n; fleet launch evil prompt x\n$(touch {0}/pwned) `touch {0}/pwned`"
                   .format(self.root))
        a = self.request(hostile, FLEET_DIR="/", FLEET_PRELAUNCH_HOOK="touch %s/hooked" % self.root)
        self.until("second start", lambda: len(self.lines("starts")) == 2)

        def settled(argv):  # the session id differs from launch to launch
            return [x for i, x in enumerate(argv) if i == 0 or argv[i - 1] != "--session-id"]
        self.assertEqual(settled(self.lines("argv")), settled(want))
        self.assertEqual(set(self.roster()), rows)
        self.assertEqual(rows, {"asker", "other", NAME})
        row = self.roster()[NAME]
        self.assertEqual((row["role"], row["cli"], row["dir"]), ("browse", "claude", str(self.work)))
        self.assertIn("FLEET_ROLE=browse", self.lines("session-env"))
        self.assertFalse((self.root / "pwned").exists() or (self.root / "hooked").exists())
        self.assertNotIn("evil", "\n".join(self.lines("argv")))
        out = self.ok(self.session("next"))
        self.assertIn("JOB " + a, out)
        self.assertIn(hostile, out)

    def test_a_worker_still_cannot_drive_lanes_or_the_session(self):
        a = self.request()
        for argv in (("launch", "x", "prompt", str(KIT_PROMPT)), ("stop", NAME), ("park", NAME)):
            r = self.fleet(*argv)
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertIn("worker", r.stderr)
        for argv in (("next",), ("done", a, "--result", "x"), ("fail", a, "--why", "x"), ("resume", a)):
            self.assertEqual(self.job(*argv).returncode, 2)
        self.assertEqual(self.job("request", "--text", "x", "--role", "route").returncode, 2)
        self.assertFalse(self.pane_gone())
        self.assertIn("JOB " + a, self.ok(self.session("next")))  # control

    def test_who_may_ask_and_cancel(self):
        for lane in (None, "stranger", "asker@elsewhere", NAME):
            r = self.job("request", "--text", "x", lane=lane)
            self.assertEqual(r.returncode, 2, r.stdout)
        self.assertFalse((self.state / "browser-jobs").exists())
        a = self.request()
        self.assertEqual(self.job("cancel", a, lane="other").returncode, 2)
        self.ok(self.job("cancel", a))
        self.assertIn("NONE", self.ok(self.session("next")))
        b = self.request()
        self.ok(self.session("next"))
        self.assertEqual(self.job("cancel", b).returncode, 2)

    def test_every_cli_can_ask(self):
        (self.state / "auto").touch()
        rows = {c + "-lane": {"name": c + "-lane", "cli": c, "role": "worker", "status": "parked"} for c in CLIS}
        self.roster(rows)
        ids = {lane: self.request("from " + lane, lane=lane) for lane in rows}
        for lane, jid in ids.items():
            self.state_is(jid, "done")
            self.until("report to " + lane, lambda: [t for t in self.inbox(lane) if jid in t])
            self.assertEqual(len(self.inbox(lane)), 1)
        self.assertEqual(len(self.lines("starts")), 1)


if __name__ == "__main__":
    unittest.main()
