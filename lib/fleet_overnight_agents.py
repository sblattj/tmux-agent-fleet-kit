#!/usr/bin/env python3
"""The box agents part of `fleet overnight` (#642): the user's scheduled jobs and when each fires next. Read-only.

list_agents(now, until) -> [ {label, source, schedule, next_fire, last_exit, state}, ... ]

- macOS: every plist in ~/Library/LaunchAgents (Label, StartCalendarInterval as a dict or a list of dicts,
  StartInterval, KeepAlive, RunAtLoad, Disabled), joined with `launchctl print gui/<uid>` for pid, last exit code and
  the disabled overrides. A job launchctl does not list is "not loaded".
- Linux: `systemctl --user list-timers --all`, plus one `systemctl --user show` for each timer's schedule and its
  service's state and last exit status.
- Anything else, or neither tool nor plist dir present: [].

Fields:
- source: "launchd" or "systemd".
- schedule: text. launchd: "daily HH:MM" for an Hour+Minute dict, else Key=value pairs ("Weekday=0 Hour=9"),
  several dicts joined with "; "; "every Ns" (StartInterval); "always" (KeepAlive); "at load" (RunAtLoad only).
  systemd: the OnCalendar expression, or the monotonic setting ("OnUnitActiveUSec=1h").
- next_fire: ISO 8601 in now's timezone, or None (always, at load, a timer with nothing scheduled). For StartInterval
  the plist does not say when the interval started, so next_fire is now + interval: a latest-by bound.
- last_exit: int or None (never ran, or not known); launchd shows a job killed by a signal as minus the signal.
- state: launchd "running" | "loaded" | "not loaded" | "disabled"; systemd "running" | "waiting" | "inactive" (or
  the timer's own ActiveState).

Window: with until set, a job is kept when next_fire < until, and a KeepAlive job ("always") is kept too, since it
runs through the window; jobs with no next fire otherwise (at load only, nothing scheduled) and disabled jobs are left
out. until=None keeps everything, disabled included. now and until must both be aware or both naive (ValueError
otherwise); pass an aware now (datetime.now().astimezone()) and next_fire comes back in its zone. Rows sort by next_fire, the ones with none last, then by label.

Calendar math happens on the wall clock of `now` in now's own tzinfo (naive stays naive), so a fixed-offset now gives
DST-free results; launchd itself fires on the system's local wall clock. Day and Weekday both set match either, like
crontab(5); Weekday 0 and 7 are Sunday. Pure parsers take text and paths; only run_readonly runs commands, with a
fixed argv, no shell and a timeout, and only launchctl print and systemctl list-timers / show.
"""
import datetime as dt
import os
import platform
import plistlib
import re
import subprocess
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

KEYS = ("label", "source", "schedule", "next_fire", "last_exit", "state")
CAL_ORDER = ("Month", "Day", "Weekday", "Hour", "Minute")
SEARCH_DAYS = 366 * 8 + 2  # Feb 29 can be 8 years away (2096 -> 2104)
TIMEOUT = 10


def run_readonly(argv, timeout=TIMEOUT):
    """Run one read-only command; its stdout, or None when it is missing, fails or times out."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           env=dict(os.environ, LC_ALL="C", TZ="UTC", SYSTEMD_PAGER="", PAGER="cat"))
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


# ---- launchd calendar ----

def _cal_matches_day(cal, day):
    if "Month" in cal and cal["Month"] != day.month:
        return False
    has_d, has_w = "Day" in cal, "Weekday" in cal
    d_ok = has_d and cal["Day"] == day.day
    w_ok = has_w and cal["Weekday"] % 7 == (day.weekday() + 1) % 7  # launchd 0/7 = Sunday; Python Monday = 0
    if has_d and has_w:
        return d_ok or w_ok
    if has_d:
        return d_ok
    if has_w:
        return w_ok
    return True


def _one_calendar_fire(cal, now):
    cal = {k: int(v) for k, v in cal.items() if k in CAL_ORDER}
    hours = [cal["Hour"]] if "Hour" in cal else range(24)
    minutes = [cal["Minute"]] if "Minute" in cal else range(60)
    start = now.replace(second=0, microsecond=0)
    for i in range(SEARCH_DAYS):
        day = (start + dt.timedelta(days=i)).date()
        if not _cal_matches_day(cal, day):
            continue
        for h in hours:
            for m in minutes:
                try:
                    t = start.replace(year=day.year, month=day.month, day=day.day, hour=h, minute=m)
                except ValueError:
                    return None
                if t > now:
                    return t
    return None


def next_calendar_fire(cal, now):
    """Next time strictly after now that a StartCalendarInterval dict (or list of dicts) matches; None if never."""
    cals = cal if isinstance(cal, list) else [cal]
    fires = [f for f in (_one_calendar_fire(c, now) for c in cals if isinstance(c, dict)) if f is not None]
    return min(fires) if fires else None


def _cal_text(cal):
    keys = set(cal) & set(CAL_ORDER)
    if keys == {"Hour", "Minute"}:
        return "daily %02d:%02d" % (int(cal["Hour"]), int(cal["Minute"]))
    if not keys:
        return "every minute"
    return " ".join("%s=%s" % (k, cal[k]) for k in CAL_ORDER if k in cal)


# ---- launchctl ----

def _section(text, name):
    """Lines of the top-level-in-domain `<name> = {` block (exact name, so 'services' skips 'disabled services')."""
    out, inside = [], False
    for line in text.splitlines():
        s = line.strip()
        if not inside:
            if s == name + " = {":
                inside = True
            continue
        if s == "}":
            break
        out.append(s)
    return out


def parse_launchctl_print(text):
    """`launchctl print gui/<uid>` services block -> {label: {pid, last_exit}}; pid 0 = not running, '-' = no exit."""
    out = {}
    for s in _section(text or "", "services"):
        parts = s.split(None, 2)
        if len(parts) != 3:
            continue
        pid, code, label = parts
        try:
            pid = int(pid)
        except ValueError:
            continue
        try:
            code = int(code)
        except ValueError:
            code = None
        out[label.strip()] = {"pid": pid, "last_exit": code}
    return out


def parse_launchctl_disabled(text):
    """`disabled services` block -> {label: True if disabled}."""
    out = {}
    for s in _section(text or "", "disabled services"):
        m = re.match(r'"([^"]+)"\s*=>\s*(\w+)', s)
        if m:
            out[m.group(1)] = m.group(2) == "disabled"
    return out


def _read_plist(path):
    try:
        with open(path, "rb") as f:
            d = plistlib.load(f)
    except Exception:  # a bad or unreadable plist is skipped, never raised
        return None
    return d if isinstance(d, dict) and isinstance(d.get("Label"), str) else None


def _iso(t):
    return t.isoformat() if t is not None else None


def _window(rows, until):
    keep = []
    for r, fire in rows:
        if until is not None and r["state"] == "disabled":
            continue
        if until is None or (fire is not None and fire < until) or (fire is None and r["schedule"] == "always"):
            keep.append((r, fire))
    keep.sort(key=lambda x: (x[1] is None, x[1], x[0]["label"]))  # None == None, so ties fall to the label
    return [r for r, _ in keep]


def launchd_agents(agents_dir, launchctl_text, now, until):
    """Rows for every LaunchAgent plist in agents_dir, joined with launchctl print text ('' or None when unknown)."""
    try:
        names = sorted(n for n in os.listdir(agents_dir) if n.endswith(".plist"))
    except OSError:
        return []
    svc = parse_launchctl_print(launchctl_text)
    disabled = parse_launchctl_disabled(launchctl_text)
    rows = []
    for n in names:
        p = _read_plist(os.path.join(agents_dir, n))
        if p is None:
            continue
        try:
            rows.append(_launchd_row(p, svc, disabled, now))
        except (TypeError, ValueError, OverflowError):  # an odd value in one plist skips that job, not the call
            continue
    return _window(rows, until)


def _launchd_row(p, svc, disabled, now):
    """One plist -> (row, fire datetime or None)."""
    label = p["Label"]
    fire, sched = None, ""
    cal = p.get("StartCalendarInterval")
    if isinstance(cal, (dict, list)):
        cals = cal if isinstance(cal, list) else [cal]
        sched = "; ".join(_cal_text(c) for c in cals if isinstance(c, dict))
        fire = next_calendar_fire(cal, now)
    elif isinstance(p.get("StartInterval"), int) and p["StartInterval"] > 0:
        sched = "every %ds" % p["StartInterval"]
        fire = now + dt.timedelta(seconds=p["StartInterval"])
    elif p.get("KeepAlive") not in (None, False):
        sched = "always"
    elif p.get("RunAtLoad"):
        sched = "at load"
    s = svc.get(label)
    if disabled.get(label, bool(p.get("Disabled"))):
        state = "disabled"
    elif s is None:
        state = "not loaded"
    else:
        state = "running" if s["pid"] > 0 else "loaded"
    return ({"label": label, "source": "launchd", "schedule": sched, "next_fire": _iso(fire),
             "last_exit": s["last_exit"] if s else None, "state": state}, fire)


# ---- systemd ----

_TS = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\s+(\S+))?")


def _parse_ts(field):
    m = _TS.search(field or "")
    if not m:
        return None
    t = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    if m.group(2) in ("UTC", "GMT"):
        return t.replace(tzinfo=dt.timezone.utc)
    return t  # another zone name: wall clock as printed (the live reader asks for TZ=UTC)


def parse_list_timers(text):
    """`systemctl --user list-timers --all` -> [{unit, activates, next, last}]; split by the header's column offsets."""
    lines = (text or "").splitlines()
    hdr = next((i for i, l in enumerate(lines) if l.startswith("NEXT") and "UNIT" in l), None)
    if hdr is None:
        return []
    h = lines[hdr]
    cols = [(name, h.index(name)) for name in ("NEXT", "LEFT", "LAST", "PASSED", "UNIT", "ACTIVATES") if name in h]
    out = []
    for line in lines[hdr + 1:]:
        if not line.strip():
            break
        f = {}
        for j, (name, at) in enumerate(cols):
            end = cols[j + 1][1] if j + 1 < len(cols) else None
            f[name] = line[at:end].strip()
        unit = f.get("UNIT", "").split()[0] if f.get("UNIT") else ""
        if not unit:
            continue
        out.append({"unit": unit, "activates": f.get("ACTIVATES", ""), "next": _parse_ts(f.get("NEXT")),
                    "last": _parse_ts(f.get("LAST"))})
    return out


def parse_systemctl_show(text):
    """`systemctl show` blocks (blank-line separated Key=value) -> {Id: {key: value}}."""
    out = {}
    for block in re.split(r"\n\s*\n", text or ""):
        d = {}
        for line in block.splitlines():
            k, sep, v = line.partition("=")
            if sep:
                d[k.strip()] = v.strip()
        if d.get("Id"):
            out[d["Id"]] = d
    return out


def _timer_schedule(d):
    cal = re.search(r"OnCalendar=(.*?)\s*;", d.get("TimersCalendar", ""))
    if cal:
        return cal.group(1)
    mono = re.search(r"\{\s*(\w+=\S+)", d.get("TimersMonotonic", ""))
    return mono.group(1) if mono else ""


def systemd_agents(timers_text, show_text, now, until):
    show = parse_systemctl_show(show_text)
    rows = []
    for t in parse_list_timers(timers_text):
        td, sd = show.get(t["unit"], {}), show.get(t["activates"], {})
        fire = t["next"]
        if fire is not None:
            if now.tzinfo is not None and fire.tzinfo is not None:
                fire = fire.astimezone(now.tzinfo)
            elif now.tzinfo is None and fire.tzinfo is not None:
                fire = fire.astimezone().replace(tzinfo=None)
        try:
            code = int(sd["ExecMainStatus"]) if "ExecMainStatus" in sd else None
        except ValueError:
            code = None
        svc_state, tim_state = sd.get("ActiveState", ""), td.get("ActiveState", "")
        if svc_state in ("active", "activating", "reloading", "deactivating"):
            state = "running"
        elif tim_state == "active":
            state = "waiting"
        else:
            state = tim_state or ("waiting" if fire else "inactive")
        rows.append(({"label": t["unit"], "source": "systemd", "schedule": _timer_schedule(td), "next_fire": _iso(fire),
                      "last_exit": code, "state": state}, fire))
    return _window(rows, until)


# ---- entry point ----

def list_agents(now, until, *, system=None, agents_dir=None, run=None, uid=None):
    """The user's scheduled jobs that fire before `until` (None: all). Read-only. See the module doc for fields."""
    if until is not None and (now.tzinfo is None) != (until.tzinfo is None):
        raise ValueError("now and until must both be timezone-aware or both naive")
    system = system or platform.system()
    run = run or run_readonly
    if system == "Darwin":
        agents_dir = agents_dir or os.path.expanduser("~/Library/LaunchAgents")
        if not os.path.isdir(agents_dir):
            return []
        uid = os.getuid() if uid is None else uid
        return launchd_agents(agents_dir, run(["launchctl", "print", "gui/%d" % uid]) or "", now, until)
    if system == "Linux":
        timers = run(["systemctl", "--user", "list-timers", "--all", "--no-pager"])
        if not timers:
            return []
        units = []
        for t in parse_list_timers(timers):
            units += [t["unit"]] + ([t["activates"]] if t["activates"] else [])
        show = run(["systemctl", "--user", "show", "--no-pager", "-p", "Id", "-p", "ActiveState", "-p", "ExecMainStatus",
                    "-p", "TimersCalendar", "-p", "TimersMonotonic", "--"] + units) if units else ""
        return systemd_agents(timers, show or "", now, until)
    return []


if __name__ == "__main__":
    import json
    import sys
    n = dt.datetime.now().astimezone()
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 12.0
    print(json.dumps(list_agents(n, n + dt.timedelta(hours=hours)), indent=2))
