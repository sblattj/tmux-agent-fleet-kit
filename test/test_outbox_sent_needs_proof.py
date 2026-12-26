#!/usr/bin/env python3
"""Issue #619: `sent N` typed in DECIDE records a draft as delivered only with proof, and a wrong record can be undone.

The failure it replays: a copy-only card (sending is off for the app), the human types `sent 18` meaning `send 18`, the
kit records the draft as delivered although nothing was copied or posted, and nothing undoes it.

After the fix:
- `sent N` alone records nothing. The kit records it on one post of the human's own in the chat (adapter.posted);
  otherwise it asks whether it is in the chat (after a copy: whether they pasted and sent it) and records only on
  `confirm sent N`.
- While that question is open OUTBOX's send of the draft waits; `send N` or `not sent N` withdraws the question.
- `not sent N` runs `fleet outbox mark-unsent ID --reason R` for a send recorded on a person's word: the draft goes back
  to its earlier state, logged, so its card and `send N` work again, and the same id can be added again.
- Only DECIDE and the human's own shell can run mark-unsent. A send OUTBOX recorded from a receipt can't be undone.
- An unclear delivery's `sent N` (the kit's own question after a send attempt) is unchanged."""
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402
from test_outbox_hand_sent_after_approval import POSTED, NOW  # noqa: E402
from test_outbox_close_in_whosaid import CLOSE  # noqa: E402

ASK = "confirm you pasted and sent it yourself"


class SentNeedsProof(LivingBase):
    # ---- helpers ---------------------------------------------------------------------------------------------

    def copy_only(self):
        cfg = json.loads(self.config.read_text())
        cfg["switches"]["teams"] = False
        self.config.write_text(json.dumps(cfg))

    def with_posted(self, *posts):
        (self.root / "posted.py").write_text(POSTED)
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["posted"] = [sys.executable, str(self.root / "posted.py"), "--thread", "{thread}",
                                    "--since", "{since}", "--body-file", "{body_file}", "--json"]
        self.config.write_text(json.dumps(cfg))
        rows = [{"mid": mid, "message_id": mid, "mine": True, "matches": True, "at": NOW(), "text": "x"} for mid in posts]
        answer = {"posts": rows, "match": {"matched": list(posts), "count": len(posts), "near": []}, "exit": 0}
        rc = 0 if len(posts) == 1 else 1 if not posts else 3
        (self.root / "posted-output").write_text(json.dumps({"rc": rc, "print": json.dumps(answer)}))

    def say(self, words, send_card=None):
        """What the human types in DECIDE, then what DECIDE runs. (route, rc of the run, its output)."""
        extra = ["--send-card", *map(str, send_card)] if send_card else []
        argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", *extra, "--", words]
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                           timeout=90)
        if p.returncode:
            return None, p.returncode, p.stdout
        route = json.loads(p.stdout)
        if route["route"] == "send":
            out = self.fleet("approve", route["id"], "--version", route["version"], "--words", route["words"],
                             desk="decide", rc=None)
            return route, self.last_rc, out
        if not route.get("run"):
            return route, 0, route.get("note", "")
        self.assertEqual(route["run"][:2], ["fleet", "outbox"])
        out = self.fleet(*route["run"][2:], desk="decide", rc=None)
        return route, self.last_rc, out

    def fleet(self, *args, desk=None, rc=0, text=None, **env):
        p = subprocess.run(self.argv(*args, desk=desk), env=dict(self.env, **env), input=text, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.last_rc = p.returncode
        if rc is not None:
            self.assertEqual(p.returncode, rc, "%s: %s" % (args, p.stdout))
        return p.stdout

    def shown(self, mid):
        out = self.fleet("preview", mid, "--card", desk="decide")
        last = out.strip().splitlines()[-1].split()
        self.assertEqual(last[:2], ["Send", "card:"], out)
        return int(last[2]), last[3], last[4]

    def log_rows(self, mid):
        path = self.odir / "log.jsonl"
        return [r for r in map(json.loads, path.read_text().splitlines()) if r.get("id") == mid] if path.exists() else []

    def events(self, mid):
        return [r.get("event") or r.get("ev") or r.get("kind") for r in self.log_rows(mid)]

    # ---- the replay ------------------------------------------------------------------------------------------

    def test_copy_card_sent_meant_as_send_records_nothing_and_undo_brings_send_back(self):
        self.copy_only()
        self.ready("d18", "Can you look at the report?\n", thread="19:t18@thread.v2", chat="Pat")
        # d19: another open ask in the same chat, known by its chat name only (no thread id).
        self.fleet("add", "d19", "--chat", "Pat", "--app", "teams", "--separate", "--text-file", "-",
                   text="Another ask in the chat.\n")
        card = self.shown("d18")
        number = card[0]
        # Control: before any slip, `send N` on a copy card names the copy step and approves nothing.
        _, rc, before = self.say("send %s" % number, card)
        self.assertEqual(rc, 1, before)
        self.assertIn("isn't sent from here", before)

        # The slip: `sent N` meant as `send N`. It asks and records nothing.
        route, rc, out = self.say("sent %s" % number)
        self.assertEqual((rc, self.row("d18")["state"]), (3, "verified"), out)
        self.assertIn("sent %s: is this message in the chat now?" % number, out)
        self.assertNotIn(ASK, out)  # nothing was copied, so it doesn't say so
        self.assertEqual(self.events("d18").count("sent"), 0)
        self.assertIn("sent-ask", self.events("d18"))
        self.assertEqual(json.loads(self.fleet("status", "--json"))["drafts"][0]["state"], "copy")

        # `not sent N` withdraws the question; the card and `send N` answer as before.
        _, rc, out = self.say("not sent %s" % number)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("sentAsk", self.row("d18"))
        self.assertEqual(self.say("send %s" % number, card)[2], before)

        # A confirm with no open question records nothing.
        _, rc, out = self.say("confirm sent %s" % number)
        self.assertEqual((rc, self.row("d18")["state"]), (1, "verified"), out)

        # The wrong record the old kit made: asked, then confirmed (the human answered the confirm by mistake too).
        self.assertEqual(self.say("sent %s" % number)[1], 3)
        _, rc, out = self.say("confirm sent %s" % number)
        self.assertEqual(rc, 0, out)
        row = self.row("d18")
        self.assertEqual((row["state"], row["sentBy"], row["sentProof"]), ("sent", "decide", "confirmed"))
        # Recorded sent, the same id can't be added again.
        self.assertIn("already sent", self.add("d18", "Can you look at the report today?\n", thread="19:t18@thread.v2",
                                               rc=1))
        # And a new id for the same text is held by the chat's other open ask, d19: the lane is stuck.
        out = self.add("d18b", "Can you look at the report today?\n", thread="19:t18@thread.v2", rc=3)
        self.assertIn("already holds open draft d19", out)

        # The undo: `not sent N` runs mark-unsent, logged, back to verified.
        route, rc, out = self.say("not sent %s" % number)
        self.assertEqual(route["run"][:4], ["fleet", "outbox", "mark-unsent", "d18"])
        self.assertEqual(rc, 0, out)
        row = self.row("d18")
        self.assertEqual(row["state"], "verified")
        self.assertNotIn("sentBy", row)
        self.assertEqual(row["unsent"][-1]["sentBy"], "decide")
        self.assertIn("unsent", self.events("d18"))
        # `send 18b` works again: the same number with the next letter, for this card says he called it not sent.
        out = self.fleet("preview", "d18", "--card", desk="decide")
        self.assertIn("If it did arrive, this sends the same text a second time.", out)
        again = out.strip().splitlines()[-1].split()[2:5]
        self.assertEqual(again[0], "%db" % number)
        self.assertEqual(self.say("send " + again[0], again)[2].replace(again[0], str(number)), before)
        # Re-adding the draft is no longer blocked, though d19, another open ask, waits in the same chat.
        out = self.add("d18", "Can you look at the report today?\n", thread="19:t18@thread.v2")
        self.assertIn("OK d18", out)
        self.assertNotIn("d18b", self.ledger())
        self.assertEqual(self.dispatched(), [])

    def test_old_record_without_its_prior_state_is_undone(self):
        # A draft recorded sent before this fix has no sentPrior: mark-unsent works it out from what was verified.
        self.copy_only()
        self.ready("old", thread="19:old@thread.v2")
        self.shown("old")
        self.fleet("mark-sent", "old", desk="human")
        self.edit("old", sentBy="decide")
        d = self.ledger()
        d["old"].pop("sentPrior", None)
        d["old"].pop("sentProof", None)
        (self.odir / "ledger.json").write_text(json.dumps(d))
        self.fleet("mark-unsent", "old", "--reason", "it never went out", desk="decide")
        self.assertEqual(self.row("old")["state"], "verified")

    def test_not_sent_undoes_a_record_older_than_two_hours(self):
        # The record rc.16 made from a slip: sentBy decide, no sentPrior, and hours old, so status no longer lists it.
        self.copy_only()
        self.ready("st", thread="19:st@thread.v2")
        number = self.shown("st")[0]
        self.fleet("mark-sent", "st", desk="human")
        d = self.ledger()
        for k in ("sentPrior", "sentProof"):
            d["st"].pop(k, None)
        d["st"].update(sentBy="decide", sentAt="2026-12-01T00:00:00Z")
        (self.odir / "ledger.json").write_text(json.dumps(d))
        self.assertEqual(json.loads(self.fleet("status", "--json"))["drafts"], [])
        route, rc, out = self.say("not sent %s" % number)
        self.assertEqual(route["run"][:4], ["fleet", "outbox", "mark-unsent", "st"], route)
        self.assertEqual((rc, self.row("st")["state"]), (0, "verified"), out)
        # `sent N` for a draft already recorded sent is refused, not recorded twice.
        self.fleet("mark-sent", "st", desk="human")
        self.assertEqual(self.say("sent %s" % number)[1], 1)

    def test_decide_role_text_names_the_confirm_and_the_undo(self):
        root = Path(__file__).resolve().parent.parent
        for name in ("decide.md", "decide.codex.toml"):
            text = (root / "roles" / name).read_text()
            self.assertIn("`sent 3` alone never records a send (#619)", text, name)
            self.assertIn("only the human's `confirm sent 3` records it", text, name)
            self.assertIn("fleet outbox mark-unsent ID --reason R", text, name)
        for name in ("outbox.md", "outbox.codex.toml"):
            self.assertIn("`confirm sent NUMBER` (#619)", (root / "roles" / name).read_text(), name)

    # ---- an approved draft (send way) ------------------------------------------------------------------------

    def test_approved_draft_asks_holds_the_send_and_records_on_confirm(self):
        self.ready("ap", thread="19:ap@thread.v2")
        card, _ = self.approve("ap")
        number = card.get("label", card["number"])
        _, rc, out = self.say("sent %s" % number)
        self.assertEqual((rc, self.row("ap")["state"]), (3, "verified"), out)
        # While the question is open OUTBOX's send waits: nothing goes out twice.
        self.assertIn("was asked", self.send("ap", rc=1))
        self.assertEqual(self.dispatched(), [])
        _, rc, out = self.say("confirm sent %s" % number)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.row("ap")["state"], "sent")
        self.send("ap", rc=1)
        self.assertEqual(self.dispatched(), [])
        # Undo: the earlier send N is void. OUTBOX sends nothing, even the old send N is refused, until the human
        # sees a new card and types its send N; then it goes out once.
        _, rc, out = self.say("not sent %s" % number)
        self.assertEqual(rc, 0, out)
        self.assertIn("approval is void", out)
        self.assertNotEqual(json.loads(self.fleet("status", "--json"))["drafts"][0]["state"], "approved")
        self.send("ap", rc=1)
        self.assertEqual(self.dispatched(), [])
        self.assertNotEqual(self.say("send %s" % number, (number, "ap", card["version"]))[1], 0)
        self.send("ap", rc=1)
        self.assertEqual(self.dispatched(), [])
        fresh, _ = self.approve("ap")
        self.assertEqual(fresh["number"], card["number"])  # #950: the same draft number
        self.assertNotEqual(fresh.get("label", fresh["number"]), number)  # a new version, so new send words
        self.send("ap")
        self.send("ap", rc=1)
        self.assertEqual([s["id"] for s in self.dispatched()], ["ap"])

    def test_an_old_question_still_holds_the_send_of_a_live_approval(self):
        # The question lasts 30 minutes for a confirm, the approval 2 hours. Past 30 minutes OUTBOX still must not send
        # what the human may have posted by hand; `not sent N` still lets it go.
        self.ready("old", thread="19:oq@thread.v2")
        card, _ = self.approve("old")
        self.assertEqual(self.say("sent %s" % card.get("label", card["number"]))[1], 3)
        ask = self.row("old")["sentAsk"]
        self.edit("old", sentAsk=dict(ask, at="2026-12-01T00:00:00Z"))
        self.assertIn("was asked", self.send("old", rc=1))
        self.assertEqual(self.dispatched(), [])
        _, rc, out = self.say("confirm sent %s" % card.get("label", card["number"]))
        self.assertEqual((rc, self.row("old")["state"]), (1, "verified"), out)  # too old to confirm: ask again
        _, rc, out = self.say("not sent %s" % card.get("label", card["number"]))
        self.assertEqual(rc, 0, out)
        self.send("old")
        self.assertEqual([s["id"] for s in self.dispatched()], ["old"])

    def test_undo_with_the_whosaid_format(self):
        # whosaid holds the draft too: a record closes it there, and its list then says sent. The undo puts the draft
        # back here and sync keeps it back. whosaid's own copy stays closed, so from then on the draft is copied by hand.
        self.whosaid({"id": "ws", "state": "verified", "thread_id": "19:ws@thread.v2"})
        (self.root / "close.py").write_text(CLOSE)
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["close"] = [sys.executable, str(self.root / "close.py"), "{id}"]
        self.config.write_text(json.dumps(cfg))
        card, _ = self.approve("ws")
        self.assertEqual(self.say("sent %s" % card.get("label", card["number"]))[1], 3)
        self.assertEqual(self.say("confirm sent %s" % card.get("label", card["number"]))[1], 0)
        self.assertEqual(self.row("ws")["state"], "sent")
        rows = json.loads((self.root / "list.json").read_text())
        rows[0]["state"] = "sent"
        (self.root / "list.json").write_text(json.dumps(rows))
        _, rc, out = self.say("not sent %s" % card.get("label", card["number"]))
        self.assertEqual(rc, 0, out)
        self.assertIn("whosaid", out)  # it says the whosaid copy stays closed
        self.assertIn("a person said it wasn't", self.fleet("sync"))
        # whosaid can't send what it closed: the card is a copy card now, OUTBOX's send is refused, and copy works.
        self.assertIn("It isn't sent from here: whosaid closed this draft", self.card("ws")[0])
        self.send("ws", rc=1)
        self.assertEqual(self.dispatched(), [])
        self.assertIn("type sent", self.fleet("copy", "ws"))
        # pasted by hand: sent N asks, confirm records it; closing a row whosaid already lists sent is no failure
        n = (self.card("ws"), self.label)[1]
        self.assertEqual(self.say("sent %s" % n)[1], 3)
        _, rc, out = self.say("confirm sent %s" % n)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("WARN", out)
        self.assertEqual(self.row("ws")["state"], "sent")
        self.assertNotIn("held", self.fleet("sync"))
        for _ in range(2):
            self.tick()
        self.assertEqual((self.row("ws")["state"], self.questions()), ("sent", []))
        self.assertEqual(self.dispatched(), [])

    def test_undo_where_whosaid_never_closed_it_still_sends(self):
        # control for the copy card: when the close failed, whosaid still holds the draft open, so after the undo the
        # card stays a send card, and OUTBOX sends it once on a new send N.
        self.whosaid({"id": "wo", "state": "staged", "thread_id": "19:wo@thread.v2"})
        (self.root / "close.py").write_text(CLOSE)
        (self.root / "close-answer.json").write_text(json.dumps({"rc": 1, "err": "no such draft"}))
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["close"] = [sys.executable, str(self.root / "close.py"), "{id}"]
        self.config.write_text(json.dumps(cfg))
        card, _ = self.approve("wo")
        self.assertEqual(self.say("sent %s" % card.get("label", card["number"]))[1], 3)
        self.assertEqual(self.say("confirm sent %s" % card.get("label", card["number"]))[1], 0)
        _, rc, out = self.say("not sent %s" % card.get("label", card["number"]))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("WARN", out)
        self.assertFalse(self.row("wo").get("whosaidClosed"))
        self.assertNotIn("It isn't sent from here", self.card("wo")[0])
        self.send("wo", rc=1)  # the earlier send N was voided by the undo
        self.assertEqual(self.dispatched(), [])
        self.approve("wo")
        self.send("wo")
        self.assertEqual([x["id"] for x in self.dispatched()], ["wo"])

    def test_send_number_after_the_question_withdraws_it_and_sends_once(self):
        self.ready("sw", thread="19:sw@thread.v2")
        number, mid, version = self.shown("sw")
        self.assertEqual(self.say("sent %s" % number)[1], 3)  # a waiting card: send N never typed
        self.assertTrue(self.row("sw").get("sentAsk"))
        _, rc, out = self.say("send %s" % number, (number, mid, version))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("sentAsk", self.row("sw"))
        self.send("sw")
        self.assertEqual([s["id"] for s in self.dispatched()], ["sw"])

    def test_one_post_of_the_humans_own_records_without_a_question(self):
        self.ready("cm", "Report is done.\n", thread="19:cm@thread.v2")
        card, _ = self.approve("cm")
        self.with_posted()  # no post yet: the kit asks
        self.assertEqual(self.say("sent %s" % card.get("label", card["number"]))[1], 3)
        self.with_posted("1765400000077")
        _, rc, out = self.say("sent %s" % card.get("label", card["number"]))
        self.assertEqual(rc, 0, out)
        row = self.row("cm")
        self.assertEqual((row["state"], row["sentBy"], row["sentProof"], row["messageId"]),
                         ("sent", "decide", "chat", "1765400000077"))
        self.assertNotIn("sentAsk", row)
        self.send("cm", rc=1)
        self.assertEqual(self.dispatched(), [])

    # ---- who may undo, and what --------------------------------------------------------------------------------

    def test_mark_unsent_is_for_decide_and_the_human_only(self):
        self.copy_only()
        self.ready("w1", thread="19:w1@thread.v2")
        self.shown("w1")
        self.fleet("mark-sent", "w1", desk="human")
        self.assertEqual(self.row("w1")["sentProof"], "human")
        for desk in ("outbox", "route", "worker"):
            out = self.fleet("mark-unsent", "w1", "--reason", "x", desk=desk, rc=1)
            self.assertIn("only DECIDE", out)
        self.assertEqual(self.row("w1")["state"], "sent")
        self.fleet("mark-unsent", "w1", "--reason", "the human said no", desk="human")
        self.assertEqual(self.row("w1")["state"], "verified")
        # Nothing to undo on an open draft with no question.
        self.fleet("mark-unsent", "w1", "--reason", "again", desk="decide", rc=1)

    def test_a_send_outbox_confirmed_is_not_undone(self):
        self.ready("ok", thread="19:ok@thread.v2")
        self.approve("ok")
        self.send("ok")
        self.assertEqual(self.row("ok")["sentBy"], "outbox")
        out = self.fleet("mark-unsent", "ok", "--reason", "x", desk="decide", rc=1)
        self.assertIn("not on a person's word", out)
        self.assertEqual(self.row("ok")["state"], "sent")

    def test_sync_list_saying_sent_does_not_undo_the_undo(self):
        self.copy_only()
        self.ready("ls", thread="19:ls@thread.v2")
        self.shown("ls")
        self.fleet("mark-sent", "ls", desk="human")
        self.fleet("mark-unsent", "ls", "--reason", "not sent", desk="human")
        (self.root / "list.json").write_text(json.dumps([{"id": "ls", "state": "sent", "chat": "Pat"}]))
        out = self.fleet("sync")
        self.assertIn("a person said it wasn't", out)
        self.assertEqual(self.row("ls")["state"], "verified")

    def test_unclear_answer_is_unchanged(self):
        self.unclear("un", thread="19:un@thread.v2")
        out = self.fleet("preview", "un", "--card", desk="decide")
        self.assertIn("delivery unclear", out)
        number = json.loads(self.fleet("status", "--json"))["drafts"][0]["number"]
        route, rc, out = self.say("sent %s" % number)
        self.assertIsNotNone(route, out)
        self.assertEqual(route["run"][2], "answer", route)
        self.assertEqual((rc, self.row("un")["state"]), (0, "sent"), out)

    def dispatched(self):
        return self.sent()


if __name__ == "__main__":
    unittest.main()
