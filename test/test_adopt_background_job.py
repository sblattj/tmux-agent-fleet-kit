#!/usr/bin/env python3
"""A DECIDE desk run as a background job, with no tmux pane: `fleet desks adopt DECIDE --pid N` (issue #836).

Stdlib only; no tmux. The job is a stub CLI (python3 through a symlink named `claude`, as in test_unregistered_desk.py)
started as the child of a stub daemon, itself a `claude` stub detached to init/launchd (double fork + setsid), so no
tmux and no test runner is above either. That is the shape of a Claude Code background job: a CLI process its daemon
started, with no session id and no FLEET_ROLE on its command line. The job runs each command a test hands it as its own
child, so the command's process ancestry is the job's.

Red before #836: adopt has no --pid and refuses ("no pane runs DECIDE"), so the job's previews stay refused. Green:
adopt --pid registers the job (refusing a lane role, the job itself, the daemon, a non-CLI pid, another lane's pid, a
pid resuming another session, and any pid while the desk is registered), and after it the job previews and peer_sends.
A pane-less adoption record without the paneless marker is still refused.
"""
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import FLEET, HERE, LivingBase  # noqa: E402
from lane_env import without_lane  # noqa: E402
from test_unregistered_desk import RUNNER, stub_python, wait_for  # noqa: E402

sys.path.insert(0, str(HERE.parent / "lib"))
import fleet_desk_adopt as adoption  # noqa: E402

MESH = str(HERE.parent / "lib" / "fleet_mesh.py")
ADOPT_LIB = str(HERE.parent / "lib" / "fleet_desk_adopt.py")
# #929: adopt scans the whole process table for a job resuming a session, so each test process gets its own ids:
# shards of one file, and the files that import these, run at once and must never see each other's jobs.
SID = "6a1d2e3f-aaaa-bbbb-cccc-%012x" % os.getpid()
OTHER_SID = "7b2e3f40-aaaa-bbbb-cccc-%012x" % os.getpid()
# The dead desk's pid, above every pid macOS and Linux give out (#1122). The pid of a process that has just ended is given
# out again within minutes on a busy machine, and adopt then rightly says that the desk may be alive.
NO_PID = 4194305

# The stub daemon: starts one job (the stub CLI running RUNNER in its own dir) as its child, records both pids, waits.
DAEMON = r'''
import os, subprocess, sys, time
d, cli, runner, job = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
os.makedirs(job, exist_ok=True)
with open(os.path.join(d, "extra")) as f:  # not in this daemon's own argv: a session id there would be held by it too
    subprocess.Popen([cli, runner, job] + f.read().split())
with open(os.path.join(d, "pid.tmp"), "w") as f:
    f.write(str(os.getpid()))
os.replace(os.path.join(d, "pid.tmp"), os.path.join(d, "pid"))
while True:
    time.sleep(1)
'''

# Detach: double fork + setsid, so init/launchd is the parent and nothing of the test's ancestry is above.
DETACH = r'''
import os, sys
if os.fork():
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
os.execv(sys.argv[1], sys.argv[1:])
'''


def comm(pid):
    return os.path.basename(subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], stdout=subprocess.PIPE,
                                           text=True).stdout.strip())


class AdoptBackgroundJob(LivingBase):
    def setUp(self):
        super().setUp()
        # under /tmp: a socket path over 104 bytes fails on macOS ("File name too long"), so tmux could not even say
        # that no server runs at the test's socket; no server is started here
        self.env["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="abj.", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.env["TMUX_TMPDIR"], True)
        # adopt looks at the Claude folder of every running process, also of one that has it in the fleet's real records:
        # a work copy may only look there
        self.env["FLEET_REAL_RECORDS"] = "read"
        (self.root / "bin").mkdir()
        self.cli = str(self.root / "bin" / "claude")
        os.symlink(stub_python(), self.cli)
        (self.root / "runner.py").write_text(RUNNER)
        (self.root / "daemon.py").write_text(DAEMON)
        self.roster({"DECIDE": {"name": "DECIDE", "role": "decide", "mode": "desk", "cli": "claude", "status": "live",
                                "pid": NO_PID, "pane": "%999", "session_id": SID, "at": "2026-01-01T00:00:00Z"},
                     "ROUTE": {"name": "ROUTE", "role": "route", "mode": "desk", "cli": "claude", "status": "live",
                               "pane": None}})
        self.daemon, self.job = self.start_job("main")
        if comm(self.job) != "claude" or comm(self.daemon) != "claude":
            self.skipTest("ps shows the stub CLI as %r, not claude, on this system" % comm(self.job))
        self.ready("d1")

    # ---- helpers

    def start_job(self, label, extra=()):
        """(daemon pid, job pid): a detached stub daemon and the stub CLI job it started."""
        d = self.root / ("daemon-" + label)
        d.mkdir()
        (d / "extra").write_text(" ".join(extra))
        job = self.root / ("job-" + label)
        subprocess.run([sys.executable, "-c", DETACH, self.cli, str(self.root / "daemon.py"), str(d), self.cli,
                        str(self.root / "runner.py"), str(job)],
                       env=without_lane(self.env), check=True, timeout=30)
        wait_for(d / "pid")
        wait_for(job / "pid")
        dpid, jpid = int((d / "pid").read_text()), int((job / "pid").read_text())
        self.addCleanup(self.kill, dpid)
        self.addCleanup(self.kill, jpid)
        setattr(self, "dir_%d" % jpid, (job, [0]))
        return dpid, jpid

    @staticmethod
    def kill(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    def roster(self, rows):
        path = self.state / "roster.json"
        d = json.loads(path.read_text()) if path.exists() else {}
        d.update(rows)
        path.write_text(json.dumps(d))

    def row(self, name="DECIDE"):
        return json.loads((self.state / "roster.json").read_text())[name]

    def in_job(self, argv, inp=None, job=None, **env):
        """Run argv as a child of the job; (rc, output). The env has no lane identity, as a background job's has none."""
        d, n = getattr(self, "dir_%d" % (job or self.job))
        i = n[0]
        e = {k: v for k, v in dict(without_lane(self.env), **env).items() if v is not None}
        (d / "req.tmp").write_text(json.dumps({"argv": argv, "env": e, "input": inp}))
        os.replace(d / "req.tmp", d / ("req-%d.json" % i))  # #929: the runner never reads a half-written request
        n[0] += 1
        wait_for(d / ("rc-%d" % i), 160)
        return int((d / ("rc-%d" % i)).read_text()), (d / ("out-%d" % i)).read_text()

    def as_who(self, mode, *args, **env):
        p = subprocess.run([sys.executable, str(HERE / "fleet_as.py"), mode, "--", FLEET] + list(args),
                           env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           timeout=120)
        return p.returncode, p.stdout

    def adopt(self, *args, **env):
        return self.as_who("human", "desks", "adopt", "DECIDE", *args, **env)

    def preview(self):
        return self.in_job([FLEET, "outbox", "preview", "d1"])

    def peer_send(self):
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "peer_send", "arguments": {"to": "ROUTE", "text": "job check"}}}]
        rc, out = self.in_job([sys.executable, MESH, "serve"], "".join(json.dumps(r) + "\n" for r in reqs),
                              FLEET_WAKE_SPAWN="0")
        res = [json.loads(ln) for ln in out.splitlines() if ln.startswith("{")][-1]["result"]
        return res["isError"], res["content"][0]["text"]

    def not_adopted(self):
        self.assertNotIn("adopted", self.row())

    # ---- the case

    def test_background_job_is_adopted_by_pid_and_then_previews(self):
        # 1. before: the job's preview is refused (it resolves as no desk) and adopt without --pid finds no pane
        rc, out = self.preview()
        print("verdict preview before adopt: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("requires the live DECIDE desk", out)
        rc, out = self.adopt()
        print("verdict adopt with no pane: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("no pane runs DECIDE", out)
        self.not_adopted()

        # 2. refusals, each leaving the row unadopted
        rc, out = self.adopt("--pid", str(self.job), FLEET_ROLE="worker")
        print("verdict adopt --pid as a worker: rc=%d %r" % (rc, out))
        self.assertNotEqual(rc, 0)
        rc, out = self.as_who("lane:worker:W-ADOPT-PID", "desks", "adopt", "DECIDE", "--pid", str(self.job))
        print("verdict adopt --pid from a worker lane: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("only ROUTE or the human adopts a desk", out)
        rc, out = self.in_job([FLEET, "desks", "adopt", "DECIDE", "--pid", str(self.job)])
        print("verdict adopt --pid from the job itself: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("never adopts itself", out)
        rc, out = self.adopt("--pid", str(self.daemon))
        print("verdict adopt --pid of the daemon: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("parent of CLI process %d" % self.job, out)
        sleeper = subprocess.Popen(["sleep", "60"])
        self.addCleanup(sleeper.kill)
        rc, out = self.adopt("--pid", str(sleeper.pid))
        print("verdict adopt --pid of a non-CLI process: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("no fleet CLI", out)
        rc, out = self.adopt("--pid", str(self.job), "--pane", "%1")
        print("verdict adopt with --pid and --pane: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 2)
        self.roster({"W-HELD": {"name": "W-HELD", "role": "worker", "cli": "claude", "status": "live",
                                "pid": self.job}})
        rc, out = self.adopt("--pid", str(self.job))
        print("verdict adopt --pid of another lane's session: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("another live lane's session", out)
        d = json.loads((self.state / "roster.json").read_text())
        d.pop("W-HELD")
        (self.state / "roster.json").write_text(json.dumps(d))
        _, other = self.start_job("other", extra=["--resume", OTHER_SID])
        rc, out = self.adopt("--pid", str(other))
        print("verdict adopt --pid of a job resuming another session: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("resumes session %s" % OTHER_SID, out)
        self.not_adopted()

        # 3. dry run, then adopt from the human's own shell
        rc, out = self.adopt("--pid", str(self.job), "--dry-run")
        print("verdict adopt --pid --dry-run: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 0, out)
        self.assertIn("would adopt DECIDE: background pid %d" % self.job, out)
        self.not_adopted()
        rc, out = self.adopt("--pid", str(self.job))
        print("verdict adopt --pid: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 0, out)
        row = self.row()
        self.assertEqual((row["pid"], row["pane"], row["status"]), (self.job, None, "live"))
        self.assertEqual((row["adopted"]["pid"], row["adopted"]["pane"], row["adopted"]["paneless"],
                          row["adopted"]["by"]), (self.job, None, True, "human"))
        rc, out = self.adopt("--pid", str(self.job))
        self.assertEqual(rc, 0, out)
        self.assertIn("already registered", out)
        p = subprocess.run([sys.executable, ADOPT_LIB, "check", "DECIDE"], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=60)
        print("verdict check after adopt: %r" % p.stdout)
        self.assertIn("DECIDE registered", p.stdout)

        # 4. a live registered desk is never replaced, not even by another pane-less CLI
        _, third = self.start_job("third")
        rc, out = self.adopt("--pid", str(third))
        print("verdict adopt --pid while registered: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("registered already", out)
        self.assertEqual(self.row()["pid"], self.job)

        # 5. the job previews and peer_sends; the other job is still no desk
        # issue #1033: the adopted desk, which has no FLEET_NAME, still acts under its own name
        rc, out = self.in_job([sys.executable, "-c", "import sys; sys.path.insert(0, %r); import fleet_mesh, fleet_caller; "
                               "print(fleet_mesh.acting_name(), fleet_caller.answer_caller())"
                               % os.path.dirname(MESH)])
        print("verdict the adopted desk's own name: rc=%d %r" % (rc, out))
        self.assertEqual((rc, out.split()[0]), (0, "DECIDE"), out)
        rc, out = self.preview()
        print("verdict preview after adopt: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 0, out)
        self.assertIsInstance(json.loads(out)["number"], int)
        err, text = self.peer_send()
        print("verdict peer_send after adopt: isError=%s %r" % (err, text))
        self.assertFalse(err, text)
        rows = [json.loads(x) for x in (self.state / "inbox" / "ROUTE.jsonl").read_text().splitlines()]
        self.assertEqual([(r["from"], r["text"]) for r in rows], [("DECIDE", "job check")])
        rc, out = self.in_job([FLEET, "outbox", "preview", "d1"], job=third)
        print("verdict preview from an unadopted pane-less job: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)

    def test_a_paneless_record_needs_the_marker(self):
        start = adoption.proc_start(self.job)
        self.assertIsNotNone(start)
        rec = {"pid": self.job, "start": start, "pane": None, "at": "2026-01-01T00:00:00Z", "by": "human"}
        self.roster({"DECIDE": dict(self.row(), pid=self.job, pane=None, adopted=rec)})
        rc, out = self.preview()
        print("verdict preview with a pane-less record and no marker: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("requires the live DECIDE desk", out)
        self.roster({"DECIDE": dict(self.row(), adopted=dict(rec, paneless=True))})
        rc, out = self.preview()
        print("verdict preview with the marker (control): rc=%d %r" % (rc, out))
        self.assertEqual(rc, 0, out)


class TmuxAbove(unittest.TestCase):
    """adopt --pid refuses a CLI with tmux above it (it is a pane's session; --pane keeps that pane bound). In-process
    with a forged ps table, so it needs no tmux."""

    def test_a_cli_under_tmux_is_refused(self):
        state = tempfile.mkdtemp(prefix="adopt-pid.")
        self.addCleanup(shutil.rmtree, state, True)
        with open(os.path.join(state, "roster.json"), "w") as f:
            json.dump({"DECIDE": {"name": "DECIDE", "role": "decide", "mode": "desk", "cli": "claude",
                                  "status": "live", "pid": 2, "pane": "%999"}}, f)
        table = {4242: (4100, "claude"), 4100: (4000, "zsh"), 4000: (1, "tmux"), 1: (0, "launchd")}
        with mock.patch.dict(os.environ, {"FLEET_STATE": state, "FLEET_ROLE": ""}), \
                mock.patch.object(adoption, "proc_table", return_value=table):
            with self.assertRaises(adoption.Refused) as cm:
                adoption.adopt_pid("DECIDE", 4242)
        print("verdict adopt --pid under tmux: %s" % cm.exception)
        self.assertIn("runs under tmux (pid 4000)", str(cm.exception))
        self.assertIn("--pane", str(cm.exception))
        # control: the same process with no tmux above it passes the tmux check (and stops later, at the caller gate)
        table = {4242: (1, "claude"), 1: (0, "launchd")}
        with mock.patch.dict(os.environ, {"FLEET_STATE": state, "FLEET_ROLE": "worker"}), \
                mock.patch.object(adoption, "proc_table", return_value=table), \
                mock.patch.object(adoption, "proc_command", return_value="claude"):
            with self.assertRaises(adoption.Refused) as cm:
                adoption.adopt_pid("DECIDE", 4242)
        print("verdict adopt --pid with no tmux above (control): %s" % cm.exception)
        self.assertIn("role worker can't adopt", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
