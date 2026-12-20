"""A call's one-sentence summary and the options of an answered call (issue #996).

The summary: kept and shown on open and revise, refused when too long, never left standing when the call asks
something else. `fleet decisions recent --json`: each call's options as they read when it was answered.

Every test runs on a temp FLEET_STATE with stub binaries (test_decisions.Base).
Run: python3 -m unittest test/test_call_summary.py
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_decisions as td  # noqa: E402
import test_revisions as tr  # noqa: E402

SHORT = "Retry a failed widget three times or five?"
OPTS = [{"letter": "a", "text": "cap at 3", "rec": True, "downside": "a slow host fails sooner"},
        {"letter": "b", "text": "cap at 5"}]


class TestRule(unittest.TestCase):
    """What a revision does to a standing summary."""

    def revise(self, changes, **kw):
        r = tr.row(summary=SHORT, **kw)
        return r, tr.rv.apply_revision(r, changes, "why", "lane-a")

    def test_new_question_drops_the_old_summary_and_records_it(self):
        r, e = self.revise({"question": tr.Q_REWORD})
        self.assertNotIn("summary", r)
        self.assertEqual((e["old"]["summary"], e["new"]["summary"]), (SHORT, None))
        self.assertIn("summary", e["changed"])

    def test_new_option_text_or_count_drops_it(self):
        base = tr.row()["options"]
        for options in ([base[0], dict(base[1], text="cap at 9")], base + [{"letter": "c", "text": "no cap"}]):
            r, _ = self.revise({"options": options})
            self.assertNotIn("summary", r)

    def test_moved_rec_downside_claims_or_spacing_keep_it(self):
        base = tr.row()["options"]
        for changes in ({"options": [dict(base[0], rec=False), dict(base[1], rec=True)]},
                        {"options": [dict(base[0], downside="slower"), base[1]]},
                        {"claims": [{"id": "c1", "text": "three is the default"}]},
                        {"question": tr.Q.replace(" ", "  ")}):
            r, _ = self.revise(changes)
            self.assertEqual(r["summary"], SHORT, changes)

    def test_a_summary_given_with_the_new_question_stands_even_when_it_is_the_same(self):
        for s in ("Three tries with jitter, or five?", SHORT):
            r, _ = self.revise({"question": tr.Q_REWORD, "summary": s})
            self.assertEqual(r["summary"], s)

    def test_row_without_a_summary_gets_none(self):
        r = tr.row()
        e = tr.rv.apply_revision(r, {"question": tr.Q_REWORD}, "why", "lane-a")
        self.assertEqual(e["changed"], ["question"])
        self.assertNotIn("summary", r)

    def test_as_of_rev_undoes_later_revisions_only(self):
        r, _ = self.revise({"question": tr.Q_REWORD})
        tr.rv.apply_revision(r, {"options": tr.row()["options"][:1]}, "why", "lane-a")
        one, two = tr.rv.as_of_rev(r, 1), tr.rv.as_of_rev(r, 2)
        self.assertEqual((one["question"], one["summary"], len(one["options"])), (tr.Q, SHORT, 2))
        self.assertEqual((two["question"], two.get("summary"), len(two["options"])), (tr.Q_REWORD, None, 2))
        for rev in (3, None, "x"):
            self.assertEqual(len(tr.rv.as_of_rev(r, rev)["options"]), 1)


class TestStore(td.Base):
    def fixture(self):
        """No calls: each test opens its own Q1."""

    def lists(self):
        """The first call of each open list's JSON."""
        out = {}
        for name in ("ll", "lc", "lr"):
            rows = json.loads(self.ok(self.cli(name, "--json")))
            out[name] = (rows if isinstance(rows, list) else rows["calls"])[0]
        return out

    def ok(self, p):
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def cli(self, *args):
        return self.fleet(*args)

    def opened(self, **kw):
        return self.tool("decision_open", dict({"question": tr.Q, "options": OPTS}, **kw))

    def tool(self, name, args):
        res = td.mesh.call_tool(name, dict(args, **{"from": "lane-a"}))
        return res["isError"], res["content"][0]["text"]

    def row(self):
        with open(os.path.join(self.state, "decisions.jsonl")) as f:
            return json.loads(f.readlines()[-1])

    def test_open_keeps_it_and_every_list_shows_it(self):
        self.opened(summary="  Retry a failed widget\n three times or five? ")
        self.assertEqual(self.row()["summary"], SHORT, "one line, spaces collapsed")
        for name, call in self.lists().items():
            self.assertEqual(call["summary"], SHORT, name)
        self.assertIn("In short: " + SHORT, self.ok(self.cli("ll", "--width", "120")))
        self.assertIn(SHORT, self.ok(self.cli("lr", "--width", "200")))

    def test_a_call_without_one_is_null_and_prints_as_before(self):
        self.opened()
        self.assertNotIn("summary", self.row())
        for name, call in self.lists().items():
            self.assertIsNone(call["summary"], name)
        self.assertNotIn("In short", self.ok(self.cli("ll")))

    def test_too_long_is_refused_with_the_numbers_on_open_and_revise(self):
        self.assert_refused(self.opened(summary="x" * 91))
        self.assertFalse(os.path.exists(os.path.join(self.state, "decisions.jsonl")))
        self.opened(summary="y" * 90)
        self.assert_refused(self.tool("decision_revise", {"id": "Q1", "summary": "x" * 91, "why": "w"}))
        p = self.cli("revise", "Q1", "--summary", "x" * 91, "--why", "w")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("91 characters and the limit is 90", p.stdout + p.stderr)
        self.assertEqual(self.row()["summary"], "y" * 90)

    def assert_refused(self, res):
        self.assertTrue(res[0], res)
        self.assertIn("91 characters and the limit is 90", res[1])

    def test_ask_takes_a_summary(self):
        self.ok(self.cli("ask", tr.Q, "--options", "cap at 3,cap at 5", "--summary", SHORT))
        self.assertEqual(self.row()["summary"], SHORT)
        self.assertNotEqual(self.cli("ask", "Another thing?", "--summary", "x" * 91).returncode, 0)

    def test_mcp_revise_says_the_old_one_was_dropped(self):
        self.opened(summary=SHORT)
        err, text = self.tool("decision_revise", {"id": "Q1", "question": tr.Q_REWORD, "why": "jitter"})
        self.assertFalse(err, text)
        self.assertIn("old summary was dropped", text)
        self.assertNotIn("summary", self.row())

    def test_a_new_summary_does_not_split_a_joined_call_but_new_options_do(self):
        self.opened()
        td.mesh.update_decision("Q1", lambda row: row.update(askers=["lane-a", "lane-b"]))
        err, text = self.tool("decision_revise", {"id": "Q1", "summary": SHORT, "why": "short line"})
        self.assertFalse(err, text)
        self.assertEqual([r["askers"] for r in td.mesh.decisions()], [["lane-a", "lane-b"]])
        err, text = self.tool("decision_revise", {"id": "Q1", "options": ["cap at 3", "cap at 9"], "why": "new cap"})
        self.assertFalse(err, text)
        rows = {r["from"]: r for r in td.mesh.decisions()}
        self.assertEqual(len(rows), 2, "control: changed options split it")
        self.assertIsNone(rows["lane-a"].get("summary"))
        self.assertEqual(rows["lane-b"]["summary"], SHORT, "the other asker keeps the call as it was, summary too")

    def test_cli_revise_sets_it_and_a_new_question_drops_it_and_says_so(self):
        self.opened()
        out = json.loads(self.ok(self.cli("revise", "Q1", "--summary", SHORT, "--why", "short line")))
        self.assertEqual(out["summary"], SHORT)
        self.assertIn("rev 2", out["revSummary"])
        out = json.loads(self.ok(self.cli("revise", "Q1", "--question", tr.Q_REWORD, "--why", "jitter")))
        self.assertIsNone(out["summary"])
        self.assertIn("dropped", out["summaryDropped"])
        self.assertNotIn("summary", self.row())
        self.assertIsNone(self.lists()["lr"]["summary"])

    def test_lr_fits_a_narrow_pane_and_keeps_the_rec(self):
        ct = tr._load("fleet_calls_table", os.path.join(tr.LIB, "fleet_calls_table.py"))
        r = {"id": "Q910", "age": "1h", "stale": True, "options": 2, "rec": "a", "recText": "approve the change " * 4,
             "deskRec": "b", "deskRecText": "comment only and wait " * 4, "summary": "word " * 18}
        for width in (60, 80, 120):
            line = ct._lr_line(r, 4, 3, width)
            self.assertLessEqual(len(line), width)
            for part in ("Q910", "STALE", "word", "rec a: a", "DECIDE b: c"):
                self.assertIn(part, line, width)

    def test_a_new_summary_does_not_make_a_stale_call_fresh(self):
        self.opened()
        td.mesh.update_decision("Q1", lambda row: row.update(at="2026-01-01T00:00:00Z",
                                                                  recheckAfter="2026-01-02T00:00:00Z"))
        self.assertTrue(self.lists()["ll"]["stale"])
        err, text = self.tool("decision_revise", {"id": "Q1", "summary": SHORT, "why": "short line"})
        self.assertFalse(err, text)
        call = self.lists()["ll"]
        self.assertEqual((call["summary"], call["stale"]), (SHORT, True))
        self.assertEqual(self.row()["recheckAfter"], "2026-01-02T00:00:00Z")
        self.tool("decision_revise", {"id": "Q1", "question": tr.Q_REWORD, "why": "jitter"})
        self.assertFalse(self.lists()["ll"]["stale"], "control: a revised question restarts the TTL")

    def recent(self):
        return json.loads(self.ok(self.cli("recent", "--json")))

    def test_recent_gives_the_options_as_answered(self):
        self.opened(summary=SHORT)
        self.ok(self.cli("pick", "Q1", "a"))
        r = self.recent()[0]
        self.assertEqual((r["pick"], r["summary"]), ("a", SHORT))
        self.assertEqual(r["options"], [
            {"letter": "a", "text": "cap at 3", "rec": True, "downside": "a slow host fails sooner"},
            {"letter": "b", "text": "cap at 5", "rec": False, "downside": None}])

    def test_recent_undoes_a_revision_made_after_the_answered_rev(self):
        self.opened(summary=SHORT)
        self.ok(self.cli("pick", "Q1", "a"))
        d = self.row()
        d.update(rev=2, answeredRev=1, options=[{"letter": "a", "text": "cap at 9"}], revisions=[
            {"rev": 2, "old": {"options": OPTS}, "new": {"options": [{"letter": "a", "text": "cap at 9"}]}}])
        self.write([d])
        self.assertEqual([o["text"] for o in self.recent()[0]["options"]], ["cap at 3", "cap at 5"])

    def write(self, rows):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))

    def test_recent_reads_old_rows(self):
        base = {"from": "lane-a", "status": "answered", "question": "Ship it?", "answeredAt": "2026-01-01T00:00:00Z"}
        self.write([dict(base, id="Q1", answer="a", options=["yes (Recommended)", "no"]),
                    dict(base, id="Q2", answer="fine"), dict(base, id="Q3", answer="fine", options=None)])
        got = {r["id"]: r for r in self.recent()}
        self.assertEqual([(o["letter"], o["text"], o["rec"]) for o in got["Q1"]["options"]],
                         [("a", "yes", True), ("b", "no", False)])
        self.assertEqual((got["Q2"]["options"], got["Q3"]["options"]), ([], []))
        self.assertIsNone(got["Q1"]["summary"])

    def test_recent_reads_a_call_only_the_desk_holds(self):
        with open(self.goal, "w") as f:
            json.dump({"openCalls": [{"id": "Q7", "from": "lane-a", "status": "answered", "question": "Ship it?",
                                      "options": ["yes", "no"], "answer": "a", "answeredAt": "2026-01-01T00:00:00Z"},
                                     {"id": "Q8", "from": "lane-a", "status": "answered", "question": "Why?",
                                      "answer": "fine", "answeredAt": "2026-01-01T00:00:00Z"}]}, f)
        got = {r["id"]: r for r in self.recent()}
        self.assertEqual([o["text"] for o in got["Q7"]["options"]], ["yes", "no"])
        self.assertEqual((got["Q7"]["summary"], got["Q8"]["summary"], got["Q8"]["options"]), (None, None, []))


class TestDeskCopy(unittest.TestCase):
    """The desk's goal file keeps a copy of a call; a dropped summary must not live on there."""
    setUp, tearDown = tr.Wired.setUp, tr.Wired.tearDown
    sh, run_ok, tool, goal_item = tr.Wired.sh, tr.Wired.run_ok, tr.Wired.tool, tr.Wired.goal_item

    def test_dropped_summary_shows_nowhere(self):
        self.tool("decision_revise", {"from": "lane-a", "id": "Q1", "summary": SHORT, "why": "short line"})
        self.assertIn(SHORT, self.run_ok([tr.FLEET, "decisions", "state", "--json"]).stdout)
        p = self.run_ok([tr.DESK, "revise", "Q1", tr.Q_REWORD, "jitter"])
        self.assertIn("NOTE the old summary was dropped", p.stdout)
        self.assertNotIn("summary", self.goal_item()[0])
        cards = json.loads(self.run_ok([tr.FLEET, "decisions", "state", "--json"]).stdout)["open"]
        self.assertIsNone([c for c in cards if c["id"] == "Q1"][0]["summary"])
        p = self.run_ok([tr.DESK, "revise", "Q1", tr.Q, "no jitter after all", SHORT])
        self.assertEqual(p.stdout.strip(), "OK")
        with open(os.path.join(self.state, "decisions.jsonl")) as f:
            self.assertEqual(json.loads(f.readline())["summary"], SHORT)


if __name__ == "__main__":
    unittest.main()
