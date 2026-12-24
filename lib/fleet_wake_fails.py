"""A timed wake of `fleet sleep --until` that fails is heard of (issue #1077): the fleet stays paused then, and nobody
reads log/sleep.log.

Each failure is counted in $FLEET_STATE/sleep/wake-failed.json, whichever of the two timers it happened to. The first one
and the last one (TRIES) show a notice on the human's screen, and line() is on top of fleet ls, fleet tick, the info pane,
fleet pause status and fleet sleep --status for as long as that same pause holds. It is a file of its own: a wake that can't
get the run lock fails too, and must not write the sleep's record then. Python 3.8+ stdlib only."""
import contextlib
import json
import os
import re
import time

import fleet_pause as fp

TRIES = 5
WAITS = (60, 300, 900, 2400)  # seconds from each failure to the next try: a disk or tmux in trouble gets time to recover
LATE = 300  # seconds past the time before anyone says so
LONG = 3600  # a run that holds the fleet for longer is no longer a reason to say nothing
_mem = {}  # what the disk did not take, by sleep


def path():
    return os.path.join(fp.state_dir(), "sleep", "wake-failed.json")


def mark():
    """There as long as no notice was shown by a run that can't write: a full disk still takes the removal of a file."""
    return os.path.join(fp.state_dir(), "sleep", "wake-notice-owed")


def read():
    try:
        with open(path(), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("tries"), int):
        return None
    told = d.get("told") if isinstance(d.get("told"), list) else []
    at = d.get("nextAt")
    return dict({"why": "unknown", "run": "fleet wake", "at": "an unknown time", "id": None, "pauseId": None},
                **dict({k: v for k, v in d.items() if isinstance(v, str)}, tries=d["tries"], nextAt=at if isinstance(at, (int, float)) and 0 < at < 4e9 else 0,
                       told=[x for x in told if isinstance(x, str)]))


def of(sid):
    """What is known of its failures: the file, or what this process could not write to it."""
    both = [g for g in (read(), _mem.get(sid)) if g and g.get("id") == sid]
    return max(both, key=lambda g: (g["tries"], len(g.get("told") or ()))) if both else None


def tries(sid):
    return (of(sid) or {}).get("tries", 0)


def next_at(sid):
    """No try before this. One that lies further off than any wait is a clock that was set back."""
    at = (of(sid) or {}).get("nextAt", 0)
    return at if at <= time.time() + max(WAITS) else 0


def clear():
    """The sleep is over, or has a new time."""
    _mem.clear()
    for p in (path(), mark()):
        try:
            os.unlink(p)
        except OSError:
            pass


def start():
    """A sleep with a time to wake."""
    clear()
    with open(mark(), "w"):
        pass


def clock():
    """Seconds that every process of this computer counts alike and that stand still while it sleeps. Not time.monotonic():
    on a Mac that begins at 0 in each process before Python 3.10."""
    return time.clock_gettime(getattr(time, "CLOCK_UPTIME_RAW", time.CLOCK_MONOTONIC))


def busy(rec=None):
    """Another run is at work on the fleet right now. Read only: taking its lock would make a run that starts just now fail."""
    try:
        with open(os.path.join(fp.state_dir(), "restart", ".lock"), encoding="utf-8") as f:
            pid = re.search(r"\(pid (\d+)", f.read())
            if (pid and int(pid.group(1)) != os.getpid() and fp._alive(int(pid.group(1)))
                    and time.time() - os.fstat(f.fileno()).st_mtime < LONG):
                return True
    except (OSError, ValueError):
        pass
    import fleet_sleep_timer as timer
    run = (rec or {}).get("runner")  # a wake between two parts of its work holds no lock
    return bool(timer.alive(run) and run["pid"] != os.getpid() and not hung(rec))


def hung(rec):
    """The wake that claimed this sleep still runs after LONG. By clock(): a laptop closed during a wake is no hang."""
    import fleet_sleep_timer as timer
    run = (rec or {}).get("runner")
    return bool(timer.alive(run) and isinstance(run.get("mono"), (int, float)) and clock() - run["mono"] > LONG)


@contextlib.contextmanager
def _held():
    """fp.held_lock(), or none when it can't be had: a failure must be heard of all the same."""
    try:
        lock = fp.held_lock()
        lock.__enter__()
    except OSError as e:
        print("WARN the failed wake is noted without its lock: %s" % e, flush=True)
        yield
        return
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def hangs(rec):
    return "the wake at work on it (process %d) has not ended for over an hour: end that process first" % rec["runner"]["pid"]


def _record():
    import fleet_restart
    import fleet_sleep as fs
    try:
        return fs.read_record()
    except fleet_restart.Damaged:
        return None


def timers(sid, rec):
    """(the process that waits is alive, the agent is there)"""
    import fleet_sleep_timer as timer
    return timer.alive((rec or {}).get("waker")), timer.LABEL + str(sid) in timer.ours()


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
    what it showed even with a disk that takes no file; any other shows it once (mark)."""
    with _held():
        d = fp.read()
        got = dict(of(sid) or {"id": sid, "tries": 0, "told": []})
        wait = WAITS[min(got["tries"], len(WAITS) - 1)] * fp._float("FLEET_WAKE_RETRY", 1.0)
        got.update(tries=got["tries"] + 1, nextAt=time.time() + wait, at=fp.stamp(), why=" ".join(str(why).split())[:200], run=run, pauseId=(d or {}).get("id"))
        _keep(got)
    if d is None:  # the lanes are awake, and only the end of the wake failed
        return
    tell(sid, stays)


def tell(sid, stays=False):
    """Show what is not shown yet. Noted after it was shown: a kill in between shows it twice, never not at all."""
    got = of(sid)
    if not got or not fp.on():
        return
    due = ["first"] + ["last"] * (got["tries"] >= TRIES)
    if set(due) <= set(got["told"]):
        return
    if not stays:
        with _held():
            kept = _keep(of(sid) or got)
        if not kept:  # what is shown now can't be noted either, and the next process would show it again
            try:
                os.unlink(mark())
            except OSError:
                return
    import fleet_screen_notice as screen
    seen, failed = screen.show(text(got, stays), "The fleet did not wake up", "fleet")
    for bad in failed:
        print("WARN no %s about the failed wake" % bad, flush=True)
    if not seen:  # the next failure, or after the last one the agent, tries again
        return
    with _held():
        now = of(sid)
        if now:  # else a wake has ended it meanwhile
            _keep(dict(now, told=sorted(set(now["told"]) | set(due))))


def text(got, stays=False):
    n = got["tries"]
    end = ("It gave up, and the fleet stays paused" if n >= TRIES else
           "It tries again by itself after %s; the fleet stays paused until then" % fp.stamp(got.get("nextAt") or time.time()) if stays or any(timers(got["id"], _record())) else
           "Nothing is left that tries again, and the fleet stays paused")
    return "WAKE FAILED, run: %s. The timed wake failed %s, last at %s: %s. %s" % (
        got["run"], "once" if n == 1 else "%d times" % n, got["at"], got["why"].rstrip("."), end)


def line():
    """What the human has to know of the timed wake of the pause that holds now, or None."""
    d = fp.read()
    if d is None:
        return None
    got = read()
    if got and (d.get("damaged") or got.get("pauseId") == d.get("id")):
        return text(got)
    import fleet_sleep as fs
    import fleet_sleep_timer as timer
    rec, at = _record(), d.get("wakeAt")
    if rec is None and os.path.lexists(fs.record_path()) and isinstance(at, (int, float)):  # it can't be read
        if at + LATE > time.time() or busy() or timer.ours() and at + LONG > time.time():
            return None  # an agent that is there fails within minutes, and that is counted
        return "WAKE LATE, run: fleet resume. The fleet was to wake by itself at %s, and the record of its sleep can't be read" % fp.stamp(at)
    if not rec or not fs.is_ours(rec, d) or not rec.get("until") or rec["until"] + LATE > time.time() or busy(rec):
        return None
    waits, agent = timers(rec["id"], rec)
    was = "The fleet was to wake by itself at %s" % fp.stamp(rec["until"])
    if hung(rec):
        return "WAKE LATE, run: fleet wake. %s, and %s" % (was, hangs(rec))
    if waits:
        return None
    if agent:
        return "WAKE LATE. %s. It still does, within minutes, if this Mac was off or has just started. If this line stays, run: fleet wake" % was
    return "WAKE LATE, run: fleet wake. %s, and nothing is left that does it" % was
