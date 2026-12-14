#!/usr/bin/env python3
"""Issue #784: Claude Code's resume-size dialog ("Resume from summary (instant, recommended)" / "Resume full session
as-is" / "Don't ask again") stops a lane or desk on a resume, or after a message is typed into an old, large, idle
session. The kit names it (wakes defer), answers it with "Resume full session as-is" only (never the summary, never
"Don't ask again"), the launch proof answers it on a resume, and tick warns while a pane sits on it.
No tmux: the pane is a fake that draws the dialog and records each key. FLEET_STATE and roles.toml are in a temp dir."""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

T = tempfile.TemporaryDirectory()
os.environ["FLEET_STATE"] = T.name
os.environ["FLEET_ROLES_FILE"] = os.path.join(T.name, "roles.toml")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_mesh as mesh  # noqa: E402

OPTS = ("Resume from summary (instant, recommended)", "Resume full session as-is", "Don't ask again")
KEYS = ("summary", "full", "never")


def draw(cursor=0, opts=OPTS, box=False, footer=True):
    """The dialog as Claude draws it (strings from the 2.1.347 bundle; the title's values vary)."""
    out = ["", "This session is 1h 38m old and 173.2k tokens.",
           "Resuming the full session uses a lot of your usage limits. Resuming from a summary uses less.", ""]
    for i, o in enumerate(opts):
        out.append(("❯ " if i == cursor else "  ") + "%d. %s" % (i + 1, o))
    if footer:
        out += ["", "enter to confirm · esc to cancel"]
    if box:
        out += ["─" * 40, "❯ ", "─" * 40]
    return "\n".join(out)


def cursor_row(screen):
    lines = screen.split("\n")
    return next(i for i, ln in enumerate(lines) if ln.startswith("❯"))


class Parse(unittest.TestCase):
    def test_the_dialog_is_parsed_with_its_cursor(self):
        for c in range(3):
            d = mesh.resume_size_dialog_parse(draw(c))
            print("RESULT parse cursor=%d -> %r" % (c, d))
            self.assertEqual(d, {"options": list(KEYS), "cursor": KEYS[c]})

    def test_two_option_rows_are_enough(self):
        # the title and the third row are drawn at run time and were never captured: only rows 1 and 2 are required
        d = mesh.resume_size_dialog_parse(draw(1, opts=OPTS[:2], footer=False))
        self.assertEqual(d, {"options": ["summary", "full"], "cursor": "full"})

    def test_quoted_text_is_not_the_dialog(self):
        quoted = ("ROUTE said the pane showed Resume from summary (instant, recommended) and then\n"
                  "Resume full session as-is, so it picked 2 by hand.\n❯ ")
        self.assertIsNone(mesh.resume_size_dialog_parse(quoted))
        self.assertIsNone(mesh.resume_size_dialog_parse("  1. Resume from summary (instant, recommended)\n❯ "))
        self.assertIsNone(mesh.resume_size_dialog_parse("❯ "))

    def test_input_state_names_it_so_wakes_defer(self):
        s = draw(0)
        st, why = mesh.input_state(s, 2, cursor_row(s))
        print("RESULT input_state -> %s %s" % (st, why))
        self.assertEqual(st, "busy")
        self.assertIn("resume-size dialog", why)
        st, why = mesh.input_state(s, 0, 40)  # cursor outside the captured screen
        self.assertIn("resume-size dialog", why)

    def test_launcher_code_7(self):
        src = open(os.path.join(ROOT, "bin", "fleet")).read()
        fn = re.search(r"^claude_dialog_text\(\) \{.*?^\}\n", src, re.S | re.M).group(0)
        def code(text):
            r = subprocess.run(["bash", "-c", fn + '\nclaude_dialog_text "$1"; echo $?', "x", text],
                               capture_output=True, text=True)
            return r.stdout.strip()
        print("RESULT launcher code dialog=%s quoted=%s" % (code(draw(0)), code("we saw Resume full session as-is")))
        self.assertEqual(code(draw(0)), "7")
        self.assertEqual(code(draw(2, opts=OPTS[:2], footer=False)), "7")
        self.assertEqual(code("we saw Resume full session as-is and Resume from summary (instant, recommended)"), "1")


class FakePane(object):
    """Draws the dialog; Down/Up move the cursor, Enter answers it (the dialog closes) and records the row."""

    def __init__(self, cursor=0, opts=OPTS, hide_cursor=False):
        self.cursor, self.opts, self.hide = cursor, opts, hide_cursor
        self.keys, self.entered, self.open = [], None, True

    def screen(self):
        if not self.open:
            return "❯ ", 2, 0, False
        s = draw(-1 if self.hide else self.cursor, self.opts)
        return s, 2, cursor_row(s) if not self.hide else 0, False

    def send(self, argv):
        if "send-keys" in argv:
            k = argv[-1]
            self.keys.append(k)
            if k == "Down":
                self.cursor = min(self.cursor + 1, len(self.opts) - 1)
            elif k == "Up":
                self.cursor = max(self.cursor - 1, 0)
            elif k == "Enter":
                self.entered, self.open = KEYS[self.cursor], False
        return True, ""


class Pick(unittest.TestCase):
    def run_pick(self, pane):
        import fleet_resume_dialog as rd
        with mock.patch.object(rd.mesh, "_read_screen", lambda p: pane.screen()), \
                mock.patch.object(rd.mesh, "human_active", lambda p: False), \
                mock.patch.object(rd.mesh, "_run", pane.send), \
                mock.patch.object(rd.mesh, "_tmux_argv", lambda *a: list(a)), \
                mock.patch.object(rd.time, "sleep", lambda s: None):
            return rd.pick("%99")

    def test_picks_full_from_the_default_cursor(self):
        p = FakePane(0)
        res = self.run_pick(p)
        print("RESULT pick from summary -> %s keys=%s entered=%s" % (res, p.keys, p.entered))
        self.assertEqual(res, "picked")
        self.assertEqual(p.entered, "full")
        self.assertEqual(p.keys, ["Down", "Enter"])

    def test_picks_full_from_never_ask(self):
        p = FakePane(2)
        self.assertEqual(self.run_pick(p), "picked")
        self.assertEqual((p.keys, p.entered), (["Up", "Enter"], "full"))

    def test_no_cursor_no_keys(self):
        p = FakePane(0, hide_cursor=True)
        res = self.run_pick(p)
        print("RESULT pick with no cursor -> %s keys=%s" % (res, p.keys))
        self.assertTrue(res.startswith("failed"), res)
        self.assertEqual(p.keys, [])

    def test_no_dialog_no_keys(self):
        p = FakePane(0)
        p.open = False
        self.assertEqual(self.run_pick(p), "none")
        self.assertEqual(p.keys, [])

    def test_never_enter_on_summary_or_never_ask(self):
        for c in range(3):
            p = FakePane(c)
            self.run_pick(p)
            self.assertEqual(p.entered, "full")
            self.assertFalse(any(k.isdigit() for k in p.keys))


class Setting(unittest.TestCase):
    def roles(self, text):
        with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
            f.write(text)
        self.addCleanup(os.remove, os.environ["FLEET_ROLES_FILE"])

    def test_on_by_default_and_off_turns_the_row_off(self):
        import fleet_resume_dialog as rd
        import fleet_account_dialog as ad
        self.assertTrue(rd.on())
        self.assertIn(rd.__file__, [f for f in ad._stamp_files()])
        self.roles('resume_dialog = "off"\n')
        self.assertFalse(rd.on())

    def test_the_row_rides_along_and_never_starts_the_watcher_alone(self):
        import fleet_resume_dialog as rd
        import fleet_account_dialog as ad
        self.assertTrue(rd.on())
        self.assertEqual(ad.watches_on(), [])  # no other setting on: no watcher on a fleet that had none
        self.roles('account_dialog = "continue"\n')
        self.assertEqual([w[0] for w in ad.watches_on()][:2], [rd.FROM, "account-dialog"])


class AfterTypedWake(unittest.TestCase):
    def test_after_picks_when_the_dialog_comes_up_and_is_quiet_otherwise(self):
        import fleet_resume_dialog as rd
        os.environ["FLEET_RESUME_DIALOG_AFTER"] = "0.5"
        self.addCleanup(os.environ.pop, "FLEET_RESUME_DIALOG_AFTER", None)
        picks = []
        with mock.patch.object(rd, "_look", lambda p: (None, "", "")), \
                mock.patch.object(rd, "pick", lambda p: picks.append(p) or "picked"), \
                mock.patch.object(rd.time, "sleep", lambda s: None):
            self.assertEqual(rd.after("%9"), 0)
        self.assertEqual(picks, [])
        reads = iter([(None, "", "")] * 2 + [({"options": ["summary", "full"], "cursor": "summary"}, "", "x")])
        with mock.patch.object(rd, "_look", lambda p: next(reads)), \
                mock.patch.object(rd, "pick", lambda p: picks.append(p) or "picked"), \
                mock.patch.object(rd.mesh, "log", lambda m: None), mock.patch.object(rd.time, "sleep", lambda s: None):
            self.assertEqual(rd.after("%9"), 0)
        self.assertEqual(picks, ["%9"])

    def test_a_typed_wake_into_claude_starts_the_follow_up(self):
        import fleet_resume_dialog as rd
        spawned = []

        class Lock:
            def __init__(self, pane):
                pass

            def __enter__(self):
                return True

            def __exit__(self, *a):
                return False
        with mock.patch.object(mesh, "_PaneLock", Lock), \
                mock.patch.object(mesh, "_type_wake_locked", lambda *a: (True, "typed")), \
                mock.patch.object(rd, "after_spawn", spawned.append):
            self.assertEqual(mesh.type_wake("%4", "hi", cli="claude"), (True, "typed"))
            mesh.type_wake("%5", "hi", cli="codex")
            mesh.type_wake("%6", "hi")
        self.assertEqual(spawned, ["%4", "%6"])
        with mock.patch.object(mesh, "_PaneLock", Lock), \
                mock.patch.object(mesh, "_type_wake_locked", lambda *a: (None, "busy")), \
                mock.patch.object(rd, "after_spawn", spawned.append):
            mesh.type_wake("%7", "hi", cli="claude")
        self.assertEqual(spawned, ["%4", "%6"])


class Tick(unittest.TestCase):
    def test_tick_warns_for_a_pane_on_the_dialog(self):
        import fleet_resume_dialog as rd
        roster = {"a-lane": {"cli": "claude", "pane": "%7", "session_id": "s1", "status": "live"},
                  "b-lane": {"cli": "claude", "pane": "%8", "session_id": "s2", "status": "live"}}
        screens = {"%7": (draw(0), 2, 4, False), "%8": ("❯ ", 2, 0, False)}
        with mock.patch.object(rd.mesh, "load_roster", lambda: roster), \
                mock.patch.object(rd.mesh, "not_own_pane", lambda n, e: False), \
                mock.patch.object(rd.mesh, "_read_screen", lambda p: screens[p]):
            lines = rd.tick_lines()
        print("RESULT tick -> %r" % lines)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("WARN a-lane"), lines)
        self.assertIn("Resume full session as-is", lines[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
