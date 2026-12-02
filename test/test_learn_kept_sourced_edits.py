#!/usr/bin/env python3
"""test_learn_kept_sourced_edits.py: source-polled rows and curate/bump edits survive `fleet learn rebuild` (#243).

A feed serves a bounded window (the github events API: 300 events) and a full poll starts from empty cursors, so a
rebuild could not re-derive rows LEARN had polled earlier: they vanished. curate and bump edits were never recorded,
so a rebuild reset them. sourced.jsonl and edits.jsonl are now kept files replayed on rebuild; today's config and
filters still decide, a drop still wins, two rebuilds add nothing twice, and `fleet learn keep-adds` backfills both
from a ledger made before the fix. Made-up text only (the repo is public).
Run: python3 -m unittest test/test_learn_kept_sourced_edits.py -v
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

OPENED = "Export drops the header row when the sheet has a frozen first line."
CLOSED = "Closed: the CSV writer now keeps the header row for frozen sheets."


def event(eid, quote, typ="issue.opened", source="gh", at="2026-02-01T08:00:00Z"):
    return {"eid": eid, "source": source, "sourceKind": "github", "at": at, "type": typ, "ref": "acme/widget#7",
            "url": "https://example.invalid/acme/widget/issues/7", "actor": "someone", "title": "widget #7",
            "quote": quote, "tags": [], "fields": {}}


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learnkept-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed"}, f)
        self.config([{"kind": "github", "name": "gh", "repos": ["acme/widget"]}])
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

    def config(self, sources, filters=None):
        cfg = {"sources": sources}
        if filters:
            cfg["filters"] = filters
        with open(os.path.join(self.state, "sources.json"), "w") as f:
            json.dump(cfg, f)

    def cli(self, *args):
        p = subprocess.run([FLEARN] + list(args), capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def poll(self, *events):
        """A sync whose source poll returned these events (the feed still serves them)."""
        return fl.sync(source_events={"events": list(events)})

    def rebuild(self):
        """A rebuild whose full poll returns nothing: the feed has aged the events out."""
        return fl.rebuild(source_events={"events": []})

    def live(self):
        return {r["quote"]: r for r in fl.items()}

    def lines(self, name):
        p = os.path.join(self.state, "learn", name)
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return f.read().splitlines()


class TestSourcedRowsSurviveRebuild(Tmp):
    def test_a_row_the_feed_no_longer_serves_comes_back_once(self):
        self.poll(event("e1", OPENED), event("e2", CLOSED, typ="issue.closed"))
        before = self.live()
        self.assertEqual(sorted(before), sorted([OPENED, CLOSED]))
        self.rebuild()
        after = self.live()
        self.assertEqual(sorted(after), sorted([OPENED, CLOSED]))
        self.assertEqual(after[CLOSED]["kind"], "closed")
        self.assertEqual(after[OPENED]["at"], before[OPENED]["at"])  # keeps when it was first polled
        self.rebuild()
        self.assertEqual(len(fl.items()), 2)  # two rebuilds, no duplicates
        self.assertEqual(len(self.lines("sourced.jsonl")), 2)

    def test_a_feed_that_still_serves_it_does_not_add_it_twice(self):
        self.poll(event("e1", OPENED))
        fl.rebuild(source_events={"events": [event("e1", OPENED)]})
        self.assertEqual([r["quote"] for r in fl.items()], [OPENED])
        self.assertEqual(len(self.lines("sourced.jsonl")), 1)

    def test_a_dropped_source_row_stays_dropped(self):
        self.poll(event("e1", OPENED))
        fl.drop(fl.items()[0]["lid"], "noise")
        self.rebuild()
        self.assertEqual(fl.items(), [])

    def test_a_removed_source_does_not_come_back(self):
        self.poll(event("e1", OPENED))
        self.config([{"kind": "github", "name": "other", "repos": ["acme/other"]}])
        res = self.rebuild()
        self.assertEqual(fl.items(), [])
        self.assertEqual(res["keptSourced"]["dropped"], {"source gone": 1})

    def test_a_new_drop_filter_wins_over_a_kept_event(self):
        self.poll(event("e1", OPENED))
        self.config([{"kind": "github", "name": "gh", "repos": ["acme/widget"]}],
                    filters=[{"drop": {"actor": "someone"}}])
        res = self.rebuild()
        self.assertEqual(fl.items(), [])
        self.assertEqual(res["keptSourced"]["dropped"], {"drop actor=someone": 1})


class TestEditsSurviveRebuild(Tmp):
    def test_curate_and_bump_come_back(self):
        self.poll(event("e1", OPENED))
        lid = fl.items()[0]["lid"]
        fl.curate(lid, what="The CSV export lost its header.", why="Frozen rows were skipped.", part_of="Exports")
        fl.bump(lid, 3, "2026-03-01T00:00:00Z")
        self.rebuild()
        r = self.live()[OPENED]
        self.assertEqual(r["what"], "The CSV export lost its header.")
        self.assertEqual(r["why"], "Frozen rows were skipped.")
        self.assertEqual((r.get("edges") or {}).get("part-of"), ["Exports"])
        self.assertEqual((r.get("priority"), r.get("priorityUntil")), (3, "2026-03-01T00:00:00Z"))
        self.assertIn("Exports", fl.entities())

    def test_the_latest_bump_wins_and_zero_clears(self):
        self.poll(event("e1", OPENED))
        lid = fl.items()[0]["lid"]
        fl.bump(lid, 5, now=fl._parse_ts("2026-02-03T09:00:00Z"))
        fl.bump(lid, 0, now=fl._parse_ts("2026-02-03T09:05:00Z"))
        self.rebuild()
        self.assertNotIn("priority", self.live()[OPENED])
        self.rebuild()
        self.assertNotIn("priority", self.live()[OPENED])

    def test_an_edit_on_a_dropped_row_is_skipped(self):
        self.poll(event("e1", OPENED))
        lid = fl.items()[0]["lid"]
        fl.curate(lid, what="x")
        fl.drop(lid, "noise")
        res = self.rebuild()
        self.assertEqual(fl.items(), [])
        self.assertEqual(res["edits"], {"applied": 0, "skipped": 1})

    def test_curate_on_a_hand_added_row_comes_back(self):
        out = self.cli("add", "--kind", "done", "--origin", "fleet", "--source", "route-done:lane-a", "--quote",
                       "route-done: lane-a parked after the export fix.", "--teach")
        lid = out.split()[2]
        self.cli("curate", lid, "--what", "Lane a finished the export fix.")
        self.rebuild()
        self.assertEqual([r.get("what") for r in fl.items()], ["Lane a finished the export fix."])


class TestBackfill(Tmp):
    def test_keep_adds_backfills_sourced_rows_and_edits(self):
        self.poll(event("e1", OPENED), event("e2", CLOSED, typ="issue.closed"))
        lid = [r for r in fl.items() if r["quote"] == OPENED][0]["lid"]
        fl.curate(lid, what="Header lost.", part_of="Exports")
        fl.bump(lid, 2)
        for f in ("sourced.jsonl", "edits.jsonl"):  # a ledger made before the fix: no kept records
            os.remove(os.path.join(self.state, "learn", f))
        dry = json.loads(self.cli("keep-adds", "--dry-run", "--json"))
        self.assertEqual(dry["sourced"], {"kept": 2, "written": 2})
        self.assertEqual(dry["edits"], {"kept": 2, "written": 2})
        self.assertEqual(self.lines("sourced.jsonl"), [])
        res = json.loads(self.cli("keep-adds", "--json"))
        self.assertEqual((res["sourced"]["written"], res["edits"]["written"]), (2, 2))
        again = json.loads(self.cli("keep-adds", "--json"))
        self.assertEqual((again["sourced"]["written"], again["edits"]["written"]), (0, 0))  # idempotent
        self.rebuild()
        live = self.live()
        self.assertEqual(sorted(live), sorted([OPENED, CLOSED]))
        self.assertEqual(live[CLOSED]["kind"], "closed")
        self.assertEqual((live[OPENED]["what"], live[OPENED]["priority"]), ("Header lost.", 2))
        self.assertEqual(live[OPENED]["edges"].get("part-of"), ["Exports"])


    def test_backfill_matches_recorded_edits_and_same_second_bumps(self):
        self.poll(event("e1", OPENED))
        lid = fl.items()[0]["lid"]
        fl.curate(lid, what="Header lost.")  # the fixed clock: every edit below shares one second
        fl.bump(lid, 2)
        fl.bump(lid, 0)
        recorded = self.lines("edits.jsonl")
        self.assertEqual(len(recorded), 3)
        res = json.loads(self.cli("keep-adds", "--json"))
        self.assertEqual(res["edits"], {"kept": 3, "written": 0})  # the backfill writes what curate/bump wrote
        os.remove(os.path.join(self.state, "learn", "edits.jsonl"))
        res = json.loads(self.cli("keep-adds", "--json"))
        self.assertEqual(res["edits"], {"kept": 3, "written": 3})
        self.assertEqual(sorted(self.lines("edits.jsonl")), sorted(recorded))
        self.rebuild()
        r = self.live()[OPENED]
        self.assertEqual(r["what"], "Header lost.")
        self.assertNotIn("priority", r)  # the bump to 0 came last and wins

    def test_a_confirm_on_a_hand_added_row_is_left_to_adds(self):
        out = self.cli("add", "--kind", "done", "--origin", "fleet", "--source", "route-auth-fix:helper", "--quote",
                       "route-auth-fix: the helper refreshes the token early.", "--teach", "--status", "heard")
        lid = out.split()[2]
        self.cli("confirm", lid, "--source", "decisions-log:Q9", "--quote", "the helper refreshes the token early")
        self.assertEqual(self.lines("edits.jsonl"), [])
        os.remove(os.path.join(self.state, "learn", "adds.jsonl"))
        dry = json.loads(self.cli("keep-adds", "--dry-run", "--json"))
        self.assertEqual((dry["written"], dry["edits"]), (0, {"kept": 0, "written": 0}))
        self.assertEqual(dry["lids"], [lid])


if __name__ == "__main__":
    unittest.main()
