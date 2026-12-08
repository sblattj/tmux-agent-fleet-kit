#!/usr/bin/env python3
"""Which ledger rows LEARN teaches (issue #396): the text rule behind fleet_learn.teachable().

A row is taught only when it changes something the human decides, owns, pays for or has to explain to someone. The
default is no: a repo feed event, a lane log line, a note agents wrote for agents or a one-off approval stays in the
ledger as history. The answer is worked out from the row every time and never stored, so a rebuild and a sync agree.
The word list is generic; a box adds its own subjects in learn.json {"teach": {"subjects": ["boat"]}}.
Python 3.9+ stdlib only.
"""
import re

PICKS = ("decide", "own", "pay", "explain")  # why a human or LEARN picked a row (curate --teach)
OWN_WORDS_MIN = 5  # a decision this long in the human's own words says what they decided

# Things a person owns or pays for, looked up in the title and topic only: a quote mentions too much in passing.
_OWN_RE = re.compile(
    r"\b(?:money|finances?|bank(?:ing)?|checking (?:account|balance)|checkbook|savings|credit|debit|loans?"
    r"|mortgage|escrow|autopay|tax(?:es)?|refunds?|insurance|invoices?|payroll|paychecks?|timesheets?"
    r"|bill(?:s|ed|ing)?|days? off|holidays?|rent|lease|salary|pension|401k|brokerage|invest(?:ing|ments?)|shares"
    r"|stocks?|dividends?|portfolio|spending|budget|purchases?|passport|licen[cs]es? renewal"
    r"|doctors?|prescri\w+|dentist|medical|health|wife|husband|spouse|kids|household|landlord|home|fraud)\b",
    re.I)
_MAKING_RE = re.compile(r"\bprompts?\b|\bmodels?\b", re.I)  # how a tool was built, whatever subject it works on
_TOOL_RE = re.compile(r"\btests?/|\bflak(?:e|es|y)\b|\bumask\b", re.I)
_NOT_WORDS_RE = re.compile(r"\bnot (?:his|her|their|the human's) words\b|\bsettled by\b|\bstanding rule\b"
                           r"|\balready answered\b|\bwithdrawn\b", re.I)
_SAID_RE = re.compile(r"(?:words|verbatim)\W{0,4}[:=]?\s*[\"“]([^\"”]+)"
                      r"|^[A-Z]\w+: [\"“]([^\"”]+)", re.I)
_QA_RE = re.compile(r"\s*Q: .*\bA: (.*)$", re.S)
_PICK_RE = re.compile(r"\s*(?:Q?\d+\s*-?\s*)?\(?[a-h]\)?\s*(?:[:,(.]|$)", re.I)


def own_words(quote):
    """The human's own words in a decision: the longest quoted part, else the answer after "A:", else the whole
    line. "" for a bare option pick ("a: accept as written"), whose words are the asker's."""
    said = [a or b for a, b in _SAID_RE.findall(quote or "")]
    if said:
        return max(said, key=len)
    m = _QA_RE.match(quote or "")
    text = m.group(1) if m else quote or ""
    return "" if _PICK_RE.match(text) else text


def _names(words, text):
    return any(re.search(r"(?<!\w)%s(?!\w)" % re.escape(w), text, re.I) for w in words)


def verdict(r, subjects=()):
    """("teach"|"skip", reason) for a confirmed row nobody picked by hand. subjects = the box's own (learn.json)."""
    s = r.get("source") or {}
    quote, kind, typ = r.get("quote") or "", r.get("kind"), s.get("type")
    call = s.get("sourceKind") == "whosaid"  # a call line someone confirmed, not a feed event
    if r.get("origin") == "outside" and not call and not r.get("answer"):
        return "skip", "feed event"
    if _TOOL_RE.search(quote):
        return "skip", "test or tooling note"
    if r.get("answer"):
        return "teach", "curated answer"
    if typ == "goal" and r.get("by") == "sync":
        return "skip", "lane log"
    if typ == "decisions-log" and _NOT_WORDS_RE.search(quote):
        return "skip", "not the human's own words"
    about = ("%s | %s" % (r.get("title") or "", r.get("topic") or "")).replace("-", " ")
    if _names([w.replace("-", " ") for w in subjects], about):
        return "teach", "one of this box's subjects"
    if _OWN_RE.search(about) and not _MAKING_RE.search(about):
        return "teach", "something the human owns or pays for"
    if typ == "decisions-log" or call or (typ == "goal" and kind == "decision"):
        if len(own_words(quote).split()) >= OWN_WORDS_MIN:
            return "teach", "decided in the human's own words"
        return "skip", "one-off approval"
    return "skip", "nothing the human decides, owns, pays for or explains"
