#!/usr/bin/env python3
"""Issue #1077: fleet sleep and fleet wake. Real panes on a private tmux server with stub CLIs (stubs/compactor), the real
bin/fleet as the entry point, a scratch LaunchAgents folder and a stand-in for launchctl: no agent is ever loaded here."""
import contextlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from fleet_sleep_base import FLEET, Sleep  # noqa: E402
from test_idle_compact import iso, rows_of  # noqa: E402

import fleet_mesh as mesh  # noqa: E402
import fleet_pause as fp  # noqa: E402
import fleet_restart as fr  # noqa: E402
import fleet_sleep as fs  # noqa: E402
import fleet_sleep_timer as timer  # noqa: E402
import fleet_sleep_words as fsw  # noqa: E402


class Whole(Sleep):
    def test_every_cli_sleeps_and_wakes_and_only_a_lane_with_a_message_gets_a_pointer(self):
        files = {c: self.ready(c + "-lane", c) for c in ("claude", "codex", "kiro", "agy")}
        small = self.ready("small-lane", tokens=9000)
        before = {n: x["session_id"] for n, x in self.box.roster().items()}
        code, out = self.fleet("sleep", "--wait", "30s")
        self.assertEqual(0, code, out)
        for c, f in files.items():
            self.assertIn("compacted %s-lane: had 150,000 tokens" % c, out)
            self.assertEqual(["/compact"], self.typed(f), c)
        self.assertEqual([], self.typed(small))
        self.assertIn("small-lane: small: 9,000 tokens, under 50,000", out)
        self.assertIn("SAFE: 4 session(s) compacted, 1 needed none", out)
        self.assertEqual("asleep", self.pause()["phase"])
        self.assertIn("fleet wake ends it", fp.line())
        res = mesh.deliver("ROUTE", "claude-lane", "work for the morning")
        self.assertIn("held", res)
        self.assertEqual(["/compact"], self.typed(files["claude"]))
        code, out = self.fleet("wake")
        self.assertEqual(0, code, out)
        self.assertIsNone(self.pause())
        self.wait(lambda: len(self.typed(files["claude"])) == 2, "the one pointer")
        self.assertIn("peer_inbox", self.typed(files["claude"])[1])
        for c in ("codex", "kiro", "agy"):
            self.assertEqual(["/compact"], self.typed(files[c]), c)
        self.assertEqual(before, {n: x["session_id"] for n, x in self.box.roster().items()})
        self.assertEqual("awake", self.last()["state"])
        self.assertIsNone(self.record())
        code, out = self.fleet("wake")
        self.assertEqual((0, True), (code, "the fleet is not asleep" in out), out)

    def test_typed_text_a_dialog_and_a_background_command_are_left_and_named(self):
        ok = self.ready("ok-lane")
        typed = self.ready("typed-lane", stub="edit")
        self.box.tmux("send-keys", "-t", self.pane("typed-lane"), "-l", "half a thought")
        self.wait(lambda: "half a thought" in self.screen("typed-lane"), "the typed text")
        back = self.ready("back-lane")
        self.status(self.sid("back-lane"), "shell", 3400)
        code, out = self.fleet("sleep", "--wait", "12s")
        self.assertEqual(fp.NOT_SAFE, code, out)
        self.assertEqual(["/compact"], self.typed(ok), out)
        self.assertEqual(([], []), (self.typed(typed), self.typed(back)))
        self.assertIn("half a thought", self.screen("typed-lane"))
        self.assertRegex(out, r"LEFT\s+typed-lane: text in its input box")
        self.assertRegex(out, r"LEFT\s+back-lane: a background command runs")
        self.assertIn("NOT SAFE: 2 session(s) were left as they are: back-lane, typed-lane. 1 compacted", out)
        self.assertEqual("asleep", self.pause()["phase"])
        # the human clears the text: a second run does only what is left
        self.box.tmux("send-keys", "-t", self.pane("typed-lane"), "C-a", "C-k")
        self.status(self.sid("back-lane"), "idle", 3400)
        self.wait(lambda: "half a thought" not in self.screen("typed-lane"), "the empty box")
        os.environ["FLEET_IDLE_COMPACT_WAIT"] = "12"  # this stub never compacts
        code, out = self.fleet("sleep", "--wait", "25s")
        self.assertEqual(["/compact"], self.typed(ok))
        self.assertEqual(["/compact"], self.typed(back), out)
        self.assertIn("compacted ok-lane", out)
        self.assertRegex(out, r"LEFT\s+typed-lane")

    def test_a_working_lane_is_waited_for_and_one_that_never_ends_is_left(self):
        f = self.ready("busy-lane")
        g = self.ready("endless-lane")
        for n in ("busy-lane", "endless-lane"):
            self.status(self.sid(n), "busy", 0)
        p = subprocess.Popen([FLEET, "sleep", "--wait", "12s"], env=dict(os.environ), stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.wait(lambda: "waiting for 2" in self.log() if self.record() else False, "the wait")
        self.assertEqual([], self.typed(f))
        self.status(self.sid("busy-lane"), "idle", 1)
        out = p.communicate(timeout=60)[0]
        self.assertEqual(fp.NOT_SAFE, p.returncode, out)
        self.assertEqual((["/compact"], []), (self.typed(f), self.typed(g)))
        self.assertRegex(out, r"LEFT\s+endless-lane: ")

    def test_opencode_is_compacted_through_its_own_server_and_goes_on(self):
        self.opencode()
        sid = self.sid("idle")
        code, out = self.fleet("sleep", "--wait", "30s")
        self.assertEqual(0, code, out)
        self.assertIn("compacted idle: had 150,000 tokens", out)
        self.assertEqual([{"providerID": "local", "modelID": "m", "auto": False}], self.asked())
        self.assertEqual(0, self.fleet("wake")[0])
        self.assertEqual((1, sid), (len(self.asked()), self.sid("idle")))

    def test_opencode_with_typed_text_is_left(self):
        self.opencode(screen="typed")
        code, out = self.fleet("sleep", "--wait", "3s")
        self.assertEqual(fp.NOT_SAFE, code, out)
        self.assertRegex(out, r"LEFT\s+idle: ")
        self.assertEqual([], self.asked())

    def test_what_was_open_is_named(self):
        self.ready("open-lane")
        self.unread("open-lane")
        code, out = self.fleet("sleep", "--wait", "30s")
        self.assertEqual(0, code, out)
        self.assertRegex(out, r"compacted open-lane: .*still open: .*unread")

    def test_a_lane_that_fails_to_compact_is_left(self):
        self.ready("bad-lane", stub="claudefail")
        code, out = self.fleet("sleep", "--wait", "3s")
        self.assertEqual(fp.NOT_SAFE, code, out)
        self.assertRegex(out, r"LEFT\s+bad-lane: .+")

    def test_a_lane_that_works_again_after_its_compact_gets_one_more(self):
        """A turn that came from inside, such as a Monitor's, while the others were still compacted."""
        f = self.ready("again-lane")
        self.ready("slow-lane", stub="never")
        os.environ["FLEET_IDLE_COMPACT_WAIT"] = "15"
        os.environ["FLEET_SLEEP_DESK_WAIT"] = "30"  # the last look must end within it, or there is no second try (#1122)
        p = subprocess.Popen([FLEET, "sleep", "--wait", "25s"], env=dict(os.environ), stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        try:
            self.wait(lambda: ((self.record() or {}).get("lanes") or {}).get("again-lane", {}).get("state") == "done", "the compact", 60)
        except AssertionError as e:
            self.fail("%s\n%s\n%s" % (e, self.log(), json.dumps(self.record() or self.last())))
        self.works(f)
        out = p.communicate(timeout=60)[0]
        self.assertIn("again-lane worked again: once more", out)
        self.assertEqual(["/compact", "/compact"], self.typed(f))

    def test_four_lanes_at_once_each_get_their_own_text(self):
        """Real paste buffers of a real tmux server, all four set before the first is pasted."""
        names, every = ["lane-%d" % i for i in range(4)], threading.Barrier(4, timeout=20)
        files = {n: self.ready(n) for n in names}
        real, got = mesh._run, {}

        def run(argv, *a, **k):
            res = real(argv, *a, **k)
            if "set-buffer" in argv:
                every.wait()
            return res
        panes = {n: self.pane(n) for n in names}
        with mock.patch.object(mesh, "_run", run):
            ts = [threading.Thread(target=lambda n=n: got.update({n: mesh._deliver_text(panes[n], "only for " + n, True)})) for n in names]
            [t.start() for t in ts]
            [t.join(30) for t in ts]
        self.assertEqual({n: True for n in names}, {n: ok for n, (ok, _) in got.items()}, got)
        for n in names:
            self.box.tmux("send-keys", "-t", panes[n], "Enter")
            self.wait(lambda: self.typed(files[n]), "the text of " + n)
            self.assertEqual(["only for " + n], self.typed(files[n]))

    def test_two_lanes_at_once_never_share_a_paste_buffer_or_a_temp_file(self):
        """Both compacts run in one process: a shared buffer was gone for the second paste."""
        both, bufs, temps = threading.Barrier(2, timeout=20), {}, []

        def run(argv, *a, **k):
            if "set-buffer" in argv:
                bufs[argv[argv.index("-b") + 1]] = 1
                both.wait()  # both are set before either is pasted
                return True, ""
            return bufs.pop(argv[argv.index("-b") + 1], None) is not None, "no buffer"
        real = os.replace
        got = []

        def lane(n):
            got.append(mesh._deliver_text("%" + n, "/compact", True))
            mesh._atomic_write(os.path.join(self.box.root, "one"), n)
            fp._write_json(os.path.join(self.box.root, "two"), {})
        with mock.patch.object(mesh, "_run", run), \
                mock.patch.object(os, "replace", lambda a, b: (temps.append(a), real(a, b))):
            ts = [threading.Thread(target=lane, args=(n,)) for n in "12"]
            [t.start() for t in ts]
            [t.join(30) for t in ts]
        self.assertEqual([True, True], [ok for ok, _ in got], got)
        self.assertEqual((4, 4), (len(temps), len(set(temps))), temps)

    def test_dry_run_changes_nothing(self):
        f = self.ready("ok-lane")
        code, out = self.fleet("sleep", "--dry-run")
        self.assertEqual(0, code, out)
        self.assertIn("ok-lane: is compacted", out)
        self.assertEqual((None, None, []), (self.pause(), self.record(), self.typed(f)))

    def test_a_tabled_reminder_due_meanwhile_is_listed_first_and_comes_after_the_wake(self):
        self.ready("ok-lane")
        due = iso(time.time() + 3)
        import fleet_table
        with mock.patch.object(fleet_table, "pending", lambda *a, **k: [
                {"id": "t1", "title": "look at the build", "trigger": {"kind": "time", "ref": due}},
                {"id": "t2", "title": "next week", "trigger": {"kind": "time", "ref": iso(time.time() + 7 * 86400)}}]):
            self.assertEqual([("t1", "due " + due, "look at the build")], fs.tabled(time.time() + 60))
            self.assertEqual(2, len(fs.tabled(None)))


class Last(Sleep):
    """SAFE rests on one last look, after everything else, at what each session does then."""

    def stopping_at(self, *names, change=""):
        """A fleet sleep that stops and says HERE each time before it calls one of these, until go()."""
        change += "".join("def stop(*a, real=fs.%s):\n    print('HERE', flush=True); sys.stdin.readline()\n    return real(*a)\n"
                         "fs.%s = stop\n" % (n, n) for n in names)
        p = self.driven(change, "sleep", "--wait", "30s", stdin=subprocess.PIPE)
        self.addCleanup(p.stdin.close)
        self.here(p)
        return p

    def here(self, p):
        for ln in p.stdout:
            if ln.strip() == "HERE":
                return
        self.fail("it ended first")

    def go(self, p, times=1):
        p.stdin.write("\n" * times)
        p.stdin.flush()

    def now(self, name, state):
        sid = self.sid(name)
        self.status(sid, state, 0)
        if state == "waiting":
            f = os.path.join(self.box.root, "claude", "sessions", sid[:8] + ".json")
            with open(f) as fh:
                d = json.load(fh)
            with open(f, "w") as fh:
                json.dump(dict(d, waitingFor="permission prompt"), fh)

    def test_a_question_that_came_after_its_compact_is_not_safe(self):
        f = self.ready("ask-lane")
        p = self.stopping_at("settle")
        self.assertEqual("done", self.row("ask-lane").get("state"))
        self.works(f)
        self.now("ask-lane", "waiting")
        self.go(p)
        out = "".join(p.stdout)
        self.assertEqual(fp.NOT_SAFE, p.wait(timeout=60), out)
        self.assertRegex(out, "LEFT +ask-lane: ")
        self.assertIn("session(s) were left as they are: ask-lane.", out)
        self.assertFalse(self.record()["safe"])

    def test_a_turn_that_began_during_the_second_round_is_not_safe(self):
        fa, fb = self.ready("a-lane"), self.ready("b-lane")
        os.environ["FLEET_SLEEP_DESK_WAIT"] = "12"  # the first look must end within it (#1122); b-lane then uses it up
        p = self.stopping_at("compact_all", "settle")
        self.go(p)
        self.here(p)
        self.works(fa)
        self.go(p)
        self.here(p)
        self.works(fb)
        self.now("b-lane", "busy")
        self.go(p, 50)
        out = "".join(p.stdout)
        self.assertEqual(fp.NOT_SAFE, p.wait(timeout=60), out)
        self.assertRegex(out, "LEFT +b-lane: ")

    def test_text_typed_into_a_finished_session_is_not_safe(self):
        """It has new work too, so it is large again, and what someone typed is never typed over."""
        f = self.ready("typed-lane", stub="edit")
        p = self.stopping_at("settle", change="real, n = ic.compact, []\n"  # this stub never compacts: say once that it did
                             "def compact(name, *a, told=None, **k):\n"
                             "    if n:\n"
                             "        return real(name, *a, told=told, **k)\n"
                             "    n.append(told.update(done=True))\n"
                             "    return True, name + ': compacted'\n"
                             "ic.compact = compact\n")
        self.works(f)
        self.box.tmux("send-keys", "-t", self.pane("typed-lane"), "-l", "half a thought")
        self.wait(lambda: "half a thought" in self.screen("typed-lane"), "the text")
        self.go(p)
        out = "".join(p.stdout)
        self.assertEqual(fp.NOT_SAFE, p.wait(timeout=60), out)
        self.assertIn("half a thought", self.screen("typed-lane"), out)
        self.assertNotIn("/compact", self.screen("typed-lane"))

    def test_a_session_that_started_after_the_list_is_compacted_too(self):
        self.ready("early-lane")
        os.environ["FLEET_SLEEP_DESK_WAIT"] = "30"  # it began before late-lane starts, and the look must end within it (#1122)
        p = self.stopping_at("settle")
        f = self.ready("late-lane")
        self.go(p)
        out = "".join(p.stdout)
        self.assertEqual(0, p.wait(timeout=60), out)
        self.assertIn("late-lane started late: its turn now", out)
        self.assertEqual((["/compact"], "done"), (self.typed(f), self.row("late-lane").get("state")))

    def test_someone_at_the_pane_is_waited_for(self):
        self.ready("ROUTE", role="route")
        p = self.driven("t, real = time.time(), mesh.human_active\n"
                        "mesh.human_active = lambda *a, **k: time.time() - t < 8 or real(*a, **k)",
                        "sleep", "--wait", "40s", FLEET_SLEEP_DESK_WAIT="40")
        out = p.communicate(timeout=120)[0]
        self.assertEqual((0, "done"), (p.returncode, self.row("ROUTE").get("state")), out)


class Desks(Sleep):
    def test_route_and_decide_go_last_and_the_one_that_asked_after_all(self):
        done = {}
        for n, role in (("DECIDE", "decide"), ("ROUTE", "route"), ("zz-lane", "worker")):
            done[n] = self.ready(n, role=role)
        code, out = self.fleet("sleep", "--wait", "30s", FLEET_ROLE="route", FLEET_NAME="ROUTE")
        self.assertEqual(0, code, out)
        self.assertIn("ROUTE is compacted last", out)
        self.wait(lambda: (self.record() or {}).get("state") == "asleep" and "safe" in self.record(), "the sleep", 60)
        at = {n: self.record()["lanes"][n]["at"] for n in done}
        self.assertEqual(["zz-lane", "DECIDE", "ROUTE"], sorted(at, key=at.get))
        self.assertEqual("ROUTE", self.record()["by"])
        rec = {"lanes": {n: {"state": "todo"} for n in ("DECIDE", "ROUTE", "a", "b")}}
        self.assertEqual((["a", "b"], ["ROUTE", "DECIDE"]), fs.order(rec, None))
        self.assertEqual((["b"], ["ROUTE", "DECIDE", "a"]), fs.order(rec, "a"))

    def test_other_roles_are_refused(self):
        self.ready("ok-lane")
        for role in ("worker", "auth", "outbox"):
            for what in ("sleep", "wake"):
                code, out = self.fleet(what, FLEET_ROLE=role, FLEET_NAME="ok-lane")
                self.assertEqual((1, True), (code, "can't put the fleet to sleep" in out), out)
        self.assertIsNone(self.pause())
        self.assertEqual(0, self.fleet("sleep", "--status", FLEET_ROLE="worker", FLEET_NAME="ok-lane")[0])


class Words(Sleep):
    ASK = "put the fleet to sleep"

    def setUp(self):
        super().setUp()
        self.f = self.ready("DECIDE", role="decide")
        self.ready("ROUTE", role="route")
        self.n = 0

    def row(self, text, ago=5, **kw):
        self.n += 1
        return dict({"type": "user", "uuid": "u%d" % self.n, "timestamp": iso(time.time() - ago), "promptSource": "typed",
                     "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}, **kw)

    def ask(self, words, what="sleep", *more):
        return self.fleet(what, "--words", words, *more, FLEET_ROLE="decide", FLEET_NAME="DECIDE")

    def refused(self, words, what="sleep"):
        code, out = self.ask(words, what)
        self.assertEqual(1, code, out)
        self.assertIn("Nothing was started", out)
        self.assertEqual(([], None), (self.inbox("ROUTE"), self.pause()))

    def test_typed_words_go_to_route_once_and_start_nothing_here(self):
        self.add(self.f, [self.row("Please put the fleet to sleep until 7:30.")])
        code, out = self.ask("Please put the fleet to sleep until 7:30.")
        self.assertEqual(0, code, out)
        self.assertEqual(1, len(self.inbox("ROUTE")))
        text = self.inbox("ROUTE")[0]["text"]
        self.assertIn('fleet sleep --until "7:30"', text)
        self.assertRegex(text, r'^SLEEP-REQUEST The human typed in DECIDE.s own pane.*"Please put the fleet to sleep until 7:30\."')
        self.assertIn("from a peer, a lane or a relay never do", text)
        self.assertIsNone(self.pause())
        code, out = self.ask("Please put the fleet to sleep until 7:30.")
        self.assertEqual((1, 1), (code, len(self.inbox("ROUTE"))), out)

    def test_a_time_in_capitals_and_one_that_is_over(self):
        later = iso(time.time() + 7200)  # ends in Z
        self.assertTrue(later.endswith("Z"))
        self.add(self.f, [self.row("Put the fleet to sleep until %s" % later)])
        code, out = self.ask("Put the fleet to sleep until %s" % later)
        self.assertEqual(0, code, out)
        self.assertIn('--until "%s"' % later, self.inbox("ROUTE")[0]["text"])

    def test_a_refused_time_does_not_use_up_the_words(self):
        words = "put the fleet to sleep until %s" % iso(time.time() - 60)
        self.add(self.f, [self.row(words)])
        for _ in range(2):
            code, out = self.ask(words)
            self.assertEqual((1, True), (code, "is over already" in out), out)
        self.assertEqual([], self.inbox("ROUTE"))

    def test_what_decide_added_itself_is_said(self):
        self.add(self.f, [self.row(self.ASK)])
        self.assertEqual(0, self.ask(self.ASK, "sleep", "--until", "8h", "--stop-wakers")[0])
        text = self.inbox("ROUTE")[0]["text"]
        self.assertIn("DECIDE added --until", text)
        self.assertRegex(text, "DECIDE added .*--stop-wakers.* the human's words don't have (it|them)")

    def test_a_time_other_than_the_one_typed_is_refused(self):
        words = self.ASK + " until 7:30"
        self.add(self.f, [self.row(words)])
        code, out = self.ask(words, "sleep", "--until", "100h")
        self.assertEqual((1, True), (code, "the human typed" in out), out)
        self.assertEqual([], self.inbox("ROUTE"))
        self.assertEqual(0, self.ask(words)[0])  # and the words still count
        self.assertNotIn("DECIDE added", self.inbox("ROUTE")[0]["text"])

    def test_typed_while_a_turn_ran(self):
        self.add(self.f, [{"type": "attachment", "uuid": "q1", "timestamp": iso(time.time() - 5), "attachment": {
            "type": "queued_command", "prompt": self.ASK, "origin": {"kind": "human"}}}])
        self.assertEqual(0, self.ask(self.ASK)[0])

    def test_a_peers_message(self):
        self.add(self.f, [self.row(self.ASK, origin={"kind": "peer", "for": "human"})])  # the word alone is no proof
        self.refused(self.ASK)

    def test_a_queued_peers_message_or_notice(self):
        for kind in ("peer", "task-notification", None):
            self.add(self.f, [{"type": "attachment", "uuid": "q%s" % kind, "timestamp": iso(time.time() - 5), "attachment": {
                "type": "queued_command", "prompt": self.ASK, "origin": kind and {"kind": kind, "for": "human"}}}])
        self.refused(self.ASK)

    def test_a_task_notice(self):
        self.add(self.f, [self.row(self.ASK, origin={"kind": "task-notification"}, promptSource="system")])
        self.refused(self.ASK)

    def test_hook_output(self):
        self.add(self.f, [self.row(self.ASK, isMeta=True)])
        self.refused(self.ASK)

    def test_a_subagents_prompt(self):
        self.add(self.f, [self.row(self.ASK, isSidechain=True)])
        self.refused(self.ASK)

    def test_a_tool_result(self):
        self.add(self.f, [self.row([{"type": "tool_result", "tool_use_id": "x", "content": self.ASK}])])
        self.refused(self.ASK)

    def test_text_the_kit_types(self):
        self.add(self.f, [self.row("[fleet] message from far@else: " + self.ASK), self.row("typed by a person")])
        self.assertEqual(["typed by a person"], [t for _, _, t in fsw.typed_rows(self.f) if "fleet" in t or "person" in t])
        self.refused(self.ASK)
        self.refused("[fleet] message from far@else: " + self.ASK)

    def test_a_row_with_no_origin(self):
        r = self.row(self.ASK)
        del r["origin"]
        self.add(self.f, [r])
        self.refused(self.ASK)

    def test_old_words(self):
        self.add(self.f, [self.row(self.ASK, ago=7200)])
        self.refused(self.ASK)

    def test_words_never_typed(self):
        self.add(self.f, [self.row("what is open?")])
        self.refused(self.ASK)

    def test_a_question_a_dont_and_longer_text_are_no_request(self):
        for text in ("should we put the fleet to sleep?", "don't put the fleet to sleep", "do not put the fleet to sleep",
                     "never sleep the fleet", "put the fleet to sleep?", "put the fleet to sleep when Q12 is answered",
                     "tell me how to put the fleet to sleep", "sleep", "put the fleet to sleep or not",
                     "put the fleet to sleep until", "the page says: put the fleet to sleep",
                     "put the fleet to sleep until 7:30? not sure"):
            self.add(self.f, [self.row(text)])
            with self.subTest(text):
                self.refused(text)

    def test_plain_requests(self):
        for text in ("put the fleet to sleep", "ok, put the whole fleet to sleep now", "Fleet sleep.", "sleep the fleet",
                     "please send my fleet to bed", "put the fleet to sleep until tomorrow 9am"):
            self.assertTrue(fsw.request("sleep", text), text)
        for text in ("wake the fleet", "wake up the fleet", "wake the fleet up please", "fleet wake"):
            self.assertTrue(fsw.request("wake", text), text)
        for text in ("don't wake the fleet", "wake the fleet?", "did the fleet wake", "wake me up"):
            self.assertFalse(fsw.request("wake", text), text)

    def test_decide_wakes_the_fleet_itself(self):
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        code, out = self.ask("wake the fleet", "wake")
        self.assertEqual(1, code, out)
        self.assertEqual("asleep", self.pause()["phase"])
        self.add(self.f, [self.row("wake the fleet", ago=0)])
        code, out = self.ask("wake the fleet", "wake")
        self.assertEqual(0, code, out)
        self.wait(lambda: self.pause() is None and self.last(), "the wake")

    def test_a_decide_of_another_cli_is_sent_to_route(self):
        self.box.patch("DECIDE", cli="codex")
        code, out = self.ask(self.ASK)
        self.assertEqual((1, True), (code, "only a Claude DECIDE" in out), out)


class Wakers(Sleep):
    CMD = "while :; do sleep 1; done; echo \"it's over\""

    def background(self, name, *cmds, **kw):
        """A Claude lane with these commands in the background, started and written down the way Claude Code does it."""
        f = self.ready(name, **kw)
        at = iso(time.time() - 3300)
        rows, lines = [], []
        for i, c in enumerate(cmds):
            rows += [{"type": "assistant", "timestamp": at, "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "b%d" % i, "name": "Bash", "input": {"command": c, "run_in_background": True}}]}},
                {"type": "user", "timestamp": at, "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "b%d" % i, "content":
                     "Command running in background with ID: bg%d. Output is being written to: /x" % i}]}}]
            quoted = "'" + c.replace("'", "'\"'\"'") + "'"
            sh = os.path.join(self.box.root, "%s-%d.sh" % (name, i))
            with open(sh, "w") as fh:
                fh.write("true shell-snapshots/x.sh && eval %s < /dev/null && pwd -P >| /dev/null" % quoted)
            lines.append('/bin/bash -c "$(cat \'%s\')" &\n' % sh)
        self.add(f, rows)
        script = os.path.join(self.box.state, "launch", name + ".sh")
        with open(script) as fh:
            body = fh.read()
        with open(script, "w") as fh:
            fh.write("".join(lines) + body)
        self.box.tmux("respawn-pane", "-k", "-t", self.pane(name), "bash '%s'" % script)
        self.wait(lambda: ">" in self.screen(name), "the stub's prompt")
        self.status(self.sid(name), "shell", 3300)
        return f

    def shells(self, name):
        root, kids, cmds = fs.processes(self.pane(name))
        return [p for p in fs.below(root, kids) if "shell-snapshots" in cmds.get(p, "")]

    def test_named_by_default_and_ended_with_stop_wakers(self):
        f = self.background("watch-lane", self.CMD)
        self.wait(lambda: self.shells("watch-lane"), "the background shell")
        code, out = self.fleet("sleep", "--wait", "3s")
        self.assertEqual(fp.NOT_SAFE, code, out)
        self.assertRegex(out, "can still wake it: background command \"no description, task bg")
        self.assertNotIn("while", out, "a command is never quoted")
        self.assertTrue(self.shells("watch-lane"))
        stop = threading.Event()
        self.addCleanup(stop.set)

        def claude():  # Claude's own status goes back to idle when the last command ended
            while not stop.is_set():
                if not self.shells("watch-lane"):
                    self.status(self.sid("watch-lane"), "idle", 0)
                    return
                time.sleep(0.1)
        threading.Thread(target=claude, daemon=True).start()
        code, out = self.fleet("sleep", "--wait", "20s", "--stop-wakers")
        self.assertEqual(0, code, out)
        self.assertEqual([], self.shells("watch-lane"))
        self.assertEqual("/compact", self.typed(f)[0])
        self.assertIn("stopped: background command", out)
        self.assertEqual(0, self.fleet("wake")[0])
        text = [m["text"] for m in self.inbox("watch-lane") if "stopped for it" in m["text"]]
        self.assertEqual(1, len(text), text)
        self.assertIn("while :; do sleep 1; done", text[0])

    def deaf(self, *cmds):
        """A session with these commands, where DEAF is a process that ignores the signal and MARK names it. Returns a
        function that lists the ones that still run."""
        mark = "deaf-%s" % os.path.basename(self.box.root)
        deaf = "python3 -c 'import signal, time; signal.signal(15, signal.SIG_IGN); time.sleep(300)' " + mark

        def left():
            return [int(p) for p in subprocess.run(["pgrep", "-f", "SIG_IGN.* " + mark], capture_output=True, text=True).stdout.split()
                    if int(p) not in self.shells("deaf-lane")]

        def kill():
            for pid in left():
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        self.addCleanup(kill)
        self.background("deaf-lane", *[c.replace("DEAF", deaf) for c in cmds])
        self.wait(lambda: len(self.shells("deaf-lane")) >= len(cmds) and left(), "the commands")
        return left

    def test_a_command_whose_child_runs_on_is_stopped_in_part_and_says_so(self):
        left = self.deaf("DEAF; true")
        stop = threading.Event()
        self.addCleanup(stop.set)

        def claude():
            while not stop.is_set() and self.shells("deaf-lane"):
                time.sleep(0.1)
            self.status(self.sid("deaf-lane"), "idle", 0)
        threading.Thread(target=claude, daemon=True).start()
        out = self.fleet("sleep", "--wait", "30s", "--stop-wakers")[1]
        pid = left()[0]
        self.assertRegex(out, r"stopped: background command .*; but process [\d, ]*\b%d\b" % pid)
        self.assertEqual(1, len(self.row("deaf-lane")["stopped"]))
        self.assertEqual(0, self.fleet("wake")[0])
        text = [m["text"] for m in self.inbox("deaf-lane") if "stopped for it" in m["text"]]
        self.assertEqual((1, True), (len(text), "Look first" in text[0] and str(pid) in text[0]), text)

    def test_a_command_that_took_long_to_end_is_told_too(self):
        flag = os.path.join(self.box.root, "flag")
        self.background("slow-lane", "trap '' TERM; while [ ! -e %s ]; do sleep 0.2; done" % flag)
        self.wait(lambda: self.shells("slow-lane"), "the shell")
        rec = {"id": "x", "since": time.time(), "lanes": {"slow-lane": {}}}
        x = rec["lanes"]["slow-lane"]
        self.runs_now()
        fs.stop_tasks(self.fact("slow-lane"), lambda *t: fs.note_stopped(x, *t))
        fs.tell_stopped(rec)
        self.assertEqual(([], 1, []), (x["stopped"], len(x["asked"]), self.inbox("slow-lane")))
        open(flag, "w").close()
        self.wait(lambda: not self.shells("slow-lane"), "its end")
        fs.tell_stopped(rec)
        fs.tell_stopped(rec)
        self.assertEqual((1, []), (len(x["stopped"]), x["asked"]))
        self.assertEqual(1, sum("stopped for it" in m["text"] for m in self.inbox("slow-lane")))

    def test_a_command_of_a_turn_that_began_meanwhile_is_not_ended(self):
        self.background("turn-lane", self.CMD)
        self.wait(lambda: self.shells("turn-lane"), "the shell")
        self.runs_now()
        f = dict(self.fact("turn-lane"))  # read at the start of the round
        self.assertEqual(("idle", True), (f["turn"], bool(f["shell"])))
        self.status(self.sid("turn-lane"), "busy", 0)
        rec = {"id": "x", "since": time.time(), "lanes": {"turn-lane": {}}}
        self.assertTrue(fs.one(rec, "turn-lane", f, mock.Mock(stop_wakers=True)))
        self.assertTrue(self.shells("turn-lane"))
        self.assertFalse(rec["lanes"]["turn-lane"].get("stopped"))

    def test_a_push_that_began_while_another_command_was_ended_is_not_cut(self):
        flag = os.path.join(self.box.root, "flag")
        self.deaf("DEAF; true", "while [ ! -e %s ]; do sleep 0.2; done; sleep 300" % flag)
        self.runs_now()
        began = []

        def busy():
            return "a push runs" if began else None
        count, left = fs.stop_tasks(self.fact("deaf-lane"), lambda t, *a: began.append(t), busy)
        self.assertEqual((1, 1, 1), (count, len(left), len(self.shells("deaf-lane"))))

    def test_killed_right_after_a_command_was_ended(self):
        f = self.background("watch-lane", self.CMD)
        self.wait(lambda: self.shells("watch-lane"), "the background shell")
        self.assertEqual(9, self.fleet("sleep", "--wait", "9s", "--stop-wakers", FLEET_SLEEP_DIE_AFTER="stopped:watch-lane")[0] % 256)
        self.assertEqual([], self.shells("watch-lane"))
        self.status(self.sid("watch-lane"), "idle", 0)
        code, out = self.fleet("sleep", "--wait", "20s")
        self.assertEqual(0, code, out)
        self.assertEqual(["/compact"], self.typed(f)[:1])
        self.assertIn("stopped: background command", out)
        self.assertEqual(0, self.fleet("wake")[0])
        self.assertEqual(1, sum("stopped for it" in m["text"] for m in self.inbox("watch-lane")))

    def test_a_push_is_never_ended(self):
        self.background("push-lane", self.CMD)
        self.wait(lambda: self.shells("push-lane"), "the background shell")
        f = {x["name"]: x for x in fp._facts()}["push-lane"]
        rec = {"since": time.time(), "lanes": {"push-lane": {}}}
        a = mock.Mock(stop_wakers=True)
        push = {"kind": "publish", "name": "push-lane", "what": "push-lane pushes", "block": True}
        with mock.patch.object(fp, "_pushes", lambda *x: [push]):
            fs.one(rec, "push-lane", f, a)
        self.assertTrue(self.shells("push-lane"))
        self.assertNotIn("stopped", rec["lanes"]["push-lane"])

    def test_a_command_that_does_not_end_is_never_called_stopped(self):
        self.background("deaf-lane", "trap '' TERM; while :; do sleep 1; done")
        self.wait(lambda: self.shells("deaf-lane"), "the background shell")
        try:
            code, out = self.fleet("sleep", "--wait", "8s", "--stop-wakers")
            self.assertEqual(fp.NOT_SAFE, code, out)
            self.assertNotIn("stopped: ", out)
            self.assertRegex(out, "can still wake it: background command")
            self.assertEqual([], self.record()["lanes"]["deaf-lane"].get("stopped") or [])
            self.assertTrue(self.shells("deaf-lane"))
            self.assertEqual(0, self.fleet("wake")[0])
            self.assertEqual([], self.inbox("deaf-lane"))
        finally:
            for pid in self.shells("deaf-lane"):
                os.kill(pid, signal.SIGKILL)

    def test_nothing_is_ended_once_a_wake_was_asked_for(self):
        self.background("late-lane", self.CMD, "while :; do sleep 2; done")
        self.wait(lambda: len(self.shells("late-lane")) >= 2, "both shells")
        n = len(self.shells("late-lane"))
        fp.begin(fs.WHY)
        fp.update(phase="waking")
        f = {x["name"]: x for x in fp._facts()}["late-lane"]
        rec = {"id": "x", "since": time.time(), "lanes": {"late-lane": {}}}
        self.assertFalse(fs.one(rec, "late-lane", f, mock.Mock(stop_wakers=True)))
        self.assertEqual(n, len(self.shells("late-lane")))
        self.assertNotIn("stopped", rec["lanes"]["late-lane"])
        # and it is looked at again before each one, not only at the start
        fp.lift()
        fp.begin(fs.WHY)
        fp.update(phase="sleeping", runner={"pid": os.getpid(), "start": fp.start_of(os.getpid())})
        count, left = fs.stop_tasks(f, lambda t, *a: fp.update(phase="waking"))
        self.assertEqual((1, 1), (count, len(left)))

    def test_a_kill_between_the_note_and_its_marker_still_gives_one_pointer(self):
        f = self.ready("told-lane")
        fp.begin(fs.WHY)
        rec = {"id": "x", "lanes": {"told-lane": {"stopped": [{"tool": "Bash", "input": {"command": "watch it"}}]}}}
        with mock.patch.object(mesh, "pause_hold", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            fs.tell_stopped(rec)
        fs.tell_stopped(rec)
        fs.tell_stopped(rec)
        fp.lift()
        fp.finish()
        self.wait(lambda: self.typed(f), "the pointer")
        self.assertEqual((1, 1), (sum("stopped for it" in m["text"] for m in self.inbox("told-lane")), len(self.typed(f))))

    def test_a_subagents_monitor_is_not_the_sessions_to_start_again(self):
        self.ready("sub-lane")
        mon = {"tool": "Monitor", "input": {"command": "sub watch"}, "sub": True, "task_id": "m1"}
        rec = {"id": "x", "lanes": {"sub-lane": {"stopped": [mon]}}}
        fs.tell_stopped(rec)
        self.assertEqual([], self.inbox("sub-lane"))
        rec["lanes"]["sub-lane"]["stopped"] += [{"tool": "Bash", "input": {"command": "sub build"}, "sub": True},
                                                {"tool": "Monitor", "input": {"command": "own watch"}, "sub": None}]
        fs.tell_stopped(rec)
        text, = [m["text"] for m in self.inbox("sub-lane")]
        self.assertEqual((False, True, True), tuple(c in text for c in ("sub watch", "sub build", "own watch")))
        self.ready("part-lane")
        fs.tell_stopped({"id": "y", "lanes": {"part-lane": {"stopped": [dict(mon, still=[4242])]}}})
        text, = [m["text"] for m in self.inbox("part-lane")]
        self.assertEqual((False, True), ("Start again" in text, 'Monitor "no description, task m1" (process 4242)' in text))
        self.ready("deaf-lane")
        out, (mesh, real) = io.StringIO(), (sys.modules["fleet_mesh"], sys.modules["fleet_mesh"].deliver)
        mesh.deliver = lambda *a, **k: (_ for _ in ()).throw(OSError("box locked"))
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                fs.tell_stopped({"id": "z", "lanes": {"deaf-lane": {"stopped": [dict(mon, still=[4242])]}}})
        finally:
            mesh.deliver = real
        self.assertIn('(box locked): Monitor "no description, task m1" (process 4242)', out.getvalue())

    def test_a_sleep_whose_pause_is_gone_still_tells_what_was_stopped(self):
        self.ready("told-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        rec = self.record()
        rec["lanes"]["told-lane"]["stopped"] = [{"tool": "Bash", "input": {"command": "watch it"}}]
        fs.save(rec)
        fp.lift()  # what fleet restore does at its end
        self.fleet("wake")
        self.assertEqual("stale", self.last()["state"])
        self.assertEqual(1, sum("watch it" in m["text"] for m in self.inbox("told-lane")))

    def test_only_a_certain_match_is_ended(self):
        self.background("two-lane", self.CMD, self.CMD)
        self.wait(lambda: len(self.shells("two-lane")) >= 2, "both shells")
        got = []
        self.runs_now()  # else nothing would be ended, whatever matched
        f = self.fact("two-lane")
        count, left = fs.stop_tasks(f, lambda t, *a: got.append(t))
        self.assertEqual((0, 1, []), (count, len(left), got))  # one name: the two say the same
        self.assertGreaterEqual(len(self.shells("two-lane")), 2)

    def test_timers_inside_a_session(self):
        f = self.ready("timer-lane")
        now = time.time()

        def call(i, name, inp, res, at=now - 60, **kw):
            return [{"type": "assistant", "timestamp": iso(at), "message": {"content": [
                {"type": "tool_use", "id": i, "name": name, "input": inp}]}},
                {"type": "user", "timestamp": iso(at), "message": {"content": [
                    dict({"type": "tool_result", "tool_use_id": i, "content": res}, **kw)]}}]
        soon, past = time.localtime(now + 7200), time.localtime(now - 1800)

        def cron(t):
            return "%d %d %d %d *" % (t.tm_min, t.tm_hour, t.tm_mday, t.tm_mon)
        self.add(f, call("a", "CronCreate", {"cron": "*/5 * * * *", "recurring": True}, "Scheduled recurring task aa11 (x).")
                 + call("b", "CronCreate", {"cron": "1 2 * * *", "recurring": True}, "Scheduled recurring task bb22 (x).")
                 + call("c", "CronDelete", {"id": "bb22"}, "Cancelled job bb22.")
                 + call("d", "CronCreate", {"cron": cron(soon), "recurring": False}, "Scheduled one-shot task dd44 (x).")
                 + call("e", "CronCreate", {"cron": cron(past), "recurring": False}, "Scheduled one-shot task ee55 (x).", at=now - 3600)
                 + call("g", "CronCreate", {"cron": "7 * * * *", "recurring": True}, "no", is_error=True)
                 + call("h", "ScheduleWakeup", {"delaySeconds": 30}, "ok")
                 + call("i", "ScheduleWakeup", {"delaySeconds": 1200}, "ok"))
        got = fs.timers(f)
        self.assertEqual(3, len(got), got)
        self.assertIn("a timer it set itself (*/5 * * * *)", got)
        self.assertTrue(any(cron(soon) in x and "due" in x for x in got), got)
        self.assertTrue(any("a wakeup it set itself, due" in x for x in got), got)
        self.assertEqual([], fs.timers(f, since=now + 1))


class Until(Sleep):
    def setUp(self):
        super().setUp()
        self.calls = os.path.join(self.box.root, "launchctl.log")
        ctl = os.path.join(self.box.root, "launchctl")
        with open(ctl, "w") as fh:  # `print` finds what was bootstrapped and not booted out
            fh.write("#!/bin/bash\necho \"$*\" >> '%s'\ncase $1 in print) [ -e '%s.on' ];; bootstrap) touch '%s.on';; "
                     "bootout) [ -z \"$(cat '%s.stuck' 2>/dev/null)\" ] || { echo busy; exit 5; }; rm -f '%s.on';; esac\n" % ((self.calls,) * 5))
        os.chmod(ctl, os.stat(ctl).st_mode | stat.S_IXUSR)
        os.environ["FLEET_LAUNCHCTL"] = ctl
        p = mock.patch.object(timer.ls, "system", lambda: "Darwin")
        p.start()
        self.addCleanup(p.stop)
        os.environ["FLEET_LOGIN_START_SYSTEM"] = "Darwin"

    def plists(self):
        return sorted(os.listdir(self.agents)) if os.path.isdir(self.agents) else []

    def at(self, secs):
        return iso(time.time() + secs)

    def sleep(self, secs):
        code, out = self.fleet("sleep", "--wait", "30s", "--until", self.at(secs))
        self.assertEqual(0, code, out)
        return out

    def test_wakes_by_itself_once_and_leaves_nothing(self):
        self.ready("ok-lane")
        out = self.sleep(20)
        self.assertIn("the fleet wakes by itself at", out)
        sid = self.record()["id"]
        self.wait(lambda: self.last() and self.pause() is None, "the timed wake", 60)
        self.assertEqual("the timer", self.last()["wake"]["by"])
        self.wait(lambda: not self.plists(), "the end of the agent")
        self.wait(lambda: not timer.alive(self.last()["waker"]), "the end of the waker")
        n = self.log().count("== fleet wake")
        self.fleet("wake", "--fired", sid)
        self.assertEqual((1, 1), (n, self.log().count("== fleet wake")))

    @unittest.skipUnless(sys.platform == "darwin", "the LaunchAgent is macOS only")
    def test_the_agent_wakes_it_when_the_process_is_dead(self):
        self.ready("ok-lane")
        self.sleep(20)
        rec = self.record()
        os.kill(rec["waker"]["pid"], signal.SIGKILL)
        self.assertEqual(["%s%s.plist" % (timer.LABEL, rec["id"])], self.plists())
        self.assertEqual(0, self.fleet("sleep", "--agent", rec["id"])[0])  # too early
        self.assertEqual("asleep", self.pause()["phase"])
        self.wait(lambda: time.time() > rec["until"], "the time", 40)
        for _ in range(3):  # launchd fires again while the first one is at work
            self.assertEqual(0, self.fleet("sleep", "--agent", rec["id"])[0])
        self.wait(lambda: self.last() and not self.plists(), "the wake", 60)
        self.assertEqual(1, self.log().count("== fleet wake"))
        self.assertFalse(os.path.exists(self.calls + ".on"))

    @unittest.skipUnless(sys.platform == "darwin", "the LaunchAgent is macOS only")
    def test_a_wake_by_hand_removes_the_agent_and_names_one_that_stays(self):
        self.ready("ok-lane")
        self.sleep(600)
        w = self.record()["waker"]
        self.assertTrue(timer.alive(w))
        with open(self.calls + ".stuck", "w") as fh:
            fh.write("1")
        code, out = self.fleet("wake")
        self.assertEqual(0, code, out)
        self.assertRegex(out, "WARN the timed wake could not be removed: .*launchctl bootout")
        self.assertEqual([], self.plists())
        self.wait(lambda: not timer.alive(w), "the end of the waker")

    @unittest.skipUnless(sys.platform == "darwin", "the LaunchAgent is macOS only")
    def test_an_agent_of_a_sleep_that_is_gone_removes_itself_and_wakes_nothing(self):
        self.ready("ok-lane")
        self.sleep(600)
        rec = self.record()
        fp.lift()  # what fleet restore does at its end
        self.assertEqual(0, self.fleet("sleep", "--agent", rec["id"])[0])
        self.assertEqual([], self.plists())
        self.assertEqual("stale", self.last()["state"])
        self.assertNotIn("== fleet wake", self.log())

    @unittest.skipUnless(sys.platform == "darwin", "the LaunchAgent is macOS only")
    def test_an_agent_that_finds_another_run_at_work_stays(self):
        """A fleet restore holds the lock for a while after the pause is gone: what was stopped is still to be told."""
        self.ready("ok-lane")
        self.sleep(600)
        rec = self.record()
        rec["lanes"]["ok-lane"]["stopped"] = [{"tool": "Bash", "input": {"command": "watch it"}}]
        fs.save(rec)
        fp.lift()
        with fr.only_one():
            self.assertEqual(0, self.fleet("sleep", "--agent", rec["id"])[0])
        self.assertEqual((1, rec["id"], []), (len(self.plists()), (self.record() or {}).get("id"), self.inbox("ok-lane")))
        self.assertEqual(0, self.fleet("sleep", "--agent", rec["id"])[0])
        self.assertEqual(([], None), (self.plists(), self.record()))
        self.assertEqual(1, sum("watch it" in m["text"] for m in self.inbox("ok-lane")))

    def test_an_agents_own_file_goes_before_launchd_ends_it(self):
        fs.save({"id": "old", "at": fp.stamp(), "since": time.time(), "by": "x", "pauseId": "gone", "lanes": {}, "state": "asleep"})
        with mock.patch.object(timer, "drop_agents", return_value=[]) as drop:
            fs.agent("old")
        self.assertEqual({"old"}, {c[1].get("own") for c in drop.call_args_list})

    def test_a_time_that_is_over_is_refused(self):
        code, out = self.fleet("sleep", "--until", self.at(-60))
        self.assertEqual((1, None), (code, self.pause()), out)

    def test_nobody_fires_before_the_time(self):
        self.ready("ok-lane")
        self.sleep(600)
        self.assertEqual(0, self.fleet("wake", "--fired", self.record()["id"])[0])
        self.assertEqual("asleep", self.pause()["phase"])


class Status(Sleep):
    def test_turns_and_tokens_since_the_sleep_and_unknown_is_not_zero(self):
        f = self.ready("ok-lane")
        self.ready("kiro-lane", "kiro")
        self.assertEqual("the fleet is not asleep, and has not been", self.fleet("sleep", "--status")[1].strip())
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        _, out = self.fleet("sleep", "--status")
        self.assertIn("ok-lane: 0 turn(s), 0 tokens", out)
        self.assertRegex(out, r"kiro-lane: 0 turn\(s\), unknown tokens")
        rows = rows_of("claude", time.time() + 1, tokens=20000, text="hello from outside")
        rows[0].update(uuid="w1", origin={"kind": "human"}, promptSource="typed")
        rows[1].update(requestId="r1", uuid="w2")
        rows[1]["message"].update(id="m1", model="claude-x")
        with open(f, "a") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rows))
        with mock.patch.object(fs.time, "time", lambda now=time.time: now() + 5):
            use = fs.used(fs.read_record())
        self.assertEqual((1, 20000), (use["ok-lane"]["turns"], use["ok-lane"]["tokens"]))
        self.assertTrue(use["ok-lane"]["woke"])
        self.assertIsNone(use["kiro-lane"]["tokens"])

    def test_the_turn_after_the_wake_is_no_turn_asleep(self):
        """Its pointer names the whole second it was sent in, which is the second of the wake."""
        f = self.ready("ok-lane")
        self.assertEqual(0, self.fleet("sleep", "--wait", "30s")[0])
        time.sleep(1.1)  # the compact and the wake are not in one second
        self.assertEqual(0, self.fleet("wake")[0])
        rec = self.last()
        at = rec["wake"]["at"]
        self.add(f, [{"type": "user", "uuid": "w1", "timestamp": iso(time.time()), "origin": {"kind": "human"}, "promptSource": "typed",
                      "message": {"role": "user", "content": "[fleet] message from ROUTE: run peer_inbox to read it (sent %s)" % at}}])
        self.assertEqual((0, 0), tuple(fs.used(rec)["ok-lane"][k] for k in ("turns", "tokens")))


if __name__ == "__main__":
    unittest.main()
