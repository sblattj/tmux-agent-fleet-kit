#!/usr/bin/env python3
"""fleet side: track runs a lane starts outside the fleet's tmux panes (codex, agy, gemini, ach run, ...).

Python 3.9+ stdlib only. See INTERFACES.md ("Side runs") for the contract.
  fleet_side.py start --parent NAME --host H [--model M] --pid PID [--log P] [--result P] [--bound 30m]
                [--session-id ID]
              | end ID [--status done|failed] [--exit N]
              | ls [--parent NAME] [--json]
              | show ID

Store: $FLEET_STATE/sides.jsonl, one row per run, replaced whole by a rename under an exclusive flock on
sides.jsonl.lock (#1035). Not roster.json: that file has its own lock (lib/fleet_roster.sh and lib/fleet_roster.py, issue #224).
Later side-run modules (fleet_side_watch.py, fleet_side_run.py, fleet_side_ach.py) import the API below and add a
subcommand with one COMMANDS line.
"""
import argparse
import calendar
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_mesh as mesh  # noqa: E402

STATUSES = ("running", "done", "failed", "timeout", "killed", "orphan")
END_STATUSES = ("done", "failed")  # what `fleet side end` accepts; the watcher sets timeout|killed|orphan
MAX_BOUND_SEC = 12 * 3600
DEFAULT_BOUND_SEC = 1800


class SideError(Exception):
    """A refused request; the CLI prints FAIL <message> and exits 1."""


# ---------------------------------------------------------------- store

def path():
    return os.path.join(mesh.state_dir(), "sides.jsonl")


def _flock_rw(fn):
    """Run fn(rows) -> (rows|None, result) under an exclusive lock; replace sides.jsonl when rows is not None.

    The new rows go to a temporary file that is renamed over the store, so a reader with no lock (jq, the lane view)
    sees the old rows or the new rows, never none (#1035). The writers' lock is sides.jsonl.lock, which is never
    replaced; the store is opened only once that is held, so it is the current file. The store is locked too, for
    a process started before an update that still locks it alone and rewrites it in place."""
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".lock", "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)  # both locks drop when the files close
        with open(p, "a+") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            f.seek(0)
            rows = []
            for ln in f.read().split("\n"):
                if ln.strip():
                    try:
                        rows.append(json.loads(ln))
                    except ValueError:
                        pass
            out, res = fn(rows)
            if out is not None:
                _replace(p, "".join(json.dumps(r) + "\n" for r in out), os.fstat(f.fileno()).st_mode & 0o7777)
            return res


def _replace(p, text, mode):
    """Put `text` at `p` in one step, keeping `mode`. Only the holder of the writers' lock calls it."""
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), mode)  # the umask, or a temp file left by a crash, must not set the mode
            f.write(text)
        os.replace(tmp, p)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_bound(v):
    """'30m' | '2h' | '90s' | '1800' -> seconds."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        sec = int(v)
    else:
        m = re.fullmatch(r"\s*(\d+)\s*([smh]?)\s*", str(v or ""))
        if not m:
            raise SideError("bad bound %r (use 90s, 30m, 2h or seconds)" % (v,))
        sec = int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]
    if sec <= 0:
        raise SideError("bound must be positive")
    if sec > MAX_BOUND_SEC:
        raise SideError("bound %ss is over 12h" % sec)
    return sec


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (ValueError, TypeError, OverflowError):
        return False
    return True


def proc_start(pid):
    """When this process started, or None. Saved with the pid: the two together name one process, also after the pid is
    reused (issue #494)."""
    import fleet_acp_host
    return fleet_acp_host.proc_start(pid)


def whose(row, t=None):
    """Is the row's pid still its run? True, False (the run is gone, whatever has the pid now) or None (can't tell). Only
    True may be signalled. t: a fleet_acp_host.proc_table(). A row without pidStart (from before #494) rules out a process
    that started well after it; the minute is for `fleet side run`, whose command starts after the row. Such a command is
    confirmed while it is still the child of its supervisor."""
    import fleet_acp_host as host
    try:
        t = host.proc_table() if t is None else t
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    try:
        latest = calendar.timegm(time.strptime(row.get("startedAt"), "%Y-%m-%dT%H:%M:%SZ")) + 60
    except (TypeError, ValueError):
        latest = None
    mine = host.whose(t, row.get("pid"), row.get("pidStart"), latest)
    return True if mine is None and _supervised(row, t) else mine


def _supervised(row, t):
    """The row's pid is the child of its saved supervisor, and that still is a `fleet side run` supervisor."""
    sup = row.get("supervisorPid")
    if type(sup) is not int or sup <= 1 or sup not in t or t[row["pid"]][0] != sup:
        return False
    try:
        args = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(sup)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, errors="replace", timeout=10).stdout.split()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return args[-1:] == ["_supervise"] and "fleet_side_run.py" in " ".join(args)


def _abs(p):
    return os.path.abspath(os.path.expanduser(p)) if p else None


def _next_id(rows):
    n = 0
    for r in rows:
        m = re.fullmatch(r"S(\d+)", str(r.get("id", "")))
        if m:
            n = max(n, int(m.group(1)))
    return "S%d" % (n + 1)


# ---------------------------------------------------------------- API

def start(parent=None, host=None, model=None, pid=None, log=None, result=None, bound=None, source="cli",
          sessionId=None, **extra):
    """Validate and append a running row; returns it. Raises SideError when refused."""
    parent = parent or os.environ.get("FLEET_NAME")
    if not parent:
        raise SideError("no parent (pass --parent or set FLEET_NAME)")
    if parent not in mesh.load_roster():
        raise SideError("no lane %s in the roster" % parent)
    if not host:
        raise SideError("no host (pass --host)")
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        raise SideError("bad pid %r" % (pid,))
    if pid <= 0 or not pid_alive(pid):
        raise SideError("pid %s is not alive" % pid)
    bound_sec = parse_bound(DEFAULT_BOUND_SEC if bound is None else bound)
    base = {"id": None, "parent": parent, "host": host, "model": model, "pid": pid, "pidStart": proc_start(pid), "log": _abs(log),
            "result": _abs(result), "boundSec": bound_sec, "startedAt": _now(), "status": "running",
            "endedAt": None, "exit": None, "tokensIn": None, "tokensOut": None, "children": 0,
            "notifiedAt": None, "source": source, "sessionId": sessionId or None,
            "nonce": os.urandom(8).hex()}  # run identity: a wiped store reuses ids, the watcher checks this
    for k, v in extra.items():
        base.setdefault(k, v)

    def fn(rows):
        row = dict(base, id=_next_id(rows))
        return rows + [row], row
    row = _flock_rw(fn)
    import fleet_side_watch  # noqa: E402  (issue #14: one detached watcher per run; FLEET_SIDE_WATCH_SPAWN=0 skips)
    fleet_side_watch.spawn(row["id"])
    return row


def update(id, fn):
    """Replace row `id` with fn(dict(row)) under the lock; returns the new row. Raises SideError for an unknown id.
    fn may return None to leave the row unchanged."""
    def apply(rows):
        for i, r in enumerate(rows):
            if r.get("id") == id:
                new = fn(dict(r))
                if new is None:
                    return None, r
                rows[i] = new
                return rows, new
        raise SideError("no side run %s" % id)
    return _flock_rw(apply)


def end(id, status="done", exit=None):
    """Mark a run ended. Idempotent: a row that already has endedAt is returned unchanged."""
    if status not in STATUSES or status == "running":
        raise SideError("bad end status %r" % (status,))

    def fn(r):
        if r.get("endedAt"):
            return None
        r.update(status=status, endedAt=_now())
        if exit is not None:
            r["exit"] = int(exit)
        return r
    return update(id, fn)


def rows(parent=None):
    out = mesh._parse_lines(path())
    return [r for r in out if parent is None or r.get("parent") == parent]


def get(id):
    for r in rows():
        if r.get("id") == id:
            return r
    return None


def stop_for_parent(name, keep=False):
    """Park/stop hook (issue #18): kill NAME's running side runs, or keep=True marks them orphan. See fleet_side_lifecycle."""
    import fleet_side_lifecycle
    return fleet_side_lifecycle.stop_for_parent(name, keep=keep)


def _lazy(mod, fn):
    """A COMMANDS entry from another module, imported only when the subcommand runs (no import cycle)."""
    return lambda argv: getattr(__import__(mod), fn)(argv)


# ---------------------------------------------------------------- CLI

def cmd_start(argv):
    ap = argparse.ArgumentParser(prog="fleet side start")
    ap.add_argument("--parent")
    ap.add_argument("--host", required=True)
    ap.add_argument("--model")
    ap.add_argument("--pid", required=True)
    ap.add_argument("--log")
    ap.add_argument("--result")
    ap.add_argument("--bound")
    ap.add_argument("--session-id", dest="session_id")
    a = ap.parse_args(argv)
    row = start(parent=a.parent, host=a.host, model=a.model, pid=a.pid, log=a.log, result=a.result, bound=a.bound,
                sessionId=a.session_id)
    print(row["id"])


def cmd_end(argv):
    ap = argparse.ArgumentParser(prog="fleet side end")
    ap.add_argument("id")
    ap.add_argument("--status", default="done", choices=END_STATUSES)
    ap.add_argument("--exit", type=int)
    a = ap.parse_args(argv)
    row = end(a.id, a.status, exit=a.exit)
    print("%s %s endedAt=%s" % (row["id"], row["status"], row["endedAt"]))


def cmd_ls(argv):
    ap = argparse.ArgumentParser(prog="fleet side ls")
    ap.add_argument("--parent")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all", action="store_true")  # every row, ended too (the default); roster views hide ended
    a = ap.parse_args(argv)
    rs = rows(parent=a.parent)
    if a.json:
        print(json.dumps(rs, indent=1))
        return
    for r in rs:
        print("%-5s %-8s %-20s %-10s pid=%-7s %s" % (r.get("id"), r.get("status"), r.get("parent"), r.get("host"),
                                                     r.get("pid"), r.get("startedAt")))


def cmd_show(argv):
    ap = argparse.ArgumentParser(prog="fleet side show")
    ap.add_argument("id")
    a = ap.parse_args(argv)
    r = get(a.id)
    if r is None:
        raise SideError("no side run %s" % a.id)
    print(json.dumps(r, indent=1))


COMMANDS = {
    "start": cmd_start,
    "end": cmd_end,
    "ls": cmd_ls,
    "show": cmd_show,
    "stop-parent": _lazy("fleet_side_lifecycle", "cmd_stop_parent"),  # issue #18
    "kept": _lazy("fleet_side_lifecycle", "cmd_kept"),  # issue #479
    "orphans": _lazy("fleet_side_lifecycle", "cmd_orphans"),  # issue #18
    "watch": lambda argv: __import__("fleet_side_watch").cmd_watch(argv),  # issue #14
    "run": lambda argv: __import__("fleet_side_run").cmd_run(argv),  # issue #15: lib/fleet_side_run.py
    "roster": lambda argv: __import__("fleet_side_roster").cmd_roster(argv),  # issue #17: roster child lines
    "adopt-ach": lambda a: __import__("fleet_side_ach").cmd_adopt_ach(a),  # issue #19
}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in COMMANDS:
        sys.stderr.write("usage: fleet side %s ...\n" % "|".join(COMMANDS))
        return 2
    try:
        COMMANDS[argv[0]](argv[1:])
    except SideError as e:
        sys.stderr.write("FAIL %s\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
