#!/usr/bin/env python3
"""Holds on ROUTE that nobody answered (issue #713).

A lane that ends its goal with `fleet-goal wait --on ROUTE --reason TEXT [--resource KEY]` records an open hold R<n>
in its goal file and parks. If ROUTE misses the message that should answer it, the lane stays parked for good.

  fleet_hold_recheck.py send    (fleet tick, not under FLEET_TICK_READONLY=1) for every open hold on ROUTE older
                                than 2h in a worker's goal file, parked lanes included, retired ones (status done or
                                archived) and desks not, sends "RECHECK R<n> <lane>: <reason> (<age>)" to ROUTE and
                                DECIDE: a plain line that wakes a live desk and reopens nothing. At most once per hold
                                per 2h; the last send of each hold is kept in $FLEET_STATE/hold-recheck.json. Prints
                                one line per send.
  fleet_hold_recheck.py queue   who waits on each resource (--resource KEY), oldest first, one line per resource
  fleet_hold_recheck.py holds   the open holds as JSON (for tests and tools)
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_mesh as mesh  # noqa: E402
from fleet_probe import to_epoch  # noqa: E402

RECHECK_AFTER = 2 * 3600  # a hold this old is rechecked, and again at most every RECHECK_AFTER
OPEN = ("open", "waiting", "pending")
DESK_ROLES = ("route", "decide", "watch", "learn", "auth", "browse", "listen", "outbox", "inbox")
TO = ("ROUTE", "DECIDE")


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
    """Every open hold on ROUTE in a worker's goal file whose row is not retired: dicts with lane, id, reason,
    resource, at (epoch, None when unreadable) and age (seconds or None)."""
    now = time.time() if now is None else now
    state = state or mesh.state_dir()
    roster = mesh.load_roster() if roster is None else roster
    out = []
    for name, entry in sorted(roster.items()):
        if not isinstance(entry, dict) or entry.get("role") in DESK_ROLES \
                or entry.get("status") in ("done", "archived"):
            continue
        path = entry.get("goalFile")
        if not path:
            m = _json(os.path.join(state, "goal-wait", name + ".json"))
            path = m.get("goal") if isinstance(m, dict) and m.get("lane") == name else None
        g = _json(path) if isinstance(path, str) and path else None
        if not isinstance(g, dict):
            continue
        items = g.get("openCalls", g.get("openForHuman"))
        for q in items if isinstance(items, list) else []:
            if not (isinstance(q, dict) and str(q.get("on", "")) == "ROUTE"
                    and str(q.get("status", "")).lower() in OPEN and q.get("id")):
                continue
            at = to_epoch(q.get("at")) if isinstance(q.get("at"), str) else None
            out.append({"lane": name, "id": str(q["id"]), "reason": str(q.get("question") or "").strip(),
                        "resource": str(q.get("resource") or "").strip() or None, "at": at,
                        "age": max(0, round(now - at)) if at is not None else None,
                        "status": entry.get("status")})
    return out


def queues(hs):
    """resource -> its holds, oldest first (FIFO)."""
    q = {}
    for h in hs:
        if h["resource"]:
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


def send(now=None):
    now = time.time() if now is None else now
    state = mesh.state_dir()
    path = os.path.join(state, "hold-recheck.json")
    seen = _json(path)
    seen = seen if isinstance(seen, dict) else {}
    hs = holds(now, state=state)
    qs = queues(hs)
    keep, sent = {}, []
    for h in hs:
        key = "%s:%s:%s" % (h["lane"], h["id"], int(h["at"]) if h["at"] is not None else "?")
        last = seen.get(key)
        if isinstance(last, (int, float)):
            keep[key] = last
        if h["age"] is None or h["age"] < RECHECK_AFTER:
            continue
        if isinstance(last, (int, float)) and now - last < RECHECK_AFTER:
            continue
        text = line(h, qs)
        for to in TO:
            try:
                mesh.deliver("fleet", to, text, reopen=False)
            except Exception as e:  # noqa: BLE001 a failed send is retried at the next tick (no throttle stamp)
                mesh.log("hold recheck to %s not written: %s (%s)" % (to, text, e))
                break
        else:
            keep[key] = now
            sent.append(text)
            mesh.log("tick: " + text)
    if keep != seen and (keep or os.path.exists(path)):  # written only on a change: a tick with no hold writes nothing
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w") as fh:  # only holds still open stay in the file
            json.dump(keep, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    for t in sent:
        print("sent " + t)
    return sent


def queue_lines(now=None):
    qs = queues(holds(now))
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
