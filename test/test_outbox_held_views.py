#!/usr/bin/env python3
"""A draft whose text may already be posted says so in the draft list, the info pane and the Fleet UI, and none of them says
to send it again (#1041)."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402
from test_outbox_hand_press import TEXT, THREAD, Hand  # noqa: E402
from test_outbox_hand_press_answered import FRESH, Joined  # noqa: E402

LIB = Path(__file__).resolve().parent.parent / "lib"
NO = '{"ok":false,"sent":false,"result":"not_sent","exit":1}'
HOLD = "hold: may already be posted; sent 1 or not sent 1 in DECIDE"
VIEWS = """
import json, os, sys
import fleet_info_glance as glance, fleet_info_views as views, fleet_ui_panels as panels, fleet_ui_tmux as tmux
rows = views.outbox_rows()
m = {"outbox": [r for r in rows if r["held"] or not r["snoozedUntil"]], "on": views.pieces.ALL}
view = views.OutboxView()
ll = json.load(sys.stdin)
print(json.dumps({"web": panels._outbox_shape(ll), "tmux": tmux.render_outbox(ll, 100), "toSend": glance.drafts_of(m),
                  "pane": [str(x) for x in view.list_lines(m, 120, os.environ["MID"])], "detail": view.detail_lines(m, os.environ["MID"], 120)}))
"""


class Views:
    def views(self, mid="a"):
        rows = self.fleet("ll", "--json", desk="human")
        done = subprocess.run([sys.executable, "-c", VIEWS], input=rows, capture_output=True, text=True,
                              env={**self.env, "PYTHONPATH": str(LIB), "MID": mid})
        self.assertEqual(done.returncode, 0, done.stderr)
        text = json.loads(self.fleet("text", mid, "--json", desk="human"))
        return {**json.loads(done.stdout), "ll": self.fleet("ll", desk="human"), "text": text}

    def says_held(self, hold=HOLD):
        v = self.views()
        self.assertIn(hold, v["ll"])
        row, = v["web"]["drafts"]
        self.assertEqual((row["rec"], row["number"], v["web"]["snoozed"]), (hold, None, 0))
        self.assertEqual((v["text"]["number"], "hold: %s" % v["text"]["cardWhy"]), (None, hold))
        self.assertTrue(any(x.startswith("  hold") for x in v["tmux"]), v["tmux"])
        self.assertIn(" HOLD ", v["pane"][0])
        self.assertEqual(v["detail"][-1], "  " + hold)
        self.assertEqual(v["toSend"], 0)
        self.assertNotIn("type send N in DECIDE to send", v["tmux"])
        told = json.dumps([v["ll"], v["web"], v["pane"], v["detail"], v["text"]["cardWhy"]])
        self.assertNotRegex(told, r"(?<!not )\bsend (1|N)\b")


class HeldViews(Views, Hand):
    def send_is_refused(self, answer="sent 1 or not sent 1", card=None):
        rc, out = self.say("send 1", card)
        self.assertNotEqual(rc, 0, out)
        self.assertIn(answer, out)
        self.no_post("a")

    def held_expired(self, text=TEXT):
        self.approved()
        self.expire("a")
        self.press("a", text, rc=1)

    def test_the_opened_card_in_the_info_pane(self):
        self.held_expired()
        card = self.fleet("preview", "a", "--card", desk="decide")
        code = ("import sys, fleet_info_views as v\nview, sub, card = v.OutboxView(), {}, sys.stdin.read()\n"
                "view.fleet = lambda args: (0, card, '')\nview.open_card('a', sub, {'top': {}})\nview._st = sub\n"
                "print(sub['card']['way'], view.detail_lines({}, 'a', 120))")
        done = subprocess.run([sys.executable, "-c", code], input=card, capture_output=True, text=True,
                              env={**self.env, "PYTHONPATH": str(LIB)})
        self.assertRegex(done.stdout, r"^held .*may already be posted", done.stderr)
        self.assertNotIn(":send", done.stdout)

    def test_holds_file_damaged(self):
        """Nothing goes out then, so no row says to send it; a row without its reason counts as damage too."""
        self.held_expired()
        path = self.odir / "holds.json"
        rows = json.loads(path.read_text())
        for damage in ("{", json.dumps([{k: v for k, v in r.items() if k != "reason"} for r in rows])):
            path.write_text(damage)
            row, = json.loads(self.fleet("ll", "--json", desk="human"))
            self.assertEqual((row["rec"], row["number"]), ("hold: holds.json can't be read; see fleet outbox status", None))
            text = json.loads(self.fleet("text", "a", "--json", desk="human"))
            self.assertIsNone(text["number"])
            self.assertIn("holds.json", text["cardWhy"])

    def test_a_lane_reads_held(self):
        self.held_expired()
        row, = json.loads(self.fleet("ll", "--json", desk="somelane"))
        self.assertEqual((row["held"], row["rec"]), (True, HOLD))

    def test_approval_expired(self):
        self.held_expired()
        self.says_held()
        self.send_is_refused()
        self.send_is_refused(card=self.cards["a"])

    def test_approval_live(self):
        """The approval had time left when the press was reported: another text was joined to the draft meanwhile."""
        self.approved()
        self.assertIn("MERGE", self.add("b", "The second report is ready.", "--join", "a", thread=THREAD))
        self.press("a", TEXT, rc=1)
        self.says_held()
        self.send_is_refused()
        self.send_is_refused(card=self.cards["a"])

    def test_snoozed(self):
        self.held_expired()
        self.fleet("snooze", "a", desk="human")
        self.says_held()
        self.send_is_refused()
        self.fleet("unsnooze", "a", desk="human")
        self.says_held()  # back, and no new card yet

    def test_a_press_read_back_with_other_words_offers_only_sent(self):
        self.held_expired("Something else.\n")
        self.says_held("hold: may already be posted; sent 1 in DECIDE")
        self.send_is_refused("Type sent 1.")

    def test_a_held_draft_next_to_a_snoozed_one(self):
        self.draft("b", "Another report.\n", "19:two@thread.v2")
        self.fleet("snooze", "b", desk="human")
        self.held_expired()
        self.fleet("snooze", "a", desk="human")
        v = self.views()
        self.assertEqual([[r["id"] for r in v["web"]["drafts"]], v["web"]["snoozed"]], [["a"], 1])
        self.assertIn("1 snoozed", v["ll"])
        self.assertIn("\na ", v["ll"])
        self.assertNotIn("\nb ", v["ll"])
        self.assertIn("1 snoozed", v["tmux"])

    def test_answered(self):
        """After not sent it is an ordinary draft again."""
        self.held_expired()
        self.fleet("snooze", "a", desk="human")
        self.fleet("unsnooze", "a", desk="human")
        rc, out = self.say("not sent 1")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("may already be posted", json.dumps(self.views()))

    def test_no_hold(self):
        """Control: what a draft without a hold says is what it said before."""
        def seen():
            v = self.views()
            self.assertNotIn("HOLD", v["pane"][0])
            self.assertIn("the human's send N here or in DECIDE", v["detail"][-1])
            return v["web"]["drafts"][0]["rec"], v["web"]["drafts"][0]["number"], v["toSend"]
        self.draft("a")
        self.assertEqual(seen(), ("hold: waits on DECIDE's card number", None, 0))
        self.approve_shown("a")
        self.assertEqual(seen()[0], "wait: approved; OUTBOX sends it")
        self.expire("a")
        self.assertEqual(seen()[0], "ready: approval expired; the human's send 1 in DECIDE again")
        self.fleet("snooze", "a", desk="human")
        v = self.views()
        self.assertEqual((v["web"], v["ll"].strip()),
                         ({"drafts": [], "snoozed": 1}, "outbox: nothing unsent, 1 snoozed (fleet outbox ll --all lists them)"))
        self.assertIn("needs its displayed draft preview", self.say("send 1")[1])


    def waits(self):
        found = json.loads(self.fleet("status", "--json", desk="decide"))
        return {e["id"]: e.get("waitsOn") for e in found["drafts"]}, found["warnings"]

    def test_no_number_and_snoozed(self):
        """Copied before it had a card, then a file came along: held, with no number to type. The list still says why."""
        self.draft("a")
        self.fleet("copy", "a", desk="decide")
        plan = self.root / "plan.txt"
        plan.write_text("one")
        self.add("a", TEXT, "--attachment", str(plan), thread=THREAD)
        self.fleet("verify", "a")
        self.assertIn("may already be posted; waits on DECIDE's card", self.fleet("ll", desk="human"))
        before = self.waits()
        self.assertIn("preview by DECIDE", before[0]["a"])
        self.fleet("snooze", "a", desk="human")
        after = self.waits()
        self.assertIn("may already be posted", after[0]["a"] or "no reason")
        self.assertEqual(after[1], before[1])  # no desk that can show a card is said for a snoozed one too

    def told(self, mid):
        out = self.fleet("tell", mid, desk="outbox")
        return next(x for x in out.splitlines() if x.startswith("[outbox ready] "))

    def test_tell(self):
        """OUTBOX's line to DECIDE offers a send only when one is allowed."""
        self.held_expired()
        line = self.told("a")
        self.assertIn("may already be posted; sent 1 or not sent 1 in DECIDE", line)
        self.assertNotRegex(line, r"(?<!not )\bsend 1\b|gives its number")
        self.assertTrue(any(line in x for x in self.inbox("DECIDE")))
        rc, out = self.say("not sent 1")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("may already be posted", self.told("a"))


class JoinedViews(Views, Joined):
    """The lists and `tell` offer a send of a combination only when one is allowed."""
    HELD = "hold: sent 1 or not sent 1 in DECIDE first: joined draft a may already be posted"
    SENT = "hold: drop it and add the unsent texts as new drafts: joined draft a was already sent"

    def counted(self):
        """The drafts line under the calls in DECIDE's queue."""
        code = "import os, fleet_decide_send as d; print(d.drafts_line(os.environ['FLEET_STATE']))"
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              env={**self.env, "PYTHONPATH": str(LIB)})
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return done.stdout

    def shows(self, rec, waits=None):
        v = self.views("b")
        row, = v["web"]["drafts"]
        self.assertEqual((row["id"], row["rec"], row["number"]), ("b", rec, None))
        self.assertEqual(v["toSend"], 0)
        self.assertEqual(v["detail"][-1], "  " + rec)
        self.assertNotRegex(json.dumps([v["ll"], v["web"], v["pane"], v["detail"]] + ([v["tmux"]] if rec != self.SENT else [])),
                            r"(?<!not )\bsend (2|N)\b")  # the tmux list ends with a general send N line unless all are held
        entry, = json.loads(self.fleet("status", "--json", desk="decide"))["drafts"]
        self.assertIn(waits or rec[len("hold: "):], entry.get("waitsOn") or "no reason")
        return entry

    def test_a_send_is_offered_only_when_one_is_allowed(self):
        n = self.approved()
        self.change(FRESH)
        self.join(FRESH)
        self.fleet("verify", "b")
        card = self.shown("b")
        self.assertIn("ready: the human's send 2 in DECIDE", self.fleet("ll", desk="human"))  # control: nothing is held yet
        self.press("a", TEXT, rc=1)
        # read back with other words than a has now: something was posted, so not sent 1 is no answer
        entry = self.shows(self.HELD.replace(" or not sent 1", ""))
        self.assertNotEqual(self.say("not sent 1")[0], 0)
        self.assertEqual((entry["number"], entry.get("held"), entry.get("heldLabel")), (2, None, None))
        tell = self.fleet("tell", "b", desk="outbox")
        self.assertIn("It can't be sent now: sent 1 in DECIDE first: joined draft a may already be posted.", tell)
        self.assertNotIn("send 2", tell)
        self.assertIn("1 unclear", self.counted())
        rc, out = self.say("send 2", card)  # what a typed send does is as before
        self.assertNotEqual(rc, 0, out)
        self.assertIn("this text is held for this place by draft 1 a", out)
        self.fleet("snooze", "b", desk="human")
        self.assertIn("joined draft a may already be posted", self.fleet("ll", desk="human"))
        self.fleet("unsnooze", "b", desk="human")

    def test_the_joined_draft_was_sent(self):
        n = self.reported()
        self.join(TEXT)
        self.shows(self.HELD)
        self.answer(n, "sent")
        self.shows(self.SENT)
        self.assertIn("already sent", self.fleet("verify", "b", rc=1))
        self.assertNotIn("unclear", self.counted())

    def test_a_send_is_offered_again_after_the_answer(self):
        n = self.reported()
        self.change(FRESH)
        self.join(FRESH)
        self.shows(self.HELD)  # not verified yet: the answer still comes first
        self.answer(n, "not sent")
        self.fleet("verify", "b")
        self.assertIn("hold: waits on DECIDE's card number", self.fleet("ll", desk="human"))
        self.shown("b")
        self.assertIn("ready: the human's send 2 in DECIDE", self.fleet("ll", desk="human"))

    def test_another_chat(self):
        """A hold in one chat says nothing about a combination that goes to another."""
        self.reported()
        self.change(FRESH)
        self.join(FRESH)
        self.shows(self.HELD)
        self.edit("b", threadId="19:two@thread.v2")
        self.assertNotIn("joined draft a", self.fleet("ll", desk="human"))


class DuringSend(Views, LivingBase):
    def test_a_press_reported_while_the_send_ran(self):
        """The approval was live and the sender then said not sent."""
        self.ready("a", TEXT)
        self.approve("a")
        self.answer_with(NO, 1)
        (self.root / "hold").touch()
        p = self.start("send", "a", desk="outbox", signal="sending")
        self.fleet("hand-sent", "a", desk="outbox", rc=1)
        (self.root / "hold").unlink()
        p.communicate(timeout=45)
        rows = json.loads(self.fleet("ll", "--json", desk="human"))
        self.assertEqual([r["rec"] for r in rows],
                         ["hold: delivery unclear; check the chat, then sent N or not sent N in DECIDE"])
        self.assertIn("sent 1 or not sent 1", self.typed("send 1", rc=1))
        self.assertEqual(len(self.sent()), 1)  # the try the sender said no to, and nothing after it


for name in [n for n in dir(Joined) if n.startswith("test_")]:
    if name not in vars(JoinedViews):
        setattr(JoinedViews, name, None)
for name in [n for n in dir(Hand) if n.startswith("test_")]:
    setattr(HeldViews, name, None)
del Hand, Joined, LivingBase

if __name__ == "__main__":
    unittest.main()
