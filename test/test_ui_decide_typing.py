#!/usr/bin/env python3
# own-tmux: the ui harness's stub tmux, and one real server on a socket of its own in the test's own dir
"""Typing into the decisions desk from the page is off by default; answers to calls still go through
(lib/fleet_ui_decide_typing.py, lib/fleet_ui_input.py, docs/ui/api-v1.md "Input").
Run: python3 -m unittest test.test_ui_decide_typing -v"""
import contextlib
import ast
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import LIB, ROOT, UiCase, clean_env  # noqa: E402
import fleet_ui_api  # noqa: E402
import fleet_ui_calls  # noqa: E402
import fleet_ui_decide_typing as typing  # noqa: E402
import fleet_ui_hold as hold  # noqa: E402
import fleet_ui_input as ui_input  # noqa: E402

WRITES = ("send-keys", "set-buffer", "paste-buffer")
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
OFF = (403, "decide_typing_off")


class Base(UiCase):
    def writes(self):
        return [a for a in self.tmux_calls() if a and a[0] in WRITES]

    def roster(self, change=None):
        path = os.path.join(self.state, "roster.json")
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
        if change:
            change(rows)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(rows, f)
        return rows

    def panes_are(self, change):
        d = self.panes()
        change(d)
        with open(self.panes_file, "w", encoding="utf-8") as f:
            json.dump(d, f)

    def switch(self, text):
        with open(os.path.join(self.state, typing.FILE), "w", encoding="utf-8") as f:
            f.write(text)

    def post(self, path, body):
        status, out, _ = fleet_ui_api.dispatch("POST", path, {}, body, self.ctx())
        return status, out.get("error"), out.get("detail")

    def blocked(self, lane="DECIDE", about=None):
        for path, body in (("input", {"text": "hello"}), ("input", {"text": "hello", "submit": False}),
                           ("input", {"text": "901a"}), ("input", {"text": "hi", "images": [{"data": PNG}]}),
                           ("keys", {"keys": ["Enter"]}), ("keys", {"keys": [{"literal": "x"}]}),
                           ("keys", {"keys": [{"literal": "x\r"}, "Up"]})):
            got = self.post("/lanes/%s/%s" % (lane, path), body)
            self.assertEqual(got[:2], OFF, (about, path, body, got))
        self.assertEqual(self.writes(), [], about)
        return got[2]

    def typed_into(self, pane="%3"):
        return "\n".join(self.panes()[pane]["lines"])


class TestOff(Base):
    def test_nothing_is_typed_and_the_page_says_where_to_type(self):
        with self.hub() as h:
            for path, body in (("input", {"text": "hello"}), ("keys", {"keys": ["Enter"]})):
                code, out, _ = h.post("/api/v1/lanes/DECIDE/" + path, body)
                self.assertEqual((code, out["error"]), OFF)
                self.assertIn("DECIDE's own terminal", out["detail"])
                self.assertNotIn("\n", out["detail"])
        self.assertEqual(self.writes(), [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "ui-images")))

    def test_no_picture_is_stored(self):
        with mock.patch.object(ui_input.fleet_images, "store", side_effect=AssertionError("stored")):
            self.blocked()

    def test_every_setting_that_is_not_plainly_on_is_off(self):
        for text in (None, "", "{", "[]", "null", "true", '"on"', "{}", '{"on": 1}', '{"on": "true"}', '{"on": "on"}', '{"on": null}',
                     '{"on": false}', '{"ON": true}', '{"on": [true]}', "\x00", '{"on": true} x', '{"on": true, "on": false}'):
            if text is not None:
                self.switch(text)
            self.blocked(about=text)
        path = os.path.join(self.state, typing.FILE)
        with open(path, "wb") as f:
            f.write(b'\xff{"on": true}')
        self.blocked(about="not text")
        os.unlink(path)
        os.mkdir(path)
        self.blocked(about="a folder")

    def test_by_role_by_name_and_by_pane(self):
        def under(key, **row):
            def change(rows):
                rows[key] = dict(rows.pop("DECIDE"), **row)
            return change
        keep = self.roster()
        for about, change, lane in (
                ("another name", under("desk-two", name="desk-two"), "desk-two"),
                ("the name in the row", under("desk-two"), "desk-two"),
                ("the role in other letters", under("desk-two", name="desk-two", role=" Decide "), "desk-two"),
                ("the name with another role", under("DECIDE", role="worker"), "DECIDE"),
                ("no role", under("desk-two", name="desk-two", role=None), "desk-two"),
                ("a role that is no text", under("desk-two", name="desk-two", role=["decide"]), "desk-two"),
                ("a second row on its pane", lambda r: r.update(twin=dict(r["demo-api"], name="twin", pane="%3")), "twin")):
            self.roster(lambda r: (r.clear(), r.update(json.loads(json.dumps(keep)))))
            self.roster(change)
            with mock.patch.object(ui_input, "_check_owner", lambda *a: None):  # its own check would refuse the twin
                self.blocked(lane, about)
        self.roster(lambda r: (r.clear(), r.update(keep)))
        with mock.patch.dict(os.environ, FLEET_DECIDE="demo-api"):
            self.blocked("demo-api", "the desk named by the setting")

    def test_the_launch_script_tells_too(self):
        os.makedirs(os.path.join(self.state, "launch"), exist_ok=True)
        with open(os.path.join(self.state, "launch", "demo-api.sh"), "w") as f:
            f.write("export FLEET_NAME=demo-api FLEET_ROLE=decide FLEET_STATE=x\n")
        self.blocked("demo-api")

    def test_when_it_cannot_tell_it_blocks(self):
        real = ui_input._live_pane
        path = os.path.join(self.state, "roster.json")
        for text in ("{", "[]", ""):
            keep = self.roster()

            def then(ctx, name):  # damaged right after the lane was looked up
                got = real(ctx, name)
                with open(path, "w") as f:
                    f.write(text)
                return got
            with mock.patch.object(ui_input, "_live_pane", then):
                self.assertEqual(self.post("/lanes/demo-api/input", {"text": "x"})[:2], OFF, text)
            with open(path, "w") as f:
                json.dump(keep, f)
        with mock.patch.object(typing, "_window", return_value=None):  # tmux can't say what else is in the window
            self.assertEqual(self.post("/lanes/demo-api/keys", {"keys": ["Up"]})[:2], OFF)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.post("/lanes/demo-api/input", {"text": "x"})[0], 200)  # control

    def test_it_is_asked_again_when_the_pane_is_held_and_before_enter(self):
        become = lambda r: r["ROUTE"].update(role="decide")  # noqa: E731
        real = ui_input.fleet_claude_box.send

        def late(tmux, *a, **k):
            self.roster(become)
            return real(tmux, *a, **k)
        with mock.patch.object(ui_input.fleet_claude_box, "send", late):
            self.assertNotEqual(self.post("/lanes/ROUTE/input", {"text": "hello"})[0], 200)
        self.assertNotIn("Enter", [a[-1] for a in self.writes()])
        lock, seen = ui_input._live_pane, []

        def then(ctx, name):
            got = lock(ctx, name)
            self.roster(lambda r: r["demo-api"].update(role="decide"))
            seen.append(len(self.writes()))
            return got
        with mock.patch.object(ui_input, "_live_pane", then):
            self.assertEqual(self.post("/lanes/demo-api/keys", {"keys": ["Enter"]})[:2], OFF)
        self.assertEqual(len(self.writes()), seen[0])
        self.roster(lambda r: r["demo-api"].update(role="worker"))
        ctx, test = self.ctx(), self

        class Lock(ctx.mesh._PaneLock):
            def __enter__(self):
                test.roster(lambda r: r["demo-api"].update(role="decide"))
                return super().__enter__()
        for path, body in (("keys", {"keys": ["Up"]}), ("input", {"text": "x", "submit": False})):
            self.roster(lambda r: r["demo-api"].update(role="worker"))
            with mock.patch.object(ctx.mesh, "_PaneLock", Lock):
                self.assertEqual(self.post("/lanes/demo-api/" + path, body)[:2], OFF, path)
        self.assertEqual(len(self.writes()), seen[0])

    def test_other_lanes_are_typed_into_as_before(self):
        for lane, pane in (("ROUTE", "%2"), ("demo-api", "%7"), ("demo-codex", "%9")):
            self.assertEqual(self.post("/lanes/%s/input" % lane, {"text": "send 3 of them"})[0], 200, lane)
            self.assertIn("> send 3 of them", self.typed_into(pane))
            self.assertEqual(self.post("/lanes/%s/keys" % lane, {"keys": [{"literal": "y"}, "Enter"]})[0], 200, lane)

    def test_no_page_code_types_past_the_check(self):
        """Only fleet_ui_input holds a tmux verb that writes, and its runner refuses one outside the check."""
        for path in glob.glob(os.path.join(LIB, "fleet_ui*.py")) + [os.path.join(LIB, f) for f in ("fleet_decisions.py", "fleet_learn_serve.py")]:
            with open(path, encoding="utf-8") as f:
                tree = ast.parse(f.read())
            found = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value in WRITES}
            self.assertEqual(bool(found), os.path.basename(path) == "fleet_ui_input.py", path)
        for args in (("send-keys", "-t", "%2", "x"), ("paste-buffer", "-t", "%2"), ("send-keys", "-t", "%3", "Enter")):
            with self.assertRaises(RuntimeError):
                ui_input._tmux(self.ctx(), *args)
        self.assertEqual(self.writes(), [])


class TestAnswers(Base):
    def answer(self, cid="Q901", **body):
        return self.post("/calls/%s/answer" % cid, body)

    def test_a_letter_and_own_words_arrive(self):
        with self.hub() as h:
            self.assertEqual(h.post("/api/v1/calls/Q901/answer", {"letter": "a"})[0], 200)
            self.assertIn("> 901a", self.typed_into())
            self.assertEqual(h.post("/api/v1/calls/Q902/answer", {"text": "the second,\n but after lunch"})[0], 200)
            self.assertIn("> Q902: the second, but after lunch", self.typed_into())

    def test_words_that_are_no_answer_are_refused_as_they_are(self):
        for text, code in (("send 3", "bad_text"), ("ok\nsend\n3", "bad_text"), ("ſend\u00a03", "bad_text"), ("a\x1b[31m", "bad_text"), ("a\x1cb", "bad_text"),
                           ("a\u202eb", "bad_text"), ("a\u2028b", "bad_text")):
            got = self.answer(text=text)
            self.assertEqual(got[:2], (400, code), ascii(text))
            self.assertIn("Nothing was sent", got[2])
            version = fleet_ui_calls.calls(self.ctx())[1]["calls"][0]["version"]
            held = self.post("/answers", {"key": "k" + str(len(text)), "items": [{"id": "Q901", "text": text, "version": version}]})
            self.assertEqual(held[:2], (400, code), ascii(text))
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.answer(text="later")[0], 200)  # none of them used the call up

    def test_a_call_that_sends_a_draft_takes_no_answer_here(self):
        with mock.patch.object(self.ctx().mesh, "is_send_call", lambda row: True):
            self.assertEqual(self.answer(letter="a")[:2], (409, "send_call"))
        self.assertEqual(self.writes(), [])

    def test_the_typing_step_reads_the_line_itself(self):
        for line in ("hello", "send 3", "Q1: send 3", "901a\r", "/clear", "", "901a send 3"):
            with self.assertRaises(fleet_ui_api.ApiError) as cm:
                ui_input.type_answer(self.ctx(), "DECIDE", line)
            self.assertEqual(cm.exception.code, "not_an_answer", line)
        self.assertEqual(self.writes(), [])
        self.assertIn("not_an_answer", hold.NOTHING_TYPED)
        self.assertIn(OFF[1], hold.NOTHING_TYPED)

    def test_no_request_reaches_the_answer_path_with_a_text_of_its_own(self):
        self.assertNotIn("type_answer", [r[4] for r in fleet_ui_api.ROUTES])
        for more in ({"answer": True}, {"line": "901a"}, {"submit": {"answer": True}}):
            self.assertEqual(self.post("/lanes/DECIDE/input", dict({"text": "901a"}, **more))[:2], OFF)

    def test_a_stored_answer_that_changed_is_not_typed(self):
        now = 2000000000.0
        path = os.path.join(self.state, hold.FILE)

        def put(key):
            version = {c["id"]: c["version"] for c in fleet_ui_calls.calls(self.ctx())[1]["calls"]}["Q901"]
            return hold.put(self.ctx(), {"key": key, "items": [{"id": "Q901", "letter": "a", "version": version, "sawStale": True}]}, now)[1]["entry"]["id"]
        for change in (lambda e: e.update(typed="send 3"), lambda e: e.update(typed="901b"), lambda e: e["items"][0].update(typed="901b"),
                       lambda e: e["items"][0].update(letter=None, text="send 3"), lambda e: e.update(items=[]), lambda e: e["items"][0].pop("letter")):
            eid = put("k%d" % id(change))
            with open(path) as f:
                rows = json.load(f)
            change(next(e for e in (rows if isinstance(rows, list) else next(v for v in rows.values() if isinstance(v, list))) if e["id"] == eid))
            with open(path, "w") as f:
                json.dump(rows, f)
            hold.step(self.ctx(), now + hold.WAIT)
            self.assertEqual(self.writes(), [])
            entry = next(e for e in hold.entries(self.ctx(), now + hold.WAIT)[1]["entries"] if e["id"] == eid)
            self.assertEqual(entry["state"], "not-sent")
            self.assertIn("changed", entry["reason"])
        put("last")
        hold.step(self.ctx(), now + hold.WAIT)
        self.assertIn("> 901a", self.typed_into())  # control


class TestOn(Base):
    def setUp(self):
        super().setUp()
        self.switch('{"on": true}')

    def log(self):
        with open(os.path.join(self.state, typing.LOG), encoding="utf-8") as f:
            return [json.loads(ln) for ln in f]

    def test_it_is_read_at_each_request(self):
        with self.hub() as h:
            self.assertEqual(h.get("/api/v1/calls")[1]["decideTyping"], True)
            self.assertEqual(h.post("/api/v1/lanes/DECIDE/input", {"text": "hello"})[0], 200)
            self.switch('{"on": false}')
            self.assertEqual(h.get("/api/v1/calls")[1]["decideTyping"], False)
            self.assertEqual(h.post("/api/v1/lanes/DECIDE/input", {"text": "again"})[0], 403)
            self.switch('{"on": true}')
            self.assertEqual(h.post("/api/v1/lanes/DECIDE/input", {"text": "third"})[0], 200)
        self.assertIn("> hello", self.typed_into())
        self.assertIn("> third", self.typed_into())
        self.assertNotIn("again", self.typed_into())

    def test_what_the_page_types_is_on_record_first(self):
        self.assertEqual(self.post("/lanes/DECIDE/input", {"text": "hello"})[0], 200)
        self.assertEqual([(r.get("from"), r.get("text"), r.get("done"), r.get("left")) for r in self.log()], [("page", "hello", None, None), (None, None, self.log()[0]["id"], False)])
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.state, typing.LOG)).st_mode), 0o600)
        before = self.writes()
        os.unlink(os.path.join(self.state, typing.LOG))
        os.mkdir(os.path.join(self.state, typing.LOG))
        self.assertEqual(self.post("/lanes/DECIDE/input", {"text": "two"})[0], 500)
        self.assertEqual(self.writes(), before)

    def test_answers_are_on_that_record_and_other_lanes_are_not(self):
        self.post("/lanes/ROUTE/input", {"text": "hello"})
        self.assertFalse(os.path.exists(os.path.join(self.state, typing.LOG)))
        self.assertEqual(self.post("/calls/Q901/answer", {"letter": "a"})[0], 200)
        self.assertEqual([(r.get("how"), r.get("left")) for r in self.log()], [("answer", None), (None, False)])
        self.assertEqual(typing._loose(self.state), (False, False))

    def test_an_answer_goes_in_when_the_record_cannot_be_written(self):
        os.mkdir(os.path.join(self.state, typing.LOG))
        self.assertEqual(self.post("/calls/Q901/answer", {"letter": "a"})[0], 200)

    def test_what_still_belongs_in_the_terminal(self):
        for path, body in (("input", {"text": "send 3"}), ("input", {"text": "hello", "submit": False}), ("input", {"text": "ok\n\u017fend\u00a03b"}),
                           ("input", {"text": "!ls"}), ("input", {"text": "ok\n !ls"}), ("input", {"text": "a\x1bb"}), ("input", {"text": "a\tb"}),
                           ("input", {"text": "send three"}), ("input", {"text": "send"}), ("input", {"text": "ok,\nSend the draft.\n"}),
                           ("keys", {"keys": ["Up"]}), ("keys", {"keys": ["Tab"]}), ("keys", {"keys": ["C-c"]}), ("keys", {"keys": [{"literal": "s"}]}),
                           ("keys", {"keys": ["Enter"]}), ("keys", {"keys": [{"literal": "a"}, "Enter"]}), ("keys", {"keys": [{"literal": "a\r"}]}),
                           ("keys", {"keys": [{"literal": "a\n"}]}), ("keys", {"keys": [{"literal": "\x1b[13u"}]})):
            got = self.post("/lanes/DECIDE/" + path, body)
            self.assertEqual(got[:2], (403, "decide_terminal_only"), body)
            self.assertRegex(got[2], "DECIDE's own terminal")
        self.assertEqual(self.writes(), [])
        for text in ("Tell me what to send.", "please send the draft", "send\nit to the other lane"):
            self.assertEqual(self.post("/lanes/DECIDE/input", {"text": text})[0], 200, text)

    def test_a_busy_box_leaves_no_mark(self):
        with mock.patch.object(self.ctx().mesh, "pane_busy", lambda *a, **k: (True, "text in it")):
            self.assertEqual(self.post("/lanes/DECIDE/input", {"text": "hello"})[:2], (409, "busy"))
        self.assertEqual((self.writes(), typing._loose(self.state)[0]), ([], False))
        gate = ui_input._Gate(self.ctx(), "DECIDE", "%1", "input", "hello", True)
        for typed in (False, True):  # a fault of any other kind, before and after the first key
            with self.assertRaises(OSError), gate:
                ui_input._open.typed = typed
                raise OSError("x")
            self.assertEqual(typing._loose(self.state)[0], typed)

    def test_text_left_in_the_box_is_said_and_noted(self):
        real = ui_input.fleet_claude_box.send
        for left in (True, False):
            def stop(*a, **k):
                self.switch('{"on": false}')
                self.assertFalse(k["still"]())
                ui_input._open.typed = True
                raise ui_input.fleet_claude_box.Skipped("stopped" + (ui_input.fleet_claude_box.LEFT if left else ""))
            self.switch('{"on": true}')
            with mock.patch.object(ui_input.fleet_claude_box, "send", stop):
                got = self.post("/lanes/DECIDE/input", {"text": "hello"})
            self.assertEqual(got[:2], OFF)
            self.assertEqual("may still be in" in got[2], left, got)
            self.assertEqual("nothing was typed" in got[2], not left, got)
            self.assertEqual(typing._loose(self.state)[0], left)  # so the desk asks again at the next send
            with self.assertRaises(ValueError) if left else contextlib.nullcontext():
                typing.check_send(self.state)

        def stuck(*a, **k):
            ui_input._open.typed = True
            raise ui_input.fleet_claude_box.NotSent("stopped" + ui_input.fleet_claude_box.LEFT)
        with mock.patch.object(ui_input.fleet_claude_box, "send", stuck):  # an answer, with typing off
            self.assertEqual(self.post("/calls/Q901/answer", {"letter": "a"})[0], 409)
        self.assertTrue(typing._loose(self.state)[0])
        self.assertIs(ui_input.fleet_claude_box.send, real)


@unittest.skipUnless(shutil.which("tmux"), "no tmux")
class TestRealTmux(Base):
    """Panes that mirror each other, on a real server of this test's own."""

    def setUp(self):
        super().setUp()
        self.real = shutil.which("tmux", path=self._saved.get("PATH"))
        self.sock = "ui-decide-typing-%d" % os.getpid()
        self.dir = tempfile.mkdtemp(prefix="dt", dir="/tmp")  # a socket's path has room for about 100 characters
        self.addCleanup(shutil.rmtree, self.dir, True)
        os.environ.update(TMUX_TMPDIR=self.dir, FLEET_TMUX_SOCKET=self.sock, PATH=os.path.dirname(self.real) + os.pathsep + self._saved["PATH"])
        os.makedirs(os.path.join(self.state, "launch"), exist_ok=True)
        self.addCleanup(self.stop)
        self.tm("-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "160", "-y", "50", "sleep 600")
        self.desk = self.lane("t", "DECIDE")
        self.near = self.lane("t", "demo-api")
        self.far = self.lane("t", "demo-docs", window=True)
        self.roster(lambda r: [r[n].update(pane=p, cli="opencode", pid=None) for n, p in (("DECIDE", self.desk), ("demo-api", self.near), ("demo-docs", self.far))])

    def stop(self):
        env = dict(os.environ, TMUX_TMPDIR=self.dir)
        env.pop("TMUX", None)
        subprocess.run([self.real, "-L", self.sock, "kill-server"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def tm(self, *a):
        return subprocess.run([self.real, "-L", self.sock] + list(a), stdout=subprocess.PIPE, check=True, timeout=30).stdout.decode().strip()

    def lane(self, session, name, window=False):
        path = os.path.join(self.state, "launch", name + ".sh")
        with open(path, "w") as f:
            f.write("export FLEET_NAME=%s FLEET_ROLE=%s\nexec cat > %s\n" % (name, "decide" if name == "DECIDE" else "worker", os.path.join(self.tmp, name + ".got")))
        # "t:" and not "t": a bare name is looked up among the windows first, and a new window is called "tmux" for a moment
        verb = ["new-window", "-d", "-t", session + ":"] if window else ["split-window", "-d", "-t", session + ":0"]
        return self.tm(*verb, "-P", "-F", "#{pane_id}", "bash " + path)

    def got(self, name, want):
        end = time.time() + 20
        while True:
            with open(os.path.join(self.tmp, name + ".got")) as f:
                text = f.read()
            if want in text or time.time() > end:
                return text
            time.sleep(0.05)

    def test_panes_that_mirror_each_other(self):
        press = lambda lane, w: self.post("/lanes/%s/keys" % lane, {"keys": [{"literal": w}, "Enter"]})[:2]  # noqa: E731
        end = time.time() + 20
        while not all(os.path.exists(os.path.join(self.tmp, n + ".got")) for n in ("DECIDE", "demo-api", "demo-docs")) and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(press("demo-api", "one"), (200, None))
        self.assertIn("one", self.got("demo-api", "one"))
        self.tm("set-option", "-w", "-t", "t:0", "synchronize-panes", "on")
        self.assertEqual(press("demo-api", "two"), OFF)
        self.assertEqual(press("demo-docs", "three"), (200, None))  # another window
        self.assertIn("three", self.got("demo-docs", "three"))
        self.tm("send-keys", "-t", self.near, "-l", "four")  # control: this tmux really does mirror
        self.tm("send-keys", "-t", self.near, "Enter")
        self.assertEqual(self.got("DECIDE", "four").split(), ["four"])
        self.tm("set-option", "-w", "-t", "t:0", "synchronize-panes", "off")
        self.assertEqual(press("demo-api", "five"), (200, None))
        self.assertIn("five", self.got("demo-api", "five"))
        self.assertEqual(self.got("DECIDE", "four").split(), ["four"])
        self.assertEqual(press("DECIDE", "six"), OFF)


class TestSwitch(Base):
    AS = os.path.join(ROOT, "test", "fleet_as.py")

    def run_(self, *args, who="human", tty=True, env=None, under=(), feed=""):
        """`fleet ui decide-typing ...` as `who`, with a real terminal on its input unless told otherwise."""
        mode, role, name = {"human": ("human", None, None)}.get(who) or ("lane:%s:%s" % (who, "as-" + who), who, "as-" + who)
        full = dict(clean_env(self.env), PATH=self.env["PATH"], **(env or {}))
        full.update({"FLEET_ROLE": role, "FLEET_NAME": name} if role and not (env or {}).get("BARE") else {})
        cmd = [os.path.join(ROOT, "bin", "fleet"), "ui", "decide-typing"] + list(args)
        if feed:
            cmd = ["/bin/sh", "-c", '"$@" ' + feed, "sh"] + cmd
        if tty:
            cmd = [sys.executable, "-c", "import pty,sys,os; s=pty.spawn(sys.argv[1:], lambda fd: os.read(fd, 1024)); sys.exit(os.waitstatus_to_exitcode(s))"] + cmd
        p = subprocess.run([sys.executable, self.AS, mode, "--"] + list(under) + cmd, env=full, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)
        out = p.stdout.decode("utf-8", "replace").replace("\r", "")
        self.assertNotIn("Traceback", out)
        return p.returncode, out

    def on(self):
        return typing.is_on(self.state)

    def desk_lines(self):
        path = os.path.join(self.state, "inbox", "DECIDE.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [r["text"] for r in map(json.loads, f) if "decide-typing" in r["text"]]

    def test_on_off_and_status_in_a_terminal(self):
        self.assertIn("off", self.run_("status")[1])
        code, out = self.run_("on")
        self.assertEqual((code, self.on()), (0, True), out)
        self.assertEqual(len(self.desk_lines()), 1)
        self.assertIn(" on", self.desk_lines()[0])
        self.assertNotIn("\n", self.desk_lines()[0])
        self.assertEqual(self.run_("on")[0], 0)
        self.assertEqual(len(self.desk_lines()), 1)  # nothing changed
        self.assertIn("on", self.run_("status", who="worker", tty=False)[1])
        self.assertEqual(self.run_("off")[0], 0)
        self.assertEqual((self.on(), len(self.desk_lines())), (False, 2))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.state, typing.FILE)).st_mode), 0o600)

    def test_a_damaged_setting_reads_as_off_and_on_mends_it(self):
        self.switch("{")
        code, out = self.run_("status")
        self.assertEqual(code, 0)
        self.assertIn("off", out)
        self.assertEqual(self.run_("on")[0], 0)
        self.assertTrue(self.on())

    def test_no_lane_or_desk_may_change_it(self):
        for who in ("decide", "outbox", "route", "auth", "inbox", "worker", "pr-loop"):
            for verb in ("on", "off"):
                code, out = self.run_(verb, who=who)
                self.assertEqual(code, 4, (who, verb, out))
        code, out = self.run_("on", who="worker", env={"BARE": "1"})  # its own name and role taken out of the settings
        self.assertEqual(code, 4, out)
        self.assertEqual((self.on(), self.desk_lines()), (False, []))

    def test_no_terminal_no_change(self):
        code, out = self.run_("on", tty=False)
        self.assertEqual((code, self.on()), (4, False), out)
        self.assertIn("terminal", out)
        code, out = self.run_("on", feed="</dev/null")  # in a terminal, but fed from elsewhere
        self.assertEqual((code, self.on()), (4, False), out)
        self.assertEqual(self.run_("on", feed="2>&1")[0], 0)  # control

    def test_not_under_the_pages_own_server_or_a_timer(self):
        for name, verb in (("fleet_ui.py", "serve"), ("fleet_schedule.py", "job")):
            path = os.path.join(self.tmp, name)
            with open(path, "w") as f:
                f.write("import subprocess, sys\nsys.exit(subprocess.call(sys.argv[2:]))\n")
            code, out = self.run_("on", under=[sys.executable, path, verb])
            self.assertEqual((code, self.on()), (4, False), out)

    def test_no_request_changes_it(self):
        with self.hub() as h:
            for path in ("/api/v1/decide-typing", "/api/v1/ui/decide-typing", "/api/v1/auto"):
                h.post(path, {"on": True, "decideTyping": True})
        self.assertFalse(self.on())
        for path in glob.glob(os.path.join(LIB, "*.py")):
            with open(path, encoding="utf-8") as f:
                text = f.read()
            if typing.FILE in text:
                self.assertEqual(os.path.basename(path), "fleet_ui_decide_typing.py")
        self.assertNotIn("fleet_ui_decide_typing", [r[3] for r in fleet_ui_api.ROUTES])

    def test_help_says_what_it_can_not_do(self):
        for args in (("--help",), ("-h",)):
            code, out = self.run_(*args, tty=False)
            self.assertEqual(code, 0)
            for want in ("off by default", "running as you", "another lane", "answer", "on|off|status"):
                self.assertIn(want, re.sub(r"\s+", " ", out))
        self.assertEqual(self.run_("maybe")[0], 2)
        self.assertEqual(self.run_()[0], 2)


if __name__ == "__main__":
    unittest.main()
