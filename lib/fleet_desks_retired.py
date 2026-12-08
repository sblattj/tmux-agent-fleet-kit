"""Desks that 1.0 retires (part of issue #505): the record, and where their messages go.

A retired desk is an entry in $FLEET_STATE/desks-off.json with "retired": true, so everything that leaves an off desk
down (desks up, restore, reopen, tick wakes, message delivery) leaves a retired one down too. The entry also has
"prior": the entry that was there before, or null. The desk's roster row and session id stay, so
`fleet update --rollback` can reopen the same session.

Messages to a retired desk, and answers to calls it asked, go to its successor.

On a 1.x kit a desk is also gone when the roster has no row for it (a fleet that never ran it). One with a row and no
record is still in use: the update has not retired it yet, or took that back. Python 3.9+.

  python3 lib/fleet_desks_retired.py gone            the names of the desks that are gone, on one line
  python3 lib/fleet_desks_retired.py describe DESK   who does its work now
  python3 lib/fleet_desks_retired.py inbox [DESK...]  exit 0 when INBOX runs, given the names in the roles.toml desks line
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


def kit_major():
    try:
        with open(os.path.join(os.path.dirname(HERE), "VERSION")) as f:
            return int(f.read().strip().split(".")[0])
    except (OSError, ValueError):
        return 0


def gone(desk, roster=None, off=None):
    """True when no command may start DESK any more. A recorded desk is gone on any version, as an off desk is."""
    if desk not in RETIRED:
        return False
    if entry(desk, off):
        return True
    return kit_major() >= 1 and desk not in (_mesh().load_roster() if roster is None else roster)


def inbox_runs(desks=None, off=None):
    """Whether a fleet with the 1.x desks runs INBOX. DESKS is its roles.toml desks line, None or empty without one.
    `fleet desks off INBOX` always wins. A 0.x line could leave INBOX out because it was opt-in, so one that names WATCH
    or LISTEN, whose work INBOX does now, starts it. This is only about the desk: it turns on no source."""
    if "INBOX" in (_off() if off is None else off):
        return False
    return not desks or any(d in desks for d in ("INBOX", "WATCH", "LISTEN"))


def target(desk, roster, off):
    """Who takes over DESK's messages: LISTEN's go to INBOX while it can read them, else to DECIDE."""
    mesh = _mesh()
    if desk in ("WATCH", "BROWSE"):
        return mesh.orch_name()
    if desk == "LISTEN" and "INBOX" in roster and "INBOX" not in off:
        return "INBOX"
    return mesh.desk_name()


def successor(to, roster=None):
    """The lane a message to TO goes to when TO is gone, else None."""
    if to not in RETIRED:
        return None
    off = _off()
    roster = _mesh().load_roster() if roster is None else roster
    return target(to, roster, off) if gone(to, roster, off) else None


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


def main(argv):
    if argv == ["gone"]:
        print(" ".join(d for d in RETIRED if gone(d)))
        return 0
    if len(argv) == 2 and argv[0] == "describe" and argv[1] in RETIRED:
        print(describe(argv[1]))
        return 0
    if argv[:1] == ["inbox"]:
        return 0 if inbox_runs(argv[1:]) else 1
    print("usage: fleet_desks_retired.py gone | describe DESK | inbox [DESK...]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
