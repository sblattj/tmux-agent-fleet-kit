"""Which tmux server is the fleet's (issue #680), the python twin of lib/fleet_tmux_socket.sh.

ensure() returns the -L socket name ('' = tmux's default socket) and exports it as FLEET_TMUX_SOCKET, so later calls
and child processes agree. Order: FLEET_TMUX_SOCKET when set and non-empty; FLEET_TMUX_SOCKET_LEGACY=1 (an old
default-socket fleet, exported by its lanes and by the shell resolver): the default socket; else a live `-L fleet`
server holding the fleet session; else a live default-socket server holding it; neither: `fleet`. When both hold it
(a move half done) it never guesses: it prints a FAIL line on stderr and returns a socket name no server uses, so every
tmux call fails instead of reaching the wrong server. The lookups run with TMUX unset, so a lane's decoy never decides.
"""
import os
import subprocess
import sys

SPLIT = "fleet-socket-split-refused"


def _has(sock, sess):
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        return subprocess.run(["tmux", "-L", sock, "has-session", "-t", "=" + sess], env=env, timeout=10,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pick():
    """(socket, error): socket '' = the default socket; error is the FAIL text when both servers hold the session."""
    sock = os.environ.get("FLEET_TMUX_SOCKET") or ""
    if sock == "default":
        return "", None
    if sock:
        return sock, None
    if os.environ.get("FLEET_TMUX_SOCKET_LEGACY") == "1":
        return "", None
    sess = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    own = os.environ.get("FLEET_TMUX_SOCKET_NAME") or "fleet"
    o, d = _has(own, sess), _has("default", sess)
    if o and d:
        return None, ("FAIL tmux socket: the fleet session %s is on two servers, tmux -L %s and the default socket (a "
                      "move half done?). Pick one: FLEET_TMUX_SOCKET=%s for the new one, FLEET_TMUX_SOCKET=default "
                      "for the old one, or stop the one you do not want (issue #680)" % (sess, own, own))
    if d:
        return "", None
    return own, None


def repick():
    """Issue #723: re-check an old default-socket pick in a process that can outlive a move (the relay agent, a detached
    side run, survives `tmux -L default kill-server`). A pick of the default socket by the legacy mark alone
    (FLEET_TMUX_SOCKET empty, FLEET_TMUX_SOCKET_LEGACY=1, what ensure() and the shell resolver export) moves to the
    fleet's own socket when the default server no longer holds the fleet session and `-L <own>` does; ensure() and every
    child process then use it. An explicit FLEET_TMUX_SOCKET (`default` included) is never changed, and neither is a
    pick with the session still on the default socket or on neither (no guess). Returns the new socket name, or None."""
    if os.environ.get("FLEET_TMUX_SOCKET") or os.environ.get("FLEET_TMUX_SOCKET_LEGACY") != "1":
        return None
    sess = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    own = os.environ.get("FLEET_TMUX_SOCKET_NAME") or "fleet"
    if _has("default", sess) or not _has(own, sess):
        return None
    os.environ.pop("FLEET_TMUX_SOCKET_LEGACY", None)
    os.environ["FLEET_TMUX_SOCKET"] = own
    return own


def ensure():
    sock, err = pick()
    if err:
        print(err, file=sys.stderr)
        sock = SPLIT
    os.environ["FLEET_TMUX_SOCKET"] = sock
    if not sock:
        os.environ["FLEET_TMUX_SOCKET_LEGACY"] = "1"
    return sock
