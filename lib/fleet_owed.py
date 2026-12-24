"""Messages that wait until desks-off.json can be read again (part of issue #505).

While that file is damaged, nobody knows whether WATCH, LEARN, LISTEN or BROWSE is retired, so fleet_mesh.deliver()
refuses a message to them (fleet_desks_retired.Unreadable). A sender that has already recorded its work as done can't send
it again: an auth answer, the end of a side run, the notice that a call was revised. send() keeps such a message in $FLEET_STATE/owed/, one file each, and
flush() delivers it once after the repair. A desk that is down and may be off isn't reopened for a message meanwhile;
wake_later() remembers it, and flush() points it at its inbox unless it turns out to be off.

flush() runs in every `fleet tick` (lib/fleet_tick_hooks.py) and in the call upkeep (lib/fleet_watch.py).
"""
import fcntl
import json
import os
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_desks_retired  # noqa: E402
import fleet_mesh as mesh  # noqa: E402


def owed_dir():
    return os.path.join(mesh.state_dir(), "owed")


def _keep(name, rec):
    mesh._atomic_write(os.path.join(owed_dir(), name + ".json"), json.dumps(rec))


def send(deliver, frm, to, text, record_only=False, reopen=True):
    """deliver(FRM, TO, TEXT), a fleet_mesh.deliver. One refused because desks-off.json can't be read is kept."""
    try:
        more = {"record_only": True} if record_only else {}
        if not reopen:
            more["reopen"] = False
        return deliver(frm, to, text, **more)
    except fleet_desks_retired.Unreadable as e:  # raised before anything is written
        ident = "owed-%020d-%s" % (time.time_ns(), uuid.uuid4().hex[:12])
        _keep(ident, {"id": ident, "from": frm, "to": to, "text": text, "recordOnly": record_only, "reopen": reopen})
        mesh.log("owed %s: %s -> %s waits: %s" % (ident, frm, to, e))
        return "queued (sent once desks-off.json is repaired): %s -> %s" % (frm, to)


def wake_later(desk):
    """DESK has a message in its inbox and wasn't reopened, because it may be off."""
    if not os.path.exists(os.path.join(owed_dir(), "wake-%s.json" % desk)):
        _keep("wake-%s" % desk, {"id": "owed-wake-%s-%s" % (desk, uuid.uuid4().hex[:12]), "wake": desk})


def _settle(rec):
    desk = rec.get("wake")
    if desk is None:
        quiet = bool(rec.get("recordOnly"))
        mesh.deliver(rec["from"], rec["to"], rec["text"], record_only=quiet, message_id=rec["id"], wake_duplicate=not quiet,
                     **({} if rec.get("reopen", True) else {"reopen": False}))
        return
    n = mesh.unread_count(desk)
    if n and str(desk).upper() not in mesh._read_state_json("desks-off.json"):  # `fleet desks on` points an off one at it
        mesh.deliver("fleet", desk, "%d message(s) waited in your inbox while desks-off.json could not be read: run "
                                    "peer_inbox" % n, message_id=rec["id"], wake_duplicate=True)


def flush():
    """Deliver what is owed once the file can be read. Returns one WARN line per message that still can't be delivered."""
    try:
        names = sorted(n for n in os.listdir(owed_dir()) if n.endswith(".json"))
    except FileNotFoundError:
        return []
    if not names or fleet_desks_retired.damage():
        return []
    warns = []
    with open(os.path.join(owed_dir(), "lock"), "a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []  # another tick delivers them now
        for name in names:
            path = os.path.join(owed_dir(), name)
            try:
                with open(path) as f:
                    _settle(json.load(f))
                os.unlink(path)
            except FileNotFoundError:
                continue  # delivered by the run that had the lock before this one
            except fleet_desks_retired.Unreadable:
                break
            except Exception as e:  # noqa: BLE001  one bad record never holds up the others
                warns.append("WARN owed message %s not delivered yet: %s: %s" % (path, type(e).__name__, e))
    return warns
