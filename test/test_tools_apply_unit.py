"""Issue #1161: lib/fleet_tools_apply.py on real roster rows, with a stub OpenCode server. Its start, its look at a pane and
its messages are replaced; test_tools_apply.sh runs those with a real tmux. Here: a deny that comes in while the tool is being
given, what an allow may cover and whose rule it is, what a failure takes back, whose turn it is in the tick, a lane that was retired or parked for the night meanwhile, and an
add that comes in while a start fails."""
import contextlib
import http.server
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
from loopback_httpd import Server  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
import fleet_tools_apply as ap  # noqa: E402
import fleet_tools_ask as asks  # noqa: E402
import fleet_tools_watch as watch  # noqa: E402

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
        self.answer({"/config": s.config, "/mcp": s.mcp, "/session/ses_1": s.session, "/session/ses_1/message": getattr(s, "messages", [])}.get(self.path.split("?")[0], []))

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.case.command(self.path, body)
        self.answer({})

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
                                   {"id": i, "name": n, "state": "coming", "why": "w", "by": "A", "at": "2026-01-01T00:00:00Z"} for i, n in zip(ids, names)]}},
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


class CodexTurns(Case):
    """Issue #1175: Codex's goal begins the next turn by itself, also after `fleet-goal wait`. The rows are cut from a real
    session of Codex 0.177.4. SID's wait began at second 100."""
    SID = "01a2bc33-e3ef-72c0-a3fb-e40aa4868e56"
    GOAL = '<codex_internal_context source="goal">\nContinue working toward the active thread goal.'

    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.dir, "codex")
        p = mock.patch.dict(os.environ, {"CODEX_HOME": self.home})
        p.start()
        self.addCleanup(p.stop)
        self.kid = subprocess.Popen(["sleep", "300"])  # the lane's process: nothing runs under it
        self.addCleanup(self.kid.wait)
        self.addCleanup(self.kid.kill)
        self.row = {"cli": "codex", "session_id": self.SID, "pid": self.kid.pid, "at": self.at(0), "resumedAt": None}
        self.write(self.turn(10), self.end(99.5))

    def at(self, s):
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(1798453800 + s)) + ".%03dZ" % (s % 1 * 1000)

    def r(self, s, p, **more):
        return dict({"timestamp": self.at(s), "type": "event_msg" if p["type"].startswith("t") else "response_item", "payload": p}, **more)

    def turn(self, s, trigger="goal"):
        return self.r(s, {"type": "task_started", "turn_id": "t%s" % s, "turn_attribution": {"turn_id": "t%s" % s, "turn_trigger": trigger}})

    def end(self, s):
        return self.r(s, {"type": "task_complete"})

    def said(self, s, text=GOAL, client=False, by="harness"):
        return self.r(s, {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
                          "internal_chat_message_metadata_passthrough": {"content_item_metadata": [{"provenance": {"type": by, "hook": False}}]}},
                      metadata={"client_authored": client})

    def write(self, *rows, sid=SID, meta=None):
        d = os.path.join(self.home, "sessions", "2026", "12", "28")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "rollout-2026-12-28T02-30-47-%s.jsonl" % sid), "a") as f:
            for r in ([self.r(0, dict({"type": "meta"}, **meta))] if meta else []) + list(rows):
                f.write(json.dumps(r) + "\n")

    def own(self, *between):
        self.write(self.turn(101), self.said(101.1), *between)
        self.write(self.end(120), self.turn(120), self.said(120.1), self.end(140))

    def why(self):
        return ap.newer_turn(self.row, self.at(100))

    def test_its_goals_own_turns_are_nobodys(self):
        self.assertIsNone(self.why())
        self.own()
        self.assertIsNone(self.why())

    def test_a_message_in_between(self):
        self.own()
        self.write(self.turn(150, "user"), self.said(150.1, "go on with part 2", by="user"), self.end(160))
        self.assertIn("a new turn", self.why())

    def test_a_message_into_a_turn_of_its_own(self):
        self.own(self.said(110, "go on with part 2", by="user"))
        self.assertIn("a new turn", self.why())

    def test_the_goals_words_from_somebody_else(self):
        self.own(self.said(110, by="user"))
        self.assertIn("a new turn", self.why())

    def test_what_has_no_mark_counts(self):
        for bad in (self.r(130, {"type": "task_started", "turn_id": "x"}), self.turn(130, "schedule"),
                    self.r(130, {"type": "message", "role": "user", "content": [{"type": "input_text", "text": self.GOAL}]}),
                    self.said(130, client=True), self.said(130, client=None), self.said(130, by="unknown"),
                    self.r(130, {"type": "task_started", "turn_attribution": "goal"})):
            with self.subTest(bad=bad):
                shutil.rmtree(self.home)
                self.write(self.turn(10), self.end(99.5))
                self.own(bad)
                self.assertTrue(self.why())

    def test_a_turn_of_its_own_that_was_broken_off(self):
        self.own(self.r(110, {"type": "turn_aborted", "reason": "interrupted"}))
        self.assertIn("a new turn", self.why())

    def test_a_session_file_that_cant_be_read(self):
        self.own()
        f = os.path.join(self.home, "sessions", "2026", "12", "28", "rollout-2026-12-28T02-30-47-%s.jsonl" % self.SID)
        os.chmod(f, 0)
        if os.geteuid():
            self.assertIn("can't be read", self.why())
        os.unlink(f)
        self.assertIn("can't be found", self.why())

    def test_a_command_that_a_turn_of_its_own_left_running(self):
        self.own()
        self.row["pid"] = os.getpid()  # its child, self.kid, began long after the wait
        self.assertIn("command", self.why())
        self.row["pid"] = 2 ** 30
        self.assertIn("can't", self.why())

    def test_a_helper_that_still_runs(self):
        self.own()
        meta = {"id": "help-1", "session_id": self.SID, "parent_thread_id": self.SID}
        self.write(self.turn(125), sid="help-1", meta=meta)
        self.assertIn("helper", self.why())
        self.write(self.end(139), sid="help-1")
        self.assertIsNone(self.why())
        self.write(self.turn(125), sid="other", meta={"id": "other", "session_id": "somebody-else"})
        self.assertIsNone(self.why())

    def test_a_turn_of_its_own_that_begins_right_before_the_close(self):
        self.own()
        looks = [{"turn": "idle"}, {"turn": "open"}]
        with mock.patch.object(ap, "_facts", lambda lane: looks.pop(0)), mock.patch.object(ap.mesh, "restart_idle", lambda *a, **k: (True, None)), \
                mock.patch.object(ap, "agreed", lambda lane, row, m, f, up=True: self.why()):
            self.assertEqual(("it is in a turn", None), ap.closeable("m1", self.row, {"names": ["web"]}))
        self.assertEqual([], looks)


class Served(Case):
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


class OpenCode(Served):
    def can(self, *names):
        row = self.row(more=self.oc)
        return ap.live_can(row, list(names), asks.Box("A", row, list(names)))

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
        r = self.row(names=("web", "mcp:docs"), ids=("T7", "T8"), adds=("web", "mcp:docs"))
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
        self.assertIn("Added: mcp:docs.", self.to("A")[1])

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

    def test_the_human_s_own_rule_for_the_same_tool(self):
        """OpenCode shows the kit's rules and the human's as one, so the files say whose it is."""
        proj, launched = os.path.join(self.dir, "opencode.json"), os.path.join(os.environ["FLEET_STATE"], "launch", "A.launch.json")
        agent = os.path.join(self.dir, ".opencode", "agent", "x.md")
        for d in (launched, agent):
            os.makedirs(os.path.dirname(d))
        for name, path, text in (("a deny", proj, '{"permission": {"webfetch": "deny"}}'), ("one that asks", proj, '{"permission": {"web*": "ask"}}'),
                                 ("switched off", proj, '{"tools": {"webfetch": false}}'),
                                 ("an agent's", proj, '{"agent": {"build": {"tools": {"webfetch": false}}}}'),
                                 ("an agent file's", agent, "---\ndescription: x\npermission:\n  webfetch: deny\n---\nhi\n"),
                                 ("given with --env", launched, json.dumps({"env": {"OPENCODE_CONFIG_CONTENT": '{"permission": {"webfetch": "deny"}}'}})),
                                 ("rules in the environment", launched, json.dumps({"env": {"OPENCODE_PERMISSION": '{"webfetch": "deny"}'}}))):
            with self.subTest(name):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                self.assertFalse(self.can("web"))
                os.remove(path)
        with open(proj, "w", encoding="utf-8") as f:
            f.write('{"permission": {"bash": "ask"}}')
        self.assertTrue(self.can("web"), "control: a rule for something else")
        self.config["tools"] = {"webfetch": False}
        self.assertFalse(self.can("web"), "a switch in the server's config is never the kit's")

    def test_agents_brings_web_in_the_running_session_too(self):
        for asked in (True, False):
            with self.subTest(asked):
                self.patches.clear()
                self.told.clear()
                self.session["permission"] = []
                r = self.row(names=("agents",), ids=("T7",), adds=(), more=self.oc)
                r["tools"]["out"], r["toolsPending"] = ["agents", "web"], None
                r["tools"]["asks"][0].update(name="web", state="open")
                if not asked:
                    r["tools"]["asks"] = []
                self.config["permission"] = {p: "deny" for p in ["task"] + WEB}
                self.put(A=r)
                asks.add("A", "agents", "")
                ap.run("A")
                self.assertEqual(sorted(x["permission"] for x in self.patches[0]["permission"]), sorted(["task"] + WEB))
                self.assertEqual((self.get()["tools"]["out"], self.states()), ([], {"T7": "approved"} if asked else {}))
                self.assertIsNone(ap._held("A", self.get(), "web"))

    def test_a_block_that_came_after_a_kill_wins(self):
        self.put(A=self.row(names=("mcp:docs",), adds=("mcp:docs",), more=self.oc))
        r = self.get()
        r["tools"]["out"] = ["mcp:docs", "agents"]
        self.put(A=r)
        with open(os.path.join(self.dir, "opencode.json"), "w", encoding="utf-8") as f:
            f.write('{"mcp": {"docs": {"type": "local", "command": ["x"]}}}')

        def die(at):
            if at == "live":
                raise Killed()
        with mock.patch.object(ap, "_die", die), self.assertRaises(Killed):
            ap.run("A")
        self.assertEqual(self.get()["toolsPending"]["step"], "live", "control: it could be given until then")
        with open(os.environ["FLEET_ROLES_FILE"], "w", encoding="utf-8") as f:
            f.write('[mcp_deny]\nworker = ["docs"]\n')
        ap.run("A")
        self.assertEqual((self.patches, self.to("A"), self.states()), ([], [], {"T7": "open"}))
        self.assertIn("Not added: mcp:docs", self.to("ROUTE")[0])

    def test_a_name_that_was_not_sent_can_be_denied(self):
        self.put(A=self.row(more=self.oc))
        busy = mock.patch.object(ap, "closeable", lambda *a: ("it is in a turn", None))
        with mock.patch.object(ap, "_allowed", lambda *a: False), busy:
            ap.run("A")
        r = self.get()
        r["tools"]["asks"].append({"id": "T8", "name": "agents", "state": "open", "why": "w", "by": "A"})
        self.put(A=r)
        asks.add("A", "agents", "")
        self.assertEqual(asks.deny("T8", "no"), 0)
        self.assertEqual((self.states(), self.get()["toolsPending"]["names"]), ({"T7": "coming", "T8": "denied"}, ["web"]))

    def test_a_parked_lane_that_waits_for_its_ask(self):
        """Its own server is down, so nobody can ask that for its turns."""
        self.up.clear()
        goal, state = os.path.join(self.dir, "g.json"), os.environ["FLEET_STATE"]
        with open(goal, "w", encoding="utf-8") as f:
            json.dump({"openCalls": [{"id": "c1", "status": "open", "question": "tools T7"}]}, f)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        for hold, opened in (("ROUTE", ["A"]), (None, [])):
            with self.subTest(hold):
                self.opened.clear()
                os.makedirs(os.path.join(state, "goal-wait"), exist_ok=True)
                with open(os.path.join(state, "goal-wait", "A.json"), "w", encoding="utf-8") as f:
                    json.dump({"goal": goal, "goalMtime": os.path.getmtime(goal), "holds": {"c1": hold} if hold else {},
                               "at": "2026-01-02T00:00:00Z"}, f)
                if not hold:
                    os.remove(f.name)
                self.up.clear()
                self.put(A=self.row(status="parked", more=dict(self.oc, port=port, goalFile=goal)))
                ap.run("A")
                self.assertEqual(self.opened, opened)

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
        self.put(A=self.row("telling", seen=["2026-01-01T00:00:00Z", None]), B=self.row())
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

    def test_a_restart_of_the_tmux_server_uses_up_no_try(self):
        lock = os.path.join(os.environ["FLEET_STATE"], "locks", "tmux-restart")
        os.makedirs(lock)
        for step in ("waiting", "closing", "opening", "back", "telling"):
            with self.subTest(step):
                self.put(A=self.row(step, status="parked", closed=True))
                self.assertEqual(ap.run("A"), 1)
                m = self.get()["toolsPending"]
                self.assertEqual((m["step"], m["tries"], self.opened, self.told), (step, 0, [], []))
        shutil.rmtree(lock)
        self.assertEqual((ap.run("A"), self.opened), (0, ["A"]), "control: it goes on once that is over")

    def test_a_retired_lane_s_ask_is_over_too(self):
        self.put(A=self.row("telling", names=(), ids=(), adds=("web",), status="done", more={"retiredAt": "2026-01-02T00:00:00Z"},
                            more_=["web"], moreIds=["T7"]))
        r = self.get()
        r["toolsPending"]["more"] = r["toolsPending"].pop("more_")
        r["tools"]["asks"] = [{"id": "T7", "name": "web", "state": "coming", "why": "w", "by": "A"}]
        self.put(A=r)
        ap.run("A")
        self.assertEqual((self.states(), self.get()["toolsPending"]), ({"T7": "approved"}, None))

    def test_a_lane_opened_again_after_it_was_retired_gets_its_tool(self):
        self.put(A=self.row("telling", more={"retiredAt": "2026-01-02T00:00:00Z"}))
        self.up["A"] = True
        with mock.patch.object(ap, "_script", lambda lane: ""):
            r = self.get()
            r["tools"]["out"] = ["agents"]
            self.put(A=r)
            ap.run("A")
        self.assertIn("Added: web.", self.to("A")[0])

    def wider(self, cli="claude"):
        """T1 asked for agents, T2 for web, and agents brings web."""
        r = self.row(names=("agents", "web"), ids=("T1", "T2"), adds=(), more={"cli": cli})
        r["toolsPending"] = None
        for a in r["tools"]["asks"]:
            a["state"] = "open"
        self.up["A"] = True
        self.put(A=r)

    def test_a_deny_of_the_wider_name_leaves_what_it_answered(self):
        self.wider()
        asks.add("A", "agents", "")
        self.assertEqual((self.states(), self.get()["tools"]["adds"], self.get()["toolsPending"]["names"]),
                         ({"T1": "coming", "T2": "coming"}, ["agents", "web"], ["agents", "web"]))
        asks.deny("T1", "no")
        m = self.get()["toolsPending"]
        self.assertEqual((self.states(), self.get()["tools"]["adds"], m["names"], m["ids"]), ({"T1": "denied", "T2": "coming"}, ["web"], ["web"], ["T2"]))
        asks.deny("T2", "no")
        self.assertEqual((self.states(), self.get()["toolsPending"]), ({"T1": "denied", "T2": "denied"}, None))

    def test_what_a_wider_name_brings_cannot_be_denied_alone(self):
        self.wider()
        asks.add("A", "agents", "")
        before = self.get()
        with self.assertRaisesRegex(asks.Refused, "part of agents"):
            asks.deny("T2", "no")
        self.assertEqual(self.get(), before)

    def test_all_on_a_lane_without_an_answer_goes_by_its_tools(self):
        tools = ["tool:Workflow", "tool:ScheduleWakeup"]
        for given in ("all", tools[1] + ",all"):
            for denied in (["T1"], ["T1", "T3"]):
                with self.subTest(given=given, denied=denied):
                    r = self.row(adds=(), ids=("T1", "T2", "T3"), names=(tools[0], "all", tools[1]))
                    r["blockedTools"], r["toolsPending"] = ",".join(t[5:] for t in tools), None
                    r["tools"].update(answer=asks.launch.UNANSWERED, out=list(tools))
                    for a in r["tools"]["asks"]:
                        a["state"] = "open"
                    self.put(A=r)
                    asks.add("A", given, "")
                    self.assertEqual((set(self.get()["toolsPending"]["names"]), set(self.states().values())), (set(tools), {"coming"}))
                    for i in denied:
                        asks.deny(i, "no")
                    r = self.get()
                    self.assertEqual((r["toolsPending"] or {}).get("names"), None if len(denied) == 2 else [tools[1]])
                    self.assertEqual((self.states()["T2"], r["tools"]["adds"]), ("open", tools[1:] if len(denied) == 1 else []))

    def test_a_name_that_went_back_can_be_added_again_beside_the_wider_one(self):
        for given in ("web", "tool:Workflow"):
            with self.subTest(given):
                r = self.row(names=("web",), ids=("T2",), adds=("agents",))
                r["tools"]["out"], r["toolsPending"] = ["web", "tool:Workflow"], None
                r["tools"]["asks"][0]["state"] = "open"
                self.put(A=r)
                asks.add("A", given, "")
                self.assertEqual(self.get()["toolsPending"]["names"], [given])
                self.assertEqual(self.states(), {"T2": "coming" if given == "web" else "open"}, "no yes without the tool")

    def test_a_damaged_record_is_mended_by_the_same_yes(self):
        """The reminder of such an add tells ROUTE to say it again, so that has to mend it."""
        lost = {"none": None, "no ids": {"ids": None}, "no names": {"names": None}, "no step": {"step": None},
                "no such step": {"step": "bogus"}, "a string": {"names": "web"}, "no word": {"names": [{}]},
                "--now said before": {"ids": None, "now": True, "nowFor": ["web"], "yes": {"web": ["web"]}}}
        part = {"more is a string": {"more": "web"}, "yes is a string": {"yes": "x"}, "yes holds one": {"yes": {"web": "web"}},
                "nowFor is a string": {"nowFor": "x"}, "no tries": {"tries": None}}
        for what, change in dict(lost, **part).items():
            with self.subTest(what):
                r = self.row()
                r["toolsPending"] = change and dict(r["toolsPending"], **change)
                self.up["A"] = True
                self.put(A=r)
                try:
                    asks.add("A", "web", "", now=True)
                    m = self.get()["toolsPending"]
                except asks.Nothing:  # all of it can be read from the rest of the row, --now too
                    self.assertEqual(what, "--now said before")
                    m = ap._mark(self.get())
                self.assertEqual((m["step"], m["names"], m["ids"], m["now"], m["tries"]), ("waiting", ["web"], ["T7"], True, 0))
                self.assertEqual((self.states(), m == ap._mark(self.get())), ({"T7": "coming"}, True))

    def test_the_run_reads_a_damaged_part_from_the_rest_of_the_row(self):
        """Closed for its add, the lane comes back with it, also after a no to another ask in between."""
        for step in ("closing", "opening", "back", "telling"):
            for key in ("names", "ids", "more", "moreIds"):
                for bad in (None, 5, "x", [5], [{}], {"web": 5}):
                    for deny in (False, True):
                        with self.subTest([step, key, bad, deny]):
                            self.up["A"], self.opened[:] = False, []
                            later = {"names": [], "ids": [], "more": ["web"], "moreIds": ["T7"]} if step in ("back", "telling") else {}
                            r = self.row(step=step, closed=True, snap=["web"])
                            r["toolsPending"].update(later)
                            r["tools"]["asks"].append({"id": "T8", "name": "skills", "state": "open", "why": "w", "by": "A"})
                            r["toolsPending"][key] = bad
                            self.put(A=r)
                            if deny:
                                asks.deny("T8", "no")

                            def reopen(lane, fd, no_proof):
                                now = self.get()
                                now["resumedAt"], now["tools"]["out"] = "2026-02-01T00:00:0%dZ" % len(self.opened), ["agents", "skills"]
                                self.put(A=now)
                                return self.reopen(lane, fd, no_proof)
                            with mock.patch.object(ap, "_script", lambda lane: ""), mock.patch.object(ap, "_reopen", reopen), \
                                    mock.patch.object(ap, "_wanted", lambda *a: True):
                                ap.run("A")
                            self.assertEqual((self.up["A"], self.states(), self.get()["toolsPending"]),
                                             (True, {"T7": "approved", "T8": "denied" if deny else "open"}, None))

    def test_a_lane_closed_for_its_add_comes_back_with_a_part_of_the_record_damaged(self):
        for change in ({"more": "web"}, {"moreIds": 5}, {"yes": "x"}, {"nowFor": "x"}, {"tries": None}):
            with self.subTest(change):
                self.up["A"], self.opened[:] = False, []
                r = self.row(step="opening", closed=True, snap=["web"])
                r["toolsPending"].update(change)
                self.put(A=r)

                def reopen(lane, fd, no_proof):  # a real one writes its start and what it left out
                    now = self.get()
                    now["resumedAt"], now["tools"]["out"] = "2026-02-01T00:00:00Z", ["agents"]
                    self.put(A=now)
                    return self.reopen(lane, fd, no_proof)
                with mock.patch.object(ap, "_script", lambda lane: ""), mock.patch.object(ap, "_reopen", reopen):
                    ap.run("A")
                self.assertEqual((self.opened, self.states(), self.get()["toolsPending"]), (["A"], {"T7": "approved"}, None))

    def test_an_add_whose_record_is_lost_is_over_once_its_tool_is_there(self):
        for change in (None, {"names": None, "step": "waiting"}):
            with self.subTest(change):
                r = self.row()
                r["tools"]["out"], r["toolsPending"] = ["agents"], change and dict(r["toolsPending"], **change)
                self.up["A"], self.told[:] = True, []
                self.put(A=r)
                asks.add("A", "web", "", now=True)
                self.assertEqual((self.states(), self.get()["toolsPending"]), ({"T7": "approved"}, None))
                self.assertIn("T7", self.to("A")[0])
                with self.assertRaisesRegex(asks.Nothing, "didn't leave out web"):
                    asks.add("A", "web", "", now=True)

    def test_a_yes_to_one_of_two_asks_of_a_lost_record_brings_both(self):
        r = self.row(names=("web", "agents"), ids=("T1", "T2"), adds=("web", "agents"))
        r["toolsPending"] = None
        self.up["A"] = True
        self.put(A=r)
        asks.add("A", "web", "", now=True)
        m = self.get()["toolsPending"]
        self.assertEqual((sorted(m["names"]), sorted(m["ids"])), (["agents", "web"], ["T1", "T2"]))
        self.assertEqual(self.states(), {"T1": "coming", "T2": "coming"})

    def test_a_lost_ask_whose_tool_is_there_is_told_by_its_own_name(self):
        for out in (["agents"], []):  # agents, which this yes is for, waits; or is there too, by an earlier add
            with self.subTest(out):
                r = self.row(adds=("web",) if out else ("web", "agents"))
                r["tools"]["out"], r["toolsPending"], self.told[:] = out, None, []
                self.up["A"] = True
                self.put(A=r)
                asks.add("A", "agents", "")
                self.assertEqual(self.states(), {"T7": "approved"})
                said = [t for t in self.to("A") if "T7" in t]
                self.assertEqual(len(said), 1)
                self.assertIn("web", said[0])
                self.assertNotIn("agents", said[0])
                m = self.get()["toolsPending"]
                self.assertEqual(m and (m["names"], m["ids"]), (["agents"], []) if "agents" in out else None)

    def test_a_lost_ask_whose_tool_is_still_left_out_is_open_again(self):
        self.unanswered("all", "tool:Workflow")
        asks.add("A", "all,tool:Workflow", "")
        r = self.get()
        r["toolsPending"] = None
        self.put(A=r)
        asks.deny("T2", "no")
        self.told[:] = []
        asks.add("A", "tool:ScheduleWakeup", "")
        self.assertEqual(self.states(), {"T1": "open", "T2": "denied"})
        self.assertEqual(self.told, [])
        r = self.row(names=("web",), ids=("T2",), adds=())  # its add was taken back, and its id was lost
        r["tools"]["out"], r["toolsPending"] = ["web", "skills"], None
        self.put(A=r)
        asks.add("A", "skills", "")
        self.assertEqual((self.states(), self.get()["toolsPending"]["ids"], self.told), ({"T2": "open"}, [], []))

    def test_a_lost_ask_is_over_on_a_cli_that_starts_with_everything(self):
        r = self.row(more={"cli": "kiro"})
        r["tools"].update(out=[])
        r["toolsPending"] = None
        self.up["A"] = True
        self.put(A=r)
        asks.add("A", "web", "")
        self.assertEqual(self.states(), {"T7": "approved"})
        self.assertIn("T7", self.to("A")[0])
        with self.assertRaises(asks.Nothing):
            asks.add("A", "web", "")

    def test_a_lost_ask_of_a_lane_that_has_not_started_here_is_not_over(self):
        for adds, state in ((["web"], "coming"), ([], "open")):
            with self.subTest(adds):
                r = self.row(adds=adds)
                r["tools"]["out"], r["toolsPending"], self.told[:] = None, None, []
                self.put(A=r)
                asks.add("A", "skills", "")
                self.assertEqual((self.states(), self.told, self.get()["tools"]["out"]), ({"T7": state}, [], None))

    def test_a_yes_said_while_the_last_add_is_told_keeps_its_own_words(self):
        """At `back` and `telling` a record holds a yes only for what comes with the next reopen: it isn't damaged."""
        for step in ("back", "telling"):
            with self.subTest(step):
                self.unanswered("all")
                asks.add("A", "tool:Workflow", "")
                r = self.get()
                r["tools"]["out"] = ["tool:ScheduleWakeup"]
                r["toolsPending"].update(step=step, snap=["tool:Workflow"])
                self.put(A=r)
                asks.add("A", "tool:ScheduleWakeup", "", now=True)
                m = self.get()["toolsPending"]
                self.assertEqual((m["yes"], m["nowFor"]), ({"tool:ScheduleWakeup": ["tool:ScheduleWakeup"]}, ["tool:ScheduleWakeup"]))
                self.assertEqual({k: ap._mark(self.get())[k] for k in m}, m)

    def test_an_add_says_so_when_the_lane_could_not_be_told_of_its_lost_ask(self):
        r = self.row()
        r["tools"]["out"], r["toolsPending"] = ["agents"], None
        self.up["A"] = True
        self.put(A=r)
        with mock.patch.object(asks, "_deliver", lambda f, to, text: (False, "no")):
            self.assertEqual(asks.add("A", "agents", ""), 1)

    def test_a_yes_to_all_can_be_taken_back_when_its_record_is_damaged(self):
        for change in (None, {"ids": None}, {"yes": "x"}, {"yes": None}, {"yes": {}}):
            for own in (False, True):
                with self.subTest((change, own)):
                    tools = self.unanswered("all", *["tool:Workflow"] * own)
                    asks.add("A", "all,tool:Workflow" if own else "all", "")
                    r = self.get()
                    r["toolsPending"] = change and dict(r["toolsPending"], **change)
                    self.put(A=r)
                    asks.deny("T1", "no")
                    r = self.get()
                    self.assertEqual((self.states()["T1"], r["tools"]["adds"]), ("denied", tools[:1] if own else []))
                    if change and "yes" in change:
                        self.assertEqual(r["toolsPending"] and r["toolsPending"]["names"], tools[:1] if own else None)

    def unanswered(self, *names):
        tools = ["tool:Workflow", "tool:ScheduleWakeup"]
        r = self.row(adds=(), names=names, ids=["T%d" % (i + 1) for i in range(len(names))])
        r["blockedTools"], r["toolsPending"] = ",".join(t[5:] for t in tools), None
        r["tools"].update(answer=asks.launch.UNANSWERED, out=list(tools))
        for a in r["tools"]["asks"]:
            a["state"] = "open"
        self.up["A"] = True
        self.put(A=r)
        return tools

    def test_all_is_open_again_when_a_later_start_lost_one_of_its_tools(self):
        tools = self.unanswered("all")
        asks.add("A", "all", "")
        r = self.get()
        r["tools"]["out"], r["resumedAt"] = tools[:1], "2026-02-01T00:00:00Z"
        r["tools"]["asks"][0]["state"] = "approved"
        r["toolsPending"].update(step="telling", seen=["2026-01-01T00:00:00Z", None], snap=tools)
        self.put(A=r)
        with mock.patch.object(ap, "_script", lambda lane: ""):
            ap.run("A")
        self.assertEqual((self.states(), self.get()["tools"]["adds"]), ({"T1": "open"}, tools[1:]))
        self.assertNotIn("T1", self.to("A")[0])
        self.assertIn("(T1)", self.to("ROUTE")[0])

    def test_a_yes_to_all_can_be_taken_back_without_an_answer(self):
        tools = self.unanswered("all")
        asks.add("A", "all", "")
        asks.deny("T1", "no")
        r = self.get()
        self.assertEqual((self.states(), r["tools"]["adds"], r["keepTools"], r["toolsPending"]), ({"T1": "denied"}, [], "", None))
        for first in (True, False):  # what ROUTE named itself stays
            with self.subTest(first):
                self.unanswered("all")
                for given in (tools[0], "all") if first else ("all", tools[0]):
                    asks.add("A", given, "")
                asks.deny("T1", "no")
                self.assertEqual(self.get()["tools"]["adds"], tools[:1])
        self.unanswered("all", tools[0])  # so does one with an ask of its own
        asks.add("A", "all", "")
        asks.deny("T1", "no")
        r = self.get()
        self.assertEqual((self.states(), r["tools"]["adds"], r["toolsPending"]["names"]), ({"T1": "denied", "T2": "coming"}, tools[:1], tools[:1]))
        r["toolsPending"]["step"] = "opening"
        self.put(A=r)
        with self.assertRaisesRegex(asks.Refused, "can't be denied any more"):
            asks.deny("T2", "no")

    def test_now_for_the_wider_name_is_not_said_for_what_it_brings(self):
        self.wider()
        asks.add("A", "agents", "", True)
        self.assertTrue(self.get()["toolsPending"]["now"])
        asks.deny("T1", "no")
        self.assertEqual((self.get()["toolsPending"]["names"], self.get()["toolsPending"]["now"]), (["web"], False))

    def test_denied_one_by_one_leaves_nothing_on_its_way(self):
        for order in (("T1", "T2"), ("T2", "T1")):
            with self.subTest(order):
                self.unanswered("all", "tool:Workflow")
                asks.add("A", "all", "")
                for i in order:
                    asks.deny(i, "no")
                r = self.get()
                self.assertEqual((r["tools"]["adds"], r["keepTools"], r["toolsPending"]), ([], "", None))
        self.unanswered("all", "tool:Workflow")
        asks.add("A", "all", "")
        asks.deny("T2", "no")
        r = self.get()
        self.assertEqual((self.states()["T1"], r["toolsPending"]["names"]), ("open", ["tool:ScheduleWakeup"]))
        r["toolsPending"]["step"] = "opening"  # too late for the rest
        self.put(A=r)
        with self.assertRaisesRegex(asks.Refused, "can't be denied any more"):
            asks.deny("T1", "no")

    def test_now_goes_with_the_yes_it_was_said_with(self):
        for given, denied, now in (("all", "T1", False), ("all", "T2", True), ("all,tool:Workflow", "T1", True)):
            with self.subTest(given=given, denied=denied):
                self.unanswered("all", "tool:Workflow")
                asks.add("A", given, "", True)
                self.assertTrue(self.get()["toolsPending"]["now"])
                asks.deny(denied, "no")
                self.assertEqual(self.get()["toolsPending"]["now"], now)

    def test_now_is_not_handed_to_what_waits_for_the_next_reopen(self):
        r = self.row("telling", names=("web",), ids=(), adds=("web", "agents"))
        r["tools"]["out"] = ["agents"]
        r["toolsPending"].update(more=["agents"], moreIds=[], nowFor=["web"], now=True, seen=ap._start_of(r))
        self.up["A"] = True
        self.put(A=r)
        ap._tell("A")
        m = self.get()["toolsPending"]
        self.assertEqual((m["names"], m["now"], m["nowFor"]), (["agents"], False, []))

    def test_now_ends_with_the_reopen_it_was_said_for(self):
        for step, mark in (("telling", {}), ("back", dict(tries=1))):
            with self.subTest(step):
                self.put(A=self.row("opening", names=("web",), ids=("T7",), adds=("web",), nowFor=["web"], now=True, snap=["web"],
                                    start=["2025-01-01T00:00:00Z", None], **mark))
                self.up["A"] = True
                box = asks.Box("A", self.get(), ["web"])
                with mock.patch.object(ap, "_script", lambda lane: ""):
                    ap._look("A", box) if step == "telling" else ap._give_back("A", box, "x", "back", ["web"])
                self.assertEqual((self.get()["toolsPending"]["missing"], self.states()), (["web"], {"T7": "open"}))
                asks.add("A", "web", "")
                m = self.get()["toolsPending"]
                self.assertEqual((m["step"], m["more"], m["nowFor"], m["now"]), (step, ["web"], [], False))

    def test_a_pause_that_begins_during_the_look_holds_the_close(self):
        r, on = self.row(), []
        self.up["A"] = True
        self.put(A=r)

        def facts(lane):
            on.append(1)
            return {"turn": "idle"}
        with mock.patch.object(ap, "_facts", facts), mock.patch.object(ap.mesh, "restart_idle", lambda *a, **k: (True, "")), \
                mock.patch.object(ap.fleet_pause, "on", lambda: bool(on)):
            self.assertEqual(ap.closeable("A", r, r["toolsPending"]), ("the fleet is paused", None))

    def test_now_counts_for_a_name_that_went_back_while_all_stayed(self):
        for now in (True, False):
            for step in ("waiting", "telling"):
                with self.subTest(now=now, step=step):
                    r = self.row(step, names=("agents",), ids=(), adds=("all", "agents"))
                    r["tools"].update(out=["web"] + ["agents"] * (step == "waiting"),
                                      asks=[{"id": "T1", "name": "web", "state": "open", "why": "w", "by": "A"}])
                    self.put(A=r)
                    asks.add("A", "all", "", now)
                    m = self.get()["toolsPending"]
                    self.assertIn("web", m["names"] + (m.get("more") or []))
                    said = (["agents"] if step == "waiting" else []) + ["web"]  # both are on their way, and `all` brings both
                    self.assertEqual((self.states(), m["now"], m["nowFor"]), ({"T1": "coming"}, now, said if now else []))

    def test_now_said_with_a_standing_all_counts_for_what_is_on_its_way(self):
        for step in ("waiting", "telling"):
            with self.subTest(step):
                r = self.row(step, names=("web",), ids=("T1",), adds=("all", "web"))
                if step == "telling":
                    r["toolsPending"].update(names=["agents"], ids=[], more=["web"], moreIds=["T1"])
                r["tools"]["out"] = ["web"]
                self.put(A=r)
                asks.add("A", "all", "", True)
                m = self.get()["toolsPending"]
                self.assertEqual((m["now"], m["nowFor"], self.states()), (True, ["web"], {"T1": "coming"}))
                with self.assertRaises(asks.Nothing):
                    asks.add("A", "all", "", True)

    def test_a_second_yes_outlasts_the_look_at_a_start_that_lost_the_tool(self):
        r = self.row("telling", names=("web",), ids=("T1",), adds=("web",), nowFor=["web"], now=True)
        r["toolsPending"].update(more=["web"], moreIds=[], seen=["2025-01-01T00:00:00Z", None])
        r["tools"]["out"] = ["web"]
        r["tools"]["asks"][0]["state"] = "approved"
        self.up["A"] = True
        self.put(A=r)
        ap._look_again("A", asks.Box("A", self.get(), ["web"]))
        t, m = self.get()["tools"], self.get()["toolsPending"]
        self.assertEqual((t["adds"], self.states(), m["names"], m["ids"]), (["web"], {"T1": "coming"}, [], []))
        self.assertEqual((m["more"], m["moreIds"], m["now"], m.get("missing") or []), (["web"], ["T1"], True, []))

    def test_a_command_that_begins_during_the_look_holds_the_close(self):
        r, looks = self.row(), []
        self.put(A=r)

        def facts(lane):
            looks.append(1)
            return {"turn": "idle", "shell": len(looks) > 1}
        with mock.patch.object(ap, "_facts", facts), mock.patch.object(ap.mesh, "restart_idle", lambda *a, **k: (True, "")), \
                mock.patch.object(ap.subprocess, "run", lambda *a, **k: mock.Mock(stdout="")):
            self.assertEqual(ap.closeable("A", r, r["toolsPending"]), ("it isn't on a wait, and it has a background command running", None))

    def test_a_start_on_the_way_back_leaves_out_what_came_meanwhile(self):
        import types
        for step, given in (("back", ["agents"]), ("telling", ["agents"]), ("waiting", ["agents", "web"]), ("opening", ["agents", "web"])):
            for ans in (["base"], asks.launch.UNANSWERED):
                with self.subTest(step=step, answer=ans):
                    r = self.row(step, names=(), ids=(), adds=("agents", "web"))
                    r["tools"]["answer"] = ans
                    r["toolsPending"]["more"] = ["web"]
                    self.put(A=r)
                    o = types.SimpleNamespace(name="A", mode="resume", arg="ses_1", role="worker", cli="claude", tools=None)
                    self.assertEqual(asks.launch.read_answer(o)["record"]["adds"], given)
                    self.assertEqual(self.get()["tools"]["adds"], ["agents", "web"])

    def test_a_wider_name_added_since_brings_the_ask_of_what_was_lost(self):
        for wide in ("agents", "all"):
            for now in (True, False):
                with self.subTest(wide=wide, now=now):
                    r = self.again(["web", "agents"], ("web",), ("T7",), ("web",))
                    r["tools"]["asks"][0]["state"] = "approved"
                    self.put(A=r)
                    asks.add("A", wide, "", now)
                    ap._look_again("A", asks.Box("A", self.get(), ["web"]))
                    m = self.get()["toolsPending"]
                    self.assertEqual((self.states(), sorted(m["more"]), m["moreIds"], m["missing"], m["now"]),
                                     ({"T7": "coming"}, sorted([wide, "web"]), ["T7"], [], now))

    def test_now_said_with_a_standing_all_beside_a_new_name_counts_for_both(self):
        r = self.row(names=("web",), ids=("T1",), adds=("all", "web"))
        r["tools"]["out"] = ["web", "tool:Artifact"]
        r["tools"]["asks"].append({"id": "T2", "name": "tool:Artifact", "state": "open", "why": "w", "by": "A"})
        self.put(A=r)
        asks.add("A", "all,tool:Artifact", "", True)
        with self.assertRaises(asks.Nothing):
            asks.add("A", "all,tool:Artifact", "", True)
        asks.deny("T2", "no")
        m = self.get()["toolsPending"]
        self.assertEqual((m["names"], m["now"], m["nowFor"]), (["web"], True, ["web"]))

    def test_a_plain_yes_for_what_was_lost_since_is_for_the_next_reopen(self):
        r = self.again(["web", "agents"], ("web",), ("T7",), ("web",))
        r["tools"]["asks"][0]["state"] = "approved"
        self.put(A=r)
        asks.add("A", "web", "")
        ap._look_again("A", asks.Box("A", self.get(), ["web"]))
        m = self.get()["toolsPending"]
        self.assertEqual((self.states(), m["more"], m["moreIds"], m["missing"], m["now"]), ({"T7": "coming"}, ["web"], ["T7"], [], False))
        with self.assertRaises(asks.Nothing):  # it's in line already
            asks.add("A", "web", "")

    def test_a_name_is_not_judged_by_a_start_before_its_yes(self):
        """A run is killed once it has begun, another start comes, and ROUTE adds a name after that start."""
        for status, step in (("live", "closing"), ("parked", "opening")):
            with self.subTest(step):
                self.told.clear()
                self.up["A"] = status == "live"
                r = self.row(status=status)
                r["tools"]["out"] = ["web", "agents"]
                self.put(A=r)
                ap._begin("A", step, self.get())
                r = self.get()
                r["status"], r["resumedAt"], self.up["A"], r["tools"]["out"] = "live", "2026-02-01T00:00:00Z", True, ["agents"]
                self.put(A=r)
                asks.add("A", "agents", "")
                with mock.patch.object(ap, "_script", lambda lane: ""), mock.patch.object(ap, "closeable", lambda *a: ("it is in a turn", False)):
                    ap.run("A")
                self.assertEqual((self.states(), self.to("ROUTE")), ({"T7": "approved"}, []))
                self.assertIn("Added: web.", self.to("A")[0])
                m = self.get()["toolsPending"]
                self.assertEqual((m["step"], m["names"], self.get()["tools"]["adds"]), ("waiting", ["agents"], ["web", "agents"]))

    def test_a_lane_that_is_down_is_not_told_added_for_what_its_last_start_left_out(self):
        for cli, again in (("claude", False), ("opencode", False), ("claude", True)):
            with self.subTest(cli=cli, again=again):
                self.told.clear()
                r = self.again(["web", "agents"], ("web",), ("T7",), ("web",))
                self.up["A"] = self.starts = False
                r.update(cli=cli, status="parked")
                r["tools"]["asks"][0]["state"] = "approved"
                r["toolsPending"]["closed"] = True
                self.put(A=r)
                if again:
                    asks.add("A", "web", "")
                with mock.patch.object(ap, "_script", lambda lane: ""), mock.patch.object(ap, "_wanted", lambda *a: False):
                    for _ in range(5):
                        ap.run("A")
                self.assertNotIn("has web now", str(self.told))
                self.assertNotIn("Added: ", str(self.to("A")))
                self.assertEqual(len(self.to("A")), 0 if again else 1)
                self.assertEqual(self.states(), {"T7": "coming" if again else "open"})
                for desk in ("ROUTE", "DECIDE"):
                    self.assertEqual(len(self.to(desk)), 1, self.told)
                    self.assertIn("NOT RUNNING", self.to(desk)[0])
                    self.assertEqual("Not added: web" in self.to(desk)[0], not again)

    def test_a_start_after_it_was_given_up_is_looked_at_too(self):
        for kill in (False, True):
            with self.subTest(kill=kill):
                self.told.clear()
                r = self.again(["web", "agents"], ("web",), ("T7",), ("web",))
                self.up["A"] = self.starts = False
                r["tools"]["asks"][0]["state"] = "approved"
                r["toolsPending"].update(down=True, final=True, tries=3, closed=True)  # then somebody opened it, and it died again
                self.put(A=r)
                with mock.patch.object(ap, "_script", lambda lane: ""):
                    if kill:
                        with mock.patch.object(ap, "_look_again", side_effect=Killed), self.assertRaises(Killed):
                            ap.run("A")
                    ap.run("A")
                self.assertNotIn("has web now", str(self.told))
                self.assertEqual((self.states(), self.opened), ({"T7": "open"}, []))
                self.assertIn("didn't come", self.to("A")[-1])  # its inbox may say Added from the run before
                for desk in ("ROUTE", "DECIDE"):
                    self.assertEqual(len(self.to(desk)), 1, self.told)
                    self.assertIn("NOT RUNNING", self.to(desk)[0])

    def test_a_tool_reported_while_the_lane_ran_is_said_again_once_it_is_down(self):
        keys = []
        with mock.patch.object(ap, "_tell_desks", lambda lane, m, text, kind="": keys.append(kind)):
            for down in (None, True):
                self.put(A=self.row("telling", names=(), ids=(), missing=["web"], missingIds=[], failed="x", down=down, tries=3))
                ap._tell("A")
            self.put(A=self.row("telling", names=(), ids=(), more=None, down=True, tries=3))
            ap._tell("A")
        self.assertEqual(keys, ["", "lost-down", "down"])

    def test_an_opening_that_was_cut_off_once_is_one_try(self):
        self.put(A=self.row(status="parked"))
        ap._begin("A", "opening", self.get())
        self.up["A"] = False
        for tries in (1, 2):
            with mock.patch.object(ap, "_die", lambda p: (_ for _ in ()).throw(Killed()) if p == "opening" else None):
                self.assertRaises(Killed, ap._open, "A", None, self.get()["toolsPending"], False)
            self.assertEqual(self.get()["toolsPending"]["tries"], tries)

    def test_a_pause_during_the_start_is_no_try(self):
        for step, mark in (("opening", dict(snap=["web"], cut=True)), ("back", dict(names=(), ids=(), missing=["web"], missingIds=["T7"], failed="x")),
                           ("telling", dict(closed=True))):
            with self.subTest(step):
                on = []
                self.up.clear()
                r = self.row(step, tries=1, **mark)
                r["status"] = "parked"
                self.put(A=r)
                with mock.patch.object(ap, "_reopen", lambda *a: (on.append(1), (False, "paused"))[1]), \
                        mock.patch.object(ap.fleet_pause, "on", lambda: bool(on)):
                    ap.run("A")
                self.assertEqual((self.get()["toolsPending"]["step"], self.get()["toolsPending"]["tries"], len(on)), (step, 1, 1))

    def test_all_is_open_again_when_the_first_look_misses_one_of_its_tools(self):
        self.unanswered("all")
        asks.add("A", "all", "")
        r = self.get()
        r["tools"]["out"], r["resumedAt"] = [], "2026-02-01T00:00:00Z"
        r["toolsPending"].update(step="opening", start=["2026-01-01T00:00:00Z", None], snap=r["toolsPending"]["names"])
        self.put(A=r)
        with mock.patch.object(ap, "_script", lambda lane: "claude --disallowed-tools=Workflow x"):
            ap.run("A")
        self.assertEqual((self.states(), self.get()["tools"]["adds"]), ({"T1": "open"}, ["tool:ScheduleWakeup"]))
        self.assertIn("(T1)", self.to("ROUTE")[0])
        self.assertNotIn("T1", self.to("A")[0])

    def test_all_is_open_again_when_a_start_lost_what_an_earlier_add_gave(self):
        for step in ("opening", "telling"):
            with self.subTest(step):
                self.told.clear()
                tools = self.unanswered("all")
                r = self.get()
                r["tools"].update(out=tools[:1], adds=tools[1:])
                r["keepTools"] = "ScheduleWakeup"
                self.put(A=r)
                asks.add("A", "all", "")
                r = self.get()
                self.assertEqual(r["toolsPending"]["names"], tools[:1])
                r["tools"]["out"], r["resumedAt"] = tools[1:], "2026-02-01T00:00:00Z"
                r["toolsPending"].update(step=step, start=["2026-01-01T00:00:00Z", None], seen=["2026-01-01T00:00:00Z", None], snap=tools[:1])
                self.put(A=r)
                with mock.patch.object(ap, "_script", lambda lane: ""):
                    ap.run("A")
                self.assertEqual((self.states(), self.get()["toolsPending"]), ({"T1": "open"}, None))
                self.assertIn("Not added: tool:ScheduleWakeup for A (T1).", self.to("ROUTE")[0])
                self.assertNotIn("T1", self.to("A")[0])

    def test_what_only_all_brought_goes_with_it_after_another_add_too(self):
        tools = self.unanswered("tool:ScheduleWakeup", "all")
        asks.add("A", "all", "")
        asks.deny("T1", "no")
        asks.add("A", tools[1], "")  # with it the ask for `all` is answered again
        self.assertEqual(self.states()["T2"], "coming")
        asks.deny("T2", "no")
        self.assertEqual(self.get()["tools"]["adds"], tools[1:])

    def test_another_add_is_no_yes_to_what_went_back_beside_all(self):
        for given, state, names in (("tool:ReportFindings", "open", ["tool:ReportFindings"]), ("all", "coming", ["tool:Workflow"]),
                                    ("all,tool:ReportFindings", "coming", ["tool:ReportFindings", "tool:Workflow"])):
            with self.subTest(given):
                r = self.row(names=("tool:Workflow",), ids=("T1",), adds=("all",))
                r["tools"]["out"], r["toolsPending"] = ["tool:Workflow", "tool:ReportFindings"], None
                r["tools"]["asks"][0]["state"] = "open"
                self.put(A=r)
                asks.add("A", given, "")
                self.assertEqual((self.states()["T1"], sorted(self.get()["toolsPending"]["names"])), (state, names))

    def test_a_yes_said_after_the_wider_one_outlasts_its_deny(self):
        self.wider()
        asks.add("A", "agents", "")
        with self.assertRaises(asks.Nothing):  # by its own name already
            asks.add("A", "web", "")
        asks.deny("T1", "no")
        self.assertEqual(self.get()["toolsPending"]["names"], ["web"])
        self.wider()  # and without an ask for it
        r = self.get()
        r["tools"]["asks"].pop()
        self.put(A=r)
        asks.add("A", "agents", "")
        self.assertEqual(self.get()["tools"]["adds"], ["agents"])
        asks.add("A", "web", "")
        asks.deny("T1", "no")
        self.assertEqual((self.get()["tools"]["adds"], self.get()["toolsPending"]["names"]), (["web"], ["web"]))

    def test_a_deny_after_another_start_brought_both(self):
        self.wider()
        asks.add("A", "agents", "")
        r = self.get()
        r["tools"]["out"] = []
        self.put(A=r)
        asks.deny("T1", "no")
        with mock.patch.object(ap, "_script", lambda lane: ""):
            ap.run("A")
        self.assertEqual((self.states(), self.get()["tools"]["adds"], self.get()["toolsPending"]), ({"T1": "denied", "T2": "approved"}, ["web"], None))
        self.assertIn("T2 approved: web. Added: web.", self.to("A")[-1])

    def test_only_the_wider_name_does_not_come(self):
        self.wider()
        asks.add("A", "agents", "")
        r = self.get()
        r["tools"]["out"] = ["agents"]
        r["toolsPending"].update(step="opening", snap=["agents", "web"], start=["2025-01-01T00:00:00Z", None])
        self.put(A=r)
        with mock.patch.object(ap, "_script", lambda lane: ""):
            ap.run("A")
        self.assertEqual((self.states(), self.get()["tools"]["adds"]), ({"T1": "open", "T2": "approved"}, ["web"]))
        self.assertIn("Not added: agents", self.to("ROUTE")[0])

    def test_an_ask_that_got_blocked_is_not_answered_by_a_wider_name(self):
        self.wider()
        real = asks.Box.check

        def check(box, names, strict):
            if "web" in names:
                raise asks.Refused("web: blocked since")
            return real(box, names, strict)
        with mock.patch.object(asks.Box, "check", check):
            asks.add("A", "agents", "")
        self.assertEqual((self.states(), self.get()["tools"]["adds"]), ({"T1": "coming", "T2": "open"}, ["agents"]))

    def again(self, out, names, ids, adds, **mark):
        r = self.row("telling", names=names, ids=ids, adds=adds, seen=["2025-01-01T00:00:00Z", None], **mark)
        r["tools"]["out"] = out
        self.up["A"] = True
        return r

    def test_a_later_start_without_the_wider_name_opens_its_ask(self):
        r = self.again(["agents", "web"], ("agents", "mcp:docs"), ("T7",), ("agents", "mcp:docs"))
        r["tools"]["asks"][0].update(name="web", state="approved")
        self.put(A=r)
        with mock.patch.object(ap, "_script", lambda lane: ""):
            ap.run("A")
        self.assertEqual(self.states(), {"T7": "open"})
        self.assertNotIn("T7", self.to("A")[0])

    def test_route_hears_of_a_loss_after_its_first_message(self):
        keys = []
        with mock.patch.object(ap.mesh, "deliver", lambda f, to, text, message_key="", **k: (keys.append((to, message_key)), "delivered")[1]):
            for start in (None, ["2025-01-01T00:00:00Z", None]):
                r = self.again(["web", "agents"] if start else ["agents"], ("web",), ("T7",), ("web",), missing=["mcp:x"], missingIds=[], failed="x",
                               id="one")
                r["tools"]["asks"][0]["state"] = "approved"
                r["toolsPending"]["seen"] = start or ap._start_of(r)
                self.put(A=r)
                with mock.patch.object(ap, "_script", lambda lane: ""):
                    ap.run("A")
        mine = [k for to, k in keys if to == "ROUTE"]
        self.assertEqual((len(mine), len(set(mine))), (2, 2))

    def test_an_add_said_again_takes_nothing_away(self):
        r = self.row(names=("agents",), ids=(), adds=("web", "agents"))
        r["tools"]["out"] = ["agents"]  # web is there since an earlier start
        r["toolsPending"] = None
        self.up["A"] = True
        self.put(A=r)
        asks.add("A", "web,agents", "")
        asks.add("A", "web,agents", "", True)
        m = self.get()["toolsPending"]
        self.assertEqual((m["names"], m["nowFor"]), (["agents"], ["agents"]))
        r = self.get()
        r["toolsPending"]["step"], r["status"] = "opening", "parked"
        self.put(A=r)
        self.up.clear()
        fails, real = [1], self.reopen
        with mock.patch.object(ap, "_reopen", lambda *a: (False, "the window failed") if fails and fails.pop() else real(*a)):
            ap.run("A")
        self.assertEqual(self.get()["tools"]["adds"], ["web"])
        self.assertIn("Not added: agents for A.", self.to("ROUTE")[0])

    def test_a_lane_someone_opened_is_not_told_down(self):
        for step, mark in (("telling", {}), ("telling", dict(names=(), ids=(), missing=["web"], missingIds=["T7"], failed="x"))):
            with self.subTest(mark):
                self.told.clear()
                self.up["A"] = True
                r = self.row(step, closed=True, tries=3, down=True, final=True, **mark)
                r["tools"]["out"] = ["agents"]
                self.put(A=r)
                ap.run("A")
                self.assertNotIn("NOT RUNNING", str(self.told))
                self.assertIsNone(self.get()["toolsPending"])

    def test_a_start_after_the_look_is_looked_at_too(self):
        for out, said in ((["web", "agents"], None), (["agents"], "Added: web.")):
            with self.subTest(said):
                self.told.clear()
                self.up.clear()
                r = self.row("telling", closed=True, status="parked", seen=["2026-01-01T00:00:00Z", None])
                r["tools"]["out"] = ["agents"]
                r["tools"]["asks"][0]["state"] = "approved"
                self.put(A=r)

                def reopen(lane, fd, no_proof, out=out):
                    r = self.get()
                    r["tools"]["out"], r["at"], r["launched"] = out, "2026-01-03T00:00:00Z", "2026-01-03T00:00:00Z"
                    self.put(A=r)
                    self.up["A"] = True
                    return True, ""
                with mock.patch.object(ap, "_reopen", reopen), mock.patch.object(ap, "_script", lambda lane: ""):
                    ap.run("A")
                self.assertEqual(any("Added: web." in t for t in self.to("A")), bool(said), self.told)
                self.assertEqual(self.states(), {"T7": "approved" if said else "open"})
                self.assertEqual(self.get()["tools"]["adds"], ["web"] if said else [])
                self.assertEqual(any("Not added: web" in t for t in self.to("ROUTE")), not said)

    def test_only_the_refused_name_goes_back(self):
        r = self.row(names=("web", "mcp:gone"), ids=("T7", "T8"), adds=("web", "mcp:gone"))
        r["tools"]["out"] = ["web", "mcp:gone"]
        self.up["A"] = True
        self.put(A=r)
        with mock.patch.object(ap, "closeable", lambda *a: ("it is in a turn", None)):
            ap.run("A")
        self.assertEqual((self.states(), self.get()["tools"]["adds"]), ({"T7": "coming", "T8": "open"}, ["web"]))
        self.assertEqual(self.get()["toolsPending"]["names"], ["web"])
        self.assertIn("Not added: mcp:gone for A (T8).", self.to("ROUTE")[0])

    def test_an_add_between_the_check_and_the_giving_back(self):
        r = self.row(names=("mcp:gone",), ids=("T7",), adds=("mcp:gone",))
        r["tools"]["out"] = ["mcp:gone", "web"]
        self.up["A"] = True
        self.put(A=r)
        real = ap._give_back

        def late(*a, **k):
            asks.add("A", "web", "please")
            return real(*a, **k)
        with mock.patch.object(ap, "_give_back", late), mock.patch.object(ap, "closeable", lambda *a: ("it is in a turn", None)):
            ap.run("A")
        self.assertEqual((self.get()["tools"]["adds"], self.get()["toolsPending"]["names"]), (["web"], ["web"]))

    def test_an_ask_under_a_wider_name_goes_with_that_name(self):
        """T7 asked for agents and `all` answered it; `all` fails, and web, added meanwhile, is no reason to call T7 done."""
        r = self.row("opening", names=("all", "web"), ids=("T7",), adds=("all", "web"), snap=["all"])
        r["tools"]["out"], r["tools"]["asks"][0]["name"] = ["all", "web", "agents"], "agents"
        self.put(A=r)
        self.up["A"] = True
        with mock.patch.object(ap, "_start_of", lambda row: ["2026-01-02T00:00:00Z", None]), \
                mock.patch.object(ap, "closeable", lambda *a: ("it is in a turn", None)):
            ap.run("A")
        self.assertEqual(self.states(), {"T7": "open"})
        self.assertEqual(self.get()["toolsPending"]["names"], ["web"])

    def test_now_is_for_the_names_it_was_said_for(self):
        r = self.row(adds=())
        r["toolsPending"], r["tools"]["asks"][0]["state"] = None, "open"
        self.up["A"] = True
        self.put(A=r)
        asks.add("A", "web", "", True)
        self.assertTrue(self.get()["toolsPending"]["now"])
        asks.add("A", "tool:Workflow", "")
        asks.deny("T7", "no")
        m = self.get()["toolsPending"]
        self.assertEqual((m["names"], m["now"]), (["tool:Workflow"], False))

    def test_an_earlier_lanes_add_takes_nothing_from_a_start(self):
        import fleet_launch_tools as launch
        for step in ("back", "telling"):
            for mine, its, want in (("L1", "L1", ["web"]), ("L2", "L1", []), ("L2", None, ["web"]), (None, "L1", ["web"])):
                self.assertEqual(launch.for_the_next({"laneId": mine, "toolsPending": {"step": step, "laneId": its, "more": ["web"]}}), want)

    def test_a_name_for_the_next_reopen_can_be_denied(self):
        r = self.row("telling", more_=["agents"], moreIds=["T8"], adds=("web", "agents"))
        r["toolsPending"]["more"] = r["toolsPending"].pop("more_")
        r["tools"]["asks"].append({"id": "T8", "name": "agents", "state": "coming", "why": "w", "by": "A"})
        self.put(A=r)
        self.assertEqual(asks.deny("T8", "no"), 0)
        m = self.get()["toolsPending"]
        self.assertEqual((m["names"], m["more"], m["moreIds"], self.get()["tools"]["adds"]), (["web"], [], [], ["web"]))
        with self.assertRaisesRegex(asks.Refused, "can't be denied any more"):
            asks.deny("T7", "no")

    def test_looks_that_take_all_the_time_hold_nobody_up(self):
        self.up.update(A=True, B=True, C=True)
        rows = {k: self.row() for k in "ABC"}
        for i, k in enumerate("ABC"):
            rows[k]["toolsPending"]["at"] = "2026-01-01T00:00:0%dZ" % i
        self.put(**rows)
        for _ in range(2):
            looked = []

            def closeable(lane, row, m, looked=looked):
                looked.append(lane)
                if lane == "C":
                    return None, True
                if len(looked) == 2:
                    raise Killed()  # the job's own time is up
                raise subprocess.TimeoutExpired("all-facts", 60)
            with mock.patch.object(ap, "closeable", closeable):
                try:
                    ap.tick()
                except Killed:
                    pass
        self.assertEqual(self.spawned, ["C"])

    def remind(self, lanes, held="it is in a turn"):
        """What the reminders say 2 hours after the yes, the first time."""
        for r in lanes.values():
            if isinstance(r.get("toolsPending"), dict):
                r["toolsPending"]["at"] = ap.asks.launch._now()
        self.put(**lanes)
        self.told.clear()
        note = os.path.join(os.environ["FLEET_STATE"], "tools-remind.json")
        if os.path.exists(note):
            os.unlink(note)
        with mock.patch.object(ap, "closeable", lambda *a: (held, None)), contextlib.redirect_stdout(io.StringIO()):
            watch._remind(os.environ["FLEET_STATE"], time.time() + 7200)
        return "\n".join(self.to("ROUTE"))

    def test_an_earlier_lanes_add_is_not_this_ones(self):
        self.up["A"] = True
        old, now = self.row(adds=("browser",), names=("browser",)), time.time()
        old["tools"].update(adds=[], asks=[])
        old["laneId"] = "L2"
        self.assertEqual(self.remind({"A": old}), "")
        self.assertEqual((watch.waits(old), watch.wants_browser(old)), (([], []), False))
        self.assertEqual(watch.column(old, lambda rec: False, now), "tools=base")
        old["tools"]["asks"] = [{"id": "T7", "name": "browser", "state": "coming", "why": "w", "by": "A", "at": "2026-01-01T00:00:00Z"}]
        self.assertEqual(self.remind({"A": old}), "")  # retired and opened again: the run ends that record, it isn't lost
        busy = mock.Mock(side_effect=ap.Wait("it is in a turn"))
        with mock.patch.object(ap, "closeable", busy), contextlib.redirect_stdout(io.StringIO()) as said:
            ap.tick()  # also in a turn, since it touches nothing in the lane
            self.assertEqual((self.spawned, said.getvalue()), (["A"], "TOOLS A: looking at the add from before it was opened again\n"))
            ap.run("A")
        self.assertEqual((self.get()["toolsPending"] or None, self.states(), self.opened), (None, {"T7": "approved"}, []))
        old["tools"]["asks"] = []
        old["laneId"] = "L1"  # the control: its own
        self.assertIn("TOOL-ADD A: browser is approved", self.remind({"A": old}))
        self.assertEqual((watch.waits(old)[1], watch.wants_browser(old)), (["browser"], True))

    def test_a_lane_opened_again_without_its_tool_goes_on_with_its_add(self):
        """Its start left the tool out: the add goes on as its own, in a turn too, and ROUTE is reminded of it."""
        self.up["A"] = True
        busy = mock.Mock(side_effect=ap.Wait("it is in a turn"))
        for step in ("waiting", "closing", "opening", "live", "telling", "back"):
            for ids in (("T7",), ("T9",)):  # an ask of that record, and one it doesn't carry
                with self.subTest(step=step, ids=ids), mock.patch.object(ap, "closeable", busy):
                    r = self.row(step, now=True, nowFor=["web"], yes={"web": ["web"]})
                    r["laneId"], r["toolsPending"]["ids"] = "L2", list(ids)
                    if step in ("telling", "back"):  # it waits there for the next reopen
                        r["toolsPending"].update(names=[], ids=[], more=["web"], moreIds=list(ids))
                    self.assertEqual(self.remind({"A": r}), "")  # the next tick sees to it
                    ap.run("A")
                    m = self.get()["toolsPending"]
                    self.assertEqual((m["laneId"], m["step"], m["names"], m["ids"], m["now"], m["at"]),
                                     ("L2", "waiting", ["web"], ["T7"], False, r["toolsPending"]["at"]))
                    self.assertEqual((self.states(), self.opened), ({"T7": "coming"}, []))
                    m["at"] = "2026-01-01T00:00:00Z"
                    now = dict(self.get(), toolsPending=m)
                    self.assertIn("fleet tools add A web --now", self.remind({"A": now}))

    def test_a_lane_opened_again_with_its_tool_is_told(self):
        self.up["A"] = True
        r = self.row()
        r["laneId"], r["tools"]["out"] = "L2", ["agents"]
        self.put(A=r)
        with mock.patch.object(ap, "_held", lambda *a: None), mock.patch.object(ap, "_tell", side_effect=ap.Wait("here")) as tell:
            ap.run("A")
        m = self.get()["toolsPending"]
        self.assertEqual((tell.call_count, m["step"], m["names"], m["ids"], self.states()), (1, "telling", ["web"], ["T7"], {"T7": "approved"}))

    def test_no_ask_stays_on_its_way_without_an_add_that_carries_it(self):
        for adds in ([], ["web"], ["agents"], ["web", "agents"]):
            for out in ([], ["web"], ["agents"], ["web", "agents"]):
                for names, more in ((["web"], []), ([], ["web"]), (["web"], ["agents"]), (["web", "agents"], [])):
                    with self.subTest(adds=adds, out=out, names=names, more=more):
                        r = self.row()
                        r["laneId"] = "L2"
                        r["toolsPending"].update(names=list(names), ids=["T7", "T8"], more=list(more), moreIds=[])
                        r["tools"].update(adds=list(adds), out=list(out))
                        r["tools"]["asks"].append(dict(r["tools"]["asks"][0], id="T8", name="agents"))
                        self.put(A=r)
                        ap._take_over("A", ap._mark(r))
                        now, kept = self.get(), [n for n in names + more if n in adds]
                        m = now["toolsPending"] or {"names": [], "ids": []}
                        self.assertEqual(m["names"], kept)
                        for i, name in (("T7", "web"), ("T8", "agents")):
                            self.assertEqual((self.states()[i], i in m["ids"]), ("coming", True) if name in kept else
                                             ("open" if name in out else "approved", False))

    def test_an_earlier_record_that_nothing_ends_hides_no_lane(self):
        def row(out=("web", "agents"), tools=None, **mark):
            r = self.row()
            r["laneId"], r["tools"]["out"] = "L2", list(out)
            r["tools"].update(tools or {})
            r["toolsPending"].update(mark)
            return r
        self.up["A"] = True
        other = {"id": "T8", "name": "agents", "state": "open"}  # damaged: no why
        cases = [row(tools={"answer": 5}), row(tools={"answer": 5}, out=["agents"]), row(names=None, tools={"adds": []}),
                 row(names=None, tools={"adds": []}, out=["agents"])]
        cases.append(row())
        cases[-1]["tools"]["asks"].append(other)
        cases.append(row(tools={"adds": []}))
        cases[-1]["toolsPending"] = {}
        cases.append(dict(row(), nightParked=True))
        for i, r in enumerate(cases):
            with self.subTest(i=i):
                self.assertIn("TOOL-ADD A: web", self.remind({"A": r}))
        self.assertEqual(self.remind({"A": row()}), "")  # the control: the tick sees to it

    def test_an_add_that_came_since_the_look_is_not_dropped(self):
        r = self.row()
        r["laneId"] = "L2"
        self.put(A=r)
        seen = ap._mark(r)
        asks.add("A", "web", "")
        new = self.get()["toolsPending"]
        self.assertEqual(new["laneId"], "L2")
        ap._take_over("A", seen)
        self.assertEqual((self.get()["toolsPending"], self.states()), (new, {"T7": "coming"}))

    def test_the_tick_says_what_becomes_of_a_retired_lanes_add(self):
        self.put(A=self.row(status="done"))
        with contextlib.redirect_stdout(io.StringIO()) as said:
            ap.tick()
        self.assertEqual(said.getvalue(), "TOOLS A: its add ends, the lane is retired\n")

    def test_one_lanes_damaged_asks_hold_nobody_up(self):
        for bad in (5, True, 1.5, "x", {"a": 1}):
            with self.subTest(bad=bad):
                a, c = self.row(), self.row()
                a["tools"]["asks"] = bad
                self.up.update(A=True, C=True)
                self.spawned.clear()
                said = self.remind({"A": a, "C": c})
                self.assertIn("TOOL-ADD A: web", said)
                self.assertIn("TOOL-ADD C: web", said)
                with mock.patch.object(ap, "closeable", lambda lane, row, m: (None, True) if lane == "C" else (_ for _ in ()).throw(asks.Refused("bad"))):
                    ap.tick()
                self.assertEqual(self.spawned, ["C"])

    def test_a_record_that_cannot_be_read_at_all_holds_nobody_up(self):
        self.up.update(A=True, C=True)
        real = ap._mark

        def mark(row):
            if row.get("dir") == "bad":
                raise TypeError("damaged")
            return real(row)
        bad = self.row(more={"dir": "bad"})
        bad["tools"]["asks"][0]["answeredAt"] = asks.launch._now()
        with mock.patch.object(ap, "_mark", mark):
            said = self.remind({"A": bad, "C": self.row()})
            with mock.patch.object(ap, "closeable", lambda *a: (None, True)):
                ap.tick()
        self.assertIn("TOOL-ADD A: web", said)
        self.assertIn("gone or damaged", said)
        self.assertIn("TOOL-ADD C: web", said)
        self.assertEqual(self.spawned, ["C"])

    def test_the_reminder_gives_no_command_that_changes_nothing(self):
        self.up["A"] = True
        self.assertIn("fleet tools add A web --now", self.remind({"A": self.row()}))
        said = self.remind({"A": self.row(now=True, nowFor=["web"], yes={"web": ["web"]})})
        self.assertIn("--now is said for it already", said)
        self.assertNotIn("fleet tools add", said)
        with self.assertRaises(asks.Nothing):  # the control: it would have changed nothing
            asks.add("A", "web", "", True)
        row = self.row("telling", closed=True)
        row["tools"]["out"], row["tools"]["asks"][0]["state"] = ["agents"], "approved"
        said = self.remind({"A": row})
        self.assertIn("web is there, and the lane was not told yet", said)
        self.assertNotIn("fleet tools add", said)
        row["toolsPending"]["more"] = ["agents"]
        self.assertIn("agents comes with the reopen after that", self.remind({"A": row}))
        row["toolsPending"]["more"] = None
        self.assertEqual(watch.column(row, lambda rec: False, time.time()), "tools=base+web")

    def test_a_lane_hears_of_its_tool_when_the_records_names_are_damaged(self):
        for bad in (None, 5, [], ["web", 3]):
            with self.subTest(bad=bad):
                row = self.row("telling", closed=True, seen=["2026-01-01T00:00:00Z", None], snap=["web"])
                row["tools"]["out"], row["tools"]["asks"][0]["state"] = ["agents"], "approved"
                row["toolsPending"]["names"] = bad
                self.up["A"] = True
                self.put(A=row)
                self.told.clear()
                ap.run("A")
                self.assertEqual(self.get()["toolsPending"] or None, None)
                self.assertEqual(sum("T7" in t for t in self.to("A")), 0 if bad == [] else 1)

    def test_only_claude_shows_a_background_command(self):
        for cli in ("codex", "opencode"):
            row = self.row(more={"cli": cli})
            with mock.patch.object(ap, "_facts", lambda lane: {"turn": "idle"}), \
                    mock.patch.object(ap.mesh, "restart_idle", lambda *a, **k: (True, "")):
                why, force = ap.closeable("A", row, row["toolsPending"])
            self.assertIn("--now", why)
            self.assertIsNone(force)


class GoalLoop(Served):
    """Issue #1171: OpenCode's goal plugin begins the next turn by itself, also for a lane that waits for its tool. The stub
    server plays the plugin: its state file, its marks on a message, and a halt that the open turn outlives for a while."""
    LATE = ("do this first", None), ("<goal_command_result>\nGoal paused: x\n", "command")

    def setUp(self):
        super().setUp()
        self.sent, self.messages, self.turn, self.ends, self.deaf, self.shut = [], [], "open", 2, (), True
        self.goal_is({"goalId": "g"})
        self.goal_file = os.path.join(self.dir, "goal.json")
        with open(self.goal_file, "w", encoding="utf-8") as f:
            json.dump({"openCalls": [{"id": "R1", "status": "open", "question": "tools T7"}]}, f)
        self.waits = {"goal": self.goal_file, "holds": {"R1": "ROUTE"}, "at": "2026-01-01T00:00:00Z"}
        self.said("before", at=-60)
        self.said("goes on", "continuation")
        for p in (mock.patch.object(ap, "live_can", lambda *a: False), mock.patch.object(ap, "_facts", self.facts),
                  mock.patch.object(ap.mesh, "read_goal_wait", lambda lane: self.waits),
                  mock.patch.object(ap.mesh, "restart_idle", lambda *a, **k: (True, "")),
                  mock.patch.object(ap, "_call", self.park), mock.patch.object(ap, "_held", lambda *a: None),
                  mock.patch.dict(os.environ, {"FLEET_TOOLS_HALT_WAIT": "5"})):
            p.start()
            self.addCleanup(p.stop)
        self.put(A=self.row(more=dict(self.oc, mode="goal")))

    def said(self, text, kind=None, at=None):
        t = ap.mesh._iso_epoch("2026-01-01T00:00:00Z") + at if at is not None else time.time()
        part = {"type": "text", "text": text}
        if kind:
            part.update(synthetic=True, metadata={"opencode-goal-plugin": {"kind": kind, "id": "x"}})
        self.messages.append({"info": {"role": "user", "time": {"created": t * 1000}}, "parts": [part]})

    def goal_is(self, entry):
        f = ap.goal_state.state_file(self.dir, "ses_1")
        os.makedirs(os.path.dirname(f), exist_ok=True)
        with open(f + ".new", "w", encoding="utf-8") as fh:
            json.dump({"goals": [dict(entry, sessionID="ses_1")] if entry else []}, fh)
        os.replace(f + ".new", f)

    def unreadable(self):
        with open(ap.goal_state.state_file(self.dir, "ses_1"), "w", encoding="utf-8") as f:
            f.write("{")

    def goal(self):
        return ap.goal_state.file_state(self.dir, "ses_1")

    def command(self, path, body):
        self.assertEqual((path, body["command"]), ("/session/ses_1/command", "goal"))
        word = body["arguments"]
        self.sent.append(word)
        if word in self.deaf:
            return
        if word == "halt":
            self.said("<goal_command_result>\nGoal paused: x\n", "command")
            self.goal_is({"goalId": "g", "stopped": True})
        else:
            self.said("Goal resumed with fresh limits: x", "command")
            self.goal_is({"goalId": "g"})
            self.turn = "open"

    def facts(self, lane):
        if self.goal() == "stopped" and self.ends is not None:
            self.ends -= 1
            if self.ends <= 0:
                self.turn = "idle"
        return {"turn": self.turn, "goalWait": True}

    def park(self, lane, fd, argv, **env):
        self.assertIn("park", argv)
        if not self.shut:
            return 1, "die it could not be closed"
        r = self.get()
        r["status"], self.up["A"] = "parked", False
        self.put(A=r)
        return 0, ""

    def reopen(self, lane, fd, no_proof):
        got = super().reopen(lane, fd, no_proof)
        r = self.get()
        if self.up.get("A"):
            r.update(status="live", resumedAt="2026-02-0%dT00:00:00Z" % len(self.opened))
            r["tools"]["out"] = [n for n in r["tools"]["out"] if n not in r["tools"]["adds"]]
            self.put(A=r)
        return got

    def runs(self, back=True):
        """The goal is on, no note is left, and nobody halted it twice."""
        self.assertEqual(self.goal(), "active")
        self.assertNotIn("toolsHalt", self.get())
        self.assertEqual(self.sent, ["halt", "resume"] if back else [])

    def test_the_tool_comes_and_the_goal_goes_on(self):
        self.assertEqual(ap.run("A"), 0)
        self.assertEqual((self.states(), self.opened), ({"T7": "approved"}, ["A"]))
        self.assertIn("Added: web.", self.to("A")[0])
        self.runs()

    def others(self):
        def human():
            self.said("do this first")

        def commanded():
            self.said("<goal_command_result>\nGoal paused: x\n", "command")

        def changed():
            self.said("goes on", "continuation")
            self.messages[-1]["parts"].append({"type": "text", "text": "and this"})

        def unmarked():
            self.said("goes on")
            self.messages[-1]["parts"][0]["synthetic"] = True
        return human, commanded, changed, unmarked

    def test_a_message_in_between_keeps_it_as_it_was(self):
        for one in self.others():
            with self.subTest(one.__name__):
                n = len(self.messages)
                one()
                self.assertEqual(ap.run("A"), 1)
                self.assertEqual((self.states(), self.opened, self.get()["toolsPending"]["waits"]), ({"T7": "coming"}, [], "it is in a turn"))
                self.runs(back=False)
                del self.messages[n:]
        self.assertEqual(ap.run("A"), 0, "control: without them it comes")

    def test_no_halt_without_the_lanes_own_wait(self):
        for waits in (None, dict(self.waits, holds={})):
            self.waits = waits
            self.assertEqual(ap.run("A"), 1)
            self.runs(back=False)

    def test_a_message_after_the_halt_stops_the_close(self):
        self.ends = None
        for text, kind in self.LATE:
            with self.subTest(text):
                self.sent.clear()
                self.put(A=self.row(more=dict(self.oc, mode="goal")))
                self.goal_is({"goalId": "g"})
                n = len(self.messages)

                def die(at):
                    if at == "halted":
                        self.said(text, kind)
                with mock.patch.object(ap, "_die", die):
                    self.assertEqual(ap.run("A"), 1)
                self.assertEqual((self.states(), self.opened, len(self.to("ROUTE"))), ({"T7": "coming"}, [], 1))
                self.told.clear()
                self.runs()
                del self.messages[n:]

    def test_a_close_that_is_refused(self):
        self.shut = False
        for _ in range(4):
            ap.run("A")
        self.assertEqual((self.opened, self.states(), len(self.to("ROUTE"))), ([], {"T7": "coming"}, 1))
        self.assertIn("A waits for web.", self.to("ROUTE")[0])
        self.runs()

    def test_an_open_that_fails(self):
        self.starts = False
        ap.run("A")
        self.assertEqual((self.goal(), self.sent), ("stopped", ["halt"]))
        self.assertTrue(self.get()["toolsHalt"], "it is down: the note waits for its next start")
        r = self.get()
        r["status"], self.up["A"] = "live", True  # somebody opens it
        self.put(A=r)
        ap.tick()
        self.assertEqual(self.spawned, ["A"])
        ap.run("A")
        self.runs()

    def test_killed_at_each_step(self):
        for point in ("halt", "halted", "closing", "parked", "opening", "reopened", "looked", "told"):
            with self.subTest(point):
                self.up["A"], self.turn, self.ends = True, "open", 2
                for x in (self.sent, self.opened, self.told, self.spawned):
                    x.clear()
                del self.messages[2:]
                self.goal_is({"goalId": "g"})
                self.put(A=self.row(more=dict(self.oc, mode="goal")))
                real, dead = ap.goal_back, []

                def die(at, point=point):
                    if at == point:
                        dead.append(at)
                        raise Killed()
                with mock.patch.object(ap, "_die", die), mock.patch.object(ap, "goal_back", lambda lane, **k: dead or real(lane, **k)), \
                        self.assertRaises(Killed):
                    ap.run("A")
                if self.get().get("toolsHalt") or self.get().get("toolsPending"):
                    ap.tick()
                    self.assertEqual(self.spawned, ["A"], "the next tick goes on with it")
                self.turn, self.ends = "open", 0
                ap.run("A")
                self.assertEqual(self.goal(), "active")  # whatever has become of the add by now
                if self.states() != {"T7": "approved"}:  # the goal's new turn ended the lane's wait: it waits again
                    self.assertIn(point, ("halt", "halted", "closing"))
                    self.turn, self.waits = "idle", dict(self.waits, at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 2)))
                    ap.run("A")
                self.assertNotIn("toolsHalt", self.get())
                self.assertLessEqual(self.sent.count("halt"), 1)
                self.assertEqual(self.states(), {"T7": "approved"})

    def test_a_second_add_at_the_same_time(self):
        def die(at):
            if at == "halted":
                asks.add("A", "agents", "")
        with mock.patch.object(ap, "_die", die):
            ap.run("A")
        self.assertEqual((self.states(), self.opened, self.get()["tools"]["out"]), ({"T7": "approved"}, ["A"], []))
        self.runs()

    def test_a_deny_while_the_goal_is_stopped(self):
        with mock.patch.object(ap, "_die", lambda at: at == "halted" and asks.deny("T7", "no")):
            ap.run("A")
        self.assertEqual((self.states(), self.opened), ({"T7": "denied"}, []))
        self.runs()

    def test_a_resume_that_never_takes_is_told_once_and_ends(self):
        self.deaf = ("resume",)
        with mock.patch.object(ap, "BACK_WAIT", 0.1):
            ap.run("A")
            for _ in range(9):
                self.spawned.clear()
                ap.tick()
                if self.spawned:
                    ap.run("A")
        self.assertEqual((self.goal(), self.sent.count("resume"), self.spawned), ("stopped", ap.BACK_TRIES, []))
        self.assertEqual(len([x for x in self.to("ROUTE") if "couldn't start it again" in x]), 1)
        self.assertNotIn("toolsHalt", self.get())

    def test_another_goal_that_somebody_set_and_paused_stays_paused(self):
        self.put(A=self.row(more=dict(self.oc, mode="goal", toolsHalt={"id": "x", "at": 1.0, "goal": "g"})))
        self.goal_is({"goalId": "other", "stopped": True})
        ap.goal_back("A")
        self.assertEqual((self.goal(), self.sent), ("stopped", []))
        self.assertNotIn("toolsHalt", self.get())
        self.put(A=self.row(more=dict(self.oc, mode="goal", toolsHalt={"id": "x", "at": 1.0, "goal": None})))
        ap.goal_back("A")
        self.assertEqual((self.goal(), self.sent), ("active", ["resume"]), "an id that couldn't be read is no other goal")

    def test_a_human_right_before_the_stop_is_sent(self):
        """The add waits for an empty input box, and in that time somebody sends a message or sets a goal of their own."""
        for name, act in (("message", lambda: self.said("do this first")), ("goal", lambda: self.goal_is({"goalId": "theirs"})),
                          ("pause", lambda: self.goal_is({"goalId": "g", "stopped": True}))):
            with self.subTest(name):
                self.put(A=self.row(more=dict(self.oc, mode="goal")))
                self.goal_is({"goalId": "g"})
                n, self.turn = len(self.messages), "open"
                with mock.patch.object(ap, "_die", lambda at: at == "halt" and act()), mock.patch.object(ap, "BACK_WAIT", 0.1):
                    self.assertEqual(ap.run("A"), 1)
                self.assertEqual((self.goal(), self.sent, self.opened, self.to("ROUTE")), ("stopped" if name == "pause" else "active", [], [], []))
                self.assertNotIn("toolsHalt", self.get())
                self.assertEqual(self.states(), {"T7": "coming"})
                del self.messages[n:]

    def noted(self, **k):
        self.put(A=self.row(more=dict(self.oc, mode="goal", toolsPending=None, toolsHalt=dict({"id": "x", "at": 1.0, "goal": "g"}, **k))))

    def ticks(self, n):
        """-> how many runs they began"""
        began = 0
        for _ in range(n):
            self.spawned.clear()
            ap.tick()
            if self.spawned:
                began += 1
                ap.run("A")
        return began

    ERRORS = (ap.Wait("its state can't be read"), subprocess.TimeoutExpired("fleet-lifecycle", 60), KeyError("turn"))

    def test_a_last_look_that_fails_stops_nothing_and_uses_nothing_up(self):
        n = len(self.messages)
        for e in self.ERRORS:
            with self.subTest(type(e).__name__):
                del self.messages[n:]
                self.sent.clear(), self.opened.clear()
                self.up["A"], self.turn, self.ends = True, "open", 2
                self.goal_is({"goalId": "g"})
                self.put(A=self.row(more=dict(self.oc, mode="goal")))
                fails = []

                def facts(lane):
                    if fails:
                        raise fails.pop()
                    return self.facts(lane)
                with mock.patch.object(ap, "_die", lambda at: at == "halt" and fails.append(e)), mock.patch.object(ap, "_facts", facts), \
                        mock.patch.object(ap.mesh, "log") as log, mock.patch.object(ap, "BACK_WAIT", 0.1):
                    self.assertEqual(ap.run("A"), 1)
                self.assertEqual((fails, self.goal(), self.sent, self.opened, self.to("ROUTE")), ([], "active", [], [], []))
                self.assertNotIn("toolsHalt", self.get())
                self.assertFalse(self.get()["toolsPending"].get("halted"))
                self.assertIn("Wait" if self.oc["cli"] != "codex" and isinstance(e, ap.Wait) else str(e) if isinstance(e, ap.Wait) else type(e).__name__,
                              " ".join(c.args[0] for c in log.call_args_list))
                self.assertEqual(ap.run("A"), 0)
                self.assertEqual((self.states(), self.opened), ({"T7": "approved"}, ["A"]))
                self.runs()

    def test_an_error_right_after_the_stop_was_sent(self):
        n = len(self.messages)
        for e in self.ERRORS:
            with self.subTest(type(e).__name__):
                del self.messages[n:]
                self.sent.clear()
                self.up["A"], self.turn, self.ends = True, "open", 2
                self.goal_is({"goalId": "g"})
                self.put(A=self.row(more=dict(self.oc, mode="goal")))
                real, calls = ap._goal, []

                def goal(*a):
                    if calls:
                        calls.append(1)
                    if len(calls) == 3:  # the last look was the second
                        end = time.monotonic() + 5
                        while self.goal() != "stopped" and time.monotonic() < end:
                            time.sleep(0.01)
                        raise e
                    return real(*a)
                with mock.patch.object(ap, "_die", lambda at: at == "halt" and calls.append(1)), mock.patch.object(ap, "_goal", goal):
                    self.assertEqual(ap.run("A"), 1)
                self.assertGreater(len(calls), 2)
                self.runs()

    def cannot_send(self, times=99):
        """The stop fails before it is out: the connection is refused, as when nobody listens on the lane's port any more.
        The refusal is made here: what a machine does with a port nobody listens on differs (issue #1206)."""
        real, left = ap.oc._ask, [1] * times

        def ask(port, path, *a, **k):
            if path.endswith("/command") and left:
                left.pop()
                with mock.patch.object(ap.oc.socket, "create_connection", side_effect=ConnectionRefusedError):
                    return real(port, path, *a, **k)
            return real(port, path, *a, **k)
        return mock.patch.object(ap.oc, "_ask", ask)

    def test_a_stop_that_cannot_be_sent_is_no_stop(self):
        with self.cannot_send(times=2):
            for n in (1, 2):
                self.assertEqual(ap.run("A"), 1)
                self.assertEqual((self.goal(), self.sent, self.opened, self.to("ROUTE")), ("active", [], [], []))
                self.assertNotIn("toolsHalt", self.get())
                self.assertEqual((self.get()["toolsPending"]["halted"], self.get()["toolsPending"]["stops"]), (None, n))
            self.assertEqual(ap.run("A"), 0)
        self.assertEqual((self.states(), self.opened), ({"T7": "approved"}, ["A"]))
        self.runs()

    def test_five_stops_that_cannot_be_sent_are_told_once_as_what_they_are(self):
        with self.cannot_send():
            for n in range(1, ap.BACK_TRIES + 4):
                self.assertEqual(ap.run("A"), 1)
                self.assertEqual(len(self.to("ROUTE")), int(n >= ap.BACK_TRIES))
                self.assertNotIn("toolsHalt", self.get())
        self.assertEqual((self.goal(), self.sent, self.opened, self.get()["toolsPending"]["stops"]), ("active", [], [], ap.BACK_TRIES))
        self.assertIn("couldn't stop its goal", self.to("ROUTE")[0])
        self.assertIn("comes at the lane's next start", self.to("ROUTE")[0])
        self.assertNotIn("was stopped", self.to("ROUTE")[0])
        self.assertNotIn("may be stopped", self.to("ROUTE")[0])

    def test_an_error_after_the_stop_landed_is_told(self):
        def closeable(*a):
            if self.goal() == "stopped":
                raise KeyError("turn")
            return real(*a)
        real = ap.closeable
        with mock.patch.object(ap, "closeable", closeable):
            self.assertEqual(ap.run("A"), 1)
        self.assertEqual(len(self.to("ROUTE")), 1)
        self.assertIn("was stopped once", self.to("ROUTE")[0])
        self.runs()

    def test_an_answer_that_is_slow_or_an_error_is_no_failure(self):
        for name in ("slow", "error"):
            with self.subTest(name):
                self.sent.clear(), self.opened.clear()
                self.up["A"], self.turn, self.ends = True, "open", 2
                self.goal_is({"goalId": "g"})
                self.put(A=self.row(more=dict(self.oc, mode="goal")))
                n, real = len(self.messages), ap.oc._ask

                def ask(port, path, *a, name=name, **k):
                    got = real(port, path, *a, **k)
                    if path.endswith("/command"):
                        if name == "slow":
                            time.sleep(1)
                        else:
                            raise ap.oc.ServerError("the OpenCode server answered with HTTP status 500")
                    return got
                with mock.patch.object(ap.oc, "_ask", ask):
                    self.assertEqual(ap.run("A"), 0)
                self.assertEqual(self.opened, ["A"])
                self.runs()
                del self.messages[n:]

    def test_a_connection_that_nobody_can_tell_of_counts_as_sent(self):
        real, go = ap.oc._ask, threading.Event()
        self.addCleanup(go.set)

        def ask(port, path, *a, **k):
            if path.endswith("/command"):
                go.wait(30)
                raise ap.oc.ServerError("late")
            return real(port, path, *a, **k)
        with mock.patch.object(ap.oc, "_ask", ask), mock.patch.object(ap, "BACK_WAIT", 0.1):
            self.assertEqual(ap.run("A"), 1)
        self.assertTrue(self.get()["toolsHalt"])
        self.assertTrue(self.get()["toolsPending"]["halted"])

    def test_a_start_that_fails_counts_as_a_try(self):
        for e in self.ERRORS:
            with self.subTest(type(e).__name__):
                self.sent.clear()
                self.noted(stopped=True)
                self.goal_is({"goalId": "g", "stopped": True})
                real, calls, told = ap._goal, [], len(self.to("ROUTE"))

                def goal(*a):
                    calls.append(1)
                    if len(calls) % 2 == 0:  # the look right before it is sent
                        raise e
                    return real(*a)
                with mock.patch.object(ap, "_goal", goal):
                    for n in range(1, ap.BACK_TRIES):
                        ap.goal_back("A")
                        self.assertEqual(self.get()["toolsHalt"]["tries"], n)
                    ap.goal_back("A")
                self.assertNotIn("toolsHalt", self.get())
                self.assertEqual((self.goal(), self.sent), ("stopped", []))
                self.assertLessEqual(len(self.to("ROUTE")) - told, 1)
                self.assertTrue([x for x in self.to("ROUTE") if "/goal resume" in x])

    def test_a_stop_that_lands_late(self):
        self.deaf = ("halt",)
        with mock.patch.object(ap, "BACK_WAIT", 0.1):
            self.assertEqual(ap.run("A"), 1)
            self.assertEqual(self.goal(), "active")
            self.assertTrue(self.get()["toolsHalt"], "it was sent, and nobody saw it land")
            self.goal_is({"goalId": "g", "stopped": True})
            self.ticks(1)
        self.runs()

    def test_a_stop_that_never_lands_is_told_once(self):
        self.deaf = ("halt",)
        with mock.patch.object(ap, "BACK_WAIT", 0.1):
            ap.run("A")
            self.ticks(9)
        self.assertEqual((self.goal(), self.sent), ("active", ["halt"]))
        self.assertEqual(len([x for x in self.to("ROUTE") if "may be stopped" in x and "/goal resume" in x]), 1)
        self.assertNotIn("toolsHalt", self.get())

    def test_a_goal_that_cannot_be_read_is_not_a_goal_that_is_gone(self):
        real = time.monotonic
        with mock.patch.object(ap.time, "monotonic", lambda: real() * 20):
            self.noted()
            self.unreadable()
            ap.goal_back("A")
            self.assertEqual((self.sent, self.to("ROUTE")), ([], []))
            self.assertTrue(self.get()["toolsHalt"])
            self.goal_is({"goalId": "g", "stopped": True})
            ap.goal_back("A")
            self.assertEqual((self.goal(), self.sent), ("active", ["resume"]))
            self.assertNotIn("toolsHalt", self.get())
            self.sent.clear()
            self.noted()
            self.unreadable()
            self.ticks(9)
        self.assertEqual((self.sent, len(self.to("ROUTE")), self.spawned), ([], 1, []))
        self.assertIn("may be stopped", self.to("ROUTE")[0])
        self.assertNotIn("toolsHalt", self.get())

    def test_a_goal_that_is_over_ends_the_note(self):
        for entry in (None, {"goalId": "g", "terminalState": "completed"}, {"goalId": "theirs"}, {"goalId": "theirs", "stopped": True}):
            with self.subTest(entry):
                self.noted()
                self.goal_is(entry)
                ap.goal_back("A")
                self.assertEqual((self.sent, self.to("ROUTE")), ([], []))
                self.assertNotIn("toolsHalt", self.get())

    def test_a_paused_fleet_starts_no_goal(self):
        pause = os.path.join(os.environ["FLEET_STATE"], "pause.json")
        self.noted(stopped=True)
        self.goal_is({"goalId": "g", "stopped": True})
        with open(pause, "w") as f:
            json.dump({"id": "p", "since": "2026-01-01T00:00:00Z", "phase": "draining"}, f)
        for _ in range(ap.BACK_TRIES + 1):  # no look at it counts as a try
            ap.goal_back("A")
        self.assertEqual((self.goal(), self.sent, self.to("ROUTE")), ("stopped", [], []))
        self.assertTrue(self.get()["toolsHalt"])
        os.unlink(pause)
        self.ticks(1)
        self.assertEqual((self.goal(), self.sent), ("active", ["resume"]))
        self.assertNotIn("toolsHalt", self.get())

    def test_a_dead_lane_with_the_note_starts_no_run(self):
        self.noted()
        self.goal_is({"goalId": "g", "stopped": True})
        self.up["A"] = False
        self.assertEqual(self.ticks(5), 0)
        self.assertEqual((self.sent, bool(self.get()["toolsHalt"])), ([], True))
        self.up["A"] = True
        ap.goal_back("A", up=True)  # its next start
        self.assertEqual((self.goal(), self.sent), ("active", ["resume"]))

    def test_a_close_refused_at_the_last_moment_is_told_once(self):
        with mock.patch.object(ap, "_call", lambda *a, **k: (75, "FAIL A: it is in a turn; not parked")):
            for _ in range(4):
                self.assertEqual(ap.run("A"), 1)
        self.assertEqual((self.opened, len(self.to("ROUTE"))), ([], 1))
        self.assertIn("it is in a turn; not parked", self.to("ROUTE")[0])
        self.runs()

    def test_a_state_that_cannot_be_read_for_a_moment(self):
        self.put(A=self.row(more=dict(self.oc, mode="goal", toolsHalt={"id": "x", "at": 1.0, "goal": "g"})))
        self.goal_is({"goalId": "g", "stopped": True})
        real, blind = ap._goal, [("unread", None)] * 2
        with mock.patch.object(ap, "_goal", lambda *a: blind.pop() if blind else real(*a)):
            ap.goal_back("A")
        self.assertEqual((self.goal(), self.sent), ("active", ["resume"]))

    def test_a_turn_that_does_not_end(self):
        self.ends = None
        with mock.patch.dict(os.environ, {"FLEET_TOOLS_HALT_WAIT": "0.2"}):
            for _ in range(3):
                self.assertEqual(ap.run("A"), 1)
        self.assertEqual((self.states(), self.opened, len(self.to("ROUTE"))), ({"T7": "coming"}, [], 1))
        self.assertIn("it is in a turn", self.to("ROUTE")[0])
        self.runs()

    def test_a_goal_that_was_over_before_is_not_started(self):
        for entry, was in (({"goalId": "g", "stopped": True}, "stopped"), ({"goalId": "g", "terminalState": "completed"}, "achieved"), (None, None)):
            with self.subTest(was):
                self.sent.clear()
                self.up["A"], self.turn, self.ends = True, "idle", None
                self.goal_is(entry)
                self.put(A=self.row(more=dict(self.oc, mode="goal")))
                self.assertEqual(ap.run("A"), 0)
                self.assertEqual((self.goal(), self.sent, self.states()), (was, [], {"T7": "approved"}))

    def test_a_goal_that_does_not_stop_or_start(self):
        self.deaf = ("halt",)
        real = time.monotonic
        with mock.patch.object(ap.time, "monotonic", lambda: real() * 20):
            self.assertEqual(ap.run("A"), 1)
            self.assertIn("could not be stopped", self.to("ROUTE")[0])
            self.assertEqual((self.goal(), self.opened), ("active", []))
            self.sent.clear()
            self.put(A=self.row(more=dict(self.oc, mode="goal")))
            self.deaf = ("resume",)
            ap.run("A")
            self.assertTrue(self.get()["toolsHalt"], "the note stays until the goal runs")
        self.deaf = ()
        ap.tick()
        self.assertEqual(self.spawned, ["A"])
        ap.run("A")
        self.assertEqual(self.goal(), "active")
        self.assertNotIn("toolsHalt", self.get())


class CodexBox(Case):
    """The real typing against a box that is played here: what a failed try leaves in it, and what is a person's."""
    def setUp(self):
        super().setUp()
        self.box, self.keys, self.human, self.deaf, self.shows = "", [], False, False, lambda text: text
        c, m = ap.codex, ap.mesh

        def run(argv):
            key = argv[-1]
            self.keys.append(key)
            if self.deaf:
                return False, "tmux said no"
            if key in ("C-u", "Enter"):
                self.box = ""
            return True, ""

        def deliver(pane, text, paste=False):
            self.box += self.shows(text)
            return True, ""
        for p in (mock.patch.object(c, "_screen", lambda pane: ("empty" if not self.box else "other", [], 2, 0)),
                  mock.patch.object(c, "_draft", lambda pane: (m._squash(self.box), False)),
                  mock.patch.object(c, "_box_empty", lambda pane, running=False: not self.box),
                  mock.patch.object(c, "_check_blocked", lambda pane, state, *a: state), mock.patch.object(c, "_note", lambda t: None),
                  mock.patch.object(m, "human_active", lambda pane, quiet=None: self.human), mock.patch.object(m, "_run", run),
                  mock.patch.object(m, "_deliver_text", deliver), mock.patch.object(ap, "_ours", lambda *a: True),
                  mock.patch.dict(os.environ, {"FLEET_GOAL_REARM_LAND": "0.1"})):
            p.start()
            self.addCleanup(p.stop)
        self.up["A"] = True
        self.put(A=self.row(more={"cli": "codex", "pane": "%4"}))

    def type(self):
        out = []
        ap._type("A", self.get(), "pause", lambda: None, out)
        return out

    def leave(self, at):
        """A try that fails before Enter while somebody presses keys: it may not clear the box then."""
        def shows(text):
            self.human = at in text
            return text
        self.shows = shows
        self.assertEqual(self.type(), [])
        self.shows = lambda text: text
        self.assertNotIn("Enter", self.keys)

    def test_it_is_out_only_at_enter(self):
        self.assertEqual(self.type(), [1])
        self.assertEqual((self.keys, self.box), (["Enter"], ""))
        self.assertNotIn("toolsTyped", self.get())

    def test_an_enter_that_tmux_reports_as_failed_is_a_doubt(self):
        self.deaf = True
        self.assertEqual(self.type(), [1])

    def test_our_text_is_taken_out_by_the_next_look(self):
        for at, left in (("pause", "/goal pause"), ("/goal", "/goal ")):
            with self.subTest(left):
                self.box, self.human, self.keys[:] = "", False, []
                self.leave(at)
                self.assertEqual((self.box, self.get()["toolsTyped"]), (left, {"pane": "%4", "text": left.strip()}))
                ap._untype("A", self.get())
                self.assertEqual((self.box, self.keys), (left, []), "somebody still types there")
                self.human = False
                r = self.get()
                r["toolsHalt"] = {"id": "x", "at": time.time(), "goal": "g1", "unsent": True}
                self.put(A=r)
                ap.goal_back("A")
                self.assertEqual((self.box, self.keys), ("", ["C-u"]))
                self.assertNotIn("toolsHalt", self.get(), "it never went out")
                self.assertNotIn("toolsTyped", self.get())
                self.assertEqual((self.type(), self.keys), ([1], ["C-u", "Enter"]), "and then it is typed once")

    def test_a_persons_text_is_neither_erased_nor_sent(self):
        for text in ("do this fi", "/goal pause it later", "/goal pau", "/go", "/goal"):
            with self.subTest(text):
                self.box, self.human, self.keys[:] = "", False, []
                self.leave("pause")
                self.box, self.human = text, False
                ap._untype("A", self.get())
                self.assertEqual((self.box, self.keys), (text, []))
                self.assertIn("toolsTyped", self.get(), "it can be ours with their edits, which they could undo")
                with mock.patch.object(ap.codex, "_poll", lambda check, seconds: check()):
                    self.assertEqual(self.type(), [])
                self.assertEqual((self.box, self.keys), (text, []))

    def test_a_note_from_another_pane_types_nothing(self):
        r = self.get()
        r["toolsTyped"], self.box = {"pane": "%3", "text": "/goal pause"}, "/goal pause"
        self.put(A=r)
        ap._untype("A", self.get())
        self.assertEqual((self.box, self.keys), ("/goal pause", []))
        self.assertNotIn("toolsTyped", self.get())

    def left_with_a_note(self, **halt):
        self.goal, self.words = ["active", "g1"], []

        def command(lane, row, word, until, look, out):
            self.words.append(word)
            self.goal[0] = until
            return True
        for p in (mock.patch.object(ap, "_goal", lambda lane, row: tuple(self.goal)), mock.patch.object(ap, "_goal_command", command)):
            p.start()
            self.addCleanup(p.stop)
        self.box = "/goal pause"
        self.put(A=dict(self.get(), toolsPending=None, toolsTyped={"pane": "%4", "text": "/goal pause"},
                        toolsHalt=dict({"id": "x", "at": time.time(), "goal": "g1", "unsent": True}, **halt)))

    def test_a_goal_that_a_person_stops_with_our_text_runs_again(self):
        self.left_with_a_note()
        self.human = True
        ap.goal_back("A")
        self.assertEqual((self.box, self.words), ("/goal pause", []))
        self.assertIn("toolsHalt", self.get(), "it can still be sent")
        self.human = False
        for text in ("/goal pausex", "/goal paus", "/goal xpause"):  # an edit, and nobody at the keys for a while
            self.box = text
            ap.goal_back("A")
            self.assertEqual((self.box, self.keys), (text, []))
            self.assertTrue(self.get()["toolsHalt"].get("unsent"), "they can undo it")
        self.box, self.goal[0] = "", "stopped"  # and so they did, and pressed Enter
        ap.tick()
        self.assertEqual(self.spawned, ["A"])
        ap.goal_back("A")
        self.assertEqual((self.words, self.goal[0]), (["resume"], "active"))
        self.assertFalse({"toolsHalt", "toolsTyped"} & set(self.get()))

    def test_a_stop_that_is_left_in_the_box_keeps_the_note(self):
        self.goal = ["active", "g1"]
        for p in (mock.patch.object(ap, "_goal", lambda lane, row: tuple(self.goal)), mock.patch.object(ap, "agreed", lambda *a: None),
                  mock.patch.object(ap, "_facts", lambda lane: {}), mock.patch.object(ap, "closeable", lambda *a: ("its turn is open", None))):
            p.start()
            self.addCleanup(p.stop)

        def shows(text):
            self.human = "pause" in text
            return text
        self.shows = shows
        ap._halt("A", ap._mark(self.get()))
        r = self.get()
        self.assertEqual((self.box, r["toolsPending"]["halted"], r["toolsPending"]["stops"]), ("/goal pause", None, 1))
        self.assertEqual((r["toolsTyped"]["text"], (r.get("toolsHalt") or {}).get("goal")), ("/goal pause", "g1"))

    def test_a_box_that_nobody_can_read_ends_after_five_looks(self):
        self.left_with_a_note()
        with mock.patch.object(ap.codex, "_draft", lambda pane: ("", False)):
            for n in range(5):
                self.assertIn("toolsHalt", self.get(), n)
                ap.goal_back("A")
        self.assertFalse({"toolsHalt", "toolsTyped"} & set(self.get()))
        self.assertEqual(len([x for x in self.to("ROUTE") if "may be stopped" in x]), 1)

    def test_our_text_that_a_persons_key_took_from_the_box_is_a_doubt(self):
        def shows(text):
            self.human = "pause" in text
            return text
        self.shows = shows
        real = ap.codex.own_text

        def late(pane, command):  # their Enter comes right after the try gave up
            self.box = ""
            return real(pane, command)
        with mock.patch.object(ap.codex, "own_text", late):
            self.assertEqual(self.type(), [1])

    def test_a_draft_that_was_cleared_again_is_no_doubt(self):
        self.shows = lambda text: text[:-1] if "pause" in text else text  # it never shows whole, and nobody is there
        self.assertEqual((self.type(), self.box, self.keys), ([], "", ["C-u"]))
        self.assertNotIn("toolsTyped", self.get())


class CodexGoalLoop(GoalLoop):
    """Issue #1175: the same rules for Codex, whose goal is stopped by /goal pause, typed while its turn is open."""
    LATE = (("do this first", None),)
    # only OpenCode's stop has a connection of its own, in a thread of its own
    test_an_answer_that_is_slow_or_an_error_is_no_failure = test_a_connection_that_nobody_can_tell_of_counts_as_sent = None

    def setUp(self):
        self.words = {"pause": ("halt", "paused"), "resume": ("resume", "active")}
        super().setUp()
        self.oc = {"cli": "codex"}
        home = os.path.join(self.dir, "codex")
        os.makedirs(os.path.join(home, "sessions"))
        open(os.path.join(home, "sessions", "rollout-ses_1.jsonl"), "w").close()
        for p in (mock.patch.dict(os.environ, {"CODEX_HOME": home}), mock.patch.object(ap, "_rows", lambda f: iter([r for m in self.messages for r in m])),
                  mock.patch.object(ap, "_codex_left", lambda *a: None), mock.patch.object(ap.codex, "_submit", self.typed),
                  mock.patch.object(ap.codex, "goal_row", lambda lane, sid, unread=None: unread if self.blind else self.status and (self.status, "x", self.which))):
            p.start()
            self.addCleanup(p.stop)
        self.put(A=self.row(more=dict(self.oc, mode="goal")))

    def said(self, text, kind=None, at=None):
        t = ap.mesh._iso_epoch("2026-01-01T00:00:00Z") + at if at is not None else time.time()
        r = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)), "metadata": {"client_authored": False}}
        turn = dict(r, payload={"type": "task_started", "turn_attribution": {"turn_trigger": "goal" if kind else "user"}})
        self.messages.append(([] if kind == "command" else [turn]) + [dict(r, payload={
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
            "internal_chat_message_metadata_passthrough": {"content_item_metadata": [{"provenance": {"type": "harness" if kind else "user"}}]}})])

    def unreadable(self):
        self.blind = True

    def goal_is(self, entry):
        self.blind = False
        self.status = entry and ("paused" if entry.get("stopped") else "complete" if entry.get("terminalState") else "active")
        self.which = (entry or {}).get("goalId")

    def goal(self):
        return {"paused": "stopped"}.get(self.status, self.status)

    def cannot_send(self, times=99):
        real, left = self.typed, [1] * times

        def typed(pane, command, wait, permitted, before_typing=lambda: None, running=False, entering=None):
            if not left:
                return real(pane, command, wait, permitted, before_typing, running, entering)
            left.pop()
            before_typing()
            raise RuntimeError("Codex did not display the typed slash command; cleared its partial Codex draft")
        return mock.patch.multiple(ap.codex, _submit=typed, take_out=lambda *a: True)

    def typed(self, pane, command, wait, permitted, before_typing=lambda: None, running=False, entering=lambda: None):
        self.assertTrue(permitted() and running)
        before_typing()
        entering()
        word, status = self.words[command.split()[1]]
        self.sent.append(word)
        if word not in self.deaf:
            self.said("User set goal status", "command")
            self.status = status
            if word == "resume":
                self.turn = "open"

    def others(self):
        def human():
            self.said("do this first")

        def into_its_turn():
            self.said("do this first")
            del self.messages[-1][0]

        def broken_off():
            self.messages.append([dict(self.messages[-1][0], payload={"type": "turn_aborted"})])
        return human, into_its_turn, broken_off

    def test_a_goal_that_was_over_before_is_not_started(self):
        for status in ("paused", "blocked", "complete", None):
            with self.subTest(status):
                self.sent.clear()
                self.opened.clear()
                self.turn, self.status = "idle", status
                self.put(A=self.row(more=dict(self.oc, mode="goal")))
                self.assertEqual(ap.run("A"), 0)
                self.assertEqual((self.status, self.sent, self.opened), (status, [], ["A"]))

    def test_a_goal_set_while_the_start_waits_for_the_box(self):
        self.noted()
        self.goal_is({"goalId": "g", "stopped": True})
        real = self.typed

        def later(*a, **k):
            self.goal_is({"goalId": "theirs", "stopped": True})
            return real(*a, **k)
        with mock.patch.object(ap.codex, "_submit", later), mock.patch.object(ap, "BACK_WAIT", 0.1):
            ap.goal_back("A")
            ap.goal_back("A")
        self.assertEqual((self.goal(), self.sent), ("stopped", []))
        self.assertNotIn("toolsHalt", self.get())

    def test_an_enter_that_a_new_session_drops_is_typed_again(self):
        real, lost = self.typed, []

        def drops(pane, command, *a, **k):
            if command == "/goal resume" and not lost:
                lost.append(1)
                raise RuntimeError("left unsent; " + ap.codex.CLEARED_OWN)
            return real(pane, command, *a, **k)
        with mock.patch.object(ap.codex, "_submit", drops):
            self.assertEqual(ap.run("A"), 0)
        self.assertEqual(lost, [1])
        self.runs()

    def test_a_command_of_the_open_turn_is_not_something_in_between(self):
        with mock.patch.object(ap, "_codex_left", lambda *a: "a command runs" if self.turn == "open" else None):
            self.assertEqual(ap.run("A"), 0)
        self.assertEqual((self.sent[0], self.opened), ("halt", ["A"]))
        self.runs()

    def test_a_command_that_outlives_the_turn_holds_the_close_up(self):
        with mock.patch.object(ap, "_codex_left", lambda *a: "a command runs"):
            ap.run("A")
        self.assertEqual((self.sent[0], self.opened), ("halt", []))
        self.runs()


if __name__ == "__main__":
    unittest.main()
