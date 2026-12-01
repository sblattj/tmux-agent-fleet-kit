"""Issue #141: `fleet decisions ll` (and `--json`) prints every open call in one table, oldest first: id, age (with
the #140 TTL, last refresh and STALE flag), asker, question, options with the asker's letters and `(rec)` where it
sits, the rec (or `no rec`), and each option's tradeoff (`downside: not given` when the asker gave none).

Runs on a temp FLEET_STATE (no live fleet). Run: python3 -m unittest test/test_calls_ll.py
"""
import datetime
import importlib.util
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TD = _load("test_decisions_base_ll", os.path.join(ROOT, "test", "test_decisions.py"))


def iso_ago(hours):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def rows():
    return [
        # oldest: a PR post call, 5h old, so past its 2h external TTL
        {"id": "Q364", "at": iso_ago(5), "from": "pr-acme-widget-12", "status": "open",
         "question": "Post the needs-work review on acme/widget#12 (draft attached)?",
         "options": [{"letter": "a", "text": "post needs work", "rec": True,
                      "downside": "the author waits on another round"},
                     {"letter": "b", "text": "hold: do not post", "downside": "the PR sits unreviewed"}]},
        # the rec sits mid-list; option c has no downside
        {"id": "Q365", "at": iso_ago(3), "from": "lane-a", "status": "open",
         "question": "Which colour for the working dot in the widget panel header?",
         "options": [{"letter": "a", "text": "green", "downside": "clashes with the ok badge"},
                     {"letter": "b", "text": "mint", "rec": True, "downside": "low contrast on light themes"},
                     {"letter": "c", "text": "blue"}]},
        # no rec at all
        {"id": "Q367", "at": iso_ago(1), "from": "lane-b", "status": "open",
         "question": "Retry the flaky migration test once, or quarantine it?",
         "options": [{"letter": "a", "text": "retry once", "downside": "may flake again"},
                     {"letter": "b", "text": "quarantine it", "downside": "hides a real failure"}]},
        # closed calls stay out
        {"id": "Q360", "at": iso_ago(9), "from": "lane-c", "status": "answered", "answer": "a",
         "question": "Rename the widget lane?", "options": [{"letter": "a", "text": "yes"}]},
        {"id": "Q361", "at": iso_ago(8), "from": "lane-c", "status": "answered-elsewhere",
         "question": "Drop the old dashboard?", "options": [{"letter": "a", "text": "drop it"}]},
    ]


class TestLl(TD.Base):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for r in rows():
                f.write(json.dumps(r) + "\n")

    def ll(self, *args):
        p = self.fleet("ll", *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def block(self, out, cid):
        """The lines of one call's row: from the line starting with its id to the next row rule."""
        lines = out.splitlines()
        start = [i for i, ln in enumerate(lines) if ln.startswith(cid + " ")][0]
        end = next((i for i in range(start + 1, len(lines)) if set(lines[i]) <= set("-+")), len(lines))
        return lines[start:end]

    def col(self, out, cid, n):
        """Column n (0-based) of a call's row, its wrapped lines joined with spaces."""
        parts = [[c.strip() for c in ln.split(" | ")] for ln in self.block(out, cid)]
        return " ".join(p[n] for p in parts if len(p) > n and p[n]).strip()

    def test_three_open_calls_three_rows_oldest_first(self):
        out = self.ll("--width", "80")
        ids = [m.group(1) for m in re.finditer(r"^(Q\d+) ", out, re.M)]
        self.assertEqual(ids, ["Q364", "Q365", "Q367"])

    def test_answered_and_closed_calls_are_left_out(self):
        out = self.ll("--width", "80")
        self.assertNotIn("Q360", out)
        self.assertNotIn("Q361", out)

    def test_letters_and_rec_position_are_kept(self):
        out = self.ll("--width", "120")
        opts = self.col(out, "Q365", 4)
        self.assertRegex(opts, r"a: green .*b: mint \(rec\) .*c: blue")
        self.assertNotIn("(rec)", opts.split("b: mint")[0])
        self.assertEqual(self.col(out, "Q365", 5), "b")
        self.assertEqual(self.col(out, "Q367", 5), "no rec")
        self.assertNotIn("(rec)", self.col(out, "Q367", 4))

    def test_every_option_carries_its_tradeoff(self):
        out = self.ll("--width", "120")
        trade = self.col(out, "Q365", 6)
        self.assertIn("clashes with the ok badge", trade)
        self.assertIn("low contrast on light themes", trade)
        self.assertIn("downside: not given", trade)

    def test_age_ttl_refresh_and_stale_flag(self):
        out = self.ll("--width", "80")
        age = self.col(out, "Q364", 1)
        self.assertIn("5h", age)
        self.assertIn("STALE", age)
        self.assertIn("ttl 2h", age)
        self.assertIn("not refr", age)
        self.assertNotIn("STALE", self.col(out, "Q367", 1))

    def test_fits_80_columns(self):
        out = self.ll("--width", "80")
        long = [ln for ln in out.splitlines() if len(ln) > 80]
        self.assertEqual(long, [], "\n".join(long))

    def test_width_defaults_to_columns(self):
        p = self.fleet("ll", env={"COLUMNS": "72"})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([ln for ln in p.stdout.splitlines() if len(ln) > 72], [])

    def test_json(self):
        d = json.loads(self.ll("--json"))
        self.assertEqual([c["id"] for c in d["calls"]], ["Q364", "Q365", "Q367"])
        q364, q365, q367 = d["calls"]
        self.assertTrue(q364["stale"])
        self.assertEqual(q364["ttl"], "2h")
        self.assertIsNone(q364["refreshedAt"])
        self.assertIn("STALE: asked 5h ago", q364["ageText"])
        self.assertEqual(q365["rec"], "b")
        self.assertIsNone(q367["rec"])
        self.assertEqual([(o["letter"], o["rec"]) for o in q365["options"]], [("a", False), ("b", True), ("c", False)])
        self.assertEqual(q365["options"][2]["tradeoff"], "downside: not given")
        self.assertEqual(q365["options"][0]["tradeoff"], "clashes with the ok badge")

    def test_rec_written_in_the_option_text_counts(self):
        with open(os.path.join(self.state, "decisions.jsonl"), "a") as f:
            f.write(json.dumps({"id": "Q368", "at": iso_ago(0.5), "from": "lane-d", "status": "open",
                                "question": "Bump the widget pin?",
                                "options": ["Keep the pin", "Bump it now (Recommended: the fix is in)"]}) + "\n")
        d = {c["id"]: c for c in json.loads(self.ll("--json"))["calls"]}
        self.assertEqual(d["Q368"]["rec"], "b")
        self.assertEqual(self.col(self.ll("--width", "120"), "Q368", 5), "b")

    def test_a_call_the_desk_already_closed_is_left_out(self):
        with open(self.goal) as f:
            g = json.load(f)
        key = "openCalls" if "openCalls" in g else "openForHuman"
        g[key].append({"id": "Q365", "status": "answered", "answer": "365b", "from": "lane-a"})
        with open(self.goal, "w") as f:
            json.dump(g, f)
        out = self.ll("--width", "80")
        self.assertNotRegex(out, r"(?m)^Q365 ")
        self.assertIn("already closed on the desk", out)
        self.assertIn("Q365", out.splitlines()[-1] + out.splitlines()[-2])
        d = json.loads(self.ll("--json"))
        self.assertEqual([c["id"] for c in d["calls"]], ["Q364", "Q367"])
        self.assertEqual(d["closedOnDesk"], ["Q365"])

    def test_no_open_calls(self):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write(json.dumps(rows()[3]) + "\n")
        self.assertIn("No open calls.", self.ll())
        self.assertEqual(json.loads(self.ll("--json"))["calls"], [])

    def test_a_lane_can_read_it(self):
        p = self.fleet("ll", env={"FLEET_ROLE": "worker", "FLEET_NAME": "lane-a"})
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
