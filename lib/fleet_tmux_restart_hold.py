#!/usr/bin/env python3
"""The hold `fleet tmux-socket restart --apply` puts on lane starts (issue #790, from PR #409's #404).

Between the typed confirm and the end of its restore, the restart runner (lib/fleet_tmux_socket_move.sh --restart)
holds $FLEET_STATE/locks/tmux-restart with its pid in `pid`. While that runner lives, nothing but the restart itself may
bring a lane, desk or pane up: a message to a lane whose pane is gone would reopen it, start the new tmux server from
the wrong process (one that may carry the old server's fault) and race the restore. The pattern is #764's desk restart
lock, fleet-wide:

- The restart's own restore runs as a child of the runner, so a process whose ancestors include the runner pid is let
  through. Nothing is passed in the environment: an env token would reach the new server's global environment and every
  lane pane started during the restore, and those lanes could then start things under the hold.
- A message is always held (check --for-message), the runner's own children too: it waits in the inbox, and
  fleet_mesh.restart_follow wakes the lane once the runner is gone.
- A lock whose pid is dead or is no restart runner (a reused pid) holds nothing. A lock dir with no pid file yet holds
  for GRACE_SECS (the runner writes it right after mkdir).

Enforced in bin/fleet (launch, reopen, restore, desks up|on|restart), bin/fleet-lifecycle (reopen --for-message),
fleet_mesh.reopen_or_heal (a message's reopen), and where a pane or server is made: tm_exec and tm_new_pane
(lib/fleet_tmux_pane.sh), fleet_mesh.scoped_tmux_argv and fleet_mesh.tmux_new_pane.

Python 3.8+ stdlib only. CLI:
  check [--for-message]   exit 1 and the reason on stdout while held for this process, else exit 0
  inside                  exit 0 when a live restart runner is an ancestor of this process (its own restore)
  pending                 the runner pid on stdout (-1: lock taken, pid not written yet), exit 1 when none
  tick                    lines for `fleet tick`: a restart running, or a lock left by a runner that is gone
"""
import os
import subprocess
import sys
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

GRACE_SECS = 30
HELD = "fleet tmux-socket restart in progress"  # in every reason; fleet_mesh and fleet_decisions look for it
RUNNER = "fleet_tmux_socket_move.sh"


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "fleet")


def lock_dir():
    return os.path.join(state_dir(), "locks", "tmux-restart")


def _ps(pid, fields, env=None):
    try:
        return subprocess.run(["ps", "-ww", "-o", fields, "-p", str(int(pid))], env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, universal_newlines=True, errors="replace", timeout=15, check=False).stdout.strip()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""


def runs(pid, name):
    """Does pid live with name in its command? After a power cut the pid a lock names can be a later program's. A command
    ps can't tell counts as a yes."""
    try:
        if int(pid) <= 1:
            return False
        out = _ps(pid, "stat=,command=")
        if out:
            return not out.startswith("Z") and name in out
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False
    return True


def is_runner(pid):
    """Is pid a live `fleet_tmux_socket_move.sh --restart` process (never a zombie or a reused pid)?"""
    out = _ps(pid, "stat=,command=")
    return bool(out) and not out.startswith("Z") and RUNNER in out and "--restart" in out


def recorded():
    """(pid, lock dir exists): the pid in the lock (0 when none or unreadable)."""
    d = lock_dir()
    try:
        with open(os.path.join(d, "pid")) as f:
            raw = f.read().strip()
    except OSError:
        return 0, os.path.isdir(d)
    return (int(raw) if raw.isdigit() and int(raw) > 1 else 0), True


def pending():
    """The live runner's pid, -1 for a lock taken under GRACE_SECS ago with no pid written yet, else 0."""
    pid, there = recorded()
    if not there:
        return 0
    if pid:
        return pid if is_runner(pid) else 0
    try:
        age = time.time() - os.stat(lock_dir()).st_mtime
    except OSError:
        return 0
    try:
        grace = float(os.environ.get("FLEET_TMUX_RESTART_GRACE", GRACE_SECS))
    except ValueError:
        grace = GRACE_SECS
    return -1 if age < grace else 0


def ancestor(pid, start=None):
    """Is pid this process (or start) or one of its ancestors? Walks ppid up to 64 steps."""
    cur = os.getpid() if start is None else int(start)
    for _ in range(64):
        if cur == pid:
            return True
        if cur <= 1:
            return False
        nxt = os.getppid() if cur == os.getpid() else _ps(cur, "ppid=")
        try:
            cur = int(nxt)
        except (TypeError, ValueError):
            return False
    return False


def inside():
    pid = pending()
    return pid > 0 and ancestor(pid)


def reason(for_message=False):
    """Why this process must not bring a lane, desk or pane up right now, or None."""
    pid = pending()
    if not pid:
        return None
    if not for_message and pid > 0 and ancestor(pid):
        return None  # the restart's own restore
    who = "runner pid %s" % pid if pid > 0 else "runner pid not written yet"
    if for_message:
        return ("%s (%s): not reopened, the message waits in the inbox and the lane is woken once the restart is "
                "done" % (HELD, who))
    return ("%s (%s): no lane, desk or pane is started until it is done; messages wait in the inboxes" % (HELD, who))


def tick_lines():
    pid, there = recorded()
    if not there:
        return []
    live = pending()
    if live:
        return ["RESTART fleet tmux-socket restart running (runner pid %s): messages to lanes that are down wait in "
                "their inboxes, and no lane, desk or pane is started until it is done" %
                (live if live > 0 else "not written yet")]
    return ["WARN a fleet tmux-socket restart lock is left from a runner that is gone (%s, pid %s): it holds nothing. "
            "The restart's rollback note under $FLEET_STATE/log/ says what to run (fleet restore is safe to rerun)"
            % (lock_dir(), pid or "none")]


def main(argv):
    if argv[:1] == ["check"] and set(argv[1:]) <= {"--for-message"}:
        why = reason(for_message="--for-message" in argv)
        if why:
            print(why)
        return 1 if why else 0
    if argv == ["inside"]:
        return 0 if inside() else 1
    if argv == ["pending"]:
        pid = pending()
        if pid:
            print(pid)
        return 0 if pid else 1
    if argv == ["tick"]:
        for ln in tick_lines():
            print(ln)
        return 0
    print("usage: fleet_tmux_restart_hold.py check [--for-message] | inside | pending | tick", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
