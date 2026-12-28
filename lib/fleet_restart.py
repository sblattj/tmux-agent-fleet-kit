#!/usr/bin/env python3
"""fleet prepare-restart, and fleet restore on the record it writes (issue #1053). It never restarts the computer.

  fleet prepare-restart [--wait 15m] [--cut NAME[,NAME...]] [--reason TEXT] [--until TIME] [--dry-run]
      for a restart of the computer, or a shutdown for the night or longer: nothing it writes runs out. It
      pauses the fleet (fleet pause), waits up to --wait for running work to end, writes a handoff for each lane and desk
      that runs, writes down what runs, stops the workers, then the desks, then the schedule and the relay agent, and says
      what to do next. Work that still runs after the wait is NOT SAFE: exit 3, nothing is stopped, the fleet stays paused.
      --cut names what may be cut all the same, by the name the LEFT lines show. A lane that can't come back by itself (a
      desktop lane, one with no session id) counts as work left too. A send of OUTBOX is never cut: it ends by itself.
      Nor is a hand press OUTBOX began: it closes that with hand-sent or hand-cancel.
      Run it again after an interruption: it goes on with what is not stopped yet.
      Run by a lane (ROUTE), it goes on by itself in the background, with a log, and stops that lane last.
  fleet restore [--dry-run] [--without NAME[,NAME...]] [--no-proof] | fleet restore --drop-record
      with a record open: starts exactly the lanes and desks that ran, each on its own session. Parked and stopped lanes
      stay down. Then it compares the fleet with the record. Equal: the record is closed, the pause ends, held messages go
      out, and a lane whose work was cut hears what was cut. Not equal: exit 1, it names each difference, record and pause
      stay, and running it again is safe. --without gives up on a lane; --drop-record gives up on the record (it is kept
      next to its place, the fleet stays paused).

The record is $FLEET_STATE/restart/record.json. It is whole before the first lane is stopped, so whatever dies later,
restore knows the full list. A closed one is kept as restart/done-<time>.json.

Python 3.8+ stdlib only.
"""
import argparse
import contextlib
import fcntl
import glob
import json
import os
import signal
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_goal_owner  # noqa: E402
import fleet_launch_tools  # noqa: E402
import fleet_pause as fp  # noqa: E402
import fleet_rows  # noqa: E402

DESKS = ("DECIDE", "AUTH", "OUTBOX", "INBOX", "WATCH", "LEARN", "BROWSE", "LISTEN", "ROUTE")  # the order they stop in
NEVER_CUT = {"send": "a send ends by itself within minutes and must be recorded",
             "hand-press": "OUTBOX must say whether it pressed Send, or the text could go out twice"}
CUT = {  # kind of work -> what the lane hears after the restore
    "turn": "your turn was cut in the middle: check what it had done before you go on",
    "background": "your background command was ended: run it again if you still need it",
    "publish": "a push or publish of yours was cut: check on the server whether it landed before you push again",
    "typed": "text in your input box that was not sent is gone",
    "dialog": "a question or permission prompt was open and got no answer",
    "test-slot": "your kit test run was cut: run it again",
    "test-queue": "your place in the kit test queue is gone: run the same command again",
    "lock": "your kit test lock is gone: take it again",
    "side": "your side run was cut: start it again if you still need it",
    "browser-job": "your browser job was cut: ask for it again if you still need it",
    "sign-in": "a sign-in for you was cut: ask for it again if you still need it",
    "monitor": "your Monitors ended with your session: start them again",
    "unknown": "it could not be told whether a turn of yours was running: check what you were doing before you go on",
    "release-gate": "your release gate was cut: run it again",
    "goal-rearm": "your goal was being typed back and may not run: say so to ROUTE if it does not",
}
TIDIED = (("live", "parked"), ("live", "done"), ("parked", "done"))  # fleet cleanup may say so of a lane that is down
LEFT_OUT = ("no-return",)  # cut on purpose, and not expected back


def restart_dir():
    return os.path.join(fp.state_dir(), "restart")


def log_path():
    return os.path.join(fp.state_dir(), "log", "prepare-restart.log")


def fleet(*args, **kw):
    """Run bin/fleet; its output goes where ours goes. Returns the exit code."""
    sys.stdout.flush()
    env = dict(os.environ, FLEET_STATE=fp.state_dir(), **kw)
    return subprocess.call([os.path.join(fp.ROOT, "bin", "fleet")] + list(args), stdin=subprocess.DEVNULL, env=env)


def lifecycle(*args, **kw):
    sys.stdout.flush()
    env = dict(os.environ, FLEET_STATE=fp.state_dir(), FLEET_ROLE="", **kw)
    return subprocess.call([os.path.join(fp.ROOT, "bin", "fleet-lifecycle")] + list(args), stdin=subprocess.DEVNULL, env=env)


class Damaged(Exception):
    pass


def read_record():
    """The open record, or None. Raises Damaged when there is one that can't be read."""
    p = fp.record_path()
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not isinstance(d.get("lanes"), list) \
                or not all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in d["lanes"]):
            raise ValueError("expected an object with id and lanes")
        return d
    except FileNotFoundError:
        if not os.path.lexists(p):
            return None
        raise Damaged("%s is a dangling link" % p)
    except (OSError, ValueError, RecursionError) as e:
        raise Damaged("%s can't be read: %s" % (p, " ".join(str(e).split())[:200]))


@contextlib.contextmanager
def only_one(restoring=False):
    os.makedirs(restart_dir(), exist_ok=True)
    with open(os.path.join(restart_dir(), ".lock"), "a+") as f:
        end = time.monotonic() + (fp._float("FLEET_RESTORE_WAIT", 1800.0) if restoring else 0)
        said, unnamed = False, None  # a holder writes its name just after it takes the lock, and clears it just before it lets go
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                f.seek(0)
                other = f.read().strip() or "fleet prepare-restart, fleet restore, fleet restart --all, fleet pause or fleet resume"
                unnamed = None if other.startswith("fleet restore") else unnamed or time.monotonic() + 2
                if not restoring or time.monotonic() >= (unnamed or end):
                    raise SystemExit("FAIL another run is at work: %s" % other)
            if other.startswith("fleet restore") and not said:  # the start at sign-in and a person, both in the morning
                said = True
                print("another run is at work: %s. Waiting for it." % other, flush=True)
            time.sleep(0.2)
        log = os.environ.pop("FLEET_RESTART_LOG", None)  # this run's own: what it starts must not inherit it
        f.truncate(0)
        f.write("%s (pid %d%s)\n" % ("fleet restore" if restoring else "a run that stops, holds or frees the fleet", os.getpid(),
                                     ", log %s" % log if log else ""))
        f.flush()
        try:
            yield
        finally:
            f.truncate(0)


def boot_id():
    try:  # a container keeps its host's boot id over a restart, so the start of its first process counts too
        with open("/proc/sys/kernel/random/boot_id") as f, open("/proc/1/stat") as g:
            return "%s/%s" % (f.read().strip(), g.read().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError):
        pass
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return fp._lines(["sysctl", "-n", "kern.bootsessionuuid"], timeout=10).strip()  # kern.boottime moves with the clock
    return ""


# ---------------------------------------------------------------- what the fleet is

def _panes(mesh):
    """pane id -> (window index, window name, layout). Empty with no tmux server. A window linked into another session
    has another index there: the fleet session's row wins."""
    out, text = {}, ""
    session = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        text = fp._lines(mesh._tmux_argv("list-panes", "-a", "-F", "#{session_name}\t#{pane_id}\t#{window_index}\t#{window_layout}\t#{window_name}"),
                         timeout=15)
    for ln in sorted(fleet_rows.split(text), key=lambda ln: ln.split("\t", 1)[0] == session):
        a = ln.split("\t", 4)[1:]
        if len(a) == 4 and a[1].isdigit():
            out[a[0]] = (int(a[1]), a[3], a[2])
    return out


def _talked(f):
    """Has this lane a conversation a resume can load? A Claude lane that never took a turn starts anew."""
    if f.get("cli") != "claude":
        return True
    home = os.environ.get("FLEET_CLAUDE_HOME") or os.path.join(os.path.expanduser("~"), ".claude")
    return bool(f.get("session_id") and glob.glob(os.path.join(glob.escape(home), "projects", "*", "%s.jsonl" % f["session_id"])))


def snapshot():
    """name -> what a restore has to bring back, for every lane in the roster. The record is made of these, and a restore
    is compared through the same function."""
    import fleet_mesh as mesh
    roster, panes, out = mesh.load_roster(), _panes(mesh), {}
    wait = os.path.join(fp.state_dir(), "goal-wait")
    for f in fp._facts():
        n = f["name"]
        win = panes.get(f.get("pane")) if f.get("paneAlive") else None
        out[n] = {"name": n, "role": f.get("role") or "worker", "cli": f.get("cli"), "session_id": f.get("session_id"),
                  "status": f.get("status") or "live", "live": bool(f.get("paneAlive")), "goalState": f.get("goalState"),
                  "goalWait": any(os.path.exists(os.path.join(wait, x % n)) for x in ("%s.json", ".%s.owed")),
                  "index": win[0] if win else None, "window": win[1] if win else None, "unread": f.get("unread") or 0,
                  "layout": win[2] if win else None, "inboxLines": len(mesh._read_lines(mesh._inbox_path(n))), "talked": _talked(f),
                  "dir": (roster.get(n) or {}).get("dir") or ""}
    return out


def is_desk(x):
    return x["name"] in DESKS and x["role"] != "worker"


def why_no_return(entry, session_id):
    """Why this lane does not come back once it is down, or None."""
    if "desktop" in str(entry.get("needs") or "").split(","):
        return "is a desktop lane: once stopped it does not come back"
    return None if session_id else "has no session id yet: its conversation can't be resumed"


def no_return():
    """Lanes that run now and that no restore can bring back by itself, as work left."""
    import fleet_mesh as mesh
    out, roster = [], mesh.load_roster()
    for f in fp._facts():
        if not f.get("paneAlive"):
            continue
        n, e = f["name"], roster.get(f["name"]) or {}
        why = why_no_return(e, f.get("session_id"))
        if e.get("transport") != "acp" and not f.get("pane") and "desktop" not in (why or ""):
            why = "runs with no pane, so the kit can't stop it: end it where it was started"
        if not why:
            continue
        out.append(fp.item("no-return", n, "%s %s" % (n, why)))
    return out


# ---------------------------------------------------------------- prepare-restart

def names(text):
    return [x.strip() for x in str(text or "").split(",") if x.strip()]


def may_cut(i, cut):
    return i["name"] in cut and i["kind"] not in NEVER_CUT


def print_items(items, cut):
    for i in items:
        word = "note" if not i["block"] else "CUT " if may_cut(i, cut) else "LEFT"
        print("  %s %s: %s%s" % (word, i["kind"], i["what"],
                                 "  [--cut %s]" % i["name"] if word == "LEFT" and i["kind"] not in NEVER_CUT else ""))


def stop_order(lanes, me):
    """Workers in window order, then the desks, ROUTE last; whoever runs this comes after all."""
    def key(x):
        return (x["name"] == me, DESKS.index(x["name"]) + 1 if is_desk(x) else 0, x.get("index") or 0, x["name"])
    return sorted((x for x in lanes if x.get("live") and not x.get("stopped")), key=key)


def write_record(rec):
    fp._write_json(fp.record_path(), rec)


class HandoffError(RuntimeError):
    pass


def make_record(me, items, cut):
    pause = fp.read() or {}
    snap = snapshot()
    print("== handoffs")
    for x in stop_order(snap.values(), me):
        rc = lifecycle("handoff", x["name"])
        x["handoff"] = rc == 0
        if rc:
            raise HandoffError("could not save the handoff for %s" % x["name"])
    d = fp.read() or {}
    rec = {"id": uuid.uuid4().hex[:12], "at": fp.stamp(), "by": fp.who(), "caller": me, "pausedSince": d.get("since"),
           "bootId": boot_id(), "cut": [], "lanes": sorted(snap.values(), key=lambda x: x["name"])}
    add_cut(rec, items, cut)
    with fp.held_lock():
        current = fp.read() or {}
        if not current.get("since") or any(current.get(k) != pause.get(k) for k in ("id", "since")):
            raise HandoffError("the pause changed during handoff")
        write_record(rec)
    print("OK written down: %d lanes and desks run, %d more are parked or stopped (%s)" % (
        sum(x["live"] for x in rec["lanes"]), sum(not x["live"] for x in rec["lanes"]), fp.record_path()))
    return rec


def add_cut(rec, items, cut):
    """What was cut goes into the record, so the lane hears of it after the restore. Returns whether something was new."""
    new = [i for i in items if (i["block"] and may_cut(i, cut) or i["kind"] == "monitor") and i not in rec["cut"]]
    rec["cut"] += new
    return bool(new)


def _busy(name, me):
    """What runs in one lane right now, looked at again right before it is stopped."""
    import fleet_mesh as mesh
    fs = [f for f in fp._facts() if f.get("paneAlive") and f["name"] == name]
    return fp.lane_items(mesh, fs, me) + fp._pushes(mesh, fs) if fs else []


def _caller_done(me):
    """The lane that runs this gets a moment to end its turn, then it is stopped all the same."""
    end = time.monotonic() + fp._float("FLEET_RESTART_CALLER_WAIT", 60.0)
    while time.monotonic() < end and any(f["name"] == me and f.get("turn") == "open" for f in fp._facts()):
        time.sleep(1)


def end_helpers():
    """The schedule's supervisor and the relay agent write files: they end now, not in the middle of a shutdown. No hold
    is written, so both start again with the restore."""
    import fleet_schedule as sch
    import fleet_side
    pids = {}
    pid = sch.holder("run.lock", verified=True)
    if pid:
        pids[pid] = "the schedule"
    for r in fleet_side.rows():
        if r.get("host") == "relay" and r.get("status") == "running" and fleet_side.pid_alive(r.get("pid")) and fleet_side.whose(r) is not False:
            pids[int(r["pid"])] = "the relay agent"
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)  # the agent holds the signal back while it writes a message down
    end = time.monotonic() + fp._float("FLEET_RESTART_HELPER_WAIT", 20.0)
    while time.monotonic() < end and any(fp._alive(p) for p in pids):
        time.sleep(0.2)
    remaining = [what for pid, what in pids.items() if fp._alive(pid)]
    for pid, what in pids.items():
        print("%s %s %s" % (("WARN", what, "still runs (pid %d)" % pid) if fp._alive(pid) else ("OK stopped", what, "")))
    return remaining


def login_on():
    with contextlib.suppress(Exception):
        import fleet_login_start
        return fleet_login_start.is_on()
    return False


def notify_peers(away, until=None):
    try:
        from fleet_pause_notice import notice
        lines = notice(away, until)
        for line in lines:
            print(line, flush=True)
        return bool(lines)
    except Exception:
        print("WARN could not notify peer fleets. Continuing.", flush=True)
        return False


def stop_all(rec, me, items, cut):
    if add_cut(rec, items, cut):
        write_record(rec)
    if not rec.get("awayNotice") and notify_peers(True, rec.get("until")):
        rec["awayNotice"] = True
        write_record(rec)
    fp.update(phase="stopping")
    print("== stopping")
    die_after, bad = int(fp._float("FLEET_RESTART_DIE_AFTER", 0)), []  # tests: a run that dies halfway
    todo, helpers = stop_order(rec["lanes"], me), False
    now_live = {f["name"] for f in fp._facts() if f.get("paneAlive")}
    for k, x in enumerate(todo):
        n = x["name"]
        if die_after and k == die_after:
            os._exit(9)
        if not helpers and is_desk(x) and (n == "ROUTE" or n == me):
            if end_helpers():  # before ROUTE: stopping ROUTE ends its side runs, including the relay
                print("NOT SAFE: helpers still running. Retry prepare-restart.")
                return fp.NOT_SAFE
            helpers = True
        if n in now_live:
            if n == me:
                _caller_done(me)
            left = [i for i in fp.left(_busy(n, me)) if not may_cut(i, cut)]
            if left:
                print_items(left, cut)
                print("NOT SAFE: %s works again, so it was not stopped, and neither was what comes after it. Run fleet "
                      "prepare-restart again (it goes on from here), name it in --cut, or fleet restore to go back." % n)
                return fp.NOT_SAFE
            if fleet("stop", n, FLEET_ROLE=""):
                print("WARN %s was not stopped" % n)
                bad.append(n)
                continue
        x["stopped"] = fp.stamp()
        write_record(rec)
    if not helpers and end_helpers():
        print("NOT SAFE: helpers still running. Retry prepare-restart.")
        return fp.NOT_SAFE
    still = sorted(f["name"] for f in fp._facts() if f.get("paneAlive"))
    if bad or still:
        print("FAIL still running: %s. Look at it, then run fleet prepare-restart again; fleet restore goes back." % ", ".join(sorted(set(bad + still))))
        return 1
    if not final_check(rec, cut):
        return fp.NOT_SAFE
    fp.update(phase="stopped")
    fp._log("prepare-restart", record=rec["id"])
    ready(rec)
    return 0


def final_check(rec, cut):
    # Work named on a previous pass can still be draining on an idempotent retry.
    named = cut | {i["name"] for i in rec.get("cut", [])}
    left = [i for i in fp.left(fp.scan()) if not may_cut(i, named)]
    if left:
        print_items(left, named)
        print("NOT SAFE: work remains. Retry prepare-restart or run fleet restore.")
    return not left


def ready(rec):
    print("READY: %d lanes and desks are stopped and written down, nothing of the fleet runs." % sum(x["live"] for x in rec["lanes"]))
    print("  1. Restart the computer, or shut it down for as long as you like. This command does neither for you.")
    print("  2. %s" % ("Start it and sign in. The fleet comes back by itself (login-start is on); fleet restore does the same by hand."
                       if login_on() else "Start it, sign in, open a terminal, run: fleet restore"))
    print("  Changed your mind? fleet restore brings the fleet back right away.")


def detach(argv):
    """A lane runs this: go on without it, since it is stopped too."""
    os.makedirs(os.path.dirname(log_path()), exist_ok=True)
    with open(log_path(), "a") as log:
        log.write("---- %s %s\n" % (fp.stamp(), " ".join(["prepare-restart"] + argv)))
        log.flush()
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "prepare-restart"] + argv, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                             env=dict(os.environ, FLEET_RESTART_DETACHED="1", FLEET_RESTART_LOG=log_path(), PYTHONUNBUFFERED="1"))
    print("OK prepare-restart goes on by itself (pid %d), since it stops %s too, last of all. End your turn now." % (p.pid, fp.caller()))
    print("  log: %s" % log_path())
    print("  fleet pause status says where it stands. NOT SAFE in the log means nothing was stopped.")
    return 0


def roles_broken(desktop=True):
    """What to say when roles.toml would keep a running worker or probe from starting again, or None. For a stop of the
    whole fleet, asked before the first lane goes down: it would stay down until someone mends the file. DESKTOP=False leaves out lanes
    that have the desktop: fleet restart --all never stops one."""
    bad = fleet_launch_tools._broken()
    if not bad:
        return None
    import fleet_mesh as mesh
    rows, hit = mesh.load_roster(), {}
    for f in fp._facts():
        row = rows.get(f["name"]) or {}
        role = row.get("role") or "worker"
        if not desktop and "desktop" in str(row.get("needs") or "").split(","):
            continue
        if f.get("paneAlive") and role in bad:
            hit[f["name"]] = bad[role]
    if not hit:
        return None
    why = list(dict.fromkeys(ln for e in hit.values() for ln in str(e).splitlines()))
    return "\n".join(["roles.toml may hide an [mcp_deny] entry, so these lanes would not start again: %s" % ", ".join(sorted(hit))]
                     + ["  " + ln[:300] for ln in why[:5]]
                     + ["  Mend that, check it with fleet roles check, then run this again. One desk can restart as it is: "
                        "fleet desks restart DESK"])


def cmd_prepare(a, argv):
    me, cut = fp.caller(), set(names(a.cut))
    broken = roles_broken()
    if broken:
        print("FAIL nothing was stopped now: %s" % broken, file=sys.stderr)
        return 1
    if a.dry_run:
        rec = read_record()
        items = fp.scan() + no_return()
        rest = [i for i in fp.left(items) if not may_cut(i, cut)]
        print("DRY RUN: nothing is paused, written or stopped")
        print_items(items, cut)
        lanes = rec["lanes"] if rec else snapshot().values()
        for x in stop_order(lanes, me):
            print("  would stop %s (%s, session %s, goal %s)" % (x["name"], x.get("cli"), x.get("session_id") or "none", x.get("goalState")))
        print("NOT SAFE: %d thing(s) still run" % len(rest) if rest else "SAFE: it could stop now")
        return fp.NOT_SAFE if rest else 0
    if me and not os.environ.get("FLEET_RESTART_DETACHED"):
        read_record()  # a damaged one is said here, not in the log
        return detach(argv)
    with only_one():
        rec = read_record()
        d, new = fp.begin(a.reason or "getting ready for a computer restart or shutdown", a.wait)
        print("%s%s" % (fp.describe(d), "" if new else " (it was paused already)"))
        fp.update(runner=None)
        if rec and not stop_order(rec["lanes"], me) and d.get("phase") == "stopped":
            if not final_check(rec, cut):
                return fp.NOT_SAFE
            ready(rec)
            return 0
        if rec:  # a run before this one got as far as the record: what it lists is the truth, some of it is stopped
            live = {f["name"] for f in fp._facts() if f.get("paneAlive")}
            for x in rec["lanes"]:
                if x["live"] and x["name"] in live:
                    x.pop("stopped", None)  # a restore that did not finish had started it again
            write_record(rec)
            print("going on with the record of %s" % rec["at"])
        items = fp.settle(a.wait, tell_lanes=True, say=print, cut=lambda i: may_cut(i, cut), more=no_return)
        if items is None:
            return 1
        print_items(items, cut)
        for n in sorted(cut - {i["name"] for i in items}):
            print("  note --cut %s: nothing of that name runs" % n)
        rest = [i for i in fp.left(items) if not may_cut(i, cut)]
        fp.update(phase="stopping" if rec else "draining" if rest else "paused", lastLook={"at": fp.stamp(), "left": rest})
        if rest:
            print("NOT SAFE: %d thing(s) still run after waiting %ds. Nothing was stopped, and the fleet stays paused." % (len(rest), a.wait))
            print("  Run it again to look again, or fleet %s to go on working. To cut them all the same: fleet prepare-restart --cut %s" % (
                "restore" if rec else "resume", ",".join(sorted({i["name"] for i in rest if i["kind"] not in NEVER_CUT} | cut)) or "NAME"))
            return fp.NOT_SAFE
        broken = roles_broken()  # the wait above can be long
        if broken:
            print("FAIL nothing was stopped now, and the fleet stays paused (fleet %s to go on working): %s" % (
                "restore" if rec else "resume", broken))
            return 1
        if rec is None:
            try:
                rec = make_record(me, items, cut)
            except HandoffError as exc:
                print("FAIL %s. Nothing stopped. Check pause status and retry prepare-restart or run fleet resume." % exc)
                return 1
        if a.until:
            rec["until"] = a.until
        return stop_all(rec, me, items, cut)


# ---------------------------------------------------------------- restore

def expected(rec, without):
    """The lanes that must run after the restore: those that ran, less those that can't or shall not come back."""
    out = set(without) | {i["name"] for i in rec.get("cut") or [] if i.get("kind") in LEFT_OUT}
    return [x for x in rec["lanes"] if x.get("live") and x["name"] not in out]


def goals_owed(rows, names):
    """The lanes of names whose goal must run again. A standing desk never holds one (issue #1125): a row from an older
    kit can still say its goal was active, and the desk comes back without it."""
    return {n for n in names if rows[n].get("goalState") == "active" and not rows[n].get("goalWait")
            and not fleet_goal_owner.holds_no_goal(n, rows[n])}


def compare(rec, snap, without=()):
    """What is not as the record says: one line per difference."""
    want, out = {x["name"] for x in expected(rec, without)}, []
    known = {x["name"] for x in rec["lanes"]}
    for x in rec["lanes"]:
        n, y = x["name"], snap.get(x["name"])
        if y is None:
            out.append("%s is not in the roster any more" % n)
            continue
        if y.get("inboxLines", 0) < x.get("inboxLines", 0):
            out.append("%s has %d inbox lines, it had %d" % (n, y.get("inboxLines", 0), x["inboxLines"]))
        if n not in want:
            if y["live"]:
                out.append("%s runs but was excluded" % n if x["live"] else "%s runs, and it did not run before" % n)
            elif not x["live"] and y["status"] != x["status"] and (x["status"], y["status"]) not in TIDIED:
                out.append("%s is %s, it was %s" % (n, y["status"], x["status"]))
            continue
        if not y["live"]:
            out.append("%s does not run" % n)
            continue
        for k in ("role", "status", "cli") + (("session_id",) if x.get("talked") and x.get("session_id") else ()):
            if y.get(k) != x.get(k):
                out.append("%s: %s is %s, it was %s" % (n, k, y.get(k), x.get(k)))
        if (x.get("talked") and x.get("goalState") == "active" and y.get("goalState") not in ("active", "achieved")
                and not fleet_goal_owner.holds_no_goal(n, x)):
            out.append("%s: its goal is %s, it was active" % (n, y.get("goalState")))
        if x.get("goalWait") and not y.get("goalWait"):
            out.append("%s: its goal waited for an answer, and that note is gone" % n)
    return out + ["%s runs, and the record does not have it" % n for n in sorted(set(snap) - known) if snap[n]["live"]]


def tell_cut(rec, without):
    """One inbox line per lane whose work was cut. The fleet is still paused, so its pointer goes out with the others."""
    import fleet_mesh as mesh
    roster, by = mesh.load_roster(), {}
    for i in rec.get("cut") or []:
        n = i.get("lane") or i.get("name")
        if i.get("kind") in CUT and n in roster and n not in without:
            by.setdefault(n, []).append(CUT[i["kind"]])
    for n, what in sorted(by.items()):
        mesh.deliver("fleet", n, "The fleet was stopped for a computer restart or shutdown and is back. %s." % "; ".join(sorted(set(what))),
                     message_id="restart-cut-%s-%s" % (rec["id"], n))


def start_lanes(todo, np, live=()):
    rows = {x["name"]: x for x in sorted(todo, key=lambda x: (x.get("index") or 0, x["name"]))}
    desks = {n for n, x in rows.items() if is_desk(x)}
    failed = []
    for group in fp.waves(rows, desks):
        out = []
        fp.wait_load(out)
        bad = start_group([rows[n] for n in group], np, live)
        failed.extend(bad)
        goals = goals_owed(rows, group)
        fp.confirm_wave([n for n in group if n not in bad], goals, out, restoring=rows)
        for line in out:
            print(line)
        if bad and desks.intersection(group):
            return failed
    return failed


def start_group(group, np, live=()):
    """Start those that are not live; returns the names that failed. desks up runs when a desk is missing, or when one that
    runs is not in its recorded window: a run that was killed left it unplaced (issue #1075)."""
    failed = []
    todo = [x for x in group if x["name"] not in live]
    desks = [x for x in group if is_desk(x)]
    down = [x for x in desks if x in todo]
    if down:
        desks = down  # only these start; desks up places the live ones too, and takes its --dir from one that starts
    elif desks and not misplaced(desks):
        desks = []  # all run where they belong: nothing of theirs is touched
    if desks:
        route = next((x for x in desks if x["name"] == "ROUTE"), desks[0])
        argv = ["desks", "up", "--resume", "--handoff", os.path.join(fp.state_dir(), "handoff"), "--only", ",".join(x["name"] for x in desks)]
        os.makedirs(argv[4], exist_ok=True)
        if route.get("dir"):
            argv += ["--dir", route["dir"]]
        if fleet(*(argv + np), FLEET_ROLE=""):
            if down:
                print("FAIL desks up: the workers wait, since each of them needs the desks")
                return [x["name"] for x in todo]
            print("WARN desks up failed; the desks run already, check their windows")
    for x in sorted((x for x in todo if not is_desk(x)), key=lambda x: (x.get("index") or 0, x["name"])):
        if lifecycle("reopen", x["name"], *np, FLEET_REOPEN_NO_SPEND_GUARD="1", FLEET_REOPEN_SAME_SESSION="1"):
            print("FAIL %s did not start" % x["name"])
            failed.append(x["name"])
        else:
            print("OK restored %s session %s" % (x["name"], x.get("session_id")))
    return failed


def misplaced(desks):
    """True when a desk is not in the window, by name and index, that the record has for it."""
    now = snapshot()

    def place(x, row):  # a hidden desk's window takes the first free index: only its name says where it is
        return row.get("window"), None if x["window"].startswith("hidden-") else row.get("index")
    return any(x.get("window") and place(x, now.get(x["name"], {})) != place(x, x) for x in desks)


def order_windows(want):
    """Put the workers' windows back in their recorded order: a lane that a later run started sits at the end. Every
    target names the fleet's session, so a grouped or linked session is never the one that gets reordered."""
    import fleet_mesh as mesh
    session = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    out = mesh._tmux_out("list-panes", "-s", "-t", "=" + session, "-F", "#{pane_id}\t#{window_id}\t#{window_index}")
    if out is None:
        return
    pane, idx = {}, {}
    for p, w, i in (ln.split("\t") for ln in fleet_rows.split(out)):
        pane[p], idx[w] = w, int(i)
    roster = mesh.load_roster()
    theirs = {pane.get((roster.get(x["name"]) or {}).get("pane")) for x in want if is_desk(x)}
    wins = []
    for x in sorted((x for x in want if not is_desk(x)), key=lambda x: (x.get("index") or 0, x["name"])):
        w = pane.get((roster.get(x["name"]) or {}).get("pane"))
        if w and w not in theirs and w not in wins:
            wins.append(w)
    # swap-window can move the focus, even with -d: the fleet's session, and any grouped with it, get back the window
    # they showed. No other session on the server is touched.
    rows = [ln.split("\t") for ln in fleet_rows.split(mesh._tmux_out(
        "list-sessions", "-F", "#{session_id}\t#{window_id}\t#{session_name}\t#{session_group}"))]
    group = next((r[3] for r in rows if r[2] == session), "")
    shown = [r[:2] for r in rows if r[2] == session or (group and r[3] == group)]
    moved = False
    for w, at in zip(list(wins), sorted(idx[w] for w in wins)):
        if idx[w] == at:
            continue
        other = next(o for o in wins if idx[o] == at)
        if mesh._tmux_out("swap-window", "-d", "-s", "=%s:%s" % (session, w), "-t", "=%s:%s" % (session, other)) is None:
            print("WARN the workers' windows are not all back in their order")
            break
        idx[w], idx[other] = idx[other], idx[w]
        moved = True
    for sid, w in shown if moved else ():
        mesh._tmux_out("select-window", "-t", "%s:%s" % (sid, w))


def drop(rec_or_none):
    p = "%s/dropped-%s-%s.json" % (restart_dir(), time.strftime("%Y%m%dT%H%M%S"), uuid.uuid4().hex[:6])
    os.replace(fp.record_path(), p)
    print("OK the record is put aside (%s)%s" % (p, "" if not rec_or_none else "; lanes it lists as running and that do not run: fleet reopen NAME"))
    print("  the fleet is still paused: fleet resume ends that" if fp.on() else "  the fleet is not paused")
    return 0


def cmd_restore(a):
    without, np = set(names(a.without)), ["--no-proof"] if a.no_proof else []
    if a.drop_record:
        with only_one():
            rec = None
            with contextlib.suppress(Damaged):
                rec = read_record()
                if rec is None:
                    print("no restart record is open")
                    return 0
            return drop(rec)
    rec = read_record()
    if rec is None:
        print("no restart record is open")
        return 0
    if a.dry_run:
        print("DRY RUN: nothing is started or written. The record of %s, by %s:" % (rec["at"], rec.get("by")))
        want = {x["name"] for x in expected(rec, without)}
        live = {f["name"] for f in fp._facts() if f.get("paneAlive")}
        for x in rec["lanes"]:
            n = x["name"]
            print("  %s  %s" % (n, "runs already" if n in want and n in live else "start again: %s, session %s, goal %s" % (
                x["cli"], x.get("session_id") or "none", x["goalState"]) if n in want else "does not come back" if x["live"] else "stays %s" % (
                    "stopped" if x["status"] == "live" else x["status"])))
        return 0
    with only_one(restoring=True):
        rec = read_record()
        if rec is None:
            print("OK nothing left to restore: the other run closed the record")
            return 0
        fp.begin("bringing the fleet back after a restart or shutdown")
        me = {"pid": os.getpid(), "start": fp.start_of(os.getpid())}  # only what this run starts gets past the pause
        fp.update(phase="restoring", runner=me)
        want = expected(rec, without)
        live = {f["name"] for f in fp._facts() if f.get("paneAlive")}
        if live & without:
            fp.update(runner=None)
            print("FAIL cannot exclude running lanes: %s. The record stays open." % ", ".join(sorted(live & without)))
            return 1
        todo = [x for x in want if x["name"] not in live]
        print("== bringing back %d of %d (the record of %s%s)" % (len(todo), len(want), rec["at"], "" if boot_id() != rec.get(
            "bootId") else "; the computer was not restarted since"))
        failed = start_lanes(want, np, live=live)
        end = time.monotonic() + (0 if failed else fp._float("FLEET_RESTART_SETTLE", 30.0))
        while True:
            diff = compare(rec, snapshot(), without)
            if not diff or time.monotonic() >= end:
                break
            time.sleep(1)
        print("== compared with the record")
        if diff:
            for ln in diff:
                print("  DIFFERS %s" % ln)
            fp.update(runner=None)
            down = sorted(x["name"] for x in want if "%s does not run" % x["name"] in diff)
            print("FAIL the fleet is not back as it was: the record stays open and the fleet stays paused. Fix the above and run "
                  "fleet restore again; it starts only what is missing.%s" % (
                      " To go on without: fleet restore --without %s" % ",".join(sorted(set(down) | without)) if down else
                      " To take it as it is: fleet restore --drop-record, then fleet resume"))
            return 1
        gone = sorted({x["name"] for x in rec["lanes"] if x["live"]} - {x["name"] for x in want})
        print("OK all %d lanes and desks run as recorded: status, CLI, session and goal%s" % (
            len(want), "; not brought back: %s" % ", ".join(gone) if gone else ""))
        try:
            order_windows(want)
        except Exception as e:  # noqa: BLE001  the fleet is back; a window out of place must not hold it
            print("WARN could not put the windows back in order: %s: %s" % (type(e).__name__, e))
        now_snap = snapshot()
        for x in want:
            if x.get("window") and now_snap[x["name"]].get("window") != x["window"]:
                print("  note %s is in window %s, it was in %s" % (x["name"], now_snap[x["name"]].get("window"), x["window"]))
        try:
            tell_cut(rec, without)
        except Exception as e:  # noqa: BLE001  the fleet is back; a line that fails must not hold it
            print("WARN could not tell a lane what was cut: %s: %s" % (type(e).__name__, e))
        try:  # a sleep whose pause this is ends too (issue #1077): its sessions hear what was stopped for it, as above
            import fleet_sleep
            fleet_sleep.tell_before_lift()
        except Exception as e:  # noqa: BLE001
            print("WARN could not tell a lane what was stopped: %s: %s" % (type(e).__name__, e))
        since = (fp.read() or {}).get("since")
        os.replace(fp.record_path(), "%s/done-%s-%s.json" % (restart_dir(), time.strftime("%Y%m%dT%H%M%S"), rec["id"]))
        excluded = set(gone) | without
        fp.lift(exclude=excluded)
        try:
            fleet_sleep.tidy_stale(locked=True)
        except Exception as e:  # noqa: BLE001
            print("WARN the record of the fleet sleep: %s: %s" % (type(e).__name__, e))
        fp._log("restore", record=rec["id"], since=since)
        print("resumed: the pause is over")
        sys.stdout.flush()
        for ln in fp.finish(exclude=excluded):
            print("  " + ln)
        fleet("relay", "tick")
        if rec.get("awayNotice"):
            notify_peers(False)
    print("OK restore done: the fleet is up")
    return 0


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare-restart", prog="fleet prepare-restart", help="stop the fleet before a computer restart or shutdown")
    p.add_argument("--wait", type=fp.secs, default=fp.secs(fp.DEFAULT_WAIT), help="how long to wait for running work (default 15m)")
    p.add_argument("--cut", default="", metavar="NAME[,NAME]", help="work that may be cut, by the name the LEFT lines show")
    p.add_argument("--reason", default="")
    p.add_argument("--until", help="expected return for peer notices (ISO timestamp with time zone)")
    p.add_argument("--dry-run", action="store_true")
    r = sub.add_parser("restore", prog="fleet restore", help="bring back what the restart record lists")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--without", default="", metavar="NAME[,NAME]")
    r.add_argument("--drop-record", action="store_true")
    r.add_argument("--no-proof", action="store_true")
    a = ap.parse_args(argv)
    try:
        return cmd_prepare(a, argv[1:]) if a.cmd == "prepare-restart" else cmd_restore(a)
    except (OSError, subprocess.SubprocessError) as e:
        print("FAIL restart checks could not finish: %s. Check the fleet and retry." % e, file=sys.stderr)
        return 1
    except Damaged as e:
        print("FAIL %s. Nothing was changed. fleet restore --drop-record puts it aside; then fleet resume ends the pause, "
              "and fleet restore starts the lanes with an active goal." % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
