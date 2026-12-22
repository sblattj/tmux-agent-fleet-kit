"""fleet burn (issue #415): token use per lane and desk, now and over the last 24 hours, with a labelled estimate of
what is left. Read-only, no model call, and no message text is printed. Tokens only, unless roles.toml [burn]
dollars = true (issue #915, off by default): then a dollar estimate column per lane and desk for the last 24 hours
and a daily total, priced offline from lib/fleet_burn_prices.py, every money figure marked estimate.

  fleet burn [--all] [--json]    --all also lists every parked lane with use in the last 24 hours (default: the top 5)
                                 totals also carry d3 and d7 (issue #955): every token of the last 3 and 7 days,
                                 read the way `fleet burn hourly --since 3d|7d` reads, so the two agree
  fleet burn --compare A B [--hours N] [--json]   A/B of two or more lanes: tokens per turn and per hour (issue #851)

Four kinds, never summed into one: in (fresh input), cacheWrite, cacheRead, out. cacheRead is by far the largest.

Claude: every transcript under $FLEET_CLAUDE_HOME/projects written in the last 24 hours, plus the older sessions of the
  lanes shown. One API message is several lines with one message id: counted once, the largest value per kind, at its
  first timestamp. An advisor call inside a message (usage.iterations) is added: the message's own usage leaves it out.
  Claude Code writes no usage for some of its background calls, so the numbers are a floor, roughly 10 to 30% under its
  own per-session counters (cost-state records, which have no times and can't be split by hour). A message copied into another session (resume, fork) counts once, for the oldest file.
  Session -> lane: the roster's session_id, a side run's sessionId (its parent lane), else the transcript's own
  agent-name or custom-title record when it is a roster name (a lane whose session id changed). Everything under
  <session>/ is a helper of that session. Sessions of no lane are one `other` row, so the totals stay whole.
Codex: rollout token_count events hold running totals, so each event counts its increase. input_tokens includes the
  cached part. Helper rollouts (session_meta parent) count toward the lane.
OpenCode (issue #658): the assistant messages of the lane's session and its child sessions, in opencode.db (message.data
  tokens.input/output/reasoning/cache.read/cache.write at time.created) or, on older builds, storage/message/<session>/
  *.json, under $FLEET_OPENCODE_DATA, else $XDG_DATA_HOME/opencode, else ~/.local/share/opencode. reasoning counts as out.
Kiro (issue #658): Kiro writes credits per turn (usage_summary rows in $KIRO_HOME/sessions/*/<session>/messages.jsonl),
  no token counts. Its rows keep tokens unknown and show the credits apart (credits: h1, h24, total), never summed in.
agy, and opencode or kiro with no store: nothing to read, so the row says unknown ("<cli>: no usage data"). null in
  --json is unknown; 0 is a real zero.
Side runs (sides.jsonl) without a readable session add their own in/out figure, which has no cache split; one that
  started before the window can't be split by time and counts as unknown.

State: working (a turn runs, or a helper used tokens in the last 2 minutes), waiting (a dialog), idle, parked,
  stopped (no live process), unknown.
Estimate of what a live lane still uses, first basis that fits: (1) its goal file (#685): the cost per done phase is
  the tokens from createdAt to the last phase's done[] time over the phases done; the rest is that times the phases not
  started, plus what the open phase still has to go to reach it (never below 0). When the open phase's out tokens so
  far pass the average, the basis says so. A goal file with a done phase that has no time in done[], or with no use
  before the last done time, keeps tokens since createdAt * phases
  left / phases done; (2) the median of what finished lanes (goal achieved, parked, used in the last 24 hours) used beyond this
  lane's output so far, from at least 5 of them; (3) unknown.
Wakes of a desk in the last 24 hours: timer (a cron wake, or Claude's own schedule), message (a peer), feed (a background
  task or monitor), human (typed).
Account: Codex writes its weekly share into the rollouts. Claude Code gives it only to the status line command: pipe
  that JSON into `fleet burn weekly record --account claude` (it saves $FLEET_STATE/claude-limits.json and a row in
  burn-weekly.jsonl), or name a file in $FLEET_BURN_LIMITS. The latest reading of the two files wins; with none, `why`
  names both files and `looked` lists their paths. With an account vault (macsub) a reading is tagged vaultAccount with
  the vaulted account whose weekly reset it matches, and only the active account's readings count; within one account
  and reset a lower reading after a higher one is stale and dropped (issue #972). A reading from before the weekly reset is kept, with stale: true and
  its age (ageSecs), not dropped. A proxied Claude backend (issue #658: ANTHROPIC_BASE_URL set to a host other than
  api.anthropic.com in a lane's launch env, this process's env, or the env block of the Claude settings.json or
  settings.local.json) has no Claude plan limit: when every Claude row is proxied the claude account is
  {kind: proxied, why: "proxied: no plan limit"}; with some direct rows the plan reading stays and proxiedRows counts the
  rest. The URL itself is never printed. Desks of the retired roles (watch, learn, listen, browse) are left out with no
  use in the last 24 hours; one with use is shown with retired: true.
Account: agy gives its quota to `agy usage --json` (issue #662): one weekly row per agy model group (agy-gemini, ...),
  with its 5-hour share, read at most every 5 minutes and only with an agy lane or desk in the roster; a share or reset
  agy leaves out stays unknown.

Cache waste (issue #851), Claude rows only: cacheWaste24 counts the calls of the last 24 hours whose cache write is over
  half their context (in + cache write + cache read) after a gap past the cache's time to live: the time to live of the
  stream's last write (usage.cache_creation ephemeral_1h_input_tokens means 1h, ephemeral_5m_input_tokens 5m), else the
  call's own, else Claude Code's default 5m. A big write right after a compact_boundary is a compaction rewrite, counted
  apart. A stream is one transcript file and chain; its first call is never judged (a session resumed or forked into a
  new file starts a new stream), so the count is a floor. Codex, OpenCode and Kiro have no time to live split: null.
--compare: every call of each lane's sessions and helpers (Claude and Codex; OpenCode and Kiro are not read), or only
  the last --hours; turns are model calls; per active hour divides by the clock hours with any call, per span hour by
  the hours from the first call to the last (at least 1); cacheWrite1hShare is the share of cache writes at 1h.

Clock: $FLEET_BURN_NOW (ISO) overrides now, for tests.
"""
import glob
import json
import math
import os
import sqlite3
import statistics
import sys
import time
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_agy_quota as agy_quota  # noqa: E402
import fleet_burn_prices as prices  # noqa: E402
import fleet_burn_tail as tail  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_side_usage as side_usage  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

KINDS = ("in", "cacheWrite", "cacheRead", "out")
CLAUDE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
DESK_ROLES = ("route", "decide", "auth", "watch", "learn", "browse", "listen", "outbox", "inbox")
RETIRED_ROLES = ("watch", "learn", "browse", "listen")  # the 1.0 desks that took over their work: lib/fleet_desks_retired.py
TOKEN_READERS = ("claude", "codex", "opencode")  # a cli whose session store gives token counts
ANTHROPIC_HOST = "api.anthropic.com"
HOUR, DAY, WEEK = 3600, 86400, 604800
HELPER_NOW = 120      # a helper that used tokens this recently is still running
HEAD_BYTES = 65536    # an older transcript names its lane in here
MIN_FINISHED = 5
WAKES = ("timer", "message", "feed", "human")
POINTER = "[fleet] message from "


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _claude_home():
    return (os.environ.get("FLEET_CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR")
            or os.path.join(os.path.expanduser("~"), ".claude"))


def _codex_home():
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def _json(path):
    try:
        with open(path, errors="replace") as f:
            d = json.load(f)
    except (OSError, ValueError, TypeError):
        return {}
    return d if isinstance(d, dict) else {}


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False
    return True


class Event:
    """One API call: when, the four kinds, its session, and whether a helper made it. A Claude call also keeps its cache
    writes split by time to live (w5 = 5-minute, w1h = 1-hour; issue #851) and the stream it belongs to (its transcript
    file and chain), so a long gap between two calls of one stream can be judged."""
    __slots__ = ("ts", "v", "sid", "helper", "w5", "w1h", "stream", "model", "parts")

    def __init__(self, ts, v, sid, helper, w5=0, w1h=0, stream=None, model=None, parts=None):
        self.ts, self.v, self.sid, self.helper = ts, v, sid, helper
        self.w5, self.w1h, self.stream = w5, w1h, stream
        self.model = model  # the call's model id (fleet cost doctor C5/C6, issue #853); None when not read
        self.parts = parts  # when v sums several requests, each one's (v, w1h); else None (issue #1042)


# ---------------------------------------------------------------- Claude transcripts

class Claude:
    wake_span = DAY  # how far back _wake keeps turn starts; fleet cost doctor (issue #853) widens it to its --since

    def __init__(self, now):
        self.now = now
        self.msgs, self.names, self.wakes, self.read = {}, {}, {}, set()
        self.compacts = {}  # stream -> [ts of each compact_boundary] (issue #851)
        self.files = []  # (path, sid, helper, mtime, born)
        root = os.path.join(_claude_home(), "projects")
        for p in glob.glob(os.path.join(glob.escape(root), "**", "*.jsonl"), recursive=True):
            rel = os.path.relpath(p, root).split(os.sep)
            if len(rel) < 2:
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            sid = rel[1][:-6] if len(rel) == 2 else rel[1]
            self.files.append((p, sid, len(rel) > 2, st.st_mtime, getattr(st, "st_birthtime", st.st_mtime)))
        self.files.sort(key=lambda f: (f[4], f[3], f[0]))  # oldest first: it owns a message that was copied

    def scan(self, want):
        for p, sid, helper, mt, _ in self.files:
            if p not in self.read and want(p, sid, helper, mt):
                self.read.add(p)
                try:
                    self._file(p, sid, helper)
                except OSError:
                    pass

    def _file(self, path, sid, helper):
        """Take the file's rows in. They are parsed once per process: a later read parses only new lines (#1002)."""
        for what, *r in tail.rows(path, "helper" if helper else "session", self._helper_rows if helper else self._rows):
            if what == "usage":
                self._usage(path, sid, helper, *r)
            elif what == "compact":
                self.compacts.setdefault((path, r[1]), []).append(r[0])
            elif what == "name":
                self.names[sid] = r[0]
            elif r[1] > self.now - self.wake_span:
                self.wakes.setdefault(sid, {})[r[0]] = tuple(r[1:])

    @classmethod
    def _helper_rows(cls, ln, carry):
        return cls._rows(ln, carry, True)

    @classmethod
    def _rows(cls, ln, carry, helper=False):
        """One transcript line as rows for _file, and the carry (none). Filtered on bytes before any parse."""
        got = None
        if b'"usage"' in ln and b'"assistant"' in ln:
            got = cls._usage_row(ln)
        elif b'"compact_boundary"' in ln:
            r = cls._rec(ln)
            ts = to_epoch(r.get("timestamp"))
            if r.get("subtype") == "compact_boundary" and ts:
                got = ("compact", ts, bool(r.get("isSidechain")))
        elif helper:
            pass
        elif b'"agent-name"' in ln or b'"custom-title"' in ln:
            r = cls._rec(ln)
            n = {"agent-name": r.get("agentName"), "custom-title": r.get("customTitle")}.get(r.get("type"))
            if isinstance(n, str) and n:
                got = ("name", n)
        elif b'"user"' in ln and b'"tool_result"' not in ln:
            got = cls._wake_row(ln)
        return (got,) if got else (), carry

    @staticmethod
    def _rec(ln):
        try:
            r = json.loads(ln.decode("utf-8", "replace"))
        except ValueError:
            return {}
        return r if isinstance(r, dict) else {}

    @classmethod
    def _usage_row(cls, ln):
        r = cls._rec(ln)
        m = r.get("message")
        if r.get("type") != "assistant" or not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
            return None
        ts, key = to_epoch(r.get("timestamp")), m.get("id") or r.get("uuid")
        v = [_num(m["usage"].get(k)) for k in CLAUDE_KEYS]
        cc = m["usage"].get("cache_creation")
        cc = cc if isinstance(cc, dict) else {}
        w5, w1h = _num(cc.get("ephemeral_5m_input_tokens")), _num(cc.get("ephemeral_1h_input_tokens"))
        its = m["usage"].get("iterations")
        its = [it for it in its if isinstance(it, dict)] if isinstance(its, list) else []
        own = [it for it in its if it.get("type") in (None, "message")]
        more = [it for it in its if it.get("type") not in (None, "message")]
        parts = None  # several requests in one message: each one's own tokens, for a price step by prompt length (#1042)
        if more or len(own) > 1:
            parts = tuple([cls._part(it) for it in own] or [(tuple(v), w1h)]) + tuple(cls._part(it) for it in more)
        for it in more:  # the top level sums only the `message` ones, not an advisor call
            v = [a + _num(it.get(k)) for a, k in zip(v, CLAUDE_KEYS)]
        if not ts or not key or not any(v):
            return None
        mdl = m.get("model")
        return ("usage", key, ts, tuple(v), w5, w1h, bool(r.get("isSidechain")), mdl if isinstance(mdl, str) else None,
                parts)

    @staticmethod
    def _part(it):
        """One entry of usage.iterations as (v, w1h)."""
        cc = it.get("cache_creation")
        cc = cc if isinstance(cc, dict) else {}
        return tuple(_num(it.get(k)) for k in CLAUDE_KEYS), _num(cc.get("ephemeral_1h_input_tokens"))

    def _usage(self, path, sid, helper, key, ts, v, w5, w1h, side, model, parts):
        e = self.msgs.get(key)
        if e is None:
            self.msgs[key] = Event(ts, list(v), sid, helper, w5, w1h, (path, side), model, parts)
        else:
            e.v = [max(a, b) for a, b in zip(e.v, v)]
            e.ts = min(e.ts, ts)
            e.w5, e.w1h = max(e.w5, w5), max(e.w1h, w1h)
            size = lambda ps: sum(sum(pv) for pv, _ in ps)
            if parts and (not e.parts or size(parts) >= size(e.parts)):
                e.parts = parts  # the fullest row of the message

    @classmethod
    def _wake_row(cls, ln):
        """What started a turn: ("wake", uuid, ts, kind, sender of a [fleet] pointer). The text itself is dropped here."""
        r = cls._rec(ln)
        ts = to_epoch(r.get("timestamp"))
        if r.get("type") != "user" or r.get("isSidechain") or not r.get("uuid"):
            return None
        o = r.get("origin")
        kind = o.get("kind") if isinstance(o, dict) else None
        m = r.get("message")
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            c = next((x.get("text") for x in c if isinstance(x, dict) and x.get("type") == "text"), "")
        c = c.lstrip() if isinstance(c, str) else ""
        frm = None
        if r.get("turnOrigin") == "scheduled":
            w = "timer"
        elif kind == "peer":
            w = "message"
        elif c.startswith(POINTER):
            w, frm = "message", c[len(POINTER):].split(":", 1)[0]
        elif kind == "task-notification" or c.startswith("<task-notification"):
            w = "feed"
        elif kind == "human":
            w = "human"
        else:
            return None  # a hook, a local command's output, a compaction summary: no wake
        return "wake", r["uuid"], ts, w, frm

    def head_name(self, path):
        try:
            return tail.whole(path, "head", self._head_name)
        except OSError:
            return None

    def _head_name(self, path):
        with open(path, "rb") as f:
            head = f.read(HEAD_BYTES)
        n = None
        if b'"agent-name"' in head or b'"custom-title"' in head:
            for ln in head.split(b"\n"):
                if b'"agent-name"' in ln or b'"custom-title"' in ln:
                    r = self._rec(ln)
                    n = {"agent-name": r.get("agentName"), "custom-title": r.get("customTitle")}.get(r.get("type")) or n
        return n if isinstance(n, str) else None


def claude_states():
    """session id -> working|waiting|idle|stopped, from Claude Code's own sessions/<pid>.json."""
    out, at = {}, {}
    for f in glob.glob(os.path.join(glob.escape(_claude_home()), "sessions", "*.json")):
        d = _json(f)
        sid, t = d.get("sessionId"), to_epoch(d.get("statusUpdatedAt"))
        if not sid or t < at.get(sid, 0):
            continue
        at[sid] = t
        st = d.get("status")
        if d.get("pid") and not _pid_alive(d["pid"]):
            out[sid] = "stopped"
        else:
            out[sid] = {"busy": "working", "idle": "idle", "shell": "idle", None: "unknown"}.get(st, "waiting")
    return out


# ---------------------------------------------------------------- Codex rollouts

def codex_read(sids, now, *, since=None, include_archive=False, usage=True):
    """Read token deltas and weekly samples; roll a helper's events up to its known owner.

    The default keeps all history for known sessions and one day for others. A report can
    supply a common cutoff and include archived rollouts, or request only quota samples.
    """
    events, states, limits = [], {}, []
    files, parent = {}, {}
    paths = glob.glob(os.path.join(glob.escape(_codex_home()), "sessions", "**", "*.jsonl"), recursive=True)
    if include_archive:
        active = {os.path.basename(p) for p in paths}
        paths.extend(p for p in glob.glob(os.path.join(glob.escape(_codex_home()), "archived_sessions", "*.jsonl"))
                     if os.path.basename(p) not in active)
    for p in paths:
        m = side_usage._meta(p)
        me = m and (m.get("id") or m.get("session_id"))
        if me:
            files.setdefault(me, []).append(p)
            parent[me] = side_usage._parent_of(m)
    for me in files:
        top, seen = me, set()
        while top and top not in sids and top not in seen:
            seen.add(top)
            top = parent.get(top)
        ours = top in sids
        for p in files[me]:
            try:
                cutoff = (0 if ours else now - DAY) if since is None else since
                if os.path.getmtime(p) < cutoff:
                    continue
                _rollout(p, me, top if ours else None, events, states, limits, usage)
            except OSError:
                continue
    return events, states, limits


def _rollout(path, me, top, events, states, limits, usage):
    for what, *r in tail.rows(path, "rollout", _rollout_rows, (0, 0, 0, 0)):  # only new lines are parsed (#1002)
        if what == "state":
            states[me] = r[0]
        elif what == "limit":
            limits.append(r[0])
        elif usage:
            events.append(Event(r[0], list(r[1]), top or "codex:" + me, top is not None and me != top))


def _rollout_rows(ln, prev):
    """One rollout line as rows for _rollout, and the running totals the next line is counted from."""
    if not any(b in ln for b in (b'"token_count"', b'"task_', b'"turn_')):
        return (), prev
    r = Claude._rec(ln)
    p = r.get("payload")
    if not isinstance(p, dict):
        return (), prev
    ts, t, got = to_epoch(r.get("timestamp")), p.get("type"), []
    if t in ("task_started", "turn_started"):
        got.append(("state", "working"))
    elif t in ("task_complete", "turn_complete", "turn_aborted"):
        got.append(("state", "idle"))
    if t != "token_count":
        return got, prev
    lim = p.get("rate_limits")
    for w in (lim.get("primary"), lim.get("secondary")) if isinstance(lim, dict) else ():
        if isinstance(w, dict) and w.get("window_minutes") == WEEK // 60:
            sample = limit_sample(ts, w.get("used_percent"), w.get("resets_at"))
            if sample:
                got.append(("limit", sample))
    info = p.get("info")
    tot = info.get("total_token_usage") if isinstance(info, dict) else None
    if not isinstance(tot, dict) or not ts:
        return got, prev
    cw, cr = _num(tot.get("cache_write_input_tokens")), _num(tot.get("cached_input_tokens"))
    cur = (max(0, _num(tot.get("input_tokens")) - cr - cw), cw, cr, _num(tot.get("output_tokens")))
    if cur[3] < prev[3] or cur[2] < prev[2]:
        prev = (0, 0, 0, 0)  # the running total started over
    d = tuple(max(0, a - b) for a, b in zip(cur, prev))
    if any(d):
        got.append(("use", ts, d))
    return got, cur


# ---------------------------------------------------------------- OpenCode and Kiro stores (issue #658)

def _opencode_data():
    d = os.environ.get("FLEET_OPENCODE_DATA")
    if d:
        return d
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(xdg, "opencode")


def _opencode_event(data, sid, helper):
    """One assistant message of an OpenCode session as an Event, else None."""
    try:
        m = json.loads(data) if isinstance(data, (str, bytes)) else data
    except ValueError:
        return None
    if not isinstance(m, dict) or m.get("role") != "assistant":
        return None
    t, tm = m.get("tokens"), m.get("time")
    if not isinstance(t, dict) or not isinstance(tm, dict):
        return None
    c = t.get("cache") if isinstance(t.get("cache"), dict) else {}
    v = [_num(t.get("input")), _num(c.get("write")), _num(c.get("read")), _num(t.get("output")) + _num(t.get("reasoning"))]
    ts = tm.get("created")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0 or not any(v):
        return None
    return Event(ts / 1000.0 if ts > 1e11 else float(ts), v, sid, helper)


def opencode_read(sids):
    """(events, known): the events of the OpenCode sessions SIDS and their child sessions (helpers), from the db, else the
    older file store, and which of SIDS the store has at all (a session it lacks is unknown, not zero). Read-only and
    leaves no file beside the db: with no -wal file every row is in the db, so it opens immutable; while OpenCode runs the
    -wal and -shm files exist already, so it opens mode=ro to read rows not yet checkpointed (immutable when that fails)."""
    want = {s for s in sids if isinstance(s, str) and s}
    if not want:
        return [], set()
    root, events, found = _opencode_data(), [], set()
    db = os.path.join(root, "opencode.db")
    if os.path.isfile(db):
        uris = ("file:%s?mode=ro", "file:%s?immutable=1") if os.path.exists(db + "-wal") else ("file:%s?immutable=1",)
        for uri in uris:
            try:
                con = sqlite3.connect(uri % db, uri=True, timeout=2)
                try:
                    kids = {}
                    for sid, parent in con.execute("select id, parent_id from session"):
                        kids.setdefault(parent, []).append(sid)
                        if sid in want:
                            found.add(sid)
                    top, todo = {}, [(s, s) for s in want]
                    while todo:  # a child of a child still belongs to the lane
                        s, t = todo.pop()
                        if s in top:
                            continue
                        top[s] = t
                        todo.extend((c, t) for c in kids.get(s, ()))
                    marks = ",".join("?" * len(top))
                    for sid, data in con.execute("select session_id, data from message where session_id in (%s)" % marks,
                                                 list(top)):
                        e = _opencode_event(data, top[sid], sid != top[sid])
                        if e:
                            events.append(e)
                finally:
                    con.close()
                break
            except sqlite3.Error:
                events, found = [], set()
                continue
    for sid in want - found:  # an older OpenCode keeps one JSON file per message
        if os.path.isdir(os.path.join(root, "storage", "message", sid)) or os.path.isfile(
                os.path.join(root, "storage", "session", "info", sid + ".json")):
            found.add(sid)
        for f in glob.glob(os.path.join(glob.escape(root), "storage", "message", glob.escape(sid), "*.json")):
            try:
                with open(f, errors="replace") as fh:
                    e = _opencode_event(fh.read(), sid, False)
            except OSError:
                continue
            if e:
                events.append(e)
                found.add(sid)
    return events, found


def _kiro_home(entry):
    return entry.get("kiroHome") or os.environ.get("KIRO_HOME") or os.path.join(os.path.expanduser("~"), ".kiro")


def kiro_credits(entry):
    """[(ts, credits)] of a Kiro lane's session: the usage_summary rows Kiro writes per turn. None with no session file."""
    sid = entry.get("session_id")
    if not isinstance(sid, str) or not sid:
        return None
    files = glob.glob(os.path.join(glob.escape(_kiro_home(entry)), "sessions", "*", glob.escape(sid), "messages.jsonl"))
    if not files:
        return None
    out = []
    for f in files:
        try:
            with open(f, "rb") as fh:
                for ln in fh:
                    if b'"usage_summary"' not in ln:
                        continue
                    r = Claude._rec(ln)
                    p = r.get("payload")
                    ts = to_epoch(r.get("timestamp"))
                    if not isinstance(p, dict) or p.get("type") != "usage_summary" or not ts:
                        continue
                    for s in p.get("promptTurnSummaries") or ():
                        u = s.get("usage") if isinstance(s, dict) else None
                        if (isinstance(s, dict) and s.get("unit") == "credit" and not isinstance(u, bool)
                                and isinstance(u, (int, float)) and math.isfinite(u) and u >= 0):
                            out.append((ts, float(u)))
        except OSError:
            continue
    return out


def credit_sums(rows, now):
    """{h1, h24, total} credits, rounded to 0.01."""
    def s(since):
        return round(sum(c for t, c in rows if since is None or t > since), 2)
    return {"h1": s(now - HOUR), "h24": s(now - DAY), "total": s(None)}


# ---------------------------------------------------------------- Claude backend: direct or proxied (issue #658)

def proxied_url(url):
    """True for an ANTHROPIC_BASE_URL that points somewhere other than Anthropic's API, False for Anthropic's, None
    when unset or unreadable. Only the host is looked at; nothing is fetched."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        host = (urlparse(url.strip()).hostname or "").lower()
    except ValueError:
        return None
    if not host:
        return None
    return host != ANTHROPIC_HOST


def _settings_url():
    """ANTHROPIC_BASE_URL from the env block of the Claude settings (settings.local.json wins over settings.json)."""
    home = _claude_home()
    url = None
    for f in ("settings.json", "settings.local.json"):
        env = _json(os.path.join(home, f)).get("env")
        if isinstance(env, dict) and isinstance(env.get("ANTHROPIC_BASE_URL"), str):
            url = env["ANTHROPIC_BASE_URL"]
    return url


def claude_backend(names):
    """name -> "proxied" | "direct" for the Claude rows NAMES. A lane's launch env wins, then the Claude settings env
    (Claude Code applies it over the shell's), then this process's env (a fleet that sets it in the shell only)."""
    default = proxied_url(_settings_url())
    if default is None:
        default = proxied_url(os.environ.get("ANTHROPIC_BASE_URL"))
    out = {}
    for n in names:
        env = _json(os.path.join(mesh.state_dir(), "launch", n + ".launch.json")).get("env")
        lane = proxied_url(env.get("ANTHROPIC_BASE_URL")) if isinstance(env, dict) else None
        out[n] = "proxied" if (lane if lane is not None else default) else "direct"
    return out


# ---------------------------------------------------------------- account share

def limit_sample(at, used, resets):
    """Normalize one numeric weekly reading. Keep over-limit readings for the existing burn estimate."""
    if not isinstance(used, (int, float, str)) or isinstance(used, bool):
        return None
    try:
        used = float(used)
        at, resets = to_epoch(at), to_epoch(resets)
    except (AttributeError, OverflowError, TypeError, ValueError):
        return None
    if (math.isfinite(used) and used >= 0 and math.isfinite(at) and 0 < at < 253402300800
            and math.isfinite(resets) and 0 < resets < 253402300800):
        return at, used, resets
    return None


def pace(used, at, resets, now, older=None):
    """The share now, and at the reset if the rate holds: the rate since `older` (ts, used), else the window's average."""
    if used is None or not resets:
        return {"usedPercent": None, "why": "no reading"}
    if resets <= now:  # issue #658: keep it, labelled, rather than ?
        return {"usedPercent": used, "readAt": iso(at), "resetsAt": iso(resets), "atReset": None, "lasts": None,
                "stale": True, "ageSecs": max(0, int(now - at)), "basis": "the last reading is from before the weekly reset",
                "why": "the last reading is from before the weekly reset"}
    if older:
        rate, basis = max(0.0, used - older[1]) / (at - older[0]), "rate of the last %dh" % round((at - older[0]) / HOUR)
    else:
        rate, basis = used / max(HOUR, at - (resets - WEEK)), "average rate since the last reset"
    end = round(used + rate * (resets - at), 1)
    return {"usedPercent": used, "readAt": iso(at), "resetsAt": iso(resets), "atReset": end, "lasts": end < 100,
            "basis": basis}


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def statusline_sample(d, at):
    w = (d.get("rate_limits") if isinstance(d.get("rate_limits"), dict) else d).get("seven_day")
    if isinstance(w, dict):
        return limit_sample(at, w.get("used_percentage"), w.get("resets_at"))
    return None


def claude_limits_path():
    return os.environ.get("FLEET_BURN_LIMITS") or os.path.join(mesh.state_dir(), "claude-limits.json")


def weekly_store_path():
    return os.path.join(mesh.state_dir(), "burn-weekly.jsonl")


def claude_limit_sample():
    p = claude_limits_path()
    try:
        return statusline_sample(_json(p), os.path.getmtime(p))
    except OSError:
        return None


# ---------------------------------------------------------------- vault account (issue #972)
# The status line payload names no account. A reading's weekly reset says which vaulted account it is: each account's
# week resets at its own time. An idle session repeats the rate limits of its last API response, so its reading has the
# live reset but an older, lower percent: within one account and reset the share never goes down.

VAULT_RESET_JITTER = 120  # seconds: the same reset read by two clients wobbles by a few seconds


def vault_weeks():
    """(active, {name: weekly reset in epoch seconds, or None when the vault has no reading of it}) from the account
    vault's own files (macsub: accounts/*.json, usage.json, config.json). A name that is an address is left out, so no
    address is ever kept. (None, {}) with no vault. Reads files only: the status line path runs it."""
    import fleet_info_pieces as pieces

    d = pieces.vault_dir()
    names = {os.path.basename(p)[:-5] for p in glob.glob(os.path.join(glob.escape(d), "accounts", "*.json"))}
    names = {n for n in names if n and "@" not in n}
    usage = _json(os.path.join(d, "usage.json"))
    weeks = {}
    for n in sorted(names):
        u = usage.get(n)
        w = u.get("weekly") if isinstance(u, dict) else None
        r = w.get("resetsAt") if isinstance(w, dict) else None
        ok = isinstance(r, (int, float)) and not isinstance(r, bool) and r > 0
        weeks[n] = (r / 1000.0 if r > 1e11 else float(r)) if ok else None
    active = _json(os.path.join(d, "config.json")).get("activeAccount")
    return (active if isinstance(active, str) and active in names else None), weeks


def vault_account(resets, weeks):
    """The one vaulted account whose weekly reset matches RESETS, else None. An account's week resets at the same hour
    every week, so the match is modulo a week: a reading from last week, or from a new week the vault has not read
    yet, still finds its account. With an account whose reset the vault has not read, no match is unique: None."""
    if not weeks or any(r is None for r in weeks.values()):
        return None

    def off(r):
        d = (r - resets) % WEEK
        return min(d, WEEK - d)

    m = [n for n, r in weeks.items() if off(r) <= VAULT_RESET_JITTER]
    return m[0] if len(m) == 1 else None


def _same_reset(a, b):
    return abs(a - b) <= VAULT_RESET_JITTER


def claude_limit_tag():
    """The vaultAccount saved with claude-limits.json, else None."""
    t = _json(claude_limits_path()).get("vaultAccount")
    return t if isinstance(t, str) and t and "@" not in t else None


def claude_tagged_samples():
    """[(at, used, resets, tag)] of every Claude reading: the saved status line file and the claude rows of
    burn-weekly.jsonl (issue #658). TAG is the row's vaultAccount (issue #972), else None."""
    out = []
    s = claude_limit_sample()
    if s:
        out.append(s + (claude_limit_tag(),))
    for r in mesh._parse_lines(weekly_store_path()):
        if isinstance(r, dict) and r.get("account") == "claude":
            s = limit_sample(r.get("at"), r.get("usedPercent"), r.get("resetsAt"))
            if s:
                t = r.get("vaultAccount")
                out.append(s + (t if isinstance(t, str) and t and "@" not in t else None,))
    return out


def drop_stale(samples, key=lambda s: None):
    """Issue #972: within one KEY (the account) and one weekly reset the share never goes down, so a later reading
    lower than an earlier one is an idle session's old payload: drop it. Samples are (at, used, resets, ...)."""
    peaks, out = [], []
    for s in sorted(samples, key=lambda s: (s[0], s[1])):
        k = key(s)
        peak = next((p for p in peaks if p[0] == k and _same_reset(p[1], s[2])), None)
        if peak is None:
            peaks.append([k, s[2], s[1]])
        elif s[1] < peak[2]:
            continue
        else:
            peak[2] = s[1]
        out.append(s)
    return out


def claude_readings(weeks=None):
    """(vaultAccount, [(at, used, resets)]): the Claude readings of the active vaulted account, tagged or matched by
    their reset (issue #972), with stale lower readings dropped. With no vault, or no reading of the active account,
    every reading but those of another vaulted account, and vaultAccount None (right after a swap the old account's
    share is not the new one's)."""
    active, weeks = vault_weeks() if weeks is None else weeks
    tagged = claude_tagged_samples()

    def account(s):
        return s[3] or vault_account(s[2], weeks)

    mine = [s for s in tagged if active and account(s) == active]
    if mine:
        return active, [s[:3] for s in drop_stale(mine)]
    rest = [s for s in tagged if not active or account(s) is None]
    return None, [s[:3] for s in drop_stale(rest, account)]


def claude_weekly_samples():
    """The Claude readings fleet burn reads (claude_readings, issue #972)."""
    return claude_readings()[1]


def claude_account(now, backends=None):
    b = list((backends or {}).values())
    proxied = sum(1 for x in b if x == "proxied")
    if b and proxied == len(b):
        return {"usedPercent": None, "kind": "proxied", "proxiedRows": proxied, "why": "proxied: no plan limit"}
    tag, samples = claude_readings()
    samples = [s for s in samples if s[0] <= now]
    if not samples:
        return {"usedPercent": None, "why": "no status line reading in claude-limits.json or burn-weekly.jsonl; pipe the "
                "status line JSON into `fleet burn weekly record --account claude`",
                "looked": [claude_limits_path(), weekly_store_path()], "proxiedRows": proxied}
    at, used, resets = max(samples)
    older = [s for s in samples if abs(s[2] - resets) < HOUR and at - DAY <= s[0] <= at - HOUR]
    a = pace(used, at, resets, now, min(older) if older else None)
    a["proxiedRows"] = proxied
    if tag:
        a["vaultAccount"] = tag  # issue #972: the vaulted account these readings are of
    return a


def codex_account(samples, now):
    if not samples:
        return None
    samples.sort()
    at, used, resets = samples[-1]
    older = [s for s in samples if abs(s[2] - resets) < HOUR and at - DAY <= s[0] <= at - HOUR]
    return pace(used, at, resets, now, older[0] if older else None)


# ---------------------------------------------------------------- the report

def add(evs, since=None, only_helpers=False):
    t = [0, 0, 0, 0]
    for e in evs:
        if (since is None or e.ts > since) and (e.helper or not only_helpers):
            t = [a + b for a, b in zip(t, e.v)]
    return dict(zip(KINDS, t))


TTL_5M = 300  # Claude Code's default prompt cache time to live; 1h when the transcript shows 1-hour writes (issue #851)


def ttl_label(secs):
    return "1h" if secs == HOUR else "5m"


def cache_waste(evs, compacts, since=None, gaps=None):
    """Cache-expiry waste (issue #851): Claude calls whose cache write is more than half their context (in + cache write +
    cache read) after a gap longer than the cache's time to live, so the whole prefix was written again. The time to live
    is the one the stream's last write used (ephemeral_1h_input_tokens means 1h, ephemeral_5m 5m), else this call's own,
    else 5m. A big write right after a compact_boundary is a compaction rewrite, counted apart and never as expiry. The
    first call of a stream (a transcript file and chain) has nothing to compare with and is never judged. Calls of other
    CLIs carry no stream and are skipped. SINCE limits the judged calls, not the history they are compared with."""
    out = {"rewrites": 0, "tokens": 0, "byTtl": {"5m": 0, "1h": 0}, "compactions": 0, "compactionTokens": 0,
           "cacheWrite": 0, "cacheWrite1h": 0, "turns": 0}
    streams = {}
    for e in evs:
        if e.stream:
            streams.setdefault(e.stream, []).append(e)
    for st, es in streams.items():
        es.sort(key=lambda x: x.ts)
        bounds = compacts.get(st, ())
        ttl, prev = None, None
        for e in es:
            own = HOUR if e.w1h and e.w1h >= e.w5 else TTL_5M if e.w5 else None
            judged = since is None or e.ts > since
            if judged:
                out["turns"] += 1
                out["cacheWrite"] += e.v[1]
                out["cacheWrite1h"] += min(e.w1h, e.v[1]) if e.w1h else 0
            cw = e.v[1]
            if prev is not None and judged and cw and cw * 2 > sum(e.v[:3]):
                if any(prev.ts < b <= e.ts for b in bounds):
                    out["compactions"] += 1
                    out["compactionTokens"] += cw
                else:
                    live = ttl or own or TTL_5M
                    if e.ts - prev.ts > live:
                        out["rewrites"] += 1
                        out["tokens"] += cw
                        out["byTtl"][ttl_label(live)] += 1
                        if gaps is not None:  # fleet cost doctor C1 (issue #853): each rewrite's gap, TTL and tokens
                            gaps.append((e.ts - prev.ts, live, cw))
            ttl, prev = own or ttl, e
    return out


def waste_text(w):
    """One line for a cache waste dict; None when there is nothing to say."""
    if not w or not (w["rewrites"] or w["compactions"]):
        return None
    parts = []
    if w["rewrites"]:
        ttls = ", ".join("%d on %s" % (w["byTtl"][t], t) for t in ("5m", "1h") if w["byTtl"][t])
        share = " (%d%% of c.write)" % round(100.0 * w["tokens"] / w["cacheWrite"]) if w["cacheWrite"] else ""
        parts.append("%d expiry rewrite%s (%s), %s c.write%s" % (w["rewrites"], "" if w["rewrites"] == 1 else "s", ttls,
                                                                human(w["tokens"]), share))
    if w["compactions"]:
        parts.append("%d compaction rewrite%s, %s c.write" % (w["compactions"], "" if w["compactions"] == 1 else "s",
                                                             human(w["compactionTokens"])))
    return "; ".join(parts)


def side_figures(rows, now, span, readable):
    """Side runs with no readable session: in/out from the row (no cache split). None when there are none."""
    out = {"runs": 0, "in": 0, "out": 0, "unknown": 0}
    for r in rows:
        start, end = to_epoch(r.get("startedAt")), to_epoch(r.get("endedAt")) or now
        if r.get("host") == "relay" or r.get("sessionId") in readable or end <= now - span:
            continue  # the relay agent is no model run
        out["runs"] += 1
        tin, tout = r.get("tokensIn"), r.get("tokensOut")
        if tin is None or tout is None:
            u = side_usage.result_tokens(r.get("result"))
            tin, tout = u[0], u[1]
        if tin is None or tout is None or start <= now - span:
            out["unknown"] += 1
        else:
            out["in"] += tin
            out["out"] += tout
    return out if out["runs"] else None


def phase_done_times(g, ids):
    """phase id -> the first done[] time that closed it (#685; the same keys estimate() matches)."""
    out = {}
    for x in g.get("done") or []:
        if not isinstance(x, dict):
            continue
        at = to_epoch(x.get("at"))
        for key in ("phase", "step", "id"):
            v = x.get(key)
            if at and isinstance(v, str) and v in ids:
                out[v] = min(out.get(v, at), at)
    return out


def estimate(row, evs, entry, finished):
    if row["total"] is None:
        return {"tokens": None, "basis": "no usage to go on"}
    if entry.get("goalState") == "achieved":
        return {"tokens": None, "basis": "its goal is already met"}
    g = _json(entry.get("goalFile")) if entry.get("goalFile") else {}
    ids = [str(p["id"]) for p in g.get("phases") or [] if isinstance(p, dict) and p.get("id")]
    done = {x.get(k) for x in g.get("done") or [] if isinstance(x, dict) for k in ("phase", "step", "id")
            if isinstance(x.get(k), str)}
    n = sum(1 for i in ids if i in done)
    if ids and n == len(ids):
        return {"tokens": None, "basis": "all %d phases are done, only closing is left" % n}
    start = to_epoch(g.get("createdAt")) or None
    used = add(evs, start)
    if n and any(used.values()):
        basis = "%d of %d phases done, the rest at the same cost each" % (n, len(ids))
        times = phase_done_times(g, ids)
        mark = max(times.values()) if len(times) == n else None
        done_cost = add([e for e in evs if e.ts <= mark], start) if mark and (not start or mark > start) else None
        if not done_cost or not any(done_cost.values()):
            # a done phase with no time, or nothing used before the last one: no way to split off the open phase
            return {"tokens": {k: round(v * (len(ids) - n) / n) for k, v in used.items()}, "basis": basis}
        open_so_far = add(evs, mark)
        avg = {k: done_cost[k] / n for k in KINDS}
        fresh = len(ids) - n - 1  # the phases not started; one is open
        rest = {k: round(avg[k] * fresh + max(0, avg[k] - open_so_far[k])) for k in KINDS}
        if open_so_far["out"] > avg["out"]:
            basis += " (the open phase is past the average)"
        return {"tokens": rest, "basis": basis}
    more = [f for f in finished if f["out"] > row["total"]["out"]]
    if len(more) >= MIN_FINISHED:
        return {"tokens": {k: round(statistics.median(max(0, f[k] - row["total"][k]) for f in more)) for k in KINDS},
                "basis": "median of what %d finished lanes used past this point" % len(more)}
    return {"tokens": None, "basis": "no phase done yet and too few finished lanes to compare with"}


def wake_list(name, sids, wakes):
    """[(ts, kind)] oldest first: the turn starts of NAME's sessions, a [fleet] pointer that matches a tick WAKE line in
    its inbox counted as timer (fleet cost doctor C3, issue #853, reads the list; desk_wakes counts it)."""
    inbox = [(to_epoch(r.get("at")), r.get("from")) for r in mesh._parse_lines(mesh._inbox_path(name))
             if isinstance(r, dict) and str(r.get("text") or "").startswith("WAKE (")]
    seen, out = {}, []
    for s in sids:
        seen.update(wakes.get(s, {}))
    for ts, w, frm in sorted(seen.values(), key=lambda x: x[0]):
        if w == "message" and frm:  # tick's cron wake is typed as a pointer too; the inbox line says which it is
            hit = next((i for i in inbox if i[1] == frm and -5 <= ts - i[0] <= 120), None)
            if hit:
                inbox.remove(hit)
                w = "timer"
        out.append((ts, w))
    return out


def desk_wakes(name, sids, wakes):
    out = dict.fromkeys(WAKES, 0)
    for _, w in wake_list(name, sids, wakes):
        out[w] += 1
    return out


def usage_scope():
    """Roster, side runs, and the session owners shared by the usage reports."""
    roster = {n: e for n, e in mesh.load_roster().items() if isinstance(e, dict)}
    sides = [r for r in mesh._parse_lines(os.path.join(mesh.state_dir(), "sides.jsonl")) if isinstance(r, dict)]
    owner = {r["sessionId"]: r.get("parent") for r in sides if r.get("sessionId") and r.get("parent") in roster}
    side_sids = set(owner)
    owner.update({e["session_id"]: n for n, e in roster.items() if e.get("session_id")})
    cx_sids = {e["session_id"] for e in roster.values() if e.get("cli") == "codex" and e.get("session_id")}
    cx_sids |= {r["sessionId"] for r in sides if r.get("host") == "codex" and r.get("sessionId")}
    return roster, sides, owner, side_sids, cx_sids


def out_by_hour(evs, now, hours):
    """Out tokens per clock hour, oldest first, the last entry the hour now is in (#652: the burn pane's sparklines)."""
    top = int(now // HOUR) * HOUR
    out = [0] * hours
    for e in evs:
        i = hours - 1 - int((top - int(e.ts // HOUR) * HOUR) // HOUR)
        if 0 <= i < hours and e.ts <= now:
            out[i] += e.v[KINDS.index("out")]
    return out


MONEY_WINDOW = "last 24 hours"
NOT_COUNTED = ("calls with no price (unknown models, Codex, OpenCode), side runs, Kiro credits, calls made outside "
               "the CLI, other machines, and provider-specific pricing")


def dollars(evs, since, mult):
    """issue #915: the dollar estimate of the calls after SINCE, priced per call (lib/fleet_burn_prices.py) times
    MULT. usd is None (unknown) when no call has a price but some used tokens, never 0; 0.0 is a real zero."""
    usd, unpriced, models, priced = 0.0, 0, set(), False
    for e in evs or ():
        if e.ts <= since:
            continue
        c = prices.cost(e.model, e.v, e.w1h, getattr(e, "parts", None))
        if c is None:
            unpriced += sum(e.v)
            if e.model and sum(e.v):  # a zero-token row (Claude's <synthetic>) costs nothing
                models.add(e.model)
        else:
            usd, priced = usd + c * mult, True
    return {"usd": usd if priced or not unpriced else None, "unpricedTokens": unpriced,
            "unpricedModels": sorted(models)}


def add_dollars(d, by, other, every, now, money):
    """issue #915: money onto a finished report, only when [burn] dollars is on and only for `fleet burn` itself."""
    mult, cap = float(money.get("price_multiplier") or 1.0), float(money.get("daily_cap_usd") or 0) or None
    for r in d["lanes"] + d["desks"]:
        r["estimateUsd24"] = dollars(by.get(r["name"]), now - DAY, mult) if by.get(r["name"]) else {
            "usd": None, "unpricedTokens": 0, "unpricedModels": []}
    d["other"]["estimateUsd24"] = dollars(other, now - DAY, mult)
    t = d["totals"]["estimateUsd24"] = dollars(every, now - DAY, mult)
    usd = t["usd"]
    d["dollars"] = {"estimate": True, "window": MONEY_WINDOW, "multiplier": mult, "pricesAsOf": prices.AS_OF,
                    "source": prices.SOURCE, "usd": usd, "unpricedTokens": t["unpricedTokens"],
                    "dailyCapUsd": cap, "overCap": (usd > cap) if cap and usd is not None else (False if cap else None),
                    "capRatio": usd / cap if cap and usd is not None else None, "notCounted": NOT_COUNTED}
    return d


def day_totals(now, cx_sids, oc_events):
    """totals.d3 and totals.d7 (issue #955): a read of its own over 7 days, the one `fleet burn hourly --since` does
    (Claude transcripts written in the window, Codex rollouts with the archive), so they equal its observed sums. Kept
    apart from the 24-hour read, so rows, other, h1 and h24 stay as they were."""
    until = int(now)
    cl = Claude(now)
    cl.scan(lambda p, sid, helper, mt: mt >= until - WEEK)
    cx, _, _ = codex_read(cx_sids, now, since=until - WEEK, include_archive=True)
    evs = list(cl.msgs.values()) + cx + oc_events
    return {"d%d" % n: add([e for e in evs if until - n * DAY <= e.ts < until]) for n in (3, 7)}


def report(now, hours=0, money=None, days=False, on_error=None):
    """fleet burn's report. hours > 0 (#652, the burn pane) adds outByHour: out tokens per clock hour for that many
    hours, oldest first, to each lane and desk with usage (None without) and to totals. money (issue #915): the
    [burn] settings when dollars is on; only main() passes it, so the info pane never gets money. days (issue #955):
    add totals.d3 and totals.d7, tokens only; only main() asks, so the pane's 30 s refresh keeps its 24-hour read.
    on_error (issue #991, the info pane): called with (name, exception) for a lane or desk whose row fails, it gives
    the words for that row's "error" and the others still report; None (fleet burn): it raises."""
    roster, sides, owner, side_sids, cx_sids = usage_scope()
    cl = Claude(now)
    cl.scan(lambda p, sid, helper, mt: mt > now - DAY)

    def lane_of(sid):
        n = owner.get(sid) or cl.names.get(sid)
        return n if n in roster else None

    # the older sessions of the lanes shown, for their tokens so far
    live = {n for n, e in roster.items() if e.get("status") not in ("parked", "done", "archived")}
    shown = {n for n in live | {lane_of(e.sid) for e in cl.msgs.values()} if n and roster[n].get("role") not in DESK_ROLES}
    for p, sid, helper, mt, _ in cl.files:
        if not helper and p not in cl.read and sid not in owner:
            n = cl.head_name(p)
            if n in shown:
                cl.names[sid] = n
    cl.scan(lambda p, sid, helper, mt: lane_of(sid) in shown)

    cx_events, cx_states, cx_limits = codex_read(cx_sids, now)
    oc_sids = {e["session_id"] for e in roster.values() if e.get("cli") == "opencode" and e.get("session_id")}
    oc_events, oc_known = opencode_read(oc_sids)

    by, other, every = {}, [], list(cl.msgs.values()) + cx_events + oc_events
    for e in every:
        n = lane_of(e.sid)
        (by.setdefault(n, []) if n else other).append(e)
    readable = {e.sid for e in every} & side_sids
    states, lanes, desks = claude_states(), [], []

    def failed(n, e, err):
        return {"name": n, "role": e.get("role"), "cli": e.get("cli") or "claude", "sessions": 0, "h1": None,
                "state": "unknown" if n in live else "parked", "h24": None, "helpers24": None, "activeHours24": None,
                "sides24": None, "why": None, "lastAt": None, "reader": True, "cacheWaste24": None, "total": None,
                "outByHour": None, "error": on_error(n, err)}

    def add_row(n, e):
        evs, desk = by.get(n, []), e.get("role") in DESK_ROLES
        credits = kiro_credits(e) if e.get("cli") == "kiro" else None
        recent = any(x.ts > now - DAY for x in evs) or any(t > now - DAY for t, _ in credits or ())
        if n not in live and not recent:
            return
        if desk and e.get("role") in RETIRED_ROLES and not recent:
            return  # a retired desk's stale row is only a ?
        sid, cli = e.get("session_id"), e.get("cli") or "claude"
        st = ("parked" if n not in live else states.get(sid, "stopped") if cli == "claude"
              else cx_states.get(sid, "unknown") if cli == "codex" else "unknown")
        if e.get("transport") == "acp" and n in live:
            h = _json(os.path.join(mesh.state_dir(), "acp", n + ".status.json"))
            if _pid_alive(h.get("hostPid")):
                st = "working" if h.get("turn") == "busy" else "idle"
        if st == "idle" and any(x.helper and x.ts > now - HELPER_NOW for x in evs):
            st = "working"
        if desk and st == "stopped" and not evs:
            return
        own = {x.sid for x in evs}
        r = {"name": n, "role": e.get("role"), "cli": cli, "state": st, "sessions": len(own - side_sids),
             "h1": add(evs, now - HOUR) if evs else None, "h24": add(evs, now - DAY) if evs else None,
             "helpers24": add(evs, now - DAY, True) if evs else None,
             "activeHours24": len({int((now - x.ts) // HOUR) for x in evs if x.ts > now - DAY}) if evs else None,
             "sides24": side_figures([s for s in sides if s.get("parent") == n], now, DAY, readable), "why": None,
             "lastAt": iso(max(x.ts for x in evs)) if evs else None}  # issue #689: view 1 sorts on it
        r["reader"] = cli in ("claude", "codex") or (cli == "opencode" and sid in oc_known)
        if credits is not None:
            r["credits"] = credit_sums(credits, now)
        if desk and e.get("role") in RETIRED_ROLES:
            r["retired"] = True
        if hours:
            r["outByHour"] = out_by_hour(evs, now, hours) if evs else None
        r["cacheWaste24"] = cache_waste(evs, cl.compacts, now - DAY) if cli == "claude" and evs else None
        if not evs:
            r["why"] = ("no usage in its session yet, or no session file" if r["reader"]
                        else "fleet can't read %s usage: kiro writes credits only, no token counts" % cli
                        if credits else "fleet can't read %s usage: %s: no usage data" % (cli, cli))
        if desk:
            r["wakes24"] = desk_wakes(n, {s for s in cl.wakes if lane_of(s) == n}, cl.wakes) if cli == "claude" else None
            desks.append(r)
        else:
            r["total"] = add(evs) if evs else None
            lanes.append(r)
    for n, e in roster.items():
        try:
            add_row(n, e)
        except Exception as err:
            if on_error is None:
                raise
            (desks if e.get("role") in DESK_ROLES else lanes).append(failed(n, e, err))
    finished = [r["total"] for r in lanes if r["total"] and r["state"] == "parked"
                and roster[r["name"]].get("goalState") == "achieved"]
    for r in lanes:
        try:
            r["estimate"] = ({"tokens": None, "basis": None} if r.get("error") else
                             estimate(r, by.get(r["name"], []), roster[r["name"]], finished) if r["state"] != "parked"
                             else {"tokens": None, "basis": "parked"})
        except Exception as err:
            if on_error is None:
                raise
            r.update(estimate={"tokens": None, "basis": None}, error=on_error(r["name"], err))

    def heat(r):
        h, d = r["h1"] or {}, r["h24"] or {}
        return (r["state"] == "parked", r["state"] != "working", -sum(h.get(k, 0) for k in KINDS if k != "cacheRead"),
                -sum(d.get(k, 0) for k in KINDS if k != "cacheRead"), r["name"])
    recent = [e for e in other if e.ts > now - DAY]
    totals = {"h1": add(every, now - HOUR), "h24": add(every, now - DAY),
              "cacheWaste24": cache_waste(every, cl.compacts, now - DAY)}
    if hours:
        totals["outByHour"] = out_by_hour(every, now, hours)
    if days:
        totals.update(day_totals(now, cx_sids, oc_events))
    shown_claude = [r["name"] for r in lanes + desks if r["cli"] == "claude"]
    backends = claude_backend(shown_claude)
    for r in lanes + desks:
        if r["name"] in backends:
            r["backend"] = backends[r["name"]]
    if not shown_claude:  # no Claude row: the fleet-wide setting alone says which kind the account is
        backends = {None: "proxied"} if (proxied_url(_settings_url()) or proxied_url(os.environ.get(
            "ANTHROPIC_BASE_URL"))) else {}
    d = {"at": iso(now), "lanes": sorted(lanes, key=heat), "desks": sorted(desks, key=heat),
         "other": {"sessions": len({e.sid for e in recent}), "h1": add(recent, now - HOUR), "h24": add(recent)},
         "totals": totals,
         "account": dict({"claude": claude_account(now, backends), "codex": codex_account(cx_limits, now)},
                         **agy_quota.accounts(now, pace))}
    return add_dollars(d, by, recent, every, now, money) if money and money.get("dollars") else d


# ---------------------------------------------------------------- A/B compare (issue #851)

def compare(now, names, hours=None):
    """fleet burn --compare A B: per lane, every call of its sessions (helpers too; with HOURS only the last that many
    hours), tokens per turn (one turn = one model call), per active hour (a clock hour with any call) and per hour of
    its span, the share of cache writes at the 1-hour time to live, and its cache waste. For an A/B such as a 1h cache
    lane against a 5m control. None for a name that is not in the roster."""
    roster, sides, owner, side_sids, cx_sids = usage_scope()
    want = [n for n in names if n in roster]
    if len(want) != len(names):
        return None
    since = now - hours * HOUR if hours else None
    cl = Claude(now)
    for p, sid, helper, mt, _ in cl.files:
        if not helper and sid not in owner:
            n = cl.head_name(p)
            if n in want:
                cl.names[sid] = n

    def lane_of(sid):
        n = owner.get(sid) or cl.names.get(sid)
        return n if n in want else None
    cl.scan(lambda p, sid, helper, mt: lane_of(sid) is not None and (since is None or mt > since))
    cx_events, _, _ = codex_read({s for s in cx_sids if lane_of(s)}, now, usage=True)
    by = {n: [] for n in want}
    for e in list(cl.msgs.values()) + cx_events:
        n = lane_of(e.sid)
        if n:
            by[n].append(e)
    rows = []
    for n in want:
        allev = by[n]
        evs = [e for e in allev if since is None or e.ts > since]
        t = add(evs)
        turns = len(evs)
        active = len({int(e.ts // HOUR) for e in evs})
        span = (max(e.ts for e in evs) - min(e.ts for e in evs)) / HOUR if evs else 0
        cli = roster[n].get("cli") or "claude"
        w = cache_waste(allev, cl.compacts, since) if cli == "claude" and evs else None

        def per(d):
            return {k: round(t[k] / d) for k in KINDS} if d else None
        rows.append({"name": n, "cli": cli, "role": roster[n].get("role"), "turns": turns,
                     "helperTurns": sum(1 for e in evs if e.helper), "activeHours": active,
                     "spanHours": round(span, 2), "tokens": t if evs else None, "perTurn": per(turns),
                     "perActiveHour": per(active), "perSpanHour": per(span if span >= 1 else (1 if evs else 0)),
                     "cacheWrite1hShare": (round(w["cacheWrite1h"] / w["cacheWrite"], 3) if w and w["cacheWrite"]
                                           else None),
                     "cacheWaste": w,
                     "firstAt": iso(min(e.ts for e in evs)) if evs else None,
                     "lastAt": iso(max(e.ts for e in evs)) if evs else None})
    return {"at": iso(now), "hours": hours, "since": iso(since) if since else None, "lanes": rows}


def show_compare(d):
    rows = d["lanes"]
    w = max(12, max(len(r["name"]) for r in rows))
    print("A/B: tokens per turn (one model call) and per hour, %s. Tokens only." % (
        "last %g hours" % d["hours"] if d["hours"] else "every session so far"))
    print("%-26s" % "" + "".join(" %*s" % (w, r["name"]) for r in rows))

    def line(label, f):
        print("%-26s" % label + "".join(" %*s" % (w, f(r)) for r in rows))
    line("turns (helpers)", lambda r: "%d (%d)" % (r["turns"], r["helperTurns"]))
    line("active hours / span", lambda r: "%d / %.1fh" % (r["activeHours"], r["spanHours"]))
    line("c.write at 1h TTL", lambda r: "?" if r["cacheWrite1hShare"] is None else "%d%%" % round(
        100 * r["cacheWrite1hShare"]))
    for key, label in (("perTurn", "per turn"), ("perActiveHour", "per active hour"), ("perSpanHour", "per span hour")):
        for kd, short in zip(KINDS, ("in", "c.write", "c.read", "out")):
            line("%s %s" % (short, label), lambda r, key=key, kd=kd: human(r[key][kd]) if r[key] else "unknown")
    line("total tokens", lambda r: human(sum(r["tokens"].values())) if r["tokens"] else "unknown")
    line("expiry rewrites", lambda r: "?" if not r["cacheWaste"] else "%d, %s" % (
        r["cacheWaste"]["rewrites"], human(r["cacheWaste"]["tokens"])))
    line("compaction rewrites", lambda r: "?" if not r["cacheWaste"] else "%d, %s" % (
        r["cacheWaste"]["compactions"], human(r["cacheWaste"]["compactionTokens"])))


# ---------------------------------------------------------------- text

def human(n):
    return "%.1fM" % (n / 1e6) if n >= 999500 else "%dk" % round(n / 1e3) if n >= 1000 else str(n)


def cells(d):
    return " ".join("%7s" % human(d[k]) for k in KINDS) if d else "%-31s" % "  unknown"


def usd_text(e):
    """issue #915: one money cell, always with the word estimate; unknown when no call had a price, never $0.00."""
    if not e or e["usd"] is None:
        return "unknown"
    u = e["usd"]
    t = "$0" if u == 0 else "<$0.01" if u < 0.005 else "$%.2f" % u
    return t + ("+" if e["unpricedTokens"] else "") + " estimate"


def table(rows, second, title, last, money=False):
    w = max([len(r["name"]) for r in rows] + [len(title)])
    head = " ".join("%7s" % h for h in ("in", "c.write", "c.read", "out"))
    m1, m2 = (" %-16s |" % "dollars, 24h", " %-16s |" % "(estimate)") if money else ("", "")
    print("%-*s %-8s | %-31s | %-31s |%s" % (w, "", "", "last hour", {"total": "so far"}.get(second, "last 24 hours"),
                                             m1))
    print("%-*s %-8s | %s | %s |%s %s" % (w, title, "state", head, head, m2, last[0]))
    for r in rows:
        mc = " %-16s |" % usd_text(r.get("estimateUsd24")) if money else ""
        print("%-*s %-8s | %s | %s |%s %s" % (w, r["name"], r["state"], cells(r["h1"]), cells(r[second]), mc,
                                              last[1](r)))


def money_lines(m):
    """issue #915: the dollar summary under TOTAL. Every line that shows money says estimate."""
    t = {"usd": m["usd"], "unpricedTokens": m["unpricedTokens"]}
    out = ["Dollar estimate, %s: %s at list price x%g (prices as of %s), priced calls only%s. Not counted: %s; "
           "so it is a floor, not a bill." % (m["window"], usd_text(t), m["multiplier"], m["pricesAsOf"],
                                              "; %s tokens have no price" % human(m["unpricedTokens"])
                                              if m["unpricedTokens"] else "", m["notCounted"])]
    cap = m["dailyCapUsd"]
    if cap and m["usd"] is not None and m["overCap"]:
        out.append("WARN dollar estimate for the %s, %s, passes the daily cap of $%.2f (%.1fx cap)" % (
            m["window"], usd_text(t), cap, m["capRatio"]))
    elif cap:
        out.append("Daily cap $%.2f: the %s are at %s (%s)" % (
            cap, m["window"], usd_text(t), "%.2fx cap" % m["capRatio"] if m["capRatio"] is not None else "unknown"))
    return out


def notes(r):
    out = [r["why"]] if r["why"] else []
    if r.get("credits"):
        out.append("kiro credits: %g in 24h, %g so far" % (r["credits"]["h24"], r["credits"]["total"]))
    if r.get("retired"):
        out.append("retired desk")
    if r.get("backend") == "proxied":
        out.append("proxied backend")
    w = waste_text(r.get("cacheWaste24"))
    if w:
        out.append("cache waste 24h: " + w)
    s, h = r["sides24"], r["helpers24"]
    if h and any(h.values()):
        out.append("helpers 24h: %s out" % human(h["out"]))
    if s:
        out.append("+%d side runs 24h: %s in, %s out%s" % (s["runs"], human(s["in"]), human(s["out"]),
                                                          ", %d unknown" % s["unknown"] if s["unknown"] else ""))
    return out


def lane_last(r):
    e = r["estimate"]
    t = e["tokens"]
    if r["state"] == "parked":
        first = "parked"
    elif t:
        first = "~%s in, %s c.write, %s c.read, %s out (%s)" % (tuple(human(t[k]) for k in KINDS) + (e["basis"],))
    else:
        first = "unknown (%s)" % e["basis"]
    return "; ".join([first] + notes(r))


def desk_last(r):
    w = r["wakes24"]
    first = ", ".join("%s %d" % (k, w[k]) for k in WAKES if w[k]) or "none" if w else "unknown"
    hours = "%d/24" % r["activeHours24"] if r["activeHours24"] is not None else "?"
    return "; ".join(["%-5s  %s" % (hours, first)] + notes(r))


def show(d, every):
    lanes = [r for r in d["lanes"] if r["state"] != "parked"]
    parked = [r for r in d["lanes"] if r["state"] == "parked"]
    print("Tokens by kind: in = fresh input, c.write = cache writes, c.read = cache reads, out = output")
    print("%d of %d lanes and %d of %d desks are working now" % (
        sum(r["state"] == "working" for r in lanes), len(lanes), sum(r["state"] == "working" for r in d["desks"]),
        len(d["desks"])))
    print()
    cut = parked if every else parked[:5]
    money = "dollars" in d
    if lanes or cut:
        table(lanes + cut, "total", "LANES", ("still expected (estimate)", lane_last), money)
        if len(parked) > len(cut):
            print("+%d more parked lanes with use in the last 24 hours (--all)" % (len(parked) - len(cut)))
    else:
        print("No lanes with use to show.")
    if d["desks"]:
        print()
        table(d["desks"], "h24", "DESKS", ("hours active, wakes in 24h", desk_last), money)
    print()
    o = d["other"]
    table([{"name": "all", "state": "", "h1": d["totals"]["h1"], "h24": d["totals"]["h24"], "n": "lanes, desks, other",
            "estimateUsd24": d["totals"].get("estimateUsd24")},
           {"name": "other", "state": "", "h1": o["h1"], "h24": o["h24"],
            "n": "%d sessions that belong to no lane" % o["sessions"], "estimateUsd24": o.get("estimateUsd24")}],
          "h24", "TOTAL", ("", lambda r: r["n"]), money)
    t = d["totals"]
    if "d3" in t:
        print("3d/7d all: last 3 days %s; last 7 days %s" % tuple(
            ", ".join("%s %s" % (human(t[n][x]), x if x in ("in", "out") else "c." + x[5:].lower()) for x in KINDS)
            for n in ("d3", "d7")))
    print("Claude rows are a floor: Claude Code writes no usage for some background calls (roughly 10 to 30% is missing).")
    for ln in money_lines(d["dollars"]) if money else ():
        print(ln)
    w = d["totals"].get("cacheWaste24")
    if w and w["turns"]:
        print("Cache waste, last 24 hours (a write of over half the context after a gap past the cache's 5m or 1h time to "
              "live): %s" % (waste_text(w) or "none"))
    print()
    for n, a in sorted(d["account"].items()):
        if a is None:
            continue
        if a.get("kind") == "proxied":
            print("%s weekly limit: none (proxied: no plan limit)" % n)
            continue
        if a["usedPercent"] is None:
            print("%s weekly limit: unknown (%s)" % (n, a["why"]))
            continue
        five = "" if a.get("fiveHourLeftPercent", False) is False else "; 5-hour limit: %s left" % (
            "?" if a["fiveHourLeftPercent"] is None else "%g%%" % a["fiveHourLeftPercent"])
        if a.get("stale"):
            print("%s weekly limit: %g%% used at the last reading (read %s, %dh ago, before the %s reset): stale" % (
                n, a["usedPercent"], a["readAt"], a["ageSecs"] // HOUR, a["resetsAt"]))
            continue
        if a.get("atReset") is None:  # agy: a share with no reset time yet
            print("%s weekly limit: %g%% used (read %s), resets ? (%s)%s" % (n, a["usedPercent"], a["readAt"],
                                                                           a["basis"], five))
            continue
        print("%s weekly limit: %g%% used (read %s), resets %s; %s (estimate: %g%% at the reset, %s)" % (
            n, a["usedPercent"], a["readAt"], a["resetsAt"], "lasts until then" if a["lasts"] else "runs out before then",
            a["atReset"], a["basis"]) + five)


USAGE = ("usage: fleet burn [--all] [--json]   (read-only: tokens per lane and desk, no model call)\n"
         "       totals add d3 and d7: tokens of the last 3 and 7 days, as `fleet burn hourly --since` counts (#955)\n"
         "       fleet burn --compare LANE_A LANE_B [--hours N] [--json]   (A/B: tokens per turn and per hour, #851)\n"
         "       fleet burn hourly|top|weekly --help\n"
         "       fleet burn kiro record --help   (save Kiro's plan reading for the info pane, #743)\n"
         "       roles.toml [burn] dollars = true adds a dollar estimate (off by default, #915)")


def main_compare(argv, now):
    rest, names, hours, js = list(argv), [], None, False
    rest.remove("--compare")
    while rest:
        a = rest.pop(0)
        if a == "--json":
            js = True
        elif a == "--hours" and rest:
            try:
                hours = float(rest.pop(0))
            except ValueError:
                hours = -1
            if not (hours > 0 and math.isfinite(hours)):
                print("fleet burn --compare: --hours takes a number above 0", file=sys.stderr)
                return 2
        elif a.startswith("-"):
            print(USAGE, file=sys.stderr)
            return 2
        else:
            names.append(a)
    if len(names) < 2:
        print("fleet burn --compare: name two lanes (or more)\n" + USAGE, file=sys.stderr)
        return 2
    d = compare(now, names, hours)
    if d is None:
        roster = mesh.load_roster()
        print("fleet burn --compare: not in the roster: %s" % ", ".join(n for n in names if n not in roster),
              file=sys.stderr)
        return 2
    if js:
        print(json.dumps(d, indent=1))
    else:
        show_compare(d)
    return 0


def main(argv):
    if argv[:2] == ["kiro", "record"]:  # issue #743: Kiro's plan reading for view 5 (kiro-cli /usage, no model call)
        import fleet_kiro_usage

        return fleet_kiro_usage.main(argv[2:], to_epoch(os.environ.get("FLEET_BURN_NOW")) or time.time())
    if argv and argv[0] in ("hourly", "top", "weekly"):
        import fleet_token_reports

        return fleet_token_reports.main(argv, to_epoch(os.environ.get("FLEET_BURN_NOW")) or time.time())
    now = to_epoch(os.environ.get("FLEET_BURN_NOW")) or time.time()
    if "--compare" in argv:
        return main_compare(argv, now)
    if any(a not in ("--json", "--all") for a in argv):
        ok = argv in (["-h"], ["--help"], ["help"])
        print(USAGE, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 2
    import fleet_roles

    money = fleet_roles.burn_settings()  # issue #915: [burn] in roles.toml; off (the kit default) changes nothing
    d = report(now, money=money if money.get("dollars") else None, days=True)
    if "--json" in argv:
        print(json.dumps(d, indent=1))
    else:
        show(d, "--all" in argv)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(0)
