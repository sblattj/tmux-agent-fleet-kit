#!/usr/bin/env python3
"""fleet restart [--check] [--fresh]: replace the fleet's tmux server and bring desks and lanes back (issue #404).

  fleet restart          from a plain terminal outside tmux. Shows what it will stop, then asks for the word restart.
  fleet restart --check  (or --dry-run) the same look, then stop: nothing is written, stopped or started
  fleet restart --fresh  after a restart that stopped halfway: stop the server again instead of going on from there

Order: refusals, the plan, a backup, the typed word, the hold (fleet_restart_hold.py), stop the relay agent, stop the old
server and its lane processes, start a new server from this terminal, move pane ids past every recorded one (#388),
`fleet restore` with the lanes that were live, relay agent, end of the hold, wake lanes that got a message meanwhile, then
the pass/fail list. Exit 0 only when no line of that list is a FAIL.

Going on needs no flag. $FLEET_STATE/restart.json keeps the stage, the old and new server (pid and start time), the lanes
that were live, the other tmux servers and whether the relay agent was up. The same command again reads it: on the server
this restart started it only does what is left; with no server it starts one; on any other server it stops that one, after
the typed word. A stop before the old server was touched is undone (hold off, relay agent back).

Why a plain terminal: on macOS, local-network access follows the app that started the tmux server, so a server started
from a lane keeps the old one's problem.

FLEET_RESTART_TEST=DIR (tests only, refused on the default socket or state dir): lifts the terminal and tmux-ancestor
refusals, and waits at a stage while DIR/<stage>.pause exists (DIR/<stage>.reached says it got there). With DIR/others,
only other tmux servers whose command has that text count: tests that run at the same time end theirs.

Python 3.8+ stdlib only.
"""
import fcntl
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_restart_gateway as gateway  # noqa: E402
import fleet_restart_hold as hold  # noqa: E402

LIB = os.path.dirname(os.path.abspath(__file__))
DESK_ROLES = ("route", "decide", "watch", "learn", "auth", "browse", "listen", "outbox", "inbox")
HOLDER = "restart-holder"
MAX_PANE_ID = 100000    # a recorded id above this is not believed
BURN_BATCH = 50         # throwaway panes per tmux call
RESTORE_QUIET = 900     # seconds fleet restore may print nothing (planning alone took over 3 minutes on a big fleet)
RESTORE_MAX = 2 * 3600  # seconds fleet restore may take in all
SETTLE = 20             # seconds the desks and lanes get to show up for the list
AGAIN = "Run fleet restart again: it goes on from there."


class Stop(Exception):
    pass


class Interrupted(Exception):
    pass


def say(text=""):
    try:
        print(text, flush=True)
    except (OSError, ValueError):  # the terminal is gone; the files still tell
        pass


def step(text):
    say("\n== " + text)


def ps_table():
    """{pid: (ppid, command)}"""
    out = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         timeout=30).stdout.decode("utf-8", "replace")
    t = {}
    for ln in out.splitlines():
        f = ln.split(None, 2)
        if len(f) == 3 and f[0].isdigit() and f[1].isdigit():
            t[int(f[0])] = (int(f[1]), f[2])
    return t


def comm(pid):
    return subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=15).stdout.decode("utf-8", "replace").strip()


def proc(pid):
    return {"pid": int(pid), "start": hold.pid_start(pid)}


def asks_permission(screen):
    """A permission prompt that waits for a person: the question on a line of its own with "1. Yes" right under it, so a
    lane that only quotes the words is not one."""
    lines = [re.sub(r"^[\s─-╿]+|[\s─-╿]+$", "", ln) for ln in screen.split("\n")]
    return any(re.match(r"Do you want to .*\?$", ln)
               and any(re.match("(❯|>)?\\s*1\\. Yes", x) for x in lines[i + 1:i + 5]) for i, ln in enumerate(lines))


class Restart:
    def __init__(self, check=False, fresh=False, no_proof=False):
        self.check, self.fresh, self.no_proof = check, fresh, no_proof
        self.state = os.path.realpath(hold.state_dir())
        self.session = os.environ.get("FLEET_TMUX_SESSION") or "fleet"
        self.sock = os.environ.get("FLEET_TMUX_SOCKET") or "default"
        self.sp = os.path.join(os.path.realpath("/tmp"), "tmux-%d" % os.getuid(), self.sock)  # the one socket it acts on
        self.fleet = os.environ.get("FLEET_BIN") or os.path.join(os.path.dirname(LIB), "bin", "fleet")
        self.test = os.environ.get("FLEET_RESTART_TEST") or ""
        self.token = uuid.uuid4().hex
        self.rec, self.before = {}, {}  # this restart's record, and the unfinished one it found
        self.stage = "look"
        self.touched = False            # the old server was stopped, or there was none: from here on a rerun goes on
        self.relay_stopped, self.relay_wait = False, 45
        self.stopping = None            # (the old server, its panes) once kill-server is next
        self.beat_stop = threading.Event()
        self.hold_lock = threading.Lock()
        self.child = None
        # what the new tmux server and its panes inherit: this terminal's environment, without the test seam
        self.env = {k: v for k, v in os.environ.items() if k not in ("FLEET_RESTART_TEST", "FLEET_RESTART_TOKEN")}

    # ------------------------------------------------------------ tmux, roster, processes
    def tm(self, *args):
        """(ok, output) of one tmux call on the fleet's own socket."""
        p = subprocess.run(["tmux", "-S", self.sp] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=60, env=self.env)
        out = p.stdout.decode("utf-8", "replace")
        return p.returncode == 0, out if p.returncode == 0 else p.stderr.decode("utf-8", "replace").strip()

    def server(self):
        ok, out = self.tm("display-message", "-p", "#{pid}")
        if not ok or not out.strip().isdigit():
            ok, out = self.tm("list-sessions", "-F", "#{pid}")  # an old tmux wants a client for display-message
            out = out.split("\n")[0]
        return proc(out.strip()) if ok and out.strip().isdigit() else None

    def panes(self):
        """{pane id: {"pid", "where", "session"}} of every pane that still runs something."""
        ok, out = self.tm("list-panes", "-a", "-F", "#{pane_id} #{pane_pid} #{pane_dead} #{session_name} #{window_name}")
        d = {}
        for ln in out.splitlines() if ok else []:
            f = ln.split(" ", 4)
            if len(f) == 5 and f[2] != "1" and f[1].isdigit():
                d[f[0]] = {"pid": int(f[1]), "where": "%s:%s" % (f[3], f[4]), "session": f[3]}
        return d

    def roster(self):
        return {n: e for n, e in hold.read_json(os.path.join(self.state, "roster.json")).items() if isinstance(e, dict)}

    def script_of(self, name):
        """What the command line of a lane's own pane process ends in (bash STATE/launch/NAME.sh, or an ACP handoff)."""
        return re.compile(r"(?:%s|%s)/(?:launch/%s|acp/%s\.handoff)\.sh(?=$|['\"\s])" % (
            re.escape(self.state), re.escape(hold.state_dir().rstrip("/")), re.escape(name), re.escape(name)))

    def on_server(self, name, e, panes, table):
        """Does this row's pane run this very lane? An id alone can name another lane's pane (#388)."""
        p = panes.get(e.get("pane"))
        return bool(p) and bool(self.script_of(name).search(table.get(p["pid"], (0, ""))[1]))

    def acp_alive(self, name):
        import fleet_mesh
        try:
            return bool(fleet_mesh.acp_alive(name))
        except Interrupted:
            raise
        except Exception:
            return False

    def alive(self, name, e, panes, table):
        return self.on_server(name, e, panes, table) or (e.get("transport") == "acp" and self.acp_alive(name))

    def live_lanes(self):
        """Roster rows that run right now: {name: {"role", "session_id"}}."""
        panes, table = self.panes(), ps_table()
        return {n: {"role": e.get("role") or "worker", "session_id": e.get("session_id") or ""}
                for n, e in self.roster().items()
                if (e.get("status") or "live") == "live" and self.alive(n, e, panes, table)}

    def others(self):
        """The other tmux servers. Only ever listed and compared: the one stop goes by the fleet's socket and pid."""
        own = (self.server() or {}).get("pid")
        only = ""
        if self.test and os.path.exists(os.path.join(self.test, "others")):
            with open(os.path.join(self.test, "others")) as f:
                only = f.read().strip()
        out = []
        for pid, (ppid, cmd) in sorted(ps_table().items()):
            if pid == own or "tmux" not in cmd or only not in cmd:
                continue
            c = os.path.basename(comm(pid))
            if c.startswith("tmux: server") or (sys.platform == "darwin" and ppid == 1 and c == "tmux"):
                out.append(dict(proc(pid), cmd=cmd[:110]))
        return out

    def top_id(self):
        """The highest pane id on record anywhere in the state dir, -1 for none. Stop when it can't be right."""
        top = -1
        for p in glob.glob(os.path.join(glob.escape(self.state), "**", "*.json"), recursive=True):
            try:
                with open(p, errors="replace") as f:
                    for m in re.finditer(r'"[A-Za-z]*[pP]ane[A-Za-z]*"\s*:\s*"%(\d+)"', f.read()):
                        top = max(top, int(m.group(1)))
            except OSError:
                pass
        if top > MAX_PANE_ID:
            raise Stop("the highest recorded pane id is %%%d, which looks wrong" % top)
        return top

    def clashes(self):
        """Live rows whose pane id another row names too: ["A and B (%3)"]."""
        rows = {}
        for n, e in sorted(self.roster().items()):
            if e.get("pane"):
                rows.setdefault(e["pane"], []).append((n, (e.get("status") or "live") == "live"))
        return ["%s (%s)" % (" and ".join(n for n, _ in v), p) for p, v in sorted(rows.items())
                if len(v) > 1 and any(lv for _, lv in v) and p in self.panes()]

    def prompts(self):
        out = []
        for pane, p in self.panes().items():
            ok, screen = self.tm("capture-pane", "-p", "-J", "-t", pane)
            if ok and asks_permission(screen):
                out.append("%s  %s" % (p["where"], pane))
        return out

    def background(self, live):
        """The live Claude lanes whose session says a background command runs (issue #390): it ends with the server."""
        home = os.environ.get("FLEET_CLAUDE_HOME") or os.path.expanduser("~/.claude")
        last = {}
        for f in glob.glob(os.path.join(home, "sessions", "*.json")):
            d = hold.read_json(f)
            t = str(d.get("statusUpdatedAt") or "")
            if t >= last.get(d.get("sessionId"), ("", ""))[0]:
                last[d.get("sessionId")] = (t, d.get("status"))
        return sorted(n for n, e in live.items() if e["session_id"] and last.get(e["session_id"], ("", ""))[1] == "shell")

    def no_prompts(self):
        hit = self.prompts()
        if hit:
            raise Stop("these panes wait on a permission prompt:\n  %s\nAnswer them there (fleet restart never does) and let "
                       "the lanes save their work, then run fleet restart again." % "\n  ".join(hit))

    def run_fleet(self, *args, timeout=90):
        """(rc, output) of one fleet command. Its output goes to a file: a helper it leaves behind can't hold us here."""
        with tempfile.TemporaryFile() as f:
            try:
                rc = subprocess.run([self.fleet] + list(args), stdin=subprocess.DEVNULL, stdout=f, stderr=f, timeout=timeout,
                                    env=self.env).returncode
            except subprocess.TimeoutExpired:
                rc = 124
            f.seek(0)
            return rc, f.read().decode("utf-8", "replace")

    def relay_up(self):
        return os.path.isfile(os.path.join(self.state, "relay.json")) and \
            self.run_fleet("relay", "status")[1].startswith("relay agent: alive")

    def relay_down(self, secs=45):
        """fleet relay stop can return while the agent still finishes its last round."""
        until = time.time() + secs
        while self.relay_up():
            if time.time() > until:
                return False
            time.sleep(0.3)
        return True

    def relay_start(self):
        route = [n for n, e in sorted(self.roster().items()) if e.get("role") == "route"]
        return self.run_fleet("relay", "start", "--parent", route[0] if route else "ROUTE")

    # ------------------------------------------------------------ refusals
    def refusals(self):
        out = []
        if os.environ.get("TMUX"):
            out.append("this shell is inside tmux. Open a plain terminal window and run it there.")
        if os.environ.get("FLEET_ROLE") or os.environ.get("FLEET_NAME"):
            out.append("this shell belongs to a fleet lane or desk. Run it from your own terminal.")
        if sys.platform == "darwin" and os.environ.get("SSH_CONNECTION"):
            out.append("this is an ssh session. Run it in a terminal window on the Mac itself.")
        if os.environ.get("TMUX_TMPDIR"):
            out.append("TMUX_TMPDIR is set, so the socket may not be the fleet's. Unset it.")
        if not self.test:
            table, p = ps_table(), os.getpid()
            while p > 1 and p in table:
                if os.path.basename(comm(p)).startswith("tmux"):
                    out.append("this shell was started by a tmux server (pid %d). Use a plain terminal window." % p)
                    break
                p = table[p][0]
            if not self.check and not sys.stdin.isatty():
                out.append("it asks you to type a word, and there is no terminal to type it in.")
        return out

    def hard_refusals(self):
        """What even --check can't look past."""
        if self.test and (self.sock == "default" or self.state == os.path.realpath(
                os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "fleet"))):
            raise Stop("FLEET_RESTART_TEST is for scratch fleets: it needs its own FLEET_TMUX_SOCKET and FLEET_STATE")
        if "/" in self.sock or self.sock.startswith("."):
            raise Stop("FLEET_TMUX_SOCKET is a name, not a path")
        for c in ("tmux", "jq", "ps"):
            if not shutil.which(c):
                raise Stop("missing command: %s" % c)
        if not self.roster():
            raise Stop("no readable roster with lanes in %s" % self.state)

    # ------------------------------------------------------------ the record and the hold
    def save(self, **kw):
        self.rec.update(kw)
        hold.write_json(hold.run_path(), self.rec)

    def at(self, stage):
        """Enter a stage: the record and the hold name it, then a test may stop us here."""
        self.stage = stage
        self.save(stage=stage)
        self.write_hold()
        self.pause(stage)

    def pause(self, stage):
        if not self.test:
            return
        f = os.path.join(self.test, stage)
        if os.path.exists(f + ".pause"):
            open(f + ".reached", "w").close()
            until = time.time() + 300
            while os.path.exists(f + ".pause") and time.time() < until:
                time.sleep(0.1)

    def write_hold(self):
        with self.hold_lock:
            if not self.beat_stop.is_set():
                hold.write_json(hold.hold_path(), {
                    "owner": self.me, "token": self.token, "since": self.rec["since"], "stage": self.stage,
                    "expiresAt": time.time() + hold.HOLD_SECS, "socket": self.sock})

    def hold_on(self):
        self.me = proc(os.getpid())
        self.write_hold()

        def beat():
            while not self.beat_stop.wait(hold.BEAT_SECS):
                try:
                    self.write_hold()
                except OSError:
                    pass
        threading.Thread(target=beat, daemon=True).start()

    def hold_off(self):
        with self.hold_lock:
            self.beat_stop.set()
            if hold.read_json(hold.hold_path()).get("token") == self.token:
                os.unlink(hold.hold_path())

    def unfinished(self):
        r = hold.read_json(hold.run_path())
        ok = r and not r.get("finishedAt") and r.get("socket") == self.sock and isinstance(r.get("live"), dict) \
            and 0 <= time.time() - hold.num(r.get("since")) < hold.UNFINISHED_SECS
        return r if ok else {}

    def ours(self, cur):
        return bool(cur and self.before.get("new") and cur["pid"] == self.before["new"]["pid"]
                    and hold.same_start(cur["start"], self.before["new"]["start"]))

    def runs_our_lane(self, panes, table):
        lane = re.compile(r"(?:%s|%s)/(?:launch|acp)/" % (re.escape(self.state), re.escape(hold.state_dir().rstrip("/"))))
        return any(lane.search(table.get(p["pid"], (0, ""))[1]) for p in panes.values())

    def not_ours(self, pid):
        return ("server %d on this socket runs no lane of %s, so it is not this fleet's to stop. Look at it: tmux -S %s attach. "
                "If nothing in it is needed, end it yourself: tmux -S %s kill-server. Then run fleet restart again."
                % (pid, self.state, shlex.quote(self.sp), shlex.quote(self.sp)))

    def foreign(self):
        """The Stop for a server that came up on our socket while ours was down: what a rerun really does about it."""
        pid = (self.server() or {}).get("pid")
        if not pid:
            return Stop("something else started a server on this socket and it is gone again. " + AGAIN)
        if self.runs_our_lane(self.panes(), ps_table()):
            return Stop("something else started server %d on this socket, with a lane of this fleet in it. Run fleet restart "
                        "again: it asks for the typed word, then replaces that one." % pid)
        return Stop("something else started a server on this socket: " + self.not_ours(pid))

    # ------------------------------------------------------------ the look
    def decide(self, cur):
        """(what to do about the server: stop | start | keep, why)"""
        if not cur:
            return "start", "no server is running, so there is nothing to stop"
        if not self.before:
            return "stop", "server %d is replaced" % cur["pid"]
        if not self.ours(cur):
            return "stop", "server %d was not started by the restart that stopped halfway, so it is replaced" % cur["pid"]
        if self.fresh:
            return "stop", "server %d is replaced again (--fresh)" % cur["pid"]
        clash = self.clashes()
        if clash:
            return "stop", "server %d is replaced again: roster rows share a live pane id: %s" % (cur["pid"], "; ".join(clash))
        return "keep", "server %d was started by the restart that stopped halfway, so it stays" % cur["pid"]

    def look(self):
        cur = self.server()
        self.before = self.unfinished()
        what, why = self.decide(cur)
        step("what this acts on")
        say("socket   %s" % self.sp)
        say("state    %s" % self.state)
        if self.before:
            say("a restart stopped halfway at %s (stage %s)" % (hold.clock(self.before["since"]), self.before.get("stage")))
        say("plan     %s" % why)
        panes, table, live = self.panes(), ps_table(), self.live_lanes()
        if what == "stop":
            if not self.ours(cur) and not self.runs_our_lane(panes, table):
                raise Stop(self.not_ours(cur["pid"]))
            say("panes that will be stopped:")
            for p, d in panes.items():
                say("  %s  %s" % (d["where"], p))
            bg = self.background(live)
            if bg:
                say("WARN a background command runs in these and ends with the server: %s" % " ".join(bg))
        back = dict(live, **self.before.get("live", {}))
        desks = sorted(n for n, d in back.items() if d["role"] in DESK_ROLES)
        say("desks that come back: %s" % (" ".join(desks) or "those fleet restore finds dead"))
        say("lanes that come back: %s" % (" ".join(sorted(set(back) - set(desks))) or
                                          ("none is live" if cur else "those with an active goal")))
        oth = self.before.get("others") or self.others()
        say("other tmux servers, left alone: %d" % len(oth))
        for o in oth:
            say("  %d %s" % (o["pid"], o["cmd"]))
        up = self.relay_up()
        if os.path.isfile(os.path.join(self.state, "relay.json")):
            say("relay agent: %s" % ("up, comes back" if up or self.before.get("relayWasUp") else "not running, stays off"))
        top = self.top_id()
        say("highest pane id on record: %s" % ("%%%d" % top if top >= 0 else "none"))
        c, done = gateway.load()
        e = gateway.reach(c) if c else None
        say("gateway: %s" % (done[1] if done else "WARN this terminal can't reach its address, so the new server may not "
                             "either: %s" % e if e else "its address answers from this terminal; a model call follows the restart"))
        if what == "stop":
            self.no_prompts()
        return cur, what, oth, top

    # ------------------------------------------------------------ the steps
    def backup(self):
        d = os.path.join(self.state, "archive", "restart-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
        n, base = 1, d
        while os.path.exists(d):
            n += 1
            d = "%s-%d" % (base, n)
        os.makedirs(d)
        for f in ("roster.json", "sides.jsonl", "relay.json", "restart.json"):
            if os.path.isfile(os.path.join(self.state, f)):
                shutil.copy2(os.path.join(self.state, f), d)
        with open(os.path.join(d, "panes.txt"), "w") as f:
            for p, v in self.panes().items():
                f.write("%s %s %d\n" % (v["where"], p, v["pid"]))
        return d

    def confirm(self, what):
        try:
            print("\nType restart to %s: " % ("stop the server above and start a new one" if what == "stop"
                                              else "start a new server and bring the fleet back"), end="", flush=True)
            a = sys.stdin.readline().strip()
        except OSError:
            a = ""
        if a != "restart":
            raise Stop("not confirmed")

    def stop_relay(self):
        if not self.relay_up():
            return
        step("stop the relay agent")
        self.save(relayWasUp=True)
        self.relay_stopped = True
        rc, out = self.run_fleet("relay", "stop")
        if rc != 0 or not self.relay_down():
            self.relay_wait = 0
            raise Stop("the relay agent did not stop: %s" % (out.strip().splitlines() or ["no output"])[-1])
        say("stopped")

    def stop_server(self, cur):
        step("stop server %d" % cur["pid"])
        table = ps_table()
        pids = []
        for p in self.panes().values():  # each pane's wrapper and its CLI
            pids += [p["pid"]] + [q for q, (pp, _) in table.items() if pp == p["pid"]]
        live = dict(self.live_lanes(), **self.rec["live"])
        self.save(live=live, old=self.rec["old"] + [cur], procs=self.rec["procs"] + [proc(p) for p in dict.fromkeys(pids)])
        now = self.server()
        if not now or now["pid"] != cur["pid"]:
            raise Stop("the server changed while we looked. Run fleet restart again.")
        self.stopping = (cur, set(self.panes()))
        self.touched = True
        self.pause("kill")
        ok, err = self.tm("kill-server")
        until = time.time() + 30
        while hold.runs(cur) and time.time() < until:
            time.sleep(0.1)
        if hold.runs(cur):
            raise Stop("server %d is still running 30 s after kill-server %s" % (cur["pid"], "" if ok else err))
        say("stopped")

    def end_old_lanes(self):
        """A CLI can ignore the hang-up, and two copies of one session must never run."""
        self.end(self.rec["procs"])

    def end_half_started(self):
        """A restore that was cut off can leave a lane's pane that no roster row names yet (the row comes last). The next
        restore would start a second copy on the same session, so end that one first."""
        table, rows, procs, panes = ps_table(), self.roster(), [], []
        for pane, p in self.panes().items():
            cmd = table.get(p["pid"], (0, ""))[1]
            n = next((n for n, e in rows.items() if e.get("pane") != pane and e.get("transport") != "acp"
                      and self.script_of(n).search(cmd)), None)
            if n:
                say("%s was only half started (pane %s): ending that copy" % (n, pane))
                procs += [proc(q) for q, (pp, _) in table.items() if q == p["pid"] or pp == p["pid"]]
                panes.append(pane)
        self.save(procs=self.rec["procs"] + procs)  # first, so that a rerun still finds one that ignores the hang-up
        for pane in panes:
            self.tm("kill-pane", "-t", pane)
        self.end(self.rec["procs"])

    def end(self, procs):
        left = [p for p in procs if hold.runs(p)]
        try:
            first = float(os.environ.get("FLEET_STOP_WAIT") or 10)
        except ValueError:
            first = 10
        for sig, secs in ((None, first), (signal.SIGTERM, 10), (signal.SIGKILL, 10)):
            if left and sig:
                say("still running, sending %s: %s" % (sig.name, " ".join(str(p["pid"]) for p in left)))
                for p in left:
                    try:
                        os.kill(p["pid"], sig)
                    except OSError:
                        pass
            until = time.time() + secs
            while left and time.time() < until:
                time.sleep(0.2)
                left = [p for p in left if hold.runs(p)]
            if not left:
                return
        raise Stop("these old lane processes are still running: %s. End them by hand, then run fleet restart again."
                   % " ".join(str(p["pid"]) for p in left))

    def start_server(self):
        step("start the new server from this terminal")
        if self.server():
            raise self.foreign()
        ok, err = self.tm("new-session", "-d", "-s", HOLDER, "-c", os.path.expanduser("~"), "tail -f /dev/null")
        if not ok:
            raise Stop("could not start tmux: %s. %s" % (err, AGAIN))
        if self.tm("list-sessions", "-F", "#{session_name}")[1].split() != [HOLDER]:
            self.tm("kill-session", "-t", "=" + HOLDER)  # ours, opened in somebody else's server
            raise self.foreign()
        self.save(new=self.server())
        say("server %d" % self.rec["new"]["pid"])

    def move_ids(self, pre):
        """#388: a new server counts panes from %0 again, so an old roster row could name a new lane's pane. Use up every
        id on record. The holder moves past them too: its own first pane is %0."""
        step("move pane ids past every recorded one")
        if not self.tm("has-session", "-t", "=" + HOLDER)[0]:
            ok, err = self.tm("new-session", "-d", "-s", HOLDER, "-c", os.path.expanduser("~"), "tail -f /dev/null")
            if not ok:
                raise Stop("no holder session: %s. %s" % (err, AGAIN))
        try:
            top = max(pre, self.top_id())
        except Stop as e:  # it read fine before the server was stopped: go on past the first answer, don't strand the fleet
            top = pre + 500
            say("WARN %s\nUsing %%%d, 500 past the highest id read before the stop." % (e, top))

        def new(n, cmd):
            args = []
            for _ in range(n):
                args += ["new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=%s:" % HOLDER, cmd, ";"]
            ok, out = self.tm(*args[:-1])
            if not ok or not re.match(r"%\d+$", (out.split() or [""])[-1]):
                raise Stop("could not open a throwaway pane: %s. %s" % (out.strip(), AGAIN))
            return int(out.split()[-1][1:])
        cur = new(1, "true")
        while cur < top:
            last, cur = cur, new(min(BURN_BATCH, top - cur), "true")
            if cur <= last:
                raise Stop("pane ids did not move. " + AGAIN)
        keep = new(1, "tail -f /dev/null")
        # a throwaway pane that is still closing has the id of an old row, and fleet restore would take that lane for live
        self.tm("kill-window", "-a", "-t", "%%%d" % keep)
        until = time.time() + 30
        while self.tm("list-panes", "-s", "-t", "=" + HOLDER, "-F", "#{pane_id}")[1].split() != ["%%%d" % keep]:
            if time.time() > until:
                raise Stop("the throwaway panes did not close. " + AGAIN)
            time.sleep(0.1)
        say("highest recorded id: %s   new lanes start after %%%d" % ("%%%d" % top if top >= 0 else "none", keep))

    def restore(self):
        step("fleet restore: desks, then the lanes that were live")
        self.end_half_started()
        log = os.path.join(self.rec["backup"], "restore.log")
        say("The first minutes can print nothing while it plans. Leave it running.\nlog: %s" % log)
        env = dict(self.env, FLEET_RESTART_TOKEN=self.token, FLEET_RESTORE_WAS_LIVE=" ".join(sorted(self.rec["live"])))
        with open(log, "ab") as f, open(log, "rb") as r:
            r.seek(0, 2)
            self.child = subprocess.Popen([self.fleet, "restore"] + (["--no-proof"] if self.no_proof else []),
                                          stdin=subprocess.DEVNULL, stdout=f, stderr=f, env=env, start_new_session=True)
            t0 = quiet = time.time()
            text = b""
            while True:
                rc = self.child.poll()
                new = r.read()
                if new:
                    quiet, text = time.time(), text + new
                    try:
                        sys.stdout.write(new.decode("utf-8", "replace"))
                        sys.stdout.flush()
                    except (OSError, ValueError):
                        pass
                if rc is not None:
                    break
                if time.time() - quiet > RESTORE_QUIET or time.time() - t0 > RESTORE_MAX:
                    self.end_child()
                    raise Stop("fleet restore got stuck (log: %s) and was ended. %s" % (log, AGAIN))
                time.sleep(0.2)
        self.child = None
        self.restore_text, self.restore_rc = text.decode("utf-8", "replace"), rc
        planned = re.findall(r"^(\S+)  desk  ", self.restore_text, re.M)
        self.save(desks=sorted(set(self.rec["desks"]) | set(planned)))
        if rc != 0:
            say("fleet restore exited %d; the list below says what is missing" % rc)

    def end_child(self):
        if self.child and self.child.poll() is None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.child.pid, sig)
                    self.child.wait(timeout=10)
                    break
                except (OSError, subprocess.TimeoutExpired):
                    pass

    # ------------------------------------------------------------ the list
    def why_not(self, name, e):
        """Why fleet restore did not bring this one back, from its own output."""
        lines = self.restore_text.splitlines()
        for i, ln in enumerate(lines):
            if ln == "FAIL %s not restored" % name:
                prev = [x for x in lines[max(0, i - 8):i] if x.startswith("FAIL ")]
                return prev[-1][5:] if prev else "fleet restore could not reopen it"
        m = re.findall(r"^%s  skip  (.*)$" % re.escape(name), self.restore_text, re.M)
        if m and m[-1] not in ("live", "desk live"):
            return "fleet restore skipped it: " + m[-1]
        if re.search(r"^FAIL desks up", self.restore_text, re.M):
            return "the desks did not all come up" if e.get("role") in DESK_ROLES else "fleet restore stopped at the desks"
        if self.restore_rc != 0 and not re.search(r"^== lanes", self.restore_text, re.M):
            return "fleet restore ended early: " + (self.restore_text.strip().splitlines() or ["no output"])[-1][:200]
        return "its process is gone"

    def gone_on_purpose(self, e):
        return not e or (e.get("status") in ("parked", "done") and not e.get("restorePending"))

    def back_command(self, name, e):
        """What brings it back as things stand now: fleet reopen refuses a missing folder, and a row whose pane is open."""
        cmd = "un: fleet reopen %s%s" % (name, "" if e.get("session_id") else " --fresh")
        if e.get("dir") and not os.path.isdir(e["dir"]):
            return "Put %s back, then r%s" % (e["dir"], cmd)
        if e.get("transport") != "acp" and e.get("pane") in self.panes():
            return "Its pane %s is open with something else in it: look, close it if it is not needed, then r%s" % (e["pane"], cmd)
        return "R" + cmd

    def desk_lines(self):
        """The lines about desks and lanes: [(result, text, does running it again help)]"""
        panes, table, rows = self.panes(), ps_table(), self.roster()
        desks = sorted(set(self.rec["desks"]) | {n for n, d in self.rec["live"].items() if d["role"] in DESK_ROLES})
        lanes = sorted(set(self.rec["live"]) - set(desks))
        out, many, bad, noted, up = [], [], [], [], 0
        for n in desks:
            e = rows.get(n) or {}
            if self.gone_on_purpose(e):
                noted.append("%s is parked" % n if e else "%s has no roster row" % n)
                continue
            if not self.alive(n, e, panes, table):
                bad.append(("%s is down: %s. %s" % (n, self.why_not(n, e), self.back_command(n, e)), True))
                continue
            up += 1
            was = (self.rec["live"].get(n) or {}).get("session_id")
            if was and e.get("session_id") != was:
                bad.append(("%s runs, but on another session (%s, it had %s)" % (n, e.get("session_id") or "none yet", was), False))
            copies = self.copies(n, e, table)
            if copies != 1 and e.get("transport") != "acp":
                many.append("%s has %d" % (n, copies))
        for n in lanes:
            e = rows.get(n) or {}
            if e.get("transport") != "acp" and self.on_server(n, e, panes, table) and self.copies(n, e, table) != 1:
                many.append("%s has %d" % (n, self.copies(n, e, table)))
        out.append(("FAIL", "not one process per desk and lane: " + ", ".join(many), False) if many
                   else ("PASS", "one process per desk (%d running) and per lane" % up, False))
        note = " (%s)" % ", ".join(noted) if noted else ""
        out += [("FAIL", "desk " + t, again) for t, again in bad] or \
            [("PASS", "every desk is alive on its own session%s" % note, False)]
        clash = self.clashes()
        out.append(("FAIL", "roster rows share a live pane id: " + "; ".join(clash), True) if clash
                   else ("PASS", "no live pane id is shared between roster rows", False))
        bad, noted, up = [], [], 0
        for n in lanes:
            e = rows.get(n) or {}
            if self.alive(n, e, panes, table):
                up += 1
                if self.rec["live"][n]["session_id"] not in ("", e.get("session_id")):
                    noted.append("%s started fresh from its handoff" % n)
            elif self.gone_on_purpose(e):
                noted.append("%s was parked since" % n if e else "%s was forgotten since" % n)
            else:
                bad.append("%s is not back: %s. %s" % (n, self.why_not(n, e), self.back_command(n, e)))
        note = " (%s)" % ", ".join(noted) if noted else ""
        out += [("FAIL", "lane " + t, True) for t in bad] or \
            [("PASS", "every lane that was live is back: %d of %d%s" % (up, len(lanes), note), False)]
        return out

    def copies(self, name, e, table):
        """Processes that run this desk: its pane wrapper, plus any CLI on its session that is not under that wrapper."""
        script, sid = self.script_of(name), e.get("session_id")
        resumes = re.compile(r"(?:resume|--resume-id|--conversation|--session|-s|-r)[ =]%s(?=$|\s)" % re.escape(sid)) if sid else None
        mine = {p for p, (_, c) in table.items() if script.search(c) or (resumes and resumes.search(c))}

        def under(p):
            for _ in range(64):
                p = table.get(p, (0, ""))[0]
                if p in mine:
                    return True
                if p <= 1:
                    return False
            return False
        return sum(1 for p in mine if not under(p))

    def clean_list(self):
        step("is the restart clean?")
        until = time.time() + SETTLE
        lanes = self.desk_lines()
        while any(r == "FAIL" for r, _, _ in lanes) and time.time() < until:
            time.sleep(1)
            lanes = self.desk_lines()
        out = []
        left = [p["pid"] for p in self.rec["old"] + self.rec["procs"] if hold.runs(p)]
        now, new = self.server(), self.rec["new"]
        if left:
            out.append(("FAIL", "still running from before: %s" % " ".join(map(str, left)), True))
        elif not now or now["pid"] != new["pid"] or not hold.same_start(now["start"], new["start"]):
            out.append(("FAIL", "the server on the socket (%s) is not the one this restart started (%d)"
                        % (now["pid"] if now else "none", new["pid"]), True))
        else:
            out.append(("PASS", "the old server is gone%s, the new one is pid %d" % (
                " (pid %s)" % ", ".join(str(o["pid"]) for o in self.rec["old"]) if self.rec["old"] else
                ": none was running", new["pid"]), False))
        out += lanes
        if self.rec.get("relayWasUp"):
            out.append(("PASS", "the relay agent is back", False) if self.relay_up() else
                       ("FAIL", "the relay agent is not back. Run: fleet relay start --parent ROUTE", True))
        else:
            out.append(("SKIP", "the relay agent was not running before", False))
        gone = ["%d %s" % (o["pid"], o["cmd"]) for o in self.rec["others"] if not hold.runs(o)]
        out.append(("FAIL", "other tmux servers ended meanwhile (fleet restart did not stop them; a finished test's server is "
                    "fine): " + "; ".join(gone), False) if gone else
                   ("PASS", "the other tmux servers are still there (%d)" % len(self.rec["others"]), False))
        for r, t, _ in out:
            say("%s %s" % (r, t))
        r, t = self.gateway_line()
        say("%s %s" % (r, t))
        return out + [(r, t, False)]

    def gateway_line(self):
        c, done = gateway.load()
        if done:
            return done
        say("(asking the gateway for one answer from a pane of the new server, %g s at most)"
            % (c["timeout"] + gateway.CONNECT_SECS))
        with tempfile.TemporaryDirectory(prefix="fleet-restart.") as d:
            out = os.path.join(d, "gateway.json")
            cmd = ["env", "FLEET_OPENCODE_BIN=" + c["opencode"], "FLEET_CONFIG_DIR=" + os.path.dirname(gateway.config_path()),
                   sys.executable, os.path.join(LIB, "fleet_restart_gateway.py"), "probe", out]
            where = HOLDER if self.tm("has-session", "-t", "=" + HOLDER)[0] else self.session
            ok, err = self.tm("new-window", "-d", "-n", "gateway-check", "-t", "=%s:" % where,
                              " ".join(shlex.quote(a) for a in cmd))
            if not ok:
                return "FAIL", "gateway not checked: could not open a pane: %s" % err
            until = time.time() + c["timeout"] + gateway.CONNECT_SECS + 15
            while not os.path.exists(out) and time.time() < until:
                time.sleep(0.2)
            r = hold.read_json(out)
        return r.get("result") or "FAIL", r.get("text") or "the gateway check gave no result in time"

    # ------------------------------------------------------------ the run
    def run(self):
        self.hard_refusals()
        no = self.refusals()
        if no and not self.check:
            raise Stop("\n".join(no))
        if self.check:
            d = hold.active()
            if d and hold.runs(d.get("owner")):
                no.append("a fleet restart is already running (pid %s, stage %s)" % (d["owner"]["pid"], d.get("stage")))
            self.look()
            say()
            for n in no:
                say("a real run would refuse here: " + n)
            say("CHECK %s. Nothing was changed." % ("FAILED" if no else "OK"))
            return 1 if no else 0
        lock = open(os.path.join(self.state, "restart.lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop("another fleet restart is running")
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, self.interrupt)
        cur, what, oth, top = self.look()
        self.rec = dict(self.before) or {"since": time.time(), "socket": self.sock, "live": {}, "desks": [], "old": [],
                                         "procs": [], "others": oth, "new": None, "relayWasUp": False}
        bk = self.backup()
        self.rec["backup"] = bk
        say("\nbackup: %s" % bk)
        if what == "stop" or not self.before:
            self.confirm(what)
            if what == "stop":
                self.no_prompts()  # again: one can come up while the question waits
            if not self.before:
                self.rec["since"] = time.time()
        self.touched = what != "stop"
        self.hold_on()
        if what == "stop":
            self.at("relay")
            self.stop_relay()
            self.at("stop")
            self.stop_server(cur)
        else:
            self.at("relay")
            self.stop_relay()
        if what != "keep":
            self.at("end-old-lanes")
            self.end_old_lanes()
            self.at("start")
            self.start_server()
        self.at("pane-ids")
        self.move_ids(top)
        self.at("restore")
        self.restore()
        self.at("relay-start")
        if self.rec.get("relayWasUp"):
            step("start the relay agent")
            rc, out = (0, "already up") if self.relay_up() else self.relay_start()
            say(out.strip() or "exit %d" % rc)
        self.at("wake")
        self.hold_off()
        desks_up = not any(r == "FAIL" and t.startswith("desk ") for r, t, _ in self.desk_lines())
        if desks_up:
            import fleet_mesh
            for n, how in fleet_mesh.wake_held(self.rec["since"]):
                say("messages waited for %s: %s" % (n, how))
        self.stage = "list"
        self.save(stage="list")
        self.pause("list")
        out = self.clean_list()
        if self.tm("has-session", "-t", "=" + self.session)[0]:
            self.tm("kill-session", "-t", "=" + HOLDER)
        bad = [t for r, t, _ in out if r == "FAIL"]
        again = any(a for r, _, a in out if r == "FAIL")
        self.save(result=["%s %s" % (r, t) for r, t, _ in out], **({} if again else {"finishedAt": time.time()}))
        say("\n%s" % ("RESTART OK" if not bad else "RESTART DONE WITH %d FAIL" % len(bad)))
        if again:
            say("Run fleet restart again to retry what is missing: it goes on from there.")
        say("attach: tmux -S %s attach -t %s" % (shlex.quote(self.sp), shlex.quote(self.session)))
        return 1 if bad else 0

    def interrupt(self, sig, frame):
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)  # once: the way out must not be cut short
        raise Interrupted(signal.Signals(sig).name)

    def give_up(self, why):
        """A stop on the way. Before the old server was touched everything is put back; after that a rerun goes on."""
        self.end_child()
        say("\nSTOP: %s" % why)
        if self.touched and self.stopping and self.stage == "stop":
            cur, panes = self.stopping
            until = time.time() + 5
            while hold.runs(cur) and time.time() < until:
                time.sleep(0.1)
            now = self.server()
            # kill-server was not sent, or did nothing: the old fleet runs on
            self.touched = not (now and now["pid"] == cur["pid"] and panes & set(self.panes()))
        if not self.rec or not hasattr(self, "me"):
            say("Nothing was stopped or changed.")
        elif not self.touched:
            back = True
            if self.relay_stopped:
                # one that was told to stop can still be up for a moment, and only a start lifts the relay's own stop hold
                self.relay_down(self.relay_wait)
                back = self.relay_start()[0] == 0
            self.hold_off()
            if self.before:
                hold.write_json(hold.run_path(), self.before)
            elif os.path.exists(hold.run_path()):
                os.unlink(hold.run_path())
            say("The server was not stopped and the hold is off.%s" % (
                "" if back else " The relay agent was told to stop and could not be started again yet. "
                "When fleet relay status says dead, run: fleet relay start --parent ROUTE"))
        else:
            self.beat_stop.set()
            say("It got to stage %s. %s" % (self.stage, AGAIN))
            if hold.read_json(hold.hold_path()).get("token") == self.token:
                say("Until then messages wait in the inboxes and no lane is started, until %s at the latest."
                    % hold.clock(hold.read_json(hold.hold_path()).get("expiresAt")))


def main(argv):
    if any(a in ("-h", "--help") for a in argv):
        print(__doc__.split("\nOrder:")[0])
        return 0
    bad = [a for a in argv if a not in ("--check", "--dry-run", "--fresh", "--no-proof")]
    if bad:
        print("FAIL unknown argument %s (usage: fleet restart [--check] [--fresh])" % bad[0], file=sys.stderr)
        return 2
    r = Restart(check="--check" in argv or "--dry-run" in argv, fresh="--fresh" in argv, no_proof="--no-proof" in argv)
    try:
        return r.run()
    except Interrupted as e:
        r.give_up("interrupted (%s)" % e)
        return 130
    except KeyboardInterrupt:
        r.give_up("interrupted")
        return 130
    except Stop as e:
        r.give_up(str(e))
        return 1
    except Exception as e:  # whatever it was: never leave without saying where the fleet stands
        r.give_up("%s: %s" % (type(e).__name__, e))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
