#!/usr/bin/env python3
"""The short wait before an answer leaves the hub (#1078), so Undo on the decisions page really stops it.

  put(ctx, body)       POST /answers: one call, or a batch as one line. It waits WAIT seconds in the hub.
  undo(ctx, id)        POST /answers/<id>/undo: stops it while it waits; later it only says how far it got.
  settle(ctx, id)      POST /answers/<id>/settle: the human looked, it did not arrive; the call can be answered again.
  entries(ctx)         GET /answers: what waits, what went and what did not.
  step(ctx)            sends what is due and notes what DECIDE recorded. loop() runs it in the hub.
  recover(ctx)         an answer whose hub died while typing it is `unsure`, never typed again by itself.
  claim, close         fleet_ui_calls.answer, which types at once, books its answers here too.

States: waiting -> sending -> typed -> recorded; or undone, not-sent (with the reason), unsure, settled. One ledger file
in the state folder holds them, so a closed page or a restarted hub loses nothing. `sending` is on disk before the first
key, so a version of a call is typed at most once, whichever page or hub asks.

Two locks, always in this order: the decision store's, then the ledger's. Typing happens under the store's lock only, so
undo and entries answer while it runs. Nothing here writes the decision store: DECIDE records. `now` is the clock of the
wait; a call's own age always comes from fleet_stale. Python 3.9+ stdlib only."""
import contextlib
import fcntl
import json
import os
import secrets
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_stale as stale  # noqa: E402
import fleet_ui_calls as ui_calls  # noqa: E402

STUBS = ()
WAIT = 10  # seconds an answer stays in the hub
LATE = 3600  # an answer whose hub was off this long after its time does not leave on its own any more
UNRECORDED = 120  # typed this long ago and still open: the page says so and offers settle()
MAX_TEXT = 32 * 1024  # fleet_ui_input's own limit, said before the wait instead of after it
KEEP = 24 * 3600  # how long a finished answer stays listed
MAX_ITEMS = 60
FILE = "ui-answers.json"
ENDED = ("undone", "recorded", "not-sent", "settled")
NOTHING_TYPED = ("busy", "no_lane", "no_pane", "not_live", "empty", "too_long", "not_an_answer",
                 "decide_typing_off")  # of fleet_ui_input.type_answer
LOOK = "Look at the call in DECIDE before you answer it again."


def _api():
    import fleet_ui_api
    return fleet_ui_api


def _error(status, code, detail):
    return _api().ApiError(status, code, detail)


def path(ctx):
    return ctx.path(FILE)


class Unreadable(Exception):
    pass


# ---------------------------------------------------------------- the ledger

def _read(ctx):
    try:
        with open(path(ctx), encoding="utf-8") as f:
            data = json.load(f)
        got = data["entries"]
        if not isinstance(got, list) or not all(
                isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("state"), str)
                and isinstance(e.get("leaveAt"), (int, float)) and isinstance(e.get("items"), list) for e in got):
            raise ValueError("not a list of answers")
        return got
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Unreadable("The hub can't read its list of waiting answers (%s: %s), so it types none. Answer in DECIDE."
                         % (FILE, e))


@contextlib.contextmanager
def _ledger(ctx):
    """The entries under the ledger's own lock; what the block changed is written when it ends without an error."""
    os.makedirs(ctx.state, exist_ok=True)
    with open(path(ctx) + ".lock", "a") as lock:  # a file of its own: the ledger is replaced on every write
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        rows = _read(ctx)
        before = json.dumps(rows)
        yield rows
        if json.dumps(rows) != before:
            ctx.mesh._atomic_write(path(ctx), json.dumps({"entries": rows}, indent=1) + "\n", private=True)
            folder = os.open(ctx.state, os.O_RDONLY)  # so a power cut can't bring an undone answer back
            try:
                os.fsync(folder)
            except OSError:
                pass  # not every file system can; the file itself is synced
            finally:
                os.close(folder)


@contextlib.contextmanager
def _ledger_or_500(ctx):
    try:
        with _ledger(ctx) as rows:
            yield rows
    except Unreadable as e:
        raise _error(500, "ledger_unreadable", str(e))
    except OSError as e:
        raise _error(500, "ledger_failed", "The hub can't save its list of waiting answers (%s), so nothing changed."
                     % (e.strerror or e))


def _clock(now):
    return time.time() if now is None else now


def _set(entry, state, now, reason=None):
    entry.update(state=state, stateAt=now, reason=reason)


def _find(rows, eid):
    for e in rows:
        if e["id"] == eid:
            return e
    raise _error(404, "no_answer", "The hub has no answer %s" % eid)


def _prune(rows, now):
    rows[:] = [e for e in rows if not (e["state"] in ENDED and now - e.get("stateAt", now) > KEEP)]


def _taken(rows, items):
    """The entry that already answers one of these calls, or None. Once typed, only the version it was typed for is
    taken: a call that was changed since may be answered anew. A joined call is answered by its partner's answer."""
    want = {}
    for i in items:
        want[i["id"]] = i["version"]
        for other in i.get("joined") or []:
            want.setdefault(other, None)
    for e in rows:
        if e["state"] in ENDED:
            continue
        for i in e["items"]:
            for cid in [i["id"]] + list(i.get("joined") or []):
                if cid not in want:
                    continue
                same = cid != i["id"] or want[cid] in (None, i["version"])
                if e["state"] in ("waiting", "sending") or same:
                    return e, cid
    return None


def _refuse_taken(rows, items):
    hit = _taken(rows, items)
    if hit:
        e, cid = hit
        how = {"waiting": "is about to leave", "sending": "is being typed", "typed": "was sent to DECIDE",
               "unsure": "may have reached DECIDE"}[e["state"]]
        raise _error(409, "already_answered", "%s has an answer already: %s %s. Nothing was typed." % (
            cid, e["typed"], how))


def _shown(e, now):
    waits = e["state"] == "waiting"
    return {"id": e["id"], "state": e["state"], "reason": e.get("reason"), "typed": e["typed"],
            "leavesIn": max(0, min(WAIT, int(round(e["leaveAt"] - now)))) if waits else None,
            "at": e["at"], "stateAt": e.get("stateAt"), "ago": max(0, int(now - e.get("stateAt", now))),
            "unrecorded": e["state"] == "typed" and now - e.get("stateAt", now) >= UNRECORDED,
            "items": [{k: i.get(k) for k in ("id", "letter", "text", "says", "summary", "version", "recorded")}
                      for i in e["items"]]}


# ---------------------------------------------------------------- the routes

def _asked(body):
    """The key and the items of a POST /answers body, their types checked."""
    bad = lambda why: _error(400, "bad_body", why)  # noqa: E731
    key, items = body.get("key"), body.get("items")
    if not isinstance(key, str) or not 0 < len(key) <= 100:
        raise bad("key must be a name for this click, so that a repeat of it is one answer")
    if not isinstance(items, list) or not 0 < len(items) <= MAX_ITEMS:
        raise bad("items must list 1 to %d calls" % MAX_ITEMS)
    for i in items:
        if not isinstance(i, dict) or not isinstance(i.get("id"), str):
            raise bad("each item needs the id of a call")
        if not isinstance(i.get("version"), str) or not i["version"]:
            raise bad("%s needs the version of the card that was shown" % i["id"])
        if any(i.get(k) is not None and not isinstance(i[k], str) for k in ("letter", "text")):
            raise bad("%s: letter and text must be strings" % i["id"])
    return key, items


def _same(entry, items):
    """Is this the same request again, not another one under the same key?"""
    norm = lambda i: (i["id"], i["version"], (i.get("letter") or "").strip().lower(),  # noqa: E731
                      "" if (i.get("letter") or "").strip() else " ".join((i.get("text") or "").split()))
    return [norm(i) for i in entry["items"]] == [norm(i) for i in items]


def _batch_faults(ctx, items, rows):
    """[(id, why)] for the calls that may not go in a batch."""
    out, seen = [], set()
    for i in items:
        cid, row = i["id"], rows.get(i["id"])
        if cid in seen:
            out.append((cid, "is in it twice"))
            continue
        joined = row and seen.intersection(row.get("joinedWith") or [])
        seen.add(cid)
        if joined:
            out.append((cid, "is answered together with %s" % sorted(joined)[0]))
        elif row and row.get("status") == "open":
            why = ui_calls.alone_why(ctx, row, rows)
            if not why and (i.get("text") or not i.get("letter")):
                why = "takes only the recommended answer in a batch, not your own words"
            if not why and i["letter"].strip().lower() != ui_calls.recommended(row):
                why = "takes only the recommended answer in a batch"
            if why:
                out.append((cid, why))
    return out


def _item(ctx, i, row, now_utc):
    """What the ledger keeps of one answer: what is typed, and what was true of the call at the click."""
    typed = ui_calls._typed(_api(), ctx, row, i["id"], i.get("letter"), i.get("text"), i["version"])
    letter = (i.get("letter") or "").strip().lower() or None
    says = next((o["text"] for o in ui_calls._options(row)[1] if o["letter"] == letter), None)
    return {"id": i["id"], "letter": letter, "text": None if letter else " ".join((i.get("text") or "").split()),
            "says": says, "summary": ctx.mesh.call_summary(row), "version": i["version"], "typed": typed,
            "joined": list(row.get("joinedWith") or []), "stale": stale.age_info(row, now_utc)["stale"],
            "urgent": bool(ui_calls.urgent_why(row, now_utc))}


def _checked(ctx, items, rows):
    """The ledger items, or an ApiError when one of them can't be answered from here."""
    now_utc = stale.utcnow()
    if len(items) > 1:
        faults = _batch_faults(ctx, items, rows)
        if faults:
            raise _error(409, "not_in_a_batch", "Nothing was sent. " + "; ".join("%s %s" % f for f in faults) + ".")
    out = [_item(ctx, i, rows.get(i["id"]), now_utc) for i in items]
    for i, got in zip(items, out):
        row = rows[got["id"]]
        if stale.facts_changed(row, ctx.state):
            raise _error(409, "facts_changed", "The facts behind %s changed. Nothing was sent; look at it in DECIDE."
                         % got["id"])
        if got["stale"] and i.get("sawStale") is not True:
            raise _error(409, "out_of_date", "%s is out of date. Open it and read it again before you answer."
                         % got["id"])
    return out


def _new(items, key, state, now, wait):
    return {"id": secrets.token_hex(6), "key": key, "state": state, "at": now, "stateAt": now, "leaveAt": now + wait,
            "reason": None, "typed": " ".join(i["typed"] for i in items), "items": items}


def put(ctx, body, now=None):
    """(200, {"entry"}): the answer waits. The same key again is the same answer. The wait starts when it is
    booked: a slow DECIDE can hold the store for longer than the whole wait, and Undo would come too late."""
    key, items = _asked(body if isinstance(body, dict) else {})

    def book(rows):
        with _ledger_or_500(ctx) as ledger:
            at = _clock(now)
            _prune(ledger, at)
            again = next((e for e in ledger if e.get("key") == key), None)
            if again:
                if not _same(again, items):
                    raise _error(409, "key_used", "Another answer has this key already. Nothing was sent.")
                return _shown(again, at)
            _refuse_taken(ledger, items)
            e = _new(_checked(ctx, items, ui_calls._latest(rows)), key, "waiting", at, WAIT)
            _refuse_taken(ledger, e["items"])  # once more with what the store says about joined calls
            if len(e["typed"]) > MAX_TEXT:
                raise _error(400, "too_long", "That is over %d characters. Nothing was sent." % MAX_TEXT)
            ledger.append(e)
            return _shown(e, at)
    return 200, {"entry": ctx.mesh._with_decisions(book, write=False, path=ctx.path("decisions.jsonl"))}


def undo(ctx, eid, now=None):
    now = _clock(now)
    with _ledger_or_500(ctx) as ledger:
        e = _find(ledger, eid)
        if e["state"] == "waiting":
            _set(e, "undone", now)
        return 200, {"ok": True, "undone": e["state"] == "undone", "state": e["state"]}


def settle(ctx, eid, now=None):
    """The human's own word on an answer that may not have arrived, or that they have read the reason it did not go."""
    now = _clock(now)
    with _ledger_or_500(ctx) as ledger:
        e = _find(ledger, eid)
        if e["state"] not in ("unsure", "not-sent", "settled") and not _shown(e, now)["unrecorded"]:
            raise _error(409, "not_settled", {"waiting": "It has not left yet: undo it instead.",
                         "sending": "It is being typed now."}.get(e["state"], "There is nothing to settle here."))
        _set(e, "settled", now, e.get("reason"))
        return 200, {"entry": _shown(e, now)}


def entries(ctx, now=None):
    """(200, {"entries", "wait"}), newest first."""
    now = _clock(now)
    try:
        rows = _read(ctx)  # every write replaces the file, so a read needs no lock
    except Unreadable as e:
        raise _error(500, "ledger_unreadable", str(e))
    return 200, {"wait": WAIT, "entries": [_shown(e, now) for e in reversed(rows)]}


# ---------------------------------------------------------------- answers typed at once (fleet_ui_calls.answer)

def claim(ctx, cid, version, typed, letter, text, joined, now=None):
    """Book an answer that is typed right now, or a 409 when this version of the call has one. Its id."""
    now = _clock(now)
    item = {"id": cid, "letter": letter or None, "text": None if letter else text, "says": None, "summary": None,
            "version": version, "typed": typed, "joined": list(joined or []), "stale": False, "urgent": False}
    with _ledger_or_500(ctx) as ledger:
        _prune(ledger, now)
        _refuse_taken(ledger, [item])
        e = _new([item], None, "sending", now, 0)
        ledger.append(e)
        return e["id"]


def type_booked(ctx, eid, send, now=None):
    """Run `send` for a booked answer and note how it ended. The error it raised goes on to the caller."""
    try:
        out = send()
    except _api().ApiError as e:
        if e.code in NOTHING_TYPED and not e.left:
            _note(ctx, eid, "not-sent", e.detail, now)
        else:
            _note(ctx, eid, "unsure", "%s. %s" % (e.detail.rstrip("."), LOOK), now)
        raise
    except Exception as e:  # never BaseException: a hub that is killed here leaves `sending` for recover()
        _note(ctx, eid, "unsure", "Typing it failed (%s). %s" % (type(e).__name__, LOOK), now)
        raise
    _note(ctx, eid, "typed", None, now)
    return out


def _note(ctx, eid, state, reason, now):
    """close(), but a ledger that can't be written now never hides how the typing itself ended: the entry stays
    `sending` and recover() makes it `unsure` on the hub's next turn."""
    try:
        close(ctx, eid, state, reason, now)
    except _api().ApiError as e:
        ctx.mesh.log("ui answers: %s ended %s, not noted: %s" % (eid, state, e.detail))


def close(ctx, eid, state, reason, now=None):
    now = _clock(now)
    with _ledger_or_500(ctx) as ledger:
        e = _find(ledger, eid)
        if e["state"] == "sending":
            _set(e, state, now, reason)


# ---------------------------------------------------------------- the hub's own turn

def _held_back(ctx, e, rows, now):
    """Why this answer must not leave now, or None. A call that changed, closed, went out of date or became urgent
    since the click is not the one the human answered."""
    if now - e["leaveAt"] > LATE:
        return "The hub was off when this answer should have left. Look at the call and answer again."
    now_utc = stale.utcnow()
    for i in e["items"]:
        row = rows.get(i["id"])
        why = None
        if row is None or row.get("status") != "open":
            why = "was snoozed" if row and row.get("status") == "tabled" else "was closed or answered elsewhere"
        elif ctx.mesh.decision_version(row) != i["version"] or stale.facts_changed(row, ctx.state):
            why = "changed"
        elif set(row.get("joinedWith") or []) - set(i["joined"]):
            why = "was joined with another call"
        elif stale.age_info(row, now_utc)["stale"] and not i["stale"]:
            why = "went out of date"
        elif ui_calls.urgent_why(row, now_utc) and not i["urgent"]:
            why = "became urgent"
        elif len(e["items"]) > 1:
            why = ui_calls.alone_why(ctx, row, rows)
        if why:
            return "%s %s while the answer waited. Nothing was sent; read it again." % (i["id"], why)
    return _not_as_booked(ctx, e, rows)


def _not_as_booked(ctx, e, rows):
    """The line is made again from the stored answers. One that differs from the stored line is not typed."""
    try:
        parts = [ui_calls._typed(_api(), ctx, rows[i["id"]], i["id"], i.get("letter"), i.get("text"), i["version"])
                 for i in e["items"]]
    except _api().ApiError:
        parts = []
    if not parts or parts != [i.get("typed") for i in e["items"]] or " ".join(parts) != e["typed"]:
        return "The stored answer changed while it waited. Nothing was sent; look at the call and answer again."
    return None


def _leave(ctx, eid, now):
    import fleet_ui_input

    def go(rows):
        with _ledger(ctx) as ledger:
            e = next((e for e in ledger if e["id"] == eid), None)
            if e is None or e["state"] != "waiting":
                return
            why = _held_back(ctx, e, ui_calls._latest(rows), now)
            if why:
                return _set(e, "not-sent", now, why)
            _set(e, "sending", now)
        try:
            type_booked(ctx, eid, lambda: fleet_ui_input.type_answer(ctx, ui_calls.decide_desk(ctx), e["typed"]),
                        now)
        except Exception as err:
            ctx.mesh.log("ui answers: %s: %s: %s" % (e["typed"], type(err).__name__, err))
    ctx.mesh._with_decisions(go, write=False, path=ctx.path("decisions.jsonl"))


def _note_recorded(ctx, now):
    rows = ui_calls._latest(ctx.mesh.decisions(path=ctx.path("decisions.jsonl")))
    with _ledger(ctx) as ledger:
        for e in ledger:
            if e["state"] not in ("typed", "unsure"):
                continue
            left = []
            for i in e["items"]:
                row = rows.get(i["id"])
                if row is None or row.get("status") in ("open", "tabled"):  # None: unknown, never "recorded"
                    left.append((i, row))
                else:
                    i["recorded"] = str(row.get("answer") or row.get("status") or "closed")
            if not left:
                _set(e, "recorded", now)
            elif e["state"] == "typed":
                moved = [i["id"] for i, row in left if row and ctx.mesh.decision_version(row) != i["version"]]
                if moved:
                    _set(e, "unsure", now, "%s changed before DECIDE recorded the answer. %s" % (", ".join(moved), LOOK))


def step(ctx, now=None):
    """One turn: type what is due, then see what DECIDE recorded. An unreadable ledger types nothing."""
    now = _clock(now)
    try:
        rows = _read(ctx)
        if any(e["state"] == "sending" for e in rows):
            recover(ctx, now)
        if any(_clock_set_back(e, now) for e in rows):
            with _ledger(ctx) as ledger:
                for e in ledger:
                    if _clock_set_back(e, now):
                        e["leaveAt"] = now + WAIT
        for e in rows:
            if e["state"] == "waiting" and e["leaveAt"] <= now:
                _leave(ctx, e["id"], now)
        if any(e["state"] in ("typed", "unsure") for e in rows):
            _note_recorded(ctx, now)
    except Unreadable:
        return


def _clock_set_back(e, now):
    return e["state"] == "waiting" and e["leaveAt"] - now > WAIT + 1


def recover(ctx, now=None):
    """An answer that is `sending` while nobody types: its hub stopped, or could not write down how it ended. Whoever
    types holds the store's lock from `sending` to the end, so once this has that lock, no one does."""
    now = _clock(now)

    def go(_rows):
        with _ledger(ctx) as ledger:
            for e in ledger:
                if e["state"] == "sending":
                    _set(e, "unsure", now, "The hub lost track while it typed this answer, so it may have arrived. "
                         + LOOK)
    ctx.mesh._with_decisions(go, write=False, path=ctx.path("decisions.jsonl"))


def loop(stop, ctx=None, every=1.0):
    """The hub's thread, until `stop` is set."""
    ctx = ctx or _api().Ctx()
    while not stop.wait(every):
        try:
            step(ctx)
        except Exception as e:  # the next turn tries again; nothing is typed twice, `sending` is on disk
            ctx.mesh.log("ui answers: %s: %s" % (type(e).__name__, e))
