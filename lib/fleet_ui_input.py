#!/usr/bin/env python3
"""screen, input, keys and tell (docs/ui/api-v1.md, refs #124). Owner: build lane api-input. Scaffold stub: every function in
STUBS answers 501 until the lane implements it and drops it from STUBS. Keep the signatures (lib/fleet_ui_api.py).
Python 3.8+ stdlib only. Read state only through ctx (ctx.state, ctx.projects, ctx.mesh)."""

STUBS = ("screen", "type_input", "keys", "tell")


def screen(ctx, name, lines):
    """(200, {"lane", "pane", "cols", "rows", "cursor", "text", "at"}) per api-v1.md "Raw terminal"."""
    raise NotImplementedError


def type_input(ctx, name, text, submit):
    """(200, {"ok": True, "detail"}) or ApiError 409 busy / 404 / 422 / 400, per api-v1.md "Input".
    fleet_ui_calls.answer calls this with the decide desk's name."""
    raise NotImplementedError


def keys(ctx, name, keys):
    """(200, {"ok": True}) or ApiError 400 bad_key, per api-v1.md "POST .../keys"."""
    raise NotImplementedError


def tell(ctx, lane, text):
    """(200, {"ok": True, "detail"}): a mesh message from the human to ROUTE, per api-v1.md "Tell ROUTE"."""
    raise NotImplementedError
