#!/usr/bin/env python3
"""test_learn_call_lines.py: only real call decisions reach the LEARN ledger, and a drop survives a rebuild.

A call line counts as a decision only when it names a subject and a choice: bare agreement and filler after a
cue ("So let's do this.") is skipped, personal, health or family talk is kept out of the ledger, WATCH events and
every log line, and `fleet learn drop` sticks across `fleet learn rebuild`. Made-up lines only (the repo is public):
no real call text. Run: python3 -m unittest test/test_learn_call_lines.py -v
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
FAKE_WHOSAID = os.path.join(ROOT, "test", "fixtures", "watch", "whosaid", "fake-whosaid")
FLEARN = os.path.join(ROOT, "bin", "fleet-learn")
sys.path.insert(0, LIB)

import fleet_call_lines as CL  # noqa: E402
import fleet_learn as fl  # noqa: E402
import fleet_learn_sources as S  # noqa: E402
from watch_sources.whosaid import WhosaidSource  # noqa: E402

FILLER = ["So let's do this.", "Yeah, let's do that.", "Okay, let's go ahead and do that then.",
          "We should talk about that later.", "Let's circle back on this next week.", "Alright, we'll take a look at it.",
          "Right, so we'll go with that one.", "Yeah, I think we should just do it.", "Let's keep moving.",
          "Sure, we'll figure it out.", "Let's go with that.", "Okay so we're going to do it that way then."]
DECISIONS = ["let's cap upload retries at 3", "we move PROJ-1 to next sprint", "keep the old port",
             "Let's go with option B for the export format.", "We'll pin the parser to v2.3 until the fix lands.",
             "We decided to drop the nightly sync job and run it hourly instead.",
             "Let's move the image cache to the shared bucket.", "we should rename config.yaml to settings.yaml"]
PERSONAL = ["My kids are sick, so let's push the schema review to Thursday.",
            "I have a doctor appointment, let's move the deploy window to Friday.",
            "We'll pause the rollout while I'm at the hospital with my mom."]
MEETING = "2026-02-02-1000"


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learncall-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed"}, f)
        self._env = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE", "FLEET_LEARN_NOW")}
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_ROLE", None)
        os.environ["FLEET_LEARN_NOW"] = "2026-02-03T09:00:00Z"
        S.OVERRIDES.clear()

    def tearDown(self):
        S.OVERRIDES.clear()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def workspace(self, lines):
        ws = os.path.join(self.tmp, "meetings")
        os.makedirs(os.path.join(ws, MEETING), exist_ok=True)
        with open(os.path.join(ws, MEETING, "decisions.json"), "w") as f:
            json.dump({"decisions": [{"id": "d%d" % i, "topicLabel": "topic %d" % i, "t": 30.0 * i,
                                      "status": "agreed", "text": t} for i, t in enumerate(lines)]}, f)
        return ws

    def sources(self, ws):
        with open(os.path.join(self.state, "decisions-lessons.json"), "w") as f:
            json.dump({"on": True}, f)  # LEARN syncs on its own only with lessons on (#977)
        with open(os.path.join(self.state, "sources.json"), "w") as f:
            json.dump({"sources": [{"name": "calls", "kind": "whosaid", "workspace": ws, "bin": FAKE_WHOSAID}]}, f)

    def calls(self, include_retired=False):
        return [r for r in fl.items(include_retired=include_retired)
                if (r.get("source") or {}).get("sourceKind") == "whosaid"]

    def files_text(self):
        out = []
        for dp, _dn, fns in os.walk(self.state):
            for fn in fns:
                with open(os.path.join(dp, fn), errors="replace") as f:
                    out.append(f.read())
        return "\n".join(out)


class TestPredicate(unittest.TestCase):
    def test_filler_is_rejected(self):
        for t in FILLER:
            self.assertEqual(CL.verdict(t), "filler", t)

    def test_real_decisions_are_kept(self):
        for t in DECISIONS:
            self.assertIsNone(CL.verdict(t), t)

    def test_personal_talk_is_kept_out(self):
        for t in PERSONAL:
            self.assertEqual(CL.verdict(t), "personal", t)

    def test_work_words_near_personal_words_stay(self):
        for t in ("We'll add a health check to the upload worker.", "Let's fix the pain points in the import flow."):
            self.assertIsNone(CL.verdict(t), t)


class TestSourceAndLedger(Tmp):
    def test_whosaid_source_emits_only_real_decisions(self):
        src = WhosaidSource({"name": "calls", "workspace": self.workspace(FILLER + DECISIONS + PERSONAL),
                             "bin": FAKE_WHOSAID}, {}, {})
        evs, _cur, _ = src.poll(None)
        self.assertEqual(sorted(e.quote for e in evs), sorted(DECISIONS))
        self.assertEqual(src.health()["skippedWhy"], {"filler": len(FILLER), "personal": len(PERSONAL)})

    def test_sync_keeps_decisions_and_logs_no_filler_or_personal_text(self):
        self.sources(self.workspace(FILLER + DECISIONS + PERSONAL))
        p = subprocess.run([FLEARN, "sync", "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                           env=dict(os.environ), timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(sorted(r["quote"] for r in self.calls()), sorted(DECISIONS))
        text = p.stdout + p.stderr + self.files_text()
        for t in FILLER + PERSONAL:
            self.assertNotIn(t, text)

    def test_old_watch_event_with_filler_stays_out(self):
        """A whosaid event written to watch/events.jsonl before the fix does not come back through add_learn_item."""
        for t in FILLER + PERSONAL:
            ev = {"eid": "whosaid:calls:%d" % abs(hash(t)), "sourceKind": "whosaid", "source": "calls",
                  "quote": t, "type": "decision.agreed", "ref": MEETING + "#x"}
            self.assertIsNone(fl.add_learn_item(ev))
        ev = {"eid": "whosaid:calls:real", "sourceKind": "whosaid", "source": "calls", "quote": DECISIONS[0],
              "type": "decision.agreed", "ref": MEETING + "#y"}
        self.assertIsNotNone(fl.add_learn_item(ev))

    def test_decided_on_call_filler_is_skipped_by_label_only(self):
        rows = [{"id": None, "at": "2026-02-02T10:0%d:00Z" % i, "asker": "SPEAKER_01", "verbatim": t,
                 "kind": "decided-on-call", "confirmed": False, "from": "LISTEN"}
                for i, t in enumerate([FILLER[0], PERSONAL[0], DECISIONS[1]])]
        with open(os.path.join(self.state, "decisions-log.jsonl"), "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))
        res = fl.sync()
        heard = [r["quote"] for r in fl.items() if (r.get("source") or {}).get("kind") == "decided-on-call"]
        self.assertEqual(heard, [DECISIONS[1]])
        skipped = json.dumps(res.get("skipped"))
        self.assertIn("filler", skipped)
        self.assertIn("personal", skipped)
        self.assertNotIn(FILLER[0], skipped)
        self.assertNotIn(PERSONAL[0], skipped)


class TestDropSurvivesRebuild(Tmp):
    def test_dropped_row_stays_dropped_after_rebuild(self):
        self.sources(self.workspace(DECISIONS[:3]))
        fl.rebuild()
        self.assertEqual(len(self.calls()), 3)
        gone = [r for r in self.calls() if r["quote"] == DECISIONS[1]][0]
        fl.drop(gone["lid"], "not a decision")
        fl.rebuild()
        self.assertEqual(sorted(r["quote"] for r in self.calls()), sorted([DECISIONS[0], DECISIONS[2]]))
        back = [r for r in self.calls(include_retired=True) if r["quote"] == DECISIONS[1]]
        self.assertEqual([r["status"] for r in back], ["dropped"])
        self.assertEqual(back[0]["dropReason"], "not a decision")
        with open(os.path.join(self.state, "learn", "drops.jsonl")) as f:
            tomb = f.read()
        self.assertNotIn(DECISIONS[1], tomb)  # the tombstone holds the source key and reason, never the quote
        fl.sync()  # a later sync does not revive it either
        self.assertEqual(len(self.calls()), 2)

    def test_drop_made_before_tombstones_existed_survives_rebuild(self):
        self.sources(self.workspace(DECISIONS[:2]))
        fl.rebuild()
        gone = [r for r in self.calls() if r["quote"] == DECISIONS[0]][0]
        fl.drop(gone["lid"], "old drop")
        tomb = os.path.join(self.state, "learn", "drops.jsonl")
        if os.path.exists(tomb):
            os.remove(tomb)  # as left by a kit before this fix
        fl.rebuild()
        self.assertEqual([r["quote"] for r in self.calls()], [DECISIONS[1]])
        fl.rebuild()  # and the next rebuild too (the harvested tombstone is kept)
        self.assertEqual([r["quote"] for r in self.calls()], [DECISIONS[1]])


if __name__ == "__main__":
    unittest.main()
