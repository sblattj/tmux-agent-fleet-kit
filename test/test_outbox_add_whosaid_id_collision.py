#!/usr/bin/env python3
"""`fleet outbox add ID` refuses an ID that whosaid already lists, under the whosaid adapter format.

Before: add took the ID, and the next sync marked the local draft whosaidCollision, so preview --card failed with
"this ID belongs to a local draft and also exists in whosaid". Now the add is refused up front, naming the clash and the
fix (pick a new ID), and nothing is written. An ID whosaid does not list, an existing local draft (an update), and an
adapter that can't be read keep their old behavior. Scratch state and a fake adapter only.
usage: test_outbox_add_whosaid_id_collision.py [unittest args]
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402


class AddWhosaidIdCollision(LivingBase):
    def listed(self, *ids):
        """whosaid lists these drafts; the ledger has not synced them yet."""
        self.whosaid({"id": "seed", "thread_id": "t-seed", "to": "Seed Chat"})
        rows = json.loads((self.root / "list.json").read_text())
        rows += [dict(rows[0], id=i, text="Text of %s." % i, thread_id="t-%s" % i, to="Chat %s" % i) for i in ids]
        (self.root / "list.json").write_text(json.dumps(rows))

    def test_add_with_an_id_whosaid_lists_is_refused_and_writes_nothing(self):
        self.listed("clash")
        out = self.add("clash", "local text", rc=1)
        self.assertIn("clash", out)
        self.assertIn("whosaid", out)
        self.assertIn("new id", out)
        self.assertNotIn("clash", self.ledger())
        self.assertFalse((self.odir / "bodies" / "clash.md").exists())

    def test_add_with_a_free_id_still_works_and_cards(self):
        self.listed("clash")
        self.assertIn("OK fresh drafted", self.add("fresh", "local text"))

    def test_updating_an_existing_local_draft_is_not_refused(self):
        self.add("mine", "one")
        self.listed("other")
        self.assertIn("OK mine", self.add("mine", "two"))

    def test_an_unreadable_adapter_does_not_block_add(self):
        self.listed("clash")
        (self.root / "list.json").write_text("not json")
        self.assertIn("OK clash drafted", self.add("clash", "local text"))


if __name__ == "__main__":
    unittest.main()
