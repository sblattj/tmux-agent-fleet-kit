#!/usr/bin/env python3
"""Holds on ROUTE that nobody answered (issue #713).

A lane that ends its goal with `fleet-goal wait --on ROUTE --reason TEXT [--resource KEY]` records an open hold R<n>
in its goal file and parks. If ROUTE misses the message that should answer it, the lane stays parked for good.

  fleet_hold_recheck.py send    (fleet tick and the schedule's `fleet tick --hooks-only`, issue #787, not under
                                FLEET_TICK_READONLY=1; one at a time, hold-recheck.lock) for every open hold on ROUTE older
                                than 2h in a worker's goal file, parked lanes included, sends ROUTE one message with a
                                "RECHECK R<n> <lane>: <reason> (<age>)" line per due hold, and DECIDE at most one
                                "HOLDS-DUE <n> ..." digest line naming them (issue #781: one line per hold to
                                DECIDE flooded its inbox). Both are plain lines that wake a live desk and reopen
                                nothing. Only a hold's first reminder wakes ROUTE: repeats are written to its
                                inbox with no wake until 6h after the last one that woke it (issue #1041); a message
                                with any hold due a wake wakes it, and a wake that failed does not count. A hold whose wait is dead is never sent: a retired lane (status done, archived
                                or retired), a hold whose own blocks are all in done[], or a pr-loop goal
                                (prLoop.key) whose loop is done (its PR merged or closed). At most once per hold per
                                2h; $FLEET_STATE/hold-recheck.json keeps each hold's last send and the last one that
                                woke ROUTE. Prints one line per send.
                                A hold on someone outside the fleet (`fleet-goal wait --on outside`, issue #962: a PR
                                author's push, a person's reply) is never sent: ROUTE cannot answer it.
  fleet_hold_recheck.py queue   who waits on each resource (--resource KEY), oldest first, one line per resource, then
                                one "OUTSIDE <lane> R<n>: <reason> (<age>), not rechecked" line per outside hold
  fleet_hold_recheck.py holds   the open holds as JSON (for tests and tools)
"""
import fcntl
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_mesh as mesh  # noqa: E402
import fleet_tick_cache  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

RECHECK_AFTER = 2 * 3600  # a hold this old is rechecked, and again at most every RECHECK_AFTER
WAKE_AFTER = 6 * 3600  # repeats of a hold that woke ROUTE stay quiet this long (issue #1041)
OPEN = ("open", "waiting", "pending")
HOLD_ON = ("ROUTE", "outside")  # bin/fleet-goal HOLD_ON; outside holds are listed, never sent (issue #962)
DESK_ROLES = ("route", "decide", "watch", "learn", "auth", "browse", "listen", "outbox", "inbox")
RETIRED = ("done", "archived", "retired")  # fleet retire (issue #710) sets done
DIGEST_MAX = 400  # the HOLDS-DUE digest stays one short line; past this it ends with "+N more"


def _json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def age_text(secs):
    m = int(secs // 60)
    if m < 60:
        return "%dm" % m
    h, m = divmod(m, 60)
    return "%dh%02dm" % (h, m) if h < 48 else "%dd%dh" % divmod(h, 24)


def holds(now=None, roster=None, state=None):
    """Every open hold (on ROUTE or outside) in a worker's goal file: dicts with lane, id, on, reason, resource, at
    (epoch, None when unreadable), age (seconds or None), status and dead (why it is dead, or None)."""
    now = time.time() if now is None else now
    state = state or mesh.state_dir()
    roster = mesh.load_roster() if roster is None else roster
    loops, kept, out = _loops(state), fleet_tick_cache.Kept(state, "holds"), []
    for name, entry in sorted(roster.items()):
        if not isinstance(entry, dict) or entry.get("role") in DESK_ROLES:
            continue
        retired = entry.get("status") in RETIRED
        path = entry.get("goalFile")
        if not path:
            m = _read(kept, entry, "wait", name, os.path.join(state, "goal-wait", name + ".json"), _json)
            path = m.get("goal") if isinstance(m, dict) and m.get("lane") == name else None
        g = _read(kept, entry, "goal", name, path, _hold_parts) if isinstance(path, str) and path else None
        if not isinstance(g, dict):
            continue
        for q in g["openCalls"]:
            dead = "lane retired (status %s)" % entry.get("status") if retired else dead_wait(g, q, loops)
            at = to_epoch(q.get("at")) if isinstance(q.get("at"), str) else None
            out.append({"lane": name, "id": str(q["id"]), "on": str(q["on"]), "reason": str(q.get("question") or "").strip(),
                        "resource": str(q.get("resource") or "").strip() or None, "at": at,
                        "age": max(0, round(now - at)) if at is not None else None,
                        "status": entry.get("status"), "dead": dead})
    if os.environ.get("FLEET_TICK_READONLY") != "1":
        kept.save(roster)
    return out


def _read(kept, entry, kind, name, path, read):
    """read(path). For a lane that isn't live, what it gave before while the file is the same (issue #1204)."""
    if (entry.get("status") or "live") == "live":
        return read(path)
    return kept.get(kind, name, [path], lambda: read(path))


def _hold_parts(path):
    """The parts of a goal file that holds() looks at, None when it has no open hold."""
    g = _json(path)
    items = g.get("openCalls", g.get("openForHuman")) if isinstance(g, dict) else None
    items = [q for q in items if isinstance(q, dict) and str(q.get("on", "")) in HOLD_ON
             and str(q.get("status", "")).lower() in OPEN and q.get("id")] if isinstance(items, list) else []
    return {"openCalls": items, "prLoop": g.get("prLoop"), "done": g.get("done")} if items else None


def _loops(state):
    d = _json(os.path.join(state, "pr-loops.json"))
    lp = d.get("loops") if isinstance(d, dict) else None
    return lp if isinstance(lp, dict) else {}


def _done_ids(g):
    ids = set()
    for d in g.get("done") if isinstance(g.get("done"), list) else []:
        if isinstance(d, dict):
            ids.update(str(d[k]) for k in ("phase", "step", "id", "gate") if d.get(k))
    return ids


def _loop(loops, key):
    e = loops.get(key)
    if e is None:  # keys are matched without case, as fleet_pr_lanes.find does
        e = next((v for k, v in loops.items() if str(k).lower() == key.lower()), None)
    return e if isinstance(e, dict) else None


def dead_wait(g, hold, loops):
    """Why a hold can no longer be answered usefully, or None. Offline only (tick never asks a PR host):
    a pr-loop goal (prLoop.key, a dedicated PR lane too) whose registry loop is done (its PR merged or closed), or a
    hold whose own blocks list names phases or gates that are all in done[] already. A hold with no blocks on a
    finished goal is live: a lane that did everything and waits for PUBLISH GO holds just that way."""
    pl = g.get("prLoop")
    key = pl.get("key") if isinstance(pl, dict) else None
    if isinstance(key, str) and key:
        e = _loop(loops, key)
        if e and e.get("state") == "done":
            return "pr-loop %s is done (PR merged or closed)" % key
    blocks = hold.get("blocks")
    if isinstance(blocks, list) and blocks and not {str(b) for b in blocks} - _done_ids(g):
        return "everything it blocks (%s) is in done[]" % ", ".join(str(b) for b in blocks)
    return None


def _stamps(v):
    """(last send, last send that woke ROUTE) of a hold-recheck.json value, None when unknown. A bare number is from a
    kit that woke ROUTE on every send (before #1041)."""
    num = (int, float)
    if isinstance(v, num):
        return v, v
    if isinstance(v, list) and len(v) == 2:
        return tuple(x if isinstance(x, num) else None for x in v)
    return None, None


def queues(hs):
    """resource -> its holds, oldest first (FIFO)."""
    q = {}
    for h in hs:
        if h["resource"] and not h.get("dead") and h.get("on") != "outside":
            q.setdefault(h["resource"], []).append(h)
    for v in q.values():
        v.sort(key=lambda h: (h["at"] if h["at"] is not None else float("inf"), h["lane"]))
    return q


def line(h, qs):
    text = "RECHECK %s %s: %s (%s)" % (h["id"], h["lane"], h["reason"] or "no reason kept", age_text(h["age"]))
    if h["resource"]:
        v = qs[h["resource"]]
        text += " [%s %d of %d]" % (h["resource"], v.index(h) + 1, len(v))
    return text


def digest(hs):
    """The one HOLDS-DUE line DECIDE gets per tick: a count and the lanes, nothing to act on (ROUTE answers holds).
    Sent passive (record-only, #920): DECIDE reads it with whatever wakes it next."""
    head = "HOLDS-DUE %d hold%s on ROUTE 2h+ old, sent to ROUTE: " % (len(hs), "" if len(hs) == 1 else "s")
    parts = []
    for i, h in enumerate(hs):
        p = "%s %s (%s)" % (h["lane"], h["id"], age_text(h["age"]))
        more = ", +%d more" % (len(hs) - i - 1) if i + 1 < len(hs) else ""
        if len(head + ", ".join(parts + [p]) + more) > DIGEST_MAX:  # room kept for the "+N more" tail
            parts.append("+%d more" % (len(hs) - i))
            break
        parts.append(p)
    return head + ", ".join(parts)


def send(now=None):
    """Issue #787: `fleet tick` and the schedule's `fleet tick --hooks-only` may run this at the same moment, so it
    holds a non-blocking flock on $FLEET_STATE/hold-recheck.lock and reads hold-recheck.json under it; a run that finds
    the lock held sends nothing (the other run does)."""
    state = mesh.state_dir()
    os.makedirs(state, exist_ok=True)
    with open(os.path.join(state, "hold-recheck.lock"), "a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []
        return _send_locked(state, time.time() if now is None else now)


def _send_locked(state, now):
    path = os.path.join(state, "hold-recheck.json")
    seen = _json(path)
    seen = seen if isinstance(seen, dict) else {}
    hs = holds(now, state=state)
    qs = queues(hs)
    keep, due = {}, []
    for h in hs:
        if h.get("on") == "outside":  # issue #962: ROUTE cannot answer it; never sent, never kept in the throttle file
            continue
        key = "%s:%s:%s" % (h["lane"], h["id"], int(h["at"]) if h["at"] is not None else "?")
        last, woke = _stamps(seen.get(key))
        if key in seen:
            keep[key] = seen[key]
        if h.get("dead") or h["age"] is None or h["age"] < RECHECK_AFTER:
            continue
        if last is not None and now - last < RECHECK_AFTER:
            continue
        due.append((key, h, line(h, qs), woke))
    sent = []
    if due:  # issue #781: one message to ROUTE, one digest line to DECIDE, however many holds are due
        text = "\n".join(t for _, _, t, _ in due)
        # issue #1041: one hold never woken, or not for WAKE_AFTER, wakes ROUTE; the repeats beside it ride that wake
        loud = any(woke is None or now - woke >= WAKE_AFTER for _, _, _, woke in due)
        try:
            result = mesh.deliver("fleet", mesh.orch_name(), text, reopen=False, record_only=not loud)
        except Exception as e:  # noqa: BLE001 a failed send is retried at the next tick (no throttle stamp)
            mesh.log("hold recheck to %s not written: %s (%s)" % (mesh.orch_name(), text.replace("\n", " | "), e))
        else:
            woken = loud and mesh.wake_landed(result)
            for key, _, t, woke in due:
                keep[key] = [now, now if woken else woke]
                sent.append(t)
                mesh.log("tick: " + t)
            dg = digest([h for _, h, _, _ in due])
            try:
                # #920 (Q1345): passive, an inbox row with no wake; DECIDE has nothing to act on (ROUTE has the holds)
                mesh.deliver("fleet", mesh.desk_name(), dg, record_only=True)
                sent.append(dg)
            except Exception as e:  # noqa: BLE001 the digest is only a heads-up; ROUTE has the holds
                mesh.log("hold digest to %s not written: %s (%s)" % (mesh.desk_name(), dg, e))
    if keep != seen and (keep or os.path.exists(path)):  # written only on a change: a tick with no hold writes nothing
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w") as fh:  # only holds still open stay in the file
            json.dump(keep, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    for t in sent:
        print("sent " + t)
    return sent


def outside_lines(hs):
    """Issue #962: the outside holds tick lists for ROUTE instead of sending them, oldest first."""
    out = [h for h in hs if h.get("on") == "outside" and not h.get("dead")]
    out.sort(key=lambda h: (h["at"] if h["at"] is not None else float("inf"), h["lane"]))
    return ["OUTSIDE %s %s: %s (%s), not rechecked" % (h["lane"], h["id"], h["reason"] or "no reason kept",
                                                      age_text(h["age"]) if h["age"] is not None else "?") for h in out]


def queue_lines(now=None):
    hs = holds(now)
    return queue_resource_lines(hs) + outside_lines(hs)


def queue_resource_lines(hs):
    qs = queues(hs)
    return ["QUEUE %s: %s" % (k, ", ".join("%s %s (%s)" % (h["lane"], h["id"],
                                                         age_text(h["age"]) if h["age"] is not None else "?")
                                          for h in v)) for k, v in sorted(qs.items())]


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "send":
        send()
    elif cmd == "queue":
        for ln in queue_lines():
            print(ln)
    elif cmd == "holds":
        json.dump(holds(), sys.stdout, indent=1)
        print()
    else:
        sys.stderr.write(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
