#!/usr/bin/env python3
"""Side runs: `fleet side run [...] -- CMD` launches a detached child and registers it in one step (issue #15).

Stdlib only. Throwaway FLEET_STATE, a stub tmux on PATH (the watcher's wake never reaches a real pane), and
`sh -c` stub children. Every check goes through the real entry point (bin/fleet side run ...).
The inbox assertion needs the #14 watcher (lib/fleet_side_watch.py) and is skipped until it exists.
"""
import json
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_mesh  # noqa: E402
HAS_WATCHER = os.path.exists(os.path.join(ROOT, "lib", "fleet_side_watch.py"))


class SideRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fleet-side-run-")
        self.state = os.path.join(self.tmp, "state")
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(self.state)
        os.makedirs(bindir)
        tmux = os.path.join(bindir, "tmux")
        with open(tmux, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(tmux, 0o755)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"L": {"name": "L", "cli": "claude", "mode": "prompt", "session_id": "u-1",
                             "port": None}}, f)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        self.env.update(FLEET_STATE=self.state, FLEET_NAME="L", FLEET_SIDE_POLL="0.2", FLEET_WAKE_SPAWN="0",
                        FLEET_TMUX_SOCKET="side-run-test", CLAUDECODE="",
                        PATH=bindir + os.pathsep + os.environ.get("PATH", ""))

    def tearDown(self):
        for r in self._rows():
            try:
                os.killpg(int(r["pid"]), 9)
            except (OSError, TypeError, ValueError):
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_side(self, *cmd, extra=(), timeout=30):
        t0 = time.monotonic()
        r = subprocess.run(["bash", FLEET, "side", "run", "--host", "stub", "--bound", "30s"] + list(extra)
                           + ["--"] + list(cmd), capture_output=True, text=True, env=self.env, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        return r, time.monotonic() - t0

    def _rows(self):
        # issue #307: the store is rewritten in place under LOCK_EX; read it as the product does, under LOCK_SH
        return fleet_mesh._parse_lines(os.path.join(self.state, "sides.jsonl"))

    def wait_ended(self, sid, secs=5.0, tokens=False):
        end = time.monotonic() + secs
        row = None
        while time.monotonic() < end:
            row = next((r for r in self._rows() if r["id"] == sid), None)
            if row and row.get("endedAt") and (not tokens or row.get("tokensIn") is not None):
                return row
            time.sleep(0.05)
        return row

    def parse_out(self, r):
        self.assertEqual(r.returncode, 0, r.stderr)
        parts = r.stdout.strip().split()
        self.assertEqual(len(parts), 4, r.stdout)
        sid, kv = parts[0], dict(p.split("=", 1) for p in parts[1:])
        self.assertRegex(sid, r"^S\d+$")
        self.assertEqual(sorted(kv), ["log", "pid", "result"])
        return sid, kv

    def log_text(self, sid):
        with open(os.path.join(self.state, "sides", sid, "log")) as f:
            return f.read()

    def test_1_done_with_tokens_and_log(self):
        # Issue #15: the run returns at once, without waiting for CMD. Checked on order, not on a clock (Q822): CMD
        # waits for a gate file the test makes only after `side run` has returned, so a `side run` that waited for
        # CMD never returns (TimeoutExpired, red), and no runner load can make the right one late. The row must be
        # there and still open before the gate. The old 1 s limit went red on loaded CI runners at 1.05-1.15 s with
        # nothing wrong (gh runs 48434576770, 48438576148, 48458872797).
        gate = os.path.join(self.tmp, "gate")
        held = ('i=0; while [ ! -e %s ] && [ $i -lt 600 ]; do sleep 0.05; i=$((i+1)); done; '  # self-bounded: 30 s
                'echo hi; echo "{\\"tokens\\":{\\"in\\":3,\\"out\\":4}}" > "$FLEET_SIDE_RESULT"' % shlex.quote(gate))
        try:
            try:
                r, _ = self.run_side("sh", "-c", held, timeout=20)
            except subprocess.TimeoutExpired:
                self.fail("fleet side run did not return while its CMD was still held: it waits for CMD")
            sid, kv = self.parse_out(r)
            row = next((x for x in self._rows() if x["id"] == sid), None)
            self.assertIsNotNone(row)
            self.assertFalse(row.get("endedAt"), "the row ended while CMD was still held: %s" % row)
        finally:
            with open(gate, "w"):
                pass
        self.assertEqual(kv["log"], os.path.join(self.state, "sides", sid, "log"))
        self.assertEqual(kv["result"], os.path.join(self.state, "sides", sid, "result.json"))
        row = self.wait_ended(sid, secs=15, tokens=True)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "done", row)
        self.assertEqual(row["exit"], 0, row)
        self.assertEqual(row["tokensIn"], 3, row)
        self.assertEqual(row["tokensOut"], 4, row)
        self.assertEqual(row["parent"], "L")
        self.assertEqual(row["host"], "stub")
        self.assertEqual(row["boundSec"], 30)
        self.assertEqual(row["log"], kv["log"])
        self.assertEqual(row["result"], kv["result"])
        self.assertEqual(row["pid"], int(kv["pid"]))
        self.assertIn("hi", self.log_text(sid))

    def test_1a_returns_while_the_run_goes_on(self):
        # Issue #15: "returns at once without waiting for the run". Checked on order, as test_1 is, not on a clock
        # (#807): CMD runs until a gate file the test makes only after `side run` has returned, so a `side run` that
        # waited for CMD never returns (TimeoutExpired, red). The old check, a `sleep 8` CMD and a call under 8 s, went
        # red on a loaded Linux VM at 8.75 s with nothing wrong. CMD bounds itself at 120 s, well past the 60 s call.
        gate = os.path.join(self.tmp, "gate")
        held = 'i=0; while [ ! -e %s ] && [ $i -lt 2400 ]; do sleep 0.05; i=$((i+1)); done' % shlex.quote(gate)
        try:
            try:
                r, _ = self.run_side("sh", "-c", held, extra=("--bound", "5m"), timeout=60)  # no watcher kill in 60 s
            except subprocess.TimeoutExpired:
                self.fail("fleet side run did not return while its CMD was still held: it waits for CMD")
            sid, kv = self.parse_out(r)
            row = next((x for x in self._rows() if x["id"] == sid), None)
            self.assertIsNotNone(row)
            self.assertFalse(row.get("endedAt"), row)
            os.kill(int(kv["pid"]), 0)  # raises if the child is already gone
        finally:
            with open(gate, "w"):
                pass

    @unittest.skipUnless(HAS_WATCHER, "needs the #14 watcher (lib/fleet_side_watch.py)")
    def test_1b_parent_gets_one_inbox_line(self):
        r, _ = self.run_side("sh", "-c", "echo hi")
        sid, _ = self.parse_out(r)
        self.wait_ended(sid)
        inbox = os.path.join(self.state, "inbox", "L.jsonl")
        end = time.monotonic() + 30  # a bound, not a wait: loaded hosts are slow (#738)
        lines = []
        while time.monotonic() < end:
            if os.path.exists(inbox):
                with open(inbox) as f:
                    lines = [ln for ln in f if ln.strip()]
                if lines:
                    break
            time.sleep(0.1)
        time.sleep(1.0)  # a second message would land here
        with open(inbox) as f:
            lines = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0]["text"].startswith("side %s" % sid), lines[0])

    @unittest.skipUnless(HAS_WATCHER, "needs the #14 watcher (lib/fleet_side_watch.py)")
    def test_1c_stable_result_file_does_not_end_a_live_child(self):
        # issue #42: an ach-style host writes its record early, then works. With a 0.2 s poll the watcher's
        # stable-result rule fired after ~0.6 s; the run must stay running until the real child exits.
        r, _ = self.run_side("sh", "-c", 'echo "{\\"tokens\\":{\\"in\\":0,\\"out\\":0}}" > "$FLEET_SIDE_RESULT"; '
                             'sleep 8; echo "{\\"tokens\\":{\\"in\\":7,\\"out\\":8}}" > "$FLEET_SIDE_RESULT"; exit 3')
        sid, kv = self.parse_out(r)
        time.sleep(2.0)  # ~10 polls with the result file unchanged
        row = next(x for x in self._rows() if x["id"] == sid)
        self.assertEqual(row["status"], "running", row)
        self.assertIsNone(row.get("endedAt"), row)
        os.kill(int(kv["pid"]), 0)  # the child really is still alive
        row = self.wait_ended(sid, secs=30, tokens=True)
        self.assertEqual(row["status"], "failed", row)
        self.assertEqual(row["exit"], 3, row)
        self.assertEqual((row["tokensIn"], row["tokensOut"]), (7, 8), row)
        inbox = os.path.join(self.state, "inbox", "L.jsonl")
        end = time.monotonic() + 30  # a bound, not a wait: loaded hosts are slow (#738)
        while time.monotonic() < end and not os.path.exists(inbox):
            time.sleep(0.1)
        time.sleep(1.0)
        with open(inbox) as f:
            lines = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(" failed ", lines[0]["text"])
        self.assertIn("tok in", lines[0]["text"])

    def test_2_nonzero_exit_is_failed(self):
        r, _ = self.run_side("sh", "-c", "exit 3")
        sid, _ = self.parse_out(r)
        row = self.wait_ended(sid)
        self.assertEqual(row["status"], "failed", row)
        self.assertEqual(row["exit"], 3, row)

    def test_3_env_contract(self):
        r, _ = self.run_side("sh", "-c", "env")
        sid, kv = self.parse_out(r)
        self.wait_ended(sid)
        env = dict(ln.split("=", 1) for ln in self.log_text(sid).splitlines() if "=" in ln)
        self.assertEqual(env.get("FLEET_SIDE"), sid)
        self.assertEqual(env.get("FLEET_PARENT"), "L")
        self.assertEqual(env.get("FLEET_NAME"), "L")
        self.assertEqual(env.get("FLEET_SIDE_RESULT"), kv["result"])

    def test_4_no_tty_and_own_session(self):
        r, _ = self.run_side("sh", "-c", "tty")
        sid, kv = self.parse_out(r)
        self.wait_ended(sid)
        text = self.log_text(sid)
        self.assertIn("not a tty", text)
        self.assertNotIn("/dev/", text.splitlines()[0])

    def test_5_child_in_own_process_group(self):
        r, _ = self.run_side("sh", "-c", "sleep 3")
        sid, kv = self.parse_out(r)
        pid = int(kv["pid"])
        self.assertEqual(os.getpgid(pid), pid)
        self.assertEqual(os.getsid(pid), pid)
        self.assertNotEqual(os.getsid(pid), os.getsid(0))

    def test_6_explicit_parent_and_result(self):
        res = os.path.join(self.tmp, "custom.json")
        env = dict(self.env)
        env.pop("FLEET_NAME")
        r = subprocess.run(["bash", FLEET, "side", "run", "--parent", "L", "--host", "codex", "--model", "m1",
                            "--result", res, "--", "sh", "-c", 'echo "$FLEET_SIDE_RESULT"'],
                           capture_output=True, text=True, env=env, timeout=30, stdin=subprocess.DEVNULL)
        sid, kv = self.parse_out(r)
        self.assertEqual(kv["result"], res)
        row = self.wait_ended(sid)
        self.assertEqual(row["model"], "m1")
        self.assertEqual(row["result"], res)
        self.assertIn(res, self.log_text(sid))

    def test_8_signals(self):
        # killed by a signal before the bound: status killed, exit 128+sig
        r, _ = self.run_side("sleep", "30")
        sid, kv = self.parse_out(r)
        os.killpg(int(kv["pid"]), 15)
        row = self.wait_ended(sid)
        self.assertEqual((row["status"], row["exit"]), ("killed", 143), row)
        # SIGTERM to the supervisor goes to the child's group
        r, _ = self.run_side("sleep", "30")
        sid, kv = self.parse_out(r)
        sup = next(x for x in self._rows() if x["id"] == sid)["supervisorPid"]
        os.kill(sup, 15)
        row = self.wait_ended(sid)
        self.assertEqual((row["status"], row["exit"]), ("killed", 143), row)

    @unittest.skipUnless(HAS_WATCHER, "needs the #14 watcher (lib/fleet_side_watch.py)")
    def test_8b_watcher_leaves_the_row_to_a_live_supervisor(self):
        # issue #347: the killed child sits as a zombie until the supervisor records its exit. Freeze the
        # supervisor so that window stays open: the watcher must not close the row as done with no exit.
        r, _ = self.run_side("sleep", "30")
        sid, kv = self.parse_out(r)
        child = int(kv["pid"])
        sup = next(x for x in self._rows() if x["id"] == sid)["supervisorPid"]
        os.kill(sup, signal.SIGSTOP)
        self.addCleanup(self._cont, sup)
        os.killpg(child, signal.SIGTERM)
        end = time.monotonic() + 30  # a bound, not a wait: loaded hosts are slow (#738)
        while time.monotonic() < end and not self._stat(child).startswith("Z"):
            time.sleep(0.05)
        self.assertTrue(self._stat(child).startswith("Z"), "the child never became a zombie")
        # FLEET_SIDE_POLL is 0.2s: ten watcher polls see the zombie; none may end the row
        row = self.wait_ended(sid, secs=2.0)
        self.assertFalse(row.get("endedAt"), row)
        os.kill(sup, signal.SIGCONT)
        row = self.wait_ended(sid)
        self.assertEqual((row["status"], row["exit"]), ("killed", 143), row)

    @unittest.skipUnless(HAS_WATCHER, "needs the #14 watcher (lib/fleet_side_watch.py)")
    def test_8c_watcher_still_closes_the_row_once_the_supervisor_is_gone(self):
        # control for #347: with no supervisor left to record, the watcher's close-on-death still ends the row
        r, _ = self.run_side("sleep", "30")
        sid, kv = self.parse_out(r)
        sup = next(x for x in self._rows() if x["id"] == sid)["supervisorPid"]
        os.kill(sup, signal.SIGKILL)
        os.killpg(int(kv["pid"]), signal.SIGTERM)
        row = self.wait_ended(sid, secs=10)
        self.assertTrue(row.get("endedAt"), row)
        self.assertEqual(row["status"], "done", row)

    def _paused_run(self):
        """A run whose child ends with exit 7 once `go` exists, paused with SIGSTOP. Returns (sid, pid, go).

        The child is one process that never forks (issue #807). A `sh` loop around `sleep` failed now and then on
        Linux with "the child never stopped": dash starts `sleep` with vfork, and a SIGSTOP to the group that lands
        between vfork and exec stops the vfork child before its exec, so the parent sh waits in the kernel (ps state
        D, wchan kernel_clone) for an exec that never comes and is never itself stopped (T)."""
        go = os.path.join(self.tmp, "go")
        r, _ = self.run_side(sys.executable, "-c", "import os, sys, time\n"
                             "while not os.path.exists(sys.argv[1]):\n    time.sleep(0.05)\nsys.exit(7)", go)
        sid, kv = self.parse_out(r)
        pid = int(kv["pid"])
        self.addCleanup(self._cont, pid)
        os.killpg(pid, signal.SIGSTOP)
        end = time.monotonic() + 30  # a bound, not a wait: loaded hosts are slow (#738)
        while time.monotonic() < end and not self._stat(pid).startswith("T"):
            time.sleep(0.05)
        if not self._stat(pid).startswith("T"):
            ps = subprocess.run(["ps", "-o", "pid,ppid,pgid,stat,wchan,args", "-g", str(pid)], capture_output=True,
                                text=True, timeout=10).stdout
            self.fail("the child never stopped; its process group:\n%s" % ps)
        return sid, pid, go

    def test_8d_paused_child_stays_running_then_its_real_exit_is_recorded(self):
        # issue #382: macOS waitid(WEXITED) also returns for a stopped child; the row was closed as killed, exit 145
        sid, pid, go = self._paused_run()
        row = self.wait_ended(sid, secs=1.5)
        self.assertFalse(row.get("endedAt"), row)
        self.assertEqual(row["status"], "running", row)
        self.assertTrue(self._stat(pid).startswith("T"), "the child is not paused any more")
        with open(go, "w"):
            pass
        os.killpg(pid, signal.SIGCONT)
        row = self.wait_ended(sid)
        self.assertEqual((row["status"], row["exit"]), ("failed", 7), row)

    def test_8e_child_killed_while_paused(self):
        # issue #382: the recorded signal is the one that ended it, not the stop
        t0 = time.monotonic()
        sid, pid, _ = self._paused_run()
        row = self.wait_ended(sid, secs=1.0)
        if not row or row.get("endedAt"):  # the message is built only on failure: it runs ps and reads logs
            self.fail(self._why(sid, row, pid, t0, "the paused run's row ended or is missing"))
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:  # something else ended the paused child, e.g. the watcher's bound (--bound 30s)
            self.fail(self._why(sid, self.wait_ended(sid), pid, t0, "the paused child is gone before its SIGKILL"))
        row = self.wait_ended(sid)
        got = ((row or {}).get("status"), (row or {}).get("exit"))
        if got != ("killed", 137):
            self.fail("%r != ('killed', 137)\n%s" % (got, self._why(sid, row, pid, t0, "after SIGKILL")))

    def _why(self, sid, row, pid, t0, what):
        """issue #807: everything a flake of 8e needs to explain itself (no log was kept of the first ones)."""
        def text(*p):
            try:
                with open(os.path.join(self.state, *p)) as f:
                    return f.read()
            except OSError as e:
                return "(%s)" % e
        # under the store's shared lock, as _rows does: a plain read can catch a rewrite midway (#307)
        stores = "\n".join(fleet_mesh._read_lines(os.path.join(self.state, "sides.jsonl")))
        sup = (row or {}).get("supervisorPid")
        try:
            ps = subprocess.run(["ps", "-o", "pid=,ppid=,stat=,lstart=,command=", "-p",
                                 ",".join(str(p) for p in (pid, sup) if p)], capture_output=True, text=True,
                                timeout=10).stdout
        except (OSError, subprocess.SubprocessError) as e:  # never let the diagnostics hide the real failure
            ps = "(ps: %s)" % e
        return ("%s: %s, %.2fs into the test\nrow: %s\nsides.jsonl:\n%s\nps child %s, supervisor %s:\n%s\n"
                "log/side-watch.log:\n%s\nlog/fleet.log:\n%s" % (what, sid, time.monotonic() - t0, row,
                                                                stores, pid, sup, ps,
                                                                text("log", "side-watch.log"),
                                                                text("log", "fleet.log")))

    @staticmethod
    def _cont(pid):
        try:
            os.kill(pid, signal.SIGCONT)
        except OSError:
            pass

    @staticmethod
    def _stat(pid):
        return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                              timeout=10).stdout.strip()

    def test_7_refusals(self):
        env = dict(self.env)
        env.pop("FLEET_NAME")
        r = subprocess.run(["bash", FLEET, "side", "run", "--host", "stub", "--", "true"], capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL no parent", r.stderr)
        r = subprocess.run(["bash", FLEET, "side", "run", "--parent", "nope", "--host", "stub", "--", "true"],
                           capture_output=True, text=True, env=self.env, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL no lane nope", r.stderr)
        r = subprocess.run(["bash", FLEET, "side", "run", "--host", "stub"], capture_output=True, text=True,
                           env=self.env, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL no command", r.stderr)
        self.assertEqual(self._rows(), [])


class WaitExitTest(unittest.TestCase):
    """wait_exit() (issue #98): exit code, or -signal, on each way of waiting for the child."""

    CASES = (("exit 0", 0), ("exit 3", 3), ("kill -TERM $$; sleep 5", -15))

    def _check(self, expect_reaped):
        import fleet_side_run as sr
        for script, want in self.CASES:
            child = subprocess.Popen(["sh", "-c", script])
            code, reaped = sr.wait_exit(child.pid)
            self.assertEqual((script, code, reaped), (script, want, expect_reaped))
            if not reaped:  # still a zombie: the caller reaps after recording
                os.waitpid(child.pid, 0)
            child.returncode = 0  # already reaped here
        self._check_paused(expect_reaped)

    def _check_paused(self, expect_reaped):
        """Issue #382: a stopped child has not ended, twice over; waiting on it costs no CPU; then the real end."""
        import fleet_side_run as sr
        for last, want in ((signal.SIGTERM, -15), (signal.SIGKILL, -9)):
            child = subprocess.Popen(["sleep", "30"])
            got = []
            t = threading.Thread(target=lambda: got.append(sr.wait_exit(child.pid)), daemon=True)
            t.start()
            try:
                for _ in range(2):
                    try:
                        os.kill(child.pid, signal.SIGCONT)
                        os.kill(child.pid, signal.SIGSTOP)
                    except ProcessLookupError:
                        # seen once on a macOS CI runner and never reproduced: say what ended the child, not just that
                        # it is gone (wait_exit's result shows an outside kill as -9 and an exit as its code)
                        t.join(2)
                        self.fail("the paused child %d is gone before its %s; wait_exit gave %r"
                                  % (child.pid, last.name, got))
                    cpu = time.process_time()
                    t.join(0.5)
                    self.assertEqual(got, [], "wait_exit returned for a paused child")
                    self.assertLess(time.process_time() - cpu, 0.25, "wait_exit spins on a paused child")
                os.kill(child.pid, last)
                if last != signal.SIGKILL:  # SIGKILL ends it while it is still paused
                    os.kill(child.pid, signal.SIGCONT)
                t.join(10)
                self.assertEqual(got, [(want, expect_reaped)])
            finally:
                if not (got and got[0][1]):  # not reaped yet
                    try:
                        os.kill(child.pid, signal.SIGKILL)
                        os.waitpid(child.pid, 0)
                    except (ProcessLookupError, ChildProcessError):
                        pass  # already gone: the failure above says how
                child.returncode = 0  # already reaped here

    def test_waitid_present(self):
        if not hasattr(os, "waitid"):
            self.skipTest("this Python has no os.waitid")
        self._check(False)

    def test_ctypes_path_without_os_waitid(self):
        if sys.platform != "darwin":
            self.skipTest("ctypes waitid path is macOS only")
        import fleet_side_run as sr
        if sr._load_darwin_waitid() is None:
            self.fail("ctypes waitid did not load")
        saved = getattr(os, "waitid", None)
        if saved is not None:
            delattr(os, "waitid")
        try:
            self.assertFalse(hasattr(os, "waitid"))
            self._check(False)
        finally:
            if saved is not None:
                os.waitid = saved

    def test_waitpid_fallback(self):
        import fleet_side_run as sr
        saved = getattr(os, "waitid", None)
        loader = sr._load_darwin_waitid
        if saved is not None:
            delattr(os, "waitid")
        sr._load_darwin_waitid = lambda: None
        try:
            self._check(True)
        finally:
            sr._load_darwin_waitid = loader
            if saved is not None:
                os.waitid = saved


if __name__ == "__main__":
    unittest.main()
