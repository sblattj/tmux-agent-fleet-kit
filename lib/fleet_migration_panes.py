"""Which desks run, for every part of the 1.0 migration. Python 3.9+.

An answer from tmux can come from another server: the update may be typed in a shell that doesn't have the fleet's
FLEET_TMUX_SOCKET. So a desk that tmux doesn't show counts as stopped only when its launch script doesn't run either.
"""

import os
import subprocess
import time

import fleet_name_holder as procs
import fleet_pane_owner as owner

RUNNING, STOPPED, CANT_TELL = "running", "stopped", "can't tell"
# Why, for CANT_TELL, and the way out.
UNCLEAR = ("its launch script runs, but the tmux server that answers here does not show it; set FLEET_TMUX_SOCKET to the "
           "name of the fleet's own server, or unset it if that is the default server; if no server shows the desk, end the "
           "process that runs its script in the fleet's launch directory, and the CLI under it")
WAITS = (0.5, 1, 2, 4, 0)  # a script may end a moment after its pane
WAITED = set()  # scripts that outlasted all of WAITS: several parts ask in one preview, which has 20 seconds


def running_scripts(ctx):
    """The names of this fleet's lanes whose launch script runs, on any tmux server or without a pane."""
    from fleet_update_migration import Refusal  # here, because that module uses this one
    try:
        pids = procs.ppid_table()
    except (OSError, ValueError, subprocess.SubprocessError):
        pids = {}
    if os.getpid() not in pids or not procs.procargs(os.getpid()):
        raise Refusal("cannot tell which desks run: the process list can't be read; make sure that ps works here, "
                      "then run the update again")
    mine, names = os.path.realpath(ctx.roots.state / "launch"), set()
    for argv, _ in filter(None, map(procs.procargs, pids)):
        if len(argv) == 2 and os.path.basename(argv[0]) == "bash" and argv[1].endswith(".sh"):
            folder, name = os.path.split(argv[1])
            if os.path.realpath(folder) == mine:
                names.add(name[:-len(".sh")])  # the whole file name: never a prefix
    return names


def acp_runs(name):
    """From the records of a lane without a pane. One that can't be confirmed counts as running."""
    import fleet_acp_host
    try:
        return fleet_acp_host.end(name, check=True)[0] != 3
    except (OSError, ValueError, subprocess.SubprocessError):
        return True


def desk_states(ctx, names):
    """{name: RUNNING, STOPPED or CANT_TELL} for lane names, also for one without a roster row or with a damaged one.

    What the row says about the pane or about parking is not used: both can be wrong while the desk runs.
    CANT_TELL: the desk's script runs, and tmux doesn't show its pane. Before something is lost, take it as running. Before
    a pane is closed, refuse. Refuses when the process list is needed and can't be read.
    """
    from fleet_update_migration import Refusal
    state, roster = str(ctx.roots.state), ctx.roster()

    def look():
        try:
            snap = owner.parse(ctx.tmux("list-panes", "-a", "-F", owner.FORMAT))
        except Refusal:
            snap = {}
        found = {name: RUNNING if any(owner.state(name, pane, snap, state, no_dead=True) == owner.OWN for pane in snap)
                 else None for name in names}
        if None in found.values():
            scripts = running_scripts(ctx)
            for name in (name for name in found if not found[name]):
                row = roster.get(name)
                acp = isinstance(row, dict) and row.get("transport") == "acp"
                found[name] = RUNNING if acp and acp_runs(name) else CANT_TELL if name in scripts else STOPPED
        return found

    for wait in WAITS:
        found = look()
        unclear = {(state, name) for name in found if found[name] == CANT_TELL}
        if unclear <= WAITED:
            break
        time.sleep(wait)
    else:
        WAITED.update(unclear)
    return found
