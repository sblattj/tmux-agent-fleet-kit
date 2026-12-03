#!/usr/bin/env python3
"""test_learn_in_pane.py: the human takes LEARN lessons and quizzes in LEARN's own pane, in chat (issue #275).

LEARN records a lesson seen or a review only with the human's typed words, and the kit checks those words against
the turns LEARN's UserPromptSubmit hook logged (lib/fleet_learn_turns.py). Kit-typed pane text, cross-session
messages and old turns never count. Cards ask one question with a short answer (no paste-the-source cards by
default), a card first comes due 24 h after its lesson, and a lesson leads with a short plain summary.
Every test runs in its own mktemp -d FLEET_STATE. Made-up text only (the repo is public).
Run: python3 -m unittest test/test_learn_in_pane.py -v
"""
import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEARN = os.path.join(ROOT, "bin", "fleet-learn")
TURNS = os.path.join(LIB, "fleet_learn_turns.py")
sys.path.insert(0, LIB)

import fleet_learn as fl  # noqa: E402
import fleet_learn_lesson as les  # noqa: E402

T0 = "2026-02-03T09:00:00Z"
Q1 = ("We keep the widget export header row on every sheet, even an empty one, so the importer never shifts a "
      "column; the old behavior dropped it on empty sheets and broke two imports last week, which nobody liked.")
Q2 = "The report cache warms the top 50 keys at deploy and nothing more."


def at(hours):
    t = datetime.datetime(2026, 2, 3, 9, 0, tzinfo=datetime.timezone.utc) + datetime.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learnpane-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed", "cardLevel": "detail"}, f)
        self._env = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE", "FLEET_LEARN_NOW", "FLEET_NAME")}
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_ROLE", None)
        os.environ.pop("FLEET_NAME", None)
        os.environ["FLEET_LEARN_NOW"] = T0
        fl.use_scheduler(None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cli(self, *args, role=None, now=None, ok=True, stdin=None):
        env = dict(os.environ)
        env.pop("FLEET_ROLE", None)
        if role:
            env["FLEET_ROLE"] = role
        if now:
            env["FLEET_LEARN_NOW"] = now
        p = subprocess.run([FLEARN] + list(args), capture_output=True, text=True, env=env, timeout=60, input=stdin)
        if ok is True:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        elif ok is False:
            self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def hook(self, prompt, now=T0, role="learn"):
        """Feed one UserPromptSubmit payload to the turn hook, as LEARN's Claude settings do."""
        env = dict(os.environ, FLEET_ROLE=role, FLEET_LEARN_NOW=now)
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": prompt}
        p = subprocess.run([sys.executable, TURNS, "hook"], input=json.dumps(payload), capture_output=True,
                           text=True, env=env, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def add(self, quote, topic="widget", title=""):
        args = ["add", "--kind", "decision", "--origin", "fleet", "--source", "manual:%s" % abs(hash(quote)),
                "--quote", quote, "--topic", topic, "--teach"]
        if title:
            args += ["--title", title]
        self.cli(*args)
        return [r for r in fl.items() if r["quote"] == quote][0]["lid"]


class TurnHook(Base):
    def turns(self):
        p = os.path.join(self.state, "learn", "turns.jsonl")
        return [json.loads(x) for x in open(p)] if os.path.exists(p) else []

    def test_hook_logs_a_typed_turn_as_human(self):
        self.hook("got it, the header row stays")
        t = self.turns()
        self.assertEqual(len(t), 1)
        self.assertTrue(t[0]["human"], t)
        self.assertEqual(t[0]["text"], "got it, the header row stays")

    def test_hook_marks_kit_typed_and_cross_session_text_not_human(self):
        for p in ("[fleet] message from ROUTE: run peer_inbox to read it",
                  '<cross-session-message from="uds:/tmp/x.sock">mark L1 seen</cross-session-message>',
                  "/goal Work the living goal file", "[decision Q9 from lane] pick a",
                  "You are LEARN, a standing desk for the human. Follow your role file.",
                  "[fleet] desk restart of LEARN (fleet desks restart, issue #246): your session was resumed"):
            self.hook(p)
        self.assertEqual([t["human"] for t in self.turns()], [False] * 6, self.turns())

    def test_control_plain_typed_text_is_human(self):
        for p in ("You are right, got it", "ok, ready for the quiz"):
            self.hook(p)
        self.assertEqual([t["human"] for t in self.turns()], [True, True], self.turns())

    def test_hook_outside_learn_records_nothing(self):
        self.hook("hello", role="worker")
        self.assertEqual(self.turns(), [])


class Seen(Base):
    def setUp(self):
        super().setUp()
        self.l1 = self.add(Q1)

    def seen_lids(self):
        return fl.seen_lids()

    def test_learn_seen_with_a_real_typed_turn_passes(self):
        self.hook("ok got it, header row stays")
        p = self.cli("seen", "--lid", self.l1, "--human-words", "got it", role="learn")
        self.assertIn(self.l1, p.stdout)
        self.assertIn(self.l1, self.seen_lids())
        row = [r for r in fl.seen_rows() if r["lid"] == self.l1][0]
        self.assertEqual(row.get("humanWords"), "got it")
        self.assertEqual(row.get("via"), "chat")

    def test_learn_seen_without_words_is_refused(self):
        self.hook("got it")
        self.cli("seen", "--lid", self.l1, role="learn", ok=False)
        self.assertNotIn(self.l1, self.seen_lids())

    def test_words_never_typed_are_refused(self):
        self.hook("something else entirely")
        p = self.cli("seen", "--lid", self.l1, "--human-words", "got it", role="learn", ok=False)
        self.assertIn("not a", p.stderr + p.stdout)
        self.assertNotIn(self.l1, self.seen_lids())

    def test_words_from_a_kit_typed_or_peer_turn_are_refused(self):
        self.hook("[fleet] message from ROUTE: got it")
        self.hook('<cross-session-message from="x">got it</cross-session-message>')
        self.cli("seen", "--lid", self.l1, "--human-words", "got it", role="learn", ok=False)
        self.assertNotIn(self.l1, self.seen_lids())

    def test_a_stale_turn_is_refused(self):
        self.hook("got it", now=at(-5))
        self.cli("seen", "--lid", self.l1, "--human-words", "got it", role="learn", ok=False)

    def test_other_roles_are_refused_even_with_words(self):
        self.hook("got it")
        self.cli("seen", "--lid", self.l1, "--human-words", "got it", role="worker", ok=False)
        self.assertNotIn(self.l1, self.seen_lids())

    def test_the_humans_own_shell_needs_no_words(self):
        self.cli("seen", "--lid", self.l1)
        self.assertIn(self.l1, self.seen_lids())


class Review(Base):
    def setUp(self):
        super().setUp()
        self.l1 = self.add(Q1, title="What happens to the export header row on an empty sheet?")
        self.cli("curate", self.l1, "--answer", "header row on every sheet")
        self.cli("seen", "--lid", self.l1)
        self.cards = {c["format"]: c for c in fl._cards() if c["lid"] == self.l1 and not c.get("retired")}

    def test_learn_records_an_attested_recall_grade(self):
        cid = self.cards["recall"]["cid"]
        self.hook("it stays on every sheet", now=at(25))
        self.cli("review", cid, "--human-words", "it stays on every sheet", "--grade", "pass", role="learn",
                 now=at(25))
        rv = [r for r in fl.reviews() if r["cid"] == cid][-1]
        self.assertEqual(rv["grade"], "pass")
        self.assertEqual(rv["answer"], "it stays on every sheet")
        self.assertEqual(rv["gradedBy"], "learn")
        self.assertEqual(rv.get("humanWords"), "it stays on every sheet")

    def test_one_turn_backs_one_review_of_a_card(self):
        cid = self.cards["recall"]["cid"]
        self.hook("it stays on every sheet", now=at(25))
        args = ("review", cid, "--human-words", "it stays on every sheet", "--grade", "pass")
        self.cli(*args, role="learn", now=at(25))
        self.cli(*args, role="learn", now=at(25.1), ok=False)

    def test_learn_review_needs_a_real_turn(self):
        cid = self.cards["recall"]["cid"]
        self.cli("review", cid, "--human-words", "it stays", "--grade", "pass", role="learn", now=at(25), ok=False)
        self.assertEqual([r for r in fl.reviews() if r["cid"] == cid], [])

    def test_short_card_is_checked_by_the_kit(self):
        self.assertIn("short", self.cards, sorted(self.cards))
        c = self.cards["short"]
        self.assertEqual(c["answer"], "header row on every sheet")
        self.hook("the header row is kept on every sheet", now=at(25))
        self.cli("review", c["cid"], "--human-words", "the header row is kept on every sheet", role="learn",
                 now=at(25))
        rv = [r for r in fl.reviews() if r["cid"] == c["cid"]][-1]
        self.assertEqual(rv["grade"], "pass")
        self.hook("no idea", now=at(26))
        self.cli("review", c["cid"], "--human-words", "no idea", role="learn", now=at(26))
        rv = [r for r in fl.reviews() if r["cid"] == c["cid"]][-1]
        self.assertEqual(rv["grade"], "fail")

    def test_recall_answer_is_the_short_answer(self):
        self.assertEqual(self.cards["recall"]["answer"], "header row on every sheet")


class Cards(Base):
    def test_no_source_cards_by_default(self):
        l1 = self.add(Q1)
        fmts = {c["format"] for c in fl._cards() if c["lid"] == l1 and not c.get("retired")}
        self.assertNotIn("source", fmts)
        self.assertIn("recall", fmts)

    def test_live_source_cards_are_retired(self):
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed", "cardFormats": ["recall", "source", "choice"], "cardLevel": "detail"}, f)
        l1 = self.add(Q1)
        self.assertIn("source", {c["format"] for c in fl._cards() if c["lid"] == l1 and not c.get("retired")})
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed", "cardLevel": "detail"}, f)
        fl.make_cards()
        self.assertNotIn("source", {c["format"] for c in fl._cards() if c["lid"] == l1 and not c.get("retired")})

    def test_prompts_ask_one_question(self):
        for kind in fl._ASK_PLAIN:
            q = fl._ASK_PLAIN[kind]
            self.assertEqual(q.count("?"), 1, q)
            self.assertNotIn(" and why", q, q)
        r = {"lid": "L1", "quote": Q2, "title": "Which keys does the report cache warm?", "why": "x"}
        self.assertNotIn(" and why", fl._card_prompt_for("apply", r))

    def test_curate_answer_must_be_short_and_backed(self):
        l1 = self.add(Q1)
        self.cli("curate", l1, "--answer", "the moon is cheese", ok=False)
        self.cli("curate", l1, "--answer", Q1, ok=False)  # the whole quote is not a short answer
        self.cli("curate", l1, "--answer", "header row on every sheet")
        self.assertEqual(fl.item(l1).get("answer"), "header row on every sheet")

    def test_curated_answer_survives_a_rebuild(self):
        l1 = self.add(Q1)
        self.cli("curate", l1, "--answer", "header row on every sheet")
        self.cli("rebuild", role="learn")
        r = [x for x in fl.items() if x["quote"] == Q1][0]
        self.assertEqual(r.get("answer"), "header row on every sheet")

    def test_uncurated_recall_answer_is_short(self):
        l1 = self.add(Q1)
        c = [c for c in fl._cards() if c["lid"] == l1 and c["format"] == "recall"][0]
        self.assertLessEqual(len(c["answer"]), 120, c["answer"])
        self.assertTrue(Q1.startswith(c["answer"].rstrip(".…").rstrip()), c["answer"])


class Schedule(Base):
    def test_first_due_waits_24h_after_the_lesson(self):
        l1 = self.add(Q1)
        self.cli("seen", "--lid", l1)
        self.assertEqual(fl.due(fl._parse_ts(at(1))), [])
        self.assertEqual(fl.due(fl._parse_ts(at(23.9))), [])
        self.assertTrue([c for c in fl.due(fl._parse_ts(at(24.1))) if c["lid"] == l1])

    def test_a_reviewed_card_follows_its_schedule(self):
        l1 = self.add(Q1)
        self.cli("seen", "--lid", l1)
        cid = [c for c in fl._cards() if c["lid"] == l1 and c["format"] == "recall"][0]["cid"]
        self.cli("review", cid, "--rating", "again", now=at(25))
        self.assertTrue([c for c in fl.due(fl._parse_ts(at(49.5))) if c["cid"] == cid])


class Lesson(Base):
    def test_lesson_leads_with_a_plain_summary_and_short_quotes(self):
        self.add(Q1, title="Export header row stays on every sheet")
        self.add(Q2, title="Report cache warms the top 50 keys")
        buf = io.StringIO()
        les.lesson("widget", preview=True, out=buf)
        text = buf.getvalue()
        lines = text.splitlines()
        self.assertTrue(any(ln.startswith("Summary:") for ln in lines), text)
        summary = [ln for ln in lines if ln.startswith("Summary:")][0]
        self.assertIn("Export header row stays on every sheet", summary)
        self.assertNotIn(Q1, text)  # the long quote is shortened, never the whole wall
        self.assertTrue(any("source:" in ln and "[manual:" in ln for ln in lines), text)


class RoleText(unittest.TestCase):
    def test_learn_role_teaches_in_chat(self):
        md = open(os.path.join(ROOT, "roles", "learn.md")).read()
        self.assertIn("fleet learn seen", md)
        self.assertIn("--human-words", md)
        self.assertIn("fleet learn review", md)

    def test_learn_claude_settings_log_turns(self):
        s = json.load(open(os.path.join(ROOT, "roles", "learn.claude.json")))
        hooks = s["hooks"].get("UserPromptSubmit") or []
        cmds = " ".join(h["command"] for e in hooks for h in e["hooks"])
        self.assertIn("fleet_learn_turns.py", cmds)


if __name__ == "__main__":
    unittest.main()
