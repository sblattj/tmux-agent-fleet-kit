"""A typed wake must never splice into text a human is typing (Q158).

Real tmux on a private, throwaway socket (`tmux -L fleetwake-<pid>-<n>`), never the live fleet's server. The fixture
pane is a tiny line-reading prompt that draws `❯ ` like Claude Code's input row and logs every submitted line, so
a splice shows up as a submitted `good morni[fleet] message from ...` line.
"""
import importlib.util
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")

spec = importlib.util.spec_from_file_location("fleet_mesh", MESH)
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)

# a line-reading prompt: rule, `❯ `, the tty echoes what is typed; Enter appends the line to $1
FIXTURE = r'''
log=$1
while :; do
  printf '%s\n' "────────────────────────────────────────"
  IFS= read -r -p "❯ " line || exit 0
  printf 'SUBMIT:%s\n' "$line" >> "$log"
done
'''

_N = [0]


def _lane_cmd(state, cmd, name="cl"):
    """The tmux command that runs cmd in a lane's pane the way the launcher does (issue #388)."""
    script = os.path.join(state, "launch", name + ".sh")
    os.makedirs(os.path.dirname(script), exist_ok=True)
    with open(script, "w") as f:
        f.write("exec %s\n" % cmd)
    return "bash '%s'" % script


def _wait(pred, timeout=8.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


SENT = re.compile(r" \(sent \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\)")


def unsent(text):
    """A pointer without its send time (#776): a later line from the same sender moves the time `note()` reads, and
    the time itself is tested in test_mesh.py and test_peer_send_time.py."""
    return SENT.sub("", text)


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class WakeSpliceTest(unittest.TestCase):
    def setUp(self):
        _N[0] += 1
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "wakesplice-*"), "fleetwake")  # #913
        self.sock = "fleetwake-%d-%d" % (os.getpid(), _N[0])
        self.tmp = tempfile.mkdtemp(prefix="wakesplice-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.log = os.path.join(self.tmp, "submitted.log")
        open(self.log, "w").close()
        script = os.path.join(self.tmp, "prompt.sh")
        with open(script, "w") as f:
            f.write(FIXTURE)
        self.env = {"FLEET_STATE": self.state, "FLEET_TMUX_SOCKET": self.sock, "FLEET_NAME": "alpha",
                    "FLEET_DECIDE": "DECISIONS", "FLEET_ROUTE": "ORCHESTRATOR",
                    "FLEET_CLAUDE_JSON": os.path.join(self.tmp, "claude.json"),
                    # the deferred waker: short bound and backoff so the tests run in seconds
                    "FLEET_WAKE_DEFER_MAX": "6", "FLEET_WAKE_BACKOFF": "0.3", "FLEET_WAKE_QUIET": "0",
                    "FLEET_NATIVE_GRACE": "120", "CLAUDECODE": "", "FLEET_WAKE_SPAWN": "1"}
        self._saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        # #305: a refused or failed kill fails the test; registered before the server starts so setUp failures reap too
        guard_own_tmux(self.sock, None, [self.tmp])  # #913: TERM, HUP, INT or exit stops the server, removes the dir
        self.addCleanup(kill_own_tmux, self.sock)
        self.prompt_cmd = "env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 bash --norc --noprofile %s %s" % (script, self.log)
        subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "w", "-x", "120",
                        "-y", "30", _lane_cmd(self.state, self.prompt_cmd)], check=True)
        self.pane = self.tm("display-message", "-p", "-t", "w", "#{pane_id}").strip()
        roster = {"cl": {"name": "cl", "cli": "claude", "mode": "prompt", "pane": self.pane,
                         "session_id": "u-1", "port": None, "status": "running"}}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        self.assertTrue(_wait(lambda: self.cursor_line().startswith("❯")), "control: fixture prompt never drew")

    def tearDown(self):
        # the server is killed by the addCleanup in setUp (runs after this, still fails the test on a leak)
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        # a deferred waker of this test may still be sleeping: it exits once its bound passes; the state is ours
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tm(self, *args):
        return subprocess.run(["tmux", "-L", self.sock] + list(args), stdout=subprocess.PIPE,
                              universal_newlines=True, check=True).stdout

    def become_decisions(self, **kw):
        """The one lane is DECISIONS instead of cl: its row, and its pane started by its own launch script."""
        with open(os.path.join(self.state, "roster.json")) as f:
            roster = json.load(f)
        roster["DECISIONS"] = dict(roster.pop("cl"), name="DECISIONS", **kw)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        self.tm("respawn-pane", "-k", "-t", self.pane, _lane_cmd(self.state, self.prompt_cmd, "DECISIONS"))
        self.assertTrue(_wait(lambda: "DECISIONS.sh" in self.tm("display-message", "-p", "-t", self.pane,
                                                                "#{pane_start_command}")
                              and self.cursor_line().startswith("❯")), "control: fixture prompt never drew")

    def cursor_line(self):
        cy = self.tm("display-message", "-p", "-t", self.pane, "#{cursor_y}").strip()
        return self.tm("capture-pane", "-p", "-t", self.pane, "-S", cy, "-E", cy).rstrip("\n").rstrip()

    def submitted(self):
        with open(self.log) as f:
            return [unsent(ln[len("SUBMIT:"):].rstrip("\n")) for ln in f if ln.startswith("SUBMIT:")]

    def raw_submitted(self):
        with open(self.log) as f:
            return [ln[len("SUBMIT:"):].rstrip("\n") for ln in f if ln.startswith("SUBMIT:")]

    def note(self):
        return unsent(mesh.wake_note("alpha", "cl", {"cli": "claude"}))

    def test_wake_never_splices_into_typed_input(self):
        self.tm("send-keys", "-t", self.pane, "-l", "good morni")  # the human, mid-word
        self.assertTrue(_wait(lambda: self.cursor_line() == "❯ good morni"), "control: human text never showed")
        res = mesh.deliver("alpha", "cl", "the body")
        time.sleep(1.0)
        spliced = [s for s in self.submitted() if "[fleet]" in s]
        print("RESULT typed-input: deliver=%r submitted=%r cursor_line=%r" % (res, self.submitted(),
                                                                             self.cursor_line()))
        self.assertEqual(spliced, [], "the wake was spliced into the human's text and submitted")
        self.assertEqual(self.cursor_line(), "❯ good morni", "the human's input was changed")
        self.assertEqual(json.loads(open(os.path.join(self.state, "inbox", "cl.jsonl")).readline())["text"],
                         "the body", "the inbox write must happen even when the wake is deferred")

    def test_empty_input_gets_the_wake_at_once(self):
        res = mesh.deliver("alpha", "cl", "the body")
        got = _wait(lambda: self.submitted(), timeout=3)
        print("RESULT empty-input: deliver=%r submitted=%r" % (res, got))
        self.assertEqual(got, [self.note()])
        self.assertIn("ok", res)

    def test_deferred_wake_lands_once_the_human_clears_the_input(self):
        self.tm("send-keys", "-t", self.pane, "-l", "good morni")
        self.assertTrue(_wait(lambda: self.cursor_line() == "❯ good morni"), "control: human text never showed")
        res = mesh.deliver("alpha", "cl", "the body")
        self.assertIn("deferred", res)
        time.sleep(1.0)
        self.assertEqual(self.submitted(), [], "control: nothing may be submitted while the human is typing")
        self.tm("send-keys", "-t", self.pane, "C-u")  # the human clears the box (or sends their own line)
        got = _wait(lambda: self.submitted(), timeout=8)
        print("RESULT deferred-then-clear: submitted=%r" % (got,))
        self.assertEqual(got, [self.note()])

    def test_past_the_bound_a_notice_is_left_and_nothing_is_typed(self):
        os.environ["FLEET_WAKE_DEFER_MAX"] = "1"
        self.tm("send-keys", "-t", self.pane, "-l", "good morni")
        self.assertTrue(_wait(lambda: self.cursor_line() == "❯ good morni"), "control: human text never showed")
        mesh.deliver("alpha", "cl", "the body")
        badge = _wait(lambda: self.opt("@fleet_unread"), timeout=10)
        print("RESULT past-bound: @fleet_unread=%r cursor_line=%r submitted=%r" % (badge, self.cursor_line(),
                                                                                  self.submitted()))
        self.assertEqual(badge, "1 from alpha")
        self.assertEqual(self.submitted(), [])
        self.assertEqual(self.cursor_line(), "❯ good morni")
        mesh.t_peer_inbox({"name": "cl"})  # reading the inbox clears the badge
        self.assertEqual(self.opt("@fleet_unread"), "")

    def test_parallel_senders_never_merge_or_jam_the_box(self):
        # two senders racing one empty pane: the per-pane lock serializes check, type, verify and Enter
        script = ("import importlib.util,sys;s=importlib.util.spec_from_file_location('m',%r);m=importlib.util."
                  "module_from_spec(s);s.loader.exec_module(m);print(m.deliver(sys.argv[1],'cl','body'))" % MESH)
        procs = [subprocess.Popen(["python3", "-c", script, frm], env=dict(os.environ, FLEET_WAKE_SPAWN="0"),
                                  stdout=subprocess.PIPE, universal_newlines=True) for frm in ("alpha", "beta")]
        outs = [p.communicate(timeout=30)[0].strip() for p in procs]
        got = _wait(lambda: len(self.submitted()) >= 1 and self.submitted(), timeout=5)
        time.sleep(1)
        print("RESULT parallel: outs=%r submitted=%r cursor_line=%r" % (outs, self.submitted(), self.cursor_line()))
        notes = {unsent(mesh.wake_note(f, "cl", {"cli": "claude"})) for f in ("alpha", "beta")}
        self.assertTrue(got)
        self.assertTrue(set(self.submitted()) <= notes, "a merged or partial pointer was submitted")
        # issue #852: the first sender marks the lines woken under the pane lock, so the second never pastes a pointer
        # it then has to clear again (this fixture has no readline: the clear keys land as `^A^K` and jam the box)
        self.assertFalse([o for o in outs if "cleared an unsent pointer" in o], "a sender pasted, then cleared it")
        self.assertEqual(self.cursor_line(), "❯", "the box was left jammed with an unsent pointer")

    def test_landed_runs_under_the_pane_lock(self):
        # issue #852: the caller's mark_woken runs before the pane lock drops, so no second sender sees stale state
        held = []

        def landed():
            probe = mesh._PaneLock(self.pane, wait=0)
            held.append(not probe.__enter__())
            probe.__exit__()

        ok, why = mesh.type_wake(self.pane, self.note(), "claude", landed=landed)
        self.assertTrue(_wait(lambda: self.submitted(), timeout=3), "control: the pointer never landed")
        print("RESULT landed: ok=%r why=%r held=%r" % (ok, why, held))
        self.assertIs(ok, True)
        self.assertEqual(held, [True], "landed ran without the pane lock held (or not at all)")
        # control: after type_wake returns the lock is free again, so the probe itself can take it
        probe = mesh._PaneLock(self.pane, wait=0)
        self.assertTrue(probe.__enter__())
        probe.__exit__()
        # control: a busy box gets no landed call
        self.tm("send-keys", "-t", self.pane, "-l", "good morni")
        self.assertTrue(_wait(lambda: self.cursor_line() == "❯ good morni"), "control: human text never showed")
        self.assertIsNone(mesh.type_wake(self.pane, self.note(), "claude", landed=lambda: held.append("busy"))[0])
        self.assertEqual(held, [True])

    def test_a_pointer_left_unsent_gets_its_enter(self):
        self.tm("send-keys", "-t", self.pane, "-l", self.note())  # an earlier wake whose Enter never went
        self.assertTrue(_wait(lambda: "[fleet]" in self.tm("capture-pane", "-p", "-t", self.pane)),
                        "control: leftover pointer never showed")
        self.assertEqual(mesh.pane_busy(self.pane)[0], True, "control: a box holding text reads busy")
        ok, why = mesh.type_wake(self.pane, self.note())
        got = _wait(lambda: self.submitted(), timeout=3)
        print("RESULT leftover: ok=%r why=%r submitted=%r" % (ok, why, got))
        self.assertTrue(ok)
        self.assertEqual(got, [self.note()])
        # control: a leftover pointer is not cleared for a non-pointer text (fleet park's /compact): busy
        self.tm("send-keys", "-t", self.pane, "-l", self.note())
        _wait(lambda: self.tm("capture-pane", "-p", "-t", self.pane).count("[fleet]") >= 2)
        self.assertIsNone(mesh.type_wake(self.pane, "/compact")[0])

    def test_guarded_type_cli_refuses_a_typed_box(self):
        self.tm("send-keys", "-t", self.pane, "-l", "good morni")
        self.assertTrue(_wait(lambda: self.cursor_line() == "❯ good morni"), "control: human text never showed")
        p = subprocess.run(["python3", MESH, "type", self.pane, "/compact"], stdout=subprocess.PIPE,
                           universal_newlines=True)
        print("RESULT type-cli busy: rc=%d out=%r line=%r" % (p.returncode, p.stdout, self.cursor_line()))
        self.assertEqual(p.returncode, 3)
        self.assertEqual(self.cursor_line(), "❯ good morni")
        self.tm("send-keys", "-t", self.pane, "C-u")
        _wait(lambda: self.cursor_line() == "❯")
        p = subprocess.run(["python3", MESH, "type", self.pane, "/compact"], stdout=subprocess.PIPE,
                           universal_newlines=True)
        self.assertEqual(p.returncode, 0, p.stdout)  # control: an empty box takes it
        self.assertEqual(_wait(lambda: self.submitted(), timeout=3), ["/compact"])

    def opt(self, name):
        p = subprocess.run(["tmux", "-L", self.sock, "show-options", "-p", "-v", "-t", self.pane, name],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
        return p.stdout.strip()

    def claude_sender(self):
        """Make this process look like lane `alpha`'s own fleet MCP server inside Claude Code."""
        with open(os.path.join(self.state, "roster.json")) as f:
            roster = json.load(f)
        roster["alpha"] = {"name": "alpha", "cli": "claude", "mode": "prompt", "pane": "%99", "status": "running"}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        os.environ["CLAUDECODE"] = "1"
        os.environ["FLEET_NATIVE_GRACE"] = "2"

    def waker_done(self):
        """True once a detached `wake-later` has exited: its result line (stdout, flushed at exit) is in its log."""
        try:
            with open(os.path.join(self.state, "log", "wake-later.log")) as f:
                lines = [ln.strip() for ln in f]
        except OSError:
            return False
        return any(ln in ("nothing to wake", "woke", "notice", "gave up") for ln in lines)

    def test_claude_to_claude_goes_native_and_types_nothing(self):
        self.claude_sender()
        # control: the `fleet_mesh.py send` / `fleet send` CLI path never goes native (no agent reads its result)
        self.assertFalse(mesh.deliver("alpha", "cl", "cli body").count("SendMessage"))
        _wait(lambda: self.submitted(), timeout=3)
        self.assertEqual(self.submitted(), [self.note()], "control: the CLI send got the plain guarded wake")
        first = self.submitted()
        self.assertRegex(self.raw_submitted()[0], SENT)  # issue #776: the typed pointer names a send time
        res = mesh.call_tool("peer_send", {"to": "cl", "text": "the body"})["content"][0]["text"]
        self.assertIn("SendMessage", res)
        rec = json.loads(open(os.path.join(self.state, "inbox", "cl.jsonl")).readlines()[-1])
        self.assertEqual((rec["text"], rec.get("native")), ("the body", "pending"))
        self.assertIn("starting with `[sent %s] `" % rec["at"], res)  # issue #776: the row's own time, for SendMessage
        # the sender's SendMessage fires the PostToolUse mirror hook, which links instead of duplicating
        out = mesh.mirror({"tool_name": "SendMessage", "tool_input": {"to": "cl", "message": "the body"}})
        self.assertTrue(out.startswith("linked"), out)
        self.assertEqual(len(open(os.path.join(self.state, "inbox", "cl.jsonl")).readlines()), 2)
        # the waker is the only thing that could type a second pointer: wait (bounded, past the 2s grace plus the
        # 6s defer bound) until it has exited, i.e. printed its result line ("nothing to wake" when it saw the link)
        _wait(self.waker_done, timeout=15)
        print("RESULT native: deliver=%r mirror=%r submitted=%r" % (res, out, self.submitted()))
        self.assertEqual(self.submitted(), first, "no second pointer: the CLI line was already woken")

    def test_decision_tools_go_native_only_over_mcp(self):
        self.claude_sender()
        self.become_decisions()
        res = mesh.call_tool("decision_open", {"question": "ship it?"})["content"][0]["text"]
        print("RESULT decision native: %r submitted=%r" % (res, self.submitted()))
        self.assertIn("SendMessage", res)
        # control: an engine (WATCH, probe) calling the function directly gets the guarded typed wake
        res = mesh.t_decision_open({"from": "alpha", "question": "engine q?"})
        self.assertNotIn("SendMessage", res)
        self.assertEqual(len(_wait(lambda: self.submitted(), timeout=3)), 1)

    def test_claude_to_claude_without_sendmessage_falls_back_after_the_grace(self):
        self.claude_sender()
        mesh.call_tool("peer_send", {"to": "cl", "text": "the body"})["content"][0]["text"]
        time.sleep(1)
        self.assertEqual(self.submitted(), [], "control: nothing typed inside the grace")
        got = _wait(lambda: self.submitted(), timeout=10)
        print("RESULT native-fallback: submitted=%r" % (got,))
        self.assertEqual(got, [self.note()])

    # ---- issue #34: the decision desk pane never gets typed keys, empty input or not
    def set_role(self, role, name="cl"):
        with open(os.path.join(self.state, "roster.json")) as f:
            roster = json.load(f)
        roster[name]["role"] = role
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)

    def test_decide_pane_with_empty_input_gets_no_keys_only_a_notice(self):
        self.set_role("decide")
        res = mesh.deliver("alpha", "cl", "the body")
        time.sleep(1.0)
        print("RESULT decide-empty: deliver=%r submitted=%r cursor=%r" % (res, self.submitted(), self.cursor_line()))
        self.assertEqual(self.submitted(), [], "a wake was typed into the decision desk pane")
        self.assertEqual(self.cursor_line(), "❯", "the decision desk input box was touched")
        self.assertIn("not typed", res)
        self.assertTrue(self.opt("@fleet_unread"), "no @fleet_unread notice on the pane")
        self.assertEqual(json.loads(open(os.path.join(self.state, "inbox", "cl.jsonl")).readline())["text"],
                         "the body", "the inbox line is the record")

    def test_no_type_roles_is_configurable(self):
        self.set_role("decide")
        os.environ["FLEET_NO_TYPE_ROLES"] = ""  # control: empty set, the decide pane takes a typed wake again
        try:
            mesh.deliver("alpha", "cl", "the body")
            self.assertEqual(_wait(lambda: self.submitted(), timeout=3), [self.note()])
            self.set_role("route")
            os.environ["FLEET_NO_TYPE_ROLES"] = "decide, route"
            mesh.deliver("alpha", "cl", "second")
            time.sleep(1.0)
            self.assertEqual(self.submitted(), [self.note()], "a route pane in FLEET_NO_TYPE_ROLES got keys")
        finally:
            os.environ.pop("FLEET_NO_TYPE_ROLES", None)

    def test_decision_engine_rewake_types_nothing_into_decide(self):
        self.become_decisions(role="decide")
        res = mesh.t_decision_open({"from": "alpha", "question": "engine q?"})
        time.sleep(1.0)
        print("RESULT decide-engine: %r submitted=%r" % (res, self.submitted()))
        self.assertEqual(self.submitted(), [])
        self.assertEqual(self.cursor_line(), "❯")

    def test_claude_to_decide_goes_native_with_no_typed_fallback(self):
        self.claude_sender()
        self.set_role("decide")
        res = mesh.call_tool("peer_send", {"to": "cl", "text": "the body"})["content"][0]["text"]
        self.assertIn("SendMessage", res)
        self.assertIn("never gets typed keys", res)
        rec = json.loads(open(os.path.join(self.state, "inbox", "cl.jsonl")).readlines()[-1])
        self.assertEqual(rec.get("native"), "pending")
        got = _wait(lambda: self.opt("@fleet_unread"), timeout=10)  # the waker outlives the 2s grace
        print("RESULT decide-native: deliver=%r submitted=%r unread=%r" % (res, self.submitted(), got))
        self.assertTrue(got, "no tmux notice after the grace ran out")
        self.assertEqual(self.submitted(), [], "the typed fallback still fired into the decision desk pane")
        self.assertEqual(self.cursor_line(), "❯")


class InputStateTest(unittest.TestCase):
    """The pane parser on screens captured from the real CLIs (`capture-pane -p -e`, 2026-11-23)."""

    def test_recorded_screens(self):
        with open(os.path.join(ROOT, "test", "fixtures", "wake_screens.json")) as f:
            screens = json.load(f)
        # kiro_goal_paused_footer (issue #785, kiro-cli 3.10.2): a paused goal loop's footer over an idle empty prompt
        # kiro_working_queued (issue #788, reconstructed): a running turn's dim `Kiro is working` row reads as an empty
        # prompt; the Kiro re-arm tells it apart with kiro_turn_running (test_kiro_rearm_queued.py)
        want = {"agy_empty": "empty", "claude_empty": "empty", "kiro_empty": "empty", "kiro_goal_paused_footer": "empty",
                "kiro_working_queued": "empty", "kiro_working_2_queued": "empty"}
        for key, v in sorted(screens.items()):
            got = mesh.input_state(v["screen"], v["cx"], v["cy"])[0]
            print("LABEL %s -> %s" % (key, got))
            self.assertEqual(got, want.get(key, "busy"), key)
        for cli in ("agy", "claude", "kiro"):
            v = screens[cli + "_typed"]
            self.assertEqual(mesh.input_text(v["screen"], v["cy"]), "good morni", cli)
            v = screens[cli + "_empty"]
            self.assertEqual(mesh.input_text(v["screen"], v["cy"]), "", cli)

    def test_agy_ready_requires_idle_input_box(self):
        with open(os.path.join(ROOT, "test", "fixtures", "wake_screens.json")) as f:
            screens = json.load(f)
        v = screens["agy_empty"]
        rows = v["screen"].splitlines()
        default = "\n".join(rows[:-1] + ["? for shortcuts"])
        typed = screens["agy_typed"]
        draft = "\n".join(typed["screen"].splitlines()[:-1] + ["? for shortcuts"])
        for label, screen, cx, cy, in_mode, ready in [
            ("recorded empty prompt", v["screen"], v["cx"], v["cy"], False, True),
            ("default footer", default, v["cx"], v["cy"], False, True),
            ("unrelated shortcut text", "Working...\nEarlier output says ? for shortcuts", 0, 0, False, False),
            ("trust dialog", "? for shortcuts\nDo you trust the contents?\n> Yes", 2, 2, False, False),
            ("draft with footer", draft, typed["cx"], typed["cy"], False, False),
            ("stray prompt glyph", "> ", 2, 0, False, False),
            ("active generation", v["screen"].replace(rows[0], "Thinking... (esc to cancel)"),
             v["cx"], v["cy"], False, False),
            ("copy mode", default, v["cx"], v["cy"], True, False),
            ("unreadable pane", None, 0, 0, False, False),
        ]:
            with self.subTest(label=label):
                with mock.patch.object(mesh, "_read_screen", return_value=(screen, cx, cy, in_mode)):
                    ok, why = mesh.agy_ready("%0")
                self.assertEqual(ok, ready, why)

    def test_kiro_compact_menu(self):
        # issue #316: real Kiro 3.8.1 after `/compact` was typed: the cursor sits on the menu row under the prompt row
        with open(os.path.join(ROOT, "test", "fixtures", "wake_screens.json")) as f:
            v = json.load(f)["kiro_compact_menu"]
        scr, cx, cy = v["screen"], v["cx"], v["cy"]
        st, why = mesh.input_state(scr, cx, cy)
        print("RESULT kiro-menu input_state: %s %r" % (st, why))
        self.assertEqual(st, "busy")  # the issue's refusal: not an empty prompt, so nothing new is typed into it
        self.assertTrue(mesh.slash_menu(scr, cy, "/compact"))
        print("RESULT kiro-menu slash_menu(/compact): True")
        # controls: another command, a prefix, plain text, and the cursor on another row never read as our menu
        for w in ("/compac", "/clear", "compact", ""):
            self.assertFalse(mesh.slash_menu(scr, cy, w), w)
        self.assertFalse(mesh.slash_menu(scr, cy - 1, "/compact"))
        self.assertFalse(mesh.slash_menu(scr, cy + 1, "/compact"))
        # the prompt row holding more than the command (a human's text after it) is not our menu
        rows = scr.split("\n")
        rows[cy - 1] = rows[cy - 1].replace("/compact", "/compact now please")
        self.assertFalse(mesh.slash_menu("\n".join(rows), cy, "/compact"))
        # Kiro's trust-all confirmation (a dialog with a glyph row, no slash command) is not a menu either
        trust = "Warning: trust all tools\n❯ No, exit\n  Yes, I accept\nesc to cancel · ↵ to select\n"
        self.assertFalse(mesh.slash_menu(trust, 2, "/compact"))
        # the empty and typed kiro screens are not menus
        with open(os.path.join(ROOT, "test", "fixtures", "wake_screens.json")) as f:
            screens = json.load(f)
        for k in ("kiro_empty", "kiro_typed", "claude_empty", "agy_empty"):
            self.assertFalse(mesh.slash_menu(screens[k]["screen"], screens[k]["cy"], "/compact"), k)

    def test_claude_install_dialogs_are_named(self):
        # issue #69: built from the Claude Code 2.1.332 bundle's dialog strings; the cursor sits on the option list
        lsp = ("LSP plugin recommendation\n Plugin: clangd-lsp\n Install this LSP plugin?\n"
               "\u276f 1. Yes\n  2. No\n  3. Never for this plugin\n  4. Disable all LSP recommendations\n")
        st, why = mesh.input_state(lsp, 2, 3)
        print("RESULT lsp-dialog: %s %r" % (st, why))
        self.assertEqual(st, "busy")
        self.assertIn("LSP plugin recommendation dialog", why)
        self.assertIn("lspRecommendationDisabled=true", why)
        hint = ("Plugin recommendation\n The make command suggests installing a plugin.\n Would you like to install it?\n"
                "\u276f 1. Yes, install\n  2. No\n  3. No, and don't show plugin installation hints again\n")
        st, why = mesh.input_state(hint, 2, 3)
        print("RESULT hint-dialog: %s %r" % (st, why))
        self.assertEqual(st, "busy")
        self.assertIn("claudeCodeHints.disabled=true", why)
        self.assertNotIn("LSP", why)
        # controls: another dialog keeps the generic reason, and an empty prompt under a transcript that only
        # quotes the dialog text is still empty
        st, why = mesh.input_state("Some other menu\n\u276f 1. Pick me\n", 2, 1)
        self.assertEqual(st, "busy")
        self.assertNotIn("~/.claude.json", why)
        quoted = "the lane said: Install this LSP plugin? showed up\n\u2500" + "\u2500" * 20 + "\n\u276f \n"
        self.assertEqual(mesh.input_state(quoted, 2, 2)[0], "empty")
        # a menu row under history that only quotes the strings in a sentence keeps a reason without the keys
        st, why = mesh.input_state("we saw Install this LSP plugin? earlier\n\u276f 1. Pick me\n", 2, 1)
        self.assertNotIn("~/.claude.json", why)
        # a bordered dialog (Ink box) is still named
        boxed = "\u2502 Install this LSP plugin?          \u2502\n\u2502 \u276f 1. Yes \u2502\n"
        self.assertIn("lspRecommendationDisabled", mesh.input_state(boxed, 4, 1)[1])

    def test_claudes_block_cursor_on_a_placeholder_is_no_typed_text(self):
        # captured from Claude Code 2.1.337 after a refused turn (2026-12-06, issue #374): its own cursor sits on the
        # placeholder's first letter (reverse video), the rest is faint
        rule = "\n\x1b[38;5;244m" + "\u2500" * 40 + "\n"
        for row in ("\x1b[39m\u276f\xa0\x1b[7mO\x1b[0;2mnce fixed, resend your message\x1b[0m",
                    "\x1b[39m\u276f\xa0\x1b[7mO\x1b[0;2mnce\x1b[0m \x1b[2mfixed,\x1b[0m \x1b[2mresend\x1b[0m"):
            self.assertEqual(mesh.input_state(row + rule, 2, 0), ("empty", "empty prompt"))
            self.assertEqual(mesh.input_text(row + rule, 0), "")
        # controls: typed text with the cursor moved back to its start
        for row in ("\u276f\xa0\x1b[7mO\x1b[0mnce fixed", "\u276f\xa0\x1b[7mO\x1b[0m", "\u276f\xa0\x1b[7mO\x1b[0m \x1b[2mhint\x1b[0m",
                    "\u276f\xa0\x1b[7m/\x1b[0;38;5;153mcompact\x1b[39m", "\u276f\xa0\x1b[7mO\x1b[0;2mnce\x1b[0m typed"):
            self.assertEqual(mesh.input_state(row + rule, 2, 0)[0], "busy", repr(row))
        self.assertEqual(mesh.input_state("\u276f\xa0g\x1b[7mi\x1b[0;2mt status\x1b[0m" + rule, 3, 0)[0], "busy")

    def test_claude_colours_a_typed_slash_command(self):
        # captured from a live Claude Code 2.1.330 lane after `/mcp` was typed (2026-11-23): the command is colour 153
        screen = "\u276f\xa0\x1b[38;5;153m/mcp\x1b[39m\n\x1b[38;5;244m" + "\u2500" * 40 + "\n"
        self.assertEqual(mesh.input_text(screen, 0), "", "control: the solid reading drops coloured cells")
        self.assertEqual(mesh.input_text(screen, 0, every=True), "/mcp")

    def test_claude_vim_normal_mode_is_not_busy_and_vim_is_read_from_settings_json(self):
        # issue #38: NORMAL mode is not busy any more (a Claude pane gets a bracketed paste, which NORMAL mode takes
        # verbatim), and editorMode is read from Claude's settings.json, where 2.1.33x keeps it, not only ~/.claude.json
        tmp = tempfile.mkdtemp()
        cfgdir = os.path.join(tmp, "cfg")
        os.makedirs(cfgdir)
        keys = ("FLEET_CLAUDE_JSON", "FLEET_CLAUDE_SETTINGS", "CLAUDE_CONFIG_DIR", "FLEET_WAKE_QUIET")
        old = {k: os.environ.get(k) for k in keys}
        os.environ.pop("FLEET_CLAUDE_SETTINGS", None)
        os.environ.update(FLEET_CLAUDE_JSON=os.path.join(tmp, "claude.json"), CLAUDE_CONFIG_DIR=cfgdir,
                          FLEET_WAKE_QUIET="0")
        rule = "\u2500" * 40
        normal = "\u276f \n%s\n  bypass permissions on\n" % rule
        insert = "\u276f \n%s\n  -- INSERT -- bypass permissions on\n" % rule
        orig = mesh._read_screen
        try:
            self.assertFalse(mesh._claude_vim(), "control: no settings file says vim")
            with open(os.path.join(cfgdir, "settings.json"), "w") as f:
                json.dump({"editorMode": "vim"}, f)
            self.assertTrue(mesh._claude_vim(), "editorMode in settings.json was not read")
            self.assertTrue(mesh._vim_normal(normal, 0))
            self.assertFalse(mesh._vim_normal(insert, 0))
            self.assertTrue(mesh._vim_normal("-- INSERT -- in a reply above\n" + normal, 1),
                            "text above the prompt row faked the INSERT footer")
            for screen in (normal, insert):
                mesh._read_screen = lambda pane, s=screen: (s, 2, 0, False)
                got = mesh.pane_busy("%0")
                print("LABEL insert=%s -> %r" % ("INSERT" in screen, got))
                self.assertFalse(got[0], screen)
        finally:
            mesh._read_screen = orig
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_vim_normal_mode_and_bad_cursor_are_busy(self):
        self.assertEqual(mesh.input_state("❯ \n-- NORMAL --\n", 2, 0)[0], "busy")
        self.assertEqual(mesh.input_state("❯ \n", 2, 5)[0], "busy")
        self.assertEqual(mesh.input_state("❯ \n", 2, 0)[0], "empty")  # control



VIM_FIXTURE = os.path.join(ROOT, "test", "fixtures", "vim_prompt.py")


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class VimNormalWakeTest(unittest.TestCase):
    """Issue #38: a Claude pane in vim NORMAL mode ate `[fleet] mes` and kept `sage from ...` stuck in the box.
    The fixture (test/fixtures/vim_prompt.py) eats typed keys the way Claude Code 2.1.332 does (measured live, the same
    fragment) and takes a bracketed paste verbatim. Real tmux on a private socket; the wake goes through deliver()."""

    def start(self, mode="normal", eat=0, vim_config=False, paste_delay=0, spawn="0", role=None):
        _N[0] += 1
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "wakevim-*"), "fleetvim")  # #913
        self.sock = "fleetvim-%d-%d" % (os.getpid(), _N[0])
        self.tmp = tempfile.mkdtemp(prefix="wakevim-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.log = os.path.join(self.tmp, "submitted.log")
        open(self.log, "w").close()
        settings = os.path.join(self.tmp, "settings.json")
        with open(settings, "w") as f:
            json.dump({"editorMode": "vim"} if vim_config else {}, f)
        self.env = {"FLEET_STATE": self.state, "FLEET_TMUX_SOCKET": self.sock, "FLEET_NAME": "alpha",
                    "FLEET_DECIDE": "DECISIONS", "FLEET_ROUTE": "ORCHESTRATOR",
                    "FLEET_CLAUDE_JSON": os.path.join(self.tmp, "claude.json"), "FLEET_CLAUDE_SETTINGS": settings,
                    "FLEET_WAKE_DEFER_MAX": "6", "FLEET_WAKE_BACKOFF": "0.3", "FLEET_WAKE_QUIET": "0",
                    "FLEET_NATIVE_GRACE": "120", "CLAUDECODE": "", "FLEET_WAKE_SPAWN": spawn}
        self._saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        # one cleanup per server: a failed subTest skips the loop's tearDown and start() replaces self.sock
        # #305: kill_own_tmux fails the test when the server survives the kill
        guard_own_tmux(self.sock, None, [self.tmp])  # #913: TERM, HUP, INT or exit stops the server, removes the dir
        self.addCleanup(kill_own_tmux, self.sock)
        subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "w", "-x", "120",
                        "-y", "30", _lane_cmd(self.state, "env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 FIXTURE_EAT=%d "
                                        "FIXTURE_PASTE_DELAY=%s %s %s %s %s" % (eat, paste_delay, sys.executable, VIM_FIXTURE,
                                                                                self.log, mode))], check=True)
        self.pane = self.tm("display-message", "-p", "-t", "w", "#{pane_id}").strip()
        roster = {"cl": {"name": "cl", "cli": "claude", "mode": "prompt", "pane": self.pane,
                         "session_id": "u-1", "port": None, "status": "running"}}
        if role:
            roster["cl"]["role"] = role
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        self.assertTrue(_wait(lambda: "❯" in self.tm("capture-pane", "-p", "-t", self.pane)),
                        "control: fixture prompt never drew")

    def tearDown(self):
        # servers are killed by the addCleanup in start(), one per server (runs after this)
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tm(self, *args):
        return subprocess.run(["tmux", "-L", self.sock] + list(args), stdout=subprocess.PIPE,
                              universal_newlines=True, check=True).stdout

    def row(self):
        return self.tm("capture-pane", "-p", "-t", self.pane).split("\n")[1].rstrip()

    def submitted(self):
        with open(self.log) as f:
            return [unsent(ln[len("SUBMIT:"):].rstrip("\n")) for ln in f if ln.startswith("SUBMIT:")]

    def raw_submitted(self):
        with open(self.log) as f:
            return [ln[len("SUBMIT:"):].rstrip("\n") for ln in f if ln.startswith("SUBMIT:")]

    def note(self):
        return unsent(mesh.wake_note("ORCHESTRATOR", "cl", mesh.load_roster()["cl"]))

    def test_control_typed_keys_in_normal_mode_leave_the_issue_38_fragment(self):
        # the fixture must reproduce the live failure, or the tests below prove nothing
        self.start("normal")
        self.tm("send-keys", "-t", self.pane, "-l", self.note())
        self.assertTrue(_wait(lambda: self.row().startswith("❯ sage from ORCHESTRATOR:")), self.row())

    def test_normal_mode_wake_arrives_whole_and_is_submitted(self):
        # issue #38's failure case: vim set in Claude's settings.json (not ~/.claude.json), box idle in NORMAL mode
        for vim_config in (False, True):
            with self.subTest(vim_config=vim_config):
                self.start("normal", vim_config=vim_config)
                res = mesh.deliver("ORCHESTRATOR", "cl", "body")
                print("LABEL vim_config=%s -> %s | box %r | submitted %r"
                      % (vim_config, res, self.row(), self.submitted()))
                self.assertTrue(_wait(lambda: self.submitted() == [self.note()]), (res, self.submitted()))
                self.assertEqual(self.submitted(), [self.note()])
                self.assertEqual(self.row().rstrip(), "❯", "a fragment was left in the box")
                self.assertIn("ok", res)
                self.tearDown()

    def test_insert_mode_wake_is_submitted(self):
        self.start("insert", vim_config=True)
        res = mesh.deliver("ORCHESTRATOR", "cl", "body")
        self.assertTrue(_wait(lambda: self.submitted() == [self.note()]), (res, self.submitted()))

    def test_park_compact_in_normal_mode(self):
        # fleet park's `type <pane> /compact claude`: the classpass `ct` fragment was `/compact` eaten up to the `a`
        self.start("normal", vim_config=True)
        p = subprocess.run([sys.executable, MESH, "type", self.pane, "/compact", "claude"], stdout=subprocess.PIPE,
                           universal_newlines=True, env=os.environ)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertTrue(_wait(lambda: self.submitted() == ["/compact"]), self.submitted())

    def test_a_tui_that_keeps_eating_keys_is_left_empty(self):
        # never leave a fragment: bounded retries, then the box is cleared; the inbox still holds the message
        self.start("insert", eat=11, vim_config=True)
        # each of the 3 tries waits ECHO_WAIT for the box to read the whole note, which an eating TUI never shows: a
        # 1 s window (the default is 2 s) still leaves the fragment ample time to draw, so the try fails the same way
        with mock.patch.dict(os.environ, {"FLEET_WAKE_ECHO_WAIT": "1"}):
            res = mesh.deliver("ORCHESTRATOR", "cl", "the body")
        print("LABEL eat=11 -> %s | box %r" % (res, self.row()))
        self.assertIn("FAILED", res)
        self.assertIn("input cleared", res)
        self.assertEqual(self.submitted(), [])
        self.assertEqual(self.row().rstrip(), "❯", "a fragment was left in the box")
        self.assertEqual([m["text"] for m in mesh.read_inbox("cl")], ["the body"])

    def test_human_text_in_a_normal_mode_box_is_never_cleared(self):
        self.start("insert", vim_config=True)
        self.tm("send-keys", "-t", self.pane, "-l", "good morni")
        self.tm("send-keys", "-t", self.pane, "Escape")
        self.assertTrue(_wait(lambda: "-- INSERT --" not in self.tm("capture-pane", "-p", "-t", self.pane)))
        res = mesh.deliver("ORCHESTRATOR", "cl", "x")
        self.assertIn("deferred", res)
        self.assertEqual(self.row().rstrip(), "❯ good morni")
        self.assertEqual(self.submitted(), [])

    # ---- issue #150: a paste drawn after the read-back window; never a second paste, never unsent text left behind
    def box_empty(self):
        return self.row().rstrip() == "❯"

    def waker_log(self):
        try:
            with open(os.path.join(self.state, "log", "wake-later.log")) as f:
                return f.read()
        except OSError:
            return ""

    def test_late_drawn_paste_in_insert_mode_is_submitted_once(self):
        self.start("insert", vim_config=True, paste_delay=3, spawn="1")
        res = mesh.deliver("ORCHESTRATOR", "cl", "body")
        done = _wait(lambda: self.submitted() == [self.note()] and self.box_empty(), timeout=20)
        print("LABEL late paste -> %s | box %r | submitted %r" % (res, self.row(), self.submitted()))
        self.assertTrue(done, (res, self.row(), self.submitted()))
        # the waker exits settled: no second pointer shows up later
        self.assertTrue(_wait(lambda: "nothing left to wake for" in self.waker_log() or "woke" in self.waker_log()
                              or "typed wake landed" in self.waker_log(), timeout=10), self.waker_log())
        self.assertEqual(self.submitted(), [self.note()])
        self.assertTrue(self.box_empty(), self.row())

    def test_zero_unread_at_fire_time_types_nothing(self):
        self.start("insert", vim_config=True)
        ok, why = mesh.type_wake(self.pane, self.note(), "claude", still=lambda: False)
        print("LABEL zero unread -> %r %r | box %r" % (ok, why, self.row()))
        self.assertTrue(ok)
        self.assertTrue(why.startswith("skipped"), why)
        self.assertTrue(self.box_empty(), self.row())
        self.assertEqual(self.submitted(), [])
        # a pointer already sitting in the box for a lane with 0 unread is cleared, never submitted
        self.tm("send-keys", "-t", self.pane, "-l", self.note())
        self.assertTrue(_wait(lambda: "[fleet]" in self.row()), "control: the leftover pointer never showed")
        ok, why = mesh.type_wake(self.pane, self.note(), "claude", still=lambda: False)
        self.assertTrue(ok and why.startswith("skipped"), why)
        self.assertTrue(_wait(self.box_empty), self.row())
        self.assertEqual(self.submitted(), [])

    def test_lane_that_read_its_inbox_is_left_with_an_empty_box(self):
        # the paste draws after the lane already read its inbox: the waker clears it instead of leaving it unsent
        self.start("insert", vim_config=True, paste_delay=3, spawn="1")
        mesh.deliver("ORCHESTRATOR", "cl", "body")
        self.assertEqual([m["text"] for m in mesh.read_inbox("cl")], ["body"])
        self.assertTrue(_wait(lambda: "settle cl:" in self.waker_log(), timeout=15), self.waker_log())
        self.assertTrue(_wait(self.box_empty, timeout=5), self.row())
        print("LABEL read before draw -> box %r | submitted %r | %s" % (self.row(), self.submitted(),
                                                                       self.waker_log().strip()[-200:]))
        self.assertEqual(self.submitted(), [])

    def test_rapid_messages_get_one_pointer_submitted(self):
        # the paste draws 5s late, so all six lines are in the inbox before the one pointer can be submitted, even on
        # a loaded box (a line that arrives after a submitted pointer rightly gets a pointer of its own)
        self.start("insert", vim_config=True, paste_delay=5, spawn="1")
        outs = [mesh.deliver(frm, "cl", "m%d" % i) for i, frm in enumerate(["ORCHESTRATOR", "WATCH"] * 3)]
        done = _wait(lambda: len(self.submitted()) >= 1 and self.box_empty(), timeout=20)
        _wait(lambda: "wake-later cl:" in self.waker_log(), timeout=10)
        print("LABEL rapid -> %r | box %r | submitted %r" % (outs, self.row(), self.submitted()))
        self.assertTrue(done, (self.row(), self.submitted()))
        self.assertEqual(len(self.submitted()), 1, self.submitted())
        self.assertTrue(mesh._POINTER.match(mesh._squash(self.submitted()[0])), self.submitted())
        self.assertTrue(self.box_empty(), self.row())
        self.assertEqual(len(mesh.read_inbox("cl")), 6, "every message stays in the inbox")

    def test_late_paste_never_reaches_a_no_type_desk(self):
        self.start("insert", vim_config=True, paste_delay=3, spawn="1", role="decide")
        outs = [mesh.deliver("ORCHESTRATOR", "cl", "m%d" % i) for i in range(3)]
        self.assertTrue(all("not typed" in o for o in outs), outs)
        self.assertTrue(_wait(lambda: self.opt_unread(), timeout=5), "control: no tmux notice")
        self.assertEqual(self.submitted(), [])
        self.assertTrue(self.box_empty(), self.row())

    def opt_unread(self):
        p = subprocess.run(["tmux", "-L", self.sock, "show-options", "-p", "-v", "-t", self.pane, "@fleet_unread"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
        return p.stdout.strip()


class PointerShapeTest(unittest.TestCase):
    """issue #150: two pointers glued together must never read as one (the old lazy regex did), and a box holding
    only copies of our pointer is ours to clear."""

    def test_glued_pointers_never_read_as_one(self):
        one = mesh._squash("[fleet] message from ORCHESTRATOR: run peer_inbox to read it")
        self.assertTrue(mesh._POINTER.match(one))
        self.assertFalse(mesh._POINTER.match(one + one), "two glued pointers matched as one pointer")
        self.assertTrue(mesh._POINTERS.match(one + one))
        self.assertTrue(mesh._ours(one + one, one))
        self.assertFalse(mesh._ours(one + "goodmorni", one))


if __name__ == "__main__":
    unittest.main()
