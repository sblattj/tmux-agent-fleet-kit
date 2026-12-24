"""The timed wake of `fleet sleep --until` (issue #1077): who runs `fleet wake` when the time comes.

Two of them, so that one may die: a waker process, and on macOS a temporary LaunchAgent that looks once a minute, also after
a computer restart. Neither runs while the Mac itself sleeps; both see the time has passed as soon as it is up. Whoever is
first takes the wake: the second one finds the sleep record closed. `fleet wake` removes both, whoever ran it.

Tests: FLEET_LAUNCH_AGENTS_DIR is another folder for the agent, and then launchctl is not called unless FLEET_LAUNCHCTL
names a stand-in. Python 3.8+ stdlib only."""
import os
import plistlib
import signal
import subprocess
import sys

import fleet_login_start as ls
import fleet_overnight_agents as agents
import fleet_pause as fp

LABEL = "com.tmux-agent-fleet-kit.wake."
EVERY = 60


def folder():
    return os.path.dirname(ls.plist_path())


def launchctl(*args):
    """(exit code, output), or None when it must not be called."""
    exe = os.environ.get("FLEET_LAUNCHCTL") or ("" if os.environ.get("FLEET_LAUNCH_AGENTS_DIR") else "launchctl")
    if not exe:
        return None
    try:
        p = subprocess.run([exe] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=30)
        return p.returncode, " ".join(p.stdout.split())[:200]
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)[:200]


def domain():
    return "gui/%d" % os.getuid()


def ours():
    """The labels of this fleet's own wake agents (another fleet's has another state folder)."""
    out = []
    try:
        names = sorted(os.listdir(folder()))
    except OSError:
        return out
    for n in names:
        if n.startswith(LABEL) and n.endswith(".plist"):
            env = (agents._read_plist(os.path.join(folder(), n)) or {}).get("EnvironmentVariables")
            if isinstance(env, dict) and os.path.realpath(str(env.get("FLEET_STATE"))) == os.path.realpath(fp.state_dir()):
                out.append(n[:-6])
    return out


def set_agent(sid):
    """Why there is no agent that survives a computer restart, or None: it is set."""
    if ls.system() != "Darwin":
        return "only macOS has one"
    label = LABEL + sid
    e = ls.entry()
    e.update(Label=label, ProgramArguments=["/bin/bash", ls.fleet_bin(), "sleep", "--agent", sid], StartInterval=EVERY)
    e["EnvironmentVariables"]["FLEET_STATE"] = fp.state_dir()
    p = os.path.join(folder(), label + ".plist")
    try:
        os.makedirs(folder(), exist_ok=True)
        tmp = "%s.tmp.%d" % (p, os.getpid())
        with open(tmp, "wb") as f:
            plistlib.dump(e, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, p)
    except OSError as err:
        return str(err)
    if (launchctl("print", "%s/%s" % (domain(), label)) or (1, ""))[0] == 0:
        return None  # a run before this one loaded it
    got = launchctl("bootstrap", domain(), p)
    if got and got[0]:
        os.unlink(p)
        return "launchctl bootstrap: %s" % (got[1] or "exit %d" % got[0])
    return None


def drop_agents(but=None, own=None):
    """Remove this fleet's wake agents. Returns what could not be removed. OWN: the sleep id of the agent that runs this:
    launchd ends it as it is unloaded, so there the file goes first; else a kill in between would leave it loaded with
    no file to find it by."""
    bad = []
    for label in sorted(set(ours()) | ({LABEL + own} if own else set())):
        if label == LABEL + str(but):
            continue

        def unlink():
            try:
                os.unlink(os.path.join(folder(), label + ".plist"))
            except FileNotFoundError:
                pass
            except OSError as e:
                bad.append("%s: %s" % (label, e))
        if own:
            unlink()
        got = launchctl("bootout", "%s/%s" % (domain(), label))
        if got and got[0] and (launchctl("print", "%s/%s" % (domain(), label)) or (1, ""))[0] == 0:
            bad.append("%s is still loaded (%s). To remove it: launchctl bootout %s/%s" % (label, got[1], domain(), label))
        unlink()
    return bad


def alive(w):
    return isinstance(w, dict) and isinstance(w.get("pid"), int) and fp._alive(w["pid"]) and fp.start_of(w["pid"]) == w.get("start")


def child(args, log, **env):
    """A process of its own that outlives this one, with no lane's name or role."""
    e = {k: v for k, v in os.environ.items() if k not in ("FLEET_ROLE", "FLEET_NAME", "TMUX", "TMUX_PANE")}
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        out = open(log, "a")
    except OSError:  # no log is no reason to do nothing
        out = open(os.devnull, "a")
    with out:
        return subprocess.Popen([sys.executable, os.path.join(fp.HERE, "fleet_sleep.py")] + args, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                                env=dict(e, FLEET_STATE=fp.state_dir(), PYTHONUNBUFFERED="1", **env))


def start_waker(sid, log):
    p = child(["sleep", "--waker", sid], log)
    return {"pid": p.pid, "start": fp.start_of(p.pid)}


def stop_waker(w):
    if alive(w) and w["pid"] != os.getpid():
        try:
            os.kill(w["pid"], signal.SIGTERM)
        except OSError:
            pass
