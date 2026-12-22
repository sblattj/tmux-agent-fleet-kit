"""How a message is shown to an agent or a terminal: one message, one head, whatever its text or names hold.

A message may come from another fleet, so its text and names are data. Every line after the first starts with MARK, so
none can read as the start of another message, and characters that move the cursor, erase or reorder text are shown as
escapes (\\x1b). Only the view changes: the inbox file keeps the text as sent.
"""
import re

MARK = "    | "  # starts every further line of a message
# what a reader may take for a line break: all of str.splitlines()
BREAK = re.compile("\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
# other control characters (a tab stays), marks that change the reading direction, and halves of a character
_HIDDEN = "\x00-\x08\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\ud800-\udfff"
HIDDEN = re.compile("[%s]" % _HIDDEN)
UNSAFE = re.compile("[%s\n\r\v\f\u2028\u2029]" % _HIDDEN)


def _escape(m):
    n = ord(m.group(0))
    return "\\x%02x" % n if n < 0x100 else "\\u%04x" % n


def body(text):
    """A message's text: its first line, then each further one behind MARK."""
    return ("\n" + MARK).join(HIDDEN.sub(_escape, line) for line in BREAK.split(str(text)))


def name(value):
    """A name, or anything else that must stay on one line: breaks are shown as escapes too."""
    return UNSAFE.sub(_escape, str(value))


def prompt(frm, text):
    """A message as an OpenCode prompt; also what is looked for in the session's log to know it arrived."""
    return "[fleet message from %s] %s" % (name(frm), body(text))
