"""Issue #642: `fleet overnight [--until TIME] [--json]` lists what will do work before --until, read-only.

Fixture state only (decoy roles.toml, roster, goal files, desks-off, table, schedule, probes, a Claude transcript for
fleet burn), a private tmux socket with no server (so every pane reads as down) and temp homes. The no-writes test
hashes the whole temp tree before and after a text and a --json run. OVERNIGHT_TEST_KIT runs another tree (the red run
against main). Run: python3 -m unittest test/test_overnight.py
"""
import datetime as dt
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from no_host_tick import no_host_tick  # noqa: E402

KIT = os.environ.get("OVERNIGHT_TEST_KIT") or os.path.dirname(HERE)
NOW = float(int(time.time()) // 60 * 60)


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tree(root):
    """{relative path: sha256} for every file, plus every directory, so a new empty dir counts as a write."""
    out = {}
    for d, dirs, files in os.walk(root):
        for n in dirs:
            out[os.path.relpath(os.path.join(d, n), root) + "/"] = "dir"
        for n in files:
            p = os.path.join(d, n)
            with open(p, "rb") as f:
                out[os.path.relpath(p, root)] = hashlib.sha256(f.read()).hexdigest()
    return out


class Fixture(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-overnight-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        j = lambda *p: os.path.join(self.dir, *p)  # noqa: E731
        self.state, self.cfg, self.claude = j("state"), j("cfg"), j("claude")
        for d in (self.state, self.cfg, self.claude, j("codex"), j("kiro"), j("agy"), j("goals")):
            os.makedirs(d)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "CODEX_", "KIRO_", "TMUX", "CLAUDE_"))}
        self.env = no_host_tick(env, self.dir)  # HOME, the browser, the host's CLI homes: all the test's own
        self.home = self.env["HOME"]
        self.env.update(FLEET_STATE=self.state, FLEET_CONFIG_DIR=self.cfg, FLEET_ROLES_FILE=j("cfg", "roles.toml"),
                        FLEET_CLAUDE_HOME=self.claude, CODEX_HOME=j("codex"), KIRO_HOME=j("kiro"),
                        FLEET_AGY_HOME=j("agy"), FLEET_TMUX_SOCKET="ovn-%d" % os.getpid(), FLEET_TMUX_SESSION="ovn",
                        FLEET_NOW=str(NOW))
        self.build()

    def put(self, rel, value, root=None):
        p = os.path.join(root or self.state, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(value if isinstance(value, str) else json.dumps(value) + "\n")
        return p

    def build(self):
        self.put("roles.toml", 'night_desks = ["OUTBOX", "INBOX"]\n\n[idle_park]\nauth = "40m"\ninbox = "2h"\n',
                 root=self.cfg)
        g_wait = self.put("goals/lane-wait.json", {
            "goal": "decoy", "phases": [{"id": "P1", "title": "x"}], "gates": {"G1": "x"}, "done": [],
            "openCalls": [{"id": "Q71", "status": "open", "q": "decoy call"},
                          {"id": "R2", "status": "open", "on": "ROUTE", "reason": "PUBLISH GO"},
                          {"id": "A3", "status": "answered"}]}, root=self.dir)
        g_free = self.put("goals/lane-free.json", {"goal": "decoy", "phases": [], "done": [], "openCalls": []},
                          root=self.dir)
        roster = {
            "ROUTE": {"name": "ROUTE", "role": "route", "cli": "claude", "status": "live", "pane": "%901"},
            "DECIDE": {"name": "DECIDE", "role": "decide", "cli": "claude", "status": "live", "pane": "%902"},
            "AUTH": {"name": "AUTH", "role": "auth", "cli": "claude", "status": "parked", "pane": "%903"},
            "OUTBOX": {"name": "OUTBOX", "role": "outbox", "cli": "claude", "status": "live", "pane": "%904"},
            "ovn-wait": {"name": "ovn-wait", "role": "worker", "cli": "claude", "status": "live", "pane": "%905",
                         "session_id": "11111111-1111-1111-1111-111111111111", "goalFile": g_wait},
            "ovn-free": {"name": "ovn-free", "role": "worker", "cli": "codex", "status": "parked", "pane": "%906",
                         "goalFile": g_free},
            "ovn-nogoal": {"name": "ovn-nogoal", "role": "worker", "cli": "kiro", "status": "live", "pane": "%907"},
            # a live OpenCode lane with no session id yet: a plain tick looks it up (fleet opencode-sid, a roster write)
            "ovn-oc": {"name": "ovn-oc", "role": "worker", "cli": "opencode", "status": "live", "pane": "%908",
                       "port": 1, "sidSince": NOW - 60, "dir": self.dir},
        }
        self.put("roster.json", roster)
        self.put("desks-off.json", {"INBOX": {"by": "human", "at": iso(NOW - 600), "why": "decoy"}})
        # table: one time item inside the window, one after it, one on an event, one tabled call
        self.put("table/T" + "a" * 32 + ".json", {"id": "T" + "a" * 32, "kind": "work", "owner": "ovn-wait",
                                                   "state": "tabled", "title": "soon decoy", "reason": "r",
                                                   "trigger": {"kind": "time", "ref": iso(NOW + 1800)}})
        self.put("table/T" + "b" * 32 + ".json", {"id": "T" + "b" * 32, "kind": "work", "owner": "ovn-wait",
                                                   "state": "tabled", "title": "late decoy", "reason": "r",
                                                   "trigger": {"kind": "time", "ref": iso(NOW + 5 * 86400)}})
        self.put("table/T" + "c" * 32 + ".json", {"id": "T" + "c" * 32, "kind": "work", "owner": "ovn-free",
                                                   "state": "tabled", "title": "event decoy", "reason": "r",
                                                   "trigger": {"kind": "goal-done", "ref": "ovn-wait"}})
        self.put("table/T" + "d" * 32 + ".json", {"id": "T" + "d" * 32, "kind": "work", "owner": "ovn-free",
                                                   "state": "returned", "title": "gone decoy", "reason": "r",
                                                   "trigger": {"kind": "time", "ref": iso(NOW + 60)}})
        self.put("decisions.jsonl", json.dumps({"id": "Q80", "question": "tabled decoy call", "status": "tabled",
                                                "asker": "ovn-wait", "options": [],
                                                "table": {"kind": "call", "owner": "ovn-wait",
                                                          "trigger": {"kind": "time", "ref": iso(NOW + 3600)}}}) + "\n")
        # schedule: decisions ran 60 s ago, every 180 s; pr-new never ran
        self.put("schedule/decisions.json", {"startedAt": NOW - 60, "endedAt": NOW - 50, "result": "ok", "fails": 0})
        self.put("schedule/learn.json", {"startedAt": NOW - 100, "result": "fail", "fails": 2})
        # probes: one due inside the window, one nuked
        self.put("decide/probes.json", {"targets": [{"target": "acme/widget", "what": "decoy", "everySec": 3600},
                                                    {"target": "acme/gone", "what": "decoy"}]})
        self.put("decide/probes-nuked.json", {"acme/gone": {"at": iso(NOW - 60)}})
        self.put("decide/probes.jsonl", json.dumps({"id": "P1", "target": "acme/widget", "lane": "probe-p1", "status": "done",
                                                    "startedAt": iso(NOW - 1800)}) + "\n")
        # fleet burn: one Claude message for ovn-wait 10 minutes ago
        sid = roster["ovn-wait"]["session_id"]
        msg = {"type": "assistant", "timestamp": iso(NOW - 600), "uuid": "u1", "sessionId": sid,
               "message": {"id": "m1", "model": "claude-x", "content": [{"type": "text", "text": "x"}],
                           "usage": {"input_tokens": 1200, "cache_creation_input_tokens": 300,
                                     "cache_read_input_tokens": 9000, "output_tokens": 500}}}
        p = self.put(os.path.join("projects", "-w", sid + ".jsonl"), json.dumps(msg) + "\n", root=self.claude)
        os.utime(p, (NOW - 600, NOW - 600))

    def run_fleet(self, *args, env=None):
        p = subprocess.run([os.path.join(KIT, "bin", "fleet"), "overnight"] + list(args), cwd=self.dir,
                           env=dict(self.env, **(env or {})), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=180)
        return p.returncode, p.stdout, p.stderr

    def report(self, *args):
        rc, out, err = self.run_fleet("--json", *args)
        self.assertEqual(rc, 0, "rc=%d\n%s\n%s" % (rc, out, err))
        return json.loads(out)


class TestOvernight(Fixture):
    def test_until_defaults_to_next_0800_local(self):
        d = self.report()
        at = dt.datetime.fromtimestamp(dt.datetime.fromisoformat(d["until"].replace("Z", "+00:00")).timestamp())
        self.assertEqual((at.hour, at.minute), (8, 0))
        span = at.timestamp() - NOW
        self.assertTrue(0 < span <= 86400, span)

    def test_until_forms(self):
        self.assertEqual(self.report("--until", "2h")["until"], iso(NOW + 7200))
        self.assertEqual(self.report("--until", iso(NOW + 900))["until"], iso(NOW + 900))
        at = dt.datetime.fromtimestamp(dt.datetime.fromisoformat(
            self.report("--until", "06:30")["until"].replace("Z", "+00:00")).timestamp())
        self.assertEqual((at.hour, at.minute), (6, 30))
        for bad in ("2030-01-05T07:00:00", "tomorrow", iso(NOW - 60), "0h"):
            rc, _, err = self.run_fleet("--until", bad)
            self.assertEqual(rc, 2, bad)
            self.assertIn("FAIL", err, bad)

    def test_desks_state_idle_park_and_night_desks(self):
        d = {r["name"]: r for r in self.report()["desks"]}
        self.assertEqual(d["AUTH"]["state"], "parked")
        self.assertEqual(d["AUTH"]["idlePark"], "40m")
        self.assertEqual(d["AUTH"]["idleParkSecs"], 2400)
        self.assertEqual(d["INBOX"]["state"], "off")
        self.assertEqual(d["INBOX"]["offBy"], "human")
        self.assertEqual(d["INBOX"]["idlePark"], "2h")
        self.assertEqual(d["ROUTE"]["state"], "down")  # no tmux server: the pane is not alive
        self.assertTrue(d["OUTBOX"]["nightDesk"] and d["INBOX"]["nightDesk"])
        self.assertFalse(d["ROUTE"]["nightDesk"])

    def test_night_dry_run_plan(self):
        n = self.report()["night"]
        self.assertFalse(n["on"])
        w = n["wouldOn"]
        self.assertEqual(w["source"], "roles.toml night_desks")
        kept = {x["name"]: x["why"] for x in w["desksKept"]}
        self.assertIn("already off", kept["INBOX"])
        self.assertIn("already down", kept["OUTBOX"])
        self.assertEqual(w["desksOff"], [])

    def test_night_already_on(self):
        self.put("night.json", {"on": True, "since": iso(NOW - 3600), "by": "human", "desks": ["OUTBOX"],
                                "lanes": ["ovn-wait"]})
        n = self.report()["night"]
        self.assertTrue(n["on"])
        self.assertIsNone(n["wouldOn"])
        self.assertEqual(n["lanesParked"], ["ovn-wait"])
        self.assertIn("already on", n["why"])

    def test_lanes_goal_waits_and_tick(self):
        lanes = {r["name"]: r for r in self.report()["lanes"]}
        self.assertEqual(set(lanes), {"ovn-wait", "ovn-free", "ovn-nogoal", "ovn-oc"})
        self.assertEqual([(q["id"], q["on"]) for q in lanes["ovn-wait"]["waitsOn"]], [("Q71", "DECIDE"), ("R2", "ROUTE")])
        self.assertEqual(lanes["ovn-free"]["waitsOn"], [])
        self.assertIsNone(lanes["ovn-nogoal"]["waitsOn"])
        self.assertTrue(all(r["action"] for r in lanes.values()), lanes)  # every row carries tick's action
        self.assertEqual(lanes["ovn-free"]["status"], "parked")

    def test_table_window(self):
        rows = {r["id"]: r for r in self.report("--until", "4h")["table"]}
        self.assertEqual(rows["T" + "a" * 32]["returns"], "before until")
        self.assertEqual(rows["T" + "b" * 32]["returns"], "after until")
        self.assertEqual(rows["T" + "c" * 32]["returns"], "on event")
        self.assertEqual(rows["T" + "c" * 32]["trigger"], "goal-done:ovn-wait")
        self.assertNotIn("T" + "d" * 32, rows)  # returned already
        self.assertEqual(rows["Q80"]["returns"], "before until")
        self.assertEqual(rows["Q80"]["at"], iso(NOW + 3600))

    def test_timers(self):
        t = self.report("--until", "1h")["timers"]
        jobs = {j["job"]: j for j in t["schedule"]["jobs"]}
        self.assertFalse(t["schedule"]["running"])
        self.assertEqual(jobs["decisions"]["everySec"], 180)
        self.assertEqual(jobs["decisions"]["lastStart"], iso(NOW - 60))
        self.assertEqual(jobs["learn"]["fails"], 2)
        self.assertIn("watch.json", jobs["pr-poll"]["skip"])
        self.assertEqual(jobs["pr-new"]["command"], "fleet pr-loop find-new")
        self.assertEqual(jobs["decisions"]["runsBefore"], 0)  # the schedule is not running
        p = {x["target"]: x for x in t["probes"]["targets"]}
        self.assertEqual(p["acme/widget"]["nextDue"], iso(NOW + 1800))
        self.assertTrue(p["acme/widget"]["dueBefore"])
        self.assertEqual(p["acme/gone"]["state"], "nuked")
        self.assertFalse(p["acme/gone"]["dueBefore"])

    def test_timers_while_the_schedule_runs(self):
        import fcntl
        lock = open(os.path.join(self.state, "schedule", "run.lock"), "w")
        self.addCleanup(lock.close)
        lock.write(json.dumps({"pid": os.getpid()}))
        lock.flush()
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        before = tree(self.dir)
        t = self.report("--until", "1h")["timers"]["schedule"]
        self.assertEqual(tree(self.dir), before)
        self.assertTrue(t["running"], t)
        jobs = {j["job"]: j for j in t["jobs"]}
        # decisions: last start 60 s ago, every 180 s: next in 120 s, then every 180 s up to 3600 s
        self.assertEqual(jobs["decisions"]["nextRun"], iso(NOW + 120))
        self.assertEqual(jobs["decisions"]["runsBefore"], (3600 - 120) // 180 + 1)
        self.assertEqual(jobs["pr-new"]["nextRun"], iso(NOW))  # never ran: due now
        self.assertEqual(jobs["pr-new"]["runsBefore"], 3600 // 900 + 1)
        self.assertEqual(jobs["pr-poll"]["runsBefore"], 0)

    def test_tokens_from_burn_null_stays_unknown(self):
        rows = {r["name"]: r for r in self.report()["tokens"]["rows"]}
        self.assertEqual(rows["ovn-wait"]["h24"], {"in": 1200, "cacheWrite": 300, "cacheRead": 9000, "out": 500})
        self.assertIsNone(rows["ovn-nogoal"]["h24"])  # kiro: fleet can't read its usage, so unknown, not 0
        rc, out, _ = self.run_fleet()
        line = [ln for ln in out.splitlines() if ln.strip().startswith("ovn-nogoal") and "unknown" in ln]
        self.assertTrue(line, out)

    def test_text_sections(self):
        rc, out, err = self.run_fleet("--until", "4h")
        self.assertEqual(rc, 0, err)
        for want in ("desks (", "night mode: off", "fleet night on would (roles.toml night_desks):",
                     "turn WATCH, LEARN and LISTEN auto off; every model stays as it is", "ovn-wait",
                     "Q71 on DECIDE, R2 on ROUTE", "table: 3 item(s) may return, 1 after until",
                     "timers: schedule not running", "probe acme/widget", "tokens (", "box agents:"):
            self.assertIn(want, out)

    def test_no_writes(self):
        before = tree(self.dir)
        for args in ((), ("--json",), ("--until", "3h")):
            rc, out, err = self.run_fleet(*args)
            self.assertEqual(rc, 0, err)
        after = tree(self.dir)
        self.assertEqual(sorted(set(after) ^ set(before)), [], "files added or removed")
        self.assertEqual([k for k in before if before[k] != after[k]], [], "files changed")

    def test_tick_runs_without_its_writing_passes(self):
        """A plain `fleet tick --json` calls `fleet opencode-sid` for ovn-oc; the one overnight runs must not."""
        rec = os.path.join(tempfile.mkdtemp(prefix="fleet-overnight-bin-"))
        self.addCleanup(shutil.rmtree, rec, True)
        stub = os.path.join(rec, "fleet")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\necho "$*" >> "%s/calls"\n' % rec)
        os.chmod(stub, 0o755)
        p = subprocess.run([os.path.join(KIT, "bin", "fleet-lifecycle"), "tick", "--json", "--no-hooks"],
                           env=dict(self.env, FLEET_BIN=stub), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(rec, "calls")) as f:
            self.assertIn("opencode-sid ovn-oc", f.read())  # control: the plain tick does call it
        os.remove(os.path.join(rec, "calls"))
        rc, _, err = self.run_fleet("--json", env={"FLEET_BIN": stub})
        self.assertEqual(rc, 0, err)
        self.assertFalse(os.path.exists(os.path.join(rec, "calls")), "fleet overnight's tick called fleet")

    def test_no_writes_on_empty_state(self):
        shutil.rmtree(self.state)
        os.makedirs(self.state)
        before = tree(self.dir)
        rc, out, err = self.run_fleet("--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(tree(self.dir), before)
        d = json.loads(out)
        self.assertEqual(d["lanes"], [])
        self.assertIn("never started", d["timers"]["schedule"]["why"])


class TestAgentsSection(Fixture):
    """The box agents section calls list_agents(now, until) from lib/fleet_overnight_agents.py (a sibling part)."""

    def load(self):
        sys.path.insert(0, os.path.join(KIT, "lib"))
        self.addCleanup(sys.path.remove, os.path.join(KIT, "lib"))
        os.environ["FLEET_STATE"] = self.state
        self.addCleanup(os.environ.pop, "FLEET_STATE", None)
        import fleet_overnight
        return fleet_overnight

    def test_real_module_end_to_end(self):
        """The CLI imports the real lib/fleet_overnight_agents.py and calls it; HOME is the test's own."""
        agents = os.path.join(self.home, "Library", "LaunchAgents")
        os.makedirs(agents)
        with open(os.path.join(agents, "com.example.ovn-decoy.plist"), "w") as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
                    '<key>Label</key><string>com.example.ovn-decoy</string>'
                    '<key>StartInterval</key><integer>600</integer></dict></plist>\n')
        a = self.report("--until", "1h")["agents"]
        self.assertTrue(a["available"], a)
        for row in a["agents"]:
            self.assertEqual(set(row), {"label", "source", "schedule", "next_fire", "last_exit", "state"})
        if sys.platform == "darwin":
            got = {r["label"]: r for r in a["agents"]}
            self.assertEqual(got["com.example.ovn-decoy"]["schedule"], "every 600s")
            fire = dt.datetime.fromisoformat(got["com.example.ovn-decoy"]["next_fire"].replace("Z", "+00:00"))
            self.assertIsNotNone(fire.utcoffset())
            self.assertAlmostEqual(fire.timestamp(), NOW + 600, delta=1)
        rc, out, _ = self.run_fleet("--until", "1h")
        self.assertNotIn("box agents: not available", out)

    def test_missing_module_says_not_available(self):
        ov = self.load()
        saved = sys.modules.get("fleet_overnight_agents")
        sys.modules["fleet_overnight_agents"] = None  # import raises ImportError
        try:
            a = ov.section_agents(NOW, NOW + 3600)
        finally:
            if saved is None:
                sys.modules.pop("fleet_overnight_agents", None)
            else:
                sys.modules["fleet_overnight_agents"] = saved
        self.assertEqual(a, {"available": False, "why": "not available", "agents": []})
        d = {"at": iso(NOW), "until": iso(NOW + 3600), "untilLocal": "x", "tick": True, "desks": [],
             "desksSource": "kit", "night": {"on": False, "wouldOn": None, "why": None}, "lanes": [], "table": [],
             "timers": {"schedule": {"running": False, "why": None, "jobs": []}, "probes": {"why": None, "targets": []}},
             "tokens": {"why": None, "rows": []}, "agents": a}
        self.assertIn("box agents: not available", ov.show(d))

    def test_stub_module_rows(self):
        ov = self.load()
        seen = []
        stub = types.ModuleType("fleet_overnight_agents")

        def list_agents(now, until):
            seen.append((now, until))
            return [{"label": "com.example.nightly", "source": "launchd", "schedule": "daily 02:00",
                     "next_fire": iso(NOW + 600), "last_exit": 0, "state": "waiting", "extra": "dropped"},
                    {"label": "backup.timer", "source": "systemd", "schedule": "hourly", "next_fire": None,
                     "last_exit": None, "state": "inactive"}]
        stub.list_agents = list_agents
        saved = sys.modules.get("fleet_overnight_agents")
        sys.modules["fleet_overnight_agents"] = stub
        try:
            a = ov.section_agents(NOW, NOW + 3600)
        finally:
            if saved is None:
                sys.modules.pop("fleet_overnight_agents", None)
            else:
                sys.modules["fleet_overnight_agents"] = saved
        self.assertEqual([(a.timestamp(), b.timestamp()) for a, b in seen], [(NOW, NOW + 3600)])
        self.assertTrue(all(a.tzinfo and b.tzinfo for a, b in seen))  # its contract: aware datetimes
        self.assertTrue(a["available"])
        self.assertEqual([x["label"] for x in a["agents"]], ["com.example.nightly", "backup.timer"])
        self.assertNotIn("extra", a["agents"][0])
        self.assertIsNone(a["agents"][1]["last_exit"])

    def test_failing_module_is_reported_not_raised(self):
        ov = self.load()
        stub = types.ModuleType("fleet_overnight_agents")
        stub.list_agents = lambda now, until: 1 / 0
        saved = sys.modules.get("fleet_overnight_agents")
        sys.modules["fleet_overnight_agents"] = stub
        try:
            a = ov.section_agents(NOW, NOW + 3600)
        finally:
            if saved is None:
                sys.modules.pop("fleet_overnight_agents", None)
            else:
                sys.modules["fleet_overnight_agents"] = saved
        self.assertFalse(a["available"])
        self.assertIn("list_agents failed", a["why"])


if __name__ == "__main__":
    unittest.main()
