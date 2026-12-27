"""Issue #1161: lib/fleet_tools_apply.py on real roster rows, with a stub OpenCode server. Its start, its look at a pane and
its messages are replaced; test_tools_apply.sh runs those with a real tmux. Here: a deny that comes in while the tool is being
given, what an allow may cover, whose turn it is in the tick, a lane that was retired or parked for the night meanwhile, and an
add that comes in while a start fails."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
from loopback_httpd import Server  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
import fleet_tools_apply as ap  # noqa: E402
import fleet_tools_ask as asks  # noqa: E402

WEB = ["webfetch", "websearch", "codesearch"]


class Killed(BaseException):
    pass


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def answer(self, x):
        body = json.dumps(x).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s = self.server.case
        self.answer({"/config": s.config, "/mcp": s.mcp, "/session/ses_1": s.session}.get(self.path.split("?")[0], []))

    def do_PATCH(self):
        s = self.server.case
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s.patches.append(body)
        s.session["permission"] = body["permission"]
        self.answer(s.session)


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="toolsapplyunit.")
        self.addCleanup(shutil.rmtree, self.dir)
        env = no_host_tick(dict(os.environ), self.dir)
        for k in [k for k in env if k.startswith("FLEET_") and k not in ("FLEET_ROLES_FILE", "FLEET_SCHEDULE_SPAWN")]:
            del env[k]
        env.update(FLEET_STATE=os.path.join(self.dir, "state"), FLEET_CONFIG_DIR=os.path.join(self.dir, "cfg"),
                   FLEET_TOOLS_APPLY_SPAWN="0", FLEET_GOAL_REARM_SPAWN="0")
        os.makedirs(env["FLEET_STATE"])
        self.told, self.opened, self.spawned, self.up = [], [], [], {}
        self.starts = True
        for p in (mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(ap.mesh, "deliver", self.deliver),
                  mock.patch.object(asks, "_deliver", lambda f, to, text: (self.deliver(f, to, text), (True, "delivered"))[1]),
                  mock.patch.object(asks, "_answerer", lambda: ("route", "ROUTE")),
                  mock.patch.object(ap, "_alive", lambda lane, row: self.up.get(lane, False)),
                  mock.patch.object(ap, "_reopen", self.reopen),
                  mock.patch.object(ap, "spawn", self.spawned.append)):
            p.start()
            self.addCleanup(p.stop)

    def deliver(self, frm, to, text, **more):
        self.told.append((to, text))
        return "delivered"

    def reopen(self, lane, fd, no_proof):
        self.opened.append(lane)
        if self.starts:
            self.up[lane] = True
        return self.starts, "the window failed"

    def row(self, step="waiting", names=("web",), ids=("T7",), adds=("web",), status="live", more=None, **mark):
        m = ap.new_mark(names, ids, "", "route:ROUTE", False, "L1")
        m.update({"step": step, "start": ["2026-01-01T00:00:00Z", None]}, **mark)
        return dict({"cli": "claude", "role": "worker", "dir": self.dir, "status": status, "laneId": "L1", "session_id": "ses_1",
                     "at": "2026-01-01T00:00:00Z", "blockedTools": "", "keepTools": "", "toolsPending": m,
                     "tools": {"answer": ["base"], "by": "flag", "at": "2026-01-01T00:00:00Z", "adds": list(adds),
                               "out": ["web", "agents"], "asks": [
                                   {"id": i, "name": n, "state": "coming", "why": "w", "by": "A"} for i, n in zip(ids, names)]}},
                    **(more or {}))

    def path(self):
        return os.path.join(os.environ["FLEET_STATE"], "roster.json")

    def put(self, **rows):
        with open(self.path(), "w", encoding="utf-8") as f:
            json.dump(rows, f)

    def get(self, lane="A"):
        with open(self.path(), encoding="utf-8") as f:
            return json.load(f)[lane]

    def states(self):
        return {a["id"]: a["state"] for a in self.get()["tools"]["asks"]}

    def to(self, who):
        return [t for w, t in self.told if w == who]


class OpenCode(Case):
    def setUp(self):
        super().setUp()
        self.config = {"permission": {p: "deny" for p in WEB + ["task", "docs_*"]}}
        self.mcp, self.session, self.patches = {"docs": {"status": "connected"}}, {"id": "ses_1", "permission": []}, []
        s = Server(("127.0.0.1", 0), Handler)
        s.case = self
        threading.Thread(target=s.serve_forever, daemon=True).start()
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        self.port = s.server_port
        self.up["A"] = True
        self.oc = {"cli": "opencode", "port": self.port}

    def can(self, *names):
        return ap.live_can(dict(self.oc, session_id="ses_1"), list(names))

    def test_a_deny_while_it_is_being_given_is_refused(self):
        for point in ("live", "live-sent", "live-seen"):
            with self.subTest(point):
                self.session["permission"] = []
                self.told.clear()
                self.put(A=self.row(more=self.oc))

                def die(at, point=point):
                    if at == point:
                        raise Killed()
                with mock.patch.object(ap, "_die", die), self.assertRaises(Killed):
                    ap.run("A")
                with self.assertRaisesRegex(asks.Refused, "can't be denied any more"):
                    asks.deny("T7", "no")
                self.assertEqual(ap.run("A"), 0)
                self.assertEqual(self.states(), {"T7": "approved"})
                self.assertEqual(self.get()["tools"]["out"], ["agents"])
                self.assertIsNone(self.get()["toolsPending"])
                self.assertEqual(len(self.to("A")), 1)
                self.assertIn("Added: web.", self.to("A")[0])

    def test_a_deny_before_it_leaves_no_allow(self):
        self.put(A=self.row(more=self.oc))
        self.assertEqual(asks.deny("T7", "no"), 0)
        ap.run("A")
        self.assertEqual((self.states(), self.patches), ({"T7": "denied"}, []))

    def test_a_deny_during_the_look_after_another_start(self):
        """That start gave both; the denied one is never told as added."""
        r = self.row(names=("web", "agents"), ids=("T7", "T8"), adds=("web", "agents"))
        r["tools"]["out"] = []
        self.put(A=r)
        seen = []

        def held(lane, row, name):
            if not seen:
                seen.append(asks.deny("T7", "no"))
        with mock.patch.object(ap, "_held", held):
            ap.run("A")
        self.assertEqual(self.states(), {"T7": "denied", "T8": "approved"})
        self.assertIn("denied", self.to("A")[0])
        self.assertNotIn("web", self.to("A")[1])
        self.assertIn("Added: agents.", self.to("A")[1])

    def test_an_allow_covers_nothing_else(self):
        self.assertTrue(self.can("web"))
        self.assertTrue(self.can("mcp:docs"))
        self.mcp["plan"] = {"status": "connected"}
        self.config["permission"]["plan_*"] = "deny"
        self.assertFalse(self.can("mcp:plan"), "its pattern takes plan_enter, which the role denies")
        for name, change in (("another rule of the human's", {"permission": {"docs_delete": "deny"}}),
                             ("one that asks", {"permission": {"docs_delete": "ask"}}),
                             ("one for a part", {"permission": {"docs_delete": {"*": "allow", "x": "deny"}}}),
                             ("a tool switched off", {"tools": {"docs_delete": False}}),
                             ("a rule of an agent", {"agent": {"x": {"permission": {"docs_delete": "deny"}}}}),
                             ("everything asks", {"permission": {"*": "ask"}})):
            with self.subTest(name):
                was = json.loads(json.dumps(self.config))
                self.config["permission"].update(change.get("permission", {}))
                self.config.update({k: v for k, v in change.items() if k != "permission"})
                self.assertFalse(self.can("mcp:docs"))
                self.config = was
        self.assertTrue(self.can("mcp:docs"), "control: without them it may")
        self.session["permission"] = [{"permission": "docs_delete", "pattern": "*", "action": "deny"}]
        self.assertFalse(self.can("mcp:docs"), "a rule of the session itself")
        self.session["permission"] = []
        self.mcp["docs_two"] = {"status": "disabled"}
        self.assertFalse(self.can("mcp:docs"), "a server whose tools could have the same names")
        self.assertEqual(self.patches, [])

    def test_a_late_add_is_not_told_with_it(self):
        self.put(A=self.row(more=self.oc))
        real = ap._held

        def held(lane, row, name):
            if len(self.get()["tools"]["adds"]) == 1:
                asks.add("A", "agents", "")
            return real(lane, row, name)
        with mock.patch.object(ap, "_held", held), mock.patch.object(ap, "_die", lambda p: None):
            ap.run("A")
        self.assertIn("Added: web.", self.to("A")[0])
        self.assertIn("Added: agents.", self.to("A")[1])
        self.assertIsNone(self.get()["toolsPending"])

    def test_not_seen_after_it_was_sent(self):
        """The server takes the rule and doesn't keep it: the lane has to be closed, and a deny comes too late."""
        self.put(A=self.row(more=self.oc))
        with mock.patch.object(ap, "_allowed", lambda *a: False), mock.patch.object(ap, "closeable", lambda *a: ("it is in a turn", None)):
            self.assertEqual(ap.run("A"), 1)
        self.assertEqual((self.get()["toolsPending"]["step"], len(self.patches)), ("waiting", 1))
        with self.assertRaisesRegex(asks.Refused, "can't be denied any more"):
            asks.deny("T7", "no")


class Lanes(Case):
    def test_a_lane_that_does_not_start_holds_nobody_up(self):
        self.starts, self.up["B"] = False, True
        self.put(A=self.row("telling"), B=self.row())
        with mock.patch.object(ap, "closeable", lambda *a: (None, True)):
            for _ in range(8):  # three tries, and the turn that tells it
                ap.tick()
                if self.spawned[-1] == "A":
                    ap.run("A")
        self.assertIn("B", self.spawned[:2])
        self.assertEqual(len(self.opened), 3)
        self.assertIsNone(self.get()["toolsPending"])
        for who in ("ROUTE", "DECIDE"):
            self.assertEqual(len(self.to(who)), 1)
            self.assertIn("NOT RUNNING", self.to(who)[0])
        self.assertEqual(len(self.to("A")), 1, "it waits in its inbox")

    def test_one_lane_s_trouble_is_not_the_others(self):
        broken = self.row("telling")
        broken["tools"] = "x"
        self.up.update(A=True, B=True)

        def closeable(lane, row, m):
            if lane == "A":
                raise subprocess.TimeoutExpired("all-facts", 60)
            return None, True
        self.put(A=self.row(), B=self.row(), C=broken)
        with mock.patch.object(ap, "closeable", closeable):
            ap.tick()
        self.assertEqual(self.spawned, ["B"])

    def test_retired_or_parked_for_the_night(self):
        for step in ("waiting", "closing", "opening", "back", "telling"):
            with self.subTest(step):
                self.put(A=self.row(step, status="done", closed=True, more={"retiredAt": "2026-01-02T00:00:00Z"}))
                self.assertEqual(ap.run("A"), 0)
                self.assertIsNone(self.get()["toolsPending"])
                self.assertEqual(self.states(), {"T7": "approved"})
                self.put(A=self.row(step, status="parked", closed=True, more={"nightParked": True}))
                self.assertEqual(ap.run("A"), 1)
                self.assertEqual(self.get()["toolsPending"]["step"], step)
                self.spawned.clear()
                ap.tick()
                self.assertEqual(self.spawned, [])
        self.assertEqual((self.opened, self.told), ([], []))
        self.put(A=self.row("telling", status="parked", closed=True))
        self.assertEqual((ap.run("A"), self.opened), (0, ["A"]), "control: a lane that is only down is opened")

    def test_an_add_during_a_start_that_fails(self):
        self.put(A=self.row("opening", status="parked"))
        real, calls = self.reopen, []

        def reopen(lane, fd, no_proof):
            calls.append(lane)
            if len(calls) == 1:
                asks.add("A", "agents", "for the second part")
                return False, "the window failed"
            return real(lane, fd, no_proof)
        with mock.patch.object(ap, "_reopen", reopen), mock.patch.object(ap, "closeable", lambda *a: ("it is in a turn", None)):
            ap.run("A")
        r = self.get()
        self.assertEqual(r["tools"]["adds"], ["agents"])
        self.assertEqual((r["toolsPending"]["step"], r["toolsPending"]["names"]), ("waiting", ["agents"]))
        self.assertIn("Not added: web for A (T7).", self.to("ROUTE")[0])
        self.assertNotIn("agents", self.to("ROUTE")[0])
        self.assertEqual(self.states(), {"T7": "open"})

    def test_a_lane_that_was_closed_and_is_down_is_opened_before_it_is_over(self):
        gone = dict(names=(), ids=(), adds=(), missing=["web"], missingIds=[], failed="its last start left it out")
        self.put(A=self.row("telling", closed=True, **gone))
        self.assertEqual((ap.run("A"), self.opened), (0, ["A"]))
        self.assertIn("It runs with the tools it had", self.to("ROUTE")[0])
        self.up.clear()
        self.starts = False
        self.put(A=self.row("back", closed=True, **gone))
        self.assertEqual(ap.run("A"), 3, "over, but it doesn't run: no success for fleet restore")
        self.assertIn("NOT RUNNING", self.to("ROUTE")[1])

    def test_a_parked_lane_is_not_said_to_run(self):
        r = self.row(names=("mcp:gone",), ids=(), adds=("mcp:gone",), status="parked")
        r["tools"]["out"] = ["mcp:gone"]
        self.put(A=r)
        self.assertEqual((ap.run("A"), self.opened), (0, []))
        self.assertIn("It isn't running", self.to("ROUTE")[0])
        self.assertNotIn("It runs", self.to("ROUTE")[0])

    def test_a_turn_that_begins_during_the_look(self):
        facts = [{"turn": "idle"}, {"turn": "open"}]
        self.put(A=self.row(now=True))
        with mock.patch.object(ap, "_facts", lambda lane: facts.pop(0)), \
                mock.patch.object(ap.mesh, "restart_idle", lambda *a, **k: (True, "")):
            row = self.get()
            self.assertEqual(ap.closeable("A", row, row["toolsPending"]), ("it is in a turn", None))
            facts[:] = [{"turn": "idle"}, {"turn": "idle"}]
            self.assertEqual(ap.closeable("A", row, row["toolsPending"]), (None, True))

    def test_only_claude_shows_a_background_command(self):
        for cli in ("codex", "opencode"):
            row = self.row(more={"cli": cli})
            with mock.patch.object(ap, "_facts", lambda lane: {"turn": "idle"}), \
                    mock.patch.object(ap.mesh, "restart_idle", lambda *a, **k: (True, "")):
                why, force = ap.closeable("A", row, row["toolsPending"])
            self.assertIn("--now", why)
            self.assertIsNone(force)


if __name__ == "__main__":
    unittest.main()
