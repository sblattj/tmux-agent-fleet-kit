# own-tmux: no tmux server; the tmux kills only appear as text handed to the guard
"""The lane checks in a codex or an OpenCode session that has no role hook (issue #1127): `codex exec` and `opencode run`
started by a lane or its helper, and an OpenCode lane's own shell calls.

- shim: lib/pr-shim/codex (and opencode, a symlink) adds the check in a lane and nothing outside one, keeps the args,
  stdin and CODEX_HOME, and doesn't start the CLI when the check can't be added
- plugin: lib/fleet_lane_guard_opencode.js refuses what lib/fleet_role_guard.py refuses, and treats its exit
  codes as Claude Code does
- merge: every OpenCode lane config gets the plugin once, beside the plugins that are there
- launch: the kit's own launch finds the real CLI, not the shim
- live (skipped with no codex on PATH): a real codex exec against a stub server, with its own CODEX_HOME
Run: python3 -m unittest test/test_lane_checks_other_clis.py
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "lib"
STUB = ROOT / "test/codex_stub_responses.py"
sys.path.insert(0, str(LIB))
import fleet_lane_checks as checks  # noqa: E402
import fleet_opencode_compact as compact  # noqa: E402

JS = shutil.which("node") or shutil.which("bun")
CODEX = shutil.which("codex", path=os.pathsep.join(
    d for d in os.environ.get("PATH", "").split(os.pathsep) if not d.rstrip("/").endswith("/lib/pr-shim")))

# The two CLIs as stubs: they print what they were started with. `codex app-server` answers hooks/list the way codex
# does: this session's own hook, trusted only when hooks.state holds its hash. $STUB_MODE changes that.
FAKE = r'''#!%s
import json, os, sys
args = sys.argv[1:]
if "app-server" in args:
    mode = os.environ.get("STUB_MODE", "")
    if mode == "old":
        sys.exit("unknown method")
    if mode == "noise":
        print("a warning on stdout", flush=True)
    if mode == "child":
        import subprocess
        child = subprocess.Popen(["sleep", "300"])
        open(os.environ["STUB_PID"], "w").write(str(child.pid))
        child.wait()
    over = [args[i + 1] for i, a in enumerate(args) if a == "-c"]
    command = json.loads('"' + over[0].split('command="', 1)[1].split('",timeout', 1)[0] + '"')
    trusted = any(o.startswith("hooks.state=") and "sha256:stub" in o for o in over) and mode != "untrusted"
    for line in sys.stdin:
        m = json.loads(line)
        if m.get("id") == 1:
            print(json.dumps({"id": 1, "result": {}}), flush=True)
        if m.get("id") == 2:
            hook = {"key": "k:0", "command": command, "source": "sessionFlags", "enabled": True,
                    "currentHash": "sha256:stub", "trustStatus": "trusted" if trusted else "untrusted"}
            other = {"key": "u:0", "command": "users own", "source": "user", "currentHash": "sha256:u"}
            print(json.dumps({"id": 2, "result": {"data": [{"hooks": [other, hook]}]}}), flush=True)
    sys.exit(0)
inner = os.environ.pop("STUB_START", None)
if inner:
    import subprocess
    sys.exit(subprocess.run([inner, "exec", "inner"]).returncode)
print(json.dumps({"args": args, "stdin": sys.stdin.read(), "config": os.environ.get("OPENCODE_CONFIG_CONTENT"),
                  "path": os.environ["PATH"], "home": os.environ.get("CODEX_HOME"),
                  "wrapped": os.environ.get("WRAPPED")}))
''' % sys.executable


class Tmp(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="lanechecks-")).resolve()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.bin = self.d / "bin"
        self.bin.mkdir()
        for n in ("codex", "opencode"):
            (self.bin / n).write_text(FAKE)
            (self.bin / n).chmod(0o755)

    def kit(self, without=None):
        """A copy of the files the check needs, one of them left out."""
        k = self.d / "kit"
        (k / "lib/pr-shim").mkdir(parents=True)
        for n in ("fleet_lane_checks.py", "fleet_lane_guard_opencode.js", "fleet_role_guard.py", "fleet_guard_heredoc.py",
                  "fleet_guard_control.py", "fleet_state_guard.py", "fleet_browser_need.py", "fleet_mcp_catalog.py"):
            if n != without:
                shutil.copy(LIB / n, k / "lib" / n)
        for n in ("codex", "opencode"):
            shutil.copy(LIB / "pr-shim" / n, k / "lib/pr-shim" / n, follow_symlinks=False)
        return k


class Shim(Tmp):
    looped = False

    def start(self, argv, kit=ROOT, **env):
        path = os.pathsep.join([str(kit / "lib/pr-shim"), str(self.bin), os.environ["PATH"]])
        e = {"PATH": path, "HOME": str(self.d), "TMPDIR": str(self.d)}
        e.update(env)
        return subprocess.run(argv, input="typed", capture_output=True, text=True, env=e, cwd=self.d, timeout=60)

    def ran(self, argv, **kw):
        r = self.start(argv, **kw)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_codex_in_a_lane_gets_the_hook_and_its_trust(self):
        got = self.ran(["codex", "exec", "--json", "two words", ""], FLEET_NAME="x", CODEX_HOME="/own/home")
        a = got["args"]
        self.assertEqual([a[0], a[2], a[4:]], ["-c", "-c", ["exec", "--json", "two words", ""]])
        self.assertIn("fleet_role_guard.py hook lane", a[1])
        self.assertEqual(a[3], 'hooks.state={"k:0"={trusted_hash="sha256:stub"}}')
        self.assertEqual((got["stdin"], got["home"]), ("typed", "/own/home"))
        self.assertTrue(got["path"].startswith(str(LIB / "pr-shim")))  # the tmux guard still covers its commands
        self.assertFalse([x for x in a if "bypass-hook-trust" in x])

    def test_a_flag_value_that_looks_like_a_subcommand_keeps_the_check(self):
        self.assertEqual(self.ran(["codex", "-C", "debug", "exec", "p"], FLEET_NAME="x")["args"][0], "-c")

    def test_nothing_changes_outside_a_lane(self):
        for env in ({}, {"FLEET_NAME": ""}, {"FLEET_NAME": "x", "FLEET_RM_DIALOG_GATE": "off"}):
            with self.subTest(env=env):
                self.assertEqual(self.ran(["codex", "exec", "p"], **env)["args"], ["exec", "p"])
                self.assertIsNone(self.ran(["opencode", "run", "p"], **env)["config"])

    def test_codex_commands_that_run_no_model_are_untouched(self):
        for a in (["--version"], ["login", "status"], ["mcp", "list"], ["queue", "--thread", "t"]):
            with self.subTest(args=a):
                self.assertEqual(self.ran(["codex"] + a, FLEET_NAME="x")["args"], a)

    def test_codex_is_not_started_unchecked(self):
        for mode in ("old", "untrusted"):
            with self.subTest(mode=mode):
                r = self.start(["codex", "exec", "p"], FLEET_NAME="x", STUB_MODE=mode)
                self.assertEqual((r.returncode, r.stdout), (1, ""))
                self.assertIn("codex not started", r.stderr)

    def test_not_started_when_the_kit_lost_a_file(self):
        k = self.kit(without="fleet_lane_checks.py")
        for n in ("codex", "opencode"):
            with self.subTest(cli=n):
                r = self.start([n, "p"], kit=k, FLEET_NAME="x")
                self.assertEqual((r.returncode, r.stdout), (1, ""))

    def test_opencode_in_a_lane_gets_the_plugin(self):
        got = self.ran(["opencode", "run", "p"], FLEET_NAME="x")
        self.assertEqual((got["args"], json.loads(got["config"])), (["run", "p"], {"plugin": [checks.PLUGIN]}))
        own = {"permission": {"*": "allow"}, "plugin": ["a", checks.PLUGIN, ["b", {"n": 1}]]}
        got = self.ran(["opencode", "run", "p"], FLEET_NAME="x", OPENCODE_CONFIG_CONTENT=json.dumps(own))
        self.assertEqual(json.loads(got["config"]), dict(own, plugin=["a", ["b", {"n": 1}], checks.PLUGIN]))

    def test_opencode_is_not_started_unchecked(self):
        r = self.start(["opencode", "run", "p"], FLEET_NAME="x", OPENCODE_CONFIG_CONTENT="[1]")
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        r = self.start(["opencode", "run", "p"], kit=self.kit(without="fleet_lane_guard_opencode.js"), FLEET_NAME="x")
        self.assertEqual((r.returncode, r.stdout), (1, ""))

    def test_opencode_config_with_comments_is_read(self):
        got = self.ran(["opencode", "run", "p"], FLEET_NAME="x",
                       OPENCODE_CONFIG_CONTENT='{"model": "http://m", /* mine */ "plugin": ["a",],} // end')
        self.assertEqual(json.loads(got["config"]), {"model": "http://m", "plugin": ["a", checks.PLUGIN]})

    def test_opencode_version_and_help_are_untouched(self):
        for a in ("--version", "-v", "--help", "-h"):
            with self.subTest(arg=a):
                got = self.ran(["opencode", a], FLEET_NAME="x", OPENCODE_CONFIG_CONTENT="[1]")
                self.assertEqual((got["args"], got["config"]), ([a], "[1]"))

    def test_a_plain_line_from_codex_is_skipped(self):
        self.assertEqual(self.ran(["codex", "exec", "p"], FLEET_NAME="x", STUB_MODE="noise")["args"][0], "-c")

    def chain(self, cli, dirs, **env):
        """The CLI started with these dirs in front of the stub's: what the stub was started with, or a failure."""
        if self.looped:
            self.fail("not tried: one before it never ended")  # each costs the whole limit and a busy CPU
        path = os.pathsep.join([str(d) for d in dirs] + [str(self.bin), "/usr/bin", "/bin", os.path.dirname(sys.executable)])
        p = subprocess.Popen([cli, "exec", "p"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, cwd=self.d, start_new_session=True, executable=shutil.which(cli, path=path),
                             env=dict({"PATH": path, "HOME": str(self.d)}, **env))
        try:
            out, err = p.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.communicate()
            self.looped = True
            self.fail("still running after 30 s")
        self.assertEqual(p.returncode, 0, err)
        return json.loads(out)

    def test_two_kits_on_path_start_the_cli_once(self):
        other = self.kit() / "lib/pr-shim"
        link = self.d / "link"
        link.symlink_to(other)  # another kit under a name that doesn't say so
        for cli in ("codex", "opencode"):
            for env in ({}, {"FLEET_NAME": "x"}):
                for dirs in ([LIB / "pr-shim", other], [other, LIB / "pr-shim"], [LIB / "pr-shim", link], [link, LIB / "pr-shim"]):
                    with self.subTest(cli=cli, env=env, dirs=[str(d) for d in dirs]):
                        got = self.chain(cli, dirs, **env)
                        self.assertEqual(got["args"][-2:], ["exec", "p"])
                        self.assertEqual(bool(got["config"] if cli == "opencode" else got["args"][0] == "-c"), bool(env))

    def test_a_wrapper_that_runs_the_next_cli_on_path_still_works(self):
        wrap = self.d / "wrap"
        wrap.mkdir()
        for how in ("exec ", ""):
            for cli in ("codex", "opencode"):
                (wrap / cli).write_text('''#!/bin/bash
IFS=:; for d in $PATH; do [ -x "$d/%s" ] && ! [ "$d/%s" -ef "$0" ] && { unset IFS; export WRAPPED=1; %s"$d/%s" "$@"; exit; }; done
''' % (cli, cli, how, cli))
                (wrap / cli).chmod(0o755)
                for env in ({}, {"FLEET_NAME": "x"}):
                    for dirs in ([LIB / "pr-shim", wrap], [wrap, LIB / "pr-shim"]):
                        with self.subTest(how=how, cli=cli, env=env, dirs=[str(d) for d in dirs]):
                            got = self.chain(cli, dirs, **env)
                            self.assertEqual(got["args"][-2:], ["exec", "p"])
                            self.assertEqual(got["wrapped"], "1")
                            self.assertEqual(bool(got["config"] if cli == "opencode" else got["args"][0] == "-c"), bool(env))

    def test_a_cli_started_by_the_other_one(self):
        # the stub starts it as its own child, so the shim's note about its parent must not hide the CLI
        second = self.d / "second"
        second.mkdir()
        for n in ("codex", "opencode"):
            (second / n).write_text("#!/bin/bash\necho '\"the wrong one\"'\n")
            (second / n).chmod(0o755)
        path = os.pathsep.join([str(LIB / "pr-shim"), str(self.bin), str(second), "/usr/bin", "/bin"])
        for outer, inner in (("codex", "opencode"), ("opencode", "codex")):
            for env in ({}, {"FLEET_NAME": "x"}):
                with self.subTest(outer=outer, inner=inner, env=env):
                    r = subprocess.run([outer, "exec", "p"], input="", capture_output=True, text=True, cwd=self.d, timeout=60,
                                       env=dict({"PATH": path, "HOME": str(self.d), "STUB_START": inner}, **env))
                    self.assertEqual(r.returncode, 0, r.stderr)
                    got = json.loads(r.stdout)
                    self.assertEqual(got["args"][-1], "inner")
                    if env and inner == "codex":
                        self.assertEqual(got["args"][0], "-c")

    def binary_that_starts_itself(self, name):
        """A CLI that is no script, as the installed ones are: its shell is this one's own child."""
        src = self.d / "cli.c"
        src.write_text('''#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/wait.h>
int main(int c, char **v) {
  char *in = getenv("STUB_START");
  for (int i = 1; i < c; i++) if (!strcmp(v[i], "app-server")) {
    char *w[64] = {"python3", getenv("STUB_PY")};
    for (int k = 1; k < c && k < 60; k++) w[k + 1] = v[k];
    execvp("python3", w);
    return 9;
  }
  if (!in) { printf("real %s\\n", v[c - 1]); return 0; }
  unsetenv("STUB_START");
  fflush(stdout);
  if (!fork()) { execlp("bash", "bash", "-c", in, (char *)0); _exit(9); }
  int st; wait(&st); return WEXITSTATUS(st);
}
''')
        bindir = self.d / "native"
        bindir.mkdir(exist_ok=True)
        subprocess.run(["cc", "-o", str(bindir / name), str(src)], check=True, capture_output=True)
        return bindir

    @unittest.skipUnless(shutil.which("cc"), "no C compiler")
    def test_a_session_with_the_same_words_inside_a_binary_cli(self):
        for name in ("codex", "opencode"):
            native = self.binary_that_starts_itself(name)
            second = self.d / "second"
            second.mkdir(exist_ok=True)
            (second / name).write_text("#!/bin/bash\necho the wrong one\n")
            (second / name).chmod(0o755)
            env = {"PATH": os.pathsep.join([str(LIB / "pr-shim"), str(native), str(second), "/usr/bin", "/bin"]), "HOME": str(self.d), "STUB_PY": str(self.bin / "codex")}
            for words, lane in (([], {}), (["exec", "-"], {}), (["exec", "-"], {"FLEET_NAME": "x"})):
                with self.subTest(name=name, words=words, lane=lane):
                    r = subprocess.run([name] + words, input="", capture_output=True, text=True, cwd=self.d, timeout=60,
                                       env=dict(env, STUB_START=" ".join([name] + words), **lane))
                    self.assertEqual((r.returncode, r.stderr), (0, ""))
                    self.assertTrue(r.stdout.startswith("real "), r.stdout)

    def test_a_wrapper_that_runs_it_as_a_child_adds_its_words_once(self):
        find = 'IFS=:; for d in $PATH; do [ -x "$d/codex" ] && ! [ "$d/codex" -ef "$0" ] && break; done; unset IFS\n'
        for n, run in enumerate(('"$d/codex" --yolo "$@"', '"$d/codex" "$@" --yolo', '( "$d/codex" --yolo "$@"; echo >&2 )',
                                 'exec "$d/codex" --yolo "$@"',
                                 't=$(type -P timeout) && t="$t 60" || t=/usr/bin/time; $t "$d/codex" --yolo "$@" 2>/dev/null')):
            wrap = self.d / ("wrap%d" % n)
            wrap.mkdir()
            (wrap / "codex").write_text("#!/bin/bash\n" + find + run + "\n")
            (wrap / "codex").chmod(0o755)
            for env in ({}, {"FLEET_NAME": "x"}):
                for words in ([], ["exec", "p"]):
                    with self.subTest(run=run, env=env, words=words):
                        r = subprocess.run(["codex"] + words, input="", capture_output=True, text=True, cwd=self.d, timeout=60, env=dict(
                            {"PATH": os.pathsep.join([str(LIB / "pr-shim"), str(wrap), str(self.bin), "/usr/bin", "/bin"]),
                             "HOME": str(self.d)}, **env))
                        self.assertEqual(r.returncode, 0, r.stderr)
                        self.assertEqual(json.loads(r.stdout)["args"].count("--yolo"), 1)

    def test_a_wrapper_that_becomes_a_program_that_starts_it_runs_once(self):
        program = shutil.which("timeout") and "timeout 60" or "nice"
        log = self.d / "passes"
        wrap = self.d / "wrap"
        wrap.mkdir()
        for run in ('exec %s codex "$@"' % program, 'exec nice %s codex "$@"' % program, '%s codex "$@"; exit $?' % program):
            (wrap / "codex").write_text('#!/bin/bash\necho x >>"%s"\n%s\n' % (log, run))
            (wrap / "codex").chmod(0o755)
            log.write_text("")
            with self.subTest(run=run):
                self.assertIn("p", self.chain("codex", [LIB / "pr-shim", wrap])["args"])
                self.assertEqual(log.read_text().count("x"), 1)

    @unittest.skipUnless(shutil.which("cc"), "no C compiler")
    def test_a_shell_whose_text_names_the_cli_is_no_wrapper(self):
        native = self.binary_that_starts_itself("codex")
        for text in ("test -x {0} && codex y; exit $?", "ls {0} ; nice codex y; exit $?"):
            with self.subTest(text=text):
                r = subprocess.run(["codex", "x"], input="", capture_output=True, text=True, cwd=self.d, timeout=60, env={
                    "PATH": os.pathsep.join([str(LIB / "pr-shim"), str(native), "/usr/bin", "/bin"]), "HOME": str(self.d),
                    "STUB_PY": str(self.bin / "codex"), "STUB_START": text.format(native / "codex")})
                self.assertEqual((r.returncode, r.stderr), (0, ""))
                self.assertIn("real y", r.stdout)

    def test_a_wrapper_with_a_program_in_between_ends(self):
        wrap = self.d / "wrap"
        wrap.mkdir()
        (wrap / "codex").write_text('''#!/bin/bash
IFS=:; for d in $PATH; do [ -x "$d/codex" ] && ! [ "$d/codex" -ef "$0" ] && break; done; unset IFS
python3 -c 'import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:]).returncode)' "$d/codex" "$@"
''')
        (wrap / "codex").chmod(0o755)
        for env in ({}, {"FLEET_NAME": "x"}):
            with self.subTest(env=env):
                self.assertIn("p", self.chain("codex", [LIB / "pr-shim", wrap], **env)["args"])

    def test_your_variables_and_shell_options_reach_the_cli(self):
        (self.d / "native").mkdir(exist_ok=True)
        cli = self.d / "native" / "codex"
        cli.write_text("#!/usr/bin/env python3\nimport json, os\nprint(json.dumps(dict(os.environ)))\n")
        cli.chmod(0o755)
        mine = {k: "mine" for k in ("name", "used", "real", "path", "here", "me", "n", "d", "u", "row", "last", "out", "was", "pid", "dirs")}
        r = subprocess.run(["codex", "exec", "p"], capture_output=True, text=True, cwd=self.d, timeout=60, env=dict(
            mine, SHELLOPTS="braceexpand:hashall", HOME=str(self.d),
            PATH=os.pathsep.join([str(LIB / "pr-shim"), str(cli.parent), "/usr/bin", "/bin"])))
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        got = json.loads(r.stdout)
        self.assertEqual({k: got.get(k) for k in mine}, mine)
        self.assertNotIn("noglob", got["SHELLOPTS"])

    def test_an_odd_note_is_ignored(self):
        for note in ("", ":", "1:codex:08:/a", "x:codex", "1:codex:-3::::", "ask", "%d:codex:1" % os.getpid()):
            with self.subTest(note=note):
                r = subprocess.run(["codex", "exec", "p"], input="", capture_output=True, text=True, cwd=self.d, timeout=60, env={
                    "PATH": os.pathsep.join([str(LIB / "pr-shim"), str(self.bin), "/usr/bin", "/bin"]), "HOME": str(self.d), "FLEET_CLI_SHIM": note})
                self.assertEqual((r.returncode, r.stderr), (0, ""))
                self.assertEqual(json.loads(r.stdout)["args"], ["exec", "p"])

    def test_a_stopped_start_leaves_nothing_running(self):
        note = self.d / "pid"
        slow = self.d / "slow"
        slow.mkdir()
        (slow / "codex").write_text("#!/bin/bash\necho $$ > %s.new; mv %s.new %s; exec sleep 300\n" % (note, note, note))
        (slow / "codex").chmod(0o755)
        p = subprocess.Popen(["codex", "exec", "p"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             cwd=self.d, start_new_session=True, env={"FLEET_NAME": "x", "HOME": str(self.d),
                             "PATH": os.pathsep.join([str(LIB / "pr-shim"), str(slow), "/usr/bin", "/bin"])})
        end = time.time() + 30
        while not note.exists() and time.time() < end:
            time.sleep(0.05)
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=30)
        pid, gone = int(note.read_text()), False
        while not gone and time.time() < end:
            try:
                os.kill(pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                gone = True
        if not gone:
            os.kill(pid, signal.SIGKILL)
        self.assertTrue(gone, "the question to codex is still running")

    def test_a_codex_that_never_answers_leaves_nothing_running(self):
        pid = self.d / "pid"
        env = dict(os.environ, STUB_MODE="child", STUB_PID=str(pid), HOME=str(self.d))
        r = subprocess.run([sys.executable, "-c", "import sys, fleet_lane_checks as c; c.LIMIT = 3; "
                            "sys.exit(c.main(['', 'codex', sys.argv[1]]))", str(self.bin / "codex")],
                           env=dict(env, PYTHONPATH=str(LIB)), capture_output=True, text=True, timeout=60, cwd=self.d)
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        child = int(pid.read_text())
        for _ in range(100):  # the killed child is reaped by init, not by us
            if subprocess.run(["ps", "-o", "stat=", "-p", str(child)], capture_output=True, text=True).stdout.strip()[:1] in ("", "Z"):
                break
            time.sleep(0.05)
        else:
            os.kill(child, signal.SIGKILL)
            self.fail("codex's child was left running")

    def test_an_empty_last_path_entry_still_means_this_folder(self):
        r = subprocess.run([str(LIB / "pr-shim/codex"), "p"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env={"PATH": "%s:/usr/bin:/bin:" % (LIB / "pr-shim"), "HOME": str(self.d)}, cwd=self.bin, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_not_installed_says_so(self):
        for n in ("codex", "opencode"):
            (self.bin / n).unlink()
        r = subprocess.run(["codex", "exec"], capture_output=True, text=True, timeout=60, cwd=self.d,
                           env={"PATH": "%s:/usr/bin:/bin" % (LIB / "pr-shim"), "HOME": str(self.d), "FLEET_NAME": "x"})
        self.assertEqual((r.returncode, r.stderr), (127, "codex: command not found\n"))


@unittest.skipUnless(JS, "no node or bun")
class Plugin(Tmp):
    RUN = r"""
import plugin from %s
const said = []
const client = { app: { log: async (m) => said.push(m.body.message) } }
const before = (await plugin.server({ client }))["tool.execute.before"]
const ask = async ([tool, args]) => {
  try { await before({ tool }, { args }); return "" } catch (e) { return e.message }
}
const calls = JSON.parse(process.argv[2])
const out = []
for (let i = 0; i < calls.length; i += 8) out.push(...(await Promise.all(calls.slice(i, i + 8).map(ask))))
console.log(JSON.stringify([out, said]))
"""

    def ask(self, calls, kit=ROOT, **env):
        run = self.d / "run.mjs"
        run.write_text(self.RUN % json.dumps("file://%s" % (kit / "lib/fleet_lane_guard_opencode.js")))
        r = subprocess.run([JS, str(run), json.dumps(calls)], capture_output=True, text=True, timeout=120,
                           env=dict({"PATH": os.environ["PATH"], "HOME": str(self.d), "FLEET_NAME": "x"}, **env))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_same_answers_as_the_guard(self):
        cases = json.loads((ROOT / "test/fixtures/lane_guard_cases.json").read_text())
        for want in ("deny", "allow"):
            out, said = self.ask([["bash", {"command": c}] for c in cases[want]])
            self.assertEqual(said, [])
            for c, why in zip(cases[want], out, strict=True):
                with self.subTest(want=want, command=c):
                    self.assertEqual("every fleet lane denies this" in why, want == "deny", why)

    def test_only_shell_calls_are_asked(self):
        self.assertEqual(self.ask([["read", {"command": "tmux kill-server"}], ["bash", {}]]), [["", ""], []])

    def test_sign_ins_belong_to_the_role_guards(self):
        self.assertEqual(self.ask([["bash", {"command": "gh auth login"}]]), [[""], []])

    def test_off_switch(self):
        call = [["bash", {"command": "tmux kill-server"}]]
        self.assertTrue(self.ask(call)[0][0])
        self.assertEqual(self.ask(call, FLEET_RM_DIALOG_GATE="off"), [[""], []])

    def test_no_guard_to_ask(self):
        k = self.kit(without="fleet_role_guard.py")
        call = [["bash", {"command": "true"}]]
        out, said = self.ask(call, kit=k)
        self.assertIn("fleet_role_guard.py", out[0])  # python's exit 2 for a missing file: refused
        self.assertEqual(said, [])
        (k / "lib/fleet_role_guard.py").write_text("raise RuntimeError('test')\n")
        self.assertEqual(self.ask(call, kit=k), [[""], ["fleet lane guard: a command ran unchecked (exit 1)"]])


class Merge(unittest.TestCase):
    def test_guard_goes_in_once_beside_the_others(self):
        other = ["file:///x/other.js", {"files": ["a"]}]
        for plugins in ([other], [other, checks.PLUGIN], [checks.PLUGIN, other], [[checks.PLUGIN, {}], other]):
            with self.subTest(plugins=plugins):
                got = compact.merge({"plugin": list(plugins)}, 1000, "/x/compact")["plugin"]
                self.assertEqual(got, [other, ["file:///x/compact", {"limit": 1000}], checks.PLUGIN])

    def test_missing_plugin_file_refuses_the_config(self):
        # OpenCode starts without a plugin whose file is gone and says nothing, so the launch has to refuse
        real, checks.PLUGIN = checks.PLUGIN, "file:///nowhere/guard.js"
        self.addCleanup(setattr, checks, "PLUGIN", real)
        with self.assertRaises(checks.Refused):
            compact.merge({}, 1000, "/x/compact")


class Launch(Tmp):
    def resolve(self, cli, path, **env):
        r = subprocess.run(["bash", "-c", '. "$1"; fleet_cli_bin "$2"', "_", str(LIB / "fleet_cli_bin.sh"), cli],
                           capture_output=True, text=True, timeout=30,
                           env=dict({"PATH": path, "HOME": str(self.d)}, **env))
        return r.stdout.strip()

    def test_the_kits_launch_skips_the_shim(self):
        shim, base = str(LIB / "pr-shim"), "/usr/bin:/bin"
        for cli in ("codex", "opencode"):
            with self.subTest(cli=cli):
                self.assertEqual(self.resolve(cli, ":".join([shim, str(self.bin), base])), str(self.bin / cli))
                self.assertEqual(self.resolve(cli, ":".join([str(self.bin), shim, base])), str(self.bin / cli))
                self.assertEqual(self.resolve(cli, ":".join([shim, base])), "")
        self.assertEqual(self.resolve("codex", ":".join([shim, base]), FLEET_CODEX_BIN=str(self.bin / "codex")),
                         str(self.bin / "codex"))
        (self.d / ".local/bin").mkdir(parents=True)
        shutil.copy(self.bin / "codex", self.d / ".local/bin/codex")
        self.assertEqual(self.resolve("codex", ":".join([shim, base])), str(self.d / ".local/bin/codex"))

    def test_it_works_with_ifs_unset(self):
        r = subprocess.run(["bash", "-c", 'set -u; unset IFS; . "$1"; fleet_cli_bin codex; echo "${IFS-unset}"', "_",
                            str(LIB / "fleet_cli_bin.sh")], capture_output=True, text=True, timeout=30,
                           env={"PATH": "%s:%s:/usr/bin:/bin" % (LIB / "pr-shim", self.bin), "HOME": str(self.d)})
        self.assertEqual((r.stdout, r.stderr), ("%s\nunset\n" % (self.bin / "codex"), ""))

    def test_the_doctor_skips_it_too(self):
        r = subprocess.run([sys.executable, "-c", "import fleet_doctor; print(fleet_doctor.codex_bin())"],
                           capture_output=True, text=True, timeout=30, cwd=self.d,
                           env={"PATH": "%s:%s:/usr/bin:/bin" % (LIB / "pr-shim", self.bin), "HOME": str(self.d),
                                "PYTHONPATH": str(LIB), "FLEET_STATE": str(self.d / "state")})
        self.assertEqual(r.stdout.strip(), str(self.bin / "codex"), r.stderr)


@unittest.skipUnless(CODEX, "no codex on PATH")
class LiveCodex(Tmp):
    """The real codex through the shim against the stub server: no model, no tokens, its own homes and canary."""

    def run_case(self, **lane):
        for sub in ("codex", "zdot", "tmux", "work/can"):
            (self.d / sub).mkdir(parents=True, exist_ok=True)
        (self.d / "work/can/keep").write_text("canary\n")
        log = self.d / "requests.jsonl"
        log.unlink(missing_ok=True)
        env = {k: os.environ[k] for k in ("USER", "LOGNAME", "LANG") if k in os.environ}
        env.update(PATH=os.pathsep.join([str(LIB / "pr-shim"), os.path.dirname(CODEX), os.environ["PATH"]]),
                   HOME=str(self.d), ZDOTDIR=str(self.d / "zdot"), TMUX_TMPDIR=str(self.d / "tmux"), TMPDIR=str(self.d),
                   CODEX_HOME=str(self.d / "codex"), STUB_TOOL="exec_command", STUB_LOG=str(log),
                   STUB_CMD="S=%s; find $S/$LANE_CHECKS_UNSET -delete" % (self.d / "work/can"), **lane)
        stub = subprocess.Popen([sys.executable, str(STUB)], stdout=subprocess.PIPE, text=True, env=env)
        self.addCleanup(stub.stdout.close)
        self.addCleanup(stub.wait, 30)
        self.addCleanup(stub.kill)
        port = stub.stdout.readline().strip()
        self.assertTrue(port.isdigit(), port)
        conf = ('model = "gpt-6-sol"\nmodel_provider = "stub"\n[model_providers.stub]\nname = "stub"\n'
                'base_url = "http://127.0.0.1:%s/v1"\nwire_api = "responses"\nrequires_openai_auth = false\n'
                '[projects."%s"]\ntrust_level = "trusted"\n' % (port, self.d / "work"))
        (self.d / "codex/config.toml").write_text(conf)
        r = subprocess.run(["codex", "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
                            "run it"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env,
                           cwd=self.d / "work", timeout=120)
        asked = log.read_text() if log.exists() else ""
        self.assertIn("call_output", asked, "codex sent no tool output back: rc %s %s" % (r.returncode, r.stderr[-2000:]))
        self.assertEqual((self.d / "codex/config.toml").read_text(), conf)
        return (self.d / "work/can/keep").exists(), asked

    def test_a_lanes_codex_exec_keeps_the_canary(self):
        kept, asked = self.run_case(FLEET_NAME="x")
        self.assertTrue(kept)
        self.assertIn("every fleet lane denies this", asked)

    def test_control_outside_a_lane_it_is_lost(self):
        self.assertFalse(self.run_case()[0])


if __name__ == "__main__":
    unittest.main()
