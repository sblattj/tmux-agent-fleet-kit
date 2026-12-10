#!/usr/bin/env python3
"""The engine (lib/fleet_outbox_refresh.py) against the real dispatcher (lib/fleet_outbox_dispatch.py), issue #557.

test_outbox_refresh.py swaps in a fake dispatch and test_outbox_dispatch.py feeds hand-written rows; this drives one into
the other through bin/fleet. Skipped until both halves are in lib/. usage: test_outbox_refresh_joint.py [unittest args]
"""
import json
from pathlib import Path
import sys
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
BOTH = (HERE.parent / "lib" / "fleet_outbox_dispatch.py").exists() and (HERE / "test_outbox_dispatch.py").exists()
if BOTH:
    from test_outbox_dispatch import Dispatch as Base  # noqa: E402
else:
    Base = unittest.TestCase

CHECKER = '#!/bin/sh\ncat "$FIXTURE/refs/$1" 2>/dev/null || exit 3\n'


@unittest.skipUnless(BOTH, "needs the dispatch half of #557 in lib/")
class Joint(Base):
    def setUp(self):
        super().setUp()
        (self.root / "refs").mkdir()
        checker = self.root / "checker.sh"
        checker.write_text(CHECKER)
        checker.chmod(0o755)
        cfg = {"checkers": {k: [str(checker), "{number}"] for k in ("pr-head", "pr-ci", "pr-threads", "pr-state")}}
        cfg["checkers"]["ticket"] = None  # a ticket ref nobody can read: an event is the only news
        self.odir.mkdir(parents=True, exist_ok=True)
        (self.odir / "refresh-defaults.json").write_text(json.dumps(cfg))
        self.env["FIXTURE"] = str(self.root)
        self.lane("lane-a")

    def refresh(self, *args, at=None, text=None):
        env = {"FLEET_BIN": str(self.stub), "FLEET_NAME": "lane-a"}
        if at is not None:
            env["FLEET_NOW"] = str(at)
        return self.fleet("refresh", *args, text=text, **env)

    def claims(self, mid, cites):
        self.refresh("claims", mid, "--file", "-", text=json.dumps([{"id": "c1", "text": "x", "cites": cites}]))

    def test_a_moved_ref_makes_an_approved_draft_stale_and_tells_its_owner(self):
        self.ready("d1", FLEET_NAME="lane-a")
        self.approve("d1")
        self.ready("ctl", "Another report is done.\n", thread="t-2", FLEET_NAME="lane-a")
        self.approve("ctl")
        (self.root / "refs" / "12").write_text("sha1")
        (self.root / "refs" / "13").write_text("sha1")
        self.claims("d1", [{"kind": "pr-head", "ref": "o/r#12"}])
        self.claims("ctl", [{"kind": "pr-head", "ref": "o/r#13"}])
        (self.root / "refs" / "12").write_text("sha2")
        self.refresh("check", "--force")
        self.assertEqual(self.row("d1")["state"], "stale")
        self.assertEqual(self.row("ctl")["state"], "verified")  # control: its ref didn't move
        self.assertEqual(len(self.inbox("lane-a")), 1)

    def test_a_second_event_on_an_unreadable_ref_after_the_answer_is_news_again(self):
        t = int(time.time())
        self.ready("d1", FLEET_NAME="lane-a")
        self.approve("d1")
        self.claims("d1", [{"kind": "ticket", "ref": "ABC-1"}])
        self.refresh("event", "ticket", "ABC-1", at=t + 60)
        self.assertEqual(self.row("d1")["state"], "stale")
        self.fleet("recheck", "d1", FLEET_NAME="lane-a")
        self.fleet("verify", "d1")
        self.approve("d1")
        self.assertEqual(self.row("d1")["state"], "verified")
        self.refresh("event", "ticket", "ABC-1", at=t + 120)
        self.assertEqual(self.row("d1")["state"], "stale")  # not "already answered": the ticket moved again


def load_tests(loader, tests, pattern):
    """Only Joint's own tests: the dispatch suite it builds on runs on its own."""
    names = sorted(n for n in vars(Joint) if n.startswith("test_"))
    return unittest.TestSuite(Joint(n) for n in names)


if __name__ == "__main__":
    unittest.main()
