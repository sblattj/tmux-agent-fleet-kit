#!/usr/bin/env python3
"""Issue #662: limit_resume's state machine for lanes that are not Claude (agy, codex), shared by their adapters.

Claude's own row stays in fleet_limit_resume.py (it closes a dialog first and reads the Claude transcript). Here, one
adapter per CLI tells the engine how to find its lanes and stops, when the limit is over, and how to wake them:

  FROM, KEY, LABEL     the log/inbox sender, the state key prefix (KEYLanes, KEYLast) and the CLI's name in messages
  entry_of(name)       (entry, sid, pane) of a live lane of this CLI in its own pane, or None
  stop_row(sid, pane)  the usage-limit stop the lane sits at ({"row", "at", ...}), or None
  outcome(sid, row)    after the stop: "ok" (it went on), "again" (another limit stop) or "pending"
  quota_back(stop, at, secs)                 (True, why) once the limit is over, else (False, why)
  wake(name, entry, sid, pane, stop, text)   (True | False | None = can't take it now, detail)
  NO_HOOK              the ROUTE line after waking a pane that never gets typed keys (None: the wake reaches it anyway)

The flow is Claude's (#378): one lane of a CLI at a time, GAP s apart, REPLY s between tries, MAX_TRIES wakes on one
stop, a STUCK pane told to ROUTE once, then one LIMIT-RESUME line to ROUTE when it gives up.
State: $FLEET_STATE/limit-resume/state.json, keys "<KEY>Lanes" and "<KEY>Last". Python 3.9+ stdlib only.
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_mesh as mesh  # noqa: E402


def step(a, name):
    """The watcher's step for one lane of adapter `a`: "none" when there is nothing to do now, else what happened."""
    import fleet_account_dialog as ad  # lazy: it imports the adapters
    import fleet_limit_resume as limit
    got = ad.first_look(name, a.entry_of)
    if not got:
        return "none"
    entry, sid, pane = got
    stop = a.stop_row(sid, pane)
    d = limit.load()
    lanes = d.setdefault(a.KEY + "Lanes", {})
    st = lanes.get(name)
    if not stop:
        if st and a.outcome(sid, st["row"]) == "ok" and ad.still_so(name, got, a.entry_of):
            del lanes[name]
            limit.save(d)
        return "none"
    if not ad._seen(pane) or mesh.lane_parking(name):
        return "none"
    before = json.dumps(d, sort_keys=True)
    if not st or st.get("sid") != sid or st.get("row") != stop["row"]:
        if not ad.still_so(name, got, a.entry_of):
            return "none"
        again = bool(st) and st.get("sid") == sid and st.get("tries") and a.outcome(sid, st["row"]) == "again"
        st = {"sid": sid, "row": stop["row"], "tries": 0, "hits": (st.get("hits", 0) + 1) if again else 0}
    lanes[name] = st
    res = _step(a, name, entry, sid, pane, stop, d, st, time.time(), limit, ad)
    if json.dumps(d, sort_keys=True) != before:
        limit.save(d)
    return res


def _step(a, name, entry, sid, pane, stop, d, st, at, limit, ad):
    if st.get("gaveUp"):
        return "none"
    if st["hits"] >= limit.MAX_TRIES or st["tries"] >= limit.MAX_TRIES:
        if at - st.get("at", 0) < limit.secs("REPLY"):
            return "none"
        if not ad.still_so(name, (entry, sid, pane), a.entry_of):
            return "none"
        st["gaveUp"] = True
        limit._tell(name, st, st.get("last") or "%s stopped on its usage limit again after %d wakes"
                    % (a.LABEL, limit.MAX_TRIES))
        return "gave up"
    if st["tries"] and at - st["at"] < limit.secs("REPLY"):
        return "none"
    last = a.KEY + "Last"
    w = d.get(last) if isinstance(d.get(last), dict) else None
    if w and w.get("name") != name and a.outcome(w["sid"], w["row"]) == "pending" \
            and at - w["first"] < limit.secs("REPLY") * limit.MAX_TRIES:
        return "none"
    if w and at - w["at"] < limit.secs("GAP"):
        return "none"
    back, why = a.quota_back(stop, at, limit.secs)
    got = ad.still_so(name, (entry, sid, pane), a.entry_of) if back else None
    if not got:
        return "none"
    entry = got[0]
    ok, how = a.wake(name, entry, sid, pane, stop, limit.message(name))
    if ok is None:
        st.setdefault("busySince", at)
        if at - st["busySince"] >= limit.secs("STUCK"):
            limit._tell(name, st, "its pane can't take a line (%s)" % how)
        return "none"
    st.pop("busySince", None)
    if ok and how.startswith("skipped"):
        return "none"
    now = time.time()
    first = w["first"] if w and w.get("name") == name and w.get("row") == stop["row"] else now
    d[last] = {"name": name, "sid": sid, "row": stop["row"], "at": now, "first": first}
    no_hook = a.NO_HOOK and mesh.no_type(entry)
    st.update(tries=limit.MAX_TRIES if no_hook else st["tries"] + 1, at=now,
              last="it did not go on after the wake" if ok else "the wake failed: %s" % how)
    if ok and no_hook:
        limit._tell(name, st, a.NO_HOOK % why)
    out = "woke (%s; %s)" % (how, why) if ok else "failed: %s" % how
    mesh.log("%s %s: %s" % (a.FROM, name, out))
    return out
