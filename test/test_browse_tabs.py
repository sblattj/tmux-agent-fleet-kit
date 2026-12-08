"""Fleet browser reservations through the CLI and tick, with a private CDP fixture."""

import http.server
import json
import os
import shlex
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
ADDRESS = "https://example.test/document"
NOW = 1800000000

TOOLKIT = r"""
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["TAB_TEST_FIXTURE"])
origins = Path(os.environ["CDP_ARTIFACT_DIR"])
fixture = root / "targets.json"
rows = json.loads(fixture.read_text())
verb, _, args = sys.argv[1:]
args = json.loads(args)
with (root / "calls.jsonl").open("a") as f:
    print(json.dumps([verb, args]), file=f)
if verb == "evaluate_script":
    tab = next(t for t in rows if t["id"] == args["target"])
    mode = tab.get("fixtureMode", "clean")
    if mode == "clean":
        fixture.write_text(json.dumps([t for t in rows if t is not tab]))
        print(json.dumps("requested"))
    elif mode == "blocked":
        print(json.dumps("requested"))
    else:
        print(json.dumps(mode))
elif verb == "new_page":
    target = "REOPENED"
    rows.append(dict(id=target, type="page", url=args["url"]))
    fixture.write_text(json.dumps(rows))
    origin = dict(backend="chrome", targetId=target, label=args["label"], openedBy="cli",
                  kept=False, createdAt=int(time.time()*1000))
    (origins / ("origin-chrome-" + target + ".json")).write_text(json.dumps(origin))
    if (root / "lose-reopen-reply").exists():
        sys.exit(4)
    print(json.dumps(dict(targetId=target)))
else:
    raise AssertionError(verb)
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
        self.rows = {lane: dict(status="live", pane="%%%d" % i, session_id="session-" + lane)
                     for i, lane in enumerate((OWNER, OTHER))}
        for path in (self.art, self.state / "launch", self.root / "bin"):
            path.mkdir(parents=True)
        # Use fleet's real pane-ownership parser on private, deterministic tmux output.
        tmux = self.root / "bin" / "tmux"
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
                        FLEET_SIDE_WATCH_SPAWN="0", PATH=str(tmux.parent) + os.pathsep + self.env["PATH"])

    def write_roster(self):
        self.roster.write_text(json.dumps(self.rows))

    def add_tab(self, target, mode="clean", *, label=OWNER, kept=False, human=False):
        rows = json.loads(self.pages.read_text())
        rows.append(dict(id=target, type="page", url=ADDRESS, fixtureMode=mode))
        self.pages.write_text(json.dumps(rows))
        if not human:
            (self.art / f"origin-chrome-{target}.json").write_text(json.dumps(dict(
                backend="chrome", targetId=target, openedBy="cli", kept=kept, createdAt=1000, label=label)))

    def fleet(self, *args, lane=OWNER, now=NOW, ok=True, **settings):
        env = dict(self.env, FLEET_NAME=lane, FLEET_NOW=str(now), FLEET_BROWSE_IDLE_SECS="60")
        env.update(settings)
        result = subprocess.run([str(ROOT / "bin" / "fleet"), *args], env=env, text=True,
                                capture_output=True, timeout=20)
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

    def test_owner_parks_through_tick_and_reopens_same_url_and_label(self):
        self.add_tab("AGENT", label="reference")
        lease = self.art / "lease-chrome-AGENT.json"
        lease.write_text(json.dumps(dict(label=OWNER, pid=os.getpid(), lastUsedAt=NOW * 1000, ttlMs=1000)))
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
        self.assertIn(f"parked tab reservation {key}", self.fleet("tick", now=NOW + 60))
        self.assertEqual(self.targets(), set())
        self.assertEqual(self.list_tabs()[key]["state"], "parked")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual(self.command("reserve", "REOPENED"), key)
        self.assertEqual(self.targets(), {"REOPENED"})
        opened = [args for verb, args in self.toolkit_calls() if verb == "new_page"]
        self.assertEqual(opened, [{"url": ADDRESS, "label": "reference", "focus": False}])

    def test_live_lease_and_navigation_extend_idle_time(self):
        self.add_tab("A")
        key = self.command("reserve", "A", FLEET_BROWSE_IDLE_SECS="5")
        lease = self.art / "lease-chrome-A.json"
        lease.write_text(json.dumps(dict(label=OWNER, pid=os.getpid(), lastUsedAt=(NOW + 70) * 1000, ttlMs=30000)))
        self.command("sweep", now=NOW + 90, FLEET_BROWSE_IDLE_SECS="5")
        self.assertEqual(self.toolkit_calls(), [])
        lease.unlink()
        new_url = ADDRESS + "?version=2"
        rows = json.loads(self.pages.read_text())
        rows[0]["url"] = new_url
        self.pages.write_text(json.dumps(rows))
        self.command("sweep", now=NOW + 95, FLEET_BROWSE_IDLE_SECS="5")
        self.assertEqual(self.toolkit_calls(), [])
        self.assertIn("A", self.targets())
        self.command("sweep", now=NOW + 100, FLEET_BROWSE_IDLE_SECS="5")
        self.assertEqual(self.targets(), set())
        self.assertEqual(self.list_tabs()[key]["url"], new_url)
        self.command("reopen", key)
        self.assertEqual(self.toolkit_calls()[-1][1]["url"], new_url)

    def test_dirty_visible_human_and_unconfirmed_close_stay_open(self):
        for target, mode in (("DIRTY", "dirty"), ("VISIBLE", "visible"), ("BLOCKED", "blocked"), ("CLEAN", "clean")):
            self.add_tab(target, mode)
            self.command("reserve", target)
        self.add_tab("PERSON", human=True)
        self.add_tab("KEPT", kept=True)
        for target in ("PERSON", "KEPT"):
            self.assertIn("agent-created", self.command("reserve", target, ok=False))
        self.fleet("tick", now=NOW + 60)
        self.assertEqual(self.targets(), {"DIRTY", "VISIBLE", "BLOCKED", "PERSON", "KEPT"})
        self.assertEqual({r["target"] for r in self.list_tabs().values() if r["state"] == "open"},
                         {"DIRTY", "VISIBLE", "BLOCKED"})
        self.assertIn("form has unsaved input", self.command("list"))
        self.assertIn("tab is in view", self.command("list"))
        self.assertIn("browser did not confirm close", self.command("list"))
        seen = {args["target"] for verb, args in self.toolkit_calls() if verb == "evaluate_script"}
        self.assertEqual(seen, {"DIRTY", "VISIBLE", "BLOCKED", "CLEAN"})

    def test_restart_and_gone_lane_reconcile_without_closing_restored_tab(self):
        self.add_tab("RESTORED")
        key = self.command("reserve", "RESTORED")
        self.rows[OWNER]["status"] = "parked"
        self.write_roster()
        self.fleet("browse", "sweep", "--lane", OWNER)
        self.instance = "browser-after-restart"
        self.fleet("tick", now=NOW + 61)
        self.assertEqual(self.targets(), {"RESTORED"})
        self.assertEqual(self.toolkit_calls(), [])
        self.rows[OWNER]["status"] = "live"
        self.write_roster()
        self.assertEqual(self.list_tabs()[key]["state"], "parked")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        del self.rows[OWNER]
        self.write_roster()
        self.assertIn(f"released tab reservation {key}", self.fleet("tick", now=NOW + 62))
        self.rows[OWNER] = dict(status="live", pane="%0", session_id="different-session")
        self.write_roster()
        self.assertEqual(self.list_tabs(), {})
        self.assertEqual(self.targets(), {"RESTORED", "REOPENED"})

    def test_reopen_recovers_after_the_tool_response_is_lost(self):
        self.add_tab("A")
        key = self.command("reserve", "A")
        self.command("sweep", now=NOW + 60)
        (self.root / "lose-reopen-reply").touch()
        self.command("reopen", key, ok=False)
        self.assertEqual(self.list_tabs()[key]["state"], "opening")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual([verb for verb, _ in self.toolkit_calls()].count("new_page"), 1)
        self.command("release", key)
        self.assertEqual(self.list_tabs(), {})
        self.assertEqual(self.targets(), {"REOPENED"})
