#!/usr/bin/env python3
"""Issue #315: `fleet watch run` re-execs itself between ticks when the kit code on disk changes, keeping its state.

Each test runs the real loop (`python3 <kit>/lib/fleet_watch.py run`) from a scratch COPY of the kit (lib/, bin/,
VERSION) against a scratch FLEET_STATE, so changing the code fingerprint never touches the checkout under test.
$FLEET_WATCH_MAX_LOOPS bounds the passes and $FLEET_WATCH_TICK_SECS shortens the sleep between them."""
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POLLED = "fleet watch: polled "
REEXEC = re.compile(r"^fleet watch: kit code changed on disk \((\S+ \S+) -> (\S+ \S+)\); re-exec in place \(pid (\d+)\)$")
UP = re.compile(r"^fleet watch: re-exec'd \(pid (\d+)\), now running (\S+ \S+)$")
EVENT = {"source": "replay", "id": "e1", "type": "mention", "actor": "someone", "title": "a ping for Human_Example",
         "url": "https://example.invalid/e1", "at": "2026-01-01T00:00:00Z"}


class SelfRestart(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="watch-selfrestart-")
        self.kit = os.path.join(self.tmp, "kit")
        ign = shutil.ignore_patterns("__pycache__", "*.pyc")
        for d in ("lib", "bin"):
            shutil.copytree(os.path.join(ROOT, d), os.path.join(self.kit, d), ignore=ign)
        shutil.copy(os.path.join(ROOT, "VERSION"), os.path.join(self.kit, "VERSION"))
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "roster.json"), "w") as f:  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)
            json.dump({"WATCH": {"name": "WATCH", "role": "watch"}}, f)
        events = os.path.join(self.tmp, "events.jsonl")
        with open(events, "w") as f:
            f.write(json.dumps(EVENT) + "\n")
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"me": {"names": ["Human_Example"]}, "defaults": {"pollSec": 900},
                       "sources": [{"name": "replay", "kind": "command", "argv": ["cat", events], "timeoutSec": 10}]},
                      f)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **kw):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX"))}
        e.update(FLEET_STATE=self.state, FLEET_WATCH_MAX_LOOPS="3", FLEET_WATCH_TICK_SECS="1",
                 FLEET_GH=os.path.join(self.tmp, "no-such-gh"), FLEET_DECIDE="DECIDE", FLEET_LEARN="LEARN")
        e.update(kw)
        return e

    def run_loop(self, on_first_pass=None, deadline=90, **envkw):
        """Run the loop to its own exit; call on_first_pass() right after the first pass line. Returns (pid, lines)."""
        p = subprocess.Popen([sys.executable, os.path.join(self.kit, "lib", "fleet_watch.py"), "run", "--force"],
                             env=self.env(**envkw), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             cwd=self.tmp)
        q = queue.Queue()
        threading.Thread(target=lambda: [q.put(ln) for ln in p.stdout] + [q.put(None)], daemon=True).start()
        lines, end, fired = [], time.monotonic() + deadline, False
        try:
            while True:
                try:
                    ln = q.get(timeout=max(0.1, end - time.monotonic()))
                except queue.Empty:
                    self.fail("fleet watch run did not stop within %ss:\n%s" % (deadline, "".join(lines)))
                if ln is None:
                    break
                lines.append(ln)
                if not fired and ln.startswith(POLLED) and on_first_pass:
                    fired = True
                    on_first_pass()
            self.assertEqual(p.wait(timeout=10), 0, "".join(lines))
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=10)
            p.stdout.close()
        return p.pid, [ln.rstrip("\n") for ln in lines]

    def change_code(self, text="\n# changed by the test (issue #315)\n", rel="fleet_watch.py"):
        with open(os.path.join(self.kit, "lib", rel), "a") as f:
            f.write(text)

    def test_code_change_reexecs_once_between_ticks_and_keeps_state(self):
        pid, lines = self.run_loop(on_first_pass=self.change_code)
        out = "\n".join(lines)
        print("\nloop output (code changed after pass 1):\n" + out)
        passes = [i for i, ln in enumerate(lines) if ln.startswith(POLLED)]
        hits = [(i, REEXEC.match(ln)) for i, ln in enumerate(lines) if REEXEC.match(ln)]
        ups = [(i, UP.match(ln)) for i, ln in enumerate(lines) if UP.match(ln)]
        self.assertEqual(len(hits), 1, out)  # exactly one re-exec
        self.assertEqual(len(ups), 1, out)
        (ri, rm), (ui, um) = hits[0], ups[0]
        self.assertEqual(len(passes), 3, out)  # the pass count is carried: MAX_LOOPS still bounds the whole run
        self.assertTrue(passes[0] < ri < ui < passes[1], out)  # not before the change, not mid-pass: between ticks
        self.assertEqual((int(rm.group(3)), int(um.group(1))), (pid, pid), out)  # same process, re-exec'd in place
        self.assertNotEqual(rm.group(1), rm.group(2), out)  # old and new fingerprints named
        self.assertEqual(rm.group(2), um.group(2), out)  # the new process runs the new code
        # state kept: pass 1 (--force) polled the source; --force is not re-applied after the re-exec and the
        # on-disk cursor says not due, so later passes poll nothing and route nothing again
        self.assertIn("polled replay;", lines[passes[0]], out)
        for i in passes[1:]:
            self.assertIn("polled none;", lines[i], out)

    def test_a_source_plugin_change_reexecs_too(self):
        """A fix to a source plugin (lib/watch_sources/*.py) with no VERSION bump is still new code to load."""
        pid, lines = self.run_loop(on_first_pass=lambda: self.change_code(rel=os.path.join("watch_sources",
                                                                                              "command.py")))
        out = "\n".join(lines)
        passes = [i for i, ln in enumerate(lines) if ln.startswith(POLLED)]
        hits = [i for i, ln in enumerate(lines) if REEXEC.match(ln)]
        self.assertEqual(len(passes), 3, out)
        self.assertEqual(len(hits), 1, out)
        self.assertTrue(passes[0] < hits[0] < passes[1], out)

    def test_control_no_code_change_never_reexecs(self):
        pid, lines = self.run_loop()
        out = "\n".join(lines)
        self.assertEqual(sum(ln.startswith(POLLED) for ln in lines), 3, out)
        self.assertFalse(any(REEXEC.match(ln) or UP.match(ln) for ln in lines), out)

    def test_broken_code_on_disk_keeps_the_old_loop_and_says_why_once(self):
        pid, lines = self.run_loop(on_first_pass=lambda: self.change_code("\ndef broken(:\n"))
        out = "\n".join(lines)
        self.assertEqual(sum(ln.startswith(POLLED) for ln in lines), 3, out)
        self.assertFalse(any(REEXEC.match(ln) or UP.match(ln) for ln in lines), out)
        why = [ln for ln in lines if "failed its self-check" in ln]
        self.assertEqual(len(why), 1, out)  # said once, not every tick
        self.assertIn("keeping the running code", why[0], out)

    def test_off_switch(self):
        pid, lines = self.run_loop(on_first_pass=self.change_code, FLEET_WATCH_REEXEC="0")
        out = "\n".join(lines)
        self.assertEqual(sum(ln.startswith(POLLED) for ln in lines), 3, out)
        self.assertFalse(any(REEXEC.match(ln) or UP.match(ln) for ln in lines), out)


if __name__ == "__main__":
    unittest.main()
