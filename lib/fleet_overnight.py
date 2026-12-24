"""fleet overnight [--until TIME] [--json] (issue #642): what will do work, or may, before morning. Read-only.

  fleet overnight                   until the next 08:00 local time
  fleet overnight --until 06:30     the next 06:30 local; also an ISO time with a zone (2030-01-05T07:00:00Z) or a
                                    span from now (8h, 90m, 1d)
  fleet overnight --json            the same facts as one JSON object

Sections, each from the code behind its own verb, never from that verb's text:
  desks     each standing desk: live, parked, off (fleet desks off, by whom) or not launched; its idle_park from
            roles.toml (lib/fleet_roles.py idle_park_secs); whether it is a night desk
  night     night mode now (lib/fleet_night.py status_json) and what `fleet night on` would change: the dry-run plan
            (lib/fleet_night.py plan), which writes nothing
  lanes     every other roster lane: its goal state and tick action (`fleet tick --json --no-hooks`), the open items
            its goal file waits on (openCalls: Q<n> on DECIDE, A<n> on AUTH, R<n> holds on ROUTE), and park due
  table     tabled calls and work (fleet table): a time trigger inside the window returns before --until; an event
            trigger returns on that event, at no known time
  timers    the fleet schedule jobs (lib/fleet_schedule.py JOBS, interval) with each one's next run and the runs
            before --until, and the probe targets (lib/fleet_probe.py) with each one's next due time
  tokens    recent use per lane and desk from fleet burn (lib/fleet_burn.py report): last hour and 24 hours; null is
            unknown, never 0
  agents    the box's own scheduled jobs from lib/fleet_overnight_agents.py list_agents(now, until) (aware datetimes):
            launchd on macOS, systemd user timers on Linux, those firing before --until plus KeepAlive ones.
            "not available" while that module is missing

Read-only: no model call, no message, no file written, no lock taken that creates a file. `fleet tick --json
--no-hooks` runs with FLEET_SCHEDULE_SPAWN=0, FLEET_TICK_NO_UNREAD=1 and FLEET_TICK_READONLY=1 (no roster heal, no
OpenCode session lookup).
Clock: FLEET_NOW (epoch seconds) overrides now, for tests.
"""
import datetime as dt
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_mesh as mesh  # noqa: E402
import fleet_roles  # noqa: E402

MORNING = (8, 0)
KINDS = ("in", "cacheWrite", "cacheRead", "out")
TICK_TIMEOUT = 120
WHY_NO_AGENTS = "not available"


class UsageError(ValueError):
    pass


# ---------------------------------------------------------------- clock

def now_epoch():
    try:
        return float(os.environ.get("FLEET_NOW") or 0) or dt.datetime.now().timestamp()
    except ValueError:
        return dt.datetime.now().timestamp()


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def local(t):
    return dt.datetime.fromtimestamp(t).strftime("%a %H:%M")


def _next_clock(now, hh, mm):
    base = dt.datetime.fromtimestamp(now)
    at = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if at.timestamp() <= now:
        at = (base + dt.timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
    return at.timestamp()


def parse_until(value, now):
    """Epoch seconds of --until: none = the next 08:00 local; HH:MM = its next time; 8h/90m/1d = from now; an ISO
    time needs a zone."""
    if value is None or value == "":
        return _next_clock(now, *MORNING)
    v = value.strip()
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", v)
    if m:
        return _next_clock(now, int(m.group(1)), int(m.group(2)))
    if re.fullmatch(r"\d+[mhd]", v):
        secs = fleet_roles.duration_secs(v)
        if not secs:
            raise UsageError("--until %s: a span above zero (8h, 90m, 1d)" % value)
        return now + secs
    try:
        t = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise UsageError("--until %s: give HH:MM, a span (8h, 90m, 1d) or an ISO time with a zone" % value)
    if t.utcoffset() is None:
        raise UsageError("--until %s: an ISO time needs a zone, e.g. 2030-01-05T07:00:00Z" % value)
    if t.timestamp() <= now:
        raise UsageError("--until %s is not in the future" % value)
    return t.timestamp()


def _epoch(value):
    if type(value) in (int, float) and value > 0:
        return float(value)
    if isinstance(value, str) and value:
        try:
            t = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if t.utcoffset() is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.timestamp()
    return 0.0


# ---------------------------------------------------------------- facts

def tick_facts():
    """{name: tick row} from `fleet tick --json --no-hooks`, or None when it fails."""
    # --no-hooks: no hook, no schedule start; READONLY: no roster heal, no OpenCode session lookup (those write)
    env = dict(os.environ, FLEET_STATE=mesh.state_dir(), FLEET_TICK_NO_UNREAD="1", FLEET_SCHEDULE_SPAWN="0",
               FLEET_TICK_READONLY="1")
    try:
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet-lifecycle"), "tick", "--json", "--no-hooks"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True,
                           timeout=TICK_TIMEOUT)
        rows = json.loads(p.stdout) if p.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    return {f["name"]: f for f in rows if isinstance(f, dict) and f.get("name")}


def _read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError, RecursionError):
        return None


def goal_waits(goal_file):
    """The open items a goal file waits on: [{id, on, what}], or None when there is no readable goal file."""
    d = _read_json(goal_file) if goal_file else None
    if not isinstance(d, dict):
        return None
    items = d.get("openCalls", d.get("openForHuman", []))
    out = []
    for q in items if isinstance(items, list) else []:
        if not isinstance(q, dict) or q.get("status") != "open":
            continue
        qid = str(q.get("id") or "?")
        on = q.get("on") or {"Q": "DECIDE", "A": "AUTH", "R": "ROUTE"}.get(qid[:1], "?")
        out.append({"id": qid, "on": on, "what": str(q.get("reason") or q.get("q") or q.get("question") or "")[:120]})
    return out


def section_desks(roster, facts, night_ds):
    import fleet_desks_off
    wanted, src = fleet_roles.resolve("desks")
    off = fleet_desks_off.read()
    names = list(wanted) + [n for n, e in sorted(roster.items())
                            if n not in wanted and isinstance(e, dict) and n in fleet_roles.DESKS]
    rows = []
    for n in names:
        e = roster.get(n) if isinstance(roster.get(n), dict) else None
        f = (facts or {}).get(n) or {}
        if n in off:
            state = "off"
        elif e is None:
            state = "not launched"
        elif e.get("status") == "parked":
            state = "parked"
        elif f.get("paneAlive"):
            state = "live"
        elif facts is None:
            state = "unknown"
        else:
            state = "down"
        secs = fleet_roles.idle_park_secs(n.lower())
        idle, idle_src = fleet_roles.resolve("idle_park", n.lower())
        rows.append({"name": n, "state": state, "offBy": (off.get(n) or {}).get("by") if n in off else None,
                     "idlePark": idle or "off", "idleParkSource": idle_src,
                     "idleParkSecs": secs, "nightDesk": n in night_ds, "action": f.get("action")})
    return rows, src


def section_night(facts):
    """Night mode now, and the dry-run of `fleet night on` from the facts already read."""
    import fleet_night
    st = fleet_night.status_json()
    out = {"on": st["on"], "since": st["since"], "desksOff": st["desks"], "lanesParked": st["lanes"], "wouldOn": None,
           "why": None}
    if st["on"]:
        out["why"] = "night mode is already on: fleet night on would change nothing"
        return out
    if facts is None:
        out["why"] = "could not read fleet tick --json (lane facts)"
        return out
    saved = fleet_night._tick_facts
    fleet_night._tick_facts = lambda: facts  # one tick read for the whole report
    try:
        take, keep, lanes, busy, src = fleet_night.plan()
    except ValueError as e:
        out["why"] = str(e)
        return out
    finally:
        fleet_night._tick_facts = saved
    out["wouldOn"] = {"source": src, "desksOff": take, "desksKept": [{"name": d, "why": w} for d, w in keep],
                      "lanesParked": lanes, "lanesKept": [{"name": n, "why": w} for n, w in busy],
                      "autoOff": ["WATCH", "LEARN", "LISTEN"], "models": "every model stays as it is"}
    return out


def section_lanes(roster, facts):
    rows = []
    for n, e in sorted(roster.items()):
        if not isinstance(e, dict) or n in fleet_roles.DESKS:
            continue
        f = (facts or {}).get(n) or {}
        if e.get("status") in ("done", "archived") and not f.get("paneAlive"):
            continue
        action = f.get("action")
        rows.append({"name": n, "cli": e.get("cli") or "claude", "role": e.get("role") or "worker",
                     "status": f.get("status") or e.get("status") or "live", "paneAlive": f.get("paneAlive"),
                     "goalState": f.get("goalState") or e.get("goalState") or "none",
                     "action": action, "parkDue": bool(action and action.startswith("park")),
                     "waitsOn": goal_waits(e.get("goalFile"))})
    return rows


def _table_items():
    """Tabled calls and work, read the way fleet table ls reads them, without a lock or a repair write."""
    import fleet_table
    items = [dict(r["table"], id=r["id"], title=r.get("question")) for r in mesh.decisions(repair=False)
             if isinstance(r, dict) and r.get("status") == mesh.TABLED and isinstance(r.get("table"), dict)]
    root = fleet_table._root()
    for p in sorted(root.glob("T*.json")) if root.is_dir() else []:
        d = _read_json(str(p))
        if isinstance(d, dict) and d.get("state") == "tabled":
            items.append(d)
    return items


def section_table(now, until):
    rows = []
    for it in _table_items():
        trig = it.get("trigger") if isinstance(it.get("trigger"), dict) else {}
        kind, ref = trig.get("kind"), trig.get("ref")
        row = {"id": it.get("id") or "?", "kind": it.get("kind") or ("call" if str(it.get("id", "")).startswith("Q")
                                                                      else "work"),
               "owner": it.get("owner"), "title": it.get("title") or it.get("reason"), "trigger": "%s:%s" % (kind, ref),
               "at": None, "returns": "on event"}
        if kind == "time":
            t = _epoch(ref)
            row["at"] = iso(t) if t else None
            row["returns"] = "now" if t and t <= now else "before until" if t and t <= until else "after until"
        rows.append(row)
    rows.sort(key=lambda r: (r["at"] is None, r["at"] or "", r["id"]))
    return rows


def _runs(next_at, every, until):
    if not every or next_at > until:
        return 0
    return int((until - next_at) // every) + 1


def section_timers(now, until):
    import fleet_schedule
    sched = {"running": None, "why": None, "jobs": []}
    d = os.path.join(mesh.state_dir(), "schedule")
    if not os.path.isdir(d):  # fleet_schedule.path() would create it
        sched["running"], sched["why"] = False, "never started (no schedule state yet)"
    else:
        sched["why"] = fleet_schedule.blocked()
        sched["running"] = fleet_schedule.holder("run.lock") is not None
    for job in fleet_schedule.JOBS:
        if job == "keep-warm" and not fleet_schedule.wanted(job):
            continue
        rec = (fleet_schedule.read(job + ".json") if os.path.isdir(d) else {}) or {}
        every = fleet_schedule.interval(job)
        last = fleet_schedule.timestamp(rec.get("startedAt"))
        skip = None
        if job == "pr-poll" and not fleet_schedule.poll_is_set_up():
            skip = "no watch.json: nothing to poll"
        nxt = max(now, last + every) if last else now
        up = sched["running"] and not sched["why"] and not skip
        sched["jobs"].append({"job": job, "command": "fleet " + " ".join(fleet_schedule.JOBS[job]), "everySec": every,
                              "lastStart": iso(last), "result": rec.get("result"), "fails": int(rec.get("fails") or 0),
                              "nextRun": iso(nxt) if up else None, "runsBefore": _runs(nxt, every, until) if up else 0,
                              "skip": skip})
    probes = {"targets": [], "why": None}
    try:
        import fleet_probe
        tg, nk, rs = fleet_probe.targets(), fleet_probe.nuked(), fleet_probe.rows()
    except (ValueError, OSError) as e:
        probes["why"] = str(e)
        tg = []
    for x in tg:
        name = x.get("target")
        mine = [r for r in rs if r.get("target") == name]
        every = int(x.get("everySec") or fleet_probe.DEFAULT_EVERY)
        last = max([fleet_probe.to_epoch(r.get("startedAt")) or 0 for r in mine] or [0])
        busy = any(r.get("status") in ("queued", "running") for r in mine)
        nuked = fleet_probe.is_nuked(name, nk)
        nxt = None if nuked or busy else max(now, last + every)
        probes["targets"].append({"target": name, "everySec": every, "lastStart": iso(last),
                                  "state": "nuked" if nuked else "running" if busy else "waiting",
                                  "nextDue": iso(nxt), "dueBefore": bool(nxt is not None and nxt <= until)})
    return {"schedule": sched, "probes": probes}


def section_tokens(now):
    import fleet_burn
    try:
        d = fleet_burn.report(now)
    except Exception as e:  # a damaged transcript must never sink the whole report
        return {"why": "fleet burn could not read usage: %s" % e, "rows": []}

    def pick(r, kind):
        return {"name": r["name"], "kind": kind, "cli": r.get("cli"), "state": r.get("state"), "h1": r.get("h1"),
                "h24": r.get("h24"), "why": r.get("why")}
    return {"why": None, "rows": [pick(r, "lane") for r in d.get("lanes", [])] +
            [pick(r, "desk") for r in d.get("desks", [])]}


def section_agents(now, until):
    try:
        import fleet_overnight_agents
    except ImportError:
        return {"available": False, "why": WHY_NO_AGENTS, "agents": []}
    try:
        aware = lambda t: dt.datetime.fromtimestamp(t).astimezone()  # noqa: E731  (its contract: aware datetimes)
        got = fleet_overnight_agents.list_agents(aware(now), aware(until))
    except Exception as e:
        return {"available": False, "why": "list_agents failed: %s" % e, "agents": []}
    keys = ("label", "source", "schedule", "next_fire", "last_exit", "state")
    rows = [{k: a.get(k) for k in keys} for a in got or [] if isinstance(a, dict)]
    return {"available": True, "why": None, "agents": rows}


def report(now, until):
    roster = {n: e for n, e in mesh.load_roster().items() if isinstance(e, dict)}
    facts = tick_facts()
    import fleet_night
    try:
        night_ds = fleet_night.night_desks()[0]
    except ValueError:
        night_ds = []
    desks, desks_src = section_desks(roster, facts, night_ds)
    return {"at": iso(now), "until": iso(until), "untilLocal": local(until), "tick": facts is not None,
            "desks": desks, "desksSource": desks_src, "night": section_night(facts),
            "lanes": section_lanes(roster, facts), "table": section_table(now, until),
            "timers": section_timers(now, until), "tokens": section_tokens(now), "agents": section_agents(now, until)}


# ---------------------------------------------------------------- text

def _tok(d):
    if d is None:
        return "unknown"
    n = sum(d.get(k) or 0 for k in KINDS if k != "cacheRead")
    return "%.1fM" % (n / 1e6) if n >= 1e6 else "%.1fk" % (n / 1e3) if n >= 1e3 else str(n)


def _clock(s):
    t = _epoch(s)
    return local(t) if t else "-"


def show(d):
    out = ["fleet overnight: now %s, until %s (%s)" % (d["at"], d["until"], d["untilLocal"])]
    if not d["tick"]:
        out.append("WARN could not read fleet tick --json: lane and desk liveness unknown")
    out.append("")
    out.append("desks (%s):" % d["desksSource"])
    for r in d["desks"]:
        extra = " by %s" % r["offBy"] if r["offBy"] else ""
        out.append("  %-8s %-12s idle_park %-4s%s%s" % (r["name"], r["state"] + extra, r["idlePark"],
                                                       "  night desk" if r["nightDesk"] else "",
                                                       "  tick: %s" % r["action"] if r["action"] not in (None, "keep", "-") else ""))
    n = d["night"]
    out.append("")
    if n["on"]:
        out.append("night mode: on since %s (desks off: %s; lanes parked: %s)" % (
            n["since"], " ".join(n["desksOff"]) or "none", " ".join(n["lanesParked"]) or "none"))
    else:
        out.append("night mode: off")
    w = n["wouldOn"]
    if w:
        out.append("  fleet night on would (%s):" % w["source"])
        out += ["    turn %s off" % x for x in w["desksOff"]] or ["    turn no desk off"]
        out += ["    leave %s: %s" % (x["name"], x["why"]) for x in w["desksKept"]]
        out += ["    park pr-loop lane %s" % x for x in w["lanesParked"]]
        out += ["    keep %s up: %s" % (x["name"], x["why"]) for x in w["lanesKept"]]
        out.append("    turn WATCH, LEARN and LISTEN auto off; every model stays as it is")
    elif n["why"]:
        out.append("  %s" % n["why"])
    out.append("")
    out.append("lanes:" if d["lanes"] else "lanes: none")
    for r in d["lanes"]:
        waits = r["waitsOn"]
        wtxt = ("no goal file" if waits is None else "nothing" if not waits
                else ", ".join("%s on %s" % (q["id"], q["on"]) for q in waits))
        status = r["status"] + ("" if r["paneAlive"] or r["status"] != "live" else ", pane down")
        out.append("  %-24s %-16s goal %-9s tick %-20s waits on %s%s" % (
            r["name"], status, r["goalState"], r["action"] or "-", wtxt, "  (park due)" if r["parkDue"] else ""))
    out.append("")
    t_in = [r for r in d["table"] if r["returns"] in ("now", "before until", "on event")]
    later = len(d["table"]) - len(t_in)
    out.append("table: %d item(s) may return%s" % (len(t_in), ", %d after until" % later if later else ""))
    for r in t_in:
        when = _clock(r["at"]) if r["at"] else r["trigger"]
        out.append("  %-10s %-5s %-8s %-18s %s" % (r["id"][:10], r["kind"], r["owner"] or "-", when, r["title"] or ""))
    s = d["timers"]["schedule"]
    out.append("")
    out.append("timers: schedule %s%s" % ("running" if s["running"] else "not running", ": %s" % s["why"] if s["why"] else ""))
    for j in s["jobs"]:
        if j["skip"]:
            out.append("  %-9s %s" % (j["job"], j["skip"]))
        else:
            out.append("  %-9s every %-6s next %-10s runs before until: %d%s" % (
                j["job"], "%dm" % (j["everySec"] // 60) if j["everySec"] >= 60 else "%ds" % j["everySec"],
                _clock(j["nextRun"]) if j["nextRun"] else "-", j["runsBefore"], "  (%d fail(s))" % j["fails"] if j["fails"] else ""))
    p = d["timers"]["probes"]
    if p["why"]:
        out.append("  probes: %s" % p["why"])
    elif not p["targets"]:
        out.append("  probes: none")
    for x in p["targets"]:
        out.append("  probe %-20s %-8s next %s%s" % (x["target"], x["state"], _clock(x["nextDue"]) if x["nextDue"] else "-",
                                                     "  due before until" if x["dueBefore"] else ""))
    tk = d["tokens"]
    out.append("")
    out.append("tokens (in+cacheWrite+out; last hour / 24 hours):" if not tk["why"] else "tokens: %s" % tk["why"])
    for r in tk["rows"]:
        out.append("  %-24s %-4s %-8s %8s / %-8s%s" % (r["name"], r["kind"], r["state"] or "-", _tok(r["h1"]),
                                                      _tok(r["h24"]), "  (%s)" % r["why"] if r["why"] else ""))
    a = d["agents"]
    out.append("")
    if not a["available"]:
        out.append("box agents: %s" % a["why"])
    else:
        out.append("box agents:" if a["agents"] else "box agents: none")
        for x in a["agents"]:
            out.append("  %-32s %-8s %-20s next %-10s last exit %s" % (
                x["label"], x["source"], x["schedule"] or "-", _clock(x["next_fire"]) if x["next_fire"] else "-",
                "-" if x["last_exit"] is None else x["last_exit"]))
    return "\n".join(out)


def main(argv):
    args, until_arg, as_json = list(argv), None, False
    while args:
        a = args.pop(0)
        if a in ("-h", "--help", "help"):
            sys.stdout.write(__doc__)
            return 0
        if a == "--json":
            as_json = True
        elif a == "--until" and args:
            until_arg = args.pop(0)
        elif a.startswith("--until="):
            until_arg = a.split("=", 1)[1]
        else:
            print("usage: fleet overnight [--until TIME] [--json]   (read-only)", file=sys.stderr)
            return 2
    now = now_epoch()
    try:
        until = parse_until(until_arg, now)
    except UsageError as e:
        print("FAIL %s" % e, file=sys.stderr)
        return 2
    d = report(now, until)
    print(json.dumps(d, indent=1, sort_keys=True) if as_json else show(d))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        sys.exit(0)
