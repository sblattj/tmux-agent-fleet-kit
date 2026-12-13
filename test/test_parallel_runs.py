#!/usr/bin/env python3
"""Two run_all.py runs at once stay apart (issue #675, building on #673's private TMUX_TMPDIR per test file).

Each case copies run_all.py into two fresh mktemp -d trees, each holding one stub test file that starts a tmux server
on the same fixed socket name (`-L tafk675fixed`), marks it with its own run's tag, waits at a marker-file barrier
(polled, bounded) until the other run's file is up too, then reads the mark back. Both runners start at once and
share one outer TMUX_TMPDIR: a private short mktemp dir under /tmp that this test made, never the box's default socket
dir, so even the red case only ever reaches servers this test started. Where a runner hands its files that shared
dir (before #673), the second file's `new-session` finds the first's server (or reads the other run's mark) and the
run goes red; where every file gets its own TMUX_TMPDIR, both runs pass.

The release gate's side of #675 (two gates at once, two Linux machines or a queue) is in test_release_gate.py.

RUN_ALL_UNDER_TEST=path/to/run_all.py runs the case against another copy (to show the old one red).
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import kill_own_tmux  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_ALL = os.environ.get("RUN_ALL_UNDER_TEST") or os.path.join(HERE, "run_all.py")
SOCK = "tafk675fixed"

# The stub test file. Every tmux call names -L; the EXIT trap tears down the server it started.
STUB = r"""#!/usr/bin/env bash
set -u
S=%(sock)s
me=$TAFK675_ME other=$TAFK675_OTHER b=$TAFK675_BARRIER
trap 'tmux -L "$S" kill-server 2>/dev/null' EXIT
up() { : > "$b/$me.$1"; }
waitfor() { local i=0; while [ ! -e "$b/$other.$1" ] && [ $i -lt 600 ]; do sleep 0.05; i=$((i+1)); done; [ -e "$b/$other.$1" ]; }
echo "TMUX_TMPDIR=${TMUX_TMPDIR:-unset}"
if ! tmux -L "$S" new-session -d -s probe "sleep 120" 2>"$b/$me.err"; then
  echo "FAIL new-session on -L $S: $(cat "$b/$me.err") (another run's server holds the socket)"
  up up; up read; exit 1
fi
tmux -L "$S" set-option -g @owner "$me"
up up
waitfor up || { echo "FAIL the other run's file never came up"; up read; exit 1; }
got=$(tmux -L "$S" show-option -gv @owner 2>&1)
up read
waitfor read  # hold the server until the other file has read its own, so no teardown lands first
[ "$got" = "$me" ] || { echo "FAIL socket shared: the mark reads $got, want $me"; exit 1; }
echo "ok own server"
"""


def wait_exit(p, secs):
    end = time.monotonic() + secs
    while time.monotonic() < end and p.poll() is None:
        time.sleep(0.1)
    return p.poll()


class ParallelRuns(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="test_parallel_runs.")
        self.addCleanup(shutil.rmtree, self.root, True)
        # the one outer socket dir both runners inherit: private, short (a socket path over 104 bytes fails on macOS)
        self.ttmp = tempfile.mkdtemp(prefix="tafk675.", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.ttmp, True)
        self.addCleanup(self.kill_own_server)
        self.barrier = os.path.join(self.root, "barrier")
        os.makedirs(self.barrier)
        self.runners = []
        self.addCleanup(self.stop_runners)

    def kill_own_server(self):
        # A red run leaves a server on the shared socket dir; kill_own_tmux reads the socket dir from os.environ.
        saved = {k: os.environ.get(k) for k in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")}
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ["TMUX_TMPDIR"] = self.ttmp
        try:
            kill_own_tmux(SOCK)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def stop_runners(self):
        for p in self.runners:
            if p.poll() is None:
                p.terminate()
                if wait_exit(p, 30) is None:
                    p.kill()
                    p.wait(5)

    def tree(self, tag):
        d = os.path.join(self.root, tag)
        os.makedirs(os.path.join(d, "test"))
        shutil.copy(RUN_ALL, os.path.join(d, "test", "run_all.py"))
        with open(os.path.join(d, "test", "test_fixed_socket.sh"), "w") as f:
            f.write(STUB % {"sock": SOCK})
        return d

    def start(self, d, me, other):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE")}
        env.update(TMUX_TMPDIR=self.ttmp, XDG_CACHE_HOME=os.path.join(d, "cache"), FLEET_STATE=os.path.join(d, "state"),
                   TAFK675_ME=me, TAFK675_OTHER=other, TAFK675_BARRIER=self.barrier)
        log = open(os.path.join(d, "runner.log"), "wb")
        self.addCleanup(log.close)
        p = subprocess.Popen([sys.executable, os.path.join(d, "test", "run_all.py"), "-j", "1", "-t", "120", "-o",
                              os.path.join(d, "out")], cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT)
        self.runners.append(p)
        return p

    def test_two_runs_at_once_each_get_their_own_tmux_server(self):
        a, b = self.tree("a"), self.tree("b")
        pa, pb = self.start(a, "a", "b"), self.start(b, "b", "a")
        for p in (pa, pb):
            self.assertIsNotNone(wait_exit(p, 180), "a runner did not finish within 180 s")
        for d, p, tag in ((a, pa, "a"), (b, pb, "b")):
            with open(os.path.join(d, "out", "test_fixed_socket.sh.log"), errors="replace") as f:
                filelog = f.read()
            self.assertTrue(os.path.exists(os.path.join(self.barrier, f"{tag}.up")), f"run {tag}'s file never ran")
            self.assertEqual(p.returncode, 0, f"run {tag} went red while the other ran beside it:\n{filelog}")
            self.assertIn("ok own server", filelog)
            self.assertNotIn(f"TMUX_TMPDIR={self.ttmp}\n", filelog, "a file got the runner's own socket dir")


if __name__ == "__main__":
    unittest.main()
