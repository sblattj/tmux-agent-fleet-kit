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

    def desk(self, *calls):
        """Rows of decisions.jsonl: (id, asker, question[, status])."""
        self.put(os.path.join(self.state, "decisions.jsonl"), "".join(json.dumps(
            {"id": c[0], "from": c[1], "question": c[2], "status": c[3] if len(c) > 3 else "open",
             "at": iso(NOW - 7200), "options": [], "laneCall": True}) + "\n" for c in calls))

    def wait_marker(self, name, path, ids):
        self.put(os.path.join(self.state, "goal-wait", name + ".json"),
                 json.dumps({"lane": name, "goal": path, "goalMtime": os.path.getmtime(path), "calls": ids}))

    def lane(self, name, sid, role="worker", cli="claude", status="live", busy=False, alive=True, **kw):
        """alive=False: on the roster as live, but no Claude session file (no process): fleet burn reads stopped."""
        self.roster[name] = dict({"name": name, "session_id": sid, "role": role, "cli": cli, "status": status,
                                  "at": iso(NOW - 7200)}, **kw)
        if cli == "claude" and status == "live" and alive:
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
        # a parked lane that ended on GOAL WAIT: not pinned, it shows under the parked count with its wait (Q731)
        g = self.goal("parked-waiter", ["P1", "P2"], ["P1"], action="P2: ship it",
                      calls=[{"id": "Q20", "question": "ship it now?", "status": "open"},
                             {"id": "Q21", "question": "answered already", "status": "answered"}])
        self.lane("parked-waiter", "s8", status="parked", goalFile=g)
        self.wait_marker("parked-waiter", g, ["Q20"])
        self.desk(("Q12", "pr-review-118", "approve or needs work?"), ("Q20", "parked-waiter", "ship it now?"))
        # a parked lane with use in the last 24 hours
        self.lane("old-done", "s7", status="parked", goalState="achieved")
        self.usage("s7", (20000, 9000, 40000))
        # desks
        self.lane("ROUTE", "d1", role="route")
        self.usage("d1", (1000, 12000, 30000))
        self.lane("DECIDE", "d2", role="decide")
        self.usage("d2", (2000, 10000, 20000))

    def env(self, **kw):
        e = {a: b for a, b in os.environ.items() if not a.startswith(("FLEET_", "CODEX_", "TMUX", "CLAUDE_", "ANTHROPIC_",
                                                                       "XDG_"))
             and a not in ("COLUMNS", "LINES", "NO_COLOR", "KIRO_HOME")}  # #649: the tty sets width and color; #658: homes
        e.update({"HOME": self.dir, "FLEET_STATE": self.state, "FLEET_CLAUDE_HOME": self.claude,
                  "CODEX_HOME": self.codex, "FLEET_CONFIG_DIR": os.path.join(self.dir, "cfg"),
                  "FLEET_OPENCODE_DATA": os.path.join(self.dir, "opencode"), "KIRO_HOME": os.path.join(self.dir, "kiro"),
                  "FLEET_ROLES_FILE": os.path.join(self.dir, "roles.toml"),
                  "FLEET_TMUX_SOCKET": "burn-pane-test-%d" % os.getpid(), "FLEET_BURN_NOW": iso(NOW), "TZ": "UTC",
                  "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
                  "FLEET_INFO_ACH": "",  # issue #659: the pieces never run a host ach
                  "FLEET_INFO_PIECES_OFF": "oneglance"})  # #856: these drive the five views, so dev mode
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
        self.assertIn("no opencode data", ui)  # issue #658: no store in this home, so no data, said plainly
        self.assertIn("    ? ", ui)  # unknown, never 0
        self.assertTrue(self.lines[self.lines.index(ui) + 1].endswith("[opencode: no usage data]"))
        self.assertNotIn("no usage reader", self.out)

    def test_waiting_lanes_pinned_on_top(self):
        head = self.out[:self.out.index("sofar+rest")]
        self.assertIn("WAITING ON SOMEONE (2)", head)
        self.assertRegex(head, r"(?m)pr-review-118\s+Q12 OPEN SINCE 12-01 approve or n\S*…\s+DECIDE (\?|\d+[mh])$")  # its label first (#1052)
        self.assertRegex(head, r"(?m)release-prep\s+R1 PUBLISH GO\s+ROUTE (\?|\d+[mh])$")
        # the human's calls (DECIDE) before ROUTE's
        self.assertLess(head.index("pr-review-118"), head.index("release-prep"))
        # Q731: a parked lane's wait does not pin; it shows under the parked count, with its wait
        self.assertNotIn("parked-waiter", head)
        tail = self.out[self.out.index("2 parked lanes, 1 still waiting (shown), 1 hidden"):]
        self.assertRegex(tail, r"(?m)^parked-waiter\s+park Q20 OPEN SINCE 12-01 ship it now\?\s+DECIDE$")
        self.assertIn(" WAIT ", self.line("pr-review-118 "))
        self.assertNotIn("WAIT", self.line("cache-bench "))

    def test_parked_desks_and_fleet(self):
        self.assertIn("2 parked lanes, 1 still waiting (shown), 1 hidden\n  24h 9k out  40k c.read\n", self.out)  # #710
        self.assertRegex(self.line("ROUTE "), r"ROUTE\s+idle\s+12k\s+12k Route work")
        self.assertIn("2 calls open", self.line("DECIDE "))
        # out 1h: 24k + 2k + 400 + 6k + 12k (ROUTE) + 10k (DECIDE) = 54.4k; 24h adds 37k+31k+87.6k+12k+9k
        # so far is new data (fleet_burn_extra): ? without the module, a figure with it; the in-process tests pin it
        self.assertRegex(self.out, r"FLEET  1h 54k out  24h 231k out  so far (\?|\S+ \(lower bound\))\n")
        # rest: api 61k, pr-review 1/2 of its 33k since createdAt = 16.5k, the long lane 6k; cache-bench has none
        self.assertIn("rest of all goals ~84k out (lower bound)", self.out)
        self.assertIn("WEEK claude ? no reading in claude-limits.json", self.out)  # issue #658: names the file
        self.assertNotIn("needs status line file", self.out)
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
        self.assertEqual([p["name"] for p in d["pinned"]], ["pr-review-118", "release-prep"])
        self.assertEqual([p["parked"] for p in d["pinned"]], [False, False])
        self.assertEqual(d["pinned"][0]["calls"], [{"id": "Q12", "question": "approve or needs work?", "on": "DECIDE",
                                                    "human": True, "note": None, "label": "OPEN SINCE 12-01"}])
        w = d["parked"]["waits"]
        self.assertEqual([(x["name"], x["state"], x["tabled"]) for x in w], [("parked-waiter", "park", False)])
        self.assertEqual(w[0]["calls"], [{"id": "Q20", "question": "ship it now?", "on": "DECIDE", "human": True, "note": None,
                                          "label": "OPEN SINCE 12-01"}])
        self.assertEqual((d["parked"]["count"], d["parked"]["stopped"]), (2, 0))
        self.assertEqual((d["parked"].get("shown"), d["parked"].get("hidden")), (1, 1))  # #710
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
        self.assertIn("usage: fleet info-pane", self.run_pane("--help"))  # issue #659: the new name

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
        self.assertRegex(text, r"pr-review-118\s+Q12 OPEN SINCE 12-01 approve or n\S*…\s+DECIDE 12m")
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

    def test_twelve_waits_all_show(self):
        # #652: every waiting lane is listed, none folds into "+N more waiting"
        sys.modules["fleet_burn_extra"] = None
        m = self.pane.build(NOW)
        m["pinned"] = [dict(m["pinned"][0], name="waiter-%02d" % i) for i in range(12)]
        text = self.draw(m)
        self.assertNotIn("more waiting", text)
        self.assertEqual([ln.split()[0] for ln in text.splitlines() if ln.startswith("waiter-")],
                         ["waiter-%02d" % i for i in range(12)])
        self.assertIn("WAITING ON SOMEONE (12)", text)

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


def unpend(gfmt):
    """stty -g without PENDIN: the kernel sets that flag itself when canonical mode comes back with input
    pending (the y of qy), so it is no part of the mode the pane saved and restored."""
    pendin = getattr(termios, "PENDIN", 0)
    out = []
    for part in gfmt.split(":"):
        if part.startswith("lflag=") and pendin:
            part = "lflag=%x" % (int(part[6:], 16) & ~pendin)
        out.append(part)
    return ":".join(out)


class BasisMark(unittest.TestCase):
    """#685: the phases label marks an open phase that already used more than a done phase did on average."""

    def setUp(self):
        sys.path.insert(0, LIB)
        self.addCleanup(sys.path.remove, LIB)
        import fleet_burn_pane
        self.label = fleet_burn_pane.basis_label

    def test_mark_only_when_the_open_phase_is_past_the_average(self):
        plain = "2 of 4 phases done, the rest at the same cost each"
        self.assertEqual(self.label(plain, "claude", None), "phases 2/4")
        self.assertEqual(self.label(plain + " (the open phase is past the average)", "claude", None),
                         "phases 2/4 open>avg")


class OpenPhasePastAverage(Base):
    """#685 end to end: the DECIDE example through fleet burn, the extra band and the rendered row."""

    def build(self):
        g = {"goal": "work on long-phase", "createdAt": iso(NOW - 9000), "nextAction": "P3: the long one",
             "phases": [{"id": p, "title": p} for p in ("P1", "P2", "P3", "P4")],
             "done": [{"phase": "P1", "at": iso(NOW - 7000)}, {"phase": "P2", "at": iso(NOW - 5000)}],
             "openCalls": []}
        self.lane("long-phase", "s1", busy=True,
                  goalFile=self.put(os.path.join(self.goals, "long-phase.json"), json.dumps(g)))
        self.usage("s1", (8000, 28800, 0), (6000, 8800, 0), (3000, 186800, 0))

    def test_row_shows_the_mark_and_the_per_phase_rest(self):
        out = self.run_pane("--width", "60")
        lines = out.splitlines()
        row = [ln for ln in lines if ln.startswith("long-phase ")]
        self.assertTrue(row, out)
        self.assertIn("224k+~19k", row[-1])  # was 224k+~224k
        nxt = lines[lines.index(row[-1]) + 1]
        self.assertIn("[phases 2/4 open>avg", nxt)
        self.assertEqual([ln for ln in lines if cols(ln) > 60], [])
        narrow = self.run_pane("--width", "40").splitlines()
        self.assertEqual([ln for ln in narrow if cols(ln) > 40], [])


class Pty:
    """`fleet burn-pane` on a pty that is its controlling tty, so a TIOCSWINSZ on the master makes the kernel send it
    SIGWINCH, as tmux does when it resizes a pane. Reads the master all the time (a full pty blocks the child)."""

    def __init__(self, test, args, cols, rows=50, argv=None, **env):
        test.write_roster()
        self.master, slave = pty.openpty()
        self.tty = os.ttyname(slave)
        winsize(slave, cols, rows)

        def ctty():
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        self.spawned = time.monotonic()  # #847: the child's first --watch refresh is due no sooner than this + SECS
        self.p = subprocess.Popen(argv or [FLEET, "burn-pane"] + list(args), env=test.env(TERM="xterm", **env),
                                  stdin=slave, stdout=slave, stderr=slave, start_new_session=True, preexec_fn=ctty,
                                  close_fds=True)
        os.close(slave)
        self.buf = b""
        test.addCleanup(self.close)

    def frames(self):
        """Every finished frame so far, as lists of lines (the pty turns \n into \r\n)."""
        text = SGR_RE.sub("", self.buf.decode("utf-8", "replace"))  # widths are visible columns, not escape bytes
        out = [[ln.lstrip("\r\n") for ln in body.split("\x1b[J")[0].split("\x1b[K")][:-1]
               for body in text.split("\x1b[H")[1:] if "\x1b[J" in body]
        return [f for f in out if f]  # the first \x1b[H is the setup clear, not a frame

    def until(self, ok, bound=None, at=None):
        """Read until ok(frames) holds; give up after bound seconds, or at the time.monotonic() deadline at."""
        deadline = at if at is not None else time.monotonic() + bound
        while time.monotonic() < deadline:
            if ok(self.frames()):
                return True
            r, _, _ = select.select([self.master], [], [], max(0.0, min(0.5, deadline - time.monotonic())))
            if r:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:  # Linux: EIO once the last slave fd closes
                    chunk = b""
                if not chunk:
                    self.reap(deadline)
                    break
                self.buf += chunk
        return ok(self.frames())

    def reap(self, deadline):
        """The pty has closed, so nothing more will be drawn. Wait for the child with what is left of the bound: on
        Linux the master reads EIO while the child is still exiting, before poll() can see it, so an exit check
        made at that moment would fail long before its bound (#682)."""
        try:
            self.p.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass

    def seen(self):
        """What a failed wait shows (#847): seconds since the spawn, each frame's width, the exit code, the tail."""
        return {"secs": round(time.monotonic() - self.spawned, 2), "widths": [widest(f) for f in self.frames()],
                "rc": self.p.poll(), "tail": self.buf[-600:]}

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
    """On a real pty: the pane's own width with no --width, a resize followed at once, --width still wins.

    #847: no wait here is a fixed guess at how fast a loaded box reads. The pane's first --watch refresh is due SECS
    after its first read ends, so never before Pty.spawned + SECS: a frame at the new width seen before then can only
    come from the resize. That deadline is the bound; FIRST, how long the first frame may take, is only liveness."""
    SECS, FIRST = 120, 120

    def test_resize_is_followed_before_the_next_refresh(self):
        # on main the next frame came a whole --watch later, so a frame at the new width before that is the fix
        t = Pty(self, ("--watch", str(self.SECS)), 100)
        self.assertTrue(t.until(lambda fs: len(fs) >= 1, self.FIRST), t.seen())
        self.assertEqual(widest(t.frames()[0]), 100, t.seen())  # the rule runs the pane's full width
        winsize(t.master, 46)
        ok = t.until(lambda fs: len(fs) >= 2 and widest(fs[-1]) == 46, at=t.spawned + self.SECS)
        self.assertTrue(ok, t.seen())
        self.assertEqual([ln for ln in t.frames()[-1] if cols(ln) > 46], [])
        self.assertTrue(t.frames()[-1][1].startswith("INFO"), t.frames()[-1][:2])  # #659: the info pane (#717: row 0
        # is the focusbar)

    def test_pane_under_40_columns_gets_its_own_width(self):
        t = Pty(self, ("--watch", "60"), 32)
        self.assertTrue(t.until(lambda fs: len(fs) >= 1, self.FIRST), t.seen())
        self.assertEqual(widest(t.frames()[0]), 32, t.seen())

    def test_width_overrides_the_pane(self):
        t = Pty(self, ("--watch", str(self.SECS), "--width", "50"), 100)
        self.assertTrue(t.until(lambda fs: len(fs) >= 1, self.FIRST), t.seen())
        self.assertEqual(widest(t.frames()[0]), 50, t.seen())
        winsize(t.master, 70)
        self.assertTrue(t.until(lambda fs: len(fs) >= 2, at=t.spawned + self.SECS), t.seen())
        self.assertEqual(widest(t.frames()[-1]), 50, t.seen())

    def test_color_on_a_tty_not_with_no_color_or_a_pipe(self):
        t = Pty(self, ("--watch", "60"), 60)
        self.assertTrue(t.until(lambda fs: len(fs) >= 1, self.FIRST), t.seen())
        self.assertIn(COLOR.encode(), t.buf)
        self.assertEqual(widest(t.frames()[0]), 60, t.seen())  # the escapes do not count as columns
        n = Pty(self, ("--watch", "60"), 60, NO_COLOR="1")
        self.assertTrue(n.until(lambda fs: len(fs) >= 1, self.FIRST), n.seen())
        self.assertNotIn(COLOR.encode(), n.buf)
        self.assertNotIn("\x1b[", self.run_pane("--width", "60"))  # a pipe: plain text

    def test_a_stale_columns_does_not_win_over_the_tty(self):
        # one frame, and --watch: $COLUMNS from the shell that started the pane says 200, the pane is 46
        t = Pty(self, (), 46, COLUMNS="200")
        t.until(lambda fs: t.p.poll() is not None, self.FIRST)  # keep reading: a small pty buffer blocks the child
        t.until(lambda fs: False, 1)  # and what is left after it exits
        self.assertEqual(t.p.wait(timeout=30), 0)
        lines = [ln.rstrip("\r") for ln in SGR_RE.sub("", t.buf.decode("utf-8", "replace")).split("\n") if ln.strip()]
        self.assertTrue(lines and lines[0].startswith("FLEET BURN"), lines[:2])
        self.assertEqual(max(cols(ln) for ln in lines), 46)
        w = Pty(self, ("--watch", "60"), 46, COLUMNS="200")
        self.assertTrue(w.until(lambda fs: len(fs) >= 1, self.FIRST), w.seen())
        self.assertEqual(widest(w.frames()[0]), 46, w.seen())


# ---------------------------------------------------------------- #652: keys, cursor, detail, legend, focus, title

class Keys(Extra):
    """In process: the key parser, the cursor and its detail, the legend, the quit prompt, the hourly series."""

    def setUp(self):
        super().setUp()
        sys.modules["fleet_burn_extra"] = None
        self.m = self.pane.build(NOW)

    def screen(self, st, width=60, rows=30, color=False):
        return self.pane.screen(self.m, width, rows, self.pane.UNICODE, st, color=color)

    def sep(self, lines):
        hit = [ln for ln in lines if ln.startswith("-- ")]
        self.assertEqual(len(hit), 1, lines)
        return hit[0].split()[1]

    def test_parse_keys(self):
        p = self.pane.parse_keys
        self.assertEqual(p(b"jkgG? q\r\x03\x7f"), (["j", "k", "g", "G", "?", " ", "q", "enter", "ctrl-c", "backspace"],
                                                  b""))
        self.assertEqual(p(b"\x1b[A\x1b[B\x1bOA\x1bOB\x1b[5~\x1b[6~\x1b[H\x1b[F\x1b[1~\x1b[4~\x1b[I\x1b[O"),
                         (["up", "down", "up", "down", "pgup", "pgdn", "home", "end", "home", "end", "focus-in",
                           "focus-out"], b""))
        # an unknown sequence is swallowed whole: its 1;5 bytes are no keys; a letter ends it, as on a terminal
        self.assertEqual(p(b"\x1b[1;5D"), (["unknown"], b""))
        self.assertEqual(p(b"\x1b[1;5jG"), (["unknown", "G"], b""))
        self.assertEqual(p(b"\x1b[200~"), (["unknown"], b""))
        self.assertEqual(p(b"j\x1b[5"), (["j"], b"\x1b[5"))  # unfinished: waits for the rest
        self.assertEqual(p(b"\x1b"), ([], b"\x1b"))
        self.assertEqual(p(b"\x1bx"), (["esc", "x"], b""))
        self.assertEqual(p("é".encode()), (["unknown", "unknown"], b""))

    def test_cursor_moves_over_waits_lanes_and_desks(self):
        st = self.pane.new_state()
        rows = self.pane.items(self.m)
        self.assertEqual(rows[0], "pin:" + self.m["pinned"][0]["name"])
        self.assertEqual(rows[-1], "desk:" + self.m["desks"][-1]["name"])
        self.assertEqual(len(rows), len(self.m["pinned"]) + len(self.m["lanes"]) + len(self.m["parked"]["waits"])
                         + len(self.m["desks"]))
        self.assertIn("lane:parked-waiter", rows)  # a parked lane's wait row takes the cursor too
        self.screen(st)
        self.assertEqual(st["sel"], rows[0])
        self.pane.apply("j", st, self.m)
        self.assertEqual(st["sel"], rows[1])
        self.pane.apply("down", st, self.m)
        self.pane.apply("k", st, self.m)
        self.assertEqual(st["sel"], rows[1])
        self.pane.apply("G", st, self.m)
        self.assertEqual(st["sel"], rows[-1])
        self.pane.apply("j", st, self.m)
        self.assertEqual(st["sel"], rows[-1])  # stops at the end
        self.pane.apply("g", st, self.m)
        self.assertEqual(st["sel"], rows[0])
        for t in ("x", "unknown", "esc", "Z", "1"):  # stray keys do nothing
            self.assertIsNone(self.pane.apply(t, st, self.m))
        self.assertEqual(st["sel"], rows[0])

    def test_short_pane_scrolls_as_one_list_and_keeps_the_cursor_in_sight(self):
        st = self.pane.new_state()
        names = []
        for _ in self.pane.items(self.m):
            lines = self.screen(st, rows=20)
            self.assertLessEqual(len(lines), 20)
            self.assertTrue(lines[0].startswith("FLEET BURN"), lines[0])
            self.assertIn("j/k move", lines[1])
            self.assertNotIn("more lanes", "\n".join(lines))
            self.assertNotIn("more waiting", "\n".join(lines))
            name = st["sel"].split(":", 1)[1]
            self.assertEqual(self.sep(lines), name)
            # its row is in sight (the cursor row is in reverse video even with no color)
            self.assertTrue(any(SGR_RE.sub("", ln).startswith(name[:6]) for ln in lines[2:]), (name, lines))
            self.assertRegex([ln for ln in lines if ln.startswith("-- ")][0], r" \d+-\d+/\d+ $")  # where we are
            names.append(name)
            self.pane.apply("j", st, self.m)
        self.assertIn("DECIDE", names)
        self.assertIn("? keys", self.screen(st, rows=20)[-1])
        self.pane.apply("G", st, self.m)
        self.assertTrue(any(ln.startswith("FLEET ") for ln in self.screen(st, rows=20)))  # the total scrolls in

    def test_detail_has_the_four_kinds_never_summed(self):
        st = self.pane.new_state()
        st["sel"] = "lane:api-retry-fix"
        text = "\n".join(self.screen(st, rows=49))
        self.assertIn("doing P3: add a retry test for 429 replies", re.sub(" +", " ", text))
        self.assertIn("phase 2 of 4 done", text)
        self.assertRegex(text, r"(?m)^ +in +c\.write +c\.read +out$")
        # in 10+10, no cache write, 100k+50k cache reads, 37k+24k out; the last hour: the 600 s message only
        self.assertRegex(text, r"(?m)^  so far +20 +0 +150k +61k$")
        self.assertRegex(text, r"(?m)^  1h +10 +0 +50k +24k$")
        self.assertRegex(text, r"(?m)^  rest +20 +0 +150k +61k$")  # 2 of 4 phases: the same again
        self.assertIn("basis 2 of 4 phases done, the rest at the same cost each", re.sub(" +", " ", text))
        self.assertNotIn("211k", text)  # 20 + 0 + 150k + 61k: the kinds are never summed
        st["sel"] = "lane:ui-sketch"  # opencode: no reader, every kind unknown
        text = "\n".join(self.screen(st, rows=49))
        self.assertRegex(text, r"(?m)^  so far +\? +\? +\? +\?$")
        self.assertIn("?  (no transcript to read)", text)
        st["sel"] = "desk:ROUTE"
        text = "\n".join(self.screen(st, rows=49))
        self.assertRegex(text, r"(?m)^  24h +10 +0 +30k +12k$")
        self.assertIn("a desk has no goal", text)
        self.assertIn("out per hour, this desk", text)

    def test_detail_of_a_parked_waiter_shows_its_call(self):
        st = self.pane.new_state()
        st["sel"] = "lane:parked-waiter"
        text = "\n".join(self.screen(st, rows=49))
        self.assertIn("Q20 OPEN SINCE 12-01 ship it now? (DECIDE)", text)
        self.assertIn("phase 1 of 2 done, parked", text)
        self.assertIn("no live process: no rest projection", text)
        self.assertNotRegex(text, r"(?m)^  rest ")
        self.assertNotIn("Q21", text)  # answered
        self.assertIn("enter: fleet attach parked-waiter", text)

    def test_hourly_series_per_lane_and_fleet(self):
        lane = {r["name"]: r for r in self.m["lanes"]}
        # NOW is 12:00:00; out 37k at 10:36, 24k at 11:50; nothing yet in the 12:00 hour
        self.assertEqual(lane["api-retry-fix"]["outByHour"], [0] * 9 + [37000, 24000, 0])
        self.assertIsNone(lane["ui-sketch"]["outByHour"])  # no reader: unknown, not a row of zeros
        f = self.m["fleet"]["outByHour"]
        self.assertEqual(len(f), 24)
        # every out in the fixture: 61k + 33k + 88k + 12k + 6k lanes, 9k parked, 12k + 10k desks
        self.assertEqual(sum(f), 231000)
        self.assertEqual(self.pane.spark([0] * 9 + [37000, 24000, 0], self.pane.UNICODE), "▁" * 9 + "█▆▁")
        self.assertIsNone(self.pane.spark(None, self.pane.UNICODE))
        st = self.pane.new_state()
        st["sel"] = "lane:api-retry-fix"
        text = "\n".join(self.screen(st, rows=49))
        self.assertIn("▁" * 9 + "█▆▁  peak 37k at ", text)
        self.assertIn("fleet out per hour, last 24h", text)

    def test_fleet_burn_json_is_unchanged_without_hours(self):
        import fleet_burn
        d = fleet_burn.report(NOW)
        self.assertNotIn("outByHour", d["totals"])
        self.assertFalse(any("outByHour" in r for r in d["lanes"] + d["desks"]))

    def test_legend_covers_glyphs_tags_columns_units_and_keys(self):
        for g in (self.pane.UNICODE, self.pane.ASCII):
            for w in (40, 60, 120):
                lines = [str(ln) for ln in self.pane.legend_lines(w, g)]
                self.assertEqual([ln for ln in lines if cols(ln) > w], [], w)
                text = "\n".join(lines)
                flat = " ".join(text.split())  # a phrase may wrap at 40 columns
                for want in (g["used"], g["rest"], g["band"], g["empty"], g["clip"], "Q<n>", "A<n>", "R<n>",
                             "DECIDE", "AUTH", "ROUTE", "WAIT", "dlg", "idle", "park", "1h", "so far+rest",
                             "c.read", "k = 1,000", "never zero", "160k", "phases n/m", "median N", "FOCUSED",
                             "tabl", "stopped", "no rest projection"):
                    self.assertIn(want, flat, (w, want))
                for _, keys, _ in self.pane.KEYS:
                    self.assertIn(keys.split()[0], text)
            if g is self.pane.ASCII:
                "\n".join(str(ln) for ln in self.pane.legend_lines(60, g)).encode("ascii")

    def test_question_mark_toggles_the_legend_and_it_scrolls(self):
        st = self.pane.new_state()
        self.screen(st, rows=20)
        self.pane.apply("?", st, self.m)
        lines = self.screen(st, rows=20)
        self.assertTrue(lines[2].startswith("LEGEND"), lines[:3])
        self.assertLessEqual(len(lines), 20)
        self.pane.apply("j", st, self.m)
        self.assertFalse(self.screen(st, rows=20)[2].startswith("LEGEND"))  # scrolled a line
        self.pane.apply("G", st, self.m)
        self.assertIn("other keys do nothing", "\n".join(self.screen(st, rows=20)))
        self.pane.apply("esc", st, self.m)
        self.assertFalse(st["legend"])
        self.pane.apply("?", st, self.m)
        self.pane.apply("?", st, self.m)
        self.assertFalse(any(ln.startswith("LEGEND") for ln in self.screen(st, rows=20)))

    def test_quit_asks_and_only_y_ends(self):
        st = self.pane.new_state()
        for first in ("q", "ctrl-c"):
            self.assertIsNone(self.pane.apply(first, st, self.m))
            self.assertEqual(self.screen(st)[-1], "quit? y/n")
            self.assertIsNone(self.pane.apply("n", st, self.m))
            self.assertNotEqual(self.screen(st)[-1], "quit? y/n")
            self.pane.apply(first, st, self.m)
            self.assertIsNone(self.pane.apply("ctrl-c", st, self.m))  # a second stray Ctrl-C cancels, never quits
        self.pane.apply("q", st, self.m)
        self.assertEqual(self.pane.apply("y", st, self.m), "exit")

    def test_every_screen_fits_and_color_adds_escapes_only(self):
        for legend in (False, True):
            for w in (12, 30, 40, 60, 120):
                for rows in (4, 8, 12, 20, 49):
                    st = self.pane.new_state()
                    st["legend"], st["focus"] = legend, True
                    self.pane.apply("j", st, self.m)
                    plain = self.screen(st, w, rows)
                    st2 = dict(st)
                    painted = self.screen(st2, w, rows, color=True)
                    self.assertLessEqual(len(plain), rows, (w, rows))
                    self.assertEqual([ln for ln in plain if cols(SGR_RE.sub("", ln)) > w], [], (w, rows, legend))
                    self.assertEqual([SGR_RE.sub("", ln).rstrip() for ln in painted],
                                     [SGR_RE.sub("", ln).rstrip() for ln in plain], (w, rows))

    def test_cursor_row_and_focus_are_obvious(self):
        p = self.pane
        st = p.new_state()
        st["focus"] = True
        lines = self.screen(st, color=True)
        bright, calm = "48;5;%dm" % p.SEL_BG[True], "48;5;%dm" % p.SEL_BG[False]
        self.assertTrue(SGR_RE.sub("", lines[1]).startswith("FOCUSED"), lines[1])
        self.assertIn("48;5;%dm" % p._xterm256("#1f6f3f"), lines[1])  # the key line lights up
        self.assertTrue(any(bright in ln for ln in lines))
        st["focus"] = False
        lines = self.screen(st, color=True)
        self.assertFalse(SGR_RE.sub("", lines[1]).startswith("FOCUSED"))
        self.assertTrue(any(calm in ln for ln in lines))
        self.assertFalse(any(bright in ln for ln in lines))
        plain = self.screen(dict(st, focus=True))  # NO_COLOR: reverse video for the cursor, no color
        self.assertTrue(any(ln.startswith("\x1b[7m") for ln in plain))
        self.assertFalse(any(COLOR in ln for ln in plain))
        self.assertTrue(plain[1].startswith("FOCUSED"))


def stub(path, body):
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)
    return path


def sep_name(frame):
    hit = [ln for ln in frame if ln.startswith("-- ")]
    return hit[0].split()[1] if hit else None


class PtyKeys(Base):
    """On a real pty: keys move the cursor and open the legend, q and Ctrl-C only ask, the tty comes back."""

    def wait_for(self, t, ok, bound=20):
        self.assertTrue(t.until(lambda fs: bool(fs) and ok(fs[-1]), bound),
                        t.frames()[-1] if t.frames() else t.buf[-2000:])
        return t.frames()[-1]

    def press(self, t, keys):
        os.write(t.master, keys)

    def test_keys_scroll_legend_and_stray_keys_do_not_exit(self):
        t = Pty(self, ("--watch", "60"), 60, rows=20)
        first = self.wait_for(t, lambda f: sep_name(f), 60)
        self.assertIn("j/k select", first[-1])  # #659: the info pane's key line is its last line
        start = sep_name(first)
        self.press(t, b"j")
        second = sep_name(self.wait_for(t, lambda f: sep_name(f) != start))
        self.press(t, b"4G")  # the desks are view 4 now
        self.wait_for(t, lambda f: sep_name(f) == "DECIDE")
        self.press(t, b"1")  # back to lanes: its own selection kept
        self.wait_for(t, lambda f: sep_name(f) == second)
        self.press(t, b"g")
        self.wait_for(t, lambda f: sep_name(f) == start)
        self.press(t, b"?")
        self.wait_for(t, lambda f: f[4].startswith("  1-5, tab"))  # #717: below the focusbar row
        self.press(t, b"?")
        self.wait_for(t, lambda f: sep_name(f) == start)
        for stray in (b"q", b"\x03"):  # each asks; anything but y keeps the pane
            self.press(t, stray)
            self.wait_for(t, lambda f: any(ln.startswith("quit? y/n") for ln in f))
            self.press(t, b"n")
            self.wait_for(t, lambda f: not any(ln.startswith("quit?") for ln in f))
            self.assertIsNone(t.p.poll())
        self.press(t, b"gx\x1a\x1c\x13z")  # Ctrl-Z, Ctrl-\, Ctrl-S: bytes now, no suspend, quit or freeze
        winsize(t.master, 60, 16)  # keys still work after a resize
        self.wait_for(t, lambda f: len(f) <= 15)
        self.press(t, b"j")
        self.wait_for(t, lambda f: sep_name(f) == second)
        self.assertIsNone(t.p.poll())
        self.press(t, b"qy")
        self.assertTrue(t.until(lambda fs: t.p.poll() is not None, 20))
        self.assertEqual(t.p.wait(timeout=10), 0)

    def tty_run(self, how):
        """The pane under sh, which prints stty -g before and after on the same tty; how ends it."""
        before, after, during = (os.path.join(self.dir, n) for n in ("before", "after", "during"))
        argv = ["/bin/sh", "-c", 'trap "" TERM HUP; stty -g > "$1"; "$2" burn-pane --watch 60; rc=$?; '
                'stty -g > "$3"; exit $rc', "sh", before, FLEET, after]
        t = Pty(self, (), 60, rows=20, argv=argv)
        self.wait_for(t, lambda f: sep_name(f), 60)
        fd = os.open(t.tty, os.O_RDWR | os.O_NOCTTY)
        try:
            mode = termios.tcgetattr(fd)
        finally:
            os.close(fd)
        with open(during, "w") as f:
            f.write("icanon=%d echo=%d isig=%d" % (bool(mode[3] & termios.ICANON), bool(mode[3] & termios.ECHO),
                                                    bool(mode[3] & termios.ISIG)))
        how(t)
        self.assertTrue(t.until(lambda fs: t.p.poll() is not None, 30), t.buf[-500:])
        with open(before) as b, open(after) as a, open(during) as d:
            return unpend(b.read().strip()), unpend(a.read().strip()), d.read(), t.p.wait(timeout=10)

    def test_tty_mode_is_restored_on_quit_and_on_sigterm(self):
        b, a, d, rc = self.tty_run(lambda t: self.press(t, b"qy"))
        self.assertEqual(d, "icanon=0 echo=0 isig=0")  # the check can fail: the mode did change while it ran
        self.assertEqual((a, rc), (b, 0))
        b, a, d, rc = self.tty_run(lambda t: os.killpg(t.p.pid, signal.SIGTERM))
        self.assertEqual(d, "icanon=0 echo=0 isig=0")
        self.assertEqual((a, rc), (b, 0))

    def test_enter_jumps_and_r_swaps_route(self):
        log = os.path.join(self.dir, "fleet.log")
        fake = stub(os.path.join(self.dir, "fake-fleet"), 'echo "$*" >> "%s"\n' % log)
        t = Pty(self, ("--watch", "60"), 60, rows=30, FLEET_BURN_PANE_FLEET=fake)
        first = sep_name(self.wait_for(t, lambda f: sep_name(f), 60))
        self.press(t, b"\r")
        self.wait_for(t, lambda f: "fleet attach %s: done" % first in f[-2])  # #659: the status line
        self.press(t, b"4G\r")
        self.wait_for(t, lambda f: "fleet attach DECIDE: done" in f[-2])
        self.press(t, b"r")
        self.wait_for(t, lambda f: "fleet desks layout swap-route: done" in f[-2])
        with open(log) as f:
            self.assertEqual(f.read().splitlines(), ["attach " + first, "attach DECIDE", "desks layout swap-route"])

    def test_title_and_focus_from_its_own_tmux_pane(self):
        bin_dir = os.path.join(self.dir, "stub-bin")
        os.makedirs(bin_dir)
        log, focus = os.path.join(self.dir, "tmux.log"), os.path.join(self.dir, "focus")
        with open(focus, "w") as f:
            f.write("1 1 1\n")
        stub(os.path.join(bin_dir, "tmux"), 'echo "$*" >> "%s"\ncase "$*" in *display-message*) cat "%s";; esac\n'
             % (log, focus))
        sock = os.path.join(self.dir, "own-sock")
        t = Pty(self, ("--watch", "60"), 60, rows=30, PATH=bin_dir + os.pathsep + os.environ["PATH"],
                TMUX=sock + ",1,0", TMUX_PANE="%99", FLEET_TMUX_SOCKET="some-other-server",
                FLEET_INFO_PIECES_OFF="oneglance,deskdown")  # #995: the desks read asks the fleet's own server
        self.wait_for(t, lambda f: "FOCUSED" in f[0], 60)  # #717: the top row
        with open(focus, "w") as f:
            f.write("0 1 1\n")  # another pane is active now
        self.wait_for(t, lambda f: not f[0].strip() and "j/k select" in f[-1])
        with open(log) as f:
            calls = f.read().splitlines()
        self.assertEqual([c for c in calls if "select-pane" in c], ["-u -S %s select-pane -t %%99 -T INFO" % sock])  # #659
        # issue #683: the info pane puts the kit's key-count hooks on its own server, globally, at their own index
        # issue #811: they go in as one tmux command list (one logged call), so read every set-hook -g in each call
        hooks = [c for c in calls if " set-hook -g " in c]
        self.assertEqual(sorted(n for c in calls for n in re.findall(r"(?:^| )set-hook -g (\S+)", c)),
                         ["after-paste-buffer[683]", "after-pipe-pane[683]", "after-send-keys[683]",
                          "after-set-hook[683]", "after-set-option[683]"], calls)
        self.assertTrue(all(c.startswith("-u -S %s " % sock) for c in calls), calls)
        # the rest aim at the pane, or read and reset the server-wide pieces of its key mark (hooks, tamper, prefix)
        server = re.compile(r" (set-hook|show-hooks|show-options|set-option) -g")
        self.assertTrue(all("%99" in c or server.search(c) for c in calls if c not in hooks), calls)
        # focus events (tmux focus-events on) win over the poll
        self.press(t, b"\x1b[I")
        self.wait_for(t, lambda f: "FOCUSED" in f[0])
        self.press(t, b"\x1b[O")
        self.wait_for(t, lambda f: not f[0].strip())

    def test_no_tmux_calls_outside_tmux(self):
        bin_dir = os.path.join(self.dir, "stub-bin")
        os.makedirs(bin_dir)
        log = os.path.join(self.dir, "tmux.log")
        stub(os.path.join(bin_dir, "tmux"), 'echo "$*" >> "%s"\n' % log)
        t = Pty(self, ("--watch", "60"), 60, rows=30, PATH=bin_dir + os.pathsep + os.environ["PATH"],
                FLEET_INFO_PIECES_OFF="oneglance,deskdown")  # #995: the desks read asks the fleet's own server
        first = self.wait_for(t, lambda f: sep_name(f), 60)
        self.assertFalse(first[0].strip())  # unknown focus: calm, the bar row blank (#717)
        self.press(t, b"\x1b[I")  # a terminal that reports focus
        self.wait_for(t, lambda f: "FOCUSED" in f[0])
        self.assertFalse(os.path.exists(log))

    def test_no_keys_on_a_pipe(self):
        out, rc, err = frames(self, self.env(), 1)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("\x1b[?1004h", out)
        self.assertNotIn("j/k move", out)


class PtySimpleMode(Base):
    """#856: with piece oneglance on (the default), the real watch loop opens on the one-glance view; d, t and a
    wheel event work through watch_keys, and no frame is taller than the pane. tmux is a stub: nothing here reaches
    a real server."""

    wait_for, press = PtyKeys.wait_for, PtyKeys.press

    def test_opens_simple_and_keys_switch(self):
        bin_dir = os.path.join(self.dir, "stub-bin")
        os.makedirs(bin_dir)
        stub(os.path.join(bin_dir, "tmux"), "exit 1\n")
        rows = 30
        t = Pty(self, ("--watch", "60"), 60, rows=rows, PATH=bin_dir + os.pathsep + os.environ["PATH"],
                FLEET_INFO_PIECES_OFF="", FLEET_INFO_COST_CMD="", TMUX_TMPDIR=os.path.join(self.dir, "tmx"))
        self.wait_for(t, lambda f: any(ln.startswith("NEEDS YOU") for ln in f), 60)
        self.press(t, b"d")
        self.wait_for(t, lambda f: any("[1 lanes]" in ln for ln in f))
        self.press(t, b"d")
        self.wait_for(t, lambda f: any(ln.startswith("NEEDS YOU") for ln in f))
        self.press(t, b"t")
        self.wait_for(t, lambda f: any(ln.startswith("TOKENS BY YOUR YES") for ln in f))
        self.press(t, b"\x1b[<64;10;10M")  # a wheel event is eaten, not typed
        self.press(t, b"t")
        self.wait_for(t, lambda f: any("last 24h" in ln for ln in f))
        self.press(t, b"t")
        self.wait_for(t, lambda f: any(ln.startswith("NEEDS YOU") for ln in f))
        self.assertEqual([len(f) for f in t.frames() if len(f) > rows], [], "no frame taller than the pane")
        self.assertEqual([ln for f in t.frames() for ln in f if cols(ln) > 60], [], "no line wider than the pane")
        self.assertIsNone(t.p.poll())
        self.press(t, b"qy")
        self.assertTrue(t.until(lambda fs: t.p.poll() is not None, 20))
        self.assertEqual(t.p.wait(timeout=10), 0)


class DeadAndTabled(Extra):
    """Q731: a lane with no live process (stopped, or parked) never pins and never sits in the ranking with a rest
    projection; it is counted with the parked lanes and its wait shows under that count. A tabled lane shows tabled
    with its until time, not as waiting on ROUTE."""

    def build(self):
        super().build()
        # dead-probe: on the roster as live, no process (stopped); its old goal still waits on ROUTE; 23k out today
        g = self.goal("dead-probe", ["P1", "P2"], ["P1"], action="P2: probe the gate",
                      calls=[{"id": "R5", "question": "PUBLISH GO", "status": "open"}])
        self.lane("dead-probe", "s9", alive=False, goalFile=g)
        self.wait_marker("dead-probe", g, ["R5"])
        self.usage("s9", (5000, 20000, 0), (600, 3000, 0))
        # tabled-live: live, a goal wait on ROUTE, and its work tabled until NOW + 3h
        g = self.goal("tabled-live", ["P1", "P2"], ["P1"], action="P2: rerun at night",
                      calls=[{"id": "R6", "question": "test slot", "status": "open"}])
        self.lane("tabled-live", "s10", goalFile=g)
        self.wait_marker("tabled-live", g, ["R6"])
        self.table("tabled-live", {"kind": "time", "ref": iso(NOW + 3 * 3600)})
        # tabled-parked: parked, its work tabled until a call is answered
        self.lane("tabled-parked", "s11", status="parked",
                  goalFile=self.goal("tabled-parked", ["P1"], [], action="P1: pick it up"))
        self.table("tabled-parked", {"kind": "call-answered", "ref": "Q30"})

    def table(self, owner, trigger):
        tid = "T" + hashlib.md5(owner.encode()).hexdigest()
        self.put(os.path.join(self.state, "table", tid + ".json"), json.dumps(
            {"id": tid, "kind": "work", "owner": owner, "state": "tabled", "title": "later", "trigger": trigger,
             "at": iso(NOW - 600), "reason": "r", "next": "n"}))

    def test_fleet_so_far_sums_when_every_lane_is_known(self):  # Extra's, with this class's live lanes
        self.fake(lambda now, sd: {n: {"so_far_total": 1000} for n in
                                   ("api-retry-fix", "pr-review-118", "release-prep", "cache-bench", "ui-sketch",
                                    LONG, "tabled-live")})
        f = self.pane.build(NOW)["fleet"]
        self.assertEqual((f["soFarOut"], f["soFarLowerBound"]), (7000, False))  # dead-probe is no live lane

    def setUp(self):
        super().setUp()
        sys.modules["fleet_burn_extra"] = None
        self.m = self.pane.build(NOW)
        self.text = self.draw(self.m)

    def test_a_dead_lane_is_not_pinned_and_shows_under_parked_with_its_wait(self):
        self.assertNotIn("dead-probe", [p["name"] for p in self.m["pinned"]])
        head = self.text[:self.text.index("sofar+rest")]
        self.assertNotIn("dead-probe", head)
        self.assertIn("WAITING ON SOMEONE (2)", head)  # pr-review-118 and release-prep, the live waiters
        w = {x["name"]: x for x in self.m["parked"]["waits"]}
        self.assertEqual((w["dead-probe"]["state"], w["dead-probe"]["reason"]), ("stop", "R5 PUBLISH GO"))
        tail = self.text[self.text.index("4 parked (1 stopped), 3 shown, 1 hidden"):]
        self.assertRegex(tail, r"(?m)^dead-probe\s+stop R5 PUBLISH GO\s+ROUTE$")

    def test_a_dead_lane_leaves_the_ranking_and_has_no_projection(self):
        self.assertNotIn("dead-probe", [r["name"] for r in self.m["lanes"]])
        ranking = self.text[self.text.index("sofar+rest"):self.text.index("4 parked (1 stopped)")]
        self.assertNotIn("dead-probe", ranking)
        row = {r["name"]: r for r in self.m["parked"]["lanes"]}["dead-probe"]
        self.assertEqual((row["state"], row["burnState"], row["rest"], row["kinds"]["rest"]),
                         ("stop", "stopped", None, None))
        p = self.m["parked"]
        # old-done, dead-probe, parked-waiter, tabled-parked; 24h out: old-done 9k + dead-probe 23k
        self.assertEqual((p["count"], p["stopped"], p["h24Out"]), (4, 1, 32000))
        self.assertIn("4 parked (1 stopped), 3 shown, 1 hidden\n  24h 32k out  40k c.read\n", self.text)  # #710: 60 cols
        wide = "\n".join(self.pane.render(self.m, 100, self.pane.UNICODE))
        self.assertIn("\n4 parked lanes (1 stopped), 3 still waiting (shown), 1 hidden  24h 32k out  40k c.read\n", wide)
        # the rest of all goals is the live lanes' only: 84k as without the dead lane
        self.assertIn("rest of all goals ~84k out (lower bound)", self.text)
        st = self.pane.new_state()
        st["sel"] = "lane:dead-probe"
        det = "\n".join(self.pane.screen(self.m, 60, 49, self.pane.UNICODE, st))
        self.assertIn("phase 1 of 2 done, stopped (no live process)", det)
        self.assertIn("no live process: no rest projection", det)
        self.assertRegex(det, r"(?m)^  so far +20 +0 +0 +23k$")
        self.assertNotRegex(det, r"(?m)^  (rest|basis|spread) ")

    def test_a_tabled_lane_shows_tabled_with_its_until_time(self):
        until = "tabled until " + time.strftime("%H:%M", time.localtime(NOW + 3 * 3600))
        names = [p["name"] for p in self.m["pinned"]]
        self.assertNotIn("tabled-live", names)
        self.assertNotIn("tabled-parked", names)
        row = {r["name"]: r for r in self.m["lanes"]}["tabled-live"]
        self.assertEqual((row["state"], row["wait"], row["tabled"]), ("tabl", False, until))
        self.assertEqual(row["doing"], until + ": P2: rerun at night")
        lane = [ln for ln in self.text.splitlines() if ln.startswith("tabled-live ")]
        self.assertEqual(len(lane), 1, self.text)
        self.assertRegex(lane[0], r"^tabled-live\s+tabl ")
        self.assertIn("  " + until + ": P2: rerun", self.text)
        self.assertNotRegex(self.text, r"(?m)^tabled-live .*R6")
        w = {x["name"]: x for x in self.m["parked"]["waits"]}["tabled-parked"]
        self.assertEqual((w["state"], w["tabled"], w["reason"]), ("park", True, "tabled until call-answered Q30"))
        self.assertRegex(self.text, r"(?m)^tabled-parked\s+park tabled until call-answered Q30$")
        st = self.pane.new_state()
        st["sel"] = "lane:tabled-parked"
        det = "\n".join(self.pane.screen(self.m, 60, 49, self.pane.UNICODE, st))
        self.assertIn("  waits tabled until call-answered Q30", det)
        self.assertIn("  doing P1: pick it up", det)

    def test_json_carries_the_same(self):
        out = self.run_pane("--json")
        d = json.loads(out)
        self.assertEqual([p["name"] for p in d["pinned"]], ["pr-review-118", "release-prep"])
        self.assertEqual([w["name"] for w in d["parked"]["waits"]], ["dead-probe", "parked-waiter", "tabled-parked"])
        self.assertNotIn("dead-probe", [r["name"] for r in d["lanes"]])


class ParkedCount(Extra):
    """Issue #710: the parked count line names all parked lanes, how many still wait and are shown below it, and the
    rest as hidden; a retired lane (roster status done, fleet retire) never shows a wait row, even with a marker left."""

    def build(self):
        super().build()
        g = self.goal("retired-waiter", ["P1", "P2"], ["P1"], action="P2: dead wait",
                      calls=[{"id": "Q40", "question": "stale ask", "status": "open"}])
        self.lane("retired-waiter", "s12", status="done", retiredAt=iso(NOW - 60), retiredWhy="work landed",
                  goalFile=g)
        self.wait_marker("retired-waiter", g, ["Q40"])
        self.usage("s12", (3000, 1000, 0))

    def setUp(self):
        super().setUp()
        sys.modules["fleet_burn_extra"] = None
        self.m = self.pane.build(NOW)

    def test_count_line_names_shown_and_hidden(self):
        p = self.m["parked"]
        # old-done, parked-waiter, retired-waiter; only parked-waiter still waits
        self.assertEqual((p["count"], p.get("shown"), p.get("hidden")), (3, 1, 2))
        text = self.draw(self.m)
        # 60 columns: the counts first, the 24h figures on their own line
        self.assertRegex(text, r"(?m)^3 parked lanes, 1 still waiting \(shown\), 2 hidden\n  24h 10k out  40k c\.read$")
        self.assertNotIn("+3 parked lanes", text)
        wide = "\n".join(self.pane.render(self.m, 100, self.pane.UNICODE))
        self.assertRegex(wide, r"(?m)^3 parked lanes, 1 still waiting \(shown\), 2 hidden  24h 10k out  40k c\.read$")

    def test_a_retired_lane_shows_no_wait_row(self):
        self.assertNotIn("retired-waiter", [w["name"] for w in self.m["parked"]["waits"]])
        self.assertNotIn("retired-waiter", [p["name"] for p in self.m["pinned"]])
        self.assertNotRegex(self.draw(self.m), r"(?m)^retired-")
        # control: the parked lane whose wait still holds shows
        self.assertRegex(self.draw(self.m), r"(?m)^parked-waiter\s+park Q20")

    def test_narrow_widths_keep_the_hidden_count(self):
        for width in (60, 40):
            line = next(ln for ln in self.pane.render(self.m, width, self.pane.UNICODE) if " hidden" in ln)
            self.assertIn("2 hidden", line, (width, line))
            self.assertLessEqual(len(line), width)
        narrow = self.pane.render(self.m, 40, self.pane.UNICODE)
        self.assertIn("3 parked, 1 shown, 2 hidden", narrow)


class Proxied(Base):
    """Issue #658: a fleet whose Claude sessions run through a local Anthropic-compatible proxy, whose older lanes ran
    on OpenCode and Kiro, with a retired desk and only finished lanes."""

    def build(self):
        for n, sid in (("done-one-658", "f1"), ("done-two-658", "f2")):
            self.lane(n, sid, goalState="achieved",
                      goalFile=self.goal(n, ["P1"], ["P1"], action="closed"))
            self.usage(sid, (1800, 4000, 1000))
        self.lane("kiro-658", "k1", cli="kiro")
        self.put(os.path.join(self.dir, "kiro", "sessions", "ws", "k1", "messages.jsonl"), json.dumps(
            {"id": "e", "timestamp": iso(NOW - 600), "payload": {"type": "usage_summary", "promptTurnSummaries": [
                {"unit": "credit", "unitPlural": "credits", "usage": 1.5}]}}) + "\n")
        self.lane("agy-658", "g1", cli="agy")
        self.lane("ROUTE", "d1", role="route")
        self.usage("d1", (1000, 12000, 30000))
        self.lane("WATCH", "dw", role="watch")  # retired, a stale idle session file, no use
        self.put(os.path.join(self.claude, "settings.json"),
                 json.dumps({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:4141"}}))
        p = {"type": "token_count", "rate_limits": {"secondary": {"used_percent": 40.0, "window_minutes": 10080,
                                                                  "resets_at": NOW - 3600}}}
        self.lane("cx-658", "c1", cli="codex", status="parked")
        self.put(os.path.join(self.codex, "sessions", "2026", "12", "01", "rollout-c1.jsonl"),
                 json.dumps({"type": "session_meta", "timestamp": iso(NOW - 200000), "payload": {"id": "c1"}}) + "\n" +
                 json.dumps({"timestamp": iso(NOW - 180000), "type": "event_msg", "payload": p}) + "\n")

    def test_no_question_marks_where_a_number_or_label_exists(self):
        out = self.run_pane("--width", "100")
        self.assertNotIn("no usage reader", out)
        self.assertNotIn("[no reader]", out)
        self.assertNotIn("needs status line file", out)
        self.assertIn("WEEK claude proxied: no plan limit", out)
        self.assertIn("fits? no plan limit to fit (proxied)", out)
        self.assertIn("rest of all goals ~0 out (lower bound)", out)  # two met goals need 0; kiro and agy unknown
        # issue #686: a reading from before the reset is no share left; stale comes first, so a clip keeps it
        self.assertIn("WEEK codex  stale: 40% used, read 50h ago, before the reset", out)
        self.assertNotRegex(out, r"WEEK codex.*left")
        self.assertRegex(out, r"(?m)^kiro-658 .*kiro 1\.5 credits\s+\?$")
        self.assertRegex(out, r"\[kiro: credits only\]")
        self.assertRegex(out, r"(?m)^agy-658 .*no agy data\s+\?$")
        self.assertNotRegex(out, r"(?m)^WATCH ")
        self.assertNotIn("127.0.0.1", out)
        d = json.loads(self.run_pane("--json"))
        self.assertEqual(d["fleet"]["weekly"]["claude"]["kind"], "proxied")
        self.assertEqual(sorted(r["name"] for r in d["desks"]), ["ROUTE"])

    def test_retired_desk_with_use_is_labelled(self):
        self.usage("dw", (900, 3000, 0))
        out = self.run_pane("--width", "100")
        self.assertRegex(out, r"(?m)^WATCH\s.*retired desk$")


class PtyExit(Base):
    """#682: a child that closes its tty and exits a moment later. On Linux the master reads EIO at the close, and an
    exit check made right then used to fail at once."""

    def test_an_exit_check_outlives_the_tty_closing_first(self):
        t = Pty(self, [], 40, rows=10, argv=["/bin/sh", "-c", "exec 0<&- 1>&- 2>&-; sleep 1; exit 0"])
        self.assertTrue(t.until(lambda fs: t.p.poll() is not None, 20))
        self.assertEqual(t.p.wait(timeout=10), 0)


if __name__ == "__main__":
    unittest.main()
