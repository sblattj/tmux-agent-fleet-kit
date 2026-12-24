"""Issue #887: the info pane's WAITING ON YOU shows only what waits on the human: a call that is open in decisions.jsonl
and that the lane asked or joined. Made-up lanes in a mktemp home, built by the pane's own read. Every frame also holds
one real open call, so a check that a row is absent can't pass on an empty list.

Run: python3 -m unittest test/test_info_waiting_on_you.py
"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(os.path.dirname(HERE), "lib")):
    if p not in sys.path:
        sys.path.insert(0, p)
import test_burn_pane as tb  # noqa: E402  (the fixture helpers; as a module, so its tests don't run here too)

NOW = tb.NOW
REAL = "demo-real"


class WaitingOnYou(tb.Base):
    def build(self):
        self.calls = []
        self.waits(REAL, "Q7", "which color?")
        self.call("Q7", REAL, "which color?")
        self.lane("ROUTE", "d1", role="route")
        self.usage("d1", (1000, 12000, 30000))

    def waits(self, name, cid, question, status="live", **call):
        """A lane in GOAL WAIT on one open call of its goal file."""
        sid = "s-" + name
        g = self.goal(name, ["P1", "P2"], ["P1"], action="P2: go on",
                      calls=[dict({"id": cid, "question": question, "status": "open"}, **call)])
        self.lane(name, sid, status=status, goalFile=g)
        if status == "live":
            self.usage(sid, (1200, 3000, 1000))
        self.wait_marker(name, g, [cid])

    def call(self, cid, asker, question, status="open", **kw):
        self.calls.append(dict({"id": cid, "at": tb.iso(NOW - 9000), "from": asker, "question": question, "options": [],
                                "status": status, "answer": None if status == "open" else "a", "laneCall": True}, **kw))
        self.store("".join(json.dumps(c) + "\n" for c in self.calls))

    def store(self, text):
        self.put(os.path.join(self.state, "decisions.jsonl"), text)

    def setUp(self):
        super().setUp()
        env = self.env(FLEET_INFO_PIECES_OFF="", FLEET_INFO_COST_CMD="")
        saved = {k: os.environ.get(k) for k in env}

        def restore():
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.addCleanup(restore)
        os.environ.update(env)
        had = sys.modules.get("fleet_burn_extra", "missing")
        sys.modules["fleet_burn_extra"] = None
        self.addCleanup(lambda: sys.modules.pop("fleet_burn_extra", None) if had == "missing"
                        else sys.modules.__setitem__("fleet_burn_extra", had))
        import fleet_burn_pane as bp
        import fleet_info_glance as glance
        import fleet_info_views as V
        self.bp, self.glance = bp, glance
        self.ui = V.UI(bp.ASCII)
        self.ui.run = lambda args: "ok"

    # ---- helpers

    def model(self):
        self.write_roster()
        self.m = self.ui.build(NOW)
        self.st = self.ui.new_state()
        return self.m

    def simple(self, width=100):
        return [str(ln).rstrip() for ln in self.ui.screen(self.m, width, 60, self.bp.ASCII, self.st)]

    def you(self, width=100):
        """The lines under WAITING ON YOU."""
        out, on = [], False
        for ln in self.simple(width):
            if ln.startswith("WAITING ON YOU"):
                on = True
            elif on and not ln.strip():
                break
            elif on:
                out.append(ln)
        return out

    def rows(self, width=100):
        return [ln.lstrip("*> ").split(" ")[0] for ln in self.you(width) if ln[:1] in "*>"]

    def count(self, width=100):
        word = "wait" if width < 60 else "waiting on you"
        line = next(ln for ln in self.simple(width) if word + " " in ln and ln.startswith("* "))
        return line.split(word)[0].split("*")[-1].strip()

    def dev_row(self, name):
        """The lane's row in dev mode's lane list."""
        st = self.ui.new_state()
        self.ui.apply("d", st, self.m)
        lines = [str(ln).replace("\x1b[7m", "").replace("\x1b[0m", "").lstrip("*>v ").rstrip()
                 for ln in self.ui.screen(self.m, 120, 60, self.bp.ASCII, st)]
        return next(ln for ln in lines if ln.startswith(name))

    def only_real(self):
        for width in (100, 46):
            self.assertEqual(self.rows(width), [REAL], "%d columns\n%s" % (width, "\n".join(self.simple(width))))
            self.assertEqual(self.count(width), "1")
        its = self.glance.glance_items(self.m)
        self.assertEqual([i for i in its if i.startswith("lane:demo-")], ["lane:" + REAL], "the keys visit the rows shown")

    # ---- the four wrong rows

    def test_a_call_answered_in_the_store_does_not_wait_on_you(self):
        self.waits("demo-done", "Q5", "ship it?")
        self.call("Q5", "demo-done", "ship it?", status="answered")
        self.model()
        self.only_real()
        row = self.dev_row("demo-done")
        self.assertIn("Q5 (answered) ship it?", row)
        self.assertNotIn("DECIDE", row)

    def test_an_answered_id_reused_for_a_wait_on_a_peer_does_not_wait_on_you(self):
        self.waits("demo-peer", "Q5", "the other fleet merges first", on="peer@other")
        self.waits("demo-peer2", "Q6", "the other fleet tests first")  # no "on"
        self.call("Q5", "demo-peer", "ship it?", status="answered")
        self.call("Q6", "demo-peer2", "ship that?", status="answered")
        self.model()
        self.only_real()
        self.assertIn("peer@other", self.dev_row("demo-peer "))
        self.assertNotIn("DECIDE", self.dev_row("demo-peer2"))

    def test_a_hold_on_route_does_not_wait_on_you(self):
        self.waits("demo-hold", "R1", "PUBLISH GO", on="ROUTE")
        self.model()
        self.only_real()
        self.assertIn("ROUTE", self.dev_row("demo-hold"))

    def test_a_lane_local_id_is_not_the_desks_call_of_that_number(self):
        self.waits("demo-local", "Q1", "which table?")
        self.call("Q1", "demo-other", "an old call", status="answered")
        self.model()
        self.only_real()
        row = self.dev_row("demo-local")
        self.assertIn("Q1 (not its call) which table?", row)
        self.assertNotIn("DECIDE", row)

    # ---- whose call it is

    def test_another_lanes_open_call_is_not_this_lanes(self):
        self.waits("demo-local", "Q2", "which table?")
        self.call("Q2", "demo-other", "a call of another lane")
        self.model()
        self.only_real()
        self.assertIn("+1 more open call (", "\n".join(self.you()), "that open call is still said")

    def test_an_id_the_store_never_had_is_not_a_desk_call(self):
        self.waits("demo-local", "Q99", "which table?")
        self.model()
        self.only_real()
        self.assertIn("Q99 (not on the desk)", self.dev_row("demo-local"))

    def test_auth_asks_do_not_wait_on_you_here(self):
        self.waits("demo-auth", "A4", "cloud login")
        self.model()
        self.only_real()
        self.assertIn("AUTH", self.dev_row("demo-auth"))

    # ---- a real open call is never hidden

    def test_real_open_calls_show(self):
        self.waits("demo-joined", "Q8", "my words for it")
        self.call("Q8", "demo-other", "the question on the desk", askers=["demo-other", "demo-joined"])
        self.waits("demo-alias", "Q9", "by the old id")
        self.call("Q30", "demo-alias", "renumbered", aliases=["Q9"])
        self.waits("demo-parked", "Q10", "just parked", status="parked")
        self.call("Q10", "demo-parked", "just parked")
        self.model()
        self.assertEqual(sorted(self.rows()), ["demo-alias", "demo-joined", "demo-parked", REAL])
        self.assertEqual(self.count(), "4")
        self.assertRegex("\n".join(self.you()), r"Q8  [A-Z][A-Z0-9 -]+  the question on the desk")  # label (#1052), then the desk's words
        self.assertNotIn("more open call", "\n".join(self.you()))

    def test_a_lane_that_waits_on_two_calls_says_so(self):
        g = self.goal("demo-two", ["P1"], [], calls=[{"id": q, "question": q, "status": "open"} for q in ("Q5", "Q8", "Q9")])
        self.lane("demo-two", "s-two", goalFile=g)
        self.usage("s-two", (1200, 3000, 1000))
        self.wait_marker("demo-two", g, ["Q5", "Q8", "Q9"])
        self.call("Q5", "demo-two", "old", status="answered")
        self.call("Q8", "demo-two", "first")
        self.call("Q9", "demo-two", "second")
        self.model()
        self.assertRegex(next(ln for ln in self.you() if "demo-two" in ln), r"Q8 \+1  [A-Z][A-Z0-9 -]+  first")  # its label first (#1052)

    def test_an_open_call_of_a_lane_still_at_work_is_counted(self):
        self.call("Q11", "demo-busy", "asked while working on")
        self.call("Q12", "DECIDE", "the desk's own")
        self.model()
        self.only_real()
        self.assertIn("+2 more open calls (", "\n".join(self.you()))

    # ---- the store can't be read

    def unknown(self):
        self.model()
        for width in (100, 46):
            self.assertEqual(self.rows(width), [])
            self.assertEqual(self.count(width), "?")
            self.assertIn("? can't read the call store", "\n".join(self.you(width)))
        self.assertIn("FLEET  calls unknown", "\n".join(self.simple()))
        row = self.dev_row(REAL)
        self.assertIn("Q7 (unchecked) which color?", row)
        self.assertIn("DECIDE?", row)

    def test_an_unreadable_store_is_said(self):
        path = os.path.join(self.state, "decisions.jsonl")
        os.unlink(path)
        os.mkdir(path)  # a read raises, also for root
        self.unknown()

    def test_a_store_that_is_gone_is_said_when_a_lane_names_a_call(self):
        os.unlink(os.path.join(self.state, "decisions.jsonl"))
        self.unknown()

    def test_no_store_and_no_call_is_just_quiet(self):
        os.unlink(os.path.join(self.state, "decisions.jsonl"))
        self.waits(REAL, "R1", "PUBLISH GO", on="ROUTE")
        self.model()
        self.assertEqual((self.you(), self.count()), ([], "0"))

    def test_a_broken_row_is_said_and_the_rest_still_show(self):
        with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
            f.write('{"id": "Q8", "from": \n')
        self.model()
        self.assertEqual(self.rows(), [REAL])
        self.assertIn("1 unreadable row in the call store", "\n".join(self.you()))


if __name__ == "__main__":
    unittest.main()
