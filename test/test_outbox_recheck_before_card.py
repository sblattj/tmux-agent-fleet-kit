#!/usr/bin/env python3
"""The send card re-reads the draft's cites first (issue #739): `fleet outbox preview ID --card` runs one forced refresh
pass for that draft and holds the card (HOLD, exit 3, no number given out) while a cite moved, can't be read, or its
owner was not asked to look again yet. send.recheck_before_card picks block (default), warn or off.

Everything runs through bin/fleet with scratch state: the real engine and the real dispatcher (it voids the draft and
messages its owner through the mesh), a fake ref checker that prints the file named after the ref or fails when it is
missing, and a stub for the fleet command the mesh runs to reopen a lane. Each claim has a control that must differ.
usage: test_outbox_recheck_before_card.py [unittest args]
"""
import fcntl
import json
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_outbox_dispatch import Dispatch as Base  # noqa: E402

# Logs each ref it reads, then prints refs/<number or ref> or exits 3 when there is none.
CHECKER = '#!/bin/sh\necho "$1" >> "$FIXTURE/checked"\ncat "$FIXTURE/refs/$1" 2>/dev/null || exit 3\n'

# The real dispatcher with its dispatch() failing, so the row stays queued and no owner hears of the move.
DISPATCH_DOWN = '''
import importlib.abc, importlib.machinery, sys
class Down(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name != "fleet_outbox_dispatch":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        inner = spec.loader
        class Wrap(importlib.abc.Loader):
            def create_module(self, s):
                return inner.create_module(s)
            def exec_module(self, module):
                inner.exec_module(module)
                def dispatch(rows):
                    raise RuntimeError("down")
                module.dispatch = dispatch
        spec.loader = Wrap()
        return spec
sys.meta_path.insert(0, Down())
'''


class RecheckBeforeCard(Base):
    def setUp(self):
        super().setUp()
        (self.root / "refs").mkdir()
        self.checker = self.script("checker.sh", CHECKER.split("\n", 1)[1])
        self.defaults()
        self.lane("lane-a")
        self.env["FLEET_BIN"] = str(self.stub)  # the mesh's reopen goes to the stub, never a real fleet

    def defaults(self, **extra):
        cfg = {"checkers": {k: [self.checker, "{number}"] for k in ("pr-head", "pr-ci", "pr-threads", "pr-state")}}
        cfg.update(extra)
        self.odir.mkdir(parents=True, exist_ok=True)
        (self.odir / "refresh-defaults.json").write_text(json.dumps(cfg))

    def ref(self, number, value):
        (self.root / "refs" / str(number)).write_text(value)

    def cited(self, mid, *refs, kind="pr-head", text="The report is done.\n", thread=None):
        """A verified draft by lane-a whose one claim cites each PR in refs."""
        self.ready(mid, text, thread=thread or "t-" + mid, chat="chat-" + mid, FLEET_NAME="lane-a")
        claims = [{"id": "c1", "text": "the PR is as it was", "cites": [{"kind": kind, "ref": "o/r#%s" % n} for n in refs]}]
        self.fleet("refresh", "claims", mid, "--file", "-", text=json.dumps(claims), FLEET_NAME="lane-a")

    def take_card(self, mid, rc, **env):
        return self.fleet("preview", mid, "--card", desk="decide", rc=rc, **env)

    def assert_held(self, mid, out, why):
        self.assertIn("HOLD %s: " % mid, out)
        self.assertIn(why, out)
        self.assertNotIn("Send card:", out)
        self.assertNotIn("sendPreview", self.row(mid), "a held card gives out no number")

    # ---- block, the default

    def test_a_cite_that_did_not_move_is_read_again_and_the_card_shown(self):
        self.ref(12, "sha1")
        self.cited("d1", 12)
        before = len(self.lines("checked"))
        out = self.take_card("d1", 0)
        self.assertIn("Send card:", out)
        self.assertNotIn("HOLD", out)
        self.assertEqual(self.lines("checked")[before:], ["12"], "the card read its cite again, no timer")

    def test_a_moved_cite_holds_the_card_and_asks_its_owner(self):
        self.ref(12, "sha1")
        self.ref(13, "sha1")
        self.cited("d1", 12)
        self.cited("ctl", 13)
        self.ref(12, "sha2")
        out = self.take_card("d1", 3)
        self.assert_held("d1", out, "pr-head o/r#12")
        self.assertEqual(self.row("d1")["state"], "stale")  # the dispatcher voided it, as on any pass
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)
        self.assertIn("Send card:", self.take_card("ctl", 0))  # control: its cite didn't move

    def test_a_cite_that_cannot_be_read_holds_the_card(self):
        # the cited thing isn't there yet (a reply nobody posted): its checker exits nonzero
        self.cited("d1", 14, kind="pr-threads")
        out = self.take_card("d1", 3)
        self.assert_held("d1", out, "pr-threads o/r#14 can't be read")
        self.ref(14, "3 threads")  # control: once it can be read, the card shows
        self.assertIn("Send card:", self.take_card("d1", 0))

    def test_a_move_nobody_was_told_about_holds_every_card_until_it_is_delivered(self):
        self.ref(12, "sha1")
        self.cited("d1", 12)
        self.ref(12, "sha2")
        down = self.hook(DISPATCH_DOWN)
        self.assert_held("d1", self.take_card("d1", 3, **down), "pr-head o/r#12")
        self.assertEqual(self.row("d1")["state"], "verified")  # nothing voided it: dispatch is down
        # the baseline moved on, so the second pass sees no move; the queued re-check still holds it
        self.assert_held("d1", self.take_card("d1", 3, **down), "not been asked")
        self.assertEqual(self.inbox("lane-a", "refresh"), [])
        # control: with dispatch back, the queued row goes out and the draft turns stale
        self.take_card("d1", None)
        self.assertEqual(self.row("d1")["state"], "stale")
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)

    def test_a_draft_whose_check_fails_is_held(self):
        self.ref(12, "sha1")
        self.cited("d1", 12)
        path = self.odir / "refresh.json"
        st = json.loads(path.read_text())
        st["drafts"]["d1"]["override"] = {"timeout": -1}  # a damaged override: settings_for refuses it
        path.write_text(json.dumps(st))
        self.assert_held("d1", self.take_card("d1", 3), "could not be checked")

    def test_a_busy_refresh_holds_the_card(self):
        self.ref(12, "sha1")
        self.cited("d1", 12)
        with open(self.odir / ".refresh.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assert_held("d1", self.take_card("d1", 3), "another refresh is running")
        self.assertIn("Send card:", self.take_card("d1", 0))  # control: lock free

    def test_more_cites_than_one_tick_reads_still_get_their_card(self):
        self.defaults(maxRefs=2)
        for n in (21, 22, 23, 24):
            self.ref(n, "sha1")
        self.cited("d1", 21, 22, 23, 24)
        self.assertIn("Send card:", self.take_card("d1", 0))
        self.assertIn("Send card:", self.take_card("d1", 0))

    def test_a_draft_with_no_claims_is_not_held(self):
        self.ready("d1", FLEET_NAME="lane-a")
        self.assertIn("Send card:", self.take_card("d1", 0))

    def test_an_unclear_draft_still_gets_its_card(self):
        self.ref(12, "sha1")
        self.cited("d1", 12)
        self.approve("d1")
        self.answer_with("no idea", 3)
        self.send("d1")
        self.assertEqual(self.row("d1")["state"], "delivery-unclear")
        self.ref(12, "sha2")
        self.assertIn("Send card:", self.take_card("d1", 0))

    # ---- warn and off

    def test_warn_shows_the_card_and_says_why(self):
        self.configure(send={"recheck_before_card": "warn"})
        self.cited("d1", 14, kind="pr-threads")
        out = self.take_card("d1", 0)
        self.assertIn("Send card:", out)
        self.assertIn("WARN d1: pr-threads o/r#14 can't be read", out)
        self.assertNotIn("HOLD", out)

    def test_warn_still_lets_a_real_move_void_the_draft(self):
        # warn only skips the hold: the move goes to the dispatcher as on any pass, so the stale draft has no card
        self.configure(send={"recheck_before_card": "warn"})
        self.ref(12, "sha1")
        self.cited("d1", 12)
        self.ref(12, "sha2")
        out = self.take_card("d1", 1)
        self.assertIn("WARN d1: claim c1 cites pr-head o/r#12", out)
        self.assertIn("stale", out)
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)

    def test_off_reads_nothing(self):
        self.configure(send={"recheck_before_card": "off"})
        self.ref(12, "sha1")
        self.cited("d1", 12)
        self.ref(12, "sha2")
        before = len(self.lines("checked"))
        self.assertIn("Send card:", self.take_card("d1", 0))
        self.assertEqual(self.lines("checked")[before:], [])

    def test_any_other_value_is_refused_when_the_config_loads(self):
        self.ready("d1", FLEET_NAME="lane-a")
        self.configure(send={"recheck_before_card": "yes"})
        out = self.take_card("d1", 1)
        self.assertIn("send.recheck_before_card must be one of block, warn, off", out)


def load_tests(loader, tests, pattern):
    """Only this file's own tests: the dispatch suite it builds on runs on its own."""
    return unittest.TestSuite(RecheckBeforeCard(n) for n in sorted(vars(RecheckBeforeCard)) if n.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
