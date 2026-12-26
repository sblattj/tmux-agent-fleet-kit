#!/usr/bin/env python3
"""Run a command under a real, detached process ancestry, for tests of the outbox caller check (issue #165).

  fleet_as.py MODE -- argv...

The command runs as the child of a parent process P that is re-parented to init/launchd (double fork + setsid), so the
test runner's own ancestry (a fleet lane, when a lane runs the suite) is not above it. P's launch env has the fleet
identity vars removed; the command itself gets the caller's env unchanged, so a test can forge or unset FLEET_ROLE on
it. MODE:

  human               P is a plain shell stand-in: no roster entry, no FLEET_ROLE
  lane:ROLE[:NAME]    P is a lane: launched with FLEET_ROLE=ROLE and registered in $FLEET_STATE/roster.json (live)
  roster:ROLE[:NAME]  P is in the roster with role ROLE but its launch env has no FLEET_ROLE
  env:ROLE            P is launched with FLEET_ROLE=ROLE but has no roster entry

Prints the command's merged stdout/stderr as it comes and exits with its exit code. The roster entry is removed afterwards.

P gets the command and the caller's env as JSON on its stdin, a pipe, never on its command line: argv is public to any
local `ps`, and the env holds whatever tokens the test run has (issue #1023).
"""
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lane_env import LANE_ENV as IDENT  # noqa: E402  issue #720: the one list
MARK = "\n__FLEET_AS_RC__="


def roster_path():
    return os.path.join(os.environ["FLEET_STATE"], "roster.json")


def roster_edit(fn):
    path = roster_path()
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    fn(data)
    with open(path + ".tmp", "w") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)


def parent(spec, argv, child_env):
    kind, _, rest = spec.partition(":")
    role, _, name = rest.partition(":")
    name = name or "as-%s-%d" % (role or "human", os.getpid())
    if kind in ("lane", "roster"):
        at = os.environ.get("FLEET_TEST_ROSTER_AT") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        roster_edit(lambda d: d.__setitem__(
            name, {"name": name, "role": role, "pid": os.getpid(), "cli": "test", "at": at}))
    try:
        sys.stdout.flush()
        rc = subprocess.run(argv, env=child_env, stdin=subprocess.DEVNULL).returncode
    finally:
        if kind in ("lane", "roster"):
            roster_edit(lambda d: d.pop(name, None))
    sys.stdout.write(MARK + str(rc) + "\n")
    sys.stdout.flush()
    os._exit(0)


def main():
    if sys.argv[1] == "--parent":
        job = json.loads(sys.stdin.buffer.read())
        parent(sys.argv[2], job["argv"], job["env"])
    spec, sep, argv = sys.argv[1], sys.argv[2], sys.argv[3:]
    if sep != "--" or not argv:
        sys.exit("usage: fleet_as.py MODE -- argv...")
    kind, _, rest = spec.partition(":")
    if kind not in ("human", "lane", "roster", "env"):
        sys.exit("bad mode %s" % spec)
    penv = {k: v for k, v in os.environ.items() if k not in IDENT}
    if kind in ("lane", "env"):
        penv["FLEET_ROLE"] = rest.partition(":")[0]
    r, w = os.pipe()
    jr, jw = os.pipe()  # the job (argv and env) goes to P's stdin, never its argv (#1023)
    pid = os.fork()
    if pid == 0:
        os.close(r)
        os.close(jw)
        os.setsid()
        if os.fork() > 0:
            os._exit(0)
        os.dup2(jr, 0)
        os.dup2(w, 1)
        os.dup2(w, 2)
        os.close(jr)
        os.close(w)
        os.execve(sys.executable, [sys.executable, os.path.abspath(__file__), "--parent", spec], penv)
    os.close(w)
    os.close(jr)
    job = json.dumps({"argv": argv, "env": dict(os.environ)}).encode()
    try:
        with os.fdopen(jw, "wb") as f:  # P reads it all before it starts the command, so this never blocks on output
            f.write(job)
    except BrokenPipeError:
        pass  # P died before reading: no MARK in its output, so exit 125 below
    os.waitpid(pid, 0)
    held = b""  # what may be the MARK line; the rest goes out as it comes, so a killed run still shows where it was
    while True:
        b = os.read(r, 65536)
        held += b
        n = mark_at(held) if b else held.rfind(MARK.encode())
        if n < 0:
            n = len(held)
        sys.stdout.buffer.write(held[:n])
        sys.stdout.buffer.flush()
        held = held[n:]
        if not b:
            break
    rc = held[len(MARK):].decode("utf-8", "replace").strip()
    sys.exit(int(rc or 125) if held else 125)


def mark_at(buf):
    """Where a MARK that ends buf starts, whole or still coming in; len(buf) when there is none."""
    m = re.search(br"\n(?:__FLEET_AS_RC__=-?\d*\s*)\Z", buf)
    if m:
        return m.start()
    mark = MARK.encode()
    return next((len(buf) - k for k in range(min(len(mark), len(buf)), 0, -1) if mark.startswith(buf[-k:])), len(buf))


if __name__ == "__main__":
    main()
