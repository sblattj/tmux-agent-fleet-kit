#!/usr/bin/env python3
"""Issue #877: with account_dialog = copy, the watcher's no-dialog branch (adopt a Copy someone already pressed) took a
headless `claude -p` child of the lane for the lane itself, moved the roster to the child's id (no transcript), and then
asked AUTH again and again although no dialog was on screen.

  1. the pane's own Claude is the one with no Claude above it in the pane's tree, never a child it started;
  2. a session with no transcript yet is never adopted with no dialog up; a roster id with no transcript while the
     pane's own Claude runs one that has one is moved back (the row heals);
  3. a refusal in that branch, with no dialog and no stopped turn, is no AUTH ask, round after round;
  4. a lane's ordinary output that quotes the dialog's title is not the dialog (ROUTE's case).
No tmux, no network, no real home: FLEET_STATE and the Claude home are temp dirs; the process tree is real sleeps."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

T = tempfile.TemporaryDirectory()
os.environ["FLEET_STATE"] = T.name
os.environ["FLEET_ROLES_FILE"] = os.path.join(T.name, "roles.toml")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_account_dialog as ad  # noqa: E402
import fleet_mesh as mesh  # noqa: E402

NOT_VAULTED = "the session was started under an account that is not in the macsub vault"
NO_OWNER = "the session's transcript does not say which account started it"


class PaneClaude(unittest.TestCase):
    """A shell stands in for the lane's Claude and a sleep under it for a `claude -p` it started."""

    def tree(self, child_entry):
        home = tempfile.mkdtemp(dir=T.name)
        os.makedirs(os.path.join(home, "sessions"))
        sh = subprocess.Popen(["sh", "-c", "sleep 30 & echo $!; wait"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, universal_newlines=True)
        self.addCleanup(lambda: (sh.kill(), sh.wait(), sh.stdout.close()))
        kid = int(sh.stdout.readline().strip())
        self.addCleanup(lambda: subprocess.run(["kill", str(kid)], stderr=subprocess.DEVNULL))

        def write(pid, row):
            with open(os.path.join(home, "sessions", "%d.json" % pid), "w") as f:
                json.dump(dict(row, pid=pid), f)
        write(sh.pid, {"sessionId": "lane-sid", "updatedAt": 100, "entrypoint": "cli"})
        write(kid, dict({"sessionId": "child-sid", "updatedAt": 200}, **child_entry))
        return home, sh.pid

    def found(self, home):
        with mock.patch.dict(os.environ, {"FLEET_CLAUDE_HOME": home}), \
                mock.patch.object(ad.mesh, "_tmux_out", return_value=str(os.getpid())):
            return ad._pane_claude_session({}, "%7")

    def test_a_headless_child_with_a_newer_session_file_is_not_the_lane(self):
        home, lane = self.tree({"entrypoint": "sdk-cli"})
        self.assertEqual(self.found(home), (lane, "lane-sid"))

    def test_any_claude_under_the_lanes_claude_is_skipped_whatever_its_entrypoint(self):
        home, lane = self.tree({})
        self.assertEqual(self.found(home), (lane, "lane-sid"))


class NoDialogAdopt(unittest.TestCase):
    """handle() on a lane in copy mode with no dialog on screen and no stopped turn."""

    def run_handle(self, roster_sid, pane_sid, has_transcript, refusals=None):
        e = {"session_id": roster_sid, "pane": "%7", "pid": 11}
        adopted = []

        def refusal(sid):
            if refusals and sid in refusals:
                return refusals[sid]
            return None if has_transcript(sid) else NO_OWNER
        with mock.patch.object(ad, "entry_of", return_value=(e, roster_sid, "%7")), \
                mock.patch.object(ad, "_shows", return_value=False), \
                mock.patch.object(ad, "_pane_there", return_value=True), \
                mock.patch.object(ad, "_refused_turn", return_value=None), \
                mock.patch.object(ad, "_pane_claude_session", return_value=(22, pane_sid)), \
                mock.patch.object(ad, "refusal", side_effect=refusal), \
                mock.patch.object(ad, "gmail_pair", return_value=True), \
                mock.patch.object(ad.mesh, "_claude_transcript", side_effect=has_transcript), \
                mock.patch.object(ad.mesh, "lane_parking", return_value=False), \
                mock.patch.object(ad.mesh, "log"), \
                mock.patch.object(ad, "_hand_over") as hand, \
                mock.patch.object(ad, "_adopt_copied_session",
                                  side_effect=lambda *a: adopted.append(a) or True):
            res = ad.handle("lane-a", "copy")
        return res, adopted, hand.call_count

    def test_a_session_with_no_transcript_is_never_adopted(self):
        res, adopted, asks = self.run_handle("lane-sid", "child-sid", lambda s: s == "lane-sid")
        self.assertEqual((res, adopted, asks), ("none", [], 0))

    def test_a_roster_id_with_no_transcript_heals_to_the_panes_own_session(self):
        res, adopted, asks = self.run_handle("child-sid", "lane-sid", lambda s: s == "lane-sid")
        self.assertEqual(asks, 0)
        self.assertEqual([a[4] for a in adopted], ["lane-sid"], res)
        self.assertTrue(res.startswith("copied"), res)

    def test_the_heal_rewrites_every_field_the_wrong_adopt_wrote(self):
        """The real _adopt_copied_session: session_id, pid, resume and launch.json all go back to the pane's own one."""
        st = tempfile.mkdtemp(dir=T.name)
        for d in ("launch", "inbox", "goal-wait"):
            os.makedirs(os.path.join(st, d))
        row = {"name": "lane-a", "cli": "claude", "status": "live", "pane": "%7", "pid": 11, "session_id": "child-sid",
               "laneId": "l-1", "resume": "/bin/claude --resume child-sid -n lane-a"}
        with open(os.path.join(st, "roster.json"), "w") as f:
            json.dump({"lane-a": row}, f)
        with open(os.path.join(st, "launch", "lane-a.launch.json"), "w") as f:
            json.dump({"name": "lane-a", "sessionId": "child-sid"}, f)
        has = lambda s: s == "lane-sid"  # noqa: E731
        with mock.patch.dict(os.environ, {"FLEET_STATE": st}), \
                mock.patch.object(ad, "entry_of", return_value=(row, "child-sid", "%7")), \
                mock.patch.object(ad, "_shows", return_value=False), \
                mock.patch.object(ad, "_pane_there", return_value=True), \
                mock.patch.object(ad, "_refused_turn", return_value=None), \
                mock.patch.object(ad, "_pane_claude_session", return_value=(22, "lane-sid")), \
                mock.patch.object(ad, "refusal", side_effect=lambda s: None if has(s) else NO_OWNER), \
                mock.patch.object(ad, "gmail_pair", return_value=True), \
                mock.patch.object(ad.mesh, "_claude_transcript", side_effect=has), \
                mock.patch.object(ad.mesh, "lane_parking", return_value=False), \
                mock.patch.object(ad.mesh, "log"), \
                mock.patch.object(ad, "_hand_over") as hand:
            res = ad.handle("lane-a", "copy")
        self.assertEqual(res, "copied (child-sid -> lane-sid)")
        hand.assert_not_called()
        with open(os.path.join(st, "roster.json")) as f:
            got = json.load(f)["lane-a"]
        self.assertEqual((got["session_id"], got["pid"], got["resume"]),
                         ("lane-sid", 22, "/bin/claude --resume lane-sid -n lane-a"))
        with open(os.path.join(st, "launch", "lane-a.launch.json")) as f:
            self.assertEqual(json.load(f)["sessionId"], "lane-sid")


class NoDialogRefusal(unittest.TestCase):
    """Cause 1 on its own: a fork that has a transcript but an account outside the vault, no dialog, no stopped turn.
    The watcher must not ask AUTH, on any round (it used to ask, forget, and ask again)."""

    def test_rounds_with_no_dialog_never_ask_auth(self):
        e = {"session_id": "lane-sid", "pane": "%7", "pid": 11}
        with mock.patch.object(ad, "entry_of", return_value=(e, "lane-sid", "%7")), \
                mock.patch.object(ad, "mode", return_value="copy"), \
                mock.patch.object(ad, "_shows", return_value=False), \
                mock.patch.object(ad, "_look", return_value=(None, None)), \
                mock.patch.object(ad.stopped, "stop", return_value=None), \
                mock.patch.object(ad, "_pane_there", return_value=True), \
                mock.patch.object(ad, "_refused_turn", return_value=None), \
                mock.patch.object(ad, "_pane_claude_session", return_value=(22, "fork-sid")), \
                mock.patch.object(ad, "refusal", side_effect=lambda s: NOT_VAULTED if s == "fork-sid" else None), \
                mock.patch.object(ad, "gmail_pair", return_value=False), \
                mock.patch.object(ad.mesh, "_claude_transcript", return_value="/x.jsonl"), \
                mock.patch.object(ad.mesh, "lane_parking", return_value=False), \
                mock.patch.object(ad.mesh, "log") as log, \
                mock.patch.object(ad, "_hand_over") as hand, \
                mock.patch.object(ad, "_adopt_copied_session") as adopt:
            got = [ad._watch_lane("lane-a") for _ in range(5)]
        self.assertEqual(hand.call_count, 0, got)
        adopt.assert_not_called()
        said = [c.args[0] for c in log.call_args_list if NOT_VAULTED in c.args[0]]
        self.assertEqual(len(said), 1, "the refusal is logged once per case, not every round: %s" % said)


class QuotedTitle(unittest.TestCase):
    def test_lane_output_quoting_the_title_is_not_the_dialog(self):
        rule = "─" * 40
        screen = ("● Read 1 file\n"
                  "  - `account dialog` (Claude's \"This session belongs to another account\", #353) and `fleet tick`'s\n"
                  "    `WARN account <lane>` go to AUTH with the `fleet auth ask` the line names\n"
                  "  ⎿  This session belongs to another account\n\n%s\n❯ \n%s\n" % (rule, rule))
        self.assertIsNone(mesh.account_dialog_parse(screen))
        self.assertFalse(mesh.account_dialog(screen))


if __name__ == "__main__":
    unittest.main(verbosity=2)
