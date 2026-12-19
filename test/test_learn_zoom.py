#!/usr/bin/env python3
"""test_learn_zoom.py: the one-page brief by subject, the weekly look, replaced rows and the daily cap (issue #394).

The failure case: the ledger says a garden app's pump is untested, a later row says it was tried and works, and a
call line says "let's move it to the cloud". The page must say the pump works, not that it is untested, and must
never show the move as decided.
Every test runs in its own mktemp -d FLEET_STATE. Made-up text only (the repo is public).
Run: python3 -m unittest test/test_learn_zoom.py -v
"""
import datetime
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "test")]
FLEARN = os.path.join(ROOT, "bin", "fleet-learn")

import drop_lane_env  # noqa: E402,F401  (first: a lane's FLEET_NAME makes the human-only verbs refuse)
import fleet_learn as fl  # noqa: E402
import fleet_learn_lesson as les  # noqa: E402
import fleet_learn_zoom as zoom  # noqa: E402

NOW = datetime.datetime(2026, 2, 20, 18, tzinfo=datetime.timezone.utc)


def day(n, h=12):
    return datetime.datetime(2026, 2, n, h, tzinfo=datetime.timezone.utc)


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learnzoom-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        self._env = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE", "FLEET_LEARN_NOW", "TZ")}
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_ROLE", None)
        os.environ["FLEET_LEARN_NOW"] = "2026-02-20T18:00:00Z"
        self.cfg({})

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp)

    def cfg(self, d):
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump(d, f)

    def add(self, quote, lane="garden-pump", kind="done", at=None, **kw):
        kw.setdefault("source", {"type": "route-done", "ref": "%s@2026-02" % lane})
        kw.setdefault("origin", "fleet")
        kw.setdefault("title", "What about %s?" % lane)
        kw.setdefault("teach", None if kw.get("status") == "heard" else "explain")  # a plain row is history (#396)
        return fl.add_item(kind, kw.pop("origin"), quote, kw.pop("source"), now=at or day(18), keep=True, **kw)

    def garden(self):
        self.old = self.add("The watering part is on main. A real pump is untested.", at=day(15))
        self.new = self.add("The real pump was tried and it works.", lane="garden-trial", at=day(18))
        self.heard = self.add("Let's move the garden app to the cloud host.", kind="decision", status="heard",
                              tags=["call", "agreed"], topic="garden-cloud", at=day(19),
                              source={"type": "manual", "ref": "call-7", "kind": "decided-on-call"})
        zoom.set_subject("Garden app", match=["garden-*"], now=day(19))

    def page(self, **kw):
        return zoom.page(now=kw.pop("now", NOW), **kw)

    def cli(self, *a, **env):
        return subprocess.run([FLEARN] + list(a), env=dict(os.environ, **env), text=True,
                              capture_output=True, timeout=60)

    def lines(self, pg):
        return [(s, sec, ln) for s in pg["subjects"] for sec in zoom.SECTIONS for ln in s[sec]]

    def digest_dir(self):
        out = {}
        for d, _, fs in os.walk(self.state):
            for f in fs:
                p = os.path.join(d, f)
                with open(p, "rb") as fh:
                    out[p] = hashlib.sha1(fh.read()).hexdigest()
        return out


class Page(Tmp):
    def test_failure_case(self):
        self.garden()
        zoom.replace(self.old["lid"], self.new["lid"], now=day(19))
        s = self.page(subject="garden app")["subjects"][0]
        self.assertEqual(s["subject"], "Garden app")
        text = json.dumps([s[k] for k in ("about", "stands", "decided", "open")])
        self.assertIn("it works", text)
        self.assertNotIn("untested", text)
        self.assertNotIn("cloud host", text)
        self.assertEqual([h["lid"] for h in s["heard"]], [self.heard["lid"]])

    def test_open_line_is_the_sentence_that_is_open(self):
        self.garden()
        s = self.page()["subjects"][0]
        self.assertEqual([(o["lid"], o["text"]) for o in s["open"]], [(self.old["lid"], "A real pump is untested.")])

    def test_state_is_the_fact_not_the_quiz_question(self):
        self.garden()
        s = self.page()["subjects"][0]
        self.assertEqual(s["stands"][0]["text"], "The real pump was tried and it works.")

    def test_every_line_is_words_of_its_row(self):
        self.garden()
        self.add("Q: hose length? A: a, ten metres because the beds are far.", kind="decision", at=day(17),
                 title="Hose length", lane="garden-hose")
        zoom.set_subject("Garden app", about_row=self.new["lid"], now=day(19))
        got = self.lines(self.page(subject="garden app"))
        self.assertTrue({"about", "stands", "decided", "open", "heard"} <= {sec for _s, sec, _l in got})
        for _s, sec, ln in got:
            r = fl.item(ln["lid"])
            self.assertIsNotNone(fl.ground(ln["text"].rstrip("."), r["quote"], False), (sec, ln))
            self.assertEqual((ln["origin"], ln["source"]), (r["origin"], les._src(r["source"])))
            self.assertTrue(ln["at"])

    def test_heard_is_never_decided_whatever_its_kind_or_tags(self):
        for kind in ("decision", "done", "change"):
            self.add("We agreed the shed is still not painted, kind %s." % kind, kind=kind, status="heard",
                     tags=["call", "agreed"], lane="shed-%s" % kind)
        zoom.set_subject("Shed", match=["shed-*"])
        s = self.page(subject="shed")["subjects"][0]
        self.assertEqual([s[k] for k in ("stands", "decided", "open")], [[], [], []])
        self.assertEqual(len(s["heard"]), 3)
        self.assertIn("heard, not decided", zoom.render(self.page(subject="shed")))
        self.assertNotIn("still not painted", zoom.render(self.page()))

    def test_decision_why_only_when_the_source_says_why(self):
        self.add("Cedar for the beds because it lasts outside.", kind="decision", lane="garden-wood", title="Wood")
        self.add("Two beds, not three.", kind="decision", lane="garden-beds", title="Beds")
        zoom.set_subject("Garden app", match=["garden-*"])
        d = {x["text"]: x["why"] for x in self.page(subject="garden app")["subjects"][0]["decided"]}
        self.assertEqual(d["Cedar for the beds because it lasts outside."], "because it lasts outside")
        self.assertEqual(d["Two beds, not three."], "")

    def test_lines_read_as_sentences(self):
        """A quiz answer fragment, a goal file's JSON and a cut before the open part are not lines for a human."""
        a = self.add("The pump was swapped for the quiet one.", lane="garden-a", at=day(11))
        fl.curate(a["lid"], answer="the quiet one")
        self.add('{"at": "2026-02-12T09:00:00Z", "evidence": ["The hose timer runs every morning.", "x"]}',
                 lane="garden-b", at=day(12))
        self.add("The fence is up %s; the gate lock is still not fitted (since May)." % ("along the long side " * 12),
                 lane="garden-c", at=day(13))
        zoom.set_subject("Garden app", match=["garden-*"])
        s = self.page(subject="garden app")["subjects"][0]
        got = [x["text"] for x in s["stands"]]
        self.assertIn("The pump was swapped for the quiet one.", got)
        self.assertIn("The hose timer runs every morning.", got)
        self.assertEqual([x["text"] for x in s["open"]], ["the gate lock is still not fitted (since May)."])

    def test_an_open_word_far_into_a_line_is_never_cut_off(self):
        self.add("The shed %s is untested in rain." % ("with its new roof " * 20), lane="shed-a")
        zoom.set_subject("Shed", match=["shed-*"])
        o = self.page()["subjects"][0]["open"][0]
        self.assertIn("untested", o["text"])
        self.assertIsNotNone(fl.ground(o["text"].rstrip("."), fl.item(o["lid"])["quote"], False))

    def test_an_open_word_inside_a_name_is_not_open(self):
        self.add("The old hinge is filed under blocked-open. The gate is blocked.", lane="shed-a")
        zoom.set_subject("Shed", match=["shed-*"])
        self.assertEqual([x["text"] for x in self.page()["subjects"][0]["open"]], ["The gate is blocked."])

    def test_not_done_yet_is_open(self):
        self.add("The first form is sent; the second form is written, not submitted yet.", lane="shed-a")
        self.add("The card is active (plastic still to arrive).", lane="shed-b")
        self.add("The old key: Sam removes it, not confirmed done yet.", lane="shed-c", at=day(17))
        zoom.set_subject("Shed", match=["shed-*"])
        s = self.page(subject="shed")["subjects"][0]
        self.assertEqual({x["text"] for x in s["open"]}, {"The old key: Sam removes it, not confirmed done yet.",
                                                          "the second form is written, not submitted yet.",
                                                          "The card is active (plastic still to arrive)."})
        self.assertEqual([x["text"] for x in s["stands"]], ["The first form is sent"])

    def test_a_long_question_is_short_on_the_page(self):
        self.add("Use the small one.", kind="decision", lane="shed-a", title="Which heater " + "with many words " * 20 + "?")
        zoom.set_subject("Shed", match=["shed-*"])
        ln = [x for x in zoom.render(self.page()).splitlines() if "Use the small one." in x][0]
        self.assertLess(len(ln.split(" [L")[0]), zoom.ASKED_MAX + 40)

    def test_where_it_stands_goes_on_to_how_it_ended(self):
        r = self.add("The form went in with 40 in the box. It was sent back and now says 32.", lane="shed-form")
        long = self.add("The roof is on. %s" % ("Then came a long story about nails " * 12), lane="shed-roof")
        zoom.set_subject("Shed", match=["shed-*"])
        got = {x["lid"]: x["text"] for x in self.page(subject="shed")["subjects"][0]["stands"]}
        self.assertEqual(got[r["lid"]], "The form went in with 40 in the box. It was sent back and now says 32.")
        self.assertEqual(got[long["lid"]], "The roof is on.")

    def test_a_curated_what_is_the_line_when_the_quote_backs_it(self):
        r = self.add("The form went in with 40 in the box. Much later it was sent back and now says 32.", lane="shed-form")
        fl.curate(r["lid"], what="it was sent back and now says 32")
        zoom.set_subject("Shed", match=["shed-*"])
        self.assertEqual(self.page()["subjects"][0]["stands"][0]["text"], "it was sent back and now says 32")

    def test_a_lanes_own_choice_is_not_the_humans(self):
        mine = self.add("Paint it green.", kind="decision", lane="shed-a", at=day(10),
                        source={"type": "decisions-log", "ref": "Q7"}, topic="shed-paint")
        lane = self.add("Keep the brushes in a tin.", kind="decision", lane="shed-a", at=day(12),
                        source={"type": "goal", "ref": "shed-a:decisions[0]"}, topic="shed-paint")
        zoom.set_subject("Shed", match=["shed-*"])
        pg = self.page(subject="shed")
        self.assertEqual([(x["lid"], x["by"]) for x in pg["subjects"][0]["decided"]],
                         [(mine["lid"], "human"), (lane["lid"], "lane")])
        self.assertIn("recorded by a lane: ", [x for x in zoom.render(pg).splitlines() if "brushes" in x][0])
        self.assertNotIn("own choice", [x for x in zoom.render(pg).splitlines() if "green" in x][0])

    def test_a_fragment_shows_what_it_is_about(self):
        self.add("both cut, not yet collected", lane="shed-a", title="Where do the two new shed keys stand?")
        zoom.set_subject("Shed", match=["shed-*"])
        self.assertIn("Where do the two new shed keys stand? both cut, not yet collected", zoom.render(self.page()))

    def test_the_full_page_is_short_and_one_subject_names_its_sources(self):
        for i in range(3):
            self.add("Choice %d was made here." % i, kind="decision", lane="shed-a", at=day(16 + i), topic="shed-%d" % i,
                     source={"type": "decisions-log", "ref": "Q%d" % i})
        zoom.set_subject("Shed", match=["shed-*"])
        pg = self.page()
        self.assertEqual((len(pg["subjects"][0]["decided"]), pg["subjects"][0]["left"]["decided"]), (1, 2))
        self.assertIn("[L3, 2026-02-18]", zoom.render(pg))
        self.assertIn("[L3, fleet, decisions-log:Q2, 2026-02-18]", zoom.render(self.page(subject="shed")))

    def choice(self, quote, n=1, at=None, **kw):
        return self.add(quote, kind="decision", topic="shed-a", at=at, source={"type": "decisions-log", "ref": "Q%d" % n}, **kw)

    def test_the_humans_words_lead_when_they_are_the_decision(self):
        self.choice('b: put the rake on the left hook. Sam\'s words: "hang everything up however you like, tidy beats perfect"',
                    title="How should the tools be stored?")
        zoom.set_subject("Shed", match=["shed-*"])
        short, one = zoom.render(self.page()), zoom.render(self.page(subject="shed"))
        self.assertIn('How should the tools be stored? "hang everything up however you like, tidy beats perfect"', short)
        self.assertNotIn("left hook", short)
        self.assertIn("left hook", one)
        self.assertLess(one.index("tidy beats perfect"), one.index("left hook"))

    def test_a_bare_pick_is_not_the_humans_words(self):
        self.choice('b: put the rake on the left hook. Sam\'s words: "12b 13a - show me those two again please"')
        self.choice('a: sell the old mower. Sam\'s words: "a"', n=2, at=day(17))
        zoom.set_subject("Shed", match=["shed-*"])
        self.assertIn("left hook", zoom.render(self.page()))
        self.assertIn("sell the old mower", zoom.render(self.page(subject="shed")))

    def test_a_decision_that_goes_on_says_so(self):
        self.choice("Sell the mower. %sKeep the rake." % ("Ask the neighbour about the price of it first. " * 9))
        self.choice("Keep the bench.", n=2, at=day(17))
        zoom.set_subject("Shed", match=["shed-*"])
        d = self.page(subject="shed")["subjects"][0]["decided"]
        self.assertEqual([x["cut"] for x in d], [True, False])
        out = zoom.render(self.page(subject="shed"))
        self.assertIn("first... [L", out)
        self.assertNotIn("....", out)

    def test_commits_requirement_ids_and_loose_brackets_are_not_in_a_line(self):
        self.add("the lamp half went in at 1a2b3c4 and 5d6e7f8 (dimmer, timer; NFR-91.2 proven by tests). Bill 1234567 is paid.",
                 lane="shed-a", at=day(12))
        self.add("The door is in (FR-92.1 proven; FR-92.3 still needs a lock on the outside).", lane="shed-b", at=day(11),
                 title="Shed: how is the door?")
        self.add("The shelf is up (FR-93.1, on main at 9a8b7c6). See AB-12 (Q77).", lane="shed-c", at=day(10))
        zoom.set_subject("Shed", match=["shed-*"])
        pg = self.page(subject="shed")
        s = pg["subjects"][0]
        self.assertEqual([x["text"] for x in s["stands"]],
                         ["the lamp half went in (dimmer, timer). Bill 1234567 is paid.", "The door is in",
                          "The shelf is up. See AB-12."])
        self.assertEqual([x["text"] for x in s["open"]], ["still needs a lock on the outside."])
        self.assertIn("- still needs a lock on the outside.", zoom.render(pg))

    def test_a_subject_that_does_not_fit_keeps_its_risk(self):
        for i in range(5):
            self.choice("Big choice %d %s." % (i, "with many words " * 25), n=i, at=day(19), tags=["big%02d-a" % i])
            zoom.set_subject("Big %02d" % i, match=["big%02d-a" % i])
        self.add("The cat door is %s. The lock is untested." % ("in with many words " * 10).strip(), lane="cat-a", at=day(18))
        zoom.set_subject("Cat", match=["cat-*"])
        old, zoom.PAGE_WORDS = zoom.PAGE_WORDS, 0
        try:
            full = len("\n".join(zoom._block(self.page(subject="cat")["subjects"][0], {"one": False})).split())
            zoom.PAGE_WORDS = 10000
            bigs = self.page()
            used = len(zoom.render(dict(bigs, subjects=[], quiet=[], quietOther=0, more=[])).split()) + zoom.FOOT_WORDS
            used += sum(len("\n".join(zoom._block(x, bigs)).split()) for x in bigs["subjects"] if x["subject"] != "Cat")
            zoom.PAGE_WORDS = used + full - 1
            pg = self.page()
        finally:
            zoom.PAGE_WORDS = old
        cat = [x for x in pg["subjects"] if x["subject"] == "Cat"]
        self.assertEqual([x["text"] for x in cat[0]["open"]] if cat else None, ["The lock is untested."])
        self.assertEqual(cat[0]["stands"], [])
        self.assertNotIn("Cat", pg["more"])

    def test_a_history_row_is_not_on_the_page_and_a_heard_one_is_only_heard(self):
        self.garden()
        self.add("The hose label was printed twice.", lane="garden-label", teach=None)
        for kw in ({}, {"subject": "garden app"}):
            self.assertNotIn("hose label", json.dumps(self.page(**kw)))
        one = self.page(subject="garden app")["subjects"][0]
        self.assertEqual([x["lid"] for x in one["heard"]], [self.heard["lid"]])

    def test_an_open_line_that_reads_alone_has_no_question(self):
        self.add("The gate opens by itself. Not tried in the rain.", lane="shed-a", title="How does the gate open?")
        self.add("The lamp is in. A real storm is untested.", lane="shed-b", title="Where is the lamp?")
        self.add("both cut, not yet collected", lane="shed-c", title="Where are the keys?")
        zoom.set_subject("Shed", match=["shed-*"])
        out = zoom.render(self.page(subject="shed"))
        self.assertIn("- Not tried in the rain.", out)
        self.assertIn("- A real storm is untested.", out)
        self.assertIn("Where are the keys? both cut, not yet collected", out)

    def test_a_port_keeps_its_space(self):
        self.add("The shed camera answers on :8123 again.", lane="shed-a")
        zoom.set_subject("Shed", match=["shed-*"])
        self.assertEqual(self.page()["subjects"][0]["stands"][0]["text"], "The shed camera answers on :8123 again.")

    def test_a_link_keeps_its_commit(self):
        self.add("The hinge fix is at https://example.com/acme/shed/commit/1a2b3c4 for all to see.", lane="shed-a")
        zoom.set_subject("Shed", match=["shed-*"])
        self.assertIn("/commit/1a2b3c4 for all", self.page()["subjects"][0]["stands"][0]["text"])

    def test_a_call_the_desk_settled_is_not_the_humans(self):
        self.choice("a: oil the hinge. An older rule covers it, so it was DECIDE's call.")
        mine = self.choice("b: sell the mower.", n=2, at=day(17))
        zoom.set_subject("Shed", match=["shed-*"])
        self.assertEqual([x["lid"] for x in self.page()["subjects"][0]["decided"]], [mine["lid"]])
        one = self.page(subject="shed")
        self.assertEqual([x["by"] for x in one["subjects"][0]["decided"]], ["human", "desk"])
        self.assertIn("settled by the desk: ", zoom.render(one))

    def test_a_pick_the_answer_already_spells_out_is_not_said_twice(self):
        ln = {"text": "a: sell the mower; keep the rake and the hoe.", "cut": False, "asked": "", "words": "", "why": "",
              "by": "human", "picked": "a: Sell the mower. Keep the rake and the hoe."}
        self.assertNotIn("picked", zoom._text("decided", ln, True))
        self.assertIn("[picked a: Sell", zoom._text("decided", dict(ln, text="12a"), True))

    def test_a_subject_that_does_not_fit_does_not_hide_a_small_one(self):
        for i in range(12):
            self.add("Big %d is done %s." % (i, "with many words " * 14), lane="big%02d-a" % i, at=day(19))
            self.choice("Big choice %d %s." % (i, "with many words " * 20), n=i, at=day(19), tags=["big%02d-a" % i])
            zoom.set_subject("Big %02d" % i, match=["big%02d-a" % i])
        self.add("The cat is fed.", lane="cat-a", at=day(18))
        zoom.set_subject("Cat", match=["cat-*"])
        pg = self.page()
        self.assertTrue(pg["more"])
        self.assertIn("The cat is fed.", zoom.render(pg))
        self.assertLessEqual(len(zoom.render(pg).split()), zoom.PAGE_WORDS)

    def test_bullets_and_not_tried(self):
        self.add("- The lamp is up. Not tried on a real night.", lane="shed-b")
        zoom.set_subject("Shed", match=["shed-*"])
        s = self.page()["subjects"][0]
        self.assertEqual([x["text"] for x in s["stands"]], ["The lamp is up."])
        self.assertEqual([x["text"] for x in s["open"]], ["Not tried on a real night."])

    def test_an_old_open_line_is_not_a_current_risk(self):
        self.add("The gutter is blocked.", lane="shed-a", at=day(8))
        self.add("The paint is dry.", lane="shed-b", at=day(19))
        zoom.set_subject("Shed", match=["shed-*"])
        self.assertNotIn("gutter", zoom.render(self.page()))
        one = zoom.render(self.page(subject="shed"))
        self.assertIn("The gutter is blocked. (said 12 days ago, may be out of date)", one)

    def test_a_quiet_subject_is_a_name_unless_something_recent_is_open(self):
        self.add("The paint is dry.", lane="shed-a", at=day(19))
        self.add("The pond is full. The pump is untested.", lane="pond-a", at=day(15))
        self.add("The car is washed. The tyre is untested.", lane="car-a", at=day(5))
        for n in ("Shed", "Pond", "Car"):
            zoom.set_subject(n, match=[n.lower() + "-*"])
        pg = self.page()
        self.assertEqual([(x["subject"], len(x["stands"]), len(x["open"])) for x in pg["subjects"]],
                         [("Shed", 1, 0), ("Pond", 0, 1)])
        self.assertIn("Nothing new for you since: Car (2026-02-05)", zoom.render(pg))

    def test_open_calls_come_first_and_name_the_call(self):
        self.garden()
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            for i, st in ((7, "open"), (8, "answered"), (9, "open")):
                f.write(json.dumps({"id": "Q%d" % i, "at": day(18).strftime("%Y-%m-%dT%H:%M:%SZ"), "from": "garden-pump",
                                    "question": "Which pump number %d? There is more to say here." % i, "status": st}) + "\n")
        pg = self.page()
        self.assertEqual([(c["id"], c["text"]) for c in pg["needs"]], [("Q7", "Which pump number 7?"), ("Q9", "Which pump number 9?")])
        out = zoom.render(pg)
        self.assertLess(out.index("Which pump number 7? [Q7, 2026-02-18]"), out.index("Garden app"))
        self.assertNotIn("number 8", out)

    def test_page_writes_nothing_and_any_role_may_read_it(self):
        self.garden()
        before = self.digest_dir()
        for a in (["brief"], ["brief", "--week"], ["brief", "--subject", "garden app"], ["brief", "--json"]):
            p = self.cli(*a, FLEET_ROLE="worker")
            self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.digest_dir(), before)

    def test_unknown_subject_is_refused_with_the_known_names(self):
        self.garden()
        p = self.cli("brief", "--subject", "boat")
        self.assertEqual(p.returncode, 1)
        self.assertIn("Garden app", p.stderr)

    def test_page_is_bounded(self):
        for i in range(30):
            for n in range(4):
                self.add("Thing %d step %d is done. Part %d is untested." % (i, n, n), lane="thing%d-x%d" % (i, n),
                         topic="thing%s" % "abcdefghijklmnopqrstuvwxyzABCD"[i].join("xy") + str(i))
        pg = self.page()
        self.assertEqual(len(pg["subjects"]), zoom.PAGE_SUBJECTS)
        self.assertEqual(len(pg["more"]), 30 - zoom.PAGE_SUBJECTS)

    def test_the_page_is_at_most_600_words(self):
        for i in range(20):
            lane = "thing%02d-a" % i
            for n in range(3):
                self.add("Thing %d step %d is done %s. Part %d is untested %s." % (i, n, "with many words " * 12, n, "in the rain " * 12),
                         lane=lane, at=day(19))
                self.choice("Choice %d is made %s." % (n, "with many words " * 20), n=100 * i + n, at=day(19), tags=[lane])
            zoom.set_subject("Thing %02d" % i, match=[lane])
        pg = self.page()
        self.assertLessEqual(len(zoom.render(pg).split()), 600)
        self.assertEqual({x["subject"] for x in pg["subjects"]} | set(pg["more"]), {"Thing %02d" % i for i in range(20)})



class Subjects(Tmp):
    def test_fallback_repo_then_plain_topic_and_a_bare_number_is_unsorted(self):
        src = {"type": "manual", "ref": "n1"}
        self.add("The widget export keeps its header row.", topic="acme/widget#7", source=src)
        self.add("Rent is paid through June.", topic="rent", source=dict(src, ref="n2"))
        self.add("That one shipped with the fix.", topic="#12", source=dict(src, ref="n3"))
        self.add("That release shipped with the fix.", topic="v1.2.0", source=dict(src, ref="n4"))
        pg = self.page()
        self.assertEqual({s["subject"] for s in pg["subjects"]}, {"acme/widget", "rent"})
        self.assertEqual(pg["unsorted"], 2)

    def test_a_ticket_is_not_a_subject_its_lane_is(self):
        self.add("The timer part is on main.", topic="REQ-05", lane="timer-work")
        self.assertEqual([x["subject"] for x in self.page()["subjects"]], ["timer-work"])

    def test_every_named_subject_is_on_the_page(self):
        n = zoom.PAGE_SUBJECTS + 3
        for i in range(n):
            self.add("Thing %d is in place." % i, lane="named%02d-a" % i)
            zoom.set_subject("Named %02d" % i, match=["named%02d-*" % i])
        self.add("A loose thing is in place.", lane="loose", topic="loose", at=day(19))
        pg = self.page()
        self.assertEqual(len(pg["subjects"]), n)
        self.assertTrue(all(s["mapped"] for s in pg["subjects"]))
        self.assertEqual(pg["more"], ["loose"])

    def test_learn_may_set_a_subject_and_a_worker_may_not(self):
        self.assertEqual(self.cli("subject", "set", "Rent", "--match", "rent*", FLEET_ROLE="learn").returncode, 0)
        self.assertNotEqual(self.cli("subject", "set", "X", "--match", "x*", FLEET_ROLE="worker").returncode, 0)
        self.assertIn("Rent", self.cli("subject", "list").stdout)
        self.assertEqual(self.cli("subject", "remove", "Rent").returncode, 0)
        self.assertNotIn("Rent", self.cli("subject", "list").stdout)

    def test_rebuild_gives_the_same_page(self):
        self.garden()
        zoom.replace(self.old["lid"], self.new["lid"], now=day(19))
        fl.make_cards(now=day(19))
        before = self.page()
        fl.rebuild(now=NOW, source_events={})
        self.assertEqual(self.page()["subjects"], before["subjects"])


class Week(Tmp):
    def test_only_the_last_seven_days_and_quiet_subjects_by_name(self):
        self.garden()
        self.add("Rent is paid through June.", lane="rent-lane", at=day(2))
        zoom.set_subject("Rent", match=["rent-*"])
        pg = self.page(week=True)
        self.assertEqual([s["subject"] for s in pg["subjects"]], ["Garden app"])
        self.assertEqual(pg["quiet"], [{"subject": "Rent", "last": "2026-02-02T12:00:00Z"}])
        self.assertNotIn("Rent is paid", zoom.render(pg))


class Replace(Tmp):
    def live(self, lid):
        return {c["cid"] for c in fl._cards() if c.get("lid") == lid and not c.get("retired")}

    def test_cards_retire_and_undo_brings_back_the_same_cards(self):
        self.garden()
        fl.make_cards(now=day(19))
        before, sched = self.live(self.old["lid"]), {c["cid"]: c["sched"] for c in fl._cards()}
        self.assertTrue(before)
        self.assertEqual(self.cli("replace", self.old["lid"], "--with", self.new["lid"]).returncode, 0)
        self.assertEqual(self.live(self.old["lid"]), set())
        self.assertTrue(self.live(self.new["lid"]))
        self.assertNotIn(self.old["lid"], [r["lid"] for r in les.unseen_rows()])
        self.assertEqual(self.cli("replace", self.old["lid"], "--undo").returncode, 0)
        self.assertEqual(self.live(self.old["lid"]), before)
        self.assertEqual({c["cid"]: c["sched"] for c in fl._cards()}, sched)

    def test_undo_after_a_rebuild_keeps_ids_and_schedules(self):
        self.garden()
        fl.make_cards(now=day(10))
        fl.mark_seen([self.old["lid"]], now=day(11))
        cid = next(c["cid"] for c in fl._cards() if c["lid"] == self.old["lid"] and c["format"] == "recall")
        fl.review(cid, "untested", rating="good", now=day(13))
        before = {c["cid"]: c["sched"] for c in fl._cards() if c["lid"] == self.old["lid"] and not c.get("retired")}
        self.assertEqual(before[cid]["reps"], 1)
        zoom.replace(self.old["lid"], self.new["lid"], now=day(19))
        fl.rebuild(now=NOW, source_events={})
        self.assertFalse(self.live(self.old["lid"]) & set(before))
        zoom.undo_replace(self.old["lid"], now=NOW)
        after = {c["cid"]: c["sched"] for c in fl._cards() if c["lid"] == self.old["lid"] and not c.get("retired")}
        self.assertEqual((set(after), after[cid]), (set(before), before[cid]))

    def test_refusals(self):
        self.garden()
        m = self.add("My own card.", lane="garden-mine", stack="manual")
        for a, b in ((m["lid"], self.new["lid"]), (self.old["lid"], self.old["lid"]),
                     (self.old["lid"], self.heard["lid"])):  # manual; itself; a heard line replaces nothing
            with self.assertRaises(fl.Refused):
                zoom.replace(a, b)
        zoom.replace(self.old["lid"], self.new["lid"])
        with self.assertRaises(fl.Refused):  # a loop would hide both rows
            zoom.replace(self.new["lid"], self.old["lid"])

    def test_a_dropped_replacement_brings_the_old_row_back(self):
        self.garden()
        zoom.replace(self.old["lid"], self.new["lid"])
        fl.drop(self.new["lid"], reason="wrong")
        self.assertIn("untested", json.dumps(self.page()["subjects"][0]["open"]))


class Cap(Tmp):
    def rows(self, n, **kw):
        return [self.add("Fact number %d is true." % i, lane="cap-%d" % i, topic="cap", **kw) for i in range(n)]

    def teach(self, now=NOW, **kw):
        out = io.StringIO()
        return les.lesson("cap", max_rows=50, out=out, now=now, **kw), out.getvalue()

    def test_default_cap_then_wait_then_next_day(self):
        self.rows(12)
        m, text = self.teach()
        self.assertEqual(len(m["marked"]), 5)
        self.assertIn("7 more wait", text)
        m, text = self.teach()
        self.assertEqual(m["marked"], [])
        self.assertIn("daily cap", text)
        m, _ = self.teach(now=NOW + datetime.timedelta(days=1))
        self.assertEqual(len(m["marked"]), 5)

    def test_over_cap_config_and_manual(self):
        self.rows(9)
        self.cfg({"newPerDay": 2})
        self.assertEqual(len(self.teach()[0]["marked"]), 2)
        man = self.add("The human asked for this.", lane="cap-m", topic="cap", stack="manual")
        self.assertEqual(self.teach()[0]["marked"], [man["lid"]])
        self.assertEqual(len(self.teach(over_cap=True)[0]["marked"]), 7)
        for bad in (-1, "5", True, 1.5):
            self.cfg({"newPerDay": bad})
            with self.assertRaises(fl.Refused):
                les.new_per_day()

    def test_digest_holds_the_cap_and_loses_nothing(self):
        self.rows(8)
        out = io.StringIO()
        self.assertEqual(len(les.digest("30d", out=out, now=NOW)["marked"]), 5)
        self.assertIn("3 more wait", out.getvalue())
        self.assertEqual(len(les.unseen_rows("cap")), 3)

    def test_the_web_page_holds_the_cap(self):
        import fleet_learn_serve as srv
        self.rows(9)
        m = srv.lessons_state(NOW, topic="cap")
        self.assertEqual((len(m["lesson"]["lids"]), m["held"]), (5, 4))
        fl.mark_seen(m["lesson"]["lids"], via="page", now=NOW)
        m = srv.lessons_state(NOW, topic="cap")
        self.assertEqual((m["lesson"], m["held"]), (None, 4))
        self.assertEqual(len(srv.lessons_state(NOW + datetime.timedelta(days=1), topic="cap")["lesson"]["lids"]), 4)

    def test_the_web_page_goes_past_held_topics_to_one_the_human_asked_for(self):
        import fleet_learn_serve as srv
        self.rows(9)
        self.teach()
        man = self.add("The human asked for this.", lane="other", topic="asked", stack="manual")
        self.assertEqual(srv.lessons_state(NOW)["lesson"]["lids"], [man["lid"]])

    def test_the_day_is_the_local_day(self):
        import time
        self.rows(12)
        os.environ["TZ"] = "Etc/GMT+8"
        time.tzset()
        try:
            self.teach(now=day(20, 6))   # 22:00 on the 19th, local
            self.assertEqual(len(self.teach(now=day(20, 9))[0]["marked"]), 5)  # 01:00 on the 20th
        finally:
            os.environ.pop("TZ")
            time.tzset()


if __name__ == "__main__":
    unittest.main()
