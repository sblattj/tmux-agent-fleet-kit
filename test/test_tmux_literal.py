"""issue #310: tmux reads an argument that ends in `;` as a command separator and drops the `;`, even after
`send-keys -l` or `set-buffer --`. Every literal the kit types goes through tmux_literal. This drives a real tmux
server on its own -L socket (never the fleet's) with a `cat` pane, torn down by kill_own_tmux (#305), and skips
when tmux is missing."""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "test"))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
spec = importlib.util.spec_from_file_location("fleet_mesh", os.path.join(ROOT, "lib", "fleet_mesh.py"))
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)
TMUX = "tmux" if shutil.which("tmux") else None  # the tmux on PATH, so the fleet's tmux guard has its say


class TmuxLiteralUnit(unittest.TestCase):
    def test_escapes_only_a_trailing_semicolon(self):
        self.assertEqual(mesh.tmux_literal("a;b"), "a;b")
        self.assertEqual(mesh.tmux_literal("ab;"), r"ab\;")
        self.assertEqual(mesh.tmux_literal(";"), r"\;")
        self.assertEqual(mesh.tmux_literal(r"a\;"), r"a\\;")
        self.assertEqual(mesh.tmux_literal(""), "")


@unittest.skipUnless(TMUX, "no tmux on PATH")
class TmuxLiteralLive(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tmuxlit-*"), "fleet-tmuxlit")  # #913
        self.tmp = tempfile.mkdtemp(prefix="tmuxlit-")
        self.sock = "fleet-tmuxlit-%d" % os.getpid()
        guard_own_tmux(self.sock, None, [self.tmp])  # #913: TERM, HUP, INT or exit stops it
        self.env = dict(os.environ)
        self.env.pop("TMUX", None)
        self._saved = {k: os.environ.get(k) for k in ("TMUX", "FLEET_TMUX_SOCKET", "FLEET_GOAL_REARM_GAP")}
        os.environ.pop("TMUX", None)
        os.environ.update(FLEET_TMUX_SOCKET=self.sock, FLEET_GOAL_REARM_GAP="0")
        self.addCleanup(kill_own_tmux, self.sock)  # #305: a refused kill fails the test, never leaks silently
        out = os.path.join(self.tmp, "out")
        subprocess.run([TMUX, "-L", self.sock, "-f", os.devnull, "new-session", "-d", "-x", "200", "-y", "10",
                        "cat > %s" % out], env=self.env, check=True)
        self.out = out
        self.pane = subprocess.run([TMUX, "-L", self.sock, "list-panes", "-F", "#{pane_id}"], env=self.env,
                                   stdout=subprocess.PIPE, universal_newlines=True, check=True).stdout.split()[0]

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def typed(self):
        """What cat received, after an Enter flushes its line."""
        subprocess.run([TMUX, "-L", self.sock, "send-keys", "-t", self.pane, "Enter"], env=self.env, check=True)
        end = time.time() + 5
        while time.time() < end:
            try:
                with open(self.out) as f:
                    got = f.read()
                if got.endswith("\n"):
                    return got[:-1]
            except OSError:
                pass
            time.sleep(0.05)
        self.fail("cat never got a line")

    def test_chunked_typing_keeps_a_semicolon_closing_a_chunk(self):
        text = ("x" * (mesh.REARM_CHUNK - 1) + ";") * 3 + r"tail\;" + ";"
        ok, _ = mesh._type_chunks(self.pane, text)
        self.assertTrue(ok)
        self.assertEqual(self.typed(), text)

    def test_typed_and_pasted_notes_keep_a_trailing_semicolon(self):
        ok, _ = mesh._deliver_text(self.pane, "typed;", False)
        self.assertTrue(ok)
        ok, _ = mesh._deliver_text(self.pane, "|pasted;", True)
        self.assertTrue(ok)
        self.assertEqual(self.typed(), "typed;|pasted;")

    def test_bare_tmux_drops_it(self):
        """The control: without the escape this tmux really drops the `;`, so the tests above can fail."""
        subprocess.run([TMUX, "-L", self.sock, "send-keys", "-t", self.pane, "-l", "raw;"], env=self.env, check=True)
        self.assertEqual(self.typed(), "raw")

    def test_chunked_typing_keeps_a_chunk_that_starts_with_a_dash(self):
        """issue #314: a typed chunk starting with `-` (here `-g`) was read as a send-keys flag: exit 1, `unknown
        flag -g`, half a /goal left in the box. `--` ends the options, so every chunk types literally."""
        text = "x" * mesh.REARM_CHUNK + "-goal tail " + "y" * (mesh.REARM_CHUNK - 11) + "--" + "z" * 5
        ok, detail = mesh._type_chunks(self.pane, text)
        self.assertTrue(ok, detail)
        self.assertEqual(self.typed(), text)

    def test_a_typed_note_that_starts_with_a_dash(self):
        ok, detail = mesh._deliver_text(self.pane, "-x typed", False)
        self.assertTrue(ok, detail)
        ok, detail = mesh._deliver_text(self.pane, "-y pasted", True)
        self.assertTrue(ok, detail)
        self.assertEqual(self.typed(), "-x typed-y pasted")

    def test_bare_tmux_reads_a_leading_dash_as_a_flag(self):
        """The control: without `--` this tmux really refuses the chunk, so the tests above can fail."""
        p = subprocess.run([TMUX, "-L", self.sock, "send-keys", "-t", self.pane, "-l", "-gfoo"], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn("unknown flag -g", p.stderr)


if __name__ == "__main__":
    unittest.main()
