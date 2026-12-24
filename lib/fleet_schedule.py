#!/usr/bin/env python3
"""fleet schedule (part of issue #505): the jobs a 1.x fleet runs on a timer, with no desk and no model.

  fleet schedule status [--json]   is it running, and each job's last run; exit 1 when it is not running or a job fails
  fleet schedule start             start it, also after a stop
  fleet schedule stop              end it and its running jobs; it stays down until `start`
  fleet schedule ensure            start it unless it runs, was stopped, or must not run yet (`fleet tick`, `desks up`)

Jobs (JOBS below), each in its own process with its own time limit, never two of the same job at once:
  pr-lanes   fleet pr-lanes sync          every pr-poller/schedule.json intervalSec (180)
  pr-poll    fleet pr-loop poll once      the same, once that sync has ended or has run for 60 s;
                                          not on a fleet without watch.json, which names the repos
  pr-new     fleet pr-loop find-new       every prSweep.everyMin minutes (15) of watch.json; it does nothing while
                                          PR lanes are off. Without that file it asks DECIDE which repos to follow;
                                          the accept writes the file and turns PR lanes on
  learn      fleet learn sync --json      every 30 minutes; does nothing while LEARN auto is off, the default until
                                          `fleet decisions lessons on` (`fleet auto status learn`)
  decisions  fleet decisions upkeep       every 180 s
  calendar   fleet inbox calendar busy    every 300 s: runs the accepted calendar sources (inbox.toml kind = "calendar")
                                          and writes calendar/busy.json, times only; with none it does nothing (#596)
  calendar-forward  fleet inbox calendar forward   every 300 s: opt-in ([calendar_forward] in inbox.toml, off by
                                          default), scrubbed CAL-EVENT records to the primary fleet's INBOX; off, no
                                          relay.json or this being the primary fleet: one skipped line (#651)
  kiro-usage fleet burn kiro record --if-older 840   every 900 s: Kiro's plan reading for view 5 (`kiro-cli chat
                                          --v2 --no-interactive /usage`, no model turn); with no Kiro lane or role it
                                          does nothing; `fleet auto off kiro-usage` makes it do nothing (#743)
  tick-hooks fleet tick --hooks-only      every 120 s: the clock work that used to wait for ROUTE's `fleet tick`
                                          (#787): cron and expiry desk wakes, register_renew, the overdue wake WARN
                                          (to ROUTE once per streak), RECHECKs of holds on ROUTE and the relay restart.
                                          No table, no park; it shares wake.json and the hooks lock with `fleet tick`
  idle-compact  fleet idle-compact tick   every 120 s, only while roles.toml [idle_compact] names a time (#1062)
  keep-warm  fleet keep-warm tick         every 120 s, only while roles.toml [keep_warm] names a time (#1076),
                                          or once more to end a copy that a killed run left behind

The supervisor is one plain loop in the tmux session `<fleet session>-bg`. It only starts `job NAME` processes, so a job
that hangs or fails never holds up another one. The `job` process keeps the time limit, also when the supervisor dies.
Three failures in a row send ROUTE one message, and DECIDE too for the PR jobs, so the human hears that PRs are no
longer followed. The next message comes only after a success in between.

It never runs on a kit before 1.0, nor while the roster has a desk that 1.0 retires and `fleet update` has not retired yet.
After a reboot the first `fleet tick` or `fleet desks up` starts it. FLEET_SCHEDULE_SPAWN=0 in their environment keeps
them from doing so (the kit's tests set it); `fleet schedule start` still works.
State: $FLEET_STATE/schedule/ {run.lock, hold, NAME.lock, NAME.json, NAME.out, NAME.err}. Python 3.9+ stdlib only.
"""
import argparse
import contextlib
import fcntl
import json
import os
import shlex
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_desks_retired as retired  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
from fleet_kit_code import KIT, kit_fingerprint  # noqa: E402

SENDER = "schedule"
INTERVAL = 180
SYNC_HEAD_START = 60
TELL_AFTER = 3
CODE_CHECK = 30
GRACE = 10
ROSTER_UNAVAILABLE = "cannot read roster.json"
JOBS = {
    "pr-lanes": ("pr-lanes", "sync"),
    "pr-poll": ("pr-loop", "poll", "once"),
    "pr-new": ("pr-loop", "find-new"),
    "learn": ("learn", "sync", "--json"),
    "decisions": ("decisions", "upkeep"),
    "calendar": ("inbox", "calendar", "busy"),
    "calendar-forward": ("inbox", "calendar", "forward"),
    "kiro-usage": ("burn", "kiro", "record", "--if-older", "840"),
    "tick-hooks": ("tick", "--hooks-only"),
    "idle-compact": ("idle-compact", "tick"),
    "keep-warm": ("keep-warm", "tick"),
}
TICK_HOOKS_EVERY = 120  # #787: a cron:15m wake lands at most 2 minutes late with nobody ticking
# calendar job -> (its state file under calendar/, what a status line calls its runs). #1036
CALENDAR_JOBS = {"calendar": ("busy.json", "calendar read job"),
                 "calendar-forward": ("forward-state.json", "calendar forward")}
PR_JOBS = ("pr-lanes", "pr-poll", "pr-new")
PASS_ENV = ("HOME", "PATH", "FLEET_TMUX_SOCKET", "FLEET_TMUX_SESSION", "FLEET_ROLES_FILE", "FLEET_CONFIG_DIR",
            "XDG_CONFIG_HOME", "XDG_STATE_HOME", "CLAUDE_CONFIG_DIR", "FLEET_CLAUDE_HOME", "FLEET_CLAUDE_JSON",
            "FLEET_CLAUDE_BIN", "FLEET_BIN", "FLEET_ROUTE", "FLEET_DECIDE", "FLEET_GH_BIN", "FLEET_SCHEDULE_SCALE",
            "FLEET_INBOX_CONFIG", "FLEET_KIRO_BIN", "KIRO_HOME")  # the last two: kiro-usage (#743)


# ---------------------------------------------------------------- state

def path(name):
    d = os.path.join(mesh.state_dir(), "schedule")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, name)


def read(name):
    try:
        with open(path(name)) as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def scaled(seconds):
    """Tests shorten every time with FLEET_SCHEDULE_SCALE."""
    return seconds * mesh._env_float("FLEET_SCHEDULE_SCALE", 1.0)


def timestamp(value):
    """Epoch seconds for a usable scheduler stamp, bounded at year 9999."""
    if type(value) in (float, int) and 0 < value <= 253402300799:
        return value
    return 0


def stamp(t):
    t = timestamp(t)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t else "never"


def _sources():
    """How many sources `fleet learn sync` may poll: those in sources.json, else in watch.json."""
    for name in ("sources.json", "watch.json"):
        try:
            with open(os.path.join(mesh.state_dir(), name)) as f:
                got = json.load(f).get("sources")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(got, (list, dict)):
            return len(got)
    return 0


def _every_min():
    import fleet_pr_repos
    try:
        n = (fleet_pr_repos.sweep_block(mesh.state_dir()) or {}).get("everyMin")
    except RecursionError:
        n = None
    return min(n, 10080) if type(n) is int and n > 0 else 15


def interval(job):
    if job == "learn":
        return scaled(1800)
    if job == "decisions":
        return scaled(INTERVAL)
    if job in ("calendar", "calendar-forward"):
        return scaled(300)
    if job == "kiro-usage":
        return scaled(900)
    if job in ("tick-hooks", "idle-compact", "keep-warm"):
        return scaled(TICK_HOOKS_EVERY)
    if job == "pr-new":
        return scaled(60 * _every_min())
    try:
        with open(os.path.join(mesh.state_dir(), "pr-poller", "schedule.json")) as f:
            sec = json.load(f).get("intervalSec")
    except (OSError, ValueError, AttributeError):
        sec = None
    ok = isinstance(sec, (int, float)) and not isinstance(sec, bool) and 30 <= sec <= 86400
    return scaled(sec if ok else INTERVAL)


def limit(job):
    """Seconds a run may take. A sync that starts a lane may need 900 s for each, a poll 180 s for each reopened lane,
    the tick hooks 240 s for each parked desk their wake reopens plus the expiry check, register_renew and the relay,
    idle-compact one compact (its own bound is 600 s) and the looks around it, keep-warm its 300 s of starting copies,
    the last one's 90 s and the looks around it."""
    return scaled({"pr-lanes": 3600, "pr-poll": 1800, "pr-new": 1800, "decisions": 600,
                   "calendar": 600, "calendar-forward": 600, "kiro-usage": 120,
                   "tick-hooks": 1800, "idle-compact": 1200, "keep-warm": 900}.get(job) or 300 * (_sources() + 1))


# ---------------------------------------------------------------- locks: who runs

@contextlib.contextmanager
def holding(name):
    """The lock file NAME with this process in it, or None when another process has it."""
    f = open(path(name), "a+")
    try:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        f.seek(0)
        try:
            before = json.loads(f.read() or "{}")
        except ValueError:
            before = {}
        if not isinstance(before, dict):
            before = {}
        pid = os.getpid()
        identity = {"pid": pid, "processBorn": born(pid)}
        # Keep the old child discoverable until the new keeper verifies and reaps it.
        child_record = {k: before[k] for k in ("child", "born", "until") if k in before}
        note(f, **identity, **child_record)
        try:
            yield f, before, identity
        finally:
            note(f)
    finally:
        f.close()


def note(f, **facts):
    f.seek(0)
    f.truncate()
    f.write(json.dumps(facts))
    f.flush()


def holder(name, *, create=False, verified=False, raise_on_error=False):
    """Return None for a free lock or 0 for a held lock without a usable owner."""
    try:
        f = open(path(name), "a+" if create else "r+")
    except FileNotFoundError:
        if create:
            raise
        return None
    except OSError:
        if create or raise_on_error:
            raise
        return 0
    with f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            try:
                owner = json.loads(f.read())
                pid = owner.get("pid")
            except (ValueError, AttributeError):
                return 0
            if type(pid) is not int or pid <= 1:
                return 0
            if verified and (not owner.get("processBorn") or born(pid) != owner["processBorn"]):
                return 0
            return pid
    return None


def born(pid):
    """When process PID started, as ps says it; None when there is none. With the pid it names one process."""
    try:
        out = subprocess.run(["ps", "-p", str(int(pid)), "-o", "lstart="], capture_output=True, text=True, timeout=10,
                             env=dict(os.environ, LC_ALL="C", TZ="UTC")).stdout.strip()
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None
    return out or None


def end_group(pid, grace):
    """End the process group PID leads: TERM, then KILL after GRACE seconds."""
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2)):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        end = time.monotonic() + wait
        while time.monotonic() < end:
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.05)


# ---------------------------------------------------------------- one job

class Stopped(Exception):
    pass


def _stop_signal(*_a):
    raise Stopped()


def command(job):
    return [os.environ.get("FLEET_BIN") or os.path.join(KIT, "bin", "fleet")] + list(JOBS[job])


def verdict(job, rc, out):
    """"ok", "held" (neither a success nor a failure: try again) or why it failed. `learn sync` exits 0 with a failed
    source, so its JSON decides."""
    if job == "pr-lanes" and rc == 75:
        return "held"
    if rc != 0:
        return "exit %s" % rc
    if job == "learn":
        try:
            got = json.loads(out)
            src = got.get("sources") or {}
        except (ValueError, AttributeError):
            return "no JSON result"
        if isinstance(src, dict) and src.get("error"):
            error = str(src["error"])
            if not _unconfigured_learn_source(error):
                return "a source failed: %s" % " ".join(error.split())[:200]
    return "ok"


def _unconfigured_learn_source(error):
    prefix = "source config failed: "
    missing = {"prSweep needs hosts or tickets", "sources must be a non-empty list"}
    if not error.startswith(prefix) or not set(error[len(prefix):].split("; ")) <= missing:
        return False
    from fleet_learn_sources import load_config
    try:
        cfg = load_config()
    except (OSError, ValueError, RecursionError):
        return False
    return cfg is not None and cfg.get("sources", []) == []


def run_job(job):
    """Run JOB once with its own lock and time limit, or skip it while stopped."""
    stopping = False

    def request_stop(*_a):
        nonlocal stopping
        stopping = True

    # A stop during lock or child adoption must not unwind and forget a live child.
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # its time limit must outlive the supervisor's pane
    os.umask(0o077)
    with holding(job + ".lock") as held:
        if not held:
            print("schedule: %s is already running" % job)
            return 1
        f, before, identity = held
        hold = path("hold")
        child = before.get("child")
        birth = before.get("born")
        if child and birth and born(child) == birth:  # its `job` process died while the child was running
            until = before.get("until", 0)
            while not stopping and not os.path.exists(hold) and time.time() < until and born(child) == birth:
                time.sleep(0.5)
            if born(child) == birth:
                end_group(child, scaled(GRACE))
            return 1
        # A job interpreter can reach this point after stop already returned.
        # Once we pass this check, stop must wait for our lock.
        if stopping or os.path.exists(hold) or mesh.paused():  # issue #1053: not started, so it is still due after a pause
            return 0
        rec = read(job + ".json")
        most, began = limit(job), time.time()
        rec.update(startedAt=began, endedAt=None)
        mesh._atomic_write(path(job + ".json"), json.dumps(rec))
        why, p = None, None
        with open(path(job + ".out"), "w+b") as out, open(path(job + ".err"), "wb") as err:
            try:
                if stopping:
                    raise Stopped()
                p = subprocess.Popen(command(job), stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                     start_new_session=True)
                note(f, **identity, child=p.pid, born=born(p.pid), until=began + most)
                signal.signal(signal.SIGTERM, _stop_signal)
                if stopping:
                    raise Stopped()
                rc = p.wait(timeout=most)
                signal.signal(signal.SIGTERM, request_stop)
                out.seek(0)
                why = verdict(job, rc, out.read().decode("utf-8"))
            except UnicodeDecodeError:
                why = "invalid UTF-8 in job output (exit %s)" % rc
            except subprocess.TimeoutExpired:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                end_group(p.pid, scaled(GRACE))
                why = "no end after %d s, so it was stopped" % most
                if job in CALENDAR_JOBS:  # kept after a later clean run, unlike `result` (#1036)
                    rec["lastStop"] = {"error": "stopped at the time limit of %d s" % most, "at": stamp(time.time())}
            except Stopped:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                if p:
                    end_group(p.pid, scaled(GRACE))
                why = "stopped"
            except OSError as e:
                why = "did not start: %s" % e
        record(job, rec, why)
    return 0


def record(job, rec, why):
    rec.update(endedAt=time.time(), result=why)
    if why == "ok":
        rec.update(okAt=rec["endedAt"], fails=0, since=None, told=False)
    elif why not in ("held", "stopped"):
        rec["fails"] = int(rec.get("fails") or 0) + 1
        rec["since"] = rec.get("since") or rec["endedAt"]
    mesh._atomic_write(path(job + ".json"), json.dumps(rec))
    if int(rec.get("fails") or 0) < TELL_AFTER or rec.get("told"):
        return
    text = ("SCHEDULE %s has failed %d times in a row since %s: %s. Its output is in %s and .err. It keeps trying; the "
            "next message about it comes only after it has worked again." % (
                " ".join(("fleet",) + JOBS[job]), rec["fails"], stamp(rec["since"]), why, path(job + ".out")))
    failed = False
    for to in (mesh.orch_name(),) + ((mesh.desk_name(),) if job in PR_JOBS else ()):
        try:  # the id is fixed per streak, so a kill before `told` is saved can't put the message there twice
            mesh.deliver(SENDER, to, text, message_id="schedule-%s-%d" % (job, int(rec["since"])))
        except Exception as e:  # the next failure tries again
            print("schedule: could not tell %s: %s" % (to, e), file=sys.stderr)
            failed = True
    if failed:
        return
    rec["told"] = True
    mesh._atomic_write(path(job + ".json"), json.dumps(rec))


# ---------------------------------------------------------------- the supervisor

def version():
    try:
        with open(os.path.join(KIT, "VERSION")) as f:
            return int(f.read().strip().split(".")[0])
    except (OSError, ValueError):
        return 0


def blocked():
    """Why it must not run now, or None."""
    if version() < 1:
        return "off: this kit is older than 1.0"
    try:
        with open(os.path.join(mesh.state_dir(), "roster.json"), encoding="utf-8") as f:
            roster = json.load(f)
        if not isinstance(roster, dict) or any(not isinstance(row, dict) for row in roster.values()):
            raise ValueError("expected an object of lane records")
    except FileNotFoundError:
        roster = {}
    except (OSError, ValueError, RecursionError) as e:
        return "%s: %s" % (ROSTER_UNAVAILABLE, e)
    left = [d for d in retired.RETIRED if d in roster and not retired.entry(d)]
    why = retired.damage() if left else None
    if why:
        return "waits: %s" % why
    if left:
        return "waits: fleet update has not retired %s yet" % ", ".join(left)
    if os.path.exists(path("hold")):
        return "stopped: fleet schedule start brings it back"
    why = mesh.paused()  # issue #1053; the supervisor ends on it, fleet resume starts it again
    return "waits: %s" % mesh.PAUSED if why else None


def poll_is_set_up():
    """The repos it may read are in watch.json; without that file `poll once` only fails. pr-new runs anyway: it then
    asks the human which repos to follow (lib/fleet_pr_finder.py, #505)."""
    return os.path.exists(os.path.join(mesh.state_dir(), "watch.json"))


def wanted(job):
    """Issues #1062, #1076: idle-compact and keep-warm exist only while roles.toml names a role for them. keep-warm runs
    once more when a killed run left its copy behind."""
    if job not in ("idle-compact", "keep-warm"):
        return True
    if job == "keep-warm" and os.path.exists(os.path.join(mesh.state_dir(), "keep-warm", "copy.json")):
        return True
    import fleet_roles
    return bool(fleet_roles.idle_compact_roles() if job == "idle-compact" else fleet_roles.keep_warm_roles())


def due(job, now):
    if not wanted(job):
        return False
    if job == "pr-poll" and not poll_is_set_up():
        return False
    rec = read(job + ".json")
    last = timestamp(rec.get("startedAt"))
    if 0 <= now - last < interval(job):
        return False
    if job == "pr-poll":  # after this round's sync, but never more than SYNC_HEAD_START later
        sync = read("pr-lanes.json")
        at = timestamp(sync.get("startedAt"))
        if at > last and not sync.get("endedAt") and 0 <= now - at < scaled(SYNC_HEAD_START):
            return False
    return True


def run():
    with holding("run.lock") as held:
        if not held:
            print("schedule: already running")
            return 0
        signal.signal(signal.SIGTERM, _stop_signal)
        signal.signal(signal.SIGHUP, _stop_signal)
        code, seen, looked = kit_fingerprint(), None, time.monotonic()
        started, at = {}, {}  # at: also when the `job` process could not write its record, no new one every second
        try:
            while True:
                why = blocked()
                if why:
                    print("schedule: %s" % why)
                    return 0
                for job in JOBS:  # in order: the sync before the poll
                    p = started.get(job)
                    if p and (p.poll() is None or time.monotonic() - at[job] < interval(job)):
                        continue
                    if holder(job + ".lock") is None and due(job, time.time()):
                        started[job] = subprocess.Popen([sys.executable, os.path.abspath(__file__), "job", job],
                                                        stdin=subprocess.DEVNULL, start_new_session=True)
                        at[job] = time.monotonic()
                        if job == "pr-lanes":  # its record must say "started" before the poll looks at it
                            _wait_started(job, started[job])
                if time.monotonic() - looked >= scaled(CODE_CHECK):
                    looked, now = time.monotonic(), kit_fingerprint()
                    if now != code and now == seen:  # the same twice: not in the middle of an update
                        break
                    seen = now
                time.sleep(min(1.0, scaled(5)))
        except Stopped:
            return 0
        finally:  # #957: stop()'s SIGTERM can land as the loop ends on hold; once run() is done there is nothing to stop
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
    print("schedule: the kit code changed, starting again with it")
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable, os.path.abspath(__file__), "run"])


def _wait_started(job, p):
    began, end = time.time(), time.monotonic() + 5
    while time.monotonic() < end and p.poll() is None and timestamp(read(job + ".json").get("startedAt")) < began - 1:
        time.sleep(0.05)


def running():
    return holder("run.lock") is not None


def ensure():
    why = blocked()
    if why:
        prefix = "WARN schedule: " if why.startswith(ROSTER_UNAVAILABLE) else "schedule: "
        return prefix + why
    try:
        if holder("run.lock", create=True) is not None:
            return "schedule: already running"
    except OSError as e:
        return "WARN schedule: cannot check run.lock: %s" % e
    bg = (os.environ.get("FLEET_TMUX_SESSION") or "fleet") + "-bg"
    env = ["FLEET_STATE=%s" % shlex.quote(mesh.state_dir())]
    env += ["%s=%s" % (k, shlex.quote(os.environ[k])) for k in PASS_ENV if os.environ.get(k)]
    me = shlex.quote(os.path.abspath(__file__))
    one = "env -u FLEET_ROLE -u FLEET_NAME %s %s %s run" % (" ".join(env), shlex.quote(sys.executable), me)
    # Restart after a crash while the kit still has a schedule and the operator has not stopped it.
    hold = shlex.quote(path("hold"))
    loop = "while [ -f %s ] && [ ! -e %s ]; do %s && break; [ -e %s ] && break; sleep 2; done"
    cmd = "sh -c %s" % shlex.quote(loop % (me, hold, one, hold))
    if mesh._run(mesh._tmux_argv("has-session", "-t", "=" + bg))[0]:
        argv = ("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=%s:" % bg, "-n", SENDER, cmd)
    else:
        argv = ("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", bg, "-n", SENDER, cmd)
    out, err = mesh.tmux_new_pane(*argv)
    if not (out or "").strip():
        return "WARN schedule: did not start in tmux session %s: %s" % (bg, err or "no pane")
    end = time.monotonic() + 15
    while time.monotonic() < end:
        if running():
            return "schedule: started in tmux session %s (pane %s)" % (bg, out.strip())
        time.sleep(0.1)
    return "WARN schedule: pane %s in tmux session %s opened, but the schedule is not running" % (out.strip(), bg)


def start():
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path("hold"))
    return ensure()


def stop(wait=60):
    """End the supervisor, then its jobs. `hold` comes first, so a `fleet tick` in between does not start it again.
    Returns (stopped, line)."""
    mesh._atomic_write(path("hold"), mesh.now() + "\n")
    was = running()
    end = time.monotonic() + wait
    asked = set()
    names = ["run"] + list(JOBS)
    while time.monotonic() < end:
        live = {n: holder(n + ".lock") for n in names}
        live = {n: pid for n, pid in live.items() if pid is not None}
        if not live:
            return True, "OK schedule %s" % ("stopped" if was else "is not running")
        for n, pid in live.items():
            if pid and (n, pid) not in asked and holder(n + ".lock", verified=True) == pid:
                asked.add((n, pid))
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)
        time.sleep(0.1)
    return False, "FAIL schedule: still running after %d s: %s" % (wait, ", ".join(sorted(live)))


def status():
    why, now, jobs = blocked(), time.time(), {}
    try:
        up = holder("run.lock", raise_on_error=True) is not None
    except OSError as e:
        up = False
        why = "cannot check run.lock: %s" % e
    for job in JOBS:
        if not wanted(job):
            continue
        rec = read(job + ".json")
        jobs[job] = {"running": holder(job + ".lock") is not None, "startedAt": rec.get("startedAt"),
                     "endedAt": rec.get("endedAt"), "okAt": rec.get("okAt"), "result": rec.get("result"),
                     "fails": int(rec.get("fails") or 0), "everySec": interval(job), "limitSec": limit(job)}
    import fleet_calendar  # kept failures (#1036), history that `ok` does not read
    for job, (filename, _) in CALENDAR_JOBS.items():
        doc = fleet_calendar.read_state(filename)
        for key, got in (("lastErrors", fleet_calendar.kept_errors(doc)),
                         ("lastRunError", fleet_calendar.kept_entry(doc.get("lastRunError"))),
                         ("lastStop", fleet_calendar.kept_entry(read(job + ".json").get("lastStop")))):
            if got:
                jobs[job][key] = got
    ok = up and not any(j["fails"] for j in jobs.values())
    return {"ok": ok, "running": up, "why": why, "at": stamp(now), "jobs": jobs}


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet schedule", description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd")
    sp.add_parser("status").add_argument("--json", action="store_true")
    for n in ("start", "stop", "ensure", "run"):
        sp.add_parser(n)
    sp.add_parser("job").add_argument("name", choices=list(JOBS))
    o = ap.parse_args(argv)
    if o.cmd in ("start", "stop") and os.environ.get("FLEET_ROLE", "") not in ("", "route"):
        print("FAIL schedule %s: only ROUTE or the human does that" % o.cmd, file=sys.stderr)
        return 1
    if o.cmd == "run":
        return run()
    if o.cmd == "job":
        return run_job(o.name)
    if o.cmd in ("ensure", "start"):
        if o.cmd == "ensure" and os.environ.get("FLEET_SCHEDULE_SPAWN") == "0":
            print("schedule: not started (FLEET_SCHEDULE_SPAWN=0)")
            return 0
        line = ensure() if o.cmd == "ensure" else start()
        print(line)
        return 1 if line.startswith("WARN") or (o.cmd == "start" and not running()) else 0
    if o.cmd == "stop":
        ok, line = stop()
        print(line)
        return 0 if ok else 1
    if o.cmd == "status":
        st = status()
        if o.json:
            print(json.dumps(st, sort_keys=True))
            return 0 if st["ok"] else 1
        print("schedule %s" % ("running" if st["running"] else "not running" + (" (%s)" % st["why"] if st["why"] else "")))
        import fleet_auto
        learn = fleet_auto.state("learn")
        for n, j in st["jobs"].items():
            print("%-9s every %d s, %s, last ok %s, last result %s%s" % (
                n, j["everySec"], "running since %s" % stamp(j["startedAt"]) if j["running"] else
                "off: no watch.json" if n == "pr-poll" and not poll_is_set_up() else
                "idle, LEARN %s" % learn["text"] if n == "learn" and not learn["on"] else "idle",
                stamp(j["okAt"]), j["result"] or "none", ", %d failed in a row" % j["fails"] if j["fails"] else ""))
            if n in CALENDAR_JOBS:
                import fleet_calendar
                lines = fleet_calendar.failure_lines(j.get("lastErrors") or {})
                lines += [fleet_calendar.failure_line(CALENDAR_JOBS[n][1], j[k])
                          for k in ("lastRunError", "lastStop") if k in j]
                for line in lines:
                    print("          " + line)
        return 0 if st["ok"] else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
