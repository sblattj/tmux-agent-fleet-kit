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


if __name__ == "__main__":
    unittest.main()
