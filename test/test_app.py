#!/usr/bin/env python3
"""fleet app (lib/fleet_app.py), the text side of the Fleet UI app (ui/src-tauri, which took over Fleet Desk, #124):
human-only verbs, deduped notifications, live desk URLs, the phone tunnel (same port, 127.0.0.1 only, Host check
intact), build and open on the new app, and Q698 parity for the app. No cargo, no network: the Rust source is read
as text, and build and open run with subprocess mocked."""
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
TAURI = os.path.join(ROOT, "ui", "src-tauri")
MAIN_RS = os.path.join(TAURI, "src", "main.rs")
CONF = os.path.join(TAURI, "tauri.conf.json")
LOADER = os.path.join(TAURI, "loader", "index.html")
sys.path[:0] = [LIB, os.path.join(ROOT, "test")]
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
import drop_lane_env  # noqa: E402,F401  (first: a lane's FLEET_NAME makes the human-only verbs refuse)
import fleet_app as fa  # noqa: E402


def scrubbed_env(extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("FLEET_") and not k.startswith("CLAUDE_CODE_") and k != "CLAUDECODE"
           and k not in ("TMUX", "TMUX_PANE")}  # #308: keep TMUX_TMPDIR, a child's tmux stays in the test's socket dir
    env.update(extra)
    return env


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="apptest-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        self.env = scrubbed_env({"FLEET_STATE": self.state})
        self.assertTrue(self.state.startswith(self.tmp))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seed_old_desks(self, retired=()):
        """A fleet that came from 0.x: roster rows for the four old desks, a retired record for each in RETIRED."""
        rows = {n: {"name": n, "role": n.lower(), "status": "parked", "cli": "claude", "at": "2026-11-30T18:00:00Z"}
                for n in ("WATCH", "LEARN", "LISTEN", "BROWSE")}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(rows, f)
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            json.dump({n: {"since": "2026-12-01T00:00:00Z", "by": "fleet update", "why": None, "retired": True,
                           "prior": None} for n in retired}, f)

    def run_fleet(self, *args, role=None):
        env = dict(self.env)
        if role:
            env.update(FLEET_NAME="tester", FLEET_ROLE=role)
        return subprocess.run([FLEET] + list(args), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=60)

    def call(self, frm, q):
        code = "import fleet_mesh as m; m.call_tool('decision_open', {'from': %r, 'question': %r})" % (frm, q)
        p = subprocess.run([sys.executable, "-c", code], cwd=LIB, env=self.env, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)

    def lesson(self, title, topic):
        p = self.run_fleet("learn", "add", "--kind", "doc", "--origin", "fleet", "--source", "s-%s" % title,
                           "--quote", "quote for %s" % title, "--title", title, "--topic", topic, "--teach", "explain")
        self.assertEqual(p.returncode, 0, p.stderr)

    def notify(self, *extra):
        p = self.run_fleet("app", "notify", "--json", *extra)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)


class TestHumanOnly(Base):
    def test_every_verb_refuses_a_role(self):
        for verb in ("urls", "serve", "notify", "tunnel"):
            p = self.run_fleet("app", verb, role="worker")
            self.assertEqual(p.returncode, 4, (verb, p.stdout, p.stderr))
            self.assertIn("FAIL role worker", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.state, fa.SEEN_FILE)))

    def test_human_runs_them(self):
        p = self.run_fleet("app", "urls", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = json.loads(p.stdout)
        self.assertEqual([r["name"] for r in rows], ["decisions", "route"])
        self.assertFalse(any(r["alive"] for r in rows))  # nothing serves in a fresh state


class TestDesksOfThisFleet(Base):
    """Issue #984: the Desks menu lists the desks this fleet has, not a fixed list."""

    def listed(self):
        p = self.run_fleet("app", "urls", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        return [(r["name"], r["key"]) for r in json.loads(p.stdout)]

    def test_a_new_1x_fleet_has_no_old_desks(self):
        self.assertEqual(self.listed(), [("decisions", "1"), ("route", "5")])

    def test_a_fleet_that_still_runs_them_keeps_them(self):
        self.seed_old_desks()
        self.assertEqual(self.listed(), [("decisions", "1"), ("learn", "2"), ("lesson", "3"), ("watch", "4"),
                                         ("route", "5")])

    def test_an_updated_fleet_drops_the_retired_ones_though_their_rows_stay(self):
        self.seed_old_desks(retired=("WATCH", "LEARN", "LISTEN", "BROWSE"))
        self.assertEqual(self.listed(), [("decisions", "1"), ("route", "5")])
        self.seed_old_desks(retired=("LEARN",))  # each desk on its own record
        self.assertEqual(self.listed(), [("decisions", "1"), ("watch", "4"), ("route", "5")])

    def test_a_damaged_record_lists_none_of_them(self):
        self.seed_old_desks()
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.listed(), [("decisions", "1"), ("route", "5")])


class TestAppHubCallerGuard(Base):
    HUB_URL = "http://127.0.0.1:7343/?t=test-token"

    def save_hub_url(self):
        with open(os.path.join(self.state, "ui.url"), "w") as f:
            f.write(self.HUB_URL + "\n")

    def test_app_commands_gate_the_running_hub_token(self):
        self.save_hub_url()
        for verb in ("urls", "serve", "tunnel"):
            for caller, code in (({}, 0), ({"FLEET_NAME": "tester"}, 4),
                                 ({"FLEET_NAME": "DECIDE", "FLEET_ROLE": "decide"}, 4)):
                with (self.subTest(verb=verb, caller=caller),
                      mock.patch.dict(os.environ, dict(self.env, **caller), clear=True),
                      mock.patch.object(fa.urllib.request, "urlopen") as probe,
                      mock.patch.object(fa.subprocess, "Popen") as spawn,
                      mock.patch("sys.stdout", new_callable=io.StringIO) as out,
                      mock.patch("sys.stderr", new_callable=io.StringIO) as err):
                    probe.return_value.__enter__.return_value.status = 200
                    self.assertEqual(fa.main([verb]), code, out.getvalue() + err.getvalue())
                    spawn.assert_not_called()
                    if code == 0:
                        self.assertIn("?t=test-token", out.getvalue())
                    else:
                        probe.assert_not_called()
                        self.assertEqual(out.getvalue(), "")

    def test_app_serve_gates_starting_a_cold_hub(self):
        def start_stub(*args, **kwargs):
            self.save_hub_url()

        for caller, code in (({}, 0), ({"FLEET_NAME": "tester"}, 4)):
            with (self.subTest(caller=caller),
                  mock.patch.dict(os.environ, dict(self.env, **caller), clear=True),
                  mock.patch.object(fa.urllib.request, "urlopen") as probe,
                  mock.patch.object(fa.subprocess, "Popen", side_effect=start_stub) as spawn,
                  mock.patch("sys.stdout", new_callable=io.StringIO) as out,
                  mock.patch("sys.stderr", new_callable=io.StringIO) as err):
                probe.return_value.__enter__.return_value.status = 200
                self.assertEqual(fa.main(["serve"]), code, out.getvalue() + err.getvalue())
                if code == 0:
                    spawn.assert_called_once()
                    self.assertIn("?t=test-token", out.getvalue())
                    os.remove(os.path.join(self.state, "ui.url"))
                else:
                    spawn.assert_not_called()
                    probe.assert_not_called()
                    self.assertEqual(out.getvalue(), "")


class TestNotify(Base):
    def setUp(self):
        super().setUp()
        self.lessons(True)

    def lessons(self, on):
        with open(os.path.join(self.state, "decisions-lessons.json"), "w") as f:
            json.dump({"on": on}, f)

    def test_no_lesson_notice_while_lessons_are_off(self):  # #977
        self.call("lane-a", "Ship tonight?")
        self.lesson("tunnel", "net")
        os.unlink(os.path.join(self.state, "decisions-lessons.json"))
        self.assertEqual([n["body"] for n in self.notify()], ["Ship tonight?"])
        self.lessons(True)
        self.assertEqual([n["title"] for n in self.notify()], ["LEARN: lesson waiting on net"])

    def test_calls_and_lessons_fire_once(self):
        self.call("lane-a", "Ship tonight?")
        self.call("lane-b", "Fixed ports?")
        self.lesson("tunnel", "net")
        self.lesson("loopback", "net")
        self.lesson("dedupe", "app")
        first = self.notify()
        ids = sorted(n["id"].split(":")[0] for n in first)
        self.assertEqual(ids, ["call", "call", "lessons", "lessons"], first)
        self.assertTrue(any(n["title"].startswith("DECIDE: Q") and "Ship tonight?" == n["body"] for n in first))
        net = [n for n in first if n["title"] == "LEARN: lesson waiting on net"]
        self.assertEqual(len(net), 1)
        self.assertIn("2 new lesson row(s)", net[0]["body"])
        # a second poll (a new process, as after an app restart): nothing again
        self.assertEqual(self.notify(), [])
        # a new lesson on a topic already notified fires that topic once, counting only the new row
        self.lesson("ssh agent", "net")
        again = self.notify()
        self.assertEqual(len(again), 1, again)
        self.assertIn("1 new lesson row(s)", again[0]["body"])
        # a new call fires once
        self.call("lane-c", "Rename the app?")
        new = self.notify()
        self.assertEqual([n["body"] for n in new], ["Rename the app?"])
        self.assertEqual(self.notify(), [])
        with open(os.path.join(self.state, fa.SEEN_FILE)) as f:
            seen = json.load(f)["seen"]
        self.assertEqual(sorted(k for k in seen if k.startswith("call:")), ["call:Q1", "call:Q2", "call:Q3"])
        self.assertEqual(len([k for k in seen if k.startswith("lesson:")]), 4)

    def test_dry_run_records_nothing(self):
        self.call("lane-a", "Ship tonight?")
        self.assertEqual(len(self.notify("--dry-run")), 1)
        self.assertEqual(len(self.notify("--dry-run")), 1)
        self.assertEqual(len(self.notify()), 1)
        self.assertEqual(self.notify(), [])

    def test_a_burst_is_one_summary(self):
        for i in range(fa.MAX_BURST + 2):
            self.call("lane-%d" % i, "Question number %d?" % i)
        out = self.notify()
        self.assertEqual(len(out), 1, out)
        self.assertIn("%d new call(s)" % (fa.MAX_BURST + 2), out[0]["body"])
        self.assertEqual(self.notify(), [])

    def test_no_double_fire_when_decisions_serve_notifies(self):
        self.call("lane-a", "Ship tonight?")
        with mock.patch.dict(os.environ, {"FLEET_STATE": self.state}, clear=False):
            os.environ.pop("FLEET_ROLE", None)
            with mock.patch.object(fa, "_decisions_notifies_itself", return_value=True):
                self.assertEqual(fa.notify(), [])  # decisions serve fires it; the app stays quiet
            with mock.patch.object(fa, "_decisions_notifies_itself", return_value=False):
                self.assertEqual(fa.notify(), [])  # and it was marked, so it never fires later either

    def test_a_broken_source_is_skipped(self):
        self.lesson("tunnel", "net")
        with mock.patch.dict(os.environ, {"FLEET_STATE": self.state}, clear=False):
            os.environ.pop("FLEET_ROLE", None)
            with mock.patch.object(fa, "open_calls", side_effect=ValueError("half-written file")):
                out = fa.notify()
        self.assertEqual([n["title"] for n in out], ["LEARN: lesson waiting on net"])


class TestServeAndTunnel(Base):
    def setUp(self):
        super().setUp()
        self.ports = {"ui": free_port()}  # one hub (fleet ui serve, Q700): one port for every desk
        with open(os.path.join(self.state, "app.json"), "w") as f:
            json.dump({"ports": self.ports}, f)
        self.lesson("tunnel", "net")

    def tearDown(self):
        for s in fa.SERVERS:
            for line in subprocess.run(["lsof", "-t", "-iTCP:%d" % self.ports[s], "-sTCP:LISTEN"],
                                       stdout=subprocess.PIPE, universal_newlines=True).stdout.split():
                try:
                    os.kill(int(line), 15)
                except (ValueError, OSError):
                    pass
        time.sleep(0.3)
        super().tearDown()

    def get(self, port, path, host):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path, headers={"Host": host})
        r = c.getresponse()
        r.read()
        c.close()
        return r.status

    def test_serve_starts_the_hub_on_loopback(self):
        self.seed_old_desks()
        p = self.run_fleet("app", "serve", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        rows = {r["name"]: r for r in json.loads(p.stdout)}
        port = self.ports["ui"]
        tokens = set()
        for name, tab in (("decisions", "decide"), ("learn", "learn"), ("watch", "watch"), ("route", "route")):
            with open(os.path.join(self.state, "app-ui.log")) as f:
                self.assertTrue(rows[name]["alive"], (name, rows[name], f.read()))
            self.assertTrue(rows[name]["url"].startswith("http://127.0.0.1:%d/%s/?t=" % (port, tab)), rows[name])
            tokens.add(rows[name]["url"].split("?t=")[1])
        self.assertEqual(len(tokens), 1, tokens)  # one token for every desk
        # #985: the app's menu shows Decisions on its CMD tab; the address above still serves the older page
        self.assertEqual([n for n, r in rows.items() if r["cmd"]], ["decisions"])
        path = rows["decisions"]["url"].split(str(port), 1)[1]
        self.assertEqual(self.get(port, path, "127.0.0.1:%d" % port), 200)
        self.assertEqual(rows["lesson"]["url"], rows["learn"]["url"] + "#lesson")
        for s, port in self.ports.items():
            out = subprocess.run(["lsof", "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN"], stdout=subprocess.PIPE,
                                 universal_newlines=True).stdout
            self.assertIn("127.0.0.1:%d" % port, out, s)
            self.assertNotIn("*:%d" % port, out, s)
        # a second serve starts nothing new: the same tokens
        again = {r["name"]: r for r in json.loads(self.run_fleet("app", "serve", "--json").stdout)}
        self.assertEqual(again["learn"]["url"], rows["learn"]["url"])

        # the tunnel: one ssh -N command, the same port on both ends, 127.0.0.1 on both ends
        t = self.run_fleet("app", "tunnel", "me@mac").stdout
        cmd = t.splitlines()[0]
        self.assertTrue(cmd.startswith("ssh -N ") and cmd.endswith(" me@mac"), cmd)
        fwd = re.findall(r"-L (\S+)", cmd)
        self.assertEqual(len(fwd), 1)
        for s, port in self.ports.items():
            self.assertIn("127.0.0.1:%d:127.0.0.1:%d" % (port, port), fwd)
        self.assertIn(rows["lesson"]["url"], t)
        # why the same port: the page checks Host. Through the tunnel the phone sends Host 127.0.0.1:<port>
        tok = rows["learn"]["url"].split("?t=")[1]
        lp = self.ports["ui"]
        self.assertEqual(self.get(lp, "/learn/?t=" + tok, "127.0.0.1:%d" % lp), 200)
        self.assertEqual(self.get(lp, "/learn/?t=" + tok, "127.0.0.1:%d" % (lp + 1)), 403)  # another local port
        self.assertEqual(self.get(lp, "/learn/?t=" + tok, "mac.example:%d" % lp), 403)  # not a loopback name
        self.assertEqual(self.get(lp, "/learn/", "127.0.0.1:%d" % lp), 403)  # no token

    def test_stale_url_file_is_not_alive(self):
        self.seed_old_desks()
        dead = free_port()
        with open(os.path.join(self.state, "ui.url"), "w") as f:
            f.write("http://127.0.0.1:%d/?t=old\n" % dead)
        rows = {r["name"]: r for r in json.loads(self.run_fleet("app", "urls", "--json").stdout)}
        self.assertFalse(rows["learn"]["alive"])
        self.assertFalse(rows["lesson"]["alive"])
        # a non-loopback URL in the file is never offered
        with open(os.path.join(self.state, "ui.url"), "w") as f:
            f.write("http://10.0.0.5:7343/?t=x\n")
        rows = {r["name"]: r for r in json.loads(self.run_fleet("app", "urls", "--json").stdout)}
        self.assertIsNone(rows["learn"]["url"])


class TestBuildAndOpen(unittest.TestCase):
    """`fleet app build|open` build and open the new app (ui/src-tauri), the same one `fleet ui` opens."""

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("FLEET_ROLE", None)
        self.tmp = tempfile.mkdtemp(prefix="apptest-build-")
        os.environ["CARGO_TARGET_DIR"] = self.tmp

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_desk_ui_is_retired(self):
        self.assertFalse(os.path.exists(os.path.join(ROOT, "app", "desk-ui")))
        self.assertEqual(fa.APP_DIR, TAURI)
        self.assertTrue(os.path.isfile(MAIN_RS))

    def test_build_runs_the_fleet_ui_build(self):
        calls = []

        def fake_call(argv, cwd=None, env=None):
            calls.append((argv[1:], cwd, env.get("CARGO_TARGET_DIR")))
            return 0
        with mock.patch("shutil.which", return_value="/bin/bun"), \
                mock.patch.object(fa.fleet_ui, "_swap_page") as swap, \
                mock.patch.object(fa.fleet_ui.subprocess, "call", side_effect=fake_call):
            self.assertEqual(fa.main(["build"]), 0)
        new, dist = swap.call_args.args  # built beside the page in use, then swapped in (#1009)
        self.assertEqual(dist, os.path.join(ROOT, "ui", "dist"))
        self.assertEqual([c[0] for c in calls],
                         [["install", "--frozen-lockfile"], ["run", "build", "--outDir", new],
                          ["run", "tauri", "build"]])
        self.assertEqual({c[1] for c in calls}, {os.path.join(ROOT, "ui")})
        self.assertEqual({c[2] for c in calls}, {self.tmp})  # the target dir stays outside the repo

    def test_build_refuses_a_role(self):
        os.environ["FLEET_ROLE"] = "worker"
        with mock.patch.object(fa.fleet_ui.subprocess, "call") as call:
            self.assertEqual(fa.main(["build"]), 4)
        call.assert_not_called()

    def test_open_needs_a_built_app(self):
        with mock.patch.object(fa.subprocess, "Popen") as popen:
            self.assertEqual(fa.main(["open"]), 1)
        popen.assert_not_called()

    def test_open_opens_the_new_app(self):
        bundle = os.path.join(self.tmp, "release", "bundle", "macos", "Fleet UI.app")
        os.makedirs(bundle)
        self.assertEqual(fa.app_path(), bundle)
        self.assertEqual(fa.app_path(), fa.fleet_ui.app_path())  # the one `fleet ui` opens
        os.environ["FLEET_OPEN_CMD"] = "open -g"
        with mock.patch.object(fa.subprocess, "Popen") as popen:
            self.assertEqual(fa.main(["open"]), 0)
        self.assertEqual(popen.call_args[0][0], ["open", "-g", bundle])


class TestOpenCallerGuard(Base):
    def setUp(self):
        Base.setUp(self)
        self.env["FLEET_UI_DIST"] = os.path.join(self.state, "dist")  # never this checkout's own page (#1009)

    def test_open_checks_caller_before_starting_a_hub_or_app(self):
        ui = fa.fleet_ui
        routes = ((ui, []), (ui, ["open", "--browser"]), (fa, ["open"]))
        for module, args in routes:
            for caller in ({"FLEET_NAME": "tester"}, {"FLEET_NAME": "tester", "FLEET_ROLE": "worker"},
                           {"FLEET_NAME": "DECIDE", "FLEET_ROLE": "decide"}):
                with self.subTest(command=(module.__name__, args), caller=caller), \
                        mock.patch.dict(os.environ, dict(self.env, **caller), clear=True), \
                        mock.patch.object(ui, "ensure_hub", return_value="http://127.0.0.1:7343/?t=test-token") as hub, \
                        mock.patch.object(ui, "app_path", return_value="/scratch/fleet-ui") as app, \
                        mock.patch.object(ui.subprocess, "Popen") as spawn, \
                        mock.patch("sys.stdout") as out, mock.patch("sys.stderr"):
                    self.assertEqual(module.main(args), 4)
                    hub.assert_not_called()
                    app.assert_not_called()
                    spawn.assert_not_called()
                    out.write.assert_not_called()

    def test_operator_opens_native_app_with_clean_caller_environment(self):
        ui = fa.fleet_ui
        env = dict(self.env, FLEET_NAME="", FLEET_ROLE="", FLEET_SIDE="")
        for module, args in ((ui, []), (fa, ["open"])):
            with self.subTest(module=module.__name__), \
                    mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(ui, "ensure_hub"), \
                    mock.patch.object(ui, "app_path", return_value="/scratch/fleet-ui"), \
                    mock.patch.object(ui.subprocess, "Popen") as spawn, mock.patch("sys.stdout"):
                self.assertEqual(module.main(args), 0)
                spawn.assert_called_once()
                self.assertEqual(spawn.call_args.args[0], ["/scratch/fleet-ui"])
                self.assertIn("env", spawn.call_args.kwargs)
                child = spawn.call_args.kwargs["env"]
                self.assertEqual(child["FLEET_STATE"], self.state)
                self.assertFalse({"FLEET_NAME", "FLEET_ROLE", "FLEET_SIDE"} & child.keys())

    def test_operator_opens_browser_with_running_hub_token(self):
        ui = fa.fleet_ui
        with mock.patch.dict(os.environ, dict(self.env, FLEET_OPEN_CMD="browser-stub"), clear=True), \
                mock.patch.object(ui, "ensure_hub", return_value="http://127.0.0.1:7343/?t=test-token"), \
                mock.patch.object(ui, "app_path") as app, mock.patch.object(ui.subprocess, "Popen") as spawn, \
                mock.patch("sys.stdout"):
            self.assertEqual(ui.main(["open", "--browser"]), 0)
            self.assertEqual(spawn.call_args.args[0], ["browser-stub", "http://127.0.0.1:7343/app/?t=test-token"])
            app.assert_not_called()


class TestAppParity(unittest.TestCase):
    """Q698 for the Fleet UI app: the app is a superset of the pane. Every app action runs a `fleet app` or
    `fleet ui` verb, every desk in its menu has a pane command, and the app ships no copy of a desk page."""

    def setUp(self):
        self.rs = open(MAIN_RS).read()
        self.code = self.rs.split("#[cfg(test)]", 1)[0]

    def test_every_tauri_command_maps_to_a_verb(self):
        handler = re.search(r"generate_handler!\[([^\]]*)\]", self.code)
        cmds = sorted(x.strip() for x in handler.group(1).split(",") if x.strip()) if handler else []
        self.assertEqual(len(re.findall(r"#\[tauri::command\]", self.code)), len(cmds))
        self.assertEqual(cmds, sorted(fa.COMMANDS))
        for verbs in fa.COMMANDS.values():
            for v in verbs.split("|"):
                self.assertIn(v, fa.VERBS)

    def test_rust_runs_only_known_verbs(self):
        lits = re.findall(r'fleet_app\(&\[\s*(?:if [^{]+\{\s*"(\w+)"\s*\}\s*else\s*\{\s*"(\w+)"\s*\}|"(\w+)")', self.code)
        used = {v for t in lits for v in t if v}
        self.assertEqual(used, {"notify", "urls", "serve"})
        self.assertLessEqual(used, set(fa.VERBS))
        ui = set(re.findall(r'fleet_ui\(&\[\s*"(\w+)"', self.code))
        self.assertEqual(ui, set(fa.UI_VERBS))
        # The Python commands apply the shared caller guard to the inherited environment.
        self.assertEqual(self.code.count('Command::new("python3")'), 1)
        kit_cmd = self.code.split("fn kit_cmd(", 1)[1].split("\n}", 1)[0]
        self.assertNotIn("env_remove", kit_cmd)
        self.assertNotIn("env_clear", kit_cmd)
        self.assertNotIn("FLEET_", kit_cmd)
        scripts = set(re.findall(r'kit_cmd\("(\w+\.py)"', self.code))
        self.assertEqual(scripts, {"fleet_ui.py", "fleet_app.py"})

    def test_notifications_come_from_fleet_app_notify(self):
        loop = self.code.split("fn notify_loop(", 1)[1].split("\nfn ", 1)[0]
        self.assertIn('fleet_app(&["notify", "--json"])', loop)
        self.assertIn("notification()", loop)
        self.assertIn("tauri_plugin_notification::init()", self.code)

    def test_menu_shortcuts(self):
        body = self.code.split("fn menu(", 1)[1].split("\nfn ", 1)[0]
        self.assertIn("desk_list(false)", body)  # the Desks menu is the desk list fleet_app.py prints
        self.assertIn('"CmdOrCtrl+0"', body)  # Cmd-0: the Fleet UI (<hub>/app/)
        self.assertIn("for n in 1..=9u8", body)  # Cmd-1..9: forwarded to the client's tab shortcuts
        self.assertIn('format!("CmdOrCtrl+{}", n)', body)
        self.assertIn('desk_accel(cfg!(windows), &d.key)', body)  # desk pages never take Cmd-<digit>
        accel = self.code.split("fn desk_accel(", 1)[1].split("\n}", 1)[0]
        self.assertIn('"CmdOrCtrl+Alt+{}"', accel)  # macOS and Linux, unchanged
        self.assertIn('"Ctrl+Shift+{}"', accel)  # Windows: Ctrl+Alt is AltGr there (#983)
        keys = [d["key"] for d in fa.DESKS]
        self.assertEqual(len(keys), len(set(keys)))
        for d in fa.DESKS:
            self.assertIn(d["server"], fa.SERVERS)
            self.assertTrue(d["pane"].startswith("fleet "), d)
            self.assertRegex(d["key"], r"^[1-9]$")

    def test_windows_hears_the_shortcuts_while_the_page_has_focus(self):
        """Issue #983: WebView2 keeps the keys, so the menu's own accelerators never fire; the app must ask for them.
        A source check: only a Windows PC can press the keys (docs/ui/windows.md). The mapping has Rust tests."""
        self.assertIn("add_AcceleratorKeyPressed(", self.code)
        hook = self.code.split("fn hook_shortcuts(", 1)[1].split("\n}", 1)[0]
        for want in ("shortcut_id(", "SetHandled(true)", "on_menu("):
            self.assertIn(want, hook)
        self.assertIn("hook_shortcuts(", self.code.split("fn main()", 1)[1])

    def test_decisions_opens_the_cmd_tab_by_click_and_by_shortcut(self):
        """#985: every way in (menu click, accelerator, the Windows key hook) ends in open_desk, which has no OS branch.
        Where each desk goes has Rust tests (desk_target, same_page)."""
        desk = self.code.split("fn open_desk(", 1)[1].split("\n}", 1)[0]
        self.assertIn("desk_target(&d)", desk)
        self.assertIn("if d.cmd {\n                show_cmd(", desk)
        cmd = self.code.split("fn show_cmd(", 1)[1].split("\n}", 1)[0]
        self.assertIn("tab_key_js(1,", cmd)
        for body in (desk, cmd):
            self.assertNotIn("windows", body)
        self.assertIn("open_desk(", self.code.split("fn on_menu(", 1)[1].split("\n}", 1)[0])

    def test_tab_key_forward_is_pinned(self):
        # the exact event fe-shell handles; main.rs has Rust unit tests on the same string
        tests = self.rs.split("#[cfg(test)]", 1)[1]
        self.assertIn('fn tab_key_shape_mac()', tests)
        self.assertIn('metaKey: true, \\\n             ctrlKey: false', tests)

    def test_every_desk_has_a_pane_command(self):
        env = scrubbed_env({"FLEET_STATE": tempfile.mkdtemp(prefix="apptest-help-")})
        helps = {
            "decisions": subprocess.run([FLEET, "decisions", "-h"], env=env, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, universal_newlines=True).stdout,
            "learn": subprocess.run([FLEET, "learn", "help"], env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, universal_newlines=True).stdout,
            "watch": open(os.path.join(ROOT, "bin", "fleet-watch")).read(),
        }
        top = open(FLEET).read()  # a top-level verb (`fleet ls`) is in bin/fleet's own usage header
        shutil.rmtree(env["FLEET_STATE"], ignore_errors=True)
        for d in fa.DESKS:
            for cmd in d["pane"].split(";"):
                words = cmd.split()
                self.assertEqual(words[0], "fleet", d)
                if len(words) == 2:
                    self.assertIn("#   fleet %s " % words[1], top, (d["name"], cmd))
                    continue
                self.assertIn(words[2], helps[words[1]], (d["name"], cmd))

    def test_no_fork_of_a_desk_page(self):
        conf = json.load(open(CONF))
        self.assertEqual(conf["build"]["frontendDist"], "./loader")
        app_files = []
        for dp, dirs, fs in os.walk(TAURI):
            dirs[:] = [x for x in dirs if x not in ("gen", "target")]
            app_files += [os.path.join(dp, f) for f in fs if f.endswith((".html", ".js", ".rs"))]
        self.assertIn(LOADER, app_files)
        self.assertIn(MAIN_RS, app_files)
        pages = [open(os.path.join(LIB, p)).read() for p in os.listdir(LIB) if p.endswith("-ui.html")]
        self.assertTrue(pages)
        for f in app_files:
            body = open(f).read()
            for page in pages:
                # no 3 consecutive lines of a desk page in the app
                lines = [l for l in page.splitlines() if len(l.strip()) > 30]
                for i in range(len(lines) - 2):
                    self.assertNotIn("\n".join(lines[i:i + 3]), body, f)

    def test_remote_pages_get_no_ipc(self):
        cap = json.load(open(os.path.join(TAURI, "capabilities", "default.json")))
        self.assertTrue(cap.get("local"))
        self.assertNotIn("remote", cap)
        self.assertEqual(cap["windows"], ["main"])
        self.assertFalse(json.load(open(CONF))["app"].get("withGlobalTauri"))


if __name__ == "__main__":
    unittest.main()
