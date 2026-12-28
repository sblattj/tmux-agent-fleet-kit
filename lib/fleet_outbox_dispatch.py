"""fleet outbox, the dispatch and safety half of the draft auto-refresh (issue #557). lib/fleet_outbox_refresh.py (the
engine) decides that something a draft cites moved; this file decides who re-checks the draft and keeps an approved or
staged draft from going out with old facts.

  dispatch(rows)  the engine's recheck rows, [{"id", "owner", "state", "moved": [{"claim", "kind", "ref", "was", "now",
                  "reason"}]}], each a draft whose cited ref moved ("moved") or whose unsourced claim ran out of time
                  ("expired-no-source"). For each draft:
                    1. A verified or staged draft (so also an approved one) with a moved ref turns stale: a new send
                       revision voids every preview and approval, and the text is never touched. An expired unsourced
                       claim alone leaves the state as it is.
                    2. A re-check message goes to each owner lane (the "from" of the draft and of every text merged into
                       it), through the mesh: a parked or stopped lane is reopened by the delivery. An owner that is no
                       roster lane any more, or whose reopen failed, is replaced by OUTBOX. The kit never starts a lane.
                  The ledger row keeps one "refresh" record: {id, at, round, moved, to, via, stale, delivered, done}.
                  While its done is null, a second call with the same refs changes nothing, and new refs are added and
                  sent again. A message not yet delivered (a run killed mid-reopen) goes out at the next call, also
                  with no rows, so the engine calls dispatch([]) on every check.
  rechecked(m, by, how)
                  the owner answered: fleet outbox add (updated), fleet outbox recheck (unchanged) or fleet outbox
                  drop-ask (drop-asked). Sets done; the engine resets its backoff from it.
  before_verify   fleet outbox verify is refused while a refresh is not answered, and a verify after the answer ends
                  the stale hold. The approval was voided at step 1, so the send needs a new card and a new "send N".
  holds(m, state) fleet outbox sync never moves a draft the refresh made stale back to verified or staged because the
                  chat app still lists it so; only sent or dropped, which record what happened, go through.
  drop-ask        fleet outbox drop-ask ID --reason R opens a call on DECIDE: drop the draft, or keep it and update the
                  text. It is not a send call. The answer goes to the asker, who runs fleet outbox drop ID itself; nothing
                  drops on its own.
"""
import json
import re
import sys
import uuid
import os
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

ob = None
SENDER = "OUTBOX"
NO_SOURCE = "expired-no-source"


class Core:
    """fleet_outbox's globals as attributes. It runs as __main__, so importing it here would make a second copy."""

    def __init__(self, names):
        self.__dict__["names"] = names

    def __getattr__(self, name):
        try:
            return self.names[name]
        except KeyError:
            raise AttributeError(name)


def bind(names):
    global ob
    ob = Core(names)


def living():
    return ob.living


def mesh():
    return ob.living.mesh()


def engine():
    """The engine module when it is loaded, else None. Its hooks are best effort: a fault there never fails a verb."""
    return sys.modules.get("fleet_outbox_refresh")


# ---- the rows ------------------------------------------------------------------------------------------------

def clean_moved(x):
    """One moved entry as plain one-line text. None for an entry with nothing usable in it."""
    if not isinstance(x, dict):
        return None
    cell = living().cell
    out = {k: cell(x.get(k), 200) or None for k in ("claim", "kind", "ref", "was", "now")}
    out["reason"] = NO_SOURCE if x.get("reason") == NO_SOURCE else "moved"
    if out["reason"] == "moved" and not out["ref"]:
        return None
    return out


def key_of(x):
    return (x["reason"], x["claim"], x["kind"], x["ref"], x["now"])


def describe_moved(x):
    if x["reason"] == NO_SOURCE:
        return "claim %s has no source and its time ran out" % (x["claim"] or "?")
    change = " %s -> %s" % (x["was"] or "?", x["now"] or "?") if (x["was"] or x["now"]) else ""
    return "%s%s%s%s" % (x["kind"] + " " if x["kind"] else "", x["ref"], change,
                         " (claim %s)" % x["claim"] if x["claim"] else "")


def roster_lanes():
    try:
        roster = mesh().load_roster()
    except Exception:
        return {}
    return roster if isinstance(roster, dict) else {}


def targets(m, roster):
    """(lanes to message, via, gone owners). Owners come from the ledger, never from the caller."""
    names = living().owners(m)
    lanes = [x for x in names if x != SENDER and isinstance(roster.get(x), dict)]
    gone = [x for x in names if x != SENDER and x not in lanes]
    if lanes:
        return lanes + ([SENDER] if SENDER in names else []), "owner", gone
    return [SENDER], "outbox", gone


def message(m, ref, lane, gone):
    living_ = living()
    mid = m["id"]
    moved = "; ".join(describe_moved(x) for x in ref["moved"])
    parts = ["draft %s (%s, %s, %s) cites something that moved: %s." % (
        living_.cell(mid), living_.cell(m.get("app")) or "no app", living_.cell(m.get("chat"), 80) or "?", m["state"],
        moved)]
    if ref.get("stale"):
        parts.append("It was verified or staged, so it is stale now: any approval is void, and it goes out only after a "
                     "new card and a new send in DECIDE.")
    parts.append("Re-check its claims, then one of: fleet outbox add %s --text-file F with the new text; fleet outbox "
                 "recheck %s when it still holds; fleet outbox drop-ask %s --reason R to ask DECIDE to drop it."
                 % (mid, mid, mid))
    if lane == SENDER and gone:
        parts.append("Its owner %s is not a lane any more, so OUTBOX re-checks it." % living_.cell(", ".join(gone)))
    return "[outbox refresh %s] %s" % (ref["id"], " ".join(parts))


# ---- dispatch ------------------------------------------------------------------------------------------------

def mark(d, row, roster, out):
    """Under the ledger lock: record (or extend) the draft's refresh and turn it stale. Returns the draft id to deliver
    for, or None."""
    mid = row.get("id") if isinstance(row, dict) else None
    res = {"id": mid, "to": [], "via": None, "stale": False, "skipped": None}
    out.append(res)
    if not isinstance(mid, str) or not ob.ID_RE.match(mid):
        res["skipped"] = "bad id"
        return None
    if mid in d.damaged:
        res["skipped"] = "damaged ledger row"
        return None
    m = living().host_of(d, d.get(mid))
    if not m:
        res["skipped"] = "not in the outbox"
        return None
    res["id"] = m["id"]
    if m["state"] not in ob.OPEN:
        res["skipped"] = "draft is %s" % m["state"]
        return None
    if ob.snapshot_active(m):
        res["skipped"] = "being sent; offer it again at the next check"
        return None
    moved = [x for x in map(clean_moved, row.get("moved") or []) if x]
    if not moved:
        res["skipped"] = "nothing moved"
        return None
    ref = m.get("refresh") if isinstance(m.get("refresh"), dict) else None
    if ref and ref.get("done") is None:
        new = [x for x in moved if key_of(x) not in {key_of(y) for y in ref["moved"]}]
        if not new:
            res.update(to=list(ref["to"]), via=ref["via"], stale=bool(ref.get("stale")), skipped="already pending")
            return m["id"] if None in ref["delivered"].values() else None
        ref["moved"] += new
        ref["round"] += 1
    else:
        # A move the owner already answered (same claim, ref and new value) is not news: offering it again would void
        # the new approval on every pass and the draft could never be sent.
        answered = {key_of(y) for y in ref["moved"]} if ref else set()
        new = moved = [x for x in moved if key_of(x) not in answered]
        if not new:
            res["skipped"] = "already answered"
            return None
        ref = m["refresh"] = {"id": uuid.uuid4().hex[:12], "at": ob.iso(), "round": 1, "moved": moved, "stale": False,
                              "done": None}
    ref["at"] = ob.iso()
    if any(x["reason"] == "moved" for x in new):
        if m["state"] in ob.READY:
            living().void(m)  # verified or staged -> stale, new send revision: every approval is void
            ref["stale"] = True
        elif m["state"] == "stale":
            ref["stale"] = True  # already stale from an edit: hold it there until the owner answered
    lanes, via, gone = targets(m, roster)
    ref.update(to=lanes, via=via, gone=gone, delivered={x: None for x in lanes})
    ob.log("refresh", m, refresh=ref["id"], round=ref["round"], refs=len(ref["moved"]), stale=ref["stale"] or None,
           via=via)
    res.update(to=lanes, via=via, stale=ref["stale"])
    return m["id"]


def deliver_one(m, ref, lane):
    """Deliver one re-check line. Returns (ok, detail); ok is False when the lane could not be reopened."""
    key = "outbox-refresh-%s-%d-%s" % (ref["id"], ref["round"], lane)
    try:
        detail = mesh().deliver(SENDER, lane, living().plain(message(m, ref, lane, ref.get("gone") or [])),
                                message_key=key, wake_existing=True)
    except Exception as e:
        return False, living().reason(e)
    detail = str(detail)
    return "reopen FAILED" not in detail, detail


def dispatch(rows):
    """See the module doc. Takes the ledger lock itself; never call it while holding outbox/.lock."""
    if not isinstance(rows, list):
        raise ob.Fail("dispatch: rows must be a list")
    out, todo = [], []
    roster = roster_lanes()
    with ob.Locked():
        d = ob.load_ledger()
        for row in rows:
            try:
                mid = mark(d, row, roster, out)
            except Exception as e:
                out[-1]["skipped"] = "failed: %s" % living().reason(e)
                mid = None
            if mid and mid not in todo:
                todo.append(mid)
        # A line that never arrived (a run killed mid-reopen) goes out now.
        for m in d.values():
            ref = m.get("refresh")
            if (isinstance(ref, dict) and ref.get("done") is None and m["id"] not in todo and m["state"] in ob.OPEN
                    and None in (ref.get("delivered") or {}).values()):
                todo.append(m["id"])
                out.append({"id": m["id"], "to": list(ref["to"]), "via": ref["via"], "stale": bool(ref.get("stale")),
                            "skipped": None, "retry": True})
        ob.save_ledger(d)
        work = [(d[x], json.loads(json.dumps(d[x]["refresh"]))) for x in todo]
    # Deliver outside the lock: a reopen can take minutes.
    for m, ref in work:
        sent, fell_back = {}, []
        for lane in [x for x, at in ref["delivered"].items() if at is None]:
            ok, detail = deliver_one(m, ref, lane)
            if ok:
                sent[lane] = ob.iso()
                continue
            print("WARN outbox refresh %s: %s could not be reached (%s); OUTBOX re-checks it" % (m["id"], lane, detail))
            sent[lane] = ob.iso()
            if SENDER not in ref["delivered"] and SENDER not in fell_back:
                fell_back.append(lane)
        if fell_back:
            ref.update(gone=(ref.get("gone") or []) + fell_back)
            if deliver_one(m, ref, SENDER)[0]:
                sent[SENDER] = ob.iso()
        with ob.Locked():
            d = ob.load_ledger()
            cur = living().host_of(d, d.get(m["id"]))
            now_ref = cur.get("refresh") if cur else None
            if isinstance(now_ref, dict) and now_ref.get("id") == ref["id"] and now_ref.get("round") == ref["round"]:
                if fell_back:
                    now_ref["gone"] = ref["gone"]
                    now_ref["to"] = now_ref["to"] + ([SENDER] if SENDER not in now_ref["to"] else [])
                    now_ref["delivered"].setdefault(SENDER, None)
                    now_ref["via"] = "outbox" if all(x in fell_back or x == SENDER for x in now_ref["to"]) else "owner"
                now_ref["delivered"].update(sent)
                ob.save_ledger(d)
                for res in out:
                    if res["id"] == m["id"]:
                        res.update(to=list(now_ref["to"]), via=now_ref["via"])
    return out


# ---- the owner's answer --------------------------------------------------------------------------------------

def rechecked(m, by, how):
    """Inside the ledger lock, from add (updated), recheck (unchanged) and drop-ask (drop-asked)."""
    ref = m.get("refresh") if m else None
    if not isinstance(ref, dict) or ref.get("done") is not None:
        return
    ref["done"] = {"at": ob.iso(), "by": by, "how": how}
    hook = getattr(engine(), "rechecked", None)
    if hook:
        try:
            hook(m["id"], how)
        except Exception as e:
            print("WARN the refresh engine did not take the re-check of %s: %s" % (m["id"], living().reason(e)))


def pending(m):
    ref = m.get("refresh") if m else None
    return isinstance(ref, dict) and ref.get("done") is None


def before_verify(m):
    """fleet outbox verify's seen hook: refused while the owner hasn't answered; after the answer it ends the hold."""
    if pending(m):
        raise ob.Fail("%s waits for its owner's re-check (refresh %s): fleet outbox add %s with the new text, "
                      "fleet outbox recheck %s, or fleet outbox drop-ask %s; then verify"
                      % (m["id"], m["refresh"]["id"], m["id"], m["id"], m["id"]))
    if isinstance(m.get("refresh"), dict):
        m["refresh"]["stale"] = False


def holds(m, state):
    """True when sync must leave m in stale against an adapter state that differs: the refresh made it stale and nobody
    verified it again. An adapter that also says stale changes nothing, so sync reports nothing for it."""
    ref = m.get("refresh")
    return (m.get("state") == "stale" and isinstance(ref, dict) and bool(ref.get("stale"))
            and state not in ("sent", "dropped", "stale"))


# ---- drop-ask ------------------------------------------------------------------------------------------------

DROP_Q = "Drop OUTBOX draft %s ("


def call_id(res):
    """The call id in decision_open's "opened Q12; ..." answer, else None."""
    hit = re.match(r"opened (Q[0-9]+)(?:;|$)", str(res or ""))
    return hit.group(1) if hit else None


def open_drop_call(asked, mid):
    """The id of the drop call DECIDE still has open for mid, else None. Found by the id the ledger kept, or, when that
    id is unknown, by the call's question. A mesh that can't be read stops the verb: saying "already asked" or asking
    twice would both be guesses."""
    did = asked.get("call") if asked else None
    try:
        if did:
            row = mesh().get_decision(did)
            return did if isinstance(row, dict) and row.get("status") == "open" else None
        for row in mesh().decisions(strict=False):
            if (isinstance(row, dict) and row.get("status") == "open"
                    and str(row.get("question") or "").startswith(DROP_Q % mid)):
                return row.get("id") or "?"
    except Exception as e:
        raise ob.Fail("can't read DECIDE's calls to check for %s's drop call (%s); try again" % (mid, type(e).__name__))
    return None


def cmd_drop_ask(a):
    by = a.from_ or ob.who()
    if a.pane and (a.from_ or ob.who() != "OUTBOX"):
        # issue #590: the call tells the human they typed drop in OUTBOX's pane, so only OUTBOX itself may say so
        raise ob.Fail("--pane is OUTBOX's own: only the OUTBOX desk asks about a drop typed in its pane (no --from)")
    with ob.Locked():
        d = ob.load_ledger()
        m = living().host_of(d, ob.get(d, a.id))
        if not m:
            raise ob.Fail("the draft that %s was merged into is gone" % a.id)
        ob.check(m, "drop-ask")
        asked = m.get("dropAsk") if isinstance(m.get("dropAsk"), dict) else None
        mid, app, chat = m["id"], m.get("app"), m.get("chat")
    have = open_drop_call(asked, mid) if asked else None
    if have:
        print("OK %s: DECIDE already has the drop call %s" % (mid, have))
        return 0
    cell = living().cell
    reason = cell(a.reason, 300)
    # issue #590: --pane is a drop the human typed in OUTBOX's pane; it goes to DECIDE like a send, never run there
    why = "The human typed drop in OUTBOX's pane" if a.pane else "Its owner re-checked it after something it cites moved"
    q = (DROP_Q % mid + "%s, %s)? %s: %s" % (cell(app) or "no app", cell(chat, 80) or "?", why, reason))
    res = mesh().t_decision_open({
        "from": by, "source": by, "question": q, "sendApproval": False,
        "options": [{"letter": "a", "text": "Drop it: the asker runs fleet outbox drop %s" % mid, "rec": True,
                     "downside": "the message is not sent; a new draft is needed to say it later"},
                    {"letter": "b", "text": "Keep it: it stays open as it is" if a.pane else
                     "Keep it: the owner updates the text, then it needs a new card and send",
                     "downside": "it stays unsent until its card gets a send" if a.pane else
                     "it stays unsent until the owner writes the new text"}]})
    did = call_id(res)
    with ob.Locked():
        d = ob.load_ledger()
        m = living().host_of(d, ob.get(d, a.id))
        if m:
            m["dropAsk"] = {"call": did, "at": ob.iso(), "by": by}
            if not a.pane:  # a pane drop is no owner re-check; a refresh hold stays until its owner answers
                rechecked(m, by, "drop-asked")
            ob.save_ledger(d)
            ob.log("drop-ask", m, call=did)
    print("OK %s: asked DECIDE whether to drop it (%s)" % (mid, res))
    return 0


def cmd_refresh_dispatch(a):
    """The engine's rows by hand or from a script: a JSON list, or {"recheck": [...]}, from a file or stdin."""
    raw = ob.read_text(a.rows_file) if a.rows_file else "[]"
    try:
        rows = json.loads(raw)
    except ValueError:
        raise ob.Fail("--rows-file is not JSON")
    if isinstance(rows, dict):
        rows = rows.get("recheck")
    out = dispatch(rows)
    if a.json:
        print(json.dumps({"dispatched": out}, indent=1))
    else:
        for r in out:
            print("%s %s%s" % ("SKIP" if r["skipped"] and r["skipped"] != "already pending" else "OK", r["id"],
                               (": " + r["skipped"]) if r["skipped"] else
                               " -> %s (%s%s)" % (", ".join(r["to"]), r["via"], ", stale" if r["stale"] else "")))
    return 0


def add_parsers(sp):
    x = sp.add_parser("drop-ask", help="ask DECIDE whether to drop a draft (after a re-check, or --pane)")
    x.add_argument("id")
    x.add_argument("--reason", required=True)
    x.add_argument("--from", dest="from_")
    x.add_argument("--pane", action="store_true", help="the human typed the drop in OUTBOX's pane (issue #590)")
    x = sp.add_parser("refresh-dispatch", help="hand the refresh engine's recheck rows to the owners")
    x.add_argument("--rows-file", help="JSON list of recheck rows, or {\"recheck\": [...]}; - for stdin")
    x.add_argument("--json", action="store_true")
    return {"drop-ask": cmd_drop_ask, "refresh-dispatch": cmd_refresh_dispatch}
