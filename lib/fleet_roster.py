#!/usr/bin/env python3
"""Roster writes from Python, under the same lock as lib/fleet_roster.sh (issue #224).

Python 3.8+ stdlib only. Any Python code that changes $FLEET_STATE/roster.json goes through merge() or delete()
(or holds locked() around its own read-modify-write), so it never races bin/fleet's launches, parks and reopens.
Readers need no lock: every write lands as one atomic os.replace of a complete file.

The mechanism follows the shell side exactly, so both sides always exclude each other:
  FLEET_ROSTER_LOCK=flock|mkdir forces it; else flock when the flock(1) command is on PATH (fcntl.flock on
  $STATE/roster.lock, the same lock flock(1) takes), else the mkdir lock $STATE/roster.lock.d with an owner pid.
  FLEET_ROSTER_LOCK_TIMEOUT (default 30 s) bounds the wait; on timeout RosterLockTimeout is raised, nothing written.

CLI (for tests and scripts): fleet_roster.py merge NAME JSON-PATCH | del NAME
"""
import contextlib
import fcntl
import json
import os
import random
import shutil
import sys
import tempfile
import time

NOPID_STALE_SEC = 5.0


class RosterLockTimeout(Exception):
    pass


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "fleet")


def roster_path(state=None):
    return os.path.join(state or state_dir(), "roster.json")


def lock_kind():
    k = os.environ.get("FLEET_ROSTER_LOCK", "")
    if k in ("flock", "mkdir"):
        return k
    return "flock" if shutil.which("flock") else "mkdir"


def _timeout():
    try:
        return float(os.environ.get("FLEET_ROSTER_LOCK_TIMEOUT", "30"))
    except ValueError:
        return 30.0


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (ValueError, OSError):
        return False
    return True


def _read_pid(d):
    try:
        with open(os.path.join(d, "pid")) as f:
            return f.read().strip()
    except OSError:
        return ""


def _mkdir_acquire(state, timeout):
    d = os.path.join(state, "roster.lock.d")
    deadline = time.monotonic() + timeout
    nopid_since = None
    while True:
        try:
            os.mkdir(d)
        except FileExistsError:
            pass
        else:
            with open(os.path.join(d, "pid"), "w") as f:
                f.write("%d\n" % os.getpid())
            return d
        pid = _read_pid(d)
        if pid:
            nopid_since = None
            if not _pid_alive(pid):
                stale = "%s.stale.%d.%d" % (d, os.getpid(), random.randint(0, 1 << 30))
                try:
                    os.rename(d, stale)
                except OSError:
                    continue
                if _read_pid(stale) == pid:
                    shutil.rmtree(stale, ignore_errors=True)
                    sys.stderr.write("WARN took over a stale roster lock (owner pid %s is gone)\n" % pid)
                else:  # a live writer took it in between: hand it back
                    try:
                        os.rename(stale, d)
                    except OSError:
                        shutil.rmtree(stale, ignore_errors=True)
                continue
        elif os.path.isdir(d):
            nopid_since = nopid_since or time.monotonic()
            if time.monotonic() - nopid_since >= NOPID_STALE_SEC:
                stale = "%s.stale.%d.%d" % (d, os.getpid(), random.randint(0, 1 << 30))
                try:
                    os.rename(d, stale)
                except OSError:
                    continue
                if os.path.exists(os.path.join(stale, "pid")):
                    try:
                        os.rename(stale, d)
                    except OSError:
                        shutil.rmtree(stale, ignore_errors=True)
                else:
                    shutil.rmtree(stale, ignore_errors=True)
                    sys.stderr.write("WARN took over a roster lock with no owner pid\n")
                nopid_since = None
                continue
        if time.monotonic() >= deadline:
            raise RosterLockTimeout("could not lock %s within %gs%s" % (
                roster_path(state), timeout, (" (held by pid %s)" % pid) if pid else ""))
        time.sleep(0.1)


@contextlib.contextmanager
def locked(state=None):
    """Hold the roster lock for the body. Raises RosterLockTimeout when the wait runs out."""
    state = state or state_dir()
    os.makedirs(state, exist_ok=True)
    timeout = _timeout()
    if lock_kind() == "flock":
        f = open(os.path.join(state, "roster.lock"), "a")
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise RosterLockTimeout("could not lock %s within %gs" % (roster_path(state), timeout))
                    time.sleep(0.1)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()
        return
    d = _mkdir_acquire(state, timeout)
    try:
        yield
    finally:
        shutil.rmtree(d, ignore_errors=True)


class RosterUnreadable(Exception):
    pass


def _load(path):
    """The roster as a dict; {} only when the file is missing or empty. A file that won't parse (or isn't an
    object) raises RosterUnreadable, so a writer never replaces a damaged roster with one row (bash's jq refuses too)."""
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise RosterUnreadable("could not read %s: %s" % (path, e))
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise RosterUnreadable("could not parse %s: %s" % (path, e))
    if not isinstance(data, dict):
        raise RosterUnreadable("%s is not a JSON object" % path)
    return data


def _write(path, data):
    fd, tmp = tempfile.mkstemp(prefix=".roster.", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def update(fn, state=None):
    """Run fn(roster_dict) -> new roster dict under the lock and write the result."""
    state = state or state_dir()
    path = roster_path(state)
    with locked(state):
        new = fn(_load(path))
        _write(path, new)
        return new


def merge(name, patch, state=None):
    """Shallow-merge patch into row name (same as the shell roster_merge)."""
    def apply(r):
        row = dict(r.get(name) or {})
        row.update(patch)
        r[name] = row
        return r
    return update(apply, state)


def delete(name, state=None):
    def apply(r):
        r.pop(name, None)
        return r
    return update(apply, state)


def main(argv):
    try:
        if len(argv) == 3 and argv[0] == "merge":
            merge(argv[1], json.loads(argv[2]))
        elif len(argv) == 2 and argv[0] == "del":
            delete(argv[1])
        else:
            sys.stderr.write("usage: fleet_roster.py merge NAME JSON-PATCH | del NAME\n")
            return 2
    except (RosterLockTimeout, RosterUnreadable) as e:
        sys.stderr.write("FAIL %s; not written\n" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
