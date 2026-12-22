"""Issue #698: the decisions desk never wakes itself, and a record-only or passive note wakes no live lane.

A call the desk opens, or an answer it records for a call it asked, is written to the desk's own inbox and read at its
next peer_inbox: nothing is typed, queued, posted or prompted into the desk. A record-only note (refresh, revise,
lifecycle notice) or a `peer_send` with `passive: true` writes one row on every CLI and wakes nothing. A lane's call
to the desk, an urgent one included, and the desk's answer to a lane still wake at once. Stub CLIs only: a fake tmux
and codex that log their argv, and a loopback recorder for OpenCode posts.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
import loopback_httpd  # noqa: E402
import test_mesh as tm  # noqa: E402  (module only: its TestCase classes stay out of this module's namespace)

mesh = tm.mesh
DESK = "DKSELF"  # a desk name no other test file launches
TYPING = "❯ a draft the human is typing\n"  # a busy Claude box: text in the input row


class SelfWakeBase(unittest.TestCase):
    desk_cli = "codex"
    no_type_roles = None  # None: the kit default (the decide role never gets typed keys)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="selfwake-")
        self.state = os.path.join(self.tmp, "state")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        os.makedirs(self.state)
        self.codex = os.path.join(self.bin, "codex")
        self.tmux = os.path.join(self.bin, "tmux")
        for p, body in ((self.codex, tm.FAKE), (self.tmux, tm.FAKE_TMUX)):
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)
        self.srv = loopback_httpd.Server(("127.0.0.1", 0), tm.Recorder)
        self.srv.posts = []
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        env = {"FLEET_STATE": self.state, "FLEET_CODEX_BIN": self.codex, "FLEET_TMUX_SOCKET": "testsock",
               "FLEET_NAME": DESK, "FLEET_ROLE": "decide", "FLEET_DECIDE": DESK, "FLEET_ROUTE": "SWROUTE",
               "FLEET_CLAUDE_JSON": os.path.join(self.tmp, "claude.json"),
               "CODEX_HOME": os.path.join(self.tmp, "codex"), "KIRO_HOME": os.path.join(self.tmp, "kiro"),
               "FLEET_AGY_HOME": os.path.join(self.tmp, "agy"), "XDG_CONFIG_HOME": os.path.join(self.tmp, "xdg"),
               "FLEET_WAKE_SPAWN": "0", "FLEET_WAKE_QUIET": "0", "FLEET_GOAL_REARM_SPAWN": "0", "CLAUDECODE": "",
               "FLEET_NO_TYPE_ROLES": self.no_type_roles,
               "PATH": self.bin + os.pathsep + os.environ.get("PATH", "")}
        self._saved = {k: os.environ.get(k) for k in env}
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        # issue #1045: the desk's env alone no longer signs as the desk, so the caller check says these answers are DECIDE's
        self.fence = patch.object(mesh, "answer_fence", return_value="decide")
        self.fence.start()
        port = self.srv.server_address[1]
        desk = {"name": DESK, "cli": self.desk_cli, "role": "decide", "mode": "desk", "pane": "%9",
                "session_id": "thr-desk" if self.desk_cli == "codex" else "u-desk", "port": None}
        self.roster = {
            DESK: desk,
            "swcx": {"name": "swcx", "cli": "codex", "mode": "prompt", "pane": "%1", "session_id": "thr-1"},
            "swoc": {"name": "swoc", "cli": "opencode", "mode": "prompt", "pane": "%2", "session_id": "ses_sw",
                     "port": port},
            "swcl": {"name": "swcl", "cli": "claude", "mode": "prompt", "pane": "%3", "session_id": "u-1"},
            "swki": {"name": "swki", "cli": "kiro", "mode": "prompt", "pane": "%4", "session_id": "sess_sw-1"},
            "swag": {"name": "swag", "cli": "agy", "mode": "prompt", "pane": "%5",
                     "session_id": "00000000-0000-4000-8000-000000000005"},
            "SWROUTE": {"name": "SWROUTE", "cli": "claude", "mode": "prompt", "pane": "%8", "session_id": None},
        }
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def tearDown(self):
        self.fence.stop()
        self.srv.shutdown()
        self.srv.server_close()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- what reached a lane
    def inbox(self, name):
        p = os.path.join(self.state, "inbox", name + ".jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f if x.strip()]

    def codex_queues(self, thread=None):
        if not os.path.exists(self.codex + ".argv"):
            return []
        return [c for c in tm.calls(self.codex) if c[:1] == ["queue"] and (thread is None or thread in c)]

    def tmux_calls(self):
        return tm.calls(self.tmux) if os.path.exists(self.tmux + ".argv") else []

    def pane_touches(self, pane):
        """Calls that type into `pane` or put a notice up for it: keys, a paste, a display-message or @fleet_unread."""
        out = []
        for c in self.tmux_calls():
            typed = ("send-keys" in c or "paste-buffer" in c) and pane in c
            shown = "display-message" in c and any("wake not typed" in a for a in c)
            flag = "set-option" in c and "@fleet_unread" in c and pane in c
            if typed or shown or flag:
                out.append(c)
        return out

    def busy(self):
        with open(self.tmux + ".screen", "w") as f:
            f.write(TYPING)

    def as_lane(self, name, role=""):
        os.environ["FLEET_NAME"], os.environ["FLEET_ROLE"] = name, role

    def ok(self, tool, args):
        r = mesh.call_tool(tool, args)
        self.assertFalse(r["isError"], r)
        return r["content"][0]["text"]


class CodexDeskSelf(SelfWakeBase):
    desk_cli = "codex"

    def desk_woken(self):
        return self.codex_queues("thr-desk")

    def test_own_call_and_answer_land_inbox_only(self):
        for busy in (False, True):
            with self.subTest(busy=busy):
                self.tearDown()
                self.setUp()
                if busy:
                    self.busy()
                self.ok("decision_open", {"question": "desk asks itself?", "options": ["yes", "no"], "from": DESK})
                rows = self.inbox(DESK)
                self.assertEqual(len(rows), 1, rows)
                self.assertTrue(rows[0]["text"].startswith("[decision Q1 from %s]" % DESK), rows)
                self.assertEqual(self.desk_woken(), [], "the desk's own call must not wake it")
                self.ok("decision_answer", {"id": "Q1", "answer": "yes"})
                rows = self.inbox(DESK)
                self.assertEqual([r["text"] for r in rows][-1], "[answer Q1] yes")
                self.assertEqual(self.desk_woken(), [], "the desk's own answer must not wake it")
                self.assertEqual(self.pane_touches("%9"), [], "nothing typed or shown in the desk pane")
                self.assertEqual(self.srv.posts, [])
                step = mesh.get_decision("Q1")["answerDelivery"]["lanes"][DESK]
                self.assertTrue(step["inbox"] and step["wake"], step)
                self.assertNotIn("wakeAttempts", step, "a self answer is settled, never retried as a missing wake")
                mesh.retry_pending_decision_deliveries()
                self.assertEqual(self.desk_woken(), [], "a later retry does not wake it either")
                self.assertEqual(len(self.inbox(DESK)), 2, "no second row from the retry")
                # exactly once at the next turn
                self.assertEqual(mesh._wake_needed(DESK)[0], 0, "no deferred waker would type for these rows")
                self.assertEqual(mesh.unread_asks(DESK), [])
                first = self.ok("peer_inbox", {})
                self.assertIn("[decision Q1 from %s]" % DESK, first)
                self.assertIn("[answer Q1] yes", first)
                self.assertEqual(self.ok("peer_inbox", {}), "no unread messages")

    def test_desk_pick_path_settles_without_a_wake(self):
        """The desk UI's pick: mark_decision with the desk as sender, then the delivery retry (fleet_decisions.pick)."""
        self.ok("decision_open", {"question": "pick path?", "options": ["a1", "b1"], "from": DESK})
        mesh.mark_decision("Q1", "a1", answer_delivery=(DESK, ""))
        mesh.retry_decision_delivery("Q1", record_log=True)
        self.assertEqual(self.desk_woken(), [])
        self.assertEqual(self.inbox(DESK)[-1]["quiet"], "self")

    def test_a_lane_call_still_wakes_the_desk_at_once(self):
        for urgent in (False, True):
            with self.subTest(urgent=urgent):
                self.tearDown()
                self.setUp()
                self.as_lane("swcx")
                args = {"question": "lane asks the desk?", "options": ["yes", "no"]}
                if urgent:
                    args["urgent"] = True
                self.ok("decision_open", args)
                woke = self.desk_woken()
                self.assertEqual(len(woke), 1, "a lane's call wakes the desk once")
                self.assertNotIn("quiet", self.inbox(DESK)[-1])
                self.as_lane(DESK, "decide")
                self.ok("decision_answer", {"id": "Q1", "answer": "yes"})
                q = self.codex_queues("thr-1")
                self.assertEqual(len(q), 1, "the desk's answer wakes the asking lane")
                # Q994: a codex wake is the inbox pointer, never the answer text
                self.assertTrue(q[0][-1].startswith("[fleet] message from %s: run peer_inbox" % DESK), q[0][-1])
                self.assertNotIn("[answer Q1]", q[0][-1])

    def test_side_run_to_its_parent_is_not_self(self):
        res = mesh.deliver("swcx/s1", "swcx", "side run result")
        self.assertIn("wake via codex queue ok", res)
        self.assertEqual(len(self.codex_queues("thr-1")), 1)


class ClaudeDeskNoTypeSelf(CodexDeskSelf):
    """A Claude desk in the decide role: no typed keys ever; the self wake showed as a tmux notice."""
    desk_cli = "claude"

    def desk_woken(self):
        return self.pane_touches("%9")

    def test_a_lane_call_still_wakes_the_desk_at_once(self):
        self.as_lane("swcx")
        self.ok("decision_open", {"question": "lane asks the desk?", "urgent": True})
        self.assertEqual(len([c for c in self.desk_woken() if "@fleet_unread" in c]), 1,
                         "a no-type desk still gets its notice for a lane's call")


class ClaudeDeskTypedSelf(CodexDeskSelf):
    """A Claude desk with typing allowed (FLEET_NO_TYPE_ROLES empty): the self wake was a typed pointer."""
    desk_cli = "claude"
    no_type_roles = ""

    def desk_woken(self):
        return self.pane_touches("%9")

    def test_busy_composer_is_left_as_it_was(self):
        self.busy()
        self.ok("decision_open", {"question": "busy desk asks itself?", "from": DESK})
        self.ok("decision_answer", {"id": "Q1", "answer": "go"})
        self.assertFalse(os.path.exists(self.tmux + ".typed"), "nothing typed into the box")
        with open(self.tmux + ".screen") as f:
            self.assertEqual(f.read(), TYPING)
        self.assertEqual(self.desk_woken(), [])
        # a busy box only defers a wake: the waker would type it once the box empties, so none may be owed
        self.assertEqual(mesh._wake_needed(DESK)[0], 0, "no deferred wake is owed for the desk's own rows")

    def test_a_lane_call_still_wakes_the_desk_at_once(self):
        self.as_lane("swcx")
        self.ok("decision_open", {"question": "lane asks the desk?", "urgent": True})
        typed = [c for c in self.desk_woken() if "send-keys" in c or "paste-buffer" in c]
        self.assertTrue(typed, "a lane's urgent call is typed into the desk")


class PassiveToLiveLanes(SelfWakeBase):
    LANES = ("swcx", "swoc", "swcl", "swki", "swag")

    def woken(self, lane):
        pane = self.roster[lane]["pane"]
        return {"swcx": lambda: self.codex_queues("thr-1"),
                "swoc": lambda: [p for p in self.srv.posts if "ses_sw" in p[0]]}.get(
            lane, lambda: [c for c in self.pane_touches(pane) if "send-keys" in c or "paste-buffer" in c])()

    def setUp(self):
        super().setUp()
        self.as_lane("SWROUTE")
        # agy reads its pane before typing: give it a plain idle prompt so the control can type
        with open(self.tmux + ".screen", "w") as f:
            f.write("❯ \n")

    def test_passive_peer_send_types_nothing_on_any_cli(self):
        for lane in self.LANES:
            with self.subTest(lane=lane):
                res = self.ok("peer_send", {"to": lane, "text": "fyi: build is green", "passive": True})
                self.assertIn("no wake", res)
                self.assertEqual(self.woken(lane), [], "%s: a passive note wakes nothing" % lane)
                rows = self.inbox(lane)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["quiet"], "record-only")

    def test_record_only_note_types_nothing_on_any_cli(self):
        for lane in self.LANES:
            with self.subTest(lane=lane):
                mesh.deliver("SWROUTE", lane, "[refreshed Q3 by %s] still holds" % DESK, record_only=True)
                self.assertEqual(self.woken(lane), [], lane)
                self.assertEqual(len(self.inbox(lane)), 1)
                self.assertEqual(mesh._wake_needed(lane)[0], 0)

    def test_control_an_ordinary_send_still_wakes_every_cli(self):
        for lane in self.LANES:
            with self.subTest(lane=lane):
                self.ok("peer_send", {"to": lane, "text": "please look at this"})
                self.assertTrue(self.woken(lane), "%s: an actionable message still wakes" % lane)
                self.assertNotIn("quiet", self.inbox(lane)[-1])

    def test_passive_must_be_boolean(self):
        r = mesh.call_tool("peer_send", {"to": "swcx", "text": "x", "passive": "yes"})
        self.assertTrue(r["isError"])

    def test_passive_rows_do_not_feed_the_unread_watch(self):
        mesh.deliver("SWROUTE", DESK, "fleet: a lifecycle notice", record_only=True)
        self.assertEqual(mesh.unread_asks(DESK), [])
        self.assertEqual(mesh._rewake_lines(DESK)[0], 0, "the doorbell does not ring for it")
        mesh.deliver("SWROUTE", DESK, "an actual ask")
        self.assertEqual(len(mesh.unread_asks(DESK)), 1, "control: an ask still counts")



class SpeakerForTheLane(SelfWakeBase):
    """Issue #703: the browser-job supervisor writes under its session's own name from another process to wake it.
    With wake_self that send wakes a live lane and reopens a parked one; without it, it stays the #698 quiet row."""

    def setUp(self):
        super().setUp()
        self.as_lane("SWROUTE")  # the caller's own FLEET_NAME is not what makes it self: frm == to is

    def test_wake_self_wakes_a_live_lane(self):
        res = mesh.deliver("swcx", "swcx", "BROWSER-JOB-CHECK: j1 is still running", wake_self=True)
        self.assertEqual(len(self.codex_queues("thr-1")), 1, res)
        self.assertNotIn("quiet", self.inbox("swcx")[-1])

    def test_control_without_wake_self_it_stays_quiet(self):
        res = mesh.deliver("swcx", "swcx", "BROWSER-JOB-CHECK: j1 is still running")
        self.assertIn("sent to itself", res)
        self.assertEqual(self.codex_queues("thr-1"), [])
        self.assertEqual(self.inbox("swcx")[-1]["quiet"], "self")

    def _park(self, name):
        self.roster[name]["status"] = "parked"
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def test_wake_self_reopens_a_parked_lane(self):
        self._park("swcx")
        seen = []
        real = mesh.reopen_or_heal
        mesh.reopen_or_heal = lambda frm, to, entry: (seen.append((frm, to)), (None, entry, "stubbed"))[1]
        try:
            res = mesh.deliver("swcx", "swcx", "BROWSER-JOB-WAKE", wake_self=True)
            self.assertEqual(seen, [("swcx", "swcx")], res)
            seen.clear()
            res = mesh.deliver("swcx", "swcx", "BROWSER-JOB-WAKE")  # control: the #698 rule still holds
            self.assertEqual(seen, [], res)
            self.assertIn("not reopened for a message to itself", res)
        finally:
            mesh.reopen_or_heal = real


class ReopenFalse(SelfWakeBase):
    """Issue #706: reopen=False (the live-call intake's notices) wakes a live lane but never reopens a parked one."""

    def setUp(self):
        super().setUp()
        self.as_lane("SWROUTE")

    def test_wakes_a_live_lane(self):
        res = mesh.deliver("live-intake", "swcx", "LIVE-CALL start c1.", reopen=False)
        self.assertEqual(len(self.codex_queues("thr-1")), 1, res)
        self.assertNotIn("quiet", self.inbox("swcx")[-1])

    def test_control_record_only_wakes_nothing(self):
        mesh.deliver("live-intake", "swcx", "LIVE-CALL start c1.", record_only=True)
        self.assertEqual(self.codex_queues("thr-1"), [])

    def test_leaves_a_parked_lane_parked(self):
        self.roster["swcx"]["status"] = "parked"
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        seen = []
        real = mesh.reopen_or_heal
        mesh.reopen_or_heal = lambda frm, to, entry: (seen.append(to), (None, entry, "stubbed"))[1]
        try:
            res = mesh.deliver("live-intake", "swcx", "LIVE-CALL start c1.", reopen=False)
            self.assertEqual(seen, [], res)
            self.assertIn("not reopened", res)
            self.assertEqual(len(self.inbox("swcx")), 1)
            mesh.deliver("live-intake", "swcx", "an ordinary message")  # control: the default still reopens
            self.assertEqual(seen, ["swcx"])
        finally:
            mesh.reopen_or_heal = real

class PointerPickup(SelfWakeBase):
    """Q994 (#698): a codex or kiro lane is woken by the inbox pointer only, and still reads the full message, exactly
    once, at its next peer_inbox. kiro is checked on both transports: a tmux pane (typed pointer) and ACP (host prompt)."""
    MSG = "run the build and post the log path 7c41"

    def setUp(self):
        super().setUp()
        self.roster["swka"] = {"name": "swka", "cli": "kiro", "mode": "prompt", "pane": None, "transport": "acp",
                               "session_id": "sess_sw-2"}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        sys.path.insert(0, os.path.join(tm.ROOT, "lib"))
        import fleet_acp_host
        self.acp_prompts = []
        orig = fleet_acp_host.request
        fleet_acp_host.request = lambda to, doc, t=None: (self.acp_prompts.append((to, doc)) or {"ok": True, "queued": 1})
        self.addCleanup(setattr, fleet_acp_host, "request", orig)
        orig_alive = fleet_acp_host.alive
        fleet_acp_host.alive = lambda name: name == "swka"  # the ACP lane's host answers; nothing else is faked
        self.addCleanup(setattr, fleet_acp_host, "alive", orig_alive)
        self.as_lane("SWROUTE")

    def wake_text(self, lane):
        if lane == "swcx":
            return [c[-1] for c in self.codex_queues("thr-1")]
        if lane == "swka":
            return [d["text"] for to, d in self.acp_prompts if to == "swka"]
        # a typed wake is two calls, the line then Enter: the line is the one that names its sender
        return [" ".join(c) for c in self.pane_touches("%4")
                if ("send-keys" in c or "paste-buffer" in c) and "message from" in " ".join(c)]

    def test_pointer_then_peer_inbox_reads_the_full_message_once(self):
        for lane in ("swcx", "swki", "swka"):
            with self.subTest(lane=lane):
                self.as_lane("SWROUTE")
                self.ok("peer_send", {"to": lane, "text": self.MSG})
                woke = self.wake_text(lane)
                self.assertTrue(woke, "%s: control: the lane was woken" % lane)
                self.assertTrue(all("run peer_inbox" in w for w in woke), woke)
                self.assertFalse(any("7c41" in w for w in woke), "%s: the wake carries no message text: %r" % (lane, woke))
                self.as_lane(lane)
                first = self.ok("peer_inbox", {})
                self.assertIn(self.MSG, first, "%s: the full message is read from the inbox" % lane)
                self.assertEqual(first.count("7c41"), 1)
                self.assertEqual(self.ok("peer_inbox", {}), "no unread messages", "%s: read exactly once" % lane)


if __name__ == "__main__":
    unittest.main()
