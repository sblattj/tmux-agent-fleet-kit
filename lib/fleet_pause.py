#!/usr/bin/env python3
"""fleet pause | resume (issue #1053): hold the whole fleet still, and let it go again.

  fleet pause [--wait 15m] [--reason TEXT] [--no-tell] [--json]
                            nothing new starts from here on; waits up to --wait for running work to end, then prints SAFE,
                            or NOT SAFE with one line per thing that still runs. Exit 0 SAFE, 3 NOT SAFE. It never kills
                            anything, and the time limit ends the waiting, never the pause. Run it again to look again.
  fleet pause status [--json]   paused or not, since when, what still runs, how many lanes have a message held; any role
  fleet resume [--dry-run]  ends the pause: each lane that had a message held gets one pointer to its inbox, the schedule
                            starts again, owed goal re-arms go out. Works with no tmux server.

While it is paused ($FLEET_STATE/pause.json exists):
- fleet launch, reopen, restore, start, move, desks up and every other command that starts an agent is refused with the
  reason (bin/fleet), and so is every pane or tmux server the kit would make (lib/fleet_tmux_pane.sh, fleet_mesh).
- A message is written to its inbox as always. Its wake or reopen is held: one marker per lane in pause-held/, taken by
  `fleet resume`. A waker, a goal re-arm or a doorbell that was already waiting looks again right before it types.
- No timer fires: the schedule, the tick hooks and the acting steps of fleet tick stand still. A job due meanwhile runs once
  after the resume. A hold a person put on the schedule is not touched.
- An approved outbox send that has not started is refused before anything of the approval is spent (fleet outbox send).

A pause.json that can't be read counts as paused: `fleet resume` moves it aside. Only descendants of the `runner` in it
(pid and start time) may start lanes: `fleet restore` while it brings a recorded fleet back. A message is held even then.

How no wake gets lost: hold() writes the marker under pause-held/.lock and only if the fleet is still paused, always
after the inbox line is there. Resume removes pause.json under the same lock and then takes the markers. So a sender either
leaves a marker that the resume sees, or hears "not paused" and wakes the lane itself.

Python 3.8+ stdlib only. Internal CLI:
  check [--for-message]     exit 1 and the reason on stdout while this process must not start anything
  ls-line                   the `PAUSED ...` footer of fleet ls, nothing when not paused
  wake-line                 the line on top of fleet ls and fleet tick when the timed wake of a fleet sleep failed (#1077)
  tick                      the PAUSED line of fleet tick; when not paused, markers left by a resume that died go out now
"""
import argparse
import calendar
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_tmux_restart_hold as rh  # noqa: E402
import fleet_rows  # noqa: E402

PAUSED = "the fleet is paused"  # in every reason; fleet_mesh and fleet_decisions look for it
NOT_SAFE = 3
ASLEEP = ("sleeping", "asleep", "waking")  # the phases of fleet sleep and fleet wake (issue #1077)
DEFAULT_WAIT = "15m"
FLUSH_TRIES = 3
PUSHES = re.compile(r"(?:^|[\s/;&|('\"])(git(?:\s+-{1,2}\S+(?:\s+[^\s-]\S*)?)*\s+push|gh\s+release\s+(?:create|upload|edit|delete)"
                    r"|gh\s+pr\s+merge|(?:npm|pnpm|bun|yarn)\s+publish|twine\s+upload|cargo\s+publish)(?=$|[\s;&|)'\"])")


# ---------------------------------------------------------------- the state

def state_dir():
    return rh.state_dir()


def path():
    return os.path.join(state_dir(), "pause.json")


def held_dir():
    return os.path.join(state_dir(), "pause-held")


def record_path():
    return os.path.join(state_dir(), "restart", "record.json")


def on():
    """One lstat, so every wake can ask."""
    return os.path.lexists(path())


def read():
    """The pause, None when there is none. One that can't be read is a pause: {"damaged": why}."""
    try:
        with open(path(), encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or not isinstance(d.get("since"), str):
            raise ValueError("expected an object with since")
        return d
    except FileNotFoundError:
        return {"damaged": "a dangling link"} if on() else None
    except (OSError, ValueError, RecursionError) as e:
        return {"damaged": " ".join(str(e).split())[:200] or type(e).__name__}


def _write_json(p, doc):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = "%s.tmp.%d-%d" % (p, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


def write(doc):
    _write_json(path(), doc)


@contextlib.contextmanager
def held_lock():
    """Every change from paused to not paused and every marker is made under this."""
    os.makedirs(held_dir(), exist_ok=True)
    with open(os.path.join(held_dir(), ".lock"), "a") as f:
        end = time.monotonic() + 3
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:  # fleet restart --all holds it from a lane's stop to its start (issue #1063)
                    print("waiting: another command is stopping or starting a lane (fleet restart --status)", file=sys.stderr, flush=True)
                    fcntl.flock(f, fcntl.LOCK_EX)
                    break
            time.sleep(0.05)
        yield


def update(**fields):
    """Change fields of the running pause; False when it ended meanwhile or can't be read."""
    with held_lock():
        d = read()
        if not d or d.get("damaged"):
            return False
        d.update(fields)
        write(d)
        return True


def stamp(at=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now() if at is None else at))


def now():
    try:
        return float(os.environ.get("FLEET_NOW") or 0) or time.time()
    except ValueError:
        return time.time()


def age(at):
    try:
        s = max(0, int(now() - calendar.timegm(time.strptime(at, "%Y-%m-%dT%H:%M:%SZ"))))
    except (TypeError, ValueError):
        return "?"
    return "%ds" % s if s < 120 else "%dm" % (s // 60) if s < 7200 else "%dh" % (s // 3600)


def start_of(pid):
    """When pid started, as ps prints it: a pid reused after a restart has another one. One process writes it and another
    compares it, so neither's own language or time zone may show in it."""
    env = dict(os.environ, LC_ALL="C")
    env.pop("TZ", None)
    return " ".join(rh._ps(pid, "lstart=", env).split())


def is_runner(d):
    """Is this process the runner of the pause, or one of its descendants?"""
    r = (d or {}).get("runner")
    if not isinstance(r, dict) or not isinstance(r.get("pid"), int) or r["pid"] <= 1 or not r.get("start"):
        return False
    return rh.ancestor(r["pid"]) and start_of(r["pid"]) == r["start"]


def may_compact():
    """Issue #1077: is this very process (no child of it) the fleet sleep that compacts now? fleet wake changes the phase
    first, so a sleep that is still at work gets a no from then on."""
    d = read() or {}
    r = d.get("runner")
    return (d.get("phase") == "sleeping" and isinstance(r, dict) and r.get("pid") == os.getpid()
            and bool(r.get("start")) and start_of(os.getpid()) == r["start"])


def describe(d):
    if d.get("damaged"):
        return "%s (pause.json can't be read: %s)" % (PAUSED, d["damaged"])
    return "%s since %s by %s%s" % (PAUSED, d["since"], d.get("by") or "?", ": %s" % d["reason"] if d.get("reason") else "")


def reason(for_message=False):
    """Why this process must not start a lane, desk or pane now, or None."""
    d = read()
    if d is None or (not for_message and is_runner(d)):
        return None
    if for_message:
        return "%s: the message waits in the inbox, and fleet resume wakes the lane" % describe(d)
    if os.path.lexists(record_path()):
        return "%s: the fleet is stopped for a computer restart or shutdown, and fleet restore brings it back (ROUTE or the human runs it)" % describe(d)
    return "%s: nothing new starts until fleet resume (ROUTE or the human runs it)" % describe(d)


# ---------------------------------------------------------------- held wakes

def hold(to, why="message"):
    """Leave a marker for a wake or reopen of <to> that is not done now. Returns the text for the sender, or None when
    the fleet is not paused any more: then the caller wakes the lane as usual. Call it after the inbox line is written."""
    if not on():
        return None
    with held_lock():
        d = read()
        if d is None:
            return None
        _mark(to, why)
    return "%s: held, no wake and no reopen now; fleet resume wakes %s, so send nothing more for it" % (describe(d), to)


def _mark(to, why, **more):
    """The lane's marker, under held_lock(). One that is there keeps its id."""
    p = os.path.join(held_dir(), "%s.json" % to)
    try:
        with open(p, encoding="utf-8") as f:
            old = json.load(f)
        if not isinstance(old, dict) or not isinstance(old.get("id"), str):
            raise ValueError("expected an object with id")
    except (OSError, ValueError, RecursionError):
        old = {"id": "pause-%s-%s" % (to, uuid.uuid4().hex[:12]), "lane": to, "at": stamp(), "why": why}
    else:
        if old.pop("flushing", False):
            # A later pause needs its own pointer even if the old one is still being sent.
            old = {"id": "pause-%s-%s" % (to, uuid.uuid4().hex[:12]), "lane": to, "at": stamp(), "why": why}
        elif all(old.get(k) == v for k, v in more.items()):
            return
    _write_json(p, dict(old, **more))


def goals_wait():
    """The lanes whose goal waits for the resume."""
    import fleet_mesh as mesh
    try:
        return {n[:-5] for n in os.listdir(os.path.join(state_dir(), "goal-wait")) if n.endswith(".json") and not n.startswith(".")
                and (mesh.read_goal_wait(n[:-5]) or {}).get("resume")}
    except (OSError, ValueError):
        return set()


def _mark_told(d):
    """Resume: a marker for each lane that was told to stop, and for each whose goal waits for the resume, so it hears
    that it can go on even with no message held. Before pause.json goes, so a resume that dies keeps them. notTold: lanes
    that were down when a fleet sleep ended (issue #1077)."""
    import fleet_mesh as mesh
    names = {n for n in d.get("told") or [] if isinstance(n, str)} | goals_wait()
    r = mesh.load_roster()
    for n in sorted(names - set(d.get("notTold") or [])):
        if (r.get(n) or {}).get("status", "live") in ("live", "parked") and n in r:
            _mark(n, "told", told=True)


def held():
    try:
        return sorted(n[:-5] for n in os.listdir(held_dir()) if n.endswith(".json") and not n.startswith("."))
    except OSError:
        return []


def _finish_marker(path, rec, tries=None):
    """A new pause may have marked this same lane while deliver ran outside the lock."""
    with held_lock(), contextlib.suppress(FileNotFoundError):
        with open(path, encoding="utf-8") as f:
            if json.load(f).get("id") != rec["id"]:
                return
        if tries is None:
            os.unlink(path)
        else:
            _write_json(path, dict(rec, tries=tries))


def waves(names, desks):
    size = max(1, int(min(1000, _float("FLEET_RESUME_WAVE_SIZE", 4))))
    for group in ([n for n in names if n in desks], [n for n in names if n not in desks]):
        for i in range(0, len(group), size):
            yield group[i:i + size]


def wait_load(out):
    limit = 2 * (os.cpu_count() or 1)
    end = time.monotonic() + min(300, _float("FLEET_RESUME_LOAD_WAIT", 30))
    try:
        while os.getloadavg()[0] > limit:
            left = end - time.monotonic()
            if left <= 0:
                out.append("WARN load still above %d, continuing after the load wait" % limit)
                return
            time.sleep(min(1, left))
    except (OSError, AttributeError):
        return


def confirm_wave(names, goals, out, retry=False, restoring=None, facts=None):
    """A live owned pane confirms startup. Only goals expected to run have to be active."""
    import fleet_mesh as mesh
    repair = "fleet restore" if restoring and not facts else None  # facts: fleet restart --all, of these lanes only
    delay = min(300, _float("FLEET_RESUME_WAVE_WAIT", 15))
    end = time.monotonic() + delay
    while True:
        try:
            rows = {f["name"]: f for f in (facts or _facts)()}
        except (OSError, ValueError, subprocess.SubprocessError):
            rows = {}
        pending = [n for n in names if not rows.get(n, {}).get("paneAlive") or
                   (n in goals and rows[n].get("goalState") not in ("active", "achieved"))]
        if not pending:
            return
        left = end - time.monotonic()
        if left > 0:
            time.sleep(min(1, left))
            continue
        if restoring or (retry and not on()):
            previous = retry if isinstance(retry, dict) else {}
            retry = False
            started = False
            for n in pending:
                f = rows.get(n, {})
                if n not in goals or not f.get("paneAlive") or f.get("turn") != "idle":
                    continue
                entry = mesh.load_roster().get(n) or {}
                if restoring:
                    sid = restoring[n].get("session_id")
                    if (sid and sid == f.get("session_id") == entry.get("session_id") and
                            mesh._at_empty_prompt(n, entry) and not mesh._rearm_pause()):
                        marker = mesh.read_goal_wait(n)
                        if marker and marker.get("manual"):
                            state, _ = mesh._goal_mark(n, entry)
                            if not state or state in ("active", "achieved", "complete", "completed"):
                                continue
                            out.append(mesh.goal_rearm(n, force=True, wait=1, alert=False, queued_wait=0))
                        elif not marker and not mesh.read_owed(n):
                            out.append(mesh.goal_rearm_now(n)[1])
                        else:
                            continue
                        started = True
                elif mesh._at_empty_prompt(n, entry):
                    if not mesh.owed_now(n, entry)[0]:
                        # The first key consumes the debt, even when the CLI drops that key.
                        # Require the very same wait and unchanged inactive session goal.
                        marker, mark = previous.get(n, (None, None))
                        if (not marker or not mark[0] or mark[0] in ("active", "achieved", "complete", "completed")
                                or marker != mesh.read_goal_wait(n) or mesh._goal_mark(n, entry) != mark
                                or _flocked(os.path.join(state_dir(), "goal-wait", ".%s.lock" % n))
                                or not mesh.write_owed(n, entry, marker)):
                            continue
                    mesh._spawn_rearm(n, "resume retry", "--owed")
                    started = True
            restoring = None
            if started:
                end = time.monotonic() + delay
                continue
        for n in pending:
            out.append("WARN %s: goal not confirmed active. Check the lane and run %s" % (n, repair or "fleet goal-rearm " + n)
                       if n in goals else "WARN %s: no live pane confirmed. Check fleet ls" % n)
        return


def wake_order(names, out, owed):
    import fleet_mesh as mesh
    import fleet_restart
    for group in waves(names, fleet_restart.DESKS):
        wait_load(out)
        if on():
            return
        goals = {n for n in group if n in owed or (mesh.read_goal_wait(n) or {}).get("resume")}
        roster = mesh.load_roster()
        previous = {n: (mesh.read_goal_wait(n), mesh._goal_mark(n, roster.get(n) or {})) for n in goals}
        yield from group
        if on():
            return
        if owed.intersection(group):
            out.extend(mesh.rearm_tick_lines(only=owed.intersection(group)))
        confirm_wave(group, goals, out, retry=previous)


def waves_busy():
    return (_flocked(os.path.join(state_dir(), "restart", ".lock")) or
            _flocked(os.path.join(held_dir(), ".flush")))


def _woken_since(mesh, to):
    """Did a message that came after the resume point the lane at its inbox? That pointer covered every line."""
    entry = mesh.load_roster().get(to)
    if not isinstance(entry, dict) or entry.get("status") in ("parked", "done"):
        return False
    need, wait = (mesh._rewake_lines if mesh.typed_doorbell(entry) else mesh._wake_needed)(to)[:2]
    return not need and not wait


def flush(automatic=False, exclude=(), resume=False):
    """Point every lane with a marker at its inbox, once. Returns the lines to print. A marker goes away only after its
    pointer is out, and the pointer's inbox line has the marker's id, so a run that died in between is finished by the
    next one without a second line."""
    out = []
    owed = set()
    if resume:
        import glob
        owed = {os.path.basename(p)[1:-5] for p in glob.glob(os.path.join(state_dir(), "goal-wait", ".*.owed"))} - set(exclude)
    if (not held() and not owed) or on() or (automatic and waves_busy()):
        return out
    import fleet_mesh as mesh
    os.makedirs(held_dir(), exist_ok=True)
    with open(os.path.join(held_dir(), ".flush"), "a") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return ["held messages: another command is sending the pointers now"]
        for to in wake_order(sorted(set(held()) | owed), out, owed):
            if on():  # paused again: the rest waits for the next resume
                break
            p = os.path.join(held_dir(), "%s.json" % to)
            with held_lock():
                if on():
                    break
                try:
                    with open(p, encoding="utf-8") as f:
                        rec = json.load(f)
                    if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
                        raise ValueError("expected an object with id")
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, RecursionError):
                    rec = {"id": "pause-%s-%d" % (to, int(os.lstat(p).st_mtime)), "lane": to}
                if automatic and (rec.get("tries") or 0) >= FLUSH_TRIES:
                    out.append("WARN %s: wake still pending. Check the lane and retry with fleet resume" % to)
                    continue
                rec["flushing"] = True
                _write_json(p, rec)
            try:
                n = mesh.unread_count(to)
                if not n and not rec.get("told"):
                    _finish_marker(p, rec)
                    out.append("%s: read its messages already" % to)
                    continue
                if not rec.get("told") and _woken_since(mesh, to):
                    _finish_marker(p, rec)
                    out.append("%s: a later message woke it already" % to)
                    continue
                text = "%d message(s) waited in your inbox while the fleet was paused: run peer_inbox" % n if n else ""
                if rec.get("told"):
                    text = "%s: carry on where you stopped, and mark the hold in your goal file answered if you made one.%s" % (
                        mesh.RESUMED, " " + text if n else "")
                res = mesh.deliver("fleet", to, text, message_id=rec["id"], wake_duplicate=True)
            except Exception as e:  # noqa: BLE001  one lane never holds up the others
                res = "FAILED: %s: %s" % (type(e).__name__, e)
            if PAUSED in res:
                break  # a new pause; its marker is this one
            tries = int(rec.get("tries") or 0) + 1
            if "FAILED" in res:
                _finish_marker(p, rec, tries)
                retry = "the next fleet tick tries again" if tries < FLUSH_TRIES else "check the lane and retry with fleet resume"
                out.append("WARN %s: %s; %s" % (to, res, retry))
                continue
            _finish_marker(p, rec)
            out.append("%s%s: %s" % ("WARN " if "FAILED" in res else "", to, res))
    return out


# ---------------------------------------------------------------- what still runs

def item(kind, name, what, block=True, lane=None):
    """name is what --cut takes; lane is who hears of it when that is another name."""
    return dict({"kind": kind, "name": str(name), "what": what, "block": block}, **({"lane": lane} if lane else {}))


def _lines(argv, timeout=60, env=None):
    p = fleet_rows.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
                       check=False, env=env)
    if p.returncode:
        raise OSError((p.stderr.strip() or "exit %d" % p.returncode)[-200:])
    return p.stdout


def _facts():
    return json.loads(_lines([os.path.join(ROOT, "bin", "fleet-lifecycle"), "all-facts"], timeout=300,
                             env=dict(os.environ, FLEET_STATE=state_dir())))


def _flocked(p):
    """Does another process hold a flock on this file?"""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def _desks_lock_live(pid):
    """Does pid still hold the desks layout lock? After a power cut its number can be a later program's."""
    return subprocess.call(["bash", "-c", '. "$1"; desks_lock_live "$2"', "-", os.path.join(ROOT, "lib", "fleet_desks_lock.sh"), str(pid)],
                           env=dict(os.environ, STATE=state_dir()), stdin=subprocess.DEVNULL) == 0


def _alive(pid):
    try:
        os.kill(int(pid), 0)
    except (ProcessLookupError, ValueError, TypeError, OverflowError):
        return False
    except PermissionError:
        pass
    return int(pid) > 1


def scan_lanes(caller):
    import fleet_mesh as mesh
    fs = [f for f in _facts() if f.get("paneAlive")]
    return lane_items(mesh, fs, caller) + _pushes(mesh, fs)


def lane_items(mesh, fs, caller):
    """What runs in these lanes (facts of lanes with a live pane)."""
    out = []
    for f in fs:
        n, turn, mine = f["name"], f.get("turn"), f["name"] == caller
        if mine:
            out.append(item("caller", n, "%s runs this command: its own turn and background command do not count" % n, False))
        elif turn == "dialog":
            out.append(item("dialog", n, "%s has a question or a permission prompt open" % n))
        elif turn == "open":
            out.append(item("turn", n, "%s is in the middle of a turn" % n))
        elif turn != "idle":
            out.append(item("unknown", n, "%s (%s): can't tell whether a turn runs" % (n, f.get("cli") or "?")))
        if f.get("shell") and not mine:
            out.append(_background(f))
        why = _typed(mesh, f)
        if why:
            out.append(item("typed", n, "%s has %s" % (n, why)))
    return out


def tasks_of(f):
    """The background tasks of a Claude lane that still run, from its transcript (fleet_bg_tasks.live). Raises when it
    can't be read."""
    import glob
    import fleet_bg_tasks
    home = os.environ.get("FLEET_CLAUDE_HOME") or os.path.join(os.path.expanduser("~"), ".claude")
    files = glob.glob(os.path.join(glob.escape(home), "projects", "*", "%s.jsonl" % f.get("session_id")))
    return fleet_bg_tasks.live(files[0], since=stamp(f["launchedAt"]) if f.get("launchedAt") else None,
                               also=fleet_bg_tasks.subagents(files[0]))


def _background(f):
    """A worker's background command always blocks. A desk keeps Monitors on purpose (issue #390): those are a note."""
    n = f["name"]
    if (f.get("role") or "worker") == "worker":
        return item("background", n, "%s has a background command running" % n)
    try:
        tasks = tasks_of(f)
        if tasks and all(t.get("tool") == "Monitor" for t in tasks):
            return item("monitor", n, "%s only watches (%d Monitor)" % (n, len(tasks)), False)
    except Exception:  # noqa: BLE001  unreadable: it blocks
        pass
    return item("background", n, "%s has a background command running" % n)


def _typed(mesh, f):
    """Why the lane's input box holds something unsent, or None. Never the text."""
    pane = f.get("pane")
    if not pane or f.get("cli") == "opencode":
        return None
    got = mesh._read_screen(pane)
    if got is None or got[0] is None:
        return "a pane that can't be read"
    why = mesh.draft_reason(got[0], got[1], got[2])
    return "text in its input box that was not sent" if why else None


def _pushes(mesh, fs, roots=None):
    """A push, release or publish in a lane's process tree, whatever its turn says. roots: pid -> name of lanes that have
    no pane."""
    panes = {f["pane"]: f["name"] for f in fs if f.get("pane")}
    roots = {pid: n for pid, n in (roots or {}).items() if pid}
    if not panes and not roots:
        return []
    text = _lines(mesh._tmux_argv("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"), timeout=15) if panes else ""
    for ln in fleet_rows.split(text):
        a = ln.split()
        if len(a) == 2 and a[0] in panes:
            roots[int(a[1])] = panes[a[0]]
    kids, cmd = {}, {}
    for ln in fleet_rows.split(_lines(["ps", "-axww", "-o", "pid=,ppid=,command="])):
        a = ln.split(None, 2)
        if len(a) == 3 and a[0].isdigit() and a[1].isdigit():
            kids.setdefault(int(a[1]), []).append(int(a[0]))
            cmd[int(a[0])] = a[2]
    out = []
    for root, name in sorted(roots.items(), key=lambda x: x[1]):
        todo, found = list(kids.get(root, [])), None
        while todo:
            pid = todo.pop()
            todo += kids.get(pid, [])
            # the CLI's own command line can quote a prompt; a push is the program itself or a shell's -c text
            head = cmd.get(pid, "").split(None, 1)[0].rsplit("/", 1)[-1].lstrip("-")
            if head in ("git", "gh", "npm", "pnpm", "bun", "yarn", "node", "twine", "cargo", "sh", "bash", "zsh", "dash"):
                m = PUSHES.search(cmd.get(pid, ""))
                found = found or (m and " ".join(m.group(1).split()))
        if found:
            out.append(item("publish", name, "%s runs a push or publish (%s)" % (name, " ".join(
                w for w in found.split() if not w.startswith("-"))[:60])))
    return out


def scan_outbox():
    out = []
    import fleet_outbox as ob
    if not os.path.isdir(ob.ODIR):
        return out
    with ob.Locked(10):
        d = ob.load_ledger()
        for mid, m in sorted(d.items()):
            if isinstance(m, dict) and m.get("sendSnapshot") and ob.snapshot_active(m):
                out.append(item("send", mid, "outbox draft %s is being sent right now" % mid))
        for mid in ob.hand.open_presses(d):
            out.append(item("hand-press", mid, "OUTBOX began a hand press of draft %s and has not said how it ended: it runs "
                            "fleet outbox hand-sent %s, or hand-cancel %s if it didn't press; both work while paused"
                            % (mid, mid, mid)))
    return out


def scan_auth():
    import fleet_auth as au
    out = []
    if os.path.lexists(au.slot_path()):
        s = au.read_slot()
        if not isinstance(s, dict):
            out.append(item("sign-in", "AUTH", "a sign-in slot that can't be read (auth/slot.json)"))
        elif au._age(s.get("at")) < au.slot_secs():
            out.append(item("sign-in", s.get("id") or "AUTH", "sign-in %s is in progress (%s, for %s)" % (
                s.get("id") or "?", s.get("by") or "?", s.get("for") or "?"), lane=s.get("for")))
        else:
            out.append(item("sign-in", s.get("id") or "AUTH", "sign-in %s was left open and has expired" % (s.get("id") or "?"), False))
    if _flocked(os.path.join(au.auth_dir(), ".lock")):
        out.append(item("auth-lock", "auth-lock", "the auth lock is held (auth/.lock)"))
    return out


def scan_test_slot():
    tool = os.environ.get("FLEET_PAUSE_TEST_SLOT") or os.path.join(ROOT, "bin", "fleet-test-slot")
    d = json.loads(_lines([tool, "status", "--json"]))
    out = []
    for k, r in sorted((d.get("held") or {}).items()):
        if not r.get("stale"):
            out.append(item("test-slot", r.get("holder") or k, "%s holds kit test slot %s" % (r.get("holder") or "?", k)))
    for r in d.get("waiting") or []:
        if not r.get("stale"):
            out.append(item("test-queue", r.get("holder") or "?", "%s waits in the kit test queue and may still get a slot" % (
                r.get("holder") or "?")))
    for k, r in sorted((d.get("locks") or {}).items()):
        if not r.get("stale"):
            out.append(item("lock", r.get("holder") or k, "%s holds the lock %s" % (r.get("holder") or "?", k)))
    return out


def scan_jobs():
    import fleet_schedule as sch
    return [item("job", j, "the schedule job %s is running" % j) for j in sch.JOBS
            if sch.holder(j + ".lock") is not None]


def scan_sides():
    import fleet_side
    out = []
    for r in fleet_side.rows():
        if r.get("status") == "running" and fleet_side.whose(r) is not False:
            if r.get("host") == "relay":  # it never ends by itself, and only writes what comes in to an inbox
                out.append(item("relay", r.get("id"), "the relay agent runs and keeps receiving", False))
                continue
            out.append(item("side", r.get("id"), "side run %s of %s is running" % (r.get("id"), r.get("parent") or "?"), lane=r.get("parent")))
    return out


def scan_browser():
    p = os.path.join(state_dir(), "browser-jobs", "jobs.json")
    try:
        with open(p, encoding="utf-8") as f:
            jobs = json.load(f)["jobs"]
    except FileNotFoundError:
        return []
    return [item("browser-job", j.get("id"), "browser job %s from %s is running" % (j.get("id"), j.get("from") or "?"), lane=j.get("from"))
            for j in jobs if j.get("state") == "running"]


def scan_commands():
    """Lifecycle commands, desk restarts, kit updates and release gates in the middle of their work."""
    import glob
    import fleet_mesh as mesh
    st, out = state_dir(), []
    for p in sorted(glob.glob(os.path.join(st, "move-locks", "*.lock"))):
        if _flocked(p):
            n = os.path.basename(p)[:-5]
            out.append(item("command", n, "a launch, reopen, park or move of %s is running" % n))
    for p in sorted(glob.glob(os.path.join(st, "moves", "*", "transaction.json"))):
        n = os.path.basename(os.path.dirname(p))
        out.append(item("move", n, "the CLI move of %s is not finished" % n))
    for p in sorted(glob.glob(os.path.join(st, "locks", "desk-restart-*"))):
        n = os.path.basename(p)[len("desk-restart-"):]
        if mesh.restart_pending(n):
            out.append(item("desk-restart", n, "fleet desks restart of %s is running" % n))
    for p in sorted(glob.glob(os.path.join(st, "goal-wait", ".*.lock"))):
        if _flocked(p):
            n = os.path.basename(p)[1:-5]
            out.append(item("goal-rearm", n, "the goal of %s is being typed back" % n))
    for p in sorted(glob.glob(os.path.join(st, "wake", "pane-*.lock"))):
        if _flocked(p):
            n = os.path.basename(p)[len("pane-"):-5]
            out.append(item("typing", n, "a message pointer is being typed into pane %s" % n))
    try:  # issue #1063: its own children are lane commands, listed above; between two lanes only this shows it
        with open(os.path.join(st, "restart", "rolling.json"), encoding="utf-8") as f:
            r = json.load(f).get("runner") or {}
        if r.get("pid") != os.getpid() and _alive(r.get("pid")) and start_of(r["pid"]) == r.get("start"):
            out.append(item("restart", "restart", "fleet restart --all is running, pid %s" % r["pid"]))
    except (OSError, ValueError, AttributeError, KeyError):
        pass
    if rh.pending():
        out.append(item("tmux-restart", "tmux-restart", "fleet tmux-socket restart is running"))
    try:
        pid = os.readlink(os.path.join(st, "locks", "desks-layout"))
    except OSError:
        pid = None
    if pid and _desks_lock_live(pid):
        out.append(item("command", "desks", "fleet desks up (or a layout change) is running, pid %s" % pid))
    if _flocked(os.path.join(st, "migration-1.0", "lock")):
        out.append(item("update", "update", "fleet update is moving this fleet to a new version"))
    for p in sorted(glob.glob(os.path.join(st, "release-gate", "*.lock"))):
        try:
            with open(p) as f:
                pid = f.read().split()[0]
        except (OSError, IndexError):
            continue
        if rh.runs(pid, "release-gate"):
            out.append(item("release-gate", os.path.basename(p)[:12], "the release gate runs for %s, pid %s" % (
                os.path.basename(p)[:12], pid)))
    return out


def caller():
    return os.environ.get("FLEET_NAME") or ""


def scan(me=None):
    """Everything that still runs: a list of item(). A source that can't be read is one more thing left, never SAFE."""
    out = []
    for name, fn in (("the lanes", lambda: scan_lanes(caller() if me is None else me)), ("the outbox", scan_outbox),
                     ("sign-ins", scan_auth), ("the test slot", scan_test_slot), ("the schedule", scan_jobs),
                     ("side runs", scan_sides), ("browser jobs", scan_browser), ("running commands", scan_commands)):
        try:
            out += fn()
        except Exception as e:  # noqa: BLE001
            out.append(item("unreadable", name, "%s can't be checked: %s: %s" % (name, type(e).__name__, " ".join(str(e).split())[:200])))
    return out


def left(items):
    return [i for i in items if i["block"]]


def look(gap=None):
    """scan(), and when it is clean once more after a short gap: a wake or launch that passed its check just before the
    pause was written shows by then."""
    items = scan()
    if left(items):
        return items
    time.sleep(_float("FLEET_PAUSE_GAP", 2.0) if gap is None else gap)
    return scan()


def _float(name, default):
    try:
        return max(0.0, float(os.environ.get(name) or default))
    except ValueError:
        return default


# ---------------------------------------------------------------- the commands

def secs(text):
    m = re.fullmatch(r"(\d+)([smh]?)", str(text).strip())
    if not m:
        raise argparse.ArgumentTypeError("%r is not a time such as 90s, 15m or 1h" % text)
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def _log(kind, **more):
    try:
        import fleet_desks_off
        fleet_desks_off._log(dict({"kind": kind, "by": who()}, **more))
    except Exception:  # noqa: BLE001  a full disk must not stop a resume
        pass


def who():
    return os.environ.get("FLEET_NAME") or os.environ.get("FLEET_ROLE") or "human"


def begin(why="", wait=0, pid=None):
    """Write the pause (under the id PID, for a caller that noted it first), or keep the one there is. Returns (it, new)."""
    with held_lock():
        d = read()
        if d is not None and not d.get("damaged"):
            return d, False
        if d is not None:  # it held the fleet all the same; now it has a time and a name again
            _aside()
        d = {"on": True, "id": pid or uuid.uuid4().hex, "since": stamp(), "by": who(), "reason": " ".join(str(why or "").split())[:300],
             "waitSecs": wait, "phase": "draining", "told": []}
        write(d)
    _log("pause", reason=d["reason"])
    return d, True


def tell(items):
    """One inbox line to each lane in the middle of a turn, once per pause. It wakes nothing: the lane reads it with its
    next peer_inbox."""
    import fleet_mesh as mesh
    d = read() or {}
    told = list(d.get("told") or [])
    new = sorted({i["name"] for i in items if i["kind"] in ("turn", "background")} - set(told))
    text = ("FLEET PAUSED since %s. Bring your work to a safe point: finish or stop what runs in the background, commit, "
            "update your goal file, start nothing new. Then end the turn; with a goal, end it with: fleet-goal wait "
            "<goal.json> --on ROUTE --reason \"fleet resume\". If `fleet pause status` says not paused, this line is old: "
            "carry on." % d.get("since"))
    done = []
    for n in new:
        try:
            mesh.deliver("fleet", n, text, record_only=True, message_id="paused-%s-%s" % (d.get("since"), n))
            done.append(n)
        except Exception as e:  # noqa: BLE001
            print("WARN could not tell %s: %s" % (n, e), file=sys.stderr)
    if done:
        update(told=told + done)
    return done


def report(d, items, as_json):
    rest, notes = left(items), [i for i in items if not i["block"]]
    if as_json:
        print(json.dumps({"paused": d is not None, "safe": not rest, "left": rest, "notes": notes, "held": held(),
                          "pause": d, "record": os.path.lexists(record_path())}, indent=1, sort_keys=True))
        return
    for i in rest:
        print("  LEFT %s: %s" % (i["kind"], i["what"]))
    for i in notes:
        print("  note %s: %s" % (i["kind"], i["what"]))
    if held():
        print("  messages held for: %s" % ", ".join(held()))


def settle(wait, tell_lanes, say, cut=lambda i: False, more=lambda: []):
    """Look until nothing that blocks is left (or all of it may be cut), at most `wait` seconds. Returns the last look, or
    None when a resume ended the pause meanwhile."""
    since, end, told, last = (read() or {}).get("since"), time.monotonic() + wait, False, None
    while True:
        items = look() + more()
        now_d = read()
        if now_d is None or now_d.get("since") != since:
            print("FAIL pause: fleet resume ended this pause while it waited; the fleet is not held", file=sys.stderr)
            return None
        rest = [i for i in left(items) if not cut(i)]
        if rest and tell_lanes and not told:
            told = True
            names = tell(rest)
            if names:
                say("told in their inbox to reach a safe point: %s (they read it at their next peer_inbox; a SendMessage "
                    "gets there sooner)" % ", ".join(names))
        if not rest or time.monotonic() >= end:
            return items
        shown = [i["what"] for i in rest]
        if shown != last:
            say("waiting for %d: %s" % (len(shown), "; ".join(shown)))
            sys.stdout.flush()
            last = shown
        time.sleep(min(_float("FLEET_PAUSE_POLL", 5.0), max(0.0, end - time.monotonic())))


def cmd_pause(a):
    d, new = begin(a.reason, a.wait)
    if d.get("phase") in ("stopping", "stopped", "restoring") or os.path.lexists(record_path()):
        print("FAIL pause: a restart record is open (%s): fleet restore brings that fleet back first" % record_path(), file=sys.stderr)
        return 1
    say = (lambda s: print(s, file=sys.stderr)) if a.json else print
    say("%s%s" % (describe(d), "" if new else " (it was paused already; looking again)"))
    sys.stdout.flush()
    asleep = d.get("phase") in ASLEEP
    if asleep:
        say("the fleet is %s, which holds it already: fleet sleep --status, and fleet wake ends it" % d["phase"])
    items = settle(a.wait, not a.no_tell and not asleep, say)
    if items is None:
        return 1
    rest = left(items)
    with held_lock():
        d = read()
        asleep = bool(d) and d.get("phase") in ASLEEP  # a fleet sleep may have begun while this waited (issue #1077)
        if d and not d.get("damaged"):
            d["lastLook"] = {"at": stamp(), "left": rest}
            if not asleep:
                d["phase"] = "draining" if rest else "paused"
            write(d)
    report(read(), items, a.json)
    if rest:
        say("NOT SAFE: %d thing(s) still run after waiting %ds. The fleet stays paused; nothing was killed. Run fleet pause "
            "again to look again, or fleet resume to go on." % (len(rest), a.wait))
        return NOT_SAFE
    say("SAFE: nothing runs. The fleet stays %s." % ("asleep until fleet wake" if asleep else "paused until fleet resume"))
    return 0


def cmd_status(a):
    d = read()
    if d is None and not a.json:
        print("not paused")
        for n in held():
            print("  %s still has a pending pointer from the last pause: run fleet resume to retry" % n)
        return 0
    items = scan() if d is not None else []
    if not a.json:
        if d.get("damaged"):
            print("The pause file is damaged, so the fleet counts as paused: nothing starts and every message is held, but "
                  "reading works. fleet resume clears it, or run fleet pause again to keep the pause. (%s: %s)" % (path(), d["damaged"]))
        else:
            print("PAUSED: %s (%s ago, %s)" % (describe(d), age(d.get("since")), d.get("phase") or "?"))
        if wake_line():
            print(wake_line())
    report(d, items, a.json)
    if not a.json:
        print("SAFE: nothing runs" if not left(items) else "NOT SAFE: %d thing(s) still run" % len(left(items)))
    return 0


def finish(exclude=()):
    """What a resume does once pause.json is gone. Every step may run twice."""
    out = flush(exclude=exclude, resume=True)
    env = dict(os.environ, FLEET_STATE=state_dir())
    try:
        out += _lines([sys.executable, os.path.join(HERE, "fleet_schedule.py"), "ensure"], env=env).splitlines()
    except (OSError, subprocess.SubprocessError) as e:
        out.append("WARN schedule: %s; the next fleet tick starts it" % e)
    return out


def _aside():
    """Keep a damaged pause.json next to its place, for a look later. A name of its own each time."""
    os.replace(path(), "%s.damaged-%s-%s" % (path(), time.strftime("%Y%m%dT%H%M%S"), uuid.uuid4().hex[:6]))


def lift(exclude=()):
    """Remove pause.json (one that can't be read is moved aside). Returns what was there."""
    with held_lock():
        d = read()
        if d is None:
            return None
        try:
            _mark_told(d)
        except Exception as e:  # noqa: BLE001  never in the way of a resume
            print("WARN could not note the lanes that were told to stop: %s" % e, file=sys.stderr)
        try:
            import fleet_mesh as mesh
            mesh.deferrals_skip(os.lstat(path()).st_mtime if d.get("damaged") else mesh._iso_epoch(d["since"]))
        except Exception as e:  # noqa: BLE001  never in the way of a resume
            print("WARN could not leave the pause out of the waiting wakes: %s" % e, file=sys.stderr)
        # Keep excluded lanes' inboxes intact, but don't let an old wake undo --without.
        for name in exclude:
            if os.path.basename(name) == name:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(os.path.join(held_dir(), name + ".json"))
        if d.get("damaged"):
            _aside()
        else:
            os.unlink(path())
    return d


def asleep():
    """Is a fleet sleep open (issue #1077)? A record that can't be read is moved aside: a resume must always work."""
    import fleet_restart
    import fleet_sleep
    try:
        return fleet_sleep.asleep() is not None
    except fleet_restart.Damaged as e:
        print("WARN %s; it is moved aside" % e, file=sys.stderr)
        os.replace(fleet_sleep.record_path(), "%s.damaged-%s" % (fleet_sleep.record_path(), uuid.uuid4().hex[:6]))
        return False


def cmd_resume(a):
    # A restart takes this lock before draining, well before its record exists.
    # Otherwise resume could wake a lane after its handoff but before its stop.
    import fleet_restart
    if not a.dry_run and asleep():
        import fleet_sleep
        return fleet_sleep.main(["wake"])
    with contextlib.nullcontext() if a.dry_run else fleet_restart.only_one():
        return _resume(a)


def _resume(a):
    if os.path.lexists(record_path()):  # one way back from a restart
        print("a restart record is open (%s): fleet restore brings back what it lists and ends the pause" % record_path())
        sys.stdout.flush()
        argv = [os.path.join(ROOT, "bin", "fleet"), "restore"] + (["--dry-run"] if a.dry_run else [])
        os.execv(argv[0], argv)
    d = read()
    if a.dry_run:
        print("not paused" if d is None else "would end the pause: %s" % describe(d))
        for n in held():
            print("  would point %s at its inbox" % n)
        return 0
    d = lift()
    if d is None:
        print("not paused")
        for ln in flush(resume=True):
            print("  " + ln)
        return 0
    _log("resume", since=d.get("since"))
    print("resumed: %s" % describe(d).replace(PAUSED, "the fleet was paused"))
    sys.stdout.flush()
    for ln in finish():
        print("  " + ln)
    return 0


def wake_line():
    """Issue #1077: the timed wake of this pause failed, or never came. Else None."""
    import fleet_wake_fails
    return fleet_wake_fails.line() if on() else None


def line():
    d = read()
    if d is None:
        return None
    n = len(held())
    look_ = d.get("lastLook") if isinstance(d.get("lastLook"), dict) else None
    rest = len((look_ or {}).get("left") or [])
    tail = "restart record open: fleet restore brings the fleet back" if os.path.lexists(record_path()) else (
        "fleet wake ends it" if d.get("phase") in ASLEEP else "fleet resume ends it")
    return "PAUSED %s (%s): %s%s%s; %s" % (age(d.get("since")), d.get("phase") or "unknown", describe(d),
                                           "; %d still ran at the last look" % rest if rest else "",
                                           "; messages held for %d lane(s)" % n if n else "", tail)


def main(argv):
    if argv[:1] == ["check"] and set(argv[1:]) <= {"--for-message"}:
        why = reason(for_message="--for-message" in argv)
        if why:
            print(why)
        return 1 if why else 0
    if argv == ["wake-line"]:
        ln = wake_line()
        if ln:
            print(ln)
        return 0
    if argv in (["ls-line"], ["tick"]):
        ln = line()
        if ln:
            print(ln)
        elif argv == ["tick"]:
            for x in flush(automatic=True):
                print("resume: " + x)
        return 0
    ap = argparse.ArgumentParser(prog="fleet", add_help=True, description="fleet pause | fleet pause status | fleet resume")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pause", prog="fleet pause", help="start nothing new, wait for running work, say SAFE or NOT SAFE")
    p.add_argument("--wait", type=secs, default=secs(DEFAULT_WAIT), help="how long to wait for running work (default 15m)")
    p.add_argument("--reason", default="")
    p.add_argument("--no-tell", action="store_true", help="no inbox line to the lanes that still work")
    p.add_argument("--json", action="store_true")
    s = sub.add_parser("status", prog="fleet pause status", help="paused or not, and what still runs")
    s.add_argument("--json", action="store_true")
    r = sub.add_parser("resume", prog="fleet resume", help="end the pause")
    r.add_argument("--dry-run", action="store_true")
    if argv[:2] == ["pause", "status"]:
        argv = argv[1:]
    a = ap.parse_args(argv)
    return {"pause": cmd_pause, "status": cmd_status, "resume": cmd_resume}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
