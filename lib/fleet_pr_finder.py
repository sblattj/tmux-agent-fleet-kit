#!/usr/bin/env python3
"""fleet pr-loop find-new (part of issue #505): the timer job that finds PRs no lane has yet.

While PR lanes are on, it reads the open PRs of the human on the prSweep hosts (only repos in prSweep.repos) and sends
DECIDE one `PR-SWEEP` line for those that newly wait on us. DECIDE's intake passes it to ROUTE, whose `fleet pr-loop
sweep FILE` gives each PR its lane. This command starts no lane, posts nothing, reads no tickets and asks about no repo.

A PR is new until it was reported with the same role, head and next action. One that still waits without a lane an hour
later is reported again, then once a day, and the line says so: its lane could not be started, or nobody ran the sweep.
What the sweep skips on purpose is never in the line, because `discover` and `_taken` ask the same questions as the sweep.
A PR that a lane holds is left out, and counts as new again when that lane is gone. The state is saved after the delivery: a kill in between repeats the line,
and `sweep` starts no second lane for a PR that has one. It does not read the old sweep's state, because that also
marks PRs that only WATCH was told about.

Exit 1 when a host or a PR could not be read, after the others were reported. A rate limit is no failure: that account
is left alone until its back-off ends.
State: $FLEET_STATE/pr-sweep/ {finder.json, finder.lock, found.jsonl, found-<utc>.jsonl: one per line sent}.
"""
import contextlib
import datetime
import fcntl
import json
import os
import sys
import time

import fleet_mesh as mesh
import fleet_pr_lanes as lanes
import fleet_pr_loop as loops
import fleet_pr_repos as repos

SENDER = "pr-finder"
KEEP_DAYS = 30
AGAIN, LATER = 3600, 86400  # seconds from the first report to the second, and between all later ones


def _sent(path):
    """{key: {mark, at, times}} of the last run. A missing or damaged file is empty: the pending PRs are then reported once more."""
    try:
        with open(path) as f:
            got = json.load(f)["sent"]
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {}


def _due(old, mark, now):
    """(report it, it was reported before) for a PR without a lane. A time that can't be right counts as long ago."""
    if not isinstance(old, dict) or old.get("mark") != mark:
        return True, False
    at = old.get("at")
    if type(at) not in (int, float) or not 0 <= at <= now:
        return True, True
    return now - at >= (AGAIN if old.get("times") == 1 else LATER), True


def _taken(rows, key):
    """Why KEY needs no report: a lane holds it, `fleet pr-lanes sync` finishes its move, or its row is damaged."""
    try:
        row = lanes.find(rows, key)[1]
    except lanes.Damaged as e:
        return str(e)
    if row and row.get("state") != "done" and row.get("handoff"):
        return "it is moving to %s" % row["handoff"].get("to")
    lane = loops.lane_holder(row)
    return "%s has it" % lane if lane else None


def find_new():
    if lanes.setup().state in ("off", "draining"):
        print("OK pr-lanes is not on")
        return 0
    lanes.need("on")
    cfg = loops.sweep_config()
    if not repos.allow_list(cfg):
        print("OK no repos in prSweep.repos")
        return 0
    folder = loops.sweep_dir()
    path = os.path.join(folder, "finder.json")
    sent = _sent(path)
    found = os.path.join(folder, "found.jsonl")
    r = loops.discover(dict(cfg, tickets=[]), found, ask=False)
    lanes.roster()  # unreadable: stop here, or every PR would look like one without a lane
    rows = lanes.registry()["loops"]  # read after the hosts, which can take minutes
    marks, fresh, again, now = {}, [], [], time.time()
    for ev in r["pending"]:
        why = _taken(rows, ev["key"])
        if why:
            print("SKIP %s: %s" % (ev["key"], why))
            continue
        old, mark = sent.get(ev["key"]), loops.pending_mark(ev)
        report, before = _due(old, mark, now)
        if report:
            fresh.append(ev)
            again += [ev["key"]] if before else []
            old = {"mark": mark, "at": now, "times": 2 if before else 1}
        marks[ev["key"]] = old
    waiting = len(marks)
    if r["errors"] or r["backoff"]:  # what could not be read this time is not new when it can be read again
        read = {ev["key"] for ev in r["evals"]}
        marks.update({k: v for k, v in sent.items() if k not in read})
    if fresh:
        at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        own = loops.write_subset(found, [ev["key"] for ev in fresh], at)  # DECIDE passes each file on only once
        print(mesh.deliver(SENDER, mesh.desk_name(), loops.pending_report(fresh, own, again)))
    mesh._atomic_write(path, json.dumps({"sent": marks}, indent=1, sort_keys=True) + "\n")
    _clean(folder)
    limited = {x["host"] for x in r["limited"]}
    failed = [(h, m) for h, m in r["errors"] if h not in limited]
    for h, m in failed:
        print("FAIL %s: %s" % (h, " ".join(str(m).split())[:300]), file=sys.stderr)
    print("OK %d open, %d waiting without a lane, %d reported, %d not read, %d hosts in back-off" % (
        len(r["evals"]), waiting, len(fresh), len(failed), len(limited) + len(r["backoff"])))
    return 1 if failed else 0


def _clean(folder):
    for name in os.listdir(folder):
        if name.startswith("found-"):
            with contextlib.suppress(OSError):
                p = os.path.join(folder, name)
                if time.time() - os.path.getmtime(p) > KEEP_DAYS * 86400:
                    os.unlink(p)


def command(_a):
    try:
        loops._guard("find-new")
        os.makedirs(loops.sweep_dir(), exist_ok=True)
        with open(os.path.join(loops.sweep_dir(), "finder.lock"), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("pr-loop find-new: another one is running", file=sys.stderr)
                return 1
            return find_new()
    except (OSError, ValueError, RuntimeError) as e:
        print("pr-loop find-new: %s" % e, file=sys.stderr)
        return 1
