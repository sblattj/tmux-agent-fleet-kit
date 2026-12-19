#!/usr/bin/env python3
"""Three outbox frictions (#950):

1. A draft keeps its card number across new versions (a stale showing, a moved chat, new text), so the number the
   human remembers still names it. Each new version adds a letter (3, then 3b: Q1331), so the words typed for one card
   never approve another version's text, in either direction.
2. The queue line under the calls and the info pane's NEEDS YOU line count drafts by one rule.
3. A chat read that is only past its age limit still gives the card a base, so send N records an approval; the read the
   send makes right before it posts must be fresh, and anything new there stops it.

Everything runs through bin/fleet with scratch state and the fake chat adapter of outbox_living_base.
usage: test_outbox_numbers_counts_freshness.py [unittest args]
"""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import HERE, HOUR, LivingBase  # noqa: E402

LIB = str(HERE.parent / "lib")


def ago(secs):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - secs))


class StableNumber(LivingBase):
    def setUp(self):
        super().setUp()
        self.lane("DECIDE", role="decide")

    def shown(self, mid):
        out, number = self.card(mid)
        return number, self.row(mid)["sendPreview"]["version"]

    def test_each_new_version_adds_a_letter(self):
        self.ready("d")
        number, _ = self.shown("d")
        self.assertEqual(self.label, str(number))
        self.shown("d")
        self.assertEqual(self.label, str(number), "an unchanged showing keeps its label")
        for letter in "bc":
            self.add("d", "Text %s.\n" % letter)
            self.fleet("verify", "d")
            self.shown("d")
            self.assertEqual(self.label, "%d%s" % (number, letter))

    def test_new_text_keeps_its_number(self):
        self.ready("d")
        first, v1 = self.shown("d")
        self.add("d", "A newer text.\n")
        self.fleet("verify", "d")
        number, v2 = self.shown("d")
        self.assertNotEqual(v1, v2, "new text needs a new version")
        self.assertEqual(number, first, "the re-added draft got another number")

    def test_a_stale_showing_keeps_its_number(self):
        self.ready("d")
        first, v1 = self.shown("d")
        row = self.row("d")
        self.edit("d", sendPreview=dict(row["sendPreview"], at=ago(3 * HOUR)))
        number, v2 = self.shown("d")
        self.assertNotEqual(v1, v2)
        self.assertEqual(number, first)

    def test_a_moved_chat_keeps_its_number(self):
        self.ready("d")
        first, v1 = self.shown("d")
        self.says("m-1", "something new")
        number, v2 = self.shown("d")
        self.assertNotEqual(v1, v2)
        self.assertEqual(number, first)

    def test_a_message_naming_the_old_label_is_refused(self):
        """OUTBOX writing send 1 while the card shown is 1b names text the human wasn't shown (#891, #950)."""
        self.ready("d")
        number, _ = self.shown("d")
        self.add("d", "A newer text.\n")
        self.fleet("verify", "d")
        self.shown("d")
        code = ("import sys, json, os; sys.path.insert(0, %r); import fleet_outbox_numbers as n; "
                "print(json.dumps([n.wrong(t, os.environ['FLEET_STATE']) for t in sys.argv[1:]]))" % LIB)
        p = subprocess.run([sys.executable, "-c", code, "d is ready, type send %d" % number,
                            "d is ready, type send %db" % number], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout)
        old, new = json.loads(p.stdout.strip().splitlines()[-1])
        self.assertIn("the current number of d is %db" % number, old or "")
        self.assertIsNone(new)

    def test_two_drafts_still_get_two_numbers(self):
        self.ready("d")
        self.ready("e", "Another one.\n", thread="t-2", chat="Sam")
        a, _ = self.shown("d")
        b, _ = self.shown("e")
        self.add("d", "A newer text.\n")
        self.fleet("verify", "d")
        a2, _ = self.shown("d")
        b2, _ = self.shown("e")
        self.assertNotEqual(a, b)
        self.assertEqual((a2, b2), (a, b))

    def test_the_old_card_never_approves_the_new_text(self):
        """ROUTE's guard: the number stays, the approval doesn't carry over."""
        self.ready("d")
        number, v1 = self.shown("d")
        self.add("d", "A newer text.\n")
        self.fleet("verify", "d")
        same, v2 = self.shown("d")
        self.assertEqual(same, number)
        old, new = "send %d" % number, "send %db" % number
        self.assertEqual(self.label, "%db" % number)
        self.fleet("approve", "d", "--version", v1, "--words", old, desk="decide", rc=4)
        self.fleet("approve", "--send-card", str(number), "d", v1, "--words", old, desk="decide", rc=4)
        # Q1331: the words typed for the old card never approve the new version, whatever version DECIDE passes
        self.fleet("approve", "d", "--version", v2, "--words", old, desk="decide", rc=1)
        self.fleet("approve", "--send-card", str(number), "d", v2, "--words", old, desk="decide", rc=1)
        self.fleet("approve", "--send-card", "%db" % number, "d", v1, "--words", new, desk="decide", rc=4)
        self.assertFalse((self.odir / "approvals.jsonl").exists(), "the old card approved something")
        # both cards on screen: the typed label picks one, and the old one is refused as replaced
        p = subprocess.run(self.argv(desk="decide")[:-1] + [
            "decisions", "queue", "input", "--send-card", str(number), "d", v1, "--send-card", "%db" % number, "d", v2,
            "--", old], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertEqual(p.returncode, 0, p.stdout)
        route = json.loads(p.stdout)
        self.assertEqual((route["version"], route["words"]), (v1, old))
        self.fleet(*route["run"][2:], desk="decide", rc=4) if route.get("run") else self.fleet(
            "approve", "d", "--version", route["version"], "--words", route["words"], desk="decide", rc=4)
        self.assertFalse((self.odir / "approvals.jsonl").exists())
        self.fleet("approve", "d", "--version", v2, "--words", new, desk="decide")
        self.send("d")
        self.assertEqual([x["text"] for x in self.sent()], ["A newer text."])


class OneCount(LivingBase):
    """The queue's Drafts line and the info pane's NEEDS YOU count read one tally."""

    def setUp(self):
        super().setUp()
        self.lane("DECIDE", role="decide")

    def surfaces(self):
        code = ("import sys, json; sys.path.insert(0, %r); import fleet_decide_send as s, fleet_info_views as v, "
                "fleet_info_glance as g, os; "
                "print(json.dumps({'line': s.drafts_line(os.environ['FLEET_STATE']), "
                "'pane': g.drafts_of({'outbox': v.outbox_rows()})}))" % LIB)
        p = subprocess.run([sys.executable, "-c", code], env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout)
        return json.loads(p.stdout.strip().splitlines()[-1])

    def test_queue_and_pane_agree_with_an_expired_approval(self):
        self.ready("d")                                   # card shown: approvable now
        self.card("d")
        self.ready("e", "Second.\n", thread="t-2", chat="Sam")
        self.approve("e")                                 # approved, then the approval runs out
        rows = [json.loads(x) for x in (self.odir / "approvals.jsonl").read_text().splitlines()]
        for r in rows:
            r["at"] = ago(3 * HOUR)
        (self.odir / "approvals.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.ready("f", "Third.\n", thread="t-3", chat="Lee")  # verified, no card yet
        got = self.surfaces()
        self.assertEqual(got["line"], "Drafts: 1 to send, 1 expired, 1 needs a card.", got)
        self.assertEqual(got["pane"], 1, got)

    def test_an_approved_draft_needs_nobody_in_either(self):
        self.ready("d")
        self.approve("d")
        got = self.surfaces()
        self.assertEqual(got["line"], "", got)
        self.assertEqual(got["pane"], 0, got)


class OldRead(LivingBase):
    """A card whose chat read is past max_age, but which the send reads again."""

    def setUp(self):
        super().setUp()
        self.lane("DECIDE", role="decide")
        cfg = json.loads(self.config.read_text())
        for spec in cfg["replies"].values():
            spec["max_age"] = 60
        self.config.write_text(json.dumps(cfg))

    def old(self, secs=13 * 60):
        (self.root / "read-says").write_text(json.dumps({"as_of": ago(secs)}))

    def fresh(self):
        (self.root / "read-says").unlink()

    def test_an_old_read_still_approves(self):
        self.old()
        self.ready("d")
        out, number = self.card("d")
        self.assertNotIn("NOT READ", out)
        self.assertIn("13 minutes old", out)
        self.fleet("approve", "d", "--version", self.row("d")["sendPreview"]["version"], "--words",
                   "send %d" % number, desk="decide")
        self.fresh()
        self.send("d")
        self.assertEqual(len(self.sent()), 1)

    def test_a_message_after_the_old_read_stops_the_send(self):
        self.old()
        self.ready("d")
        _, number = self.card("d")
        self.fleet("approve", "d", "--version", self.row("d")["sendPreview"]["version"], "--words",
                   "send %d" % number, desk="decide")
        self.fresh()
        self.says("m-1", "wait, one more thing")
        out = self.send("d", rc=1)
        self.assertIn("STOPPED", out)
        self.assertEqual(self.sent(), [])

    def test_the_send_time_read_must_be_fresh(self):
        self.old()
        self.ready("d")
        _, number = self.card("d")
        self.fleet("approve", "d", "--version", self.row("d")["sendPreview"]["version"], "--words",
                   "send %d" % number, desk="decide")
        out = self.send("d", rc=1)                        # still the 13 minutes old read
        self.assertIn("minutes old", out)
        self.assertEqual(self.sent(), [])


if __name__ == "__main__":
    unittest.main()
