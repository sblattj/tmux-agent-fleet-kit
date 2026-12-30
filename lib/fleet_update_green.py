#!/usr/bin/env python3
"""fleet_update_green.py --api URL TAG[=COMMIT] [...]: the first TAG (give them newest first) whose commit is green on
the kit's Linux CI. `fleet update --green-only` calls it with the release tags newer than the installed one, each with
the commit it points at, so what is checked is what gets installed.

Green: on the commit, every Linux part of the kit's `tests` workflow (check runs named
"suite (ubuntu-latest, K/N)") is there for K = 1..N, and the newest attempt (highest id) of each part finished with
success. A part that finished any other way, or is missing, skips the release. A part still running, with none failed,
stops the search: nothing is picked, so an older release is not installed just because CI has not finished. The macOS
parts and the "suite complete" roll-up are left out on purpose: this picks what works on Linux.

URL is the repository API root (FLEET_UPDATE_API, https://api.github.com/repos/OWNER/NAME). For each TAG it reads
URL/commits/COMMIT/check-runs (TAG without =COMMIT: URL/commits/TAG/check-runs), 100 runs a page, until it has as
many as the answer's total_count; fewer than that after 20 pages is "can't read" (public API, no token: 60 calls an
hour per address). A file:// URL reads that path as one page with no query string (the test fixtures).

Exit 0: the tag on stdout, one line per checked tag on stderr. Exit 3: no TAG is green (a reason per tag on stderr).
Exit 1: the API could not be read in full. Exit 4: a run is still going. On 1 and 4 the caller changes nothing.
"""
import json
import os
import re
import signal
import sys
import urllib.request
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

PART_RE = re.compile(r"^suite \(ubuntu-latest, (\d+)/(\d+)\)$")
MAX_PAGES = 20  # a release commit that stays main's head gathers nightly runs: several hundred within days


class Unreadable(Exception):
    pass


def too_slow(signum, frame):
    raise Unreadable("the request took too long")


def get(url, timeout):
    """(total_count, check_runs) of one page; anything else than GitHub's shape is Unreadable. timeout is for the
    whole request (0: none), so an answer that keeps trickling in does not hold the update."""
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "fleet-update"})
    signal.signal(signal.SIGALRM, too_slow)
    signal.alarm(timeout)
    try:
        with urllib.request.urlopen(req, timeout=timeout or None) as r:
            d = json.load(r)
    finally:
        signal.alarm(0)
    total = d.get("total_count") if isinstance(d, dict) else None
    runs = d.get("check_runs") if isinstance(d, dict) else None
    if type(total) is not int or not isinstance(runs, list) or not all(
            isinstance(cr, dict) and type(cr.get("id")) is int and isinstance(cr.get("name"), str)
            and isinstance(cr.get("status"), str) for cr in runs):
        raise Unreadable("the answer is not a list of check runs")
    return total, runs


def check_runs(api, ref, timeout):
    base = f"{api}/commits/{ref}/check-runs"
    runs, total = {}, 0
    for page in range(1, MAX_PAGES + 1):
        count, batch = get(base if api.startswith("file://") else f"{base}?per_page=100&page={page}", timeout)
        total = max(total, count)  # a later page that promises less does not make the read complete
        runs.update((cr["id"], cr) for cr in batch)
        if api.startswith("file://") or not batch or len(runs) >= total:
            break
    if len(runs) < total:
        raise Unreadable(f"got only {len(runs)} of {total} check runs")
    return list(runs.values())


def verdict(runs):
    """("green" | "red" | "running", reason) for one commit's check runs."""
    latest = {}
    for cr in runs:
        m = PART_RE.match(cr["name"])
        if not m or not 1 <= int(m.group(1)) <= int(m.group(2)):
            continue
        key = (int(m.group(1)), int(m.group(2)))
        if key not in latest or cr["id"] > latest[key]["id"]:
            latest[key] = cr
    if not latest:
        return "red", "no Linux CI runs on the tag commit"
    parts = sorted(latest.items())
    bad = [f"{k}/{n} {cr['status']}/{cr.get('conclusion')}" for (k, n), cr in parts
           if cr["status"] == "completed" and cr.get("conclusion") != "success"]
    if bad:
        return "red", "Linux parts not green: " + ", ".join(bad)
    going = [f"{k}/{n} {cr['status']}" for (k, n), cr in parts if cr["status"] != "completed"]
    if going:
        return "running", "Linux CI is still running: " + ", ".join(going)
    totals = {n for _, n in latest}
    if len(totals) != 1:
        return "red", f"Linux parts disagree on the part count {sorted(totals)}"
    n = totals.pop()
    missing = sorted(set(range(1, n + 1)) - {k for k, _ in latest})
    if missing:
        return "red", f"Linux parts missing: {missing} of {n}"
    return "green", f"all {n} Linux parts green"


def say(line):
    """To stderr, with nothing from the API able to drive the terminal."""
    print("".join(c if c.isprintable() else "?" for c in line), file=sys.stderr)


def main(argv):
    timeout = 20
    if len(argv) >= 2 and argv[0] == "--timeout":
        number = re.match(r"\s*([0-9]{1,6})", argv[1])  # FLEET_UPDATE_TIMEOUT as bounded() reads it: 20s is 20, else 0
        timeout, argv = int(number.group(1)) if number else 0, argv[2:]
    if len(argv) < 3 or argv[0] != "--api":
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    api = argv[1].rstrip("/")
    for spec in argv[2:]:
        tag, _, commit = spec.partition("=")
        try:
            state, why = verdict(check_runs(api, commit or tag, timeout))
        except Exception as e:  # whatever goes wrong here (network, proxy page, odd JSON): refuse, never a traceback
            say(f"fleet update: can't read the CI result of {tag} from {api}: {type(e).__name__}: {e}")
            return 1
        if state == "green":
            say(f"fleet update: {tag}: {why}")
            print(tag)
            return 0
        if state == "running":
            say(f"fleet update: {tag}: {why}")
            return 4
        say(f"fleet update: {tag} skipped: {why}")
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
