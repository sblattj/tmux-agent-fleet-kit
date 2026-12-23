#!/usr/bin/env python3
"""fleet login-start on|off|status: start the fleet when you sign in to macOS (issue #1053). Off until you turn it on.

  on      writes a LaunchAgent that runs `fleet start --at-sign-in --once` at each sign-in. It takes effect at the next
          sign-in and starts nothing now.
  off     removes it. A fleet that runs goes on running.
  status  says on or off (exit 0 either way), and what is wrong with an entry that can't work.

At sign-in: after fleet prepare-restart it runs fleet restore. A fleet that is paused stays paused and nothing starts.
Otherwise the desks that ran come back, then the schedule and the relay agent. Log: log/start-at-sign-in.log in the state
directory. Only macOS has it: on Windows the kit's setup registers its own start at sign-in, and on Linux your init system
can run the same command.

FLEET_LAUNCH_AGENTS_DIR (another folder for the entry) and FLEET_LOGIN_START_SYSTEM are for tests. Python 3.8+ stdlib only.
"""
import argparse
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_overnight_agents as agents  # noqa: E402

LABEL = "com.tmux-agent-fleet-kit.login-start"
# where this fleet lives; a sign-in starts with none of them. Never the lane's own name or role
KEEP = ("FLEET_STATE", "FLEET_CONFIG_DIR", "FLEET_TMUX_SESSION", "FLEET_TMUX_SOCKET", "FLEET_CLAUDE_HOME", "FLEET_CLAUDE_BIN",
        "FLEET_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "LANG")
PER_SESSION = ("fnm_multishells", "/tmp/", "/var/folders/", "/.codex/tmp/")  # PATH entries that are gone after a restart


def system():
    return os.environ.get("FLEET_LOGIN_START_SYSTEM") or platform.system()


def plist_path():
    d = os.environ.get("FLEET_LAUNCH_AGENTS_DIR") or os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents")
    return os.path.join(d, LABEL + ".plist")


def is_on():
    return system() == "Darwin" and os.path.exists(plist_path()) and not problems()


def fleet_bin():
    """The path that lives on through an update: the fleet on PATH when it is this kit, else this kit's own."""
    own = os.path.join(os.path.dirname(HERE), "bin", "fleet")
    found = shutil.which("fleet")
    return found if found and os.path.realpath(found) == os.path.realpath(own) else own


def stable_path(text):
    out = []
    for d in (text or "").split(os.pathsep):
        if os.path.isabs(d) and d not in out and not any(x in d + "/" for x in PER_SESSION):
            out.append(d)
    return os.pathsep.join(out + [d for d in ("/usr/bin", "/bin", "/usr/sbin", "/sbin") if d not in out])


def entry():
    env = {k: os.environ[k] for k in KEEP if os.environ.get(k)}
    env["PATH"] = stable_path(os.environ.get("PATH"))
    return {"Label": LABEL, "ProgramArguments": ["/bin/bash", fleet_bin(), "start", "--at-sign-in", "--once"], "RunAtLoad": True,
            "LimitLoadToSessionType": "Aqua", "ProcessType": "Interactive",
            "AbandonProcessGroup": True,  # else launchd ends the tmux server with the job that started it
            "EnvironmentVariables": env}


def problems():
    d = agents._read_plist(plist_path())
    if d is None:
        return ["%s can't be read" % plist_path()]
    args = d.get("ProgramArguments")
    if not (isinstance(args, list) and len(args) > 1 and all(isinstance(x, str) for x in args)):
        return ["it names no command"]
    return [] if os.path.isfile(args[1]) else ["%s is not there any more" % args[1]]


def switched_off():
    """macOS keeps its own switch per entry (System Settings, Login Items). Read only; False when it can't be read."""
    if os.environ.get("FLEET_LAUNCH_AGENTS_DIR"):
        return False
    try:
        p = subprocess.run(["launchctl", "print-disabled", "gui/%d" % os.getuid()], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return agents.parse_launchctl_disabled(p.stdout).get(LABEL) is True


def cmd_on():
    p = plist_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + LABEL, dir=os.path.dirname(p))
    try:
        with os.fdopen(fd, "wb") as f:
            plistlib.dump(entry(), f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except BaseException:
        os.unlink(tmp)
        raise
    print("OK login-start is on: the fleet starts at your next sign-in. Nothing was started now.")
    print("  entry: %s" % p)
    if switched_off():
        print("WARN macOS has it switched off: System Settings, General, Login Items and Extensions, allow it there")
    return 0


def cmd_off():
    try:
        os.unlink(plist_path())
        print("OK login-start is off: nothing starts at sign-in. A fleet that runs goes on.")
    except FileNotFoundError:
        print("OK login-start was off already")
    return 0


def cmd_status():
    if not os.path.lexists(plist_path()):
        print("login-start: off (the default). fleet login-start on turns it on.")
        return 0
    bad = problems()
    if bad:
        print("login-start: on, but it can't work: %s. fleet login-start on writes it again." % "; ".join(bad))
    elif switched_off():
        print("login-start: on, but macOS has it switched off (System Settings, General, Login Items and Extensions)")
    else:
        print("login-start: on (%s)" % plist_path())
    return 0


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet login-start", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("on", "off", "status"), nargs="?", default="status")
    a = ap.parse_args(argv)
    if system() != "Darwin":
        print("login-start: only macOS has it. On Windows the kit's setup starts the fleet at sign-in by itself; on Linux let "
              "your init system run: fleet start --at-sign-in")
        return 0 if a.what == "status" else 1
    return {"on": cmd_on, "off": cmd_off, "status": cmd_status}[a.what]()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
