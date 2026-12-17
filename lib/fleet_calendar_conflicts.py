#!/usr/bin/env python3
"""Calendar conflicts on the primary fleet (part of the fleet calendar forward): overlapping busy events across fleets.

  fleet inbox calendar conflicts [--json] [--no-mark]
      Read the merged calendar, find each pair of overlapping events once, and print a CAL-CONFLICT line for a new
      or changed pair and a CAL-CONFLICT-CLEAR line for a pair that went away. INBOX forwards the lines to DECIDE,
      which turns each into one call. Off by default: `conflicts = true` under [calendar_forward] in inbox.toml.

The merged calendar is two inputs:
  - every fleet's forwarded events: $FLEET_STATE/calendar/fleet-events/<fleet>.jsonl, CAL-EVENT records (INTERFACES.md
    "CAL-EVENT", issue #651) that the ingest keeps; the latest record per (fleet, uid) wins (by `updated`, then file
    order), op=cancel removes the event, and a line with an unknown key or a `v` other than 1 is skipped;
  - this fleet's own calendar: the busy blocks of $FLEET_STATE/calendar/busy.json (`fleet inbox calendar busy`), times
    only, shown as fleet `here` with no title (#596 keeps titles off busy.json).
Overlap is half open: a ends when b starts is not a conflict. An all-day event given as a bare date reads as local
midnight to the next local midnight. Busy events always count; tentative ones unless `conflict_tentative = false`;
free ones only with `conflict_free = true`. Two events with the same start, end and title on two fleets are one
meeting seen twice, not a conflict. Events that ended before now are left out.
Pair key: `cc-` + 12 hex of sha256 over the two sorted `fleet:uid` names. A pair is printed again only when either
event's start, end, all-day, busy or title changes. State: $FLEET_STATE/calendar/conflicts.json (0600), under
calendar/, so `fleet relay send-file` refuses it like the rest of calendar/ (#596); a CAL-CONFLICT text is refused
by `fleet relay send` too. --no-mark prints without writing state.
Clock: FLEET_NOW (epoch seconds, tests), else the wall clock.
"""
import datetime
import glob
import hashlib
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_calendar as C  # noqa: E402

VERSION = 1
BUSY_VALUES = ("busy", "free", "tentative")
OPS = ("upsert", "cancel")
HERE_FLEET = "here"
OPTIONS = "keep|move|decline-draft"
TITLE_MAX = 120
KEYS = {"v", "fleet", "uid", "op", "start", "end", "allDay", "busy", "title", "attendees", "updated"}
DEFAULTS = {"conflicts": False, "conflict_free": False, "conflict_tentative": True}
_FLEET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_UID = re.compile(r"^[0-9a-f]{16,64}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SettingsError(Exception):
    pass


# ---------------------------------------------------------------- paths and settings

def events_dir():
    return os.path.join(C.busy_dir(), "fleet-events")


def state_path():
    return os.path.join(C.busy_dir(), "conflicts.json")


def settings(table):
    """The [calendar_forward] keys this part reads, over the defaults. Other keys belong to the other parts."""
    out = dict(DEFAULTS)
    if table is None:
        return out
    if not isinstance(table, dict):
        raise SettingsError("[calendar_forward] must be a table")
    for k in DEFAULTS:
        if k in table:
            if not isinstance(table[k], bool):
                raise SettingsError("[calendar_forward] %s must be true or false" % k)
            out[k] = table[k]
    return out


# ---------------------------------------------------------------- reading

def _local_midnight(s):
    d = datetime.datetime.strptime(s, "%Y-%m-%d")
    return d.astimezone().timestamp()  # a naive datetime's astimezone() reads it as local wall time


def event_times(start, end, all_day):
    """(start, end) epoch seconds, or None. A bare date (all day) is local midnight; an end of None or not after the
    start makes an all-day event one day long and any other event unreadable."""
    if not isinstance(start, str):
        return None
    if _DATE.match(start.strip()):
        s = _local_midnight(start.strip())
    else:
        s = C.parse_time(start)
    if s is None:
        return None
    e = None
    if isinstance(end, str) and end.strip():
        e = _local_midnight(end.strip()) if _DATE.match(end.strip()) else C.parse_time(end)
    if e is None or e <= s:
        if not all_day:
            return None
        e = s + 86400
    return s, e


def clean_title(t):
    if not isinstance(t, str):
        return ""
    t = re.sub(r"[\x00-\x1f\x7f\"\\]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:TITLE_MAX]


def valid(rec):
    """Why a CAL-EVENT record can't be read, or None."""
    if not isinstance(rec, dict):
        return "not an object"
    if rec.get("v") != 1:
        return "v is not 1"
    if set(rec) - KEYS:
        return "unknown key"
    if not isinstance(rec.get("fleet"), str) or not _FLEET.match(rec["fleet"]) or rec["fleet"] == HERE_FLEET:
        return "bad fleet"
    if not isinstance(rec.get("uid"), str) or not _UID.match(rec["uid"]):
        return "bad uid"
    if rec.get("op") not in OPS:
        return "bad op"
    if rec["op"] == "upsert":
        if rec.get("busy") not in BUSY_VALUES:
            return "bad busy"
        if not isinstance(rec.get("allDay", False), bool):
            return "bad allDay"
        if event_times(rec.get("start"), rec.get("end"), rec.get("allDay") is True) is None:
            return "bad start or end"
    return None


def read_fleet_events(path=None):
    """(events, bad): the live forwarded events, the latest record per (fleet, uid), cancels removed."""
    d = path or events_dir()
    latest, bad, order = {}, 0, 0
    for f in sorted(glob.glob(os.path.join(d, "*.jsonl"))):
        try:
            with open(f, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            bad += 1
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if valid(rec):
                bad += 1
                continue
            order += 1
            name = os.path.basename(f)[:-len(".jsonl")]  # FLEET:RELAY for a fleet on a further relay (#888)
            key = (name if name.startswith(rec["fleet"] + ":") else rec["fleet"], rec["uid"])
            upd = rec.get("updated") if isinstance(rec.get("updated"), str) else ""
            prev = latest.get(key)
            if prev is None or (upd, order) >= (prev[0], prev[1]):
                latest[key] = (upd, order, rec)
    out = []
    for (fleet, uid), (_, _, rec) in sorted(latest.items()):
        if rec["op"] == "cancel":
            continue
        s, e = event_times(rec["start"], rec.get("end"), rec.get("allDay") is True)
        out.append({"fleet": fleet, "uid": uid, "start": rec["start"], "end": rec.get("end"), "s": s, "e": e,
                    "allDay": rec.get("allDay") is True, "busy": rec["busy"], "title": clean_title(rec.get("title"))})
    return out, bad


def read_here_events(path=None):
    """This fleet's own busy blocks from busy.json, times only. A block's uid is a digest of its times."""
    try:
        with open(path or C.busy_path(), encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for b in (doc.get("busy") if isinstance(doc, dict) else None) or []:
        if not isinstance(b, dict):
            continue
        t = event_times(b.get("start"), b.get("end"), False)
        if t is None:
            continue
        uid = hashlib.sha256(("%s|%s" % (b["start"], b["end"])).encode()).hexdigest()[:16]
        out.append({"fleet": HERE_FLEET, "uid": uid, "start": b["start"], "end": b["end"], "s": t[0], "e": t[1],
                    "allDay": False, "busy": "tentative" if b.get("tentative") else "busy", "title": ""})
    return out


# ---------------------------------------------------------------- finding

def name(ev):
    return "%s:%s" % (ev["fleet"], ev["uid"])


def pair_key(a, b):
    x, y = sorted((name(a), name(b)))
    return "cc-" + hashlib.sha256(("%s\n%s" % (x, y)).encode()).hexdigest()[:12]


def signature(a, b):
    parts = []
    for ev in sorted((a, b), key=name):
        parts.append("|".join(str(ev[k]) for k in ("start", "end", "allDay", "busy", "title")))
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def counts(ev, opts):
    if ev["busy"] == "busy":
        return True
    if ev["busy"] == "tentative":
        return opts["conflict_tentative"]
    return opts["conflict_free"]


def same_meeting(a, b):
    return a["fleet"] != b["fleet"] and a["s"] == b["s"] and a["e"] == b["e"] and a["title"] \
        and a["title"].casefold() == b["title"].casefold()


def find(events, opts, at):
    """{key: (a, b)} for each overlapping pair, a before b by name. Events that ended by `at` are left out."""
    live = sorted((ev for ev in events if counts(ev, opts) and ev["e"] > at), key=lambda ev: (ev["s"], name(ev)))
    out = {}
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            if b["s"] >= a["e"]:
                break  # sorted by start: nothing later starts before a ends
            if a["s"] < b["e"] and not same_meeting(a, b):
                x, y = sorted((a, b), key=name)
                out[pair_key(a, b)] = (x, y)
    return out


# ---------------------------------------------------------------- state and output

def load_state():
    try:
        with open(state_path(), encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    pairs = doc.get("pairs") if isinstance(doc, dict) else None
    return pairs if isinstance(pairs, dict) else None


def save_state(pairs):
    from fleet_watch_active import _write_private
    os.makedirs(C.busy_dir(), mode=0o700, exist_ok=True)
    _write_private(state_path(), {"version": VERSION, "pairs": pairs})


def describe(ev):
    t = '"%s"' % ev["title"] if ev["title"] else "(times only)"
    return "%s..%s%s %s fleet=%s" % (ev["start"], ev["end"], " all-day" if ev["allDay"] else "", t, ev["fleet"])


def public(ev):
    return {k: ev[k] for k in ("fleet", "uid", "start", "end", "allDay", "busy", "title")}


def run(opts, at, mark=True):
    """(rows, error): rows are {"type": conflict|clear, "key", "changed"?, "events"?} in print order."""
    prev = load_state()
    if prev is None:
        return None, "conflicts.json is unreadable"
    fleet_events, bad = read_fleet_events()
    found = find(fleet_events + read_here_events(), opts, at)
    rows, pairs = [], {}
    for key in sorted(found, key=lambda k: (found[k][0]["s"], k)):
        a, b = found[key]
        sig = signature(a, b)
        old = prev.get(key) if isinstance(prev.get(key), dict) else None
        pairs[key] = {"sig": sig, "end": max(a["e"], b["e"]), "at": old["at"] if old and old.get("sig") == sig
                      else C.iso(at)}
        if old and old.get("sig") == sig:
            continue
        rows.append({"type": "conflict", "key": key, "changed": bool(old), "events": [public(a), public(b)]})
    for key in sorted(prev):
        if key in pairs:
            continue
        end = prev[key].get("end") if isinstance(prev[key], dict) else None
        if isinstance(end, (int, float)) and end <= at:
            continue  # it is over, not resolved: nothing to tell DECIDE
        rows.append({"type": "clear", "key": key})
    if mark:
        save_state(pairs)
    return (rows, bad), None


def line(row):
    if row["type"] == "clear":
        return "CAL-CONFLICT-CLEAR %s" % row["key"]
    a, b = row["events"]
    return "CAL-CONFLICT %s%s %s x %s options=%s" % (row["key"], " changed" if row["changed"] else "",
                                                   describe(a), describe(b), OPTIONS)


def cmd_conflicts(argv, table):
    as_json, mark = "--json" in argv, "--no-mark" not in argv
    extra = [a for a in argv if a not in ("--json", "--no-mark")]
    if extra:
        print("fleet inbox calendar conflicts: [--json] [--no-mark]", file=sys.stderr)
        return 2
    try:
        opts = settings(table)
    except SettingsError as e:
        print("calendar conflicts: %s" % e, file=sys.stderr)
        return 2
    if not opts["conflicts"]:
        print("calendar conflicts: off ([calendar_forward] conflicts = true turns it on)", file=sys.stderr)
        return 0
    res, err = run(opts, C.now(), mark)
    if err:
        print("calendar conflicts: %s" % err, file=sys.stderr)
        return 1
    rows, bad = res
    if bad:
        print("calendar conflicts: skipped %d bad record(s)" % bad, file=sys.stderr)
    for r in rows:
        print(json.dumps(r, sort_keys=True) if as_json else line(r))
    return 0
