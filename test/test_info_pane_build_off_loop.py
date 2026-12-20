#!/usr/bin/env python3
"""Issue #761: the info pane takes keys at once, even while its data read (ui.build: the burn report, the stores, ach,
the calls list; seconds on a busy host) runs.

watch_keys (lib/fleet_burn_pane.py) reads the data every SECS. Before the fix it read on the key loop, so a focus-in
and the keys typed after it waited until the read ended: the pane looked frozen. Now the read runs on a worker thread
and the loop keeps drawing the last model.

Live, on a pty with no tmux (so no tmux server is touched): a child runs watch_keys with a fake UI. Its first build is
quick; the second drops a marker file and then parses JSON in a loop (it holds the GIL, as the real read does) until
the test drops a release file (bounded). While it runs, the test sends a focus-in and j: the frame must show both
before the release. On the old loop they could only show after it. Then the second build's model lands with the state
the keys made, a third build that raises draws the read-failed line, and the fourth draws data again.

Run: python3 -m unittest test/test_info_pane_build_off_loop.py
"""
import os
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BOUND = 30.0  # the busy build's own bound

CHILD = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import fleet_burn_pane as bp
marker, bound = sys.argv[2], float(sys.argv[3])
blob = json.dumps([{"a": i, "b": [1, 2, 3], "c": "x" * 20} for i in range(200)])

class UI:
    def __init__(self):
        self.n = 0
    def build(self, now):
        self.n += 1
        n = self.n
        if n == 2:
            open(marker + ".started", "w").close()
            end = time.monotonic() + bound
            while not os.path.exists(marker + ".release") and time.monotonic() < end:
                json.loads(blob)
        if n == 3:
            raise ValueError("boom")
        return {"build": n}
    def new_state(self):
        return {"focus": None, "focusEvents": False, "keys": ""}
    def apply(self, token, st, m):
        if token in ("focus-in", "focus-out"):
            st["focus"], st["focusEvents"] = token == "focus-in", True
        elif token == "q":
            return "exit"
        else:
            st["keys"] += token
        return None
    def screen(self, m, width, rows, g, st, color=False):
        return ["build=%s focus=%s keys=%s" % (m["build"], st["focus"], st["keys"])]

sys.exit(bp.watch_keys(1.0, 60, bp.glyphs(), sys.stdout, sys.stdin.fileno(), ui=UI()))
'''


class BuildOffLoop(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ipbuild.")
        self.marker = os.path.join(self.dir, "build")
        script = os.path.join(self.dir, "child.py")
        with open(script, "w") as f:
            f.write(CHILD)
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "FLEET_TMUX_SOCKET_PATH")}
        env.update({"NO_COLOR": "1", "TERM": "xterm", "FLEET_STATE": self.dir, "HOME": self.dir})
        self.master, slave = pty.openpty()
        self.p = subprocess.Popen([sys.executable, script, os.path.join(ROOT, "lib"), self.marker, str(BOUND)],
                                  stdin=slave, stdout=slave, stderr=subprocess.PIPE, env=env, start_new_session=True)
        os.close(slave)
        self.buf = b""

    def tearDown(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait(10)
        self.p.stderr.close()
        os.close(self.master)
        for name in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def read(self, secs):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if select.select([self.master], [], [], 0.05)[0]:
                try:
                    self.buf += os.read(self.master, 65536)
                except OSError:
                    return

    def last_frame(self):
        text = self.buf.decode("utf-8", "replace")
        frames = [f for f in text.split("\x1b[H") if f.strip()]
        return frames[-1] if frames else ""

    def until(self, pred, secs):
        """Seconds until pred(last frame) holds, or None within secs."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < secs:
            self.read(0.05)
            if pred(self.last_frame()):
                return time.monotonic() - t0
        return None

    def wait_file(self, path, secs):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            self.read(0.05)
            if os.path.exists(path):
                return True
        return False

    def test_keys_answer_during_a_slow_build(self):
        self.assertIsNotNone(self.until(lambda f: "build=1 " in f, 20), repr(self.buf[-300:]))
        self.assertTrue(self.wait_file(self.marker + ".started", 20), "the second build never started")
        os.write(self.master, b"\x1b[Ij")
        took = self.until(lambda f: "focus=True keys=j" in f, 10)
        print("focus-in + j drawn %.2fs after they were sent, the build still busy" % (took if took is not None else -1))
        self.assertFalse(os.path.exists(self.marker + ".release"))
        self.assertIsNotNone(took, "the keys waited for the build: %r" % self.last_frame())
        self.assertIn("build=1 ", self.last_frame())  # drawn on the last model, the busy build not done
        open(self.marker + ".release", "w").close()
        # the busy build's own result still lands, with the state the keys made
        self.assertIsNotNone(self.until(lambda f: "build=2 focus=True keys=j" in f, 20), self.last_frame())
        # build 3 raises: build 2 stays with the stale line (#991), then build 4 draws data again
        self.assertIsNotNone(self.until(lambda f: "ValueError" in f, 20), self.last_frame())
        self.assertIn("build=2 ", self.last_frame())
        self.assertIn("stale since ", self.last_frame())
        self.assertIsNotNone(self.until(lambda f: "build=4 " in f, 20), self.last_frame())
        os.write(self.master, b"qy")
        end = time.monotonic() + 10
        while self.p.poll() is None and time.monotonic() < end:
            self.read(0.1)
        self.assertEqual(self.p.poll(), 0, self.p.stderr.read().decode()[-2000:] if self.p.poll() is not None else "")


if __name__ == "__main__":
    unittest.main()
