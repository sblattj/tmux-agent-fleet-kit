#!/usr/bin/env python3
"""Find the live process that holds a lane name in THIS fleet (issue #167).

    fleet_name_holder.py --state DIR --name NAME            scan: a claude process with argv elements `-n NAME`
    fleet_name_holder.py --state DIR --name NAME --pid P..  only judge these pids (the sessions/<pid>.json holders)
      --all                every holder, one `PID<TAB>ARGV` line each (ARGV cut to 120 chars), not just the first pid
      --exclude-tree PID   skip PID and its descendants (a desk's own pane, issue #180)
      --claude-home DIR    also judge live pids whose DIR/sessions/<pid>.json has name NAME (issue #5)

Prints the first holder pid (empty when none) and exits 0.

Two fixes over the old `pgrep -f "claude .*-n NAME"`:
  * argv is read as exact elements (Linux /proc/<pid>/cmdline, macOS sysctl KERN_PROCARGS2), so `-n NAME` must be
    two whole elements after a `claude` element. A lane whose prompt merely mentions "claude -n WATCH" no longer
    holds WATCH.
  * a holder is skipped only on positive evidence that it belongs to ANOTHER fleet: its own FLEET_STATE env (when
    the OS lets us read it), or an ancestor lane wrapper `<state>/launch/<lane>.sh` under another state dir. A
    holder we can't attribute (a background session, a CLI that outlived its pane) still counts, as before.
"""
import argparse
import ctypes
import os
import struct
import subprocess
import sys
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records


def _procargs_darwin(pid):
    """(argv, env) from KERN_PROCARGS2; env is [] when the OS hides it."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 4:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        data = buf.raw[: size.value]
    except Exception:
        return None
    argc = struct.unpack_from("i", data, 0)[0]
    rest = data[4:]
    end = rest.find(b"\0")  # exec path, then NUL padding
    if end < 0:
        return None
    i = end
    while i < len(rest) and rest[i] == 0:
        i += 1
    parts = rest[i:].split(b"\0")
    argv = [p.decode("utf-8", "replace") for p in parts[:argc]]
    env = []
    for p in parts[argc:]:
        if not p:
            break
        env.append(p.decode("utf-8", "replace"))
    return argv, env


def procargs(pid):
    if os.path.exists("/proc/%d" % pid):
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        except OSError:
            return None
        env = []
        try:
            with open("/proc/%d/environ" % pid, "rb") as f:
                env = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        except OSError:
            pass
        return argv, env
    if sys.platform == "darwin":
        return _procargs_darwin(pid)
    return None


def ppid_table(timeout=None, *, require_success=False):
    result = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=timeout)
    if require_success and result.returncode:
        return {}
    out = result.stdout
    t = {}
    for line in out.splitlines():
        f = line.split()
        if len(f) == 2 and f[0].isdigit() and f[1].isdigit():
            t[int(f[0])] = int(f[1])
    return t


def canon(d):
    d = d.rstrip("/") or "/"
    try:
        return os.path.realpath(d)
    except OSError:
        return d


def holds_name(argv, name):
    """`-n NAME` (or --name NAME / --name=NAME) as whole elements, after an element that is the claude CLI."""
    seen_claude = False
    for i, a in enumerate(argv):
        if os.path.basename(a) == "claude":
            seen_claude = True
            continue
        if not seen_claude:
            continue
        if a in ("-n", "--name") and i + 1 < len(argv) and argv[i + 1] == name:
            return True
        if a == "--name=" + name:
            return True
    return False


def wrapper_state(argv):
    """The state dir of a lane wrapper `bash <state>/launch/<lane>.sh`, else None."""
    for a in argv[1:3]:
        d, b = os.path.split(a)
        if b.endswith(".sh") and os.path.basename(d) == "launch":
            return os.path.dirname(d)
    return None


def other_fleet(pid, state, ppids, args_of):
    """True only on positive evidence that pid belongs to a fleet whose state dir is not `state`."""
    pa = args_of(pid)
    if pa:
        for kv in pa[1]:
            if kv.startswith("FLEET_STATE=") and kv != "FLEET_STATE=":  # an empty one is no state dir, as in bin/fleet
                return canon(kv[len("FLEET_STATE="):]) != state
    p, hops = ppids.get(pid), 0
    while p and p > 1 and hops < 32:
        pa = args_of(p)
        if pa:
            ws = wrapper_state(pa[0])
            if ws:  # only the wrapper's argv is exact; an ancestor's env may belong to whoever started the shell
                return canon(ws) != state
        p, hops = ppids.get(p), hops + 1
    return False


def under(pid, root, ppids):
    p, hops = pid, 0
    while p and hops < 64:
        if p == root:
            return True
        p, hops = ppids.get(p), hops + 1
    return False


def describe(argv):
    """The holder's command line for a message: the program (and a script it runs) by basename, then the arguments,
    cut to 120 chars, so `bash /long/tmp/path/claude -n DECIDE` reads `bash claude -n DECIDE`."""
    if not argv:
        return ""
    head = [os.path.basename(argv[0])]
    rest = argv[1:]
    if rest and "/" in rest[0] and not rest[0].startswith("-"):
        head.append(os.path.basename(rest[0]))
        rest = rest[1:]
    s = " ".join(" ".join(head + rest).split())
    return s if len(s) <= 120 else s[:117] + "..."


def session_pids(home, name):
    """Processes that Claude Code's session records in home call NAME. A record older than its process is a crash's
    leftover whose number was used again, so it names nobody."""
    import glob
    import json
    import fleet_desk_adopt as adoption
    out = []
    for f in glob.glob(os.path.join(home, "sessions", "*.json")):
        try:
            with open(f) as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        p = d.get("pid") if isinstance(d, dict) else None
        if isinstance(d, dict) and d.get("name") == name and isinstance(p, int) and p > 0:
            start = adoption.proc_start(p)
            try:
                if start is None or os.stat(f).st_mtime >= start - adoption.RECORD_SLACK:
                    out.append(p)
            except OSError:
                continue
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--pid", type=int, nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--exclude-tree", type=int)
    ap.add_argument("--claude-home")
    a = ap.parse_args()
    state = canon(a.state)
    ppids = ppid_table()
    cache = {}

    def args_of(p):
        if p not in cache:
            cache[p] = procargs(p)
        return cache[p]

    me = {os.getpid(), os.getppid()}
    if a.pid is not None:
        cands = [p for p in a.pid if p in ppids]
    else:
        cands = []
        for p in sorted(ppids):
            if p in me:
                continue
            pa = args_of(p)
            if pa and holds_name(pa[0], a.name):
                cands.append(p)
    if a.claude_home:
        cands += [p for p in session_pids(a.claude_home, a.name) if p in ppids and p not in cands]
    for p in cands:
        if a.exclude_tree and under(p, a.exclude_tree, ppids):
            continue
        if not other_fleet(p, state, ppids, args_of):
            if not a.all:
                print(p)
                return 0
            pa = args_of(p)
            print("%d\t%s" % (p, describe(pa[0]) if pa else "(argv unreadable)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
