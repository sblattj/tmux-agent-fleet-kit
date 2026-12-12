#!/usr/bin/env python3
"""Drafts for one thread stay separate unless the asker names the one to join (#628).

Before: `fleet outbox add` folded every open draft with the same --app and exact --thread into one, refused --separate,
and a send that came back not sent folded the others in too; three drafts for one 1:1 chat became one. Now each draft
is kept, and only `--join OLD` merges, and only with OLD. Everything runs through bin/fleet with scratch state and a fake
chat adapter. usage: test_outbox_thread_no_automerge.py [unittest args]
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

REFUSED = json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1,
                      "error": "the compose box is not the staged draft"})


class ThreadNoAutomerge(LivingBase):
    def states(self):
        return {k: (v["state"], v.get("mergedInto")) for k, v in self.ledger().items()}

    def test_same_thread_drafts_stay_separate_by_default(self):
        self.add("d1", "one")
        out2 = self.add("d2", "two")
        out3 = self.add("d3", "three")
        for out in (out2, out3):
            self.assertNotIn("MERGE", out)
            self.assertIn("OK", out)
            self.assertIn("--join d1", out)
        self.assertEqual(self.states(), {m: ("drafted", None) for m in ("d1", "d2", "d3")})
        for mid, text in (("d1", "one"), ("d2", "two"), ("d3", "three")):
            self.assertNotIn("merge", self.row(mid))
            self.assertEqual((self.odir / "bodies" / ("%s.md" % mid)).read_text(), text)

    def test_separate_is_accepted_for_the_same_thread(self):
        self.add("d1", "one")
        self.assertIn("OK d2 drafted", self.add("d2", "two", "--separate"))
        self.assertEqual(self.states(), {"d1": ("drafted", None), "d2": ("drafted", None)})

    def test_join_merges_only_with_the_named_draft(self):
        # control: an explicit --join still merges and keeps both texts
        self.add("d1", "one")
        self.add("d2", "two")
        self.assertIn("MERGE d3 into d1", self.add("d3", "three", "--join", "d1"))
        self.assertEqual(self.states(), {"d1": ("drafted", None), "d2": ("drafted", None), "d3": ("dropped", "d1")})
        self.assertEqual(sorted(p["text"] for p in self.parts("d1")["parts"]), ["one", "three"])
        self.assertNotIn("merge", self.row("d2"))

    def test_a_send_that_comes_back_not_sent_takes_nothing_in(self):
        self.configure(send={"not_delivered_exit": [1]})
        self.ready("d1")
        self.approve("d1")
        (self.root / "hold").touch()
        self.answer_with(REFUSED, 1)
        p = self.start("send", "d1", desk="outbox", signal="sending")
        self.assertIn("OK d2 drafted", self.add("d2", "while sending", "--separate"))
        (self.root / "hold").unlink()
        out, _ = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 1, out)
        self.assertNotIn("MERGE", out)
        self.assertEqual(self.states(), {"d1": ("verified", None), "d2": ("drafted", None)})
        self.assertNotIn("merge", self.row("d1"))

    def test_each_separate_draft_for_one_thread_is_sent_on_its_own(self):
        for mid in ("d1", "d2", "d3"):
            self.ready(mid, "text of %s\n" % mid)
        for mid in ("d1", "d2", "d3"):
            self.approve(mid)
            self.assertIn("OK sent %s" % mid, self.send(mid))
        self.assertEqual(self.sent(), [{"id": m, "text": "text of %s\n" % m} for m in ("d1", "d2", "d3")])

    def test_a_join_after_a_kept_approval_still_needs_a_new_card(self):
        # the approval rule: a send goes out only on a card for exactly that version, so a join voids what was kept
        self.configure(send={"not_delivered_exit": [1]})
        self.ready("d1")
        card, _ = self.approve("d1")
        self.answer_with(REFUSED, 1)
        self.assertIn("send it again", self.send("d1", rc=1))
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("MERGE d2 into d1", self.add("d2", "and more", "--join", "d1"))
        self.answer_with('{"sent":true,"mid":"m-2"}')
        self.assertIn("aren't combined yet", self.send("d1", rc=1))
        self.combine("d1", "The report is done, and more.\n")
        self.fleet("verify", "d1")
        self.assertIn("draft changed", self.send("d1", rc=1))
        self.assertEqual(len(self.sent()), 1)
        # control: a new card for the combined version does send it
        self.approve("d1")
        self.assertIn("OK sent d1", self.send("d1"))
        self.assertEqual(self.sent()[-1]["text"], "The report is done, and more.\n")


if __name__ == "__main__":
    unittest.main()
