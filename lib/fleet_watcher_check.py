"""The fleet's mesh servers keep the account-dialog watcher alive (lib/fleet_account_dialog.py, which also runs the
usage-limit resume).

`fleet_mesh.py serve` calls check() when it has waited `every` seconds with no MCP message (FLEET_WATCHER_CHECK,
default 60; 0 is never). At most one server of a fleet goes on per `every` seconds: the mtime of
$FLEET_STATE/account-dialog/check.stamp says when the last one did. It starts `fleet_account_dialog.py ensure` and
does not wait for it.
"""
import fcntl
import os
import subprocess
import sys
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ENSURE_MAX = 45  # seconds until `ensure` is ended by its own alarm
_child = None


def own_lane(roster):
    """True when this server runs in the pane its lane has in this FLEET_STATE's roster. A test's server inherits a
    live lane's TMUX, and `ensure` there would open a window on the live fleet's tmux server."""
    e, pane = roster.get(os.environ.get("FLEET_NAME") or ""), os.environ.get("TMUX_PANE")
    return bool(pane) and isinstance(e, dict) and e.get("pane") == pane


def claim(state, every):
    """True for the one server whose turn it is. A stamp dated in the future counts as old."""
    d = os.path.join(state, "account-dialog")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "check.stamp"), "a") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        if os.fstat(f.fileno()).st_size and 0 <= time.time() - os.fstat(f.fileno()).st_mtime < every:
            return False
        f.truncate(0)
        f.write("%d\n" % os.getpid())
        f.flush()
        os.utime(f.name)
    return True


def check(state, roster, every):
    global _child
    if _child and _child.poll() is None:
        return False
    if not own_lane(roster) or not claim(state, every):
        return False
    _child = subprocess.Popen(
        [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fleet_account_dialog.py"),
         "ensure", "--max", str(ENSURE_MAX)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        env=dict(os.environ, FLEET_STATE=state))
    return True
