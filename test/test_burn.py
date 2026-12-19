"""Issue #415: `fleet burn`, a fast read-only report of token use per lane and desk, with a labelled estimate of what is
left. Every expected number here is a hand count over made-up transcripts (acme/widget only), in a mktemp home.

Run: python3 -m unittest test/test_burn.py
"""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
NOW = 1796126400  # 2026-12-01T12:00:00Z
SECRET = "PURPLE-WALRUS-TEXT"  # stands in for message text: it must never be printed


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def k(i=0, cw=0, cr=0, o=0):
    return {"in": i, "cacheWrite": cw, "cacheRead": cr, "out": o}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-burn-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = os.path.join(self.dir, "state")
        self.claude = os.path.join(self.dir, "claude")
        self.codex = os.path.join(self.dir, "codex")
        for d in (self.state, self.claude, self.codex):
            os.makedirs(d)
        self.roster = {}

    # ---- fixtures

    def lane(self, name, sid, role="worker", cli="claude", status="live", **kw):
        self.roster[name] = dict({"name": name, "session_id": sid, "role": role, "cli": cli, "status": status,
                                  "at": iso(NOW - 7200)}, **kw)

    def write(self, path, recs, ago=0):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for r in recs:
                f.write(json.dumps(r, separators=(",", ":")) + "\n")
        os.utime(path, (NOW - ago, NOW - ago))
        return path

    def claude_file(self, sid, recs, ago=0, helper=None):
        p = os.path.join(self.claude, "projects", "-w", sid)
        p = os.path.join(p, "subagents", helper + ".jsonl") if helper else p + ".jsonl"
        return self.write(p, recs, ago)

    @staticmethod
    def msg(mid, ago, i=0, cw=0, cr=0, o=0, **kw):
        return dict({"type": "assistant", "timestamp": iso(NOW - ago), "uuid": "u-%s-%s" % (mid, o), "message": {
            "id": mid, "model": "claude-x", "content": [{"type": "text", "text": SECRET}],
            "usage": {"input_tokens": i, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
                      "output_tokens": o}}}, **kw)

    @staticmethod
    def user(uid, ago, text=SECRET, origin=None, **kw):
        r = dict({"type": "user", "uuid": uid, "timestamp": iso(NOW - ago), "message": {"role": "user", "content": text}}, **kw)
        if origin:
            r["origin"] = {"kind": origin}
        return r

    @staticmethod
    def named(name):
        return {"type": "agent-name", "agentName": name}

    def session(self, sid, status):
        p = os.path.join(self.claude, "sessions", sid + ".json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump({"sessionId": sid, "pid": os.getpid(), "status": status, "statusUpdatedAt": NOW * 1000}, f)

    # ---- run

    def env(self):
        e = {a: b for a, b in os.environ.items() if not a.startswith(("FLEET_", "CLAUDE_", "ANTHROPIC_", "XDG_"))
             and a not in ("KIRO_HOME", "CODEX_HOME")}  # issue #658: the caller's proxy or homes never leak in
        e.update({"HOME": self.dir, "FLEET_STATE": self.state, "FLEET_CLAUDE_HOME": self.claude, "CODEX_HOME": self.codex,
                  "FLEET_OPENCODE_DATA": os.path.join(self.dir, "opencode"), "KIRO_HOME": os.path.join(self.dir, "kiro"),
                  "FLEET_ROLES_FILE": os.path.join(self.dir, "roles.toml"), "FLEET_TMUX_SOCKET": "burn-test-none",
                  "FLEET_BURN_NOW": iso(NOW), "TZ": "UTC", "PYTHONDONTWRITEBYTECODE": "1"})
        return e

    def run_burn(self, *args):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        p = subprocess.run([FLEET, "burn"] + list(args), env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def burn(self):
        d = json.loads(self.run_burn("--json"))
        self.rows = {r["name"]: r for r in d["lanes"] + d["desks"]}
        return d


class Counting(Base):
    def test_one_message_on_several_lines_counts_once(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [self.msg("m1", 600, 2, 100, 1000, 5), self.msg("m1", 599, 2, 100, 1000, 40),
                                self.msg("m1", 598, 2, 100, 1000, 40), self.msg("m2", 300, 3, 10, 1100, 7)])
        self.burn()
        self.assertEqual(self.rows["widget"]["h1"], k(5, 110, 2100, 47))
        self.assertEqual(self.rows["widget"]["total"], k(5, 110, 2100, 47))

    def test_advisor_call_inside_a_message_counts(self):
        """The top-level usage is the sum of the `message` iterations only; an advisor call is a model call beside it."""
        self.lane("widget", "s1")
        m = self.msg("m1", 60, 4, 30, 300, 9)
        it = [("message", 2, 10, 100, 4), ("advisor_message", 5000, 0, 0, 800), ("message", 2, 20, 200, 5)]
        m["message"]["usage"]["iterations"] = [
            {"type": t, "input_tokens": i, "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr,
             "output_tokens": o} for t, i, cw, cr, o in it]
        self.claude_file("s1", [m, m])
        self.burn()
        self.assertEqual(self.rows["widget"]["h1"], k(5004, 30, 300, 809))

    def test_window_edges(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [self.msg("old", 90000, 1, 1, 1, 1), self.msg("day", 7200, 10, 10, 10, 10),
                                self.msg("edge", 3601, 100, 0, 0, 0), self.msg("hour", 3599, 1000, 0, 0, 0)])
        self.burn()
        r = self.rows["widget"]
        self.assertEqual((r["h1"], r["h24"], r["total"]), (k(1000), k(1110, 10, 10, 10), k(1111, 11, 11, 11)))

    def test_copied_session_counts_once_for_the_first_lane(self):
        self.lane("first", "s1")
        self.lane("second", "s2")
        m = [self.msg("m1", 5000, 1, 10, 100, 1), self.msg("m2", 4000, 2, 20, 200, 2)]
        self.claude_file("s2", m + [self.msg("m30", 60, 4, 40, 400, 4)])
        self.claude_file("s1", m, ago=4000)
        d = self.burn()
        self.assertEqual(self.rows["first"]["h24"], k(3, 30, 300, 3))
        self.assertEqual(self.rows["second"]["h24"], k(4, 40, 400, 4))
        self.assertEqual(d["totals"]["h24"], k(7, 70, 700, 7))

    def test_helpers_count_toward_their_lane(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [self.msg("m1", 60, 1, 1, 1, 1)])
        self.claude_file("s1", [self.msg("h1", 50, 10, 20, 30, 40, isSidechain=True)], helper="agent-a")
        self.claude_file("s1", [self.msg("h2", 50, 5, 5, 5, 5, isSidechain=True)], helper="workflows/w1/agent-b")
        self.burn()
        self.assertEqual(self.rows["widget"]["h1"], k(16, 26, 36, 46))
        self.assertEqual(self.rows["widget"]["helpers24"], k(15, 25, 35, 45))

    def test_changed_session_id(self):
        """The roster holds only the newest id; the older sessions carry the lane's name, also one from days ago."""
        self.lane("widget", "s3")
        self.claude_file("s1", [self.named("widget"), self.msg("m1", 300000, 1000)], ago=300000)
        self.claude_file("s2", [self.named("widget"), self.msg("m2", 7200, 100)], ago=7200)
        self.claude_file("s3", [self.named("widget"), self.msg("m30", 60, 10)])
        self.burn()
        r = self.rows["widget"]
        self.assertEqual((r["h1"], r["h24"], r["total"], r["sessions"]), (k(10), k(110), k(1110), 3))

    def test_sessions_outside_the_fleet_keep_the_total_whole(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [self.msg("m1", 60, 1)])
        self.claude_file("s9", [self.msg("m9", 60, 7)])
        d = self.burn()
        self.assertEqual((d["other"]["h1"], d["other"]["sessions"], d["totals"]["h1"]), (k(7), 1, k(8)))


class Unknown(Base):
    def test_no_usage_is_unknown_not_zero(self):
        self.lane("kiro-lane", "x1", cli="kiro")
        self.lane("oc-lane", "x2", cli="opencode")
        self.lane("gone", "x3")
        self.burn()
        for n in ("kiro-lane", "oc-lane", "gone"):
            r = self.rows[n]
            self.assertEqual((r["h1"], r["h24"], r["total"]), (None, None, None), n)
            self.assertTrue(r["why"], n)
            self.assertIsNone(r["estimate"]["tokens"], n)
        for ln in self.run_burn().splitlines():
            if ln.startswith(("kiro-lane", "oc-lane", "gone")):
                self.assertIn("unknown", ln)
                self.assertNotRegex(ln, r"\s0\s")

    def test_empty_home(self):
        self.assertIn("no lanes", self.run_burn().lower())


class Codex(Base):
    def count(self, ago, i, cached, o, pct=None):
        p = {"type": "token_count", "info": {"total_token_usage": {"input_tokens": i, "cached_input_tokens": cached,
                                                                  "output_tokens": o}}}
        if pct is not None:
            p["rate_limits"] = {"primary": {"used_percent": pct, "window_minutes": 10080, "resets_at": NOW + 86400}}
        return {"timestamp": iso(NOW - ago), "type": "event_msg", "payload": p}

    def rollout(self, sid, recs, parent=None):
        meta = {"type": "session_meta", "timestamp": iso(NOW - 9000), "payload": {"id": sid}}
        if parent:
            meta["payload"]["parent_thread_id"] = parent
        self.write(os.path.join(self.codex, "sessions", "2026", "12", "01", "rollout-x-%s.jsonl" % sid), [meta] + recs)

    def test_running_totals_split_by_window_and_kind(self):
        self.lane("cx", "c1", cli="codex")
        self.rollout("c1", [self.count(7200, 100, 40, 10), self.count(7100, 100, 40, 10), self.count(600, 300, 190, 25)])
        self.rollout("c2", [self.count(300, 50, 0, 5)], parent="c1")
        self.burn()
        r = self.rows["cx"]
        self.assertEqual(r["h1"], k(50 + 50, 0, 150, 20))
        self.assertEqual(r["total"], k(110 + 50, 0, 190, 30))
        self.assertEqual(r["helpers24"], k(50, 0, 0, 5))

    def test_account_share_and_pace(self):
        self.lane("cx", "c1", cli="codex")
        self.rollout("c1", [self.count(36000, 1, 0, 1, pct=40.0), self.count(0, 2, 0, 2, pct=60.0)])
        a = self.burn()["account"]["codex"]
        self.assertEqual(a["usedPercent"], 60.0)
        self.assertEqual(a["atReset"], 108.0)  # 2 points an hour for the 24 hours left
        self.assertFalse(a["lasts"])


class Account(Base):
    def test_claude_unknown_without_a_file(self):
        self.assertIsNone(self.burn()["account"]["claude"]["usedPercent"])

    def test_claude_from_a_saved_status_line(self):
        with open(os.path.join(self.state, "claude-limits.json"), "w") as f:
            json.dump({"rate_limits": {"seven_day": {"used_percentage": 30, "resets_at": NOW + 302400}}}, f)
        os.utime(f.name, (NOW, NOW))
        a = self.burn()["account"]["claude"]
        self.assertEqual((a["usedPercent"], a["atReset"], a["lasts"]), (30.0, 60.0, True))


class Desks(Base):
    def test_what_wakes_a_desk(self):
        self.lane("INBOX", "d1", role="inbox")
        os.makedirs(os.path.join(self.state, "inbox"))
        self.write(os.path.join(self.state, "inbox", "INBOX.jsonl"), [
            {"id": "1", "at": iso(NOW - 7201), "from": "ROUTE", "to": "INBOX", "text": "WAKE (kit default wake cron:15m): go"},
            {"id": "2", "at": iso(NOW - 5001), "from": "ROUTE", "to": "INBOX", "text": SECRET}])
        ptr = "[fleet] message from ROUTE: run peer_inbox to read it"
        tool = self.user("u6", 900)
        tool["message"]["content"] = [{"type": "tool_result", "content": SECRET}]
        self.claude_file("d1", [
            self.user("u1", 7200, ptr, "human"), self.msg("m1", 7190, 1),
            self.user("u2", 5000, ptr, "human"), self.msg("m2", 4990, 1),
            self.user("u3", 4000, origin="peer", isMeta=True), self.user("u4", 3000, origin="task-notification"),
            self.user("u5", 1000, origin="human"), tool, self.user("u7", 800, turnOrigin="scheduled", isMeta=True),
            self.user("u8", 700, isMeta=True), self.user("u5", 1000, origin="human"), self.msg("m30", 600, 1)])
        self.session("d1", "idle")
        self.burn()
        r = self.rows["INBOX"]
        self.assertEqual(r["wakes24"], {"timer": 2, "message": 2, "feed": 1, "human": 1})
        self.assertEqual((r["state"], r["activeHours24"]), ("idle", 2))  # 7190 and 4990 s ago are the same hour
        # issue #689: the last usage event's time, for view 1's sort (m30, 600 s ago)
        self.assertEqual(r["lastAt"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 600)))


class State(Base):
    def test_working_idle_parked_and_helper(self):
        for n, s, st in (("a", "s1", "busy"), ("b", "s2", "idle"), ("c", "s3", "idle"), ("d", "s4", "dialog")):
            self.lane(n, s)
            self.session(s, st)
            self.claude_file(s, [self.msg("m" + s, 1800, 1)])
        self.claude_file("s3", [self.msg("h", 30, 1)], helper="agent-a")
        self.lane("e", "s5", status="parked")
        self.claude_file("s5", [self.msg("m50", 1800, 1)])
        self.burn()
        self.assertEqual({n: self.rows[n]["state"] for n in "abcde"},
                         {"a": "working", "b": "idle", "c": "working", "d": "waiting", "e": "parked"})


class Estimate(Base):
    def goal(self, done, phases=4, created=5000):
        p = os.path.join(self.dir, "g.json")
        with open(p, "w") as f:
            json.dump({"createdAt": iso(NOW - created), "phases": [{"id": "P%d" % i} for i in range(1, phases + 1)],
                       "done": [{"phase": "P%d" % i} for i in range(1, done + 1)]}, f)
        return p

    def test_from_goal_phases(self):
        self.lane("widget", "s1", goalFile=self.goal(1))
        self.claude_file("s1", [self.msg("before", 6000, 999), self.msg("m1", 600, 10, 20, 300, 4)])
        self.burn()
        e = self.rows["widget"]["estimate"]
        self.assertEqual(e["tokens"], k(30, 60, 900, 12))
        self.assertIn("1 of 4 phases", e["basis"])
        self.assertIn("estimate", self.run_burn().lower())

    def timed_goal(self, created, done_agos, phases=4):
        """done_agos: seconds ago each of P1, P2, ... was closed in done[] (#685)."""
        p = os.path.join(self.dir, "g.json")
        with open(p, "w") as f:
            json.dump({"createdAt": iso(NOW - created), "phases": [{"id": "P%d" % i} for i in range(1, phases + 1)],
                       "done": [{"phase": "P%d" % (i + 1), "at": iso(NOW - a)} for i, a in enumerate(done_agos)]}, f)
        return p

    def test_open_phase_past_the_average_is_not_billed_as_done_cost(self):
        # the DECIDE example (#685): P1 28.8k, P2 8.8k out, the open P3 186.8k so far, 4 phases
        self.lane("widget", "s1", goalFile=self.timed_goal(9000, [7000, 5000]))
        self.claude_file("s1", [self.msg("p1", 8000, 10, 0, 0, 28800), self.msg("p2", 6000, 10, 0, 0, 8800),
                                self.msg("p3", 3000, 10, 0, 0, 186800)])
        self.burn()
        e = self.rows["widget"]["estimate"]
        # 18.8k per done phase, times the one phase not started; the open one is already past it: nothing more
        self.assertEqual(e["tokens"], k(10, 0, 0, 18800))
        self.assertIn("2 of 4 phases done", e["basis"])
        self.assertIn("past the average", e["basis"])

    def test_open_phase_under_the_average_adds_what_it_still_has_to_go(self):
        self.lane("widget", "s1", goalFile=self.timed_goal(9000, [7000, 5000]))
        self.claude_file("s1", [self.msg("p1", 8000, 10, 0, 0, 28800), self.msg("p2", 6000, 10, 0, 0, 8800),
                                self.msg("p3", 3000, 4, 0, 0, 2800)])
        self.burn()
        e = self.rows["widget"]["estimate"]
        # 18.8k for P4, plus 18.8k - 2.8k for the open P3
        self.assertEqual(e["tokens"], k(16, 0, 0, 34800))
        self.assertNotIn("past the average", e["basis"])

    def test_three_of_four_with_a_fresh_open_phase_keeps_its_figure(self):
        self.lane("widget", "s1", goalFile=self.timed_goal(9000, [7000, 5000, 3000]))
        self.claude_file("s1", [self.msg("p1", 8000, 0, 0, 0, 10000), self.msg("p2", 6000, 0, 0, 0, 10400),
                                self.msg("p3", 4000, 0, 0, 0, 10000)])
        self.burn()
        e = self.rows["widget"]["estimate"]
        self.assertEqual(e["tokens"], k(0, 0, 0, 10133))  # 30.4k / 3, as before
        self.assertIn("3 of 4 phases done", e["basis"])
        self.assertNotIn("past the average", e["basis"])

    def test_a_done_phase_with_no_time_keeps_the_old_basis(self):
        p = self.timed_goal(9000, [7000, 5000])
        with open(p) as f:
            d = json.load(f)
        d["done"].append({"phase": "P3"})
        with open(p, "w") as f:
            json.dump(d, f)
        self.lane("widget", "s1", goalFile=p)
        self.claude_file("s1", [self.msg("p1", 8000, 0, 0, 0, 100), self.msg("p2", 6000, 0, 0, 0, 200),
                                self.msg("p3", 3000, 0, 0, 0, 300)])
        self.burn()
        e = self.rows["widget"]["estimate"]
        self.assertEqual(e["tokens"], k(0, 0, 0, 200))  # 600 since createdAt * 1 / 3: P3's time is unknown
        self.assertNotIn("past the average", e["basis"])

    def test_no_use_before_the_last_done_time_keeps_the_old_basis(self):
        self.lane("widget", "s1", goalFile=self.timed_goal(9000, [7000, 5000]))
        self.claude_file("s1", [self.msg("p3", 3000, 0, 0, 0, 300)])
        self.burn()
        e = self.rows["widget"]["estimate"]
        self.assertEqual(e["tokens"], k(0, 0, 0, 300))  # a 0 average would project nothing: 300 * 2 / 2
        self.assertNotIn("past the average", e["basis"])

    def test_timed_goal_with_no_phase_done_or_every_phase_done(self):
        self.lane("widget", "s1", goalFile=self.timed_goal(9000, []))
        self.claude_file("s1", [self.msg("p1", 8000, 0, 0, 0, 10000)])
        self.burn()
        e = self.rows["widget"]["estimate"]
        self.assertIsNone(e["tokens"])
        self.assertTrue(e["basis"].startswith("no phase done yet"), e["basis"])
        self.lane("widget", "s1", goalFile=self.timed_goal(9000, [7000, 6000, 5000, 4000]))
        self.burn()
        e = self.rows["widget"]["estimate"]
        self.assertIsNone(e["tokens"])
        self.assertIn("all 4 phases are done", e["basis"])

    def test_from_finished_lanes_then_unknown(self):
        self.lane("widget", "s0", goalFile=self.goal(0))
        self.claude_file("s0", [self.msg("m0", 60, 10, 10, 10, 10)])
        for i in range(1, 5):
            self.lane("f%d" % i, "f%d" % i, status="parked", goalState="achieved")
            self.claude_file("f%d" % i, [self.msg("f%d" % i, 600, 10 + i, 10 + i, 10 + i, 10 + i)])
        self.burn()
        self.assertIsNone(self.rows["widget"]["estimate"]["tokens"])
        self.lane("f5", "f5", status="parked", goalState="achieved")
        self.claude_file("f5", [self.msg("f5", 600, 110, 110, 110, 110)])
        self.burn()
        e = self.rows["widget"]["estimate"]
        self.assertEqual(e["tokens"], k(3, 3, 3, 3))
        self.assertIn("5 finished lanes", e["basis"])


class SideRuns(Base):
    def test_side_runs_count_toward_the_parent(self):
        self.lane("widget", "s1")
        self.claude_file("s1", [self.msg("m1", 60, 1)])
        self.claude_file("sx", [self.msg("x1", 60, 5, 5, 5, 5)])
        base = {"parent": "widget", "status": "done", "startedAt": iso(NOW - 900), "endedAt": iso(NOW - 800)}
        self.write(os.path.join(self.state, "sides.jsonl"), [
            dict(base, id="S1", host="claude", sessionId="sx"),
            dict(base, id="S2", host="agy", tokensIn=100, tokensOut=9),
            dict(base, id="S3", host="agy", tokensIn=None, tokensOut=None),
            dict(base, id="S4", host="relay", tokensIn=None, tokensOut=None),
            dict(base, id="S5", host="agy", tokensIn=7, tokensOut=7, startedAt=iso(NOW - 200000), endedAt=iso(NOW - 190000))])
        self.burn()
        r = self.rows["widget"]
        self.assertEqual(r["h1"], k(6, 5, 5, 5))
        self.assertEqual(r["sides24"], {"runs": 2, "in": 100, "out": 9, "unknown": 1})


class Safe(Base):
    def snap(self):
        out = {}
        for d, _, fs in os.walk(self.dir):
            out[d] = None
            for f in fs:
                p = os.path.join(d, f)
                with open(p, "rb") as fh:
                    out[p] = (hashlib.sha1(fh.read()).hexdigest(), os.stat(p).st_mtime_ns)
        return out

    def test_prints_no_text_and_changes_nothing(self):
        self.lane("widget", "s1")
        self.lane("WATCH", "s2", role="watch")
        for s in ("s1", "s2"):
            self.claude_file(s, [self.user("u" + s, 70, origin="human"), self.msg("m" + s, 60, 1, 2, 3, 4)])
        with open(self.claude_file("s3", [self.msg("m30", 60, 1)]), "a") as f:
            f.write('{"type":"assistant","usage" broken ' + SECRET + "\n")
        self.run_burn()
        before = self.snap()
        for a in ((), ("--json",), ("--all",)):
            p = subprocess.run([FLEET, "burn"] + list(a), env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               universal_newlines=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stdout)
            self.assertNotIn(SECRET, p.stdout)
            self.assertNotIn("$", p.stdout)
        self.assertEqual(self.snap(), before)

    def test_fast_on_150_transcripts(self):
        pad = "x" * 4000
        for i in range(150):
            self.claude_file("s%d" % i, [r for j in range(150) for r in (
                self.msg("m%d-%d" % (i, j), 60 + j, 1), {"type": "attachment", "text": pad})])
            self.lane("l%d" % i, "s%d" % i)
        t = time.time()
        d = self.burn()
        self.assertEqual(d["totals"]["h24"], k(150 * 150))
        self.assertLess(time.time() - t, 15)  # about 1 s alone; the bound leaves room for a busy parallel run



class TokenReports(Base):
    count = Codex.count
    rollout = Codex.rollout

    def cli(self, *args, data=None, rc=0):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        p = subprocess.run([FLEET, "burn", *args], env=self.env(), input=data, capture_output=True,
                           text=True, timeout=10)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        self.assertNotIn(SECRET, p.stdout + p.stderr)
        return p.stdout if rc == 0 else p.stderr

    def fixture(self):
        self.lane("widget", "s1", status="parked")
        self.lane("WATCH", "s2", role="watch", cli="codex")
        self.lane("opaque", "s3", cli="kiro")
        self.claude_file("s1", [self.msg("m1", 90000, 5, 2, 300, 20),
                                self.msg("m1", 89999, 5, 2, 300, 20),
                                self.msg("m2", 600, 1, 0, 10, 3),
                                self.msg("future", -1, 99, 99, 99, 99)])
        self.claude_file("s1", [self.msg("helper", 1000, 2, 1, 5, 9)], helper="made-up")
        self.rollout("s2", [self.count(108000, 100, 25, 16), self.count(3600, 110, 28, 24)])
        relay = {"self": {"name": "demo"}, "relay": {"kind": "test"}}
        with open(os.path.join(self.state, "relay.json"), "w") as f:
            json.dump(relay, f)

    def test_hourly_uses_utc_and_counts_old_usage_without_copy_or_future(self):
        self.fixture()
        d = json.loads(self.cli("hourly", "--since", "26h", "--json"))
        self.assertEqual((d["fleet"], d["range"]), ("demo", {
            "since": "2026-11-30T10:00:00Z", "until": "2026-12-01T12:00:00Z"}))
        self.assertEqual(len(d["hours"]), 26)
        self.assertEqual(d["hours"][1]["observed"], k(5, 2, 300, 20))
        self.assertEqual(d["hours"][2]["observed"], k())
        self.assertEqual(d["hours"][-1]["observed"], k(10, 1, 18, 20))
        self.assertEqual(d["observed"], k(15, 3, 318, 40))
        self.assertIn("kiro", d["coverage"]["unreadableClis"])
        self.assertIsNone(d["coverage"]["complete"])

    def test_top_ranks_lanes_desks_and_helpers_and_keeps_unknown_separate(self):
        self.fixture()
        d = json.loads(self.cli("top", "--since", "26h", "--json"))
        self.assertEqual(d["observed"], k(15, 3, 318, 40))
        self.assertEqual([(r["kind"], r["name"], r["tokens"]) for r in d["users"]], [
            ("lane", "widget", k(6, 2, 310, 23)),
            ("helpers", "widget", k(2, 1, 5, 9)),
            ("desk", "WATCH", k(7, 0, 3, 8)),
            ("lane", "opaque", None),
        ])
        self.assertIn("Unknown usage: 1 lane", self.cli("top", "--since", "26h"))

    def test_empty_usage_is_unknown_and_invalid_ranges_have_help(self):
        d = json.loads(self.cli("hourly", "--json"))
        self.assertIsNone(d["observed"])
        self.assertIsNone(d["hours"][0]["observed"])
        self.assertIn("--help", self.cli("top", "--since", "banana", rc=2))
        self.assertIn("--help", self.cli("hourly", "--since", "2026-12-02T12:00:00Z", rc=2))

    def test_weekly_records_numeric_history_and_estimates_from_two_readings(self):
        reset = "2026-12-02T12:00:00Z"
        for at, used in (("2026-12-01T02:00:00Z", 40), ("2026-12-01T12:00:00Z", 60)):
            record = {"at": at, "resetsAt": reset, "usedPercent": used, "text": SECRET}
            self.cli("weekly", "record", "--account", "sample", data=json.dumps(record))
        path = os.path.join(self.state, "burn-weekly.jsonl")
        with open(path) as f:
            saved = f.read()
        self.assertNotIn(SECRET, saved)
        self.assertEqual(len(saved.splitlines()), 2)
        d = json.loads(self.cli("weekly", "--json"))
        self.assertEqual(d["accounts"]["sample"]["remainingPercent"], 40)
        self.assertEqual([r["remainingPercent"] for r in d["accounts"]["sample"]["history"]], [60, 40])
        self.assertEqual(d["accounts"]["sample"]["estimate"]["runOutAt"], "2026-12-02T08:00:00Z")
        self.assertEqual(d["accounts"]["sample"]["estimate"]["status"], "runs_out_before_reset")
        self.assertIsNone(d["accounts"]["claude"]["remainingPercent"])
        self.assertIsNone(d["accounts"]["codex"]["remainingPercent"])
        self.assertIn("estimate", self.cli("weekly").lower())
        with open(path) as f:
            self.assertEqual(f.read(), saved)  # a report does not write samples

    def test_codex_weekly_history_includes_previous_reset_and_real_zero(self):
        self.lane("widget", "s1", cli="codex")
        old = self.count(90000, 2, 1, 1, pct=100)
        old["payload"]["rate_limits"]["primary"]["resets_at"] = NOW - 86400
        self.rollout("s1", [old, self.count(0, 3, 1, 2, pct=0)])
        a = json.loads(self.cli("weekly", "--json"))["accounts"]["codex"]
        self.assertEqual(a["remainingPercent"], 100)
        self.assertEqual([r["remainingPercent"] for r in a["history"]], [0, 100])
        self.assertIsNone(a["estimate"]["runOutAt"])


    def test_chosen_partial_hours_use_a_half_open_range(self):
        self.claude_file("s1", [self.msg("before", 2701, o=50), self.msg("start", 2700, o=3),
                                self.msg("inside", 1801, o=5), self.msg("end", 1800, o=50)])
        d = json.loads(self.cli("hourly", "--since", "2026-12-01T11:15:00Z",
                                "--until", "2026-12-01T11:30:00Z", "--json"))
        self.assertEqual(d["hours"], [{"hour": "2026-12-01T11:00:00Z", "observed": k(o=8)}])
        self.assertIsNone(d["fleet"])

    def test_weekly_reads_external_source_and_keeps_expired_share_unknown(self):
        source = self.write(os.path.join(self.dir, "provider.jsonl"), [
            {"account": "retired", "at": iso(NOW - 7200), "usedPercent": 55, "resetsAt": iso(NOW - 3600)},
            {"account": "sample", "at": iso(NOW - 7200), "usedPercent": 10, "resetsAt": iso(NOW + 7200)},
            {"account": "sample", "at": iso(NOW - 3600), "usedPercent": 11, "resetsAt": iso(NOW + 7200),
             "text": SECRET},
            {"account": "sample", "at": iso(NOW), "usedPercent": "NaN", "resetsAt": iso(NOW + 7200)},
        ])
        d = json.loads(self.cli("weekly", "--source", source, "--json"))
        self.assertEqual(d["accounts"]["sample"]["remainingPercent"], 89)
        self.assertIsNone(d["accounts"]["sample"]["estimate"]["runOutAt"])
        self.assertEqual(d["accounts"]["sample"]["estimate"]["status"], "lasts_until_reset")
        self.assertIsNone(d["accounts"]["retired"]["remainingPercent"])
        self.assertEqual(d["accounts"]["retired"]["history"][0]["remainingPercent"], 45)
        d = json.loads(self.cli("weekly", "--source", source + ".missing", "--json"))
        self.assertEqual(d["sourceUnavailable"], ["external source"])
        self.assertFalse(os.path.exists(os.path.join(self.state, "burn-weekly.jsonl")))

    def test_archived_codex_usage_is_counted_once_and_older_mtime_is_respected(self):
        self.rollout("s1", [self.count(90000, 12, 2, 5)])
        path = os.path.join(self.codex, "sessions", "2026", "12", "01", "rollout-x-s1.jsonl")
        archived = os.path.join(self.codex, "archived_sessions")
        os.makedirs(archived)
        os.utime(path, (NOW - 89999, NOW - 89999))
        copy = os.path.join(archived, os.path.basename(path))
        shutil.copy2(path, copy)
        d = json.loads(self.cli("top", "--since", "26h", "--json"))
        self.assertEqual(d["observed"], k(10, 0, 2, 5))
        os.unlink(path)
        d = json.loads(self.cli("top", "--since", "26h", "--json"))
        self.assertEqual(d["observed"], k(10, 0, 2, 5))
        self.assertIsNone(json.loads(self.cli("top", "--since", "24h", "--json"))["observed"])

    def test_side_runs_without_timed_usage_report_known_totals_and_partial_unknown(self):
        self.lane("widget", "s1")
        base = {"parent": "widget", "host": "agy", "startedAt": iso(NOW - 900), "endedAt": iso(NOW - 800)}
        self.write(os.path.join(self.state, "sides.jsonl"), [
            dict(base, id="S1", tokensIn=12, tokensOut=3),
            dict(base, id="S2", tokensIn=8, tokensOut=9, startedAt=iso(NOW - 90000)),
            dict(base, id="S3", tokensIn=8, tokensOut=9, startedAt=iso(NOW + 1), endedAt=iso(NOW + 5)),
            dict(base, id="S4", host="relay"),
        ])
        top = json.loads(self.cli("top", "--json"))
        self.assertIsNone(top["observed"])
        self.assertEqual(top["users"][0]["sideUsage"], {"runs": 2, "unknownRuns": 1, "in": 12, "out": 3})
        hourly = json.loads(self.cli("hourly", "--json"))
        self.assertEqual(hourly["coverage"]["unbucketedSideRuns"], 2)
        self.assertEqual(hourly["coverage"]["unknownSideRuns"], 1)
        self.assertIsNone(hourly["hours"][-1]["observed"])


    def test_weekly_history_is_bounded_in_text_and_json_with_opt_in_for_all(self):
        self.rollout("s1", [self.count((41 - i) * 60, 0, 0, 0, pct=i // 2) for i in range(42)])
        d = json.loads(self.cli("weekly", "--json"))
        self.assertEqual(d["accounts"]["codex"]["historyOmitted"], 21)
        self.assertEqual(len(d["accounts"]["codex"]["history"]), 21)
        self.write(os.path.join(self.state, "burn-weekly.jsonl"), [
            {"account": "sample", "at": iso(NOW - 3600 + i * 60), "usedPercent": i,
             "resetsAt": iso(NOW + 86400)} for i in range(41)
        ])
        d = json.loads(self.cli("weekly", "--json"))["accounts"]["sample"]
        self.assertEqual((len(d["history"]), d["historyOmitted"]), (30, 11))
        self.assertEqual(d["history"][-1], d["latest"])
        self.assertIn("30 changes", self.cli("weekly"))
        d = json.loads(self.cli("weekly", "--all-history", "--json"))["accounts"]["sample"]
        self.assertEqual((len(d["history"]), d["historyOmitted"]), (41, 0))
        self.assertIn("--all-history", self.cli("weekly", "--help"))

    def test_codex_groups_reset_jitter_and_ignores_small_interleaved_stale_snapshots(self):
        def reading(ago, used, jitter):
            row = self.count(ago, 0, 0, 0, pct=used)
            row["payload"]["rate_limits"]["primary"]["resets_at"] += jitter
            return row

        self.rollout("s1", [reading(36000, 40, 2), reading(7200, 59, 5), reading(0, 60, 0)])
        self.rollout("s2", [reading(36000, 40, 4), reading(3600, 58, 4)])
        a = json.loads(self.cli("weekly", "--json"))["accounts"]["codex"]
        self.assertEqual(a["remainingPercent"], 40)
        self.assertEqual(a["estimate"]["runOutAt"], "2026-12-02T08:00:00Z")
        self.assertEqual(len({r["resetsAt"] for r in a["history"]}), 1)
        self.assertEqual(len([r for r in a["history"] if r["at"] == iso(NOW - 36000).replace(".000", "")]), 1)

    def test_codex_large_drop_starts_a_new_segment_without_averaging_previous_account(self):
        self.rollout("s1", [self.count(36000, 0, 0, 0, pct=80), self.count(18000, 0, 0, 0, pct=85),
                            self.count(3600, 0, 0, 0, pct=20), self.count(0, 0, 0, 0, pct=10)])
        a = json.loads(self.cli("weekly", "--json"))["accounts"]["codex"]
        self.assertEqual(a["remainingPercent"], 90)
        self.assertIsNone(a["estimate"]["runOutAt"])
        self.assertIn("two readings", a["estimate"]["basis"])
        self.rollout("s1", [self.count(36000, 0, 0, 0, pct=80), self.count(18000, 0, 0, 0, pct=85),
                            self.count(3600, 0, 0, 0, pct=10), self.count(0, 0, 0, 0, pct=20)])
        a = json.loads(self.cli("weekly", "--json"))["accounts"]["codex"]
        self.assertEqual(a["remainingPercent"], 80)
        self.assertEqual(a["estimate"]["runOutAt"], "2026-12-01T20:00:00Z")


    def test_top_text_limits_ranked_rows_and_summarizes_unknowns_while_json_is_complete(self):
        for n in range(1, 23):
            name = "example-%02d" % n
            self.lane(name, name)
            self.claude_file(name, [self.msg(name, 600, o=n)])
        self.lane("opaque-a", "missing-a")
        self.lane("opaque-b", "missing-b", status="parked")
        self.lane("WATCH", "missing-desk", role="watch", cli="kiro")

        text = self.cli("top")
        ranked = [line.split(" |", 1)[0] for line in text.splitlines() if line.startswith("lane example-")]
        self.assertEqual(ranked, ["lane example-%02d" % n for n in range(22, 2, -1)])
        self.assertIn("2 lanes, 1 desk", text)
        self.assertNotIn("opaque-", text)
        self.assertEqual(int(next(l for l in text.splitlines() if l.startswith("Total |")).split()[-1]), 253)
        self.assertEqual(self.cli("top", "--limit", "2").count("lane example-"), 2)
        self.assertEqual(self.cli("top", "--all").count("lane example-"), 22)
        d = json.loads(self.cli("top", "--limit", "2", "--json"))
        self.assertEqual(len(d["users"]), 25)
        self.assertEqual(d["observed"], k(o=253))
        self.assertIsNone(next(row for row in d["users"] if row["name"] == "opaque-a")["tokens"])
        self.assertIn("complete", self.cli("top", "--help"))
        self.assertIn("--limit", self.cli("top", "--limit", "0", rc=2))

    def test_weekly_distinguishes_lasts_until_reset_from_unavailable_estimate(self):
        self.rollout("s1", [self.count(7200, 0, 0, 0, pct=5), self.count(0, 0, 0, 0, pct=6)])
        d = json.loads(self.cli("weekly", "--json"))["accounts"]
        self.assertEqual(d["codex"]["estimate"]["status"], "lasts_until_reset")
        self.assertIsNone(d["codex"]["estimate"]["runOutAt"])
        self.assertEqual(d["claude"]["estimate"]["status"], "unknown")
        self.assertIn("run-out estimate: lasts until the reset", self.cli("weekly"))


class OpenCodeAndKiro(Base):
    """Issue #658: OpenCode and Kiro lanes read their own stores; unknown stays unknown, never 0."""

    def oc_db(self, sessions, messages):
        import sqlite3
        d = os.path.join(self.dir, "opencode")
        os.makedirs(d, exist_ok=True)
        con = sqlite3.connect(os.path.join(d, "opencode.db"))
        con.execute("create table session (id text primary key, parent_id text)")
        con.execute("create table message (id text primary key, session_id text, time_created integer, data text)")
        con.executemany("insert into session values (?, ?)", sessions)
        for i, (sid, ago, tin, out, reason, cr, cw, role) in enumerate(messages):
            data = {"role": role, "time": {"created": (NOW - ago) * 1000}, "parts": SECRET,
                    "tokens": {"input": tin, "output": out, "reasoning": reason, "cache": {"read": cr, "write": cw}}}
            con.execute("insert into message values (?, ?, ?, ?)", ("m%d" % i, sid, (NOW - ago) * 1000, json.dumps(data)))
        con.commit()
        con.close()

    def kiro_session(self, sid, turns):
        recs = [{"id": "e%d" % i, "timestamp": iso(NOW - ago), "payload": {
            "type": "usage_summary", "status": "success",
            "promptTurnSummaries": [{"unit": "credit", "unitPlural": "credits", "usage": c}]}}
            for i, (ago, c) in enumerate(turns)]
        recs.append({"id": "x", "timestamp": iso(NOW - 10), "payload": {"type": "text", "content": SECRET}})
        self.write(os.path.join(self.dir, "kiro", "sessions", "wshash", sid, "messages.jsonl"), recs)

    def test_opencode_db_with_a_child_session(self):
        self.lane("oc-658", "ses_a", cli="opencode", status="live", goalState="achieved")
        self.oc_db([("ses_a", None), ("ses_kid", "ses_a"), ("ses_other", None)], [
            ("ses_a", 7200, 100, 20, 5, 1000, 50, "assistant"),
            ("ses_a", 600, 10, 3, 0, 500, 0, "assistant"),
            ("ses_a", 500, 999, 999, 0, 0, 0, "user"),          # a user message has no usage of its own
            ("ses_kid", 300, 7, 2, 0, 0, 0, "assistant"),       # a child session is a helper of the lane
            ("ses_other", 300, 5000, 5000, 0, 0, 0, "assistant")])
        self.burn()
        r = self.rows["oc-658"]
        self.assertEqual(r["total"], k(117, 50, 1500, 30))
        self.assertEqual(r["h1"], k(17, 0, 500, 5))
        self.assertEqual(r["helpers24"], k(7, 0, 0, 2))
        self.assertTrue(r["reader"])
        self.assertIsNone(r["why"])
        self.assertNotIn(SECRET, self.run_burn("--json"))

    def test_opencode_older_file_store(self):
        self.lane("oc-old-658", "ses_b", cli="opencode")
        self.write(os.path.join(self.dir, "opencode", "storage", "message", "ses_b", "msg_1.json"), [
            {"role": "assistant", "time": {"created": (NOW - 900) * 1000},
             "tokens": {"input": 40, "output": 9, "reasoning": 1, "cache": {"read": 300, "write": 0}}}])
        self.burn()
        self.assertEqual(self.rows["oc-old-658"]["h1"], k(40, 0, 300, 10))

    def test_opencode_with_no_store_is_unknown_and_says_so(self):
        self.lane("oc-none-658", "ses_c", cli="opencode")
        self.burn()
        r = self.rows["oc-none-658"]
        self.assertEqual((r["h1"], r["total"]), (None, None))
        self.assertFalse(r["reader"])  # not in this box's store: unknown, and it says why
        self.assertIn("opencode: no usage data", r["why"])

    def test_opencode_session_in_store_with_no_usage_yet(self):
        self.lane("oc-new-658", "ses_d", cli="opencode")
        self.oc_db([("ses_d", None)], [])
        self.burn()
        r = self.rows["oc-new-658"]
        self.assertTrue(r["reader"])
        self.assertIn("no usage in its session yet", r["why"])

    def test_opencode_wal_db_is_read_without_writing_beside_it(self):
        import sqlite3
        self.lane("oc-wal-658", "ses_w", cli="opencode")
        self.oc_db([("ses_w", None)], [("ses_w", 600, 4, 1, 0, 0, 0, "assistant")])
        d = os.path.join(self.dir, "opencode")
        con = sqlite3.connect(os.path.join(d, "opencode.db"))
        con.execute("pragma journal_mode=wal")
        con.close()  # a clean close checkpoints and drops -wal and -shm, as a stopped OpenCode leaves it
        before = sorted(os.listdir(d))
        self.burn()
        self.assertEqual(self.rows["oc-wal-658"]["h1"], k(4, 0, 0, 1))
        self.assertEqual(sorted(os.listdir(d)), before)

    def test_opencode_live_wal_rows_are_read(self):
        import sqlite3
        self.lane("oc-live-658", "ses_l", cli="opencode")
        self.oc_db([("ses_l", None)], [("ses_l", 600, 4, 1, 0, 0, 0, "assistant")])
        d = os.path.join(self.dir, "opencode")
        con = sqlite3.connect(os.path.join(d, "opencode.db"))  # held open, as a running OpenCode holds it
        try:
            con.execute("pragma journal_mode=wal")
            con.execute("pragma wal_autocheckpoint=0")
            data = {"role": "assistant", "time": {"created": (NOW - 300) * 1000},
                    "tokens": {"input": 20, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}}}
            con.execute("insert into message values (?, ?, ?, ?)", ("m-live", "ses_l", (NOW - 300) * 1000, json.dumps(data)))
            con.commit()  # this row lives only in the -wal file
            self.assertTrue(os.path.getsize(os.path.join(d, "opencode.db-wal")) > 0)
            before = sorted(os.listdir(d))
            self.burn()
            self.assertEqual(self.rows["oc-live-658"]["h1"], k(24, 0, 0, 3))
            self.assertEqual(sorted(os.listdir(d)), before)
        finally:
            con.close()

    def test_kiro_credits_apart_from_tokens(self):
        self.lane("kiro-658", "kses1", cli="kiro")
        self.kiro_session("kses1", [(90000, 2.0), (7200, 0.5), (600, 0.25), (60, 0.125)])
        self.lane("kiro-none-658", "kses2", cli="kiro")
        self.burn()
        r = self.rows["kiro-658"]
        self.assertEqual((r["h1"], r["h24"], r["total"]), (None, None, None))  # never 0
        self.assertEqual(r["credits"], {"h1": 0.38, "h24": 0.88, "total": 2.88})
        self.assertIn("credits only", r["why"])
        self.assertFalse(r["reader"])
        n = self.rows["kiro-none-658"]
        self.assertNotIn("credits", n)
        self.assertIn("kiro: no usage data", n["why"])
        text = self.run_burn()
        self.assertIn("kiro credits: 0.88 in 24h, 2.88 so far", text)
        self.assertNotIn(SECRET, text)


class Backend(Base):
    """Issue #658: a proxied Claude backend is its own account kind with no plan limit."""

    def limits(self, pct=30):
        with open(os.path.join(self.state, "claude-limits.json"), "w") as f:
            json.dump({"rate_limits": {"seven_day": {"used_percentage": pct, "resets_at": NOW + 302400}}}, f)
        os.utime(f.name, (NOW, NOW))

    def settings(self, url, name="settings.json"):
        with open(os.path.join(self.claude, name), "w") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": url}}, f)

    def launch_env(self, name, url):
        d = os.path.join(self.state, "launch")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name + ".launch.json"), "w") as f:
            json.dump({"name": name, "env": {"ANTHROPIC_BASE_URL": url}}, f)

    def test_proxy_in_the_user_settings_env(self):
        self.lane("px-658", "p1")
        self.claude_file("p1", [self.msg("pm1", 600, 1, o=5)])
        self.settings("http://127.0.0.1:4141/v1")
        self.limits()  # a leftover reading must not bring the plan row back
        d = self.burn()
        a = d["account"]["claude"]
        self.assertEqual((a["kind"], a["why"], a["usedPercent"]), ("proxied", "proxied: no plan limit", None))
        self.assertEqual(self.rows["px-658"]["backend"], "proxied")
        out = self.run_burn() + self.run_burn("--json")
        self.assertIn("claude weekly limit: none (proxied: no plan limit)", out)
        self.assertNotIn("127.0.0.1", out)  # the URL is never printed

    def test_proxy_in_the_process_env_and_in_a_lane_launch_env(self):
        self.lane("px-env-658", "p2")
        self.claude_file("p2", [self.msg("pm2", 600, 1, o=5)])
        e = self.env()
        e["ANTHROPIC_BASE_URL"] = "http://localhost:9000"
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        p = subprocess.run([FLEET, "burn", "--json"], env=e, stdout=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(json.loads(p.stdout)["account"]["claude"].get("kind"), "proxied")
        # a mixed fleet: one lane proxied by its launch env, one direct; the plan reading stays
        self.lane("direct-658", "p3")
        self.claude_file("p3", [self.msg("pm3", 600, 1, o=5)])
        self.launch_env("px-env-658", "https://llm-gw.example.test")
        self.limits()
        d = self.burn()
        a = d["account"]["claude"]
        self.assertEqual((a.get("kind"), a["usedPercent"], a["proxiedRows"]), (None, 30.0, 1))
        self.assertEqual((self.rows["px-env-658"]["backend"], self.rows["direct-658"]["backend"]), ("proxied", "direct"))

    def test_anthropic_url_is_direct(self):
        self.lane("api-658", "p4")
        self.claude_file("p4", [self.msg("pm4", 600, 1, o=5)])
        self.settings("https://api.anthropic.com")
        self.limits()
        a = self.burn()["account"]["claude"]
        self.assertEqual((a.get("kind"), a["usedPercent"]), (None, 30.0))

    def test_claude_config_dir_is_the_claude_home(self):
        cfg = os.path.join(self.dir, "cfgdir")
        os.makedirs(os.path.join(cfg, "projects", "-w"))
        self.write(os.path.join(cfg, "projects", "-w", "p5.jsonl"), [self.msg("pm5", 600, 1, o=7)])
        self.lane("cfg-658", "p5")
        e = self.env()
        del e["FLEET_CLAUDE_HOME"]
        e["CLAUDE_CONFIG_DIR"] = cfg
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        p = subprocess.run([FLEET, "burn", "--json"], env=e, stdout=subprocess.PIPE, universal_newlines=True, timeout=60)
        row = next(r for r in json.loads(p.stdout)["lanes"] if r["name"] == "cfg-658")
        self.assertEqual(row["h1"], k(1, 0, 0, 7))


class Weekly(Base):
    """Issue #658: the status line feed counts on any box, the file names show, and a stale reading is kept."""

    def test_status_line_feed_from_burn_weekly(self):
        self.write(os.path.join(self.state, "burn-weekly.jsonl"), [
            {"account": "claude", "at": iso(NOW - 7200), "usedPercent": 20, "resetsAt": iso(NOW + 86400)},
            {"account": "claude", "at": iso(NOW - 3600), "usedPercent": 22, "resetsAt": iso(NOW + 86400)}])
        a = self.burn()["account"]["claude"]
        self.assertEqual(a["usedPercent"], 22.0)
        self.assertEqual(a["atReset"], 72.0)  # 2 points an hour (the reading an hour before), 25 hours to the reset

    def test_no_reading_names_the_files(self):
        a = self.burn()["account"]["claude"]
        self.assertIsNone(a["usedPercent"])
        self.assertIn("claude-limits.json", a["why"])
        self.assertIn("burn-weekly.jsonl", a["why"])
        self.assertEqual(a["looked"], [os.path.join(self.state, "claude-limits.json"),
                                       os.path.join(self.state, "burn-weekly.jsonl")])

    def test_stale_codex_reading_is_kept_with_its_age(self):
        self.lane("cx-658", "c9", cli="codex")
        p = {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 5, "output_tokens": 1}},
             "rate_limits": {"secondary": {"used_percent": 77.0, "window_minutes": 10080, "resets_at": NOW - 3600}}}
        self.write(os.path.join(self.codex, "sessions", "2026", "12", "01", "rollout-x-c9.jsonl"), [
            {"type": "session_meta", "timestamp": iso(NOW - 200000), "payload": {"id": "c9"}},
            {"timestamp": iso(NOW - 180000), "type": "event_msg", "payload": p}])
        a = self.burn()["account"]["codex"]
        self.assertEqual((a["usedPercent"], a["stale"], a["ageSecs"]), (77.0, True, 180000))
        self.assertIn("77% used at the last reading", self.run_burn())


class RetiredDesks(Base):
    """Issue #658: a retired desk with no use in 24 hours is left out; one with use says it is retired."""

    def test_retired_desks(self):
        self.lane("WATCH", "w1", role="watch")
        self.session("w1", "idle")  # a stale session file says idle: once a row of ? marks
        self.lane("LEARN", "w2", role="learn")
        self.claude_file("w2", [self.msg("lm1", 600, 1, o=3)])
        self.lane("ROUTE", "w3", role="route")
        self.claude_file("w3", [self.msg("rm1", 600, 1, o=4)])
        self.burn()
        self.assertNotIn("WATCH", self.rows)
        self.assertTrue(self.rows["LEARN"]["retired"])
        self.assertNotIn("retired", self.rows["ROUTE"])
        self.assertIn("retired desk", self.run_burn())


class Days(Base):
    """Issue #955: totals.d3 and totals.d7, read over 7 days the way `fleet burn hourly --since` reads, CLI only."""
    DAY = 86400

    def fixture(self):
        D = self.DAY
        self.lane("widget", "s1")
        self.claude_file("s1", [self.named("widget"), self.msg("m1", 7200, o=1), self.msg("m2", 600, o=2)])
        self.claude_file("s9", [self.msg("o1", 8 * D, i=7, o=1000), self.msg("o2", 5 * D, i=6, o=100),
                                self.msg("o3", 2 * D + 3600, i=5, o=10)], ago=2 * D + 3600)
        self.claude_file("s8", [self.msg("o4", 30 * 3600, cr=4, o=20)], ago=30 * 3600)

        def count(ago, i, o):
            return {"timestamp": iso(NOW - ago), "type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": i, "cached_input_tokens": 0, "output_tokens": o}}}}
        meta = {"type": "session_meta", "timestamp": iso(NOW - 9 * D), "payload": {"id": "c9"}}
        self.write(os.path.join(self.codex, "sessions", "2026", "11", "23", "rollout-x-c9.jsonl"),
                   [meta, count(8 * D, 1000, 20000), count(5 * D, 1100, 22000), count(2 * D, 1110, 22200)],
                   ago=2 * D)

    D3 = k(5 + 10, 0, 4, 10 + 20 + 200 + 3)
    D7 = k(5 + 6 + 10 + 100, 0, 4, 10 + 100 + 20 + 200 + 2000 + 3)

    def test_d3_and_d7_count_old_files_of_no_lane(self):
        self.fixture()
        t = self.burn()["totals"]
        self.assertEqual(t.get("d3"), self.D3)
        self.assertEqual(t.get("d7"), self.D7)

    def test_d3_and_d7_equal_burn_hourly_since(self):
        self.fixture()
        t = self.burn()["totals"]
        for span, key in (("3d", "d3"), ("7d", "d7")):
            h = json.loads(self.run_burn("hourly", "--since", span, "--json"))
            self.assertEqual(t.get(key), h["observed"], span)

    def test_h1_h24_and_rows_unchanged(self):
        self.fixture()
        d = self.burn()
        self.assertEqual(d["totals"]["h1"], k(0, 0, 0, 2))
        self.assertEqual(d["totals"]["h24"], k(0, 0, 0, 3))
        self.assertEqual(self.rows["widget"]["total"], k(0, 0, 0, 3))
        self.assertEqual(d["other"]["h24"], k(0, 0, 0, 0))
        self.assertEqual(d["other"]["sessions"], 0)

    def test_plain_total_table_shows_3d_and_7d(self):
        self.fixture()
        out = self.run_burn()
        line = next((ln for ln in out.splitlines() if ln.startswith("3d/7d")), None)
        self.assertIsNotNone(line, out)
        self.assertIn("233 out", line)
        self.assertIn("2k out", line)

    def test_info_pane_report_has_no_d3_d7(self):
        self.fixture()
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        code = ("import json, sys; sys.path.insert(0, %r); import fleet_burn as b; "
                "print(json.dumps(sorted(b.report(%d, hours=24)['totals'])))" % (os.path.join(ROOT, "lib"), NOW))
        p = subprocess.run(["python3", "-c", code], env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        keys = json.loads(p.stdout)
        self.assertIn("h24", keys)
        self.assertNotIn("d3", keys)
        self.assertNotIn("d7", keys)


if __name__ == "__main__":
    unittest.main()
