"""Draft numbers in what OUTBOX writes (#891). A draft gets another number whenever what its card shows changes, so a
number somebody remembered can be an old one. The kit builds the line that says a draft is ready (`fleet outbox tell`),
and a message or call from OUTBOX that names a number which isn't current is refused with the current one.

It reads ledger.json only and takes no lock: every write replaces that file whole."""
import json
import os
import re

import fleet_decide_send as desk

NAMED = re.compile(r"\b(?:drafts?|cards?|send|sent|numbers?)\s+(?:(?:draft|card|number|no\.?|is|now)\s+)*"
                   r"(#?[1-9][0-9]{0,8}\b(?:(?:\s*[,&/]\s*|\s+)(?:(?:and|or)\s+)?#?[1-9][0-9]{0,8}\b)*)"
                   r"(?!\s*(?:messages?|files?|drafts?|cards?|attachments?|times?|minutes?|min|hours?|days?|seconds?|of)\b|[:.-]\d)",
                   re.I)
CARD = desk.READY + ("sent", "delivery-unclear")


def current(m):
    """The number of the card that shows what is in this draft now, or None."""
    shown = m.get("sendPreview") or {}
    number = shown.get("number")
    return number if type(number) is int and m.get("state") in CARD and shown.get("what") == desk.what(m) else None


def say(mid, m):
    """The sentence every refusal of an old number ends in."""
    number = current(m)
    return ("the current number is %d" % number if number else
            "it has no current number until DECIDE shows its card (fleet outbox preview %s --card)" % mid)


def ledger(state_dir):
    try:
        with open(os.path.join(state_dir, "outbox", "ledger.json"), encoding="utf-8") as f:
            return {k: v for k, v in json.load(f).items() if isinstance(v, dict)}
    except FileNotFoundError:
        return {}


def wrong(text, state_dir):
    """Which draft numbers in a text aren't current, and what is, or None. A draft named by its id binds the number to
    that draft."""
    asked = {int(n) for found in NAMED.findall(text) for n in re.findall(r"[0-9]+", found)}
    if not asked:
        return None
    try:
        drafts = ledger(state_dir)
    except (OSError, ValueError, AttributeError, RecursionError):
        return "the outbox ledger can't be read, so the draft number in it can't be checked; name the draft by its id only"
    named = {mid for mid in drafts if re.search(r"(?<![\w.:@-])%s(?![\w@-]|[.:]\w)" % re.escape(mid), text)}
    holders = {current(m): mid for mid, m in drafts.items() if current(m)}
    old = sorted(n for n in asked if n not in holders or (named and holders[n] not in named))
    if not old:
        return None
    about = sorted(named) or sorted(mid for mid, m in drafts.items() if m.get("state") in desk.READY)
    now = ["the current number of %s is %d" % (mid, current(drafts[mid])) if current(drafts[mid]) else
           "%s has no current number until DECIDE shows its card" % mid for mid in about[:10]]
    return "draft number %s is not current%s" % (", ".join(map(str, old)), ": " + "; ".join(now) if now else "")


def check(sender, roster, state_dir, *texts):
    """Refuse a message or a call of OUTBOX that names an old number. Every other sender is let through."""
    if is_outbox(sender, roster):
        why = wrong("\n".join(x for x in texts if isinstance(x, str)), state_dir)
        if why:
            raise ValueError("not sent: %s. Let the kit write that line: fleet outbox tell ID" % why)


def is_outbox(name, roster):
    return name == "OUTBOX" or (roster.get(name) or {}).get("role") == "outbox"


def line(mid, m, note=""):
    number = current(m)
    return "[outbox ready] %s is %s. %s%s" % (
        mid, m["state"], "Its card is number %d: the human types send %d for exactly that text." % (number, number)
        if number else "It has no card yet: fleet outbox preview %s --card shows it and gives its number." % mid,
        " " + note if note else "")
