"""Which tmux server is the fleet's (issue #680), the python twin of lib/fleet_tmux_socket.sh.

ensure() returns the -L socket name ('' = tmux's default socket) and exports it as FLEET_TMUX_SOCKET, so later calls
and child processes agree. Order: FLEET_TMUX_SOCKET when set and non-empty; FLEET_TMUX_SOCKET_LEGACY=1 (an old
default-socket fleet, exported by its lanes and by the shell resolver): the default socket; else a live `-L fleet`
server holding the fleet session; else a live default-socket server holding it; neither: `fleet`. A name is weak
evidence, so the server picked by name must also hold a pane of this fleet's roster (the row's pane id, running that
lane's launch script). When it holds none and one other server does, that one is the fleet's: the default socket,
`-L fleet`, or a socket a live lane's launch script names (a fleet started with FLEET_TMUX_SOCKET=<name> and a sender,
such as a scheduled job or a CLI's MCP server, that has no fleet variables). When both hold the session (a move half
done) it never guesses: it prints a FAIL line on stderr and returns a socket name no server uses, so every
tmux call fails instead of reaching the wrong server. The lookups run with TMUX unset, so a lane's decoy never decides.
"""
import os
import re
import subprocess
import sys

SPLIT = "fleet-socket-split-refused"
_SAVED = re.compile(r"(?:^|\s)FLEET_TMUX_SOCKET=([A-Za-z0-9_.-]+)(?=\s|$)", re.M)
_unsure = [None]  # the socket ensure() last exported with no pane of this fleet behind it


def _has(sock, sess):
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        return subprocess.run(["tmux", "-L", sock, "has-session", "-t", "=" + sess], env=env, timeout=10,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _rows():
    import fleet_pane_owner
    return {n: r for n, r in fleet_pane_owner._roster().items()
            if isinstance(r, dict) and r.get("pane") and r.get("status") not in ("parked", "done")}


def _saved(rows):
    """The sockets the live lanes' launch scripts name, in roster order."""
    import fleet_pane_owner
    out = []
    for name in rows:
        try:
            with open(os.path.join(fleet_pane_owner.state_dir(), "launch", name + ".sh"), errors="replace") as f:
                found = _SAVED.findall(f.read(65536))
        except OSError:
            continue
        out += [s for s in found[:1] if s not in out]
    return out


def _holds(sock, rows):
    """Does the server on `sock` run a roster lane's own launch script in the pane its row records?"""
    import fleet_pane_owner as po
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        p = subprocess.run(["tmux", "-uL", sock or "default", "list-panes", "-a", "-F", po.FORMAT], env=env, timeout=10,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    snap = po.parse(p.stdout.decode("utf-8", "replace")) if p.returncode == 0 else {}
    return any(po.state(n, r["pane"], snap, entry=r) == po.OWN for n, r in rows.items())


def pick():
    """(socket, error): socket '' = the default socket; error is the FAIL text when it can't be told."""
    sock, err, _sure = _pick()
    return sock, err


def _pick():
    """pick() and whether the answer is given or proven (False: a pick by name or by default only)."""
    sock = os.environ.get("FLEET_TMUX_SOCKET") or ""
    if sock == "default":
        return "", None, True
    if sock:
        return sock, None, True
    if os.environ.get("FLEET_TMUX_SOCKET_LEGACY") == "1":
        return "", None, True
    sess = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
    own = os.environ.get("FLEET_TMUX_SOCKET_NAME") or "fleet"
    o, d = _has(own, sess), _has("default", sess)
    if o and d:
        return None, ("FAIL tmux socket: the fleet session %s is on two servers, tmux -L %s and the default socket (a "
                      "move half done?). Pick one: FLEET_TMUX_SOCKET=%s for the new one, FLEET_TMUX_SOCKET=default "
                      "for the old one, or stop the one you do not want (issue #680)" % (sess, own, own)), False
    named = "" if d else own
    rows = _rows()
    if not rows:
        return named, None, False
    if _holds(named, rows):
        return named, None, True
    others = [s for s in dict.fromkeys([own, ""] + ["" if s == "default" else s for s in _saved(rows)]) if s != named]
    holders = [s for s in others if _holds(s, rows)]
    if len(holders) > 1:
        return None, ("FAIL tmux socket: this fleet's lanes run on more than one tmux server (%s). Pick one with "
                      "FLEET_TMUX_SOCKET=<name> (issue #1060)" % ", ".join(s or "default" for s in holders)), False
    return (holders[0], None, True) if holders else (named, None, False)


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


def forget():
    """Drop a pick ensure() made with no pane of this fleet behind it, so the next call (or a child process) looks
    again: a detached waker must not keep a guess made while the server was down. Anything given or proven stays."""
    guess, _unsure[0] = _unsure[0], None
    if guess is not None and os.environ.get("FLEET_TMUX_SOCKET") == guess:  # not one somebody set since
        os.environ.pop("FLEET_TMUX_SOCKET", None)
        if not guess:
            os.environ.pop("FLEET_TMUX_SOCKET_LEGACY", None)


def ensure():
    given = os.environ.get("FLEET_TMUX_SOCKET") or os.environ.get("FLEET_TMUX_SOCKET_LEGACY") == "1"
    sock, err, sure = _pick()
    if err:
        print(err, file=sys.stderr)
        sock = SPLIT
    if not given:
        _unsure[0] = None if sure else sock
    os.environ["FLEET_TMUX_SOCKET"] = sock
    if not sock:
        os.environ["FLEET_TMUX_SOCKET_LEGACY"] = "1"
    return sock


def main(argv):
    """`fleet_tmux_socket.py pick`: the shell twin asks here when the server it picked by name holds no pane of this
    fleet. Prints the socket name, `default` for the default socket; exit 3 with the FAIL line when it can't be told."""
    if argv != ["pick"]:
        print("usage: fleet_tmux_socket.py pick", file=sys.stderr)
        return 2
    sock, err = pick()
    if err:
        print(err, file=sys.stderr)
        return 3
    print(sock or "default")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
