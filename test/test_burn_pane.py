"""Issue #644: `fleet burn-pane`, the always-on burn pane (design 5: ranked table with runway bars). Read-only.

Made-up lanes and transcripts in a mktemp home; every expected number is a hand count. The view reads fleet burn's
report, lane-view's goal details and the goal files in process. lib/fleet_burn_extra.py (a sibling part) is faked
through sys.modules, so these tests hold before and after it lands.

Run: python3 -m unittest test/test_burn_pane.py
"""
import hashlib
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import struct
import tempfile
import termios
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
        e = {a: b for a, b in os.environ.items() if not a.startswith(("FLEET_", "CODEX_", "TMUX", "CLAUDE_"))
             and a not in ("COLUMNS", "LINES", "NO_COLOR")}  # #649: the tty sets width and color, not the caller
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


# ---------------------------------------------------------------- #649: the frame fits the pane it runs in

SGR_RE = re.compile("\x1b\\[[0-9;]*m")
COLOR = "\x1b[38;5;"


def winsize(fd, cols, rows=50):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class Pty:
    """`fleet burn-pane` on a pty that is its controlling tty, so a TIOCSWINSZ on the master makes the kernel send it
    SIGWINCH, as tmux does when it resizes a pane. Reads the master all the time (a full pty blocks the child)."""

    def __init__(self, test, args, cols, **env):
        test.write_roster()
        self.master, slave = pty.openpty()
        winsize(slave, cols)

        def ctty():
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        self.p = subprocess.Popen([FLEET, "burn-pane"] + list(args), env=test.env(TERM="xterm", **env), stdin=slave,
                                  stdout=slave, stderr=slave, start_new_session=True, preexec_fn=ctty, close_fds=True)
        os.close(slave)
        self.buf = b""
        test.addCleanup(self.close)

    def frames(self):
        """Every finished frame so far, as lists of lines (the pty turns \n into \r\n)."""
        text = SGR_RE.sub("", self.buf.decode("utf-8", "replace"))  # widths are visible columns, not escape bytes
        out = [[ln.lstrip("\r\n") for ln in body.split("\x1b[J")[0].split("\x1b[K")][:-1]
               for body in text.split("\x1b[H")[1:] if "\x1b[J" in body]
        return [f for f in out if f]  # the first \x1b[H is the setup clear, not a frame

    def until(self, ok, bound):
        deadline = time.time() + bound
        while time.time() < deadline:
            if ok(self.frames()):
                return True
            r, _, _ = select.select([self.master], [], [], 0.5)
            if r:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                self.buf += chunk
        return ok(self.frames())

    def close(self):
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
            deadline = time.time() + 30
            while self.p.poll() is None and time.time() < deadline:  # keep reading so its last write can't block
                if select.select([self.master], [], [], 0.2)[0]:
                    try:
                        os.read(self.master, 65536)
                    except OSError:
                        break
            if self.p.poll() is None:
                self.p.kill()
            self.p.wait(timeout=30)
        try:
            os.close(self.master)
        except OSError:
            pass


def widest(frame):
    return max(cols(ln) for ln in frame) if frame else 0


class Fit(Extra):
    """In process: a frame drawn for N columns is never wider than N, and the used+rest label survives a narrow pane."""

    def test_no_line_past_the_width_at_40_46_60_120(self):
        m = self.pane.build(NOW)
        for w in (40, 46, 60, 120):
            lines = self.pane.render(m, w, self.pane.UNICODE)
            self.assertEqual([ln for ln in lines if cols(ln) > w], [], w)

    def test_narrow_pane_keeps_the_label(self):
        m = self.pane.build(NOW)
        for w, cells in ((46, 16), (40, 10)):
            row = [ln for ln in self.pane.render(m, w, self.pane.UNICODE) if ln.startswith("api")][0]
            self.assertTrue(row.endswith(" 61k+~61k"), (w, row))  # not cut at the edge
            self.assertIn(" 24k ", row, (w, row))  # 1h still shown at 40
            bar = re.search("[█▓░·>]+", row).group(0)
            self.assertEqual(len(bar), cells, (w, row))
            # the scale stays: 61k of 160k used, 122k with the rest
            self.assertEqual(bar.count("█"), int(round(61000 * cells / 160000)), row)

    def test_a_wide_label_is_kept_whole(self):
        # 10 and more columns: 1.2M used and ~800k left; the bar gives way, the label does not
        m = self.pane.build(NOW)
        big = json.loads(json.dumps([r for r in m["lanes"] if r["name"] == "api-retry-fix"][0]))
        big.update({"name": "big-spender", "soFarOut": 1200000})
        big["rest"]["out"] = 800000
        m["lanes"].insert(0, big)
        for w in (40, 46, 59):
            lines = self.pane.render(m, w, self.pane.UNICODE)
            row = [ln for ln in lines if ln.startswith("big")][0]
            self.assertTrue(row.endswith(" 1.2M+~800k"), (w, row))
            self.assertEqual([ln for ln in lines if cols(ln) > w], [], w)

    def test_hot_is_a_big_hour_not_any_hour(self):
        p = self.pane
        lines = p.render(p.build(NOW), 60, p.UNICODE, color=True)
        hot = "\x1b[1;38;5;%dm" % p._xterm256("#f85149")
        row = lambda name: [ln for ln in lines if name in ln and "█" in ln][0]  # noqa: E731
        self.assertIn(hot + "   24k", row("api-retry-fix"))   # 24k: hot, as the design
        self.assertNotIn(hot, row("pr-review-118"))           # 2k: plain, as the design's 2.0k
        self.assertNotIn(hot, row("release-prep"))            # 400

    def test_very_narrow_drops_the_1h_column_then_one_line(self):
        m = self.pane.build(NOW)
        row = [ln for ln in self.pane.render(m, 30, self.pane.UNICODE) if ln.startswith("api")][0]
        self.assertNotIn("24k", row)
        self.assertTrue(row.endswith(" 61k+~61k"), row)
        for w in (8, 12, 20, 30):
            self.assertEqual([ln for ln in self.pane.render(m, w, self.pane.UNICODE) if cols(ln) > w], [], w)
        self.assertEqual(self.pane.render(m, 8, self.pane.UNICODE), ["FLEET B…"])

    def test_color_adds_escapes_only(self):
        # #649 color: design 5's palette as 256-color SGR; with the escapes taken out it is the plain frame exactly
        m = self.pane.build(NOW)
        for w in (30, 40, 46, 60, 120):
            plain = self.pane.render(m, w, self.pane.UNICODE)
            painted = self.pane.render(m, w, self.pane.UNICODE, color=True)
            self.assertEqual([SGR_RE.sub("", ln) for ln in painted], plain, w)
            self.assertEqual([ln for ln in painted if cols(SGR_RE.sub("", ln)) > w], [], w)
            self.assertTrue(all(ln.endswith("\x1b[0m") or "\x1b[" not in ln for ln in painted), w)  # no style leaks
            self.assertFalse(any("\x1b" in ln for ln in plain), w)

    def test_color_follows_the_design(self):
        p = self.pane
        sgr = lambda hexcode, bold=False: "\x1b[%s38;5;%dm" % ("1;" if bold else "", p._xterm256(hexcode))  # noqa
        self.assertEqual(p._xterm256("#3fb950"), 71)   # work green
        self.assertEqual(p._xterm256("#d29922"), 172)  # wait amber
        self.assertEqual(p._xterm256("#58a6ff"), 75)   # used so far
        lines = p.render(p.build(NOW), 60, p.UNICODE, color=True)
        wait = [ln for ln in lines if "WAITING ON SOMEONE" in ln][0]
        self.assertTrue(wait.startswith(sgr("#d29922", True)), repr(wait))
        row = [ln for ln in lines if "api-retry-fix" in ln and "24k" in ln][0]
        self.assertIn(sgr("#58a6ff") + "█" * 8, row)          # used: blue
        self.assertIn(sgr("#d29922") + "▓" * 7, row)          # projected rest: amber
        self.assertIn(sgr("#d29922") + " 61k+~61k", row)      # the label has a projection
        self.assertIn(sgr("#f85149", True) + "   24k", row)   # 1h out is hot
        self.assertTrue(lines[0].startswith("\x1b[38;5;%d;48;5;%dmFLEET BURN" % (p._xterm256("#0d1117"),
                                                                                 p._xterm256("#c9d1d9"))), lines[0])
        done = [ln for ln in lines if "release-prep" in ln and "done" in ln][0]
        self.assertIn(sgr("#6e7681") + " 88k+done", done)     # nothing left to project: dim

    def test_use_color_rules(self):
        class Tty:
            def isatty(self):
                return True

        class Pipe:
            def isatty(self):
                return False
        saved = {k: os.environ.pop(k, None) for k in ("NO_COLOR", "TERM")}

        def restore():
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
        self.addCleanup(restore)
        self.assertTrue(self.pane.use_color(Tty()))
        self.assertFalse(self.pane.use_color(Pipe()))
        os.environ["NO_COLOR"] = "1"
        self.assertFalse(self.pane.use_color(Tty()))
        os.environ["NO_COLOR"] = ""  # no-color.org: an empty value does not turn color off
        self.assertTrue(self.pane.use_color(Tty()))
        os.environ["TERM"] = "dumb"
        self.assertFalse(self.pane.use_color(Tty()))

    def test_full_layout_from_60(self):
        m = self.pane.build(NOW)
        row = [ln for ln in self.pane.render(m, 60, self.pane.UNICODE) if ln.startswith("api")][0]
        self.assertEqual(len(re.search("[█▓░·>]+", row).group(0)), 20, row)


class FitWatch(Base):
    """On a real pty: the pane's own width with no --width, a resize followed at once, --width still wins."""

    def test_resize_is_followed_before_the_next_refresh(self):
        # --watch 60: on main the next frame comes a minute later, so a frame at the new width within 15s is the fix
        t = Pty(self, ("--watch", "60"), 100)
        self.assertTrue(t.until(lambda fs: len(fs) >= 1, 60), t.buf[-2000:])
        self.assertEqual(widest(t.frames()[0]), 100)  # the rule runs the pane's full width
        winsize(t.master, 46)
        ok = t.until(lambda fs: len(fs) >= 2 and widest(fs[-1]) == 46, 15)
        self.assertTrue(ok, [widest(f) for f in t.frames()])
        self.assertEqual([ln for ln in t.frames()[-1] if cols(ln) > 46], [])
        self.assertTrue(t.frames()[-1][0].startswith("FLEET BURN"), t.frames()[-1][:2])

    def test_pane_under_40_columns_gets_its_own_width(self):
        t = Pty(self, ("--watch", "60"), 32)
        self.assertTrue(t.until(lambda fs: len(fs) >= 1, 60), t.buf[-2000:])
        self.assertEqual(widest(t.frames()[0]), 32)

    def test_width_overrides_the_pane(self):
        t = Pty(self, ("--watch", "60", "--width", "50"), 100)
        self.assertTrue(t.until(lambda fs: len(fs) >= 1, 60), t.buf[-2000:])
        self.assertEqual(widest(t.frames()[0]), 50)
        winsize(t.master, 70)
        self.assertTrue(t.until(lambda fs: len(fs) >= 2, 15), len(t.frames()))
        self.assertEqual(widest(t.frames()[-1]), 50)

    def test_color_on_a_tty_not_with_no_color_or_a_pipe(self):
        t = Pty(self, ("--watch", "60"), 60)
        self.assertTrue(t.until(lambda fs: len(fs) >= 1, 60), t.buf[-2000:])
        self.assertIn(COLOR.encode(), t.buf)
        self.assertEqual(widest(t.frames()[0]), 60)  # the escapes do not count as columns
        n = Pty(self, ("--watch", "60"), 60, NO_COLOR="1")
        self.assertTrue(n.until(lambda fs: len(fs) >= 1, 60), n.buf[-2000:])
        self.assertNotIn(COLOR.encode(), n.buf)
        self.assertNotIn("\x1b[", self.run_pane("--width", "60"))  # a pipe: plain text

    def test_a_stale_columns_does_not_win_over_the_tty(self):
        # one frame, and --watch: $COLUMNS from the shell that started the pane says 200, the pane is 46
        t = Pty(self, (), 46, COLUMNS="200")
        t.until(lambda fs: t.p.poll() is not None, 60)  # keep reading: a small pty buffer blocks the child
        t.until(lambda fs: False, 1)  # and what is left after it exits
        self.assertEqual(t.p.wait(timeout=30), 0)
        lines = [ln.rstrip("\r") for ln in SGR_RE.sub("", t.buf.decode("utf-8", "replace")).split("\n") if ln.strip()]
        self.assertTrue(lines and lines[0].startswith("FLEET BURN"), lines[:2])
        self.assertEqual(max(cols(ln) for ln in lines), 46)
        w = Pty(self, ("--watch", "60"), 46, COLUMNS="200")
        self.assertTrue(w.until(lambda fs: len(fs) >= 1, 60), w.buf[-2000:])
        self.assertEqual(widest(w.frames()[0]), 46)


if __name__ == "__main__":
    unittest.main()
