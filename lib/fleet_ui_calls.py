#!/usr/bin/env python3
"""GET /api/v1/calls and POST /api/v1/calls/<id>/answer (docs/ui/api-v1.md, refs #124). Owner: build lane api-calls-auth.

calls lists the open rows of decisions.jsonl, oldest first, with their options parsed into cards, and what the
Snooze, Retry and Notify buttons need (#985). answer types the human's short answer into the decide desk's pane through
fleet_ui_input.type_answer, which types an answer to a call and nothing else. This module never writes decisions.jsonl or decisions-log.jsonl:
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


def _recheck(row):
    """Issue #1073: the parked askers that did not recheck an old call, and the last answer refused as out of date. A
    roster or file that can't be read costs these notes, never the card."""
    import fleet_mesh
    try:
        refused = fleet_mesh.refused_answer_of(row)
        return {"notRechecked": fleet_mesh.not_rechecked(row),
                "refusedAnswer": {"answer": refused["answer"], "at": refused["at"]} if refused else None}
    except (OSError, ValueError, KeyError, RecursionError):
        return {"notRechecked": [], "refusedAnswer": None}


def _card(row):
    """One call card. Issue #140: openedAt, refreshedAt, ageText ('asked 3h ago, not refreshed' or 'STALE: ...'),
    stale (past its TTL), ttl, dueAt and the pinned subject ('acme/widget#12 @ abc1234 (open)'). version (#989) is the one
    `fleet decisions pick --version` checks; answer() checks it too."""
    import fleet_decisions
    import fleet_mesh
    import fleet_stale
    cid = str(row.get("id") or "")
    table = row.get("table") if isinstance(row.get("table"), dict) else {}
    question, opts = _options(row)
    info = fleet_stale.age_info(dict(row, status=row.get("status") or "open"))
    return {"id": cid, "num": _num(cid), "from": row.get("from"), "at": row.get("at"), "question": question,
            "summary": fleet_mesh.call_summary(row),  # issue #996: null when the asker gave none
            "options": opts, "openedAt": info["openedAt"], "refreshedAt": info["refreshedAt"],
            "ageText": info["text"], "stale": info["stale"], "ttl": info["ttl"], "dueAt": info["dueAt"],
            "subject": fleet_mesh.subject_text(row.get("subject")) or None,
            "sourceTag": fleet_mesh.source_tag(row) or None,
            "version": fleet_mesh.decision_version(row),
            "tabled": fleet_decisions.tabled_words(table) if table.get("state") == "returned" else None,  # #1078
            **_recheck(row),
            "policy": row.get("policy") or None}  # issue #552: the PR action policy row that prefilled the rec


def _latest(rows):
    """Every call by id; a later row for the same id wins."""
    return {row["id"]: row for row in rows}


def open_rows(ctx):
    """The open decisions.jsonl rows, oldest first (by at, then file order)."""
    latest = _latest(ctx.mesh.decisions(path=ctx.path("decisions.jsonl")))
    rows = [row for row in latest.values() if row.get("status") == "open"]
    return sorted(rows, key=lambda row: row.get("at") or "")


def _clean(text):
    return " ".join(str(text or "").split())


def recommended(row):
    """The letter the card shows as recommended, or None."""
    return next((o["letter"] for o in _options(row)[1] if o["rec"]), None)


def urgent_why(row, now=None):
    """Why this call needs an answer now, in words, or None: its asker marked it urgent, a sign-in waits, or it is due
    within the half hour the desk itself counts as soon (fleet_calls_table.LC_DUE_SOON). Never a guess (#1078)."""
    import datetime
    import fleet_calls_table
    import fleet_decide_hold
    import fleet_stale
    now = now or fleet_stale.utcnow()
    if row.get("urgent") is True:
        return "marked urgent by its asker"
    due = fleet_stale.due_at(row)
    if due is not None and fleet_decide_hold.urgent(row, datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)):
        return "a sign-in waits on it"  # no due time is that early, so it is an AUTH ask
    left = (due - now).total_seconds() if due else None
    if left is not None and 0 < left <= fleet_calls_table.LC_DUE_SOON:
        return "goes out of date in %s" % fleet_stale.short_dur(left)
    return None


def picks(row):
    """(the asker's letter, DECIDE's letter where the two differ else None): fleet_calls_table.lr_entry's rule."""
    import fleet_calls_table
    got = fleet_calls_table.lr_entry(fleet_calls_table.call_entry(row, roster={}), row)
    return got["rec"], got["deskRec"]


def posting(row):
    """The letters whose pick posts or changes something outside the fleet: the pick path's own test on each option
    the card shows, those written in the question too, and on what its impact line says (fleet_calls_table recPosts)."""
    import fleet_decisions
    import fleet_mesh
    import fleet_stale
    test = fleet_stale.option_irreversible
    return [o["letter"] for o in fleet_mesh.option_list({"options": fleet_decisions.question_options(row)[1]})
            if test(o, row) or (o.get("impact") and not isinstance(o.get("irreversible"), bool)
                                and test({"text": o["impact"]}))]


def alone_why(ctx, row, rows=None):
    """Why this call can't go in a batch, or None. The page and the hub's check (fleet_ui_hold) both ask here (#1078).
    `rows`, the store's rows by id: a joined call takes the same answer, so it has to be fit for a batch as well."""
    why = _alone(ctx, row)
    for other in row.get("joinedWith") or [] if rows is not None and not why else []:
        partner = rows.get(other)
        if not partner or partner.get("status") != "open":
            continue
        unfit = _alone(ctx, partner) or (recommended(partner) != recommended(row) and "has another recommendation")
        if unfit:
            return "is answered together with %s, which %s" % (other, unfit)
    return why


def _alone(ctx, row):
    import fleet_stale
    if ctx.mesh.is_send_call(row):
        return "sends a draft, which only send NUMBER in DECIDE does"
    if not recommended(row):
        return "has no recommendation"
    if fleet_stale.age_info(row)["stale"]:
        return "is out of date"
    if fleet_stale.facts_changed(row, ctx.state):
        return "has facts that changed"
    if posting(row) or row.get("subject") or row.get("external") is True:
        return "can post outside the fleet"
    if ctx.mesh.unchecked_claims(row):
        return "has claims nobody checked"
    if urgent_why(row):
        return "needs a look of its own now"
    if picks(row)[1]:
        return "has two different picks"
    return None


def _waiting_lanes(ctx, rows):
    """{call id: [lane]}: the lanes whose own goal file says that an open call blocks unfinished work."""
    import fleet_calls_table
    roster, out = _read_roster(ctx), {}
    for name in {ctx.mesh.live_name(n, roster) for r in rows for n in ctx.mesh.decision_askers(r) if n}:
        e = roster.get(name)
        path = e.get("goalFile") if isinstance(e, dict) and e.get("status") != "stopped" else None
        if not isinstance(path, str) or not path:
            continue
        goal, key = fleet_calls_table.read_goal(path, set())
        done = {d[k] for d in goal.get("done") or [] for k in ("phase", "step", "id", "gate") if isinstance(d.get(k), str)}
        for item in goal.get(key) or []:
            if (str(item.get("status", "")).lower() in ("open", "waiting", "pending")
                    and any(b not in done for b in item.get("blocks") or [])):
                out.setdefault(item["id"], []).append(name)
    return {cid: sorted(set(names)) for cid, names in out.items()}


def _facts(ctx, row, lanes, rows):
    """What the side list says about a call, by the desk's own rules (#1078)."""
    asker, desk = picks(row)
    return {"now": urgent_why(row), "alone": alone_why(ctx, row, rows), "send": bool(ctx.mesh.is_send_call(row)),
            "posts": posting(row),
            "unchecked": [_clean(t) for t in ctx.mesh.unchecked_claims(row)], "lanes": lanes.get(row["id"]) or [],
            "askerRec": asker, "deskRec": desk, "deskWhy": _clean((row.get("policy") or {}).get("note")) or None,
            "joinedWith": list(row.get("joinedWith") or [])}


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
    stored = ctx.mesh.decisions(path=ctx.path("decisions.jsonl"))
    labels, latest = fleet_call_shown.labels(rows, stored), _latest(stored)
    lanes = _waiting_lanes(ctx, rows)
    return [dict(_card(r), callLabel=labels.get(r["id"]), facts=_facts(ctx, r, lanes, latest)) for r in rows]


def calls(ctx):
    """(200, {"decide", "calls": [...]} and what tools() gives) per api-v1.md "Calls (DECIDE)". A store that tools() can't
    read costs the buttons, never the cards."""
    import fleet_ui_decide_typing
    out = {"decide": decide_desk(ctx), "decideTyping": fleet_ui_decide_typing.is_on(ctx.state), "calls": _labelled(ctx, open_rows(ctx))}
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
    """Type <num><letter> or '<id>: <text>' into the decide desk's pane via fleet_ui_input.type_answer.

    version is the one on the card the human clicked (#989). A call that changed or closed since is a 409 stale_version
    and nothing is typed. The check and the typing run under the store's lock, so no writer can change the call between
    them (and fleet_ui_hold.recover knows that nobody types while it holds that lock). Without a version (an older
    client) only the id and the letter are checked, as before. A version that was
    answered already, here or through the wait (fleet_ui_hold, #1078), is a 409 already_answered."""
    api = _api()
    if version is not None and (not isinstance(version, str) or not version):
        raise api.ApiError(400, "bad_body", "version must be the version of the card that was shown")
    if letter is not None and not isinstance(letter, str):
        raise api.ApiError(400, "bad_letter", "letter must be a string")
    if text is not None and not isinstance(text, str):
        raise api.ApiError(400, "bad_body", "text must be a string")
    path = ctx.path("decisions.jsonl")

    def type_now(rows):
        import fleet_ui_hold
        import fleet_ui_input
        row = _latest(rows).get(cid)
        typed = _typed(api, ctx, row, cid, letter, text, version)
        booked = fleet_ui_hold.claim(ctx, cid, ctx.mesh.decision_version(row), typed, (letter or "").strip().lower(),
                                     _clean(text), row.get("joinedWith"))
        status, out = fleet_ui_hold.type_booked(
            ctx, booked, lambda: fleet_ui_input.type_answer(ctx, decide_desk(ctx), typed))
        return status, dict(out or {}, typed=typed)

    return ctx.mesh._with_decisions(type_now, write=False, path=path)


def _check_words(api, cid, text):
    """400 bad_text for own words that can't go in as they are. Line breaks and tabs become blanks; nothing else is
    changed or taken out."""
    import fleet_ui_words
    if fleet_ui_words.odd(text.replace("\r", " ").replace("\n", " ").replace("\t", " ")):
        raise api.ApiError(400, "bad_text", "Your words for %s hold a character that can't be typed. Nothing was sent."
                           % cid)
    if fleet_ui_words.send_words(text):
        raise api.ApiError(400, "bad_text", fleet_ui_words.SEND)


def _typed(api, ctx, row, cid, letter, text, version):
    """What the answer types, or an ApiError when the call or the answer does not hold."""
    is_open = row is not None and row.get("status") == "open"
    if version is not None and row is not None and not (is_open and version == ctx.mesh.decision_version(row)):
        raise api.ApiError(409, "stale_version", "%s %s since this card was shown. Nothing was typed."
                           % (cid, "changed" if is_open else "was closed"))
    if not is_open:
        raise api.ApiError(404, "no_call", "%s is not an open call" % cid)
    if ctx.mesh.is_send_call(row):
        raise api.ApiError(409, "send_call", "%s sends a draft. In DECIDE's own terminal, type send NUMBER for the card it "
                           "shows. Nothing was sent." % cid)
    card = _card(row)
    letter = (letter or "").strip().lower()
    if not letter:
        _check_words(api, cid, text or "")
    text = " ".join((text or "").split())
    if letter:
        if letter not in [o["letter"] for o in card["options"]]:
            raise api.ApiError(400, "bad_letter", "%s has no option %s" % (cid, letter))
        return "%s%s" % (card["num"], letter)
    if text:
        return "%s: %s" % (card["id"], text)
    raise api.ApiError(400, "empty", "give a letter or a text answer")
