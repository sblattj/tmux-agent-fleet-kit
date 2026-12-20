#!/usr/bin/env python3
"""Issue #1023: test/fleet_as.py never puts the caller's environment, or the command it runs, on a command line.

fleet_as.py starts a detached parent that runs the command. It used to hand that parent the command and the whole
environment as base64 JSON in its argv, so any local `ps` showed every variable of a test run, tokens included. A
made-up canary goes in the environment and in the command; while the command runs, no process's `ps -ww -o args`
may show either one, as it is or in base64 at any offset. The command still gets the canary env and its exact argv.
FLEET_AS_TEST_HELPER: run against an older fleet_as.py for a red run.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
AS = os.environ.get("FLEET_AS_TEST_HELPER") or str(HERE / "fleet_as.py")
sys.path.insert(0, str(HERE))
from lane_env import LANE_ENV  # noqa: E402

LIMIT = 30
# The command: write what it saw (pid, parent pid, does the canary env match, its argv), then wait for the release file.
CHILD = r"""
import hashlib, json, os, sys, time
out, release, want = sys.argv[1], sys.argv[2], sys.argv[3]
with open(out + ".tmp", "w") as f:
    got = hashlib.sha256(os.environ.get("FAKE_SECRET", "").encode()).hexdigest()
    json.dump({"pid": os.getpid(), "ppid": os.getppid(), "env_ok": got == want, "argv": sys.argv[1:]}, f)
os.replace(out + ".tmp", out)
end = time.time() + 60
while not os.path.exists(release) and time.time() < end:
    time.sleep(0.05)
"""


def forms(text):
    """The text as it is and in base64 at each of the three byte offsets it can start at."""
    raw = text.encode()
    return [text] + [base64.b64encode(b" " * n + raw).decode()[4 if n else 0:-4] for n in range(3)]


def ps_args():
    """{pid: args} of every process this user can see, full width."""
    p = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,args="], capture_output=True, text=True, timeout=LIMIT)
    rows = {}
    for line in p.stdout.splitlines():
        pid, _, args = line.strip().partition(" ")
        if pid.isdigit():
            rows[int(pid)] = args
    return rows


class FleetAsArgv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fleet-as-argv-")
        self.t = Path(self.tmp.name)
        (self.t / "state").mkdir()
        self.canary = "canary-env-" + secrets.token_hex(12)
        self.arg_canary = "canary-arg-" + secrets.token_hex(12)
        self.env = {k: v for k, v in os.environ.items() if k not in LANE_ENV}
        self.env.update(FLEET_STATE=str(self.t / "state"), FAKE_SECRET=self.canary)

    def tearDown(self):
        self.tmp.cleanup()

    def run_and_scan(self, mode):
        out, release = self.t / ("seen-" + mode.replace(":", "-")), self.t / ("release-" + mode.replace(":", "-"))
        argv = [sys.executable, "-c", CHILD, str(out), str(release), hashlib.sha256(self.canary.encode()).hexdigest(),
                self.arg_canary, "a b", "", "x'\"y"]
        proc = subprocess.Popen([sys.executable, AS, mode, "--"] + argv, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        try:
            end = time.time() + LIMIT
            while not out.exists() and time.time() < end and proc.poll() is None:
                time.sleep(0.05)
            self.assertTrue(out.exists(), "the command never started under fleet_as.py")
            seen = json.loads(out.read_text())
            rows = ps_args()
            self.assertIn(seen["pid"], rows, "ps does not list the running command")
            self.assertIn(seen["ppid"], rows, "ps does not list the command's parent")
            env_hits = sorted(pid for pid, args in rows.items() if any(f in args for f in forms(self.canary)))
            # the caller's own command line and the command's hold the argv by choice; nothing else may
            arg_hits = sorted(pid for pid, args in rows.items() if pid not in (seen["pid"], proc.pid)
                              and any(f in args for f in forms(self.arg_canary)))
            # pids only, never the canary or the args text
            self.assertEqual(env_hits, [], "the environment canary, plain or base64, on a command line (pids)")
            self.assertEqual(arg_hits, [], "the command's argv carried on another process's command line (pids)")
            self.assertTrue(seen["env_ok"], "the command did not get the caller's environment")
            self.assertEqual(seen["argv"], argv[3:], "the command's argv did not arrive intact")
        finally:
            release.touch()
            try:
                output = proc.communicate(timeout=LIMIT)[0]
            except subprocess.TimeoutExpired:
                proc.kill()
                output = proc.communicate()[0]
        self.assertEqual(proc.returncode, 0, output.decode(errors="replace")[-2000:])

    def test_human(self):
        self.run_and_scan("human")

    def test_lane(self):
        self.run_and_scan("lane:worker:fleetas-argv-%d" % os.getpid())

    def test_exit_code_and_output_pass_through(self):
        p = subprocess.run([sys.executable, AS, "env:worker", "--", sys.executable, "-c",
                            "import os, sys; print('role=' + os.environ.get('FLEET_ROLE', '-')); sys.exit(7)"],
                           env=self.env, capture_output=True, text=True, timeout=LIMIT)
        self.assertEqual(p.returncode, 7, p.stdout + p.stderr)
        self.assertEqual(p.stdout, "role=-\n")


if __name__ == "__main__":
    unittest.main()
