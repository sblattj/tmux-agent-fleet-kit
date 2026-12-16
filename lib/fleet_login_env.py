"""fleet_login_env.py: read a named allowlist of variables from the human's own shell (issue #845).

A tmux lane's pane gets the fleet tmux server's global environment, frozen when the server started. A variable the
human changed in their shell files since then (CDP_BROWSER_APP moved to another browser, say) never reaches a new lane.
The launcher asks the shell for the allowlisted names at each tmux start and exports what it gets into the lane script.

Usage:
  fleet_login_env.py keys                 the allowlist in force, one name per line (FLEET_LOGIN_ENV, else DEFAULT)
  fleet_login_env.py probe                ok, then one NAME=VALUE line per allowlisted name the shell sets; or fail REASON
                                          (exit 1). A name the shell leaves unset prints nothing.

The shell runs as a separate child: `SHELL -l -i -c '...'`, interactive as well as login, because a box often sets
these in its rc file (.zshrc, .bashrc), which a login-only shell skips. Clean env (HOME, USER, LOGNAME, SHELL, a system
PATH, TERM=dumb): the caller is usually a desk that holds the stale value, and a profile line like ${X:-default} would
hand it back; the lane's ZDOTDIR and BASH_ENV point at the kit's shims. No stdin, no terminal, output to a file and
parsed only after a marker, the whole process group killed at the end. $SHELL, then the account's shell, then /bin/sh,
as fleet_login_node.py (#473). One bound covers all: FLEET_LOGIN_ENV_TIMEOUT seconds, default 5.

FLEET_LOGIN_ENV: names split on spaces or commas; unset means DEFAULT; empty or `off` means none. Names the kit sets
or resolves itself (PATH, HOME, TMUX*, ZDOTDIR, BASH_ENV, FLEET_*, the per-CLI config homes, ...) are refused with a
warning on stderr. A value holding a newline is skipped with a warning: the output is one line per name.
"""
import math
import os
import pwd
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fleet_login_node import shells_to_ask  # noqa: E402

# CDP_BASE is left out on purpose: a caller that sets it (a test, a second browser) would be pointed back at the
# human's own browser. Add it with FLEET_LOGIN_ENV when the shell files are where it lives.
DEFAULT = ("CDP_BROWSER_APP",)
NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# the kit sets these in the lane script or reads them from the server on purpose (launch_config_env, browser_preflight)
REFUSED = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "SHLVL", "TERM", "ZDOTDIR", "BASH_ENV",
           "BROWSER", "GH_BROWSER", "TMPDIR", "TMUX_TMPDIR", "CODEX_HOME", "KIRO_HOME", "XDG_CONFIG_HOME",
           "OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT", "OPENCODE_DISABLE_PROJECT_CONFIG",
           "CLAUDE_CONFIG_DIR", "OTEL_RESOURCE_ATTRIBUTES"}
STOP = []


def keys(raw=None, warn=None):
    """The allowlist: FLEET_LOGIN_ENV (spaces or commas), DEFAULT when unset, none when empty or off."""
    raw = os.environ.get("FLEET_LOGIN_ENV") if raw is None else raw
    if raw is None:
        return list(DEFAULT)
    out = []
    for k in raw.replace(",", " ").split():
        if k == "off":
            return []
        if not NAME.match(k) or k in REFUSED or k.startswith(("FLEET_", "TMUX")):
            if warn:
                warn("WARN FLEET_LOGIN_ENV: %s is not a name the launcher takes from the shell; skipped" % k)
            continue
        if k not in out:
            out.append(k)
    return out


def script(names, mark):
    """POSIX sh for zsh, bash and sh alike: the marker, then NAME=VALUE for each name that is set."""
    parts = ["printf '%%s\\n' %s" % mark]
    for k in names:
        parts.append("if [ -n \"${%s+x}\" ]; then printf '%%s=%%s\\n' %s \"$%s\"; fi" % (k, k, k))
    parts.append("printf '%%s\\n' %s-end" % mark)
    return "; ".join(parts)


def parse(text, mark, names, warn=None):
    """{name: value} from the lines between the last marker line and its end line, or None when either is missing."""
    _, found, answer = text.rpartition(mark + "\n")
    if not found or (mark + "-end") not in answer:
        return None
    body = answer.split(mark + "-end", 1)[0]
    got, last = {}, None
    for line in body.split("\n"):
        k, eq, v = line.partition("=")
        if eq and k in names and k not in got:
            got[k] = v
            last = k
        elif line and last is not None:  # a value with a newline in it: drop it, one line per name
            if warn:
                warn("WARN FLEET_LOGIN_ENV: %s from the shell holds a newline; the lane keeps the server's value" % last)
            got.pop(last, None)
            last = None
    return got


def ask(shell, me, names, until):
    env = {"HOME": os.environ.get("HOME") or me.pw_dir, "USER": me.pw_name, "LOGNAME": me.pw_name, "SHELL": shell,
           "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TERM": "dumb"}
    mark = "fleet-login-env-" + uuid.uuid4().hex
    with tempfile.TemporaryFile() as out:
        try:
            p = subprocess.Popen([shell, "-l", "-i", "-c", script(names, mark)], stdin=subprocess.DEVNULL,
                                 stdout=out, stderr=subprocess.DEVNULL, env=env, cwd=env["HOME"],
                                 start_new_session=True)
        except OSError:
            return None
        while p.poll() is None and not STOP and time.monotonic() < until:
            time.sleep(0.02)
        done = p.returncode is not None
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        p.wait()
        if not done:
            return None
        out.seek(0)
        return parse(out.read().decode("utf-8", "surrogateescape"), mark, names, warn)


def warn(msg):
    sys.stderr.write(msg + "\n")


def probe(names, timeout):
    me = pwd.getpwuid(os.getuid())
    shells = shells_to_ask(os.environ.get("SHELL"), os.environ.get("FLEET_ACCOUNT_SHELL") or me.pw_shell)
    end = time.monotonic() + timeout
    for s in shells:
        got = ask(s, me, names, end if s == shells[-1] else end - timeout / 5)
        if got is not None or STOP:
            return got
    return None


def main(argv):
    if len(argv) != 2 or argv[1] not in ("keys", "probe"):
        warn(__doc__.split("\n\n")[1])
        return 2
    names = keys(warn=warn)
    if argv[1] == "keys":
        sys.stdout.write("".join(k + "\n" for k in names))
        return 0
    if not names:
        sys.stdout.write("ok\n")
        return 0
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) != signal.SIG_IGN:
            signal.signal(sig, lambda n, _frame: STOP.append(n))
    try:
        timeout = float(os.environ.get("FLEET_LOGIN_ENV_TIMEOUT") or 5)
    except ValueError:
        timeout = 0.0
    if not (math.isfinite(timeout) and timeout > 0):
        timeout = 5.0
    got = probe(names, timeout)
    if STOP:
        signal.signal(STOP[0], signal.SIG_DFL)
        os.kill(os.getpid(), STOP[0])
    if got is None:
        sys.stdout.write("fail no shell answered within %g s\n" % timeout)
        return 1
    sys.stdout.write("ok\n" + "".join("%s=%s\n" % (k, got[k]) for k in names if k in got))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
