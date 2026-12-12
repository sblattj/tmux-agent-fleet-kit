"""Issue #633: while the calendar says busy, DECIDE's two-card view holds non-urgent calls for the busy block's end.

Runs the production fleet CLI against isolated state with a hand-written busy.json (a fake calendar: no source runs).
Urgent calls (AUTH asks, `urgent: true` breakages, outside-the-fleet calls due before the block ends) still show.
A missing, stale or uncovered calendar holds nothing. Call upkeep wakes DECIDE once when the held calls are back.
"""

import datetime
import json
from pathlib import Path
import unittest

from test.test_decisions import Base, FLEET, mesh
import test.test_decide_queue as quiet  # module attribute, so unittest does not rerun its tests here

MARK = "decide-hold.json"  # lib/fleet_decide_hold.py MARK; a literal so this file also runs at the base commit


def stamp(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestDecideCalendarHold(Base):
    fixture = quiet.TestDecideQueue.fixture
    opened = quiet.TestDecideQueue.opened
    store_rows = quiet.TestDecideQueue.store_rows
    queue = quiet.TestDecideQueue.queue
    ids = quiet.TestDecideQueue.ids

    def now(self):
        return datetime.datetime.now(datetime.timezone.utc)

    def calendar(self, start=-10, end=50, generated=0, covered=True, tentative=False):
        """busy.json with one block from START to END minutes from now, written GENERATED minutes from now."""
        n = self.now()
        cal = Path(self.state, "calendar")
        cal.mkdir(exist_ok=True)
        covers = {"from": stamp(n - datetime.timedelta(days=1)), "to": stamp(n + datetime.timedelta(days=7))}
        if not covered:
            covers = {"from": stamp(n + datetime.timedelta(days=2)), "to": stamp(n + datetime.timedelta(days=7))}
        Path(cal, "busy.json").write_text(json.dumps({
            "version": 1, "generatedAt": stamp(n + datetime.timedelta(minutes=generated)),
            "sources": {"cal": {"ok": True, "covers": covers, "changesOnly": False}},
            "busy": [{"start": stamp(n + datetime.timedelta(minutes=start)),
                      "end": stamp(n + datetime.timedelta(minutes=end)), **({"tentative": True} if tentative else {})}]}))

    def test_busy_holds_an_ordinary_call_and_says_until_when(self):
        self.opened("Q10")
        self.store_rows()
        self.calendar()
        out = self.queue()
        self.assertEqual(self.ids(out), [], out)
        self.assertIn("Busy until ", out)
        self.assertIn("1 call waits for then. Urgent calls still show.", out)

    def test_controls_no_hold_without_fresh_covered_busy(self):
        self.opened("Q10")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10"])  # no busy.json
        Path(self.state, "decisions-queue.json").unlink()
        for label, kw in (("stale", {"generated": -20}), ("uncovered", {"covered": False}),
                          ("free now", {"start": -60, "end": -5}), ("later block", {"start": 30, "end": 60})):
            with self.subTest(label):
                self.calendar(**kw)
                out = self.queue()
                self.assertEqual(self.ids(out), ["Q10"], out)
                self.assertNotIn("Busy until", out)
                Path(self.state, "decisions-queue.json").unlink()
        Path(self.state, "calendar", "busy.json").write_text("{not json")
        self.assertEqual(self.ids(self.queue()), ["Q10"])

    def test_urgent_calls_still_show_while_busy(self):
        self.opened("Q10", offset=0)                          # ordinary: held
        self.opened("Q20", offset=1, **{"from": "AUTH"})        # AUTH ask
        self.opened("Q30", offset=2, urgent=True)             # breakage
        self.opened("Q40", offset=3, ttl="30m", external=True)  # outside the fleet, due inside the block
        self.opened("Q50", offset=4, ttl="3h", external=True)   # outside the fleet, due after the block: held
        self.store_rows()
        self.calendar(start=-5, end=55)
        out = self.queue()
        self.assertEqual(sorted(self.ids(out)), ["Q20", "Q40"], out)
        self.assertIn("2 calls wait for then.", out)
        Path(self.state, "decisions-queue.json").unlink()
        rows = [row for row in self.rows_to_write if row["id"] in ("Q30", "Q50", "Q10")]
        self.rows_to_write = rows
        self.store_rows()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q30"], out)
        self.assertIn("2 calls wait for then.", out)

    def test_a_card_already_shown_keeps_its_slot(self):
        self.opened("Q10")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10"])
        self.calendar()
        self.opened("Q20", offset=1)
        self.store_rows()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10"], out)
        self.assertIn("1 call waits for then.", out)

    def test_urgent_call_moves_a_non_urgent_card_out_when_both_slots_are_full(self):
        self.opened("Q10")
        self.opened("Q20", offset=1)
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.calendar()
        self.opened("Q30", offset=2, **{"from": "AUTH"})
        self.store_rows()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10", "Q30"], out)
        self.assertIn("1 call waits for then.", out)

    def test_a_local_call_due_inside_the_block_shows(self):
        self.opened("Q10", ttl="40m")  # opened 10 minutes ago: due in 30, the block ends in 50
        self.opened("Q20", offset=1, ttl="24h")
        self.store_rows()
        self.calendar()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10"], out)
        self.assertIn("1 call waits for then.", out)

    def test_a_tentative_block_holds_like_a_busy_one(self):
        self.opened("Q10")
        self.store_rows()
        self.calendar(tentative=True)
        self.assertEqual(self.ids(self.queue()), [])

    def test_upkeep_never_announces_a_card_already_shown(self):
        self.opened("Q10")
        self.store_rows()
        self.calendar()
        self.run_ok([FLEET, "decisions", "upkeep"])
        Path(self.state, "decisions-queue.json").write_text(json.dumps({"slots": ["Q10", None]}))
        self.calendar(start=-60, end=-1)
        self.run_ok([FLEET, "decisions", "upkeep"])
        self.assertFalse([m for m in self.inbox("DECISIONS") if "HELD-CALLS" in m.get("text", "")])
        self.assertFalse(Path(self.state, MARK).exists())

    def test_upkeep_wakes_decide_once_when_the_block_ends(self):
        self.opened("Q10")
        self.store_rows()
        self.calendar()
        self.run_ok([FLEET, "decisions", "upkeep"])
        mark = json.loads(Path(self.state, MARK).read_text())
        self.assertEqual(mark["held"], ["Q10"])
        self.assertFalse([m for m in self.inbox("DECISIONS") if "HELD-CALLS" in m.get("text", "")])
        self.calendar(start=-60, end=-1)  # the block is over
        self.run_ok([FLEET, "decisions", "upkeep"])
        woke = [m for m in self.inbox("DECISIONS") if "HELD-CALLS" in m.get("text", "")]
        self.assertEqual(len(woke), 1, woke)
        self.assertIn("(Q10)", woke[0]["text"])
        self.assertFalse(Path(self.state, MARK).exists())
        self.run_ok([FLEET, "decisions", "upkeep"])
        self.assertEqual(len([m for m in self.inbox("DECISIONS") if "HELD-CALLS" in m.get("text", "")]), 1)
        self.assertEqual(self.ids(self.queue()), ["Q10"])

    def test_decision_open_keeps_urgent_and_refuses_a_non_boolean(self):
        out = mesh.call_tool("decision_open", {"from": "lane-a", "question": "Build is broken on main: revert?",
                                               "urgent": True, "options": ["revert", "wait"]})
        cid = next(row["id"] for row in mesh.decisions() if row.get("question", "").startswith("Build is broken"))
        self.assertIs(mesh.get_decision(cid).get("urgent"), True, out)
        bad = mesh.call_tool("decision_open", {"from": "lane-a", "question": "Another one?", "urgent": "yes"})
        self.assertIn("urgent", str(bad))
        self.assertFalse([row for row in mesh.decisions() if row.get("question") == "Another one?"])


if __name__ == "__main__":
    unittest.main()
