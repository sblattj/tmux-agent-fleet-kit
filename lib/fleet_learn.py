#!/usr/bin/env python3
"""fleet learn: the LEARN desk's ledger, cards, terminal quiz and proof of learning. Contract: lib/fleet_learn_contract.md

Python 3.9+ stdlib only. Writes only under $FLEET_STATE/learn/ (export --to DIR by the human aside).

  fleet learn add --kind K --origin fleet|outside --source TYPE:REF --quote TEXT|--quote -|--quote-file PATH
                  [--status confirmed|heard]
                  [--title T] [--what W] [--why Y] [--topic T] [--tag T ...] [--teach [WHY]] [--manual] [--priority N]
                                                   add a ledger row; prints "OK added L<n>". A route-done, goal or
                                                   decisions-log row with no question --title that is fleet plumbing or holds
                                                   no answer prints "SKIP ..." and adds nothing (--teach keeps it).
                                                   Any other row the rule does not teach is added as history and
                                                   says so; --teach [decide|own|pay|explain] teaches it (#396)
                                                   --manual puts it on the manual stack (a card the human asked for);
                                                   --priority N (default 0) serves it ahead of lower rows in its stack
  fleet learn stack [L<n>|L<a>-L<b> ... --manual|--auto] [--json]   list the manual stack, or move rows between
                                                   stacks. Manual cards serve first, the newest request on top;
                                                   rebuild keeps them (manual.jsonl)
  fleet learn keep-adds [--dry-run] [--json]       backfill the files rebuild keeps from the ledger: adds.jsonl (live
                                                   auto rows added by hand, #235), sourced.jsonl (rows polled from a
                                                   source) and edits.jsonl (curate, bump, hand confirm; #243);
                                                   idempotent. add, sync, curate, bump, confirm record new ones
  fleet learn examples [--topic T] [--max N] [--json]   the manual stack as few-shot examples (prompt + quote) for
                                                   titling auto rows; learn.json autoPrompt feeds them to a command
  fleet learn revisions [--days N] [--json]        call revisions per asker lane per day (default the last 7 days),
                                                   from decisions.jsonl and the desk goal file; a lane above its
                                                   usual rate is flagged as a coaching signal, never a block
  fleet learn list [--origin O] [--status S] [--all] [--json]   latest row per lid, counts per origin
  fleet learn show <lid> [--json]                  one row, its history and its cards
  fleet learn confirm <lid> --source TYPE:REF --quote TEXT   heard -> confirmed (needs another source and its quote)
  fleet learn drop <lid> --reason TEXT             retire a row and its cards (e.g. answer not in its quote)
  fleet learn bump <lid> --priority N [--until ISO]   set a row's serve priority (LEARN or the human): a ledger
                                                   history row, never a cards.jsonl edit. Higher serves first inside
                                                   its stack; after --until it serves as 0 again; 0 clears it
  fleet learn sync [--goal FILE --lane NAME] [--json] [--force]   decisions-log.jsonl, WATCH LEARN-ITEMs, achieved goal files,
                                                   then make cards; a missing log or events file is not an error.
                                                   While `fleet auto off learn` it changes nothing and says so; --force runs it
  fleet learn lesson [--topic T] [--max N] [--preview] [--json]   teach unseen rows: a short plain summary, terms,
                                                   then each row in context, one plain line with its quote shortened
                                                   as the source; records them seen (the human only; --preview
                                                   records nothing). Teach before test: a card comes due only after
                                                   its row's lesson was seen, and never sooner than 24 h after it
  fleet learn seen --lid L[,L..] [--human-words W]   record lessons seen: the human's shell, or LEARN after teaching
                                                   in chat with the human's typed words W (checked against LEARN's
                                                   turn log, lib/fleet_learn_turns.py; #275)
  fleet learn lessons [--topic T] [--json]         topics with unseen rows waiting for a lesson
  fleet learn session [--topic T]                  the lesson for T, a quiz on T's cards only, one result line;
                                                   with no --topic, the first topic waiting (manual stack first)
  fleet learn digest [--since ISO|Nd|Nh] [--preview]   lessons for rows newer than the last digest (default 7d)
                                                   lesson, session and digest teach at most learn.json newPerDay
                                                   (default 5) new auto rows a local day and say how many wait;
                                                   manual rows are outside it; --over-cap is the human's way past
  fleet learn brief [--subject NAME] [--week] [--json]   the page (#394), about 600 words at most: the calls that need
                                                   an answer, then per subject where it stands, what was decided and what
                                                   is open. --subject: all of one, with sources and what was only heard.
                                                   --week: the last 7 days. Any role, writes nothing
  fleet learn subject set NAME [--match PATTERN ...] [--about-row L<n>] | list [--json] | remove NAME
                                                   which topics, lanes, repos, tags or row ids belong to a subject
                                                   (* matches any); --about-row says what it is. Kept by rebuild
  fleet learn replace L<old> --with L<new> | L<old> --undo   the old row is out of date: it leaves the page and its
                                                   cards retire; --undo brings both back, schedules intact
  fleet learn brief --for X [--max N] [--json]     read-only brief on X for any role (learn.json brief.selector)
  fleet learn curate <lid> [--title T] [--what W] [--why Y] [--part-of E] [--answer A] [--teach P]   LEARN fills what/why
                                                   (shown only when quote-backed); --title retitles the card prompt;
                                                   --answer sets the short fact a card expects (words from the
                                                   quote, 80 chars at most: the recall answer and a short card).
                                                   --teach decide|own|pay|explain teaches the row and says why,
                                                   no keeps it as history, auto goes back to the rule (#396).
                                                   All kept by rebuild
  fleet learn waiting [--json]                     rows heard on a call and not confirmed: never taught, and outside
                                                   the lessons, cards and counts until `confirm` (#396)
  fleet learn sort [--apply] [--json]              which rows are taught and which are history, and why; a dry run
                                                   unless --apply, which re-makes the cards. No row is dropped, a
                                                   retired card keeps its schedule and reviews (LEARN or the human)
  fleet learn entity list [--json] | entity tree [ROOT]   the entity graph (typed links from the sources)
  fleet learn rebuild [--json]                     regenerate every derived file from the sources; keeps the
                                                   human's results and the kept files (adds, sourced, edits,
                                                   manual, drops) and ids.jsonl: every surviving row keeps its lid
                                                   and card its cid, new ones never reuse a number (#252)
  fleet learn outcomes [--all] [--json]           the outcome cards (issue #303): one per finished work item,
                                                   rows joined by lane, PR or issue ref, or release; --all adds
                                                   the items not finished yet (only decisions so far).
                                                   learn.json cardLevel outcome (default) serves these and the
                                                   manual stack; detail serves the row cards (kept, schedules
                                                   intact); both serves all. outcomeSummary {"run": CMD} writes
                                                   the summary (lines a member row's quote can't back are dropped)
  fleet learn ids [--reserve L<n> C<n> ...] [--json]   the id registry; --reserve raises the high-water mark past
                                                   ids an older ledger issued (LEARN or the human)
  fleet learn reattach-review --cid C --at TS (--skey KEY | --unrecoverable --reason R)   give a review written
                                                   before source keys its row's key, or mark it unrecoverable so it
                                                   stops naming the row that now holds its old lid (#252)
  fleet learn sources [--resolve]                  check sources.json (or watch.json) sources, references only
  fleet learn due [--topic T] [--tag T ...] [--lid L ...] [--cid C ...] [--include-not-due] [--json]
                                                   cards due now (--topic: a ticket, PR, release or topic name).
                                                   --tag/--lid/--cid repeat: AND across kinds, OR within one;
                                                   --include-not-due adds the focused cards not due yet (a row's
                                                   lesson must still be seen first)
  fleet learn practice next | history | act TOKEN ACTION [--answer TEXT] [--rating R] [--grade G]
                                                   one scheduled lesson or quiz, its history, or an action (JSON)
  fleet learn quiz [--topic T] [--tag T ...] [--lid L ...] [--cid C ...] [--include-not-due] [--max N]
                                                   terminal quiz over due cards (reads answers on stdin; q quits)
  fleet learn review <cid> [--answer TEXT] [--rating again|hard|good|easy] [--grade pass|fail] [--human-words W]
                                                   grade one answer (the quiz's verb). LEARN quizzing in chat passes
                                                   the human's typed words W (attested; one turn backs one review of
                                                   a card; the answer defaults to W) and --grade for a recall card.
                                                   short and choice cards are graded by the kit
  fleet learn proof [--rebuild] [--check [--diff]]   per-row proof; --check exits 1 if proof.json != a rebuild
                                                   and names each row that differs (missing, extra, or changed
                                                   with its field names) plus a count; --diff adds each row's
                                                   proof.json and rebuild JSON
  fleet learn snapshot                             snapshot() as JSON
  fleet learn export [--to DIR] [--topic T] [--tag T ...] [--lid L ...] [--cid C ...]
                                                   markdown, one file per topic (default $FLEET_STATE/learn/export);
                                                   the filters focus it like due and quiz
  fleet learn serve [--port P] [--bind 127.0.0.1] [--open]   the phase 7 page: bin/fleet sends it to the `fleet ui serve`
                                                             hub's /learn/ tab (Q700); `python3 lib/fleet_learn.py serve` runs
                                                             the standalone page (lib/fleet_learn_serve.py)

Clock: FLEET_LEARN_NOW=<ISO-8601 UTC> pins "now" (tests). Failure prints "FAIL <reason>" to stderr and exits 1;
usage errors exit 2; a role refused a human-only verb (lesson, session, digest, quiz; seen and review unless LEARN
with attested words) exits 4.
"""
import argparse
import contextlib
import contextvars
import datetime
import fcntl
import hashlib
import json
import os
import random
import re
import shutil
import stat
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402
import fleet_auto  # noqa: E402
import fleet_call_lines  # noqa: E402
import fleet_learn_taught

ORIGINS = ("fleet", "outside")
KINDS = ("decision", "change", "closed", "doc", "done")  # Q694: "done" was "lesson" (a goal done line), no compat
STATUSES = ("confirmed", "heard", "superseded", "dropped")
LIVE = ("confirmed", "heard")
STACKS = ("auto", "manual")  # manual = a card the human asked for; served ahead of every auto card
ROUTED_KINDS = ("ask", "task-candidate", "fyi")  # lib/fleet_watch_contract.py KINDS
RATINGS = ("again", "hard", "good", "easy")
GENERATIVE = ("recall", "explain", "apply")
CHECKABLE = ("choice", "source", "short")
ANSWER_MAX = 80           # a curated short answer (curate --answer), and the cap on an uncurated recall answer is
SHORT_MAX = 120           # the quote's first clause, cut at a word under SHORT_MAX
SHORT_MATCH = 0.6         # a short card passes when the typed answer holds this share of the answer's content words
INTERVALS_DAYS = (1, 3, 7, 21)
SPACING = datetime.timedelta(hours=24)
SOURCE_MIN = 8            # a source-check paste shorter than this (and shorter than the quote) proves nothing
LID_RE = re.compile(r"^L[0-9]+$")
CID_RE = re.compile(r"^C[0-9]+$")


class Refused(Exception):
    pass


class Busy(Refused):
    """The learning lock stayed held for longer than the caller can wait."""


class NotHuman(PermissionError):
    """A role tried a human-only verb (exit 4). A norm, not a security boundary (Q695): an agent can unset the role."""


def human_only(verb):
    """Reserve seen-marking, quizzes and review() for the operator shell (Q695)."""
    if not mesh.human_caller():
        caller = os.environ.get("FLEET_ROLE") or os.environ.get("FLEET_NAME") or "side run"
        raise NotHuman("role %s can't %s: only the human takes LEARN quizzes and lessons" % (caller, verb))


TURN_MAX_AGE = datetime.timedelta(hours=2)  # FLEET_LEARN_TURN_MAX_AGE (seconds) overrides


def _turn_max_age():
    try:
        return datetime.timedelta(seconds=float(os.environ["FLEET_LEARN_TURN_MAX_AGE"]))
    except (KeyError, ValueError):
        return TURN_MAX_AGE


def human_turns(now=None):
    """Recent turns LEARN's UserPromptSubmit hook logged as typed by the human (lib/fleet_learn_turns.py), newest
    first."""
    now = _now(now)
    out = []
    for t in _objects(_p("turns.jsonl")):
        ts = _parse_ts(t.get("at"))
        if t.get("human") and ts and ts <= now and now - ts <= _turn_max_age() and isinstance(t.get("text"), str):
            out.append(t)
    return sorted(out, key=lambda t: t["at"], reverse=True)


def attest(verb, words, now=None, also=(), skip=None):
    """The human's own shell (no FLEET_ROLE): None, no words needed. LEARN: the turn row whose typed text holds the
    words (and every string in also), from the last TURN_MAX_AGE; skip(turn) drops turns already used. Any other
    role, or words that are not in a typed turn, raise NotHuman (issue #275). A norm, like human_only."""
    role = os.environ.get("FLEET_ROLE") or ""
    if not role:
        return None
    if role != "learn":
        raise NotHuman("role %s can't %s: only LEARN (with the human's typed words) or the human" % (role, verb))
    w = _norm(words)
    if not w:
        raise NotHuman("LEARN can %s only with the human's typed words: --human-words \"<their message>\"" % verb)
    need = [w] + [_norm(a) for a in also if _norm(a)]
    for t in human_turns(now):
        text = _norm(t["text"])
        if all(n in text for n in need) and not (skip and skip(t)):
            return t
    raise NotHuman("%r is not a recent typed human turn in LEARN's pane (last %d min; kit-typed lines, peer "
                   "messages and turns already used don't count), so LEARN can't %s" % (
                       words, _turn_max_age().total_seconds() // 60, verb))


def learn_or_human(verb):
    role = os.environ.get("FLEET_ROLE") or ""
    if role and role != "learn":
        raise NotHuman("role %s can't %s: only LEARN or the human" % (role, verb))


# ---------------------------------------------------------------- clock

def _parse_ts(s):
    if not s:
        return None
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def _now(now=None):
    if now is not None:
        return now if now.tzinfo else now.replace(tzinfo=datetime.timezone.utc)
    pinned = _parse_ts(os.environ.get("FLEET_LEARN_NOW"))
    return pinned or datetime.datetime.now(datetime.timezone.utc)


def _iso(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- paths and store

_learn_workspace = contextvars.ContextVar("learn_workspace", default=None)


def learn_dir():
    return _learn_workspace.get() or os.path.join(mesh.state_dir(), "learn")


def _p(name):
    return os.path.join(learn_dir(), name)


def _inside(path, root):
    rp, rr = os.path.realpath(path), os.path.realpath(root)
    return rp == rr or rp.startswith(rr.rstrip(os.sep) + os.sep)


def _guard(path):
    """Every store write goes through here: the resolved path must sit inside learn/."""
    os.makedirs(learn_dir(), exist_ok=True)
    if not _inside(path, learn_dir()):
        raise Refused("write outside %s refused: %s" % (learn_dir(), os.path.realpath(path)))
    return path


def _append(name, row):
    mesh._append_line(_guard(_p(name)), json.dumps(row, sort_keys=True))
    return row


def _write(name, text):
    p = _guard(_p(name))
    tmp = _guard(_p(".%s.%d.tmp" % (name, os.getpid())))
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as f:  # _split's other lines keep their bytes
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def _object(line):
    """The JSON object on a line read with surrogateescape, or None."""
    try:
        line.encode("utf-8")  # fails for a line with bytes that aren't UTF-8
        row = mesh.decode_json(line)
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


def _split(path):
    """(the log's JSON objects, every other line as it is). How deep a row may nest before it fails to parse differs by
    Python version, so a damaged row can come back as a list. A command that rewrites a log writes the other lines back."""
    objects, others = [], []
    for line in mesh._read_lines(path, errors="surrogateescape"):
        row = _object(line)
        if row is None:
            others.append(line)
        else:
            objects.append(row)
    return objects, others


def _objects(path):
    return _split(path)[0]


def _read_json(name, default):
    try:
        with open(_p(name)) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


class _Lock(object):
    def __init__(self, wait=None):
        self.wait = wait  # seconds; None waits for as long as it takes

    def __enter__(self):
        self.f = open(_guard(_p(".lock")), "a")
        if self.wait is None:
            fcntl.flock(self.f.fileno(), fcntl.LOCK_EX)
            return self
        end = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= end:
                    self.f.close()
                    raise Busy("another command holds the learning lock") from None
                time.sleep(0.05)

    def __exit__(self, *a):
        fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        self.f.close()


# ---------------------------------------------------------------- scheduler (phase 5 swaps in FSRS)

def fixed_schedule(sched, rating, now):
    """Fixed intervals 1 d / 3 d / 7 d / 21 d. good/easy step up, hard repeats the step, again resets (a lapse).
    Writes only due, fixedStep, reps, lapses, lastReview; any other key (FSRS state, step, stability,
    difficulty) passes through untouched."""
    s = dict(sched or {})
    step = int(s.get("fixedStep") or 0)
    s["reps"] = int(s.get("reps") or 0) + 1
    if rating == "again":
        s["lapses"] = int(s.get("lapses") or 0) + 1
        step = 0
    elif rating in ("good", "easy"):
        step = min(step + (2 if rating == "easy" else 1), len(INTERVALS_DAYS))
    days = INTERVALS_DAYS[max(step - 1, 0)] if step else INTERVALS_DAYS[0]
    s["fixedStep"] = step
    s["lastReview"] = _iso(now)
    s["due"] = _iso(now + datetime.timedelta(days=days))
    return s


SCHEDULERS = ("fsrs", "fixed")  # learn.json "scheduler"; fsrs is the default (4.3), fixed the opt-out
_SCHEDULER = [None]  # set by use_scheduler(); None = resolve from learn.json on each review


def use_scheduler(fn):
    """Pin a scheduler for this process (tests, phase 5). None goes back to learn.json resolution."""
    _SCHEDULER[0] = fn


def scheduler():
    """The scheduler review() will call. learn.json {"scheduler": "fixed"} opts out of FSRS. FSRS that is not
    importable, or a bad "fsrs" section, raises Refused: never a silent fallback, and never after a review row."""
    if _SCHEDULER[0] is not None:
        return _SCHEDULER[0]
    cfg = _read_json("learn.json", {})
    name = (cfg.get("scheduler") if isinstance(cfg, dict) else None) or "fsrs"
    if name not in SCHEDULERS:
        raise Refused("learn.json scheduler must be fsrs or fixed, got %r" % name)
    if name == "fixed":
        return fixed_schedule
    try:
        import fleet_fsrs  # phase 5
        fn = fleet_fsrs.schedule
    except (ImportError, AttributeError) as e:
        raise Refused("scheduler fsrs (the default) needs lib/fleet_fsrs.py with schedule() (%s); "
                      "set learn.json {\"scheduler\": \"fixed\"} to use fixed intervals" % e)
    check = getattr(fleet_fsrs, "configured", None)
    if check is not None:
        try:
            check()  # a bad fsrs section fails here, before any review row is appended
        except Exception as e:  # noqa: BLE001  (fleet_fsrs's own error type)
            raise Refused("learn.json fsrs: %s" % e)
    return fn


# ---------------------------------------------------------------- ledger

def _rows():
    return _objects(_p("ledger.jsonl"))


def items(origin=None, status=None, include_retired=False):
    order, latest = [], {}
    for r in _rows():
        lid = r.get("lid")
        if not isinstance(lid, str):
            continue
        if lid not in latest:
            order.append(lid)
        latest[lid] = r
    out = [latest[k] for k in order]
    if not include_retired and status not in ("superseded", "dropped"):
        out = [r for r in out if r.get("status") in LIVE]
    if origin:
        out = [r for r in out if r.get("origin") == origin]
    if status:
        out = [r for r in out if r.get("status") == status]
    return out


def item(lid):
    if not LID_RE.match(lid or ""):
        raise Refused("bad row id %r (want L<n>)" % lid)
    for r in items(include_retired=True):
        if r["lid"] == lid:
            return r
    raise Refused("no row %s" % lid)


def skey(r):
    """A row's stable source key: TYPE:REF#<8 hex of sha1 of the normalized quote>. Seen, review and input rows
    carry it, so the human's results re-attach to a rebuilt ledger (Q694). A new answer under the same ref is a
    new key."""
    s = r.get("source") or {}
    h = hashlib.sha1(_norm(r.get("quote")).encode("utf-8")).hexdigest()[:8]
    return "%s:%s#%s" % (s.get("type"), s.get("ref"), h)


def ckey(c, r=None):
    return "%s/%s" % (c.get("skey") or skey(r or item(c["lid"])), c.get("format"))


def _key_map(include_retired=True):
    """skey -> current lid (a live row wins over a retired one with the same key)."""
    out = {}
    for r in items(include_retired=include_retired):
        k = skey(r)
        if k not in out or r.get("status") in LIVE:
            out[k] = r["lid"]
    return out


def history(lid):
    return [r for r in _rows() if r.get("lid") == lid]


def _need(value, what):
    if not isinstance(value, str) or not value.strip():
        raise Refused("%s is required and may not be empty" % what)
    return value


def _check_source(source):
    if not isinstance(source, dict) or not str(source.get("type") or "").strip() \
            or not str(source.get("ref") or "").strip():
        raise Refused("a row needs a source with a type and a ref")
    return source


def _max_id(prefix, rows, key):
    n = 0
    for r in rows:
        v = str(r.get(key) or "")
        if v.startswith(prefix) and v[1:].isdigit():
            n = max(n, int(v[1:]))
    return n


# ---------------------------------------------------------------- stable ids (issue #252)
# ids.jsonl is the kept id registry: one line per id ever issued, {"kind": "lid"|"cid", "key", "id", "at"} (key =
# the row's skey or the card's ckey; a line with no key only raises the high-water mark, `fleet learn ids
# --reserve`). A rebuild seeds it from the old ledger and cards before it moves them, so every surviving row keeps
# its lid and every surviving card its cid; a new one gets max(every id ever issued) + 1, so a number is never
# reused. Before this, ids came from a count over a ledger the rebuild had just emptied: replay order decided them.

ID_KINDS = {"lid": "L", "cid": "C"}
_ids_cache = {"sig": None, "state": None}


def _ids_state():
    """-> {kind: (key -> [ids, oldest first], high-water int)}, cached on the file's size and mtime."""
    p = _p("ids.jsonl")
    try:
        st = os.stat(p)
        sig = (st.st_size, st.st_mtime_ns)
    except OSError:
        sig = None
    if sig is not None and _ids_cache["sig"] == sig:
        return _ids_cache["state"]
    state = {k: ({}, 0) for k in ID_KINDS}
    for rec in (_objects(p) if sig is not None else []):
        kind = rec.get("kind")
        if kind not in ID_KINDS:
            continue
        i = str(rec.get("id") or "")
        if not (i.startswith(ID_KINDS[kind]) and i[1:].isdigit()):
            continue
        by, hi = state[kind]
        if rec.get("key"):
            lst = by.setdefault(rec["key"], [])
            if i not in lst:
                lst.append(i)
        state[kind] = (by, max(hi, int(i[1:])))
    _ids_cache.update(sig=sig, state=state)
    return state


def _assign_id(kind, key, used, floor, now=None):
    """The id for a new row (kind lid, key = skey) or card (kind cid, key = ckey): the oldest id the registry holds
    for that key that no current row or card uses, else max(registry, floor) + 1, recorded. Caller holds the lock."""
    by, hi = _ids_state()[kind]
    for i in by.get(key) or []:
        if i not in used:
            return i
    i = "%s%d" % (ID_KINDS[kind], max(hi, floor) + 1)
    _append("ids.jsonl", {"kind": kind, "key": key, "id": i, "at": _iso(_now(now))})
    return i


def _seed_ids(now=None):
    """Record every (skey, lid) in the ledger and (ckey, cid) in cards.jsonl that the registry lacks, in file order.
    The first rebuild after an upgrade keeps today's numbers this way. Caller holds the lock. -> lines written."""
    state = _ids_state()
    have = {k: {(key, i) for key, ids in state[k][0].items() for i in ids} for k in ID_KINDS}
    lines, at = [], _iso(_now(now))
    for r in _rows():
        if not isinstance(r.get("lid"), str):
            continue
        pair = (skey(r), r["lid"])
        if pair not in have["lid"]:
            have["lid"].add(pair)
            lines.append({"kind": "lid", "key": pair[0], "id": pair[1], "at": at})
    for c in _cards():
        if not c.get("cid") or not c.get("skey"):
            continue
        pair = ("%s/%s" % (c["skey"], c.get("format")), c["cid"])
        if pair not in have["cid"]:
            have["cid"].add(pair)
            lines.append({"kind": "cid", "key": pair[0], "id": pair[1], "at": at})
    if lines:
        with open(_guard(_p("ids.jsonl")), "a") as f:
            f.write("".join(json.dumps(x, sort_keys=True) + "\n" for x in lines))
            f.flush()
            os.fsync(f.fileno())
    return len(lines)


def reserve_ids(ids, now=None):
    """Raise the high-water mark so no new row or card takes a number up to these (ids an older ledger issued that
    the registry never saw, e.g. ones a pre-#252 rebuild renumbered away). LEARN or the human. -> lines written."""
    learn_or_human("reserve LEARN ids")
    out = []
    with _Lock():
        state = _ids_state()
        for i in ids:
            kind = {"L": "lid", "C": "cid"}.get(str(i)[:1])
            if not kind or not str(i)[1:].isdigit():
                raise Refused("bad id %r (want L<n> or C<n>)" % i)
            if int(i[1:]) > state[kind][1]:
                out.append(_append("ids.jsonl", {"kind": kind, "key": None, "id": i, "at": _iso(_now(now)),
                                                 "reserved": True}))
    return out


def ids_summary():
    st = _ids_state()
    return {k: {"keys": len(st[k][0]), "ids": sum(len(v) for v in st[k][0].values()), "highWater": st[k][1]}
            for k in ID_KINDS}


def add_item(kind, origin, quote, source, title="", what="", why="", status="confirmed", links=None, tags=None,
             topic=None, by="manual", supersedes=None, now=None, edges=None, stack="auto", record=True, priority=0,
             priority_until=None, keep=False, teach=None, locked=False):
    """Append a new ledger row and return it. Refuses a row with no quote, no source, or a bad origin/kind/status.
    stack "manual" marks a card the human asked for (served first); every other row is "auto". priority (default 0)
    sorts the row ahead of lower ones inside its stack (see bump()). keep=True (`fleet learn add`, DECIDE's learn
    this) also records an auto row in adds.jsonl, so a rebuild re-adds it (issue #235); sync never sets it.
    locked=True: the caller holds the learning lock, which can't be taken twice."""
    priority, priority_until = _check_priority(priority, priority_until)
    _need(quote, "quote (verbatim from the source)")
    _check_source(source)
    if origin not in ORIGINS:
        raise Refused("origin must be fleet or outside, got %r" % (origin,))
    if kind == "lesson":
        raise Refused("kind lesson is now done (a goal done line); use --kind done")
    if kind not in KINDS:
        raise Refused("kind must be one of %s, got %r" % ("|".join(KINDS), kind))
    if status not in LIVE:
        raise Refused("a new row is confirmed or heard, got %r" % (status,))
    if stack not in STACKS:
        raise Refused("stack must be auto or manual, got %r" % (stack,))
    tags = [str(t) for t in (tags or [])]
    with contextlib.nullcontext() if locked else _Lock():
        rows = _rows()
        lid = _assign_id("lid", skey({"source": source, "quote": quote}), {r.get("lid") for r in rows},
                         _max_id("L", rows, "lid"), now)
        row = {"lid": lid, "at": _iso(_now(now)), "kind": kind, "origin": origin,
               "status": status, "title": title or "", "what": what or "", "why": why or "", "source": source,
               "quote": quote, "links": list(links or []), "tags": tags,
               "topic": topic or (tags[0] if tags else str(source.get("ref"))), "supersedes": supersedes,
               "by": by, "confirmedBy": None, "stack": stack}
        if stack == "manual":
            row["stackAt"] = row["at"]
        if priority:
            row["priority"] = priority
            if priority_until:
                row["priorityUntil"] = priority_until
        if edges:
            row["edges"] = {k: [str(x) for x in v] for k, v in edges.items() if k in EDGES and isinstance(v, list)}
        if teach:
            row["teach"] = teach
        _append("ledger.jsonl", row)
        if stack == "manual" and record:
            _append("manual.jsonl", _manual_record(row, "manual", row["at"]))
        elif keep and record:
            _append("adds.jsonl", _add_record(row, row["at"]))
    return row


def confirm(lid, source, quote, by="manual", now=None, record=True):
    with _Lock():
        r = item(lid)
        if r.get("status") != "heard":
            raise Refused("%s is %s; only a heard row can be confirmed" % (lid, r.get("status")))
        _check_source(source)
        _need(quote, "quote (verbatim from the confirming source)")
        own = (r.get("source") or {})
        if (str(source.get("type")), str(source.get("ref"))) == (str(own.get("type")), str(own.get("ref"))):
            raise Refused("the confirming source must differ from the row's own heard source")
        row = _append("ledger.jsonl", dict(r, at=_iso(_now(now)), status="confirmed", by=by,
                                           confirmedBy={"source": source, "quote": quote}))
        if record and skey(r) in add_records():
            _append("adds.jsonl", _add_record(row, row["at"]))  # a kept row comes back confirmed (issue #235)
        elif record and by != "sync":  # sync re-derives its own joins; a hand confirm is kept (issue #243)
            _append("edits.jsonl", _edit_record(row, "confirm", row["at"], confirmedBy=row["confirmedBy"], by=by))
        return row


def _retire_cards(lid):
    cs = _cards()
    hit = False
    for c in cs:
        if c.get("retired"):
            continue
        if c.get("lid") == lid or (c.get("format") == OUTCOME and lid in (c.get("lids") or ())):
            c["retired"] = True  # an outcome card is never served with a gone row; make_cards revives it (#303)
            hit = True
    if hit:
        _save_cards(cs)


def supersede(lid, quote, source, by="sync", now=None):
    with _Lock():  # one step: a change made in between would be lost when the cards are saved
        old = item(lid)
        if old.get("status") not in LIVE:
            raise Refused("%s is %s and cannot be superseded" % (lid, old.get("status")))
        new = add_item(old["kind"], old["origin"], quote, source, title=old.get("title"), what=old.get("what"),
                       why=old.get("why"), status="confirmed" if old.get("status") == "confirmed" else "heard",
                       links=old.get("links"), tags=old.get("tags"), topic=old.get("topic"), by=by, supersedes=lid,
                       now=now, stack=stack_of(old), priority=old.get("priority") or 0,
                       priority_until=old.get("priorityUntil"), teach=old.get("teach"), locked=True)
        if old.get("teach") and old["teach"] != "lane":  # a pick is kept by source key, and the new words have a new one
            _append("edits.jsonl", _edit_record(new, "curate", new["at"], teach=old["teach"]))
        _append("ledger.jsonl", dict(old, at=_iso(_now(now)), status="superseded", supersededBy=new["lid"], by=by))
        _retire_cards(lid)
        return new


def _drop_record(r, reason, at):
    """A drops.jsonl tombstone: the row's source key and the reason, never its quote (skey holds only a hash)."""
    return {"at": at, "skey": skey(r), "lid": r.get("lid"), "reason": reason}


def drop_records():
    """skey -> the latest drops.jsonl tombstone for it."""
    return {d["skey"]: d for d in _objects(_p("drops.jsonl")) if isinstance(d, dict) and d.get("skey")}


def _replay_drops(now, spare=()):
    """rebuild: drop again every row the sources brought back whose source key has a tombstone (issue: a rebuild
    must not undo `fleet learn drop`). spare = lids re-added from adds.jsonl, whose record is newer than the
    tombstone (_replay_adds already skipped the older ones). -> the lids dropped again."""
    out = []
    km = _key_map(include_retired=False)
    latest = {r["lid"]: r for r in items()}
    for k, d in sorted(drop_records().items(), key=lambda kv: kv[1].get("at") or ""):
        r = latest.get(km.get(k))
        if not r or r["lid"] in spare:
            continue
        _append("ledger.jsonl", dict(r, at=_iso(_now(now)), status="dropped", dropReason=d.get("reason") or "dropped",
                                     by="rebuild"))
        _retire_cards(r["lid"])
        out.append(r["lid"])
    return out


def drop(lid, reason, now=None):
    with _Lock():
        r = item(lid)
        _need(reason, "reason")
        if r.get("status") not in LIVE:
            raise Refused("%s is already %s" % (lid, r.get("status")))
        row = _append("ledger.jsonl", dict(r, at=_iso(_now(now)), status="dropped", dropReason=reason, by="manual"))
        _append("drops.jsonl", _drop_record(r, reason, row["at"]))
        if stack_of(r) == "manual":
            _append("manual.jsonl", _manual_record(r, "dropped", row["at"]))
        _retire_cards(lid)
        return row


TEACH_PICKS = fleet_learn_taught.PICKS + ("yes", "no", "auto")


def curate(lid, what=None, why=None, part_of=None, now=None, record=True, title=None, answer=None, teach=None):
    """LEARN fills a row's what and why (and its topic's part-of edge), or retitles it (title: the card prompt,
    verbatim; the quote, and so the source key and lid, never change). A new version of the row. Kept through a
    rebuild by source key (edits.jsonl, issue #243, title #253; record=False is the rebuild's own replay); lessons
    show what/why only when verbatim from the quote (Q696). teach (issue #396) picks the row for teaching and says
    why (decide, own, pay, explain, or a plain yes), "no" keeps it as history, "auto" goes back to the rule."""
    r = item(lid)
    if r.get("status") not in LIVE:
        raise Refused("%s is %s; only a live row can be curated" % (lid, r.get("status")))
    if what is None and why is None and not part_of and title is None and answer is None and teach is None:
        raise Refused("curate needs --title, --what, --why, --answer, --teach or --part-of")
    if record and teach is not None and teach not in TEACH_PICKS:
        raise Refused("--teach must be one of %s, got %r" % ("|".join(TEACH_PICKS), teach))
    if title is not None:
        title = " ".join(title.split())
        if not title:
            raise Refused("--title may not be empty")
    if answer is not None:  # issue #275: one short fact the card expects, words from the quote
        answer = " ".join(answer.split())
        if not answer or len(answer) > ANSWER_MAX:
            raise Refused("--answer must be a short fact, 1 to %d characters (got %d)" % (ANSWER_MAX, len(answer)))
        if _norm(answer) not in _norm(r.get("quote")):
            raise Refused("--answer %r is not words from %s's quote" % (answer, lid))
    new = dict(r, at=_iso(_now(now)), by="curate")
    if title is not None:
        new["title"] = title
    if answer is not None:
        new["answer"] = answer
    if what is not None:
        new["what"] = what
    if why is not None:
        new["why"] = why
    if part_of:
        new["edges"] = dict(r.get("edges") or {}, **{"part-of": [part_of]})
    if teach == "auto":
        new.pop("teach", None)
    elif teach is not None:
        new["teach"] = teach
    with _Lock():
        _append("ledger.jsonl", new)
        if record:
            _append("edits.jsonl", _edit_record(new, "curate", new["at"], what=what, why=why, partOf=part_of or None,
                                                title=title, answer=answer, teach=teach))
    refresh_entities()
    return new


def _check_priority(priority, until):
    """-> (int priority, normalized ISO until or None). Refuses a non-integer priority or an unparsable until."""
    if isinstance(priority, bool):
        raise Refused("priority must be an integer, got %r" % (priority,))
    try:
        p = int(priority or 0)
    except (TypeError, ValueError):
        raise Refused("priority must be an integer, got %r" % (priority,))
    if until in (None, ""):
        return p, None
    t = _parse_ts(until) if isinstance(until, str) else None
    if t is None:
        raise Refused("--until must be an ISO-8601 UTC time like 2026-03-01T09:00:00Z, got %r" % (until,))
    return p, _iso(t)


def priority_of(r, now=None):
    """A row's effective priority: its priority (missing = 0) until priorityUntil passes, then 0."""
    try:
        p = int((r or {}).get("priority") or 0)
    except (TypeError, ValueError):
        return 0
    u = _parse_ts((r or {}).get("priorityUntil"))
    if p and u is not None and _now(now) >= u:
        return 0
    return p


def bump(lid, priority, until=None, now=None, record=True):
    """LEARN or the human sets a row's serve priority: a new version of the row on the ledger (a history row, like
    confirm and drop), never an edit of cards.jsonl. Higher serves first inside the row's stack; after `until` the
    row sorts as priority 0 again. priority 0 clears it. The row's `at` and `by` stay as they were (card prompts and
    the digest window read them); bumpedAt records when. Kept through a rebuild by source key (edits.jsonl, issue
    #243), the latest bump winning (priority 0 clears). -> the new row."""
    learn_or_human("bump a row's priority")
    p, u = _check_priority(priority, until)
    at = _iso(_now(now))
    with _Lock():
        r = item(lid)
        if r.get("status") not in LIVE:
            raise Refused("%s is %s; only a live row can be bumped" % (lid, r.get("status")))
        new = dict(r, bumpedAt=at)
        new.pop("priority", None)
        new.pop("priorityUntil", None)
        if p:
            new["priority"] = p
            if u:
                new["priorityUntil"] = u
        _append("ledger.jsonl", new)
        if record:
            _append("edits.jsonl", _edit_record(new, "bump", at, priority=p, priorityUntil=u))
    return new


def _history_event(prev, h):
    """What one ledger version of a row did, for `fleet learn show`."""
    if prev is None:
        return "added"
    if h.get("status") != prev.get("status"):
        return h.get("status") or "?"
    if (h.get("priority"), h.get("priorityUntil"), h.get("bumpedAt")) != \
            (prev.get("priority"), prev.get("priorityUntil"), prev.get("bumpedAt")):
        return "bump"
    if stack_of(h) != stack_of(prev):
        return "stack %s" % stack_of(h)
    return h.get("by") or "update"


def history_lines(lid):
    out, prev = [], None
    for h in history(lid):
        ev = _history_event(prev, h)
        if ev == "bump":
            p = int(h.get("priority") or 0)
            extra = "priority %d%s" % (p, " until %s" % h["priorityUntil"] if p and h.get("priorityUntil") else "")
            out.append("  %s bump %s" % (h.get("bumpedAt") or h.get("at"), extra))
        else:
            out.append("  %s %s (%s, by %s)" % (h.get("at"), ev, h.get("status"), h.get("by")))
        prev = h
    return out


DERIVED_BY = ("sync", "watch", "source")


# ---------------------------------------------------------------- stacks: manual cards ahead of auto cards
# Two stacks of cards. auto: what sync, sources and rebuild generate. manual: the cards the human asked for (fleet learn
# add --manual, fleet learn stack L<n> --manual). Lessons and quizzes serve every manual row ahead of every auto row,
# the newest manual request (a topic's latest stackAt) first, its rows in the order they were made: the batch the
# human just asked for goes on top (an unshift). Manual rows also guide auto cards: auto rows that share a topic or a
# work subject with a manual row come before other auto rows (the topic signal), examples() hands the manual cards to
# LEARN and to an optional learn.json "autoPrompt" command as few-shot examples for untitled auto rows.
# manual.jsonl is the record of the human's requests, kept by rebuild (Q78): it replays manual rows the sources do not
# bring back and re-marks the ones they do.

MANUAL_SPEC = ("kind", "origin", "quote", "source", "title", "what", "why", "status", "links", "tags", "topic",
               "edges")


def stack_of(r):
    return "manual" if (r or {}).get("stack") == "manual" else "auto"


def _manual_record(r, stack, at):
    spec = {k: r.get(k) for k in MANUAL_SPEC if r.get(k) not in (None, "", [], {})}
    return {"at": at, "skey": skey(r), "stack": stack, "row": spec}


def manual_records():
    """skey -> the latest manual.jsonl record for it (stack manual, auto or dropped)."""
    out = {}
    for rec in _objects(_p("manual.jsonl")):
        if isinstance(rec, dict) and rec.get("skey"):
            out[rec["skey"]] = rec
    return out


def parse_lids(args):
    """L3 L5 or ranges L3-L9 (L3-9) -> [L3, L5, ...] in the order given, no repeats."""
    out = []
    for a in args or []:
        for part in str(a).split(","):
            part = part.strip()
            m = re.match(r"^L(\d+)-L?(\d+)$", part)
            ids = ["L%d" % n for n in range(int(m.group(1)), int(m.group(2)) + 1)] if m else [part]
            for i in ids:
                if not LID_RE.match(i):
                    raise Refused("bad row id %r (want L<n> or L<a>-L<b>)" % i)
                if i not in out:
                    out.append(i)
    return out


def set_stack(lids, stack, now=None, record=True):
    """Move live rows to the manual or auto stack: a new version of each row (same lid) plus a manual.jsonl record.
    Moving to manual stamps stackAt = now, so the rows serve first as the newest manual request. Rows already on that
    stack are left alone. Cards follow on the next make_cards(). LEARN or the human. -> the changed rows."""
    learn_or_human("move rows between card stacks")
    if stack not in STACKS:
        raise Refused("stack must be auto or manual, got %r" % (stack,))
    now = _iso(_now(now))
    out = []
    with _Lock():
        latest = {r["lid"]: r for r in items(include_retired=True)}
        missing = [l for l in lids if l not in latest]
        if missing:
            raise Refused("no row %s" % ", ".join(missing))
        for lid in lids:
            r = latest[lid]
            if r.get("status") not in LIVE:
                raise Refused("%s is %s; only a live row moves between stacks" % (lid, r.get("status")))
        for lid in lids:
            r = latest[lid]
            if stack_of(r) == stack:
                continue
            new = dict(r, stack=stack)
            if stack == "manual":
                new["stackAt"] = now
            else:
                new.pop("stackAt", None)
            _append("ledger.jsonl", new)
            if record:
                _append("manual.jsonl", _manual_record(new, stack, now))
                if stack == "auto":
                    _append("adds.jsonl", _add_record(new, now))  # manual.jsonl replays only manual rows (#235)
            out.append(new)
    return out


def _ts_num(s):
    dt = _parse_ts(s)
    return dt.timestamp() if dt else 0.0


def serve_order(rows=None, now=None):
    """A sort key for rows: manual first (newest request, then lid), then auto rows near a manual topic or work
    subject, then the other auto rows. Inside each stack a higher effective priority (priority_of(), set by add
    --priority or bump) serves first; with every priority 0 the order is the one above. Callers append their own
    tie-breaks (due, at, cid)."""
    rows = items() if rows is None else rows
    now = _now(now)
    groups, msubj = {}, set()
    for r in rows:
        if stack_of(r) != "manual":
            continue
        t = topic_of(r).lower()
        groups[t] = max(groups.get(t, 0.0), _ts_num(r.get("stackAt") or r.get("at")))
        msubj |= _row_subjects(r)

    def key(r):
        if stack_of(r) == "manual":
            return (0, -priority_of(r, now), -groups.get(topic_of(r).lower(), 0.0), _idnum(r["lid"]))
        near = topic_of(r).lower() in groups or bool(msubj and _row_subjects(r) & msubj)
        return (1, -priority_of(r, now), 0 if near else 1, 0)
    return key


def examples(topic=None, max_n=20):
    """The manual stack as few-shot examples, newest request first: [{lid, topic, kind, prompt, quote}]. LEARN reads
    them (fleet learn examples) to title new auto rows the way the human asks; an autoPrompt command gets them too."""
    rows = [r for r in items(status="confirmed") if stack_of(r) == "manual"
            and (topic is None or on_topic(r, topic))]
    rows.sort(key=serve_order())
    return [{"lid": r["lid"], "topic": topic_of(r), "kind": r.get("kind"), "prompt": card_prompt(r),
             "quote": r.get("quote")} for r in rows[:max_n]]


AUTO_PROMPT_TIMEOUT = 10
AUTO_PROMPT_MAX = 10


def _auto_prompt_cfg():
    cfg = _read_json("learn.json", {})
    a = cfg.get("autoPrompt") if isinstance(cfg, dict) else None
    return a if isinstance(a, dict) and str(a.get("run") or "").strip() else None


def _auto_prompts(rows, have_lids):
    """{lid: question} for untitled auto rows that have no card yet, from learn.json autoPrompt {"run": CMD,
    "timeoutSec": 10, "max": 10, "examples": 12}. CMD reads {"row", "examples", "maxTokens"} JSON on stdin and prints
    one question; the first line ending in "?" (12 to 160 chars, not naming the source ref or lane) is kept. Off when
    unset or when the manual stack is empty; a failure or a bad line leaves the template prompt. Runs outside the lock."""
    cfg = _auto_prompt_cfg()
    if not cfg:
        return {}
    ex = examples(max_n=int(cfg.get("examples") or 12))
    if not ex:
        return {}
    import fleet_learn_explain as fx
    timeout = float(cfg.get("timeoutSec") or AUTO_PROMPT_TIMEOUT)
    todo = [r for r in rows if r.get("status") == "confirmed" and stack_of(r) == "auto" and r["lid"] not in have_lids
            and not (r.get("title") or "").strip() and teachable(r)[0] == "teach"]
    out = {}
    for r in todo[:int(cfg.get("max") or AUTO_PROMPT_MAX)]:
        payload = {"row": {k: r.get(k) for k in ("kind", "quote", "topic", "what", "why")}, "examples": ex,
                   "maxTokens": int(cfg.get("maxTokens") or 120)}
        ok, lines, _err, _ms = fx.run_bounded(cfg["run"], payload, timeout)
        if not ok:
            continue
        ref, lane = str((r.get("source") or {}).get("ref") or ""), row_lane(r) or ""
        for ln in lines:
            q = " ".join(ln.split())
            if q.endswith("?") and 12 <= len(q) <= 160 and not (ref and ref in q) and not (lane and lane in q):
                out[r["lid"]] = q
                break
    return out


def _replay_manual(now):
    """rebuild: re-mark manual rows the sources brought back, re-add the ones they did not (Q78)."""
    res = {"marked": [], "added": []}
    km = _key_map(include_retired=False)
    for k, rec in sorted(manual_records().items(), key=lambda kv: kv[1].get("at") or ""):
        if rec.get("stack") != "manual":
            continue
        at = _parse_ts(rec.get("at")) or now
        if k in km:
            res["marked"] += [r["lid"] for r in set_stack([km[k]], "manual", now=at, record=False)]
            continue
        spec = dict(rec.get("row") or {})
        try:
            r = add_item(spec.pop("kind", None), spec.pop("origin", None), spec.pop("quote", None),
                         spec.pop("source", None), by="manual", now=at, stack="manual", record=False,
                         **{x: spec[x] for x in spec if x in MANUAL_SPEC})
        except (Refused, TypeError):
            continue
        res["added"].append(r["lid"])
        km[k] = r["lid"]
    return res


# adds.jsonl is the record of auto rows added by hand (`fleet learn add` without --manual, DECIDE's learn this, a row
# moved from the manual stack to auto), kept by rebuild (issue #235): no source re-derives a route-done, route-auth-fix
# or similar row, so before this a rebuild wiped every one. Replayed after sync and before the manual stack; a row the
# sources brought back (same skey, or a source the sources key by type:ref) is not added twice, and a drop tombstone
# newer than the record wins.

ADD_SPEC = MANUAL_SPEC + ("priority", "priorityUntil", "confirmedBy", "by", "teach")


def _add_record(r, at):
    spec = {k: r.get(k) for k in ADD_SPEC if r.get(k) not in (None, "", [], {}, 0)}
    return {"at": at, "skey": skey(r), "row": spec}


def add_records():
    """skey -> the latest adds.jsonl record for it."""
    out = {}
    for rec in _objects(_p("adds.jsonl")):
        if isinstance(rec, dict) and rec.get("skey") and isinstance(rec.get("row"), dict):
            out[rec["skey"]] = rec
    return out


def _replay_adds(now, synced):
    """rebuild: re-add the kept auto rows the sources did not bring back. synced = the (type, ref) pairs sync just
    derived (goal and decisions-log rows dedupe by source, not quote). -> {"added": [...], "skipped": n}."""
    res = {"added": [], "skipped": 0}
    km = _key_map(include_retired=False)
    drops = drop_records()
    for k, rec in sorted(add_records().items(), key=lambda kv: kv[1].get("at") or ""):
        spec = dict(rec["row"])
        src = spec.get("source") or {}
        d = drops.get(k)
        if k in km and spec.get("teach"):  # a source brought the row back: its pick is still the human's (#396)
            curate(km[k], teach=spec["teach"], now=now, record=False)
        if k in km or (str(src.get("type")), str(src.get("ref"))) in synced or (d and (d.get("at") or "") >= (rec.get("at") or "")):
            res["skipped"] += 1
            continue
        at = _parse_ts(rec.get("at")) or now
        conf = spec.pop("confirmedBy", None)
        try:
            r = add_item(spec.pop("kind", None), spec.pop("origin", None), spec.pop("quote", None),
                         spec.pop("source", None), by=spec.pop("by", None) or "manual", now=at, record=False,
                         priority=spec.pop("priority", 0) or 0, priority_until=spec.pop("priorityUntil", None),
                         teach=spec.pop("teach", None), **{x: spec[x] for x in spec if x in MANUAL_SPEC})
        except (Refused, TypeError):
            res["skipped"] += 1
            continue
        if conf and r.get("status") == "confirmed":
            r = _append("ledger.jsonl", dict(r, confirmedBy=conf))
        res["added"].append(r["lid"])
        km[k] = r["lid"]
    return res


# sourced.jsonl keeps every event LEARN turned into a row through its own source poll, and edits.jsonl every curate,
# bump and hand confirm, both kept by rebuild (issue #243). A feed serves a bounded window (the github events API:
# 300 events, about a day on a busy repo), and a full poll starts from empty cursors (github primes and emits
# nothing), so before this a rebuild lost every source row and every edit. Kept events go back through
# add_learn_item with today's config and filters (fleet_learn_sources.recheck); edits re-apply by source key after
# the drops, oldest first, so the latest wins.

def sourced_records():
    """eid -> the sourced.jsonl record for it ({at, eid, event})."""
    out = {}
    for rec in _objects(_p("sourced.jsonl")):
        if isinstance(rec, dict) and rec.get("eid") and isinstance(rec.get("event"), dict):
            out.setdefault(str(rec["eid"]), rec)
    return out


def _edit_record(r, op, at, **f):
    rec = {"at": at, "skey": skey(r), "op": op}
    rec.update({k: v for k, v in f.items() if v is not None})
    return rec


def edit_records():
    """edits.jsonl records, oldest first."""
    recs = [x for x in _objects(_p("edits.jsonl")) if isinstance(x, dict) and x.get("skey") and x.get("op")]
    return sorted(recs, key=lambda x: x.get("at") or "")


def _replay_edits(now):
    """rebuild: re-apply every kept curate, bump and hand confirm to the live row with the same source key, oldest
    first (the latest wins). A row that is gone, dropped or already in that state is skipped. -> {applied, skipped}."""
    res = {"applied": 0, "skipped": 0}
    km = _key_map(include_retired=False)
    for rec in edit_records():
        lid, op = km.get(rec["skey"]), rec.get("op")
        at = _parse_ts(rec.get("at")) or now
        try:
            if not lid:
                raise Refused("no live row")
            if op == "curate":
                curate(lid, what=rec.get("what"), why=rec.get("why"), part_of=rec.get("partOf"), now=at, record=False,
                       title=rec.get("title"), answer=rec.get("answer"), teach=rec.get("teach"))
            elif op == "bump":
                bump(lid, rec.get("priority") or 0, rec.get("priorityUntil"), now=at, record=False)
            elif op == "confirm":
                c = rec.get("confirmedBy") or {}
                confirm(lid, c.get("source") or {}, c.get("quote"), by=rec.get("by") or "manual", now=at,
                        record=False)
            else:
                raise Refused("unknown op")
        except (Refused, TypeError, ValueError):
            res["skipped"] += 1
            continue
        res["applied"] += 1
    return res


def _event_of(r):
    """The event a source row was made from, rebuilt from its first ledger version (keep_adds backfill)."""
    s = r.get("source") or {}
    fields = {}
    if r.get("edges"):
        fields["edges"] = r["edges"]
    if s.get("sourceKind") == "whosaid" and r.get("topic"):
        fields["topic"] = r["topic"]
    return {"eid": str(s.get("ref")), "source": s.get("source") or "", "sourceKind": s.get("sourceKind") or "",
            "at": r.get("at") or "", "type": {"closed": "closed", "doc": "page"}.get(r.get("kind"), "change"),
            "ref": s.get("itemRef") or "", "url": s.get("url") or "", "title": r.get("title") or "",
            "quote": r.get("quote") or "", "tags": list(r.get("tags") or []), "fields": fields}


def _history_edits(hist, adds):
    """The curate, bump and hand-confirm records one row's ledger history holds (keep_adds backfill), in the shape
    curate(), bump() and confirm() record them. Each is told apart by what it changed, not by `by` or `at`: a bump
    keeps both, and two edits can share a second. A confirm on a row adds.jsonl keeps (adds) is left to it."""
    out, prev = [], None
    for h in hist:
        if prev is not None:
            ch = lambda k: h.get(k) != prev.get(k)  # noqa: E731
            po, pp = (h.get("edges") or {}).get("part-of"), (prev.get("edges") or {}).get("part-of")
            if h.get("by") == "curate" and (ch("what") or ch("why") or ch("title") or ch("teach")
                                                or po != pp):
                out.append(_edit_record(h, "curate", h.get("at"), what=h.get("what") if ch("what") else None,
                                        why=h.get("why") if ch("why") else None,
                                        partOf=po[0] if po and po != pp else None,
                                        title=h.get("title") if ch("title") else None,
                                        teach=(h.get("teach") or "auto") if ch("teach") else None))
            if ch("bumpedAt") or ch("priority") or ch("priorityUntil"):
                out.append(_edit_record(h, "bump", h.get("bumpedAt") or h.get("at"),
                                        priority=int(h.get("priority") or 0), priorityUntil=h.get("priorityUntil")))
            if (prev.get("status") == "heard" and h.get("status") == "confirmed" and h.get("by") != "sync"
                    and h.get("confirmedBy") and skey(h) not in adds):
                out.append(_edit_record(h, "confirm", h.get("at"), confirmedBy=h["confirmedBy"], by=h.get("by")))
        prev = h
    return out


def keep_adds(dry_run=False):
    """Backfill the kept files from the ledger, so the first rebuild after an upgrade loses nothing. adds.jsonl (issue
    #235): every live auto row whose first version was not made by sync, a source or a rebuild, and whose skey has no
    record yet. sourced.jsonl (issue #243): every live row LEARN polled from a source, as the event it came from.
    edits.jsonl (issue #243): every curate, bump and hand confirm in a live row's history. Idempotent. LEARN or the
    human. -> {"kept": n, "written": n, "lids": [...], "sourced": {kept, written}, "edits": {kept, written}}."""
    learn_or_human("backfill the kept adds")
    out = {"kept": 0, "written": 0, "lids": [], "sourced": {"kept": 0, "written": 0},
           "edits": {"kept": 0, "written": 0}}
    with _Lock():
        first, latest, hist = {}, {}, {}
        for r in _rows():
            first.setdefault(r["lid"], r)
            latest[r["lid"]] = r
            hist.setdefault(r["lid"], []).append(r)
        have = add_records()
        for lid in sorted(latest, key=_idnum):
            r = latest[lid]
            if r.get("status") not in LIVE or stack_of(r) != "auto" or r.get("retired"):
                continue
            if first[lid].get("by") in ("sync", "source", "watch", "rebuild"):
                continue
            out["kept"] += 1
            k = skey(r)
            if k in have:
                continue
            out["lids"].append(lid)
            if not dry_run:
                _append("adds.jsonl", _add_record(dict(r, by=first[lid].get("by")), first[lid].get("at")))
                out["written"] += 1
            have[k] = True  # a confirm on it rides in adds.jsonl, not edits.jsonl (a dry run counts the same)
        have_src = sourced_records()
        have_ed = {json.dumps(x, sort_keys=True) for x in edit_records()}
        for lid in sorted(latest, key=_idnum):
            r, f = latest[lid], first[lid]
            if r.get("status") not in LIVE:
                continue
            src = f.get("source") or {}
            if f.get("by") == "source" and src.get("type") == "watch" and src.get("ref"):
                out["sourced"]["kept"] += 1
                if str(src["ref"]) not in have_src:
                    if not dry_run:
                        _append("sourced.jsonl", {"at": f.get("at"), "eid": str(src["ref"]), "event": _event_of(f)})
                    have_src[str(src["ref"])] = True
                    out["sourced"]["written"] += 1
            for rec in _history_edits(hist[lid], have):
                out["edits"]["kept"] += 1
                key = json.dumps(rec, sort_keys=True)
                if key in have_ed:
                    continue
                if not dry_run:
                    _append("edits.jsonl", rec)
                have_ed.add(key)
                out["edits"]["written"] += 1
    return out


def parse_source(text):
    """CLI form TYPE:REF (a bare REF becomes manual:REF)."""
    _need(text, "source")
    t, sep, ref = text.partition(":")
    if not sep or not t or not ref or not re.match(r"^[a-z][a-z0-9-]*$", t):
        return {"type": "manual", "ref": text}
    return {"type": t, "ref": ref}


# ---------------------------------------------------------------- sync

def _norm(text):
    return " ".join((text or "").split()).lower()


# ---------------------------------------------------------------- relevance: teach work, skip fleet plumbing (#23 #24)
# LEARN teaches what the human needs in meetings: which PR changes what, what was decided and why, which ticket
# tracks it. Rows about the fleet's own operation (lane lifecycle, desk or kit setup, routing, launch or park,
# tooling installs) and rows whose quote answers nothing on its own are skipped by default. Override per line with
# "learn: teach" / "learn: skip" in the quote or done line, or per lane with {"learn": "teach"|"skip"} in its goal.

DESKS = ("ROUTE", "DECIDE", "WATCH", "LEARN", "AUTH", "BROWSE", "LISTEN", "OUTBOX", "INBOX", "DECISIONS", "ORCHESTRATOR")
FILTERED_SOURCES = ("decisions-log", "goal", "route-done")  # manual, decide-learn-this and watch rows are not filtered
_NOT_TICKETS = {"UTF", "ISO", "SHA", "RFC", "HTTP", "TLS", "AES", "IPV", "GPT", "PEP", "CVE"}
_TICKET_RE = re.compile(r"\bAB#\d+\b|\b[A-Z][A-Z0-9]{1,9}-\d+\b")
_PR_RE = re.compile(r"\b[\w.-]+/[\w.-]+#\d+\b|(?<![\w&#/])#\d{1,6}\b|(?<![\w!])![0-9]{3,}\b")
_RELEASE_RE = re.compile(r"(?<![\w.])v?\d+\.\d+\.\d+(?:-[a-z]+\.?\d*)?(?![.\d])")
# Kit and tooling words mark a plumbing lane wherever they sit in its name ("kit-pane-slots", "fleetkit-desk-windows").
# "desk" only does as the lead token ("desk-ui", "desks-layout"): a work lane named for the desk it serves
# ("questions-desk", "buy-desk") is work, and the fleet's own desks are whole names in DESKS (#43).
PLUMBING_LANE_TOKENS = ("kit", "fleet", "fleetkit", "tmux", "mesh", "mcp", "launchd", "dotfiles", "zerotier")
PLUMBING_LANE_LEADS = ("desk", "desks")
_STRONG_RE = re.compile(r"tmux-agent-fleet-kit|\bfleet[ -]kit\b|\bfleet_mesh\b|\blane-env\b|\bdesk[AB]\b"
                        r"|\bdesks? (?:rename|slots?|layout)\b|\bMCP server|\blaunchd\b|\bzerotier\b|\bmosh\b", re.I)
_WEAK_RE = re.compile(r"\b(?:launch|launched|park|parked|reopen|relaunch|retire|cleanup|clean up|refresh|relay|relayed"
                      r"|routing|lanes?|desk|inbox|mesh|install|installed|upgrade|update to latest|ssh|tmux|handoff)\b"
                      r"|/refresh", re.I)
_PROCESS_RE = re.compile(r"^\s*(?:wrote|git|gh|fleet|fleet-goal|bun|npm|pnpm|python3?|bash|ls|jq|cat|pass|fail|ok)\b",
                         re.I)
_BOILER_RE = re.compile(r"^route-done(?: addendum)?[:,]?\s*\S+?[:,]?\s*(?:parked\s*\([^)]*\))?[.:,]?\s*", re.I)
_OVERRIDE_RE = re.compile(r"\blearn:\s*(skip|teach)\b", re.I)
_QID_RE = re.compile(r"^Q\d+$", re.I)
_OPTION_RE = re.compile(r"^\d*-?[a-d]$|^\(?[a-d]\)?$", re.I)
_META_WORDS = {"yours", "your", "recs", "rec", "recommended", "on", "all", "ok", "okay", "yes", "no", "go", "option",
               "answer", "it", "the", "typed", "desk"}
ANSWER_MIN_WORDS = 3


def subjects(text):
    """Work subjects named in text, tickets first, then PRs, then releases: ["PROJ-12", "acme/widget#7", "v1.2.0"].
    Azure Boards AB#<n> ids count as tickets."""
    out = []
    for rx in (_TICKET_RE, _PR_RE, _RELEASE_RE):
        for m in rx.findall(text or ""):
            if rx is _TICKET_RE and m.split("-")[0] in _NOT_TICKETS:
                continue
            if m not in out:
                out.append(m)
    return out


def answer_bearing(quote):
    """False for a quote that answers nothing on its own: bare option letters ("a", "9a", "13-a", "12c"),
    "yours recs on all = a", one- or two-word step names ("issues filed", "stage it")."""
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'._/#-]*", quote or "")
    kept = [w for w in words if not _QID_RE.match(w) and not _OPTION_RE.match(w) and w.lower() not in _META_WORDS]
    return len(kept) >= ANSWER_MIN_WORDS


def _with_option_text(did, verbatim, calls):
    """Issue #59: a bare letter ("b") answer takes its option text from the call's stored options ("b: retry once"),
    so it bears an answer on its own; anything else, or an id with no stored option of that letter, is unchanged."""
    if answer_bearing(verbatim):
        return verbatim
    if calls[0] is None:
        calls[0] = mesh.decisions()
    row = mesh._find_row(calls[0], did)
    return mesh.answer_with_text(row, verbatim) if row else verbatim


_PICK_RE = re.compile(r"^\s*(?:Q?(\d+)\s*-?\s*)?\(?([a-h])\)?(?:\s*[:,.)]|\s*$|(?<=\d[a-h])\s)", re.I)


_INLINE_OPT_RE = re.compile(r"\(([a-h])(?:,\s*rec)?\)\s*(.+?)(?=[;/]?\s*\([a-h](?:,\s*rec)?\)\s|\n|$)", re.S)


def inline_options(question):
    """Options written into a desk question ("(a, rec) kill both; (b) keep them") as [{letter, text}], for a call
    that stored none; the first run of letters from a only."""
    out = []
    for m in _INLINE_OPT_RE.finditer(" ".join((question or "").split())):
        if m.group(1) != chr(ord("a") + len(out)):
            break
        out.append({"letter": m.group(1), "text": m.group(2).strip(" ;,.")})
    return out


def picked_option(did, verbatim, calls):
    """The option an answer picked, as "<letter>: <text>" from the call's stored options, or "" (issue #253).
    A pick is a leading letter with this call's number ("357a but be careful", "13-a"), or one followed by ":",
    ")" or "," ("a: accept as written"); a leading "a falling back ..." is read as prose, never as a pick. ""
    when the answer already carries that option's text, or the call has no such option."""
    m = _PICK_RE.match(verbatim or "")
    if not m or (m.group(1) and str(did).upper().lstrip("Q") != m.group(1)):
        return ""
    if calls[0] is None:
        calls[0] = mesh.decisions()
    row = mesh._find_row(calls[0], did)
    letter = m.group(2).lower()
    o = next((o for o in mesh.option_list(row) if o["letter"] == letter), None) if row else None
    if o is None and row:
        o = next((o for o in inline_options(row.get("question")) if o["letter"] == letter), None)
    if not o or _norm(o["text"]) in _norm(verbatim):
        return ""
    return "%s: %s" % (o["letter"], o["text"])


def _plumbing_lane(name):
    if not name:
        return False
    if name in DESKS:
        return True
    toks = [t for t in re.split(r"[^a-z0-9]+", name.lower()) if t]
    if toks and toks[0] in PLUMBING_LANE_LEADS:
        return True
    return any(t in PLUMBING_LANE_TOKENS for t in toks)


def relevance(text, lane=None, asker=None, field=None, title="", lane_override=None):
    """("teach"|"skip", reason) for one candidate row. A line's own "learn: teach|skip" wins, then the lane's goal
    file {"learn": ...}, then the default rules: plumbing lane, desk instruction with no work subject, kit or
    tooling text, lifecycle words with no work subject, a done[] step that is process evidence."""
    m = _OVERRIDE_RE.search(text or "")
    if m:
        return m.group(1).lower(), "learn: %s in the line" % m.group(1).lower()
    if lane_override in ("skip", "teach"):
        return lane_override, "learn: %s in the lane's goal file" % lane_override
    body = _BOILER_RE.sub("", text or "", count=1)
    subj = subjects(body + " " + (title or ""))
    if lane not in DESKS and _plumbing_lane(lane):
        return "skip", "plumbing lane"
    if (asker in DESKS or lane in DESKS) and not subj:
        return "skip", "desk instruction with no work subject"
    if _STRONG_RE.search(body):
        return "skip", "fleet kit or tooling setup"
    if _WEAK_RE.search(body) and not subj:
        return "skip", "fleet lifecycle or routing with no work subject"
    if field == "done" and (not subj or _PROCESS_RE.match(body)):
        return "skip", "process step, not a work fact"
    return "teach", "work"


def question_title(question, lane=None):
    """A desk question as a card prompt, only when it is question-shaped: the question itself if short, else its
    first sentence that ends in "?" with leading "label:" segments stripped. "" when none fits."""
    q = " ".join((question or "").split())
    cands = [q] if len(q) <= 160 else []
    cands += [s for s in re.split(r"(?<=[.?!])\s+", q) if s.endswith("?")][:1]
    for s in cands:
        if not s.endswith("?"):
            continue
        prev = None
        while prev != s:
            prev, s = s, re.sub(r"^[^:?]{1,60}:\s+", "", s)
        s = s[:1].upper() + s[1:]
        if 12 <= len(s) <= 160 and not (lane and lane in s):
            return s
    return ""


_INLINE_OPTS_RE = re.compile(r"\s*\(a(?:,\s*rec)?\)\s.*$", re.S)  # "(a, rec) do X; (b) do Y" options in the question
TITLE_MAX = 200
GENERIC_Q_WORDS = 6


def _fit(subject, tail):
    """subject + tail in TITLE_MAX characters, the subject cut at a word if it must be."""
    room = TITLE_MAX - len(tail)
    if len(subject) > room:
        subject = subject[:max(room - 1, 0)].rsplit(" ", 1)[0].rstrip(" ,;:.") + "\u2026"
    return subject + tail


def decision_title(question, lane=None):
    """The card prompt for a decisions-log row, from the whole desk item (issue #253), never just its first "?"
    sentence: question_title() cut "Widget export, header rule. Accept, edit, drop or split?" down to "Accept,
    edit, drop or split?" and gave "" when no short "?" sentence was left. Reads the first paragraph with inline
    "(a, rec) ..." options cut, then takes the first that fits TITLE_MAX and does not name the lane: the whole
    paragraph when it is the question; the first "?" sentence with its "label:" kept, led by the sentence before it
    when it is generic (GENERIC_Q_WORDS or fewer words, no ticket or PR); the subject sentence asked about. ""
    only for an empty question."""
    para = re.split(r"\n\s*\n", (question or "").strip())[0]
    q = _INLINE_OPTS_RE.sub("", " ".join(para.split())).strip()
    if not q:
        return ""
    sents = [x for x in re.split(r"(?<=[.?!])\s+", q) if x]
    qi = next((i for i, x in enumerate(sents) if x.endswith("?")), None)
    cands = [q] if q.endswith("?") and len(q) <= TITLE_MAX else []
    if qi is not None:
        ask = sents[qi]
        if qi and len(ask.split()) <= GENERIC_Q_WORDS and not subjects(ask):
            cands.append(_fit(sents[qi - 1].rstrip(" .:;"), ": %s%s" % (ask[:1].lower(), ask[1:])))
        cands.append(_fit(ask[:-1].rstrip(), "?"))
        cands.append(question_title(q, lane=lane))
    cands.append(_fit(sents[0].rstrip(" .:;?"), ": what was decided?"))
    for t in cands:
        if t and not (lane and lane in t):
            return t
    return ""


def _by_source():
    out = {}
    for r in items(include_retired=True):
        s = r.get("source") or {}
        if r.get("status") in LIVE:
            out[(s.get("type"), str(s.get("ref")))] = r
        else:
            out.setdefault((s.get("type"), str(s.get("ref"))), r)
    return out


def _questions():
    out = {}
    for d in mesh.decisions(repair=False):
        if d.get("id") and d.get("question"):
            for i in [d["id"]] + list(d.get("aliases") or []):  # issue #58: log rows may carry an old desk id
                out[i] = d["question"]
    return out


def _lane_goal_file(name):
    """The goal file a lane was launched with ($FLEET_STATE/launch/<name>.txt names it), or None."""
    if not name or "/" in name or name.startswith("."):
        return None
    try:
        with open(os.path.join(mesh.state_dir(), "launch", "%s.txt" % name)) as f:
            m = re.search(r"(~|/)[^ \"']*\.json", f.read())
    except OSError:
        return None
    p = os.path.expanduser(m.group(0)) if m else None
    return p if p and os.path.exists(p) else None


def _goal_override(g):
    """{"learn": "skip"|"teach"} in a goal file, or "learn: skip|teach" in its goal text."""
    if not isinstance(g, dict):
        return None
    v = g.get("learn")
    if isinstance(v, str) and v.strip().lower() in ("skip", "teach"):
        return v.strip().lower()
    m = _OVERRIDE_RE.search(g.get("goal") or "") if isinstance(g.get("goal"), str) else None
    return m.group(1).lower() if m else None


def _lane_override(name):
    p = _lane_goal_file(name)
    if not p:
        return None
    try:
        with open(p) as f:
            return _goal_override(json.load(f))
    except (OSError, ValueError):
        return None


def _skip(res, why, ref, reason):
    res.setdefault("skipped", {}).setdefault(why, []).append({"ref": ref, "reason": reason})


def _revisions():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import fleet_revisions  # issue #60
    return fleet_revisions


def revision_counts(days=7):
    """Issue #60: revisions per asker lane per day, with the lanes above their usual rate (a signal, not a block)."""
    return _revisions().report(days, state=mesh.state_dir())


def _sync_decisions(res, now):
    path = os.path.join(mesh.state_dir(), "decisions-log.jsonl")
    res["decisionsLog"] = {"path": path, "present": os.path.exists(path), "read": 0, "skipped": 0}
    st = res["decisionsLog"]
    if not st["present"]:
        return []
    answers, heard = {}, []
    calls = [None]  # decisions.jsonl rows, read once on the first bare letter (#59)
    log = mesh.answer_log()
    history = mesh.decision_answer_history(log=log)
    numbers = {id(row): number for row, number in zip(log.rows, log.line_numbers)}
    st["read"] = len(log.rows) + log.damaged_count
    st["skipped"] = st["read"] - len([row for row in history if id(row) in numbers])
    for line in history:
        n = numbers.get(id(line))
        r = dict(line)
        if mesh.is_elsewhere(r):  # a report of what the human said, not their words to learn from
            answers.pop(str(r.get("id")), None)
            st["skipped"] += 1
            continue
        if r.get("retry") is True or not isinstance(r.get("verbatim"), str) or not r["verbatim"].strip():
            st["skipped"] += 1
            continue
        if r.get("id"):
            r["verbatim"] = _with_option_text(str(r["id"]), r["verbatim"], calls)
            answers[str(r["id"])] = (n, r)
        elif r.get("kind") == "decided-on-call":
            heard.append((n, r))
        else:
            st["skipped"] += 1
    qs, have = _questions(), _by_source()
    ordered = sorted(answers.items(), key=lambda kv: kv[1][0] or float("inf"))
    # fold: a bare answer ("a", "13-a") goes into the row that holds its full option text (a row that names its
    # id, e.g. 'the human typed "13-a" (desk Q12): (a) ...'); a row that repeats an earlier answer folds into it.
    folded, overrides = {}, {}
    for did, (n, r) in ordered:
        v = r["verbatim"]
        if not answer_bearing(v):
            rx = re.compile(r"(?<![A-Za-z0-9])%s(?![0-9])" % re.escape(did))
            into = next((d2 for d2, (n2, r2) in ordered if d2 != did and rx.search(r2["verbatim"])
                         and answer_bearing(r2["verbatim"])), None)
            if into:
                folded[did] = into
            continue
        nv = _norm(v)
        for d2, (n2, r2) in ordered:
            if d2 == did or n2 is None or (n is not None and n2 >= n):
                continue
            n2v = _norm(r2["verbatim"])
            if len(n2v) >= 20 and nv.startswith(n2v) and answer_bearing(r2["verbatim"]):
                folded[did] = d2
                break
    for did, into in folded.items():
        res.setdefault("folded", []).append([did, into])
    for did, (n, r) in ordered:
        src = {"type": "decisions-log", "ref": did, "path": "$FLEET_STATE/decisions-log.jsonl", "line": n}
        asker = r.get("asker")
        if asker:
            src["asker"] = asker
        v, q = r["verbatim"], qs.get(did, "")
        if did in folded:
            continue
        if not answer_bearing(v):
            _skip(res, "answerless", did, "bare answer with no row holding its option text")
            continue
        if asker not in overrides:
            overrides[asker] = _lane_override(asker)
        verdict, why = relevance(v, lane=asker, asker=asker, title=q, lane_override=overrides[asker])
        if verdict == "skip":
            _skip(res, "plumbing", did, why)
            continue
        links = [{"type": "decisions-log", "ref": d} for d, into in sorted(folded.items()) if into == did]
        subj = subjects(q + " " + v)
        old = have.get(("decisions-log", did))
        if old is None:
            row = add_item("decision", "fleet", v, src, title=decision_title(q, lane=asker), links=links,
                           topic=subj[0] if subj else (asker or did), by="sync", now=now,
                           teach="lane" if overrides[asker] == "teach" else None)
            res["added"].append(row["lid"])
        elif old.get("status") in LIVE and old.get("quote") != v:
            row = supersede(old["lid"], v, src, now=now)
            res["superseded"].append([old["lid"], row["lid"]])
    for n, r in heard:
        ref = "line:%d" % n
        if ("decisions-log", ref) in have:
            continue
        if not answer_bearing(r["verbatim"]):
            _skip(res, "answerless", ref, "bare heard line")
            continue
        why = fleet_call_lines.verdict(r["verbatim"])
        if why:  # a fixed label and the ref only: the call line itself goes into no log
            _skip(res, why, ref, "call line: %s" % why)
            continue
        if relevance(r["verbatim"])[0] == "skip":
            _skip(res, "plumbing", ref, relevance(r["verbatim"])[1])
            continue
        src = {"type": "decisions-log", "ref": ref, "path": "$FLEET_STATE/decisions-log.jsonl", "line": n,
               "kind": "decided-on-call", "speaker": r.get("asker"), "clock": r.get("clock")}
        subj = subjects(r["verbatim"])
        row = add_item("decision", "fleet", r["verbatim"], src, status="heard",
                       topic=subj[0] if subj else (r.get("from") or "call"), by="sync", now=now)
        res["added"].append(row["lid"])
    return [(did, n, r) for did, (n, r) in ordered]


def _min_score():
    for f in (os.path.join(mesh.state_dir(), "watch.json"), _p("learn.json")):
        try:
            with open(f) as fh:
                v = (json.load(fh).get("learn") or {}).get("minScore")
            if isinstance(v, (int, float)):
                return v
        except (FileNotFoundError, ValueError, AttributeError):
            continue
    return 1


# Bare git events (issue #282): a branch or tag created or deleted, and a push with no commit message (the github
# adapter's fallback quote "pushed <sha12> to <branch>", lib/watch_sources/github.py map_event) say nothing that
# was decided, so they never become rows. A push that carries a commit message goes through as before.
GIT_REF_TYPES = {"create.branch": "git-create", "create.tag": "git-create",
                 "delete.branch": "git-delete", "delete.tag": "git-delete"}
_BARE_PUSH_RE = re.compile(r"^pushed [0-9a-f]{0,40} to \S*$")
_BARE_REF_RE = re.compile(r"^(create|delete) (branch|tag) \S+$")
GIT_SKIP_LABELS = (("git-create", "create"), ("git-delete", "delete"), ("git-bare-push", "bare push"))


def git_event_noise(event=None, quote=None):
    """The skip label for a bare git event, else None. An event is judged by its type (and, for a push, by its quote
    being the adapter's own fallback); a bare quote (fleet learn add) by its shape alone."""
    if isinstance(event, dict):
        t = str(event.get("type") or "")
        if t in GIT_REF_TYPES:
            return GIT_REF_TYPES[t]
        if t == "push":
            f = event.get("fields") if isinstance(event.get("fields"), dict) else {}
            q = str(event.get("quote") or "").strip()
            fallback = "pushed %s to %s" % (str(f.get("head") or "")[:12], f.get("branch") or "")
            return "git-bare-push" if q == fallback or _BARE_PUSH_RE.match(q) else None
        return None
    q = " ".join(str(quote or "").split())
    m = _BARE_REF_RE.match(q)
    if m:
        return "git-" + m.group(1)
    return "git-bare-push" if _BARE_PUSH_RE.match(q) else None


def add_learn_item(event, now=None, by="watch", res=None):
    """One WATCH event (a watch/events.jsonl row, or an event LEARN polled itself through the same adapters) -> an
    outside ledger row, keyed (watch, eid) either way. None for a dupe or an empty quote. A call decision (whosaid)
    is heard, not confirmed, and is skipped when a live row already has the same words (the decisions log may have
    brought it in already). fields.edges become the row's entity links."""
    if not isinstance(event, dict) or not event.get("eid"):
        raise Refused("a LEARN-ITEM needs an event with an eid")
    if not str(event.get("quote") or "").strip():
        return None
    if ("watch", str(event["eid"])) in _by_source():
        return None
    t = str(event.get("type") or "")
    noise = git_event_noise(event)
    if noise:
        if res is not None:  # a fixed label and the eid only: the ref and quote name branches, kept out of the log
            _skip(res, noise, str(event["eid"]), "bare git event: %s" % t)
        return None
    call = event.get("sourceKind") == "whosaid"
    if call and not fleet_call_lines.is_decision(event.get("quote")):
        return None  # filler or personal talk (lib/fleet_call_lines.py); events written before the fix stay out too
    if call:
        q = _norm(event.get("quote"))
        if any(_norm(r.get("quote")) == q for r in items()):
            return None
    kind = ("decision" if call else
            "change" if any(w in t for w in ("merged", "release", "transition")) else
            "closed" if "closed" in t else "doc" if t.startswith("page") else "change")
    src = {"type": "watch", "ref": str(event["eid"]), "source": event.get("source"),
           "sourceKind": event.get("sourceKind"), "url": event.get("url"), "itemRef": event.get("ref")}
    links = [{"type": event.get("sourceKind") or "watch", "ref": event.get("ref"), "eid": event["eid"],
              "url": event.get("url")}]
    fields = event.get("fields") if isinstance(event.get("fields"), dict) else {}
    topic = str((fields.get("topic") if call else None) or event.get("ref") or event.get("source") or "watch")
    row = add_item(kind, "outside", event["quote"], src, title=event.get("title") or "", links=links,
                   tags=event.get("tags") or [], topic=topic, by=by, status="heard" if call else "confirmed",
                   now=now, edges=fields.get("edges"))
    return row


def _sync_sources(res, now, source_events=None):
    """Events from sources.json (Q702). A rebuild passes the events it polled first; a plain sync polls from the
    stored cursors. A failing source is reported in res["sources"] and skipped by a sync (a rebuild aborts)."""
    mod = _sources_mod()
    if source_events is None:
        cur = _read_json("cursors.json", {})
        try:
            source_events = mod.poll_all(cursors=cur.get("sources") or {})
        except mod.SourceFailed as e:
            res["sources"] = {"error": str(e)}
            return
        except (OSError, ValueError) as e:
            res["sources"] = {"error": "config: %s" % e}
            return
    events = list(source_events.get("events") or [])
    at_of, extra = {}, set()
    if source_events.get("kept") is not None:  # a rebuild: the events the feeds no longer serve (issue #243)
        polled = {str(e.get("eid")) for e in events if isinstance(e, dict)}
        recs = sorted(source_events["kept"], key=lambda x: x.get("at") or "")
        ok, gone = mod.recheck([x["event"] for x in recs if str(x.get("eid")) not in polled])
        at_of = {str(x["eid"]): x.get("at") for x in recs}  # a row keeps the time it was first polled
        res["keptSourced"] = {"replayed": 0, "dropped": gone}
        extra = {str(e.get("eid")) for e in ok}
        events += ok
    have = sourced_records()
    for ev in events:
        eid = str(ev.get("eid")) if isinstance(ev, dict) else ""
        row = add_learn_item(ev, now=_parse_ts(at_of.get(eid) or "") or now, by="source", res=res)
        if row:
            res["added"].append(row["lid"])
            if at_of and eid in extra:
                res["keptSourced"]["replayed"] += 1
            if eid not in have:  # LEARN polled this one itself: keep it for the next rebuild (issue #243)
                _append("sourced.jsonl", {"at": row["at"], "eid": eid, "event": ev})
                have[eid] = True
    res["sources"] = {"polled": source_events.get("sources") or [], "secretDropped":
                      source_events.get("secretDropped", 0), "dropped": source_events.get("dropped") or {},
                      "drainCapped": source_events.get("drainCapped") or [],
                      "drainStopped": source_events.get("drainStopped") or {}}
    if source_events.get("cursors"):
        cur = _read_json("cursors.json", {})
        cur.setdefault("sources", {}).update(source_events["cursors"])
        _write("cursors.json", json.dumps(cur, indent=1, sort_keys=True) + "\n")


def _sync_watch(res, now):
    path = os.path.join(mesh.state_dir(), "watch", "events.jsonl")
    cur = _read_json("cursors.json", {})
    start = int(cur.get("watch-events") or 0)
    lines = mesh._read_lines(path)
    if start > len(lines):
        start = 0
    res["watchEvents"] = {"path": path, "present": os.path.exists(path), "read": len(lines) - start}
    ms = _min_score()
    for ln in lines[start:]:
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(ev, dict) or ev.get("origin", "outside") != "outside":
            continue  # call events (origin call) reach LEARN through decisions-log.jsonl as decided-on-call rows
        # Event.is_learn_item(minScore) in lib/fleet_watch_contract.py: a routed kind and score >= minScore
        if ev.get("kind") not in ROUTED_KINDS or not isinstance(ev.get("score"), (int, float)) or ev["score"] < ms:
            continue
        row = add_learn_item(ev, now=now, res=res)
        if row:
            res["added"].append(row["lid"])
    cur["watch-events"] = len(lines)
    _write("cursors.json", json.dumps(cur, indent=1, sort_keys=True) + "\n")


def _goal_text(d):
    if isinstance(d, str):
        return d
    if isinstance(d, dict):
        for k in ("summary", "what", "evidence", "text", "title", "decision"):
            if isinstance(d.get(k), str) and d[k].strip():
                return d[k]
        return json.dumps(d, sort_keys=True)
    return ""


def _read_goal(path):
    with open(path) as f:
        g = json.load(f)
    if not isinstance(g, dict) or any(g.get(k) is not None and not isinstance(g[k], list)
                                      for k in ("done", "decisions")):
        raise ValueError("invalid goal")
    return g


def _goal_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _goal_identity(name, entry, g):
    lane_id = entry.get("laneId") or "legacy-" + _goal_hash([name, entry.get("session_id")])
    created = g.get("createdAt")
    goal_id = _goal_hash(["createdAt", created] if created else ["goal", g.get("goal")])
    return "%s:%s" % (lane_id, goal_id)


def _goal_record(name, entry, g, path):
    return {"goal": g, "path": path, "identity": _goal_identity(name, entry, g),
            "legacySession": entry.get("legacyLaneSession")}


def sync_goal(path, lane, now=None, res=None):
    """Import an explicitly supplied goal file."""
    try:
        g = _read_goal(path)
    except (OSError, ValueError, RecursionError) as e:
        raise Refused("cannot read goal file %s: %s" % (path, e))
    with _goal_lock("import"):
        entry = mesh.load_roster().get(lane)
        record = _goal_record(lane, entry or {}, g, path)
        if g.get("createdAt"):
            # The named goal file can outlive or predate a roster row. Keep its prior
            # identity when the same name, absolute path and creation time are unambiguous.
            goal_id = record["identity"].rpartition(":")[2]
            identities = set()
            for (kind, ref), row in _by_source().items():
                source = row.get("source") or {}
                old_path = source.get("path")
                identity, _, slot = ref.rpartition(":")
                if (kind == "goal" and source.get("lane") == lane and isinstance(old_path, str)
                        and os.path.abspath(old_path) == os.path.abspath(path)
                        and slot.startswith("item[") and identity.endswith(":" + goal_id)):
                    identities.add(identity)
            if record["identity"] not in identities and len(identities) == 1:
                record["identity"] = identities.pop()
        return _import_goal(record, lane, now, res, add_records())


def _legacy_goal_items(have, lane, path):
    refs = re.compile(re.escape(lane) + r":(?:done|decisions)\[\d+\]")
    rows = {}
    for (kind, ref), row in have.items():
        source_path = (row.get("source") or {}).get("path")
        quote = row.get("quote")
        if (kind == "goal" and refs.fullmatch(ref) and isinstance(quote, str)
                and isinstance(source_path, str) and os.path.abspath(source_path) == os.path.abspath(path)):
            rows.setdefault(quote, []).append(row)
    return rows


def _import_goal(record, lane, now, res, kept):
    """Import using the same item identity for manual, migrated and parked goals."""
    g, path, identity = record["goal"], record["path"], record["identity"]
    res = res if res is not None else {}
    have, out = _by_source(), []
    legacy_items = _legacy_goal_items(have, lane, path)
    bindings = _goal_cursor().get("legacyItems", {})
    original_bindings = dict(bindings)
    legacy_session = record.get("legacySession")
    older_identity = _goal_identity(lane, {"session_id": legacy_session}, g) if legacy_session else None
    unrostered_identity = _goal_identity(lane, {}, g) if g.get("createdAt") else None
    created = _parse_ts(g.get("createdAt"))
    lane_ov = _goal_override(g)
    gsubj = subjects(g.get("goal") if isinstance(g.get("goal"), str) else "")
    for field, kind in (("done", "done"), ("decisions", "decision")):
        for d in g.get(field) or []:
            text = _goal_text(d)
            if not text.strip():
                continue
            slot = "item[%s]" % _goal_hash(text)
            ref = "%s:%s" % (identity, slot)
            previous = have.get(("goal", ref))
            if not previous and older_identity:
                previous = have.get(("goal", "%s:%s" % (older_identity, slot)))
            if not previous and unrostered_identity:
                candidate = have.get(("goal", "%s:%s" % (unrostered_identity, slot)))
                source_path = (candidate or {}).get("source", {}).get("path")
                if isinstance(source_path, str) and os.path.abspath(source_path) == os.path.abspath(path):
                    previous = candidate
            if not previous:
                for old in legacy_items.get(text, ()):
                    key = skey(old)
                    owner = bindings.get(key)
                    learned = _parse_ts(old.get("at"))
                    if owner in (identity, older_identity) and owner is not None:
                        previous = old
                        break
                    if owner is None and (not created or (learned and created <= learned)):
                        bindings[key] = identity
                        previous = old
                        break
            if previous:
                _keep_goal_item(previous, kept)
                continue
            verdict, why = relevance(text, lane=lane, field=field, lane_override=lane_ov)
            if verdict == "skip":
                _skip(res, "plumbing", "goal:" + ref, why)
                continue
            if not answer_bearing(text) and not _OVERRIDE_RE.search(text):
                _skip(res, "answerless", "goal:" + ref, "step name with no answer in it")
                continue
            subj = subjects(text) or gsubj
            row = add_item(kind, "fleet", text, {"type": "goal", "ref": ref, "path": path, "lane": lane},
                           title="", topic=subj[0] if subj else lane, by="sync", now=now,
                           teach="lane" if lane_ov == "teach" else None)
            have[("goal", ref)] = row
            _keep_goal_item(row, kept)
            out.append(row["lid"])
    if bindings != original_bindings:
        with _goal_lock("queue"):
            cur = _goal_cursor()
            cur["legacyItems"] = bindings
            _write(_GOAL_CURSOR, json.dumps(cur, sort_keys=True) + "\n")
    return out


def _keep_goal_item(row, kept):
    # A pending snapshot can be retried after the ledger write and before this write.
    key = skey(row)
    if key not in kept and row.get("status") in LIVE:
        kept[key] = _append("adds.jsonl", _add_record(row, row["at"]))


_GOAL_SNAPSHOT_ERRORS = (OSError, ValueError, RecursionError, Refused)
_GOAL_CURSOR = "goal-cursors.json"


@contextlib.contextmanager
def _goal_lock(name):
    with open(_guard(_p(".goal-" + name + ".lock")), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _goal_cursor():
    try:
        with open(_p(_GOAL_CURSOR)) as f:
            cur = json.load(f)
        if not isinstance(cur, dict) or any(not isinstance(cur.get(k, {}), dict)
                                           for k in ("legacy", "learned", "legacyItems")):
            raise ValueError("invalid completed-goal cursor")
        return cur
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as e:
        raise Refused("cannot read %s; restore a valid copy or rename the damaged file and retry"
                      % os.path.join(mesh.state_dir(), "learn", _GOAL_CURSOR)) from e


def _pending_goals():
    path = _guard(_p("pending-goals"))
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _snapshot_record(name, entry, path, g):
    saved = {k: g[k] for k in ("createdAt", "goal", "learn", "done", "decisions") if k in g}
    record = _goal_record(name, entry, saved, path)
    return record, _goal_hash([record["identity"], saved])


def _queue_goal(record, suffix, directory, waiting):
    latest = max((int(entry.partition(".")[0]) for entry in waiting
                  if entry.partition(".")[0].isascii() and entry.partition(".")[0].isdigit()), default=0)
    order = max(time.time_ns(), latest + 1)
    with tempfile.NamedTemporaryFile(mode="w", prefix=".snapshot-", dir=directory, delete=False) as f:
        tmp = f.name
        try:
            json.dump(record, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, _guard(os.path.join(directory, ("%020d" % order) + suffix)))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _save_goal(name, record, key, cur):
    if key in cur.get("learned", {}):
        return
    directory = _pending_goals()
    waiting = os.listdir(directory)
    suffix = ".%s.%s.json" % (name, key)
    if not any(entry.endswith(suffix) for entry in waiting):
        _queue_goal(record, suffix, directory, waiting)


def _capture_parked_goal(name, entry, completed):
    """Capture at park, or return a fingerprint allowing an unchanged file to be retried."""
    result = {"goalSnapshot": False, "goalSnapshotRetry": None}
    path = entry.get("goalFile") or _lane_goal_file(name)
    if not path:
        return result  # inline goal
    launch = entry.get("goalLaunchAt")
    if not isinstance(launch, (float, int)):
        # Older launch stamps have only second precision. Refuse the ambiguous second.
        stamps = [_parse_ts(entry.get(field)) for field in ("at", "resumedAt")]
        launch = max((stamp.timestamp() + 1 for stamp in stamps if stamp), default=0)
    if not (0 < launch < completed):
        print("WARN %s: skipped Learn capture because a completion newer than launch could not be verified"
              % name, file=sys.stderr)
        return result
    try:
        g = _read_goal(path)
        record, key = _snapshot_record(name, entry, path, g)
        result["goalSnapshotRetry"] = {"path": path, "digest": _goal_hash(g), "key": key}
        with _goal_lock("queue"):
            _save_goal(name, record, key, _goal_cursor())
    except _GOAL_SNAPSHOT_ERRORS as e:
        detail = ": %s" % e if isinstance(e, Refused) else ""
        print("WARN could not save the completed goal of %s%s" % (name, detail), file=sys.stderr)
    else:
        result = {"goalSnapshot": True, "goalSnapshotRetry": None}
    return result


def _capture_legacy_goal(name, entry, replacing=False):
    if entry.get("goalState") != "achieved" or entry.get("status") not in (None, "parked", "done"):
        return
    retry = entry.get("goalSnapshotRetry")
    if retry is not None and (not isinstance(retry, dict) or
                              any(not isinstance(retry.get(k), str) or not retry[k]
                                  for k in ("path", "key", "digest"))):
        raise Refused("invalid completed-goal retry record")
    if not retry and "goalSnapshot" in entry:
        return
    old = _read_json("cursors.json", {}) if not retry else {}
    old_goals = old.get("goals") if isinstance(old, dict) else None
    already_learned = isinstance(old_goals, dict) and old_goals.get(name) == "achieved"
    path = None if already_learned else (retry["path"] if retry else entry.get("goalFile") or _lane_goal_file(name))
    if not (path or already_learned):
        return
    mesh._check_name(name)
    with _goal_lock("queue"):
        cur = _goal_cursor()
        stamps = cur.setdefault("legacy", {})
        stamp = _goal_hash([name, entry.get("laneId"), entry.get("session_id"), entry.get("parkedAt")])
        if stamp in stamps:
            return
        if already_learned:
            # Rebuild replaces cursors.json, so persist its achieved verdict before it disappears.
            stamps[stamp] = True
            _write(_GOAL_CURSOR, json.dumps(cur, sort_keys=True) + "\n")
            return
        try:
            if retry:
                if retry["key"] in cur.get("learned", {}):
                    return
                suffix = ".%s.%s.json" % (name, retry["key"])
                if any(filename.endswith(suffix) for filename in os.listdir(_pending_goals())):
                    return
            g = _read_goal(path)
            if retry and _goal_hash(g) != retry["digest"]:
                raise Refused("completed goal file changed since park; skipped %s" % path)
            created, parked = _parse_ts(g.get("createdAt")), _parse_ts(entry.get("parkedAt"))
            if created and parked and created > parked:
                raise Refused("goal file was created after the lane parked; skipped %s" % path)
            record, key = _snapshot_record(name, entry, path, g)
            if retry and key != retry["key"]:
                raise Refused("completed goal identity changed since park; skipped %s" % path)
            _save_goal(name, record, key, cur)
        except _GOAL_SNAPSHOT_ERRORS:
            if not replacing:
                raise
            # The launch can replace this source, so a later migration must not read its replacement.
            stamps[stamp] = True
            _write(_GOAL_CURSOR, json.dumps(cur, sort_keys=True) + "\n")
            raise
        stamps[stamp] = True
        _write(_GOAL_CURSOR, json.dumps(cur, sort_keys=True) + "\n")


def _capture_goal_cli(name, mode, completed=0):
    try:
        entry = mesh.load_roster().get(name)
        if not isinstance(entry, dict):
            return 1
        if mode == "legacy":
            _capture_legacy_goal(name, entry, replacing=True)
        elif mode == "parked":
            print(json.dumps(_capture_parked_goal(name, entry, completed)))
        else:
            return 1
    except _GOAL_SNAPSHOT_ERRORS as e:
        if isinstance(e, Refused):
            print("WARN %s: %s" % (name, e), file=sys.stderr)
        return 1
    return 0


def _goal_error(res, lane, reason, error=None):
    if isinstance(error, Refused) or (lane == "pending-goals" and isinstance(error, OSError)):
        reason += ": " + str(error)
    res.setdefault("goalErrors", []).append({"lane": lane, "reason": reason})


def _sync_goals(res, now):
    # Snapshot writers use the queue lock, including while their private temp file exists.
    with _goal_lock("import"):
        try:
            with _goal_lock("queue"):
                try:
                    names = os.listdir(_guard(_p("pending-goals")))
                except FileNotFoundError:
                    names = []
                for filename in names:
                    if re.fullmatch(r"(?:\.snapshot-|tmp)[a-z0-9_]{8}", filename):
                        os.unlink(_guard(os.path.join(_p("pending-goals"), filename)))
                _goal_cursor()
        except _GOAL_SNAPSHOT_ERRORS as e:
            _goal_error(res, "pending-goals", "cannot access completed goals", e)
            return
        for name, entry in sorted(mesh.load_roster().items()):
            if isinstance(entry, dict):
                try:
                    _capture_legacy_goal(name, entry)
                except _GOAL_SNAPSHOT_ERRORS as e:
                    _goal_error(res, name, "cannot save completed goal", e)
        kept = add_records()
        try:
            filenames = sorted(os.listdir(_p("pending-goals")))
        except FileNotFoundError:
            return
        except OSError as e:
            _goal_error(res, "pending-goals", "cannot list saved goals", e)
            return
        for filename in filenames:
            parts = filename.partition(".")[2].rsplit(".", 2)
            if len(parts) != 3 or parts[2] != "json":
                continue
            name, key, _ = parts
            try:
                path = _guard(os.path.join(_p("pending-goals"), filename))
                cur = _goal_cursor()
                if key not in cur.get("learned", {}):
                    with open(path) as f:
                        record = json.load(f)
                    if (not isinstance(record, dict) or not isinstance(record.get("goal"), dict)
                            or not isinstance(record.get("path"), str) or not isinstance(record.get("identity"), str)
                            or _goal_hash([record["identity"], record["goal"]]) != key):
                        raise ValueError("invalid saved goal")
                    res["added"] += _import_goal(record, name, now, res, kept)
                    with _goal_lock("queue"):
                        cur = _goal_cursor()
                        cur.setdefault("learned", {})[key] = True
                        _write(_GOAL_CURSOR, json.dumps(cur, sort_keys=True) + "\n")
                os.unlink(path)
            except _GOAL_SNAPSHOT_ERRORS as e:
                _goal_error(res, name, "cannot import saved goal", e)


def sync(now=None, source_events=None):
    """decisions-log.jsonl (desk answers confirmed, decided-on-call heard; latest answer per id supersedes),
    WATCH LEARN-ITEMs from watch/events.jsonl, saved goals of achieved lanes; then the join rule (a heard row
    becomes confirmed when a desk answer quotes it) and make_cards(). Idempotent."""
    now = _now(now)
    res = {"added": [], "superseded": [], "confirmed": [], "cards": []}
    answers = _sync_decisions(res, now)
    _sync_watch(res, now)
    _sync_sources(res, now, source_events)
    _sync_goals(res, now)
    for r in items(status="heard"):
        q = _norm(r.get("quote"))
        for did, n, a in answers:
            if q and q in _norm(a["verbatim"]):
                confirm(r["lid"], {"type": "decisions-log", "ref": did, "line": n}, a["verbatim"], by="sync", now=now)
                res["confirmed"].append(r["lid"])
                break
    res["cards"] = [c["cid"] for c in make_cards(now)]
    return res


# ---------------------------------------------------------------- cards

def _cards():
    return _objects(_p("cards.jsonl"))


def _save_cards(cs):
    """Lines _cards() skips stay in the file, after the cards."""
    others = _split(_p("cards.jsonl"))[1]
    _write("cards.jsonl", "".join(x + "\n" for x in [json.dumps(c, sort_keys=True) for c in cs] + others))


def _label(r):
    return r.get("title") or r.get("what") or "%s %s" % ((r.get("source") or {}).get("type"),
                                                         (r.get("source") or {}).get("ref"))


_ASK = {"decision": "What was decided about %s?", "change": "What changed in %s?", "closed": "Why was %s closed?",
        "doc": "What changed in the %s doc?", "done": "What did we learn from %s?"}
_ASK_PLAIN = {"decision": "What was decided here?", "change": "What changed here?",
              "closed": "Why was this closed?", "doc": "What changed in this doc?",
              "done": "What did we learn here?"}


def card_prompt(r, gen=None):
    """The question a card asks. A row's title is the prompt, verbatim. With no title: the autoPrompt question made
    from the manual stack's examples (gen), else a plain question about the row's work subject (ticket, PR, release).
    Never names the source or the lane; those show after grading."""
    t = (r.get("title") or "").strip()
    if t and (r.get("by") != "sync" or t.endswith("?")):
        return t  # a human's --title, verbatim (an old sync-made title that is not a question is not used)
    if gen:
        return gen
    subj = subjects(r.get("quote") or "") or subjects(r.get("topic") or "")
    kind = r.get("kind") if r.get("kind") in _ASK else "decision"
    return _ASK[kind] % subj[0] if subj else _ASK_PLAIN[kind]


def row_lane(r):
    s = r.get("source") or {}
    if s.get("type") == "route-done":
        return str(s.get("ref") or "")
    if s.get("type") == "goal":
        return s.get("lane") or str(s.get("ref") or "").split(":")[0]
    if s.get("type") == "decisions-log":
        return s.get("asker") or (r.get("topic") if r.get("by") == "sync" and not s.get("kind") else None)
    return None


def _curated(r):
    """A curated card: a question-shaped --title (the human wrote the question to be asked)."""
    return (r.get("title") or "").strip().endswith("?")


def recordable(r):
    """("teach"|"skip", reason): may `fleet learn add` put this row in the ledger without --teach? Fleet plumbing,
    answerless lines and call chatter stay out of it. Whether a ledger row is taught is teachable()."""
    s = r.get("source") or {}
    if stack_of(r) == "manual":
        return "teach", "manual"
    if _curated(r):
        return "teach", "curated"
    if s.get("kind") == "decided-on-call" or s.get("sourceKind") == "whosaid":
        why = fleet_call_lines.verdict(r.get("quote"))
        if why:
            return "skip", "call line: %s" % why
    if s.get("type") not in FILTERED_SOURCES:
        return "teach", "unfiltered source"
    if s.get("kind") == "decided-on-call":
        return ("teach", "heard") if answer_bearing(r.get("quote")) else ("skip", "answerless")
    lane = row_lane(r)
    field = "done" if s.get("type") == "goal" and ":done[" in str(s.get("ref")) else None
    v = relevance(r.get("quote") or "", lane=lane, asker=lane if s.get("type") == "decisions-log" else None,
                  field=field)
    if v[0] == "skip":
        return v
    if not answer_bearing(r.get("quote")) and not _OVERRIDE_RE.search(r.get("quote") or ""):
        return "skip", "answerless"
    return v


def _teach_subjects():
    """learn.json {"teach": {"subjects": [...]}}: this box's own subjects, taught when a title or topic names one."""
    cfg = _read_json("learn.json", {})
    t = cfg.get("teach") if isinstance(cfg, dict) else None
    v = t.get("subjects") if isinstance(t, dict) else None
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


def teachable(r, subjects_=None):
    """("teach"|"skip", reason): is this ledger row taught (issue #396)? The one answer every surface uses: cards,
    outcome cards, lessons, digest and counts. The default is skip: the row stays in the ledger as history. A heard
    row never is; then the human's or LEARN's word wins (manual stack, DECIDE's learn this, curate --teach, learn:
    teach|skip in the line); then fleet plumbing is out; then fleet_learn_taught.verdict(). Derived from the row,
    so a rebuild and a sync agree. subjects_ = _teach_subjects() when the caller asks about many rows."""
    s, quote = r.get("source") or {}, r.get("quote") or ""
    if r.get("status") == "heard":
        return "skip", "heard, not confirmed"
    if stack_of(r) == "manual":
        return "teach", "manual"
    pick = r.get("teach")
    if pick:
        return ("skip", "picked: no") if pick == "no" else ("teach", "picked: %s" % pick)
    if s.get("type") == "decide-learn-this":
        return "teach", "the human asked to learn this"
    m = _OVERRIDE_RE.search(quote)
    if m:
        return m.group(1).lower(), "learn: %s in the line" % m.group(1).lower()
    if s.get("kind") == "decided-on-call" or s.get("sourceKind") == "whosaid":
        why = fleet_call_lines.verdict(quote)
        if why:
            return "skip", "call line: %s" % why
    if not r.get("answer") and s.get("type") in FILTERED_SOURCES:
        lane = row_lane(r)
        if lane not in DESKS and _plumbing_lane(lane):
            return "skip", "plumbing lane"
        if _STRONG_RE.search(_BOILER_RE.sub("", quote, count=1)):
            return "skip", "fleet kit or tooling setup"
        if not answer_bearing(quote):
            return "skip", "answerless"
    return fleet_learn_taught.verdict(r, _teach_subjects() if subjects_ is None else subjects_)


def is_taught(r, subjects_=None):
    """True for a confirmed row that gets lessons and cards. A heard row waits in waiting(); the rest is history."""
    return r.get("status") == "confirmed" and teachable(r, subjects_)[0] == "teach"


def taught_rows(rows=None):
    """The rows LEARN teaches, in ledger order."""
    sub = _teach_subjects()
    return [r for r in (items() if rows is None else rows) if is_taught(r, sub)]


def waiting():
    """Live rows heard on a call and not confirmed yet: their own list, outside lessons, cards and counts."""
    return items(status="heard")


def sort_rows(apply=False, now=None):
    """Sort the existing rows by the rule (issue #396). A dry run unless apply: which rows are taught, which are
    history and why, and which would leave teaching (they hold a live card) or join it (they hold none). apply
    re-makes the cards; a card that leaves is retired with its schedule and reviews and comes back if its row is
    taught again. No row is dropped; manual cards, reviews and seen lessons are not touched."""
    if apply:
        learn_or_human("sort the ledger")
    sub, why = _teach_subjects(), {}
    rows = items()
    live = {c.get("lid") for c in _cards() if not c.get("retired") and c.get("format") != OUTCOME}
    out = {"applied": bool(apply), "taught": 0, "history": 0, "waiting": 0, "reasons": why, "leave": [], "join": []}
    for r in rows:
        if r.get("status") == "heard":
            out["waiting"] += 1
            continue
        v, reason = teachable(r, sub)
        yes = v == "teach"
        out["taught" if yes else "history"] += 1
        d = why.setdefault("taught" if yes else "history", {})
        d[reason] = d.get(reason, 0) + 1
        if yes != (r["lid"] in live):
            out["join" if yes else "leave"].append(r["lid"])
    if apply:
        make_cards(now)
    return out


def topic_of(r):
    return (r.get("topic") or "").strip()


def _row_subjects(r):
    return {x.lower() for x in subjects(" ".join([r.get("title") or "", r.get("quote") or "", topic_of(r)]))}


def same_topic(a, b):
    """Two rows share a topic: the same topic (case-insensitive) or a shared work subject."""
    ta, tb = topic_of(a).lower(), topic_of(b).lower()
    return bool(ta and ta == tb) or bool(_row_subjects(a) & _row_subjects(b))


def on_topic(r, topic):
    """`fleet learn quiz --topic T`: the row's topic is or contains T, or the row names T as a work subject."""
    t = (topic or "").strip().lower()
    if not t:
        return False
    if t in topic_of(r).lower() or t in _row_subjects(r):
        return True
    return t in [a.lower() for a in ancestors(topic_of(r))]


PHASE3_FORMATS = ("recall", "short", "choice")  # issue #275: source (paste the line) is opt-in via cardFormats
ALL_FORMATS = PHASE3_FORMATS + ("source", "explain", "apply")


def _formats(formats):
    if formats is None:
        cfg = _read_json("learn.json", {})
        formats = cfg.get("cardFormats") if isinstance(cfg, dict) else None
    formats = tuple(formats or PHASE3_FORMATS)
    bad = [f for f in formats if f not in ALL_FORMATS]
    if bad:
        raise Refused("unknown card format(s) %s (want %s)" % (",".join(bad), "|".join(ALL_FORMATS)))
    return formats


def _choice_opts(r, pool):
    rnd = random.Random(skey(r))  # keyed on the source, so a rebuild draws the same options
    opts = rnd.sample(pool, 3) + [r["quote"]]
    rnd.shuffle(opts)
    return opts


def short_fact(r):
    """One short fact for a row: its curated answer (curate --answer), else the quote's first clause or sentence,
    cut at a word to SHORT_MAX characters (issue #275). Always a prefix of the quote or words from it."""
    if r.get("answer"):
        return r["answer"]
    q = " ".join((r.get("quote") or "").split())
    m = re.search(r"[;:]\s|[.!?](\s|$)", q)
    head = q[:m.start()] if m and m.start() >= 20 else q
    if len(head) > SHORT_MAX:
        cut = head[:SHORT_MAX].rsplit(" ", 1)[0].rstrip(",;:- ")
        head = cut or head[:SHORT_MAX]
    return head


_STOP = {"a", "an", "the", "and", "or", "of", "on", "in", "to", "for", "is", "are", "was", "were", "be", "it", "its",
         "at", "by", "with", "as", "that", "this", "we", "so", "but", "not", "no"}


def _content_words(text):
    return {w for w in re.findall(r"[a-z0-9#]+", (text or "").lower()) if w not in _STOP and len(w) > 1}


def check_short(answer, expected):
    """A short card passes when the typed answer holds SHORT_MATCH of the expected answer's content words."""
    want = _content_words(expected)
    if not want:
        return _norm(expected) in _norm(answer)
    got = _content_words(answer)
    return len(want & got) >= SHORT_MATCH * len(want)


def recall_answer(r, calls):
    """A recall card's answer: the row's short fact (short_fact, issue #275), plus the option it picked when that is a decisions-log answer that
    names its pick by letter only ("357a but be careful" -> "357a but be careful  [picked a: kill both]"), so the
    answer side says what was decided while the prompt never does (issue #253). The quote, and so the row's key,
    is unchanged."""
    src = r.get("source") or {}
    pick = picked_option(src.get("ref"), r["quote"], calls) if src.get("type") == "decisions-log" else ""
    fact = short_fact(r)
    return "%s  [picked %s]" % (fact, pick) if pick else fact


def make_cards(now=None, formats=None):
    """Cards for confirmed rows that lack them, in `formats` (default learn.json cardFormats, else recall,
    short, choice; issue #275). Live cards in a format no longer configured are retired. short needs the row's
    curated answer (curate --answer). choice needs 3 or more other rows on the same topic; explain needs the row's `what`, apply
    its `why`. Heard rows get no cards: they are never taught as decided. Distractors are other live rows' quotes
    on the same topic. Live cards are refreshed in place (cid and schedule kept): the prompt follows card_prompt(),
    a choice card whose distractors left the topic is redrawn or retired, and a row that is not taught
    (teachable(), issue #396) has its cards retired, and they come back if it is taught again. Then one outcome card per finished work item (issue #303,
    _outcome_cards), made whatever the formats; the row cards stay, served only at cardLevel detail or both."""
    now = _now(now)
    keep = set(_formats(None)) | set(_formats(formats))  # explicit formats add to the configured ones, never retire
    formats = _formats(formats)
    gen = _auto_prompts(items(), {c.get("lid") for c in _cards()})  # a bounded command, so outside the lock
    if _outcome_summary_cfg() and not _OUTCOME_HOLD:  # issue #303: an opt-in bounded command too, so outside the lock
        gone = _zoom_mod().replaced()
        pre = [r for r in taught_rows() if stack_of(r) == "auto" and r["lid"] not in gone]
        _run_outcome_summaries(work_items(pre), now)
    with _Lock():
        cs = _cards()
        rows = items()
        by_lid = {r["lid"]: r for r in rows}
        sub = _teach_subjects()
        teach = {r["lid"]: is_taught(r, sub) for r in rows}
        pools = {}
        for r in rows:
            if r.get("status") != "confirmed":
                continue
            pools[r["lid"]] = sorted({o["quote"] for o in rows if o["lid"] != r["lid"] and o.get("quote")
                                      and _norm(o["quote"]) != _norm(r["quote"]) and same_topic(r, o)})
        changed = _zoom_mod().retire_replaced(cs, teach)  # issue #394
        calls = [None]  # decisions.jsonl rows, read once on the first picked option (#253)
        for c in cs:
            r = by_lid.get(c.get("lid"))
            if c.get("retired") or c.get("format") == OUTCOME or r is None or r.get("status") != "confirmed":
                continue  # outcome cards are refreshed by _outcome_cards below (issue #303)
            if not teach.get(r["lid"]) or c.get("format") not in keep:
                c["retired"] = True
                changed = True
                continue
            if c.get("stack", "auto") != stack_of(r):
                c["stack"] = stack_of(r)
                changed = True
            if c.get("format") in ("recall", "short"):
                ans = recall_answer(r, calls) if c.get("format") == "recall" else r.get("answer")
                if not ans:
                    c["retired"] = True
                    changed = True
                    continue
                if c.get("answer") != ans:
                    c["answer"] = ans
                    changed = True
            want = _card_prompt_for(c.get("format"), r, c.get("genPrompt"))
            if want and c.get("prompt") != want:
                c["prompt"] = want
                changed = True
            if c.get("format") == "choice":
                pool = set(pools.get(r["lid"]) or [])
                ds = [o for o in c.get("options") or [] if o != c.get("answer")]
                if not all(o in pool for o in ds):
                    if len(pool) >= 3:
                        c["options"] = _choice_opts(r, sorted(pool))
                    else:
                        c["retired"] = True
                    changed = True
        have = {(c.get("lid"), c.get("format")) for c in cs}
        alive = {(c.get("lid"), c.get("format")) for c in cs if not c.get("retired")}
        retired = {(c.get("lid"), c.get("format")): c for c in cs if c.get("retired") and c.get("format") != OUTCOME
                   and (c.get("lid"), c.get("format")) not in alive}
        new = []
        for r in rows:
            if r.get("status") != "confirmed" or not teach.get(r["lid"]):
                continue
            src = (r.get("source") or {}).get("ref")
            grounding = {"quote": r["quote"], "source": src}
            sched = {"due": _iso(now), "fixedStep": 0, "reps": 0, "lapses": 0, "lastReview": None}
            others = pools.get(r["lid"]) or []
            specs = [("recall", None, recall_answer(r, calls)), ("source", None, r["quote"])]
            if r.get("answer"):
                specs.append(("short", None, r["answer"]))
            if r.get("what"):
                specs.append(("explain", None, r["what"]))
            if r.get("why"):
                specs.append(("apply", None, r["why"]))
            if len(others) >= 3:
                specs.append(("choice", _choice_opts(r, others), r["quote"]))
            for fmt, opts, answer in specs:
                if fmt in formats and answer and (r["lid"], fmt) in retired:  # taught again (#396): the same card,
                    c = retired[(r["lid"], fmt)]                               # its schedule and reviews intact
                    del c["retired"]
                    c.update(stack=stack_of(r), prompt=_card_prompt_for(fmt, r, c.get("genPrompt")), answer=answer,
                             skey=skey(r), grounding=grounding)
                    if opts:
                        c["options"] = opts
                    changed = True
                    continue
                if fmt not in formats or (r["lid"], fmt) in have:
                    continue
                c = {"cid": _assign_id("cid", "%s/%s" % (skey(r), fmt), {x.get("cid") for x in cs + new},
                                       _max_id("C", cs + new, "cid"), now),
                     "lid": r["lid"], "skey": skey(r), "format": fmt,
                     "origin": r["origin"], "stack": stack_of(r),
                     "prompt": _card_prompt_for(fmt, r, gen.get(r["lid"])), "answer": answer,
                     "grounding": grounding, "sched": dict(sched)}
                if gen.get(r["lid"]):
                    c["genPrompt"] = gen[r["lid"]]
                if opts:
                    c["options"] = opts
                new.append(c)
        if not _OUTCOME_HOLD:
            onew, ochanged = _outcome_cards(cs + new, rows, teach, calls, now)
            new += onew
            changed = changed or ochanged
        if new or changed:
            _save_cards(cs + new)
    refresh_entities()
    return new


def _card_prompt_for(fmt, r, gen=None):
    q = card_prompt(r, gen)
    if fmt == "explain":
        return "In your own words: %s" % q
    if fmt == "short":  # issue #275: graded by content words, so ask for the fact, not the story
        return "In a few words: %s" % q
    if fmt == "apply":
        return "Someone wants to go against this (%s). What do you tell them?" % q.rstrip("?")
    return q


# ---------------------------------------------------------------- outcome cards (issue #303, Q456 b)
# One card per finished work item, above the row cards. Rows join into an item when they share a worker lane
# (route-done, goal, decisions-log asker; desks never form an item), a PR or issue ref, or a release; a row naming a
# full owner/repo#N ref joins that item, a release naming #N joins its repo's #N, and a version that exactly one lane
# names joins that lane. Row (detail) cards are still made and kept with their schedules and reviews, but due()
# serves them only when learn.json cardLevel is "detail" or "both" (default "outcome"); manual-stack cards are
# always served. An outcome card's skey is "outcome:<item key>"; `keys` lists every key its item holds, so a review
# stays attached when items merge, and its cid is kept through rebuilds by the id registry.

OUTCOME = "outcome"
SELF_RATED = ("recall", OUTCOME)  # answered from memory, then self-rated (or graded by LEARN)
CARD_LEVELS = ("outcome", "detail", "both")
FINISHING_KINDS = ("done", "closed", "change", "doc")  # an item holding only decisions is not finished yet
OUTCOME_PROMPT_MAX = 120
OUTCOME_SUMMARY_TIMEOUT = 20
OUTCOME_SUMMARY_MAX = 10
OUTCOME_SUMMARY_LINES = 2
_ITEM_LANE_TYPES = ("route-done", "goal", "decisions-log")
_NOT_LANES = {"questions-desk", "human", "plain-shell", "unnamed", "manual"}


def _human_names():
    """The configured human's name (FLEET_HUMAN from the environment or the fleet's rules.env), whole and its first
    word, lowercased: a sender by that name is the human, never a work lane (issue #770). Empty when none is set."""
    name = os.environ.get("FLEET_HUMAN") or ""
    if not name:
        cfg = os.environ.get("FLEET_CONFIG_DIR") or os.path.join(
            os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "fleet")
        try:
            import fleet_rules_env
            name = fleet_rules_env.read(os.path.join(cfg, "rules.env")).get("FLEET_HUMAN") or ""
            if name == fleet_rules_env.DEFAULTS["FLEET_HUMAN"]:
                name = ""  # the placeholder "the human", not a name
        except Exception:
            name = ""
    name = name.strip().lower()
    return {name, name.split()[0]} if name else set()


_FULL_REF_RE = re.compile(r"\b([\w.-]+/[\w.-]+)#(\d+)\b")
_BARE_NUM_RE = re.compile(r"(?<![\w&#/])#(\d{1,6})\b")
_VER_RE = re.compile(r"(?<![\w.])v?(\d+\.\d+\.\d+)(?![.\d])")
_ITEM_REF_RE = re.compile(r"^[\w.-]+/[\w.-]+(?:#\d+|@v?\d+\.\d+\.\d+\S*)$")
_REPO_OF_ITEM_RE = re.compile(r"^item:([\w.-]+/[\w.-]+)[@#]")
_RELEASE_ITEM_RE = re.compile(r"^item:[\w.-]+/[\w.-]+@v?(\d+\.\d+\.\d+)$")
_CONVENTIONAL_RE = re.compile(r"^[a-z]+(?:\([^)]*\))?!?:\s+", re.I)


def taught_by(c):
    """The rows a card's lesson must have shown before it is due: its own row, or an outcome card's cited rows (the
    ones its answer is made of), never a member row the answer does not use."""
    if c.get("format") == OUTCOME:
        return [g["lid"] for g in (c.get("grounding") or {}).get("rows") or []] or [c.get("lid")]
    return [c.get("lid")]


def card_level():
    """learn.json cardLevel: "outcome" (default) serves outcome cards and the manual stack, "detail" the row cards
    (the pre-#303 deck), "both" everything."""
    cfg = _read_json("learn.json", {})
    v = cfg.get("cardLevel") if isinstance(cfg, dict) else None
    if v is None:
        return "outcome"
    if v not in CARD_LEVELS:
        raise Refused("learn.json cardLevel %r (want %s)" % (v, "|".join(CARD_LEVELS)))
    return v


def served(c, level=None):
    """A live card is served at this card level: manual-stack cards always; outcome cards unless "detail"; row
    cards unless "outcome"."""
    level = level or card_level()
    if c.get("stack", "auto") == "manual":
        return True
    if c.get("format") == OUTCOME:
        return level != "detail"
    return level != "outcome"


def item_lane(r):
    """The worker lane (or ROUTE note slug) a row belongs to, or None. A desk or the human is never a work item."""
    s = r.get("source") or {}
    t, ref = str(s.get("type") or ""), str(s.get("ref") or "")
    if t.startswith("route-"):
        lane = ref.split("@")[0]
    elif t == "goal":
        lane = s.get("lane") or ref.split(":")[0]
        if lane.endswith(".goal.json"):
            lane = lane[:-len(".goal.json")]
    elif t == "decisions-log":
        lane = s.get("asker") or ""
    else:
        return None
    lane = str(lane or "").strip()
    if not lane or lane.upper() in DESKS or lane.lower() in _NOT_LANES or lane.lower() in _human_names():
        return None
    return lane


def item_key(r):
    """A row's own work-item key, before joins: lane:<lane>, note:<slug> (other ROUTE notes), item:<owner/repo#N or
    owner/repo@vX.Y.Z>, doc:<path>, else row:<skey> (an item of its own)."""
    s = r.get("source") or {}
    t = s.get("type")
    lane = item_lane(r)
    if lane:
        return ("lane:" if t in _ITEM_LANE_TYPES else "note:") + lane
    ref = str(s.get("itemRef") or "") if t == "watch" else str(s.get("ref") or "") if t == "release" else ""
    if ref and _ITEM_REF_RE.match(ref):
        return "item:" + ref
    if t == "doc" and s.get("ref"):
        return "doc:" + str(s["ref"]).split("@")[0]
    return "row:" + skey(r)


def _canon(keys):
    return min(keys, key=lambda k: (0 if k.startswith("lane:") else 1, k))


def work_items(rows, *, possible_membership=False):
    """[{key, keys, rows}] for these rows (callers pass the confirmed, teachable auto rows), joined as described
    above. key is the canonical key (a lane first, then the smallest), so it is the same on every rebuild.
    Old miss evidence uses possible_membership so adding rows can only extend the groups."""
    keys = {r["lid"]: item_key(r) for r in rows}
    allk = set(keys.values())
    par = {k: k for k in allk}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    def union(a, b):
        a, b = find(a), find(b)
        if a != b:
            par[max(a, b)] = min(a, b)

    for r in rows:  # a row naming a full owner/repo#N ref joins that item
        for repo, n in _FULL_REF_RE.findall(r.get("quote") or ""):
            k = "item:%s#%s" % (repo, n)
            if k in allk:
                union(keys[r["lid"]], k)
    for r in rows:  # a repo item (a release) naming #N joins the same repo's #N
        m = _REPO_OF_ITEM_RE.match(keys[r["lid"]])
        if m:
            for n in _BARE_NUM_RE.findall(r.get("quote") or ""):
                k = "item:%s#%s" % (m.group(1), n)
                if k in allk:
                    union(keys[r["lid"]], k)
    by_ver = {}
    for r in rows:
        if keys[r["lid"]].startswith("lane:"):
            for v in _VER_RE.findall(r.get("quote") or ""):
                by_ver.setdefault(v, set()).add(keys[r["lid"]])
    for k in sorted(allk):
        m = _RELEASE_ITEM_RE.match(k)
        lanes = by_ver.get(m.group(1), ()) if m else ()
        if possible_membership or len(lanes) == 1:
            for lane in lanes:
                union(lane, k)
    groups = {}
    for r in rows:
        groups.setdefault(find(keys[r["lid"]]), []).append(r)
    out = []
    for members in groups.values():
        ks = sorted({keys[r["lid"]] for r in members})
        out.append({"key": _canon(ks), "keys": ks, "rows": sorted(members, key=lambda r: _idnum(r["lid"]))})
    return sorted(out, key=lambda g: g["key"])


def _newest_first(rows):
    return sorted(rows, key=lambda r: (r.get("at") or "", _idnum(r["lid"])), reverse=True)


def item_finished(g):
    return any(r.get("kind") in FINISHING_KINDS for r in g["rows"])


def _item_title(g, anchor):
    """The item's name for its prompt: the newest finishing row's title, else any row's; not a question title
    (that is a detail card's prompt), conventional-commit prefix cut. None when no row has one."""
    fin = [r for r in _newest_first(g["rows"]) if r.get("kind") in FINISHING_KINDS]
    for r in fin + [x for x in _newest_first(g["rows"]) if x not in fin]:
        t = " ".join((r.get("title") or "").split())
        if t and not t.endswith("?"):
            return _CONVENTIONAL_RE.sub("", t).rstrip(" .:;,") or None
    return None


def _item_subject(g):
    """A name for an item with no usable title: its PR, issue or release ref, its doc path, else a work subject
    its rows name (a ticket, PR or release). Never the lane or a ROUTE note slug: a prompt names the work, not the
    plumbing (#23)."""
    for pre in ("item:", "doc:"):
        for k in g["keys"]:
            if k.startswith(pre):
                return k[len(pre):]
    for f in ("quote", "topic"):
        for r in _newest_first(g["rows"]):
            s = subjects(r.get(f) or "")
            if s:
                return s[0]
    return None


def outcome_prompt(g, anchor, answer):
    t = _item_title(g, anchor)
    if t and len(t) > OUTCOME_PROMPT_MAX:
        t = t[:OUTCOME_PROMPT_MAX].rsplit(" ", 1)[0].rstrip(",;:- ")
    if t and _norm(t) != _norm(answer):  # a title that is the whole answer would give it away
        return 'What did "%s" deliver?' % t
    subj = _item_subject(g)
    return "What did %s deliver?" % subj if subj else "What did this piece of work deliver?"


_LEAD_SOURCES = ("goal", "release", "doc", "route-done", "watch")  # whose words say best what an item delivered


def _lead_rank(r):
    t = (r.get("source") or {}).get("type")
    return _LEAD_SOURCES.index(t) if t in _LEAD_SOURCES else len(_LEAD_SOURCES)


def outcome_answer(g, calls):
    """The default grounded summary: the short fact of the finishing row whose words say most about the outcome (a
    lane's own done line first, then a release, a doc, ROUTE's done note, a PR or issue event; newest first within
    each), plus the newest decision's (with the option it picked, #253) when the item has one. Each part is words
    from a member row's quote. -> (answer, [cited rows])."""
    fin = sorted([r for r in _newest_first(g["rows"]) if r.get("kind") in FINISHING_KINDS], key=_lead_rank)
    title = _item_title(g, None) or ""
    lead = next((r for r in fin if _norm(short_fact(r)) != _norm(title)), fin[0] if fin else g["rows"][-1])
    parts, cited = [short_fact(lead)], [lead]
    dec = [r for r in _newest_first(g["rows"]) if r.get("kind") == "decision"]
    if dec:
        d = recall_answer(dec[0], calls)
        if d == short_fact(dec[0]) and not dec[0].get("answer"):  # no pick from the log: keep what was decided
            q = " ".join((dec[0].get("quote") or "").split())
            d = q if len(q) <= 2 * SHORT_MAX else q[:2 * SHORT_MAX].rsplit(" ", 1)[0].rstrip(",;:- ")
        parts.append("Decided: %s" % d)
        cited.append(dec[0])
    return " ".join(p if p.rstrip().endswith((".", "!", "?", "]")) else p.rstrip() + "." for p in parts), cited


def members_hash(g):
    return hashlib.sha1("\n".join(sorted(skey(r) for r in g["rows"])).encode("utf-8")).hexdigest()[:12]


def _outcome_summary_cfg():
    cfg = _read_json("learn.json", {})
    a = cfg.get("outcomeSummary") if isinstance(cfg, dict) else None
    return a if isinstance(a, dict) and str(a.get("run") or "").strip() else None


def outcome_summaries():
    """outcomes.jsonl (kept): the newest summary per (item key, members hash)."""
    out = {}
    for rec in _objects(_p("outcomes.jsonl")):
        if rec.get("key") and rec.get("members"):
            out[(rec["key"], rec["members"])] = rec
    return out


def ground_summary(lines, g, allow_rewording=False):
    """Keep the summary lines a member row backs: each line is "R<n>: text" (R1 = the first row sent), and text
    must pass ground() against that row's quote. -> (kept [(text, row)], dropped count)."""
    kept, dropped = [], 0
    rows = g["rows"]
    for ln in lines:
        ln = " ".join(str(ln).split())
        if not ln:
            continue
        m = re.match(r"^R(\d+)\s*:\s*(.+)$", ln)
        r = rows[int(m.group(1)) - 1] if m and 0 < int(m.group(1)) <= len(rows) else None
        got = ground(m.group(2), r.get("quote") or "", allow_rewording) if r is not None else None
        if not got or len(kept) >= OUTCOME_SUMMARY_LINES:
            dropped += 1 if not got else 0
            continue
        kept.append((got[0], r))
    return kept, dropped


def _run_outcome_summaries(groups, now):
    """Run learn.json outcomeSummary {"run": CMD, "timeoutSec": 20, "max": 10, "maxTokens": 200,
    "allowRewording": false} for finished items with no kept summary for their current members. CMD reads
    {"item", "rows": [{"id": "R1", "kind", "quote"}], "maxTokens"} JSON on stdin and prints up to 2 lines
    "R<n>: sentence" (with allowRewording, "R<n>: sentence | quote: words from R<n>"). Lines a member row does not
    back are dropped and counted; the result goes to outcomes.jsonl (kept by rebuild). Runs outside the lock. Off
    when unset. -> records written."""
    cfg = _outcome_summary_cfg()
    if not cfg:
        return []
    import fleet_learn_explain as fx
    have = outcome_summaries()
    timeout = float(cfg.get("timeoutSec") or OUTCOME_SUMMARY_TIMEOUT)
    todo = [g for g in groups if item_finished(g) and (g["key"], members_hash(g)) not in have]
    out = []
    for g in todo[:int(cfg.get("max") or OUTCOME_SUMMARY_MAX)]:
        payload = {"item": _item_title(g, None) or _item_subject(g) or "",
                   "rows": [{"id": "R%d" % (i + 1), "kind": r.get("kind"), "quote": r.get("quote")}
                            for i, r in enumerate(g["rows"])],
                   "maxTokens": int(cfg.get("maxTokens") or 200)}
        ok, lines, _err, _ms = fx.run_bounded(cfg["run"], payload, timeout)
        if not ok:
            continue
        kept, dropped = ground_summary(lines, g, bool(cfg.get("allowRewording")))
        parts = {}
        for text, row in kept:
            parts.setdefault(skey(row), []).append(text)
        rec = {"key": g["key"], "members": members_hash(g), "at": _iso(now), "dropped": dropped,
               "parts": {key: " ".join(texts) for key, texts in parts.items()},
               "answer": " ".join(t for t, _r in kept), "cited": [skey(r) for _t, r in kept]}
        out.append(rec)
    if out:
        with _Lock():
            for rec in out:
                _append("outcomes.jsonl", rec)
    return out


_OUTCOME_HOLD = False  # rebuild holds outcome cards until every row is back (sync, adds, manual, drops, edits)


def _outcome_cards(cs, rows, teach, calls, now):
    """Refresh and add outcome cards in cs (caller holds the lock). A finished item keeps the live outcome card
    that holds any of its keys (the canonical one first), with its anchor, members, prompt and answer refreshed; an
    item that lost every member or is not finished keeps no live card. -> (new cards, changed)."""
    pool = [r for r in rows if r.get("status") == "confirmed" and teach.get(r["lid"]) and stack_of(r) == "auto"]
    groups = [g for g in work_items(pool) if item_finished(g)]
    kept = outcome_summaries()
    live = [c for c in cs if c.get("format") == OUTCOME and not c.get("retired")]
    by_key = {}  # a live card first, else a retired one (its item lost a row, or came back): same cid and schedule
    for c in sorted([c for c in cs if c.get("format") == OUTCOME], key=lambda c: (bool(c.get("retired")),
                                                                             _idnum(c["cid"]))):
        for k in c.get("keys") or [str(c.get("skey") or "")[len("outcome:"):]]:
            by_key.setdefault(k, c)
    used_cards, new, changed = set(), [], False
    for g in groups:
        fin = [r for r in _newest_first(g["rows"]) if r.get("kind") in FINISHING_KINDS]
        summ = kept.get((g["key"], members_hash(g)))
        if summ and summ.get("answer"):
            by_skey = {skey(r): r for r in g["rows"]}
            answer, cited = summ["answer"], [by_skey[k] for k in summ.get("cited") or [] if k in by_skey]
            how = "command"
        else:
            answer, cited = outcome_answer(g, calls)
            how = "rows"
        anchor = cited[0] if cited else fin[0]  # the row whose words lead the answer: shown after a reveal
        grounding = [{"lid": r["lid"], "quote": r["quote"]} for r in cited]
        if how == "command":
            for entry, row in zip(grounding, cited):
                part = (summ.get("parts") or {}).get(skey(row))
                if part:
                    entry["study"] = part
        want = {"lid": anchor["lid"], "lids": [r["lid"] for r in g["rows"]], "keys": g["keys"],
                "origin": anchor.get("origin"), "stack": "auto", "prompt": outcome_prompt(g, anchor, answer),
                "answer": answer, "summary": how,
                "grounding": {"quote": anchor["quote"], "source": (anchor.get("source") or {}).get("ref"),
                              "rows": grounding}}
        if summ and summ.get("dropped"):
            want["dropped"] = summ["dropped"]
        c = next((by_key[k] for k in [g["key"]] + g["keys"] if k in by_key and by_key[k]["cid"] not in used_cards),
                 None)
        if c is not None:
            used_cards.add(c["cid"])
            if c.get("retired"):
                del c["retired"]
                changed = True
            for f, v in want.items():
                if c.get(f) != v:
                    c[f] = v
                    changed = True
            if "dropped" in c and "dropped" not in want:
                del c["dropped"]
                changed = True
            continue
        reg = _ids_state()["cid"][0]
        sk = next(("outcome:%s" % k for k in [g["key"]] + g["keys"] if reg.get("outcome:%s/%s" % (k, OUTCOME))),
                  "outcome:%s" % g["key"])
        c = dict(want, cid=_assign_id("cid", "%s/%s" % (sk, OUTCOME), {x.get("cid") for x in cs + new},
                                      _max_id("C", cs + new, "cid"), now),
                 skey=sk, format=OUTCOME,
                 sched={"due": _iso(now), "fixedStep": 0, "reps": 0, "lapses": 0, "lastReview": None})
        used_cards.add(c["cid"])
        new.append(c)
    for c in live:
        if c["cid"] not in used_cards:
            c["retired"] = True
            changed = True
    return new, changed


def outcome_items(now=None):
    """Read-only: every work item of the confirmed, teachable auto rows with its finished state and outcome card."""
    rows = items()
    gone = _zoom_mod().replaced()
    pool = [r for r in taught_rows(rows) if stack_of(r) == "auto" and r["lid"] not in gone]
    by_key = {}
    for c in _cards():
        if c.get("format") == OUTCOME and not c.get("retired"):
            for k in c.get("keys") or []:
                by_key[k] = c
    out = []
    for g in work_items(pool):
        c = by_key.get(g["key"])
        out.append({"key": g["key"], "keys": g["keys"], "lids": [r["lid"] for r in g["rows"]],
                    "finished": item_finished(g), "cid": c and c["cid"], "prompt": c and c["prompt"],
                    "answer": c and c["answer"]})
    return out


def card(cid):
    if not CID_RE.match(cid or ""):
        raise Refused("bad card id %r (want C<n>)" % cid)
    for c in _cards():
        if c.get("cid") == cid:
            return c
    raise Refused("no card %s" % cid)


def _idnum(i):
    """C10 sorts after C2: the numeric part of an L<n>/C<n> id."""
    return int(i[1:]) if isinstance(i, str) and i[1:].isdigit() else -1


def _focus_sets(tags=None, lids=None, cids=None):
    """Normalize the repeatable focus filters: tags (case-insensitive), lids (L<n> or ranges), cids (C<n>)."""
    tg = {str(t).strip().lower() for t in (tags or []) if str(t).strip()}
    ls = set(parse_lids(lids)) if lids else set()
    cs = set()
    for a in cids or []:
        for part in str(a).split(","):
            part = part.strip()
            if not CID_RE.match(part):
                raise Refused("bad card id %r (want C<n>)" % part)
            cs.add(part)
    return tg, ls, cs


def focus(r, topic=None, tags=None, lids=None):
    """A row passes the focus filters: AND across kinds (topic, tags, lids), OR within a kind. tags and lids are
    sets from _focus_sets(); an empty filter passes everything."""
    if topic is not None and not on_topic(r, topic):
        return False
    if tags and not tags & {str(t).strip().lower() for t in (r.get("tags") or [])}:
        return False
    if lids and r["lid"] not in lids:
        return False
    return True


def due(now=None, topic=None, tags=None, lids=None, cids=None, include_not_due=False):
    """Cards due now: the manual stack first (newest request first, then row order), then auto cards near a manual
    topic, then the rest, each by priority then oldest due first; topic narrows to rows on_topic() (a ticket, PR,
    release or topic name, or an entity whose subtree holds the row). tags, lids and cids (lists) focus further:
    AND across kinds, OR within one. include_not_due also serves the focused cards that are not due yet (a review
    still schedules them honestly). Teach-first: a card is served only after its row's lesson was seen. Issue
    #303: learn.json cardLevel picks which cards serve (served()); an outcome card passes the focus and the
    teach-first gate through any of its member rows."""
    now = _now(now)
    tg, ls, cs = _focus_sets(tags, lids, cids)
    seen_l = seen_lids()
    rows = items()
    level = card_level()
    live = {r["lid"]: r for r in rows if r.get("status") == "confirmed"}
    passing = {l for l, r in live.items() if focus(r, topic, tg, ls)}

    def ok(c):  # issue #303: an outcome card is in focus when any member row is, taught when every cited row is
        ms = [l for l in (c.get("lids") or [c.get("lid")]) if l in live]
        return c.get("lid") in live and any(l in passing for l in ms) and all(l in seen_l for l in taught_by(c))

    first, gap = _first_seen(), _spacing()
    out = [c for c in _cards() if not c.get("retired") and served(c, level) and ok(c)
           and (not cs or c.get("cid") in cs)
           and (include_not_due or card_due(c, first, gap) <= now)]
    sk = serve_order(rows, now)
    out.sort(key=lambda c: sk(live[c["lid"]]) + ((c.get("sched") or {}).get("due") or "", _idnum(c["cid"])))
    return out


SPACING = datetime.timedelta(hours=24)  # issue #275: a card's first due is never sooner than this after its lesson


def _spacing():
    """learn.json firstDueHours (default 24): how long after its lesson a card first comes due."""
    cfg = _read_json("learn.json", {})
    h = cfg.get("firstDueHours") if isinstance(cfg, dict) else None
    if isinstance(h, (int, float)) and not isinstance(h, bool) and h >= 0:
        return datetime.timedelta(hours=h)
    return SPACING


def _first_seen():
    out = {}
    for r in seen_rows():
        ts = _parse_ts(r.get("at"))
        if ts and (r["lid"] not in out or ts < out[r["lid"]]):
            out[r["lid"]] = ts
    return out


def card_due(c, first=None, gap=None):
    """When a card is due: its schedule, but a never-reviewed card waits SPACING after its row was first seen, so
    the first quiz never lands right after the lesson (issue #275)."""
    s = c.get("sched") or {}
    d = _parse_ts(s.get("due")) or _now()
    if not int(s.get("reps") or 0):
        fs = first if first is not None else _first_seen()
        ts = [fs.get(l) for l in taught_by(c)]  # an outcome card: once the last row its answer cites was seen
        seen = None if None in ts else max(ts)
        gap = _spacing() if gap is None else gap
        if seen and seen + gap > d:
            d = seen + gap
    return d


# ---------------------------------------------------------------- review and proof

def check_source(answer, quote):
    """Source check: the pasted line must be a verbatim substring of the quote (same test as Listener._ground),
    and long enough to prove something."""
    a = (answer or "").strip()
    if not a or a not in (quote or ""):
        return False
    return len(a) >= min(SOURCE_MIN, len((quote or "").strip()))


def _choice_pick(c, answer):
    a = (answer or "").strip()
    opts = c.get("options") or []
    if len(a) == 1 and a.lower() in "abcd"[:len(opts)]:
        return opts["abcd".index(a.lower())]
    if a.isdigit() and 1 <= int(a) <= len(opts):
        return opts[int(a) - 1]
    return a


def _grade_review(c, r, answer, rating, now, grade=None, gradedBy=None, latencyMs=None, learn=False):
    """Build the shared review record without scheduling or writing it."""
    cid = c["cid"]
    fmt, quote = c.get("format"), (c.get("grounding") or {}).get("quote")
    checked = False
    if fmt in SELF_RATED:
        if rating is None and grade in ("pass", "fail"):
            g, by = grade, gradedBy or ("learn" if learn else "self")
        elif rating not in RATINGS:
            raise Refused("%s needs --rating again|hard|good|easy (or --grade pass|fail)" % fmt)
        else:
            g, by = ("pass" if rating in ("good", "easy") else "fail"), ("learn" if learn else "self")
    elif fmt == "choice":
        g, by = ("pass" if _choice_pick(c, answer) == c["answer"] else "fail"), "exact"
    elif fmt == "source":
        checked = True
        g, by = ("pass" if check_source(answer, quote) else "fail"), "verbatim"
    elif fmt == "short":
        g, by = ("pass" if check_short(answer, c.get("answer")) else "fail"), "keywords"
    else:
        if grade not in ("pass", "fail"):
            raise Refused("format %s needs an external grade pass|fail" % fmt)
        g, by = grade, gradedBy or ("learn" if learn else "command")
    if rating is None:
        rating = "good" if g == "pass" else "again"
    elif rating not in RATINGS:
        raise Refused("rating must be again|hard|good|easy")
    row = {"cid": cid, "lid": c["lid"], "at": _iso(now), "format": fmt, "answer": answer or "", "grade": g,
           "rating": rating, "gradedBy": by, "latencyMs": latencyMs, "quoteChecked": checked, "origin": c.get("origin"),
           "skey": c.get("skey") or skey(r), "ckey": ckey(c, r)}
    return row


def review(cid, answer, rating=None, now=None, grade=None, gradedBy=None, detail=None, latencyMs=None,
           human_words=None):
    """Grade one answer, append reviews.jsonl, reschedule the card, refresh proof.json. Returns the review row.
    The human's shell, or LEARN with the human's typed words (human_words, attested against LEARN's turn log; one
    turn backs one review of a card; the answer defaults to those words), issue #275."""
    now = _now(now)
    c = card(cid)
    used = {rv.get("turnAt") for rv in _objects(_p("reviews.jsonl"))
            if rv.get("cid") == cid and rv.get("turnAt")}
    turn = attest("review a card", human_words, now, skip=lambda t: t["at"] in used)
    learn = turn is not None
    if learn and not (answer or "").strip():
        answer = " ".join(human_words.split())
    if c.get("retired"):
        raise Refused("%s is retired" % cid)
    r = item(c["lid"])
    if r.get("status") != "confirmed":
        raise Refused("%s belongs to %s, which is %s" % (cid, r["lid"], r.get("status")))
    row = _grade_review(c, r, answer, rating, now, grade, gradedBy, latencyMs, learn)
    if detail is not None:
        row["detail"] = detail
    if learn:
        row.update(humanWords=" ".join(human_words.split()), turnAt=turn["at"])
    sched_fn = scheduler()  # resolved before the append: a scheduler error writes nothing
    with _Lock():
        persisted = row
        if c.get("format") == OUTCOME:
            members = {r["lid"]: r for r in items(include_retired=True)}
            source_keys = list(dict.fromkeys(skey(members[lid]) for lid in taught_by(c) if lid in members))
            if source_keys:
                persisted = dict(row, sourceKeys=source_keys)
        _append("reviews.jsonl", persisted)
        cs = _cards()
        for x in cs:
            if x.get("cid") == cid:
                x["sched"] = sched_fn(x.get("sched") or {}, row["rating"], now)
        _save_cards(cs)
    write_proof()
    return row


def _resolve(rows, keyfield="skey", cards=None):
    """The record keeps the lid and cid it was written with; after a rebuild those ids may name other rows. A row
    that carries a key resolves through it to the current lid (and cid by ckey); one whose key is gone is an
    orphan (lid None). Rows with no key (written before keys) keep their ids, unless `fleet learn reattach-review`
    gave them a key or marked them unrecoverable (lid None), issue #252."""
    km = _key_map()
    cm = {}
    cards = _cards() if cards is None else cards
    for c in cards:
        if c.get("skey"):
            cm.setdefault("%s/%s" % (c["skey"], c.get("format")), c["cid"])
    for c in sorted(cards, key=lambda c: (bool(c.get("retired")), _idnum(c.get("cid")))):
        if c.get("format") == OUTCOME:  # issue #303: outcome keys resolve through every key the item holds
            for k in c.get("keys") or []:
                km.setdefault("outcome:%s" % k, c.get("lid"))
                cm.setdefault("outcome:%s/%s" % (k, OUTCOME), c["cid"])
    out = []
    for rv in rows:
        k = rv.get(keyfield)
        if rv.get("unrecoverable"):  # issue #252: a keyless row whose row could not be found names no row
            rv = dict(rv, lid=None)
            if "cid" in rv:
                rv["cid"] = None
        elif k:
            rv = dict(rv, lid=km.get(k))
            if "cid" in rv:
                rv["cid"] = cm.get(rv.get("ckey") or "") if rv["lid"] else None
        out.append(rv)
    return out


def reviews(lid=None, include_orphans=False):
    """reviews.jsonl rows (the record), oldest first, with lid/cid resolved by source key (see _resolve)."""
    out = _resolve(_objects(_p("reviews.jsonl")))
    return [r for r in out if (include_orphans or r.get("lid")) and (lid is None or r.get("lid") == lid)]


SKEY_RE = re.compile(r"^[^:\s]+:.+#[0-9a-f]{8}$")


def reattach_review(cid, at, key=None, unrecoverable=False, reason="", now=None):
    """Give keyless reviews.jsonl rows (written before source keys) the source key of the row they were about, so
    they re-attach by key like every newer review, or mark them unrecoverable so they stop naming whatever row now
    holds their old lid (issue #252). Matches rows with no skey whose stored cid and `at` equal cid and at. The old
    ids stay on the row as lidWas/cidWas; the previous file is copied to reviews.jsonl.pre-reattach-<stamp>.
    LEARN or the human only. -> the rewritten rows."""
    learn_or_human("re-attach a review")
    if bool(key) == bool(unrecoverable):
        raise Refused("give --skey KEY or --unrecoverable (one of them)")
    if key and not SKEY_RE.match(key):
        raise Refused("bad source key %r (want TYPE:REF#<8 hex>, as `fleet learn show --json` prints)" % key)
    if unrecoverable and not str(reason or "").strip():
        raise Refused("--unrecoverable needs --reason (why the row cannot be found)")
    stamp = _iso(_now(now))
    with _Lock():
        p = _p("reviews.jsonl")
        if not os.path.exists(p):
            raise Refused("no reviews.jsonl")
        with open(p, encoding="utf-8", errors="surrogateescape", newline="\n") as f:
            text = f.read()
        lines, hit = text.split("\n"), []
        if not lines[-1]:
            lines.pop()
        for n, ln in enumerate(lines):
            rv = _object(ln)
            if rv is None or rv.get("skey") or rv.get("unrecoverable") or rv.get("cid") != cid or rv.get("at") != at:
                continue
            rv = dict(rv, lidWas=rv.get("lid"), cidWas=rv.get("cid"), reattachedAt=stamp)
            if key:
                rv.update(skey=key, ckey="%s/%s" % (key, rv.get("format")))
            else:
                rv.update(unrecoverable=True, unrecoverableReason=reason, lid=None, cid=None)
            lines[n] = json.dumps(rv, sort_keys=True)
            hit.append(rv)
        if not hit:
            raise Refused("no keyless review with cid %s at %s" % (cid, at))
        bak = _guard(_p("reviews.jsonl.pre-reattach-%s" % stamp.replace(":", "")))
        if not os.path.exists(bak):
            with open(bak, "w", encoding="utf-8", errors="surrogateescape") as f:
                f.write(text)
        _write("reviews.jsonl", "".join(x + "\n" for x in lines))
    write_proof()
    return hit


# ---------------------------------------------------------------- seen (the lesson half of the tuple, Q695)

def seen_rows(include_orphans=False):
    out = _resolve([r for r in _objects(_p("seen.jsonl")) if r.get("skey")])
    return [r for r in out if include_orphans or r.get("lid")]


def seen_lids():
    return {r["lid"] for r in seen_rows()}


def mark_seen(lids, via="lesson", now=None, human_words=None, cursor=None):
    """Record the human saw these rows' lessons: the first exposure, so the 24 h proof clock starts here (Q695).
    The human's shell, or LEARN with the human's typed words (attested, issue #275). A digest also writes one
    marker row (lid null) that is its cursor: now, or `cursor` when the daily cap held newer rows back (#394)."""
    now = _now(now)
    turn = attest("mark lessons seen", human_words, now)
    extra = {"humanWords": " ".join(human_words.split()), "turnAt": turn["at"]} if turn else {}
    have = seen_lids()
    out = []
    with _Lock():
        for lid in lids:
            r = item(lid)
            if lid in have:
                continue
            out.append(_append("seen.jsonl", dict({"lid": lid, "skey": skey(r), "at": _iso(now), "via": via},
                                                  **extra)))
            have.add(lid)
        if via == "digest":
            _append("seen.jsonl", {"lid": None, "skey": None, "at": _iso(cursor or now), "via": "digest-cursor"})
    write_proof()
    return out


def digest_cursor():
    ts = [r.get("at") for r in _objects(_p("seen.jsonl")) if r.get("via") == "digest-cursor"]
    return max(ts) if ts else None


def rebuild_proof():
    """Per lid from reviews.jsonl and seen.jsonl (due comes from cards.jsonl): learned = a generative pass and a
    checkable pass, or a pass of an outcome card the row is a member of (issue #303; that review counts for every
    member row), the latest pass at least 24 h after first exposure (the earlier of the first seen and the first
    review, Q695), and no failed review since the last pass."""
    by, first_seen = {}, {}
    members = {c["cid"]: c.get("lids") or [] for c in _cards() if c.get("format") == OUTCOME}
    for rv in reviews():
        lid, at = rv.get("lid"), _parse_ts(rv.get("at"))
        if not lid or not at:
            continue
        for m in sorted(set([lid] + (members.get(rv.get("cid")) or [])), key=_idnum):  # issue #303: every member
            by.setdefault(m, []).append((at, rv))
    for sr in seen_rows():
        at = _parse_ts(sr.get("at"))
        if at and (sr["lid"] not in first_seen or at < first_seen[sr["lid"]]):
            first_seen[sr["lid"]] = at
        by.setdefault(sr["lid"], [])
    dues, level = {}, card_level()
    for c in _cards():
        if c.get("retired") or not served(c, level):  # issue #303: only a card the quiz serves sets a row's due
            continue
        d = (c.get("sched") or {}).get("due")
        for lid in (c.get("lids") or [c["lid"]]) if c.get("format") == OUTCOME else [c["lid"]]:
            if d and (lid not in dues or d < dues[lid]):
                dues[lid] = d
    out = {}
    for lid in sorted(by, key=lambda k: int(k[1:]) if k[1:].isdigit() else 0):
        revs = sorted(by[lid], key=lambda t: t[0])
        first = min([t for t in (revs[0][0] if revs else None, first_seen.get(lid)) if t])
        passes = [{"at": _iso(at), "format": rv.get("format"),
                   "kind": OUTCOME if rv.get("format") == OUTCOME else
                   "generative" if rv.get("format") in GENERATIVE else "checkable"}
                  for at, rv in revs if rv.get("grade") == "pass"]
        fails = [at for at, rv in revs if rv.get("grade") != "pass"]
        last_pass = _parse_ts(passes[-1]["at"]) if passes else None
        lapsed = [f for f in fails if last_pass is None or f > last_pass]
        learned = bool(passes) and (any(p["kind"] == OUTCOME for p in passes)
                                    or (any(p["kind"] == "generative" for p in passes)
                                        and any(p["kind"] == "checkable" for p in passes))) \
            and last_pass - first >= SPACING and not lapsed
        out[lid] = {"learned": learned, "firstSeen": _iso(first), "passes": passes,
                    "lapsedAt": _iso(lapsed[-1]) if lapsed else None, "due": dues.get(lid)}
    return out


def write_proof():
    p = rebuild_proof()
    _write("proof.json", json.dumps(p, indent=1, sort_keys=True) + "\n")
    return p


def proof():
    return _read_json("proof.json", {})


def proof_diff(cached=None, rebuilt=None):
    """Rows where proof.json (cached) and a rebuild differ: [{lid, change: missing|extra|changed, fields, before,
    after}] in lid order. missing = in the rebuild but not in proof.json; extra = in proof.json only; changed lists
    the top-level fields whose values differ."""
    cached = proof() if cached is None else cached
    rebuilt = rebuild_proof() if rebuilt is None else rebuilt
    if not isinstance(cached, dict):
        cached = {}

    def order(k):
        k = str(k)
        return (0, int(k[1:]), k) if k[1:].isdigit() else (1, 0, k)

    out = []
    for lid in sorted(set(cached) | set(rebuilt), key=order):
        before, after = cached.get(lid), rebuilt.get(lid)
        if before == after:
            continue
        if lid not in cached:
            change, fields = "missing", []
        elif lid not in rebuilt:
            change, fields = "extra", []
        else:
            change = "changed"
            b = before if isinstance(before, dict) else {}
            a = after if isinstance(after, dict) else {}
            fields = sorted(f for f in set(b) | set(a) if b.get(f, _MISSING) != a.get(f, _MISSING)) \
                if isinstance(before, dict) and isinstance(after, dict) else ["(row)"]
        out.append({"lid": lid, "change": change, "fields": fields, "before": before, "after": after})
    return out


_MISSING = object()


# ---------------------------------------------------------------- grounding (Q696: verbatim by default)

def _cfg_lesson():
    cfg = _read_json("learn.json", {})
    v = cfg.get("lesson") if isinstance(cfg, dict) else None
    return v if isinstance(v, dict) else {}


def ground(text, quote, allow_rewording=None):
    """(shown text, backing words) when a line is backed by the quote, else None. Default: the line itself must be
    a normalized substring of the quote (no model rewording, Q696). With learn.json lesson.allowRewording, a line
    "text | quote: X" is shown as text when X is a normalized substring of the quote."""
    if allow_rewording is None:
        allow_rewording = bool(_cfg_lesson().get("allowRewording"))
    t = (text or "").strip()
    if not t:
        return None
    nq = _norm(quote)
    body, sep, back = t.partition("| quote:")
    if sep:
        body, back = body.strip(), back.strip()
        if allow_rewording and back and _norm(back) in nq:
            return body, back
        if _norm(body) in nq:
            return body, body
        return None
    return (t, t) if _norm(t) in nq else None


# ---------------------------------------------------------------- entities (Q697 rec a)
# Derived from row topics (acme/widget#7 is a pr, part of the repo acme/widget; PROJ-7 a ticket; v1.2.0 a release)
# plus the typed links each source gives on its rows (row "edges", from the adapters' fields.edges, Q697). Nothing
# here is kept state: entities.jsonl is regenerated from the ledger, and a rebuild re-derives the ledger (Q703).

EDGES = ("part-of", "ships-in", "blocked-by", "decided-by", "owner")
ENTITY_TYPES = ("repo", "pr", "ticket", "release", "feature", "goal", "call", "topic")
_PR_TOPIC_RE = re.compile(r"^([\w.-]+/[\w.-]+)#\d+$")
_ENT_CACHE = [None, None]


def _entity_kind(eid):
    m = _PR_TOPIC_RE.match(eid or "")
    if m:
        return "pr", m.group(1)
    if _TICKET_RE.fullmatch(eid or ""):
        return "ticket", None
    if _RELEASE_RE.fullmatch(eid or ""):
        return "release", None
    if re.match(r"^[\w.-]+/[\w.-]+$", eid or ""):
        return "repo", None
    return "topic", None


def _blank_entity(eid, etype):
    return {"id": eid, "type": etype, "definition": "", "quote": "", "source": None, "edges": {},
            "derived": True}


def _derive_entities():
    ents = {}
    rows = sorted(items(), key=lambda r: (r.get("at") or "", _idnum(r["lid"])))
    for r in rows:
        t = topic_of(r)
        if not t:
            continue
        etype, parent = _entity_kind(t)
        e = ents.setdefault(t, _blank_entity(t, etype))
        if not e["quote"]:
            e["quote"], e["source"] = r.get("quote") or "", r.get("source")
            e["definition"] = e["quote"]
        if parent:
            e["edges"].setdefault("part-of", [])
            if parent not in e["edges"]["part-of"]:
                e["edges"]["part-of"].append(parent)
            pe = ents.setdefault(parent, _blank_entity(parent, "repo"))
            if not pe["quote"]:
                pe["quote"], pe["source"], pe["definition"] = r.get("quote") or "", r.get("source"), \
                    r.get("quote") or ""
    for r in rows:
        t = topic_of(r)
        for et, vs in (r.get("edges") or {}).items():
            if et not in EDGES or not t:
                continue
            e = ents.setdefault(t, _blank_entity(t, _entity_kind(t)[0]))
            cur = e["edges"].setdefault(et, [])
            for v in vs:
                if v not in cur:
                    cur.append(v)
                if et in ("part-of", "decided-by", "ships-in") and v not in ents:
                    ne = _blank_entity(v, "call" if v.startswith("call:") else _entity_kind(v)[0])
                    ne["quote"], ne["source"], ne["definition"] = r.get("quote") or "", r.get("source"), \
                        r.get("quote") or ""
                    ents[v] = ne
    return [ents[k] for k in sorted(ents)]


def refresh_entities():
    es = _derive_entities()
    _write("entities.jsonl", "".join(json.dumps(e, sort_keys=True) + "\n" for e in es))
    _ENT_CACHE[0] = None
    return es


def entities():
    p = _p("entities.jsonl")
    try:
        st = os.stat(p)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _ENT_CACHE[0] != key:
        _ENT_CACHE[0], _ENT_CACHE[1] = key, {e["id"]: e for e in _objects(p) if e.get("id")}
    return _ENT_CACHE[1]


def ancestors(eid):
    """The part-of chain above an entity, nearest first (cycles stop)."""
    es, out, cur = entities(), [], eid
    while cur in es:
        ps = (es[cur].get("edges") or {}).get("part-of") or []
        if not ps or ps[0] in out or ps[0] == eid:
            break
        out.append(ps[0])
        cur = ps[0]
    return out


def children(eid):
    return sorted(k for k, e in entities().items() if eid in ((e.get("edges") or {}).get("part-of") or []))


# ---------------------------------------------------------------- rebuild from sources (Q694)

DERIVED_FILES = ("ledger.jsonl", "cards.jsonl", "entities.jsonl", "proof.json", "cursors.json")
KEPT_FILES = ("reviews.jsonl", "seen.jsonl", "manual.jsonl", "drops.jsonl", "adds.jsonl", "sourced.jsonl",
              "edits.jsonl", "ids.jsonl", "zoom.jsonl", "outcomes.jsonl")  # outcomes.jsonl: outcomeSummary results, issue #303  # Q703 (b) the human's
# results; Q78 their manual cards; drops.jsonl the tombstones of `fleet learn drop`, so a rebuild does not bring a
# dropped row back; adds.jsonl the auto rows added by hand, which no source re-derives (issue #235)


_REBUILD_DIRS = {"pending-goals", "rebuild-prev"}


class _RebuildRollbackFailed(Refused):
    pass


class _RebuildStoreChanged(Refused):
    pass


def _rebuild_files(root):
    """Fingerprint files and link targets without copying unrelated directories."""
    def identity(st):
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    def fingerprint(path, allow_link=False):
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) and allow_link:
            try:
                target = os.stat(path)
            except OSError as e:
                raise Refused("rebuild cannot read symbolic link: %s" % path) from e
            if stat.S_ISREG(target.st_mode):
                return identity(st), os.path.realpath(path), identity(target)
        if stat.S_ISDIR(st.st_mode):
            return identity(st), tuple(sorted((name, fingerprint(os.path.join(path, name)))
                                              for name in os.listdir(path)))
        if stat.S_ISREG(st.st_mode):
            return identity(st)
        raise Refused("rebuild cannot copy this type of file: %s" % path)

    with os.scandir(root) as entries:
        return {entry.name: fingerprint(entry.path, allow_link=True) for entry in entries
                if not entry.name.startswith(".")
                and (not entry.is_dir(follow_symlinks=False) or entry.name in _REBUILD_DIRS)}


def _replace_link_target(source, target):
    # Use the target's filesystem for the atomic replace, even if Learn is on another volume.
    fd, temp = tempfile.mkstemp(prefix=".fleet-learn-rebuild-", dir=os.path.dirname(target))
    os.close(fd)
    try:
        if os.path.exists(source):
            shutil.copy2(source, temp)
        else:
            shutil.copymode(target, temp)
        os.replace(temp, target)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextlib.contextmanager
def _rebuild_workspace(root):
    with _Lock():
        for entry in os.scandir(root):
            if not entry.name.startswith(".rebuild-") or not entry.is_dir(follow_symlinks=False):
                continue
            try:
                with open(os.path.join(entry.path, "lease"), "rb") as lease:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    backup = os.path.join(entry.path, "backup")
                    if not os.path.lexists(backup) or (not os.path.islink(backup) and
                                                       os.path.isdir(backup) and not os.listdir(backup)):
                        shutil.rmtree(entry.path)
            except OSError:
                continue

        workspace = tempfile.mkdtemp(prefix=".rebuild-", dir=root)
        lease = open(os.path.join(workspace, "lease"), "xb")
        fcntl.flock(lease, fcntl.LOCK_EX)
    with lease:
        keep_backup = False
        try:
            yield workspace
        except _RebuildRollbackFailed:
            keep_backup = True
            raise
        finally:
            if not keep_backup:
                shutil.rmtree(workspace, ignore_errors=True)


def _install_rebuild(root, work, backup, changed, original):
    # Take the store locks in the same order as a goal import. If a writer ran while
    # the rebuild was staged, it wins and the caller can retry from the newer state.
    with _goal_lock("import"), _goal_lock("queue"), _Lock():
        if _rebuild_files(root) != original:
            raise _RebuildStoreChanged("Learn state changed during rebuild; retry")
        replaced = []
        # Keep receipts and queue cleanup behind the ledger they describe.
        receipts = {_GOAL_CURSOR: 1, "pending-goals": 2, "cursors.json": 3}
        try:
            for name in sorted(changed, key=lambda name: (receipts.get(name, 0), name)):
                live, staged = os.path.join(root, name), os.path.join(work, name)
                saved = os.path.join(backup, name)
                if os.path.islink(live):
                    target = os.path.realpath(live)
                    shutil.copy2(target, saved)
                    replaced.append((target, staged, saved, True))
                    _replace_link_target(staged, target)
                    continue
                replaced.append((live, staged, saved, False))
                if name in original:
                    if os.path.isfile(live):
                        os.link(live, saved)
                    else:
                        os.replace(live, saved)
                if os.path.exists(staged):
                    os.replace(staged, live)
                elif os.path.isfile(live):
                    os.unlink(live)
        except BaseException:
            rollback_error = None
            for live, staged, saved, linked in reversed(replaced):
                try:
                    if linked:
                        _replace_link_target(saved, live)
                    elif os.path.exists(saved):
                        if os.path.isfile(live) and os.path.isfile(saved) and os.path.samefile(live, saved):
                            continue  # The replacement failed before the old file changed.
                        if os.path.isdir(live):
                            os.replace(live, staged)
                        os.replace(saved, live)
                    elif os.path.basename(live) not in original and os.path.exists(live):
                        os.replace(live, staged)
                except OSError as e:
                    rollback_error = e
            if rollback_error:
                raise _RebuildRollbackFailed("Learn rebuild could not restore all files; backups kept at %s"
                                             % backup) from rollback_error
            raise


def rebuild(now=None, source_events=None):
    """Regenerate every derived LEARN file from the sources: the decisions log, WATCH events, achieved goal files
    and the configured sources (sources.json, Q702). Keeps only the human's own results (reviews.jsonl,
    seen.jsonl, Q703 b), which re-attach by source key, the drop tombstones (drops.jsonl: a dropped row the sources
    bring back is dropped again), the auto rows added by hand (adds.jsonl, issue #235: re-added unless the sources
    brought them back or a newer drop tombstone wins), and the human's manual cards (manual.jsonl, Q78): manual rows
    the sources bring back are re-marked manual, the others are re-added from the record; the events LEARN polled
    from its sources (sourced.jsonl, issue #243: replayed when the full poll no longer returns them, if their source
    is still configured and no drop filter now matches) and the curate, bump and hand-confirm edits (edits.jsonl,
    re-applied by source key after the drops, latest wins). Card schedules are restored by replaying the reviews
    through the scheduler. Sources are polled into memory first, so a failing source aborts with the old state intact. The
    old derived files move to learn/rebuild-prev/. LEARN or the human only."""
    learn_or_human("rebuild LEARN state")
    now = _now(now)
    if source_events is None:
        source_events = _sources_mod().poll_all(full=True)  # raises SourceFailed before anything moves
    root = learn_dir()
    os.makedirs(root, exist_ok=True)
    for attempt in range(3):
        try:
            return _stage_rebuild(root, now, source_events)
        except _RebuildStoreChanged:
            if attempt == 2:
                raise


def _stage_rebuild(root, now, source_events):
    # All replay and queue consumption happen on a private copy on the same filesystem.
    with _rebuild_workspace(root) as workspace:
        work, backup = (os.path.join(workspace, name) for name in ("work", "backup"))
        os.mkdir(work)
        os.mkdir(backup)
        with _goal_lock("import"), _goal_lock("queue"), _Lock():
            original = _rebuild_files(root)
            for name in original:
                src, dst = os.path.join(root, name), os.path.join(work, name)
                (shutil.copytree if os.path.isdir(src) else shutil.copy2)(src, dst)
        before = _rebuild_files(work)
        token = _learn_workspace.set(work)
        try:
            res = _rebuild(now, source_events)
        finally:
            _learn_workspace.reset(token)
        after = _rebuild_files(work)
        changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
        _install_rebuild(root, work, backup, changed, original)
    res["prev"] = os.path.join(root, "rebuild-prev")
    return res


def _rebuild(now, source_events):
    sched_fn = scheduler()
    # Migrate pre-snapshot goals while their old item refs are still available.
    _sync_goals({"added": []}, now)
    prev = os.path.join(learn_dir(), "rebuild-prev")
    with _Lock():
        have = drop_records()  # drops made before drops.jsonl existed: tombstone them from the old ledger first
        for r in items(status="dropped"):
            if r.get("status") == "dropped" and skey(r) not in have:
                _append("drops.jsonl", _drop_record(r, r.get("dropReason") or "dropped", r.get("at")))
        seeded = _seed_ids(now)  # issue #252: surviving rows and cards keep their ids
        rows = items(include_retired=True)
        # Already-learned legacy goals no longer read their original file at rebuild.
        kept = add_records()
        for row in rows:
            if (row.get("source") or {}).get("type") == "goal":
                _keep_goal_item(row, kept)
        before = {skey(r): r["lid"] for r in rows}
        before_c = {"%s/%s" % (c["skey"], c.get("format")): c["cid"] for c in _cards() if c.get("skey")}
        from fleet_learn_practice import preserve_legacy_misses
        preserve_legacy_misses()
        os.makedirs(_guard(prev), exist_ok=True)
        for f in DERIVED_FILES:
            if os.path.exists(_p(f)):
                os.replace(_guard(_p(f)), _guard(os.path.join(prev, f)))
            elif os.path.exists(os.path.join(prev, f)):
                os.remove(_guard(os.path.join(prev, f)))
        # Legacy goal drops need their original path and quote to match future
        # imports, even if the next goal version uses a different item ref.
        for row in rows:
            if row.get("status") == "dropped" and (row.get("source") or {}).get("type") == "goal":
                _append("ledger.jsonl", row)
    res = {"added": [], "superseded": [], "confirmed": [], "cards": []}
    source_events = dict(source_events or {}, kept=list(sourced_records().values()))
    global _OUTCOME_HOLD
    _OUTCOME_HOLD = True  # issue #303: an item rebuilt halfway holds only some of its keys and would mint a new cid
    try:
        sres = sync(now, source_events=source_events)
        for k in ("added", "superseded", "confirmed", "decisionsLog", "watchEvents", "sources", "skipped", "folded",
                  "keptSourced", "goalErrors"):
            if k in sres:
                res[k] = sres[k]
        synced = {(str((r.get("source") or {}).get("type")), str((r.get("source") or {}).get("ref")))
                  for r in items()}
        res["adds"] = _replay_adds(now, synced)
        res["manual"] = _replay_manual(now)
        res["redropped"] = _replay_drops(now, spare=set(res["adds"]["added"]))
        res["edits"] = _replay_edits(now)
    finally:
        _OUTCOME_HOLD = False
    make_cards(now)
    orphan_reviews = 0
    with _Lock():
        cs = _cards()
        by_ck = {"%s/%s" % (c["skey"], c.get("format")): c for c in cs if c.get("skey") and not c.get("retired")}
        for c in cs:  # issue #303: a review of an outcome card follows its item through merges
            if c.get("format") == OUTCOME and not c.get("retired"):
                for k in c.get("keys") or []:
                    by_ck.setdefault("outcome:%s/%s" % (k, OUTCOME), c)
        for rv in _objects(_p("reviews.jsonl")):
            c = by_ck.get(rv.get("ckey") or "")
            at = _parse_ts(rv.get("at"))
            if c is None or at is None or rv.get("rating") not in RATINGS:
                orphan_reviews += 1
                continue
            c["sched"] = sched_fn(c.get("sched") or {}, rv["rating"], at)
        _save_cards(cs)
    write_proof()
    res["counts"] = {"rows": len(items()), "cards": len([c for c in _cards() if not c.get("retired")]),
                     "entities": len(entities()), "reviews": len(reviews()), "seen": len(seen_rows()),
                     "manual": len([r for r in items() if stack_of(r) == "manual"]),
                     "keptAdds": len(res["adds"]["added"]),
                     "keptSourced": (res.get("keptSourced") or {}).get("replayed", 0),
                     "keptEdits": res["edits"]["applied"],
                     "orphanedReviews": orphan_reviews,
                     "orphanedSeen": len([r for r in seen_rows(include_orphans=True) if not r.get("lid")])}
    after = {skey(r): r["lid"] for r in items(include_retired=True)}
    after_c = {"%s/%s" % (c["skey"], c.get("format")): c["cid"] for c in _cards() if c.get("skey")}
    res["ids"] = {"seeded": seeded,
                  "kept": sum(1 for k, v in after.items() if before.get(k) == v),
                  "moved": sorted(([before[k], v] for k, v in after.items() if k in before and before[k] != v),
                                  key=lambda p: _idnum(p[0])),
                  "new": sorted((v for k, v in after.items() if k not in before), key=_idnum),
                  "gone": sorted((v for k, v in before.items() if k not in after), key=_idnum),
                  "cardsKept": sum(1 for k, v in after_c.items() if before_c.get(k) == v),
                  "cardsMoved": sum(1 for k, v in after_c.items() if k in before_c and before_c[k] != v)}
    return res


def _sources_mod():
    import fleet_learn_sources
    return fleet_learn_sources


def _zoom_mod():
    import fleet_learn_zoom
    return fleet_learn_zoom


# ---------------------------------------------------------------- snapshot and export

def snapshot(now=None):
    """Read-only view for status lines and the phase 7 page. Origins are never blended."""
    now = _now(now)
    pf = rebuild_proof()
    every = items()
    rows = taught_rows(every)  # items, stacks and topics count taught rows; heard and history rows are apart (#396)
    ds = due(now)
    by_origin = {}
    for o in ORIGINS:
        mine = [r for r in rows if r.get("origin") == o]
        conf = sum(1 for r in every if r.get("origin") == o and r["status"] == "confirmed")
        by_origin[o] = {"items": len(mine), "confirmed": conf, "history": conf - len(mine),
                        "heard": sum(1 for r in every if r.get("origin") == o and r["status"] == "heard"),
                        "learned": sum(1 for r in mine if (pf.get(r["lid"]) or {}).get("learned")),
                        "due": sum(1 for c in ds if c.get("origin") == o)}
    by_stack = {}
    for st in STACKS:
        mine = [r for r in rows if stack_of(r) == st]
        by_stack[st] = {"items": len(mine), "learned": sum(1 for r in mine if (pf.get(r["lid"]) or {}).get("learned")),
                        "due": sum(1 for c in ds if c.get("stack", "auto") == st)}
    topics = {}
    for r in rows:
        k = (r.get("topic") or "", r.get("origin"))
        t = topics.setdefault(k, {"topic": k[0], "origin": k[1], "items": 0, "learned": 0})
        t["items"] += 1
        t["learned"] += 1 if (pf.get(r["lid"]) or {}).get("learned") else 0
    tl = sorted(topics.values(), key=lambda t: (t["origin"], t["topic"]))
    for t in tl:
        t["pct"] = int(round(100.0 * t["learned"] / t["items"])) if t["items"] else 0
    recent = [{"cid": rv.get("cid"), "lid": rv.get("lid"), "at": rv.get("at"), "grade": rv.get("grade"),
               "format": rv.get("format"), "origin": rv.get("origin")}
              for rv in reviews()[-20:]]
    return {"at": _iso(now), "dir": learn_dir(), "byOrigin": by_origin, "byStack": by_stack, "topics": tl,
            "due": [{"cid": c["cid"], "lid": c["lid"], "format": c["format"], "prompt": c["prompt"],
                     "origin": c.get("origin"), "stack": c.get("stack", "auto")} for c in ds],
            "heard": [{"lid": r["lid"], "quote": r["quote"], "source": r.get("source")} for r in every
                      if r["status"] == "heard"],
            "recent": recent, "auto": fleet_auto.state("learn"), "cardLevel": card_level(),
            "outcomeCards": sum(1 for c in _cards() if c.get("format") == OUTCOME and not c.get("retired"))}


def _slug(s):
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", s or "").strip("-.")
    return (s or "topic")[:60]


def _md_row(r, pf):
    s = r.get("source") or {}
    p = pf.get(r["lid"]) or {}
    lines = ["## %s: %s" % (r["lid"], _label(r)), "",
             "- origin: %s (%s)" % (r.get("origin"), "we decided or shipped it" if r.get("origin") == "fleet"
                                    else "someone else changed it"),
             "- status: %s" % r.get("status"), "- source: %s %s" % (s.get("type"), s.get("ref")),
             "- proof: %s" % ("learned" if p.get("learned") else "%d pass(es), not learned yet" % len(p.get("passes")
                                                                                                    or []))]
    if r.get("what"):
        lines.append("- what: %s" % r["what"])
    if r.get("why"):
        lines.append("- why: %s" % r["why"])
    if r.get("confirmedBy"):
        lines.append("- confirmed by: %s" % ((r["confirmedBy"].get("source") or {}).get("ref")))
    lines += ["", "> " + "\n> ".join(str(r.get("quote", "")).split("\n")), ""]
    return "\n".join(lines)


def export(to=None, topic=None, tags=None, lids=None, cids=None):
    """Markdown, one file per topic. topic, tags, lids and cids focus it the way they focus due() and quiz (AND
    across kinds, OR within one; a cid selects its row), so a focused export holds the rows a focused quiz draws
    from. No filter = every live row."""
    tg, ls, cs = _focus_sets(tags, lids, cids)
    d = os.path.abspath(os.path.expanduser(to or os.path.join(learn_dir(), "export")))
    if os.environ.get("FLEET_ROLE") == "learn" and not _inside(d, learn_dir()):
        raise Refused("role learn may export only under %s, not %s" % (learn_dir(), d))
    card_lids = {c.get("lid") for c in _cards() if c.get("cid") in cs} if cs else None
    os.makedirs(d, exist_ok=True)
    pf = rebuild_proof()
    groups = {}
    for r in items():
        if not focus(r, topic, tg, ls) or (card_lids is not None and r["lid"] not in card_lids):
            continue
        groups.setdefault(r.get("topic") or "topic", []).append(r)
    written = []
    for topic, rs in sorted(groups.items()):
        head = "# %s\n\n%s\n\n" % (topic, "; ".join(
            "%s: %d of %d learned" % (o, sum(1 for r in rs if r["origin"] == o and (pf.get(r["lid"]) or {})
                                             .get("learned")), sum(1 for r in rs if r["origin"] == o))
            for o in ORIGINS))
        p = os.path.join(d, "%s.md" % _slug(topic))
        mesh._atomic_write(p, head + "\n".join(_md_row(r, pf) for r in rs))
        written.append(p)
    return written


# ---------------------------------------------------------------- quiz TUI

def _where(c):
    """Where a card's quote came from, shown only after grading: source type:ref (the lane for route-done/goal)."""
    try:
        s = item(c["lid"]).get("source") or {}
    except Refused:
        return ""
    return "%s:%s" % (s.get("type"), s.get("ref"))


def quiz(inp=None, out=None, max_cards=30, now=None, topic=None, tags=None, lids=None, cids=None,
         include_not_due=False):
    """Deterministic terminal quiz over due cards; reads one line per answer. Returns the review rows.
    The prompt never names the source; the source quote and where it came from show after grading.
    topic, tags, lids, cids and include_not_due focus the cards as in due()."""
    human_only("take the quiz")
    inp, out = inp or sys.stdin, out or sys.stdout
    done = []

    def ask(prompt):
        out.write(prompt)
        out.flush()
        ln = inp.readline()
        if not ln:
            raise EOFError
        return ln.rstrip("\n")

    cards_due = due(now, topic=topic, tags=tags, lids=lids, cids=cids, include_not_due=include_not_due)[:max_cards]
    focus_txt = "".join(" %s %s" % (k, ",".join(v)) for k, v in (("tag", tags), ("row", lids), ("card", cids)) if v)
    if not cards_due:
        out.write("nothing due%s%s. %s\n" % (" on topic %s" % topic if topic else "", focus_txt and " for" + focus_txt,
                                            _status_line(now)))
        return done
    if include_not_due:
        tnow = _now(now)
        early = sum(1 for c in cards_due if card_due(c) > tnow)
        out.write("%d card(s), %d not due yet. Answer, or q to stop.\n" % (len(cards_due), early))
    else:
        out.write("%d card(s) due. Answer, or q to stop.\n" % len(cards_due))
    try:
        for c in cards_due:
            t0 = time.time()
            out.write("\n[%s] %s  (%s, %s)\n%s\n" % (c["cid"], c["lid"], c["format"], c.get("origin"), c["prompt"]))
            if c["format"] in SELF_RATED:
                a = ask("answer from memory (Enter to reveal): ")
                if a.strip() == "q":
                    break
                out.write("source quote: %s  [from %s]\n" % (c["answer"], _where(c)))
                rt = ask("rate: a=again h=hard g=good e=easy: ").strip().lower()
                if rt == "q":
                    break
                rating = {"a": "again", "h": "hard", "g": "good", "e": "easy"}.get(rt[:1], "again")
                rv = review(c["cid"], a, rating=rating, now=now, latencyMs=int((time.time() - t0) * 1000))
            elif c["format"] == "choice":
                for i, o in enumerate(c.get("options") or []):
                    out.write("  %s) %s\n" % ("abcd"[i], o))
                a = ask("pick a-d: ")
                if a.strip() == "q":
                    break
                rv = review(c["cid"], a, now=now, latencyMs=int((time.time() - t0) * 1000))
            elif c["format"] in ("explain", "apply"):
                try:
                    import fleet_learn_explain as X  # phase 5
                except ImportError:
                    out.write("(skipped: %s cards need lib/fleet_learn_explain.py, phase 5)\n" % c["format"])
                    continue
                rv = X.quiz_card(sys.modules[__name__], c, cfg=X.load_config(), inp=inp, out=out, now=now,
                                 show_prompt=False)
            else:
                a = ask("paste the line: ")
                if a.strip() == "q":
                    break
                rv = review(c["cid"], a, now=now, latencyMs=int((time.time() - t0) * 1000))
            out.write("%s. source: \"%s\"  [from %s]\n" % ("PASS" if rv["grade"] == "pass" else "FAIL",
                                                           (c.get("grounding") or {}).get("quote") or c["answer"],
                                                           _where(c)))
            done.append(rv)
    except EOFError:
        pass
    out.write("\n%s\n" % _status_line(now))
    return done


def _status_line(now=None):
    s = snapshot(now)
    line = "; ".join("%s: %d of %d learned, %d due, %d heard only, %d history" % (
        o, s["byOrigin"][o]["learned"], s["byOrigin"][o]["items"], s["byOrigin"][o]["due"], s["byOrigin"][o]["heard"],
        s["byOrigin"][o]["history"])
        for o in ORIGINS)
    return line if s["auto"]["on"] else "%s; LEARN %s" % (line, s["auto"]["text"])


# ---------------------------------------------------------------- cli

class _Parser(argparse.ArgumentParser):
    def error(self, message):
        sys.stderr.write("FAIL usage: %s\n" % message)
        sys.exit(2)


def _help():
    return __doc__.split("\n\n", 1)[1]


def _one_line(r):
    s = r.get("source") or {}
    text = (r.get("title") or r.get("quote") or "").replace("\n", " ")
    return "%-5s %-7s %-10s %-22s %s" % (r["lid"], r.get("origin"), r.get("status"),
                                          ("%s:%s" % (s.get("type"), s.get("ref")))[:22],
                                          text[:60] + ("..." if len(text) > 60 else ""))


def read_quote(quote, quote_file):
    """--quote TEXT, --quote - (stdin) or --quote-file PATH (- is stdin): a quote that holds shell syntax (backticks,
    $( ), quotes) never has to pass through a command line. One trailing newline from a file or stdin is dropped."""
    if quote_file is None and quote != "-":
        return quote
    if quote_file in (None, "-"):
        text = sys.stdin.read()
    else:
        with open(quote_file, encoding="utf-8") as f:
            text = f.read()
    return text[:-1] if text.endswith("\n") else text


def _parser():
    p = _Parser(prog="fleet learn")
    sp = p.add_subparsers(dest="cmd")
    a = sp.add_parser("add")
    a.add_argument("--kind", required=True)
    a.add_argument("--origin", required=True)
    a.add_argument("--source", required=True)
    q = a.add_mutually_exclusive_group(required=True)
    q.add_argument("--quote")
    q.add_argument("--quote-file")
    a.add_argument("--status", default="confirmed")
    for f in ("title", "what", "why", "topic"):
        a.add_argument("--" + f, default="")
    a.add_argument("--tag", action="append", default=[])
    a.add_argument("--teach", nargs="?", const="yes", choices=fleet_learn_taught.PICKS + ("yes",))
    a.add_argument("--manual", action="store_true")
    a.add_argument("--priority", type=int, default=0)
    st = sp.add_parser("stack")
    st.add_argument("lids", nargs="*")
    g = st.add_mutually_exclusive_group()
    g.add_argument("--manual", dest="to", action="store_const", const="manual")
    g.add_argument("--auto", dest="to", action="store_const", const="auto")
    st.add_argument("--json", action="store_true")
    xs = sp.add_parser("examples")
    xs.add_argument("--topic")
    xs.add_argument("--max", type=int, default=20)
    xs.add_argument("--json", action="store_true")
    rvs = sp.add_parser("revisions")  # issue #60
    rvs.add_argument("--days", type=int, default=7)
    rvs.add_argument("--json", action="store_true")
    ls = sp.add_parser("list")
    ls.add_argument("--origin")
    ls.add_argument("--status")
    ls.add_argument("--all", action="store_true")
    ls.add_argument("--json", action="store_true")
    sh = sp.add_parser("show")
    sh.add_argument("lid")
    sh.add_argument("--json", action="store_true")
    cf = sp.add_parser("confirm")
    cf.add_argument("lid")
    cf.add_argument("--source", required=True)
    cf.add_argument("--quote", required=True)
    ra = sp.add_parser("reattach-review")  # issue #252
    ra.add_argument("--cid", required=True)
    ra.add_argument("--at", required=True)
    ra.add_argument("--skey")
    ra.add_argument("--unrecoverable", action="store_true")
    ra.add_argument("--reason", default="")
    ra.add_argument("--json", action="store_true")
    oc = sp.add_parser("outcomes")  # issue #303
    oc.add_argument("--all", action="store_true")
    oc.add_argument("--json", action="store_true")
    ip = sp.add_parser("ids")  # issue #252
    ip.add_argument("--reserve", nargs="+", default=[])
    ip.add_argument("--json", action="store_true")
    ka = sp.add_parser("keep-adds")  # issue #235
    ka.add_argument("--dry-run", action="store_true")
    ka.add_argument("--json", action="store_true")
    dr = sp.add_parser("drop")
    dr.add_argument("lid")
    dr.add_argument("--reason", required=True)
    bp = sp.add_parser("bump")  # issue #106
    bp.add_argument("lid")
    bp.add_argument("--priority", type=int, required=True)
    bp.add_argument("--until")
    sy = sp.add_parser("sync")
    sy.add_argument("--goal")
    sy.add_argument("--lane")
    sy.add_argument("--json", action="store_true")
    sy.add_argument("--force", action="store_true")  # issue #142: run even while `fleet auto off learn`
    du = sp.add_parser("due")
    du.add_argument("--json", action="store_true")
    qz = sp.add_parser("quiz")
    qz.add_argument("--max", type=int, default=30)
    ex = sp.add_parser("export")
    ex.add_argument("--to")
    for f in (du, qz, ex):  # issue #106: focus filters, AND across kinds, OR within one
        f.add_argument("--topic")
        f.add_argument("--tag", action="append", default=[])
        f.add_argument("--lid", action="append", default=[])
        f.add_argument("--cid", action="append", default=[])
    for f in (du, qz):
        f.add_argument("--include-not-due", dest="include_not_due", action="store_true")
    rv = sp.add_parser("review")
    rv.add_argument("cid")
    rv.add_argument("--answer", default="")
    rv.add_argument("--rating")
    rv.add_argument("--grade", choices=("pass", "fail"))
    rv.add_argument("--human-words", dest="human_words")
    sn = sp.add_parser("seen")  # issue #275: LEARN records a lesson taught in chat, with the human's words
    sn.add_argument("--lid", action="append", default=[], required=True)
    sn.add_argument("--human-words", dest="human_words")
    pr = sp.add_parser("proof")
    pr.add_argument("--rebuild", action="store_true")
    pr.add_argument("--check", action="store_true")
    pr.add_argument("--diff", action="store_true")
    sp.add_parser("snapshot")
    le = sp.add_parser("lesson")
    le.add_argument("--topic")
    le.add_argument("--max", type=int, default=8)
    le.add_argument("--preview", action="store_true")
    le.add_argument("--json", action="store_true")
    lz = sp.add_parser("lessons")
    lz.add_argument("--topic")
    lz.add_argument("--json", action="store_true")
    se = sp.add_parser("session")
    se.add_argument("--topic")
    se.add_argument("--max", type=int, default=8)
    dg = sp.add_parser("digest")
    dg.add_argument("--since")
    dg.add_argument("--preview", action="store_true")
    for f in (le, se, dg):  # issue #394: the human's way past learn.json newPerDay
        f.add_argument("--over-cap", dest="over_cap", action="store_true")
    bf = sp.add_parser("brief")
    bf.add_argument("--for", dest="for_")
    bf.add_argument("--max", type=int, default=10)
    bf.add_argument("--subject")  # issue #394: with no --for, the page by subject
    bf.add_argument("--week", action="store_true")
    bf.add_argument("--json", action="store_true")
    sj = sp.add_parser("subject")  # issue #394
    sj.add_argument("action", choices=("set", "list", "remove"))
    sj.add_argument("name", nargs="?")
    sj.add_argument("--match", action="append", default=[])
    sj.add_argument("--about-row", dest="about_row")
    sj.add_argument("--json", action="store_true")
    rp = sp.add_parser("replace")  # issue #394
    rp.add_argument("lid")
    g = rp.add_mutually_exclusive_group(required=True)
    g.add_argument("--with", dest="with_")
    g.add_argument("--undo", action="store_true")
    cu = sp.add_parser("curate")
    cu.add_argument("lid")
    cu.add_argument("--what")
    cu.add_argument("--why")
    cu.add_argument("--part-of", dest="part_of")
    cu.add_argument("--title")
    cu.add_argument("--answer")
    cu.add_argument("--teach", choices=TEACH_PICKS)
    wt = sp.add_parser("waiting")  # issue #396
    wt.add_argument("--json", action="store_true")
    srt = sp.add_parser("sort")  # issue #396
    srt.add_argument("--apply", action="store_true")
    srt.add_argument("--json", action="store_true")
    en = sp.add_parser("entity")
    en.add_argument("action", choices=("list", "tree"))
    en.add_argument("root", nargs="?")
    en.add_argument("--json", action="store_true")
    rb = sp.add_parser("rebuild")
    rb.add_argument("--json", action="store_true")
    so = sp.add_parser("sources")
    so.add_argument("--resolve", action="store_true")
    practice = sp.add_parser("practice").add_subparsers(dest="practice")
    practice.add_parser("next", help="show the next due practice card")
    practice.add_parser("history", help="show lesson events and quiz results")
    pa = practice.add_parser("act", help="record an action for the displayed card")
    pa.add_argument("token")
    pa.add_argument("action", choices=("seen", "answer", "skip", "bad", "bad-similar"))
    pa.add_argument("--answer")
    pa.add_argument("--rating", choices=RATINGS)
    pa.add_argument("--grade", choices=("pass", "fail"))
    return p


def cli_verbs():
    """Every `fleet learn` verb the pane offers (serve included), for the page parity test (Q698)."""
    sp = [a for a in _parser()._actions if a.dest == "cmd"][0]
    return sorted(set(sp.choices) | {"serve"})


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        sys.stdout.write(_help())
        return 0 if argv else 2
    if argv[0] == "serve":
        try:
            import fleet_learn_serve
        except ImportError:
            sys.stderr.write("FAIL fleet learn serve is not built yet (lib/fleet_learn_serve.py, phase 7)\n")
            return 1
        return fleet_learn_serve.main(argv[1:])
    p = _parser()
    args = p.parse_args(argv)
    if args.cmd in ("lesson", "lessons", "session", "digest", "brief", "entity"):
        import fleet_learn_lesson as les
    try:
        if args.cmd == "practice":
            import fleet_learn_practice as practice
            if args.practice == "next":
                result = practice.next_card()
            elif args.practice == "history":
                result = practice.history()
            elif args.practice == "act":
                result = practice.act(args.token, args.action, answer=args.answer, rating=args.rating, grade=args.grade)
            else:
                raise Refused("practice needs next, history or act")
            print(json.dumps(result, sort_keys=True))
        elif args.cmd == "add":
            args.quote = read_quote(args.quote, args.quote_file)
            if args.status not in LIVE:
                raise Refused("status must be confirmed or heard, got %r" % args.status)
            src = parse_source(args.source)
            cand = {"kind": args.kind, "quote": args.quote, "title": args.title, "source": src,
                    "topic": args.topic, "by": "manual"}
            verdict, why = recordable(cand) if args.quote.strip() else ("teach", "")
            noise = git_event_noise(quote=args.quote)
            if noise and verdict != "skip":
                verdict, why = "skip", "bare git event: %s" % noise
            if verdict == "skip" and not (args.teach or args.manual):
                print("SKIP %s (%s): not added; pass --teach, a question --title, or 'learn: teach' in the quote"
                      % (args.source, why))
                return 0
            subj = subjects(args.quote)
            r = add_item(args.kind, args.origin, args.quote, src, title=args.title, what=args.what, why=args.why,
                         status=args.status, tags=args.tag, stack="manual" if args.manual else "auto",
                         priority=args.priority, keep=True, teach=args.teach,
                         topic=args.topic or (subj[0] if subj and src.get("type") in FILTERED_SOURCES else None))
            make_cards()
            v, why = teachable(r)
            print("OK added %s (%s, %s%s)%s" % (
                r["lid"], r["origin"], r["status"], ", manual" if args.manual else "",
                "" if v == "teach" or r["status"] == "heard" else "; history, not taught: %s (fleet learn curate %s "
                "--teach decide|own|pay|explain teaches it)" % (why, r["lid"])))
        elif args.cmd == "stack":
            if not args.to:
                rows = sorted([r for r in items() if stack_of(r) == "manual"], key=serve_order())
                if args.json:
                    print(json.dumps(rows, indent=1, sort_keys=True))
                else:
                    for r in rows:
                        print(_one_line(r))
                    print("%d manual row(s), served first; %d auto" % (len(rows), len(items()) - len(rows)))
                return 0
            lids = parse_lids(args.lids)
            if not lids:
                raise Refused("stack --%s needs row ids (L3 L5 or L3-L9)" % args.to)
            changed = set_stack(lids, args.to)
            make_cards()
            if args.json:
                print(json.dumps({"stack": args.to, "changed": [r["lid"] for r in changed]}, sort_keys=True))
            else:
                print("OK %d row(s) to the %s stack%s; %d already there" % (
                    len(changed), args.to, (": " + ", ".join(r["lid"] for r in changed)) if changed else "",
                    len(lids) - len(changed)))
        elif args.cmd == "revisions":
            rep = revision_counts(days=args.days)
            print(json.dumps(rep, indent=1, sort_keys=True) if args.json else _revisions().format_report(rep))
        elif args.cmd == "examples":
            ex = examples(topic=args.topic, max_n=args.max)
            if args.json:
                print(json.dumps(ex, indent=1, sort_keys=True))
            else:
                for e in ex:
                    print("%-5s %-24s %s" % (e["lid"], (e["topic"] or "")[:24], e["prompt"]))
                    print("      quote: \"%s\"" % " ".join(str(e["quote"] or "").split())[:140])
                print("%d manual example(s)" % len(ex))
        elif args.cmd == "list":
            if args.origin and args.origin not in ORIGINS:
                raise Refused("origin must be fleet or outside")
            rs = items(origin=args.origin, status=args.status, include_retired=args.all)
            if args.json:
                print(json.dumps(rs, indent=1, sort_keys=True))
            else:
                for r in rs:
                    print(_one_line(r))
                print(_status_line())
        elif args.cmd == "show":
            r = item(args.lid)
            cs = [c for c in _cards() if c.get("lid") == args.lid or args.lid in (c.get("lids") or ())]  # + outcome
            if args.json:
                print(json.dumps(dict(r, history=history(args.lid), cards=cs), indent=1, sort_keys=True))
            else:
                print(_md_row(r, rebuild_proof()).rstrip())
                if r.get("priority"):
                    eff = priority_of(r)
                    print("- priority: %d%s%s" % (r["priority"], " until %s" % r["priorityUntil"]
                                                  if r.get("priorityUntil") else "",
                                                  " (expired, serves as 0)" if eff != r["priority"] else ""))
                print("history: %d row(s); cards: %s" % (len(history(args.lid)),
                                                         ", ".join("%s %s" % (c["cid"], c["format"]) for c in cs)
                                                         or "none"))
                for ln in history_lines(args.lid):
                    print(ln)
        elif args.cmd == "confirm":
            confirm(args.lid, parse_source(args.source), args.quote)
            make_cards()
            print("OK confirmed %s (heard -> confirmed, source %s)" % (args.lid, args.source))
        elif args.cmd == "reattach-review":
            hit = reattach_review(args.cid, args.at, key=args.skey, unrecoverable=args.unrecoverable,
                                  reason=args.reason)
            if args.json:
                print(json.dumps(hit, sort_keys=True))
            for rv in hit:
                if not args.json:
                    print("OK review %s@%s (was %s): %s" % (args.cid, args.at, rv.get("lidWas"),
                          "unrecoverable" if rv.get("unrecoverable") else "key %s -> %s" % (
                              rv["skey"], _key_map().get(rv["skey"]) or "no live row (orphan until it returns)")))
        elif args.cmd == "outcomes":
            res = outcome_items()
            shown = res if args.all else [o for o in res if o["cid"]]
            if args.json:
                print(json.dumps({"level": card_level(), "items": shown}, sort_keys=True))
            else:
                for o in shown:
                    print("%s  %s  %d row(s)%s\n    %s\n    %s" % (
                        o["cid"] or "-", o["key"], len(o["lids"]), "" if o["finished"] else "  (not finished)",
                        o["prompt"] or "", o["answer"] or ""))
                fin = sum(1 for o in res if o["cid"])
                print("%d work item(s), %d with an outcome card; cardLevel %s" % (len(res), fin, card_level()))
        elif args.cmd == "ids":
            if args.reserve:
                for rec in reserve_ids(args.reserve):
                    if not args.json:
                        print("OK reserved up to %s" % rec["id"])
            res = ids_summary()
            if args.json:
                print(json.dumps(res, sort_keys=True))
            else:
                for k in ID_KINDS:
                    print("%s: %d key(s), %d id(s), high-water %s%d" % (k, res[k]["keys"], res[k]["ids"],
                                                                     ID_KINDS[k], res[k]["highWater"]))
        elif args.cmd == "keep-adds":
            res = keep_adds(dry_run=args.dry_run)
            if args.json:
                print(json.dumps(res, sort_keys=True))
            else:
                verb = "would write" if args.dry_run else "wrote"
                print("OK %d live row(s) added by hand; %s %d to adds.jsonl%s" % (
                    res["kept"], verb, len(res["lids"]) if args.dry_run else res["written"],
                    " (dry run)" if args.dry_run else ""))
                print("OK %d live row(s) polled from a source; %s %d to sourced.jsonl" % (
                    res["sourced"]["kept"], verb, res["sourced"]["written"]))
                print("OK %d curate/bump/confirm edit(s) on live rows; %s %d to edits.jsonl" % (
                    res["edits"]["kept"], verb, res["edits"]["written"]))
        elif args.cmd == "drop":
            drop(args.lid, args.reason)
            print("OK dropped %s" % args.lid)
        elif args.cmd == "bump":
            r = bump(args.lid, args.priority, until=args.until)
            print("OK bumped %s to priority %d%s" % (args.lid, r.get("priority") or 0, " until %s" % r["priorityUntil"]
                                                     if r.get("priorityUntil") else ""))
        elif args.cmd == "sync" and not args.force and not fleet_auto.is_on("learn"):
            # issue #142: sync is LEARN's own source mining; off means it changes nothing (explicit: --force)
            if args.json:
                print(json.dumps({"skipped": "auto off", "auto": fleet_auto.state("learn")}, sort_keys=True))
            else:
                print(fleet_auto.why_skipped("learn", "sync"))
                print("`fleet learn sync --force` runs it anyway")
        elif args.cmd == "sync":
            if args.goal or args.lane:
                if not (args.goal and args.lane):
                    raise Refused("--goal and --lane go together")
                res = {"added": []}
                res["added"] = sync_goal(args.goal, args.lane, res=res)
                res["cards"] = [c["cid"] for c in make_cards()]
            else:
                res = sync()
            if args.json:
                print(json.dumps(res, sort_keys=True))
            else:
                for err in res.get("goalErrors", []):
                    print("WARN %s: %s" % (err["lane"], err["reason"]), file=sys.stderr)
                dl = res.get("decisionsLog")
                if dl and not dl["present"]:
                    print("decisions log: none yet at %s (it appears with the first answered call)" % dl["path"])
                elif dl:
                    print("decisions log: read %d rows, skipped %d" % (dl["read"], dl["skipped"]))
                sk = res.get("skipped") or {}
                print("OK sync: added %d, superseded %d, confirmed %d, new cards %d" % (
                    len(res["added"]), len(res.get("superseded", [])), len(res.get("confirmed", [])),
                    len(res.get("cards", []))))
                if sk or res.get("folded"):
                    print("skipped: plumbing %d, answerless %d; folded %d bare answer(s) into their full rows" % (
                        len(sk.get("plumbing") or []), len(sk.get("answerless") or []), len(res.get("folded") or [])))
                git = [(lab, len(sk.get(k) or [])) for k, lab in GIT_SKIP_LABELS]
                if any(n for _, n in git):
                    print("skipped git events: %s" % ", ".join("%s %d" % (lab, n) for lab, n in git))
                srcs = res.get("sources") or {}
                if srcs.get("error"):
                    print("sources: FAIL %s" % srcs["error"])
                for name in srcs.get("drainCapped") or []:
                    why = (srcs.get("drainStopped") or {}).get(name) or "stopped at the drain bound"
                    print("sources: PARTIAL %s: %s; the next sync reads on" % (name, why))
        elif args.cmd == "due":
            ds = due(topic=args.topic, tags=args.tag, lids=args.lid, cids=args.cid,
                     include_not_due=args.include_not_due)
            if args.json:
                print(json.dumps(ds, indent=1, sort_keys=True))
            else:
                tnow = _now()
                early = 0
                for c in ds:
                    dd = card_due(c)
                    d = _iso(dd)
                    later = dd > tnow
                    early += later
                    print("%-5s %-5s %-7s %-7s %s%s" % (c["cid"], c["lid"], c["format"], c.get("origin"), c["prompt"],
                                                       "  [not due until %s]" % d if later else ""))
                print("%d due" % (len(ds) - early) + (", %d not due yet" % early if args.include_not_due else ""))
        elif args.cmd == "quiz":
            quiz(max_cards=args.max, topic=args.topic, tags=args.tag, lids=args.lid, cids=args.cid,
                 include_not_due=args.include_not_due)
        elif args.cmd == "review":
            r = review(args.cid, args.answer, rating=args.rating, grade=args.grade, human_words=args.human_words)
            print("OK %s %s (%s)" % (args.cid, r["grade"], r["gradedBy"]))
        elif args.cmd == "seen":
            lids = parse_lids(args.lid)
            via = "chat" if (os.environ.get("FLEET_ROLE") or "") == "learn" else "manual"
            marked = [r["lid"] for r in mark_seen(lids, via=via, human_words=args.human_words)]
            print("OK seen %s" % (" ".join(marked) if marked else "(already seen: %s)" % " ".join(lids)))
        elif args.cmd == "proof":
            if args.check or args.diff:
                diffs = proof_diff()
                if not diffs:
                    print("OK proof.json matches a rebuild from reviews.jsonl")
                    return 0
                print("FAIL proof.json differs from a rebuild")
                for d in diffs:
                    if d["change"] == "missing":
                        print("  %s missing from proof.json (a rebuild has it)" % d["lid"])
                    elif d["change"] == "extra":
                        print("  %s extra in proof.json (a rebuild drops it)" % d["lid"])
                    else:
                        print("  %s changed: %s" % (d["lid"], ", ".join(d["fields"])))
                    if args.diff:
                        print("    proof.json: %s" % json.dumps(d["before"], sort_keys=True))
                        print("    rebuild:    %s" % json.dumps(d["after"], sort_keys=True))
                n = {k: sum(1 for d in diffs if d["change"] == k) for k in ("missing", "extra", "changed")}
                print("%d row(s) differ: %d missing, %d extra, %d changed" % (
                    len(diffs), n["missing"], n["extra"], n["changed"]))
                return 1
            pf = write_proof() if args.rebuild else proof()
            print(json.dumps(pf, indent=1, sort_keys=True))
        elif args.cmd == "snapshot":
            print(json.dumps(snapshot(), indent=1, sort_keys=True))
        elif args.cmd == "export":
            for w in export(args.to, topic=args.topic, tags=args.tag, lids=args.lid, cids=args.cid):
                print("OK wrote %s" % w)
        elif args.cmd == "lesson":
            if args.json:
                import io
                buf = io.StringIO()
                m = les.lesson(args.topic, max_rows=args.max, preview=args.preview, out=buf, over_cap=args.over_cap)
                print(json.dumps(m, indent=1, sort_keys=True))
            else:
                les.lesson(args.topic, max_rows=args.max, preview=args.preview, over_cap=args.over_cap)
        elif args.cmd == "lessons":
            ls = les.lessons(args.topic)
            if args.json:
                print(json.dumps(ls, indent=1, sort_keys=True))
            else:
                for d in ls:
                    print("%-30s %d row(s)%s%s" % (d["topic"], d["rows"], ", %d heard" % d["heard"] if d["heard"]
                                                  else "", ", manual" if d.get("stack") == "manual" else ""))
                print("%d topic(s) waiting for a lesson" % len(ls))
        elif args.cmd == "session":
            les.session(args.topic, max_rows=args.max, over_cap=args.over_cap)
        elif args.cmd == "digest":
            les.digest(args.since, preview=args.preview, over_cap=args.over_cap)
        elif args.cmd == "brief":
            if args.for_ is None:
                _zoom_mod().brief(subject=args.subject, week=args.week, as_json=args.json)
            elif args.subject is not None or args.week:
                raise Refused("--for is the brief on one ticket, PR or topic; it takes no --subject or --week")
            else:
                les.brief(args.for_, max_rows=args.max, as_json=args.json)
        elif args.cmd == "subject":
            z = _zoom_mod()
            if args.action == "list":
                print(json.dumps(z.subject_map(), indent=1, sort_keys=True) if args.json
                      else "\n".join(z.subject_lines() + ["%d subject(s)" % len(z.subject_map())]))
            elif args.action == "set":
                s = z.set_subject(args.name, match=args.match, about_row=args.about_row)
                print("OK subject %s: %s" % (s["name"], ", ".join(s["match"])))
            else:
                z.remove_subject(args.name)
                print("OK removed subject %s (its rows stay)" % args.name)
        elif args.cmd == "replace":
            if args.undo:
                _zoom_mod().undo_replace(args.lid)
                print("OK %s is back, with its cards" % args.lid)
            else:
                _zoom_mod().replace(args.lid, args.with_)
                print("OK %s replaced by %s: out of the brief, its cards retired (--undo brings both back)"
                      % (args.lid, args.with_))
        elif args.cmd == "curate":
            curate(args.lid, what=args.what, why=args.why, part_of=args.part_of, title=args.title,
                   answer=args.answer, teach=args.teach)
            if args.title is not None or args.answer is not None or args.teach is not None:
                make_cards()  # live cards take the new prompt in place (cid and schedule kept)
            print("OK curated %s" % args.lid)
        elif args.cmd == "waiting":
            rows = waiting()
            if args.json:
                print(json.dumps(rows, indent=1, sort_keys=True))
            else:
                for r in rows:
                    print(_one_line(r))
                print("%d heard row(s) waiting for a confirm (fleet learn confirm), not taught" % len(rows))
        elif args.cmd == "sort":
            res = sort_rows(apply=args.apply)
            if args.json:
                print(json.dumps(res, indent=1, sort_keys=True))
            else:
                print("%s: %d taught, %d history, %d waiting (heard)" % (
                    "OK sorted" if args.apply else "dry run, nothing changed", res["taught"], res["history"],
                    res["waiting"]))
                for k in ("taught", "history"):
                    for reason, n in sorted((res["reasons"].get(k) or {}).items(), key=lambda x: (-x[1], x[0])):
                        print("  %-7s %4d  %s" % (k, n, reason))
                by = {r["lid"]: r for r in items()}
                for k, what in (("leave", "leaves teaching"), ("join", "joins teaching")):
                    print("%d row(s): %s" % (len(res[k]), what))
                    for lid in res[k]:
                        print("  %s  [%s]" % (_one_line(by[lid]), teachable(by[lid])[1]))
                if not args.apply:
                    print("fleet learn sort --apply re-makes the cards; fleet learn curate L<n> --teach ... overrides a row")
        elif args.cmd == "entity":
            if args.action == "list":
                es = entities()
                if args.json:
                    print(json.dumps(list(es.values()), indent=1, sort_keys=True))
                else:
                    for k in sorted(es):
                        ed = es[k].get("edges") or {}
                        print("%-30s %-8s %s" % (k, es[k].get("type"), "; ".join(
                            "%s %s" % (t, ",".join(v)) for t, v in sorted(ed.items()) if v)))
                    print("%d entities" % len(es))
            else:
                for ln in les.tree_lines(args.root):
                    print(ln)
        elif args.cmd == "rebuild":
            try:
                res = rebuild()
            except _sources_mod().SourceFailed as e:
                raise Refused("%s; nothing changed" % e)
            if args.json:
                print(json.dumps(res, indent=1, sort_keys=True))
            else:
                c = res["counts"]
                print("OK rebuild: %d rows, %d cards, %d entities; kept %d review(s), %d seen; orphaned %d review(s),"
                      " %d seen; previous files in %s" % (c["rows"], c["cards"], c["entities"], c["reviews"],
                                                          c["seen"], c["orphanedReviews"], c["orphanedSeen"],
                                                          res["prev"]))
                i = res["ids"]
                print("OK ids: %d row(s) kept their lid, %d moved, %d new, %d gone; %d card(s) kept their cid, %d moved"
                      % (i["kept"], len(i["moved"]), len(i["new"]), len(i["gone"]), i["cardsKept"], i["cardsMoved"]))
        elif args.cmd == "sources":
            rows = _sources_mod().check(resolve=args.resolve)
            bad = [r for r in rows if not r[1]]
            for where, ok, note in rows:
                print("%s %s: %s" % ("OK" if ok else "FAIL", where, note))
            return 1 if bad else 0
        else:
            sys.stdout.write(_help())
            return 2
    except NotHuman as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 4
    except Refused as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1
    except OSError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.modules.setdefault("fleet_learn", sys.modules[__name__])  # helpers import fleet_learn: one module, one Refused
    if len(sys.argv) in (4, 5) and sys.argv[1] == "_capture-goal":
        sys.exit(_capture_goal_cli(sys.argv[2], sys.argv[3], float(sys.argv[4]) if len(sys.argv) == 5 else 0))
    sys.exit(main())
