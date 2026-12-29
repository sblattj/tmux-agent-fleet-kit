#!/usr/bin/env python3
"""A DECIDE session the kit does not register as the live desk (issue #824). Stdlib only; needs tmux.

The desk here is a pane on the test's own tmux socket, tagged @fleet-desk decide, running a stub CLI: python3 started
through a symlink named `claude`, so ps shows the command name `claude` the way it shows a real desk's. The roster's
DECIDE row still names the pid of a session that is gone, as after a hand-run resume outside `fleet desks up`. The stub
runs each command a test hands it as its own child, so the command's process ancestry is the desk's.

Red on v1.0.27: status says `waiting` and no reason, neither refusal names a repair, doctor and tick say nothing, and
`fleet desks adopt` does not exist. Green: each says what is wrong and how to fix it, adopt registers the pane's CLI
(refusing two candidates, a lane role and the desk itself), and after it the desk previews and peer_sends again.
"""
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import FLEET, HERE, LivingBase  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

MESH = str(HERE.parent / "lib" / "fleet_mesh.py")
ADOPT = "fleet desks adopt DECIDE"
# what a work copy says when it reads the real records (#1140); status() takes only this exact line off its JSON
NOTICE = ("fleet: FLEET_REAL_RECORDS=read: this copy of the kit (%s) reads the fleet's real records (%s) and writes nothing there.\n"
          % (HERE.parent, os.path.realpath(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local/state/fleet"))))
SID = "5f0c1d2e-aaaa-bbbb-cccc-0123456789ab"

# The stub CLI: runs req-N.json ({argv, env, input}) as its own child, writes out-N, then rc-N.
RUNNER = r'''
import json, os, subprocess, sys, time
d = sys.argv[1]
with open(os.path.join(d, "pid.tmp"), "w") as f:
    f.write(str(os.getpid()))
os.replace(os.path.join(d, "pid.tmp"), os.path.join(d, "pid"))
n = 0
while True:
    req = os.path.join(d, "req-%d.json" % n)
    if not os.path.exists(req):
        time.sleep(0.05)
        continue
    r = json.load(open(req))
    try:
        p = subprocess.run(r["argv"], env=r["env"], input=r.get("input"), stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=150)
        out, rc = p.stdout, p.returncode
    except subprocess.TimeoutExpired:
        out, rc = "timeout", 124
    open(os.path.join(d, "out-%d" % n), "w").write(out)
    with open(os.path.join(d, "rc.tmp"), "w") as f:
        f.write(str(rc))
    os.replace(os.path.join(d, "rc.tmp"), os.path.join(d, "rc-%d" % n))
    n += 1
'''


def stub_python():
    """The python the `claude` stub links to. A macOS framework build's bin/python3 re-execs the binary inside its
    Python.app bundle, and ps then shows that name, not the link's (#824); linking that bundle binary itself runs
    the same interpreter under the link's name."""
    app = os.path.join(sys.base_prefix, "Resources", "Python.app", "Contents", "MacOS", "Python")
    if sys.platform == "darwin" and os.access(app, os.X_OK):
        return app
    return shutil.which("python3")


def wait_for(path, secs=60):
    due = time.monotonic() + secs
    while not path.exists():
        if time.monotonic() > due:
            raise AssertionError("timed out waiting for %s" % path)
        time.sleep(0.05)


class UnregisteredDesk(LivingBase):
    def setUp(self):
        reap_dead_owners("/tmp/urd.*")  # #913
        super().setUp()
        self.sock = self.env["FLEET_TMUX_SOCKET"]
        # under /tmp: a socket path over 104 bytes fails on macOS, and the base's TMUX_TMPDIR sits in a long TMPDIR
        self.env["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="urd.", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.env["TMUX_TMPDIR"], True)
        guard_own_tmux(self.sock, self.env["TMUX_TMPDIR"], [self.env["TMUX_TMPDIR"]])  # #913
        self.addCleanup(self.kill_tmux)
        # adopt and the hint in a refusal look at the Claude folder of every running process, also of one that has it in
        # the fleet's real records: a work copy may only look there (#1140)
        self.env["FLEET_REAL_RECORDS"] = "read"
        (self.root / "bin").mkdir()
        os.symlink(stub_python(), self.root / "bin" / "claude")
        (self.root / "runner.py").write_text(RUNNER)
        self.reqs = {}
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.roster({"DECIDE": {"name": "DECIDE", "role": "decide", "mode": "desk", "cli": "claude", "status": "live",
                                "pid": dead.pid, "pane": "%999", "session_id": SID, "at": "2026-01-01T00:00:00Z"},
                     "ROUTE": {"name": "ROUTE", "role": "route", "mode": "desk", "cli": "claude", "status": "live",
                               "pane": None}})
        self.desk_pane = self.start_pane("desk", tag="decide")
        # The stub must show as `claude` in ps, as a real desk does. Linux ps shows the symlink's name. A macOS
        # framework python's bin/python3 re-execs Python.app, so stub_python() links that binary itself; where ps
        # still shows another name, the case can't be built here.
        comm = subprocess.run(["ps", "-o", "comm=", "-p", (self.root / "pane-desk" / "pid").read_text()],
                              stdout=subprocess.PIPE, text=True).stdout.strip()
        if os.path.basename(comm) != "claude":
            self.skipTest("ps shows the stub CLI as %r, not claude, on this system" % comm)
        self.ready("d1")

    # ---- helpers

    def kill_tmux(self):
        """kill_own_tmux on this test's own -L server, under this test's TMUX_TMPDIR (it reads os.environ)."""
        with mock.patch.dict(os.environ, {"TMUX_TMPDIR": self.env["TMUX_TMPDIR"]}):
            os.environ.pop("TMUX", None)
            kill_own_tmux(self.sock)

    def tm(self, *args):
        return subprocess.run(["tmux", "-L", self.sock] + list(args), env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=30)

    def roster(self, rows):
        path = self.state / "roster.json"
        d = json.loads(path.read_text()) if path.exists() else {}
        d.update(rows)
        path.write_text(json.dumps(d))

    def start_pane(self, label, tag=None, extra=()):
        d = self.root / ("pane-" + label)
        d.mkdir()
        cmd = " ".join([str(self.root / "bin" / "claude"), str(self.root / "runner.py"), str(d)] + list(extra))
        verb = ["new-session", "-d", "-s", "t"] if not self.tm("has-session", "-t", "t").returncode == 0 \
            else ["split-window", "-t", "t"]
        pane = self.tm(*verb, "-P", "-F", "#{pane_id}", cmd).stdout.strip()
        self.assertRegex(pane, r"^%\d+$")
        if tag:
            self.tm("set-option", "-p", "-t", pane, "@fleet-desk", tag)
        wait_for(d / "pid")
        self.reqs[pane] = (d, 0)
        return pane

    def in_pane(self, pane, argv, inp=None, **env):
        """Run argv as a child of the pane's stub CLI; (rc, output)."""
        d, n = self.reqs[pane]
        e = {k: v for k, v in dict(self.env, **env).items() if v is not None}
        (d / "req.tmp").write_text(json.dumps({"argv": argv, "env": e, "input": inp}))
        os.replace(d / "req.tmp", d / ("req-%d.json" % n))  # #929: the runner never reads a half-written request
        self.reqs[pane] = (d, n + 1)
        wait_for(d / ("rc-%d" % n), 160)
        return int((d / ("rc-%d" % n)).read_text()), (d / ("out-%d" % n)).read_text()

    def as_human(self, *args, **env):
        """A fleet command from the human's own shell: a detached parent with no lane above it."""
        return self.as_who("human", *args, **env)

    def as_who(self, mode, *args, **env):
        """A fleet command under fleet_as.py MODE (lane:ROLE:NAME puts a live roster row above it, then removes it)."""
        p = subprocess.run([sys.executable, str(HERE / "fleet_as.py"), mode, "--", FLEET] + list(args),
                           env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           timeout=120)
        return p.returncode, p.stdout

    def status(self):
        out = self.fleet("status", "--json")
        return json.loads(out[len(NOTICE):] if out.startswith(NOTICE) else out)

    def peer_send(self, pane):
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "peer_send", "arguments": {"to": "ROUTE", "text": "desk check"}}}]
        rc, out = self.in_pane(pane, [sys.executable, MESH, "serve"], "".join(json.dumps(r) + "\n" for r in reqs),
                               FLEET_WAKE_SPAWN="0")
        res = [json.loads(ln) for ln in out.splitlines() if ln.startswith("{")][-1]["result"]
        return res["isError"], res["content"][0]["text"]

    def warns(self):
        out = subprocess.run([FLEET, "tick"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, timeout=120).stdout
        doc = subprocess.run([FLEET, "doctor", "install", "--json"], env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, timeout=120).stdout
        items = [i for i in json.loads(doc)["items"] if i["kind"] == "desk-pane"]
        return [ln for ln in out.splitlines() if ln.startswith("WARN DECIDE")], items

    # ---- the case

    def test_unregistered_desk_says_why_and_adopt_repairs_it(self):
        # 1. status: the waiting draft says what it waits on, and that the desk pane is not registered
        entry = next(e for e in self.status()["drafts"] if e["id"] == "d1")
        text = self.fleet("status")
        print("verdict status before adopt: %r" % text)
        self.assertEqual(entry["state"], "waiting")
        self.assertIn("preview by DECIDE", entry.get("waitsOn", ""))
        self.assertIn("does not register", entry.get("waitsOn", ""))
        self.assertIn(ADOPT, text)

        # 2. preview from the desk's own pane is refused, naming the repair
        rc, out = self.in_pane(self.desk_pane, [FLEET, "outbox", "preview", "d1"])
        print("verdict preview before adopt: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("requires the live DECIDE desk", out)
        self.assertIn(ADOPT, out)

        # 3. peer_send from the desk's own pane is refused, naming the repair
        err, text = self.peer_send(self.desk_pane)
        print("verdict peer_send before adopt: isError=%s %r" % (err, text))
        self.assertTrue(err)
        self.assertIn("not a fleet lane", text)
        self.assertIn("fleet desks adopt", text)

        # 4. tick and doctor warn
        ticks, items = self.warns()
        print("verdict tick/doctor before adopt: %r %r" % (ticks, items))
        self.assertTrue(ticks and self.desk_pane in ticks[0] and ADOPT in ticks[0], ticks)
        self.assertEqual([i["fix"] for i in items], [ADOPT])

        # 5. adopt refuses: a lane role, the desk itself, two candidates
        rc, out = self.as_human("desks", "adopt", "DECIDE", FLEET_ROLE="worker")
        print("verdict adopt as a worker: rc=%d %r" % (rc, out))
        self.assertNotEqual(rc, 0)
        rc, out = self.in_pane(self.desk_pane, [FLEET, "desks", "adopt", "DECIDE"])
        print("verdict adopt from the desk itself: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("never adopts itself", out)
        other = self.start_pane("other", extra=["--resume", SID])
        rc, out = self.as_human("desks", "adopt", "DECIDE")
        print("verdict adopt with two candidates: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("2 panes could be DECIDE", out)
        self.assertIn(other, out)
        self.assertNotIn("adopted", json.dumps(json.loads((self.state / "roster.json").read_text())["DECIDE"]))
        self.tm("kill-pane", "-t", other)

        # a worker lane above the caller with FLEET_ROLE unset: the process ancestry refuses it, not just the role guard
        rc, out = self.as_who("lane:worker:W-ADOPT", "desks", "adopt", "DECIDE")
        print("verdict adopt from a worker lane, FLEET_ROLE unset: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn("only ROUTE or the human adopts a desk", out)
        self.assertNotIn("adopted", json.dumps(json.loads((self.state / "roster.json").read_text())["DECIDE"]))

        # a pane tagged decide whose CLI is another live lane's registered session is never a candidate
        held = self.start_pane("held", tag="decide")
        self.roster({"W-HELD": {"name": "W-HELD", "role": "worker", "cli": "claude", "status": "live", "pane": held,
                                "pid": int((self.root / "pane-held" / "pid").read_text())}})

        # 6. adopt by ROUTE: registered without a restart
        rc, out = self.as_human("desks", "adopt", "DECIDE", "--dry-run")
        print("verdict adopt --dry-run beside another lane's decide-tagged pane: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 0, out)
        self.assertIn("would adopt", out)
        self.assertIn(self.desk_pane, out)
        self.assertNotIn(held, out)
        rc, out = self.as_who("lane:route:RT-ADOPT", "desks", "adopt", "DECIDE")
        print("verdict adopt by a ROUTE lane: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 0, out)
        row = json.loads((self.state / "roster.json").read_text())["DECIDE"]
        pid = int((self.root / "pane-desk" / "pid").read_text())
        self.assertEqual((row["pid"], row["pane"], row["adopted"]["pid"]), (pid, self.desk_pane, pid))
        rc, out = self.as_human("desks", "adopt", "DECIDE")
        self.assertEqual(rc, 0, out)
        self.assertIn("already registered", out)

        # 7. the desk previews, peer_sends, and nothing warns
        rc, out = self.in_pane(self.desk_pane, [FLEET, "outbox", "preview", "d1"])
        print("verdict preview after adopt: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 0, out)
        number = json.loads(out)["number"]
        entry = next(e for e in self.status()["drafts"] if e["id"] == "d1")
        self.assertEqual(entry["number"], number)
        self.assertNotIn("does not register", json.dumps(entry))
        err, text = self.peer_send(self.desk_pane)
        print("verdict peer_send after adopt: isError=%s %r" % (err, text))
        self.assertFalse(err, text)
        rows = [json.loads(x) for x in (self.state / "inbox" / "ROUTE.jsonl").read_text().splitlines()]
        self.assertEqual([(r["from"], r["text"]) for r in rows], [("DECIDE", "desk check")])
        ticks, items = self.warns()
        print("verdict tick/doctor after adopt: %r %r" % (ticks, items))
        self.assertEqual((ticks, items), ([], []))

    def test_preview_outside_any_pane_names_the_repair(self):
        rc, out = self.as_human("outbox", "preview", "d1", FLEET_ROLE="decide")
        print("verdict preview with FLEET_ROLE=decide and no desk above: rc=%d %r" % (rc, out))
        self.assertEqual(rc, 1)
        self.assertIn(ADOPT, out)


if __name__ == "__main__":
    unittest.main()
