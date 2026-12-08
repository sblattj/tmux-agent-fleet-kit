"""Which desks run, for every part of the 1.0 migration. Python 3.9+.

An answer from tmux can come from another server: the update may be typed in a shell that doesn't have the fleet's
FLEET_TMUX_SOCKET. So it counts only when at least one roster row's pane on it runs that lane's launch script.
"""

import fleet_pane_owner as owner

RUNNING, STOPPED, CANT_TELL = "running", "stopped", "can't tell"
DOWN = ("parked", "archived", "done")


def desk_states(ctx, rows):
    """{name: RUNNING, STOPPED or CANT_TELL} for roster rows {name: row}, whatever the desks are called.

    CANT_TELL: no tmux, a tmux error, no server, a server that is not proven to be this fleet's, or a start command that can't be
    read. Before something is lost, take it as running. Before a pane is closed, refuse.
    """
    from fleet_update_migration import Refusal  # here, because that module uses this one
    try:
        snap = owner.parse(ctx.tmux("list-panes", "-a", "-F", owner.FORMAT))
    except Refusal:
        snap = {}
    state = str(ctx.roots.state)
    proven = any(isinstance(row, dict) and owner.state(name, row.get("pane"), snap, state) == owner.OWN
                 for name, row in ctx.roster().items())

    def one(name, row):
        pane = owner.state(name, row.get("pane"), snap, state, no_dead=True)
        if pane == owner.OWN:
            return RUNNING  # also when the row says parked
        if row.get("parked") or row.get("status") in DOWN:
            return CANT_TELL if proven and pane == owner.UNKNOWN else STOPPED
        if row.get("transport") == "acp":
            return CANT_TELL  # it runs without a pane
        if not row.get("pane"):
            return STOPPED
        return STOPPED if proven and pane != owner.UNKNOWN else CANT_TELL

    return {name: one(name, row) for name, row in rows.items()}
