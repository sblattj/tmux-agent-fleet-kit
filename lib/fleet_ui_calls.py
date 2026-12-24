#!/usr/bin/env python3
"""GET /api/v1/calls and POST /api/v1/calls/<id>/answer (docs/ui/api-v1.md, refs #124). Owner: build lane api-calls-auth.

calls lists the open rows of decisions.jsonl, oldest first, with their options parsed into cards, and what the
Snooze, Retry and Notify buttons need (#985). answer types the human's short answer into the decide desk's pane through
fleet_ui_input.type_input, the same path as /input. This module never writes decisions.jsonl or decisions-log.jsonl:
DECIDE records the answer as it does for anything the human types (Q339), and the buttons post to the older page's own
routes (/decide/api/*, lib/fleet_decisions.py). Python 3.9+ stdlib only. Reads state through ctx (ctx.state, ctx.mesh),
except tools(), which asks fleet_decisions and so needs ctx.state to be this process's FLEET_STATE, as in the hub."""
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
    """(stem, [{letter, text, rec, downside, impact}]): the stored options, else the ones written inline in the question."""
    import fleet_decisions
    import fleet_mesh
    question, raw = fleet_decisions.question_options(row)
    opts = []
    for o in fleet_mesh.option_list({"options": list(raw)}):
        opts.append({"letter": o["letter"], "text": o["text"], "rec": bool(o.get("rec")),
                     "downside": o.get("downside") or None, "impact": o.get("impact") or None})
    return question, opts


def _num(cid):
    return cid[1:] if cid[:1] in ("Q", "q") else cid


def _card(row):
    """One call card. Issue #140: openedAt, refreshedAt, ageText ('asked 3h ago, not refreshed' or 'STALE: ...'),
    stale (past its TTL), ttl, dueAt and the pinned subject ('acme/widget#12 @ abc1234 (open)'). version (#989) is the one
    `fleet decisions pick --version` checks; answer() checks it too."""
    import fleet_mesh
    import fleet_stale
    cid = str(row.get("id") or "")
    question, opts = _options(row)
    info = fleet_stale.age_info(dict(row, status=row.get("status") or "open"))
    return {"id": cid, "num": _num(cid), "from": row.get("from"), "at": row.get("at"), "question": question,
            "summary": fleet_mesh.call_summary(row),  # issue #996: null when the asker gave none
            "options": opts, "openedAt": info["openedAt"], "refreshedAt": info["refreshedAt"],
            "ageText": info["text"], "stale": info["stale"], "ttl": info["ttl"], "dueAt": info["dueAt"],
            "subject": fleet_mesh.subject_text(row.get("subject")) or None,
            "sourceTag": fleet_mesh.source_tag(row) or None,
            "version": fleet_mesh.decision_version(row),
            "policy": row.get("policy") or None}  # issue #552: the PR action policy row that prefilled the rec


def _latest(rows):
    """Every call by id; a later row for the same id wins."""
    return {row["id"]: row for row in rows}


def open_rows(ctx):
    """The open decisions.jsonl rows, oldest first (by at, then file order)."""
    latest = _latest(ctx.mesh.decisions(path=ctx.path("decisions.jsonl")))
    rows = [row for row in latest.values() if row.get("status") == "open"]
    return sorted(rows, key=lambda row: row.get("at") or "")


def _allow(card):
    """What the older page lets the human do on this card (lib/decisions-ui.html, card())."""
    if card.get("conflict"):
        return ["snooze"]
    if card.get("factsChanged"):
        return ["snooze", "refuse"]
    return list(card.get("allow") or [])


def tools(ctx):
    """(open cards by id, {"snoozed", "snoozedCalls", "snoozePresets", "notify", "retries"}) from the functions
    behind the older page (#985, #1069)."""
    import fleet_decisions
    import fleet_table
    cards = fleet_decisions.open_cards(include_snoozed=True)[0]
    away = fleet_decisions.snoozed_calls(cards)
    retries = [{"id": c["id"], "question": c.get("question") or "", "verbatim": c.get("verbatim") or "",
                "relayedTo": c["relayedTo"], "badge": c["badge"]}
               for c in fleet_decisions.called_list() if c["retry"]]
    return ({c["id"]: c for c in cards},
            {"snoozed": len(away), "snoozedCalls": away, "snoozePresets": list(fleet_table.SNOOZE_PRESETS),
             "notify": bool(fleet_decisions.load_config().get("notify", True)), "retries": retries})


def _labelled(ctx, rows):
    """The cards of the open `rows`, each with its label (#1052): the shared one, null when it can't be made. Listing
    them counts no showing; the client reports what was on screen (POST /decide/api/shown)."""
    import fleet_call_shown
    labels = fleet_call_shown.labels(rows, ctx.mesh.decisions(path=ctx.path("decisions.jsonl")))
    return [dict(_card(r), callLabel=labels.get(r["id"])) for r in rows]


def calls(ctx):
    """(200, {"decide", "calls": [...]} and what tools() gives) per api-v1.md "Calls (DECIDE)". A store that tools() can't
    read costs the buttons, never the cards."""
    out = {"decide": decide_desk(ctx), "calls": _labelled(ctx, open_rows(ctx))}
    try:
        cards, extra = tools(ctx)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        ctx.mesh.log("ui calls: no Snooze, Refresh, Retry or Notify buttons: %s: %s" % (type(e).__name__, e))
        return 200, out
    out["calls"] = [dict(c, allow=_allow(cards.get(c["id"]) or {}),
                         topic=(cards.get(c["id"]) or {}).get("topic") or "") for c in out["calls"]
                    if not (cards.get(c["id"]) or {}).get("snoozedUntil")]
    out.update(extra)
    return 200, out


def answer(ctx, cid, letter, text, version=None):
    """Type <num><letter> or '<id>: <text>' into the decide desk's pane via fleet_ui_input.type_input.

    version is the one on the card the human clicked (#989). A call that changed or closed since is a 409 stale_version
    and nothing is typed. The check and the typing run under the store's lock, so no writer can change the call between
    them. Without a version (an older client) only the id and the letter are checked, as before."""
    api = _api()
    if version is not None and (not isinstance(version, str) or not version):
        raise api.ApiError(400, "bad_body", "version must be the version of the card that was shown")
    if letter is not None and not isinstance(letter, str):
        raise api.ApiError(400, "bad_letter", "letter must be a string")
    if text is not None and not isinstance(text, str):
        raise api.ApiError(400, "bad_body", "text must be a string")
    path = ctx.path("decisions.jsonl")

    def type_now(rows):
        typed = _typed(api, ctx, _latest(rows).get(cid), cid, letter, text, version)
        import fleet_ui_input
        status, out = fleet_ui_input.type_input(ctx, decide_desk(ctx), typed, True)
        return status, dict(out or {}, typed=typed)

    if version is None:
        return type_now(ctx.mesh.decisions(path=path))
    return ctx.mesh._with_decisions(type_now, write=False, path=path)


def _typed(api, ctx, row, cid, letter, text, version):
    """What the answer types, or an ApiError when the call or the answer does not hold."""
    is_open = row is not None and row.get("status") == "open"
    if version is not None and row is not None and not (is_open and version == ctx.mesh.decision_version(row)):
        raise api.ApiError(409, "stale_version", "%s %s since this card was shown. Nothing was typed."
                           % (cid, "changed" if is_open else "was closed"))
    if not is_open:
        raise api.ApiError(404, "no_call", "%s is not an open call" % cid)
    card = _card(row)
    letter = (letter or "").strip().lower()
    text = " ".join((text or "").split())
    if letter:
        if letter not in [o["letter"] for o in card["options"]]:
            raise api.ApiError(400, "bad_letter", "%s has no option %s" % (cid, letter))
        return "%s%s" % (card["num"], letter)
    if text:
        return "%s: %s" % (card["id"], text)
    raise api.ApiError(400, "empty", "give a letter or a text answer")
