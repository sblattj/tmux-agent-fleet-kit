"""Locks that name their holder's pid. After a power cut such a lock stays behind and its pid can be a later program's: that
program must not hold up a desk restart, a desktop lane or a release gate, and the holder's own command still does. And two
that find the same stale lock at once must never both take it.

The later program is a sleep of this test. STALE_LOCKS_TEST_ROOT: another tree of the kit, for a red run.
Run: python3 -m unittest test/test_stale_locks.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))

ROOT = os.environ.get("STALE_LOCKS_TEST_ROOT") or os.path.dirname(HERE)


class Locks(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="stalelocks."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "locks"))
        bin_ = os.path.join(self.tmp, "bin")  # no tmux answers here: a restart that begins can start no desk
        os.makedirs(bin_)
        with open(os.path.join(bin_, "tmux"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(bin_, "tmux"), 0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX", "TAFK_"))}
        self.env.update(FLEET_WAKE_SPAWN="0", FLEET_STATE=self.state, STATE=self.state, FLEET_TMUX_SOCKET="stalelocks-%d" % os.getpid(),
                        FLEET_CLAUDE_BIN="/usr/bin/false", PATH=bin_ + os.pathsep + self.env["PATH"],
                        FLEET_CONFIG_DIR=os.path.join(self.tmp, "config"), FLEET_CLAUDE_HOME=os.path.join(self.tmp, "claude"))

    def holder(self, *words):
        """A program that runs until the test ends, with these words in its command."""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", *words])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def lock_dir(self, path, pid):
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "pid"), "w") as f:
            f.write("%d\n" % pid)

    def run_(self, *argv, **kw):
        p = subprocess.run(argv, env=dict(self.env, **kw), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True, timeout=120, cwd=self.tmp)
        return p.returncode, p.stdout

    # ---- a later program has the pid

    def desk(self, *args):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"DECIDE": {"name": "DECIDE", "role": "decide", "cli": "claude", "pane": "%99", "status": "live",
                                  "session_id": "0b0e0c0a-0000-4000-8000-000000000001", "dir": self.tmp}}, f)
        slug = os.path.join(self.tmp, "claude", "projects", "slug")
        os.makedirs(slug, exist_ok=True)
        with open(os.path.join(slug, "0b0e0c0a-0000-4000-8000-000000000001.jsonl"), "w") as f:
            f.write("{}\n")
        return self.run_("bash", os.path.join(ROOT, "bin", "fleet-desks-restart"), *args)

    def test_desk_restart(self):
        lock = os.path.join(self.state, "locks", "desk-restart-DECIDE")
        args = ("DECIDE", "--no-proof", "--wait", "--timeout", "1", "--poll", "0.1")
        for words in (("fleet-desks-restart", "_run", "DECIDE"), ("/x/launch/desk-restart-DECIDE.sh",)):
            self.lock_dir(lock, self.holder(*words))
            rc, out = self.desk(*args)
            self.assertEqual(1, rc, out)
            self.assertIn("already pending", out)
        self.lock_dir(lock, self.holder("another", "program"))
        out = self.desk(*args)[1]
        self.assertNotIn("already pending", out)
        self.assertIn("runner pid", out, "control: the restart began")
        self.assertFalse(os.path.exists(lock))

    def test_desk_restart_that_is_still_starting(self):
        """The runner writes its pid a moment after the lock is made. An empty lock from long ago is nobody's."""
        lock = os.path.join(self.state, "locks", "desk-restart-DECIDE")
        args = ("DECIDE", "--no-proof", "--wait", "--timeout", "1", "--poll", "0.1")
        os.makedirs(lock)
        self.assertIn("already pending", self.desk(*args)[1])
        os.utime(lock, (1, 1))
        self.assertIn("runner pid", self.desk(*args)[1])

    def test_a_lock_that_can_not_be_taken_is_no_restart(self):
        """An update takes "already pending" for a restart that will come."""
        lock = os.path.join(self.state, "locks", "desk-restart-DECIDE")
        with open(lock, "w"):  # not a directory: nobody holds it and nobody can take it
            pass
        shim = os.path.join(self.tmp, "bin", "rm")
        with open(shim, "w") as f:
            f.write('#!/bin/sh\ncase "$*" in *desk-restart-DECIDE) exit 1 ;; esac\nexec /bin/rm "$@"\n')
        os.chmod(shim, 0o755)
        rc, out = self.desk("DECIDE", "--no-proof", "--wait", "--timeout", "1", "--poll", "0.1")
        self.assertEqual(1, rc, out)
        self.assertNotIn("already pending", out)
        self.assertIn("could not take the lock", out)

    def test_desk_move_recover(self):
        lock = os.path.join(self.state, "locks", "desk-restart-DECIDE")
        rec = os.path.join(self.state, "desks", "DECIDE.move.json")
        os.makedirs(os.path.dirname(rec))
        with open(rec, "w") as f:
            f.write("{}")
        self.lock_dir(lock, self.holder("fleet-desks-restart", "_run", "DECIDE"))
        self.assertIn("is still running", self.desk("--move", "DECIDE", "--recover", "--no-proof")[1])
        self.lock_dir(lock, self.holder("another", "program"))
        out = self.desk("--move", "DECIDE", "--recover", "--no-proof")[1]
        self.assertNotIn("is still running", out)
        self.assertIn("recover the move of DECIDE", out, "control: it began")

    def test_desktop_lane(self):
        lock = os.path.join(self.state, "desktop", ".lock")
        check = ("bash", os.path.join(ROOT, "bin", "fleet"), "desktop", "check")
        pid = self.holder("/x/bin/fleet", "launch", "D1", "--needs", "desktop")
        self.lock_dir(lock, pid)
        self.assertIn("FAIL lock held by pid %d" % pid, self.run_(*check)[1])
        pid = self.holder("/x/bin/tafk", "launch", "D1", "--needs", "desktop")  # the kit's other name
        self.lock_dir(lock, pid)
        self.assertIn("FAIL lock held by pid %d" % pid, self.run_(*check)[1])
        # the later program can be a lane's own pane process
        for words in (("another", "program"), (os.path.join(self.state, "launch", "WORKER.sh"),)):
            self.lock_dir(lock, self.holder(*words))
            self.assertIn("OK lock stale", self.run_(*check)[1])

    def test_release_gate(self):
        repo = os.path.join(self.tmp, "repo")
        self.run_("git", "init", "-q", repo)
        self.run_("git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null",
                  "commit", "-q", "--allow-empty", "-m", "x")
        sha = self.run_("git", "-C", repo, "rev-parse", "HEAD")[1].strip()
        self.assertRegex(sha, "^[0-9a-f]{40}$")
        leg = os.path.join(self.tmp, "leg")
        with open(leg, "w") as f:
            f.write('#!/usr/bin/env bash\necho "GATE-LEG mac PASS $1 1s"\n')
        os.chmod(leg, 0o755)
        lock = os.path.join(self.state, "release-gate", sha + ".lock")
        os.makedirs(os.path.dirname(lock))

        def gate(pid):
            with open(lock, "w") as f:
                f.write(pid)
            return self.run_(sys.executable, os.path.join(ROOT, "bin", "fleet-release-gate"), "run", "--repo", repo, "--legs",
                             "mac", FLEET_RELEASE_GATE_MAC_LEG=leg)[1]
        self.assertIn("already running", gate(str(self.holder("fleet-release-gate", "run"))))
        for pid in (str(self.holder("another", "program")), ""):  # "": a run cut off before it wrote its pid
            out = gate(pid)
            self.assertNotIn("already running", out)
            self.assertIn("GATE-LEG mac PASS", out)
            self.assertFalse(os.path.exists(lock))

    # ---- two at once

    def both(self, take, rest):
        """Two shells find the same stale lock. The second does all it can right before the first one's rm runs. -> who took it"""
        script = os.path.join(self.tmp, "take.sh")
        with open(script, "w") as f:
            f.write("""set -u
. "$1/lib/fleet_desks_lock.sh"
[ ! -e "$1/lib/fleet_stale_lock.sh" ] || . "$1/lib/fleet_stale_lock.sh"
side=$2
rm() {
  if [ "$side" = first ] && [ ! -e "$T/second" ]; then
    : > "$T/second"
    bash "$0" "$ROOT" second 9>&- >/dev/null 2>&1 &
    i=0; while [ ! -e "$T/second.over" ] && [ "$i" -lt 15 ]; do sleep 0.1; i=$((i+1)); done
  fi
  command rm "$@"
}
%s
: > "$T/$side.over"
%s
: > "$T/$side.end"
""" % (take, rest))
        rc, out = self.run_("bash", script, ROOT, "first", T=self.tmp, ROOT=ROOT)
        for _ in range(400):  # the second one ends by itself, bounded by its own loop: none outlives the test
            if not os.path.exists(os.path.join(self.tmp, "second")) or os.path.exists(os.path.join(self.tmp, "second.end")):
                break
            time.sleep(0.1)
        self.assertEqual(0, rc, out)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "second")), "control: the second one ran")
        return sorted(n for n in ("first", "second") if os.path.exists(os.path.join(self.tmp, n + ".took")))

    # each stays alive until the other is through, so that neither is gone when it is judged
    REST = 'i=0; while { [ ! -e "$T/first.over" ] || [ ! -e "$T/second.over" ]; } && [ "$i" -lt 300 ]; do sleep 0.1; i=$((i+1)); done'

    def test_two_take_the_desks_layout_lock(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        os.symlink(str(dead.pid), os.path.join(self.state, "locks", "desks-layout"))
        self.assertEqual(1, len(self.both('if desks_lock_take $$ 0 >/dev/null; then : > "$T/$side.took"; fi', self.REST)))

    def test_two_take_a_lock_dir(self):
        self.lock_dir(os.path.join(self.state, "locks", "x"), self.holder("another", "program"))
        self.assertEqual(1, len(self.both(
            'if dir_lock_take "$STATE/locks/x" "*take.sh*" 30 >/dev/null; then echo $$ > "$STATE/locks/x/pid"; : > "$T/$side.took"; fi', self.REST)))

    def test_the_holder_lets_go_while_it_is_judged(self):
        """A third one finds the lock free then. The one that judged the old holder must not remove the third one's lock."""
        holder = self.holder("the", "holder")
        lock = os.path.join(self.state, "locks", "x")
        self.lock_dir(lock, holder)
        script = os.path.join(self.tmp, "take.sh")
        with open(script, "w") as f:
            f.write("""set -u
. "$ROOT/lib/fleet_stale_lock.sh"
side=$1
ps() {
  if [ "$side" = first ] && [ ! -e "$T/once" ]; then
    : > "$T/once"
    command rm -rf "${LOCK:?}"; kill "$HOLDER"
    bash "$0" second 9>&- >/dev/null 2>&1 &
    i=0; while [ ! -e "$T/second.over" ] && [ "$i" -lt 15 ]; do sleep 0.1; i=$((i+1)); done
  fi
  command ps "$@"
}
if dir_lock_take "$LOCK" "*take.sh*" 30 >/dev/null; then echo $$ > "$LOCK/pid"; : > "$T/$side.took"; fi
: > "$T/$side.over"
%s
: > "$T/$side.end"
""" % self.REST)
        rc, out = self.run_("bash", script, "first", T=self.tmp, ROOT=ROOT, LOCK=lock, HOLDER=str(holder))
        self.assertEqual(0, rc, out)
        for _ in range(400):
            if os.path.exists(os.path.join(self.tmp, "second.end")):
                break
            time.sleep(0.1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "second.over")), "control: the second one ran")
        self.assertEqual(1, len([n for n in ("first", "second") if os.path.exists(os.path.join(self.tmp, n + ".took"))]))


if __name__ == "__main__":
    unittest.main()
