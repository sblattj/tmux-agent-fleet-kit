"""Hooks that ride on `fleet tick` (issue #143): the roles.toml settings that need something to run on a clock.

Two callers run them: `fleet tick` whenever ROUTE runs it, "every few turns" (roles/route.md), and, on a 1.x kit,
the schedule's tick-hooks job (`fleet tick --hooks-only` every 120 s, lib/fleet_schedule.py, issue #787), so the
hooks go on while ROUTE is quiet. Every interval here is a floor, not an exact period: a `cron:30m` wake fires on the
first run at least 30 minutes after the last one (at most 2 minutes late on the timer), and a register_renew with
every = "30m" runs on the first run that finds the last one 30 minutes old. Both callers share wake.json and the
hooks lock below, so a desk gets one wake per interval whichever runs first. The job prints to a file nobody reads,
so there an overdue WARN also goes to ROUTE as a message, once per streak.

  wake cron:D    a live desk lane (route decide auth watch learn browse listen outbox inbox) whose resolved wake is cron:D gets a mesh
                 message when it has been idle at least D AND the last wake this hook sent it is at least D old. A desk
                 parked by idle_park (issue #782: roster idleParked true, or idle_park set for its role now; never a
                 fleet night park, an off desk, a stopped one or BROWSER-JOBS) gets it too: the mesh send reopens a
                 parked lane (lib/fleet_mesh.py deliver), as the expiry wake does for AUTH, so a parked INBOX is not
                 left down; a failed reopen waits D before the next try (wake.json "_reopen_failed" {NAME: iso}). Tick
                 holds back a desk's idle_park mark on the tick its cron wake is due (cron_wake_due)
                 (last wakes: $FLEET_STATE/wake.json {NAME: iso}). Idle = the lane's `lastActive` from
                 bin/fleet-lifecycle facts() (the lane's own session record, now while a turn runs; never the other
                 panes of its tmux window, issue #401), the same number the tick table prints as LAST-ACTIVE; 0 (never)
                 counts as idle. A lane with an open turn (turnOpen, a dialog too) is never woken. A desk whose last
                 wake (or launch, when that is newer) is OVERDUE intervals old and that gets none on this tick prints
                 `WARN wake NAME: ...` on every tick until one fires.
  INBOX's clock  an inbox desk with a source to read does not use that idle rule: each message it handled would push
                 its next check back. Its cron:D is cut in fixed slots of D, and the first run in a slot polls the
                 sources itself (`fleet inbox poll --json --no-mark`: read-only, no model), idle desk or not. INBOX gets
                 a wake only when an item is new since the last wake, when the last wake is about 30 minutes old
                 (or D, when that is longer: its own poll also does the housekeeping a preview skips), or when the check
                 failed or a source reported an error (so a blind check never means silence). A wake that comes due
                 in an open turn waits in wake.json "_inbox_check" {NAME: {at, refs, pending}}; the schedule's job
                 looks for the end of that turn for up to 90 s a run (after_turn). refs are hashes, never an id or text.
                 ROUTE's own tick runs the check only while that job is not running (_job_alive), so a slow source
                 never holds ROUTE's turn; it still sends a wake that waits (issue #819).
  wake expiry    auth only; a live AUTH (pane alive), else a parked one: the mesh send reopens a parked lane on
                 delivery (lib/fleet_mesh.py deliver), so idle_park.auth pairs with wake.auth = "expiry". At most once an hour (wake.json "_expiry_checked") `fleet auth renew --events` runs
                 in a subprocess (timeout 60 s); each event line is a git-host token near its renew window, or a registered API
                 key (#158, type auth.key-*) or an AWS SSO session (#385, type auth.sso-*) inside its lead time. AUTH is
                 woken when something is due that the last wake did not name (wake.json "_expiry_set" holds the refs last
                 announced, for an SSO session its eid: the ref, expiry and stage); one that is no longer due leaves the
                 set without a wake. With nothing due the command prints nothing and nothing happens.
  register_renew {every, run, timeout?}: when $FLEET_STATE/register-renew.json {"at": iso, "rc": N} is missing or at
                 least `every` old, run `sh -c RUN` (timeout default 60 s; the live lanes as JSON
                 [{name, role, cli, session_id}] on stdin, FLEET_STATE in env, stdout and stderr appended to
                 $FLEET_STATE/logs/register-renew.log). A failure or a timeout is recorded (rc 124 on timeout) and
                 reported, and never fails the tick.

  account_rollover  (issue #862) off, dry-run or on: one step of lib/fleet_account_rollover.py per run (read the
                 active Claude account's share, drain, swap by name through macsub, move the lanes in order).

  browser jobs   not a roles.toml setting (issue #483): with a job store in $FLEET_STATE/browser-jobs, an open or
                 unreported job gets its supervisor back (lib/fleet_browser_job.py recover). Prints nothing.

Two ticks at once: the hooks hold an exclusive non-blocking flock on $FLEET_STATE/tick-hooks.lock; a tick that finds it
held skips the hooks quietly (its table still prints), so a wake is never sent twice and register_renew never runs twice.

No roles.toml (or one that fails `fleet roles check`, or one with none of these settings) and the cost mode off means
nothing runs, nothing prints and no state file is written. With `fleet cost-mode on` (issue #147) the preset's wakes
count as configured (wake.auth = "expiry", the desks "event"): every wake here is read through fleet_roles.resolve,
the same choke point as `fleet roles get`. The kit's own INBOX wake (cron:15m, issue #345) counts only on a box
that opted in to INBOX (a roles.toml desks line naming it, or an inbox row in roster.json from `--only INBOX`), so a
box without INBOX still reads no lane facts on a tick. Clock: FLEET_NOW (epoch seconds), as bin/fleet-lifecycle.

Test seams (env): FLEET_TICK_HOOKS_SEND (a command run as `CMD FROM TO TEXT`, replaces `fleet_mesh.py send`),
FLEET_TICK_HOOKS_RENEW (an executable replacing `fleet_auth.py renew --events`), FLEET_TICK_HOOKS_POLL (an executable
replacing `fleet_inbox.py`, run with `poll --json --no-mark`), FLEET_TICK_HOOKS_EXPIRY_TIMEOUT
and FLEET_REGISTER_RENEW_TIMEOUT (seconds; roles.toml durations start at 1m).
"""
import calendar
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_roles  # noqa: E402

DESK_ROLES = ("route", "decide", "auth", "watch", "learn", "browse", "listen", "outbox", "inbox")
# the first %s is where the wake came from: "roles.toml", "cost mode" when the cost-mode preset set it (issue #147), or
# "kit default" for the kit's own INBOX poll (issue #345)
WAKE_TEXT = "WAKE (%s wake %s): run your standing duties now, then go back to waiting for messages."
EXPIRY_TEXT = ("WAKE (%s wake expiry): %s near their renew window; run fleet auth renew.")
EXPIRY_EVERY = 3600
EXPIRY_TIMEOUT = 60
SEND_TIMEOUT = 30
REOPEN_SEND_TIMEOUT = 240  # a send to a parked lane runs `fleet reopen --for-message` first, which the mesh bounds at 180 s
RENEW_TIMEOUT = 60
OVERDUE = 4  # issue #401: intervals without a cron wake before tick warns
WAKE_GRACE = 300  # issue #787: a wake the schedule's job sent this recently, not answered yet, holds back the idle_park mark

FULL_WAKE = 1800  # INBOX's clock: a wake at least this often even when the check finds nothing new
POLL_SLACK = 30  # the check's bound over the slowest source's own timeout, so a slow source is cut by the poll itself
POLL_MAX = 600
AFTER_TURN = 90  # how long one run of the schedule's job waits for an open turn to end; under its 120 s interval
AFTER_TURN_EVERY = 2
JOB_ALIVE = 300  # the schedule's tick-hooks job counts as running while its last start is this recent (2.5 runs)


# ---- small helpers ---------------------------------------------------------------------------------------------

def _now():
    return float(os.environ.get("FLEET_NOW") or time.time())


def _state():
    return os.environ["FLEET_STATE"]


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _epoch(s):
    try:
        return calendar.timegm(time.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return None


def _age(secs):
    s = max(0, int(secs))
    if s < 120:
        return "%ds" % s
    if s < 7200:
        return "%dm" % (s // 60)
    if s < 172800:
        return "%dh" % (s // 3600)
    return "%dd" % (s // 86400)


def _read_json(path, default):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def _float_env(name, default):
    try:
        v = float(os.environ.get(name) or "")
        return v if v > 0 else default
    except ValueError:
        return default


def _run(argv_or_cmd, timeout, shell=False, stdin_text=None, out_file=None, env=None):
    """(rc, stdout) with a hard bound: the child gets its own process group, killed whole on timeout (rc 124).
    out_file: append stdout+stderr there instead of capturing them."""
    sink = open(out_file, "ab") if out_file else subprocess.PIPE
    try:
        p = subprocess.Popen(argv_or_cmd, shell=shell, stdin=subprocess.PIPE, stdout=sink,
                             stderr=subprocess.STDOUT if out_file else subprocess.PIPE,
                             universal_newlines=not out_file, start_new_session=True, env=env)
        try:
            data = stdin_text.encode() if (out_file and stdin_text is not None) else stdin_text
            out, _ = p.communicate(data, timeout=timeout)
            return p.returncode, out or ""
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                p.communicate(timeout=5)
            except Exception:
                pass
            return 124, ""
    except OSError as e:
        return 127, str(e)
    finally:
        if out_file:
            sink.close()


def _sender():
    """$FLEET_NAME of the lane that ran the tick, else fleet-tick. A name the mesh keeps for the desk or the human
    (#1045) is fleet-tick too: a wake is neither's message, and the send would be refused."""
    import fleet_mesh as mesh
    name = mesh.canonical_name(os.environ.get("FLEET_NAME"))
    return "fleet-tick" if not name or name in (mesh.desk_name(),) + mesh.RESERVED_SENDERS else name


def _send(frm, to, text, timeout=SEND_TIMEOUT):
    """(ok, detail): the mesh send, so the line lands in the inbox and wakes the pane (lib/fleet_mesh.py deliver)."""
    seam = os.environ.get("FLEET_TICK_HOOKS_SEND")
    argv = ([seam] if seam else [sys.executable, os.path.join(HERE, "fleet_mesh.py"), "send"]) + [frm, to, text]
    rc, out = _run(argv, timeout)
    return rc == 0, "rc=%d" % rc


# ---- wake cron:D -----------------------------------------------------------------------------------------------

def _expiry_what(tokens, keys, sso=0):
    """'1 git-host token(s)', '1 key(s)', '1 AWS SSO session(s)', or the ones that are due joined with ' and '."""
    parts = ["%d %s" % (n, w) for n, w in ((tokens, "git-host token(s)"), (keys, "key(s)"), (sso, "AWS SSO session(s)"))
             if n]
    return " and ".join(parts)


def _src_word(src):
    """Issue #147: the words a message uses for where a setting came from."""
    return {"cost-mode": "cost mode", "kit": "kit default"}.get(src, "roles.toml")


def _inbox_opted_in(settings):
    """Issue #345: INBOX is opt-in. True when the desks line names it or roster.json has a lane with role inbox."""
    v, src = fleet_roles.resolve("desks", settings=settings)
    if src == "file" and "INBOX" in (v or []):  # #587: the kit default names INBOX now; only the file's line opts in
        return True
    r = _read_json(os.path.join(_state(), "roster.json"), {})
    return isinstance(r, dict) and any(isinstance(v, dict) and v.get("role") == "inbox" for v in r.values())


def _wake_counts(role, src, settings):
    """A resolved wake counts unless it is the kit's INBOX wake on a box that never opted in to INBOX."""
    return not (role == "inbox" and src == "kit") or _inbox_opted_in(settings)


# Desks a damaged desks-off.json may have turned off (lib/fleet_desks_retired.py MAYBE_OFF): only ROUTE and DECIDE
# are sure to be on, so the others get no wake until the file is repaired
MAYBE_OFF = ("WATCH", "LEARN", "LISTEN", "BROWSE", "AUTH", "OUTBOX", "INBOX")


def _desks_off():
    try:
        with open(os.path.join(_state(), "desks-off.json")) as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):  # cut short, mode 000, a directory, nested too deep
        return dict.fromkeys(MAYBE_OFF, {})
    return d if isinstance(d, dict) else dict.fromkeys(MAYBE_OFF, {})


def _idle_parked(f, settings):
    """Issue #782: a desk parked by idle_park, which its cron wake reopens: roster status parked, an idle-parkable role,
    not parked by fleet night (nightParked), and the idleParked stamp true. A row with no stamp counts while idle_park
    is set for its role now (the #143 rule), and so does an inbox row stamped false: the park command never stamped
    inbox before #782, so that false is launch's. Any other false stamp wins, as in #147 (a desk that went down
    without an idle park). The caller skips an off desk; a stopped desk (live row, pane gone) is not parked."""
    role = f.get("role")
    if f.get("status") != "parked" or f.get("nightParked") or role not in fleet_roles.PARKABLE:
        return False
    if str(f.get("name") or "").upper() == "BROWSER-JOBS":  # #483: role browse, stamped idle-parked; its jobs start it
        return False
    stamp = f.get("idleParked")
    if stamp is True:
        return True
    if stamp is not None and role != "inbox":
        return False
    v, _ = fleet_roles.resolve("idle_park", role, settings=settings)
    return bool(v) and v != "off"


def _cron_spec(f, settings, off):
    """(wake value, its source, interval secs) for a desk whose resolved wake is cron:D and that a wake may reach (live
    with its pane, or parked by idle_park), else None."""
    role = f.get("role")
    if role not in DESK_ROLES:
        return None
    if not ((f.get("status") == "live" and f.get("paneAlive")) or _idle_parked(f, settings)):
        return None
    if str(f.get("name") or "").upper() in off:  # issue #279: an off desk gets no wake, even with a live pane
        return None
    v, src = fleet_roles.resolve("wake", role, settings=settings)
    if not (isinstance(v, str) and v.startswith("cron:")) or not _wake_counts(role, src, settings):
        return None
    d = fleet_roles.duration_secs(v[5:])
    return (v, src, d) if d else None


def _cron_due(f, settings, now, wake, off):
    """_cron_spec plus (idle secs, last wake epoch or None, due now), or None."""
    spec = _cron_spec(f, settings, off)
    if not spec:
        return None
    v, src, d = spec
    idle = now - (f.get("lastActive") or 0)
    last = _epoch(wake.get(f.get("name")))
    due = not f.get("turnOpen") and idle >= d and (last is None or now - last >= d)
    return v, src, d, idle, last, due


def cron_wake_due(f):
    """Issue #782: True when this tick's hooks send desk F (tick facts: name, role, status, paneAlive, lastActive,
    turnOpen) its cron wake. bin/fleet-lifecycle holds back the desk's idle_park mark then, so a wake and a park never
    land on the same tick (the park would cut the wake's turn). Issue #787: also while a wake the schedule's tick-hooks
    job sent (wake.json "_job_woke" {NAME: iso}) is under WAKE_GRACE old and the desk has not been active since, so
    ROUTE's tick seconds after the job's wake does not park the desk before its turn opens. A wake a tick sent holds
    nothing past its own tick, as before. Any error reads as False (the mark as before)."""
    try:
        settings = fleet_roles.load()[0]
        wake = _read_json(os.path.join(_state(), "wake.json"), {})
        now = _now()
        r = _cron_due(f, settings, now, wake, _desks_off())
        if not r:
            return False
        if _clocked(f):  # a wake that waits, or a check this tick runs that may send one
            rec = _check_rec(wake, f["name"])
            r = r[:5] + (bool(rec.get("pending")) or _slot_due(rec, r[2], now),)
        job = wake.get("_job_woke") if isinstance(wake.get("_job_woke"), dict) else {}
        last = _epoch(job.get(f["name"]))
        fresh = last is not None and 0 <= now - last < WAKE_GRACE and (f.get("lastActive") or 0) < last
        return bool(r[5] or fresh)
    except Exception:  # noqa: BLE001
        return False


def _cron_wakes(lanes, settings, now, wake, emit, tell_route=False):
    off = _desks_off()
    for f in lanes:
        r = _cron_due(f, settings, now, wake, off)
        if not r or _clocked(f):  # INBOX's clock: _clock_checks, after the other hooks
            continue
        v, src, d, idle, last, due = r
        if not due or not _cron_send(f, v, src, d, now, wake, emit, tell_route, WAKE_TEXT % (_src_word(src), v)):
            _overdue(f, v, d, last, idle, now, emit, wake if tell_route else None)


CACHE_WARN_EVERY = 86400  # issue #850: a desk's wake-vs-cache WARN repeats at most once a day


def _cache_warns(lanes, settings, now, wake, emit):
    """Issue #850: a WARN for each Claude desk a cron wake reaches whose wake is longer than its prompt cache
    (roles.toml [cache], auto read from the env as Claude Code does): each wake of the idle desk writes its whole
    context again. Once a day per desk, stamped in wake.json "_cache_warned" {NAME: iso}."""
    off = _desks_off()
    stamps = wake.get("_cache_warned") if isinstance(wake.get("_cache_warned"), dict) else {}
    changed = False
    for f in lanes:
        if (f.get("cli") or "claude") != "claude":
            continue
        spec = _cron_spec(f, settings, off)
        if not spec:
            continue
        last = _epoch(stamps.get(f["name"]))
        if last is not None and 0 <= now - last < CACHE_WARN_EVERY:
            continue
        ttl, tsrc = fleet_roles.resolve("cache", f["role"], settings=settings)
        line = fleet_roles.wake_cache_warning(f["role"], spec[0], spec[1], ttl, tsrc)
        if line:
            emit(line.replace("WARN wake.%s" % f["role"], "WARN cache %s: wake.%s" % (f["name"], f["role"]), 1))
            stamps[f["name"]] = _iso(now)
            changed = True
    if changed:
        wake["_cache_warned"] = stamps
        _write_json(os.path.join(_state(), "wake.json"), wake)


def _cron_send(f, v, src, d, now, wake, emit, tell_route, text, why=""):
    """Send desk F its cron wake and record it in wake.json. True when it went out."""
    name = f["name"]
    parked = f.get("status") == "parked"  # issue #782: the mesh send reopens it first (deliver, reopen --for-message)
    failed = wake.get("_reopen_failed") if isinstance(wake.get("_reopen_failed"), dict) else {}
    tried = _epoch(failed.get(name))
    if parked and tried is not None and 0 <= now - tried < d:
        # issue #782: a reopen that failed waits one interval before the next try, so a desk that can't come back
        # doesn't hold every tick for the reopen bound; the overdue WARN still says it is behind
        return False
    ok, detail = _send(_sender(), name, text,
                       REOPEN_SEND_TIMEOUT if parked else SEND_TIMEOUT)
    if ok:
        wake[name] = _iso(now)
        failed.pop(name, None)
        told = wake.get("_overdue_told")
        if isinstance(told, dict) and told.pop(name, None) is not None and not told:
            wake.pop("_overdue_told", None)  # issue #787: the streak is over
        job = wake.get("_job_woke") if isinstance(wake.get("_job_woke"), dict) else {}
        job.pop(name, None)
        if tell_route:
            job[name] = _iso(now)  # issue #787: cron_wake_due holds the park mark while this is fresh
        if job:
            wake["_job_woke"] = job
        else:
            wake.pop("_job_woke", None)
    elif parked:
        failed[name] = _iso(now)
    if failed:
        wake["_reopen_failed"] = failed
    else:
        wake.pop("_reopen_failed", None)
    if ok or parked:
        _write_json(os.path.join(_state(), "wake.json"), wake)
    if ok:
        emit("WAKE %s (%s, idle %s%s%s)" % (name, v, _age(now - (f.get("lastActive") or 0)), why,
                                            ", parked: the wake reopens it" if parked else ""))
    else:
        emit("WAKE %s failed (%s%s)" % (name, detail, "; the next try waits %s" % v[5:] if parked else ""))
    return ok


# ---- INBOX's fixed clock ---------------------------------------------------------------------------------------

def _poll_bound():
    """Seconds the check may take, or None when no source is switched on (then there is nothing to be late for, and
    the idle rule holds). A config that can't be read counts as a source: the check fails and INBOX is woken to see."""
    try:
        import fleet_inbox as fi
        cfg, switches = fi.load_config(fi.config_path())
        cfg = {**cfg, **fi._routing().sources(cfg)}
        on = [s.get("timeout") or 0 for s in cfg.values() if any(fi.switch_status(s, switches))]
        return min(POLL_MAX, max(on) + POLL_SLACK) if on else None
    except Exception:  # noqa: BLE001
        return POLL_SLACK


def _job_alive(now):
    """True while the schedule's tick-hooks job runs (its last start under JOB_ALIVE s ago). Then ROUTE's own tick
    leaves the check to it, so a slow source never holds ROUTE's turn; with no job running, a tick checks."""
    try:
        at = _read_json(os.path.join(_state(), "schedule", "tick-hooks.json"), {}).get("startedAt")
        return isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= now - at < JOB_ALIVE
    except Exception:  # noqa: BLE001
        return False


def _clocked(f):
    return f.get("role") == "inbox" and _poll_bound() is not None


def _check_rec(wake, name):
    recs = wake.get("_inbox_check")
    rec = recs.get(name) if isinstance(recs, dict) else None
    return rec if isinstance(rec, dict) else {}


def _slot_due(rec, d, now):
    """True once per fixed slot of D seconds. Slots don't move, so neither a late run nor a message shifts the next."""
    at = _epoch(rec.get("at"))
    return at is None or now // d != at // d


def _poll_refs():
    """The unseen items as short hashes, or None when the check can't vouch for every source."""
    cmd = os.environ.get("FLEET_TICK_HOOKS_POLL")
    argv = [cmd] if cmd else [sys.executable, os.path.join(HERE, "fleet_inbox.py")]
    # the schedule's PATH can lack the user's bin dir that INBOX's own shell has, and then a source's tool is not found
    path = os.pathsep.join([os.environ.get("PATH") or os.defpath, os.path.expanduser("~/.local/bin")])
    rc, out = _run(argv + ["poll", "--json", "--no-mark"], _poll_bound() or POLL_SLACK, env=dict(os.environ, PATH=path))
    if rc != 0:
        return None
    refs = set()
    for ln in out.splitlines():
        try:
            o = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        if "error" in o:
            return None
        refs.add(hashlib.sha256(json.dumps([o.get("source"), o.get("id") or o]).encode()).hexdigest()[:16])
    return refs


def _clock_checks(lanes, settings, now, wake, emit, tell_route, one=None):
    """The check of this slot, if it has not run yet, then the wake that waits, if no turn is open."""
    off = _desks_off()
    for f in lanes:
        spec = _cron_spec(f, settings, off) if f.get("role") == "inbox" else None
        if not spec or not _clocked(f):
            continue
        v, src, d = spec
        name = f["name"]
        rec = _check_rec(wake, name)
        if _slot_due(rec, d, now) and (tell_route or not _job_alive(now)):
            found = _poll_refs()
            told = set(rec.get("refs") or [])
            last = _epoch(wake.get(name))
            new = sorted(found - told) if found is not None else []
            # half an interval early is the nearest slot, so a run some seconds late does not skip one
            full = last is None or now - last >= max(d, FULL_WAKE) - d / 2
            why = ("the check could not read every source" if found is None else
                   "%d new" % len(new) if new else "full poll" if full else None)
            old = rec.get("pending") if isinstance(rec.get("pending"), dict) else {}
            rec = {"at": _iso(now), "refs": sorted(told if found is None else told & found)}
            if why:
                rec["pending"] = {"since": old.get("since") or _iso(now), "why": why, "new": new}
            if not isinstance(wake.get("_inbox_check"), dict):
                wake["_inbox_check"] = {}
            wake["_inbox_check"][name] = rec
            _write_json(os.path.join(_state(), "wake.json"), wake)
            f = (one(name) if one else None) or f  # the poll took a while: is a turn open now?
        if rec.get("pending"):
            _pending_wake(f, spec, rec, now, wake, emit, tell_route)


def _pending_wake(f, spec, rec, now, wake, emit, tell_route):
    v, src, d = spec
    p = rec["pending"]
    if not f.get("turnOpen"):
        text = "%s (%s)" % (WAKE_TEXT % (_src_word(src), v), p.get("why"))
        if _cron_send(f, v, src, d, now, wake, emit, tell_route, text, ", %s" % p.get("why")):
            rec["refs"] = sorted(set(rec.get("refs") or []) | set(p.get("new") or []))
            rec.pop("pending")
            _write_json(os.path.join(_state(), "wake.json"), wake)
            return
    _overdue(f, v, d, _epoch(p.get("since")), now - (f.get("lastActive") or 0), now, emit, wake if tell_route else None,
             "a wake has waited %s")


def after_turn(facts, emit, bound=AFTER_TURN, every=AFTER_TURN_EVERY):
    """The end of the schedule's job: while a wake for INBOX waits on an open turn, look for the end of that turn, so it
    goes out right after it and not at the next run. facts(names) returns those lanes' facts. The lock is held only to
    send, so a tick is never kept out. Never raises."""
    try:
        end = time.monotonic() + bound
        path = os.path.join(_state(), "wake.json")
        while True:
            recs = _read_json(path, {}).get("_inbox_check")
            names = [n for n in recs if _check_rec({"_inbox_check": recs}, n).get("pending")] if isinstance(recs, dict) else []
            if not names:
                return
            lanes = [f for f in facts(names) if isinstance(f, dict) and f.get("status") == "live" and f.get("paneAlive")]
            if not lanes:
                return  # parked or gone: the next run's business
            ready = [f for f in lanes if not f.get("turnOpen")]
            lock = _lock() if ready else None
            if lock:
                try:
                    settings, now, wake = fleet_roles.load()[0], _now(), _read_json(path, {})
                    for f in ready:
                        spec, rec = _cron_spec(f, settings, _desks_off()), _check_rec(wake, f["name"])
                        if spec and rec.get("pending"):
                            _pending_wake(f, spec, rec, now, wake, emit, True)
                finally:
                    lock.close()
                return  # sent, or it failed: the next run tries again
            if time.monotonic() + every >= end:
                return
            time.sleep(every)
    except Exception as e:  # noqa: BLE001
        emit("WARN tick hooks: %s: %s" % (type(e).__name__, e))


def _overdue(f, v, d, last, idle, now, emit, wake=None, waited=None):
    """Issue #401: one WARN line when the desk's cron wake has not fired for OVERDUE intervals. A desk never woken
    counts from its launch, so a wake that never fires at all is seen too. The lane that runs this tick (ROUTE) is in a
    turn by definition, so it is not warned about. With wake (issue #787, the schedule's `fleet tick --hooks-only`,
    whose output nobody reads) the line also goes to ROUTE as a message, once per streak: wake.json "_overdue_told"
    {NAME: the last wake or launch it was told for}; a wake that fires starts a new streak. waited: LAST is when a wake
    of INBOX's clock came due, and these are its words."""
    if f["name"] == os.environ.get("FLEET_NAME"):
        return
    since = max(last or 0, f.get("launchedAt") or 0)
    if not since or now - since < OVERDUE * d:
        return
    line = "WARN wake %s: %s is overdue, %s; %s" % (
        f["name"], v, (waited or "last wake %s ago") % _age(now - last) if last else "none since its launch %s ago" % _age(now - since),
        "a turn is open" if f.get("turnOpen") else "last active %s ago" % _age(idle))
    emit(line)
    if wake is None:
        return
    told = wake.get("_overdue_told") if isinstance(wake.get("_overdue_told"), dict) else {}
    if told.get(f["name"]) == _iso(since):
        return
    route = _route_name()
    if not route or route == f["name"]:
        return
    ok, detail = _send(_sender(), route, line + " (from the schedule's tick-hooks job; told once until a wake fires)")
    if not ok:
        emit("WARN wake %s: could not tell %s (%s); the next run tries again" % (f["name"], route, detail))
        return
    told[f["name"]] = _iso(since)
    wake["_overdue_told"] = told
    _write_json(os.path.join(_state(), "wake.json"), wake)


def _route_name():
    """ROUTE's lane name (lib/fleet_mesh.py orch_name), or None when it can't be read."""
    try:
        import fleet_mesh
        return fleet_mesh.orch_name()
    except Exception:  # noqa: BLE001
        return None


# ---- wake expiry (auth) ----------------------------------------------------------------------------------------

def _expiry_wake(lanes, settings, now, wake, emit):
    # a live AUTH first; else a parked one, which the mesh send reopens (deliver -> reopen --for-message). A stopped
    # AUTH (live row, pane gone) is left alone, as the cron wakes leave it.
    off = _desks_off()  # issue #268/#279: an off AUTH stays off, parked or with a live pane
    auth = [f for f in lanes if f.get("role") == "auth" and str(f.get("name") or "").upper() not in off]
    auth = ([f for f in auth if f.get("status") == "live" and f.get("paneAlive")]
            + [f for f in auth if f.get("status") == "parked"])
    if not auth:
        return
    v, src = fleet_roles.resolve("wake", "auth", settings=settings)
    if v != "expiry":
        return
    last = _epoch(wake.get("_expiry_checked"))
    if last is not None and 0 <= now - last < EXPIRY_EVERY:
        return
    wake["_expiry_checked"] = _iso(now)
    _write_json(os.path.join(_state(), "wake.json"), wake)
    cmd = os.environ.get("FLEET_TICK_HOOKS_RENEW")
    argv = [cmd] if cmd else [sys.executable, os.path.join(HERE, "fleet_auth.py"), "renew", "--events"]
    rc, out = _run(argv, _float_env("FLEET_TICK_HOOKS_EXPIRY_TIMEOUT", EXPIRY_TIMEOUT))
    if rc != 0:
        return  # a slow or broken check says nothing; the next hour tries again
    refs, key_refs, sso_refs = [], set(), set()
    for ln in out.splitlines():
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if isinstance(ev, dict):
            ref = str(ev.get("ref") or ev.get("title") or ln)
            refs.append(ref)
            if str(ev.get("type") or "").startswith("auth.key-"):  # a registered API key (#158), not a token
                key_refs.add(ref)
            elif str(ev.get("type") or "").startswith("auth.sso-"):  # an AWS SSO session (#385): its expiry is news too
                refs[-1] = str(ev.get("eid") or ref)
                sso_refs.add(refs[-1])
    refs = sorted(set(refs))
    old = wake.get("_expiry_set") or []
    if refs == old:
        return
    if not set(refs) - set(old):  # only fewer are due: nothing new to wake AUTH for
        wake["_expiry_set"] = refs
        if not refs:
            wake.pop("_expiry_set")
        _write_json(os.path.join(_state(), "wake.json"), wake)
        return
    name = auth[0]["name"]
    timeout = REOPEN_SEND_TIMEOUT if auth[0].get("status") == "parked" else SEND_TIMEOUT
    what = _expiry_what(len(refs) - len(key_refs) - len(sso_refs), len(key_refs), len(sso_refs))
    ok, detail = _send(_sender(), name, EXPIRY_TEXT % (_src_word(src), what), timeout)
    if ok:
        wake["_expiry_set"] = refs
        _write_json(os.path.join(_state(), "wake.json"), wake)
        emit("WAKE %s (expiry, %s)" % (name, what))
    else:
        emit("WAKE %s failed (%s)" % (name, detail))


# ---- register_renew --------------------------------------------------------------------------------------------

def register_timeout(conf):
    env = _float_env("FLEET_REGISTER_RENEW_TIMEOUT", 0)
    if env:
        return env
    return fleet_roles.duration_secs(conf.get("timeout")) or RENEW_TIMEOUT


def _register_renew(lanes, conf, now, emit):
    every = fleet_roles.duration_secs(conf.get("every"))
    if not every:
        return
    path = os.path.join(_state(), "register-renew.json")
    rec = _read_json(path, {})
    last = _epoch(rec.get("at"))
    if last is not None and 0 <= now - last < every:
        return
    live = [{"name": f["name"], "role": f.get("role"), "cli": f.get("cli"), "session_id": f.get("session_id")}
            for f in lanes if f.get("status") == "live"]
    log = os.path.join(_state(), "logs", "register-renew.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    rc, _ = _run(conf["run"], register_timeout(conf), shell=True, stdin_text=json.dumps(live), out_file=log)
    if rc == 124:
        with open(log, "a") as f:
            f.write("[%s] register_renew timed out after %ss and was killed\n" % (_iso(now), register_timeout(conf)))
    _write_json(path, {"at": _iso(now), "rc": rc})
    if rc == 0:
        emit("RENEW ran (rc=0, next in %s)" % conf["every"])
    else:
        emit("RENEW failed (rc=%d, see %s)" % (rc, log))


# ---- entry point -----------------------------------------------------------------------------------------------

def run(facts_fn, emit, tell_route=False, one=None):
    """Run the due hooks. facts_fn() returns the tick's lane facts (only called once a hook is configured); emit(line)
    prints one result line. tell_route (issue #787, `fleet tick --hooks-only`): an overdue WARN also goes to ROUTE as a
    message, once per streak, since nobody reads the schedule job's output. one(name): that lane's facts read again, for a fresh turn state after
    INBOX's poll. Never raises: a broken hook is one line,
    not a failed tick."""
    _browser_jobs(emit)
    _owed(emit)
    try:
        settings = fleet_roles.load()[0]
        mode = fleet_roles.cost_mode()  # issue #147: the cost-mode preset's wakes count as configured
        wakes = [(r,) + tuple(fleet_roles.resolve("wake", r, settings=settings, mode=mode)) for r in DESK_ROLES]
        wants_wake = any(isinstance(v, str) and (v.startswith("cron:") or v == "expiry") and _wake_counts(r, src, settings)
                         for r, v, src in wakes)
        conf = settings.get("register_renew")
        rollover = settings.get("account_rollover", "off") != "off" or _rollover_active()  # issue #862
        if not wants_wake and not conf and not rollover:
            return
        lock = _lock()
        if lock is None:
            return  # another tick is running the hooks right now
        try:
            now = _now()
            lanes = [f for f in facts_fn() if isinstance(f, dict)]
            wake = _read_json(os.path.join(_state(), "wake.json"), {})  # read under the lock
            if wants_wake:
                _cache_warns(lanes, settings, now, wake, emit)
                _cron_wakes(lanes, settings, now, wake, emit, tell_route)
                _expiry_wake(lanes, settings, now, wake, emit)
            if conf:
                _register_renew(lanes, conf, now, emit)
            if rollover:
                _account_rollover(lanes, emit)
            if wants_wake:
                _clock_checks(lanes, settings, now, wake, emit, tell_route, one)  # last: its poll delays no other hook
        finally:
            lock.close()  # closing the fd drops the flock
    except Exception as e:  # noqa: BLE001
        emit("WARN tick hooks: %s: %s" % (type(e).__name__, e))


def _rollover_active():
    """Issue #862: a rollover that is draining or moving takes its next step (or lifts its holds) after the setting
    went off."""
    try:
        with open(os.path.join(_state(), "account-rollover", "state.json")) as f:
            return json.load(f).get("phase") in ("drain", "moving")
    except (OSError, ValueError, AttributeError):
        return False


def _account_rollover(lanes, emit):
    """Issue #862: one step of the account rollover (lib/fleet_account_rollover.py) under the hooks lock."""
    try:
        import fleet_account_rollover
        fleet_account_rollover.step(lanes, emit, lambda to, text: _send(fleet_account_rollover.FROM, to, text))
    except Exception as e:  # noqa: BLE001
        emit("WARN account rollover: %s: %s" % (type(e).__name__, e))


def _owed(emit):
    """Part of issue #505: messages that waited for a damaged desks-off.json go out once it is repaired."""
    try:
        import fleet_owed
        for line in fleet_owed.flush():
            emit(line)
    except Exception as e:  # noqa: BLE001
        emit("WARN owed messages: %s: %s" % (type(e).__name__, e))


def _browser_jobs(emit):
    """Issue #483: recorded browser jobs get their supervisor back after a reboot or a kill. No job store: nothing.
    With the opt-in on, one line counts the agent tabs that nobody uses any more; nothing is closed."""
    try:
        import fleet_browser_job
        fleet_browser_job.recover()
        line = fleet_browser_job.leftovers()
        if line:
            emit(line)
    except Exception as e:  # noqa: BLE001
        emit("WARN browser jobs: %s: %s" % (type(e).__name__, e))


def _lock():
    """The open lock file holding LOCK_EX on $FLEET_STATE/tick-hooks.lock, or None when another tick holds it."""
    os.makedirs(_state(), exist_ok=True)
    f = open(os.path.join(_state(), "tick-hooks.lock"), "a")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError):
        f.close()
        return None
    return f
