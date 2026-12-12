"""kill_own_tmux (#305): kill a test's OWN private tmux server and prove it is gone.

The Python twin of kill_own_tmux in test/reap_run_procs.sh. It runs `tmux -L SOCKET kill-server` through the `tmux`
on PATH (so the fleet's tmux guard still has its say), then polls for up to `wait` seconds until the server's pid has
exited and no server answers on SOCKET. A server that is still there raises AssertionError with a LEAK line, so a
tearDown or addCleanup that calls it fails the test instead of leaking the server silently. No server on SOCKET is
fine. Never falls back to a pid kill, a full-path tmux or FLEET_TMUX_GUARD=0: a refusal must fail the test, not be
bypassed.

#640: a process of the test that is still running after the kill (anything that runs `new-session` on SOCKET) can
start a new server on the same private socket. SOCKET is the test's own, so a server that answers there with another
pid is killed the same way, by socket, once per new pid, inside the same wait. The LEAK line says which case it was:
the old pid did not exit, or a new server answers on the socket.

    self.addCleanup(kill_own_tmux, self.sock)
"""
import os
import subprocess
import time


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _answering(tmux, sock):
    """The pid of the server that answers on SOCK now, 0 when one answers without saying, None when none does."""
    ls = subprocess.run([tmux, "-L", sock, "list-sessions", "-F", "#{pid}"], capture_output=True, text=True)
    if ls.returncode != 0:
        return None
    first = (ls.stdout.split() or [""])[0]
    return int(first) if first.isdigit() else 0


def kill_own_tmux(*socks, wait=None, tmux="tmux"):
    wait = float(os.environ.get("OWN_TMUX_WAIT", "5")) if wait is None else wait
    leaks = []
    for s in socks:
        if not s:
            continue
        pid = _answering(tmux, s)
        kill = subprocess.run([tmux, "-L", s, "kill-server"], capture_output=True, text=True)
        killed = [pid] if pid is not None else []
        errors = [kill.stderr.strip()] if kill.stderr.strip() else []
        end = time.monotonic() + wait
        while True:
            old = bool(pid) and _alive(pid)
            now = _answering(tmux, s)
            if not old and now is None or time.monotonic() >= end:
                break
            if now is not None and now not in killed:  # a new server on our own socket: kill it by socket too
                again = subprocess.run([tmux, "-L", s, "kill-server"], capture_output=True, text=True)
                killed.append(now)
                if again.stderr.strip():
                    errors.append(again.stderr.strip())
                continue
            time.sleep(0.1)
        old = bool(pid) and _alive(pid)
        now = _answering(tmux, s)
        why = "; ".join(errors) or "no error"
        if old:
            leaks.append("LEAK tmux -L %s (pid %s) is still running after kill-server: %s" % (s, pid, why))
        elif now is not None:
            leaks.append("LEAK tmux -L %s: a new server (pid %s) answers on the socket after kill-server of pid %s"
                         " (%d kill(s) sent): %s" % (s, now or "?", pid or "?", len(killed), why))
    if leaks:
        raise AssertionError("\n".join(leaks))
