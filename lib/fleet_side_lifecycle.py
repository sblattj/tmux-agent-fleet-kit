#!/usr/bin/env python3
"""Side runs follow their parent's lifecycle (issue #18). Python 3.9+ stdlib only.

stop_for_parent(name, keep=False) -> [rows]   park/stop: kill every running side run of NAME (status=killed), or with
                                              keep=True leave them alive and mark them status=orphan.
                                              One that could not be ended is marked orphan too and its row gains "left",
                                              which says why.
orphans(dead=(), now=None)        -> [rows]   live side runs whose parent is parked, done or gone, or past their bound;
                                              each row gains "why" (parked|done|archived|gone|over-bound) and "ageSec".
kill_orphans(dead=())             -> [rows]   kill what orphans() lists and mark it status=killed; one that
                                              could not be ended keeps its status and gains "left".
kill_run(row, grace=None)         -> True|False|None   SIGTERM the run's process group (the pid alone when it does not lead its
                                              own group, or leads ours), SIGKILL after the grace period.
                                              A pid is signalled only while it is confirmed as the run's (issue #494:
                                              pids get reused), see fleet_side.whose.

CLI (through `fleet side`, see COMMANDS in lib/fleet_side.py):
  fleet side stop-parent NAME [--keep-sides]   prints "OK stopped N side run(s) of NAME" or "OK kept N ..."
  fleet side kept NAME                         the pids --keep-sides leaves running, on one line (park and stop read it)
  fleet side orphans [--dead A,B] [--json] [--kill]   one ORPHAN-SIDE line per run
A killed run gets endedAt and notifiedAt, so the watcher never sends the parent (going away) a completion message.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import time

LIB = os.path.dirname(os.path.abspath(__file__))
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import fleet_mesh as mesh  # noqa: E402
import fleet_side as side  # noqa: E402

LIVE = ("running", "orphan")
GONE_STATUSES = ("parked", "done", "archived")


def grace_sec():
    try:
        return max(0.0, float(os.environ.get("FLEET_SIDE_KILL_GRACE", "5")))
    except ValueError:
        return 5.0


def alive(pid):
    """pid_alive, but a zombie (exited, not yet reaped) counts as dead."""
    if not side.pid_alive(pid):
        return False
    try:
        st = subprocess.run(["ps", "-o", "stat=", "-p", str(int(pid))], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, universal_newlines=True).stdout.strip()
    except (OSError, ValueError):
        return True
    return not st.startswith("Z") if st else False


def _signal(pid, sig):
    """Signal the run's group when it leads one that is not ours, else the pid alone."""
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError):
        pgid = None
    try:
        if pgid == pid and pgid != os.getpgrp():
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def kill_run(row, grace=None):
    """True: the run is gone. False: it still runs. None: can't confirm that the pid is still the run's, so it got no
    (further) signal."""
    for sig, wait in ((signal.SIGTERM, grace_sec() if grace is None else grace), (signal.SIGKILL, 2.0)):
        mine = side.whose(row)
        if mine is not True:
            return None if mine is None else True
        _signal(row["pid"], sig)
        deadline = time.time() + wait
        while time.time() < deadline:
            if not alive(row["pid"]):
                return True
            time.sleep(0.1)
    return side.whose(row) is False


def left(row, res):
    """What to say about a run that kill_run did not end (its answer: None or False)."""
    return ("can't confirm that pid %s is still this run, so it was left alone; look at it with ps" if res is None
            else "pid %s still runs after KILL") % row.get("pid")


def _mark(id, status):
    now = side._now()

    def fn(r):
        if r.get("status") not in LIVE:
            return None
        r["status"] = status
        if status == "killed":
            r["endedAt"] = r.get("endedAt") or now
            r["notifiedAt"] = r.get("notifiedAt") or now
        return r
    return side.update(id, fn)


def stop_for_parent(name, keep=False):
    out = []
    for r in side.rows(parent=name):
        if r.get("status") != "running":
            continue
        if keep:
            out.append(_mark(r["id"], "orphan"))
            continue
        res = kill_run(r)
        out.append(_mark(r["id"], "killed") if res else dict(_mark(r["id"], "orphan"), left=left(r, res)))
    return out


def kept(name, t=None):
    """The processes that --keep-sides leaves running: NAME's live runs (running, or marked orphan) that are not known to be gone, with their
    supervisors and everything below them (issue #479: park and stop end the rest of the lane's process tree)."""
    import fleet_acp_host
    t = fleet_acp_host.proc_table() if t is None else t
    todo, out = [], set()
    for r in side.rows(parent=name):
        if r.get("status") in LIVE and side.whose(r, t) is not False:
            todo += [p for p in (r["pid"], r.get("supervisorPid")) if p == r["pid"] or p == t[r["pid"]][0]]
    while todo:
        p = todo.pop()
        if p not in out:
            out.add(p)
            todo += [c for c in t if t[c][0] == p]
    return out


def _age(r, now):
    try:
        import calendar
        t = calendar.timegm(time.strptime(r.get("startedAt") or "", "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return 0
    return max(0, int(now - t))


def orphans(dead=(), now=None):
    now = time.time() if now is None else now
    roster = mesh.load_roster()
    dead = set(dead or ())
    out = []
    for r in side.rows():
        if r.get("status") not in LIVE or not alive(r.get("pid")) or side.whose(r) is False:
            continue
        p = r.get("parent")
        e = roster.get(p)
        st = (e.get("status") if isinstance(e, dict) else None) or "live"
        age = _age(r, now)
        if not isinstance(e, dict) or p in dead:
            why = "gone"
        elif st in GONE_STATUSES:
            why = st
        elif age > int(r.get("boundSec") or side.DEFAULT_BOUND_SEC):
            why = "over-bound"
        else:
            continue
        out.append(dict(r, why=why, ageSec=age))
    return out


def kill_orphans(dead=()):
    out = []
    for r in orphans(dead):
        res = kill_run(r)
        out.append(dict(_mark(r["id"], "killed"), why=r["why"]) if res else dict(r, left=left(r, res)))
    return out


def line(r):
    return "ORPHAN-SIDE %s parent=%s pid=%s age=%dm bound=%dm why=%s" % (
        r.get("id"), r.get("parent"), r.get("pid"), int(r.get("ageSec", 0)) // 60,
        int(r.get("boundSec") or side.DEFAULT_BOUND_SEC) // 60, r.get("why"))


def warn(rows):
    for r in rows:
        if r.get("left"):
            print("WARN side run %s of %s not stopped: %s" % (r["id"], r.get("parent"), r["left"]), file=sys.stderr)


# ---------------------------------------------------------------- CLI

def cmd_stop_parent(argv):
    ap = argparse.ArgumentParser(prog="fleet side stop-parent")
    ap.add_argument("name")
    ap.add_argument("--keep-sides", action="store_true")
    a = ap.parse_args(argv)
    rs = stop_for_parent(a.name, keep=a.keep_sides)
    warn(rs)
    rs = [r for r in rs if not r.get("left")]
    verb = "kept" if a.keep_sides else "stopped"
    print("OK %s %d side run%s of %s%s" % (verb, len(rs), "" if len(rs) == 1 else "s", a.name,
                                           (" (" + " ".join(r["id"] for r in rs) + ")") if rs else ""))


def cmd_kept(argv):
    print(" ".join(map(str, sorted(kept(argv[0])))))


def cmd_orphans(argv):
    ap = argparse.ArgumentParser(prog="fleet side orphans")
    ap.add_argument("--dead", default="", help="comma-separated lanes whose pane is gone")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--kill", action="store_true")
    a = ap.parse_args(argv)
    dead = [n for n in a.dead.split(",") if n]
    rs = kill_orphans(dead) if a.kill else orphans(dead)
    if a.json:
        print(json.dumps(rs))
        return
    warn(rs)
    for r in (r for r in rs if not r.get("left")):
        print(("OK killed side %s pid=%s" % (r["id"], r["pid"])) if a.kill else "  " + line(r))


if __name__ == "__main__":
    sys.exit(side.main(sys.argv[1:]))
