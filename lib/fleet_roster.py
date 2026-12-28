#!/usr/bin/env python3
"""Roster writes from Python, under the same lock as lib/fleet_roster.sh (issue #224).

Python 3.9+ stdlib only. Any Python code that changes $FLEET_STATE/roster.json goes through merge() or delete()
(or holds locked() around its own read-modify-write), so it never races bin/fleet's launches, parks and reopens.
Readers need no lock: every write lands as one atomic os.replace of a complete file.

The lock itself is lib/fleet_roster_lock.py, the same one for both languages (issue #1114).
  FLEET_ROSTER_LOCK_TIMEOUT (default 30 s) bounds the wait; on timeout RosterLockTimeout is raised, nothing written.

CLI (for tests and scripts): fleet_roster.py merge NAME JSON-PATCH | del NAME
"""
import contextlib
import json
import os
import subprocess
import sys
import tempfile
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_roster_lock  # noqa: E402
from fleet_roster_lock import RosterLockTimeout  # noqa: E402


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "fleet")


def roster_path(state=None):
    return os.path.join(state or state_dir(), "roster.json")


@contextlib.contextmanager
def locked(state=None):
    """Hold the roster lock for the body. Raises RosterLockTimeout when the wait runs out or the lock can't be had."""
    with fleet_roster_lock.Held(state or state_dir(), fleet_roster_lock.seconds(os.environ.get("FLEET_ROSTER_LOCK_TIMEOUT"))):
        yield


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
