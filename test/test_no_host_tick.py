#!/usr/bin/env python3
"""A test that runs `fleet tick` never reads the host's browser or home (issue #383).

`fleet tick` lists the browser's tabs, reads cdp-toolkit's lease files, backfills the PR ledger from ~/.claude/projects
and reads the sessions, roles.toml and side-run records of the home it runs in. test/no_host_tick.py and
test/no_host_tick.sh point all of that at the test's own temp dir.

The "host" here is planted: a loopback server that counts requests stands in for the browser, and a temp HOME holds one
transcript with a PR link, so a tick that reads it says `pr-ledger: backfill +1 row(s)`. Nothing here reads the real ones.

  control: a tick with the planted host's own environment asks the browser and reads the transcript
  shield: the same tick through either helper does neither, also when the host sets CDP_*, CLAUDE_CONFIG_DIR, ...
  fixtures: the relay tests' own setUp and tick, on the planted host
  lint: every test file that runs `fleet tick` calls the helper

Run: env -u FLEET_ROLE python3 -m unittest test/test_no_host_tick.py
"""
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import suppress
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from loopback_httpd import ThreadingServer  # noqa: E402
from no_host_tick import DROP, no_host_tick  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")
SID = "00000000-0000-4000-8000-000000000383"
LINK = {"type": "pr-link", "sessionId": SID, "prNumber": 7, "prUrl": "https://github.com/acme/widgets/pull/7",
        "prRepository": "acme/widgets", "timestamp": "2026-01-02T00:00:00.000Z"}


class HostBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nohosttick-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.asked = asked = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                asked.append(self.path)
                body = b'[{"id": "HOSTTAB", "type": "page", "url": "https://example.com/"}]'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        srv = ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.browser = "http://127.0.0.1:%d" % srv.server_address[1]
        self.home = os.path.join(self.tmp, "host")
        self.plant(os.path.join(self.home, ".claude"))
        # the host's environment: what a developer's shell or lane would hand the test
        self.host = {k: v for k, v in os.environ.items()
                     if not k.startswith(("FLEET_", "CDP_", "CLAUDE", "XDG_")) and k not in DROP + ("TMUX", "TMUX_PANE")}
        self.host.update(HOME=self.home, CDP_BASE=self.browser, CDP_ARTIFACT_DIR=os.path.join(self.tmp, "host-cdp"))

    def plant(self, claude):
        d = os.path.join(claude, "projects", "-tmp-acme")
        os.makedirs(d)
        with open(os.path.join(d, SID + ".jsonl"), "w") as f:
            f.write(json.dumps(LINK, separators=(",", ":")) + "\n")  # as Claude Code writes it: no spaces

    def own(self, name="state"):
        state = os.path.join(self.tmp, name)
        os.makedirs(state)
        return dict(FLEET_STATE=state, FLEET_TMUX_SOCKET="nohosttick-none-%s" % os.urandom(4).hex(),
                    FLEET_TMUX_SESSION="nht", FLEET_TICK_NO_MESH_SCAN="1")

    def tick(self, env):
        p = subprocess.run([FLEET, "tick"], env=env, text=True, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=120)
        return p.stdout + p.stderr

    def assert_not_read(self, out):
        self.assertEqual(self.asked, [], "the host's browser was asked")
        self.assertIn("chrome tabs: unavailable", out)  # the tick got as far as the tab count
        self.assertNotIn("pr-ledger", out)


class TestShield(HostBase):
    def test_control_an_unshielded_tick_reads_the_host(self):
        out = self.tick(dict(self.host, FLEET_SCHEDULE_SPAWN="0", **self.own()))
        self.assertEqual(set(self.asked), {"/json/list"}, out)
        self.assertIn("chrome tabs: 1", out)
        self.assertIn("pr-ledger: backfill +1 row(s)", out)

    def hostile(self):
        """The host also sets every variable that beats HOME or the browser's default."""
        other = os.path.join(self.tmp, "host-config")
        self.plant(other)
        eps = os.path.join(self.tmp, "endpoints.json")
        with open(eps, "w") as f:
            json.dump({"default": "d", "endpoints": {"d": {"base": self.browser}}}, f)
        return dict(self.host, CLAUDE_CONFIG_DIR=other, FLEET_CLAUDE_HOME=other,
                    FLEET_CLAUDE_PROJECTS=os.path.join(other, "projects"), FLEET_CDP_URL=self.browser,
                    CDP_ENDPOINTS="default=" + self.browser, CDP_ENDPOINTS_FILE=eps)

    def test_python_helper(self):
        for name, host in (("plain", self.host), ("hostile", self.hostile())):
            with self.subTest(name):
                env = no_host_tick(dict(host), os.path.join(self.tmp, "own-" + name))
                self.assert_not_read(self.tick(dict(env, **self.own("state-" + name))))

    def test_shell_helper(self):
        for name, host in (("plain", self.host), ("hostile", self.hostile())):
            with self.subTest(name):
                p = subprocess.run(["bash", "-euc", '. "$1/no_host_tick.sh"; no_host_tick "$2"; exec "$3" tick', "_", HERE,
                                    os.path.join(self.tmp, "own-" + name), FLEET],
                                   env=dict(host, **self.own("state-" + name)), text=True, capture_output=True,
                                   stdin=subprocess.DEVNULL, timeout=120)
                self.assert_not_read(p.stdout + p.stderr)

    def test_both_helpers_set_and_drop_the_same_variables(self):
        root = os.path.join(self.tmp, "twin")
        host = dict(self.hostile(), **{k: "/host" for k in DROP})
        p = subprocess.run(["bash", "-euc", '. "$1/no_host_tick.sh"; no_host_tick "$2"; env -0', "_", HERE, root],
                           env=host, capture_output=True, text=True, check=True, timeout=60)
        sh = dict(x.split("=", 1) for x in p.stdout.split("\0") if "=" in x)
        py = no_host_tick(dict(host), root)
        skip = ("_", "PWD", "OLDPWD", "SHLVL")
        # names only: a whole environment in a failure would print its tokens
        self.assertEqual(sorted(k for k in {*sh, *py} - set(skip) if sh.get(k) != py.get(k)), [])

    def test_a_restore_does_not_wait_for_the_hosts_load(self):
        """Issue #1095: on a busy host each wave waited up to 30 s, and test_fleet_restart.sh ran past its limit."""
        code = ("import os, sys, time; sys.path.insert(0, sys.argv[1]); os.getloadavg = lambda: (1e6, 0, 0)\n"
                "import fleet_pause; slept = []; time.sleep = slept.append; now = time.monotonic\n"
                "time.monotonic = lambda: now() + sum(slept); fleet_pause.wait_load([]); print(round(sum(slept)))")

        def waited(env, state):
            return int(subprocess.run([sys.executable, "-c", code, os.path.join(ROOT, "lib")], env=dict(env, **self.own(state)),
                                      text=True, capture_output=True, check=True, timeout=60).stdout)
        host = {k: v for k, v in self.host.items() if k != "FLEET_RESUME_LOAD_WAIT"}
        self.assertGreaterEqual(waited(host, "state-host"), 29, "control: a busy host holds a wave")
        self.assertEqual(waited(no_host_tick(dict(host), os.path.join(self.tmp, "own-load")), "state-own"), 0)


class TestRelayFixtures(HostBase):
    """The issue's failure case: the real fixture, set up and ticked on the planted host."""

    def run_fixture(self, case, tick):
        with mock.patch.dict(os.environ, self.host, clear=True):
            case.setUp()
            try:
                return tick(case)
            finally:
                case.tearDown()
                case.doCleanups()

    def test_relay_tick_restart(self):
        import test_relay_tick_restart as m
        case = m.TestRelayTickRestart("test_never_started_is_left_alone")
        self.assert_not_read(self.run_fixture(case, lambda c: m._tick(c.b)))

    def test_relay_stale_agent(self):
        import test_relay_stale_agent as m
        case = m.TestTick("test_restarts_once_per_update")
        self.assert_not_read(self.run_fixture(case, lambda c: c.tick(c.b)))


# ---- lint
RUNS = {".py": re.compile(r"""[,(\[]\s*["']tick["']"""),
        ".sh": re.compile(r"""(?:\$\{?\w+\}?|\bfleet(?:-lifecycle)?)["']*\s+tick\b(?!:)""")}
CALLS = {".py": re.compile(r"^\s+.*\bno_host_tick\(", re.M), ".sh": re.compile(r'^no_host_tick "\$\w+"', re.M)}
LIVING = "outbox_living_base.py calls the helper in setUp, and every command runs with that environment"
# a file that may tick without the helper, and why
EXEMPT = {
    "test_acp_kiro_live.sh": "opt-in live run: the real CLI needs the real HOME; it pins the browser, transcripts and roles.toml itself",
    "test_acp_opencode.sh": "ticks only in its opt-in live section, with --json --no-hooks (no browser, no ledger)",
    "test_call_probes.py": "runs `fleet probe call tick`, and call_probes_base.py calls the helper for every command",
    "test_idle_compact.py": "runs `fleet idle-compact tick`, and compact_loop_box.py calls the helper for every command",
    "test_keep_warm.py": "runs `fleet keep-warm tick`, and compact_loop_box.py calls the helper for every command",
    "test_tick_reads.py": "its fleet is a compact_loop_box.py Box, which calls the helper for every command",
    "test_outbox_channel_send.py": LIVING,
    "test_outbox_living.py": LIVING,
    "test_unregistered_desk.py": LIVING,
    "test_outbox_living_faults.py": LIVING,
    "test_outbox_living_unclear.py": LIVING,
}


SOURCED = re.compile(r'''^\. "\$\(dirname "\$0"\)/([\w.-]+\.sh)"''', re.M)


def with_sourced(d, text):
    """The text of the files a split .sh test sources from its own directory (`. "$(dirname "$0")/x_common.sh"`), where
    its setup, and so its helper call or its ticks, may live."""
    out = ""
    for name in SOURCED.findall(text):
        with suppress(OSError), open(os.path.join(d, name), encoding="utf-8", errors="replace") as f:
            out += "\n" + f.read()
    return out


def unshielded(d):
    """Test files in d with a line that runs `fleet tick` and no call of the helper."""
    out = []
    for n in sorted(os.listdir(d)):
        ext = os.path.splitext(n)[1]
        if not n.startswith("test_") or ext not in RUNS or n in EXEMPT:
            continue
        with open(os.path.join(d, n), encoding="utf-8", errors="replace") as f:
            text = f.read()
        text += with_sourced(d, text)
        code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        if ext == ".sh":  # a check's label may say "fleet tick: ..."
            code = [re.sub(r'^\s*(?:t|eq|neq|has|hasnt|hasnot) "[^"$]*"', "", ln) for ln in code]
        if any(RUNS[ext].search(ln) for ln in code) and not CALLS[ext].search(text):
            out.append(n)
    return out


class TestLint(unittest.TestCase):
    def test_fixtures(self):
        bad = {"test_a.sh": 'out=$("$FLEET" tick --no-hooks)\n', "test_b.sh": "x() { \"$ROOT/bin/fleet\" tick --json; }\n",
               "test_c.py": 'subprocess.run([FLEET, "tick"])\n', "test_d.py": 'self.b.fleet("tick", check=False)\n',
               "test_e.sh": '# no_host_tick "$T"\n"$LC" tick\n',
               "test_k.sh": '. "$(dirname "$0")/k_common.sh"\n"$LC" park x\n'}  # its common file ticks
        good = {"test_f.sh": 'no_host_tick "$T"\n"$LC" tick\n', "test_g.sh": '# "$LC" tick\n"$LC" park x\n',
                "test_h.py": 'def f():\n    e = no_host_tick(e, d)\n    run([FLEET, "tick"])\n',
                "test_i.py": 'x = {"name": "tick"}\n', "test_j.sh": 't "fleet tick: says so" has "$out" x\n',
                "test_l.sh": '. "$(dirname "$0")/l_common.sh"\n"$LC" tick\n'}  # its common file calls the helper
        common = {"k_common.sh": '"$LC" tick\n', "l_common.sh": 'no_host_tick "$T"\n'}
        with tempfile.TemporaryDirectory() as d:
            for n, s in dict(bad, **good, **common).items():
                with open(os.path.join(d, n), "w") as f:
                    f.write(s)
            self.assertEqual(unshielded(d), sorted(bad))

    def test_every_test_file_that_runs_fleet_tick_calls_the_helper(self):
        self.assertEqual(unshielded(HERE), [], "runs `fleet tick` on the host's browser and home: call no_host_tick "
                         "(test/no_host_tick.py or test/no_host_tick.sh) right after making the temp dir")


if __name__ == "__main__":
    unittest.main()
