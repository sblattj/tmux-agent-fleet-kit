#!/usr/bin/env python3
"""Issue #663: an agy or kiro decisions desk had no doorbell. Its pane never gets typed keys (#34), and the only
background wake is Claude's asyncRewake hook (#119), so an ask sat unread until someone looked at tmux.

Pins the fix in lib/fleet_mesh.py (typed_doorbell, desk_doorbell, wake, wake_later, alert_unread, doorbell-note),
lib/fleet_doctor.py (check_desk_doorbell) and bin/fleet-desks (the NOTE line):
- a no-type agy or kiro desk gets the guarded typed pointer for an ask from another lane (red on origin/main: a
  notice only), deferred to wake-later when the box is busy, never for a line it sent itself, never into a pane
  another lane holds (#388);
- a Claude desk is still never typed into, and FLEET_DESK_TYPED_DOORBELL="" turns the typed doorbell off (controls);
- a codex DECIDE's lost wake (its only wake is the sender's codex queue) is retried, bounded, and never once the desk
  has read its inbox or for a line it sent itself;
- the kit says how a DECIDE on each CLI wakes (doorbell-note, doctor hint, desks up NOTE) and DECIDE-UNREAD no longer
  tells ROUTE to load a hook an agy desk does not have.
No tmux server and no agent CLI: type_wake, the pane reads and the notice are stubbed in the loaded module; the live
agy wake is UNVERIFIED (the typed pointer into an idle agy lane is proven, README Per-CLI matrix).
"""
import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from no_host_tick import no_host_tick  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
DOCTOR = os.path.join(ROOT, "lib", "fleet_doctor.py")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mesh = load(MESH, "fleet_mesh_663")

def ts(ago=0):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="agydoorbell-")
        self._saved = dict(os.environ)
        env = no_host_tick(dict(os.environ), self.tmp)  # HOME and the rest point into the test's own dir
        os.environ.clear()
        os.environ.update(env)
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "inbox"))
        for k in ("FLEET_DESK_TYPED_DOORBELL", "FLEET_NO_TYPE_ROLES", "FLEET_NAME", "FLEET_DECIDE_UNREAD_MIN",
                  "CLAUDECODE", "FLEET_CODEX_DESK_RETRY_MAX", "FLEET_CODEX_DESK_RETRY_SECS", "FLEET_CODEX_BIN"):
            os.environ.pop(k, None)
        os.environ.update({"FLEET_STATE": self.state, "FLEET_WAKE_SPAWN": "0", "FLEET_NATIVE_GRACE": "120",
                           "FLEET_ROUTE": "ROUTE", "FLEET_TMUX_SOCKET": "agydoorbell-none-%d" % os.getpid(),
                           "FLEET_WAKE_DEFER_MAX": "0", "FLEET_WAKE_BACKOFF": "0.01",
                           "FLEET_CONFIG_DIR": os.path.join(self.tmp, "decoy-config"),
                           "CODEX_HOME": os.path.join(self.tmp, "decoy-codex"),
                           "FLEET_AGY_HOME": os.path.join(self.tmp, "decoy-agy"),
                           "KIRO_HOME": os.path.join(self.tmp, "decoy-kiro")})
        self.n = 0
        self.typed, self.notices, self.wakers, self.stills = [], [], [], []
        self._patched = {}
        self.busy = False
        self.own = None

        def fake_type_wake(pane, note, cli=None, still=None, lane=None, landed=None, unsure=None):
            if still is not None:
                self.stills.append(still())
                if not self.stills[-1]:
                    if landed is not None:
                        landed()
                    return True, "skipped (nothing unread)"
            if self.busy:
                return None, "input busy"
            self.typed.append((pane, note, cli))
            if landed is not None:  # issue #852: the real one calls it under the pane lock on success
                landed()
            return True, "typed"

        self.patch("type_wake", fake_type_wake)
        self.patch("_pane_text", lambda pane: "> ")
        self.patch("agy_blocking_screen", lambda screen: None)
        self.patch("not_own_pane", lambda to, entry: self.own)
        self.patch("notice", lambda to, entry, frm, n, why: self.notices.append((to, why)))
        self.patch("spawn_waker", lambda to: self.wakers.append(to) or True)
        self.patch("mesh_stale", lambda: None)
        self.patch("kiro_goal_running", lambda entry: None)
        self.patch("settle_box", lambda to, entry=None: True)
        self.patch("_wake_signin", lambda to, entry, cli: None)  # #691: no pane to read here
        self.patch("signin_clear", lambda lane: None)

    def patch(self, name, fn):
        self._patched[name] = getattr(mesh, name)
        setattr(mesh, name, fn)

    def tearDown(self):
        for name, fn in self._patched.items():
            setattr(mesh, name, fn)
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def desk(self, cli, role="decide", **extra):
        e = {"name": "DECIDE", "cli": cli, "role": role, "status": "live", "pane": "%99", "mode": "desk",
             "mesh": True}
        e.update(extra)
        roster = {"DECIDE": e, "ROUTE": {"name": "ROUTE", "cli": "claude", "role": "route", "status": "live"}}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        return e

    def put(self, frm, text="ask", to="DECIDE"):
        self.n += 1
        rec = {"id": "m%d" % self.n, "at": ts(), "from": frm, "to": to, "text": text}
        with open(os.path.join(self.state, "inbox", "%s.jsonl" % to), "a") as f:
            f.write(json.dumps(rec) + "\n")


class Wake(Base):
    def test_agy_desk_ask_gets_the_typed_pointer(self):
        e = self.desk("agy")
        self.put("lane-a")
        how, ok, detail = mesh.wake("lane-a", "DECIDE", "ask", e)
        print("agy desk wake:", how, ok, detail)
        self.assertEqual(how, "tmux send-keys")
        self.assertTrue(ok)
        self.assertEqual(len(self.typed), 1, "one typed pointer into the agy DECIDE pane")
        self.assertIn("peer_inbox", self.typed[0][1])
        self.assertEqual(self.typed[0][2], "agy")
        self.assertEqual(self.notices, [], "no notice-only path")

    def test_kiro_desk_ask_gets_the_typed_pointer(self):
        e = self.desk("kiro")
        self.put("lane-a")
        how, ok, detail = mesh.wake("lane-a", "DECIDE", "ask", e)
        self.assertTrue(ok)
        self.assertEqual(len(self.typed), 1, detail)

    def test_self_sent_line_does_not_wake_the_desk(self):
        self.desk("agy")
        woke = []
        self.patch("wake", lambda *a, **kw: woke.append(a) or ("tmux send-keys", True, "typed"))
        mesh.deliver("DECIDE", "DECIDE", "[answer Q1] a")  # its own answer relay (#698 keeps it quiet)
        self.assertEqual((woke, self.typed), ([], []))
        self.assertEqual(mesh._rewake_lines("DECIDE")[0], 0)

    def test_still_ignores_self_sent_lines(self):
        e = self.desk("agy")
        self.put("DECIDE", "own relay")
        mesh.wake("lane-a", "DECIDE", "ask", e)  # the only unread line is the desk's own
        self.assertEqual(self.stills, [False], "the pointer's still() must not count a self-sent line")
        self.assertEqual(self.typed, [])

    def test_busy_box_defers_to_wake_later(self):
        e = self.desk("agy")
        self.put("lane-a")
        self.busy = True
        how, ok, detail = mesh.wake("lane-a", "DECIDE", "ask", e)
        self.assertTrue(ok)
        self.assertTrue(detail.startswith("deferred (input busy)"), detail)
        self.assertEqual(self.wakers, ["DECIDE"])
        self.assertEqual(self.typed, [])

    def test_pane_held_by_another_lane_is_never_typed(self):
        e = self.desk("agy")
        self.put("lane-a")
        self.own = "pane %99 belongs to lane-b now"
        how, ok, detail = mesh.wake("lane-a", "DECIDE", "ask", e)
        self.assertFalse(ok)
        self.assertIn("lane-b", detail)
        self.assertEqual(self.typed, [])

    def test_control_claude_desk_is_never_typed(self):
        e = self.desk("claude")
        self.put("lane-a")
        how, ok, detail = mesh.wake("lane-a", "DECIDE", "ask", e)
        self.assertTrue(detail.startswith("deferred (role decide never gets typed keys"), detail)
        self.assertEqual(self.typed, [])
        self.assertEqual(len(self.notices), 1)

    def test_control_switch_off_keeps_notice_only(self):
        os.environ["FLEET_DESK_TYPED_DOORBELL"] = ""
        e = self.desk("agy")
        self.put("lane-a")
        how, ok, detail = mesh.wake("lane-a", "DECIDE", "ask", e)
        self.assertTrue(detail.startswith("deferred (role decide never gets typed keys"), detail)
        self.assertEqual(self.typed, [])

    def test_control_agy_worker_unchanged(self):
        e = self.desk("agy", role="worker")
        self.put("lane-a")
        how, ok, detail = mesh.wake("lane-a", "DECIDE", "ask", e)
        self.assertTrue(ok)
        self.assertEqual(len(self.typed), 1)


class WakeLater(Base):
    def test_agy_desk_waker_types_once_the_box_is_free(self):
        self.desk("agy")
        self.put("lane-a")
        out = mesh.wake_later("DECIDE")
        print("wake_later agy desk:", out)
        self.assertEqual(out, "woke")
        self.assertEqual(len(self.typed), 1)
        self.assertEqual(self.notices, [])

    def test_agy_desk_waker_ignores_self_sent_lines(self):
        self.desk("agy")
        self.put("DECIDE", "own relay")
        out = mesh.wake_later("DECIDE")
        self.assertEqual(out, "nothing to wake")
        self.assertEqual(self.typed, [])

    def test_control_claude_desk_waker_leaves_a_notice(self):
        self.desk("claude")
        self.put("lane-a")
        out = mesh.wake_later("DECIDE")
        self.assertEqual(out, "notice")
        self.assertEqual(self.typed, [])


class Said(Base):
    def test_desk_doorbell_kinds(self):
        self.assertEqual(mesh.desk_doorbell("claude")[0], "hook")
        self.assertEqual(mesh.desk_doorbell("codex")[0], "channel")
        self.assertEqual(mesh.desk_doorbell("opencode")[0], "channel")
        self.assertEqual(mesh.desk_doorbell("agy", "acp")[0], "channel")
        self.assertEqual(mesh.desk_doorbell("agy")[0], "typed")
        self.assertEqual(mesh.desk_doorbell("kiro")[0], "typed")
        os.environ["FLEET_DESK_TYPED_DOORBELL"] = "kiro"
        self.assertEqual(mesh.desk_doorbell("agy")[0], "none")

    def run_mesh(self, *args, env=None):
        e = {k: v for k, v in os.environ.items() if k not in ("FLEET_CONFIG_DIR", "CODEX_HOME")}
        e.update(env or {})
        return subprocess.run([sys.executable, MESH] + list(args), capture_output=True, text=True, env=e,
                              timeout=60)

    def test_doorbell_note_cli(self):
        p = self.run_mesh("doorbell-note", "agy")
        print("doorbell-note agy:", p.stdout.strip())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout.startswith("NOTE DECIDE on agy: agy has no background hook"), p.stdout)
        off = self.run_mesh("doorbell-note", "agy", env={"FLEET_DESK_TYPED_DOORBELL": ""})
        self.assertTrue(off.stdout.startswith("WARN DECIDE on agy:"), off.stdout)
        claude = self.run_mesh("doorbell-note", "claude")
        self.assertEqual((claude.returncode, claude.stdout), (0, ""), "control: a Claude DECIDE prints nothing")

    def test_unread_alert_names_no_hook_for_agy(self):
        self.desk("agy")
        sent = []
        self.patch("deliver", lambda frm, to, text, **kw: sent.append((to, text)) or "ok")
        self.put("lane-a")
        st = (1, {"id": "m1", "at": ts(900), "from": "lane-a"}, 900)
        mesh.alert_unread("DECIDE", st)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "ROUTE")
        self.assertNotIn("loads the inbox doorbell hook", sent[0][1])
        self.assertIn("agy has no doorbell hook", sent[0][1])

    def test_control_unread_alert_for_claude_keeps_hook_text(self):
        self.desk("claude")
        sent = []
        self.patch("deliver", lambda frm, to, text, **kw: sent.append((to, text)) or "ok")
        st = (1, {"id": "m1", "at": ts(900), "from": "lane-a"}, 900)
        mesh.alert_unread("DECIDE", st)
        self.assertIn("loads the inbox doorbell hook", sent[0][1])

    def test_doctor_hint_for_agy_desk_ok_for_claude(self):
        doctor = load(DOCTOR, "fleet_doctor_663")
        self.desk("agy")
        items = doctor.check_desk_doorbell()
        print("doctor doorbell agy:", items)
        self.assertEqual([(i["kind"], i["name"], i["verdict"], i["finding"]) for i in items],
                         [("doorbell", "DECIDE", "hint", False)])
        self.assertIn("typed pointer", items[0]["detail"])
        self.desk("claude")
        items = doctor.check_desk_doorbell()
        self.assertEqual([(i["verdict"], i["finding"]) for i in items], [("ok", False)])


class CodexDesk(Base):
    """ROUTE's added scope on #663: a codex DECIDE's only wake is the sender's codex queue; a lost one is retried."""

    def setUp(self):
        super().setUp()
        self.runs = []
        self.patch("_run", lambda argv: self.runs.append(argv) or (True, "ok"))
        self.sleeps = []

    def sleep_then(self, after=None):
        def fn(secs):
            self.sleeps.append(secs)
            if after and len(self.sleeps) == after[0]:
                after[1]()
        return fn

    def cursor(self, n):
        with open(os.path.join(self.state, "inbox", "DECIDE.cursor"), "w") as f:
            f.write("%d\n" % n)

    def test_unread_ask_is_retried_a_bounded_number_of_times(self):
        self.desk("codex", session_id="thread-1")
        self.put("lane-a")
        out = mesh.codex_desk_retry("DECIDE", sleep=self.sleep_then())
        print("codex retry, never read:", out, [r[-1] for r in self.runs])
        self.assertEqual(out, "gave up after 3")
        self.assertEqual(len(self.runs), 3, "exactly FLEET_CODEX_DESK_RETRY_MAX queued pointers")
        self.assertEqual(self.runs[0][:4], ["codex", "queue", "--thread", "thread-1"])
        self.assertIn("run peer_inbox", self.runs[0][-1])
        self.assertEqual(self.sleeps, [120, 240, 480, 960], "the wait doubles")

    def test_retry_stops_once_the_desk_reads_its_inbox(self):
        self.desk("codex", session_id="thread-1")
        self.put("lane-a")
        out = mesh.codex_desk_retry("DECIDE", sleep=self.sleep_then((2, lambda: self.cursor(1))))
        self.assertEqual(out, "read")
        self.assertEqual(len(self.runs), 1, "one retry, then the read cursor passed the ask")

    def test_read_before_the_first_retry_queues_nothing(self):
        self.desk("codex", session_id="thread-1")
        self.put("lane-a")
        self.cursor(1)
        self.assertEqual(mesh.codex_desk_retry("DECIDE", sleep=self.sleep_then()), "read")
        self.assertEqual(self.runs, [])

    def test_self_sent_line_is_never_retried(self):
        self.desk("codex", session_id="thread-1")
        self.put("DECIDE", "own relay")
        self.assertEqual(mesh.codex_desk_retry("DECIDE", sleep=self.sleep_then()), "read")
        self.assertEqual(self.runs, [])

    def test_bound_is_configurable(self):
        os.environ["FLEET_CODEX_DESK_RETRY_MAX"] = "1"
        os.environ["FLEET_CODEX_DESK_RETRY_SECS"] = "5"
        self.desk("codex", session_id="thread-1")
        self.put("lane-a")
        self.assertEqual(mesh.codex_desk_retry("DECIDE", sleep=self.sleep_then()), "gave up after 1")
        self.assertEqual((len(self.runs), self.sleeps), (1, [5, 10]))

    def test_deliver_wake_to_a_codex_desk_starts_the_retry(self):
        e = self.desk("codex", session_id="thread-1")
        spawned = []
        self.patch("spawn_codex_desk_retry", lambda to: spawned.append(to) or True)
        how, ok, detail = mesh.wake("lane-a", "DECIDE", "ask", e)
        self.assertEqual((how, ok), ("codex queue", True))
        self.assertEqual(spawned, ["DECIDE"])
        self.assertIn("a retry follows", detail)

    def test_control_no_retry_for_a_codex_worker_or_a_self_sent_line(self):
        spawned = []
        self.patch("spawn_codex_desk_retry", lambda to: spawned.append(to) or True)
        self.patch("_run", lambda argv: (True, "ok"))
        self.desk("codex", session_id="thread-1")
        mesh.deliver("DECIDE", "DECIDE", "own relay")  # #698: no wake at all, so no retry either
        w = self.desk("codex", role="worker", session_id="thread-1")
        mesh.wake("lane-a", "DECIDE", "ask", w)
        self.assertEqual(spawned, [])

    def test_control_a_claude_desk_is_not_a_codex_desk(self):
        self.desk("claude")
        self.put("lane-a")
        self.assertEqual(mesh.codex_desk_retry("DECIDE", sleep=self.sleep_then()), "not a codex desk")
        self.assertEqual(self.runs, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
