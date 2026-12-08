"""fleet_login_node.py: print the dir of the node the human's login shell finds; exit 1 when there is none (issue #473).

Asks the shell itself ($SHELL, else the account's shell) as a separate child: `SHELL -l -c 'command -v node'`, with a
clean env, no stdin, no terminal and a bound (FLEET_NODE_PROBE_TIMEOUT seconds, default 5). Only one validated
directory comes back. Nothing is sourced into the caller and no other variable is read.
"""
import os
import pwd
import signal
import subprocess
import sys
import tempfile


def node_dir(text):
    """The dir of the last line that is an absolute path to an executable named node (startup files may print more)."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not os.path.isabs(line) or os.path.basename(line) != "node":
            continue
        if os.path.isfile(line) and os.access(line, os.X_OK):
            # fnm hands each shell its own short-lived symlinked dir: keep the dir behind it
            d = os.path.realpath(os.path.dirname(line))
            if ":" not in d and os.access(os.path.join(d, "node"), os.X_OK):
                return d
    return None


def probe(timeout):
    me = pwd.getpwuid(os.getuid())
    shell = os.environ.get("SHELL") or me.pw_shell or "/bin/sh"
    env = {"HOME": os.environ.get("HOME") or me.pw_dir, "USER": me.pw_name, "LOGNAME": me.pw_name, "SHELL": shell,
           "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TERM": "dumb"}
    # a file, not a pipe: a daemon a startup file leaves running would hold a pipe open past the shell's exit
    with tempfile.TemporaryFile() as out:
        try:
            p = subprocess.Popen([shell, "-l", "-c", "command -v node"], stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=subprocess.DEVNULL, env=env, cwd=env["HOME"], start_new_session=True)
        except OSError:
            return None
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.wait()
            return None
        out.seek(0)
        return node_dir(out.read().decode("utf-8", "surrogateescape"))


def main():
    try:
        timeout = float(os.environ.get("FLEET_NODE_PROBE_TIMEOUT") or 5)
    except ValueError:
        timeout = 5.0
    d = probe(timeout)
    if not d:
        return 1
    sys.stdout.buffer.write(os.fsencode(d) + b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
