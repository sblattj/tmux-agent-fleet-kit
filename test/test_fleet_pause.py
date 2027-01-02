#!/usr/bin/env python3
"""Issue #1053: fleet pause and fleet resume, the parts that need no tmux: lib/fleet_pause.py and what asks it
(fleet_mesh, fleet_schedule, fleet_limit_resume). The commands on a real tmux server are in test_fleet_pause.sh.
PAUSE_TEST_KIT=DIR runs it against another kit (a red run)."""
# own-tmux: new-session is an argv fixture inspected by scoped_tmux_argv, never executed.
import contextlib
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
KIT = os.environ.get("PAUSE_TEST_KIT") or os.path.dirname(HERE)
LIB = os.path.join(KIT, "lib")
sys.path.insert(0, HERE)
from no_host_tick import no_host_tick  # noqa: E402


def isolated_environment():
    for _k in [k for k in os.environ if k.startswith(("FLEET_", "TMUX"))]:
        del os.environ[_k]
    root = os.path.realpath(tempfile.mkdtemp(prefix="pause-"))
    no_host_tick(os.environ, root)
    os.environ.update(FLEET_STATE=os.path.join(root, "state"), FLEET_WAKE_SPAWN="0", FLEET_GOAL_REARM_SPAWN="0",
                      FLEET_RESUME_WAVE_WAIT="0", FLEET_RESUME_LOAD_WAIT="0", FLEET_PAUSE_GAP="0", FLEET_TEST_BOX_CHECK="off",
                      FLEET_PAUSE_POLL="0.05", FLEET_TMUX_SOCKET="pause-none-%d" % os.getpid(),
                      TMUX_TMPDIR=root, FLEET_WAKE_BACKOFF="0.05")
    return root


ROOT_DIR = isolated_environment()
sys.path.insert(0, LIB)
import fleet_mesh as mesh  # noqa: E402
import fleet_pause as fp  # noqa: E402
import fleet_schedule as sch  # noqa: E402


def tearDownModule():
    shutil.rmtree(ROOT_DIR, ignore_errors=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="st-", dir=ROOT_DIR)
        env = mock.patch.dict(os.environ, {"FLEET_STATE": self.st})
        env.start()
        self.addCleanup(env.stop)
        self.wakes, self.reopens = [], []
        self.roster({"W1": {"cli": "claude", "role": "worker", "status": "live", "pane": "%1", "session_id": "s1"},
                     "P1": {"cli": "claude", "role": "worker", "status": "parked", "session_id": "s2"}})

    def roster(self, r):
        with open(os.path.join(self.st, "roster.json"), "w") as f:
            json.dump(r, f)

    def put(self, rel, doc):
        p = os.path.join(self.st, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(doc if isinstance(doc, str) else json.dumps(doc))
        return p

    def patch(self, obj, name, new):
        p = mock.patch.object(obj, name, new)
        p.start()
        self.addCleanup(p.stop)

    def pause(self, **more):
        fp.write(dict({"on": True, "since": "2026-12-21T10:00:00Z", "by": "human", "reason": "test", "phase": "paused",
                       "told": []}, **more))

    def fake_lanes(self):
        """A wake and a reopen that only count. Everything before them in deliver() is the real thing."""
        real = mesh.wake

        def wake(frm, to, text, entry, line=""):
            if fp.on():  # the real one must turn itself off
                return real(frm, to, text, entry, line)
            self.wakes.append(to)
            return "typed", True, "ok"

        def reopen(to):
            self.reopens.append(to)
            r = mesh.load_roster()
            r[to]["status"] = "live"
            r[to]["pane"] = "%9"
            self.roster(r)
            return True, "reopened"
        self.patch(mesh, "wake", wake)
        self.patch(mesh, "reopen", reopen)
        self.patch(mesh, "stopped", lambda entry, to: False)
        self.patch(mesh, "live_despite_status", lambda to, entry: False)

    def rows(self, to):
        return [json.loads(x) for x in mesh._read_lines(mesh._inbox_path(to))]

    def run_cmd(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                rc = fp.main(list(argv))
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue()


class Reason(Base):
    def test_not_paused(self):
        self.assertIsNone(fp.reason())
        self.assertIsNone(fp.reason(for_message=True))

    def test_paused_names_who_and_how_to_end_it(self):
        self.pause()
        for w in ("the fleet is paused", "2026-12-21T10:00:00Z", "human", "test", "fleet resume"):
            self.assertIn(w, fp.reason())

    def test_damaged_file_counts_as_paused(self):
        for text in ("", "[]", "{", '{"on": true}'):
            self.put("pause.json", text)
            self.assertIn("can't be read", fp.reason() or "", text)

    def test_only_the_runner_may_start_lanes_and_never_for_a_message(self):
        me = {"pid": os.getpid(), "start": fp.start_of(os.getpid())}
        self.pause(runner=me)
        self.assertIsNone(fp.reason())
        self.assertIn("inbox", fp.reason(for_message=True))
        code = "import sys; sys.path.insert(0, %r); import fleet_pause as f; sys.exit(0 if f.reason() is None else 1)" % LIB
        self.assertEqual(0, subprocess.call([sys.executable, "-c", code]))

    def test_a_reused_pid_is_not_the_runner(self):
        self.pause(runner={"pid": os.getpid(), "start": "Mon Jan 1 00:00:00 2001"})
        self.assertIsNotNone(fp.reason())

    def test_a_stranger_is_not_the_runner(self):
        p = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        self.addCleanup(p.wait)
        self.addCleanup(p.stdin.close)
        self.pause(runner={"pid": p.pid, "start": fp.start_of(p.pid)})
        self.assertIsNotNone(fp.reason())


class Messages(Base):
    def setUp(self):
        super().setUp()
        self.fake_lanes()

    def test_pause_during_reopen_preserves_the_wake(self):
        def race(to):
            self.pause()
            return False, "exit 1: the fleet is paused"
        with mock.patch.object(mesh, "reopen", race):
            mesh.deliver("ROUTE", "P1", "before the pause")
        self.assertEqual(["P1"], fp.held())
        fp.lift()
        fp.flush()
        self.assertEqual(["P1"], self.wakes)

    def test_a_pause_over_before_reopen_returns_is_retried(self):
        real = mesh.reopen
        attempts = []
        def retry(to):
            attempts.append(to)
            return (False, "the fleet is paused") if len(attempts) == 1 else real(to)
        with mock.patch.object(mesh, "reopen", retry):
            mesh.deliver("ROUTE", "P1", "before the pause")
        self.assertEqual(["P1"], self.wakes)

    def test_new_pause_during_flush_same_lane(self):
        self.pause()
        mesh.deliver("ROUTE", "W1", "first")
        fp.lift()
        real = mesh.deliver
        def again(*args, **kwargs):
            result = real(*args, **kwargs)
            self.pause()
            real("ROUTE", "W1", "second")
            return result
        with mock.patch.object(mesh, "deliver", again):
            fp.flush()
        self.assertEqual(["W1"], fp.held())
        fp.lift()
        fp.flush()
        self.assertEqual(["W1", "W1"], self.wakes)
        self.assertEqual(4, len(self.rows("W1")))

    def test_bad_roster_is_not_an_empty_fleet(self):
        self.put("roster.json", "{")
        with self.assertRaises(OSError):
            fp._facts()
        os.unlink(os.path.join(self.st, "roster.json"))
        self.assertEqual([], fp._facts())

    def test_only_owned_running_panes_count(self):
        with mock.patch.dict(os.environ, PATH=self.st + os.pathsep + os.environ["PATH"]):
            def pane(dead):
                p = self.put("tmux", "#!/bin/sh\nprintf '%%%%1\\t%d\\t200\\t1\\tbash %s/launch/W1.sh\\n'\n" % (dead, self.st))
                os.chmod(p, 0o755)
                return next(f["paneAlive"] for f in fp._facts() if f["name"] == "W1")
            self.assertTrue(pane(0))
            self.assertFalse(pane(1))

    def test_no_answer_from_tmux_is_not_a_live_lane(self):
        os.chmod(self.put("tmux", "#!/bin/sh\nexit 1\n"), 0o755)
        with mock.patch.dict(os.environ, PATH=self.st + os.pathsep + os.environ["PATH"]):
            with self.assertRaises(OSError):
                fp._facts()

    def test_live_lane_gets_one_pointer_after_resume(self):
        self.pause()
        for i in range(3):
            res = mesh.deliver("ROUTE", "W1", "m%d" % i)
            self.assertIn("the fleet is paused", res)
            self.assertNotIn("FAILED", res)
        self.assertEqual(3, len(self.rows("W1")))
        self.assertEqual([], self.wakes)
        self.assertEqual(["W1"], fp.held())
        fp.lift()
        fp.flush()
        self.assertEqual(["W1"], self.wakes)
        self.assertEqual(["m0", "m1", "m2"], [r["text"] for r in self.rows("W1")][:3])
        self.assertEqual(4, len(self.rows("W1")))
        self.assertEqual([], fp.held())
        fp.flush()
        self.assertEqual(["W1"], self.wakes)

    def test_parked_lane_reopens_once_after_resume(self):
        self.pause()
        mesh.deliver("ROUTE", "P1", "a")
        mesh.deliver("DECIDE", "P1", "b")
        self.assertEqual([], self.reopens)
        self.assertEqual("parked", mesh.load_roster()["P1"]["status"])
        fp.lift()
        fp.flush()
        self.assertEqual((["P1"], ["P1"]), (self.reopens, self.wakes))

    def test_no_marker_for_a_message_that_never_wakes(self):
        self.pause()
        mesh.deliver("ROUTE", "W1", "note", record_only=True)
        mesh.deliver("ROUTE", "P1", "quiet", reopen=False)
        self.assertEqual([], fp.held())
        self.assertEqual((1, 1), (len(self.rows("W1")), len(self.rows("P1"))))

    def test_sender_is_not_asked_for_a_native_wake(self):
        self.patch(mesh, "native_route", lambda *a: True)
        self.pause()
        res = mesh.deliver("ROUTE", "W1", "m", native_ok=True)
        self.assertIn("send nothing more", res)
        self.assertNotIn("native", self.rows("W1")[0])

    def test_answer_steps_say_it_waits(self):
        self.pause()
        steps = {"commit_inbox": lambda w: w()}
        mesh.deliver("DECIDE", "W1", "1a", steps=steps)
        self.assertTrue(steps.get("wakeStopped"))
        self.assertEqual(["W1"], fp.held())

    def test_sender_racing_a_resume_wakes_the_lane_itself(self):
        self.pause()
        real = fp.hold

        def late(to, *a):
            fp.lift()  # the resume wins between the inbox line and the marker
            fp.flush()
            return real(to, *a)
        self.patch(fp, "hold", late)
        res = mesh.deliver("ROUTE", "W1", "m")
        self.assertEqual(["W1"], self.wakes, res)
        self.assertEqual([], fp.held())

    def test_many_senders_against_one_resume_lose_nothing(self):
        self.pause()
        code = ("import sys, os; sys.path.insert(0, %r); import fleet_pause as f\n"
                "for i in range(40): print(1 if f.hold('L%%d' %% i) else 0, flush=True)" % LIB)
        ps = [subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) for _ in range(4)]
        ps[0].stdout.readline()
        fp.lift()
        marked = set(fp.held())  # what the resume sees: no marker may appear after it
        outs = [p.communicate()[0] for p in ps]
        self.assertEqual(marked, set(fp.held()))
        self.assertTrue(all(p.returncode == 0 for p in ps), outs)

    def test_a_lane_that_read_its_messages_gets_nothing(self):
        self.pause()
        mesh.deliver("ROUTE", "W1", "m")
        with open(mesh._inbox_path("W1")[:-len(".jsonl")] + ".cursor", "w") as f:
            f.write("1")
        fp.lift()
        fp.flush()
        self.assertEqual(([], []), (self.wakes, fp.held()))
        self.assertEqual(1, len(self.rows("W1")))

    def test_a_resume_that_died_before_the_marker_went_is_finished_once(self):
        self.pause()
        mesh.deliver("ROUTE", "W1", "m")
        fp.lift()
        with mock.patch.object(fp.os, "unlink", side_effect=RuntimeError("died")):
            with self.assertRaises(RuntimeError):
                fp.flush()
        self.assertEqual(["W1"], fp.held())
        fp.flush()
        self.assertEqual([], fp.held())
        self.assertEqual(2, len(self.rows("W1")))  # the message and one pointer line, not two

    def test_failed_wakes_still_have_a_manual_retry(self):
        self.pause()
        mesh.deliver("ROUTE", "W1", "retry me")
        fp.lift()
        with mock.patch.object(mesh, "deliver", return_value="FAILED") as send:
            for _ in range(fp.FLUSH_TRIES):
                fp.flush()
            self.assertEqual(["W1"], fp.held())
            fp.main(["tick"])
            self.assertEqual(fp.FLUSH_TRIES, send.call_count)
        fp.flush()
        self.assertEqual(["W1"], self.wakes)

    def test_one_broken_lane_does_not_hold_up_the_rest(self):
        self.pause()
        mesh.deliver("ROUTE", "P1", "a")
        mesh.deliver("ROUTE", "W1", "b")
        fp.lift()
        real = mesh.deliver
        self.patch(mesh, "deliver", lambda frm, to, *a, **k: 1 / 0 if to == "P1" else real(frm, to, *a, **k))
        out = fp.flush()
        self.assertEqual(["W1"], self.wakes)
        self.assertEqual(["P1"], fp.held())
        self.assertTrue(any(x.startswith("WARN P1") for x in out), out)

    def test_pausing_again_during_the_flush_keeps_the_rest(self):
        self.pause()
        mesh.deliver("ROUTE", "P1", "a")
        mesh.deliver("ROUTE", "W1", "b")
        fp.lift()
        real = mesh.deliver

        def deliver(frm, to, *a, **k):
            r = real(frm, to, *a, **k)
            self.pause()
            return r
        self.patch(mesh, "deliver", deliver)
        fp.flush()
        self.assertEqual(["W1"], fp.held())
        self.assertEqual(["P1"], self.wakes)

    def test_a_damaged_marker_still_wakes(self):
        self.pause()
        mesh.deliver("ROUTE", "W1", "b")
        self.put("pause-held/W1.json", "{")
        fp.lift()
        fp.flush()
        self.assertEqual((["W1"], []), (self.wakes, fp.held()))


class Wakers(Base):
    """What was already waiting to wake a lane when the pause began."""

    def entry(self):
        return mesh.load_roster()["W1"]

    def unread(self):
        self.put("inbox/W1.jsonl", json.dumps({"id": "x1", "at": "2026-12-21T09:00:00Z", "from": "ROUTE", "to": "W1",
                                               "text": "m"}) + "\n")

    def test_wake_defers(self):
        self.pause()
        self.patch(mesh, "_run", lambda *a, **k: self.fail("ran something"))
        for cli in ("claude", "codex", "opencode", "kiro", "agy"):
            how, ok, detail = mesh.wake("ROUTE", "W1", "m", dict(self.entry(), cli=cli))
            self.assertTrue(ok and detail.startswith("deferred"), (cli, how, detail))
        self.assertEqual(["W1"], fp.held())
        fp.lift()

    def test_acp_wake_defers(self):
        self.pause()
        how, ok, detail = mesh.wake("ROUTE", "W1", "m", dict(self.entry(), transport="acp"))
        self.assertTrue(ok and detail.startswith("deferred"), (how, detail))

    def test_type_wake_types_nothing(self):
        self.pause()
        self.patch(mesh, "_type_wake_roomy", lambda *a, **k: self.fail("typed"))
        res = mesh.type_wake("%1", "note", "claude", lane="W1")
        self.assertIsNone(res[0])
        self.assertIn("paused", res[1])

    def test_wake_later_ends_and_leaves_the_marker(self):
        self.unread()
        self.pause()
        self.patch(mesh, "type_wake", lambda *a, **k: self.fail("typed"))
        with mock.patch.dict(os.environ, {"FLEET_WAKE_DEFER_MAX": "0.2"}):
            self.assertIn("paused", mesh.wake_later("W1"))
        self.assertEqual(["W1"], fp.held())

    def test_codex_desk_retry_ends_and_leaves_the_marker(self):
        self.roster({"W1": {"cli": "codex", "role": "decide", "status": "live", "pane": "%1", "session_id": "s1"}})
        self.unread()
        self.pause()
        self.patch(mesh, "_run", lambda *a, **k: self.fail("queued a prompt"))
        self.assertIn("paused", mesh.codex_desk_retry("W1", sleep=lambda s: None))
        self.assertEqual(["W1"], fp.held())

    def test_doorbell_keeps_still_until_resume(self):
        self.unread()
        self.pause()
        woken = mesh._woken("W1")
        with mock.patch.dict(os.environ, {"FLEET_REWAKE_MAX": "0.3", "FLEET_REWAKE_POLL": "0.05"}):
            self.assertNotIn("unread", mesh.rewake("W1")[1])
        self.assertEqual(woken, mesh._woken("W1"))
        fp.lift()
        with mock.patch.dict(os.environ, {"FLEET_REWAKE_MAX": "0.3", "FLEET_REWAKE_POLL": "0.05"}):
            self.assertIn("1 unread", mesh.rewake("W1")[1])

    def test_reopen_or_heal_is_held_not_failed(self):
        self.pause()
        self.patch(mesh, "reopen", lambda to: self.fail("reopened"))
        self.patch(mesh, "live_despite_status", lambda to, entry: False)
        prefix, _, detail = mesh.reopen_or_heal("ROUTE", "P1", mesh.load_roster()["P1"])
        self.assertIsNone(prefix)
        self.assertTrue(mesh.held_by_restart(detail), detail)
        self.assertEqual(["P1"], fp.held())

    def test_no_new_pane_or_server(self):
        self.pause()
        self.assertIn("paused", mesh.server_hold() or "")
        self.assertIn("paused", " ".join(mesh.scoped_tmux_argv(["tmux", "-L", os.environ["FLEET_TMUX_SOCKET"], "new-session", "-d"])))

    def test_goal_rearm_types_nothing_and_stays_owed(self):
        self.put("goal-wait/W1.json", {"at": "2026-12-21T09:00:00Z", "goal": "/x/g.json"})
        owed = self.put("goal-wait/.W1.owed", {"lane": "W1", "at": "2026-12-21T09:00:00Z", "sid": "s1", "since": time.time()})
        self.pause()
        self.patch(mesh, "_goal_rearm_locked", lambda *a, **k: self.fail("went on"))
        for owed_flag in (True, False):
            self.assertIn("paused", mesh.goal_rearm("W1", owed=owed_flag, wait=0))
        self.assertTrue(os.path.exists(owed))
        self.assertTrue(os.path.exists(os.path.join(self.st, "goal-wait", "W1.json")))

    def test_a_goal_rearm_that_was_waiting_stops(self):
        for cli in ("claude", "codex", "kiro"):
            self.roster({"W1": {"cli": cli, "role": "worker", "status": "live", "session_id": "s1"}})
            self.put("goal-wait/W1.json", {"at": "2026-12-21T09:00:00Z", "goal": "/x/g.json"})
            self.patch(mesh, "_drop_foreign_marker", lambda *a: None)
            self.patch(mesh, "_rearm_wait_now", lambda to, e, m: (m, None))
            self.patch(mesh, "_rearm_alert", lambda *a, **k: self.fail("told ROUTE it failed"))
            real, n = time.sleep, []

            def nap(s):
                n.append(s)
                self.pause()
                real(0.01)
            with mock.patch.object(mesh.time, "sleep", nap):
                res = mesh._goal_rearm_locked("W1", False, wait=5, alert=True)
            self.assertIn("paused", res, cli)
            self.assertTrue(os.path.exists(os.path.join(self.st, "goal-wait", "W1.json")), cli)
            fp.lift()

    def test_limit_resume_types_nothing(self):
        import fleet_account_dialog as ad
        import fleet_limit_resume as lr
        self.pause()
        self.patch(ad, "entry_of", lambda name: self.fail("went on"))
        self.assertEqual("none", lr.step("W1"))


class PauseRaces(Base):
    """Pausing and resuming at a bad moment: no retry used up, no second pointer, no key, no false "woken"."""

    def setUp(self):
        super().setUp()
        self.typed, self.started = [], []
        self.patch(mesh, "stopped", lambda *a: False)
        self.patch(mesh, "not_own_pane", lambda *a: None)
        self.patch(mesh, "_wake_signin", lambda *a: None)
        self.patch(mesh, "mesh_stale", lambda: None)
        self.patch(mesh, "notice", lambda *a: None)
        self.patch(mesh, "live_despite_status", lambda *a: True)
        self.patch(mesh, "settle_box", lambda *a: True)
        self.patch(mesh, "_PaneLock", lambda pane: contextlib.nullcontext(True))
        self.patch(mesh, "spawn_waker", lambda to: self.started.append(to) or True)
        self.patch(mesh, "_waker_running", lambda to: False)  # it died with its sender's job

        def type_it(pane, note, cli, still, lane):
            if still and not still():
                return True, "skipped (0 unread at fire time)"
            self.typed.append(lane)
            return True, "ok"
        self.patch(mesh, "_type_wake_roomy", type_it)

    def now_paused(self):
        self.pause(since=fp.stamp())

    def line(self, to="W1"):
        mesh._append_line(mesh._inbox_path(to), json.dumps({"id": "a", "at": mesh.now(), "from": "BG", "to": to, "text": "hello"}))

    def deferred_since(self, ago, refused, **more):
        self.line()
        mesh.note_deferred("W1", "no server", refused=refused)
        rec = mesh._deferred("W1")
        rec.update(since=fp.stamp(time.time() - ago), **more)
        if "alerted" in more:
            rec["alerted"] = rec["since"]
        self.put("wake/W1.deferred", rec)

    def test_a_pause_between_the_look_and_the_typing_holds_the_wake(self):
        self.patch(mesh, "not_own_pane", lambda *a: self.now_paused())
        res = mesh.deliver("BG", "W1", "hello")
        self.assertTrue(fp.on(), "control: the pause never began in the middle")
        self.assertFalse(mesh.wake_landed(res), res)
        self.assertEqual((["W1"], [], []), (fp.held(), self.started, self.typed), res)
        self.assertIsNone(mesh._deferred("W1"))
        self.patch(mesh, "not_own_pane", lambda *a: None)
        fp.lift()
        fp.flush(resume=True)
        self.assertEqual(["W1"], self.typed)

    def test_a_pause_at_a_sign_in_screen_holds_the_wake(self):
        def signin(*a):
            self.now_paused()
            return "login"
        self.patch(mesh, "_wake_signin", signin)
        res = mesh.deliver("BG", "W1", "hello")
        self.assertFalse(mesh.wake_landed(res), res)
        self.assertEqual((["W1"], []), (fp.held(), self.started), res)

    def test_paused_time_does_not_count_against_a_deferred_wake(self):
        for refused in (True, False):
            with self.subTest(refused=refused):
                self.started.clear()
                self.deferred_since(2060, refused)
                self.pause(since=fp.stamp(time.time() - 2000))
                fp.lift()
                self.assertEqual([], mesh.deferred_wake_tick())
                self.assertEqual(["W1"], self.started)
                self.assertAlmostEqual(60, time.time() - mesh._iso_epoch(mesh._deferred("W1")["since"]), delta=5)
                mesh.clear_deferred("W1")

    def test_a_lock_that_can_not_be_opened_keeps_only_its_own_lane_back(self):
        for lane in ("A1", "W1", "Z1"):
            mesh.note_deferred(lane, "busy")
            rec = mesh._deferred(lane)
            rec["since"] = "2026-01-01T00:00:00Z"
            self.put("wake/%s.deferred" % lane, rec)
        for lane in ("A1", "Z1"):  # one of them is listed before W1 or after it, whatever the order
            lock = os.path.join(self.st, "wake", ".%s.warn.lock" % lane)
            if os.path.exists(lock):
                os.remove(lock)
            os.mkdir(lock)
        real = os.listdir
        with mock.patch.object(mesh.os, "listdir", lambda d: sorted(real(d))):
            mesh.deferrals_skip(mesh._iso_epoch("2026-01-01T00:00:00Z"))
        self.assertAlmostEqual(0, time.time() - mesh._iso_epoch(mesh._deferred("W1")["since"]), delta=5)
        self.assertEqual("2026-01-01T00:00:00Z", mesh._deferred("A1")["since"])

    def test_a_wake_deferred_during_the_pause_starts_at_its_end(self):
        self.deferred_since(500, True)
        self.pause(since=fp.stamp(time.time() - 2000))
        fp.lift()
        self.assertAlmostEqual(0, time.time() - mesh._iso_epoch(mesh._deferred("W1")["since"]), delta=5)

    def test_a_wake_route_was_told_of_stays_told_of(self):
        self.deferred_since(3000, True, alerted=True)
        self.pause(since=fp.stamp(time.time() - 2000))
        fp.lift()
        rec = mesh._deferred("W1")
        self.assertEqual(rec["since"], rec["alerted"])
        mesh.deferred_wake_tick()
        self.assertEqual([], self.rows("ROUTE"))

    def test_a_damaged_pause_or_wake_file_never_stops_a_resume(self):
        self.deferred_since(60, True)
        self.put("wake/P1.deferred", "{")
        self.put("wake/P2.deferred", "[]")
        self.put("pause.json", "{")
        fp.lift()
        self.assertFalse(fp.on())
        self.assertAlmostEqual(60, time.time() - mesh._iso_epoch(mesh._deferred("W1")["since"]), delta=5)

    def test_a_busy_box_whose_waker_died_gets_another(self):
        self.deferred_since(60, False)
        self.assertEqual([], mesh.deferred_wake_tick())
        self.assertEqual(["W1"], self.started)
        self.deferred_since(400, False)  # still said to ROUTE after FLEET_WAKE_DEFER_WARN_MIN
        self.assertIn("deferred 6m", " ".join(mesh.deferred_wake_tick()))
        self.assertEqual(["W1", "W1"], self.started)
        self.patch(mesh, "_waker_running", lambda to: True)
        mesh.deferred_wake_tick()
        self.assertEqual(["W1", "W1"], self.started)

    def test_a_wake_that_beat_the_resume_is_not_sent_twice(self):
        self.now_paused()
        mesh.deliver("A", "W1", "one")
        fp.lift()
        mesh.deliver("A", "W1", "two")
        self.assertEqual(["W1"], self.typed, "control")
        out = fp.flush(resume=True)
        self.assertEqual((["W1"], []), (self.typed, fp.held()), out)

    def test_a_lane_told_to_stop_is_told_to_go_on_even_so(self):
        self.now_paused()
        mesh.deliver("A", "W1", "one")
        rec = json.load(open(os.path.join(self.st, "pause-held", "W1.json")))
        self.put("pause-held/W1.json", dict(rec, told=True))
        fp.lift()
        mesh.deliver("A", "W1", "two")
        fp.flush(resume=True)
        self.assertEqual(["W1", "W1"], self.typed)
        self.assertIn(mesh.RESUMED, self.rows("W1")[-1]["text"])

    def test_a_wake_that_went_out_before_the_pause_is_told_as_held(self):
        """wake()'s own check: _wake_once would say the message was not sent again."""
        self.now_paused()
        self.patch(mesh, "maybe_sent", lambda *a: True)
        how, ok, detail = mesh.wake("ROUTE", "W1", "m", mesh.load_roster()["W1"])
        self.assertEqual(("fleet pause", True), (how, ok), detail)
        self.assertIn("deferred", detail)
        self.assertEqual(["W1"], fp.held())


class PausedBox(Base):
    def test_a_pointer_left_in_a_box_gets_no_key_while_paused(self):
        keys = []
        self.patch(mesh, "not_own_pane", lambda *a: None)
        self.patch(mesh, "mesh_stale", lambda: None)
        self.patch(mesh, "_PaneLock", lambda pane: contextlib.nullcontext(True))
        self.patch(mesh, "_tidy", lambda pane, need: keys.append("tidy") or "one")
        self.patch(mesh, "_box", lambda pane, want: ("", None, None))
        self.patch(mesh, "_submit", lambda *a: keys.append("enter") or (True, "ok"))
        self.pause()
        self.assertFalse(mesh.settle_box("W1"))
        self.assertEqual([], keys)
        fp.lift()
        self.assertTrue(mesh.settle_box("W1"))
        self.assertEqual(["tidy", "enter"], keys)


class Timers(Base):
    def setUp(self):
        super().setUp()
        self.patch(sch, "version", lambda: 1)

    def test_schedule_waits_and_names_the_pause(self):
        self.assertNotIn("paused", str(sch.blocked()))
        self.pause()
        self.assertIn("paused", sch.blocked())
        self.assertIn("paused", sch.ensure())

    def test_a_job_that_was_just_picked_does_not_start(self):
        self.pause()
        job = sorted(sch.JOBS)[0]
        code = ("import sys; sys.path.insert(0, %r); import fleet_schedule as s\n"
                "s.command = lambda j: sys.exit('started')\nsys.exit(s.run_job(%r))" % (LIB, job))
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual((0, ""), (r.returncode, r.stderr))
        self.assertFalse(sch.read(job + ".json").get("startedAt"))

    def test_a_persons_hold_stays(self):
        hold = sch.path("hold")
        os.makedirs(os.path.dirname(hold), exist_ok=True)
        open(hold, "w").close()
        self.patch(fp, "scan", lambda me=None: [])
        self.assertEqual(0, self.run_cmd("pause", "--wait", "0")[0])
        self.assertEqual(0, self.run_cmd("resume")[0])
        self.assertTrue(os.path.exists(hold))

    def test_pause_does_not_make_a_hold(self):
        self.patch(fp, "scan", lambda me=None: [])
        self.run_cmd("pause", "--wait", "0")
        self.assertFalse(os.path.exists(sch.path("hold")))


class Scan(Base):
    def setUp(self):
        super().setUp()
        self.facts = []
        self.patch(fp, "_facts", lambda: self.facts)
        self.patch(fp, "_pushes", lambda mesh_, fs: [])
        self.patch(mesh, "_read_screen", lambda pane: ("", 0, 0, False))

    def lane(self, name="W1", **kw):
        self.facts.append(dict({"name": name, "cli": "claude", "role": "worker", "paneAlive": True, "pane": "%1",
                                "turn": "idle", "shell": False, "session_id": "s1", "launchedAt": 0}, **kw))

    def kinds(self, me=""):
        return [(i["kind"], i["name"]) for i in fp.left(fp.scan(me))]

    def test_nothing_runs(self):
        self.lane()
        self.assertEqual([], fp.scan(""))

    def test_turns(self):
        self.lane("A", turn="open")
        self.lane("B", turn="dialog")
        self.lane("C", turn="unknown", cli="agy")
        self.lane("D")
        self.lane("E", paneAlive=False, turn="open")
        self.assertEqual([("turn", "A"), ("dialog", "B"), ("unknown", "C")], self.kinds())

    def test_a_turn_nobody_reports_is_not_idle(self):
        self.lane("A", turn=None)
        self.assertEqual([("unknown", "A")], self.kinds())

    def test_the_callers_own_turn_does_not_count(self):
        self.lane("ROUTE", role="route", turn="open", shell=True)
        self.lane("A", turn="open")
        self.assertEqual([("turn", "A")], self.kinds("ROUTE"))

    def test_tasks_of_reads_the_subagents_too(self):
        def started(i, tool):
            at = "2026-12-21T10:00:00Z"
            return "".join(json.dumps(r) + "\n" for r in (
                {"type": "assistant", "timestamp": at, "message": {"content": [
                    {"type": "tool_use", "id": i, "name": tool, "input": {"command": "sleep " + i, "persistent": True}}]}},
                {"type": "user", "timestamp": at, "toolUseResult": {"backgroundTaskId": "t" + i}, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": i, "content": "x"}]}}))
        self.put("claude/projects/p/s1.jsonl", started("1", "Bash"))
        self.put("claude/projects/p/s1/subagents/agent-a.jsonl", started("2", "Monitor") + started("3", "Bash"))
        with mock.patch.dict(os.environ, {"FLEET_CLAUDE_HOME": os.path.join(self.st, "claude")}):
            tasks = fp.tasks_of({"name": "D", "session_id": "s1"})
        self.assertEqual([("t1", "Bash", None), ("t2", "Monitor", True), ("t3", "Bash", True)],
                         sorted((t["task_id"], t["tool"], t.get("sub")) for t in tasks))

    def test_background_command_of_a_lane_whose_turn_ended(self):
        self.lane("A", shell=True)
        self.assertEqual([("background", "A")], self.kinds())

    def test_a_desk_that_only_watches_is_a_note(self):
        import fleet_bg_tasks
        d = os.path.join(self.st, "ch", "projects", "p")
        os.makedirs(d)
        open(os.path.join(d, "s1.jsonl"), "w").close()
        self.lane("INBOX", role="inbox", shell=True)
        with mock.patch.dict(os.environ, {"FLEET_CLAUDE_HOME": os.path.join(self.st, "ch")}):
            with mock.patch.object(fleet_bg_tasks, "live", lambda *a, **k: [{"tool": "Monitor"}]):
                self.assertEqual(([], ["monitor"]), (self.kinds(), [i["kind"] for i in fp.scan("")]))
            with mock.patch.object(fleet_bg_tasks, "live", lambda *a, **k: [{"tool": "Monitor"}, {"tool": "Bash"}]):
                self.assertEqual([("background", "INBOX")], self.kinds())
            with mock.patch.object(fleet_bg_tasks, "live", lambda *a, **k: []):
                self.assertEqual([("background", "INBOX")], self.kinds())

    def test_typed_text_is_named_never_shown(self):
        self.patch(mesh, "draft_reason", lambda s, x, y: "typed text in the input")
        self.patch(mesh, "_read_screen", lambda pane: ("> my secret words", 3, 0, False))
        self.lane("A")
        out = fp.scan("")
        self.assertEqual([("typed", "A")], [(i["kind"], i["name"]) for i in out])
        self.assertNotIn("secret", json.dumps(out))

    def test_a_source_that_cannot_be_read_is_not_safe(self):
        self.patch(fp, "_facts", lambda: 1 / 0)
        self.assertEqual([("unreadable", "the lanes")], self.kinds())
        self.put("browser-jobs/jobs.json", "{")
        self.assertIn(("unreadable", "browser jobs"), self.kinds())

    def test_open_sign_in_and_held_auth_lock(self):
        import fleet_auth as au
        self.put("auth/slot.json", {"id": "SI-7", "at": au.now_iso(), "by": "AUTH", "for": "W1"})
        self.assertEqual([("sign-in", "SI-7")], self.kinds())
        os.unlink(os.path.join(self.st, "auth", "slot.json"))
        with open(os.path.join(self.st, "auth", ".lock"), "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual([("auth-lock", "auth-lock")], self.kinds())
        self.assertEqual([], self.kinds())

    def test_a_sign_in_slot_that_cannot_be_read(self):
        self.put("auth/slot.json", "{")
        self.assertEqual("sign-in", self.kinds()[0][0])

    def test_an_expired_sign_in_is_a_note(self):
        self.put("auth/slot.json", {"id": "SI-7", "at": "2020-01-01T00:00:00Z"})
        self.assertEqual([], self.kinds())

    def test_test_slot_and_its_queue(self):
        tool = [sys.executable, os.path.join(KIT, "bin", "fleet-test-slot")]
        ps = []

        def stop():
            for p in ps:
                p.terminate()
                p.wait()
        self.addCleanup(stop)
        for h in ("lane-a", "lane-b"):
            ps.append(subprocess.Popen(tool + ["run", "--slots", "1", "--holder", h, "--", "sleep", "60"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            end = time.time() + 20
            while time.time() < end and ("lane-" + h[-1]) not in str(self.kinds()):
                time.sleep(0.05)
        self.assertEqual([("test-slot", "lane-a"), ("test-queue", "lane-b")], self.kinds())

    def test_running_schedule_job(self):
        job = sorted(sch.JOBS)[0]
        p = self.put("schedule/x", "")
        os.unlink(p)
        with open(sch.path(job + ".lock"), "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual([("job", job)], self.kinds())

    def test_browser_job(self):
        self.put("browser-jobs/jobs.json", {"jobs": [{"id": "B1", "state": "running", "from": "W1"},
                                                     {"id": "B2", "state": "waiting"}]})
        self.assertEqual([("browser-job", "B1")], self.kinds())

    def test_side_run(self):
        import fleet_side
        me = os.getpid()
        with open(self.put("side.jsonl", ""), "w"):
            pass
        self.patch(fleet_side, "rows", lambda parent=None: [{"id": "S1", "status": "running", "pid": me, "parent": "W1"},
                                                            {"id": "S2", "status": "done"},
                                                            {"id": "S3", "status": "running", "pid": 1}])
        self.patch(fleet_side, "whose", lambda r, t=None: False if r["id"] == "S3" else None)
        self.assertEqual([("side", "S1")], self.kinds())

    def test_the_relay_agent_is_a_note(self):
        """It is a side run of ROUTE that never ends by itself, and it only writes what comes in to an inbox."""
        import fleet_side
        self.patch(fleet_side, "rows", lambda parent=None: [{"id": "S1", "status": "running", "pid": os.getpid(),
                                                             "parent": "ROUTE", "host": "relay"}])
        self.patch(fleet_side, "whose", lambda r, t=None: True)
        self.assertEqual([], self.kinds())
        self.assertIn(("relay", "S1"), [(i["kind"], i["name"]) for i in fp.scan("")])

    def test_lifecycle_commands_and_gates(self):
        self.put("moves/W1/transaction.json", {})
        gate = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "fleet-release-gate", "run"])
        self.addCleanup(gate.wait)
        self.addCleanup(gate.kill)
        self.put("release-gate/abc123.lock", "%d\n" % gate.pid)
        self.put("release-gate/dead.lock", "99999999\n")
        self.put("release-gate/reused.lock", "%d\n" % os.getpid())  # a later program has the number, after a power cut
        lock = self.put("move-locks/P1.lock", "")
        os.makedirs(os.path.join(self.st, "locks"), exist_ok=True)
        os.symlink(str(os.getpid()), os.path.join(self.st, "locks", "desks-layout"))
        with open(lock) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual({("command", "P1"), ("move", "W1"), ("command", "desks"), ("release-gate", "abc123.lock")},
                             set(self.kinds()))
        self.assertNotIn(("command", "P1"), self.kinds())

    def test_keys_being_typed_into_a_lane(self):
        self.put("wake/x", "")
        with mesh._PaneLock("%1"):
            self.assertEqual("typing", self.kinds()[0][0])
        lock = self.put("goal-wait/.W1.lock", "")
        with open(lock) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual([("goal-rearm", "W1")], self.kinds())
        self.assertEqual([], self.kinds())

    def test_a_send_under_way(self):
        import fleet_outbox as ob
        od = os.path.join(self.st, "outbox")
        os.makedirs(od)
        self.patch(ob, "ODIR", od)
        self.patch(ob, "load_ledger", lambda: {"O1": {"sendSnapshot": "x"}, "O2": {"state": "staged"}, "O3": {"sendSnapshot": "old"}})
        self.patch(ob, "snapshot_active", lambda m: m["sendSnapshot"] == "x")
        self.patch(ob, "Locked", lambda *a: contextlib.nullcontext())
        self.assertEqual([("send", "O1")], self.kinds())


class Pushes(Base):
    def test_a_publish_started_by_the_caller_is_checked_again_before_stop(self):
        import fleet_restart as restart
        self.patch(fp, "_facts", lambda: [dict(name="ROUTE", pane="%1", paneAlive=True, turn="open")])
        self.patch(fp, "_typed", lambda *args: None)
        self.patch(fp, "_lines", lambda argv, **k: "11 10 gh release create v1" if argv[0] == "ps" else "%1 10")
        self.assertEqual(["publish"], [i["kind"] for i in fp.left(restart._busy("ROUTE", "ROUTE"))])

    def test_pause_removed_during_handoff_aborts_restart(self):
        import fleet_restart as restart
        self.pause()
        self.patch(restart, "snapshot", lambda: {"W1": dict(name="W1", live=True, index=1, role="worker")})
        self.patch(restart, "lifecycle", lambda *args: os.unlink(fp.path()) or 0)
        with self.assertRaises(RuntimeError):
            restart.make_record("", [], set())
        self.assertFalse(os.path.exists(fp.record_path()))

    def test_a_failed_handoff_prevents_the_first_stop(self):
        import fleet_restart as restart
        self.patch(restart, "snapshot", lambda: {"W1": dict(name="W1", live=True, index=1, role="worker")})
        self.patch(restart, "lifecycle", lambda *args: 1)
        with self.assertRaises(RuntimeError):
            restart.make_record("", [], set())
        self.assertFalse(os.path.exists(fp.record_path()))


    def test_a_push_in_a_lanes_process_tree(self):
        ps = "\n".join(["10 1 claude --resume s1 how do I git push this", "11 10 /bin/zsh -c cd x && git push origin b",
                        "12 11 git push origin b", "20 1 claude", "21 20 python3 train.py", "30 1 git push elsewhere",
                        "40 1 claude", "41 40 git -C /r status", "50 1 claude", "51 50 gh release create v1"])
        self.patch(fp, "_lines", lambda argv, **k: ps if argv[0] == "ps" else "%1 10\n%2 20\n%4 40\n%5 50")
        fs = [{"name": n, "pane": p} for n, p in (("A", "%1"), ("B", "%2"), ("D", "%4"), ("E", "%5"))]
        out = fp._pushes(mesh, fs)
        self.assertEqual([("publish", "A"), ("publish", "E")], [(i["kind"], i["name"]) for i in out])

    def test_forms(self):
        for t in ("git push", "git -C /r push -u o b", "npm publish --provenance", "sh -c 'gh release upload v1 a'"):
            self.assertTrue(fp.PUSHES.search(t), t)
        for t in ("git pull", "git log --grep=push", "git stash list", "gh release view v1", "npm run publish-docs"):
            self.assertFalse(fp.PUSHES.search(t), t)


class Waves(Base):
    def setUp(self):
        super().setUp()
        os.environ.update(FLEET_RESUME_WAVE_WAIT="0", FLEET_RESUME_LOAD_WAIT="0")

    def test_restore_order_and_barrier(self):
        import fleet_restart as restart
        events = []
        self.patch(restart, "fleet", lambda *a, **k: events.append("desk"))
        self.patch(restart, "lifecycle", lambda op, name, *a, **k: events.append(name))
        self.patch(fp, "_facts", lambda: events.append("check") or [
            dict(name=n, paneAlive=True) for n in ("ROUTE", "A", "B", "C")])
        os.environ["FLEET_RESUME_WAVE_SIZE"] = "2"
        restart.start_lanes([dict(name=n, role="route" if n == "ROUTE" else "worker")
                             for n in ("C", "A", "ROUTE", "B")], [])
        self.assertEqual(events, ["desk", "check", "A", "B", "check", "C", "check"])

    def test_overload_has_deadline(self):
        os.environ["FLEET_RESUME_LOAD_WAIT"] = "2"
        self.patch(os, "getloadavg", lambda: (1e6, 0, 0))
        clock = [0]
        self.patch(time, "monotonic", lambda: clock[0])
        self.patch(time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
        out = []
        fp.wait_load(out)
        self.assertEqual(clock, [2])
        self.assertIn("load", str(out))

    def test_resume_desks_first(self):
        self.fake_lanes()
        self.roster({n: dict(cli="claude", pane="%9", role=r) for n, r in [("A", "worker"), ("ROUTE", "route")]})
        self.pause(told=["A", "ROUTE"])
        self.patch(fp, "_facts", lambda: [dict(name=n, paneAlive=True) for n in ("A", "ROUTE")])
        fp.lift()
        fp.flush()
        self.assertEqual(["ROUTE", "A"], self.wakes)

    def test_missing_goal_retry_only_empty(self):
        self.patch(fp, "_facts", lambda: [dict(name="W1", paneAlive=True, goalState="stopped", turn="idle")])
        retry = mock.Mock()
        self.patch(mesh, "_spawn_rearm", retry)
        self.patch(mesh, "owed_now", lambda *a: ({"at": "then"}, None))
        for empty in (False, True):
            self.patch(mesh, "_at_empty_prompt", lambda *a: empty)
            out = []
            fp.confirm_wave(["W1"], {"W1"}, out, retry=True)
            self.assertIn("fleet goal-rearm W1", str(out))
            self.assertEqual(retry.call_count, int(empty))


    def test_restore_retries_only_lost_active_goal(self):
        self.pause(phase="restoring", runner={"pid": os.getpid(), "start": fp.start_of(os.getpid())})
        self.patch(fp, "_facts", lambda: [dict(name="W1", paneAlive=True, goalState="stopped", turn="idle", session_id="s1")])
        self.patch(mesh, "_at_empty_prompt", lambda *a: True)
        attempt = mock.Mock(return_value=(1, "SKIP"))
        self.patch(mesh, "goal_rearm_now", attempt)
        for waiting in (True, False):
            self.patch(mesh, "read_goal_wait", lambda n: {"calls": ["R1"]} if waiting else None)
            fp.confirm_wave(["W1"], {"W1"}, [], restoring={"W1": {"session_id": "s1"}})
            self.assertEqual(attempt.call_count, int(not waiting))


    def test_live_missing_goal_checked_without_relaunch(self):
        import fleet_restart as restart
        start = mock.Mock()
        check = mock.Mock()
        self.patch(restart, "lifecycle", start)
        self.patch(fp, "confirm_wave", check)
        row = dict(name="W1", role="worker", goalState="active")
        restart.start_lanes([row], [], live={"W1"})
        start.assert_not_called()
        self.assertEqual((["W1"], {"W1"}), check.call_args.args[:2])


    def test_tick_cannot_overtake_resume(self):
        import fleet_restart as restart
        self.put("goal-wait/.W1.owed", {"since": 1})
        self.patch(mesh, "owed_now", lambda *a: ({"at": "then"}, None))
        self.patch(mesh, "_at_empty_prompt", lambda *a: True)
        self.patch(fp, "_facts", lambda: [dict(name="W1", paneAlive=True, goalState="active")])
        spawn = mock.Mock(return_value="started")
        self.patch(mesh, "_spawn_rearm", spawn)
        with restart.only_one():
            self.assertEqual(mesh.rearm_tick_lines(), [])
        self.run_cmd("resume")
        spawn.assert_called_once()


    def test_consumed_manual_attempt_checks_session_goal_again(self):
        self.pause(phase="restoring", runner={"pid": os.getpid(), "start": fp.start_of(os.getpid())})
        self.patch(fp, "_facts", lambda: [dict(name="W1", paneAlive=True, goalState="stopped", turn="idle", session_id="s1")])
        self.patch(mesh, "_at_empty_prompt", lambda *a: True)
        self.put("goal-wait/W1.json", {"manual": True, "at": "then"})
        attempt = mock.Mock(return_value="re-armed")
        self.patch(mesh, "goal_rearm", attempt)
        for state in ("active", None, "stopped"):
            self.patch(mesh, "_goal_mark", lambda *a: (state, "old"))
            fp.confirm_wave(["W1"], {"W1"}, [], restoring={"W1": {"session_id": "s1"}})
            self.assertEqual(attempt.call_count, int(state == "stopped"))

    def test_retry_consumed_resume_attempt_only_for_unchanged_wait(self):
        self.patch(fp, "_facts", lambda: [dict(name="W1", paneAlive=True, goalState="stopped", turn="idle")])
        self.patch(mesh, "_at_empty_prompt", lambda *a: True)
        self.patch(mesh, "_goal_mark", lambda *a: ("stopped", "old"))
        attempt = mock.Mock()
        self.patch(mesh, "_spawn_rearm", attempt)
        marker = {"at": "then", "resume": True}
        for current in ({"at": "later"}, marker):
            self.put("goal-wait/W1.json", current)
            fp.confirm_wave(["W1"], {"W1"}, [], retry={"W1": (marker, ("stopped", "old"))})
            self.assertEqual(attempt.call_count, int(current == marker))


class RestartSafety(Base):
    def excluded_restore(self, name, running):
        import fleet_restart as restart
        self.fake_lanes()
        self.pause()
        mesh.deliver("ROUTE", name, "unread")
        row = dict(name=name, live=running, status="live" if running else "parked", paneAlive=running)
        self.put("restart/record.json", dict(id="r", at="now", lanes=[row]))
        self.patch(fp, "_facts", lambda: [row])
        self.patch(restart, "snapshot", lambda: {name: row})
        self.patch(restart, "fleet", lambda *args: 0)
        with mock.patch.dict(os.environ, FLEET_RESTART_SETTLE="0"):
            return restart.main(["restore", "--without", name])

    def test_excluded_parked_lane_keeps_message_and_stays_parked(self):
        self.assertEqual(0, self.excluded_restore("P1", False))
        self.assertEqual([], self.reopens)
        self.assertEqual(1, mesh.unread_count("P1"))

    def test_excluding_already_restored_lane_keeps_record(self):
        self.assertEqual(1, self.excluded_restore("W1", True))
        self.assertTrue(fp.on())
        self.assertTrue(os.path.exists(fp.record_path()))
        self.assertEqual([], self.wakes)

    def test_excluded_lane_gets_no_wake_even_if_told(self):
        self.fake_lanes()
        self.pause(told=["W1"])
        mesh.deliver("ROUTE", "W1", "for later")
        fp.lift(exclude={"W1"})
        fp.flush()
        self.assertEqual([], self.wakes)
        self.assertEqual([], fp.held())
        self.assertEqual(1, mesh.unread_count("W1"))

    def test_paused_slot_cannot_start_work(self):
        self.pause()
        tool = os.path.join(KIT, "bin", "fleet-test-slot")
        for args in (["take"], ["lock", "release"], ["run", "--no-slot", "--", "true"]):
            with self.subTest(args=args):
                r = subprocess.run([tool] + args, capture_output=True, text=True, timeout=20)
                self.assertNotEqual(0, r.returncode)
                self.assertIn("paused", r.stdout + r.stderr)

    def test_paused_release_gate_stops_before_worktree_creation(self):
        self.pause()
        gate = os.path.join(KIT, "bin", "fleet-release-gate")
        r = subprocess.run([sys.executable, gate, "run", "--repo", self.st], capture_output=True, text=True, timeout=20)
        self.assertNotEqual(0, r.returncode)
        self.assertIn("paused", r.stdout + r.stderr)

    def test_sign_in_for_codex_does_not_require_claude(self):
        self.put("restart/record.json", {"lanes": [{"live": True, "name": "W1", "cli": "codex"},
                                                   {"live": False, "name": "P1", "cli": "claude"}]})
        shutil.copy(os.path.join(KIT, "bin", "fleet-start"), self.st)
        self.put("fleet", '#!/bin/sh\necho "$1" >> "$FLEET_STATE/calls"\n')
        env = dict(os.environ, FLEET_CLAUDE_BIN="/missing", FLEET_SIGN_IN_NET_URL="file:///dev/null")
        subprocess.run(["bash", os.path.join(self.st, "fleet-start"), "--at-sign-in", "--once"], env=env, timeout=20)
        with open(os.path.join(self.st, "calls")) as f:
            self.assertIn("restore", f.read().splitlines())

    def test_new_global_work_prevents_ready(self):
        import fleet_restart as restart
        self.pause()
        self.patch(restart, "end_helpers", lambda: [])
        self.patch(fp, "_facts", lambda: [])
        self.patch(fp, "scan", lambda: [fp.item("test-slot", "release", "release active")])
        self.patch(restart, "ready", lambda rec: self.fail("premature READY"))
        self.assertEqual(fp.NOT_SAFE, restart.stop_all({"lanes": [], "cut": [], "id": "id"}, "", [], set()))


class Commands(Base):
    def setUp(self):
        super().setUp()
        self.items = []
        self.patch(fp, "scan", lambda me=None: list(self.items))
        self.fake_lanes()

    def busy(self, name="W1", kind="turn"):
        self.items = [fp.item(kind, name, "%s is in the middle of a turn" % name)]

    def test_safe(self):
        rc, out = self.run_cmd("pause", "--reason", "new RAM")
        self.assertEqual(0, rc, out)
        self.assertRegex(out, r"(?m)^SAFE: ")
        self.assertEqual(("paused", "new RAM"), (fp.read()["phase"], fp.read()["reason"]))

    def test_not_safe_names_what_is_left_and_stays_paused(self):
        self.busy()
        t = time.time()
        rc, out = self.run_cmd("pause", "--wait", "1s")
        self.assertEqual(3, rc)
        self.assertGreaterEqual(time.time() - t, 1)
        self.assertRegex(out, r"(?m)^NOT SAFE: ")
        self.assertNotRegex(out, r"(?m)^SAFE: ")
        self.assertIn("LEFT turn: W1", out)
        self.assertEqual("draining", fp.read()["phase"])

    def test_the_gate_is_shut_before_it_looks(self):
        seen = []
        self.patch(fp, "scan", lambda me=None: seen.append(fp.reason()) or [])
        self.run_cmd("pause", "--wait", "0")
        self.assertTrue(seen and all(seen))

    def test_it_waits_for_work_to_end(self):
        self.busy()
        n = []

        def scan(me=None):
            n.append(1)
            return self.items if len(n) < 4 else []
        self.patch(fp, "scan", scan)
        self.assertEqual(0, self.run_cmd("pause", "--wait", "20s")[0])

    def test_one_clean_look_is_not_enough(self):
        got = [[], [fp.item("turn", "W1", "x")]]
        self.patch(fp, "scan", lambda me=None: got.pop(0) if got else [fp.item("turn", "W1", "x")])
        self.assertEqual(3, self.run_cmd("pause", "--wait", "0")[0])

    def test_working_lanes_are_told_once_and_not_woken(self):
        self.busy()
        self.run_cmd("pause", "--wait", "0")
        self.run_cmd("pause", "--wait", "0")
        self.assertEqual(1, len(self.rows("W1")))
        self.assertIn("fleet-goal wait", self.rows("W1")[0]["text"])
        self.assertEqual(([], []), (self.wakes, fp.held()))

    def test_no_tell(self):
        self.busy()
        self.run_cmd("pause", "--wait", "0", "--no-tell")
        self.assertEqual([], self.rows("W1"))

    def test_twice_keeps_the_first(self):
        self.run_cmd("pause", "--wait", "0", "--reason", "one")
        first = fp.read()["since"]
        rc, out = self.run_cmd("pause", "--wait", "0", "--reason", "two")
        self.assertEqual((0, first, "one"), (rc, fp.read()["since"], fp.read()["reason"]))
        self.assertIn("already", out)

    def test_resume_cannot_lift_the_pause_while_handoffs_are_written(self):
        import fleet_restart as restart
        self.pause()
        mesh.deliver("ROUTE", "W1", "held during handoff")
        with restart.only_one():
            rc, out = self.run_cmd("resume")
            self.assertNotEqual(0, rc, out)
            self.assertTrue(fp.on())
            self.assertEqual([], self.wakes)
        self.assertEqual(0, self.run_cmd("resume")[0])
        self.assertEqual(["W1"], self.wakes)

    def test_a_second_restore_waits_for_the_first(self):
        """#1053: also when the lock file still names the run before, as in the moment after the first one took it.
        #1122: an unnamed holder gets 2 s. On a busy machine they were over before this test had written the name back,
        so the second restore's clock is the test's own, and the test waits for its looks at the lock."""
        import fleet_restart as restart
        old = "a run that stops, holds or frees the fleet (pid 1)\n"
        now, looks = [0.0], []
        clock = mock.Mock(monotonic=lambda: now[0], sleep=lambda secs: (looks.append(secs), time.sleep(0.01)))
        for text in (old, ""):
            got = []

            def second():
                with restart.only_one(restoring=True):
                    got.append(1)

            def looked():
                """A whole look has begun and ended since this call, or the second restore is over."""
                n, end = len(looks) + 2, time.monotonic() + 60
                while t.is_alive() and len(looks) < n:
                    self.assertLess(time.monotonic(), end, "it never looked at the lock")
                    time.sleep(0.01)
                self.assertEqual((True, []), (t.is_alive(), got))
            with mock.patch.object(restart, "time", clock):
                with restart.only_one(restoring=True):
                    lock = os.path.join(restart.restart_dir(), ".lock")
                    with open(lock) as f:
                        mine = f.read()
                    with open(lock, "w") as f:
                        f.write(text)
                    t = threading.Thread(target=second, daemon=True)
                    t.start()
                    looked()
                    with open(lock, "w") as f:
                        f.write(mine)
                    looked()
                    now[0] += 60  # past the time an unnamed holder gets
                    looked()
                    with open(lock, "w"):
                        pass  # a run that ends clears its name just before it lets go
                    looked()
                t.join(60)
            self.assertEqual([1], got)
            with open(lock) as f:
                self.assertEqual("", f.read())
        with restart.only_one():
            with self.assertRaisesRegex(SystemExit, "another run is at work"):
                with restart.only_one(restoring=True):
                    pass

    def test_desks_lock_from_another_boot_or_of_a_dead_pid_does_not_hold(self):
        me, lock = os.getpid(), os.path.join(fp.state_dir(), "locks", "desks-layout")
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        self.assertTrue(fp._desks_lock_live(me), "an older kit's lock has no note")
        for note, holds in (("%d yesterday" % me, False), ("1 yesterday", True), ("%d" % me, True), ("", True)):
            with open(lock + ".boot", "w") as f:
                f.write(note + "\n")
            self.assertEqual(holds, fp._desks_lock_live(me), note)
        os.unlink(lock + ".boot")
        subprocess.run(["bash", "-euc", '. "$1"; desks_lock_take "$2" 0', "-", os.path.join(fp.ROOT, "lib", "fleet_desks_lock.sh"), str(me)],
                       env=dict(os.environ, STATE=fp.state_dir()), check=True)
        self.assertRegex(open(lock + ".boot").read(), r"^%d \S+\n$" % me)
        self.assertTrue(fp._desks_lock_live(me))
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.assertFalse(fp._desks_lock_live(dead.pid))

    def test_resume_twice(self):
        self.run_cmd("pause", "--wait", "0")
        self.assertEqual(0, self.run_cmd("resume")[0])
        rc, out = self.run_cmd("resume")
        self.assertEqual(0, rc)
        self.assertIn("not paused", out)

    def test_resume_after_a_pause_that_died_halfway(self):
        self.pause(phase="draining")
        self.put("pause.json.tmp.1", "{")
        self.assertEqual(0, self.run_cmd("resume")[0])
        self.assertIsNone(fp.read())

    def test_resume_of_a_damaged_pause_keeps_the_file_aside(self):
        self.put("pause.json", "{oops")
        rc, out = self.run_cmd("resume")
        self.assertEqual((0, None), (rc, fp.read()), out)
        self.assertTrue([n for n in os.listdir(self.st) if n.startswith("pause.json.damaged-")])

    def test_resume_delivers_what_waited_and_starts_the_schedule(self):
        self.run_cmd("pause", "--wait", "0")
        mesh.deliver("ROUTE", "W1", "m")
        got = []
        self.patch(fp, "_lines", lambda argv, **k: got.append(argv) or "schedule: started")
        rc, out = self.run_cmd("resume")
        self.assertEqual(["W1"], self.wakes)
        self.assertIn("schedule: started", out)
        self.assertEqual(["all-facts", "ensure"], [a[-1] for a in got])

    def test_a_lane_told_to_stop_hears_that_the_pause_is_over(self):
        self.busy()
        self.run_cmd("pause", "--wait", "0")
        self.assertEqual(["W1"], fp.read()["told"])
        self.run_cmd("resume")
        self.run_cmd("resume")
        got = [r["text"] for r in self.rows("W1")]
        self.assertEqual(2, len(got), got)
        self.assertTrue(got[1].startswith(mesh.RESUMED), got)
        self.assertEqual(["W1"], self.wakes)

    def test_a_goal_that_waits_for_the_resume_is_typed_back(self):
        """Also in a lane that nobody told, and only there."""
        for n, resume in (("W1", True), ("W2", False)):
            self.put("goal-wait/%s.json" % n, {"lane": n, "goal": "/g/%s.json" % n, "calls": ["R1"], "at": "t1",
                                               "holds": {"R1": "ROUTE"}, "resume": resume})
        self.roster({n: {"cli": "claude", "role": "worker", "status": "live", "pane": "%1", "session_id": n} for n in ("W1", "W2")})
        self.patch(mesh, "_drop_foreign_marker", lambda *a, **k: None)
        armed = []
        self.patch(mesh, "_spawn_rearm", lambda to, why, *a: armed.append(to))
        self.run_cmd("pause", "--wait", "0")
        self.run_cmd("resume")
        self.assertEqual((["W1"], []), (armed, self.rows("W2")))

    def test_the_wait_command_marks_a_wait_for_the_resume(self):
        g = self.put("g.json", "")
        os.unlink(g)
        tool = [os.path.join(KIT, "bin", "fleet-goal")]
        env = dict(os.environ, FLEET_NAME="W1")
        self.roster({"W1": {"cli": "claude", "role": "worker", "status": "live", "session_id": "s1", "goalFile": g}})
        for why, want in (("fleet resume", True), ("PUBLISH GO", None)):
            subprocess.run(tool + ["new", g, "--goal", "do it"], env=env, check=True, capture_output=True)
            p = subprocess.run(tool + ["wait", g, "--on", "ROUTE", "--reason", why], env=env, capture_output=True, text=True)
            self.assertEqual(0, p.returncode, p.stdout + p.stderr)
            with open(os.path.join(self.st, "goal-wait", "W1.json")) as f:
                self.assertEqual(want, json.load(f).get("resume"))
            os.unlink(g)

    def test_a_resume_during_the_wait_ends_the_pause_command(self):
        def scan(me=None):
            fp.lift()
            return [fp.item("turn", "W1", "x")]
        self.patch(fp, "scan", scan)
        rc, out = self.run_cmd("pause", "--wait", "30s")
        self.assertEqual(1, rc)
        self.assertFalse(fp.on())
        self.assertNotRegex(out, r"(?m)^SAFE")

    def test_dry_run_changes_nothing(self):
        self.run_cmd("pause", "--wait", "0")
        self.assertIn("would", self.run_cmd("resume", "--dry-run")[1])
        self.assertTrue(fp.on())

    def test_json(self):
        self.busy()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = fp.main(["pause", "--wait", "0", "--json"])
        d = json.loads(out.getvalue())
        self.assertEqual((3, False, "W1"), (rc, d["safe"], d["left"][0]["name"]))

    def test_status(self):
        self.assertIn("not paused", self.run_cmd("pause", "status")[1])
        self.busy()
        self.pause()
        rc, out = self.run_cmd("pause", "status")
        self.assertEqual(0, rc)
        self.assertIn("PAUSED", out)
        self.assertIn("NOT SAFE", out)

    def test_ls_line_and_leftover_markers_on_a_tick(self):
        self.assertEqual("", self.run_cmd("ls-line")[1])
        self.pause()
        mesh.deliver("ROUTE", "W1", "m")
        self.assertIn("PAUSED", self.run_cmd("ls-line")[1])
        self.assertIn("1 lane", self.run_cmd("tick")[1])
        self.assertEqual([], self.wakes)
        os.unlink(fp.path())  # a resume that died right after this
        self.run_cmd("tick")
        self.assertEqual((["W1"], []), (self.wakes, fp.held()))


class Pane(Base):
    def test_both_views_show_it(self):
        import fleet_info_views as v
        self.assertIsNone(v.paused_line())
        self.pause()
        self.assertIn("PAUSED", v.paused_line())
        m = {"lanes": [], "glance": {}, "pausedLine": v.paused_line()}
        import fleet_info_glance as gl
        self.assertIn("PAUSED", "\n".join(str(getattr(x, "text", x)) for x in gl.lines(m, 100)) if hasattr(gl, "lines")
                      else "\n".join(getattr(x, "text", str(x)) for x in gl._glance(m, 100, {}, None, {"work": 5, "wait": 5})))


class Damaged(Base):
    """A half-written pause.json holds everything back, and no reader breaks on it."""
    TEXTS = ("", "{", "[]", "null", '{"on": true}', '{"since": 5}', "\x00", "[" * 100000)

    def test_every_part(self):
        self.fake_lanes()
        for i, text in enumerate(self.TEXTS):
            self.put("pause.json", text)
            label = text[:12]
            self.assertIn("can't be read", fp.line(), label)
            self.assertIn("held", mesh.deliver("a", "W1", "note %d" % i), label)
            self.assertIn("paused", sch.blocked(), label)
            code, out = self.run_cmd("pause", "status")[:2]
            self.assertEqual(0, code, label)
            self.assertIn("The pause file is damaged, so the fleet counts as paused", out, label)
        self.assertEqual([], self.wakes + self.reopens)

    def test_a_link_to_nowhere_and_a_directory(self):
        p = os.path.join(self.st, "pause.json")
        os.symlink(os.path.join(self.st, "nowhere"), p)
        self.assertIn("can't be read", fp.reason())
        self.assertEqual(0, self.run_cmd("resume")[0])
        self.assertIsNone(fp.reason())
        os.mkdir(p)
        self.assertIn("can't be read", fp.reason())
        self.assertEqual(0, self.run_cmd("resume")[0])
        self.assertIsNone(fp.reason())

    def test_pause_on_top_writes_a_good_one(self):
        self.put("pause.json", "{")
        self.patch(fp, "scan", lambda me=None: [])
        self.assertEqual(0, self.run_cmd("pause", "--wait", "0")[0])
        self.assertTrue(fp.read()["since"])


if __name__ == "__main__":
    unittest.main()
