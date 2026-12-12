"""Issue #644: `fleet burn-pane`, the always-on burn pane (design 5: ranked table with runway bars). Read-only.

Made-up lanes and transcripts in a mktemp home; every expected number is a hand count. The view reads fleet burn's
report, lane-view's goal details and the goal files in process. lib/fleet_burn_extra.py (a sibling part) is faked
through sys.modules, so these tests hold before and after it lands.

Run: python3 -m unittest test/test_burn_pane.py
"""
import hashlib
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unicodedata
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
NOW = 1796126400  # 2026-12-01T12:00:00Z
SECRET = "ORANGE-HERON-TEXT"  # stands in for message text: it must never be printed
LONG = "a-very-long-lane-name-past-the-column"
WIDE = "P2: draw the 测试 layout for the pane, with a long tail that must be clipped at the edge"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def cols(s):
    return sum(0 if unicodedata.category(c) in ("Mn", "Me") else 2 if unicodedata.east_asian_width(c) in "WF" else 1
               for c in s)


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


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-burn-pane-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        j = lambda *p: os.path.join(self.dir, *p)  # noqa: E731
        self.state, self.claude, self.codex, self.goals = j("state"), j("claude"), j("codex"), j("goals")
        for d in (self.state, self.claude, self.codex, self.goals):
            os.makedirs(d)
        self.roster = {}
        self.build()

    # ---- fixtures

    def put(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def goal(self, name, phases, done, calls=(), action=None):
        g = {"goal": "work on " + name, "createdAt": iso(NOW - 7200), "nextAction": action,
             "phases": [{"id": p, "title": p} for p in phases], "done": [{"phase": p} for p in done],
             "openCalls": list(calls)}
        return self.put(os.path.join(self.goals, name + ".json"), json.dumps(g))

    def wait_marker(self, name, path, ids):
        self.put(os.path.join(self.state, "goal-wait", name + ".json"),
                 json.dumps({"lane": name, "goal": path, "goalMtime": os.path.getmtime(path), "calls": ids}))

    def lane(self, name, sid, role="worker", cli="claude", status="live", busy=False, **kw):
        self.roster[name] = dict({"name": name, "session_id": sid, "role": role, "cli": cli, "status": status,
                                  "at": iso(NOW - 7200)}, **kw)
        if cli == "claude" and status == "live":
            self.put(os.path.join(self.claude, "sessions", sid + ".json"),
                     json.dumps({"sessionId": sid, "pid": os.getpid(), "status": "busy" if busy else "idle",
                                 "statusUpdatedAt": NOW * 1000}))

    def usage(self, sid, *msgs):
        """msgs: (seconds ago, out, cacheRead)"""
        recs = [{"type": "assistant", "timestamp": iso(NOW - ago), "uuid": "u-%s-%d" % (sid, i), "message": {
            "id": "m-%s-%d" % (sid, i), "model": "claude-x", "content": [{"type": "text", "text": SECRET}],
            "usage": {"input_tokens": 10, "cache_creation_input_tokens": 0, "cache_read_input_tokens": cr,
                      "output_tokens": out}}} for i, (ago, out, cr) in enumerate(msgs)]
        p = self.put(os.path.join(self.claude, "projects", "-w", sid + ".jsonl"),
                     "".join(json.dumps(r) + "\n" for r in recs))
        os.utime(p, (NOW - 60, NOW - 60))

    def build(self):
        # api-retry-fix: 2 of 4 phases done, 61k out since createdAt, 24k of it in the last hour
        self.lane("api-retry-fix", "s1", busy=True,
                  goalFile=self.goal("api-retry-fix", ["P1", "P2", "P3", "P4"], ["P1", "P2"],
                                     action="P3: add a retry test for 429 replies"))
        self.usage("s1", (5000, 37000, 100000), (600, 24000, 50000))
        # pr-review-118: waits on Q12 (DECIDE)
        g = self.goal("pr-review-118", ["P1", "P2", "P3"], ["P1", "P2"], action="P3: post the review",
                      calls=[{"id": "Q12", "question": "approve or needs work?", "status": "open"}])
        self.lane("pr-review-118", "s2", goalFile=g)
        self.wait_marker("pr-review-118", g, ["Q12"])
        self.usage("s2", (5000, 31000, 9000), (900, 2000, 1000))
        # release-prep: every phase done, waits on R1 (ROUTE)
        g = self.goal("release-prep", ["P1", "P2", "P3"], ["P1", "P2", "P3"], action="P3: tag and publish",
                      calls=[{"id": "R1", "question": "PUBLISH GO", "status": "open"}])
        self.lane("release-prep", "s3", goalFile=g)
        self.wait_marker("release-prep", g, ["R1"])
        self.usage("s3", (5000, 87600, 0), (1200, 400, 0))
        # cache-bench: no phase done, no finished lanes: no basis; nothing in the last hour
        self.lane("cache-bench", "s4", goalFile=self.goal("cache-bench", ["P1", "P2"], [], action="P1: baseline run"))
        self.usage("s4", (5000, 12000, 0))
        # ui-sketch: opencode, no usage reader
        self.lane("ui-sketch", "s5", cli="opencode", goalFile=self.goal("ui-sketch", ["P1", "P2"], ["P1"],
                                                                       action="P2: draft the layout"))
        # a long name and a wide-character nextAction, 6k out in the last hour
        self.lane(LONG, "s6", goalFile=self.goal(LONG, ["P1", "P2"], ["P1"], action=WIDE))
        self.usage("s6", (1800, 6000, 0))
        # a parked lane that ended on GOAL WAIT (the kit parks those): still pinned
        g = self.goal("parked-waiter", ["P1", "P2"], ["P1"], action="P2: ship it",
                      calls=[{"id": "Q20", "question": "ship it now?", "status": "open"},
                             {"id": "Q21", "question": "answered already", "status": "answered"}])
        self.lane("parked-waiter", "s8", status="parked", goalFile=g)
        self.wait_marker("parked-waiter", g, ["Q20"])
        # a parked lane with use in the last 24 hours
        self.lane("old-done", "s7", status="parked", goalState="achieved")
        self.usage("s7", (20000, 9000, 40000))
        # desks
        self.lane("ROUTE", "d1", role="route")
        self.usage("d1", (1000, 12000, 30000))
        self.lane("DECIDE", "d2", role="decide")
        self.usage("d2", (2000, 10000, 20000))

    def env(self, **kw):
        e = {a: b for a, b in os.environ.items() if not a.startswith(("FLEET_", "CODEX_", "TMUX", "CLAUDE_"))}
        e.update({"HOME": self.dir, "FLEET_STATE": self.state, "FLEET_CLAUDE_HOME": self.claude,
                  "CODEX_HOME": self.codex, "FLEET_CONFIG_DIR": os.path.join(self.dir, "cfg"),
                  "FLEET_ROLES_FILE": os.path.join(self.dir, "roles.toml"),
                  "FLEET_TMUX_SOCKET": "burn-pane-test-%d" % os.getpid(), "FLEET_BURN_NOW": iso(NOW), "TZ": "UTC",
                  "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"})
        e.update(kw)
        return e

    def write_roster(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def run_pane(self, *args, env=None, rc=0):
        self.write_roster()
        p = subprocess.run([FLEET, "burn-pane"] + list(args), env=self.env(**(env or {})), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=120)
        self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return p.stdout

    def lane_order(self, text, names):
        at = {n: text.index(n[:6]) for n in names}  # a long name is cut in the middle
        return sorted(names, key=at.get)


class Text(Base):
    def setUp(self):
        super().setUp()
        self.out = self.run_pane("--width", "60")
        self.lines = self.out.splitlines()

    def line(self, start):
        hit = [ln for ln in self.lines if ln.startswith(start)]
        self.assertTrue(hit, "no line starting %r in:\n%s" % (start, self.out))
        return hit[-1]

    def test_no_line_past_the_width(self):
        wide = [ln for ln in self.lines if cols(ln) > 60]
        self.assertEqual(wide, [])
        narrow = self.run_pane("--width", "40").splitlines()
        self.assertEqual([ln for ln in narrow if cols(ln) > 40], [])
        self.assertNotIn(SECRET, self.out)

    def test_ranked_by_last_hour_out(self):
        rank = self.out[self.out.index("sofar+rest"):self.out.index("desk ")]
        names = ["api-retry-fix", LONG, "pr-review-118", "release-prep", "cache-bench", "ui-sketch"]
        self.assertEqual(self.lane_order(rank, names), names)

    def test_runway_bar_used_rest_and_label(self):
        # 61k used = 8 cells of 8k; phases 2/4 projects 61k more: 122k = 15 cells, so 7 rest cells
        row = self.line("api-retry-fix ")
        self.assertIn("█" * 8 + "▓" * 7 + "·" * 5 + " 61k+~61k", row)
        self.assertIn(" work ", row)
        self.assertIn("24k", row)
        nxt = self.lines[self.lines.index(row) + 1]
        self.assertTrue(nxt.startswith("  P3: add a retry test for 429 replies"), nxt)
        self.assertTrue(nxt.endswith("[phases 2/4]"), nxt)

    def test_closing_no_basis_and_no_reader(self):
        rp = self.line("release-prep ")
        self.assertIn("88k+done", rp)
        self.assertTrue(self.lines[self.lines.index(rp) + 1].endswith("[closing only]"))
        cb = self.line("cache-bench ")
        self.assertIn("12k+?", cb)
        self.assertIn("    0 ", cb)  # a real zero in the last hour, not unknown
        self.assertTrue(self.lines[self.lines.index(cb) + 1].endswith("[no basis yet]"))
        ui = self.line("ui-sketch ")
        self.assertIn("no usage reader", ui)
        self.assertIn("    ? ", ui)  # unknown, never 0
        self.assertTrue(self.lines[self.lines.index(ui) + 1].endswith("[no reader]"))

    def test_waiting_lanes_pinned_on_top(self):
        head = self.out[:self.out.index("sofar+rest")]
        self.assertIn("WAITING ON SOMEONE (pinned)", head)
        self.assertRegex(head, r"(?m)pr-review-118\s+Q12 approve or needs work\?\s+DECIDE (\?|\d+[mh])$")
        self.assertRegex(head, r"(?m)release-prep\s+R1 PUBLISH GO\s+ROUTE (\?|\d+[mh])$")
        self.assertRegex(head, r"(?m)parked-waiter\s+Q20 ship it now\?\s+DECIDE (\?|\d+[mh])$")
        # the human's calls (DECIDE) before ROUTE's
        self.assertLess(head.index("parked-waiter"), head.index("release-prep"))
        self.assertNotIn("parked-waiter", self.out[self.out.index("sofar+rest"):])  # parked: not in the ranking
        self.assertIn(" WAIT ", self.line("pr-review-118 "))
        self.assertNotIn("WAIT", self.line("cache-bench "))

    def test_parked_desks_and_fleet(self):
        self.assertIn("+1 parked lanes  24h 9k out  40k c.read", self.out)
        self.assertRegex(self.line("ROUTE "), r"ROUTE\s+idle\s+12k\s+12k Route work")
        self.assertIn("0 calls open", self.line("DECIDE "))
        # out 1h: 24k + 2k + 400 + 6k + 12k (ROUTE) + 10k (DECIDE) = 54.4k; 24h adds 37k+31k+87.6k+12k+9k
        # so far is new data (fleet_burn_extra): ? without the module, a figure with it; the in-process tests pin it
        self.assertRegex(self.out, r"FLEET  1h 54k out  24h 231k out  so far (\?|\S+ \(lower bound\))\n")
        # rest: api 61k, pr-review 1/2 of its 33k since createdAt = 16.5k, the long lane 6k; cache-bench has none
        self.assertIn("rest of all goals ~84k out (lower bound)", self.out)
        self.assertIn("WEEK claude ? needs status line file", self.out)
        self.assertIn("fits? ?", self.out)


class Names(Base):
    def test_two_lanes_with_one_long_prefix_stay_apart(self):
        self.lane("kit-burn-pane-view", "s9")
        self.lane("kit-burn-pane-new-data", "s10")
        out = self.run_pane("--width", "60")
        rows = [ln.split()[0] for ln in out.splitlines() if ln.startswith("kit-")]
        self.assertEqual(len(rows), 2, out)
        self.assertNotEqual(rows[0], rows[1])
        self.assertEqual(sorted(r[-4:] for r in rows), ["data", "view"])


class Json(Base):
    def test_json_is_the_same_data_as_the_text(self):
        d = json.loads(self.run_pane("--json"))
        text = self.run_pane("--width", "80")
        names = [r["name"] for r in d["lanes"]]
        self.assertEqual(self.lane_order(text[text.index("sofar+rest"):], names), names)
        r = {x["name"]: x for x in d["lanes"]}
        self.assertEqual((r["api-retry-fix"]["h1Out"], r["api-retry-fix"]["soFarOut"]), (24000, 61000))
        self.assertEqual(r["api-retry-fix"]["rest"]["out"], 61000)
        self.assertEqual(r["api-retry-fix"]["phases"], {"done": 2, "total": 4})
        self.assertIsNone(r["ui-sketch"]["h1Out"])
        self.assertEqual(r["cache-bench"]["h1Out"], 0)
        self.assertEqual([p["name"] for p in d["pinned"]], ["parked-waiter", "pr-review-118", "release-prep"])
        self.assertEqual([p["parked"] for p in d["pinned"]], [True, False, False])
        self.assertEqual(d["pinned"][0]["calls"], [{"id": "Q20", "question": "ship it now?", "on": "DECIDE"}])
        self.assertEqual(d["pinned"][1]["calls"], [{"id": "Q12", "question": "approve or needs work?", "on": "DECIDE"}])
        self.assertEqual(d["scale"], 160000)
        self.assertNotIn(SECRET, json.dumps(d))


class ReadOnly(Base):
    def test_no_writes(self):
        self.write_roster()
        before = tree(self.dir)
        for args in ((), ("--json",), ("--width", "40")):
            self.run_pane(*args)
        frames(self, self.env(), 2)
        after = tree(self.dir)
        self.assertEqual(sorted(set(after) ^ set(before)), [], "files added or removed")
        self.assertEqual([k for k in before if before[k] != after[k]], [], "files changed")

    def test_no_writes_on_empty_state(self):
        shutil.rmtree(self.state)
        os.makedirs(self.state)
        self.roster = {}
        before = tree(self.dir)
        d = json.loads(subprocess.run([FLEET, "burn-pane", "--json"], env=self.env(), stdout=subprocess.PIPE,
                                      universal_newlines=True, timeout=120, check=True).stdout)
        self.assertEqual(tree(self.dir), before)
        self.assertEqual(d["lanes"], [])

    def test_bad_args(self):
        for args in (("--width", "30"), ("--watch", "0"), ("--watch", "5", "--json"), ("--bogus",)):
            self.run_pane(*args, rc=2)
        self.assertIn("usage: fleet burn-pane", self.run_pane("--help"))

    def test_ascii_terminal(self):
        out = self.run_pane("--width", "60", env={"PYTHONIOENCODING": "ascii"})
        out.encode("ascii")
        self.assertIn("#" * 8 + "=" * 7 + "." * 5 + " 61k+~61k", out)


def frames(test, env, want):
    """Run --watch 1, read until `want` redraws have come (bounded), stop it with SIGTERM, return (stdout, rc)."""
    with open(os.path.join(test.state, "roster.json"), "w") as f:
        json.dump(test.roster, f)
    p = subprocess.Popen([FLEET, "burn-pane", "--watch", "1", "--width", "60"], env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    buf, deadline = b"", time.time() + 90
    try:
        while buf.count(b"\x1b[H") < want + 1 and time.time() < deadline:  # the first \x1b[H comes with the setup
            r, _, _ = select.select([p.stdout], [], [], 1)
            if r:
                chunk = os.read(p.stdout.fileno(), 65536)
                if not chunk:
                    break
                buf += chunk
        test.assertGreaterEqual(buf.count(b"\x1b[H"), want + 1, buf[-2000:])
    finally:
        p.send_signal(signal.SIGTERM)
        rest, err = p.communicate(timeout=30)
    return (buf + rest).decode("utf-8"), p.returncode, err


class Watch(Base):
    def test_redraws_in_place_without_a_full_clear(self):
        out, rc, err = frames(self, self.env(), 2)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("\x1b[2J", out)  # a full clear flickers
        body = out.split("\x1b[H")
        self.assertTrue(body[0].startswith("\x1b[?25l"))  # cursor hidden while it draws
        one, two = body[2].split("\x1b[J")[0], body[3].split("\x1b[J")[0] if len(body) > 3 else body[2]
        for frame in (one, two):
            lines = frame.split("\x1b[K\n")
            self.assertTrue(lines[0].startswith("FLEET BURN"), lines[0])
            self.assertTrue(all(cols(ln) <= 60 for ln in lines))
        self.assertTrue(out.endswith("\x1b[?25h"), repr(out[-40:]))  # cursor back on exit


# ---------------------------------------------------------------- in process: the fleet_burn_extra seam

class Extra(Base):
    def setUp(self):
        super().setUp()
        self.write_roster()
        env = self.env()
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)

        def restore():
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        sys.path.insert(0, LIB)
        self.addCleanup(sys.path.remove, LIB)
        import fleet_burn_pane
        self.pane = fleet_burn_pane
        saved_mod = sys.modules.get("fleet_burn_extra", "missing")

        def put_back():
            if saved_mod == "missing":
                sys.modules.pop("fleet_burn_extra", None)
            else:
                sys.modules["fleet_burn_extra"] = saved_mod
        self.addCleanup(put_back)

    def fake(self, collect):
        m = types.ModuleType("fleet_burn_extra")
        m.collect = collect
        sys.modules["fleet_burn_extra"] = m

    def draw(self, m, rows=None):
        return "\n".join(self.pane.render(m, 60, self.pane.UNICODE, rows=rows))

    def test_missing_module_shows_unknown(self):
        sys.modules["fleet_burn_extra"] = None  # import raises ImportError
        m = self.pane.build(NOW)
        self.assertEqual(m["extra"], {"available": False, "why": "not available"})
        self.assertIsNone(m["pinned"][0]["ageSecs"])
        self.assertIsNone(m["fleet"]["soFarOut"])
        self.assertIn("so far ?", self.draw(m))
        self.assertIn("new data: not available", self.draw(m))

    def test_fake_module_fills_the_new_fields(self):
        seen = []

        def collect(now, state_dir):
            seen.append((now, state_dir))
            return {"api-retry-fix": {"projected_rest": 40000, "projected_low": 32000, "projected_high": {"out": 56000},
                                      "projection_basis": "2 of 4 phases done, the rest at the same cost each; "
                                                          "band: cheapest to dearest phase", "wait_age_s": None,
                                      "so_far_total": 61000},
                    "pr-review-118": {"wait_age_s": 720, "so_far_total": {"out": 33000}},
                    "release-prep": {"wait_age_s": 2460, "so_far_total": 88000},
                    "cache-bench": {"so_far_total": 12000}, "ui-sketch": {"so_far_total": None},
                    LONG: {"so_far_total": 6000},
                    "_fleet": {"claude_weekly_share_left": 48, "fits_before_reset": True, "reset_at": NOW + 86400}}
        self.fake(collect)
        m = self.pane.build(NOW)
        self.assertEqual(seen, [(NOW, self.state)])
        self.assertTrue(m["extra"]["available"])
        text = self.draw(m)
        # used 61k = 8 cells, rest 40k: 101k = 13 cells so 5, high 56k: 117k = 15 cells so 2 band cells
        self.assertIn("█" * 8 + "▓" * 5 + "░" * 2 + "·" * 5 + " 61k+~40k", text)
        self.assertIn("[phases 2/4 32k-56k]", text)
        self.assertRegex(text, r"pr-review-118\s+Q12 approve or needs work\?\s+DECIDE 12m")
        self.assertRegex(text, r"release-prep\s+R1 PUBLISH GO\s+ROUTE 41m")
        # no fleet figure from the module: the known lanes' sum, 61k+33k+88k+12k+6k; ui-sketch's is unknown
        self.assertIn("so far 200k (lower bound)", text)
        self.assertIn("WEEK claude " + "█" * 12 + "·" * 13 + " 48% left", text)
        self.assertIn("fits? yes", text)
        self.assertNotIn("new data:", text)

    def test_report_is_passed_when_collect_takes_it(self):
        seen = []

        def collect(now, state_dir, report=None):
            seen.append(report)
            return {"_fleet": {"so_far_total": {"in": 1, "cacheWrite": 2, "cacheRead": 3, "out": 2600000},
                               "so_far_lanes_unknown": 0}}
        self.fake(collect)
        m = self.pane.build(NOW)
        self.assertEqual(len(seen), 1)
        self.assertEqual({r["name"] for r in seen[0]["lanes"]} >= {"api-retry-fix", "cache-bench"}, True)
        self.assertEqual((m["fleet"]["soFarOut"], m["fleet"]["soFarLowerBound"]), (2600000, False))
        self.assertIn("so far 2.6M\n", self.draw(m) + "\n")

    def test_long_basis_keeps_the_doing_text(self):
        self.fake(lambda now, sd: {"api-retry-fix": {"projected_rest": 40000, "projection_basis": "x" * 300}})
        text = self.draw(self.pane.build(NOW))
        nxt = [ln for ln in text.splitlines() if ln.startswith("  P3: add a retry")]
        self.assertEqual(len(nxt), 1, text)
        self.assertLessEqual(cols(nxt[0]), 60)

    def test_many_waits_fold(self):
        sys.modules["fleet_burn_extra"] = None
        m = self.pane.build(NOW)
        m["pinned"] = [dict(m["pinned"][0], name="w%d" % i) for i in range(9)]
        text = self.draw(m)
        self.assertIn("+3 more waiting", text)
        self.assertEqual(sum(1 for ln in text.splitlines() if ln.startswith("w")), 6)

    def test_fleet_so_far_sums_when_every_lane_is_known(self):
        self.fake(lambda now, sd: {n: {"so_far_total": 1000} for n in
                                   ("api-retry-fix", "pr-review-118", "release-prep", "cache-bench", "ui-sketch",
                                    LONG)})
        f = self.pane.build(NOW)["fleet"]
        self.assertEqual((f["soFarOut"], f["soFarLowerBound"]), (6000, False))

    def test_raising_collect_is_unknown_not_a_crash(self):
        self.fake(lambda now, sd: 1 / 0)
        m = self.pane.build(NOW)
        self.assertEqual(m["extra"], {"available": False, "why": "collect failed: ZeroDivisionError"})
        self.assertIn("new data: collect failed", self.draw(m))

    def test_wrong_types_are_unknown(self):
        self.fake(lambda now, sd: {"pr-review-118": {"wait_age_s": True},
                                   "api-retry-fix": {"projected_high": "lots", "projected_rest": float("nan")},
                                   "_fleet": {"claude_weekly_share_left": "48", "fits_before_reset": "yes"}})
        m = self.pane.build(NOW)
        r = {x["name"]: x for x in m["lanes"]}
        self.assertIsNone(m["pinned"][0]["ageSecs"])
        self.assertEqual(r["api-retry-fix"]["rest"], {"out": 61000, "low": None, "high": None})
        self.assertIsNone(m["fleet"]["fitsBeforeReset"])
        self.assertIsNone(m["fleet"]["weekly"]["claude"]["leftPercent"])

    def test_short_pane_folds_lanes(self):
        sys.modules["fleet_burn_extra"] = None
        m = self.pane.build(NOW)
        lines = self.pane.render(m, 60, self.pane.UNICODE, rows=26)
        self.assertLessEqual(len(lines), 26)
        self.assertTrue(any(ln.startswith("+") and ln.endswith("more lanes") for ln in lines), lines)
        self.assertTrue(any(ln.startswith("FLEET ") for ln in lines))  # the total stays on screen


if __name__ == "__main__":
    unittest.main()
