"""The one label every call starts with (issue #1052): NEW, SEEN BEFORE, CHANGED, BACK or FOLLOW-UP.

call_label() is pure: a store row, the other store rows and the record of showings in, {kind, label, short, line} out.
Nothing an asker writes can set a label. First match wins:

  back       BACK                   the call was answered and reopened, or it repeats a call answered before it opened
  changed    CHANGED (2nd version)  what it asks differs from the version last shown
  seen       SEEN BEFORE            this version was shown before
  follow-up  FOLLOW-UP to Q12       never shown, and its checked `followUpTo` names an answered call
  unknown    OPEN SINCE 2030-01-02  opened before showings were counted and none counted yet; may have been seen
  new        NEW                    everything else

A drawer calls labels(rows) for its open rows, draws, and then, only when reached_human() says so, record(rows shown).
The showings are in $FLEET_STATE/decisions-shown.json, never in the row: decision_version, the view receipts and the
page's file watch read the row and must not move because a call was drawn.

  {"since": ISO, "typed": ISO, "calls": {"Q12": {"n", "rev", "at", "before": {"n", "rev"}}}}

n: showings of this version. at: the newest counted one. before: n and rev as they were before it. The same version
drawn again within WINDOW of `at` is a redraw: it adds nothing and keeps the label of that showing, so NEW doesn't turn
into SEEN BEFORE under the human's eyes. typed: when the human last typed something at the desk. The desk also redraws
its cards when a lane or a timer wakes it, with nobody looking, so a card counts there the first time its version is
drawn, and after that only within TYPED of the human's own input.
"""
import datetime
import fcntl
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_mesh as mesh  # noqa: E402
import fleet_revisions as revisions  # noqa: E402
import fleet_stale as stale  # noqa: E402

SHOWN_FILE = "decisions-shown.json"
WINDOW = datetime.timedelta(minutes=30)
TYPED = datetime.timedelta(minutes=10)
KEEP = datetime.timedelta(days=90)  # a call not shown for this long loses its record
NOT_SHOWN = "FLEET_NOT_SHOWN"  # set by a caller that redraws on a timer; it can only refuse a count
ANSWERED = ("answered", "answered-elsewhere")
CLIP = 100  # characters of an answer or an option quoted in a line
NOT_COUNTED = "earlier showings weren't counted"


# ---------------------------------------------------------------- the label

def call_label(row, store=None, shown=None, now=None):
    """The label of one call: {"kind", "label", "short", "line"}. `store` is index(rows), `shown` is load(). `label` goes
    in front of the call, `line` (or None) under it, `short` is the label for a one-line list. Writes nothing."""
    store, shown, now = store or index(()), shown or {}, now or stale.utcnow()
    seen = _seen(row, shown, now)
    change = _changes(row, seen["rev"]) if seen else ""
    follow = _follow_up(row, store)
    back = _back(row, store)
    if back:
        return _out("back", "BACK", "; ".join(filter(None, [
            back, change and "since you last saw it: " + change, follow and not re.search(r"\b%s\b" % re.escape(follow[2]), back)
            and follow[0] + ", " + follow[1]])))
    tail = "; follow-up to %s, %s" % (follow[2], follow[1]) if follow else ""
    if change:
        return _out("changed", "CHANGED (%s version)" % _nth(revisions.current_rev(row)),
                    "since you last saw it: " + change + tail, "CHANGED v%d" % revisions.current_rev(row))
    if seen:
        n, least = seen["n"], _uncounted(row, shown)
        return _out("seen", "SEEN BEFORE", "same question (shown %s%d time%s, not answered yet)%s" % (
            "at least " if least else "", n, "" if n == 1 else "s", tail),
            "SEEN BEFORE %dx%s" % (n, "+" if least else ""))
    if follow:
        return _out("follow-up", follow[0], follow[1], "FOLLOW-UP " + follow[2])
    if _uncounted(row, shown):
        at = stale.parse_iso(row.get("at"))
        return _out("unknown", "OPEN SINCE " + at.strftime("%Y-%m-%d") if at else "OPEN, date unknown", NOT_COUNTED,
                    "OPEN SINCE " + at.strftime("%m-%d") if at else "OPEN")
    return _out("new", "NEW")


def _out(kind, label, line=None, short=None):
    return {"kind": kind, "label": label, "short": short or label, "line": line or None}


def _nth(n):
    return "%d%s" % (n, "th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


def _quote(text):
    text = "".join(c if c.isprintable() else " " for c in str(text))
    text = " ".join(text.split())
    return '"%s"' % (text if len(text) <= CLIP else text[:CLIP - 1].rstrip() + "…")


def _when(at):
    t = stale.parse_iso(at) if isinstance(at, str) else None
    return " on " + t.strftime("%Y-%m-%d %H:%M UTC") if t else ""


def _uncounted(row, shown):
    """Opened before the record of showings began, so what was shown until then is unknown."""
    since, at = stale.parse_iso(shown.get("since")), stale.parse_iso(row.get("at"))
    return bool(since and (at is None or at < since))


def text(label):
    """`LABEL: line`, or the label alone. What a card and `ll` print above the call."""
    return label["label"] + (": " + label["line"] if label["line"] else "")


class index:
    """The store rows a label may refer to. answer(row) is the current answer text of a closed call; None when it has
    none or it can't be verified."""

    def __init__(self, rows, answer=None):
        self.by_id, self.by_question = {}, {}
        self.answer = answer or (lambda row: row.get("answer"))
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            self.by_id[row["id"]] = row
        for row in list(self.by_id.values()):
            for alias in row["aliases"] if isinstance(row.get("aliases"), list) else ():
                if isinstance(alias, str):
                    self.by_id.setdefault(alias, row)
        for row in list(self.by_id.values()):
            if row.get("status") in ANSWERED and isinstance(row.get("question"), str):
                same = self.by_question.setdefault(_question(row), [])
                if row not in same:
                    same.append(row)


def _question(row):
    return " ".join(str(row.get("question") or "").split()).casefold()


def _asked(row):
    """What makes two calls the same call: the option texts and the subject, next to the question."""
    subject = row.get("subject") if isinstance(row.get("subject"), dict) else {}
    texts = [" ".join(o["text"].split()).casefold() for o in mesh.option_list(row)]
    return texts, str(subject.get("ref") or "").casefold(), str(subject.get("headSha") or "")


def _back(row, store):
    """The line of a call the human already answered, or None."""
    for entry in reversed(row.get("earlierAnswers") or []):
        if not isinstance(entry, dict) or not entry.get("answer"):
            continue
        status = entry.get("status")
        if status and status not in ANSWERED:  # closed as overtaken: nobody answered
            continue
        # A row reopened before #1052 has no status: the words are kept, but not whose they were.
        return "%s %s%s; asked again: %s" % (
            "you answered this:" if status else "answered before:", _quote(entry["answer"]), _when(entry.get("answeredAt")),
            _plain(entry.get("why")) or "no reason was kept")
    at = stale.parse_iso(row.get("at"))
    if row.get("splitFrom") or not at or not _question(row):
        return None
    hits = []
    for old in store.by_question.get(_question(row)) or []:
        when = stale.parse_iso(old.get("answeredAt"))
        if old["id"] != row["id"] and when and when <= at and _asked(old) == _asked(row):
            hits.append((when, old))
    if not hits:
        return None
    old = max(hits, key=lambda hit: hit[0])[1]
    answer = store.answer(old)
    return "you answered this as %s%s%s; asked again: %s opened it as a new call" % (
        old["id"], ": " + _quote(answer) if answer else " (its answer can't be read)", _when(old.get("answeredAt")),
        _plain(row.get("from")) or "someone")


def _plain(text):
    return _quote(text)[1:-1] if isinstance(text, str) and text.strip() else ""


def _follow_up(row, store):
    """(label, what was picked, parent id) of a call that names the answered call it grew out of, or None."""
    parent = row.get("followUpTo")
    if not isinstance(parent, str) or not parent:
        return None
    old, answer = store.by_id.get(parent), None
    if not old:  # the store has no such call, so the row's word for it is worth nothing
        return None
    if old.get("status") in ANSWERED:
        answer = store.answer(old)
    else:  # reopened since
        answer = next((e.get("answer") for e in reversed(old.get("earlierAnswers") or [])
                       if isinstance(e, dict) and e.get("status") in ANSWERED), None)
        if not answer:
            return None
    picked = "its answer can't be read"
    if answer:
        picked = ("you picked " if re.match(r"[a-z]:", str(answer)) else "you answered ") + _quote(answer)
    return "FOLLOW-UP to " + parent, picked, parent


# ---------------------------------------------------------------- what changed

def _changes(row, rev):
    """One plain line on how what the call asks now differs from version `rev`; "" when it doesn't. A reworded summary
    alone asks nothing new (issue #996)."""
    if rev >= revisions.current_rev(row):
        return ""
    if any(not isinstance(e, dict) or not isinstance(e.get("old") or {}, dict) for e in row.get("revisions") or []):
        return "it was revised"
    old, out = revisions.as_of_rev(row, rev), []
    if str(old.get("question") or "").split() != str(row.get("question") or "").split():
        out.append(_question_change(str(old.get("question") or ""), str(row.get("question") or "")))
    out += _option_changes(mesh.option_list(old), mesh.option_list(row))
    if not out and old.get("options") != row.get("options"):
        out.append("an option's details")
    if (old.get("claims") or []) != (row.get("claims") or []):
        out.append("the facts behind it")
    if (old.get("pr") or {}) != (row.get("pr") or {}):
        out.append("the PR's facts")
    return "; ".join(out)


def _question_change(old, new):
    diff = [part for part in revisions.word_diff(old, new) if part[0] != "="]
    text = {op: words for op, words in diff}
    if len(diff) <= 2 and len(text) == len(diff) and all(len(words) <= CLIP for words in text.values()):
        if len(text) == 2:
            return "the question said %s, now %s" % (_quote(text["-"]), _quote(text["+"]))
        return "the question %s" % ("adds " + _quote(text["+"]) if "+" in text else "drops " + _quote(text["-"]))
    return "the question is reworded"


def _option_changes(old, new):
    was, now, out = {o["letter"]: o for o in old}, {o["letter"]: o for o in new}, []
    for letter, option in now.items():
        before = was.get(letter)
        if before is None:
            out.append("option %s is new" % letter)
        elif before["text"].split() != option["text"].split():
            out.append("option %s was %s" % (letter, _quote(before["text"])))
        elif (before.get("downside") or "") != (option.get("downside") or ""):
            out.append("option %s has another downside" % letter)
    out += ["option %s is gone" % letter for letter in was if letter not in now]
    recs = [next((o["letter"] for o in side if o.get("rec")), None) for side in (old, new)]
    if recs[0] != recs[1]:
        out.append("the rec moved from %s to %s" % tuple(rec or "none" for rec in recs))
    return out


# ---------------------------------------------------------------- what was shown

def _record_of(row, shown):
    """The usable record of a call. A copy split off a joined call (#925) has what was shown of the original."""
    calls = shown.get("calls") if isinstance(shown.get("calls"), dict) else {}
    entry = calls.get(row.get("id")) or calls.get(row.get("splitFrom"))
    rev = revisions.current_rev(row)
    if not isinstance(entry, dict) or not _count(entry):
        return None
    if entry["rev"] > rev:  # the original moved on after the split
        entry = entry.get("before")
        return entry if isinstance(entry, dict) and _count(entry) and entry["rev"] <= rev else None
    return entry


def _count(entry):
    return all(type(entry.get(key)) is int and entry[key] > 0 for key in ("n", "rev"))


def _redraw(row, entry, now):
    """Whether drawing the call now repeats its last counted showing."""
    at = stale.parse_iso(entry.get("at"))
    return bool(at and now - at < WINDOW and not _changes(row, entry["rev"]))


def _seen(row, shown, now):
    """{"n", "rev"} as of the last showing before the current one, or None."""
    entry = _record_of(row, shown)
    if entry and _redraw(row, entry, now):
        entry = entry.get("before")
    return entry if isinstance(entry, dict) and _count(entry) else None


def add_showings(shown, rows, now, redraw=False):
    """`shown` with one draw of `rows` added. Pure. redraw: the view may be drawn again without the human asking."""
    typed = stale.parse_iso(shown.get("typed"))
    asked = not redraw or bool(typed and now - typed < TYPED)
    stamp, calls = stale.iso(now), {}
    for cid, entry in (shown.get("calls") or {}).items():
        at = stale.parse_iso(entry.get("at")) if isinstance(entry, dict) else None
        if at and now - at < KEEP:
            calls[cid] = entry
    for row in rows:
        entry = _record_of(row, dict(shown, calls=calls))
        if entry and _redraw(row, entry, now):
            continue
        same = entry and not _changes(row, entry["rev"])
        if same and not asked:
            continue
        calls[row["id"]] = {"n": entry["n"] + 1 if same else 1, "rev": revisions.current_rev(row), "at": stamp,
                            **({"before": {"n": entry["n"], "rev": entry["rev"]}} if entry else {})}
    return dict(shown, since=shown.get("since") or stamp, calls=calls)


def shown_path():
    return os.path.join(mesh.state_dir(), SHOWN_FILE)


def load(now=None):
    """The record of showings. Missing or damaged: nothing was counted until now."""
    try:
        with open(shown_path(), encoding="utf-8") as source:
            shown = json.load(source)
        if isinstance(shown, dict) and isinstance(shown.get("calls"), dict) and stale.parse_iso(shown.get("since")):
            return shown
    except (OSError, ValueError, RecursionError):
        pass
    return {"since": stale.iso(now or stale.utcnow()), "calls": {}}


def labels(rows, store_rows, now=None):
    """{id: call_label} for `rows`. store_rows: every store row, for earlier and parent calls. Reads, never writes."""
    now, amendments = now or stale.utcnow(), []

    def answer(row):
        try:
            if not amendments:
                amendments.append(mesh.answer_log())
            return (mesh.effective_answer_row(row, amendments[0]) or {}).get("answer")
        except (OSError, ValueError):
            return None
    shown, store, out = load(now), index(store_rows, answer), {}
    for row in rows:
        try:
            out[row["id"]] = call_label(row, store, shown, now)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):  # a damaged row still draws
            out[row["id"]] = _out("unknown", "OPEN", "its history can't be read")
    return out


def reached_human():
    """Whether what this process prints is put in front of the human: DECIDE's own commands, or a shell with no lane name
    that prints to a terminal. A lane, a side run, a pipe and a polled panel (it sets NOT_SHOWN) are not."""
    if os.environ.get(NOT_SHOWN):
        return False
    if not mesh.human_caller(allow_decide=True):
        return False
    try:
        return bool(os.environ.get("FLEET_NAME")) or sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def record(rows, now=None, redraw=False, typed=False):
    """Count one draw of `rows`. Call it after the draw, and only when the human saw it. redraw: this view also draws
    itself again when nobody asked (the desk's cards). typed: the human typed this command; with no rows it only notes
    that. Never raises and never waits long: a showing that can't be saved is not counted. Returns whether it was
    saved."""
    if not rows and not typed:
        return False
    try:
        now = now or stale.utcnow()
        with _lock() as held:
            if not held:
                return False
            shown = load(now)
            after = add_showings(dict(shown, typed=stale.iso(now)) if typed else shown, rows, now, redraw)
            if after != shown or not os.path.exists(shown_path()):
                mesh._atomic_write(shown_path(), json.dumps(after) + "\n")
        return True
    except Exception as exc:  # the display is already out; a lost count must not turn it into a failure
        mesh.log("showing not counted: %s" % type(exc).__name__)
        return False


def start(at):
    """Begin the record with the first call opened under it (`at`), so that call's history is known to be complete."""
    if os.path.exists(shown_path()):
        return
    try:
        now, opened = stale.utcnow(), stale.parse_iso(at)
        since = opened if opened and datetime.timedelta(0) <= now - opened < datetime.timedelta(minutes=1) else now
        with _lock() as held:
            if held and not os.path.exists(shown_path()):
                mesh._atomic_write(shown_path(), json.dumps({"since": stale.iso(since), "calls": {}}) + "\n")
    except Exception as exc:
        mesh.log("record of showings not started: %s" % type(exc).__name__)


class _lock:
    """The showings lock, or False after a fifth of a second."""

    def __enter__(self):
        os.makedirs(mesh.state_dir(), exist_ok=True)
        self.file = open(shown_path() + ".lock", "a")
        for _ in range(10):
            try:
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                time.sleep(0.02)
        return False

    def __exit__(self, *exc):
        self.file.close()
