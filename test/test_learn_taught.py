#!/usr/bin/env python3
"""test_learn_taught.py: only rows the human needs are taught (issue #396, part of #393).

Before the fix a row was taught unless a filter said no: repo feed events, agent notes with a question title and
one-off approvals all got cards, `lessons` and `digest` never asked the filter, and lines heard on a call sat in the
lesson counts. Now a row is taught only when it changes something the human decides, owns, pays for or has to explain;
every other row stays in the ledger as history. Heard lines wait in `fleet learn waiting`.
Every test runs in its own mktemp -d FLEET_STATE. Made-up text only (the repo is public).
Run: python3 -m unittest test/test_learn_taught.py -v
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
sys.path.insert(0, LIB)

import fleet_learn as fl  # noqa: E402
import fleet_learn_lesson as les  # noqa: E402

T0 = datetime.datetime(2026, 2, 3, 9, tzinfo=datetime.timezone.utc)
DAY = datetime.timedelta(days=1)

# name -> (taught, kind, origin, source, title, quote, topic)
ROWS = {
    "own-loan": (True, "done", "fleet", {"type": "route-done", "ref": "boat-loan@1"}, "Where the boat loan stands",
                 "The lender moved the first payment to the 14th and the rate is fixed for five years.", "boat"),
    "own-topic": (True, "change", "fleet", {"type": "route-progress", "ref": "garage@1"}, "What the new cover includes",
                  "The garage is covered for water damage from the first of the month.", "home-insurance"),
    "own-words": (True, "decision", "fleet", {"type": "decisions-log", "ref": "Q7001", "asker": "picnic-lane"},
                  "Which park for the picnic?", "keep the lake park, the hill one has no shade", "picnic"),
    "quoted-words": (True, "decision", "fleet", {"type": "goal", "ref": "picnic-lane:decisions[0]",
                                                 "lane": "picnic-lane"},
                     "Picnic start", 'Their words: "start at noon so the far cousins can make it"', "picnic"),
    "feed": (False, "change", "outside", {"type": "watch", "ref": "ev1", "itemRef": "acme/widget#4",
                                          "sourceKind": "github"},
             "Add a retry to the loan form?", "acme/widget#4 merged: the form retries twice on a timeout.", "acme/widget#4"),
    "push": (False, "change", "outside", {"type": "watch", "ref": "ev2", "sourceKind": "github"}, "",
             "pushed 0123456789ab to main", "acme/widget"),
    "agent-howto": (False, "done", "fleet", {"type": "route-done", "ref": "parser-lane@1"},
                    "How do you run the parser on a big file?",
                    "Pass --stream to the parser and read acme/widget#5 for the chunk size it wants.", "parser"),
    "test-note": (False, "done", "fleet", {"type": "route-done", "ref": "parser-lane@2"}, "What broke the bank export?",
                  "test/test_export.py was flaky because two runs shared one directory.", "export"),
    "approval": (False, "decision", "fleet", {"type": "decisions-log", "ref": "Q7002", "asker": "parser-lane"},
                 "Post the review on acme/widget#5?", "a: post it as drafted on acme/widget#5 today", "acme/widget#5"),
    "not-their-words": (False, "decision", "fleet", {"type": "decisions-log", "ref": "Q7003", "asker": "parser-lane"},
                        "Close the old draft?", "Settled by the standing rule on drafts for acme/widget#6, closed.",
                        "acme/widget#6"),
    "prompt-work": (False, "done", "fleet", {"type": "route-done", "ref": "prompt-lane@1"},
                    "Which prompt wording scored best on the loan set?",
                    "The short wording won 8 of 10 on acme/widget#8 and is now the default.", "prompts"),
}


class Base(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.old = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE")}
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_ROLE", None)
        self.addCleanup(self._down)

    def _down(self):
        for k, v in self.old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.state, ignore_errors=True)

    def add(self, name, by="manual", **kw):
        _t, kind, origin, src, title, quote, topic = ROWS[name]
        return fl.add_item(kind, origin, quote, dict(src), title=title, topic=topic, by=by, now=T0, keep=True, **kw)["lid"]

    def add_all(self):
        return {n: self.add(n) for n in ROWS}

    def carded(self):
        return {c["lid"] for c in fl._cards() if not c.get("retired")}

    def taught(self):
        return {fl.skey(r) for r in fl.items() if fl.is_taught(r)}

    def cli(self, *argv, **env):
        p = subprocess.run([FLEARN] + list(argv), env=dict(os.environ, **env), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        return p.returncode, p.stdout, p.stderr

    def config(self, d):
        os.makedirs(fl.learn_dir(), exist_ok=True)
        with open(os.path.join(fl.learn_dir(), "learn.json"), "w") as f:
            json.dump(d, f)

    def write(self, rel, rows):
        with open(os.path.join(self.state, rel), "w") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))


class Rule(Base):
    def test_each_kind_of_row(self):
        for n, lid in self.add_all().items():
            with self.subTest(n):
                self.assertEqual(fl.is_taught(fl.item(lid)), ROWS[n][0], fl.teachable(fl.item(lid)))

    def test_untaught_rows_make_no_card_and_no_lesson_but_stay_searchable(self):
        lids = self.add_all()
        fl.make_cards(T0)
        want = {lids[n] for n in ROWS if ROWS[n][0]}
        self.assertEqual(self.carded(), want)
        self.assertEqual({r["lid"] for r in les.unseen_rows()}, want)
        self.assertEqual({l for d in les.lessons() for l in d["lids"]}, want)
        got = les.digest(since="2026-02-01T00:00:00Z", out=io.StringIO(), now=T0 + DAY)
        self.assertEqual(set(got["marked"]), want)
        rc, out, _ = self.cli("list")
        self.assertEqual(rc, 0)
        for n, lid in lids.items():
            self.assertIn(lid + " ", out, n)

    def test_a_curated_answer_teaches_a_row(self):
        lid = self.add("feed")
        fl.curate(lid, answer="retries twice")
        self.assertTrue(fl.is_taught(fl.item(lid)))

    def test_a_lane_log_is_history_until_the_lane_says_teach(self):
        p = os.path.join(self.state, "shed.goal.json")
        g = {"goal": "paint the shed", "done": ["Ran 42 checks on acme/widget#9 and all of them passed."]}
        for want, extra in ((False, {}), (True, {"learn": "teach"})):
            with open(p, "w") as f:
                json.dump(dict(g, **extra), f)
            lid, = fl.sync_goal(p, "shed-%s" % want, now=T0)
            self.assertEqual(fl.is_taught(fl.item(lid)), want)

    def test_the_boxs_own_subjects_come_from_learn_json(self):
        r = fl.add_item("done", "fleet", "The slip is ours until the end of October.",
                        {"type": "route-done", "ref": "marina@1"}, title="Where the sailboat sits", now=T0)
        self.assertFalse(fl.is_taught(r))
        self.config({"teach": {"subjects": ["sailboat"]}})
        self.assertTrue(fl.is_taught(r))

    def test_a_manual_card_and_learn_this_are_always_taught(self):
        self.assertTrue(fl.is_taught(fl.item(self.add("feed", stack="manual"))))
        r = fl.add_item("decision", "fleet", "a", {"type": "decide-learn-this", "ref": "Q7009"}, now=T0)
        self.assertTrue(fl.is_taught(r))


class Pick(Base):
    def test_a_pick_wins_both_ways_and_auto_returns_to_the_rule(self):
        a, b = self.add("agent-howto"), self.add("own-loan")
        self.assertEqual(self.cli("curate", a, "--teach", "explain")[0], 0)
        self.assertEqual(self.cli("curate", b, "--teach", "no")[0], 0)
        self.assertEqual(self.carded(), {a})
        self.assertIn("explain", fl.teachable(fl.item(a))[1])
        for lid in (a, b):
            self.assertEqual(self.cli("curate", lid, "--teach", "auto")[0], 0)
        self.assertEqual(self.carded(), {b})

    def test_a_bad_pick_is_refused(self):
        with self.assertRaises(fl.Refused):
            fl.curate(self.add("feed"), teach="maybe")

    def test_picks_survive_a_rebuild(self):
        a, b = self.add("agent-howto"), self.add("own-loan")
        fl.curate(a, teach="explain")
        fl.curate(b, teach="no")
        fl.rebuild(now=T0 + DAY)
        self.assertEqual(self.taught(), {fl.skey(fl.item(a))})

    def test_add_teach_keeps_its_pick(self):
        rc, out, _ = self.cli("add", "--kind", "done", "--origin", "fleet", "--source", "manual:shed", "--quote",
                              "The shed door opens inward now.", "--teach")
        self.assertEqual(rc, 0, out)
        lid = fl.items()[0]["lid"]
        self.assertEqual(self.carded(), {lid})
        fl.rebuild(now=T0 + DAY)
        self.assertTrue(fl.is_taught(fl.item(lid)))

    def test_add_says_when_a_row_is_kept_as_history(self):
        rc, out, _ = self.cli("add", "--kind", "done", "--origin", "fleet", "--source", "manual:shed", "--quote",
                              "The shed door opens inward now.")
        self.assertEqual(rc, 0)
        self.assertIn("OK added L1", out)
        self.assertIn("history, not taught", out)

    def test_a_changed_answer_keeps_the_pick(self):
        a = self.add("approval")
        fl.curate(a, teach="decide")
        new = fl.supersede(a, "b: hold it on acme/widget#5 for now", ROWS["approval"][3])
        self.assertTrue(fl.is_taught(new))
        fl.rebuild(now=T0 + DAY)


class Heard(Base):
    def heard(self):
        return fl.add_item("decision", "fleet", "we will keep the lake park for the picnic this year",
                           {"type": "decisions-log", "ref": "line:1", "kind": "decided-on-call"}, status="heard",
                           topic="picnic", now=T0)["lid"]

    def test_a_heard_line_waits_in_its_own_list_only(self):
        h, t = self.heard(), self.add("own-loan")
        fl.make_cards(T0)
        self.assertEqual([r["lid"] for r in fl.waiting()], [h])
        self.assertEqual([r["lid"] for r in les.unseen_rows()], [t])
        self.assertEqual(les.digest(since="2026-02-01T00:00:00Z", out=io.StringIO(), now=T0 + DAY)["marked"], [t])
        s = fl.snapshot(T0)["byOrigin"]["fleet"]
        self.assertEqual((s["items"], s["heard"]), (1, 1))
        rc, out, _ = self.cli("waiting")
        self.assertEqual(rc, 0)
        self.assertIn(h + " ", out)
        self.assertNotIn(t + " ", out)

    def test_a_manual_or_picked_heard_line_is_still_not_taught(self):
        h = self.heard()
        fl.curate(h, teach="decide")
        self.assertFalse(fl.is_taught(fl.item(h)))
        fl.make_cards(T0)
        self.assertEqual(self.carded(), set())

    def test_a_confirmed_line_follows_the_rule(self):
        h = self.heard()
        fl.confirm(h, {"type": "decisions-log", "ref": "Q7010"}, "yes, the lake park", now=T0)
        self.assertEqual(fl.waiting(), [])
        self.assertTrue(fl.is_taught(fl.item(h)))


class Sort(Base):
    def old_ledger(self):
        """A ledger as the old rule left it: every row has a live card, one untaught card has a review."""
        lids = self.add_all()
        for lid in lids.values():
            fl.curate(lid, teach="explain")
        fl.make_cards(T0)
        for lid in lids.values():
            fl.curate(lid, teach="auto")
        return lids

    def files(self):
        out = {}
        for n in sorted(os.listdir(fl.learn_dir())):
            p = os.path.join(fl.learn_dir(), n)
            if os.path.isfile(p) and not n.endswith(".lock") and n != ".lock":
                with open(p, "rb") as f:
                    out[n] = f.read()
        return out

    def test_the_dry_run_writes_nothing_and_names_what_would_move(self):
        lids = self.old_ledger()
        before = self.files()
        rc, out, err = self.cli("sort", "--json")
        self.assertEqual(rc, 0, err)
        plan = json.loads(out)
        self.assertEqual(self.files(), before)
        self.assertFalse(plan["applied"])
        self.assertEqual(set(plan["leave"]), {lids[n] for n in ROWS if not ROWS[n][0]})
        self.assertEqual(plan["taught"], sum(v[0] for v in ROWS.values()))
        self.assertEqual(plan["history"], sum(not v[0] for v in ROWS.values()))
        rc, out, _ = self.cli("sort")
        self.assertIn("dry run", out)
        self.assertEqual(self.files(), before)

    def test_apply_moves_rows_out_and_keeps_every_result(self):
        lids = self.old_ledger()
        fl.set_stack([lids["push"]], "manual")
        gone = next(c for c in fl._cards() if c["lid"] == lids["agent-howto"] and c["format"] == "recall")
        fl.mark_seen([lids["agent-howto"], lids["own-loan"]], via="lesson", now=T0)
        fl.review(gone["cid"], "pass --stream", rating="good", now=T0 + 2 * DAY)
        sched = fl.card(gone["cid"])["sched"]
        kept = {n: b for n, b in self.files().items() if n in ("reviews.jsonl", "seen.jsonl", "manual.jsonl")}
        self.assertEqual(len(kept), 3)
        rows = {r["lid"] for r in fl.items()}
        rc, out, err = self.cli("sort", "--apply")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.carded(), {lids[n] for n in ROWS if ROWS[n][0]} | {lids["push"]})
        self.assertEqual({r["lid"] for r in fl.items()}, rows)
        now = self.files()
        self.assertEqual({n: now[n] for n in kept}, kept)
        self.assertEqual(fl.card(gone["cid"])["sched"], sched)
        # taught again: the same card comes back with its schedule
        fl.curate(lids["agent-howto"], teach="explain")
        fl.make_cards(T0 + 3 * DAY)
        back = fl.card(gone["cid"])
        self.assertFalse(back.get("retired"))
        self.assertEqual(back["sched"], sched)

    def test_another_role_cannot_apply(self):
        self.old_ledger()
        before = self.files()
        rc, _out, _err = self.cli("sort", "--apply", FLEET_ROLE="worker")
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.files(), before)


class SameAfter(Base):
    def test_a_rebuild_and_a_sync_teach_the_same_rows(self):
        self.write("decisions-log.jsonl", [
            {"id": "Q7001", "asker": "picnic-lane", "verbatim": "keep the lake park, the hill one has no shade"},
            {"id": "Q7002", "asker": "parser-lane", "verbatim": "a: post it as drafted on acme/widget#5 today"},
            {"kind": "decided-on-call", "asker": "Sam", "verbatim": "we will ship acme/widget#5 on Friday after lunch"}])
        os.makedirs(os.path.join(self.state, "watch"))
        self.write("watch/events.jsonl", [
            {"eid": "ev9", "origin": "outside", "kind": "fyi", "type": "pr.merged", "score": 5, "source": "acme",
             "sourceKind": "github", "ref": "acme/widget#9", "title": "Pay the loan early?",
             "quote": "acme/widget#9 merged: an early payment button."}])
        fl.sync(now=T0)
        self.add_all()
        fl.make_cards(T0)
        first, cards = self.taught(), self.carded()
        self.assertEqual(len(fl.waiting()), 1)
        self.assertTrue(first)
        fl.sync(now=T0 + DAY)
        self.assertEqual((self.taught(), self.carded()), (first, cards))
        fl.rebuild(now=T0 + 2 * DAY)
        self.assertEqual((self.taught(), self.carded()), (first, cards))
        self.assertEqual(len(fl.waiting()), 1)


class Counts(Base):
    def test_counts_are_of_taught_rows_with_history_apart(self):
        self.add_all()
        s = fl.snapshot(T0)
        yes = sum(v[0] for v in ROWS.values())
        self.assertEqual(s["byOrigin"]["fleet"]["items"], yes)
        self.assertEqual(s["byOrigin"]["outside"]["items"], 0)
        self.assertEqual(s["byOrigin"]["fleet"]["history"] + s["byOrigin"]["outside"]["history"], len(ROWS) - yes)
        self.assertEqual(sum(t["items"] for t in s["topics"]), yes)


if __name__ == "__main__":
    unittest.main()
