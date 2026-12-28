"""A scratch fleet for the pr-lanes tests: real bin/fleet, made-up state, and stand-ins for the launcher, codex and gh."""
import http.server
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "bin" / "fleet"
GOAL = ROOT / "bin" / "fleet-goal"
ONE, TWO, THREE = "example/one#1", "example/one#2", "example/two#3"
OUTSIDE = "example/outside#4"
SHA, NEXT = "a" * 40, "b" * 40
AUTHORED, REVIEWED = "prs-authored", "prs-reviewed"

# Records each launch and writes the roster row the real launcher writes. `reopen` is the kit's own. The row says codex,
# whose wake a stand-in takes, or opencode once opencode() has put up a server for that one's.
LAUNCHER = r'''#!/usr/bin/env python3
import fcntl, json, os, sys, time, uuid
from pathlib import Path
s = Path(os.environ["FLEET_STATE"])
args = sys.argv[1:]
if args[0] == "reopen":
    os.execv(os.environ["REAL_FLEET"], [os.environ["REAL_FLEET"]] + args)
with (s / "fake.log").open("a") as f:
    f.write(json.dumps({"args": args, "role": os.environ.get("FLEET_ROLE"), "name": os.environ.get("FLEET_NAME")}) + "\n")
if args[0] != "launch":
    sys.exit(0)
if (s / "launch-wait").exists():
    (s / "launch-ready").touch()
    end = time.monotonic() + 15
    while (s / "launch-wait").exists() and time.monotonic() < end:
        time.sleep(.02)
name, mode, what = args[-3:]
fail = [p for p in (s / "launch-fail", s / ("launch-fail-" + name)) if p.exists()]
if fail:
    sys.stderr.buffer.write(fail[0].read_bytes() + b"\n")
    sys.exit(1)
with (s / "fake.lock").open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    path = s / "roster.json"
    roster = json.loads(path.read_text())
    row = roster.get(name) or {}
    row.update(name=name, cli="codex", role="worker", mode=mode, status="live",
               session_id=what if mode == "resume" else str(uuid.uuid4()))
    if (s / "opencode-port").exists() and "--cli" in args and args[args.index("--cli") + 1] == "opencode":
        row.update(cli="opencode", port=int((s / "opencode-port").read_text()))
    if "--dir" in args:
        row["dir"] = args[args.index("--dir") + 1]
    if mode == "goal" and what.endswith(".cond.txt"):
        row["goalFile"] = what[:-len(".cond.txt")] + ".goal.json"
    roster[name] = row
    tmp = s / "roster.tmp"
    tmp.write_text(json.dumps(roster))
    tmp.replace(path)
'''

CODEX = r'''#!/bin/sh
test ! -f "$FLEET_STATE/reject-wakes" || { echo "fixture rejected wake" >&2; exit 1; }
printf '%s\n' "$*" >> "$FLEET_STATE/transport"
'''

# Any gh call that gets here was let through.
GH = r'''#!/bin/sh
printf '%s\n' "$*" >> "$FLEET_STATE/gh-calls"
'''

# Loaded by every python process of one command. In the pr-lanes process it kills itself right before its Nth change to
# the state or its Nth child process, so each N is a crash between two steps.
KILLER = r'''
import os, signal, sys
def arm():
    n, state = int(os.environ["KILL_AT"]), os.path.realpath(os.environ["FLEET_STATE"])
    seen = [0]
    def hook(event, args):
        if event == "open":
            path, mode, flags = args
            if not isinstance(path, str) or not (flags or 0) & (os.O_WRONLY | os.O_RDWR) \
                    or not os.path.realpath(path).startswith(state) or path.endswith(".lock"):
                return
        elif event not in ("os.rename", "subprocess.Popen"):
            return
        if not os.path.basename((getattr(sys, "argv", None) or [""])[0]) == "fleet_pr_lanes.py":
            return
        seen[0] += 1
        if seen[0] == n:
            os.kill(os.getpid(), signal.SIGKILL)
    sys.addaudithook(hook)
if os.environ.get("KILL_AT"):
    arm()
'''


def snapshot(key, **pr):
    """A quiet open PR by the fixture author; PR fields can change that."""
    threads = pr.pop("threads", [])
    return {"pr": dict({"key": key, "state": "open", "headSha": SHA, "author": "fixture-author", "host": "github",
                        "build": "passing", "reviewState": "pending", "url": "https://github.com/%s/pull/%s" % tuple(
                            key.split("#"))}, **pr),
            "me": {"ids": ["fixture-author"]}, "threads": threads, "tasks": []}


class Box:
    """Mixin for unittest.TestCase."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="pr-lanes-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.state = self.root / "state"
        self.bin = self.root / "bin"
        self.hook = self.root / "hook"
        self.home = self.root / "home"
        self.work = self.root / "work"
        for d in (self.state, self.bin, self.hook, self.home, self.work):
            d.mkdir()
        for name, text in (("launcher", LAUNCHER), ("codex", CODEX), ("gh", GH)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o700)
        (self.hook / "sitecustomize.py").write_text(KILLER)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLEET_", "TMUX", "GH_", "GITHUB_", "GIT_", "PYTHON"))}
        self.env.update(
            HOME=str(self.home), FLEET_STATE=str(self.state), FLEET_BIN=str(self.bin / "launcher"),
            REAL_FLEET=str(FLEET), FLEET_CODEX_BIN=str(self.bin / "codex"), FLEET_GOAL_REARM_SPAWN="0",
            FLEET_PR_SWEEP_GAP_SEC="0", FLEET_ROLES_FILE=str(self.root / "no-roles.toml"),
            TMUX_TMPDIR=str(self.root), PATH="%s:%s" % (self.bin, os.environ["PATH"]))
        self.put("watch.json", {"prSweep": {"repos": ["example/one", "example/two"]}})
        # WATCH still works here, on a 1.x kit too (a 1.x fleet without its row has retired it)
        self.put("roster.json", {"WATCH": {"cli": "codex", "role": "watch", "session_id": "w", "status": "parked"}})
        self.put("pr-loops.json", {"loops": {}})

    # ---- one build per class
    def templated(self, build):
        """Run build() once per class and copy its tree into later tests' roots.

        The first test of the class runs build() into its own root, as an untemplated setUp would, and the tree is then
        kept in a class-level directory. Later tests get a copy (modes, mtimes and links kept) with the first root's
        path rewritten to their own. A tree that cannot be copied that way (a file that is not UTF-8 text, a socket
        or fifo, a root of another length) is not kept: every test of the class then runs build() itself.
        """
        cls = type(self)
        tpl = cls.__dict__.get("_box_template")
        if tpl is None or tpl is False or len(tpl["root"]) != len(str(self.root)):
            build()
            if tpl is None:
                cls._box_template = self._box_capture()
            return
        self._box_restore(tpl)

    def _box_capture(self):
        cls = type(self)
        why = _untemplatable(self.root)
        if why:
            cls._box_template_why = why
            return False
        cls._box_template_dir = tempfile.mkdtemp(prefix="pr-lanes-template-")
        cls.addClassCleanup(_drop_template, cls)
        tree = Path(cls._box_template_dir) / "tree"
        shutil.copytree(self.root, tree, symlinks=True)
        return {"tree": tree, "root": str(self.root)}

    def _box_restore(self, tpl):
        old, new = tpl["root"], str(self.root)
        if len(old) != len(new):  # byte offsets and sizes kept in the state would move: build it for real
            raise AssertionError("template root %r and this root %r differ in length" % (old, new))
        pairs = [(old.encode(), new.encode())]
        if old.startswith("/private/") and new.startswith("/private/"):  # macOS: /var is /private/var
            pairs.append((old[len("/private"):].encode(), new[len("/private"):].encode()))
        shutil.copytree(tpl["tree"], self.root, symlinks=True, dirs_exist_ok=True)
        want = {p.relative_to(tpl["tree"]) for p in tpl["tree"].rglob("*")}
        have = {p.relative_to(self.root) for p in self.root.rglob("*")}
        if have != want:
            raise AssertionError("the copied root differs from the template: %s" % sorted(map(str, have ^ want)))
        for rel in sorted(want):
            src, dst = tpl["tree"] / rel, self.root / rel
            if dst.is_symlink():
                target = os.readlink(dst)
                if any(a.decode() in target for a, _b in pairs):
                    raise AssertionError("template link %s points into the old root" % rel)
                continue
            if not dst.is_file():
                continue
            data = dst.read_bytes()
            fixed = data
            for a, b in pairs:
                fixed = fixed.replace(a, b)
            if fixed != data:
                st = os.stat(src)
                dst.write_bytes(fixed)
                os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        tag = os.path.basename(old).encode()
        for rel in sorted(want):
            dst = self.root / rel
            if tag in str(rel).encode() or (dst.is_file() and not dst.is_symlink() and tag in dst.read_bytes()):
                raise AssertionError("the old root is still named in %s" % rel)

    def opencode(self):
        """A server that takes the wakes of OpenCode lanes, so that a lane started with that CLI is on record with it."""
        from loopback_httpd import ThreadingServer

        class Taken(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                pass
        server = ThreadingServer(("127.0.0.1", 0), Taken)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        (self.state / "opencode-port").write_text(str(server.server_address[1]))

    # ---- state
    def put(self, name, value):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def get(self, name):
        return json.loads((self.state / name).read_text())

    def lines(self, name):
        path = self.state / name
        return path.read_text().splitlines() if path.exists() else []

    def row(self, key=ONE):
        return self.get("pr-loops.json")["loops"][key]

    def edit_row(self, key=ONE, **fields):
        doc = self.get("pr-loops.json")
        doc["loops"][key].update(fields)
        self.put("pr-loops.json", doc)

    def edit_lane(self, lane, **fields):
        roster = self.get("roster.json")
        roster[lane].update(fields)
        self.put("roster.json", roster)

    def owner(self, key=ONE):
        return self.row(key)["lane"]

    def launches(self):
        rows = [json.loads(x) for x in self.lines("fake.log")]
        return [r for r in rows if r["args"][0] == "launch"]

    def launched(self):
        return [r["args"][-3] for r in self.launches()]

    def inbox(self, lane):
        return [json.loads(x) for x in self.lines("inbox/%s.jsonl" % lane)]

    def wakes(self, lane, key=ONE):
        return [r for r in self.inbox(lane) if r["text"].startswith("PR-LOOP WAKE %s " % key)]

    def decision(self, qid, frm, key=ONE, **fields):
        """Append or replace one call in the store."""
        row = dict({"id": qid, "at": "2099-01-01T00:00:00Z", "from": frm, "to": "DECIDE", "status": "open",
                    "question": "Post the reply on %s?" % key, "options": ["yes", "no"],
                    "subject": {"ref": key, "headSha": SHA}}, **fields)
        rows = [r for r in map(json.loads, self.lines("decisions.jsonl")) if r["id"] != qid] + [row]
        (self.state / "decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

    # ---- commands
    def as_lane(self, lane, **extra):
        return dict(self.env, FLEET_NAME=lane, FLEET_ROLE="worker", **extra)

    def as_route(self, **extra):
        return dict(self.env, FLEET_NAME="ROUTE", FLEET_ROLE="route", **extra)

    def run_fleet(self, *args, lane=None, env=None, rc=0, cwd=None, text=None):
        env = env or (self.as_lane(lane) if lane else self.env)
        p = subprocess.run([str(FLEET), *map(str, args)], env=env, cwd=str(cwd or self.work), text=True, input=text,
                           stdin=None if text is not None else subprocess.DEVNULL, capture_output=True, timeout=60)
        if rc is not None:
            self.assertEqual(p.returncode, rc, "%s\n%s%s" % (args, p.stdout, p.stderr))
        return p

    def lanes(self, *args, **kw):
        return self.run_fleet("pr-lanes", *args, **kw)

    def on(self, **kinds):
        return self.lanes("on", *[x for k, v in kinds.items() for x in ("--" + k, v)])

    def start(self, key=ONE, role="author", rc=0, **pr):
        self.put("snap.json", snapshot(key, **pr))
        return self.run_fleet("pr-loop", "start", key, self.state / "snap.json", "--as", role, "--cli", "codex",
                              "--dir", self.work, rc=rc)

    def update(self, lane, key=ONE, rc=0, call=(), **pr):
        self.put("snap.json", snapshot(key, **pr))
        extra = [x for q in call for x in ("--call", q)]
        return self.run_fleet("pr-loop", "update", key, self.state / "snap.json", *extra, lane=lane, rc=rc)

    def failing(self, key=ONE, lane=AUTHORED):
        """Put a failing check on the record, the reason that lets the shared lane hand a PR over."""
        self.update(lane, key, build="failing")

    def dedicate(self, key=ONE, lane=AUTHORED, **kw):
        return self.lanes("dedicate", key, "--why", "the build needs a code fix", lane=lane, **kw)

    def poll(self, *snaps, rc=0):
        self.put("fixtures.json", list(snaps))
        return json.loads(self.run_fleet("pr-loop", "poll", "once", "--snapshots", self.state / "fixtures.json",
                                         env=self.as_route(), rc=rc).stdout)

    def goal(self, verb, lane, rc=0, path=None):
        path = path or self.state / "pr-loops" / (lane + ".goal.json")
        p = subprocess.run([str(GOAL), verb, str(path)], env=self.as_lane(lane, FLEET_GOAL_FILE=str(path)),
                           cwd=str(self.work), text=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        if rc is not None:
            self.assertEqual(p.returncode, rc, p.stdout + p.stderr)
        return p

    def kill_at(self, n, *args, lane=None):
        """Run a pr-lanes command that dies right before its Nth change. True when it died."""
        env = self.as_lane(lane) if lane else dict(self.env)
        env.update(KILL_AT=str(n), PYTHONPATH=str(self.hook))
        p = self.lanes(*args, env=env, rc=None)
        self.assertIn(p.returncode, (0, -signal.SIGKILL, 128 + signal.SIGKILL), p.stdout + p.stderr)
        return p.returncode != 0

    def spawn(self, *args, env=None):
        p = subprocess.Popen([str(FLEET), *map(str, args)], env=env or self.env, cwd=str(self.work), text=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def stop():
            if p.poll() is None:
                p.kill()
            p.communicate()
        self.addCleanup(stop)
        return p

    def wait_for(self, path, seconds=15):
        end = time.monotonic() + seconds
        while not Path(path).exists():
            self.assertLess(time.monotonic(), end, "never appeared: %s" % path)
            time.sleep(.02)

    def check_one_owner(self, key, *lanes):
        """The record names one owner, and only that lane passes the owner check."""
        owner = self.owner(key)
        self.assertIn(owner, lanes)
        for lane in lanes:
            self.lanes("check", key, lane=lane, rc=0 if lane == owner else 3)
        return owner


def _untemplatable(root):
    """Why the tree under root can't be copied by path rewriting, or None."""
    for path in sorted(Path(root).rglob("*")):
        mode = os.lstat(path).st_mode
        if stat.S_ISLNK(mode):
            if str(root) in os.readlink(path):
                return "link into the root: %s" % path.relative_to(root)
        elif stat.S_ISREG(mode):
            data = path.read_bytes()
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                return "not UTF-8 text: %s" % path.relative_to(root)
            if b"\0" in data:
                return "a NUL byte: %s" % path.relative_to(root)
        elif not stat.S_ISDIR(mode):
            return "not a file, link or directory: %s" % path.relative_to(root)
    return None


def _drop_template(cls):
    """Class cleanup: remove the template, and forget it so a later test of the class (a run that comes back to the
    class after another one) builds and keeps a new one."""
    cls._box_template = None
    if "_box_template_dir" in cls.__dict__:
        shutil.rmtree(cls._box_template_dir, ignore_errors=True)
        del cls._box_template_dir
