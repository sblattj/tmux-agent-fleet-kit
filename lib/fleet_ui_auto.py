#!/usr/bin/env python3
"""The WATCH/LEARN/LISTEN automation switch for the UI (issue #142). The state lives in fleet_auto ($FLEET_STATE/auto.json);
this module is the one place the hub (GET/POST /api/v1/auto) and the standalone WATCH and LEARN pages (GET/POST
/api/auto) read and flip it, so they cannot drift.

  states(desks=None)              {"desks": [fleet_auto.state(d), ...]}  (watch, learn, listen, or the one named)
  flip(body, only=None)           POST body {"desk": "watch"|"learn"|"listen"|"all", "on": bool, "for": "2h"?} -> same shape
                                  `only` pins a standalone page to its own desk (a body naming another desk is a 400)

Every flip is by "ui". Bad input raises ValueError (the callers answer 400). Python 3.8+ stdlib only.
"""
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_auto  # noqa: E402

BY = "ui"
CHOICES = ("watch", "learn", "listen", "all")


def states(desks=None):
    return {"desks": [fleet_auto.state(d) for d in (desks or fleet_auto.DESKS)]}


def flip(body, only=None):
    if not isinstance(body, dict):
        raise ValueError("the body must be a JSON object")
    desk = body.get("desk", only)
    if desk not in CHOICES or (only and desk != only):
        raise ValueError("desk must be %s" % (only if only else "watch, learn, listen or all"))
    on = body.get("on")
    if not isinstance(on, bool):
        raise ValueError("on must be true or false")
    for_ = body.get("for")
    if for_ is not None and not isinstance(for_, str):
        raise ValueError("for must be a string like 30m, 2h or 1d")
    return {"desks": fleet_auto.set_auto(desk, on, for_=for_ or None, by=BY)}


# fleet_ui_api route functions: (status, body)
def auto(ctx):
    return 200, states()


def set_auto(ctx, body):
    from fleet_ui_api import ApiError
    try:
        return 200, flip(body)
    except ValueError as e:
        raise ApiError(400, "bad_body", str(e))
