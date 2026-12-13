"""The move record of `fleet desks move` (issues #660, #661), used by bin/fleet-desks-restart.

A desk move continues one standing desk on another CLI from a fresh handoff (--cli), or returns it to the session it
had before (--back). Before the runner stops the desk it writes $FLEET_STATE/desks/<DESK>.move.json: the desk's CLI,
session, model and effort (with their sources) before the move, the target, and the relay agent's side run when it was
a side run of the desk. With the record a move cut off half way can be finished or undone (`--recover`), and the
runner rolls a failed launch back to the old session itself. Once the desk is up on the target the old settings go on
the end of the roster row's deskMoves list, which `--back` reads (like cliMoves for `fleet move` of a worker); the
launcher's roster write is a shallow merge (publish_lane_launch -> roster_merge), so the list survives relaunches.

  record DESK --mode cli|back --to-cli C [--relay "ID BOUNDSEC"] [--runner PID]   write the record (refuses one there)
  back-plan DESK            print "CLI SESSION" of the session --back returns to; exit 1 with the reason when none
  apply DESK from|to        put the record's from (or, for --back, to) settings on the roster row
  finish DESK               append the record's from settings to deskMoves and drop the record
  drop DESK                 drop the record
  get DESK FIELD            print a record field (mode, relay, runner, from.cli, from.session_id, to.cli, to.session_id)
  lock DESK FD              take DESK's lane lock on the open descriptor FD (non-blocking); exit 1 when it is held
"""

import fcntl
import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_roster as roster  # noqa: E402

KEYS = ("cli", "session_id", "model", "modelSource", "effort", "effortSource")


def state():
    return Path(roster.state_dir())


def record_path(desk):
    return state() / "desks" / f"{desk}.move.json"


def row_of(desk):
    try:
        rows = json.loads(Path(roster.roster_path()).read_text())
    except (FileNotFoundError, ValueError):
        rows = {}
    row = rows.get(desk)
    return row if isinstance(row, dict) else {}


def settings(row):
    return {key: row.get(key) for key in KEYS}


def read(desk):
    try:
        return json.loads(record_path(desk).read_text())
    except FileNotFoundError:
        return None


def write(desk, data):
    path = record_path(desk)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def fail(msg):
    print(f"FAIL {msg}", file=sys.stderr)
    sys.exit(1)


def back_target(row):
    history = row.get("deskMoves") or []
    if not history:
        return None
    return history[-1]


def cmd_record(desk, args):
    if read(desk) is not None:
        fail(f"{desk} has an unfinished desk move ({record_path(desk)}): run fleet desks move {desk} --recover")
    opts = dict(zip(args[::2], args[1::2]))
    mode = opts.get("--mode")
    if mode not in ("cli", "back"):
        fail("--mode cli|back")
    row = row_of(desk)
    if not row:
        fail(f"no desk named {desk} in the roster")
    if mode == "back":
        to = back_target(row)
        if not to:
            fail(f"{desk} has no previous desk move to go back to")
        to = {key: to.get(key) for key in KEYS}
    else:
        to = {"cli": opts.get("--to-cli")}
    write(desk, {
        "id": uuid.uuid4().hex, "desk": desk, "mode": mode, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "from": settings(row), "to": to, "relay": opts.get("--relay") or None,
        "runner": int(opts["--runner"]) if opts.get("--runner") else None,
    })


def cmd_back_plan(desk):
    row = row_of(desk)
    to = back_target(row)
    if not to or not to.get("cli"):
        fail(f"{desk} has no previous desk move to go back to; use fleet desks move {desk} --cli CLI")
    if not to.get("session_id"):
        fail(f"the {to['cli']} session {desk} left on its last move has no session id, so --back can't resume it;"
             f" use fleet desks move {desk} --cli {to['cli']}")
    print(f"{to['cli']} {to['session_id']}")


def cmd_apply(desk, which):
    rec = read(desk)
    if rec is None:
        fail(f"{desk} has no desk move record")
    if which not in ("from", "to") or (which == "to" and rec["mode"] != "back"):
        fail("apply from|to (to only for --back)")
    values = rec[which]

    def put(rows):
        row = rows.get(desk)
        if not isinstance(row, dict):
            raise KeyError(desk)
        row.update({key: values.get(key) for key in KEYS})
        return rows

    try:
        roster.update(put)
    except KeyError:
        fail(f"no desk named {desk} in the roster")


def cmd_finish(desk):
    rec = read(desk)
    if rec is None:
        fail(f"{desk} has no desk move record")

    def put(rows):
        row = rows.get(desk)
        if isinstance(row, dict):
            row["deskMoves"] = (row.get("deskMoves") or []) + [rec["from"]]
            row["lastDeskMove"] = rec["id"]
        return rows

    roster.update(put)
    record_path(desk).unlink(missing_ok=True)


def cmd_get(desk, field):
    rec = read(desk)
    if rec is None:
        sys.exit(1)
    value = rec
    for part in field.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    if value is not None:
        print(value)


def cmd_lock(desk, fd):
    (state() / "move-locks").mkdir(mode=0o700, parents=True, exist_ok=True)
    want = os.stat(state() / "move-locks" / f"{desk}.lock")
    if not os.path.samestat(os.fstat(fd), want):
        fail(f"descriptor {fd} is not {desk}'s lane lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fail(f"{desk} has a lifecycle command in progress")


def main(argv):
    if len(argv) < 2:
        fail(__doc__.strip().splitlines()[0])
    verb, desk, rest = argv[0], argv[1], argv[2:]
    if verb == "record":
        cmd_record(desk, rest)
    elif verb == "back-plan":
        cmd_back_plan(desk)
    elif verb == "apply" and len(rest) == 1:
        cmd_apply(desk, rest[0])
    elif verb == "finish":
        cmd_finish(desk)
    elif verb == "drop":
        record_path(desk).unlink(missing_ok=True)
    elif verb == "get" and len(rest) == 1:
        cmd_get(desk, rest[0])
    elif verb == "lock" and len(rest) == 1:
        cmd_lock(desk, int(rest[0]))
    else:
        fail(f"unknown: {' '.join(argv)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
