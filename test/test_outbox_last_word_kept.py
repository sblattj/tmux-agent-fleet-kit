#!/usr/bin/env python3
"""His `not sent N` is kept: when a file can't be written, after an edit, a join or a drop, and by an old number.

Each order is played for a Teams draft and for a Messages draft, with stand-in senders and scratch state. b is another
draft with a's text for a's chat: it may only go out on a card that says a was called not sent.
usage: test_outbox_last_word_kept.py [unittest args]
"""
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import outbox_last_word_base as base  # noqa: E402

living = base.living
SAID = base.SAID


class Orders:
    """Mixed into a class per app."""

    def test_the_old_number_takes_both_words_again(self):
        for between in ("card", "edit", "drop"):
            with self.subTest(between):
                self.fresh()
                self.play("n" if between != "card" else "sn")
                old = self.label
                if between == "card":
                    self.card("a")
                elif between == "edit":
                    self.make("a", text="Other words now.\n")
                else:
                    self.fleet("drop", "a", "--reason", "x")
                self.typed("sent " + old)
                self.typed("not sent " + old)
                self.tick()
                self.assertNotEqual(self.row("a")["state"], "sent")
                self.assertIn("recorded as not sent already", self.typed("not sent " + old)["note"])
                self.make("b", "--separate")
                self.goes_out_only_with_the_sentence("b")

    def views(self, mid):
        """What the lists say about mid: the draft list, the status, OUTBOX's line and the text view."""
        row, = [r for r in json.loads(self.fleet("ll", "--json", desk="human")) if r["id"] == mid]
        entry, = [e for e in json.loads(self.fleet("status", "--json", desk="decide"))["drafts"] if e["id"] == mid]
        return row, entry, self.fleet("tell", mid, desk="outbox"), json.loads(self.fleet("text", mid, "--json", desk="human"))

    def test_the_lists_say_that_an_older_card_is_out_of_date(self):
        for approved in (False, True):
            with self.subTest(approved=approved):
                self.fresh()
                self.play("s")
                self.make("b", "--separate")
                label = self.label
                self.approve("b") if approved else self.card("b")
                row, entry, tell, text = self.views("b")
                self.assertEqual("approved" if approved else "waiting", entry["state"])
                self.assertTrue(row["number"] and text["number"], (row, text))
                self.label = label
                self.steps("n")
                self.assertEqual(self.views("b")[0]["number"], None)
                self.fleet("drop", "a", "--reason", "x")  # else the list names the other open draft first
                row, entry, tell, text = self.views("b")
                self.assertEqual(("hold: its card is out of date; needs a new card", None), (row["rec"], row["number"]))
                self.assertEqual(("waiting", None), (entry["state"], entry.get("until")))
                self.assertIn("is out of date", entry["waitsOn"])
                self.assertIn("It can't be sent now: its card is out of date", tell)
                self.assertEqual((None, "its last card is out of date; DECIDE shows a new one"), (text["number"], text["cardWhy"]))
                self.goes_out_only_with_the_sentence("b")

    def test_the_lists_compare_the_words_not_the_markup_or_an_unread_twin(self):
        """b0 comes first and its text is gone. b1 has the same bytes, and only their markup differs from a's."""
        self.play("s")
        label = self.label
        for mid in ("b0", "b1"):
            self.make(mid, "--separate", text="The **report** is done.\n")
            self.card(mid)
        self.label = label
        self.steps("n")
        self.fleet("drop", "a", "--reason", "x")
        body, = (p for p in self.odir.rglob("b0*") if p.is_file() and p.read_bytes().startswith(b"The **report**"))
        body.unlink()
        row, entry, tell, _text = self.views("b1")
        self.assertIsNone(row["number"])  # its line names the other open draft first
        self.assertIn("is out of date", entry["waitsOn"])
        self.assertIn("It can't be sent now", tell)

    def test_the_lists_say_that_a_joined_text_of_another_draft_is_held(self):
        self.make("a")
        self.approve("a")
        self.make("d", "--separate", text="Second thing.\n")
        self.join("Second thing.\n", into="d", text=base.TEXT)
        self.card("d")
        self.next_press_unclear()
        self.send("a", rc=None)
        self.assertEqual(self.row("a")["state"], "delivery-unclear")
        row, entry, tell, text = self.views("d")
        self.assertIn("its text may already be posted by draft a", row["rec"])
        self.assertEqual((None, None), (row["number"], text["number"]))
        self.assertIn("may already be posted by draft a", entry["waitsOn"])
        self.assertIn("It can't be sent now", tell)
        self.held("d")

    def test_the_old_number_unsaved_holds(self):
        self.play("n")
        old = self.label
        self.make("a", text="Other words now.\n")
        self.typed("sent " + old)
        hold = [r for r in json.loads((self.odir / "holds.json").read_text()) if r.get("answer") == "sent"][-1]["key"]
        path = [str(self.root / "site"), self.env.get("PYTHONPATH", "")]
        (self.root / "site").mkdir(exist_ok=True)
        (self.root / "site" / "sitecustomize.py").write_text(living.SITE)
        out = self.fleet("hold-answer", "a", "not-sent", "--hold", hold, desk="decide", rc=1, FULL="holds.json",
                         PYTHONPATH=os.pathsep.join(filter(None, path)))
        self.assertIn("text stays held", out)
        self.make("b", "--separate")
        self.held()
        self.typed("not sent " + old)
        self.goes_out_only_with_the_sentence("b")

    def test_unsaved_and_copied_holds_the_draft_itself(self):
        self.paste()
        self.not_sent_unsaved()
        before = self.presses_seen()
        self.card("a")
        self.assertIn("may already be posted", self.typed("send " + self.label, rc=1))
        self.send("a", rc=None)
        self.assertEqual(self.presses_seen(), before)
        self.typed("not sent " + self.label)
        self.goes_out_only_with_the_sentence("a")

    def test_unsaved_then_edited_or_dropped_holds_the_old_text(self):
        for then in ("edit", "drop"):
            with self.subTest(then):
                self.fresh()
                self.paste()
                self.not_sent_unsaved()
                old = self.label
                if then == "edit":
                    self.make("a", text="Other words now.\n")
                else:
                    self.fleet("drop", "a", "--reason", "x")
                self.make("b", "--separate")
                self.held()
                self.tick()
                self.held()
                self.typed("not sent " + old)
                self.goes_out_only_with_the_sentence("b")

    def test_unsaved_the_second_time_holds_an_approved_draft(self):
        self.paste()
        self.typed("not sent " + self.label)
        self.card("a")
        label = self.label
        self.make("b", "--separate")
        self.approve("b")
        self.typed("sent " + label, run_rc=3)
        self.typed("confirm sent " + label)
        self.not_sent_unsaved()
        self.held()

    def test_a_lost_record_holds(self):
        for lost in (None, "[]"):
            with self.subTest(lost):
                self.fresh()
                self.play("sn")
                old = self.label
                holds = self.odir / "holds.json"
                holds.unlink() if lost is None else holds.write_text(lost)
                self.make("b", "--separate")
                self.held()
                self.typed("not sent " + old)
                self.goes_out_only_with_the_sentence("b")

    def test_what_the_chat_showed_is_no_word_of_his(self):
        """A lookup found nothing: he typed no word, so nothing is asked and no card says he did."""
        self.play("n")
        path = self.odir / "approvals.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines()]
        for r in rows:
            if r.get("outcome"):
                r["outcomeBy"] = "chat"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        holds = json.loads((self.odir / "holds.json").read_text())
        for r in holds:
            r.update(answer=None, answeredBy=None, answeredAt=None)
        (self.odir / "holds.json").write_text(json.dumps(holds))
        self.make("b", "--separate")
        self.goes_out_only_with_the_sentence("b", said=0)

    def join(self, first, into="a", text="Second thing.\n", merged=None):
        self.fleet("add", "c", *self.where(), "--join", into, "--text-file", "-", text=text)
        self.merge(first + text if merged is None else merged, into)

    def merge(self, text, into="a"):
        token = json.loads(self.fleet("merge", into, "--json", desk="outbox"))["token"]
        merged = self.root / "merged.txt"
        merged.write_text(text)
        self.fleet("merge", into, "--token", token, "--text-file", str(merged), desk="outbox")
        self.fleet("verify", into, rc=None)

    def full(self, *argv, file="holds.json", **kw):
        """Run it while that file can't be written."""
        path = [str(self.root / "site"), self.env.get("PYTHONPATH", "")]
        (self.root / "site").mkdir(exist_ok=True)
        (self.root / "site" / "sitecustomize.py").write_text(living.SITE)
        return self.fleet(*argv, FULL=file, PYTHONPATH=os.pathsep.join(filter(None, path)), **kw)

    def test_joined_into_another_text_says_it(self):
        self.play("sn")
        self.join(base.TEXT)
        self.goes_out_only_with_the_sentence("a")

    def test_a_slip_about_a_joined_text_can_be_taken_back(self):
        self.play("n")
        old = self.label
        self.join(base.TEXT)
        self.card("a")
        self.typed("sent " + old)
        shown = self.fleet("verify", "a", rc=None) + self.fleet("preview", "a", desk="decide", rc=None)
        self.assertIn("already sent", shown)
        self.typed("not sent " + old)
        self.fleet("verify", "a")
        self.assertNotIn("sentOutside", self.row("a"))
        self.goes_out_only_with_the_sentence("a")

    def test_a_join_without_the_old_text_is_not_stopped(self):
        self.play("sn")
        self.make("a", text="Other words now.\n")
        self.join("Other words now.\n")
        self.goes_out_only_with_the_sentence("a", said=0)

    def test_a_formatting_edit_before_a_join_still_says_it(self):
        self.play("sn")
        spaced = "The  report is done.\n"
        self.make("a", text=spaced)
        self.join(spaced)
        self.goes_out_only_with_the_sentence("a")

    def test_the_text_joined_under_another_id_says_it(self):
        self.play("sn")
        self.make("d", "--separate", text="Second thing.\n")
        self.join("Second thing.\n", into="d", text=base.TEXT)
        self.goes_out_only_with_the_sentence("d")

    def test_a_held_text_joined_under_another_id_is_held(self):
        self.play("")
        self.make("d", "--separate", text="Second thing.\n")
        self.join("Second thing.\n", into="d", text=base.TEXT)
        self.held("d")

    def test_a_slip_is_taken_back_when_the_join_keeps_the_same_text(self):
        self.play("n")
        old = self.label
        self.fleet("add", "c", *self.where(), "--join", "a", "--text-file", "-", text="Second thing.\n")
        self.typed("sent " + old)
        self.merge(base.TEXT)
        self.typed("not sent " + old)
        self.fleet("verify", "a")
        self.goes_out_only_with_the_sentence("a")

    def test_a_slip_that_could_not_be_written_changes_no_join(self):
        self.play("n")
        old = self.label
        hold = json.loads((self.odir / "holds.json").read_text())[-1]["key"]
        self.join(base.TEXT)
        self.full("hold-answer", "a", "sent", "--hold", hold, desk="decide", rc=1)
        self.typed("not sent " + old)
        self.goes_out_only_with_the_sentence("a")

    def test_a_sent_that_could_not_be_written_stops_what_was_approved_before(self):
        """Approved on a card with the sentence, then he says it did arrive, and the record can't take that."""
        for how in ("joined", "edited"):
            with self.subTest(how):
                self.fresh()
                self.play("n")
                old = self.label
                hold = json.loads((self.odir / "holds.json").read_text())[-1]["key"]
                if how == "joined":
                    self.join(base.TEXT)
                else:
                    self.make("a", text="Other words now.\n")
                self.make("b", "--separate")
                self.approve("b")
                if how == "joined":
                    self.approve("a")
                before = self.presses_seen()
                out = self.full("hold-answer", "a", "sent", "--hold", hold, desk="decide", rc=1)
                self.assertIn("text stays held", out)
                for mid in ("a", "b") if how == "joined" else ("b",):
                    self.send(mid, rc=None)
                self.assertEqual(self.presses_seen(), before)
                self.held()
                self.typed("not sent " + old)
                self.goes_out_only_with_the_sentence("a" if how == "joined" else "b")

    def test_not_sent_counts_when_only_the_ledger_cannot_be_written(self):
        self.play("n")
        old = self.label
        self.fleet("drop", "a", "--reason", "x")
        self.make("b", "--separate")
        self.approve("b")
        self.typed("sent " + old)
        hold = json.loads((self.odir / "holds.json").read_text())[-1]["key"]
        out = self.full("hold-answer", "a", "not-sent", "--hold", hold, desk="decide", rc=1, file="ledger.json")
        self.assertIn("in the record of holds as not sent", out)
        self.assertIn("type sent %s and then not sent %s again" % (old, old), out)
        before = self.presses_seen()
        self.send("b", rc=None)
        self.assertEqual(self.presses_seen(), before)
        self.goes_out_only_with_the_sentence("b")

    def test_a_card_that_says_not_sent_is_refused_once_after_sent(self):
        """b was approved on "a was not sent"; then he says a was sent, saved in full or only in the ledger."""
        for unsaved in (False, True):
            with self.subTest(unsaved=unsaved):
                self.fresh()
                self.play("n")
                old = self.label
                hold = json.loads((self.odir / "holds.json").read_text())[-1]["key"]
                self.make("b", "--separate")
                self.approve("b")
                if unsaved:
                    out = self.full("hold-answer", "a", "sent", "--hold", hold, desk="decide", rc=1)
                    self.assertIn("a is recorded as sent, but not in the record of holds", out)
                else:
                    self.typed("sent " + old)
                before = self.presses_seen()
                self.assertIn("called sent since", self.send("b", rc=None) or "")
                self.assertEqual(self.presses_seen(), before)
                self.goes_out_only_with_the_sentence("b", said=0)

    def test_following_the_advice_puts_the_word_in_the_ledger_too(self):
        self.play("n")
        old = self.label
        self.fleet("drop", "a", "--reason", "x")
        self.typed("sent " + old)
        hold = json.loads((self.odir / "holds.json").read_text())[-1]["key"]
        self.full("hold-answer", "a", "not-sent", "--hold", hold, desk="decide", rc=1, file="ledger.json")
        self.typed("sent " + old)
        self.typed("not sent " + old)
        (self.odir / "holds.json").unlink()
        self.make("b", "--separate")
        self.held()

    def test_a_sent_the_ledger_cannot_take_says_nothing_was_recorded(self):
        self.play("n")
        hold = json.loads((self.odir / "holds.json").read_text())[-1]["key"]
        out = self.full("hold-answer", "a", "sent", "--hold", hold, desk="decide", rc=1, file="ledger.json")
        self.assertIn("nothing was recorded about a", out)
        self.assertEqual(self.row("a")["state"], "verified")

    def test_a_card_whose_list_is_damaged_is_shown_again(self):
        self.play("n")
        self.make("b", "--separate")
        for bad in (5, [[1]], [{}], None, "x"):
            with self.subTest(bad=bad):
                self.card("b")
                d = json.loads((self.odir / "ledger.json").read_text())
                rows = d["drafts"] if "drafts" in d else d
                (rows["b"] if isinstance(rows, dict) else next(x for x in rows if x["id"] == "b"))[
                    "sendPreview"]["saidNotSent"] = bad
                (self.odir / "ledger.json").write_text(json.dumps(d))
                self.assertEqual(self.card("b")[0].count(SAID), 1)
        self.goes_out_only_with_the_sentence("b")

    def copied_then_edited(self):
        self.make("a")
        self.card("a")
        self.fleet("copy", "a", desk="decide")
        self.make("a", text="Other words now.\n")
        return self.label

    def test_not_sent_after_sent_about_a_copy_that_was_edited(self):
        """The number still names the open draft, but both words are about the copied text."""
        for order in ("n", "sn", "stn", "snt"):
            with self.subTest(order=order):
                self.fresh()
                self.copied_then_edited()
                self.steps(order)
                self.make("b", "--separate")
                self.goes_out_only_with_the_sentence("b")

    def test_a_sent_for_a_draft_edited_since_goes_the_old_way(self):
        """A neighbour of the test above: `sent N` still goes to the draft, which asks for its current card."""
        old = self.copied_then_edited()
        self.steps("n")
        route = self.typed("sent " + old, run_rc=4)
        self.assertEqual(route["run"][2:4], ["mark-sent", "a"])
        self.make("b", "--separate")
        self.goes_out_only_with_the_sentence("b")

    def test_which_words_reach_an_answered_hold_while_a_draft_has_its_number(self):
        spec = importlib.util.spec_from_file_location("decide_send", base.messages.KIT / "lib" / "fleet_decide_send.py")
        lib = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lib)
        for state, answer, recorded, arrived, hold in (
                ("waiting", "sent", False, False, True), ("copy", "sent", False, False, True),
                ("waiting", "sent", False, True, False), ("waiting", "sent", True, False, False),
                ("waiting", "not-sent", False, False, False), ("waiting", "not-sent", False, True, False),
                ("approved", "sent", False, False, False), ("unclear", "sent", False, False, False),
                ("sending", "sent", False, False, False)):
            with self.subTest(state=state, answer=answer, recorded=recorded, arrived=arrived):
                found = {"drafts": [{"id": "a", "number": 1, "state": state}], "holds": [], "answered": [
                    {"hold": "k", "id": "a", "label": "1", "number": 1, "version": "v", "answer": answer, "at": 1,
                     "recorded": recorded}]}
                route = lib.hold_route("typed", found, "1", arrived)
                self.assertEqual(route and route["run"][2:5], ["hold-answer", "a", "not-sent"] if hold else None)

    def test_a_missing_text_of_a_join_stops_no_send(self):
        """It can't be compared, so the card says the sentence, and one send N is enough."""
        self.play("n")
        self.make("d", "--separate", text="Second thing.\n")
        self.join("Second thing.\n", into="d", text="Third thing.\n")
        for part in (self.odir / "parts").iterdir():
            part.unlink()
        self.goes_out_only_with_the_sentence("d")

    def test_a_draft_without_a_text_locks_nothing(self):
        self.fleet("add", "x", *self.where(), "--separate")
        self.fleet("mark-sent", "x")
        self.fleet("mark-unsent", "x", "--reason", "slip")
        self.make("z", "--separate", text="Unrelated.\n")
        self.goes_out_only_with_the_sentence("z", said=0)

    def test_a_damaged_draft_row_keeps_his_word(self):
        self.make("a")
        self.card("a")
        self.typed("sent " + self.label, run_rc=3)
        self.typed("confirm sent " + self.label)
        self.make("b", "--separate")
        self.not_sent_unsaved()
        d = json.loads((self.odir / "ledger.json").read_text())
        d["a"]["attachments"] = "x"
        (self.odir / "ledger.json").write_text(json.dumps(d))
        self.held()

    def test_sent_typed_again_after_a_failed_write_is_his_last_word(self):
        self.play("s")
        journal = self.odir / "approvals.jsonl"
        journal.chmod(0o400)
        self.steps("n")
        journal.chmod(0o600)
        self.tick()
        self.steps("s")
        self.make("b", "--separate")
        self.assertNotIn(SAID, self.card("b")[0])

    def test_a_damaged_word_in_the_ledger_stops_and_says_why(self):
        for damage in ("text", ["x"], [{"sha": None}], [{"places": []}], [{"places": [{"channel": "x"}]}],
                       [{"places": [{"name": 5}]}], [{"keys": [[1]]}]):
            with self.subTest(damage):
                self.fresh()
                self.paste()
                self.make("b", "--separate")
                self.not_sent_unsaved()
                d = json.loads((self.odir / "ledger.json").read_text())
                word = d["a"]["saidNotSent"][0]
                d["a"]["saidNotSent"] = damage if isinstance(damage, str) else [
                    {**word, **x} if isinstance(x, dict) else x for x in damage]
                (self.odir / "ledger.json").write_text(json.dumps(d))
                out = self.fleet("preview", "b", desk="decide", rc=1)
                self.assertIn("cannot read saidNotSent of a", out)

    def test_taking_back_a_question_stops_no_card_that_says_it(self):
        self.play("sn")
        self.card("a")
        label = self.label
        self.make("b", "--separate")
        self.approve("b")
        self.typed("sent " + label, run_rc=3)
        self.typed("not sent " + label)
        before = self.presses_seen()
        self.send("b")
        self.assertEqual(self.presses_seen(), before + 1)

    def test_the_words_typed_before_the_update_are_asked_once(self):
        """v1.0.48 left the draft unclear after sent, not sent, and its next tick put the older sent back."""
        self.play("s")
        ledger, journal = (self.odir / "ledger.json"), (self.odir / "approvals.jsonl")
        spent, holds = journal.read_bytes(), (self.odir / "holds.json").read_bytes()
        self.steps("n")
        journal.write_bytes(spent)
        (self.odir / "holds.json").write_bytes(holds)
        d = json.loads(ledger.read_text())
        attempt = [json.loads(x) for x in spent.decode().splitlines()][-1]["approval"]
        d["a"].update(state="delivery-unclear", approval=attempt)
        for key in ("answerUndone", "saidNotSent"):
            d["a"].pop(key, None)
        ledger.write_text(json.dumps(d))
        for _ in range(3):
            self.tick()
            self.assertEqual(self.row("a")["state"], "delivery-unclear")
        self.assertEqual(len([q for q in self.questions() if q["status"] == "open"]), 1)
        self.make("b", "--separate")
        self.held()
        self.card("a")
        self.typed("not sent " + self.label)
        self.stays_not_sent()
        self.goes_out_only_with_the_sentence("b")

    def test_the_answer_an_older_tick_put_back_is_not_his_last_word(self):
        """v1.0.48 wrote the sent he had taken back into the ledger again, with a new time and without sentProof."""
        self.play("s")
        attempt = self.row("a")["approval"]
        self.steps("n")
        d = json.loads((self.odir / "ledger.json").read_text())
        d["a"].update(state="sent", sentBy="human", sentAt="2099-01-01T00:00:00Z", approval=attempt)
        for key in ("answerUndone", "saidNotSent", "sentProof"):
            d["a"].pop(key, None)
        (self.odir / "ledger.json").write_text(json.dumps(d))
        self.make("b", "--separate")
        self.goes_out_only_with_the_sentence("b")

    def test_a_confirmed_sent_after_it_is_his_last_word(self):
        self.play("n")
        self.card("a")
        self.typed("sent " + self.label, run_rc=3)
        self.typed("confirm sent " + self.label)
        self.make("b", "--separate")
        self.assertNotIn(SAID, self.card("b")[0])


class TeamsOrders(Orders, base.Orders, base.Teams):
    pass


class WhoseWord(unittest.TestCase):
    def test_only_his_word_puts_a_card_out_of_date(self):
        sys.path.insert(0, str(base.messages.KIT / "lib"))
        import fleet_outbox as ob
        row = {"key": "k", "id": "a"}
        for by, his, stops in (("human", False, True), ("decide", False, True), ("info-pane", False, True),
                               (None, True, True), ("sync", False, False), (None, False, False)):
            with self.subTest(by=by, his=his), mock.patch.multiple(
                    ob.hand, load=lambda: [row], journal_rows=lambda: [], status=lambda *_: ob.hand.ENDED,
                    called_sent=lambda _r, his=his: his):
                self.assertEqual(ob.hand.sent_since({"a": {"sentBy": by}}, ["k 1"], []), ["a"] if stops else [])


@unittest.skipUnless(sys.platform == "darwin", "the Messages sender only runs on a Mac")
class MessagesOrders(Orders, base.Orders, base.Messages):
    def test_the_same_person_written_another_way_is_the_same_place(self):
        number = base.messages.PERSON.split(";")[-1]
        self.play("sn")
        self.ready("b", base.TEXT, "SMS;-;" + number, "messages", "--separate")
        self.assertIn(SAID, self.card("b")[0])  # the stand-in has no SMS chat to send to
        self.ready("c", base.TEXT, number, "messages", "--separate")
        self.goes_out_only_with_the_sentence("c")


if __name__ == "__main__":
    unittest.main()
