#!/usr/bin/env python3
"""fleet restart --all (issue #1063): restart every live desk and lane in place, each in its same conversation.

  fleet restart --all [--wait 15m] [--batch 4] [--cut NAME[,NAME...]] [--dry-run] [--no-proof]
      The workers first, a few at a time, then the desks one by one, ROUTE after the others and the lane that runs this
      last of all. Every CLI: each lane starts again on the version that is installed now and resumes its own session.
      A lane is restarted only once it is idle. What still works when --wait ends is left alone and named: a turn, a
      question, typed text, a background command, a side run, a push, a send, a sign-in, a test slot, a browser job.
      --cut names workers whose work may be cut; a send never is, and neither is a desk.
      A goal that ran runs again: the CLI brings it back, or the kit types it (Claude, Codex and Kiro in a pane; for
      another lane it is named). A lane whose goal waits, or that has none, comes back at an empty prompt and takes
      no turn, unless a message waits for it. Parked, finished and stopped lanes stay as they are.
      A Kiro lane is left running and named while Kiro is signed out. A lane that runs, but whose start was not
      confirmed, gets nothing typed into it by this run and is named with the commands that start it again.
      A lane that does not come back is named, and the rest goes on. Exit 0 every one is back, 3 some were left alone
      or a goal or a wake was not confirmed, 1 some did not come back. Run it again within two hours of an interruption: it goes on from there.
  fleet restart --status    where the run stands, or how the last one ended

Nothing runs this by itself, not even after an update. It is not for a restart of the computer: fleet prepare-restart.

The state is $FLEET_STATE/restart/rolling.json: per lane its session and pending|down|back|skipped|failed. `down` is
written before the lane is stopped, so a run that dies leaves a list of what to start, and fleet reopen of such a lane
keeps its conversation (bin/fleet-lifecycle).

What keeps a lane safe between the last look and the stop: its lifecycle lock (a message's reopen waits on it), the lock
on typing into its pane, and pause-held/.lock, under which a pause begins. All three are flocks: a run that dies drops them.
A wake that types nothing (codex queue, an ACP host, OpenCode's port, Claude's own message) takes none of them, so `down`
is written before the last look: from then on fleet_mesh.pause_hold keeps a message in the inbox, and the lane is woken for
it once it is back, or at once when it was not stopped after all.

Python 3.8+ stdlib only.
"""
import argparse
import calendar
import contextlib
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_move as mv  # noqa: E402
import fleet_pause as fp  # noqa: E402
import fleet_restart as fr  # noqa: E402

GO_ON = 7200  # seconds: a run that died is gone on with this long; after that only its stopped lanes are carried over
SETTLED = 60  # seconds after its start in which a lane may not show its goal yet
DESK_WAIT = 300  # seconds a desk gets at least: the desks before it wake it with their own news
STATES = ("back", "failed", "skipped", "pending", "down")
UNREADABLE = (OSError, ValueError, subprocess.SubprocessError)
STOP = []  # a signal asked the run to end after the lane it is at


class Halt(Exception):
    """The run ends here: a pause began, or a signal came. What is not restarted yet stays as it is."""


def record_path():
    return os.path.join(fr.restart_dir(), "rolling.json")


def log_path():
    return os.path.join(fp.state_dir(), "log", "restart-all.log")


def read_rolling():
    """The record, or None. One that can't be read raises fr.Damaged: it may name lanes that are down."""
    try:
        with open(record_path(), encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or not isinstance(d.get("lanes"), dict) or not all(
                isinstance(x, dict) and x.get("state") in STATES for x in d["lanes"].values()):
            raise ValueError("expected an object with lanes")
        return d
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as e:
        raise fr.Damaged("%s can't be read: %s" % (record_path(), " ".join(str(e).split())[:200]))


def save(rec):
    fp._write_json(record_path(), rec)


def say(text):
    print(text, flush=True)


# ---------------------------------------------------------------- what is there

def facts(names):
    """name -> facts of these lanes only: a big roster of parked lanes takes long to read."""
    if not names:
        return {}
    text = fp._lines([os.path.join(fp.ROOT, "bin", "fleet-lifecycle"), "all-facts", "--names"] + sorted(names), timeout=300,
                     env=dict(os.environ, FLEET_STATE=fp.state_dir()))
    return {f["name"]: f for f in json.loads(text)}


def is_desk(n, e):
    return n in fr.DESKS and (e.get("role") or "worker") != "worker"


def cant(mesh, n, e, f):
    """Why this live lane must never be stopped here: it could not come back as it is. None when it can."""
    if "desktop" in str(e.get("needs") or "").split(","):
        return "a desktop lane: once stopped it does not come back"
    if e.get("transport") != "acp" and not f.get("pane"):
        return "runs with no pane of the kit"
    if e.get("launchPending"):
        return "its launch is not finished"
    if not f.get("session_id"):
        return "has no session id, so its conversation can't be resumed"
    if mesh.swapped_session(e):
        return "its CLI runs another session than the roster has, so a resume would load the wrong conversation"
    if not fr._talked(f):
        return "has no saved conversation yet"
    if mv.pending(n):
        return "its CLI move is not finished: fleet move %s --recover" % n
    return kiro_signed_out(e) if e.get("cli") == "kiro" else None


def kiro_signed_out(e):
    """Why a Kiro lane would come back at a sign-in screen, or None. Only the exit code is used: whoami prints the account."""
    env = dict(os.environ)
    if e.get("transport") == "acp":
        env.pop("KIRO_API_KEY", None)  # such a lane runs without it (bin/fleet acp_kiro_config)
    try:
        own = os.pathsep.join([os.environ.get("PATH") or os.defpath] + [os.path.expanduser("~/%s/bin" % d) for d in (".kiro", ".local")])
        name = os.environ.get("FLEET_KIRO_BIN") or "kiro-cli"  # looked for where the launcher does (lib/fleet_cli_bin.sh)
        rc = subprocess.call([shutil.which(name, path=own) or name, "whoami"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env=env, timeout=fp._float("FLEET_RESTART_WHOAMI_WAIT", 10.0))
    except (OSError, subprocess.SubprocessError):
        rc = None
    if rc == 0:
        return None
    return ("Kiro is signed out" if rc == 1 else "it can't be told whether Kiro is signed in") + \
        " (kiro-cli whoami), and a restart could end at a sign-in screen"


def kiro_works(e):
    """What a Kiro lane does in a child session while its own looks idle, or None. Any workflow counts, and so does a record
    that can't be read. fleet_mesh.kiro_goal_running reads the same rows for the goal only, which is what a wake asks."""
    home = e.get("kiroHome") or os.environ.get("KIRO_HOME") or os.path.join(os.path.expanduser("~"), ".kiro")
    files = glob.glob(os.path.join(home, "sessions", "*", str(e.get("session_id")), "messages.jsonl"))
    runs, unknown = {}, "may have a workflow running in a child session: Kiro's record of it can't be read"
    try:
        with open(files[0], errors="replace") as fh:
            for line in fh:
                if "_kiro/workflow/" not in line:
                    continue
                own = True  # a row of Kiro's own, not a message that quotes one
                try:
                    p = json.loads(line)["payload"]
                    own = p.get("source") == "steer"
                    d = json.loads(p["content"])
                    what, run = d["method"].rsplit("/", 1)[1], d["workflowId"]
                except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                    if own:
                        return unknown
                    continue
                if what in ("run_complete", "paused"):
                    runs[run] = False
                elif what in ("run_start", "node_start", "loop_iteration"):
                    runs[run] = True
                else:
                    runs.setdefault(run, True)
    except (OSError, IndexError):
        return unknown
    return "has a workflow running (Kiro does that, and its goals, in a child session)" if any(runs.values()) else None


def survey(mesh):
    """(targets, untouched): name -> row for the lanes to restart, and name -> why for the live ones that can't be, with
    the parked and finished ones under their status."""
    roster, targets, untouched = mesh.load_roster(), {}, {}
    asked = [n for n, e in roster.items() if isinstance(e, dict) and (e.get("status") or "live") == "live"]
    for n, e in roster.items():
        if isinstance(e, dict) and n not in asked:
            untouched[n] = e.get("status")
    got = facts(asked)
    for n in asked:
        f, e = got.get(n) or {}, roster[n]
        if not f.get("paneAlive"):
            untouched[n] = "not running"
            continue
        why = cant(mesh, n, e, f)
        if why:
            untouched[n] = why
            continue
        targets[n] = row(mesh, n, e, f)
    return targets, untouched


def begun(e):
    """What the roster says of the last start of a lane: another one means somebody started it since."""
    return [e.get("at"), e.get("resumedAt")]


def server(mesh):
    """The tmux server that runs now. It ends with its last pane, and the next one hands out the same pane numbers again:
    a pane is the same one only on the same server."""
    return fp._lines(mesh._tmux_argv("display-message", "-p", "#{pid}:#{start_time}"), timeout=15).strip()


def row(mesh, n, e, f):
    waits = bool(mesh.read_goal_wait(n) or mesh.read_owed(n))
    return {"state": "pending", "cli": f.get("cli") or "claude", "session_id": f.get("session_id"), "pane": f.get("pane") or "",
            "server": server(mesh) if f.get("pane") else "",
            "pid": e.get("pid"), "acp": e.get("transport") == "acp", "desk": is_desk(n, e), "goalState": f.get("goalState"),
            "goalWait": waits, "begun": begun(e)}


def agent_pid(n):
    """The CLI's process of an ACP lane: it has no pane of its own to look below."""
    try:
        with open(os.path.join(fp.state_dir(), "acp", "%s.status.json" % n)) as f:
            return int(json.load(f)["agentPid"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


# ---------------------------------------------------------------- is it idle

def _elapsed(text):
    """ps etime, [[dd-]hh:]mm:ss, in seconds."""
    days, _, rest = text.rpartition("-")
    n = 0
    for part in rest.split(":"):
        n = n * 60 + int(part)
    return n + int(days or 0) * 86400


SHELLS = ("sh", "bash", "zsh", "dash", "fish", "ksh")
RUNS_A_SCRIPT = re.compile(r"(?i)^(node|nodejs|bun|bunx|npx|npm|pnpm|deno|uv|uvx|ruby|python[0-9.]*)$")
HELPER = re.compile(r"(?i)^(?!.*test)(mcp|lsp|gopls|tsserver|rust-analyzer|pyright|caffeinate|fleet_mesh|.*[-_.]mcp|mcp[-_]server.*|"
                    r".*mcp-server|.*[-_]lsp|.*(language[-_]?server|langserver)|.*crashpad.*)$")
ENTRY = ("index", "server", "cli", "main", "start", "__main__")  # files named for their folder


def _stem(path):
    return re.sub(r"\.(py|js|mjs|cjs|ts|mts|rb|exe)$", "", path.rstrip("/").rsplit("/", 1)[-1])


def helper(cmd):
    """An MCP or language server, by the name of its program or script. Never by a word further on: `make -C some-mcp` and
    `python3 test_mcp.py` are work. A shell is never one."""
    a = cmd.split()
    if not a or _stem(a[0]).lstrip("-") in SHELLS:
        return False
    if HELPER.match(_stem(a[0])) or "--stdio" in a[1:]:
        return True
    if not RUNS_A_SCRIPT.match(_stem(a[0])):
        return False
    words = [w for w in a[1:] if not w.startswith("-") and w not in ("run", "exec", "tool", "x")]
    if not words:
        return False
    parts = words[0].rstrip("/").split("/")
    while len(parts) > 1 and (_stem(parts[-1]) in ENTRY or parts[-1] in ("dist", "build", "lib", "src", "bin")):
        parts.pop()
    return bool(HELPER.match(_stem(parts[-1])) or HELPER.match(_stem(words[0])))


def trees(mesh, rows):
    """name -> [(pid, seconds, seconds of the CLI, command)] below each lane's pane, or below its ACP agent."""
    panes = {x["pane"]: n for n, x in rows.items() if x.get("pane")}
    roots, kids, ps = {n: agent_pid(n) for n, x in rows.items() if x.get("acp")}, {}, {}
    if panes:
        for ln in fp._lines(mesh._tmux_argv("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"), timeout=15).splitlines():
            a = ln.split()
            if len(a) == 2 and a[0] in panes:
                roots[panes[a[0]]] = int(a[1])
    for ln in fp._lines(["ps", "-axww", "-o", "pid=,ppid=,stat=,etime=,command="]).splitlines():
        a = ln.split(None, 4)
        if len(a) == 5 and a[0].isdigit() and a[1].isdigit() and not a[2].startswith("Z"):  # a zombie runs nothing
            kids.setdefault(int(a[1]), []).append(int(a[0]))
            ps[int(a[0])] = (_elapsed(a[3]), a[4])
    out = {}
    for n, root in roots.items():
        todo, found = [root], []
        while todo:
            pid = todo.pop()
            todo += kids.get(pid, [])
            if pid in ps:
                found.append((pid, ps[pid][0], ps[root][0] if root in ps else 0, ps[pid][1]))
        out[n] = found
    return out


def commands(n, cli, tree, acp=False):
    """A command a CLI left running. Claude in a pane says it itself (facts: shell); the others don't, so it is
    each program that started a minute or more after the lane and is not the CLI, an MCP server or a language server. In
    the first minute the CLI starts its own servers, so then only a shell with a command line of its own (sh -c) is one."""
    if cli == "claude" and not acp:
        return []
    for pid, secs, top, cmd in tree:
        head = cmd.split(None, 1)[0].rsplit("/", 1)[-1].lstrip("-")
        if head.startswith(cli) or helper(cmd):
            continue
        if top - secs < fp._float("FLEET_RESTART_LATE", 60.0):
            a = cmd.split(None, 2)
            if head not in SHELLS or len(a) < 3 or not re.match(r"^-[a-z]*c$", a[1]) or re.search(r"(?i)mcp|lsp|language.?server", a[2]):
                continue
        return [fp.item("background", n, "%s has a command running (%s)" % (n, head))]
    return []


def attributed():
    """Work that a lane's own screen does not show, each item with the lane it belongs to under `lane`. A source that
    can't be read holds every lane back: lane None."""
    out = []
    for what, fn, whose in (("the outbox", fp.scan_outbox, "OUTBOX"), ("sign-ins", fp.scan_auth, "AUTH"),
                            ("the test slot", fp.scan_test_slot, None), ("side runs", fp.scan_sides, None),
                            ("browser jobs", fp.scan_browser, None)):
        try:
            for i in fp.left(fn()):
                out.append(dict(i, lane=whose or i.get("lane") or i["name"]))
                if whose and i.get("lane"):
                    out.append(i)
        except Exception as e:  # noqa: BLE001
            out.append(dict(fp.item("unreadable", what, "%s can't be checked: %s: %s" % (
                what, type(e).__name__, " ".join(str(e).split())[:200])), lane=None))
    return out


def gates():
    """pids of running release gates."""
    out, d = set(), os.path.join(fp.state_dir(), "release-gate")
    with contextlib.suppress(FileNotFoundError):
        for n in os.listdir(d):
            if n.endswith(".lock"):
                with contextlib.suppress(OSError, IndexError, ValueError), open(os.path.join(d, n)) as f:
                    out.add(int(f.read().split()[0]))
    return out


def work(mesh, rows, cut=(), touch=True):
    """name -> what still runs there, as items that may not be cut. Empty: it may be restarted now. A lane that is gone
    is not in the result. touch=False: a dry run, which also leaves a survey or a sign-in screen as it is."""
    got, extra, out = facts(rows), attributed(), {}
    alive = {n: f for n, f in got.items() if f.get("paneAlive")}
    below, gate = trees(mesh, {n: rows[n] for n in alive}), gates()
    roster = mesh.load_roster() if any(rows[n]["cli"] == "kiro" for n in alive) else {}
    pushes = fp._pushes(mesh, list(alive.values()), {agent_pid(n): n for n in alive if rows[n]["acp"]})
    for n, f in alive.items():
        x, tree = rows[n], below.get(n, [])
        items = fp.lane_items(mesh, [f], "") + [i for i in pushes if i["name"] == n]
        items += [i for i in extra if i.get("lane") in (n, None)] + commands(n, x["cli"], tree, x["acp"])
        kiro = kiro_works(roster.get(n) or {}) if x["cli"] == "kiro" and f.get("turn") != "open" else None
        if kiro:
            items.append(fp.item("turn", n, "%s %s" % (n, kiro)))
        if gate.intersection(p[0] for p in tree):
            items.append(fp.item("release-gate", n, "%s runs a release gate" % n))
        if fp._flocked(os.path.join(fp.state_dir(), "goal-wait", ".%s.lock" % n)):
            items.append(fp.item("goal-rearm", n, "the goal of %s is being typed back" % n))
        if f.get("goalUnread"):
            items.append(dict(fp.item("screen", n, "the goal of %s can't be read now, so it could come back without it" % n), keep=True))
        if x["acp"]:
            import fleet_acp_handoff
            if fleet_acp_handoff.handoff_live(n):
                items.append(fp.item("dialog", n, "%s is open in a terminal (fleet acp handoff)" % n))
        elif n not in cut:
            idle, why = mesh.restart_idle(f.get("pane"), n, touch=touch)
            if not idle and not fp.left(items):
                items.append(fp.item("screen", n, "%s: %s" % (n, why)))
        out[n] = [i for i in fp.left(items) if not (n in cut and i["kind"] not in fr.NEVER_CUT and i.get("lane", n) == n and not i.get("keep"))]
    return out


def looked(mesh, rows, cut, touch=True):
    """work(), and when it can't be read, lane by lane: one that can't be checked does not hold up the others."""
    try:
        return work(mesh, rows, cut, touch)
    except UNREADABLE:
        out = {}
        for n, x in rows.items():
            try:
                out.update(work(mesh, {n: x}, cut, touch))
            except UNREADABLE as e:
                out[n] = [fp.item("unreadable", n, cant_check(e))]
        return out


def cant_check(e):
    return "it can't be checked: %s: %s" % (type(e).__name__, " ".join(str(e).split())[:200])


# ---------------------------------------------------------------- one lane

def call(argv, env, fds=()):
    """A child of its own session, so that Ctrl-C ends the run after this lane and not in the middle of it."""
    sys.stdout.flush()
    env = dict(env, FLEET_STATE=fp.state_dir(), FLEET_ROLE="", FLEET_NAME="")
    env.pop("FLEET_RESTART_DETACHED", None)  # a lane that kept it would run a later restart inside its own turn
    return subprocess.call([os.path.join(fp.ROOT, "bin", argv[0])] + argv[1:], stdin=subprocess.DEVNULL, pass_fds=fds,
                           start_new_session=True, env=env)


def go_on():
    if STOP:
        raise Halt("stopped by %s" % STOP[0])
    if fp.on():
        raise Halt(fp.describe(fp.read() or {"damaged": "it is being written"}))


def die_here(rec):
    """Tests: a run that dies right after it stopped its Nth lane."""
    rec["stops"] = rec.get("stops", 0) + 1
    if int(fp._float("FLEET_RESTART_DIE_AFTER", 0)) == rec["stops"]:
        os._exit(9)


def came_back(mesh, n, x):
    """None when the lane runs again as it was, else what is wrong."""
    f, e = facts([n]).get(n) or {}, mesh.load_roster().get(n) or {}
    if not f.get("paneAlive"):
        return "it does not run"
    if (e.get("pid") == x.get("pid") and x.get("pid")) if x["acp"] else f.get("pane") == x["pane"] and server(mesh) == x["server"]:
        return "it still runs in its old process"
    if (f.get("cli") or "claude") != x["cli"]:
        return "it came back on %s, it was on %s" % (f.get("cli"), x["cli"])
    if f.get("session_id") != x["session_id"] or mesh.swapped_session(e):
        return "it came back in another conversation; its own is session %s" % x["session_id"]
    sh = os.path.join(fp.state_dir(), "launch", "%s.sh" % n)
    if not x["acp"] and (not os.path.exists(sh) or os.stat(sh).st_mtime < x["stoppedAt"]):
        return "its launch script was not written again, so it may run on old settings"
    return None


def start(mesh, rec, n, np, fd):
    """Bring a stopped worker back; one more try when it is not up. Returns what is wrong, or None."""
    x = rec["lanes"][n]
    # without FLEET_REOPEN_NO_DESKS a launch starts a ROUTE or DECIDE that is down, and in a new conversation
    env = dict(mv.locked_env(n, fd), FLEET_REOPEN_SAME_SESSION="1", FLEET_REOPEN_NO_SPEND_GUARD="1", FLEET_REOPEN_NO_DESKS="1")
    if x.get("goalState") != "active" or x.get("goalWait"):
        env["FLEET_RESUME_QUIET"] = "1"
    why = None
    for _ in range(2):
        rc = call(["fleet-lifecycle", "reopen", n] + np, env, (fd,))
        why = came_back(mesh, n, x)
        if why is None and rc and not start_failed(n, x):
            why = "it runs, but fleet reopen was not content with it (log/fleet.log)"
        if why != "it does not run":
            break
    settle(rec, n, why)
    return why


def roster_row(n):
    import fleet_mesh as mesh
    return mesh.load_roster().get(n) or {}


def launched(n, x):
    """When its new process was started: its launch script is written once the old one is gone. An ACP lane has none, but a
    row that says when."""
    with contextlib.suppress(OSError):
        at = os.stat(os.path.join(fp.state_dir(), "launch", "%s.sh" % n)).st_mtime
        if at >= x.get("stoppedAt", 0):
            return at
    with contextlib.suppress(TypeError, ValueError):
        at = calendar.timegm(time.strptime(roster_row(n).get("resumedAt"), "%Y-%m-%dT%H:%M:%SZ"))
        if at >= int(x.get("stoppedAt", 0)):
            return at
    return time.time()


UNSURE = "it runs, but its start was not confirmed"


def proof_over(mesh, n, x):
    """A launch by somebody else holds the lane's lock until its start is confirmed or failed: wait for that, within a bound."""
    end = time.monotonic() + fp._float("FLEET_RESTART_LOCK_WAIT", 90)
    while start_failed(n, x):
        with hands_off(mesh, n, None) as (_, busy):
            if not busy or time.monotonic() >= end:
                return
        time.sleep(0.5)


def settle(rec, n, why, other=False):
    """other: this run did not start it. Somebody did, or a message, so its goal may have been ended by hand since."""
    x = rec["lanes"][n]
    x.pop("goalSeen", None)
    x["other"] = other
    x.update(begun=begun(roster_row(n)), upAt=launched(n, x))
    unsure = why != "it does not run" and start_failed(n, x)
    if unsure and (why is None or not roster_row(n).get("session_id")):
        why = UNSURE
    if unsure:  # its window may show a sign-in or another conversation: nothing is typed there until it is confirmed
        x["owe"] = "held"
    elif why != "it does not run":  # what after() still does: `all` its goal, what was cut and its messages. A lane that is
        x["owe"] = "all" if why is None or why.startswith(("it runs", "its launch")) else "wake"  # not itself: only a wake
    if why is None:
        x.update(state="back", at=fp.stamp())
        x.pop("why", None)
        say("OK %s is back (%s, session %s)" % (n, x["cli"], x["session_id"]))
    else:  # one that is still down stays `down`: the next run and fleet reopen look for that
        x.update(state="down" if why == "it does not run" else "failed", why=why)
        if x["state"] == "down":
            x["givenUp"] = True  # this run starts it no more: a message to it no longer waits for that (restart_all_hold)
        say("FAIL %s: %s. Its conversation is kept." % (n, why))
    save(rec)


@contextlib.contextmanager
def hands_off(mesh, n, pane):
    """The lane's locks. Yields (fd, None), or (None, why) when someone else has one."""
    try:
        with mv.lane_lock(n) as fd, (mesh._PaneLock(pane) if pane else contextlib.nullcontext(True)) as got:
            yield (fd, None) if got else (None, "a message is being typed into it")
    except mv.Refused as e:
        yield None, str(e)


def restart_worker(mesh, rec, n, cut, np):
    """Look once more, stop, start. Returns None when it was stopped (its state says the rest), else why it was not."""
    x = rec["lanes"][n]
    with hands_off(mesh, n, x["pane"]) as (fd, why):
        if why:
            return why
        with fp.held_lock():  # no pause can begin while the lane is down
            go_on()
            now = survey_one(mesh, n)
            if isinstance(now, str):
                x.update(state="skipped", why=now)
                save(rec)
                return None
            left = work(mesh, {n: now}, cut).get(n)
            if left is None:
                return "it does not run any more"
            if left:
                return "; ".join(i["what"] for i in left)
            busy = [i["kind"] for i in work(mesh, {n: now}).get(n) or []] if n in cut else []
            x.update(now, state="down", stoppedAt=time.time(), cut=busy)
            save(rec)  # from here on a message only waits in the inbox
            time.sleep(min(1.0, fp._float("FLEET_PAUSE_GAP", 2.0)))
            left = work(mesh, {n: now}, cut).get(n)  # one that was on its way before that shows as a turn by now
            if left or left is None:
                x["state"] = "pending"
                save(rec)
                return "; ".join(i["what"] for i in left or []) or "it does not run any more"
            if call(["fleet", "stop", n], mv.locked_env(n, fd), (fd,)) and (facts([n]).get(n) or {}).get("paneAlive"):
                x.update(state="failed", why="it could not be stopped, so it still runs as before", owe="wake")
                save(rec)
                say("FAIL %s: %s" % (n, x["why"]))
                return None
            die_here(rec)
            start(mesh, rec, n, np, fd)
    return None


def survey_one(mesh, n):
    """The lane as it is right now, or why it is not one to restart (parked meanwhile, or its session changed)."""
    e = mesh.load_roster().get(n) or {}
    if (e.get("status") or "live") != "live":
        return "it was %s meanwhile" % e.get("status") if e else "it left the roster meanwhile"
    f = facts([n]).get(n) or {}
    if not f.get("paneAlive"):
        return "it ended by itself meanwhile"
    return cant(mesh, n, e, f) or row(mesh, n, e, f)


def warn(rec, line):
    if line not in rec.setdefault("warnings", []):
        rec["warnings"].append(line)
        say(line)


def confirm(rec, names):
    """The goals of this batch run again: armed once more where the CLI did not bring one back by itself. One that ran
    again and then stopped is not: that was the lane's own doing (Codex marks a goal it can't finish `blocked`)."""
    rows = {n: rec["lanes"][n] for n in names if rec["lanes"][n]["owe"] == "all"}
    goals, out, ended = {n for n, x in rows.items() if x.get("goalState") == "active" and not x.get("goalWait")}, [], set()

    def now():
        got = facts(goals)
        for n, f in got.items():
            if f.get("goalState") == "active":
                rows[n]["goalSeen"] = True
            if (f.get("goalState") == "stopped" and (f.get("goalStoppedAt") or 0) > rows[n].get("upAt", float("inf"))
                    or f.get("goalState") == "none" and (rows[n].get("goalSeen") or rows[n].get("other") and
                                                         time.time() - rows[n].get("upAt", 0) > SETTLED)):  # Codex keeps no time of it
                ended.add(n)
                f["goalState"] = "achieved"  # for confirm_wave: nothing to arm
        return list(got.values())

    if goals:
        fp.confirm_wave(sorted(goals), goals, out, restoring=rows, facts=now)
    for ln in out:
        if ln.startswith("WARN") and not ln.startswith("WARN load"):
            warn(rec, ln)
        else:
            say(ln)
    for n, x in sorted(rows.items()):
        if x["cli"] == "kiro" and x.get("goalState") == "active" and "turn" in (x.get("cut") or []):  # Kiro wrote no end of it
            warn(rec, "WARN %s: its Kiro goal was cut, and Kiro's record says it runs whether it does or not, so messages may not "
                      "wake it. Look at the lane, and start the goal again if it stands still" % n)
    for n in sorted(ended):
        warn(rec, "WARN %s: its goal was ended or stopped after the lane ran again; it was not armed once more" % n)
    save(rec)


def not_woken(res, x):
    """deliver() raises nothing when only its wake failed: the message is in the inbox, and the lane does not know. A tmux
    notice is how a desk that is never typed into hears of it, and a Kiro goal reads the inbox itself, unless it was cut."""
    if "Kiro goal workflow" in str(res) and "turn" in (x.get("cut") or []):
        return True
    return any(s in str(res) for s in ("FAILED", "no retry started", "deferred (stale: ", "not typed, the message waits", "not posted ("))


def tell_cut(mesh, rec, n):
    """True when the lane was told, and with that woken."""
    x = rec["lanes"][n]
    what = sorted({fr.CUT[k] for k in x.get("cut") or [] if k in fr.CUT})
    return bool(what) and x["owe"] == "all" and not not_woken(  # the id is that of this stop: a run can cut a lane twice
        mesh.deliver("fleet", n, "You were restarted in place, in this same conversation. %s." % "; ".join(what), wake_duplicate=True, reopen=False,
                     message_id="restart-all-cut-%s-%d-%s" % (rec["id"], x.get("stoppedAt") or 0, n)), x)


def waits(mesh, n):
    """A message that came while the lane was `down` waits in its inbox and woke nobody, and neither did a waker that saw
    `down`. So any line that no wake was typed for counts, however old: a count from before the stop would miss both."""
    need, soon, _ = (mesh._rewake_lines if mesh.no_type(roster_row(n)) else mesh._wake_needed)(n)
    return need or soon


def nudge_id(mesh, rec, n):
    """One line for what waits now, also when it is tried again. A later message gets a new one: the mesh sends no second
    wake for a line that was read or woken for (issue #1060), and a run can stop a lane twice."""
    own = "restart-all-unread-%s-%s-" % (rec["id"], n)
    return own + str(sum('"id": "' + own not in ln for ln in mesh._read_lines(mesh._inbox_path(n))))


def nudge(mesh, rec, n, again=False):
    """False when it could not be done; that is said, and never ends the run. again: `owe` keeps it for one more try."""
    try:
        if waits(mesh, n):
            res = mesh.deliver("fleet", n, "Messages wait in your inbox: run peer_inbox", wake_duplicate=True, reopen=False,
                               message_id=nudge_id(mesh, rec, n))
            if not_woken(res, rec["lanes"][n]):
                line = "WARN %s: messages wait in its inbox and it could not be woken: %s" % (n, " ".join(str(res).split())[:200])
                say(line) if again else warn(rec, line)
                return False
        return True
    except UNREADABLE as e:
        warn(rec, "WARN %s: its inbox could not be looked at: %s" % (n, " ".join(str(e).split())[:200]))
        return False


def held_for_resume(mesh, rec, names):
    """The fleet was paused meanwhile: fleet resume wakes who has a message waiting. False: the pause is over again."""
    for n in names:
        try:
            if waits(mesh, n) and fp.hold(n) is None:
                return False
        except UNREADABLE as e:
            warn(rec, "WARN %s: its inbox could not be looked at: %s" % (n, " ".join(str(e).split())[:200]))
    return fp.on()


def forget_wakes(mesh, n):
    """A Codex, OpenCode or ACP lane reads a wake over its own channel, and the mesh marks the lines as woken for at once
    (issue #1060). One that got in while the lane was stopped went with the old process: its unread lines count again."""
    if mesh.entry_typed(roster_row(n)):
        return
    end = time.monotonic() + mesh._ChannelLock.WAIT
    while True:
        with mesh._ChannelLock(n) as alone:  # a sender still at it would mark them after this
            if alone or time.monotonic() >= end:
                return mesh.forget_woken(n)
        time.sleep(0.1)


def unconfirmed(mesh, rec, n):
    """True while a lane that is `held` stays so. One whose start is confirmed by now, also one somebody started again with
    the commands the summary names, is looked at once more, and then gets what it is owed."""
    x = rec["lanes"][n]
    proof_over(mesh, n, x)
    if roster_row(n).get("launchPending"):  # also in a row that lost its session id at a sign-in
        return True
    try:
        now = came_back(mesh, n, x)
    except UNREADABLE as e:
        warn(rec, "WARN %s: %s" % (n, cant_check(e)))
        return True
    if now == "it does not run":  # stopped, and not started again yet
        return True
    again = restarted_since(n, x)
    if again and now and now.startswith("it came back "):  # on purpose: it is that lane now, and the next run restarts it
        x.pop("owe")
        x.update(state="skipped", why="it was started anew since, in another conversation or on another CLI")
        return True
    if now is None and not again and x.get("why") != UNSURE:
        now = x.get("why")  # what else was wrong with that start still is
    settle(rec, n, now, other=again or bool(x.get("other")))
    return x["owe"] == "held"  # a start that began during this look


def after(mesh, rec, names):
    """What a lane that runs again still needs, also one that is not as it was. A run that ends before this leaves `owe`,
    and the next one does it, unless somebody parked or started the lane since."""
    todo = []
    for n in names:
        x = rec["lanes"][n]
        if x["state"] in ("back", "failed") and x.get("owe"):
            if (roster_row(n).get("status") or "live") != "live" or x["owe"] != "held" and restarted_since(n, x):
                x.pop("owe")
            elif x["owe"] != "held" or not unconfirmed(mesh, rec, n):
                todo.append(n)
                if x["owe"] == "all" or x["state"] == "failed":  # one that came back as another lost them too
                    forget_wakes(mesh, n)
    if not todo or fp.on() and held_for_resume(mesh, rec, todo):
        return save(rec)
    try:
        now = facts(todo)
        for n in [n for n in todo if not (now.get(n) or {}).get("paneAlive")]:  # a message would start it, also one stopped by hand
            todo.remove(n)
            x = rec["lanes"][n]
            x.pop("owe")
            lost = str(x.get("why") or "").startswith("it came back ")  # begin() carries that over, with its own session
            x.update(state="failed", why=x["why"] + "; it does not run now" if lost else
                     "it ran again after its restart, and does not run now; it was not started or woken")
            warn(rec, "WARN %s: %s" % (n, x["why"]))
        confirm(rec, todo)
    except UNREADABLE as e:
        return warn(rec, "WARN the goals of %s could not be checked: %s" % (", ".join(todo), " ".join(str(e).split())[:200]))
    for n in todo:
        try:
            done = tell_cut(mesh, rec, n) or nudge(mesh, rec, n, again=True)
            if not done:  # its goal was looked at, and what was cut is in its inbox
                rec["lanes"][n]["owe"] = "wake"
        except UNREADABLE as e:
            done = warn(rec, "WARN %s: it could not be told what was cut: %s" % (n, " ".join(str(e).split())[:200]))
        if done:
            rec["lanes"][n].pop("owe")
    save(rec)


def guarded(mesh, rec, n, fn):
    """fn(), and a lane whose state can't be read does not end the run for the others: why it was not restarted."""
    x = rec["lanes"][n]
    try:
        return fn()
    except UNREADABLE as e:
        why = cant_check(e)
        if x["state"] != "down":
            return why
        try:  # stopped, about to be, or started again: look once more
            now = came_back(mesh, n, x)
            if now != "it still runs in its old process":
                settle(rec, n, now)
                return None
            x["state"] = "pending"
            save(rec)
            return why
        except UNREADABLE:
            pass
        x.update(why=why, givenUp=True)  # it stays `down`: named, and the next run looks first
        save(rec)
        say("FAIL %s: %s" % (n, why))
        return None


# ---------------------------------------------------------------- the run

def workers(mesh, rec, pending, end, size, cut, np):
    pending, tried, shown = list(pending), set(), None
    while pending:
        go_on()
        late = time.monotonic() >= end
        busy = looked(mesh, {n: rec["lanes"][n] for n in pending}, cut)
        for n in pending:
            rec["lanes"][n]["why"] = "; ".join(i["what"] for i in busy.get(n) or [])
        batch = [n for n in pending if not busy.get(n) and n not in tried][:size]
        if not batch:
            if late:
                break
            waiting = [rec["lanes"][n]["why"] for n in pending]
            if waiting != shown:
                say("waiting for %d: %s" % (len(waiting), "; ".join(waiting)))
                shown = waiting
            save(rec)
            time.sleep(min(fp._float("FLEET_PAUSE_POLL", 5.0), max(0.0, end - time.monotonic())))
            continue
        out = []
        fp.wait_load(out)
        for ln in out:
            say(ln)
        time.sleep(fp._float("FLEET_PAUSE_GAP", 2.0))  # idle twice, with a gap: not between two steps of its work
        try:
            for n in batch:
                why = guarded(mesh, rec, n, lambda: restart_worker(mesh, rec, n, cut, np))
                if why:
                    rec["lanes"][n]["why"] = why
                    nudge(mesh, rec, n)
                    if late:
                        tried.add(n)
                else:
                    pending.remove(n)
        finally:  # also when a signal ends the run between two lanes
            after(mesh, rec, batch)
    leave(rec, pending)


def leave(rec, names):
    for n in names:
        x = rec["lanes"][n]
        x.update(state="skipped", why=x.get("why") or "it never became idle")
        say("LEFT %s: %s" % (n, x["why"]))
    save(rec)


def desk_work(mesh, n, now):
    """work() of one desk, plus a lane command that holds its lock, an idle compact for one: its stop is refused then.
    A worker needs no such look, restart_worker takes that lock itself."""
    left = work(mesh, {n: now}).get(n)
    if left == [] and fp._flocked(os.path.join(fp.state_dir(), "move-locks", n + ".lock")):
        return [fp.item("command", n, "a lane command of %s is running" % n)]
    return left


def desk(mesh, rec, n, end, np):
    """One desk through fleet desks restart, which also starts its Monitors and ROUTE's relay agent again."""
    x, idle = rec["lanes"][n], False
    while True:
        go_on()
        now = survey_one(mesh, n)
        if isinstance(now, str):
            x["why"] = now
            return leave(rec, [n])
        left = desk_work(mesh, n, now)
        if left == [] and idle:
            with fp.held_lock():
                go_on()
                x.update(now, state="down", stoppedAt=time.time())
                save(rec)
                # its runner looks as this one does (left_of), once, and does not wait: this loop waits
                rc = call(["fleet", "desks", "restart", n, "--wait", "--timeout", "0"] + np, dict(os.environ, FLEET_RESTART_ALL="1"))
                die_here(rec)
                why = came_back(mesh, n, x)
                if why is None and rc:
                    why = "it runs, but fleet desks restart was not content with it (log/fleet.log)"
                if why != "it still runs in its old process":
                    settle(rec, n, why)
                else:
                    x.update(state="pending", why="it became busy")
                    save(rec)
            if x["state"] != "pending":
                return after(mesh, rec, [n])
            nudge(mesh, rec, n)
            left = None
        idle = left == []
        if left:
            x["why"] = "; ".join(i["what"] for i in left)
        if not idle and time.monotonic() >= end:
            return leave(rec, [n])
        time.sleep(fp._float("FLEET_PAUSE_GAP", 2.0) if idle else fp._float("FLEET_PAUSE_POLL", 5.0))


def left_of(n):
    """For the runner of one desk (bin/fleet-desks-restart): what still runs there, a line each; nothing when it may stop."""
    import fleet_mesh as mesh
    now = survey_one(mesh, n)
    left = [now] if isinstance(now, str) else [i["what"] for i in desk_work(mesh, n, now) or []]
    for ln in left:
        say(ln)
    return 0


def restarted_since(n, x):
    """Somebody started it after this run stopped it, so what it does now is not this run's doing."""
    return "begun" in x and begun(roster_row(n)) != x["begun"]


def asked_for(n):
    """The session that its last start was asked to resume or make. A launch writes this file before it checks the start. The
    pane says that the file is of that start: a launch writes the row's `at` again with the pid, so the two can differ."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        with open(os.path.join(fp.state_dir(), "launch", "%s.launch.json" % n), encoding="utf-8") as f:
            d = json.load(f)
        if d.get("pane") == roster_row(n).get("pane"):
            return d.get("sessionId")
    return None


def start_failed(n, x):
    """Its last start, in the session on the record, was never confirmed, and no `fleet stop` or park came after it (both
    clear this). A sign-in screen can take the session id from the row. A reopen asks the same (bin/fleet-lifecycle)."""
    e = roster_row(n)
    return bool(e.get("launchPending")) and (e.get("session_id") or asked_for(n)) == x["session_id"]


def give_back(n, x):
    """The row of a lane that does not run gets its lost session id again: without it a desk starts in a new conversation,
    a worker not at all, and once the lane is off the record nobody knows the id."""
    import fleet_roster
    pane = roster_row(n).get("pane")  # before the id: a start in between has a pane of its own
    sid = held_id(n, x)

    def put(r):
        e = r.get(n)
        if e and not e.get("session_id") and e.get("pane") == pane:  # nobody started it meanwhile
            e["session_id"] = sid
        return r

    if sid:
        fleet_roster.update(put, fp.state_dir())


def anew(n, x):
    """The command that works on a stopped lane whose row has no session id: a reopen starts a desk in a new conversation, and
    refuses a worker, with --fresh too, as there is no transcript to write a handoff from."""
    return "fleet reopen %s starts it in a new conversation" % n if x["desk"] else "only a new fleet launch starts it again"


def bring_up(mesh, rec, np):
    """What a run before this one stopped and did not bring back comes first."""
    after(mesh, rec, list(rec["lanes"]))
    for n in [n for n, x in rec["lanes"].items() if x["state"] == "down"]:
        go_on()
        x, e = rec["lanes"][n], mesh.load_roster().get(n) or {}
        if (e.get("status") or "live") != "live" or not e:
            x.update(state="skipped", why="it was %s meanwhile, so it stays down" % (e.get("status") or "forgotten"))
            save(rec)
            continue
        if came_back(mesh, n, x) == "it still runs in its old process":  # the run ended before the stop
            x.update(state="pending")
            save(rec)
            nudge(mesh, rec, n)
            continue
        if came_back(mesh, n, x) == "it does not run":
            give_back(n, x)
        if restarted_since(n, x) and not start_failed(n, x) and came_back(mesh, n, x) == "it does not run":
            x.update(state="skipped", why="it was started again after that run and does not run now, so somebody stopped it: " + (
                "fleet reopen %s starts it" % n if roster_row(n).get("session_id") else
                "the roster has no session id for it, so %s" % anew(n, x)))
            save(rec)
            continue
        if x["desk"]:
            proof_over(mesh, n, x)
            with fp.held_lock():
                go_on()
                ours = came_back(mesh, n, x) == "it does not run"
                if ours:
                    give_back(n, x)  # once more: a start that ended during the wait above can have lost it
                    call(["fleet", "desks", "up", "--only", n, "--resume", "--reopen", n] + np, os.environ)
                settle(rec, n, came_back(mesh, n, x), other=not ours)
            after(mesh, rec, [n])
            continue
        end = time.monotonic() + fp._float("FLEET_RESTART_LOCK_WAIT", 90)
        while True:  # a start that outlived the run that died may still have the lock
            with hands_off(mesh, n, None) as (fd, why):
                if not why:
                    with fp.held_lock():
                        go_on()
                        now = came_back(mesh, n, x)
                        if now == "it does not run":
                            start(mesh, rec, n, np, fd)
                        else:  # a message brought it back, or that start did
                            settle(rec, n, now, other=True)
            if not why:
                break
            if time.monotonic() >= end:
                x.update(why=why, givenUp=True)
                save(rec)
                say("FAIL %s: %s" % (n, why))
                break
            time.sleep(1)
        after(mesh, rec, [n])


def order(rec, me):
    """The desks: ROUTE after the others, then the lane that runs this."""
    names = [n for n, x in rec["lanes"].items() if x["state"] == "pending" and (x["desk"] or n == me)]
    return sorted(names, key=lambda n: (n == me, fr.DESKS.index(n) if n in fr.DESKS else -1))


def begin(mesh, a, me):
    """The record of this run: a new one, or the one of a run that died. An exit code when the fleet was paused before that."""
    old, news = read_rolling(), []
    if old:  # what that run still owed, before the look at what each lane has now
        had = len(old.get("warnings") or [])
        for n, x in old["lanes"].items():  # one that was reopened since, as it was, still has to hear what was cut
            # not one whose run died: its start may still be going, and bring_up waits for that
            if x["state"] == "down" and x.get("givenUp") and time.time() - (x.get("stoppedAt") or 0) < GO_ON:
                with contextlib.suppress(*UNREADABLE):
                    if came_back(mesh, n, x) is None:
                        proof_over(mesh, n, x)
                        settle(old, n, came_back(mesh, n, x), other=True)
        after(mesh, old, list(old["lanes"]))
        news = (old.get("warnings") or [])[had:]
        if any(x.get("owe") for x in old["lanes"].values()):
            try:  # paused meanwhile: that is in the old record only, so the next run needs it
                go_on()
            except Halt as e:
                return finish(mesh, old, me, str(e))
    targets, untouched = survey(mesh)
    down = {n: x for n, x in (old or {}).get("lanes", {}).items() if x["state"] == "down"}
    rec = {"id": "%s-%d" % (time.strftime("%Y%m%dT%H%M%S"), os.getpid()), "at": fp.stamp(), "started": time.time(), "by": fp.who(),
           "caller": me, "lanes": {}, "done": False, "warnings": news}
    if old and not old.get("done") and time.time() - float(old.get("started") or 0) < GO_ON:
        say("going on with the run of %s" % old["at"])
        rec.update(id=old["id"], at=old["at"], started=old["started"])
        # back stays back only while it is the very lane that run brought up
        targets.update({n: x for n, x in old["lanes"].items() if x["state"] == "back" and n in targets
                        and targets[n]["session_id"] == x["session_id"]
                        and (targets[n]["pid"] != x.get("pid") if x["acp"] else any(targets[n][k] != x[k] for k in ("pane", "server")))})
    else:  # one that runs again since then, in its own conversation, is restarted like any other
        down = {n: x for n, x in down.items() if (targets.get(n) or {}).get("session_id") != x["session_id"]}
    # one that somebody started anew since then, and that runs, is that lane now
    down = {n: x for n, x in down.items() if not (n in targets and targets[n]["session_id"] != x["session_id"] and restarted_since(n, x))}
    if down:
        say("a run before this one left lanes down: %s; they come first" % ", ".join(sorted(down)))
    targets.update(down)
    # one that came back in another conversation, whose own session is only in this record, and one whose start was never
    # confirmed: named until somebody starts it anew
    for n, x in (old or {}).get("lanes", {}).items():
        if (x["state"] == "failed" and (x.get("owe") == "held" or str(x.get("why")).startswith("it came back ")) and "begun" in x
                and (not restarted_since(n, x) or start_failed(n, x) or x.get("owe") == "held"
                     and (roster_row(n).get("launchPending") or not roster_row(n).get("session_id")))
                and (n in targets or n in untouched) and (roster_row(n).get("status") or "live") == "live"):
            targets[n] = x
            untouched.pop(n, None)
    for n, x in (old or {}).get("lanes", {}).items():
        if x.get("owe") == "wake" and n not in targets:  # the lanes of this run get one more try
            warn(rec, "WARN %s: messages wait in its inbox and it could not be woken" % n)
    for n, x in down.items():
        untouched.pop(n, None)
        x.pop("givenUp", None)
    rec["lanes"] = {n: targets[n] for n in sorted(targets)}
    rec["untouched"] = untouched
    rec["runner"] = {"pid": os.getpid(), "start": fp.start_of(os.getpid())}
    save(rec)
    return rec


def held_id(n, x):
    """The session of a `held` or `down` lane whose roster row lost it, which a sign-in screen can do; else None. Its last
    start must have asked for that session: one that was started since in another conversation is not this lane as the run
    knew it."""
    e = roster_row(n)
    known = (x.get("owe") == "held" or x.get("state") == "down") and not e.get("session_id") and e.get("cli") == x["cli"]
    return x["session_id"] if known and asked_for(n) == x["session_id"] else None


def held_line(n, x):
    """The end of the summary's line for a lane that is `held`: only commands that work on it as it is now."""
    row = roster_row(n)
    out = ". This run typed nothing into it, and its messages are in its inbox. "
    if not (row.get("session_id") or held_id(n, x)):
        return out + "The roster has no session id for it, and its last start was in another conversation, or that cannot be told. Once it is stopped, %s" % anew(n, x)
    if not row.get("launchPending"):
        return out + "If it was stopped since, fleet reopen %s starts it" % n
    return out + "Look at it, then: fleet stop %s, then fleet reopen %s" % (n, n)


def summary(rec):
    """(lines, exit code)"""
    by = {s: sorted(n for n, x in rec["lanes"].items() if x["state"] == s) for s in STATES}
    bad = by["failed"] + by["down"]
    out = ["restarted in place: %d of %d%s" % (len(by["back"]), len(rec["lanes"]), " (%s)" % ", ".join(by["back"]) if by["back"] else "")]
    for n in bad:
        x = rec["lanes"][n]
        out.append("DID NOT COME BACK %s (%s, session %s): %s%s" % (
            n, x["cli"], x["session_id"], "its start was not confirmed" if x.get("why") == UNSURE and not roster_row(n).get("launchPending")
            else x.get("why") or "the run ended while it was down",
            ". fleet %s starts it in its own conversation" % ("restart --all" if x["desk"] else "reopen %s" % n) if n in by["down"] else
            held_line(n, x) if x.get("owe") == "held" else ""))
    owe = {n: rec["lanes"][n]["owe"] for n in by["back"] + by["failed"] if rec["lanes"][n].get("owe")}
    for what, text in (("all", "its goal and messages were not checked yet, fleet restart --all does that"),
                       ("wake", "messages wait in its inbox and it was not woken")):
        if what in owe.values():
            out.append("it runs, but %s: %s" % (text, ", ".join(n for n in owe if owe[n] == what)))
    for n in by["skipped"] + by["pending"]:
        out.append("left alone %s: %s" % (n, rec["lanes"][n].get("why") or "the run ended before it"))
    rest = {}
    for n, why in (rec.get("untouched") or {}).items():
        rest.setdefault(why, []).append(n)
    for why, names in sorted(rest.items()):
        out.append("not touched, %s: %s" % (why, ", ".join(sorted(names)) if len(names) <= 12 else "%d lanes" % len(names)))
    out += rec.get("warnings") or []
    return out, 1 if bad else 3 if by["skipped"] or by["pending"] or owe or rec.get("warnings") else 0


def late(mesh, rec):
    """A lane this run gave up on may run by now: somebody reopened it, or a message did."""
    down = [n for n, x in rec["lanes"].items() if x["state"] == "down"]
    for n in down:
        x = rec["lanes"][n]
        try:
            now = came_back(mesh, n, x)
            if now == "it still runs in its old process":
                x["state"] = "pending"
                save(rec)
                nudge(mesh, rec, n)
            elif now != "it does not run":
                proof_over(mesh, n, x)
                settle(rec, n, came_back(mesh, n, x), other=True)
        except UNREADABLE as e:
            warn(rec, "WARN %s: %s" % (n, cant_check(e)))
    after(mesh, rec, list(rec["lanes"]))  # with them those whose wake failed: once more


def finish(mesh, rec, me, halted):
    try:
        late(mesh, rec)
    except (Exception, SystemExit) as e:  # noqa: BLE001  # the summary below must come
        warn(rec, "WARN the last look failed: %s: %s" % (type(e).__name__, " ".join(str(e).split())[:200]))
    # a wake that failed does not keep the run open: the next one tries it too, and restarts every lane as asked. Nor does
    # a pause reopen a run that was over
    rec["done"] = rec.get("done") or not halted and not any(x.get("owe") == "all" for x in rec["lanes"].values())
    rec["ended"] = fp.stamp()
    rec.pop("runner", None)
    save(rec)
    lines, rc = summary(rec)
    if halted:
        lines.insert(0, "STOPPED EARLY: %s. Run fleet restart --all again to go on from here." % halted)
        rc = rc or 3
    for ln in lines:
        say(ln)
    fp._log("restart-all", record=rec["id"], back=sum(x["state"] == "back" for x in rec["lanes"].values()), exit=rc)
    news = "fleet restart --all is over (exit %d). %s" % (rc, " | ".join(lines))
    for n in sorted({"ROUTE", me} & set(mesh.load_roster())):  # in a pause it waits in the inbox for fleet resume
        try:
            held = (rec["lanes"].get(n) or {}).get("owe") == "held"  # then it is only written to its inbox
            mesh.deliver("fleet", n, news[:3000], reopen=False, record_only=held,  # a parked ROUTE stays parked
                         message_id="restart-all-%s-%s-%s" % (rec["id"], rec["ended"], n))
        except Exception as e:  # noqa: BLE001
            say("WARN could not tell %s: %s" % (n, e))
    return rc


def run(a, me):
    import fleet_mesh as mesh
    np, end = ["--no-proof"] if a.no_proof else [], time.monotonic() + a.wait
    cut = set(fr.names(a.cut))
    with fr.only_one():
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, lambda num, _: STOP.append(signal.Signals(num).name))
        rec, halted = begin(mesh, a, me), None
        if isinstance(rec, int):
            return rec
        desks = sorted(n for n in cut if n in fr.DESKS)
        if desks:
            say("  note --cut %s: a desk is never cut" % ", ".join(desks))
        for n in sorted(cut - set(rec["lanes"])):
            say("  note --cut %s: no live lane of that name" % n)
        cut -= set(fr.DESKS) | {me}
        try:
            bring_up(mesh, rec, np)
            first = [n for n, x in rec["lanes"].items() if x["state"] == "pending" and not x["desk"] and n != me]
            workers(mesh, rec, first, end, max(1, a.batch), cut, np)
            for n in order(rec, me):
                stop_at = max(end, time.monotonic() + fp._float("FLEET_RESTART_DESK_WAIT", DESK_WAIT))
                if n == me:
                    fr._caller_done(me)
                if rec["lanes"][n]["desk"]:
                    why = guarded(mesh, rec, n, lambda: desk(mesh, rec, n, stop_at, np))
                    if why:
                        rec["lanes"][n]["why"] = why
                        leave(rec, [n])
                        nudge(mesh, rec, n)
                    after(mesh, rec, [n])
                else:
                    workers(mesh, rec, [n], stop_at, 1, set(), np)
        except Halt as e:
            halted = str(e)
        except (Exception, SystemExit) as e:  # noqa: BLE001  # the lanes that are down are named, and who waits for the end hears
            halted = "%s: %s" % (type(e).__name__, " ".join(str(e).split())[:300])
        return finish(mesh, rec, me, halted)


def dry_run(a, me):
    import fleet_mesh as mesh
    (targets, untouched), cut, old = survey(mesh), set(fr.names(a.cut)) - set(fr.DESKS), read_rolling()
    say("DRY RUN: nothing is stopped or written")
    for n, x in ((old or {}).get("lanes") or {}).items():
        if x["state"] == "down":
            say("  start first, a run before this one left it down: %s (%s, session %s)" % (n, x["cli"], x["session_id"]))
            untouched.pop(n, None)
            targets.pop(n, None)
    busy = looked(mesh, targets, cut, touch=False)
    for n in sorted(targets, key=lambda n: (n == me, targets[n]["desk"], fr.DESKS.index(n) if targets[n]["desk"] else 0, n)):
        x, left = targets[n], [i for i in busy.get(n) or [] if n != me or i["kind"] not in ("turn", "background", "screen")]
        say("  %s %s (%s, session %s, goal %s%s)%s" % ("wait for" if left else "restart ", n, x["cli"], x["session_id"], x["goalState"],
                                                  ", waits" if x["goalWait"] else "", ": " + "; ".join(i["what"] for i in left) if left else ""))
    for ln in summary({"lanes": {}, "untouched": untouched})[0][1:]:
        say("  " + ln)
    return 0


def status():
    rec = read_rolling()
    if rec is None:
        say("no fleet restart --all has run here")
        return 0
    r = rec.get("runner") or {}
    alive = fp._alive(r.get("pid")) and fp.start_of(r["pid"]) == r.get("start")
    say("%s, begun %s by %s" % ("RUNNING (pid %s)" % r["pid"] if alive else "ended %s" % rec.get("ended") if rec.get("done") else
                              "NOT FINISHED: fleet restart --all goes on from here", rec["at"], rec.get("by")))
    for ln in summary(rec)[0]:
        say("  " + ln)
    return 0


def detach(argv, me):
    """A lane runs this: go on without it, since it is restarted too."""
    os.makedirs(os.path.dirname(log_path()), exist_ok=True)
    with open(log_path(), "a") as log:
        log.write("---- %s fleet restart %s\n" % (fp.stamp(), " ".join(argv)))
        log.flush()
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__)] + argv, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True,
                             env=dict(os.environ, FLEET_RESTART_DETACHED="1", FLEET_RESTART_LOG=log_path(), PYTHONUNBUFFERED="1"))
    say("OK fleet restart --all goes on by itself (pid %d), since it restarts %s too, last of all. End your turn when you can." % (p.pid, me))
    say("  log: %s" % log_path())
    say("  fleet restart --status says where it stands; %s hears how it ended." % me)
    return 0


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet restart", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)  # bin/fleet reads the flags too, and only whole ones
    ap.add_argument("--all", action="store_true", help="every live desk and lane")
    ap.add_argument("--wait", type=fp.secs, default=fp.secs(fp.DEFAULT_WAIT), help="how long to wait for running work (default 15m)")
    ap.add_argument("--batch", type=int, default=int(fp._float("FLEET_RESTART_BATCH", 4)), help="lanes between two checks of the load and the goals (default 4)")
    ap.add_argument("--cut", default="", metavar="NAME[,NAME]", help="workers whose running work may be cut")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--no-proof", action="store_true")
    ap.add_argument("--left-of", metavar="DESK", help=argparse.SUPPRESS)
    ap.add_argument("--held-id", metavar="NAME", help=argparse.SUPPRESS)  # for fleet reopen
    a, me = ap.parse_args(argv), fp.caller()
    detached = os.environ.pop("FLEET_RESTART_DETACHED", None)  # no child may keep it, a waker or a lane it opens neither
    try:
        if a.status:
            return status()
        if a.left_of:
            return left_of(a.left_of)
        if a.held_id:
            x = ((read_rolling() or {}).get("lanes") or {}).get(a.held_id)
            say(x and held_id(a.held_id, x) or "")
            return 0
        if not a.all:
            print("usage: fleet restart --all [--wait 15m] [--batch 4] [--cut NAME[,NAME]] [--dry-run] | --status\n"
                  "one desk: fleet desks restart DESK; the computer: fleet prepare-restart", file=sys.stderr)
            return 2
        if os.path.lexists(fp.record_path()):
            print("FAIL a computer restart is open (%s): fleet restore brings that fleet back first" % fp.record_path(), file=sys.stderr)
            return 1
        if a.dry_run:
            return dry_run(a, me)
        if fp.on():
            print("FAIL %s: fleet resume first, then restart" % fp.describe(fp.read() or {"damaged": "it is being written"}), file=sys.stderr)
            return 1
        read_rolling()  # a damaged one is said here, not in the log
        if me and not detached:
            with fr.only_one():
                pass
            return detach(argv, me)
        return run(a, me)
    except UNREADABLE as e:
        print("FAIL fleet restart could not finish: %s. fleet restart --status says what is down; run it again to go on." % e, file=sys.stderr)
        if me and detached:  # it was promised to hear how this ended
            import fleet_mesh as mesh
            mesh.deliver("fleet", me, "fleet restart --all could not finish: %s. fleet restart --status says where it stands" % str(e)[:300],
                         reopen=False, record_only=bool(roster_row(me).get("launchPending")))
        return 1
    except fr.Damaged as e:
        print("FAIL %s. Nothing was changed. fleet ls shows what runs; move that file away to start over." % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
