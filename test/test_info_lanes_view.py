"""Issue #689: the info pane's view 1 (lanes). A lane that waits on someone shows once, under WAITING ON SOMEONE,
not again in the ranked rows; the ranked rows sort by last activity (newest first) by default, and s switches to the
most out tokens so far and back. In process, on a hand-made model: no tmux, no pty, no subprocess, no home read.

Run: python3 -m unittest test/test_info_lanes_view.py
"""
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

SAVED = ("HOME", "FLEET_STATE", "FLEET_CONFIG_DIR", "CODEX_HOME", "FLEET_INFO_PIECES_OFF", "FLEET_ROLES_FILE",
         "NO_COLOR")


def lane(name, last_at, so_far, h1=0, state="idle", wait=False):
    """One ranked row as lib/fleet_burn_pane.py lane_row gives it, with only what drawing reads."""
    return {"name": name, "cli": "claude", "state": "WAIT" if wait else state, "burnState": "idle",
            "h1Out": h1, "h24Out": so_far, "h24CacheRead": 0, "soFarOut": so_far, "lastAt": last_at,
            "rest": {"out": 1000, "low": None, "high": None}, "closing": False, "basis": "phases",
            "basisLabel": "phases", "phases": None, "doing": "doing " + name, "wait": wait, "tabled": None,
            "readable": True, "credits": None, "backend": None, "task": "task " + name,
            "kinds": {"h1": None, "h24": None, "soFar": None, "rest": None, "low": None, "high": None},
            "basisSentence": None, "band": None, "calls": [], "outByHour": None}


def model(pieces):
    lanes = [lane("old-busy", "2026-12-12T08:00:00Z", 900000, h1=50000),
             lane("fresh-small", "2026-12-12T11:59:00Z", 2000),
             lane("waiter", "2026-12-12T11:00:00Z", 400000, wait=True),
             lane("mid", "2026-12-12T10:00:00Z", 30000),
             lane("never-ran", None, None)]
    return {"at": "2026-12-12T12:00:00Z", "scale": 160000, "cells": 20, "extra": {"available": True, "why": None},
            "pinned": [{"name": "waiter", "parked": False, "reason": "Q7 pick one", "ageSecs": 600,
                        "calls": [{"id": "Q7", "question": "pick one", "on": "DECIDE"}]}],
            "lanes": lanes,
            "parked": {"count": 0, "stopped": 0, "h24Out": 0, "h24CacheRead": 0, "lanes": [], "waits": []},
            "desks": [],
            "fleet": {"h1": {"out": 50000}, "h24": {"out": 1332000}, "soFarOut": 1332000, "soFarLowerBound": False,
                      "restOut": None, "restLowerBound": False,
                      "weekly": {n: {"leftPercent": None, "resetsAt": None, "lasts": None, "atReset": None,
                                     "why": "no reading", "source": None} for n in ("claude", "codex")},
                      "fitsBeforeReset": None, "outByHour": None},
            "on": list(pieces.ALL)}


class LanesView(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-info-lanes-view-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        old = {k: os.environ.get(k) for k in SAVED}

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        for k in SAVED:
            os.environ.pop(k, None)
        os.environ.update({"HOME": self.dir, "FLEET_STATE": os.path.join(self.dir, "state"),
                           "FLEET_CONFIG_DIR": os.path.join(self.dir, "config"),
                           "CODEX_HOME": os.path.join(self.dir, "codex")})
        import fleet_burn_pane as bp
        import fleet_info_pieces as pieces
        import fleet_info_views as V
        self.bp, self.V, self.g = bp, V, bp.ASCII
        self.m = model(pieces)
        self.view = V.LanesView(self.g)

    def ranked(self, m=None):
        """The lane names of the ranked rows, top to bottom, as the cursor walks them."""
        return [i.split(":", 1)[1] for i in self.view.items(m or self.m) if i.startswith("lane:")]

    def text(self, m=None):
        return [str(x) for x in self.view.list_lines(m or self.m, 100, None)]

    def test_a_waiting_lane_shows_once(self):
        items = self.view.items(self.m)
        self.assertIn("pin:waiter", items)
        self.assertNotIn("lane:waiter", items)  # main: the waiting lane is ranked again below WAITING ON SOMEONE
        rows = [ln for ln in self.text() if ln.startswith("waiter ") or ln.startswith("waiter  ")]
        self.assertEqual(len(rows), 1, self.text())
        self.assertIn("Q7 pick one", rows[0])
        self.assertEqual(sum(1 for ln in self.text() if "doing waiter" in ln), 0)  # no second row's doing line

    def test_the_model_keeps_every_lane(self):
        self.text()
        self.assertIn("waiter", [r["name"] for r in self.m["lanes"]])  # the fleet sums and --json still see it
        detail = "\n".join(str(x) for x in self.view.detail_lines(self.m, "pin:waiter", 100))
        self.assertIn("  doing doing waiter", detail)  # the waiting row's detail still finds its ranked row
        self.assertIn("  waits Q7 pick one (DECIDE)", detail)

    def test_default_order_is_last_activity_newest_first(self):
        self.assertEqual(self.ranked(), ["fresh-small", "mid", "old-busy", "never-ran"])  # unknown last, never 0
        bar = self.V.view_bar(100, "lanes", [self.view])
        self.assertIn("[1 lanes]  sort: last activity, newest first  ? keys", bar)

    def test_s_sorts_by_most_tokens_and_back(self):
        st = self.V.new_state([self.view])
        self.V.apply("s", st, self.m, [self.view])
        self.assertEqual(st["status"], "sort: most out tokens so far")
        self.assertEqual(self.ranked(), ["old-busy", "mid", "fresh-small", "never-ran"])
        self.assertIn("sort: most out tokens so far", self.V.view_bar(100, "lanes", [self.view]))
        self.assertEqual(self.ranked(model(__import__("fleet_info_pieces"))),
                         ["old-busy", "mid", "fresh-small", "never-ran"])  # a rebuilt model keeps the sort
        self.V.apply("s", st, self.m, [self.view])
        self.assertEqual(self.ranked(), ["fresh-small", "mid", "old-busy", "never-ran"])

    def test_s_is_in_the_key_line_and_legend_tokens_only(self):
        st = self.V.new_state([self.view])
        out = self.V.screen(self.m, 100, 30, st, [self.view], header={}, on=self.m["on"], g=self.g)
        self.assertIn(" s sort ", out[-1])
        self.assertTrue(any(ln.startswith("  s ") and "sort" in ln for ln in self.V.legend_lines(100)))
        self.assertNotIn("$", "\n".join(out))
        self.assertIn("sort: last activity, newest first", out[3])  # the view bar, a fixed header line (#717: row 0 is
        self.assertNotIn("\x1b", out[3])  # the focusbar)  # plain text with no color (NO_COLOR readable)

    def test_the_sort_stays_in_sight_when_the_list_scrolls(self):
        self.m["lanes"] += [lane("extra-%02d" % i, "2026-12-12T09:%02d:00Z" % i, 1000 + i) for i in range(30)]
        st = self.V.new_state([self.view])
        self.V.apply("end", st, self.m, [self.view])
        out = self.V.screen(self.m, 100, 24, st, [self.view], header={}, on=self.m["on"], g=self.g)
        self.assertGreater(st["top"]["lanes"], 0)  # the list scrolled
        self.assertIn("sort: last activity, newest first", "\n".join(out[:4]))  # #717: below the focusbar row

    def test_lane_row_carries_last_at(self):
        from pathlib import Path
        r = {"name": "x", "cli": "claude", "state": "idle", "h1": None, "h24": None, "total": None,
             "lastAt": "2026-12-12T11:59:00Z", "estimate": {"tokens": None, "basis": None}}
        self.assertEqual(self.bp.lane_row(r, {}, Path(self.dir), {})["lastAt"], "2026-12-12T11:59:00Z")
        self.assertIsNone(self.bp.lane_row(dict(r, lastAt=None), {}, Path(self.dir), {})["lastAt"])

    def test_other_views_keep_s(self):
        calls = self.V.OutboxView()
        st = self.V.new_state([self.view, calls])
        self.V.apply("2", st, {"outbox": []}, [self.view, calls])
        self.V.apply("s", st, {"outbox": []}, [self.view, calls])
        self.assertEqual(self.view.sort, "activity")  # s on another view never touches view 1's sort


if __name__ == "__main__":
    unittest.main()
