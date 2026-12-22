"""Issue #886: every lane list of the info pane shows the active lanes first and the parked ones below them, and opens
at its top. Made-up lanes in a mktemp home, built by the pane's own read (fleet_burn_pane.build): parked lanes that have
waited 12 h to 331 h on a PR or on a ROUTE hold, live lanes that work, wait or idle.

Run: python3 -m unittest test/test_info_lane_order.py
"""
import json
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(os.path.dirname(HERE), "lib")):
    if p not in sys.path:
        sys.path.insert(0, p)
import test_burn_pane as tb  # noqa: E402  (the fixture helpers; as a module, so its tests don't run here too)

NOW = tb.NOW
ACTIVE = ["demo-asks", "demo-busy", "demo-calm", "demo-idle"]
PARKED = ["zz-hold-331h", "zz-pr-80h", "zz-hold-12h", "aa-young-1h"]


def whole(cell):
    """The lane a name cell shows: a narrow pane cuts a name in the middle (dem.asks)."""
    head, dot, tail = cell.partition(".")
    return next((n for n in ACTIVE + PARKED if n == cell or (dot and n.startswith(head) and n.endswith(tail))), None)


class LaneOrder(tb.Base):
    def build(self):
        self.lane("demo-busy", "a1", busy=True, goalFile=self.goal("demo-busy", ["P1", "P2"], ["P1"], action="P2: code"))
        self.usage("a1", (5000, 30000, 1000), (300, 20000, 1000))
        self.lane("demo-calm", "a2", busy=True, goalFile=self.goal("demo-calm", ["P1", "P2"], ["P1"], action="P2: test"))
        self.usage("a2", (5000, 20000, 1000), (900, 4000, 1000))
        self.lane("demo-idle", "a3", goalFile=self.goal("demo-idle", ["P1", "P2"], [], action="P1: read"))
        self.usage("a3", (7000, 1000, 1000))
        self.waiter("demo-asks", "a4", "Q7", "which color?", 600, "live")
        self.usage("a4", (1200, 3000, 1000))
        self.waiter("zz-hold-331h", "b1", "R1", "PUBLISH GO", 331 * 3600, "parked")
        self.waiter("zz-pr-80h", "b2", "Q3", "approve the PR?", 80 * 3600, "parked")
        self.waiter("zz-hold-12h", "b3", "R2", "TEST SLOT GO", 12 * 3600, "parked")
        self.waiter("aa-young-1h", "b4", "R3", "PUBLISH GO", 3600, "parked")
        self.desk(("Q7", "demo-asks", "which color?"), ("Q3", "zz-pr-80h", "approve the PR?"))
        self.lane("ROUTE", "d1", role="route")
        self.usage("d1", (1000, 12000, 30000))

    def waiter(self, name, sid, qid, question, secs, status):
        g = self.goal(name, ["P1", "P2"], ["P1"], action="P2: go on after " + qid,
                      calls=[{"id": qid, "question": question, "status": "open"}])
        self.lane(name, sid, status=status, goalFile=g)
        # a parked lane's age is read off the real clock (parked_wait_age), not the pane's "now"
        self.put(os.path.join(self.state, "goal-wait", name + ".json"), json.dumps(
            {"lane": name, "goal": g, "goalMtime": os.path.getmtime(g), "calls": [qid],
             "at": tb.iso(time.time() - secs - 60)}))

    def setUp(self):
        super().setUp()
        self.write_roster()
        env = self.env(FLEET_INFO_PIECES_OFF="", FLEET_INFO_COST_CMD="")
        saved = {k: os.environ.get(k) for k in env}

        def restore():
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.addCleanup(restore)
        os.environ.update(env)
        # the #886 selection cases below need the waiting row on top, so they run under info_lane_order waiting-first;
        # the default order (working-first since #932) has its own cases, each starting from order(None)
        self.put(os.path.join(self.dir, "roles.toml"), 'info_lane_order = "waiting-first"\n')
        had = sys.modules.get("fleet_burn_extra", "missing")
        sys.modules["fleet_burn_extra"] = None  # no extra data: ages come from the markers
        self.addCleanup(lambda: sys.modules.pop("fleet_burn_extra", None) if had == "missing"
                        else sys.modules.__setitem__("fleet_burn_extra", had))
        import fleet_burn_pane as bp
        import fleet_info_pane_reexec as rx
        import fleet_info_views as V
        self.bp, self.V, self.rx = bp, V, rx
        self.ui = V.UI(bp.ASCII)
        self.ran = []
        self.ui.run = lambda args: self.ran.append(list(args)) or "ok"
        self.m = self.ui.build(NOW)
        self.st = self.ui.new_state()
        self.assertEqual(self.st["mode"], "simple")

    # ---- helpers

    def rebuild(self):
        self.write_roster()
        self.m = self.ui.build(NOW)

    def park(self, name):
        self.roster[name]["status"] = "parked"
        self.rebuild()

    def dev(self):
        self.ui.apply("d", self.st, self.m)
        self.assertEqual((self.st["mode"], self.st["view"]), ("dev", "lanes"))

    def frame(self, rows=60, width=100):
        return self.ui.screen(self.m, width, rows, self.bp.ASCII, self.st)

    def names(self, lines):
        """The lanes that lead a row of these lines, top to bottom, once each. Lines from the rule on (the selected
        row's detail) don't count."""
        out = []
        for ln in lines:
            s = ln.replace("\x1b[7m", "").replace("\x1b[0m", "")
            if s.startswith("-- "):
                break
            first = whole(s.lstrip("*>v ").split(" ")[0])
            if first and first not in out:
                out.append(first)
        return out

    def selected(self, lines):
        hit = [ln for ln in lines if "\x1b[7m" in ln]
        return whole(hit[0].replace("\x1b[7m", "").split(" ")[0]) if hit else None

    # ---- view 1

    def test_dev_mode_lists_active_lanes_above_parked_ones(self):
        self.dev()
        for width in (100, 46):
            got = self.names(self.frame(width=width))
            self.assertEqual(got, ["demo-asks", "demo-busy", "demo-calm", "demo-idle", "zz-pr-80h", "zz-hold-331h",
                                   "zz-hold-12h", "aa-young-1h"], "width %d" % width)

    def test_the_old_parked_waits_keep_their_state_holder_and_age(self):
        self.dev()
        lines = self.frame()
        row = {n: next(ln for ln in lines if ln.startswith(n)) for n in PARKED}
        self.assertRegex(row["zz-hold-331h"], r"park R1 PUBLISH GO .*ROUTE 331h$")
        self.assertRegex(row["zz-pr-80h"], r"park Q3 OPEN SINCE \d\d-\d\d approve the PR\? .*DECIDE 80h$")
        self.assertIn("WAITING ON SOMEONE (1)", "\n".join(lines))  # the live one; the count names the rest
        count = next(i for i, ln in enumerate(lines) if ln.startswith("4 parked lanes, 4 still waiting (shown)"))
        self.assertTrue(all(lines.index(r) > count for r in row.values()), lines)

    def test_a_short_pane_opens_on_the_active_lanes(self):
        self.dev()
        lines = self.frame(rows=18)
        self.assertIn("WAITING ON SOMEONE (1)", "\n".join(lines))
        self.assertEqual(self.names(lines)[:2], ["demo-asks", "demo-busy"])
        self.assertEqual(self.st["top"]["lanes"], 0)
        self.assertFalse(set(self.names(lines)) & set(PARKED))

    def test_both_sorts_keep_parked_below(self):
        self.dev()
        self.ui.apply("s", self.st, self.m)
        got = self.names(self.frame())
        self.assertEqual(set(got[:4]), set(ACTIVE))
        self.assertEqual(set(got[4:]), set(PARKED))

    def test_the_pinned_piece_off_still_shows_the_parked_waits(self):
        self.dev()
        self.m["on"] = [p for p in self.m["on"] if p != "pinned"]
        self.assertEqual(set(self.names(self.frame())), set(ACTIVE[1:]) | set(PARKED))

    # ---- roles.toml info_lane_order (issue #898)

    def order(self, line):
        """Write LINE as the fixture's roles.toml (None: no file) and read the model again, as the next tick does."""
        path = os.path.join(self.dir, "roles.toml")
        self.assertEqual(os.environ["FLEET_ROLES_FILE"], path)  # never this machine's own file
        if line is None:
            if os.path.exists(path):
                os.remove(path)
        else:
            self.put(path, line + "\n")
        import fleet_roles
        fleet_roles._WARNED[:] = [1]  # the reader's one WARN is not what these look at
        self.addCleanup(fleet_roles._WARNED.clear)
        self.rebuild()
        self.st = self.ui.new_state()
        self.dev()

    def marks(self, lines):
        """The first line of the waiting heading, the ranked rows' heading and the parked count."""
        return [next(i for i, ln in enumerate(lines) if ln.startswith(t))
                for t in ("WAITING ON SOMEONE (1)", "lane  ", "4 parked")]

    def test_the_default_lists_waiting_on_someone_below_the_active_lanes(self):
        """Issue #932 (Q1299): with no info_lane_order set, view 1 runs ranked lanes, then WAITING ON SOMEONE, then the
        parked ones, read the way the pane does (roles.toml, lane_order, the model, LanesView.list_lines)."""
        self.order(None)
        for width in (100, 48):
            lines = self.frame(width=width)
            waiting, ranked, parked = self.marks(lines)
            self.assertTrue(ranked < waiting < parked, (width, lines))
            self.assertEqual(self.names(lines), ["demo-busy", "demo-calm", "demo-idle", "demo-asks", "zz-pr-80h",
                                                 "zz-hold-331h", "zz-hold-12h", "aa-young-1h"], "width %d" % width)
        self.assertEqual(self.m["laneOrder"], "working-first")

    def test_waiting_first_keeps_waiting_on_someone_on_top(self):
        self.order(None)
        absent = {w: self.frame(width=w) for w in (100, 48)}
        self.order('info_lane_order = "waiting-first"')
        for width in (100, 48):
            lines = self.frame(width=width)
            self.assertNotEqual(lines, absent[width], "width %d" % width)  # #932: no longer the default
            self.assertEqual(self.names(lines)[:4], ["demo-asks", "demo-busy", "demo-calm", "demo-idle"])
            waiting, ranked, parked = self.marks(lines)
            self.assertTrue(waiting < ranked < parked, lines)

    def test_working_first_lists_the_ranked_lanes_above_the_waiting_ones(self):
        self.order(None)
        default = {w: self.frame(width=w) for w in (100, 48)}
        self.order('info_lane_order = "working-first"')
        for width in (100, 48):
            lines = self.frame(width=width)
            self.assertEqual(lines, default[width], "width %d" % width)  # #932: the default
            self.assertEqual(self.names(lines), ["demo-busy", "demo-calm", "demo-idle", "demo-asks", "zz-pr-80h",
                                                 "zz-hold-331h", "zz-hold-12h", "aa-young-1h"], "width %d" % width)
            waiting, ranked, parked = self.marks(lines)
            self.assertTrue(ranked < waiting < parked, lines)
            lists = [sorted(ln.replace("\x1b[7m", "").replace("\x1b[0m", "").rstrip()
                            for ln in self.V.LanesView(self.bp.ASCII).list_lines(m, width, None))
                     for m in (self.m, dict(self.m, laneOrder="waiting-first"))]
            self.assertEqual(lists[0], lists[1])  # the same rows, only moved
            self.assertEqual(len(lines), len(default[width]))

    def test_working_first_opens_on_the_top_lane_and_enter_follows_the_rows(self):
        for line in (None, 'info_lane_order = "working-first"'):  # #932: the default and the value
            with self.subTest(line=line):
                self.order(line)
                self.ran[:] = []
                self.opens_on_top_and_enter_follows()

    def opens_on_top_and_enter_follows(self):
        lines = self.frame(rows=18)
        self.assertEqual((self.selected(lines), self.st["top"]["lanes"]), ("demo-busy", 0))
        self.assertTrue(any(ln.startswith("lane  ") for ln in lines))  # the heading too
        seen = []
        for _ in range(8):
            seen.append(self.selected(self.frame(rows=18)))
            self.ui.apply("enter", self.st, self.m)
            self.assertEqual(self.ran[-1], ["attach", seen[-1]])
            self.ui.apply("j", self.st, self.m)
        self.assertEqual(seen, self.names(self.frame(rows=80)))

    def test_working_first_keeps_parked_below_in_both_sorts(self):
        self.order('info_lane_order = "working-first"')
        self.ui.apply("s", self.st, self.m)
        got = self.names(self.frame())
        self.assertEqual((set(got[:3]), got[3], set(got[4:])), (set(ACTIVE[1:]), "demo-asks", set(PARKED)))

    def test_a_bad_info_lane_order_is_a_bad_key_and_the_default_applies(self):
        import contextlib
        import io
        import fleet_roles
        self.order(None)
        absent = {w: self.frame(width=w) for w in (100, 48)}
        for bad in ('"busy-first"', "true", '["working-first"]', '""'):
            self.order("info_lane_order = %s" % bad)
            for width in (100, 48):
                self.assertEqual(self.frame(width=width), absent[width], (bad, width))
            fleet_roles._WARNED.clear()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                named = fleet_roles.load()[2]
            self.assertIn("info_lane_order", named or "", bad)
            self.assertRegex(err.getvalue(), r"WARN 1 bad key ignored.*info_lane_order.*waiting-first or working-first")
            with contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertNotEqual(fleet_roles.main(["check"]), 0, bad)
            self.assertIn("info_lane_order", said.getvalue())

    def json_text(self):
        """What --json prints of the pane's data, with the parked ages (real clock) held still."""
        m = self.bp.build(NOW)
        for p in m["pinned"] + m["parked"]["waits"]:
            p["ageSecs"] = None if p["ageSecs"] is None else p["ageSecs"] // 600
        return json.dumps(m)

    def test_info_lane_order_moves_only_view_1(self):
        def others():
            st = self.ui.new_state()
            return (self.ui.screen(self.m, 100, 60, self.bp.ASCII, st), self.bp.render(self.m, 100, self.bp.ASCII),
                    self.bp.items(self.m), self.json_text())
        self.order(None)
        before = others()
        self.order('info_lane_order = "working-first"')
        self.assertEqual(others(), before)
        self.assertEqual(self.m["laneOrder"], "working-first")  # the pane's own model has it, --json does not
        self.assertNotIn("laneOrder", json.loads(before[3]))

    # ---- the selection and the scroll

    def test_an_untouched_selection_stays_on_the_top_row(self):
        self.dev()
        self.frame(rows=18)
        self.park("demo-asks")  # the lane that was first is parked now: it moves down
        lines = self.frame(rows=18)
        self.assertEqual(self.st["top"]["lanes"], 0)
        self.assertEqual(self.selected(lines), "demo-busy")

    def test_a_picked_lane_keeps_the_selection_across_redraws_and_resizes(self):
        self.dev()
        self.frame(rows=18)
        self.ui.apply("j", self.st, self.m)
        self.assertEqual(self.selected(self.frame(rows=18)), "demo-busy")
        self.park("demo-asks")
        for rows, width in ((18, 100), (40, 46), (14, 60)):
            self.assertEqual(self.selected(self.frame(rows, width)), "demo-busy", (rows, width))

    def test_an_untouched_selection_stays_on_its_lane_while_the_top_shows_it(self):
        self.dev()
        self.frame()
        self.park("demo-asks")  # a tall pane still shows its row, so the detail doesn't flip to another lane
        self.assertEqual((self.selected(self.frame()), self.st["top"]["lanes"]), ("demo-asks", 0))

    def test_a_lane_that_is_gone_gives_the_selection_back_to_the_top(self):
        self.dev()
        self.frame(rows=18)
        for _ in range(2):
            self.ui.apply("j", self.st, self.m)
        self.assertEqual(self.selected(self.frame(rows=18)), "demo-calm")
        self.roster.pop("demo-calm")
        self.rebuild()
        self.assertEqual((self.selected(self.frame(rows=18)), self.st["top"]["lanes"]), ("demo-asks", 0))

    def test_a_picked_lane_is_followed_when_its_row_changes_kind(self):
        self.dev()
        self.frame()
        self.ui.apply("j", self.st, self.m)
        self.ui.apply("k", self.st, self.m)
        self.ui.apply("j", self.st, self.m)  # demo-busy, picked by hand
        g = self.goal("demo-busy", ["P1", "P2"], ["P1"], calls=[{"id": "Q9", "question": "ok?", "status": "open"}])
        self.wait_marker("demo-busy", g, ["Q9"])  # now it waits: its row is a pinned one
        self.rebuild()
        self.assertEqual(self.selected(self.frame()), "demo-busy")

    def test_g_goes_back_to_the_very_top(self):
        self.dev()
        self.frame(rows=18)
        self.ui.apply("G", self.st, self.m)
        self.frame(rows=18)
        self.assertGreater(self.st["top"]["lanes"], 0)
        self.ui.apply("g", self.st, self.m)
        self.assertIn("WAITING ON SOMEONE (1)", "\n".join(self.frame(rows=18)))  # the heading too, not only the row
        self.assertEqual(self.st["top"]["lanes"], 0)

    def test_opening_dev_mode_again_starts_at_the_top(self):
        self.dev()
        self.frame(rows=18)
        self.ui.apply("G", self.st, self.m)
        self.frame(rows=18)
        self.ui.apply("d", self.st, self.m)
        self.assertEqual(self.st["mode"], "simple")
        self.dev()
        self.assertEqual(self.names(self.frame(rows=18))[0], "demo-asks")
        self.assertEqual(self.st["top"]["lanes"], 0)

    def test_a_carried_untouched_selection_opens_at_the_top(self):
        """A kit update restarts the pane in place. v1.0.32 carries its own first row, an old parked wait."""
        fresh = self.rx.apply_carry(self.ui.new_state(), {"view": "lanes", "mode": "dev", "top": {"lanes": 0},
                                                          "sel": {"lanes": "pin:zz-pr-80h"}})
        self.st = fresh
        lines = self.frame(rows=18)
        self.assertEqual((self.selected(lines), self.st["top"]["lanes"]), ("demo-asks", 0))
        self.ui.apply("j", self.st, self.m)  # a lane picked in this kit crosses the next update
        self.st = self.rx.apply_carry(self.ui.new_state(), json.loads(json.dumps(self.rx.carry_of(self.st))))
        self.assertEqual(self.selected(self.frame(rows=18)), "demo-busy")
        self.ui.apply("g", self.st, self.m)  # and an untouched top row stays untouched
        self.st = self.rx.apply_carry(self.ui.new_state(), json.loads(json.dumps(self.rx.carry_of(self.st))))
        self.park("demo-asks")
        self.assertEqual(self.selected(self.frame(rows=18)), "demo-busy")

    def test_enter_acts_on_the_row_it_is_shown_on(self):
        self.dev()
        seen = []
        for _ in range(8):
            seen.append(self.selected(self.frame(rows=18)))
            self.ui.apply("enter", self.st, self.m)
            self.assertEqual(self.ran[-1], ["attach", seen[-1]])
            self.ui.apply("j", self.st, self.m)
        self.assertEqual(seen, self.names(self.frame(rows=80)))

    # ---- the other lane lists

    def test_the_one_glance_view_lists_live_waiters_first(self):
        lines = self.frame(rows=50)
        got = self.names(lines)
        self.assertEqual(got[:3], ["demo-busy", "demo-calm", "demo-asks"])  # WORKING, then WAITING ON YOU
        self.assertEqual(got[3:], ["zz-pr-80h"])  # the holds wait on ROUTE, not on the human (#887)
        import fleet_info_glance as gl
        self.assertEqual([i.split(":", 1)[1] for i in gl.glance_items(self.m)], got)

    def test_a_yes_lists_its_live_lanes_first(self):
        import fleet_info_glance as gl
        row = lambda name, live, done, so: {"name": name, "live": live, "done": done, "so": so, "rest": 0}  # noqa: E731
        y = {"rows": [{"id": "Q1", "title": "go", "at": None, "so": 9, "rest": 0, "h24": 0, "lanes": [
            row("zz-hold-331h", False, True, 900), row("demo-idle", True, True, 5), row("demo-busy", True, False, 50)]}],
            "source": "launcher", "desks24": 0, "other24": 0}
        lines = gl.tokens_lines(dict(self.m, glance={"yes": {"7d": y}}), 100, {"tokens": "7d"}, self.bp.ASCII)
        self.assertEqual(self.names([str(x) for x in lines]), ["demo-busy", "demo-idle", "zz-hold-331h"])

    def test_the_burn_pane_has_the_same_order_and_folds_parked_rows_first(self):
        st = self.bp.new_state()
        lines = self.bp.screen(self.m, 100, 60, self.bp.ASCII, st)
        shown = self.names(lines)
        self.assertEqual(set(shown[:4]), set(ACTIVE))
        items = [i for i in self.bp.items(self.m) if not i.startswith("desk:")]
        self.assertEqual(list(dict.fromkeys(i.split(":", 1)[1] for i in items)), shown)
        drawn = [ln.item for ln in self.bp._render(self.m, 100, self.bp.ASCII) if getattr(ln, "item", None)]
        self.assertEqual(list(dict.fromkeys(i for i in drawn if not i.startswith("desk:"))), items)  # j/k is the order
        full = self.bp.render(self.m, 100, self.bp.ASCII)
        cut = self.bp.render(self.m, 100, self.bp.ASCII, rows=len(full) - 3)
        self.assertEqual(self.names(cut)[:4], shown[:4])  # a short frame drops parked rows, no active one
        self.assertLess(len(self.names(cut)), len(shown))
        self.assertLessEqual(len(cut), len(full) - 3)
        self.assertTrue(any("more parked" in ln for ln in cut), cut)

    def test_the_burn_panes_untouched_selection_stays_on_top(self):
        st = self.bp.new_state()
        self.bp.screen(self.m, 100, 18, self.bp.ASCII, st)
        self.park("demo-asks")
        self.bp.screen(self.m, 100, 18, self.bp.ASCII, st)
        self.assertEqual((st["sel"], st["top"]), ("lane:demo-busy", 0))


if __name__ == "__main__":
    unittest.main()
