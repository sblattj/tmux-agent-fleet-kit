#!/usr/bin/env python3
"""fleet watch live-nudge: keep LISTEN on the live call across resumes (issue #134; LISTEN took it from WATCH, #208).

A Claude Code Monitor dies with its session (a resume, an account swap) and stops by itself after 60 minutes, so a
LISTEN desk that relies on one alone misses calls. Two pieces close that gap; neither needs an LLM:

  fleet watch live-nudge hook     LISTEN's SessionStart hook (startup, resume; roles/listen.claude.json). Prints the
                                  "arm the live-call watch now" context for the session, naming the newest live
                                  transcript when one is fresh, and runs `ensure`. Never fails loud.
  fleet watch live-nudge ensure   start `run` in a window of its own tmux session (`<fleet session>-bg`) unless
                                  one already runs
  fleet watch live-nudge run [--once] [--poll S]
                                  poll the live transcript glob; a new file (not announced before, modified within
                                  FRESH seconds) sends LISTEN one LIVE-CALL message through the mesh (inbox + wake)
  fleet watch live-nudge ack      refresh the heartbeat: LISTEN runs it when it arms its live-call Monitor
  fleet watch live-nudge tee      pass stdin to stdout line by line, refreshing the heartbeat on each line; LISTEN
                                  pipes its Monitor through it (`whosaid live follow ... | fleet watch live-nudge tee`)
  fleet watch live-nudge status   the glob, the target, the pid, the heartbeat and the announced files

Re-arm (issue #136): a Monitor stops after 30 to 60 minutes. While the newest announced transcript is still growing
(modified within GROW seconds, $FLEET_LIVE_GROW_SECS, default 180, and its meta line does not say ended) and neither
the heartbeat nor the last nudge is newer than RENUDGE seconds ($FLEET_LIVE_RENUDGE_SECS, default 600), LISTEN gets a
"LIVE-CALL re-arm" message, at most once per RENUDGE seconds. A healthy Monitor piped through `tee` keeps the
heartbeat fresh while lines arrive, so it is never nagged; a quiet call stops growing, so neither is it.

Config: $FLEET_LIVE_GLOB, else "glob" in $FLEET_STATE/live-nudge.json, else ~/Recordings/.live/*.jsonl (where
`whosaid live` writes). Target: $FLEET_LIVE_TO, else "to" in that file, else LISTEN, and none once that desk is gone
(retired by the 1.0 update, or never run on a 1.x kit; lib/fleet_desks_retired.py), an override that names it too: then
no LIVE-CALL message above is sent and only intake (below) tells INBOX of a call. FRESH: $FLEET_LIVE_FRESH_SECS
(default 900), so a restart neither re-fires on old calls nor misses one in progress.
State: $FLEET_STATE/live-nudge/{seen.json, nudged.json, heartbeat, run.pid, run.lock}; log lines go to the mesh log.
While LISTEN is stopped or parked (an account swap in progress) a new file stays pending and is announced once LISTEN
is live again: the watcher never reopens a desk. Python 3.9+ stdlib only.

Opt in to versioned INBOX intake with "inbox": true in live-nudge.json, or run
`fleet watch live-nudge intake` as a separate poller. "inboxLocal": false
(or intake --relay-only) delegates local source selection to the account router.
Use ingest for one whosaid snapshot and follow for one canonical call stream.

Account routing (issue #495, off by default, lib/fleet_account_routing.py) also needs "inbox": true, local intake and
the live switch. Intake then settles which fleet gets a call before LISTEN hears of it: the messages and the hook name
only calls that stay here, and `tee` holds the lines of an unsettled call and drops those of one that went to another
fleet. `tee` needs the call's name in each line for that, so LISTEN adds `--format jsonl` while routing is on.
"""
import argparse
import contextlib
import fcntl
import glob
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("fleet_mesh", os.path.join(HERE, "fleet_mesh.py"))
mesh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mesh)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_auto  # noqa: E402  (issue #142: the automation switch; LISTEN's since #208)
import fleet_desks_retired  # noqa: E402  (issue #505: LISTEN may be retired)
from fleet_relay_file import inbox_enabled  # noqa: E402
import fleet_account_routing as routing  # noqa: E402  (issue #495: which fleet gets a call)
from listen_sources.live_intake import Intake, RouteHeld  # noqa: E402

FROM = "live-nudge"
DEFAULT_GLOB = "~/Recordings/.live/*.jsonl"
FRESH = 900
POLL = 5
GROW = 180
RENUDGE = 600
INTAKE_WAIT = 30
ARM = ("[fleet] LISTEN session %s: arm the live-call watch now, before anything else. Follow the newest live transcript"
       " (your live-call Monitor, `whosaid live follow --agent --cursor-file <f> | fleet watch live-nudge tee`), and re-arm"
       " it whenever it ends (a Monitor stops after 30 to 60 minutes, and a resume does not bring it back). The kit's live-nudge watcher also"
       " messages you (LIVE-CALL) when a new live transcript appears.")


def _cfg():
    p = os.path.join(mesh.state_dir(), "live-nudge.json")
    try:
        with open(p) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def live_glob():
    return os.path.expanduser(os.environ.get("FLEET_LIVE_GLOB") or _cfg().get("glob") or DEFAULT_GLOB)


def target():
    """$FLEET_LIVE_TO, else "to" in live-nudge.json, else LISTEN. None when that desk is gone (#505), the override too:
    INBOX takes calls from intake's own LIVE-CALL notices, so nobody gets this watcher's."""
    return _target()[0]


def no_target():
    """Why target() is None, for the run and status lines."""
    return _target()[1]


def _target():
    """(desk, None) or (None, why). A desks-off.json that can't be read counts as gone for a retired desk: a message
    to it is refused then anyway."""
    env = os.environ.get("FLEET_LIVE_TO")
    over = env or _cfg().get("to")
    to = mesh._check_name(over) if over else "LISTEN"
    try:
        gone = fleet_desks_retired.gone(to.upper())
    except fleet_desks_retired.Unreadable:
        gone = True
    if not gone:
        return to, None
    if over:
        return None, "%s names %s, a retired desk; intake tells INBOX" % (
            "FLEET_LIVE_TO" if env else 'live-nudge.json "to"', to)
    return None, "LISTEN is gone; intake tells INBOX"


def _secs(var, default):
    try:
        return float(os.environ.get(var) or default)
    except ValueError:
        return default


def fresh_secs():
    return _secs("FLEET_LIVE_FRESH_SECS", FRESH)


def grow_secs():
    return _secs("FLEET_LIVE_GROW_SECS", GROW)


def renudge_secs():
    return _secs("FLEET_LIVE_RENUDGE_SECS", RENUDGE)


def _dir():
    d = os.path.join(mesh.state_dir(), "live-nudge")
    os.makedirs(d, exist_ok=True)
    return d


def _seen_path():
    return os.path.join(_dir(), "seen.json")


def load_seen():
    try:
        with open(_seen_path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _hb_path():
    return os.path.join(_dir(), "heartbeat")


def _nudged_path():
    return os.path.join(_dir(), "nudged.json")


def heartbeat():
    """Epoch of the last ack or tee line, 0 when none."""
    try:
        return os.path.getmtime(_hb_path())
    except OSError:
        return 0.0


def ack():
    with open(_hb_path(), "a"):
        pass
    os.utime(_hb_path())


def load_nudged():
    try:
        with open(_nudged_path()) as f:
            d = json.load(f)
        return {k: float(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def meta(path):
    """The transcript's first-line meta dict (`whosaid live` writes {"meta": {"started", "ended", ...}}), else {}."""
    try:
        with open(path) as f:
            d = json.loads(f.readline() or "{}")
        m = d.get("meta") if isinstance(d, dict) else None
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError):
        return {}


def started_at(path):
    m = meta(path)
    try:
        if m.get("started"):
            return float(m["started"])
    except (TypeError, ValueError):
        pass
    st = os.stat(path)
    return float(getattr(st, "st_birthtime", 0) or st.st_mtime)


def age_text(path, now=None):
    now = time.time() if now is None else now
    try:
        mins = max(0, int((now - started_at(path)) // 60))
    except OSError:
        return "call age unknown"
    return "call started just now" if mins < 1 else "call started %d min ago" % mins


def fresh_files(now=None, *, bound_future=False):
    """[(mtime, path)] of live transcripts modified within FRESH seconds, oldest first."""
    now = time.time() if now is None else now
    out = []
    for p in glob.glob(live_glob()):
        try:
            st = os.stat(p)
            m = min(st.st_ctime, st.st_mtime) if bound_future else st.st_mtime
        except OSError:
            continue
        if os.path.isfile(p) and now - m <= fresh_secs():
            out.append((m, p))
    return sorted(out)


def target_live(to):
    """True when the roster row is live and its pane is its own (never reopen a stopped or parked desk)."""
    e = mesh.load_roster().get(to) or {}
    if e.get("status") not in (None, "", "live") or not e.get("pane"):
        return False
    return not mesh.not_own_pane(to, e)


# --- account routing (issue #495) ---
JSONL_HINT = " Account routing is on: run `whosaid live follow` with `--agent --format jsonl`."


def calls_routed():
    """True while intake decides which fleet gets a local call. Off, LISTEN hears every call as before."""
    cfg = _cfg()
    return (cfg.get("inbox") is True and cfg.get("inboxLocal") is not False and routing.active()
            and inbox_enabled())


def _heard_path(path):
    return Path(_dir(), "heard", hashlib.sha256(os.fsencode(os.path.abspath(path))).hexdigest())


def _heard_here(path):
    """LISTEN already follows this call here, so it stays here."""
    return path in load_seen() or os.path.exists(str(_heard_path(path)))


def route_call(path, header):
    """Intake's question for a new local call: the fleet that gets it, or None for this one."""
    path = os.fspath(path)
    if _heard_here(path):
        return None
    try:
        where, fleet = routing.settle("live", header.get("account"), "live:" + path, header.get("started"))
    except Exception as exc:  # not the transcript's fault: try again, don't reject the file
        raise RuntimeError("account routing failed: %s" % type(exc).__name__) from exc
    if where == "hold":
        raise RouteHeld()
    return fleet


def route_wait():
    return _secs("FLEET_LIVE_ROUTE_WAIT_SECS", 2 * routing.HOLD_SECONDS)


_waits = {}  # what live-nudge/unsettled.json says, also when that file can't be written


def _waits_path():
    return os.path.join(_dir(), "unsettled.json")


def load_waits():
    """{path: when the watcher first saw the call unsettled, or "away" once another fleet got it}."""
    try:
        with open(_waits_path()) as f:
            saved = json.load(f)
        saved = {p: v for p, v in saved.items() if v == "away" or type(v) in (int, float)}
    except (OSError, ValueError, AttributeError, RecursionError):
        saved = {}
    return {**saved, **_waits}


def listen_may_hear(path, rejected=False):
    """True once a call is settled as staying here, False when another fleet gets it, None before that or while it can't
    be told. With `rejected`, a file intake rejects may be heard: it can't be routed."""
    try:
        where = live_intake().settled(path)
    except Exception:  # the file or its record can't be read right now; intake reports it
        where = "away" if load_waits().get(path) == "away" else None
    if where in ("here", "away"):
        return where == "here"
    return True if _heard_here(path) or (rejected and where == "rejected") else None


def hear_anyway(path):
    """The wait is over and intake has not settled the call, so it is heard here and stays here: missing a live call is
    worse. Returns listen_may_hear, never None."""
    try:
        with live_intake().locked(5):  # the scanner settles calls under this lock
            may = listen_may_hear(path)
            if may is not None:
                return may
            _mark_heard(path)
    except Exception as exc:
        routing._log("a call heard here could not be marked (%s)" % type(exc).__name__)
    routing._log("a live call was not settled in time, so it is heard here and stays here")
    return True


def _mark_heard(path):
    mark = _heard_path(path)
    mark.parent.mkdir(mode=0o700, exist_ok=True)
    for old in mark.parent.iterdir():
        with contextlib.suppress(OSError):
            if time.time() - old.stat().st_mtime > 14 * 86400:
                old.unlink()
    mark.touch()


def wait_settled(path, end=None):
    """listen_may_hear, waiting while the call is unsettled, until `end` (time.monotonic) at most."""
    end = time.monotonic() + route_wait() if end is None else end
    while True:
        may = listen_may_hear(path)
        if may is not None:
            return may
        if time.monotonic() >= end:
            return hear_anyway(path)
        time.sleep(0.5)


def calls_to_hear(paths):
    """Those LISTEN may hear of now. One that stays unsettled too long, or can't be read for that long, is one of them.
    The times are saved, because a growing file never gets old and the watcher can be restarted."""
    before, now = load_waits(), time.time()
    waits = {p: v for p, v in before.items() if os.path.lexists(p)}
    heard = set()
    for p in paths:
        may = listen_may_hear(p, rejected=True)
        if may is None:
            first = waits.get(p)
            if type(first) not in (int, float) or first > now:
                first = waits[p] = now
            if now - first >= route_wait():
                may = hear_anyway(p)
        elif may:
            waits.pop(p, None)
        if may is False:
            waits[p] = "away"
        elif may:
            heard.add(p)
    _waits.clear()
    _waits.update(waits)
    if waits != before:
        try:
            mesh._atomic_write(_waits_path(), json.dumps(waits, indent=2, sort_keys=True) + "\n")
        except OSError as exc:
            routing._log("the times of unsettled calls can't be saved (%s)" % type(exc).__name__)
    return heard


def unsettled():
    """For `fleet inbox routing status`: (calls intake has not settled, calls heard here for that reason)."""
    def open_(path):
        try:
            return live_intake().settled(path) is None
        except Exception:
            return load_waits().get(path) != "away"
    try:
        marks = len(os.listdir(os.path.join(_dir(), "heard")))
    except FileNotFoundError:
        marks = 0
    return sum(open_(p) for _, p in fresh_files()), marks


class Gate:
    """What `tee` passes on while calls are routed. It reads the call's name from each jsonl line. Lines of a call that
    isn't settled are kept until it is. Each call waits once, beside the others, and lines of other calls go on."""

    def __init__(self):
        self.known = {}
        self.held = {}  # {session: (path, end of its wait, its lines)}
        self.logged = set()
        self.asked = None  # (when, calls_routed()): it reads several settings files, too slow for every line

    def note(self, text):
        if text not in self.logged:
            self.logged.add(text)
            mesh.log("live-nudge: tee: " + text)

    def routed(self):
        if self.asked is None or time.monotonic() - self.asked[0] >= 1:
            self.asked = (time.monotonic(), calls_routed())
        return self.asked[1]

    def take(self, line):
        """The lines to print now that this one has arrived."""
        try:
            if self._passes(line):
                return [line]
        except Exception as exc:
            self.note("routing state can't be read, so lines pass unchecked (%s)" % type(exc).__name__)
            return [line]
        return []

    def _passes(self, line):
        if not self.held and not routing.enabled():
            return True
        try:
            session = json.loads(line).get("session")
        except (ValueError, AttributeError, RecursionError):
            session = None
        if not isinstance(session, str) or not session:
            if line.strip() and self.routed():
                self.note("lines without a call name pass unchecked; use --agent --format jsonl")
            return True
        if session in self.held:
            self.held[session][2].append(line)
            return False
        if not self.routed():
            return True
        if session not in self.known:
            paths = [p for p in glob.glob(live_glob()) if Path(p).stem == session]
            if len(paths) != 1:
                self.note("no single transcript for a call, so its lines pass unchecked")
                return True
            may = listen_may_hear(paths[0])
            if may is None:
                self.held[session] = (paths[0], time.monotonic() + route_wait(), [line])
                return False
            self.known[session] = may
        return self.known[session]

    def look(self):
        """The held lines that may be printed now."""
        out = []
        for session, (path, end, lines) in list(self.held.items()):
            try:
                may = listen_may_hear(path) if self.routed() else True
                if may is None and time.monotonic() >= end:
                    may = hear_anyway(path)
            except Exception as exc:
                self.note("routing state can't be read, so lines pass unchecked (%s)" % type(exc).__name__)
                may = True
            if may is not None:
                del self.held[session]
                self.known[session] = may
                out += lines if may else []
        return out


def tee():
    """Copy stdin to stdout line by line, through the gate. No thread: one blocked on stdin can crash Python's exit."""
    gate, rest, acked, looked, more = Gate(), b"", 0.0, 0.0, True

    def put(lines):
        if lines:
            sys.stdout.buffer.write(b"".join(lines))
            sys.stdout.buffer.flush()

    while more or gate.held:
        if not more:
            time.sleep(0.2)
        elif not gate.held or select.select([0], [], [], 0.5)[0]:
            data = os.read(0, 65536)
            more = bool(data)
            *lines, rest = (rest + data).split(b"\n")
            lines = [line + b"\n" for line in lines]
            if rest and not more:
                lines.append(rest)
            for line in lines:
                put(gate.take(line))
            if lines and time.time() - acked >= 5:  # one touch per 5s is plenty for a 600s re-arm window
                with contextlib.suppress(OSError):
                    ack()
                acked = time.time()
        if gate.held and time.monotonic() - looked >= 0.5:
            put(gate.look())
            looked = time.monotonic()
    return 0


def auto_gate():
    """False while LISTEN auto is off (#142; `fleet auto off listen`, or WATCH's entry when LISTEN has none, #208): the timer-driven nudges (new call, re-arm) are not sent. The skip is
    logged once per off period (marker file holds the period's `since`). hook, ack, tee and status never call this."""
    marker = os.path.join(_dir(), "auto-skip")
    st = fleet_auto.state("listen")
    if st["on"]:
        if os.path.exists(marker):
            os.remove(marker)
        return True
    period = str(st["since"])
    try:
        said = open(marker).read().strip()
    except OSError:
        said = None
    if said != period:
        mesh.log("live-nudge: auto off, timer nudges to %s skipped (%s)" % (target(), st["text"]))
        mesh._atomic_write(marker, period + "\n")
    return False


def scan(now=None):
    """One pass. Returns a list of (path, result) for files announced this pass ('pending' rows when LISTEN is down).
    Nothing when there is no target (LISTEN is gone; intake tells INBOX)."""
    to = target()
    if to is None or not auto_gate():
        return []
    seen = load_seen()
    globbed = set(glob.glob(live_glob()))
    gone = [p for p in seen if p not in globbed]
    for p in gone:
        del seen[p]
    nudged = load_nudged()
    for p in [p for p in nudged if p not in globbed]:
        del nudged[p]
    t = time.time() if now is None else now
    fresh = fresh_files(now)
    hint = ""
    if calls_routed():
        # A call announced here then stays here (route_call).
        heard = calls_to_hear([p for _, p in fresh])
        fresh = [(m, p) for m, p in fresh if p in heard]
        hint = JSONL_HINT
    new = [(m, p) for m, p in fresh if p not in seen]
    done = []
    live = None
    if new:
        live = target_live(to)
        if not live:
            done = [(p, "pending: %s is not live" % to) for _, p in new]
            new = []
    for m, p in new:
        msg = ("LIVE-CALL new live transcript: %s (%s). Arm the live-call watch on it now (your first standing duty):"
               " follow it with your live-call Monitor piped through `fleet watch live-nudge tee` until the call"
               " ends.%s" % (p, age_text(p, t), hint))
        res = mesh.deliver(FROM, to, msg)
        seen[p] = mesh.now()
        nudged[p] = t
        mesh.log("live-nudge: %s -> %s: %s" % (os.path.basename(p), to, res.split("\n")[0][:160]))
        done.append((p, res))
    # re-arm: the newest announced transcript still grows and nothing (ack, tee line, nudge) is newer than RENUDGE
    renudged = False
    cur = [(m, p) for m, p in fresh if p in seen and p not in [q for _, q in new]]
    if cur:
        m, p = cur[-1]
        if p not in nudged:  # announced by an older watcher (or before a restart): start the window now, never at 0
            nudged[p] = t
        quiet = t - max(heartbeat(), nudged[p])
        if t - m <= grow_secs() and not meta(p).get("ended") and quiet >= renudge_secs():
            if live is None:
                live = target_live(to)
            if live:
                msg = ("LIVE-CALL re-arm: %s is still growing (%s) and nothing has acked the live-call watch for %d"
                       " min. If your live-call Monitor ended (they stop after 30 to 60 minutes), re-arm it now, piped"
                       " through `fleet watch live-nudge tee`; or run `fleet watch live-nudge ack` if it is still"
                       " running.%s" % (p, age_text(p, t), int(quiet // 60), hint))
                res = mesh.deliver(FROM, to, msg)
                nudged[p] = t
                renudged = True
                mesh.log("live-nudge: re-arm %s -> %s: %s" % (os.path.basename(p), to, res.split("\n")[0][:160]))
                done.append((p, res))
    if new or gone:
        mesh._atomic_write(_seen_path(), json.dumps(seen, indent=2, sort_keys=True) + "\n")
    if new or renudged or nudged != load_nudged():
        mesh._atomic_write(_nudged_path(), json.dumps(nudged, indent=2, sort_keys=True) + "\n")
    return done


def run(once=False, poll=POLL):
    lk = open(os.path.join(_dir(), "run.lock"), "a+")
    try:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("live-nudge: another watcher already runs (pid %s)" % _pid())
        return 0
    mesh._atomic_write(os.path.join(_dir(), "run.pid"), "%d\n" % os.getpid())
    print("live-nudge: watching %s for %s" % (live_glob(), target() or "nobody (%s)" % no_target()))
    sys.stdout.flush()
    intake = None
    while True:
        early = routing.enabled() and _cfg().get("inbox") is True
        if early:  # settle which fleet gets a call before LISTEN hears of it
            if intake is None or not intake.is_alive():
                intake = threading.Thread(target=run_intake, daemon=True)
                intake.start()
            intake.join(INTAKE_WAIT)  # a stuck one must not keep LISTEN from hearing of calls
        try:
            for p, res in scan():
                print("%s %s: %s" % (mesh.now(), os.path.basename(p), res.split("\n")[0][:160]))
                sys.stdout.flush()
        except Exception as e:  # a bad file or a roster race must not end the watcher
            mesh.log("live-nudge: scan failed: %s" % e)
        if intake and intake.is_alive():
            routing._log("live intake is still busy, so calls may not be settled in time")
            if once:
                intake.join()
        elif not early:
            run_intake()
        if once:
            return 0
        time.sleep(poll)


def run_intake():
    cfg = _cfg()
    if cfg.get("inbox") is True:
        try:
            scan_intake(cfg.get("inboxLocal") is False)
        except Exception as exc:
            mesh.log("live-nudge: intake scan failed: %s" % type(exc).__name__)


def live_intake(route=None):
    days = _cfg().get("inboxRetentionDays", 14)
    if type(days) is not int or days < 1:
        raise ValueError("inboxRetentionDays must be a positive integer")
    return Intake(target_live, renudge_secs(), days, route)


def scan_intake(relay_only):
    try:
        local_files = None if relay_only else lambda now: fresh_files(now, bound_future=True)
        errors = live_intake(route_call if calls_routed() else None).scan(local_files, inbox_enabled())
    except Exception as exc:
        errors = [str(exc)]
    routing.tick()
    for error in errors:
        print("live-intake: %s" % error, file=sys.stderr, flush=True)
    if _cfg().get("inboxProbes") is True:  # #493: in its own process, so a slow repo read never delays intake
        try:
            import fleet_call_probes
            fleet_call_probes.spawn_tick()
        except Exception as exc:  # intake goes on without it, and the next scan tries again
            print("live-intake: call probes did not start: %s" % exc, file=sys.stderr, flush=True)
    return bool(errors)


# --- fleet tick's live-call check (issue #605) ---
INTAKE_STALE = 120


def intake_stale_secs():
    return _secs("FLEET_LIVE_INTAKE_STALE_SECS", INTAKE_STALE)


def intake_scanned():
    """Epoch of intake's last local scan (live-intake/local-scan.json, written on every pass), 0 when never."""
    p = os.path.join(mesh.state_dir(), "live-intake", "local-scan.json")
    try:
        with open(p) as f:
            value = json.load(f)
        if type(value) in (int, float) and math.isfinite(value):
            return float(value)
    except (OSError, ValueError, RecursionError):
        pass
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0.0


def _alert_path():
    return os.path.join(_dir(), "intake-alert.json")


def tick(now=None):
    """One pass for `fleet tick`, only while INBOX takes local calls ("inbox": true, local intake). The watcher that
    runs intake is started again when it is not running and INBOX is live, the way `fleet desks up` starts it. While a
    whosaid call is active (fresh, not ended, live switch on) and intake has not scanned for intake_stale_secs(), DECIDE
    gets one line per stale streak. Returns the lines to print."""
    cfg = _cfg()
    if cfg.get("inbox") is not True or cfg.get("inboxLocal") is False:
        return []
    out = []
    was_running = running()
    if not was_running and target_live("INBOX"):
        out.append(ensure())
    t = time.time() if now is None else now
    calls = [p for _, p in fresh_files(t) if not meta(p).get("ended")]
    scanned = intake_scanned()
    stale = bool(calls) and t - scanned > intake_stale_secs() and inbox_enabled()
    try:
        with open(_alert_path()) as f:
            alert = json.load(f)
        alert = alert if isinstance(alert, dict) else {}
    except (OSError, ValueError, RecursionError):
        alert = {}
    if not stale:
        if alert:
            os.remove(_alert_path())
            mesh.log("live-nudge: tick: live intake is scanning again")
        return out
    if alert.get("since"):
        return out
    since = int(t * 1000)  # ms: two streaks within a second keep their own message id
    ago = "has never scanned" if not scanned else "last scanned %d min ago" % ((t - scanned) // 60)
    how = ("its watcher was not running and was started again (%s)" % out[-1]) if not was_running and out else (
        "its watcher was not running and INBOX is not live, so it was not started" if not was_running else
        "its watcher is running but not scanning; see `fleet watch live-nudge status` and the mesh log")
    text = ("LIVE-INTAKE stale: %d whosaid live call%s active (%s) but live intake %s, so INBOX may not know of %s;"
            " %s." % (len(calls), " is" if len(calls) == 1 else "s are", age_text(calls[-1], t), ago,
                      "it" if len(calls) == 1 else "them", how))
    res = mesh.deliver(FROM, mesh.desk_name(), text, message_id="live-intake-stale-%d" % since)
    mesh.log("live-nudge: tick: intake stale during a live call: %s" % res.split("\n")[0][:160])
    mesh._atomic_write(_alert_path(), json.dumps({"since": since}) + "\n")
    out.append("live-nudge: told %s: live intake is stale during a live call" % mesh.desk_name())
    return out


def _pid():
    try:
        with open(os.path.join(_dir(), "run.pid")) as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def running():
    """True when some process holds the run lock."""
    try:
        lk = open(os.path.join(_dir(), "run.lock"), "a+")
    except OSError:
        return False
    try:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
    lk.close()
    return False


def bg_session():
    """The watcher's own tmux session on the fleet's server: `<fleet session>-bg`, so the fleet session's windows,
    indices and `fleet cleanup` scan never see it, and it outlives any desk process (a resume, an account swap)."""
    return (os.environ.get("FLEET_TMUX_SESSION") or "fleet") + "-bg"


def ensure(retry=None):
    """Start `run` in a detached tmux window of bg_session() unless one already runs. Returns a status line. A window
    tmux fails to fork (a dry pty pool, issue #190) is retried for `retry` seconds (default FLEET_PANE_RETRY, 30)."""
    if running():
        return "live-nudge: already running (pid %s)" % _pid()
    bg = bg_session()
    env = "FLEET_STATE=%s" % shlex.quote(mesh.state_dir())
    for k in ("FLEET_LIVE_GLOB", "FLEET_LIVE_TO", "FLEET_LIVE_FRESH_SECS", "FLEET_TMUX_SOCKET", "FLEET_TMUX_SESSION"):
        if os.environ.get(k):
            env += " %s=%s" % (k, shlex.quote(os.environ[k]))
    cmd = "env %s %s %s run" % (env, shlex.quote(sys.executable), shlex.quote(os.path.abspath(__file__)))
    if mesh._run(mesh._tmux_argv("has-session", "-t", "=" + bg))[0]:
        argv = ("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=%s:" % bg, "-n", "live-nudge", cmd)
    else:
        argv = ("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", bg, "-n", "live-nudge", cmd)
    out, err = mesh.tmux_new_pane(*argv, retry=retry)
    pane = (out or "").strip()
    if not pane:
        return "live-nudge: could not start its tmux window in session %s%s" % (bg, ": " + err if err else "")
    return "live-nudge: started in tmux session %s (pane %s)" % (bg, pane)


# the SessionStart hook has 20 s (roles/listen.claude.json): its pane retry stops well inside that, so a dry pty pool
# costs the watcher window, never the hook's ARM text
HOOK_PANE_RETRY = 8


def hook(stdin_text):
    try:
        src = (json.loads(stdin_text or "{}") or {}).get("source") or "start"
    except ValueError:
        src = "start"
    text = ARM % src
    try:
        files = fresh_files()
        if calls_routed():
            files = [(m, p) for m, p in files if listen_may_hear(p)]
            text += JSONL_HINT
        if files:
            text += " Newest live transcript: %s." % files[-1][1]
        text += " (%s)" % ensure(retry=min(mesh.pane_retry(), HOOK_PANE_RETRY))
    except Exception as e:
        text += " (live-nudge watcher not checked: %s)" % e
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}})


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet watch live-nudge", description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd")
    r = sp.add_parser("run")
    r.add_argument("--once", action="store_true")
    r.add_argument("--poll", type=float, default=POLL)
    sp.add_parser("ensure")
    sp.add_parser("hook")
    sp.add_parser("status")
    sp.add_parser("ack")
    sp.add_parser("tee")
    intake = sp.add_parser("intake", help="scan local whosaid and authenticated relay drops for INBOX")
    intake.add_argument("--once", action="store_true")
    intake.add_argument("--poll", type=float, default=POLL)
    intake.add_argument("--relay-only", action="store_true")
    ingest = sp.add_parser("ingest", help="import one whosaid snapshot, optionally forwarding to a peer fleet")
    ingest.add_argument("whosaid_path", type=Path)
    ingest.add_argument("--to", metavar="FLEET[:RELAY]")
    follow = sp.add_parser("follow", help="stream versioned transcript JSONL through the call end")
    follow.add_argument("call_id")
    follow.add_argument("--after", type=int, default=-1, metavar="SEQ")
    follow.add_argument("--once", action="store_true")
    follow.add_argument("--poll", type=float, default=1)
    follow.add_argument("--max-secs", type=float, default=None, metavar="S",
                        help="stop after S seconds with a rearm line (default $FLEET_LIVE_FOLLOW_MAX_SECS or 1500; 0: never)")
    sp.add_parser("tick", help="fleet tick's live-call check: restart a stopped watcher, tell DECIDE of stale intake")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "intake":
            if not math.isfinite(a.poll) or a.poll <= 0:
                raise ValueError("expected a positive --poll")
            while True:
                failed = scan_intake(a.relay_only)
                if a.once:
                    return int(failed)
                time.sleep(a.poll)
        if a.cmd == "ingest":
            if not inbox_enabled():
                print("live-intake: INBOX live source is paused", file=sys.stderr)
                return 1
            to = a.to
            if to is not None and routing.relay.FLEET_NAME.fullmatch(to.partition(":")[0]):
                to = routing.relay.typed_ref(to)  # a peer on two relays is refused, never guessed (#888)
            print(live_intake().ingest(a.whosaid_path, to))
            return 0
        if a.cmd == "follow":
            live_intake().follow(a.call_id, a.after, a.once, a.poll, inbox_enabled, a.max_secs)
            return 0
    except (ValueError, OSError) as exc:
        print("live-intake: %s" % exc, file=sys.stderr)
        return 1
    if a.cmd == "run":
        return run(a.once, a.poll)
    if a.cmd == "tick":
        for line in tick():
            print(line)
        return 0
    if a.cmd == "ensure":
        print(ensure())
        return 0
    if a.cmd == "hook":
        try:
            print(hook(sys.stdin.read() if not sys.stdin.isatty() else ""))
        except Exception:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                     "additionalContext": ARM % "start"}}))
        return 0
    if a.cmd == "ack":
        ack()
        print("live-nudge: heartbeat refreshed")
        return 0
    if a.cmd == "tee":
        return tee()
    if a.cmd == "status":
        hb = heartbeat()
        print("glob %s\nto %s\nrunning %s (pid %s)\nheartbeat %s" % (
            live_glob(), target() or "none (%s)" % no_target(), running(), _pid(), "%ds ago" % (time.time() - hb) if hb else "never"))
        for p, at in sorted(load_seen().items()):
            print("announced %s %s" % (at, p))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
