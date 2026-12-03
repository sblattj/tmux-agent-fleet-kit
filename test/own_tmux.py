"""kill_own_tmux (#305): kill a test's OWN private tmux server and prove it is gone.

The Python twin of kill_own_tmux in test/reap_run_procs.sh. It runs `tmux -L SOCKET kill-server` through the `tmux`
on PATH (so the fleet's tmux guard still has its say), then polls the server's pid for up to `wait` seconds. A server
that is still alive (a refused or failed kill) raises AssertionError with a LEAK line, so a tearDown or addCleanup
that calls it fails the test instead of leaking the server silently. No server on SOCKET is fine. Never falls back to
a pid kill, a full-path tmux or FLEET_TMUX_GUARD=0: a refusal must fail the test, not be bypassed.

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


def kill_own_tmux(*socks, wait=None, tmux="tmux"):
    wait = float(os.environ.get("OWN_TMUX_WAIT", "5")) if wait is None else wait
    leaks = []
    for s in socks:
        if not s:
            continue
        ls = subprocess.run([tmux, "-L", s, "list-sessions", "-F", "#{pid}"], capture_output=True, text=True)
        first = (ls.stdout.split() or [""])[0]
        kill = subprocess.run([tmux, "-L", s, "kill-server"], capture_output=True, text=True)
        pid = int(first) if first.isdigit() else None

        def up():
            return (pid is not None and _alive(pid)) or subprocess.run(
                [tmux, "-L", s, "list-sessions"], capture_output=True).returncode == 0

        end = time.monotonic() + wait
        while up() and time.monotonic() < end:
            time.sleep(0.1)
        if up():
            leaks.append("LEAK tmux -L %s (pid %s) is still running after kill-server: %s"
                         % (s, pid or "?", kill.stderr.strip() or "no error"))
    if leaks:
        raise AssertionError("\n".join(leaks))
