"""fleet night on|off|status (issue #269): a night mode that saves cost without touching any model.

  fleet night on [--desks D,D] [--dry-run] [--no-compact]   turn the night desks off (fleet desks off, #268), park every
                                                            idle pr-loop lane, and turn WATCH, LEARN and LISTEN auto off
  fleet night off [--no-proof]                              bring back exactly what `on` took down, each on its own
                                                            session, and put auto back as it was
  fleet night status [--json]                               read-only, any role
  python3 lib/fleet_night.py ls-line                        the `night mode: on (...)` footer of fleet ls

The night desks: --desks, else roles.toml night_desks, else OUTBOX (issue #587; 0.x: WATCH LEARN LISTEN OUTBOX). ROUTE, DECIDE and AUTH are
never night desks (ROUTE runs the tick, DECIDE is where answers are typed, AUTH answers sign-ins at any hour); naming
one refuses the whole run before anything changes. Only a desk that is live goes off: one already down (off by hand,
idle-parked, never launched) is left alone, so `off` leaves it down too.

A pr-loop lane (a loop in $FLEET_STATE/pr-loops.json that is not done) is idle when its pane is live, nothing in its
inbox is unread under an hour old, no background command runs in its session (#390), and it has been quiet for roles.toml night_lane_idle (default 15m). It is parked
with `fleet park NAME --night` (past the pr-loop park guard; roster nightParked: true). A busy one stays up and the
run says why. While night mode is on, a message to a night-parked lane is written to its inbox and held, with no
reopen (lib/fleet_mesh.py hold_reason); a message to a night desk is held the same way (it is off).

Every model stays as it is: night mode never writes a model, and every reopen resolves the lane's model as before.

`off` turns each desk back on only while its desks-off record still says night (a desk someone turned back on, or
off again by hand, is left alone), reopens each lane that is still parked with its nightParked stamp (and points it
at any message held overnight with one NIGHT-OFF line), and writes
back each auto entry night mode still owns (by night). State: $FLEET_STATE/night.json {"on", "since", "by", "desks",
"lanes", "autoPrior", "offAt"}. Every flip appends {"kind": "night", ...} to decisions-log.jsonl.
"""
import datetime
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import fleet_auto  # noqa: E402
import fleet_desks_off  # noqa: E402
import fleet_roles  # noqa: E402

DEFAULT_DESKS = tuple(fleet_roles.KIT_NIGHT_DESKS)  # issue #587: one list, in fleet_roles
NEVER = {"ROUTE": "ROUTE runs the tick", "DECIDE": "DECIDE is where answers are typed",
         "AUTH": "AUTH answers sign-ins at any hour"}
DEFAULT_LANE_IDLE = "15m"
BY = "night"
RUN_TIMEOUT = 600


def state_dir():
    return fleet_desks_off.state_dir()


def path():
    return os.path.join(state_dir(), "night.json")


def read():
    try:
        with open(path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write(d):
    os.makedirs(state_dir(), exist_ok=True)
    tmp = path() + ".tmp.%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path())


def is_on():
    return read().get("on") is True


def now_epoch():
    try:
        return float(os.environ.get("FLEET_NOW") or 0) or datetime.datetime.now().timestamp()
    except ValueError:
        return datetime.datetime.now().timestamp()


def _log(row):
    fleet_desks_off._log(row)


def _roster():
    return fleet_desks_off._roster()


def _in_use(desk):
    """A retired DESK this fleet still runs: no retired record yet and a roster row (lib/fleet_desks_retired.gone)."""
    try:
        import fleet_desks_retired
        return not fleet_desks_retired.gone(desk)
    except Exception:  # a damaged desks-off.json: nothing starts the old desks, so none is in use
        return False


def night_desks(flag=None):
    """(desks, source). Raises ValueError for a desk that is unknown or one of ROUTE, DECIDE, AUTH."""
    if flag:
        ds, src = [x.strip().upper() for x in flag.split(",") if x.strip()], "--desks"
    else:
        v, s = fleet_roles.resolve("night_desks")
        if s == "file":  # #587: the line as written, so [] (a line the update emptied of retired desks) is none
            ds, src = [str(x).upper() for x in v or []], "roles.toml night_desks"
        else:  # plus a retired desk still in use on a fleet the update has not moved yet, as the 0.x default had it
            ds, src = list(DEFAULT_DESKS) + [d for d in fleet_roles.RETIRED_DESKS if _in_use(d)], "kit"
    for d in ds:
        if d in NEVER:
            raise ValueError("%s is never a night desk (%s)" % (d, NEVER[d]))
        if d not in fleet_desks_off.DESKS:
            raise ValueError("unknown desk %s (night desks: %s)" % (d, " ".join(x for x in fleet_desks_off.DESKS if x not in NEVER and x not in fleet_roles.RETIRED_DESKS)))
    return ds, src


def lane_idle_secs():
    v, _ = fleet_roles.resolve("night_lane_idle")
    return fleet_roles.duration_secs(v or DEFAULT_LANE_IDLE) or fleet_roles.duration_secs(DEFAULT_LANE_IDLE)


def _loop_lanes():
    """{lane: [loop keys]} for every pr-loop that is not done."""
    try:
        with open(os.path.join(state_dir(), "pr-loops.json")) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for k, e in sorted(((d or {}).get("loops") or {}).items()):
        if isinstance(e, dict) and e.get("lane") and e.get("state") != "done" and e["lane"] != "WATCH":  # #355
            out.setdefault(e["lane"], []).append(k)
    return out


def _tick_facts():
    """{name: facts} from `fleet tick --json --no-hooks` (FLEET_NOW passes through), None when it fails."""
    env = dict(os.environ, FLEET_STATE=state_dir(), FLEET_TICK_NO_UNREAD="1")
    try:
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet-lifecycle"), "tick", "--json", "--no-hooks"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=120)
        fs = json.loads(p.stdout) if p.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    if not isinstance(fs, list):
        return None
    return {f["name"]: f for f in fs if isinstance(f, dict) and f.get("name")}


def _age(secs):
    secs = int(max(0, secs))
    return "%dm" % (secs // 60) if secs < 7200 else "%dh" % (secs // 3600)


def plan(flag_desks=None):
    """(desks to turn off, [(desk, why kept)], lanes to park, [(lane, why kept)], desks source)."""
    ds, src = night_desks(flag_desks)
    roster = _roster()
    off = fleet_desks_off.read()
    facts = _tick_facts()
    if facts is None:
        raise ValueError("could not read fleet tick --json (lane facts)")
    take, keep = [], []
    for d in ds:
        f = facts.get(d) or {}
        if d in off:
            keep.append((d, "already off (by %s)" % (off[d].get("by") or "?")))
        elif d not in roster:
            keep.append((d, "never launched"))
        elif not f.get("paneAlive"):
            keep.append((d, "already down (%s)" % (f.get("status") or "?")))
        else:
            take.append(d)
    idle = lane_idle_secs()
    now = now_epoch()
    lanes, busy = [], []
    for lane, keys in sorted(_loop_lanes().items()):
        f = facts.get(lane)
        if not f or lane not in roster:
            continue
        if f.get("status") != "live" or not f.get("paneAlive"):
            continue
        if f.get("unreadYoung"):
            busy.append((lane, "%d unread message(s) under an hour old" % f["unreadYoung"]))
        elif f.get("bgShell"):  # issue #390: a park would kill it
            busy.append((lane, "a background command still runs in its session"))
        elif f.get("toolsWait"):  # issue #1163: a parked lane is not where its tool is brought
            busy.append((lane, "it asked for a tool nobody has answered" if f["toolsWait"] == "ask" else "a tool is on its way to it"))
        elif f.get("lastActive") and now - f["lastActive"] < idle:
            busy.append((lane, "active %s ago (night_lane_idle %s)" % (_age(now - f["lastActive"]), _age(idle))))
        else:
            lanes.append(lane)
    return take, keep, lanes, busy, src


def _fleet(args, extra_env=None):
    return fleet_desks_off._fleet(args, extra_env)


def cmd_on(flag_desks=None, dry=False, compact=True):
    cur = read()
    if cur.get("on") is True:
        return 0, ["OK night mode already on since %s: fleet night off brings it all back" %
                   fleet_desks_off.clock(cur.get("since"))]
    try:
        take, keep, lanes, busy, src = plan(flag_desks)
    except ValueError as e:
        return 1, ["FAIL %s; night mode not turned on" % e]
    lines = ["night desks (%s): %s" % (src, " ".join(take) or "none live")]
    lines += ["%s stays as it is: %s" % (d, why) for d, why in keep]
    lines += ["%s stays up: %s" % (n, why) for n, why in busy]
    if dry:
        lines += ["would turn %s off (fleet desks off)" % d for d in take]
        lines += ["would park pr-loop lane %s (fleet park %s --night)" % (n, n) for n in lanes]
        lines.append("would turn WATCH, LEARN and LISTEN auto off; every model stays as it is")
        return 0, lines
    at = fleet_desks_off.now_iso()
    by = os.environ.get("FLEET_NAME") or "human"
    rec = {"on": True, "since": at, "by": by, "desks": [], "lanes": [],
           "autoPrior": {d: fleet_auto.entry(d) for d in fleet_auto.DESKS}}
    write(rec)  # first: the mesh holds messages to a night-parked lane only while this says on
    rc = 0
    for d in take:
        r, out = fleet_desks_off.off(d, why="night mode", compact=compact, by=BY)
        if r == 0:
            rec["desks"].append(d)
            write(rec)
            lines.append("%s off" % d)
        else:
            rc = 1
            unknown = fleet_desks_off.SESSION_REFUSAL % d  # issue #479: night never loses a session by itself
            why = [ln.split(unknown, 1)[1] for ln in "\n".join(out).splitlines() if unknown in ln]
            lines += ["WARN %s stays up, its OpenCode session id is unknown: %s" % (d, why[0])] if why else out
    for n in lanes:
        r, out = _fleet(["park", n, "--night"] + ([] if compact else ["--no-compact"]))
        if r == 0:
            rec["lanes"].append(n)
            write(rec)
            lines.append("%s parked for the night (pr-loop lane, idle)" % n)
        else:
            rc = 1
            lines.append("WARN could not park %s (rc=%d): %s" % (n, r, out))
    for st in fleet_auto.set_auto("all", False, by=BY, why="night mode"):
        lines.append("%s %s" % (st["desk"].upper(), st["text"]))
    lines.append("every model stays as it is")
    _log({"kind": "night", "at": at, "by": by, "on": True, "desks": rec["desks"], "lanes": rec["lanes"],
          "text": "night mode on: desks off %s; lanes parked %s" % (" ".join(rec["desks"]) or "none",
                                                                     " ".join(rec["lanes"]) or "none")})
    lines.append("%s night mode on: fleet night off brings it all back" % ("OK" if rc == 0 else "WARN"))
    return rc, lines


def cmd_off(noproof=False):
    cur = read()
    if cur.get("on") is not True:
        return 0, ["OK night mode is not on: nothing to do"]
    why = fleet_desks_off.unreadable() if cur.get("desks") else None
    if why:  # part of issue #505: going on would forget which desks night mode turned off
        return 1, ["FAIL night mode stays on: %s" % why]
    by = os.environ.get("FLEET_NAME") or "human"
    lines, rc, back, left = [], 0, [], []
    off = fleet_desks_off.read()
    for d in cur.get("desks") or []:
        e = off.get(d)
        if not e:
            lines.append("%s left as it is (someone turned it back on)" % d)
            continue
        if e.get("by") != BY:
            lines.append("%s left off (turned off again by %s)" % (d, e.get("by") or "?"))
            continue
        r, out = fleet_desks_off.on(d, noproof=noproof, by=BY)
        lines += out
        (back if r == 0 else left).append(d)
        rc = rc or r
    roster = _roster()
    for n in cur.get("lanes") or []:
        e = roster.get(n) or {}
        if e.get("status") != "parked" or e.get("nightParked") is not True:
            lines.append("%s left as it is (%s)" % (n, e.get("status") or "gone"))
            continue
        r, out = _fleet(["reopen", n] + (["--no-proof"] if noproof else []), {"FLEET_REOPEN_NO_SPEND_GUARD": "1"})
        if r == 0:
            back.append(n)
            q = fleet_desks_off._unread(n)
            if q:
                try:
                    import fleet_mesh
                    fleet_mesh.deliver("fleet-night", n, "NIGHT-OFF: night mode is over; %d message(s) held overnight "
                                                         "wait in your inbox: run peer_inbox" % q)
                except Exception as ex:  # a failed pointer never undoes the reopen
                    lines.append("WARN could not point %s at its inbox: %s" % (n, ex))
            lines.append("%s reopened on its own session; %d queued message(s) in its inbox" % (n, q))
        else:
            rc = 1
            left.append(n)
            lines.append("WARN could not reopen %s (rc=%d): %s" % (n, r, out))
    prior = cur.get("autoPrior") or {}
    for desk in fleet_auto.DESKS:
        e = fleet_auto.entry(desk)
        if isinstance(e, dict) and e.get("by") == BY and e.get("on") is False:
            st = fleet_auto.restore_entry(desk, prior.get(desk), by=BY, why="night mode off")
            lines.append("%s %s (restored)" % (desk.upper(), st["text"]))
        else:
            lines.append("%s %s (kept: changed while night mode was on)" % (desk.upper(), fleet_auto.state(desk)["text"]))
    at = fleet_desks_off.now_iso()
    cur.update({"on": False, "offAt": at, "offBy": by, "left": left})
    write(cur)
    _log({"kind": "night", "at": at, "by": by, "on": False, "back": back, "left": left,
          "text": "night mode off: back %s%s" % (" ".join(back) or "none",
                                                  ("; still down " + " ".join(left)) if left else "")})
    lines.append("%s night mode off%s" % ("OK" if rc == 0 else "WARN",
                                          "" if rc == 0 else ": still down %s" % " ".join(left)))
    return rc, lines


def status_json():
    cur = read()
    return {"on": cur.get("on") is True, "since": cur.get("since"), "by": cur.get("by"),
            "desks": cur.get("desks") or [], "lanes": cur.get("lanes") or [], "offAt": cur.get("offAt")}


def ls_line():
    st = status_json()
    if not st["on"]:
        return ""
    return "night mode: on since %s (desks off: %s; lanes parked: %s): fleet night off brings them back" % (
        fleet_desks_off.clock(st["since"]), " ".join(st["desks"]) or "none", " ".join(st["lanes"]) or "none")


def main(argv):
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__)
        return 0
    cmd = args.pop(0)
    if cmd == "ls-line":
        ln = ls_line()
        if ln:
            print(ln)
        return 0
    if cmd == "status":
        st = status_json()
        if "--json" in args:
            print(json.dumps(st, indent=1, sort_keys=True))
        else:
            print(ls_line() or "night mode: off")
        return 0
    flag_desks, dry, compact, noproof = None, False, True, False
    while args:
        a = args.pop(0)
        if a == "--desks" and args:
            flag_desks = args.pop(0)
        elif a == "--dry-run":
            dry = True
        elif a == "--no-compact":
            compact = False
        elif a == "--no-proof":
            noproof = True
        else:
            print("FAIL unknown argument %s" % a)
            return 2
    if cmd == "on":
        rc, lines = cmd_on(flag_desks, dry=dry, compact=compact)
    elif cmd == "off":
        rc, lines = cmd_off(noproof=noproof)
    else:
        print("FAIL unknown command %s (on, off, status)" % cmd)
        return 2
    for ln in lines:
        print(ln)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
