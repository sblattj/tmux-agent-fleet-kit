"""fleet_login_node.py: print the dir of the node the human's login shell finds; exit 1 when there is none (issue #473).

Asks the shell itself as a separate child: `SHELL -l -c 'echo MARK; command -v node'`, with a clean env, no stdin and no
terminal. $SHELL first, then the account's own shell when it is another one. A plain sh goes last: cron sets
SHELL=/bin/sh without anyone choosing it, and a login sh finds a node on the system-wide PATH (Homebrew's) that the
human's own files put behind another. When neither can be run, /bin/sh is asked. One bound covers both
(FLEET_NODE_PROBE_TIMEOUT seconds, default 5). Only one validated directory comes back. Nothing is sourced into the
caller and no other variable is read. FLEET_ACCOUNT_SHELL stands in for the account's shell (tests).
"""
import math
import os
import pwd
import signal
import subprocess
import sys
import tempfile
import time
import uuid
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

STOP = []  # the signal that asked this process to end


def node_dir(text, mark):
    """The dir of the first line after the marker that is an absolute path to an executable named node. What startup
    files print comes before the marker, with or without a newline at its end (a terminal title escape has none). The
    marker ends its line: an EXIT trap that prints the command text itself has "; command" after it."""
    _, found, answer = text.rpartition(mark + "\n")
    if not found:
        return None
    for line in answer.splitlines():
        line = line.strip()
        if not os.path.isabs(line) or os.path.basename(line) != "node":
            continue
        if os.path.isfile(line) and os.access(line, os.X_OK):
            # fnm hands each shell its own short-lived symlinked dir: keep the dir behind it
            d = os.path.realpath(os.path.dirname(line))
            if ":" not in d and os.access(os.path.join(d, "node"), os.X_OK):
                return d
    return None


def ask(shell, me, until):
    """The node dir `shell` finds, or None: no node, no such shell, not done by `until`, or a signal came."""
    env = {"HOME": os.environ.get("HOME") or me.pw_dir, "USER": me.pw_name, "LOGNAME": me.pw_name, "SHELL": shell,
           "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TERM": "dumb"}
    mark = "fleet-node-" + uuid.uuid4().hex
    # a file, not a pipe: a process a startup file leaves running would hold a pipe open past the shell's exit
    with tempfile.TemporaryFile() as out:
        try:
            p = subprocess.Popen([shell, "-l", "-c", "echo %s; command -v node" % mark], stdin=subprocess.DEVNULL,
                                 stdout=out, stderr=subprocess.DEVNULL, env=env, cwd=env["HOME"], start_new_session=True)
        except OSError:
            return None
        # signals only set STOP, so none can end this process between the start of the child and the kill below
        while p.poll() is None and not STOP and time.monotonic() < until:
            time.sleep(0.02)
        done = p.returncode is not None
        # on every exit, not only a late one: a startup file's background job is in the group too. A child that called
        # setsid itself (a real daemon, such as ssh-agent) has left the group and is out of reach, and so is a job started
        # after `set -m` in a startup file: job control gives it a group of its own.
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
        if not done:
            return None
        out.seek(0)
        return node_dir(out.read().decode("utf-8", "surrogateescape"), mark)


def shells_to_ask(shell, account):
    """$SHELL, then the account's shell; a plain sh after the other one, and no path that can't be run."""
    usable = [s for s in (shell, account) if s and os.path.isfile(s) and os.access(s, os.X_OK)]
    usable.sort(key=lambda s: os.path.basename(s) in ("sh", "dash"))  # a stable sort: else the order stays
    return list(dict.fromkeys(usable)) or ["/bin/sh"]


def probe(timeout):
    me = pwd.getpwuid(os.getuid())
    shells = shells_to_ask(os.environ.get("SHELL"), os.environ.get("FLEET_ACCOUNT_SHELL") or me.pw_shell)
    end = time.monotonic() + timeout
    for s in shells:
        # a first shell that hangs leaves a fifth of the time for the second; one that is only slow should still win
        d = ask(s, me, end if s == shells[-1] else end - timeout / 5)
        if d or STOP:
            return d
    return None


def main():
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:  # nohup stays nohup
            signal.signal(sig, lambda n, _frame: STOP.append(n))
    try:
        timeout = float(os.environ.get("FLEET_NODE_PROBE_TIMEOUT") or 5)
    except ValueError:
        timeout = 0.0
    if not (math.isfinite(timeout) and timeout > 0):  # text, nan, inf, zero or less: there is always a usable limit
        timeout = 5.0
    d = probe(timeout)
    if STOP:  # end by the same signal, so the calling shell sees an interrupt and not "no node"
        signal.signal(STOP[0], signal.SIG_DFL)
        os.kill(os.getpid(), STOP[0])
    if not d:
        return 1
    sys.stdout.buffer.write(os.fsencode(d) + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
