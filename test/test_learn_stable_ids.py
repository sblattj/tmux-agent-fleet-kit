#!/usr/bin/env python3
"""test_learn_stable_ids.py: `fleet learn rebuild` keeps every surviving row's lid and card's cid (issue #252).

Before the fix a rebuild moved the ledger aside and counted ids up from an empty one, so a row the rebuild did not
bring back (here a dropped one ahead of the reviewed row) shifted every lid after it: L3 became L2, and anything
that named a row by number (a review written before source keys, a note, `fleet learn show L3`) then named another
row. ids.jsonl is now a kept registry: a rebuild gives a surviving row its old lid and card its old cid, a new row
gets a number no row ever had, and `fleet learn reattach-review` re-keys or retires a review written before keys.
Every test runs in its own mktemp -d FLEET_STATE. Made-up text only (the repo is public).
Run: python3 -m unittest test/test_learn_stable_ids.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEARN = os.path.join(ROOT, "bin", "fleet-learn")
sys.path.insert(0, LIB)

import fleet_learn as fl  # noqa: E402

ROWS = [
    ("note:widget-a", "The widget export keeps its header row now."),
    ("note:widget-b", "The sheet importer skips blank trailing rows."),
    ("note:widget-c", "The report job retries twice before it pages anyone."),
    ("note:widget-d", "The cache key now includes the locale."),
    ("note:widget-e", "The upload limit moved from 10 MB to 25 MB."),
]
NEW = ("note:widget-f", "The nightly backup now verifies its checksum.")


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learnids-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed"}, f)
        self._env = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE", "FLEET_LEARN_NOW")}
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_ROLE", None)
        os.environ["FLEET_LEARN_NOW"] = "2026-02-03T09:00:00Z"

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cli(self, *args):
        p = subprocess.run([FLEARN] + list(args), capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def add(self, source, quote):
        out = self.cli("add", "--kind", "done", "--origin", "fleet", "--source", source, "--quote", quote, "--teach")
        self.assertIn("OK added", out)
        return out.split()[2]

    def rebuild(self):
        return fl.rebuild(source_events={"events": []})

    def lid_of(self, quote):
        return [r["lid"] for r in fl.items(include_retired=True) if r["quote"] == quote][0]

    def quote_of(self, lid):
        return fl.item(lid)["quote"]

    def ids(self):
        """(lid -> quote, cid -> (quote, format)) for every row and card: the whole numbering."""
        rows = {r["lid"]: r["quote"] for r in fl.items(include_retired=True)}
        cards = {c["cid"]: (c["grounding"]["quote"], c["format"]) for c in fl._cards()}
        return rows, cards

    def fixture(self):
        """Five hand-added rows L1..L5 with cards; the first and the last are dropped; a review on the middle row
        (L3) through its recall card, plus a review in the shape written before source keys (lid and cid only)."""
        lids = [self.add(s, q) for s, q in ROWS]
        self.assertEqual(lids, ["L1", "L2", "L3", "L4", "L5"])
        fl.make_cards()
        mid = ROWS[2][1]
        card = [c for c in fl._cards() if c["lid"] == "L3" and c["format"] == "recall"][0]
        rv = fl.review(card["cid"], "it retries twice first", rating="good")
        self.assertEqual(rv["lid"], "L3")
        legacy = {"cid": card["cid"], "lid": "L3", "at": "2026-02-02T08:00:00Z", "format": "recall",
                  "answer": "two retries", "grade": "pass", "gradedBy": "self", "rating": "good", "origin": "fleet"}
        with open(os.path.join(self.state, "learn", "reviews.jsonl"), "a") as f:
            f.write(json.dumps(legacy, sort_keys=True) + "\n")
        fl.drop("L1", "noise")
        fl.drop("L5", "noise")
        return mid, card["cid"], rv, legacy


class TestRebuildKeepsIds(Tmp):
    def test_review_and_lid_stay_on_their_row_through_a_rebuild(self):
        mid, cid, rv, legacy = self.fixture()
        self.rebuild()
        # the lid stored with the review still names the row the review was about (main: L3 is lane-d's row)
        self.assertEqual(self.lid_of(mid), "L3")
        self.assertEqual(self.quote_of(rv["lid"]), mid)
        self.assertEqual(self.quote_of(legacy["lid"]), mid)
        self.assertEqual(fl.card(cid)["grounding"]["quote"], mid)
        # every review, keyed or keyless, resolves to the reviewed row
        self.assertEqual(sorted(x["lid"] for x in fl.reviews()), ["L3", "L3"])
        self.assertEqual([x["quote"] for x in fl.items()], [q for _, q in ROWS[1:4]])
        self.assertEqual([x["lid"] for x in fl.items()], ["L2", "L3", "L4"])

    def test_a_second_rebuild_changes_nothing(self):
        self.fixture()
        self.rebuild()
        first = self.ids()
        res = self.rebuild()
        self.assertEqual(self.ids(), first)
        self.assertEqual(res["ids"]["moved"], [])
        self.assertEqual(res["ids"]["new"], [])
        self.assertEqual(res["ids"]["cardsMoved"], 0)

    def test_a_new_row_never_reuses_a_number(self):
        self.fixture()
        self.rebuild()
        lid = self.add(*NEW)
        self.assertEqual(lid, "L6")  # L1 and L5 belonged to dropped rows; main gives L4 (taken) or reuses one
        self.assertNotIn(lid, {"L1", "L2", "L3", "L4", "L5"})
        fl.make_cards()
        old_cids = {c["cid"] for c in fl._cards() if c["lid"] != lid}
        new_cids = {c["cid"] for c in fl._cards() if c["lid"] == lid}
        self.assertTrue(new_cids)
        self.assertTrue(min(fl._idnum(c) for c in new_cids) > max(fl._idnum(c) for c in old_cids))

    def test_a_ledger_from_before_the_registry_keeps_its_numbers(self):
        mid, _, _, _ = self.fixture()
        os.remove(os.path.join(self.state, "learn", "ids.jsonl"))  # a state dir made before issue #252
        before = self.ids()
        res = self.rebuild()
        self.assertGreater(res["ids"]["seeded"], 0)
        # the dropped rows are not replayed (their adds are tombstoned); the rest keep L2..L4
        self.assertEqual(self.ids()[0], {k: v for k, v in before[0].items() if k in ("L2", "L3", "L4")})
        self.assertEqual({k for k, (q, f) in self.ids()[1].items()},
                         {k for k, (q, f) in before[1].items() if q in [x for _, x in ROWS[1:4]]})
        self.assertEqual(self.lid_of(mid), "L3")

    def test_reserve_raises_the_high_water_mark(self):
        self.add(*ROWS[0])
        self.cli("ids", "--reserve", "L40", "C90")
        self.assertEqual(self.add(*ROWS[1]), "L41")
        s = json.loads(self.cli("ids", "--json"))
        self.assertEqual(s["lid"]["highWater"], 41)
        self.assertGreaterEqual(s["cid"]["highWater"], 90)


class TestReattachReview(Tmp):
    def keyless(self, lid, cid, at="2026-02-01T08:00:00Z"):
        row = {"cid": cid, "lid": lid, "at": at, "format": "recall", "answer": "x", "grade": "pass",
               "gradedBy": "self", "rating": "good", "origin": "fleet"}
        with open(os.path.join(self.state, "learn", "reviews.jsonl"), "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")

    def test_reattach_by_key_moves_a_stale_review_to_its_row(self):
        for s, q in ROWS[:3]:
            self.add(s, q)
        fl.make_cards()
        self.keyless("L1", "C1")  # it was about lane-c's row, but its stored lid now names lane-a's
        key = fl.skey(fl.item("L3"))
        out = self.cli("reattach-review", "--cid", "C1", "--at", "2026-02-01T08:00:00Z", "--skey", key)
        self.assertIn("-> L3", out)
        got = fl.reviews(include_orphans=True)
        self.assertEqual([(x["lid"], x["lidWas"]) for x in got], [("L3", "L1")])
        self.assertTrue([f for f in os.listdir(os.path.join(self.state, "learn"))
                         if f.startswith("reviews.jsonl.pre-reattach-")])
        self.rebuild()
        self.assertEqual([x["lid"] for x in fl.reviews()], ["L3"])

    def test_a_key_with_no_live_row_is_an_orphan_not_a_wrong_row(self):
        self.add(*ROWS[0])
        self.keyless("L1", "C1")
        self.cli("reattach-review", "--cid", "C1", "--at", "2026-02-01T08:00:00Z", "--skey", "goal:gone:Q1#0123abcd")
        self.assertEqual(fl.reviews(), [])
        self.assertEqual(fl.reviews(include_orphans=True)[0]["lid"], None)

    def test_unrecoverable_names_no_row(self):
        self.add(*ROWS[0])
        self.keyless("L1", "C1")
        self.assertEqual([x["lid"] for x in fl.reviews()], ["L1"])  # before: credits whatever row holds L1
        self.cli("reattach-review", "--cid", "C1", "--at", "2026-02-01T08:00:00Z", "--unrecoverable",
                 "--reason", "no copy of the ledger from that day")
        self.assertEqual(fl.reviews(), [])
        self.assertNotIn("L1", fl.proof())

    def test_refusals(self):
        self.add(*ROWS[0])
        self.keyless("L1", "C1")
        for args in (["--skey", "nokey"], [], ["--unrecoverable"], ["--skey", "a:b#0123abcd", "--unrecoverable",
                                                                     "--reason", "r"]):
            p = subprocess.run([FLEARN, "reattach-review", "--cid", "C1", "--at", "2026-02-01T08:00:00Z"] + args,
                               capture_output=True, text=True, env=dict(os.environ), timeout=60)
            self.assertNotEqual(p.returncode, 0, args)
        p = subprocess.run([FLEARN, "reattach-review", "--cid", "C9", "--at", "2026-02-01T08:00:00Z", "--skey",
                            "a:b#0123abcd"], capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertNotEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
