#!/usr/bin/env python3
"""A program list (ps, lsof, tmux list-*) has one row per "\\n" and nowhere else.

A command, a process name, a path or a window name can hold U+2028, U+0085, a vertical tab, a form feed, a carriage
return or bytes that aren't UTF-8. str.splitlines() ends a row at the first five, text mode turns a carriage return into
a newline, and a strict decode raises on the last. So a row broke in two (a crash in one reader, a made-up row in the
others) or the whole list was lost.

Every reader here gets made-up rows: subprocess.run is replaced by one that runs `cat` on the rows with the caller's own
decoding arguments, so no real ps, lsof or tmux is read and Python's decoding and newline handling stay as they are.
Each odd row carries a fake row behind every separator (pid 998, pane %998): a reader that splits there shows it.

Run: env -u FLEET_ROLE python3 -m unittest test/test_program_list_rows.py
"""
# own-tmux: starts no tmux server; kill-server appears only inside made-up list-keys rows
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

LIB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
TMP = tempfile.mkdtemp(prefix="pl-rows-")
os.environ.update(FLEET_STATE=os.path.join(TMP, "state"), FLEET_TMUX_SOCKET="pl-rows-none", HOME=TMP)
os.environ.pop("FLEET_TMUX_SESSION", None)
sys.path.insert(0, LIB)

import fleet_caller  # noqa: E402
import fleet_codex_goal  # noqa: E402
import fleet_desk_adopt  # noqa: E402
import fleet_desk_layout  # noqa: E402
import fleet_detach_others  # noqa: E402
import fleet_doctor  # noqa: E402
import fleet_info_pane_reexec  # noqa: E402
import fleet_info_pane_send  # noqa: E402
import fleet_left_running  # noqa: E402
import fleet_mesh  # noqa: E402
import fleet_migration_desks  # noqa: E402
import fleet_pane_owner  # noqa: E402
import fleet_pause  # noqa: E402
import fleet_restart  # noqa: E402
import fleet_side_ach  # noqa: E402
import fleet_sleep  # noqa: E402
import fleet_tmux_keys  # noqa: E402
import fleet_ui_input  # noqa: E402
import fleet_ui_lanes  # noqa: E402
import fleet_watchers  # noqa: E402

REAL_RUN = subprocess.run
SEPS = ("\u2028".encode(), "\u0085".encode(), b"\x0b", b"\x0c", b"\r")
BAD = b"\xff\xfe"  # not UTF-8


def odd(fake):
    """A command holding every separator, each followed by the fake row, and bytes that aren't UTF-8."""
    return b"/bin/tool" + b"".join(s + fake for s in SEPS) + b" " + BAD + b" end"


def kept(text):
    """The whole of odd() reached the reader as one field."""
    return text.startswith("/bin/tool") and text.rstrip().endswith("end") and "\u2028" in text and "\r" in text


@contextlib.contextmanager
def listing(rows):
    """subprocess.run answers every call with rows: bytes, or a function of the argv."""
    def run(argv, *a, **kw):
        out = rows(argv) if callable(rows) else rows
        with tempfile.NamedTemporaryFile(dir=TMP, delete=False) as f:
            f.write(out)
        for k in ("input", "env", "cwd", "stdin"):
            kw.pop(k, None)
        try:
            return REAL_RUN(["cat", f.name], **kw)
        finally:
            os.unlink(f.name)
    with mock.patch.object(subprocess, "run", run):
        yield


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class Ps(unittest.TestCase):
    def table(self, rows, read):
        with listing(rows):
            return read()

    def test_migration_desks(self):
        got = self.table(b"4242 1 " + odd(b"998 1 fake") + b"\n", fleet_migration_desks.processes)
        self.assertEqual(list(got), [4242])
        self.assertTrue(kept(got[4242][1]))

    def test_doctor(self):
        got = self.table(b"4242 1 " + odd(b"998 1 fake") + b"\n", fleet_doctor._process_rows)
        self.assertEqual(list(got), [4242])
        self.assertTrue(kept(got[4242][1]))

    def test_watchers(self):
        got = self.table(b"4242 1 " + odd(b"998 1 fake") + b"\n", fleet_watchers.ps_rows)
        self.assertEqual(list(got), [4242])
        self.assertTrue(kept(got[4242][1]))

    def test_side_ach(self):
        got = self.table(b"4242 1 " + odd(b"998 1 fake") + b"\n", fleet_side_ach._ps)
        self.assertEqual(list(got), [4242])
        self.assertTrue(kept(got[4242][1]))

    def test_desk_adopt_names_and_commands(self):
        got = self.table(b"4242 1 " + odd(b"998 1 fake") + b"\n", fleet_desk_adopt.proc_table)
        self.assertEqual(list(got), [4242])
        got = self.table(b"4242 " + odd(b"998 fake") + b"\n", fleet_desk_adopt.proc_commands)
        self.assertEqual(list(got), [4242])
        self.assertTrue(kept(got[4242]))

    def test_caller_names_and_commands(self):
        got = self.table(b"4242 1 " + odd(b"998 1 fake") + b"\n", fleet_caller._proc_table)
        self.assertEqual(list(got), [4242])
        with mock.patch.object(fleet_caller.nh, "procargs", lambda pid: None):
            got = self.table(b"4242 ttys001 " + odd(b"998 ttys002 fake") + b"\n",
                             lambda: fleet_caller._commands([4242]))
        self.assertEqual(list(got), [4242])

    def test_detach_others(self):
        got = self.table(b"4242 1 " + odd(b"998 1 fake") + b"\n", fleet_detach_others.process_table)
        self.assertEqual(list(got), [4242])

    def test_mesh(self):
        rows = b"4242 1 Thu Dec 24 10:00:00 2026 " + odd(b"998 1 Thu Dec 24 10:00:00 2026 fake") + b"\n"
        got = self.table(rows, fleet_mesh._ps_rows)
        self.assertEqual([r[0] for r in got], [4242])
        self.assertTrue(kept(got[0][3]))

    def test_sleep(self):
        def rows(argv):
            return b"1\n" if argv[0] == "tmux" else b"4242 1 S " + odd(b"998 1 S fake") + b"\n"
        root, kids, cmds = self.table(rows, lambda: fleet_sleep.processes("%1"))
        self.assertEqual((root, kids, list(cmds)), (1, {1: [4242]}, [4242]))
        self.assertTrue(kept(cmds[4242]))

    def test_left_running(self):
        def rows(argv):
            if argv[0] == "tmux":
                return b"%1 1\n"
            return b"4242 1 S 01:00 " + odd(b"998 1 S 01:00 fake") + b"\n"
        got = self.table(rows, lambda: fleet_left_running.trees(fleet_mesh, {"a": {"pane": "%1"}}))
        self.assertEqual([x[0] for x in got["a"]], [4242])
        self.assertTrue(kept(got["a"][0][3]))

    def test_pause_pushes(self):
        def rows(argv):
            if argv[0] == "tmux":
                return b"%1 1\n"
            # a sleep whose argument only looks like a second process that pushes
            return b"4242 1 sleep 9 " + b"".join(s + b"998 1 git push" for s in SEPS) + b" ; " + BAD + b"\n"
        got = self.table(rows, lambda: fleet_pause._pushes(fleet_mesh, [{"pane": "%1", "name": "a"}]))
        self.assertEqual(got, [])


class Lsof(unittest.TestCase):
    PATH = "/tmp/a\u2028n/tmp/fake\u0085x\x0by\x0cz\rw"

    def test_codex_open_files(self):
        rows = b"p4242\nf3\naw\nn" + self.PATH.encode() + BAD + b"\n"

        def answer(argv):
            return rows if "lsof" in argv[0] else b"4242 1\n"
        real_isdir = fleet_codex_goal.Path.is_dir
        with mock.patch.object(fleet_codex_goal.Path, "is_dir",
                               lambda p: False if str(p) == "/proc/self/fd" else real_isdir(p)), \
                mock.patch.object(fleet_codex_goal.shutil, "which", lambda name: "/usr/sbin/lsof"), listing(answer):
            got = list(fleet_codex_goal._open_files(4242))
        self.assertEqual(got, [self.PATH + "\ufffd\ufffd"])


def pane_row(pane, cmd):
    return pane + b"\t0\t1\t0\t" + cmd + b"\n"


class Tmux(unittest.TestCase):
    FAKE = b"%998\t0\t1\t0\tfake"

    def test_pane_owner_snapshot(self):
        with listing(pane_row(b"%1", odd(self.FAKE))):
            got = fleet_pane_owner.snapshot()
        self.assertEqual(list(got), ["%1"])
        self.assertTrue(kept(got["%1"].start))

    def test_desk_adopt_panes(self):
        with listing(b"%1\t4242\t" + odd(b"%998\t1\tfake") + b"\n"):
            got = fleet_desk_adopt.panes()
        self.assertEqual([p[0] for p in got], ["%1"])

    def test_account_dialog_watcher_pane(self):
        ad = fleet_watchers.ad

        def rows(argv):
            if "pid=,ppid=,command=" in argv:
                return b"4242 7 x\n"
            fake = ("%s\t%s\t%%998\t7\tfleet_account_dialog.py" % (ad.bg_session(), ad.FROM)).encode()
            return b"s\tw\t%1\t5\tsleep 9 " + b"".join(s + fake for s in SEPS) + b" ; " + BAD + b"\n"
        with listing(rows):
            self.assertIsNone(fleet_watchers.ad_pane(4242))

    def test_restart_window_names(self):
        row = b"fleet\t%1\t2\tlayout\tname" + b"".join(s + b"fleet\t%998\t3\tl\tfake" for s in SEPS) + b" ; " + BAD + b"\n"
        with listing(row):
            got = fleet_restart._panes(fleet_mesh)
        self.assertEqual(list(got), ["%1"])

    def test_restart_session_names(self):
        sessions = b"$1\t@1\tfleet\t\n$2\t@9\tother" + b"".join(s + b"tail" for s in SEPS) + BAD + b"\t\n"

        def rows(argv):
            if "list-sessions" in argv:
                return sessions
            return b"%1\t@1\t0\n" if "list-panes" in argv else b""
        with listing(rows):
            fleet_restart.order_windows([])  # a split session name raised IndexError

    def test_desk_layout_session_names(self):
        with listing(b"$1:g" + odd(b"fake") + b":@1:0\n"):
            indexes, _ = fleet_desk_layout.session_windows()
        self.assertEqual(indexes, {"$1": {0: "@1"}})

    def test_info_pane_session_names(self):
        name = b"a" + b"".join(s + b"fake" for s in SEPS) + BAD
        asked = []

        def rows(argv):
            if "list-sessions" in argv:
                return name + b"\n"
            asked.append(argv)
            return b""
        with listing(rows):
            fleet_info_pane_reexec.tagged_panes()
        self.assertEqual(len(asked), 1)

    def test_hook_lines(self):
        out = "after-select[0] run 'a" + "".join(s.decode() + "other[1] fake" for s in SEPS) + "'"
        self.assertEqual([h[0] for h in fleet_info_pane_send._hook_lines(out)], ["after-select"])

    def test_list_keys(self):
        fake = "bind-key -T prefix x kill-server"
        listing_ = "bind-key -T prefix y run 'a" + "".join(s.decode() + fake for s in SEPS) + "'\n"
        self.assertEqual(fleet_tmux_keys.table_key(listing_, "prefix", "x"), "")

    def test_list_keys_filter_reads_any_bytes(self):
        fake = b"bind-key -T prefix x kill-server"
        raw = b"bind-key -T prefix y run 'a" + b"".join(s + fake for s in SEPS) + BAD + b"'\n"
        p = REAL_RUN([sys.executable, os.path.join(LIB, "fleet_tmux_keys.py"), "prefix", "x"], input=raw,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual((p.returncode, p.stdout), (0, b""), p.stderr[-300:])

    def test_tmux_wrappers_read_bytes_that_are_not_utf8(self):
        row = b"name \r" + BAD + b"\n"
        want = "name \r\ufffd\ufffd\n"
        ctx = types.SimpleNamespace(mesh=fleet_mesh)
        with listing(row):
            self.assertEqual(fleet_mesh._tmux_out("list-windows"), want)
            self.assertTrue(fleet_mesh._run(["tmux", "-L", "pls-mock", "list-panes"])[0])
            self.assertEqual(fleet_desk_layout.tm("list-windows"), want[:-1])
            self.assertEqual(fleet_info_pane_reexec.tm("list-sessions"), want[:-1])
            self.assertEqual(fleet_info_pane_send._run(["tmux"], "list-panes"), want)
            self.assertEqual(fleet_ui_lanes._tmux(ctx, "list-panes"), want)
            self.assertEqual(fleet_ui_input._tmux(ctx, "list-panes"), (True, want))
            self.assertEqual(fleet_detach_others.tmux("list-clients").stdout, want)

    def test_key_setting_wrappers_read_a_binding_that_is_not_utf8(self):
        import fleet_tmux_ctrl_z, fleet_tmux_prefix2
        with listing(b"bind-key -T prefix x send-keys " + odd(b"fake") + b"\n"):
            for name, cls in (("ctrl_z", fleet_tmux_ctrl_z.Server), ("prefix2", fleet_tmux_prefix2.Server)):
                with self.subTest(name):
                    code, out, _ = cls._subprocess(None, ["tmux", "list-keys"])
                    self.assertEqual(code, 0)
                    self.assertIn("fake", out)


def lifecycle():
    """bin/fleet-lifecycle's embedded python (PYLIB) as a module's globals, without its command line run."""
    with open(os.path.join(os.path.dirname(LIB), "bin", "fleet-lifecycle"), encoding="utf-8") as f:
        text = f.read()
    start = text.index("\n", text.index("PYLIB <<'PY'")) + 1
    g = {"__name__": "fleet_lifecycle_pylib"}
    with mock.patch.dict(os.environ, {"FLEET_KIT_LIB": LIB, "FLEET_CLAUDE_HOME": os.path.join(TMP, "claude"),
                                      "CODEX_HOME": os.path.join(TMP, "codex")}):
        exec(compile(text[start:text.index("\nPY\n", start)], "PYLIB", "exec"), g)
    return g


class Lifecycle(unittest.TestCase):
    def scan(self, rows):
        g = lifecycle()
        g.update(load_roster=lambda: {"plghost": {"role": "worker", "status": "parked", "cli": "claude"}},
                 pane_activity=lambda: {}, read_opencode_turns=lambda r: None)
        out = io.StringIO()
        with listing(rows), contextlib.redirect_stdout(out), \
                mock.patch.dict(os.environ, {"FLEET_KIT_LIB": LIB, "FLEET_CLAUDE_HOME": os.path.join(TMP, "claude")}):
            g["cmd_scan"]([])
        return json.loads(out.getvalue())

    def test_window_names_and_commands_do_not_make_up_rows(self):
        def rows(argv):
            if "list-panes" in argv:
                if "@fleet-desk" in argv[-1]:
                    return b"%1\t\n"
                return b"@1\t" + odd(b"ghost") + b"\t%1\n"
            if "pid=,args=" in argv:
                return b"  4000 " + odd(b"998 /x/claude -n plghost") + b"\n"
            return b""
        got = self.scan(rows)
        self.assertEqual([w["window"] for w in got["orphanWindows"]], ["@1"])
        self.assertEqual(got["orphanProcs"], [])


class Leftovers(unittest.TestCase):
    """Readers beside the lists that stopped, or lost their answer, on the same bytes."""

    def test_one_value_reads(self):
        import fleet_burn_pane, fleet_info_views
        with listing(b"x" + BAD + b"\n"):
            with self.subTest("info_pane_send own_tmux"):
                self.assertIn("x", fleet_info_pane_send.own_tmux("show-options"))
            with self.subTest("info_views pane_tmux"), \
                    mock.patch.object(fleet_burn_pane, "own_tmux", lambda *a: ["tmux", "-L", "pls-mock", *a]):
                self.assertIn("x", fleet_info_views.pane_tmux("show-options"))
        with listing(b"CLAUDE_CODE_OAUTH_TOKEN=made-up" + BAD + b"\n"), self.subTest("doctor cred env"):
            self.assertTrue(fleet_doctor.check_cred_env())

    def test_tmux_rgb_keeps_a_value_whole(self):
        import fleet_tmux_rgb
        self.assertEqual(fleet_tmux_rgb.parse("terminal-features[8] od\u2028d:RGB\n"),
                         [(8, "od\u2028d:RGB")])
        with listing(b"terminal-features[8] od" + BAD + b":RGB\n"):
            code, out, _ = fleet_tmux_rgb.Server._subprocess(None, ["tmux", "-L", "pls-mock", "show-options"])
        self.assertEqual(code, 0)
        self.assertIn(":RGB", out)

    def test_info_pane_send_lsof(self):
        rows = b"p4242\nn/tmp/a" + BAD + b"\n"
        with listing(rows), mock.patch.object(os, "readlink", side_effect=OSError), \
                mock.patch.object(type(fleet_info_pane_send.ob), "LSOF", "/usr/sbin/lsof", create=True):
            self.assertTrue(fleet_info_pane_send._stdin_of(4242).startswith("/tmp/a"))


def shell(snippet, fakes):
    """Run a few lines of a shipped script in bash, after made-up commands, in a UTF-8 locale."""
    env = {"PATH": "/usr/bin:/bin", "HOME": TMP, "LC_ALL": "en_US.UTF-8"}
    return subprocess.run(["bash", "-c", fakes + "\n" + snippet], capture_output=True, timeout=20, env=env).stdout


def shipped(path, first, last):
    """The lines of a script from the one starting with first to the next one that is last."""
    with open(os.path.join(os.path.dirname(LIB), path), encoding="utf-8") as f:
        text = f.read()
    start = text.index("\n" + first) + 1
    return text[start:text.index("\n" + last + "\n", start) + len(last) + 1]


class Shell(unittest.TestCase):
    def test_socket_move_still_sees_tmux_above_a_name_that_is_not_utf8(self):
        loop = shipped("lib/fleet_tmux_socket_move.sh", "pid=$PPID", "done")
        fakes = r"""ps() { case "$2:$4" in ppid=:4000) echo 1 ;; ppid=:*) echo 4000 ;;
                         comm=:4000) echo tmux ;; *) printf 'w\377rap\n' ;; esac; }
        inside=()"""
        got = shell(loop + '\nprintf "%s\\n" "${inside[@]}"', fakes)
        self.assertIn(b"(4000) is tmux", got)

    def test_browser_guard_names_a_caller_that_is_not_utf8(self):
        line = shipped("bin/fleet-browser-guard", "caller=", "python3 \"$ROOT/lib/fleet_auth.py\" breach --lane \"$lane\" --url \"$url\" --caller-pid \"$PPID\" \\")
        line = line.split("\n")[0]
        got = shell(line + '\nprintf %s "$caller"', r"ps() { printf '/opt/x/w\377rap\n'; }")
        self.assertEqual(got, b"wrap")



if __name__ == "__main__":
    unittest.main()
