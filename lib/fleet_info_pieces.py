"""The info pane's status line pieces (issue #659): what a lane's own status line shows, read for every lane at once.

A lane's status line gets its facts from the JSON its CLI pipes to it. The info pane has no such pipe, so each piece
reads a source the kit can see for every lane. Read-only, no model call, tokens only (never money).

  piece      scope      what it shows                                    source
  workspace  session    the lane's dir and branch, +staged ~modified ?new  transcript cwd and gitBranch, git status
  model      session    model, effort and permission mode                 last assistant message.model, effort, mode
  subagents  session    live subagents                                    helper transcripts written in the last 5 min
  queue      session    unread inbox messages                             the lane's fleet inbox
  confirm    session    a dialog waiting on an answer                     Claude's own session status (waiting)
  context    session    context used, as tokens and % of the window      last assistant usage (in + cache read + write)
  tokens     session    in and out so far and the cache hit share         the burn report's so-far kinds
  sandbox    session    sandboxed or not                                  transcript `sandboxed`, when the CLI writes it
  quota      fleet      5h and 7d used per account                        5h: `ach quota --json` when on PATH; 7d:
                                                                          fleet_usage_subs.weekly(), the one weekly
                                                                          reader (the later of ach's and the kit's)
  account    fleet      the active account                                the account vault's config.json, when present
  accounts   fleet      7d used on the other vaulted accounts             the account vault's usage.json, when present

  tasks, artifacts, vim  session  only in a lane's own status line JSON: kept (Q974), they show ? until a source exists

FRAME lists the structure A pieces (header lines, view bar, rows and details per view, status and key lines). Each
piece, status line or frame, has its own switch: roles.toml `info_pieces_off = ["sandbox", ...]` turns those pieces
off; every piece is on by default (Q974: the human kept all of them, to drop one later with one setting). $FLEET_INFO_PIECES_OFF (comma list) overrides the file, for tests. ? means unknown, never zero.

Paths: $FLEET_CLAUDE_HOME (else ~/.claude) for transcripts and sessions; the account vault is $FLEET_ACCOUNT_VAULT,
else $MACSUB_HOME, else ~/.macsub; `ach` is found on PATH ($FLEET_INFO_ACH names another binary, empty turns it off).
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

PIECES = {  # id -> (scope, label, one line on what it shows); order is the order they draw in
    "quota": ("fleet", "quota", "5h and 7d used per account, with the time to the reset"),
    "account": ("fleet", "account", "the account vault's active account"),
    "accounts": ("fleet", "accounts", "7d used on the other vaulted accounts"),
    "workspace": ("session", "where", "the lane's dir and branch, +staged ~modified ?new files"),
    "model": ("session", "model", "model, effort and permission mode"),
    "subagents": ("session", "subagents", "subagents live now"),
    "queue": ("session", "queue", "unread fleet inbox messages waiting for the lane"),
    "confirm": ("session", "confirm", "a permission or other dialog waiting on an answer"),
    "context": ("session", "context", "context used, tokens and % of the model's window"),
    "tokens": ("session", "tokens", "in and out so far, and the cache hit share of all input"),
    "sandbox": ("session", "sandbox", "whether the lane runs sandboxed"),
    # issue #659, Q974: tasks, artifacts and vim mode are only in a lane's own status line JSON; kept, they show ?
    "tasks": ("session", "tasks", "background tasks the lane runs (no kit source yet: ?)"),
    "artifacts": ("session", "artifacts", "artifacts the lane made (no kit source yet: ?)"),
    "vim": ("session", "vim", "the lane's editor mode (no kit source yet: ?)"),
}
# The frame's own pieces (structure A, Q975; every one kept in Q974), each a switch in info_pieces_off like the above.
FRAME = {
    "oneglance": ("simple", "open on the simple mode's one-glance view (d: dev mode, the five views); off: dev mode"),
    "focusbar": ("header", "the top row: a black on yellow FOCUSED bar while the pane has focus, blank otherwise"),
    "header1": ("header", "header line 1: fleet 1h and 24h out, WEEK left per account, clock"),
    "header2": ("header", "header line 2: badges for calls, outbox, waits, desks busy"),
    "viewbar": ("header", "the view bar: 1 lanes 2 calls 3 outbox 4 desks 5 usage"),
    "pinned": ("lanes", "live lanes that wait on someone, at the top of the lanes view"),
    "lanerow": ("lanes", "lane row: name, state, 1h out, burn bar, used+rest"),
    "doing": ("lanes", "doing text on the lane row (wide panes)"),
    "parked": ("lanes", "parked lanes below the active ones: one count line, then those that still wait"),
    "goal": ("lane detail", "goal, phase n of m, next action"),
    "waits": ("lane detail", "open calls and the wait"),
    "burn": ("lane detail", "burn so far, rest, basis, 24h, cache reads"),
    "relayfiles": ("lanes", "RELAY FILES: relay file transfers in and out, both modes (name, size, chunks, %, rate, ETA, "
                   "peer, state)"),
    "deskdown": ("lanes", "DESKS DOWN: one line, both modes, while a standing desk that should be up is not (name, state, why)"),
    "callrows": ("calls", "calls grouped by PR or lane, rec letter, STALE and due"),
    "calldetail": ("call detail", "full question, asker, every option with its downside, pick"),
    "outboxrows": ("outbox", "outbox rows: id, channel, target, state, age"),
    "outboxdetail": ("outbox detail", "draft text, state trail, what send does"),
    "deskrows": ("desks", "desk rows: state, 1h, 24h, doing or waits"),
    "deskdetail": ("desk detail", "unread inbox, last act, park policy"),
    "usagefleet": ("usage", "FLEET totals, cache reads, rest of goals, fits"),
    "usageweek": ("usage", "WEEK bars with reset times"),
    "usagetop": ("usage", "top burners by 24h, the selected one's last 12 hours"),
    "usagesubs": ("usage", "one row per subscription or account the box depends on: limit, used, left, reset, age"),
    "status": ("bottom", "status line: what enter did or would do"),
    "keyhint": ("bottom", "key hint line"),
    "motion": ("effects", "movement: the send animation flies and the red alert blinks (off: one still frame)"),
}
ALL = list(PIECES) + list(FRAME)
TAIL_BYTES = 262144      # the end of a transcript the session pieces read
HELPER_LIVE = 300        # a helper transcript written this recently is a live subagent
GIT_TIMEOUT = 3
ACH_TIMEOUT = 5
WINDOW_DEFAULT = 200000
WINDOW_1M = 1000000


# ---------------------------------------------------------------- switches

def off_pieces(settings=None):
    """The set of piece ids switched off: $FLEET_INFO_PIECES_OFF, else roles.toml info_pieces_off, else none."""
    env = os.environ.get("FLEET_INFO_PIECES_OFF")
    if env is not None:
        return {x.strip() for x in env.split(",") if x.strip()} & set(ALL)
    try:
        import fleet_roles
        v = fleet_roles.resolve("info_pieces_off", settings=settings)[0]
    except Exception:  # an unreadable roles.toml leaves every piece on; fleet roles check names the line
        return set()
    return set(v or ()) & set(ALL)


def enabled(settings=None):
    """Every switched-on piece id, status line pieces first, then the frame's."""
    off = off_pieces(settings)
    return [p for p in ALL if p not in off]


def lane_order(settings=None):
    """Issue #898: which lanes lead view 1, roles.toml info_lane_order: working-first (the default since #932) or
    waiting-first."""
    try:
        import fleet_roles
        return fleet_roles.resolve("info_lane_order", settings=settings)[0]
    except Exception:  # an unreadable roles.toml keeps the default; fleet roles check names the line
        return "working-first"


def frame_on(piece, on=None):
    return piece in (enabled() if on is None else on)


# ---------------------------------------------------------------- readers

def _claude_home():
    return os.environ.get("FLEET_CLAUDE_HOME") or os.path.join(os.path.expanduser("~"), ".claude")


def transcript_path(sid):
    if not sid:
        return None
    hits = glob.glob(os.path.join(glob.escape(os.path.join(_claude_home(), "projects")), "*",
                                  glob.escape(sid) + ".jsonl"))
    return max(hits, key=lambda p: os.path.getmtime(p)) if hits else None


def _tail(path):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            data = f.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]  # the first line is cut
    out = []
    for ln in lines:
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def transcript_facts(path):
    """The newest model, usage, effort, mode, cwd, branch and sandbox flag in the transcript's tail."""
    f = {"model": None, "usage": None, "effort": None, "mode": None, "cwd": None, "branch": None, "sandboxed": None}
    for d in _tail(path) if path else []:
        if d.get("isSidechain"):
            continue
        m = d.get("message")
        if d.get("type") == "assistant" and isinstance(m, dict) and m.get("model") and m.get("model") != "<synthetic>":
            f["model"] = m["model"]
            if isinstance(m.get("usage"), dict):
                f["usage"] = m["usage"]
        eff = d.get("effort")
        if isinstance(eff, str) and eff:
            f["effort"] = eff
        elif isinstance(eff, dict) and isinstance(eff.get("level"), str):
            f["effort"] = eff["level"]
        if isinstance(d.get("permissionMode"), str):
            f["mode"] = d["permissionMode"]
        if isinstance(d.get("cwd"), str) and d["cwd"]:
            f["cwd"] = d["cwd"]
        if isinstance(d.get("gitBranch"), str) and d["gitBranch"]:
            f["branch"] = d["gitBranch"]
        if isinstance(d.get("sandboxed"), bool):
            f["sandboxed"] = d["sandboxed"]
    return f


def git_counts(cwd):
    """'+staged~modified?new' for a work tree ('' when clean), None when it is not one or git is missing."""
    if not cwd or not os.path.isdir(cwd) or not shutil.which("git"):
        return None
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        p = subprocess.run(["git", "-C", cwd, "status", "--porcelain"], capture_output=True, text=True,
                           timeout=GIT_TIMEOUT, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode:
        return None
    s = m = q = 0
    for ln in p.stdout.splitlines():
        if len(ln) < 2:
            continue
        if ln[0] == "?":
            q += 1
            continue
        s += ln[0] != " "
        m += ln[1] != " "
    return "".join(c + str(n) for c, n in (("+", s), ("~", m), ("?", q)) if n)


def live_helpers(path, now):
    """Subagent transcripts under the session's own dir written in the last HELPER_LIVE seconds."""
    if not path:
        return None
    n = 0
    for p in glob.glob(os.path.join(glob.escape(path[:-6]), "**", "*.jsonl"), recursive=True):
        try:
            if now - os.path.getmtime(p) <= HELPER_LIVE:
                n += 1
        except OSError:
            pass
    return n


def window_of(model):
    return WINDOW_1M if model and "[1m]" in model.lower() else WINDOW_DEFAULT


def own_limit(name, entry):
    """issue #1230: the number a desk with its own compaction limit runs with, what fleet roles show calls in use. A
    session it adopted was not started by the kit, so its record is about another one."""
    a = entry.get("adopted")  # it stays in the row after a later start, which gives the row another pid
    if isinstance(a, dict) and a.get("pid") == entry.get("pid"):
        return None
    try:
        import fleet_compact_desk
        import fleet_mesh as mesh
        return fleet_compact_desk.in_use(name, mesh.state_dir())
    except Exception:
        return None


def context_of(usage, model, limit=None):
    """LIMIT: measure against this many tokens, not the window the model's name gives."""
    if not isinstance(usage, dict):
        return None
    used = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                   "cache_creation_input_tokens"))
    win = limit or window_of(model)
    return {"used": used, "window": win, "percent": min(100, round(used * 100 / win))}


def cache_hit(kinds):
    """Cache read share of all input (in + cache write + cache read), as a whole percent; None when unknown."""
    if not isinstance(kinds, dict):
        return None
    vals = [kinds.get(k) for k in ("in", "cacheWrite", "cacheRead")]
    if any(not isinstance(v, (int, float)) for v in vals):
        return None
    total = sum(vals)
    return round(kinds["cacheRead"] * 100 / total) if total else None


def lane_pieces(name, entry, now, kinds=None, states=None, unread=None):
    """The session pieces for one roster entry. kinds: the burn report's so-far kinds; states: session id -> state;
    unread: the lane's unread inbox count (read here when None)."""
    entry = entry if isinstance(entry, dict) else {}
    sid, cli = entry.get("session_id"), entry.get("cli") or "claude"
    path = transcript_path(sid) if cli == "claude" else None
    f = transcript_facts(path)
    cwd = f["cwd"] or entry.get("cwd") or entry.get("dir")
    if unread is None:
        try:
            import fleet_mesh as mesh
            unread = mesh.unread_count(name)
        except Exception:
            unread = None
    so_far = (kinds or {}).get("soFar") if isinstance(kinds, dict) else None
    return {
        "workspace": {"cwd": cwd, "branch": f["branch"], "dirty": git_counts(cwd)},
        "model": {"model": f["model"], "effort": f["effort"], "mode": f["mode"]},
        "subagents": {"live": live_helpers(path, now)},
        "queue": {"unread": unread},
        "confirm": {"pending": (states or {}).get(sid) == "waiting" if sid and states is not None else None},
        "context": context_of(f["usage"], f["model"], own_limit(name, entry)),
        "tokens": {"in": (so_far or {}).get("in"), "out": (so_far or {}).get("out"), "cacheHit": cache_hit(so_far)},
        "sandbox": {"sandboxed": f["sandboxed"]},
    }


def ach_quota():
    """`ach quota --json` rows, or None when ach is missing, slow or prints something else."""
    exe = os.environ.get("FLEET_INFO_ACH", "ach")
    if not exe or not shutil.which(exe):
        return None
    try:
        p = subprocess.run([exe, "quota", "--json"], capture_output=True, text=True, timeout=ACH_TIMEOUT)
        rows = json.loads(p.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return rows if isinstance(rows, list) else None


def quota(now, weekly=None, ach_rows=None):
    """{agent: {"5h": {...}|None, "7d": {...}|None}} for claude and codex. 5h comes from `ach quota --json`; 7d from
    fleet_usage_subs.weekly(), the one weekly reader the WEEK row and header read too (issue #686): the later of the
    pane's own reading (weekly: {agent: burn pane weekly()}) and ach's 7d row. A 7d reading from before the reset is
    stale: no used share for the window now. ach_rows: rows already read (None reads them)."""
    import fleet_usage_subs as subs
    rows = ach_quota() if ach_rows is None else ach_rows
    out = {a: {"5h": None, "7d": None} for a in ("claude", "codex")}
    for r in rows or []:
        if not isinstance(r, dict) or r.get("agent") not in out or not r.get("available"):
            continue
        if r.get("window") == "5h" and isinstance(r.get("usedPercent"), (int, float)):
            out[r["agent"]]["5h"] = {"used": r["usedPercent"], "resetsIn": _secs(r.get("resetsAt"), now),
                                     "source": "ach"}
    for a in out:
        w = subs.weekly(now, (weekly or {}).get(a), rows, a)
        left = w.get("leftPercent")
        if w.get("kind") == "proxied" or not isinstance(left, (int, float)):
            continue
        used = w.get("usedPercent") if isinstance(w.get("usedPercent"), (int, float)) else round(100 - left)
        reset = subs._secs(w.get("resetsAt"))
        out[a]["7d"] = {"used": used, "resetsIn": None if w.get("stale") or reset is None else max(0, int(reset - now)),
                        "source": w.get("source") or "fleet burn", "stale": bool(w.get("stale")),
                        "ageSecs": w.get("ageSecs")}
    return out


def _secs(at, now):
    if not isinstance(at, (int, float)):
        return None
    at = at / 1000 if at > 1e11 else at
    return max(0, int(at - now))


def vault_dir():
    return (os.environ.get("FLEET_ACCOUNT_VAULT") or os.environ.get("MACSUB_HOME")
            or os.path.join(os.path.expanduser("~"), ".macsub"))


def accounts(now):
    """The other vaulted accounts' 7d use: [{"name", "used", "resetsIn", "stale"}], or None when there is no vault
    with two or more accounts."""
    d = vault_dir()
    names = sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(glob.escape(d), "accounts", "*.json")))
    if len(names) < 2:
        return None
    try:
        with open(os.path.join(d, "usage.json")) as f:
            usage = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        with open(os.path.join(d, "config.json")) as f:
            active = json.load(f).get("activeAccount")
    except (OSError, ValueError, AttributeError):
        active = None
    out = []
    for n in names:
        if n == active:
            continue
        s = usage.get(n) if isinstance(usage, dict) else None
        wk = (s or {}).get("weekly") if isinstance(s, dict) else None
        pct = (wk or {}).get("pct") if isinstance(wk, dict) else None
        fetched = (s or {}).get("fetchedAt") if isinstance(s, dict) else None
        reset = (wk or {}).get("resetsAt") if isinstance(wk, dict) else None
        reset = reset / 1000 if isinstance(reset, (int, float)) and reset > 1e11 else reset
        out.append({"name": n, "used": pct if isinstance(pct, (int, float)) else None,
                    "resetsIn": _secs(reset, now), "resetsAt": reset if isinstance(reset, (int, float)) else None,
                    # issue #686: the age of the reading, and whether the window it was read in has reset since
                    "ageSecs": max(0, int(now - fetched / 1000)) if isinstance(fetched, (int, float)) else None,
                    "resetPassed": isinstance(reset, (int, float)) and reset <= now,
                    "stale": not isinstance(fetched, (int, float)) or now - fetched / 1000 > 600})
    return {"active": active, "others": out}


def fleet_pieces(now, weekly=None, on=None, ach_rows=None):
    on = enabled() if on is None else on
    acc = accounts(now) if "account" in on or "accounts" in on else None
    return {"quota": quota(now, weekly, ach_rows) if "quota" in on else None,
            "account": {"active": (acc or {}).get("active")} if "account" in on else None,
            "accounts": acc if "accounts" in on else None}


def collect(now, roster, lanes_kinds=None, weekly=None, on=None, ach_rows=None):
    """Everything the pane draws from: {"on": [...], "off": [...], "fleet": {...}, "lanes": {name: {...}}}."""
    on = enabled() if on is None else on
    try:
        import fleet_burn as burn
        states = burn.claude_states()
    except Exception:
        states = None
    lanes = {}
    if any(PIECES[p][0] == "session" for p in on):
        for n, e in (roster or {}).items():
            lp = lane_pieces(n, e, now, (lanes_kinds or {}).get(n), states)
            lanes[n] = {k: v for k, v in lp.items() if k in on}
    return {"on": on, "off": [p for p in ALL if p not in on], "fleet": fleet_pieces(now, weekly, on, ach_rows),
            "lanes": lanes}


# ---------------------------------------------------------------- text

def k(n):
    if not isinstance(n, (int, float)):
        return "?"
    if n >= 1e6:
        return ("%.1fM" % (n / 1e6)).replace(".0M", "M")
    if n >= 1e3:
        return "%dk" % round(n / 1e3)
    return str(int(n))


def dur(s):
    if not isinstance(s, (int, float)):
        return None
    s = int(s)
    if s >= 86400:
        return "%dd%dh" % (s // 86400, s % 86400 // 3600)
    if s >= 3600:
        return "%dh%02dm" % (s // 3600, s % 3600 // 60)
    return "%dm" % (s // 60)


def pct(v):
    return "%d%%" % round(v) if isinstance(v, (int, float)) else "?"


def fleet_texts(fp, on):
    """(label, text) lines for the FLEET block."""
    out = []
    if "quota" in on:
        parts = []
        for a, ws in ((fp or {}).get("quota") or {}).items():
            cells = []
            for w in ("5h", "7d"):
                q = ws.get(w)
                if q and q.get("stale"):  # issue #686: read before the reset, so no share for the window now
                    cells.append("%s stale (read %s ago, before the reset)" % (w, dur(q.get("ageSecs")) or "?"))
                elif q:
                    left = dur(q.get("resetsIn"))
                    cells.append("%s %s%s" % (w, pct(q["used"]), " (%s)" % left if left else ""))
            if cells:
                parts.append("%s %s" % (a, " ".join(cells)))
        out.append(("quota", "  ".join(parts) if parts else "? (no ach quota and no weekly record)"))
    if "account" in on:
        import fleet_usage_subs as subs  # issue #686: an account named by its address is never printed
        active = ((fp or {}).get("account") or {}).get("active")
        out.append(("account", subs.label(active, 1) if active else "? (no account vault)"))
    if "accounts" in on:
        acc = (fp or {}).get("accounts")
        if acc and acc["others"]:
            import fleet_usage_subs as subs  # issue #686: an account named by its address is never printed
            txt = "  ".join("%s 7d %s%s" % (subs.label(o["name"], i), pct(o["used"]), " stale" if o["stale"] else "")
                            for i, o in enumerate(acc["others"], 2))
            out.append(("accounts", txt))
        else:
            out.append(("accounts", "? (no account vault with two or more accounts)"))
    return out


def lane_texts(lp, on):
    """(label, text) lines for one lane's detail block."""
    lp = lp or {}
    out = []
    if "workspace" in on:
        w = lp.get("workspace") or {}
        cwd = w.get("cwd")
        home = os.path.expanduser("~")
        if cwd and (cwd == home or cwd.startswith(home + os.sep)):
            cwd = "~" + cwd[len(home):]
        dirty = w.get("dirty")
        out.append(("where", "%s on %s%s" % (cwd or "?", w.get("branch") or "?",
                                           " " + dirty if dirty else " clean" if dirty == "" else "")))
    if "model" in on:
        m = lp.get("model") or {}
        meta = [x for x in (m.get("effort"), m.get("mode")) if x]
        out.append(("model", "%s%s" % (m.get("model") or "?", " (%s)" % ", ".join(meta) if meta else "")))
    if "subagents" in on:
        v = (lp.get("subagents") or {}).get("live")
        out.append(("subagents", "%s live" % (v if v is not None else "?")))
    if "queue" in on:
        v = (lp.get("queue") or {}).get("unread")
        out.append(("queue", "%s unread" % (v if v is not None else "?")))
    if "confirm" in on:
        v = (lp.get("confirm") or {}).get("pending")
        out.append(("confirm", "PENDING" if v else "none" if v is False else "?"))
    if "context" in on:
        c = lp.get("context")
        out.append(("context", "%s of %s (%s)" % (k(c["used"]), k(c["window"]), pct(c["percent"])) if c else "?"))
    if "tokens" in on:
        t = lp.get("tokens") or {}
        out.append(("tokens", "%s in / %s out so far, %s cache hit" % (k(t.get("in")), k(t.get("out")),
                                                                      pct(t.get("cacheHit")))))
    if "sandbox" in on:
        s = (lp.get("sandbox") or {}).get("sandboxed")
        out.append(("sandbox", "on" if s else "off" if s is False else "? (the CLI does not say)"))
    for p in ("tasks", "artifacts", "vim"):
        if p in on:
            out.append((p, "? (only in the lane's own status line)"))
    return out
