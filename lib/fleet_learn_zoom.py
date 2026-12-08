"""fleet learn brief (the page), subject and replace: where each thing stands, on one page (issue #394).

The page is computed from the ledger on every run and writes nothing. Each line is words from one row's quote and
carries that row's id and date (--subject: its origin and source too). Commits, requirement ids and call numbers in
brackets are left out of a line; "..." says the source goes on. Only a confirmed row can say how things stand, what was decided or
what is open; a heard row is listed apart as "heard, not decided", whatever its kind or tags.

LEARN keeps two small things no source can derive, in zoom.jsonl (append-only, kept by rebuild, keyed by source key):
the subject map (which topics, lanes, repos, tags or rows belong to "Garden app") and the replaced rows (L12 is out
of date, L40 says how it is now).

Python 3.9+ stdlib only. Reads and writes only through lib/fleet_learn.py.
"""
import datetime
import fnmatch
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_learn as fl  # noqa: E402
import fleet_learn_lesson as les  # noqa: E402

FILE = "zoom.jsonl"
SECTIONS = ("about", "stands", "decided", "open", "heard")
PAGE_SUBJECTS = 10
PAGE_WORDS = 600  # the page stops adding subjects here and names the rest; brief --subject has everything
FOOT_WORDS = 110  # kept free for the lines after the subjects
PAGE_LINES = {"about": 0, "stands": 1, "decided": 1, "open": 1, "heard": 0}
NEEDS_MAX = 5  # open calls on the page
ONE_LINES = {"about": 1, "stands": 10, "decided": 10, "open": 10, "heard": 10}  # brief --subject
LINE_MAX = 150
FACT_MAX = 240  # where it stands: the next sentences too while they fit, they say how it ended
CHOICE_MAX = 320  # decided: the same, so the human's own words are in it
ASKED_MAX = 80  # the question on a decision line
WEEK = datetime.timedelta(days=7)  # older than this, an open line or a decision is not on the page
NEWS = datetime.timedelta(days=3)  # a subject with no news since is a name on the page, plus what is open on it
NAMES_MAX = 12

_SENT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])|\n+")
_OPEN_RE = re.compile(
    r"\b(?:untested|unverified|unresolved|not yet|not (?:\w+ ){1,3}yet|not tested|not tried|not covered|not verified|not (?:done|built|wired|live)"
    r"|still (?:not|needs?|open|to \w+|missing|waiting|broken|fails?)|pending|paused|on hold|blocked"
    r"|waiting (?:on|for)|todo|to be decided|at risk)\b(?!-)", re.I)
_CLOSED_RE = re.compile(r"\b(?:no longer|nothing(?: is)?|none(?: is| are)?|no|not|never)\s+"
                        r"(?:pending|blocked|paused|on hold|untested|unresolved|waiting|at risk)\b", re.I)
_JSON_STR_RE = re.compile(r'"([^"\\]+)"')
_WHY_RE = re.compile(r"\b(?:because|so that)\b[^.!?\n]*", re.I)
_FRAGMENT_RE = re.compile(r"^(?:it|both|they|this|that|these|those|he|she|still|needs?|not)\b", re.I)
_SHA = r"(?<![/\w-])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b"
_REQ = r"\b[A-Z]{2,6}-\d+(?:\.\d+)+\b"  # FR-05.9; a ticket (AB-12) stays
_LIST = r"(?:%s)(?:(?:,? and |, | to )(?:%s))*"
_SHAS_RE = re.compile(r"(?:\s+(?:at|in|commit))?\s*" + _LIST % (_SHA, _SHA))
_REQS_RE = re.compile(_LIST % (_REQ, _REQ) + r"\s*")
_ID_RE = re.compile(_SHA + "|" + _REQ)
_CALLS_RE = re.compile(r"^(?:Q\d+(?:\s[a-z])?(?:\s*[,/]\s*|$))+$")
_WORDS_RE = re.compile(r"\b(?:words|verbatim)\s*:\s*\"([^\"]+)\"", re.I)
_DESK_RE = re.compile(r"\bDECIDE's call\b|\bnot (?:his|her|their|the human's) words\b", re.I)
_PICKS_RE = re.compile(r"\b\d+\s?-?[a-z]\b", re.I)
_NOT_A_NAME_RE = re.compile(r"^(?:[#vVqQ]?\d[\d.]*|)$")


# ---------------------------------------------------------------- kept records

def _records():
    return [r for r in fl.mesh._parse_lines(fl._p(FILE)) if isinstance(r, dict) and r.get("op")]


def _keep(now, **rec):
    with fl._Lock():
        return fl._append(FILE, dict(rec, at=fl._iso(fl._now(now))))


def subject_map():
    """[{name, match, about}] in the order first set; the latest record per name (case-insensitive) wins."""
    out = {}
    for r in _records():
        k = str(r.get("name") or "").lower()
        if r["op"] == "subject" and k:
            out[k] = {"name": r["name"], "match": list(r.get("match") or []), "about": r.get("about")}
        elif r["op"] == "subject-remove":
            out.pop(k, None)
    return list(out.values())


def _named(name):
    return next((s for s in subject_map() if s["name"].lower() == (name or "").strip().lower()), None)


def set_subject(name, match=(), about_row=None, now=None):
    """Add patterns to a subject (made when new), or set the row that says what it is."""
    fl.learn_or_human("set a subject")
    name = " ".join(fl._need(name, "subject name").split())
    old = _named(name) or {"name": name, "match": [], "about": None}
    pats = old["match"] + [m.strip() for m in match or () if m.strip() and m.strip() not in old["match"]]
    about = old["about"]
    if about_row:
        r = fl.item(about_row)
        if r.get("status") != "confirmed":
            raise fl.Refused("%s is %s; only a confirmed row can say what a subject is" % (about_row, r.get("status")))
        about = fl.skey(r)
    if not pats:
        raise fl.Refused("subject %r needs --match PATTERN (a topic, lane, repo, tag or row id; * matches any)" % name)
    _keep(now, op="subject", name=old["name"], match=pats, about=about)
    return _named(name)


def remove_subject(name, now=None):
    fl.learn_or_human("remove a subject")
    s = _named(name)
    if not s:
        raise fl.Refused("no subject %r (fleet learn subject list shows them)" % name)
    _keep(now, op="subject-remove", name=s["name"])


# ---------------------------------------------------------------- replaced rows

def _replacements():
    """old skey -> new skey, the latest record per old row."""
    out = {}
    for r in _records():
        if r["op"] == "replace" and r.get("skey") and r.get("with"):
            out[r["skey"]] = r["with"]
        elif r["op"] == "replace-undo":
            out.pop(r.get("skey"), None)
    return out


def replaced():
    """lid -> the lid that replaced it, for live auto rows. A replacement counts only while its row is confirmed (a
    superseded one passes on to its successor): drop the new row and the old one is back."""
    reps = _replacements()
    if not reps:
        return {}
    every = {r["lid"]: r for r in fl.items(include_retired=True)}
    km = fl._key_map()
    out = {}
    for r in every.values():
        if r.get("status") not in fl.LIVE or fl.stack_of(r) == "manual":
            continue
        new, hops = every.get(km.get(reps.get(fl.skey(r)))), set()
        while new and new.get("status") == "superseded" and new["lid"] not in hops:
            hops.add(new["lid"])
            new = every.get(new.get("supersededBy"))
        if new and new.get("status") == "confirmed" and new["lid"] != r["lid"]:
            out[r["lid"]] = new["lid"]
    return out


def replace(lid, with_lid, now=None):
    """Row `lid` is out of date and `with_lid` says how it is now: the old row leaves the page and its cards retire."""
    fl.learn_or_human("replace a row")
    old, new = fl.item(lid), fl.item(with_lid)
    if lid == with_lid:
        raise fl.Refused("%s can't replace itself" % lid)
    if old.get("status") not in fl.LIVE:
        raise fl.Refused("%s is already %s" % (lid, old.get("status")))
    if fl.stack_of(old) == "manual":
        raise fl.Refused("%s is on the manual stack: the human asked for it, so only they drop it" % lid)
    if new.get("status") != "confirmed":
        raise fl.Refused("%s is %s; only a confirmed row replaces another" % (with_lid, new.get("status")))
    reps, k, hops = _replacements(), fl.skey(new), set()
    if k == fl.skey(old):
        raise fl.Refused("%s and %s are the same source and words" % (lid, with_lid))
    while k in reps and k not in hops:
        hops.add(k)
        k = reps[k]
        if k == fl.skey(old):
            raise fl.Refused("%s already replaces %s; undo that first" % (lid, with_lid))
    _keep(now, op="replace", skey=fl.skey(old), **{"with": fl.skey(new)})
    fl.make_cards(now)


def undo_replace(lid, now=None):
    """Bring a replaced row back with its cards: the same ids, schedules and reviews."""
    fl.learn_or_human("undo a replace")
    r = fl.item(lid)
    if fl.skey(r) not in _replacements():
        raise fl.Refused("%s is not replaced" % lid)
    _keep(now, op="replace-undo", skey=fl.skey(r))
    fresh = {c["cid"] for c in fl.make_cards(now)}
    if not fresh:
        return
    run = fl.scheduler()  # a rebuild made no card while the row was replaced: replay its reviews, as rebuild does
    with fl._Lock():
        cs = fl._cards()
        for c in cs:
            if c["cid"] not in fresh:
                continue
            for rv in fl.mesh._parse_lines(fl._p("reviews.jsonl")):
                at = fl._parse_ts(rv.get("at"))
                if rv.get("ckey") == fl.ckey(c) and at and rv.get("rating") in fl.RATINGS:
                    c["sched"] = run(c.get("sched") or {}, rv["rating"], at)
        fl._save_cards(cs)


def retire_replaced(cs, teach):
    """make_cards' hook (it holds the lock): a replaced row is not taught and its live row cards retire with the mark
    `replaced`; cards with that mark whose row is back come back as they were. -> changed"""
    gone, changed = replaced(), False
    for lid in gone:
        teach[lid] = False
    for c in cs:
        if c.get("format") == fl.OUTCOME:
            continue  # outcome cards follow their member rows
        if c.get("lid") in gone and not c.get("retired"):
            c["retired"] = c["replaced"] = True
            changed = True
        elif c.get("replaced") and c.get("lid") not in gone:
            del c["replaced"]
            c.pop("retired", None)
            changed = True
    return changed


# ---------------------------------------------------------------- which subject a row is on

def _repo_of(r):
    s = r.get("source") or {}
    for t in (fl.topic_of(r), str(s.get("itemRef") or ""), str(s.get("ref") or "") if s.get("type") == "release" else ""):
        m = re.match(r"^([\w.-]+/[\w.-]+)[#@]", t)
        if m:
            return m.group(1)
    return fl.topic_of(r) if fl._entity_kind(fl.topic_of(r))[0] == "repo" else ""


def _derived(r):
    """The subject of a row no pattern matches: its part-of root, its repo, its plain topic name, or its lane.
    None when all it has is a number, a version, a ticket id or its own source ref."""
    t = fl.topic_of(r)
    up = fl.ancestors(t)
    name = up[-1] if up else _repo_of(r) or t
    if _NOT_A_NAME_RE.match(name) or fl._entity_kind(name)[0] in ("ticket", "release") \
            or name == str((r.get("source") or {}).get("ref")):
        return fl.item_lane(r)
    return name


def subject_of(r, smap):
    """(name, mapped). The longest matching pattern wins, a row id first, so a row is on one subject only."""
    names = [x.lower() for x in [fl.topic_of(r), fl.item_lane(r) or "", _repo_of(r)] + list(r.get("tags") or []) if x]
    best = None
    for s in smap:
        for p in s["match"]:
            pl = p.lower()
            if pl == r["lid"].lower():
                return s["name"], True
            if any(fnmatch.fnmatchcase(n, pl) for n in names) and (best is None or len(p) > best[0]):
                best = (len(p), s["name"])
    return (best[1], True) if best else (_derived(r), False)


# ---------------------------------------------------------------- lines

def _taught(r):
    """The one place that asks whether a row is worth the human's time: a taught row (#396), or a heard line that is
    not call chatter, which the page only ever lists as heard."""
    return fl.recordable(r)[0] == "teach" if r.get("status") == "heard" else fl.is_taught(r)


def _sentences(r):
    """The quote's sentences, verbatim. A goal row can hold its entry as JSON: then the sentences inside it."""
    q = r.get("quote") or ""
    if q.lstrip().startswith("{"):
        q = "\n".join(x for x in _JSON_STR_RE.findall(q) if len(x.split()) > 2)
    return [" ".join(re.sub(r"^\s*[-*]\s+", "", s).split()) for s in _SENT_RE.split(q) if s and s.strip(" -*\n")]


def _is_open(s):
    return bool(_OPEN_RE.search(_CLOSED_RE.sub(" ", s)))


def _open_parts(r):
    """The clauses that say something is open. One too long for a line starts later, so the open word is in it."""
    out = []
    for s in _sentences(r):
        for part in s.split("; "):
            if not _is_open(part):
                continue
            end = _OPEN_RE.search(part).end()
            if end > LINE_MAX:
                part = part[end - LINE_MAX // 2:].split(" ", 1)[-1]
            out.append(part)
    return out


def _plain(text):
    """text without what only a lane can read: commits, requirement ids, call numbers in brackets, half a bracket."""
    def inside(m):
        keep = [p.strip() for p in m.group(1).split(";") if not _ID_RE.search(p) and not _CALLS_RE.match(p.strip())]
        return "(%s)" % "; ".join(keep) if keep else ""
    t = _half(re.sub(r"\(([^()]*)\)", inside, text))
    t = _REQS_RE.sub("", _SHAS_RE.sub("", t))
    t = re.sub(r"\s+([.,;:)]+)(?=\s|$)", r"\1", " ".join(t.split()))
    return t if len(t.split()) > 1 else text


def _half(t):
    i = t.rfind("(")
    if i > t.rfind(")") and len(t[:i].split()) > 1:
        t = t[:i].rstrip()
    if t.count(")") > t.count("("):
        t = t.replace(")", "", 1)
    return t


def _line(r, text, at, most=LINE_MAX, cut=False, **more):
    """text is words from r's quote, in their order; `cut` says the source goes on."""
    text = _plain(text)
    if len(text) > most:
        cut = True
        text = _half(text[:most].rsplit(" ", 1)[0]).rstrip(",;:- ")
    return dict({"lid": r["lid"], "text": text, "cut": cut, "origin": r.get("origin"), "source": les._src(r.get("source")),
                 "asked": " ".join((r.get("title") or "").split()), "at": at}, **more)


def _fact(r):
    """How it stands: the curated `what` when the quote backs it, else the first sentence that is not about something
    open and the ones right after it while they fit. Not the card answer: that is a few words that make sense only
    under the card's question. None when all of it is open."""
    g = fl.ground(r.get("what"), r.get("quote"), False)
    if g:
        return g[0]
    ss = _sentences(r)
    parts = [(i, p) for i, s in enumerate(ss) for p in ([s] if not _is_open(s) else s.split("; ")) if not _is_open(p)]
    if not parts:
        return None
    i, text = next((x for x in parts if len(x[1].split()) > 2), parts[0])
    return _go_on(r, ss, i, text)


def _go_on(r, ss, i, text, most=FACT_MAX):
    """text (sentence i, or the end of it) plus the sentences right after it in the quote that are not open and fit."""
    flat = " ".join((r.get("quote") or "").split())
    while text == ss[i] or text.endswith(" " + ss[i]):
        i += 1
        if i == len(ss) or _is_open(ss[i]) or len(text) + 1 + len(ss[i]) > most or text + " " + ss[i] not in flat:
            break
        text += " " + ss[i]
    return text


def _choice(r):
    """(text, the human's words, whether the source goes on). The words are "" when they only pick an option, then the
    option is the decision. When they come after the option, the text stops before them."""
    ss = _sentences(r)
    if not ss:
        return "", "", False
    m = _WORDS_RE.search(" ".join((r.get("quote") or "").split()))
    words = m.group(1).strip() if m else ""
    if len(words.split()) < 5 or _PICKS_RE.search(words):
        words = ""
    k = next((i for i, x in enumerate(ss) if words and re.search(r"\b(?:words|verbatim)\s*:\s*\"", x, re.I)), 0)
    head = ss[:k] or ss
    text = _go_on(r, head, 0, head[0], CHOICE_MAX)
    rest = " ".join(ss[k:]).rstrip("\". ") if k else ""
    return text, words, text != " ".join(head) or (bool(k) and not rest.endswith(words.rstrip("\". ")))


def _why(r):
    g = fl.ground(r.get("why"), r.get("quote"), False)
    if g:
        return g[0]
    m = _WHY_RE.search(" ".join((r.get("quote") or "").split()))
    return m.group(0).strip() if m else ""


def _dates():
    """lid -> when the human's world changed: the row's first version, or the one that confirmed a heard row. A
    curate or a bump writes a new version and is not news."""
    out, heard = {}, set()
    for r in fl._rows():
        lid = r.get("lid")
        if lid not in out or (lid in heard and r.get("status") == "confirmed"):
            out[lid] = r.get("at") or ""
        (heard.add if r.get("status") == "heard" else heard.discard)(lid)
    return out


def _sections(rows, about, at, calls):
    out = {k: [] for k in SECTIONS}
    if about is not None:
        out["about"].append(_line(about, (_sentences(about) or [""])[0], at[about["lid"]]))
    for r in rows:
        when = at[r["lid"]]
        if r.get("status") != "confirmed":
            out["heard"].append(_line(r, (_sentences(r) or [""])[0], when))
            continue
        if r.get("kind") == "decision":
            s = r.get("source") or {}
            pick = fl.picked_option(s.get("ref"), r["quote"], calls) if s.get("type") == "decisions-log" else ""
            text, words, cut = _choice(r)
            out["decided"].append(_line(r, text, when, most=CHOICE_MAX, cut=cut, words=words, why=_why(r), picked=pick or "",
                                        by="lane" if s.get("type") == "goal" and ":decisions[" in str(s.get("ref"))
                                        else "desk" if _DESK_RE.search(r["quote"]) else "human"))
        elif about is None or r["lid"] != about["lid"]:
            f = _fact(r)
            if f:
                out["stands"].append(_line(r, f, when, most=FACT_MAX))
        out["open"] += [_line(r, s, when) for s in _open_parts(r)[:2]]
    out["decided"].sort(key=lambda x: x["by"] != "human")  # the human's own first, each newest first
    return out


def page(subject=None, week=False, now=None):
    """The model behind `fleet learn brief`. Read-only."""
    now = fl._now(now)
    smap, gone, at = subject_map(), replaced(), _dates()
    live = [r for r in fl.items() if r["lid"] not in gone]
    rows = sorted([r for r in live if _taught(r)], key=lambda r: (at[r["lid"]], fl._idnum(r["lid"])), reverse=True)
    by_key = {fl.skey(r): r for r in live if r.get("status") == "confirmed"}
    groups, unsorted_n = {}, 0
    for r in rows:
        name, mapped = subject_of(r, smap)
        if name is None:
            unsorted_n += 1
            continue
        groups.setdefault(name, {"mapped": mapped, "rows": []})["rows"].append(r)
    if subject is not None:
        hit = [n for n in groups if n.lower() == subject.strip().lower()]
        if not hit:
            raise fl.Refused("no subject %r with live rows (have: %s)" % (
                subject, ", ".join([s["name"] for s in smap] or sorted(groups)[:NAMES_MAX]) or "none"))
        groups = {n: groups[n] for n in hit}
    one, quiet = subject is not None, []
    since = lambda t, span: (fl._parse_ts(t) or now) > now - span  # noqa: E731
    last = {n: at[g["rows"][0]["lid"]] for n, g in groups.items()}
    if week:
        for g in groups.values():
            g["rows"] = [r for r in g["rows"] if since(at[r["lid"]], WEEK)]
    order = sorted(groups, key=lambda n: (groups[n]["mapped"], last[n], n), reverse=True)
    caps = ONE_LINES if one else PAGE_LINES
    about = {s["name"]: by_key.get(s["about"]) for s in smap}
    pg = {"at": fl._iso(now), "week": week, "one": one, "needs": [] if one else _needs(), "subjects": [], "more": [],
          "unsorted": unsorted_n}
    calls, words = [None], len(render(dict(pg, quiet=[], quietOther=0)).split()) + FOOT_WORDS
    for n in order:
        g = groups[n]
        sec = _sections(g["rows"], about.get(n), at, calls)
        if not one:
            sec["open"] = [x for x in sec["open"] if since(x["at"], WEEK)]
            sec["decided"] = [x for x in sec["decided"] if x["by"] == "human" and since(x["at"], WEEK)]
            if not since(last[n], WEEK if week else NEWS):
                sec = dict({k: [] for k in SECTIONS}, open=sec["open"])
        s = {"subject": n, "mapped": g["mapped"], "rows": len(g["rows"]), "last": last[n],
             "left": {k: max(0, len(sec[k]) - caps[k]) for k in SECTIONS}}
        s.update({k: sec[k][:caps[k]] for k in SECTIONS})
        if not one and not any(s[k] for k in SECTIONS):
            quiet.append(n)
            continue
        size = len("\n".join(_block(s, pg)).split())
        if not one and s["open"] and words + size > PAGE_WORDS:  # no room for all of it: what is at risk stays
            s.update({k: [] for k in SECTIONS if k != "open"})
            size = len("\n".join(_block(s, pg)).split())
        if not one and (words + size > PAGE_WORDS or (not g["mapped"] and len(pg["subjects"]) >= PAGE_SUBJECTS)):
            pg["more"].append(n)
            continue
        words += size
        pg["subjects"].append(s)
    pg["quiet"] = [{"subject": n, "last": last[n]} for n in quiet if groups[n]["mapped"]]
    pg["quietOther"] = len([n for n in quiet if not groups[n]["mapped"]])
    return pg


def _needs():
    """The calls still open on the desk: what only the human can answer."""
    out = []
    for c in fl.mesh.decisions():
        if c.get("status") == "open":
            q = (_sentences({"quote": str(c.get("question") or "")}) or [""])[0]
            out.append({"id": c.get("id"), "text": les._short(q, LINE_MAX), "from": c.get("from"), "at": c.get("at") or ""})
    return out


# ---------------------------------------------------------------- render

_HEAD = {"about": "What it is", "stands": "Where it stands", "decided": "Decided", "open": "Open or at risk",
         "heard": "Heard, not decided"}


def _names(ns):
    return ", ".join(ns[:NAMES_MAX]) + (" and %d more" % (len(ns) - NAMES_MAX) if len(ns) > NAMES_MAX else "")


def _text(sec, ln, one):
    t = ln["text"].rstrip(".") + "..." if ln["cut"] else ln["text"]
    if sec == "heard":
        return "heard, not decided: " + t
    if sec != "decided":
        m = _FRAGMENT_RE.match(t)
        alone = m and m.group().lower() in ("still", "need", "needs", "not") or not m  # "Not tried in the rain."
        if sec != "about" and ln["asked"] and (not alone if sec == "open" else m or len(t.split()) <= 5):
            t = "%s %s" % (les._short(ln["asked"], ASKED_MAX), t)
        return t
    if ln["words"] and not one:
        t = '"%s"' % les._short(ln["words"], CHOICE_MAX)
    elif ln["words"] and ln["words"] not in ln["text"]:
        t = '"%s" %s' % (ln["words"], t)
    if ln["asked"] and fl._norm(ln["asked"]) not in fl._norm(t):
        q = les._short(ln["asked"], ASKED_MAX).rstrip(":")
        t = "%s%s %s" % (q, "" if q.endswith(("?", ".")) else ":", t)
    flat = lambda x: " ".join(re.findall(r"\w+", x.lower()))  # noqa: E731
    if ln["picked"] and (one or not ln["words"]) and " ".join(flat(ln["picked"]).split()[:8]) not in flat(t):
        t += " [picked %s]" % les._short(ln["picked"], LINE_MAX)
    if one and ln["why"] and fl._norm(ln["why"]) not in fl._norm(t):
        t += " (why: %s)" % les._short(ln["why"], LINE_MAX)
    return {"lane": "recorded by a lane: ", "desk": "settled by the desk: "}.get(ln["by"], "") + t


def _block(s, pg):
    out = ["", "%s (last news %s)" % (s["subject"], s["last"][:10])]
    for k in SECTIONS:
        if not pg["one"]:
            out += ["  %s: %s [%s, %s]" % (_HEAD[k], _text(k, ln, False), ln["lid"], ln["at"][:10]) for ln in s[k]]
            continue
        if s[k]:
            out.append("  %s%s" % (_HEAD[k], " (%d more)" % s["left"][k] if s["left"][k] else ""))
        for ln in s[k]:
            old = (fl._parse_ts(pg["at"]) - (fl._parse_ts(ln["at"]) or fl._parse_ts(pg["at"]))).days if k == "open" else 0
            out.append("    - %s%s [%s, %s, %s, %s]" % (
                _text(k, ln, True), " (said %d days ago, may be out of date)" % old if old >= WEEK.days else "",
                ln["lid"], ln["origin"], les._short(ln["source"], 48), ln["at"][:10]))
    return out


def render(pg):
    day = pg["at"][:10]
    out = ["The last 7 days, to %s" % day if pg["week"] else "Where things stand, %s" % day]
    if pg["needs"]:
        n = len(pg["needs"]) - NEEDS_MAX
        out += ["", "Needs your answer%s" % (" (%d more: fleet decisions ll)" % n if n > 0 else "")]
        out += ["  %s [%s, %s]" % (c["text"], c["id"], c["at"][:10]) for c in pg["needs"][:NEEDS_MAX]]
    if not pg["subjects"]:
        out.append("(nothing new)" if pg["quiet"] or pg["quietOther"] else "(no rows yet)")
    for s in pg["subjects"]:
        out += _block(s, pg)
    out.append("")
    if pg["more"]:
        out.append("Also has news: %s" % _names(pg["more"]))
    if pg["quiet"] or pg["quietOther"]:
        out.append("Nothing new for you since: %s" % "; ".join(x for x in (
            _names(["%s (%s)" % (q["subject"], q["last"][:10]) for q in pg["quiet"]]),
            "%d unnamed" % pg["quietOther"] if pg["quietOther"] else "") if x))
    if pg["unsorted"]:
        out.append("%d row(s) on no subject (fleet learn subject set NAME --match PATTERN)" % pg["unsorted"])
    out.append("All of one subject: fleet learn brief --subject NAME. The source of a line: fleet learn show L<n>")
    return "\n".join(out)


def brief(subject=None, week=False, as_json=False, out=None, now=None):
    out = out or sys.stdout
    pg = page(subject=subject, week=week, now=now)
    out.write((json.dumps(pg, indent=1, sort_keys=True) if as_json else render(pg)) + "\n")
    return pg


def subject_lines():
    return ["%s: %s%s" % (s["name"], ", ".join(s["match"]), " (what it is: %s)" % fl._key_map().get(s["about"], "gone")
                          if s["about"] else "") for s in subject_map()]
