#!/usr/bin/env python3
"""Which lines the page may type into the decisions desk as an answer to a call (docs/ui/api-v1.md, "Answers").

  why_not(line)     None for a line that is an answer and nothing else, else one plain sentence for the page
  send_words(text)  does the text hold the word send beside a number, however it is spelled?

An answer is `12a`, `12a 13b` or `Q12: own words`. A line that can't go is refused as it is, never reworded.
Python 3.9+ stdlib only."""
import re
import unicodedata

LETTERS = re.compile(r"[0-9]+[a-z](?: [0-9]+[a-z])*")
WORDS = re.compile(r"Q[0-9]+: (\S.*)")

ODD = "Your words hold a character that can't be typed. Nothing was sent."
SEND = ("An answer can't hold the word send beside a number. Nothing was sent. Leave the number out, or type it in the "
        "decisions desk's own terminal.")
SHAPE = "This is not an answer to a call. Nothing was sent."

# Text direction marks: what is drawn is then not what is typed.
TURNS = set("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
BLANK = set("\u115f\u1160\u3164\uffa0\u2800")  # letters and signs that draw nothing
# Letters of other alphabets that look like the four of the word. Folding does the full-width, bold and circled ones.
ALIKE = {}
for plain, others in (("s", "\u0455\u0282\u01bd\ua731\u10fd\u054f\u13da\u00a7"), ("e", "\u0435\u0454\u03b5\u0259\u025b\u01dd\u1d07\u212e\u04bd\u2107\u13ac"),
                      ("n", "\u043f\u0578\u057c\u0273\u014b\u0274\u03b7\u0438\u019e\u0572"), ("d", "\u0501\u0257\u0256\u0111\u00f0\u1d05\u217e\u13e7\u146f")):
    ALIKE.update(dict.fromkeys(others, plain))
LEET = str.maketrans("5$3", "sse")

GAP = r"[^a-z0-9?]*"
FILL = r"(?:%s(?:number|numbers|num|no|nr|nos|card|cards|draft|drafts|message|msg|version|the|it|them|this|that|now|please|pls|out|q|v)(?![a-z?]))*" % GAP
NUMBER = r"(?:[0-9]|(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|first|second|third)(?![a-z]))"


def _letter(c):
    return "[%s?]" % c + "+"


WORD = r"(?:%s|(?<![a-z?])%s)(?:s|ing)?" % ("".join(map(_letter, "send")), GAP.join(map(_letter, "send")))
AFTER = re.compile(r"(%s)%s%s%s" % (WORD, FILL, GAP, NUMBER))
BEFORE = re.compile(r"[0-9]+[a-z]?%s(%s)(?![a-z?])" % (GAP, WORD))


def _flat(text):
    """Small plain letters and digits: accents and hidden characters gone, look-alikes put back, `?` for any other
    letter."""
    out = []
    for c in unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text).casefold()):
        n, kind = ord(c), unicodedata.category(c)
        if kind[0] == "M" or kind == "Cf" or c in BLANK:
            continue
        for first in (0x1F150, 0x1F170, 0x1F1E6):  # letters in black circles, black squares and flags
            if first <= n < first + 26:
                c = chr(97 + n - first)
        c = ALIKE.get(c, c)
        if not c.isascii():
            value = unicodedata.digit(c, None)
            c = str(value) if value is not None else "?" if c.isalpha() else c
        out.append(c)
    return "".join(out)


def send_words(text):
    flat = _flat(text)
    spelled = re.sub(r"[a-z0-9$?]+", lambda m: m[0].translate(LEET) if re.search("[a-z]", m[0]) else m[0], flat)
    return any(re.search("[a-z]", m[1]) for s in {flat, spelled} for rule in (AFTER, BEFORE) for m in rule.finditer(s))


def odd(text):
    return any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") or c in TURNS for c in text)


def why_not(line):
    if odd(line):
        return ODD
    if LETTERS.fullmatch(line):
        return None
    own = WORDS.fullmatch(line)
    if not own:
        return SHAPE
    return SEND if send_words(own[1]) else None
