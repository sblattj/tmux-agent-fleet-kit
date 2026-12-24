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

    def test_the_real_confirm_screens_of_2_1_347(self):
        """Copied off the screen (70 and 120 columns, addresses made up): Continue's confirm says more than Copy's, and
        both open on Go Back, so one Enter too many goes back and shares nothing."""
        foot = "\n\n    Continue\n  \u276f Go Back\n\n  enter to confirm \u00b7 esc to cancel\n"
        narrow = ("  Continue this session as new@example.com?\n\n"
                  "  Continuing this conversation in a new account shares its history,\n"
                  "  including the files that Claude read, with that account. You won't\n"
                  "  be asked again about sessions started as old@example.com while\n"
                  "  you're logged in as new@example.com.")
        wide = ("  Continue this session as new@example.com?\n\n"
                "  Continuing this conversation in a new account shares its history, including the files that Claude read, with that\n"
                "  account. You won't be asked again about sessions started as old@example.com while you're logged in as\n"
                "  new@example.com.")
        copy = ("  Copy this session to new@example.com?\n\n"
                "  Continuing this conversation in a new account shares its history, including the files that Claude read, with that\n"
                "  account.")
        for body, kind in ((narrow, "confirm-continue"), (wide, "confirm-continue"), (copy, "confirm-copy")):
            self.assertEqual(mesh.account_dialog_parse("\u2594" * 70 + "\n" + body + foot),
                             {"kind": kind, "options": ["yes", "back"], "cursor": "back"}, body)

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
                self.assertEqual(os.fstat(f.fileno()).st_mode & 0o777, 0o600, "it holds --env values (#1024)")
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



class GmailPairRule(unittest.TestCase):
    """Copy is the default between two personal gmail accounts and never picked otherwise (issue #374). The vault and
    Claude's config are real files in a temp dir; the session-owner row is the transcript's, so only it is patched."""
    AT = "@"  # test_privacy.sh refuses the literal at-gmail string anywhere in the repo

    def setUp(self):
        import tempfile
        self.td = tempfile.TemporaryDirectory()
        self.vault = os.path.join(self.td.name, "macsub", "accounts")
        os.makedirs(self.vault)
        self.home = os.path.join(self.td.name, "claude")
        os.makedirs(self.home)
        env = {"MACSUB_HOME": os.path.join(self.td.name, "macsub"), "FLEET_CLAUDE_HOME": self.home}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for k in ("FLEET_CLAUDE_JSON", "CLAUDE_CONFIG_DIR"):
            os.environ.pop(k, None)
        self.started = None
        self.own = mock.patch.object(ad.owner, "session_owner_ids", lambda sid: self.started)
        self.own.start()

    def tearDown(self):
        self.own.stop()
        self.env.stop()
        self.td.cleanup()

    def acct(self, name, domain):
        return {"accountUuid": "acct-" + name, "organizationUuid": "org-" + name,
                "emailAddress": name + self.AT + domain}

    def vaulted(self, name, domain):
        import json
        with open(os.path.join(self.vault, name + ".json"), "w") as f:
            json.dump({"oauthAccount": self.acct(name, domain)}, f)

    def case(self, started, now, now_domain="gmail.com"):
        import json
        self.started = ("acct-" + started, "org-" + started)
        with open(os.path.join(self.home, ".claude.json"), "w") as f:
            json.dump({"oauthAccount": self.acct(now, now_domain)}, f)

    def test_gmail_to_gmail_copies_in_every_mode(self):
        self.vaulted("a", "gmail.com")
        self.vaulted("b", "googlemail.com")
        self.case("a", "b", "googlemail.com")
        self.assertIsNone(ad.refusal("sid"))
        self.assertTrue(ad.gmail_pair("sid"))
        for how in ad.MODES:
            self.assertEqual(ad.pick(how, "sid"), "copy", how)
        self.assertEqual(ad.pick("copy", "sid", explicit=True), "copy")
        self.assertEqual(ad.pick("continue", "sid", explicit=True), "continue", "a typed --mode is kept")
        self.assertEqual(ad.pick("fresh", "sid", explicit=True), "fresh", "a typed --mode is kept")
        self.assertEqual(ad.pick("off", "sid"), "off", "off presses nothing")

    def test_work_to_gmail_never_copies(self):
        self.vaulted("w", "example.com")
        self.vaulted("b", "gmail.com")
        self.case("w", "b")
        self.assertIsNone(ad.refusal("sid"), "both vaulted: the kit may answer, just not with Copy")
        self.assertFalse(ad.gmail_pair("sid"))
        self.assertEqual(ad.pick("copy", "sid"), "fresh")
        self.assertEqual(ad.pick("copy", "sid", explicit=True), "fresh")
        self.assertEqual(ad.pick("continue", "sid"), "continue")
        self.assertEqual(ad.pick("fresh", "sid"), "fresh")

    def test_gmail_to_work_never_copies(self):
        self.vaulted("a", "gmail.com")
        self.vaulted("w", "example.com")
        self.case("a", "w", "example.com")
        self.assertFalse(ad.gmail_pair("sid"))
        self.assertEqual(ad.pick("copy", "sid"), "fresh")

    def test_lookalike_domains_are_not_gmail(self):
        for dom in ("gmail.com.example", "notgmail.com", "gmail.co"):
            self.assertFalse(ad._personal_gmail({"emailAddress": "x" + self.AT + dom}), dom)
        self.assertFalse(ad._personal_gmail({"emailAddress": "gmail.com"}), "no at sign")
        self.assertFalse(ad._personal_gmail({}))
        self.assertTrue(ad._personal_gmail({"emailAddress": "X" + self.AT + "GMail.com"}))

    def test_an_account_outside_the_vault_is_refused_and_never_copied(self):
        # the vault check itself (mutation M30 in #523's review: dropping it must turn this red)
        self.vaulted("b", "gmail.com")
        self.case("a", "b")  # a: a gmail address, but not in the vault
        self.assertEqual(ad.refusal("sid"), "the session was started under an account that is not in the macsub vault")
        self.assertFalse(ad.gmail_pair("sid"))
        self.assertEqual(ad.pick("copy", "sid"), "fresh")
        self.vaulted("a", "gmail.com")
        os.remove(os.path.join(self.vault, "b.json"))
        self.assertEqual(ad.refusal("sid"), "the signed-in account is not in the macsub vault")
        self.assertFalse(ad.gmail_pair("sid"))

    def test_press_gate_refuses_copy_for_a_non_gmail_pair(self):
        # a swap between handle()'s pick and the Enter: the gate read before each Enter refuses Copy
        self.vaulted("w", "example.com")
        self.vaulted("b", "gmail.com")
        self.case("w", "b")
        seen = {}

        def fake_answer(pane, want, gate):
            seen[want] = gate()
            return "x"

        class Lock:
            def __init__(self, pane):
                pass

            def __enter__(self):
                return True

            def __exit__(self, *a):
                return False

        with mock.patch.object(ad.mesh, "_PaneLock", Lock), \
                mock.patch.object(ad, "_look", lambda pane: (None, None)), \
                mock.patch.object(ad, "_room", lambda pane: __import__("contextlib").nullcontext()), \
                mock.patch.object(ad, "_answer", fake_answer):
            self.assertEqual(ad.press("p", "sid", "copy"), "refused: " + ad.NOT_GMAIL, "no key before the refusal")
            self.assertEqual(ad.press("p", "sid", "continue"), "x")
        self.assertEqual(seen, {"continue": None}, "Copy never reached the keys")

    def test_check_prints_the_copy_line_without_an_address(self):
        self.vaulted("a", "gmail.com")
        self.vaulted("b", "gmail.com")
        self.case("a", "b")
        with mock.patch.object(ad.mesh, "load_roster", lambda: {"w1": {"session_id": "sid"}}), \
                mock.patch.object(ad, "entry_of", lambda n: None), \
                mock.patch.object(ad, "goal_condition", lambda *a: None):
            lines, _ = ad.check("w1")
        self.assertIn("copy the default: both accounts are personal gmail", lines)
        self.assertFalse([ln for ln in lines if self.AT in ln], lines)


# Claude Code 2.1.347, addresses made up. On screen (Parse.test_the_real_confirm_screens_of_2_1_347) both confirms keep
# the "Continuing this conversation in a new account" body and open on Go Back. The bundle also holds this other body for
# "Continue this session as <account>?", with no such row: BODY_2147 is rebuilt from those strings, not copied off a
# screen, so the parser must read the confirm by its title too. The cursor of the main dialog can start anywhere.
BODY_2147 = (" From then on, this conversation's loops and scheduled tasks can run, and remote control, if it's on,\n"
             " can upload the history, even if you type nothing. Its organization's admins may be able to read it.\n\n")


COPY_BODY = (" Continuing this conversation in a new account shares its history, including the files that Claude read,\n"
             " with that account.\n\n")


def confirm_2147(title="Continue this session as new@example.com?", at="Go back", back="Go back", yes="Continue",
                 body=BODY_2147, order=None):
    rows = "\n".join(" %s %s" % (CUR if o == at else " ", o) for o in (order or (back, yes)))
    return "%s\n %s\n\n%s%s%s" % (RULE, title, body, rows, FOOT)


def copy_confirm(at="Go Back"):
    """Copy's confirm as 2.1.347 draws it: Continue above Go Back, the cursor on Go Back."""
    return confirm_2147("Copy this session to new@example.com?", at, "Go Back", body=COPY_BODY, order=("Continue", "Go Back"))


class Screens:
    """A fake pane: a list of screens, the cursor moved by Up/Down, Enter goes to the next screen (or to the screen the
    option leads to). _look, _shows, _key and _pane_there read and drive it, so the real _answer and _pick run."""

    def __init__(self, test, screens, leads=None):
        self.screens, self.i, self.keys, self.leads = list(screens), 0, [], leads or {}
        self.picked = []
        self.test = test

    def text(self):
        return self.screens[self.i] if self.i < len(self.screens) else "idle\n" + CUR + " "

    def look(self, pane):
        return mesh.account_dialog_parse(self.text()), None

    def shows(self, pane):
        return mesh.account_dialog(self.text())

    def key(self, pane, key):
        self.keys.append(key)
        d = mesh.account_dialog_parse(self.text())
        self.test.assertIsNotNone(d, "a key went out with no dialog on the screen")
        opts, cur = d["options"], d["cursor"]
        if key in ("Down", "Up"):
            j = opts.index(cur) + (1 if key == "Down" else -1)
            j = max(0, min(j, len(opts) - 1))
            self.screens[self.i] = self._move(self.text(), cur, opts[j])
        elif key == "Enter":
            self.picked.append((d["kind"], cur))
            self.i = self.leads.get((self.i, cur), self.i + 1)
        return True

    @staticmethod
    def _move(text, frm, to):
        res = []  # redraw: the cursor glyph goes to the row of `to`
        for ln in text.split("\n"):
            if ln.startswith(" " + CUR + " "):
                ln = "   " + ln[3:]
            res.append(ln)
        tables = mesh._ACCOUNT_MAIN + mesh._ACCOUNT_YESNO
        for n, ln in enumerate(res):
            row = mesh._dialog_rows([ln])[0]
            if ln.startswith("   ") and any(k == to and (row.lower() == t.lower() or (pre and row.startswith(t)))
                                           for t, k, pre in tables):
                res[n] = " " + CUR + " " + ln[3:]
                break
        return "\n".join(res)

    def run(self, want, gate=None):
        with mock.patch.object(ad, "_look", self.look), \
                mock.patch.object(ad, "_shows", self.shows), \
                mock.patch.object(ad, "_key", self.key), \
                mock.patch.object(ad, "_pane_there", return_value=True), \
                mock.patch.object(ad, "_changed", lambda pane, was, secs: self.look(pane)[0]), \
                mock.patch.object(ad.time, "sleep"):
            return ad._answer("%1", want, gate or (lambda: None))


class ClaudeCode2147(unittest.TestCase):
    """The account dialog of Claude Code 2.1.347: options by label, and the follow-up confirm."""

    def test_main_with_the_cursor_on_change_login(self):
        d = mesh.account_dialog_parse(main_screen(at=1))
        self.assertEqual((d["kind"], d["options"], d["cursor"]), ("main", ["exit", "login", "copy", "continue"], "login"))

    def test_copy_is_picked_by_its_label_not_the_cursor_default(self):
        # item 1: the cursor starts on Change login; Enter must never go out there
        # then Copy's own confirm, which opens on Go Back: one Enter too many there would go back and copy nothing
        f = Screens(self, [main_screen(at=1), copy_confirm()])
        res = f.run("copy")
        self.assertEqual(f.picked, [("main", "copy"), ("confirm-copy", "yes")], f.keys)
        self.assertEqual(f.keys, ["Down", "Enter", "Up", "Enter"])
        self.assertEqual(res, "copied")

    def test_continue_is_picked_by_its_label_from_change_login(self):
        f = Screens(self, [main_screen(at=1), confirm_2147()])
        res = f.run("continue")
        self.assertEqual(f.picked, [("main", "continue"), ("confirm-continue", "yes")], f.keys)
        self.assertEqual(res, "continued")

    def test_the_2147_continue_confirm_is_read(self):
        # item 2: no "Continuing this conversation" row, options Go back / Continue in either case
        for back in ("Go back", "Go Back"):
            for at, cur in ((back, "back"), ("Continue", "yes")):
                s = confirm_2147(at=at, back=back)
                d = mesh.account_dialog_parse(s)
                self.assertIsNotNone(d, s)
                self.assertEqual((d["kind"], d["options"], d["cursor"]), ("confirm-continue", ["back", "yes"], cur), s)
                self.assertTrue(mesh.account_dialog(s))

    def test_a_wrapped_confirm_title_is_read(self):
        s = confirm_2147(title="Continue this session as\n new@example.com?")
        d = mesh.account_dialog_parse(s)
        self.assertEqual(d and d["kind"], "confirm-continue", s)

    def test_the_answer_is_never_gone_while_the_2147_confirm_is_up(self):
        # item 2: after "Continue, and don't ask again" the second dialog must be confirmed, never left as "gone"
        f = Screens(self, [main_screen(at=1), confirm_2147(at="Go back")])
        res = f.run("continue")
        self.assertEqual(res, "continued")
        self.assertEqual(f.picked[-1], ("confirm-continue", "yes"))
        self.assertEqual(f.i, 2, "the confirm was answered")

    def test_copy_never_confirms_the_continue_confirm(self):
        # strict confirmation: a Copy that lands on the continue confirm backs out, then picks Copy
        f = Screens(self, [confirm_2147(at="Continue"), main_screen(at=1), copy_confirm()], leads={(0, "back"): 1})
        res = f.run("copy")
        self.assertEqual(f.picked, [("confirm-continue", "back"), ("main", "copy"), ("confirm-copy", "yes")], f.keys)
        self.assertEqual(res, "copied")

    def test_an_unknown_confirm_is_backed_out_of(self):
        s = confirm_2147(title="Something new?")
        self.assertTrue(mesh.account_dialog(s), "still the dialog: a wake must not type into it")
        d = mesh.account_dialog_parse(s)
        self.assertIn(d and d["kind"], (None, "confirm-unknown"), "never taken for a known confirm")
        f = Screens(self, [main_screen(at=1), s])
        with mock.patch.object(ad, "ANSWER_WINDOW", 0.3):
            res = f.run("continue")
        self.assertTrue(res.startswith("failed"), res)
        self.assertEqual(f.picked, [("main", "continue")], "nothing was confirmed on the unknown screen")
        d = mesh.account_dialog_parse(confirm_2147(title="Copy this session to Claude Desktop?"))
        self.assertNotEqual(d and d["kind"], "confirm-copy", "Claude Desktop's own copy prompt is not Copy's confirm")

    def test_quoted_2147_confirm_above_an_input_box_is_not_the_dialog(self):
        box = "%s\n%s \n%s\n" % ("─" * 40, CUR, "─" * 40)
        self.assertIsNone(mesh.account_dialog_parse(confirm_2147() + box))
        self.assertFalse(mesh.account_dialog(confirm_2147() + box))


class WhilePaused(unittest.TestCase):
    """The watcher leaves every pane alone in a paused or sleeping fleet; a lane that a restore brings back it still helps."""

    def looked_at(self, pause):
        import json
        import tempfile
        seen = []
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FLEET_STATE": d}), \
                mock.patch.object(ad.mesh, "load_roster", lambda: {"w1": {"status": "live"}}):
            if pause is not None:
                with open(os.path.join(d, "pause.json"), "w") as f:
                    f.write(pause if isinstance(pause, str) else json.dumps(pause))
            ad.scan([("x", lambda: True, lambda n: seen.append(n) or "none")])
        return seen

    def test_paused_or_asleep(self):
        for phase in ("draining", "paused", "sleeping", "asleep", "stopping", "stopped"):
            self.assertEqual(self.looked_at({"id": "p", "since": "2026-01-01T00:00:00Z", "phase": phase}), [], phase)
        self.assertEqual(self.looked_at("{not json"), [])

    def test_awake_or_coming_back(self):
        for pause in [None] + [{"id": "p", "since": "2026-01-01T00:00:00Z", "phase": p} for p in ("restoring", "waking")]:
            self.assertEqual(self.looked_at(pause), ["w1"], pause)


class SignedInUnderTheKitsDefaultHome(unittest.TestCase):
    """Item 3: fleet-lifecycle exports FLEET_CLAUDE_HOME=$HOME/.claude into the fleet's tmux env, so lanes and the watcher
    have it. Claude itself keeps its config beside that dir ($HOME/.claude.json), not in it. A made-up HOME only."""

    AT = "@"

    def setUp(self):
        import json
        import tempfile
        self.td = tempfile.TemporaryDirectory()
        self.homedir = os.path.join(self.td.name, "home")
        os.makedirs(os.path.join(self.homedir, ".claude"))
        self.vault = os.path.join(self.td.name, "macsub", "accounts")
        os.makedirs(self.vault)
        for n in ("a", "b"):
            with open(os.path.join(self.vault, n + ".json"), "w") as f:
                json.dump({"oauthAccount": self.acct(n)}, f)
        with open(os.path.join(self.homedir, ".claude.json"), "w") as f:
            json.dump({"oauthAccount": self.acct("b")}, f)
        with open(os.path.join(self.homedir, ".claude", ".claude.json"), "w") as f:
            json.dump({"firstStartTime": "2026-01-01T00:00:00Z"}, f)  # an old login-less leftover: never the login
        self.env = mock.patch.dict(os.environ, {"HOME": self.homedir, "MACSUB_HOME": os.path.join(self.td.name, "macsub"),
                                                "FLEET_CLAUDE_HOME": os.path.join(self.homedir, ".claude")})
        self.env.start()
        for k in ("FLEET_CLAUDE_JSON", "CLAUDE_CONFIG_DIR"):
            os.environ.pop(k, None)
        self.own = mock.patch.object(ad.owner, "session_owner_ids", lambda sid: ("acct-a", "org-a"))
        self.own.start()

    def tearDown(self):
        self.own.stop()
        self.env.stop()
        self.td.cleanup()

    def acct(self, n):
        return {"accountUuid": "acct-" + n, "organizationUuid": "org-" + n, "emailAddress": n + self.AT + "gmail.com"}

    def test_the_signed_in_account_is_read(self):
        self.assertEqual(ad.owner.signed_in_ids(), ("acct-b", "org-b"))
        self.assertEqual(ad.owner.signed_in_account(), "acct-b")

    def test_check_sees_two_personal_gmail_accounts(self):
        self.assertIsNone(ad.refusal("sid"))
        self.assertTrue(ad.gmail_pair("sid"))
        with mock.patch.object(ad.mesh, "load_roster", lambda: {"w1": {"session_id": "sid"}}), \
                mock.patch.object(ad, "entry_of", lambda n: None), \
                mock.patch.object(ad, "goal_condition", lambda *a: None):
            lines, _ = ad.check("w1")
        self.assertIn("accounts allowed, two different ones", lines)
        self.assertIn("copy the default: both accounts are personal gmail", lines)

    def test_a_test_home_never_reads_the_real_config(self):
        other = os.path.join(self.td.name, "claude-home")  # not a dir named .claude: only its own config
        os.makedirs(other)
        with mock.patch.dict(os.environ, {"FLEET_CLAUDE_HOME": other}):
            self.assertIsNone(ad.owner.signed_in_ids())

    def test_a_moved_home_reads_only_its_own_config(self):
        import json
        other = os.path.join(self.td.name, "moved")
        os.makedirs(other)
        with open(os.path.join(other, ".claude.json"), "w") as f:
            json.dump({"oauthAccount": self.acct("a")}, f)
        with mock.patch.dict(os.environ, {"FLEET_CLAUDE_HOME": other}):
            self.assertEqual(ad.owner.signed_in_ids(), ("acct-a", "org-a"))


if __name__ == "__main__":
    unittest.main()
