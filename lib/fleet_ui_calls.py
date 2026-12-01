#!/usr/bin/env python3
"""GET /api/v1/calls and POST /api/v1/calls/<id>/answer (docs/ui/api-v1.md, refs #124). Owner: build lane api-calls-auth. Scaffold stub: every function in
STUBS answers 501 until the lane implements it and drops it from STUBS. Keep the signatures (lib/fleet_ui_api.py).
Python 3.8+ stdlib only. Read state only through ctx (ctx.state, ctx.projects, ctx.mesh)."""

STUBS = ("calls", "answer")


def calls(ctx):
    """(200, {"decide", "calls": [...]}) per api-v1.md "Calls (DECIDE)"."""
    raise NotImplementedError


def answer(ctx, cid, letter, text):
    """Type <num><letter> or '<id>: <text>' into the decide desk's pane via fleet_ui_input.type_input."""
    raise NotImplementedError
