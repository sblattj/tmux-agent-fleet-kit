#!/usr/bin/env python3
"""The calendar forward's trigger on the primary fleet (issue #651): `fleet inbox poll` runs ingest, then conflicts.

A work fleet's sender drops `cal-events.jsonl` on INBOX@<primary> over the relay; INBOX then gets a `RELAY-FILE` and a
`CAL-EVENT` notice, and either one wakes it. INBOX's standing duty on every wake is `fleet inbox poll`, so the poll is
the trigger: after its sources (`fleet inbox poll`, `--source all` only) it calls run() here, which

  1. ingests every delivered transfer it has not taken yet: a row of the relay drop index (`<drop>/index.jsonl`, the
     dir `fleet calendar ingest` reads) whose `to_lane` is INBOX, whose `from` is in `ingest_fleets`, and whose files
     hold `cal-events.jsonl`. It goes by the index, not by the notice text: the notice is peer data, may be missing
     (`file queued, notice not sent`) and may come before or after the file. Each one is ingested by its dir
     (`<drop>/<fleet>/<xfer>`), never by its bare id, which is unique per sending fleet only.
  2. runs the conflict check (`fleet inbox calendar conflicts`) when `conflicts = true`, and prints its
     CAL-CONFLICT and CAL-CONFLICT-CLEAR lines on the poll's stdout (with --json one object per line:
     {"source": "calendar-conflicts", "line": ..., "conflict": row}), for INBOX to forward to DECIDE.

Off is silent: with no [calendar_forward] table, `enabled = false`, no `primary`, a `primary` that is not this
fleet's relay name, or no `ingest_fleets`, step 1 reads nothing, writes nothing and prints nothing; step 2 runs only
with `conflicts = true`. A bad table is one `INBOX-ERR calendar-forward ...` line and nothing else runs.

State: $FLEET_STATE/calendar/forward/trigger.json (0600): {"done": {"<transfer dir>": {"at", "code"}}}. A transfer
whose ingest ended with exit 0 or 1 (every line applied or skipped, or a line refused) is done: a refused line is
refused again on every try, so it is not retried. An auth failure (exit 3) or a provider error leaves it to the next
poll, which is safe: ingest skips a record that is not newer than the one it applied. Notes go to stderr:
`INBOX-NOTE calendar-forward ingested <fleet>/<xfer>: N applied, S skipped, R refused`.
--no-mark (a preview) ingests nothing and runs the conflict check without marking.
"""
import contextlib
import fcntl
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

SOURCE = "calendar-forward"
CONFLICTS = "calendar-conflicts"
LANE = "INBOX"


def state_path():
    import fleet_calendar_ingest as G
    return os.path.join(G.state_root(), "trigger.json")


@contextlib.contextmanager
def locked():
    p = state_path()
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    with open(p + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)  # two polls at once never ingest one transfer twice
        yield


def load_state():
    try:
        with open(state_path(), encoding="utf-8") as f:
            st = json.load(f)
    except FileNotFoundError:
        return {"done": {}}
    if not isinstance(st, dict) or not isinstance(st.get("done"), dict):
        raise ValueError("trigger.json is not a state object")
    return st


def save_state(st):
    import fleet_calendar_ingest as G
    G._write_private(state_path(), json.dumps(st, sort_keys=True) + "\n")


def pending(drop, fleets, done):
    """(fleet, xfer, dir) for each delivered cal-events transfer to INBOX from an opted-in fleet not yet done."""
    import fleet_calendar_ingest as G
    out, seen = [], set()
    try:
        with open(os.path.join(drop, "index.jsonl"), encoding="utf-8") as f:
            rows = f.readlines()
    except FileNotFoundError:
        return out
    for raw in rows:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("to_lane") != LANE or row.get("from") not in fleets:
            continue
        files = row.get("files")
        names = [e.get("name") for e in files if isinstance(e, dict)] if isinstance(files, list) else []
        path = row.get("path")
        if G.FILE_NAME not in names or not isinstance(path, str):
            continue
        key = os.path.realpath(path)
        if key in done or key in seen or not os.path.isfile(os.path.join(key, G.FILE_NAME)):
            continue
        seen.add(key)
        out.append((row["from"], row.get("xfer") or os.path.basename(key), key))
    return out


def ingest_all(cfg, mark, as_json, out, err):
    import fleet_calendar as C
    import fleet_calendar_ingest as G
    import fleet_inbox as I
    W = G.W
    import fleet_relay
    me = set(G.own_refs())
    if not (cfg["enabled"] and cfg["primary"] and cfg["ingest_fleets"] and cfg["primary"] in me) or not mark:
        return
    with locked():
        try:
            st = load_state()
        except (OSError, ValueError) as e:
            I.report_error(SOURCE, "trigger state unreadable (%s); nothing ingested" % type(e).__name__, as_json, out)
            return
        due = []
        for label, drop in G.relay_drops():  # each relay's drop dir with the fleets taken from that relay (#888)
            fleets = {fleet_relay.split_ref(f)[0] for f in set(cfg["ingest_fleets"]) - me
                      if fleet_relay.split_ref(f)[1] == label}
            due += [(fleet_relay.ref(f, label), x, d) for f, x, d in pending(drop, fleets, st["done"])]
        for fleet, xfer, d in due:
            try:
                f, x, path = G.locate(d)
                results, code = G.ingest(f, x, path)
            except W.AuthNeeded as e:
                I.report_error(SOURCE, "ingest %s/%s: %s; the token needs the scope %s; hand it to AUTH (fleet auth "
                               "ask); tried again at the next poll" % (fleet, xfer, e, G.SCOPE), as_json, out)
                break  # every later transfer needs the same token
            except (W.ProviderError, W.Usage, OSError) as e:
                I.report_error(SOURCE, "ingest %s/%s: %s; tried again at the next poll" % (fleet, xfer, e),
                               as_json, out)
                continue
            n = {"applied": 0, "skipped": 0, "refused": 0}
            for r in results:
                if r["result"] != "created-calendar":  # a step of the first record, not a record
                    n[r["result"] if r["result"] in ("skipped", "refused") else "applied"] += 1
            st["done"][d] = {"at": C.iso(C.now()), "code": code}
            save_state(st)
            print("INBOX-NOTE %s ingested %s/%s: %d applied, %d skipped, %d refused"
                  % (SOURCE, fleet, xfer, n["applied"], n["skipped"], n["refused"]), file=err)


def conflicts(cfg, mark, as_json, out, err):
    import fleet_calendar as C
    import fleet_calendar_conflicts as X
    import fleet_inbox as I
    opts = X.settings(cfg)
    if not opts["conflicts"]:
        return
    res, why = X.run(opts, C.now(), mark)
    if why:
        I.report_error(CONFLICTS, why, as_json, out)
        return
    rows, bad = res
    if bad:
        print("INBOX-NOTE %s skipped %d bad record(s)" % (CONFLICTS, bad), file=err)
    for r in rows:
        print(json.dumps({"source": CONFLICTS, "line": X.line(r), "conflict": r}, sort_keys=True) if as_json
              else X.line(r), file=out)


def run(as_json, mark, out=sys.stdout, err=sys.stderr):
    """The poll's calendar forward step. Never raises: a failure here is a line and leaves the poll's result alone."""
    import fleet_inbox as I
    try:
        cfg = I.forward_config(I.config_path(), require_primary=False)
    except I.ConfigError as e:
        I.report_error(SOURCE, str(e).replace(I.config_path() + ": ", "", 1), as_json, out)
        return
    for step in (ingest_all, conflicts):
        try:
            step(cfg, mark, as_json, out, err)
        except Exception as e:  # noqa: BLE001  the mail and chat result of this poll stands whatever happens here
            I.report_error(SOURCE if step is ingest_all else CONFLICTS,
                           "%s failed: %s" % (step.__name__, type(e).__name__), as_json, out)
    out.flush()
