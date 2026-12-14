"""Issue #708: the info pane's outbox card (view 3) wraps a draft's long lines to the pane's width by default, at
spaces, with links kept whole where they fit; `w` switches to cut lines and back; scrolling and the rule's a-b/n
counter count wrapped rows; the other views are unchanged.

Mock data only: the card comes from a stand-in runner (no `fleet outbox preview`), the frame is drawn in process,
nothing reads tmux, the host's home or fleet state.

Run: python3 -m unittest test/test_info_outbox_card_wrap.py
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
TEST = os.path.dirname(os.path.abspath(__file__))
for p in (LIB, TEST):
    if p not in sys.path:
        sys.path.insert(0, p)

from test_info_pieces import Base, Stub  # noqa: E402

LINK = "[the retry change](https://example.com/org/repo/pull/12345)"
PARA = ("Thanks for the review, I moved the retry into the worker so the queue drains on its own and added a test "
        "for the empty batch case, see %s and the notes in the ticket. The old path stays behind the switch until "
        "the next release, then it goes." % LINK)


def card_text(body):
    return "\n".join(["Send this one? (send N sends it once)", "App: teams", "To: room", "--- text, %d lines ---"
                      % len(body)] + body + ["--- end of text ---", "To send exactly this, type send 1.",
                                             "Send card: 1 d1 0123abcd"])


class CardWrap(Base):
    def setUp(self):
        super().setUp()
        import fleet_info_views as V
        self.V = V
        self.body = [PARA, "", "- " + "y" * 30 + " a list item that is long enough to wrap over the edge of the pane",
                     "short line"]
        self.out = lambda args: (0, card_text(self.body), "")
        self.ob = V.OutboxView(runner=lambda args: self.out(args), tmux=lambda *a: None, notify=lambda t, k: True)
        self.views = [Stub("lanes", ["l%d" % i for i in range(30)]), Stub("calls", ["Q1", "Q2"]), self.ob,
                      Stub("desks", ["ROUTE"]), V.UsageView()]
        self.h = {"h1Out": 42000, "h24Out": 1300000, "week": {"claude": 44}, "calls": 2, "outbox": 1, "waits": 1,
                  "desksBusy": 1, "desks": 5}
        self.m = {"outbox": [{"id": "d1", "channel": "teams", "target": "room", "state": "verified",
                              "status": "waiting", "number": 1, "age": 60, "text": ["hi"], "trail": []}],
                  "usage": V.usage_model(0, on=[])}
        self.st = V.new_state(self.views)
        self.g = None  # the no-glyph fallback; test_the_panes_glyphs draws with the real pane's set

    def frame(self, width=80, rows=40):
        return self.V.screen(self.m, width, rows, self.st, self.views, self.h, on=None, g=self.g)

    def key(self, token):
        self.V.apply(token, self.st, self.m, self.views)

    def open_card(self, width=80, rows=40):
        self.key("3")
        self.frame(width, rows)
        self.key("down")
        self.key("enter")
        self.assertTrue(self.st["ob"]["card"], self.st["ob"]["msg"])
        return self.frame(width, rows)

    def card_rows(self, out):
        """The card's rows on screen: between the view bar and the rule."""
        bar = next(i for i, x in enumerate(out) if x.startswith("1 ") and "[3 outbox]" in x)  # found, not counted (#730)
        rule = next(i for i, x in enumerate(out) if i > bar and (x.startswith("--") or x.startswith("----")))
        return out[bar + 1:rule], out[rule]

    def test_long_lines_wrap_by_default(self):
        out = self.open_card()
        rows, rule = self.card_rows(out)
        shown = [r for r in rows if r.strip()]
        self.assertFalse([r for r in shown if r.endswith(">") or r.endswith("…")], shown)  # nothing cut
        self.assertTrue(all(self.V._width(r) <= 80 for r in out), out)
        words = " ".join(r.strip() for r in shown).split()
        self.assertEqual(" ".join(PARA.split()), " ".join(words[words.index("Thanks"):words.index("goes.") + 1]))
        self.assertTrue(any(LINK in r for r in shown), shown)  # the link fits a row: kept whole
        item = [r for r in shown if "yyyy" in r or "list item" in r or "edge of the pane" in r]
        self.assertTrue(item[0].startswith("  - yyy") and all(r.startswith("    ") for r in item[1:]), item)
        print("PASS wrapped by default: no cut row, every word shown, the link whole, the list item indented")

    def test_w_cuts_and_wraps_again_and_the_key_line_says_which(self):
        out = self.open_card()
        self.assertIn("w cut lines", out[-1])
        wrapped = self.card_rows(out)[0]
        self.key("w")
        out = self.frame()
        self.assertIn("w wrap lines", out[-1])
        self.assertEqual(self.st["ob"]["msg"], "card: long lines cut at the edge")
        cut = self.card_rows(out)[0]
        self.assertTrue(any(r.endswith(">") and len(r) == 80 for r in cut), cut)  # the old cut line
        self.assertEqual(len([r for r in cut if r.strip()]), len([x for x in card_text(self.body).splitlines() if x]))
        self.key("w")
        out = self.frame()
        self.assertIn("w cut lines", out[-1])
        self.assertEqual(self.card_rows(out)[0], wrapped)
        self.assertIn("  w", "\n".join(self.ob.legend(80)))
        print("PASS w: cut lines, then wrapped again; key line and footer say which")

    def test_scroll_and_counter_count_wrapped_rows(self):
        self.body = [PARA] * 8
        out = self.open_card(rows=24)
        list_rows = self.V.split(24, 3, 2)[0]
        total = len(self.ob.card_rows(self.st["ob"], 80))
        self.assertGreater(total, len(card_text(self.body).splitlines()))
        rows, rule = self.card_rows(out)
        self.assertTrue(rule.endswith(" 1-%d/%d " % (list_rows, total)), rule)
        self.key("down")
        self.assertTrue(self.card_rows(self.frame(rows=24))[1].endswith(" 2-%d/%d " % (list_rows + 1, total)))
        self.key("end")
        rows, rule = self.card_rows(self.frame(rows=24))
        self.assertTrue(rule.endswith(" %d-%d/%d " % (total - list_rows + 1, total, total)), rule)
        self.assertEqual(rows[-1].strip(), "Send card: 1 d1 0123abcd")
        # w keeps the top row's line at the top: the last text line's first row, cut, is that line itself
        top_line = self.st["ob"]["rows"][self.st["top"]["outbox"]]
        self.key("w")
        rows, rule = self.card_rows(self.frame(rows=24))
        n = len(card_text(self.body).splitlines())
        self.assertEqual(self.st["top"]["outbox"], min(top_line, n - list_rows))
        self.assertTrue(rule.endswith("/%d " % n), rule)
        print("PASS scroll and counter: j and G move by wrapped rows, a-b/n counts them, w keeps the top line")

    def test_narrow_pane_and_wide_characters(self):
        self.body = ["漢字" * 40, PARA, "x" * 100]
        out = self.open_card(width=30, rows=80)
        rows, _ = self.card_rows(out)
        self.assertTrue(all(self.V._width(r) <= 30 for r in out), [(self.V._width(r), r) for r in out])
        self.assertFalse([r for r in rows if r.endswith(">")], rows)
        wide = [r for r in rows if "漢" in r]
        self.assertEqual("".join(r.strip() for r in wide), "漢字" * 40)
        self.assertTrue(all(self.V._width(r) == 30 for r in wide[:-1]), wide)  # 14 pairs of 2 columns, plus "  "
        self.assertEqual("".join(r.strip() for r in rows if "xxx" in r), "x" * 100)
        print("PASS narrow pane: rows fit 30 columns, wide characters count two, a long word breaks by columns")

    def test_the_panes_glyphs(self):
        """The real pane draws with the burn pane's glyphs (lib/fleet_info_views.py UI.screen, g=g or self.g), so its
        cut counts display width and ends in the ellipsis: wrapped rows fit and end in none, cut rows end in one."""
        import fleet_burn_pane as bp
        self.g = bp.UNICODE
        self.body = ["\u6f22\u5b57" * 40, PARA]
        rows, _ = self.card_rows(self.open_card(width=30, rows=80))
        self.assertTrue(all(bp.width_of(r) <= 30 for r in rows), rows)
        self.assertFalse([r for r in rows if r.endswith("\u2026") or r.endswith(">")], rows)
        self.key("w")
        rows, _ = self.card_rows(self.frame(width=30, rows=80))
        cut = [r for r in rows if r.endswith("\u2026")]
        long = [ln for ln in card_text(self.body).splitlines() if bp.width_of("  " + ln) > 30]
        self.assertEqual(len(cut), len(long), rows)  # one cut row per line wider than the pane, none more
        self.assertTrue(any(r.startswith("  \u6f22\u5b57") for r in cut) and any("Thanks" in r for r in cut), cut)
        self.assertTrue(all(bp.width_of(r) <= 30 for r in rows), rows)
        print("PASS the pane's glyphs: wrapped rows fit 30 columns with no ellipsis; w cuts them with one")

    def test_wrap_function(self):
        w = self.V.wrap
        self.assertEqual(w("short", 40), ["short"])
        self.assertEqual(w("", 40), [""])
        self.assertEqual(w("a\tb", 40), ["a       b"])
        self.assertEqual(w("one two three four", 9), ["one two", "three", "four"])
        self.assertEqual(w("see (%s). ok" % LINK, len("(%s)." % LINK)), ["see", "(%s)." % LINK, "ok"])
        self.assertEqual(w("  1. alpha beta gamma", 14), ["  1. alpha", "     beta", "     gamma"])
        print("PASS wrap(): spaces, tabs, links with their punctuation, list indents")

    def test_other_views_unchanged(self):
        def every_view():
            shots = {}
            for key in ("1", "2", "4", "5"):
                self.key(key)
                shots[key] = self.frame()
                self.key("legend")
                shots[key + "?"] = self.frame()
                self.key("legend")
            return shots
        before = every_view()
        self.open_card()
        self.key("w")
        self.assertEqual(every_view(), before)
        print("PASS other views: lanes, calls, desks, usage and their legends draw the same with a card open and cut")


if __name__ == "__main__":
    unittest.main()
