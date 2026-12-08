"""Fleet browser reservations through the CLI and tick, with a private CDP fixture."""

import fcntl
import http.server
import json
import os
import runpy
import shlex
import shutil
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

TOOLKIT = r"""
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["TAB_TEST_FIXTURE"])
origins = Path(os.environ["CDP_ARTIFACT_DIR"])
fixture = root / "targets.json"
rows = json.loads(fixture.read_text())
def tool(verb, args):
    with (root / "calls.jsonl").open("a") as f:
        print(json.dumps([verb, args]), file=f)
    assert not any("PRIVATE-FIXTURE" in arg for arg in sys.argv)
    if verb == "list_pages":
        marker = root / "fail-connect"
        if marker.exists():
            marker.unlink()
            raise ValueError("could not connect")
        return dict(pages=rows, count=len(rows))
    if verb == "evaluate_script":
        tab = next(t for t in rows if t["id"] == args["target"])
        return tab.get("fixtureMode", "closed shadow roots or unload listeners cannot be verified")
    if verb == "new_page":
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
        assert args["respectBeforeUnload"] is True
        if args["target"] != "REFUSED":
            fixture.write_text(json.dumps([t for t in rows if t["id"] != args["target"]]))
        return dict(success=True)
    if verb == "navigate_page":
        target = next(t for t in rows if t["id"] == args["target"])
        target["url"] = (root / "redirect").read_text() if (root / "redirect").exists() else args["url"]
        fixture.write_text(json.dumps(rows))
        if (root / "lose-navigation-reply").exists():
            sys.exit(4)
        return {}
    raise AssertionError(verb)

if len(sys.argv) > 1:
    assert sys.argv[1] == "release_page"
    (root / "release-page").touch()
    print("{}")
    sys.exit(0)
for raw in sys.stdin:
    request = json.loads(raw)
    if request["method"] == "initialize":
        response = dict(protocolVersion="2024-11-05")
    elif request["method"] == "tools/call":
        try:
            value = tool(request["params"]["name"], request["params"]["arguments"])
            response = dict(content=[dict(type="text", text=json.dumps(value))])
        except ValueError as exc:
            response = dict(isError=True, content=[dict(type="text", text=str(exc))])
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

    def add_tab(self, target, mode="closed shadow roots or unload listeners cannot be verified", *, label=OWNER, kept=False, human=False):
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
        self.assertEqual(len(self.toolkit_calls()), 2)
        self.fleet("tick", now=NOW + 60)
        self.assertEqual(self.targets(), {"AGENT"})
        self.assertIn("cannot be verified", self.command("list"))
        self.assertNotIn("PRIVATE-FIXTURE", self.command("list", "--json"))
        self.tab("AGENT")
        self.assertIn(f"parked tab reservation {key}", self.fleet("tick", now=NOW + 61))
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
            self.add_tab(target, "safe to close")
            self.command("reserve", target)
        self.command("sweep", now=NOW + 59)
        self.assertEqual(self.targets(), {"SAFE", "REFUSED"})
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), {"REFUSED"})
        self.assertIn("browser did not confirm target disappeared", self.command("list"))
        self.assertEqual({r["state"] for r in self.list_tabs().values()}, {"open", "parked"})

    def test_activity_before_idle_and_navigation_stick_through_another_sweep(self):
        self.add_tab("A")
        self.add_tab("B")
        a = self.command("reserve", "A")
        b = self.command("reserve", "B")
        self.tab("A", fixtureMode="viewed, activated or navigated")
        self.command("sweep", now=NOW + 59)
        self.tab("A", fixtureMode="closed shadow roots or unload listeners cannot be verified")
        self.tab("B", url=ADDRESS + "&navigated=yes")
        self.command("sweep", now=NOW + 60)
        self.assertEqual(self.targets(), {"A", "B"})
        self.assertEqual(self.list_tabs()[a]["reason"], "viewed, activated or navigated")
        self.assertEqual(self.list_tabs()[b]["reason"], "tab navigated outside its reservation")
        self.tab("B")
        self.command("sweep", now=NOW + 61)
        self.command("reopen", b)
        self.assertEqual([args["url"] for verb, args in self.toolkit_calls() if verb == "navigate_page"], [ADDRESS])

    def test_dirty_visible_and_human_tabs_stay_open(self):
        for target, mode in (("DIRTY", "form has unsaved input"), ("VISIBLE", "viewed, activated or navigated"),
                             ("UNKNOWN", "closed shadow roots or unload listeners cannot be verified")):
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
        self.assertIn("closed shadow roots or unload listeners cannot be verified", self.command("list"))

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
        self.command("sweep", now=NOW + 60)
        (self.root / "fail-connect").touch()
        self.assertIn("could not be confirmed", self.command("reopen", key, ok=False))
        self.assertEqual(self.targets(), set())
        (self.root / "lose-reopen-reply").touch()
        self.command("reopen", key, ok=False)
        self.assertEqual(self.list_tabs()[key]["state"], "opening")
        (self.root / "redirect").write_text("https://example.test/redirected")
        (self.root / "lose-navigation-reply").touch()
        self.assertNotIn("PRIVATE-FIXTURE", self.command("reopen", key, ok=False))
        self.assertEqual(self.list_tabs()[key]["state"], "loading")
        self.assertEqual(self.command("reopen", key), "REOPENED")
        self.assertEqual([verb for verb, _ in self.toolkit_calls()].count("new_page"), 1)
        self.assertEqual([verb for verb, _ in self.toolkit_calls()].count("navigate_page"), 1)
        self.command("release", key)
        self.assertEqual(self.list_tabs(), {})
        self.assertEqual(self.targets(), {"REOPENED"})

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
            lastUsedAt=NOW * 1000, ttlMs=300)))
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


class ObserverScriptTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node executes the page observer")
    def test_actual_observer_on_dom_fixtures(self):
        observer = runpy.run_path(str(ROOT / "lib" / "fleet_browse.py"))["TAB_OBSERVE"]
        expressions = [observer % ('"__fleet_test"', mode) for mode in ("true", "false")]
        js = r"""
const assert = require('node:assert/strict');
const { runInNewContext } = require('node:vm');
const [arm, read] = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const unknown = 'closed shadow roots or unload listeners cannot be verified';
function dom() {
    const doc = Object.assign(new EventTarget(), {
        visibilityState: 'hidden', hasFocus: () => false, readyState: 'complete',
        designMode: 'off', scripts: [], embedded: null, elements: [], controls: [],
        querySelector: () => doc.embedded,
        querySelectorAll: selector => selector === '*' ? doc.elements
            : selector === 'audio, video' ? doc.media || [] : doc.controls
    });
    return { document: doc, window: new EventTarget(), location: {href: 'about:blank'},
             navigator: {userActivation: {hasBeenActive: false}},
             performance: {getEntriesByType: () => []}, HTMLSelectElement: class {} };
}
const check = (fixture, expected) => assert.equal(runInNewContext(read, fixture), expected);
const baseline = dom();
assert.equal(runInNewContext(arm, baseline), unknown);
check(baseline, unknown);
baseline.document.visibilityState = 'visible';
baseline.document.dispatchEvent(new Event('visibilitychange'));
baseline.document.visibilityState = 'hidden';
baseline.document.dispatchEvent(new Event('visibilitychange'));
check(baseline, 'viewed, activated or navigated');

for (const [mutate, expected] of [
    [d => { d.navigator.userActivation.hasBeenActive = true }, 'viewed, activated or navigated'],
    [d => { d.location.href = 'about:blank#changed' }, 'viewed, activated or navigated'],
    [d => { d.window = new EventTarget() }, 'document changed or observation unavailable'],
    [d => { d.document.controls = [{type:'number', value:'', defaultValue:'',
                                    validity:{badInput:true}}] }, 'form has unsaved input'],
    [d => { d.document.controls = [{type:'text', value:'draft', defaultValue:'',
                                    validity:{badInput:false}}] }, 'form has unsaved input'],
    [d => { d.document.elements = [{localName:'section', shadowRoot:null}] }, unknown],
    [d => { d.document.elements = [{localName:'section', shadowRoot:{}}] }, 'custom elements or shadow content'],
    [d => { d.document.embedded = {localName:'iframe'} }, 'editable or embedded content'],
    [d => { d.document.designMode = 'on' }, 'editable or embedded content'],
    [d => { d.document.media = [{paused:false}] }, 'media is playing'],
    [d => { d.window.onbeforeunload = () => {} }, 'page scripts may hold unsaved state'],
    [d => { d.window.addEventListener('beforeunload', () => {}) }, unknown],
]) {
    const fixture = dom();
    runInNewContext(arm, fixture);
    mutate(fixture);
    check(fixture, expected);
}
"""
        result = subprocess.run(["node", "-e", js], input=json.dumps(expressions),
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
