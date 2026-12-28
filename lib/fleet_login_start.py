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

Two fleets of one user (#1137): the first entry keeps the plain name; another fleet's, told apart by FLEET_STATE, gets a
name of its own, so on and off never touch each other's.

FLEET_LAUNCH_AGENTS_DIR (another folder for the entry) and FLEET_LOGIN_START_SYSTEM are for tests. Python 3.8+ stdlib only.
"""
import argparse
import glob
import hashlib
import os
import platform
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_overnight_agents as agents  # noqa: E402
import fleet_tmux_restart_hold as rh  # noqa: E402

LABEL = "com.tmux-agent-fleet-kit.login-start"
# where this fleet lives; a sign-in starts with none of them. Never the lane's own name or role
KEEP = ("FLEET_STATE", "FLEET_CONFIG_DIR", "FLEET_TMUX_SESSION", "FLEET_TMUX_SOCKET", "FLEET_CLAUDE_HOME", "FLEET_CLAUDE_BIN",
        "FLEET_DIR", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "LANG")
PER_SESSION = ("fnm_multishells", "/tmp/", "/var/folders/", "/.codex/tmp/")  # PATH entries that are gone after a restart


def system():
    return os.environ.get("FLEET_LOGIN_START_SYSTEM") or platform.system()


def plist_path(replace_gone=False):
    """This fleet's entry: the one that names its FLEET_STATE. Without one: the plain name, or a name of its own when the
    plain one is another fleet's. replace_gone (on, off): a plain entry whose state folder is gone is taken over."""
    d, mine = agents_dir(), os.path.realpath(rh.state_dir())
    plain = os.path.join(d, LABEL + ".plist")
    own = os.path.join(d, "%s.%s.plist" % (LABEL, hashlib.sha256(mine.encode()).hexdigest()[:8]))
    if os.path.lexists(own):
        return own
    for path, state in entries():
        if same_dir(state, mine):
            return path
    state = state_of(plain)
    return plain if state is None or (replace_gone and not os.path.isdir(state)) else own


def agents_dir():
    return os.environ.get("FLEET_LAUNCH_AGENTS_DIR") or os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents")


def entries():
    """[(path, FLEET_STATE)] of every fleet's entry."""
    found = [(p, state_of(p)) for p in sorted(glob.glob(os.path.join(glob.escape(agents_dir()), LABEL + ".*")))
             if p.endswith(".plist")]
    return [(p, state) for p, state in found if state is not None]


def state_of(path):
    """The FLEET_STATE an entry starts, or None."""
    env = (agents._read_plist(path) or {}).get("EnvironmentVariables")
    state = env.get("FLEET_STATE") if isinstance(env, dict) else None
    return state if isinstance(state, str) else None


def same_dir(a, b):
    try:
        return os.path.samefile(a, b)  # also when a Mac spells it in another case
    except OSError:
        return os.path.realpath(a) == os.path.realpath(b)


def say_others():
    """Name the entries that are not this fleet's: another fleet's, or this one's from before its folder moved."""
    for path, state in entries():
        if not same_dir(state, rh.state_dir()):
            print("  another entry starts the fleet in %s (%s)" % (state, path))
            print("    only if that was this fleet's folder before a move: FLEET_STATE=%s fleet login-start off"
                  % shlex.quote(state))


def label(path):
    return os.path.basename(path)[:-len(".plist")]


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


def entry(name=LABEL):
    env = {k: os.environ[k] for k in KEEP if os.environ.get(k)}
    env["PATH"] = stable_path(os.environ.get("PATH"))
    return {"Label": name, "ProgramArguments": ["/bin/bash", fleet_bin(), "start", "--at-sign-in", "--once"], "RunAtLoad": True,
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
    return agents.parse_launchctl_disabled(p.stdout).get(label(plist_path())) is True


def cmd_on():
    p = plist_path(replace_gone=True)
    was = state_of(p)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + LABEL, dir=os.path.dirname(p))
    try:
        with os.fdopen(fd, "wb") as f:
            plistlib.dump(entry(label(p)), f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except BaseException:
        os.unlink(tmp)
        raise
    print("OK login-start is on: the fleet starts at your next sign-in. Nothing was started now.")
    print("  entry: %s" % p)
    if was is not None and not same_dir(was, rh.state_dir()):
        print("  it replaces the entry of a fleet whose folder is not there: %s" % was)
    say_others()
    if switched_off():
        print("WARN macOS has it switched off: System Settings, General, Login Items and Extensions, allow it there")
    return 0


def cmd_off():
    ours = {plist_path(replace_gone=True)} | {p for p, state in entries() if same_dir(state, rh.state_dir())}
    removed = 0
    for p in ours:
        try:
            os.unlink(p)
            removed += 1
        except FileNotFoundError:  # never there, or another `off` was first
            pass
    print("OK login-start is off: nothing starts at sign-in. A fleet that runs goes on." if removed else
          "OK login-start was off already")
    say_others()
    return 0


def cmd_status():
    if not os.path.lexists(plist_path()):
        print("login-start: off (the default). fleet login-start on turns it on.")
        say_others()
        return 0
    bad = problems()
    if bad:
        print("login-start: on, but it can't work: %s. fleet login-start on writes it again." % "; ".join(bad))
    elif switched_off():
        print("login-start: on, but macOS has it switched off (System Settings, General, Login Items and Extensions)")
    else:
        print("login-start: on (%s)" % plist_path())
    say_others()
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
