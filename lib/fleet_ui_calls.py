#!/usr/bin/env python3
"""GET /api/v1/calls and POST /api/v1/calls/<id>/answer (docs/ui/api-v1.md, refs #124). Owner: build lane api-calls-auth.

calls lists the open rows of decisions.jsonl, oldest first, with their options parsed into cards. answer types the
human's short answer into the decide desk's pane through fleet_ui_input.type_input, the same path as /input. This
module never writes decisions.jsonl or decisions-log.jsonl: DECIDE records the answer as it does for anything the
human types (Q339). Python 3.8+ stdlib only. Reads state only through ctx (ctx.state, ctx.mesh)."""
import json
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

STUBS = ()


def _api():
    import fleet_ui_api
    return fleet_ui_api


def _read_jsonl(path):
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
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


def _read_roster(ctx):
    try:
        with open(ctx.path("roster.json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def decide_desk(ctx):
    """The roster name filling the decide slot: role decide, preferring status live, then the newest at (api-v1.md
    "Lanes and desks"). Falls back to $FLEET_DECIDE or DECIDE when the roster has no decide entry."""
    best = None
    for key, e in _read_roster(ctx).items():
        if not isinstance(e, dict) or e.get("role") != "decide":
            continue
        rank = (e.get("status") == "live", str(e.get("at") or ""))
        if best is None or rank > best[0]:
            best = (rank, e.get("name") or key)
    return best[1] if best else ctx.mesh.desk_name()


def _options(row):
    """(stem, [{letter, text, rec, downside}]): the stored options, else the ones written inline in the question."""
    import fleet_decisions
    import fleet_mesh
    question = str(row.get("question") or "")
    raw = row.get("options") or []
    if not raw:
        stem, inline = fleet_decisions.split_inline(question)
        if inline:
            question, raw = stem, inline
    opts = []
    for o in fleet_mesh.option_list({"options": list(raw)}):
        opts.append({"letter": o["letter"], "text": o["text"], "rec": bool(o.get("rec")),
                     "downside": o.get("downside") or None})
    return question, opts


def _num(cid):
    return cid[1:] if cid[:1] in ("Q", "q") else cid


def _card(row):
    """One call card. Issue #140: openedAt, refreshedAt, ageText ('asked 3h ago, not refreshed' or 'STALE: ...'),
    stale (past its TTL), ttl, dueAt and the pinned subject ('acme/widget#12 @ abc1234 (open)')."""
    import fleet_mesh
    import fleet_stale
    cid = str(row.get("id") or "")
    question, opts = _options(row)
    info = fleet_stale.age_info(dict(row, status=row.get("status") or "open"))
    return {"id": cid, "num": _num(cid), "from": row.get("from"), "at": row.get("at"), "question": question,
            "options": opts, "openedAt": info["openedAt"], "refreshedAt": info["refreshedAt"],
            "ageText": info["text"], "stale": info["stale"], "ttl": info["ttl"], "dueAt": info["dueAt"],
            "subject": fleet_mesh.subject_text(row.get("subject")) or None,
            "sourceTag": fleet_mesh.source_tag(row) or None}


def open_rows(ctx):
    """The open decisions.jsonl rows, oldest first (by at, then file order). A later row for the same id wins."""
    latest = {}
    order = []
    for r in _read_jsonl(ctx.path("decisions.jsonl")):
        cid = r.get("id")
        if not cid:
            continue
        if cid not in latest:
            order.append(cid)
        latest[cid] = r
    rows = [latest[c] for c in order if latest[c].get("status") == "open"]
    idx = {id(r): i for i, r in enumerate(rows)}
    return sorted(rows, key=lambda r: (str(r.get("at") or ""), idx[id(r)]))


def calls(ctx):
    """(200, {"decide", "calls": [...]}) per api-v1.md "Calls (DECIDE)"."""
    return 200, {"decide": decide_desk(ctx), "calls": [_card(r) for r in open_rows(ctx)]}


def answer(ctx, cid, letter, text):
    """Type <num><letter> or '<id>: <text>' into the decide desk's pane via fleet_ui_input.type_input."""
    api = _api()
    row = next((r for r in open_rows(ctx) if str(r.get("id")) == cid), None)
    if row is None:
        raise api.ApiError(404, "no_call", "%s is not an open call" % cid)
    if letter is not None and not isinstance(letter, str):
        raise api.ApiError(400, "bad_letter", "letter must be a string")
    if text is not None and not isinstance(text, str):
        raise api.ApiError(400, "bad_body", "text must be a string")
    card = _card(row)
    letter = (letter or "").strip().lower()
    text = " ".join((text or "").split())
    if letter:
        if letter not in [o["letter"] for o in card["options"]]:
            raise api.ApiError(400, "bad_letter", "%s has no option %s" % (cid, letter))
        typed = "%s%s" % (card["num"], letter)
    elif text:
        typed = "%s: %s" % (card["id"], text)
    else:
        raise api.ApiError(400, "empty", "give a letter or a text answer")
    import fleet_ui_input
    status, out = fleet_ui_input.type_input(ctx, decide_desk(ctx), typed, True)
    out = dict(out or {})
    out["typed"] = typed
    return status, out
