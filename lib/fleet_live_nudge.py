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
`whosaid live` writes). Target: $FLEET_LIVE_TO, else "to" in that file, else LISTEN. FRESH: $FLEET_LIVE_FRESH_SECS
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
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("fleet_mesh", os.path.join(HERE, "fleet_mesh.py"))
mesh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mesh)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_auto  # noqa: E402  (issue #142: the automation switch; LISTEN's since #208)
from fleet_relay_file import inbox_enabled  # noqa: E402
import fleet_account_routing as routing  # noqa: E402  (issue #495: which fleet gets a call)
from listen_sources.live_intake import Intake, RouteHeld  # noqa: E402

FROM = "live-nudge"
DEFAULT_GLOB = "~/Recordings/.live/*.jsonl"
FRESH = 900
POLL = 5
GROW = 180
RENUDGE = 600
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
    return mesh._check_name(os.environ.get("FLEET_LIVE_TO") or _cfg().get("to") or "LISTEN")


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
    return path in load_seen() or _heard_path(path).exists()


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


def listen_may_hear(path):
    """True once a call is settled as staying here, False when another fleet gets it, None before that."""
    where = live_intake().settled(path)
    if where in ("here", "away"):
        return where == "here"
    return True if _heard_here(path) else None


def stays_here(path, rejected=False):
    """listen_may_hear for a list of calls: one whose file or record can't be read right now is left for the next
    pass, so the others are still heard. With `rejected`, a file intake rejects counts too."""
    try:
        return bool(listen_may_hear(path) or (rejected and live_intake().settled(path) == "rejected"))
    except Exception:  # intake reports the file
        return False


def wait_settled(path):
    """listen_may_hear, waiting while the call is unsettled. If intake never settles it, the call is heard here and
    stays here: missing a live call is worse."""
    limit = time.monotonic() + _secs("FLEET_LIVE_ROUTE_WAIT_SECS", 2 * routing.HOLD_SECONDS)
    while True:
        may = listen_may_hear(path)
        if may is not None:
            return may
        if time.monotonic() >= limit:
            break
        time.sleep(0.5)
    with live_intake().locked():  # the scanner settles calls under this lock
        may = listen_may_hear(path)
        if may is None:
            mark = _heard_path(path)
            mark.parent.mkdir(mode=0o700, exist_ok=True)
            for old in mark.parent.iterdir():
                with contextlib.suppress(OSError):
                    if time.time() - old.stat().st_mtime > 14 * 86400:
                        old.unlink()
            mark.touch()
            mesh.log("live-nudge: a call was not settled in time, so it is heard here")
            may = True
    return may


class Gate:
    """What `tee` passes on while calls are routed. It reads the call's name from each jsonl line."""

    def __init__(self):
        self.known = {}
        self.logged = set()

    def note(self, text):
        if text not in self.logged:
            self.logged.add(text)
            mesh.log("live-nudge: tee: " + text)

    def passes(self, line):
        try:
            if not routing.enabled():
                return True
            try:
                session = json.loads(line).get("session")
            except (ValueError, AttributeError, RecursionError):
                session = None
            if not isinstance(session, str) or not session:
                if line.strip() and calls_routed():
                    self.note("lines without a call name pass unchecked; use --agent --format jsonl")
                return True
            if session not in self.known:
                if not calls_routed():
                    return True
                paths = [p for p in glob.glob(live_glob()) if Path(p).stem == session]
                if len(paths) != 1:
                    self.note("no single transcript for a call, so its lines pass unchecked")
                    return True
                self.known[session] = wait_settled(paths[0])
            return self.known[session]
        except Exception as exc:
            self.note("routing state can't be read, so lines pass unchecked (%s)" % type(exc).__name__)
            return True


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
    """One pass. Returns a list of (path, result) for files announced this pass ('pending' rows when LISTEN is down)."""
    if not auto_gate():
        return []
    to = target()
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
        # A file intake rejects can't be routed. It is announced as before and then stays here (route_call).
        fresh = [(m, p) for m, p in fresh if stays_here(p, rejected=True)]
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
    print("live-nudge: watching %s for %s" % (live_glob(), target()))
    sys.stdout.flush()
    while True:
        early = routing.enabled() and _cfg().get("inbox") is True
        if early:  # settle which fleet gets a call before LISTEN hears of it
            run_intake()
        try:
            for p, res in scan():
                print("%s %s: %s" % (mesh.now(), os.path.basename(p), res.split("\n")[0][:160]))
                sys.stdout.flush()
        except Exception as e:  # a bad file or a roster race must not end the watcher
            mesh.log("live-nudge: scan failed: %s" % e)
        if not early:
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
            files = [(m, p) for m, p in files if stays_here(p)]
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
    ingest.add_argument("--to", metavar="FLEET")
    follow = sp.add_parser("follow", help="stream versioned transcript JSONL through the call end")
    follow.add_argument("call_id")
    follow.add_argument("--after", type=int, default=-1, metavar="SEQ")
    follow.add_argument("--once", action="store_true")
    follow.add_argument("--poll", type=float, default=1)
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
            print(live_intake().ingest(a.whosaid_path, a.to))
            return 0
        if a.cmd == "follow":
            live_intake().follow(a.call_id, a.after, a.once, a.poll, inbox_enabled)
            return 0
    except (ValueError, OSError) as exc:
        print("live-intake: %s" % exc, file=sys.stderr)
        return 1
    if a.cmd == "run":
        return run(a.once, a.poll)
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
        last = 0.0
        gate = Gate()
        for line in sys.stdin:
            if gate.passes(line):
                sys.stdout.write(line)
                sys.stdout.flush()
            if time.time() - last >= 5:  # one touch per 5s is plenty for a 600s re-arm window
                try:
                    ack()
                except OSError:
                    pass
                last = time.time()
        return 0
    if a.cmd == "status":
        hb = heartbeat()
        print("glob %s\nto %s\nrunning %s (pid %s)\nheartbeat %s" % (
            live_glob(), target(), running(), _pid(), "%ds ago" % (time.time() - hb) if hb else "never"))
        for p, at in sorted(load_seen().items()):
            print("announced %s %s" % (at, p))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
