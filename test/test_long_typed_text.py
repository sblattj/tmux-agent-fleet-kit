#!/usr/bin/env python3
# own-tmux: the ui harness's stub tmux, no real server
"""Typed text over 9 rows or with a blank line is read back whole and sent (issue #1001): the fleet ui's /input into a
Codex pane (lib/fleet_ui_input.py), and a wake typed into a Claude pane (fleet_mesh.type_wake: the usage-limit resume).
The readers run on screens recorded from the real CLIs (test/fixtures/typed_box_screens.json), the sends on the stub
tmux's boxes, never the live fleet.
Run: python3 -m unittest test.test_long_typed_text -v"""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import UiCase  # noqa: E402

ROWS = ("The garden plan says we plant the tall beans by the north fence and keep the herbs near the kitchen door. "
        * 12).strip()
BLANK = "First line of the note.\n\nSecond part after a blank line."
BOTH = "Read this first.\n\n" + ROWS + "\n\n- one\n- two\n- three\n\nThat is all."
EMPTY = {"items": [], "at": 0, "sent": [], "pastes": 0}


class Recorded(unittest.TestCase):
    """The box reader on real screens: Claude Code 2.1.353 and Codex 0.177.4, three pane sizes."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "typed_box_screens.json"),
                  encoding="utf-8") as f:
            cls.screens = {k: v for k, v in json.load(f).items() if k[:1] != "_"}

    def test_every_recorded_box_holds_its_text_and_not_another(self):
        import fleet_claude_box as fcb
        import fleet_mesh as m
        seen = 0
        for k, v in self.screens.items():
            if k.startswith("opencode"):
                continue
            with self.subTest(k):
                box, text = fcb.parse(m, v["screen"], v["cx"], v["cy"]), v["text"]
                self.assertIsNotNone(box)
                self.assertTrue(fcb.holds(box, text[:-60], text[-60:], m._squash))
                self.assertFalse(fcb.holds(box, text[:-60], text[-60:] + "x", m._squash))
                self.assertFalse(fcb.holds(box, "x", text, m._squash) and not box.cut)
                seen += 1
        self.assertGreaterEqual(seen, 36)


class Base(UiCase):
    def setUp(self):
        super().setUp()
        import fleet_claude_box
        for k, v in (("ECHO_SEC", 1.0), ("STILL_SEC", 0.15)):
            self.addCleanup(setattr, fleet_claude_box, k, getattr(fleet_claude_box, k))
            setattr(fleet_claude_box, k, v)
        self.env_var("FLEET_RESUME_DIALOG_AFTER", "0")
        self.env_var("FLEET_WAKE_INFLIGHT_MAX", "1")

    def env_var(self, k, v):
        def back(was=os.environ.get(k)):
            os.environ.pop(k, None) if was is None else os.environ.__setitem__(k, was)
        self.addCleanup(back)
        os.environ[k] = v

    def box(self, pane, cols, rows, **knobs):
        d = self.panes()
        cli = knobs.get("cli")
        row = "\u203a \x1b[2mAsk Codex to do anything\x1b[0m" if cli == "codex" else "\u276f\u00a0"
        foot = "  -- INSERT -- ? for shortcuts" if knobs.get("vim") == "insert" else "  ? for shortcuts"
        d[pane] = {"lines": ["idle", "", "\u2500" * cols, row, "\u2500" * cols, foot], "cols": cols, "rows": rows,
                   "cursor": [2, 3], "box": dict(json.loads(json.dumps(EMPTY)), **knobs)}
        with open(self.panes_file, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)

    def now(self, pane):
        b = self.panes()[pane]["box"]
        return b["sent"], "".join(b["items"])

    def entered(self):
        return [a for a in self.tmux_calls() if a[:1] == ["send-keys"] and a[-1] == "Enter"]


class CodexInput(Base):
    P = "%9"  # demo-codex

    def type(self, text, submit=True):
        import fleet_ui_input
        from fleet_ui_api import ApiError
        try:
            return fleet_ui_input.type_input(self.ctx(), "demo-codex", text, submit)
        except ApiError as e:
            return e.status, e.code, e.detail

    def codex(self, cols=120, rows=40, **knobs):
        self.box(self.P, cols, rows, cli="codex", **knobs)

    def test_more_than_9_rows_arrive_whole(self):
        for cols, rows in ((120, 40), (60, 40), (40, 40), (60, 14)):
            with self.subTest((cols, rows)):
                self.codex(cols, rows)
                self.assertEqual(self.type(ROWS)[0], 200)
                self.assertEqual(self.now(self.P), ([ROWS], ""))

    def test_a_blank_line_arrives(self):
        for text in (BLANK, BOTH):
            self.codex()
            self.assertEqual(self.type(text)[0], 200)
            self.assertEqual(self.now(self.P), ([text], ""))

    def test_a_short_text_is_sent_when_the_answer_says_typed(self):
        self.codex()  # typed by keys, the Enter right after them was a new line and the answer still said "typed"
        self.assertEqual(self.type("water the beans")[0], 200)
        self.assertEqual(self.now(self.P), (["water the beans"], ""))

    def test_an_enter_codex_does_not_take_is_not_called_typed(self):
        import fleet_claude_box
        self.addCleanup(setattr, fleet_claude_box, "SUBMIT_SEC", fleet_claude_box.SUBMIT_SEC)
        fleet_claude_box.SUBMIT_SEC = 0.3
        self.codex(deaf=True)
        self.assertEqual(self.type(BOTH)[:2], (409, "unsure"))
        self.assertEqual(self.now(self.P), ([], ""))

    def test_a_persons_half_typed_text_is_left_alone(self):
        self.codex(items=list("half a\n\nline"), at=12)
        d = self.panes()
        d[self.P]["lines"][3:4] = ["\u203a half a", "", "  line"]
        d[self.P]["cursor"] = [6, 5]
        with open(self.panes_file, "w", encoding="utf-8") as f:
            json.dump(d, f)
        self.assertEqual(self.type(BOTH)[:2], (409, "busy"))
        self.assertEqual(self.now(self.P), ([], "half a\n\nline"))

    def test_a_persons_keys_at_the_same_moment_stop_the_send_and_stay(self):
        for cols, rows in ((120, 40), (60, 14)):
            for k in (0, 1, 2, 4):
                with self.subTest((cols, rows, k)):
                    self.codex(cols, rows, human=[k, "wait a bit"])
                    self.assertEqual(self.type(BOTH)[:2], (409, "busy"))
                    self.assertEqual(self.now(self.P), ([], "wait a bit"))
        self.assertEqual(self.entered(), [])

    def test_a_placeholder_is_never_sent(self):
        import fleet_claude_box
        self.addCleanup(setattr, fleet_claude_box, "PIECE_CHARS", fleet_claude_box.PIECE_CHARS)
        fleet_claude_box.PIECE_CHARS = 5000
        self.codex(cols=400, rows=80)  # wide enough for one piece over Codex's 1000 characters
        self.assertEqual(self.type(ROWS)[0], 409)
        self.assertEqual(self.now(self.P), ([], ""))


class ClaudeWake(Base):
    P = "%2"

    def vim_settings(self):
        path = os.path.join(self.state, "vim-settings.json")
        with open(path, "w") as f:
            f.write('{"editorMode": "vim"}')
        self.env_var("FLEET_CLAUDE_SETTINGS", path)

    def wake(self, text, still=None):
        import fleet_mesh
        return fleet_mesh.type_wake(self.P, text, "claude", still)

    def test_the_usage_limit_line_arrives_in_a_narrow_pane(self):
        import fleet_limit_resume
        text = fleet_limit_resume.message("lane-x")
        for cols, rows in ((120, 40), (40, 40), (32, 40), (40, 14)):
            with self.subTest((cols, rows)):
                self.box(self.P, cols, rows)
                self.assertEqual(self.wake(text), (True, "ok"))
                self.assertEqual(self.now(self.P), ([text], ""))

    def test_a_blank_line_and_more_than_9_rows_arrive(self):
        for text in (BLANK, ROWS, BOTH):
            for cols, rows in ((120, 40), (50, 40), (60, 14), (100, 18), (40, 14), (60, 24)):
                with self.subTest((text[:10], cols, rows)):
                    self.box(self.P, cols, rows)
                    self.assertEqual(self.wake(text), (True, "ok"))
                    self.assertEqual(self.now(self.P), ([text], ""))

    def test_a_persons_half_typed_text_is_left_alone(self):
        self.box(self.P, 100, 40, items=list("half a line"), at=11)
        d = self.panes()
        d[self.P]["lines"][3] = "\u276f\u00a0half a line"
        d[self.P]["cursor"] = [13, 3]
        with open(self.panes_file, "w", encoding="utf-8") as f:
            json.dump(d, f)
        self.assertIsNone(self.wake(BOTH)[0])
        self.assertEqual(self.now(self.P), ([], "half a line"))

    def test_a_persons_keys_in_a_low_pane_stop_the_wake_at_every_piece(self):
        import fleet_claude_box
        text = ROWS[:200] + "\n\n\n- one\n- two\n- eee\n- three\n\nBye."
        for k in range(len(fleet_claude_box.pieces(text, 60, 14))):
            for keys in ("w", "wait a bit"):
                with self.subTest((k, keys)):
                    self.box(self.P, 60, 14, human=[k, keys])
                    ok, why = self.wake(text)
                    sent, left = self.now(self.P)
                    self.assertIsNone(ok)
                    self.assertEqual(sent, [])
                    self.assertTrue(left == keys or ("may still be in its input box" in why and keys in left), left)
        self.assertEqual(self.entered(), [])

    def test_a_persons_keys_at_the_same_moment_stop_the_wake_and_stay(self):
        for k in (0, 1, 2, 4):
            with self.subTest(k):
                self.box(self.P, 60, 40, human=[k, "wait a bit"])
                self.assertIsNone(self.wake(BOTH)[0])  # nothing went out: the callers try again
                self.assertEqual(self.now(self.P), ([], "wait a bit"))
        self.assertEqual(self.entered(), [])

    def test_a_lane_that_went_on_meanwhile_gets_nothing(self):
        self.box(self.P, 40, 40)
        asked = []

        def still():
            asked.append(1)
            return len(asked) == 1
        ok, why = self.wake(BOTH, still)
        self.assertTrue(ok and why.startswith("skipped"), why)
        self.assertEqual(self.now(self.P), ([], ""))
        self.assertEqual(self.entered(), [])

    def test_an_enter_that_is_not_taken_leaves_nothing_behind(self):
        import fleet_claude_box
        self.addCleanup(setattr, fleet_claude_box, "SUBMIT_SEC", fleet_claude_box.SUBMIT_SEC)
        fleet_claude_box.SUBMIT_SEC = 0.3
        self.box(self.P, 40, 40, deaf=True)
        self.assertIs(self.wake(BOTH)[0], False)
        self.assertEqual(self.now(self.P), ([], ""))

    def test_vim_mode(self):
        import fleet_claude_box
        self.vim_settings()
        self.addCleanup(setattr, fleet_claude_box, "SUBMIT_SEC", fleet_claude_box.SUBMIT_SEC)
        for mode in ("normal", "insert"):
            with self.subTest(mode):
                self.box(self.P, 60, 40, vim=mode)
                self.assertEqual(self.wake(BOTH), (True, "ok"))
                self.assertEqual(self.now(self.P), ([BOTH], ""))
                fleet_claude_box.SUBMIT_SEC = 0.3
                self.box(self.P, 60, 40, vim=mode, deaf=True)  # Backspace deletes nothing in NORMAL mode
                self.assertIs(self.wake(BOTH)[0], False)
                self.assertEqual(self.now(self.P), ([], ""))
                self.assertEqual(self.panes()[self.P]["box"]["vim"], mode)  # and the mode is the one it was
                fleet_claude_box.SUBMIT_SEC = 8.0

    def test_vim_normal_mode_never_deletes_next_to_a_persons_text(self):
        self.vim_settings()
        self.box(self.P, 60, 40, vim="normal", human=[2, "wait a bit"])
        ok, why = self.wake(BOTH)
        self.assertIsNone(ok)
        self.assertIn("may still be in its input box", why)
        sent, left = self.now(self.P)
        self.assertEqual(sent, [])
        self.assertIn("wait a bit", left)

    def test_a_slow_box_gets_the_text_once(self):
        import fleet_claude_box
        fleet_claude_box.ECHO_SEC = 0.2
        os.environ["FLEET_WAKE_INFLIGHT_MAX"] = "8"
        self.box(self.P, 60, 40, late=0.7)
        self.assertEqual(self.wake(BLANK), (True, "ok"))
        self.assertEqual(self.now(self.P), ([BLANK], ""))
        self.assertEqual(len([a for a in self.tmux_calls() if a[:1] == ["paste-buffer"]]), 1)

    def test_a_box_that_never_draws_is_not_typed_into_again(self):
        import fleet_claude_box
        import fleet_mesh
        fleet_claude_box.ECHO_SEC = 0.2
        self.box(self.P, 60, 40, late=3)
        ok, why = self.wake(BLANK)
        self.assertIsNone(ok)
        self.assertIn("in flight", why)  # what makes lib/fleet_stopped.py count it and not paste again at once
        self.assertEqual(len([a for a in self.tmux_calls() if a[:1] == ["paste-buffer"]]), 1)
        end = time.time() + 20  # what the box draws late is the paste, then our Backspaces
        while self.panes()[self.P]["box"]["queue"] and time.time() < end:
            fleet_mesh._read_screen(self.P)
            time.sleep(0.05)
        self.assertEqual(self.panes()[self.P]["box"]["queue"], [])
        self.assertEqual(self.now(self.P), ([], ""))

    def stopped_wake(self, text):
        """fleet_stopped.wake for a lane that still sits at its stop."""
        import fleet_stopped
        for obj, k, v in ((fleet_stopped, "stop", lambda sid, error, *a: {"uuid": "row-1"}),
                          (fleet_stopped.mesh, "not_own_pane", lambda name, entry: None)):
            self.addCleanup(setattr, obj, k, getattr(obj, k))
            setattr(obj, k, v)
        entry = {"cli": "claude", "pane": self.P, "status": "live"}
        return fleet_stopped.wake("X", "demo-api", entry, "sid", self.P, fleet_stopped.LIMIT, "row-1", text)

    def test_a_wake_still_on_its_way_counts_and_a_second_one_sends_once(self):
        import fleet_claude_box
        fleet_claude_box.ECHO_SEC = 0.2
        self.box(self.P, 60, 40, late=3)
        self.assertIs(self.stopped_wake(BLANK)[0], False)
        self.assertTrue(self.panes()[self.P]["box"]["queue"])  # the paste is still on its way
        self.stopped_wake(BLANK)
        sent, _ = self.now(self.P)
        self.assertIn(sent, ([], [BLANK]))

    def test_a_persons_key_does_not_use_up_the_usage_limit_wake(self):
        """lib/fleet_stopped.py's callers count a False as a wake (after a login change: the only one), a None not."""
        import fleet_limit_resume
        text = fleet_limit_resume.message("demo-api")
        self.box(self.P, 40, 40, human=[1, "wait a bit"])
        self.assertIsNone(self.stopped_wake(text)[0])
        self.assertEqual(self.now(self.P), ([], "wait a bit"))
        self.box(self.P, 40, 40)  # the next round, with the box empty again
        self.assertEqual(self.stopped_wake(text), (True, "ok"))
        self.assertEqual(self.now(self.P), ([text], ""))


if __name__ == "__main__":
    unittest.main()
