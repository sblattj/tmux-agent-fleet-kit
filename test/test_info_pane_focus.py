#!/usr/bin/env python3
"""Issue #717: it is obvious when the info pane has focus.

Frame (no tmux): focus_bar draws a full-width FOCUSED bar (black on yellow in color, = around the word in plain text)
only while st["focus"] is True; screen() always reserves that top row, so the rest of the frame is the same focused or
not, in every view and in the legend; piece focusbar off drops the row.

Live (a private tmux server, `-f /dev/null`, its own socket): the info pane is made the way desks up makes it
(fleet_desk_layout.resolve_burn with deska_info_pane on), then joined beside a probe pane that asks for focus events
(CSI ?1004h) and echoes what it gets. A person's terminal (test/info_pane_terminal.py) is attached through a pty, so
tmux has a focused client. Checks: the info pane, and only it, has the pane styles (window-style default,
window-active-style bg=#18202e, roles.toml info_pane_tint's default, #726) and the server has focus-events on; select-pane delivers focus events; selecting the
info pane draws the FOCUSED row, selecting the probe clears it and leaves the probe's style untouched; in views 1-5
the screens focused and not are the same text except row 0; a style taken off by hand comes back on the next
resolve_burn (desks up, layout enable, refresh). The red alert (Q989) takes the row under the bar (Q1012), so both
show at once.

Tint setting (#726): with no tmux, roles.toml info_pane_tint resolves to #18202e by default, takes a custom colour
(lowercased), WARNs on a bad value and falls back to the default, and off or none sets window-active-style default;
live, a resolve_burn applies a custom colour, moves a pane left on colour17 to the default, keeps the default on a bad
value (WARN and a note), and off takes the tint away while the FOCUSED bar stays.

Run: python3 -m unittest test/test_info_pane_focus.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, HERE)
sys.path.insert(0, LIB)
from lane_env import without_lane  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")
SESSION = "ipfocus"
SGR = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
VIEWS = (("1", "[1 lanes]"), ("2", "[2 calls]"), ("3", "[3 outbox]"), ("4", "[4 desks]"), ("5", "[5 usage]"))


def wait(fn, secs=20.0, step=0.1):
    """fn's first truthy value within secs, else None."""
    end = time.monotonic() + secs
    while True:
        got = fn()
        if got or time.monotonic() >= end:
            return got
        time.sleep(step)


class Frame(unittest.TestCase):
    """The frame alone: the bar row, the reserved row, the piece switch."""

    def setUp(self):
        import fleet_info_views as iv
        self.iv = iv

    def test_bar_only_while_focused(self):
        iv = self.iv
        self.assertEqual(iv.focus_bar(40, {"focus": None}), "")
        self.assertEqual(iv.focus_bar(40, {"focus": False}, color=True), "")
        plain = iv.focus_bar(40, {"focus": True})
        self.assertEqual(len(plain), 40)
        self.assertIn(" FOCUSED ", plain)
        self.assertEqual(plain.replace(" FOCUSED ", ""), "=" * 31)
        painted = iv.focus_bar(40, {"focus": True}, color=True)
        self.assertTrue(painted.startswith("\x1b[1;38;5;16;48;5;226m") and painted.endswith("\x1b[0m"), repr(painted))
        self.assertEqual(len(SGR.sub("", painted)), 40)  # full width
        self.assertEqual(SGR.sub("", painted).strip(), "FOCUSED")
        self.assertEqual(iv.focus_bar(5, {"focus": True}), " FOCU")  # narrower than the word: cut, never wider

    def frames(self, on, legend=False):
        """{view: (focused lines, unfocused lines)} for a small fixed model."""
        iv = self.iv

        class V(iv.PlainView):
            def __init__(self, name):
                self.name = name

            def items(self, m):
                return ["a", "b"]

            def list_lines(self, m, width, sel):
                return [iv.Row("  row a", "a"), iv.Row("  row b", "b")]

            def detail_lines(self, m, sel, width):
                return ["  detail of %s" % sel]

        views = [V(n) for n in iv.VIEW_NAMES]
        out = {}
        for v in views:
            got = []
            for focus in (True, False):
                st = iv.new_state(views)
                st["view"], st["focus"], st["legend"] = v.name, focus, legend
                got.append(iv.screen({"at": 0}, 60, 20, st, views, header={"clock": "12:00"}, on=on))
            out[v.name] = got
        return out

    def test_only_row_zero_changes_in_every_view(self):
        import fleet_info_pieces as pieces
        for legend in (False, True):
            for name, (yes, no) in self.frames(list(pieces.ALL), legend).items():
                self.assertEqual(len(yes), 20, name)
                self.assertEqual(len(no), 20, name)
                self.assertIn("FOCUSED", yes[0], name)
                self.assertEqual(no[0], "", name)
                self.assertEqual(yes[1:], no[1:], name)  # the reserved row: nothing else moves or changes

    def test_piece_off_drops_the_row(self):
        import fleet_info_pieces as pieces
        on = [p for p in pieces.ALL if p != "focusbar"]
        for name, (yes, no) in self.frames(on).items():
            self.assertEqual(yes, no, name)
            self.assertNotIn("FOCUSED", "\n".join(yes), name)


    def test_bar_and_alert_show_at_once(self):
        """Q1012: the red alert (Q989) takes the row under the bar, so both show; with focusbar off it keeps row 0."""
        import types
        import fleet_info_pieces as pieces
        iv = self.iv

        class V(iv.PlainView):
            def __init__(self, name):
                self.name = name

            def items(self, m):
                return ["a"]

            def list_lines(self, m, width, sel):
                return [iv.Row("  row a", "a")]

            def detail_lines(self, m, sel, width):
                return ["  detail"]

        views = [V(n) for n in iv.VIEW_NAMES]
        ui = types.SimpleNamespace(views=views, g=None)
        alert = {"kind": "alert", "t0": time.monotonic(), "reason": "keys no person typed", "told": True}
        for color in (False, True):
            st = iv.new_state(views)
            st["focus"], st["fx"] = True, alert
            out = iv.UI.screen(ui, {"at": 0, "on": list(pieces.ALL)}, 60, 20, None, st, color)
            self.assertEqual(len(out), 20)
            self.assertEqual(SGR.sub("", out[0]).strip(" ="), "FOCUSED", out[0])  # the bar, not painted over
            self.assertTrue(SGR.sub("", out[1]).startswith("!! REFUSED: "), out[1])  # the alert, one row down
            if color:
                self.assertTrue(out[0].startswith("\x1b[1;38;5;16;48;5;226m"), repr(out[0]))
                self.assertTrue(out[1].startswith("\x1b[1;97;41m") or out[1].startswith("\x1b[1;91m"), repr(out[1]))
            off = iv.UI.screen(ui, {"at": 0, "on": [p for p in pieces.ALL if p != "focusbar"]}, 60, 20, None, st,
                               color)
            self.assertTrue(SGR.sub("", off[0]).startswith("!! REFUSED: "), off[0])
            self.assertNotIn("FOCUSED", "\n".join(off))
        print("PASS the FOCUSED bar and the red alert show at once: bar row 0, alert row 1 (row 0 with focusbar off)")


class TintSetting(unittest.TestCase):
    """Issue #726: roles.toml info_pane_tint, no tmux: what fleet_desk_layout.focus_styles() gets from each value."""

    def setUp(self):
        import fleet_desk_layout as d
        import fleet_roles as r
        self.d, self.r = d, r

    def styles(self, text):
        settings, findings, _ = self.r.read(text)
        colour = self.r.resolve("info_pane_tint", settings=settings)[0]
        return dict(self.d.focus_styles(colour)), [str(e) for e in findings]

    def test_default_is_slate_navy(self):
        st, bad = self.styles('deska_info_pane = "on"\n')
        self.assertEqual(st, {"window-style": "default", "window-active-style": "bg=#18202e"})
        self.assertEqual(bad, [])
        self.assertEqual(self.r.KIT_TOP["info_pane_tint"], self.d.DEFAULT_TINT)
        print("PASS info_pane_tint unset: window-active-style bg=#18202e")

    def test_custom_values(self):
        for line, want in (('"#2B2B3A"  # a comment after it', "bg=#2b2b3a"), ('"colour236"', "bg=colour236"),
                           ('"color8"', "bg=color8"), ('"brightblack"', "bg=brightblack"), ('"Blue"', "bg=blue")):
            st, bad = self.styles("info_pane_tint = %s\n" % line)
            self.assertEqual((st["window-active-style"], bad), (want, []), line)
        print("PASS info_pane_tint custom: #rrggbb (lowercased), colourN, colorN and names apply")

    def test_bad_value_warns_and_falls_back(self):
        for line in ("#2b2b3a", '"colour256"', '"#12345"', '"navy"', '"bg=red"', "17"):
            st, bad = self.styles("info_pane_tint = %s\n" % line)
            self.assertEqual(st["window-active-style"], "bg=#18202e", line)
            self.assertEqual(len(bad), 1, line)
            self.assertIn("info_pane_tint", bad[0], line)
        print("PASS info_pane_tint bad (unquoted #, colour256, short hex, unknown name, a style, a number): one "
              "finding each, the default applies")

    def test_off_and_none_disable(self):
        for v in ("off", "none", "OFF"):
            st, bad = self.styles('info_pane_tint = "%s"\n' % v)
            self.assertEqual(st, {"window-style": "default", "window-active-style": "default"}, v)
            self.assertEqual(bad, [], v)
        print("PASS info_pane_tint off/none: window-active-style default (no tint)")


class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("tmux"):
            raise unittest.SkipTest("no tmux")
        reap_dead_owners("/tmp/ipf.*", "ipfocus")  # #913: what an earlier run killed with KILL left behind
        cls.T = T = os.path.realpath(tempfile.mkdtemp(prefix="ipf.", dir="/tmp"))
        cls.addClassCleanup(shutil.rmtree, T, True)
        cls.sock = "ipfocus-%d" % os.getpid()
        guard_own_tmux(cls.sock, None, [T])  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        env = without_lane(os.environ, "FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "CODEX_THREAD_ID",  # #720: one list
                           "CODEX_SESSION_ID", "FLEET_BIN", "NO_COLOR", "FLEET_INFO_PIECES_OFF")
        env.update(FLEET_STATE=T + "/state", FLEET_CONFIG_DIR=T + "/config", HOME=T + "/home",
                   FLEET_CLAUDE_HOME=T + "/claude", CODEX_HOME=T + "/codex", FLEET_TMUX_SOCKET=cls.sock,
                   FLEET_TMUX_SESSION=SESSION, FLEET_CDP_URL="http://127.0.0.1:1", FLEET_SIDE_WATCH_SPAWN="0",
                   FLEET_INFO_ACH="", FLEET_BURN_NOW="2026-12-13T12:00:00Z", FLEET_ROLES_FILE=T + "/config/roles.toml",
                   FLEET_INFO_PIECES_OFF="oneglance",
                   FLEET_BURN_PANE_COMMAND="exec %s info-pane --watch 30" % FLEET)
        for d in ("state", "config", "home", "claude/projects", "codex"):
            os.makedirs(os.path.join(T, d), exist_ok=True)
        with open(T + "/config/roles.toml", "w") as f:
            f.write('deska_info_pane = "on"\n')
        cls.env = env
        # the probe: asks for focus events and shows each one it gets (the tty echoes ESC as ^[)
        probe = "printf '\\033[?1004h'; exec cat"
        cls.tmux("-f", "/dev/null", "new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50", "-e", "FLEET_ROLE=",
                 probe)
        cls.addClassCleanup(kill_own_tmux, cls.sock)
        cls.probe = cls.tmux("display", "-p", "-t", SESSION, "#{pane_id}").strip()
        cls.resolve()
        cls.info = cls.tmux("show-options", "-v", "-t", SESSION, "@fleet-desk-burn-pane").strip()
        assert cls.info.startswith("%") and cls.info != cls.probe, cls.info
        # as deskA holds it: the info pane beside another pane in one window
        cls.tmux("join-pane", "-d", "-h", "-s", cls.info, "-t", cls.probe)
        cls.human = cls.terminal("human")
        assert wait(lambda: "INFO" in cls.screen(cls.info)), cls.screen(cls.info)
        # the pane titles itself on its own server: proof its tmux calls reach this one, not a server named in the env
        assert wait(lambda: cls.tmux("display", "-p", "-t", cls.info, "#{pane_title}").strip() == "INFO"), \
            cls.tmux("display", "-p", "-t", cls.info, "#{pane_title}")

    # ---- helpers
    @classmethod
    def tmux(cls, *args, check=True):
        p = subprocess.run(["tmux", "-L", cls.sock, *args], env=cls.env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=20)
        if check and p.returncode:
            raise AssertionError("tmux %s: %s" % (" ".join(args), p.stderr))
        return p.stdout

    @classmethod
    def resolve(cls, roles=None):
        """What desks up, layout enable and refresh run for the info pane. roles: the roles.toml text to run it with
        (#726), left in place afterwards. Returns the run's stderr."""
        if roles is not None:
            with open(cls.T + "/config/roles.toml", "w") as f:
                f.write(roles)
        code = ("import fleet_desk_layout as d; t = d.fmt('=' + %r + ':', '#{session_id}'); d.resolve_burn(t)"
                % SESSION)
        p = subprocess.run([sys.executable, "-c", code], cwd=LIB, env=dict(cls.env, PYTHONPATH=LIB),
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        assert p.returncode == 0, p.stdout + p.stderr
        return p.stderr

    @classmethod
    def terminal(cls, name):
        fifo, ready = os.path.join(cls.T, name + ".in"), os.path.join(cls.T, name + ".pid")
        os.mkfifo(fifo)
        argv = [sys.executable, os.path.join(HERE, "info_pane_terminal.py"), cls.sock, SESSION, fifo, ready]
        subprocess.run(argv, env=cls.env, stdin=subprocess.DEVNULL, timeout=20, check=True)
        pid = wait(lambda: os.path.exists(ready) and open(ready).read().strip())
        assert pid, "the terminal never started"
        assert wait(lambda: cls.tmux("list-clients", "-F", "#{client_pid}").split().count(pid) == 1), "no client"
        cls.addClassCleanup(cls.quit, fifo)
        return fifo

    @classmethod
    def type(cls, text):
        fd = os.open(cls.human, os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, text.encode())
        finally:
            os.close(fd)

    @classmethod
    def quit(cls, fifo):
        try:
            fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            os.write(fd, b"QUIT\n")
            os.close(fd)
        except OSError:
            pass

    @classmethod
    def screen(cls, pane, escapes=False):
        return cls.tmux("capture-pane", "-p", *(["-e"] if escapes else []), "-t", pane)

    def rows(self, pane):
        return self.screen(pane).split("\n")

    def pane_opts(self, pane):
        return self.tmux("show-options", "-p", "-t", pane).strip()

    def select(self, pane):
        self.tmux("select-pane", "-t", pane)
        self.assertTrue(wait(lambda: self.tmux("display", "-p", "-t", pane, "#{pane_active}").strip() == "1"))

    def focused(self):
        self.select(self.info)
        self.assertTrue(wait(lambda: "FOCUSED" in self.rows(self.info)[0]), self.screen(self.info))

    def unfocused(self):
        self.select(self.probe)
        self.assertTrue(wait(lambda: not self.rows(self.info)[0].strip()), self.screen(self.info))

    # ---- tests
    def test_1_styles_on_the_info_pane_only(self):
        opts = self.pane_opts(self.info)
        self.assertIn("window-style default", opts)
        self.assertEqual(self.active_style(), "bg=#18202e")  # -v: the full list quotes a value with # in it
        self.assertEqual(self.pane_opts(self.probe), "")  # no other pane's style changes
        self.assertEqual(self.tmux("show-options", "-gv", "window-style").strip(), "default")
        self.assertEqual(self.tmux("show-options", "-gv", "window-active-style").strip(), "default")
        self.assertEqual(self.tmux("show-options", "-sv", "focus-events").strip(), "on")  # the fleet's own socket

    def test_2_select_pane_sends_focus_events(self):
        self.focused()
        self.select(self.probe)
        self.assertTrue(wait(lambda: "^[[I" in self.screen(self.probe)), self.screen(self.probe))
        self.select(self.info)
        self.assertTrue(wait(lambda: "^[[O" in self.screen(self.probe)), self.screen(self.probe))

    def test_3_bar_follows_focus_and_tint_follows_the_active_pane(self):
        self.focused()
        top = self.screen(self.info, escapes=True).split("\n")[0]
        self.assertIn("48;5;226", top)  # yellow background
        bar = self.tmux("capture-pane", "-p", "-N", "-t", self.info).split("\n")[0]  # -N: keep the trailing spaces
        self.assertEqual(len(bar), int(self.tmux("display", "-p", "-t", self.info, "#{pane_width}")))  # full width
        self.assertEqual(bar.strip(), "FOCUSED")
        self.assertEqual(self.tmux("display", "-p", "-t", self.info, "#{pane_active}").strip(), "1")
        self.unfocused()
        self.assertEqual(self.tmux("display", "-p", "-t", self.info, "#{pane_active}").strip(), "0")
        self.assertEqual(self.active_style(), "bg=#18202e")
        self.assertEqual(self.pane_opts(self.probe), "")
        self.focused()  # and back
        self.unfocused()

    def test_4_views_differ_only_in_row_zero(self):
        for key, tab in VIEWS:
            self.focused()
            self.type(key)
            self.assertTrue(wait(lambda: tab in self.screen(self.info)), self.screen(self.info))
            yes = self.rows(self.info)
            self.unfocused()
            no = self.rows(self.info)
            self.assertIn("FOCUSED", yes[0], tab)
            self.assertEqual(no[0].strip(), "", tab)
            self.assertEqual(yes[1:], no[1:], tab)
        self.focused()
        self.type("1")

    def test_5_resolve_puts_a_removed_style_back(self):
        self.tmux("set-option", "-p", "-u", "-t", self.info, "window-active-style")
        self.assertNotIn("window-active-style", self.pane_opts(self.info))
        self.resolve()
        self.assertEqual(self.active_style(), "bg=#18202e")
        self.assertEqual(self.pane_opts(self.probe), "")

    def active_style(self):
        return self.tmux("show-options", "-pv", "-t", self.info, "window-active-style").strip()

    def test_5a_tint_setting_applies_on_resolve(self):  # issue #726
        base = 'deska_info_pane = "on"\n'
        try:
            self.assertEqual(self.resolve(base + 'info_pane_tint = "#2B2B3A"\n'), "")
            self.assertEqual(self.active_style(), "bg=#2b2b3a")
            self.resolve(base + 'info_pane_tint = "colour236"\n')
            self.assertEqual(self.active_style(), "bg=colour236")
            self.tmux("set-option", "-p", "-t", self.info, "window-active-style", "bg=colour17")  # a pre-#726 pane
            self.resolve(base)
            self.assertEqual(self.active_style(), "bg=#18202e")
            err = self.resolve(base + 'info_pane_tint = "colour300"\n')
            self.assertIn("WARN 1 bad key", err)
            self.assertIn("info_pane_tint is not a tmux colour; the default #18202e applies", err)
            self.assertEqual(self.active_style(), "bg=#18202e")
            self.resolve(base + 'info_pane_tint = "off"\n')
            self.assertEqual(self.active_style(), "default")
            self.assertIn("window-style default", self.pane_opts(self.info))
            self.focused()  # the FOCUSED bar does not depend on the tint
            self.assertIn("48;5;226", self.screen(self.info, escapes=True).split("\n")[0])
            self.assertEqual(self.pane_opts(self.probe), "")
        finally:
            self.resolve(base)
        self.assertEqual(self.active_style(), "bg=#18202e")
        print("PASS info_pane_tint live: custom applies, colour17 moves to #18202e, bad warns and keeps the default, "
              "off takes the tint away, the FOCUSED bar stays")

    def gone(self, why):
        self.assertTrue(wait(lambda: not self.rows(self.info)[0].strip()), why + "\n" + self.screen(self.info))

    def test_6_another_window_clears_the_bar(self):
        self.focused()
        self.tmux("new-window", "-t", SESSION, "-n", "other", "exec cat")
        self.gone("select-window away")
        self.tmux("select-window", "-t", SESSION + ":0")
        self.assertTrue(wait(lambda: "FOCUSED" in self.rows(self.info)[0]), self.screen(self.info))
        self.tmux("kill-window", "-t", SESSION + ":other")

    def test_7_break_and_join_like_swap_route(self):
        self.focused()
        self.tmux("break-pane", "-d", "-s", self.info)  # out of the client's window, as swap-route moves it
        self.gone("break-pane -d")
        self.tmux("join-pane", "-d", "-h", "-s", self.info, "-t", self.probe)
        self.focused()

    def test_8_a_missed_focus_out_is_cleared_by_the_poll(self):
        self.focused()  # the pane has seen focus events by now
        self.tmux("set-option", "-s", "focus-events", "off")  # tmux stops sending them: the focus-out never comes
        try:
            self.select(self.probe)
            self.gone("no focus-out event")
        finally:  # tmux kept its own focus flag on the info pane while events were off: one round puts it right
            self.tmux("set-option", "-s", "focus-events", "on")
            self.select(self.info)
            self.select(self.probe)

    def test_9_detaching_the_client_clears_the_bar(self):  # last: the human terminal leaves for good
        self.focused()
        self.tmux("detach-client", "-s", SESSION)
        self.assertTrue(wait(lambda: not self.tmux("list-clients", "-F", "#{client_pid}").strip()), "still attached")
        self.gone("detach")


if __name__ == "__main__":
    unittest.main()
