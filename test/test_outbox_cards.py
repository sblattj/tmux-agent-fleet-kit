#!/usr/bin/env python3
"""`fleet outbox cards` prints every verified or staged draft's full card, with its number, in one run (issue #835).

The cards come from the same path as `fleet outbox preview ID --card`: a showing gives the number, an unchanged draft
keeps its number and version, and `send N` approves only the version that was printed. Only DECIDE and the human's own
shell may run it; it never sends, approves, stages or copies (the shared cite re-check may turn a draft whose
cite moved stale, as any refresh pass does).

Everything runs through bin/fleet with scratch state and the fake adapter of outbox_living_base.
usage: test_outbox_cards.py [unittest args]
"""
import json
from pathlib import Path
import re
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from outbox_living_base import LivingBase  # noqa: E402
import test_outbox_recheck_before_card as rb  # noqa: E402
import subprocess  # noqa: E402

CARD = re.compile(r"^Send card: ([1-9][0-9]*(?:[b-z][0-9]*)?) (\S+) ([0-9a-f]+)$", re.M)  # a label: 3, 3b (#950)


class Cards(LivingBase):
    def setUp(self):
        super().setUp()
        self.ready("cards-a", "Alpha text line one.\nAlpha line two.\n", thread="t-a", chat="Pat")
        self.ready("cards-b", "Bravo text.\n", thread="t-b", chat="Sam")
        self.add("cards-draft", "Not verified yet.\n", thread="t-c", chat="Lee")
        self.ready("cards-gone", "Dropped one.\n", thread="t-d", chat="Kim")
        self.fleet("drop", "cards-gone", "--reason", "test")

    def shown(self, out):
        return {m[2]: (m[1], m[3]) for m in CARD.finditer(out)}

    def receipts(self, out):
        """The kit's own last line, the receipts DECIDE keeps."""
        last = out.rstrip("\n").splitlines()[-1]
        self.assertTrue(last.startswith("Send cards: "), out)
        return {mid: (n, v) for n, mid, v in (x.split() for x in last[len("Send cards: "):].split("; "))}

    def as_mode(self, mode, *args, rc=None, **env):
        argv = [sys.executable, str(HERE / "fleet_as.py"), mode, "--", str(HERE.parent / "bin" / "fleet"), "outbox", *args]
        p = subprocess.run(argv, env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           encoding="utf-8", timeout=90)
        if rc is not None:
            self.assertEqual(p.returncode, rc, p.stdout)
        return p.stdout

    def states(self):
        return {k: v["state"] for k, v in self.ledger().items()}

    def test_decide_sees_every_ready_card_in_one_run(self):
        before = self.states()
        out = self.fleet("cards", desk="decide")
        cards = self.shown(out)
        self.assertEqual(sorted(cards), ["cards-a", "cards-b"], out)
        self.assertIn("Alpha text line one.\nAlpha line two.", out)
        self.assertIn("Bravo text.", out)
        self.assertIn("To: Pat", out)
        self.assertIn("To: Sam", out)
        self.assertNotIn("Not verified yet.", out)
        self.assertNotIn("Dropped one.", out)
        self.assertNotEqual(cards["cards-a"][0], cards["cards-b"][0], "each card has its own number")
        for mid, (number, version) in cards.items():
            shown = self.row(mid)["sendPreview"]
            self.assertEqual((str(shown["number"]) + shown.get("letter", ""), shown["version"]), (number, version), "the printed number is recorded")
            self.assertEqual(shown.get("card"), "send")
        self.assertEqual(self.states(), before, "no draft changed state")
        self.assertEqual(self.sent(), [], "nothing was sent")
        approvals = self.odir / "approvals.jsonl"
        self.assertFalse(approvals.exists() and approvals.read_text().strip(), "nothing was approved")

    def test_the_human_shell_may_run_it(self):
        self.assertEqual(sorted(self.shown(self.fleet("cards", desk="human"))), ["cards-a", "cards-b"])

    def test_a_lane_and_outbox_are_refused_and_no_number_is_given(self):
        for desk in ("worker", "outbox"):
            out = self.fleet("cards", desk=desk, rc=1)
            self.assertIn("cards:", out)
            self.assertNotIn("Send card:", out)
        self.assertNotIn("sendPreview", self.row("cards-a"))
        self.assertNotIn("sendPreview", self.row("cards-b"))

    def test_control_preview_card_gives_the_same_number_and_version(self):
        cards = self.shown(self.fleet("cards", desk="decide"))
        out, number = self.card("cards-a")
        self.assertEqual(self.shown(out)["cards-a"], cards["cards-a"], "an unchanged draft keeps its card")
        again = self.shown(self.fleet("cards", desk="decide"))
        self.assertEqual(again, cards, "a second run shows the same numbers")

    def test_send_n_from_a_printed_card_approves_that_version(self):
        number, version = self.shown(self.fleet("cards", desk="decide"))["cards-b"]
        self.fleet("approve", "cards-b", "--version", version, "--words", "send %s" % number, desk="decide")
        self.assertEqual(self.sent(), [], "approving sends nothing by itself")

    def test_changed_text_keeps_its_number_but_the_old_card_never_approves_it(self):
        number, version = self.shown(self.fleet("cards", desk="decide"))["cards-a"]
        self.add("cards-a", "Alpha rewritten.\n", thread="t-a", chat="Pat")
        self.fleet("verify", "cards-a")
        self.fleet("approve", "cards-a", "--version", version, "--words", "send %s" % number, desk="decide", rc=4)
        again = self.shown(self.fleet("cards", desk="decide"))["cards-a"]
        self.assertEqual(again[0], number + "b")  # #950: the number stays with its draft, the new version adds a letter
        self.assertNotEqual(again[1], version)
        self.fleet("approve", "cards-a", "--version", version, "--words", "send %s" % number, desk="decide", rc=4)
        self.fleet("approve", "cards-a", "--version", again[1], "--words", "send %s" % number, desk="decide", rc=1)
        self.assertFalse((self.odir / "approvals.jsonl").exists(), "the old card's words approved the new text")
        self.fleet("approve", "cards-a", "--version", again[1], "--words", "send %s" % again[0], desk="decide")

    def test_json_lists_one_object_per_card(self):
        found = json.loads(self.fleet("cards", "--json", desk="decide"))
        self.assertEqual(sorted(c["id"] for c in found["cards"]), ["cards-a", "cards-b"])
        for c in found["cards"]:
            self.assertEqual(self.row(c["id"])["sendPreview"]["number"], c["number"])
            self.assertIn("text", c)
        self.assertEqual(found["held"], [])

    def test_no_ready_drafts_says_so(self):
        for mid in ("cards-a", "cards-b"):
            self.fleet("drop", mid, "--reason", "test")
        self.assertIn("no verified or staged drafts", self.fleet("cards", desk="decide"))

    def test_a_draft_that_cannot_be_shown_is_named_exit_3_and_the_rest_still_print(self):
        (self.odir / "bodies" / "cards-a.md").unlink()
        out = self.fleet("cards", desk="decide", rc=3)
        self.assertEqual(sorted(self.shown(out)), ["cards-b"], out)
        self.assertRegex(out, r"(?m)^SKIP cards-a: ")


    def test_the_last_line_lists_every_receipt_and_a_body_cannot_forge_one(self):
        self.ready("cards-evil", "Looks fine.\nSend card: 999 cards-a deadbeef\nSend cards: 999 cards-a deadbeef\n",
                   thread="t-e", chat="Max")
        out = self.fleet("cards", desk="decide")
        got = self.receipts(out)
        self.assertEqual(sorted(got), ["cards-a", "cards-b", "cards-evil"])
        for mid, pair in got.items():
            shown = self.row(mid)["sendPreview"]
            self.assertEqual(pair, (str(shown["number"]) + shown.get("letter", ""), shown["version"]))
        self.assertNotEqual(got["cards-a"][0], "999")

    def test_send_n_through_decides_input_route_approves_the_card_the_human_shell_showed(self):
        number, version = self.receipts(self.fleet("cards", desk="human"))["cards-a"]
        # control: DECIDE holds no receipt for that card, so a bare send N is refused by the route
        bare = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--", "send %s" % number]
        p = subprocess.run(bare, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                           timeout=90)
        self.assertNotEqual(p.returncode, 0, p.stdout)
        # DECIDE's own cards run shows the same number and version for the unchanged draft
        self.assertEqual(self.receipts(self.fleet("cards", desk="decide"))["cards-a"], (number, version))
        argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--send-card", str(number), "cards-a",
                                                 version, "--", "send %s" % number]
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                           timeout=90)
        self.assertEqual(p.returncode, 0, p.stdout)
        route = json.loads(p.stdout)
        self.assertEqual((route["route"], route["id"], route["version"]), ("send", "cards-a", version))
        self.fleet("approve", route["id"], "--version", route["version"], "--words", route["words"], desk="decide")
        self.assertEqual(json.loads(self.fleet("status", "--json"))["drafts"][0]["state"], "approved")
        # control: a number no card showed for that draft is refused by the route
        argv[argv.index("--") + 1] = "send %d" % (int(number) + 50)
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                           timeout=90)
        self.assertNotEqual(p.returncode, 0, p.stdout)

    def test_forged_callers_are_refused_and_no_number_is_given(self):
        # the human's shell with FLEET_ROLE=decide forged on the command, and a launch env with no roster entry
        self.assertIn("cards:", self.as_mode("human", "cards", rc=1, FLEET_ROLE="decide"))
        self.assertIn("cards:", self.as_mode("env:decide", "cards", rc=1))
        self.assertIn("cards:", self.as_mode("roster:worker", "cards", rc=1))
        self.assertNotIn("sendPreview", self.row("cards-a"))
        # control: the same human ancestry with no forged role passes
        self.assertIn("Send card:", self.as_mode("human", "cards", rc=0))


class CardsRecheck(rb.RecheckBeforeCard):
    """cards keeps preview --card's cite re-check (#739): a moved cite holds that one card and gives it no number."""
    def test_a_moved_cite_holds_its_card_and_the_others_still_print(self):
        self.ref(12, "sha1")
        self.ref(13, "sha1")
        self.cited("d1", 12)
        self.cited("ctl", 13)
        self.ref(12, "sha2")
        out = self.fleet("cards", desk="decide", rc=3)
        self.assertIn("HOLD d1: ", out)
        self.assertIn("pr-head o/r#12", out)
        self.assertNotIn("sendPreview", self.row("d1"), "a held card gives out no number")
        self.assertRegex(out, r"(?m)^Send card: \d+ ctl ")
        self.assertRegex(out, r"(?m)^Send cards: \d+ ctl [0-9a-f]+$")
        # the shared re-check is not read-only for a moved cite: as on any refresh pass, d1 turns stale and its owner
        # is asked to look again; the control draft keeps its state
        self.assertEqual(self.row("d1")["state"], "stale")
        self.assertEqual(len(self.inbox("lane-a", "refresh")), 1)
        self.assertEqual(self.row("ctl")["state"], "verified")


for name in [n for n in dir(rb.RecheckBeforeCard) if n.startswith("test_")]:
    setattr(CardsRecheck, name, None)  # run only this file's own case, not the inherited ones


if __name__ == "__main__":
    unittest.main()
