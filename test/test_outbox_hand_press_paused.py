#!/usr/bin/env python3
"""A hand press while the fleet is paused (#1053). None begins, and one that began before the pause can still be taken back,
found in the chat or recorded as sent: left open, its text could go out a second time after the resume. fleet pause names it
as unfinished until it is closed. A damaged pause.json counts as a pause here too."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import FLEET, LivingBase  # noqa: E402
from test_outbox_hand_press import TEXT, Hand  # noqa: E402

PAUSES = {"paused": '{"since": "2026-12-20T10:00:00Z", "by": "ROUTE", "reason": "updating tmux", "phase": "paused"}',
          "damaged": "{"}


class Paused(Hand):
    def pause(self, how="paused"):
        (self.state / "pause.json").write_text(PAUSES[how])

    def resume(self):
        (self.state / "pause.json").unlink()

    def scan(self):
        code = "import json, sys; sys.path.insert(0, %r); import fleet_pause as p; print(json.dumps(p.scan_outbox()))"
        p = subprocess.run([sys.executable, "-c", code % str(Path(FLEET).resolve().parent.parent / "lib")], env=self.env,
                           stdout=subprocess.PIPE, encoding="utf-8", timeout=60, check=True)
        return json.loads(p.stdout)

    def begun(self, how):
        self.setup_config(look=True)
        n = self.approved()
        self.box()
        self.begin()
        self.pause(how)
        return n

    def test_no_press_begins_and_the_approval_stays(self):
        for how in PAUSES:
            with self.subTest(how):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.approved()
                self.box()
                was, journal = self.row("a"), self.journal("a")
                self.pause(how)
                out = self.begin(rc=1)
                self.assertRegex(out, r"hand-begin: the fleet is paused\b")
                self.assertIn("fleet resume (ROUTE or the human runs it)", out)
                self.assertIn("don't press", out)
                self.assertNotIn("send: the fleet", out)
                self.assertFalse((self.root / "readbacks").exists(), "a paused fleet reads no tab")
                self.assertEqual((self.row("a"), self.journal("a"), self.scan()), (was, journal, []))
                self.resume()
                self.begin()
                self.assertEqual(len(self.used("a")), 1)

    def test_one_that_began_is_taken_back(self):
        for how in PAUSES:
            with self.subTest(how):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.begun(how)
                self.cancel()
                self.assertEqual((self.state_of("a"), self.scan()), ("verified", []))
                self.assertEqual(len(self.used("a")), 1, "the approval stays spent")
                self.resume()
                self.fleet("send", "a", desk="outbox", rc=1)
                self.assertNotEqual(self.say("send %s" % self.cards["a"][0], self.cards["a"])[0], 0)
                self.assertEqual(self.sent(), [])
                self.is_free("a")

    def test_one_that_began_is_taken_back_with_an_empty_box(self):
        for how in PAUSES:
            with self.subTest(how):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.begun(how)
                self.box("")
                self.cancel(rc=3)
                self.assertEqual((self.state_of("a"), self.scan()), ("delivery-unclear", []))
                self.draft("b")
                self.is_held(n, "preview", "b")
                self.assertEqual(self.say("sent %s" % n)[0], 0)
                self.assertEqual(self.state_of("a"), "sent")

    def test_one_that_began_is_recorded_as_sent(self):
        for how in PAUSES:
            with self.subTest(how):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.begun(how)
                self.press("a", TEXT)
                self.assertEqual((self.state_of("a"), self.scan()), ("sent", []))
                self.resume()
                self.no_post("a")

    def test_one_that_began_is_found_in_the_chat(self):
        for how in PAUSES:
            with self.subTest(how):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.begun(how)
                self.post("p-1")
                self.tick()
                self.assertEqual((self.state_of("a"), self.scan()), ("sent", []))

    def test_pause_names_it_until_it_is_closed(self):
        for how in PAUSES:
            with self.subTest(how):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.begun(how)
                items = self.scan()
                self.assertEqual([(i["kind"], i["name"], i["block"]) for i in items], [("hand-press", "a", True)])
                for part in ("hand press", "hand-sent a", "hand-cancel a"):
                    self.assertIn(part, items[0]["what"])
                code = "import sys; sys.path.insert(0, %r); import fleet_restart as r; print(r.may_cut(%r, {'a'}))"
                got = subprocess.run([sys.executable, "-c", code % (str(Path(FLEET).resolve().parent.parent / "lib"), items[0])],
                                     env=self.env, stdout=subprocess.PIPE, encoding="utf-8", timeout=60, check=True).stdout
                self.assertEqual(got.strip(), "False", "a restart can't cut a press nobody recorded")
                self.press("a", TEXT)
                self.assertEqual(self.scan(), [])

    def test_fleet_pause_says_not_safe(self):
        self.approved()
        self.box()
        self.begin()
        p = subprocess.run([FLEET, "pause", "--wait", "0", "--no-tell"], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=120)
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertRegex(p.stdout, r"LEFT hand-press: .*\ba\b")
        self.assertIn("NOT SAFE", p.stdout)
        p = subprocess.run([FLEET, "pause", "status"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           encoding="utf-8", timeout=120)
        self.assertRegex(p.stdout, r"LEFT hand-press: .*\ba\b")


del Hand, LivingBase
if __name__ == "__main__":
    unittest.main()
