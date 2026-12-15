"""Issue #788 (follows #785): a Kiro lane's goal re-arm typed its /goal while the lane's wake turn still ran. Kiro
queued it (footer `◇ 1 message queued`, prompt row `Kiro is working · 38s · Type to steer · Ctrl+S to queue`, drawn
dim so input_state reads an empty prompt), and the re-arm sent ROUTE `GOAL-REARM FAILED <lane>: Enter was sent but no
new Kiro goal run started within 30s`. Once the turn ended Kiro ran the queued /goal and the goal workflow started.

Now the re-arm reports the /goal as queued while the pane shows a running turn, checks again when the turn ends (a
fresh confirm window), and still fails when no run starts after it. A run that starts and at once ends `failed` on the
lane's own GOAL WAIT (Kiro prints `Workflow failed "goal"`) is a re-arm, not a failure.

The working + queued screen (test/fixtures/wake_screens.json kiro_working_queued) is RECONSTRUCTED from the report's
two rows in the layout of the real kiro_goal_paused_footer capture; no live capture of it exists yet. Its acceptance
check is that the unpatched input_state reads it as an empty prompt, which is how the /goal got typed mid-turn.
kiro_working_2_queued is a real capture (`capture-pane -p -e`, 84x21 pane cropped from pane row 10, cursor x=2 row 9,
from the second false FAILED on v1.0.22): its footer is `◇ 2 messages queued · ctrl+x expand`, plural and with no
`goal paused` part, 9 rows above the cursor."""
import json
import os
import shlex
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_panes import LIST_PANES, SPLIT_JOINED  # noqa: E402
import test_goal_rearm  # noqa: E402
import test_kiro_goal_paused_menu as tkm  # noqa: E402
from test_mesh import mesh  # noqa: E402

SCREENS = tkm.SCREENS
WORKING = SCREENS["kiro_working_queued"]
REAL = SCREENS["kiro_working_2_queued"]
FOOTER = SCREENS["kiro_goal_paused_footer"]

# a Kiro pane: $0.screen is drawn (typed text on the prompt row 11). Enter runs $0.onenter, then, when $0.turnlen
# exists, starts a turn: the screen becomes $0.working, and after $0.turnlen more captures the turn ends, the screen
# goes back to $0.idle and $0.onturnend runs (Kiro runs the queued /goal then). No turnlen file: a turn that never ends.
WORKING_TMUX = r"""#!/bin/sh@SPLIT_JOINED@for a in "$@"; do printf '%s\n' "$a"; done >> "$0.argv"
printf -- '--END--\n' >> "$0.argv"
case "$3" in
  capture-pane)
    if [ -f "$0.turn" ]; then
      n=$(( $(cat "$0.turn") - 1 )); echo "$n" > "$0.turn"
      if [ "$n" -le 0 ]; then rm -f "$0.turn"; cp "$0.idle" "$0.screen"; [ -f "$0.onturnend" ] && sh "$0.onturnend"; fi
    fi
    if [ -s "$0.typed" ]; then head -n 11 "$0.screen"; printf '\342\200\272 %s\n' "$(cat "$0.typed")"; tail -n +13 "$0.screen"
    else cat "$0.screen"; fi ;;
  display-message)
    case "$*" in
      *pane_pid*) ;;
      *) if [ "$4" = "-p" ]; then printf '2\t11\t0\n'; fi ;;
    esac ;;
  send-keys)
    if [ "$6" = "-l" ]; then lit=$7; [ "$lit" = "--" ] && lit=$8
      case "$lit" in *'\;') lit="${lit%??};" ;; esac
      printf '%s' "$lit" >> "$0.typed"
    elif [ "$6" = "Enter" ]; then
      [ -f "$0.onenter" ] && sh "$0.onenter"; rm -f "$0.typed"
      if [ -f "$0.working" ]; then cp "$0.working" "$0.screen"; [ -f "$0.turnlen" ] && cp "$0.turnlen" "$0.turn"; fi
    fi ;;
  set-buffer) printf '%s' "$7" > "$0.buf" ;;
  paste-buffer) cat "$0.buf" >> "$0.typed"; rm -f "$0.buf" ;;
  list-panes)@LIST_PANES@
esac
""".replace("@LIST_PANES@", LIST_PANES).replace("@SPLIT_JOINED@", SPLIT_JOINED)


class WorkingQueuedScreen(unittest.TestCase):
    def test_the_working_row_reads_as_an_empty_prompt(self):
        """The hop that typed the /goal mid-turn: the dim `Kiro is working` row is placeholder text to input_state."""
        st = mesh.input_state(WORKING["screen"], WORKING["cx"], WORKING["cy"])
        print("RESULT kiro_working_queued input_state: %r" % (st,))
        self.assertEqual(st, ("empty", "empty prompt"))

    def test_the_real_capture_reads_empty_and_shows_the_turn(self):
        """The live pane behind the second false FAILED: an empty prompt to input_state, a running turn to the re-arm."""
        st = mesh.input_state(REAL["screen"], REAL["cx"], REAL["cy"])
        got = mesh.kiro_turn_running(REAL["screen"], REAL["cy"])
        print("RESULT kiro_working_2_queued: input_state %r, kiro_turn_running %r" % (st, got))
        self.assertEqual(st, ("empty", "empty prompt"))
        self.assertEqual(got, "Kiro is working; 2 messages queued")
        rows = REAL["screen"].split("\n")
        rows[9] = "›  \x1b[38;2;158;158;158mask a question or describe a task ↵\x1b[39m"
        self.assertEqual(mesh.kiro_turn_running("\n".join(rows), REAL["cy"]), "2 messages queued",
                         "the plural footer with no goal paused part counts alone")
        rows[1] = "  a reply line, not a rule"
        self.assertIsNone(mesh.kiro_turn_running("\n".join(rows), REAL["cy"]), "a footer needs the rule below it")

    def test_the_turn_is_seen_and_controls_are_not(self):
        got = mesh.kiro_turn_running(WORKING["screen"], WORKING["cy"])
        print("RESULT kiro_turn_running(kiro_working_queued): %r" % got)
        self.assertTrue(got and "Kiro is working" in got and "1 message queued" in got, got)
        for name in ("kiro_goal_paused_footer", "kiro_empty", "kiro_typed", "kiro_goal_paused_menu"):
            s = SCREENS[name]
            self.assertIsNone(mesh.kiro_turn_running(s["screen"], s["cy"]), name)

    def test_the_words_in_the_transcript_are_not_a_turn(self):
        """A reply quoting the footer and the working row above an idle prompt is not a running turn."""
        rows = FOOTER["screen"].split("\n")
        for i in (1, 3, 4):  # row 4 sits right above the footer, inside the rows the footer check reads
            rows[i] = "  The pane showed ◇ 1 message queued · ctrl+x expand · ctrl+g monitor and Kiro is working · 38s"
        self.assertIsNone(mesh.kiro_turn_running("\n".join(rows), FOOTER["cy"]))
        rows = WORKING["screen"].split("\n")
        rows[11] = "\x1b[39m›  \x1b[38;2;158;158;158mask a question or describe a task ↵\x1b[39m"
        self.assertEqual(mesh.kiro_turn_running("\n".join(rows), WORKING["cy"]), "1 message queued",
                         "the footer alone still counts")


class KiroQueuedRearm(tkm.KiroRearm):
    """The re-arm types the /goal into a pane whose turn is still running (Kiro queues it)."""

    def setUp(self):
        super().setUp()
        with open(self.tmux, "w") as f:
            f.write(WORKING_TMUX)
        for name, s in (("screen", WORKING), ("working", WORKING), ("idle", FOOTER)):
            with open("%s.%s" % (self.tmux, name), "w") as f:
                f.write(s["screen"])
        self.run_start = "printf '%%s\\n' %s >> %s\n" % (
            shlex.quote(json.dumps(self.row("_kiro/workflow/run_start", wid="wf_new", workflowName="goal",
                                            inputs={"prompt": "x"}))), shlex.quote(self.msgs))
        os.remove(self.tmux + ".onenter")  # Kiro starts no run on Enter: the /goal waits in its queue
        self.rows(self.row("_kiro/workflow/run_start", workflowName="goal", inputs={"prompt": "x"}),
                  self.row("_kiro/workflow/run_complete", status="failed"))

    def turn(self, captures, then_run=True):
        with open(self.tmux + ".turnlen", "w") as f:
            f.write("%d\n" % captures)
        if then_run:
            with open(self.tmux + ".onturnend", "w") as f:
                f.write(self.run_start)

    def test_a_queued_goal_is_not_failed_and_re_arms_when_the_turn_ends(self):
        """The report: the turn outlasts the confirm window (2 s here), then Kiro runs the queued /goal."""
        marker = self.wait()
        self.turn(12)  # captures; the confirm loop reads the screen every 0.5 s, so the turn ends past the 2 s window
        out = mesh.goal_rearm("lane")
        print("RESULT %s" % out)
        print("RESULT ROUTE inbox: %r" % [m["text"][:90] for m in self.inbox("ROUTE")])
        self.assertEqual(out, "re-armed: Kiro goal run started in lane")
        self.assertFalse(any("GOAL-REARM FAILED" in m["text"] for m in self.inbox("ROUTE")), "a false FAILED")
        self.assertFalse(os.path.exists(marker), "marker removed once the run started")
        self.assertIn("queued behind a running Kiro turn", self.mesh_log(), "reported queued")

    def test_the_turn_ends_and_no_run_starts_still_fails(self):
        marker = self.wait()
        self.turn(6, then_run=False)
        out = mesh.goal_rearm("lane")
        print("RESULT %s" % out)
        self.assertEqual(out, "failed: no Kiro goal run")
        alerts = [m["text"] for m in self.inbox("ROUTE") if "GOAL-REARM FAILED lane" in m["text"]]
        self.assertEqual(len(alerts), 1)
        self.assertIn("queued behind a running turn", alerts[0])
        self.assertTrue(os.path.exists(marker))

    def test_a_turn_that_outlasts_the_queued_bound_fails(self):
        marker = self.wait()
        os.environ["FLEET_GOAL_REARM_QUEUED"] = "3"
        try:
            out = mesh.goal_rearm("lane")  # no turnlen: the turn never ends
        finally:
            os.environ.pop("FLEET_GOAL_REARM_QUEUED", None)
        print("RESULT %s" % out)
        self.assertEqual(out, "failed: the /goal stayed queued")
        self.assertTrue(any("still queued behind a running turn" in m["text"] for m in self.inbox("ROUTE")))
        self.assertTrue(os.path.exists(marker))

    def test_the_by_hand_verb_skips_a_goal_still_queued(self):
        marker = self.wait()
        out = mesh.goal_rearm("lane", force=True, alert=False, queued_wait=0)
        print("RESULT %s" % out)
        self.assertEqual(out, "skipped: the /goal is queued behind a running Kiro turn; it runs when that turn ends")
        self.assertEqual(self.inbox("ROUTE"), [])
        self.assertTrue(os.path.exists(marker))

    def test_a_park_while_queued_keeps_the_marker(self):
        marker = self.wait()
        with open(self.tmux + ".onenter", "w") as f:  # the park starts once the /goal is in Kiro's queue
            f.write("mkdir -p %s\n" % shlex.quote(os.path.join(self.state, "parking")))
            f.write(": > %s\n" % shlex.quote(os.path.join(self.state, "parking", "lane")))
        orig = mesh.lane_parking
        mesh.lane_parking = lambda n: n == "lane" and os.path.exists(os.path.join(self.state, "parking", "lane"))
        try:
            out = mesh.goal_rearm("lane")
        finally:
            mesh.lane_parking = orig
        print("RESULT %s" % out)
        self.assertEqual(out, "skipped: lane is being parked while its /goal waited queued; marker kept")
        self.assertEqual(self.inbox("ROUTE"), [])
        self.assertTrue(os.path.exists(marker))

    def test_a_run_that_ends_at_once_on_its_own_goal_wait_is_re_armed(self):
        """Kiro prints a run ended by the lane's own GOAL WAIT as `Workflow failed "goal"`: a started run all the
        same, never a GOAL-REARM FAILED."""
        marker = self.wait()
        with open(self.tmux + ".onturnend", "w") as f:
            f.write(self.run_start)
            f.write("printf '%%s\\n' %s >> %s\n" % (shlex.quote(json.dumps(self.row(
                "_kiro/workflow/run_complete", wid="wf_new", status="failed"))), shlex.quote(self.msgs)))
        with open(self.tmux + ".turnlen", "w") as f:
            f.write("3\n")
        out = mesh.goal_rearm("lane")
        print("RESULT %s" % out)
        self.assertEqual(out, "re-armed: Kiro goal run started in lane")
        self.assertEqual(self.inbox("ROUTE"), [])
        self.assertFalse(os.path.exists(marker))


for _n in dir(tkm.KiroRearm):  # the #785 tests run in their own file
    if _n.startswith("test_"):
        setattr(KiroQueuedRearm, _n, None)


if __name__ == "__main__":
    unittest.main()
