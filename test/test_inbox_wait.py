"""Issue #771: `fleet inbox wait --from a,b (--until ISO | --for SECS)` blocks until each named sender has a new line
in the lane's mesh inbox, or the deadline passes. Read-only: the lane's read cursor never moves.

Every test drives the real `bin/fleet` in a subprocess with a temp HOME and FLEET_STATE and a tmux socket that does
not exist; it writes inbox lines by hand in the mesh format (id, at, from, to, text).

  ReplyTest     every sender replied: exit 0; one missing at the deadline: exit 1 and the missing list
  LiveTest      a reply that lands during the wait ends it at once, well before the deadline
  SinceTest     --since counts a reply from before the wait and skips an older line from the same sender
  CursorTest    the read cursor is unchanged, and lines before it do not count without --since
  NativeTest    a line already delivered by native SendMessage does not count, one landing during the wait does
  UsageTest     no deadline, no lane, a bad time or an empty --from: exit 2
Run: python3 -m unittest test/test_inbox_wait.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
LANE = "iw771-asm"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="iw771.")
        self.state = os.path.join(self.d, "state")
        os.makedirs(os.path.join(self.state, "inbox"))
        os.makedirs(os.path.join(self.d, "home"))
        self.n = 0

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def inbox(self):
        return os.path.join(self.state, "inbox", "%s.jsonl" % LANE)

    def post(self, frm, at=None, text="partial", native=False):
        self.n += 1
        rec = {"id": "m%d" % self.n, "at": iso(at if at is not None else time.time()), "from": frm, "to": LANE,
               "text": text}
        if native:
            rec["via"] = "native"
        with open(self.inbox(), "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec["id"]

    def set_cursor(self, n):
        with open(os.path.join(self.state, "inbox", "%s.cursor" % LANE), "w") as f:
            f.write(str(n))

    def cursor(self):
        try:
            with open(os.path.join(self.state, "inbox", "%s.cursor" % LANE)) as f:
                return f.read()
        except FileNotFoundError:
            return None

    def run_wait(self, *args, lane=LANE, timeout=30):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.join(self.d, "home"),
               "FLEET_STATE": self.state, "FLEET_CONFIG_DIR": os.path.join(self.d, "cfg"),
               "TMUX_TMPDIR": os.path.join(self.d, "tmux")}
        if lane:
            env["FLEET_NAME"] = lane
        t0 = time.monotonic()
        p = subprocess.run([FLEET, "inbox", "wait"] + list(args), env=env, capture_output=True, text=True,
                           timeout=timeout)
        return p, time.monotonic() - t0


class ReplyTest(Base):
    def test_all_replied_exit_0(self):
        a, b = self.post("lane-a"), self.post("lane-b")
        p, took = self.run_wait("--from", "lane-a,lane-b", "--for", "20", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout)
        self.assertTrue(doc["done"])
        self.assertEqual(doc["got"], {"lane-a": [a], "lane-b": [b]})
        self.assertEqual(doc["missing"], [])
        self.assertEqual(doc["lane"], LANE)
        self.assertLess(took, 10)

    def test_missing_at_deadline_exit_1(self):
        self.post("lane-a")
        self.post("someone-else")
        p, took = self.run_wait("--from", "lane-a,lane-b", "--for", "1")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("INBOX-WAIT timeout", p.stdout)
        self.assertIn("missing=lane-b", p.stdout)
        self.assertIn("got=lane-a", p.stdout)
        self.assertGreaterEqual(took, 0.9)

    def test_until_in_the_past_checks_once(self):
        self.post("lane-a")
        p, _ = self.run_wait("--from", "lane-a", "--until", iso(time.time() - 60))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("INBOX-WAIT ok", p.stdout)
        p, _ = self.run_wait("--from", "lane-b", "--until", iso(time.time() - 60), "--json")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(json.loads(p.stdout)["missing"], ["lane-b"])

    def test_no_inbox_file_yet(self):
        p, _ = self.run_wait("--from", "lane-a", "--for", "0")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("missing=lane-a", p.stdout)


class LiveTest(Base):
    def test_reply_during_wait_ends_it(self):
        self.post("lane-a")

        def later():
            time.sleep(0.5)
            self.post("lane-b")
        t = threading.Thread(target=later)
        t.start()
        p, took = self.run_wait("--from", "lane-a,lane-b", "--for", "20", "--every", "0.1")
        t.join()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertLess(took, 10)


class SinceTest(Base):
    def test_since_counts_early_reply_not_older(self):
        now = time.time()
        self.post("lane-a", at=now - 3600, text="old")
        self.post("lane-b", at=now - 5)
        self.set_cursor(2)  # the lane already read both: only --since can see them
        p, _ = self.run_wait("--from", "lane-a,lane-b", "--for", "0", "--since", iso(now - 60), "--json")
        self.assertEqual(p.returncode, 1, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(list(doc["got"]), ["lane-b"])
        self.assertEqual(doc["missing"], ["lane-a"])


class CursorTest(Base):
    def test_cursor_unchanged_and_read_lines_skipped(self):
        self.post("lane-a")
        self.set_cursor(1)
        self.post("lane-b")
        p, _ = self.run_wait("--from", "lane-a,lane-b", "--for", "0", "--json")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(json.loads(p.stdout)["missing"], ["lane-a"])
        self.assertEqual(self.cursor(), "1")

    def test_no_cursor_file_is_not_created(self):
        self.post("lane-a")
        p, _ = self.run_wait("--from", "lane-a", "--for", "0")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIsNone(self.cursor())


class NativeTest(Base):
    def test_native_delivered_line_is_stale(self):
        self.post("lane-a", native=True)  # past the cursor, but the lane already had it by native SendMessage
        p, _ = self.run_wait("--from", "lane-a", "--for", "0", "--json")
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertEqual(json.loads(p.stdout)["missing"], ["lane-a"])

    def test_native_confirmed_peer_send_line_is_stale(self):
        self.post("lane-a")
        with open(os.path.join(self.state, "inbox", "%s.native" % LANE), "w") as f:
            f.write("read:m1\n")
        p, _ = self.run_wait("--from", "lane-a", "--for", "0")
        self.assertEqual(p.returncode, 1, p.stderr)

    def test_native_reply_during_wait_counts(self):
        # Issue #807: the wait counts a native line only at or past its baseline, the line count it takes after it
        # starts (lib/fleet_inbox_wait.py main, `base`). A single reply posted after a fixed sleep landed before that
        # baseline when the process started slowly under load, so it read as already delivered and the wait ran out.
        # The poster keeps posting native replies until the wait returns: those before the baseline are stale, the
        # first one after it must end the wait.
        self.post("lane-a", native=True)
        stop = threading.Event()

        def replies():
            while not stop.is_set():
                self.post("lane-a", native=True, text="the reply")
                stop.wait(0.1)
        t = threading.Thread(target=replies)
        t.start()
        try:
            p, took = self.run_wait("--from", "lane-a", "--for", "20", "--every", "0.1", "--json")
        finally:
            stop.set()
            t.join()
        with open(self.inbox()) as f:
            why = "took %.2fs\nstdout: %s\nstderr: %s\ninbox:\n%s" % (took, p.stdout, p.stderr, f.read())
        self.assertEqual(p.returncode, 0, why)
        got = json.loads(p.stdout)["got"]
        self.assertEqual(list(got), ["lane-a"], why)
        self.assertTrue(got["lane-a"], why)
        self.assertNotIn("m1", got["lane-a"], why)
        self.assertLess(took, 10, why)


class UsageTest(Base):
    def test_usage_errors(self):
        for args, lane in ((["--from", "lane-a"], LANE),
                           (["--from", "lane-a", "--for", "1"], None),
                           (["--from", "lane-a", "--until", "tomorrow"], LANE),
                           (["--from", ",", "--for", "1"], LANE),
                           (["--for", "1"], LANE),
                           (["--from", "lane-a", "--for", "-1"], LANE),
                           (["--from", "lane-a", "--for", "1", "--until", iso(time.time())], LANE),
                           (["--from", "a/../b", "--for", "1"], LANE),
                           (["--from", "lane-a", "--for", "nan"], LANE),
                           (["--from", "lane-a", "--for", "1e999"], LANE),
                           (["--from", "lane-a", "--for", "1", "--every", "nan"], LANE),
                           (["--from", "lane-a", "--for", "1", "--every", "0"], LANE)):
            p, _ = self.run_wait(*args, lane=lane)
            self.assertEqual(p.returncode, 2, "%s: %s %s" % (args, p.stdout, p.stderr))

    def test_lane_flag_overrides_env(self):
        self.post("lane-a")
        p, _ = self.run_wait("--from", "lane-a", "--for", "0", "--lane", LANE, lane="someone-else")
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
