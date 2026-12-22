"""Issue #1052, the terminal views: every call drawn starts with the shared label, and only a call the human moved to
or opened counts as shown. Frames are drawn from made-up calls that carry each kind of label. The showings run on a
pty with a scratch store: keys are pressed, then the record is read. Run: python3 -m unittest
test/test_call_labels_tui.py
"""
import json
import os
import re
import subprocess
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(os.path.dirname(HERE), "lib")):
    if p not in sys.path:
        sys.path.insert(0, p)
import fleet_decisions  # noqa: E402
import test_info_recs as tr  # noqa: E402  (as modules, so their tests don't run here too)
import test_lc_tui as tl  # noqa: E402

tui, TD = tl.tui, tl.TD
SHOWN = "decisions-shown.json"
LONG = "you answered \"%s\" on Dec 3, and the asker asks again because the branch moved" % ("keep the alias " * 12).strip()


def label(kind, name, line=None, short=None):
    return {"kind": kind, "label": name, "short": short or name, "line": line}


# as the shared function makes them, one of each kind
KINDS = {"Q1": label("back", "BACK", LONG, "BACK"),
         "Q2": label("changed", "CHANGED (3rd version)", "changed since you saw version 2: option b", "CHANGED (3rd version)"),
         "Q3": label("seen", "SEEN BEFORE", "shown 2 times, last on Dec 4, not answered yet"),
         "Q4": label("follow-up", "FOLLOW-UP to Q901", "you answered Q901 with a on Dec 2"),
         "Q5": label("unknown", "OPEN SINCE Dec 1", "opened before showings were counted"),
         "Q6": label("new", "NEW", "first time you see this call")}
NASTY = {"kind": "back", "label": "BACK\x1b[31m", "short": "BACK\x1b[31m", "line": "you said \x1b]0;owned\x07 \u202ered"}


def calls(**labels):
    out = []
    for cid, lab in sorted(dict(KINDS, **labels).items()):
        c = tl.call(cid, "Pick the colour of the %s widget for the settings page?" % cid,
                    [("a", "mint", "hard to read"), ("b", "slate", None)], stale=cid == "Q3")
        out.append(dict(c, callLabel=lab) if lab else c)
    return out


def model(**labels):
    cs = calls(**labels)
    return tl.model({"calls": cs, "closedOnDesk": [], "groups": [
        {"id": "pr:acme/widget#12", "title": "acme/widget#12", "askers": ["widget-pr12"], "calls": cs,
         "batch": None, "batchExpands": None}]})


def flat(lines):
    return re.sub(r"\s+", " ", " ".join(str(ln) for ln in lines))


class TestLcFrame(unittest.TestCase):
    """fleet decisions lc --tui; the info pane's calls view (key 2) draws with the same functions."""

    def test_wide_each_call_has_its_label_right_after_the_id(self):
        rows = {ln.split()[0]: str(ln) for ln in tui.list_lines(model(), 120)[1:]}
        for cid, lab in KINDS.items():
            with self.subTest(kind=lab["kind"]):
                self.assertTrue(rows[cid].startswith("  %s  %s  " % (cid, lab["short"])), rows[cid])
        at = {row.index("1h") for row in rows.values()}
        self.assertEqual(len(at), 1, "the ages line up")

    def test_wide_the_colored_spans_still_cover_their_words(self):
        for ln in tui.list_lines(model(), 120)[1:]:
            for a, b, style in ln.spans:
                want = {"stale": "STALE", "rec": "[a]"}.get(style)
                if want:
                    self.assertEqual(ln[a:b], want)

    def test_narrow_the_label_has_its_own_line_above_the_call(self):
        lines = tui.list_lines(model(), 46)
        for cid, lab in KINDS.items():
            with self.subTest(kind=lab["kind"]):
                at = next(i for i, ln in enumerate(lines) if ln.split()[0] == cid)
                self.assertEqual(lines[at - 1], "  " + lab["short"])
                self.assertEqual(lines[at - 1].item, "c:" + cid, "the cursor covers both lines")

    def test_the_selected_call_starts_with_the_label_and_the_whole_line(self):
        for width in (120, 46):
            for cid, lab in KINDS.items():
                with self.subTest(kind=lab["kind"], width=width):
                    text = flat(tui.detail_lines(model(), "c:" + cid, width))
                    self.assertTrue(text.startswith(" %s: %s %s 1h" % (lab["label"], lab["line"], cid)), text)

    def test_a_group_names_each_calls_label(self):
        text = flat(tui.detail_lines(model(), "g:pr:acme/widget#12", 120))
        for cid, lab in KINDS.items():
            self.assertIn("%s %s Pick the colour of the %s" % (cid, lab["short"], cid), text)

    def test_no_line_is_wider_than_the_pane_and_the_cursor_stays_in_sight(self):
        for width in (24, 46, 80, 120):
            for rows in (8, 14, 40):
                m, st = model(), tui.new_state()
                for _ in range(9):
                    lines = tui.screen(m, width, rows, st)
                    self.assertLessEqual(len(lines), rows)
                    self.assertLessEqual(max(tl.cols(ln) for ln in lines), width, (width, lines))
                    self.assertIn(st["sel"], [getattr(ln, "item", None) for ln in lines], (width, rows))
                    tui.apply("j", st, m, tl.Recorder())

    def test_no_escape_reaches_the_terminal(self):
        m = model(Q1=NASTY)
        text = "\n".join(str(ln) for w in (120, 46) for ln in tui.list_lines(m, w) + tui.detail_lines(m, "c:Q1", w))
        self.assertIn("BACK", text)
        self.assertNotRegex(text, "[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e]")

    def test_only_the_humans_own_move_counts_and_once(self):
        """Not the call that is merely selected: a poll may bring a new version of it under the cursor."""
        m, st, got = model(), tui.new_state(), []
        with mock.patch.object(tui.fleet_call_shown, "count_moved", lambda c: got.append(c["id"])):
            st["sel"] = "c:Q2"
            tui.count_moved(st, m)
            self.assertEqual(got, [], "selected, no key")
            tui.apply("down", st, m, tl.Recorder())
            tui.count_moved(st, m)
            tui.count_moved(st, model())
            self.assertEqual(got, ["Q3"], "one key, then a poll")
            st["sel"] = "c:Q6"
            tui.apply("down", st, m, tl.Recorder())
            tui.count_moved(st, m)
            self.assertEqual(got, ["Q3"], "j on the last row moves nowhere")

    def test_a_call_without_a_label_is_drawn_as_before(self):
        """An older `lc --json`, or labels that could not be made."""
        none = model(**{cid: None for cid in KINDS})
        for width in (120, 46):
            self.assertEqual([len(str(ln)) for ln in tui.list_lines(none, width)][1:], [width] * 6)
            self.assertTrue(flat(tui.detail_lines(none, "c:Q1", width)).startswith(" Q1 1h"))


def card(cid, lab):
    return {"id": cid, "from": "lane-b", "ago": "1h ago", "alsoAskedBy": [], "pickVersion": "v-" + cid,
            "question": "Pick the colour?", "options": [{"letter": "a", "text": "mint", "rec": True, "downside": None}],
            "callLabel": lab}


class TestCards(unittest.TestCase):
    """fleet decisions tui (and its popup) and the desk's plain list."""

    def test_the_card_starts_with_the_label_and_its_line(self):
        t = fleet_decisions.Tui(None)
        for cid, lab in KINDS.items():
            with self.subTest(kind=lab["kind"]):
                lines = t.render_card(card(cid, lab), True)
                self.assertTrue(lines[0].startswith("> %s: " % lab["label"]), lines)
                at = next(i for i, ln in enumerate(lines) if ln.startswith("  %s  from lane-b" % cid))
                self.assertEqual(flat(lines[:at]), "> %s: %s" % (lab["label"], lab["line"]))

    def test_a_long_line_wraps_at_the_width_of_the_terminal(self):
        t = fleet_decisions.Tui(None)
        t.width = 50
        lines = t.render_card(card("Q1", KINDS["Q1"]), False)
        at = next(i for i, ln in enumerate(lines) if "from lane-b" in ln)
        self.assertGreater(at, 2)
        self.assertLessEqual(max(map(len, lines[:at])), 50)

    def test_no_escape_reaches_the_terminal(self):
        text = "\n".join(fleet_decisions.Tui(None).render_card(card("Q1", NASTY), True))
        self.assertIn("BACK", text)
        self.assertNotRegex(text, "[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e]")

    def test_a_card_without_a_label_is_drawn_as_before(self):
        self.assertTrue(fleet_decisions.Tui(None).render_card(card("Q1", None), True)[0].startswith("> Q1  from lane-b"))


class TestPanes(tr.Recs):
    """The panes that draw on a timer: RECS, WAITING ON YOU, and the waits of a lane."""

    def label_of(self, cid):
        import fleet_call_labels
        rows = TD.mesh.decisions(path=os.path.join(self.state, "decisions.jsonl"))
        return fleet_call_labels.labels([r for r in rows if r["id"] == cid], rows)[cid]["short"]

    def test_recs_and_waiting_on_you_name_the_label(self):
        self.open_call("Q12", [tr.opt("a", "mint", rec=True, impact="the button turns mint")])
        m = self.model()
        for g in m["callsView"]["groups"]:
            for c in g["calls"]:
                c["callLabel"] = KINDS["Q1"]
        for width in (100, 46):
            self.assertIn("Q12 BACK the button turns mint", flat(self.recs(width)))
        self.assertIn("Q7 %s which color?" % self.label_of("Q7"), flat(self.you()))
        self.assertIn("Q7 %s" % self.label_of("Q7"), flat(self.you(60)))

    def test_a_lanes_waits_name_the_label(self):
        self.model()
        st = self.ui.new_state()
        self.ui.apply("d", st, self.m)
        for _ in range(12):
            text = flat(re.sub("\x1b\\[[0-9;]*m", "", str(ln)) for ln in self.ui.screen(self.m, 120, 60, self.bp.ASCII, st))
            if "waits Q7" in text:
                break
            self.ui.apply("j", st, self.m)
        self.assertIn("waits Q7 %s which color?" % self.label_of("Q7"), text)

    def test_the_lane_view_names_the_label(self):
        self.model()
        import fleet_call_shown
        import fleet_lane_view as lanes
        root = Path(self.state)
        roster = json.loads((root / "roster.json").read_text())
        labels = fleet_call_shown.DeskLabels(root)
        waits = [lanes.goal_details(name, row, root, labels)[2] for name, row in sorted(roster.items())]
        self.assertIn("Q7 %s which color?" % self.label_of("Q7"), waits)
        self.assertEqual(labels.of("another-lane", "Q7"), "", "not that lane's call")

    def test_drawing_on_a_timer_counts_nothing(self):
        self.model()
        self.recs()
        self.you()
        self.assertFalse(os.path.exists(os.path.join(self.state, SHOWN)))


for name in [n for n in dir(tr.Recs) if n.startswith("test")]:  # the parent's own tests run in its file
    setattr(TestPanes, name, None)


INFO_PANE = """
import sys
import fleet_burn_pane as bp
sys.exit(bp.watch_keys(0.5, 100, bp.glyphs(), sys.stdout, sys.stdin.fileno()))
"""


class Showings(tl.PtyMixin, TD.Base):
    """Q1 is lane-b's, Q2 lane-a's. The pane reads the store itself, no stub."""

    def setUp(self):
        super().setUp()
        self.pty_setup()

    def pane_env(self):
        env = super().pane_env()
        env.pop("FLEET_LC_TUI_FLEET", None)
        env.update(PYTHONPATH=os.path.join(TD.ROOT, "lib"), FLEET_INFO_COST_CMD="")
        return env

    def shown(self):
        try:
            with open(os.path.join(self.state, SHOWN), encoding="utf-8") as f:
                return {cid: e["n"] for cid, e in json.load(f)["calls"].items()}
        except FileNotFoundError:
            return {}

    def idle(self, t, secs=2.5):
        """Let the pane poll and redraw for a while."""
        t.until(lambda fs: False, secs)

    def counts(self, t, want, bound=20):
        end = time.time() + bound
        while time.time() < end and self.shown() != want:
            self.idle(t, 0.2)
        self.assertEqual(self.shown(), want)

    def test_lc_tui_counts_the_call_moved_to_and_nothing_else(self):
        t = tl.Pty(self, 100)
        self.wait_for(t, lambda f: tl.rule_name(f), 60)
        self.idle(t)
        self.assertEqual(self.shown(), {}, "opening and polling")
        f = self.goto(t, "Q1")
        self.counts(t, {"Q1": 1})
        self.assertEqual(tl.rule_name(f), "Q1")
        tl.winsize(t.master, 90, 30)
        self.idle(t)
        self.assertEqual(self.shown(), {"Q1": 1}, "a resize and polls draw it again")

    def test_lc_tui_does_not_count_a_call_it_selected_itself(self):
        t = tl.Pty(self, 100)
        self.wait_for(t, lambda f: tl.rule_name(f), 60)
        self.press(t, b"?")
        self.wait_for(t, lambda f: f[2].startswith("LEGEND"))
        self.press(t, b"jjjj")
        self.idle(t)
        self.assertEqual(self.shown(), {}, "j scrolls the legend")

    def test_lc_tui_once_counts_nothing(self):
        p = subprocess.run([tl.FLEET, "decisions", "lc", "--tui", "--width", "90"], env=self.pane_env(),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual((p.returncode, self.shown()), (0, {}))

    def test_a_lanes_pane_counts_nothing(self):
        """A lane is not the human, whatever keys reach its pane."""
        env = dict(self.pane_env(), FLEET_NAME="lane-b", FLEET_ROLE="worker")
        self.pane_env = lambda: env
        t = tl.Pty(self, 100)
        self.goto(t, "Q1")
        self.idle(t)
        self.assertEqual(self.shown(), {})

    def test_info_pane_counts_the_call_moved_to_and_nothing_else(self):
        t = tl.Pty(self, 100, argv=[sys.executable, "-c", INFO_PANE])
        see = lambda text: self.wait_for(t, lambda f: any(text in ln for ln in f), 60)  # noqa: E731
        see("NEEDS YOU")
        self.idle(t)
        self.press(t, b"d")
        see("d simple")
        self.press(t, b"2")
        see("g1 ")
        self.idle(t)
        self.assertEqual(self.shown(), {}, "opening the view and polling")
        self.press(t, b"j")
        self.counts(t, {next(iter(self.first_call())): 1})
        self.press(t, b"1")
        self.press(t, b"j")
        self.idle(t)
        self.assertEqual(len(self.shown()), 1, "a move in another view")

    def first_call(self):
        lc = json.loads(self.run_ok([tl.FLEET, "decisions", "lc", "--json"]).stdout)
        return [c["id"] for g in lc["groups"] for c in g["calls"]][:1]

    def test_decisions_tui_counts_the_card_moved_to_and_nothing_else(self):
        t = tl.Pty(self, 100, argv=[tl.FLEET, "decisions", "tui"])
        end = time.time() + 60
        while b"DECISIONS" not in t.buf and time.time() < end:
            self.idle(t, 0.2)
        self.idle(t)
        self.assertEqual(self.shown(), {}, "opening it draws every card, on a timer")
        self.press(t, b"k")
        self.idle(t)
        self.assertEqual(self.shown(), {}, "k at the top moves nowhere")
        self.press(t, b"j")
        self.counts(t, {"Q1": 1})
        self.idle(t)
        self.assertEqual(self.shown(), {"Q1": 1}, "polls")

    def test_decisions_tui_does_not_count_a_card_below_the_screen(self):
        t = tl.Pty(self, 100, rows=6, argv=[tl.FLEET, "decisions", "tui"])
        end = time.time() + 60
        while b"DECISIONS" not in t.buf and time.time() < end:
            self.idle(t, 0.2)
        self.press(t, b"j")
        self.idle(t)
        self.assertEqual(self.shown(), {})

    def test_the_popup_and_piped_keys_count_nothing(self):
        p = self.fleet("tui", "--plain", stdin="j\nk\nq\n")
        self.assertEqual((p.returncode, self.shown()), (0, {}))
        t = tl.Pty(self, 100, argv=[tl.FLEET, "decisions", "tui", "--one"])
        self.idle(t, 3)
        self.press(t, b"j")
        self.idle(t)
        self.assertEqual(self.shown(), {})


if __name__ == "__main__":
    unittest.main()
