#!/usr/bin/env python3
"""An answer about an unclear send, and the kit's own proof, names one try. A draft with another open try stays held, and a
look at the chat uses the text and the chat of the try it is about."""
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
LIB = str(Path(__file__).resolve().parent.parent / "lib")
sys.path.insert(0, LIB)
import fleet_outbox_living as living  # noqa: E402
from outbox_living_base import LivingBase  # noqa: E402
import test_outbox_hand_press as hand  # noqa: E402

ABSENT = r'''
import json, os, sys
from pathlib import Path
root = Path(os.environ["FIXTURE"])
args = sys.argv[1:]
at = lambda k: args[args.index(k) + 1]
with (root / "posted-calls").open("a") as f:
    f.write(json.dumps({"thread": at("--thread"), "text": Path(at("--body-file")).read_text()}) + "\n")
print(json.dumps({"posts": [], "match": {"matched": [], "count": 0, "near": [], "unidentified": 0}, "exit": 1,
                  "result": "not_found"}))
sys.exit(1)
'''


class OneTry(LivingBase):
    # ---- helpers

    def journal(self):
        return [json.loads(x) for x in (self.odir / "approvals.jsonl").read_text().splitlines()]

    def ends(self):
        return {r["approval"]: r.get("outcome") for r in self.journal()}

    def plant(self, row):
        with (self.odir / "approvals.jsonl").open("a") as f:
            f.write(json.dumps(row) + "\n")

    def two(self, mid="a", text="Text a.\n", **kw):
        """An unclear draft with a second try that nobody has settled. The draft names the first one, which is returned."""
        this = self.unclear(mid, thread="t-" + mid, text=text, **kw)
        self.first = [r for r in self.journal() if r["approval"] == this and r["used"]][-1]
        self.plant(dict(self.first, approval="ap-other", version="v-other", number=self.first["number"] + 50))
        return this

    def hold_other(self):
        """The hold the second try has, under its own card number."""
        held = json.loads((self.odir / "holds.json").read_text())
        (self.odir / "holds.json").write_text(json.dumps(held + [dict(
            held[0], key="k-other", attempt="ap-other", card=dict(held[0]["card"], number=self.first["number"] + 50))]))

    def not_sendable(self, mid):
        """Neither a new card and send nor an approval written into the lists by hand gets it out."""
        n = len(self.sent())
        self.answer_with('{"sent":true,"mid":"another"}')
        out = self.fleet("preview", mid, "--card", desk="decide", rc=None)
        self.assertNotIn("type send ", out)
        self.plant(dict(self.first, id=mid, approval="ap-by-hand-" + mid, used=False))
        self.send(mid, rc=None)
        self.assertEqual(len(self.sent()), n, "%s went out" % mid)

    def same_text_waits(self, mid="b", text="Text a.\n", thread="t-a"):
        self.add(mid, text, "--separate", thread=thread)
        self.fleet("verify", mid)
        self.not_sendable(mid)

    def goes_out(self, mid):
        self.answer_with('{"sent":true,"mid":"at-last"}')
        n = len(self.sent())
        self.approve(mid)
        self.send(mid)
        self.assertEqual(len(self.sent()), n + 1)

    def other_is_open(self, this, mid="a", ended="not-sent"):
        self.assertEqual((self.ends()[this], self.ends()["ap-other"]), (ended, None))
        self.assertEqual((self.row(mid)["state"], self.row(mid)["approval"]), ("delivery-unclear", "ap-other"))

    def answer(self, attempt, words="not-sent", mid="a", rc=0):
        return self.fleet("answer", mid, words, "--attempt", attempt, desk="decide", rc=rc)

    def inside(self, code):
        """Run code in the kit with this case's own lists, for a step no command takes at the moment it is needed."""
        r = subprocess.run([sys.executable, "-c", "import json, sys; sys.path.insert(0, sys.argv[1]); "
                            "import fleet_outbox as ob; import fleet_decide_send as ds\n" + code, LIB],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def listed(self):
        return {e["id"]: e for e in json.loads(self.inside("print(json.dumps(ds.status()[0]))"))}

    def ask_of(self, mid):
        return [q["question"] for q in self.questions() if q["status"] == "open" and q["question"].startswith("[outbox %s " % mid)]

    # ---- the answer

    def test_not_sent_names_one_try_and_the_draft_stays_held_until_each_is_settled(self):
        this = self.two()
        self.assertIn(living.OTHER_TRY, self.answer(this))
        self.other_is_open(this)
        self.not_sendable("a")
        self.same_text_waits()
        self.assertNotIn(living.OTHER_TRY, self.answer("ap-other"))
        self.assertEqual(self.row("a")["state"], "verified")
        self.goes_out("a")

    def test_an_answer_can_name_a_try_the_draft_doesnt_name_now(self):
        this = self.two()
        self.answer("ap-other")
        self.assertEqual((self.ends()[this], self.ends()["ap-other"]), (None, "not-sent"))
        self.assertEqual((self.row("a")["state"], self.row("a")["approval"]), ("delivery-unclear", this))
        self.not_sendable("a")
        self.answer("ap-other", rc=1)  # settled already
        self.answer("ap-nobody", rc=1)
        self.assertIsNone(self.ends()[this])
        self.answer(this)
        self.goes_out("a")

    def test_sent_closes_the_draft(self):
        this = self.two()
        self.assertEqual(self.answer(this, "sent").strip(), "OK a is sent")
        self.assertEqual(self.row("a")["state"], "sent")
        self.not_sendable("a")

    def test_sent_names_one_try_and_the_text_of_the_other_stays_held(self):
        this = self.two()
        self.hold_other()
        self.answer(this, "sent")
        self.same_text_waits()
        code = ("d = ob.load_ledger(); rows, journal = ob.hand.everything(d); print(json.dumps([ob.hand.labels(r, d['a']) "
                "for r in rows if r['id'] == 'a' and ob.hand.status(r, d['a'], journal) == ob.hand.HELD]))")
        self.assertEqual(json.loads(self.inside(code)), [["%d" % (self.first["number"] + 50)]])  # only its own card's number
        self.typed("not sent %d" % (self.first["number"] + 50))
        self.assertEqual((self.row("a")["state"], self.row("a")["approval"]), ("sent", this))
        rows = {r["key"]: r for r in json.loads((self.odir / "holds.json").read_text())}
        self.assertEqual(rows["k-other"].get("answer"), "not-sent")

    def test_a_number_typed_after_sent_takes_back_its_own_try(self):
        this = self.two()
        self.hold_other()
        self.answer(this, "sent")
        self.typed("not sent %d" % self.first["number"])
        self.other_is_open(this)
        self.same_text_waits()

    def test_a_number_takes_back_only_its_own_sent(self):
        this = self.two()
        self.hold_other()
        self.answer(this, "sent")
        number = self.first["number"] + 50
        self.typed("sent %d" % number)
        self.typed("not sent %d" % number)
        self.assertEqual((self.row("a")["state"], self.row("a")["approval"]), ("sent", this))
        self.assertIsNone(self.ends()[this])
        rows = {r["key"]: r for r in json.loads((self.odir / "holds.json").read_text())}
        self.assertEqual(rows["k-other"].get("answer"), "not-sent")

    def test_taking_back_sent_undoes_the_try_that_was_answered(self):
        this = self.two()
        self.hold_other()
        self.answer("ap-other", "sent")
        self.fleet("mark-unsent", "a", "--reason", "not there", desk="human")
        self.assertEqual((self.ends()[this], self.ends()["ap-other"]), (None, "not-sent"))
        self.assertEqual((self.row("a")["state"], self.row("a")["approval"]), ("delivery-unclear", this))

    def test_a_draft_keeps_naming_its_try_while_that_one_is_open(self):
        this = self.two()
        self.plant(dict(self.first, approval="ap-third", version="v-third", number=self.first["number"] + 60))
        self.tick()
        asked = self.ask_of("a")
        self.answer("ap-other")
        self.assertEqual(self.row("a")["approval"], this)
        self.tick()
        self.assertEqual((self.ask_of("a"), len(asked)), (asked, 1))
        self.assertEqual(self.inbox("DECIDE", "settled"), [])

    def test_a_number_typed_in_decide_answers_the_try_of_its_own_card(self):
        for typed, settled in (("first", "this"), ("other", "ap-other")):
            with self.subTest(typed):
                mid = "n-" + typed
                this = self.unclear(mid, thread="t-" + mid, text="Text %s.\n" % mid)
                row = [r for r in self.journal() if r["approval"] == this and r["used"]][-1]
                other = dict(row, approval="ap-" + mid, version="v-" + mid, number=row["number"] + 50)
                self.plant(other)
                holds = json.loads((self.odir / "holds.json").read_text())
                own = next(h for h in holds if h["id"] == mid)
                (self.odir / "holds.json").write_text(json.dumps(holds + [dict(
                    own, key="k-" + mid, attempt=other["approval"], card=dict(own["card"], number=other["number"]))]))
                self.fleet("preview", mid, "--card", desk="decide")  # the unclear card asks about the first one
                self.assertEqual((self.listed()[mid]["number"], self.listed()[mid]["attempt"]), (row["number"], this))
                self.typed("not sent %d" % (row if typed == "first" else other)["number"])
                want = {this: None, other["approval"]: None, this if settled == "this" else other["approval"]: "not-sent"}
                self.assertEqual({k: v for k, v in self.ends().items() if k in want}, want)
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")

    def test_sent_names_one_try_when_texts_wait_in_the_draft(self):
        this = self.two()
        part = {"id": "a", "sha": self.row("a")["sha"], "chat": "Pat", "attachments": []}
        self.edit("a", merge={"token": "t", "at": "2026-01-01T00:00:00Z", "parts": [part]})
        self.assertIn(living.OTHER_TRY, self.answer(this, "sent"))
        self.other_is_open(this, ended=living.EARLIER_TEXT)
        self.tick()
        [text] = self.ask_of("a")  # one try left, and the draft holds other texts too
        self.assertIn("about its earlier text only", text)

    def test_a_hold_about_another_open_try_keeps_its_own_text(self):
        this = self.two()
        held = json.loads((self.odir / "holds.json").read_text())
        more = dict(held[0], key="k-other", attempt="ap-other", hashes=held[0]["hashes"] + ["f" * 64])
        (self.odir / "holds.json").write_text(json.dumps(held + [more]))
        self.answer(this)
        rows = {r["key"]: r for r in json.loads((self.odir / "holds.json").read_text())}
        self.assertEqual((rows[held[0]["key"]].get("answer"), rows["k-other"].get("answer")), ("not-sent", None))
        self.assertIn("f" * 64, rows["k-other"]["hashes"])

    def test_the_text_is_held_when_a_run_died_inside_the_answer(self):
        this = self.two()
        self.plant(dict(self.first, outcome="not-sent", outcomeBy="decide", outcomeAt="2026-01-01T00:00:00Z"))
        (self.odir / "holds.json").unlink()
        self.assertEqual(self.row("a")["approval"], this)
        self.same_text_waits()
        self.answer(this)
        self.other_is_open(this)

    def test_taking_back_sent_is_about_one_try(self):
        this = self.two()
        self.fleet("mark-sent", "a", desk="human")
        self.assertEqual(self.row("a")["state"], "sent")
        out = self.fleet("mark-unsent", "a", "--reason", "not there", desk="human")
        self.assertIn(living.OTHER_TRY, out)
        self.other_is_open(this)
        self.same_text_waits()

    # ---- the kit's own proof

    def test_the_adapters_proof_is_about_its_own_try(self):
        this = self.two()
        self.plant(dict(self.first, used=False))  # the approval row that would carry a retry on
        self.plant(self.first)
        got = self.inside("print(json.dumps(ob.living.record_not_delivered('a', %r, [], reason='x')))" % this)
        self.assertEqual(json.loads(got), ["", ""])  # no retry while another one is open
        self.other_is_open(this)
        self.same_text_waits()

    def test_not_landed_is_about_one_try(self):
        this = self.two()
        self.edit("a", state="sent", sentBy="outbox", delivery={"verified": False, "reason": "x"})
        self.fleet("delivery-answer", "a", "not-landed", desk="decide")
        self.other_is_open(this)
        self.same_text_waits()
        self.answer("ap-other")
        self.assertEqual(self.row("a")["state"], "verified")

    # ---- the question and the list

    def test_the_question_says_whether_it_is_about_one_try_or_the_whole_draft(self):
        this = self.two()
        self.unclear("c", thread="t-c", text="Text c.\n")
        self.tick()
        one, whole = "about one try of it", "for the whole draft"
        for mid, says, not_says in (("a", one, whole), ("c", whole, one)):
            [text] = self.ask_of(mid)
            self.assertIn(says, text)
            self.assertNotIn(not_says, text)
        self.answer(this)
        self.tick()
        [text] = [q for q in self.ask_of("a") if "ap-other" in q]  # the last open one frees the draft
        self.assertIn(whole, text)

    def test_the_list_in_decide_shows_a_draft_with_an_open_try_as_unclear(self):
        self.ready("a", thread="t-a", text="Text a.\n")
        card, _ = self.approve("a")
        self.assertEqual(self.listed()["a"]["state"], "approved")  # control
        spent = dict(self.journal()[-1], used=True)
        self.plant(spent)  # a run died before the ledger heard of it
        self.assertEqual(self.row("a")["state"], "verified")
        entry = self.listed()["a"]
        self.assertEqual((entry["state"], entry["attempt"], entry["number"]), ("unclear", spent["approval"], card["number"]))

    # ---- the look at the chat

    def looks(self):
        (self.root / "posted.py").write_text(ABSENT)
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["arrived"] = [sys.executable, str(self.root / "posted.py"), "--thread", "{thread}", "--since", "{since}",
                                     "--body-file", "{body_file}", "--json"]
        self.config.write_text(json.dumps(cfg))

    def looked(self):
        return {(c["thread"], c["text"].strip()) for c in map(json.loads, self.lines("posted-calls"))}

    def test_the_look_uses_the_chat_and_the_text_of_the_try(self):
        self.unclear("a", thread="t-a", text="Text a.\n")
        self.looks()
        self.edit("a", threadId="t-moved")
        self.tick()
        self.assertEqual(self.looked(), {("t-a", "Text a.")})
        self.assertEqual(self.row("a")["state"], "verified")  # control: this look can say not sent

    def test_a_text_that_isnt_the_one_of_the_try_is_never_looked_for(self):
        self.unclear("a", thread="t-a", text="Text a.\n")
        self.looks()
        body = next(p for p in (self.odir / "bodies").iterdir() if p.is_file() and "Text a." in p.read_text())
        body.write_text("Changed by hand.\n")
        self.tick()
        self.assertEqual((self.looked(), self.row("a")["state"]), (set(), "delivery-unclear"))

    def test_whosaids_text_has_to_be_the_one_of_the_try_too(self):
        for mid, changed in (("w1", False), ("w2", True)):
            with self.subTest(changed=changed):
                self.whosaid({"id": mid, "thread_id": "t-" + mid})
                self.approve(mid)
                self.answer_with("no idea", 3)
                self.send(mid)
                self.looks()
                (self.root / "posted-calls").unlink(missing_ok=True)
                if changed:
                    rows = json.loads((self.root / "list.json").read_text())
                    (self.root / "list.json").write_text(json.dumps([dict(r, text="Another text.") for r in rows]))
                self.tick()
                self.assertEqual(self.looked(), set() if changed else {("t-" + mid, "Text of %s." % mid)})
                self.assertEqual(self.row(mid)["state"] == "delivery-unclear", changed)

    def test_a_chat_that_isnt_on_record_cant_show_that_nothing_was_sent(self):
        this = self.unclear("a", thread="t-a", text="Text a.\n")
        rows = [{k: v for k, v in r.items() if k != "threadId"} if r["approval"] == this else r for r in self.journal()]
        (self.odir / "approvals.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.looks()
        self.tick()
        self.assertEqual(self.row("a")["state"], "delivery-unclear")
        self.assertIsNone(self.ends()[this])

    def test_two_rows_about_one_try_are_one_try(self):
        this = self.unclear("a", thread="t-a", text="Text a.\n")
        self.plant([r for r in self.journal() if r["approval"] == this and r["used"]][-1])
        self.looks()
        self.tick()
        self.assertEqual((self.row("a")["state"], self.ends()[this]), ("verified", "not-sent"))

    def test_the_look_uses_the_mentions_of_the_try(self):
        self.unclear("a", thread="t-a", text="Text a.\n")
        self.edit("a", mentions=["Pat Doe"])
        got = self.inside("print(json.dumps([c['mentions'] for c in ob.living.posted_candidates(ob.load_ledger(), "
                          "ob.load_config())]))")
        self.assertEqual(json.loads(got), [[]])

    def test_a_look_doesnt_say_not_sent_while_two_tries_are_open(self):
        this = self.two()
        self.looks()
        self.tick()
        self.assertEqual((self.ends()[this], self.ends()["ap-other"]), (None, None))
        self.assertEqual(self.row("a")["state"], "delivery-unclear")
        self.answer(this)
        self.tick(int(time.time()) + 600)  # control: with one left the look counts again
        self.assertEqual(self.ends()["ap-other"], "not-sent")


class CancelledPress(hand.Hand):
    def test_a_cancelled_press_is_about_its_own_try(self):
        self.approved()
        self.box()
        self.begin()
        [pressed] = self.used("a")
        with (self.odir / "approvals.jsonl").open("a") as f:
            f.write(json.dumps(dict(pressed, approval="ap-other")) + "\n")
        self.edit("a", approval="ap-other")
        out = self.cancel()
        self.assertIn("not pressed", out)
        self.assertIn(living.OTHER_TRY, out)
        ends = {r["approval"]: r.get("outcome") for r in self.journal("a")}
        self.assertEqual((ends[pressed["approval"]], ends["ap-other"]), ("not-sent", None))
        self.assertEqual(self.state_of("a"), "delivery-unclear")
        self.cancel(rc=1)  # that press is closed
        self.no_post("a")
        self.draft("b")  # the same text for the same chat
        self.assertNotIn("Reply: send", self.fleet("preview", "b", "--card", desk="decide", rc=None))
        self.fleet("answer", "a", "not-sent", "--attempt", "ap-other", desk="decide")
        self.assertEqual(self.state_of("a"), "verified")


if __name__ == "__main__":
    unittest.main()
