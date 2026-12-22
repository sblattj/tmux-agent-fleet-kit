#!/usr/bin/env python3
"""lib/fleet_pane_owner.py (issue #388): whose pane is it, from the pane's start command. No tmux server: a fake tmux
answers list-panes. The fleet commands on a real private server are in test_pane_ownership.sh."""
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_pane_owner as po  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="paneowner-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "launch"))
        self.saved = dict(os.environ)
        self.addCleanup(self.restore)
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_TMUX_SOCKET", None)
        os.environ["FLEET_TMUX_SOCKET_LEGACY"] = "1"  # a fleet on the default socket: no lookup (#1060) in the fake tmux

    def restore(self):
        os.environ.clear()
        os.environ.update(self.saved)

    def start(self, name, state=None):
        return '"bash %s/launch/%s.sh"' % (state or self.state, name)

    def of(self, name, start, dead=False, **kw):
        return po.state(name, "%1", {"%1": po.Pane(dead, 7, 0, start)}, **kw)


class TestState(Base):
    def test_own_and_other(self):
        self.assertEqual(self.of("a", self.start("a")), po.OWN)
        self.assertEqual(self.of("a", self.start("b")), po.OTHER)
        self.assertEqual(self.of("a", self.start("a").strip('"')), po.OWN)  # tmux that prints it bare

    def test_a_name_is_never_matched_by_prefix_or_suffix(self):
        for other in ("a-2", "x-a", "aa", "A"):
            self.assertEqual(self.of("a", self.start(other)), po.OTHER, other)
            self.assertEqual(self.of(other, self.start("a")), po.OTHER, other)

    def test_a_shell_or_another_command_is_other(self):
        for start in ("", "zsh", '"sleep 60"', '"bash /x/not-launch/a.sh"', '"vim %s/launch/a.sh"' % self.state):
            self.assertEqual(self.of("a", start), po.OTHER, start)

    def test_unreadable_is_unknown(self):
        self.assertEqual(self.of("a", None), po.UNKNOWN)       # no start-command field
        self.assertEqual(self.of("a", "\"bash 'x"), po.UNKNOWN)  # quoting that can't be read
        self.assertEqual(po.state("a", "%1", None), po.UNKNOWN)  # tmux gave no answer

    def test_gone(self):
        self.assertEqual(po.state("a", "%1", {}), po.GONE)
        self.assertEqual(po.state("a", None, None), po.GONE)
        self.assertEqual(self.of("a", self.start("a"), dead=True, no_dead=True), po.GONE)
        self.assertEqual(self.of("a", self.start("a"), dead=True), po.OWN)  # control

    def test_another_fleets_lane_of_the_same_name(self):
        theirs = os.path.join(self.tmp, "state2")
        self.assertEqual(self.of("a", self.start("a", theirs)), po.UNKNOWN)  # its dir can't be seen from here
        os.makedirs(os.path.join(theirs, "launch"))
        self.assertEqual(self.of("a", self.start("a", theirs)), po.OTHER)

    def test_a_symlinked_state_dir_is_the_same_fleet(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.state, link)
        self.assertEqual(self.of("a", self.start("a", link)), po.OWN)
        self.assertEqual(self.of("a", self.start("a"), state_path=link), po.OWN)

    def test_other_letter_case_is_the_same_fleet_where_the_disk_says_so(self):
        upper = os.path.join(self.tmp, "STATE")
        if not os.path.exists(upper):  # a disk that tells them apart: another fleet's directory
            os.makedirs(os.path.join(upper, "launch"))
            self.assertEqual(self.of("a", self.start("a", upper)), po.OTHER)
            return
        self.assertEqual(self.of("a", self.start("a", upper)), po.OWN)
        self.assertEqual(self.of("a", self.start("a"), state_path=upper), po.OWN)
        self.assertEqual(self.of("a", self.start("b", upper)), po.OTHER)

    def test_one_directory_under_two_names_that_realpath_does_not_join(self):
        """What other letter case looks like, on every disk."""
        other = os.path.join(self.tmp, "other")
        os.makedirs(os.path.join(other, "launch"))
        self.assertEqual(self.of("a", self.start("a", other)), po.OTHER)  # control
        with mock.patch.object(po.os.path, "samefile", return_value=True):
            self.assertEqual(self.of("a", self.start("a", other)), po.OWN)

    def test_a_directory_that_is_gone(self):
        self.assertEqual(self.of("a", self.start("a"), state_path=os.path.join(self.tmp, "new")), po.OTHER)
        shutil.rmtree(self.state)
        self.assertEqual(self.of("a", self.start("a")), po.OWN)  # both gone, the same path
        self.assertEqual(self.of("a", self.start("a"), state_path=os.path.join(self.tmp, "new")), po.UNKNOWN)

    def test_two_rows_on_one_pane(self):
        snap = {"%1": po.Pane(False, 7, 0, self.start("new"))}
        rows = {"old": {"pane": "%1"}, "new": {"pane": "%1"}, "nopane": {}, "junk": None}
        self.assertEqual(po.alive_names(rows, snap), ["new"])
        self.assertEqual(po.alive_names(rows, None), ["new", "old"])  # no answer: nothing is called dead


class TestSnapshot(Base):
    def fake(self, body):
        d = os.path.join(self.tmp, "bin")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "tmux"), "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(os.path.join(d, "tmux"), 0o755)
        os.environ["PATH"] = d + os.pathsep + self.saved.get("PATH", "")

    def test_rows(self):
        self.fake("printf '%%1\\t0\\t42\\t99\\t\"bash /s/launch/a.sh\"\\n%%2\\t1\\t0\\t5\\t\\n%%3\\t0\\n'\n")
        self.assertEqual(po.snapshot(), {"%1": po.Pane(False, 42, 99, '"bash /s/launch/a.sh"'),
                                         "%2": po.Pane(True, 0, 5, ""), "%3": po.Pane(False, 0, 0, None)})

    def test_tabs_do_not_depend_on_a_locale(self):
        # like tmux outside tmux on a system without the locale that LC_ALL names: only -u keeps the tabs
        self.fake("case \"$1\" in -u*) t='\\t' ;; *) t=_ ;; esac\nprintf \"%%1${t}0${t}42${t}99${t}sh\\n\"\n"
                  "printf '%s' \"$*\" > \"$0.argv\"; printf '%s' \"$LC_ALL\" > \"$0.lc\"\n")
        os.environ["LC_ALL"] = "C"
        for sock, want in ((None, "-u list-panes "), ("s1", "-uL s1 list-panes ")):
            if sock:
                os.environ["FLEET_TMUX_SOCKET"] = sock
            self.assertEqual(po.snapshot(), {"%1": po.Pane(False, 42, 99, "sh")})
            with open(os.path.join(self.tmp, "bin", "tmux.argv")) as f:
                self.assertTrue(f.read().startswith(want))
            with open(os.path.join(self.tmp, "bin", "tmux.lc")) as f:
                self.assertEqual(f.read(), "C")

    def test_no_server_is_empty(self):
        for msg in ("no server running on /tmp/x", "error connecting to /tmp/x (No such file or directory)"):
            self.fake("echo '%s' >&2; exit 1\n" % msg)
            self.assertEqual(po.snapshot(), {}, msg)

    def test_no_answer_is_none(self):
        self.fake("echo 'error connecting to /tmp/x (Permission denied)' >&2; exit 1\n")
        self.assertIsNone(po.snapshot())
        # no pane read while list-sessions names a session: the output can't be read
        self.fake("case \"$*\" in *list-sessions*) echo '$0' ;; esac; exit 0\n")
        self.assertIsNone(po.snapshot())
        # list-panes fails for a reason not known, and list-sessions can't answer either
        self.fake("echo 'no current target' >&2; exit 1\n")
        self.assertIsNone(po.snapshot())

    def test_a_server_with_no_session_is_empty(self):
        # issue #677: tmux 3.6b answers list-panes -a on a server with no session `no current target`, rc 1;
        # list-sessions answers rc 0 with nothing. Every recorded pane is gone there, never unknown
        self.fake("case \"$*\" in *list-sessions*) exit 0 ;; esac; echo 'no current target' >&2; exit 1\n")
        self.assertEqual(po.snapshot(), {})
        self.fake("exit 0\n")  # rc 0 and no pane, and list-sessions agrees there is no session
        self.assertEqual(po.snapshot(), {})
        os.makedirs(os.path.join(self.state), exist_ok=True)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            f.write('{"ROUTE": {"pane": "%1"}}')
        self.assertEqual(po.entry_state("ROUTE", {"pane": "%1"}), po.GONE)

    def test_unknown_cli(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            f.write('{"ROUTE": {"pane": "%1"}, "DECIDE": {"pane": "%2"}, "AUTH": {}}')
        self.fake("case \"$*\" in *list-sessions*) exit 0 ;; esac; echo 'no current target' >&2; exit 1\n")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(po.main(["unknown", "--no-dead"]), 0)
        self.assertEqual(out.getvalue(), "")  # no session: every pane gone, nothing unknown
        self.fake("echo 'error connecting to /tmp/x (Permission denied)' >&2; exit 1\n")
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            po.main(["unknown", "ROUTE"])
        self.assertEqual(out.getvalue(), "tmux\n")
        self.fake("printf '%%1\\t0\\t7\\t0\\t\"bash " + self.state + "/launch/ROUTE.sh\"\\n%%2\\t0\\t7\\t0\\n'\n")  # %2: no start command
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            po.main(["unknown", "ROUTE", "DECIDE", "AUTH", "NOROW"])
        self.assertEqual(out.getvalue(), "DECIDE\n")


if __name__ == "__main__":
    unittest.main()
