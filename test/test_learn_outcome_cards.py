#!/usr/bin/env python3
"""test_learn_outcome_cards.py: one outcome card per finished work item (issue #303).

Before the fix the deck held one card per ledger row (a goal done line, a decision, a PR close, a release line),
so a single piece of work came back as several small cards. Now rows join into work items (a worker lane, a PR or
issue ref, a release, a doc) and each finished item gets one outcome card, "What did <item> deliver?", answered
from words in its own rows. Row cards are still made and kept with their schedules and reviews; learn.json
cardLevel "detail" serves them again, "both" serves everything, and the default "outcome" serves the outcome cards
plus the manual stack. An item holding only decisions is not finished and gets no card yet.
Every test runs in its own mktemp -d FLEET_STATE. Made-up text only (the repo is public).
Run: python3 -m unittest test/test_learn_outcome_cards.py -v
"""
import datetime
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

T0 = datetime.datetime(2026, 2, 3, 9, tzinfo=datetime.timezone.utc)

# 10 rows, 4 work items: A (a lane, its decision, its PR), B (a PR and the release that ships it), C (a doc), and
# D (a lane with only a decision so far: not finished).
ROWS = [
    # item A: lane widget-retry-lane
    ("A", "done", {"type": "goal", "ref": "widget-retry-lane.goal.json:done[0]", "lane": "widget-retry-lane"},
     "Upload retries: acme/widget#9 retries three times with 200-800 ms jitter, then fails loudly.", "Retry uploads with jitter"),
    ("A", "decision", {"type": "decisions-log", "ref": "Q901", "asker": "widget-retry-lane"},
     "Q901 retry cap for the upload client: picked a, three retries then fail loudly.", ""),
    ("A", "done", {"type": "route-done", "ref": "widget-retry-lane@2026-02-02T10:00:00Z"},
     "widget-retry-lane finished: acme/widget#9 merged, the upload client retries with jitter.", ""),
    ("A", "closed", {"type": "watch", "ref": "watch:acme/widget#9", "itemRef": "acme/widget#9"},
     "acme/widget#9 merged: jittered retries for the upload client.", ""),
    # item B: PR acme/gadget#14 and the release that ships it
    ("B", "closed", {"type": "watch", "ref": "watch:acme/gadget#14", "itemRef": "acme/gadget#14"},
     "acme/gadget#14 merged: the export keeps its header row.", ""),
    ("B", "change", {"type": "watch", "ref": "watch:acme/gadget#14/c1", "itemRef": "acme/gadget#14"},
     "Review on acme/gadget#14: the header row test covers empty sheets too.", ""),
    ("B", "change", {"type": "release", "ref": "acme/gadget@v1.2.0"},
     "gadget v1.2.0 ships #14, so exports keep their header row.", "gadget v1.2.0"),
    # item C: one doc
    ("C", "doc", {"type": "doc", "ref": "docs/setup.md@a1b2c3d"},
     "Setup now needs only the one config file, settings.toml.", "Setup guide"),
    ("C", "doc", {"type": "doc", "ref": "docs/setup.md@a1b2c3d#2"},
     "The setup guide drops the old two-step install.", ""),
    # item D: decision only
    ("D", "decision", {"type": "decisions-log", "ref": "Q902", "asker": "gizmo-cache-lane"},
     "Q902 cache size for gizmo: picked b, keep 500 entries.", ""),
]


class Tmp(unittest.TestCase):
    level = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learnoutcome-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        self.cfg({})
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

    def cfg(self, extra):
        c = {"scheduler": "fixed", "firstDueHours": 0}
        c.update(extra)
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump(c, f)

    def cli(self, *args):
        p = subprocess.run([FLEARN] + list(args), capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def add_rows(self, rows=ROWS):
        lids = {}
        for i, (item, kind, source, quote, title) in enumerate(rows):
            r = fl.add_item(kind=kind, origin="fleet", quote=quote, source=dict(source), title=title,
                            now=T0 + datetime.timedelta(minutes=i), keep=True, teach="yes")
            lids.setdefault(item, []).append(r["lid"])
        return lids

    def outcome_cards(self):
        return [c for c in fl._cards() if c.get("format") == "outcome" and not c.get("retired")]

    def card_of(self, lids):
        got = [c for c in self.outcome_cards() if set(lids) & set(c["lids"])]
        self.assertEqual(len(got), 1, got)
        return got[0]

    def rebuild(self):
        return fl.rebuild(source_events={"events": []})


class TestItems(Tmp):
    def test_three_finished_items_give_three_outcome_cards_and_a_decision_only_item_none(self):
        lids = self.add_rows()
        self.assertEqual(len(fl.items()), 10)
        fl.make_cards(now=T0)
        oc = self.outcome_cards()
        self.assertEqual(len(oc), 3, [c["lids"] for c in oc])
        self.assertEqual(sorted(sorted(c["lids"]) for c in oc),
                         sorted(sorted(lids[k]) for k in ("A", "B", "C")))
        self.assertFalse([c for c in oc if set(c["lids"]) & set(lids["D"])], "a decision-only item has a card")
        a = self.card_of(lids["A"])
        self.assertEqual(a["prompt"], 'What did "Retry uploads with jitter" deliver?')
        self.assertTrue(a["answer"].startswith("Upload retries: acme/widget#9 retries three times"), a["answer"])
        self.assertIn("Decided: Q901 retry cap for the upload client: picked a, three retries", a["answer"])
        for g in a["grounding"]["rows"]:  # every part of the answer is a member row's words
            self.assertIn(g["lid"], a["lids"])
        self.assertEqual(a["skey"], "outcome:lane:widget-retry-lane")
        self.assertIn("item:acme/widget#9", a["keys"])
        b = self.card_of(lids["B"])
        self.assertIn("item:acme/gadget@v1.2.0", b["keys"])
        # control: the row cards are still made (kept, just not served by default)
        self.assertTrue([c for c in fl._cards() if c.get("format") != "outcome" and not c.get("retired")])

    def test_a_desk_asker_is_not_a_work_item(self):
        r = fl.add_item(kind="decision", origin="fleet", quote="Q903 the default port: picked a, 8080.",
                        source={"type": "decisions-log", "ref": "Q903", "asker": "ROUTE"}, now=T0)
        self.assertTrue(fl.item_key(r).startswith("row:"), fl.item_key(r))
        r2 = fl.add_item(kind="decision", origin="fleet", quote="Q904 the log level: picked b, info.",
                         source={"type": "decisions-log", "ref": "Q904", "asker": "widget-lane"}, now=T0)
        self.assertEqual(fl.item_key(r2), "lane:widget-lane")  # control

    def test_a_route_done_ref_keys_to_its_lane_not_its_timestamp(self):
        r = {"source": {"type": "route-done", "ref": "widget-lane@2026-02-02T10:00:00Z"}, "quote": "x"}
        self.assertEqual(fl.item_key(r), "lane:widget-lane")
        w = {"source": {"type": "watch", "ref": "watch:x", "itemRef": "acme/widget@main"}, "quote": "x", "kind": "change"}
        self.assertTrue(fl.item_key(w).startswith("row:"), "an @main ref is not one work item")

    def test_an_untitled_lane_item_is_named_by_its_work_never_by_the_lane(self):
        lids = self.add_rows([("E", "done", {"type": "route-done", "ref": "sprocket-cache-lane@2026-02-02T10:00:00Z"},
                               "PROJ-41 done: the sprocket cache keeps 200 entries and logs each eviction.", "")])
        fl.make_cards(now=T0)
        c = self.card_of(lids["E"])
        self.assertTrue(c["skey"].startswith("outcome:lane:sprocket-cache-lane"), c["skey"])  # control: a lane item
        self.assertEqual(c["prompt"], "What did PROJ-41 deliver?")
        lids = self.add_rows([("F", "done", {"type": "route-done", "ref": "gizmo-docs-lane@2026-02-02T11:00:00Z"},
                               "The gizmo readme now lists every flag with its default.", "")])
        fl.make_cards(now=T0)
        self.assertEqual(self.card_of(lids["F"])["prompt"], "What did this piece of work deliver?")

    def test_card_formats_do_not_turn_outcome_cards_off(self):
        self.cfg({"cardFormats": ["recall"]})
        self.add_rows()
        fl.make_cards(now=T0)
        self.assertEqual(len(self.outcome_cards()), 3)
        self.assertEqual({c["format"] for c in fl._cards() if not c.get("retired")}, {"recall", "outcome"})

    def test_outcomes_cli_lists_the_cards_and_all_adds_the_unfinished(self):
        self.add_rows()
        fl.make_cards(now=T0)
        out = json.loads(self.cli("outcomes", "--json"))
        self.assertEqual(out["level"], "outcome")
        self.assertEqual(len(out["items"]), 3)
        allv = json.loads(self.cli("outcomes", "--all", "--json"))
        self.assertEqual(len(allv["items"]), 4)
        self.assertEqual([i["finished"] for i in allv["items"] if not i["cid"]], [False])
        self.assertIn("4 work item(s), 3 with an outcome card; cardLevel outcome", self.cli("outcomes", "--all"))


class TestServing(Tmp):
    def seen_all(self):
        fl.mark_seen([r["lid"] for r in fl.items()], now=T0)

    def test_outcome_level_serves_outcome_cards_detail_serves_the_row_cards_unchanged(self):
        self.add_rows()
        fl.make_cards(now=T0)
        self.seen_all()
        later = T0 + datetime.timedelta(hours=25)
        due_o = fl.due(now=later)
        self.assertEqual({c["format"] for c in due_o}, {"outcome"})
        self.assertEqual(len(due_o), 3)
        row_cards = {c["cid"]: c["sched"] for c in fl._cards() if c["format"] != "outcome" and not c.get("retired")}
        self.cfg({"cardLevel": "detail"})
        due_d = fl.due(now=later)
        self.assertEqual({c["cid"] for c in due_d}, set(row_cards))
        self.assertNotIn("outcome", {c["format"] for c in due_d})
        fl.make_cards(now=later)  # switching level is a serve choice: no card is touched
        self.assertEqual({c["cid"]: c["sched"] for c in fl._cards() if c["format"] != "outcome"
                          and not c.get("retired")}, row_cards)
        self.cfg({"cardLevel": "both"})
        self.assertEqual(len(fl.due(now=later)), len(due_d) + 3)
        self.cfg({"cardLevel": "weekly"})
        with self.assertRaises(fl.Refused):
            fl.due(now=later)

    def test_a_rows_due_in_proof_follows_the_cards_its_level_serves(self):
        lids = self.add_rows()
        fl.make_cards(now=T0)
        self.seen_all()
        a = self.card_of(lids["A"])
        fl.review(a["cid"], "retries with jitter", rating="good", now=T0 + datetime.timedelta(hours=25))
        a_due = self.card_of(lids["A"])["sched"]["due"]
        rows_due = {lid: min(c["sched"]["due"] for c in fl._cards() if c["lid"] == lid and c["format"] != "outcome"
                             and not c.get("retired")) for lid in lids["A"]}
        self.assertTrue(all(d < a_due for d in rows_due.values()), (rows_due, a_due))  # control: the levels differ
        proof = fl.rebuild_proof()
        self.assertEqual({lid: proof[lid]["due"] for lid in lids["A"]}, {lid: a_due for lid in lids["A"]})
        self.cfg({"cardLevel": "detail"})
        proof = fl.rebuild_proof()
        self.assertEqual({lid: proof[lid]["due"] for lid in lids["A"]}, rows_due)

    def test_manual_stack_cards_are_served_at_the_outcome_level(self):
        self.add_rows()
        m = fl.add_item(kind="decision", origin="fleet", quote="The staging host is widget-stage-2 now.",
                        source={"type": "manual", "ref": "note:stage"}, stack="manual", now=T0)
        fl.make_cards(now=T0)
        self.seen_all()
        due = fl.due(now=T0 + datetime.timedelta(hours=25))
        self.assertIn(m["lid"], {c["lid"] for c in due if c["format"] != "outcome"})
        self.assertEqual(len([c for c in due if c["format"] == "outcome"]), 3)

    def test_an_outcome_card_waits_until_the_rows_its_answer_cites_were_taught(self):
        self.cfg({"firstDueHours": 24})
        lids = self.add_rows()
        fl.make_cards(now=T0)
        later = T0 + datetime.timedelta(hours=25)
        self.assertEqual(fl.due(now=later), [])
        b = self.card_of(lids["B"])
        self.assertEqual([g["lid"] for g in b["grounding"]["rows"]], [lids["B"][2]])  # the release line leads
        fl.mark_seen([lids["B"][1]], now=T0)  # a member the answer does not use
        self.assertEqual(fl.due(now=later), [])
        fl.mark_seen([lids["B"][2]], now=T0 + datetime.timedelta(hours=2))
        self.assertEqual(fl.due(now=later), [])  # 24 h after the cited row was seen, not the first member
        self.assertEqual([c["cid"] for c in fl.due(now=later + datetime.timedelta(hours=1))], [b["cid"]])
        # focus: any member row selects its outcome card
        self.assertEqual([c["format"] for c in fl.due(now=later + datetime.timedelta(hours=1),
                                                      lids=[lids["B"][1]])], ["outcome"])

    def test_a_dropped_lead_row_is_never_served_and_make_cards_brings_the_same_card_back(self):
        import fleet_learn_serve as fs
        lids = self.add_rows()
        fl.make_cards(now=T0)
        self.seen_all()
        a = self.card_of(lids["A"])
        fl.review(a["cid"], "retries", rating="good", now=T0 + datetime.timedelta(hours=25))
        lead = a["lid"]
        self.assertEqual(lead, lids["A"][0])
        fl.drop(lead, reason="test")
        os.environ["FLEET_LEARN_NOW"] = "2026-02-10T09:00:00Z"
        self.assertNotIn(a["cid"], {c["cid"] for c in fl.due(include_not_due=True)})
        with self.assertRaises(fs.NotDue):
            fs.reveal(a["cid"])
        fl.make_cards()
        a2 = [c for c in self.outcome_cards() if c["cid"] == a["cid"]]
        self.assertEqual(len(a2), 1, "the card comes back with its cid")
        self.assertNotIn(lead, a2[0]["lids"])
        self.assertNotIn("Upload retries", a2[0]["answer"])
        self.assertEqual(a2[0]["sched"]["reps"], 1)

    def test_an_outcome_card_is_self_rated_like_recall(self):
        lids = self.add_rows()
        fl.make_cards(now=T0)
        cid = self.card_of(lids["C"])["cid"]
        with self.assertRaises(fl.Refused):
            fl.review(cid, "something", now=T0 + datetime.timedelta(hours=25))
        rv = fl.review(cid, "one config file", rating="good", now=T0 + datetime.timedelta(hours=25))
        self.assertEqual((rv["format"], rv["grade"]), ("outcome", "pass"))

    def test_the_page_reveals_and_rates_an_outcome_card(self):
        import fleet_learn_serve as fs
        lids = self.add_rows()
        fl.make_cards(now=T0)
        self.seen_all()
        os.environ["FLEET_LEARN_NOW"] = "2026-02-05T09:00:00Z"
        cid = self.card_of(lids["C"])["cid"]
        c = self.card_of(lids["C"])
        self.assertEqual(fs.reveal(cid)["answer"], c["answer"])
        lead = fl.item(c["grounding"]["rows"][0]["lid"])
        self.assertEqual(fs.reveal(cid)["source"], lead["source"]["ref"])  # the row the answer's words come from
        self.assertIn(fs.reveal(cid)["answer"].rstrip("."), lead["quote"])
        with self.assertRaises(fl.Refused):
            fs.answer(cid, "one config file")
        self.assertEqual(fs.answer(cid, "one config file", rating="good")["review"]["grade"], "pass")


class TestDefaultLevelCli(Tmp):
    """The CLI at the default level (every older shell test pins cardLevel detail)."""

    def test_due_quiz_show_and_status_at_the_default_level(self):
        lids = self.add_rows()
        fl.make_cards(now=T0)
        fl.mark_seen([r["lid"] for r in fl.items()], now=T0)
        os.environ["FLEET_LEARN_NOW"] = "2026-02-05T09:00:00Z"
        out = self.cli("due")
        self.assertEqual([ln.split()[2] for ln in out.splitlines()[:-1]], ["outcome"] * 3, out)
        self.assertTrue(out.rstrip().endswith("3 due"), out)
        c = self.card_of(lids["C"])
        p = subprocess.run([FLEARN, "quiz", "--cid", c["cid"]], input="one config file\ng\n", capture_output=True,
                           text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(c["prompt"], p.stdout)
        self.assertIn("source quote: %s" % c["answer"], p.stdout)
        self.assertEqual([(rv["cid"], rv["format"], rv["grade"]) for rv in fl.reviews()], [(c["cid"], "outcome", "pass")])
        self.assertIn("%s outcome" % c["cid"], self.cli("show", c["grounding"]["rows"][0]["lid"]))
        self.assertIn("%s outcome" % c["cid"], self.cli("show", lids["C"][0]))
        snap = fl.snapshot()
        self.assertEqual((snap["cardLevel"], snap["outcomeCards"], len(snap["due"])), ("outcome", 3, 2))
        self.cfg({"scheduler": "fixed", "firstDueHours": 0, "cardLevel": "detail"})
        self.assertNotIn("outcome", self.cli("due"))


class TestStableThroughRebuild(Tmp):
    def test_review_then_a_new_member_then_two_rebuilds_keep_the_cid_and_the_review(self):
        lids = self.add_rows()
        fl.make_cards(now=T0)
        fl.mark_seen([r["lid"] for r in fl.items()], now=T0)
        a = self.card_of(lids["A"])
        cid = a["cid"]
        fl.review(cid, "retries with jitter", rating="good", now=T0 + datetime.timedelta(hours=25))
        sched = self.card_of(lids["A"])["sched"]
        self.assertEqual(sched["reps"], 1)
        new = fl.add_item(kind="done", origin="fleet", quote="Each retry is logged with its delay in ms (acme/widget#10).",
                          source={"type": "goal", "ref": "widget-retry-lane.goal.json:done[1]",
                                  "lane": "widget-retry-lane"},
                          now=T0 + datetime.timedelta(hours=26), keep=True, teach="yes")
        fl.make_cards(now=T0 + datetime.timedelta(hours=26))
        a2 = self.card_of(lids["A"])
        self.assertEqual(a2["cid"], cid)
        self.assertIn(new["lid"], a2["lids"])
        self.assertEqual(a2["lid"], new["lid"], "the anchor moves to the newest finishing row")
        self.assertEqual(a2["sched"], sched)
        for _ in range(2):
            res = self.rebuild()
            self.assertEqual(res["counts"]["orphanedReviews"], 0, res)
            a3 = self.card_of([new["lid"]])
            self.assertEqual(a3["cid"], cid)
            self.assertEqual(a3["sched"]["reps"], 1)
            self.assertEqual(len(self.outcome_cards()), 3)
        self.assertEqual([rv["cid"] for rv in fl.reviews()], [cid])
        # the pass counts for every member row's proof
        proof = fl.rebuild_proof()
        for lid in a3["lids"]:
            self.assertTrue([p for p in proof[lid]["passes"] if p["kind"] == "outcome"], lid)

    def test_an_item_whose_rows_come_back_in_different_rebuild_steps_keeps_its_cid(self):
        # the lane's card comes first; the PR row joins it later. A rebuild brings the PR row back first (sync reads
        # WATCH's events) and the lane row later (adds.jsonl): halfway through, the item holds only the PR's key,
        # which never had a card of its own
        lane = self.add_rows(ROWS[2:3])["A"][0]
        fl.make_cards(now=T0)
        cid = self.card_of([lane])["cid"]
        os.makedirs(os.path.join(self.state, "watch"))
        with open(os.path.join(self.state, "watch", "events.jsonl"), "w") as f:
            f.write(json.dumps({"eid": "ev-widget-9", "origin": "outside", "kind": "fyi", "score": 5,
                                "type": "pr-merged", "ref": "acme/widget#9", "source": "github",
                                "quote": "acme/widget#9 merged: jittered retries for the upload client."}) + "\n")
        fl.sync(now=T0 + datetime.timedelta(hours=1))
        pr = [r["lid"] for r in fl.items() if r["source"].get("itemRef") == "acme/widget#9"][0]
        fl.curate(pr, teach="explain", now=T0 + datetime.timedelta(hours=1))  # a feed event is history until picked
        fl.make_cards(now=T0 + datetime.timedelta(hours=1))
        c = self.card_of([lane])
        self.assertEqual((c["cid"], len(c["lids"])), (cid, 2), c)
        for _ in range(2):
            self.rebuild()
            self.assertEqual(self.card_of([lane])["cid"], cid)
            self.assertEqual(len(self.card_of([lane])["lids"]), 2)
            self.assertEqual(len(self.outcome_cards()), 1)

    def test_two_items_that_merge_keep_the_reviewed_card(self):
        # B's PR first stands alone; the release that names #14 arrives later and joins it
        lids = self.add_rows(ROWS[4:6])
        fl.make_cards(now=T0)
        fl.mark_seen(lids["B"], now=T0)
        cid = self.card_of(lids["B"])["cid"]
        fl.review(cid, "header row", rating="good", now=T0 + datetime.timedelta(hours=25))
        rel = self.add_rows(ROWS[6:7])["B"][0]
        fl.make_cards(now=T0 + datetime.timedelta(hours=26))
        self.assertEqual(len(self.outcome_cards()), 1)
        self.assertEqual(self.card_of([rel])["cid"], cid)
        self.rebuild()
        self.assertEqual(self.card_of([rel])["cid"], cid)
        self.assertEqual(self.card_of([rel])["sched"]["reps"], 1)

    def test_an_item_whose_rows_are_all_dropped_loses_its_card_and_a_return_brings_the_cid_back(self):
        lids = self.add_rows()
        fl.make_cards(now=T0)
        c = self.card_of(lids["C"])
        fl.review(c["cid"], "one config file", rating="good", now=T0 + datetime.timedelta(hours=25))
        for lid in lids["C"]:
            fl.drop(lid, reason="test")
        fl.make_cards(now=T0)
        self.assertFalse([x for x in self.outcome_cards() if x["cid"] == c["cid"]])
        self.assertEqual(len(self.outcome_cards()), 2)
        back = self.add_rows(ROWS[7:9])["C"]
        fl.make_cards(now=T0 + datetime.timedelta(hours=30))
        c2 = self.card_of(back)
        self.assertEqual(c2["cid"], c["cid"])
        self.assertEqual(c2["sched"]["reps"], 1)


class TestSummaryCommand(Tmp):
    def test_an_ungrounded_model_sentence_is_dropped_and_counted(self):
        script = os.path.join(self.tmp, "summ.py")
        with open(script, "w") as f:
            f.write("import json, sys\n"
                    "p = json.load(sys.stdin)\n"
                    "assert p['rows'][0]['id'] == 'R1' and p['maxTokens'] == 120\n"
                    "print('R1: Setup now needs only the one config file')\n"
                    "print('R2: The installer was rewritten in a weekend')\n")
        self.cfg({"outcomeSummary": {"run": "python3 -I %s" % script, "timeoutSec": 10, "maxTokens": 120}})
        lids = self.add_rows(ROWS[7:9])
        fl.make_cards(now=T0)
        c = self.card_of(lids["C"])
        self.assertEqual(c["summary"], "command")
        self.assertEqual(c["answer"], "Setup now needs only the one config file")
        self.assertEqual(c["dropped"], 1)
        self.assertNotIn("weekend", json.dumps(c))
        with open(os.path.join(self.state, "learn", "outcomes.jsonl")) as f:
            recs = [json.loads(x) for x in f if x.strip()]
        self.assertEqual([(r["dropped"], len(r["cited"])) for r in recs], [(1, 1)])
        fl.make_cards(now=T0)  # a kept summary is not asked for again
        with open(os.path.join(self.state, "learn", "outcomes.jsonl")) as f:
            self.assertEqual(len([x for x in f if x.strip()]), 1)
        self.rebuild()  # outcomes.jsonl is kept
        self.assertEqual(self.card_of(lids["C"])["answer"], "Setup now needs only the one config file")

    def test_summary_lines_ground_against_the_row_they_cite(self):
        g = {"rows": [{"lid": "L1", "quote": "Setup now needs only the one config file, settings.toml."},
                      {"lid": "L2", "quote": "The setup guide drops the old two-step install."}]}
        reworded = "R1: You only need settings.toml now | quote: only the one config file, settings.toml"
        kept, dropped = fl.ground_summary([reworded], g, allow_rewording=True)
        self.assertEqual(([t for t, _r in kept], dropped), (["You only need settings.toml now"], 0))
        kept, dropped = fl.ground_summary([reworded], g, allow_rewording=False)  # control: verbatim only by default
        self.assertEqual((kept, dropped), ([], 1))
        lines = ["R2: Setup now needs only the one config file",  # true words, but of R1, not the row it cites
                 "R9: The setup guide drops the old two-step install",  # no such row
                 "no row id at all",
                 "R2: drops the old two-step install"]
        kept, dropped = fl.ground_summary(lines, g)
        self.assertEqual(([(t, r["lid"]) for t, r in kept], dropped), ([("drops the old two-step install", "L2")], 3))

    def test_a_failing_command_leaves_the_row_summary(self):
        self.cfg({"outcomeSummary": {"run": "exit 3", "timeoutSec": 5}})
        lids = self.add_rows(ROWS[7:9])
        fl.make_cards(now=T0)
        c = self.card_of(lids["C"])
        self.assertEqual(c["summary"], "rows")
        self.assertEqual(c["prompt"], 'What did "Setup guide" deliver?')
        self.assertEqual(c["answer"], "The setup guide drops the old two-step install.")


if __name__ == "__main__":
    unittest.main()
