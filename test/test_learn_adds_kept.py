#!/usr/bin/env python3
"""test_learn_adds_kept.py: rows made with `fleet learn add` survive `fleet learn rebuild` (issue #235).

No source re-derives a row LEARN added by hand (route-done, route-auth-fix, a DECIDE learn-this), so before the fix
a rebuild wiped them. adds.jsonl is now a kept file replayed on rebuild; a drop still wins and two rebuilds in a row
add nothing twice. `fleet learn keep-adds` backfills adds.jsonl from a ledger made before the fix.
Made-up text only (the repo is public). Run: python3 -m unittest test/test_learn_adds_kept.py -v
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

DONE = "route-done: lane-a parked. Fixed the widget export so the CSV keeps its header row."
FIX = "route-auth-fix: the token helper now refreshes before the cached token expires."


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learnadds-")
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
        p = subprocess.run([FLEARN] + list(args), capture_output=True, text=True, env=dict(os.environ),
                           timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def add(self, source, quote, *extra):
        out = self.cli("add", "--kind", "done", "--origin", "fleet", "--source", source, "--quote", quote, "--teach",
                       *extra)
        self.assertIn("OK added", out)
        return out.split()[2]

    def rebuild(self):
        return fl.rebuild(source_events={"events": []})

    def quotes(self, include_retired=False):
        return sorted(r["quote"] for r in fl.items(include_retired=include_retired))


class TestAddsSurviveRebuild(Tmp):
    def test_rebuild_keeps_an_added_route_done_row(self):
        self.add("route-done:lane-a", DONE)
        self.add("route-auth-fix:helper", FIX, "--status", "heard")
        self.assertEqual(self.quotes(), sorted([DONE, FIX]))
        self.rebuild()
        self.assertEqual(self.quotes(), sorted([DONE, FIX]))
        heard = [r for r in fl.items() if r["quote"] == FIX][0]
        self.assertEqual(heard["status"], "heard")
        self.assertEqual(heard["source"], {"type": "route-auth-fix", "ref": "helper"})

    def test_two_rebuilds_give_no_duplicates(self):
        self.add("route-done:lane-a", DONE)
        self.rebuild()
        self.rebuild()
        self.assertEqual([r["quote"] for r in fl.items(include_retired=True)], [DONE])
        with open(os.path.join(self.state, "learn", "adds.jsonl")) as f:
            self.assertEqual(len(f.read().splitlines()), 1)  # a replay does not record the row again

    def test_a_dropped_added_row_stays_dropped(self):
        keep = self.add("route-done:lane-a", DONE)
        gone = self.add("route-auth-fix:helper", FIX)
        self.cli("drop", gone, "--reason", "not a lesson")
        self.rebuild()
        self.assertEqual(self.quotes(), [DONE])
        self.rebuild()
        self.assertEqual(self.quotes(), [DONE])
        self.assertNotIn(FIX, [r["quote"] for r in fl.items(include_retired=True) if r["status"] != "dropped"])
        self.assertTrue(keep)

    def test_a_confirmed_heard_row_comes_back_confirmed(self):
        lid = self.add("route-auth-fix:helper", FIX, "--status", "heard")
        fl.confirm(lid, {"type": "route-done", "ref": "lane-b"}, "the helper refresh held overnight")
        self.rebuild()
        r = [r for r in fl.items() if r["quote"] == FIX][0]
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(r["confirmedBy"]["quote"], "the helper refresh held overnight")

    def test_a_row_moved_from_manual_to_auto_is_kept(self):
        lid = self.add("route-done:lane-a", DONE, "--manual")
        self.cli("stack", lid, "--auto")
        self.rebuild()
        self.assertEqual([(r["quote"], fl.stack_of(r)) for r in fl.items()], [(DONE, "auto")])

    def test_a_row_added_again_after_its_drop_is_kept(self):
        first = self.add("route-done:lane-a", DONE)
        self.cli("drop", first, "--reason", "dup")
        os.environ["FLEET_LEARN_NOW"] = "2026-02-04T09:00:00Z"
        self.add("route-done:lane-a", DONE)
        self.rebuild()
        self.assertEqual([r["quote"] for r in fl.items()], [DONE])

    def test_a_source_the_sync_just_derived_is_not_added_twice(self):
        fl.add_item("done", "fleet", "lane-a shipped the widget export", {"type": "goal", "ref": "lane-a:done[0]"},
                    keep=True)
        os.replace(os.path.join(self.state, "learn", "ledger.jsonl"), os.path.join(self.tmp, "old-ledger"))
        res = fl._replay_adds(fl._now(None), {("goal", "lane-a:done[0]")})
        self.assertEqual((res["added"], res["skipped"]), ([], 1))

    def test_sync_rows_are_not_recorded(self):
        fl.add_item("done", "fleet", "a synced line", {"type": "goal", "ref": "lane-a:done[0]"}, by="sync")
        self.assertFalse(os.path.exists(os.path.join(self.state, "learn", "adds.jsonl")))


class TestKeepAddsBackfill(Tmp):
    def test_backfill_keeps_rows_added_before_the_fix(self):
        self.add("route-done:lane-a", DONE)
        gone = self.add("route-auth-fix:helper", FIX)
        self.cli("drop", gone, "--reason", "noise")
        os.remove(os.path.join(self.state, "learn", "adds.jsonl"))  # as left by a kit before this fix
        dry = json.loads(self.cli("keep-adds", "--dry-run", "--json"))
        self.assertEqual((dry["kept"], dry["written"]), (1, 0))
        self.assertFalse(os.path.exists(os.path.join(self.state, "learn", "adds.jsonl")))
        res = json.loads(self.cli("keep-adds", "--json"))
        self.assertEqual((res["kept"], res["written"]), (1, 1))
        again = json.loads(self.cli("keep-adds", "--json"))
        self.assertEqual((again["kept"], again["written"]), (1, 0))  # idempotent
        self.rebuild()
        self.assertEqual(self.quotes(), [DONE])


if __name__ == "__main__":
    unittest.main()
