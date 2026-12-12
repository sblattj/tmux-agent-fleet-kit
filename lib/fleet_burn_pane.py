"""fleet burn-pane (issue #644): an always-on token burn pane, design 5 "ranked table with runway bars".

  fleet burn-pane [--watch SECS] [--json] [--width N]

Read-only, no model call, tokens only. It reads, in this process: fleet burn's report (lib/fleet_burn.py), each lane's
goal details as fleet lane-view reads them (lib/fleet_lane_view.py goal_details: task, nextAction, the GOAL WAIT
reason), the roster and goal files. Optional: lib/fleet_burn_extra.py collect(now, state_dir) for the fields the kit
does not have yet (projection band, wait age, fleet so far, Claude weekly share, fits before the reset). Without that
module, or for any value it can't give, the pane prints ? (null in --json). ? is never zero.

Layout, top to bottom:
  WAITING ON SOMEONE   lanes whose goal waits on a call (Q on DECIDE, A on AUTH, R on ROUTE), pinned
  lanes                ranked by out tokens in the last hour; per lane two lines:
                         name, state, 1h out, a bar (used so far, projected rest, error band) on a fixed scale
                         (full bar = 160k out), used+rest; then what it is doing and the projection basis
  parked lanes         folded to one line
  desks                1h and 24h out and what each does (no bar: a desk has no goal)
  FLEET                1h and 24h out and cache reads, so far, the rest of all goals, the weekly share per account

--watch SECS redraws in place every SECS seconds (cursor home, erase each line, no full clear) and cuts the frame to
the pane's height. It reads the pane's size from its tty each frame and redraws at once on a resize (SIGWINCH), with
the data it last read, so a pane that is moved or shrunk never shows a frame wider than itself (#649). --json prints
the same data the text is drawn from. --width N sets the width (at least 40; default: the pane's own width, whatever
it is). Below 60 columns lane names shorten, then the bar narrows, then the 1h column goes, so the used+rest label
stays. On a terminal it draws in design 5's colors (256-color SGR); NO_COLOR (any value), TERM=dumb or output that
is not a tty draw plain text. Clock: $FLEET_BURN_NOW (ISO) overrides now, for tests.
"""
import argparse
import inspect
import json
import math
import os
import re
import select
import shutil
import signal
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_burn as burn  # noqa: E402
import fleet_lane_view as lane_view  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

SCALE = 160000          # out tokens for a full bar; fixed so a bar means the same from one refresh to the next
BAR = 20                # cells
PINNED = 6              # pinned wait lines before "+N more waiting"
MIN_WIDTH = 40          # the least --width takes
DESIGN = 60             # at and above this the layout is the full one
TINY = 12               # below this the frame is one clipped line
LABEL = 9               # least columns kept for a used+rest label such as 115k+~61k (more when a label is wider)
HOT = SCALE // BAR      # 1h out at or past one bar cell (8k) is drawn hot, as design 5 marks 24k and 18k, not 2k
CALL_DESK = {"Q": "DECIDE", "A": "AUTH", "R": "ROUTE"}
STATE = {"working": "work", "waiting": "dlg", "idle": "idle", "stopped": "stop", "parked": "park", "unknown": "?"}
UNICODE = {"used": "█", "rest": "▓", "band": "░", "empty": "·", "clip": ">", "rule": "-", "double": "=", "ell": "…"}
ASCII = {"used": "#", "rest": "=", "band": "-", "empty": ".", "clip": ">", "rule": "-", "double": "=", "ell": "."}


# ---------------------------------------------------------------- reading

def _number(v):
    """A real number, not a bool; else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return v


def _out(v):
    """Out tokens from an int or a {in, cacheWrite, cacheRead, out} dict; else None."""
    if isinstance(v, dict):
        v = v.get("out")
    n = _number(v)
    return None if n is None or n < 0 else int(round(n))


def load_extra(now, state_dir, report=None):
    """fleet_burn_extra.collect(now, state_dir[, report]), guarded: (data, why). data is {} when it is missing or
    fails. A collect() that takes `report` gets fleet burn's report, so one frame scans the transcripts once."""
    try:
        import fleet_burn_extra
    except ImportError:
        return {}, "not available"
    try:
        collect = fleet_burn_extra.collect
        try:
            takes = "report" in inspect.signature(collect).parameters
        except (TypeError, ValueError):
            takes = False
        d = collect(now, state_dir, report=report) if takes else collect(now, state_dir)
    except Exception as e:  # a sibling part must never take the pane down
        return {}, "collect failed: %s" % type(e).__name__
    if not isinstance(d, dict):
        return {}, "collect returned no object"
    return d, None


def goal_facts(path):
    """phases (done, total) as fleet_burn.estimate() counts them, and the open calls, from a goal file."""
    g = burn._json(path) if path else {}
    if not isinstance(g, dict):
        g = {}
    ids = [str(p["id"]) for p in g.get("phases") or [] if isinstance(p, dict) and p.get("id")]
    done = {x.get(k) for x in g.get("done") or [] if isinstance(x, dict) for k in ("phase", "step", "id")
            if isinstance(x.get(k), str)}
    calls = g.get("openCalls", g.get("openForHuman"))
    calls = [c for c in calls if isinstance(c, dict) and str(c.get("status", "")).lower() in lane_view.OPEN
             ] if isinstance(calls, list) else []
    phases = {"done": sum(1 for i in ids if i in done), "total": len(ids)} if ids else None
    return phases, calls


def basis_label(basis, cli, phases):
    """A short label for fleet_burn.estimate()'s basis sentence."""
    b = basis or ""
    if b.startswith("median of what "):
        return "median " + b.split()[3]
    if "phases done, the rest at" in b:
        return "phases %s/%s" % (b.split()[0], b.split()[2])
    if b.startswith("all ") and "only closing" in b:
        return "closing only"
    if b == "its goal is already met":
        return "goal met"
    if b == "no usage to go on":
        return "no usage yet" if cli in ("claude", "codex") else "no reader"
    if b.startswith("no phase done yet"):
        return "no basis yet"
    return b or "?"


def call_on(call):
    on = call.get("on")
    if isinstance(on, str) and on.strip():
        return lane_view.clean(on)
    return CALL_DESK.get(str(call.get("id") or "")[:1], "?")


def lane_row(r, entry, root, extra):
    name, cli = r["name"], r.get("cli") or "claude"
    try:
        task, action, wait, _, _ = lane_view.goal_details(name, entry, root)
    except lane_view.RECORD_ERRORS:
        task, action, wait = "Task unavailable", "", ""
    try:
        phases, calls = goal_facts(entry.get("goalFile"))
    except lane_view.RECORD_ERRORS:
        phases, calls = None, []
    x = extra.get(name) if isinstance(extra.get(name), dict) else {}
    est = r.get("estimate") or {}
    rest, basis = _out(est.get("tokens")), est.get("basis")
    label = basis_label(basis, cli, phases)
    if _out(x.get("projected_rest")) is not None:
        rest = _out(x["projected_rest"])
        if isinstance(x.get("projection_basis"), str) and x["projection_basis"].strip():
            # the sibling writes burn's sentence, then "; band: ..." or "; no band ..."
            label = basis_label(lane_view.clean(x["projection_basis"]).split(";")[0].strip(), cli, phases)
    total = r.get("total")
    state = STATE.get(r.get("state"), "?")
    waiting = bool(wait) and r.get("state") not in ("parked", "stopped")
    if waiting:
        state = "WAIT"
    return {
        "name": name, "cli": cli, "state": state, "burnState": r.get("state"),
        "h1Out": _out(r.get("h1")), "h24Out": _out(r.get("h24")), "h24CacheRead": (r.get("h24") or {}).get("cacheRead"),
        "soFarOut": _out(total),
        "rest": {"out": rest, "low": _out(x.get("projected_low")), "high": _out(x.get("projected_high"))},
        "closing": label == "closing only", "basis": basis, "basisLabel": label, "phases": phases,
        "doing": action or task,
        "wait": waiting,
        "readable": not (r.get("why") or "").startswith("fleet can't read"),
    }


def wait_age(x):
    age = _number(x.get("wait_age_s")) if isinstance(x, dict) else None
    return age if age is None or age >= 0 else None


def pinned_rows(root, roster, extra, live):
    """Every lane whose goal waits on someone (a valid goal-wait marker, as lane-view reads it), parked ones too:
    the kit parks a lane once it ends on GOAL WAIT, so a pin only on live lanes would almost never show."""
    out = []
    try:
        names = sorted(f[:-5] for f in os.listdir(root / "goal-wait") if f.endswith(".json"))
    except OSError:
        return out
    for name in names:
        entry = roster.get(name)
        if not isinstance(entry, dict) or entry.get("status") in ("done", "archived"):
            continue
        try:
            wait = lane_view.goal_details(name, entry, root)[2]
            _, calls = goal_facts(entry.get("goalFile"))
        except lane_view.RECORD_ERRORS:
            continue
        if not wait:
            continue
        # lane-view writes the reason as "ID question, ID question" for the marker's calls
        calls = [c for c in calls if c.get("id") and re.search(r"(?:^|, )%s(?: |,|$)" % re.escape(str(c["id"])), wait)]
        out.append({"name": name, "parked": name not in live, "reason": wait, "ageSecs": wait_age(extra.get(name)),
                    "calls": [{"id": lane_view.clean(c.get("id")), "question": lane_view.clean(c.get("question")),
                               "on": call_on(c)} for c in calls]})
    # the human's calls first (DECIDE, AUTH), then ROUTE's, then the rest; the longest wait first
    rank = {"DECIDE": 0, "AUTH": 0, "ROUTE": 1}
    out.sort(key=lambda p: (min([rank.get(c["on"], 2) for c in p["calls"]] or [3]),
                            -(p["ageSecs"] if p["ageSecs"] is not None else -1), p["name"]))
    return out


def decide_open():
    try:
        rows = mesh.decisions(repair=False)
    except Exception:
        return None
    return sum(1 for d in rows if isinstance(d, dict) and str(d.get("status", "open")).lower() in lane_view.OPEN)


def desk_row(r):
    name = r["name"]
    doing = lane_view.DESK_TASKS.get(name, r.get("role") or "")
    if name == "DECIDE":
        n = decide_open()
        if n is not None:
            doing = "%d call%s open" % (n, "" if n == 1 else "s")
    return {"name": name, "state": STATE.get(r.get("state"), "?"), "h1Out": _out(r.get("h1")),
            "h24Out": _out(r.get("h24")), "doing": doing}


def weekly(account, name, fleet_extra):
    a = account if isinstance(account, dict) else None
    if a and _number(a.get("usedPercent")) is not None:
        return {"leftPercent": round(100 - a["usedPercent"], 1), "resetsAt": a.get("resetsAt"),
                "lasts": a.get("lasts"), "atReset": a.get("atReset"), "why": None, "source": "fleet burn"}
    if name == "claude":
        left = _number(fleet_extra.get("claude_weekly_share_left"))
        if left is not None and 0 <= left <= 100:
            reset = fleet_extra.get("reset_at")
            reset = burn.iso(reset) if _number(reset) is not None else reset if isinstance(reset, str) else None
            return {"leftPercent": left, "resetsAt": reset, "lasts": None, "atReset": None, "why": None,
                    "source": "fleet_burn_extra"}
    why = (a or {}).get("why") or "no reading"
    if name == "claude" and "status line" in why:
        why = "needs status line file"
    return {"leftPercent": None, "resetsAt": None, "lasts": None, "atReset": None, "why": why, "source": None}


def build(now):
    """The pane's data: everything the text is drawn from, also what --json prints."""
    root = Path(mesh.state_dir())
    d = burn.report(now)
    extra, extra_why = load_extra(now, str(root), d)
    roster = {n: e for n, e in mesh.load_roster().items() if isinstance(e, dict)}
    rows = [lane_row(r, roster.get(r["name"], {}), root, extra) for r in d["lanes"] if r["state"] != "parked"]
    parked = [r for r in d["lanes"] if r["state"] == "parked"]
    rows.sort(key=lambda x: (x["h1Out"] is None, -(x["h1Out"] or 0), x["name"]))
    fx = extra.get("_fleet") if isinstance(extra.get("_fleet"), dict) else {}
    so_far = [_out((extra.get(r["name"]) or {}).get("so_far_total")) if isinstance(extra.get(r["name"]), dict)
              else None for r in rows]
    fleet_so_far, so_far_low = _out(fx.get("so_far_total")), bool(_number(fx.get("so_far_lanes_unknown")))
    if fleet_so_far is None and any(v is not None for v in so_far):
        fleet_so_far, so_far_low = sum(v for v in so_far if v is not None), None in so_far
    rests = [x["rest"]["out"] for x in rows if x["rest"]["out"] is not None]
    fits = fx.get("fits_before_reset")
    t = d["totals"]
    return {
        "at": d["at"], "scale": SCALE, "cells": BAR,
        "extra": {"available": not extra_why, "why": extra_why},
        "pinned": pinned_rows(root, roster, extra, {x["name"] for x in rows}),
        "lanes": rows,
        "parked": {"count": len(parked), "h24Out": sum(_out(r["h24"]) or 0 for r in parked),
                   "h24CacheRead": sum((r["h24"] or {}).get("cacheRead", 0) for r in parked)},
        "desks": [desk_row(r) for r in d["desks"]],
        "fleet": {
            "h1": t["h1"], "h24": t["h24"],
            "soFarOut": fleet_so_far, "soFarLowerBound": so_far_low if fleet_so_far is not None else False,
            "restOut": sum(rests) if rests else None,
            "restLowerBound": len(rests) < len([x for x in rows if not x["closing"]]),
            "weekly": {n: weekly(d["account"].get(n), n, fx) for n in ("claude", "codex")},
            "fitsBeforeReset": fits if isinstance(fits, bool) else None,
        },
    }


# ---------------------------------------------------------------- drawing

def width_of(text):
    return sum(map(lane_view.columns, text))


def fit(text, width, g):
    return lane_view.clip(text, width, g["ell"])


def pad(text, width, g, right=False):
    text = fit(text, width, g)
    gap = " " * max(0, width - width_of(text))
    return gap + text if right else text + gap


def name_cell(name, width, g):
    """A lane name in width columns, cut in the middle so two lanes with one long prefix still differ."""
    if width_of(name) <= width:
        return pad(name, width, g)
    if width < 3:
        return fit(name, width, g)
    head = (width - 1) // 2
    tail = width - 1 - head
    return name[:head] + g["ell"] + name[-tail:]


def k(n):
    return "?" if n is None else burn.human(n)


def cells(n, size=BAR):
    return int(round(n * size / SCALE))


def bar(row, g, size=BAR):
    """size cells on the fixed scale: a full bar is SCALE out tokens however narrow the pane."""
    used, rest, high = row["soFarOut"], row["rest"]["out"], row["rest"]["high"]
    if used is None:
        return None
    u = cells(used, size)
    r = cells(used + rest, size) - u if rest is not None else 0
    e = max(0, cells(used + high, size) - u - r) if high is not None and rest is not None else 0
    s = g["used"] * u + g["rest"] * r + g["band"] * e
    if len(s) > size:
        return s[:size - 1] + g["clip"]
    return s + g["empty"] * (size - len(s))


def layout(width, label_w=LABEL):
    """(name columns, bar cells, show the 1h column) for a frame width columns wide (#649).

    At DESIGN and above: the full layout. Below it, in this order, so the used+rest label is the last thing to go:
    shorten lane names (down to 8), narrow the bar (down to 8), drop the 1h column, then narrow both further."""
    name_w = max(8, min(30, width - 46))
    if width >= DESIGN:
        return name_w, BAR, True
    fixed = 1 + 4 + 1 + 1 + label_w        # spaces, state, the space before the label, the label
    bar_w = min(BAR, width - name_w - fixed - 6)
    if bar_w >= 8:
        return name_w, bar_w, True
    bar_w = min(BAR, width - name_w - fixed)
    if bar_w >= 8:
        return name_w, bar_w, False
    name_w = max(3, min(8, width - fixed - 4))
    return name_w, max(1, width - name_w - fixed), False


def label(row):
    used, rest = row["soFarOut"], row["rest"]["out"]
    if used is None:
        return "?"
    if row["closing"]:
        return "%s+done" % k(used)
    return "%s+%s" % (k(used), "~" + k(rest) if rest is not None else "?")


def age(secs):
    if secs is None:
        return "?"
    m = int(secs // 60)
    return "%dm" % m if m < 120 else "%dh" % (m // 60)


def basis_text(row):
    t = row["basisLabel"]
    lo, hi, rest = row["rest"]["low"], row["rest"]["high"], row["rest"]["out"]
    if rest and lo is not None and hi is not None:
        t += " %s-%s" % (k(lo), k(hi))
    return t


# ---------------------------------------------------------------- color (#649, design 5's palette)

def _xterm256(hexcode):
    """The nearest xterm 256-color index to #rrggbb: the 6x6x6 cube or the 24-step gray ramp, whichever is closer."""
    rgb = [int(hexcode[i:i + 2], 16) for i in (1, 3, 5)]
    steps = [0, 95, 135, 175, 215, 255]
    cube = [min(range(6), key=lambda i: abs(steps[i] - c)) for c in rgb]
    cube_rgb = [steps[i] for i in cube]
    gray = min(23, max(0, int(round((sum(rgb) / 3 - 8) / 10))))
    gray_rgb = [8 + 10 * gray] * 3
    dist = lambda a: sum((x - y) ** 2 for x, y in zip(a, rgb))  # noqa: E731
    return 16 + 36 * cube[0] + 6 * cube[1] + cube[2] if dist(cube_rgb) <= dist(gray_rgb) else 232 + gray


# design 5 (ranked table with runway bars): class -> (#fg, bold, #bg)
PALETTE = {"dim": ("#6e7681", False, None), "work": ("#3fb950", False, None), "wait": ("#d29922", True, None),
           "idle": ("#8b949e", False, None), "faint": ("#484f58", False, None), "hot": ("#f85149", True, None),
           "acc": ("#79c0ff", False, None), "b": ("#e6edf3", True, None), "new": ("#ff7b72", False, None),
           "inv": ("#0d1117", False, "#c9d1d9"), "used": ("#58a6ff", False, None), "rest": ("#d29922", False, None),
           "band": ("#6e5418", False, None)}
SGR = {name: "\x1b[%s38;5;%d%sm" % ("1;" if bold else "", _xterm256(fg), ";48;5;%d" % _xterm256(bg) if bg else "")
       for name, (fg, bold, bg) in PALETTE.items()}
RESET = "\x1b[0m"
STATE_STYLE = {"work": "work", "WAIT": "wait", "dlg": "wait", "idle": "idle", "stop": "idle", "park": "faint"}


def use_color(stream=None):
    """Color only on a terminal, and never with NO_COLOR set to anything (no-color.org) or TERM=dumb."""
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


class Line(str):
    """A frame line that knows what it is, so paint() can color it after every width cut is made on plain text."""
    kind, data = "plain", None


def tag(kind, text, data=None):
    out = Line(text)
    out.kind, out.data = kind, data
    return out


def paint(line, g):
    """line with SGR added: styles are set per character on the plain, already cut text, so the visible width is
    the plain width whatever the escapes."""
    text, kind, data = str(line), getattr(line, "kind", "plain"), getattr(line, "data", None) or {}
    st = [None] * len(text)

    def span(a, b, style):
        for i in range(max(0, a), min(len(text), b)):
            st[i] = style

    def glyph_runs(a, b):
        by = {g["used"]: "used", g["rest"]: "rest", g["band"]: "band", g["empty"]: "faint", g["clip"]: "hot"}
        for i in range(max(0, a), min(len(text), b)):
            st[i] = by.get(text[i], st[i])
    if kind == "title":
        span(0, len("FLEET BURN"), "inv")
        span(len("FLEET BURN"), len(text) - 6, "dim")
        span(len(text) - 6, len(text), "acc")
    elif kind == "legend":
        span(0, len(text), "dim")
        glyph_runs(0, len(text))
    elif kind in ("wait-head", "wait-more"):
        span(0, len(text), "wait")
    elif kind == "wait-row":
        n, tail = data["name_w"], data["tail"]
        span(0, n, "b")
        span(n, len(text) - tail, "wait")
        span(len(text) - tail, len(text), "new" if data.get("aged") else "dim")
    elif kind in ("head", "rule", "double", "detail", "park", "more", "dim"):
        span(0, len(text), "dim")
    elif kind == "lane":
        n, show_h1, bar_w = data["name_w"], data["show_h1"], data["bar_w"]
        span(0, n, "b")
        span(n + 1, n + 5, STATE_STYLE.get(data["state"], "dim"))
        at = n + 5
        if show_h1:
            span(at, at + 6, "hot" if data["hot"] else "dim")
            at += 6
        span(at + 1, at + 1 + bar_w, "dim")
        glyph_runs(at + 1, at + 1 + bar_w)
        span(at + 1 + bar_w, len(text), "rest" if data["projected"] else "dim")
    elif kind == "desk":
        n = data["name_w"]
        span(n + 1, n + 5, STATE_STYLE.get(data["state"], "dim"))
        span(n + 18, len(text), "wait" if data["waits"] else "dim")
    elif kind == "fleet":
        span(0, len(text), "b")
    elif kind == "rest":
        span(0, len(text), "rest")
    elif kind == "week":
        span(0, 4, "inv")
        glyph_runs(5, len(text))
        if data.get("unknown"):
            span(12, len(text), "new")
    elif kind == "reset":
        span(0, len(text), "hot" if data.get("short") else "dim")
    elif kind == "fits":
        span(0, len(text), "dim")
        span(6, len(text), "work" if data.get("fits") else "hot" if data.get("fits") is False else "new")
    out, cur = [], None
    for ch, style in zip(text, st):
        if style != cur:
            out.append(RESET if style is None else (RESET if cur else "") + SGR[style])
            cur = style
        out.append(ch)
    if cur:
        out.append(RESET)
    return "".join(out)


def render(m, width, g, rows=None, color=False):
    """The frame as lines, none wider than width (visible columns; color adds escapes only); rows cuts the lane list
    to fit a pane that tall."""
    lines = _render(m, width, g, rows)
    return [paint(ln, g) for ln in lines] if color else [str(ln) for ln in lines]


def _render(m, width, g, rows=None):
    if width < TINY:
        return [fit("FLEET BURN", width, g)]
    labels = [label(r) for r in m["lanes"] if r["readable"]]
    name_w, bar_w, show_h1 = layout(width, max([LABEL] + [min(12, width_of(t)) for t in labels]))
    rule, dbl = g["rule"] * width, g["double"] * width
    stamp = time.strftime("%H:%M", time.localtime(to_epoch(m["at"])))
    title = "FLEET BURN  out tokens, ranked by last hour"
    if width - 6 < len(title):
        title = "FLEET BURN  by 1h out"
    legend = "bar: used %s rest %s error %s  full bar = %s out" % (g["used"], g["rest"], g["band"], k(SCALE))
    if width < len(legend):
        legend = "%s used %s rest %s error, full %s" % (g["used"], g["rest"], g["band"], k(SCALE))
    head = [tag("title", pad(title, width - 6, g) + pad(stamp, 6, g, right=True)), tag("legend", fit(legend, width, g))]

    def h1(text):
        return " %5s" % text if show_h1 else ""
    pinned = []
    if m["pinned"]:
        pinned.append(tag("wait-head", fit("WAITING ON SOMEONE (pinned) ", width, g).ljust(width, g["rule"])))
        for p in m["pinned"][:PINNED]:
            on = ",".join(sorted({c["on"] for c in p["calls"]})) or ""
            tail = " %s %s" % (on, age(p["ageSecs"])) if on else " " + age(p["ageSecs"])
            what = p["reason"] or ", ".join(c["id"] for c in p["calls"])
            row = pad("%s %s" % (name_cell(p["name"], name_w, g), what), width - width_of(tail), g) + tail
            tail_n = len(" " + age(p["ageSecs"]))  # the age at the end of the row
            pinned.append(tag("wait-row", fit(row, width, g),
                              {"name_w": name_w, "tail": tail_n, "aged": p["ageSecs"] is not None}))
    if len(m["pinned"]) > PINNED:
        pinned.append(tag("wait-more", fit("+%d more waiting" % (len(m["pinned"]) - PINNED), width, g)))
    lanes = [tag("head", fit("%s %-4s%s %s %s" % (pad("lane", name_w, g), "st", h1("1h"), pad("used+rest", bar_w, g),
                                                  "sofar+rest"), width, g)),
             tag("rule", rule)]
    blocks = []
    for r in m["lanes"]:
        b = bar(r, g, bar_w)
        if not r["readable"]:
            mid, lab = pad("no usage reader", bar_w, g), "?"
        else:
            mid, lab = (b if b is not None else pad("?", bar_w, g)), label(r)
        one = tag("lane", fit("%s %-4s%s %s %s" % (name_cell(r["name"], name_w, g), r["state"], h1(k(r["h1Out"])),
                                                  mid, lab), width, g),
                  {"name_w": name_w, "bar_w": bar_w, "show_h1": show_h1, "state": r["state"],
                   "hot": (_number(r["h1Out"]) or 0) >= HOT,
                   "projected": not r["closing"] and "?" not in lab})
        basis = " [%s]" % fit(basis_text(r), max(8, width // 2 - 3), g)
        two = pad("  " + (r["doing"] or ""), width - width_of(basis), g) + basis
        blocks.append([one, tag("detail", fit(two, width, g))])
    p = m["parked"]
    parked = "+%d parked lanes  24h %s out  %s c.read" % (p["count"], k(p["h24Out"]), k(p["h24CacheRead"]))
    park = [tag("park", fit(parked, width, g))] if p["count"] else []
    desks = []
    if m["desks"]:
        desks = [tag("head", fit("%s %-4s %5s %5s %s" % (pad("desk", name_w, g), "st", "1h", "24h", "doing / waits"),
                                 width, g)), tag("rule", rule)]
        for d in m["desks"]:
            waits = bool(re.match(r"[1-9]\d* calls? open", d["doing"] or ""))
            desks.append(tag("desk", fit("%s %-4s %5s %5s %s" % (name_cell(d["name"], name_w, g), d["state"],
                                                                k(d["h1Out"]), k(d["h24Out"]), d["doing"]), width, g),
                             {"name_w": name_w, "state": d["state"], "waits": waits}))
    f = m["fleet"]
    h1, h24 = f["h1"] or {}, f["h24"] or {}
    foot = [tag("double", dbl),
            tag("fleet", fit("FLEET  1h %s out  24h %s out  so far %s%s" % (
                k(h1.get("out")), k(h24.get("out")), k(f["soFarOut"]),
                " (lower bound)" if f["soFarLowerBound"] else ""),
                width, g)),
            tag("dim", fit("       1h %s c.read  24h %s c.read" % (k(h1.get("cacheRead")), k(h24.get("cacheRead"))),
                           width, g)),
            tag("rest", fit("rest of all goals %s out%s" % ("~" + k(f["restOut"]) if f["restOut"] is not None else "?",
                                                " (lower bound)" if f["restLowerBound"] else ""), width, g))]
    for n in ("claude", "codex"):
        w = f["weekly"][n]
        if w["leftPercent"] is None:
            foot.append(tag("week", fit("WEEK %-6s ? %s" % (n, w["why"]), width, g), {"unknown": True}))
            continue
        full = int(round(w["leftPercent"] * 25 / 100))
        foot.append(tag("week", fit("WEEK %-6s %s%s %g%% left" % (n, g["used"] * full, g["empty"] * (25 - full),
                                                              w["leftPercent"]), width, g)))
        if w["resetsAt"]:
            reset = time.strftime("%a %H:%M", time.localtime(to_epoch(w["resetsAt"])))
            when = ("lasts to the %s reset" if w["lasts"] else "runs out before the %s reset" if w["lasts"] is False
                    else "resets %s") % reset
            foot.append(tag("reset", fit("            " + when + (" (~%g%% used then)" % w["atReset"]
                                                                  if _number(w["atReset"]) is not None else ""),
                                         width, g), {"short": w["lasts"] is False}))
    fits = f["fitsBeforeReset"]
    foot.append(tag("fits", fit("fits? %s" % ("yes" if fits else "no" if fits is False else "?"), width, g),
                    {"fits": fits}))
    if not m["extra"]["available"]:
        foot.append(tag("dim", fit("? = unknown; new data: %s" % m["extra"]["why"], width, g)))

    def frame(n):
        lines = head + pinned + lanes + [ln for b in blocks[:n] for ln in b]
        if n < len(blocks):
            lines.append(tag("more", fit("+%d more lanes" % (len(blocks) - n), width, g)))
        return lines + park + desks + foot
    n = len(blocks)
    if rows:
        while n > 0 and len(frame(n)) > rows:
            n -= 1
    out = frame(n)
    return out[:rows] if rows else out


def glyphs():
    enc = sys.stdout.encoding or "utf-8"
    try:
        "".join(UNICODE.values()).encode(enc)
    except (UnicodeEncodeError, LookupError):
        return ASCII
    return UNICODE


# ---------------------------------------------------------------- main

def now_epoch():
    return to_epoch(os.environ.get("FLEET_BURN_NOW")) or time.time()


def pane_size():
    """(columns, lines) of the tty stdout writes to, read now; an inherited $COLUMNS goes stale on a resize, so the
    tty wins and shutil (which reads $COLUMNS first) is only the fallback when stdout is not a tty."""
    try:
        size = os.get_terminal_size(sys.__stdout__.fileno())
        if size.columns > 0:
            return size.columns, size.lines
    except (OSError, ValueError, AttributeError):
        pass
    size = shutil.get_terminal_size(fallback=(60, 49))
    return size.columns, size.lines


def frame_width(width_arg, columns):
    """--width when given, else the pane's own width, never wider (#649: a 40-column floor wrapped a narrower pane)."""
    return width_arg or max(1, columns)


def watch(secs, width_arg):
    g = glyphs()
    out = sys.stdout

    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    # A resize wakes the wait through a pipe: a handler alone would not cut a sleep short (PEP 475 resumes it), and
    # one that raised could land inside build() and read as a failed read.
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def winch(*_):
        try:
            os.write(wake_w, b"w")
        except OSError:
            pass

    def drain():
        try:
            while os.read(wake_r, 4096):
                pass
        except OSError:
            pass
    if hasattr(signal, "SIGWINCH"):
        signal.signal(signal.SIGWINCH, winch)
    out.write("\x1b[?25l\x1b[H\x1b[J")
    out.flush()
    model, failed, due = None, None, 0.0
    color = use_color(out)
    try:
        while True:
            if time.monotonic() >= due:  # new data on the --watch cadence only; a resize redraws what it has
                try:
                    model, failed = build(now_epoch()), None
                except Exception as e:  # one bad read must not end the pane
                    model, failed = None, e
                due = time.monotonic() + secs
            columns, rows = pane_size()
            width = frame_width(width_arg, columns)
            try:
                if model is None:
                    raise failed or RuntimeError("no data")
                lines = render(model, width, g, rows=max(5, rows - 1), color=color)
            except Exception as e:
                lines = [fit("fleet burn-pane: read failed (%s), retrying in %gs" % (type(e).__name__, secs),
                             width, g)]
            out.write("\x1b[H" + "".join(ln + "\x1b[K\n" for ln in lines) + "\x1b[J")
            out.flush()
            ready, _, _ = select.select([wake_r], [], [], max(0.0, due - time.monotonic()))
            if ready:  # a drag sends a burst: wait until it settles (bounded), then draw once at the final size
                drain()
                settle = time.monotonic() + 1.0
                while time.monotonic() < settle and select.select([wake_r], [], [], 0.1)[0]:
                    drain()
    except KeyboardInterrupt:
        pass
    finally:
        out.write("\x1b[?25h")
        out.flush()
    return 0


def main(argv):
    sys.stdout.reconfigure(errors="replace")  # a wide character in a goal must not kill an ASCII pane
    ap = argparse.ArgumentParser(prog="fleet burn-pane", description=__doc__.split("\n\n")[0])
    ap.add_argument("--watch", type=float, metavar="SECS", help="redraw in place every SECS seconds (at least 1)")
    ap.add_argument("--json", action="store_true", help="print the pane's data as JSON")
    ap.add_argument("--width", type=int, metavar="N", help="width in columns (at least %d)" % MIN_WIDTH)
    a = ap.parse_args(argv)
    if a.width is not None and a.width < MIN_WIDTH:
        ap.error("--width must be at least %d" % MIN_WIDTH)
    if a.watch is not None and (not math.isfinite(a.watch) or a.watch < 1):
        ap.error("--watch must be at least 1 second")
    if a.watch is not None and a.json:
        ap.error("--watch and --json don't mix")
    if a.watch is not None:
        return watch(a.watch, a.width)
    m = build(now_epoch())
    if a.json:
        print(json.dumps(m, indent=1))
        return 0
    print("\n".join(render(m, frame_width(a.width, pane_size()[0]), glyphs(), color=use_color())))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(0)
