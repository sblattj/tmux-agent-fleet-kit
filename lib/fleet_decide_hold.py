"""DECIDE holds non-urgent calls while the calendar says busy (issue #633).

  busy_until(now)        the end of the busy block now, or None: no hold. busy.json missing, unreadable, older than
                         FRESH seconds, or now outside every covered window all mean None, so calls show as before.
  urgent(row, until)     a call that shows at once even while busy: an AUTH ask, a call its asker marked urgent (a
                         breakage, decision_open `urgent: true`), or a call whose deadline (TTL end or recheckAfter)
                         falls at or before the block's end, so a hold never outlives a call. An outside-the-fleet call
                         with no deadline shows too.
  make_room(slots, ...)  an urgent call no free slot can take moves a non-urgent card out (the later slot first).
  held(rows, until)      the open call ids a busy block holds.
  wake_after_block(now, send)
                         call upkeep (every 180 s): while a block holds calls, note its end in decide-hold.json; once
                         no block holds them, tell DECIDE once that they are back, so it redraws the pane.

Nothing here persists a hold: the queue recomputes it on every render, so a cancelled meeting or a stale busy.json
lets the calls through on the next redraw. Only a fill holds a call; a card already shown keeps its slot.
"""

import datetime
import json
import os

import fleet_mesh as mesh
import fleet_stale as stale

FRESH = 900  # 3x the 300 s calendar job: past it the calendar answer is stale and nothing is held
MARK = "decide-hold.json"


def busy_until(now=None):
    now = now or stale.utcnow()
    import fleet_calendar as calendar
    try:
        with open(calendar.busy_path(), encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    generated = stale.parse_iso(doc.get("generatedAt")) if isinstance(doc.get("generatedAt"), str) else None
    if generated is None or (now - generated).total_seconds() > FRESH or generated > now + datetime.timedelta(minutes=5):
        return None
    try:
        answer = calendar.answer(doc, at=now.timestamp())
    except (TypeError, ValueError, AttributeError, KeyError):
        return None
    if not (answer.get("covered") and answer.get("busy") and answer.get("until")):
        return None
    until = stale.parse_iso(answer["until"])
    return until if until and until > now else None


def _auth_name():
    return os.environ.get("FLEET_AUTH") or "AUTH"


def urgent(row, until):
    if row.get("urgent") is True:
        return True
    auth = _auth_name()
    askers = getattr(mesh, "decision_askers", None)
    names = [row.get("from"), row.get("source")] + (list(askers(row)) if askers else list(row.get("askers") or []))
    if any(isinstance(name, str) and name.split("@", 1)[0] == auth for name in names):
        return True
    due = stale.due_at(row)
    if due is None:
        return stale.call_kind(row) == "external"
    return due <= until


def make_room(slots, waiting, is_urgent):
    """Put urgent calls that are still waiting into slots held by non-urgent cards, the later slot first."""
    slots = list(slots)
    for cid in [c for c in dict.fromkeys(waiting) if c and c not in slots and is_urgent(c)]:
        free = [i for i in reversed(range(len(slots))) if slots[i] is None or not is_urgent(slots[i])]
        if not free:
            break
        slots[free[0]] = cid
    return slots


def held(rows, until):
    if until is None:
        return set()
    return {row["id"] for row in rows if isinstance(row, dict) and row.get("id") and not urgent(row, until)}


def local_time(t):
    return t.astimezone().strftime("%H:%M")


def footer(count, until):
    calls = "1 call waits" if count == 1 else "%d calls wait" % count
    return "Busy until %s: %s for then. Urgent calls still show." % (local_time(until), calls)


def shown_slots():
    """Calls in the pane's saved slots: shown already, so never held and never announced as back."""
    try:
        with open(os.path.join(mesh.state_dir(), "decisions-queue.json"), encoding="utf-8") as f:
            slots = json.load(f).get("slots")
    except (OSError, ValueError, AttributeError):
        return set()
    return {cid for cid in slots if isinstance(cid, str)} if isinstance(slots, list) else set()


def wake_after_block(now, send, rows=None):
    """One pass for call upkeep. Returns the message sent, or None."""
    path = os.path.join(mesh.state_dir(), MARK)
    rows = [row for row in (mesh.decisions() if rows is None else rows) if stale.is_open(row)]
    until = busy_until(now)
    ids = sorted(held(rows, until) - shown_slots())
    if ids:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"until": stale.iso(until), "held": ids}, f)
        os.replace(path + ".tmp", path)
        return None
    try:
        with open(path, encoding="utf-8") as f:
            mark = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        mark = {}
    was = set(mark.get("held") or []) if isinstance(mark, dict) else set()
    back = sorted((was & {row["id"] for row in rows if row.get("id")}) - shown_slots())
    os.remove(path)  # first, so a refused or failed send never makes every later upkeep pass fail the same way
    if not back:
        return None
    message = ("HELD-CALLS: the busy block is over; %d call(s) held for it are back (%s). "
               "Run fleet decisions queue --receipt and show them." % (len(back), ", ".join(back)))
    send(mesh.desk_name(), message)
    return message
