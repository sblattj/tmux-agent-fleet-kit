#!/usr/bin/env python3
"""fleet pr-loop find-new (part of issue #505): the timer job that finds PRs no lane has yet.

While PR lanes are on, it reads the open PRs of the human on the prSweep hosts (only repos in prSweep.repos) and sends
DECIDE one `PR-SWEEP` line for those that newly wait on us. DECIDE's intake passes it to ROUTE, whose `fleet pr-loop
sweep FILE` gives each PR its lane. This command starts no lane, posts nothing, reads no tickets and asks about no repo.
Issue #817: a PR owned by the one live worker lane whose own goal names it is not reported; when the shared lane,
WATCH or a gone lane holds its row, the row moves to that lane (`OWNED KEY lane=NAME`), as `dedicate --lane` moves it.

Without a watch.json on a fleet that never used PR lanes (a 1.0 fleet that never listed repos; WATCH, which used to
ask, is retired by #505) it only asks: it searches gh's own account for the human's open PRs (authored, review
requested, reviewed), reads none of them, and opens one DECIDE call that offers the repos they are in
(fleet_pr_repos.reconcile, as for WATCH's sweep). The human's accept writes the file with those repos and turns PR lanes
on, as the 1.0 update does for a box that had the file. A search or ask that fails exits 1 (a host in back-off does not),
so the timer tells DECIDE when it keeps failing. No gh, or gh not signed in (`gh auth token` fails), is an OK skip:
the box may not use GitHub.

A PR is new until it was reported with the same role, head and next action. One that still waits without a lane an hour
later is reported again, then once a day, and the line says so: its lane could not be started, or nobody ran the sweep.
What the sweep skips on purpose is never in the line, because `discover` and `_taken` ask the same questions as the sweep.
A PR that a lane holds is left out, and counts as new again when that lane is gone. The state is saved after the delivery: a kill in between repeats the line,
and `sweep` starts no second lane for a PR that has one. It does not read the old sweep's state, because that also
marks PRs that only WATCH was told about.

Exit 1 when a host could not be read, or none of its PRs, after the others were reported. A few unread PRs of a host whose
others were read fail no run (Q1489): each is counted, and ROUTE and DECIDE hear once about one that could not be read 3
runs in a row and that no lane has (the PR poller reads those). A rate limit is no failure: that account is left alone
until its back-off ends.
State: $FLEET_STATE/pr-sweep/ {finder.json, finder.lock, found.jsonl, found-<utc>.jsonl: one per line sent}.
"""
import contextlib
import datetime
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time

import fleet_mesh as mesh
import fleet_pr_lanes as lanes
import fleet_pr_loop as loops
import fleet_pr_repos as repos
import fleet_pr_unread as unread

SENDER = "pr-finder"
KEEP_DAYS = 30
AGAIN, LATER = 3600, 86400  # seconds from the first report to the second, and between all later ones


def _saved(path, field="sent"):
    """{key: {mark, at, times}} of the last run. A missing or damaged file is empty: the pending PRs are then reported once more."""
    try:
        with open(path) as f:
            got = json.load(f)[field]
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


NO_TOKEN = "no oauth token found for"  # gh's own words, in a shell and in GitHub Actions alike


def gh_signed_out():
    """True when gh has no token for GitHub (`gh auth login` never run, no GH_TOKEN/GITHUB_TOKEN), however `gh api`
    would word that (a shell, GitHub Actions, ...). `gh auth token` reads gh's own config (no network on a plain token;
    may refresh an expiring one); its output is thrown away. Only its exact no-token message counts: any other failure
    (a config gh can't load, a gh too old to know the command) goes on to the search, which then fails and says why."""
    try:
        r = subprocess.run(["gh", "auth", "token"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, text=True, timeout=loops._hosts().request_timeout(30))
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode != 0 and NO_TOKEN in (r.stderr or "")


def offer_repos():
    """No watch.json: ask the human which repos to follow. Reads no PR. A box without gh, or with gh not signed in,
    may not use GitHub at all: that is an OK skip, not a failure the timer reports every run."""
    if not shutil.which("gh"):
        print("OK no watch.json; skipped: gh is not installed, so there are no GitHub repos to offer")
        return 0
    if gh_signed_out():
        print("OK no watch.json; skipped: gh is not signed in (`gh auth login`, or GH_TOKEN), so there are no GitHub "
              "repos to offer")
        return 0
    found = os.path.join(loops.sweep_dir(), "offer.jsonl")
    r = loops.discover({"hosts": [{"kind": "github"}], "repos": []}, found, ask=True, asker=SENDER)
    if r["errors"] or r["backoff"]:  # as find-new with lanes on: a host in back-off is no failure, an error is
        limited = {x["host"] for x in r["limited"]}
        failed = [(h, m) for h, m in r["errors"] if h not in limited]
        why = ["%s: %s" % (h, " ".join(str(m).split())[:300]) for h, m in r["errors"]]
        why += ["%s: no call until %s" % (b["host"], b["until"]) for b in r["backoff"]]
        print("%s no watch.json; could not look for repos to offer (%s)" % ("FAIL" if failed else "OK", "; ".join(why)))
        return 1 if failed else 0
    said = r["repoAsk"] or "nothing new to ask"
    bad = "ask not opened" in said or said.startswith("repo ask failed")
    print("%s no watch.json; %d repo(s) hold your open PRs: %s. %s" % (
        "FAIL" if bad else "OK", len(r["suggested"]), " ".join(r["suggested"]) or "none", said))
    return 1 if bad else 0


def find_new():
    if not os.path.exists(repos.watch_path(None)) and lanes.setup().state == "off":  # broken: lanes were used here
        return offer_repos()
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
    sent, unread_before = _saved(path), unread.repair(_saved(path, "unread"))[0]
    found = os.path.join(folder, "found.jsonl")
    r = loops.discover(dict(cfg, tickets=[]), found, ask=False)
    lanes.roster()  # unreadable: stop here, or every PR would look like one without a lane
    rows = lanes.registry()["loops"]  # read after the hosts, which can take minutes
    for ev in r.get("owned") or []:  # issue #817: a PR the shared lane holds goes to the live goal lane that names it
        try:
            moved = lanes.adopt_for_goal(ev["key"], ev["owner"])
        except Exception as e:  # noqa: BLE001  one PR never stops the pass
            print("FAIL %s: %s" % (ev["key"], " ".join(str(e).split())[:300]))
            continue
        if moved:
            print("OWNED %s lane=%s" % (ev["key"], moved))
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
    limited = {x["host"] for x in r["limited"]}
    read = {ev["key"] for ev in r["evals"]}
    down = r["down"]
    failing = {key: why for _host, key, why in r["failures"] if key not in read and not _taken(rows, key)}
    partly = bool(down or limited or r["backoff"])  # the hosts that were not read say nothing about their PRs
    counts = unread.count(unread_before, failing, lambda key: partly and key not in read)

    def save():
        mesh._atomic_write(path, json.dumps({"sent": marks, "unread": counts}, indent=1, sort_keys=True) + "\n")
    save()  # before the unread PRs are told, so a kill in between repeats no PR-SWEEP line
    told = unread.tell(SENDER, counts)
    save()
    _clean(folder)
    for h, why in down + [(h, "%s: %s" % (key, why)) for h, key, why in r["failures"]]:
        print("FAIL %s: %s" % (h, why), file=sys.stderr)
    print("OK %d open, %d waiting without a lane, %d reported, %d not read, %d hosts in back-off" % (
        len(r["evals"]), waiting, len(fresh), len(down) + len(r["failures"]), len(limited) + len(r["backoff"])))
    return 1 if down or not told else 0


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
