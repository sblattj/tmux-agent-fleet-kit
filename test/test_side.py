#!/usr/bin/env python3
"""Side runs: store and the `fleet side start|end|ls|show` CLI (issue #11). Stdlib only, temp FLEET_STATE.

Every check goes through the real entry point (bin/fleet side ...). Stub children are `sleep` processes.
"""
import concurrent.futures
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
sys.path.insert(0, os.path.join(ROOT, "lib"))
os.environ["FLEET_SIDE_WATCH_SPAWN"] = "0"  # these rows use a stub lane with a pane; never spawn a watcher (#14)


class SideTest(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="fleet-side-")
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"L": {"name": "L", "cli": "claude", "pane": "%1"}}, f)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        self.env["FLEET_STATE"] = self.state
        # Keep the no-watcher switch the filter above drops, and a private tmux socket: a watcher that outlived a
        # poll would deliver to pane %1 on the default tmux server, the human's (#317).
        self.env["FLEET_SIDE_WATCH_SPAWN"] = "0"
        self.env["FLEET_TMUX_SOCKET"] = "sidetest-%d" % os.getpid()
        self.child = subprocess.Popen(["sleep", "120"])

    def tearDown(self):
        self.child.kill()
        self.child.wait()
        shutil.rmtree(self.state, ignore_errors=True)

    def fleet(self, *args, env=None):
        return subprocess.run(["bash", FLEET, "side"] + list(args), capture_output=True, text=True,
                              env=env or self.env, timeout=30)

    def start(self, *extra):
        return self.fleet("start", "--parent", "L", "--host", "codex", "--pid", str(self.child.pid),
                          "--bound", "5m", *extra)

    def ls_json(self, *extra):
        r = self.fleet("ls", "--json", *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_1_start_prints_id_and_ls_shows_running(self):
        r = self.start("--log", "rel.log")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "S1")
        rows = self.ls_json()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], "S1")
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["parent"], "L")
        self.assertEqual(row["host"], "codex")
        self.assertEqual(row["pid"], self.child.pid)
        self.assertEqual(row["boundSec"], 300)
        self.assertTrue(os.path.isabs(row["log"]), row["log"])
        self.assertIsNone(row["endedAt"])
        self.assertTrue(row["startedAt"].endswith("Z"))
        for k in ("model", "result", "exit", "tokensIn", "tokensOut", "notifiedAt"):
            self.assertIn(k, row)
        self.assertEqual(row["children"], 0)
        self.assertEqual(row["source"], "cli")
        self.assertIsNone(row["sessionId"])
        # show prints the same row
        s = self.fleet("show", "S1")
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertEqual(json.loads(s.stdout)["id"], "S1")
        # plain ls has a line for S1
        p = self.fleet("ls")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("S1", p.stdout)

    def test_1b_parent_defaults_to_fleet_name(self):
        env = dict(self.env, FLEET_NAME="L")
        r = self.fleet("start", "--host", "codex", "--pid", str(self.child.pid), "--session-id", "th-1", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.ls_json()[0]["parent"], "L")
        self.assertEqual(self.ls_json()[0]["sessionId"], "th-1")

    def test_2_unknown_parent_refused(self):
        r = self.fleet("start", "--parent", "NOPE", "--host", "codex", "--pid", str(self.child.pid))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no lane", r.stderr)
        self.assertEqual(self.ls_json(), [])

    def test_2_dead_pid_refused(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        r = self.fleet("start", "--parent", "L", "--host", "codex", "--pid", str(dead.pid))
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.ls_json(), [])
        # control: the live pid is accepted
        self.assertEqual(self.start().returncode, 0)

    def test_2_bound_over_12h_refused(self):
        r = self.fleet("start", "--parent", "L", "--host", "codex", "--pid", str(self.child.pid), "--bound", "13h")
        self.assertNotEqual(r.returncode, 0)
        ok = self.fleet("start", "--parent", "L", "--host", "codex", "--pid", str(self.child.pid), "--bound", "12h")
        self.assertEqual(ok.returncode, 0, ok.stderr)

    def test_3_parallel_starts_lose_nothing(self):
        with concurrent.futures.ThreadPoolExecutor(20) as ex:
            res = list(ex.map(lambda _: self.start(), range(20)))
        for r in res:
            self.assertEqual(r.returncode, 0, r.stderr)
        ids = [r.stdout.strip() for r in res]
        self.assertEqual(len(set(ids)), 20, ids)
        rows = self.ls_json()
        self.assertEqual(len(rows), 20)
        self.assertEqual(sorted(r["id"] for r in rows), sorted(ids))

    def test_4_end_is_idempotent(self):
        self.assertEqual(self.start().returncode, 0)
        r1 = self.fleet("end", "S1", "--status", "done")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        first = self.ls_json()[0]
        self.assertEqual(first["status"], "done")
        self.assertIsNotNone(first["endedAt"])
        time.sleep(1.1)
        r2 = self.fleet("end", "S1", "--status", "done")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        second = self.ls_json()[0]
        self.assertEqual(second["endedAt"], first["endedAt"])
        self.assertEqual(second["status"], "done")

    def test_ls_parent_filter_and_unknown_id(self):
        self.assertEqual(self.start().returncode, 0)
        self.assertEqual(len(self.ls_json("--parent", "L")), 1)
        self.assertEqual(self.ls_json("--parent", "OTHER"), [])
        self.assertNotEqual(self.fleet("show", "S99").returncode, 0)
        self.assertNotEqual(self.fleet("end", "S99").returncode, 0)

    def test_python_api(self):
        old = os.environ.get("FLEET_STATE")
        os.environ["FLEET_STATE"] = self.state
        try:
            import fleet_side as side
            row = side.start(parent="L", host="codex", pid=self.child.pid, bound="1m", sessionId="abc")
            self.assertEqual(row["id"], "S1")
            self.assertEqual(row["sessionId"], "abc")
            side.update("S1", lambda r: dict(r, tokensIn=7))
            self.assertEqual(side.get("S1")["tokensIn"], 7)
            ended = side.end("S1", "failed", exit=3)
            self.assertEqual((ended["status"], ended["exit"]), ("failed", 3))
            self.assertEqual([r["id"] for r in side.rows(parent="L")], ["S1"])
            self.assertEqual(side.rows(parent="X"), [])
        finally:
            if old is None:
                os.environ.pop("FLEET_STATE", None)
            else:
                os.environ["FLEET_STATE"] = old

    def test_reads_never_lose_rows_while_a_writer_rewrites_the_store(self):
        # Writers truncated and rewrote sides.jsonl in place; an unlocked read in between saw no rows,
        # and a watcher took its run for gone and never told the parent. Before the fix about 1 read in 3 lost it.
        old = os.environ.get("FLEET_STATE")
        os.environ["FLEET_STATE"] = self.state
        try:
            import fleet_side as side
            ids = [side.start(parent="L", host="codex", pid=self.child.pid, bound="5m")["id"] for _ in range(20)]
            code = ("import sys, time\nsys.path.insert(0, sys.argv[1])\nimport fleet_side as side\n"
                    "ids = sys.argv[2:]\nend = time.time() + 2\ni = 0\n"
                    "while time.time() < end:\n"
                    "    side.update(ids[i % len(ids)], lambda r: dict(r, n=r.get('n', 0) + 1))\n    i += 1\n"
                    "print(i)\n")
            w = subprocess.Popen([sys.executable, "-c", code, os.path.join(ROOT, "lib")] + ids, env=self.env,
                                 stdout=subprocess.PIPE, text=True)
            reads = lost = 0
            while w.poll() is None:
                reads += 1
                if side.get(ids[10]) is None or len(side.rows(parent="L")) != 20:
                    lost += 1
            writes = int(w.stdout.read().strip() or 0)
            self.assertEqual(w.returncode, 0)
            self.assertGreater(writes, 100, "the writer must really rewrite the store while we read")
            self.assertGreater(reads, 100)
            self.assertEqual(lost, 0, "%d of %d reads lost rows during %d rewrites" % (lost, reads, writes))
        finally:
            if old is None:
                os.environ.pop("FLEET_STATE", None)
            else:
                os.environ["FLEET_STATE"] = old

    def _side(self):
        old = os.environ.get("FLEET_STATE")
        os.environ["FLEET_STATE"] = self.state
        self.addCleanup(lambda: os.environ.pop("FLEET_STATE") if old is None
                        else os.environ.__setitem__("FLEET_STATE", old))
        import fleet_side as side
        return side

    def writer(self, code, *args):
        p = subprocess.Popen([sys.executable, "-c", "import sys\nsys.path.insert(0, sys.argv[1])\n"
                              "import fleet_side as side\n" + code, os.path.join(ROOT, "lib")] + list(args),
                             env=self.env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close()))
        return p

    def test_a_reader_without_the_lock_never_finds_the_store_short(self):
        # jq in bin/fleet-desks-restart, lib/fleet_lane_view.py and others read with no lock: they must see the old
        # rows or the new rows (#1035). Truncate-then-write showed them an empty file in about 1 read in 3.
        side = self._side()
        for _ in range(20):
            side.start(parent="L", host="codex", pid=self.child.pid, bound="5m")
        w = self.writer("for i in range(3000):\n"
                        "    side.update('S%d' % (i % 20 + 1), lambda r: dict(r, n=r.get('n', 0) + 1))\n")
        reads = 0
        while w.poll() is None:
            with open(side.path()) as f:
                text = f.read()
            reads += 1
            self.assertEqual(text.count("\n"), 20, "read %d found %d rows" % (reads, text.count("\n")))
        self.assertEqual(w.wait(timeout=60), 0)
        self.assertGreater(reads, 100)
        self.assertEqual(sum(r.get("n", 0) for r in side.rows()), 3000)

    def test_two_writers_at_once_lose_no_row(self):
        side = self._side()
        code = ("for i in range(150):\n    side._flock_rw(lambda rows: (rows + [{'id': sys.argv[2] + str(i)}], None))\n")
        ws = [self.writer(code, n) for n in ("a", "b", "c")]
        for w in ws:
            self.assertEqual(w.wait(timeout=60), 0)
        self.assertEqual(len({r["id"] for r in side.rows()}), 450)

    def test_a_rewrite_keeps_the_file_mode(self):
        side = self._side()
        row = side.start(parent="L", host="codex", pid=self.child.pid, bound="5m")
        for mode in (0o640, 0o600, 0o664):
            os.chmod(side.path(), mode)
            side.update(row["id"], lambda r: dict(r, n=mode))
            self.assertEqual(os.stat(side.path()).st_mode & 0o777, mode)

    def test_a_writer_from_older_code_still_excludes_this_one(self):
        # An agent or watcher started before an update locks sides.jsonl itself, not the lock file.
        side = self._side()
        side.start(parent="L", host="codex", pid=self.child.pid, bound="5m")
        with open(side.path(), "a+") as old:
            fcntl.flock(old.fileno(), fcntl.LOCK_EX)
            w = self.writer("print('ready', flush=True)\nside.update('S1', lambda r: dict(r, n=1))\n")
            self.assertEqual(w.stdout.readline(), "ready\n")
            with self.assertRaises(subprocess.TimeoutExpired):
                w.wait(timeout=1)
        self.assertEqual(w.wait(timeout=30), 0)
        self.assertEqual(side.get("S1")["n"], 1)


if __name__ == "__main__":
    unittest.main()
