"""Issue #785: a Kiro goal loop that used all its iterations pauses and draws a menu under the prompt
('Workflow "goal" paused: Loop "goal-loop" used all 5 iterations', "Run 1 more iteration", "Mark loop complete and
continue", "esc to leave it paused"). The typed wake read it as "more input lines below the prompt" and deferred, the
detached waker gave up after FLEET_WAKE_DEFER_MAX with a tmux notice, and nothing told ROUTE: a lane sat on its inbox
for over half an hour. Now the wake closes that menu with one Esc (never Enter, never an option key), a wake deferred
for FLEET_WAKE_DEFER_WARN_MIN minutes is a `WARN wake:` line in fleet tick and one WAKE-DEFERRED line to ROUTE, and
the Kiro goal text sends a lane to fleet-goal wait once only someone else's answer is left.

The paused-menu screens are RECONSTRUCTED from the report's words in the layout of a real Kiro 3.x menu
(test/fixtures/wake_screens.json kiro_compact_menu); no live capture of this menu exists yet. Their acceptance check
is that the unpatched input_state gives exactly the reported reason."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_panes import LIST_PANES, SPLIT_JOINED  # noqa: E402
import test_goal_rearm  # noqa: E402
import test_mesh  # noqa: E402
from test_mesh import keys, mesh  # noqa: E402


class MeshBase(test_mesh.MeshBase):
    """test_mesh's harness without its own tests (they assume its idle fake tmux)."""


for _n in dir(test_mesh.MeshBase):
    if _n.startswith("test_"):
        setattr(MeshBase, _n, None)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REASON = "more input lines below the prompt"

with open(os.path.join(ROOT, "test", "fixtures", "wake_screens.json")) as _f:
    SCREENS = json.load(_f)


def menu_rows(n=5):
    """The paused menu, cursor row first (an empty `›` prompt) at row 0: the fake tmux below reports the cursor
    there."""
    g = "\x1b[38;2;128;128;128m"
    return "\n".join([
        "\x1b[39m› ",
        '\x1b[1mWorkflow "goal" paused: Loop "goal-loop" used all %d iterations\x1b[0m' % n,
        "",
        "\x1b[38;2;193;154;255m❯ Run 1 more iteration\x1b[39m",
        "  Mark loop complete and continue",
        "\x1b[38;2;38;38;38m" + "─" * 80,
        "\x1b[39m esc " + g + "to leave it paused · \x1b[39m↵ " + g + "to select\x1b[39m",
        ""])


# a fake tmux whose pane shows the paused menu ($0.menu) until an Escape closes it; $0.sticky keeps it up through
# an Escape. Then it behaves like test_mesh's FAKE_TMUX: an idle `❯ ` prompt, typed text drawn, Enter clears it.
PAUSED_TMUX = r"""#!/bin/sh@SPLIT_JOINED@for a in "$@"; do printf '%s\n' "$a"; done >> "$0.argv"
printf -- '--END--\n' >> "$0.argv"
up=0; if [ -f "$0.menu" ] && [ ! -f "$0.escaped" ]; then up=1; fi
case "$3" in
  capture-pane)
    if [ -f "$0.typed" ]; then cat "$0.typed"; elif [ "$up" = 1 ]; then cat "$0.menu";
    elif [ -f "$0.screen" ]; then cat "$0.screen"; else printf '\342\235\257 \n'; fi ;;
  display-message)
    case "$*" in
      *pane_pid*) if [ -f "$0.panepid" ]; then cat "$0.panepid"; fi ;;
      *) if [ "$4" = "-p" ]; then printf '2\t0\t0\n'; fi ;;
    esac ;;
  send-keys)
    if [ "$6" = "Escape" ]; then [ -f "$0.sticky" ] || : > "$0.escaped";
    elif [ "$6" = "-l" ]; then lit=$7; [ "$lit" = "--" ] && lit=$8; printf '\342\235\257 %s\n' "$lit" > "$0.typed";
    elif [ "$6" = "Enter" ]; then rm -f "$0.typed"; fi ;;
  set-buffer) printf '%s' "$7" > "$0.buf" ;;
  paste-buffer) { printf '\342\235\257 '; cat "$0.buf"; printf '\n'; } > "$0.typed"; rm -f "$0.buf" ;;
  list-panes)@LIST_PANES@
esac
""".replace("@LIST_PANES@", LIST_PANES).replace("@SPLIT_JOINED@", SPLIT_JOINED)


class PausedMenuScreen(unittest.TestCase):
    """The detector on the reconstructed screens, and the screens that must never read as the menu."""

    def test_fixture_gives_the_reported_reason(self):
        for key in ("kiro_goal_paused_menu", "kiro_goal_paused_menu_on_option"):
            v = SCREENS[key]
            st = mesh.input_state(v["screen"], v["cx"], v["cy"])
            print("RESULT %s input_state: %r" % (key, st))
            self.assertEqual(st, ("busy", REASON), key)

    def test_the_menu_is_recognised_in_both_layouts_and_any_count(self):
        for key in ("kiro_goal_paused_menu", "kiro_goal_paused_menu_on_option"):
            v = SCREENS[key]
            self.assertTrue(mesh.goal_paused_menu(v["screen"], v["cy"]), key)
        for n in (1, 5, 20):
            self.assertTrue(mesh.goal_paused_menu(menu_rows(n), 0), n)
        print("RESULT goal_paused_menu: both layouts, counts 1 5 20")

    def test_controls_never_read_as_the_menu(self):
        quoted = "\n".join(menu_rows().split("\n")[1:]) + "\n\x1b[39m› "  # the menu quoted above the prompt
        draft = "\x1b[39m› first line of a draft\nsecond line\nMark loop complete and continue\n"
        partial = "\n".join(ln for ln in menu_rows().split("\n") if "to leave it paused" not in ln)
        cases = {"quoted above an empty prompt": (quoted, quoted.count("\n")),
                 "a human draft naming an option": (draft, 0),
                 "no esc hint": (partial, 0),
                 "kiro empty prompt": (SCREENS["kiro_empty"]["screen"], SCREENS["kiro_empty"]["cy"]),
                 "kiro compact menu": (SCREENS["kiro_compact_menu"]["screen"], SCREENS["kiro_compact_menu"]["cy"])}
        for what, (scr, cy) in cases.items():
            self.assertFalse(mesh.goal_paused_menu(scr, cy), what)
        print("RESULT goal_paused_menu controls: %s" % ", ".join(cases))


class PausedMenuWake(MeshBase):
    def setUp(self):
        super().setUp()
        with open(self.tmux, "w") as f:
            f.write(PAUSED_TMUX)
        with open(self.tmux + ".menu", "w") as f:
            f.write(menu_rows())

    def sent(self):
        return keys(self.tmux) if os.path.exists(self.tmux + ".argv") else []

    def test_the_wake_closes_the_menu_with_one_esc_then_types(self):
        res = mesh.deliver("alpha", "ki", "your sign-in is fixed")
        got = self.sent()
        print("RESULT kiro paused menu wake: %s" % res)
        print("RESULT keys: %r" % [k[5:] for k in got])
        self.assertNotIn("deferred", res)
        self.assertEqual(got[0][5:], ["Escape"], "the first key is one Escape")
        self.assertEqual(sum(1 for k in got if "Escape" in k), 1, "exactly one Escape")
        self.assertEqual(got[1][5], "-l", "then the pointer")
        self.assertEqual(got[2][5:], ["Enter"], "Enter only after the menu closed and the pointer drew")
        self.assertEqual(len(got), 3)

    def test_a_menu_that_stays_up_gets_one_esc_then_defers(self):
        open(self.tmux + ".sticky", "w").close()
        res = mesh.deliver("alpha", "ki", "one")
        self.assertIn("deferred", res)
        self.assertIn("paused goal menu", res)
        got = self.sent()
        self.assertEqual([k[5:] for k in got], [["Escape"]], "one Escape, no Enter, no option key")
        os.remove(self.tmux + ".argv")
        res = mesh.deliver("alpha", "ki", "two")  # a retry soon after: no second Escape
        self.assertIn("deferred", res)
        self.assertEqual(self.sent(), [], "no second Escape for the same menu")
        print("RESULT sticky menu: one Escape, then deferred: %s" % res)

    def test_controls_claude_lane_and_human_keys_get_no_esc(self):
        res = mesh.deliver("alpha", "cl", "hello")
        self.assertIn("deferred", res)
        self.assertEqual(self.sent(), [], "a claude lane is never sent Escape")
        orig = mesh.human_active
        mesh.human_active = lambda pane, quiet=None: True
        try:
            res = mesh.deliver("alpha", "ki", "hello")
        finally:
            mesh.human_active = orig
        self.assertIn("deferred", res)
        self.assertEqual(self.sent(), [], "keys from a human: no Escape")
        print("RESULT controls: claude lane and human keys, no Escape")


# A real capture (kiro-cli 3.10.2, 176x55, the last 13 rows; test/fixtures/wake_screens.json kiro_goal_paused_footer,
# the cwd and a decision id replaced): a loop paused at its limit can show NO menu, only the footer
# '⏸ goal paused 5/5' over an idle empty prompt, cursor at column 2 of row 11. This fake tmux draws that screen with
# the cursor there; typed text is drawn in the prompt row, Enter runs $0.onenter (if any) and clears it.
FOOTER_TMUX = r"""#!/bin/sh@SPLIT_JOINED@for a in "$@"; do printf '%s\n' "$a"; done >> "$0.argv"
printf -- '--END--\n' >> "$0.argv"
case "$3" in
  capture-pane)
    if [ -s "$0.typed" ]; then head -n 11 "$0.screen"; printf '\342\200\272 %s\n' "$(cat "$0.typed")"; tail -n +13 "$0.screen"
    else cat "$0.screen"; fi ;;
  display-message)
    case "$*" in
      *pane_pid*) if [ -f "$0.panepid" ]; then cat "$0.panepid"; fi ;;
      *) if [ "$4" = "-p" ]; then printf '2\t11\t0\n'; fi ;;
    esac ;;
  send-keys)
    if [ "$6" = "-l" ]; then lit=$7; [ "$lit" = "--" ] && lit=$8
      case "$lit" in *'\;') lit="${lit%??};" ;; esac
      printf '%s' "$lit" >> "$0.typed"
    elif [ "$6" = "Enter" ]; then [ -f "$0.onenter" ] && sh "$0.onenter"; rm -f "$0.typed"; fi ;;
  set-buffer) printf '%s' "$7" > "$0.buf" ;;
  paste-buffer) cat "$0.buf" >> "$0.typed"; rm -f "$0.buf" ;;
  list-panes)@LIST_PANES@
esac
""".replace("@LIST_PANES@", LIST_PANES).replace("@SPLIT_JOINED@", SPLIT_JOINED)
FOOTER = SCREENS["kiro_goal_paused_footer"]


def use_footer(tmux):
    with open(tmux, "w") as f:
        f.write(FOOTER_TMUX)
    with open(tmux + ".screen", "w") as f:
        f.write(FOOTER["screen"])


class PausedFooterScreen(unittest.TestCase):
    """The real capture: an idle, empty prompt under the paused-goal footer, never the menu."""

    def test_the_footer_is_an_empty_prompt_not_the_menu(self):
        st = mesh.input_state(FOOTER["screen"], FOOTER["cx"], FOOTER["cy"])
        print("RESULT kiro_goal_paused_footer input_state: %r" % (st,))
        self.assertEqual(st, ("empty", "empty prompt"))
        self.assertIn("goal paused 5/5", " ".join(mesh._plain(mesh.screen_cells(r)) for r in FOOTER["screen"].split("\n")))
        self.assertFalse(mesh.goal_paused_menu(FOOTER["screen"], FOOTER["cy"]))


class PausedFooterWake(MeshBase):
    def setUp(self):
        super().setUp()
        use_footer(self.tmux)

    def test_a_wake_types_straight_in_no_esc_no_deferral(self):
        res = mesh.deliver("alpha", "ki", "your answer is in")
        got = keys(self.tmux) if os.path.exists(self.tmux + ".argv") else []
        print("RESULT kiro paused footer wake: %s" % res)
        print("RESULT keys: %r" % [k[5:] for k in got])
        self.assertNotIn("deferred", res)
        self.assertFalse(any("Escape" in k for k in got), "no Escape for the footer")
        self.assertEqual(got[0][5], "-l", "the pointer first")
        self.assertEqual(got[-1][5:], ["Enter"])
        self.assertEqual(len(got), 2)


class DeferredWakeWarn(MeshBase):
    """Any CLI: a typed wake still deferred after FLEET_WAKE_DEFER_WARN_MIN minutes is a fleet tick WARN line and one
    WAKE-DEFERRED line to ROUTE; it ends once the lane reads its inbox."""

    def setUp(self):
        super().setUp()
        with open(self.tmux + ".screen", "w") as f:  # a two-line human draft: the pane stays busy
            f.write("❯ first line\nsecond line\n")

    def tick(self):
        p = subprocess.run([sys.executable, mesh.__file__, "unread-tick"], capture_output=True, text=True,
                           timeout=60, env=dict(os.environ))
        return [ln for ln in p.stdout.splitlines() if ln.startswith("WARN wake: ")]

    def route_lines(self):
        return [r for r in self.inbox_lines("ORCHESTRATOR") if "WAKE-DEFERRED" in r.get("text", "")]

    def test_warn_after_the_limit_then_quiet_once_read(self):
        res = mesh.deliver("alpha", "cl", "hello")
        self.assertIn("deferred", res)
        os.environ["FLEET_WAKE_DEFER_WARN_MIN"] = "5"
        self.assertEqual(self.tick(), [], "under the limit: no WARN")
        path = os.path.join(self.state, "wake", "cl.deferred")
        with open(path) as f:
            rec = json.load(f)
        self.assertRegex(rec["since"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", "ISO UTC, not an epoch")
        rec["since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 6 * 60))
        with open(path, "w") as f:
            json.dump(rec, f)
        warn = self.tick()
        print("RESULT tick: %r" % warn)
        self.assertEqual(len(warn), 1)
        self.assertIn("cl", warn[0])
        self.assertIn("typed text in the input", warn[0], "the deferral reason is named")
        self.assertEqual(len(self.route_lines()), 1, "ROUTE told once")
        self.assertEqual(len(self.tick()), 1)
        self.assertEqual(len(self.route_lines()), 1, "not told again for the same deferral")
        mesh.read_inbox("cl")  # what peer_inbox does: the cursor moves past every line
        self.assertEqual(self.tick(), [], "read: no WARN")
        self.assertFalse(os.path.exists(path), "marker cleared once nothing is unread")
        print("RESULT read: WARN gone, marker cleared")

    def test_by_design_deferrals_are_not_warned(self):
        os.environ["FLEET_WAKE_DEFER_WARN_MIN"] = "0"
        self.roster["DECISIONS"]["role"] = "decide"
        self.roster["DECISIONS"]["pane"] = "%9"
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        mesh.deliver("alpha", "DECISIONS", "a call")
        self.assertFalse(os.path.exists(os.path.join(self.state, "wake", "DECISIONS.deferred")),
                         "a no-type desk is DECIDE-UNREAD's, not this WARN's")
        self.assertEqual(self.tick(), [])


FAKE_TMUX_NONE = "#!/bin/sh\nexit 1\n"


class KiroGoalText(unittest.TestCase):
    """The /goal line the launcher types for a Kiro lane. Kiro 3.10 strips a trailing `--max N` and honours it; a
    leading one stays in the prompt text and the loop runs its default 5 iterations, then pauses on the menu above."""

    def launch_line(self, extra_env=None):
        kit = os.environ.get("KIT_ROOT") or ROOT  # KIT_ROOT: run against another checkout (the red run on main)
        d = tempfile.mkdtemp(prefix="kgp-launch.")
        self.addCleanup(shutil.rmtree, d, True)
        fb = os.path.join(d, "bin")
        os.makedirs(fb)
        with open(os.path.join(fb, "tmux"), "w") as f:  # never the real tmux: a dry run must not need one
            f.write(FAKE_TMUX_NONE)
        os.chmod(os.path.join(fb, "tmux"), 0o755)
        with open(os.path.join(d, "good.txt"), "w") as f:
            f.write("/goal Work from goal.json; the file wins over memory, then stop after 5 turns.\n")
        env = {"PATH": fb + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "HOME": d,
               "FLEET_STATE": os.path.join(d, "state"), "FLEET_CONFIG_DIR": os.path.join(d, "cfg"),
               "KIRO_HOME": os.path.join(d, "kh"), "FLEET_KIRO_BIN": os.path.join(ROOT, "test", "stubs", "kiro"),
               "TMUX_TMPDIR": d, "LANG": "C.UTF-8"}
        env.update(extra_env or {})
        p = subprocess.run([os.path.join(kit, "bin", "fleet"), "launch", "--dry-run", "--cli", "kiro", "--dir", d,
                            "kgpdry", "goal", os.path.join(d, "good.txt")],
                           env=env, capture_output=True, text=True, timeout=60)
        lines = [ln for ln in (p.stdout + p.stderr).splitlines() if ln.startswith("/goal ")]
        self.assertEqual(len(lines), 1, "one typed /goal line; output:\n%s" % (p.stdout + p.stderr)[-1500:])
        return lines[0]

    def test_max_comes_last_in_the_typed_goal_line(self):
        line = self.launch_line()
        print("RESULT typed: ...%s" % line[-60:])
        self.assertTrue(line.startswith("/goal Work from goal.json;"), line[:60])
        self.assertTrue(line.endswith(" --max 20"), line[-60:])
        self.assertEqual(line.count("--max"), 1)

    def test_fleet_kiro_goal_max_sets_the_trailing_max(self):
        line = self.launch_line({"FLEET_KIRO_GOAL_MAX": "7"})
        self.assertTrue(line.endswith(" --max 7"), line[-60:])

    def test_the_kiro_goal_text_ends_the_loop_on_goal_wait(self):
        line = self.launch_line()
        for want in ("fleet-goal wait", "someone else", "send_message", "severity error", "GOAL WAIT",
                     "never call goal(complete) for a wait"):
            self.assertIn(want, line)
        self.assertIn(mesh.KIRO_GOAL_ACTOR, line, "the re-arm types the same actor text the launch does")


class KiroRearm(test_goal_rearm.RearmBase):
    """After a Kiro lane's loop ended on GOAL WAIT, the answer re-arms it: the kit types its /goal back (condition,
    actor text, --max last) into the idle prompt and confirms a new goal run_start row in the main session."""

    WF = "wf_0123456789abcdef"

    def setUp(self):
        super().setUp()
        self.kh = os.path.join(self.tmp, "kh")
        self.sess = os.path.join(self.kh, "sessions", "cwdhash", "sess_kr-1")
        os.makedirs(self.sess)
        self.msgs = os.path.join(self.sess, "messages.jsonl")
        self.roster["lane"] = {"name": "lane", "cli": "kiro", "mode": "goal", "pane": "%3", "session_id": "sess_kr-1",
                               "status": "live", "kiroHome": self.kh}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        # Enter appends the run_start row Kiro writes for a /goal typed at its prompt
        with open(self.tmux + ".onenter", "w") as f:
            f.write("printf '%%s\\n' %s >> %s\n" % (shlex.quote(json.dumps(self.row("_kiro/workflow/run_start",
                                                                                  wid="wf_new", workflowName="goal",
                                                                                  inputs={"prompt": "x"}))),
                                                   shlex.quote(self.msgs)))

    def row(self, method, wid=None, **kw):
        d = dict(method=method, workflowId=wid or self.WF, **kw)
        return {"timestamp": "2026-12-14T22:40:00.000Z", "payload": {"type": "user", "source": "steer",
                                                                    "content": json.dumps(d)}}

    def rows(self, *rows):
        with open(self.msgs, "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_maybe_rearm_takes_a_tmux_kiro_lane_not_an_acp_one(self):
        self.wait()
        self.assertEqual(mesh.maybe_rearm("DECIDE", "lane", "Q7", self.roster["lane"]), "would re-arm (from DECIDE)")
        self.assertIsNone(mesh.maybe_rearm("DECIDE", "lane", "Q7", dict(self.roster["lane"], transport="acp")))

    def test_a_loop_ended_on_goal_wait_is_typed_back_with_max_last(self):
        marker = self.wait()
        self.rows(self.row("_kiro/workflow/run_start", workflowName="goal",
                           inputs={"prompt": "Work ... or stop after 7 turns.", "max_iterations": "20"}),
                  self.row("_kiro/workflow/run_complete", status="failed"))
        out = mesh.goal_rearm("lane")
        print("RESULT %s" % out)
        self.assertEqual(out, "re-armed: Kiro goal run started in lane")
        typed = [c[-1] for c in test_goal_rearm.keys(self.tmux) if "-l" in c]
        typed = "".join(t[:-2] + ";" if t.endswith("\\;") else t for t in typed)
        want = subprocess.run([test_goal_rearm.GOAL, "condition", self.goal, "--report-to", "ROUTE", "--turns", "7"],
                              stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()
        self.assertEqual(typed, mesh.kiro_goal_line(" ".join(want.split())))
        self.assertTrue(typed.startswith("/goal ") and typed.endswith(" --max 20"), typed[-40:])
        self.assertEqual(typed.count(mesh.KIRO_GOAL_ACTOR), 1)
        self.assertEqual(typed.count("--max"), 1)
        self.assertEqual(test_goal_rearm.keys(self.tmux)[-1][-1], "Enter")
        self.assertFalse(os.path.exists(marker), "marker removed once the new run started")

    def test_no_new_run_alerts_and_keeps_the_marker(self):
        marker = self.wait()
        os.remove(self.tmux + ".onenter")
        out = mesh.goal_rearm("lane")
        self.assertEqual(out, "failed: no Kiro goal run")
        self.assertTrue(os.path.exists(marker))
        self.assertTrue(any("GOAL-REARM FAILED lane" in m["text"] for m in self.inbox("ROUTE")))

    def test_a_loop_that_keeps_running_is_not_typed_into(self):
        marker = self.wait()
        os.environ["FLEET_GOAL_REARM_JUDGE_SETTLE"] = "0.2"
        self.rows(self.row("_kiro/workflow/run_start", workflowName="goal"),
                  self.row("_kiro/workflow/loop_iteration", nodeId="goal-loop"))
        out = mesh.goal_rearm("lane")
        self.assertEqual(out, "skipped: goal loop still running; marker dropped")
        self.assertEqual(test_goal_rearm.keys(self.tmux), [], "typed into a lane whose loop still runs")
        self.assertFalse(os.path.exists(marker))

    def test_text_in_the_box_is_never_typed_over(self):
        marker = self.wait()
        with open(self.tmux + ".typed", "w") as f:
            f.write("a human draft")
        out = mesh.goal_rearm("lane")
        self.assertEqual(out, "skipped: the input box holds text; marker kept")
        self.assertEqual([c for c in test_goal_rearm.keys(self.tmux) if "-l" in c], [])
        self.assertTrue(os.path.exists(marker))

    def test_a_loop_paused_under_the_real_footer_is_typed_back(self):
        """The real capture: the loop paused at its limit, only the footer shows. Re-arm reads the loop as paused (not
        running), types the /goal back with --max last into the empty prompt and confirms the new run."""
        marker = self.wait()
        use_footer(self.tmux)
        self.rows(self.row("_kiro/workflow/run_start", workflowName="goal",
                           inputs={"prompt": "Work ... or stop after 7 turns.", "max_iterations": "5"}),
                  self.row("_kiro/workflow/paused", pauseReason="Repeat 'goal-loop' reached maxIterations."))
        self.assertIsNone(mesh.kiro_goal_running(self.roster["lane"]), "a paused loop is not running")
        out = mesh.goal_rearm("lane")
        print("RESULT %s" % out)
        self.assertEqual(out, "re-armed: Kiro goal run started in lane")
        sent = test_goal_rearm.keys(self.tmux)
        self.assertFalse(any("Escape" in c for c in sent), "no Escape for the footer")
        typed = "".join(t[:-2] + ";" if t.endswith("\;") else t for t in (c[-1] for c in sent if "-l" in c))
        self.assertTrue(typed.startswith("/goal ") and typed.endswith(" --max 20"), typed[-40:])
        self.assertEqual(sent[-1][-1], "Enter")
        self.assertFalse(os.path.exists(marker))

    def test_a_paused_run_that_resumes_on_the_typed_goal_counts_as_re_armed(self):
        """Kiro 3.10.2's prompt under a paused goal says 'type to resume': if the typed /goal resumes the paused run
        (a loop_iteration after its paused row) instead of starting a new one, that is a re-arm too, not an alert."""
        marker = self.wait()
        use_footer(self.tmux)
        self.rows(self.row("_kiro/workflow/run_start", workflowName="goal", inputs={"prompt": "x"}),
                  self.row("_kiro/workflow/paused", pauseReason="Step requested user input via send_message."))
        with open(self.tmux + ".onenter", "w") as f:
            f.write("printf '%%s\\n' %s >> %s\n" % (shlex.quote(json.dumps(self.row(
                "_kiro/workflow/loop_iteration", nodeId="goal-loop"))), shlex.quote(self.msgs)))
        out = mesh.goal_rearm("lane")
        print("RESULT %s" % out)
        self.assertEqual(out, "re-armed: the paused Kiro goal run resumed in lane")
        self.assertFalse(os.path.exists(marker))

    def inbox(self, name):
        try:
            with open(os.path.join(self.state, "inbox", "%s.jsonl" % name)) as f:
                return [json.loads(ln) for ln in f if ln.strip()]
        except OSError:
            return []


if __name__ == "__main__":
    unittest.main()
