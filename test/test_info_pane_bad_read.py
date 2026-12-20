#!/usr/bin/env python3
"""Issue #991: the info pane survives a failed read.

Before this, one exception anywhere in a read (or a draw) took the whole screen away: `read failed (KeyError)`, no key
name, nothing logged, and a pane whose reads kept failing never restarted itself into a newer kit. Now:

  one failed read     the last good screen stays, with `stale since HH:MM: KeyError 'key'`; the next good read clears it
  every read fails    the same, and a newer kit on disk is still picked up, one restart per kit
  a failed draw       the last good screen stays the same way
  the first read      fails with no screen yet: the error and the key name, then the data once a read works
  a hung read         the screen says it is stale
  one bad lane row    that row shows its error, every other lane and the totals stay
  one bad section     that section shows its error, the rest stays
  the log             $FLEET_STATE/info-pane-errors.log: the frames, size limited, never a message or a value

The loops run live on a pty (watch_keys) or a pipe (watch_loop) with a fake UI or build, no tmux and no host state. The
rows and sections run on test_burn_pane.py's made-up fleet.

Run: python3 -m unittest test/test_info_pane_bad_read.py
"""
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
for p in (LIB, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import test_burn_pane as made_up  # noqa: E402

NOW = made_up.NOW
CANARY = "PURPLE-OTTER-TEXT"  # stands in for call text: never in the log or on the error line
STALE = re.compile(r"stale since (\w{3} )?\d\d:\d\d: ")

# argv: lib, dir, the reads that fail ("2", "2-", "1-2"), what fails (read, draw, hang), tty or pipe
CHILD = r'''
import os, sys, time
lib, d, bad, what, how = sys.argv[1:6]
sys.path.insert(0, lib)
import fleet_burn_pane as bp
import fleet_info_pane_reexec as reexec
with open(os.path.join(d, "starts"), "a") as f:
    f.write("%d\n" % os.getpid())
lo, _, hi = bad.partition("-")
lo, hi = int(lo), int(hi) if hi else (10 ** 9 if "-" in bad else int(lo))
CANARY = "PURPLE-OTTER-TEXT"

def lookup(row):
    text = CANARY  # a local the log must not print
    return row["phase_total"]

class UI:
    n = 0
    def build(self, now):
        UI.n += 1
        with open(os.path.join(d, "reads"), "a") as f:
            f.write("%d\n" % UI.n)
        failing = lo <= UI.n <= hi
        if failing and what == "read":
            try:
                lookup({CANARY: CANARY})
            except KeyError as e:
                raise e from ValueError(CANARY)
        if failing and what == "hang":
            while not os.path.exists(os.path.join(d, "release")):
                time.sleep(0.05)
        return {"build": UI.n, "draws": not (failing and what == "draw")}
    def new_state(self):
        return {"focus": None, "focusEvents": False, "keys": ""}
    def apply(self, token, st, m):
        if token == "q":
            return "exit"
        st["keys"] += token
    def screen(self, m, width, rows, g, st, color=False):
        if not m["draws"]:
            lookup({})
        return ["build=%d keys=%s" % (m["build"], st["keys"])]

ui = UI()
pane = reexec.Watcher(sys.argv[1:], root=os.path.join(d, "kit"), script=os.path.abspath(__file__),
                      check=lambda root: None)
if how == "pipe":
    bp.build = ui.build
    bp.render = lambda m, width, g, rows=None, color=False: ui.screen(m, width, rows, g, {"keys": ""})
    rc = bp.watch_loop(1.0, 60, pane)
else:
    rc = bp.watch_keys(1.0, 60, bp.glyphs(), sys.stdout, sys.stdin.fileno(), ui=ui, pane=pane)
if pane.plan is not None:
    pane.exec_now()
sys.exit(rc)
'''


class Loop(unittest.TestCase):
    """The watch loops, live."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ipbad.")
        self.addCleanup(shutil.rmtree, self.dir, True)
        os.mkdir(os.path.join(self.dir, "kit"))
        self.kit("1.0.0")
        self.log = os.path.join(self.dir, "info-pane-errors.log")
        self.p, self.buf = None, b""

    def kit(self, version):
        tmp = os.path.join(self.dir, "VERSION.tmp")
        with open(tmp, "w") as f:
            f.write(version + "\n")
        os.replace(tmp, os.path.join(self.dir, "kit", "VERSION"))

    def start(self, bad, what="read", how="tty"):
        script = os.path.join(self.dir, "child.py")
        with open(script, "w") as f:
            f.write(CHILD)
        env = {k: v for k, v in os.environ.items() if k not in (
            "TMUX", "TMUX_PANE", "FLEET_TMUX_SOCKET_PATH", "FLEET_INFO_PANE_CARRY", "FLEET_BURN_NOW")}
        env.update({"NO_COLOR": "1", "TERM": "xterm", "FLEET_STATE": self.dir, "HOME": self.dir})
        argv = [sys.executable, script, LIB, self.dir, bad, what, how]
        if how == "pipe":
            self.fd, out = os.pipe()
            self.p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL, env=env,
                                      start_new_session=True)
        else:
            self.fd, out = pty.openpty()
            self.p = subprocess.Popen(argv, stdin=out, stdout=out, stderr=subprocess.DEVNULL, env=env,
                                      start_new_session=True)
        os.close(out)
        self.addCleanup(self.stop)

    def stop(self):
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait(10)
        os.close(self.fd)

    def pump(self, secs):
        if select.select([self.fd], [], [], secs)[0]:
            try:
                self.buf += os.read(self.fd, 65536)
            except OSError:
                pass

    def frame(self):
        """The last frame drawn to its end."""
        got = re.findall(r"\x1b\[H((?:(?!\x1b\[H).)*?)\x1b\[J", self.buf.decode("utf-8", "replace"), re.S)
        got = [f for f in got if f.strip()]
        return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", got[-1]) if got else ""

    def until(self, what, pred, secs=25):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            self.pump(0.05)
            if pred(self.frame()):
                return self.frame()
        self.fail("never saw %s; the last frame: %r" % (what, self.frame()))

    def count(self, name):
        try:
            with open(os.path.join(self.dir, name)) as f:
                return len(f.readlines())
        except OSError:
            return 0

    def stale(self, frame, build):
        self.assertIn("build=%d " % build, frame, "the last good screen is gone")
        self.assertRegex(frame, STALE)
        self.assertIn("KeyError 'phase_total'", frame)
        self.assertNotIn(CANARY, frame)

    def read_log(self):
        with open(self.log) as f:
            return f.read()

    def fails_once(self, how, what="read"):
        self.start("2", what, how)
        self.until("the first screen", lambda f: "build=1 " in f)
        self.stale(self.until("a frame after the failure", lambda f: "KeyError" in f), 1)
        self.assertNotIn("stale", self.until("the next good read", lambda f: "build=3 " in f))

    def test_a_read_that_fails_once(self):
        self.fails_once("tty")

    def test_a_read_that_fails_once_without_keys(self):
        self.fails_once("pipe")

    def test_a_draw_that_fails_once(self):
        self.fails_once("tty", "draw")

    def test_a_draw_that_fails_once_without_keys(self):
        self.fails_once("pipe", "draw")

    def fails_always(self, how, bad="2-", good=1):
        """Reads keep failing: no restart on the same kit, one into a newer kit, none after it."""
        self.start(bad, "read", how)
        self.until("the failure", lambda f: "KeyError" in f)
        self.until("five reads", lambda f: self.count("reads") >= 5)
        if good:
            self.stale(self.frame(), good)
        self.assertEqual(self.count("starts"), 1, "it restarted on an unchanged kit")
        self.kit("1.0.1")
        self.until("a restart into the new kit", lambda f: self.count("starts") >= 2)
        at = self.count("reads")
        self.until("five reads on the new kit", lambda f: self.count("reads") >= at + 5)
        self.assertEqual(self.count("starts"), 2, "a restart loop")
        self.assertIsNone(self.p.poll())

    def test_a_read_that_fails_every_time(self):
        self.fails_always("tty")

    def test_a_read_that_fails_every_time_without_keys(self):
        self.fails_always("pipe")

    def test_the_first_read_fails_every_time_and_a_new_kit_still_comes(self):
        self.fails_always("tty", bad="1-", good=None)

    def test_the_first_read_fails_and_the_next_works(self):
        self.start("1-2")
        f = self.until("the error", lambda f: "KeyError" in f)
        self.assertIn("read failed (KeyError 'phase_total')", f)
        self.assertNotIn("stale since", f)  # there is no good screen to be stale
        self.assertNotIn("read failed", self.until("the data", lambda f: "build=3 " in f))

    def test_keys_work_on_a_stale_screen(self):
        self.start("2-")
        self.until("the failure", lambda f: "KeyError" in f)
        os.write(self.fd, b"j")
        self.stale(self.until("the key", lambda f: "keys=j" in f), 1)

    def test_a_hung_read_says_stale(self):
        self.start("2", "hang")
        self.until("the first screen", lambda f: "build=1 " in f)
        f = self.until("the stale line", lambda f: "stale since" in f, 60)
        self.assertIn("build=1 ", f)
        self.assertIn("still reading", f)
        open(os.path.join(self.dir, "release"), "w").close()
        self.assertNotIn("stale", self.until("the read's end", lambda f: "build=2 " in f or "build=3 " in f))

    def test_the_log_has_the_frames_and_no_text(self):
        self.start("2-")
        self.until("five reads", lambda f: self.count("reads") >= 5)
        text = self.read_log()
        self.assertIn("KeyError 'phase_total'", text)
        self.assertRegex(text, r"child\.py:\d+ lookup")
        self.assertIn("ValueError", text)  # the cause it was raised from, by type
        self.assertNotIn(CANARY, text)
        self.assertNotIn(self.dir, text)  # no paths
        self.assertEqual(text.count("child.py:"), text.count(" lookup") + text.count(" build"))
        self.assertEqual(text.count(" lookup"), 1, "one entry for one repeated failure:\n" + text)
        self.assertEqual(os.stat(self.log).st_mode & 0o077, 0)


class Rows(made_up.Base):
    """One bad lane row, one bad section: the rest of the read stays."""

    def setUp(self):
        super().setUp()
        self.write_roster()
        patch = mock.patch.dict(os.environ, self.env(), clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        import fleet_burn
        import fleet_burn_pane as bp
        import fleet_info_views as views
        self.burn, self.bp, self.views = fleet_burn, bp, views

    def screens(self, m):
        """Every view of both modes, wide and narrow, with and without color: none may raise."""
        ui, out = self.views.UI(self.bp.ASCII), {}
        ui.take((m, {}, NOW))
        for mode in ("simple", "dev"):
            for v in ui.views:
                for width in (40, 80, 160):
                    for color in (False, True):
                        st = ui.new_state()
                        st["mode"], st["view"] = mode, v.name
                        lines = ui.screen(m, width, 60, ui.g, st, color=color)
                        out[mode, v.name, width, color] = "\n".join(lines)
                        for it in v.items(m) if hasattr(v, "items") else ():
                            v.detail_lines(m, it, width)
        return out

    def read(self):
        m = self.bp.build(NOW)
        self.views.info(m, NOW)
        json.dumps(m)
        return m

    def check_row(self, m, name):
        row = next(r for r in m["lanes"] if r["name"] == name)
        self.assertIn("KeyError 'phase_total'", row["doing"])
        self.assertIsNone(row["soFarOut"])
        others = {r["name"] for r in m["lanes"]} - {name}
        self.assertEqual(others, {"pr-review-118", "release-prep", "cache-bench", "ui-sketch", made_up.LONG} & others)
        self.assertGreaterEqual(len(others), 3)
        self.assertTrue(all("KeyError" not in (r["doing"] or "") for r in m["lanes"] if r["name"] != name))
        self.assertTrue(m["fleet"]["restLowerBound"])
        self.assertIn({"part": "lane " + name, "error": "KeyError 'phase_total'"}, m["errors"])
        seen = self.screens(m)
        self.assertIn("KeyError 'phase_total'", seen["dev", "lanes", 160, False])
        self.assertIn("2k", seen["dev", "lanes", 160, False])  # pr-review-118's last hour
        with open(os.path.join(self.state, "info-pane-errors.log")) as f:
            self.assertNotIn(name, f.read())

    def test_one_bad_lane_row(self):
        real = self.bp.lane_row

        def lane_row(r, *a, **kw):
            return {}["phase_total"] if r["name"] == "api-retry-fix" else real(r, *a, **kw)
        with mock.patch.object(self.bp, "lane_row", lane_row):
            m = self.read()
        self.check_row(m, "api-retry-fix")

    def test_one_bad_lane_in_the_burn_report(self):
        real = self.burn.estimate

        def estimate(r, *a, **kw):
            return {}["phase_total"] if r["name"] == "api-retry-fix" else real(r, *a, **kw)
        with mock.patch.object(self.burn, "estimate", estimate):
            m = self.read()
            with self.assertRaises(KeyError):  # fleet burn itself still fails loudly
                self.burn.report(NOW)
        self.check_row(m, "api-retry-fix")

    def test_a_lane_whose_usage_can_not_be_read(self):
        """The row fails before it has any number: a live lane, a parked one with use in the last day, a desk."""
        good, real = self.read(), self.burn.add
        for name, sid, part, view, said in (
                ("api-retry-fix", "s1", "lane api-retry-fix", "lanes", "KeyError 'phase_total'"),
                ("old-done", "s7", "lane old-done", "lanes", "24h ? out  ? c.read"),
                ("ROUTE", "d1", "desk ROUTE", "desks", "KeyError 'phase_total'")):
            def add(evs, *a, **kw):
                return {}["phase_total"] if {x.sid for x in evs} == {sid} else real(evs, *a, **kw)
            with self.subTest(name), mock.patch.object(self.burn, "add", add):
                m = self.read()
                self.assertEqual([e["error"] for e in m["errors"] if e["part"] == part], ["KeyError 'phase_total'"])
                self.assertEqual(len(m["errors"]), 1, m["errors"])
                for rows in (lambda x: x["lanes"], lambda x: x["desks"], lambda x: x["parked"]["lanes"]):
                    self.assertEqual({r["name"] for r in rows(m)}, {r["name"] for r in rows(good)})
                self.assertIn(said, self.screens(m)["dev", view, 160, False])

    def test_one_bad_waiting_lane(self):
        real = self.bp.lane_view.goal_details

        def details(name, *a, **kw):
            return {}["phase_total"] if name == "pr-review-118" else real(name, *a, **kw)
        with mock.patch.object(self.bp.lane_view, "goal_details", details), \
                mock.patch.object(self.bp.lane_view, "RECORD_ERRORS", (OSError,)):
            m = self.read()
        pins = {p["name"]: p for p in m["pinned"]}
        self.assertIn("KeyError 'phase_total'", pins["pr-review-118"]["reason"])
        self.assertIn("release-prep", pins)
        self.screens(m)

    def section(self, target, name, part, wanted):
        def broken(*a, **kw):
            return {}["phase_total"]
        with mock.patch.object(target, name, broken):
            m = self.read()
        self.assertIn({"part": part, "error": "KeyError 'phase_total'"}, m["errors"])
        seen = self.screens(m)
        for mode in ("simple", "dev"):
            text = seen[mode, "lanes", 160, False]
            for w in wanted:
                self.assertIn(w, text, mode)
        return m, seen

    def test_one_bad_section_of_the_read(self):
        import fleet_info_pieces as pieces
        import fleet_usage_subs as subs
        lanes = ["api-retry-fix"]
        for target, name, part in ((self.bp, "pinned_rows", "waiting lanes"), (self.bp, "tabled_items", "tabled items"),
                                   (self.bp, "desk_row", "desk ROUTE"), (subs, "merge_weekly", "weekly limits"),
                                   (self.views, "outbox_rows", "outbox"), (self.views, "usage_model", "usage"),
                                   (self.views, "desk_facts", "desk facts"), (pieces, "lane_order", "lane order"),
                                   (self.views, "relay_files", "relay files")):
            with self.subTest(part):
                if name == "desk_row":
                    if not self.read()["desks"]:
                        self.lane("ROUTE", "sd", role="ROUTE")
                        self.usage("sd", (600, 1000, 0))
                        self.write_roster()
                self.section(target, name, part, lanes)

    def test_a_section_that_fails_to_draw(self):
        m = self.read()

        def broken(*a, **kw):
            return {}["phase_total"]
        ui = self.views.UI(self.bp.ASCII)
        ui.take((m, {}, NOW))
        st = ui.new_state()
        st["mode"], st["view"] = "dev", "lanes"
        with mock.patch.object(self.bp, "detail_lines", broken):
            text = "\n".join(ui.screen(m, 120, 60, ui.g, st))
        self.assertIn("api-retry-fix", text)
        self.assertIn("KeyError 'phase_total'", text)
        import fleet_info_glance as glance
        st["mode"] = "simple"
        with mock.patch.object(glance, "week_lines", broken):
            text = "\n".join(ui.screen(m, 120, 60, ui.g, st))
        self.assertIn("api-retry-fix", text)
        self.assertIn("KeyError 'phase_total'", text)

    def test_a_good_read_has_no_errors(self):
        m = self.read()
        self.assertEqual(m["errors"], [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "info-pane-errors.log")))


class Words(unittest.TestCase):
    """What an error may say, and the log's size."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ipbad.")
        self.addCleanup(shutil.rmtree, self.dir, True)
        patch = mock.patch.dict(os.environ, {"FLEET_STATE": self.dir})
        patch.start()
        self.addCleanup(patch.stop)
        import fleet_info_pane_errors as errors
        self.e = errors
        errors.forget_repeats()

    def caught(self, fn):
        try:
            fn()
        except Exception as e:
            return e

    def test_a_key_from_the_data_is_not_named(self):
        data = {"k": CANARY.replace("-", "_")}
        self.assertEqual(self.e.describe(self.caught(lambda: {}[data["k"]])), "KeyError (a key from the data)")
        self.assertEqual(self.e.describe(self.caught(lambda: {}["phase_total"])), "KeyError 'phase_total'")
        self.assertEqual(self.e.describe(self.caught(lambda: int(CANARY))), "ValueError")

    def test_the_log_is_size_limited(self):
        e = self.caught(lambda: {}["phase_total"])
        with mock.patch.object(self.e, "LOG_MAX", 2000):
            for i in range(200):
                self.e.log("read %d" % i, e)
        sizes = [os.path.getsize(os.path.join(self.dir, f)) for f in os.listdir(self.dir)]
        self.assertEqual(len(sizes), 2)
        self.assertLessEqual(max(sizes), 2000)

    def test_an_unwritable_log_never_raises(self):
        with mock.patch.dict(os.environ, {"FLEET_STATE": os.path.join(self.dir, "no", "such")}):
            self.e.log("read", self.caught(lambda: {}["phase_total"]))

    def test_the_stale_line_keeps_the_key_at_40_columns(self):
        line = self.e.stale_text(time.time() - 720, time.time(), "KeyError 'name_w'")
        self.assertIn("KeyError 'name_w'", line[:40])
        self.assertIn("12m", line)


if __name__ == "__main__":
    unittest.main()
