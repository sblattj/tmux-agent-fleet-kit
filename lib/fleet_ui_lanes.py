#!/usr/bin/env python3
"""GET /api/v1/lanes (docs/ui/api-v1.md, "Lanes and desks", refs #124). Owner: build lane api-lanes.

One call answers: which roster entry fills each desk slot, and for every desk plus every live worker its status
(live, parked, gone), activity (waiting, working, idle, unknown), unread count, view, home-free dir and the newest
transcript timestamp. Reads only the state dir and projects root on ctx, plus tmux (one list-panes, then one
capture-pane per live pane that is not already waiting). Writes nothing. The router (lib/fleet_ui_api.py) adds `rev`
and the ETag; nothing in the body depends on the clock, so an unchanged fleet answers 304.

Python 3.9+ stdlib only.
"""
import datetime
import glob
import json
import os
import re
import subprocess

import fleet_pane_owner
import fleet_pane_turn
import fleet_rows

STUBS = ()

DESKS = ("auth", "route", "decide", "watch", "browse", "learn", "listen", "outbox", "inbox")
TAIL_BYTES = 256 * 1024  # how much of a transcript's end is read for lastAt
HEAD_BYTES = 64 * 1024  # how much of a transcript's start is read for its agent-name / custom-title
_TS = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
_HOME = re.compile(r"^/(?:home|Users)/[^/]+(?=/|$)")


# ---------------------------------------------------------------- small readers

def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data
    except (OSError, ValueError):
        return None


def _lines(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [ln for ln in f.read().split("\n") if ln.strip()]
    except OSError:
        return []


def _roster(ctx):
    data = _read_json(ctx.path("roster.json"))
    if not isinstance(data, dict):
        return []
    out = []
    for key, e in data.items():
        if isinstance(e, dict):
            e = dict(e)
            e.setdefault("name", key)
            if isinstance(e.get("name"), str) and e["name"]:
                out.append(e)
    return out


def _ts(v):
    """A sortable UTC datetime for an ISO timestamp, or None. String order is wrong ("...00Z" > "...00.5Z")."""
    if not isinstance(v, str) or not v:
        return None
    s = v.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    m = re.match(r"^(.*T\d\d:\d\d:\d\d)\.(\d+)(.*)$", s)
    if m:  # Python 3.8's fromisoformat takes only 3 or 6 fraction digits
        s = "%s.%s%s" % (m.group(1), (m.group(2) + "000000")[:6], m.group(3))
    try:
        d = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d.astimezone(datetime.timezone.utc)


_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def _at_key(e):
    return _ts(e.get("at")) or _EPOCH


def _home_free(path):
    """dir with the home directory shown as ~ (the hub's own $HOME first, then any /home/<u> or macOS home)."""
    if not isinstance(path, str) or not path:
        return None
    home = os.path.expanduser("~").rstrip("/")
    if home and home != "/" and (path == home or path.startswith(home + "/")):
        return "~" + path[len(home):]
    return _HOME.sub("~", path, count=1)


# ---------------------------------------------------------------- desks

def desks(entries):
    """slot -> the name of the roster entry with that role: live first, then the newest `at`; None when empty."""
    out = {}
    for slot in DESKS:
        cands = [e for e in entries if e.get("role") == slot]
        cands.sort(key=lambda e: (e.get("status") == "live", _at_key(e)), reverse=True)
        out[slot] = cands[0]["name"] if cands else None
    return out


def retired(ctx, entries):
    """The slots of the desks that are gone from this fleet (#984, fleet_desks_retired.gone, read from ctx.state). An
    empty slot alone does not say: a retired desk keeps its roster row. With a damaged desks-off.json nothing starts
    the four old desks, so all four."""
    import fleet_desks_retired as fdr
    path = ctx.path("desks-off.json")
    off = _read_json(path) if os.path.exists(path) else {}
    if not isinstance(off, dict):
        return [d.lower() for d in fdr.RETIRED]
    names = set(e["name"] for e in entries)
    return [d.lower() for d in fdr.RETIRED if fdr.gone(d, names, off)]


# ---------------------------------------------------------------- unread

def unread(ctx, name):
    return len(unread_rows(ctx, name))


def unread_rows(ctx, name):
    """Inbox lines past the cursor (fleet_mesh.read_cursor), less those that already reached the lane natively
    (fleet_mesh._delivered, issue #70), so the pill agrees with `fleet` and peer_inbox. Read from ctx.state."""
    inbox = ctx.path("inbox")
    try:
        with open(os.path.join(inbox, "%s.cursor" % name)) as f:
            cur = int(f.read().strip() or 0)
    except (OSError, ValueError):
        cur = 0
    done = set(_lines(os.path.join(inbox, "%s.native" % name)))
    delivered = getattr(ctx.mesh, "_delivered", None)
    out = []
    for ln in _lines(os.path.join(inbox, "%s.jsonl" % name))[max(cur, 0):]:
        try:
            rec = json.loads(ln)
        except ValueError:
            rec = {}
        if not isinstance(rec, dict):
            rec = {}
        if delivered and delivered(rec, done):
            continue
        out.append(rec)
    return out


# ---------------------------------------------------------------- calls (waiting)

def _waiting_on(ctx):
    """Names that have an open call on DECIDE's list (the `from` of each open row of decisions.jsonl)."""
    out = set()
    from fleet_mesh import decisions

    try:
        rows = decisions(path=ctx.path("decisions.jsonl"), repair=False)
    except (OSError, ValueError):
        return out
    for row in rows:
        if isinstance(row, dict) and row.get("status") == "open" and isinstance(row.get("from"), str):
            out.add(row["from"])
    return out


# ---------------------------------------------------------------- tmux

def _tmux(ctx, *args):
    argv = ctx.mesh._tmux_argv(*args) if hasattr(ctx.mesh, "_tmux_argv") else ["tmux"] + list(args)
    try:
        p = fleet_rows.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return p.stdout if p.returncode == 0 else None


# ---------------------------------------------------------------- transcript lastAt

_TAIL_CACHE = {}  # path -> ((mtime_ns, size), lastAt)
_NAME_CACHE = {}  # (projects root, lane name) -> ((path, mtime_ns, size) or None, scanned dir signature)


def _sig(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _session_file(projects, sid):
    if not isinstance(sid, str) or not re.match(r"^[A-Za-z0-9._-]+$", sid):
        return None
    hits = [p for p in glob.glob(os.path.join(glob.escape(projects), "*", sid + ".jsonl")) if os.path.isfile(p)]
    if not hits:
        return None
    return max(hits, key=lambda p: os.stat(p).st_mtime_ns)


def _names_in(path):
    """The agent-name / custom-title values recorded in a transcript's first HEAD_BYTES."""
    out = set()
    try:
        with open(path, "rb") as f:
            head = f.read(HEAD_BYTES).decode("utf-8", "replace")
    except OSError:
        return out
    for ln in head.split("\n"):
        if '"agent-name"' not in ln and '"custom-title"' not in ln:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if isinstance(rec, dict):
            for k in ("agentName", "customTitle"):
                if isinstance(rec.get(k), str):
                    out.add(rec[k])
    return out


def _by_name(projects, name):
    """The newest .jsonl in any project dir naming this lane (agent-name or custom-title), cached until a file in
    the projects root is added, removed or changes."""
    files = glob.glob(os.path.join(glob.escape(projects), "*", "*.jsonl"))
    sig = tuple(sorted((p,) + (_sig(p) or (0, 0)) for p in files))
    key = (projects, name)
    hit = _NAME_CACHE.get(key)
    if hit and hit[1] == sig:
        return hit[0]
    best = None
    for p in files:
        if name in _names_in(p):
            s = _sig(p)
            if s and (best is None or s[0] > best[1]):
                best = (p, s[0])
    found = best[0] if best else None
    _NAME_CACHE[key] = (found, sig)
    return found


def transcript_file(ctx, entry):
    """The lane's Claude transcript: <projects>/*/<sessionId>.jsonl, else (claude lanes only) the newest file whose
    agent-name or custom-title equals the lane name. None when there is none."""
    projects = ctx.projects
    if not projects or not os.path.isdir(projects):
        return None
    p = _session_file(projects, entry.get("session_id"))
    if p or entry.get("cli", "claude") != "claude":
        return p
    return _by_name(projects, entry["name"])


def last_at(path):
    """The newest "timestamp" in the last TAIL_BYTES of the transcript, as written there, or None."""
    if not path:
        return None
    sig = _sig(path)
    if sig is None:
        return None
    hit = _TAIL_CACHE.get(path)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        with open(path, "rb") as f:
            f.seek(max(0, sig[1] - TAIL_BYTES))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    best, best_d = None, None
    for v in _TS.findall(tail):
        d = _ts(v)
        if d is not None and (best_d is None or d > best_d):
            best, best_d = v, d
    _TAIL_CACHE[path] = (sig, best)
    return best


def _no_pane_alive(name):
    """A lane with no pane runs while its ACP host answers, or while the TUI it was handed off to runs: the same test
    fleet ls uses. The row's pid is not asked, so a reused one can't keep a dead lane alive."""
    import fleet_acp_handoff  # lazy, as in fleet-lifecycle
    import fleet_acp_host
    try:
        # a short wait: the app asks every 1.5 s, and a frozen host must not hold up the whole list for 3 s each
        return fleet_acp_host.alive(name, 1.0) or fleet_acp_handoff.handoff_live(name)
    except Exception:  # a damaged handoff file is one lane's problem, never the whole list's
        return False


# ---------------------------------------------------------------- the endpoint

def lanes(ctx):
    """(200, {"desks": {...}, "retired": [...], "lanes": [...]}) per api-v1.md "Lanes and desks"."""
    entries = _roster(ctx)
    slots = desks(entries)
    desk_names = set(n for n in slots.values() if n)
    shown = [e for e in entries
             if e["name"] in desk_names or (e.get("role") not in DESKS and e.get("status") == "live")]
    shown.sort(key=_at_key)
    snap = fleet_pane_owner.snapshot()
    waiting = _waiting_on(ctx)
    out = []
    for e in shown:
        name, pane, cli = e["name"], e.get("pane") or None, e.get("cli") or "claude"
        if e.get("status") != "live":
            status = "parked"
        elif not pane and e.get("transport") == "acp":
            status = "live" if _no_pane_alive(name) else "gone"
        elif snap and fleet_pane_owner.state(name, pane, snap, state_path=ctx.state) in fleet_pane_owner.ALIVE:
            status = "live"
        else:
            status = "gone"
        if status != "live":
            activity = "waiting" if name in waiting else "unknown"
        elif name in waiting:
            activity = "waiting"
        elif not pane:  # issue #836: a desk adopted by pid has no pane to read
            activity = "unknown"
        else:
            text = _tmux(ctx, "capture-pane", "-p", "-t", pane)
            activity = "unknown" if text is None else ("working" if fleet_pane_turn.in_turn(text, cli) else "idle")
        out.append({
            "name": name,
            "role": e.get("role") or "worker",
            "cli": cli,
            "status": status,
            "activity": activity,
            "unread": unread(ctx, name),
            "pane": pane,
            "view": "chat" if cli == "claude" else "terminal",
            "sessionId": e.get("session_id") or None,
            "laneId": e.get("laneId") or None,
            "dir": _home_free(e.get("dir")),
            "at": e.get("at"),
            "lastAt": last_at(transcript_file(ctx, e)),
        })
    return 200, {"desks": slots, "retired": retired(ctx, entries), "lanes": out}
