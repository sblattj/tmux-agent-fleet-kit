#!/usr/bin/env python3
"""Issue #1137: two fleets under one user on one machine stay apart, each with its own FLEET_STATE, FLEET_CONFIG_DIR,
FLEET_TMUX_SOCKET and UI port (README, "Two fleets on one machine").

Two made-up fleets share one HOME, one LaunchAgents folder and one TMUX_TMPDIR, all in this test's own folder. leaks()
uses a thing in fleet A and looks for it in fleet B: desks, tmux, messages, calls, timers, the start at sign-in, settings
and the UI port. Two whole fleets give none, both ways, also while the other one is stopped or its tmux server is down.
The controls let B share one setting with A, and leaks() has to name what crosses.
No model runs: the CLI is a stub. launchd is never called. Run from a lane, no hub is started and only the ports are compared. Run: python3 test/test_two_fleets_apart.py"""
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, mark_owner, reap_dead_owners  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")
ENTRY = "com.tmux-agent-fleet-kit.login-start"
DESKS = ("DECIDE", "ROUTE")
LANE_REFUSED = "this command can't serve the fleet UI hub: a process above it was launched as role"
ALL = ["calls", "desks", "messages", "settings", "sign-in", "timers", "tmux", "ui"]
STUB = """#!/bin/sh
printf '> '
while [ -d "@ROOT@" ] && kill -0 @TEST@ 2>/dev/null; do sleep 1; done
"""


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def until(what, fn, secs=60):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError("waited %ds for %s" % (secs, what))


class Fleet:
    """One fleet. `like`: settings it shares with another one, by the names of the four settings."""

    def __init__(self, case, name, like=None, share=()):
        self.case, self.name, self.hub, self.live = case, name, None, False
        d = os.path.join(case.root, name)
        self.dir = d
        self.state = like.state if "state" in share else os.path.join(d, "state")
        self.conf = like.conf if "config" in share else os.path.join(d, "config")
        self.sock = like.sock if "socket" in share else "tfa%s-%s" % (name, os.path.basename(case.root)[-8:])
        self.port = like.port if {"port", "state"} & set(share) else free_port()
        for p in (self.state, self.conf, os.path.join(d, "work")):
            os.makedirs(p, exist_ok=True)
        self.env = dict(case.base, FLEET_STATE=self.state, FLEET_CONFIG_DIR=self.conf, FLEET_TMUX_SOCKET=self.sock)
        if "state" not in share:
            with open(os.path.join(self.state, "app.json"), "w") as f:
                json.dump({"ports": {"ui": self.port}}, f)

    def run(self, *argv, **env):
        p = subprocess.run([str(a) for a in argv], env=dict(self.env, **env), cwd=os.path.join(self.dir, "work"),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=240)
        return p.returncode, p.stdout

    def fleet(self, *argv, **env):
        return self.run(FLEET, *argv, **env)

    def ok(self, *argv, **env):
        rc, out = self.fleet(*argv, **env)
        self.case.assertEqual(rc, 0, "%s: fleet %s\n%s" % (self.name, " ".join(map(str, argv)), out))
        return out

    def ui_port(self):
        rc, out = self.run(sys.executable, "-B", "-c", "import fleet_ui; print(fleet_ui.configured_port())",
                           PYTHONPATH=os.path.join(ROOT, "lib"))
        self.case.assertEqual((rc, out), (0, "%d\n" % self.port))
        return int(out)

    def tool(self, verb, **args):
        code = "import json, sys, fleet_mesh as m; print(m.call_tool(sys.argv[1], json.loads(sys.argv[2])))"
        rc, out = self.run(sys.executable, "-B", "-c", code, verb, json.dumps(args), PYTHONPATH=os.path.join(ROOT, "lib"))
        self.case.assertEqual(rc, 0, out)
        return out

    def desks_up(self):
        self.live = True
        self.ok("desks", "up", "--no-proof", "--dir", os.path.join(self.dir, "work"), "--only", "route,decide")

    def rows(self):
        """{desk: (pane, pid, status)} of this fleet's roster."""
        try:
            with open(os.path.join(self.state, "roster.json")) as f:
                return {n: (r.get("pane"), r.get("pid"), r.get("status")) for n, r in json.load(f).items()}
        except FileNotFoundError:
            return {}

    def panes(self):
        """{pane pid} on this fleet's own server."""
        rc, out = self.run("tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{pane_pid}")
        return set(out.split()) if rc == 0 else set()

    def where(self):
        return "%s %s %s" % (self.state, self.conf, self.sock)

    def schedule_runs(self):
        return json.loads(self.fleet("schedule", "status", "--json")[1])["running"]  # exit 1 while it is stopped

    def hub_up(self):
        """Start the hub on this fleet's own port. Returns None, or why it did not start."""
        log = os.path.join(self.dir, "hub.log")
        with open(log, "w") as f:
            hub = subprocess.Popen([FLEET, "ui", "serve"], env=self.env, stdin=subprocess.DEVNULL, stdout=f, stderr=f,
                                   start_new_session=True)
        self.case.addCleanup(self.end_hub, hub)
        until("the hub of " + self.name, lambda: hub.poll() is not None or self.fleet("ui", "url")[0] == 0)
        if hub.poll() is not None:
            with open(log) as f:
                return f.read()
        self.hub = hub

    @staticmethod
    def end_hub(hub):
        if hub.poll() is None:
            hub.send_signal(signal.SIGTERM)
            try:
                hub.wait(15)
            except subprocess.TimeoutExpired:
                hub.kill()
                hub.wait(15)

    def stop(self):
        """Everything this fleet runs, stopped the way a person does it."""
        if self.hub:
            self.end_hub(self.hub)
            self.hub = None
        self.fleet("schedule", "stop")
        if self.live:
            for desk in DESKS:
                self.fleet("stop", desk)

    def look(self):
        """What another fleet must never change: files by content, and what runs."""
        files = {}
        for top in (self.conf, os.path.join(self.state, "inbox"), os.path.join(self.state, "launch")):
            for d, _, names in os.walk(top):
                for n in names:
                    if n.endswith((".jsonl", ".sh", ".toml")):
                        with open(os.path.join(d, n), "rb") as f:
                            files[os.path.join(d, n)] = hashlib.sha256(f.read()).hexdigest()
        return {"files": files, "rows": self.rows(), "panes": self.panes(), "schedule": self.schedule_runs(),
                "sign-in": self.fleet("login-start", "status")[1].splitlines()[0],  # the next lines name other fleets
                "ui": self.fleet("ui", "url")[1],
                "calls": re.sub(r"asked \w+ ago", "asked", self.tool("decision_list"))}


class TwoFleets(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        reap_dead_owners("/tmp/tfa-*", "tfa")
        reap_dead_owners("/tmp/fleet-lt-%d/@tfa*" % os.getuid())
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="tfa-", dir="/tmp"))
        mark_owner(self.root)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.tmux_dir = os.path.join(self.root, "t")
        os.makedirs(self.tmux_dir)
        old = {k: os.environ.get(k) for k in ("TMUX_TMPDIR", "TMUX", "TMUX_PANE")}

        def back():
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
        self.addCleanup(back)
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        os.environ["TMUX_TMPDIR"] = self.tmux_dir  # where kill_own_tmux looks; `default` in there is this test's own too
        stub = os.path.join(self.root, "claude")
        with open(stub, "w") as f:
            f.write(STUB.replace("@ROOT@", self.root).replace("@TEST@", str(os.getpid())))
        os.chmod(stub, 0o755)
        self.job, self.jobs = os.path.join(self.root, "job"), os.path.join(self.root, "jobs")  # what the timers run
        with open(self.job, "w") as f:
            f.write('#!/bin/sh\necho "$FLEET_STATE $FLEET_CONFIG_DIR $FLEET_TMUX_SOCKET" >> "%s"\n' % self.jobs)
        os.chmod(self.job, 0o755)
        self.agents = os.path.join(self.root, "LaunchAgents")
        self.base = no_host_tick({"PATH": os.environ["PATH"], "LC_ALL": "en_US.UTF-8"}, self.root)
        self.base.update(TMUX_TMPDIR=self.tmux_dir, TMPDIR=self.root, PYTHONDONTWRITEBYTECODE="1", FLEET_CLAUDE_BIN=stub,
                         FLEET_LAUNCH_AGENTS_DIR=self.agents, FLEET_LOGIN_START_SYSTEM="Darwin", FLEET_STOP_WAIT="0",
                         FLEET_SIDE_WATCH_SPAWN="0", FLEET_LAUNCHCTL="/usr/bin/false")
        self.base.pop("FLEET_ROLES_FILE")  # each fleet reads the roles.toml in its own config folder

    def pair(self, share=()):
        a = Fleet(self, "a")
        b = Fleet(self, "b", like=a, share=share)
        for f in (a, b):
            lanes = "/tmp/fleet-lt-%d/@%s" % (os.getuid(), f.sock)  # its lanes' private tmux folders
            os.makedirs(lanes, mode=0o700, exist_ok=True)
            guard_own_tmux(f.sock, self.tmux_dir, [self.root, lanes])
            self.addCleanup(shutil.rmtree, lanes, ignore_errors=True)
            self.addCleanup(kill_own_tmux, f.sock)
        for f in (a, b):
            self.addCleanup(f.stop)
        return a, b

    def leaks(self, a, b):
        """Use each thing in A; what of it shows up in B, by name."""
        found, mark = set(), "mark-%s-%s" % (a.name, os.urandom(4).hex())
        with open(os.path.join(a.conf, "roles.toml"), "w") as f:
            f.write('[model]\nworker = "%s"\n' % mark)
        self.assertIn(mark, a.ok("roles", "show"))
        if mark in b.ok("roles", "show"):
            found.add("settings")

        rows = b.rows()
        if a.live:
            a.ok("stop", "ROUTE")
        a.desks_up()
        self.assertEqual({n: r[2] for n, r in a.rows().items()}, {d: "live" for d in DESKS})
        if b.rows() != rows:
            found.add("desks")
        self.assertTrue(a.panes())
        if a.panes() & b.panes():
            found.add("tmux")

        a.tool("peer_send", to="DECIDE", text=mark, **{"from": "ROUTE"})
        self.assertIn(mark, a.tool("peer_inbox", name="DECIDE", all=True))
        if mark in b.tool("peer_inbox", name="DECIDE", all=True):
            found.add("messages")
        a.tool("decision_open", question="Which colour for %s?" % mark, summary="Pick a colour for %s." % mark,
               options=["blue (rec)", "red"], **{"from": "ROUTE"})
        self.assertIn(mark, a.tool("decision_list"))
        if mark in b.tool("decision_list"):
            found.add("calls")

        before = b.schedule_runs()
        a.ok("schedule", "start", FLEET_BIN=self.job)
        until("the schedule of " + a.name, a.schedule_runs)
        until("a job of " + a.name, lambda: a.where() in self.ran())
        if b.schedule_runs() != before or (before and a.state == b.state):
            found.add("timers")
        was = b.ok("login-start", "status").splitlines()[0]  # below it: a line that names the other fleet's entry
        a.ok("login-start", "on")
        self.assertIn("login-start: on", a.ok("login-start", "status"))
        if b.ok("login-start", "status").splitlines()[0] != was:
            found.add("sign-in")

        began = time.monotonic()
        why = None if a.hub else a.hub_up()
        if why and LANE_REFUSED in why:  # the kit lets no lane serve a hub (#1034): compare the ports they would take
            self.assertNotEqual(os.environ.get("TAFK_REQUIRE_HUBS"), "1", "both hubs must run here: " + why)
            print("\n  NOTE run from a lane, so no hub was started: only the two ports are compared")
            if a.ui_port() == b.ui_port():
                found.add("ui")
            return sorted(found)
        self.assertIsNone(why)
        why = None if b.hub else b.hub_up()
        if why:
            self.assertIn("can't listen on", why)  # the port is taken; any other reason is a broken test
            found.add("ui")
        elif a.ok("ui", "url") == b.ok("ui", "url"):
            found.add("ui")
        else:
            # TIME: the tests workflow prints these lines of a green run too
            print("\nTIME %.1fs both hubs answered, on %d and %d" % (time.monotonic() - began, a.port, b.port))
        return sorted(found)

    def test_nothing_crosses_and_one_can_stop(self):
        a, b = self.pair()
        self.assertEqual(self.leaks(a, b), [], "of A in B")
        self.assertEqual(self.leaks(b, a), [], "of B in A")
        for f in (a, b):  # each entry starts its own fleet
            self.assertIn(f.state, [e["EnvironmentVariables"]["FLEET_STATE"] for e in self.entries()])
        self.assertEqual(len(self.entries()), 2)

        self.assertEqual(self.ran(), {a.where(), b.where()})
        was = b.look()
        self.assertEqual(was["schedule"], True)
        entry = [e for e in self.entries() if e["EnvironmentVariables"]["FLEET_STATE"] == b.state]
        a.stop()
        a.ok("login-start", "off")
        self.assertEqual(b.look(), was, "A stopped")
        self.assertEqual(self.entries(), entry)
        self.assertIn("login-start: off", a.ok("login-start", "status"))

        kill_own_tmux(a.sock)
        self.assertEqual(b.look(), was, "A's tmux server is down")
        self.assertIn("tmux -L " + a.sock, a.ok("tmux-socket"))
        self.assertFalse(a.panes())
        self.assertEqual(self.leaks(b, a), [], "of B in A, whose tmux server is down")

    def ran(self):
        """The fleets the timers' jobs ran for."""
        try:
            with open(self.jobs) as f:
                return set(f.read().splitlines())
        except FileNotFoundError:
            return set()

    def entries(self):
        out = []
        for n in sorted(os.listdir(self.agents)):
            with open(os.path.join(self.agents, n), "rb") as f:
                out.append(plistlib.load(f))
            self.assertEqual(out[-1]["Label"] + ".plist", n)
        return out

    def control(self, share, want):
        a, b = self.pair(share)
        self.assertEqual(self.leaks(a, b), want)

    def test_control_same_state_folder(self):
        self.control(("state",), ["calls", "desks", "messages", "sign-in", "timers", "ui"])

    def test_control_same_config_folder(self):
        self.control(("config",), ["settings"])

    def test_control_same_socket(self):
        self.control(("socket",), ["tmux"])

    def test_control_same_port(self):
        self.control(("port",), ["ui"])

    def test_control_all_the_same(self):
        self.control(("state", "config", "socket", "port"), ALL)

    def test_the_socket_name_alone_can_find_another_fleet(self):
        """FLEET_TMUX_SOCKET_NAME is only the name to try: with no server on it, a default-socket server that holds a
        session of the same name is taken. FLEET_TMUX_SOCKET is used as given."""
        a = Fleet(self, "a")
        guard_own_tmux("default", self.tmux_dir, [self.root])
        self.addCleanup(kill_own_tmux, "default")
        subprocess.run(["tmux", "-L", "default", "-f", "/dev/null", "new-session", "-d", "-s", "fleet", self.base["FLEET_CLAUDE_BIN"]],
                       env=self.base, check=True)
        env = {k: v for k, v in a.env.items() if k != "FLEET_TMUX_SOCKET"}
        a.env = dict(env, FLEET_TMUX_SOCKET_NAME=a.sock)
        self.assertIn("tmux socket: the default socket", a.ok("tmux-socket"))
        a.env = dict(env, FLEET_TMUX_SOCKET=a.sock)
        self.assertIn("tmux -L " + a.sock, a.ok("tmux-socket"))

    def lane_dir(self, f, **env):
        """The private tmux folder a lane named DECIDE gets, from its launch script. Nothing is started."""
        rc, out = f.fleet("launch", "--role", "decide", "--dry-run", "DECIDE", "prompt", "Wait.", **env)
        self.assertEqual(rc, 0, out)
        found = [ln.split("=", 1)[1] for ln in out.splitlines() if "export FLEET_LANE_TMUX_DIR=" in ln]
        self.assertEqual(len(found), 1, out)
        return found[0]

    def test_same_lane_name_has_its_own_tmux_folder(self):
        a, b = Fleet(self, "a"), Fleet(self, "b")
        first = "/tmp/fleet-lt-$(id -u)/DECIDE"
        self.assertEqual(self.lane_dir(a, FLEET_TMUX_SOCKET="fleet"), first)  # one fleet: as it always was
        self.assertEqual(len({first, self.lane_dir(a), self.lane_dir(b)}), 3)

    def test_sign_in_entry_of_one_fleet_and_of_another(self):
        a, b = Fleet(self, "a"), Fleet(self, "b")
        name = os.path.join(self.agents, ENTRY + ".plist")
        a.ok("login-start", "on")
        self.assertEqual(os.listdir(self.agents), [ENTRY + ".plist"])  # one fleet: the file it always was
        with open(name, "rb") as f:
            mine = f.read()
        self.assertIn("login-start: off", b.ok("login-start", "status"))
        b.ok("login-start", "off")
        b.ok("login-start", "on")
        b.ok("login-start", "on")
        self.assertEqual(len(self.entries()), 2)
        with open(name, "rb") as f:
            self.assertEqual(f.read(), mine)
        a.ok("login-start", "off")
        self.assertIn("login-start: on", b.ok("login-start", "status"))
        a.ok("login-start", "on")
        b.ok("login-start", "off")
        with open(name, "rb") as f:
            self.assertEqual(f.read(), mine)
        self.assertEqual(len(self.entries()), 1)

    def test_a_fleet_whose_state_folder_moved_hears_of_its_old_entry(self):
        old, new = Fleet(self, "a"), Fleet(self, "b")
        old.ok("login-start", "on")
        self.assertNotIn("another entry", old.ok("login-start", "status"))
        for what in ("status", "on", "status", "off"):
            out = new.ok("login-start", what)
            self.assertIn("another entry starts the fleet in " + old.state, out)
            self.assertIn("FLEET_STATE=%s fleet login-start off" % old.state, out)
        third = Fleet(self, "c")  # a fleet with an entry of its own name moves: that one is named too
        new.ok("login-start", "on")
        self.assertIn("another entry starts the fleet in " + new.state, third.ok("login-start", "status"))
        new.ok("login-start", "off")
        old.ok("login-start", "off")
        self.assertNotIn("another entry", new.ok("login-start", "status"))

    def test_off_removes_both_entries_of_folders_that_became_one(self):
        a, b = Fleet(self, "a"), Fleet(self, "b")
        a.ok("login-start", "on")
        b.ok("login-start", "on")
        shutil.rmtree(a.state)
        os.symlink(b.state, a.state)
        b.ok("login-start", "off")
        self.assertEqual(self.entries(), [])

    def test_sign_in_entry_of_a_fleet_that_is_gone_is_taken_over(self):
        a, b = Fleet(self, "a"), Fleet(self, "b")
        a.ok("login-start", "on")
        shutil.rmtree(a.state)
        self.assertIn("login-start: off", b.ok("login-start", "status"))
        self.assertIn("it replaces the entry of a fleet whose folder is not there: " + a.state, b.ok("login-start", "on"))
        self.assertEqual([e["EnvironmentVariables"]["FLEET_STATE"] for e in self.entries()], [b.state])


if __name__ == "__main__":
    unittest.main(verbosity=2)
