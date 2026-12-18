"""Without a UTF-8 locale tmux prints `_` for each tab and each non-ASCII character of a format or an option, so every
pane read as unreadable and an update stopped half way. The kit's own tmux calls pass -u; `fleet attach` does not.
Real tmux on this test's own -L socket. Each read runs in a child process that has only the locale under test."""
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "test"))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

LOCALES = {"LC_ALL=C": {"LC_ALL": "C"}, "LC_ALL=POSIX": {"LC_ALL": "POSIX"}, "LANG=C": {"LANG": "C"}, "unset": {},
           "UTF-8": {"LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8"}}
TEXT = "café 日本 ✓ end"
# a line-reading prompt: the tty echoes what is typed, Enter appends the line to $1
PROMPT = r'''
while :; do
  printf '%s\n' "────────────────────────────────────────"
  IFS= read -r -p "❯ " line || exit 0
  printf '%s\n' "$line" >> "$1"
done
'''
HEAD = "import json, sys, time\nsys.path.insert(0, %r)\nimport fleet_mesh as m\npane, text = sys.argv[1], json.loads(sys.argv[2])\n" % (
    os.path.join(ROOT, "lib"))
# the Python tm in bin/fleet-lifecycle, cut out of the script it is embedded in
LIFECYCLE_TM = ("(lambda g: (exec(m.re.search(r'(?ms)^def tm\\(\\*a\\):.*?^        return 1, \"\"$', open(%r, encoding='utf-8')"
                ".read()).group(0), g), g['tm'])[1])({'SOCK': m.os.environ['FLEET_TMUX_SOCKET'], 'subprocess': m.subprocess})"
                % os.path.join(ROOT, "bin", "fleet-lifecycle"))
WRAPPERS = ("fleet", "fleet-desks", "fleet-desks-restart", "fleet-lifecycle", "fleet-remote")


def wait(pred, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return bool(pred())


@unittest.skipUnless(shutil.which("tmux"), "no tmux on PATH")
class TmuxLocale(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tmuxloc-*"), "fleet-tmuxloc")  # #913
        self.tmp = tempfile.mkdtemp(prefix="tmuxloc-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sock = "fleet-tmuxloc-%d" % os.getpid()
        guard_own_tmux(self.sock, None, [self.tmp])  # #913: TERM, HUP, INT or exit stops it
        self.base = {k: v for k, v in os.environ.items()
                     if k not in ("TMUX", "TMUX_PANE", "LANG", "LANGUAGE", "PYTHONUTF8", "PYTHONIOENCODING")
                     and not k.startswith(("LC_", "FLEET_"))}
        self.base.update(FLEET_STATE=os.path.join(self.tmp, "state"), FLEET_TMUX_SOCKET=self.sock,
                         FLEET_TMUX_SESSION="loc", FLEET_WAKE_QUIET="0", TERM="xterm-256color", HOME=self.tmp)
        os.makedirs(self.base["FLEET_STATE"])
        self.log = os.path.join(self.tmp, "lines")
        prompt = os.path.join(self.tmp, "prompt.sh")
        with open(prompt, "w", encoding="utf-8") as f:
            f.write(PROMPT)
        self.addCleanup(kill_own_tmux, self.sock)
        self.tm("-f", os.devnull, "new-session", "-d", "-s", "loc", "-x", "120", "-y", "30",
                "bash --norc --noprofile %s %s" % (prompt, self.log))
        self.pane = self.tm("list-panes", "-t", "loc", "-F", "#{pane_id}").strip()
        self.assertTrue(wait(self.empty), "control: the prompt never drew")

    def tm(self, *args):
        return subprocess.run(["tmux", "-L", self.sock] + list(args), env=self.env("UTF-8"), check=True,
                              stdout=subprocess.PIPE).stdout.decode("utf-8")

    def env(self, name):
        return dict(self.base, **LOCALES[name])

    def empty(self):
        return self.tm("capture-pane", "-p", "-t", self.pane).rstrip().endswith("❯")

    def child(self, name, code, text=TEXT):
        """The JSON that `code` prints, run with fleet_mesh as m under the locale `name`."""
        p = subprocess.run([sys.executable, "-c", HEAD + code, self.pane, json.dumps(text)], env=self.env(name),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr.decode("utf-8", "replace"))
        return json.loads(p.stdout.decode("ascii"))

    def lines(self):
        try:
            with open(self.log, encoding="utf-8") as f:
                return f.read().splitlines()
        except OSError:
            return []

    def test_idle_busy_and_box_text(self):
        read = "print(json.dumps([m.pane_busy(pane), m._box(pane, m._squash(text))[0]]))"
        for name in LOCALES:
            with self.subTest(locale=name):
                (busy, why), box = self.child(name, read)
                self.assertEqual((busy, box), (False, ""), why)
                self.tm("send-keys", "-t", self.pane, "-l", TEXT)
                try:
                    self.assertTrue(wait(lambda: "end" in self.tm("capture-pane", "-p", "-t", self.pane).rstrip()[-4:]))
                    (busy, why), box = self.child(name, read)
                    self.assertEqual((busy, why), (True, "typed text in the input"))
                    self.assertEqual("".join(box.split()), "".join(TEXT.split()))
                finally:
                    self.tm("send-keys", "-t", self.pane, "Enter")
                    self.assertTrue(wait(self.empty))

    def test_text_reaches_the_lane_unchanged(self):
        for name in LOCALES:
            for cli in ("claude", "kiro"):  # a paste, then typed keys
                with self.subTest(locale=name, cli=cli):
                    n, text = len(self.lines()), "%s %s" % (TEXT, cli)
                    ok, why = self.child(name, "print(json.dumps(m.type_wake(pane, text, %r)))" % cli, text)
                    self.assertTrue(ok, why)
                    self.assertTrue(wait(lambda: len(self.lines()) > n))
                    self.assertEqual(self.lines()[n:], [text])
                    self.assertTrue(wait(self.empty))

    def test_every_wrapper_prints_tabs_and_text(self):
        want = "a\t%s" % TEXT
        self.tm("set-option", "-g", "@loc", want)
        for name in LOCALES:
            for script in WRAPPERS:
                with open(os.path.join(ROOT, "bin", script), encoding="utf-8") as f:
                    tm = re.search(r"^tm\(\) \{(?:.*\}.*\n|[^\n]*\n(?:.*\n)*?\}\n)", f.read(), re.M).group(0)
                for lock in ("", "1:9") if script == "fleet" else ("",):
                    with self.subTest(locale=name, script=script, lock=lock):
                        # each script sources lib/fleet_tmux_pane.sh before tm (tm_exec, issue #725)
                        pane_lib = ". '%s'\n" % os.path.join(ROOT, "lib", "fleet_tmux_pane.sh")
                        p = subprocess.run(["bash", "-c", pane_lib + tm + "\ntm display-message -p '#{@loc}'; tm show-options -gv @loc"],
                                           env=dict(self.env(name), SOCKET=self.sock, FLEET_LIFECYCLE_LOCK=lock),
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
                        self.assertEqual(p.stdout.decode("utf-8").splitlines(), [want, want], p.stderr)
            for call in ("m._tmux_out('display-message', '-p', '#{@loc}')",
                         LIFECYCLE_TM + "('display-message', '-p', '#{@loc}')[1]",
                         "m.subprocess.run(__import__('fleet_acp_attach').tmux('display-message', '-p', '#{@loc}'),"
                         " stdout=-1, universal_newlines=True)",
                         "__import__('fleet_desk_layout').tm('display-message', '-p', '#{@loc}')"):
                with self.subTest(locale=name, call=call):
                    got = self.child(name, "r = %s\nprint(json.dumps(getattr(r, 'stdout', r)))" % call)
                    self.assertEqual(got.rstrip("\n"), want)

    def test_attach_keeps_the_terminals_own_locale(self):
        """control: the UTF-8 client reads 1. human_active reads the attached client's row in every locale."""
        for name, utf8 in (("LC_ALL=C", "0"), ("UTF-8", "1")):
            with self.subTest(locale=name):
                pid, fd = pty.fork()
                if pid == 0:
                    os.execvpe("bash", ["bash", os.path.join(ROOT, "bin", "fleet"), "attach"], self.env(name))
                stop = threading.Event()

                def drain():
                    while not stop.is_set():
                        if select.select([fd], [], [], 0.1)[0]:
                            try:
                                if not os.read(fd, 65536):
                                    return
                            except OSError:
                                return
                reader = threading.Thread(target=drain)
                reader.start()
                try:
                    self.assertTrue(wait(lambda: self.tm("list-clients").strip()), "fleet attach never attached")
                    self.assertEqual(self.tm("list-clients", "-F", "#{client_utf8}").strip(), utf8)
                    for other in LOCALES:
                        self.assertTrue(self.child(other, "print(json.dumps(m.human_active(pane, 600)))"), other)
                finally:
                    self.tm("detach-client", "-s", "loc")
                    os.waitpid(pid, 0)
                    stop.set()
                    reader.join()
                    os.close(fd)


if __name__ == "__main__":
    unittest.main()
