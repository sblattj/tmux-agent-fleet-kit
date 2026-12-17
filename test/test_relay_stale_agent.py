#!/usr/bin/env python3
"""A relay agent that still runs the code from before a kit update (issue #381).

`fleet relay status` says so and what to run; `fleet tick` restarts it once, between pump rounds. "Changed" is the
kit code (VERSION plus every lib .py), so a commit with no version bump counts, and an agent that recorded no code
(started by an older kit) counts as old.

Real relay server on loopback, real agents started from a throwaway COPY of the kit; an update is an edit in that copy.

  status: current says nothing, an edit with no VERSION bump says old, a missing record says old
  tick: one restart per update, then quiet; messages sent around it arrive once; a transfer in progress finishes with
        no resend round, with both agents restarted under it
  never: a held agent, a stop that lands during the restart, a relay.json or kit the new agent could not start with
  a new agent that dies is the #339 back-off's; an agent slow to finish its round is left to the next tick
  the User-Agent names the version the process was loaded with

Run: env -u FLEET_ROLE python3 -m unittest test/test_relay_stale_agent.py
"""
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_relay_agent as ra  # noqa: E402
from loopback_httpd import ThreadingServer  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402

RESTARTED = r"(?m)^RELAY restarted the relay agent on the updated kit code \(side S\d+ pid=\d+\)$"


def copy_kit(dst):
    for n in ("bin", "lib", "roles", "rules", "hooks", "deps"):
        shutil.copytree(os.path.join(ra.ROOT, n), os.path.join(dst, n), symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
    shutil.copy(os.path.join(ra.ROOT, "VERSION"), dst)
    return dst


# appended to the copied fleet_relay.py: while the file `slow` exists, a round does not end (stop signals held)
SLOW_ROUND = """
_real_pump_once = pump_once


def pump_once(*a, **k):
    p = os.path.join(os.environ["FLEET_STATE"], "slow")
    while os.path.exists(p):
        open(p + ".in", "w").close()
        time.sleep(0.05)
    return _real_pump_once(*a, **k)
"""

# appended to the copied fleet_relay_file.py: a sender started with TEST_HOLD_SENDER stops after the first report
HOLD_SENDER = """
_real_sendable = _sendable


def _sendable(meta):
    return None if meta["got"] and os.environ.get("TEST_HOLD_SENDER") else _real_sendable(meta)
"""


class StaleBase(ra.RelayAgentBase):
    AGENT_WAIT = 1  # the agents a test starts long-poll 1 s (latency only); a tick's restart keeps its own 25

    def setUp(self):
        super().setUp()
        self.kit = copy_kit(os.path.join(self.root, "kit"))
        for f in (self.a, self.b):
            f.fleet = self._runner(f)
            no_host_tick(f.env, self.root)  # #383: a full tick also reads the browser and the home

    def _runner(self, f):
        def run(*args, check=True):
            p = subprocess.run([os.path.join(self.kit, "bin", "fleet")] + list(args), env=f.env, text=True,
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=120)
            if check and p.returncode != 0:
                raise AssertionError("fleet %s -> %d\n%s%s" % (" ".join(args), p.returncode, p.stdout, p.stderr))
            return p
        return run

    def update(self, name="fleet_relay_file.py", text="\n# a local commit\n"):
        """A kit update with no VERSION bump."""
        with open(os.path.join(self.kit, "lib", name), "a") as f:
            f.write(text)

    def rstatus(self, f):
        return f.fleet("relay", "status").stdout

    def pid(self, f):
        m = re.search(r"pid=(\d+)", self.rstatus(f))
        return int(m.group(1)) if m else None

    def alive(self, f):
        return " alive " in f.fleet("relay", "ls").stdout + " "

    def tick(self, f):
        p = f.fleet("tick", check=False)
        return p.stdout + p.stderr

    def relay_lines(self, out):
        return [ln for ln in out.splitlines() if ln.startswith("RELAY ") or "relay" in ln and "WARN" in ln]

    def path(self, f, name):
        return os.path.join(f.agent_dir(), name)

    def started_in_a_slow_round(self, f):
        """Start the agent and hold it inside a pump round; returns the function that lets the round end."""
        self.update("fleet_relay.py", SLOW_ROUND)
        self.started(f)
        p = os.path.join(f.state, "slow")
        open(p, "w").close()

        def end():
            if os.path.exists(p):
                os.unlink(p)
        self.addCleanup(end)
        self.assertTrue(ra.wait_for(lambda: os.path.exists(p + ".in"), 30), "no slow round")
        return end

    def started(self, *fleets):
        for f in fleets:
            self.assert_started(f, f.start())


class TestStatus(StaleBase):
    def test_current_then_edited_with_no_version_bump(self):
        self.started(self.b)
        self.assertNotIn("old code", self.rstatus(self.b))
        self.update()
        out = self.rstatus(self.b)
        self.assertRegex(out, r"(?m)^relay agent: alive, status ok, OLD CODE$")
        self.assertRegex(out, r"(?m)^WARN .*old code.*fleet tick.*fleet relay stop, then fleet relay start")
        # issue #654: the WARN names who runs the tick and the cases where the next one does not restart it
        warn = next(ln for ln in out.splitlines() if ln.startswith("WARN "))
        for part in ("ROUTE's next fleet tick or the schedule's tick-hooks job (every 2 minutes) restarts it", "or a later one inside the restart back-off",
                     "while the agent finishes a round", "can't load the new code or confirm the pid", "--no-hooks skips it"):
            self.assertIn(part, warn)

    def test_an_agent_that_recorded_nothing_is_old(self):
        self.started(self.b)
        self.forget_code()
        self.assertIn("OLD CODE", self.rstatus(self.b))
        old = self.pid(self.b)
        self.assertRegex(self.tick(self.b), RESTARTED)
        self.assertNotEqual(self.pid(self.b), old)
        self.assertNotIn("OLD CODE", self.rstatus(self.b))

    def forget_code(self):
        """side.json as a kit from before #381 wrote it."""
        p = self.path(self.b, "side.json")
        with open(p) as f:
            doc = json.load(f)
        with open(p, "w") as f:
            json.dump({"id": doc["id"], "nonce": doc["nonce"]}, f)


class TestTick(StaleBase):
    def test_restarts_once_per_update(self):
        self.started(self.b)
        old = self.pid(self.b)
        self.assertEqual(self.relay_lines(self.tick(self.b)), [])  # control: same code, same agent
        self.assertEqual(self.pid(self.b), old)
        self.update()
        out = self.tick(self.b)
        self.assertRegex(out, RESTARTED, out)
        self.assertIn("chrome tabs: unavailable", out)  # the sandbox holds: no real browser was asked
        new = self.pid(self.b)
        self.assertNotEqual(new, old)
        self.assertTrue(ra.wait_for(lambda: self.b.status() == "ok", 30), self.b.log())
        for _ in range(2):
            self.assertEqual(self.relay_lines(self.tick(self.b)), [])
        self.assertEqual(self.pid(self.b), new)
        self.assertFalse(os.path.exists(self.path(self.b, "hold")))
        self.assertNotIn("crashed", self.b.log())

    def test_messages_around_the_restart_arrive_once_in_order(self):
        self.started(self.a, self.b)
        texts = ["m%02d %s" % (i, os.urandom(4).hex()) for i in range(12)]
        sent = []

        def feed():
            for t in texts:
                sent.append(self.a.send("ROUTE", "ROUTE@b", t).returncode)
        self.update()
        th = threading.Thread(target=feed)
        th.start()
        self.assertTrue(ra.wait_for(lambda: len(sent) >= 2, 30))
        outs = [self.tick(self.b), self.tick(self.a)]
        th.join(60)
        for out in outs:
            self.assertRegex(out, RESTARTED)
        self.assertEqual(sent, [0] * len(texts))
        self.assertTrue(ra.wait_for(lambda: self.delivered(self.b, "ROUTE", texts[-1]), 60), self.b.log())
        got = [m["text"] for m in self.b.inbox("ROUTE") if m.get("text") in texts]
        self.assertEqual(got, texts)

    def test_a_file_transfer_in_progress_finishes(self):
        self.a.wait = self.b.wait = 2  # the restarts must land before the transfer ends: keep the 2 s poll it had
        self.a.env["FLEET_RELAY_FILE_WINDOW"] = "64"
        # the old sender holds mid-file until its restart: on a busy box the file went over before that
        self.update("fleet_relay_file.py", HOLD_SENDER)
        self.a.env["TEST_HOLD_SENDER"] = "1"
        self.started(self.a, self.b)
        src = os.path.join(self.root, "big.bin")
        data = b"".join(hashlib.sha256(b"%d" % i).digest() for i in range(16 * 1024 * 1024 // 32))
        with open(src, "wb") as f:
            f.write(data)
        p = self.a.fleet("relay", "send-file", "worker-1@b", src)
        x = re.search(r"QUEUED ([0-9a-f]{32})", p.stdout).group(1)
        meta = os.path.join(self.a.state, "relay", "sending", x, "meta.json")
        self.assertTrue(ra.wait_for(lambda: (ra._lines(meta) or [{}])[0].get("got", 0) > 0, 60), self.a.log())
        self.update()
        self.assertRegex(self.tick(self.b), RESTARTED)
        self.assertEqual(ra._lines(meta)[0]["state"], "sending", "the transfer was over before the restarts")
        del self.a.env["TEST_HOLD_SENDER"]
        self.assertRegex(self.tick(self.a), RESTARTED)
        self.assertTrue(ra.wait_for(lambda: ra._lines(meta)[0]["state"] in ("delivered", "failed"), 150),
                        "%s\n%s" % (self.a.log(), self.b.log()))
        m = ra._lines(meta)[0]
        self.assertEqual((m["state"], m["rounds"]), ("delivered", 0), m)
        with open(os.path.join(self.b.state, "relay", "files", "a", x, "big.bin"), "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(data).hexdigest())


class TestIdentity(StaleBase):
    """Issue #494: pids get reused, so a saved pid alone never ends the agent."""

    def row(self):
        """The agent's row in sides.jsonl, as it is now."""
        with open(self.path(self.b, "side.json")) as f:
            sid = json.load(f)["id"]
        return [r for r in ra._lines(os.path.join(self.b.state, "sides.jsonl")) if r["id"] == sid][0]

    def edit_row(self, **kv):
        """Change the agent's row in sides.jsonl (a None removes the key); returns the row as it was."""
        with open(self.path(self.b, "side.json")) as f:
            sid = json.load(f)["id"]
        p = os.path.join(self.b.state, "sides.jsonl")
        rows = ra._lines(p)
        was = [dict(r) for r in rows if r["id"] == sid][0]
        for r in rows:
            if r["id"] == sid:
                r.update(kv)
                for k in [k for k in kv if kv[k] is None]:
                    del r[k]
        with open(p, "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))
        return was

    def other(self):
        """A process that is not the agent: its start differs from the agent's saved pidStart, so the two share only
        the pid once edit_row gives it. A start has 1 s resolution on macOS: one spawned in the agent's second is
        ended and spawned again. The start is read the way lib reads it (fleet_acp_host.proc_start)."""
        import fleet_acp_host as host
        agent = self.row().get("pidStart")
        end = time.monotonic() + 10
        while True:
            p = subprocess.Popen(["sleep", "120"], start_new_session=True)
            start = host.proc_start(p.pid)
            if start is not None and start != agent:
                break
            p.kill()
            p.wait()
            self.assertLess(time.monotonic(), end, "every spawn started with the agent (%r)" % agent)
            time.sleep(0.05)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_an_agent_from_before_the_start_was_saved_is_still_replaced_and_stopped(self):
        self.started(self.b)
        old = self.pid(self.b)
        self.edit_row(pidStart=None)
        self.update()
        self.assertRegex(self.tick(self.b), RESTARTED)
        self.assertNotEqual(self.pid(self.b), old)
        self.edit_row(pidStart=None)
        self.assertIn("OK stopped the relay agent", self.b.fleet("relay", "stop").stdout)
        self.assertFalse(self.alive(self.b))

    def test_stop_and_tick_leave_another_process_alone(self):
        self.started(self.b)
        other = self.other()
        was = self.edit_row(pid=other.pid)
        try:
            self.assertIn("OK the relay agent is not running", self.b.fleet("relay", "stop").stdout)
            self.assertIsNone(other.poll(), "the stop ended a process that is not the agent")
            self.edit_row(pidStart=None, supervisorPid=None)
            p = self.b.fleet("relay", "stop", check=False)
            self.assertIsNone(other.poll(), "the stop ended a process by its saved pid alone")
            self.assertEqual(p.returncode, 1, p.stdout)
            self.assertIn("can't confirm that pid %d is still the relay agent" % other.pid, p.stderr)
            os.unlink(self.path(self.b, "hold"))
            self.update()
            out = self.tick(self.b)
            self.assertIsNone(other.poll(), "tick ended a process by its saved pid alone")
            self.assertIn("WARN relay agent has old code, and pid %d can't be confirmed" % other.pid, out)
        finally:
            self.edit_row(**was)


class TestNever(StaleBase):
    def test_a_hold_is_kept(self):
        self.started(self.b)
        old = self.pid(self.b)
        self.update()
        with open(self.path(self.b, "hold"), "w") as f:
            f.write("held\n")
        self.assertEqual(self.relay_lines(self.tick(self.b)), [])
        self.assertEqual(self.pid(self.b), old)
        self.assertTrue(os.path.exists(self.path(self.b, "hold")))

    def test_a_stop_during_the_restart_wins(self):
        end_round = self.started_in_a_slow_round(self.b)  # the agent can't exit yet: tick waits for it
        self.update()
        try:
            t = self._bg("tick")
            self.assertTrue(ra.wait_for(lambda: self._tick_locked(), 30), "tick never began a restart")
            s = self._bg("relay", "stop")
            self.assertTrue(ra.wait_for(lambda: os.path.exists(self.path(self.b, "hold")), 30))
        finally:
            end_round()
        out = t.communicate(timeout=90)[0]
        s.communicate(timeout=90)
        self.assertNotIn("RELAY restarted", out)
        self.assertFalse(self.alive(self.b))
        self.assertTrue(os.path.exists(self.path(self.b, "hold")))
        self.assertEqual(self.relay_lines(self.tick(self.b)), [])
        self.assertFalse(self.alive(self.b))

    def _bg(self, *args):
        return subprocess.Popen([os.path.join(self.kit, "bin", "fleet")] + list(args), env=self.b.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

    def _tick_locked(self):
        import fcntl
        try:
            with open(self.path(self.b, "change.lock")) as f:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError:
                    return True
        except OSError:
            pass
        return False

    def test_a_kit_or_config_the_new_agent_cannot_start_with_keeps_the_old_one(self):
        self.started(self.b)
        old = self.pid(self.b)
        cfg = os.path.join(self.b.state, "relay.json")
        with open(cfg) as f:
            good = f.read()
        self.update()
        with open(cfg, "w") as f:
            f.write("{")
        self.assertIn("WARN relay agent has old code", self.tick(self.b))
        self.assertTrue(self.alive(self.b))
        with open(cfg, "w") as f:
            f.write(good)
        self.update(text="\ndef half_written(\n")
        self.assertIn("WARN relay agent has old code", self.tick(self.b))
        self.assertTrue(self.alive(self.b))
        self.assertEqual(self.pid(self.b), old)


    def test_no_lane_to_run_the_new_agent_under_keeps_the_old_one(self):
        self.started(self.b)
        old = self.pid(self.b)
        self.update()
        with open(os.path.join(self.b.state, "roster.json"), "w") as f:
            json.dump({"worker-1": {"cli": "claude", "status": "live", "mode": "prompt", "session": "s-b-1"}}, f)
        self.b.env["FLEET_NAME"] = "gone"
        self.assertIn("no lane in the roster", self.tick(self.b))
        self.assertTrue(self.alive(self.b))
        self.assertEqual(self.pid(self.b), old)


class TestBackoff(StaleBase):
    def test_a_new_agent_that_dies_backs_off(self):
        self.started(self.b)
        p = os.path.join(self.kit, "lib", "fleet_relay_agent.py")
        with open(p) as f:
            src = f.read()
        with open(p, "w") as f:
            f.write(src.replace("def run_main(argv):\n", "def run_main(argv):\n    return 1\n", 1))
        self.assertRegex(self.tick(self.b), RESTARTED)
        self.assertTrue(ra.wait_for(lambda: not self.alive(self.b), 20))
        self.assertEqual(self.relay_lines(self.tick(self.b)), [])  # inside the 1m wait
        with open(self.path(self.b, "restarts.json")) as f:
            self.assertEqual(json.load(f)["n"], 1)

    def test_no_stale_restart_inside_the_wait_of_the_last_restart(self):
        self.started(self.b)
        old = self.pid(self.b)
        self.update()
        with open(self.path(self.b, "restarts.json"), "w") as f:
            json.dump({"n": 3, "at": time.time() - 100}, f)  # 4m wait
        self.assertEqual(self.relay_lines(self.tick(self.b)), [])
        self.assertEqual(self.pid(self.b), old)
        with open(self.path(self.b, "restarts.json"), "w") as f:
            json.dump({"n": 3, "at": time.time() - 241}, f)
        self.assertRegex(self.tick(self.b), RESTARTED)

    def test_an_agent_slow_to_finish_is_left_to_the_next_tick(self):
        end_round = self.started_in_a_slow_round(self.b)
        old = self.pid(self.b)
        self.update()
        self.b.env["FLEET_RELAY_STOP_WAIT_S"] = "1"
        out = self.tick(self.b)
        self.assertEqual(self.pid(self.b), old)
        self.assertTrue(self.alive(self.b))
        end_round()
        self.assertIn("RELAY the relay agent has old code and is still finishing a round", out)
        self.assertTrue(ra.wait_for(lambda: not self.alive(self.b), 20))
        self.assertIn("RELAY restarted the relay agent", self.tick(self.b))
        self.assertTrue(ra.wait_for(lambda: self.b.status() == "ok", 30), self.b.log())
        self.assertNotIn("OLD CODE", self.rstatus(self.b))


class TestUserAgent(StaleBase):
    def test_names_the_version_the_process_loaded(self):
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append(self.headers.get("User-Agent"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
        srv = ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with open(os.path.join(self.kit, "VERSION"), "w") as f:
            f.write("1.0.0\n")
        code = ("import sys, fleet_relay_agent as a\n"
                "c = a.HttpRelayClient(sys.argv[1], 'x'); c.roster()\n"
                "open(sys.argv[2], 'w').write('2.0.0\\n'); c.roster()\n")
        subprocess.run([sys.executable, "-c", code, "http://127.0.0.1:%d" % srv.server_address[1],
                        os.path.join(self.kit, "VERSION")], check=True, timeout=60,
                       env=dict(self.b.env, PYTHONPATH=os.path.join(self.kit, "lib")))
        self.assertEqual(seen, ["tafk-relay/1.0.0"] * 2)


if __name__ == "__main__":
    unittest.main()
