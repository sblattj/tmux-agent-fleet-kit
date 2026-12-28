#!/usr/bin/env python3
"""Roster writes from Python, under the same lock as lib/fleet_roster.sh (issue #224).

Python 3.9+ stdlib only. Any Python code that changes $FLEET_STATE/roster.json goes through merge() or delete()
(or holds locked() around its own read-modify-write), so it never races bin/fleet's launches, parks and reopens.
Readers need no lock: every write lands as one atomic os.replace of a complete file.

The mechanism follows the shell side exactly, so both sides always exclude each other:
  FLEET_ROSTER_LOCK=flock|mkdir forces it; else flock when the flock(1) command is on PATH (fcntl.flock on
  $STATE/roster.lock, the same lock flock(1) takes), else the mkdir lock $STATE/roster.lock.d with an owner pid.
  FLEET_ROSTER_LOCK_TIMEOUT (default 30 s) bounds the wait; on timeout RosterLockTimeout is raised, nothing written.
  FLEET_ROSTER_LOCK_NOPID_SECS (whole seconds, default 5) is the pid-less mkdir lock's grace, as on the shell side.

CLI (for tests and scripts): fleet_roster.py merge NAME JSON-PATCH | del NAME
"""
import contextlib
import fcntl
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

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


def _nopid_stale_sec():
    """FLEET_ROSTER_LOCK_NOPID_SECS: whole seconds a pid-less mkdir lock waits before a takeover (default 5, as bash)."""
    v = os.environ.get("FLEET_ROSTER_LOCK_NOPID_SECS", "")
    return float(int(v)) if v.isdigit() else NOPID_STALE_SEC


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


BOOT_ID = re.compile(r"[0-9A-Fa-f-]{36}")
_boot = None


def _boot_id():
    """This boot of the computer, or "" when it can't be told. The same text as roster_boot in lib/fleet_roster.sh."""
    global _boot
    if _boot is None:
        got = ""
        try:
            with open("/proc/sys/kernel/random/boot_id") as f:
                got = f.read().strip()
        except OSError:
            with contextlib.suppress(ImportError, OSError, AttributeError, ValueError):  # macOS, no program started under the lock
                import ctypes
                buf, size = ctypes.create_string_buffer(64), ctypes.c_size_t(64)
                if ctypes.CDLL(None).sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, ctypes.c_size_t(0)) == 0:
                    got = buf.value.decode("ascii", "replace")
        _boot = got if BOOT_ID.fullmatch(got) else ""
    return _boot


def _holds(d, pid):
    """Does pid, which lock dir d names, still hold it? Every owner leaves an empty file d/boot.<pid>.<boot id>. Notes
    for this pid that all name other boots mean the pid is a later program's, as after a power cut (#1053). No note
    (an older kit's lock), one that names no whole boot id, or an unknown boot of our own means it holds."""
    if not _pid_alive(pid):
        return False
    pre = "boot.%s." % pid
    try:
        notes = [n[len(pre):] for n in os.listdir(d) if n.startswith(pre)]
    except OSError:
        return True
    return not notes or not _boot_id() or _boot_id() in notes or not all(BOOT_ID.fullmatch(n) for n in notes)


def _install_pid(d):
    """Make this process the owner of lock dir d: link a complete pid file to d/pid in one exclusive step.
    False when d/pid already exists (someone else owns d) or d is gone. The boot note goes in first, so no reader
    sees the pid without it; one an earlier boot left for this pid goes out. While the notes name only earlier boots,
    a claim holding this pid is the leftover pid file, not a live owner's: it goes out first, or a waiter would put it
    back as ours once the new note is in, and we would wait for ourselves."""
    pre = "boot.%d." % os.getpid()
    with contextlib.suppress(OSError):
        if not _holds(d, os.getpid()):
            for n in os.listdir(d):
                if n.startswith("claim."):
                    with contextlib.suppress(OSError), open(os.path.join(d, n)) as f:
                        if f.read().strip() == str(os.getpid()):
                            os.unlink(f.name)
        for n in os.listdir(d):
            if n.startswith(pre):
                os.unlink(os.path.join(d, n))
        if _boot_id():
            open(os.path.join(d, pre + _boot_id()), "w").close()
    try:
        fd, tmp = tempfile.mkstemp(prefix="own.", dir=d)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w") as f:
            f.write("%d\n" % os.getpid())
        os.link(tmp, os.path.join(d, "pid"))
        return True
    except OSError:
        return False
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _live_claim(d):
    """True when pid-less lock dir d is still held (issue #248): a taker renamed a live owner's pid file to its claim
    and hasn't put it back yet (it may be frozen). Put it back for it: an exclusive link, never over anyone's."""
    try:
        names = os.listdir(d)
    except OSError:
        return False
    for n in names:
        if not n.startswith("claim."):
            continue
        c = os.path.join(d, n)
        try:
            with open(c) as f:
                owner = f.read().strip()
        except OSError:
            continue
        if _holds(d, owner):
            try:
                os.link(c, os.path.join(d, "pid"))
            except OSError:
                pass
            return True
    return False


def _mkdir_acquire(state, timeout):
    # Issue #237: nobody but the holder's own unlock ever renames or removes roster.lock.d. A takeover happens in
    # place: the one writer whose rename of the dead owner's pid file succeeds links its own pid in (exclusive link,
    # so it never overwrites anyone). The dir never disappears mid-takeover, so no third writer's mkdir slips in.
    d = os.path.join(state, "roster.lock.d")
    deadline = time.monotonic() + timeout
    nopid_since = None
    nopid_stale = _nopid_stale_sec()
    while True:
        try:
            os.mkdir(d)
        except FileExistsError:
            pass
        else:
            if _install_pid(d):
                return d
            # a waiter took this pid-less dir over after its grace (we stalled): it is theirs now
        pid = _read_pid(d)
        if pid:
            nopid_since = None
            if not _holds(d, pid):
                claim = os.path.join(d, "claim.%d.%d" % (os.getpid(), random.randint(0, 1 << 30)))
                try:
                    os.rename(os.path.join(d, "pid"), claim)  # only one claimer can take this pid file
                except FileNotFoundError:
                    continue  # another writer moved it, so things changed: look again, even past the deadline
                except OSError:
                    pass  # no return to the top from here on: every failed try meets the deadline and the sleep
                else:
                    try:
                        with open(claim) as f:
                            claimed = f.read().strip()
                    except OSError:
                        claimed = ""
                    # asked again after the rename: a later program with this pid may have taken the lock since we judged it
                    if claimed == pid and not _holds(d, claimed) and _install_pid(d):
                        _unlink(claim)
                        sys.stderr.write("WARN took over a stale roster lock (owner pid %s is gone)\n" % pid)
                        return d
                    try:  # not a dead owner's (a writer took over first): put it back, never over anyone's
                        os.link(claim, os.path.join(d, "pid"))
                    except OSError:
                        pass
                    _unlink(claim)
        elif _live_claim(d):
            nopid_since = None  # held: its owner's pid file is in a taker's claim, not gone; we put it back
        elif os.path.isdir(d):
            nopid_since = nopid_since or time.monotonic()
            if time.monotonic() - nopid_since >= nopid_stale:
                nopid_since = None
                if not _live_claim(d) and _install_pid(d):
                    sys.stderr.write("WARN took over a roster lock with no owner pid\n")
                    return d
        if time.monotonic() >= deadline:
            raise RosterLockTimeout("could not lock %s within %gs%s" % (
                roster_path(state), timeout, (" (held by pid %s)" % pid) if pid else ""))
        time.sleep(0.1)


def _unlink(p):
    try:
        os.unlink(p)
    except OSError:
        pass


def _mkdir_release(d):
    """Rename the held lock dir away first, then remove it, so a late put-back never lands in a half-removed dir."""
    gone = "%s.free.%d.%d" % (d, os.getpid(), random.randint(0, 1 << 30))
    try:
        os.rename(d, gone)
    except OSError:
        return
    shutil.rmtree(gone, ignore_errors=True)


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
        _mkdir_release(d)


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


def _first(state):
    """The same as roster_first in lib/fleet_roster.sh: 1.x records that the fleet starts on 1.x (#505)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(root, "VERSION")) as f:
            old = f.read().strip().lstrip("v").startswith("0.")
    except FileNotFoundError:
        old = True
    if not old and not os.path.exists(roster_path(state)):
        done = subprocess.run([sys.executable, "-B", os.path.join(root, "lib", "fleet_update_migration.py"), "--record-start"],
                              env=dict(os.environ, FLEET_STATE=state), stdin=subprocess.DEVNULL)
        if done.returncode:  # it said why
            raise RosterUnreadable("could not write %s for the first time" % roster_path(state))


def record_start(state):
    """For a writer of fleet state that can run before the first lane: what _first records, without a roster."""
    if not os.path.exists(roster_path(state)):
        with locked(state):
            _first(state)


def update(fn, state=None):
    """Run fn(roster_dict) -> new roster dict under the lock and write the result."""
    state = state or state_dir()
    path = roster_path(state)
    with locked(state):
        new = fn(_load(path))
        _first(state)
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
