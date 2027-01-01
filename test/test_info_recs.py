"""Issue #947: the info pane's one-glance view shows RECS above WORKING and WAITING ON YOU: one wrapped impact line per
open call (the rec option's `impact`, else its text marked "(no impact line)"), a `!` on a rec that posts or sends,
"no rec" calls labelled, STALE calls on one line, a Net line, and a Take all line that never holds a rec that posts or
sends. Calls are real decisions.jsonl rows in a mktemp home, read by the pane's own build, so a field the read drops
fails here.

Run: python3 -m unittest test/test_info_recs.py
"""
import os
import re
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(os.path.dirname(HERE), "lib")):
    if p not in sys.path:
        sys.path.insert(0, p)
import test_info_one_glance as tg  # noqa: E402  (its lane row maker)
import test_info_waiting_on_you as tw  # noqa: E402  (its harness; as a module, so its tests don't run here too)

LONG = ("a lane writes the migration for the orders table, runs it against a scratch copy of the data, and "
        "leaves the result in a local branch for you to read before anything moves")


def opt(letter, text, rec=False, **kw):
    return dict({"letter": letter, "text": text, "rec": rec}, **kw)


class Recs(tw.WaitingOnYou):
    def build(self):
        super().build()  # one lane waiting on Q7 (no options: a no-rec call)

    def model(self):
        """The pane's own build, plus one lane at work (the build reads no live process here), so WORKING draws."""
        m = super().model()
        m.setdefault("lanes", []).append(tg.lane("demo-busy", tw.NOW, 4000, h1=1500))
        return m

    def open_call(self, cid, options, ttl="30d", **kw):
        # opened on the real clock: the pane reads STALE from it, not from the fixed NOW the frames are drawn at
        self.call(cid, "demo-asker", "question of " + cid, options=options, ttl=ttl,
                  at=tw.tb.iso(time.time() - 9000), **kw)

    def recs(self, width=100):
        """The lines from RECS to the next blank line, the heading included."""
        out, on = [], False
        for ln in self.simple(width):
            if ln.startswith("RECS"):
                on = True
            elif on and not ln.strip():
                break
            if on:
                out.append(ln)
        return out

    def line_of(self, cid, width=100):
        recs = self.recs(width)
        line = next((ln for ln in recs if cid in ln.split()[:2]), None)
        self.assertIsNotNone(line, "%s has a line under RECS\n%s" % (cid, self.frame(width)))
        return line

    def take_all(self, width=100):
        """The Take all line with its wrapped parts joined."""
        recs = self.recs(width)
        at = next((i for i, ln in enumerate(recs) if ln.startswith("Take all")), None)
        self.assertIsNotNone(at, "\n".join(self.simple(width)))
        return " ".join(ln.strip() for ln in recs[at:])

    def frame(self, width=100):
        return "\n".join(self.simple(width))

    # ---- the control: what base already draws

    def test_control_working_and_waiting_on_you_show(self):
        self.model()
        text = self.frame()
        self.assertIn("WORKING", text)
        self.assertIn("WAITING ON YOU", text)

    # ---- placement

    def test_recs_sits_above_working_and_waiting_on_you(self):
        self.open_call("Q20", [opt("a", "start a lane for the docs", rec=True, impact="a docs lane starts."),
                               opt("b", "hold")])
        self.model()
        lines = self.simple()
        heads = [ln.split()[0] if ln.split() else "" for ln in lines]
        self.assertIn("RECS", heads, "\n".join(lines))
        r = heads.index("RECS")
        self.assertLess(r, next(i for i, ln in enumerate(lines) if ln.startswith("WORKING")))
        self.assertLess(r, next(i for i, ln in enumerate(lines) if ln.startswith("WAITING ON YOU")))

    # ---- one line per call

    def test_the_impact_line_shows_not_the_option_text(self):
        self.open_call("Q21", [opt("a", "go with plan a", rec=True, impact="three new cards appear in the backlog."),
                               opt("b", "hold")])
        self.model()
        text = "\n".join(self.recs())
        self.assertIn("Q21", text)
        self.assertIn("three new cards appear in the backlog.", text)
        self.assertNotIn("go with plan a", text)

    def test_no_impact_falls_back_to_the_rec_text_marked(self):
        self.open_call("Q22", [opt("a", "start a lane for the docs", rec=True), opt("b", "hold")])
        self.model()
        line = " ".join(self.recs())
        self.assertIn("start a lane for the docs", line)
        self.assertIn("(no impact line)", line)

    def test_long_lines_wrap_to_the_width_and_are_never_cut(self):
        self.open_call("Q23", [opt("a", "write it", rec=True, impact=LONG), opt("b", "hold")])
        self.model()
        for width in (100, 60):
            recs = self.recs(width)
            self.assertTrue(all(len(ln) <= width for ln in recs), "%d columns\n%s" % (width, "\n".join(recs)))
            self.assertFalse(any(ln.endswith(">") for ln in recs), "\n".join(recs))
            words = " ".join(" ".join(recs).split())
            self.assertIn(LONG, words, "every word of the impact shows, in order")
            first = recs.index(self.line_of("Q23", width))
            self.assertTrue(recs[first + 1].startswith(" "), "the wrapped part hangs under the text\n" + "\n".join(recs))

    def test_a_call_with_no_rec_is_labelled(self):
        self.open_call("Q24", [opt("a", "red"), opt("b", "blue")])
        self.model()
        line = self.line_of("Q24")
        self.assertIn("no rec", line)
        self.assertNotIn("24", self.take_all().replace("Take all", ""))

    def test_an_irreversible_rec_is_flagged_at_the_start(self):
        self.open_call("Q25", [opt("a", "merge the PR", rec=True, impact="the PR's tests land on the trunk."),
                               opt("b", "hold")])
        self.open_call("Q26", [opt("a", "start a lane", rec=True, impact="a lane starts."), opt("b", "hold")])
        self.model()
        recs = self.recs()
        flagged, plain = self.line_of("Q25"), self.line_of("Q26")
        self.assertTrue(flagged.startswith("! Q25"), "\n".join(recs))
        self.assertFalse(plain.startswith("!"), "\n".join(recs))

    # ---- STALE

    def test_stale_calls_are_grouped_on_one_line(self):
        self.open_call("Q27", [opt("a", "start a lane", rec=True, impact="a lane starts."), opt("b", "hold")], ttl="1h")
        self.open_call("Q28", [opt("a", "start a lane", rec=True, impact="another lane starts."), opt("b", "hold")],
                       ttl="1h")
        self.open_call("Q29", [opt("a", "start a lane", rec=True, impact="a fresh lane starts."), opt("b", "hold")])
        self.model()
        recs = self.recs()
        stale = [ln for ln in recs if ln.startswith("STALE")]
        self.assertEqual(len(stale), 1, "\n".join(recs))
        self.assertIn("Q27", stale[0])
        self.assertIn("Q28", stale[0])
        self.assertIn("nothing happens until their askers refresh them", " ".join(recs))
        self.assertFalse(any(ln.lstrip("! ").startswith(("Q27", "Q28")) for ln in recs), "no own line for a stale call")
        take = self.take_all()
        self.assertIn("29a", take)
        self.assertNotIn("27a", take)
        self.assertNotIn("28a", take)

    # ---- Net and Take all

    def test_net_and_take_all_lines_show(self):
        self.open_call("Q30", [opt("a", "start a lane", rec=True, impact="a lane starts."), opt("b", "hold")])
        self.open_call("Q31", [opt("a", "go", rec=False), opt("b", "file it as a card", rec=True,
                                                              impact="one card appears.")])
        self.model()
        recs = self.recs()
        self.assertTrue(any(ln.startswith("Net:") for ln in recs), "\n".join(recs))
        take = self.take_all()
        self.assertIn("30a", take)
        self.assertIn("31b", take)
        self.assertRegex(take, r"^Take all: 30a 31b\b")

    def test_take_all_never_holds_a_rec_that_posts_or_sends(self):
        # flagged by the asker, by wording alone, and a safe one beside them
        self.open_call("Q40", [opt("a", "go ahead", rec=True, irreversible=True, impact="the reply goes out."),
                               opt("b", "hold")])
        self.open_call("Q41", [opt("a", "send the draft to the reviewer", rec=True), opt("b", "hold")])
        self.open_call("Q42", [opt("a", "post the review comment", rec=True, impact="a comment shows on the PR."),
                               opt("b", "hold")])
        self.open_call("Q43", [opt("a", "start a lane", rec=True, impact="a lane starts."), opt("b", "hold")])
        self.model()
        for width in (100, 46):
            take = self.take_all(width)
            picks = re.findall(r"\b(\d+[a-z])\b", take.split(":", 1)[1].split("(")[0])
            self.assertIn("43a", picks, take)
            for bad in ("40a", "41a", "42a"):
                self.assertNotIn(bad, picks, "%d columns: %s" % (width, take))
        text = " ".join(self.recs())
        for q in ("Q40", "Q41", "Q42"):
            self.assertIn(q, text.split("Take all", 1)[1], "Take all names what it leaves for your own pick")

    def test_take_all_follows_the_cheap_rule(self):
        """Q1330: Take all takes only the calls the kit's own batch would (lc's cheap flag): no unchecked claims, not
        urgent, no option that posts. Each one it leaves out is named for your own pick."""
        self.open_call("Q60", [opt("a", "start a lane", rec=True, impact="a lane starts."), opt("b", "hold")],
                       claims=[{"id": "c1", "text": "only one lane holds the file"}])
        self.open_call("Q61", [opt("a", "start a lane", rec=True, impact="a lane starts."), opt("b", "hold")],
                       urgent=True)
        self.open_call("Q62", [opt("a", "start a lane", rec=True, impact="a lane starts."),
                               opt("b", "merge the PR")])
        self.open_call("Q63", [opt("a", "start a lane", rec=True, impact="a lane starts."), opt("b", "hold")],
                       claims=[{"id": "c1", "text": "only one lane holds the file"}],
                       verified=[{"claim": "c1", "how": "grep", "result": "held"}])
        self.model()
        for width in (100, 46):
            take = self.take_all(width)
            picks = re.findall(r"\b(\d+[a-z])\b", take.split(":", 1)[1].split("(")[0])
            self.assertEqual(picks, ["63a"], "%d columns: %s" % (width, take))
            left = take.split("(", 1)[1] if "(" in take else ""
            for q in ("Q60", "Q61", "Q62"):
                self.assertIn(q, left, "%d columns: %s" % (width, take))
        for q in ("Q60", "Q61"):
            self.assertTrue(self.line_of(q).startswith("  "), "a safe rec held for its claims or urgency has no !")

    def test_an_impact_that_posts_holds_a_mild_worded_rec(self):
        """The option says only "go ahead"; its impact says what goes out. No flag: the impact alone holds it."""
        self.open_call("Q45", [opt("a", "go ahead", rec=True, impact="the reply goes out on the PR thread."),
                               opt("b", "hold")])
        self.open_call("Q46", [opt("a", "yes", rec=True, impact="the PR merges into the trunk."), opt("b", "hold")])
        self.open_call("Q47", [opt("a", "go ahead", rec=True, irreversible=False, impact="the draft is merged into "
                                    "the local notes file."), opt("b", "hold")])
        self.model()
        take = self.take_all().split(":", 1)[1].split("(")[0].split()
        self.assertNotIn("45a", take)
        self.assertNotIn("46a", take)
        self.assertIn("47a", take, "the asker's own irreversible: false still wins")
        self.assertTrue(self.line_of("Q45").startswith("! "))
        self.assertTrue(self.line_of("Q46").startswith("! "))

    def test_an_impact_with_terminal_escapes_draws_plain(self):
        self.open_call("Q48", [opt("a", "start a lane", rec=True, impact="a lane \x1b[31mstarts\x1b[0m\x07 now."),
                               opt("b", "hold")])
        self.model()
        line = self.line_of("Q48")
        self.assertNotIn("\x1b", line)
        self.assertNotIn("\x07", line)
        self.assertIn("a lane starts now.", line)

    def test_no_safe_rec_says_so(self):
        self.open_call("Q44", [opt("a", "send it", rec=True), opt("b", "hold")])
        self.model()
        take = self.take_all()
        self.assertNotIn("44a", take.split("(")[0])
        self.assertIn("nothing", take.split("(")[0])

    def test_take_all_parses_as_picks(self):
        """The line is what the human types: every token is <number><letter> of an open call with that rec."""
        self.open_call("Q50", [opt("a", "start a lane", rec=True, impact="a lane starts."), opt("b", "hold")])
        self.open_call("Q51", [opt("a", "x"), opt("b", "y"), opt("c", "start two lanes", rec=True)])
        self.model()
        take = self.take_all().split(":", 1)[1].split("(")[0].split()
        self.assertEqual(take, ["50a", "51c"])


class RecsFold(Recs):
    def test_a_short_pane_folds_recs_and_keeps_the_totals(self):
        for i in range(60, 80):
            self.open_call("Q%d" % i, [opt("a", "start a lane", rec=True, impact="lane %d starts." % i), opt("b", "hold")])
        self.open_call("Q90", [opt("a", "send it", rec=True), opt("b", "hold")])
        self.model()
        for width in (100, 48):
            lines = [str(ln).rstrip() for ln in self.ui.screen(self.m, width, 30, self.bp.ASCII, self.st)]
            text = "\n".join(lines)
            self.assertEqual(len(lines), 30, text)
            self.assertIn("more recs", text)
            self.assertIn("1h " if width < 64 else "last hour", text, "the totals still show\n" + text)
            self.assertIn("WAITING ON YOU", text)
            take = next(ln for ln in lines if ln.startswith("Take all"))
            self.assertIn("60a", take)
            self.assertNotIn("90a", text.split("Take all", 1)[1].split("(")[0])


for _name in dir(tw.WaitingOnYou):  # its own tests run in their own file, not again here
    if _name.startswith("test") and _name not in Recs.__dict__:
        setattr(Recs, _name, None)
for _name in dir(Recs):  # RecsFold runs only its own case
    if _name.startswith("test") and _name not in RecsFold.__dict__:
        setattr(RecsFold, _name, None)


if __name__ == "__main__":
    unittest.main()
