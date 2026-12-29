#!/usr/bin/env python3
"""lib/fleet_pane_turn.py: is a turn running, read from a captured screen (#990). Made-up screens only.
Run: python3 -m unittest test/test_pane_turn.py -v"""
import os
import subprocess
import sys
import unittest

LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, LIB)
import fleet_pane_turn  # noqa: E402

RULE = "─" * 60
MODE = "  -- INSERT -- ⏵⏵ bypass permissions on (shift+tab to cycle)"


def claude(*chat, mode=MODE, status=True):
    """A Claude Code screen: the chat, the input box, a status line of two rows, the mode row."""
    rows = list(chat) + ["", RULE, "❯ ", RULE]
    return "\n".join(rows + (["  ~/code/kit on main", "  ctx 48%"] if status else []) + [mode, ""])


WORKING = {
    "spinner, no words": claude("⏺ Bash(make)", "  ⎿  Running…", "", "✻ Thinking… (12s · ↓ 1.2k tokens)"),
    "spinner, two words": claude("· Compacting conversation… (3s)"),
    "spinner, three dots": claude("✢ Reading files... (4s)"),
    "footer only, while text streams": claude("⏺ 1. Mount Veyrath", mode=MODE + " · esc to interrupt · ← 1 agent"),
    "footer, no status line": claude("⏺ One", mode="  ⏵⏵ auto mode on · esc to interrupt", status=False),
    "bare footer": claude("⏺ One", mode="  esc to interrupt", status=False),
    "words on the spinner's row": "* Editing lib/demo.py (esc to interrupt)\n\n ❯ ",
}
IDLE = {
    "finished turn": claude("⏺ Done.", "", "✻ Baked for 7m 12s"),
    "quoted in the chat": claude('⏺ Panes no longer show "esc to interrupt", so it reads idle.', "  · look for esc to interrupt"),
    "quoted in the last chat row, no status line": claude("  it says: esc to interrupt", status=False),
    "an indented bullet with an ellipsis": claude("⏺ Next:", "  · read the rest…", "  ✻ Thinking… (12s)"),
    "empty prompt": claude(""),
    "nothing": "",
}


class TestClaude(unittest.TestCase):
    def test_working_screens(self):
        for name, screen in WORKING.items():
            self.assertIs(fleet_pane_turn.in_turn(screen, "claude"), True, name)
            self.assertIs(fleet_pane_turn.in_turn(screen), True, name + " (a roster row without a cli is Claude)")

    def test_idle_screens(self):
        for name, screen in IDLE.items():
            self.assertIs(fleet_pane_turn.in_turn(screen, "claude"), False, name)


class TestOtherClis(unittest.TestCase):
    def test_they_keep_the_words_anywhere(self):
        for cli in ("codex", "kiro", "agy", "opencode"):
            self.assertIs(fleet_pane_turn.in_turn("• Working (0s • Esc to interrupt)\n\n› ", cli), True, cli)
            self.assertIs(fleet_pane_turn.in_turn("✻ Thinking… (12s)\n› ", cli), False, cli)


class TestCommand(unittest.TestCase):
    def run_it(self, screen, cli):
        return subprocess.run([sys.executable, os.path.join(LIB, "fleet_pane_turn.py"), cli], input=screen.encode(),
                              stdout=subprocess.PIPE, timeout=60).returncode

    def test_exit_codes(self):
        self.assertEqual(self.run_it(WORKING["spinner, no words"], "claude"), 0)
        self.assertEqual(self.run_it(IDLE["quoted in the chat"], "claude"), 1)
        self.assertEqual(self.run_it("\udcff".encode("utf-8", "surrogateescape").decode("latin-1"), "claude"), 1)
        self.assertEqual(self.run_it("(esc to interrupt)", "codex"), 0)


if __name__ == "__main__":
    unittest.main()
