#!/usr/bin/env python3
"""GET /api/v1/auth (docs/ui/api-v1.md, refs #124). Owner: build lane api-calls-auth. Scaffold stub: every function in
STUBS answers 501 until the lane implements it and drops it from STUBS. Keep the signatures (lib/fleet_ui_api.py).
Python 3.8+ stdlib only. Read state only through ctx (ctx.state, ctx.projects, ctx.mesh)."""

STUBS = ("auth",)


def auth(ctx):
    """(200, {"banner", "signin", "openAsks"}) per api-v1.md "Sign-in banner (AUTH)"."""
    raise NotImplementedError
