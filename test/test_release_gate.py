"""fleet release-gate (issue #646): the local release gate runs its legs in parallel for one exact commit.

Every case builds its own scratch git repo, FLEET_STATE and stub legs under one mktemp dir; no case runs the real
suite, OrbStack or the live fleet. Cases: both legs pass (lines, record keys, status exit 0, legs ran in parallel in a
clean detached worktree of that SHA, worktree removed after); a failing leg; a crash (killed by a signal, and exit 0
with no GATE-LEG line); a leg reporting another SHA; a PASS line with a non-zero exit; the linux leg script missing;
a leg over --timeout (its child is killed too, and run_all gets time to stop its own test files); SIGTERM to the gate stops
every leg and removes the worktree and lock; a dirty tree, an unknown --commit and a bad --legs are refused with
no record; --legs mac alone is never an overall PASS, and a later --legs linux run for the same SHA completes it;
status with no record exits 3; a gate holds one test slot for both legs, the caller's when wrapped in
`fleet test-slot run`, and with every slot held its linux leg waits for one (#861); the real mac leg runs test/run_all.py -j min(cpu,16) for that commit; bin/fleet
dispatches `release-gate`; the README playbook makes the gate the blocking check before the tag push.
Run: python3 -m unittest test/test_release_gate.py
"""
import json
import os
import re
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GATE = os.path.join(ROOT, "bin", "fleet-release-gate")
SLOT = os.path.join(ROOT, "bin", "fleet-test-slot")
FLEET = os.path.join(ROOT, "bin", "fleet")

STUB = """#!/usr/bin/env bash
# stub leg: $1 sha, $2 logdir; mode from STUB_MODE_<leg>
leg=%(leg)s
sha=$1
mode_var=STUB_MODE_$leg
mode=${!mode_var:-pass}
{ printf 'pwd=%%s\\n' "$(pwd -P)"; printf 'head=%%s\\n' "$(git rev-parse HEAD)"; printf 'repo=%%s\\n' "$TAFK_GATE_REPO"; } > "$STUB_OUT/$leg.info"
: > "$STUB_OUT/$leg.started"
if [ -n "${STUB_SLOT:-}" ]; then  # issue #861: what the slots look like while this leg runs
  printf '%%s' "${FLEET_TEST_SLOT:-}" > "$STUB_OUT/$leg.slot"
  python3 "$STUB_SLOT" status --json > "$STUB_OUT/$leg.slots"
fi
if [ -n "${STUB_RENDEZVOUS:-}" ]; then  # wait, bounded, until the other leg has started too
  other=mac; [ "$leg" = mac ] && other=linux
  i=0; while [ ! -e "$STUB_OUT/$other.started" ] && [ $i -lt 400 ]; do sleep 0.05; i=$((i+1)); done
  [ -e "$STUB_OUT/$other.started" ] && echo met=1 >> "$STUB_OUT/$leg.info"
fi
echo "running $leg"
case $mode in
  pass) echo "GATE-LEG $leg PASS $sha 1s" ;;
  fail) echo "GATE-LEG $leg FAIL $sha 1s"; exit 1 ;;
  crash) kill -9 $$ ;;
  noline) exit 0 ;;
  othersha) echo "GATE-LEG $leg PASS 0000000000000000000000000000000000000000 1s" ;;
  busy) echo "leg: STILL BUSY: machine m1 may still run run-x"; echo "GATE-LEG $leg FAIL $sha 1s"; exit 1 ;;
  passrc) echo "GATE-LEG $leg PASS $sha 1s"; exit 3 ;;
  flaky) echo "leg: FLAKY test_b.sh"; echo "FLAKY test_a.py"; echo "run_all: FLAKY test_c.sh (noise)"; echo "GATE-LEG $leg PASS $sha 1s" ;;
  hang) sleep 300 & echo $! > "$STUB_OUT/$leg.child"; wait ;;
  machine) exec python3 "$STUB_MACHINE" "$sha" ;;
esac
"""

# issue #675: a linux leg that holds its OrbStack machine's run lock the way release_gate_linux_leg.sh does (a
# non-blocking flock; held: "another run is live", FAIL), on a lock file per machine name shared by every gate on the
# box. The holder keeps it until the other gate's leg has tried its own lock or is queued for a machine (bounded), so
# two gates always overlap: on one machine the second FAILs, unless the gate queued it first.
MACHINE_LEG = r"""import fcntl, os, sys, time
sha = sys.argv[1]
pooled = os.environ.get("FLEET_TEST_LOCK_ANY", "")
m = os.environ.get("TAFK_GATE_MACHINE") or (pooled[len("orbstack:"):] if pooled.startswith("orbstack:") else "")
m = m or "tafk-gate-ubuntu2604"
out = os.environ["STUB_OUT"]
open(os.path.join(out, "machine"), "w").write(m)
fd = os.open(os.path.join(os.environ["STUB_SHARED"], m + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    got = True
except OSError:
    got = False
open(os.path.join(out, "linux.tried"), "w").close()
if not got:
    print(f"leg: FAIL: another run is live in {m}")
    print(f"GATE-LEG linux FAIL {sha} 1s")
    sys.exit(1)
def peer():
    if os.path.exists(os.path.join(os.environ["STUB_PEER_OUT"], "linux.tried")):
        return True
    try:
        with open(os.environ["STUB_PEER_LOG"]) as f:
            return "waiting for one of" in f.read()
    except OSError:
        return False
end = time.time() + 60
while not peer() and time.time() < end:
    time.sleep(0.05)
print(f"GATE-LEG linux PASS {sha} 1s")
"""

SLOW_STOP_RUN_ALL = """import os, signal, subprocess, sys, time
out = os.environ["STUB_OUT"]
gc = subprocess.Popen(["sleep", "300"], start_new_session=True)
open(os.path.join(out, "grandchild"), "w").write(str(gc.pid))
def stop(*_):
    time.sleep(1)
    gc.kill()
    gc.wait()
    open(os.path.join(out, "cleaned"), "w").write("1")
    sys.exit(143)
signal.signal(signal.SIGTERM, stop)
while True:
    time.sleep(0.1)
"""

FAKE_RUN_ALL = """import json, os, sys
out = os.environ["FAKE_RUN_ALL_OUT"]
with open(out, "w") as f:
    json.dump({"argv": sys.argv[1:], "cwd": os.getcwd()}, f)
if os.environ.get("FAKE_RUN_ALL_FLAKY"):
    o = sys.argv[sys.argv.index("-o") + 1]
    os.makedirs(o, exist_ok=True)
    with open(os.path.join(o, "flaky.txt"), "w") as f:
        f.write(os.environ["FAKE_RUN_ALL_FLAKY"].replace(" ", "\\n") + "\\n")
sys.exit(int(os.environ.get("FAKE_RUN_ALL_RC", "0")))
"""


def slurp(path):
    with open(path) as f:
        return f.read()


def slurp_msg(path):
    """a log for a failure message: a missing one says so, and never hides the assert's own text (refs #807)"""
    try:
        return slurp(path)
    except OSError as e:
        return f"\n[{path}: {e.strerror}]"


class GateBudget(unittest.TestCase):
    def test_shared_host_slots(self):
        slot = runpy.run_path(GATE)["slot_lib"]()
        with mock.patch.dict(os.environ, FLEET_TEST_SLOTS=""), mock.patch.object(slot, "cores", return_value=18), \
                mock.patch.object(slot, "avail_mem_gb", return_value=64), mock.patch.object(sys, "platform", "darwin"):
            n = slot.slot_count()
            self.assertEqual((n, slot.jobs_for(n)), (1, 16))
            self.assertEqual(slot.slot_count(3), 3)
            with mock.patch.object(sys, "platform", "linux"):
                self.assertEqual(slot.slot_count(), 4)

    def test_worker_split(self):
        gate = runpy.run_path(GATE)
        both = ["mac", "linux"]
        with mock.patch.dict(os.environ, FLEET_TEST_SLOT_JOBS="16", TAFK_GATE_JOBS="", TAFK_GATE_CONCURRENCY=""):
            for share, mac, jobs, parts in [(16, 8, 4, 2), (8, 4, 4, 1), (5, 3, 2, 1), (1, 1, 1, 1)]:
                os.environ["FLEET_TEST_SLOT_JOBS"] = str(share)
                env = gate["leg_env"]("linux", both)
                self.assertEqual((env["TAFK_GATE_JOBS"], env["TAFK_GATE_CONCURRENCY"]), (str(jobs), str(parts)))
                self.assertEqual(gate["leg_env"]("mac", both)["FLEET_TEST_SLOT_JOBS"], str(mac))
                # alone, or beside a leg that only watches GitHub: the whole share, never over 8, and no other leg (#611)
                for legs in (["mac"], ["mac", "github"]):
                    env = gate["leg_env"]("mac", legs)
                    self.assertEqual(env["FLEET_TEST_SLOT_JOBS"], str(min(8, share)), legs)
                    self.assertNotIn("FLEET_TEST_SLOT_OTHER_LEG", env, legs)
                # the mac leg is told what the linux leg runs, so it doesn't take that load for someone else's (#611)
                self.assertEqual(gate["leg_env"]("mac", both)["FLEET_TEST_SLOT_OTHER_LEG"], str(jobs * parts))
            os.environ.update(TAFK_GATE_JOBS="3", TAFK_GATE_CONCURRENCY="5")
            env = gate["leg_env"]("linux", both)
            self.assertEqual((env["TAFK_GATE_JOBS"], env["TAFK_GATE_CONCURRENCY"]), ("3", "5"))
            self.assertEqual(gate["leg_env"]("mac", both)["FLEET_TEST_SLOT_OTHER_LEG"], "15")


class ReleaseGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_release_gate.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "repo")
        self.state = os.path.join(self.tmp, "state")
        self.out = os.path.join(self.tmp, "out")
        os.makedirs(os.path.join(self.repo, "test"))
        os.makedirs(self.out)
        with open(os.path.join(self.repo, "test", "run_all.py"), "w") as f:
            f.write(FAKE_RUN_ALL)
        with open(os.path.join(self.repo, "README"), "w") as f:
            f.write("scratch\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "README", "test/run_all.py")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "one")
        self.sha = self.git("rev-parse", "HEAD")
        self.stubs = {}
        for leg in ("mac", "linux"):
            p = os.path.join(self.tmp, f"stub_{leg}.sh")
            with open(p, "w") as f:
                f.write(STUB % {"leg": leg})
            os.chmod(p, 0o755)
            self.stubs[leg] = p

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX", "STUB_", "TAFK_GATE_"))}  # no caller gate knobs (#828)
        env.update(FLEET_STATE=self.state, STUB_OUT=self.out, FLEET_TEST_BOX_CHECK="off",
                   FLEET_TMUX_SOCKET="release-gate-%d" % os.getpid(),  # never the live server's name (#1140)
                   FLEET_RELEASE_GATE_MAC_LEG=self.stubs["mac"], FLEET_RELEASE_GATE_LINUX_LEG=self.stubs["linux"])
        env.update(extra)
        return env

    def gate(self, *args, timeout=120, **extra):
        return subprocess.run([sys.executable, GATE, *args], cwd=self.repo, env=self.env(**extra),
                              capture_output=True, text=True, timeout=timeout)

    def record(self):
        with open(os.path.join(self.state, "release-gate", f"{self.sha}.json")) as f:
            return json.load(f)

    def info(self, leg):
        with open(os.path.join(self.out, f"{leg}.info")) as f:
            return dict(l.split("=", 1) for l in f.read().split())

    def leg_line(self, out, leg):
        m = re.search(rf"^GATE-LEG {leg} (PASS|FAIL) (\S+) (\d+)s (\S+)$", out, re.M)
        self.assertIsNotNone(m, f"no GATE-LEG {leg} line in:\n{out}")
        return m

    def test_both_pass(self):
        p = self.gate("run", STUB_RENDEZVOUS="1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        for leg in ("mac", "linux"):
            m = self.leg_line(p.stdout, leg)
            self.assertEqual((m.group(1), m.group(2)), ("PASS", self.sha))
            self.assertTrue(os.path.isfile(m.group(4)))
        self.assertRegex(p.stdout, rf"(?m)^GATE PASS {self.sha} ")
        rec = self.record()
        self.assertEqual(rec["sha"], self.sha)
        self.assertEqual(rec["overall"], "PASS")
        for leg in ("mac", "linux"):
            for k in ("verdict", "secs", "log", "started", "ended"):
                self.assertIn(k, rec["legs"][leg])
        # parallel: each leg saw the other one running before it ended
        mi, li = self.info("mac"), self.info("linux")
        self.assertEqual((mi.get("met"), li.get("met")), ("1", "1"))
        # a clean detached worktree of that SHA, not the repo itself, and gone afterwards
        self.assertEqual(mi["head"], self.sha)
        self.assertEqual(os.path.realpath(mi["repo"]), os.path.realpath(self.repo))  # where the linux leg reads objects
        self.assertNotEqual(os.path.realpath(mi["pwd"]), os.path.realpath(self.repo))
        self.assertFalse(os.path.exists(mi["pwd"]))
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        s = self.gate("status", self.sha)
        self.assertEqual(s.returncode, 0, s.stdout)
        self.assertRegex(s.stdout, rf"(?m)^GATE PASS {self.sha} ")
        self.assertEqual(self.gate("status", "HEAD").returncode, 0)

    def assert_leg_fails(self, mode, reason, leg="linux"):
        p = self.gate("run", **{f"STUB_MODE_{leg}": mode})
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self.leg_line(p.stdout, leg).group(1), "FAIL")
        other = "mac" if leg == "linux" else "linux"
        self.assertEqual(self.leg_line(p.stdout, other).group(1), "PASS")
        rec = self.record()
        self.assertEqual(rec["overall"], "FAIL")
        self.assertIn(reason, rec["legs"][leg]["reason"])
        self.assertEqual(self.gate("status", self.sha).returncode, 1)

    def test_fail(self):
        self.assert_leg_fails("fail", "exit 1")

    def test_crash_signal(self):
        self.assert_leg_fails("crash", "signal 9", leg="mac")

    def test_crash_no_line(self):
        self.assert_leg_fails("noline", "no GATE-LEG last line")

    def test_mismatched_sha(self):
        self.assert_leg_fails("othersha", "sha mismatch")

    def test_pass_line_nonzero_exit(self):
        self.assert_leg_fails("passrc", "exit 3")

    def test_a_machine_left_busy_is_named(self):
        """issue #874: a linux leg whose cleanup did not finish: the gate and its record name the machine"""
        p = self.gate("run", "--legs", "linux", STUB_MODE_linux="busy")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("release-gate: exit 1; STILL BUSY: machine m1 may still run run-x\n", p.stdout)
        self.assertEqual(self.record()["legs"]["linux"]["reason"], "exit 1; STILL BUSY: machine m1 may still run run-x")
        self.assertIn("STILL BUSY: machine m1", self.gate("status", self.sha).stdout)

    def test_missing_linux_script(self):
        p = self.gate("run", FLEET_RELEASE_GATE_LINUX_LEG=os.path.join(self.tmp, "nope.sh"))
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self.leg_line(p.stdout, "linux").group(1), "FAIL")
        self.assertEqual(self.record()["overall"], "FAIL")

    def test_timeout_kills_the_leg_group(self):
        p = self.gate("run", "--timeout", "2", STUB_MODE_linux="hang")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("timed out", self.record()["legs"]["linux"]["reason"])
        with open(os.path.join(self.out, "linux.child")) as f:
            child = int(f.read())
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail(f"leg child {child} outlived the timeout")

    def wait_for(self, cond, secs=20):
        deadline = time.time() + secs
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.05)
        return False

    def gone(self, pid):
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            return True

    def test_timeout_lets_run_all_finish_its_cleanup(self):
        # The real mac leg under a timeout: the leg wrapper dies on TERM at once, but run_all (same group) needs a
        # moment to stop a test file it started in its own session. The gate must wait for the group, not the leader.
        with open(os.path.join(self.repo, "test", "run_all.py"), "w") as f:
            f.write(SLOW_STOP_RUN_ALL)
        self.git("add", "test/run_all.py")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "slow stop")
        self.sha = self.git("rev-parse", "HEAD")
        p = self.gate("run", "--legs", "mac", "--timeout", "2", FLEET_RELEASE_GATE_MAC_LEG="")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("timed out", self.record()["legs"]["mac"]["reason"])
        with open(os.path.join(self.out, "grandchild")) as f:
            gc = int(f.read())
        self.assertTrue(os.path.exists(os.path.join(self.out, "cleaned")), "run_all was killed before its cleanup")
        self.assertTrue(self.wait_for(lambda: self.gone(gc)), f"test file {gc} outlived the gate")

    def test_sigterm_stops_every_leg_and_cleans_up(self):
        g = subprocess.Popen([sys.executable, GATE, "run"], cwd=self.repo, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True,
                             env=self.env(STUB_MODE_mac="hang", STUB_MODE_linux="hang"))
        self.addCleanup(lambda: g.poll() is None and g.kill())
        kids = [os.path.join(self.out, f"{l}.child") for l in ("mac", "linux")]
        self.assertTrue(self.wait_for(lambda: all(os.path.exists(k) and slurp(k).strip() for k in kids)))
        pwd = self.info("mac")["pwd"]
        g.send_signal(signal.SIGTERM)
        out, _ = g.communicate(timeout=60)
        self.assertEqual(g.returncode, 1, out)
        rec = self.record()
        self.assertEqual(rec["overall"], "FAIL")
        for leg in ("mac", "linux"):
            self.assertEqual(rec["legs"][leg]["reason"], "stopped by a signal")
        for k in kids:
            pid = int(slurp(k))
            self.assertTrue(self.wait_for(lambda: self.gone(pid)), f"leg child {pid} outlived the gate")
        self.assertFalse(os.path.exists(pwd))
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        self.assertFalse(os.path.exists(os.path.join(self.state, "release-gate", f"{self.sha}.lock")))

    def test_refusals_write_no_record(self):
        with open(os.path.join(self.repo, "README"), "a") as f:
            f.write("dirty\n")
        p = self.gate("run")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("uncommitted", p.stderr)
        self.git("checkout", "--", "README")
        p = self.gate("run", "--commit", "f" * 40)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("not a commit", p.stderr)
        p = self.gate("run", "--legs", "windows")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state, "release-gate", f"{self.sha}.json")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "mac.info")))
        s = self.gate("status", self.sha)
        self.assertEqual(s.returncode, 3, s.stdout)

    def test_one_leg_is_not_a_release_pass(self):
        p = self.gate("run", "--legs", "mac")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("GATE-LEG linux", p.stdout)
        self.assertRegex(p.stdout, rf"(?m)^GATE FAIL {self.sha} .*no result for linux")
        self.assertEqual(self.record()["overall"], "FAIL")
        self.assertEqual(self.gate("status", self.sha).returncode, 1)
        p = self.gate("run", "--legs", "linux", "--commit", self.sha)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertRegex(p.stdout, rf"(?m)^GATE PASS {self.sha} ")
        self.assertEqual(sorted(self.record()["legs"]), ["linux", "mac"])
        self.assertEqual(self.gate("status", self.sha).returncode, 0)

    def test_real_mac_leg_runs_run_all_for_that_commit(self):
        fake = os.path.join(self.tmp, "run_all.json")
        env = dict(FAKE_RUN_ALL_OUT=fake, FLEET_RELEASE_GATE_MAC_LEG="", FLEET_TEST_SLOTS="1")
        p = self.gate("run", "--legs", "mac", **env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.leg_line(p.stdout, "mac").group(1), "PASS")
        with open(fake) as f:
            got = json.load(f)
        jobs = str(min(os.cpu_count() or 1, 8))
        self.assertEqual(got["argv"][:2], ["-j", jobs])  # one slot holds every core, and the runner takes at most 8 (#611)
        self.assertNotEqual(os.path.realpath(got["cwd"]), os.path.realpath(self.repo))
        p = self.gate("run", "--legs", "mac", FAKE_RUN_ALL_RC="1", **env)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertEqual(self.leg_line(p.stdout, "mac").group(1), "FAIL")

    def test_real_mac_leg_retries_failed_files_and_names_the_flaky_ones(self):
        """issue #941: the mac leg runs run_all --retry-failed and prints a FLAKY line per file in its flaky.txt."""
        fake = os.path.join(self.tmp, "run_all.json")
        p = self.gate("run", "--legs", "mac", FAKE_RUN_ALL_OUT=fake, FLEET_RELEASE_GATE_MAC_LEG="", FLEET_TEST_SLOTS="1",
                      FAKE_RUN_ALL_FLAKY="test_x.sh test_y.py")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(fake) as f:
            self.assertIn("--retry-failed", json.load(f)["argv"])
        self.assertEqual(self.record()["legs"]["mac"]["flaky"], ["test_x.sh", "test_y.py"])
        self.assertRegex(p.stdout, rf"(?m)^GATE-FLAKY mac {self.sha} test_x\.sh test_y\.py$")

    def test_flaky_files_reach_the_record_the_verdict_status_and_the_history(self):
        """issue #941: a leg's FLAKY lines (with or without the linux leg's "leg: " prefix) go into its record, a
        GATE-FLAKY line, the GATE verdict line, status, and one history row per file; run_all's own lines do not."""
        p = self.gate("run", STUB_MODE_linux="flaky")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rec = self.record()
        self.assertEqual(rec["legs"]["linux"]["flaky"], ["test_a.py", "test_b.sh"])
        self.assertEqual(rec["legs"]["mac"]["flaky"], [])
        self.assertEqual(rec["overall"], "PASS")
        self.assertRegex(p.stdout, rf"(?m)^GATE-FLAKY linux {self.sha} test_a\.py test_b\.sh$")
        self.assertNotRegex(p.stdout, r"(?m)^GATE-FLAKY mac ")
        self.assertRegex(p.stdout, rf"(?m)^GATE PASS {self.sha} \S+ \(FLAKY: linux test_a\.py test_b\.sh\)$")
        self.leg_line(p.stdout, "linux")
        st = self.gate("status", self.sha)
        self.assertEqual(st.returncode, 0, st.stdout)
        self.assertRegex(st.stdout, rf"(?m)^GATE-FLAKY linux {self.sha} test_a\.py test_b\.sh$")
        with open(os.path.join(self.state, "release-gate", "flaky.jsonl")) as f:
            rows = [json.loads(l) for l in f]
        self.assertEqual(sorted((r["leg"], r["file"], r["sha"]) for r in rows),
                         [("linux", "test_a.py", self.sha), ("linux", "test_b.sh", self.sha)])

    def test_a_gate_with_no_flaky_file_says_nothing_about_flaky(self):
        p = self.gate("run")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("FLAKY", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.state, "release-gate", "flaky.jsonl")))

    def test_mac_leg_runs_in_a_test_slot_with_its_jobs_share(self):
        """issue #675: the real mac leg runs under fleet test-slot run, so its run_all gets the slot's -j share
        (cores / N, at most 8) and the slot is free again when the leg ends."""
        fake = os.path.join(self.tmp, "run_all.json")
        p = self.gate("run", "--legs", "mac", FAKE_RUN_ALL_OUT=fake, FLEET_RELEASE_GATE_MAC_LEG="", FLEET_TEST_SLOTS="2")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        with open(fake) as f:
            got = json.load(f)
        self.assertEqual(got["argv"][:2], ["-j", str(max(1, min((os.cpu_count() or 1) // 2, 8)))])
        self.assertRegex(p.stdout, rf"test-slot: SLOT 1/2 holder=release-gate:{self.sha[:12]} jobs=\d+")
        self.assertEqual(os.listdir(os.path.join(self.state, "test-slots")), [".mutex"], "slot freed after the leg")

    def slots_seen(self, leg):
        with open(os.path.join(self.out, f"{leg}.slots")) as f:
            return json.load(f)["held"]

    def test_a_gate_holds_one_slot_for_both_legs(self):
        """issue #861: one gate takes one test slot for its whole run: both legs (the linux leg too, whose VM load is
        the box's load) run inside it, and it is free again after."""
        p = self.gate("run", STUB_RENDEZVOUS="1", STUB_SLOT=SLOT, FLEET_TEST_SLOTS="3")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        for leg in ("mac", "linux"):
            self.assertEqual(slurp(os.path.join(self.out, f"{leg}.slot")), "1", f"{leg} leg runs in the gate's slot")
            held = self.slots_seen(leg)
            self.assertEqual(sorted(held), ["1"], f"{leg} leg: one slot held, not {held}")
            self.assertEqual(held["1"]["holder"], f"release-gate:{self.sha[:12]}")
        self.assertEqual(self.info("mac").get("met"), "1", "the legs still run in parallel")
        self.assertEqual(os.listdir(os.path.join(self.state, "test-slots")), [".mutex"], "slot freed after the gate")

    def test_a_gate_wrapped_in_a_slot_holds_only_that_one(self):
        """issue #861: `fleet test-slot run -- fleet release-gate run` holds exactly one slot: the gate and its legs
        reuse the slot the wrapper took."""
        p = subprocess.run([sys.executable, SLOT, "run", "--holder", "lane-x", "--", sys.executable, GATE, "run"],
                           cwd=self.repo, env=self.env(STUB_RENDEZVOUS="1", STUB_SLOT=SLOT, FLEET_TEST_SLOTS="3"),
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        for leg in ("mac", "linux"):
            held = self.slots_seen(leg)
            self.assertEqual(sorted(held), ["1"], f"{leg} leg: one slot held, not {held}")
            self.assertEqual(held["1"]["holder"], "lane-x")
        self.assertEqual(os.listdir(os.path.join(self.state, "test-slots")), [".mutex"])

    def test_a_gate_in_a_slot_its_lane_took_holds_only_that_one(self):
        """issue #861: a lane that ran `fleet test-slot take` and exports FLEET_TEST_SLOT runs its gate in that slot."""
        t = subprocess.run([sys.executable, SLOT, "take", "--holder", "lane-y"], env=self.env(FLEET_TEST_SLOTS="3"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(t.returncode, 0, t.stdout + t.stderr)
        p = self.gate("run", STUB_RENDEZVOUS="1", STUB_SLOT=SLOT, FLEET_TEST_SLOTS="3", FLEET_NAME="lane-y",
                      FLEET_TEST_SLOT="1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        for leg in ("mac", "linux"):
            held = self.slots_seen(leg)
            self.assertEqual(sorted(held), ["1"], f"{leg} leg: one slot held, not {held}")
            self.assertEqual(held["1"]["holder"], "lane-y")
        self.assertEqual(sorted(os.listdir(os.path.join(self.state, "test-slots"))), [".mutex", "slot-1.json"],
                         "the lane's slot stays held for the lane to free")

    def test_with_every_slot_held_the_linux_leg_waits_for_one(self):
        """issue #861: with every slot held, a gate's linux leg does not start its suite until a slot frees."""
        t = subprocess.run([sys.executable, SLOT, "take", "--holder", "busy-lane"], env=self.env(FLEET_TEST_SLOTS="1"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(t.returncode, 0, t.stdout + t.stderr)
        logf = open(os.path.join(self.tmp, "gate.out"), "w")
        g = subprocess.Popen([sys.executable, GATE, "run", "--legs", "linux"], cwd=self.repo,
                             env=self.env(FLEET_TEST_SLOTS="1"), stdout=logf, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: g.poll() is None and g.kill())
        end = time.monotonic() + 30
        while "waiting for one of 1 test slots" not in slurp(logf.name) and g.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIn("waiting for one of 1 test slots", slurp(logf.name))
        self.assertIsNone(g.poll(), slurp(logf.name))
        self.assertFalse(os.path.exists(os.path.join(self.out, "linux.started")),
                         "the linux leg must not start while every slot is held")
        latef = os.path.join(self.tmp, "late.err")
        with open(latef, "w") as ef:  # issue #885: it asks after the gate
            late = subprocess.Popen([sys.executable, SLOT, "take", "--holder", "late-lane", "--wait", "120"],
                                    env=self.env(FLEET_TEST_SLOTS="1"), stdout=subprocess.DEVNULL, stderr=ef)
        self.addCleanup(lambda: (late.poll() is None and late.kill(), late.wait()))
        end = time.monotonic() + 30
        while "waiting for one of 1 test slots" not in slurp(latef) and late.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        self.assertIn("waiting for one of 1 test slots", slurp(latef))
        st = subprocess.run([sys.executable, SLOT, "status", "--json"], env=self.env(FLEET_TEST_SLOTS="1"),
                            capture_output=True, text=True, timeout=60)
        self.assertEqual([w["holder"] for w in json.loads(st.stdout)["waiting"]],
                         [f"release-gate:{self.sha[:12]}", "late-lane"], "the gate queues with everyone else")
        d = subprocess.run([sys.executable, SLOT, "done", "--holder", "busy-lane"], env=self.env(),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(d.returncode, 0, d.stdout)
        self.assertEqual(g.wait(60), 0, slurp(logf.name))
        logf.close()
        self.assertTrue(os.path.exists(os.path.join(self.out, "linux.started")))

    def two_gates(self, **extra):
        """Two gate runs at once, of two commits, on one FLEET_STATE (one box), each with its own leg logs; their
        linux legs are MACHINE_LEG. -> (proc, out dir, logdir) per gate."""
        machine = os.path.join(self.tmp, "machine_leg.py")
        with open(machine, "w") as f:
            f.write(MACHINE_LEG)
        shared = os.path.join(self.tmp, "machines")
        os.makedirs(shared)
        with open(os.path.join(self.repo, "README"), "a") as f:
            f.write("two\n")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qam", "two")
        shas = [self.sha, self.git("rev-parse", "HEAD")]
        gates = []
        for i, sha in enumerate(shas):
            out, logdir = os.path.join(self.tmp, f"out{i}"), os.path.join(self.tmp, f"logs{i}")
            os.makedirs(out)
            gates.append((sha, out, logdir))
        procs = []
        for i, (sha, out, logdir) in enumerate(gates):
            _, peer_out, peer_logdir = gates[1 - i]
            env = self.env(FLEET_TEST_SLOTS="2", STUB_OUT=out, STUB_MODE_linux="machine", STUB_MACHINE=machine, STUB_SHARED=shared,
                           STUB_PEER_OUT=peer_out, STUB_PEER_LOG=os.path.join(peer_logdir, "linux.log"), **extra)
            procs.append(subprocess.Popen([sys.executable, GATE, "run", "--legs", "linux", "--commit", sha,
                                           "--logdir", logdir], cwd=self.repo, env=env, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, text=True))
        res = []
        for p, (sha, out, logdir) in zip(procs, gates):
            res.append((p.communicate(timeout=120)[0], p.returncode, out, logdir, sha))
        return res

    def test_two_gates_at_once_run_their_linux_legs_on_two_machines(self):
        """issue #675, the two-at-once check: two gates on one box with one machine each would collide on its run
        lock (the second leg FAILs); the gate's machine pool gives each its own."""
        res = self.two_gates()
        for text, rc, out, logdir, sha in res:
            self.assertEqual(rc, 0, text + slurp_msg(os.path.join(logdir, "linux.log")))
            self.assertRegex(text, rf"(?m)^GATE-LEG linux PASS {sha} ")
        machines = sorted(slurp(os.path.join(out, "machine")) for _, _, out, _, _ in res)
        self.assertEqual(machines, ["tafk-gate-ubuntu2604", "tafk-gate-ubuntu2604-2"])
        self.assertEqual(os.listdir(os.path.join(self.state, "test-slots")), [".mutex"], "machine locks freed")

    def half_made_worktree(self, heals):
        """Another process's `git worktree add`, stopped between making its commondir file and filling it. HEALS: it
        goes on once git has failed on it twice. -> (gate run, how often git failed on it)"""
        self.git("worktree", "add", "-q", "--detach", os.path.join(self.tmp, "other"), "HEAD")
        half = os.path.join(self.repo, ".git", "worktrees", "other", "commondir")
        open(half, "w").close()
        bin_dir, count = os.path.join(self.tmp, "gitbin"), os.path.join(self.tmp, "failed")
        os.makedirs(bin_dir)
        with open(os.path.join(bin_dir, "git"), "w") as f:
            f.write(f"""#!/bin/bash
"{shutil.which('git')}" "$@" 2>"{self.tmp}/err.$$"; rc=$?
cat "{self.tmp}/err.$$" >&2
if grep -q 'worktrees/other/commondir' "{self.tmp}/err.$$"; then
  echo x >> "{count}"
  if [ {int(heals)} = 1 ] && [ "$(wc -l < "{count}")" -ge 2 ]; then echo ../.. > "{half}"; fi
fi
exit $rc
""")
        os.chmod(os.path.join(bin_dir, "git"), 0o755)
        p = self.gate("run", "--legs", "linux", PATH=bin_dir + os.pathsep + os.environ["PATH"])
        return p, len(slurp(count).split())

    def test_a_worktree_another_process_is_still_making_does_not_end_the_gate(self):
        p, failed = self.half_made_worktree(heals=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(failed, 2, "the case never came up")
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 2, "the gate's own worktree is gone")

    def test_a_stop_during_the_cleanup_leaves_nothing_behind(self):
        bin_dir, tmp = os.path.join(self.tmp, "gitbin"), os.path.join(self.tmp, "tmpdir")
        os.makedirs(bin_dir)
        os.makedirs(tmp)
        with open(os.path.join(bin_dir, "git"), "w") as f:
            f.write(f"""#!/bin/bash
[ "$3 $4" = "worktree remove" ] && {{ echo x >> "{self.tmp}/stopped"; kill -TERM $PPID; }}
exec "{shutil.which('git')}" "$@"
""")
        os.chmod(os.path.join(bin_dir, "git"), 0o755)
        p = self.gate("run", "--legs", "linux", PATH=bin_dir + os.pathsep + os.environ["PATH"], TMPDIR=tmp)
        self.assertEqual(slurp(os.path.join(self.tmp, "stopped")), "x\n", "the case never came up")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual([n for n in os.listdir(tmp) if n.startswith("release-gate.")], [])
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1, "the gate's worktree is still there")
        self.assertEqual([n for n in os.listdir(os.path.join(self.state, "release-gate")) if n == f"{self.sha}.lock"], [])

    def test_a_worktree_that_stays_half_made_ends_the_gate_with_gits_words(self):
        p, failed = self.half_made_worktree(heals=False)
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("worktrees/other/commondir", p.stderr)
        self.assertGreater(failed, 2)
        self.assertFalse(os.path.exists(os.path.join(self.out, "linux.info")), "a leg ran")

    def test_two_gates_on_a_one_machine_pool_queue_instead_of_failing(self):
        res = self.two_gates(TAFK_GATE_MACHINES="1")
        for text, rc, out, logdir, sha in res:
            self.assertEqual(rc, 0, text + slurp_msg(os.path.join(logdir, "linux.log")))
            self.assertEqual(slurp(os.path.join(out, "machine")), "tafk-gate-ubuntu2604")
        waited = [l for _, _, _, l, _ in res if "waiting for one of orbstack:tafk-gate-ubuntu2604" in
                  slurp(os.path.join(l, "linux.log"))]
        self.assertEqual(len(waited), 1, "exactly one gate queued for the machine")

    def test_machine_pool_names(self):
        sys.path.insert(0, os.path.join(ROOT, "bin"))
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("fleet_release_gate", GATE)
        spec = importlib.util.spec_from_loader("fleet_release_gate", loader)
        g = importlib.util.module_from_spec(spec)
        loader.exec_module(g)
        self.assertEqual(g.gate_machines({}), ["tafk-gate-ubuntu2604", "tafk-gate-ubuntu2604-2"])
        self.assertEqual(g.gate_machines({"TAFK_GATE_MACHINES": "3", "TAFK_GATE_ARCH": "amd64"}),
                         ["tafk-gate-ubuntu2604-amd64", "tafk-gate-ubuntu2604-amd64-2", "tafk-gate-ubuntu2604-amd64-3"])
        self.assertEqual(g.gate_machines({"TAFK_GATE_MACHINE": "mine", "TAFK_GATE_MACHINES": "3"}), ["mine"])

    def test_fleet_dispatch(self):
        p = subprocess.run(["bash", FLEET, "release-gate", "status", self.sha], cwd=self.repo, env=self.env(),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn(f"GATE NONE {self.sha}", p.stdout)

    def test_playbook_blocks_the_tag_push_on_the_gate(self):
        with open(os.path.join(ROOT, "README.md")) as f:
            readme = f.read()
        m = re.search(r"^## Releasing the kit\n(.*?)(?=^## )", readme, re.M | re.S)
        self.assertIsNotNone(m, "README has no 'Releasing the kit' section")
        sec = m.group(1)
        self.assertIn("fleet release-gate run", sec)
        self.assertIn("fleet release-gate status", sec)
        self.assertLess(sec.index("fleet release-gate status \"$(git rev-parse vX.Y.Z^{commit})\""), sec.index("git push origin vX.Y.Z"))
        self.assertIn("GitHub Actions", sec)


if __name__ == "__main__":
    unittest.main()
