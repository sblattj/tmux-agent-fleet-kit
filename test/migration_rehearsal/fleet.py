"""A scratch fleet built from a release tag, with its own origin, HOME, XDG dirs, state, config and tmux server.

Nothing here reads the calling lane's environment: every process starts from Fleet.env, and Fleet.run refuses to start
when a path in it leaves the scratch dir. The release server is a bare repo in the scratch dir.
"""
import functools
import hashlib
import http.server
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from unittest import mock
import uuid

from loopback_httpd import ThreadingServer
from own_tmux import kill_own_tmux

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OLD_TAGS = ("v0.70.1", "v0.71.0", "v0.73.0", "v0.73.1")
LIVE = set()  # fleets not closed yet, for a stop signal


def _stopped(sig, frame):
    """A runner's TERM (time limit) or a Ctrl-C: close every scratch fleet, then end as that signal would."""
    for f in list(LIVE):
        try:
            f.close()
        except Exception:
            pass
    os._exit(128 + sig)


def _on_stop():
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            # a signal someone set aside (nohup's ignored HUP) stays theirs
            if signal.getsignal(sig) in (signal.SIG_DFL, signal.default_int_handler):
                signal.signal(sig, _stopped)


BRIDGE_TAG, BRIDGE_COMMIT = "v0.74.0", "ae4dd94edf4931ee4379717cc2329f2fbfc04c9d"
CANDIDATE_TAG = "v1.0.0"
CLIS = ("claude", "codex", "opencode", "kiro-cli", "agy")
OUTSIDE = ("gh", "glab", "curl", "wget", "osascript", "open", "xdg-open", "npm", "npx", "bun", "bunx", "ssh", "whosaid",
           "launchctl", "systemctl")
TOOLS = ("git", "jq", "tmux", "perl", "zsh", "bash")
IDENT = {"GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
         "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}


def real_tool(name):
    """The tool itself, not the fleet's guard for it: a lane of the scratch fleet gets that fleet's own guard."""
    for d in os.environ["PATH"].split(os.pathsep):
        p = Path(d) / name
        if os.access(p, os.X_OK) and p.is_file() and "pr-shim" not in str(p.resolve()):
            return str(p)
    raise AssertionError("MISSING tool: " + name)


def snapshot(root, skip=()):
    """path -> what is there (type, mode, content hash or link target), for a byte for byte comparison."""
    out = {}
    root = Path(root)
    for base, dirs, files in os.walk(root):
        for n in sorted(dirs + files):
            p = Path(base) / n
            rel = str(p.relative_to(root))
            if any(rel == s or rel.startswith(s + "/") for s in skip):
                continue
            st = p.lstat()
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", os.readlink(p))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", stat.S_IMODE(st.st_mode))
            elif stat.S_ISREG(st.st_mode):
                out[rel] = ("file", stat.S_IMODE(st.st_mode), hashlib.sha256(p.read_bytes()).hexdigest())
            else:
                out[rel] = ("other", stat.S_IFMT(st.st_mode))
    return out


def diff(before, after):
    """One line per path that differs, so a failure names the files."""
    return ["%s %s" % ("added" if k not in before else "removed" if k not in after else "changed", k)
            for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)]


class Fleet:
    def __init__(self, label, tag, python=None):
        self.label, self.tag = label, tag
        # short: a tmux socket path has about 100 characters
        self.tmp = Path(tempfile.mkdtemp(prefix="fr%s-" % label.lower(), dir="/tmp")).resolve()
        self.home, self.state, self.config = self.tmp / "home", self.tmp / "state", self.tmp / "config"
        self.bin, self.log, self.kit = self.tmp / "bin", self.tmp / "log", self.tmp / "kit"
        self.work, self.origin = self.tmp / "work", self.tmp / "origin.git"
        for d in (self.home, self.state, self.config, self.bin, self.log, self.work, self.tmp / "t", self.tmp / "x"):
            d.mkdir()
        self.socket = "fr-" + uuid.uuid4().hex[:10]
        self.python = python or sys.executable
        self._tools()
        self._browser()
        x = self.tmp / "x"
        self.env = {
            "HOME": str(self.home), "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin, "SHELL": "/bin/bash",
            "TERM": "xterm-256color", "LANG": "en_US.UTF-8", "USER": "fixture", "LOGNAME": "fixture",
            "TMPDIR": str(self.tmp / "t"), "TMUX_TMPDIR": str(self.tmp / "t"),
            "XDG_CONFIG_HOME": str(x / "config"), "XDG_STATE_HOME": str(x / "state"),
            "XDG_DATA_HOME": str(x / "data"), "XDG_CACHE_HOME": str(x / "cache"),
            "FLEET_STATE": str(self.state), "FLEET_CONFIG_DIR": str(self.config), "FLEET_PREFIX": str(self.tmp / "prefix"),
            "FLEET_DIR": str(self.work), "FLEET_TMUX_SOCKET": self.socket, "FLEET_TMUX_SESSION": "fleet",
            "FLEET_HUMAN": "Sam", "FLEET_RULES_SCOPE": "lanes", "FLEET_CDP_URL": "http://127.0.0.1:1",
            "CDP_BASE": "http://127.0.0.1:%d" % self.browser.server_port, "CDP_ARTIFACT_DIR": str(self.tmp / "cdp"), "FLEET_CDP_INSTALL": "0", "FLEET_SIDE_WATCH_SPAWN": "0",
            "FLEET_STOP_WAIT": "0", "FLEET_BG_SESSION": "fleet-bg", "FLEET_UPDATE_TIMEOUT": "60",
            "FLEET_MIGRATION_NO_PROOF": "1", "FLEET_MIGRATION_IDLE_WAIT": "30",  # stubs answer no proof question
            # issue #611: shorter idle-read gaps (the new kit's; an old kit ignores them)
            "FLEET_MIGRATION_IDLE_GAP": "0.3", "FLEET_DESKS_RESTART_POLL": "0.3",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "PYTHONDONTWRITEBYTECODE": "1", **IDENT,
            # no auto gc: a detached `gc --auto` started by one step repacks kit/.git during the next one, and a
            # "nothing changed" check then sees a removed pack and a new info/refs (v1.0.0-rc.2 tag run 48468254644)
            "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "gc.auto", "GIT_CONFIG_VALUE_0": "0",
            "GIT_CONFIG_KEY_1": "maintenance.auto", "GIT_CONFIG_VALUE_1": "false"}
        if os.environ.get("TMPDIR"):
            # run_all.py stops what names the TMPDIR it gave this file; the scratch fleet's processes name it here
            self.env["FLEET_REHEARSAL_RUNNER_TMPDIR"] = os.environ["TMPDIR"]
        LIVE.add(self)
        _on_stop()

    # ---- setup

    def _tools(self):
        def script(name, target):
            p = self.bin / name
            p.write_text("#!/bin/sh\nexec %s \"$@\"\n" % shlex.quote(target))
            p.chmod(0o755)
        for t in TOOLS:
            script(t, real_tool(t))
        script("python3", self.python)
        for c in CLIS:
            shutil.copy(HERE / "stubs/cli", self.bin / c)
        shutil.copy(ROOT / "test/stubs/claude-plugin", self.bin / "claude-plugin")
        for c in OUTSIDE:
            shutil.copy(HERE / "stubs/outside", self.bin / c)

    def _browser(self):
        """A stand-in on its own port, so that nothing asks the real browser which tabs are open."""
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass
        (self.tmp / "browser/json").mkdir(parents=True)
        self.tabs()
        self.browser = ThreadingServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(self.tmp / "browser")))
        threading.Thread(target=self.browser.serve_forever, daemon=True).start()

    def tabs(self, *ids):
        """These tabs are open in the browser."""
        (self.tmp / "browser/json/list").write_text(json.dumps([{"id": i} for i in ids]))

    def inside(self):
        for k in ("HOME", "TMPDIR", "TMUX_TMPDIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME",
                  "XDG_CACHE_HOME", "FLEET_STATE", "FLEET_CONFIG_DIR", "FLEET_PREFIX", "FLEET_DIR"):
            p = Path(self.env[k]).resolve()
            if self.tmp not in p.parents:
                raise AssertionError("REFUSED: %s=%s is outside the scratch dir" % (k, p))
        if not self.socket.startswith("fr-") or self.env["FLEET_TMUX_SOCKET"] != self.socket:
            raise AssertionError("REFUSED: not this fixture's tmux socket")

    def run(self, *argv, code=0, timeout=180, env=None, cwd=None):
        self.inside()
        r = subprocess.run(list(map(str, argv)), env={**self.env, **(env or {})}, cwd=cwd or self.work, text=True,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
        if code is not None and r.returncode != code:
            raise AssertionError("exit %d, expected %d: %s\n%s%s" % (
                r.returncode, code, " ".join(map(str, argv)), r.stdout[-4000:], r.stderr[-4000:]))
        return r

    def git(self, where, *args, **kw):
        return self.run("git", "-C", where, *args, **kw).stdout.strip()

    def fleet(self, *args, **kw):
        return self.run(self.kit / "bin/fleet", *args, **kw)

    def tmux(self, *args, **kw):
        return self.run("tmux", "-L", self.socket, *args, **kw)

    # ---- releases

    def build_origin(self):
        self.run("git", "clone", "-q", "--bare", "--shared", "--no-tags", ROOT, self.origin)
        for ref in self.git(self.origin, "for-each-ref", "--format=%(refname)").splitlines():
            self.git(self.origin, "update-ref", "-d", ref)
        self.git(self.origin, "symbolic-ref", "HEAD", "refs/heads/main")
        for t in OLD_TAGS:
            if int(t.split(".")[1]) < int(self.tag.split(".")[1]) or t <= self.tag:
                self.publish(t, t)

    def publish(self, tag, commit):
        sha = self.git(ROOT, "rev-parse", "--verify", commit + "^{commit}")
        self.git(self.origin, "update-ref", "refs/tags/" + tag, sha)
        self.git(self.origin, "update-ref", "refs/heads/main", sha)
        return sha

    def bridge(self):
        for c in (BRIDGE_TAG, BRIDGE_COMMIT):
            if self.run("git", "-C", ROOT, "cat-file", "-e", c + "^{commit}", code=None).returncode == 0:
                return self.git(ROOT, "rev-parse", c + "^{commit}")
        raise AssertionError("MISSING bridge: neither %s nor %s is in this clone" % (BRIDGE_TAG, BRIDGE_COMMIT))

    def publish_bridge(self):
        return self.publish(BRIDGE_TAG, self.bridge())

    def publish_candidate(self, parent=None):
        """The tree under test with VERSION 1.0.0 on top of the bridge or PARENT, made in the scratch origin only."""
        want = os.environ.get("FLEET_REHEARSAL_CANDIDATE") or "HEAD"
        self.candidate_source = src = self.git(ROOT, "rev-parse", "--verify", want + "^{commit}")
        sha = self.made(src, CANDIDATE_TAG, parent or self.bridge())
        self.git(self.origin, "update-ref", "refs/heads/main", sha)
        return sha

    def made(self, src, tag, parent):
        """A release in the scratch origin: the tree of SRC with TAG's number in VERSION, on top of PARENT."""
        env = {"GIT_INDEX_FILE": str(self.tmp / (tag + ".index"))}
        self.git(self.origin, "read-tree", src, env=env)
        version = self.tmp / "VERSION"
        version.write_text(tag[1:] + "\n")
        blob = self.git(self.origin, "hash-object", "-w", version)
        self.git(self.origin, "update-index", "--cacheinfo", "100644,%s,VERSION" % blob, env=env)
        tree = self.git(self.origin, "write-tree", env=env)
        sha = self.git(self.origin, "commit-tree", tree, "-p", parent, "-m", tag)
        self.git(self.origin, "update-ref", "refs/tags/" + tag, sha)
        return sha

    def checkout(self):
        self.run("git", "clone", "-q", "file://%s" % self.origin, self.kit)
        self.git(self.kit, "reset", "-q", "--hard", self.tag)

    # ---- what is there now

    def roster(self):
        try:
            return json.loads((self.state / "roster.json").read_text())
        except FileNotFoundError:
            return {}

    def panes(self):
        """pane id -> (pid, dead, window name) of the scratch server; empty when it isn't running."""
        r = self.tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_pid}\t#{pane_dead}\t#{window_name}", code=None,
                      env={"LC_ALL": "en_US.UTF-8"})  # in the C locale tmux prints a tab as _
        return {p[0]: tuple(p[1:]) for p in (ln.split("\t") for ln in r.stdout.splitlines())}

    def live(self):
        panes = self.panes()
        return {n for n, e in self.roster().items() if panes.get(e.get("pane"), ("", "1"))[1] == "0"}

    # ---- end

    def close(self):
        LIVE.discard(self)
        try:
            with mock.patch.dict(os.environ, {"TMUX_TMPDIR": self.env["TMUX_TMPDIR"]}):
                kill_own_tmux(self.socket, self.socket + "-other")
        finally:
            self._reap()
            self.browser.shutdown()
            self.browser.server_close()
            if not os.environ.get("FLEET_REHEARSAL_KEEP"):
                shutil.rmtree(str(self.tmp), ignore_errors=True)

    def _reap(self, only=("",)):
        """End processes that still name this scratch dir (its random name makes that exact)."""
        ps = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, errors="replace").stdout
        for ln in ps.splitlines():
            pid, _, cmd = ln.strip().partition(" ")
            if str(self.tmp) in cmd and any(o in cmd for o in only) and int(pid) != os.getpid():
                try:
                    os.kill(int(pid), 9)
                except (ProcessLookupError, PermissionError):
                    pass
