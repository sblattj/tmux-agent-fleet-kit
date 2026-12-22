"""fleet burn-pane (issue #644): an always-on token burn pane, design 5 "ranked table with runway bars".

  fleet burn-pane [--watch SECS] [--json] [--width N]

Read-only, no model call, tokens only (roles.toml [burn] money never reaches this pane, #915). It reads, in this process: fleet burn's report (lib/fleet_burn.py), each lane's
goal details as fleet lane-view reads them (lib/fleet_lane_view.py goal_details: task, nextAction, the GOAL WAIT
reason), the roster and goal files. Optional: lib/fleet_burn_extra.py collect(now, state_dir) for the fields the kit
does not have yet (projection band, wait age, fleet so far, Claude weekly share, fits before the reset). Without that
module, or for any value it can't give, the pane prints ? (null in --json). ? is never zero.

Layout, top to bottom:
  WAITING ON SOMEONE   live lanes whose goal waits on a call (Q on DECIDE, A on AUTH, R on ROUTE), on top
  lanes                live lanes ranked by out tokens in the last hour; per lane two lines:
                         name, state, 1h out, a bar (used so far, projected rest, error band) on a fixed scale
                         (full bar = 160k out), used+rest; then what it is doing and the projection basis
  parked lanes         one count line (parked and stopped lanes: no live process, no projection): all of them, how
                         many still wait (shown) and the rest (hidden, issue #710), then one row per parked or stopped
                         lane whose goal still waits or that has a tabled item (Q731); the waits 2h old come first,
                         with their holder and age (issue #713), and no parked row is ever above an active lane
                         (issue #886); a retired lane (fleet retire, roster status done) never has a row
  desks                1h and 24h out and what each does (no bar: a desk has no goal)
  FLEET                1h and 24h out and cache reads, so far, the rest of all goals, the weekly share per account

--watch SECS redraws in place every SECS seconds (cursor home, erase each line, no full clear). On a terminal (stdin
and stdout both ttys) it takes keys (#652), in a tty mode with no echo and no signal keys, put back on every way out:
j/k and the arrows move a cursor over the waiting, lane and desk rows, PgUp/PgDn a page, g/G the ends; the frame
scrolls as one list to keep the cursor in sight (nothing is cut, a rule shows the position) and the lower half shows
the selected row: the four kinds for 1h, 24h, so far and rest, the basis, the spread, out per hour. Enter runs
fleet attach NAME, r fleet desks layout swap-route, ? the legend; q and Ctrl-C ask quit? y/n. The key line reads
FOCUSED while the pane has focus (focus events, else tmux's #{pane_active} each second; with events on, the poll still
clears a missed focus-out, #717), and the pane titles itself
BURN (select-pane -T on its own pane, from $TMUX and $TMUX_PANE). Without keys (a pipe) it cuts the frame to the
pane's height as before. It reads the pane's size from its tty each frame and redraws at once on a resize (SIGWINCH), with
the data it last read, so a pane that is moved or shrunk never shows a frame wider than itself (#649). --json prints
the same data the text is drawn from. --width N sets the width (at least 40; default: the pane's own width, whatever
it is). Below 60 columns lane names shorten, then the bar narrows, then the 1h column goes, so the used+rest label
stays. On a terminal it draws in design 5's colors (256-color SGR); NO_COLOR (any value), TERM=dumb or output that
is not a tty draw plain text. Clock: $FLEET_BURN_NOW (ISO) overrides now, for tests.

New kit (#813, lib/fleet_info_pane_reexec.py): --watch notes the kit's VERSION (and HEAD in a git checkout) at start
and writes $FLEET_STATE/info-pane.json; once a new kit reads the same on two data ticks and nothing is half done, it
checks the new tree imports in a child python, then execs itself with the same argv, keeping the view and selection.
A failed check leaves one note line and the pane on its old kit. --after-update (fleet update runs it) respawns the
tagged info panes that predate this, or says to restart them; --restart respawns every tagged info pane.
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
import threading
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_burn as burn  # noqa: E402
import fleet_call_shown  # noqa: E402
import fleet_info_pane_errors as errors  # noqa: E402
import fleet_lane_view as lane_view  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

SCALE = 160000          # out tokens for a full bar; fixed so a bar means the same from one refresh to the next
BAR = 20                # cells
MIN_WIDTH = 40          # the least --width takes
DESIGN = 60             # at and above this the layout is the full one
TINY = 12               # below this the frame is one clipped line
LABEL = 9               # least columns kept for a used+rest label such as 115k+~61k (more when a label is wider)
HOT = SCALE // BAR      # 1h out at or past one bar cell (8k) is drawn hot, as design 5 marks 24k and 18k, not 2k
CALL_DESK = {"Q": "DECIDE", "A": "AUTH", "R": "ROUTE"}
DEAD = ("stopped", "parked")  # no live process: no projection, not pinned, counted with the parked lanes (Q731)
STATE = {"working": "work", "waiting": "dlg", "idle": "idle", "stopped": "stop", "parked": "park", "unknown": "?"}
UNICODE = {"used": "█", "rest": "▓", "band": "░", "empty": "·", "clip": ">", "rule": "-", "double": "=", "ell": "…",
           "spark": "▁▂▃▄▅▆▇█"}
ASCII = {"used": "#", "rest": "=", "band": "-", "empty": ".", "clip": ">", "rule": "-", "double": "=", "ell": ".",
         "spark": "_.:-=+*#"}
LANE_HOURS, FLEET_HOURS = 12, 24  # the detail's sparklines: this lane's last 12 hours, the fleet's last 24 (#652)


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


def kinds(v):
    """{in, cacheWrite, cacheRead, out} with each kind a whole number or None (unknown, never 0); None for no dict.
    The four kinds are shown side by side and never summed (#652)."""
    if not isinstance(v, dict):
        return None
    return {k: _out(v.get(k)) for k in burn.KINDS}


def series(v, hours):
    """The last `hours` entries of an out-per-hour list, oldest first; None when it is not a list of numbers."""
    if not isinstance(v, list) or len(v) < hours or any(_out(x) is None for x in v):
        return None
    return [_out(x) for x in v[-hours:]]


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


def basis_label(basis, cli, phases, reader=None):
    """A short label for fleet_burn.estimate()'s basis sentence. reader: burn's row has a store to read (#658)."""
    b = basis or ""
    if b.startswith("median of what "):
        return "median " + b.split()[3]
    if "phases done, the rest at" in b:
        over = " open>avg" if "open phase is past the average" in b else ""
        return "phases %s/%s%s" % (b.split()[0], b.split()[2], over)
    if b.startswith("all ") and "only closing" in b:
        return "closing only"
    if b == "its goal is already met":
        return "goal met"
    if b == "no usage to go on":
        known = cli in burn.TOKEN_READERS if reader is None else reader
        return "no usage yet" if known else "%s: no usage data" % cli
    if b.startswith("no phase done yet"):
        return "no basis yet"
    return b or "?"


def call_on(call):
    on = call.get("on")
    if isinstance(on, str) and on.strip():
        return lane_view.clean(on)
    return CALL_DESK.get(str(call.get("id") or "")[:1], "?")


class CallStore:
    """decisions.jsonl read once per build, read-only: which desk calls are open, and whose they are (#887). A goal
    file's openCalls only say what the lane wrote there, so a wait is the human's only when the store agrees."""

    def __init__(self, root):
        self.rows, self.damaged, self.why, self.asked, self.shorts = [], 0, None, False, None
        path = root / "decisions.jsonl"
        self.missing = not os.path.lexists(path)
        try:
            self.rows, bad = mesh._with_decisions(lambda rows, damaged: (rows, damaged), write=False,
                                                  with_damage=True, path=path, repair=False)
            self.damaged = len(bad)
        except Exception as e:
            self.why = type(e).__name__
        self.by_id = {}
        for row in self.rows:
            for cid in row.get("aliases") or []:
                self.by_id[cid] = row
        self.by_id.update((row["id"], row) for row in self.rows)  # an id wins over another call's alias

    def open_ids(self):
        """The open calls' ids, None when the store can't say."""
        if self.why or (self.missing and self.asked):
            return None
        return [lane_view.clean(r["id"]) for r in self.rows if str(r.get("status") or "open").lower() in lane_view.OPEN]

    def state(self):
        """What the views say about the store: open ids, why they are unknown, rows that could not be read."""
        return {"open": self.open_ids(), "damaged": self.damaged,
                "why": self.why or ("no decisions.jsonl" if self.missing and self.asked else None)}

    def label(self, cid):
        """The short label an open desk call starts with (issue #1052), "" when it can't be made."""
        if self.shorts is None:
            opened = [r for r in self.rows if str(r.get("status") or "open").lower() in lane_view.OPEN]
            self.shorts = fleet_call_shown.label_shorts(opened, self.rows)
        return self.shorts.get(cid, "")

    def call(self, name, c):
        """One open call of lane name's goal file as {id, label, question, on, human, note}. human: it is open in the store
        and the lane asked or joined it. note: why an id that looks like a desk call is not one to answer."""
        out = {"id": lane_view.clean(c.get("id")), "question": lane_view.clean(c.get("question")), "on": call_on(c),
               "human": False, "note": None, "label": ""}
        if not re.fullmatch(r"Q[0-9]+", out["id"]):
            return out
        self.asked = True
        row = self.by_id.get(out["id"])
        if self.why or self.missing:
            out["note"] = "unchecked"
        elif row is None:
            out["note"] = "not on the desk"
        elif name not in mesh.decision_askers(row) and name not in mesh.current_askers(row):
            out["note"] = "not its call"
        elif str(row.get("status") or "open").lower() not in lane_view.OPEN:
            out["note"] = lane_view.clean(row.get("status"))
        if out["on"] != "DECIDE":  # the lane says who it waits on, and it is not the human
            return out
        if out["note"] is None:
            out.update(human=True, id=lane_view.clean(row["id"]), label=self.label(row["id"]),
                       question=lane_view.clean(row.get("question")) or out["question"])
        else:
            out["on"] = "DECIDE?" if out["note"] == "unchecked" else "?"
        return out


def call_text(c):
    """"Q12 BACK which color?", and "Q12 (answered) which color?" for an id that is no open desk call of the lane."""
    return " ".join(x for x in (c["id"], "(%s)" % c["note"] if c.get("note") else "", c.get("label"),
                            c["question"]) if x)


def lane_row(r, entry, root, extra, tabled=None, store=None):
    """One lane's row. store: the build's CallStore. tabled: its tabled item's text, if any (a tabled lane shows tabl, never WAIT). A lane with no
    live process (stopped or parked) has no projection: its rest is null (Q731)."""
    name, cli = r["name"], r.get("cli") or "claude"
    try:
        task, action, wait, _, _ = lane_view.goal_details(name, entry, root)
    except lane_view.RECORD_ERRORS:
        task, action, wait = "Task unavailable", "", ""
    try:
        phases, calls = goal_facts(entry.get("goalFile"))
    except lane_view.RECORD_ERRORS:
        phases, calls = None, []
    store = store or CallStore(root)
    x = extra.get(name) if isinstance(extra.get(name), dict) else {}
    est = r.get("estimate") or {}
    rest, basis = _out(est.get("tokens")), est.get("basis")
    label = basis_label(basis, cli, phases, r.get("reader"))
    if _out(x.get("projected_rest")) is not None:
        rest = _out(x["projected_rest"])
        if isinstance(x.get("projection_basis"), str) and x["projection_basis"].strip():
            # the sibling writes burn's sentence, then "; band: ..." or "; no band ..."
            label = basis_label(lane_view.clean(x["projection_basis"]).split(";")[0].strip(), cli, phases, r.get("reader"))
    credits = r.get("credits") if isinstance(r.get("credits"), dict) else None
    if credits and _out(r.get("total")) is None:
        label = "%s: credits only" % cli  # issue #658: Kiro counts credits, not tokens
    total = r.get("total")
    rest_kinds = kinds(est.get("tokens"))
    if kinds(x.get("projected_rest")):
        rest_kinds = kinds(x["projected_rest"])
    sentence = basis
    band = None
    if isinstance(x.get("projection_basis"), str) and x["projection_basis"].strip():
        parts = lane_view.clean(x["projection_basis"]).split(";", 1)
        sentence = parts[0].strip() or basis
        band = parts[1].strip() if len(parts) > 1 and parts[1].strip().startswith("band:") else None
    state = STATE.get(r.get("state"), "?")
    dead = r.get("state") in DEAD
    waiting = bool(wait) and not dead and not tabled
    if waiting:
        state = "WAIT"
    elif tabled and not dead:
        state = "tabl"
    if dead:
        rest, rest_kinds, sentence, band, x = None, None, None, None, {}
        label = r["state"]  # "stopped" or "parked"
    return {
        "name": name, "cli": cli, "state": state, "burnState": r.get("state"),
        "h1Out": _out(r.get("h1")), "h24Out": _out(r.get("h24")), "h24CacheRead": (r.get("h24") or {}).get("cacheRead"),
        "soFarOut": _out(total), "lastAt": r.get("lastAt"),
        "rest": None if dead else {"out": rest, "low": _out(x.get("projected_low")),
                                    "high": _out(x.get("projected_high"))},
        "closing": label in ("closing only", "goal met"), "basis": basis, "basisLabel": label, "phases": phases,
        "doing": ("%s: %s" % (tabled, action or task)) if tabled else (action or task),
        "wait": waiting, "tabled": tabled or None,
        "readable": r.get("reader", not (r.get("why") or "").startswith("fleet can't read")),
        "credits": credits, "backend": r.get("backend"),
        # the detail of a selected row (#652): the four kinds, the basis in words, the band, the open calls
        "task": task, "kinds": {"h1": kinds(r.get("h1")), "h24": kinds(r.get("h24")), "soFar": kinds(total),
                                "rest": rest_kinds, "low": kinds(x.get("projected_low")),
                                "high": kinds(x.get("projected_high"))},
        "basisSentence": sentence, "band": band,
        "calls": [store.call(name, c) for c in calls],
        "outByHour": series(r.get("outByHour"), LANE_HOURS),
    }


def bad_row(r, said):
    """The row of a lane whose own data could not be read (issue #991): its name and the error, every number unknown."""
    dead = r.get("state") in DEAD
    none = {"out": None, "low": None, "high": None}
    return {"name": r["name"], "cli": r.get("cli") or "claude", "state": STATE.get(r.get("state"), "?"),
            "burnState": r.get("state"), "h1Out": None, "h24Out": None, "h24CacheRead": None, "soFarOut": None,
            "lastAt": None, "rest": None if dead else none, "closing": False, "basis": None,
            "basisLabel": r.get("state") if dead else "row failed", "phases": None, "doing": "? " + said, "wait": False,
            "tabled": None, "readable": True, "credits": None, "backend": None, "task": "",
            "kinds": dict.fromkeys(("h1", "h24", "soFar", "rest", "low", "high")), "basisSentence": None, "band": None,
            "calls": [], "outByHour": None, "error": said}


def wait_age(x):
    age = _number(x.get("wait_age_s")) if isinstance(x, dict) else None
    return age if age is None or age >= 0 else None


def when_text(at):
    """A table trigger's time as the pane prints it: HH:MM today, else the weekday too; ? unreadable."""
    t = to_epoch(at) if isinstance(at, str) else None
    if t is None:
        return "?"
    day = lambda e: time.strftime("%Y%m%d", time.localtime(e))  # noqa: E731
    fmt = "%H:%M" if day(t) == day(now_epoch()) else "%a %H:%M"
    return time.strftime(fmt, time.localtime(t))


def tabled_items(root, store=None):
    """owner -> what it waits for, for each tabled item (fleet table work, and calls tabled on DECIDE): "tabled until
    18:00" for a time, "tabled until call-answered Q12" for an event. Read-only: the table files and the decisions as
    they are (no repair), so a frame never writes state."""
    found = []
    try:
        names = sorted(os.listdir(root / "table"))
    except OSError:
        names = []
    for f in names:
        if f.startswith("T") and f.endswith(".json"):
            item = burn._json(str(root / "table" / f))
            if isinstance(item, dict) and item.get("state") == "tabled":
                found.append(item)
    for row in (store or CallStore(root)).rows:
        if row.get("status") == "tabled" and isinstance(row.get("table"), dict):
            found.append(row["table"])
    out = {}
    for item in found:
        owner, trig = item.get("owner"), item.get("trigger")
        if not isinstance(owner, str) or not owner or not isinstance(trig, dict):
            continue
        kind, ref = lane_view.clean(trig.get("kind")), lane_view.clean(trig.get("ref"))
        text = "tabled until " + (when_text(trig.get("ref")) if kind == "time" else ("%s %s" % (kind, ref)).strip())
        out.setdefault(owner, []).append(text)
    return {n: ", ".join(sorted(set(v))) for n, v in out.items()}


def parked_count_lines(p, width, g):
    """Issue #710: the parked count line names all parked lanes, how many still wait (the rows shown below it) and the
    rest as hidden: '93 parked lanes, 25 still waiting (shown), 68 hidden  24h 1.2M out  9M c.read'. When that is wider
    than the pane, the counts keep their own line (the short '93 parked, 25 shown, 68 hidden' below the long form's
    width) and the 24h figures go on a second line."""
    stopped = " (%d stopped)" % p["stopped"] if p.get("stopped") else ""
    shown = p.get("shown", 0)
    hidden = p.get("hidden", max(0, p["count"] - shown))
    long_ = "%d parked lanes%s, %d still waiting (shown), %d hidden" % (p["count"], stopped, shown, hidden)
    short = "%d parked%s, %d shown, %d hidden" % (p["count"], stopped, shown, hidden)
    tail = "24h %s out  %s c.read" % (k(p["h24Out"]), k(p["h24CacheRead"]))
    if width_of(long_ + "  " + tail) <= width:
        return [long_ + "  " + tail]
    return [long_ if width_of(long_) <= width else short, "  " + tail]


PIN_PARKED_AFTER = 2 * 3600  # issue #713: a parked lane's wait this old leads the parked rows, with its age


def parked_wait_age(root, name, extra, calls, now=None):
    """Seconds a lane with no live process has waited: fleet burn's extra, else its goal-wait marker's time, else
    its oldest open call's time (a parked lane with no use in 24h has no extra row, #713); None when nothing says."""
    a = wait_age(extra.get(name))
    if a is not None:
        return a
    now = time.time() if now is None else now
    m = burn._json(str(root / "goal-wait" / (name + ".json")))
    ats = [to_epoch(m.get("at"))] if isinstance(m, dict) and isinstance(m.get("at"), str) else []
    ats = [t for t in ats if t is not None] or [t for t in (to_epoch(c.get("at")) for c in calls
                                                            if isinstance(c.get("at"), str)) if t is not None]
    return max(0, round(now - min(ats))) if ats else None


def pinned_rows(root, roster, extra, live, tabled=None, dead=None, store=None, note=None):
    """(pinned, waits). pinned: every LIVE lane whose goal waits on someone (a valid goal-wait marker, as lane-view
    reads it), then every parked or stopped lane whose wait is PIN_PARKED_AFTER old, marked parked, so a hold nobody
    answered (#713) is not left calm: the pane draws those first under the parked count, with their age, never above
    an active lane (#886). waits: a parked or stopped lane's younger wait, and every tabled lane that is not live
    (Q731); they show below those. A tabled lane never pins: it shows as tabled with its until time. dead: name ->
    burn state of the lanes in fleet burn's report that are not live (a parked lane with no use in 24h is not in it:
    park). store: the build's CallStore, which says which of a row's calls wait on the human (#887). note(part, error,
    kind) -> the error's words: a lane that fails is then a row with its error (#991); None: it raises."""
    store = store or CallStore(root)
    out, waits, tabled, dead = [], [], tabled or {}, dead or {}
    try:
        names = sorted(f[:-5] for f in os.listdir(root / "goal-wait") if f.endswith(".json"))
    except OSError:
        names = []

    def add(name):
        entry = roster.get(name)
        if not isinstance(entry, dict) or entry.get("status") in ("done", "archived") or entry.get(
                "role") in burn.DESK_ROLES:
            return
        state = "live" if name in live else STATE.get(dead.get(name), "park")
        try:
            task, action, wait, _, _ = lane_view.goal_details(name, entry, root)
            phases, calls = goal_facts(entry.get("goalFile"))
        except lane_view.RECORD_ERRORS:
            task, action, wait, phases, calls = "", "", "", None, []
        # what the detail of a lane with no row in fleet burn's report (parked, no use in 24h) still knows
        known = {"doing": action or task, "phases": phases}
        if name in tabled:
            if state != "live":  # a live tabled lane shows as tabl in the ranking (lane_row)
                waits.append(dict(known, name=name, state=state, reason=tabled[name], tabled=True, parked=True,
                                  ageSecs=None, calls=[]))
            return
        if not wait:
            return
        # lane-view writes the reason as "ID question, ID question" for the marker's calls
        calls = [c for c in calls if c.get("id") and re.search(r"(?:^|, )%s(?: |,|$)" % re.escape(str(c["id"])), wait)]
        aged = wait_age(extra.get(name)) if state == "live" else parked_wait_age(root, name, extra, calls)
        calls = [store.call(name, c) for c in calls]
        row = {"name": name, "parked": state != "live", "reason": ", ".join(map(call_text, calls)) or wait,
               "ageSecs": aged, "calls": calls}
        if state == "live":
            out.append(row)
        elif aged is not None and aged >= PIN_PARKED_AFTER:
            out.append(dict(row, state=state, **known))
        else:
            waits.append(dict(row, state=state, tabled=False, **known))
    for name in sorted(set(names) | set(tabled)):
        try:
            add(name)
        except Exception as e:
            if note is None:
                raise
            said = "? " + note("waiting lane " + name, e, "a waiting lane")
            row = {"name": name, "parked": name not in live, "reason": said, "ageSecs": None, "calls": []}
            (out if name in live else waits).append(dict(row, doing=said, phases=None, tabled=False, state=(
                "live" if name in live else STATE.get(dead.get(name), "park"))))
    # live lanes first (#886), then the human's calls (DECIDE, AUTH), ROUTE's, the rest; the longest wait first
    rank = {"DECIDE": 0, "DECIDE?": 0, "AUTH": 0, "ROUTE": 1}
    out.sort(key=lambda p: (p["parked"], min([rank.get(c["on"], 2) for c in p["calls"]] or [3]),
                            -(p["ageSecs"] if p["ageSecs"] is not None else -1), p["name"]))
    return out, waits


def desk_row(r, store):
    name = r["name"]
    doing = lane_view.DESK_TASKS.get(name, r.get("role") or "")
    if name == "DECIDE":
        ids = store.open_ids()
        if ids is not None:
            doing = "%d call%s open" % (len(ids), "" if len(ids) == 1 else "s")
    if r.get("retired"):
        doing = "retired desk"  # issue #658: its work moved in 1.0; shown only while it still used tokens
    return {"name": name, "state": STATE.get(r.get("state"), "?"), "h1Out": _out(r.get("h1")),
            "h24Out": _out(r.get("h24")), "doing": doing, "retired": bool(r.get("retired")),
            "kinds": {"h1": kinds(r.get("h1")), "h24": kinds(r.get("h24"))},
            "outByHour": series(r.get("outByHour"), LANE_HOURS)}


def weekly(account, name, fleet_extra):
    a = account if isinstance(account, dict) else None
    if a and a.get("kind") == "proxied":  # issue #658: a proxied backend has no Claude plan limit
        return {"leftPercent": None, "resetsAt": None, "lasts": None, "atReset": None, "why": "proxied: no plan limit",
                "source": None, "kind": "proxied"}
    if a and _number(a.get("usedPercent")) is not None:
        return {"leftPercent": round(max(0.0, 100 - a["usedPercent"]), 1), "resetsAt": a.get("resetsAt"),
                "lasts": a.get("lasts"), "atReset": a.get("atReset"), "why": None, "source": "fleet burn",
                "stale": bool(a.get("stale")), "ageSecs": _number(a.get("ageSecs")),
                "usedPercent": a["usedPercent"], "readAt": a.get("readAt")}  # issue #686: one reader merges by readAt
    if name == "claude":
        left = _number(fleet_extra.get("claude_weekly_share_left"))
        if left is not None and 0 <= left <= 100:
            reset = fleet_extra.get("reset_at")
            reset = burn.iso(reset) if _number(reset) is not None else reset if isinstance(reset, str) else None
            return {"leftPercent": left, "resetsAt": reset, "lasts": None, "atReset": None, "why": None,
                    "source": "fleet_burn_extra"}
    why = (a or {}).get("why") or "no reading"
    if name == "claude" and "status line" in why:  # name the files it looked in (issue #658)
        why = "no reading in claude-limits.json or burn-weekly.jsonl"
    return {"leftPercent": None, "resetsAt": None, "lasts": None, "atReset": None, "why": why, "source": None,
            "looked": (a or {}).get("looked")}


def ach_rows():
    """`ach quota --json` rows read once per build (issue #686), [] when ach is missing or every piece that shows a
    weekly reading is switched off."""
    import fleet_info_pieces as pieces
    if not {"quota", "usageweek", "header1", "usagesubs"} & set(pieces.enabled()):
        return []
    return pieces.ach_quota() or []


def build(now):
    """The pane's data: everything the text is drawn from, also what --json prints."""
    import fleet_usage_subs as subs
    root, parts = Path(mesh.state_dir()), errors.Parts()  # issue #991: a bad row or section fails alone
    roster = {n: e for n, e in mesh.load_roster().items() if isinstance(e, dict)}
    d = burn.report(now, hours=FLEET_HOURS, on_error=lambda n, e: parts.note(
        ("desk " if (roster.get(n) or {}).get("role") in burn.DESK_ROLES else "lane ") + n, e, "a row's usage"))
    extra, extra_why = load_extra(now, str(root), d)
    store = CallStore(root)
    tabled = parts.run("tabled items", lambda: tabled_items(root, store), {})

    def row(r):
        if r.get("error"):
            return bad_row(r, r["error"])
        try:
            return lane_row(r, roster.get(r["name"], {}), root, extra, tabled.get(r["name"]), store)
        except Exception as e:
            return bad_row(r, parts.note("lane " + r["name"], e, "a lane's row"))

    def desk(r):
        try:
            if not r.get("error"):
                return desk_row(r, store)
            said = r["error"]
        except Exception as e:
            said = parts.note("desk " + r["name"], e, "a desk's row")
        return {"name": r["name"], "state": STATE.get(r.get("state"), "?"), "h1Out": None, "h24Out": None,
                "doing": "? " + said, "retired": False, "kinds": {}, "outByHour": None, "error": said}

    def week(n):
        try:
            return weekly(d["account"].get(n), n, fx)
        except Exception as e:
            return dict(weekly(None, n, {}), why=parts.note("weekly limit " + n, e))
    rows = [row(r) for r in d["lanes"] if r["state"] not in DEAD]
    parked = [r for r in d["lanes"] if r["state"] in DEAD]
    pins = parts.run("waiting lanes", lambda: pinned_rows(
        root, roster, extra, {x["name"] for x in rows}, tabled, {r["name"]: r["state"] for r in parked}, store,
        parts.note))
    pinned, waits = pins or ([], [])
    call_store = store.state()
    if pins is None and not call_store["why"]:  # an empty list would read as "nobody waits on you"
        call_store["why"] = "the waiting lanes failed"
    bad, lost = any(x.get("error") for x in rows), any(r.get("error") for r in parked)
    waiting = {w["name"] for w in waits} | {x["name"] for x in pinned if x["parked"]}  # #713: pinned ones too
    rows.sort(key=lambda x: (x["h1Out"] is None, -(x["h1Out"] or 0), x["name"]))
    fx = extra.get("_fleet") if isinstance(extra.get("_fleet"), dict) else {}
    so_far = [_out((extra.get(r["name"]) or {}).get("so_far_total")) if isinstance(extra.get(r["name"]), dict)
              else None for r in rows]
    fleet_so_far, so_far_low = _out(fx.get("so_far_total")), bool(_number(fx.get("so_far_lanes_unknown")))
    if fleet_so_far is None and any(v is not None for v in so_far):
        fleet_so_far, so_far_low = sum(v for v in so_far if v is not None), None in so_far
    # a lane whose goal is met or only closing needs no more (issue #658: a fleet of finished lanes sums to ~0, not ?)
    rests = [x["rest"]["out"] if x["rest"]["out"] is not None else 0 for x in rows
             if x["rest"]["out"] is not None or x["closing"]]
    fits = fx.get("fits_before_reset")
    if bad:
        fits, so_far_low = None, True
    if ((d.get("account") or {}).get("claude") or {}).get("kind") == "proxied":
        fits = None  # issue #658: a leftover plan reading says nothing about a proxied backend
    t = d["totals"]
    ach = parts.run("ach quota", ach_rows, [])
    weeks = {n: week(n) for n in ("claude", "codex")}
    weeks = parts.run("weekly limits", lambda: subs.merge_weekly(now, weeks, ach), weeks)
    return {
        "errors": parts.errors,
        "at": d["at"], "scale": SCALE, "cells": BAR,
        "extra": {"available": not extra_why, "why": extra_why},
        "pinned": pinned,
        "lanes": rows,
        # every lane with no live process: parked, and stopped (a dead lane, Q731), with the waits of those
        "parked": {"count": len({r["name"] for r in parked} | waiting),
                   # issue #710: of that count, the lanes that still wait (a row each below the count line: the
                   # ones in pinned, 2h old, first), and the rest
                   "shown": len(waiting),
                   "hidden": len({r["name"] for r in parked} - waiting),
                   "stopped": sum(1 for r in parked if r["state"] == "stopped"),
                   # a parked lane that failed makes the sums unknown, never a smaller number (#991)
                   "h24Out": None if lost else sum(_out(r["h24"]) or 0 for r in parked),
                   "h24CacheRead": None if lost else sum((r["h24"] or {}).get("cacheRead", 0) for r in parked),
                   "lanes": [row(r) for r in parked], "waits": waits},
        "desks": [desk(r) for r in d["desks"]],
        "callStore": call_store,
        "fleet": {
            "h1": t["h1"], "h24": t["h24"],
            "soFarOut": fleet_so_far, "soFarLowerBound": so_far_low if fleet_so_far is not None else False,
            "restOut": sum(rests) if rests else None,
            "restLowerBound": len(rests) < len(rows),
            # issue #686: the one weekly reading: the later of the kit's own and ach's 7d row, for every consumer
            "weekly": weeks,
            "fitsBeforeReset": fits if isinstance(fits, bool) else None,
            "outByHour": series(t.get("outByHour"), FLEET_HOURS),
        },
        "achQuota": ach,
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
PALETTE.update({"keys": ("#e6edf3", True, "#1f6f3f"), "sel": ("#e6edf3", True, None)})  # #652: focus, cursor
PARAMS = {name: "%s38;5;%d%s" % ("1;" if bold else "", _xterm256(fg), ";48;5;%d" % _xterm256(bg) if bg else "")
          for name, (fg, bold, bg) in PALETTE.items()}
SGR = {name: "\x1b[%sm" % p for name, p in PARAMS.items()}
SEL_BG = {True: _xterm256("#264f78"), False: _xterm256("#1f2a37")}  # the cursor row: bright when focused, calm when not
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
    """A frame line that knows what it is, so paint() can color it after every width cut is made on plain text, and
    which row it belongs to (item: "pin:NAME", "lane:NAME" or "desk:NAME"), so the cursor can find it (#652)."""
    kind, data, item = "plain", None, None


def tag(kind, text, data=None, item=None):
    out = Line(text)
    out.kind, out.data, out.item = kind, data, item
    return out


def paint(line, g, bg=None):
    """line with SGR added: styles are set per character on the plain, already cut text, so the visible width is
    the plain width whatever the escapes. bg (an xterm-256 index) lays a background under the whole line: the
    cursor row (#652)."""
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
    elif kind in ("park-wait", "park-old"):
        span(0, len(text), "dim")
        if kind == "park-old":
            span(len(text) - data["tail"], len(text), "new")  # issue #713: the age of a hold nobody answered
        span(data["name_w"] + 1, data["name_w"] + 5, "faint")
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
    elif kind in ("file-bad", "file-wait"):  # a relay transfer that failed or stalled (#991)
        span(0, len(text), "hot" if kind == "file-bad" else "wait")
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
    elif kind in ("help", "sep", "status", "dk"):
        span(0, len(text), "dim")
    elif kind == "help-head":
        span(0, len(text), "b")
    elif kind == "keys":
        span(0, len(text), "keys" if data.get("focused") else "dim")
    elif kind == "prompt":
        span(0, len(text), "hot")
    for a, b, style in data.get("spans") or ():  # the legend's samples, the detail's names (#652)
        span(a, b, style)
    if data.get("glyphs"):
        glyph_runs(0, len(text))

    def code(style):
        if style is None:
            return "\x1b[48;5;%dm" % bg if bg is not None else None
        p = PARAMS[style]
        if bg is not None and "48;5;" not in p:
            p += ";48;5;%d" % bg
        return "\x1b[%sm" % p
    out, cur, prev = [], object(), None
    for ch, style in zip(text, st):
        if style != cur:
            new = code(style)
            if prev:
                out.append(RESET)
            if new:
                out.append(new)
            cur, prev = style, new
        out.append(ch)
    if prev:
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
    labels = [errors.drawn("a lane's label", lambda: label(r) if r["readable"] else "", lambda _: "") for r in m["lanes"]]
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

    def wait_line(kind, p):
        on = ",".join(sorted({c["on"] for c in p["calls"]})) or ""
        tail = " %s %s" % (on, age(p["ageSecs"])) if on else " " + age(p["ageSecs"])
        what = p["reason"] or ", ".join(c["id"] for c in p["calls"])
        if p.get("parked"):  # issue #713: marked with its state
            what = "%-4s %s" % (p.get("state") or "park", what)
        row = pad("%s %s" % (name_cell(p["name"], name_w, g), what), width - width_of(tail), g) + tail
        tail_n = len(" " + age(p["ageSecs"]))  # the age at the end of the row
        return tag(kind, fit(row, width, g), {"name_w": name_w, "tail": tail_n, "aged": p["ageSecs"] is not None},
                   item="pin:" + p["name"])
    waiting, old = split_pinned(m)
    pinned = []
    if waiting:
        head_text = "WAITING ON SOMEONE (%d) " % len(waiting)
        pinned.append(tag("wait-head", fit(head_text, width, g).ljust(width, g["rule"])))
        pinned += [wait_line("wait-row", p) for p in waiting]  # every one (#652): a live wait never folds
    lanes = [tag("head", fit("%s %-4s%s %s %s" % (pad("lane", name_w, g), "st", h1("1h"), pad("used+rest", bar_w, g),
                                                  "sofar+rest"), width, g)),
             tag("rule", rule)]

    def block(r):
        b = bar(r, g, bar_w)
        if not r["readable"]:
            c = r.get("credits")
            what = "%s %g credits" % (r["cli"], c["total"]) if c else "no %s data" % r["cli"]  # fits a 20-cell bar
            mid, lab = pad(what, bar_w, g), "?"
        else:
            mid, lab = (b if b is not None else pad("?", bar_w, g)), label(r)
        one = tag("lane", fit("%s %-4s%s %s %s" % (name_cell(r["name"], name_w, g), r["state"], h1(k(r["h1Out"])),
                                                  mid, lab), width, g),
                  {"name_w": name_w, "bar_w": bar_w, "show_h1": show_h1, "state": r["state"],
                   "hot": (_number(r["h1Out"]) or 0) >= HOT,
                   "projected": not r["closing"] and "?" not in lab}, item="lane:" + r["name"])
        basis = " [%s]" % fit(basis_text(r), max(8, width // 2 - 3), g)
        two = pad("  " + (r["doing"] or ""), width - width_of(basis), g) + basis
        return [one, tag("detail", fit(two, width, g), item="lane:" + r["name"])]
    blocks = [errors.drawn("a lane's row", lambda: block(r), lambda said: [
        tag("detail", fit("%s ? %s" % (name_cell(r["name"], name_w, g), said), width, g), item="lane:" + r["name"])])
        for r in m["lanes"]]
    p = m["parked"]
    count = [tag("park", fit(ln, width, g)) for ln in parked_count_lines(p, width, g)] if p["count"] else []
    park = [wait_line("park-old", w) for w in old]  # issue #886: below every active lane, the oldest waits first
    for w in p.get("waits") or ():  # a dead lane's wait shows here, calm, never pinned (Q731)
        on = ",".join(sorted({c["on"] for c in w["calls"]}))
        what = w["reason"] or ", ".join(c["id"] for c in w["calls"])
        tail = (" " + on) if on else ""
        row = "%s %-4s %s" % (name_cell(w["name"], name_w, g), w["state"], what)
        row = (pad(row, width - width_of(tail), g) + tail) if tail else row
        park.append(tag("park-wait", fit(row, width, g), {"name_w": name_w}, item="lane:" + w["name"]))
    desks = []
    if m["desks"]:
        desks = [tag("head", fit("%s %-4s %5s %5s %s" % (pad("desk", name_w, g), "st", "1h", "24h", "doing / waits"),
                                 width, g)), tag("rule", rule)]
        for d in m["desks"]:
            waits = bool(re.match(r"[1-9]\d* calls? open", d["doing"] or ""))
            desks.append(tag("desk", fit("%s %-4s %5s %5s %s" % (name_cell(d["name"], name_w, g), d["state"],
                                                                k(d["h1Out"]), k(d["h24Out"]), d["doing"]), width, g),
                             {"name_w": name_w, "state": d["state"], "waits": waits}, item="desk:" + d["name"]))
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
        if w.get("kind") == "proxied":
            foot.append(tag("week", fit("WEEK %-6s %s" % (n, w["why"]), width, g)))
            continue
        if w["leftPercent"] is None:
            foot.append(tag("week", fit("WEEK %-6s ? %s" % (n, w["why"]), width, g), {"unknown": True}))
            continue
        if w.get("stale"):  # issue #686: a reading from before the reset is no share left; say stale first
            used = w.get("usedPercent") if _number(w.get("usedPercent")) is not None else 100 - w["leftPercent"]
            foot.append(tag("week", fit("WEEK %-6s stale: %g%% used, read %s ago, before the reset" % (
                n, used, age(w.get("ageSecs"))), width, g), {"unknown": True}))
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
    answer = "yes" if fits else "no" if fits is False else "?"
    if fits is None and f["weekly"]["claude"].get("kind") == "proxied":
        answer = "no plan limit to fit (proxied)"
    foot.append(tag("fits", fit("fits? %s" % answer, width, g), {"fits": fits}))
    if not m["extra"]["available"]:
        foot.append(tag("dim", fit("? = unknown; new data: %s" % m["extra"]["why"], width, g)))

    def frame(n, w):
        lines = head + pinned + lanes + [ln for b in blocks[:n] for ln in b]
        if n < len(blocks):
            lines.append(tag("more", fit("+%d more lanes" % (len(blocks) - n), width, g)))
        lines += count + park[:w]
        if w < len(park):
            lines.append(tag("more", fit("+%d more parked, still waiting" % (len(park) - w), width, g)))
        return lines + desks + foot
    n, w = len(blocks), len(park)
    if rows:
        while w > 0 and len(frame(n, w)) > rows:  # issue #886: parked rows fold first, then active lanes
            w -= 1
        while n > 0 and len(frame(n, w)) > rows:
            n -= 1
    out = frame(n, w)
    return out[:rows] if rows else out


# ---------------------------------------------------------------- keys, cursor, detail, legend (#652)

# One table drives the key handler and the legend: (action, keys as typed, what it does).
KEYS = [("down", "j  Down", "cursor down a row (in the legend: a line)"),
        ("up", "k  Up", "cursor up a row"),
        ("pgdn", "PgDn  Space", "down a page"),
        ("pgup", "PgUp  b", "up a page"),
        ("top", "g  Home", "the first row"),
        ("bottom", "G  End", "the last row"),
        ("jump", "Enter", "go to the selected lane's window (fleet attach NAME)"),
        ("route", "r", "swap ROUTE in here; tmux prefix R swaps the burn pane back"),
        ("legend", "?", "this legend; ? or Esc closes it"),
        ("quit", "q  Ctrl-C", "asks quit? y/n; only y ends the pane")]
TOKENS = {"j": "down", "down": "down", "k": "up", "up": "up", "pgdn": "pgdn", " ": "pgdn", "pgup": "pgup",
          "b": "pgup", "g": "top", "home": "top", "G": "bottom", "end": "bottom", "enter": "jump", "r": "route",
          "?": "legend", "q": "quit", "ctrl-c": "quit", "esc": "close", "backspace": "close",
          "focus-in": "focus-in", "focus-out": "focus-out"}
CSI = {"A": "up", "B": "down", "5~": "pgup", "6~": "pgdn", "H": "home", "1~": "home", "7~": "home", "F": "end",
       "4~": "end", "8~": "end", "I": "focus-in", "O": "focus-out"}
SS3 = {"A": "up", "B": "down", "H": "home", "F": "end"}


def parse_keys(buf):
    """(tokens, rest) from the bytes a cbreak tty gave. A CSI or SS3 sequence is one token, an unknown one is
    swallowed whole (its bytes hold letters such as j or G); rest is an unfinished sequence to wait on. A mouse report
    (SGR CSI <...M or m, or legacy X10 CSI M and 3 raw bytes) is the token "mouse" (issue #763)."""
    out, i = [], 0
    while i < len(buf):
        c = buf[i]
        if c == 0x1b:
            if i + 1 >= len(buf):
                return out, buf[i:]
            if buf[i + 1] == ord("["):
                j = i + 2
                while j < len(buf) and not 0x40 <= buf[j] <= 0x7e:
                    j += 1
                if j >= len(buf):
                    return out, buf[i:]
                if j == i + 2 and buf[j] == ord("M"):  # issue #763: X10 mouse, its 3 raw bytes could read as keys
                    if j + 3 >= len(buf):
                        return out, buf[i:]
                    out.append("mouse")
                    i = j + 4
                    continue
                if buf[i + 2] == ord("<") and buf[j] in (ord("M"), ord("m")):
                    out.append("mouse")
                    i = j + 1
                    continue
                out.append(CSI.get(buf[i + 2:j + 1].decode("latin-1"), "unknown"))
                i = j + 1
                continue
            if buf[i + 1] == ord("O"):
                if i + 2 >= len(buf):
                    return out, buf[i:]
                out.append(SS3.get(chr(buf[i + 2]), "unknown"))
                i += 3
                continue
            out.append("esc")
            i += 1
            continue
        if c in (0x0d, 0x0a):
            out.append("enter")
        elif c == 0x09:
            out.append("tab")  # issue #659: the info pane's next view
        elif c == 0x03:
            out.append("ctrl-c")
        elif c in (0x7f, 0x08):
            out.append("backspace")
        elif 0x20 <= c < 0x7f:
            out.append(chr(c))
        else:
            out.append("unknown")  # other control bytes, and UTF-8 text: nothing
        i += 1
    return out, b""


def split_pinned(m):
    """(live, parked) of the model's pinned rows: the live ones draw on top, the parked ones under the parked count."""
    pinned = m.get("pinned") or []
    return [p for p in pinned if not p.get("parked")], [p for p in pinned if p.get("parked")]


def items(m):
    """The rows the cursor visits, top to bottom as _render draws them: waiting lanes, ranked lanes, parked lanes
    (the old waits first), desks."""
    waiting, old = split_pinned(m)
    return (["pin:" + p["name"] for p in waiting] + ["lane:" + r["name"] for r in m["lanes"]]
            + ["pin:" + p["name"] for p in old] + ["lane:" + w["name"] for w in m["parked"].get("waits") or ()]
            + ["desk:" + d["name"] for d in m["desks"]])


def keep_selected(sel, auto, its):
    """(sel, auto) for a list that now has the rows ITS. auto is the row the frame selected by itself: while it is the
    selection, nobody picked one. A picked lane is followed when its row changes kind (it starts to wait: lane:NAME is
    pin:NAME now); a row that is gone gives way to the first."""
    if sel in its or not its:
        return sel, auto
    name = sel.split(":", 1)[1] if sel and sel.startswith(("pin:", "lane:")) else None
    again = next((i for i in its if name and i in ("pin:" + name, "lane:" + name)), None)
    if again:
        return again, again if sel == auto else auto
    return its[0], its[0]


def scroll_to(lines, room, top, sel, auto):
    """(top, sel, auto) for a list of LINES drawn in ROOM rows. A picked row is kept in sight; a row nobody picked never
    scrolls the list: it stays while the list's top shows it, else the first row is selected (issue #886: the first
    lane parks, its row moves down, and the view must not go down with it). With the first row selected the list is
    at its very top, so the heading above that row shows too."""
    its = [getattr(ln, "item", None) for ln in lines]
    first = next((i for i in its if i), None)
    at = [i for i, it in enumerate(its) if sel and it == sel]
    if sel and sel == auto:
        if not at or at[-1] >= room:
            sel = auto = first
        top = 0
    elif at:
        if at[-1] >= top + room:
            top = at[-1] - room + 1
        if at[0] < top:
            top = 0 if sel == first and at[-1] < room else at[0]
    return max(0, min(top, max(0, len(lines) - room))), sel, auto


def new_state():
    return {"sel": None, "auto": None, "top": 0, "legend": False, "ltop": 0, "prompt": None, "msg": None, "focus": None,
            "focusEvents": False, "page": 10}


def fleet_bin():
    return os.environ.get("FLEET_BURN_PANE_FLEET") or os.path.join(os.path.dirname(HERE), "bin", "fleet")


def run_fleet(args):
    """Run fleet (bounded, no tty: its output must not draw over the pane); a one-line result for the footer."""
    import subprocess
    try:
        p = subprocess.run([fleet_bin()] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        return "fleet %s: %s" % (args[0], type(e).__name__)
    last = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
    return "fleet %s: %s" % (" ".join(args), "done" if p.returncode == 0 else (last[-1] if last else "exit %d"
                                                                                  % p.returncode))


def apply(token, st, m):
    """One key token on the pane's state; returns "exit" when the pane should end."""
    act = TOKENS.get(token)
    if st["prompt"] == "quit":
        st["prompt"] = None
        if token in ("y", "Y"):
            return "exit"
        st["msg"] = "kept running"
        return None
    if act in ("focus-in", "focus-out"):
        st["focus"], st["focusEvents"] = act == "focus-in", True
        return None
    st["msg"] = None
    rows = items(m) if m else []
    if act == "quit":
        st["prompt"] = "quit"
    elif act == "legend":
        st["legend"], st["ltop"] = not st["legend"], 0
    elif act == "close":
        st["legend"] = False
    elif st["legend"]:
        step = {"down": 1, "up": -1, "pgdn": st["page"], "pgup": -st["page"], "top": -10 ** 9,
                "bottom": 10 ** 9}.get(act)
        if step:
            st["ltop"] = max(0, st["ltop"] + step)
    elif act in ("down", "up", "pgdn", "pgup", "top", "bottom") and rows:
        at = rows.index(st["sel"]) if st["sel"] in rows else 0
        page = max(1, st["page"] // 2)
        at = {"down": at + 1, "up": at - 1, "pgdn": at + page, "pgup": at - page, "top": 0,
              "bottom": len(rows) - 1}[act]
        st["sel"] = rows[max(0, min(len(rows) - 1, at))]
        st["auto"] = rows[0] if act == "top" else None  # issue #886: g is the list's top again, the rest a pick
    elif act == "jump" and st["sel"]:
        st["msg"] = run_fleet(["attach", st["sel"].split(":", 1)[1]])
    elif act == "route":
        st["msg"] = run_fleet(["desks", "layout", "swap-route"])
    return None


def spark(values, g):
    """A sparkline: the lowest glyph for an empty hour, the rest scaled to the peak; None when unknown."""
    if values is None:
        return None
    ramp, peak = g["spark"], max(values) if values else 0
    return "".join(ramp[0] if not v or not peak else ramp[max(1, int(math.ceil(v * (len(ramp) - 1) / peak)))]
                   for v in values)


def peak_text(values, at):
    if not values or not max(values):
        return "nothing out"
    i = max(range(len(values)), key=lambda n: (values[n], n))
    hour = (int(to_epoch(at) // 3600) - (len(values) - 1 - i)) * 3600
    return "peak %s at %s" % (k(values[i]), time.strftime("%H:00", time.localtime(hour)))


def wrap(head, text, width, g, indent=8):
    """head then text, wrapped to width under an indent; long words are cut, not spilled."""
    import textwrap
    room = max(8, width - indent)
    parts = textwrap.wrap(text or "", room) or [""]
    out = [pad(head, indent, g) + parts[0]] + [" " * indent + p for p in parts[1:]]
    return [fit(ln, width, g) for ln in out]


def find_row(m, sel):
    kind, name = sel.split(":", 1)
    if kind == "desk":
        return "desk", next((d for d in m["desks"] if d["name"] == name), None)
    row = next((r for r in m["lanes"] + m["parked"].get("lanes", []) if r["name"] == name), None)
    pin = next((p for p in m["pinned"] + (m["parked"].get("waits") or []) if p["name"] == name), None)
    return "lane", (row, pin)


def detail_lines(m, sel, width, g):
    """The selected row in full: what it does, its phase, its waits, the four kinds for 1h, 24h, so far and rest
    (side by side, never summed; ? unknown), the basis in words, the band, and the out-per-hour sparklines."""
    if not sel:
        return [tag("help", fit("  j/k picks a row; its detail shows here", width, g))]
    kind, found = find_row(m, sel)
    name = sel.split(":", 1)[1]
    out, part = [], ["goal"]  # issue #659: each line names its info pane piece (goal, waits, burn)

    def line(text, k_="dk", **data):
        out.append(tag(k_, fit(text, width, g), dict(data, piece=part[0])))
    if kind == "desk":
        d = found or {}
        for ln in wrap("  doing", d.get("doing") or "?", width, g):
            line(ln)
        table = [("1h", (d.get("kinds") or {}).get("h1")), ("24h", (d.get("kinds") or {}).get("h24"))]
        foot = "a desk has no goal: no so far, no rest"
    else:
        row, pin = found
        row = row or {}
        doing = row.get("doing") or (pin or {}).get("doing") or (pin or {}).get("reason") or "?"
        for ln in wrap("  doing", doing, width, g):
            line(ln)
        ph = row.get("phases") or (pin or {}).get("phases")
        goal = ("phase %d of %d done" % (ph["done"], ph["total"]) if ph and ph["done"] else
                "phase 1 of %d, nothing done yet" % ph["total"] if ph else "no phases in its goal file")
        dead = row.get("burnState") if row.get("burnState") in DEAD else {"stop": "stopped", "park": "parked"}.get(
            (pin or {}).get("state"))
        if dead:
            goal += ", stopped (no live process)" if dead == "stopped" else ", parked"
        line(pad("  goal", 8, g) + goal)
        calls = row.get("calls") or (pin or {}).get("calls") or []
        part[0] = "waits"
        if calls:
            for i, c in enumerate(calls):
                for ln in wrap("  waits" if i == 0 else "", "%s (%s)" % (call_text(c), c["on"]),
                               width, g):
                    line(ln, spans=[(8, 8 + len(c["id"]), "wait")] if ln.strip().startswith(c["id"]) else ())
        else:
            line(pad("  waits", 8, g) + ("nothing" if not pin else pin["reason"]))
        kk = row.get("kinds") or {}
        table = [("1h", kk.get("h1")), ("24h", kk.get("h24")), ("so far", kk.get("soFar"))]
        if not dead:
            table.append(("rest", kk.get("rest")))
        foot = "no live process: no rest projection" if dead else None
    part[0] = "burn"
    line("%-8s%8s%9s%9s%8s" % ("", "in", "c.write", "c.read", "out"), "dk")
    for label_, v in table:
        cellv = lambda kind_: k((v or {}).get(kind_)) if v else "?"  # noqa: E731
        line("  %-6s%8s%9s%9s%8s" % (label_, cellv("in"), cellv("cacheWrite"), cellv("cacheRead"), cellv("out")),
             "dk", spans=[(34, 42, "b")])
    if kind == "lane":
        row = found[0] or {}
        if row.get("rest"):
            sentence = row.get("basisSentence") or row.get("basis") or "?"
            for ln in wrap("  basis", sentence, width, g):
                line(ln)
            lo, hi = (row["kinds"].get("low") or {}).get("out"), (row["kinds"].get("high") or {}).get("out")
            if lo is not None and hi is not None:
                why = (row.get("band") or "band").replace("band:", "").strip()
                for ln in wrap("  spread", "%s to %s out (%s)" % (k(lo), k(hi), why), width, g):
                    line(ln)
            else:
                line(pad("  spread", 8, g) + "?")
        elif foot:
            line("  " + foot)
    else:
        line("  " + foot)
    series_ = (found or {}).get("outByHour") if kind == "desk" else (found[0] or {}).get("outByHour")
    s = spark(series_, g)
    line("  out per hour, %s, last %dh" % ("this desk" if kind == "desk" else "this lane", LANE_HOURS))
    line("  " + (s + "  " + peak_text(series_, m["at"]) if s else "?  (no transcript to read)"), "dk",
         spans=[(2, 2 + len(s or ""), "used")])
    fs = spark(m["fleet"].get("outByHour"), g)
    line("  fleet out per hour, last %dh" % FLEET_HOURS)
    line("  " + (fs + "  " + peak_text(m["fleet"]["outByHour"], m["at"]) if fs else "?"), "dk",
         spans=[(2, 2 + len(fs or ""), "rest")])
    if kind == "lane" and (found[0] or found[1]):
        part[0] = "goal"
        line("  enter: fleet attach %s" % name)
    return out


def legend_lines(width, g):
    """The legend page: the bar glyphs, the colors, the state and wait tags, the columns, the units and the keys."""
    out = []

    def head(text):
        out.append(tag("help-head", fit(text, width, g)))

    def item(text, *styled, glyphs=False):
        spans = []
        for sub, style in styled:
            at = text.find(sub)
            if at >= 0:
                spans.append((at, at + len(sub), style))
        for i, ln in enumerate(wrap("", text, width, g, indent=2)):
            out.append(tag("help", ln, {"spans": spans if i == 0 else (), "glyphs": glyphs and i == 0}))
    head("LEGEND  (? or Esc closes it; j/k scroll)")
    head("BAR  a full bar is %s out tokens, the same scale on every row" % k(SCALE))
    item("%s  used so far (blue)" % (g["used"] * 2), glyphs=True)
    item("%s  the projected rest (amber)" % (g["rest"] * 2), glyphs=True)
    item("%s  the error band of the projection" % (g["band"] * 2), glyphs=True)
    item("%s  not used   %s  past the scale (red)" % (g["empty"] * 2, g["clip"]), glyphs=True)
    head("COLUMNS")
    item("lane   the lane's name; a long one is cut in the middle")
    item("st     its state, below")
    item("1h     out tokens in the last hour; red from %s" % k(HOT), ("red", "hot"))
    item("bar    used so far, then the rest, on the scale above")
    item("label  so far+rest: ~ a projection, done nothing left, ? unknown")
    item("line 2 what it does now [the projection basis]")
    head("STATE")
    item("work   working", ("work", "work"))
    item("WAIT   its goal waits on a call", ("WAIT", "wait"))
    item("dlg    a dialog waits in its pane", ("dlg", "wait"))
    item("tabl   tabled (fleet table): back at its until time", ("tabl", "dim"))
    item("idle   idle   stop  stopped   park  parked", ("idle", "idle"), ("park", "faint"))
    item("?      unknown")
    head("WAITING ON SOMEONE  every live lane whose goal waits")
    item("Q<n>   a call on DECIDE: yours to answer", ("Q<n>", "wait"))
    item("A<n>   an ask on AUTH: a sign-in", ("A<n>", "wait"))
    item("R<n>   a hold on ROUTE", ("R<n>", "wait"))
    item("then who holds it and how long it has waited (m minutes, h hours)")
    head("PARKED")
    item("N parked lanes (n stopped)  lanes with no live process, no rest projection")
    item("W still waiting (shown)  below it, each one whose goal still waits or is tabled; waits 2h old first, with age")
    item("H hidden  the rest: no wait left, or retired (fleet retire)")
    head("BASIS")
    item("phases n/m   n of m phases done, the rest at the same cost each")
    item("  open>avg   the open phase already used more than a done phase did on average")
    item("median N     what N finished lanes used past this point")
    item("closing only every phase done; the label says done")
    item("goal met     the goal is done: no rest")
    item("no basis yet, no usage yet; <cli>: no usage data (no store to read); kiro: credits only")
    head("UNITS")
    item("out tokens: the model's output; in, c.write and c.read (cache) are the other kinds, never summed")
    item("k = 1,000  M = 1,000,000  ? unknown, never zero")
    head("FLEET")
    item("1h and 24h out and cache reads, so far, the rest of all goals")
    item("WEEK  share left per account; fits? the rest fits before the reset")
    head("DETAIL  the lower half: the selected row")
    item("the four kinds for 1h, 24h, so far and rest; the basis; the spread; out per hour")
    head("KEYS")
    for _, keys, what in KEYS:
        item("%-12s %s" % (keys, what), (keys, "acc"))
    item("other keys do nothing; FOCUSED in the key line means your keys come here", ("FOCUSED", "keys"))
    return out


def keys_line(width, g, st):
    focused = st.get("focus") is True
    text = ("FOCUSED  " if focused else "") + "j/k move  enter jump  r ROUTE  ? keys  q quit"
    return tag("keys", pad(text, width, g) if focused else fit(text, width, g), {"focused": focused})


def footer(width, g, st):
    if st["prompt"] == "quit":
        return tag("prompt", fit("quit? y/n", width, g))
    if st["msg"]:
        return tag("status", fit(st["msg"], width, g))
    if st["legend"]:
        return tag("status", fit("? or Esc: back to the pane", width, g))
    return tag("status", fit("r: swap ROUTE in here  prefix R: swap back  ? keys", width, g))


def screen(m, width, rows, g, st, color=False):
    """The interactive frame, `rows` lines at most: the title and the key line stay on top, then the frame as one list
    that scrolls to keep the cursor in sight, a rule with the selected row's name and the position, the selected
    row's detail, and a footer (the ? keys hint, a prompt or a result). Nothing is cut: what does not fit scrolls."""
    if width < TINY or rows < 4:
        return render(m, width, g, rows=max(1, rows), color=color) if m else []
    full = _render(m, width, g)
    rows_ = items(m)
    st["sel"], st["auto"] = keep_selected(st["sel"], st.get("auto"), rows_) if rows_ else (None, None)
    body = rows - 3
    top = [full[0], keys_line(width, g, st)]
    if st["legend"]:
        text = legend_lines(width, g)
        st["page"] = max(1, body)
        st["ltop"] = max(0, min(st["ltop"], len(text) - body))
        view = text[st["ltop"]:st["ltop"] + body]
        if len(text) > body:
            view[-1] = tag("sep", fit("lines %d-%d of %d" % (st["ltop"] + 1, st["ltop"] + len(view), len(text)),
                                      width, g))
        lines = top + view + [footer(width, g, st)]
    else:
        lst = full[1:]
        for _ in range(2):  # the detail's height sets the list's, and the list may move an unpicked selection
            det = detail_lines(m, st["sel"], width, g) if body >= 8 else []
            d = min(len(det), max(0, (body - 1) // 2)) if det else 0
            n = body - d - (1 if d else 0)
            was = st["sel"]
            st["top"], st["sel"], st["auto"] = scroll_to(lst, n, st["top"], was, st["auto"])
            if st["sel"] == was:
                break
        st["page"] = max(1, n)
        view = lst[st["top"]:st["top"] + n]
        pos = " %d-%d/%d " % (st["top"] + 1, st["top"] + len(view), len(lst)) if len(lst) > n else " "
        name = " %s " % st["sel"].split(":", 1)[1] if st["sel"] else " "
        sep = fit(g["rule"] * 2 + name, width, g)
        sep = tag("sep", fit(sep + g["rule"] * max(0, width - width_of(sep) - width_of(pos)) + pos, width, g))
        lines = top + view + ([sep] + det[:d] if d else []) + [footer(width, g, st)]
        if not d and len(lst) > n:  # no room for the detail: the position goes on the footer
            lines[-1] = tag("status", fit(pos.strip() + "  " + str(lines[-1]), width, g))
    out = []
    for ln in lines[:rows]:
        selected = st["sel"] and getattr(ln, "item", None) == st["sel"] and not st["legend"]
        if not selected:
            out.append(paint(ln, g) if color else str(ln))
        elif color:
            padded = tag(ln.kind, str(ln) + " " * max(0, width - width_of(ln)), ln.data, ln.item)
            out.append(paint(padded, g, bg=SEL_BG[st.get("focus") is not False]))
        else:
            out.append("\x1b[7m" + str(ln) + " " * max(0, width - width_of(ln)) + RESET)  # reverse: not a color
    return out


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


def own_tmux(*args):
    """tmux on the server this pane runs in ($TMUX's socket; not FLEET_TMUX_SOCKET: another server can have a pane
    with the same %N), aimed at this pane only; None outside tmux."""
    sock = (os.environ.get("TMUX") or "").split(",")[0]
    # issue #680: a lane on a fleet with its own socket carries a decoy $TMUX (FLEET_LANE_TMUX_DIR/no-fleet-server);
    # only then is the real socket FLEET_TMUX_SOCKET_PATH. Issue #720: any other $TMUX names the server this pane runs
    # in, so FLEET_TMUX_SOCKET_PATH (inherited from a lane, say a test run from one) never wins over it.
    if os.path.basename(sock) == "no-fleet-server":
        sock = os.environ.get("FLEET_TMUX_SOCKET_PATH") or ""
    pane = os.environ.get("TMUX_PANE") or ""
    if not sock or not pane.startswith("%"):
        return None
    return ["tmux", "-u", "-S", sock] + [pane if a == "{pane}" else a for a in args]


def tmux_run(argv):
    import subprocess
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              universal_newlines=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None


def set_title(title="INFO"):
    """The pane's own tmux title, INFO (#659; BURN before), so its border and choose-tree read as the info pane."""
    argv = own_tmux("select-pane", "-t", "{pane}", "-T", title)
    if argv:
        tmux_run(argv)


def tmux_focus():
    """True when this pane is the active pane of the active window of an attached session; None when unknown."""
    argv = own_tmux("display-message", "-p", "-t", "{pane}", "#{pane_active} #{window_active} #{session_attached}")
    p = tmux_run(argv) if argv else None
    if p is None or p.returncode != 0:
        return None
    f = p.stdout.split()
    return len(f) == 3 and f[0] == "1" and f[1] == "1" and f[2] not in ("", "0")


def key_mode(fd):
    """The tty mode the keys need: no line buffering, no echo, and no signal from Ctrl-C, Ctrl-backslash or Ctrl-Z (they come
    in as bytes), no Ctrl-S freeze. Output processing stays on, so a frame's \n still returns the carriage."""
    import termios
    new = termios.tcgetattr(fd)
    new[0] &= ~(termios.IXON | termios.ICRNL)
    new[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
    new[6] = list(new[6])
    new[6][termios.VMIN], new[6][termios.VTIME] = 1, 0
    return new


def watch(secs, width_arg, argv=None):
    """argv (issue #813): the pane's own arguments; with them it re-execs itself on a new kit (Watcher in
    lib/fleet_info_pane_reexec.py) and keeps $FLEET_STATE/info-pane.json. None (a test calling in): neither."""
    pane = None
    if argv is not None:
        import fleet_info_pane_reexec as reexec
        pane = reexec.Watcher(argv)
        pane.record()
    try:
        rc = watch_loop(secs, width_arg, pane)
    finally:
        if pane is not None and pane.plan is None:
            pane.forget()
    if pane is not None and pane.plan is not None:
        pane.exec_now()  # the loop is out and the terminal is back as it found it
    return rc


def watch_loop(secs, width_arg, pane=None):
    g = glyphs()
    out = sys.stdout
    try:
        fd = sys.stdin.fileno()
        keys = os.isatty(fd) and out.isatty()
    except (AttributeError, ValueError, OSError):
        fd, keys = None, False
    if keys:
        return watch_keys(secs, width_arg, g, out, fd, pane=pane)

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
    keep, due = errors.Keeper("fleet burn-pane", secs), 0.0
    color = use_color(out)
    try:
        while True:
            if time.monotonic() >= due:  # new data on the --watch cadence only; a resize redraws what it has
                if pane is not None and keep.tried and pane.tick() and pane.attempt():
                    break  # issue #813: a new kit that imports cleanly; nothing half done without keys
                keep.started()
                try:
                    box = {"got": build(now_epoch())}
                except Exception as e:  # one bad read must not end the pane
                    box = {"err": e}
                keep.landed(box)
                due = time.monotonic() + secs
            columns, rows = pane_size()
            width = frame_width(width_arg, columns)
            lines = keep.screen(lambda m, n: render(m, width, g, rows=n, color=color),
                                max(5, rows - 1) - (1 if pane and pane.note else 0), lambda t: fit(t, width, g))
            if pane is not None and pane.note:
                lines = lines + [fit(pane.note, width, g)]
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


def watch_keys(secs, width_arg, g, out, fd, ui=None, pane=None):
    """--watch on a terminal with keys (#652): the same cadence and resize redraw, plus a cursor, the detail of the
    selected row, a legend, and a quit that asks. The tty mode is put back on every way out. ui (issue #659) draws
    the frame: build(now), new_state(), apply(token, st, m), screen(m, width, rows, g, st, color); default the info
    pane's structure A (lib/fleet_info_views.py). pane (issue #813) is the Watcher: on each data tick with nothing half
    done it may plan an exec into a new kit; the loop then returns, so the tty mode is put back first."""
    import termios
    if ui is None:
        import fleet_info_views
        ui = fleet_info_views.UI()
    tty_fd, saved = fd, termios.tcgetattr(fd)
    mode = key_mode(fd)

    def stop(*_):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)  # tmux kill-pane, a closed terminal
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # a kill -INT too: Ctrl-C asks first
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)

    def winch(*_):
        try:
            os.write(wake_w, b"w")
        except OSError:
            pass
    if hasattr(signal, "SIGWINCH"):
        signal.signal(signal.SIGWINCH, winch)
    st, due, poll_at, pending, dirty = ui.new_state(), 0.0, 0.0, b"", True
    if pane is not None and pane.carried:  # issue #813: the view and selection of the pane that exec'd this one
        import fleet_info_pane_reexec as reexec
        reexec.apply_carry(st, pane.carried)
    # issue #761: the data read (seconds on a busy host) runs on a worker thread, so a focus-in and the keys after it
    # are drawn at once while it reads. A ui with read and take splits it: read off the loop touches no ui state, take
    # puts the result in on the loop. Its own pipe says it is done (wake_r is the resize settle).
    read, take = (ui.read, ui.take) if hasattr(ui, "read") and hasattr(ui, "take") else (ui.build, None)
    built_r, built_w = os.pipe()
    os.set_blocking(built_r, False)
    os.set_blocking(built_w, False)
    job, slow_at = None, math.inf  # slow_at: when a read that does not end is said on the screen
    keep = errors.Keeper("fleet info-pane", secs, take)

    def read_off_loop(at, box):
        try:
            box["got"] = read(at)
        except Exception as e:  # one bad read must not end the pane
            box["err"] = e
        try:
            os.write(built_w, b"b")
        except OSError:
            pass

    color = use_color(out)
    in_tmux = own_tmux() is not None
    if in_tmux and hasattr(ui, "start"):
        try:
            ui.start()
        except Exception:  # the hooks are checked again at each send; the pane keeps drawing
            pass
    try:
        termios.tcsetattr(fd, termios.TCSANOW, mode)
        # 1049 and 3J (issue #759): the alternate screen keeps no history, so a shorter pane pushes no frame rows
        # into tmux's and a wheel has nothing to scroll; 3J clears what the pane started with
        out.write("\x1b[?25l\x1b[?1049h\x1b[3J\x1b[?1004h\x1b[H\x1b[J")  # 1004: the terminal reports focus
        out.flush()
        set_title()
        # 1000 and 1006 (issue #763): the pane asks for mouse reports (SGR), so tmux's mouse bindings forward a wheel
        # or a drag to it (mouse_any_flag) instead of entering copy-mode, which froze the frame; the loop drops them
        out.write("\x1b[?1000h\x1b[?1006h")
        out.flush()
        while True:
            now = time.monotonic()
            if pane is not None and now >= due and job is None and keep.tried and pane.tick():
                import fleet_info_pane_reexec as reexec  # issue #813: a new kit, read the same on two ticks
                if reexec.busy(st, pending, job, ui) is None and pane.attempt(st):
                    return 0  # the finally below puts the terminal back; watch() then execs
                dirty = dirty or bool(pane.note)
            if now >= due and job is None:
                job, due, slow_at = {}, math.inf, now + keep.slow_after + 0.1
                keep.started()
                if not keep.tried:  # the first read: the pane just opened, nobody types yet
                    read_off_loop(now_epoch(), job)
                    drain_pipe(built_r)
                    keep.landed(job)
                    job, due, dirty = None, time.monotonic() + secs, True
                else:
                    threading.Thread(target=read_off_loop, args=(now_epoch(), job), daemon=True).start()
            if in_tmux and now >= poll_at:  # ask tmux each second
                polled, poll_at = tmux_focus(), now + 1.0
                focus = polled
                if st["focusEvents"]:  # issue #717: events drive focus, the poll clears a missed focus-out
                    # issue #719: and sets a missed focus-in, but only on tmux's own edge (not focused, now focused).
                    # After break-pane -d and join-pane, tmux can keep its focus flag on the pane and send no focus-in
                    # when it is selected again; the edge still shows. A terminal's own focus-out leaves pane_active
                    # alone, so the poll never undoes that event.
                    rose = polled is True and st.get("polled") is not True
                    focus = False if polled is False else (True if rose else st["focus"])
                st["polled"] = polled
                dirty = dirty or focus != st["focus"]
                st["focus"] = focus
            if job is not None and now >= slow_at:
                slow_at, dirty = now + secs, True
            if dirty:  # new data, a resize, a key or a focus change: a focus poll alone draws nothing
                columns, rows = pane_size()
                width = frame_width(width_arg, columns)
                lines = keep.screen(  # issue #717: the FOCUSED row stays even while a read fails
                    lambda m, n: ui.screen(m, width, n, g, st, color=color),
                    max(5, rows - 1) - (1 if pane and pane.note else 0), lambda t: fit(t, width, g),
                    lambda: ui.bar(width, st, color) if hasattr(ui, "bar") else [])
                if pane is not None and pane.note:  # issue #813: the one line a failed restart leaves
                    lines = lines + [fit(pane.note, width, g)]
                out.write("\x1b[H" + "".join(ln + "\x1b[K\n" for ln in lines) + "\x1b[J")
                out.flush()
                dirty = False
                if hasattr(ui, "drawn"):
                    try:
                        ui.drawn(st, keep.model)
                    except Exception:  # a showing that can't be counted never ends the pane
                        pass
            wait = min(due, slow_at if job is not None else math.inf) - time.monotonic()
            if in_tmux:
                wait = min(wait, poll_at - time.monotonic())
            every = ui.idle_every(st) if in_tmux and hasattr(ui, "idle_every") else None
            if every:
                wait = min(wait, every)
            watched = [wake_r, built_r] + ([fd] if fd is not None else [])
            ready, _, _ = select.select(watched, [], [], min(3600.0, max(0.0, wait)))
            if not ready and every and fd is not None:  # issue #683: no key waits, so read the key counter now
                try:  # a true return (Q989: an alert or the send animation started, moves or ended) draws again
                    dirty = bool(ui.idle(st, lambda: bool(select.select([fd], [], [], 0)[0]))) or dirty
                except Exception:
                    pass
            if built_r in ready:
                drain_pipe(built_r)
                if job is not None and ("got" in job or "err" in job):
                    keep.landed(job)
                    job, due, dirty = None, time.monotonic() + secs, True
            if wake_r in ready:  # a drag sends a burst: wait until it settles (bounded), then draw once
                drain_pipe(wake_r)
                settle = time.monotonic() + 1.0
                while time.monotonic() < settle and select.select([wake_r], [], [], 0.1)[0]:
                    drain_pipe(wake_r)
                if fd is not None:
                    termios.tcsetattr(fd, termios.TCSANOW, mode)  # kept right across a resize
                dirty = True
            if fd is not None and fd in ready:
                try:
                    chunk = os.read(fd, 1024)
                except OSError:
                    chunk = b""
                if not chunk:  # the tty is gone: no more keys, keep drawing
                    fd = None
                    continue
                tokens, pending = parse_keys(pending + chunk)
                if pending and select.select([fd], [], [], 0.05)[0]:  # the rest of a sequence on its way
                    more, pending = parse_keys(pending + os.read(fd, 1024))
                    tokens += more
                elif pending == b"\x1b":
                    tokens, pending = tokens + ["esc"], b""
                elif pending:
                    pending = b""  # a cut sequence: drop it
                tokens = [t for t in tokens if t != "mouse"]  # issue #763: a wheel or click is no key, not even an
                for t in tokens:  # unknown one (that answers a quit? y/n or a pick prompt)
                    if ui.apply(t, st, keep.model) == "exit":
                        return 0
                dirty = dirty or bool(tokens)
    finally:
        try:
            out.write("\x1b[?1006l\x1b[?1000l")  # issue #763: the mouse back to tmux
            out.flush()
        except (OSError, ValueError):
            pass
        try:
            termios.tcsetattr(tty_fd, termios.TCSANOW, saved)
        except (termios.error, OSError, ValueError):
            pass
        try:
            out.write("\x1b[?1004l\x1b[?25h\x1b[?1049l")
            out.flush()
        except (OSError, ValueError):
            pass
    return 0


def drain_pipe(r):
    try:
        while os.read(r, 4096):
            pass
    except OSError:
        pass


def info_pieces(m, now):
    """issue #659: the info pane's status line pieces for --json: every switched-on piece, per lane and fleet-wide
    (lib/fleet_info_pieces.py collect), with the switches; ? (null) for any it can't read."""
    import fleet_info_pieces as pieces
    roster = {n: e for n, e in mesh.load_roster().items() if isinstance(e, dict) and e.get("status") not in (
        "done", "archived") and e.get("role") not in burn.DESK_ROLES}
    kinds = {r["name"]: r.get("kinds") for r in m["lanes"] + m["parked"].get("lanes", [])}
    return pieces.collect(now, roster, kinds, m["fleet"].get("weekly"), ach_rows=m.get("achQuota"))


def main(argv):
    sys.stdout.reconfigure(errors="replace")  # a wide character in a goal must not kill an ASCII pane
    ap = argparse.ArgumentParser(prog="fleet info-pane", description=__doc__.split("\n\n")[0])
    ap.add_argument("--watch", type=float, metavar="SECS", help="redraw in place every SECS seconds (at least 1)")
    ap.add_argument("--json", action="store_true", help="print the pane's data as JSON")
    ap.add_argument("--width", type=int, metavar="N", help="width in columns (at least %d)" % MIN_WIDTH)
    ap.add_argument("--restart", action="store_true",
                    help="respawn every info pane (tagged @fleet-desk-burn-pane) with its own command (issue #813)")
    ap.add_argument("--after-update", action="store_true",
                    help="what fleet update runs: respawn info panes that can't restart themselves (issue #813), and say "
                         "when the Fleet UI page or hub is from the kit before (#1009)")
    a = ap.parse_args(argv)
    if a.restart or a.after_update:
        import fleet_info_pane_reexec as reexec
        left = reexec.after_update(force=a.restart)
        if a.after_update:
            try:
                import fleet_ui
                fleet_ui.update_notes()
            except Exception as e:  # a note never fails an update
                print("Fleet UI: could not check the page (%s)" % e)
        return 1 if left else 0
    if a.width is not None and a.width < MIN_WIDTH:
        ap.error("--width must be at least %d" % MIN_WIDTH)
    if a.watch is not None and (not math.isfinite(a.watch) or a.watch < 1):
        ap.error("--watch must be at least 1 second")
    if a.watch is not None and a.json:
        ap.error("--watch and --json don't mix")
    if a.watch is not None:
        return watch(a.watch, a.width, list(argv))
    m = build(now_epoch())
    if a.json:
        m["pieces"] = info_pieces(m, now_epoch())
        print(json.dumps(m, indent=1))
        return 0
    width, g = frame_width(a.width, pane_size()[0]), glyphs()
    said = errors.parts_text(m["errors"])
    print("\n".join(render(m, width, g, color=use_color()) + ([fit(said, width, g)] if said else [])))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(0)
