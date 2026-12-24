#!/usr/bin/env python3
"""fleet watch: the WATCH desk engine (docs/design/four-desks.md 2.1, 3, 6).

  source poll -> normalize -> secret scrub -> dedupe -> filters -> route
  ask            -> decision_open (from WATCH, to DECIDE), held during quiet hours
  task-candidate -> one TASK-CANDIDATE message to DECIDE per run
  fyi            -> one FYI message to DECIDE per run
  claim refs     -> one STALE line per open call claim whose ref matched an event, one RECHECK line per call past
                    its recheckAfter, in one message to DECIDE per run (#63)
  score >= learn.minScore -> one LEARN-ITEM message to LEARN per run (origin as the event)

WATCH never addresses ROUTE: every delivery goes through _send(), which refuses ROUTE and the ROUTE desk name.

State, all under $FLEET_STATE/watch/ (this process writes nowhere else except through fleet_mesh deliver and
decision_open):
  events.jsonl   routed events, append-only, secret-scrubbed, quote-capped
  seen.db        dedupe keys (sqlite3), sha256 of each eid so no event text lands in the db, kept SEEN_DAYS days
  cursors.json   per source: cursor, source state (ETag...), nextPollAt, failStreak, backoff, paused
  health.json    per source: lastOk, lastError, failStreak, nextPollAt, rateRemaining
  stats.json     cumulative counts per kind and dropped per rule (fleet watch stats)
  held.jsonl     asks held during quiet hours, opened as one batch after
  watch.log      one line per run and per failure; counts and names only, never event text
  stale.jsonl    open calls whose claim ref matched an event (#63), once per (call, claim, ref, eid)
  recheck.jsonl  open calls past their recheckAfter (#63), once per (call, recheckAfter)

Verbs shared by the status pane and `fleet watch serve` (same function, same state):
  snapshot(state, now=None)      read-only, the contract shape
  poll_now(state, name)          cursors.json[name].nextPollAt = now
  pause(state, name), resume(state, name)   cursors.json[name].paused
  release_held(state, now=None)  held.jsonl -> one decision_open per held ask; returns the Q ids
  pane_key(state, key, selected) p poll_now, z pause, r resume, h release_held, a auto on/off (#142)

Python 3.9+ stdlib only.
"""
import argparse
import contextlib
import datetime
import fcntl
import fnmatch
import hashlib
import importlib.util
import json
import os
import random
import re
import select
import shutil
import sqlite3
import subprocess
import sys
import time

LIB = os.path.dirname(os.path.abspath(__file__))
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import fleet_watch_contract as C  # noqa: E402
import fleet_watch_creds as creds_mod  # noqa: E402
import fleet_watch_rate as rate  # noqa: E402
from fleet_kit_code import kit_fingerprint  # noqa: E402  (issue #315)
import fleet_desks_retired  # noqa: E402  (part of issue #505)
import fleet_auto  # noqa: E402  (issue #142: the WATCH/LEARN automation switch)
import fleet_watch_active  # noqa: E402  (issue #149: repos from the developer's activity)
import fleet_watch_repos  # noqa: E402  (issue #166: suggested vs accepted repos)


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(LIB, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mesh = _load("fleet_mesh")
stale = _load("fleet_stale")  # issue #63: open calls whose claim refs changed, or whose recheck time passed
_listen = None


def is_secret(text):
    global _listen
    if _listen is None:
        _listen = _load("fleet_listen")
    return _listen.is_secret(text)


WATCH_NAME = "WATCH"
LISTEN_NAME = "LISTEN"  # issue #230: events from the call source (origin "call") are LISTEN's, sent as LISTEN
ASK_ALLOW = ["pick", "own", "snooze", "refuse"]
ASK_OPTIONS = ["handle it", "not mine"]
RECENT_MAX = 50


# ---------------------------------------------------------------- time

def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def in_quiet(quiet, now, tz=None):
    """quiet = {"hours": "19:00-08:00"}; local time of `now` (tz overrides the local zone)."""
    if not isinstance(quiet, dict) or not quiet.get("hours"):
        return False
    a, b = quiet["hours"].split("-")
    loc = now.astimezone(tz) if tz else now.astimezone()
    m = loc.hour * 60 + loc.minute
    sa = int(a[:2]) * 60 + int(a[3:])
    sb = int(b[:2]) * 60 + int(b[3:])
    if sa == sb:
        return False
    return sa <= m < sb if sa < sb else (m >= sa or m < sb)


# ---------------------------------------------------------------- files

def paths(state):
    p = C.state_paths(state)
    w = p["dir"]
    p.update(stats=os.path.join(w, "stats.json"), held=os.path.join(w, "held.jsonl"),
             log=os.path.join(w, "watch.log"), lock=os.path.join(w, ".lock"))
    return p


def _ensure_dir(state):
    d = paths(state)["dir"]
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, obj):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def _append(path, lines):
    if not lines:
        return
    with open(path, "a") as f:
        for ln in lines:
            f.write(ln + "\n")


def _read_jsonl(path):
    out = []
    try:
        with open(path) as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    try:
                        out.append(json.loads(ln))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out


def _tail_jsonl(path, n, max_bytes=1 << 20):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]
    out = []
    for ln in lines[-(n + 1):]:
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln.decode("utf-8", "replace")))
            except ValueError:
                pass
    return out[-n:]


@contextlib.contextmanager
def _locked(state):
    _ensure_dir(state)
    with open(paths(state)["lock"], "a+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def wlog(state, msg, now=None):
    _ensure_dir(state)
    _append(paths(state)["log"], ["%s %s" % (iso(now or utcnow()), msg)])


def redact(text):
    """Error text from a source may carry a credential: a secret-looking string is replaced whole."""
    text = str(text or "")
    return "(redacted: looked like a secret)" if is_secret(text) else text[:300]



LIMIT_FYI_HOURS = 3  # issue #281: one rate-limit FYI per host per this many hours

def sweep_reason(msg):
    """Issue #261: a short reason for one prSweep host error, from a FIXED vocabulary. The raw text can name a
    repo owner (`owner/repo#1: ...`), an account (`gh auth token --user NAME`) or echo a token, so none of it is
    ever printed: only the class it falls in."""
    m = str(msg or "")
    low = m.lower()
    if "secondary rate limit" in low or "abuse detection" in low or "scraping github" in low:
        return "secondary-rate-limit"  # issue #281: before the HTTP code, which it also carries (a 403)
    code = re.search(r"\bHTTP (\d{3})\b", m)
    if code:
        return "http-%s" % code.group(1)
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "rate limit" in low:
        return "rate-limited"
    if (low.startswith("auth:") or "gh auth token" in low or "bad credentials" in low or "401" in low
            or "403" in low or "authenticat" in low or "gh auth login" in low):
        return "auth"
    if "refused a link" in low:
        return "refused-redirect"
    if "no pr host kind" in low or "no ticket kind" in low or "needs api" in low:
        return "bad-config"
    if re.search(r"\bno (login|uuid|username|user id)\b", low):
        return "no-identity"
    if "not found" in low or "404" in low or "could not resolve" in low:
        return "not-found"
    if re.search(r"urlerror|connection|network|unreachable|ssl", low):
        return "network"
    return "error"


def sweep_lines(ps):
    """Issue #261: the lines `fleet watch run` prints for one prSweep pass (`ps` = result["prSweep"]): one summary
    line, then one per failing host. A pass that did not run ("skipped", absent) prints nothing."""
    if isinstance(ps, dict) and ps.get("failedAt"):
        return ["pr-sweep %s failed: %s" % (ps["failedAt"], ps.get("reason") or "error")]
    if not isinstance(ps, dict) or "at" not in ps:
        return []
    out = ["pr-sweep %s hosts=%d prs=%d pending=%d sent=%d tickets=%d errors=%d file=%s"
           % (ps["at"], ps.get("hosts", 0), ps["prs"], ps["pending"], ps["sent"], ps["tickets"], ps["errors"],
              ps["file"])]
    if ps.get("babysit"):  # issue #355: PRs WATCH babysits itself (sent= counts the PR-SWEEP ones only)
        out[0] = out[0].replace(" tickets=", " babysit=%d tickets=" % ps["babysit"], 1)
    if ps.get("owned"):  # issue #277: PRs a live lane opened, left out of pending (kept off the fixed line above)
        out[0] = out[0].replace(" sent=", " owned=%d sent=" % ps["owned"], 1)
    for h in ps.get("failedHosts") or []:
        out.append("pr-sweep host %s failed: %s (%d error%s)"
                   % (h["host"], ",".join(h["reasons"]), h["count"], "" if h["count"] == 1 else "s"))
    for b in ps.get("backoff") or []:  # issue #281: skipped, no call made: the account is in a rate-limit backoff
        out.append("pr-sweep host %s backing off until %s (%s)" % (b["host"], b["untilHM"], b.get("reason")
                                                                     or "secondary-rate-limit"))
    return out


def _lane_holds(loop, desk):
    """True when LOOP (a pr-loops.json row) is held by a worker lane, not by the desk DESK, and isn't done."""
    return isinstance(loop, dict) and bool(loop.get("lane")) and loop["lane"] != desk and loop.get("state") != "done"


def babysits(ps):
    """Issue #355: prSweep.watchBabysits, default on. Only an explicit false brings back one lane per PR. With
    prSweep.lanes set (issue #496) every PR goes to a lane."""
    return not (isinstance(ps, dict) and (ps.get("watchBabysits") is False or "lanes" in ps))


def _failed_hosts(errors):
    """[(host, msg)] -> [{host, reasons, count}] in first-seen order; host names come from watch.json (one word)."""
    by = {}
    for h, m in errors:
        name = re.sub(r"\s+", "-", str(h or "?").strip()) or "?"
        e = by.setdefault(name, {"host": name, "reasons": [], "count": 0})
        e["count"] += 1
        r = sweep_reason(m)
        if r not in e["reasons"]:
            e["reasons"].append(r)
    return list(by.values())


# ---------------------------------------------------------------- seen.db

class Seen:
    """Dedupe keys. Stores sha256(eid) and the first-seen epoch; rows older than SEEN_DAYS are purged."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS seen (k TEXT PRIMARY KEY, at INTEGER NOT NULL)")
        self.db.execute("""CREATE TABLE IF NOT EXISTS push_observations (
            branch TEXT PRIMARY KEY, transition TEXT, ingress TEXT, at INTEGER,
            source_time TEXT, occurrence TEXT, matched INTEGER
        )""")

    @staticmethod
    def key(eid):
        return hashlib.sha256(eid.encode("utf-8")).hexdigest()

    def has(self, eid):
        return self.db.execute("SELECT 1 FROM seen WHERE k = ?", (self.key(eid),)).fetchone() is not None

    def add(self, eid, at):
        self.db.execute("INSERT OR IGNORE INTO seen (k, at) VALUES (?, ?)", (self.key(eid), int(at)))

    def match_push(self, ev, ingress, received, poll_interval):
        """Pair the opposite feed's last observation once, without hiding an intervening ref move."""
        if (ev.sourceKind, ev.type) == ("github", "push"):
            before, after = ev.fields.get("before"), ev.fields.get("head")
        elif (ev.sourceKind, ev.type) == ("bitbucket", "branch.pushed"):
            before, after = ev.fields.get("from"), ev.fields.get("to")
        else:
            return False
        branch = self.key(json.dumps([ev.sourceKind, ev.source, ev.ref]))
        transition = self.key(json.dumps([before, after])) if before and after and before != after else None
        occurrence = self.key(str(ev.fields["pushId"])) if ev.fields.get("pushId") else None
        previous = self.db.execute(
            "SELECT transition, ingress, source_time, occurrence, matched, at FROM push_observations WHERE branch = ?",
            (branch,)).fetchone()
        matched = False
        if transition and previous:
            old_transition, old_ingress, old_at, old_occurrence, paired, old_received = previous
            # Outside the next polling interval there is no evidence the feeds saw the same move.
            nearby = 0 <= received - old_received <= poll_interval
            if nearby and old_transition == transition and old_ingress != ingress and not paired:
                # The poll must describe a change that had already happened at webhook receipt.
                times = (parse_iso(ev.at), parse_iso(old_at))
                ordered = all(times) and (times[0] <= times[1] if ingress == "poll" else times[1] <= times[0])
                known_distinct = occurrence and old_occurrence and occurrence != old_occurrence
                matched = not known_distinct and (ev.sourceKind == "bitbucket" or ordered)
        self.db.execute("INSERT OR REPLACE INTO push_observations VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (branch, transition, ingress, int(received), ev.at, occurrence, matched))
        return matched

    def purge(self, now_epoch, days=C.SEEN_DAYS):
        cutoff = int(now_epoch - days * 86400)
        cur = self.db.execute("DELETE FROM seen WHERE at < ?", (cutoff,))
        self.db.execute("DELETE FROM push_observations WHERE at < ?", (cutoff,))
        return cur.rowcount

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM seen").fetchone()[0]

    def close(self):
        self.db.commit()
        self.db.close()


# ---------------------------------------------------------------- filters

def _as_list(v):
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def _type_match(pats, t):
    return any(fnmatch.fnmatchcase(t or "", p) for p in _as_list(pats))


def rule_label(f):
    body = f.get("drop") if "drop" in f else f.get("when")
    parts = []
    for k in sorted(body or {}):
        v = body[k]
        parts.append("%s=%s" % (k, ",".join(str(x) for x in _as_list(v))))
    return ("drop " if "drop" in f else "%s " % f.get("kind")) + " ".join(parts)


class Me:
    def __init__(self, cfg):
        me = cfg.get("me") or {}
        self.names = [n for n in me.get("names") or [] if n]
        self.ids = dict(me.get("ids") or {})

    def ids_for(self, ev):
        out = set(self.names)
        for k in (ev.source, ev.sourceKind):
            if self.ids.get(k):
                out.add(self.ids[k])
        return out

    def all(self):
        return set(self.names) | set(v for v in self.ids.values() if v)


def match_drop(d, ev, me):
    for k, v in d.items():
        if k == "actor":
            vals = _as_list(v)
            hit = ("me" in vals and ev.me) or (ev.actor in [x for x in vals if x != "me"])
            if not hit:
                return False
        elif k == "type":
            if not _type_match(v, ev.type):
                return False
        elif k == "actorMatches":
            if not re.search(v, ev.actor or ""):
                return False
    return True


def match_when(w, ev, me):
    for k, v in w.items():
        if k == "any":
            if not v:
                return False
        elif k == "tags":
            if not set(_as_list(v)) & set(ev.tags or []):
                return False
        elif k == "type":
            if not _type_match(v, ev.type):
                return False
        elif k == "branchOwner":
            owner = (ev.fields or {}).get("branchOwner")
            want = me.ids_for(ev) if v == "me" else set(_as_list(v))
            if owner not in want and not (v == "me" and "my-branch" in (ev.tags or [])):
                return False
        elif k == "actorMatches":
            if not re.search(v, ev.actor or ""):
                return False
        elif k == "source":
            if ev.source not in _as_list(v):
                return False
    return True


def classify(filters, ev, me):
    """First match wins. Returns (kind, label): kind is ask|task-candidate|fyi, or KIND_DROP with the rule label."""
    for f in filters or []:
        if "drop" in f:
            if match_drop(f["drop"], ev, me):
                return C.KIND_DROP, rule_label(f)
        elif "kind" in f and match_when(f.get("when") or {}, ev, me):
            return f["kind"], rule_label(f)
    return C.KIND_DROP, "no rule matched"


# ---------------------------------------------------------------- pipeline steps

def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


STR_FIELDS = ("eid", "source", "sourceKind", "at", "type", "ref", "url", "actor", "title", "quote")


def well_typed(ev):
    """A program or adapter may hand over wrong types (a numeric title); such an event is invalid, not a crash."""
    if any(not isinstance(getattr(ev, k), str) for k in STR_FIELDS):
        return False
    if not isinstance(ev.fields, dict) or not isinstance(ev.tags, list) or not isinstance(ev.me, bool):
        return False
    return bool(ev.eid and ev.type and ev.ref)


TEAMS_GROUP_CHAT_ID = re.compile(r"19:[A-Za-z0-9_-]{32,}@thread\.v2")


def has_secret(ev):
    """Checked on the full, uncapped event (a cap could cut a secret in half and hide it from the patterns)."""
    data = ev.to_dict()
    chat_id = data["fields"].get("chatId")
    if isinstance(chat_id, str) and TEAMS_GROUP_CHAT_ID.fullmatch(chat_id):
        # Ignore the mixed-case heuristic for this opaque ID. Credential signatures are case-insensitive.
        data["fields"]["chatId"] = chat_id.lower()
    return any(is_secret(s) for s in _strings(data))


def normalize(ev, src, settings, me, names=()):
    """Stamp source/sourceKind from the polled entry, except for a `webhook` entry: its events keep the source they
    belong to (e.g. source "oss", sourceKind github) when that names a configured source, so a delivery and the next
    catch-up poll of that source share eids, burst keys and attribution."""
    keep = (src["kind"] == "webhook" and ev.source in names and ev.sourceKind in C.SOURCES
            and ev.sourceKind != "webhook")
    if not keep:
        ev.source = src["name"]
        ev.sourceKind = src["kind"]
    ev.origin = "call" if ev.sourceKind == "call" else "outside"
    if not isinstance(ev.fields, dict):
        ev.fields = {}
    ev.tags = [str(t) for t in (ev.tags or []) if t]
    mine = me.ids_for(ev)
    ev.me = bool(ev.me) or (ev.actor in mine)
    text = " ".join([ev.title or "", ev.quote or ""])
    for n in me.all():
        if re.search(r"(?<![\w@])@%s(?![\w-])" % re.escape(n), text, re.I):
            if "mention" not in ev.tags:
                ev.tags.append("mention")
            break
    if len(ev.eid) > C.EID_MAX:
        ev.eid = "%s:h:%s" % (ev.sourceKind, hashlib.sha256(ev.eid.encode("utf-8")).hexdigest())
    return ev


def cap(ev, settings):
    ev.quote = C.cap_quote(ev.quote, settings["quoteChars"])
    ev.title = C.cap_quote(ev.title, 300)
    return ev


def ask_question(ev):
    q = '%s %s: %s %s "%s"' % (ev.source, ev.ref, ev.actor or "someone", ev.type, ev.quote or ev.title)
    if ev.url:
        q += " %s" % ev.url
    return q


def event_owners(ev):
    """Issue #821: the owner keys a TASK-CANDIDATE carries, from what the source already put in the event's fields:
    author (author, else branchOwner), assignee (assignees, else assignee) and reviewer (reviewers, else reviewer).
    Never the actor: the actor made the change (an approver, a merger), which says nothing about whose work it is."""
    f = ev.fields or {}
    pick = lambda *ks: next((f[k] for k in ks if f.get(k)), None)  # noqa: E731
    return {k: v for k, v in (("author", pick("author", "branchOwner")), ("assignee", pick("assignees", "assignee")),
                              ("reviewer", pick("reviewers", "reviewer"))) if v}


def sender_of(ev):
    """Issue #230: LISTEN owns the call source, so a call event goes out as LISTEN; every other event as WATCH."""
    return LISTEN_NAME if getattr(ev, "origin", None) == "call" or getattr(ev, "sourceKind", None) == "call" \
        else WATCH_NAME


def watch_meta(ev):
    m = {"sourceKind": ev.sourceKind, "source": ev.source, "ref": ev.ref, "eid": ev.eid}
    if re.match(r"^https?://", ev.url or ""):
        m["url"] = ev.url
    return m


# ---------------------------------------------------------------- delivery (never ROUTE)

class RouteRefused(RuntimeError):
    pass


def _forbidden():
    return set(C.NEVER_TO) | {mesh.orch_name()}


def _send(to, text, sender=WATCH_NAME):
    if to in _forbidden():
        raise RouteRefused("%s never addresses %s" % (sender, to))
    import fleet_owed  # part of issue #505: a wake for an old desk waits while desks-off.json is damaged
    return fleet_owed.send(mesh.deliver, sender, to, text)


def _open_decision(question, ev=None, options=None):
    desk = mesh.desk_name()
    if desk in _forbidden():
        raise RouteRefused("WATCH never addresses %s" % desk)
    sender = sender_of(ev) if ev is not None else WATCH_NAME
    args = {"from": sender, "question": question, "options": list(options or ASK_OPTIONS), "allow": ASK_ALLOW,
            "source": "listen" if sender == LISTEN_NAME else "watch"}
    if ev is not None:
        args["watch"] = watch_meta(ev)
    res = mesh.t_decision_open(args)
    m = re.match(r"opened (Q\d+)", res or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------- engine

class Engine:
    """One run over the configured sources. `sources` overrides the registry (kind -> Source class) for tests;
    `now` is a callable returning an aware datetime; `tz` sets the quiet-hours zone (default: local)."""

    def __init__(self, state, cfg, now=None, sources=None, tz=None, env=None, rng=None, sleep=None):
        self.state = state
        self.cfg = cfg
        self.now = now or utcnow
        self.overrides = sources or {}
        self.tz = tz
        self.env = env
        self.rng = rng or random.Random()
        self.sleep = sleep or time.sleep  # the rate gate's short waits (tests pass one that moves their clock)
        self.p = paths(state)
        self.me = Me(cfg)

    def reload(self, cfg):
        """Issue #247: swap in an edited watch.json between passes (the caller has validated it)."""
        self.cfg = cfg
        self.me = Me(cfg)

    # --- state helpers
    def _load_cursors(self):
        return _read_json(self.p["cursors"], {})

    def _stats(self):
        s = _read_json(self.p["stats"], {})
        for k in C.ROUTING_CLASSES:
            s.setdefault(k, 0)
        s.setdefault("dropped", {})
        s.setdefault("runs", 0)
        return s

    def _source_class(self, kind):
        return self.overrides.get(kind) or C.load_source(kind)

    def _src_cfg(self, src, settings):
        c = C.source_cfg_with_me(self.cfg, src)
        c.update({k: settings[k] for k in C.DEFAULTS})  # defaults < cfg.defaults < the entry (source_settings)
        return c

    def _delay_ok(self, settings, next_sec):
        return C.effective_wait(settings["pollSec"], next_sec)

    def _delay_fail(self, streak, retry_after):
        base = min(C.BACKOFF_CAP_SEC, C.POLL_FLOOR_SEC * (2 ** max(0, streak - 1)))
        base = base * (0.8 + 0.4 * self.rng.random())
        return C.effective_wait(min(C.BACKOFF_CAP_SEC, base), retry_after)

    # --- one run
    def run_once(self, force=False, only=None, scheduled=False):
        """scheduled=True is the `fleet watch run` loop (issue #230): a call source polls only while LISTEN
        automation is on, every other source only while WATCH's is on. An explicit run polls regardless."""
        errs = C.validate_config(self.cfg) + rate.config_errors(self.cfg)
        if errs:
            raise ValueError("watch.json invalid: " + "; ".join(errs))
        desk = mesh.desk_name()
        if desk in _forbidden():
            raise RouteRefused("the DECIDE desk name resolves to %s; WATCH never addresses ROUTE" % desk)
        with _locked(self.state):
            return self._run_locked(force, only, scheduled)

    def _run_locked(self, force, only, scheduled=False):
        now = self.now()
        now_s = iso(now)
        try:  # issue #505: this run can come before the first lane, and what it writes must not look like 0.x left it
            _load("fleet_roster").record_start(self.state)
            recorded = True
        except Exception as e:  # noqa: BLE001  the feeds still run
            recorded = False
            wlog(self.state, "pr sweep skipped: no record of the fleet's start: %s" % type(e).__name__)
        cursors = self._load_cursors()
        health = _read_json(self.p["health"], {})
        stats = self._stats()
        seen = Seen(self.p["seen"])
        purged = seen.purge(now.timestamp())
        filters = self.cfg.get("filters") or []
        min_score = (self.cfg.get("learn") or {}).get("minScore", 1)
        quiet_cfg = self.cfg.get("quiet") or {}
        quiet = in_quiet(quiet_cfg, now, self.tz)
        hold = quiet and quiet_cfg.get("decideHolds", True)
        result = {"at": now_s, "polled": [], "skipped": [], "failed": [], "deferred": [], "events": 0,
                  C.KIND_ASK: 0, C.KIND_TASK: 0, C.KIND_FYI: 0, C.LEARN_ITEM: 0, "held": 0, "dropped": {},
                  "purged": purged}
        routed, secret_sources, fail_notes = [], {}, []
        poll_state = {}
        gate = {"watch": fleet_auto.is_on("watch"), "listen": fleet_auto.is_on("listen")} if scheduled else None
        try:
            for src in self.cfg.get("sources") or []:
                name = src["name"]
                if only and name not in only:
                    continue
                if gate is not None and not gate["listen" if src.get("kind") == "call" else "watch"]:
                    result["skipped"].append(name)  # #230: the call source is LISTEN's, gated on LISTEN's switch
                    continue
                cur = cursors.setdefault(name, {})
                settings = C.source_settings(self.cfg, src)
                if cur.get("paused"):
                    result["skipped"].append(name)
                    continue
                nxt = parse_iso(cur.get("nextPollAt"))
                if not force and nxt and nxt > now:
                    result["skipped"].append(name)
                    continue
                prior = {key: cur[key] for key in ("cursor", "state") if key in cur}
                evs = self._poll_one(src, settings, cur, now, result, fail_notes)
                if evs is None:
                    continue
                result["polled"].append(name)
                poll_state[name] = prior
                batch = self._pipeline(evs, src, settings, seen, filters, min_score, now, result, secret_sources)
                routed.extend(batch)
            # Persist stale facts before marking their events seen so a restart can retry the fact check.
            pool = result.pop("_stale_pool", [])
            hits = []
            stale_saved = True
            if gate is None or gate["watch"]:
                try:
                    hits = self._record_stale(pool, now)
                except Exception as e:
                    stale_saved = False
                    for name, prior in poll_state.items():
                        cur = cursors[name]
                        for key in ("cursor", "state"):
                            cur.pop(key, None)
                        cur.update(prior)
                    wlog(self.state, "stale ledger write failed: %s" % type(e).__name__, now)
            # Persist events, then seen, then route (a crash after write but before route re-routes nothing,
            # because the eids are already seen: lost delivery beats a duplicate ask)
            retry_ids = {ev.eid for ev in pool} if not stale_saved else set()
            routed = [ev for ev in routed if ev.eid not in retry_ids]
            _append(self.p["events"], [ev.to_json() for ev in routed])
            for ev in routed:
                seen.add(ev.eid, now.timestamp())
            for eid in result.pop("_seen_extra", []):
                if eid not in retry_ids:
                    seen.add(eid, now.timestamp())
            result.pop("_batch_eids", None)
        finally:
            seen.close()
        self._route(routed, min_score, hold, result)
        if gate is None or gate["watch"]:  # #230: a scheduled pass with WATCH off runs only LISTEN's call source
            self._call_upkeep(now, result, hits)
            self._wake_pr_loops(pool, result)
            if not only or "prSweep" in only:
                if recorded:
                    self._pr_sweep(now, force, result)
                else:
                    result["prSweep"] = "failed"
        elif not only or "prSweep" in only:
            result["prSweep"] = "skipped"
        if not quiet:
            ids = release_held(self.state, now=now, _locked_already=True)
            if ids:
                result["released"] = ids
        for src_name, n in secret_sources.items():
            _send(mesh.desk_name(), "FYI WATCH: a secret appeared in %s; %d event(s) dropped, nothing stored"
                  % (src_name, n))
        for note in fail_notes:
            _send(mesh.desk_name(), note)
        # stats, cursors, health
        for k in C.KINDS + (C.LEARN_ITEM,):
            stats[k] += result[k]
        for rule, n in result["dropped"].items():
            stats["dropped"][rule] = stats["dropped"].get(rule, 0) + n
        stats["runs"] += 1
        stats["lastRun"] = now_s
        _write_json(self.p["stats"], stats)
        _write_json(self.p["cursors"], cursors)
        for src in self.cfg.get("sources") or []:
            cur = cursors.get(src["name"], {})
            h = health.get(src["name"], {})
            h.update(name=src["name"], kind=src["kind"], nextPollAt=cur.get("nextPollAt"),
                     failStreak=cur.get("failStreak", 0), paused=bool(cur.get("paused")))
            for k in ("lastOk", "lastError", "rateRemaining"):
                h.setdefault(k, None)
            health[src["name"]] = h
        for name, h in result.pop("_health", {}).items():
            health.setdefault(name, {}).update(h)
        _write_json(self.p["health"], health)
        wlog(self.state, "run polled=%s skipped=%s failed=%s ask=%d task=%d fyi=%d learn=%d held=%d dropped=%s"
             % (",".join(result["polled"]) or "-", ",".join(result["skipped"]) or "-",
                ",".join(result["failed"]) or "-", result[C.KIND_ASK], result[C.KIND_TASK], result[C.KIND_FYI],
                result[C.LEARN_ITEM], result["held"], json.dumps(result["dropped"], sort_keys=True))
             + (" deferred=%s" % ",".join(result["deferred"]) if result["deferred"] else ""), now)
        return result

    def _poll_one(self, src, settings, cur, now, result, fail_notes):
        name = src["name"]
        hs = result.setdefault("_health", {}).setdefault(name, {})
        bucket = rate.TokenBucket.from_dict(rate.rate_per_min(self.cfg, src, C.RATE_PER_MIN), cur.get("bucket"))
        wait = bucket.wait_for(now.timestamp())
        if wait > rate.RATE_MAX_WAIT_SEC:  # the bucket cannot pay for even the first request: defer, call nothing
            cur["bucket"] = bucket.to_dict()
            return self._deferred(src, cur, now, wait, result)
        gate = rate.Gate(bucket, lambda: self.now().timestamp(), self.sleep)
        try:
            creds = creds_mod.resolve_auth(src.get("auth"), self.env)
        except creds_mod.Refused as e:
            return self._failed(src, cur, now, "credential: %s" % e, None, result, fail_notes, hs)
        try:
            cls = self._source_class(src["kind"])
            inst = cls(self._src_cfg(src, settings), creds, json.loads(json.dumps(cur.get("state") or {})))
            with rate.gated(gate):
                evs, new_cursor, next_sec = inst.poll(cur.get("cursor"))
        except rate.RateDeferred as e:
            return self._deferred(src, cur, now, e.wait, result)
        except C.SourceError as e:
            return self._failed(src, cur, now, str(e), e.retry_after, result, fail_notes, hs, inst_health(locals()))
        except (ImportError, KeyError) as e:
            return self._failed(src, cur, now, "no adapter for kind %s: %s" % (src["kind"], e), None, result,
                                fail_notes, hs)
        except Exception as e:  # an adapter crash is a failure, never a dead engine
            return self._failed(src, cur, now, "%s: %s" % (type(e).__name__, e), None, result, fail_notes, hs,
                                inst_health(locals()))
        finally:
            creds = None  # noqa: F841 (drop the only reference to the resolved values)
            cur["bucket"] = bucket.to_dict()
            if gate.calls or gate.waited:
                hs["rate"] = {"calls": gate.calls, "waitedSec": round(gate.waited, 3), "perMin": bucket.per_min}
            if locals().get("inst") is not None:
                self._keep_state(src, cur, inst.state, now, hs)
        cur["cursor"] = new_cursor
        cur["failStreak"] = 0
        cur.pop("notified", None)
        cur["lastOk"] = iso(now)
        cur["nextPollAt"] = iso(now + datetime.timedelta(seconds=self._delay_ok(settings, next_sec)))
        h = {}
        try:
            h = inst.health() or {}
        except Exception:
            pass
        rem = h.get("rateRemaining")
        hs.update(lastOk=iso(now), lastError=None, rateRemaining=rem if rem is not None else gate.remaining)
        return list(evs or [])[: settings["maxEventsPerPoll"]]

    def _deferred(self, src, cur, now, wait, result):
        """Rate-limited, not failed: cursor and failStreak stay, the next poll waits for the bucket (and the floor)."""
        delay = max(C.POLL_FLOOR_SEC, int(wait + 0.999))
        cur["nextPollAt"] = iso(now + datetime.timedelta(seconds=delay))
        result["deferred"].append(src["name"])
        wlog(self.state, "deferred %s: rate limit, next poll in %ds" % (src["name"], delay), now)
        return None

    def _keep_state(self, src, cur, st, now, hs):
        """Persist Source.state (ETag, item memory) into cursors.json[name].state, restored at construction.
        A state that is not JSON, or holds a secret-looking string, is not saved (the previous one stays)."""
        try:
            text = json.dumps(st if st is not None else {}, sort_keys=True)
        except (TypeError, ValueError):
            hs["stateRefused"] = "state not JSON-serializable; kept the previous state"
            wlog(self.state, "state %s: %s" % (src["name"], hs["stateRefused"]), now)
            return
        if is_secret(text):
            hs["stateRefused"] = "state held a secret-looking string; not saved (kept the previous state)"
            wlog(self.state, "state %s: %s" % (src["name"], hs["stateRefused"]), now)
            return
        hs["stateRefused"] = None
        cur["state"] = json.loads(text)

    def _failed(self, src, cur, now, msg, retry_after, result, fail_notes, hs, src_health=None):
        name = src["name"]
        msg = redact(msg)
        streak = int(cur.get("failStreak", 0)) + 1
        cur["failStreak"] = streak
        cur["nextPollAt"] = iso(now + datetime.timedelta(seconds=self._delay_fail(streak, retry_after)))
        hs.update(lastError=msg)
        if src_health and src_health.get("rateRemaining") is not None:
            hs["rateRemaining"] = src_health["rateRemaining"]
        result["failed"].append(name)
        wlog(self.state, "fail %s streak=%d next=%s: %s" % (name, streak, cur["nextPollAt"], msg), now)
        if streak >= C.FAIL_STREAK_NOTIFY and not cur.get("notified"):
            cur["notified"] = True
            fail_notes.append("FYI WATCH: source %s failed %d times in a row (%s); quiet until it recovers"
                              % (name, streak, msg))
        return None

    def _pipeline(self, evs, src, settings, seen, filters, min_score, now, result, secret_sources):
        dropped = result["dropped"]
        extra = result.setdefault("_seen_extra", [])
        batch_eids = result.setdefault("_batch_eids", set())
        ingress = "hook" if src["kind"] == "webhook" else "poll"
        bursts = {}
        out = []
        sources = {s.get("name"): s for s in self.cfg.get("sources") or []}
        poll_intervals = {name: C.source_settings(self.cfg, entry)["pollSec"] for name, entry in sources.items()}

        def drop(rule):
            dropped[rule] = dropped.get(rule, 0) + 1

        for ev in evs:
            if not isinstance(ev, C.Event):
                try:  # an Event from another copy of the contract module, or a plain dict
                    ev = C.Event.from_dict(ev.to_dict() if hasattr(ev, "to_dict") else dict(ev))
                except (TypeError, ValueError):
                    drop("invalid")
                    continue
            if not well_typed(ev):
                drop("invalid")
                continue
            try:
                ev = normalize(ev, src, settings, self.me, sources)
                secret = has_secret(ev)
            except Exception:  # never let one odd event end the run
                drop("invalid")
                continue
            if secret:
                if ev.eid in batch_eids or seen.has(ev.eid):
                    drop("duplicate")  # already noted once; no second note
                    continue
                drop("secret")
                secret_sources[src["name"]] = secret_sources.get(src["name"], 0) + 1
                extra.append(ev.eid)
                batch_eids.add(ev.eid)
                continue
            ev = cap(ev, settings)
            if ev.eid in batch_eids or seen.has(ev.eid):
                drop("duplicate")
                continue
            batch_eids.add(ev.eid)
            if seen.match_push(ev, ingress, now.timestamp(), poll_intervals.get(ev.source, settings["pollSec"])):
                drop("duplicate")
                extra.append(ev.eid)
                continue
            result.setdefault("_stale_pool", []).append(ev)  # #63: filter drops still count as a changed ref
            kind, label = classify(filters, ev, self.me)
            if kind == C.KIND_DROP:
                drop(label)
                extra.append(ev.eid)
                continue
            at = parse_iso(ev.at) or now
            bk = ev.burst_key() + (kind,)  # only same-kind events collapse: a mention never folds into an fyi
            first = bursts.get(bk)
            if first is not None and abs((at - first[1]).total_seconds()) <= settings["batchSec"]:
                first[0].count += 1
                drop("burst collapsed")
                extra.append(ev.eid)
                continue
            ev.kind = kind
            ev.to = C.DECIDE
            ev.score = C.score_for(kind, ev.type)
            ev.secretDropped = False
            errs = C.validate_event(ev.to_dict(), settings["quoteChars"])
            if errs:
                drop("invalid")
                extra.append(ev.eid)
                continue
            bursts[bk] = (ev, at)
            out.append(ev)
        return out

    def _record_stale(self, pool, now):
        if not pool:
            return []
        ledger = os.path.join(self.p["dir"], "stale.jsonl")
        return mesh._with_decisions(
            lambda rows: stale.new_stale(ledger, stale.match(rows, pool, now), now, notice_pending=True),
            write=False)

    def _call_upkeep(self, now, result, hits):
        errors = []
        for task, run in (("stale notice recovery", lambda: self._stale([], now, result, hits=hits)),
                          ("held rechecks", lambda: self._held(now)),
                          ("decision recovery", mesh.retry_pending_decision_deliveries),
                          ("owed messages", self._owed),
                          ("calendar hold wake", lambda: self._held_back(now))):
            try:
                run()
            except Exception as e:
                errors.append("%s failed: %s" % (task, type(e).__name__))
        if errors:
            result["upkeepErrors"] = errors
            for message in errors:
                wlog(self.state, message, now)

    def _held_back(self, now):
        """Issue #633: once a busy block no longer holds calls, wake DECIDE once to redraw them."""
        import fleet_decide_hold
        line = fleet_decide_hold.wake_after_block(now, _send)
        if line:
            wlog(self.state, line, now)

    def _owed(self):
        """Part of issue #505: messages that waited for a damaged desks-off.json."""
        import fleet_owed
        for line in fleet_owed.flush():
            wlog(self.state, line, utcnow())

    def _stale(self, pool, now, result, hits=None):
        """Send pending STALE notices and check the TTL of open calls."""
        if hits is None:
            hits = self._record_stale(pool, now)
        calls = [row for row in mesh.decisions() if stale.is_open(row)]
        ledger = os.path.join(self.p["dir"], "recheck.jsonl")
        again = stale.recheck_again(stale.ledger_paths(self.state)["pinged"], now)  # what intake left out earlier
        send, notes, refreshed = [], {}, 0
        for c in stale.recheck_unflagged(ledger, stale.recheck_due(calls, now), again):
            try:  # issue #280: a call pinned to a PR whose head and state did not move is refreshed, not sent
                verdict, info = stale.check_pinned(c)
                if verdict == "unchanged" and self._refresh_pinned(c, now):
                    refreshed += 1
                    continue
            except Exception as e:  # noqa: BLE001  any failure falls back to today's RECHECK line
                verdict, info = "failed", type(e).__name__
            if verdict == "moved":
                notes[c["id"]] = "moved: " + info
            elif verdict == "failed":
                notes[c["id"]] = "subject check failed: " + redact(info)
            send.append(c)
        due = stale.new_recheck(ledger, send, now, notes, notice_pending=True, again=again)
        pending = os.path.join(self.p["dir"], "stale.jsonl")
        batches = []
        for path, key in ((pending, stale.stale_key), (ledger, stale.notice_key)):
            receipts = path.removesuffix(".jsonl") + "-notified.jsonl"
            notified = {row["key"] for row in stale.read_jsonl(receipts) if isinstance(row.get("key"), str)}
            notices = {key(row): row["line"] for row in stale.read_jsonl(path)
                       if row.get("noticePending") and isinstance(row.get("line"), str) and key(row) not in notified}
            batches.append((receipts, notices))
        lines = [line for _, notices in batches for line in notices.values()]
        result["stale"], result["recheck"] = len(hits), len(due)
        if refreshed:
            result["recheckRefreshed"] = refreshed
        if lines:
            _send(mesh.desk_name(), "\n".join(lines))
            for receipts, notices in batches:
                stale.append_jsonl(receipts, [{"key": key} for key in notices])

    def _held(self, now):
        """Issue #1073: check the calls of parked askers without them; only a change reopens one."""
        import fleet_decisions
        for line in fleet_decisions.ask_held(self._refresh_pinned, now):
            wlog(self.state, line, now)

    def _refresh_pinned(self, call, now):
        """Issue #280: the pinned PR of due CALL is unchanged: restart its clock (refreshedAt, subject.pinnedAt, a
        passed recheckAfter dropped) under the decisions lock and log one WATCH line; nothing goes to DECIDE. False
        (send the RECHECK) when the row changed since it was read or is still due afterwards."""
        cid, was, at = call["id"], stale.due_iso(call), stale.iso(now)
        ref = (call.get("subject") or {}).get("ref")

        def fn(r):
            subj = r.get("subject")
            if (r.get("status") != "open" or stale.due_iso(r) != was or not isinstance(subj, dict)
                    or subj.get("ref") != ref or mesh.decision_version(r) != mesh.decision_version(call)):
                raise ValueError("changed")
            if stale.current_fact_changes(r):
                raise ValueError("claims changed")
            stale.record_refresh(r, at, WATCH_NAME)
            r.pop("recheckAfter", None)
            subj["pinnedAt"] = at
        try:
            row = mesh.update_decision(cid, fn)
        except ValueError:
            return False
        nxt = stale.due_at(row)
        if not nxt or nxt <= now:
            return False
        wlog(self.state, "recheck %s: subject %s unchanged (%s), refreshed; next due %s" % (
            cid, ref, mesh.subject_text(row.get("subject")), stale.iso(nxt)), now)
        return True

    def _wake_pr_loops(self, pool, result):
        """Issue #115: an event on a PR that has a registered loop (ref = its key, a push to its branch, or its url)
        also wakes the loop lane, once per loop per run, through _send (mesh.deliver reopens a parked lane). Uses the
        whole deduped pool, so a comment the filters drop still wakes the loop. Best effort: DECIDE routing above is
        unchanged and nothing here can fail the run."""
        try:
            prl = _load("fleet_pr_loop")
            woke = {}
            for ev in pool:
                for key in prl.loops_for_event(ev.ref, ev.url):
                    woke.setdefault(key, ev)
            loops = prl.load_registry()["loops"]
            n = 0
            for key, ev in sorted(woke.items()):
                lane = loops[key]["lane"]
                try:
                    _send(lane, "PR-LOOP WAKE %s (%s by %s, %s): refresh the snapshot and run one loop pass "
                                "(fleet pr-loop eval / update)." % (key, ev.type, ev.actor or "?", ev.eid))
                    n += 1
                except Exception as e:  # noqa: BLE001  one lane's failure never stops the others or the run
                    wlog(self.state, "pr-loop wake %s failed: %s" % (lane, type(e).__name__))
            if n:
                result["prLoopWakes"] = n
        except Exception as e:  # noqa: BLE001
            wlog(self.state, "pr-loop wake skipped: %s" % type(e).__name__)

    def _pr_sweep(self, now, force, result):
        """Issue #206: WATCH's own-work sweep. When watch.json has a prSweep block and it is due (everyMin, default
        15), run `fleet pr-loop discover` over its hosts: each PR that newly waits on us (a new key, or a new next
        action or head) goes to DECIDE in ONE `PR-SWEEP` line with the snapshot file, which DECIDE's intake forwards
        to ROUTE, which runs `fleet pr-loop sweep <file>`; each newly assigned ticket goes to DECIDE as one
        TASK-CANDIDATE line (a call for the human). Read-only on every host; a host failure is one FYI per error
        text. Nothing here can fail the run."""
        ps = self.cfg.get("prSweep")
        if not isinstance(ps, dict):
            return
        path = os.path.join(self.p["dir"], "pr-sweep.json")
        st = _read_json(path, {})
        if not isinstance(st, dict):
            st = {}
        nxt = parse_iso(st.get("nextAt"))
        if not force and nxt and nxt > now:
            result["prSweep"] = "skipped"
            return
        try:
            prl = _load("fleet_pr_loop")
            r = prl.discover(ps, env=self.env)
        except Exception as e:  # noqa: BLE001
            wlog(self.state, "pr sweep failed: %s" % type(e).__name__)
            result["prSweep"] = "failed"
            result["prSweepFailure"] = {"failedAt": iso(now), "reason": type(e).__name__}
            return
        try:  # issue #369: refresh the merged-PR ranking when due (prSweep.rankEveryHours), after the sweep so a
            # limit the sweep hit is in the #281 ledger first; a new ranking re-runs the repo call (no network)
            rk = _load("fleet_pr_repos_rank")
            line = rk.refresh_if_due(ps, self.state, env=self.env, now=now)
            if line:
                wlog(self.state, line)
                result["prSweepRank"] = line
                if line.startswith(rk.SAVED):
                    r["repoAsk"] = _load("fleet_pr_repos").reconcile(self.state, ps, r.get("seen") or [])
        except Exception as e:  # noqa: BLE001  the ranking never stops the sweep
            wlog(self.state, "repos rank failed: %s" % type(e).__name__)
        every = ps.get("everyMin") if isinstance(ps.get("everyMin"), int) and ps["everyMin"] > 0 else 15
        sent = st.get("sent") if isinstance(st.get("sent"), dict) else {}
        tickets = st.get("tickets") if isinstance(st.get("tickets"), dict) else {}
        errs = st.get("errors") if isinstance(st.get("errors"), dict) else {}
        fresh = []
        live = {}
        for ev in r["pending"]:
            fp = prl.pending_mark(ev)
            live[ev["key"]] = fp
            if sent.get(ev["key"]) != fp:
                fresh.append(ev)
        desk = mesh.desk_name()
        # Issue #355: with prSweep.watchBabysits on (the default), WATCH moves the cheap PRs along itself: they go to
        # its own inbox as one PR-BABYSIT line; only heavy PRs (code work) and PRs a worker lane already holds go to
        # DECIDE as PR-SWEEP, with a snapshot file of just those, so ROUTE's `fleet pr-loop sweep` starts lanes only
        # for them. Off: every pending PR in one PR-SWEEP line, one lane per PR, as before.
        # A retired WATCH can't babysit, and no other desk may (part of issue #505): then every PR goes out as with Off.
        # Whether WATCH is gone is read only when there is news, or old news it may have taken; a roster or
        # desks-off.json that can't be read means "can't tell", which babysits nothing and never fails the pass.
        held = [ev for ev in r["pending"] if ev not in fresh]
        gone = None
        if fresh or (held and not st.get("watchGoneAt")):
            try:
                fleet_desks_retired.check()
                gone = bool(fleet_desks_retired.successor(WATCH_NAME))
            except Exception as e:  # noqa: BLE001
                wlog(self.state, "pr sweep: can't tell whether WATCH is retired: %s" % type(e).__name__)
        if gone is False:
            st.pop("watchGoneAt", None)
        elif gone and not st.get("watchGoneAt"):
            # The PRs an earlier pass sent to WATCH would stay marked as handled, so once WATCH is gone they are news
            # again, except those a worker lane holds
            loops = prl._read()["loops"]
            fresh += [ev for ev in held if not _lane_holds(loops.get(ev["key"]), prl.DESK)]
            st["watchGoneAt"] = iso(now)
        sits = babysits(ps) and gone is False
        cheap, lanes = (prl.split_pending(fresh) if sits else ([], fresh))

        def keys_of(evs):
            return " ".join("%s(as=%s,host=%s)" % (ev["key"], ev["as"], ev.get("host") or "github") for ev in evs)
        if lanes:
            f = r["file"] if not cheap else prl.write_subset(r["file"], [ev["key"] for ev in lanes], "lanes")
            _send(desk, prl.pending_report(lanes, f))
        if cheap:
            _send(WATCH_NAME, "PR-BABYSIT %d pending: %s file=%s -> run `fleet pr-loop babysit %s`" % (
                len(cheap), keys_of(cheap), r["file"], r["file"]))
        new_t = [t for t in r["tickets"] if t["ref"] not in tickets]
        if new_t:
            hosts = _load("fleet_pr_hosts")
            _send(desk, "\n".join(hosts.task_candidate(t) for t in new_t))
        # Issue #281: DECIDE gets the host and a fixed error class, never the host's raw text (it can carry an owner,
        # an account or GitHub's whole terms-of-service paragraph). A rate limit says until when we back off, at most
        # once per host per LIMIT_FYI_HOURS (a short Retry-After would otherwise be news every pass); any other class
        # once a day per host.
        hosts_mod = _load("fleet_pr_hosts")
        lim = {}
        for x in r.get("limited") or []:
            lim.setdefault(x["host"], x)
        for h, x in lim.items():
            k = hashlib.sha256(("%s|limit" % h).encode()).hexdigest()[:16]
            last = parse_iso(errs.get(k))
            if not last or now - last >= datetime.timedelta(hours=LIMIT_FYI_HOURS):
                _send(desk, "FYI WATCH: pr sweep host %s: %s"
                      % (h, hosts_mod.limit_text(x["until"], x.get("kind") or "secondary")))
                errs[k] = iso(now)
        for h, m in r["errors"]:
            if h in lim:
                continue
            reason = sweep_reason(m)
            k = hashlib.sha256(("%s|%s" % (h, reason)).encode()).hexdigest()[:16]
            last = parse_iso(errs.get(k))
            if not last or now - last >= datetime.timedelta(hours=24):
                _send(desk, "FYI WATCH: pr sweep host %s failed: %s" % (h, reason))
                errs[k] = iso(now)
        if r["errors"] or r.get("backoff"):
            # a host that failed or was skipped this pass keeps what DECIDE already has, so its PRs are not news again
            # when it comes back
            seen = {ev["key"] for ev in r["evals"]}
            for k, fp in sent.items():
                if k not in seen:
                    live.setdefault(k, fp)
        st.update({"nextAt": iso(now + datetime.timedelta(minutes=every)), "lastAt": iso(now), "file": r["file"],
                   "sent": live, "tickets": dict(tickets, **{t["ref"]: iso(now) for t in new_t}), "errors": errs})
        _write_json(path, st)
        result["prSweep"] = {"prs": len(r["evals"]), "pending": len(r["pending"]), "sent": len(fresh) - len(cheap),
                             "babysit": len(cheap),
                             "owned": len(r.get("owned") or []),
                             "tickets": len(new_t), "errors": len(r["errors"]), "file": r["file"], "at": iso(now),
                             "hosts": sum(1 for h in ps.get("hosts") or [] if isinstance(h, dict)),
                             "failedHosts": _failed_hosts(r["errors"]),
                             "backoff": [{"host": re.sub(r"\s+", "-", str(b["host"])), "untilHM": hosts_mod.hhmm(b["until"]),
                                          "reason": "secondary-rate-limit" if b.get("kind", "secondary") == "secondary"
                                          else "rate-limited"}
                                         for b in r.get("backoff") or []]}
        for line in sweep_lines(result["prSweep"]):
            wlog(self.state, line, now)

    def _route(self, routed, min_score, hold, result):
        desk = mesh.desk_name()
        tasks, fyis, learn = {}, {}, {}  # by sender (#230: call events go out as LISTEN)
        for ev in routed:
            who = sender_of(ev)
            result[ev.kind] += 1
            if ev.kind == C.KIND_ASK:
                if hold:
                    _append(self.p["held"], [json.dumps({"question": ask_question(ev), "watch": watch_meta(ev)},
                                                        sort_keys=True)])
                    result["held"] += 1
                else:
                    _open_decision(ask_question(ev), ev)
            elif ev.kind == C.KIND_TASK:
                tasks.setdefault(who, []).append(C.task_candidate_line(ev.eid, ev.ref, ev.quote or ev.title, ev.url,
                                                                       owners=event_owners(ev)))
            else:
                fyis.setdefault(who, []).append(ev.eid)
            if ev.is_learn_item(min_score):
                learn.setdefault(who, []).append("LEARN-ITEM %s" % ev.eid)
        result["events"] = len(routed)
        result[C.LEARN_ITEM] = sum(len(v) for v in learn.values())
        for who, lines in tasks.items():
            _send(desk, "\n".join(lines), who)
        for who, eids in fyis.items():
            _send(desk, "FYI %d events: %s" % (len(eids), " ".join(eids)), who)
        if learn and not fleet_auto.is_on("learn"):
            # LEARN automation is off (#142): skip the wake only. Nothing is lost, because `fleet learn sync` reads
            # these items from watch/events.jsonl (fleet_learn._sync_watch), which _run_once already wrote.
            wlog(self.state, "learn-item hand-off skipped: LEARN %s (%d item(s) stay in events.jsonl for `fleet learn sync`)"
                 % (fleet_auto.state("learn")["text"], result[C.LEARN_ITEM]))
        elif learn and not os.environ.get("FLEET_LEARN") and fleet_desks_retired.successor(C.LEARN):
            # A retired LEARN's messages go to DECIDE, which has these events already. `fleet learn sync` reads the file.
            wlog(self.state, "learn-item hand-off skipped: LEARN is retired (%d item(s) stay in events.jsonl for `fleet "
                 "learn sync`)" % result[C.LEARN_ITEM])
        elif learn:
            for who, lines in learn.items():
                _send(C.LEARN if not os.environ.get("FLEET_LEARN") else os.environ["FLEET_LEARN"], "\n".join(lines), who)


def inst_health(loc):
    inst = loc.get("inst")
    if inst is None:
        return None
    try:
        return inst.health()
    except Exception:
        return None


# ---------------------------------------------------------------- verbs (pane and serve)

def _config_path(state):
    """watch.json; with none, the shared $FLEET_STATE/sources.json that LEARN reads too (Q702)."""
    p = C.state_paths(state)["config"]
    shared = os.path.join(state, "sources.json")
    return shared if not os.path.exists(p) and os.path.exists(shared) else p


def _cfg_or_empty(state):
    try:
        return C.load_config(_config_path(state))
    except (OSError, ValueError):
        return {}


def _source_names(state):
    return [s.get("name") for s in _cfg_or_empty(state).get("sources") or [] if isinstance(s, dict)]


def _edit_cursor(state, name, fn):
    names = _source_names(state)
    if name not in names:
        raise KeyError("no source named %r" % name)
    with _locked(state):
        p = paths(state)["cursors"]
        cur = _read_json(p, {})
        fn(cur.setdefault(name, {}))
        _write_json(p, cur)


def poll_now(state, name, now=None):
    _edit_cursor(state, name, lambda c: c.update(nextPollAt=iso(now or utcnow())))
    return "%s polls on the next run" % name


def pause(state, name):
    _edit_cursor(state, name, lambda c: c.update(paused=True))
    return "%s paused" % name


def resume(state, name):
    _edit_cursor(state, name, lambda c: c.update(paused=False))
    return "%s resumed" % name


def release_held(state, now=None, _locked_already=False):
    """Open every held ask as its own decision (each with its `watch` object), in order. Returns the list of
    Q ids opened ([] when nothing is held)."""
    ctx = contextlib.nullcontext() if _locked_already else _locked(state)
    with ctx:
        p = paths(state)["held"]
        held = _read_jsonl(p)
        if not held:
            return []
        desk = mesh.desk_name()
        if desk in _forbidden():
            raise RouteRefused("WATCH never addresses %s" % desk)
        # claim the file first: a crash mid-way loses the rest rather than opening asks twice
        os.replace(p, p + ".releasing")
        ids = []
        for h in held:
            sender = LISTEN_NAME if (h.get("watch") or {}).get("sourceKind") == "call" else WATCH_NAME  # #230
            args = {"from": sender, "question": "(held for quiet hours) " + h["question"],
                    "options": ASK_OPTIONS, "allow": ASK_ALLOW, "source": "listen" if sender == LISTEN_NAME else "watch"}
            if h.get("watch"):
                args["watch"] = h["watch"]
            m = re.match(r"opened (Q\d+)", mesh.t_decision_open(args) or "")
            if m:
                ids.append(m.group(1))
        os.remove(p + ".releasing")
        return ids


PANE_KEYS = {"p": "poll_now", "z": "pause", "r": "resume", "h": "release_held"}


def pane_key(state, key, selected):
    if key == "p" and selected:
        return poll_now(state, selected)
    if key == "z" and selected:
        return pause(state, selected)
    if key == "r" and selected:
        return resume(state, selected)
    if key == "a":
        now_on = fleet_auto.is_on("watch")
        st = fleet_auto.set_auto("watch", not now_on, by=os.environ.get("FLEET_NAME") or "human")[0]
        return "WATCH %s" % st["text"]
    if key == "h":
        ids = release_held(state)
        return "released %d held asks: %s" % (len(ids), " ".join(ids)) if ids else "nothing held"
    return ""


def snapshot(state, now=None):
    now = now or utcnow()
    p = paths(state)
    cfg = _cfg_or_empty(state)
    snap = C.empty_snapshot(iso(now))
    snap["quiet"] = in_quiet(cfg.get("quiet"), now)
    snap["held"] = len(_read_jsonl(p["held"]))
    health = _read_json(p["health"], {})
    cursors = _read_json(p["cursors"], {})
    for s in cfg.get("sources") or []:
        if not isinstance(s, dict) or not s.get("name"):
            continue
        h = health.get(s["name"], {})
        c = cursors.get(s["name"], {})
        snap["sources"].append({"name": s["name"], "kind": s.get("kind"), "lastOk": h.get("lastOk"),
                                "lastError": h.get("lastError"), "failStreak": c.get("failStreak", 0),
                                "nextPollAt": c.get("nextPollAt"), "rateRemaining": h.get("rateRemaining"),
                                "paused": bool(c.get("paused")), "stateRefused": h.get("stateRefused")})
    st = _read_json(p["stats"], {})
    for k in C.ROUTING_CLASSES:
        snap["counts"][k] = int(st.get(k, 0))
    snap["counts"]["dropped"] = dict(st.get("dropped") or {})
    snap["recent"] = [e for e in _tail_jsonl(p["events"], RECENT_MAX) if not C.validate_event(e)]
    snap["auto"] = fleet_auto.state("watch")  # #142: the scheduled-automation switch
    return snap


# ---------------------------------------------------------------- terminal status pane

def _one(s):
    return " ".join(str(s if s is not None else "").split())


def _fit(s, w):
    s = str(s)
    return s if len(s) <= w else s[: max(0, w - 3)] + "..."


def render(snap, selected=None, width=100, msg=""):
    c = snap["counts"]
    out = ["WATCH  %s%s  ask %d  task %d  fyi %d  learn %d  held %d" % (
        snap["at"], "  QUIET" if snap["quiet"] else "", c[C.KIND_ASK], c[C.KIND_TASK], c[C.KIND_FYI],
        c[C.LEARN_ITEM], snap["held"])]
    out.append("")
    out.append("  %-18s %-9s %-21s %-21s %-6s %s" % ("source", "kind", "last ok", "next poll", "fails", "error"))
    for s in snap["sources"]:
        mark = ">" if s["name"] == selected else " "
        err = s["lastError"] or ""
        if s.get("paused"):
            err = "PAUSED " + err
        line = "%s %-18s %-9s %-21s %-21s %-6s %s" % (
            mark, _fit(_one(s["name"]), 18), _fit(_one(s["kind"]), 9), s["lastOk"] or "-", s["nextPollAt"] or "-",
            s["failStreak"], _one(err))
        out.append(_fit(line, width))
    if c["dropped"]:
        out.append("")
        out.append("  dropped: " + ", ".join("%s %d" % (k, v) for k, v in sorted(c["dropped"].items())))
    out.append("")
    out.append("  recent:")
    for e in snap["recent"][-10:]:
        out.append(_fit("  %-14s %-14s %-14s %s \"%s\"" % (e["kind"], _one(e["source"]), _one(e["ref"]), _one(e["type"]),
                                                           _one(e.get("quote") or e.get("title"))), width))
    if snap.get("auto"):
        out.append("")
        out.append("  WATCH %s" % snap["auto"]["text"])
    out.append("")
    out.append("  j/k select  p poll now  z pause  r resume  h release held  a auto on/off  q quit" + ("   " + msg if msg else ""))
    return "\n".join(out)


def status_pane(state, interval=5.0):
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    sel_i, msg = 0, ""
    try:
        tty.setcbreak(fd)
        while True:
            snap = snapshot(state)
            names = [s["name"] for s in snap["sources"]]
            sel = names[sel_i % len(names)] if names else None
            w = shutil.get_terminal_size((100, 30)).columns
            sys.stdout.write("\x1b[H\x1b[2J" + render(snap, sel, w, msg) + "\n")
            sys.stdout.flush()
            r, _, _ = select.select([sys.stdin], [], [], interval)
            if not r:
                continue
            k = sys.stdin.read(1)
            if k == "q":
                return 0
            if k == "j":
                sel_i += 1
            elif k == "k":
                sel_i -= 1
            else:
                try:
                    msg = pane_key(state, k, sel)
                except KeyError as e:
                    msg = str(e)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


# ---------------------------------------------------------------- CLI

def state_dir():
    return mesh.state_dir()


def run_call_upkeep():
    """One call-upkeep pass with no source configuration or source polling."""
    state = state_dir()
    with _locked(state):
        result = {}
        Engine(state, {})._call_upkeep(utcnow(), result, [])
        return result


def _load_cfg_or_die(path):
    try:
        return C.load_config(path)
    except OSError as e:
        sys.stderr.write("fleet watch: cannot read %s: %s\n" % (path, e.strerror or e))
        sys.exit(1)
    except ValueError as e:
        sys.stderr.write("fleet watch: %s is not valid JSON: %s\n" % (path, e))
        sys.exit(1)


PR_SWEEP_HINT = '{"everyMin": 15, "hosts": [{"kind": "github"}], "tickets": [{"kind": "github"}]}'


def sweep_warnings(cfg):
    """Issue #247: with WATCH automation on, a watch.json with no prSweep block means WATCH's own-work PR sweep
    (#206) never runs, so no PR-SWEEP line ever reaches DECIDE and no pr-loop lane starts. Valid, so a warning,
    never a failure. An empty block already fails in pr_sweep_errors."""
    if not isinstance(cfg, dict) or cfg.get("prSweep") is not None or not fleet_auto.is_on("watch"):
        return []
    return ["prSweep missing while WATCH is on: the PR sweep never runs (no PR-SWEEP lines, no pr-loop lanes). "
            "Add \"prSweep\": %s, then restart WATCH (a running `fleet watch run` reads watch.json once)"
            % PR_SWEEP_HINT]


def cmd_check(a):
    path = a.config or _config_path(state_dir())
    cfg = _load_cfg_or_die(path)
    errs = C.validate_config(cfg) + rate.config_errors(cfg)
    calls = [s for s in (cfg.get("sources") or []) if isinstance(s, dict) and s.get("kind") == "call"] \
        if isinstance(cfg, dict) and isinstance(cfg.get("sources"), list) else []
    for s in calls:
        errs += C.load_source("call").config_errors(s)
    rows = creds_mod.check_refs(cfg, resolve=a.resolve) if isinstance(cfg, dict) else []
    for e in errs:
        print("FAIL %s" % e)
    for where, ok, note in rows:
        if ok:
            print("ok   %s: %s" % (where, note))
        elif not any(note == e for e in errs):
            print("FAIL %s: %s" % (where, note))
    bad = bool(errs) or any(not ok for _, ok, _ in rows)
    ps = cfg.get("prSweep") if isinstance(cfg, dict) else None
    for w in sweep_warnings(cfg) + C.pr_sweep_warnings(ps):  # #354: a sweep with no repo list babysits nothing
        print("WARN %s" % w)
    if getattr(a, "live", False):
        for s in calls:
            if not C.load_source("call").config_errors(s):
                _print_live(s)
    print("fleet watch check: %s (%s)" % ("FAIL" if bad else "ok", path))
    return 1 if bad else 0


def _print_live(s):
    """`check --live`, per call source: the active transcript, whether it advances, which route is live. Read-only."""
    name = s.get("name") or "call"
    info = C.load_source("call")(s, {}, {}).live()
    if info.get("error"):
        print("live %s: cannot read transcript: %s" % (name, info["error"]))
    elif not info["transcript"]:
        print("live %s: no transcript found" % name)
    else:
        print("live %s: transcript %s %s (last write %ss ago)%s" % (
            name, info["transcript"], "advancing" if info["advancing"] else "NOT advancing", info["ageSecs"],
            "; group status %s" % info["group"] if info["group"] else ""))
    for label, r in info["routes"].items():
        print("live %s: route %s (port %d): %s" % (
            name, label, r["port"], "down" if not r["up"] else "up, call page open" if r["callPage"] else "up, no call page"))
    if not info["routes"]:
        print("live %s: no cdpPorts configured, so no route is probed" % name)
    else:
        print("live %s: live route: %s" % (name, info["liveRoute"] or "none"))


def cmd_run(a):
    state = state_dir()
    path = a.config or _config_path(state)
    cfg = _load_cfg_or_die(path)
    errs = C.validate_config(cfg) + rate.config_errors(cfg)
    if errs:
        for e in errs:
            sys.stderr.write("fleet watch: %s\n" % e)
        return 1
    eng = Engine(state, cfg)
    return run_loop(eng, state, a, path)


def _mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def reload_if_changed(eng, path, seen):
    """Issue #247: a running `fleet watch run` picks up an edited watch.json on its next pass, no restart. `seen`
    holds the last mtime. A changed file that fails to load or validate keeps the old config and says why once.
    Returns the line to print, or None."""
    m = _mtime(path)
    if m is None or m == seen.get("mtime"):
        return None
    seen["mtime"] = m
    try:
        cfg = C.load_config(path)
        errs = C.validate_config(cfg) + rate.config_errors(cfg)
    except (OSError, ValueError) as e:
        errs = [str(e) or type(e).__name__]
    if errs:
        return "watch.json changed but is invalid, keeping the old config: %s" % "; ".join(errs)[:300]
    eng.reload(cfg)
    return "watch.json changed, reloaded (prSweep %s)" % ("on" if cfg.get("prSweep") is not None else "off")


KIT = os.path.dirname(LIB)
CARRY_ENV = "FLEET_WATCH_CARRY"


def code_check(config):
    """`fleet_watch.py code-check [--config P]`: what a re-exec'd loop does before its first pass (load
    fleet_watch.py and the modules it imports at load, then load and validate watch.json). Prints 'ok <fingerprint>', exit 0; anything else is a failed check."""
    path = config or _config_path(state_dir())
    cfg = C.load_config(path)
    errs = C.validate_config(cfg) + rate.config_errors(cfg)
    if errs:
        print("watch.json invalid under the new code: %s" % "; ".join(errs)[:300])
        return 1
    print("ok %s" % kit_fingerprint())
    return 0


def maybe_reexec(started, a, path, carry, seen):
    """Between ticks only (the top of a pass, never mid-sweep): when the kit code on disk no longer matches the
    fingerprint taken at start, check the new code once, then os.execv the same interpreter, script and argv
    (minus --force, which pass 1 already used), so the pid, the wrapper, `tee` and the log stay. Cursors and dedupe
    are on disk; the in-memory loop state rides in $FLEET_WATCH_CARRY. Returns a line to print (said once per
    disk fingerprint) when it stays on the running code, else None. Never returns after a successful exec."""
    if os.environ.get("FLEET_WATCH_REEXEC", "1") == "0" or a.once:
        return None
    try:
        disk = kit_fingerprint()
    except OSError:
        return None
    if disk == started or disk == seen.get("bad"):
        return None
    me = os.path.realpath(os.path.abspath(__file__))
    if not sys.argv or os.path.realpath(os.path.abspath(sys.argv[0])) != me:
        seen["bad"] = disk
        return "kit code changed on disk (%s -> %s) but this loop was not started as fleet_watch.py; " \
               "restart it by hand to load it" % (started, disk)
    cmd = [sys.executable, me, "code-check"] + (["--config", path] if path else [])
    try:
        got = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        ok = got.returncode == 0 and got.stdout.startswith("ok ")
        why = (got.stdout.strip() or got.stderr.strip() or "exit %s" % got.returncode).splitlines()[-1][:200]
    except (OSError, subprocess.SubprocessError) as e:
        ok, why = False, str(e)[:200]
    if not ok:
        seen["bad"] = disk
        return "kit code changed on disk (%s -> %s) but the new code failed its self-check, keeping the running " \
               "code until the disk changes again: %s" % (started, disk, why)
    if kit_fingerprint() != disk:  # still being written (a pull in progress): try again next tick
        return None
    print("fleet watch: kit code changed on disk (%s -> %s); re-exec in place (pid %d)" % (started, disk, os.getpid()))
    sys.stdout.flush()
    sys.stderr.flush()
    os.environ[CARRY_ENV] = json.dumps(carry, sort_keys=True)
    argv = [x for x in sys.argv[1:] if x != "--force"]
    try:
        os.execv(sys.executable, [sys.executable, me] + argv)
    except OSError as e:
        os.environ.pop(CARRY_ENV, None)
        seen["bad"] = disk
        return "re-exec failed, keeping the running code: %s" % e


def _tick_secs(default):
    """The sleep between passes; $FLEET_WATCH_TICK_SECS (tests) replaces it."""
    v = os.environ.get("FLEET_WATCH_TICK_SECS")
    try:
        return float(v) if v else default
    except ValueError:
        return default


def run_loop(eng, state, a, path=None):
    """The scheduled path (no --once) polls feed sources only while WATCH automation is on (#142) and the call source
    only while LISTEN's is on (#230); --once always polls. $FLEET_WATCH_MAX_LOOPS bounds the iterations (tests)."""
    max_loops = int(os.environ.get("FLEET_WATCH_MAX_LOOPS") or 0)
    loops, said = 0, {}
    started, seen_code = kit_fingerprint(), {}
    carried = os.environ.pop(CARRY_ENV, None)  # popped: source subprocesses never inherit it
    if carried:
        try:
            c = json.loads(carried)
            loops, said = int(c.get("loops") or 0), dict(c.get("said") or {})
        except (ValueError, TypeError, AttributeError):
            pass
        print("fleet watch: re-exec'd (pid %d), now running %s" % (os.getpid(), started))
        sys.stdout.flush()
    seen_cfg = {"mtime": _mtime(path)} if path else None
    while True:
        if loops:  # #315: between ticks, never before the first pass or mid-sweep
            line = maybe_reexec(started, a, path, {"loops": loops, "said": said}, seen_code)
            if line:
                print("fleet watch: " + line)
                sys.stdout.flush()
        loops += 1
        if seen_cfg is not None:
            line = reload_if_changed(eng, path, seen_cfg)
            if line:
                print("fleet watch: " + line)
                sys.stdout.flush()
        on = {"watch": True, "listen": True}
        if not a.once:
            for desk, what in (("watch", "scheduled poll"), ("listen", "scheduled call poll")):
                st = fleet_auto.state(desk)
                on[desk] = st["on"]
                period = None if on[desk] else (st["since"] or st["text"])  # a retired WATCH has no since
                if period is not None and said.get(desk) != period:  # once per off period
                    print("fleet watch: " + fleet_auto.why_skipped(desk, what))
                    sys.stdout.flush()
                said[desk] = period
        if not a.once and not on["watch"] and not on["listen"]:
            if max_loops and loops >= max_loops:
                return 0
            time.sleep(_tick_secs(60))
            continue
        if not a.once and on["watch"]:  # #149: the derived GitHub repo list, refreshed when stale (skips in cost mode)
            ran, why = fleet_watch_active.scheduled_refresh(state)
            if ran or why.startswith("refresh failed"):
                print("fleet watch: suggested repos " + why)
            import fleet_cost_mode  # #166: settle an answered repo call; ask DECIDE when the suggestion moved
            try:
                cost = fleet_cost_mode.auto_part_on()  # #267: the auto part of the mode
            except Exception:
                cost = False
            rsaid = fleet_watch_repos.reconcile(state, getattr(eng, "cfg", None), may_ask=not cost)
            if rsaid:
                print("fleet watch: repos " + rsaid)
        try:
            res = eng.run_once(force=a.force, only=a.source or None, scheduled=not a.once)
        except RouteRefused as e:
            sys.stderr.write("fleet watch: refused: %s\n" % e)
            return 1
        if a.json:
            print(json.dumps(res, sort_keys=True))
        else:
            print("fleet watch: polled %s; ask %d, task-candidate %d, fyi %d, learn-item %d, held %d; failed %s"
                  % (",".join(res["polled"]) or "none", res[C.KIND_ASK], res[C.KIND_TASK], res[C.KIND_FYI],
                     res[C.LEARN_ITEM], res["held"], ",".join(res["failed"]) or "none")
                  + ("; deferred %s (rate limit)" % ",".join(res["deferred"]) if res.get("deferred") else ""))
            for line in sweep_lines(res.get("prSweepFailure") or res.get("prSweep")):  # #261: one line per pass
                print("fleet watch: " + line)
        sys.stdout.flush()
        if a.once or (max_loops and loops >= max_loops):
            return 0
        a.force = False
        cur = _read_json(paths(state)["cursors"], {})
        nxt = [parse_iso(v.get("nextPollAt")) for v in cur.values() if v.get("nextPollAt") and not v.get("paused")]
        wait = min([(t - utcnow()).total_seconds() for t in nxt if t] or [60])
        time.sleep(_tick_secs(max(5, min(60, wait))))


def cmd_status(a):
    state = state_dir()
    if a.once or not sys.stdin.isatty():
        print(render(snapshot(state), a.select))
        return 0
    return status_pane(state, a.interval)


def cmd_stats(a):
    snap = snapshot(state_dir())
    if a.json:
        print(json.dumps(snap["counts"], sort_keys=True))
        return 0
    c = snap["counts"]
    for k in C.ROUTING_CLASSES:
        print("%-15s %d" % (k, c[k]))
    print("dropped by rule:")
    for k, v in sorted(c["dropped"].items(), key=lambda kv: (-kv[1], kv[0])):
        print("  %-40s %d" % (k, v))
    return 0


def cmd_snapshot(a):
    print(json.dumps(snapshot(state_dir()), sort_keys=True, indent=None if a.compact else 1))
    return 0


def cmd_verb(a):
    state = state_dir()
    try:
        if a.cmd == "release-held":
            ids = release_held(state)
            print("released %d held asks: %s" % (len(ids), " ".join(ids)) if ids else "nothing held")
        else:
            print({"poll-now": poll_now, "pause": pause, "resume": resume}[a.cmd](state, a.name))
    except KeyError as e:
        sys.stderr.write("fleet watch: %s\n" % e)
        return 1
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="fleet watch", description="WATCH desk engine (four-desks.md section 3)")
    sp = ap.add_subparsers(dest="cmd")
    r = sp.add_parser("run", help="poll due sources and route events to DECIDE and LEARN")
    r.add_argument("--once", action="store_true", help="one pass, then exit")
    r.add_argument("--force", action="store_true", help="poll every source now, ignoring nextPollAt")
    r.add_argument("--source", action="append", help="only this source (repeatable)")
    r.add_argument("--config", help="watch.json path (default $FLEET_STATE/watch.json)")
    r.add_argument("--json", action="store_true")
    c = sp.add_parser("check", help="validate watch.json; exit 1 on a literal credential or any error")
    c.add_argument("--config")
    c.add_argument("--resolve", action="store_true", help="also resolve each reference (never prints a value)")
    c.add_argument("--live", action="store_true",
                   help="per call source: the active transcript, whether it advances, which cdpPorts route is live")
    s = sp.add_parser("status", help="terminal status pane")
    s.add_argument("--once", action="store_true", help="print one frame and exit")
    s.add_argument("--interval", type=float, default=5.0)
    s.add_argument("--select", help="source to mark selected (with --once)")
    t = sp.add_parser("stats", help="counts per kind and dropped per rule")
    t.add_argument("--json", action="store_true")
    n = sp.add_parser("snapshot", help="snapshot() as JSON")
    n.add_argument("--compact", action="store_true")
    for v in ("poll-now", "pause", "resume"):
        x = sp.add_parser(v)
        x.add_argument("name")
    sp.add_parser("release-held", help="open held quiet-hours asks now, as one decision")
    k = sp.add_parser("code-check", help="the run loop's self-check of new code before it re-execs (#315)")
    k.add_argument("--config")
    a = ap.parse_args(argv)
    fn = {"run": cmd_run, "check": cmd_check, "status": cmd_status, "stats": cmd_stats, "snapshot": cmd_snapshot,
          "poll-now": cmd_verb, "pause": cmd_verb, "resume": cmd_verb, "release-held": cmd_verb,
          "code-check": lambda a: code_check(a.config)}.get(a.cmd)
    if not fn:
        ap.print_help()
        return 2
    return fn(a)


if __name__ == "__main__":
    sys.exit(main())
