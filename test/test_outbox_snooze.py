#!/usr/bin/env python3
"""An outbox draft can be snoozed like a call (#1054): it leaves every list, approves nothing, voids an unused approval, and
comes back on time with one line to DECIDE, checked against its chat, needing a new card and a new send N.

Scratch state, a fake chat and the real bin/fleet, as in the other living tests. usage: test_outbox_snooze.py [unittest args]
"""
import datetime as dt
import json
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import HERE, HOUR, LivingBase  # noqa: E402

LIB = str(HERE.parent / "lib")


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class Snooze(LivingBase):
    # ---- helpers

    def argv(self, *args, desk=None):
        if not desk and args[:1] in (("snooze",), ("unsnooze",)):
            desk = "human"
        return super().argv(*args, desk=desk)

    def say(self, words, rc=0):
        """What the human types in DECIDE, for words the queue acts on itself."""
        argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--", words]
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertEqual(p.returncode, rc, p.stdout)
        return p.stdout

    def call(self, question):
        code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m; "
                "print(m.t_decision_open({'question': %r, 'from': 'lane-a', 'options': ['yes', 'no']}))" % (LIB, question))
        subprocess.run([sys.executable, "-c", code], env=self.env, check=True, stdout=subprocess.DEVNULL, timeout=60)

    def python(self, code):
        p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n%s" % (LIB, code)], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout)
        return p.stdout

    def until(self, mid):
        return self.row(mid)["snooze"]["until"]

    def due(self, mid):
        """The snooze ran out while nothing ran: the machine slept, or the fleet was down."""
        self.edit(mid, snooze=dict(self.row(mid)["snooze"], until=iso(time.time() - 60)))

    def entry(self, mid):
        found = json.loads(self.fleet("status", "--json"))["drafts"]
        return next((d for d in found if d["id"] == mid), None)

    def approvals(self, mid):
        path = self.odir / "approvals.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [r for r in rows if r["id"] == mid]

    def back(self):
        return [x for x in self.inbox("DECIDE") if "back from its snooze" in x]

    def near(self, at, seconds):
        self.assertAlmostEqual(dt.datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp(), time.time() + seconds, delta=90)

    # ---- the words

    def test_a_bare_snooze_n_means_the_call_also_when_a_draft_has_the_number(self):
        self.ready("d1")
        _, number = self.card("d1")
        self.assertEqual(number, 1)
        self.call("Merge it?")
        self.assertEqual(self.questions()[0]["id"], "Q1")
        self.say("snooze 1")
        self.assertNotIn("snooze", self.row("d1"))
        self.assertEqual(self.questions()[-1]["status"], "tabled")

    def test_snooze_draft_n_leaves_the_call_with_the_number_alone(self):
        self.ready("d1")
        self.card("d1")
        self.call("Merge it?")
        out = self.say("snooze draft 1")
        self.assertIn("Draft 1 (d1) snoozed until ", out)
        self.near(self.until("d1"), 24 * HOUR)
        self.assertNotEqual(self.questions()[-1]["status"], "tabled")

    def test_the_times_are_those_of_a_call(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        self.near(self.until("d1"), 24 * HOUR)
        self.fleet("snooze", "d1", "3h")
        self.near(self.until("d1"), 3 * HOUR)
        for minutes in ("90", "90.5"):
            self.fleet("snooze", "d1", minutes)
            self.near(self.until("d1"), 1.5 * HOUR)
        self.fleet("snooze", "d1", "tomorrow", "9am")
        at = dt.datetime.fromisoformat(self.until("d1").replace("Z", "+00:00")).astimezone()
        self.assertEqual((at.date(), at.hour), (dt.date.today() + dt.timedelta(days=1), 9))
        was = self.row("d1")
        self.assertIn("a duration", self.fleet("snooze", "d1", "someday", rc=1))
        self.assertIn("future", self.fleet("snooze", "d1", "2020-01-01T09:00:00Z", rc=1))
        self.assertEqual(self.row("d1"), was)

    def test_the_typed_words_take_a_number_a_letter_an_id_and_a_time(self):
        self.ready("d1")
        self.card("d1")
        self.say("snooze draft 1 2h")
        self.near(self.until("d1"), 2 * HOUR)
        self.say("Snooze Draft d1 3h")
        self.near(self.until("d1"), 3 * HOUR)
        for words in ("snooze draft", "snooze draft 9", "snooze draft 1 someday", "unsnooze draft", "unsnooze draft 9"):
            with self.subTest(words=words):
                was = self.ledger()
                out = self.say(words, rc=1)
                self.assertNotIn("Traceback", out)
                self.assertNotIn("FAIL FAIL", out)
                self.assertEqual(self.ledger(), was)

    # ---- the lists

    def test_a_snoozed_draft_leaves_every_list_and_is_counted(self):
        self.ready("d1", thread="t-1", chat="Pat")
        self.ready("d2", thread="t-2", chat="Sam")
        self.card("d1"), self.card("d2")
        self.assertIn("Drafts: 2 to send.", self.say("snooze 9", rc=1) + self.fleet_line())
        self.fleet("snooze", "d1")
        self.assertEqual(self.entry("d1")["state"], "snoozed")
        self.assertEqual(self.entry("d1")["snoozedUntil"], self.until("d1"))
        self.assertEqual(self.fleet_line(), "Drafts: 1 to send, 1 snoozed.")
        status = self.fleet("status").splitlines()
        self.assertEqual([x for x in status if "d1" in x and "snoozed" not in x], [])
        self.assertTrue(any("1 snoozed" in x and "d1" in x for x in status), status)
        ll = self.fleet("ll")
        self.assertNotIn("Pat", ll)
        self.assertIn("1 snoozed", ll)
        self.assertIn("Pat", self.fleet("ll", "--all"))
        rows = {r["id"]: r for r in json.loads(self.fleet("ll", "--json"))}
        self.assertEqual(rows["d1"]["snoozedUntil"], self.until("d1"))
        self.assertTrue(rows["d1"]["rec"].startswith("wait: snoozed"), rows["d1"]["rec"])
        self.assertIsNone(rows["d2"].get("snoozedUntil"))
        cards = self.fleet("cards", desk="decide")
        self.assertIn("=== card 1 of 1 ===", cards)
        self.assertIn("1 snoozed", cards)
        self.assertNotIn(" d1 ", cards.splitlines()[-1])

    def fleet_line(self):
        return self.python("import fleet_decide_send as s; print(s.drafts_line(%r))" % str(self.state)).strip()

    def test_only_snoozed_drafts_still_give_the_count(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        self.assertEqual(self.fleet_line(), "Drafts: 1 snoozed.")

    def test_the_info_pane_drops_it_and_shows_the_count(self):
        self.ready("d1", thread="t-1", chat="Pat")
        self.ready("d2", thread="t-2", chat="Sam")
        self.card("d1"), self.card("d2")
        self.fleet("snooze", "d1")
        out = json.loads(self.python(
            "import json, fleet_info_views as v, fleet_info_glance as g\n"
            "import time\nv.pieces.enabled = lambda: ['outboxrows']\n"
            "m = v.info({}, time.time())\nm['glance'] = {'needs': g.needs(m)}\n"
            "needs = [str(g.glance_lines(m, w, {}, {})[2]) for w in (55, 110)]\n"
            "o = v.OutboxView()\n"
            "print(json.dumps([o.items(m), [str(x) for x in o.list_lines(m, 100, None)], g.drafts_of(m), needs]))"))
        self.assertEqual(out[0], ["d2"])
        self.assertNotIn("Pat", "\n".join(out[1]))
        self.assertIn("1 snoozed", "\n".join(out[1]))
        self.assertEqual(out[2], 1)
        for line in out[3]:
            self.assertIn("1 snoozed", line)

    def test_z_in_the_info_pane_snoozes_the_selected_draft(self):
        out = json.loads(self.python(
            "import json, fleet_info_views as v\n"
            "seen = []\n"
            "o = v.OutboxView(runner=lambda a: (seen.append(a), (0, 'Draft 1 (d1) snoozed until Tue.\\n', ''))[1])\n"
            "st = {'sel': {'outbox': 'd1'}, 'top': {}, 'page': 5}\n"
            "o.key('Z', st, {'outbox': [{'id': 'd1'}]}, None)\n"
            "print(json.dumps([seen, o.sub(st)['msg'], o.keyhint]))"))
        self.assertEqual(out[0], [["outbox", "snooze", "d1"]])
        self.assertIn("snoozed until", out[1])
        self.assertIn("Z snooze 1d", out[2])

    def test_no_reminder_while_it_is_snoozed(self):
        now = time.time()
        self.old("d1", now - 48 * HOUR)
        self.old("d2", now - 48 * HOUR)
        self.fleet("snooze", "d1", "9d")
        self.tick(now)
        told = "\n".join(self.inbox("DECIDE"))
        self.assertTrue(self.names("d2", told), told)
        self.assertFalse(self.names("d1", told), told)

    def names(self, mid, told):
        """Whole words: each line also has a random key, and that can contain d1."""
        return re.search(r"\b%s\b" % re.escape(mid), told)

    def test_the_random_key_of_a_line_is_not_a_draft(self):
        line = "[outbox reminder 59d1347bdd] draft d2 waits"
        self.assertEqual([bool(self.names(x, line)) for x in ("d1", "d2")], [False, True])

    # ---- coming back

    def test_it_comes_back_once_with_one_line_also_after_a_sleep(self):
        self.ready("d1")
        self.card("d1")
        self.fleet("snooze", "d1", "1h")
        self.tick()
        self.assertEqual(self.back(), [])
        self.due("d1")
        self.assertEqual(self.entry("d1")["state"], "waiting")  # on time in the lists, before any tick
        self.tick()
        self.tick()
        self.assertEqual(len(self.back()), 1)
        line = self.back()[0]
        for part in ("d1", "no new message", "new card", "new send"):
            self.assertIn(part, line)
        self.assertEqual(len(self.inbox("DECIDE")), 1, self.inbox("DECIDE"))
        self.assertNotIn("snooze", self.row("d1"))

    def test_an_old_draft_comes_back_with_one_line_not_a_reminder_too(self):
        self.old("d1", time.time() - 72 * HOUR)
        self.fleet("snooze", "d1", "1h")
        self.due("d1")
        self.tick()
        self.assertEqual(len(self.inbox("DECIDE")), 1, self.inbox("DECIDE"))

    def test_a_tick_that_dies_on_the_way_still_gives_one_line(self):
        for n, crash in enumerate(("before:ledger.json", "after:ledger.json")):
            with self.subTest(crash=crash):
                mid = "d%d" % n
                self.ready(mid, thread=mid, chat=mid)
                self.fleet("snooze", mid, "1h")
                self.due(mid)
                self.tick(rc=None, CRASH=crash, PYTHONPATH=str(self.root / "site"))
                self.tick()
                self.tick()
                self.assertEqual(len([x for x in self.back() if mid in x]), 1, self.back())

    def test_a_second_snooze_moves_the_time(self):
        self.ready("d1")
        self.card("d1")
        self.fleet("snooze", "d1", "1h")
        self.say("snooze draft 1 3d")
        self.near(self.until("d1"), 72 * HOUR)
        self.tick(time.time() + 2 * HOUR)
        self.assertEqual(self.back(), [])
        self.assertEqual(self.entry("d1")["state"], "snoozed")

    def test_one_command_brings_it_back_early(self):
        self.ready("d1")
        self.card("d1")
        self.fleet("snooze", "d1")
        self.assertIn("back from its snooze", self.fleet("unsnooze", "d1"))
        self.assertEqual(self.entry("d1")["state"], "waiting")
        self.assertNotIn("snooze", self.row("d1"))
        self.assertIn("isn't snoozed", self.fleet("unsnooze", "d1", rc=1))
        self.card("d1")
        self.say("snooze draft %s" % self.label)
        self.assertIn("back from its snooze", self.say("unsnooze draft %s" % self.label))
        self.assertEqual(self.entry("d1")["state"], "waiting")

    def test_the_chat_is_checked_on_return(self):
        for mid, card in (("d1", True), ("d2", False)):  # d2 never had a card: what came since the snooze counts
            with self.subTest(card=card):
                (self.root / "chat.json").write_text("[]")
                self.says("m1", "before", ago=60)
                self.ready(mid, chat=mid, thread="t-1")
                if card:
                    self.card(mid)
                self.fleet("snooze", mid)
                self.says("new-" + mid, "secret words")
                self.due(mid)
                self.tick()
                line = next(x for x in self.back() if mid in x)
                self.assertIn("1 new message", line)
                self.assertNotIn("secret", line)
                self.fleet("drop", mid)

    def test_chat_read_covers_a_long_snooze_without_a_card(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        day = 24 * HOUR
        self.edit("d1", snooze=dict(self.row("d1")["snooze"], at=iso(time.time() - 45 * day)))
        self.says("during", ago=35 * day)
        adapter = self.root / "adapter.py"
        adapter.write_text(adapter.read_text().replace('    if (root / "read-says").exists():',
            '    answer["messages"] = [m for m in answer["messages"] if m["at"] >= sys.argv[3]]\n'
            '    if (root / "read-says").exists():'))
        self.due("d1")
        self.tick()
        self.assertIn("1 new message", self.back()[0])

    def test_reschedule_during_manual_return_suppresses_the_old_notice(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        self.due("d1")
        (self.root / "read-hold").touch()
        p = self.start("unsnooze", "d1", desk="human", signal="reading")
        self.fleet("snooze", "d1", "2d")
        (self.root / "read-hold").unlink()
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 1, out)
        self.assertEqual(self.back(), [])
        self.near(self.until("d1"), 48 * HOUR)

    def test_a_chat_that_cant_be_read_is_said_and_doesnt_hold_it_back(self):
        self.ready("d1")
        self.card("d1")
        self.fleet("snooze", "d1")
        self.due("d1")
        (self.root / "read-fails").touch()
        self.tick()
        self.assertEqual(len(self.back()), 1)
        self.assertIn("couldn't be read", self.back()[0])

    # ---- nothing is sent on what came before (G2)

    def test_snoozing_approves_nothing_and_voids_an_unused_approval(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        self.assertEqual(self.approvals("d1"), [])
        self.fleet("unsnooze", "d1")
        self.approve("d1")
        self.assertEqual(self.entry("d1")["state"], "approved")
        self.fleet("snooze", "d1")
        self.assertTrue(all(r.get("voided") for r in self.approvals("d1")))
        self.send("d1", rc=1)
        self.fleet("unsnooze", "d1")
        self.send("d1", rc=1)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.entry("d1")["state"], "waiting")

    def test_an_approval_of_another_draft_and_a_damaged_line_stay(self):
        self.ready("d1", thread="t-1", chat="Pat")
        self.ready("d2", thread="t-2", chat="Sam")
        self.approve("d1"), self.approve("d2")
        path = self.odir / "approvals.jsonl"
        kept = [x for x in path.read_text().splitlines() if '"d2"' in x]
        self.fleet("snooze", "d1")
        self.assertEqual([x for x in path.read_text().splitlines() if '"d2"' in x], kept)
        self.send("d2")
        self.assertEqual([x["id"] for x in self.sent()], ["d2"])

    def test_the_old_card_is_worth_nothing_after_the_return(self):
        self.ready("d1")
        old = self.preview("d1")
        self.fleet("snooze", "d1")
        self.assertNotIn("sendPreview", self.row("d1"))
        words = "send %s" % old["label"]
        self.fleet("approve", "d1", "--version", old["version"], "--words", words, desk="decide", rc=None)
        self.fleet("unsnooze", "d1")
        self.fleet("approve", "d1", "--version", old["version"], "--words", words, desk="decide", rc=None)
        self.assertEqual(self.approvals("d1"), [])
        new, _ = self.approve("d1")
        self.assertNotEqual(new["label"], old["label"])
        self.assertNotEqual(new["version"], old["version"])
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_no_verb_takes_a_snoozed_draft_towards_a_send(self):
        self.ready("d1")
        card, _ = self.approve("d1")
        self.fleet("snooze", "d1")
        was = self.row("d1")
        approve = ("approve", "d1", "--version", card["version"], "--words", "send %s" % card["label"])
        for args, desk in ((("preview", "d1"), "decide"), (("preview", "d1", "--card"), "decide"), (approve, "decide"),
                           (("stage", "d1"), None), (("copy", "d1"), None), (("send", "d1"), "outbox"),
                           (("hand-sent", "d1"), "outbox"), (("tell", "d1"), "outbox")):
            with self.subTest(verb=args[0]):
                self.assertIn("snoozed until", self.fleet(*args, desk=desk, rc=1))
                self.assertEqual(self.row("d1"), was)
        self.assertEqual((self.sent(), self.lines("clipboard")), ([], []))

    def test_new_text_keeps_it_snoozed_and_a_closed_draft_ends_it(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        self.add("d1", "Newer text.\n")
        self.fleet("verify", "d1")
        self.assertEqual(self.entry("d1")["state"], "snoozed")
        self.fleet("drop", "d1")
        self.due_none("d1")

    def test_a_text_joined_to_a_snoozed_draft_is_said_and_the_time_still_moves(self):
        self.ready("d1")
        self.fleet("snooze", "d1", "9d")
        self.assertIn("snoozed until", self.add("d2", "A second text.\n", "--join", "d1"))
        self.assertIn("2 texts to combine", self.fleet("status"))
        self.fleet("snooze", "d1", "3h")
        self.near(self.until("d1"), 3 * HOUR)
        self.due("d1")
        self.tick()
        self.assertRegex(self.back()[-1], "its texts combined.*its text checked.*a new card and a new send")

    def test_a_card_approved_before_the_tick_is_not_called_unapproved(self):
        self.ready("d1")
        self.fleet("snooze", "d1", "1h")
        self.due("d1")
        self.approve("d1")
        self.tick()
        self.assertEqual(len(self.back()), 1)
        self.assertNotIn("Nothing is approved", self.back()[0])
        self.assertIn("fleet outbox status", self.back()[0])
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_a_full_disk_leaves_the_draft_as_it_was(self):
        site = {"PYTHONPATH": str(self.root / "site"), "FULL": "ledger.json"}
        self.ready("d1")
        card, _ = self.approve("d1")
        was = self.row("d1"), self.approvals("d1")
        self.fleet("snooze", "d1", rc=1, **site)
        self.assertEqual((self.row("d1"), self.approvals("d1")), was)
        self.assertEqual(self.entry("d1")["state"], "approved")
        self.send("d1")

    def test_the_approvals_file_stays_a_link(self):
        self.ready("d1")
        self.approve("d1")
        path, real = self.odir / "approvals.jsonl", self.root / "elsewhere.jsonl"
        path.rename(real)
        path.symlink_to(real)
        self.fleet("snooze", "d1")
        self.assertTrue(path.is_symlink())
        self.assertTrue(self.approvals("d1")[0]["voided"])

    def due_none(self, mid):
        self.assertNotIn("snooze", self.row(mid))
        self.tick()
        self.assertEqual(self.back(), [])

    def test_snooze_preserves_the_number_even_without_a_sequence_file(self):
        self.ready("d1")
        old = self.preview("d1")
        (self.odir / "preview-sequence").unlink()
        self.fleet("snooze", "d1")
        self.fleet("unsnooze", "d1")
        self.assertGreater(self.preview("d1")["number"], old["number"])

    def test_snooze_waits_for_the_send_lock_and_rechecks_delivery(self):
        self.ready("d1")
        self.approve("d1")
        (self.root / "pause").touch()
        p = self.start("snooze", "d1", desk="human", signal="paused", PAUSE="snooze", PYTHONPATH=str(self.root / "site"))
        self.send("d1")
        (self.root / "pause").unlink()
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 1, out)
        self.assertEqual(self.row("d1")["state"], "sent")
        self.assertNotIn("snooze", self.row("d1"))

    def test_a_snooze_between_the_reply_check_and_the_spend_stops_the_send(self):
        self.ready("d1")
        self.approve("d1")
        (self.root / "read-hold").touch()
        p = self.start("send", "d1", desk="outbox", signal="reading")
        self.fleet("snooze", "d1")
        (self.root / "read-hold").unlink()
        out, _ = p.communicate(timeout=60)
        self.assertNotEqual(p.returncode, 0, out)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.entry("d1")["state"], "snoozed")

    def test_a_send_that_began_is_never_snoozed(self):
        self.ready("d1")
        self.approve("d1")
        (self.root / "hold").touch()
        p = self.start("send", "d1", desk="outbox", signal="sending")
        was = self.row("d1")
        self.assertIn("being sent", self.fleet("snooze", "d1", rc=1))
        self.assertEqual(self.row("d1"), was)
        (self.root / "hold").unlink()
        p.communicate(timeout=60)
        self.assertEqual(self.row("d1")["state"], "sent")
        self.fleet("snooze", "d1", rc=1)

    def test_an_unclear_send_is_never_snoozed(self):
        self.unclear("d1")
        was = self.row("d1")
        self.fleet("snooze", "d1", rc=1)
        self.assertEqual(self.row("d1"), was)

    def test_an_open_sent_question_is_answered_first(self):
        """Dropping the card would drop the question, and a draft the human sent by hand could go out again."""
        self.ready("d1")
        self.card("d1")
        self.typed("sent %s" % self.label, run_rc=3)
        self.assertIn("sentAsk", self.row("d1"))
        self.assertIn("sent", self.fleet("snooze", "d1", rc=1))
        self.assertNotIn("snooze", self.row("d1"))

    def test_a_crash_while_snoozing_never_leaves_a_live_approval_on_a_snoozed_draft(self):
        for n, crash in enumerate(("before:approvals.jsonl", "after:approvals.jsonl", "before:ledger.json", "after:ledger.json")):
            with self.subTest(crash=crash):
                mid = "d%d" % n
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                self.fleet("snooze", mid, rc=None, CRASH=crash, PYTHONPATH=str(self.root / "site"))
                snoozed = "snooze" in self.row(mid)
                self.assertEqual(snoozed, crash != "before:ledger.json")
                if not snoozed:  # nothing was changed, so the approval is as good as before
                    self.assertEqual(self.entry(mid)["state"], "approved")
                    self.fleet("snooze", mid)
                self.send(mid, rc=1)
                self.fleet("unsnooze", mid)
                self.assertNotEqual(self.entry(mid)["state"], "approved")
                self.send(mid, rc=1)
                self.assertTrue(all(r["voided"] for r in self.approvals(mid)))
        self.assertEqual(self.sent(), [])

    def test_an_approval_left_unmarked_by_a_crash_cant_send_after_the_time_without_a_tick(self):
        self.ready("d1")
        self.approve("d1")
        before = self.row("d1").get("sendRevision")
        self.fleet("snooze", "d1", rc=None, CRASH="before:approvals.jsonl", PYTHONPATH=str(self.root / "site"))
        self.assertNotEqual(before, self.row("d1")["sendRevision"])
        self.assertEqual([bool(r.get("voided")) for r in self.approvals("d1")], [False])  # the dropped card and the new revision guard it now
        self.due("d1")
        self.send("d1", rc=1)
        self.assertNotEqual(self.entry("d1")["state"], "approved")
        self.assertEqual(self.sent(), [])

    def test_snooze_during_stage_warns_about_the_compose_box(self):
        self.ready("d1")
        self.configure(adapter={"stage": [sys.executable, str(self.root / "adapter.py"), "read", "t-1"]})
        (self.root / "read-hold").touch()
        p = self.start("stage", "d1", desk=None, signal="reading")
        self.fleet("snooze", "d1")
        (self.root / "read-hold").unlink()
        out, _ = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 1, out)
        self.assertIn("compose box", out)

    def test_lane_without_environment_names(self):
        self.ready("d1")
        for verb in ("snooze", "unsnooze"):
            if verb == "unsnooze":
                self.fleet("snooze", "d1")
            cmd = self.argv(verb, "d1", desk="worker")
            cmd[4:4] = ["env", "-u", "FLEET_NAME", "-u", "FLEET_ROLE", "-u", "FLEET_SIDE"]
            result = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("only the human", result.stdout + result.stderr)

    def test_record_of_an_earlier_press_warns_against_resending(self):
        self.ready("d1")
        self.approve("d1")
        self.fleet("snooze", "d1")
        self.assertIn("tell DECIDE", self.fleet("hand-sent", "d1", desk="outbox", rc=1))

    def test_after_save_log_failure_is_a_warning(self):
        self.ready("d1")
        log = self.odir / "log.jsonl"
        log.chmod(0o444)
        try:
            for verb in ("snooze", "unsnooze"):
                self.assertIn("WARN", self.fleet(verb, "d1", "--json"))
                self.assertEqual("snooze" in self.row("d1"), verb == "snooze")
        finally:
            log.chmod(0o644)

    def test_after_save_unreadable_approvals_warn(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        path = self.odir / "approvals.jsonl"
        path.unlink(missing_ok=True)
        path.mkdir()
        self.assertIn("WARN", self.fleet("unsnooze", "d1"))
        self.assertNotIn("snooze", self.row("d1"))

    def test_due_manual_return_tells_once(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        self.due("d1")
        self.fleet("unsnooze", "d1")
        self.tick()
        self.assertEqual(len(self.back()), 1)

    def test_reground_marks_snoozed_drafts(self):
        self.ready("d1")
        self.fleet("snooze", "d1")
        self.assertIn(self.until("d1"), self.python("import fleet_reground as r; print(r.outbox_drafts())"))

    def test_a_lane_cant_snooze(self):
        self.ready("d1")
        for verb in ("snooze", "unsnooze"):
            self.assertIn("only the human", self.fleet(verb, "d1", rc=1, FLEET_NAME="lane-a", FLEET_ROLE="worker"))
        self.assertNotIn("snooze", self.row("d1"))


if __name__ == "__main__":
    unittest.main()
