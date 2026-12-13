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

Prints the command's merged stdout/stderr and exits with its exit code. The roster entry is removed afterwards.
"""
import base64
import json
import os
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
        parent(sys.argv[2], json.loads(base64.b64decode(sys.argv[3])), json.loads(base64.b64decode(sys.argv[4])))
    spec, sep, argv = sys.argv[1], sys.argv[2], sys.argv[3:]
    if sep != "--" or not argv:
        sys.exit("usage: fleet_as.py MODE -- argv...")
    kind, _, rest = spec.partition(":")
    if kind not in ("human", "lane", "roster", "env"):
        sys.exit("bad mode %s" % spec)
    penv = {k: v for k, v in os.environ.items() if k not in IDENT}
    if kind in ("lane", "env"):
        penv["FLEET_ROLE"] = rest.partition(":")[0]
    blob = lambda x: base64.b64encode(json.dumps(x).encode()).decode()
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        os.setsid()
        if os.fork() > 0:
            os._exit(0)
        os.dup2(w, 1)
        os.dup2(w, 2)
        os.close(w)
        os.execve(sys.executable, [sys.executable, os.path.abspath(__file__), "--parent", spec, blob(argv),
                                   blob(dict(os.environ))], penv)
    os.close(w)
    os.waitpid(pid, 0)
    chunks = []
    while True:
        b = os.read(r, 65536)
        if not b:
            break
        chunks.append(b)
    out = b"".join(chunks).decode("utf-8", "replace")
    body, _, rc = out.rpartition(MARK)
    if not _:
        sys.stdout.write(out)
        sys.exit(125)
    sys.stdout.write(body)
    sys.exit(int(rc.strip() or 125))


if __name__ == "__main__":
    main()
