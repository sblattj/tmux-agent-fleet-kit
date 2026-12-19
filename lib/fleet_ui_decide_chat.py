#!/usr/bin/env python3
"""GET /api/v1/decide/chat (docs/ui/api-v1.md "DECIDE chat", issue #988): the decisions desk's chat as cards.

The cards, cursors and patches are lib/fleet_decide_chat.py's, the code behind `fleet decisions chat`. This module adds
what only the hub needs: whether the desk is in a turn now, the read time, and a `rev` that leaves the read time out, so
a poll that finds nothing new answers 304.

Cost: a poll with a cursor stats the roster, the call store and the transcript, and reads the appended bytes. The pane is
read at most once per WORKING_TTL however many clients poll. Reads only; types into nothing. Python 3.9+ stdlib only.
"""
import threading
import time

import fleet_decide_chat
import fleet_pane_owner
import fleet_pane_turn
import fleet_ui_lanes

STUBS = ()

WORKING_TTL = 0.9   # seconds a reading of the desk's pane stands: the client polls every second
MAX_LAG = 16 * 1024 * 1024  # a client further behind than this (a laptop that slept) gets the newest page, not it all

_working, _lock = {}, threading.Lock()


def working(ctx, desk, entry):
    """True while the desk's pane shows a running turn, False when it does not, None when there is no pane of the desk's
    own to read."""
    pane = entry.get("pane")
    if entry.get("status") != "live" or not pane:
        return None
    key = (ctx.state, desk, pane)
    with _lock:  # one reader at a time: a second client waits for this answer instead of asking tmux again
        hit = _working.get(key)
        if hit and time.monotonic() - hit[1] < WORKING_TTL:
            return hit[0]
        snap = fleet_pane_owner.snapshot()
        owned = snap and fleet_pane_owner.state(desk, pane, snap, state_path=ctx.state) in fleet_pane_owner.ALIVE
        text = fleet_ui_lanes._tmux(ctx, "capture-pane", "-p", "-t", pane) if owned else None
        value = None if text is None else fleet_pane_turn.in_turn(text, entry.get("cli"))
        _working.clear()
        _working[key] = (value, time.monotonic())
        return value


def chat(ctx, after=None, before=None, limit=60):
    """(200, the body of `fleet decisions chat --json` plus working, rev and asOf)."""
    import fleet_ui_api
    body = fleet_decide_chat.chat(ctx, after=after, before=before, limit=limit, max_lag=MAX_LAG)
    body["working"] = working(ctx, *fleet_decide_chat.desk_entry(ctx))
    body["rev"] = fleet_ui_api.rev_of(body)
    body["asOf"] = fleet_decide_chat._now_iso()
    return 200, body
