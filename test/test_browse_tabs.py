# own-tmux: tmux here is a stub script on PATH, no real server
"""Fleet browser reservations through the CLI and tick, with a private CDP fixture."""

import contextlib
import fcntl
import http.server
import json
import os
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from test.loopback_httpd import ThreadingServer
from test.no_host_tick import no_host_tick

ROOT = Path(__file__).resolve().parents[1]
OWNER, OTHER = "tabtest-owner", "tabtest-other"
ADDRESS = "https://example.test/document?token=PRIVATE-FIXTURE"
NOW = 1800000000
# for a command that should end by itself: one took 18 s of a 20 s cap on a CI runner. Under 60, the fixtures' hang.
CHILD_TIMEOUT = 55
# for a whole `desks up` or `desks restart`: hundreds of short bash and python starts, no one long wait. A restart that
# takes 5 s on an idle box was still working at 55 s with 8 busy loops on its 2 CPUs (#889). Only a hang gets here.
DESKS_TIMEOUT = 300

TOOLKIT = r"""
import json, os, signal, sys, time
from pathlib import Path
root = Path(os.environ["TAB_TEST_FIXTURE"])
origins = Path(os.environ["CDP_ARTIFACT_DIR"])
fixture = root / "targets.json"
rows = json.loads(fixture.read_text())
def tool(verb, args):
    with (root / "calls.jsonl").open("a") as f:
        print(json.dumps([verb, args]), file=f)
    if (root / ("slow-" + verb)).exists():
        time.sleep(60)
    assert not any("PRIVATE-FIXTURE" in arg for arg in sys.argv)
    assert verb != "evaluate_script", "a script in the page counts as use"
    if verb in ("list_pages", "inspect_page_close_state"):
        if "CDP_REQUIRE_LEASE" in os.environ:
            (root / "strict-mode-exposed").touch()
    if verb == "list_pages":
        if (root / "crash-preflight").exists():
            sys.exit(4)
        marker = root / "fail-connect"
        if marker.exists():
            marker.unlink()
            raise ValueError("could not connect")
        return dict(pages=rows, count=len(rows))
    if verb == "inspect_page_close_state":
        tab = next(t for t in rows if t["id"] == args["target"])
        if tab.get("malformedResult"):
            print("[]", flush=True)
            sys.exit(4)
        if tab.pop("changeDuringInspection", False):
            tab["fixtureMode"] = "form has unsaved input"
            fixture.write_text(json.dumps(rows))
        return dict(documentId="DOC-" + tab["id"])
    if verb == "new_page":
        if (root / "refuse-create").exists():
            raise ValueError("agent-tab cap reached")
        if (root / "refuse-handshake").exists():
            raise ValueError("WebSocket connection to 'ws://localhost/devtools/browser/x' failed: Expected 101 status code")
        if (root / "lose-before-create").exists():
            sys.exit(4)
        target = "REOPENED"
        rows.append(dict(id=target, type="page", url=args["url"]))
        fixture.write_text(json.dumps(rows))
        origin = dict(backend="chrome", targetId=target, label=args["label"], openedBy="server",
                      kept=False, createdAt=int(time.time()*1000))
        (origins / ("origin-chrome-" + target + ".json")).write_text(json.dumps(origin))
        if (root / "lose-reopen-reply").exists():
            sys.exit(4)
        return dict(targetId=target)
    if verb == "close_page":
        assert args == dict(target=args["target"], ifUntouched="DOC-" + args["target"])
        mode = next(t for t in rows if t["id"] == args["target"]).get("fixtureMode", "a tool has run on the page")
        if mode != "unused":
            return dict(success=False, status="kept", reason=mode)
        if (root / "odd-reason").exists():
            return dict(success=False, status="kept", reason=dict(text="kept"))
        if args["target"] != "REFUSED":
            fixture.write_text(json.dumps([t for t in rows if t["id"] != args["target"]]))
        return dict(success=True)
    if verb == "navigate_page":
        target = next(t for t in rows if t["id"] == args["target"])
        target["url"] = (root / "redirect").read_text() if (root / "redirect").exists() else args["url"]
        fixture.write_text(json.dumps(rows))
        if (root / "lose-navigation-reply").exists():
            sys.exit(4)
        return dict(url=args["url"])
    raise AssertionError(verb)

if len(sys.argv) > 1:
    assert sys.argv[1] == "release_page"
    (root / "release-page").touch()
    _, target, _ = sys.argv[3].split(":")
    (origins / ("lease-chrome-" + target + ".json")).unlink()
    closed = sys.argv[4:] != ["--close", "false"]
    if closed:
        fixture.write_text(json.dumps([t for t in rows if t["id"] != target]))
    else:
        path = origins / ("origin-chrome-" + target + ".json")
        if path.exists():
            origin = json.loads(path.read_text())
            origin.update(kept=True, keptWhy="released")
            path.write_text(json.dumps(origin))
    print(json.dumps(dict(released=True, closed=closed, targetId=target)))
    sys.exit(0)
for raw in sys.stdin:
    request = json.loads(raw)
    if request["method"] == "initialize":
        if (root / "slow-start").exists():
            (root / "started").touch()
            time.sleep(60)
        version = root / "toolkit-version"
        response = dict(protocolVersion="2024-11-05", serverInfo=dict(
            name="cdp-toolkit", version=json.loads(version.read_text()) if version.exists() else "3.15.0"))
    elif request["method"] == "tools/call":
        try:
            value = tool(request["params"]["name"], request["params"]["arguments"])
            response = dict(content=[dict(type="text", text=json.dumps(value))])
        except ValueError as exc:
            response = dict(isError=True, content=[dict(type="text", text="Error: " + str(exc))])
    else:
        continue
    print(json.dumps(dict(jsonrpc="2.0", id=request["id"], result=response)), flush=True)
"""


class ReservationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = no_host_tick(os.environ.copy(), temp.name)
        for key in ("TMUX", "TMUX_PANE", "FLEET_ROLE", "FLEET_BROWSER_RELAUNCH"):
            self.env.pop(key, None)
        self.state = self.root / "fleet"
        self.art = self.root / "cdp"
        self.roster = self.state / "roster.json"
        self.pages = self.root / "targets.json"
        self.instance = "browser-one"
        self.hold_listing = False
        self.listing_read = threading.Event()
        self.resume_listing = threading.Event()
        self.addCleanup(self.resume_listing.set)
        self.rows = {lane: dict(status="live", pane="%%%d" % i, session_id="session-" + lane)
                     for i, lane in enumerate((OWNER, OTHER))}
        for path in (self.art, self.state / "launch", self.root / "bin"):
            path.mkdir(parents=True)
        # Use fleet's real pane-ownership parser on private, deterministic tmux output.
        tmux = (self.root / "bin" / "tmux").resolve()
        tmux.write_text("#!/bin/sh\ncase \"$*\" in *list-panes*)\ncat \"$TAB_TEST_FIXTURE/panes\";; esac\n")
        tmux.chmod(0o700)
        (self.root / "panes").write_text("".join(
            f"{row['pane']}\t0\t{os.getpid()}\t{NOW}\tbash {self.state}/launch/{lane}.sh\n"
            for lane, row in self.rows.items()))
        self.write_roster()
        self.pages.write_text("[]")
        toolkit = self.root / "toolkit.py"
        toolkit.write_text(TOOLKIT)
        test = self

        class CDP(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path == "/json/list":
                    if test.hold_listing:
                        test.listing_read.set()
                        test.resume_listing.wait(5)
                    body = test.pages.read_bytes()
                elif self.path == "/json/version":
                    body = json.dumps({"webSocketDebuggerUrl":
                        f"ws://127.0.0.1:{self.server.server_port}/devtools/browser/{test.instance}"}).encode()
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingServer(("127.0.0.1", 0), CDP)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        self.env.update(FLEET_STATE=str(self.state), CDP_ARTIFACT_DIR=str(self.art),
                        FLEET_TMUX_SOCKET="tabtest-private", CDP_BASE=base, FLEET_CDP_URL=base,
                        FLEET_CDP_CLI=shlex.join([sys.executable, str(toolkit)]),
                        TAB_TEST_FIXTURE=str(self.root), FLEET_TICK_NO_MESH_SCAN="1",
                        FLEET_SIDE_WATCH_SPAWN="0", PATH=self.stub_tmux_path(tmux, self.env["PATH"]))

    # One shadow per PATH directory for the whole class: it holds every tool of that directory but tmux, and its
    # contents depend only on the directory, so the tests share it instead of each linking hundreds of tools. Made on
    # first use, since test_replay_tabs calls setUp without setUpClass; a TemporaryDirectory left over at exit removes
    # itself.
    shadow_dir = None
    shadows = {}

    @classmethod
    def tearDownClass(cls):
        if cls.shadow_dir is not None:
            cls.shadow_dir.cleanup()
            cls.shadow_dir, cls.shadows = None, {}

    def stub_tmux_path(self, tmux, inherited_path):
        directories = [str(tmux.resolve().parent)]
        cls = type(self)
        if cls.shadow_dir is None:
            cls.shadow_dir, cls.shadows = tempfile.TemporaryDirectory(prefix="tabtest-path"), {}
        root, made = Path(cls.shadow_dir.name), cls.shadows
        for entry in inherited_path.split(os.pathsep):
            source = Path(entry).resolve()
            if os.path.lexists(source / "tmux"):
                # Keep the other tools available without retaining a host tmux
                # fallback, even if a late child loses the fixture directory.
                if source not in made:
                    shadow = root / f"path-{len(made)}"
                    shadow.mkdir()
                    for tool in source.iterdir():
                        if tool.name != "tmux" and tool.is_file() and os.access(tool, os.X_OK):
                            (shadow / tool.name).symlink_to(tool)
                    made[source] = shadow
                source = made[source]
            directories.append(str(source))
        return os.pathsep.join(directories)

    @contextlib.contextmanager
    def child(self, args, **kwargs):
        with subprocess.Popen(args, start_new_session=True, **kwargs) as process:
            try:
                yield process
            finally:
                # The real entry point can leave descendants after its wrapper
                # exits or times out. End only our isolated process group.
                # macOS refuses (EPERM) while only dead processes that nobody
                # has reaped yet are left in the group, so ask again.
                end = time.monotonic() + 5
                while True:
                    process.poll()
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        if time.monotonic() < end:
                            time.sleep(0.01)
                            continue
                        raise
                    break
                # Drain the pipes after cancellation so descendants have
                # released their inherited descriptors before fixture cleanup.
                process.communicate(timeout=5)

    def run_child(self, args, *, timeout, capture_output=False, **kwargs):
        if capture_output:
            kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with self.child(args, **kwargs) as process:
            output, errors = process.communicate(timeout=timeout)
            return subprocess.CompletedProcess(args, process.returncode, output, errors)

    def test_missing_stub_cannot_fall_back_to_host_tmux(self):
        host_bin = self.root / "host-bin"
        host_bin.mkdir()
        sentinel = host_bin / "tmux"
        sentinel.write_text("#!/bin/sh\nexit 99\n")
        sentinel.chmod(0o700)
        tmux = self.root / "bin" / "tmux"
        path = self.stub_tmux_path(tmux, str(host_bin) + os.pathsep + self.env["PATH"])
        cmd = ["/bin/sh", "-c", "command -v tmux"]
        env = dict(self.env, PATH=path)
        self.assertEqual(self.run_child(cmd, env=env, capture_output=True, text=True,
                                        timeout=5).stdout.strip(), str(tmux.resolve()))
        tmux.unlink()
        self.assertNotEqual(self.run_child(cmd, env=env, timeout=5).returncode, 0)

    def test_cleanup_waits_for_a_dead_descendant_to_be_reaped(self):
        # The group's last member is dead, and its parent, outside the group, reaps it half a second later.
        code = """import os, time
r, w = os.pipe()
if os.fork() == 0:
    if os.fork() == 0:
        os._exit(0)
    os.setpgid(0, 0)
    time.sleep(0.1)
    os.write(w, b"x")
    time.sleep(0.5)
    os._exit(0)
os.read(r, 1)
"""
        result = self.run_child([sys.executable, "-c", code], env=self.env, timeout=10)
        self.assertEqual(result.returncode, 0)

    def test_timed_out_command_drains_its_descendants(self):
        cmd = ["/bin/sh", "-c", "sleep 60 & printf 'ready\\n'; wait"]
        with self.assertRaises(subprocess.TimeoutExpired) as result:
            with self.child(cmd, env=self.env, stdout=subprocess.PIPE) as process:
                self.assertEqual(process.stdout.readline(), b"ready\n")
                process.communicate(timeout=0.05)
        self.assertEqual(result.exception.timeout, 0.05)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        self.assertTrue(process.stdout.closed)

    def write_roster(self):
        self.roster.write_text(json.dumps(self.rows))

    def add_tab(self, target, mode="a tool has run on the page", *, label=OWNER, kept=False, human=False):
        rows = json.loads(self.pages.read_text())
        rows.append(dict(id=target, type="page", url=ADDRESS, fixtureMode=mode))
        self.pages.write_text(json.dumps(rows))
        if not human:
            (self.art / f"origin-chrome-{target}.json").write_text(json.dumps(dict(
                backend="chrome", targetId=target, openedBy="cli", kept=kept, createdAt=1000, label=label)))

    def fleet(self, *args, lane=OWNER, now=NOW, ok=True, timeout=CHILD_TIMEOUT, **settings):
        env = dict(self.env, FLEET_NAME=lane, FLEET_NOW=str(now), FLEET_BROWSE_IDLE_SECS="60")
        env.update(settings)
        result = self.run_child([str(ROOT / "bin" / "fleet"), *args], env=env, text=True,
                                capture_output=True, timeout=timeout)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return (result.stdout if ok else result.stderr).strip()

    def command(self, *args, **kwargs):
        return self.fleet("browse", "tabs", *args, **kwargs)

    def list_tabs(self, **kwargs):
        return json.loads(self.command("list", "--json", **kwargs))

    def targets(self):
        return {t["id"] for t in json.loads(self.pages.read_text())}

    def toolkit_calls(self):
        path = self.root / "calls.jsonl"
        return [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []

    def tab(self, target, **update):
        rows = json.loads(self.pages.read_text())
        if update:
            next(tab for tab in rows if tab["id"] == target).update(update)
        else:
            rows = [tab for tab in rows if tab["id"] != target]
        self.pages.write_text(json.dumps(rows))

    def test_owner_reconciles_disappearance_and_reopens_same_address_and_label(self):
        self.add_tab("AGENT", label="reference")
        lease = self.art / "lease-chrome-AGENT.json"
        lease.write_text(json.dumps(dict(label=OWNER, pid=os.getpid(), lastUsedAt=NOW * 1000, ttlMs=10 ** 15)))
        key = self.command("reserve", "AGENT")
        self.assertEqual(self.command("reserve", "AGENT"), key)
        self.assertEqual(self.list_tabs(lane=OTHER), {})
        self.assertIn("reserved by another lane",
                      self.fleet("browse", "claim", "AGENT", lane=OTHER, ok=False))
        self.assertIn("owned by this lane", self.command("reopen", key, lane=OTHER, ok=False))
        lease.unlink()
        self.fleet("tick", now=NOW + 59)
        self.assertEqual(self.targets(), {"AGENT"})
        self.assertEqual(self.toolkit_calls(), [])
        self.fleet("tick", now=NOW + 60)
        self.assertEqual(self.targets(), {"AGENT"})
        self.assertIn("a tool has run on the page", self.command("list"))
        self.assertNotIn("PRIVATE-FIXTURE", self.command("list", "--json"))
        self.tab("AGENT")
        self.fleet("tick", now=NOW + 61)
        self.assertIn(f"parked tab reservation {key}", self.fleet("tick", now=NOW + 121))
        self.assertEqual(self.list_tabs()[key]["state"], "parked")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual(self.command("reserve", "REOPENED"), key)
        self.assertEqual(self.targets(), {"REOPENED"})
        self.assertEqual(self.list_tabs()[key]["label"], "reference")
        opened = [args for verb, args in self.toolkit_calls() if verb == "new_page"]
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0]["url"].startswith("about:blank#fleet-"))
        self.assertEqual(opened[0]["label"], "reference")
        self.assertFalse(opened[0]["focus"])
        navigation = [args for verb, args in self.toolkit_calls() if verb == "navigate_page"]
        self.assertEqual([args["url"] for args in navigation], [ADDRESS])

    def test_positive_guard_requires_idle_and_verified_target_disappearance(self):
        for target in ("SAFE", "REFUSED"):
            self.add_tab(target, "unused")
            self.command("reserve", target)
        self.command("sweep", now=NOW + 59)
        self.assertEqual(self.targets(), {"SAFE", "REFUSED"})
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), {"REFUSED"})
        self.assertIn("browser did not confirm target disappeared", self.command("list"))
        self.assertEqual({r["state"] for r in self.list_tabs().values()}, {"open", "parked"})

    def test_parked_tab_reopens_at_its_address(self):
        self.add_tab("A", "unused")
        key = self.command("reserve", "A")
        self.assertIn(f"parked tab reservation {key}", self.fleet("tick", now=NOW + 60))
        self.assertEqual(self.targets(), set())
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual([t["url"] for t in json.loads(self.pages.read_text())], [ADDRESS])

    def test_kept_tab_is_asked_again_only_after_another_idle_period(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        for now in (60, 61, 119):
            self.command("sweep", now=NOW + now)
            self.assertEqual(self.list_tabs()[key]["reason"], "a tool has run on the page")
        self.assertEqual([verb for verb, _ in self.toolkit_calls()], ["inspect_page_close_state", "close_page"])
        self.tab("A", fixtureMode="unused")
        self.command("sweep", now=NOW + 119)
        self.assertEqual(self.targets(), {"A"})
        self.command("sweep", now=NOW + 120)
        self.assertEqual(self.targets(), set())

    def test_toolkit_that_could_lose_a_form_result_parks_nothing(self):
        self.add_tab("A", "unused")
        key = self.command("reserve", "A")
        version = self.root / "toolkit-version"
        for attempt, (value, reason) in enumerate((
                ("3.13.0", "cdp-toolkit 3.13.0 can't close a tab safely; it takes 3.15.0 or later"),
                ("3.14.0", "cdp-toolkit 3.14.0 can't close a tab safely; it takes 3.15.0 or later"),
                ("3.15.0-rc.1", "cdp-toolkit did not say which release it is"),
                (None, "cdp-toolkit did not say which release it is")), 1):
            version.write_text(json.dumps(value))
            self.command("sweep", now=NOW + 60 * attempt)
            self.assertEqual(self.list_tabs()[key]["reason"], reason)
        self.assertEqual(self.targets(), {"A"})
        self.assertEqual(self.toolkit_calls(), [])
        version.write_text(json.dumps("3.100.0"))
        self.command("sweep", now=NOW + 300)
        self.assertEqual(self.targets(), set())

    def test_missing_failing_or_slow_toolkit_keeps_the_tab_and_says_which(self):
        self.add_tab("A", "unused")
        key = self.command("reserve", "A")

        def reason_after(now, **settings):
            began = time.monotonic()
            # no assertion here depends on the 5 s / 8 s defaults; the slow stub sleeps 60 s, so 2 s still times out
            settings = dict(FLEET_BROWSE_SWEEP_INSPECT_TIMEOUT="2", FLEET_BROWSE_SWEEP_CLOSE_TIMEOUT="2", **settings)
            self.command("sweep", now=NOW + now, **settings)
            self.assertLess(time.monotonic() - began, 15)
            self.assertEqual(self.targets(), {"A"})
            return self.list_tabs()[key]["reason"]

        self.assertEqual(reason_after(60, FLEET_CDP_CLI=str(self.root / "missing")), "cdp-toolkit could not be started")
        self.assertEqual(reason_after(120, FLEET_CDP_CLI="false"), "cdp-toolkit stopped before it answered")
        (self.root / "slow-start").touch()
        self.assertEqual(reason_after(180), "cdp-toolkit did not answer in time")
        (self.root / "slow-start").unlink()
        (self.root / "slow-inspect_page_close_state").touch()
        self.assertEqual(reason_after(240), "toolkit inspect_page_close_state did not answer in time")

    def test_reason_that_is_not_text_keeps_the_reservation_listed(self):
        self.add_tab("A", "unused")
        key = self.command("reserve", "A")
        (self.root / "odd-reason").touch()
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), {"A"})
        self.assertEqual(self.list_tabs()[key]["reason"], "the browser did not close it")

    def test_live_lease_keeps_an_idle_tab(self):
        self.add_tab("A", "unused")
        key = self.command("reserve", "A")
        lease = self.art / "lease-chrome-A.json"
        # Unused for longer than the idle period, but its holder is alive and the lease has not expired.
        row = dict(backend="chrome", targetId="A", label=OWNER, pid=os.getpid(), nonce="a" * 24,
                   lastUsedAt=NOW * 1000, ttlMs=10 ** 15)
        lease.write_text(json.dumps(row))
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.list_tabs()[key]["reason"], "toolkit lease is still live")
        self.assertEqual(self.toolkit_calls(), [])
        lease.write_text(json.dumps(dict(row, lastUsedAt=1000, ttlMs=1)))
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), set())

    def test_changed_origin_keeps_an_idle_tab(self):
        self.add_tab("A", "unused")
        key = self.command("reserve", "A")
        path = self.art / "origin-chrome-A.json"
        origin = json.loads(path.read_text())
        for change in (dict(createdAt=2000), dict(label=OTHER), dict(kept=True, keptWhy="shown"), dict(openedBy="person")):
            with self.subTest(change=change):
                path.write_text(json.dumps(dict(origin, **change)))
                self.command("sweep", now=NOW + 60)
                self.assertEqual(self.list_tabs()[key]["reason"], "tab origin changed or unavailable")
        self.assertEqual(self.toolkit_calls(), [])
        path.write_text(json.dumps(origin))
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), set())

    def test_reopened_tab_does_not_inherit_the_last_try(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.command("sweep", now=NOW + 60)
        self.assertIn("triedAt", self.private_records()[key])
        self.instance = "browser-two"
        self.tab("A")
        self.assertEqual(self.command("reopen", key, now=NOW + 61), "REOPENED")
        self.assertNotIn("triedAt", self.private_records()[key])

    def test_lease_release_waits_for_a_sweep_and_the_tab_stays_usable(self):
        self.add_tab("A", "form has unsaved input")
        self.add_tab("B", "unused")
        key = self.command("reserve", "A")
        self.command("reserve", "B")
        token = self.claim_lease("A")
        (self.root / "slow-start").touch()
        env = dict(self.env, FLEET_NAME=OWNER, FLEET_NOW=str(NOW + 60), FLEET_BROWSE_IDLE_SECS="60")
        with self.child([str(ROOT / "bin" / "fleet"), "browse", "tabs", "sweep"], env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE) as sweep:
            deadline = time.monotonic() + 10
            while not (self.root / "started").exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            # The sweep holds the lock until the slow toolkit times out.
            self.assertIn("busy", self.command("reopen", key, ok=False))
            self.assertIn("(released)", self.fleet("browse", "release", token))
            sweep.communicate(timeout=10)
        self.assertFalse((self.art / "lease-chrome-A.json").exists())
        self.assertEqual(self.command("reopen", key), "A")
        self.assertEqual(self.command("reserve", "A"), key)

    def test_lease_release_that_stays_busy_keeps_the_lease_and_its_claim(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        token = self.claim_lease("A")
        # Only the wait is shortened; the command runs as it does for a lane.
        run = ("import sys; sys.path.insert(0, sys.argv.pop(1)); import fleet_browse as f; real = f.tab_lock\n"
               "f.tab_lock = lambda kind='claim', timeout=0.35: real(kind, timeout and min(timeout, 0.1))\n"
               "f.cmd_release(sys.argv[1:])")
        with self.ledger_path().with_suffix(".json.operations.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_child([sys.executable, "-c", run, str(ROOT / "lib"), "A"], text=True, capture_output=True,
                                    env=dict(self.env, FLEET_NAME=OWNER), timeout=CHILD_TIMEOUT)
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertIn("not released: browse state is busy", result.stdout)
        self.assertTrue((self.art / "lease-chrome-A.json").exists())
        self.assertFalse((self.root / "release-page").exists())
        self.assertIn("(released)", self.fleet("browse", "release", "A"))
        self.assertFalse((self.art / "lease-chrome-A.json").exists())
        self.assertEqual(self.command("reopen", key), "A")

    def test_unexpected_navigation_sticks_through_another_sweep(self):
        self.add_tab("B", "unused")
        b = self.command("reserve", "B")
        self.tab("B", url=ADDRESS + "&navigated=yes")
        self.command("sweep", now=NOW + 59)
        self.tab("B", url=ADDRESS)
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), {"B"})
        self.assertEqual(self.list_tabs()[b]["reason"], "tab navigated outside its reservation")
        self.tab("B")
        self.fleet("tick", now=NOW + 61)
        self.fleet("tick", now=NOW + 121)
        self.command("reopen", b)
        self.assertEqual([args["url"] for verb, args in self.toolkit_calls() if verb == "navigate_page"], [ADDRESS])

    def test_dirty_visible_and_human_tabs_stay_open(self):
        for target, mode in (("DIRTY", "form has unsaved input"), ("VISIBLE", "viewed, activated or navigated"),
                             ("UNKNOWN", "a tool has run on the page")):
            self.add_tab(target, mode)
            self.command("reserve", target)
        self.add_tab("PERSON", human=True)
        self.add_tab("KEPT", kept=True)
        for target in ("PERSON", "KEPT"):
            self.assertIn("agent-created", self.command("reserve", target, ok=False))
        self.fleet("tick", now=NOW + 60)
        self.assertEqual(self.targets(), {"DIRTY", "VISIBLE", "UNKNOWN", "PERSON", "KEPT"})
        self.assertIn("form has unsaved input", self.command("list"))
        self.assertIn("viewed, activated or navigated", self.command("list"))
        self.assertIn("a tool has run on the page", self.command("list"))

    def test_restart_reconciles_without_closing_restored_tab_and_gone_lane_releases(self):
        self.add_tab("RESTORED")
        key = self.command("reserve", "RESTORED")
        self.rows[OWNER]["status"] = "parked"
        self.write_roster()
        self.fleet("browse", "sweep", "--lane", OWNER)
        self.instance = "browser-after-restart"
        self.fleet("tick", now=NOW + 61)
        self.assertEqual(self.targets(), {"RESTORED"})
        self.rows[OWNER]["status"] = "live"
        self.write_roster()
        self.assertEqual(self.list_tabs()[key]["state"], "parked")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.rows[OWNER]["session_id"] = None
        self.write_roster()
        (self.root / "panes").write_text("")
        self.fleet("tick", now=NOW + 62)
        self.rows[OWNER]["session_id"] = "session-" + OWNER
        self.write_roster()
        self.assertIn(key, self.list_tabs())
        del self.rows[OWNER]
        self.write_roster()
        self.assertIn(f"released tab reservation {key}", self.fleet("tick", now=NOW + 63))
        self.rows[OWNER] = dict(status="live", pane="%0", session_id="different-session")
        self.write_roster()
        self.assertEqual(self.list_tabs(), {})
        self.assertEqual(self.targets(), {"RESTORED", "REOPENED"})

    def test_reopen_retries_pre_dispatch_failure_and_recovers_lost_replies_and_redirect(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.tab("A")
        self.fleet("tick", now=NOW + 60)
        self.fleet("tick", now=NOW + 120)
        (self.root / "fail-connect").touch()
        self.assertIn("could not be confirmed", self.command("reopen", key, ok=False))
        self.assertEqual(self.targets(), set())
        (self.root / "lose-reopen-reply").touch()
        self.command("reopen", key, ok=False)
        self.assertEqual(self.list_tabs()[key]["state"], "opening")
        (self.root / "redirect").write_text("https://example.test/redirected")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual(json.loads(self.pages.read_text())[0]["url"], "https://example.test/redirected")
        self.assertEqual(self.private_records()[key]["url"], ADDRESS)
        self.assertNotIn("documentAddress", self.private_records()[key])
        self.assertIn("landed at a different address", self.command("list"))
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual([verb for verb, _ in self.toolkit_calls()].count("new_page"), 1)
        self.assertEqual([verb for verb, _ in self.toolkit_calls()].count("navigate_page"), 1)
        self.command("release", key)
        self.assertEqual(self.list_tabs(), {})
        self.assertIn("no safe close proof", self.fleet("browse", "reap"))
        self.assertEqual(self.targets(), {"REOPENED"})

    def parked_tab(self, target="A"):
        self.add_tab(target)
        key = self.command("reserve", target)
        self.tab(target)
        self.fleet("tick")
        self.fleet("tick", now=NOW + 60)
        return key

    def test_reopen_retries_refusal_and_preflight_crash(self):
        key = self.parked_tab()
        for control in ("refuse-create", "refuse-handshake", "crash-preflight"):
            marker = self.root / control
            marker.touch()
            self.command("reopen", key, ok=False)
            self.assertEqual(self.targets(), set())
            self.assertFalse(self.private_records()[key]["createSent"])
            marker.unlink()
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual(self.targets(), {"REOPENED"})

    def test_ambiguous_dispatch_has_reset_command_and_retains_saved_address(self):
        key = self.parked_tab()
        marker = self.root / "lose-before-create"
        marker.touch()
        self.command("reopen", key, ok=False)
        marker.unlink()
        self.assertIn("fleet browse tabs reset ID --confirmed-absent", self.command("reopen", key, ok=False))
        self.assertEqual([verb for verb, _ in self.toolkit_calls()].count("new_page"), 1)
        self.command("reset", key, "--confirmed-absent")
        self.assertEqual(self.targets(), set())
        self.assertEqual(self.private_records()[key]["url"], ADDRESS)
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual(self.targets(), {"REOPENED"})

    def test_reopen_does_not_adopt_unconfirmed_navigation(self):
        key = self.parked_tab()
        (self.root / "lose-navigation-reply").touch()
        self.assertNotIn("PRIVATE-FIXTURE", self.command("reopen", key, ok=False))
        self.tab("REOPENED", url="https://person.test/inbox", fixtureMode="unused")
        self.assertIn("navigation could not be verified", self.command("reopen", key, ok=False))
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.private_records()[key]["url"], ADDRESS)
        self.assertEqual(self.targets(), {"REOPENED"})

    def test_lost_navigation_recovers_its_target_at_exact_address(self):
        key = self.parked_tab()
        self.add_tab("OTHER-SAME-ADDRESS", human=True)
        (self.root / "lose-navigation-reply").touch()
        self.command("reopen", key, ok=False)
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual(self.targets(), {"REOPENED", "OTHER-SAME-ADDRESS"})
        self.assertEqual(self.list_tabs()[key]["target"], "REOPENED")
        self.assertIn("use could not be verified", self.command("list"))
        self.assertEqual([verb for verb, _ in self.toolkit_calls()].count("navigate_page"), 1)

    def test_reset_refuses_when_the_previous_creation_exists(self):
        key = self.parked_tab()
        (self.root / "lose-reopen-reply").touch()
        self.command("reopen", key, ok=False)
        self.assertIn("previous reopen's tab exists", self.command("reset", key, "--confirmed-absent", ok=False))
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual([verb for verb, _ in self.toolkit_calls()].count("new_page"), 1)

    def test_false_empty_listing_never_drops_protection_on_one_tick(self):
        self.add_tab("A", "form has unsaved input")
        key = self.command("reserve", "A")
        token = self.claim_lease("A")
        saved = self.pages.read_text()
        self.pages.write_text("[]")
        self.fleet("tick", now=NOW + 60)
        self.assertEqual(self.list_tabs()[key]["target"], "A")
        self.assertIn("waiting for a second browser listing", self.command("list"))
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.list_tabs()[key]["target"], "A")
        self.assertIn("waiting for a second browser listing", self.command("reopen", key, now=NOW + 60, ok=False))
        self.assertNotIn("new_page", [verb for verb, _ in self.toolkit_calls()])
        self.pages.write_text(saved)
        self.command("sweep", now=NOW + 61)
        self.assertNotIn("missingOnTickAt", self.private_records()[key])
        self.fleet("browse", "release", token)
        self.assertEqual(self.targets(), {"A"})

    def test_reopen_listings_never_count_as_disappearance_sweeps(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.tab("A")
        self.fleet("tick", now=NOW + 60)
        for elapsed in (62, 64):
            self.assertIn("waiting for a second browser listing",
                          self.command("reopen", key, now=NOW + elapsed, ok=False))
            self.assertEqual(self.list_tabs()[key]["target"], "A")
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        self.fleet("tick", now=NOW + 120)
        self.assertEqual(self.list_tabs()[key]["state"], "parked")

    def test_only_two_ticks_sixty_seconds_apart_confirm_absence(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.tab("A")
        for elapsed in (0, 61):
            self.command("sweep", now=NOW + elapsed)
            self.assertEqual(self.list_tabs()[key]["target"], "A")
        self.fleet("tick", now=NOW + 100)
        self.fleet("tick", now=NOW + 101)
        self.command("sweep", now=NOW + 170)
        self.assertIn("waiting for a second browser listing",
                      self.command("reopen", key, now=NOW + 170, ok=False))
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        self.assertEqual(self.list_tabs()[key]["target"], "A")
        self.fleet("tick", now=NOW + 171)
        self.assertEqual(self.list_tabs()[key]["state"], "parked")

    def test_back_to_back_ticks_keep_target_reserved(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.tab("A")
        self.fleet("tick")
        self.fleet("tick", now=NOW + 1)
        self.assertEqual(self.list_tabs()[key]["target"], "A")
        self.fleet("tick", now=NOW + 59)
        self.assertEqual(self.list_tabs()[key]["target"], "A")
        self.fleet("tick", now=NOW + 60)
        self.assertEqual(self.list_tabs()[key]["state"], "parked")

    def claim_lease(self, target, *, lane=OWNER):
        nonce = "a" * 24
        token = f"chrome:{target}:{nonce}"
        (self.art / f"lease-chrome-{target}.json").write_text(json.dumps(dict(
            backend="chrome", targetId=target, label=lane, pid=os.getpid(), nonce=nonce,
            lastUsedAt=NOW * 1000, ttlMs=10 ** 15)))  # lease_stale reads the real clock, not FLEET_NOW
        self.fleet("browse", "claim", token, lane=lane)
        return token

    def alternate_endpoint(self):
        endpoint = self.env["CDP_BASE"].replace("127.0.0.1", "localhost")
        return dict(CDP_BASE=endpoint, FLEET_CDP_URL=endpoint)

    def test_claim_alias_cannot_take_another_lane_reservation(self):
        self.add_tab("A")
        self.command("reserve", "A")
        self.assertIn("reserved by another lane",
                      self.fleet("browse", "claim", "A", lane=OTHER, ok=False, **self.alternate_endpoint()))
        self.fleet("browse", "claim", "UNRELATED", lane=OTHER, **self.alternate_endpoint())

    def test_release_alias_preserves_existing_reservation(self):
        self.add_tab("A", "form has unsaved input")
        self.command("reserve", "A")
        token = self.claim_lease("A")
        self.fleet("browse", "release", token, **self.alternate_endpoint())
        self.assertEqual(self.targets(), {"A"})
        self.assertFalse((self.art / "lease-chrome-A.json").exists())

    def test_tick_alias_preserves_parked_reservation(self):
        self.add_tab("A", "form has unsaved input")
        self.command("reserve", "A")
        self.claim_lease("A")
        self.rows[OWNER]["status"] = "parked"
        self.write_roster()
        self.fleet("tick", now=NOW + 60, **self.alternate_endpoint())
        self.assertEqual(self.targets(), {"A"})
        self.assertTrue((self.art / "lease-chrome-A.json").exists())

    def test_reap_alias_recognizes_reservation(self):
        self.add_tab("A", "form has unsaved input")
        self.command("reserve", "A")
        self.rows[OWNER]["status"] = "parked"
        self.write_roster()
        self.ledger_path().with_name("reap.jsonl").write_text(json.dumps(dict(target="A", lane=OWNER)) + "\n")
        self.assertIn("has a fleet reservation", self.fleet("browse", "reap", **self.alternate_endpoint()))
        self.assertEqual(self.targets(), {"A"})

    def test_reap_alias_keeps_pending_reopen_and_continues_other_rows(self):
        key = self.parked_tab()
        (self.root / "lose-reopen-reply").touch()
        self.command("reopen", key, ok=False)
        self.assertEqual(self.list_tabs()[key]["state"], "opening")
        queue = self.ledger_path().with_name("reap.jsonl")
        queued = [dict(target="REOPENED", lane=OWNER), dict(target="UNRELATED-GONE", lane=OTHER)]
        queue.write_text("".join(json.dumps(row) + "\n" for row in queued))
        output = self.fleet("browse", "reap", "--dry-run", **self.alternate_endpoint())
        self.assertIn("kept REOPENED", output)
        self.assertIn("gone UNRELATED-GONE", output)
        self.assertEqual(self.targets(), {"REOPENED"})
        self.assertEqual(self.list_tabs()[key]["state"], "opening")

    def test_release_alias_protects_only_the_pending_reopen_target(self):
        key = self.parked_tab()
        (self.root / "lose-reopen-reply").touch()
        self.command("reopen", key, ok=False)
        self.assertEqual(self.list_tabs()[key]["state"], "opening")
        self.add_tab("U", label=OTHER)
        self.fleet("browse", "release", self.claim_lease("U", lane=OTHER),
                   lane=OTHER, **self.alternate_endpoint())
        self.assertEqual(self.targets(), {"REOPENED"})
        self.fleet("browse", "release", self.claim_lease("REOPENED"), **self.alternate_endpoint())
        self.assertEqual(self.targets(), {"REOPENED"})

    def test_fleet_release_stamp_keeps_owned_tab_reusable(self):
        self.add_tab("A", "form has unsaved input")
        key = self.command("reserve", "A")
        self.fleet("browse", "release", self.claim_lease("A"))
        origin = self.art / "origin-chrome-A.json"
        self.assertEqual(json.loads(origin.read_text())["keptWhy"], "released")
        self.assertEqual(self.command("reopen", key), "A")
        self.assertEqual(self.command("reserve", "A"), key)
        self.assertEqual(self.targets(), {"A"})

    def test_keep_stamp_from_outside_fleet_does_not_prove_ownership(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        path = self.art / "origin-chrome-A.json"
        stamp = json.loads(path.read_text())
        stamp.update(kept=True, keptWhy="released")
        path.write_text(json.dumps(stamp))
        self.assertIn("origin could not be verified", self.command("reopen", key, ok=False))
        self.command("reserve", "A", ok=False)
        self.assertEqual(self.targets(), {"A"})

    def continuation_fixture(self, lane, *, status="parked", legacy=False):
        # Fake only the seat launcher and tmux; lifecycle, roster publication and handoff run normally.
        state = self.state
        row = dict(name=lane, role={"BROWSE": "browse", "OUTBOX": "outbox"}.get(lane, "worker"), cli="claude", pane=None,
                   dir=str(self.root), status=status, session_id="old-session", goalFile="fixture.json")
        if not legacy:
            row["laneId"] = f"fixture-{lane}"
        self.rows[lane] = row
        self.write_roster()
        (self.root / "panes").write_text(f"%2\t0\t1\t{NOW}\tbash {state}/launch/{OTHER}.sh\n")
        (state / "handoff").mkdir(exist_ok=True)
        (state / "handoff" / f"{lane}.md").write_text("Fixture handoff\n")
        stub = self.root / "bin" / "fleet"
        stub.write_text("#!" + sys.executable + "\n" + r"""
import json, os, signal, sys, time
from pathlib import Path
args = sys.argv[1:]
state = Path(os.environ["FLEET_STATE"])
if args[0] == "handoff":
    sys.exit(0)
if args[0] == "move-stop":
    panes = Path(os.environ["TAB_TEST_FIXTURE"]) / "panes"
    panes.write_text("\n".join(line for line in panes.read_text().splitlines() if not line.startswith("%88\t")))
    sys.exit(0)
if os.environ.get("TAB_TEST_LAUNCH_FAIL"):
    sys.exit(11)
fixture = Path(os.environ["TAB_TEST_FIXTURE"])
if os.environ.get("TAB_TEST_WAIT_LAUNCH"):
    (fixture / "launch-ready").touch()
    deadline = time.monotonic() + 10
    while not (fixture / "launch-go").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    if not (fixture / "launch-go").exists():
        sys.exit(10)
lane = args[args.index("--only") + 1] if args[0] == "desks" else args[-3]
stage = Path(os.environ.get("FLEET_MOVE_STAGE", state / "roster.json"))
rows = json.loads(stage.read_text())
session = os.environ.get("TAB_TEST_SESSION", "fresh-session")
rows[lane].update(session_id=session or None, status="live", pane="%88")
stage.write_text(json.dumps(rows))
with (Path(os.environ["TAB_TEST_FIXTURE"]) / "panes").open("a") as handle:
    print(f"%88\t0\t1\t7\tbash {state}/launch/{lane}.sh", file=handle)
if os.environ.get("TAB_TEST_KILL_HANDOVER"):
    os.kill(os.getppid(), signal.SIGKILL)
    sys.exit(11)
if os.environ.get("TAB_TEST_FAIL_AFTER_PUBLISH"):
    sys.exit(11)
""")
        stub.chmod(0o700)
        for tool, response in (("fleet-goal", "fixture goal"), ("fleet-lifecycle", "active")):
            script = stub.with_name(tool)
            script.write_text("#!/bin/sh\nprintf '%s\\n' " + shlex.quote(response) + "\n")
            script.chmod(0o700)
        return stub

    def stub_reopen(self, path, stub, **options):
        env = dict(self.env, FLEET_BIN=str(stub), FLEET_REOPEN_NO_SPEND_GUARD="1", **options)
        return self.run_child(self.continuation_cmd(path), env=env, capture_output=True, text=True, timeout=CHILD_TIMEOUT)

    def interrupted_handover(self, path="fresh", *, killed=False):
        lane = "BROWSE" if path == "desk" else OWNER
        stub = self.continuation_fixture(lane, status="live")
        self.add_tab("A", "form has unsaved input", label=lane)
        key = self.command("reserve", "A", lane=lane)
        flag = "TAB_TEST_KILL_HANDOVER" if killed else "TAB_TEST_FAIL_AFTER_PUBLISH"
        result = self.stub_reopen(path, stub, **{flag: "1"})
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(self.roster.read_text())[lane]["session_id"], "fresh-session")
        self.assertEqual(self.private_records()[key]["laneId"], f"fixture-{lane}")
        return stub, key

    def edit_roster_lane(self, lane, **values):
        rows = json.loads(self.roster.read_text())
        rows[lane].update(values)
        self.roster.write_text(json.dumps(rows))

    def assert_can_use_and_release(self, key, lane=OWNER):
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        self.fleet("browse", "claim", "A", lane=lane)
        self.assertEqual(self.list_tabs(lane=lane)[key]["target"], "A")
        self.assertEqual(self.command("reserve", "A", lane=lane), key)
        self.assertEqual(self.command("reopen", key, lane=lane), "A")
        self.command("release", key, lane=lane)
        self.assertEqual(self.list_tabs(lane=lane), {})
        self.assertEqual(self.targets(), {"A"})

    def real_launch_options(self):
        tmux = self.root / "bin" / "tmux"
        tmux.write_text("""#!/bin/sh
case "$*" in
  *list-panes*) cat "$TAB_TEST_FIXTURE/panes" ;;
  *new-window*|*new-session*|*split-window*)
    [ "${TAB_TEST_LAUNCH_REFUSE:-}" != 1 ] || { echo 'fixture refused pane creation' >&2; exit 1; }
    printf '%%88\n'
    printf '%%88\t0\t1\t7\tbash %s/launch/%s.sh\n' "$FLEET_STATE" "$TAB_TEST_LAUNCH_NAME" >> "$TAB_TEST_FIXTURE/panes" ;;
  *kill-pane*) sed '/^%88[[:space:]]/d' "$TAB_TEST_FIXTURE/panes" > "$TAB_TEST_FIXTURE/after-stop"
               mv "$TAB_TEST_FIXTURE/after-stop" "$TAB_TEST_FIXTURE/panes" ;;
esac
""")
        return dict(FLEET_ROLE="", FLEET_NO_DESKS="1", FLEET_REOPEN_NO_SPEND_GUARD="1",
                    FLEET_BIN=str(ROOT / "bin" / "fleet"), FLEET_PROOF_TIMEOUT="1", FLEET_PANE_RETRY="0",
                    FLEET_CLAUDE_BIN=str(ROOT / "test" / "stubs" / "claude"))

    def test_real_fresh_launch_preserves_identity_when_proof_fails(self):
        self.continuation_fixture(OWNER, status="live")
        opts = self.real_launch_options()
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.fleet("reopen", OWNER, "--fresh", ok=False, TAB_TEST_LAUNCH_NAME=OWNER, **opts)
        entry = json.loads(self.roster.read_text())[OWNER]
        self.assertEqual(entry["session_id"], "old-session")  # #679: a failed launch puts the row's session back
        self.assertTrue(entry["launchPending"])
        self.assertEqual(entry["laneId"], f"fixture-{OWNER}")
        self.fleet("tick")
        self.assert_can_use_and_release(key)

    def assert_real_reopen_survives_roster_write_interruption(self, point):
        self.continuation_fixture(OWNER, status="live")
        opts = self.real_launch_options()
        self.add_tab("A")
        key = self.command("reserve", "A")
        move = self.root / "bin" / "mv"
        move.write_text("#!" + sys.executable + "\n" + """
import json, os, signal, sys
from pathlib import Path
args = sys.argv[1:]
hit = (len(args) == 2 and Path(args[1]) == Path(os.environ["FLEET_STATE"]) / "roster.json"
       and any(row.get("launchPending") for row in json.loads(Path(args[0]).read_text()).values()))
if not hit:
    os.execv(os.environ["TAB_TEST_MV"], [os.environ["TAB_TEST_MV"], *args])
if os.environ["TAB_TEST_INTERRUPT"] == "after":
    os.replace(*args)
os.kill(os.getpid(), signal.SIGKILL)
""")
        move.chmod(0o700)
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", ok=False, TAB_TEST_LAUNCH_NAME=OWNER,
                   TAB_TEST_MV=shutil.which("mv"), TAB_TEST_INTERRUPT=point, **opts)
        move.unlink()
        entry = json.loads(self.roster.read_text())[OWNER]
        self.assertEqual(entry["session_id"], "old-session")  # #679: killed before or after the publish, the row keeps its session
        self.fleet("tick")
        self.assertIn(key, self.list_tabs())
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        (self.root / "panes").write_text("")
        self.edit_roster_lane(OWNER, status="parked", pane=None)
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", TAB_TEST_LAUNCH_NAME=OWNER, **opts)
        self.assert_can_use_and_release(key)

    def test_real_reopen_killed_before_roster_publish(self):
        self.assert_real_reopen_survives_roster_write_interruption("before")

    def test_real_reopen_killed_after_roster_publish(self):
        self.assert_real_reopen_survives_roster_write_interruption("after")

    def test_real_desk_resume_without_a_transcript_preserves_identity(self):
        self.continuation_fixture("BROWSE", status="live")
        opts = self.real_launch_options()
        self.add_tab("A", label="BROWSE")
        key = self.command("reserve", "A", lane="BROWSE")
        self.edit_roster_lane("BROWSE", status="parked")
        self.fleet("reopen", "BROWSE", "--no-proof", TAB_TEST_LAUNCH_NAME="BROWSE", **opts)
        entry = json.loads(self.roster.read_text())["BROWSE"]
        self.assertNotEqual(entry["session_id"], "old-session")
        self.assertEqual(entry["laneId"], "fixture-BROWSE")
        self.fleet("tick")
        self.assert_can_use_and_release(key, "BROWSE")

    def test_real_legacy_row_upgrades_and_survives_two_fresh_reopens(self):
        self.continuation_fixture(OWNER, status="live", legacy=True)
        opts = self.real_launch_options()
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.assertIn(OWNER, self.fleet("ls"))
        self.assertEqual(self.command("reserve", "A"), key)
        for _ in range(2):
            self.edit_roster_lane(OWNER, status="parked", pane=None)
            (self.root / "panes").write_text("")
            self.fleet("reopen", OWNER, "--fresh", "--no-proof", TAB_TEST_LAUNCH_NAME=OWNER, **opts)
            self.assertIn(key, self.list_tabs())
        self.fleet("tick")
        entry = json.loads(self.roster.read_text())[OWNER]
        self.assertTrue(entry["laneId"])
        self.assertEqual(entry["laneId"], self.private_records()[key]["laneId"])
        self.assert_can_use_and_release(key)

    def test_failed_launch_is_adopted_on_tick(self):
        _, key = self.interrupted_handover()
        self.fleet("tick", now=NOW + 60)
        row = self.private_records().get(key, {})
        self.assertEqual((row.get("target"), row.get("url"), row.get("laneId")), ("A", ADDRESS, f"fixture-{OWNER}"))
        self.assert_can_use_and_release(key)

    def test_killed_handover_wrapper_is_adopted_by_tab_command(self):
        _, key = self.interrupted_handover(killed=True)
        self.assert_can_use_and_release(key)

    def test_second_reopen_can_finish_an_interrupted_worker_handover(self):
        stub, key = self.interrupted_handover()
        self.edit_roster_lane(OWNER, status="parked", pane=None, goalState="active")
        self.assertEqual(self.stub_reopen("fresh", stub, TAB_TEST_SESSION="next-session").returncode, 0)
        self.assertEqual(self.private_records()[key]["laneId"], f"fixture-{OWNER}")
        self.assert_can_use_and_release(key)

    def test_second_reopen_can_finish_an_interrupted_desk_handover(self):
        stub, key = self.interrupted_handover("desk")
        self.edit_roster_lane("BROWSE", status="parked", pane=None)
        self.assertEqual(self.stub_reopen("desk", stub, TAB_TEST_SESSION="next-session").returncode, 0)
        self.assertEqual(self.private_records()[key]["laneId"], "fixture-BROWSE")
        self.assert_can_use_and_release(key, "BROWSE")

    def test_second_reopen_can_finish_before_the_first_launch_proved_a_session(self):
        stub = self.continuation_fixture(OWNER, status="live")
        self.add_tab("A")
        key = self.command("reserve", "A")
        result = self.stub_reopen("fresh", stub, TAB_TEST_SESSION="", TAB_TEST_FAIL_AFTER_PUBLISH="1")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNone(json.loads(self.roster.read_text())[OWNER]["session_id"])
        self.fleet("tick")
        self.assertEqual(self.private_records()[key]["session"], "old-session")
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        self.edit_roster_lane(OWNER, status="parked", pane=None)
        result = self.stub_reopen("fresh", stub, TAB_TEST_SESSION="next-session")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.private_records()[key]["laneId"], f"fixture-{OWNER}")
        self.assert_can_use_and_release(key)

    def test_stop_retires_reservation_after_interrupted_handover(self):
        _, key = self.interrupted_handover()
        self.edit_roster_lane(OWNER, goalState="achieved")
        # The real fleet stop does ownership checks and invokes the sweep after the stub kills the pane.
        tmux = self.root / "bin" / "tmux"
        tmux.write_text("""#!/bin/sh
case "$*" in
  *list-panes*) cat "$TAB_TEST_FIXTURE/panes" ;;
  *kill-pane*) sed '/^%88[[:space:]]/d' "$TAB_TEST_FIXTURE/panes" > "$TAB_TEST_FIXTURE/after-stop"
               mv "$TAB_TEST_FIXTURE/after-stop" "$TAB_TEST_FIXTURE/panes" ;;
esac
""")
        self.assertIn("OK stopped", self.fleet("stop", OWNER))
        self.assertNotIn(key, self.private_records())
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def test_parked_goal_keeps_reservation_until_it_ends_after_interrupted_handover(self):
        _, key = self.interrupted_handover()
        self.edit_roster_lane(OWNER, status="parked", pane=None, goalState="active")
        self.fleet("tick")
        self.assertEqual(self.private_records()[key]["target"], "A")
        self.edit_roster_lane(OWNER, goalState="achieved")
        self.fleet("tick", now=NOW + 60)
        self.assertNotIn(key, self.private_records())
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def test_done_and_forgotten_release_tabs_with_interrupted_handovers(self):
        _, key = self.interrupted_handover("desk")
        self.edit_roster_lane("BROWSE", status="done", pane=None)
        self.fleet("tick")
        self.assertNotIn(key, self.private_records())
        self.tab("A")
        _, key = self.interrupted_handover()
        self.edit_roster_lane(OWNER, pane=None)
        self.fleet("forget", OWNER)
        self.fleet("tick", now=NOW + 60)
        self.assertNotIn(key, self.private_records())
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def test_legacy_roster_mismatch_holds_until_explicit_end(self):
        self.continuation_fixture(OWNER, status="live", legacy=True)
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.edit_roster_lane(OWNER, session_id="legacy-next-session")
        self.fleet("tick")
        self.assertEqual(self.list_tabs(), {})
        self.assertIn(key, self.private_records())
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        opts = self.real_launch_options()
        self.edit_roster_lane(OWNER, status="parked", pane=None)
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", TAB_TEST_LAUNCH_NAME=OWNER, **opts)
        self.fleet("tick")
        self.assertEqual(self.list_tabs(), {})
        self.assertIn(key, self.private_records())
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        self.edit_roster_lane(OWNER, status="done")
        self.fleet("tick")
        self.assertNotIn(key, self.private_records())
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def assert_unrelated_launch_after_forget(self, lane, *, fail_after_publish):
        self.continuation_fixture(lane, status="live")
        opts = dict(self.real_launch_options(), TAB_TEST_LAUNCH_NAME=lane)
        self.add_tab("A", label=lane)
        key = self.command("reserve", "A", lane=lane)
        launch_flags = [] if fail_after_publish else ["--no-proof"]
        self.fleet("reopen", lane, "--fresh", *launch_flags, ok=False,
                   TAB_TEST_LAUNCH_REFUSE="0" if fail_after_publish else "1", **opts)
        entry = json.loads(self.roster.read_text())[lane]
        self.assertEqual(entry["session_id"], "old-session")  # #679: a failed launch puts the row's session back
        self.edit_roster_lane(lane, pane=None)
        self.fleet("forget", lane)
        (self.root / "panes").write_text("")
        self.fleet("launch", "--no-proof", "--dir", str(self.root), lane, "prompt", "Fixture", **opts)
        self.assertEqual(self.list_tabs(lane=lane), {})
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=lane, ok=False))
        self.fleet("tick", now=NOW + 60)
        self.assertNotIn(key, self.private_records())
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def test_real_worker_name_reuse_after_failed_launch(self):
        self.assert_unrelated_launch_after_forget(OWNER, fail_after_publish=False)

    def test_real_desk_name_reuse_after_interrupted_launch(self):
        self.assert_unrelated_launch_after_forget("OUTBOX", fail_after_publish=True)

    def test_resumable_codex_goal_states_keep_tabs(self):
        self.continuation_fixture(OWNER, status="live")
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.edit_roster_lane(OWNER, status="parked", goalState="stopped", cli="codex")
        codex = self.root / "codex"
        codex.mkdir()
        with contextlib.closing(sqlite3.connect(codex / "goals_1.sqlite")) as db:
            db.execute("create table thread_goals(thread_id, status, updated_at)")
            db.execute("insert into thread_goals values('old-session', 'active', ?)", (NOW,))
            for goal in ("active", "paused", "blocked", "usage_limited", "budget_limited", "unknown", "complete"):
                with self.subTest(goal=goal):
                    db.execute("update thread_goals set status=?", (goal,))
                    db.commit()
                    self.fleet("tick", CODEX_HOME=str(codex))
                    self.assertEqual(key in self.private_records(), goal != "complete")
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def test_claude_pause_keeps_live_and_parked_tabs_then_clear_releases(self):
        self.continuation_fixture(OWNER, status="live")
        self.add_tab("A")
        key = self.command("reserve", "A")
        claude = self.root / "claude"
        transcript = claude / "projects" / "fixture" / "old-session.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        for status in ("live", "parked"):
            self.edit_roster_lane(OWNER, status=status)
            transcript.write_text("".join(json.dumps(dict(type="system", content=marker)) + "\n"
                                          for marker in ("Goal set: fixture", "Goal paused")))
            self.fleet("tick", FLEET_CLAUDE_HOME=str(claude))
            self.assertIn(key, self.private_records())
            self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        with transcript.open("a") as f:
            print(json.dumps(dict(type="system", content="Goal cleared")), file=f)
        self.fleet("tick", FLEET_CLAUDE_HOME=str(claude))
        self.assertNotIn(key, self.private_records())
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def test_usage_limited_codex_lane_keeps_tab_through_real_park_and_move(self):
        stub = self.continuation_fixture(OWNER, status="live")
        opts = self.real_launch_options()
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.edit_roster_lane(OWNER, cli="codex", pane=None)
        codex = self.root / "codex"
        codex.mkdir()
        with contextlib.closing(sqlite3.connect(codex / "goals_1.sqlite")) as db:
            db.execute("create table thread_goals(thread_id, status, updated_at)")
            db.execute("insert into thread_goals values('old-session', 'usage_limited', ?)", (NOW,))
            db.commit()
        self.fleet("park", OWNER, "--no-compact", CODEX_HOME=str(codex), **opts)
        self.assertIn(key, self.private_records())
        cmd = self.continuation_cmd("move")
        cmd[-1] = "claude"
        result = self.run_child(cmd, env=dict(self.env, FLEET_BIN=str(stub), CODEX_HOME=str(codex), FLEET_ROLE=""),
                                text=True, capture_output=True, timeout=CHILD_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assert_can_use_and_release(key)

    def test_obsolete_damaged_handover_cannot_prevent_release(self):
        self.continuation_fixture(OWNER, status="live")
        self.add_tab("A")
        key = self.command("reserve", "A")
        (self.state / "browse/tab-handovers.json").write_text("{")
        self.edit_roster_lane(OWNER, status="done")
        self.fleet("tick")
        self.assertNotIn(key, self.private_records())
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def test_fresh_launch_leaves_browser_operations_available(self):
        stub = self.continuation_fixture(OWNER, status="live")
        self.add_tab("A", "form has unsaved input")
        key = self.command("reserve", "A")
        self.add_tab("U", label=OTHER)
        token = self.claim_lease("U", lane=OTHER)
        ready, go = self.root / "launch-ready", self.root / "launch-go"
        env = dict(self.env, FLEET_BIN=str(stub), TAB_TEST_WAIT_LAUNCH="1", FLEET_REOPEN_NO_SPEND_GUARD="1")
        with self.child(self.continuation_cmd("fresh"), env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as launch:
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and launch.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists(), "stub launcher did not reach its hold")
                self.fleet("browse", "release", token, lane=OTHER)
                self.assertEqual(self.targets(), {"A"})
                self.fleet("tick", now=NOW + 60)
                self.assertEqual(self.private_records()[key]["reason"], "form has unsaved input")
            finally:
                go.touch()
                stdout, stderr = launch.communicate(timeout=10)
            self.assertEqual(launch.returncode, 0, stdout + stderr)
        self.assertEqual(self.private_records()[key]["laneId"], f"fixture-{OWNER}")

    def continuation_cmd(self, path):
        if path != "move":
            lane = "BROWSE" if path == "desk" else OWNER
            return [str(ROOT / "bin" / "fleet"), "reopen", lane, "--fresh"]
        return [sys.executable, "-c",
                "import sys; from pathlib import Path; sys.path.insert(0,sys.argv.pop(1)); "
                "import fleet_move; fleet_move.BIN=Path(sys.argv.pop(1)); sys.exit(fleet_move.main())",
                str(ROOT / "lib"), str(self.root / "bin"), OWNER, "--cli", "codex"]

    def assert_continuation(self, path, condition):
        lane = "BROWSE" if path == "desk" else OWNER
        stub = self.continuation_fixture(lane)
        env = dict(self.env, FLEET_BIN=str(stub), FLEET_REOPEN_NO_SPEND_GUARD="1")
        ledger = self.ledger_path()
        ledger.parent.mkdir(exist_ok=True)
        lockfile = ledger.with_suffix(".json.handover.lock")
        records = {"keep": dict(lane=lane, laneId=f"fixture-{lane}", session="old-session", url=ADDRESS, target=None,
                                state="parked", instance="fixture", endpoint="fixture", label=lane,
                                createdAt=1, lastUsed=1)}
        if condition == "incomplete":
            records["unrelated"] = {"lane": OTHER}
        raw = {"damaged": "{", "deep": "[" * 20000 + "0" + "]" * 20000}.get(condition, json.dumps(records))
        with contextlib.ExitStack() as cleanup:
            if condition != "absent":
                ledger.write_text(raw)
            if condition == "busy":
                lock = cleanup.enter_context(lockfile.open("a"))
                fcntl.flock(lock, fcntl.LOCK_EX)
            if condition == "failed":
                env["TAB_TEST_LAUNCH_FAIL"] = "1"
            result = self.run_child(self.continuation_cmd(path), env=env, text=True,
                                    capture_output=True, timeout=CHILD_TIMEOUT)
        diagnostics = result.stdout + result.stderr
        row = json.loads(self.roster.read_text())[lane]
        if condition == "failed":
            self.assertNotEqual(result.returncode, 0, diagnostics)
            self.assertEqual(row["session_id"], "old-session")
            self.assertEqual(self.private_records(), records)
        else:
            self.assertEqual(result.returncode, 0, diagnostics)
            self.assertEqual(row["session_id"], "fresh-session")
            self.assertNotIn("browser tab reservations", diagnostics)
            if condition == "absent":
                self.assertFalse(ledger.exists())
                self.assertFalse(lockfile.exists())
            else:
                self.assertEqual(ledger.read_text(), raw)
                if condition not in ("damaged", "deep"):
                    self.fleet("tick")
                    self.assertIn("keep", self.list_tabs(lane=lane))
                    self.assertEqual(self.private_records()["keep"]["url"], ADDRESS)
        self.assertNotIn("PRIVATE-FIXTURE", diagnostics)
        ledger.unlink(missing_ok=True)
        lockfile.unlink(missing_ok=True)

    def test_fresh_reopen_handoff_with_stub_tmux(self):
        for condition in ("success", "failed", "absent", "damaged", "busy", "deep", "incomplete"):
            with self.subTest(condition=condition):
                self.assert_continuation("fresh", condition)

    def test_desk_reopen_handoff_with_stub_tmux(self):
        for condition in ("success", "failed", "absent", "damaged", "busy", "deep", "incomplete"):
            with self.subTest(condition=condition):
                self.assert_continuation("desk", condition)

    def test_move_handoff_with_stub_tmux(self):
        for condition in ("success", "failed", "absent", "damaged", "busy", "deep", "incomplete"):
            with self.subTest(condition=condition):
                self.assert_continuation("move", condition)

    def private_records(self):
        return json.loads(self.ledger_path().read_text())

    def ledger_path(self):
        return self.state / "browse" / "tab-reservations.json"

    def test_strict_lease_mode_is_removed_from_fleet_toolkit_processes(self):
        self.add_tab("DIRTY", "form has unsaved input")
        self.command("reserve", "DIRTY", CDP_REQUIRE_LEASE="1")
        key = self.parked_tab()
        self.command("reopen", key, CDP_REQUIRE_LEASE="1")
        self.assertFalse((self.root / "strict-mode-exposed").exists())
        self.assertIn("DIRTY", self.targets())

    def test_form_change_after_the_inspection_keeps_the_tab(self):
        self.add_tab("A", "unused")
        key = self.command("reserve", "A")
        self.tab("A", changeDuringInspection=True)
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), {"A"})
        self.assertEqual(self.list_tabs()[key]["reason"], "form has unsaved input")

    def test_unavailable_listing_does_not_park_or_duplicate(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        original = self.pages.read_text()
        for malformed in ({}, {"error": "busy"}, [42], [{"type": "page", "id": "A"}]):
            with self.subTest(malformed=malformed):
                self.pages.write_text(json.dumps(malformed))
                self.command("sweep")
                self.assertEqual(self.list_tabs()[key]["state"], "open")
                self.assertIn("unavailable", self.command("reopen", key, ok=False))
        self.pages.write_text(original)
        self.assertEqual(self.command("reopen", key), "A")
        self.assertNotIn("new_page", [verb for verb, _ in self.toolkit_calls()])

    def test_malformed_toolkit_and_incomplete_reservation_do_not_abort_other_rows(self):
        self.add_tab("A", "unused")
        self.add_tab("B")
        a, b = self.command("reserve", "A"), self.command("reserve", "B")
        self.tab("B", malformedResult=True)
        rows = self.private_records()
        rows["incomplete"] = dict(rows[a], target="C")
        del rows["incomplete"]["instance"]
        self.ledger_path().write_text(json.dumps(rows))
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), {"B"})
        self.assertEqual(self.list_tabs()[a]["state"], "parked")
        self.assertEqual(self.list_tabs()[b]["reason"], "toolkit inspect_page_close_state could not be confirmed")
        self.assertIn("incomplete", self.private_records())

    def start_tab_lane_in_stub_pane(self, lane, *, session="old-session"):
        self.edit_roster_lane(lane, pane="%88", session_id=session)
        with (self.root / "panes").open("a") as panes:
            print(f"%88\t0\t1\t7\tbash {self.state}/launch/{lane}.sh", file=panes)

    def test_stopped_worker_resumes_existing_tab(self):
        self.continuation_fixture(OWNER, status="live")
        opts = dict(self.real_launch_options(), TAB_TEST_LAUNCH_NAME=OWNER)
        self.start_tab_lane_in_stub_pane(OWNER)
        self.add_tab("A", "form has unsaved input")
        key = self.command("reserve", "A")
        self.fleet("browse", "claim", "A")
        self.assertIn("OK stopped", self.fleet("stop", OWNER))
        self.fleet("tick", now=NOW + 60)
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        self.assertEqual(self.private_records()[key]["url"], ADDRESS)
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        self.assert_can_use_and_release(key)

    # ---- a tab opened for a browser job goes to the lane that asked (#483)
    JOBS = "BROWSER-JOBS"

    def browser_job(self, *, status="running", run="%5|start|", asked=None, tab="A"):
        """The on-demand session with one job for OWNER, and a tab it opened and holds. Returns the lease token."""
        self.rows = json.loads(self.roster.read_text())
        self.rows[OWNER].setdefault("laneId", "lane-one")
        self.rows[self.JOBS] = dict(name=self.JOBS, role="browse", status="live", pane="%5", at="start",
                                    session_id="jobs-session", laneId="jobs-lane")
        self.write_roster()
        with (self.root / "panes").open("a") as panes:
            print(f"%5\t0\t1\t7\tbash {self.state}/launch/{self.JOBS}.sh", file=panes)
        asked = asked or dict(fromLaneId=self.rows[OWNER]["laneId"], fromSession=self.rows[OWNER]["session_id"])
        job = dict(asked, id="bj-1", text="x", state=status, at="x", t=1.0, run=run, runAt=1.0, session="jobs-session")
        job["from"] = OWNER
        (self.state / "browser-jobs").mkdir(exist_ok=True)
        (self.state / "browser-jobs" / "jobs.json").write_text(json.dumps(
            dict(jobs=[job], session={}, tells=[], damaged=[])))
        self.add_tab(tab, label=self.JOBS)
        return self.claim_lease(tab, lane=self.JOBS)

    def hand_over(self, token, *, lane=JOBS, **kwargs):
        return self.fleet("browser-job", "tab", "bj-1", token, lane=lane, **kwargs)

    def end_browser_session(self):
        """Parked, its job closed and reported: a tick has no supervisor to start."""
        self.edit_roster_lane(self.JOBS, status="parked")
        panes = self.root / "panes"
        panes.write_text("".join(x for x in panes.read_text().splitlines(True) if not x.startswith("%5\t")))
        path = self.state / "browser-jobs" / "jobs.json"
        doc = json.loads(path.read_text())
        doc["jobs"][0].update(state="done")
        path.write_text(json.dumps(doc))

    def held(self):
        """Everything a refused handover must leave as it was."""
        ledger = self.ledger_path()
        return {str(p): p.read_text() for p in [*self.art.glob("*.json"), self.pages, ledger,
                                                self.state / "browse" / "leases.json"] if p.exists()}

    def test_job_tab_goes_to_the_lane_that_asked(self):
        out = self.hand_over(self.browser_job())
        key = out.split()[-1]
        self.assertNotIn("PRIVATE-FIXTURE", out)
        self.assertEqual(list(self.private_records()), [key])
        self.assertFalse((self.art / "lease-chrome-A.json").exists())
        self.assertEqual(self.list_tabs(lane=self.JOBS), {})
        self.assertIn("owned by this lane", self.command("reopen", key, lane=OTHER, ok=False))
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=self.JOBS, ok=False))
        self.end_browser_session()
        self.fleet("tick", now=NOW + 600)
        self.fleet("browse", "reap", now=NOW + 600)
        self.assertEqual(self.targets(), {"A"})
        self.assertEqual(self.command("reopen", key), "A")
        self.assert_can_use_and_release(key)

    def test_refused_job_tab_changes_nothing(self):
        token = self.browser_job()
        self.add_tab("MINE", label=OTHER)
        foreign = self.claim_lease("MINE", lane=OTHER)
        before = self.held()
        self.assertTrue(any(p.endswith("leases.json") for p in before), list(before))
        rows = json.loads(self.roster.read_text())
        jobs = self.state / "browser-jobs" / "jobs.json"
        doc = jobs.read_text()

        def refused(what, why, tok=token, **kwargs):
            with self.subTest(what):
                self.assertIn(why, self.hand_over(tok, ok=False, **kwargs))
                self.assertEqual(self.held(), before)
        refused("another lane runs it", "only the BROWSER-JOBS session", lane=OWNER)
        refused("another lane's tab", "does not hold this tab", foreign)
        refused("a wrong nonce", "does not hold this tab", token[:-1] + "b")
        refused("not a token", "not a lease token", "A")
        for what, change in (("archived", dict(status="archived")), ("done", dict(status="done")),
                             ("name reused", dict(laneId="lane-two"))):
            self.edit_roster_lane(OWNER, **change)
            refused(what, "the lane that asked is gone")
            self.roster.write_text(json.dumps(rows))
        self.roster.write_text(json.dumps({k: v for k, v in rows.items() if k != OWNER}))
        refused("forgotten", "the lane that asked is gone")
        self.roster.write_text(json.dumps(rows))
        for state in ("queued", "done"):
            jobs.write_text(doc.replace('"running"', json.dumps(state)))
            refused(state, "not running")
        jobs.write_text(doc)
        self.hand_over(token)  # control: the same call works once nothing is wrong

    def test_a_tab_a_person_opened_is_not_handed_over(self):
        token = self.browser_job()
        (self.art / "origin-chrome-A.json").unlink()
        before = self.held()
        self.assertIn("not an open web page that BROWSER-JOBS opened itself", self.hand_over(token, ok=False))
        self.assertEqual(self.held(), before)

    def killed_handover(self):
        """kill -9 of the command after the reservation is written and before the lease is given back."""
        token = self.browser_job()
        self.hand_over(token, ok=False, FLEET_CDP_CLI=shlex.join(
            [sys.executable, "-c", "import os, signal; os.kill(os.getppid(), signal.SIGKILL)"]))
        (key, row), = self.private_records().items()
        self.assertEqual((row["lane"], row["target"]), (OWNER, "A"))
        self.assertTrue((self.art / "lease-chrome-A.json").exists())
        self.assertFalse((self.root / "release-page").exists())
        return token, key

    def test_killed_handover_leaves_one_owner_and_an_open_tab(self):
        _, key = self.killed_handover()
        lease = self.art / "lease-chrome-A.json"  # the session was killed too: its lease has a dead holder
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        lease.write_text(json.dumps(dict(json.loads(lease.read_text()), pid=gone.pid)))
        self.end_browser_session()
        self.fleet("tick", now=NOW + 600)
        self.fleet("browse", "reap", now=NOW + 600)
        self.assertEqual(self.targets(), {"A"})
        self.assertEqual(list(self.private_records()), [key])
        self.assertIn("owned by this lane", self.command("reopen", key, lane=OTHER, ok=False))
        self.assertEqual(self.command("reopen", key), "A")

    def test_killed_handover_is_finished_by_the_same_command(self):
        token, key = self.killed_handover()
        self.assertEqual(self.hand_over(token).split()[-1], key)
        self.assertFalse((self.art / "lease-chrome-A.json").exists())
        self.assertEqual(self.hand_over(token).split()[-1], key)
        self.assertEqual(list(self.private_records()), [key])
        self.assertEqual(self.command("reopen", key), "A")

    def end_server_with_the_pane(self):
        """Ending the pane ends the session's toolkit server, which closes every tab it opened and did not mark kept."""
        server = self.root / "server-exit.py"
        server.write_text("""import json, os, pathlib
root, art = pathlib.Path(os.environ["TAB_TEST_FIXTURE"]), pathlib.Path(os.environ["CDP_ARTIFACT_DIR"])
def closes(t):
    p = art / ("origin-chrome-%s.json" % t["id"])
    return p.exists() and json.loads(p.read_text())["label"] == "BROWSER-JOBS" and not json.loads(p.read_text())["kept"]
pages = root / "targets.json"
pages.write_text(json.dumps([t for t in json.loads(pages.read_text()) if not closes(t)]))
panes = root / "panes"
panes.write_text("".join(x for x in panes.read_text().splitlines(True) if not x.startswith("%5\\t")))
""")
        (self.root / "bin" / "tmux").write_text(f"""#!/bin/sh
case "$*" in
  *list-panes*) cat "$TAB_TEST_FIXTURE/panes" ;;
  *kill-pane*|*C-c*) {shlex.quote(sys.executable)} {shlex.quote(str(server))} ;;
esac
""")

    def test_killed_handover_is_finished_before_fleet_stops_the_session(self):
        _, key = self.killed_handover()
        self.add_tab("B", label=self.JOBS)  # control: a tab that was not handed over closes with the server
        self.end_server_with_the_pane()
        self.assertIn("OK stopped", self.fleet("stop", self.JOBS, lane=""))
        self.assertEqual(self.targets(), {"A"})
        self.assertEqual(self.command("reopen", key), "A")

    def test_killed_handover_is_finished_before_fleet_parks_the_session(self):
        _, key = self.killed_handover()
        self.add_tab("B", label=self.JOBS)
        self.end_server_with_the_pane()
        Path(self.env["FLEET_ROLES_FILE"]).write_text('[idle_park]\nbrowse = "10m"\n')
        self.edit_roster_lane(self.JOBS, cli="claude", dir=str(self.root))
        self.fleet("park", self.JOBS, "--no-compact", lane="", FLEET_PARK_WAIT="2", FLEET_PARK_CC_GAP="0",
                   FLEET_CLAUDE_BIN=str(ROOT / "test" / "stubs" / "claude"))
        self.assertEqual(self.targets(), {"A"})
        self.assertEqual(self.command("reopen", key), "A")

    def test_fleet_cannot_stop_the_session_during_a_handover(self):
        token = self.browser_job()
        ready, go = self.root / "handover-ready", self.root / "handover-go"
        slow = ("import pathlib, subprocess, sys, time\npathlib.Path(sys.argv[1]).touch()\nend = time.monotonic() + 15\n"
                "while not pathlib.Path(sys.argv[2]).exists() and time.monotonic() < end: time.sleep(0.02)\n"
                "sys.exit(subprocess.call(sys.argv[3:]))")
        env = dict(self.env, FLEET_NAME=self.JOBS, FLEET_NOW=str(NOW), FLEET_CDP_CLI=shlex.join(
            [sys.executable, "-c", slow, str(ready), str(go), *shlex.split(self.env["FLEET_CDP_CLI"])]))
        with self.child([str(ROOT / "bin" / "fleet"), "browser-job", "tab", "bj-1", token], env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
            try:
                end = time.monotonic() + 15
                while not ready.exists() and time.monotonic() < end:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                self.assertIn("lifecycle command in progress", self.fleet("stop", self.JOBS, lane="", ok=False))
            finally:
                go.touch()
            output, _ = process.communicate(timeout=CHILD_TIMEOUT)
        self.assertEqual(process.returncode, 0, output)
        self.assertEqual(self.targets(), {"A"})

    def test_parked_lane_reopened_with_a_new_session_gets_its_job_tab(self):
        self.continuation_fixture(OWNER)  # parked
        opts = dict(self.real_launch_options(), TAB_TEST_LAUNCH_NAME=OWNER)
        key = self.hand_over(self.browser_job()).split()[-1]
        self.end_browser_session()
        self.fleet("tick", now=NOW + 60)
        self.assertIn(key, self.private_records())
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        self.assertNotEqual(json.loads(self.roster.read_text())[OWNER]["session_id"], "old-session")
        self.assertEqual(self.command("reopen", key), "A")
        self.assert_can_use_and_release(key)

    def silent_port(self):
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        return sock.getsockname()[1]

    def test_tick_counts_leftover_agent_tabs_and_closes_none(self):
        conf = Path(self.env["HOME"]) / ".config" / "fleet"
        conf.mkdir(parents=True)
        self.rows["tabtest-gone"] = dict(status="archived", pane=None, session_id="gone")
        self.write_roster()

        def line(**settings):
            found = [x for x in self.fleet("tick", **settings).splitlines() if "leftover agent tab" in x]
            return found[0] if found else None

        def agent_tab(target, label):
            self.add_tab(target, label=label)
            path = self.art / f"origin-chrome-{target}.json"
            path.write_text(json.dumps(dict(json.loads(path.read_text()), openedBy="server", group="agents")))
        agent_tab("LIVE", OWNER)
        self.add_tab("PERSON", human=True)
        (conf / "browser-jobs.json").write_text('{"enabled": true}')
        self.assertIsNone(line())  # nothing left over: no line
        agent_tab("LEFT", "tabtest-gone")
        self.assertIn("1 leftover agent tab(s) left open", line() or "")
        self.assertIsNone(line(CDP_BASE="http://127.0.0.1:1", FLEET_CDP_URL="http://127.0.0.1:1"))  # browser closed
        url, start = f"http://127.0.0.1:{self.silent_port()}", time.monotonic()  # it connects and never answers
        self.assertIsNone(line(CDP_BASE=url, FLEET_CDP_URL=url))
        self.assertLess(time.monotonic() - start, 15)
        odd = self.art / "origin-chrome-ODD.json"
        for text in ("[]", "{", '{"targetId": "LEFT", "label": 5, "pid": "x"}'):
            odd.write_text(text)
            self.assertIn("1 leftover agent tab(s) left open", line() or "", text)
        odd.unlink()
        (conf / "browser-jobs.json").write_text('{"enabled": false}')
        self.assertIsNone(line())
        self.assertEqual(self.targets(), {"LIVE", "PERSON", "LEFT"})
        self.assertEqual(self.toolkit_calls(), [])

    def prepare_live_desk(self):
        lane = "BROWSE"
        session = "11111111-2222-4333-8444-555555555555"
        self.continuation_fixture(lane, status="live")
        opts = self.real_launch_options()
        del opts["FLEET_NO_DESKS"]
        home = self.root / "claude"
        transcript = home / "projects" / "fixture" / (session + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps(dict(type="user", sessionId=session, cwd=str(self.root),
                                             message=dict(role="user", content="fixture"))) + "\n")
        self.start_tab_lane_in_stub_pane(lane, session=session)
        self.add_tab("A", "form has unsaved input", label=lane)
        key = self.command("reserve", "A", lane=lane)
        opts.update(TAB_TEST_LAUNCH_NAME=lane, FLEET_CLAUDE_HOME=str(home), CLAUDE_CONFIG_DIR=str(home))
        return key, opts

    def test_stopped_desk_resumes_existing_tab_via_desks_up(self):
        key, opts = self.prepare_live_desk()
        self.fleet("stop", "BROWSE", **opts)
        self.fleet("tick", now=NOW + 60)
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", lane=OTHER, ok=False))
        self.fleet("desks", "up", "--only", "BROWSE", "--resume", "--no-proof", timeout=DESKS_TIMEOUT, **opts)
        self.assert_can_use_and_release(key, "BROWSE")

    def test_desks_restart_resumes_existing_tab(self):
        key, opts = self.prepare_live_desk()
        tmux = self.root / "bin" / "tmux"
        # The restart verifies the old pane is idle and the new pane has a different ID. _read_screen reads the cursor
        # and the screen in one call joined by ";" (#637), so that form answers both, cursor line first.
        tmux.write_text(tmux.read_text().replace("case \"$*\" in\n", """case "$*" in
  *cursor_x*\\;*capture-pane*) printf '2\\t0\\t0\\n❯ \\n' ;;
  *capture-pane*) printf '❯ \\n' ;;
  *cursor_x*) printf '2\\t0\\t0\\n' ;;
""", 1).replace("%%88", "%%89"))
        self.fleet("desks", "restart", "BROWSE", "--no-proof", "--wait", "--poll", "0.1", "--timeout", "30",
                   timeout=DESKS_TIMEOUT, **opts)
        self.assert_can_use_and_release(key, "BROWSE")

    def test_failed_launch_then_park_does_not_transfer_id_to_unrelated_launch(self):
        self.continuation_fixture(OWNER, status="live")
        opts = dict(self.real_launch_options(), TAB_TEST_LAUNCH_NAME=OWNER)
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.fleet("reopen", OWNER, "--fresh", ok=False, **opts)
        entry = json.loads(self.roster.read_text())[OWNER]
        self.assertTrue(entry["launchPending"])
        self.assertEqual(entry["laneId"], f"fixture-{OWNER}")
        panes = self.root / "panes"
        panes.write_text("".join(line for line in panes.read_text().splitlines(keepends=True)
                                 if not line.startswith("%88\t")))
        self.fleet("park", OWNER, "--no-compact", **opts)
        self.fleet("launch", "--no-proof", "--dir", str(self.root), OWNER, "prompt", "Other job", **opts)
        self.assertEqual(self.list_tabs(), {})
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", ok=False))
        self.fleet("tick", now=NOW + 60)
        self.assertNotIn(key, self.private_records())
        self.assertEqual(self.targets(), {"A"})

    def failed_fresh_launch_with_gone_pane(self):
        self.continuation_fixture(OWNER, status="live")
        opts = dict(self.real_launch_options(), TAB_TEST_LAUNCH_NAME=OWNER)
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.fleet("reopen", OWNER, "--fresh", ok=False, **opts)
        self.assertTrue(json.loads(self.roster.read_text())[OWNER]["launchPending"])
        panes = self.root / "panes"
        panes.write_text("".join(line for line in panes.read_text().splitlines(keepends=True)
                                 if not line.startswith("%88\t")))
        return key, opts

    def test_plain_launch_after_failed_reopen_gets_a_new_identity(self):
        key, opts = self.failed_fresh_launch_with_gone_pane()
        self.fleet("launch", "--no-proof", "--dir", str(self.root), OWNER, "prompt", "Other job", **opts)
        self.assertEqual(self.list_tabs(), {})
        self.fleet("tick", now=NOW + 60)
        self.assertNotIn(key, self.private_records())
        self.assertEqual(self.targets(), {"A"})

    def test_failed_reopen_can_retry_without_park(self):
        key, opts = self.failed_fresh_launch_with_gone_pane()
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        self.assert_can_use_and_release(key)

    def test_stop_confirms_failed_launch_without_a_pane(self):
        key, opts = self.failed_fresh_launch_with_gone_pane()
        self.assertIn("OK stopped", self.fleet("stop", OWNER, **opts))
        entry = json.loads(self.roster.read_text())[OWNER]
        self.assertFalse(entry["launchPending"])
        self.assertTrue(entry["browseStopped"])
        self.fleet("tick", now=NOW + 60)
        self.assertIn(key, self.private_records())
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        self.assert_can_use_and_release(key)

    def test_impossible_parking_pid_does_not_hold_ended_lane_tabs(self):
        self.continuation_fixture(OWNER, status="live")
        self.add_tab("A")
        key = self.command("reserve", "A")
        marker = self.state / "parking" / OWNER
        marker.parent.mkdir()
        marker.write_text(str(2 ** 128) + "\n")
        self.edit_roster_lane(OWNER, status="done")
        self.fleet("tick")
        self.assertNotIn(key, self.private_records())
        self.assertEqual(self.targets(), {"A"})

    def learn_goal_fixture(self, *, legacy=False, clock_column="updated_at"):
        self.continuation_fixture(OWNER, status="live", legacy=legacy)
        codex = self.root / "codex"
        codex.mkdir()
        with contextlib.closing(sqlite3.connect(codex / "goals_1.sqlite")) as db:
            db.execute("create table thread_goals(thread_id, status%s)" %
                       (", " + clock_column if clock_column else ""))
            db.commit()
        self.edit_roster_lane(OWNER, cli="codex", mode="goal", at="2026-01-01T00:00:00Z")
        self.start_tab_lane_in_stub_pane(OWNER)
        goal = self.root / "widget-retry.goal.json"
        opts = dict(self.real_launch_options(), TAB_TEST_LAUNCH_NAME=OWNER, CODEX_HOME=str(codex),
                    FLEET_CODEX_BIN=str(ROOT / "test" / "stubs" / "codex"),
                    FLEET_PARK_WAIT="0", FLEET_PARK_CC_GAP="0", FLEET_LEARN_NOW="2026-01-04T00:00:00Z")
        return goal, opts

    def write_learn_goal(self, goal, text, items, *, created="2026-01-02T00:00:00Z"):
        goal.write_text(json.dumps({"goal": text, "createdAt": created, "learn": "teach", "done": items}))

    def park_learn_goal(self, goal, opts, *, status="complete", update_completion=True, raw=False):
        self.edit_roster_lane(OWNER, goalFile=str(goal), mode="goal")
        session = json.loads(self.roster.read_text())[OWNER]["session_id"]
        if not session:
            # The --no-proof Codex stub creates a pane without publishing a CLI session.
            session = "stub-codex-session"
            self.edit_roster_lane(OWNER, session_id=session)
        if update_completion:
            with contextlib.closing(sqlite3.connect(Path(opts["CODEX_HOME"]) / "goals_1.sqlite")) as db:
                db.execute("delete from thread_goals where thread_id = ?", (session,))
                columns = [row[1] for row in db.execute("pragma table_info(thread_goals)")]
                if "updated_at_ms" in columns:
                    db.execute("insert into thread_goals values(?, ?, ?)", (session, status, int(time.time() * 1000)))
                elif "updated_at" in columns:
                    db.execute("insert into thread_goals values(?, ?, ?)", (session, status, time.time()))
                else:
                    db.execute("insert into thread_goals values(?, ?)", (session, status))
                db.commit()
        (self.state / "launch" / f"{OWNER}.txt").write_text(f"/goal follow {goal}; the file wins\n")
        if raw:
            return self.run_child([str(ROOT / "bin" / "fleet"), "park", OWNER, "--no-compact"],
                                  env=dict(self.env, FLEET_NAME=OWNER, FLEET_NOW=str(NOW), **opts),
                                  capture_output=True, text=True, timeout=CHILD_TIMEOUT)
        return self.fleet("park", OWNER, "--no-compact", **opts)

    def learn_sync(self, opts):
        return json.loads(self.fleet("learn", "sync", "--force", "--json", **opts))

    def learned_goals(self, opts):
        return [row for row in json.loads(self.fleet("learn", "list", "--json", **opts))
                if row["source"]["type"] == "goal"]

    def test_learn_syncs_completed_goal_after_fresh_reopen(self):
        goal, opts = self.learn_goal_fixture()
        item = "PROJ-1: uploads now retry 3 times on a 503"
        self.write_learn_goal(goal, "Ship PROJ-1", [item])
        self.assertIn("goal=achieved", self.park_learn_goal(goal, opts))
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        current = json.loads(self.roster.read_text())[OWNER]
        self.assertIsNone(current["goalState"])
        self.assertEqual(current["mode"], "prompt")
        self.assertEqual(current["laneId"], f"fixture-{OWNER}")

        self.write_learn_goal(goal, "Ship PROJ-9", ["PROJ-9: unfinished revision"])
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        rows = self.learned_goals(opts)
        self.assertEqual([row["quote"] for row in rows], [item])
        self.assertEqual(rows[0]["source"]["path"], str(goal))
        goal.unlink()
        self.assertEqual(self.learn_sync(opts)["added"], [])

    def test_learn_midway_sync_does_not_import_unfinished_items(self):
        goal, opts = self.learn_goal_fixture()
        first, next_item, last = (
            "PROJ-1: uploads now retry 3 times on a 503",
            "PROJ-1: timeout reduced to 20 seconds",
            "PROJ-1: a regression check covers the timeout",
        )
        self.write_learn_goal(goal, "Ship PROJ-1", [first])
        self.park_learn_goal(goal, opts)
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        self.write_learn_goal(goal, "Ship PROJ-1", [first, next_item])
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertEqual([row["quote"] for row in self.learned_goals(opts)], [first])
        self.assertIn("goal=active", self.park_learn_goal(goal, opts, status="active"))
        self.assertEqual(self.learn_sync(opts)["added"], [])
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        self.write_learn_goal(goal, "Ship PROJ-1", [next_item, first, last])
        self.assertIn("goal=achieved", self.park_learn_goal(goal, opts))
        self.assertEqual(len(self.learn_sync(opts)["added"]), 2)
        self.assertCountEqual([row["quote"] for row in self.learned_goals(opts)], [first, next_item, last])

    def check_two_learn_goals(self, sync_between):
        goal, opts = self.learn_goal_fixture()
        first, second = "PROJ-1: uploads now retry 3 times on a 503", "PROJ-2: timeout reduced to 20 seconds"
        self.write_learn_goal(goal, "Ship PROJ-1", [first])
        self.park_learn_goal(goal, opts)
        if sync_between:
            self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        other = goal.with_name("second.goal.json")
        self.write_learn_goal(other, "Ship PROJ-2", [second], created="2026-01-03T00:00:00Z")
        self.assertIn("goal=achieved", self.park_learn_goal(other, opts))
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1 if sync_between else 2)
        ledger = self.state / "learn" / "ledger.jsonl"
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        self.assertEqual([r["quote"] for r in rows], [first, second])
        self.assertTrue(all(r["source"]["ref"].startswith(f"fixture-{OWNER}:") for r in rows))
        self.assertNotEqual(rows[0]["source"]["ref"], rows[1]["source"]["ref"])
        self.assertEqual(self.learn_sync(opts)["added"], [])
        self.assertEqual(list((self.state / "learn" / "pending-goals").glob("*.json")), [])

    def test_learn_queues_two_goals_in_order(self):
        self.check_two_learn_goals(sync_between=False)

    def test_learn_accepts_a_second_goal_after_sync(self):
        self.check_two_learn_goals(sync_between=True)

    def check_rebuild_goal_sequence(self, old_root, *, rewrite, with_teach, drop_after):
        global ROOT
        goal, opts = self.learn_goal_fixture(legacy=bool(old_root and old_root.name == "8c88dba"))
        (self.state / "learn").mkdir()
        (self.state / "learn" / "learn.json").write_text('{"scheduler":"fixed"}')
        first = "PROJ-1: uploads now retry 3 times on a 503"
        dropped = "PROJ-1: downloads now time out after 30 seconds"
        inserted = "PROJ-1: the export button now sends CSV with a header"
        second = "PROJ-2: exports now include a CSV header"
        unfinished = "PROJ-3: the unfinished export still omits labels"

        def check(expected):
            self.assertCountEqual([r["quote"] for r in self.learned_goals(opts)], expected)

        def rebuild_twice(expected):
            for _ in range(2):
                self.fleet("learn", "rebuild", **opts)
                check(expected)
                self.assertEqual(self.learn_sync(opts)["added"], [])
                check(expected)

        self.write_learn_goal(goal, "Ship PROJ-1", [first, dropped])
        if not with_teach:
            data = json.loads(goal.read_text())
            del data["learn"]
            goal.write_text(json.dumps(data))
        current_root = ROOT
        if old_root:
            ROOT = old_root
        try:
            check([])
            self.assertEqual(self.learn_sync(opts)["added"], [])
            check([])
            self.assertIn("goal=achieved", self.park_learn_goal(goal, opts))
            check([])
            self.assertEqual(len(self.learn_sync(opts)["added"]), 2)
            check([first, dropped])
            if old_root:
                cursor = json.loads((self.state / "learn" / "cursors.json").read_text())
                self.assertEqual(cursor["goals"][OWNER], "achieved")
            lid = next(row["lid"] for row in self.learned_goals(opts) if row["quote"] == dropped)
            if not drop_after:
                self.fleet("learn", "drop", lid, "--reason", "fixture drop", **opts)
                check([first])
        finally:
            ROOT = current_root

        if drop_after:
            check([first, dropped])
            self.fleet("learn", "drop", lid, "--reason", "after update", **opts)
        check([first])
        if rewrite:
            self.write_learn_goal(goal, "Draft PROJ-3", [unfinished], created="2026-01-05T00:00:00Z")
            check([first])
        # Run the old installation's first rebuild directly, without a migration sync.
        rebuild_twice([first])
        def manual_same_goal(items, expected):
            self.write_learn_goal(goal, "Ship PROJ-1", items)
            manual = self.fleet("learn", "sync", "--force", "--goal", str(goal), "--lane", OWNER, "--json", **opts)
            self.assertEqual(json.loads(manual)["added"], [])
            check(expected)
            rebuild_twice(expected)

        if drop_after:
            manual_same_goal([dropped, first], [first])

        self.fleet("reopen", OWNER, "--no-proof", **opts)
        check([first])
        self.write_learn_goal(goal, "Draft PROJ-3", [unfinished], created="2026-01-05T00:00:00Z")
        self.assertEqual(self.learn_sync(opts)["added"], [])
        check([first])
        self.assertIn("goal=achieved", self.park_learn_goal(goal, opts, update_completion=False))
        self.assertEqual(self.learn_sync(opts)["added"], [])
        check([first])
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        check([first])
        self.write_learn_goal(goal, "Ship PROJ-1", [dropped, inserted, first])
        self.assertIn("goal=achieved", self.park_learn_goal(goal, opts))
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        check([first, inserted])
        rebuild_twice([first, inserted])
        if not drop_after:
            manual_same_goal([first, dropped, inserted], [first, inserted])
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        check([first, inserted])
        self.write_learn_goal(goal, "Ship PROJ-2", [second], created="2026-01-06T00:00:00Z")
        self.assertIn("goal=achieved", self.park_learn_goal(goal, opts))
        check([first, inserted])
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        check([first, inserted, second])
        rebuild_twice([first, inserted, second])

        # A goal row's drop also survives a rebuild through the ledger copy of its dropped row. A row from any other
        # source (here the decisions log) is kept dropped only by _replay_drops from its drops.jsonl tombstone.
        said = "PROJ-9 downloads now time out after 45 seconds"
        (self.state / "decisions-log.jsonl").write_text(json.dumps({
            "id": "Q72", "at": "2026-01-03T00:00:00Z", "status": "answered", "who": "human", "verbatim": said,
        }) + "\n")

        def live_said():
            return [r for r in json.loads(self.fleet("learn", "list", "--json", **opts))
                    if r["quote"] == said and r["source"]["type"] != "goal"]

        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        row, = live_said()
        self.fleet("learn", "drop", row["lid"], "--reason", "not a lesson", **opts)
        self.assertEqual(live_said(), [])
        for _ in range(2):
            self.fleet("learn", "rebuild", **opts)
            self.assertEqual(live_said(), [])
            self.assertEqual(self.learn_sync(opts)["added"], [])
            self.assertEqual(live_said(), [])
        check([first, inserted, second])

        # After forget, explicit sync of the same identifiable goal is still idempotent.
        self.fleet("forget", OWNER, **opts)
        check([first, inserted, second])
        manual = self.fleet("learn", "sync", "--force", "--goal", str(goal), "--lane", OWNER, "--json", **opts)
        self.assertEqual(json.loads(manual)["added"], [])
        check([first, inserted, second])

    # Rebuild sequences from fresh and old state, one method per variant so they can go to different shards.
    # Each method runs in its own ReservationTest, so nothing carries between them.
    def test_learn_rebuild_sequences_from_fresh_and_old_state(self):
        self.rebuild_sequence(None, rewrite=True, with_teach=True, drop_after=False)

    def test_learn_rebuild_sequences_from_fresh_state_drop_after(self):
        self.rebuild_sequence(None, rewrite=True, with_teach=True, drop_after=True)

    def test_learn_rebuild_sequences_from_fresh_and_old_state_8c88dba(self):
        self.rebuild_sequence("8c88dba", rewrite=False, with_teach=True, drop_after=False)

    def test_learn_rebuild_sequences_from_8c88dba_rewritten_untaught_drop_after(self):
        self.rebuild_sequence("8c88dba", rewrite=True, with_teach=False, drop_after=True)

    def test_learn_rebuild_sequences_from_fresh_and_old_state_10c3414(self):
        self.rebuild_sequence("10c3414", rewrite=False, with_teach=False, drop_after=False)

    def test_learn_rebuild_sequences_from_10c3414_rewritten_drop_after(self):
        self.rebuild_sequence("10c3414", rewrite=True, with_teach=True, drop_after=True)

    def rebuild_sequence(self, revision, **variant):
        tree = None
        if revision:
            tree = self.root / revision
            tree.mkdir()
            archive = subprocess.run(["git", "archive", revision], cwd=ROOT, check=True, capture_output=True)
            subprocess.run(["tar", "-xf", "-", "-C", str(tree)], input=archive.stdout, check=True)
        self.check_rebuild_goal_sequence(tree, **variant)

    def test_learn_repark_is_idempotent_and_rebuild_keeps_imported_items(self):
        goal, opts = self.learn_goal_fixture()
        item = "PROJ-1: uploads now retry 3 times on a 503"
        self.write_learn_goal(goal, "Ship PROJ-1", [item])
        self.park_learn_goal(goal, opts)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        original = self.learned_goals(opts)[0]
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        self.park_learn_goal(goal, opts)
        self.assertEqual(self.learn_sync(opts)["added"], [])
        goal.unlink()
        result = self.run_child([sys.executable, "-c",
                                 "import fleet_learn as f; f.rebuild(source_events={'events': []})"],
                                env=dict(self.env, PYTHONPATH=str(ROOT / "lib"), **opts),
                                capture_output=True, text=True, timeout=CHILD_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        rows = self.learned_goals(opts)
        self.assertEqual([(row["lid"], row["quote"]) for row in rows], [(original["lid"], item)])

    def test_learn_skips_one_broken_saved_goal_and_retries_it(self):
        goal, opts = self.learn_goal_fixture()
        first, second = "PROJ-1: uploads now retry 3 times on a 503", "PROJ-2: timeout reduced to 20 seconds"
        self.write_learn_goal(goal, "Ship PROJ-1", [first])
        self.park_learn_goal(goal, opts)
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        pending = list((self.state / "learn" / "pending-goals").glob("*.json"))
        saved = pending[0] if pending else goal
        original = saved.read_text()
        saved.write_text("[]")
        other = goal.with_name("other.goal.json")
        self.write_learn_goal(other, "Ship PROJ-2", [second])
        self.edit_roster_lane(OTHER, status="parked", goalState="achieved", goalFile=str(other))
        result = self.learn_sync(opts)
        self.assertEqual([err["lane"] for err in result["goalErrors"]], [OWNER])
        self.assertEqual([row["quote"] for row in self.learned_goals(opts)], [second])
        saved.write_text(original)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertCountEqual([row["quote"] for row in self.learned_goals(opts)], [first, second])

    def test_learn_migrates_a_legacy_achieved_row_and_cursor_before_reopen(self):
        goal, opts = self.learn_goal_fixture(legacy=True)
        first, next_item = "PROJ-1: uploads now retry 3 times on a 503", "PROJ-1: timeout reduced to 20 seconds"
        self.write_learn_goal(goal, "Ship PROJ-1", [first, next_item])
        self.fleet("learn", "add", "--kind", "done", "--origin", "fleet", "--quote", first, "--teach",
                   "--source", f"goal:{OWNER}:done[0]", **opts)
        ledger = self.state / "learn" / "ledger.jsonl"
        row = json.loads(ledger.read_text())
        row["source"].update(path=str(goal), lane=OWNER)
        ledger.write_text(json.dumps(row) + "\n")
        cursor = self.state / "learn" / "cursors.json"
        cursor.write_text(json.dumps({"goals": {}}))
        # A manual import wrote an old ledger item but never advanced the automatic cursor.
        (self.root / "panes").write_text("")
        self.edit_roster_lane(OWNER, status="parked", goalState="achieved", goalFile=str(goal), pane=None)
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        goal.rename(goal.with_name("moved.goal.json"))
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertCountEqual([row["quote"] for row in self.learned_goals(opts)], [first, next_item])
        self.assertEqual(self.learn_sync(opts)["added"], [])

    def test_learn_keeps_goals_from_two_lane_ids_with_the_same_name(self):
        goal, opts = self.learn_goal_fixture()
        item = "PROJ-1: uploads now retry 3 times on a 503"
        self.write_learn_goal(goal, "Ship PROJ-1", [item])
        self.park_learn_goal(goal, opts)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.fleet("launch", "--cli", "codex", "--no-proof", "--dir", str(self.root),
                   OWNER, "prompt", "Other job", **opts)
        replacement = json.loads(self.roster.read_text())[OWNER]
        self.assertNotEqual(replacement["laneId"], f"fixture-{OWNER}")
        self.assertIn("goal=achieved", self.park_learn_goal(goal, opts))
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertEqual({row["source"]["ref"].split(":", 1)[0] for row in self.learned_goals(opts)},
                         {f"fixture-{OWNER}", replacement["laneId"]})

    def test_learn_failed_capture_warns_and_park_completes(self):
        goal, opts = self.learn_goal_fixture()
        goal.write_text("[]")
        # The successful command reports on stdout, the save failure on stderr.
        settings = dict(self.env, FLEET_NAME=OWNER, FLEET_NOW=str(NOW), **opts)
        self.edit_roster_lane(OWNER, goalFile=str(goal))
        with contextlib.closing(sqlite3.connect(Path(opts["CODEX_HOME"]) / "goals_1.sqlite")) as db:
            db.execute("insert into thread_goals values('old-session', 'complete', ?)", (NOW,))
            db.commit()
        result = self.run_child([str(ROOT / "bin" / "fleet"), "park", OWNER, "--no-compact"],
                                env=settings, capture_output=True, text=True, timeout=CHILD_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("goal=achieved", result.stdout)
        self.assertIn(f"WARN could not save the completed goal of {OWNER}", result.stderr)
        self.fleet("reopen", OWNER, "--fresh", "--no-proof", **opts)
        self.write_learn_goal(goal, "Ship PROJ-9", ["PROJ-9: unfinished revision"])
        self.assertEqual(self.learn_sync(opts)["added"], [])

    def upgrade_learn_rule(self, sequence, *, legacy):
        goal, opts = self.learn_goal_fixture(legacy=legacy)
        a = "PROJ-1: uploads now retry 3 times on a 503"
        b = "PROJ-1: downloads now time out after 30 seconds"
        c = "PROJ-1: the export button now sends CSV with a header"
        self.write_learn_goal(goal, "Ship PROJ-1", [a, b])
        # Both old releases wrote these name/index refs and an achieved cursor.
        for i, item in enumerate((a, b)):
            self.fleet("learn", "add", "--kind", "done", "--origin", "fleet", "--quote", item,
                       "--teach", "--source", f"goal:{OWNER}:done[{i}]", **opts)
        ledger = self.state / "learn" / "ledger.jsonl"
        rows = [json.loads(line) for line in ledger.read_text().splitlines()]
        for row in rows:
            row["source"].update(path=str(goal), lane=OWNER)
        ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        (self.state / "learn" / "cursors.json").write_text(json.dumps({"goals": {OWNER: "achieved"}}))
        (self.root / "panes").write_text(f"%2\t0\t1\t{NOW}\tbash {self.state}/launch/{OTHER}.sh\n")
        self.edit_roster_lane(OWNER, status="parked", goalState="achieved", goalFile=str(goal),
                              pane=None, parkedAt="2026-01-03T00:00:00Z")
        (self.state / "launch" / f"{OWNER}.txt").write_text(f"/goal follow {goal}\n")
        if sequence == "reopened":
            self.fleet("reopen", OWNER, "--no-proof", **opts)
            self.write_learn_goal(goal, "Ship PROJ-1", [c, a, b])
            self.park_learn_goal(goal, opts)
            self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
            self.assertCountEqual([r["quote"] for r in self.learned_goals(opts)], [a, b, c])
        elif sequence == "manual":
            manual = self.fleet("learn", "sync", "--force", "--goal", str(goal), "--lane", OWNER, "--json", **opts)
            self.assertEqual(json.loads(manual)["added"], [])
            self.write_learn_goal(goal, "Ship PROJ-1", [c, b, a])
            manual = self.fleet("learn", "sync", "--force", "--goal", str(goal), "--lane", OWNER, "--json", **opts)
            self.assertEqual(len(json.loads(manual)["added"]), 1)
            # Same text in another identified goal remains eligible.
            self.write_learn_goal(goal, "Ship PROJ-2", [a], created="2026-01-05T00:00:00Z")
            manual = self.fleet("learn", "sync", "--force", "--goal", str(goal), "--lane", OWNER, "--json", **opts)
            self.assertEqual(len(json.loads(manual)["added"]), 1)
        else:
            items = [c, a, b] if sequence == "inserted" else [c]
            self.write_learn_goal(goal, "Ship PROJ-1", items, created=None if sequence == "rewritten" else
                                  "2026-01-02T00:00:00Z")
            control = goal.with_name("other.goal.json")
            good = "PROJ-2: tests now verify redirects in two browsers"
            self.write_learn_goal(control, "Ship PROJ-2", [good])
            self.edit_roster_lane(OTHER, status="parked", goalState="achieved", goalFile=str(control))
            self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
            self.assertCountEqual([r["quote"] for r in self.learned_goals(opts)], [a, b, good])
        self.assertEqual(self.learn_sync(opts)["added"], [])

    def test_learn_upgrade_8c88dba_reopened(self):
        self.upgrade_learn_rule("reopened", legacy=True)

    def test_learn_upgrade_8c88dba_rewritten(self):
        self.upgrade_learn_rule("rewritten", legacy=True)

    def test_learn_upgrade_8c88dba_manual(self):
        self.upgrade_learn_rule("manual", legacy=True)

    def test_learn_upgrade_8c88dba_inserted(self):
        self.upgrade_learn_rule("inserted", legacy=True)

    def test_learn_upgrade_10c3414_reopened(self):
        self.upgrade_learn_rule("reopened", legacy=False)

    def test_learn_upgrade_10c3414_rewritten(self):
        self.upgrade_learn_rule("rewritten", legacy=False)

    def test_learn_upgrade_10c3414_manual(self):
        self.upgrade_learn_rule("manual", legacy=False)

    def test_learn_upgrade_10c3414_inserted(self):
        self.upgrade_learn_rule("inserted", legacy=False)

    def test_learn_plain_reopen_does_not_reuse_old_codex_completion(self):
        goal, opts = self.learn_goal_fixture()
        first = "PROJ-1: uploads now retry 3 times on a 503"
        self.write_learn_goal(goal, "Ship PROJ-1", [first])
        self.park_learn_goal(goal, opts)
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        self.write_learn_goal(goal, "Ship PROJ-2", ["PROJ-2: unfinished widget changes"])
        result = self.park_learn_goal(goal, opts, update_completion=False, raw=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("goal=achieved", result.stdout)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertEqual([r["quote"] for r in self.learned_goals(opts)], [first])
        self.assertIn("completion newer than launch", result.stderr)

    def test_learn_plain_reopen_accepts_real_codex_completion(self):
        goal, opts = self.learn_goal_fixture()
        item = "PROJ-1: uploads now retry 3 times on a 503"
        self.write_learn_goal(goal, "Ship PROJ-1", [item])
        self.park_learn_goal(goal, opts)
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        self.write_learn_goal(goal, "Ship PROJ-1", [item], created="2026-01-03T00:00:00Z")
        self.park_learn_goal(goal, opts)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 2)
        self.assertEqual([r["quote"] for r in self.learned_goals(opts)].count(item), 2)

    def test_learn_reads_installed_codex_clock_schema(self):
        goal, opts = self.learn_goal_fixture(clock_column="updated_at_ms")
        self.write_learn_goal(goal, "Ship PROJ-1", ["PROJ-1: uploads now retry 3 times on a 503"])
        self.park_learn_goal(goal, opts)
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        self.write_learn_goal(goal, "Ship PROJ-2", ["PROJ-2: still finishing the upload"])
        self.park_learn_goal(goal, opts, update_completion=False)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertEqual([r["quote"] for r in self.learned_goals(opts)],
                         ["PROJ-1: uploads now retry 3 times on a 503"])

    def test_learn_does_not_use_codex_database_mtime_as_completion(self):
        goal, opts = self.learn_goal_fixture(clock_column=None)
        self.write_learn_goal(goal, "Ship PROJ-1", ["PROJ-1: uploads now retry 3 times on a 503"])
        result = self.park_learn_goal(goal, opts, raw=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("goal=achieved", result.stdout)
        self.assertIn("completion newer than launch", result.stderr)
        self.assertEqual(self.learn_sync(opts)["added"], [])
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        with contextlib.closing(sqlite3.connect(Path(opts["CODEX_HOME"]) / "goals_1.sqlite")) as db:
            db.execute("alter table thread_goals add updated_at_ms integer")
            db.commit()
        self.park_learn_goal(goal, opts)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)

    def test_learn_checks_claude_completion_after_plain_reopen(self):
        goal, opts = self.learn_goal_fixture()
        home = self.root / "claude"
        session = "11111111-2222-4333-8444-555555555555"
        transcript = home / "projects" / "fixture" / (session + ".jsonl")
        transcript.parent.mkdir(parents=True)
        opts.update(FLEET_CLAUDE_HOME=str(home), CLAUDE_CONFIG_DIR=str(home))
        self.edit_roster_lane(OWNER, cli="claude", goalFile=str(goal), session_id=session)
        a = "PROJ-1: uploads now retry 3 times on a 503"
        b = "PROJ-2: downloads now time out after 30 seconds"

        def status(hint, timestamp):
            with transcript.open("a") as f:
                row = dict(type="attachment", timestamp=timestamp,
                           attachment=dict(type="goal_status", met=hint))
                f.write(json.dumps(row) + "\n")

        status(True, "2026-01-03T00:00:00.100Z")
        self.write_learn_goal(goal, "Ship PROJ-1", [a])
        self.assertIn("goal=achieved", self.fleet("park", OWNER, "--no-compact", **opts))
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        self.write_learn_goal(goal, "Ship PROJ-2", [b], created="2026-01-04T00:00:00Z")
        # A repeated report of the old met state is not a new goal completion.
        status(True, time.time())
        self.assertIn("goal=achieved", self.fleet("park", OWNER, "--no-compact", **opts))
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertEqual([r["quote"] for r in self.learned_goals(opts)], [a])
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        status(False, time.time())
        status(True, time.time())
        self.assertIn("goal=achieved", self.fleet("park", OWNER, "--no-compact", **opts))
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertCountEqual([r["quote"] for r in self.learned_goals(opts)], [a, b])

    def test_learn_checks_opencode_session_creation(self):
        goal, opts = self.learn_goal_fixture()
        opts["FLEET_OPENCODE_BIN"] = str(ROOT / "test" / "stubs" / "opencode")
        sid = "ses_fixture"
        launch = time.time() - 10
        session = {"id": sid, "metadata": {"goal": {"state": "complete"}},
                   "time": {"created": int((launch + 2) * 1000), "updated": int(time.time() * 1000)}}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path != "/session/" + sid:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(session).encode())

        server = ThreadingServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        first, unsafe = "PROJ-1: uploads now retry 3 times on a 503", "PROJ-2: drafts now use async export"
        for mode in ("fresh", "resume", "old-session"):
            with self.subTest(mode=mode):
                self.start_tab_lane_in_stub_pane(OWNER)
                self.edit_roster_lane(OWNER, cli="opencode", goalFile=str(goal), session_id=sid,
                                      goalLaunchAt=launch, status="live", pane="%88",
                                      resumedAt="2026-01-01T00:00:00Z" if mode == "resume" else None,
                                      port=server.server_port)
                if mode == "old-session":
                    session["time"]["created"] = int((launch - 2) * 1000)
                self.write_learn_goal(goal, mode, [first if mode == "fresh" else unsafe],
                                      created="2026-01-02T00:00:00Z" if mode == "fresh" else "2026-01-03T00:00:00Z")
                result = self.run_child([str(ROOT / "bin" / "fleet"), "park", OWNER, "--no-compact"],
                                        env=dict(self.env, FLEET_NAME=OWNER, FLEET_NOW=str(NOW), **opts),
                                        capture_output=True, text=True, timeout=CHILD_TIMEOUT)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("goal=achieved", result.stdout)
                self.assertEqual(result.stderr.count("completion newer than launch could not be verified"),
                                 0 if mode == "fresh" else 1)
                self.assertEqual(len(self.learn_sync(opts)["added"]), 1 if mode == "fresh" else 0)
                self.assertEqual([r["quote"] for r in self.learned_goals(opts)], [first])

    def check_learn_completion_transcript(self, cli, layout, home_var):
        goal, opts = self.learn_goal_fixture()
        a = "PROJ-1: uploads now retry 3 times on a 503"
        b = "PROJ-2: downloads now time out after 30 seconds"
        session = "11111111-2222-4333-8444-555555555555"
        home = self.root / cli
        transcript = home / layout.format(session=session)
        transcript.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "test" / "fixtures" / "lifecycle" / f"{cli}-goal-achieved.jsonl", transcript)
        opts[home_var] = str(home)
        opts[f"FLEET_{cli.upper()}_BIN"] = str(ROOT / "test" / "stubs" / cli)
        self.edit_roster_lane(OWNER, cli=cli, goalFile=str(goal), session_id=session)
        self.write_learn_goal(goal, "Ship PROJ-1", [a], created="2026-01-01T10:00:00Z")
        self.assertIn("goal=achieved", self.fleet("park", OWNER, "--no-compact", **opts))
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.write_learn_goal(goal, "Ship PROJ-2", [b])
        (self.root / "panes").write_text(
            f"%88\t0\t1\t{NOW}\tbash {self.state}/launch/{OWNER}.sh\n"
            f"%2\t0\t1\t{NOW}\tbash {self.state}/launch/{OTHER}.sh\n")
        self.edit_roster_lane(OWNER, pane="%88", status="live", goalLaunchAt=time.time())
        result = self.run_child([str(ROOT / "bin" / "fleet"), "park", OWNER, "--no-compact"],
                                env=dict(self.env, FLEET_NAME=OWNER, FLEET_NOW=str(NOW), **opts),
                                capture_output=True, text=True, timeout=CHILD_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("goal=achieved", result.stdout)
        self.assertIn("completion newer than launch could not be verified", result.stderr)
        self.assertEqual(self.learn_sync(opts)["added"], [])
        self.assertEqual([r["quote"] for r in self.learned_goals(opts)], [a])

    def test_learn_checks_kiro_workflow_completion_time(self):
        self.check_learn_completion_transcript("kiro", "sessions/fixture/{session}/messages.jsonl", "KIRO_HOME")

    def test_learn_checks_agy_planner_completion_time(self):
        self.check_learn_completion_transcript(
            "agy", "antigravity-cli/brain/{session}/.system_generated/logs/transcript.jsonl", "FLEET_AGY_HOME")

    def test_learn_reworded_goal_keeps_item_identity(self):
        goal, opts = self.learn_goal_fixture()
        a = "PROJ-1: uploads now retry 3 times on a 503"
        b = "PROJ-1: downloads now time out after 30 seconds"
        self.write_learn_goal(goal, "Ship PROJ-1", [a])
        self.park_learn_goal(goal, opts)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        self.write_learn_goal(goal, "Ship PROJ-1 and the timeout fix", [b, a])
        self.park_learn_goal(goal, opts)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertCountEqual([r["quote"] for r in self.learned_goals(opts)], [a, b])

    def test_learn_retries_failed_save_only_with_unchanged_file(self):
        self.check_learn_save_retry(changed=False)

    def test_learn_failed_save_refuses_a_rewritten_file(self):
        self.check_learn_save_retry(changed=True)

    def check_learn_save_retry(self, *, changed):
        goal, opts = self.learn_goal_fixture()
        item = "PROJ-1: uploads now retry 3 times on a 503"
        self.write_learn_goal(goal, "Ship PROJ-1", [item])
        pending = self.state / "learn" / "pending-goals"
        pending.parent.mkdir()
        pending.write_text("blocks directory creation\n")
        result = self.park_learn_goal(goal, opts, raw=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("goal=achieved", result.stdout)
        self.assertIn("WARN could not save", result.stderr)
        self.assertFalse(json.loads(self.roster.read_text())[OWNER]["goalSnapshot"])
        pending.unlink()
        if changed:
            data = json.loads(goal.read_text())
            goal.write_text(json.dumps(dict(data, nextAction="Finish the next stage")))
        control = goal.with_name("other.goal.json")
        good = "PROJ-2: tests now verify redirects in two browsers"
        self.write_learn_goal(control, "Ship PROJ-2", [good])
        self.edit_roster_lane(OTHER, status="parked", goalState="achieved", goalFile=str(control))
        result = self.learn_sync(opts)
        self.assertEqual(len(result["added"]), 1 if changed else 2)
        if changed:
            self.assertEqual([e["lane"] for e in result["goalErrors"]], [OWNER])
            self.assertIn(str(goal), result["goalErrors"][0]["reason"])
        self.assertCountEqual([r["quote"] for r in self.learned_goals(opts)], [good] if changed else [good, item])
        self.assertEqual(self.learn_sync(opts)["added"], [])

    def test_learn_bad_pending_directory_does_not_prevent_other_sync(self):
        _, opts = self.learn_goal_fixture()
        pending = self.state / "learn" / "pending-goals"
        pending.parent.mkdir()
        pending.write_text("blocks directory creation\n")
        (self.state / "decisions-log.jsonl").write_text(json.dumps({
            "id": "Q71", "at": "2026-01-03T00:00:00Z", "status": "answered", "who": "human",
            "verbatim": "PROJ-1 downloads now time out after 30 seconds",
        }) + "\n")
        result = self.learn_sync(opts)
        self.assertEqual([e["lane"] for e in result["goalErrors"]], ["pending-goals"])
        self.assertEqual(len(result["added"]), 1)

    def test_learn_cleans_abandoned_snapshot_temporary_files(self):
        goal, opts = self.learn_goal_fixture()
        self.write_learn_goal(goal, "Ship PROJ-1", ["PROJ-1: uploads now retry 3 times on a 503"])
        self.park_learn_goal(goal, opts)
        stale = self.state / "learn" / "pending-goals" / "tmpabandon1"
        stale.write_text("{")
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)
        self.assertFalse(stale.exists())

    def test_learn_temporary_cleanup_waits_for_a_writer(self):
        goal, opts = self.learn_goal_fixture()
        self.write_learn_goal(goal, "Ship PROJ-1", ["PROJ-1: uploads now retry 3 times on a 503"])
        self.park_learn_goal(goal, opts)
        learn = self.state / "learn"
        snapshot, = (learn / "pending-goals").glob("*.json")
        writing = snapshot.with_name(".snapshot-writing1")
        with (learn / ".goal-queue.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            snapshot.rename(writing)
            env = dict(self.env, FLEET_NAME=OWNER, FLEET_NOW=str(NOW), **opts)
            cmd = [str(ROOT / "bin" / "fleet"), "learn", "sync", "--force", "--json"]
            with self.child(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        process.communicate(timeout=1)
                    self.assertTrue(writing.exists())
                    writing.rename(snapshot)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                out, err = process.communicate(timeout=CHILD_TIMEOUT)
                self.assertEqual(process.returncode, 0, err.decode())
                self.assertEqual(len(json.loads(out)["added"]), 1)

    def test_learn_inline_goal_parks_without_warning(self):
        goal, opts = self.learn_goal_fixture()
        self.write_learn_goal(goal, "Ship PROJ-1", ["PROJ-1: uploads now retry 3 times on a 503"])
        self.park_learn_goal(goal, opts)
        self.fleet("reopen", OWNER, "--no-proof", **opts)
        self.edit_roster_lane(OWNER, goalFile=None)
        (self.state / "launch" / f"{OWNER}.txt").write_text("/goal inline goal\n")
        with contextlib.closing(sqlite3.connect(Path(opts["CODEX_HOME"]) / "goals_1.sqlite")) as db:
            db.execute("update thread_goals set updated_at=?", (time.time(),))
            db.commit()
        result = self.run_child([str(ROOT / "bin" / "fleet"), "park", OWNER, "--no-compact"],
                                env=dict(self.env, FLEET_NAME=OWNER, FLEET_NOW=str(NOW), **opts),
                                capture_output=True, text=True, timeout=CHILD_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("goal=achieved", result.stdout)
        self.assertNotIn("WARN", result.stderr)
        self.assertEqual(len(self.learn_sync(opts)["added"]), 1)

    def test_stale_parking_marker_does_not_hold_ended_lane_tabs(self):
        self.continuation_fixture(OWNER, status="live")
        self.add_tab("A")
        key = self.command("reserve", "A")
        marker = self.state / "parking" / OWNER
        marker.parent.mkdir()
        marker.write_text(str(os.getpid()) + "\n")
        self.edit_roster_lane(OWNER, status="done")
        self.fleet("tick")
        self.assertIn(key, self.private_records(), "a live parking marker still protects the reservation")
        os.utime(marker, (1, 1))
        self.fleet("tick", now=NOW + 60)
        self.assertNotIn(key, self.private_records())
        self.fleet("browse", "claim", "A", lane=OTHER)
        self.assertEqual(self.targets(), {"A"})

    def test_move_back_upgrades_legacy_reservation_from_source_session(self):
        launcher = self.continuation_fixture(OWNER, legacy=True)
        opts = dict(self.real_launch_options(), TAB_TEST_LAUNCH_NAME=OWNER)
        saved = "11111111-2222-4333-8444-555555555555"
        goal = self.root / "fixture.json"
        goal.write_text("{}")
        self.edit_roster_lane(OWNER, status="live", cli="codex", session_id="source-codex",
                              goalFile=str(goal), cliMoves=[dict(cli="claude", session_id=saved)])
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.edit_roster_lane(OWNER, status="parked")

        # Run the real launch and roster publication. Stub the Claude process proof and the goal reader.
        kit = self.root / "kit"
        (kit / "bin").mkdir(parents=True)
        for path in ROOT.iterdir():
            if path.is_dir() and path.name != "bin":
                (kit / path.name).symlink_to(path)
        for path in (ROOT / "bin").iterdir():
            if path.name != "fleet":
                (kit / "bin" / path.name).symlink_to(path)
        real_fleet = kit / "bin" / "fleet"
        proof = "  local name=$1 sid=$2 pane=$3 mode=$4 panepid="
        source = (ROOT / "bin" / "fleet").read_text()
        self.assertEqual(source.count(proof), 1)
        real_fleet.write_text(source.replace(proof, "  return 0 # fixture Claude proof\n" + proof))
        real_fleet.chmod(0o700)
        launcher.write_text("#!/bin/sh\n[ \"$1\" != handoff ] || exit 0\nexec "
                            + shlex.quote(str(real_fleet)) + ' "$@"\n')
        launcher.with_name("fleet-goal").write_text("#!/bin/sh\nprintf '%s\\n' "
                                                   + shlex.quote(f"/goal Complete {goal}, file wins, or stop after 5 turns.") + "\n")
        cmd = self.continuation_cmd("move")[:-2] + ["--back"]
        result = self.run_child(cmd, env=dict(self.env, **opts), capture_output=True, text=True, timeout=CHILD_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(self.roster.read_text())[OWNER]["session_id"], saved)
        self.fleet("tick")
        self.assert_can_use_and_release(key)

    def test_reused_pane_cannot_make_lane_ended(self):
        key = self.parked_tab()
        panes = self.root / "panes"
        lines = panes.read_text().splitlines(keepends=True)
        panes.write_text(lines[1].replace("%1", "%0", 1))
        self.command("sweep")
        self.assertIn(key, self.list_tabs())

    def test_sessionless_reservation_is_never_given_to_new_lane(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        rows = self.private_records()
        rows[key]["session"] = None
        self.ledger_path().write_text(json.dumps(rows))
        self.rows[OWNER]["session_id"] = "another-session"
        self.write_roster()
        self.assertEqual(self.list_tabs(), {})
        self.assertIn("owned by this lane", self.command("reopen", key, ok=False))
        self.assertIn("reserved by another lane", self.fleet("browse", "claim", "A", ok=False))
        self.rows[OWNER]["session_id"] = None
        self.write_roster()
        self.add_tab("B")
        self.assertIn("without the lane identity or session id", self.command("reserve", "B", ok=False))

    def test_reap_refuses_damaged_queue_and_preserves_protection(self):
        self.add_tab("A")
        self.command("reserve", "A")
        queue = self.state / "browse" / "reap.jsonl"
        contents = '{"target":"A","releasedReservation":true}\n{"target":'
        queue.write_text(contents)
        self.assertIn("damaged or unreadable reap queue", self.fleet("browse", "reap", ok=False))
        self.assertEqual(queue.read_text(), contents)
        self.assertEqual(self.targets(), {"A"})

    def test_reap_honors_reservation_and_queue_locks(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        for kind in ("operations", "reap"):
            with self.ledger_path().with_suffix(f".json.{kind}.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertIn("browse state is busy", self.fleet("browse", "reap", ok=False))
        self.command("release", key)
        self.assertIn("no safe close proof", self.fleet("browse", "reap"))

    def test_queue_append_waits_for_reap_and_survives_rewrite(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.command("release", key)
        self.fleet("browse", "claim", "B", lane=OTHER)
        self.rows[OTHER]["status"] = "done"
        self.write_roster()
        queue = self.state / "browse" / "reap.jsonl"
        self.hold_listing = True
        cmd = [str(ROOT / "bin" / "fleet"), "browse"]
        with self.child(cmd + ["reap"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as reap:
            self.assertTrue(self.listing_read.wait(3))
            with self.child(cmd + ["sweep"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as sweep:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        sweep.communicate(timeout=0.8)
                finally:
                    self.resume_listing.set()
                self.assertEqual(sweep.communicate(timeout=5)[1], b"")
                self.assertEqual(sweep.returncode, 0)
            self.assertIn(b"no safe close proof", reap.communicate(timeout=5)[0])
            self.assertEqual(reap.returncode, 0)
        self.assertEqual({json.loads(line)["target"] for line in queue.read_text().splitlines()}, {"A", "B"})

    def test_corrupt_reservations_do_not_break_unrelated_claim_and_sweep(self):
        self.fleet("browse", "claim", "OLD")
        self.rows[OWNER]["status"] = "parked"
        self.write_roster()
        (self.state / "browse" / "tab-reservations.json").write_text("{")
        self.fleet("browse", "claim", "UNRELATED", lane=OTHER)
        self.assertIn("OLD", self.fleet("browse", "sweep", "--lane", OWNER))
        self.assertIn("could not verify tab reservations", self.fleet("browse", "reap", ok=False))

    def test_unrelated_claim_does_not_wait_for_browser_operation(self):
        self.add_tab("A")
        self.command("reserve", "A")
        with (self.state / "browse" / "tab-reservations.json.operations.lock").open("a") as operation:
            fcntl.flock(operation, fcntl.LOCK_EX)
            self.fleet("browse", "claim", "UNRELATED", lane=OTHER)

    def test_dead_lane_releases_reservation_lease_and_preserves_reap_safety(self):
        self.add_tab("A")
        self.command("reserve", "A")
        token = "chrome:A:" + "a" * 24
        (self.art / "lease-chrome-A.json").write_text(json.dumps(dict(
            backend="chrome", targetId="A", label=OWNER, pid=os.getpid(), nonce="a" * 24,
            lastUsedAt=NOW * 1000, ttlMs=10 ** 15)))
        self.fleet("browse", "claim", token)
        self.fleet("browse", "sweep", "--lane", OWNER)
        self.assertFalse((self.root / "release-page").exists())
        self.rows[OWNER]["status"] = "done"
        self.write_roster()
        self.fleet("tick", now=NOW + 60)
        self.assertTrue((self.root / "release-page").exists())
        self.assertIn("no safe close proof", self.fleet("browse", "reap"))
        self.assertIn("no safe close proof", self.fleet("browse", "reap"))
        self.assertEqual(self.targets(), {"A"})


if __name__ == "__main__":
    unittest.main()
