"""Which desks run, for every part of the 1.0 migration. Python 3.9+.

An answer from tmux can come from another server: the update may be typed in a shell that doesn't have the fleet's
FLEET_TMUX_SOCKET. So a desk that tmux doesn't show counts as stopped only when its launch script doesn't run either.
"""

import os
import shlex
import subprocess
import time

import fleet_name_holder as procs
import fleet_pane_owner as owner

RUNNING, STOPPED, CANT_TELL = "running", "stopped", "can't tell"
# Why, for CANT_TELL, and the way out.
UNCLEAR = ("its launch script runs, but the tmux server that answers here does not show it; set FLEET_TMUX_SOCKET to the "
           "name of the fleet's own server, or unset it if that is the default server; if the state directory was moved "
           "while the desk ran, move it back; if no server shows the desk, end the process that runs its script in the "
           "fleet's launch directory, and the CLI under it")
WAITS = (0.5, 1, 2, 4, 0)  # a script may end a moment after its pane
LIMIT = 10  # seconds for all looks and waits together, also with a slow ps: a preview has 20
WAITED = set()  # scripts that outlasted the wait: several parts ask in one preview. Until they are seen running or stopped


def may_have_moved(script, state):
    """This launch script exists and doesn't say that it was written for this state directory."""
    try:
        lines = script.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return False  # a moved directory has it
    except OSError:
        return True
    for line in lines:
        if line.startswith("export ") and " FLEET_STATE=" in line:
            try:
                words = shlex.split(line)
            except ValueError:
                continue
            if any(word.startswith("FLEET_STATE=") and owner.same_dir(word.split("=", 1)[1], state) for word in words):
                return False
    return True


def running_scripts(ctx):
    """The names of this fleet's lanes whose launch script runs, on any tmux server or without a pane.

    Also one whose script is gone, if the state directory may have been moved. Not what a deleted fleet left behind.
    """
    from fleet_update_migration import Refusal  # here, because that module uses this one
    why = None
    try:
        pids = procs.ppid_table(timeout=LIMIT)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        pids, why = {}, f"ps failed: {type(error).__name__}: {error}"
    if os.getpid() not in pids:
        why = why or ("ps listed no process" if not pids else "ps did not list this process")
    elif not procs.procargs(os.getpid()):
        why = "the arguments of this process can't be read"
    if why:  # the reason, so that a refusal that comes and goes says what failed
        raise Refusal(f"cannot tell which desks run: the process list can't be read ({why}); make sure that ps works "
                      "here, then run the update again")
    mine, names = ctx.roots.state / "launch", set()
    for argv, _ in filter(None, map(procs.procargs, pids)):
        if len(argv) == 2 and os.path.basename(argv[0]) == "bash" and argv[1].endswith(".sh"):
            folder, name = os.path.split(argv[1])
            # the script, not its folder: a lane launched from the old path makes the folder again
            gone = os.path.basename(folder) == "launch" and not os.path.exists(argv[1])
            if owner.same_dir(folder, mine) or (gone and may_have_moved(mine / name, ctx.roots.state)):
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
    CANT_TELL: the desk's script runs, and tmux doesn't show its pane as this fleet's. Before something is lost, take it as
    running. Before a pane is closed, refuse. Refuses when the process list is needed and can't be read.
    """
    from fleet_update_migration import Refusal
    state, roster = str(ctx.roots.state), ctx.roster()

    def look():
        try:
            snap = owner.parse(ctx.tmux("list-panes", "-a", "-F", owner.FORMAT))
        except Refusal:
            snap = {}
        found, lost = {}, set()
        for name in names:
            seen = {owner.state(name, pane, snap, state, no_dead=True) for pane in snap
                    if owner.launch_script(snap[pane].start)}  # one that can't be read: the process list decides
            found[name] = RUNNING if owner.OWN in seen else None
            if owner.UNKNOWN in seen:  # its script, from a directory that is gone
                lost.add(name)
        if None in found.values():
            scripts = running_scripts(ctx) | lost
            for name in (name for name in found if not found[name]):
                row = roster.get(name)
                acp = isinstance(row, dict) and row.get("transport") == "acp"
                found[name] = RUNNING if acp and acp_runs(name) else CANT_TELL if name in scripts else STOPPED
        return found

    end = time.monotonic() + LIMIT
    for wait in WAITS:
        began = time.monotonic()
        found = look()
        now = time.monotonic()
        unclear = {(state, name) for name in found if found[name] == CANT_TELL}
        WAITED.difference_update({(state, name) for name in found} - unclear)
        if unclear <= WAITED:
            return found
        if now + wait + (now - began) > end:  # the next look would take as long as this one
            break
        time.sleep(wait)
    WAITED.update(unclear)
    return found
