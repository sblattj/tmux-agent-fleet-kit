"""Draft numbers in what OUTBOX writes (#891). A draft keeps its number across new versions (#950) and each new version
adds a letter (3, 3b, 3c), so `send 3` names one version only. A number has no current card while what the card shows
changed and it isn't shown again, and a number can name another draft or none.
The kit builds the line that says a draft is ready (`fleet outbox tell`), and a message or call from OUTBOX that names a
number which isn't current is refused with the current one.

It reads ledger.json and approvals.jsonl only and takes no lock: every write replaces the first whole, and adds lines to
the second or replaces it whole."""
import calendar
import hashlib
import json
import os
import re
import time

import fleet_decide_send as desk

_N = r"#?[1-9][0-9]{0,8}(?:[b-z](?:[1-9][0-9]*)?)?\b"  # a card label too (#950): 3b
# a number right after one of these words is a draft's number, unless it counts something ("sent 3 replies")
NAMED = re.compile(r"(?<![\w.-])(?:drafts?|cards?|(?:re)?send|sent|numbers?|types?|typed|approved?)[\s:=#-]+"
                   r"(?:(?:draft|card|number|no\.?|is|now|send|sent)[\s:=#-]+)*"
                   r"(%s(?:(?:\s*[,&/]\s*|\s+)(?:(?:and|or)\s+)?%s)*)"
                   r"(?!\s*(?:messages?|files?|drafts?|cards?|attachments?|times?|minutes?|min|hours?|days?|seconds?|of|"
                   r"priority|reason|goal|concern|problem|thing|(?:(?:more|new)\s+)?(?:replies|e?mails|texts|notes|comments|"
                   r"reminders|links|photos|images|screenshots|invites|people|questions|pages|words|lines|reactions|"
                   r"documents|tickets))\b|[:.]\d|-\d\d-)" % (_N, _N), re.I)
READY_REF = re.compile(r"(?<![\w/])(?<!pr )(?<!prs )(?<!issue )(?<!request )#([1-9][0-9]{0,8})\s+(?:is|are)\s+"
                       r"(?:ready|verified|staged|waiting)\b", re.I)
LIST = re.compile(r"(\A|[:.;!?]\s*\n|\n\s*\n)\s*\d+[.)]\s")  # "1. " at the start of a list is no draft number
CARD = desk.READY + ("sent", "delivery-unclear")
TTL = 2 * 60 * 60  # fleet_outbox.AUTHORITY_TTL


def stamp(m):
    """Hash of what a send N is tied to besides desk.what: the revision, the mentions and the attached files. Files go by
    size and change time, so a message is checked without reading them."""
    files = []
    for path in m.get("attachments") or []:
        try:
            st = os.stat(path)
            files.append([st.st_size, st.st_mtime_ns])
        except (OSError, TypeError, ValueError):
            files.append(None)
    return hashlib.sha256(json.dumps([m.get("sendRevision"), m.get("mentions"), files]).encode()).hexdigest()


def fresh(at):
    try:
        t = calendar.timegm(time.strptime(str(at)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return False
    return 0 <= time.time() - t < TTL


def current(m, last=None):
    """The number of the card that shows what is in this draft now and that its send N (or sent N) still counts for, or
    None. last is the newest approval of that card: one that is used up, or too old, ends its number."""
    shown = m.get("sendPreview") or {}
    number = shown.get("number")
    if type(number) is not int or m.get("state") not in CARD or shown.get("what") != desk.what(m):
        return None
    if m["state"] in desk.READY and shown.get("way") == "send":
        if shown.get("stamp") != stamp(m) or not fresh((last or shown).get("at")):
            return None
        if last and (last.get("used") or last.get("voided") or last.get("outcome")):
            return None
    return number


def current_label(m, last=None):
    """The label (3, 3b) of the current card, or None: what the human types after send or sent."""
    return desk.label(m.get("sendPreview") or {}) if current(m, last) else None


#: send 3b or sent 3b: the words that name one version of a card (#950)
TYPED = re.compile(r"(?<![\w.-])(?:re)?sen[dt][\s:=#-]+#?([1-9][0-9]{0,8}(?:[b-z](?:[1-9][0-9]*)?)?)(?![\w-])", re.I)


def approvals(state_dir):
    """(draft id, card version) -> its newest approval row. A damaged line is skipped: sends refuse on it themselves."""
    out = {}
    try:
        with open(os.path.join(state_dir, "outbox", "approvals.jsonl"), "rb") as f:
            for raw in f:
                try:
                    row = json.loads(raw)
                    out[row["id"], row.get("version")] = row
                except (ValueError, KeyError, TypeError, RecursionError):
                    continue
    except FileNotFoundError:
        pass
    return out


def last_of(mid, m, rows):
    return rows.get((mid, (m.get("sendPreview") or {}).get("version")))


def say(mid, m, rows=None):
    """The sentence every refusal of an old number ends in."""
    number = current_label(m, last_of(mid, m, rows or {}))
    return ("the current number is %s" % number if number else
            "it has no current number until DECIDE shows its card (fleet outbox preview %s --card)" % mid)


def ledger(state_dir):
    try:
        with open(os.path.join(state_dir, "outbox", "ledger.json"), encoding="utf-8") as f:
            return {k: v for k, v in json.load(f).items() if isinstance(v, dict)}
    except FileNotFoundError:
        return {}


def mentioned(mid, text):
    return re.search(r"(?<![\w.:@-])%s(?![\w@-]|[.:]\w)" % re.escape(mid), text)


def find(text, ids=()):
    """The draft numbers a text names. Markdown around them doesn't hide them, and an id such as draft-1 is no number."""
    for mid in sorted(ids, key=len, reverse=True):
        if not mid.isdigit() and re.search(r"[0-9]", mid) and mid in text:
            text = re.sub(r"(?<![\w.:@-])%s(?![\w@-]|[.:]\w)" % re.escape(mid), " ; ", text)
    text = LIST.sub(r"\1 ; ", text.replace("\\n", "\n"))
    text = re.sub(r"[\[\]()]", " ", re.sub(r"[`*_~\"'\u201c\u201d\u2018\u2019]", "", text))
    out = [int(n) for n in READY_REF.findall(text)]
    for found in NAMED.findall(text):
        out += [int(n) for n in re.findall(r"(?<![0-9a-z])[1-9][0-9]*", found, re.I)]
    return out


def pairs(text, named, asked):
    """[(id, number)] when every part of the text that names a number names exactly one draft with it, else []: "d is
    send 2 and e is send 1"."""
    out = []
    for part in re.split(r"[,;\n]|\.\s|\band\b", text):
        ids = [mid for mid in named if mentioned(mid, part)]
        bare = part
        for mid in ids:
            bare = re.sub(r"(?<![\w.:@-])%s(?![\w@-]|[.:]\w)" % re.escape(mid), " ", bare)
        here = {int(n) for n in re.findall(r"(?<![\w.-])#?([1-9][0-9]{0,8})(?![\w-])", re.sub(r"[`*_~]", "", bare))} & asked
        if here and len(ids) != 1:
            return []
        out += [(ids[0], n) for n in here]
    return out


def wrong(text, state_dir):
    """Which draft numbers in a text aren't current, and what is, or None. A draft named by its id binds the number to
    that draft."""
    if not re.search(r"[1-9]", text):
        return None
    try:
        drafts = ledger(state_dir)
        rows = approvals(state_dir)
    except (OSError, ValueError, AttributeError, RecursionError):
        return ("the outbox ledger can't be read, so the draft number in it can't be checked; name the draft by its id only"
                if find(text) else None)
    asked = set(find(text, drafts))
    if not asked:
        return None
    numbers = {mid: current(m, last_of(mid, m, rows)) for mid, m in drafts.items()}
    named = {mid for mid in drafts if mentioned(mid, text)}
    holders = {n: mid for mid, n in numbers.items() if n}
    old = {n for n in asked if n not in holders or (named and holders[n] not in named)}
    old |= {n for mid, n in pairs(text, named, asked) if holders.get(n) != mid}
    labels = {mid: current_label(m, last_of(mid, m, rows)) for mid, m in drafts.items()}
    # issue #950: send 3 written when the card shown now is 3b names an old version of that draft
    worn = sorted({typed.lower() for typed in TYPED.findall(re.sub(r"[`*_~]", "", text))
                   if int(re.match(r"[0-9]+", typed)[0]) in holders and int(re.match(r"[0-9]+", typed)[0]) not in old
                   and labels.get(holders[int(re.match(r"[0-9]+", typed)[0])]) != typed.lower()})
    if not old and not worn:
        return None
    about = sorted(named) or sorted(mid for mid, m in drafts.items() if m.get("state") in desk.READY)
    now = ["the current number of %s is %s" % (mid, labels[mid]) if labels[mid] else
           "%s has no current number until DECIDE shows its card" % mid for mid in about[:10]]
    return "draft number %s is not current%s" % (", ".join([str(n) for n in sorted(old)] + worn),
                                                  ": " + "; ".join(now) if now else "")


def check(sender, roster, state_dir, *texts):
    """Refuse a message or a call of OUTBOX that names an old number. Every other sender is let through."""
    if is_outbox(sender, roster):
        why = wrong("\n".join(x for x in texts if isinstance(x, str)), state_dir)
        if why:
            raise ValueError("not sent: %s. Let the kit write that line: fleet outbox tell ID" % why)


def is_outbox(name, roster):
    return name == "OUTBOX" or (roster.get(name) or {}).get("role") == "outbox"


def line(mid, m, note="", rows=None, unread=False, held=""):
    number = current_label(m, last_of(mid, m, rows or {}))
    copies = (m.get("sendPreview") or {}).get("way") != "send"
    return "[outbox ready] %s is %s. %s%s" % (
        mid, m["state"], "It can't be sent now: %s." % held.replace("hold: ", "", 1) if held else "It has no current card: fleet outbox preview %s --card shows it and gives its number." % mid
        if not number else "The chat couldn't be read for card %s, so it can't be sent yet: fleet outbox preview %s --card "
        "makes a new one." % (number, mid) if unread else "Its card is number %s: the human copies it, sends it and types sent %s." % (number, number)
        if copies else "Its card is number %s: the human types send %s for exactly that text." % (number, number),
        " " + note if note else "")
