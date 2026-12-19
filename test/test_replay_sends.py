"""Replay `send NUMBER` from DECIDE's typed input to the outbox adapter with the real fleet commands.

The queue, the lessons and the outbox each have their own tests. These check that a message leaves only for the draft
the human saw, with calls around it. The adapter is a local script that logs what it was given, so nothing
is ever sent. Run: python3 -m unittest test/test_replay_sends.py
"""
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("replay_calls", str(ROOT / "test" / "test_replay_calls.py"))
C = importlib.util.module_from_spec(spec)
spec.loader.exec_module(C)
no_host_tick = C.no_host_tick

ADAPTER = """#!%s
import json, pathlib, sys
here = pathlib.Path(__file__)
receipt = json.loads(pathlib.Path(sys.argv[2]).read_text())
with open(str(here) + ".log", "a") as log:
    log.write(json.dumps([sys.argv[1], pathlib.Path(receipt["body_file"]).read_text()]) + "\\n")
if pathlib.Path(str(here) + ".unclear").exists():
    raise SystemExit(3)
print('{"sent": true, "mid": "example-message"}')
""" % sys.executable


class Sends(C.Box):
    def setUp(self):
        super().setUp()
        no_host_tick(self.box.env, str(self.box.root))  # these tests run ticks
        self.adapter = self.box.root / "adapter"
        self.adapter.write_text(ADAPTER)
        self.adapter.chmod(0o700)
        config = self.box.root / "outbox.json"
        config.write_text(json.dumps({"send": {
            "enabled": True, "snapshot": True, "unconfirmed_exit": [3],
            "command": [str(self.adapter), "{id}", "{approval_file}"]}, "switches": {"teams": True},
            "replies": {"teams": {"command": [sys.executable, str(Path(__file__).resolve().parent / "outbox_reader.py"), "{thread}"]}}}))
        self.box.env["FLEET_OUTBOX_CONFIG"] = str(config)

    def desk(self, role, *argv, code=0):
        """Run an outbox command below a live desk process, which is how the outbox knows its caller."""
        env = {k: v for k, v in self.box.env.items() if k not in ("FLEET_ROLE", "FLEET_NAME", "TMUX", "TMUX_PANE")}
        p = subprocess.run([sys.executable, str(ROOT / "test" / "fleet_as.py"), "lane:%s:%s" % (role, role.upper()),
                            "--", str(C.G.FLEET), "outbox", *argv], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout

    def draft(self, text, mid="note"):
        body = self.box.root / "body.txt"
        body.write_text(text)
        self.fleet("outbox", "add", mid, "--app", "teams", "--chat", mid, "--thread", "t-" + mid, "--text-file", str(body), name="", role="")
        self.fleet("outbox", "verify", mid, name="", role="")

    def preview(self, mid="note"):
        return json.loads(self.desk("decide", "preview", mid))

    def typed(self, words, card, screen="", code=0):
        """The human types at DECIDE, which passes on the draft card and any quiz card they saw."""
        quiz = re.findall(r"^Card receipt: (\S+)$", screen, re.M)
        return self.fleet("decisions", "queue", "input", *(["--card", quiz[-1]] if quiz else []),
                          "--send-card", str(card.get("label", card["number"])), card["id"], card["version"], "--", words, code=code)

    def approve(self, routed, code=0):
        route = json.loads(routed)
        self.assertEqual(route["route"], "send")
        return self.desk("decide", "approve", route["id"], "--version", route["version"], "--words", route["text"],
                         code=code)

    def send_once(self, mid="note"):
        self.desk("outbox", "send", mid)
        sent = self.sent()
        self.desk("outbox", "send", mid, code=1)
        self.assertEqual((self.sent(), self.status(mid)), (sent, "sent"))

    def sent(self):
        log = Path(str(self.adapter) + ".log")
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    def status(self, mid="note"):
        return json.loads(self.fleet("outbox", "show", mid, "--json", name="", role=""))["state"]

    def words(self, card):
        return "send %s" % card.get("label", card["number"])  # #950: a new version of a card shows 1b, not 1


class ReplaySends(Sends):
    def test_the_shown_draft_is_sent_once_and_the_waiting_call_stays_open(self):
        cid = self.ask("lane-a")
        self.draw()
        self.draft("First text.\n")
        card = self.preview()
        self.approve(self.typed(self.words(card), card))
        self.send_once()
        self.assertEqual(self.sent(), [["note", "First text."]])
        self.assertEqual((self.row(cid)["status"], self.answers("lane-a")), ("open", []))

    def test_a_draft_that_changed_after_its_card_is_not_sent_until_it_is_shown_again(self):
        self.draft("First text.\n")
        card = self.preview()
        self.draft("Second text.\n")
        self.assertIn("draft changed", self.approve(self.typed(self.words(card), card), code=4))
        self.desk("outbox", "send", "note", code=1)
        self.assertEqual(self.sent(), [])
        again = self.preview()
        self.assertNotEqual((again["number"], again["version"]), (card["number"], card["version"]))
        self.assertIn("needs its displayed draft preview", self.typed(self.words(card), again, code=None))
        self.assertEqual(self.sent(), [])
        self.approve(self.typed(self.words(again), again))
        self.send_once()
        self.assertEqual(self.sent(), [["note", "Second text."]])

    def test_a_draft_that_changed_after_the_yes_is_not_sent(self):
        self.draft("First text.\n")
        card = self.preview()
        self.approve(self.typed(self.words(card), card))
        self.draft("Second text.\n")
        self.assertIn("draft changed", self.desk("outbox", "send", "note", code=1))
        self.assertEqual(self.sent(), [])

    def test_the_number_picks_the_draft_it_was_shown_with(self):
        self.draft("For the first.\n", "one")
        self.draft("For the second.\n", "two")
        one, two = self.preview("one"), self.preview("two")
        self.assertNotEqual(one["number"], two["number"])
        self.assertIn("needs its displayed draft preview", self.typed(self.words(one), two, code=None))
        self.approve(self.typed(self.words(two), two))
        self.desk("outbox", "send", "one", code=1)
        self.send_once("two")
        self.assertEqual(self.sent(), [["two", "For the second."]])

    def test_an_unclear_delivery_is_never_sent_again_by_the_same_words(self):
        for mid, record in (("arrived", "sent"), ("lost", "drop")):
            with self.subTest(mid):
                unclear = Path(str(self.adapter) + ".unclear")
                unclear.touch()
                self.draft("Only once.\n", mid)
                card = self.preview(mid)
                self.approve(self.typed(self.words(card), card))
                self.assertIn("delivery unclear", self.desk("outbox", "send", mid))
                unclear.unlink()  # the adapter works again, so only the recorded attempt holds the message back
                self.assertEqual(self.status(mid), "delivery-unclear")
                self.approve(self.typed(self.words(card), card), code=1)
                self.desk("outbox", "send", mid, code=1)
                if record == "sent":  # DECIDE records it, and only for the version it just showed
                    self.assertIn(card["version"], self.desk("decide", "preview", mid, "--card"))
                    self.desk("decide", "mark-sent", mid, "--version", "0" * 32, code=4)
                    self.desk("decide", "mark-sent", mid, "--version", card["version"], code=3)  # #619: asks first
                    self.desk("decide", "mark-sent", mid, "--version", card["version"], "--confirmed")
                else:
                    self.fleet("outbox", "drop", mid, name="", role="")
                self.desk("outbox", "send", mid, code=1)
                self.assertEqual([m for m, _ in self.sent()].count(mid), 1)

    def test_the_answer_typed_at_the_queue_settles_an_unclear_delivery(self):
        unclear = Path(str(self.adapter) + ".unclear")
        for letter, mid, state in (("a", "arrived", "sent"), ("b", "lost", "verified")):
            with self.subTest(mid):
                self.draft("Only once.\n", mid)
                card = self.preview(mid)
                self.approve(self.typed(self.words(card), card))
                unclear.touch()
                self.desk("outbox", "send", mid)
                unclear.unlink()
                for _ in range(2):  # each tick is a new process, as after a restart
                    self.fleet("outbox", "tick", name="", role="")
                asked = self.questions(mid)
                self.assertEqual([q["status"] for q in asked], ["open"])
                self.answer(letter, self.draw(), asked[0]["id"])
                for _ in range(2):
                    self.fleet("outbox", "tick", name="", role="")
                self.assertEqual((self.status(mid), len(self.questions(mid))), (state, 1))
                self.approve(self.typed(self.words(card), card), code=1 if state == "sent" else 4)  # 4: show a new card
                self.desk("outbox", "send", mid, code=1)
                self.assertEqual([m for m, _ in self.sent()].count(mid), 1)
        again = self.preview("lost")
        self.approve(self.typed(self.words(again), again))
        self.send_once("lost")
        self.assertEqual([m for m, _ in self.sent()], ["arrived", "lost", "lost"])
        self.fleet("outbox", "tick", name="", role="")
        self.assertEqual(len(self.questions("lost")), 1)  # a clear success asks nothing

    def questions(self, mid):
        path = self.state / "decisions.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if r["question"].startswith("[outbox %s " % mid)]


if __name__ == "__main__":
    unittest.main()
