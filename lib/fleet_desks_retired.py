"""Desks that 1.0 retires (part of issue #505): the record, and where their messages go.

A retired desk is an entry in $FLEET_STATE/desks-off.json with "retired": true, so everything that leaves an off desk
down (desks up, restore, reopen, tick wakes, message delivery) leaves a retired one down too. The entry also has
"prior": the entry that was there before, or null. The desk's roster row and session id stay, so
`fleet update --rollback` can reopen the same session.

Messages to a retired desk, and answers to calls it asked, go to its successor.

With a desks-off.json that is there but can't be read, nobody knows which desks are off or retired (Unreadable). Until
it is repaired:
  - No command writes the file, so the marks in it aren't lost.
  - `fleet desks up`, restore and a lane launch start only ROUTE and DECIDE, with one WARN. `fleet desks up --only AUTH`
    (or OUTBOX, INBOX) is the human's own word and starts that desk. Nothing starts one of the four old desks.
  - A message to one of the four names is refused. The sender keeps it, a stored answer stays owed, and lib/fleet_owed.py
    keeps what has no other place to wait.
  - A message to a desk that is down and may be off waits in its inbox. It isn't reopened.

On a 1.x kit a desk is also gone when the roster has no row for it (a fleet that never ran it). One with a row and no
record is still in use: the update has not retired it yet, or took that back. Python 3.9+.

  python3 lib/fleet_desks_retired.py gone            the names of the desks that are gone, on one line
  python3 lib/fleet_desks_retired.py start           the same, and with a damaged file a second line, the WARN. The first
                                                     line then has only the desks that are gone without a record
  python3 lib/fleet_desks_retired.py describe DESK   who does its work now
  python3 lib/fleet_desks_retired.py inbox [DESK...]  exit 0 when INBOX runs, given the names in the roles.toml desks line
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

RETIRED = ("WATCH", "LEARN", "LISTEN", "BROWSE")
MAYBE_OFF = RETIRED + ("AUTH", "OUTBOX", "INBOX")  # not started by itself while the file can't be read
EXAMPLE = ('{"INBOX": {"since": "2026-01-01T00:00:00Z", "by": "human", "why": null}, "WATCH": {"since": '
           '"2026-01-01T00:00:00Z", "by": "fleet update", "why": null, "retired": true, "prior": null}}')


class Unreadable(OSError, ValueError):
    """desks-off.json is there but can't be read. Both types, because callers of deliver() catch one or the other."""


def _mesh():
    import fleet_mesh  # lazy: fleet_mesh calls successor()
    return fleet_mesh


def _off():
    return _mesh()._read_state_json("desks-off.json")


def check():
    """Raise Unreadable when desks-off.json is there but can't be read. A missing file means no desk is off."""
    path = os.path.join(_mesh().state_dir(), "desks-off.json")
    try:
        with open(path) as f:
            why = None if isinstance(json.load(f), dict) else "not a JSON object"
    except FileNotFoundError:
        return
    except OSError as e:
        why = e.strerror or type(e).__name__
    except (ValueError, RecursionError):
        why = "not valid JSON"
    if why:
        raise Unreadable("%s can't be read (%s), so it isn't known which desks are off or retired. Repair the file, "
                         "don't delete it: deleting it brings retired desks back" % (path, why))


def damage():
    """Why desks-off.json can't be read, or None. For a caller that goes on without it."""
    try:
        check()
    except Unreadable as e:
        return str(e)
    return None


def warning(why):
    """The one WARN line for WHY (damage())."""
    return ("WARN %s. Until then only ROUTE and DECIDE start by themselves; fleet desks up --only AUTH (or OUTBOX, INBOX) "
            "starts that one. Valid content is one JSON object with a key per desk that is off or retired, like %s"
            % (why, EXAMPLE))


def entry(desk, off=None):
    """The retired record of DESK, or None."""
    if desk not in RETIRED:
        return None
    e = (_off() if off is None else off).get(desk)
    return e if isinstance(e, dict) and e.get("retired") is True else None


def kit_major():
    """The kit's major version. A VERSION that can't be read or isn't X.Y.Z counts as 1.x: every 0.x release ships a
    good one, and on a 1.x kit a damaged one must not bring back the four old desks."""
    try:
        with open(os.path.join(os.path.dirname(HERE), "VERSION"), encoding="utf-8") as f:
            text = f.read().strip()
    except (OSError, ValueError):
        return 1
    return int(text.split(".")[0]) if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", text) else 1


def gone(desk, roster=None, off=None):
    """True when no command may start DESK any more. A recorded desk is gone on any version, as an off desk is.
    Without OFF it reads the file, and raises Unreadable when it can't."""
    if desk not in RETIRED:
        return False
    if off is None:
        check()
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
    """The lane a message to TO goes to when TO is gone, else None. Never raises Unreadable: use check() before a write."""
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


def readdress(desk, text, message_id=None):
    """(lane, text) for a message to DESK: unchanged for a desk that isn't gone, else its successor and the text with a
    last line that names DESK. A message with an id that is already in INBOX's or DECIDE's inbox stays there: LISTEN's
    successor changes when INBOX is turned off or on, and a retry would write a second copy. Raises Unreadable."""
    if desk not in RETIRED:
        return desk, text
    check()
    to = successor(desk)
    if to is None:
        return desk, text
    if desk == "LISTEN" and message_id is not None:
        mesh = _mesh()
        for lane in ("INBOX", mesh.desk_name()):
            if any(row.get("id") == message_id for row in mesh._parse_lines(mesh._inbox_path(lane))):
                to = lane
                break
    return to, "%s\n[sent to %s: %s]" % (text, desk, describe(desk, to))


def forward(frm, desk, text, *, message_id=None, message_key=None, **how):
    """fleet_mesh.deliver() for a message to retired DESK: its successor gets it, and the sender's result says where it
    went. HOW is the rest of deliver()'s arguments, which keep a stored answer to one copy. Not the native route: there
    the successor would see the sender's own text without the line that names DESK."""
    mesh = _mesh()
    to, text = readdress(desk, text, message_key or message_id)
    call, mesh._MCP_CALL[0] = mesh._MCP_CALL[0], False
    try:
        out = mesh.deliver(frm, to, text, message_id=message_id, message_key=message_key, **how)
    finally:
        mesh._MCP_CALL[0] = call
    return "%s; %s" % (out, describe(desk, to))


def main(argv):
    if argv == ["gone"]:
        try:
            print(" ".join(d for d in RETIRED if gone(d)))
        except Unreadable as e:
            print("FAIL %s" % e, file=sys.stderr)
            return 1
        return 0
    if argv == ["start"]:
        why = damage()
        print(" ".join(d for d in RETIRED if gone(d, off={} if why else None)))
        if why:
            print(warning(why))
        return 0
    if len(argv) == 2 and argv[0] == "describe" and argv[1] in RETIRED:
        print(describe(argv[1]))
        return 0
    if argv[:1] == ["inbox"]:
        return 0 if inbox_runs(argv[1:]) else 1
    print("usage: fleet_desks_retired.py gone | start | describe DESK | inbox [DESK...]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
