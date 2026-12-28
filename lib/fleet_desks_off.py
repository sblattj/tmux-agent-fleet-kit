"""fleet desks off|on (issue #268): turn one standing desk off until it is turned back on.

  fleet desks off DESK [--why TEXT] [--yes] [--no-compact]   record DESK off, then park it (its session id is kept)
  fleet desks on DESK [--no-proof]                           clear the record and bring DESK back on its own session,
                                                             into its own window and place, then point it at its inbox
  fleet desks off-list [--json]                              the desks that are off now
  python3 lib/fleet_desks_off.py is-off DESK                 exit 0 when DESK is off, 1 when not
  python3 lib/fleet_desks_off.py describe DESK               `off since HH:MM (by X): ...`, exit 1 when not off

DESK is one of ROUTE DECIDE AUTH WATCH LEARN BROWSE LISTEN OUTBOX INBOX (any case). ROUTE and DECIDE are the switchboard
(ROUTE runs the tick, DECIDE is where answers are typed), so turning either off needs --yes, and --yes prints a WARN
line: launches continue and messages to the desk queue (issue #279). Only ROUTE or the human may flip a desk (bin/fleet
role guard). `off` parks with a /compact first; a desk that is not idle for it (typed text in its input box) or whose
compact is not confirmed within FLEET_DESKS_OFF_COMPACT_WAIT seconds (default 120) is parked without the compact, with
a WARN line saying so (issue #279). Any other park refusal leaves the desk on.

While a desk is off: `fleet desks up` (any flags, --resume too) leaves it down with `<D> off (fleet desks off): fleet
desks on <D> brings it back`; `fleet desks status` says `off since HH:MM`; `fleet tick` leaves it out of `WARN desks
down` and sends it no cron or expiry wake (#279); the restore plan skips it; `fleet reopen <D>` and `fleet desks up
--reopen <D>` (#279) refuse it and name `fleet desks on`; `fleet launch` treats an off ROUTE or DECIDE as down on
purpose, not missing, and goes ahead with a WARN (#279); and a message to it is written to its inbox and queued, with
no reopen and no wake (lib/fleet_mesh.py deliver).

State: $FLEET_STATE/desks-off.json {"WATCH": {"since", "by", "why"}}, written before the desk goes down. A missing
file means every desk is on. off and on refuse to change a file that can't be read (part of #505). Every flip appends
{"kind": "desks-off", "at", "by", "desk", "on", "why", "text"} to decisions-log.jsonl. --by NAME (internal: `fleet night`
passes night) sets who the record says turned it off.
"""
import datetime
import json
import os
import subprocess
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DESKS = ("ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE", "LISTEN", "OUTBOX", "INBOX")
SWITCHBOARD = ("ROUTE", "DECIDE")
RUN_TIMEOUT = 600
COMPACT_WAIT = 120  # seconds `off` waits for a desk's /compact before it parks without one (FLEET_DESKS_OFF_COMPACT_WAIT)
# every compact refusal in bin/fleet-lifecycle cmd_park (unreadable transcript, busy input box, compact not confirmed,
# a Claude session id that changed under the lane, #359)
# names the no-compact park; other refusals (no CLI binary, a pr-loop lane) do not, and are never retried
COMPACT_REFUSAL = "--no-compact parks without"
# cmd_park, for an OpenCode desk whose session id is unknown (issue #479)
SESSION_REFUSAL = "the opencode session of %s is unknown, not parked: "
# fleet desks up --resume, for a desk with nothing to resume
NEW_SESSION = "%s has no session to resume; it starts a new one"


def compact_wait():
    try:
        v = int(os.environ.get("FLEET_DESKS_OFF_COMPACT_WAIT") or COMPACT_WAIT)
    except ValueError:
        v = COMPACT_WAIT
    return max(1, min(v, RUN_TIMEOUT - 60))


def _compact_why(out):
    for ln in out.splitlines():
        if COMPACT_REFUSAL in ln:
            return ln.strip()[5:].split(";")[0].strip()[:200] if ln.startswith("FAIL ") else ln.split(";")[0].strip()[:200]
    return "compact refused"


def state_dir():
    s = os.environ.get("FLEET_STATE")
    if s:
        return s
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "fleet")


def path():
    return os.path.join(state_dir(), "desks-off.json")


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read():
    try:
        with open(path()) as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if k in DESKS and isinstance(v, dict)} if isinstance(d, dict) else {}
    except (OSError, ValueError, RecursionError):  # RecursionError: a file nested too deep for json.load
        return {}


def unreadable():
    """Why desks-off.json can't be read, or None. Writing it then would lose every mark in it, a retired desk's too."""
    sys.path.insert(0, HERE)
    import fleet_desks_retired
    try:
        fleet_desks_retired.check()
    except fleet_desks_retired.Unreadable as e:
        return str(e)
    return None


def write(d):
    os.makedirs(state_dir(), exist_ok=True)
    tmp = path() + ".tmp.%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path())


def put_back(d, prior):
    """Undo a flip that failed: D's entry is PRIOR again, or gone. Returns the lines to add when that isn't possible."""
    why = unreadable()
    if why:
        return ["FAIL the record of %s was not put back: %s" % (d, why)]
    cur = read()
    cur.pop(d, None)
    if prior:
        cur[d] = prior
    write(cur)
    return []


def is_off(desk):
    return str(desk or "").upper() in read()


def entry(desk):
    return read().get(str(desk or "").upper())


def clock(iso):
    try:
        t = datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).astimezone()
    except (TypeError, ValueError):
        return "?"
    today = datetime.datetime.now().astimezone().date()
    return t.strftime("%H:%M") if t.date() == today else t.strftime("%m-%d %H:%M")


def retired_text(d):
    sys.path.insert(0, HERE)
    import fleet_desks_retired
    return fleet_desks_retired.describe(d)


def gone(d):
    sys.path.insert(0, HERE)
    import fleet_desks_retired
    return fleet_desks_retired.gone(d)


def describe(d, e):
    if e.get("retired") is True:
        return retired_text(d)
    return "off since %s (by %s%s): fleet desks on %s brings it back" % (
        clock(e.get("since")), e.get("by") or "?", (", " + e["why"]) if e.get("why") else "", d)


def _log(row):
    try:
        with open(os.path.join(state_dir(), "decisions-log.jsonl"), "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def _roster():
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            r = json.load(f)
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError):
        return {}


def _fleet(args, extra_env=None):
    """Run this kit's own bin/fleet (never FLEET_BIN: that is the launch hook tests replace). FLEET_ROLE is cleared:
    the caller already passed the role guard."""
    env = dict(os.environ)
    env["FLEET_ROLE"] = ""
    env["FLEET_STATE"] = state_dir()
    env.update(extra_env or {})
    try:
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet")] + args, env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True, timeout=RUN_TIMEOUT)
        return p.returncode, p.stdout.strip()
    except subprocess.TimeoutExpired:
        return 124, "timed out after %ds" % RUN_TIMEOUT


def _unread(name):
    sys.path.insert(0, HERE)
    try:
        import fleet_mesh
        return int(fleet_mesh.unread_count(name))
    except Exception:
        return 0


def _desk(a):
    d = str(a or "").upper()
    if d not in DESKS:
        raise SystemExit("FAIL unknown desk %s (desks: %s)" % (a, " ".join(DESKS)))
    return d


def off(desk, why=None, yes=False, compact=True, by=None, lose=False):
    """Record desk off, then park it. Returns (rc, lines). lose: a person asked for it, so an OpenCode desk whose session
    id is unknown is parked without it; otherwise it stays up (issue #479)."""
    d = _desk(desk)
    by = by or os.environ.get("FLEET_NAME") or "human"
    why_not = unreadable()
    if why_not:
        return 1, ["FAIL %s" % why_not]
    cur = read()
    if gone(d):
        return 0, ["OK %s" % retired_text(d)]
    if d in cur:
        e = cur[d]
        return 0, ["OK %s already off since %s (by %s): fleet desks on %s brings it back" % (
            d, clock(e.get("since")), e.get("by") or "?", d)]
    if d in SWITCHBOARD and not yes:
        return 1, ["FAIL %s is the switchboard (%s): pass --yes to turn it off anyway" % (
            d, "ROUTE runs the tick and routes every lane" if d == "ROUTE" else "DECIDE is where answers are typed")]
    at = now_iso()
    cur[d] = {"since": at, "by": by, "why": why or None}
    write(cur)  # first, so nothing (desks up, a message, tick) brings it back while it goes down
    lines = []
    if d in SWITCHBOARD:  # issue #279: --yes got past the refusal; say what still works without this desk
        lines.append("WARN %s off by --yes: lane launches continue (the launch guard does not bring %s back) and "
                     "messages to %s queue in its inbox until fleet desks on %s" % (d, d, d, d))
    row = _roster().get(d)
    if isinstance(row, dict) and row.get("status") not in ("parked", "archived"):
        more = ["--lose-session"] if lose else []
        if compact:  # bound the compact, so a busy or slow desk falls back below instead of hitting RUN_TIMEOUT
            rc, out = _fleet(["park", d] + more, {"FLEET_COMPACT_WAIT": str(compact_wait())})
            if rc != 0 and COMPACT_REFUSAL in out:  # issue #279: busy input box, or no compact record in time
                lines += [ln for ln in out.splitlines() if ln.strip() and not ln.startswith("FAIL ")]
                lines.append("WARN %s was not idle for /compact (%s); parking it without the compact" % (
                    d, _compact_why(out)))
                rc, out = _fleet(["park", d, "--no-compact"] + more)
        else:
            rc, out = _fleet(["park", d, "--no-compact"] + more)
        if rc != 0:
            return 1, ["FAIL %s not turned off: fleet park %s failed (rc=%d): %s" % (d, d, rc, out)] + put_back(d, None)
        lines += [ln for ln in out.splitlines() if ln.strip() and ln not in lines]
    elif not isinstance(row, dict):
        lines.append("%s was never launched; it stays down" % d)
    text = "%s off%s" % (d, (": " + why) if why else "")
    _log({"kind": "desks-off", "at": at, "by": by, "desk": d, "on": False, "why": why or None, "text": text})
    lines.append("OK %s off%s: fleet desks on %s brings it back" % (d, (" (%s)" % why) if why else "", d))
    return 0, lines


def on(desk, noproof=False, by=None):
    d = _desk(desk)
    by = by or os.environ.get("FLEET_NAME") or "human"
    why_not = unreadable()
    if why_not:
        return 1, ["FAIL %s" % why_not]
    cur = read()
    if gone(d):
        return 1, ["FAIL %s" % retired_text(d)]
    if d not in cur:
        return 0, ["OK %s is not off: nothing to do" % d]
    prior = cur.pop(d)
    write(cur)  # first: fleet reopen refuses a desk that is off
    lines, how = [], "resumed its session"
    row = _roster().get(d)
    if isinstance(row, dict):
        args = ["reopen", d] + (["--no-proof"] if noproof else [])
        rc, out = _fleet(args, {"FLEET_REOPEN_NO_SPEND_GUARD": "1"})
        if rc != 0 and "only parked, done or stopped lanes reopen" not in out:
            return 1, ["FAIL %s still off: fleet reopen %s failed (rc=%d): %s" % (d, d, rc, out)] + put_back(d, prior)
        lines += [ln for ln in out.splitlines() if ln.strip()]
        if NEW_SESSION % d in out:
            how = "a new session"
    else:
        lines.append("%s was never launched: fleet desks up --only %s starts it" % (d, d))
    n = _unread(d)
    if n and isinstance(row, dict):
        sys.path.insert(0, HERE)
        try:
            import fleet_mesh
            fleet_mesh.deliver("fleet-desks", d, "DESKS-ON: you were off since %s; %d queued message(s) wait in your "
                                                 "inbox: run peer_inbox" % (clock(prior.get("since")), n))
        except Exception as ex:  # a failed pointer never undoes the on
            lines.append("WARN could not point %s at its inbox: %s" % (d, ex))
    at = now_iso()
    _log({"kind": "desks-off", "at": at, "by": by, "desk": d, "on": True, "why": None, "text": "%s on" % d})
    lines.append("OK %s on (%s); %d queued message(s) in its inbox" % (d, how, n))
    return 0, lines


def main(argv):
    args = list(argv)
    if not args or args[0] in ("-h", "--help", "help"):
        sys.stdout.write(__doc__)
        return 0
    cmd = args.pop(0)
    if cmd == "is-off":
        return 0 if args and is_off(args[0]) else 1
    if cmd == "describe":  # one desk's status text for `fleet desks status`; exit 1 when it is not off
        e = entry(args[0]) if args else None
        if not e:
            return 1
        print(describe(args[0].upper(), e))
        return 0
    if cmd in ("off-list", "ls"):
        why = unreadable()
        if why and "--json" in args:
            print("FAIL %s" % why, file=sys.stderr)
            return 1
        if why:
            import fleet_desks_retired  # unreadable() put this directory on the path
            print(fleet_desks_retired.warning(why))
            return 0
        cur = read()
        if "--json" in args:
            print(json.dumps(cur, indent=1, sort_keys=True))
        else:
            for d in DESKS:
                if d in cur:
                    print("%-7s %s" % (d, describe(d, cur[d])))
            if not cur:
                print("no desk is off")
        return 0
    desk, why, yes, compact, noproof, by = None, None, False, True, False, None
    while args:
        a = args.pop(0)
        if a == "--why" and args:
            why = args.pop(0)
        elif a == "--by" and args:
            by = args.pop(0)
        elif a == "--yes":
            yes = True
        elif a == "--no-compact":
            compact = False
        elif a == "--no-proof":
            noproof = True
        elif a.startswith("-"):
            print("FAIL unknown flag %s" % a)
            return 2
        elif desk is None:
            desk = a
        else:
            print("FAIL one desk at a time")
            return 2
    if not desk:
        print("usage: fleet desks off DESK [--why TEXT] [--yes] [--no-compact] | fleet desks on DESK [--no-proof]")
        return 2
    try:
        if cmd == "off":
            rc, lines = off(desk, why=why, yes=yes, compact=compact, by=by, lose=True)
        elif cmd == "on":
            rc, lines = on(desk, noproof=noproof, by=by)
        else:
            print("FAIL unknown command %s (off, on, off-list, is-off)" % cmd)
            return 2
    except SystemExit as e:
        print(e)
        return 1
    for ln in lines:
        print(ln)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
