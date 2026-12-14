#!/usr/bin/env python3
"""fleet inbox wait: block until named peers reply in a lane's mesh inbox, or a deadline passes (issue #771).

  fleet inbox wait --from A,B[,...] (--until ISO | --for SECS) [--lane NAME] [--since ISO] [--json] [--every SECS]

Watches $FLEET_STATE/inbox/<lane>.jsonl (--lane, default $FLEET_NAME) read-only: the read cursor never moves, so
peer_inbox still shows every message. A sender counts once it has a new line there: past the lane's read cursor at the
start of the wait, or with --since, any line whose `at` is at or after that time (pass the time the fan-out went out,
so a reply that came before the wait started still counts). Returns as soon as every sender has one, or at the
deadline; the wait is always bounded.

Exit 0 every sender replied, 1 the deadline passed with senders missing, 2 usage error.
Prints `INBOX-WAIT ok|timeout lane=L got=a(id,..),b(id) missing=c`; --json prints
{lane, since, until, done, got: {sender: [ids]}, missing: [...]}.
"""
import calendar
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_mesh  # noqa: E402

NAME = re.compile(r"^[A-Za-z0-9._@-]+$")
ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def _usage(msg):
    print("fleet inbox wait: %s" % msg, file=sys.stderr)
    print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
    return 2


def _epoch(s):
    if not isinstance(s, str) or not ISO.match(s):
        raise ValueError(s)
    return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%SZ"))


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def scan(lane, senders, start, since):
    """{sender: [ids]} of the new lines from each named sender. start: the first line index that counts (the read
    cursor at the start of the wait); since: an epoch, which replaces start when set."""
    got = {}
    lines = fleet_mesh._read_lines(fleet_mesh._inbox_path(lane), errors="replace")
    for i, ln in enumerate(lines):
        if since is None and i < start:
            continue
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("from") not in senders:
            continue
        if since is not None:
            try:
                if _epoch(rec.get("at")) < since:
                    continue
            except ValueError:
                continue
        got.setdefault(rec["from"], []).append(str(rec.get("id") or "line%d" % i))
    return got


def main(argv):
    senders, until, dur, lane, since, as_json, every = None, None, None, os.environ.get("FLEET_NAME"), None, False, 1.0
    i = 0
    try:
        while i < len(argv):
            a = argv[i]
            if a in ("-h", "--help"):
                print(__doc__.strip())
                return 0
            if a == "--json":
                as_json = True
                i += 1
                continue
            if a not in ("--from", "--until", "--for", "--lane", "--since", "--every") or i + 1 >= len(argv):
                return _usage("unknown argument %s" % a)
            v = argv[i + 1]
            if a == "--from":
                senders = [s for s in (x.strip() for x in v.split(",")) if s]
            elif a == "--until":
                until = _epoch(v)
            elif a == "--for":
                dur = float(v)
            elif a == "--lane":
                lane = v
            elif a == "--since":
                since = _epoch(v)
            elif a == "--every":
                every = float(v)
            i += 2
    except ValueError:
        return _usage("%s wants %s" % (a, "SECS" if a in ("--for", "--every") else "an ISO time like 2030-01-10T12:00:00Z"))
    if not senders:
        return _usage("--from names at least one sender")
    bad = [s for s in senders if not NAME.match(s) or s in (".", "..")]
    if bad:
        return _usage("bad sender name %s" % bad[0])
    if (until is None) == (dur is None):
        return _usage("give exactly one of --until ISO or --for SECS (the wait is always bounded)")
    if dur is not None and dur < 0 or not every > 0:
        return _usage("--for and --every are not negative, --every is above 0")
    if not lane:
        return _usage("no lane: pass --lane NAME or set FLEET_NAME")
    try:
        fleet_mesh._check_name(lane)
    except ValueError as e:
        return _usage(str(e))
    deadline = until if until is not None else time.time() + dur
    senders = list(dict.fromkeys(senders))
    start = fleet_mesh.read_cursor(lane)
    while True:
        got = scan(lane, set(senders), start, since)
        missing = [s for s in senders if s not in got]
        left = deadline - time.time()
        if not missing or left <= 0:
            break
        time.sleep(min(every, left))
    got = {s: got[s] for s in senders if s in got}
    done = not missing
    if as_json:
        print(json.dumps({"lane": lane, "since": _iso(since) if since is not None else None, "until": _iso(deadline),
                          "done": done, "got": got, "missing": missing}))
    else:
        print("INBOX-WAIT %s lane=%s got=%s missing=%s" % (
            "ok" if done else "timeout", lane,
            ",".join("%s(%s)" % (s, ",".join(ids)) for s, ids in got.items()) or "-", ",".join(missing) or "-"))
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
