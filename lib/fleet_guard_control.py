"""Control characters in text a role guard checks (issue #436): shared by the guards of CLIs whose hooks get raw text."""
import re

# An escape sequence with its parameters (CSI, OSC, SS3, then the short ones; 7-bit or C1), and any control character but tab and line feed.
SEQUENCE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|(?:\x1b\]|\x9d)[^\x07\x1b\x9c\x9d]*(?:\x07|\x1b\\|\x9c)"
                      r"|(?:\x1bO|\x8f)[A-Za-z]|\x1b[ -/]*[0-~]")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def readings(text):
    """The text as sent, then with control characters as line breaks: each one alone, with an escape sequence as one break,
    and with the sequences left out. A call is denied when any reading is, so this only ever adds a denial."""
    out = [text]
    for t in (CONTROL.sub("\n", t) for t in (text, SEQUENCE.sub("\n", text), SEQUENCE.sub("", text))):
        if t not in out:
            out.append(t)
    return out
