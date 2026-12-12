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
the pane's height. --json prints the same data the text is drawn from. --width N sets the width (default: the
terminal's, at least 40). Clock: $FLEET_BURN_NOW (ISO) overrides now, for tests.
"""
import argparse
import inspect
import json
import math
import os
import re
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
MIN_WIDTH = 40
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
    head = (width - 1) // 2
    tail = width - 1 - head
    return name[:head] + g["ell"] + name[-tail:]


def k(n):
    return "?" if n is None else burn.human(n)


def cells(n):
    return int(round(n * BAR / SCALE))


def bar(row, g):
    used, rest, high = row["soFarOut"], row["rest"]["out"], row["rest"]["high"]
    if used is None:
        return None
    u = cells(used)
    r = cells(used + rest) - u if rest is not None else 0
    e = max(0, cells(used + high) - u - r) if high is not None and rest is not None else 0
    s = g["used"] * u + g["rest"] * r + g["band"] * e
    if len(s) > BAR:
        return s[:BAR - 1] + g["clip"]
    return s + g["empty"] * (BAR - len(s))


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


def render(m, width, g, rows=None):
    """The frame as lines, none wider than width; rows cuts the lane list to fit a pane that tall."""
    name_w = max(8, min(30, width - 46))
    rule, dbl = g["rule"] * width, g["double"] * width
    stamp = time.strftime("%H:%M", time.localtime(to_epoch(m["at"])))
    head = [pad("FLEET BURN  out tokens, ranked by last hour", width - 6, g) + pad(stamp, 6, g, right=True),
            fit("bar: used %s rest %s error %s  full bar = %s out" % (g["used"], g["rest"], g["band"], k(SCALE)),
                width, g)]
    pinned = []
    if m["pinned"]:
        pinned.append(fit("WAITING ON SOMEONE (pinned) ", width, g).ljust(width, g["rule"]))
        for p in m["pinned"][:PINNED]:
            on = ",".join(sorted({c["on"] for c in p["calls"]})) or ""
            tail = " %s %s" % (on, age(p["ageSecs"])) if on else " " + age(p["ageSecs"])
            what = p["reason"] or ", ".join(c["id"] for c in p["calls"])
            pinned.append(pad("%s %s" % (name_cell(p["name"], name_w, g), what), width - width_of(tail), g) + tail)
    if len(m["pinned"]) > PINNED:
        pinned.append(fit("+%d more waiting" % (len(m["pinned"]) - PINNED), width, g))
    lanes = [fit("%s %-4s %5s %-*s %s" % (pad("lane", name_w, g), "st", "1h", BAR, "used+rest", "sofar+rest"),
                 width, g), rule]
    blocks = []
    for r in m["lanes"]:
        b = bar(r, g)
        if not r["readable"]:
            mid, lab = pad("no usage reader", BAR, g), "?"
        else:
            mid, lab = (b if b is not None else pad("?", BAR, g)), label(r)
        one = fit("%s %-4s %5s %s %s" % (name_cell(r["name"], name_w, g), r["state"], k(r["h1Out"]), mid, lab), width, g)
        tag = " [%s]" % fit(basis_text(r), max(8, width // 2 - 3), g)
        two = pad("  " + (r["doing"] or ""), width - width_of(tag), g) + tag
        blocks.append([one, fit(two, width, g)])
    p = m["parked"]
    park = [fit("+%d parked lanes  24h %s out  %s c.read" % (p["count"], k(p["h24Out"]), k(p["h24CacheRead"])),
                width, g)] if p["count"] else []
    desks = []
    if m["desks"]:
        desks = [fit("%s %-4s %5s %5s %s" % (pad("desk", name_w, g), "st", "1h", "24h", "doing / waits"), width, g),
                 rule]
        for d in m["desks"]:
            desks.append(fit("%s %-4s %5s %5s %s" % (name_cell(d["name"], name_w, g), d["state"], k(d["h1Out"]),
                                                    k(d["h24Out"]), d["doing"]), width, g))
    f = m["fleet"]
    h1, h24 = f["h1"] or {}, f["h24"] or {}
    foot = [dbl,
            fit("FLEET  1h %s out  24h %s out  so far %s%s" % (k(h1.get("out")), k(h24.get("out")), k(f["soFarOut"]),
                                                             " (lower bound)" if f["soFarLowerBound"] else ""),
                width, g),
            fit("       1h %s c.read  24h %s c.read" % (k(h1.get("cacheRead")), k(h24.get("cacheRead"))), width, g),
            fit("rest of all goals %s out%s" % ("~" + k(f["restOut"]) if f["restOut"] is not None else "?",
                                                " (lower bound)" if f["restLowerBound"] else ""), width, g)]
    for n in ("claude", "codex"):
        w = f["weekly"][n]
        if w["leftPercent"] is None:
            foot.append(fit("WEEK %-6s ? %s" % (n, w["why"]), width, g))
            continue
        full = int(round(w["leftPercent"] * 25 / 100))
        foot.append(fit("WEEK %-6s %s%s %g%% left" % (n, g["used"] * full, g["empty"] * (25 - full), w["leftPercent"]),
                        width, g))
        if w["resetsAt"]:
            reset = time.strftime("%a %H:%M", time.localtime(to_epoch(w["resetsAt"])))
            when = ("lasts to the %s reset" if w["lasts"] else "runs out before the %s reset" if w["lasts"] is False
                    else "resets %s") % reset
            foot.append(fit("            " + when + (" (~%g%% used then)" % w["atReset"]
                                                     if _number(w["atReset"]) is not None else ""), width, g))
    fits = f["fitsBeforeReset"]
    foot.append(fit("fits? %s" % ("yes" if fits else "no" if fits is False else "?"), width, g))
    if not m["extra"]["available"]:
        foot.append(fit("? = unknown; new data: %s" % m["extra"]["why"], width, g))

    def frame(n):
        lines = head + pinned + lanes + [ln for b in blocks[:n] for ln in b]
        if n < len(blocks):
            lines.append(fit("+%d more lanes" % (len(blocks) - n), width, g))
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


def watch(secs, width_arg):
    g = glyphs()
    out = sys.stdout

    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    out.write("\x1b[?25l\x1b[H\x1b[J")
    out.flush()
    try:
        while True:
            size = shutil.get_terminal_size(fallback=(60, 49))
            width = width_arg or max(MIN_WIDTH, size.columns)
            try:
                lines = render(build(now_epoch()), width, g, rows=max(5, size.lines - 1))
            except Exception as e:  # one bad read must not end the pane
                lines = [fit("fleet burn-pane: read failed (%s), retrying in %gs" % (type(e).__name__, secs),
                             width, g)]
            out.write("\x1b[H" + "".join(ln + "\x1b[K\n" for ln in lines) + "\x1b[J")
            out.flush()
            time.sleep(secs)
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
    width = a.width or max(MIN_WIDTH, shutil.get_terminal_size(fallback=(60, 49)).columns)
    print("\n".join(render(m, width, glyphs())))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(0)
