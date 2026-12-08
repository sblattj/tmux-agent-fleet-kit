#!/usr/bin/env python3
"""GET /api/v1/auth (docs/ui/api-v1.md, refs #124). Owner: build lane api-calls-auth.

Reads $FLEET_STATE/auth/auth-log.jsonl (through ctx.state) and never writes it (Q341):
  banner    the newest number-shown row whose sign-in has no later ended (or slot-broken) row and is younger than
            FLEET_UI_BANNER_SEC (default 300), else null
  signin    the newest started row with no later ended (or slot-broken) row, else null
  openAsks  the count of open asks (fleet_auth.open_asks over the same rows)
Python 3.9+ stdlib only."""
import datetime
import json
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

STUBS = ()
ENDS = ("ended", "slot-broken")  # a broken slot ends its sign-in, as in fleet_auth (sign-in spans and statuses)
BANNER_SEC_DEFAULT = 300


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def banner_sec():
    try:
        return max(0, int(os.environ.get("FLEET_UI_BANNER_SEC") or BANNER_SEC_DEFAULT))
    except ValueError:
        return BANNER_SEC_DEFAULT


def _parse(s):
    try:
        t = datetime.datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)  # auth log rows are written in UTC


def read_rows(ctx):
    rows = []
    try:
        with open(ctx.path("auth", "auth-log.jsonl"), encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    rows.append(r)
    except (FileNotFoundError, NotADirectoryError):
        pass
    return rows


def _ended_after(rows, i, rid):
    return any(r.get("event") in ENDS and r.get("id") == rid for r in rows[i + 1:])


def _started(rows, i, rid):
    """The newest started row for rid at or before index i (its for and what), or {}."""
    for r in reversed(rows[:i + 1]):
        if r.get("event") == "started" and r.get("id") == rid:
            return r
    return {}


def signin(rows):
    for i in range(len(rows) - 1, -1, -1):
        r = rows[i]
        if r.get("event") == "started" and r.get("id") and not _ended_after(rows, i, r["id"]):
            return {"id": r["id"], "for": r.get("for"), "what": r.get("what"), "at": r.get("at")}
    return None


def banner(rows, now=None, max_age=None):
    """The newest number-shown row, while its sign-in is in progress and the number is fresh; else None."""
    now = now or _now()
    max_age = banner_sec() if max_age is None else max_age
    for i in range(len(rows) - 1, -1, -1):
        r = rows[i]
        if r.get("event") != "number-shown":
            continue
        rid = r.get("id")
        t = _parse(r.get("at"))
        if not rid or t is None or _ended_after(rows, i, rid) or (now - t).total_seconds() > max_age:
            return None
        st = _started(rows, i, rid)
        return {"id": rid, "match": None if r.get("match") is None else str(r.get("match")),
                "for": r.get("for") or st.get("for"), "what": r.get("what") or st.get("what"), "at": r.get("at")}
    return None


def auth(ctx):
    """(200, {"banner", "signin", "openAsks"}) per api-v1.md "Sign-in banner (AUTH)"."""
    import fleet_auth
    rows = read_rows(ctx)
    return 200, {"banner": banner(rows), "openAsks": len(fleet_auth.open_asks(rows)), "signin": signin(rows)}
