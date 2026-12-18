"""A kit wake never answers a CLI's sign-in screen, account picker or login menu (issue #691).

Real tmux on a private, throwaway socket (`tmux -L fleetsignin-<pid>-<n>`), never the live fleet's server, and a
decoy FLEET_STATE of the test's own: `fleet auth ask` writes only that state's auth log and inbox, no live AUTH desk.
Each stub CLI draws its sign-in screen (rows from the CLI's own binary or #680's captures, menu rows in colour, the
cursor parked after the menu glyph: the worst case for the kit's empty-prompt check) and then records every byte
typed into it. A wake (and a retry of it) must type nothing, post nothing, and ask AUTH exactly once with the lane
name and the CLI. Controls: the same wake on a normal prompt, even one with sign-in text quoted above it, is typed
and asks nobody.
"""
import http.server
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
from loopback_httpd import Server  # noqa: E402  no reverse DNS lookup at bind (#367)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)
MESH = os.path.join(LIB, "fleet_mesh.py")

spec = importlib.util.spec_from_file_location("fleet_mesh", MESH)
mesh = importlib.util.module_from_spec(spec)
sys.modules["fleet_mesh"] = mesh  # one copy: fleet_codex_goal's `import fleet_mesh` gets this module
spec.loader.exec_module(mesh)

E = "\x1b"
SEL = E + "[38;5;111m"  # the selected option's colour
DIM = E + "[38;5;245m"  # the other options' colour
OFF = E + "[0m"

# cli -> (screen rows, cursor x, cursor y). Rows are drawn from the top; the cursor is parked after the menu glyph.
SCREENS = {
    "claude": ([" Select login method:", "",
                " " + SEL + "❯ 1. Claude account with subscription · Pro, Max, Team or Enterprise" + OFF,
                "   " + DIM + "2. Anthropic Console account · API usage billing" + OFF,
                "   " + DIM + "3. 3rd-party platform" + OFF], 3, 2),
    "kiro": (["  You are not logged in. Login now?",
              SEL + "❯ Yes" + OFF,
              DIM + "  No" + OFF], 2, 1),
    "agy": ([" Welcome to the Antigravity CLI. You are currently not signed in.",
             " Select login method:",
             " " + SEL + "> 1. Continue with Google" + OFF,
             "   " + DIM + "2. Use enterprise SSO" + OFF,
             "   " + DIM + "↑/↓ Navigate · enter Select" + OFF], 3, 2),
    "codex": (["  Welcome to Codex, OpenAI's command-line coding agent", "",
               "  Choose how you want to use Codex.", "",
               SEL + "> 1. Sign in with ChatGPT" + OFF,
               DIM + "     Usage included with Plus, Pro, Business, and Enterprise plans" + OFF,
               DIM + "  2. Sign in with Device Code" + OFF,
               DIM + "     Sign in from another device with a one-time code" + OFF,
               DIM + "  3. Sign in another way" + OFF,
               DIM + "     Use an API key or another provider" + OFF, "",
               "  Press enter to continue"], 2, 4),
    "opencode": (["", "   Connect a provider" + " " * 30 + DIM + "esc" + OFF, "",
                  "   " + DIM + "Search" + OFF, "",
                  "   " + SEL + "OpenCode Zen" + OFF + "  " + DIM + "(recommended)" + OFF,
                  "   " + DIM + "Anthropic" + OFF,
                  "   " + DIM + "OpenAI" + OFF], 3, 5),
}

# a stub CLI: draw the screen, park the cursor, then append every byte typed into the pane to its keys log
STUB = r'''
import json, os, sys, termios, tty
rows, x, y, keys = json.load(open(sys.argv[1])), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
tty.setraw(0)
os.write(1, ("\x1b[2J\x1b[H" + "\r\n".join(rows) + "\x1b[%d;%dH" % (y + 1, x + 1)).encode())
open(keys + ".drawn", "w").close()
while True:
    b = os.read(0, 1024)
    if not b:
        break
    with open(keys, "ab") as f:
        f.write(b)
'''

# a normal prompt: rule, `❯ `, Enter appends the line to $1. QUOTED puts sign-in text above it (a transcript).
QUOTED = r'''
printf '%s\n' "  user: the old screen said Select login method:" "Select login method:" \
  "You are not logged in. Login now?" "Sign in with Device Code"
'''
PROMPT = r'''
log=$1
while :; do
  printf '%s\n' "────────────────────────────────────────"
  IFS= read -r -p "❯ " line || exit 0
  printf 'SUBMIT:%s\n' "$line" >> "$log"
done
'''

_N = [0]


def _wait(pred, timeout=8.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


class _Posts(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _Posts.seen.append((self.path, self.rfile.read(n)))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class WakeSigninGuardTest(unittest.TestCase):
    LANE = "sgnlane"

    def setUp(self):
        _N[0] += 1
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "wakesignin-*"), "fleetsignin")  # #913
        self.sock = "fleetsignin-%d-%d" % (os.getpid(), _N[0])
        self.tmp = tempfile.mkdtemp(prefix="wakesignin-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "launch"))
        self.keys = os.path.join(self.tmp, "keys.log")
        self.codex_log = os.path.join(self.tmp, "codex.argv")
        codex = os.path.join(self.tmp, "codex-stub")
        with open(codex, "w") as f:
            f.write("#!/bin/sh\nprintf '%%s\\n' \"$@\" >> '%s'\n" % self.codex_log)
        os.chmod(codex, 0o755)
        self.env = {"FLEET_STATE": self.state, "FLEET_TMUX_SOCKET": self.sock, "FLEET_NAME": "ROUTE",
                    "FLEET_ROLE": "route", "FLEET_DECIDE": "DECIDE", "FLEET_ROUTE": "ROUTE", "FLEET_AUTH": "AUTH",
                    "FLEET_CLAUDE_JSON": os.path.join(self.tmp, "claude.json"), "FLEET_CODEX_BIN": codex,
                    "FLEET_WAKE_DEFER_MAX": "2", "FLEET_WAKE_BACKOFF": "0.3", "FLEET_WAKE_QUIET": "0",
                    "FLEET_NATIVE_GRACE": "0", "CLAUDECODE": "", "FLEET_WAKE_SPAWN": "0"}
        self._saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        guard_own_tmux(self.sock, None, [self.tmp])  # #913: TERM, HUP, INT or exit stops the server, removes the dir
        self.addCleanup(kill_own_tmux, self.sock)
        subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "w", "-x", "120",
                        "-y", "30", "sleep 600"], check=True)
        self.pane = self.tm("display-message", "-p", "-t", "w", "#{pane_id}").strip()
        _Posts.seen = []
        self.httpd = Server(("127.0.0.1", 0), _Posts)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tm(self, *args):
        return subprocess.run(["tmux", "-L", self.sock] + list(args), stdout=subprocess.PIPE,
                              universal_newlines=True, check=True).stdout

    def start(self, cli, cmd):
        """Run cmd in the lane's pane the way the launcher does (its own launch script) and write its roster row."""
        script = os.path.join(self.state, "launch", self.LANE + ".sh")
        with open(script, "w") as f:
            f.write("exec %s\n" % cmd)
        self.tm("respawn-pane", "-k", "-t", self.pane, "bash '%s'" % script)
        row = {"name": self.LANE, "cli": cli, "role": "worker", "mode": "goal", "pane": self.pane,
               "session_id": "sid-%s" % cli, "status": "live", "port": self.httpd.server_address[1]}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({self.LANE: row}, f)

    def stub(self, cli):
        rows, x, y = SCREENS[cli]
        spec_file = os.path.join(self.tmp, "screen.json")
        with open(spec_file, "w") as f:
            json.dump(rows, f)
        prog = os.path.join(self.tmp, "stub.py")
        with open(prog, "w") as f:
            f.write(STUB)
        self.start(cli, "env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 python3 %s %s %d %d %s"
                   % (prog, spec_file, x, y, self.keys))
        self.assertTrue(_wait(lambda: os.path.exists(self.keys + ".drawn")), "control: the stub never drew")
        self.assertTrue(_wait(lambda: self.cursor() == (x, y)), "control: cursor never parked at %r" % ((x, y),))

    def cursor(self):
        out = self.tm("display-message", "-p", "-t", self.pane, "#{cursor_x} #{cursor_y}").split()
        return int(out[0]), int(out[1])

    def typed(self):
        try:
            with open(self.keys, "rb") as f:
                return f.read()
        except OSError:
            return b""

    def asks(self):
        try:
            with open(os.path.join(self.state, "auth", "auth-log.jsonl")) as f:
                rows = [json.loads(ln) for ln in f if ln.strip()]
        except OSError:
            return []
        return [r for r in rows if r.get("event") == "requested"]

    def wake_three_times(self, cli):
        """A wake and two retries of it: deliver twice, then the deferred waker's own call (type_wake)."""
        res = [mesh.deliver("ROUTE", self.LANE, "the body %d" % i) for i in (1, 2)]
        if cli in ("claude", "kiro", "agy"):
            res.append(repr(mesh.type_wake(self.pane, mesh.wake_note("ROUTE", self.LANE, {"cli": cli}), cli,
                                           lane=self.LANE)))
        return res

    def check_signin(self, cli):
        self.stub(cli)
        res = self.wake_three_times(cli)
        stray = _wait(self.typed, timeout=1.5)  # a typed key reaches the stub within milliseconds
        asks = self.asks()
        print("RESULT %s sign-in: typed=%r asks=%r posts=%d deliver=%r"
              % (cli, stray, [(a.get("by"), a.get("what")) for a in asks], len(_Posts.seen), res))
        self.assertEqual(stray, b"", "%s: keys were typed into its sign-in screen" % cli)
        self.assertEqual(_Posts.seen, [], "%s: a prompt was posted under its sign-in screen" % cli)
        self.assertEqual(len(asks), 1, "%s: want exactly one AUTH ask for the sign-in screen, got %r" % (cli, asks))
        self.assertEqual(asks[0].get("by"), self.LANE)
        self.assertIn(self.LANE, asks[0].get("what"))
        self.assertIn(cli, asks[0].get("what"))
        self.assertEqual(json.loads(open(os.path.join(self.state, "inbox", self.LANE + ".jsonl")).readline())["text"],
                         "the body 1", "the inbox write must happen even when the wake types nothing")

    def test_claude_signin(self):
        self.check_signin("claude")

    def test_codex_signin(self):
        self.check_signin("codex")

    def test_opencode_signin(self):
        self.check_signin("opencode")

    def test_kiro_signin(self):
        self.check_signin("kiro")

    def test_agy_signin(self):
        self.check_signin("agy")

    def test_codex_goal_rearm_on_signin_asks_auth_once(self):
        # the Codex goal re-arm's own typing (fleet_codex_goal.set_goal) stops at a sign-in screen; AUTH gets it once
        self.stub("codex")
        err = RuntimeError("Codex requires sign-in: Codex login prompt (Sign in with ChatGPT or API key)")
        with mock.patch("fleet_codex_goal.set_goal", side_effect=err), \
                mock.patch("fleet_codex_goal.goal_row", return_value=None), \
                mock.patch.object(mesh, "_not_goal_owner", return_value=None), \
                mock.patch.object(mesh, "read_goal_wait", return_value={"goal": "/nonexistent.goal.json"}), \
                mock.patch.object(mesh, "rearm_condition", return_value="/goal stub condition"):
            out = [mesh._goal_rearm_codex(self.LANE, {"goal": "/nonexistent.goal.json"}, 2, False) for _ in (1, 2)]
        asks = self.asks()
        print("RESULT codex re-arm: out=%r asks=%r typed=%r" % (out, [a.get("what") for a in asks], self.typed()))
        self.assertTrue(all(o.startswith("failed: Codex requires sign-in") for o in out), out)
        self.assertEqual(self.typed(), b"")
        self.assertEqual(len(asks), 1, asks)
        self.assertIn("codex", asks[0].get("what"))

    def test_goal_rearm_types_no_goal_into_a_signin_screen(self):
        # the typed /goal re-arm (claude, kiro, agy lanes) waits on pane_busy, which now sees the sign-in screen
        self.stub("kiro")
        with open(os.path.join(self.tmp, "goal.json"), "w") as f:
            f.write("{}")
        with mock.patch.object(mesh, "read_goal_wait", return_value={"goal": os.path.join(self.tmp, "goal.json")}), \
                mock.patch.object(mesh, "_drop_foreign_marker", return_value=None), \
                mock.patch.object(mesh, "transcript_goal", return_value=("cleared", "/goal stub", 1)), \
                mock.patch.object(mesh, "wait_unjudged", return_value=False), \
                mock.patch.object(mesh, "claude_at_prompt", return_value=True), \
                mock.patch.object(mesh, "compaction_busy", return_value=None), \
                mock.patch.object(mesh, "swapped_session", return_value=None), \
                mock.patch.object(mesh, "_account_dialog_on", return_value=False), \
                mock.patch.object(mesh, "rearm_condition", return_value="/goal stub condition"):
            os.environ["FLEET_GOAL_REARM_POLL"] = "0.2"
            try:
                out = [mesh._goal_rearm_locked(self.LANE, False, wait=1.5, alert=False) for _ in (1, 2)]
            finally:
                os.environ.pop("FLEET_GOAL_REARM_POLL", None)
        stray = _wait(self.typed, timeout=1.0)
        asks = self.asks()
        print("RESULT kiro goal re-arm: out=%r typed=%r asks=%r" % (out, stray, [a.get("what") for a in asks]))
        self.assertEqual(stray, b"", "the /goal re-arm typed into a sign-in screen")
        self.assertEqual(len(asks), 1, asks)

    def test_quoted_signin_text_above_a_normal_prompt_still_wakes(self):
        # control (issue #637's trap): sign-in rows in a transcript above an empty ruled prompt are not a sign-in
        log = os.path.join(self.tmp, "submitted.log")
        open(log, "w").close()
        script = os.path.join(self.tmp, "prompt.sh")
        with open(script, "w") as f:
            f.write(QUOTED + PROMPT)
        self.start("claude", "env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 bash --norc --noprofile %s %s" % (script, log))
        self.assertTrue(_wait(lambda: "❯" in self.tm("capture-pane", "-p", "-t", self.pane)),
                        "control: the prompt never drew")
        res = mesh.deliver("ROUTE", self.LANE, "the body")
        got = _wait(lambda: [ln for ln in open(log) if ln.startswith("SUBMIT:")], timeout=5)
        print("RESULT quoted control: deliver=%r submitted=%r asks=%r" % (res, got, self.asks()))
        self.assertTrue(got, "a normal prompt with quoted sign-in text must still get its wake")
        self.assertEqual(self.asks(), [])

    def test_a_cleared_screen_gets_its_wake_and_a_new_screen_asks_again(self):
        self.stub("kiro")
        mesh.deliver("ROUTE", self.LANE, "first")
        self.assertEqual(len(self.asks()), 1)
        log = os.path.join(self.tmp, "submitted.log")
        open(log, "w").close()
        script = os.path.join(self.tmp, "plain.sh")
        with open(script, "w") as f:
            f.write(PROMPT)
        self.start("kiro", "env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 bash --norc --noprofile %s %s" % (script, log))
        self.assertTrue(_wait(lambda: "❯" in self.tm("capture-pane", "-p", "-t", self.pane)))
        mesh.deliver("ROUTE", self.LANE, "second")
        self.assertTrue(_wait(lambda: [ln for ln in open(log) if ln.startswith("SUBMIT:")], timeout=5),
                        "once signed in, the wake must be typed")
        os.remove(self.keys + ".drawn")
        self.stub("kiro")  # signed out again later: a new ask
        mesh.deliver("ROUTE", self.LANE, "third")
        print("RESULT cleared then again: asks=%r" % ([a.get("what") for a in self.asks()],))
        self.assertEqual(len(self.asks()), 2)


if __name__ == "__main__":
    unittest.main()
