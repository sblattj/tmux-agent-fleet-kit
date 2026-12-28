"""Brings a tool that ROUTE or the human added to the lane that waits for it (issue #1161). INTERFACES.md, "Lean tools", 8.

  fleet_tools_apply.py run LANE [--no-proof]   go on with this lane's add from where it is, under the lane's own lock
  fleet_tools_apply.py tick                    one add, detached (fleet tick, with and without --hooks-only)
  fleet_tools_apply.py closeable LANE          exit 0 when the lane may be closed for it right now; else the reason
  fleet_tools_apply.py goal-back LANE          the goal an add stopped runs again (fleet, while it opens the lane)
  fleet_tools_apply.py wait-pause LANE         the lane is on a `fleet-goal wait`: its goal stops until that is over (issue #1172)
  fleet_tools_apply.py up LANE                 exit 0 when the lane runs (for `fleet restore`)

A CLI reads its tool set when it starts, so the lane is closed and opened again on its own session. `toolsPending` in its
roster row says how far that is, and is written before each step, so a run that is killed is finished by the next one:

  waiting  nothing is closed yet; the add can still be denied
  live     OpenCode 1: it is being given in the running session
  closing  the lane is being parked
  opening  it is being opened with the tool
  back     that failed: it is being opened with the set it had
  telling  a check has looked; the lane, or ROUTE, is being told, and then `toolsPending` goes

A run goes by what it sees, not by the step alone: a lane that still runs was not closed, so it is asked again whether it
may be. `live` is for a tool that only a permission holds back, and never happens on a normal install: the deny-all rule of the
kit's own fleet-probe agent rules it out (_live_plan).
"""
import fcntl
import glob
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_codex_goal as codex  # noqa: E402
import fleet_launch_tools as launch  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_move as move  # noqa: E402
import fleet_oc_goal_state as goal_state  # noqa: E402
import fleet_opencode_idle as oc  # noqa: E402
import fleet_pane_owner as panes  # noqa: E402
import fleet_pause  # noqa: E402
import fleet_roles  # noqa: E402
import fleet_roster  # noqa: E402
import fleet_tmux_restart_hold as restart_hold  # noqa: E402
import fleet_tools  # noqa: E402
import fleet_tools_ask as asks  # noqa: E402
import fleet_tools_other_clis as other_clis  # noqa: E402

MARK = asks.MARK
_mark = asks._record
TRIES = 3
LEFT_OUT = "its last start left it out"
HTTP_WAIT = 20  # seconds an OpenCode server gets to connect its MCP servers after a start
TYPED = "toolsTyped"  # {pane, text}: the command being typed into Codex's box, noted before the first key and gone when none of it is left there
HALTED = "toolsHalt"  # the row's note that an add, or the lane's own wait (then it has `wait`), stopped its goal: it stays until the goal runs again
HALT_WAIT = 180  # seconds a stopped lane's open turn gets to end
BACK_WAIT, BACK_TRIES = 15, 5  # seconds for a goal to stop or to run again; how often its start is tried before ROUTE is told


class Wait(Exception):
    """Nothing can be done now, and why. It uses up no try."""


def _die(point):
    """Tests: a run that is killed at this point."""
    if os.environ.get("FLEET_TOOLS_APPLY_DIE") == point:
        os.kill(os.getpid(), signal.SIGKILL)


def new_mark(names, ids, why, by, now, lane_id=None, yes=None):
    """now: the words ROUTE said --now for. yes: for each name, the words of ROUTE's yes it stands on."""
    return asks._settle({"laneId": lane_id, "id": uuid.uuid4().hex[:12], "step": "waiting", "names": list(names), "ids": list(ids), "why": why, "by": by,
            "yes": yes or {}, "nowFor": list(now or []), "tries": 0, "at": launch._now()})


# ---- the row -----------------------------------------------------------------------------------------------------

def _row(lane):
    row = asks._load().get(lane)
    return row if isinstance(row, dict) else {}


def _edit(lane, fn):
    """fn(row, tools, mark) under the roster lock, on copies; what it changed is written. -> what fn returns"""
    got = []

    def apply(roster):
        row = roster.get(lane)
        m = _mark(row) if isinstance(row, dict) else None
        if not m:
            raise Wait("the add is gone from its row")
        row, tools, m = dict(row), asks._tools(lane, row), json.loads(json.dumps(m))
        unstarted = asks._unstarted(row)
        got.append(fn(row, tools, m))
        if unstarted:
            tools["out"] = None
        if row.get("tools") is not None:
            row["tools"] = tools
        row[MARK] = m if m.get("step") else None
        roster[lane] = row
        return roster
    fleet_roster.update(apply, launch.state_dir())
    return got[-1]


def _set(lane, **patch):
    return _edit(lane, lambda row, tools, m: m.update(patch))


def _start_of(row):
    return [row.get("at"), row.get("resumedAt")]


def _alive(lane, row):
    if row.get("transport") == "acp":
        return bool(mesh.acp_alive(lane))
    snap = panes.snapshot()
    st = panes.UNKNOWN if snap is None else panes.state(lane, row.get("pane"), snap, no_dead=True, entry=row)
    if st == panes.UNKNOWN:
        raise Wait("can't tell whether its pane is still its own")
    return row.get("status", "live") == "live" and st in (panes.OWN, panes.PANELESS)


# ---- may it be closed --------------------------------------------------------------------------------------------

def _facts(lane):
    p = subprocess.run([os.path.join(ROOT, "bin", "fleet-lifecycle"), "all-facts", "--names", lane], capture_output=True,
                       text=True, timeout=60, stdin=subprocess.DEVNULL)
    try:
        return json.loads(p.stdout)[0]
    except (ValueError, IndexError):
        raise Wait("its state can't be read: %s" % (p.stderr.strip()[-200:] or "no answer")) from None


def _rows(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def _claude_turn(r):
    """Does this transcript row begin a turn, or hand a running one something new? A compaction does neither."""
    if r.get("isSidechain") or r.get("isCompactSummary"):
        return False
    att = r.get("attachment")
    if isinstance(att, dict):
        return att.get("type") == "queued_command"
    if r.get("type") != "user":
        return False
    c = (r.get("message") or {}).get("content") if isinstance(r.get("message"), dict) else None
    if isinstance(c, list):
        return not (c and all(isinstance(x, dict) and x.get("type") == "tool_result" for x in c))
    return not (isinstance(c, str) and c.lstrip().startswith(
        ("<command-name>/compact", "<local-command-caveat>", "<local-command-stdout>Compacted")))


def _codex_input(rows):
    """(time, did Codex's own goal do it) of each turn and each text that went into the session. Codex marks its own ones; the
    words are no mark, since anybody can paste them. What has no mark, and a turn that was broken off, is somebody else's."""
    for r in rows:
        p = r.get("payload")
        kind = p.get("type") if isinstance(p, dict) else None
        if kind in ("task_started", "turn_started"):
            yield r.get("timestamp"), (p.get("turn_attribution") or {}).get("turn_trigger") == "goal"
        elif kind == "message" and p.get("role") == "user":
            by = [x["provenance"] for x in (p.get("internal_chat_message_metadata_passthrough") or {}).get("content_item_metadata") or []]
            yield r.get("timestamp"), (r.get("metadata") or {}).get("client_authored") is False and bool(by) and all(
                b.get("type") in ("harness", "agents_md") and not b.get("hook") for b in by)
        elif kind == "turn_aborted":
            yield r.get("timestamp"), False


def _codex_left(row, home, since):
    """What the lane's own turns since its wait left running, or None. Its word that it waits is older than they are."""
    sid, began = row["session_id"], mesh._iso_epoch(row.get("resumedAt") or row.get("at")) or 0
    for f in glob.glob(os.path.join(glob.escape(home), "sessions", "**", "rollout-*.jsonl"), recursive=True):
        rows = _rows(f) if os.path.getmtime(f) >= began else iter(())
        meta = next(rows, {}).get("payload") or {}
        if meta.get("session_id") == sid and meta.get("id") != sid:
            marks = [r for r in rows if (r.get("payload") or {}).get("type") in ("task_started", "task_complete", "turn_aborted")]
            if marks and marks[-1]["payload"]["type"] == "task_started" and mesh._iso_epoch(marks[-1].get("timestamp")) >= began:
                return "a helper of it still runs"
    now, ps = time.time(), subprocess.run(["ps", "-axo", "pid=,ppid=,etime="], capture_output=True, text=True, timeout=10).stdout
    kids, age = {}, {}
    for pid, up, t in (x.split() for x in ps.splitlines() if len(x.split()) == 3):
        kids.setdefault(up, []).append(pid)
        age[pid] = sum(int(n) * k for n, k in zip(reversed(re.split("[-:]", t)), (1, 60, 3600, 86400)))
    todo = [str(row.get("pid"))]
    if todo[0] not in age:
        return "whether a command of it still runs can't be told"
    for pid in todo:
        todo += kids.get(pid, [])
        if pid != todo[0] and now - age[pid] > since + 1:
            return "a command from after its wait began still runs in it"
    return None


def _opencode_input(got, row):
    """The same for OpenCode: its goal plugin marks its texts. The first turn in which this add stopped the goal (_halt) is own too."""
    halt = row.get(HALTED)
    for m in got:
        if m["info"]["role"] != "user":
            continue
        t, parts, own = m["info"]["time"]["created"] / 1000, m.get("parts") or [], False
        if len(parts) == 1 and parts[0].get("synthetic") is True:
            kind = ((parts[0].get("metadata") or {}).get("opencode-goal-plugin") or {}).get("kind")
            own = kind == "continuation"
            if kind == "command" and halt and t >= halt["at"] and "\nGoal paused: " in parts[0]["text"]:
                own, halt = True, None
        yield t, own


def newer_turn(row, at, over=True):
    """Why the lane's wait no longer speaks for it, or None: something began a turn since. What can't be read is a reason."""
    since, cli, sid = mesh._iso_epoch(at), row.get("cli") or "claude", row.get("session_id")
    if since is None or not sid:
        return "when its wait began can't be read"
    try:
        if cli == "claude":
            path = mesh._claude_transcript(sid)
            if not path:
                return "its transcript can't be found"
            came = [(r.get("timestamp"), False) for r in _rows(path) if _claude_turn(r)]
        elif cli == "codex":
            home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
            files = glob.glob(os.path.join(glob.escape(home), "sessions", "**", "rollout-*%s.jsonl" % glob.escape(sid)), recursive=True)
            if not files:
                return "its transcript can't be found"
            came = [x for f in files for x in _codex_input(_rows(f))]
        elif cli == "opencode" and row.get("opencodeApi") != "v2":
            got = oc._ask(row.get("port"), "/session/%s/message" % sid, time.monotonic() + 10)
            came = list(_opencode_input(got, row))
        else:
            return "%s doesn't show whether it has worked since its wait began" % cli
        came = [(t if isinstance(t, (int, float)) else mesh._iso_epoch(t), own) for t, own in came]
        if any(t is None or (t >= since and not own) for t, own in came):
            return "it has had a new turn since its wait began"
        # what is left is its own goal's: nobody wrote to it, but such a turn can have begun something after its word that it waits
        # (in one that isn't over, a command says nothing)
        return _codex_left(row, home, since) if cli == "codex" and over and any(t >= since for t, _ in came) else None
    except (OSError, oc.ServerError, KeyError, TypeError, AttributeError, ValueError, subprocess.TimeoutExpired) as e:
        return "its transcript can't be read (%s)" % type(e).__name__


def agreed(lane, row, m, facts, up=True):
    """None when the lane waits for this add, by its own `fleet-goal wait` that still holds; else why not. One that isn't
    running (up) has nothing to lose, so its wait is enough: an OpenCode lane's turns can only be asked of its own server."""
    if asks._is_probe(row):  # it has no goal and no command of its own to wait with: its ask is its wait, once its turn is over
        return None if m["ids"] else "it didn't ask for this"
    w = mesh.read_goal_wait(lane) if facts.get("goalWait") else None
    if not isinstance(w, dict):
        return "it isn't on a wait"
    try:
        with open(w["goal"], encoding="utf-8") as f:
            calls = json.load(f).get("openCalls") or []
        held = [c for c in calls if (w.get("holds") or {}).get(c.get("id")) == "ROUTE" and c.get("status") == "open"]
        said = " ".join(str(c.get("question") or "") for c in held)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "what it waits for can't be read in its goal file"
    words = re.findall(r"[A-Za-z0-9]+", said)
    if not (set(words) & set(m["ids"]) or re.search(r"\btools reopen\b", said)):
        return "it waits for something else"
    return newer_turn(row, w.get("at"), facts.get("turn") != "open") if up else None


def closeable(lane, row, m):
    """(None, may its background commands end) or (why not now, None). An open turn always holds it, also with --now."""
    why, force = _closeable(lane, row, m, _facts(lane))
    if why is None:  # all of that took a moment, in which a turn, a command or a pause can have begun
        why, force = _closeable(lane, row, m, _facts(lane), again=force is False)
        why = why or _paused()
    return (why, None) if why else (None, force)


def _busy(lane, row, f):
    if f.get("turn") != "idle":
        return {"open": "it is in a turn", "dialog": "a dialog is open in it"}.get(f.get("turn"), "can't tell whether it is in a turn")
    if f.get("unreadYoung"):
        return "it has a message it hasn't read yet"
    if row.get("transport") != "acp":
        idle, why = mesh.restart_idle(row.get("pane"), lane, touch=False)
        if not idle:
            return why or "it is busy"
    return None


def _closeable(lane, row, m, f, again=False):
    why = _busy(lane, row, f)
    if why:
        return why, None
    why = agreed(lane, row, m, f)
    if why is None or m.get("now"):
        return None, True
    cli = row.get("cli") or "claude"
    if cli != "claude":
        return "%s, and %s doesn't show whether a background command runs: fleet tools add %s %s --now closes it once its turn " \
            "is over" % (why, cli, lane, ",".join(m["names"])), None
    if f.get("shell") or f.get("bgShell"):
        return "%s, and it has a background command running" % why, None
    if f.get("sides"):
        return "%s, and it has a side run" % why, None
    if again:
        return None, False
    p = subprocess.run([sys.executable, os.path.join(HERE, "fleet_pr_loop.py"), "lane-state", lane], capture_output=True, text=True, timeout=60)
    if p.stdout.strip() and not f.get("goalWait"):
        return "its PR waits on us", None
    return None, False


# ---- a goal that begins its next turn by itself --------------------------------------------------------------------
# OpenCode's goal plugin does so a second or two after each turn, Codex at once, also for a lane that waits, so such a lane is
# hardly ever between two turns (issues #1171, #1175). An add that the lane waits for stops the goal once, by the CLI's own
# command, and whatever comes of the add, the goal runs again afterwards.

def _goal(lane, row):
    """(state, id) of the lane's goal: active, stopped, met as its CLI calls it, gone, or unread when nobody can tell."""
    if row.get("cli") == "codex":
        got = codex.goal_row(lane, row.get("session_id"), ("unread", None))
        return ("stopped" if got[0] == "paused" else got[0], got[-1]) if got else ("gone", None)
    try:
        with open(goal_state.state_file(row.get("dir"), row.get("session_id")), encoding="utf-8") as f:
            mine = [g.get("goalId") for g in json.load(f)["goals"] if g.get("sessionID") == row.get("session_id")]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "unread", None
    return (goal_state.file_state(row.get("dir"), row.get("session_id")) or "unread", mine[0]) if mine else ("gone", None)


def _ours(lane, row):
    now = _row(lane)
    return now.get("pane") == row.get("pane") and now.get("session_id") == row.get("session_id") and _alive(lane, now)


def _typed(lane, what):
    def edit(roster):
        if lane in roster:
            roster[lane].pop(TYPED, None)
            roster[lane].update({TYPED: what} if what else {})
        return roster
    fleet_roster.update(edit, launch.state_dir())


def _untype(lane, row):
    """A command of ours that a failed try left in Codex's box is taken out: it would hold up the next one, and the lane's own messages.
    Until then the note about the goal stays as well, since a person's Enter can still send it."""
    left = row.get(TYPED)
    if not left:
        return

    def edit(roster):
        now = roster.get(lane, {})
        halt = dict(now.get(HALTED) or {})
        now.pop(TYPED, None)
        if halt.pop("unsent", None):
            if got == "cleared":  # it never went out
                halt = None
            elif got == "moved":  # it has another box by now: what its goal is, is settled
                halt["stopped"] = True
            now.update({HALTED: halt} if halt else {})
            if not halt:
                now.pop(HALTED)
        return roster
    try:
        got = "moved" if left["pane"] != row.get("pane") else codex.take_out(left["pane"], left["text"], lambda: _ours(lane, row))
        if got:
            fleet_roster.update(edit, launch.state_dir())
    except Exception as e:  # noqa: BLE001  the note stays, and the next run looks again
        mesh.log("tools-apply %s: its box could not be cleared: %s: %s" % (lane, type(e).__name__, e))


def _type(lane, row, word, look, out):
    """/goal WORD into Codex's own input box, also while a turn is open, and only when nobody typed there."""
    began = []

    def typing():
        look()
        _typed(lane, {"pane": row.get("pane"), "text": "/goal " + word})
        began.append(1)
    for again in (True, False):
        try:
            codex._submit(row.get("pane"), "/goal " + word, 30, lambda: _ours(lane, row), typing, running=True, entering=lambda: out.append(1))
            return _typed(lane, None)
        except (RuntimeError, OSError, Wait) as e:
            if not again or codex.CLEARED_OWN not in str(e):  # as in set_goal: a session that just started can drop an Enter
                mesh.log("tools-apply %s: /goal %s: %s" % (lane, word, e))
                cleared = codex.CLEARED_PART in str(e)
                left = "" if cleared else codex.own_text(row.get("pane"), "/goal " + word) if began else None
                if left == "" and not cleared:  # it was typed, and somebody else's key took it from there
                    out.append(1)
                return None if left is None else _typed(lane, left and {"pane": row.get("pane"), "text": left})


def _goal_command(lane, row, word, until, look, out):
    """/goal WORD, and up to BACK_WAIT for the state it should bring. look() comes right before it, and raises to send nothing.
    `out` stays empty when nothing went out; any doubt fills it. No error leaves here: whoever asked has a note to take back or a try to count."""
    known = threading.Event()

    def send():  # OpenCode's answer comes only when a turn is over: nobody waits for it, only for the connection
        try:
            oc._ask(row.get("port"), "/session/%s/command" % row.get("session_id"), time.monotonic() + 60, body={"command": "goal", "arguments": word},
                    connected=lambda: (out.append(1), known.set()))
        except Exception as e:  # noqa: BLE001
            mesh.log("tools-apply %s: /goal %s: %s: %s" % (lane, word, type(e).__name__, e))
        finally:
            known.set()
    try:
        if row.get("cli") == "codex":
            _type(lane, row, "pause" if word == "halt" else word, look, out)
        else:
            look()
            threading.Thread(target=send, daemon=True).start()
            if not known.wait(BACK_WAIT):
                out.append(1)
        if not out:
            return False
        end = time.monotonic() + BACK_WAIT
        while _goal(lane, row)[0] != until and time.monotonic() < end:
            time.sleep(0.1)
        return _goal(lane, row)[0] == until
    except Exception as e:  # noqa: BLE001
        mesh.log("tools-apply %s: /goal %s: %s: %s" % (lane, word, type(e).__name__, e))
        return False


def _may_halt(lane, row, m):
    if row.get("cli") not in ("opencode", "codex") or row.get("opencodeApi") == "v2" or row.get("transport") == "acp" or asks._is_probe(row) or m.get("halted") or row.get(HALTED):
        return False  # a note that is there first: its goal is being stopped, or started again
    f = _facts(lane)
    return f.get("turn") == "open" and not f.get("unreadYoung") and _goal(lane, row)[0] == "active" and agreed(lane, row, m, f) is None


def _halt(lane, m):
    """Stop the lane's goal, once for each add, and wait for its open turn to end. -> what closeable says then"""
    seen, out, theirs = _goal(lane, _row(lane)), [], []

    def look():
        why = agreed(lane, _row(lane), m, _facts(lane))
        if why or theirs or seen[0] != "active" or _goal(lane, _row(lane)) != seen:
            theirs.append(1)
            raise RuntimeError(why or "its goal isn't the one that ran a moment ago")

    def note(row, tools, m):
        if "wait" in (row.get(HALTED) or {}):  # its wait is stopping the goal at this moment
            return theirs.append(1)
        m["halted"], row[HALTED] = True, {"id": m["id"], "at": time.time(), "goal": seen[1]}  # first: a run that is killed now leaves the goal to the next
    _edit(lane, note)
    _die("halt")
    done, why = _goal_command(lane, _row(lane), "halt", "stopped", look, out), "its goal could not be stopped"
    if not out:  # nothing was stopped, and the add waits as before. When somebody else was there first that was no try
        def undo(row, tools, m):
            m["stops"] = (m.get("stops") or 0) + (not theirs)
            m["halted"] = "unsent" if m["stops"] >= BACK_TRIES else None
            if (row.get(HALTED) or {}).get("id") != m["id"]:
                return
            if row.get(TYPED):  # still in the box: a person's Enter would send it
                row[HALTED] = dict(row[HALTED], unsent=True)
            else:
                row.pop(HALTED)
        _edit(lane, undo)
        return closeable(lane, _row(lane), m)[0] or why, None
    if done:
        _note(lane, stopped=True)
    _die("halted")
    end = time.monotonic() + float(os.environ.get("FLEET_TOOLS_HALT_WAIT") or HALT_WAIT)
    while done and time.monotonic() < end:
        try:
            why, force = closeable(lane, _row(lane), m)
            if why is None or agreed(lane, _row(lane), m, _facts(lane)):  # free, or something came in between: as it was before
                return why, force
        except Exception as e:  # noqa: BLE001  the one stop is used up, so ROUTE has to hear of it
            mesh.log("tools-apply %s: after its goal was stopped: %s: %s" % (lane, type(e).__name__, e))
            return "it could not be looked at: %s" % e, None
        time.sleep(0.5)
    return why, None


def _tell_halted(lane, m, why):
    """ROUTE hears once for each add that its one stop of the goal didn't get the lane closed, or that no stop could be sent."""
    halted = _mark(_row(lane)).get("halted")
    text = {True: "Its goal was stopped once to close it, and that didn't come about: %s. The goal goes on, and its next start brings it" % why,
            "unsent": "The kit couldn't stop its goal to close it (%d tries, nothing was sent). The goal goes on, and the tool comes at the lane's "
                      "next start" % BACK_TRIES}.get(halted)
    if text and _deliver("fleet", mesh.orch_name(), "%s waits for %s. %s: fleet tools %s" % (lane, asks._s(m["names"]), text, lane),
                         "tools-halt-%s" % m["id"], wake_existing=True)[0]:
        _set(lane, halted="told")


def _note(lane, only=None, **patch):
    """Changes the note about the lane's goal, or takes it away. only: this note, not one that was written since, or, by its id, also when the lane has begun another wait since."""
    def edit(roster):
        row = roster.get(lane, {})
        now, was = row.get(HALTED) or {}, only if isinstance(only, dict) else {}
        if only and (now.get("id") != was.get("id", only) or was and now.get("wait") != was.get("wait")):
            return roster
        if not patch:
            for key in (HALTED, TYPED):
                row.pop(key, None)
        elif row.get(HALTED):
            row[HALTED].update(patch)
        return roster
    fleet_roster.update(edit, launch.state_dir())


def goal_back(lane, up=False):
    """The goal that an add stopped runs again; one that is met, gone or not that one by now stays so. The note goes when that is
    seen, or when ROUTE has heard that nobody can tell or that it can't be started. A stop that nobody saw land can still come."""
    _untype(lane, _row(lane))
    row = _row(lane)
    halt = row.get(HALTED)
    try:
        if not halt or not (up or _alive(lane, row)):  # one that is down gets it back with its start
            return
    except Wait:
        return
    waits = "wait" in halt
    if waits and halt.get("sid") != row.get("session_id"):  # started afresh, or on another CLI: the goal it has now isn't that one
        return _note(lane, halt)
    if _waits_on(lane, row):
        return
    end = time.monotonic() + 3
    while (seen := _goal(lane, row))[0] == "unread" and time.monotonic() < end:  # its file is being written
        time.sleep(0.2)
    if not up and _paused():  # a started goal takes turns in the paused fleet; the note stays, and tick starts it after the resume
        return
    tries = halt.get("tries") or 0

    def look():
        if _goal(lane, row) != seen:
            raise RuntimeError("its goal isn't the one that was stopped a moment ago")
    other = len({halt.get("goal"), seen[1], None}) > 2  # an id that can't be read says nothing
    if seen[0] == "unread" or row.get(TYPED) and halt.get("unsent") or not other and (seen[0] == "active" and not halt.get("stopped") or seen[0] == "stopped" and not (
            tries < BACK_TRIES and _goal_command(lane, row, "resume", "active", look, []))):
        _note(lane, halt, tries=tries + 1)
        mesh.log("tools-apply %s: its goal is %s after a stop (%d)" % (lane, seen[0], tries + 1))
        loose = row.get(TYPED) and halt.get("unsent")  # still in the box
        if waits and (tries + 1 < BACK_TRIES or seen[0] != "active" and not loose):
            return _tell_stuck(lane, row) if tries + 1 >= BACK_TRIES else None
        if tries + 1 < BACK_TRIES or not _deliver("fleet", mesh.orch_name(), "The kit set out to stop the goal of %s %s, and couldn't start it again or see it run. "
                                                  "It may be stopped: /goal resume in its pane starts it" % (lane, "while it waited" if waits else "to bring it a tool"),
                                                  "tools-goal-%s" % halt["id"], wake_existing=True)[0]:
            return
    _note(lane, halt)


# ---- a goal that has nothing to do while its lane waits ------------------------------------------------------------
# The same two CLIs begin a turn after each turn also when `fleet-goal wait` said that only an answer can help (issue #1172). So an
# accepted wait stops the goal, with the same note and `wait`: the marker's time. Whatever ends the wait starts it again: a message
# that answers it (fleet_mesh.goal_rearm), else fleet tick, which sees that the wait no longer stands.

def _waits_on(lane, row):
    """True while the wait that the note stopped the goal for still stands, and the goal with it."""
    halt, w = row.get(HALTED) or {}, mesh.read_goal_wait(lane)
    try:
        return (bool(halt.get("wait")) and halt.get("sid") == row.get("session_id") and not halt.get("over") and w["at"] == halt["wait"]
                and os.path.getmtime(w["goal"]) <= float(w["goalMtime"]) + 1 and not (halt.get("stopped") and _goal(lane, row)[0] == "active"))
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _stuck(lane, row):
    return "The goal of %s was stopped while it waited, and it could not be started again. It does nothing by itself now: %s %s starts it" % (
        lane, "fleet goal-rearm" if row.get("status", "live") == "live" else "fleet reopen", lane)


def _tell_stuck(lane, row):
    """ROUTE hears it once, and tick says it until the goal runs."""
    halt = row[HALTED]
    if not halt.get("told") and _deliver("fleet", mesh.orch_name(), _stuck(lane, row), "wait-goal-%s-%s" % (halt["id"], halt["wait"]), wake_existing=True)[0]:
        _note(lane, halt, told=True)


def wait_pause(lane):
    """From `fleet-goal wait`, inside the lane's own turn: the note first, then a process of its own stops the goal."""
    w, row, new = mesh.read_goal_wait(lane), _row(lane), {}
    if not w or row.get("cli") not in ("opencode", "codex") or row.get("opencodeApi") == "v2" or row.get("transport") == "acp" or asks._is_probe(row):
        return

    def edit(roster):
        row = roster[lane]
        old, sid = row.get(HALTED) or {}, row.get("session_id")
        state, goal = _goal(lane, row)  # after the note: a stop that is on its way writes it when the goal has stopped
        if old and "wait" not in old:  # an add has stopped it, and starts it again
            return roster
        mine = old.get("goal") == goal and old.get("sid") == sid
        if state == "gone" and row.get("cli") == "codex" and row.get("mode") == "goal":  # a person cleared it: no answer sets it again
            goal = ""
        elif not (state == "active" or state == "stopped" and mine):  # stopped by a person, met or can't be read: not ours
            return roster
        new.update({"id": uuid.uuid4().hex[:12], "at": time.time()})
        if mine and not old.get("over") and not (old.get("stopped") and state == "active"):  # it waits again: a stop that is on its way is this one's too
            new.update({k: old[k] for k in ("id", "at", "sent", "stopped", "unsent") if k in old})
        new.update({"goal": goal, "sid": sid, "wait": w.get("at")}, **({"stopped": True} if state == "stopped" else {}))
        row[HALTED] = new
        return roster
    fleet_roster.update(edit, launch.state_dir())
    if new.get("goal") != "" and new and not new.get("stopped"):
        spawn(lane, "wait-stop", new["id"])


def wait_stop(lane, note):
    """Stops the goal, unless its wait is over by now. The lock is that of the re-arm: only one of the two is at the goal."""
    out, end = [], time.monotonic() + 90  # longer than another stop holds it

    def look():
        row = _row(lane)
        if (row.get(HALTED) or {}).get("id") != note or not _waits_on(lane, row) or mesh.read_owed(lane) or _goal(lane, row) != ("active", halt.get("goal")):
            raise RuntimeError("its wait is over, or its goal isn't the one that ran a moment ago")
    with open(os.path.join(launch.state_dir(), "goal-wait", ".%s.lock" % lane), "w") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:  # a re-arm that takes its time: the wait is over
                    return
                time.sleep(0.2)
        if (_row(lane).get(HALTED) or {}).get("unsent"):  # an earlier stop is still in the box: it goes, and the note stays for this one
            _note(lane, note, unsent=None, sent=True)
        _untype(lane, _row(lane))
        halt = _row(lane).get(HALTED) or {}
        if halt.get("id") != note or halt.get("stopped"):  # an earlier stop, for the wait before this one, did it
            return
        done = _goal_command(lane, _row(lane), "halt", "stopped", look, out)
        if done or out:
            _note(lane, note, **{"stopped" if done else "sent": True})
        elif _row(lane).get(TYPED):  # still in the box: a person's Enter would send it, so the note stays, and tick takes it out
            _note(lane, note, unsent=True)
        elif not halt.get("sent"):  # one that went out can still have landed
            _note(lane, halt)
    if mesh.read_owed(lane):  # the answer came meanwhile, and its re-arm found the lock taken
        mesh._spawn_rearm(lane, "answered while its goal was being stopped", "--recorded")


def after_wait(lane, spend, manual=False):
    """The wait of a Codex or OpenCode lane is over: start the goal that it stopped. spend: the re-arm's last look, which raises to
    do nothing. -> what came of it, or None when no goal of the lane is stopped, or by hand: then the re-arm goes on as ever"""
    row = _row(lane)
    halt, (state, which) = row.get(HALTED) or {}, _goal(lane, row)
    if "wait" in halt and halt.get("sid") != row.get("session_id"):
        halt = {}
    if "wait" in halt:
        if manual and state == "gone" or state not in ("gone", "stopped", "active", "unread") and which == halt.get("goal"):
            return None
        _note(lane, halt, over=True, tries=0, told=None)
        spend()
        goal_back(lane)
        if (_row(lane).get(HALTED) or {}).get("id") == halt["id"]:
            return "failed: its goal is stopped or can't be read; fleet tick tries again"
        state = _goal(lane, row)[0]
        return "re-armed: its goal is active" if state == "active" else "skipped: %s" % (
            "a person cleared its goal; fleet goal-rearm %s sets it again" % lane if state == "gone" else "its goal is %s" % state)
    was = None if manual else (mesh.read_goal_wait(lane) or {}).get("codexGoal")  # [session, id], from `fleet-goal wait`
    changed = was and state not in ("stopped", "unread") and was[0] == row.get("session_id") and was[1] != which
    if not changed and (state != "stopped" or manual):
        return None
    spend()
    if changed:  # the re-arm would set the old goal again
        return "skipped: %s" % ("its goal is active" if state == "active" else "a person cleared or changed its goal; fleet goal-rearm %s sets it again" % lane)
    return "skipped: %s" % ("the add that stopped its goal starts it again" if halt else "a person stopped its goal; /goal resume in its pane starts it")


# ---- is the tool there -------------------------------------------------------------------------------------------

def _script(lane):
    try:
        with open(os.path.join(launch.state_dir(), "launch", lane + ".sh"), encoding="utf-8") as f:
            return f.read().replace("\\", "")
    except OSError:
        return None


def _server(name):
    return fleet_tools.BROWSER if name == "browser" else name[4:] if name.startswith("mcp:") else None


def _probe_held(lane, row, name):
    """The same for a probe, whose start lists what it has."""
    cli, body = row.get("cli") or "claude", _script(lane)
    if body is None:
        return "its launch script can't be read"
    if cli == "opencode":
        if "OPENCODE_ENABLE_EXA=1" not in body:
            return "it was started without OpenCode's web search"
        try:
            tools = oc._ask(row.get("port"), "/config", time.monotonic() + HTTP_WAIT)["agent"]["fleet-probe"]["tools"]
            return None if all(tools.get(t) is True for t in fleet_tools.PROBE_EXTRAS.get(name, {}).get(cli, ())) else "its server doesn't list it"
        except (oc.ServerError, AttributeError, OSError, ValueError, KeyError, TypeError):
            return "its server doesn't answer"
    if row.get("transport") == "acp":
        return None  # its row's `out` says it, from the same start
    if name == "advisor":
        try:
            with open(os.path.join(launch.state_dir(), "launch", lane + ".settings.json"), encoding="utf-8") as f:
                off = (json.load(f).get("env") or {}).get(fleet_tools.NO_ADVISOR)
        except (OSError, ValueError, AttributeError):
            return "its settings can't be read"
        return "it was started with the advisor switched off" if off else None
    has = {t for part in re.findall(r"--tools[= ]([^\s'\"]+)", body) for t in part.split(",")}
    lacks = [t for t in fleet_tools.PROBE_EXTRAS.get(name, {}).get(cli, ()) if t not in has]
    return "it was started without %s" % ", ".join(lacks) if lacks else None


def _held(lane, row, name):
    """Why the running session doesn't have it, by what it was started with (OpenCode 1: by what its server says); or None."""
    if asks._is_probe(row):
        return _probe_held(lane, row, name)
    cli, server = row.get("cli") or "claude", _server(name)
    if cli == "opencode" and row.get("opencodeApi") != "v2":
        return _opencode_lacks(row, name)
    body = _script(lane)
    if body is None:
        return "its launch script can't be read"
    if cli == "claude":
        deny = [x for part in re.findall(r"--disallowed-tools=([^\s'\"]+)", body) for x in part.split(",")]
        if server:
            own = "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", server)
            return "it was started with %s switched off" % server if any(d == own or d.startswith(own + "__") for d in deny) else None
        off = [t for t in fleet_tools.CLAUDE.get(name, ()) if t in deny]
        return "it was started without %s" % ", ".join(off) if off else None
    if cli == "codex" and server and re.search(r"mcp_servers\.[\"']*%s[\"']*\.enabled=false" % re.escape(server), body):
        return "it was started with %s switched off" % server
    return None


# ---- OpenCode 1, in the running session ----------------------------------------------------------------------------

def _patterns(name):
    server = _server(name)
    return [fleet_tools.opencode_prefix(server) + "*"] if server else list(fleet_tools.OPENCODE.get(name, ()))


def _role_rules():
    """The permissions the worker's role file sets. No add may ever send an allow for one: the session's rule would win."""
    with open(os.path.join(ROOT, "roles", "worker.opencode.json"), encoding="utf-8") as f:
        return set(json.load(f)["permission"])


def _denied(rules, pattern):
    rule = rules.get(pattern) if isinstance(rules, dict) else None
    return rule == "deny" or isinstance(rule, dict) and rule.get("*") == "deny"


def _session_rules(row, end):
    got = oc._ask(row.get("port"), "/session/%s" % row.get("session_id"), end)
    rules = got.get("permission") if isinstance(got, dict) else None
    return [r for r in rules if isinstance(r, dict)] if isinstance(rules, list) else []


def _allowed(rules, pattern):
    last = [r for r in rules if r.get("permission") == pattern and r.get("pattern") == "*"]
    return bool(last) and last[-1].get("action") == "allow"


def _opencode_lacks(row, name):
    end = time.monotonic() + HTTP_WAIT
    server, wanted, last = _server(name), _patterns(name), "its server doesn't answer"
    while True:
        try:
            config, mine = oc._ask(row.get("port"), "/config", end), _session_rules(row, end)
            shut = [p for p in wanted if _denied(config.get("permission"), p) and not _allowed(mine, p)]
            if shut:
                return "its server still denies %s" % ", ".join(shut)
            if not server:
                return None
            state = oc._ask(row.get("port"), "/mcp", end).get(server)
            state = state.get("status") if isinstance(state, dict) else "missing"
            if state == "connected":
                return None
            last = "OpenCode says %s is %s" % (server, state)
            if state in ("disabled", "failed", "needs_auth", "needs_client_registration"):
                return last
        except oc.ServerError as e:
            last = str(e)
        except AttributeError:
            last = "its server gave an unexpected answer"
        if time.monotonic() + 1 > end:
            return last
        time.sleep(0.5)


def _overlap(a, b):
    """Could one tool match both patterns? By what stands before the first wildcard, so rather yes than no."""
    if not re.search(r"[*?]", a + b):
        return a == b
    a, b = (re.split(r"[*?]", x)[0] for x in (a, b))
    return a.startswith(b) or b.startswith(a)


def _spelled(pattern):
    """How the kit's own launch writes a deny for this pattern (fleet_tools_other_clis: _denied, opencode_permission)."""
    return {pattern, other_clis._late(pattern), pattern + "*" if pattern.endswith("*") else pattern[:-2] + "?" + pattern[-1]}


def _human_limits(box):
    """The same of the human's own files for this lane, or None when they can't all be told. The server's /config shows the kit's
    rules and the human's as one."""
    b, out = box.b, []
    if b is None or box.unread or b.unread or b.unnamed or b.env.get("OPENCODE_PERMISSION"):
        return None
    for _, _, path in b.src.agents:
        with open(path, encoding="utf-8") as f:
            if re.search(r"^[\"']?(permission|tools)\b", f.read(), re.M):
                return None
    for doc in b.docs + [d for _, d in b.src.managed]:
        out += _limits(doc)
        for k in ("agent", "mode"):
            for a in (doc.get(k) or {}).values():
                out += _limits(a) if isinstance(a, dict) else []
    return out


def _limits(config):
    """The patterns of every rule in this part of a config that isn't a plain allow."""
    rules = config.get("permission")
    rules = rules if isinstance(rules, dict) else {} if rules in (None, "allow") else {"*": rules}
    tools = config.get("tools") if isinstance(config.get("tools"), dict) else {}
    return [p for p, v in rules.items() if v != "allow" and not (isinstance(v, dict) and set(v.values()) == {"allow"})] \
        + [p for p, on in tools.items() if on is False]


def _live_plan(row, names, end, box):
    """(the patterns, the session's rules, the allows to put behind them) when a permission alone holds these tools back;
    None when one of them needs a reopen. An allow here would win over every other rule it matches, so there is none when it
    could match a rule of the role, of the human, of another agent or of a server that is left out."""
    if row.get("cli") != "opencode" or row.get("opencodeApi") == "v2" or row.get("transport") == "acp" or asks._is_probe(row):
        return None
    config, mcp = oc._ask(row.get("port"), "/config", end), None
    wanted = [p for n in names for p in _patterns(n)]
    for n in names:
        server, pats = _server(n), _patterns(n)
        if not pats or not all(_denied(config.get("permission"), p) for p in pats):
            return None
        if server:
            mcp = oc._ask(row.get("port"), "/mcp", end) if mcp is None else mcp
            if not isinstance(mcp.get(server), dict) or mcp[server].get("status") != "connected" \
                    or fleet_tools.opencode_clash(server, [s for s in mcp if s != server]):
                return None
    human = _human_limits(box)
    if human is None:
        return None
    mine, kits, others = _session_rules(row, end), set().union(*map(_spelled, wanted)), human + list(_role_rules())
    for part in [config] + list((config.get("agent") or {}).values()):
        others += [p for p in _limits({"permission": part.get("permission")}) if p not in kits] + _limits({"tools": part.get("tools")})
    others += [str(r.get("permission")) for r in mine if r.get("action") != "allow"]
    if any(_overlap(p, o) for p in wanted for o in others):
        return None
    return wanted, mine, [{"permission": p, "pattern": "*", "action": "allow"} for p in wanted if not _allowed(mine, p)]


def live_can(row, names, box):
    try:
        return _live_plan(row, names, time.monotonic() + 15, box) is not None
    except (oc.ServerError, AttributeError, OSError, ValueError, KeyError):
        return False


def live_add(row, names, box):
    """Give an OpenCode 1 lane these tools in its running session. True when a look afterwards finds them all; False when
    one of them needs a reopen."""
    end = time.monotonic() + 15
    try:
        plan = _live_plan(row, names, end, box)
        if plan is None:
            return False
        wanted, mine, more = plan
        if more:
            oc._ask(row.get("port"), "/session/%s" % row.get("session_id"), end, body={"permission": mine + more}, method="PATCH")
        _die("live-sent")
        mine = _session_rules(row, end)
        return all(_allowed(mine, p) for p in wanted)
    except (oc.ServerError, AttributeError, OSError, ValueError, KeyError):
        return False


# ---- the steps ---------------------------------------------------------------------------------------------------

def _paused():
    return "the fleet is paused" if fleet_pause.on() else restart_hold.reason()


def _gates(lane, row, m):
    """What stops every step, and uses up no try. -> the lane's box"""
    held = _paused()
    if held:
        raise Wait(held)
    if move.pending(lane):
        raise Wait("it is being moved to another CLI")
    try:
        fleet_roles.mcp_deny_strict(asks._role(row))
        return asks.Box(lane, row, m["names"])
    except (fleet_roles.McpDenyError, asks.Refused) as e:
        raise Wait(str(e)) from None


def _call(lane, fd, argv, **env):
    p = subprocess.run(argv, env=dict(move.locked_env(lane, fd), FLEET_ROLE="", FLEET_NAME="", FLEET_STATE=launch.state_dir(), **env),
                       pass_fds=(fd,), stdin=subprocess.DEVNULL, capture_output=True, text=True, start_new_session=True)
    return p.returncode, (p.stdout + p.stderr).strip()


def _last(text):
    lines = [ln for ln in text.splitlines() if ln.startswith(("FAIL", "die"))] or text.splitlines()
    return asks.one_line(lines[-1]) if lines else "no reason given"


def _reopen(lane, fd, no_proof):
    row = _row(lane)
    if row.get("transport") != "acp":  # a start that was cut off before it wrote the row leaves a pane nobody knows
        for pane in move.owned_panes(lane):
            subprocess.run(panes.tmux_argv("kill-pane", "-t", pane), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    argv = [os.environ.get("FLEET_BIN") or os.path.join(ROOT, "bin", "fleet"), "reopen", lane] + (["--no-proof"] if no_proof else [])
    rc, text = _call(lane, fd, argv, FLEET_REOPEN_SAME_SESSION="1", FLEET_REOPEN_NO_SPEND_GUARD="1")
    return rc == 0, _last(text)


def _start_it(lane, fd, no_proof):
    """_reopen, but one that a pause or a broken roles.toml stopped was no try: the step stays, and goes on once that is over."""
    ok, why = _reopen(lane, fd, no_proof)
    if not ok:
        row = _row(lane)
        m = _mark(row)
        try:
            _gates(lane, row, m)
        except Wait:
            _set(lane, tries=max(0, m["tries"] - 1))
            raise
    goal_back(lane)  # before the lane is told: it goes on by its goal
    return ok, why


def _undo(row, tools, names):
    """The names are no longer added: the next start leaves them out again."""
    tools["adds"] = [n for n in tools["adds"] if n not in names]
    if tools["answer"] == launch.UNANSWERED and not asks._is_probe(row):
        gone = [n[len("tool:"):] for n in names if n.startswith("tool:")]
        row["keepTools"] = ",".join(n for n in asks._csv(row.get("keepTools")) if n not in gone)


def _open_again(row, tools, ids):
    for a in tools["asks"]:
        if a["id"] in ids and a["state"] == asks.COMING:
            asks._again(row, a)


def _give_back(lane, box, why, step, names, final=False):
    """These names didn't work: take them out of the row and leave their asks open. Anything else in the mark was never
    tried (it was added after the reopen had begun, or nothing refused it), so it waits for the next one."""
    def edit(row, tools, m):
        gone, more = [[n for n in m["names"] if (n in names) == b] for b in (True, False)]
        _undo(row, tools, gone)
        more_ids = [a["id"] for a in tools["asks"] if a["id"] in m["ids"] and more and not asks._needs(tools, a, gone)
                    and asks._waits(box, row, tools, a["name"])]
        gone_ids = [i for i in m["ids"] if i not in more_ids]
        _open_again(row, tools, gone_ids)
        m.update(step=step, missing=gone, missingIds=gone_ids, names=[], ids=[], failed=why, final=final, tries=0, more=more,
                 moreIds=more_ids, moreWhy=m.get("why") if more else "")
        asks._settle(m)
    _edit(lane, edit)


def _look(lane, box):
    """The check, on a lane that runs since the reopen: which of the names are there. The rest goes back, but for what was
    added after the reopen had begun, which waits for the next one."""
    row = _row(lane)
    m, tools, began = _mark(row), asks._tools(lane, row), _start_of(row)
    bad = {}
    for n in m["names"]:
        why = LEFT_OUT if n in tools["out"] or asks._waits(box, row, tools, n) else _held(lane, row, n)
        if why:
            bad[n] = why
    snap = m.get("snap") or m["names"]
    looked = m["names"]

    def edit(row, tools, m):
        # by the names it has now: one can have been denied, or added, while this looked
        seen, gone = [[n for n in m["names"] if n in looked and (n in bad) == b and (not b or n in snap)] for b in (False, True)]
        more = [n for n in m["names"] if n not in seen and n not in gone]
        ids = {"seen": [], "gone": [], "more": []}
        mine = [a for a in tools["asks"] if a["id"] in m["ids"]]
        waited = [a["id"] for a in mine if asks._waits(box, row, tools, a["name"])]
        _undo(row, tools, gone)
        tools["out"] += [n for n in gone if n not in tools["out"]]
        lost = asks._lost(tools, mine, more)  # `all` also needs what it had before this add
        for a in mine:
            of = [a["id"] in lost, asks._needs(tools, a, more), asks._needs(tools, a, seen)]
            kind = "gone" if of[0] else "more" if of[1] else "seen" if of[2] or a["id"] not in waited \
                else "more" if more and asks._waits(box, row, tools, a["name"]) else "gone"
            ids[kind].append(a["id"])
            if kind == "seen":
                a["state"] = asks.APPROVED
        _open_again(row, tools, ids["gone"])
        gone = list(dict.fromkeys(gone + sum(lost.values(), [])))
        m.update(step="telling", names=seen, ids=ids["seen"], missing=gone, missingIds=ids["gone"], more=more, moreIds=ids["more"], tries=0,
                 moreWhy=m.get("why") if more else "", failed="; ".join(dict.fromkeys(bad.get(n) or LEFT_OUT for n in gone)), seen=began)
        asks._settle(m)
        row["launchPending"] = False
    _edit(lane, edit)


def _look_again(lane, box, up=True):
    """What was seen belongs to a start that is over: look at this one before the lane is told. What it lacks goes back."""
    row = _row(lane)
    m, tools, began = _mark(row), asks._tools(lane, row), _start_of(row)
    bad = {}
    for n in m["names"]:
        why = LEFT_OUT if n in tools["out"] or asks._waits(box, row, tools, n) else \
            _held(lane, row, n) if up or row.get("cli") != "opencode" else None  # no server to ask when it is down
        if why:
            bad[n] = why

    def edit(row, tools, m):
        gone = [n for n in m["names"] if n in bad]
        m["names"] = [n for n in m["names"] if n not in bad]
        tools["out"] += [n for n in gone if n not in tools["out"]]
        more, mine = m.get("more") or [], [a for a in tools["asks"] if a["id"] in m["ids"]]
        m["more"] = more = more + [n for n in gone if n not in more and more and box.covers(more, n)]  # a wider name added since brings it
        lost = asks._lost(tools, mine, more)
        again = [a for a in mine if a["id"] not in lost and asks._needs(tools, a, [n for n in gone if n in more])]
        for a in again:  # ROUTE said yes to it once more since: the next reopen brings it, so it didn't fail
            a["state"] = asks.COMING
        m["ids"] = [i for i in m["ids"] if i not in [a["id"] for a in again]]
        m["moreIds"] = list(dict.fromkeys((m.get("moreIds") or []) + [a["id"] for a in again]))
        gone = [n for n in gone if n not in more]
        _undo(row, tools, gone)
        ids = [i for i in m["ids"] if i in lost or gone and not m["names"]]
        gone = list(dict.fromkeys(gone + sum(lost.values(), [])))
        for a in tools["asks"]:
            if a["id"] in ids:
                a["state"] = asks.COMING
        _open_again(row, tools, ids)
        m.update(ids=[i for i in m["ids"] if i not in ids], missing=(m.get("missing") or []) + gone, missingIds=(m.get("missingIds") or []) + ids,
                 failed="; ".join(dict.fromkeys([x for x in [m.get("failed")] if x] + [bad.get(n) or LEFT_OUT for n in gone])), seen=began, live=False,
                 looks=(m.get("looks") or 0) + bool(gone))  # said once more, though the first text was sent already
    _edit(lane, edit)


def _deliver(sender, to, text, key, **more):
    try:
        said = mesh.deliver(sender, to, text, message_key=key, **more)
    except Exception as e:  # noqa: BLE001  the step stays, and the next run tells it
        return False, "%s: %s" % (type(e).__name__, e)
    return re.match(r"(reopened \S+; )?(delivered|queued)", said) is not None and "reopen FAILED" not in said, said


def _tell_desks(lane, m, text, kind=""):
    # a probe's ask is ROUTE's alone: it ends by itself (lib/fleet_tools_watch.py)
    for to in [mesh.orch_name()] + ([mesh.desk_name()] if m.get("final") and not asks._is_probe(_row(lane)) else []):
        ok, said = _deliver("fleet", to, text, "tools-add-%s-%s%s" % (m["id"], to, kind and "-" + kind), wake_existing=True)
        if not ok:
            raise Wait("%s could not be told yet: %s" % (to, said))


def _tell(lane):
    """Step telling: each message once, whoever finishes it, and only then the mark goes. -> is the lane down for good"""
    row = _row(lane)
    m = _mark(row)
    down = bool(m.get("down"))
    if m["names"]:
        by = str(m.get("by") or "route:").split(":", 1)[0]
        text = asks.approved_text(m["ids"], m["names"], m.get("why") or "", row, by, live=bool(m.get("live")))
        # wake_existing: a run that was killed after it wrote the message may not have woken the lane or its goal yet
        # a word from ROUTE ends a wait. When the kit stopped the goal for one that is for another's answer, and the lane didn't ask for
        # this, it goes on waiting and reads this after it. A wait on ROUTE can be for this in words of its own: it ends, as before
        other = not down and not m["ids"] and _waits_on(lane, row) and "ROUTE" not in ((mesh.read_goal_wait(lane) or {}).get("holds") or {}).values()
        ok, said = _deliver("fleet" if other else mesh.orch_name(), lane, text, "tools-add-%s-lane" % m["id"], wake_existing=not down and not other,
                            reopen=False, record_only=down or bool(other))
        if not ok:
            raise Wait("the tool is there, but the lane could not be told yet: %s" % said)
        if down:
            _tell_desks(lane, m, "%s has %s now, but it went down before it heard and doesn't start, %d tries. It is NOT RUNNING: look at "
                        "`fleet reopen %s`. The message waits in its inbox." % (lane, asks._s(m["names"]), TRIES, lane), "down")
        asks._log("added", lane, ids=m["ids"], names=m["names"])
    if down and not m["names"] and not m.get("missing"):  # all of it waits for the next reopen
        _tell_desks(lane, m, "%s went down and doesn't start, %d tries. It is NOT RUNNING: look at `fleet reopen %s`.%s"
                    % (lane, TRIES, lane, " Its next start brings %s." % asks._s(m["more"]) if m.get("more") else ""), "down")
    if m.get("missing"):
        what = "%s for %s%s" % (asks._s(m["missing"]), lane, " (%s)" % ", ".join(m["missingIds"]) if m.get("missingIds") else "")
        text = "Not added: %s. Why: %s. %s%s" % (
            what, str(m.get("failed") or "").rstrip("."),
            "It is NOT RUNNING: look at `fleet reopen %s`. " % lane if down else
            "It runs with the tools it had. " if _alive(lane, row) else "It isn't running; its next start leaves this out. ",
            "The ask is open again: fleet tools add tries once more, fleet tools deny ends it." if m.get("missingIds") else
            "fleet tools add tries once more.")
        if set(m.get("sent") or []) & set(m["missing"]):  # a rule given to a session stays in it
            text += " Its session may still allow it."
        more = "again%d" % m["looks"] if m.get("looks") else ""
        _tell_desks(lane, m, text, more + "lost-down" if down else more)  # said before while it ran: this is news
        # from the fleet, not from ROUTE: its wait is not answered by this. Down: its inbox may say Added from before that look
        if m.get("closed") and (not down or m.get("looks")):
            text = "Your session was closed and opened again for %s, but it didn't come: %s. ROUTE knows. Go on without it%s." % (
                    asks._s(m["missing"]), str(m.get("failed") or "").rstrip("."), " as far as you can" if asks._is_probe(row) else
                    "; a wait for it still stands")
            _deliver("fleet", lane, text, "tools-add-%s-lane-no%s" % (m["id"], more), reopen=False,
                     record_only=down or bool(mesh.read_goal_wait(lane)))
        asks._log("add-failed", lane, ids=m.get("missingIds"), names=m["missing"], why=m.get("failed"))
    _die("told")

    def edit(row, tools, m):
        more, ids, why, now = m.get("more") or [], m.get("moreIds") or [], m.get("moreWhy") or "", m.get("nowFor") or []
        by, yes = m.get("by") or "route:", m.get("yes")
        m.clear()
        if more:
            m.update(new_mark(more, ids, why, by, now, row.get("laneId"), yes))
    _edit(lane, edit)
    return down


def _wanted(lane, row, m):
    """Does a lane that isn't running get opened for this add? Only one that waits for it; any other gets it at its next start."""
    if row.get("nightParked") or row.get("status") not in (None, "live", "parked") or asks._is_probe(row) and not _probe_open(lane):
        return False
    if not agreed(lane, row, m, _facts(lane), up=False):
        return True
    return bool(m["ids"]) and not row.get("goalFile")


def _probe_open(lane):
    """Is its question still open? One that has reported, or was stopped, is never opened again for a tool."""
    import fleet_probe
    return any(r.get("lane") == lane and r.get("status") in ("queued", "running") for r in fleet_probe.rows())


def _probe_over(lane):
    import fleet_tools_watch as watch
    return watch.over(lane)


def _over(row):
    return row.get("status") in ("done", "archived")  # not by retiredAt, which stays in the row of a lane that was opened again


def _same(now, m):
    return (now.get("id"), now.get("laneId")) == (m.get("id"), m.get("laneId"))  # or a new one came since the look


def _drop(lane, m, why):
    """The add ends and nobody is told. What was approved stays so, and a next start here brings it."""
    def edit(row, tools, now):
        if not _same(now, m):
            return
        for a in tools["asks"]:
            if a["id"] in now["ids"] + (now.get("moreIds") or []) and a["state"] == asks.COMING:
                a["state"] = asks.APPROVED
        now["step"] = None
        return True
    if _edit(lane, edit):
        asks._log("add-dropped", lane, ids=m["ids"], names=m["names"], why=why)


def _earlier(row, m):
    """Is it the add of an earlier lane of this name?"""
    return bool(m.get("laneId") and row.get("laneId") and m["laneId"] != row["laneId"])


def _take_over(lane, m):
    """A lane that was retired and opened again keeps its row, so what was added to it still counts: the add goes on as this
    lane's own, from the start and without the --now. The row of a new lane with that name has no such names, and the add ends.
    No ask stays on its way without an add that carries it."""
    def edit(row, tools, now):
        if not _same(now, m):
            return
        carried = now["ids"] + (now.get("moreIds") or [])
        names = [n for n in dict.fromkeys(now["names"] + (now.get("more") or [])) if n in tools["adds"]]
        coming = [a for a in tools["asks"] if a["state"] == asks.COMING]
        ids = [a["id"] for a in coming if asks._needs(tools, a, names)]
        rest = [a for a in coming if a["id"] in carried and a["id"] not in ids]
        _open_again(row, tools, asks._lost(tools, rest))  # its yes is gone from the row
        for a in rest:
            if a["state"] == asks.COMING:
                a["state"] = asks.APPROVED
        if names:
            new = new_mark(names, ids, now.get("why") or now.get("moreWhy") or "", now.get("by"), [], row["laneId"], now.get("yes"))
            new["at"] = now.get("at") or new["at"]
            now.clear()
            now.update(new)
        else:
            now["step"] = None
        return ("add-taken-over", names, ids) if names else ("add-dropped", m["names"], m["ids"])
    did = _edit(lane, edit)
    if did:
        asks._log(did[0], lane, ids=did[2], names=did[1], why="opened again" if did[0] == "add-taken-over" else "a new lane has this name")


def _run(lane, fd, no_proof):
    """-> (what to print, exit code: 0, or 3 when it is over but the lane doesn't start)"""
    told = down = False
    for _ in range(12):  # each turn of it does one step
        row = _row(lane)
        m = _mark(row)
        if not m:
            if down:
                return "DOWN %s: it doesn't start; ROUTE knows" % lane, 3
            return "OK %s: %s" % (lane, "its tools are done" if told else "no add is waiting"), 0
        if _over(row):
            _drop(lane, m, "the lane is retired")
            continue
        if _earlier(row, m):
            _take_over(lane, m)
            continue
        if row.get("nightParked"):
            raise Wait("it is parked for the night")
        step = m["step"]
        if asks._is_probe(row) and (step == "waiting" or not _alive(lane, row)) and _probe_over(lane):  # it isn't opened for it either
            _drop(lane, m, "its question is over")
            continue
        box = _gates(lane, row, m)
        up = _alive(lane, row)
        if step == "telling":
            if up and m.get("down"):  # someone opened it since
                _set(lane, down=None)
                continue
            if up and m["names"] and m.get("seen") != _start_of(row):
                _look_again(lane, box)
                continue
            # it went down before it heard; a message can't open it while this run has its lock
            if not up and not m.get("down") and (m["names"] or m.get("closed")):
                if m["tries"] >= TRIES:
                    _set(lane, final=True, down=True)
                    continue
                _set(lane, tries=m["tries"] + 1)
                ok, why = _start_it(lane, fd, no_proof)
                if not ok:
                    raise Wait("it is down and didn't start: %s" % why)
                continue
            if not up and m.get("down") and m["names"] and m.get("seen") != _start_of(row):  # down is written first: a kill here loses nothing
                _look_again(lane, box, up=False)
                continue
            down = _tell(lane)
            told = True
            continue
        if step == "back":
            if not up:
                if m["tries"] >= TRIES:
                    _set(lane, step="telling", final=True, down=True)
                    continue
                _set(lane, tries=m["tries"] + 1)
                ok, why = _start_it(lane, fd, no_proof)
                if not ok:
                    _set(lane, failed="%s; and it didn't start again: %s" % (str(m["failed"]).split("; and it didn't", 1)[0], why))
                continue
            _set(lane, step="telling")
            continue
        if step == "live":
            # a kill can lie between the first check and this: a block that came since still wins
            if up and _start_of(row) == m.get("start") and not _refused(box, m["snap"]) and live_add(row, m["snap"], box):
                def edit(row, tools, m):
                    tools["out"] = [n for n in tools["out"] if n not in m["snap"]]
                    m["live"] = True
                _edit(lane, edit)
                _die("live-seen")
                _look(lane, box)
                continue
            _set(lane, step="waiting", snap=None)  # `sent` stays: it needs a reopen, and a deny comes too late
            continue
        if step in ("closing", "opening"):
            if up and _start_of(row) != m.get("start"):
                _look(lane, box)
                _die("looked")
                continue
            if up:  # it was never closed; whether it may be is asked again
                _set(lane, step="waiting", snap=None)
                continue
            if m["tries"] >= TRIES and step == "opening":
                _give_back(lane, box, "%d tries to open it with the tool were cut off" % TRIES, "back", m.get("snap") or m["names"], final=True)
                continue
            _open(lane, fd, m, no_proof)
            continue
        # waiting
        tools = asks._tools(lane, row)
        if not any(asks._waits(box, row, tools, n) for n in m["names"]) and not asks._unstarted(row):
            if not up:
                raise Wait("its next start brings it, and it isn't running")
            _look(lane, box)  # another start brought it
            continue
        bad = _refused(box, m["names"])
        if bad:
            _give_back(lane, box, "; ".join(dict.fromkeys(bad.values())), "telling", list(bad))
            continue
        if not up:
            if not _wanted(lane, row, m):
                raise Wait("it isn't running and doesn't wait for this; its next start brings it")
            _begin(lane, "opening", row)
            continue
        # what a start would bring with these names (agents: web too) is given now as well, else nothing would bring it later
        whole = m["names"] + [n for n in tools["out"] if n not in m["names"] and box.covers(m["names"], n)]
        if not m.get("sent") and not _refused(box, whole) and live_can(row, whole, box):
            def begin(now, tools, mark, names=m["names"], whole=whole, start=_start_of(row)):
                if mark["step"] != "waiting" or mark["names"] != names:
                    raise Wait("the add changed a moment ago")
                mark.update(step="live", sent=whole, start=start, snap=whole)
                mark.pop("waits", None)
            _edit(lane, begin)  # before anything is sent: from here on a deny is refused
            _die("live")
            continue
        why, force = closeable(lane, row, m)
        if why and _may_halt(lane, row, m):
            why, force = _halt(lane, m)
        if why:
            if m.get("waits") != why:
                _set(lane, waits=why)
            _tell_halted(lane, m, why)
            raise Wait(why)
        if m["tries"] >= TRIES:
            _give_back(lane, box, "%d tries to close it failed: %s" % (TRIES, m.get("failed") or "each was cut off"), "telling", m["names"], final=True)
            continue
        _begin(lane, "closing", row)
        _die("closing")
        rc, text = _call(lane, fd, [os.path.join(ROOT, "bin", "fleet-lifecycle"), "park", lane, "--no-compact"] + (["--force"] if force else []),
                         FLEET_PARK_TOOLS_ADD="1", FLEET_PARK_REOPENS="1")
        _die("parked")
        if rc == 0:
            continue
        if rc == 75:  # it got busy at the last moment: this was no try
            _set(lane, step="waiting", tries=m["tries"], waits=_last(text), snap=None)
            _tell_halted(lane, m, _last(text))
            raise Wait(_last(text))
        _set(lane, failed=_last(text))
        if _alive(lane, _row(lane)):
            _set(lane, step="waiting", snap=None)
            if m["tries"] + 1 < TRIES:
                raise Wait("it could not be closed: %s" % _last(text))
    raise Wait("it needs another run")


def _refused(box, names):
    """{name: why} of those that can't be given (any more)."""
    return {n: why for n in names for why in [asks._why_not(box, n)] if why}


def _begin(lane, step, row):
    def edit(now, tools, m):
        if m["step"] != "waiting" or not m["names"]:
            raise Wait("the add changed a moment ago")
        # snap: what this start is asked for. A name added later isn't judged by it
        m.update(step=step, start=_start_of(row), tries=m["tries"] + 1, snap=m["names"], cut=None)
        m.pop("waits", None)
    _edit(lane, edit)


def _open(lane, fd, m, no_proof):
    def edit(row, tools, m):
        # a run that was cut off here before is another try; the first one was counted when the close began
        m.update(tries=m["tries"] + (m["step"] == "opening" and bool(m.get("cut"))), step="opening", closed=True, snap=m["names"], cut=True)
        return m["names"]
    names = _edit(lane, edit)
    _die("opening")
    ok, why = _start_it(lane, fd, no_proof)
    _die("reopened")
    if ok:
        return
    row = _row(lane)
    box = _gates(lane, row, m)
    if not (_alive(lane, row) and _start_of(row) != m.get("start")):
        _give_back(lane, box, "it could not be opened with the tool: %s" % why, "back", names)


def run(lane, no_proof=False):
    try:
        with move.lane_lock(lane) as fd:
            goal_back(lane)  # a run that was killed left it stopped
            try:
                text, rc = _run(lane, fd, no_proof)
            finally:
                goal_back(lane)
            print(text)
            return rc
    except (Wait, move.Refused, asks.Refused) as e:
        print("WAIT %s: %s" % (lane, e))
        return 1


# ---- who starts it -----------------------------------------------------------------------------------------------

def spawn(lane, verb="run", *more):
    """Start a run that outlives this command. FLEET_TOOLS_APPLY_SPAWN=0 only logs it (tests)."""
    if os.environ.get("FLEET_TOOLS_APPLY_SPAWN", "1") == "0":
        mesh.log("tools-apply %s: would start %s; FLEET_TOOLS_APPLY_SPAWN=0" % (lane, verb))
        return
    d = os.path.join(launch.state_dir(), "log")
    os.makedirs(d, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("FLEET_ROLE", "FLEET_NAME", "FLEET_LIFECYCLE_LOCK")}
    with open(os.path.join(d, "tools-apply.log"), "a") as f:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), verb, lane, *more, "--state", launch.state_dir()], stdin=subprocess.DEVNULL,
                         stdout=f, stderr=f, start_new_session=True, close_fds=True, env=dict(env, FLEET_STATE=launch.state_dir()))


def _ready(lane, row, m):
    tools = asks._tools(lane, row)  # a damaged record is refused, so nothing is started for it
    if row.get("nightParked") and not _over(row):
        return False
    if fleet_pause._flocked(os.path.join(launch.state_dir(), "move-locks", lane + ".lock")):
        return False
    if m["step"] != "waiting" or _over(row) or _earlier(row, m):
        return True
    up = _alive(lane, row)
    if not any(n in tools["out"] for n in m["names"]) and not asks._unstarted(row):
        return up
    if not up:
        return _wanted(lane, row, m)
    if row.get("cli") == "opencode" and row.get("opencodeApi") != "v2" and not m.get("waits"):
        return True  # it may not have to be closed at all
    return closeable(lane, row, m)[0] is None or _may_halt(lane, row, m)


def tick():
    """One add per run, each lane in its turn, so that one that gets nowhere can't hold up the rest: those that were cut off
    first, then the oldest one that can go now."""
    if os.environ.get("FLEET_TICK_READONLY") == "1" or fleet_pause.on():
        return
    todo = []
    for lane, row in asks._load().items():
        try:
            if isinstance(row, dict) and (row.get(HALTED) or {}).get("told") and not _over(row):
                print("TOOLS %s" % _stuck(lane, row))
            m = _mark(row) if isinstance(row, dict) and (asks._is_worker(row) or asks._is_probe(row)) else None
            halt = row.get(HALTED) if isinstance(row, dict) else None
            back = halt and (halt.get("unsent") or not _waits_on(lane, row))
            if back and not _alive(lane, row):  # one that is down gets it back with its start, which nobody may ask for
                back = _tell_stuck(lane, row) if (halt.get("tries") or halt.get("over")) and "wait" in halt and not _over(row) and _goal(lane, row)[0] in ("stopped", "unread") else None
        except Wait:
            continue
        except Exception as e:  # noqa: BLE001  one lane's damaged record is not the others'
            mesh.log("tools-apply %s: tick could not read its add: %s: %s" % (lane, type(e).__name__, e))
            continue
        if back and not fleet_pause._flocked(os.path.join(launch.state_dir(), "move-locks", lane + ".lock")):
            spawn(lane)  # a run was killed while the lane's goal was stopped
        elif m:
            todo.append((m.get("last") or 0, m["step"] == "waiting", str(m.get("at")), lane, row, m))
    for _, _, _, lane, row, m in sorted(todo, key=lambda x: x[:4]):
        try:
            _set(lane, last=time.time())  # before the look: one that takes all of the job's time goes to the back as well
            ready = _ready(lane, row, m)
        except (Wait, asks.Refused):
            continue
        except Exception as e:  # noqa: BLE001  one lane's trouble is not the others'
            mesh.log("tools-apply %s: tick could not look at it: %s: %s" % (lane, type(e).__name__, e))
            continue
        if ready:
            spawn(lane)
            print("TOOLS %s: %s" % (lane, "its add ends, the lane is retired" if _over(row) else "looking at the add from before it was opened again" if _earlier(row, m) else "going on with its add" if m["step"] != "waiting" else "bringing it %s" % asks._s(m["names"])))
            return


def main(argv):
    if argv[:1] == ["tick"]:
        tick()
        return 0
    if argv[:1] == ["closeable"] and len(argv) == 2:
        row = _row(argv[1])
        m = _mark(row)
        try:
            why = closeable(argv[1], row, m)[0] if m else "no add is waiting"
        except Wait as e:
            why = str(e)
        if why:
            print(why)
        return 1 if why else 0
    if argv[:1] == ["up"] and len(argv) == 2:
        try:
            return 0 if _alive(argv[1], _row(argv[1])) else 1
        except Wait:
            return 1
    if argv[:1] == ["wait-pause"] and len(argv) == 2:
        return wait_pause(argv[1]) or 0
    if argv[:1] == ["wait-stop"] and len(argv) > 2:
        return wait_stop(argv[1], argv[2]) or 0
    if argv[:1] == ["goal-back"] and len(argv) == 2:
        _note(argv[1], over=True)  # this start is for the goal, whatever the lane waited for
        return goal_back(argv[1], up=True) or 0
    if argv[:1] == ["run"] and len(argv) > 1:
        return run(argv[1], "--no-proof" in argv[2:])
    sys.stderr.write(__doc__)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except asks.Refused as e:
        print("WAIT %s" % e)
        sys.exit(1)
