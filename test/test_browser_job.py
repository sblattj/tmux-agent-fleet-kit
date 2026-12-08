"""fleet browser-job (issue #483) through the real bin/fleet: own state dir, own tmux server, a stub CLI, no browser."""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from no_host_tick import no_host_tick
from own_tmux import kill_own_tmux

FLEET = str(HERE.parent / "bin/fleet")
KIT_PROMPT = HERE.parent / "lib/browser_jobs_prompt.md"
NAME = "BROWSER-JOBS"
CLIS = ("claude", "codex", "opencode", "kiro", "agy")
# One line per start. With $FLEET_STATE/auto present it works like the real session: on start and on each wake it takes
# jobs until there are none.
STUB = r'''#!/usr/bin/env bash
printf '%s\n' "$$" >> "$FLEET_STATE/starts"
printf '%s\n' "$@" > "$FLEET_STATE/argv"
env | sort > "$FLEET_STATE/session-env"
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
        tmp = tempfile.TemporaryDirectory(prefix="bj")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state, self.conf, self.work = self.root / "state", self.root / "conf", self.root / "work"
        for d in (self.state, self.conf, self.work):
            d.mkdir()
        stub = self.script("stub-claude", STUB)
        self.sock = "bj-" + self.root.name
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

    def supervisors(self):
        """Live supervisor pids of this test, from its own log."""
        pids = [int(x.split()[2]) for x in self.lines("browser-jobs/supervise.log")
                if x.endswith(" up") and x.split()[1] == "supervisor"]
        live = []
        for p in pids:
            cmd = subprocess.run(["ps", "-p", str(p), "-o", "command="], capture_output=True, text=True).stdout
            if "fleet_browser_job.py supervise" in cmd:
                live.append(p)
        return live

    def end_supervisors(self):
        for p in self.supervisors():
            try:
                os.killpg(p, signal.SIGKILL)  # its own session: the fleet command it is running goes too
            except ProcessLookupError:
                pass
        self.until("end of the supervisors", lambda: not self.supervisors(), 10)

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
        self.assertEqual(len(self.lines("starts")), 1, self.log())
        self.assertEqual(len(self.supervisors()), 1)
        (self.state / "auto").touch()  # a wake gets all six done by that one session
        self.until("six done", lambda: all(j["state"] == "done" for j in self.jobs()))
        self.assertEqual(len(self.lines("starts")), 1)

    def test_request_during_the_stop_is_not_lost(self):
        # tmux kill-pane waits for the test, so the request lands inside the stop
        real = subprocess.run(["sh", "-c", "command -v tmux"], env=self.env, capture_output=True, text=True).stdout.strip()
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

    def test_broken_store_does_not_break_the_tick_and_is_kept(self):
        self.request()
        self.end_supervisors()
        p = self.state / "browser-jobs/jobs.json"
        p.write_text("{half")
        r = self.fleet("tick", lane="ROUTE", role="route")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("WARN browser jobs", r.stdout)
        self.assertEqual(self.job("request", "--text", "x").returncode, 1)
        self.assertEqual(p.read_text(), "{half")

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

        def plan():
            out = self.ok(self.fleet("restore", "--dry-run", lane="ROUTE", role="route"))
            return [x for x in out.splitlines() if x.startswith(NAME + "  ")][0]
        self.assertIn("desk pane dead", plan())  # control: what a restore would see without the tick
        self.ok(self.fleet("tick", lane="ROUTE", role="route"))
        self.until("parked row", lambda: self.roster()[NAME]["status"] == "parked")
        self.assertIn("skip", plan())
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
