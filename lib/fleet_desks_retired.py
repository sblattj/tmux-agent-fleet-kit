"""Desks that 1.0 retires (part of issue #505): the record, and where their messages go.

A retired desk is an entry in $FLEET_STATE/desks-off.json with "retired": true, so everything that leaves an off desk
down (desks up, restore, reopen, tick wakes, message delivery) leaves a retired one down too. The entry also has
"prior": the entry that was there before, or null. The desk's roster row and session id stay, so
`fleet update --rollback` can reopen the same session.

Messages to a retired desk, and answers to calls it asked, go to its successor. Python 3.9+.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

RETIRED = ("WATCH", "LEARN", "LISTEN", "BROWSE")


def _mesh():
    import fleet_mesh  # lazy: fleet_mesh calls successor()
    return fleet_mesh


def _off():
    return _mesh()._read_state_json("desks-off.json")


def entry(desk, off=None):
    """The retired record of DESK, or None."""
    if desk not in RETIRED:
        return None
    e = (_off() if off is None else off).get(desk)
    return e if isinstance(e, dict) and e.get("retired") is True else None


def target(desk, roster, off):
    """Who takes over DESK's messages: LISTEN's go to INBOX while it can read them, else to DECIDE."""
    mesh = _mesh()
    if desk in ("WATCH", "BROWSE"):
        return mesh.orch_name()
    if desk == "LISTEN" and "INBOX" in roster and "INBOX" not in off:
        return "INBOX"
    return mesh.desk_name()


def successor(to, roster=None):
    """The lane a message to TO goes to when TO is a retired desk, else None."""
    if to not in RETIRED:
        return None
    off = _off()
    if not entry(to, off):
        return None
    return target(to, _mesh().load_roster() if roster is None else roster, off)


INSTEAD = {"BROWSE": "browser work goes through `fleet browser-job request --text TEXT`"}


def describe(desk, to=None):
    """One line: DESK is retired, who gets its messages and, for BROWSE, the command that replaces it."""
    more = "; " + INSTEAD[desk] if desk in INSTEAD else ""
    return "%s was retired by the move to 1.0; messages to it go to %s%s" % (desk, to or successor(desk) or "ROUTE", more)


def forward(frm, desk, to, text, record_only=False, message_id=None):
    """fleet_mesh.deliver() for a message to retired DESK: TO gets it with a last line that names DESK, and the sender's
    result says where it went. Not the native route: there TO would see the sender's own text without that line."""
    mesh = _mesh()
    call, mesh._MCP_CALL[0] = mesh._MCP_CALL[0], False
    try:
        out = mesh.deliver(frm, to, "%s\n[sent to %s: %s]" % (text, desk, describe(desk, to)), record_only=record_only,
                           message_id=message_id)
    finally:
        mesh._MCP_CALL[0] = call
    return "%s; %s" % (out, describe(desk, to))
