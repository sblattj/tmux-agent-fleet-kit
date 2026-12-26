#!/usr/bin/env python3
"""Is a turn running in a pane, read from its captured screen (`tmux capture-pane -p`, no escapes)? Issue #990.

Codex and the other CLIs print `esc to interrupt` while a turn runs. Claude Code with a status line mostly leaves those
words out of its footer, and a chat can quote them, so for Claude two places count and the chat's words do not:

  the spinner row  `✻ Thinking… (12s)`: in column 0, where Claude never puts chat text; a finished turn's row
                   (`✻ Baked for 7m 12s`) has no ellipsis. Older versions end it `(12s · esc to interrupt)`
  the footer       `... · esc to interrupt · ...`, in the last rows of the screen

Command: fleet_pane_turn.py [CLI] < SCREEN   exits 0 when a turn is running, 1 when not. Python 3.9+ stdlib only.
"""
import re
import sys
import os
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

WORDS = "esc to interrupt"
FOOTER_ROWS = 3  # the mode row is the last one, or above a row or two of hints
SPINNER = re.compile(r"^[✢✳✶✻✽·✺✹✸*]\s+\S+.*(?:…|\.\.\.|\([^)]*esc to interrupt\)$)", re.I)
FOOTER = re.compile(r"(?:^|· )%s(?: ·|$)" % WORDS)


def claude_in_turn(rows):
    """rows: the screen's rows as text, column 0 kept."""
    if any(SPINNER.match(r.rstrip()) for r in rows):
        return True
    return any(FOOTER.search(r.strip()) for r in [r for r in rows if r.strip()][-FOOTER_ROWS:])


def in_turn(screen, cli=None):
    """cli is the roster's; a row without one is Claude."""
    if (cli or "claude") == "claude":
        return claude_in_turn((screen or "").split("\n"))
    return WORDS in (screen or "").lower()


if __name__ == "__main__":
    sys.exit(0 if in_turn(sys.stdin.buffer.read().decode("utf-8", "replace"), *sys.argv[1:2]) else 1)
