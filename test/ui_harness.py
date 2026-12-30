"""Fleet UI test harness (docs/ui/fleet-ui-spec.md, "Test harness", refs #124).

Every test gets a temp copy of test/fixtures/ui/state as FLEET_STATE, a temp copy of test/fixtures/ui/claude-projects
as FLEET_UI_CLAUDE_PROJECTS, and the stub tmux (test/stubs/tmux-ui) first on PATH, reading a temp copy of
test/fixtures/ui/tmux-panes.json. HOME is the temp dir and every variable that can name the host's own data is dropped
(HOST_PREFIXES), so a worker lane can run the human-only hub against the fixture and never against the live fleet.

    class T(UiCase):                      # unittest.TestCase with self.env, self.state, self.projects, self.tmux_log
        def test_x(self):
            with self.hub() as h:         # lib/fleet_ui.py serve --port 0 on that env
                code, body, headers = h.get("/api/v1/lanes")
                code, body, headers = h.post("/api/v1/lanes/demo-api/input", {"text": "hi"})
    ctx = self.ctx()                      # a fleet_ui_api.Ctx on the fixture, for calling a module function directly
    self.panes() / self.tmux_calls()      # the stub's pane state and the tmux calls made so far
"""
import contextlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FIX = os.path.join(ROOT, "test", "fixtures", "ui")
STUB = os.path.join(ROOT, "test", "stubs", "tmux-ui")
if LIB not in sys.path:
    sys.path.insert(0, LIB)
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: a lane can't start the page or answer on it, so no lane may be above these tests


# Variables that can point a hub, or a verb it runs, at the host's real data or sign-ins: the fleet's own, the agent CLIs'
# homes, the XDG dirs, the browser, the chat app, the relay and the git host. test_ui_panels.py (TestHostData) reads lib/
# for the names the kit uses and fails on one that gets through.
HOST_PREFIXES = ("FLEET_", "TMUX", "CLAUDE", "CODEX", "OPENCODE", "KIRO", "AGY_", "GEMINI_", "ANTHROPIC_", "OPENAI_",
                 "XDG_", "CDP_", "WHOSAID_", "RELAY_", "MACSUB_", "APINJ_", "FERRY_", "AGENTIC_CODING_HARNESS_", "GH_",
                 "GITHUB_", "AZURE_", "NPM_CONFIG_", "BUN_INSTALL", "ZDOTDIR")


def clean_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(HOST_PREFIXES)}
    env["FLEET_UI_PAGES"] = "off"  # never the ready page from GitHub (#1021)
    env.update(extra or {})
    return env


HUB_START_SECS = 90  # a bound on the poll below, not a wait: a quiet machine starts the hub in well under 1 s


def _read_hub_url(urlfile):
    """(url, host, port, token) once the hub's URL file holds a whole URL, else None."""
    import urllib.parse
    try:
        with open(urlfile) as f:
            url = f.read().strip()
    except OSError:
        return None
    u = urllib.parse.urlsplit(url)
    token = (urllib.parse.parse_qs(u.query).get("t") or [""])[0]
    try:
        port = u.port
    except ValueError:
        return None
    return (url, u.hostname, port, token) if u.hostname and port and token else None


class Hub(object):
    def __init__(self, env, state):
        self.env, self.state = env, state

    def __enter__(self):
        # stderr goes to a file, not a pipe nobody reads: the hub logs every request there, and a full pipe parks a
        # handler thread mid-write (issue #201)
        self.err = tempfile.TemporaryFile()
        self.proc = subprocess.Popen([sys.executable, os.path.join(LIB, "fleet_ui.py"), "serve", "--port", "0"],
                                     env=self.env, stdout=subprocess.PIPE, stderr=self.err)
        # Poll until the URL file parses (port and token), bounded: under parallel load the hub can take many
        # seconds to start, and a file that merely exists may not hold the URL yet.
        urlfile = os.path.join(self.state, "ui.url")
        end = time.time() + HUB_START_SECS
        while True:
            got = _read_hub_url(urlfile)
            if got:
                break
            if self.proc.poll() is not None:
                self.err.seek(0)
                raise RuntimeError("hub exited: %s" % self.err.read().decode())
            if time.time() > end:
                self.__exit__()
                raise RuntimeError("hub wrote no URL to %s within %ds" % (urlfile, HUB_START_SECS))
            time.sleep(0.05)
        self.url, self.host, self.port, self.token = got
        return self

    def __exit__(self, *a):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.proc.stdout.close()
        self.err.close()

    def request(self, method, path, body=None, headers=None, token=True):
        c = http.client.HTTPConnection(self.host, self.port, timeout=60)  # a hang guard; loaded hubs are slow
        h = {"Host": "%s:%d" % (self.host, self.port)}
        if token:
            h["X-Fleet-Token"] = self.token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        ctype = r.getheader("Content-Type") or ""
        out = json.loads(raw.decode("utf-8")) if raw and ctype.startswith("application/json") else raw
        return r.status, out, dict(r.getheaders())

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body, **kw):
        return self.request("POST", path, body=body, **kw)


class UiCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fleet-ui-test-")
        self.state = os.path.join(self.tmp, "state")
        self.projects = os.path.join(self.tmp, "claude-projects")
        shutil.copytree(os.path.join(FIX, "state"), self.state)
        shutil.copytree(os.path.join(FIX, "claude-projects"), self.projects)
        self.panes_file = os.path.join(self.tmp, "tmux-panes.json")
        shutil.copy(os.path.join(FIX, "tmux-panes.json"), self.panes_file)
        self.tmux_log = os.path.join(self.tmp, "tmux.log")
        self.env = clean_env({"FLEET_STATE": self.state, "FLEET_UI_CLAUDE_PROJECTS": self.projects,
                              "FLEET_UI_TMUX_FIXTURE": self.panes_file, "FLEET_UI_TMUX_LOG": self.tmux_log,
                              "FLEET_WAKE_QUIET": "0", "FLEET_OPEN_CMD": "true", "HOME": self.tmp,
                              "FLEET_RESUME_DIALOG_AFTER": "0",  # no detached look at a pane: it outlives the test (#1140)
                              "TMUX_TMPDIR": self.tmp,  # `-L fleet` is never the live server, which a work copy is refused (#1140)
                              "PATH": STUB + os.pathsep + os.environ.get("PATH", "")})
        self._saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def hub(self):
        return Hub(self.env, self.state)

    def ctx(self):
        import fleet_ui_api
        return fleet_ui_api.Ctx(self.state, self.projects)

    def panes(self):
        with open(self.panes_file, encoding="utf-8") as f:
            return json.load(f)

    def tmux_calls(self):
        if not os.path.exists(self.tmux_log):
            return []
        with open(self.tmux_log, encoding="utf-8") as f:
            return [json.loads(ln)["argv"] for ln in f if ln.strip()]


def example(name):
    """A contract example response, test/fixtures/ui/api/<name>.json."""
    with open(os.path.join(FIX, "api", name + ".json"), encoding="utf-8") as f:
        return json.load(f)
