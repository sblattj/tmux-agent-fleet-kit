#!/usr/bin/env python3
"""Issue #119: asks sat unread in DECIDE's inbox because its pane never gets typed keys (#34) and nothing else woke it.

Pins the two fixes in lib/fleet_mesh.py:
- the doorbell: `fleet_mesh.py rewake` (a SessionStart and Stop hook with asyncRewake in roles/decide.claude.json)
  exits 2 with a reminder when an ask needs a wake, never for self-sent or natively delivered lines, re-arms quietly
  before its hook timeout, hands over to a newer waiter, and fails open (exit 0) on any error;
- the alarm: unread asks older than FLEET_DECIDE_UNREAD_MIN minutes are a `WARN unread` line (fleet tick) and one
  DECIDE-UNREAD message to ROUTE per oldest ask, also from the detached unread-watch that deliver starts.
Each positive check has a control. No tmux, no Claude: the live wake is proven by hand (CHANGELOG v0.19.1).
"""
import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from no_host_tick import no_host_tick  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
LIFE = os.path.join(ROOT, "bin", "fleet-lifecycle")

spec = importlib.util.spec_from_file_location("fleet_mesh", MESH)
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)


def ts(ago):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="doorbell-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "inbox"))
        self.env = {"FLEET_STATE": self.state, "FLEET_WAKE_SPAWN": "0", "FLEET_REWAKE_POLL": "0.05",
                    "FLEET_REWAKE_MAX": "1", "FLEET_NATIVE_GRACE": "120", "FLEET_ROUTE": "ROUTE",
                    "FLEET_TMUX_SOCKET": "doorbell-none-%d" % os.getpid(), "CLAUDECODE": "",
                    "CLAUDE_CODE_ENTRYPOINT": "cli"}
        self._saved = {k: os.environ.get(k) for k in list(self.env) + ["FLEET_DECIDE_UNREAD_MIN", "FLEET_NAME"]}
        os.environ.update(self.env)
        os.environ.pop("FLEET_DECIDE_UNREAD_MIN", None)
        os.environ.pop("FLEET_NAME", None)
        self.roster({"DECIDE": {"name": "DECIDE", "cli": "claude", "role": "decide", "status": "live"},
                     "ROUTE": {"name": "ROUTE", "cli": "claude", "role": "route", "status": "live"}})
        self.n = 0

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def roster(self, r):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(r, f)

    def put(self, to, frm, text, ago=0, **extra):
        self.n += 1
        rec = {"id": "m%d" % self.n, "at": ts(ago), "from": frm, "to": to, "text": text}
        rec.update(extra)
        with open(os.path.join(self.state, "inbox", "%s.jsonl" % to), "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec["id"]

    def lines(self, to):
        try:
            with open(os.path.join(self.state, "inbox", "%s.jsonl" % to)) as f:
                return [json.loads(x) for x in f if x.strip()]
        except OSError:
            return []

    def read_all(self, to):
        mesh.read_inbox(to)

    def cli(self, *args, env=None, stdin="{}"):
        e = dict(os.environ)
        e.update(env or {})
        return subprocess.run([sys.executable, MESH] + list(args), input=stdin, capture_output=True, text=True,
                              env=e, timeout=30)


class Doorbell(Base):
    def test_an_ask_wakes_with_a_reminder_and_no_keys(self):
        self.put("DECIDE", "WATCH", "TASK-CANDIDATE acme/widget#7 look at the retry")
        code, text = mesh.rewake("DECIDE")
        self.assertEqual(code, 2)
        self.assertIn("DECIDE has 1 unread inbox message(s), latest from WATCH", text)
        self.assertIn("peer_inbox", text)

    def test_woken_lines_do_not_wake_again_and_the_waiter_rearms_quietly(self):
        self.put("DECIDE", "WATCH", "FYI one")
        code, text = mesh.rewake("DECIDE")
        self.assertEqual(code, 2)
        seen = {"transcript_path": os.path.join(self.tmp, "session.jsonl")}  # issue #971: the wake reached the model
        with open(seen["transcript_path"], "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": text}}) + "\n")
        t0 = time.time()
        code, text = mesh.rewake("DECIDE", seen)  # same unread line, already rung for: waits, then the quiet re-arm
        self.assertEqual(code, 2)
        self.assertIn("re-arm", text)
        self.assertGreaterEqual(time.time() - t0, 0.9)
        self.put("DECIDE", "WATCH", "FYI two")  # control: a new line rings again at once
        code, text = mesh.rewake("DECIDE")
        self.assertIn("1 unread", text)

    def test_self_sent_and_native_lines_never_ring(self):
        self.put("DECIDE", "DECIDE", "[decision Q1 from DECIDE] mirrored")
        self.put("DECIDE", "WATCH", "native copy", via="native")
        mid = self.put("DECIDE", "lane-a", "[decision Q2 from lane-a] x", native="pending")
        with open(os.path.join(self.state, "inbox", "DECIDE.native"), "w") as f:
            f.write(mid + "\n")
        code, text = mesh.rewake("DECIDE")
        self.assertIn("re-arm", text)  # nothing needed a wake
        self.assertEqual(mesh._rewake_lines("DECIDE")[0], 0)

    def test_native_pending_waits_out_the_grace_then_rings(self):
        os.environ["FLEET_NATIVE_GRACE"] = "2.5"
        os.environ["FLEET_REWAKE_MAX"] = "8"
        self.put("DECIDE", "lane-a", "[decision Q3 from lane-a] y", native="pending")
        self.assertTrue(mesh._rewake_lines("DECIDE")[1], "control: inside the grace the line waits")
        code, text = mesh.rewake("DECIDE")
        self.assertEqual(code, 2)
        self.assertIn("latest from lane-a", text)

    def test_headless_runs_get_no_waiter(self):
        # claude -p with the decide role file hung until killed: the SessionStart waiter held the run open
        self.put("DECIDE", "WATCH", "FYI headless")
        t0 = time.time()
        p = self.cli("rewake", "DECIDE", env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli", "FLEET_REWAKE_MAX": "20"})
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertLess(time.time() - t0, 5)
        p = self.cli("rewake", "DECIDE", env={"CLAUDE_CODE_ENTRYPOINT": "cli"})  # control: interactive rings
        self.assertEqual(p.returncode, 2)
        self.assertIn("1 unread", p.stderr)

    def test_a_newer_waiter_takes_over(self):
        os.environ["FLEET_REWAKE_MAX"] = "30"
        p = subprocess.Popen([sys.executable, MESH, "rewake", "DECIDE"], stdin=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        p.stdin.close()
        pidf = os.path.join(self.state, "wake", "DECIDE.rewake.pid")
        end = time.time() + 10
        while time.time() < end and not (os.path.exists(pidf) and open(pidf).read().strip() == str(p.pid)):
            time.sleep(0.05)
        self.assertEqual(open(pidf).read().strip(), str(p.pid))
        with open(pidf, "w") as f:
            f.write("1\n")
        self.assertEqual(p.wait(timeout=10), 0)
        self.assertEqual(p.stderr.read(), "")

    def test_fails_open(self):
        p = self.cli("rewake", env={"FLEET_NAME": ""})
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        bad = os.path.join(self.tmp, "afile")
        open(bad, "w").close()
        p = self.cli("rewake", "DECIDE", env={"FLEET_STATE": bad})
        self.assertEqual(p.returncode, 0, p.stderr)  # exit 0: Claude Code shows nothing and starts no turn
        p = self.cli("rewake", "../x")
        self.assertEqual(p.returncode, 0)
        self.put("DECIDE", "WATCH", "FYI")  # control: a good state rings through the CLI
        p = self.cli("rewake", "DECIDE")
        self.assertEqual(p.returncode, 2)
        self.assertIn("[fleet] DECIDE has 1 unread", p.stderr)


class RoleFile(Base):
    def hooks(self):
        with open(os.path.join(ROOT, "roles", "decide.claude.json")) as f:
            d = json.load(f)
        return {ev: [h for m in d["hooks"].get(ev, []) for h in m["hooks"] if "rewake" in h["command"]]
                for ev in ("SessionStart", "Stop")}

    def test_decide_runs_the_doorbell_on_session_start_and_stop(self):
        for ev, hs in self.hooks().items():
            self.assertEqual(len(hs), 1, ev)
            self.assertIs(hs[0].get("asyncRewake"), True, ev)
            self.assertGreater(hs[0]["timeout"], mesh.REWAKE_MAX, ev)  # a timed-out hook dies silently

    def test_only_decide_has_it(self):
        for f in os.listdir(os.path.join(ROOT, "roles")):
            if f.endswith(".claude.json") and f != "decide.claude.json":
                self.assertNotIn("rewake", open(os.path.join(ROOT, "roles", f)).read(), f)

    def test_hook_command_under_sh(self):
        cmd = self.hooks()["Stop"][0]["command"]
        env = {k: v for k, v in os.environ.items() if k != "FLEET_MESH"}
        p = subprocess.run(["sh", "-c", cmd], input="{}", capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual((p.returncode, p.stderr), (0, ""), "FLEET_MESH unset must be silent")
        self.put("DECIDE", "WATCH", "TASK-CANDIDATE x")
        env.update({"FLEET_MESH": MESH, "FLEET_NAME": "DECIDE"})
        p = subprocess.run(["sh", "-c", cmd], input="{}", capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 2)
        self.assertIn("DECIDE has 1 unread", p.stderr)


class Alarm(Base):
    def test_stale_after_the_limit_with_a_configurable_default(self):
        self.put("DECIDE", "WATCH", "TASK-CANDIDATE old", ago=11 * 60)
        st = mesh.stale_unread("DECIDE")
        self.assertEqual(st[0], 1)
        self.assertIn("WARN unread: DECIDE has 1 unread ask(s), oldest 11m (from WATCH); over "
                      "FLEET_DECIDE_UNREAD_MIN=10", mesh.unread_line("DECIDE", st))
        os.environ["FLEET_DECIDE_UNREAD_MIN"] = "20"  # control: a higher limit, not stale
        self.assertIsNone(mesh.stale_unread("DECIDE"))

    def test_young_self_sent_native_and_read_lines_are_not_stale(self):
        self.put("DECIDE", "WATCH", "young", ago=60)
        self.put("DECIDE", "DECIDE", "self", ago=3600)
        self.assertIsNone(mesh.stale_unread("DECIDE"))  # oldest ask is the young one
        self.put("DECIDE", "WATCH", "native", ago=3600, via="native")
        self.assertIsNone(mesh.stale_unread("DECIDE"))
        self.put("DECIDE", "WATCH", "old", ago=3600)
        self.assertIsNotNone(mesh.stale_unread("DECIDE"))
        self.read_all("DECIDE")
        self.assertIsNone(mesh.stale_unread("DECIDE"), "after peer_inbox nothing is unread")

    def test_route_hears_once_per_oldest_ask(self):
        self.put("DECIDE", "WATCH", "ask one", ago=900)
        self.assertTrue(mesh.alert_unread("DECIDE"))
        self.assertIsNone(mesh.alert_unread("DECIDE"))  # same oldest: no second line
        got = [r for r in self.lines("ROUTE") if r["text"].startswith("DECIDE-UNREAD ")]
        self.assertEqual(len(got), 1)
        self.assertIn("DECIDE has 1 unread ask(s), oldest 15m (from WATCH)", got[0]["text"])
        self.assertEqual(got[0]["from"], "fleet")
        self.read_all("DECIDE")
        self.put("DECIDE", "WATCH", "ask two", ago=700)  # a new backlog: a new alert
        self.assertTrue(mesh.alert_unread("DECIDE"))
        self.assertEqual(len([r for r in self.lines("ROUTE") if r["text"].startswith("DECIDE-UNREAD ")]), 2)

    def test_no_alert_under_the_limit(self):
        self.put("DECIDE", "WATCH", "fresh", ago=30)
        self.assertIsNone(mesh.alert_unread("DECIDE"))
        self.assertEqual(self.lines("ROUTE"), [])

    def test_unread_watch_waits_for_the_limit_then_alerts(self):
        os.environ["FLEET_DECIDE_UNREAD_MIN"] = str(3.0 / 60)  # 3 seconds (timestamps have 1 s resolution)
        os.environ["FLEET_UNREAD_POLL"] = "0.2"
        self.put("DECIDE", "WATCH", "ask")
        t0 = time.time()
        self.assertEqual(mesh.unread_watch("DECIDE"), "alerted")
        self.assertGreaterEqual(time.time() - t0, 1.5)  # control: it waited for the limit, not alerted at once
        self.assertEqual(mesh.unread_watch("DECIDE"), "already alerted")
        self.read_all("DECIDE")
        self.assertEqual(mesh.unread_watch("DECIDE"), "nothing unread")

    def test_deliver_to_decide_starts_the_watch_and_to_others_does_not(self):
        os.environ["FLEET_WAKE_SPAWN"] = "1"
        os.environ["FLEET_DECIDE_UNREAD_MIN"] = str(1.0 / 60)
        os.environ["FLEET_UNREAD_POLL"] = "0.2"
        mesh.deliver("WATCH", "DECIDE", "TASK-CANDIDATE acme/widget#7")
        end = time.time() + 15
        while time.time() < end and not any(r["text"].startswith("DECIDE-UNREAD") for r in self.lines("ROUTE")):
            time.sleep(0.2)
        self.assertTrue(any(r["text"].startswith("DECIDE-UNREAD DECIDE has 1") for r in self.lines("ROUTE")))
        n = len(self.lines("ROUTE"))
        mesh.deliver("WATCH", "ROUTE", "hello")  # control: ROUTE is typed to, no unread-watch for it
        time.sleep(1.5)
        self.assertFalse([r for r in self.lines("ROUTE")[n:] if r["text"].startswith("ROUTE-")])
        self.assertFalse(os.path.exists(os.path.join(self.state, "wake", "ROUTE.unread.lock")))

    def test_unread_tick_cli_and_fleet_tick_line(self):
        self.put("DECIDE", "WATCH", "ask", ago=1200)
        p = self.cli("unread-tick")
        self.assertEqual(p.returncode, 0)
        self.assertIn("WARN unread: DECIDE has 1 unread ask(s), oldest 20m", p.stdout)
        self.roster({"DECIDE": {"name": "DECIDE", "cli": "claude", "role": "decide", "status": "parked"},
                     "ROUTE": {"name": "ROUTE", "cli": "claude", "role": "route", "status": "live"}})
        self.assertEqual(self.cli("unread-tick").stdout, "", "control: a parked desk is not alarmed")
        self.roster({"DECIDE": {"name": "DECIDE", "cli": "claude", "role": "decide", "status": "live"},
                     "ROUTE": {"name": "ROUTE", "cli": "claude", "role": "route", "status": "live"}})
        e = no_host_tick(dict(os.environ, FLEET_TICK_NO_MESH_SCAN="1", FLEET_TMUX_SESSION="nx"), self.tmp)  # #383
        p = subprocess.run(["bash", LIFE, "tick"], capture_output=True, text=True, env=e, timeout=60)
        self.assertIn("WARN unread: DECIDE has 1 unread ask(s), oldest 20m (from WATCH)", p.stdout, p.stderr)
        e["FLEET_TICK_NO_UNREAD"] = "1"
        p = subprocess.run(["bash", LIFE, "tick"], capture_output=True, text=True, env=e, timeout=60)
        self.assertNotIn("WARN unread", p.stdout)


if __name__ == "__main__":
    unittest.main()
