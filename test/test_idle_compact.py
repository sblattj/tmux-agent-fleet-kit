#!/usr/bin/env python3
"""Issue #1062: fleet idle-compact. Real tmux panes on a private server, stub CLIs (stubs/compactor) and made-up
transcripts. ready() makes a lane that IS compacted; each skip test changes one thing about it, so it goes red when its
rule is taken out."""
import contextlib
import fcntl
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from compact_loop_box import Box, jsonl  # noqa: E402

KIT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(KIT, "lib"))
import fleet_compact_loop as cl  # noqa: E402
import fleet_idle_compact as ic  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_move  # noqa: E402
import fleet_pause  # noqa: E402
import fleet_roles as roles  # noqa: E402
import fleet_schedule as sch  # noqa: E402

COMPACTOR = os.path.join(HERE, "stubs", "compactor")
ON = '[idle_compact]\nworker = "45m"\n'
IDLE = 3400  # seconds: past the 45m of ON, and its prompt cache is still there


def iso(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def rows_of(cli, at, tokens=150000, command="make test", text="do it"):
    """A prompt, one tool call and the context size, in the CLI's own transcript shape."""
    t = iso(at)
    if cli == "claude":
        return [{"type": "user", "timestamp": t, "message": {"role": "user", "content": text}},
                {"type": "assistant", "timestamp": t, "message": {
                    "role": "assistant", "usage": {"input_tokens": 10, "cache_read_input_tokens": tokens - 10},
                    "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]}},
                {"type": "user", "timestamp": t, "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}]
    if cli == "codex":
        return [{"type": "event_msg", "timestamp": t, "payload": {"type": "task_started"}},
                {"type": "event_msg", "timestamp": t, "payload": {"type": "user_message", "message": text}},
                {"type": "response_item", "timestamp": t, "payload": {
                    "type": "function_call", "name": "shell", "arguments": json.dumps({"command": command}), "call_id": "c"}},
                {"type": "event_msg", "timestamp": t, "payload": {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": tokens}}}},
                {"type": "event_msg", "timestamp": t, "payload": {"type": "task_complete"}}]
    if cli == "kiro":
        return [{"timestamp": t, "payload": p} for p in (
            {"type": "turn_start"}, {"type": "user", "content": [{"type": "text", "text": text}]},
            {"type": "tool_call", "toolName": "shell", "args": {"command": command}, "toolCallId": "k"},
            {"type": "session_metadata", "key": "contextUsage", "value": {"usagePercentage": tokens / 2000.0}},
            {"type": "turn_end"})]
    return [{"type": "USER_INPUT", "created_at": t, "status": "DONE", "content": AGY_PROMPT % text},
            {"type": "PLANNER_RESPONSE", "created_at": t, "status": "DONE", "content": "",
             "tool_calls": [{"name": "run_command", "args": {"CommandLine": command}}]},
            {"type": "PLANNER_RESPONSE", "created_at": t, "status": "DONE", "content": "done", "input_tokens": 1000,
             "cache_read_tokens": tokens - 1000}]


class Case(unittest.TestCase):
    def setUp(self):
        self.box = Box()
        self.addCleanup(self.box.close)
        self.box.env.update(FLEET_IDLE_COMPACT_POLL="0.1", FLEET_IDLE_COMPACT_WAIT="20", FLEET_WAKE_SPAWN="0",
                            FLEET_GOAL_REARM_SPAWN="0", FLEET_RESUME_DIALOG_AFTER="0", FLEET_DESK_GOAL="",
                            FLEET_IDLE_COMPACT_TAKE_BACK="1", FLEET_GOAL_REARM_SETTLE="0")
        env = mock.patch.dict(os.environ, self.box.env, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.setting(ON)

    def setting(self, text):
        with open(self.box.roles, "w") as fh:
            fh.write(text)

    def transcript(self, cli, sid):
        b = self.box.root
        return {"claude": os.path.join(b, "claude", "projects", "p", sid + ".jsonl"),
                "codex": os.path.join(b, "codex", "sessions", "2026", "rollout-x-%s.jsonl" % sid),
                "kiro": os.path.join(b, "kiro", "sessions", "w", sid, "messages.jsonl"),
                "agy": os.path.join(b, "agy", "antigravity-cli", "brain", sid, ".system_generated", "logs",
                                    "transcript.jsonl")}[cli]

    def ready(self, name="idle", cli="claude", stub=None, ago=IDLE, saved=3000, **kw):
        """A lane whose last work is AGO seconds back and whose goal file was written SAVED seconds back."""
        role = kw.pop("role", "worker")
        sid = "%08d-0000-4000-8000-000000000000" % (len(self.box.roster()) + 1)
        f = self.transcript(cli, sid)
        jsonl(f, rows_of(cli, time.time() - ago, **kw))
        os.utime(f, (time.time() - ago,) * 2)
        goal = os.path.join(self.box.work, name + ".goal.json")
        with open(goal, "w") as fh:
            fh.write("{}")
        os.utime(goal, (time.time() - saved,) * 2)
        self.box.lane(name, cli, sid, role=role, goalFile=goal)
        # the lane's own launch script, with the stub in place of its CLI
        script = os.path.join(self.box.state, "launch", name + ".sh")
        with open(script + ".new", "w") as fh:
            fh.write("exec python3 '%s' %s '%s'\n" % (COMPACTOR, stub or cli, f))
        os.replace(script + ".new", script)  # the pane's first bash may not have read it yet: an emptied file ends the pane
        pane = self.box.roster()[name]["pane"]
        try:
            self.box.tmux("respawn-pane", "-k", "-t", pane, "bash '%s'" % script)
            self.wait(lambda: ">" in self.box.tmux("capture-pane", "-p", "-t", pane), "the stub's prompt")
        except AssertionError:
            self.box.drop(name)  # the steps of one test share a fleet: a lane that never came up is not theirs
            raise
        if cli == "claude":
            self.status(sid, "idle", ago)
        return f

    def messages(self, at):
        """The OpenCode session: one prompt at AT, one tool call and an answer with the context size."""
        at = int(at * 1000)
        self.put("oc-messages.json", [
            {"info": {"role": "user", "time": {"created": at}, "model": {"providerID": "local", "modelID": "m"}},
             "parts": [{"type": "text", "text": "do it"}]},
            {"info": {"role": "assistant", "time": {"created": at, "completed": at},
                      "tokens": {"input": 1000, "output": 0, "cache": {"read": 149000, "write": 0}}},
             "parts": [{"type": "tool", "tool": "bash", "state": {
                 "status": "completed", "input": {"command": "make test"}, "time": {"start": at, "end": at}}}]}])

    def opencode(self, **screen):
        """ready() for OpenCode v1: its real idle screen, and a server that answers for it."""
        os.environ["XDG_DATA_HOME"] = os.path.join(self.box.root, "data")
        self.put("oc-desk.json", screen)
        self.messages(time.time() - IDLE)
        goal = self.put("idle.goal.json", {})
        os.utime(goal, (time.time() - 3000,) * 2)
        with contextlib.closing(socket.socket()) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.box.lane("idle", "opencode", "ses_idle", goalFile=goal, port=port)
        pane = self.box.roster()["idle"]["pane"]
        script = os.path.join(self.box.state, "launch", "idle.sh")
        with open(script, "w") as fh:
            fh.write("export FLEET_STATE='%s' XDG_DATA_HOME='%s'\nexec python3 '%s' --port %d\n" % (
                self.box.state, os.environ["XDG_DATA_HOME"], os.path.join(HERE, "stubs", "opencode-desk"), port))
        with open(os.path.join(HERE, "fixtures", "opencode_screens.json"), encoding="utf-8") as fh:
            shot = json.load(fh)["1.19.0"]["idle"]
        self.box.tmux("resize-window", "-t", pane, "-x", str(shot["width"]), "-y", str(shot["height"]))
        self.box.tmux("respawn-pane", "-k", "-t", pane, "bash '%s'" % script)
        self.wait(lambda: "\u2579" in self.box.tmux("capture-pane", "-p", "-t", pane), "the OpenCode screen")

    def asked(self):
        try:
            with open(os.path.join(self.box.state, "oc-summarize.jsonl")) as fh:
                return [json.loads(ln) for ln in fh]
        except OSError:
            return []

    def status(self, sid, st, ago):
        d = os.path.join(self.box.root, "claude", "sessions")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "%s.json" % sid[:8]), "w") as fh:
            json.dump({"sessionId": sid, "pid": os.getpid(), "status": st,
                       "statusUpdatedAt": int((time.time() - ago) * 1000)}, fh)

    def wait(self, cond, what, bound=20):
        end = time.time() + bound
        while not cond():
            self.assertLess(time.time(), end, "timed out waiting for " + what)
            time.sleep(0.05)

    def cmd(self, *args):
        p = subprocess.run([os.path.join(KIT, "bin", "fleet"), "idle-compact"] + list(args), env=dict(os.environ),
                           capture_output=True, text=True, timeout=120)
        self.assertNotIn("Traceback", p.stderr)
        return p.returncode, p.stdout + p.stderr

    def why(self, name="idle"):
        rc, out = self.cmd("--dry-run", "--json")
        self.assertEqual(rc, 0, out)
        return {r["name"]: r["why"] for r in json.loads(out.splitlines()[0])}[name]

    def typed(self, f):
        try:
            with open(f + ".typed") as fh:
                return fh.read().split("\n")[:-1]
        except OSError:
            return []

    def put(self, rel, doc):
        p = os.path.join(self.box.state, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(doc if isinstance(doc, str) else json.dumps(doc))
        return p

    def unread(self, name="idle"):
        with open(os.path.join(self.box.state, "inbox", name + ".jsonl"), "a") as fh:
            fh.write(json.dumps({"from": "ROUTE", "to": name, "text": "new work", "at": iso(time.time())}) + "\n")

    def add(self, f, rows):
        at = os.stat(f).st_mtime
        with open(f, "a") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        os.utime(f, (at, at))


class Off(Case):
    def test_absent_setting_does_nothing(self):
        f = self.ready()
        for text in ("", '[idle_compact_min_context]\ndefault = 20000\n', '[idle_compact]\nworker = "off"\n',
                     '[idle_compact]\nroute = "45m"\n'):
            self.setting(text)
            rc, out = self.cmd("tick")
            self.assertEqual((rc, out), (0, ""), text)
            self.assertIn("off: roles.toml [idle_compact] names no time", self.why())
        self.assertEqual(self.typed(f), [])
        self.setting("")
        self.assertFalse(sch.wanted("idle-compact"))
        self.assertFalse(sch.due("idle-compact", time.time() + 1e6))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sch.main(["status"])
        self.assertIn("tick-hooks", out.getvalue())
        self.assertNotIn("idle-compact", out.getvalue())
        self.assertEqual(roles.idle_compact_roles(), [])

    def test_absent_leaves_no_folder(self):
        self.ready()
        self.setting("")
        self.cmd("tick")
        self.assertFalse(os.path.exists(os.path.join(self.box.state, "idle-compact")))

    def test_the_schedule_runs_it_when_set(self):
        self.assertTrue(sch.wanted("idle-compact"))
        self.assertTrue(sch.due("idle-compact", time.time() + 1e6))

    def test_bad_values_are_refused(self):
        for bad in ('worker = "1m"', 'worker = "56m"', 'worker = "2h"', 'worker = 45', 'default = "45m"', 'nobody = "45m"'):
            self.setting("[idle_compact]\n%s\n" % bad)
            self.assertTrue(roles.load(warn=False)[2], bad)
            self.assertEqual(roles.idle_compact_roles(), [], bad)
        self.setting('[idle_compact]\nworker = "55m"\n')
        self.assertEqual(roles.idle_compact("worker"), (3300, 100000))
        self.setting(ON + "[idle_compact_min_context]\nworker = 50000\ndefault = 90000\n")
        self.assertIsNone(roles.load(warn=False)[2])
        self.assertEqual(roles.idle_compact("worker"), (2700, 50000))
        self.assertIsNone(roles.idle_compact("decide"))


class Compacts(Case):
    def run_one(self, cli):
        f = self.ready(cli=cli)
        self.assertIsNone(self.why())
        self.assertEqual(self.typed(f), [], "a dry run typed")
        rc, out = self.cmd("tick")
        self.assertIn("OK idle-compact idle: compacted (context was 150,000 tokens)", out)
        self.assertEqual(self.typed(f), ["/compact"])
        # agy: its newest row is the checkpoint, which no reader calls an idle turn, so it is skipped before that
        self.assertIn("can't tell whether a turn runs" if cli == "agy" else "already compacted since its last work", self.why())
        self.assertEqual(self.cmd("tick"), (0, ""))
        self.assertEqual(self.typed(f), ["/compact"])
        self.assertFalse(mesh.lane_parking("idle"))
        return f

    def test_claude(self):
        self.run_one("claude")

    def test_codex(self):
        self.run_one("codex")

    def test_kiro(self):
        self.run_one("kiro")

    def test_agy(self):
        self.run_one("agy")

    def unclear(self, press):
        """The typer pressed Enter and did not see it go: a slow screen may take it all the same."""
        def typer(pane, note, cli, still):
            self.assertTrue(still() and still())
            press(pane)
            return False, "Enter was not seen to submit in time, so it %s; the input was cleared" % mesh.MAYBE_SENT
        return mock.patch.object(mesh, "type_wake", typer)

    def test_an_enter_that_was_not_seen_but_went(self):
        f = self.ready()

        def press(pane):
            self.box.tmux("send-keys", "-t", pane, "-l", "/compact")
            self.box.tmux("send-keys", "-t", pane, "Enter")
        with self.unclear(press):
            self.assertEqual(ic.compact("idle", (2700, 100000)),
                             (True, "idle: compacted (context was 150,000 tokens)"))
        self.assertEqual(self.typed(f), ["/compact"])

    def test_an_enter_that_was_not_seen_and_did_not_go(self):
        f = self.ready(stub="edit")
        with self.unclear(lambda pane: self.box.tmux("send-keys", "-t", pane, "-l", "/compact")), \
                mock.patch.dict(os.environ, {"FLEET_IDLE_COMPACT_WAIT": "1"}):
            tried, line = ic.compact("idle", (2700, 100000))
        self.assertTrue(tried)
        self.assertIn("not confirmed: Enter was not seen", line)
        self.assertNotIn("/compact", self.box.tmux("capture-pane", "-p", "-t", self.box.roster()["idle"]["pane"]))
        self.assertIn("already tried since its last work", self.why())
        self.assertEqual(self.cmd("tick"), (0, ""))
        self.assertEqual(self.typed(f), [])

    def test_text_that_shows_after_the_last_look_is_cleared_by_the_next_run(self):
        f = self.ready(stub="edit")
        pane = self.box.roster()["idle"]["pane"]
        shown = lambda: "/compact" in self.box.tmux("capture-pane", "-p", "-t", pane)  # noqa: E731
        with mock.patch.object(mesh, "_box", lambda *a, **k: (None, None, None)), \
                mock.patch.dict(os.environ, {"FLEET_IDLE_COMPACT_TAKE_BACK": "0.2"}):
            self.assertFalse(ic.take_back(pane), "a box nobody could read is not known to be empty")
        for maybe in (True, False):
            def typer(pane, note, cli, still, maybe=maybe):
                self.assertTrue(still())
                self.box.tmux("send-keys", "-t", pane, "-l", "/compact")
                self.wait(shown, "the text")
                return False, mesh.MAYBE_SENT if maybe else "tmux: timeout after 15s"
            with mock.patch.object(mesh, "type_wake", typer), mock.patch.object(ic, "take_back", lambda pane: True), \
                    mock.patch.dict(os.environ, {"FLEET_IDLE_COMPACT_WAIT": "1"}):
                self.assertTrue(ic.compact("idle", (2700, 100000))[0])
            self.assertTrue(shown())
            self.assertEqual(self.cmd("tick"), (0, ""))
            self.assertFalse(shown(), "our /compact blocks every wake")
            self.assertFalse(ic.record("idle", self.box.roster()["idle"]["session_id"])["left"])
            self.assertEqual(self.typed(f), [])
            os.unlink(ic.record_path("idle"))

    def test_work_during_the_watch_is_no_idle_time(self):
        f = self.ready(stub="edit")
        at = []

        def work(pane):
            at.append(time.time() + 1)
            self.add(f, rows_of("claude", at[0]))
            self.status(self.box.roster()["idle"]["session_id"], "idle", -1)
        with self.unclear(work), mock.patch.dict(os.environ, {"FLEET_IDLE_COMPACT_WAIT": "2"}):
            self.assertIn("not confirmed", ic.compact("idle", (2700, 100000))[1])
        self.assertGreaterEqual(ic.facts()["idle"]["lastActive"], int(at[0]) - 1)

    def test_work_and_then_the_compact_is_no_idle_time(self):
        f = self.ready()
        at = []

        def press(pane):
            # rows carry whole seconds: in the second the compact began, the work would read as older than it
            pressed = int(time.time())
            self.wait(lambda: int(time.time()) > pressed, "the next second")
            at.append(time.time() + 0.1)
            self.add(f, rows_of("claude", at[0]))
            self.wait(lambda: time.time() > int(at[0]) + 1.1, "a later second")
            self.box.tmux("send-keys", "-t", pane, "-l", "/compact")
            self.box.tmux("send-keys", "-t", pane, "Enter")
        with self.unclear(press):
            self.assertIn("idle: compacted", ic.compact("idle", (2700, 100000))[1])
        self.status(self.box.roster()["idle"]["session_id"], "idle", 0)
        self.assertGreaterEqual(ic.facts()["idle"]["lastActive"], int(at[0]))

    def test_an_outbox_that_cannot_be_read(self):
        f = self.ready()
        d = os.path.join(mesh.state_dir(), "outbox")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "holds.json"), "w") as fh:
            fh.write("{")
        rc, out = self.cmd("tick")
        self.assertEqual((rc, out.count("\n")), (1, 1), out)
        self.assertIn("FAIL idle-compact: ", out)
        rc, out = self.cmd("--dry-run")
        self.assertEqual((rc, out.count("\n")), (1, 1), out)
        self.assertIn("FAIL idle-compact: ", out)
        self.assertEqual(self.typed(f), [])

    def test_opencode(self):
        self.opencode()
        self.assertIsNone(self.why())
        self.assertEqual(self.asked(), [], "a dry run asked for a compact")
        rc, out = self.cmd("tick")
        self.assertIn("OK idle-compact idle: compacted (context was 150,000 tokens)", out)
        self.assertEqual(self.asked(), [{"providerID": "local", "modelID": "m", "auto": False}])
        self.assertIn("already compacted since its last work", self.why())
        self.assertEqual(self.cmd("tick"), (0, ""))
        self.assertEqual(len(self.asked()), 1)

    def test_opencode_says_no(self):
        self.opencode(summarize="refuse")
        rc, out = self.cmd("tick")
        self.assertIn("not sent: its server answered HTTP 400", out)
        self.assertIn("already tried since its last work", self.why())
        self.assertEqual(self.cmd("tick"), (0, ""))
        self.assertEqual(len(self.asked()), 1)

    def test_opencode_typed_text(self):
        self.opencode(screen="typed")
        self.assertIsNotNone(self.why())
        self.assertEqual(self.cmd("tick"), (0, ""))
        self.assertEqual(self.asked(), [])

    def test_opencode_new_work_at_the_last_look(self):
        self.opencode()
        ask = ic.ask_opencode

        def work(entry, still, late):  # the rest still holds: old enough, saved. Only the work itself is newer
            self.messages(time.time() - 3000)
            os.utime(self.box.roster()["idle"]["goalFile"])
            return ask(entry, still, late)
        with mock.patch.object(ic, "ask_opencode", work), contextlib.redirect_stdout(io.StringIO()):
            ic.main(["tick"])
        self.assertEqual(self.asked(), [])
        self.assertEqual(ic.record("idle", "ses_idle"), {"session_id": "ses_idle"})

    def prompts(self):
        try:
            with open(os.path.join(self.box.state, "oc-prompts.jsonl")) as fh:
                return [json.loads(ln)["parts"][0]["text"] for ln in fh]
        except OSError:
            return []

    def late_prompt(self, **answer):
        """A prompt that lands after the last look, right before the request."""
        self.opencode()
        real = cl.http

        def http(port, path, body=None, timeout=5):
            if path.endswith("/summarize"):
                at, f = int(time.time() * 1000), os.path.join(self.box.state, "oc-messages.json")
                with open(f) as fh:
                    rows = json.load(fh)
                self.put("oc-messages.json", rows + [
                    {"info": {"role": "user", "time": {"created": at}}, "parts": [{"type": "text", "text": "paint it teal"}]},
                    {"info": dict({"role": "assistant", "time": {"created": at, "completed": at}}, **answer), "parts": []}])
            return real(port, path, body, timeout)
        return mock.patch.object(cl, "http", http)

    def test_opencode_prompt_cut_off_is_sent_again(self):
        with self.late_prompt(finish="tool-calls"):
            self.assertIn("idle: compacted", ic.compact("idle", (2700, 100000))[1])
        self.assertEqual(len(self.prompts()), 1)
        self.assertTrue(self.prompts()[0].endswith("paint it teal"))
        self.assertIs(ic.record("idle", "ses_idle")["owes"], False)
        self.cmd("tick")
        self.assertEqual(len(self.prompts()), 1, "sent twice")

    def test_opencode_answered_prompt_is_not_sent_again(self):
        with self.late_prompt(finish="stop"):
            self.assertIn("idle: compacted", ic.compact("idle", (2700, 100000))[1])
        self.assertEqual(self.prompts(), [])

    def test_opencode_cut_prompt_waits_out_a_pause(self):
        with self.late_prompt(finish="tool-calls"), mock.patch.object(mesh, "pause_hold", lambda n: "paused"):
            ic.compact("idle", (2700, 100000))
        self.assertEqual(self.prompts(), [])
        self.cmd("tick")
        self.assertEqual(len(self.prompts()), 1)
        self.cmd("tick")
        self.assertEqual(len(self.prompts()), 1)

    def test_opencode_late_error_ends_the_wait(self):
        self.opencode(summarize="late")  # the error comes after 3 s
        # the result reads the same once the bound is over, so the bound is far longer than a slow machine takes for the
        # rest (#1122: 18.01 s with a bound of 20), and a run shorter than it did not wait for it
        bound, start = 90, time.monotonic()
        with mock.patch.dict(os.environ, FLEET_IDLE_COMPACT_WAIT=str(bound)):
            self.assertIn("failed: its server answered HTTP 500", self.cmd("tick")[1])
        self.assertLess(time.monotonic() - start, bound, "it waited for the whole bound")

    def test_new_work_allows_the_next_one(self):
        f = self.run_one("claude")
        self.add(f, rows_of("claude", time.time() + 1))
        with mock.patch.object(ic.time, "time", lambda real=time.time: real() + IDLE):
            os.utime(self.box.roster()["idle"]["goalFile"], (time.time() + 5,) * 2)
            entry = self.box.roster()["idle"]
            self.assertIsNone(ic.why_not("idle", entry, ic.facts()["idle"], (2700, 100000))[0])

    def test_the_size_it_came_back_at_is_kept_once(self):
        f = self.run_one("claude")
        sid = self.box.roster()["idle"]["session_id"]
        rec = ic.record("idle", sid)
        ic.write_record("idle", dict(rec, quiet=time.time()))
        self.status(sid, "idle", -5)  # it did something after that
        self.cmd("tick")
        self.assertNotIn("back", ic.record("idle", sid), "there was no model call yet")
        for used in (62000, 70000):
            self.add(f, rows_of("claude", time.time(), tokens=used))
            self.cmd("tick")
            self.assertEqual(ic.record("idle", sid)["back"], 62000)
        with open(os.path.join(self.box.state, "log", "fleet.log")) as fh:
            self.assertEqual(fh.read().count("came back at 62,000 tokens (150,000 before the compact)"), 1)

    def test_the_size_is_given_up_after_another_compact(self):
        f = self.run_one("claude")
        sid = self.box.roster()["idle"]["session_id"]
        rec = ic.record("idle", sid)
        ic.write_record("idle", dict(rec, quiet=time.time()))
        self.add(f, [{"type": "system", "subtype": "compact_boundary", "timestamp": iso(time.time() + 3)}])
        self.add(f, rows_of("claude", time.time() + 4, tokens=62000))
        ic.came_back("idle", self.box.roster()["idle"], {"file": f, "lastActive": time.time() + 4})
        self.assertIsNone(ic.record("idle", sid)["back"])

    def test_opencode_messages_that_cannot_be_read_leave_the_prompt_owed(self):
        with mock.patch.object(ic.cl, "oc_messages", lambda e: None):
            self.assertFalse(ic.ask_again("idle", {"port": 1, "session_id": "s"}, 0))
            self.box.lane("idle", "opencode", "ses_idle", port=1)
            entry = self.box.roster()["idle"]
            ic.write_record("idle", {"session_id": entry["session_id"], "result": "compacted", "owes": True, "at": 0})
            with mock.patch.object(ic.mesh, "pause_hold", lambda n: "night"):
                ic.tidy("idle", entry)
            self.assertNotIn("tries", ic.record("idle", entry["session_id"]), "a pause is no failed try")
            for left in range(ic.TRIES, 0, -1):
                self.assertTrue(ic.record("idle", entry["session_id"])["owes"], left)
                ic.tidy("idle", entry)
            self.assertFalse(ic.record("idle", entry["session_id"])["owes"])

    def test_one_session_a_run(self):
        a, b = self.ready("one"), self.ready("two")
        self.cmd("tick")
        self.assertEqual((self.typed(a), self.typed(b)), (["/compact"], []))
        self.cmd("tick")
        self.assertEqual((self.typed(a), self.typed(b)), (["/compact"], ["/compact"]))

    def test_two_runs_at_once(self):
        f = self.ready()
        d = os.path.join(self.box.state, "idle-compact")
        os.makedirs(d)
        with open(os.path.join(d, ".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(self.cmd("tick"), (0, ""))
        self.assertEqual(self.typed(f), [])

    def test_a_lane_may_not_run_it(self):
        f = self.ready()
        with mock.patch.dict(os.environ, FLEET_ROLE="worker"):
            self.assertEqual(self.cmd("tick")[0], 1)
        self.assertEqual(self.typed(f), [])

    def test_failed_compact_is_not_tried_again(self):
        f = self.ready(stub="claudefail")
        self.assertIn("WARN idle-compact idle: failed: ", self.cmd("tick")[1])
        self.assertIn("already tried since its last work (failed", self.why())
        self.cmd("tick")
        self.assertEqual(self.typed(f), ["/compact"])

    def test_compact_that_never_ends(self):
        f = self.ready(stub="never")
        with mock.patch.dict(os.environ, FLEET_IDLE_COMPACT_WAIT="1"):
            self.assertIn("WARN idle-compact idle: not confirmed", self.cmd("tick")[1])
            self.assertIn("already tried", self.why())
            self.cmd("tick")
        self.assertEqual(self.typed(f), ["/compact"])
        self.assertFalse(mesh.lane_parking("idle"))

    def test_killed_half_way_is_not_tried_again(self):
        f = self.ready(stub="never")
        p = subprocess.Popen([sys.executable, os.path.join(KIT, "lib", "fleet_idle_compact.py"), "tick"],
                             env=dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.wait(lambda: self.typed(f), "the typed /compact")
        self.assertTrue(mesh.lane_parking("idle"), "the lane is not marked while it compacts")
        p.kill()
        p.wait()
        self.assertFalse(mesh.lane_parking("idle"), "a killed run holds the lane")
        self.assertIn("already tried since its last work (did not finish)", self.why())

    def test_a_killed_run_leaves_no_text_in_the_box(self):
        f = self.ready(stub="edit")
        pane = self.box.roster()["idle"]["pane"]
        code = ("import sys, time; sys.path.insert(0, %r); import fleet_idle_compact as ic, fleet_mesh as mesh\n"
                "real = mesh._deliver_text\n"
                "def late(*a):\n    real(*a); time.sleep(600)\n"
                "mesh._deliver_text = late\nic.main(['tick'])\n" % os.path.join(KIT, "lib"))
        p = subprocess.Popen([sys.executable, "-c", code], env=dict(os.environ), stdout=subprocess.DEVNULL)
        shown = lambda: "/compact" in self.box.tmux("capture-pane", "-p", "-t", pane)  # noqa: E731
        self.wait(shown, "the paste")
        p.kill()
        p.wait()
        self.assertTrue(shown())
        self.assertEqual(self.cmd("tick"), (0, ""))
        self.assertFalse(shown(), "the killed run's /compact blocks every wake")
        self.assertEqual(self.typed(f), [])
        self.assertIn("did not finish, tidied up", self.why())

    def test_tick_still_sees_an_idle_lane(self):
        """codex: its transcript's mtime is its activity, and the compact moves it."""
        f = self.ready(cli="codex")
        was = ic.facts()["idle"]["lastActive"]
        self.cmd("tick")
        self.assertGreater(os.stat(f).st_mtime, was + 3000)
        self.assertEqual(ic.facts()["idle"]["lastActive"], was)
        end = ic.record("idle", self.box.roster()["idle"]["session_id"])["quiet"]
        os.utime(f, (end + 5, end + 5))  # real work after it counts again
        self.assertEqual(ic.facts()["idle"]["lastActive"], int(end + 5))

    def test_the_loop_check_leaves_ours_out(self):
        f = self.ready(cli="codex")
        self.cmd("tick")
        lane = {"name": "idle", "session_id": self.box.roster()["idle"]["session_id"]}
        events = list(cl.codex_events(f))
        self.assertEqual(sum(e[0] == "compact" for e in events), 1)
        self.assertEqual(sum(e[0] == "compact" for e in cl.not_ours(lane, events)), 0)
        self.assertEqual(sum(e[0] == "compact" for e in cl.not_ours(dict(lane, session_id="other"), events)), 1)
        self.assertEqual([e for e in cl.not_ours(lane, [("compact", time.time() + 60)])][0][0], "compact")


class Skips(Case):
    """One rule each, on a lane that is compacted without it."""

    def setUp(self):
        super().setUp()
        self.f = self.ready()
        self.sid = self.box.roster()["idle"]["session_id"]
        self.assertIsNone(self.why())

    def skipped(self, why):
        self.assertIn(why, str(self.why()))
        self.cmd("tick")
        self.assertEqual(self.typed(self.f), [])

    def test_other_cli(self):
        self.box.patch("idle", cli="newcli")
        self.skipped("newcli can't be compacted from outside")

    def test_acp(self):
        self.box.patch("idle", transport="acp")
        self.skipped("an ACP lane")

    def test_decide_without_the_steer(self):
        e = dict(self.box.roster()["idle"], role="decide", cli="codex")
        self.assertIn("no steer", str(ic.why_not("idle", e, ic.facts()["idle"], (2700, 100000))[0]))

    def test_parked(self):
        e = dict(self.box.roster()["idle"], status="parked")
        self.assertIn("parked", ic.why_not("idle", e, ic.facts()["idle"], (2700, 100000))[0])

    def test_paused(self):
        self.put("pause.json", {"on": True, "since": iso(time.time()), "by": "human", "reason": "x", "phase": "paused",
                                "told": []})
        self.skipped("paused")

    def test_held(self):
        self.put("desks-off.json", {"IDLE": {}})
        with mock.patch.object(ic.mesh, "hold_reason", lambda to, e: "a CLI move is in progress"):
            self.assertIn("held: a CLI move", ic.why_not("idle", self.box.roster()["idle"], ic.facts()["idle"],
                                                        (2700, 100000))[0])

    def test_no_session_id(self):
        self.box.patch("idle", session_id=None)
        self.skipped("no live pane or session id")

    def test_dead_pane(self):
        self.box.tmux("kill-pane", "-t", self.box.roster()["idle"]["pane"])
        self.skipped("no live pane")

    def test_pane_of_another(self):
        with mock.patch.object(ic.mesh, "not_own_pane", lambda n, e: "the pane is another lane's"):
            self.assertIn("another lane's", ic.why_not("idle", self.box.roster()["idle"], ic.facts()["idle"],
                                                      (2700, 100000))[0])

    def test_being_parked(self):
        self.put("parking/idle", "%d park\n" % os.getpid())
        self.skipped("being parked")

    def test_other_session(self):
        self.put("../claude/sessions/%d.json" % os.getpid(), {"pid": os.getpid(), "sessionId": "another"})
        self.box.patch("idle", pid=os.getpid())
        self.skipped("runs another session")

    def test_open_turn(self):
        self.status(self.sid, "busy", IDLE)
        self.skipped("in the middle of a turn")

    def test_dialog(self):
        self.status(self.sid, "waiting", IDLE)
        self.skipped("a question or permission prompt is open")

    def test_unknown_turn(self):
        os.remove(os.path.join(self.box.root, "claude", "sessions", self.sid[:8] + ".json"))
        self.skipped("can't tell whether a turn runs")

    def test_background_command(self):
        self.status(self.sid, "shell", IDLE)
        self.skipped("a background command or Monitor runs")

    def test_unread(self):
        self.unread()
        self.skipped("unread messages")

    def test_owed_goal(self):
        with mock.patch.object(ic.mesh, "read_owed", lambda n: {"at": 1}):
            self.assertIn("typed back", ic.why_not("idle", self.box.roster()["idle"], ic.facts()["idle"],
                                                  (2700, 100000))[0])

    def test_not_idle_long_enough(self):
        self.status(self.sid, "idle", 600)
        self.skipped("idle for 10m of 45m")

    def test_transcript_says_newer_work(self):
        self.add(self.f, rows_of("claude", time.time() - 600))
        os.utime(self.box.roster()["idle"]["goalFile"])
        self.skipped("idle for 10m of 45m")

    def test_side_run(self):
        for kind, scan, row in (("side", "scan_sides", {"lane": "idle"}), ("browser-job", "scan_browser", {"lane": "idle"}),
                                ("publish", "_pushes", {}), ("move", "scan_commands", {}), ("command", "scan_commands", {})):
            item = dict({"kind": kind, "name": "idle", "what": "busy with %s" % kind, "block": True}, **row)
            got = (lambda *a, i=item: [i])
            with mock.patch.object(fleet_pause, scan, got):
                self.assertEqual(ic.why_not("idle", self.box.roster()["idle"], ic.facts()["idle"], (2700, 100000))[0],
                                 "busy with %s" % kind)

    def test_send_or_sign_in(self):
        for scan, kind in (("scan_outbox", "send"), ("scan_outbox", "hand-press"), ("scan_auth", "sign-in"), ("scan_auth", "auth-lock"),
                           ("scan_commands", "update"), ("scan_commands", "tmux-restart"), ("scan_commands", "restart")):
            with mock.patch.object(fleet_pause, scan,
                                   lambda k=kind: [{"kind": k, "name": "x", "what": "a " + k, "block": True}]):
                self.assertEqual(ic.fleet_wide(), "a " + kind)
                ic.tick()
        self.assertEqual(self.typed(self.f), [])
        self.assertIsNone(ic.fleet_wide())

    def test_while_a_restart_of_all_runs(self):
        """The record that fleet restart --all itself keeps, with a runner that lives and one that is gone."""
        p = os.path.join(mesh.state_dir(), "restart", "rolling.json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        run = subprocess.Popen(["sleep", "300"])
        try:
            with open(p, "w") as f:
                json.dump({"runner": {"pid": run.pid, "start": fleet_pause.start_of(run.pid)}, "lanes": {}}, f)
            self.assertIn("fleet restart --all is running", ic.fleet_wide())
            ic.tick()
            self.assertEqual(self.typed(self.f), [])
        finally:
            run.kill()
            run.wait()
        self.assertIsNone(ic.fleet_wide())

    def test_a_sign_in_that_starts_after_the_first_look(self):
        with mock.patch.object(ic, "fleet_wide", lambda: "a sign-in"):
            self.assertEqual(ic.compact("idle", (2700, 100000)), (False, "idle: a sign-in"))
        self.assertEqual(self.typed(self.f), [])

    def test_compact_already_queued(self):
        self.add(self.f, [{"type": "queue-operation", "operation": "enqueue", "content": "/compact",
                           "timestamp": iso(time.time())}])
        self.skipped("a compact is queued or running")

    def test_unreadable_transcript(self):
        with open(self.f, "w"):
            pass
        self.skipped("transcript can't be read")

    def test_compacted_by_someone_else(self):
        self.add(self.f, [{"type": "system", "subtype": "compact_boundary", "timestamp": iso(time.time() - 3000)}])
        self.skipped("already compacted since its last work")

    def test_context_unknown(self):
        jsonl(self.f, rows_of("claude", time.time() - IDLE)[:1])
        self.skipped("context size can't be read")

    def test_small_context(self):
        self.setting(ON + "[idle_compact_min_context]\nworker = 160000\n")
        self.skipped("context 150,000 tokens, under 160,000")

    def test_prompt_cache_gone(self):
        """However long ago it was: a compact now costs more than it saves."""
        at = time.time() - 3700
        jsonl(self.f, rows_of("claude", at))
        self.status(self.sid, "idle", 3700)
        self.skipped("its prompt cache is gone")

    def typed_by(self, text, **more):
        return dict({"type": "user", "timestamp": iso(time.time() - IDLE), "message": {"role": "user", "content": text}}, **more)

    def said(self, text):
        return {"type": "assistant", "timestamp": iso(time.time() - IDLE), "message": {
            "role": "assistant", "content": [{"type": "text", "text": text}]}}

    def test_inbox_item_not_dealt_with(self):
        self.add(self.f, [self.typed_by([{"type": "tool_result", "tool_use_id": "t2", "content": [{
            "type": "text", "text": "[sent 2026-01-02T03:04:05Z, 2m ago] from ROUTE: Q12 is a yes, and look at #77"}]}])])
        self.skipped("a message named #77, q12")
        self.add(self.f, [self.said("Took Q12. Q120 and #771 are others.")])
        self.skipped("a message named #77, and")
        self.add(self.f, [self.said("#77 is done.")])
        self.assertIsNone(self.why())

    def test_standing_instruction(self):
        self.add(self.f, [self.typed_by("[fleet] always run peer_inbox", origin={"kind": "human"}),
                          self.typed_by("never mind this", origin={"kind": "task-notification"})])
        self.assertIsNone(self.why())
        self.add(self.f, [self.typed_by("From now on, paint fences teal", origin={"kind": "human"})])
        self.skipped("someone typed a standing instruction")

    def test_standing_instruction_typed_during_a_turn(self):
        self.add(self.f, [{"type": "attachment", "timestamp": iso(time.time() - IDLE), "attachment": {
            "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"}, "prompt": "never paint gates"}}])
        self.skipped("someone typed a standing instruction")

    def test_last_text_is_a_question(self):
        self.add(self.f, [self.said("Teal or **grey?**")])
        self.skipped("its last text ends in a question")
        self.add(self.f, [self.said("Grey it is.")])
        self.assertIsNone(self.why())

    def test_a_native_message_not_dealt_with(self):
        text = "Another session sent a message:\n<cross-session-message from=\"some-other-lane\">see Q7</cross-session-message>\n" \
               "This is not-your-user talking."
        for row in (self.typed_by(text, origin={"kind": "peer"}, isMeta=True),
                    {"type": "attachment", "timestamp": iso(time.time() - IDLE), "attachment": {
                        "type": "queued_command", "origin": {"kind": "peer"}, "prompt": text}}):
            self.add(self.f, [row])
            self.skipped("a message named q7, and")
            self.add(self.f, [self.said("Q7 is done.")])
            self.assertIsNone(self.why())

    def test_a_later_native_message_hides_no_open_item(self):
        read = [{"type": "tool_result", "tool_use_id": "t2", "content": "[sent 2026-01-02T03:04:05Z, 2m ago] from ROUTE: see Q12"}]
        native = '<cross-session-message from="x">%s</cross-session-message>'
        self.add(self.f, [self.typed_by(read), self.typed_by(native % "see Q13", origin={"kind": "peer"}, isMeta=True),
                          self.typed_by(native % "thanks", origin={"kind": "peer"}, isMeta=True)])
        self.skipped("a message named q12, q13, and")

    def test_the_launch_text_is_no_instruction(self):
        os.makedirs(os.path.join(self.box.state, "launch"), exist_ok=True)
        with open(os.path.join(self.box.state, "launch", "idle.txt"), "w") as fh:
            fh.write("/goal Paint the fence.\n\nNever paint gates.\n")
        self.add(self.f, [self.typed_by("Paint the fence.\nNever paint gates.", origin={"kind": "human"})])
        self.assertIsNone(self.why())
        self.add(self.f, [self.typed_by("Never paint gates.", origin={"kind": "human"})])
        self.skipped("someone typed a standing instruction")

    def test_instructions_in_other_places(self):
        for text, more in (("<command-name>/x</command-name><command-args>always ask first</command-args>", {}),
                           ("[sent 2026-01-02T03:04:05Z, 2m ago] from ROUTE: hello\nalways ask first",
                            {"origin": {"kind": "human"}})):
            self.assertTrue(ic.measure(ic.claude([self.typed_by(text, **more)]))["rule"], text)

    def test_one_odd_row(self):
        """It is that session's trouble only: skipped, and the tick goes on to the others."""
        self.add(self.f, [{"type": "assistant", "timestamp": iso(time.time() - IDLE), "message": {"content": [
            {"type": "tool_use", "id": ["odd"], "name": "mcp__fleet__decision_answer", "input": {}}]}}])
        self.skipped("transcript")
        self.assertEqual(self.cmd("tick")[0], 0)
        ic.write_record("idle", {"session_id": self.sid, "work": None, "at": "odd"})
        with mock.patch.object(ic, "why_not", side_effect=TypeError("odd")), mock.patch("builtins.print") as said:
            self.setting(ON)
            self.assertEqual(ic.dry_run(), 0)
        self.assertIn("it could not be checked", said.call_args[0][0])
        os.unlink(ic.record_path("idle"))
        with mock.patch.object(ic, "tidy", side_effect=KeyError("odd")), \
                mock.patch.object(ic, "why_not", side_effect=TypeError("odd")), \
                mock.patch.object(ic, "came_back", side_effect=TypeError("odd")):
            self.setting(ON)
            self.assertEqual(ic.tick(), 0)

    def test_a_native_message_is_work(self):
        self.add(self.f, [dict(self.typed_by("Another session sent a message", origin={"kind": "peer"}, isMeta=True),
                               timestamp=iso(time.time() - 600))])
        os.utime(self.box.roster()["idle"]["goalFile"])
        self.skipped("idle for 10m of 45m")

    def test_state_not_saved(self):
        os.utime(self.box.roster()["idle"]["goalFile"], (time.time() - IDLE - 600,) * 2)
        self.skipped("older than its last work")
        p = self.put("handoff/idle.md", "Was: idle\nYou are taking over")  # the kit's own excerpt proves nothing
        self.skipped("older than its last work")
        self.put("handoff/idle.md", "state")  # one the lane wrote does
        self.assertIsNone(self.why(), p)

    def test_a_passed_goal_wait_counts_as_saved(self):
        goal = self.box.roster()["idle"]["goalFile"]
        old = time.time() - IDLE - 600
        os.utime(goal, (old, old))
        mark = {"lane": "idle", "goal": goal, "goalMtime": os.stat(goal).st_mtime}
        self.put("goal-wait/idle.json", dict(mark, goalMtime=old - 60))  # the goal file was edited after that wait
        self.skipped("older than its last work")
        self.put("goal-wait/idle.json", dict(mark, goal=goal + ".other"))
        self.skipped("older than its last work")
        p = self.put("goal-wait/idle.json", mark)
        os.utime(p, (old, old))  # the wait came before the last work
        self.skipped("older than its last work")
        os.utime(p)
        self.assertIsNone(self.why())

    def test_human_at_the_pane(self):
        with mock.patch.object(ic.mesh, "human_active", lambda pane, quiet=None: quiet == 60):
            self.assertIn("someone is at its pane", ic.why_not("idle", self.box.roster()["idle"], ic.facts()["idle"],
                                                              (2700, 100000))[0])

    def test_typed_text(self):
        pane = self.box.roster()["idle"]["pane"]
        self.box.tmux("send-keys", "-t", pane, "-l", "half a thought")
        self.wait(lambda: "half a thought" in self.box.tmux("capture-pane", "-p", "-t", pane), "the draft")
        self.skipped("text in its input box")
        self.assertIn("half a thought", self.box.tmux("capture-pane", "-p", "-t", pane))

    def test_screen_that_is_no_prompt(self):
        self.box.tmux("copy-mode", "-t", self.box.roster()["idle"]["pane"])
        self.skipped("copy mode")

    def test_transcript_lost_before_the_count(self):
        """Without a count from before, a compact could never be told from none: nothing is typed, nothing recorded."""
        real = ic.lifecycle
        with mock.patch.object(ic, "lifecycle", lambda *a: dict(count=-1, fails=0, why="") if a[0] == "compact-state"
                               else real(*a)):
            done, why = ic._compact("idle", (2700, 100000))
        self.assertFalse(done, why)
        self.assertIn("transcript can't be read", why)
        self.assertEqual(self.typed(self.f), [])
        self.assertFalse(os.path.exists(os.path.join(self.box.state, "idle-compact", "idle.json")))

    def test_dry_run_presses_no_key(self):
        """restart_idle answers agy's feedback survey with a key; a dry run only reports it."""
        pressed = []
        with mock.patch.object(ic.mesh, "_read_screen", lambda pane: ("\n".join(mesh.AGY_SURVEY), 0)), \
                mock.patch.object(ic.mesh, "restart_idle", lambda *a: pressed.append(a) or (True, None)):
            self.assertEqual(ic.look("%1", "idle", "agy", True), (False, mesh.AGY_SURVEY_WHY))
            self.assertEqual(pressed, [])
            self.assertEqual(ic.look("%1", "idle", "agy", False), (True, None))

    def test_command_under_way(self):
        with fleet_move.lane_lock("idle"):
            tried, line = ic.compact("idle", (2700, 100000))
        self.assertFalse(tried, line)
        self.assertEqual(self.typed(self.f), [])


class LastLook(Case):
    """Something changes between the first look and the Enter."""

    def setUp(self):
        super().setUp()
        self.f = self.ready(stub="edit")
        self.pane = self.box.roster()["idle"]["pane"]

    def screen(self):
        return self.box.tmux("capture-pane", "-p", "-t", self.pane)

    def test_message_before_the_paste(self):
        real = mesh.type_wake

        def late(*a, **k):
            self.unread()
            return real(*a, **k)
        with mock.patch.object(mesh, "type_wake", late):
            tried, line = ic.compact("idle", (2700, 100000))
        self.assertEqual((tried, line), (False, "idle: unread messages"))
        self.assertEqual(self.typed(self.f), [])
        self.assertEqual(mesh.unread_count("idle"), 1)
        self.assertNotIn("work", ic.record("idle", self.box.roster()["idle"]["session_id"]))

    def after_paste(self, act):
        real, hit = mesh._deliver_text, []

        def late(pane, note, paste):
            got = real(pane, note, paste)
            self.wait(lambda: "/compact" in self.screen(), "the paste")
            hit.append(act())
            return got
        with mock.patch.object(mesh, "_deliver_text", late):
            got = ic.compact("idle", (2700, 100000))
        self.assertEqual(len(hit), 1)
        self.assertEqual(self.typed(self.f), [])
        return got

    def test_message_after_the_paste(self):
        tried, line = self.after_paste(self.unread)
        self.assertEqual((tried, line), (True, "idle: not sent: unread messages"))
        self.assertNotIn("/compact", self.screen())
        self.assertEqual(mesh.unread_count("idle"), 1)

    def test_new_work_after_the_paste(self):
        def work():
            self.add(self.f, rows_of("claude", time.time() - 3000))
            os.utime(self.box.roster()["idle"]["goalFile"])
        self.assertIn("not sent: new work", self.after_paste(work)[1])

    def test_a_key_after_the_paste(self):
        def key():
            self.box.tmux("send-keys", "-t", self.pane, "-l", " wait")
            self.wait(lambda: "/compact wait" in self.screen(), "the key")
        self.after_paste(key)
        self.assertIn("/compact wait", self.screen(), "someone's own text was cleared")

    def test_a_key_during_the_last_look(self):
        real, n = ic.facts, []

        def slow(*a):
            n.append(1)
            if len(n) == 3:  # the first look, before the paste, before the Enter
                self.box.tmux("send-keys", "-t", self.pane, "-l", " wait")
                self.wait(lambda: "/compact wait" in self.screen(), "the key")
            return real()
        with mock.patch.object(ic, "facts", slow):
            self.assertIn("something else was typed", ic.compact("idle", (2700, 100000))[1])
        self.assertEqual(self.typed(self.f), [])

    def test_a_look_that_fails_after_the_paste(self):
        for err in (OSError("cannot verify pane ownership"), subprocess.TimeoutExpired("x", 300)):
            real, n = ic.facts, []

            def broken(*a):
                n.append(1)
                if len(n) == 3:
                    raise err
                return real()
            with mock.patch.object(ic, "facts", broken):
                tried, line = ic.compact("idle", (2700, 100000))
            self.assertIn("not sent: could not look again", line)
            self.assertNotIn("/compact", self.screen())
            self.assertEqual(self.typed(self.f), [])
            os.unlink(ic.record_path("idle"))

    def test_a_paste_drawn_late_is_taken_back(self):
        """The typer saw no text and gave up; the CLI draws it a moment later."""
        def typer(pane, note, cli, still):
            self.assertTrue(still())
            self.unread()
            self.assertFalse(still())
            draw = threading.Timer(0.4, self.box.tmux, ("send-keys", "-t", self.pane, "-l", "/compact"))
            draw.start()
            self.addCleanup(draw.join)
            return False, "nothing drawn"
        cleared, real = [], mesh._clear_ours
        with mock.patch.object(mesh, "type_wake", typer), \
                mock.patch.object(mesh, "_clear_ours", lambda *a, **k: cleared.append(real(*a, **k))):
            ic.compact("idle", (2700, 100000))
        self.assertEqual(cleared, [True])
        self.assertNotIn("/compact", self.screen())


AGY_PROMPT = "<USER_REQUEST>\n%s\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nNever mind the time.\n</ADDITIONAL_METADATA>"


def in_chat(cli, who, text):
    """One row per CLI, in its own shape: a tool's output ("tool"), a prompt ("user") or an answer ("text")."""
    if cli == "claude":
        body = {"tool": [{"type": "tool_result", "tool_use_id": "x", "content": text}], "user": text,
                "text": [{"type": "text", "text": text}]}[who]
        return {"type": "assistant" if who == "text" else "user", "timestamp": iso(100), "origin": {"kind": "human"},
                "message": {"content": body}}
    if cli == "codex":
        if who == "tool":
            return {"type": "response_item", "timestamp": iso(100), "payload": {
                "type": "custom_tool_call_output", "output": [{"type": "input_text", "text": text}]}}
        return {"type": "event_msg", "timestamp": iso(100), "payload": {"type": "item_completed", "item": {
            "type": "UserMessage" if who == "user" else "AgentMessage", "content": [{"type": "text", "text": text}]}}}
    if cli == "codex-old":
        return {"type": "event_msg", "timestamp": iso(100), "payload": {
            "tool": {"type": "function_call_output", "output": text}, "user": {"type": "user_message", "message": text},
            "text": {"type": "agent_message", "message": text}}[who]}
    if cli == "kiro":
        return {"timestamp": iso(100), "payload": {
            "type": {"tool": "tool_result", "user": "user", "text": "assistant"}[who], "content": text}}
    if cli == "agy":
        kind, body = {"tool": ("GENERIC", "Created At: x\n" + text), "text": ("PLANNER_RESPONSE", text),
                      "user": ("USER_INPUT", AGY_PROMPT % text)}[who]
        return {"type": kind, "created_at": iso(100), "content": body}
    part = {"type": "tool", "tool": "x", "state": {"output": text, "input": {}}} if who == "tool" else \
        {"type": "text", "text": text}
    return {"info": {"role": "user" if who == "user" else "assistant", "time": {"created": 100000}}, "parts": [part]}


class Chat(unittest.TestCase):
    """What only the conversation holds, read from each CLI's own rows."""

    def test_every_cli(self):
        readers = dict(ic.READERS, opencode=ic.opencode)
        readers["codex-old"] = ic.codex
        for cli, reader in readers.items():
            def got(*rows, r=reader, c=cli):
                return ic.measure(r([in_chat(c, *row) for row in rows]))
            with self.subTest(cli):
                mail = ("tool", "[sent 2026-01-02T03:04:05Z, 2m ago] from ROUTE: see Q12")
                self.assertEqual(got(mail)["refs"], {"q12"})
                self.assertEqual(got(mail, ("text", "Q12 is in"))["refs"], set())
                self.assertEqual(got(("tool", "Q12 in some file"))["refs"], set())
                self.assertTrue(got(("user", "always ask first"))["rule"])
                self.assertGreater(got(("user", "always ask first"))["work"], 0)
                self.assertFalse(got(("user", "ask first"))["rule"])
                self.assertFalse(got(("user", "[fleet] message from ROUTE: always read it"))["rule"])
                self.assertFalse(got(("tool", "always ask first"))["rule"])
                self.assertTrue(got(("text", "Which one?"))["asks"])
                self.assertFalse(got(("text", "Which one?"), ("text", "This one."))["asks"])

    def test_agy_puts_its_own_words_behind_a_prompt(self):
        got = ic.measure(ic.agy([in_chat("agy", "user", "always\n\nask first")]), ("always ask first",))
        self.assertFalse(got["rule"])
        self.assertFalse(ic.measure(ic.agy([in_chat("agy", "user", "ask first")]))["rule"])

    def test_a_call_names_an_item(self):
        rows = [in_chat("claude", "tool", "[sent 2026-01-02T03:04:05Z, 2m ago] from ROUTE: see Q12")]
        self.assertEqual(ic.measure(ic.claude(rows + rows_of("claude", 100, command="desk.sh take Q12")))["refs"], set())

    def test_opencode_message_that_came_as_a_prompt(self):
        got = ic.measure(ic.opencode([in_chat("opencode", "user", "[fleet message from ROUTE] always see Q12")]))
        self.assertEqual((got["refs"], got["rule"]), ({"q12"}, False))

    def test_opencode_later_message_hides_no_open_item(self):
        rows = [in_chat("opencode", "user", "[fleet message from paint-the-fence] " + t) for t in ("see Q12", "thanks")]
        self.assertEqual(ic.measure(ic.opencode(rows))["refs"], {"q12"})
        rows += [in_chat("opencode", "tool", "[sent 2026-01-02T03:04:05Z, 2m ago] from ROUTE: see Q13")]
        self.assertEqual(ic.measure(ic.opencode(rows))["refs"], {"q12", "q13"})
        rows += [in_chat("opencode", "text", "Q12 and Q13 are in")]
        self.assertEqual(ic.measure(ic.opencode(rows))["refs"], set())
        cut = [in_chat("opencode", "user", "[fleet message from ROUTE always see Q12")]  # a header with no end
        got = ic.measure(ic.opencode(cut))
        self.assertEqual((got["refs"], got["rule"]), ({"q12"}, False))

    def test_a_compact_starts_over(self):
        rows = [in_chat("claude", "tool", "[sent 2026-01-02T03:04:05Z, 2m ago] from ROUTE: see Q12"),
                in_chat("claude", "user", "always ask first"), in_chat("claude", "text", "Which one?"),
                {"type": "system", "subtype": "compact_boundary", "timestamp": iso(200)}]
        got = ic.measure(ic.claude(rows))
        self.assertEqual((got["refs"], got["rule"], got["asks"]), (set(), False, False))


class Kinds(unittest.TestCase):
    def test_calls(self):
        for want, tool, given in (
                ("report", "mcp__fleet__peer_send", {"to": "ROUTE"}), ("report", "SendMessage", {}),
                ("report", "Bash", {"command": 'fleet-goal check g.json && echo "GATE G1 PASS"'}),
                ("report", "Bash", {"command": 'fleet-goal close g.json --report "paths: src/a.py"'}),
                ("work", "Bash", {"command": "make"}), ("work", "Bash", {"command": "echo x > notes.txt"}),
                ("work", "Bash", {"command": 'echo "$(make)"'}), ("work", "Bash", {"command": "echo a & make"}),
                ("work", "Edit", {"file_path": "a"}), ("work", "mcp__fleet__peer_inbox", {}),
                ("desk-write", "Bash", {"command": 'fleet decisions desk answer Q1 "a"'}),
                ("desk-write", "Bash", {"command": "bash /x/desk.sh take Q1 && fleet decisions queue --receipt"}),
                ("desk-write", "Bash", {"command": 'fleet decisions queue input --shown R -- "1a"'}),
                ("desk-write", "Bash", {"command": "for q in Q4 Q5; do fleet decisions overtaken $q --reason x; done"}),
                ("work", "Bash", {"command": "for q in Q4 Q5; do make $q; done; fleet decisions take Q4"}),
                ("desk-read", "Bash", {"command": "fleet decisions ll"}),
                ("desk-read", "Bash", {"command": "fleet decisions queue --receipt"}),
                ("work", "Bash", {"command": "desk.sh open; make"}),
                ("desk-write", "Bash", {"command": "fleet decisions desk take Q1 2>&1 | cut -c1-200 | grep -E 'a|b' || true"}),
                ("work", "Bash", {"command": """echo "it's done" && make deploy && echo "that's it\""""}),
                ("work", "Bash", {"command": """echo "it's $(make) it's\""""}),
                ("work", "Bash", {"command": """echo "don't stop"; git commit -am wip; echo "it's in\""""}),
                ("work", "Bash", {"command": """fleet decisions take Q1 --note "a person's pick"; make; echo "that's all\""""}),
                ("report", "Bash", {"command": """echo "it's done" && echo 'a "b" $(c)' && echo it\\'s"""}),
                ("work", "Bash", {"command": "echo it's"}), ("work", "Bash", {"command": "echo $'\\''; make; echo \\'"}),
                ("work", "Bash", {"command": "make 2>&1 | tail -3"}), ("work", "Bash", {"command": "echo a | sh"}),
                ("work", "Bash", {"command": "fleet decisions ll | tail -3 > f"}),
                ("work", "Bash", {"command": "echo a || grep b notes.txt"}),
                ("work", "shell", json.dumps({"command": ["bash", "-lc", "make"]})),
                # codex's exec: a script around the tools
                ("report", "exec", 'text(await tools.exec_command({cmd:"fleet-goal check g.json && echo \\"GATE G1 PASS\\""}))\n'),
                ("report", "exec", "text(await tools.exec_command({cmd:`fleet-goal wait g.json`, workdir:\"/x\"}))"),
                ("report", "exec", 'text(await tools.mcp__fleet_mesh__peer_send({to:"ROUTE", text:"done"}))'),
                ("work", "exec", 'text(await tools.exec_command({cmd:"make"}))'),
                ("work", "exec", "text(await tools.exec_command({cmd:`echo ${await x()}`}))"),
                ("work", "exec", 'await tools.exec_command({cmd:"make"}); text(await tools.peer_send({to:"R"}))'),
                ("work", "exec", 'text(await tools.exec_command({cmd:"echo a"}));text(await tools.exec_command({cmd:"make"}))')):
            self.assertEqual(ic.kind_of(tool, given), want, (tool, given))

    def test_decide_has_to_write_after_what_came_in(self):
        def saved(*events):
            with mock.patch.dict(os.environ, FLEET_STATE="/nonexistent"):
                return ic.is_saved("DECIDE", {"role": "decide", "goalFile": __file__}, ic.measure(events))
        call = ("call", 20, "Bash", {"command": "desk.sh answer Q1 a"}, "w")
        read = ("call", 30, "Bash", {"command": "fleet decisions ll"})
        ok = ("result", "w", True)
        self.assertTrue(saved(("in", 10), call, ok))
        self.assertTrue(saved(("in", 10), call, ok, read))
        self.assertFalse(saved(("in", 10), call), "a write without a result counts as saved")
        self.assertFalse(saved(("in", 10), call, ("result", "w", False)), "a failed write counts as saved")
        self.assertFalse(saved(("in", 10), call, ("result", "other", True)))
        self.assertFalse(saved(("in", 10), read), "an answer DECIDE only looked at counts as saved")
        self.assertFalse(saved(("in", 10), call, ok, ("in", 25)))
        self.assertFalse(saved(("in", 10), call, ok, ("in", 25), read))

    def test_a_desk_write_has_to_say_it_wrote(self):
        t = "2026-01-01T00:00:00Z"
        for want, error, said in ((True, False, "OK Q1 answered"), (True, False, [{"type": "text", "text": "x\nOK Q1"}]),
                                  (False, True, "OK Q1"), (False, False, "FAIL Q1 is locked"),
                                  (False, False, "OK Q1\nFAIL Q2 is locked"), (False, False, "usage: answer Q a"),
                                  (False, False, "")):
            rows = [{"type": "assistant", "timestamp": t, "message": {"content": [
                        {"type": "tool_use", "id": "w", "name": "Bash", "input": {"command": "desk.sh answer Q1 a"}}]}},
                    {"type": "user", "timestamp": t, "message": {"content": [
                        {"type": "tool_result", "tool_use_id": "w", "is_error": error, "content": said}]}}]
            self.assertEqual(ic.measure(ic.claude(rows))["desk"] > 0, want, (error, said))

    def test_an_answer_given_as_a_slash_command_came_in(self):
        t = "2026-01-01T00:00:00Z"
        for text in ("<command-message>decide</command-message>\n<command-name>/decide</command-name>\n"
                     "<command-args>2b, hold 3</command-args>",
                     "<command-name>/compact-notes</command-name><command-args>1a</command-args>"):
            got = ic.measure(ic.claude([{"type": "user", "timestamp": t, "message": {"content": text}}]))
            self.assertGreater(got["owed"], 0, text)

    def test_what_the_kit_writes_is_no_work(self):
        t = "2026-01-01T00:00:00Z"
        rows = [{"type": "user", "timestamp": t, "message": {"content": x}} for x in (
            "<command-name>/compact</command-name>", "<command-message>goal</command-message>\n<command-name>/goal</command-name>", "<local-command-stdout>Compacted</local-command-stdout>")]
        rows += [{"type": "user", "timestamp": t, "isCompactSummary": True, "message": {"content": "summary"}},
                 {"type": "user", "timestamp": t, "isMeta": True, "message": {"content": "note"}}]
        self.assertEqual(ic.measure(ic.claude(rows))["work"], 0)
        self.assertGreater(ic.measure(ic.claude([{"type": "user", "timestamp": t, "message": {"content": "hi"}}]))["work"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
