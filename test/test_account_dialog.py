#!/usr/bin/env python3
"""Issue #374: read Claude's 'This session belongs to another account' dialog row by row: which screen it is, which
options it offers and where the cursor is. Strings from the Claude Code 2.1.337 bundle, addresses made up.
Pure text in, no tmux, no network, no real home."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_account_dialog as ad  # noqa: E402
import fleet_mesh as mesh  # noqa: E402

CUR = "❯"
RULE = " " + "▔" * 60
FOOT = "\n\n Enter to confirm · Esc to exit\n"
EXIT, LOGIN = "Exit Claude Code", "Change login"
COPY = "Copy to new@example.com and continue"
CONT = "Continue, and don't ask again for old@example.com → new@example.com"
SHARES = (" Continuing this conversation in a new account shares its history, including the files that\n"
          " Claude read, with that account.\n\n")


def main_screen(options=(EXIT, LOGIN, COPY, CONT), at=0, started="old@example.com", what="account"):
    rows = "\n".join(" %s %s" % (CUR if i == at else " ", o) for i, o in enumerate(options))
    return ("%s\n This session belongs to another %s\n\n Started as    %s\n Logged in as  new@example.com\n\n%s%s"
            % (RULE, what, started, rows, FOOT))


def confirm_screen(title, at="Go Back"):
    rows = "\n".join(" %s %s" % (CUR if o == at else " ", o) for o in ("Continue", "Go Back"))
    return "%s\n %s\n\n%s%s%s" % (RULE, title, SHARES, rows, FOOT)


class Parse(unittest.TestCase):
    def test_four_options_with_the_cursor_on_each(self):
        for i, want in enumerate(("exit", "login", "copy", "continue")):
            d = mesh.account_dialog_parse(main_screen(at=i))
            self.assertIsNotNone(d, want)
            self.assertEqual((d["kind"], d["options"], d["cursor"]),
                             ("main", ["exit", "login", "copy", "continue"], want))
            self.assertTrue(mesh.account_dialog(main_screen(at=i)), want)

    def test_three_options_never_offer_continue(self):
        d = mesh.account_dialog_parse(main_screen((EXIT, LOGIN, COPY), started="another account"))
        self.assertEqual((d["options"], d["cursor"]), (["exit", "login", "copy"], "exit"))

    def test_organization_title(self):
        self.assertEqual(mesh.account_dialog_parse(main_screen(what="organization"))["kind"], "main")

    def test_a_cut_off_dialog_is_seen_but_not_parsed(self):
        low = "\n".join(main_screen((EXIT, LOGIN, COPY, CONT), at=3).split("\n")[-6:])
        self.assertNotIn("belongs to another", low)
        self.assertIsNone(mesh.account_dialog_parse(low))
        self.assertTrue(mesh.account_dialog_part(low))
        self.assertTrue(mesh.account_dialog(low))
        self.assertFalse(mesh.account_dialog(low + "\n\n\u276f "), "a copy above an input box")
        self.assertFalse(mesh.account_dialog_part("  Continue\n  Go Back\n\u276f type here"))

    def test_a_wrapped_continue_row_is_one_option(self):
        wrapped = "Continue, and don't ask again for old@example.com →\n     new@example.com"
        d = mesh.account_dialog_parse(main_screen((EXIT, LOGIN, COPY, wrapped), at=3))
        self.assertEqual((d["options"], d["cursor"]), (["exit", "login", "copy", "continue"], "continue"))

    def test_the_two_confirms_are_told_apart_by_title(self):
        for title, kind in (("Continue this session as new@example.com?", "confirm-continue"),
                            ("Copy this session to new@example.com?", "confirm-copy")):
            for at, cur in (("Go Back", "back"), ("Continue", "yes")):
                d = mesh.account_dialog_parse(confirm_screen(title, at))
                self.assertEqual((d["kind"], d["options"], d["cursor"]), (kind, ["yes", "back"], cur))

    def test_a_confirm_without_a_known_title_is_unknown(self):
        # still the dialog (a wake must not type into it), but nothing may be confirmed on it
        d = mesh.account_dialog_parse(confirm_screen("Something new?"))
        self.assertEqual(d["kind"], "confirm-unknown")

    def test_no_cursor_row_reads_as_no_cursor(self):
        self.assertIsNone(mesh.account_dialog_parse(main_screen(at=9))["cursor"])

    def test_quoted_text_is_never_the_dialog(self):
        rule = "─" * 40
        box = "%s\n%s \n%s\n" % (rule, CUR, rule)
        typed = "%s\n%s Continue, and tell me what happened\n%s\n" % (rule, CUR, rule)
        for s in ("● it said 'This session belongs to another account', then Exit Claude Code\n" + box,
                  "● AUTH saw this:\n" + main_screen(at=3) + box,
                  main_screen(at=3) + typed,
                  confirm_screen("Continue this session as new@example.com?") + box,
                  " This session belongs to another account\n"):
            self.assertIsNone(mesh.account_dialog_parse(s), s)
            self.assertFalse(mesh.account_dialog(s), s)


class RefusedTurn(unittest.TestCase):
    """issue #390: a turn the login change stopped is also seen while a background command runs (status `shell`)."""

    def seen(self, status):
        with mock.patch.object(ad.stopped, "stop", return_value={"uuid": "row-1"}), \
                mock.patch.object(ad.stopped, "row_id", return_value="row-1"), \
                mock.patch.object(ad.mesh, "claude_session_status", return_value=status):
            return ad._refused_turn("sid")

    def test_seen_at_the_prompt(self):
        for st in (None, "idle", "waiting", "shell"):
            self.assertEqual(self.seen(st), "row-1", st)

    def test_not_while_a_turn_runs(self):
        self.assertIsNone(self.seen("busy"))


class CopyModeUnit(unittest.TestCase):
    def test_roles_and_stopped_hook_accept_copy(self):
        import tempfile
        import fleet_roles
        import fleet_stopped
        self.assertIn("copy", ad.MODES)
        self.assertIn("copy", fleet_stopped.SETTINGS[fleet_stopped.LOGIN][1])
        with tempfile.TemporaryDirectory() as td:
            rf = os.path.join(td, "roles.toml")
            with open(rf, "w") as f:
                f.write('account_dialog = "copy"\n')
            with mock.patch.dict(os.environ, {"FLEET_ROLES_FILE": rf}):
                doc, _, err = fleet_roles.load(warn=False)
                self.assertIsNone(err)
                self.assertEqual(doc["account_dialog"], "copy")
                self.assertEqual(ad.mode(), "copy")

    def test_copy_backs_out_of_continue_confirm_and_confirms_copy(self):
        # Starting on confirm-continue ("don't ask again" confirm), want="copy" must press Go Back ("back"),
        # pick "copy" on main, then confirm "yes" on confirm-copy; never "yes" on confirm-continue.
        screens = [
            mesh.account_dialog_parse(confirm_screen("Continue this session as new@example.com?", at="Continue")),
            mesh.account_dialog_parse(main_screen(at=3)),
            mesh.account_dialog_parse(confirm_screen("Copy this session to new@example.com?", at="Go Back")),
            None,
        ]
        idx = [0]
        picked = []

        def fake_look(pane):
            return screens[min(idx[0], len(screens) - 1)], None

        def fake_pick(pane, kind, option, end, gate=None):
            picked.append((kind, option))
            idx[0] += 1
            return None

        with mock.patch.object(ad, "_look", fake_look), \
                mock.patch.object(ad, "_pick", fake_pick), \
                mock.patch.object(ad, "_pane_there", return_value=True), \
                mock.patch.object(ad, "_shows", return_value=False), \
                mock.patch.object(ad.time, "sleep"):
            res = ad._answer("%1", "copy", lambda: None)
        self.assertEqual(res, "copied")
        self.assertEqual(picked, [("confirm-continue", "back"), ("main", "copy"), ("confirm-copy", "yes")])

    def test_adopt_copied_session_updates_roster_launch_and_preserves_cursor(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "launch"))
            os.makedirs(os.path.join(td, "inbox"))
            os.makedirs(os.path.join(td, "goal-wait"))
            with open(os.path.join(td, "roster.json"), "w") as f:
                json.dump({"w1": {"name": "w1", "cli": "claude", "status": "live", "pane": "%9", "pid": 100,
                                  "session_id": "old-sid",
                                  "resume": "/bin/claude --resume old-sid -n w1"}}, f)
            with open(os.path.join(td, "launch", "w1.launch.json"), "w") as f:
                json.dump({"name": "w1", "sessionId": "old-sid"}, f)
            with open(os.path.join(td, "goal-wait", "w1.json"), "w") as f:
                json.dump({"lane": "w1", "goal": "/tmp/w1.goal.json", "calls": ["Q1"]}, f)
            with open(os.path.join(td, "inbox", "w1.jsonl"), "w") as f:
                f.write(json.dumps({"id": "m1", "from": "DECIDE", "to": "w1", "text": "[answer Q1] go"}) + "\n")
            rearmed = []
            with mock.patch.dict(os.environ, {"FLEET_STATE": td}), \
                    mock.patch.object(ad.mesh, "maybe_rearm",
                                      side_effect=lambda frm, to, txt, e: rearmed.append((frm, to, e.get("session_id")))):
                # Wrong pane refuses to overwrite
                self.assertFalse(ad._adopt_copied_session("w1", "%999", "old-sid", "old-sid", "new-sid", 202))
                self.assertTrue(ad._adopt_copied_session("w1", "%9", "old-sid", "old-sid", "new-sid", 202))
                self.assertEqual(ad.mesh.read_cursor("w1"), 0, "inbox cursor must not move")
            with open(os.path.join(td, "roster.json")) as f:
                row = json.load(f)["w1"]
            self.assertEqual(row["session_id"], "new-sid")
            self.assertEqual(row["pid"], 202)
            self.assertEqual(row["resume"], "/bin/claude --resume new-sid -n w1")
            self.assertEqual(row["legacyLaneSession"], "old-sid")
            with open(os.path.join(td, "launch", "w1.launch.json")) as f:
                self.assertEqual(json.load(f)["sessionId"], "new-sid")
            self.assertEqual(rearmed, [("DECIDE", "w1", "new-sid")])

    def test_pane_claude_session_finds_child_process_under_wrapper_pid(self):
        import json
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, "sessions"))
            child = subprocess.Popen(["sleep", "30"])
            try:
                with open(os.path.join(td, "sessions", "%d.json" % child.pid), "w") as f:
                    json.dump({"pid": child.pid, "sessionId": "forked-sid", "updatedAt": 100}, f)
                with mock.patch.dict(os.environ, {"FLEET_CLAUDE_HOME": td}), \
                        mock.patch.object(ad.mesh, "_tmux_out", return_value=str(os.getpid())):
                    cpid, found = ad._pane_claude_session({"pid": os.getpid()}, "%7")
                self.assertEqual((cpid, found), (child.pid, "forked-sid"))
            finally:
                child.terminate()
                child.wait()

    def test_cli_answer_and_check_arg_validation(self):
        import io
        from contextlib import redirect_stdout
        for cmd in ("answer", "check"):
            for bad in ([cmd], [cmd, "w1", "--all"]):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = ad.main(bad)
                self.assertEqual(rc, 2, bad)
                self.assertIn("pass a lane NAME or --all", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
