"""fleet burn (issue #415): token use per lane and desk, now and over the last 24 hours, with a labelled estimate of
what is left. Read-only, no model call, tokens only (never money), and no message text is printed.

  fleet burn [--all] [--json]    --all also lists every parked lane with use in the last 24 hours (default: the top 5)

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
opencode, kiro, agy: no usage reader, so the row says unknown. null in --json is unknown; 0 is a real zero.
Side runs (sides.jsonl) without a readable session add their own in/out figure, which has no cache split; one that
  started before the window can't be split by time and counts as unknown.

State: working (a turn runs, or a helper used tokens in the last 2 minutes), waiting (a dialog), idle, parked,
  stopped (no live process), unknown.
Estimate of what a live lane still uses, first basis that fits: (1) its goal file: tokens since createdAt * phases left /
  phases done; (2) the median of what finished lanes (goal achieved, parked, used in the last 24 hours) used beyond this
  lane's output so far, from at least 5 of them; (3) unknown.
Wakes of a desk in the last 24 hours: timer (a cron wake, or Claude's own schedule), message (a peer), feed (a background
  task or monitor), human (typed).
Account: Codex writes its weekly share into the rollouts. Claude Code gives it only to the status line command: save
  that JSON (or its rate_limits) as $FLEET_STATE/claude-limits.json, or name a file in $FLEET_BURN_LIMITS. Else unknown.

Clock: $FLEET_BURN_NOW (ISO) overrides now, for tests.
"""
import glob
import json
import math
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_mesh as mesh  # noqa: E402
import fleet_side_usage as side_usage  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

KINDS = ("in", "cacheWrite", "cacheRead", "out")
CLAUDE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
DESK_ROLES = ("route", "decide", "auth", "watch", "learn", "browse", "listen", "outbox", "inbox")
HOUR, DAY, WEEK = 3600, 86400, 604800
HELPER_NOW = 120      # a helper that used tokens this recently is still running
HEAD_BYTES = 65536    # an older transcript names its lane in here
MIN_FINISHED = 5
WAKES = ("timer", "message", "feed", "human")
POINTER = "[fleet] message from "


def _num(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _claude_home():
    return os.environ.get("FLEET_CLAUDE_HOME") or os.path.join(os.path.expanduser("~"), ".claude")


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
    """One API call: when, the four kinds, its session, and whether a helper made it."""
    __slots__ = ("ts", "v", "sid", "helper")

    def __init__(self, ts, v, sid, helper):
        self.ts, self.v, self.sid, self.helper = ts, v, sid, helper


# ---------------------------------------------------------------- Claude transcripts

class Claude:
    def __init__(self, now):
        self.now = now
        self.msgs, self.names, self.wakes, self.read = {}, {}, {}, set()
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
        with open(path, "rb") as f:
            for ln in f:
                if b'"usage"' in ln and b'"assistant"' in ln:
                    self._usage(ln, sid, helper)
                elif helper:
                    continue
                elif b'"agent-name"' in ln or b'"custom-title"' in ln:
                    r = self._rec(ln)
                    n = {"agent-name": r.get("agentName"), "custom-title": r.get("customTitle")}.get(r.get("type"))
                    if isinstance(n, str) and n:
                        self.names[sid] = n
                elif b'"user"' in ln and b'"tool_result"' not in ln:
                    self._wake(ln, sid)

    @staticmethod
    def _rec(ln):
        try:
            r = json.loads(ln.decode("utf-8", "replace"))
        except ValueError:
            return {}
        return r if isinstance(r, dict) else {}

    def _usage(self, ln, sid, helper):
        r = self._rec(ln)
        m = r.get("message")
        if r.get("type") != "assistant" or not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
            return
        ts, key = to_epoch(r.get("timestamp")), m.get("id") or r.get("uuid")
        v = [_num(m["usage"].get(k)) for k in CLAUDE_KEYS]
        its = m["usage"].get("iterations")
        for it in its if isinstance(its, list) else ():  # the top level sums only the `message` ones, not an advisor call
            if isinstance(it, dict) and it.get("type") not in (None, "message"):
                v = [a + _num(it.get(k)) for a, k in zip(v, CLAUDE_KEYS)]
        if not ts or not key or not any(v):
            return
        e = self.msgs.get(key)
        if e is None:
            self.msgs[key] = Event(ts, v, sid, helper)
        else:
            e.v = [max(a, b) for a, b in zip(e.v, v)]
            e.ts = min(e.ts, ts)

    def _wake(self, ln, sid):
        """Remember what started a turn: (ts, kind, sender of a [fleet] pointer). The text itself is dropped here."""
        r = self._rec(ln)
        ts = to_epoch(r.get("timestamp"))
        if r.get("type") != "user" or r.get("isSidechain") or ts <= self.now - DAY or not r.get("uuid"):
            return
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
            return  # a hook, a local command's output, a compaction summary: no wake
        self.wakes.setdefault(sid, {})[r["uuid"]] = (ts, w, frm)

    def head_name(self, path):
        try:
            with open(path, "rb") as f:
                head = f.read(HEAD_BYTES)
        except OSError:
            return None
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
    prev = [0, 0, 0, 0]
    with open(path, "rb") as f:
        for ln in f:
            if not any(b in ln for b in (b'"token_count"', b'"task_', b'"turn_')):
                continue
            r = Claude._rec(ln)
            p = r.get("payload")
            if not isinstance(p, dict):
                continue
            ts, t = to_epoch(r.get("timestamp")), p.get("type")
            if t in ("task_started", "turn_started"):
                states[me] = "working"
            elif t in ("task_complete", "turn_complete", "turn_aborted"):
                states[me] = "idle"
            if t != "token_count":
                continue
            lim = p.get("rate_limits")
            for w in (lim.get("primary"), lim.get("secondary")) if isinstance(lim, dict) else ():
                if isinstance(w, dict) and w.get("window_minutes") == WEEK // 60:
                    sample = limit_sample(ts, w.get("used_percent"), w.get("resets_at"))
                    if sample:
                        limits.append(sample)
            if not usage:
                continue
            info = p.get("info")
            tot = info.get("total_token_usage") if isinstance(info, dict) else None
            if not isinstance(tot, dict) or not ts:
                continue
            cw, cr = _num(tot.get("cache_write_input_tokens")), _num(tot.get("cached_input_tokens"))
            cur = [max(0, _num(tot.get("input_tokens")) - cr - cw), cw, cr, _num(tot.get("output_tokens"))]
            if cur[3] < prev[3] or cur[2] < prev[2]:
                prev = [0, 0, 0, 0]  # the running total started over
            d = [max(0, a - b) for a, b in zip(cur, prev)]
            prev = cur
            if any(d):
                events.append(Event(ts, d, top or "codex:" + me, top is not None and me != top))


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
    if used is None or not resets or resets <= now:
        return {"usedPercent": None, "why": "the last reading is from before the weekly reset" if resets else "no reading"}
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


def claude_limit_sample():
    p = os.environ.get("FLEET_BURN_LIMITS") or os.path.join(mesh.state_dir(), "claude-limits.json")
    try:
        return statusline_sample(_json(p), os.path.getmtime(p))
    except OSError:
        return None


def claude_account(now):
    sample = claude_limit_sample()
    if sample is None:
        return {"usedPercent": None, "why": "Claude Code gives it only to the status line; see README, Token burn"}
    at, used, resets = sample
    return pace(used, at, resets, now)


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
    used = add(evs, to_epoch(g.get("createdAt")) or None)
    if n and any(used.values()):
        return {"tokens": {k: round(v * (len(ids) - n) / n) for k, v in used.items()},
                "basis": "%d of %d phases done, the rest at the same cost each" % (n, len(ids))}
    more = [f for f in finished if f["out"] > row["total"]["out"]]
    if len(more) >= MIN_FINISHED:
        return {"tokens": {k: round(statistics.median(max(0, f[k] - row["total"][k]) for f in more)) for k in KINDS},
                "basis": "median of what %d finished lanes used past this point" % len(more)}
    return {"tokens": None, "basis": "no phase done yet and too few finished lanes to compare with"}


def desk_wakes(name, sids, wakes):
    inbox = [(to_epoch(r.get("at")), r.get("from")) for r in mesh._parse_lines(mesh._inbox_path(name))
             if isinstance(r, dict) and str(r.get("text") or "").startswith("WAKE (")]
    out, seen = dict.fromkeys(WAKES, 0), {}
    for s in sids:
        seen.update(wakes.get(s, {}))
    for ts, w, frm in sorted(seen.values(), key=lambda x: x[0]):
        if w == "message" and frm:  # tick's cron wake is typed as a pointer too; the inbox line says which it is
            hit = next((i for i in inbox if i[1] == frm and -5 <= ts - i[0] <= 120), None)
            if hit:
                inbox.remove(hit)
                w = "timer"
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


def report(now, hours=0):
    """fleet burn's report. hours > 0 (#652, the burn pane) adds outByHour: out tokens per clock hour for that many
    hours, oldest first, to each lane and desk with usage (None without) and to totals."""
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

    by, other, every = {}, [], list(cl.msgs.values()) + cx_events
    for e in every:
        n = lane_of(e.sid)
        (by.setdefault(n, []) if n else other).append(e)
    readable = {e.sid for e in every} & side_sids
    states, lanes, desks = claude_states(), [], []
    for n, e in roster.items():
        evs, desk = by.get(n, []), e.get("role") in DESK_ROLES
        if n not in live and not any(x.ts > now - DAY for x in evs):
            continue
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
            continue
        own = {x.sid for x in evs}
        r = {"name": n, "role": e.get("role"), "cli": cli, "state": st, "sessions": len(own - side_sids),
             "h1": add(evs, now - HOUR) if evs else None, "h24": add(evs, now - DAY) if evs else None,
             "helpers24": add(evs, now - DAY, True) if evs else None,
             "activeHours24": len({int((now - x.ts) // HOUR) for x in evs if x.ts > now - DAY}) if evs else None,
             "sides24": side_figures([s for s in sides if s.get("parent") == n], now, DAY, readable), "why": None}
        if hours:
            r["outByHour"] = out_by_hour(evs, now, hours) if evs else None
        if not evs:
            r["why"] = ("no usage in its session yet, or no session file" if cli in ("claude", "codex")
                        else "fleet can't read %s usage" % cli)
        if desk:
            r["wakes24"] = desk_wakes(n, {s for s in cl.wakes if lane_of(s) == n}, cl.wakes) if cli == "claude" else None
            desks.append(r)
        else:
            r["total"] = add(evs) if evs else None
            lanes.append(r)
    finished = [r["total"] for r in lanes if r["total"] and r["state"] == "parked"
                and roster[r["name"]].get("goalState") == "achieved"]
    for r in lanes:
        r["estimate"] = (estimate(r, by.get(r["name"], []), roster[r["name"]], finished) if r["state"] != "parked"
                         else {"tokens": None, "basis": "parked"})

    def heat(r):
        h, d = r["h1"] or {}, r["h24"] or {}
        return (r["state"] == "parked", r["state"] != "working", -sum(h.get(k, 0) for k in KINDS if k != "cacheRead"),
                -sum(d.get(k, 0) for k in KINDS if k != "cacheRead"), r["name"])
    recent = [e for e in other if e.ts > now - DAY]
    totals = {"h1": add(every, now - HOUR), "h24": add(every, now - DAY)}
    if hours:
        totals["outByHour"] = out_by_hour(every, now, hours)
    return {"at": iso(now), "lanes": sorted(lanes, key=heat), "desks": sorted(desks, key=heat),
            "other": {"sessions": len({e.sid for e in recent}), "h1": add(recent, now - HOUR), "h24": add(recent)},
            "totals": totals,
            "account": {"claude": claude_account(now), "codex": codex_account(cx_limits, now)}}


# ---------------------------------------------------------------- text

def human(n):
    return "%.1fM" % (n / 1e6) if n >= 999500 else "%dk" % round(n / 1e3) if n >= 1000 else str(n)


def cells(d):
    return " ".join("%7s" % human(d[k]) for k in KINDS) if d else "%-31s" % "  unknown"


def table(rows, second, title, last):
    w = max([len(r["name"]) for r in rows] + [len(title)])
    head = " ".join("%7s" % h for h in ("in", "c.write", "c.read", "out"))
    print("%-*s %-8s | %-31s | %-31s |" % (w, "", "", "last hour", {"total": "so far"}.get(second, "last 24 hours")))
    print("%-*s %-8s | %s | %s | %s" % (w, title, "state", head, head, last[0]))
    for r in rows:
        print("%-*s %-8s | %s | %s | %s" % (w, r["name"], r["state"], cells(r["h1"]), cells(r[second]), last[1](r)))


def notes(r):
    out = [r["why"]] if r["why"] else []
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
    if lanes or cut:
        table(lanes + cut, "total", "LANES", ("still expected (estimate)", lane_last))
        if len(parked) > len(cut):
            print("+%d more parked lanes with use in the last 24 hours (--all)" % (len(parked) - len(cut)))
    else:
        print("No lanes with use to show.")
    if d["desks"]:
        print()
        table(d["desks"], "h24", "DESKS", ("hours active, wakes in 24h", desk_last))
    print()
    o = d["other"]
    table([{"name": "all", "state": "", "h1": d["totals"]["h1"], "h24": d["totals"]["h24"], "n": "lanes, desks, other"},
           {"name": "other", "state": "", "h1": o["h1"], "h24": o["h24"],
            "n": "%d sessions that belong to no lane" % o["sessions"]}], "h24", "TOTAL", ("", lambda r: r["n"]))
    print("Claude rows are a floor: Claude Code writes no usage for some background calls (roughly 10 to 30% is missing).")
    print()
    for n, a in sorted(d["account"].items()):
        if a is None:
            continue
        if a["usedPercent"] is None:
            print("%s weekly limit: unknown (%s)" % (n, a["why"]))
            continue
        print("%s weekly limit: %g%% used (read %s), resets %s; %s (estimate: %g%% at the reset, %s)" % (
            n, a["usedPercent"], a["readAt"], a["resetsAt"], "lasts until then" if a["lasts"] else "runs out before then",
            a["atReset"], a["basis"]))


def main(argv):
    if argv and argv[0] in ("hourly", "top", "weekly"):
        import fleet_token_reports

        return fleet_token_reports.main(argv, to_epoch(os.environ.get("FLEET_BURN_NOW")) or time.time())
    if any(a not in ("--json", "--all") for a in argv):
        ok = argv in (["-h"], ["--help"], ["help"])
        print("usage: fleet burn [--all] [--json]   (read-only: tokens per lane and desk, no model call)\n"
              "       fleet burn hourly|top|weekly --help",
              file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 2
    d = report(to_epoch(os.environ.get("FLEET_BURN_NOW")) or time.time())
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
