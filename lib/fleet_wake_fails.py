"""A timed wake of `fleet sleep --until` that fails is heard of (issue #1077): the fleet stays paused then, and nobody
reads log/sleep.log.

Each failure is counted in $FLEET_STATE/sleep/wake-failed.json, whichever of the two timers it happened to. The first one
and the last one (TRIES) show a notice on the human's screen, and line() is on top of fleet ls, fleet tick, the info pane,
fleet pause status and fleet sleep --status for as long as that same pause holds. It is a file of its own: a wake that can't
get the run lock fails too, and must not write the sleep's record then. Python 3.8+ stdlib only."""
import json
import os
import time

import fleet_pause as fp

TRIES = 5
LATE = 300  # seconds past the time with nobody left to do it
_mem = {}  # what the disk did not take, by sleep


def path():
    return os.path.join(fp.state_dir(), "sleep", "wake-failed.json")


def read():
    try:
        with open(path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("tries"), int) else None
    except (OSError, ValueError, RecursionError):
        return None


def of(sid):
    """What is known of its failures: the file, or what this process could not write to it."""
    both = [g for g in (read(), _mem.get(sid)) if g and g.get("id") == sid]
    return max(both, key=lambda g: (g["tries"], len(g.get("told") or ()))) if both else None


def tries(sid):
    return (of(sid) or {}).get("tries", 0)


def clear():
    """The sleep is over, or has a new time."""
    _mem.clear()
    try:
        os.unlink(path())
    except OSError:
        pass


def _keep(got):
    """False: the disk did not take it."""
    try:
        fp._write_json(path(), got)
        _mem.pop(got["id"], None)
        return True
    except OSError as e:
        _mem[got["id"]] = got
        print("WARN the failed wake could not be noted: %s" % e, flush=True)
        return False


def note(sid, why, run="fleet wake", stays=False):
    """Count one failure. RUN: the command that ends the pause. STAYS: this process goes on to the next try, so it knows
    what it showed even with a disk that takes no file; any other would show it again each minute, and stays quiet."""
    with fp.held_lock():
        d = fp.read()
        if d is None:  # the pause is gone: the lanes are awake, and only the end of the wake failed
            return
        got = dict(of(sid) or {"id": sid, "tries": 0, "told": []})
        got.update(tries=got["tries"] + 1, at=fp.stamp(), why=" ".join(str(why).split())[:200], run=run, pauseId=d.get("id"))
        kept = _keep(got)
    if kept or stays:
        tell(sid)


def tell(sid):
    """Show what is not shown yet. Noted after it was shown: a kill in between shows it twice, never not at all."""
    got = of(sid)
    if not got or not fp.on():
        return
    due = ["first"] + ["last"] * (got["tries"] >= TRIES)
    if set(due) <= set(got["told"]):
        return
    import fleet_screen_notice as screen
    for bad in screen.show(text(got), "The fleet did not wake up", "fleet"):
        print("WARN no %s about the failed wake" % bad, flush=True)
    with fp.held_lock():
        _keep(dict(of(sid) or got, told=due))


def text(got):
    n = got["tries"]
    return "WAKE FAILED, run: %s. The timed wake failed %s, last at %s: %s. %s" % (
        got["run"], "once" if n == 1 else "%d times" % n, got["at"], got["why"].rstrip("."),
        "It gave up, and the fleet stays paused" if n >= TRIES else "It tries again by itself; the fleet stays paused until then")


def line():
    """What the human has to know of the timed wake of the pause that holds now, or None."""
    d = fp.read()
    if d is None:
        return None
    got = read()
    if got and (d.get("damaged") or got.get("pauseId") == d.get("id")):
        return text(got)
    import fleet_restart
    import fleet_sleep as fs
    try:
        rec = fs.read_record()
    except fleet_restart.Damaged:
        return None
    if (rec and fs.is_ours(rec, d) and isinstance(rec.get("until"), (int, float)) and rec["until"] + LATE < time.time()
            and not fs.timer.alive(rec.get("waker"))):
        return ("WAKE LATE, run: fleet wake. The fleet was to wake by itself at %s, and the process that waited for it is gone"
                % fp.stamp(rec["until"]))
    return None
